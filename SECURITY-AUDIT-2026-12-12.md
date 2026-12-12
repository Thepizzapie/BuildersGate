# Builders Gate — security & code audit

**Date:** 2026-12-12 · **Commit:** 6e6bfa2 · **Branch:** claude/confident-johnson-ryxw6b
**Scope:** public repo `Thepizzapie/BuildersGate` — secrets, PII, public-exposure
hygiene, code quality, dependencies.

---

## 1. Secrets & PII — CLEAN

**No exposed secrets were found.** Stated explicitly, as requested.

| Check | Result |
|---|---|
| Provider key formats in working tree | none (test placeholders only) |
| Same scan across **all** git history | none |
| Tracked `.env` / `.pem` / `.key` / credential files | none — only `.env.example`, all values empty |
| Real PII (emails, names, IDs) | none |
| Internal hostnames / private URLs | none |

Every pattern match is a deliberate test fixture with a self-evidently fake
value — `sk-...AAAA`, `AKIAIOSFODNN7EXAMPLE`, `sk-do-not-leak-this-value`,
`sk-test-DO-NOT-USE-...`. The names and paths in fixtures are fictional
(`hunter2@github.com`, `/home/marta/`, `C:\Users\robin`). The one real email in
the tree is the upstream CodeMirror vendor `LICENSE`, which is correct.

`.gitignore` is doing real work: `.env` and `.env.*` with a `!.env.example`
re-include, plus `.bgate/` — which matters because that is where the dashboard
token is minted (0600, `api.py:ensure_token`), so the token can never travel
with a game repo.

**Secret hygiene here is engineered, not accidental.** `src/bgate_ui/redact.py`
is a single ASGI middleware that scrubs JSON, SSE and plain-text responses
rather than ~40 per-route calls, on the stated grounds that "a per-route filter
is a filter with holes in it". Its gaps are deliberate and documented
(HTML is left alone because `index.html` carries `window.BGATE_TOKEN`).

### One thing I could not verify

GitHub **secret scanning / push protection** status. This session's token lacks
admin scope: `security_and_analysis` returned empty and the Dependabot
endpoints returned 403. Not evidence of absence — it needs a human check at
**Settings → Code security**.

This is worth doing: `.github/workflows/security.yml` argues in its own
comments that push protection is the right control and notes this repo
*"has already had once (a committed API key)"*. My full-history scan is clean,
so that key is no longer reachable by pattern — but the preventive control is
the thing that stops the next one.

---

## 2. Code Quality — strong

| Metric | Value |
|---|---|
| Source | 323 files, 189,237 lines |
| Tests | 328 files, 89,595 lines |
| `TODO`/`FIXME`/`HACK`/`XXX` in source | **0** |
| `ruff` (configured `E9`+`F`) | passes clean |
| `pytest -m "not slow"` | **7327 passed, 1 failed**, 95 skipped (5m05s) |
| `npm audit` (frontend) | 0 vulnerabilities |
| `pip-audit` on declared floors | 0 vulnerabilities |
| Dead code (module level) | none found |

**Things that are right, and unusually so:**

- **Dependency floors are treated as a security control.** `pyproject.toml`
  documents that a floor is "the oldest version a resolver may legally hand a
  user", and `security.yml` audits the resolved tree, the floors pinned
  exactly, the release lock, *and* the extras — four distinct audits, because a
  floor-only vulnerability is invisible to a resolved run. This is a sharper
  dependency posture than most production codebases have.
- **Correct async architecture.** 537 sync route handlers (correctly left to
  Starlette's threadpool) and 6 async ones, with **zero** blocking
  subprocess/file IO inside any `async def` — the classic FastAPI performance
  trap, avoided.
- **The auth model holds up under inspection.** The Host gate runs *first* and
  is non-optional even under `BGATE_NO_AUTH`; `is_desk()` demands loopback peer
  **and** loopback Host **and** no proxy stamps; remote mode requires a token on
  every method including `GET`, restricts path prefixes, and supports device
  revocation. The DNS-rebinding reasoning in `api.py` is correct, including the
  "0.0.0.0 day" case.
- **CodeQL is narrowed deliberately**, with the triage written down — one real
  ReDoS found and fixed, one false positive explained. A defensible choice, not
  neglect.

**Static-analysis noise I checked and dismissed:**

- The 64 `S608` "SQL injection" hits are **all false positives.** Placeholders
  are built as `", ".join("?" * len(ids))`; dynamic column names are filtered
  through hardcoded allowlists (e.g. `_RUN_FIELDS` in `board/queue.py`); values
  are always parameterized. I verified the route-facing cases in
  `routes/console.py` specifically.
- The 24 `S105` "hardcoded password" hits are template placeholder constants
  (`__BGATE_PROMPT__`, `TOKEN_FILENAME`) — no secrets.
- The 3 `S102` `exec` uses are Blender-subprocess script execution, by design.
- `pip-audit` against this container's interpreter flags `pypdf`, `soupsieve`,
  `setuptools` and `wheel` — **none are project dependencies**; they are image
  packages. This is precisely the trap `security.yml` warns about. The
  project's own declared tree is clean.

### Findings, prioritized

**1 — CI security gate is red on `main`; the release lock ships 30 advisories.**
`packaging/build-requirements.lock` pins `filelock==4.2.10` with 30 known
advisories (fixed in `4.3.0`). Failing step: *"Audit the release lock, the exact
tree the .exe ships"* — red since at least **2026-12-07** and on the current
branch. Fix is one command: `python scripts/lock_build_deps.py`.

*Real-world severity is low,* and worth saying plainly: all 30 are local
privilege/DoS issues in filelock's `ReadWriteLock`/SQLite locking that require
another local account with write access to the lock database; `filelock` arrives
transitively via `huggingface_hub`; and Builders Gate has **zero direct use** of
it. The reason to fix it this week is not exploitability — it is that a red
security gate is how a team learns to stop reading the gate, which is the exact
failure mode `security.yml`'s own comments argue against at length.

**2 — Reading `/api/project` creates a database, and then misreports where a
project would go.** This is the one failing test
(`tests/ui/test_first_run.py::...::test_project_endpoint_reports_where_it_would_create_one`),
and it is a real defect rather than a stale assertion. I reproduced it outside
pytest.

The chain:

- `redact.py:122` (`_resolve`) reads the `privacy.streamer` setting on the first
  request through the streamer middleware, which reaches
  `workspace.get()` → `db.connect(root)` → `sqlite3.connect(...)`.
- `sqlite3.connect` **creates** the file. So merely serving a request
  materialises `.bgate/game.db` under the configured root, even where no
  project exists.
- `default_parent()` then sees `game.db` is a file, concludes a project is
  active, and returns `active.parent`. The first-run form consequently offers to
  create the new game **one directory too high**.

This contradicts `default_parent()`'s own docstring, which promises the opposite:
*"The fallback is created lazily by the scaffolder, not here, reading the
first-run form must not have side effects on disk."*

**Severity is low, and the scope is narrow** — worth stating precisely rather
than inflating. It requires `BGATE_ROOT` to point at a directory with no
project (as `.env.example` documents it may). I verified the ordinary first-run
path — `bgate serve` in a bare directory with no `BGATE_ROOT` — and it is
**correct**: the right directory is reported and no database is created.

The reason it is worth fixing anyway is that "a read creates a file" is the kind
of defect that produces unrelated-looking bugs later, and the fix is contained:
have the read path open the store read-only (or check `is_file()` first) instead
of letting `sqlite3.connect` create it.

*Why CI does not catch it:* `test-linux` is `continue-on-error: true` —
deliberately advisory per `CONTRIBUTING.md` — so a red Linux result never blocks
a merge. That is a defensible policy, but it means this failure has been
reported and not read. The gating Windows job passes, so the behaviour differs
by platform or by temp-directory layout; it is worth a look on Windows before
assuming it is Linux-only.

**3 — A security-critical comment is now false.** `src/bgate_ui/api.py:341`
states *"The server binds it nowhere -- uvicorn is started on 127.0.0.1"*. Since
2026-10-17, `serve --remote` sets `bind_host = "0.0.0.0"` (`app.py:2394`), with
its own comment explaining that binding the single tailnet IP dropped the
phone's packets.

The gate is **still sound** — `0.0.0.0` stays off `_LOOPBACK_HOSTS`, and a LAN
request carrying a forged `Host: 127.0.0.1` still fails `is_desk()` on the peer
check and falls through to the token path. But this comment is the reasoning the
next person will trust when they touch the Host gate, and it now understates the
listener's real exposure. Comments this load-bearing need to track the code.

**4 — Inconsistent path-traversal helper.** `routes/godot_ws.py:288`
(`_in_project`) compares a **resolved** target against an **unresolved** base:

```python
target = (p / rel).resolve()
target.relative_to(p)          # p is not resolved
```

`deps.safe_under` and `audio_ws._safe_audio` both resolve the base. This fails
*closed* (403), so it is not a bypass — but `/api/godot/file` read/write breaks
for any project root reached through a symlink (routine on macOS, where
`/tmp` → `/private/tmp`). One-word fix: `relative_to(p.resolve())`.

**5 — No network guard in the test suite.** `tests/conftest.py` installs no
socket block. During this audit's run the suite attempted a real outbound
connection to `api.retrodiffusion.ai` (refused by this environment's proxy). The
labelled live tests are correctly gated behind `skipif(not available())`, so on
a keyless machine this is only latent — but on a developer machine with a
provider key set, an unmocked path can make a real, billable call.

**6 — 17 independent copies of the HTML escaper** across `frontend/public/*.js`.
All 17 agree on the same five characters today, so there is no divergence bug
right now. The cost is structural: across 191 `innerHTML` assignment sites in 25
files, every new module re-implements its own XSS control instead of importing
one.

**7 — Minor:** `packaging/floor-assets/pyproject.toml` declares no `license`
while the parent package is MIT, so that wheel ships without license metadata.
(Asset provenance itself is clean — the audio is generated by
`scripts/gen_floor_music.py`.)

**8 — Forward-looking:** the suite emits `Image.Image.getdata is deprecated and
will be removed in Pillow 14 (2027-10-15)` from `bgate_core/level/roomqa.py:282`.
`Pillow>=13.0.0` is uncapped, so a Pillow 14 release breaks that path on a fresh
install. Swapping to `get_flattened_data` now costs one line.

---

## 3. Suggested Enhancements

Ordered by value per unit of effort.

1. **Regenerate the release lock** (`python scripts/lock_build_deps.py`) to
   green the security gate. Minutes of work; restores the signal every other
   dependency control depends on. *Security + maintainability.*
2. **Confirm secret scanning + push protection** in Settings → Code security —
   the one control that would have caught this repo's earlier committed key at
   push time rather than after publication. *Security.*
3. **Stop the read path from creating the store** (finding 2). Open the
   settings read read-only so `GET /api/project` cannot materialise
   `.bgate/game.db`, which also fixes the wrong-parent report and greens the one
   failing test. The narrowest fix for the clearest contract violation found.
   *Correctness.*
4. **Fix the two small code defects** — correct the `api.py:341` comment to
   describe the real bind, and resolve the base in `_in_project`
   (`relative_to(p.resolve())`). The first protects future reasoning about the
   Host gate; the second fixes a real 403 on symlinked project roots.
   *Security + correctness.*
5. **Add a socket guard to `tests/conftest.py`** (autouse fixture refusing
   non-loopback `socket.connect`, with an opt-out marker for the `TestLive`
   classes). Makes "no test spends money" a property of the suite rather than a
   habit. *Correctness + cost.*
6. **Hoist one escaper into a shared module** for `frontend/public/*.js`, so the
   XSS control is imported rather than re-derived. Pairs naturally with the
   in-progress React migration — `frontend/README.md` documents the classic and
   React halves shipping together, and the classic half is still ~32k lines.
   *Maintainability + security.*
7. **Consider splitting `src/bgate_mcp/server.py` (11,357 lines)** along the
   seams the `tools_*` modules already suggest. It is the single largest file by
   a factor of nearly two and the one most likely to collide under concurrent
   edits. *Maintainability.*

---

## Bottom line

No secrets, no PII, no files that should not be public. The security
architecture — the Host gate, `is_desk()`, the redaction middleware, the
four-way dependency audit — is better reasoned than most codebases of this size,
and the comments explaining *why* are a genuine asset.

No finding here is a vulnerability. The pattern across all of them is a
**broken feedback loop** around controls that are themselves well built:

- the security gate has been red for five days over a low-severity transitive pin;
- the advisory Linux job has been reporting a genuine contract violation that
  nothing requires anyone to read;
- a load-bearing security comment has drifted out of sync with the code it explains.

Each is cheap to fix. The common cost of leaving them is that the signals this
project deliberately built — and reasoned about carefully, in writing — stop
being believed. That is worth more than any single item on the list.
