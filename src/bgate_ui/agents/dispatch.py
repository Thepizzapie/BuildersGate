"""Dispatch - the dashboard spawns real Claude seat sessions against work items.

Why this architecture wins: a session spawned with cwd = the game project gets
(1) the builders-gate MCP tools NATIVELY (the server resolves the project by
cwd - no runner scripts, no kwargs files), and (2) the PreToolUse lane/lock
hook with BGATE_SEAT set - actual enforcement, not honor-system. The dashboard
is user-run software, so a dispatch click is the USER launching the agent.

One live session per work item; state is in-memory plus a log file per item
(.bgate/agents/item-<id>.log) so a dashboard restart loses handles, not history.

Who writes what, because getting this wrong cost us the whole lifecycle once:
status() and read_activity() are READS - the dashboard polls them every few
seconds and they must not touch the DB. Everything that settles a run
(_reap/_trip/sweep/reconcile) is driven by the per-run watchdog thread, or
called explicitly at startup, so a run finishes correctly whether or not
anybody has a browser tab open.
"""
from __future__ import annotations

import contextvars
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Optional

from bgate_core.board import aegis as _aegis
from bgate_core.board import agentlog as _agentlog
from bgate_core.board import agentreg as _agentreg
from bgate_core.store import assets as _assets
from bgate_core.board import gates as _gates
from bgate_core.board import gitwork as _git
from bgate_core.board import links as _links
from bgate_core.board import queue as _queue
from bgate_core.board import seats as _seatmod
from bgate_core.store import settings as _settings
from bgate_core.board import runlimits as _runlimits
from bgate_ui.agents import runners as _runners

_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0

_live: dict[int, dict] = {}
_lock = threading.Lock()

# Items between "we decided to start it" and "there is a process". Held under
# _lock; see dispatch() for the race it closes.
_starting: set[int] = set()

# item id -> seat, for the ones in _starting that got past the caps. They have
# no process yet, so _live cannot count them; the caps must.
_admitted: dict[int, str] = {}

# The parsed-feed cursors below are now touched by two threads - the per-run
# watchdog (which reads the feed every couple of seconds to see whether the run
# errored out) and whatever request thread is painting the console. Advancing
# the same byte cursor twice absorbs the same lines twice: duplicated steps,
# doubled step counts, and a clobbered partial-line remainder.
_feed_lock = threading.Lock()

# Finished runs are ROWS in the project's agent_runs table (agentreg), so a
# reaped run's result can be read after the poll that reaped it and after the
# process that reaped it. status() shows the newest RETAIN_RUNS of them and
# nothing that ended more than RETAIN_S ago - a query window, not a dict that
# forgets on restart.
RETAIN_RUNS = 20
RETAIN_S = 30 * 60

# Parsed activity per (project, item) - see read_activity: the log is read
# FORWARD FROM A BYTE CURSOR exactly once, never re-parsed per poll.
_activity: dict[tuple[str, int], dict] = {}
MAX_STEPS = 500      # ring per run; what falls off is counted, not hidden
MAX_FEEDS = 200      # parsed feeds held at once

# The two backstops that make "no rogue agents" true rather than aspirational.
#
# HARD_RUNTIME_S is the ceiling that applies when the project names none
# (max_runtime_s = 0 used to mean forever). STALL_S kills a session that is
# alive but has produced no observable output at all - no log line, no file - # for that long: that is a wedged process holding a concurrency slot, not work.
# Both are deliberately generous; they are the difference between a bad run and
# an unbounded one, not a performance policy.
HARD_RUNTIME_S = int(os.environ.get("BGATE_MAX_RUNTIME_S") or 2 * 60 * 60)
STALL_S = int(os.environ.get("BGATE_STALL_S") or 25 * 60)

# When each project's stranded-item reconciliation last ran (monotonic). It
# used to be a once-per-process set, which meant an item stranded 'dispatched'
# AFTER the first sweep stayed stranded until the next server restart - and its
# whole chain parked behind it, because 'dispatched' never satisfies a
# dependency. Age-gated instead: reconcile() re-runs per project once the last
# pass is RECONCILE_EVERY_S old. The original guard's purpose survives on its
# own merits - reconcile skips anything in _live or _starting (this process's
# runs) and anything the pid ledger shows recent progress for (adopted runs),
# so a rerun cannot fight a run the same process just spawned.
_reconciled: dict[str, float] = {}
RECONCILE_EVERY_S = int(os.environ.get("BGATE_RECONCILE_EVERY_S") or 10 * 60)


def _reconcile_due(project: str) -> bool:
    last = _reconciled.get(project)
    return last is None or (time.monotonic() - last) >= RECONCILE_EVERY_S


def _pkey(root) -> str:
    """One stable key per project for the module-level tables."""
    try:
        return str(Path(root).resolve())
    except OSError:
        return str(root)


def _refuse(code: str, message: str, **detail) -> dict:
    """A refusal the UI can both show and switch on.

    dispatch() answers plain dicts (app.py returns them verbatim) and callers
    already read ``error`` as a sentence, so the machine-readable ``code`` rides
    alongside rather than replacing it - the string stays a string.
    """
    return {"ok": False, "error": message, "code": code, "detail": detail}


def _user_msg(text: str) -> str:
    """A stream-json user turn - the wire format the CLI reads from stdin."""
    return json.dumps({"type": "user", "message": {
        "role": "user", "content": [{"type": "text", "text": text}]}}) + "\n"


def _emit(root, kind: str, ref: str = "", payload: Optional[dict] = None) -> None:
    """Put one event on the bus, never at the cost of the dispatch that caused it.

    Same shape and same reasoning as ``queue._emit``: the event log is a
    notification substrate, so a locked database - or an events module that will
    not import at all, on a project whose migration has not run - loses the line
    and nothing else. Without it ``agent.spawned`` and ``agent.exited`` are two
    of the kinds the vocabulary offers a notification checkbox for and nobody
    writes.
    """
    try:
        from bgate_core.store import events as _events

        _events.emit(root, kind, ref=ref, payload=payload)
    except Exception:
        pass


def _flag(root, key: str, env_name: str) -> bool:
    """A boolean dispatch switch, through the settings registry.

    The registry declares ``env=<env_name>`` for these, so the variable still
    wins - what this adds is that the STORED value is read at all. Before it,
    both switches were read straight from ``os.environ``, so the Settings panel
    offered a toggle whose only effect was to write a doc nothing looked at.
    Falls back to the bare variable if the registry will not read: a dispatch
    must not be blocked by a settings doc.
    """
    try:
        return bool(_settings.get(root, key))
    except Exception:
        return os.environ.get(env_name, "").strip().lower() in {
            "1", "true", "yes", "on"}


def find_claude() -> Optional[str]:
    """Kept as the module's own name because callers and tests import it from
    here; the lookup itself moved to runners.py, where the second CLI lives."""
    return _runners.find_claude()


def _executable(runner: "_runners.Runner") -> Optional[str]:
    """Where this runner's CLI is.

    The claude lookup deliberately still goes through THIS module's
    ``find_claude``. It has been dispatch's public seam since there was one
    runner - the lifecycle tests stand a fake CLI up by patching it, and so does
    anything else that ever needed to. Moving the resolution wholesale into the
    table would have silently stopped honouring that, which is a worse trade
    than one branch with a reason on it.
    """
    return find_claude() if runner.name == "claude" else runner.find()


def _runner_for(root: str, seat: str) -> "_runners.Runner":
    """Which CLI this seat's agent runs on.

    Per seat, then the board default. Routing used to stop at the art seat
    on purpose (codex loses live steering and the cost ceiling); the human
    asked for the choice on every seat, so the trade is stated in the
    settings' help and made per seat rather than refused here. Art keeps its
    older key, art.runner, so an existing choice does not move.
    """
    name = (seat or "").strip().lower()
    keys = ["art.runner"] if name == "art" else (
        [f"dispatch.runner_{name}"] if name else [])
    keys.append("dispatch.runner")
    for key in keys:
        try:
            chosen = str(_settings.get(root, key) or "").strip()
        except Exception:
            chosen = ""
        if chosen:
            return _runners.get(chosen)
    return _runners.get(_runners.DEFAULT_RUNNER)


# The project root _compatible_model reads dispatch.codex_model from; bound
# for the duration of _model_for so the signature every caller uses stays.
_CODEX_MODEL_ROOT: "contextvars.ContextVar[str]" = contextvars.ContextVar(
    "bgate_codex_model_root", default="")


def _compatible_model(runner: "_runners.Runner",
                      chosen: Optional[str]) -> Optional[str]:
    """Return a model the selected runner can accept.

    Agent settings historically contained Claude aliases only.  Once the art
    seat became routable to Codex, passing its default ``opus`` through made
    every retry fail before doing work.  Codex's own installed catalog is the
    authority here; when it is unavailable, a known Claude alias is omitted so
    Codex can use its valid account default.
    """
    value = str(chosen or "").strip()
    if runner.name != "codex" or not value:
        return value or None
    from bgate_core.runtime import modelcatalog
    from bgate_ui.agents import codexmeta

    rows = codexmeta.snapshot().get("models") or []
    offered = {str(row.get("value") or "") for row in rows}
    if value in offered:
        return value
    # The human's own answer for "what does codex run when the seat names a
    # Claude alias", before codex's catalog default.
    try:
        pinned = str(_settings.get(_CODEX_MODEL_ROOT.get() or "",
                                   "dispatch.codex_model") or "").strip()
    except Exception:
        pinned = ""
    if pinned:
        return pinned
    preferred = next((row for row in rows if row.get("default")), None)
    fallback = str((preferred or (rows[0] if rows else {})).get("value") or "")
    if fallback:
        return fallback
    if value.lower() in modelcatalog.AGENT_MODELS:
        return None
    return value


def _model_for(root: str, seat: str,
               runner: Optional["_runners.Runner"] = None) -> Optional[str]:
    """Which model this seat's agent runs on.

    NOTHING PASSED --model BEFORE THIS. Every dispatch call site - autodeploy,
    the QA gate, follow-up, the console, the orchestrator - called dispatch()
    without a model, so `["--model", model] if model else []` in runners.py
    always evaluated to the empty branch and every seat inherited whatever the
    CLI happened to default to. On 2026-08-08 that was opus-5[1m]: 82 runs,
    1.19 billion input-side tokens, a 5-hour session allowance gone in three
    and a half. The default was never chosen; it was just never overridden.

    Art is the seat that gets the exception, and it is the only one. Its output
    is judged on taste - a portrait that is merely syntactically valid is a
    failed portrait - whereas a seat editing GDScript is judged on whether the
    engine loads the scene, which a cheaper model settles just as well.

    An unreadable setting returns None rather than a guess, which restores the
    old inherit-the-default behaviour instead of silently pinning a model this
    machine might not have.
    """
    name = (seat or "").strip().lower()
    key = f"dispatch.model_{name}" if name else "dispatch.model"
    try:
        chosen = ""
        if key != "dispatch.model":
            try:
                chosen = str(_settings.get(root, key) or "").strip()
            except Exception:
                chosen = ""     # a seat with no setting of its own (director)
        if not chosen:
            chosen = str(_settings.get(root, "dispatch.model") or "").strip()
        token = _CODEX_MODEL_ROOT.set(str(root))
        try:
            return _compatible_model(runner or _runner_for(root, seat), chosen)
        finally:
            _CODEX_MODEL_ROOT.reset(token)
    except Exception:
        return None


def _max_turns(root: str, item: Optional[dict] = None) -> int:
    """The per-run turn ceiling, or 0 for none.

    Separate from the wall clock because they bound different runaways: a
    session can burn an hour on one long tool call, and it can also spin
    through two hundred cheap turns getting nowhere. Turns are counted by the
    CLI itself.

    GRIPE 40: a small/medium item's size-derived cap (runlimits.SIZE_LIMITS)
    wins over the project default when the size gives one - the whole point
    of `size` is a TIGHTER ceiling than "whatever this project usually
    allows", not a looser one. `large` (or no item) falls through unchanged.
    """
    size_cap = _runlimits.turn_cap_for_item(root, item or {}) if item else 0
    if size_cap:
        return size_cap
    try:
        return max(0, int(_settings.get(root, "dispatch.max_turns") or 0))
    except Exception:
        return 0


def _native_images(root: str, runner: "_runners.Runner") -> bool:
    """Does this run generate its own pixels, or call image_generate?

    Falls back to the bgate pipeline whenever the runner has no image tool of
    its own, so the setting can never ask for a capability the process does not
    have - a switch reading `native` next to an agent that cannot generate is
    the kind of lie that costs an afternoon.
    """
    if runner.name != "codex":
        return False
    try:
        return str(_settings.get(root, "art.image_backend")) == "native"
    except Exception:
        return False


# SEAT HOUSE RULES LIVE IN bgate_core.board.seats (DISPATCH_RULES / dispatch_rules)
# as of 2026-08-19 - every statement of what a seat is told has ONE home, so
# the dispatch rules and the seat workflows cannot drift apart unseen (they
# did: the art rules and the art workflow disagreed about the sheet default).
# Re-exported here because callers and tests address them through this module.
SEAT_RULES = _seatmod.DISPATCH_RULES
SEAT_RULES_FILENAME = _seatmod.DISPATCH_RULES_FILENAME
seat_rules = _seatmod.dispatch_rules


def _verify_rule(root: str) -> str:
    """Step 4's verification line, DERIVED from this project.

    It used to name another game's test scene (game/tests/fight_test.gd) and
    order every seat of every project to run it - an instruction most projects
    cannot follow and none should inherit. Nothing is invented here: the engine
    comes from the project row (or a project.godot on disk), the test scripts
    from what actually exists, and a project with neither is simply told to look
    at what it produced.
    """
    root_path = Path(root)
    engine = ""
    try:
        from bgate_core.store import project as _project
        engine = str(_project.get(root).get("engine") or "")
    except Exception:
        pass
    godot = engine == "godot" or (root_path / "game" / "project.godot").is_file()
    web = engine == "web" and not godot
    unity = engine == "unity" and not godot
    # THE EYES RULE, verbatim in both branches because it is the check agents
    # skip. Observed on a real board: an agent measured a level's geometry
    # (walkable cells, connectivity, flood-fill - all green), declared the
    # doorways fine, and the render had black holes where the doors should
    # be. Every number was true and the scene was broken. Stats, tree dumps,
    # byte inspection and passing checks are ONE check; for anything a player
    # sees, the check that counts is a RENDER IN FRONT OF YOUR EYES.
    eyes = ("If the deliverable is visible, look at it once: "
            "godot_screenshot for a scene, Read for an image file. Judge the "
            "picture, not the stats")
    if unity:
        unity_eyes = eyes.replace("godot_screenshot for a scene",
                                  "engine_screenshot for a scene, a still "
                                  "the editor renders")
        return ("engine_check after any change to Assets/ (a batchmode "
                "compile; its `errors` are file and line); unity_test_run "
                "when the code a test covers moved - every test passes or "
                f"you report exactly why. {unity_eyes}. Close the editor "
                "before either call: two editors cannot hold one project.")
    if web:
        # The same three moves in the web engine's vocabulary: build, the
        # project's own tests, and a look at the running page. engine_check is
        # the build; a web build that passes typecheck and never produced the
        # bundle says so in its result, so read `checked`.
        web_eyes = eyes.replace("godot_screenshot for a scene",
                                "engine_screenshot for the running game")
        return ("engine_check after any change to src/ (it runs the build, "
                "and web_build measures the payload the build ships); "
                "web_test_run when the code a test covers moved - every test "
                f"passes or you report exactly why. {web_eyes}. Read "
                "console_errors and failed_requests on the screenshot result "
                "before believing the picture.")
    if not godot:
        return ("run the narrowest real check that proves the change does "
                "what the item asked - a build, the affected script, opening "
                f"the produced file. {eyes}.")
    parts = ["godot_check_project after structural changes"]
    try:
        tests = sorted(p for p in (root_path / "game" / "tests").glob("*.gd"))
    except OSError:
        tests = []
    if tests:
        named = ", ".join(p.relative_to(root_path).as_posix() for p in tests[:4])
        parts.append("run this project's own test scripts via godot_run when the "
                     f"code they cover moved ({named}) - fail=0 or report exactly "
                     "why")
    parts.append(eyes)
    return "; ".join(parts) + "."


# The toolchain the agent INHERITS, resolved once by the dashboard.
#
# WHY THIS EXISTS, observed 2026-08-09: two agents spawned a minute apart each
# ran `find / -iname godot*.exe` against the whole filesystem - one of them with
# no -maxdepth at all. They were still walking 22 minutes later, ~20 CPU-minutes
# each, having outlived the agents that started them; nothing was left to read
# their output. The search was never needed. find_godot() checks a handful of
# known install roots and BGATE_GODOT short-circuits even that.
#
# The cost is not the CPU. A drive-wide find outruns the Bash tool's timeout, so
# the agent gets nothing back, tries again with different flags, and each of
# those turns re-sends the entire context - the same mechanism the SPEND TURNS
# section below was written for. An agent searches when nobody handed it a path,
# so this hands it the path.
#
# Successes are cached, misses are NOT: a dashboard left running while the user
# installs Blender should pick it up on the next dispatch rather than at the
# next restart. A finder that raises is not fatal here - a project with no
# Blender still dispatches every seat that never calls it, and the adapter
# raises its own explanatory error at the call site if one ever does.
_TOOLCHAIN: dict[str, str] = {}
_TOOLCHAIN_LOCK = threading.Lock()


def _toolchain_env() -> dict[str, str]:
    """{BGATE_GODOT: path, ...} for every tool that resolves right now."""
    from bgate_adapters.blender import find_blender
    from bgate_adapters.godot import find_godot
    from bgate_adapters.recorder import find_ffmpeg
    from bgate_adapters.unity import find_unity
    from bgate_adapters.web import find_node

    # One finder per engine binary the registry names,
    # plus the two toolchains every engine shares. A finder that raises
    # resolves nothing and the agent is told to ask bgate_doctor instead.
    finders = (("BGATE_GODOT", find_godot),
               ("BGATE_NODE", find_node),
               ("BGATE_UNITY", find_unity),
               ("BGATE_BLENDER", find_blender),
               ("BGATE_FFMPEG", find_ffmpeg))
    with _TOOLCHAIN_LOCK:
        for var, finder in finders:
            if var in _TOOLCHAIN:
                continue
            # An override already in the dashboard's environment WINS. It is how
            # a human pins one specific build, and re-resolving would discard
            # that for whatever the glob happens to rank highest.
            existing = os.environ.get(var, "").strip()
            if existing:
                _TOOLCHAIN[var] = existing
                continue
            try:
                path = finder()
            except Exception:
                continue
            if path:
                _TOOLCHAIN[var] = str(path)
        return dict(_TOOLCHAIN)


def _toolchain_rule() -> str:
    """The one line that stops an agent going looking for a binary."""
    resolved = _toolchain_env()
    if not resolved:
        return ("- Never search the disk for a program; bgate_doctor lists every "
                "tool path in one call.\n")
    names = ", ".join("$" + var for var in sorted(resolved))
    return (f"- Tool paths are in your environment ({names}); never search the "
            "disk for a binary.\n")


def _image_policy(root: str, item: dict, native: bool) -> str:
    """What the art seat is told about where pixels come from.

    ONLY THE GENERATION CALL MOVES. Everything the art seat does around a
    generation - reading the pinned refs, holding the lock, checking the alpha
    and the consistency, registering the artifact, delivering into the engine - is the same work on either backend, and an agent that reads "generate
    natively" as "skip the pipeline" produces an unregistered PNG that no
    review, no ledger and no consistency gate has ever seen. So the native
    branch spends most of its words on what has NOT changed.

    The bgate branch says nothing at all: image_generate is already the only
    image tool in the process (runners.py disables the CLI's own), the seat
    brief already covers it, and a paragraph restating the default would just
    be prompt weight on every art dispatch.
    """
    if not native or (item.get("seat") or "").strip().lower() != "art":
        return ""
    return (
        "IMAGE BACKEND FOR THIS RUN: NATIVE.\n"
        "Generate the pixels with your own image tool rather than "
        "image_generate. That is the ONLY step that changes, and the rest is "
        "not optional because you made the file yourself:\n"
        "- Read the pinned references FIRST (ref_list) and condition on them. "
        "Nothing else is enforcing the project's look on a native generation.\n"
        "- asset_lock the target path before you write it, asset_release after.\n"
        "- consistency_check every frame you intend to keep, and clear the "
        "alpha flags. A native generation is not exempt from the halo.\n"
        "- Register what you kept so it exists to the ledger and to review: "
        "asset_track, then the artifact record with producer set to the CLI "
        "that made it and the prompt you actually used.\n"
        "- Deliver into the engine and verify there (godot_import_asset), "
        "because the engine's view is still the truth.\n"
        "BGATE_IMAGE_MODEL DOES NOT REACH YOUR OWN TOOL. If this project bans a "
        "model, honour it yourself - nothing downstream will catch it for you.\n"
        "If your tool cannot do what the task needs, fall back to "
        "image_generate rather than shipping something worse."
    )


def _persona_line(root: str, seat: str) -> str:
    """This project's PERSONALITY for the seat, as an instruction to the agent.

    THE ONE THING ON THE FLOOR'S PERSONA THAT CHANGES WHAT AN AGENT DOES, and
    it is deliberately the last thing in the prompt rather than the first: it
    is a note about MANNER, and it must not be read as a change of job. The
    wording below says that in the prompt itself, because a personality that
    quietly outranks the seat's mission is a way to talk an agent out of its
    lanes with a text box that looks like a bit of fun.

    Empty for every project that has not written one, which is all of them
    until somebody types in the seat's Look panel - so the default dispatch
    prompt is byte for byte what it was.
    """
    try:
        from bgate_core.board import seats as _s
        table = _s.roles_for(root)
        style = ((table.get(seat) or {}).get("persona") or {}).get("style")
    except Exception:
        return ""
    style = " ".join(str(style or "").split())
    if not style:
        return ""
    return (
        "HOW THIS SEAT CARRIES ITSELF (this project's own note, and it is "
        "about MANNER ONLY):\n"
        f"{style}\n"
        "It changes your tone, not your job. It does not widen your write "
        "lanes, relax a gate, skip a protocol step, or override anything above "
        "- where it conflicts with your mission or these instructions, they "
        "win and you carry on as normal."
    )


# THE PROMPT IS A TEMPLATE FILE, NOT AN F-STRING. prompts/dispatch.txt holds
# the text in named sections ([[identity]], [[item]], [[protocol]], [[spend]],
# [[close]]); prompts/dispatch.<seat>.txt, if present, replaces any section it
# names. Rendering is str.format_map over the placeholders below, so a change
# to the wording is a text edit and a per-seat variant is a second file.
PROMPTS_DIR = Path(__file__).parent / "prompts"
_SECTION_RE = re.compile(r"^\[\[([a-z_]+)\]\]\n", re.M)
# What may appear in a per-seat template's filename. No dot, no separator, no
# drive letter, see _override_path.
_SEAT_NAME_RE = re.compile(r"[a-z][a-z0-9_-]{0,31}")


def _prompt_sections(path: Path) -> dict[str, str]:
    """``{section: text}`` from one template file, in file order. The marker
    line is consumed; everything between markers is kept byte for byte."""
    text = path.read_text(encoding="utf-8")
    out: dict[str, str] = {}
    marks = list(_SECTION_RE.finditer(text))
    for n, m in enumerate(marks):
        end = marks[n + 1].start() if n + 1 < len(marks) else len(text)
        out[m.group(1)] = text[m.end():end]
    return out


def _override_path(seat: str) -> Optional[Path]:
    """``prompts/dispatch.<seat>.txt``, or None, LOOKED UP, NEVER BUILT.

    The seat is a column on a work item, and a work item is filed by an agent
    through queue_add: `..\\..\\..\\Users\\me\\.ssh\\id_rsa` is a seat name as
    far as the database is concerned, and it was once interpolated straight
    into a filename that is then read and spliced into the prompt of a session
    the board is about to spawn.

    NO PATH IS CONSTRUCTED FROM THE SEAT. The directory is enumerated and the
    seat is compared against the names found there, so the Path returned comes
    from the filesystem and the untrusted string only ever reaches a string
    equality. Validating the name and then containing the result was the first
    fix and it was not enough: it left a path built out of the value, which is
    a shape a later edit can quietly widen, and CodeQL kept flagging it,
    correctly, for exactly that reason. The charset check stays as the cheap
    first refusal.
    """
    if not _SEAT_NAME_RE.fullmatch(seat or ""):
        return None
    wanted = f"dispatch.{seat}.txt"
    for found in PROMPTS_DIR.glob("dispatch.*.txt"):
        if found.name == wanted:
            return found
    return None


def _prompt_template(seat: str) -> str:
    base = _prompt_sections(PROMPTS_DIR / "dispatch.txt")
    override = _override_path(seat)
    if override is not None:          # glob only yields files that exist
        for name, body in _prompt_sections(override).items():
            if name in base:
                base[name] = body
    return "".join(base.values())


def _current_block(root: str) -> str:
    """GRIPE 38: "SINCE <time>: N files changed outside the board: <paths>",
    printed right under the item so an agent never edits a file the human
    (or an outside CLI session) just touched without knowing. '' when
    nothing has moved outside the board, or the project has no git."""
    try:
        from bgate_core.board import current as _current
        text = _current.summary_text(root)
    except Exception:
        return ""
    return ("\n" + text + "\n") if text else ""


def _canon_block(root: str) -> str:
    """Which world this seat is in, or '' when the project has not said.
    Printed right under the item, before the protocol: the agents that
    extended a retired map did so in their first ten turns, reading the
    wrong scene as the example, and a rule buried under the protocol is a
    rule read after that."""
    try:
        from bgate_core.board import canon as _canon
        from bgate_core.store import project as _project
        block = _canon.block(root, _project.game_dir(root) or "")
    except Exception:
        return ""
    return ("\n" + block + "\n") if block else ""


def _ruling_block(root: str, seat: str) -> str:
    """What the human ruled and this seat must build within, printed right
    under the item beside the canon block - before the protocol, for the same
    reason the canon block is: the decisions an agent makes in its first ten
    turns are the ones a rule read later cannot undo."""
    try:
        from bgate_core.design import bible as _bible
        block = _bible.describe_rulings(root, seat)
    except Exception:
        return ""
    return ("\n" + block + "\n") if block else ""


BRIEF_CHARS = 3500


def _brief_block(root: str, seat: str, item_id: int) -> str:
    """The part of seat_brief a run needs before its first edit, inline.

    Agents used to spend their first turns loading tools and calling
    seat_brief, a ~29 KB payload that repeated the dispatch rules; measured on
    248 runs, 128 brief calls and 383 tool loads. This is the short form:
    mission, lanes, the peers working now, locks held by others, the bible's
    table of contents, the thesis and this seat's plan, a few traps. Anything
    longer is one seat_brief or bible_read away."""
    try:
        from bgate_core.board import seats as _s
        b = _s.brief(root, seat, note_limit=0)
    except Exception:
        return ""
    lines = [f"YOUR SEAT: {b.get('mission', '')}".strip()]
    lanes = b.get("write_lanes") or []
    if lanes:
        lines.append("Lanes: " + ", ".join(lanes))
    peers = [e for e in (b.get("board") or [])
             if e.get("id") != item_id and e.get("status") == "dispatched"]
    if peers:
        lines.append("Working now: " + "; ".join(
            f"#{e['id']} {e['seat']}: {e['title'][:70]}" for e in peers[:6]))
    locks = b.get("others_locks") or []
    if locks:
        lines.append("Locked by others: " + ", ".join(
            f"{x['path']} ({x['seat']})" for x in locks[:8]))
    toc = []
    for group in (b.get("bible") or {}).values():
        for sec in (group if isinstance(group, list) else [group]):
            if isinstance(sec, dict) and sec.get("title"):
                toc.append(f"#{sec.get('id')} {sec['title']}")
    if toc:
        lines.append("Bible (bible_read <id>): " + "; ".join(toc[:12]))
    stage = b.get("stage") or {}
    if stage.get("mechanical_thesis"):
        lines.append(f"Thesis: {stage['mechanical_thesis']}")
    for plan in ((b.get("domain_plan") or {}).get("plans") or [])[:1]:
        done = "; ".join(plan.get("done_when") or [])
        lines.append(f"Plan goal: {plan.get('goal', '')}" + (f" Done when: {done}" if done else ""))
    refs = [r.get("name") or r.get("path") for r in (b.get("pinned_refs") or []) if isinstance(r, dict)]
    if refs:
        lines.append("Pinned refs (ref_list): " + ", ".join(str(r) for r in refs[:6]))
    traps = b.get("traps") or []
    try:
        from bgate_core.store import project as _project
        engine = str(_project.get(root).get("engine") or "")
    except Exception:
        engine = ""
    if engine and engine != "godot":
        # traps_for keys on seat and dimension, not engine; a web game's
        # writer does not need Godot's headless-run traps.
        godotish = ("godot", "_ready", "class_name", ".tscn", "res://")
        traps = [t for t in traps if not any(w in t.lower() for w in godotish)]
    if traps:
        lines.append("Known traps:\n" + "\n".join(f"- {t[:260]}" for t in traps[:3]))
    text = "\n".join(lines)
    if len(text) > BRIEF_CHARS:
        text = text[:BRIEF_CHARS] + "\n…[seat_brief for the rest]"
    return "\n" + text + "\n"


def _prompt_for(root: str, item: dict, native_images: bool = False,
                worktree: str = "") -> str:
    from bgate_core.board.seats import SEAT_IDENTITY

    seat = str(item["seat"])
    seat_rule = seat_rules(root, seat)
    policy = _image_policy(root, item, native_images)
    persona = _persona_line(root, seat)
    fields = {
        "seat_identity": SEAT_IDENTITY,
        "seat_upper": seat.upper(),
        "item_id": item["id"],
        "source": item["source"],
        "title": item["title"],
        "brief": item["brief"],
        "project_paths": (
            f"MCP project_dir: {root}\n"
            + (f"Editable worktree: {worktree}\nUse the MCP project_dir above "
               "for shared board, brief, locks, references, and settings. "
               "Write project files and tool output paths inside the editable "
               "worktree." if worktree else
               "Use that exact project_dir on every Builders Gate tool call.")),
        "canon_block": _canon_block(root),
        "ruling_block": _ruling_block(root, seat),
        "current_block": _current_block(root) + _links.block(root, item),
        "brief_block": _brief_block(root, seat, int(item["id"])),
        "seat_rule_block": (seat_rule + "\n\n") if seat_rule else "",
        "policy_block": (policy + "\n\n") if policy else "",
        "verify_rule": _verify_rule(root),
        "toolchain_rule": _toolchain_rule(),
        # What "done" costs and who checks it, stated up front. An agent that
        # thinks its word closes the item writes a thinner result note than one
        # that knows a picky reviewer - or the owner - reads it next.
        "gate_line": _gates.describe(root, seat),
        "chain_block": (
            f"\nCHAIN: this item is link {item['chain_pos']} of chain "
            f"{item['chain_id']}. Work waiting on yours does not start until this "
            "item reaches 'done', so an honest 'failed' is cheaper than a "
            "hopeful one - a wrong 'done' releases the next agent onto a "
            "foundation that is not there.\n" if item.get("chain_id") else ""),
        # LAST, AND ON PURPOSE. A note about manner belongs after the job, the
        # lanes and the gates, so it reads as colour on top of the work rather
        # than as the brief itself.
        "persona_block": ("\n" + persona + "\n") if persona else "",
    }
    return _prompt_template(seat).format_map(fields)


# WHAT THE SPAWNED AGENT'S ENVIRONMENT IS ALLOWED TO CONTAIN.
#
# This used to be `{**os.environ, ...}`. The dashboard is long-lived, started
# from the user's own shell, and holds every credential that shell holds - not
# just the ones Builders Gate uses. An agent with a Bash tool and an unfiltered
# copy of that environment can read a cloud token, a database URL or a signing
# key that has nothing to do with making a game, and the first place it would
# show up is a log file it wrote itself.
#
# THE FAILURE MODE ON THE OTHER SIDE IS WORSE, so this list is generous where a
# variable is plainly infrastructure and stingy only where it is plainly a
# secret. Breaking a working agent costs a run and a confused user; the leak
# costs a credential. Every entry below says why it survives.
_ENV_PASSTHROUGH: tuple[str, ...] = (
    # --- the process can start at all -------------------------------------
    # PATH finds the CLI and everything it shells out to. PATHEXT and COMSPEC
    # are how Windows resolves a bare `git` or `npm` to git.exe / a .cmd shim;
    # without PATHEXT a node-installed CLI is unlaunchable.
    "PATH", "PATHEXT", "COMSPEC",
    # SystemRoot is load-bearing on Windows in a way it does not look: the
    # socket stack (WSAStartup) fails to initialise without it, so an agent
    # spawned without it starts and then cannot make a single HTTPS call.
    "SYSTEMROOT", "WINDIR", "SYSTEMDRIVE",
    "OS", "PROCESSOR_ARCHITECTURE", "NUMBER_OF_PROCESSORS",
    # ProgramFiles is how find_godot/find_blender name their install roots, and
    # how a child that re-resolves them finds the same thing this process did.
    "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432", "PROGRAMDATA",
    # --- scratch space ------------------------------------------------------
    # Every atomic write, every Blender and ffmpeg intermediate, and the aegis
    # allowlist's own temp-dir entry resolve through these. Denying them does
    # not contain anything; it breaks the toolchain.
    "TEMP", "TMP", "TMPDIR",
    # --- who the user is ----------------------------------------------------
    # git reads ~/.gitconfig, the CLIs read their own config under the profile,
    # and Path.home() is these variables. An agent with no home directory
    # commits as nobody and re-authenticates on every run.
    "HOME", "HOMEDRIVE", "HOMEPATH", "USERPROFILE", "USERNAME", "USER",
    "APPDATA", "LOCALAPPDATA",
    "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME",
    # --- the network the toolchain has to reach -----------------------------
    # A corporate machine reaches the API only through the proxy, and only
    # trusts the MITM root through these bundle vars. Dropping them turns every
    # provider call into an unexplained TLS failure. They are addresses and
    # file paths, not credentials.
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY",
    "http_proxy", "https_proxy", "no_proxy",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
    "NODE_EXTRA_CA_CERTS",
    # --- the interpreter that hosts the MCP server --------------------------
    # The agent's CLI spawns `sys.executable -m bgate_mcp.server` (runners.py,
    # mcp_overrides). That import only resolves if the venv it was installed
    # into is still described here. PYTHONUTF8/IOENCODING keep a non-ASCII
    # asset path from raising UnicodeEncodeError at the process boundary.
    "PYTHONPATH", "PYTHONHOME", "PYTHONUTF8", "PYTHONIOENCODING",
    "VIRTUAL_ENV", "CONDA_PREFIX",
    # --- the agent CLI's own identity and config ----------------------------
    # CLAUDE_CONFIG_DIR and CODEX_HOME are already read by first-party code, so
    # a dashboard started with either pointed somewhere non-default must hand
    # the child the same one or the child reads a different account's config.
    # ANTHROPIC_* / OPENAI_BASE_URL are the CLI's endpoint and key: the run does
    # not happen without them, which is the entire point of the spawn.
    "CLAUDE_CONFIG_DIR", "CODEX_HOME",
    "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL",
    "ANTHROPIC_MODEL", "ANTHROPIC_SMALL_FAST_MODEL",
    "OPENAI_BASE_URL", "OPENAI_ORG_ID", "OPENAI_PROJECT_ID",
    # --- provider keys the MCP tools genuinely require ----------------------
    # NOT a second copy of the provider table: the registered ones are pulled
    # from bgate_core.runtime.providers below, so a provider added there is not
    # silently scrubbed into a "key not set" that names the wrong cause. These
    # two are the ones that live outside that table - STABILITY_API_KEY is
    # declared inline in the imageto3d backend table, and TWITCH_CHANNEL is the
    # half of the Twitch pair that is a channel name rather than a token.
    "STABILITY_API_KEY", "TWITCH_CHANNEL",
)

# Everything in the harness's own namespace rides through as a prefix rather
# than a list. Two reasons it is safe: these are settings, paths and ids that
# this process itself wrote or that the user set FOR Builders Gate, and the
# registry (settings.py) keeps adding to them - an allowlist enumerated by hand
# would silently stop honouring the newest toggle, which is a bug that looks
# like "the Settings panel does nothing".
_ENV_PREFIXES: tuple[str, ...] = ("BGATE_",)


def _provider_env_vars() -> tuple[str, ...]:
    """Every credential var a registered provider reads, from the table itself.

    Derived rather than duplicated so that adding a Provider row cannot leave
    its key scrubbed out of the one process that needs it. A failure here is
    not fatal: the hand-written list above still covers the toolchain, and an
    art call answers with its own "key not set" message.
    """
    try:
        from bgate_core.runtime.providers import PROVIDERS
    except Exception:
        return ()
    return tuple(p.env for p in PROVIDERS if getattr(p, "env", ""))


def _scrubbed_environ() -> dict[str, str]:
    """os.environ, reduced to what a seat needs.

    Case-insensitive matching because Windows environment names are, and the
    same variable arrives as SystemRoot, SYSTEMROOT or systemroot depending on
    who set it. The ORIGINAL name is what gets passed on - CreateProcess does
    not care, but a POSIX child does, and this module is not the place to
    rename someone's variable.
    """
    allowed = {name.upper() for name in _ENV_PASSTHROUGH}
    allowed.update(name.upper() for name in _provider_env_vars())
    prefixes = tuple(p.upper() for p in _ENV_PREFIXES)
    kept: dict[str, str] = {}
    for name, value in os.environ.items():
        upper = name.upper()
        if upper in allowed or upper.startswith(prefixes):
            kept[name] = value
    return kept


def _contained(path: str, root: str) -> bool:
    """Is ``path`` the project root or something inside it?

    normcase + normpath because the supported platform is Windows, where
    C:\\Games\\Ember and c:/games/ember are the same directory and a plain
    string compare says they are not. Symlinks are resolved first so a junction
    pointing out of the tree cannot be laundered into looking contained.
    """
    try:
        target = os.path.normcase(os.path.normpath(str(Path(path).resolve())))
        base = os.path.normcase(os.path.normpath(str(Path(root).resolve())))
    except OSError:
        return False
    return target == base or target.startswith(base + os.sep)


# Flags that hand a CLI a directory it may work in. Checked by value, not by
# trusting runners.py to stay correct: neither runner passes anything outside
# the project today (claude takes no --add-dir here, codex takes --cd cwd), and
# this is what keeps that true after the next flag is added.
_DIR_GRANTING_FLAGS = ("--add-dir", "--cd", "--workdir", "--directory")


def _escaping_dir_flag(args: list[str], root: str) -> Optional[str]:
    """The first directory-granting flag pointing outside ``root``, if any."""
    for flag, value in zip(args, args[1:]):
        if flag in _DIR_GRANTING_FLAGS and not _contained(value, root):
            return f"{flag} {value}"
    return None


def _live_count() -> int:
    return sum(1 for e in _live.values() if e["proc"].poll() is None)


def _live_count_for_seat(seat: str) -> int:
    return sum(1 for e in _live.values()
               if e.get("seat") == seat and e["proc"].poll() is None)


def _coming_up(item_id: int, seat: Optional[str] = None) -> int:
    """Other items past the caps with no process of their own yet. Under _lock."""
    return sum(1 for i, s in _admitted.items()
               if i != item_id and (seat is None or s == seat)
               and not (i in _live and _live[i]["proc"].poll() is None))


def _seat_cap(root: str, seat: str) -> int:
    """The per-seat concurrency cap for ``seat``, or 0 for uncapped.

    MEASURED (EXIT 67, item 24): three art agents ran in parallel and mixed
    characters into each other's reference sheets (kie upload name collision,
    fixed separately by content-hashing upload names) - the deeper problem is
    that art generation shares provider-side state a single global concurrency
    cap does not protect. ``dispatch.max_per_seat`` is a per-seat map read from
    settings; the registry default is ``{"art": 1}``.
    """
    try:
        from bgate_core.store import settings as _settings

        caps = _settings.get(root, "dispatch.max_per_seat") or {}
        if not isinstance(caps, dict):
            return 0
        return int(caps.get(seat) or 0)
    except Exception:
        return 0


def _art_model_pref(root: str) -> str:
    """The stored image-model preference (art.model), or ""."""
    try:
        from bgate_core.store import settings as _settings

        return str(_settings.get(root, "art.model") or "").strip()
    except Exception:
        return ""


def dispatch(root: str, item_id: int, **kwargs) -> dict:
    """Spawn one agent for one item, with the start RESERVED against a race.

    Everything _spawn does between its `_live` check and the actual Popen - the
    scope check, git dirty-state, cutting a worktree - takes seconds, and the
    lock is not held across it. Two callers racing through that window both saw
    `_live` empty and both spawned a claude tree; the second entry overwrote the
    first in `_live`, so the first process was never reaped and never killed. It
    ran until somebody found it in Task Manager, and it also let the concurrency
    cap be exceeded.

    That race is now routine rather than theoretical: the auto-deploy thread
    ticks every few seconds and the autopilot endpoint calls tick() inline on a
    request thread. So the reservation is taken under the lock, before any of
    the slow work, and released in a finally whatever happens.
    """
    with _lock:
        if item_id in _live and _live[item_id]["proc"].poll() is None:
            return {"ok": False, "error": f"item {item_id} already has a live agent"}
        if item_id in _starting:
            return _refuse("already_starting",
                           f"item {item_id} is already being dispatched")
        _starting.add(item_id)
    try:
        return _spawn(root, item_id, **kwargs)
    except Exception:
        # Every ANTICIPATED refusal inside _spawn releases its own reservation
        # (_refused). This is the unanticipated one, _git raising instead of
        # returning unavailable, a prompt builder blowing up, which used to
        # strand the item in 'dispatched' with no process: refused by future
        # dispatches ("not queued"), invisible to the watchdog, unstuck only by
        # the next restart's reconcile(). release() is conditional
        # (dispatched -> queued) and the registry check keeps it away from the
        # one path where a process DID start and the failure came after.
        with _lock:
            started = item_id in _live
        if not started:
            try:
                _queue.release(root, item_id)
            except Exception:
                pass
        raise
    finally:
        with _lock:
            _starting.discard(item_id)
            _admitted.pop(item_id, None)


def _spawn(root: str, item_id: int, *, permission_mode: str = "acceptEdits",
           model: Optional[str] = None, max_runtime_s: Optional[int] = None,
           allow_dirty: Optional[bool] = None,
           actor: str = "") -> dict:
    """Spawn a Claude session against a queued item. One per item.

    Three things must be true before a process exists: the CLI is there, the
    item is dispatchable, and the fleet is under its concurrency cap. Then the
    git boundary is captured - without a base_commit nothing downstream can
    show or undo what the agent did.
    """
    try:
        item = _queue.get(root, item_id)
    except LookupError:
        # A stale dashboard tab dispatching a deleted item used to escape as a
        # LookupError and land in the user's face as a 500 stack.
        return _refuse("not_found", f"work item {item_id} does not exist",
                       item_id=item_id)
    if item["status"] != "queued":
        extra = ("" if item["status"] != "review" else
                 " - it is finished and waiting for approval, not for an agent")
        return {"ok": False,
                "error": f"item {item_id} is {item['status']}, not queued{extra}"}

    # THE CHAIN. A link whose predecessor has not landed must not start, and this
    # is the last gate before a process exists - autodeploy filters blocked items
    # out of its candidate list, but "dispatch all" and the per-row button do not.
    held = _queue.blocker(root, item_id)
    if held:
        return _refuse("blocked_on_dependency",
                       f"item {item_id} waits on #{held['id']} "
                       f"[{held['seat']}] which is {held['status']}: "
                       f"{str(held['title'])[:70]}",
                       item_id=item_id, waiting_on=held["id"],
                       waiting_on_status=held["status"])

    # THE HUMAN'S RULINGS. A brief that names a tool the human forbade for
    # this seat is an item that fails at its first tool call, after the
    # briefing has been paid for - or worse, an agent that routes around the
    # refusal. Measured on EXIT 67: the human ruled out frame sheets on night
    # one and 33 agents were dispatched on them. Per-item, not a floor.
    try:
        from bgate_core.design import bible as _bible
        violations = _bible.brief_violations(
            root, str(item.get("seat") or ""),
            f"{item.get('title') or ''}\n{item.get('brief') or ''}")
    except Exception:
        violations = []
    if violations:
        named = ", ".join(sorted({v["tool"] for v in violations}))
        rulings = "; ".join(sorted({f"#{v['section_id']} {v['title']}"
                                    for v in violations}))
        _emit(root, "dispatch.blocked", ref=str(item_id),
              payload={"code": "forbidden_by_ruling", "item": item_id,
                       "seat": item.get("seat") or "",
                       "title": str(item.get("title") or "")[:200],
                       "tools": named, "rulings": rulings,
                       "whole_board": False,
                       "reason": f"the brief names {named}, forbidden for this "
                                 f"seat by a human ruling ({rulings})"})
        return _refuse(
            "forbidden_by_ruling",
            f"item {item_id}'s brief names {named}, which a HUMAN RULING forbids "
            f"for the {item.get('seat')} seat ({rulings}). Rewrite the brief "
            "around what the ruling asks for, or have the human change the "
            "ruling (bible_update) - do not dispatch an agent to be refused.",
            item_id=item_id, tools=sorted({v["tool"] for v in violations}),
            rulings=[v["section_id"] for v in violations])

    # THE RUN CAP. ready() already keeps an over-cap item out of autopilot's
    # candidates; this is the button, "dispatch all" and any hand path.
    if _queue.over_attempt_cap(root, item):
        return _refuse("attempt_cap", _queue.attempt_cap_message(root, item),
                       item_id=item_id, runs=_queue.runs_of(item),
                       cap=_queue.attempt_cap(root))

    # A cut-line re-check used to sit here, refusing to spend an agent on an
    # item whose scope tier had fallen below the line since it was queued. The
    # tier system is gone (nothing was ever filed under a tier, so this check
    # never refused a dispatch either); the ruling gate above is now the last
    # thing between a queued item and a process.
    with _lock:
        if item_id in _live and _live[item_id]["proc"].poll() is None:
            return {"ok": False, "error": f"item {item_id} already has a live agent"}
        # Server-side, because the dashboard's "dispatch all" loops every queued
        # item with no cap of its own - 20 agents is 20 claude trees, each with
        # its own MCP children, on one laptop.
        cap = _runlimits.concurrency_cap(root)
        running = _live_count() + _coming_up(item_id)
        if cap and running >= cap:
            return _refuse("concurrency_limit",
                           f"{running} agents already running - the cap is {cap}",
                           running=running, max_concurrent=cap)
        # PER-SEAT CAP. concurrency_limit above is a FLOOR refusal (autodeploy
        # stops the whole tick on it); this one is per-ITEM, because a seat at
        # its cap should not stop a different seat's work from dispatching -
        # see refusal code `seat_cap`, deliberately not in autodeploy.FLOOR_CODES.
        seat = str(item.get("seat") or "")
        seat_cap = _seat_cap(root, seat)
        seat_running = _live_count_for_seat(seat) + _coming_up(item_id, seat)
        if seat_cap and seat_running >= seat_cap:
            return _refuse("seat_cap",
                           f"{seat_running} {seat} agent(s) already running - "
                           f"the per-seat cap is {seat_cap}",
                           running=seat_running, max_per_seat=seat_cap, seat=seat)
        _admitted[item_id] = seat

    # The wall-clock ceiling: the item's own override wins, then this call's,
    # then the project default. There is no money ceiling, a dollar cap on a
    # run was always a guess multiplied by a guess, and what actually stopped
    # runaway work in every benchmark was the clock.
    ceiling_s = int(max_runtime_s or _runlimits.runtime_ceiling_for_item(root, item) or 0)

    # THE RESERVATION - the queued->dispatched transition, taken atomically and
    # FIRST. There are two dispatchers now (this function, and a worker's
    # queue_claim_next in the MCP server process), and the old shape - read
    # 'queued' here, write 'dispatched' after Popen - left a seconds-wide window
    # in which both proceeded and one item got two agents. The UPDATE's WHERE
    # clause means exactly one caller wins; every refusal past this point puts
    # the item back through release(), which touches nothing but the status.
    if not _queue.reserve(root, item_id):
        return _refuse("not_queued",
                       f"item {item_id} was taken by another dispatcher between "
                       "the read and the reservation", item_id=item_id)

    def _refused(code: str, message: str, **detail) -> dict:
        _queue.release(root, item_id)
        return _refuse(code, message, **detail)

    # The git boundary. A run dispatched on top of uncommitted work produces a
    # diff that cannot tell the agent's edits from the human's, so mixing them
    # has to be asked for.
    try:
        dispatch_mode = str(_settings.get(root, "dispatch.mode") or "structured")
    except Exception:
        dispatch_mode = "structured"
    if allow_dirty is None:
        allow_dirty = _flag(root, "dispatch.allow_dirty", "BGATE_ALLOW_DIRTY")
    state = _git.dirty(root)
    if state["available"] and state["dirty"] and not allow_dirty:
        if _land_finished(root):
            state = _git.dirty(root)
    if state["available"] and state["dirty"] and not allow_dirty:
        state = _without_live_writes(root, state)
    if state["available"] and state["dirty"] and not allow_dirty:
        # ANNOUNCED, not merely returned. This is a FLOOR refusal: it stops the
        # WHOLE board, not one item, and it was pull-only - board_digest.blocked
        # reported it correctly to whoever thought to ask, and nobody did.
        # Measured: an art seat and an audio seat idled for about an hour while
        # the director wrote gameplay code and kept the tree dirty. The refusal
        # now emits, so the notification path that covers "an agent spawned"
        # also covers "the board stopped for git".
        _emit(root, "dispatch.blocked", ref=str(item_id),
              payload={"code": "dirty_tree", "item": item_id,
                       "seat": item.get("seat") or "",
                       "title": str(item.get("title") or "")[:200],
                       "paths": state["paths"][:20],
                       "count": len(state["paths"]),
                       "whole_board": True,
                       "reason": f"{len(state['paths'])} uncommitted change(s) "
                                 "in the tree - dispatch refuses a dirty tree, "
                                 "and that refusal stops every queued item, "
                                 "not just this one"})
        return _refused(
            "dirty_tree",
            f"{len(state['paths'])} uncommitted change(s) in the tree, so the "
            "agent's edits could not be told from yours. THIS STOPS THE WHOLE "
            "BOARD, not this item. Commit or stash them and the board resumes "
            "on its own. (Finished runs commit their own files when "
            "dispatch.auto_commit is on, which it is by default - so what is "
            "dirty here is work the harness did not do, or work it left behind "
            "on purpose because it could not attribute it to one run.)",
            paths=state["paths"][:50])
    base_commit = _git.head(root) if state["available"] else ""
    branch, worktree = "", ""
    cwd = str(root)
    # Through the registry (which declares BGATE_GIT_ISOLATION as the supplying
    # var, so the variable still wins) rather than gitwork's env-only reader,
    # which left the Settings toggle writing a value nothing consulted.
    if dispatch_mode == "chaos" and not base_commit:
        return _refused("worktree_failed", "Chaos mode requires a git repository "
                        "with a baseline commit before it can isolate agents")
    if base_commit and (dispatch_mode == "chaos" or
                        _flag(root, "dispatch.isolation", "BGATE_GIT_ISOLATION")):
        made = _git.make_worktree(root, item_id, base=base_commit)
        if not made["available"]:
            return _refused("worktree_failed", made["reason"])
        branch, worktree = made["branch"], made["worktree"]
        cwd = worktree

    # WHICH CLI, and can it start HERE. Both checks belong after cwd is final:
    # a worktree moves it, and codex's git-repo precondition is about the
    # directory the agent will actually run in. Refusing now costs a message;
    # refusing later costs a process that reports success and writes into a
    # sandbox shadow.
    runner = _runner_for(root, item.get("seat") or "")
    exe = _executable(runner)
    blocked = _runners.preflight(runner, cwd, exe=exe)
    if blocked:
        return _refused("runner_unavailable", blocked, runner=runner.name)

    # ITEM 13 - DOES THIS SEAT HAVE ANYWHERE TO SPEND, before it is spawned to
    # try. MEASURED: Retro Diffusion ran dry ($0.11) on EXIT 67's night one;
    # two Codex art runs stalled on it silently, each one burning a full turn
    # to discover what this refuses in one dispatch-time read.
    try:
        from bgate_core.runtime import preflight as _preflight

        drained = _preflight.check(root, str(item.get("seat") or ""))
    except Exception:
        drained = None
    if drained:
        return _refused(drained.get("code", "provider_drained"),
                        drained.get("error", "no routable provider"),
                        seat=item.get("seat") or "")

    native_images = _native_images(root, runner)

    log_dir = Path(root) / ".bgate" / "agents"
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        # The PATH we chose, not the exception's own words: "cannot create
        # <dir>" is the actionable half, and the OSError text adds only
        # phrasing we did not write. Same at the two spawn refusals below.
        return _refused("spawn_failed",
                        f"cannot create the agent log dir {log_dir}")
    # int(), not the raw parameter. The rotation below is a path expression and
    # this name is the only caller-derived part of it; forcing the id through
    # int() at the boundary means no separator, traversal or wildcard can reach
    # a filename, whatever a future caller passes.
    log_path = log_dir / f"item-{int(item_id)}.log"
    # The log appends across every re-dispatch of this item FOREVER, nothing
    # rotated it, and a bounced item's log is documented at 10MB per run. One
    # rolled generation at spawn keeps the previous rounds readable (the QA
    # brief points at the path) without the file growing for the project's
    # life. Run markers + byte cursors already scope every reader to THIS run,
    # so a shrunk file only ever costs a tailer a re-read.
    #
    # CONTAINED BEFORE IT IS TOUCHED. `root` is registry-supplied rather than
    # request-supplied, but os.replace() is a destructive sink and a rename is
    # not somewhere to reason from provenance alone: the check proves the file
    # about to be rotated is inside the log directory this function just built.
    try:
        rotated = log_dir / (log_path.name + ".1")
        if (_contained(str(log_path), str(log_dir))
                and log_path.stat().st_size >= 20 * 1024 * 1024):
            os.replace(log_path, rotated)
    except OSError:
        pass

    env = {
        # NOT os.environ. See _scrubbed_environ: the dashboard's whole
        # environment used to reach the agent, credentials the game has no use
        # for included.
        **_scrubbed_environ(),
        # Resolved paths, so no agent ever has a reason to go looking for a
        # binary. Placed after the scrub deliberately, because _toolchain_env has
        # already preferred any override that was set there.
        **_toolchain_env(),
        "BGATE_SEAT": item["seat"],
        "BGATE_ROOT": str(root),
        # THE PROJECT BOUNDARY, STATED ONCE. The hook (bgate_cli/hook.py) and
        # the MCP server both ask aegis.mode() how hard to enforce it, and both
        # read it from this variable. Passing the dashboard's NORMALISED mode
        # rather than letting each child re-read a raw string means a typo in
        # the user's shell cannot have the hook enforcing one policy while the
        # server enforces another. aegis.mode() maps anything unrecognised to
        # the default, and it maps it the same way for everybody here.
        "BGATE_AEGIS": _aegis.mode(root),
        # The lane dial, normalised for the same reason as BGATE_AEGIS above:
        # one policy for hook and server. Default is "warn" - a seat is a
        # toolset plus the aegis boundary; its lane table is advisory.
        "BGATE_LANES": _seatmod.lane_mode(root),
        "BGATE_WORK_ITEM": str(item_id),
        "BGATE_LOCK_OWNER": f"item-{item_id}",
        "BGATE_DISPATCH_MODE": dispatch_mode,
        # Who this session is, for anything that asks whether a human is
        # responsible. Without it a spawned agent inherits the dashboard user's
        # identity and can approve its own work - it did, until this line.
        "BGATE_ACTOR": f"agent:item-{item_id}",
        # Director directive: gpt-image-2 is banned - force 1 for every gen.
        # Reconciled with the stored preference: the machine env still wins,
        # then art.model WHEN it names an openai model (this variable is read
        # only by the gpt-image adapter, so a krea/kie preference does not
        # belong in it, those reach the adapters through chroma.generate's
        # model seam instead), then the ban's default.
        "BGATE_IMAGE_MODEL": os.environ.get("BGATE_IMAGE_MODEL")
        or (_art_model_pref(root)
            if _art_model_pref(root).startswith(("gpt-image", "dall-e"))
            else "gpt-image-1"),
    }
    # The flags each CLI needs to stream its work live are that CLI's business - # see runners.py, which also records what each one CANNOT do (steering, cost)
    # so the rest of this module stops assuming both.
    # An explicit model on the call wins; otherwise the seat's configured one.
    # Before _model_for existed this was `model` alone, which every caller left
    # as None - see _model_for for what that cost.
    model = _compatible_model(
        runner, model or _model_for(root, item.get("seat") or "", runner))
    args = runner.build_args(exe, permission_mode=permission_mode,
                             model=model, cwd=cwd, native_images=native_images,
                             max_turns=_max_turns(root, item),
                             mcp_env_vars=env.keys(),
                             auto_approve=(runner.name == "codex" and bool(
                                 _settings.get(root, "dispatch.codex_auto_approve"))))

    # CONTAINMENT, CHECKED AT THE SPAWN RATHER THAN TRUSTED.
    #
    # BGATE_ROOT above is what the agent is TOLD it owns; these two lines are
    # what make it true of the process. cwd is either the root or a worktree
    # under <root>/.bgate/work/, so no case needs excusing. Anything else got
    # here through a caller passing a directory that is not this project's, and
    # an agent that starts outside its root writes outside its root while the
    # hook is still judging it against the project it was pinned to.
    if not _contained(cwd, root):
        return _refused("cwd_escape",
                        f"the agent's working directory {cwd} is outside the "
                        f"project it was dispatched for ({root})")
    escape = _escaping_dir_flag(args, root)
    if escape:
        return _refused("arg_escape",
                        f"{runner.name} would be given `{escape}`, which grants "
                        f"the agent a directory outside {root}")

    # BUILT BEFORE THE PROCESS EXISTS, deliberately. _prompt_for reads seat
    # rules, gate descriptions and project rows, any of which can raise - and a
    # raise between the Popen and the _live insertion used to leave a live
    # claude tree that nothing owned: dispatch()'s conditional release saw no
    # _live entry, put the item back to 'queued', and the orphan sat on its
    # stdin until the pid sweep found it. Everything that can fail without a
    # process is done while there is no process to strand.
    prompt = _prompt_for(root, item, native_images=native_images,
                         worktree=worktree)
    try:
        log_handle = open(log_path, "ab")
    except OSError:
        return _refused("spawn_failed",
                        f"cannot open the agent log {log_path}")
    # RUN BOUNDARY: the log appends across re-dispatches, and both the activity
    # view and the steer-echo scanner must only look at THIS run - the stale
    # first-run result being shown as current, and old echoes falsely marking
    # fresh steers consumed, were real observed bugs. Marker + byte offset.
    import time as _time
    # DO NOT SPAWN INTO A HALF-WRITTEN PACKAGE. A Python module is not written
    # atomically, so an agent starting mid-save imports whatever bytes are on
    # disk at that instant and dies with a SyntaxError in a file it never
    # touched. Observed while this pipeline was being worked on with its own
    # agents running. Waits out the edit window (seconds); only REFUSES under
    # BGATE_HARNESS_GUARD=block, because a board that will not dispatch
    # because somebody saved a file is unusable exactly when a person is
    # working on it.
    try:
        from bgate_core.store import harness as _harness

        _guard = _harness.spawn_guard()
        _harness_at = _harness.fingerprint()["digest"]
    except Exception:                                             # noqa: BLE001
        _guard, _harness_at = {"ok": True, "edited": [], "why": ""}, ""
    if not _guard["ok"]:
        log_handle.close()
        return _refused("harness_editing", _guard["why"])
    if _guard.get("why"):
        try:
            from bgate_core.board import activity as _act

            _act.log(root, "dispatch",
                     f"item {item_id}: {_guard['why'][:200]}", ref=str(item_id))
        except Exception:
            pass
    try:
        log_handle.write((json.dumps({"type": "bgate_run_start",
                                      "item_id": item_id,
                                      "base_commit": base_commit,
                                      # WHICH HARNESS THIS RUN IS EXECUTING.
                                      # Python caches modules per process, so a
                                      # fix landing mid-run reaches the NEXT
                                      # agent and not this one. Without this
                                      # stamp there was no way to tell, and a
                                      # bug reproducing after a fix read as the
                                      # fix not working.
                                      "harness": _harness_at,
                                      "ts": _time.time()})
                          + "\n").encode("utf-8"))
        log_handle.flush()
        run_start_pos = log_handle.tell()
        # THE LOG IS STAMPED AS IT IS WRITTEN, which is why the agent's output
        # goes through a pipe and a pump thread instead of straight down the
        # file handle. The CLI's stream-json carries no wall clock, so before
        # this the only time any reader could attach to a step was the moment
        # it PARSED the line - fine for the dashboard's incremental feed,
        # useless for anything re-reading a log (every step in a twenty-minute
        # run dated to the instant of the read). One line, one `bgate_ts`, put
        # there by the process that received it. stderr joins stdout so the
        # interleaving on disk is the interleaving that happened.
        proc = subprocess.Popen(args, cwd=cwd, env=env,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT,
                                creationflags=_NO_WINDOW)
        # A process object with no pipe still dispatches: the stamp is an
        # improvement to the log, never a precondition for running an agent.
        if getattr(proc, "stdout", None) is not None:
            _pump_stamped(proc.stdout, log_handle, item_id)
    except OSError:
        log_handle.close()
        return _refused("spawn_failed",
                        f"could not start the agent CLI {args[0]!r}, is it "
                        "installed and on PATH?")
    except Exception:
        # An unanticipated raise with no process yet: close the handle and let
        # dispatch()'s conditional release put the reservation back.
        log_handle.close()
        raise
    # Deliver the task. A streaming runner takes it as the first user message
    # and keeps the pipe open as a steer channel; `codex exec` reads stdin ONCE
    # and acts on what it got, so the pipe has to be closed or the run never
    # starts - the difference between "waiting for more input" and "hung" is
    # invisible from out here, which is why prompt_via is declared rather than
    # inferred.
    try:
        if runner.prompt_via == "stream":
            proc.stdin.write(_user_msg(prompt).encode("utf-8"))
            proc.stdin.flush()
        else:
            proc.stdin.write(prompt.encode("utf-8"))
            proc.stdin.flush()
            proc.stdin.close()
    except Exception as exc:
        # THE INVARIANT: a process that exists but never reaches _live must not
        # outlive this frame. The TREE, not proc.kill() - the CLI can already
        # have MCP children holding the pipe - and the log handle goes with it.
        _kill_tree(proc.pid)
        try:
            log_handle.close()
        except OSError:
            pass
        _queue.release(root, item_id)
        if not isinstance(exc, (OSError, ValueError)):
            raise  # already released; dispatch()'s release is a no-op CAS
        return {"ok": False, "error": f"could not send prompt to agent: {exc}"}
    with _lock:
        _live[item_id] = {"proc": proc, "log": str(log_path), "handle": log_handle,
                          "stdin": proc.stdin, "steers": [],
                          "stdin_closed": runner.prompt_via != "stream",
                          # Carried on the run, not looked up later: the setting
                          # can be changed while this agent is mid-flight, and
                          # what it is running under is a fact about the run.
                          "runner": runner.name,
                          # Carried for the auto-commit message: _finalize runs
                          # after the item may already have been reopened, and
                          # re-reading the row then would name the wrong round.
                          "seat": item.get("seat") or "",
                          "cost_tracked": runner.cost_tracked,
                          "steerable": runner.steerable,
                          "native_images": native_images,
                          "log_scan_pos": run_start_pos,
                          "run_start_pos": run_start_pos,
                          "cost_scan_pos": run_start_pos,
                          "started_at": _time.monotonic(),
                          # WALL CLOCK, beside the monotonic one, because the
                          # write log stamps local time and provenance has to
                          # ask "was that write concurrent with this run".
                          # monotonic answers no such question across processes.
                          "started_wall": _time.strftime("%Y-%m-%d %H:%M:%S"),
                          "max_runtime_s": ceiling_s,
                          "base_commit": base_commit, "cwd": cwd,
                          # The project this run belongs to. status()/stop() and
                          # the sweep all need it and only the spawner knows it;
                          # stop(item_id) has no root argument to be given one.
                          "root": str(root), "actor": actor,
                          "dispatch_mode": dispatch_mode,
                          "branch": branch, "worktree": worktree}
    # Status is already 'dispatched' - the reservation above wrote it before any
    # of the slow work, which is what makes two dispatchers safe against each
    # other. Writing it again here would wipe the item's result note for nothing.
    #
    # GUARDED, because the process is live and in _live now: from here to the
    # watchdog thread start, nothing may raise. A locked DB losing the run
    # fields costs metadata; a raise here used to skip the watchdog entirely,
    # leaving a live run with no ceilings and no reaper until the next sweep.
    try:
        _queue.set_run_fields(root, item_id, base_commit=base_commit,
                              branch=branch, worktree=worktree,
                              actor=actor or None,
                              max_runtime_s=ceiling_s or None)
    except Exception:
        pass
    # THE RUN'S ROW, in the project's agent_runs table. It outlives this
    # process: the orphan sweep reads it after a restart, the fleet view reads
    # it from another dashboard, and reconcile reads it to tell an inherited
    # agent that is still working from an item that was merely stranded.
    try:
        _agentreg.record(proc.pid, item_id=item_id, seat=item.get("seat") or "",
                         root=str(root), runner=runner.name, log=str(log_path),
                         name=_proc_identity(proc.pid).get("name", ""))
    except Exception:
        pass
    # The streamed session waits on stdin forever; close it once the agent
    # self-reports so it exits even when no dashboard is polling /api/agents.
    threading.Thread(target=_watch_completion, args=(root, item_id),
                     daemon=True).start()
    _emit(root, "agent.spawned", ref=str(item_id),
          payload={"item": item_id, "seat": item.get("seat") or "",
                   "title": str(item.get("title") or "")[:200],
                   "source": item.get("source") or "",
                   "chain_id": item.get("chain_id") or "",
                   "chain_pos": int(item.get("chain_pos") or 0),
                   "attempts": int(item.get("attempts") or 0),
                   "pid": proc.pid, "actor": actor,
                   "max_runtime_s": ceiling_s,
                   "runner": runner.name, "cost_tracked": runner.cost_tracked,
                   "native_images": native_images,
                   "worktree": worktree})
    try:
        # The Director transcript follows the run from here onward. Keeping the
        # hook at the shared spawn point makes it runner-neutral: Codex and
        # Claude produce the same board-monitor updates.
        from bgate_ui.agents import directorsession as _director
        _director.monitor_item(root, item_id, runner=runner.name)
    except Exception:
        pass
    return {"ok": True, "item_id": item_id, "pid": proc.pid, "log": str(log_path),
            "base_commit": base_commit, "branch": branch, "worktree": worktree,
            "max_runtime_s": ceiling_s,
            "runner": runner.name, "cost_tracked": runner.cost_tracked,
            "native_images": native_images}


# Terminal ``result`` subtypes: the CLI saying this session is over and it did
# not work. "success" is deliberately absent - see the call site in
# _watch_completion for why a successful result must NOT settle the run.
_ERROR_SUBTYPES = ("error", "error_during_execution", "error_max_turns",
                   "error_max_tokens")

# ITEM 28 (EXIT 67): a Claude agent froze on the account usage limit and the
# item just went "failed", with the only trace of WHY being the card's last
# message. Codex reports the same failure mode as a usage percentage climbing
# toward 100 rather than a sentence. These are read off the run's own final
# words - see detect_usage_limit - not off an exit code, because the process
# often exits 0 or hangs rather than erroring cleanly.
_USAGE_LIMIT_PATTERNS = (
    re.compile(r"usage limit", re.I),
    re.compile(r"rate limit", re.I),
    re.compile(r"you'?ve hit your limit", re.I),
    re.compile(r"you have (?:hit|reached) your (?:usage )?limit", re.I),
    re.compile(r"5-hour limit", re.I),
    re.compile(r"weekly limit", re.I),
)
# "resets at 3pm", "resets 03:00 UTC", "try again at 14:30"
_USAGE_RESUME_RE = re.compile(
    r"(?:resets?|try again)\s+(?:at\s+)?([0-9:apmAPM\s]{3,20}"
    r"(?:UTC|GMT|[AP]M)?)", re.I)
# Codex's own shape: a percentage climbing toward the ceiling rather than a
# sentence - "usage: 93%" / "93% of your usage limit".
_CODEX_USAGE_PCT_RE = re.compile(
    r"usage[:\s]+(\d{1,3})\s*%|(\d{1,3})\s*%\s+of\s+(?:your\s+)?usage", re.I)
CODEX_USAGE_PCT_FLOOR = 90
# A LOGGED-OUT CLI IS THE SAME SHAPE OF PROBLEM: the work never ran, every
# other dispatch will hit the same wall, and only a human can clear it (log
# the CLI back in). Measured HARDCOVER 2026-10-11: six agents failed at launch
# on "OAuth session expired", each auto-retried, and five escalations landed
# on the director for work that was never attempted.
_AUTH_FAILURE_PATTERNS = (
    re.compile(r"failed to authenticate", re.I),
    re.compile(r"oauth (?:session|token) (?:has )?expired", re.I),
    re.compile(r"invalid api key", re.I),
    re.compile(r"please run /login", re.I),
)


def detect_usage_limit(text: str, *, runner: str = "") -> Optional[dict]:
    """Is this the agent's own report that it hit a session/account limit?

    Returns {"raw": <the matched sentence>, "resumes_at": <parsed text, or
    "">, "runner": runner} or None. Best-effort text matching, deliberately -
    there is no structured field for this in either CLI's event stream, only
    the sentence a human would also have read to figure it out.
    """
    said = str(text or "")
    if not said.strip():
        return None
    for pattern in _AUTH_FAILURE_PATTERNS:
        if pattern.search(said):
            return {"raw": said[:300], "runner": runner, "resumes_at": "",
                    "kind": "auth"}
    for pattern in _USAGE_LIMIT_PATTERNS:
        hit = pattern.search(said)
        if hit:
            resume = _USAGE_RESUME_RE.search(said)
            return {"raw": said[:300], "runner": runner,
                    "resumes_at": resume.group(1).strip() if resume else ""}
    if runner == "codex":
        hit = _CODEX_USAGE_PCT_RE.search(said)
        if hit:
            pct = int(hit.group(1) or hit.group(2) or 0)
            if pct >= CODEX_USAGE_PCT_FLOOR:
                return {"raw": said[:300], "runner": runner, "resumes_at": "",
                        "pct": pct}
    return None


def _terminal_error(root: str, item_id: int) -> str:
    """The sentence to fail this run with, or "" if it has not errored out.

    Read off the CLI's own terminal event, so it carries the CLI's words - "Failed to authenticate: OAuth session expired" is an actionable line, and
    a generic 'the agent stopped' is not.
    """
    final = _final_event(root, item_id)
    if not final:
        return ""
    subtype = str(final.get("subtype") or "")
    said = str(final.get("text") or "").strip()
    errored = final.get("is_error") is True or subtype in _ERROR_SUBTYPES
    if not errored and subtype and subtype != "success":
        # Some builds report an auth/setup failure as a plain result with no
        # error flag at all; the CLI's own wording is the only signal left.
        # Gated on the subtype NOT being success, because an agent reporting
        # ABOUT auth - "failed to authenticate against the test fixture, so I
        # stubbed it" - is a run that worked, and reaping it throws the work
        # away over a sentence.
        low = said.lower()
        errored = low.startswith("failed to authenticate") or (
            "oauth" in low and "expired" in low)
    if not errored:
        return ""
    return (f"the session ended in error ({subtype or 'error'})"
            + (f": {said[:400]}" if said else "")
            + " - it was not going to do anything else, so it was reaped")


def _send(entry: dict, text: str) -> bool:
    """Push a user turn into a live agent, from inside the watchdog.

    dispatch.steer() is the public path and takes the registry lock; the
    watchdog is already inside its own critical section, so this is the same
    write without the re-entry.
    """
    if not entry.get("steerable", True) or entry.get("stdin_closed"):
        return False
    try:
        entry["stdin"].write(_user_msg(text).encode("utf-8"))
        entry["stdin"].flush()
        return True
    except (OSError, AttributeError):
        return False


def _holder_item(root: str, item_id: int) -> Optional[int]:
    """Which item a chained run's death actually belongs to.

    MEASURED (EXIT 67, item 27): a run dispatched on #4 chains through
    queue_claim_next to #35, #13, #42, #46 and dies at the runtime ceiling
    mid-#46. The old code banked the kill against `item_id` (#4) unconditionally
    - even though #4 had called queue_complete and closed hours earlier. #4,
    #35, #13 and #42 each needed a manual re-close after being falsely failed.

    The run's actor stamp (``agent:item-<item_id>``) is shared by every item it
    claims, so the still-open ones (status='dispatched') are exactly the work
    this process has not yet settled. The LAST of those - highest id among
    open claims, since claim_next only ever claims forward - is what the
    process is holding when it dies. If nothing is open under that actor, fall
    back to `item_id` itself only if IT is still 'dispatched' (a run that
    never claimed anything, the ordinary case). If neither holds, the run has
    already banked everything it touched and there is nothing to fail -
    returning None so the caller does not stamp a closed item.
    """
    try:
        open_claims = _open_claims(root, item_id)
    except Exception:
        open_claims = []
    if open_claims:
        return int(max(open_claims, key=lambda r: int(r["id"]))["id"])
    try:
        if _queue.get(root, item_id)["status"] == "dispatched":
            return item_id
    except LookupError:
        pass
    return None


def _trip(root: str, item_id: int, entry: dict, reason: str,
          recoverable: bool = True) -> None:
    """A ceiling the agent blew through: stop the tree and BANK what it wrote.

    THE KILL USED TO THROW THE WORK AWAY. MEASURED: an item was killed at $7.17
    against a $5 ceiling having already written every file it was asked for - player.tscn, player_controller.gd and two more, all on disk and all correct.
    The money was spent, the deliverables existed, and the item went to `failed`
    with its result replaced by the kill reason. A human had to go and look at
    the filesystem to find out that the run had actually succeeded.

    So the result now leads with the fact that this was a STOP rather than a
    fault, and `set_status` appends the harness's own observed-writes record
    underneath it - the list a human, or the reopened agent, needs in order to
    pick the work up rather than repeat it.
    """
    _kill_tree(entry["proc"].pid)
    entry["stop_reason"] = reason
    # THE RUN'S OWN LAST WORDS. A kill replaced the result note wholesale, so
    # an agent that had already diagnosed its own problem correctly, "the
    # export template is missing, I cannot build", had that sentence deleted
    # and replaced with the harness's guess about why it stopped. The harness
    # knows why IT intervened; only the agent knows what it was doing.
    said = _last_words(root, item_id)
    reason = reason + (f"\n\nTHE RUN'S OWN LAST WORDS, kept because the "
                       f"harness's reason above is about the INTERVENTION and "
                       f"this is about the WORK:\n\n{said}" if said else "")
    note = reason
    if recoverable:
        note = (reason + "\n\nSTOPPED, NOT FAILED. The ceiling ended this run; "
                "it is not a report that the work is wrong. Anything listed "
                "below EXISTS ON DISK and was written by this run. Read it "
                "before reopening: the next agent should continue from these "
                "files, not regenerate them.")
    # ATTRIBUTE THE KILL TO WHAT THE RUN WAS ACTUALLY HOLDING, not to
    # `item_id` (the item this run was originally dispatched on). A chained
    # run may have long since closed `item_id` and be several claims deep -
    # see _holder_item. `holder is None` means every item this run ever
    # touched is already settled; the kill has nothing left to fail.
    holder = _holder_item(root, item_id)
    if holder is not None:
        try:
            _queue.set_status(root, holder, "failed", result=note)
        except LookupError:
            holder = None
        else:
            # ANNOUNCE THE KILL. set_status never emits (by design - see
            # queue.complete), and _reap skips complete() because the item is no
            # longer 'dispatched' - so every ceiling kill was a failure with no
            # item.failed event: no bell, no webhook, no auto-reopen, an item that
            # just sat there. item.failed is in the default notify kinds; the most
            # expensive failures this system has should be the loudest, not the
            # only silent ones.
            try:
                _queue.emit_terminal(root, holder)
            except Exception:
                pass
    _reap(root, item_id, entry, entry["proc"].poll())


def _last_words(root: str, item_id: int, cap: int = 1200) -> str:
    """The agent's own final text, for a note the harness is about to write.

    Best-effort and deliberately quiet: this runs inside a kill path, and a
    run whose log cannot be read must still be banked. "" is the honest answer
    when there is nothing to quote.
    """
    try:
        final = _final_event(root, item_id) or {}
    except Exception:                                             # noqa: BLE001
        return ""
    for key in ("result", "text", "message", "summary"):
        said = str(final.get(key) or "").strip()
        if said:
            return said[:cap]
    return ""


def _watch_completion(root: str, item_id: int, poll_s: float = 2.0,
                      exit_grace_s: float = 90.0) -> None:
    """Close the agent's stdin once it has queue_complete'd, so the waiting
    process reaches EOF and exits - then make SURE it exits. EOF alone proved
    unreliable (agents wedged on child MCP servers piled up 14 orphaned
    claude.exe at peak), so after a grace period the process tree is killed;
    the item is already done, nothing of value is lost.

    This is also the wall clock. The kill grace above only starts once the item
    ALREADY reached done/failed, which is no help against the failure that
    actually costs money: an agent that never self-reports and runs all night.
    Runtime and cost are checked every poll from the moment it spawned.

    And it is where a finished run is BANKED (_reap). It used to be the
    dashboard's GET that did that; a read handler is the wrong owner, and an
    agent whose dashboard nobody had open never got settled at all. The lock is
    held only long enough to look the entry up - every DB and process call below
    happens outside it, or _reap (which takes the lock itself) would deadlock."""
    with _lock:
        watched = _live.get(item_id)
    if watched is None:
        return
    while True:
        time.sleep(poll_s)
        with _lock:
            entry = _live.get(item_id)
        # Bound to THIS run, not to the item id: a re-dispatch of the same item
        # installs a new entry, and a watchdog that kept going would bank the
        # successor's process against the predecessor's project.
        if entry is None or entry is not watched:
            return
        code = entry["proc"].poll()
        if code is not None:
            _reap(root, item_id, entry, code)
            return

        # The ceilings, enforced from spawn - not from completion.
        #
        # NOTHING RUNS UNBOUNDED. The project's max_runtime_s is settable to 0,
        # which used to mean "no wall clock at all" - an agent that never
        # self-reports then runs until someone notices, which on a machine left
        # alone overnight is the single most expensive failure this system can
        # have. 0 now means the hard cap, not infinity.
        limit_s = int(entry.get("max_runtime_s") or 0) or HARD_RUNTIME_S
        elapsed_s = time.monotonic() - entry["started_at"]
        if elapsed_s >= limit_s:
            _trip(root, item_id, entry,
                  f"killed: exceeded the {limit_s // 60}-minute runtime limit")
            return

        # GRIPE 40(b) - LAND WHAT YOU HAVE. Fired once per checkpoint per run
        # (entry["budget_steered"] tracks which ones already went out), so a
        # 2-second poll does not repost the same steer a dozen times before
        # the agent's current step ends and it can read the inbox.
        steered = entry.setdefault("budget_steered", set())
        for pct in _runlimits.LAND_WHAT_YOU_HAVE_CHECKPOINTS:
            if pct in steered:
                continue
            if elapsed_s < limit_s * pct:
                continue
            steered.add(pct)
            try:
                from bgate_core.board import steerbox as _steerbox

                _steerbox.post_long(
                    root, item_id,
                    _runlimits.land_what_you_have_text(elapsed_s, limit_s, pct),
                    by="harness:budget")
            except Exception:
                pass

        # HUNG, as distinct from slow. A wedged agent - one whose MCP child
        # died holding the pipe - is alive, costs nothing more, and will sit
        # there occupying a concurrency slot until the wall clock finally fires
        # half an hour later. Silence is measured against real output (the log
        # AND files under .bgate_out / game assets) precisely so that a 30-minute
        # atomic image batch, which writes nothing until it returns, is not
        # mistaken for a corpse.
        silent = _last_output_age_s(root, entry)
        if silent is not None and silent >= STALL_S:
            # THE IN-FLIGHT-TOOL GRACE. With peers live, the age above is the
            # run's own log only, and a log goes quiet for the whole of a
            # long atomic MCP call. The tool_use event at issue time is the
            # run's own proof it is working, so an open call defers to the
            # hard runtime ceiling instead of reading as a hang.
            tool = _in_flight_tool(root, item_id)
            if tool:
                if not entry.get("stall_grace_logged"):
                    entry["stall_grace_logged"] = True
                    try:
                        from bgate_core.board import activity as _act

                        _act.log(root, "dispatch",
                                 f"item {item_id}: silent {silent // 60}m but "
                                 f"inside a {tool} call, letting it run",
                                 ref=str(item_id))
                    except Exception:
                        pass
            else:
                # HUNG AND EXITED ARE DIFFERENT DEATHS, and this branch used to
                # assert the first without checking for the second. MEASURED: a
                # session that exited cleanly after 20 SECONDS was banked as
                # "no output of any kind for 25 minutes - the session was
                # hung", because silence is measured against the log and a
                # finished process writes nothing either. The run's own correct
                # account of itself was overwritten by a diagnosis that was
                # false in both halves.
                #
                # A dead process is reaped, not tripped: _reap banks the exit
                # code and the agent's own final message. Only a process that
                # is genuinely still alive and genuinely silent is a hang.
                code = entry["proc"].poll()
                if code is not None:
                    _reap(root, item_id, entry, code)
                    return
                _trip(root, item_id, entry,
                      f"killed: still running and silent for {silent // 60} "
                      "minutes - no log line, no file written, and no MCP "
                      "call in flight. This is a HANG (the process was alive "
                      "when it was killed), not a crash and not a clean exit")
                return
        # Renew what this run holds. It lives here rather than in status()
        # because a lease must not depend on somebody having the dashboard open.
        try:
            _assets.heartbeat(root, f"item-{item_id}")
        except Exception:
            pass

        # A RUN THAT ALREADY FAILED IS NOT STILL WORKING.
        #
        # The CLI reports a terminal error - expired OAuth, max turns, an
        # execution error - as a result event and then goes right back to
        # waiting on the stdin we deliberately hold open for steering. Nothing
        # else here notices: the item stays 'dispatched', the process stays
        # alive, and the board says "thinking" for however long the runtime
        # ceiling is (half an hour by default, or forever with no ceiling) over
        # a session that is never going to do anything again. An expired login
        # then reads to the user as a hung dashboard.
        #
        # Only ERROR results settle a run. A successful result event without a
        # queue_complete is an agent pausing mid-work - steerable, and settling
        # that would break the channel this whole file exists to keep open.
        if not entry.get("stdin_closed") and not entry.get("stop_reason"):
            failure = _terminal_error(root, item_id)
            if failure:
                _trip(root, item_id, entry, failure)
                return
        if not entry.get("stdin_closed"):
            try:
                if _queue.get(root, item_id)["status"] in ("done", "failed"):
                    # THE PICKUP LOOP KEEPS THE PIPE OPEN. A worker that called
                    # queue_claim_next before completing its item is still
                    # working - closing stdin here would kill it mid-claim,
                    # which turns the sanctioned loop into a trap. The run's
                    # ceilings (runtime, stall, cost) still bound the whole
                    # session, so this is not an escape from any limit.
                    # LAND THE FINISHED ITEM NOW, not when the process exits.
                    # MEASURED (dungeon-weaver #4): the agent completed,
                    # claimed #7 and ended its turn; the commit waited on an
                    # exit that the open claim held off, the tree stayed
                    # dirty, and every other dispatch was refused while the
                    # human got a "commit first" dialog.
                    _commit_settled(root, item_id, entry)
                    claims = _open_claims(root, item_id)
                    if claims and _turn_ended(entry):
                        # A claimant whose turn ENDED is waiting on stdin,
                        # not working. One nudge to start the claim; idle
                        # again after that, the pipe closes and _reap
                        # requeues the claim for a fresh dispatch.
                        nudged = entry.get("claim_nudged_at")
                        if nudged is None:
                            ids = ", ".join(f"#{c['id']}" for c in claims)
                            if _send(entry, f"You claimed {ids} and ended your "
                                            "turn. Start it now, or stop: an "
                                            "idle claim is requeued."):
                                entry["claim_nudged_at"] = time.monotonic()
                                entry["claim_nudge_log"] = _log_size(entry)
                                continue
                            claims = []
                        elif (_log_size(entry) != entry.get("claim_nudge_log")
                              or time.monotonic() - nudged >= CLAIM_IDLE_S):
                            claims = []
                    elif claims:
                        entry.pop("claim_nudged_at", None)
                    if claims:
                        continue
                    try:
                        entry["stdin"].close()
                    except OSError:
                        pass
                    entry["stdin_closed"] = True
                    entry["eof_at"] = time.monotonic()
            except LookupError:
                return
            continue
        # Codex consumes its prompt through stdin and closes it before doing
        # any work. That EOF is not completion: only arm the exit grace once
        # its queue item has actually finished.
        if entry.get("runner") == "codex" and not entry.get("stop_reason"):
            try:
                if _queue.get(root, item_id)["status"] not in (
                        "done", "failed", "cancelled", "review", "integrating"):
                    continue
                if _open_claims(root, item_id):
                    continue
            except LookupError:
                return
        # stdin closed: give the process the grace period, then kill its
        # whole tree (the agent's own MCP-server children orphan too).
        # setdefault matters: another path (stop, a manual sweep) may close
        # stdin FIRST without stamping eof_at - without this, the default
        # re-evaluated to now() every pass and the kill NEVER fired (the
        # observed doom-loop zombie).
        entry.setdefault("eof_at", time.monotonic())
        if time.monotonic() - entry["eof_at"] >= exit_grace_s:
            _kill_tree(entry["proc"].pid)
            # Do NOT return: the next pass sees the dead process and banks the
            # run. Returning here left the entry in _live with a corpse in it,
            # which is exactly the stuck row this file keeps growing scars over.
            entry["eof_at"] = time.monotonic()


CLAIM_IDLE_S = 120.0


def _log_size(entry: dict) -> int:
    try:
        return os.path.getsize(entry.get("log") or "")
    except OSError:
        return -1


def _turn_ended(entry: dict) -> bool:
    """True when the run's last stream event is a result: the session ended
    its turn and is waiting on stdin, whatever it holds."""
    try:
        with open(entry.get("log") or "", "rb") as fh:
            fh.seek(max(0, os.path.getsize(fh.name) - 65536))
            tail = fh.read().decode("utf-8", "replace")
    except OSError:
        return False
    for line in reversed(tail.splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            return json.loads(line).get("type") == "result"
        except ValueError:
            return False
    return False


def _commit_settled(root: str, item_id: int, entry: dict) -> None:
    """Commit once per newly settled item of this run (its own item, then any
    it claimed and completed), so finished work lands while the run goes on."""
    try:
        ids = {item_id} | {int(r["id"]) for r in _queue.claimed_by(
            root, f"agent:item-{item_id}")
            if r.get("status") in ("done", "failed", "review")}
    except Exception:
        ids = {item_id}
    seen = entry.setdefault("committed_settled", set())
    if ids <= seen:
        return
    seen |= ids
    _auto_commit(root, item_id, entry)


def _open_claims(root: str, item_id: int) -> list[dict]:
    """Items this run claimed via queue_claim_next and has not yet settled.

    The claim stamp is the actor column (agent:item-<original id>), written by
    queue.claim_next in the MCP server process - the DB is the only channel the
    two processes share, which is why this is a query and not a field on the
    _live entry. Best-effort: an unreadable DB answers 'no claims', which errs
    toward closing a session rather than keeping a corpse alive.
    """
    try:
        return _queue.claimed_open(root, f"agent:item-{item_id}")
    except Exception:
        return []


def run_record_path(root: str, item_id: int) -> Path:
    """Where a finished run's git fingerprint lives (see :func:`_finalize`)."""
    return Path(root) / ".bgate" / "agents" / f"item-{item_id}.run.json"


def read_run_record(root: str, item_id: int) -> dict:
    try:
        return json.loads(run_record_path(root, item_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _finalize(root: str, item_id: int, entry: dict) -> None:
    """Bank what the run cost and what it touched, exactly once.

    What the runner said the run cost lands on the run's own row, and nowhere
    else: nothing sums it across runs. What a night of fan-out actually cost is
    a question for the provider account.

    The fingerprint is the other half of revert: hashes of every path this run
    changed, taken the moment it ended. Revert compares against it and refuses
    rather than discarding an edit someone made afterwards."""
    if entry.get("finalized"):
        return
    entry["finalized"] = True
    try:
        final = read_activity(root, item_id).get("final") or {}
        cost = final.get("cost")
        turns = final.get("turns")
        if turns:
            _queue.set_run_fields(root, item_id, num_turns=int(turns))
        if isinstance(cost, (int, float)) and cost > 0:
            # WHAT THE RUNNER SAID THIS RUN COST, on the run's own row and on
            # the item, and nowhere else. Set, not accumulated: one run, one
            # number. Nothing sums it across runs, this product keeps no
            # ledger and holds no budget, and what the account was actually
            # charged is the provider's to report.
            _queue.set_run_fields(root, item_id, total_cost_usd=float(cost))
            entry["cost_usd"] = float(cost)
            _agentreg.set_cost(root, item_id,
                               getattr(entry.get("proc"), "pid", 0) or 0,
                               float(cost))
    except Exception:
        pass
    base = entry.get("base_commit") or ""
    if not base:
        return
    try:
        scope = _git.touched(entry.get("cwd") or root, base)
        if scope["available"]:
            record = {"base_commit": base, "branch": entry.get("branch", ""),
                      "worktree": entry.get("worktree", ""),
                      "paths": _git.fingerprint(entry.get("cwd") or root,
                                                scope["paths"])}
            run_record_path(root, item_id).write_text(
                json.dumps(record), encoding="utf-8")
    except Exception:
        pass
    integration_mode = str(entry.get("dispatch_mode") or "structured")
    if entry.get("worktree") and integration_mode == "chaos":
        prepared = _git.prepare_worktree(
            root, item_id, entry["worktree"], base,
            seat=str(entry.get("seat") or ""))
        try:
            record = read_run_record(root, item_id)
            record["integration"] = prepared
            run_record_path(root, item_id).write_text(
                json.dumps(record), encoding="utf-8")
        except (OSError, ValueError, TypeError) as exc:
            from bgate_core.board import activity as _activity
            _activity.log(root, "dispatch",
                          f"item {item_id}: run record not updated ({exc})",
                          seat=str(entry.get("seat") or ""))
        try:
            current = _queue.get(root, item_id)
        except LookupError:
            return
        if prepared.get("pending"):
            from bgate_ui.agents import directorsession as _director
            _director.request_integration(root, item_id)
        elif current.get("status") == "integrating":
            if prepared.get("integrated"):
                _queue.complete(root, item_id, result=current.get("result") or "")
            else:
                _queue.complete(
                    root, item_id,
                    result="Chaos integration preparation failed: "
                           + str(prepared.get("reason") or "unknown error"),
                    failed=True)
    elif not entry.get("worktree"):
        _auto_commit(root, item_id, entry)


def _capture_proof(root: str, item_id: int) -> None:
    """A finished on-screen ticket gets a frame the HARNESS took.

    USER DIRECTIVE (2026-10-03): image evidence wherever it applies, and the
    agent's own word is not evidence. In a thread: booting vite and Chromium
    takes seconds and the reap must not wait on it."""
    try:
        from bgate_core.board import proof as _proof
        item = _queue.get(root, item_id)
        if (str(item.get("seat") or "") not in _proof.VISIBLE_SEATS
                or item.get("status") not in ("done", "review")
                or not _flag(root, "proof.auto_capture", "BGATE_PROOF_CAPTURE")):
            return
    except Exception:
        return

    def run() -> None:
        try:
            got = _proof.capture(root, item_id)
            from bgate_core.board import activity as _act
            _act.log(root, "proof", f"item {item_id}: "
                     + (f"screenshot {got['path']}" if got.get("ok")
                        else f"no screenshot ({got.get('error')})"), ref=str(item_id))
        except Exception:
            pass

    threading.Thread(target=run, name=f"proof-{item_id}", daemon=True).start()


def _land_finished(root: str, limit: int = 40) -> bool:
    """Commit what FINISHED items left in the tree, before refusing a dirty one.

    MEASURED (dungeon-weaver, 2026-10-02): runs whose watchdog died with a
    dashboard - a restart, a killed server - completed their items and never
    committed, so the next dispatch hit the dirty-tree floor and the human got
    a "commit first" dialog over work the board itself had finished. Each
    recently settled item with no live run gets its attributed paths committed
    under its own number, the same commit its run would have made."""
    try:
        with _lock:
            live = set(_live)
        rows = [r for r in _queue.list_items(root)
                if r.get("status") in ("done", "review")
                and int(r["id"]) not in live]
    except Exception:
        return False
    rows.sort(key=lambda r: str(r.get("updated_at") or ""), reverse=True)
    from bgate_core.store import provenance as _prov
    last = _last_writers(root)
    landed = False
    for row in rows[:limit]:
        dirty = set(_git.dirty(root).get("paths") or [])
        if not dirty:
            break
        item_id = int(row["id"])
        owner = f"item-{item_id}"
        # ONLY what the hook saw THIS item write LAST, or a tool registered
        # against it that no hook-observed run touched since. Never the
        # seat-lane fallback (a human's edit in the lane), and never a file
        # some later run rewrote: MEASURED, #13 (live) edited tunables.ts and
        # it landed as "item #8" because #8 had written it an hour before.
        try:
            declared = _prov._with_sidecars(
                {p for p, who in last.items() if who == owner}
                | {p for p in _prov._artifact_paths(root, work_item_id=item_id)
                   if p not in last})
        except Exception:
            continue
        mine = sorted(p for p in dirty
                      if p in declared or any(p.startswith(d.rstrip("/") + "/")
                                              for d in declared))
        if not mine:
            continue
        seat = str(row.get("seat") or "")
        made = _git.commit_paths(
            root, mine, f"bgate: item #{item_id}" + (f" [{seat}]" if seat else "")
            + " - landed by the harness after its run lost its watchdog")
        landed = landed or bool(made.get("ok"))
    return landed


def _without_live_writes(root: str, state: dict) -> dict:
    """The dirty-tree state minus files a STILL-RUNNING item wrote last.

    MEASURED (adoore-island, 2026-10-02): three agents started on a clean
    tree, the narrative run wrote design/dm/ and content/, and from that
    second every other ready ticket was reserved and released on each tick,
    "dispatch refused after reserve", until that one run finished. A live
    run's own files are attributable (the hook logged the write) and land
    in that run's commit when it settles, which is exactly the separation
    the refusal exists to protect. Anything else dirty, a human's edit, a
    file no hook saw, still stops the board.
    """
    try:
        with _lock:
            live = {f"item-{i}" for i, e in _live.items()
                    if e["proc"].poll() is None}
        if not live:
            return state
        last = _last_writers(root)
    except Exception:
        return state
    rest = [p for p in state["paths"] if last.get(p) not in live]
    return {**state, "paths": rest, "dirty": bool(rest)}


def _last_writers(root: str) -> dict[str, str]:
    """path -> the owner whose hook-observed write to it is the newest."""
    from bgate_core.store import provenance as _prov, writelog as _wl
    newest: dict[str, tuple[str, str]] = {}
    folder = _wl.path_for(root, "x").parent
    for log in folder.glob("*.jsonl") if folder.is_dir() else []:
        owner = log.stem
        for rec in _wl.entries(root, owner):
            rel = _prov._norm(rec.get("path"))
            stamp = str(rec.get("t") or "")
            if rel and stamp >= newest.get(rel, ("", ""))[0]:
                newest[rel] = (stamp, owner)
    return {p: who for p, (_, who) in newest.items()}


def _auto_commit(root: str, item_id: int, entry: dict) -> None:
    """Commit this run's own files, so the NEXT dispatch is not refused.

    THE DEADLOCK. Nothing in this system committed anything, and dispatch
    refuses a dirty tree by default - so the first agent to write a file
    blocked every later dispatch, permanently, with a 20-second retry loop.
    `dirty_tree` is a FLOOR refusal, so it stopped the whole board rather than
    one item. Measured consequence: an overnight queue of thirty items woke up
    with three done, twenty-six never started, and the autopilot toggle still
    green.

    ONLY THIS RUN'S PATHS, and "this run's" USED TO MEAN "everything that
    changed since its boundary commit" - which is correct on a board running
    one agent and is `git add -A` on a board running three. Measured in the
    benchmark projects' own history: `bgate: item #1 [art]` carried nine .wav
    files the AUDIO seat delivered concurrently under item #2, and
    `bgate: item #6 [qa]` carried scripts/board_view.gd, scripts/hud.gd and
    scenes/main.tscn. Git then attributes an audio delivery to an art item,
    which destroys the one thing a multi-agent board is for.

    So the scope is now git's list INTERSECTED WITH ATTRIBUTION
    (bgate_core.store.provenance): what the hook observed this owner write, what a
    tool registered against this work item, the engine sidecars of both, and -
    for what none of those claim, which is every file a program the agent RAN
    produced - the seat lane. A path in another seat's lane is left; a path no
    lane covers goes here, so the deadlock below still cannot come back through
    a file with no owner.

    WHAT IS LEFT BEHIND IS SAID OUT LOUD. A path dropped in silence is the same
    class of lie as a path wrongly swept, and the next dispatch's dirty-tree
    refusal is where a human meets it.

    Skipped for a worktree run: those already live on their own branch, which
    is the isolation this exists to substitute for. Best effort throughout - the work is on disk either way, and a failed commit must never turn a
    finished run into a failed one.
    """
    if entry.get("worktree"):
        return
    if not _flag(root, "dispatch.auto_commit", "BGATE_AUTO_COMMIT"):
        return
    base = entry.get("base_commit") or ""
    try:
        from bgate_core.board import activity as _act
        from bgate_core.store import provenance as _prov

        scope = _git.touched(root, base)
        if not scope.get("available") or not scope.get("paths"):
            return
        seat = str(entry.get("seat") or "")
        split = _prov.attribute(root, item_id, seat, scope["paths"],
                                since=str(entry.get("started_wall") or ""))
        if split["left"]:
            _act.log(root, "dispatch",
                     f"item {item_id}: left {len(split['left'])} file(s) "
                     "uncommitted - " + "; ".join(
                         f"{one['path']} ({one['why']})"
                         for one in split["left"][:6]),
                     ref=str(item_id))
        if not split["mine"]:
            return
        # ITEM 32: name every item this RUN carried, not just the one it was
        # dispatched on. A chained run (queue_claim_next) may have completed
        # several items under this process's clock, and all of their files
        # land in the same commit - attributing it to only the first id is
        # how #13's and #44's work got committed as "item #4".
        try:
            ids = sorted({item_id, *(int(r["id"])
                                     for r in _queue.claimed_by(
                                         root, f"agent:item-{item_id}"))})
        except Exception:
            ids = [item_id]
        tag = " ".join(f"#{i}" for i in ids)
        made = _git.commit_paths(
            root, split["mine"],
            f"bgate: item {tag}" + (f" [{seat}]" if seat else "")
            + " - committed by the harness so the board keeps moving")
        if made.get("ok"):
            _act.log(root, "dispatch",
                     f"item {item_id}: committed {len(made['committed'])} "
                     f"file(s) as {made['commit'][:8]}", ref=str(item_id))
            _notify_peer_seats(root, item_id, made.get("committed") or [])
        else:
            # Said out loud: the next thing anybody sees is a stopped board.
            _act.log(root, "dispatch",
                     f"item {item_id}: could not commit its files - "
                     f"{str(made.get('reason') or 'unknown')[:300]}",
                     ref=str(item_id))
    except Exception:
        pass


def _notify_peer_seats(root: str, item_id: int, committed_paths: list) -> None:
    """GRIPE 39c. Warn every OTHER live agent whose seat lanes just moved.

    THE GAP. An item's auto-commit can land inside another RUNNING agent's own
    write_globs - two art items sharing ``game/assets/**``, say - and nothing
    told the still-running one its files just changed under it. It kept
    working off what it read at the start of its turn, and its own result
    landed on top of the peer's, or contradicted it, with neither agent aware
    the other had moved.

    Read ``_live`` directly (not queue.list_items) because the question is
    "which agents does THIS PROCESS actually have a pipe to steer", which is
    exactly what ``_live`` is - see the module docstring on why steering has
    to go through here rather than the MCP server.

    Best-effort throughout: a steer that fails to post costs a peer a warning,
    not the landing that triggered it.
    """
    if not committed_paths:
        return
    try:
        from bgate_core.board import seats as _seats, steerbox as _steerbox
    except Exception:
        return
    try:
        roles = _seats.roles_for(root)
    except Exception:
        return
    rel_paths = [str(p).replace("\\", "/").lstrip("/") for p in committed_paths]
    for other_id, entry in list(_live.items()):
        if int(other_id) == int(item_id):
            continue
        try:
            if entry["proc"].poll() is not None:
                continue
        except Exception:
            continue
        other_seat = str(entry.get("seat") or "")
        cfg = roles.get(other_seat) or {}
        globs = cfg.get("write_globs") or []
        if not globs:
            continue
        try:
            hit = [p for p in rel_paths
                   if any(_seats._glob_re(g).match(p) for g in globs)]
        except Exception:
            hit = []
        if not hit:
            continue
        try:
            _steerbox.post(
                root, int(other_id),
                f"peer #{item_id} landed {', '.join(hit[:5])}"
                + (f" (+{len(hit) - 5} more)" if len(hit) > 5 else "")
                + "; re-read before you write",
                by="dispatch", note="peer-landing")
        except Exception:
            pass


def _final_event(root: str, item_id: int) -> dict:
    """The CLI's terminal ``result`` event for this run, or {}."""
    try:
        return read_activity(root, item_id, limit=0).get("final") or {}
    except Exception:
        return {}


def _exit_verdict(root: str, item_id: int, code, entry: dict) -> tuple[str, str]:
    """What a dead process means for its item.

    EXIT 0 IS NOT SUCCESS. A `claude` that dies on startup, gets killed by the
    OS, or does nothing at all can still exit 0 - and marking that 'done'
    silently books work nobody did, on an item nobody will ever look at again.
    The evidence that a run happened is the CLI's own terminal ``result`` event:
    exited 0 AND self-reported = done; exited 0 saying nothing = a session with
    nothing to account for, which is a failure and has to read like one.
    """
    stopped = entry.get("stop_reason")
    if stopped:
        return "failed", stopped
    final = _final_event(root, item_id)
    said = str(final.get("text") or "").strip()
    tail = f"; its last words: {said[:400]}" if said else ""
    if code != 0:
        return "failed", f"session exited {code} without self-reporting{tail}"
    if not final:
        return "failed", ("session exited 0 without ever reporting a result - "
                          "nothing was accounted for, so this is not done "
                          "(a crashed or no-op run looks exactly like this)")
    if final.get("subtype") != "success":
        return "failed", (f"session ended as {final.get('subtype')!r} without "
                          f"self-reporting{tail}")
    return "done", ("session exited cleanly and reported success without calling "
                    f"queue_complete{tail}")


def _reap(root: str, item_id: int, entry: dict, code) -> dict:
    """Bank a run whose process is gone - exactly once - and retain the result.

    The ONE place a finished run writes its item status. It used to live in
    status(), i.e. in the dashboard's GET: two concurrent polls raced each other
    through the same transition, and a headless run was never settled at all.
    """
    with _lock:
        if entry.get("reaped"):
            return _finished_row(root, item_id)
        entry["reaped"] = True
        if _live.get(item_id) is entry:
            del _live[item_id]
    for key in ("handle", "stdin"):
        try:
            entry[key].close()
        except Exception:
            pass
    outcome, result = _exit_verdict(root, item_id, code, entry)
    # ITEM 28 (EXIT 67): a session frozen on the account's usage limit used to
    # bank as a plain 'failed' with no signal beyond the card's last message -
    # a human had to open the run and read it to learn the CLI, not the work,
    # was the problem. Caught here off the run's own final words: the item
    # goes back to 'queued' (it did not fail, it never got to run) and the
    # runner is floored so autopilot stops re-feeding it into the same wall.
    usage = None
    if outcome != "done":
        usage = detect_usage_limit(result, runner=str(entry.get("runner") or "claude"))
    try:
        # Only if the agent never spoke for itself: queue_complete's own result
        # is the better answer and must never be overwritten. Through complete()
        # rather than set_status so a session that exits cleanly without
        # self-reporting still lands in the approval gate instead of skipping it.
        if _queue.get(root, item_id)["status"] == "dispatched":
            if usage:
                _queue.set_status(
                    root, item_id, "queued",
                    result=(("LOGGED OUT" if usage.get("kind") == "auth"
                             else "USAGE LIMIT")
                            + " — not failed, requeued: " + usage["raw"]))
            else:
                try:
                    chaos = (entry.get("worktree") and
                             entry.get("dispatch_mode") == "chaos")
                except Exception:
                    chaos = False
                if chaos and outcome == "done":
                    _queue.set_status(root, item_id, "integrating", result=result)
                else:
                    _queue.complete(root, item_id, result=result,
                                    failed=(outcome != "done"))
    except LookupError:
        pass
    if usage:
        try:
            from bgate_ui.agents import autodeploy as _auto

            _auto.note_usage_limit(root, usage["runner"], usage.get("resumes_at") or "",
                                   usage["raw"], kind=usage.get("kind") or "usage")
        except Exception:
            pass
    # CLAIMS DIE WITH THE RUN, BUT THE WORK DOES NOT. An item the agent claimed
    # (queue_claim_next) and never completed goes back on the board as 'queued'
    # rather than dying as a stranded 'dispatched' row - autodeploy re-dispatches
    # it fresh, and nothing about it was attempted enough to call it failed.
    try:
        for claimed in _open_claims(root, item_id):
            _queue.set_status(
                root, int(claimed["id"]), "queued",
                result=f"requeued: claimed by the agent on item {item_id}, "
                       "which exited before starting or finishing it")
    except Exception:
        pass
    _finalize(root, item_id, entry)
    if outcome == "done":
        _capture_proof(root, item_id)
    pid = getattr(entry.get("proc"), "pid", None)
    row = {"item_id": item_id, "state": "exited", "code": code,
           "pid": pid, "log": entry.get("log", ""), "ended_at": time.time(),
           "outcome": outcome, "result": result,
           "stopped_by": entry.get("stopped_by", ""),
           "final": _final_event(root, item_id)}
    # The row is CLOSED here and nowhere else. An open row is what the orphan
    # sweep and agentreg.reconcile() read as "this run died without being
    # banked", and this run has just been banked - leaving it open would have
    # the next dashboard start by failing an item that finished cleanly.
    try:
        _agentreg.finish(root, item_id, pid or 0, status=str(outcome),
                         result={k: row[k] for k in
                                 ("code", "outcome", "result", "stopped_by",
                                  "final")},
                         cost_usd=float(entry.get("cost_usd") or 0),
                         create=True)
    except Exception:
        pass
    _prune_feeds()
    # After the status write, so a subscriber that goes and reads the item sees
    # the state this event is describing rather than 'dispatched'. Emitted for
    # every exit including a kill: "the agent is gone" is the fact, and the item's
    # own item.done/item.failed says whether the work landed.
    # Tell autodeploy how this went. A runner that fails instantly on every
    # item (an expired CLI login is the observed case) otherwise burns the whole
    # queue to 'failed' inside ten minutes, because a dispatch that SPAWNS
    # counts as a success and never triggers a cooldown.
    try:
        from bgate_ui.agents import autodeploy as _auto

        _auto.note_run_ended(
            root, item_id, outcome,
            float(max(0.0, time.monotonic() - float(entry["started_at"])))
            if entry.get("started_at") else 0.0)
    except Exception:
        pass
    _emit(root, "agent.exited", ref=str(item_id),
          payload={"item": item_id, "outcome": outcome, "code": code,
                   "stopped_by": entry.get("stopped_by", ""),
                   "cost_usd": round(float(entry.get("cost_usd") or 0), 4),
                   # started_at is a monotonic stamp, so 0 means "not recorded"
                   # rather than "the epoch" - subtracting it would report the
                   # machine's uptime as the run's duration.
                   "seconds": (int(max(0.0, time.monotonic()
                                       - float(entry["started_at"])))
                               if entry.get("started_at") else 0),
                   "actor": entry.get("actor") or "",
                   "result": str(result or "")[:400]})
    try:
        from bgate_ui.agents import directorsession as _director
        _director.report_monitored_item(root, item_id)
    except Exception:
        pass
    return row


def sweep(root: str) -> dict:
    """Advance this project's bookkeeping - the WRITER half of status().

    status() is a pure read now, so something explicit has to bank runs whose
    process died, renew what live runs hold, and expire retained results. The
    per-run watchdog thread does it for anything this server spawned; this is
    the belt-and-braces pass a caller can run on a timer or at startup, and the
    only thing that un-strands items a previous server left behind.
    """
    root = str(root)
    project = _pkey(root)
    if _reconcile_due(project):
        _reconciled[project] = time.monotonic()
        reconcile(root)
    with _lock:
        entries = [(i, e) for i, e in _live.items()
                   if _pkey(e.get("root") or root) == project]
    reaped = []
    for item_id, entry in entries:
        code = entry["proc"].poll()
        if code is None:
            try:
                _assets.heartbeat(root, f"item-{item_id}")
            except Exception:
                pass
            continue
        _reap(root, item_id, entry, code)
        reaped.append(item_id)
    return {"reaped": reaped, "live": _live_count()}


def reconcile(root: str) -> dict:
    """Un-strand items left 'dispatched' by a dashboard that restarted.

    _live is the only record that a run exists and it dies with the server, so
    an item that was mid-flight when the dashboard went down stayed 'dispatched'
    FOREVER: not queued, not finished, absent from the agent table, and refused
    by dispatch() because it is 'not queued'. The run's own log outlives the
    process, so that is what the item is settled against - a log that ends in a
    success result is a run that finished and only lost its bookkeeping.
    """
    try:
        stranded = _queue.list_items(root, status="dispatched")
    except Exception:
        return {"settled": []}  # no project here (or no DB yet) - nothing to do
    settled = []
    adopted_items = {int(m["item_id"]) for m in _agentreg.open_runs(root)
                     if m.get("item_id") and _recent_progress(root, m)}
    for item in stranded:
        item_id = int(item["id"])
        with _lock:
            # _starting matters now that reconcile re-runs: an item between
            # queue.reserve() and its Popen is 'dispatched' with no _live entry,
            # no pid and no log yet - exactly what a stranded item looks like,
            # except it is seconds old and this process is mid-spawn on it.
            if item_id in _live or item_id in _starting:
                continue  # this server run owns it
        # STILL WORKING IS NOT STRANDED. reap_orphans now ADOPTS an inherited
        # agent that is making progress instead of killing it - but this pass
        # still settled its item as "the process did not survive", which is a
        # lie about a process that is generating art right now. The item then
        # failed, the follow-up router reopened it, and the next attempt paid
        # again for everything the first had already made. Observed on #357:
        # marked failed at 02:54:07, generated another sheet at 02:54:22.
        if item_id in adopted_items:
            continue
        # A CLAIMED ITEM IS NOT A RUN OF ITS OWN. Its log lives under the
        # CLAIMING item's id, so settling it against item-<id>.log below would
        # always read "no result" and fail work that was merely queued behind a
        # restart. If the claiming run is still alive (this server or adopted),
        # leave the claim alone; otherwise requeue it untouched.
        actor = str(item.get("actor") or "")
        if actor.startswith("agent:item-"):
            try:
                origin = int(actor.split("agent:item-", 1)[1])
            except ValueError:
                origin = 0
            with _lock:
                origin_live = origin in _live
            if origin and (origin_live or origin in adopted_items):
                continue
            try:
                _queue.set_status(
                    root, item_id, "queued",
                    result="requeued: claimed by another run that did not "
                           "survive a dashboard restart")
                settled.append({"item_id": item_id, "status": "requeued"})
            except Exception:
                pass
            continue
        final = _final_event(root, item_id)
        if final.get("subtype") == "success":
            outcome = "done"
            said = str(final.get("text") or "").strip()[:400]
            result = ("the dashboard restarted before this was banked; the "
                      "agent's log ends in success" + (f": {said}" if said else ""))
        else:
            outcome = "failed"
            result = ("stranded by a dashboard restart - the process did not "
                      "survive it and never reported a result")
        try:
            _queue.complete(root, item_id, result=result,
                            failed=(outcome != "done"))
        except Exception:
            continue
        # The watchdog that would have committed this run died with the old
        # dashboard; without this its files sit uncommitted and the next
        # dispatch is refused on a dirty tree.
        if outcome == "done":
            _auto_commit(root, item_id, {"seat": item.get("seat") or "",
                                         "base_commit": _git.head(root) or ""})
        settled.append({"item_id": item_id, "status": outcome})
    return {"settled": settled}


def _proc_identity(pid: int) -> dict:
    """``{"name", "started"}`` for a running pid, as much as this host can say.

    psutil answers both and is used when it is installed (it is NOT a declared
    dependency, so it can never be required); otherwise tasklist answers the
    name only. An empty dict means 'no such process, or unknowable' - and the
    sweep treats unknowable as 'do not touch'.
    """
    try:
        import psutil  # optional; see docstring
    except ImportError:
        psutil = None
    if psutil is not None:
        try:
            proc = psutil.Process(int(pid))
            return {"name": (proc.name() or "").lower(),
                    "started": round(float(proc.create_time()), 3)}
        except Exception:
            return {}
    if sys.platform != "win32":
        return {}
    try:
        out = subprocess.run(
            ["tasklist", "/FI", f"PID eq {int(pid)}", "/FO", "CSV", "/NH"],
            capture_output=True, text=True, creationflags=_NO_WINDOW,
            timeout=15).stdout
    except Exception:
        return {}
    return {"name": out.split(",")[0].strip('" ').lower()} if "," in out else {}


def _is_recorded_agent(pid: int, meta: dict) -> bool:
    """Is this pid still the process we spawned, or a stranger wearing its number?

    Killing anything whose image name starts with 'claude' is how you kill the
    user's OWN claude session: pids are recycled, and this ledger is best-effort
    (a crash can leave entries for processes that died hours ago). The process
    START TIME is the part a recycled pid cannot fake, so when the ledger
    recorded one it is the check that decides. Entries without it - written by
    an older build, or on a host where the start time was unreadable - fall back
    to the name check and stay explicitly best-effort.
    """
    live = _proc_identity(int(pid))
    name = str(live.get("name") or "")
    if not name.startswith("claude"):
        return False
    recorded = meta.get("proc_started") or meta.get("started")
    if recorded and live.get("started") is not None:
        return abs(float(live["started"]) - float(recorded)) < 1.0
    return True


def _kill_tree(pid: int) -> None:
    """Kill a process and its children (Windows: taskkill /T; else SIGKILL)."""
    try:
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                           capture_output=True, creationflags=_NO_WINDOW,
                           timeout=15)
        else:
            os.kill(pid, 9)
    except Exception:
        pass


def kill_all(root: str, *, reason: str = "", actor: str = "") -> dict:
    """THE KILL SWITCH. Stop every agent on this project, now, and keep it off.

    For the moment where something is wrong and you do not yet know what: a run
    editing files it should not, a delegation that multiplied, a bill climbing
    while you read this. It does four things in the order that matters, because
    doing them in any other order leaves a gap something can restart through:

      1. auto-deploy OFF, first - killing agents while the loop is still on is
         how you get a fresh one dispatched before the old one has finished
         dying;
      2. every live agent in THIS process killed by tree (stop(), so the item
         records that a human stopped it rather than 'exited without reporting');
      3. every recorded pid from ANY previous or parallel dashboard reaped - the ledger on disk outlives the process that wrote it, which is the
         whole reason orphans exist;
      4. anything still sitting in 'dispatched' settled, so the board does not
         claim work is running after this returns.

    Safe to call twice; safe to call with nothing running.
    """
    stopped, errors = [], []
    with _lock:
        live_ids = [k for k, e in _live.items() if e["proc"].poll() is None]

    auto = None
    try:
        from bgate_ui.agents import autodeploy as _autodeploy
        if _autodeploy.enabled(root):
            _autodeploy.set_enabled(root, False)
            auto = "auto-deploy turned off"
    except Exception as exc:  # never let the switch fail on a side concern
        errors.append(f"auto-deploy: {type(exc).__name__}: {exc}")

    for item_id in live_ids:
        try:
            result = stop(item_id, actor=actor or "the kill switch")
            (stopped if result.get("ok") else errors).append(
                item_id if result.get("ok") else f"#{item_id}: {result.get('error')}")
        except Exception as exc:  # one wedged pipe must not save the others
            errors.append(f"#{item_id}: {type(exc).__name__}: {exc}")

    orphans = {}
    try:
        orphans = reap_orphans(root)
    except Exception as exc:
        errors.append(f"orphan sweep: {type(exc).__name__}: {exc}")

    # The brainstorm room's thinking partners. They hold no tools and can write
    # nothing, so they are not agents in the sense the rest of this function
    # means - but they ARE spawned CLI processes on this project, and a kill
    # switch that leaves processes running is a kill switch nobody trusts twice.
    # Lazily imported and fully guarded: the emergency stop must not fail on a
    # module it only touches as a courtesy.
    thinking = []
    try:
        from bgate_ui.agents import brainsession as _brainsession

        thinking = _brainsession.stop_all(root).get("stopped") or []
    except Exception as exc:
        errors.append(f"brainstorm partners: {type(exc).__name__}: {exc}")

    # The console's director session too, and with more reason than the
    # brainstorm partner: that one can only talk, this one can act.
    try:
        from bgate_ui.agents import directorsession as _directorsession

        _directorsession.stop_all(root)
    except Exception as exc:
        errors.append(f"console director: {type(exc).__name__}: {exc}")

    settled = {}
    try:
        settled = reconcile(root)
    except Exception as exc:
        errors.append(f"reconcile: {type(exc).__name__}: {exc}")

    note = reason or "emergency stop"
    try:
        from bgate_core.board import activity as _activity
        _activity.log(root, "killswitch",
                      f"KILL SWITCH - {len(stopped)} agent(s) stopped, "
                      f"{len(orphans.get('killed') or [])} orphan(s) reaped: {note}",
                      actor=actor or None)
    except Exception:
        pass
    return {"ok": True, "stopped": stopped, "orphans": orphans.get("killed") or [],
            "settled": settled.get("cleared") or settled.get("settled") or [],
            "brainstorms": thinking,
            "autopilot": auto, "errors": errors, "reason": note}


"""How long an inherited agent may be silent before it is treated as stuck.

Generous on purpose. The cost of waiting is a process that idles a few more
minutes; the cost of being wrong the other way is killing live work, failing its
item, and paying a second time for everything it had already generated."""
AGENT_SILENT_AFTER_S = 600.0


def _recent_progress(root: str, meta: dict) -> bool:
    """Has this agent done anything lately? Any evidence counts.

    Three independent signals, because each can be absent for an innocent
    reason: an agent that has not yet written its manifest, an item whose row
    has not been touched since dispatch, a run that logs but does not write.
    Any ONE of them being fresh is enough to leave the process alone.
    """
    item_id = meta.get("item_id")
    if not item_id:
        return False

    # REUSE THE HEARTBEAT THAT ALREADY WORKS. The first version of this checked
    # the progress manifest, the ledger's start time and work_item.updated_at,
    # and got all three wrong: the manifest is optional, the ledger writes
    # `spawned_at` (not `started_at`), and a work_item row is NOT touched while
    # an agent runs - so a process generating a sheet every twenty seconds read
    # as silent. _last_output_age_s is purpose-built for exactly this question
    # and watches what actually moves: the agent's log plus file mtimes under
    # .bgate_out and the game assets.
    log_path = str(Path(root) / ".bgate" / "agents" / f"item-{int(item_id)}.log")
    age = _last_output_age_s(root, {"log": log_path})
    if age is not None:
        return age < AGENT_SILENT_AFTER_S

    # No observable output at all yet. A just-spawned agent has not written
    # anything, so fall back to how long ago it was spawned rather than calling
    # it stuck the moment it starts.
    try:
        spawned = float(meta.get("started_at") or meta.get("spawned_at") or 0.0)
    except (TypeError, ValueError):
        return False
    return bool(spawned) and (time.time() - spawned) < AGENT_SILENT_AFTER_S


def reap_orphans(root: str) -> dict:
    """Sweep agents orphaned by a previous server run.

    _live dies with the server process, but the spawned claude.exe trees do
    not - they sit waiting on a pipe nobody will ever close. The pids ledger
    survives restarts; anything in it that is not in the CURRENT _live and is
    still verifiably OUR agent process gets its tree killed. The items those
    orphans were working on are settled in the same pass (reconcile) - killing
    the process without settling the item just moves the strand somewhere
    else."""
    killed, cleared = [], []
    open_rows = _agentreg.open_runs(root)
    if not open_rows:
        _reconcile_quietly(root)
        return {"killed": [], "cleared": []}
    with _lock:
        live_pids = {e["proc"].pid for e in _live.values()}
    adopted = []
    for info in open_rows:
        pid = int(info.get("pid") or 0)
        if pid in live_pids:
            continue  # owned by this server run
        if _is_recorded_agent(pid, info):
            # AN ORPHAN IS A STUCK PROCESS, NOT AN INHERITED ONE. This used to
            # kill every recorded agent that was not in _live - and _live is
            # EMPTY at startup, which is the only time this runs. So restarting
            # the dashboard executed every agent then working, the follow-up
            # router reopened their items, and the next attempt re-bought art
            # the dead attempt had already paid for. Observed: item #357
            # generated a sheet at 02:36:20 and was reaped at 02:36:21, twice,
            # each lap spending again.
            #
            # A dispatched agent does not need this server: it is not waiting on
            # our stdin, it is working. Only the STEER pump needs the pipe, and
            # losing steerability is a far smaller harm than killing live work.
            # So: if it has shown progress recently, leave it alone, leave its
            # row open, and leave its item unsettled - it will finish and
            # settle itself, or fall quiet and be reaped by a later sweep.
            if _recent_progress(root, info):
                adopted.append({"pid": pid, "item_id": info.get("item_id")})
                continue
            _kill_tree(pid)
            killed.append({"pid": pid, "item_id": info.get("item_id")})
            _agentreg.finish(root, int(info.get("item_id") or 0), pid,
                             status="orphan", result={
                                 "outcome": "failed",
                                 "result": "orphaned by a previous dashboard "
                                           "and killed by the sweep"})
        else:
            _agentreg.finish(root, int(info.get("item_id") or 0), pid,
                             status="gone")
        cleared.append(pid)
    _reconcile_quietly(root)
    return {"killed": killed, "cleared": cleared, "adopted": adopted}


def _reconcile_quietly(root: str) -> None:
    """Reconcile at most once per RECONCILE_EVERY_S per project, never raising
    - reap_orphans runs at server startup and its return shape is a contract,
    so this cannot add keys or blow up on a directory that has no project in
    it."""
    project = _pkey(root)
    if not _reconcile_due(project):
        return
    _reconciled[project] = time.monotonic()
    try:
        reconcile(root)
    except Exception:
        pass


def steer(root: str, item_id: int, text: str) -> dict:
    """Inject a live user message into a running agent - course-correction
    without killing and re-dispatching. Lands as a new user turn mid-work."""
    text = (text or "").strip()
    if not text:
        return {"ok": False, "error": "steer text is empty"}
    with _lock:
        entry = _live.get(item_id)
        if not entry or entry["proc"].poll() is not None:
            return {"ok": False, "error": "no live agent for this item"}
        # NOT STEERABLE is a different fact from CHANNEL CLOSING, and saying the
        # wrong one sends the operator to wait for a message that can never
        # arrive. `codex exec` consumes stdin once, at launch; there is no live
        # channel to have closed.
        if not entry.get("steerable", True):
            return {"ok": False, "item_id": item_id, "runner": entry.get("runner"),
                    "error": f"the {entry.get('runner') or 'this'} runner takes "
                             "its prompt once at launch and has no live steer "
                             "channel - stop the item and re-dispatch it with "
                             "the correction in the brief"}
        if entry.get("stdin_closed"):
            return {"ok": False, "error": "agent is finishing; steer channel closed"}
        try:
            entry["stdin"].write(_user_msg(f"{STEER_MARKER}{text}").encode("utf-8"))
            entry["stdin"].flush()
        except OSError as exc:
            return {"ok": False, "error": f"agent not accepting input: {exc}"}
        import time as _time
        entry["steers"].append({"text": text, "sent_at": _time.time(),
                                "consumed_at": None})
    return {"ok": True, "item_id": item_id, "steers": len(entry["steers"])}


def steer_all(root: str, text: str) -> dict:
    """Say one thing to EVERY agent running right now.

    The case this exists for is the one where a correction is not about one
    item: the art direction changed, a file everybody is about to touch is
    moving, stop writing to the old path. Steering that agent by agent means
    opening four panels and retyping the same sentence four times, and the last
    one gets it a minute after the first.

    ONE REPORT PER AGENT, INCLUDING THE REFUSALS, because the failure mode of a
    broadcast is a partial one that reads as a whole one. A codex run takes its
    prompt at launch and has no steer channel; an agent finishing has already
    closed stdin. Both are reported by item, so "who did not get this" is
    answerable rather than assumed.

    Snapshot the ids under the lock and steer outside it: `steer` takes the same
    lock, and holding it across a fan-out would serialise every other caller
    behind the slowest pipe.
    """
    said = (text or "").strip()
    if not said:
        return {"ok": False, "error": "steer text is empty"}
    with _lock:
        ids = [int(i) for i, entry in _live.items()
               if entry.get("proc") and entry["proc"].poll() is None]
    sent, refused = [], []
    for item_id in sorted(ids):
        got = steer(root, item_id, said)
        (sent if got.get("ok") else refused).append(
            {"item_id": item_id, **({} if got.get("ok")
                                    else {"error": got.get("error") or "refused"})})
    return {"ok": True, "text": said, "live": len(ids),
            "sent": sent, "refused": refused,
            "count": len(sent), "refused_count": len(refused)}


def _scan_steer_echoes(entry: dict) -> None:
    """Mark steers consumed by finding their --replay-user-messages echoes.

    A steer lands in stdin instantly, but the model only READS it when the
    current turn ends - that gap is the 'late to inject' feeling. The echo of
    the injected user message in the output log is the moment of consumption,
    so sent_at -> echo time IS the injection latency. Incremental tail read
    (cursor per entry), so a 10MB log costs nothing per poll.

    Under _feed_lock, which the module header already promised for these
    cursors: status() runs on request threads for /api/agents AND
    /api/console/state, which poll independently, and two interleaved scans
    double-advanced log_scan_pos, steers falsely marked consumed (echo lost
    in the other scan's chunk) and corrupted latency numbers."""
    import time as _time
    pending = [s for s in entry.get("steers", ()) if isinstance(s, dict)
               and s.get("consumed_at") is None]
    if not pending:
        return
    with _feed_lock:
        try:
            with open(entry["log"], "rb") as fh:
                fh.seek(entry.get("log_scan_pos", 0))
                chunk = entry.get("log_scan_rem", b"") + fh.read()
                entry["log_scan_pos"] = fh.tell()
        except OSError:
            return
        lines = chunk.split(b"\n")
        entry["log_scan_rem"] = lines.pop()  # possibly-partial last line
        now = _time.time()
        for line in lines:
            if b"STEER FROM THE DIRECTOR" not in line or b'"user"' not in line:
                continue
            for s in entry["steers"]:
                if isinstance(s, dict) and s.get("consumed_at") is None:
                    s["consumed_at"] = now
                    break


def _last_output_age_s(root: str, entry: dict) -> Optional[int]:
    """Seconds since THIS RUN last produced observable output.

    Two signals, and the second is the fix for two opposite bugs:

    * the run's own log mtime, every event the CLI emits touches it, so a
      working agent moves it constantly;
    * the project's file mtimes (.bgate_out, game assets), counted ONLY WHILE
      THIS RUN IS THE PROJECT'S ONLY LIVE ONE. Long atomic MCP calls (a 30-min
      image_sprites batch) log nothing until they return, which made healthy
      agents look hung and got them manually killed, file mtimes are the real
      heartbeat there. But the mtimes are project-global: with two agents
      live, one worker's writes reset EVERY run's silence clock, so a wedged
      peer held its concurrency slot for the 2h hard ceiling instead of
      STALL_S, and reap_orphans adopted corpses on the strength of a
      neighbour's output. A multi-run project falls back to the per-run
      signals: the log, plus the in-flight-tool grace in the watchdog.
    """
    import time as _t
    newest = 0.0
    try:
        newest = os.path.getmtime(entry["log"])
    except OSError:
        pass
    with _lock:
        peers = sum(1 for i, e in _live.items()
                    if e is not entry and e["proc"].poll() is None
                    and _pkey(e.get("root") or root) == _pkey(root))
    if peers:
        return int(_t.time() - newest) if newest else None
    budget = 400  # max entries visited - keep the poll snappy
    stack = [(Path(root) / ".bgate_out", 0), (Path(root) / "game" / "assets", 0)]
    while stack and budget > 0:
        d, depth = stack.pop()
        try:
            with os.scandir(d) as it:
                for e in it:
                    budget -= 1
                    if budget <= 0:
                        break
                    try:
                        m = e.stat().st_mtime
                        if m > newest:
                            newest = m
                        if e.is_dir() and depth < 2:
                            stack.append((Path(e.path), depth + 1))
                    except OSError:
                        continue
        except OSError:
            continue
    return int(_t.time() - newest) if newest else None


def _in_flight_tool(root: str, item_id: int) -> str:
    """The name of a tool call this run has ISSUED and not yet heard back, or
    "". The per-run replacement for the global-mtime heartbeat when several
    agents are live: an agent inside a long atomic MCP call is working, not
    hung, and its own log proves it, the tool_use event is written at issue
    time and the matching tool_result only on return."""
    try:
        feed = read_activity(root, item_id, limit=0)
    except Exception:
        return ""
    open_tool = ""
    for step in feed.get("steps") or []:
        kind = str(step.get("kind") or "")
        if kind == "tool":
            open_tool = str(step.get("name") or "a tool")
        elif kind == "result":
            open_tool = ""
    return open_tool


def status(root: str) -> list[dict]:
    """The agent table for the dashboard - a PURE READ.

    This used to reap: a GET that closed pipes and flipped item statuses. Two
    dashboards (or one dashboard and one long-poll) raced
    each other through the same transition, and the whole lifecycle depended on
    somebody keeping a browser tab open. The writing moved to _reap/sweep, which
    the per-run watchdog drives; the only state touched here is the in-memory
    steer-echo cursor, which is a log READ.

    Finished runs stay in the table for a bounded window (see RETAIN_RUNS) so
    the result the user was waiting for is still there to read.
    """
    out = []
    project = _pkey(root)
    with _lock:
        entries = [(i, e) for i, e in _live.items()
                   if _pkey(e.get("root") or root) == project]
    for item_id, entry in entries:
        if entry["proc"].poll() is not None:
            continue  # dead but not banked yet - the watchdog/sweep owns that
        _scan_steer_echoes(entry)
        steers = [s for s in entry.get("steers", ()) if isinstance(s, dict)]
        consumed = [s for s in steers if s.get("consumed_at")]
        latencies = [round(s["consumed_at"] - s["sent_at"], 1) for s in consumed]
        out.append({"item_id": item_id, "state": "running",
                    "pid": entry["proc"].pid, "log": entry["log"],
                    "steers": len(steers),
                    "steers_pending": len(steers) - len(consumed),
                    "steer_latency_s": latencies,
                    # WHAT THIS RUN'S GUARDS ACTUALLY ARE. A cost ceiling that
                    # cannot bite and a steer box that goes nowhere must be
                    # visible as facts about the run, not discovered by trying
                    # them - that is the whole price of allowing a second runner.
                    "runner": entry.get("runner", "claude"),
                    "cost_tracked": bool(entry.get("cost_tracked", True)),
                    "steerable": bool(entry.get("steerable", True)),
                    "native_images": bool(entry.get("native_images")),
                    # HOW LONG AND HOW MUCH, WHILE IT IS STILL RUNNING. Both were
                    # on the exit event only, so the console could say what a run
                    # had cost the moment it no longer mattered and nothing at
                    # all while you were deciding whether to steer or stop it.
                    # started_at is MONOTONIC: 0 means "not recorded" rather than
                    # the epoch, and subtracting the epoch would report the
                    # machine's uptime as the run's duration.
                    "seconds": (int(max(0.0, time.monotonic()
                                        - float(entry["started_at"])))
                                if entry.get("started_at") else 0),
                    "cost_usd": round(float(entry.get("cost_usd") or 0), 4),
                    "last_output_s": _last_output_age_s(root, entry)})
    # AGENTS THIS PROCESS DID NOT SPAWN ARE STILL RUNNING AGENTS. _live is an
    # in-memory table, so an agent inherited across a dashboard restart - or
    # dispatched from another process - was invisible here: /api/agents returned
    # an empty list, the deck showed "0 running", and the work item's panel said
    # "no live steps" while the agent generated a sheet every twenty seconds.
    # The reaper no longer kills those and reconcile no longer fails them, and
    # both fixes were still invisible to the person watching, which is the half
    # of the bug they actually experience.
    #
    # Reported with what is genuinely known and no more: the pid and the item
    # are on record, the steer pipe is NOT ours (steerable=False, and that is
    # true rather than pessimistic - only the spawning process holds the stdin).
    known = {item_id for item_id, _ in entries}
    # MOST RECENTLY SPAWNED FIRST. An item that was re-dispatched has several
    # entries in the ledger and only the last is the live agent; listing both
    # showed one item as two running agents. Ordered by spawn time, NOT by pid:
    # a pid is not a clock, and sorting by the number reported the dead attempt
    # as the running one whenever the OS handed the retry a lower pid.
    for meta in _agentreg.open_runs(root):   # newest first
        item_id = meta.get("item_id")
        if not item_id or int(item_id) in known:
            continue
        # Claimed only once it PASSES: a re-dispatched item has a dead pid in
        # the table beside its live one, and marking the item seen before the
        # liveness check let the dead row shadow the working agent - which
        # reported nothing running while it generated a sheet every 20 seconds.
        if not (_is_recorded_agent(int(meta["pid"]), meta) and
                _recent_progress(root, meta)):
            continue
        known.add(int(item_id))
        log_path = str(meta.get("log") or
                       Path(root) / ".bgate" / "agents" / f"item-{int(item_id)}.log")
        out.append({"item_id": int(item_id), "state": "running",
                    "pid": int(meta["pid"]), "log": log_path,
                    "adopted": True,
                    "steers": 0, "steers_pending": 0, "steer_latency_s": [],
                    "runner": str(meta.get("runner") or "claude"),
                    "cost_tracked": False,
                    "steerable": False,
                    "native_images": False,
                    "seconds": 0,
                    "cost_usd": 0.0,
                    "last_output_s": _last_output_age_s(
                        root, {"log": log_path})})

    out.extend(_row_from_run(run) for run in
               _agentreg.finished_runs(root, limit=RETAIN_RUNS, since_s=RETAIN_S))
    return out


def _row_from_run(run: dict) -> dict:
    """The agent-table row for a finished agent_runs row - the shape the
    dashboard has always read for an exited run."""
    result = run.get("result") or {}
    return {"item_id": int(run.get("item_id") or 0), "state": "exited",
            "code": result.get("code"), "pid": run.get("pid"),
            "log": run.get("log") or "", "ended_at": run.get("ended_at"),
            "outcome": result.get("outcome") or run.get("status") or "",
            "result": result.get("result") or "",
            "stopped_by": result.get("stopped_by") or "",
            "final": result.get("final") or {},
            "cost_usd": round(float(run.get("cost_usd") or 0), 4)}


def _finished_row(root: str, item_id: int) -> dict:
    run = _agentreg.last_run(root, item_id)
    return _row_from_run(run) if run and run.get("ended_at") else {}


# THE PARSER LIVES IN bgate_core.board.agentlog NOW (2026-08-19). Three readers of
# the same stream-json - this feed, routes/history, and the MCP server's
# agent_activity - each carried their own folding rules, and the third copy
# shipped with a misquoted STEER_MARKER that silently dropped every steer.
# One vocabulary, one home; this module keeps only what is genuinely its own:
# the byte-cursor cache, the Popen liveness, and the per-run retention.
STEER_MARKER = _agentlog.STEER_MARKER


def _absorb(state: dict, raw: bytes) -> None:
    """Fold one log line into the parsed feed. The rules are agentlog's."""
    _agentlog.fold_line(state, raw, MAX_STEPS)


def _is_running(item_id: int, root: str = "") -> bool:
    """Is this item's agent alive, INCLUDING one this process did not spawn.

    `_live` holds Popen handles and is therefore per-dashboard-process. A
    restart empties it while every dispatched agent keeps running in its own
    process, so consulting only `_live` reported live agents as finished: the
    board row read `dispatched` off the database and the inspector read
    `finished` off this function, on the same screen, about the same item.

    So the in-memory handle stays the fast path and the REGISTRY is the
    fallback: an open agent_runs row whose pid still exists AND still matches
    the recorded process start (agentreg._matches, which refuses to promote a
    recycled pid). An unknowable probe answers None there, and an agent we
    cannot disprove is treated as running, the opposite reading is what put
    "finished" under a working agent.
    """
    entry = _live.get(item_id)
    if entry is not None:
        return entry["proc"].poll() is None
    if not root:
        return False
    try:
        run = _agentreg.last_run(str(root), int(item_id))
        if not run or run.get("ended_at") or run.get("status") != "running":
            return False
        return _agentreg._matches(run) is not False
    except Exception:
        return False


def read_activity(root: str, item_id: int, limit: int = 40,
                  offset: int = 0) -> dict:
    """An agent's stream-json log as a readable feed - parsed FORWARD FROM A
    BYTE CURSOR, once. Serialized: see _feed_lock.

    The log is documented as 10MB and the dashboard polls every ~3s per live
    agent; read_text() + json.loads on every line of it, every poll, re-parsed
    the entire session to display its last 40 steps. The steer-echo scanner a
    hundred lines up already solved that with a per-run byte cursor - this is
    the same trick, plus a bounded ring so a long session cannot grow without
    limit in memory.

    Truncation is now REPORTED rather than silent: ``step_count`` is everything
    the run has done, ``dropped`` is what aged out of the ring, ``truncated``
    says the window is not the whole story, and ``offset`` (steps back from the
    newest) pages through what is still held. ``limit=0`` returns the full ring.
    """
    key = (_pkey(root), int(item_id))
    log_path = Path(root) / ".bgate" / "agents" / f"item-{item_id}.log"
    # ONE READER AT A TIME per process. The cursor advance and the remainder
    # buffer are read-modify-write, and there are two callers now: the request
    # thread painting the console, and the per-run watchdog checking whether the
    # session errored out. Interleaved, they absorb the same byte range twice - # duplicate steps, doubled counts - or one clobbers the other's partial
    # line and a step is lost outright.
    with _feed_lock:
        try:
            size = log_path.stat().st_size
        except OSError:
            _activity.pop(key, None)
            return {"steps": [], "running": _is_running(item_id, root),
                    "final": None,
                    "step_count": 0, "dropped": 0, "truncated": False,
                    "session_id": ""}

        state = _activity.get(key)
        if state is None or state["pos"] > size:
            # First look, or the log was replaced/truncated under us (a cursor past
            # EOF means the bytes we already parsed are gone) - start clean.
            state = {"pos": 0, "rem": b"", "steps": [], "final": None,
                     "step_count": 0, "bytes_read": 0, "session_id": ""}
            _activity[key] = state
        state["touched"] = time.time()
        # A FIRST LOOK AT A RUN ALREADY IN PROGRESS absorbs the whole backlog
        # in one pass, so everything in it is stamped with this instant. That
        # is the read's clock, not the agent's, and the steps are marked so
        # the panel can show them as approximate instead of reporting a
        # twenty-minute run as twenty minutes of work in the last second.
        backlog = state["pos"] == 0
        if size > state["pos"]:
            try:
                with open(log_path, "rb") as fh:
                    fh.seek(state["pos"])
                    chunk = fh.read()
                    state["pos"] = fh.tell()
            except OSError:
                chunk = b""
            state["bytes_read"] += len(chunk)
            lines = (state["rem"] + chunk).split(b"\n")
            state["rem"] = lines.pop()  # possibly-partial last line
            for raw in lines:
                _absorb(state, raw)
            if backlog:
                for step in state["steps"]:
                    step["ts_exact"] = False
        _prune_feeds()

        kept = state["steps"]
        end = max(0, len(kept) - max(0, int(offset)))
        start = max(0, end - int(limit)) if limit else 0
        window = [_clocked(s) for s in kept[start:end]]
        return {"steps": window, "running": _is_running(item_id, root),
                "final": state["final"], "step_count": state["step_count"],
                "dropped": state["step_count"] - len(kept),
                "truncated": len(window) < state["step_count"],
                "session_id": state.get("session_id") or "",
                "offset": max(0, int(offset)), "limit": int(limit)}


def _pump_stamped(pipe, handle, item_id: int) -> threading.Thread:
    """Copy the agent's output into its log, stamping each line with the time.

    ONE LINE, ONE CLOCK, WRITTEN BY WHOEVER RECEIVED IT. The runner's
    stream-json has no wall clock in it, so every reader downstream used to
    date a step by when it happened to parse the line - which is right for the
    live feed and a fabrication for anything re-reading the file. This is the
    only place that knows the real answer, so it records it.

    THE STAMP IS SPLICED, NOT RE-SERIALISED. `{"type":"assistant",…` becomes
    `{"bgate_ts":1788…,"type":"assistant",…`: the original payload survives
    byte for byte, which matters because these lines are large and are also
    read by things that are not this module. Anything that is not a JSON
    object - a stderr traceback, a partial line - is passed through untouched,
    because a log that drops what it cannot classify is worse than one with an
    unstamped line in it.

    Daemon, and deliberately unkillable-from-outside: it holds no lock and it
    stops when the pipe closes. Every write is guarded - _finalize can close
    the handle while the child is still writing, and that race must end the
    thread quietly rather than raise on a background stack nobody reads.
    """
    def _run() -> None:
        try:
            for raw in iter(pipe.readline, b""):
                if raw[:1] == b"{":
                    stamp = f'{{"bgate_ts": {time.time():.3f}, '.encode("utf-8")
                    raw = stamp + raw[1:].lstrip()
                try:
                    handle.write(raw)
                    handle.flush()
                except (OSError, ValueError):
                    return          # the run ended and the handle went with it
        except (OSError, ValueError):
            return
        finally:
            try:
                pipe.close()
            except (OSError, ValueError):
                pass

    thread = threading.Thread(target=_run, daemon=True,
                              name=f"bgate-log-{int(item_id)}")
    thread.start()
    return thread


def _clocked(step: dict) -> dict:
    """One step with its epoch also rendered as a clock the panel can print.

    THIS FEED IS THE ONE PLACE THE STAMP IS REAL. It absorbs the log
    incrementally and holds the parsed steps between polls, so a step is
    stamped within milliseconds of the agent writing it and keeps that stamp
    for the life of the feed. agentlog.tail cannot do this and does not try -
    it re-folds the whole file in one pass, so every step there would carry
    the moment of the read.

    THE ONE CASE THAT IS NOT EXACT is a dashboard that started after the run
    did: the first poll absorbs the whole backlog at once and stamps all of it
    now. `ts_exact` False says so, and the panel dims those rather than
    claiming them - a run that has been going twenty minutes must never render
    as twenty minutes of activity in the last second.
    """
    try:
        moment = float(step.get("ts"))
    except (TypeError, ValueError):
        return step
    return {**step, "at": time.strftime("%H:%M:%S", time.localtime(moment)),
            "ts_exact": bool(step.get("ts_exact", True))}


def _prune_feeds() -> None:
    """Cap the parsed-feed cache. Every item ever opened in the UI gets one, and
    a dashboard left running for a week must not accumulate them forever."""
    if len(_activity) <= MAX_FEEDS:
        return
    oldest = sorted(_activity.items(), key=lambda kv: kv[1].get("touched", 0))
    for key, _state in oldest[:len(_activity) - MAX_FEEDS]:
        _activity.pop(key, None)


def stop(item_id: int, actor: str = "", root: str = "") -> dict:
    """End a run deliberately: kill the TREE, and record it as a stop.

    Two bugs in one line. terminate() killed the `claude` parent only, leaving
    its MCP-server children alive holding the pipe - the orphan pile-up the rest
    of this file keeps fighting. And the run was then banked as 'session exited
    N without self-reporting', so the one place a user looks to find out what
    happened told them their agent mysteriously died, when in fact they stopped
    it. The stop lands on the item immediately, with a name on it.

    ``root`` NAMES THE PROJECT THE CALLER MEANT, and is checked rather than
    assumed. Item ids are per project - every game has its own #14 - and _live
    is keyed by item id alone, machine-wide. The fleet view lists agents across
    every registered project, so a stop aimed at another game's #14 would have
    killed whatever this process happened to be running under that number.
    Callers that genuinely mean "whatever holds this id here" (the per-project
    board buttons, kill_all) pass nothing and are unaffected.
    """
    with _lock:
        entry = _live.get(item_id)
        if not entry or entry["proc"].poll() is not None:
            return {"ok": False, "error": "no live agent for this item"}
        # An entry with no root recorded predates that field and cannot be
        # proved to be the wrong project, so it is left stoppable - refusing on
        # an unknown is how a stop button starts doing nothing.
        here = str(entry.get("root") or "")
        if root and here and _pkey(here) != _pkey(root):
            return {"ok": False,
                    "error": f"item {item_id} here belongs to {here}, not to "
                             f"{root} - nothing was stopped"}
        if not actor:
            try:
                from bgate_ui import api as _api
                actor = _api.current_actor()
            except Exception:
                actor = ""
        actor = actor or "the dashboard"
        reason = (f"stopped by {actor} - this run was ended by hand, "
                  "it did not die on its own")
        entry["stopped_by"] = actor
        entry["stop_reason"] = reason
        pid = entry["proc"].pid
        root = entry.get("root") or ""
    _kill_tree(pid)
    # Written here, not at reap time: the reap only writes while the item is
    # still 'dispatched', so recording the stop now is what keeps the crash
    # story from being told over it.
    #
    # queue.stop rather than set_status: the prose is for the human reading the
    # card, and it stamps `stopped_by` so anything that is not a human can tell
    # this apart from a crash without parsing the sentence. See migration 0019.
    if root:
        try:
            if _queue.get(root, item_id)["status"] == "dispatched":
                _queue.stop(root, item_id, by=actor, reason=reason)
        except LookupError:
            pass
    return {"ok": True, "item_id": item_id, "pid": pid, "actor": actor,
            "reason": reason}
