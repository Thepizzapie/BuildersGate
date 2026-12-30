"""The work queue — where intent becomes dispatchable seat work.

Modeled on Orbit's ticket->task pattern: items carry a seat, a title, a brief,
and a lifecycle (queued -> dispatched -> done/failed). Two inflows:

  * the human, via the dashboard's add form
  * optionally, Orbit tickets tagged for the game (import_orbit)

A promoted playtest item is not an inflow: promotion marks the moment, and the
director authors the work from the full transcript.

Seats interact through MCP tools (queue_next / queue_complete); the dashboard
dispatches real Claude sessions against items.
"""
from __future__ import annotations

import json
import os
import re
from typing import Optional

from typing import Callable

from . import activity, iterations, seats as _seats
from ..store import db
from ..store.util import rows

# EXIT 67 postmortem item 9b leftover: a human rejection in builders mode
# needs to land on the TOOL that produced the rejected item's artifacts, not
# only on the item. ``bgate_core.board.rejections`` is where that accounting
# is meant to live (it would look up each artifact revision's producer for
# this item and record a rejection count per tool/seat); this tree does not
# have it yet. Rather than fork that module's job in here, ``reject()`` calls
# a SEAM instead: every callback registered with :func:`add_rejection_hook`
# runs with (root, item, reason) once an item is rejected. A future
# ``rejections.record`` wires in by registering itself here — nothing about
# this call site changes on that day.
_REJECTION_HOOKS: list[Callable[[str, dict, str, str], None]] = []


def add_rejection_hook(fn: Callable[[str, dict, str, str], None]) -> None:
    """Register a callback run on every human rejection: ``fn(root, item, reason, by)``.

    Never raises on the caller's behalf — a broken hook must not stop the
    rejection it is trying to observe. See :func:`_record_human_rejections`.
    """
    _REJECTION_HOOKS.append(fn)


def _wire_rejections_module() -> None:
    """Auto-register ``bgate_core.board.rejections.record`` the day it exists,
    so landing that module needs no matching edit here. Absent in this tree —
    this is a no-op import guard, not a claim that the module is present."""
    try:
        from . import rejections as _rejections  # type: ignore
    except ImportError:
        return
    if not hasattr(_rejections, "record"):
        return

    def _hook(root: str | os.PathLike[str], item: dict, reason: str, by: str) -> None:
        from ..store import artifacts as _artifacts

        item_id = item.get("id")
        seat = item.get("seat", "")
        producers = {
            rev.get("producer")
            for rev in _artifacts.list_revisions(root)
            if rev.get("work_item_id") == item_id and rev.get("producer")
        }
        for tool in producers or {""}:
            _rejections.record(root, tool, seat, item_id, reason, by)

    add_rejection_hook(_hook)


_wire_rejections_module()


def _record_human_rejections(root: str | os.PathLike[str], item: dict,
                             reason: str, by: str = "") -> None:
    """Run every registered rejection hook. One hook's failure never blocks
    another's, and never blocks the rejection itself."""
    for fn in list(_REJECTION_HOOKS):
        try:
            fn(root, item, reason, by)
        except Exception as exc:
            activity.log(root, "queue",
                         f"rejection hook {getattr(fn, '__name__', fn)!r} failed "
                         f"for #{item.get('id')}: {type(exc).__name__}: {exc}")

# 'cancelled' is a human calling work off — distinct from 'failed', which is an
# agent (or the watchdog) reporting it could not finish. Only the second is
# worth reopening; the audit needs to tell them apart.
#
# 'review' is finished-but-not-counted: the agent is gone, the work is on disk,
# and under the builder's gate (bgate_core.board.gates) a human has not yet said yes.
# It is deliberately NOT 'done' — a chain must not advance on unapproved work —
# and deliberately not 'dispatched', which would claim an agent is still running.
# 'parked' — ITEM 26 (EXIT 67). A human wants this OFF the board without
# calling it dead: parking 18 items the night this was found took raw SQL
# UPDATEs on work_item because there was no status between "still queued" and
# "cancelled forever". Unlike 'cancelled' it is meant to come BACK (unpark);
# unlike 'queued' it is never auto-dispatched or counted as ready — see
# ready()'s exclusion below.
STATUSES = ("queued", "dispatched", "integrating", "review", "done", "failed",
           "cancelled", "parked")

# Statuses a dependent item is allowed to start on top of. 'review' is not one
# of them: the whole point of the hold is that the next link waits.
SATISFIED = ("done",)

# Sources no automatic dispatcher may touch. Defined HERE because there are two
# such dispatchers now — the dashboard's autodeploy loop and a worker's
# claim_next — in different processes, and two copies of this tuple is how one
# of them ends up grabbing an escalation a human was supposed to read.
#   qa-gate-escalation — two agents could not agree and a human has to decide.
#   chat — a message to the director; the console dispatches those itself.
#
# failure-escalation is NOT held any more (2026-08-19). It was, on the theory
# that a failure past its retry cap needed a person — and the observed result
# was the board's worst dead end: the escalation sat queued forever, the
# failed item sat failed forever, and the human's actual job became clearing
# and re-dispatching by hand. The console's director session still gets first
# claim on a fresh escalation (followup._hand_to_director_session reserves
# it); when no such session exists, autodeploy now spawns a director-seat
# agent whose brief is to DIAGNOSE AND ACT — read the failure, fix the brief,
# queue_reopen or route the real blocker. Spend is bounded the same way it
# always was: ONE escalation per item, ever (followup.fail_escalated).
# "qa-gate-escalation" used to be held here too, on the theory that a QA loop
# that failed N rounds needed a PERSON. It needed a decision; the director
# seat is dispatched for exactly that, and holding it left "QA loop: #5
# failed 6 rounds" queued for a human who was asleep while the board sat.
# The stage-advance item (bgate_core.board.followup_advance) is held too: it
# is a DECISION for the director session, and a dispatched director-seat
# AGENT cannot take it - greenlight_advance refuses a forward move from any
# agent, so dispatching it as one would buy a run that ends in a refusal.
STAGE_ADVANCE_SOURCE = "stage-advance"
# A FEEL-CHECK FAIL IS A DESIGN DECISION, NOT A TASK. MEASURED (Turf War,
# 2026-10-17): the escalation was dispatchable and born kind=fix, autodeploy
# ran the director seat as an agent, it did what its brief said ("file each
# as kind=feature or fix") and relabelled its way past the slice hold, and
# the board retuned a game whose owner had deferred tuning. The item now
# waits for a person, who decides whether the game or the check is wrong.
HELD_SOURCES = ("chat", "human-task", STAGE_ADVANCE_SOURCE, "feel-check")

# A HUMAN STEP: work only a person can do (a call, a playtest, a sign-off that
# is not a checkpoint on an existing item). It lives on the board as an item
# so work can DEPEND on it like any other - the agent chain waits on the human
# and the human sees exactly what is waiting - and it is never dispatched.
HUMAN_SOURCE = "human-task"

# The source stamped on that escalation. Named here rather than in the router
# that files them because the hold above and the filing must never drift apart:
# a rename in one place and not the other silently makes escalations
# auto-dispatchable again, which is the exact failure the tuple exists to stop.
FAILURE_ESCALATION_SOURCE = "failure-escalation"

# ── kind and severity (the production ladder) ───────────────────────────────
# What an item DOES to the game. Feature lock refuses new `feature` filings,
# content lock refuses new `content`, and the release gate reads `severity`.
# '' is process work - gates, planning, debriefs - which no lock touches.
KINDS = ("feature", "content", "fix", "polish")
SEVERITIES = ("showstopper", "major", "minor")

#: Sources whose items are repairs by construction. Not "feel-check": a
#: failing feel check asks for DESIGN changes, which the slice stage exists to
#: hold until a person says so (see HELD_SOURCES).
FIX_SOURCES = frozenset({
    "playtest", "playtest-triage", "playtest-repro", "qa-gate-escalation",
    FAILURE_ESCALATION_SOURCE, "unblock",
})
#: Process work: it reviews or plans the game rather than changing it. Never
#: held by the slice stage and never refused by a lock.
PROCESS_SOURCES = frozenset({
    "qa-gate", "slice-check", "domain-plan", "completion", "chat",
    "iteration-debrief", "decompose",
})
DECOMPOSE_SOURCE = "decompose"

_ROW_KIND = {"system": "feature", "entity": "feature", "level": "feature",
             "scene": "feature", "asset": "content", "sound": "content",
             "dialogue": "content"}
_CONTENT_DOMAINS = {"art", "animation", "audio", "narrative", "cinematic"}


def kind_for_row(root: str | os.PathLike[str], name: str) -> str:
    """The kind a plan row's work is: its discipline first, its row kind
    second. '' when there is no such row."""
    try:
        row = db.connect(root).execute(
            "SELECT kind, domain FROM plan_row WHERE name = ?",
            (str(name or ""),)).fetchone()
    except Exception:                                             # noqa: BLE001
        return ""
    if row is None:
        return ""
    if row["domain"] in _CONTENT_DOMAINS:
        return "content"
    return _ROW_KIND.get(row["kind"], "feature")


def derive_kind(root: str | os.PathLike[str], source: str,
                source_ref: str = "") -> str:
    """The kind an item gets when its filer did not say. Never refuses."""
    if source in FIX_SOURCES:
        return "fix"
    if source in PROCESS_SOURCES:
        return ""
    if source == "game-plan":
        return kind_for_row(root, source_ref)
    return ""
# A row created in two statements — INSERT with a placeholder, then UPDATE with
# the real text — is briefly dispatchable with nothing in it.
PLACEHOLDER_BRIEF = "(preparing%"

# HOW MUCH OF A RESULT SURVIVES THE WRITE.
#
# This was 2000 characters and it was SILENTLY EATING THE DELIVERABLE. A chat
# turn's result IS the director's answer to you — the whole point of the turn —
# and a long one arrived in the console cut off mid-word with nothing saying so.
# Measured on a real board: two answers stored at exactly 2000 chars, one ending
# "...as you asked — just sequen", the other "...rather than how it is coloured
# — s". A reader cannot tell that from an agent that stopped talking.
#
# 20k is not a guess about answers, it is a bound on runaway: it is far past any
# real result note (the longest observed was 1634) while still refusing to let a
# loop dump a log into a column every list query reads. Downstream consumers cap
# for their own contexts already — event payloads at 400, queue_list previews at
# 240 — so nothing else has to change for this to be safe.
MAX_RESULT = 20000
# What is appended when the ceiling is genuinely hit. The truncation being
# VISIBLE is the actual fix here; the higher ceiling only makes it rare.
CLIPPED = "\n\n…[result truncated at %d characters — the run's full output is in "
CLIPPED += "its log]"


def clip_result(text: str) -> str:
    """Bound a result note, and SAY SO when it is bounded.

    Cuts at a line break where one is near the ceiling, so the marker does not
    land mid-sentence on top of the mid-word cut it exists to explain.
    """
    text = str(text or "")
    if len(text) <= MAX_RESULT:
        return text
    head = text[:MAX_RESULT]
    cut = head.rfind("\n", MAX_RESULT - 500)
    if cut > 0:
        head = head[:cut]
    return head + (CLIPPED % MAX_RESULT)


#: How much of a reopen reason rides in the result note. The brief gets the
#: whole thing; this is the summary line a listing shows.
MAX_REOPEN_REASON = 1900


def clip_reason(text: str) -> str:
    """Bound a reopen reason WITHOUT cutting mid-sentence, and say it was cut.

    ``reason[:1900]`` was a silent mid-sentence truncation, and a reopen reason
    is the one thing the next agent reads to learn what to change — a
    half-sentence there is worse than a short one, because it reads as
    complete. Cuts at the last sentence or line break before the ceiling and
    marks the cut, so the reader knows to open the brief for the rest (which
    carries the full text either way).
    """
    text = str(text or "")
    if len(text) <= MAX_REOPEN_REASON:
        return text
    head = text[:MAX_REOPEN_REASON]
    cut = max(head.rfind("\n"), head.rfind(". "), head.rfind("? "),
              head.rfind("! "))
    if cut > MAX_REOPEN_REASON - 600:
        head = head[:cut + 1]
    return head.rstrip() + (
        f" […reason clipped at {MAX_REOPEN_REASON} chars for this listing; "
        "the whole of it is appended to the item's brief]")


# GRIPE 41 (EXIT 67 postmortem, 2026-09-21): tickets filed too broad spread
# one agent across a whole feature instead of one deliverable — the human's
# own words were "agents spread thin". These are the shapes every measured
# broad brief had: a chained "and then" doing a second deliverable, a bullet
# list of several distinct asks, sheer length (an agent padding a brief with
# everything it might need is an agent that has not picked ONE thing), and a
# brief that names paths across more than two lanes (seats.py's write_globs).
_BREADTH_CHAIN_RE = re.compile(
    r"\band then\b|\bafterwards?\b|\bonce (that|this|it)('s| is) (done|"
    r"finished)\b", re.I)
_BREADTH_BULLET_RE = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+\S", re.M)
_BREADTH_MAX_CHARS = 900
_BREADTH_MAX_LANES = 2


def brief_breadth(brief: str, max_chars: Optional[int] = None,
                  max_lanes: Optional[int] = None) -> dict:
    """Score how BROAD a brief reads, and say why. Pure — no DB, no seat
    lookup — so a caller (queue_add's warning, a test) can grade a brief
    before or after it is ever filed.

    Returns ``{"score": int, "reasons": [str, ...]}``. Score is a simple sum
    of how many of the four measured shapes fired; there is no claim it is a
    calibrated probability, only that MORE of these firing means MORE likely
    the ask is several deliverables wearing one item.
    """
    text = str(brief or "")
    reasons: list[str] = []
    score = 0
    # The budgets are the module guideline unless the caller hands in the
    # project's own (``board.brief_chars`` / ``board.brief_lanes`` via
    # scope_grade): a studio that wants one agent to own a whole feature
    # raises them per project instead of editing this file.
    limit_chars = int(max_chars or _BREADTH_MAX_CHARS)
    limit_lanes = int(max_lanes or _BREADTH_MAX_LANES)

    chain_hits = _BREADTH_CHAIN_RE.findall(text)
    if chain_hits:
        score += 1
        reasons.append(
            "reads like a chain ('and then' / 'once done') rather than one "
            "deliverable — split it with queue_add_chain")

    bullets = _BREADTH_BULLET_RE.findall(text)
    if len(bullets) > 1:
        score += 1
        reasons.append(
            f"lists {len(bullets)} separate bullet deliverables — file the "
            "extras as their own items")

    if len(text) > limit_chars:
        score += 1
        reasons.append(
            f"brief is {len(text)} characters, over the {limit_chars} "
            "guideline for a single deliverable")

    lanes_touched = set()
    try:
        from . import seats as _seats_mod
        lane_table = {role: cfg.get("write_globs", [])
                      for role, cfg in _seats_mod.DEFAULT_SEATS.items()}
    except Exception:
        lane_table = {}
    # A lane is named by a PATH, matched as a path. MEASURED (dungeon-weaver,
    # 2026-10-03): the check took each glob's first segment ("game") and
    # looked for it as a substring, so "the game falls back" in a one-file
    # fix "named paths in 8 lanes" and was refused as too broad. Now each
    # glob's literal directory prefix ("game/scripts/", "design/") must
    # appear as a path, and a prefix more than two lanes share proves nothing.
    owners: dict[str, set[str]] = {}
    for seat_name, globs in (lane_table or {}).items():
        for g in globs or ():
            literal = str(g).split("*", 1)[0]
            prefix = literal[:literal.rfind("/") + 1]
            if prefix:
                owners.setdefault(prefix, set()).add(seat_name)
    for prefix, seats_ in owners.items():
        if len(seats_) > limit_lanes:
            continue
        if re.search(r"(?<![\w./-])" + re.escape(prefix), text):
            lanes_touched |= seats_
    if len(lanes_touched) > limit_lanes:
        score += 1
        reasons.append(
            f"names paths in {len(lanes_touched)} lanes "
            f"({', '.join(sorted(lanes_touched))}) — one item should stay "
            "inside one or two")

    return {"score": score, "reasons": reasons}


_ACCEPT_SPLIT_RE = re.compile(r";|\band\b|\n\s*[-*\d]", re.I)


def acceptance_breadth(acceptance: str) -> dict:
    """Does the acceptance line name more than ONE check? Same shape as
    brief_breadth. An item held to three checks is three items: each failed
    check is another run of the whole thing."""
    text = str(acceptance or "").strip()
    parts = [p for p in _ACCEPT_SPLIT_RE.split(text) if p and p.strip()]
    if len(parts) > 2:
        return {"score": 1, "reasons": [
            f"acceptance names {len(parts)} checks - one item, one check; "
            "the rest are their own items"]}
    return {"score": 0, "reasons": []}


def brief_budget(root: str | os.PathLike[str] | None) -> tuple[int, int]:
    """(max_chars, max_lanes) for this project, the module guideline without one."""
    chars, lanes = _BREADTH_MAX_CHARS, _BREADTH_MAX_LANES
    if root is None:
        return chars, lanes
    try:
        from ..store import settings as _settings
        chars = int(_settings.get(root, "board.brief_chars") or chars)
        lanes = int(_settings.get(root, "board.brief_lanes") or lanes)
    except Exception:
        pass
    return max(1, chars), max(1, lanes)


def scope_grade(brief: str, acceptance: str = "", size: str = "medium",
                title: str = "", root: str | os.PathLike[str] | None = None) -> dict:
    """Everything the filing paths know about whether this is ONE deliverable.

    brief_breadth + acceptance_breadth + the size: a 'large' item is graded
    one point broader, because large is what a filer reaches for when the work
    is really several items. Score >= 2 is refused for every filer (the
    director included) unless the call carries an explicit allow_broad reason.
    """
    max_chars, max_lanes = brief_budget(root)
    got = brief_breadth(brief, max_chars=max_chars, max_lanes=max_lanes)
    acc = acceptance_breadth(acceptance)
    score = got["score"] + acc["score"]
    reasons = list(got["reasons"]) + list(acc["reasons"])
    if str(size or "").lower() == "large":
        score += 1
        reasons.append("size 'large' - a large item is usually a chain; split "
                       "it into small/medium links with queue_add_chain")
    words = re.findall(r"\b(and|plus|also|then)\b", str(title or ""), re.I)
    if len(words) >= 2:
        score += 1
        reasons.append(f"the title joins {len(words) + 1} things - one title, "
                       "one deliverable")
    return {"score": score, "reasons": reasons}


FEEL_SOURCE_NAME = "feel-check"


def kind_under_feel_parent(root: str | os.PathLike[str], source_ref: str,
                           kind: str, planned: bool = False) -> str:
    """Anything filed FROM a feel-check item is design work: kind=feature,
    unless it names a plan row (then the row's kind stands).

    The belt to HELD_SOURCES' braces. MEASURED (Turf War, 2026-10-17): the
    director agent dispatched on a feel-check item filed its tuning as fixes,
    and a fix is admitted at the slice stage by construction. A feel check
    asks whether the design works; what answers it is a design change, and the
    slice stage exists to hold those until a person says so."""
    ref = str(source_ref or "").strip()
    if planned or kind == "feature" or not ref.isdigit():
        return kind
    try:
        parent = get(root, int(ref))
    except LookupError:
        return kind
    if str(parent.get("source") or "") != FEEL_SOURCE_NAME:
        return kind
    return "feature"


def add(root: str | os.PathLike[str], seat: str, title: str, brief: str = "",
        priority: int = 0, source: str = "manual", source_ref: str = "",
        chain_id: str = "", chain_pos: int = 0,
        depends_on: Optional[int] = None, chain_self: bool = False,
        max_runtime_s: Optional[int] = None,
        size: str = "medium", acceptance: str = "",
        kind: str = "", severity: str = "",
        checkpoint: bool = False, checkpoint_note: str = "",
        split_of: Optional[int] = None, planned: bool = False) -> dict:
    # A `scope_tier_id` used to be filed here and run through scope.enforce
    # first — the cut line's one gate. It never refused an item in the product's
    # life: untiered work was deliberately allowed through, and nothing was ever
    # tiered, so the gate was a no-op with a paragraph of documentation. Both
    # the parameter and the column are gone (migration 0030).
    if seat not in _seats.DEFAULT_SEATS:
        raise ValueError(f"unknown seat {seat!r}; seats are {tuple(_seats.DEFAULT_SEATS)}")
    if not title.strip():
        raise ValueError("a work item needs a title")
    if depends_on is not None:
        get(root, int(depends_on))          # LookupError if the link is a fiction
    if max_runtime_s is not None and int(max_runtime_s) <= 0:
        raise ValueError("max_runtime_s must be positive")
    size = str(size or "medium").strip().lower()
    if size not in ("small", "medium", "large"):
        raise ValueError(f"unknown size {size!r}; sizes are small, medium, large")
    kind = str(kind or "").strip().lower() or derive_kind(root, source, source_ref)
    if kind and kind not in KINDS:
        raise ValueError(f"unknown kind {kind!r}; kinds are {KINDS}")
    kind = kind_under_feel_parent(root, source_ref, kind, planned)
    severity = str(severity or "").strip().lower()
    if severity and severity not in SEVERITIES:
        raise ValueError(f"unknown severity {severity!r}; severities are {SEVERITIES}")
    # THE LOCKS REFUSE AT FILING, not at dispatch: the agent that wanted the
    # feature learns now, in its own turn, instead of an item sitting held.
    from ..design import greenlight as _greenlight
    _greenlight.lock_guard(root, kind)
    with db.tx(root) as conn:
        cur = conn.execute(
            "INSERT INTO work_item (seat, title, brief, priority, source, "
            "source_ref, chain_id, chain_pos, depends_on, "
            "max_runtime_s, size, acceptance, kind, severity, checkpoint, "
            "checkpoint_note, split_of) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (seat, title.strip(), brief, priority, source, source_ref,
             chain_id.strip(), int(chain_pos),
             int(depends_on) if depends_on is not None else None,
             int(max_runtime_s) if max_runtime_s is not None else None,
             size, str(acceptance or "").strip(), kind, severity,
             1 if checkpoint else 0, str(checkpoint_note or "").strip()[:600],
             int(split_of) if split_of is not None else None),
        )
        item_id = int(cur.lastrowid)
        if chain_self:
            # The first link of a chain names the chain after its OWN row id,
            # inside the same transaction — see _chain_id_from for the race
            # the old select-max mint had.
            conn.execute("UPDATE work_item SET chain_id = ? WHERE id = ?",
                         (_chain_id_from(item_id), item_id))
    waits = f" (waits for #{int(depends_on)})" if depends_on is not None else ""
    activity.log(root, "queue",
                 f"queued for {seat}: {title.strip()[:80]}{waits}",
                 ref=str(item_id))
    return get(root, item_id)


# WORDS THAT MEAN "THIS LINK BUILDS ON THE ONE BEFORE IT". A chain used to be
# a strict line, and directors filed everything as a chain - ten independent
# cutout rigs became a ten-deep ladder that one art agent climbed alone while
# the concurrency cap sat at two. A same-seat link whose brief does not name
# its predecessor's output is a SIBLING, not a successor.
_BUILDS_ON = re.compile(
    r"\b(after|once|previous|preceding|prior|earlier|from the last|"
    r"builds? on|depends? on|needs? the|using the|takes? the|when #?\d+)\b",
    re.I)


def link_builds_on(link: dict, previous: Optional[dict]) -> bool:
    """Does this link have to WAIT for the previous one? Explicit first
    (`after`: True/False), then the seat handoff (a different seat is a
    handoff: the file, scene or schema crosses lanes), then the brief's own
    words. Same seat and nothing said: it runs beside the previous link."""
    if previous is None:
        return False
    if "after" in link and link["after"] is not None:
        return bool(link["after"])
    if str(link.get("seat")) != str(previous.get("seat")):
        return True
    text = f"{link.get('title') or ''} {link.get('brief') or ''}"
    if f"#{previous.get('id')}" in text:
        return True
    return bool(_BUILDS_ON.search(text))


def add_chain(root: str | os.PathLike[str], links: list[dict],
              chain_id: str = "", source: str = "manual",
              source_ref: str = "", mode: str = "auto") -> list[dict]:
    """File dependent work as ONE ordered group, each link waiting on the last.

    THE GAP THIS CLOSES. Splitting an ask across seats produced N independent
    rows whose only relationship was priority, and priority is an ordering, not
    a dependency: auto-deploy dispatches everything it can reach, so the item
    that needed a scene and the item that CREATES that scene started in the same
    tick. The second agent then wrote against a file that did not exist yet,
    reported done, and the failure surfaced two items later as a mystery.

    Each link is a dict of the same fields ``add`` takes (seat + title are
    required). The chain is strictly linear — link N waits for link N-1 — because
    a DAG needs a graph editor to be legible and every real case so far has been
    a line. Priority still decides which READY item goes first; the chain only
    decides what is ready.

    Returns the created items in order. Raises before writing anything if a link
    is malformed, so a bad chain does not half-land.

    ``mode`` is "auto" (the default): a link waits on the previous one only
    when it is a seat handoff, its brief names the predecessor, or it says
    ``after: true``; otherwise it runs BESIDE the previous link, hanging off
    whatever that link hangs off. "linear" is the old strict line.
    """
    if not links:
        raise ValueError("a chain needs at least one link")
    for i, link in enumerate(links):
        if not str(link.get("seat") or "").strip():
            raise ValueError(f"chain link {i + 1} has no seat")
        if str(link.get("seat")) not in _seats.DEFAULT_SEATS:
            raise ValueError(f"chain link {i + 1}: unknown seat "
                             f"{link.get('seat')!r}; seats are "
                             f"{tuple(_seats.DEFAULT_SEATS)}")
        if not str(link.get("title") or "").strip():
            raise ValueError(f"chain link {i + 1} has no title")
    if len(links) == 1:
        raise ValueError("a one-link chain is just an item — use queue_add")

    # "sequential" read as "auto" and filed four links that had to run in
    # order as independent (dungeon-weaver playable_slice, 2026-10-03). An
    # unknown mode is refused rather than quietly downgraded.
    if mode in ("serial", "strict", "line", "sequential", "sequence", "ordered"):
        mode = "linear"
    if mode not in ("auto", "linear"):
        raise ValueError(f"unknown chain mode {mode!r}: use 'auto' or 'linear'")
    chain_id = (chain_id or "").strip()
    made: list[dict] = []
    previous: Optional[dict] = None
    parallel = 0
    for pos, link in enumerate(links, start=1):
        if mode == "linear" or previous is None:
            waits_on = int(previous["id"]) if previous else None
        elif link_builds_on(link, previous):
            waits_on = int(previous["id"])
        else:
            # A sibling: hangs off what the previous link hangs off, so a
            # handoff further up still gates it, and nothing else does.
            waits_on = previous.get("depends_on")
            waits_on = int(waits_on) if waits_on else None
            parallel += 1
        item = add(root, str(link["seat"]), str(link["title"]),
                   brief=str(link.get("brief") or ""),
                   priority=int(link.get("priority") or 0),
                   source=str(link.get("source") or source),
                   source_ref=str(link.get("source_ref") or source_ref),
                   chain_id=chain_id, chain_pos=pos, depends_on=waits_on,
                   chain_self=not chain_id and pos == 1,
                   max_runtime_s=link.get("max_runtime_s"),
                   size=str(link.get("size") or "medium"),
                   acceptance=str(link.get("acceptance") or ""),
                   kind=str(link.get("kind") or ""),
                   checkpoint=bool(link.get("checkpoint")),
                   checkpoint_note=str(link.get("checkpoint_note") or ""),
                   planned=bool(link.get("plan_row")))
        if not chain_id:
            chain_id = str(item["chain_id"])
        previous = item
        made.append(item)
    activity.log(root, "queue",
                 f"chain {chain_id}: {len(made)} linked items"
                 + (f", {parallel} of them running beside a sibling" if parallel else "")
                 + " — " + " -> ".join(
                     f"#{m['id']}[{m['seat']}]"
                     + (f"(after #{m['depends_on']})" if m.get("depends_on") else "")
                     for m in made),
                 ref=chain_id)
    # ref is the chain id, not an item id: everything downstream that reasons
    # about a chain (one debrief per chain, the stall reminder, "what is blocked
    # behind this") keys on the chain, and a subscriber that had to infer the
    # group from N separate item events would guess at the boundary.
    _emit(root, "chain.filed", ref=chain_id,
          payload={"chain_id": chain_id, "count": len(made),
                   "links": [{"item": int(m["id"]), "seat": m["seat"],
                              "title": str(m["title"])[:200],
                              "chain_pos": int(m.get("chain_pos") or 0)}
                             for m in made]})
    return made


def _chain_id_from(first_item_id: int) -> str:
    """A short, human-sayable chain id: ``c<first link's own item id>``.

    It USED to be sequential (SELECT the highest c-number, add one) — which is
    a select-then-insert with no reservation, and there are two writers in two
    processes (the MCP server's queue_add_chain and the dashboard). Two
    concurrent chains minted the same ``cN`` and merged: debriefs, stall
    detection and "what is blocked behind this" all key on chain_id. The first
    link's item id is allocated by SQLite atomically, so it costs nothing and
    cannot collide; the numbers are merely no longer consecutive, and nothing
    ever parsed them as a sequence."""
    return f"c{int(first_item_id)}"


def get(root: str | os.PathLike[str], item_id: int) -> dict:
    row = db.connect(root).execute(
        "SELECT * FROM work_item WHERE id = ?", (item_id,)).fetchone()
    if row is None:
        raise LookupError(f"no work item {item_id}")
    item = dict(row)
    # ITEM 11/31(c) — COST PER ATTEMPT, not just a running total. Card totals
    # hid which attempt spent the money; one row per agent_runs entry for
    # this item says it plainly. Named `run_attempts` - NOT `attempts` - the
    # work_item row already has an `attempts` COLUMN (the auto-retry
    # counter, an int); shadowing it here corrupted every caller that reads
    # item["attempts"] as a number (queue_reopen's stamp being one of them).
    try:
        conn = db.connect(root)
        run_attempts = [dict(r) for r in conn.execute(
            "SELECT id, started_at, ended_at, status, cost_usd, runner "
            "FROM agent_runs WHERE item_id = ? ORDER BY started_at",
            (item_id,)).fetchall()]
    except Exception:
        run_attempts = []
    item["run_attempts"] = run_attempts
    item["run_attempts_cost_usd"] = round(
        sum(float(a.get("cost_usd") or 0) for a in run_attempts), 4)
    return item


def update(root: str | os.PathLike[str], item_id: int, *,
           title: Optional[str] = None, brief: Optional[str] = None,
           seat: Optional[str] = None, priority: Optional[int] = None,
           max_runtime_s: Optional[int] = None,
           max_paid_calls: Optional[int] = None,
           size: Optional[str] = None, kind: Optional[str] = None,
           severity: Optional[str] = None,
           checkpoint: Optional[bool] = None,
           checkpoint_note: Optional[str] = None) -> dict:
    """Edit an existing item in place, without changing its status/lineage.

    This is how a reviewer enriches a ticket: e.g. the video-watching director
    rewriting a transcript-era brief to add the frames/timestamps/telemetry it
    saw. Only the passed fields change; the rest (status, source, source_ref)
    are untouched.

    The activity row names every triage field that changed, old value to
    new, under the actor who changed it. MEASURED (Turf War, 2026-10-17): an
    autonomous director relabelled two feature items as fixes "so the
    slice-stage hold doesn't block them", and the only trace was "item 97
    edited". Who changed a kind, and from what, is the question the hold has
    to be able to answer."""
    before = get(root, item_id)  # 404 if missing
    sets, params = [], []
    if title is not None:
        if not title.strip():
            raise ValueError("title cannot be blank")
        sets.append("title = ?"); params.append(title.strip())
    if brief is not None:
        sets.append("brief = ?"); params.append(brief)
    if seat is not None:
        if seat not in _seats.DEFAULT_SEATS:
            raise ValueError(f"unknown seat {seat!r}; seats are {tuple(_seats.DEFAULT_SEATS)}")
        sets.append("seat = ?"); params.append(seat)
    if priority is not None:
        sets.append("priority = ?"); params.append(int(priority))
    # A per-item runtime ceiling overrides the project default for one slow
    # item — editable here so raising it is a deliberate edit, not a dispatch
    # flag nobody sees again.
    if max_runtime_s is not None:
        if int(max_runtime_s) <= 0:
            raise ValueError("max_runtime_s must be positive")
        sets.append("max_runtime_s = ?"); params.append(int(max_runtime_s))
    # THE PER-ITEM PAID-CALL CEILING (0047). Overrides
    # dispatch.default_max_paid_calls for one item — the escape hatch when
    # the default was wrong for this ask, not a way around the stop.
    if max_paid_calls is not None:
        if int(max_paid_calls) <= 0:
            raise ValueError("max_paid_calls must be positive")
        sets.append("max_paid_calls = ?"); params.append(int(max_paid_calls))
    if size is not None:
        sets.append("size = ?"); params.append(str(size).strip().lower())
    if kind is not None:
        kind = str(kind).strip().lower()
        if kind and kind not in KINDS:
            raise ValueError(f"unknown kind {kind!r}; kinds are {KINDS}")
        sets.append("kind = ?"); params.append(kind)
    if severity is not None:
        severity = str(severity).strip().lower()
        if severity and severity not in SEVERITIES:
            raise ValueError(f"unknown severity {severity!r}; severities are "
                             f"{SEVERITIES}")
        sets.append("severity = ?"); params.append(severity)
    if checkpoint is not None:
        sets.append("checkpoint = ?"); params.append(1 if checkpoint else 0)
    if checkpoint_note is not None:
        sets.append("checkpoint_note = ?")
        params.append(str(checkpoint_note).strip()[:600])
    if not sets:
        return get(root, item_id)
    params.append(item_id)
    with db.tx(root) as conn:
        conn.execute(
            f"UPDATE work_item SET {', '.join(sets)}, updated_at = datetime('now') "
            "WHERE id = ?", params)
    item = get(root, item_id)
    changed = [f"{f} {before.get(f)!r}->{item.get(f)!r}"
               for f in ("kind", "severity", "seat", "priority")
               if before.get(f) != item.get(f)]
    detail = f" ({', '.join(changed)})" if changed else ""
    activity.log(root, "queue",
                 f"item {item_id} edited: {item['title'][:60]}{detail}",
                 seat=item["seat"], ref=str(item_id))
    return item


def add_human_task(root: str | os.PathLike[str], title: str, *,
                   why: str = "", blocks: Optional[list] = None,
                   after: Optional[list] = None, by: str = "") -> dict:
    """File a step only the human can do, and make work wait on it.

    ``blocks`` are open items that must not start until the human is done;
    ``after`` are items the human step itself waits on (a playtest after the
    build lands). Never dispatched (HELD_SOURCES); finished by human_done.
    """
    title = " ".join(str(title or "").split())
    if len(title) < 6:
        raise ValueError("say what the human has to do")
    ups = [int(a) for a in (after or [])]
    for a in ups:
        get(root, a)
    item = add(root, "director", f"YOU: {title}"[:200],
               brief=(why or title).strip(), priority=8, source=HUMAN_SOURCE,
               source_ref=by[:80], depends_on=ups[0] if ups else None,
               acceptance="the human marks it done")
    for a in ups[1:]:
        add_dependency(root, int(item["id"]), a)
    for b in blocks or []:
        target = get(root, int(b))
        if target["status"] in ("done", "cancelled"):
            raise ValueError(f"#{b} is {target['status']} - nothing left to block")
        add_dependency(root, int(b), int(item["id"]))
    activity.log(root, "queue", f"human step #{item['id']}: {title[:80]}"
                 + (f" (blocks {', '.join('#' + str(b) for b in blocks)})" if blocks else ""),
                 seat="director", ref=str(item["id"]))
    _emit(root, "item.human_task", ref=str(item["id"]),
          payload={"title": title[:200], "blocks": [int(b) for b in blocks or []]})
    return get(root, int(item["id"]))


def human_done(root: str | os.PathLike[str], item_id: int, note: str = "",
               by: str = "") -> dict:
    """The human finished their step: done, and everything behind it moves."""
    item = get(root, item_id)
    if item.get("source") != HUMAN_SOURCE:
        raise ValueError(f"#{item_id} is not a human step")
    if item["status"] in ("done", "cancelled"):
        return item
    actor = by or activity.current_actor()
    done = set_status(root, item_id, "done",
                      result=f"done by {actor}" + (f": {note.strip()[:600]}" if note.strip() else ""))
    _emit(root, "item.done", ref=str(item_id), payload=_item_event_payload(done))
    return done


def set_checkpoint(root: str | os.PathLike[str], item_id: int, on: bool,
                   note: str = "") -> dict:
    """Make an item a human checkpoint (or stop it being one)."""
    item = get(root, item_id)
    if item["status"] in ("done", "cancelled"):
        raise ValueError(f"#{item_id} is {item['status']} - a checkpoint on finished work gates nothing")
    return update(root, item_id, checkpoint=bool(on),
                  checkpoint_note=note if on else "")


def accept_known_issue(root: str | os.PathLike[str], item_id: int,
                       by: str, why: str) -> dict:
    """A human accepts an open MINOR as a known issue the game ships with.

    Only minors: a showstopper or a major accepted is a gate waived, and the
    release gate takes no waiver. `why` is on the record because "known
    issue" without a reason is how the list grows to everything.
    """
    item = get(root, item_id)
    if item.get("severity") != "minor":
        raise ValueError(f"#{item_id} is {item.get('severity') or 'untriaged'} - "
                         "only a minor can ship as a known issue; triage it "
                         "(queue_update severity) or fix it")
    why = " ".join(str(why or "").split())
    if len(why) < 15:
        raise ValueError("say why this ships unfixed, in a sentence")
    with db.tx(root) as conn:
        conn.execute("UPDATE work_item SET accepted_by = ?, "
                     "updated_at = datetime('now') WHERE id = ?",
                     (f"{by}: {why}"[:500], int(item_id)))
    activity.log(root, "queue", f"#{item_id} accepted as a known issue: {why[:100]}",
                 seat=item["seat"], ref=str(item_id))
    return get(root, item_id)


def list_items(root: str | os.PathLike[str], status: Optional[str] = None,
               seat: Optional[str] = None) -> list[dict]:
    conn = db.connect(root)
    sql, params = "SELECT * FROM work_item WHERE 1=1", []
    if status:
        sql += " AND status = ?"
        params.append(status)
    if seat:
        sql += " AND seat = ?"
        params.append(seat)
    # Live work first, then finished, then the abandoned — a cancelled item is
    # not a result anyone is waiting on, so it sinks below done/failed. 'review'
    # sits with the live work because it IS live: it is holding up its chain and
    # the only thing that moves it is somebody looking at it.
    sql += " ORDER BY CASE status WHEN 'queued' THEN 0 WHEN 'dispatched' THEN 1 "
    sql += "WHEN 'review' THEN 2 WHEN 'cancelled' THEN 4 ELSE 3 END, priority DESC, id"
    return rows(conn.execute(sql, params))


def _rotate_notify(path: str, cap_bytes: int = 5 * 1024 * 1024) -> None:
    """Roll notify.jsonl aside when it outgrows the cap. Best-effort.

    The stream was append-only for the life of a project with no rotation and
    no lock — migration 0016's own comment names torn multi-process lines on
    Windows as a real failure of exactly this file, and it also simply grew
    forever. One rolled generation (.1) keeps a consumer's recent history; a
    tailer that sees the file shrink re-reads from zero, which every cursor
    reader in this repo (events, feeds) already survives.
    """
    try:
        if os.path.getsize(path) >= cap_bytes:
            os.replace(path, path + ".1")
    except OSError:
        pass


def _notify(root: str | os.PathLike[str], item: dict) -> None:
    """Append a status-transition event to .bgate/notify.jsonl (best-effort).

    The durable completion signal: dispatched agents flip their item via
    queue_complete, the watcher/reap paths flip it on death — ALL of it lands
    here, so an orchestrator (or the UI) can tail/long-poll one file instead of
    sleep-polling the queue. Never raises — losing a ping must not break the
    status change itself.

    ``kind`` says WHICH CLASS OF EVENT a line is, and it is here because this
    file is no longer only work items: ``artifacts._notify_line`` puts pending
    human decisions on the same stream (they had no signal at all, so a batch of
    candidates waiting on a human produced silence indistinguishable from an
    agent still working). Purely additive — every line this function writes is a
    work-item transition and still carries the same five fields, so a consumer
    reading ``status`` sees exactly what it saw before.
    """
    try:
        import json as _json
        from datetime import datetime, timezone
        path = os.path.join(str(root), ".bgate", "notify.jsonl")
        _rotate_notify(path)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(_json.dumps({
                "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "kind": "item.status",
                "item_id": item["id"], "status": item["status"],
                "seat": item["seat"], "title": item["title"][:120],
            }) + "\n")
    except Exception:
        pass


# Terminal statuses -> the event kind a subscriber filters on. Only completions
# map here: a rejection parks an item as 'failed' on its way back to 'queued'
# (see reject), and emitting item.failed for that would tell the router an agent
# crashed when a human simply said no.
_COMPLETION_KINDS = {"done": "item.done", "review": "item.review",
                     "failed": "item.failed"}


def _emit(root, kind: str, ref: str = "", payload: Optional[dict] = None) -> None:
    """Put one event on the bus (bgate_core.store.events), never at the cost of the
    transition that caused it.

    The event log is a notification substrate: subscribers read it to debrief the
    director, ring the bell and fire a webhook. All of that is worth less than the
    status change itself, so a locked database — or an events module that will not
    even import — loses the line and nothing else. events.emit already swallows
    its own failures; this guards the import as well, because the transition path
    must not depend on any of it being present.
    """
    try:
        from ..store import events as _events

        _events.emit(root, kind, ref=ref, payload=payload)
    except Exception:
        pass


def _item_event_payload(item: dict) -> dict:
    """The context a subscriber needs without re-reading the row.

    Deliberately includes the chain fields: "done and nothing follows" versus
    "done and link 3 of 4 just became ready" are different notifications, and a
    consumer that has to query the board to tell them apart is a consumer that
    races the next transition. The result note is TRIMMED — the full text stays on
    the item, and a payload is context for a ping, not a place to store a diff.
    """
    return {
        "item": int(item["id"]),
        "seat": item["seat"],
        "title": str(item["title"])[:200],
        "status": item["status"],
        "source": item.get("source") or "",
        "source_ref": str(item.get("source_ref") or ""),
        "chain_id": item.get("chain_id") or "",
        "chain_pos": int(item.get("chain_pos") or 0),
        "attempts": int(item.get("attempts") or 0),
        # Item 34 — the round THIS transition is (attempts is the count of
        # PRIOR reopens, so the current pass is one more than that).
        "attempt": int(item.get("attempts") or 0) + 1,
        "result": str(item.get("result") or "")[:400],
    }


def emit_terminal(root, item_id: int) -> None:
    """Announce an item's terminal status for a transition that BYPASSED complete().

    The watchdog's ceiling kills (runtime, stall, cost, terminal CLI error) write
    'failed' through set_status and then _reap skips complete() because the item
    is no longer 'dispatched' — so the most expensive failures this system has
    were the only ones that never reached the bus: no bell, no webhook, no
    auto-reopen. This is their announcement path.

    NOT wired into set_status itself, and complete()'s docstring says why:
    set_status also moves items for reopen and for reject's parking step, and
    emitting there would tell the router an agent crashed when a human simply
    said no. This is called explicitly, by the one caller that knows its
    transition is a genuine terminal outcome.
    """
    try:
        item = get(root, item_id)
    except LookupError:
        return
    kind = _COMPLETION_KINDS.get(item["status"])
    if kind:
        _emit(root, kind, ref=str(item_id), payload=_item_event_payload(item))


def _with_observed_writes(root, item_id: int, status: str, result: str) -> str:
    """Append what the harness SAW this item write to what the agent CLAIMS.

    A QA agent closed a gate reporting "no files were touched" while having
    written its own checkpoint file. The report was not dishonest -- it answered
    about the project's files and its own harness file was invisible to it --
    but nothing in the system could contradict it, which in the one seat whose
    job is refusing claims at face value is the actual defect.

    ATTACHED, NOT ENFORCED. The obvious alternative is a required disclosure
    field that queue_complete refuses without, and it fixes the wrong half: an
    agent that did not realise it wrote a file will not declare it either, so
    the field catches omission and never inaccuracy, while breaking every
    existing caller and anything already in flight. The hook already observes
    every write. Appending its record costs no caller anything, cannot be
    forgotten, and puts the claim and the evidence in one place -- which is
    where the QA gate reads from, so a future gate can compare them.

    Terminal statuses only: a queued or dispatched item has not finished writing,
    so a list taken then would be a snapshot presented as a total. `cancelled`
    IS on the list, and is arguably the case that needs it most -- a run someone
    killed is precisely the one where "what did it leave behind" has no other
    answer.

    The record accumulates across ROUNDS, because the lock owner a dispatch
    stamps is `item-<id>` and a reopened item keeps its id. That is the intended
    reading: the list is the item's total footprint, not one attempt's, and a QA
    gate looking at round two should see what round one wrote.
    """
    if status not in ("done", "failed", "cancelled"):
        return result
    try:
        from ..store import writelog
        observed = writelog.summary(root, f"item-{item_id}")
    except Exception:
        return result          # bookkeeping must never fail a completion
    if not observed:
        # THE ABSENCE IS EVIDENCE TOO — for a MACHINE's 'done' on a maker
        # seat. "I finished the sprite work" over a run the hook watched
        # write nothing is exactly the claim-versus-record gap this function
        # exists to surface, and silence here let it read as consistent.
        # Still attached, still not enforced: some legitimate items write
        # nothing (a review, an answer), and the reviewer — not a regex — is
        # who weighs it. Human closes are not stamped; a human hand-closing
        # someone else's run is not the claimant.
        try:
            from . import activity as _act
            row = get(root, item_id)
            if (status == "done" and _act.is_machine(_act.current_actor())
                    and (row.get("seat") or "") not in ("director", "qa")
                    and (row.get("source") or "") != "chat"):
                return (result.rstrip() + "\n\n" if result.strip() else "") + \
                    ("HARNESS NOTE: the hook observed NO file writes from "
                     "this item's runs. If this item was supposed to change "
                     "the project, the claim above is unbacked.")
        except Exception:
            pass
        return result
    return (result.rstrip() + "\n\n" + observed) if result.strip() else observed


# Statuses that mean "this item no longer has a live agent working it" —
# LEASES DIE WITH THE PROCESS, not with their own timer. See _release_leases.
_LEASE_RELEASING_STATUSES = ("done", "review", "failed", "cancelled",
                             "integrating", "parked")


def _release_leases(root: str | os.PathLike[str], item_id: int) -> None:
    """Drop every path lease this item's execution holds.

    MEASURED (EXIT 67, item 22): item #6 closed and left 12 ``path_lease`` rows
    live until 18:48 — #60 was refused for an hour ("file_leased by item-6")
    until a human deleted them by hand. ``assets.release_path_leases`` already
    existed and nothing ever called it; a lease's own expiry (minutes) was the
    only thing that ever cleared it, and a run that finished early left its
    leases outliving it by however long was left on the clock.

    Called from the ONE function every completion, kill and stop funnels
    through, so it fires exactly once per transition into a resting state
    regardless of which of those three paths caused it. Best-effort: a lease
    store that will not read or write must not stop the status write it is
    reacting to.
    """
    try:
        from ..store import assets as _assets

        released = _assets.release_path_leases(root, f"item-{item_id}")
        if released:
            activity.log(root, "queue",
                         f"item {item_id}: released {released} stale path "
                         f"lease(s) held by this item on completion",
                         ref=str(item_id))
    except Exception:                                             # noqa: BLE001
        pass


# HOW MANY RUNS ONE ITEM MAY HAVE, EVER. attempts counts reopens, so an
# item on its Nth run has attempts == N - 1; the cap is on runs. MEASURED:
# nine runs on one item (~$33) through auto-retries, a director reopen and
# two dashboard send-backs, none of which could land it because the brief
# was five deliverables wide. Past the cap the answer to "run it again" is
# no, for every caller; the item is split, or the human raises the cap on
# purpose in Settings.
DEFAULT_MAX_ATTEMPTS = 3


def attempt_cap(root: str | os.PathLike[str]) -> int:
    try:
        from ..store import settings as _settings
        return max(1, int(_settings.get(root, "dispatch.max_attempts") or DEFAULT_MAX_ATTEMPTS))
    except Exception:
        return DEFAULT_MAX_ATTEMPTS


def runs_of(item: dict) -> int:
    """How many runs this item has had: attempts (reopens) + the first."""
    return int((item or {}).get("attempts") or 0) + 1


def at_attempt_cap(root: str | os.PathLike[str], item: dict) -> bool:
    """Has this item had every run the cap allows? True means no reopen, no
    auto-retry, and a failure at this point is cancelled, not shelved."""
    return runs_of(item) >= attempt_cap(root)


def over_attempt_cap(root: str | os.PathLike[str], item: dict) -> bool:
    """Would running this item NOW exceed the cap?

    For a queued item runs_of() already counts the pending run, so the test is
    strictly greater. MEASURED (exit-67-r2 #68, 2026-09-22): with ">=" a
    director item reopened for its third and last allowed run sat queued and
    invisible - reopen() let it through, ready() never listed it, and the
    board idled behind it with nothing filed.
    """
    return runs_of(item) > attempt_cap(root) and str(
        (item or {}).get("status") or "") != "dispatched"


def attempt_cap_message(root: str | os.PathLike[str], item: dict) -> str:
    cap = attempt_cap(root)
    return (f"item {item['id']} has had {runs_of(item)} run(s); the cap is {cap} "
            "(dispatch.max_attempts). No agent needs that many runs on one "
            "item - a brief that does is the wrong shape. Split it into "
            "single-deliverable items with queue_add_chain (what is already on "
            "disk stays), or raise the cap on purpose in Settings.")


def set_status(root: str | os.PathLike[str], item_id: int, status: str,
               result: str = "") -> dict:
    if status not in STATUSES:
        raise ValueError(f"status must be one of {STATUSES}")
    current = get(root, item_id)
    # A PARKED OR CANCELLED ITEM STAYS THAT WAY. The reaper banks a killed
    # run as "failed" - and that overwrote a park, put the item back on the
    # failed shelf with a reopen button, and the next click bought a run.
    if current["status"] in ("parked", "cancelled") and status == "failed":
        activity.log(root, "queue",
                     f"item {item_id} stays {current['status']}: a run ended "
                     f"failed but the item was {current['status']} on purpose",
                     seat=current["seat"], ref=str(item_id))
        return current
    result = _with_observed_writes(root, item_id, status, result)
    with db.tx(root) as conn:
        conn.execute(
            "UPDATE work_item SET status = ?, result = ?, "
            "updated_at = datetime('now') WHERE id = ?",
            (status, clip_result(result), item_id),
        )
    item = get(root, item_id)
    # Item 34 — THE ATTEMPT NUMBER, ON THE LANDING LINE. "item 13 -> done" and
    # "item 13 -> done" (the fix round) read identically in the activity feed
    # and in a completion event, so a human scanning either could not tell a
    # first pass from the third without opening the item. attempts counts
    # reopens, so the running attempt is attempts + 1 — only shown for the
    # terminal statuses a completion actually reports.
    attempt_note = (f" (attempt {int(item.get('attempts') or 0) + 1})"
                    if status in ("done", "failed") else "")
    activity.log(root, "queue",
                 f"item {item_id} -> {status}{attempt_note}: {item['title'][:60]}",
                 seat=item["seat"], ref=str(item_id))
    if status in _LEASE_RELEASING_STATUSES:
        _release_leases(root, item_id)
    _notify(root, item)
    iteration_id = None
    conn = db.connect(root)
    if item["source"] == "playtest" and item["source_ref"].isdigit():
        linked = conn.execute(
            "SELECT s.iteration_id FROM playtest_item i "
            "JOIN playtest_session s ON s.id = i.session_id WHERE i.id = ?",
            (int(item["source_ref"]),)).fetchone()
        iteration_id = int(linked["iteration_id"]) if linked and linked["iteration_id"] else None
    elif item["source"] == "artifact" and item["source_ref"].isdigit():
        linked = conn.execute(
            "SELECT iteration_id FROM artifact_revision WHERE id = ?",
            (int(item["source_ref"]),)).fetchone()
        iteration_id = int(linked["iteration_id"]) if linked and linked["iteration_id"] else None
    if iteration_id:
        iterations.add_event(
            root, iteration_id,
            "resulting_change" if status in ("done", "failed") else "queued_change",
            "work_item", str(item_id), f"Work item {item_id} -> {status}",
            {"status": status, "result": clip_result(result), "seat": item["seat"]})
    return item


def links(root: str | os.PathLike[str]) -> dict:
    """Every item's parents and standing in two queries, for a caller about to
    ask `parents` and `blocker` of a whole board: pass it to both."""
    conn = db.connect(root)
    items = {int(r["id"]): r for r in rows(conn.execute(
        "SELECT id, seat, title, status, depends_on FROM work_item"))}
    out = {i: [int(r["depends_on"])] for i, r in items.items() if r["depends_on"]}
    try:
        extra = rows(conn.execute(
            "SELECT item_id, depends_on FROM work_item_dep "
            "WHERE cut_at IS NULL ORDER BY item_id, depends_on"))
    except Exception:
        extra = []             # pre-migration project: one parent is all there is
    for r in extra:
        have = out.setdefault(int(r["item_id"]), [])
        if int(r["depends_on"]) not in have:
            have.append(int(r["depends_on"]))
    return {"items": items, "parents": out}


def parents(root: str | os.PathLike[str], item_id: int,
            links: Optional[dict] = None) -> list[int]:
    """Every predecessor of this item — the single column AND the extra table.

    A game is a DAG: a scene can need the sprite, the sound and the script.
    `depends_on` holds one parent (and every chain is built on it); the rest
    live in work_item_dep. Cut dependencies are excluded — that is what
    cutting means.
    """
    if links is not None:
        return list(links["parents"].get(int(item_id), ()))
    item = get(root, item_id)
    out = [int(item["depends_on"])] if item.get("depends_on") else []
    try:
        extra = rows(db.connect(root).execute(
            "SELECT depends_on FROM work_item_dep WHERE item_id = ? "
            "AND cut_at IS NULL ORDER BY depends_on", (int(item_id),)))
    except Exception:
        extra = []             # pre-migration project: one parent is all there is
    out.extend(int(r["depends_on"]) for r in extra
               if int(r["depends_on"]) not in out)
    return out


def add_dependency(root: str | os.PathLike[str], item_id: int,
                   depends_on: int) -> dict:
    """Make this item wait for one MORE predecessor.

    The multi-parent half of queue_add's depends_on. Refuses a dependency on
    a fiction (an item silently waiting on nothing dispatches immediately —
    the exact failure the wait was for) and refuses a self-loop.
    """
    get(root, item_id)
    get(root, int(depends_on))
    if int(depends_on) == int(item_id):
        raise ValueError(f"item {item_id} cannot wait for itself")
    with db.tx(root) as conn:
        # A CUT DEPENDENCY CAN BE RE-HUNG. The row stays for the record when
        # a link is cut (cut_by/cut_at), and INSERT OR IGNORE hit that row and
        # did nothing: MEASURED (exit-67-r2 #9, 2026-09-22) "re-hung 9 behind
        # 8" printed and #9 ran without its kit. Re-adding un-cuts it.
        conn.execute(
            "INSERT INTO work_item_dep (item_id, depends_on) VALUES (?, ?) "
            "ON CONFLICT(item_id, depends_on) DO UPDATE SET cut_at = NULL, "
            "cut_by = ''", (int(item_id), int(depends_on)))
    activity.log(root, "queue",
                 f"item {item_id} now also waits for #{int(depends_on)}",
                 ref=str(item_id))
    return {"item": int(item_id), "parents": parents(root, item_id)}


def cut_dependency(root: str | os.PathLike[str], item_id: int,
                   depends_on: int, by: str = "") -> dict:
    """THE REPAIR VERB. Release an item from a predecessor that will never land.

    A cancelled predecessor satisfies nothing (SATISFIED is 'done' alone), so
    before this the successors of a cut item waited forever with no operation
    that could free them — the board's one unreachable state. Cutting is
    recorded rather than deleted: "#13 waited on #12, which was cancelled, and
    a person released it" is exactly the sentence an audit needs later.

    The single `depends_on` column is cleared in place; an extra parent is
    marked cut. Either way the item becomes dispatchable if nothing else holds
    it, and it is the CALLER's job to have decided that is right.
    """
    item = get(root, item_id)
    actor = (by or activity.current_actor() or "the dashboard")[:120]
    dep = int(depends_on)
    if item.get("depends_on") and int(item["depends_on"]) == dep:
        with db.tx(root) as conn:
            conn.execute("UPDATE work_item SET depends_on = NULL WHERE id = ?",
                         (int(item_id),))
    else:
        with db.tx(root) as conn:
            cur = conn.execute(
                "UPDATE work_item_dep SET cut_by = ?, cut_at = datetime('now') "
                "WHERE item_id = ? AND depends_on = ? AND cut_at IS NULL",
                (actor, int(item_id), dep))
            if cur.rowcount != 1:
                raise LookupError(
                    f"item {item_id} does not wait for #{dep} (already cut?)")
    activity.log(root, "queue",
                 f"item {item_id} released from #{dep} by {actor}",
                 seat=item["seat"], ref=str(item_id))
    remaining = parents(root, item_id)
    return {"item": int(item_id), "cut": dep, "by": actor,
            "still_waiting_on": remaining,
            "ready": not remaining and item["status"] == "queued"}


def blocker(root: str | os.PathLike[str], item_id: int,
            links: Optional[dict] = None) -> Optional[dict]:
    """The predecessor this item is still waiting on, or None if it can run.

    Returns the blocking row (id/seat/title/status) rather than a bool because
    every caller that refuses a dispatch has to SAY what it is waiting for —
    "blocked" with no antecedent is the least actionable refusal there is.
    With several parents it reports the FIRST unsatisfied one and counts the
    rest, so a fan-in does not have to be discovered one dispatch at a time.
    """
    unsatisfied = []
    for parent in parents(root, item_id, links):
        try:
            dep = (get(root, int(parent)) if links is None
                   else links["items"][int(parent)])
        except LookupError:
            continue           # deleted predecessor: unblock rather than strand
        if dep["status"] not in SATISFIED:
            unsatisfied.append(dep)
    if not unsatisfied:
        return None
    dep = unsatisfied[0]
    out = {"id": dep["id"], "seat": dep["seat"], "title": dep["title"],
           "status": dep["status"]}
    if len(unsatisfied) > 1:
        out["also_waiting_on"] = [int(d["id"]) for d in unsatisfied[1:]]
    return out


# A predecessor in one of these states is not "still running", it is a DEAD
# LINK: nothing the board does on its own will ever satisfy it. Everything
# queued behind it is invisible work until a human reopens it, closes it as
# superseded, or cuts the dependency. MEASURED (EXIT 67 r2, 2026-09-22): a
# six-link chain's head failed, the director's escalation filed a fresh item
# that did the head's job, and the five links behind the head sat queued and
# silent for an hour while the board read as idle.
DEAD_LINK = ("failed", "parked", "cancelled")


def blocked_chains(root: str | os.PathLike[str]) -> list[dict]:
    """Queued items whose predecessor is a dead link, grouped by that link.

    ``[{"blocker": {id, seat, title, status}, "waiting": [{id, seat, title}]}]``
    — the shape a banner, a digest and an escalation brief can all print.
    """
    conn = db.connect(root)
    queued = rows(conn.execute(
        "SELECT id, seat, title FROM work_item WHERE status = 'queued' "
        "ORDER BY id"))
    by_blocker: dict[int, dict] = {}
    for item in queued:
        held = blocker(root, int(item["id"]))
        if not held or held.get("status") not in DEAD_LINK:
            continue
        entry = by_blocker.setdefault(int(held["id"]), {
            "blocker": {k: held[k] for k in ("id", "seat", "title", "status")},
            "waiting": []})
        entry["waiting"].append({k: item[k] for k in ("id", "seat", "title")})
    return list(by_blocker.values())


# The source stamped on the director item that releases a dead link. Its
# own dispatch is what makes "the board never stays stuck" true: the item is
# filed by autopilot the moment it idles behind a dead link, the director
# agent runs it, and the human is asked only when the director cannot decide.
UNBLOCK_SOURCE = "unblock"


def unblock_item_open(root: str | os.PathLike[str], blocker_id: int) -> bool:
    row = db.connect(root).execute(
        "SELECT 1 FROM work_item WHERE source = ? AND source_ref = ? "
        "AND status IN ('queued', 'dispatched', 'review') LIMIT 1",
        (UNBLOCK_SOURCE, str(int(blocker_id)))).fetchone()
    return row is not None


def file_unblock(root: str | os.PathLike[str], entry: dict) -> Optional[dict]:
    """File ONE director item to release a dead link, unless one is open."""
    b = entry["blocker"]
    if unblock_item_open(root, int(b["id"])):
        return None
    ids = ", ".join(f"#{w['id']}" for w in entry["waiting"])
    brief = (
        f"THE BOARD IS IDLE BEHIND #{b['id']} [{b['seat']}], which is "
        f"{str(b['status']).upper()}: {str(b['title'])[:90]}. Waiting on it: "
        f"{ids}. This item exists so the board never stays stuck; it is done "
        "when something is READY again or the human has been asked one "
        "precise question.\n\n"
        f"1. queue_get({b['id']}) and read its result, its attempts and what is "
        "on disk (the FILES WRITTEN list). If another item already did its job, "
        f"close it as superseded: queue_update(item_id={b['id']}, "
        "status='done', result='superseded by #N: ...').\n"
        "2. If it failed on something a changed brief fixes, and it is under the "
        f"run cap, queue_reopen({b['id']}, reason) with the CHANGE named - never "
        "the same brief again.\n"
        "3. If it was too wide (several deliverables), split it: "
        "queue_add_chain of single-deliverable items, each with an acceptance "
        "line, then queue_cut_dependency on the waiting items so they hang off "
        "the new chain or run free.\n"
        "4. If the waiting items no longer make sense, queue_cancel them with "
        "the reason.\n"
        "5. Only if none of the above can be decided from the board: ask_human "
        "with the one question, and say in your result that you did.\n"
        "Finish with one line naming what is now READY.")
    row = add(root, "director",
              f"UNBLOCK: #{b['id']} [{b['seat']}] is {b['status']} and holds "
              f"{len(entry['waiting'])} item(s)",
              brief=brief, priority=96, source=UNBLOCK_SOURCE,
              source_ref=str(b["id"]))
    activity.log(root, "autodeploy",
                 f"filed #{row['id']} for the director: release #{b['id']} "
                 f"({b['status']}), {len(entry['waiting'])} item(s) wait on it",
                 seat="director", ref=str(row["id"]))
    return row


def release_dependents(root: str | os.PathLike[str], item_id: int,
                       why: str) -> list[int]:
    """A dead item holds NOTHING. Cut every queued successor loose, on the
    record, with what the dead item left on disk written into its brief.

    MEASURED (2026-09-22): one cancelled item held seventeen items behind it
    for hours; a parked one held five. Waiting on something that will never
    land is not caution, it is a stall - and the director's UNBLOCK item
    (file_unblock) still runs to decide whether the RELEASED work should be
    reshaped, but it decides while the board moves, not while it sits.
    Returns the released item ids.
    """
    dead = get(root, item_id)
    said = " ".join(str(why or "").split())[:300]
    try:
        from ..store import writelog
        left = writelog.summary(root, f"item-{int(item_id)}") or ""
    except Exception:
        left = ""
    released: list[int] = []
    # A ticket PARKED FOR A SPLIT is not dead: its work is about to come back
    # as smaller items. Measured (vibe-coder, 2026-10-12): the corpus item was
    # parked for a split, its QA feel check lost the wait, dispatched against
    # a half-written corpus and a blind observer. Dependents move to the split
    # item instead, and the split's brief tells the director to hand them on.
    split_row = db.connect(root).execute(
        "SELECT id FROM work_item WHERE split_of = ? AND source = ? AND "
        "status IN ('queued','dispatched','review','parked')",
        (int(item_id), DECOMPOSE_SOURCE)).fetchone()
    for succ in successors(root, int(item_id)):
        if str(succ.get("status")) != "queued":
            continue
        if split_row is not None:
            try:
                add_dependency(root, int(succ["id"]), int(split_row["id"]))
                cut_dependency(root, int(succ["id"]), int(item_id),
                               by="autopilot")
            except (LookupError, ValueError):
                pass
            continue
        try:
            cut_dependency(root, int(succ["id"]), int(item_id), by="autopilot")
        except LookupError:
            continue
        note = (f"\n\n--- RELEASED ---\nYou waited on #{item_id} [{dead['seat']}] "
                f"({str(dead['title'])[:70]}), which is {str(dead['status']).upper()}"
                + (f": {said}" if said else "") + ". Nothing waits for it any "
                "more. Build on what it actually left"
                + (": " + left[:1500] if left else " (nothing observed on disk)")
                + ". If its output is truly required and missing, fail fast "
                  "naming it; do not rebuild its job inside this item.")
        with db.tx(root) as conn:
            conn.execute("UPDATE work_item SET brief = brief || ? WHERE id = ?",
                         (note, int(succ["id"])))
        released.append(int(succ["id"]))
    if released:
        activity.log(root, "queue",
                     f"item {item_id} is {dead['status']}; released "
                     + ", ".join(f"#{i}" for i in released)
                     + " to run without it", seat=dead["seat"], ref=str(item_id))
        _emit(root, "queue.released", ref=str(item_id),
              payload={"dead": int(item_id), "status": dead["status"],
                       "released": released, "why": said})
    return released


def describe_blocked_chains(chains: list[dict]) -> str:
    """One sentence per dead link, with the three ways out."""
    lines = []
    for entry in chains:
        b = entry["blocker"]
        ids = ", ".join(f"#{w['id']}" for w in entry["waiting"])
        lines.append(
            f"{len(entry['waiting'])} queued item(s) ({ids}) wait on #{b['id']} "
            f"[{b['seat']}] which is {b['status'].upper()}: "
            f"{str(b['title'])[:60]}. Nothing dispatches behind it until you "
            f"queue_reopen(#{b['id']}), close it as superseded "
            f"(queue_update status done with what did its job), or "
            f"queue_cut_dependency on the waiting items.")
    return "\n".join(lines)


def chain(root: str | os.PathLike[str], chain_id: str) -> list[dict]:
    """Every link of one chain, in running order."""
    return rows(db.connect(root).execute(
        "SELECT * FROM work_item WHERE chain_id = ? ORDER BY chain_pos, id",
        (str(chain_id),)))


def successors(root: str | os.PathLike[str], item_id: int) -> list[dict]:
    """Items waiting directly on this one — BOTH mechanisms, one answer.

    It used to read the `depends_on` column alone, which is half the graph:
    the extra parents added by `queue_add_dependency` live in `work_item_dep`,
    and an item waiting through that table was invisible to every caller
    asking "what unblocks when this lands". `parents()` has always merged the
    two; this is the same merge pointed the other way, and the asymmetry was a
    graph that could be walked in one direction only.

    A user should never have to know which of the two stores holds a link. See
    :func:`graph`.
    """
    direct = rows(db.connect(root).execute(
        "SELECT * FROM work_item WHERE depends_on = ? ORDER BY chain_pos, id",
        (int(item_id),)))
    seen = {int(r["id"]) for r in direct}
    try:
        extra = rows(db.connect(root).execute(
            "SELECT i.* FROM work_item i JOIN work_item_dep d ON d.item_id = i.id "
            "WHERE d.depends_on = ? AND d.cut_at IS NULL ORDER BY i.chain_pos, i.id",
            (int(item_id),)))
    except Exception:
        extra = []             # pre-migration project: one parent is all there is
    return direct + [r for r in extra if int(r["id"]) not in seen]


# ---------------------------------------------------------------------------
# DEPENDENCY ORDER, READ BY A HUMAN
# ---------------------------------------------------------------------------
#
# WORK-ITEM IDs ARE CREATION IDENTIFIERS, NOT EXECUTION ORDER, and the board
# presented them as if they were. Observed:
#
#     #42 enlarge rooms       done
#     #45 swap in furniture   running
#     #43 rebuild routes      queued
#
# which reads as a scheduler that skipped #43. It did not. #43 was filed after
# #42; #45 was inserted between them later, because the route measurements had
# to wait for real furniture dimensions. The dependency engine was correct
# throughout. The PRESENTATION made it look broken, and an operator who
# believes the scheduler is broken starts working around it.
#
# THE FIX IS NOT RENUMBERING. Stable ids stay stable — they are in briefs, in
# git commit messages, in result notes and in the human's head. What changes is
# that the human-facing surfaces state the execution order explicitly instead
# of leaving it to be inferred from an ordering that never meant that.
#
#     #43 Rebuild routes
#     WAITING ON #45 Swap in furniture
#
# beats `#43 QUEUED`, and it beats it precisely because it does not require the
# reader to already know the answer.

#: A status that satisfies a dependency. Only 'done' — see cut_dependency.
_TERMINAL = ("done", "cancelled")


def waiting_line(root: str | os.PathLike[str], item_id: int) -> str:
    """"WAITING ON #45 Swap in furniture" — or '' when nothing holds it.

    The one sentence the board was missing. Names the blocker AND ITS TITLE:
    an id alone sends the reader off to look it up, and the whole defect here
    is that people were not looking things up.
    """
    blk = blocker(root, item_id)
    if blk is None:
        return ""
    also = blk.get("also_waiting_on") or []
    tail = (f" (and {len(also)} more: "
            + ", ".join(f"#{i}" for i in also[:4]) + ")") if also else ""
    return f"WAITING ON #{blk['id']} {blk['title']}{tail}"


def graph(root: str | os.PathLike[str], *, limit: int = 400) -> dict:
    """The whole dependency graph, normalised, with a topological READ ORDER.

    ``order`` is a display sequence, not a renumbering: predecessors before
    successors, and within a tier the existing priority/id ordering, so two
    unrelated items keep the order the board already showed them in. Items in a
    cycle (which the add paths refuse to create, but a hand-edited database
    could) come last and are named in ``cycles`` rather than silently dropped.

    Every node carries ``execution_state``, which is the question the operator
    was actually asking:

        running | ready | waiting | blocked | held | done | failed

    ``waiting`` means an ordinary predecessor has not landed yet; ``blocked``
    means one never will on its own (a cancelled or failed parent), which is
    the state that needs a person and used to look identical to ``waiting``.
    """
    items = {int(r["id"]): dict(r)
             for r in list_items(root)[:max(1, int(limit))]}
    parents_of = {i: [p for p in parents(root, i) if p in items] for i in items}
    children_of: dict[int, list[int]] = {i: [] for i in items}
    for child, ups in parents_of.items():
        for up in ups:
            children_of.setdefault(up, []).append(child)

    try:
        held_seats = set(__import__(
            "bgate_core.design.greenlight", fromlist=["x"]).held_seats(root))
    except Exception:
        held_seats = set()

    # Kahn, seeded and tie-broken by the board's own ordering so the display is
    # stable between calls.
    def rank(i: int) -> tuple:
        row = items[i]
        return (-int(row.get("priority") or 0), i)

    pending = {i: len(parents_of[i]) for i in items}
    frontier = sorted([i for i, n in pending.items() if n == 0], key=rank)
    order: list[int] = []
    while frontier:
        node = frontier.pop(0)
        order.append(node)
        for child in children_of.get(node, []):
            pending[child] -= 1
            if pending[child] == 0:
                frontier.append(child)
        frontier.sort(key=rank)
    cycles = sorted(i for i in items if i not in order)
    order.extend(cycles)

    nodes = []
    for position, i in enumerate(order):
        row = items[i]
        status = str(row.get("status") or "")
        unresolved = [p for p in parents_of[i]
                      if str(items[p].get("status")) != "done"]
        dead = [p for p in unresolved
                if str(items[p].get("status")) in _TERMINAL + ("failed",)]
        if status == "dispatched":
            state = "running"
        elif status in ("done", "failed", "cancelled", "review"):
            state = status
        elif str(row.get("seat")) in held_seats:
            state = "held"
        elif str(row.get("source") or "") in HELD_SOURCES:
            state = "held"
        elif dead:
            state = "blocked"
        elif unresolved:
            state = "waiting"
        else:
            state = "ready"
        nodes.append({
            "id": i,
            "title": row.get("title", ""),
            "seat": row.get("seat", ""),
            "status": status,
            "execution_state": state,
            "execution_position": position,
            "depends_on": parents_of[i],
            "unresolved": unresolved,
            "blocking_now": (unresolved[0] if unresolved else None),
            "unblocks": sorted(children_of.get(i, [])),
            "waiting_line": (
                f"WAITING ON #{unresolved[0]} {items[unresolved[0]]['title']}"
                if unresolved else ""),
            "in_cycle": i in cycles,
        })
    return {
        "nodes": nodes,
        "order": order,
        "cycles": cycles,
        "note": ("`order` is a DISPLAY order derived from the dependency "
                 "graph. Ids are creation identifiers and are never "
                 "renumbered — read `execution_position`, not `id`, for what "
                 "runs when."),
        "sources": ("work_item.depends_on and work_item_dep are one graph "
                    "here; which table holds a link is not a question anybody "
                    "should have to answer."),
    }


def execution_path(root: str | os.PathLike[str], item_id: int) -> list[dict]:
    """The chain that has to happen before this item, in the order it happens.

    What ``#42 -> #45 -> #43`` looks like as data. Multiple parents are
    followed depth-first through the currently-blocking one, with the rest
    named on each node, because "which of my three parents is holding me right
    now" is the question and the other two are context.
    """
    seen: set[int] = set()
    out: list[dict] = []

    def walk(node: int) -> None:
        if node in seen:
            return
        seen.add(node)
        try:
            row = get(root, node)
        except LookupError:
            return
        for parent in parents(root, node):
            walk(parent)
        out.append({"id": node, "title": row["title"], "seat": row["seat"],
                    "status": row["status"],
                    "depends_on": parents(root, node)})

    walk(int(item_id))
    return out


def complete(root: str | os.PathLike[str], item_id: int, result: str = "",
             failed: bool = False, skip_gate: Optional[bool] = None) -> dict:
    """An agent reporting the end of its own run — THROUGH the approval gate.

    Every completion path funnels here (the MCP queue_complete tool, the
    dispatcher's exit handler) so the gate is one decision in one place. Before
    this existed, "done" was written directly by three callers, which is exactly
    how a setting like this ends up honoured in two of them.

    A failure is always a failure: the builder's gate holds work for approval, it
    does not ask anyone to bless a crash.

    THIS is where the completion event is emitted, not set_status: set_status is
    also how a reopen, a reject's parking step and the reaper's bookkeeping move
    an item, and emitting there would put transitions on the bus that no
    subscriber can act on — a router seeing item.failed for the failed half of a
    rejection would try to auto-reopen work a human is already sending back.
    """
    from . import gates as _gates

    # WHO CLOSED IT, AND WHETHER A REVIEWER IS OWED. The QA gate reviews state
    # at close, so a HAND-CLOSE — which is what a killed-but-successful run
    # leaves a human doing — files a reviewer against a result note describing
    # work that may already have been superseded. Measured: an agent was
    # dispatched, and paid for, to verify block-modelled vehicles that had been
    # replaced by image-to-3D generation days earlier.
    #
    # The default is not "always skip a human's close": a human closing an
    # agent's finished work is exactly the case worth reviewing. It is
    # "skip when a human closes work the agent did not report itself", which is
    # what `skip_gate=None` resolves to below — the caller may still say either
    # way explicitly.
    closer = activity.current_actor()
    by_machine = activity.is_machine(closer)
    if skip_gate is None:
        skip_gate = not by_machine and not failed
    is_checkpoint = bool(int(get(root, item_id).get("checkpoint") or 0))
    if failed:
        item = set_status(root, item_id, "failed", result=result)
    elif _gates.holds_for_human(root) or is_checkpoint:
        # A HUMAN CHECKPOINT parks for sign-off whatever the gate mode is:
        # the human chose this point while planning, so the board stops here
        # and only here, with everything since the last checkpoint listed.
        item = set_status(root, item_id, "review", result=result)
        if is_checkpoint:
            _ask_checkpoint(root, item)
    else:
        item = set_status(root, item_id, "done", result=result)
    # NOT droppable telemetry, retried and then SHOUTED. gate_skip is policy:
    # losing it means the QA gate pays a reviewer for a hand-close — the exact
    # failure migration 0017 exists to prevent — with zero trace the stamp was
    # lost. The completion itself must still never be lost to this, so a
    # second failure logs the loss loudly instead of raising.
    for attempt in (0, 1):
        try:
            with db.tx(root) as conn:
                conn.execute(
                    "UPDATE work_item SET closed_by = ?, gate_skip = ? "
                    "WHERE id = ?",
                    (closer[:120], 1 if skip_gate else 0, item_id))
            item = get(root, item_id)
            break
        except Exception as exc:
            if attempt:
                try:
                    activity.log(root, "queue",
                                 f"LOST STAMP on #{item_id}: closed_by/"
                                 f"gate_skip could not be written "
                                 f"({type(exc).__name__}) — the QA gate may "
                                 "review a hand-close", ref=str(item_id))
                except Exception:
                    pass
    kind = _COMPLETION_KINDS.get(item["status"])
    if kind:
        _emit(root, kind, ref=str(item_id), payload=_item_event_payload(item))
    return item


def checkpoint_digest(root: str | os.PathLike[str], item_id: int) -> list[dict]:
    """Everything that landed upstream of this checkpoint since the previous
    one: the ancestors, walked back until an earlier checkpoint stops the
    walk. What the human is actually signing off."""
    seen: set[int] = set()
    out: list[dict] = []
    todo = [p["id"] if isinstance(p, dict) else int(p)
            for p in _parent_ids(root, int(item_id))]
    while todo:
        i = int(todo.pop())
        if i in seen:
            continue
        seen.add(i)
        try:
            row = get(root, i)
        except LookupError:
            continue
        out.append({"id": i, "seat": row["seat"], "title": row["title"][:100],
                    "status": row["status"], "runs": runs_of(row)})
        if int(row.get("checkpoint") or 0):
            continue                      # the previous sign-off covers the rest
        todo.extend(_parent_ids(root, i))
    return sorted(out, key=lambda r: r["id"])


def _parent_ids(root: str | os.PathLike[str], item_id: int) -> list[int]:
    try:
        return [int(p) for p in parents(root, int(item_id))]
    except Exception:                                             # noqa: BLE001
        return []


def _ask_checkpoint(root: str | os.PathLike[str], item: dict) -> None:
    """Put the checkpoint in front of the human, once. Never raises."""
    try:
        from . import steerbox as _steerbox
        tag = f"CHECKPOINT #{item['id']}"
        if any(tag in str(q.get("question") or "")
               for q in _steerbox.open_questions(root)):
            return
        batch = checkpoint_digest(root, int(item["id"]))
        lines = "; ".join(f"#{b['id']} {b['title'][:50]} ({b['status']})"
                          for b in batch[:12])
        note = str(item.get("checkpoint_note") or "").strip()
        _steerbox.ask(
            root,
            f"{tag}: {item['title'][:100]} is done and waits for you."
            + (f" Look at: {note}." if note else "")
            + (f" Since the last checkpoint: {lines}." if lines else "")
            + " Approve to release everything behind it, or reject with what "
              "to change.",
            refs=[f"item:{item['id']}"], seat=item.get("seat") or "director",
            by="checkpoint",
            options=["APPROVE: release the work behind it",
                     "REJECT: send it back with a reason",
                     "I will look at the build first"])
    except Exception:                                             # noqa: BLE001
        pass


def approve(root: str | os.PathLike[str], item_id: int, note: str = "",
            by: str = "") -> dict:
    """The human saying yes: 'review' -> 'done', which releases the chain.

    ``by`` is recorded because an approval nobody signed is not an approval —
    and because an agent must not be able to approve its own work, the caller
    that stamps this is the dashboard (a human session), not a seat tool.
    """
    item = get(root, item_id)
    if item["status"] != "review":
        raise ValueError(f"item {item_id} is {item['status']!r} — only an item "
                         "waiting in review can be approved")
    actor = by or activity.current_actor()
    with db.tx(root) as conn:
        conn.execute("UPDATE work_item SET approved_by = ? WHERE id = ?",
                     (actor[:120], item_id))
    note = (note or "").strip()
    tail = f"\n\nAPPROVED by {actor}" + (f": {note[:400]}" if note else "")
    released = set_status(root, item_id, "done",
                         result=(item.get("result") or "") + tail)
    # item.approved rather than item.done: the completion was already announced
    # when the item parked in 'review', and a second item.done would make every
    # subscriber act twice on one piece of work. What is new here is that a human
    # signed it and the chain behind it is now free.
    _emit(root, "item.approved", ref=str(item_id),
          payload={**_item_event_payload(released), "by": actor[:120],
                   "note": note[:400]})
    return released


def reject(root: str | os.PathLike[str], item_id: int, reason: str,
           by: str = "") -> dict:
    """The human saying no: back to 'queued' with the reason in the brief.

    Same motion as ``reopen`` (and it reuses it) so a rejected item is
    indistinguishable from a QA-failed one downstream — one fix path, one round
    counter, one place the next agent looks for what to change.
    """
    item = get(root, item_id)
    if item["status"] != "review":
        raise ValueError(f"item {item_id} is {item['status']!r} — only an item "
                         "waiting in review can be rejected")
    reason = (reason or "").strip()
    if not reason:
        raise ValueError("a rejection needs a reason — say exactly what to fix")
    actor = by or activity.current_actor()
    # reopen() guards on done/failed/cancelled, which 'review' is not: it is not
    # a finished state, it is a held one. Park it as failed first so the one
    # reopen path (and its round counter) stays the only way work comes back.
    set_status(root, item_id, "failed", result=f"rejected by {actor}")
    sent_back = reopen(root, item_id, f"REJECTED by {actor}: {reason}")
    # After the reopen, so the payload's status is 'queued' — what a subscriber
    # would see if it went and looked. Emitting between the two writes would
    # publish the 'failed' half, which is bookkeeping, not what happened.
    _emit(root, "item.rejected", ref=str(item_id),
          payload={**_item_event_payload(sent_back), "by": actor[:120],
                   "reason": reason[:400]})
    _record_human_rejections(root, sent_back, reason, actor)
    return sent_back


def stop(root: str | os.PathLike[str], item_id: int, by: str = "",
         reason: str = "") -> dict:
    """A HUMAN ended this run. Bank it as failed, and say so in a column.

    ``status`` stays 'failed' and that is deliberate — the item did not finish,
    it is worth reopening, and 'failed' is what reopen(), the QA gate query, the
    chain interlock and the console's lanes all key on. Inventing a sixth status
    would change behaviour in every one of those by omission.

    What was missing is the CAUSE, which is a different question from the status
    and now has its own field. Before this the only evidence was English in the
    result note, so ``status: failed`` covered both "the agent crashed" and "a
    person pressed stop" with no way to tell them apart except by reading. Three
    items across three seats flipped to failed in the same second during a STOP
    ALL and read as three separate bugs; a same-second multi-seat failure is the
    signature of a systemic event, and nothing could see it.

    Two things worth remembering about a stopped run, because both surprised
    somebody: a stop often lands AFTER the valuable work, so check what survived
    before assuming loss — and ``stopped_at`` is kept separate from
    ``updated_at`` so a stopped item that is later reopened and re-run still says
    it was stopped once, three rounds ago, rather than claiming it just now.
    """
    actor = (by or activity.current_actor() or "the dashboard")[:120]
    said = (reason or "").strip() or (
        f"stopped by {actor} — this run was ended by hand, "
        "it did not die on its own")
    item = set_status(root, item_id, "failed", result=said)
    # stopped_by is policy, not telemetry: was_stopped() reads it to keep the
    # follow-up router from auto-retrying a run a human deliberately ended.
    # Same retry-then-shout shape as the gate_skip stamp in complete().
    for attempt in (0, 1):
        try:
            with db.tx(root) as conn:
                conn.execute(
                    "UPDATE work_item SET stopped_by = ?, "
                    "stopped_at = datetime('now') WHERE id = ?",
                    (actor, item_id))
            item = get(root, item_id)
            break
        except Exception as exc:
            if attempt:
                try:
                    activity.log(root, "queue",
                                 f"LOST STAMP on #{item_id}: stopped_by could "
                                 f"not be written ({type(exc).__name__}) — "
                                 "the router may auto-retry a human stop",
                                 ref=str(item_id))
                except Exception:
                    pass
    # ON THE HEARTBEAT AS A STOP, not just as another 'failed'. set_status above
    # already appended its line, but it ran before the column was stamped and it
    # says exactly what a crash says. A watcher tailing the stream during a STOP
    # ALL would otherwise see a burst of identical failures and have to open the
    # database to learn a person caused them.
    _notify(root, {**item, "status": "stopped"})
    _emit(root, "item.stopped", ref=str(item_id),
          payload={**_item_event_payload(item), "by": actor})
    return item


def note_auto_retry(root: str | os.PathLike[str], item_id: int) -> int:
    """Record that the HARNESS bought this item another round. Returns the total.

    Written next to the other item writes, and in the same transaction style,
    because the number is a spend control: the follow-up router's cap on
    automatic re-dispatch is enforced against this column and nothing else. A
    counter kept in the router's memory resets when the dashboard restarts, and
    a cap that a restart clears is a cap that a structurally-broken item (a
    missing key, a credit block) escapes by simply failing long enough.

    Deliberately separate from ``attempts``: that counts every round the item
    has had, including a human's reopen and a QA rejection. Charging a person's
    own retry against the automatic budget would deny the one free attempt to
    the items somebody is already working on.

    Best-effort on a project whose database predates the column (migration
    0041) — a bookkeeping write must not lose the reopen it is describing. It
    returns 0 in that case, which reads as 'no automatic retries recorded', and
    the caller's cap is then enforced by ``attempts`` alone.
    """
    try:
        with db.tx(root) as conn:
            conn.execute(
                "UPDATE work_item SET auto_retries = COALESCE(auto_retries, 0) + 1 "
                "WHERE id = ?", (int(item_id),))
        return int(get(root, item_id).get("auto_retries") or 0)
    except Exception:
        return 0


# A FAILURE THAT NAMES ITS NEXT MOVE IS NOT THE FAILURE THE CAP WAS BUILT FOR.
#
# followup's automatic retry budget is one round and its stated reason is sound:
# a STRUCTURAL failure - a missing key, a credit block, an asset that does not
# exist, a lane the seat cannot write to - fails identically every round, so
# every retry past the first buys the same blocker at the same price.
#
# It is wrong for the other kind. Iterative craft work fails by NARROWING.
# MEASURED, on one rig repair: round one blamed knee weight-bleed, round two
# found the real defect was non-manifold damage in the ankle, round three
# cleaned that patch's topology (9550 -> 0 non-manifold faces) and left only a
# union seam. Each round was cheaper and more specific than the one before, and
# the run that ended it closed 'failed' while holding an untried, cheaper
# approach it had just written into its own result note - because one automatic
# round was the entire budget, and the escalation that followed handed a human a
# diagnosis instead of an asset.
#
# So the CLASS IS DECLARED BY THE AGENT THAT HIT IT, which is the only party
# that knows: an explicit next_approach on queue_complete buys exactly one extra
# automatic round (see followup.PROGRESS_BONUS - it is a bonus, not a bypass;
# qa.max_rounds still ends it). It rides in the result text rather than in a
# column so a project whose database predates this gets the behaviour anyway,
# and so the human reading the board sees the same sentence the router acted on.
NEXT_APPROACH_MARKER = "NEXT APPROACH (untried):"
MAX_NEXT_APPROACH = 600


def with_next_approach(result: str, next_approach: str) -> str:
    """A result paragraph with the agent's next move appended, machine-readably.

    Whitespace is collapsed because the marker is parsed by ``next_approach_of``
    off the tail of the note, and a multi-paragraph "next approach" that runs
    past the clip would come back to the retry as half a sentence.
    """
    text = " ".join((next_approach or "").split())
    if not text:
        return result
    return ((result or "").rstrip() + '\n\n' + NEXT_APPROACH_MARKER + " "
            + text[:MAX_NEXT_APPROACH])


def next_approach_of(item: dict) -> str:
    """What a failed item said to try next, or "" - the retry-class signal.

    ``rpartition``, so a run that quoted the previous attempt's note (a reopen
    appends the old result to the brief, and agents echo it) is read for ITS
    own last word rather than for the round before it.
    """
    body = str((item or {}).get("result") or "")
    _, sep, tail = body.rpartition(NEXT_APPROACH_MARKER)
    return tail.strip()[:MAX_NEXT_APPROACH] if sep else ""


MAX_PREMISE = 1200


def premise_refuted(root: str | os.PathLike[str], item_id: int, *,
                    claim: str, measured: str, did_instead: str,
                    by: str = "") -> dict:
    """THE BRIEF WAS WRONG, AND HERE IS THE MEASUREMENT. A real outcome.

    THE MOST VALUABLE THING AGENTS DID IN THE BENCHMARK, and until now it
    survived only as prose in a result note — where it dies with the item.
    Three times an agent was handed a brief containing a false MEASURED
    premise, twice authored by the director:

      * an item filed on a "0.14 m guard clearance" that was in fact a task
        marker 2.75 m from the real target. The agent measured, refused to move
        furniture that was fine, and fixed the mislabelled assertion instead —
        adding the missing half of the gate and a deliberately-wrong control.
      * a briefed "blind spot" in a vision cone. The agent traced the
        implementation, found the cone used the flattened horizontal bearing so
        the claimed blind spot could not exist, said so, and built the correct
        fix anyway.
      * an inherited PASS from a previous attempt. The agent distrusted it,
        found the driver bug behind it, and fixed that instead.

    Each of those prevented a wrong fix from shipping. None of them was
    visible on the board, none was searchable, and none reached the author of
    the brief in a form that would stop them writing the next one the same way.

    THREE FIELDS, ALL REQUIRED, and the middle one is the point: a refutation
    without a measurement is a disagreement, and a disagreement is not evidence.
    Recording one does NOT close the item — an agent that refuted a premise
    usually went on to do the right work, and the outcome of that is a separate
    question from this.
    """
    item = get(root, item_id)
    parts = {"claim": claim, "measured": measured, "did_instead": did_instead}
    for name, value in parts.items():
        cleaned = " ".join(str(value or "").split())
        if len(cleaned) < 10:
            raise ValueError(
                f"{name} is required and has to be a sentence. A refutation is "
                "worth something because it carries the claim as stated, the "
                "measurement that contradicts it, and what you did instead — "
                "drop any one of those and it is an opinion.")
        parts[name] = cleaned[:MAX_PREMISE]
    actor = (by or activity.current_actor() or "")[:120]
    row = {"id": int(item_id), "seat": item["seat"], "by": actor, **parts}
    _emit(root, "item.premise_refuted", ref=str(item_id), payload=row)
    activity.log(root, "queue",
                 f"PREMISE REFUTED on #{item_id}: {parts['claim'][:100]} — "
                 f"measured: {parts['measured'][:100]}",
                 seat=item["seat"], ref=str(item_id))
    note = ("\n\nPREMISE REFUTED — this brief contained a measured claim that "
            "is not true.\n"
            f"  CLAIMED:  {parts['claim']}\n"
            f"  MEASURED: {parts['measured']}\n"
            f"  INSTEAD:  {parts['did_instead']}")
    try:
        with db.tx(root) as conn:
            conn.execute(
                "UPDATE work_item SET result = ? WHERE id = ?",
                (clip_result((item.get("result") or "") + note), int(item_id)))
    except Exception:                                             # noqa: BLE001
        pass
    return {**row, "recorded": True,
            "note": "the item is NOT closed by this — report its own outcome "
                    "separately"}


def refutations(root: str | os.PathLike[str], limit: int = 50) -> list[dict]:
    """Every refuted premise on this board, newest first. For the digest."""
    try:
        rows_ = db.connect(root).execute(
            "SELECT id, ref, payload, created_at FROM event WHERE kind = ? "
            "ORDER BY id DESC LIMIT ?",
            ("item.premise_refuted", max(1, int(limit)))).fetchall()
    except Exception:
        return []
    out = []
    for row in rows_:
        try:
            got = json.loads(row["payload"] or "{}")
        except Exception:
            got = {}
        out.append({"at": row["created_at"], "item": row["ref"], **got})
    return out


def mark_exhausted(root: str | os.PathLike[str], item_id: int,
                   why: str) -> dict:
    """The harness has stopped buying rounds for this item. Say so ON THE ROW.

    Called when the follow-up router escalates instead of retrying. Before
    this the fact lived only in the router's decision and in a director item
    filed elsewhere; the item itself carried two counters and left every
    reader to do the arithmetic. Two readers did it differently.

    Exhausted work does not dispatch (see :func:`ready`) and is not offered by
    :func:`next_for`. Only a reopen clears it, which is the explicit human or
    director action the state exists to require.
    """
    said = " ".join(str(why or "").split())[:600] or (
        "the automatic retry budget is spent")
    try:
        with db.tx(root) as conn:
            conn.execute(
                "UPDATE work_item SET exhausted_at = datetime('now'), "
                "exhausted_why = ? WHERE id = ?", (said, int(item_id)))
    except Exception:
        # A project whose database predates migration 0043. The escalation
        # itself already landed; losing the stamp must not lose that.
        return get(root, item_id)
    activity.log(root, "queue",
                 f"item {item_id} is exhausted: {said[:120]}", ref=str(item_id))
    _emit(root, "item.failed", ref=str(item_id),
          payload={"id": int(item_id), "exhausted": True, "why": said})
    release_dependents(root, item_id, f"exhausted: {said}")
    return get(root, item_id)


def is_exhausted(item: dict) -> bool:
    """Has the harness stopped retrying this item? Never raises."""
    return bool((item or {}).get("exhausted_at"))


def was_stopped(item: dict) -> bool:
    """Did a human end this run, as opposed to it dying?

    A helper rather than an inline truth test because callers kept reaching for
    the prose. ``stopped_by`` is absent on a project that has not migrated and
    empty on every crash, so this is the one place that has to be careful about
    the difference between "no" and "cannot tell".
    """
    return bool((item or {}).get("stopped_by"))


def park(root: str | os.PathLike[str], item_id: int, reason: str) -> dict:
    """Take a queued/dispatched item OFF the board without calling it dead.

    ITEM 26 (EXIT 67). Parking 18 items the night this was found took raw SQL
    UPDATEs on ``work_item`` because there was nothing between "still queued"
    and "cancelled forever" — and 'cancelled' reads, to reopen() and every
    chain/gate query, as work that is DONE being considered, which parked work
    is not. ``ready()`` excludes 'parked' the same way it excludes any other
    non-'queued' status, so a parked item is simply invisible to both
    dispatchers until unpark() puts it back.

    Refuses on a terminal status (done/failed/cancelled/parked already) —
    those are not "on the board" in the sense parking is for, and calling
    unpark() on them would silently resurrect finished or already-cancelled
    work.
    """
    item = get(root, item_id)
    if item["status"] in ("done", "cancelled", "parked"):
        raise ValueError(f"item {item_id} is already {item['status']!r} — "
                         "parking only applies to live board work")
    reason = (reason or "").strip()
    if not reason:
        raise ValueError("reason is required — say why this is parked")
    prior_status = item["status"]
    with db.tx(root) as conn:
        conn.execute(
            "UPDATE work_item SET status = 'parked', "
            "updated_at = datetime('now') WHERE id = ?", (item_id,))
    _release_leases(root, item_id)
    item = get(root, item_id)
    activity.log(root, "queue",
                 f"item {item_id} parked (was {prior_status}): {reason[:120]}",
                 seat=item["seat"], ref=str(item_id))
    _emit(root, "item.parked", ref=str(item_id),
          payload={**_item_event_payload(item), "reason": reason,
                   "prior_status": prior_status})
    release_dependents(root, item_id, f"parked: {reason}")
    return item


def unpark(root: str | os.PathLike[str], item_id: int) -> dict:
    """Put a parked item back on the board, as 'queued'.

    Always returns to 'queued' rather than whatever it was parked from
    (dispatched, integrating): the agent that was running it is long gone by
    the time a human gets around to unparking, so there is no run to resume —
    only work to dispatch again.
    """
    item = get(root, item_id)
    if item["status"] != "parked":
        raise ValueError(f"item {item_id} is {item['status']!r}, not parked")
    return set_status(root, item_id, "queued",
                      result="unparked — back on the board")


def cancel(root: str | os.PathLike[str], item_id: int, reason: str) -> dict:
    """A human calling work off for good — distinct from park (may come back)
    and from stop() (an agent was killed mid-run; this is for work that never
    got that far, or that a human has decided not to run at all).
    """
    item = get(root, item_id)
    if item["status"] in ("done", "cancelled"):
        raise ValueError(f"item {item_id} is already {item['status']!r}")
    reason = (reason or "").strip()
    said = reason or f"cancelled by {activity.current_actor() or 'the dashboard'}"
    out = set_status(root, item_id, "cancelled", result=said)
    release_dependents(root, item_id, said)
    return out


def awaiting_review(root: str | os.PathLike[str]) -> list[dict]:
    """What the human owes an answer on, oldest first — a drain list."""
    return rows(db.connect(root).execute(
        "SELECT * FROM work_item WHERE status = 'review' "
        "ORDER BY updated_at, id"))


def format_frame_verdicts(frame_gate: dict) -> str:
    """A framegate.gate_sheet() result -> the per-frame text a reopen brief
    carries.

    MEASURED (ITEM 12, EXIT 67 refinement): the reopen text for a failed art
    item said "regenerate only what is actually wrong" with no per-frame
    verdict, so the agent had nothing to act on but the sheet itself - it
    could not tell WHICH frame was wrong or WHY without re-running the gate
    by hand. Every failed frame gets its own line: the pose name, which
    check(s) fired, and the measured value against the threshold - the exact
    three facts the item asks for. A frame_gate with nothing failed returns
    "" (nothing to add - a caller should not stamp an empty section).
    """
    failed = list(frame_gate.get("failed") or [])
    if not failed:
        return ""
    frames = frame_gate.get("frames") or {}
    lines = [f"PER-FRAME VERDICTS ({len(failed)} frame(s) failed the identity gate):"]
    for pname in failed:
        v = frames.get(pname) or {}
        fired = [c for c in (v.get("checks") or []) if c.get("fired")]
        if not fired:
            lines.append(f"  - {pname}: failed (no check detail recorded)")
            continue
        for c in fired:
            lines.append(
                f"  - {pname}: {c['name']} - measured {c['measured']!r} "
                f"vs threshold {c['threshold']!r} ({c.get('detail', '')})")
    return "\n".join(lines)


DEFAULT_SPLIT_AFTER = 2


def split_after(root: str | os.PathLike[str]) -> int:
    """Runs an item gets before a machine reopen becomes a split. 0 = off."""
    try:
        from ..store import settings as _settings
        got = _settings.get(root, "dispatch.split_after_runs")
        return max(0, int(DEFAULT_SPLIT_AFTER if got is None else got))
    except Exception:
        return DEFAULT_SPLIT_AFTER


def _should_decompose(root: str | os.PathLike[str], item: dict) -> bool:
    limit = split_after(root)
    if not limit or runs_of(item) < limit:
        return False
    if str(item.get("source") or "") in PROCESS_SOURCES:
        return False                      # gates and splits are not split
    return activity.is_machine(activity.current_actor())


def request_split(root: str | os.PathLike[str], item_id: int,
                  reason: str) -> dict:
    """Park the ticket and hand the director its history to split.

    Idempotent: one open decomposition per ticket. The parked item comes back
    with `split_requested` naming the director item.
    """
    item = get(root, item_id)
    conn = db.connect(root)
    existing = conn.execute(
        "SELECT id FROM work_item WHERE split_of = ? AND source = ? AND "
        "status IN ('queued','dispatched','review','parked')",
        (int(item_id), DECOMPOSE_SOURCE)).fetchone()
    if item["status"] in ("done", "cancelled"):
        set_status(root, item_id, "queued", result="held for a split")

    def _park() -> None:
        # AFTER the split item exists: parking releases dependents, and they
        # are handed to the split item only if there is one to hand them to.
        if get(root, item_id)["status"] != "parked":
            park(root, item_id, f"split requested after {runs_of(item)} "
                                f"run(s): {reason[:200]}")

    if existing:
        _park()
        return {**get(root, item_id), "split_requested": int(existing["id"])}
    history = re.findall(r"--- REOPENED \(attempt \d+\) ---\n(.{0,300})",
                         item.get("brief") or "", re.S)
    try:
        from ..store import writelog
        on_disk = writelog.summary(root, f"item-{item_id}") or ""
    except Exception:                                             # noqa: BLE001
        on_disk = ""
    earlier = ("EARLIER FAILURES:\n- "
               + "\n- ".join(h.strip()[:300] for h in history) + "\n\n"
               if history else "")
    disk = f"ALREADY ON DISK:\n{on_disk[:1500]}\n\n" if on_disk else ""
    brief = (
        f"SPLIT #{item_id} - it has had {runs_of(item)} run(s) and is being "
        "asked for another. That is a brief the wrong shape, not bad luck.\n\n"
        f"TICKET: [{item['seat']}] {item['title']}\n"
        f"ACCEPTANCE: {item.get('acceptance') or '(none written)'}\n\n"
        f"WHY THE LAST RUN FAILED: {reason[:800]}\n\n"
        + earlier + disk
        + "DO THIS:\n"
        "1. Read the original brief (queue_get) and the failures above. Name "
        "the separate deliverables it actually contains.\n"
        "2. queue_add_chain with ONE deliverable per link: size small or "
        "medium, ONE acceptance check each, the work already on disk named "
        "so nothing is redone. Put the part that failed first.\n"
        f"3. queue_cancel #{item_id} with 'split into #a-#b'. If it truly is "
        f"one deliverable, queue_unpark #{item_id} instead and say what "
        "changes about the next run - another identical run is not an "
        "option.\n"
        f"4. Items that waited on #{item_id} now wait on THIS item. Before you "
        "complete, make each of them wait on your LAST new link too "
        "(queue_add_dependency), or they dispatch the moment this item "
        "closes, ahead of the work they need.")
    split = add(root, "director", f"SPLIT #{item_id}: {item['title'][:80]}",
                brief=brief, priority=9, source=DECOMPOSE_SOURCE,
                source_ref=str(item_id), size="small",
                acceptance=f"#{item_id} is cancelled or unparked and its work "
                           "is on the board as single-deliverable items",
                split_of=int(item_id))
    _park()
    activity.log(root, "queue", f"#{item_id} parked for a split after "
                                f"{runs_of(item)} run(s) - #{split['id']}",
                 seat=item["seat"], ref=str(item_id))
    return {**get(root, item_id), "split_requested": int(split["id"])}


def reopen(root: str | os.PathLike[str], item_id: int, reason: str, *,
          frame_verdicts: Optional[dict] = None,
          after: Optional[int] = None) -> dict:
    """Send a done/failed item back to 'queued' for another round.

    Retrying failed work is the most common motion in an agent runner, and the
    reason is the whole payload: it is APPENDED to the brief so the next agent
    reads exactly what to fix rather than repeating the run that failed.
    ``attempts`` counts the rounds, which is what makes a loop visible.

    frame_verdicts, when given a framegate.gate_sheet() result, is formatted
    (format_frame_verdicts) and appended alongside the reason - see ITEM 12:
    a reopened art item names WHICH frames and WHICH check, not just "wrong".
    """
    item = get(root, item_id)
    # A REOPEN OF AN OPEN ITEM IS A NO-OP, NOT A SECOND RUN. MEASURED
    # (exit-67-r2 #8, 2026-09-22): the director reopened a killed item and the
    # follow-up router's auto-retry reopened it again a second later; the
    # queued row's run count went 1 -> 2 without a run in between, and the
    # failure escalation then cancelled it at the cap.
    if str(item.get("status") or "") in ("queued", "dispatched"):
        return item
    if item["status"] not in ("done", "failed", "cancelled"):
        raise ValueError(f"item {item_id} is {item['status']!r} — only "
                         "done/failed/cancelled items can be reopened")
    # A RE-RUN BEHIND A FIX IS NOT A RE-ROLL. The run cap stops the same brief
    # being bought again and again; a gate that fails on a defect, gets the
    # defect fixed by another item and re-runs behind it is the loop working
    # (a gate item found a wall per run and was told "no more runs" on
    # the fourth). `after` names the fix; the reopen hangs behind it and does
    # not count against the cap.
    if after is None and at_attempt_cap(root, item):
        raise ValueError(attempt_cap_message(root, item))
    reason = (reason or "").strip()
    if not reason:
        raise ValueError("reason is required — say exactly what to fix")
    # SPLIT, DON'T RE-ROLL. An item that needs a further run after its
    # split_after_runs-th is a brief the wrong shape, and another run of the
    # same brief is the nine-runs-$33 ticket. A MACHINE asking for that run
    # gets a decomposition instead: the item is parked and the director is
    # handed the history to split it. A human reopen still goes through - the
    # human has decided.
    if after is None and _should_decompose(root, item):
        return request_split(root, item_id, reason)
    # WHAT IS ALREADY ON DISK RIDES INTO THE NEXT ROUND. A reopen used to hand
    # the agent nothing but the reason, so a run that was stopped by a ceiling
    # or stranded by a dashboard restart was repeated from scratch — paying
    # twice for files that were already sitting there correct. The harness
    # observed every one of those writes; not passing them on was the waste.
    already = ""
    try:
        from ..store import writelog
        observed = writelog.summary(root, f"item-{item_id}")
        if observed:
            # Once: the salvage block in the reason may already list them.
            if "ALREADY ON DISK" not in reason:
                already = ("\n\nALREADY ON DISK from the previous attempt (seen by "
                           "the harness); read before writing:\n" + observed)
    except Exception:
        already = ""
    verdict_text = ""
    if frame_verdicts:
        try:
            formatted = format_frame_verdicts(frame_verdicts)
            if formatted:
                verdict_text = "\n\n" + formatted
        except Exception:
            verdict_text = ""
    stamp = (("\n\n--- REOPENED (attempt %d) ---\n" % (item["attempts"] + 2))
             + reason + verdict_text + already)
    update(root, item_id, brief=(item["brief"] or "") + stamp[:6000])
    with db.tx(root) as conn:
        if after is not None:
            fix = get(root, int(after))
            if fix["status"] in ("done", "cancelled"):
                raise ValueError(f"#{after} is {fix['status']}; a reopen hangs "
                                 "behind work that is still to land")
        if after is not None:
            # The count starts again behind a fix: the runs before it were
            # spent finding the defect, not re-rolling the same brief. The run
            # history itself is untouched (agentreg keeps every run).
            conn.execute("UPDATE work_item SET attempts = 0 WHERE id = ?",
                         (item_id,))
        else:
            conn.execute("UPDATE work_item SET attempts = attempts + 1 "
                         "WHERE id = ?", (item_id,))
    # A REOPEN IS THE HUMAN ACTION THAT CLEARS EXHAUSTION. Whoever reopens has
    # decided this is worth another round; leaving the stamp on would mean the
    # dispatcher still refused it and the reopen did nothing visible.
    try:
        with db.tx(root) as conn:
            conn.execute("UPDATE work_item SET exhausted_at = NULL, "
                         "exhausted_why = '' WHERE id = ?", (item_id,))
    except Exception:
        pass                              # pre-0043 database: nothing to clear
    out = set_status(root, item_id, "queued",
                     result="reopened: " + clip_reason(reason))
    if after is not None:
        add_dependency(root, int(item_id), int(after))
    return out


# Columns dispatch owns: they describe the RUN, not the request, so they are
# deliberately out of update()'s reach — a reviewer editing a brief must not be
# able to rewrite what a run cost or where it branched from.
_RUN_FIELDS = ("actor", "base_commit", "branch", "worktree", "num_turns",
               "total_cost_usd", "max_runtime_s")


def set_run_fields(root: str | os.PathLike[str], item_id: int, **fields) -> dict:
    """Stamp dispatch/completion facts onto an item. Unknown keys are ignored."""
    sets = {k: v for k, v in fields.items() if k in _RUN_FIELDS and v is not None}
    if not sets:
        return get(root, item_id)
    assignments = ", ".join(f"{k} = ?" for k in sets)
    with db.tx(root) as conn:
        conn.execute(f"UPDATE work_item SET {assignments} WHERE id = ?",
                     [*sets.values(), item_id])
    return get(root, item_id)


def paid_call_budget(root: str | os.PathLike[str], item_id: int) -> tuple[int, int]:
    """(paid calls made so far, the budget that applies) for one item.

    The budget is the item's own ``max_paid_calls`` when set, else the
    project setting ``dispatch.default_max_paid_calls`` (30). Read-only; use
    :func:`spend_paid_call` at the actual spend seam, which checks and
    increments atomically.
    """
    from ..store import settings as _settings
    row = db.connect(root).execute(
        "SELECT paid_calls, max_paid_calls FROM work_item WHERE id = ?",
        (item_id,)).fetchone()
    if row is None:
        return 0, int(_settings.get(root, "dispatch.default_max_paid_calls") or 30)
    used = int(row["paid_calls"] or 0)
    budget = row["max_paid_calls"]
    if budget is None:
        budget = int(_settings.get(root, "dispatch.default_max_paid_calls") or 30)
    return used, int(budget)


def spend_paid_call(root: str | os.PathLike[str], item_id: int) -> dict:
    """THE ONE SEAM: check the paid-call ceiling and count this call against it.

    MEASURED: EXIT 67 death frames were re-rolled at $0.05-0.10 each with no
    stop; two items reached $7.67 and $10.10 across attempts before a human
    killed the agent by hand. Checked and incremented inside one transaction
    so two paid calls racing on the same item cannot both read "room left".

    ``item_id`` of ``None`` (no work item on this session) is not budget-
    checked at all — there is nothing to charge it to, and the human's own
    session must never be rate-limited by a mechanism built for dispatched
    agents. Returns ``{"ok": True, "used", "budget"}`` when the call may
    proceed, or a refusal carrying ``code: "budget_exceeded_item"``.
    """
    if item_id is None:
        return {"ok": True, "note": "no work item on this call; not budget-checked"}
    from ..store import settings as _settings
    with db.tx(root) as conn:
        row = conn.execute(
            "SELECT paid_calls, max_paid_calls FROM work_item WHERE id = ?",
            (item_id,)).fetchone()
        if row is None:
            return {"ok": True, "note": f"work item #{item_id} not found; "
                     "not budget-checked"}
        used = int(row["paid_calls"] or 0)
        budget = row["max_paid_calls"]
        if budget is None:
            budget = int(_settings.get(root, "dispatch.default_max_paid_calls") or 30)
        budget = int(budget)
        if used >= budget:
            return {
                "ok": False, "code": "budget_exceeded_item",
                "used": used, "budget": budget, "work_item_id": item_id,
                "error": (
                    f"work item #{item_id} has made {used} paid calls against "
                    f"a budget of {budget}. Nothing was generated and nothing "
                    "was spent by THIS call. This is a STOP, not a smaller "
                    "retry: change the approach, escalate to a human, or "
                    "queue_update the item's max_paid_calls if the budget "
                    "itself was wrong - do not keep re-rolling the same ask."),
            }
        conn.execute(
            "UPDATE work_item SET paid_calls = paid_calls + 1 WHERE id = ?",
            (item_id,))
        return {"ok": True, "used": used + 1, "budget": budget}


def next_for(root: str | os.PathLike[str], seat: str) -> Optional[dict]:
    """The highest-priority READY item for a seat — what an agent works next.

    DELEGATES TO ``ready()``, WHICH IS WHAT ITS DOCSTRING ALREADY CLAIMED TO BE.
    This function kept its own SQL, and the two copies had drifted exactly the
    way ``ready``'s own comment warns about: this one did not filter
    HELD_SOURCES, did not filter placeholder briefs, and did not apply the
    production-stage seat holds. So ``queue_next('director')`` reported a
    qa-gate escalation — a row NO auto-dispatcher will ever take, filed
    precisely because a human has to decide — as the next thing to work on.
    Observed on a board where the only way to tell "waiting for a director"
    from "ready to run" was to read the retry counters by hand.

    Ready excludes a link whose predecessor has not landed. Handing an agent
    blocked work is worse than handing it nothing: it cannot tell the difference,
    so it starts, finds the file it was promised missing, and either stalls or
    invents one.
    """
    found = ready(root, seat=seat, limit=20)
    return dict(found[0]) if found else None


def reserve(root: str | os.PathLike[str], item_id: int) -> bool:
    """Atomically take a queued item for dispatch: queued -> dispatched.

    There are two dispatchers now — the dashboard (autodeploy, buttons) and a
    worker's claim_next — in different processes. Both used to be able to read
    'queued' and proceed, which is two agents spawned against one item with
    nothing to say so. The WHERE clause is the whole point: exactly one caller
    wins the row, and the loser finds out here rather than two items later.

    Deliberately touches ONLY status and updated_at. set_status also rewrites
    the result column, and a reservation that wiped a reopened item's
    "reopened: ..." note would destroy the one line explaining the round.
    """
    get(root, item_id)                       # LookupError if the item is fiction
    with db.tx(root) as conn:
        cur = conn.execute(
            "UPDATE work_item SET status = 'dispatched', "
            "updated_at = datetime('now') WHERE id = ? AND status = 'queued'",
            (item_id,))
        taken = cur.rowcount == 1
    if taken:
        item = get(root, item_id)
        activity.log(root, "queue",
                     f"item {item_id} -> dispatched: {item['title'][:60]}",
                     seat=item["seat"], ref=str(item_id))
        _notify(root, item)
    return taken


def release(root: str | os.PathLike[str], item_id: int) -> bool:
    """Undo reserve(): dispatched -> queued, touching nothing else.

    For a dispatch refused AFTER the reservation (dirty tree, missing runner,
    failed worktree) — the item was never run, so it goes back exactly as it
    was rather than through set_status, which would blank its result note.
    """
    with db.tx(root) as conn:
        cur = conn.execute(
            "UPDATE work_item SET status = 'queued', "
            "updated_at = datetime('now') WHERE id = ? AND status = 'dispatched'",
            (item_id,))
        undone = cur.rowcount == 1
    if undone:
        activity.log(root, "queue",
                     f"item {item_id} -> queued (dispatch refused after reserve)",
                     ref=str(item_id))
    return undone


def ready(root: str | os.PathLike[str], seat: str = "",
          limit: int = 120) -> list[dict]:
    """Queued items an auto-dispatcher may start, most deserving first.

    THE ONE COPY OF THE READINESS RULE. Both dispatchers - the dashboard's
    autodeploy loop and a worker's claim_next - used to carry their own SQL
    for "queued, not held, brief real, parents landed", and the two copies
    had already drifted once (autodeploy joined the single-column parent,
    claim_next re-derived it) before this function existed. A candidate that
    one dispatcher considers ready and the other does not is a race with a
    personality; readiness is now a fact about the ROW, answered here, and
    the dispatchers differ only in what they do with the list.

    Multi-parent deps (work_item_dep) are checked via blocker() in Python -
    the SQL join sees only the depends_on column - which is also why the
    LIMIT matters: it bounds the per-call blocker() sweep. Items filtered
    out here produce NO refusal by design; a blocked successor is the board
    working as intended, and the row's own `waiting_on` (queue_list) is
    where the reason surfaces.

    THE PRODUCTION STAGE IS APPLIED HERE, and here is the only place it could
    have been. greenlight holds whole SEATS - only director, narrative and qa
    dispatch until a mechanical thesis is settled - and the advisory
    version of that rule (a line in the director's brief) lost every time it
    competed with a queue full of dispatchable work. A seat held by the stage
    is filtered out exactly like a blocked successor, for the same reason: this
    is the one function both dispatchers ask.
    """
    from ..design import greenlight as _greenlight

    marks = ", ".join("?" * len(HELD_SOURCES))
    seat_clause = "AND i.seat = ? " if seat else ""
    params = (*( (seat,) if seat else () ), *HELD_SOURCES, PLACEHOLDER_BRIEF)
    candidates = rows(db.connect(root).execute(
        f"SELECT i.* FROM work_item i "
        f"LEFT JOIN work_item d ON d.id = i.depends_on "
        f"WHERE i.status = 'queued' {seat_clause}"
        f"AND i.source NOT IN ({marks}) AND i.brief NOT LIKE ? "
        "AND (i.depends_on IS NULL OR d.id IS NULL OR d.status = 'done') "
        f"ORDER BY i.priority DESC, i.id LIMIT {max(1, int(limit))}",
        params))
    try:
        held = set(_greenlight.held_seats(root))
    except Exception:
        # A greenlight doc that will not read must not stop the board. The
        # failure it guards against is expensive; a deadlocked queue is worse,
        # and state() surfaces the unreadable doc to anyone looking.
        held = set()
    # THE SLICE STAGE admits only the vertical slice: items building a slice
    # row, repairs, and process work. Everything else waits for production -
    # content for a game whose one sequence does not yet play at ship quality
    # is the phase contamination the stage exists to stop.
    try:
        in_slice = _greenlight.stage(root) == _greenlight.SLICE
    except Exception:
        in_slice = False
    slice_items = _slice_item_ids(root) if in_slice else set()
    try:
        content_locked = bool(_greenlight.locks(root).get("content"))
    except Exception:
        content_locked = False
    # PLAN FIRST. Once a project writes any domain plan, a seat whose own
    # discipline has none is held - except for the planning item itself,
    # which is how the hold ends. The planning item also passes the STAGE
    # hold: planning art before the thesis settles is exactly when it should
    # happen.
    try:
        from ..design import domainplan as _domainplan
        unplanned = _domainplan.planning_held(root)
        planning = _domainplan.PLANNING_SOURCE
    except Exception:
        unplanned, planning = set(), ""
    # EXHAUSTED WORK IS NOT CLAIMABLE WORK. An item the harness has stopped
    # retrying (see mark_exhausted) is waiting on a decision, not on a slot,
    # and offering it to a dispatcher is how it gets re-run for free while a
    # director item about it sits unread. Cleared by reopen(), which is the
    # explicit action.
    # FUN BEFORE FINISH. While a feel check is failing, polish and content
    # wait: dressing a scene whose decisions do not matter is the work that
    # made HARDCOVER look finished and play flat (bgate_core.qa.feel).
    feel_failing = _feel_failing(root)
    out = [c for c in candidates
           if (c["source"] == planning
               or (c["seat"] not in held and c["seat"] not in unplanned))
           and (not in_slice or _admitted_in_slice(c, slice_items, root))
           and not (feel_failing and _feel_holds(c, root))
           and not c.get("exhausted_at")
           and not over_attempt_cap(root, c)
           and blocker(root, int(c["id"])) is None]
    # MERGE ORDER. Among ready work, priority first (a human's explicit
    # preference), then the work with the longest chain of open work behind it,
    # then the work that unblocks the most - the same order the board shows
    # and every brief carries, so what dispatches is what should land first.
    try:
        from . import mergeorder as _mergeorder
        wt = _mergeorder.weights(root)
        out.sort(key=lambda c: (-int(c.get("priority") or 0),
                                -wt.get(int(c["id"]), (0, 0))[0],
                                -wt.get(int(c["id"]), (0, 0))[1], int(c["id"])))
    except Exception:
        pass
    if content_locked:
        # After content lock the board is a bug list: fixes first, then
        # polish, then anything else. Stable, so priority still orders
        # within each band.
        rank = {"fix": 0, "polish": 1}
        out.sort(key=lambda c: rank.get(c.get("kind") or "", 2))
    return out


def _slice_item_ids(root: str | os.PathLike[str]) -> set[int]:
    try:
        return {int(r[0]) for r in db.connect(root).execute(
            "SELECT work_item_id FROM plan_row WHERE slice = 1 "
            "AND work_item_id IS NOT NULL")}
    except Exception:                                             # noqa: BLE001
        return set()


def _admitted_on_its_own(item: dict, slice_items: set[int]) -> bool:
    return (int(item["id"]) in slice_items
            or (item.get("kind") or "") == "fix"
            or item.get("source") in PROCESS_SOURCES
            or item.get("source") in FIX_SOURCES
            or item.get("source") == "domain-plan")


def _lineage_ids(item: dict) -> list[int]:
    """The rows this item descends from: what it depends on, what it was filed
    from (source_ref), what it was split from, and the item a split chain
    ("split-N") belongs to."""
    out: list[int] = []
    ref = str(item.get("source_ref") or "")
    if ref.isdigit():
        out.append(int(ref))
    if item.get("depends_on"):
        out.append(int(item["depends_on"]))
    if item.get("split_of"):
        out.append(int(item["split_of"]))
    chain = str(item.get("chain_id") or "")
    if chain.startswith("split-") and chain[6:].isdigit():
        out.append(int(chain[6:]))
    return out


def _admitted_in_slice(item: dict, slice_items: set[int],
                       root: str | os.PathLike[str] | None = None,
                       _seen: Optional[set[int]] = None) -> bool:
    # A slice item's OWN follow-up is slice work. Measured (vibe-coder): the
    # wallpaper and the UI sounds were delivered by slice rows, the art and
    # audio seats filed "wire it in" items as they should, and the stage held
    # both - the slice could not finish because its integration was not on a
    # plan row.
    #
    # And the follow-up's follow-up is too: with `root` the lineage is walked
    # (source_ref, depends_on, split_of, a "split-N" chain) up to an admitted
    # ancestor. Measured (LAST CALL, ONLY YOU, GNOMEFALL): every FEEL FAIL
    # child, every split link and every "wire it in" row filed two steps from
    # a slice item sat as "held: slice stage" until a director retagged it
    # kind=fix by hand, and each board starved three or four times a day on it.
    if _admitted_on_its_own(item, slice_items):
        return True
    parents = _lineage_ids(item)
    if any(pid in slice_items for pid in parents):
        return True
    if root is None or not parents:
        return False
    seen = _seen if _seen is not None else {int(item["id"])}
    for pid in parents:
        if pid in seen:
            continue
        seen.add(pid)
        try:
            parent = get(root, pid)
        except Exception:                                         # noqa: BLE001
            continue
        if parent and _admitted_in_slice(parent, slice_items, root, seen):
            return True
    return False


def _feel_failing(root: str | os.PathLike[str]) -> list[str]:
    try:
        from ..qa import feel as _feel
        # A human waiver in the verdict file (feel.waive) lifts the hold the
        # same way it lifts the stage gate; the numbers stay on record.
        return [str(r.get("scene")) for r in _feel.results(root)
                if r.get("verdict") != "PASS" and not r.get("waived")]
    except Exception:                                             # noqa: BLE001
        return []


#: Seats a failing feel check stops whatever the item's kind. MEASURED
#: (cat-cafe, 2026-10-25): the hold read kind alone, the art, level and
#: gameplay items were filed kind '' or fix, and the board built two days of
#: content on top of a FEEL FAIL. qa and director still run.
FEEL_HELD_SEATS = frozenset({"art", "level", "gameplay"})


def _feel_holds(item: dict, root: str | os.PathLike[str] | None = None) -> bool:
    if item.get("source") in FIX_SOURCES or item.get("source") in PROCESS_SOURCES:
        return False
    if str(item.get("seat") or "") in FEEL_HELD_SEATS:
        # The work a person filed FROM the feel item is how the fail ends.
        return not (root is not None and _from_feel_item(root, item))
    return str(item.get("kind") or "") in ("polish", "content")


def _from_feel_item(root: str | os.PathLike[str], item: dict,
                    _seen: Optional[set[int]] = None) -> bool:
    seen = _seen if _seen is not None else {int(item["id"])}
    for pid in _lineage_ids(item):
        if pid in seen:
            continue
        seen.add(pid)
        try:
            parent = get(root, pid)
        except Exception:                                         # noqa: BLE001
            continue
        if parent.get("source") == FEEL_SOURCE_NAME or _from_feel_item(
                root, parent, seen):
            return True
    return False


def feel_hold_reason(root: str | os.PathLike[str], item: dict) -> str:
    """Why a failing feel check is holding this item, or ''."""
    if not _feel_holds(item, root):
        return ""
    failing = _feel_failing(root)
    if not failing:
        return ""
    return ("held: the feel check is failing on " + ", ".join(failing[:3])
            + " - art, level and gameplay wait until it passes or a person "
            "clears it (POST /api/feel/clear); the FEEL FAIL item says what "
            "to change")


def slice_hold_reason(root: str | os.PathLike[str], item: dict) -> str:
    """Why the slice stage (or a failing feel check) is holding this item, or ''."""
    why = feel_hold_reason(root, item)
    if why:
        return why
    from ..design import greenlight as _greenlight
    try:
        if _greenlight.stage(root) != _greenlight.SLICE:
            return ""
    except Exception:
        return ""
    if _admitted_in_slice(item, _slice_item_ids(root), root):
        return ""
    return ("held: the project is at the 'slice' stage - only work on a "
            "vertical-slice plan row, fixes and gates dispatch until the "
            "slice check passes and greenlight_advance('production'). Link it "
            "to a slice row (queue_add plan_row=...) if it belongs to the slice.")


def claim_next(root: str | os.PathLike[str], seat: str,
               actor: str) -> Optional[dict]:
    """Atomically claim the next READY item for a seat — the worker pickup loop.

    A finished worker used to have exactly one move: exit, and let autodeploy
    pay a fresh agent's whole briefing to start the next item. This is the
    other move: the same session claims the next item and keeps going, with
    its context already paid for.

    Readiness is ``ready()`` — sources a human must touch, placeholder briefs,
    stage-held seats, spent retry budgets and unlanded parents, all of it. A
    pickup loop that could grab an escalation would be an agent dispatching the
    item that exists because agents disagreed. ``next_for`` used to keep a
    SECOND copy of that rule and had already drifted from this one; it
    delegates now, so the read an agent does and the claim it then makes cannot
    disagree about what is available.

    The claim itself is reserve(), so racing the dashboard is safe: whoever
    loses the UPDATE simply tries the next candidate.

    ``actor`` is the claiming EXECUTION (agent:item-<original id>). It is
    stamped on the claimed row, which is what lets the dashboard keep the
    session alive past its original item and requeue claims if the run dies.
    """
    if seat not in _seats.DEFAULT_SEATS:
        raise ValueError(f"unknown seat {seat!r}; seats are {tuple(_seats.DEFAULT_SEATS)}")
    if not str(actor or "").strip():
        raise ValueError("claim_next needs the claiming execution's identity")
    for row in ready(root, seat=seat, limit=10):
        if not reserve(root, int(row["id"])):
            continue                      # lost the race — next candidate
        item = set_run_fields(root, int(row["id"]), actor=str(actor).strip())
        activity.log(root, "queue",
                     f"item {item['id']} claimed by {actor}",
                     seat=seat, ref=str(item["id"]))
        return item
    return None


def claimed_by(root: str | os.PathLike[str], actor: str) -> list[dict]:
    """Every item this execution ever claimed via queue_claim_next, in ANY
    status — unlike claimed_open, which only sees the still-open ones.

    ITEM 32 (EXIT 67): the harness's auto-commit wrote "item #N" for whichever
    item the run was DISPATCHED on, even when that run went on to claim and
    complete several more (#13, #44, ...) whose files landed in the same
    commit under the wrong number. This is how a caller finds every id that
    commit should have named.
    """
    return rows(db.connect(root).execute(
        "SELECT * FROM work_item WHERE actor = ? ORDER BY id", (str(actor or ""),)))


def claimed_open(root: str | os.PathLike[str], actor: str) -> list[dict]:
    """Dispatched items owned by this execution — the claims a run still holds.

    The dashboard's watchdog asks this before closing a finished worker's
    stdin, and _reap asks it to requeue whatever a dead run claimed and never
    settled. Matches on the actor stamp claim_next wrote; an item dispatched
    the ordinary way carries the dispatcher's actor, not the run's, so it
    never appears here.
    """
    return rows(db.connect(root).execute(
        "SELECT * FROM work_item WHERE status = 'dispatched' AND actor = ? "
        "ORDER BY id", (str(actor or ""),)))


def import_orbit(root: str | os.PathLike[str], api_url: str = "http://127.0.0.1:8077",
                 tag: str = "bgate") -> dict:
    """Optional: pull Orbit tickets tagged for this game into the queue.

    Best-effort by design — Orbit may not be running; a queue import must never
    take the dashboard down with it.
    """
    import json
    import urllib.request

    try:
        with urllib.request.urlopen(f"{api_url}/tickets?tag={tag}", timeout=5) as resp:
            tickets = json.loads(resp.read().decode())
    except Exception as exc:
        return {"created": 0, "error": f"orbit unreachable: {type(exc).__name__}: {exc}"}

    created = []
    existing = {r["source_ref"] for r in list_items(root) if r["source"] == "orbit"}
    for ticket in tickets if isinstance(tickets, list) else tickets.get("tickets", []):
        key = str(ticket.get("key") or ticket.get("id"))
        if key in existing:
            continue
        created.append(add(root, "gameplay",
                           title=f"[orbit {key}] {ticket.get('title', '')[:70]}",
                           brief=ticket.get("description", "") or "",
                           source="orbit", source_ref=key))
    return {"created": len(created)}
