"""Every switch in one table — described, not moved.

Four features each added a switch in a different mechanism: a column on
``run_limits``, a workspace doc, an env var read inline where it was needed,
and a module constant. Nothing listed them, nothing said which one the
environment was overriding, and adding the fifth meant editing a route, a
payload shape and a template. That pile is what this module deletes.

WHAT THIS IS NOT: a new store. Every :class:`Setting` carries a ``store``
locator pointing at where its value ALREADY lives, so upgrading changes no data
and no other module's reads. ``gate.mode`` is still the ``director/gate``
workspace doc; ``dispatch.max_concurrent`` is still the ``run_limits`` row.
Move the storage and every existing reader silently starts reading a stale
value — the one failure mode a settings refactor cannot recover from.

The three stores, and why there are three rather than one:

    workspace   an existing per-seat JSON doc with its own established shape
                (``director/gate``, ``director/autopilot``). Versioned writes,
                so two tabs cannot erase each other.
    limits      a column on the single ``run_limits`` row, because the
                dispatcher reads it on every spawn and must keep reading
                exactly that.
    registry    the shared ``director/settings`` doc, for switches whose only
                previous home was a module constant. The registry default IS
                that constant's old value, so a project with no doc behaves
                identically to one that never upgraded.

PRECEDENCE IS env > stored > default, and :func:`describe` always reports which
one won. A panel that shows "agent" while ``BGATE_QA_GATE=0`` forces "none" is
the most expensive lie a settings surface can tell — somebody debugs the gate
for an hour before finding the shell profile.

TWO KINDS OF ENV OVERRIDE, because the vars that already exist are not one kind:

    env=NAME              the var SUPPLIES the value (BGATE_GIT_ISOLATION=1).
    env_coerce=(NAME, f)  the var FORCES a value (BGATE_QA_GATE=0 forces
                          gate.mode to "none").

Modelling the second as the first is a type mismatch: ``BGATE_QA_GATE`` is a
boolean kill switch and ``gate.mode`` is one of three strings, so a boolean
cannot be *read as* the value. Coercion wins over supply when both are set,
because a kill switch that loses to a preference is not a kill switch.

VALIDATION LIVES IN ONE PLACE (:func:`coerce`). Every writer — the settings
endpoint, the limits alias, the console's inline controls — goes through it, so
a range only has to be right once.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Optional

from . import db, workspace as _ws

# ---------------------------------------------------------------------------
# Vocabulary
# ---------------------------------------------------------------------------
BOOL, ENUM, INT, FLOAT, STRING, LIST, MAP = ("bool", "enum", "int", "float",
                                             "string", "list", "map")
KINDS = (BOOL, ENUM, INT, FLOAT, STRING, LIST, MAP)

# Where a value came from. The UI greys out a field whose source is "env".
SOURCE_DEFAULT, SOURCE_STORED, SOURCE_ENV = "default", "stored", "env"

# Scope, for the sentence a row prints next to itself. "machine" means the
# switch describes this checkout/host rather than the game, so copying the
# project elsewhere must not be expected to carry it.
PROJECT, MACHINE = "project", "machine"

# The doc that holds switches whose previous home was a module constant. One
# doc, not one per key: workspace docs are whole-document read-modify-writes,
# so twelve docs would mean twelve version preconditions for one Settings save.
REGISTRY_SEAT = "director"
REGISTRY_KEY = "settings"

# Group order is the display order, in both the panel and `bgate doctor`.
# "Community" arrived with the streamer chat settings and was never added here,
# so every one of those entries declared a group the registry did not admit.
GROUPS = ("Dispatch", "Gates", "Art", "Generators", "Modules", "Follow-up",
          "Notifications", "Limits", "Console", "Privacy", "Community")

# The event vocabulary a notification can be asked for. Kept here rather than
# imported from events.py so that a settings panel still renders when the event
# table is mid-migration — a settings surface that needs the rest of the system
# healthy is useless exactly when it is needed.
# It must stay in step with events.KINDS: a kind that is emitted but absent here
# has no checkbox, so it can never be added to notify.kinds and the coerce()
# below REFUSES it — which is how chain.filed was emitted by queue.add_chain and
# unselectable in the panel at the same time.
EVENT_KINDS = ("item.done", "item.review", "item.failed", "item.stopped",
               "item.approved", "item.rejected", "item.aging",
               "artifact.candidate", "artifact.reviewed",
               "chain.filed", "chain.advanced",
               "chain.stalled", "gate.mode", "settings.guard", "style.trained",
               "dispatch.blocked",
               "director.question", "agent.spawned", "agent.exited",
               # A mid-run correction, and a brief whose measured premise an
               # agent DISPROVED. Both are notifiable: the first is the most
               # influential input a run gets and used to leave no trace on the
               # item, and the second is the signal that stopped several wrong
               # fixes shipping. See events.KINDS, which this must mirror —
               # test_settings asserts the two sets are equal, because a kind
               # the bus can emit and the panel cannot offer is a notification
               # nobody can switch on.
               "item.steered", "item.premise_refuted",
               "file.edited")


# ── how a human reads this panel ────────────────────────────────────────────
# A settings key is an IDENTIFIER — dispatch.allow_dirty, notify.question_stale_h
# — and identifiers are for the code that reads them. The panel was rendering
# them as the heading of every row, so the Settings screen read as a config file
# with checkboxes: a person who had not written this app could not tell what
# `follow_up.max_age_min` governed without reading three lines of help text.
#
# The key still shows, small and mono, underneath — it is what you search for,
# what an env override is named after, and what a bug report should quote. It is
# simply no longer the title.
#
# EVERY SETTING MUST APPEAR HERE. tests/store/test_settings_labels.py fails on a key
# with no label, because the failure mode otherwise is a new switch silently
# reverting to showing its identifier and nobody noticing for a release.
LABELS: dict[str, str] = {
    # Dispatch
    "autopilot.on": "Start queued work automatically",
    "autopilot.scope": "Autopilot scope",
    "autopilot.stage_advance": "Advance the stage on evidence",
    "dispatch.mode": "Director dispatch mode",
    "dispatch.allow_dirty": "Allow dispatch with uncommitted changes",
    "dispatch.auto_commit": "Commit completed agent work",
    "proof.auto_capture": "Screenshot finished on-screen tickets",
    "dispatch.isolation": "Use a separate worktree per agent",
    "dispatch.max_concurrent": "Concurrent agent limit",
    "dispatch.max_per_seat": "Per-seat concurrent agent limit",
    "dispatch.default_max_paid_calls": "Paid-call budget per work item",
    "dispatch.model": "Default worker model",
    "dispatch.model_art": "Art worker model",
    "dispatch.runner": "Default worker CLI",
    "dispatch.codex_model": "Model for Codex-run seats",
    "dispatch.model_narrative": "Narrative worker model",
    "dispatch.model_gameplay": "Gameplay worker model",
    "dispatch.model_level": "Level worker model",
    "dispatch.model_tech": "Tech worker model",
    "dispatch.model_audio": "Audio worker model",
    "dispatch.model_cinematic": "Cinematic worker model",
    "dispatch.model_qa": "QA worker model",
    "dispatch.runner_narrative": "Narrative worker CLI",
    "dispatch.runner_gameplay": "Gameplay worker CLI",
    "dispatch.runner_level": "Level worker CLI",
    "dispatch.runner_tech": "Tech worker CLI",
    "dispatch.runner_audio": "Audio worker CLI",
    "dispatch.runner_cinematic": "Cinematic worker CLI",
    "dispatch.runner_qa": "QA worker CLI",
    "dispatch.max_turns": "Turn limit per agent",
    "dispatch.max_attempts": "Run cap per work item",
    "dispatch.split_after_runs": "Split a ticket after this many runs",
    # Gates
    "enforcement.profile": "Enforcement level",
    "gate.mode": "Completion approval",
    "greenlight.generation_hold": "Hold generation until the thesis is settled",
    "qa.require_evidence": "Require render evidence for scenes",
    "qa.max_rounds": "Automatic QA round limit",
    "qa.gated_seats": "Seats reviewed by QA",
    "qa.gate": "Automatic QA scope",
    "board.brief_chars": "Brief length budget",
    "board.brief_lanes": "Brief lane budget",
    "signoff.hours": "Sign-off reminder duration",
    # Art
    "art.style_source": "Project style input",
    "art.style_dataset": "Style training images",
    "art.lora_strength": "Trained style strength",
    "art.runner": "Art worker CLI",
    "art.image_backend": "Image generation path",
    "art.codex_windows_sandbox": "Codex sandbox on Windows",
    "art.mesh_route": "Mesh creation workflow",
    "art.auto_approve": "Auto-approve generated art",
    # Generators
    "art.provider": "Preferred image provider",
    "art.model": "Preferred image model",
    "cinematic.model": "Preferred video model",
    "music.model": "Preferred music model",
    "voice.model": "Preferred speech voice",
    "text.model": "Model for prompt-writing calls",
    # Modules
    "modules.disabled": "Disabled project features",
    # Follow-up
    "followup.director_debrief": "Create a Director debrief after completion",
    "followup.max_per_hour": "Debrief limit per hour",
    "followup.max_age_min": "Maximum completion age for debriefs",
    "followup.auto_reopen_failures": "Automatically retry failed work",
    "followup.max_auto_retries": "Automatic retry limit",
    "followup.escalate_failures": "Create a Director task for final failures",
    "followup.escalation_to_session": "Send final failures to the Director console",
    # Notifications
    "notify.in_app": "Show notifications in the app",
    "notify.kinds": "Notification events",
    "notify.webhook": "Notification webhook",
    "notify.stall_hours": "Stalled-chain warning delay",
    "notify.question_stale_h": "Unanswered-question reminder delay",
    "notify.quiet_hours": "Notification silence window",
    # Limits
    "limits.max_runtime_s": "Runtime limit per agent",
    # Console
    "console.poll_live_ms": "Active refresh interval",
    "console.poll_idle_ms": "Idle refresh interval",
    "console.runner": "Director console CLI",
    "console.model": "Director console model",
    "dispatch.codex_auto_approve": "Auto-answer the Director's Codex approvals",
    "dispatch.allow_egress": "Let seats install and reach the network",
    "graph.phase_cap": "Visible phases per graph item",
    "brainstorm.runner": "Brainstorm CLI",
    "brainstorm.model": "Brainstorm model",
    # Privacy
    "privacy.streamer": "Privacy mode",
    # Community
    "chat.capture": "What viewer chat to keep during a stream",
    "chat.playtest_notes": "Let viewers leave notes on a playtest",
}

# Short operational copy shown in Settings. Historical rationale stays in the
# registry entries for maintainers; the UI only needs what the control changes.
DESCRIPTIONS: dict[str, str] = {
    "autopilot.on": "Start ready queue items automatically when a slot is available.",
    "autopilot.scope": "Board dispatches anything ready; iteration dispatches only the open iteration's committed work.",
    "autopilot.stage_advance": "When the slice check passes and the feel check has run, file one Director item that retires the risks and advances the stage.",
    "dispatch.mode": "Structured follows dependencies. Chaos isolates every task and lets the Director merge it.",
    "dispatch.allow_dirty": "Allow dispatch while the main worktree has uncommitted changes. Reverts may be less reliable.",
    "dispatch.auto_commit": "Commit only the files changed by each completed agent run.",
    "proof.auto_capture": "When a gameplay, level, UI or art ticket finishes, the dashboard photographs the running game and attaches it to the ticket's evidence.",
    "dispatch.isolation": "Run each agent in a separate git worktree. Chaos mode always does this.",
    "dispatch.max_concurrent": "Maximum number of agent processes that may run at once.",
    "dispatch.max_per_seat": "Per-seat cap, e.g. {\"art\": 2}. Overrides nothing "
        "globally; a seat named here may not exceed its number even when the "
        "global concurrent limit has room.",
    "dispatch.default_max_paid_calls": "Paid generation calls one work item may make before further spend is refused. A per-item override beats this.",
    "dispatch.model": "Model used by worker seats unless a seat-specific model is set.",
    "dispatch.model_art": "Model used by the art seat. Blank uses the default worker model.",
    "dispatch.runner": "CLI every worker seat runs on unless a seat-specific CLI is set.",
    "dispatch.codex_model": "Model handed to Codex runners when the seat's model is a Claude name. Blank uses Codex's own default.",
    "dispatch.model_narrative": "Model for the narrative seat. Blank uses the default worker model.",
    "dispatch.model_gameplay": "Model for the gameplay seat. Blank uses the default worker model.",
    "dispatch.model_level": "Model for the level seat. Blank uses the default worker model.",
    "dispatch.model_tech": "Model for the tech seat. Blank uses the default worker model.",
    "dispatch.model_audio": "Model for the audio seat. Blank uses the default worker model.",
    "dispatch.model_cinematic": "Model for the cinematic seat. Blank uses the default worker model.",
    "dispatch.model_qa": "Model for the qa seat. Blank uses the default worker model.",
    "dispatch.runner_narrative": "CLI for the narrative seat. Blank uses the default worker CLI.",
    "dispatch.runner_gameplay": "CLI for the gameplay seat. Blank uses the default worker CLI.",
    "dispatch.runner_level": "CLI for the level seat. Blank uses the default worker CLI.",
    "dispatch.runner_tech": "CLI for the tech seat. Blank uses the default worker CLI.",
    "dispatch.runner_audio": "CLI for the audio seat. Blank uses the default worker CLI.",
    "dispatch.runner_cinematic": "CLI for the cinematic seat. Blank uses the default worker CLI.",
    "dispatch.runner_qa": "CLI for the qa seat. Blank uses the default worker CLI.",
    "dispatch.max_turns": "Maximum assistant turns in one run. Set to 0 for no limit.",
    "dispatch.max_attempts": "How many runs one work item may have, ever. Past it nothing dispatches or reopens it: split the item instead.",
    "dispatch.split_after_runs": "After this many runs an agent's reopen becomes a director split with the failure history. 0 is off.",
    "enforcement.profile": "Sets the default strictness for lanes, project boundaries, and approvals.",
    "gate.mode": "Choose whether completion needs no review, QA review, or your approval.",
    "greenlight.generation_hold": "No paid art, 3D, music or video until the mechanical thesis is settled and the project leaves the thesis stage. Off when art is the loop.",
    "qa.require_evidence": "Require a screenshot or render before scene changes can finish.",
    "qa.max_rounds": "Maximum automatic review and revision rounds before asking you.",
    "qa.gated_seats": "Worker seats whose completed items are sent to QA.",
    "qa.gate": "Review each finished checkpoint, every completed item, only the last link of each chain, or nothing automatically.",
    "board.brief_chars": "How long a work-item brief may be before it is graded as more than one deliverable.",
    "board.brief_lanes": "How many seats' folders a brief may name before it is graded as more than one deliverable.",
    "signoff.hours": "How long completed items remain highlighted for your sign-off.",
    "art.style_source": "Use pinned references directly or a trained LoRA for project style.",
    "art.style_dataset": "Choose which approved images are used to train project style.",
    "art.lora_strength": "How strongly the trained style affects generated images.",
    "art.runner": "Coding CLI used for art-seat tasks. Other seats are unchanged.",
    "art.image_backend": "Use the Builders Gate image pipeline or the selected CLI's native image tool.",
    "art.codex_windows_sandbox": "Which Windows sandbox Codex workers run under. Change only if the elevated one cannot start.",
    "art.mesh_route": "Choose automatic routing, generation APIs, or Blender for new 3D meshes.",
    "art.auto_approve": "Promote generated art without waiting for human review.",
    "art.provider": "Preferred image provider. Auto selects from configured providers.",
    "art.model": "Default image model. Blank uses the selected provider's default.",
    "cinematic.model": "Default video model. Blank uses the provider default.",
    "music.model": "Default music model. Blank uses the provider default.",
    "voice.model": "Default speech voice or model. Blank uses the provider default.",
    "text.model": "Default model for prompt-writing calls. Blank uses the provider default.",
    "modules.disabled": "Hide unused studio features and remove their tools from new agent sessions.",
    "followup.director_debrief": "Create a Director review task after an item completes.",
    "followup.max_per_hour": "Maximum Director debriefs created in one hour.",
    "followup.max_age_min": "Do not create debriefs for completions older than this.",
    "followup.auto_reopen_failures": "Retry failed items automatically when retries remain.",
    "followup.max_auto_retries": "Maximum automatic retries for one failed item.",
    "followup.escalate_failures": "Create one Director task when automatic retries are exhausted.",
    "followup.escalation_to_session": "Send final failures directly to the Director console for action.",
    "notify.in_app": "Show notifications in the dashboard.",
    "notify.kinds": "Events that create a notification.",
    "notify.webhook": "HTTPS endpoint that receives notifications. Blank disables delivery.",
    "notify.stall_hours": "Delay before a blocked chain is reported as stalled.",
    "notify.question_stale_h": "Delay before reminding you about an unanswered Director question.",
    "notify.quiet_hours": "Daily silence window in 24-hour format, such as 23:00-07:00.",
    "limits.max_runtime_s": "Maximum wall-clock runtime for one agent process.",
    "console.poll_live_ms": "Dashboard refresh interval while an agent is running.",
    "console.poll_idle_ms": "Dashboard refresh interval while no agent is running.",
    "graph.phase_cap": "Maximum phase rows shown for each item in the agent graph.",
    "console.runner": "Coding CLI used by the Director console.",
    "console.model": "Model used by the Director console.",
    "dispatch.codex_auto_approve": "Codex Director console only: accept Builders Gate tool calls and local in-project commands unasked. Workers never get a reviewer.",
    "dispatch.allow_egress": "Off: seats cannot run installers, network clients, git push or other agent CLIs; the hook refuses them by name. On: the sandbox alone applies.",
    "brainstorm.runner": "CLI used by the read-only Brainstorm room.",
    "brainstorm.model": "Model used by the Brainstorm room.",
    "privacy.streamer": "Hide local paths and personal identifiers in visible output.",
    "chat.capture": "Keep all eligible viewer messages or only messages starting with !fb.",
    "chat.playtest_notes": "Allow viewer messages to become reviewable playtest notes.",
}

#: One glyph per group, for the category list. Tabler names — see shell/Ti.tsx.
GROUP_ICONS: dict[str, str] = {
    "Dispatch": "send",
    "Gates": "shield-check",
    "Art": "palette",
    "Follow-up": "rotate-clockwise",
    "Notifications": "bell",
    "Budget": "coin",
    # What survived the spend ledger: concurrency and the wall clock, which
    # are the two limits that were never about money.
    "Limits": "gauge",
    "Console": "terminal-2",
    "Modules": "puzzle",
    "Privacy": "eye-off",
    "Community": "users",
    "Generators": "sparkles",
}


def label_for(key: str) -> str:
    """The human name for a key, falling back to a readable form of the key."""
    hit = LABELS.get(key)
    if hit:
        return hit
    tail = key.split(".")[-1].replace("_", " ")
    return tail[:1].upper() + tail[1:]


_TRUE = ("1", "true", "yes", "on")
_FALSE = ("0", "false", "no", "off")


class SettingError(ValueError):
    """A rejected value or an unknown key.

    Subclasses ValueError so the existing routes, which already translate a
    ValueError into a 400, keep working without knowing this module exists.
    """


def _falsey(raw: str) -> bool:
    return str(raw or "").strip().lower() in _FALSE


@dataclass(frozen=True)
class Setting:
    """One switch: what it is, where it lives, and who may override it.

    Without this record the same switch is described three times — in the
    reader, in the route's validation, and in the template that renders it —
    and the three drift. The UI renders FROM this, so a new toggle is one entry
    here and no UI change.
    """

    key: str
    group: str
    kind: str
    default: Any
    help: str
    # ("workspace", seat, doc_key, field) | ("limits", column) | ("registry", field)
    store: tuple
    choices: tuple = ()
    scope: str = PROJECT
    minimum: Optional[float] = None
    maximum: Optional[float] = None
    # The var SUPPLIES the value.
    env: str = ""
    # (NAME, fn) — the var FORCES a value. fn(raw) returns the forced value, or
    # None for "this var has no opinion here".
    env_coerce: Optional[tuple] = None
    # One line for the row when the env var is doing something non-obvious.
    env_note: str = ""
    # This switch WIDENS a safety guard rather than tuning behaviour, so turning
    # it on costs the studio a protection it had. `dispatch.allow_dirty` is the
    # case that forced the flag: it used to need an env var, and describing it
    # here made it one click in a browser — an agent still cannot flip it (the
    # PATCH demands a human actor), but a human can now do it by accident, and
    # "an agent's edits are indistinguishable from mine in the diff" is not a
    # thing to discover afterwards. The UI confirms these; the audit records
    # them either way.
    guard: bool = False
    # A MACHINE MAY NOT CHANGE THIS ONE AT ALL. Not a widened guard — a
    # constraint the harness advertises as ENFORCED, which is worth nothing if
    # the thing being constrained can switch it off.
    #
    # MEASURED over one overnight run: gate.mode was found reverted from "agent"
    # to "none" on four separate occasions with no human action, and
    # dispatch.max_concurrent went from the 4 a human set to
    # 9 and then 11. Three items reached done with no reviewer ever spawned,
    # including a rigged character whose bind weights nobody checked — the exact
    # failure class the gate exists to catch. `seat_configure` already refuses a
    # machine the write lanes, on the reasoning that "a lane change that comes
    # from a machine is not a lane system, it is a suggestion"; an agent turning
    # off its own reviewer is the same act, and these switches were the half of
    # that policy nobody had written down.
    #
    # DECLARED HERE, not enforced per route, because the hole was precisely that
    # one write path did not know it was a policy boundary.
    human_only: bool = False
    # Secondary tuning that most projects can leave at its default. The UI uses
    # registry metadata instead of maintaining a second list of keys.
    advanced: bool = False

    def env_vars(self) -> list[str]:
        """Every var that can take this setting away from the stored value."""
        names = []
        if self.env_coerce:
            names.append(self.env_coerce[0])
        if self.env:
            names.append(self.env)
        return names


# ---------------------------------------------------------------------------
# The registry. Defaults for anything that used to be a module constant MUST be
# that constant's current value: an upgrade that changes behaviour because a
# setting appeared is worse than the setting not existing.
# ---------------------------------------------------------------------------
SETTINGS: tuple[Setting, ...] = (
    # -- Dispatch -----------------------------------------------------------
    Setting(
        key="autopilot.on", group="Dispatch", kind=BOOL, default=True,
        store=("workspace", "director", "autopilot", "on"),
        env_coerce=("BGATE_AUTODEPLOY", lambda raw: False if _falsey(raw) else None),
        env_note="BGATE_AUTODEPLOY=0 disables automatic dispatch until restart",
        help="Dispatch queued work automatically as slots free up, instead of "
             "waiting for somebody to press deploy on each item. ON by "
             "default since 2026-08-19: shipped off, a filed chain looked "
             "exactly like a running one and sat still until somebody found "
             "the toggle - 'my chains never auto-deploy' was this default. "
             "Turn it off for a board you want to hand-dispatch."),
    Setting(
        key="autopilot.scope", group="Dispatch", kind=ENUM, default="board",
        choices=("board", "iteration"),
        store=("workspace", "director", "autopilot", "scope"),
        help="board: autopilot dispatches anything ready. iteration: only the "
             "work committed to the open iteration (plus fixes and gates); "
             "an iteration closes on a checked build and the next is opened "
             "from what it taught - the studio sprint, without dates."),
    Setting(
        key="autopilot.stage_advance", group="Dispatch", kind=BOOL, default=False,
        store=("workspace", "director", "autopilot", "stage_advance"),
        human_only=True, advanced=True,
        help="Nothing re-entered the director after the slice check: a board "
             "whose slice check passed sat at 'slice' until a human retired "
             "the key risks and advanced it by hand. On, the follow-up router "
             "files ONE director item when a SLICE CHECK lands 'VERDICT: "
             "PASS' and the feel check has run (and again when the "
             "presentation check clears at production): retire each risk on "
             "the board's evidence, greenlight_advance, plan_promote the "
             "rest. OFF by default; `bgate oneshot --auto-advance` turns it "
             "on. Human-only: an agent must not grant itself the stage."),
    Setting(
        key="dispatch.mode", group="Dispatch", kind=ENUM, default="structured",
        choices=("structured", "chaos"), store=("registry", "dispatch.mode"),
        human_only=True,
        help="Structured batches every dependency-ready item and keeps dependent "
             "work chained. Chaos uses the same dependency graph and agent cap, "
             "but forces every run into its own git worktree and hands completed "
             "branches to the Director for review and integration."),
    Setting(
        key="dispatch.allow_dirty", group="Dispatch", kind=BOOL, default=False,
        store=("registry", "dispatch.allow_dirty"), scope=MACHINE,
        env="BGATE_ALLOW_DIRTY", guard=True, human_only=True,
        help="Let an agent be dispatched on top of uncommitted changes. Off, "
             "because the resulting diff cannot tell the agent's edits from "
             "yours — which is what makes a revert safe."),
    Setting(
        key="proof.auto_capture", group="Dispatch", kind=BOOL, default=True,
        store=("registry", "proof.auto_capture"), scope=MACHINE,
        env="BGATE_PROOF_CAPTURE", human_only=True,
        help="Photograph the running game when an on-screen ticket finishes "
             "and file the frame as its evidence: the harness's picture, not "
             "the agent's word."),
    Setting(
        key="dispatch.auto_commit", group="Dispatch", kind=BOOL, default=True,
        store=("registry", "dispatch.auto_commit"), scope=MACHINE,
        env="BGATE_AUTO_COMMIT", human_only=True,
        help="Commit each finished run's OWN files, so the next dispatch is "
             "not refused by the dirty tree the last one made. On, because "
             "with it off nothing ever commits and the board deadlocks after "
             "the first item that writes anything — measured: an overnight "
             "queue of thirty finished three. It commits only the paths that "
             "run touched, so your own uncommitted work is never swept in "
             "(and still, correctly, blocks the next dispatch)."),
    Setting(
        key="dispatch.isolation", group="Dispatch", kind=BOOL, default=False,
        store=("registry", "dispatch.isolation"), scope=MACHINE,
        env="BGATE_GIT_ISOLATION",
        env_note="BGATE_GIT_ISOLATION overrides this setting",
        help="Run each agent in a private git worktree. Off: a worktree moves "
             "the agent's cwd, and base_commit + diff + revert already work "
             "without that surprise."),
    Setting(
        key="dispatch.max_concurrent", group="Dispatch", kind=INT, default=4,
        minimum=1, maximum=32, store=("limits", "max_concurrent"),
        human_only=True,
        help="How many agents may run at once. The dispatcher refuses past "
             "this, which is what stops a fan-out from eating the machine. "
             "Machine-writable would make it self-service: observed going from "
             "the 4 a human set to 9 and then 11 inside one run."),
    Setting(
        key="dispatch.max_per_seat", group="Dispatch", kind=MAP,
        default={"art": 2}, advanced=True,
        store=("registry", "dispatch.max_per_seat"), scope=MACHINE,
        help="Concurrency cap per SEAT, on top of dispatch.max_concurrent. "
             "MEASURED (EXIT 67, item 24): three art agents ran at once and "
             "mixed characters into each other's reference sheets. That was "
             "a shared upload name (fixed, de59d3a) and no frame gate (built "
             "since), so art now defaults to two side by side; one agent at "
             "a time on a ten-rig board was the next complaint. A seat with "
             "no entry here is uncapped except by the global limit."),
    Setting(
        key="dispatch.default_max_paid_calls", group="Dispatch", kind=INT,
        default=30, minimum=1, maximum=500,
        store=("limits", "default_max_paid_calls"), human_only=True,
        help="How many paid generation calls one work item may make before "
             "chroma.generate and the audio generators refuse further spend "
             "with budget_exceeded_item. MEASURED: EXIT 67 death frames were "
             "re-rolled at $0.05-0.10 each with no ceiling; two items reached "
             "$7.67 and $10.10 before a human killed the agent by hand. "
             "queue_add / queue_update can set a per-item override "
             "(max_paid_calls) that beats this default."),
    Setting(
        key="dispatch.model", group="Dispatch", kind=STRING, default="sonnet",
        store=("registry", "dispatch.model"), scope=MACHINE,
        env="BGATE_MODEL", human_only=True,
        help="The model every seat runs on unless overridden below. Nothing "
             "used to pass --model at all, so every agent silently inherited "
             "whatever the CLI defaulted to — a night of 82 runs went out on "
             "opus-5[1m] and moved 1.19 BILLION input-side tokens in eight "
             "hours. A seat that edits GDScript does not need the biggest "
             "model; naming one here is what stops the default deciding."),
    Setting(
        key="dispatch.model_art", group="Dispatch", kind=STRING, default="opus", advanced=True,
        store=("registry", "dispatch.model_art"), scope=MACHINE,
        env="BGATE_MODEL_ART", human_only=True,
        help="The art seat's model, because art is the one seat whose output "
             "is judged on taste rather than on whether it parses. Blank "
             "falls back to dispatch.model."),
    Setting(
        key="dispatch.runner", group="Dispatch", kind=ENUM, default="claude",
        choices=("claude", "codex"),
        store=("registry", "dispatch.runner"), scope=MACHINE,
        env="BGATE_RUNNER", human_only=True,
        help="Which CLI every worker seat runs on unless a seat names its "
             "own below. Routing used to stop at the art seat, on purpose: "
             "codex cannot be steered mid-run and reports tokens rather than "
             "dollars, so its runs show as cost-not-tracked and the per-run "
             "cost ceiling does not apply. That trade is now yours to make "
             "per seat rather than the code's to refuse."),
    Setting(
        key="dispatch.codex_model", group="Dispatch", kind=STRING, default="",
        advanced=True, store=("registry", "dispatch.codex_model"),
        scope=MACHINE, env="BGATE_CODEX_MODEL", human_only=True,
        help="The model a seat gets when it runs on codex and its own model "
             "setting names a Claude alias (sonnet, opus, ...). Blank lets "
             "codex pick its account default; a name codex's catalog does "
             "not list is passed through as typed."),
    Setting(
        key="dispatch.split_after_runs", group="Dispatch", kind=INT, default=2,
        minimum=0, maximum=10, store=("registry", "dispatch.split_after_runs"),
        human_only=True,
        help="After this many runs, an agent's request to run an item AGAIN "
             "parks it and files a director SPLIT item with the failure "
             "history instead - another run of a brief that has failed twice "
             "is the same brief failing a third time. A human reopen still "
             "goes through. 0 turns it off."),
    Setting(
        key="dispatch.max_attempts", group="Dispatch", kind=INT, default=3,
        minimum=1, maximum=20, store=("registry", "dispatch.max_attempts"),
        scope=MACHINE, env="BGATE_MAX_ATTEMPTS", human_only=True,
        help="How many RUNS one work item may have in its life - dispatches, "
             "auto-retries and reopens all count. Past the cap nothing "
             "dispatches it and nothing reopens it, whoever asks; the item is "
             "cancelled and the escalation says to split it. MEASURED: one "
             "item ran nine times (~$33) across auto-retries, a director "
             "reopen and two dashboard send-backs, and no run could land it "
             "because it was five deliverables wide. No agent needs that "
             "many runs on one item; a brief that does is the wrong shape."),
    Setting(
        key="dispatch.max_turns", group="Dispatch", kind=INT, default=800, advanced=True,
        minimum=0, maximum=1000, store=("registry", "dispatch.max_turns"),
        scope=MACHINE, env="BGATE_MAX_TURNS", human_only=True,
        help="Hard ceiling on assistant turns per run; 0 disables it. There "
             "was no ceiling: one item took 395 turns and another 393, and "
             "because every turn re-sends the whole context the last hundred "
             "cost more than the first hundred. The cost ceiling only trips at "
             "a result boundary, which a grinding agent may not reach. "
             "MEASURED (EXIT 67, item 29): a 200-turn default killed chained "
             "queue_claim_next runs mid-work; 800 was raised by hand and held, "
             "and is now the shipped default."),

    # -- Gates --------------------------------------------------------------
    Setting(
        key="enforcement.profile", group="Gates", kind=ENUM, default="standard",
        choices=("relaxed", "standard", "strict"),
        store=("registry", "enforcement.profile"), env="BGATE_ENFORCEMENT",
        human_only=True,
        help="One switch for the four enforcement ladders (director lane, "
             "worker lanes, project boundary, approval gate). relaxed: "
             "off/collide/warn/none. standard: collide/warn/block/agent - "
             "today's defaults. strict: block/block/block/builders. A ladder "
             "set explicitly (BGATE_DIRECTOR_MODE, BGATE_LANES, BGATE_AEGIS, "
             "gate.mode / BGATE_QA_GATE) still wins over the profile."),
    Setting(
        key="greenlight.generation_hold", group="Gates", kind=BOOL, default=True,
        store=("workspace", "director", "greenlight_hold", "on"),
        human_only=True,
        help="On (the default for a new project): while the project is at "
             "the thesis stage, every paid generation - image, 3D, animation, "
             "music, video, speech - refuses for EVERY caller, the director "
             "included, until a mechanical thesis is settled and the project "
             "advances to the slice. Primitives, blockouts and placeholder "
             "sprites stay open. It is one route, not the only one: a game whose art is "
             "the mechanic (a drawing game, a photo game, a look-first jam) "
             "turns this off and keeps the seat holds and waivers as they "
             "were."),
    Setting(
        key="gate.mode", group="Gates", kind=ENUM, default="agent",
        choices=("none", "agent", "builders"),
        store=("workspace", "director", "gate", "mode"),
        # NOT env="BGATE_QA_GATE": that var is a boolean kill switch and cannot
        # supply one of three modes.
        env_coerce=("BGATE_QA_GATE", lambda raw: "none" if _falsey(raw) else None),
        env_note="BGATE_QA_GATE=0 disables completion review",
        human_only=True,
        help="Who signs off before an agent's work counts as done: nobody, the "
             "QA seat, or you. An agent cannot change this: switching off your "
             "own reviewer is the same act as granting yourself the repo."),
    Setting(
        key="qa.require_evidence", group="Gates", kind=BOOL, default=True,
        store=("registry", "qa.require_evidence"),
        help="A run that wrote scenes may not report 'done' without a render "
             "to show for it - a fresh godot_screenshot from the run, or an "
             "evidence path on queue_complete. Exists because agents kept "
             "judging levels by geometry stats over a picture with holes in "
             "it; the numbers were all true and the scene was broken. The "
             "refusal names the screenshot call, so it redirects rather than "
             "blocks; failed reports never need evidence."),
    Setting(
        key="qa.max_rounds", group="Gates", kind=INT, default=3, advanced=True,
        minimum=1, maximum=10, store=("registry", "qa.max_rounds"),
        human_only=True,
        help="Rounds of automatic QA an item may go through before a human is "
             "asked to arbitrate. Past that the disagreement is about taste, "
             "and another agent will not settle it — it is a money pump."),
    Setting(
        key="qa.gated_seats", group="Gates", kind=LIST, advanced=True,
        default=("art", "gameplay", "level", "audio", "narrative", "tech", "cinematic"),
        choices=("art", "gameplay", "level", "audio", "narrative", "tech", "cinematic"),
        store=("registry", "qa.gated_seats"), human_only=True,
        help="Which maker seats get an automatic QA reviewer when their work "
             "is completed. Was a hardcoded tuple in the gate, so a studio that "
             "wanted QA on art alone had to edit harness source — which changed "
             "it for every project on the machine and needed a restart. Every "
             "maker seat is on by default now: the old four left tech and "
             "cinematic completions closing on the agent's word alone, which "
             "made quality structurally uneven by seat. director and qa are "
             "never gated: that is recursion, not review."),
    Setting(
        key="qa.gate", group="Gates", kind=ENUM, default="milestones",
        choices=("milestones", "all", "chains", "none"),
        store=("registry", "qa.gate"), human_only=True,
        help="How many completed items get an automatic QA reviewer. "
             "milestones: one round when a human checkpoint item completes, "
             "covering everything since the previous checkpoint; its verdict "
             "goes to the person signing the checkpoint off. Measured on "
             "cat-cafe: per-item QA was 49% of run spend. all: one "
             "round per completed maker item (the original behaviour). "
             "chains: only the last link of a chain, so a feature filed as a "
             "chain gets one verdict instead of one per step and a single "
             "small item gets none. none: no automatic rounds; the human's "
             "sign-off and the per-frame rule are the only gates. Measured "
             "on a fresh board: 13 of the first 27 agent runs were QA gates, "
             "one of them a Godot boot to verify a 22-word text card."),
    Setting(
        key="board.brief_chars", group="Gates", kind=INT, default=900,
        minimum=300, maximum=6000, store=("registry", "board.brief_chars"),
        advanced=True,
        help="The brief length past which queue_add grades an item as too "
             "broad (one of four breadth signals; two refuse the filing). "
             "Raise it to let one agent own a whole feature with a brief that "
             "says everything it needs; the default is the guideline for a "
             "single deliverable."),
    Setting(
        key="board.brief_lanes", group="Gates", kind=INT, default=2,
        minimum=1, maximum=8, store=("registry", "board.brief_lanes"),
        advanced=True,
        help="How many seats' write lanes a brief may name by path before it "
             "counts as too broad. A feature that genuinely crosses scripts, "
             "scenes and design needs 3."),
    Setting(
        key="signoff.hours", group="Gates", kind=INT, default=8, advanced=True,
        minimum=1, maximum=168, store=("registry", "signoff.hours"),
        help="How long a finished item keeps asking for sign-off in the "
             "console before it stops being surfaced there."),

    # -- Art ----------------------------------------------------------------
    Setting(
        key="art.style_source", group="Art", kind=ENUM, default="refs",
        choices=("refs", "lora"),
        store=("workspace", "art", "styles", "mode"),
        help="Where a generation gets this project's LOOK. `refs` sends the "
             "pinned anchors as style references, which is how it has always "
             "worked. `lora` uses the style trained from those same anchors, "
             "which frees the reference slot to carry IDENTITY instead — the "
             "job it competes with today. Needs a trained style; without one "
             "this falls back to refs rather than generating unanchored."),
    Setting(
        key="art.style_dataset", group="Art", kind=ENUM, default="pins",
        choices=("pins", "assets", "both"),
        store=("workspace", "art", "styles", "source"),
        help="Which shelf a training run draws from. `pins` is the anchors a "
             "human approved through ref_pin — the right default and a small "
             "set. `assets` is the game's own shipped art, which on a project "
             "that has been generating for weeks is hundreds of finished, "
             "in-game pieces nobody re-pinned. Everything still passes the "
             "1024px floor and your confirmation either way."),
    Setting(
        key="art.lora_strength", group="Art", kind=FLOAT, default=0.85, advanced=True,
        minimum=0.0, maximum=1.0, store=("registry", "art.lora_strength"),
        help="How hard the trained style pulls, 0-1. Krea recommends 0.8-0.9; "
             "1.0 is where a style stops being a style and becomes a stamp. A "
             "style's own record can override this per style."),
    Setting(
        key="art.runner", group="Art", kind=ENUM, default="claude",
        choices=("claude", "codex"),
        store=("registry", "art.runner"), scope=MACHINE,
        env="BGATE_ART_RUNNER",
        help="Which CLI the art seat's agents run on. `codex` is here for one "
             "reason: it generates images itself, which is what art.image_"
             "backend switches between. It cannot be steered mid-run and it "
             "reports tokens rather than dollars, so the per-run cost ceiling "
             "does not apply to it — those runs are marked cost-not-tracked "
             "wherever they are shown. Every other seat stays on claude."),
    Setting(
        key="art.image_backend", group="Art", kind=ENUM, default="bgate",
        choices=("bgate", "native"),
        store=("registry", "art.image_backend"),
        env="BGATE_IMAGE_BACKEND",
        help="Who makes the PIXELS, and nothing else. `bgate` is image_generate "
             "and the pipeline behind it: pinned references, the trained style, "
             "consistency_check, the artifact ledger, BGATE_IMAGE_MODEL. "
             "`native` lets a runner that has its own image tool use it — "
             "faster, and outside all of that. Either way the agent still "
             "reads refs, holds locks, checks consistency and registers what it "
             "made; only the generation call changes. On a runner with no image "
             "tool of its own this falls back to `bgate` rather than failing."),
    Setting(
        key="art.codex_windows_sandbox", group="Art", kind=ENUM, default="elevated",
        choices=("elevated", "unelevated"),
        store=("registry", "art.codex_windows_sandbox"), scope=MACHINE,
        env="BGATE_CODEX_WINDOWS_SANDBOX",
        help="Windows only. `elevated` runs a Codex worker as a separate "
             "restricted user (CodexSandboxOffline) and is the default because "
             "it is the stronger box. It also runs Codex's sandbox setup helper "
             "before the first command, and that helper validates read access "
             "over the whole Codex runtime tree. MEASURED (codex-cli 0.155.1): "
             "the helper is not long-path aware, the runtime ships a 283-char "
             "directory, the helper exits 1 and EVERY shell command is refused "
             "with `helper_unknown_error: setup refresh had errors` while MCP "
             "tools keep working. `unelevated` skips that helper and runs under "
             "a restricted token as the same user — a weaker sandbox, so this is "
             "a decision about the machine, not a default. The bgate PreToolUse "
             "hook binds the worker either way."),
    Setting(
        key="art.mesh_route", group="Art", kind=ENUM, default="smart",
        choices=("smart", "api", "blender"),
        store=("registry", "art.mesh_route"), human_only=True,
        env="BGATE_ART_MESH_ROUTE",
        help="Choose how the art seat creates NEW 3D geometry. `smart` uses "
             "Blender authoring for simple low-detail forms and API generators "
             "for complex, detailed, or multipart assets. `api` sends every new mesh "
             "through character_generate or blender_generate, then uses Blender "
             "only to inspect, repair, rig and export it. `blender` hand-authors "
             "every new mesh with blender_run; API image generation can still "
             "make textures and references. The selected rule is written into "
             "every art-agent prompt and seat brief."),
    Setting(
        key="art.auto_approve", group="Art", kind=BOOL, default=False,
        store=("registry", "art.auto_approve"),
        env="BGATE_ART_AUTO_APPROVE",
        help="Let an agent promote its own generated artifact to canon, instead "
             "of every candidate waiting on a human approve/reject. OFF by "
             "default, and the default is the considered position: approval is "
             "the one decision in this pipeline a model may not make, and the "
             "art-QA router exists precisely so the art seat cannot approve its "
             "own drift. Turn it on when the review queue is the bottleneck and "
             "you accept that unreviewed generations reach the build — a "
             "turnaround at four angles per asset registers four candidates, "
             "and that volume is usually the real complaint. Rejection stays "
             "available to agents either way; this only unblocks approval."),

    # -- Generators: the preferred provider and models -----------------------
    # There was NO stored preference anywhere: every choice was key-presence
    # probing plus hardcoded per-tool defaults, so a person with a paid,
    # preferred service watched the harness route work to whichever key
    # happened to probe first. These are the single write point; every picker
    # consults them before probing.
    Setting(
        key="art.provider", group="Generators", kind=ENUM, default="auto",
        choices=("auto", "openai", "krea", "kie", "local"),
        store=("registry", "art.provider"), scope=MACHINE,
        env="BGATE_ART_PROVIDER", human_only=True,
        help="Which image provider generation goes to. `auto` keeps the "
             "routing rules (identity work to the reference-strongest "
             "configured provider, everything else by key-presence order). A "
             "named provider is honoured the way an explicit ask is: even "
             "with its key missing, you get THAT provider's error naming the "
             "key to set — never a silent substitution billed to a service "
             "you did not choose."),
    Setting(
        key="art.model", group="Generators", kind=STRING, default="",
        store=("registry", "art.model"), scope=MACHINE,
        env="BGATE_ART_MODEL", human_only=True,
        help="The image model, when a generation names none itself. Must be a "
             "model of the provider actually in use (gpt-image-1, "
             "krea-2-large, nano-banana-2, …); blank takes that provider's "
             "own default. A stale value after switching providers fails with "
             "the provider's unknown-model error rather than being silently "
             "dropped."),
    Setting(
        key="cinematic.model", group="Generators", kind=STRING, default="", advanced=True,
        store=("registry", "cinematic.model"), scope=MACHINE,
        human_only=True,
        help="The video model a cinematic sequence plans onto when the plan "
             "names none. Blank is the adapter default (seedance-2). "
             "Validated against the registered video models at plan time, "
             "same as an explicit choice."),
    Setting(
        key="music.model", group="Generators", kind=STRING, default="", advanced=True,
        store=("registry", "music.model"), scope=MACHINE, human_only=True,
        help="The music model when a request names none. Blank is the "
             "adapter default (V5)."),
    Setting(
        key="voice.model", group="Generators", kind=STRING, default="", advanced=True,
        store=("registry", "voice.model"), scope=MACHINE, human_only=True,
        help="The speech voice/model when a line names none. Blank is the "
             "adapter default (aura-2-thalia-en)."),
    Setting(
        key="text.model", group="Generators", kind=STRING, default="", advanced=True,
        store=("registry", "text.model"), scope=MACHINE, human_only=True,
        help="The model promptwriter uses for prompt-polish calls. Blank is "
             "the historical default (gpt-4o-mini)."),

    # -- Modules -------------------------------------------------------------
    Setting(
        key="modules.disabled", group="Modules", kind=LIST, default=(),
        choices=("floor", "brainstorm", "music", "cinematic", "voice",
                 "playtest", "three_d"),
        store=("registry", "modules.disabled"), human_only=True,
        help="Optional features this project has switched off — chosen on the "
             "first-run card and changeable here. A disabled module's MCP "
             "tools are not registered (agents stop paying context for tools "
             "they will never call — new sessions only, a running server "
             "keeps its registry), its panes leave the dashboard, and doctor "
             "stops grading its dependencies. The core — board, seats, "
             "canon, image generation, Godot — has no switch: a module "
             "nobody can ship without would be a checkbox that only exists "
             "to be mis-unchecked."),

    # -- Follow-up ----------------------------------------------------------
    Setting(
        key="followup.director_debrief", group="Follow-up", kind=BOOL,
        default=False, store=("registry", "followup.director_debrief"),
        help="On completion, file a debrief item for the director, which may "
             "dispatch the follow-up, ask you one question, or close it out. "
             "Off, and it stays off on upgrade: this spends money on every "
             "completed item."),
    Setting(
        key="followup.max_per_hour", group="Follow-up", kind=INT, default=4, advanced=True,
        minimum=1, maximum=60, store=("registry", "followup.max_per_hour"),
        help="Ceiling on debriefs per hour. A busy board finishing twenty "
             "items must not buy twenty director agents."),
    Setting(
        key="followup.max_age_min", group="Follow-up", kind=INT, default=30, advanced=True,
        minimum=1, maximum=1440, store=("registry", "followup.max_age_min"),
        help="Skip the debrief when the completion is older than this. A "
             "subscriber that was down for eight hours must not wake up and "
             "fire eight hours of debriefs at a board that has moved on."),
    Setting(
        key="followup.auto_reopen_failures", group="Follow-up", kind=BOOL,
        default=True, store=("registry", "followup.auto_reopen_failures"),
        help="Reopen a failed item with the failure text instead of leaving it "
             "for a human, up to followup.max_auto_retries automatic rounds. "
             "ON by default: shipped off, the retry rail existed and never "
             "fired, so ONE failure stopped a whole chain until a human "
             "noticed — the exact dead-end this feature was built to remove. "
             "The runaway-spend risk lives in the CAP, which is 1 with a hard "
             "ceiling of 2 — plus at most ONE further round for a failure whose "
             "agent named a concrete next_approach — not in this switch. "
             "Whether this is on or off, "
             "the failure still reaches the director — see "
             "followup.escalate_failures."),
    Setting(
        key="followup.max_auto_retries", group="Follow-up", kind=INT, default=1, advanced=True,
        minimum=0, maximum=2, store=("registry", "followup.max_auto_retries"),
        help="How many times the harness may re-dispatch ONE failed item on "
             "its own before handing it to the director instead. One, and the "
             "ceiling of two is not a suggestion: an item that fails for a "
             "structural reason — a missing key, a credit block, an asset that "
             "does not exist, a lane the seat cannot write to — fails "
             "identically every round, so every retry past the first is money "
             "spent rediscovering the same blocker. THE ONE EXCEPTION IS "
             "DECLARED BY THE AGENT: a failure closed with a concrete "
             "next_approach is the other kind — iterative work that NARROWED "
             "the problem and ran out of turns — and buys exactly one round "
             "beyond this cap, starting from what it named. 0 disables "
             "automatic retries entirely, escalates on the first failure, and "
             "is an instruction that the exception does not override. "
             "The count "
             "is stored on the item, so a dashboard restart does not hand it a "
             "fresh budget."),
    Setting(
        key="followup.escalate_failures", group="Follow-up", kind=BOOL,
        default=True, store=("registry", "followup.escalate_failures"),
        help="When a failure is not going to be retried automatically, file "
             "ONE item for the director naming the failing item, its seat and "
             "what it said, so a person or the director decides what happens "
             "next. On by default because it costs nothing — the escalation is "
             "queued and never dispatched to an agent — and because the "
             "alternative is what this replaced: a red marker on the board "
             "that nothing acts on until somebody happens to look."),
    Setting(
        key="followup.escalation_to_session", group="Follow-up", kind=BOOL, advanced=True,
        default=True, store=("registry", "followup.escalation_to_session"),
        human_only=True,
        help="Hand a filed failure escalation straight to the console's "
             "director session, which investigates the failure and acts — "
             "reopen with a corrected brief, file the fix as new work, or "
             "explain what needs your decision. This is what makes an "
             "escalation a decision that gets MADE rather than a card that "
             "waits: shipped as held-only, every failure dead-ended until a "
             "human opened the dashboard. Off returns to that — the "
             "escalation is filed and held for you. No worker agent is "
             "bought either way."),

    # -- Notifications ------------------------------------------------------
    Setting(
        key="notify.in_app", group="Notifications", kind=BOOL, default=True,
        store=("registry", "notify.in_app"),
        help="Light the header bell and fill the drawer. On by default because "
             "it costs nothing and leaves nothing — but it only tells you "
             "things while the dashboard is open."),
    Setting(
        key="notify.kinds", group="Notifications", kind=LIST, advanced=True,
        default=("item.done", "item.failed", "item.review", "chain.stalled",
                 "director.question",
                 # A FLOOR refusal stops the whole board. On by default
                 # because a board that stopped looks exactly like a board
                 # with nothing to do, and two seats idled for an hour inside
                 # that ambiguity.
                 "dispatch.blocked"),
        choices=EVENT_KINDS, store=("registry", "notify.kinds"),
        help="Which events are worth telling you about. The rest are still "
             "recorded and still readable in the drawer, they just do not "
             "ring — a bell that rings for everything gets muted."),
    Setting(
        key="notify.webhook", group="Notifications", kind=STRING, default="", advanced=True,
        store=("registry", "notify.webhook"), scope=MACHINE,
        help="POST notifications to this https URL. Empty, and deliberately: "
             "this is the only path that sends anything off the machine, which "
             "breaks the promise the rest of the tool makes. https only, no "
             "private or link-local addresses, one attempt."),
    Setting(
        key="notify.stall_hours", group="Notifications", kind=FLOAT, default=0.5, advanced=True,
        minimum=0.25, maximum=168.0, store=("registry", "notify.stall_hours"),
        help="How long a chain's head may sit in review or blocked before it "
             "is called stalled. The bus is transition-driven, so without this "
             "the quiet failure — nothing happening — emits nothing. Half an "
             "hour by default: at the old two hours, a chain parked behind a "
             "dead predecessor was invisible for a whole working session."),
    Setting(
        key="notify.question_stale_h", group="Notifications", kind=FLOAT, advanced=True,
        default=12.0, minimum=0.25, maximum=168.0,
        store=("registry", "notify.question_stale_h"),
        help="How long an unanswered director question waits before one "
             "reminder. One, not a repeat of the question: a ping that "
             "re-asks is the thing people mute."),
    Setting(
        key="notify.quiet_hours", group="Notifications", kind=STRING, default="", advanced=True,
        store=("registry", "notify.quiet_hours"), scope=MACHINE,
        help="A window like 23:00-07:00 in which nothing is delivered; events "
             "still accumulate and collapse into one notice afterwards. Empty "
             "means always deliver."),

    # -- Limits (the run_limits row; described here, not copied) -----------
    #
    # THERE IS NO BUDGET GROUP ANY MORE, and there is not going to be one. This
    # product used to carry per-item / per-day / per-project dollar ceilings
    # backed by a ledger it kept itself, and every figure in it was a guessed
    # unit price multiplied by a count — a number that matched no statement and
    # refused real work on behalf of imaginary spend. The only budget that
    # exists is the balance on the user's own provider account, which the
    # provider reports (`provider_status`, `kie_status`).
    #
    # What is left is the wall clock, which is not money and stops the failure
    # a dollar cap never did: a run that never ends.
    Setting(
        key="limits.max_runtime_s", group="Limits", kind=INT, default=9800, advanced=True,
        minimum=30, maximum=86400, store=("limits", "max_runtime_s"),
        human_only=True,
        help="Wall clock an agent gets before it is killed. The backstop for a "
             "run that is grinding without progressing. MEASURED (EXIT 67, "
             "item 29): the old 1800s (30 min) default killed chained "
             "queue_claim_next runs mid-work; a human raised it to 9800s by "
             "hand and it held, so that is now the shipped default."),

    # -- Console (client-side; delivered in the page bootstrap) -------------
    Setting(
        key="console.poll_live_ms", group="Console", kind=INT, default=3000, advanced=True,
        minimum=500, maximum=60000, store=("registry", "console.poll_live_ms"),
        help="How often the console refreshes while an agent is running. "
             "Lower feels live and costs the dashboard more requests."),
    Setting(
        key="console.poll_idle_ms", group="Console", kind=INT, default=12000, advanced=True,
        minimum=1000, maximum=300000, store=("registry", "console.poll_idle_ms"),
        help="How often the console refreshes when nothing is running."),
    Setting(
        key="graph.phase_cap", group="Console", kind=INT, default=6, advanced=True,
        minimum=1, maximum=50, store=("registry", "graph.phase_cap"),
        help="How many phase rows the graph draws per item before it stops. A "
             "long-running agent otherwise paints a node taller than the "
             "canvas."),
    Setting(
        key="console.runner", group="Console", kind=STRING, default="claude",
        store=("registry", "console.runner"), scope=MACHINE,
        env="BGATE_CONSOLE_RUNNER", human_only=True,
        help="Which installed coding CLI runs the director console. Switching "
             "keeps each CLI's own native session id so either conversation "
             "can be resumed when selected again."),
    Setting(
        key="console.model", group="Console", kind=STRING, default="opus",
        store=("registry", "console.model"), scope=MACHINE,
        env="BGATE_CONSOLE_MODEL", human_only=True,
        help="The model the director console session runs on. This session is "
             "the human's own counterpart — it investigates, arbitrates and "
             "delegates — so it defaults to a stronger model than the seats it "
             "dispatches. Named rather than inherited, for the same reason "
             "dispatch.model is."),
    Setting(
        key="dispatch.codex_auto_approve", group="Dispatch", kind=BOOL,
        default=False, store=("registry", "dispatch.codex_auto_approve"),
        scope=MACHINE, human_only=True, guard=True,
        help="The Codex DIRECTOR console answers its own approvals for "
             "Builders Gate MCP calls and for commands inside the project "
             "that the hook's egress gate passes. Nothing else is auto-"
             "accepted. Dispatched WORKERS are not affected: they run with "
             "approval_policy=never and never see a reviewer (0.1.47)."),
    Setting(
        key="dispatch.allow_egress", group="Dispatch", kind=BOOL,
        default=False, store=("registry", "dispatch.allow_egress"),
        scope=MACHINE, human_only=True, guard=True, env="BGATE_ALLOW_EGRESS",
        help="Off: the PreToolUse hook refuses a seated agent's installers "
             "(pip, npm install, winget, ...), network clients (curl, wget, "
             "Invoke-WebRequest, ssh), git push/clone/fetch and other agent "
             "CLIs, by program name, with a message the agent can act on. "
             "On: those pass the hook; the runner's sandbox still applies."),
    Setting(
        key="brainstorm.runner", group="Console", kind=STRING, default="claude",
        store=("registry", "brainstorm.runner"), scope=MACHINE,
        env="BGATE_BRAINSTORM_RUNNER", human_only=True,
        # NOT an ENUM. The list of runners that can hold a read-only
        # conversation lives in bgate_ui.agents.runners, which this module may not
        # import, and a choices tuple copied out of it is a second list that
        # goes stale the day somebody adds a local model. An unknown name falls
        # back to the default and the room says which runner it ended up on.
        help="Which CLI the brainstorm room's thinking partner runs on. It is "
             "spawned with the built-in tool set EMPTY and one two-tool MCP "
             "server registered — read and draw on this session's own pads, "
             "nothing else — so it can talk, it can join your diagram, and it "
             "cannot reach the queue, the repo or a generator. A runner that "
             "has not declared that read-only mode is refused rather than "
             "started with the dispatch flags. `claude` is the only one that "
             "has, so far; codex and local models are one table entry each."),
    Setting(
        key="brainstorm.model", group="Console", kind=STRING, default="sonnet",
        store=("registry", "brainstorm.model"), scope=MACHINE,
        env="BGATE_BRAINSTORM_MODEL", human_only=True,
        help="The model a brainstorm turn runs on. Named rather than inherited "
             "for the same reason dispatch.model is: an unset --model means "
             "whatever the CLI defaults to that day, which is how a night of "
             "work went out on the largest model nobody chose. Blank inherits "
             "the CLI default and accepts that."),
    # -- Privacy ------------------------------------------------------------
    # MACHINE scope, not PROJECT. Whose home directory is on screen is a fact
    # about the person streaming, not about the game — and someone who turns
    # this on for one project and then opens another has not changed their mind
    # about being on camera.
    Setting(
        key="privacy.streamer", group="Privacy", kind=BOOL, default=False,
        store=("registry", "privacy.streamer"), scope=MACHINE,
        env="BGATE_STREAMER",
        env_note="BGATE_STREAMER overrides this setting",
        help="Hide absolute paths, your username, hostname, email and any API "
             "key from the dashboard, the logs and the CLI. For streaming, "
             "screen-sharing and screenshots. It is a DISPLAY filter: the .env, "
             "the database and devtools are unchanged, and the dashboard's own "
             "auth token is deliberately left alone because the page needs it."),

    # -- Community ----------------------------------------------------------
    # Live-stream chat. The CREDENTIALS are not here and must not be: a channel
    # name and a token are env-bound, in the project's gitignored .env, because
    # this registry is served verbatim by /api/settings and printed whole by
    # `bgate doctor` (see routes/providers.py for that argument in full). What
    # IS here is behaviour — how much of chat to keep, and whether viewers may
    # write on a recording — which is exactly what a switch should be.
    # `chat.autoconnect` used to live here. It rendered as a toggle and NOTHING
    # read it — chatpump only ever consulted the BGATE_CHAT kill switch — so the
    # switch moved and the behaviour did not. An inert control is worse than a
    # missing one.
    Setting(
        key="chat.capture", group="Community", kind=ENUM, default="all",
        choices=("all", "marked"),
        store=("registry", "chat.capture"),
        help="What counts as feedback during a session. 'all' keeps everything "
             "that survives the filler filter, because the honest reaction is "
             "the unmarked one nobody typed a command for — one person can "
             "still only contribute a capped number of lines. 'marked' keeps "
             "only messages starting !fb, which is the right choice for a big "
             "channel or a raid."),
    Setting(
        key="chat.playtest_notes", group="Community", kind=BOOL, default=True,
        store=("registry", "chat.playtest_notes"),
        help="Let viewers leave notes on a playtest while it records, on the "
             "same clock as your own typed notes and attributed to them. They "
             "land as candidates only — a note from chat is never "
             "auto-promoted, and nothing reaches an agent without you "
             "confirming a plan."),
)


# PER-SEAT RUNNER AND MODEL, one pair per worker seat. Art keeps its older
# pair (art.runner, dispatch.model_art) so nothing already set moves; the
# rest are generated so a seat added to the seat table needs one name here
# and nowhere else. Blank means "inherit dispatch.runner / dispatch.model",
# which is what every seat did before these existed.
ROUTABLE_SEATS: tuple[str, ...] = (
    "narrative", "gameplay", "level", "tech", "audio", "cinematic", "qa")


def _seat_settings() -> tuple:
    out = []
    for seat in ROUTABLE_SEATS:
        out.append(Setting(
            key=f"dispatch.runner_{seat}", group="Dispatch", kind=ENUM,
            default="", choices=("", "claude", "codex"), advanced=True,
            store=("registry", f"dispatch.runner_{seat}"), scope=MACHINE,
            env=f"BGATE_RUNNER_{seat.upper()}", human_only=True,
            help=f"Which CLI the {seat} seat's agents run on. Blank inherits "
                 "dispatch.runner. See dispatch.runner for what moving a "
                 "seat onto codex gives up."))
        out.append(Setting(
            key=f"dispatch.model_{seat}", group="Dispatch", kind=STRING,
            default="", advanced=True,
            store=("registry", f"dispatch.model_{seat}"), scope=MACHINE,
            env=f"BGATE_MODEL_{seat.upper()}", human_only=True,
            help=f"The {seat} seat's model. Blank inherits dispatch.model."))
    return tuple(out)


SETTINGS = SETTINGS + _seat_settings()

BY_KEY: dict[str, Setting] = {s.key: s for s in SETTINGS}

# The subset the browser needs. It rides in the index page's bootstrap next to
# the cache-busting module srcs rather than costing a second fetch on load, and
# every consumer keeps its hardcoded fallback for a bootstrap that is missing.
CLIENT_KEYS = ("modules.disabled",
               "console.poll_live_ms", "console.poll_idle_ms", "graph.phase_cap",
               "notify.in_app")


def keys() -> tuple[str, ...]:
    """Every registered key, in registry order."""
    return tuple(s.key for s in SETTINGS)


def setting(key: str) -> Setting:
    """The record for one key. Raises :class:`SettingError` on an unknown key —
    a typo'd key must fail loudly at the writer rather than silently store a
    value nothing will ever read."""
    try:
        return BY_KEY[key]
    except KeyError:
        raise SettingError(f"unknown setting '{key}'") from None


# ---------------------------------------------------------------------------
# Validation — the one place a value is checked
# ---------------------------------------------------------------------------
def _as_bool(raw: Any, key: str) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)) and raw in (0, 1):
        return bool(raw)
    text = str(raw or "").strip().lower()
    if text in _TRUE:
        return True
    if text in _FALSE:
        return False
    raise SettingError(f"{key} must be a true/false value, got {raw!r}")


def _as_number(raw: Any, s: Setting) -> Any:
    try:
        value = int(raw) if s.kind == INT else float(raw)
    except (TypeError, ValueError):
        raise SettingError(f"{s.key} must be a number, got {raw!r}") from None
    if s.minimum is not None and value < s.minimum:
        raise SettingError(f"{s.key} must be at least {s.minimum}, got {value}")
    if s.maximum is not None and value > s.maximum:
        raise SettingError(f"{s.key} must be at most {s.maximum}, got {value}")
    return value


def _as_list(raw: Any, s: Setting) -> list[str]:
    if isinstance(raw, str):
        # A comma-separated string is what an env var and a text input both
        # produce; accepting only a JSON array here means the env override for
        # a list setting is unusable.
        items = [part.strip() for part in raw.split(",")]
    elif isinstance(raw, (list, tuple)):
        items = [str(part).strip() for part in raw]
    else:
        raise SettingError(f"{s.key} must be a list, got {raw!r}")
    items = [part for part in items if part]
    if s.choices:
        unknown = [part for part in items if part not in s.choices]
        if unknown:
            raise SettingError(
                f"{s.key}: unknown value(s) {', '.join(unknown)} — allowed: "
                f"{', '.join(s.choices)}")
    # Order-preserving dedupe: a list that quietly contains the same kind twice
    # notifies twice. dict.fromkeys rather than a set literal because this
    # module defines its own `set` (below) and shadows the builtin.
    return list(dict.fromkeys(items))


def _as_map(raw: Any, s: Setting) -> dict:
    """A str -> non-negative int map (``dispatch.max_per_seat``'s shape).

    Accepts a dict directly (the Python-side default and the normal write
    path) or a JSON object string (an env var or a raw text field would only
    ever produce a string). 0 or missing means "uncapped" wherever this is
    read, so a value of 0 is legal here — it is the caller's job to treat it
    as no limit, not this function's to reject it.
    """
    import json as _json

    if isinstance(raw, str):
        try:
            raw = _json.loads(raw) if raw.strip() else {}
        except ValueError:
            raise SettingError(f"{s.key} must be a JSON object, got {raw!r}") from None
    if not isinstance(raw, dict):
        raise SettingError(f"{s.key} must be a map of seat -> integer, got {raw!r}")
    out: dict[str, int] = {}
    for k, v in raw.items():
        try:
            n = int(v)
        except (TypeError, ValueError):
            raise SettingError(f"{s.key}[{k!r}] must be an integer, got {v!r}") from None
        if n < 0:
            raise SettingError(f"{s.key}[{k!r}] must not be negative, got {n}")
        out[str(k)] = n
    return out


def _as_string(raw: Any, s: Setting) -> str:
    text = "" if raw is None else str(raw).strip()
    if s.key == "notify.webhook" and text:
        # Checked here as well as at delivery: a settings panel that accepts an
        # http:// or a 127.0.0.1 URL and then silently never posts to it is the
        # kind of "configured but dead" the whole plan is about. The delivery
        # side still re-checks, because a value can arrive by other paths.
        if not text.lower().startswith("https://"):
            raise SettingError(
                "notify.webhook must be an https:// URL — a plaintext webhook "
                "puts what your agents are doing on the wire")
    if s.key == "notify.quiet_hours" and text:
        if not _valid_window(text):
            raise SettingError(
                "notify.quiet_hours must look like 23:00-07:00 (24h, or empty "
                "for no quiet window)")
    return text


def _valid_window(text: str) -> bool:
    parts = text.split("-")
    if len(parts) != 2:
        return False
    for part in parts:
        bits = part.strip().split(":")
        if len(bits) != 2 or not all(bit.isdigit() for bit in bits):
            return False
        hour, minute = int(bits[0]), int(bits[1])
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            return False
    return True


def coerce(key: str, value: Any) -> Any:
    """Validate and normalise one value against its declared kind and range.

    Every writer goes through here — the settings endpoint, the limits alias,
    the console's inline gate control. Without one place, a range is enforced
    by whichever route happened to remember it and a value that is impossible
    through the UI arrives through the API.
    """
    s = setting(key)
    if s.kind == BOOL:
        return _as_bool(value, key)
    if s.kind == ENUM:
        text = str(value or "").strip()
        if text not in s.choices:
            raise SettingError(
                f"{key} must be one of {', '.join(s.choices)}, got {value!r}")
        return text
    if s.kind in (INT, FLOAT):
        return _as_number(value, s)
    if s.kind == LIST:
        return _as_list(value, s)
    if s.kind == MAP:
        return _as_map(value, s)
    return _as_string(value, s)


# ---------------------------------------------------------------------------
# Reading the stores it describes
# ---------------------------------------------------------------------------
def _registry_doc(root) -> dict:
    try:
        return _ws.get(root, REGISTRY_SEAT, REGISTRY_KEY, {})
    except Exception:
        # A store that will not read must not take the panel down: every field
        # then reports its default, which is what the code is using anyway.
        return {}


def _stored(root, s: Setting) -> tuple[bool, Any]:
    """(present, raw) from this setting's declared home. Never raises."""
    kind = s.store[0]
    try:
        if kind == "workspace":
            _, seat, doc_key, field_name = s.store
            doc = _ws.get(root, seat, doc_key, {})
            if field_name not in doc:
                return False, None
            return True, doc[field_name]
        if kind == "registry":
            doc = _registry_doc(root)
            field_name = s.store[1]
            if field_name not in doc:
                return False, None
            return True, doc[field_name]
        if kind == "limits":
            row = db.connect(root).execute(
                "SELECT * FROM run_limits WHERE id = 1").fetchone()
            column = s.store[1]
            if row is None or column not in row.keys():
                return False, None
            return True, row[column]
    except Exception:
        return False, None
    return False, None


def _from_env(s: Setting) -> tuple[bool, Any, str]:
    """(present, value, var). Coercion beats supply — a kill switch that loses
    to a preference is not a kill switch."""
    if s.env_coerce:
        name, forcer = s.env_coerce
        raw = os.environ.get(name)
        if raw is not None:
            try:
                forced = forcer(raw)
            except Exception:
                forced = None
            if forced is not None:
                try:
                    return True, coerce(s.key, forced), name
                except SettingError:
                    pass
    if s.env:
        raw = os.environ.get(s.env)
        if raw is not None and str(raw).strip() != "":
            try:
                return True, coerce(s.key, raw), s.env
            except SettingError:
                # A typo in a shell profile must not brick the board. The stored
                # value is used and the row says the var was ignored.
                return False, None, ""
    return False, None, ""


def _resolve(root, s: Setting) -> tuple[Any, str, str]:
    """(value, source, env_var) for one setting. Never raises."""
    present, value, var = _from_env(s)
    if present:
        return value, SOURCE_ENV, var
    present, raw = _stored(root, s)
    if present:
        try:
            return coerce(s.key, raw), SOURCE_STORED, ""
        except SettingError:
            # A stored value that no longer validates (a range tightened, a
            # choice removed) reads as the default rather than propagating a
            # crash into every caller of get().
            pass
    default = list(s.default) if s.kind == LIST else s.default
    return default, SOURCE_DEFAULT, ""


def get(root: str | os.PathLike[str], key: str) -> Any:
    """The effective value of one setting: env, else stored, else default.

    This is what callers use instead of reading a doc field or a module
    constant directly, so an env override stops being invisible to half the
    code and visible to the other half.
    """
    return _resolve(root, setting(key))[0]


def source(root: str | os.PathLike[str], key: str) -> str:
    """Which layer won: "default" | "stored" | "env"."""
    return _resolve(root, setting(key))[1]


def effective(root: str | os.PathLike[str]) -> dict:
    """``{key: {value, source}}`` for every setting.

    One call, so doctor, the bootstrap and a bug report all quote the same
    numbers. Without it, "what is this board actually configured to do" is
    answered by reading five modules.
    """
    out: dict[str, dict] = {}
    for s in SETTINGS:
        value, src, var = _resolve(root, s)
        row = {"value": value, "source": src}
        if var:
            row["env"] = var
        out[s.key] = row
    return out


def client(root: str | os.PathLike[str]) -> dict:
    """The browser's subset, keyed by the short names the JS uses.

    Rides in the index page bootstrap. Every consumer keeps its hardcoded
    fallback, because a page served by an older build (or by a dashboard whose
    DB is unreadable) must still poll at some rate rather than not at all.
    """
    values = {}
    for key in CLIENT_KEYS:
        try:
            value = get(root, key)
        except Exception:
            continue
        if isinstance(value, (list, tuple)):
            # Structured values keep their FULL key: the short-name scheme
            # exists for the poll-rate numbers the JS has always read, and
            # "disabled" floating free of its module context is a collision
            # waiting for the next list setting.
            values[key] = list(value)
        else:
            values[key.split(".", 1)[1]] = value
    return values


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------
def _doc_for_write(root, seat: str, doc_key: str) -> dict:
    # NOT _registry_doc, and NOT a bare default. These saves are read-modify-
    # REPLACE, so the read must be the real document: _ws.get returns its
    # default both for a doc that does not exist (fine — first write starts
    # empty) and for one whose stored JSON will not parse, and writing the
    # default back in the second case silently resets every other field the doc
    # carries. A store that will not READ (a transient "database is locked")
    # already raises out of _ws.get; this closes the unparseable case the same
    # way. The caller retries or repairs; nothing is lost. A doc that parsed
    # carries _version (workspace.get stamps it), which is how the two defaults
    # are told apart from a real read.
    doc = _ws.get(root, seat, doc_key, {})
    if _ws.VERSION_KEY not in doc and _ws.version(root, seat, doc_key):
        raise SettingError(
            f"the stored {seat}/{doc_key} document exists but cannot be read — "
            "refusing to overwrite it with defaults; repair or remove the "
            "stored document, then save again")
    return doc


def _write(root, s: Setting, value: Any) -> None:
    kind = s.store[0]
    if kind == "workspace":
        _, seat, doc_key, field_name = s.store
        doc = _doc_for_write(root, seat, doc_key)
        doc[field_name] = value
        # since/by are what both existing docs (director/gate, director/autopilot)
        # already carry, and the console renders them. Stamping them here keeps
        # a save through the registry indistinguishable from a save through the
        # specialised setter.
        doc.setdefault("since", "")
        doc["since"] = _now()
        doc["by"] = _actor()
        _ws.set(root, seat, doc_key, doc)
        return
    if kind == "registry":
        # _registry_doc swallows a failed read into {} so a PANEL can render
        # defaults; a save must never take that shortcut — see _doc_for_write.
        doc = _doc_for_write(root, REGISTRY_SEAT, REGISTRY_KEY)
        doc[s.store[1]] = value
        doc["updated_at"] = _now()
        doc["by"] = _actor()
        _ws.set(root, REGISTRY_SEAT, REGISTRY_KEY, doc)
        return
    if kind == "limits":
        column = s.store[1]
        stored = int(value) if s.kind == BOOL else value
        with db.tx(root) as conn:
            # Column names come from this module's own table, never from the
            # caller, so the interpolation is not a user-supplied identifier.
            conn.execute(
                f"UPDATE run_limits SET {column} = ?, "
                "updated_at = datetime('now') WHERE id = 1", (stored,))
        return
    raise SettingError(f"{s.key} has no writable store ({s.store!r})")


def _now() -> str:
    import time
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())


def _actor() -> str:
    try:
        from ..board import activity
        return activity.current_actor()
    except Exception:
        return ""


def set(root: str | os.PathLike[str], key: str, value: Any, *,
        actor: str = "") -> dict:
    """Validate and store one setting, then report what is now effective.

    An env override does NOT refuse the write — the stored value is what takes
    effect the moment the var goes away, and refusing would mean a project's
    real configuration could not be recorded while a shell profile happened to
    disagree. The returned ``source`` and ``env_override`` say plainly that the
    save is not what the board is currently using, which is the honest answer.

    Returns ``{ok, key, stored, value, source, env_override}``.
    """
    s = setting(key)
    if s.human_only:
        # FAIL CLOSED, AND BEFORE VALIDATION. The refusal is about who is
        # asking, not about the value, so a machine must not be able to learn
        # anything from the shape of the error either.
        from ..board import activity as _activity

        who = actor or _activity.current_actor()
        if _activity.is_machine(who):
            raise SettingError(
                f"{key} is HUMAN-ONLY and this call is a machine's "
                f"({who}). " + (s.help.split(".")[0].strip() or key)
                + " is a constraint on agents; an agent that can change it is "
                  "not constrained. Ask the human at the dashboard, or file it "
                  "with ask_human. Every setting carrying human_only in "
                  "bgate_core.store.settings refuses the same way.")
    clean = coerce(key, value)
    was, _src_before, _var_before = _resolve(root, s)
    _write(root, s, list(clean) if isinstance(clean, list) else clean)
    live, src, var = _resolve(root, s)
    note = ""
    if src == SOURCE_ENV:
        note = s.env_note or f"{var} is overriding this"
    if s.guard and live != was:
        _audit_guard(root, s, was, live)
    return {"ok": True, "key": key, "stored": clean, "value": live,
            "source": src, "env_override": note}


def _audit_guard(root, s: Setting, was: Any, now: Any) -> None:
    """Record a change to a switch that WIDENS a safety guard.

    `dispatch.allow_dirty` used to need an environment variable; describing it in
    the registry made it one click, and one click that turns off "an agent may
    not write on top of your uncommitted work" is a click worth being able to
    find afterwards. Recorded whether or not the panel's confirmation was read,
    and on the bus as well as the ledger so it lands in the drawer beside the
    dispatches it changes the meaning of.

    Best-effort in both directions: an audit that fails must not stop the human
    from changing their own setting.
    """
    opened = bool(now) and not bool(was)
    line = (f"{s.key}: {was!r} -> {now!r}"
            + (" — a dispatch guard is now OFF" if opened else ""))
    try:
        from ..board import activity as _activity

        _activity.log(root, "settings", line, seat="director")
    except Exception:
        pass
    try:
        from . import events as _events

        _events.emit(root, "gate.mode" if s.key.startswith("gate.") else "settings.guard",
                     ref=s.key, payload={"key": s.key, "was": was, "now": now,
                                         "opened": opened, "help": s.help})
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Description — the UI renders from this, not from a template per switch
# ---------------------------------------------------------------------------
# Fields whose CHOICES are live facts about this machine, not registry
# constants: which providers hold a key, which model ids their adapters can
# actually route. Served by bgate_core.runtime.modelcatalog, filtered to configured
# providers, so the panel's pickers cannot offer a model that fails on its
# first call with a missing-key error. The static declaration stays as the
# fallback for a catalog that will not import.
_DYNAMIC_CHOICES: dict[str, str] = {
    "art.provider": "image-providers",
    "art.model": "image-models",
    "cinematic.model": "video-models",
    "music.model": "music-models",
    "voice.model": "speech-models",
    "text.model": "text-models",
    "dispatch.model": "agent-models",
    "dispatch.model_art": "agent-models",
    "dispatch.model_narrative": "agent-models",
    "dispatch.model_gameplay": "agent-models",
    "dispatch.model_level": "agent-models",
    "dispatch.model_tech": "agent-models",
    "dispatch.model_audio": "agent-models",
    "dispatch.model_cinematic": "agent-models",
    "dispatch.model_qa": "agent-models",
    "console.model": "agent-models",
    "brainstorm.model": "agent-models",
}


def _choices_for(root, s: Setting, catalog: dict | None = None) -> list:
    want = _DYNAMIC_CHOICES.get(s.key)
    if not want:
        return list(s.choices)
    try:
        from ..runtime import modelcatalog

        live = modelcatalog.options(root, want, catalog)
    except Exception:
        live = []
    if not live:
        live = list(s.choices)
    # The stored value survives in the list even when its provider's key was
    # removed — a picker that hides the current value reads as data loss.
    current = str(_resolve(root, s)[0] or "").strip()
    if current and current not in live:
        live = [current] + live
    if not live:
        return list(s.choices)
    # An ENUM must keep every legal value reachable; the catalog only orders
    # and augments it. A blank entry on the STRING pickers is "provider
    # default", which set() accepts because "" is these settings' default.
    if s.kind == ENUM:
        live += [c for c in s.choices if c not in live]
    return live


def _field(root, s: Setting, catalog: dict | None = None) -> dict:
    value, src, var = _resolve(root, s)
    stored_present, stored_raw = _stored(root, s)
    return {
        "key": s.key,
        "group": s.group,
        "kind": s.kind,
        "choices": _choices_for(root, s, catalog),
        "value": value,
        "human_only": s.human_only,
        "advanced": s.advanced,
        "default": list(s.default) if s.kind == LIST else s.default,
        "stored": stored_raw if stored_present else None,
        "source": src,
        "scope": s.scope,
        # THE HUMAN NAME, and the reason the panel stopped titling every row
        # with an identifier. `key` is still here and still shown, because it is
        # what you search for and what an env override is named after.
        "label": label_for(s.key),
        "help": DESCRIPTIONS[s.key],
        "min": s.minimum,
        "max": s.maximum,
        "env_vars": s.env_vars(),
        "env": var,
        # The panel greys out a field the environment owns instead of offering a
        # control whose effect is invisible. It stays writable through the API
        # on purpose — see set().
        "locked": src == SOURCE_ENV,
        "env_override": (s.env_note or f"{var} is overriding this") if src == SOURCE_ENV else "",
        # Turning this one ON gives up a protection. The panel asks first; the
        # audit records it whether or not anybody read the dialog.
        "guard": bool(s.guard),
    }


def describe(root: str | os.PathLike[str]) -> dict:
    """Every setting, grouped, with value/default/source/help/kind/choices.

    This is the whole API surface a settings UI needs: adding a switch is one
    registry entry, and no route, payload or template changes. Without it, each
    new switch costs three edits in three files that then disagree.
    """
    groups: dict[str, list[dict]] = {name: [] for name in GROUPS}
    # Once for the page: what is configured is a PATH search and a key read,
    # and asking it again for every model picker made this take seconds.
    try:
        from ..runtime import modelcatalog
        catalog = modelcatalog.catalog(root)
    except Exception:
        catalog = None
    for s in SETTINGS:
        groups.setdefault(s.group, []).append(_field(root, s, catalog))
    return {
        "precedence": "env > project stored > default",
        "groups": [{"name": name, "icon": GROUP_ICONS.get(name, "adjustments"),
                    "fields": fields}
                   for name, fields in groups.items() if fields],
    }
