from __future__ import annotations

import os
import shutil

import pytest

# THE SUITE SEES THE WHOLE SURFACE. A seatless process is the director and
# parks the generation crafts (bgate_core.store.modules.SESSION_CRAFTS); most of
# these tests call image_*, blender_* and music_* through the registry and
# are about those tools, not about scoping. The scoping itself is tested in
# tests/cli/test_modules.py, which clears this variable for the assertions
# that need the scoped view.
os.environ.setdefault("BGATE_SEAT_TOOLS", "all")

from bgate_core.store import db, project


@pytest.fixture(autouse=True)
def _no_dashboard_auth(monkeypatch):
    """Turn off the same-origin/token guard for the suite.

    The guard is an origin-level concern; making all ~350 tests plumb a bearer
    token would test the fixture, not the feature. The guard itself is exercised
    for real in tests/ui/test_auth_guard.py — that is the only place it should be.
    """
    monkeypatch.setenv("BGATE_NO_AUTH", "1")


@pytest.fixture(scope="session", autouse=True)
def _isolated_user_dir_session(tmp_path_factory):
    """Keep SESSION-scoped fixtures out of the developer's real ~/.bgate.

    project.init() registers every project it makes, and `bgate use` writes an
    active-project pointer that require_root() falls back to. The per-test
    fixture below handles the ordinary case — but it cannot help a
    session-scoped fixture, because monkeypatch is function-scoped and a
    session fixture is built before any function fixture applies. `_seed_project`
    is session-scoped and calls project.init(), so every full run of this suite
    used to register `test-game` and `smoke-test` in the MACHINE's registry,
    pointing into pytest-of-<user>/pytest-NNNN/. They appeared in the app's
    project switcher as things you could open and stopped resolving the moment
    pytest recycled the directory.

    os.environ directly, because there is no session-scoped monkeypatch; the
    previous value is restored on the way out.
    """
    import os

    previous = os.environ.get("BGATE_HOME")
    os.environ["BGATE_HOME"] = str(tmp_path_factory.mktemp("bgate_home_session"))
    yield
    if previous is None:
        os.environ.pop("BGATE_HOME", None)
    else:
        os.environ["BGATE_HOME"] = previous


@pytest.fixture(autouse=True)
def _isolated_user_dir(tmp_path_factory, monkeypatch):
    """And give every TEST its own, so they cannot leak into each other.

    The session fixture above is not enough on its own, and the failure is
    subtle: with one home shared by the whole run, a registry entry or an
    active pointer written by one test is still there for the next. Tests that
    assert on the ABSENCE of a project — "no pointer and no project still
    raises", "projects with none known says what to do" — then pass alone and
    fail in a full run, depending on collection order.

    Redirected per test, so each starts with an empty ~/.bgate.
    """
    monkeypatch.setenv("BGATE_HOME",
                       str(tmp_path_factory.mktemp("bgate_home")))
    # A developer's BGATE_STUDIO would send every `bgate init` in the suite
    # into their real studio folder.
    monkeypatch.delenv("BGATE_STUDIO", raising=False)


@pytest.fixture(autouse=True)
def _no_background_dispatch(monkeypatch):
    """No test starts the autopilot THREAD. Tests drive autodeploy.tick().

    The state poll and the autopilot routes call autodeploy.start(root), which
    spawns a daemon loop that dispatches REAL agents. Measured (2026-09-04):
    a full run left pumps live on nineteen pytest temp roots, three of them
    had launched the machine's real claude CLI with --max-turns 200 against a
    tmp_path game and kept billing after pytest exited, and a queue id from
    one test's root collided with the next test's ("item 2 already has a
    live agent"). Only the THREAD is stubbed - not BGATE_AUTODEPLOY, which
    also flips the effective setting off and would make every tick() a no-op.
    A test that wants the real loop restores autodeploy._pump.start itself.
    """
    from bgate_ui.agents import autodeploy as _autodeploy
    monkeypatch.setattr(_autodeploy._pump, "start", lambda root: True)


@pytest.fixture(autouse=True)
def _no_real_agent_cli(monkeypatch):
    """No test can launch the machine's REAL claude or codex.

    dispatch resolves the CLI through runners.find_claude / find_codex, and
    on a developer machine both are on PATH - so any test that dispatches
    without standing up a fake (two in test_console.py did) started a real
    agent with --max-turns 200 against its tmp_path game. Measured
    2026-09-04: three such agents were still running and billing after the
    run. Resolved to None here; a test that wants a CLI patches the same two
    names to its fake, as the lifecycle and director tests already do.
    """
    from bgate_ui.agents import runners as _runners
    monkeypatch.setattr(_runners, "find_claude", lambda: None)
    monkeypatch.setattr(_runners, "find_codex", lambda: None)


@pytest.fixture(autouse=True)
def _no_provider_keys(monkeypatch):
    """No test sees a real provider key, or another test's leaked one.

    envfile.load_env loads a project's .env into process-global os.environ
    with never-overwrite semantics, so one test writing a key into its
    project's .env used to leak it into every LATER test in the run — which
    made provider-selection behaviour (tiers' keyless-rung substitution,
    provider_for's probe order) pass in isolation and fail in the full sweep,
    in whichever order the leak landed. It is also the billing guard: a test
    that accidentally reaches a paid API should find no key, whatever is set
    on the developer's machine. Tests that need a key set their own with
    monkeypatch.setenv, which layers on top of this cleanly.
    """
    for var in ("OPENAI_API_KEY", "KREA_API_KEY", "KIE_API_KEY",
                "DEEPGRAM_API_KEY", "TYPESAFE_API_KEY", "AI_GATEWAY_API_KEY"):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture()
def routable_gateway(monkeypatch):
    """The provider gateway reports one routable provider.

    For tests that stub the paid adapters themselves: the fixture above
    strips every key (the billing guard), which honestly makes the board
    unroutable - and the paid tools' provider preflight would then refuse
    before the stubbed adapter was ever consulted, testing the gate instead
    of the subject. Tests OF the gate must not use this.
    """
    from bgate_core.runtime import gateway

    monkeypatch.setattr(gateway, "pick", lambda root, cap: {
        "provider": "stub", "alternatives": [], "why": "test stub"})
    return gateway


@pytest.fixture()
def anyio_backend():
    return "asyncio"


@pytest.fixture(scope="session")
def _seed_project(tmp_path_factory):
    """One initialised project, built once for the whole run.

    A project is a single SQLite file, and almost all of the 56 ms `init` costs
    is applying the migration list to it. Every test that asks for `root` used
    to pay that again: measured at ~5,300 tests, a quarter of the suite's
    wall-clock was rebuilding the same schema.

    Copying the finished file is 2 ms. This fixture is the file; `root` below is
    the copy, so each test still gets its own project on its own path and
    nothing is shared between them.
    """
    seed = tmp_path_factory.mktemp("seed") / "project"
    project.init(seed, "Test Game", pitch="a game for tests")
    # Closed before anything copies it, or Windows hands out a half-flushed
    # database and the first query in a test reads a schema that is still being
    # written.
    db.close_all()
    return seed


@pytest.fixture()
def root(tmp_path, _seed_project):
    """A fresh project per test, copied from the session's seed, AT PRODUCTION.

    Same shape as building one from scratch: its own directory, its own file, no
    state carried from another test. Connections are per-path, so the cache is
    dropped afterward to keep tmp dirs from leaking handles on Windows.

    THE STAGE IS STAMPED TO 'production' HERE, and it is the fixture's job
    rather than each test's. A real new project starts at `thesis`, where
    greenlight holds every seat but director, narrative and qa until a
    mechanical thesis is settled — which is the point of the whole mechanism and is exercised
    in tests/level/test_greenlight.py against `fresh_root` below. Every OTHER test in
    this suite is about something else and was written against a board with no
    stage on it; making 1,600 of them settle a mechanical thesis first would
    test the fixture. So the fixture answers the question once, out loud.
    """
    shutil.copytree(_seed_project, tmp_path, dirs_exist_ok=True)
    from bgate_core.design import greenlight
    from bgate_core.store import workspace

    workspace.set(tmp_path, greenlight.SEAT, greenlight.DOC_KEY,
                  {"stage": greenlight.PRODUCTION})
    yield tmp_path
    db.close_all()


@pytest.fixture()
def fresh_root(root):
    """A project with NO production stage stored — a genuinely new one.

    For the tests of the stage machine itself, which have to see what a new
    project sees rather than what the `root` fixture arranges above.
    """
    from bgate_core.store import db as _db
    from bgate_core.design import greenlight

    with _db.tx(root) as conn:
        conn.execute("DELETE FROM workspace_doc WHERE seat = ? AND key = ?",
                     (greenlight.SEAT, greenlight.DOC_KEY))
    return root

# ---------------------------------------------------------------------------
# NO TEST REACHES THE REAL INTERNET.
#
# Measured 2026-12-23: a full run opened 9 connections to api.openai.com,
# api.kie.ai and api.retrodiffusion.ai. They were refused by the sandbox and
# every test still passed, which is the problem — the suite was relying on a
# network failure it did not ask for. On a developer machine with keys in the
# environment those same calls SUCCEED, spend money, and make the result depend
# on a provider's uptime.
#
# Loopback stays open: TestClient is in-process, but the remote/tailnet tests
# bind a real local port and must keep working.
#
# WHAT THIS DOES NOT CATCH, so nobody reads a green run as proof. Behind an
# HTTPS_PROXY the socket is opened to the PROXY — usually loopback — and the
# real host travels inside the CONNECT tunnel, invisible here. So this is a
# guard for a developer machine and for CI on a direct connection, which is
# exactly where the keys and the billing are; in a proxied sandbox it is the
# proxy, not this, that refuses. _no_provider_keys above is the other half, and
# the one that holds when this cannot see.
# ---------------------------------------------------------------------------

_ALLOWED_HOSTS = {"localhost", "::1", "0.0.0.0", ""}


class OutboundBlocked(RuntimeError):
    """A test tried to open a socket to something off this machine."""


@pytest.fixture(autouse=True)
def _no_outbound_sockets(monkeypatch):
    import socket as _socket

    real_connect = _socket.socket.connect

    def guarded(self, address, *args, **kwargs):
        host = address[0] if isinstance(address, tuple) and address else address
        text = str(host)
        if not (text in _ALLOWED_HOSTS or text.startswith("127.")
                or text.startswith("169.254.") or text.startswith("/")):
            raise OutboundBlocked(
                f"test opened a socket to {text!r}. Stub the adapter instead — "
                "see tests/conftest.py. Loopback is allowed.")
        return real_connect(self, address, *args, **kwargs)

    monkeypatch.setattr(_socket.socket, "connect", guarded)
