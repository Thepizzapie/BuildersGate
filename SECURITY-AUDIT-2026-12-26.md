# Public repo audit — Thepizzapie/BuildersGate

**Date:** 2026-12-26 · **Commit:** `6e6bfa2` · **Branch:** `claude/confident-johnson-nc71g3`
**Scope:** 1,267 tracked files · ~189k LOC `src/` · ~91k LOC `tests/` · ~64k LOC frontend JS/TS · 124 commits of history

---

## 1. Secrets & PII — critical

### No exposed credentials. Confirmed explicitly.

| Check | Result |
|---|---|
| Known key prefixes (`sk-`, `sk-ant-`, `ghp_`, `github_pat_`, `AKIA`, `AIza`, `xox*`, `glpat-`, `dop_v1_`, `hf_`, JWTs, PEM blocks) across all tracked files | **Clean** — every hit is either the project's own redaction regex in `src/bgate_core/board/streamer.py` or an obvious test fixture (`AAAA…` placeholders, AWS's documented `AKIAIOSFODNN7EXAMPLE`) |
| Same scan over **all 124 commits of history** (`git log --all -p`) | **Clean** — no real credential ever committed on reachable history |
| Sensitive filenames ever added (`.env`, `*.pem`, `id_rsa`, `*.key`, `credentials*`, `service-account*`) | **Clean** — only `.env.example`, which is correctly empty of values |
| Sensitive files in the working tree | **None** |
| Email addresses in tracked files | **Clean** — `someone@example.com`, `t@example.com` (fixtures), `marijn@haverbeke.berlin` (CodeMirror's vendored LICENSE), `hunter2@github.com` (a redaction test case) |
| Absolute user paths | **Clean** — every `/home/…`, `/Users/…`, `C:\Users\…` hit is a docstring or test fixture (`marta`, `nina`, `robin`, `runneradmin`) |

`.gitignore` correctly ignores `.env` and `.env.*` with a `!.env.example` exception, plus `.bgate/` (which holds the dashboard token and the DB). Both `init` and `adopt` stamp that ignore file into user projects.

### PII — one real, minor item

**Your personal email is in the public commit history.** One of 124 commits carries it as the author address:

```
4051fc7c  2026-10-25  run_limits: add the default_max_paid_calls column the setting always wrote to
          Thepizzapie <[personal address — redacted; see the commit itself]>
```

The other 123 commits use `Thepizzapie@users.noreply.github.com`. Scrubbing it means rewriting history, which breaks every existing clone and fork — for a single address already harvested by GitHub mirrors, that is usually not worth it. The durable fix is prevention:

```bash
git config --global user.email "Thepizzapie@users.noreply.github.com"
```

and enabling **Settings → Emails → Block command line pushes that expose my email** on GitHub.

### Nothing improperly public

No internal docs, private URLs, or internal hostnames. The only non-loopback URLs are local-service defaults in `.env.example` (`127.0.0.1:8080/8188/8081` for ComfyUI, Hunyuan3D, TRELLIS), which are documentation, not private infrastructure.

### Positive note

The codebase has a genuine secret-redaction layer — `src/bgate_core/board/streamer.py` scrubs 15+ credential shapes plus PEM blocks and `user:pass@host` URLs out of streamed agent output, with a dedicated test suite in `tests/board/test_streamer.py`. That is more than most projects of this size do.

---

## 2. Code Quality

### The security gate is red, and has been for ~3 weeks

This is the most urgent item in the report. `.github/workflows/security.yml` has **failed on five consecutive runs** — the last three scheduled runs on `main` among them:

```
2026-12-21  schedule      main                  failure
2026-12-15  schedule      main                  failure
2026-12-11  pull_request  kie-nano-banana-3     failure
2026-12-07  schedule      main                  failure
```

Two jobs are failing. I reproduced both locally.

**(a) `npm audit (frontend)` — critical, fix available.**
`frontend/package-lock.json` pins **vite 6.4.5**, the exact top of the vulnerable range in [GHSA-p4f5-76q4-ffq7](https://github.com/advisories/GHSA-p4f5-76q4-ffq7) (*network-exposed dev server permits RCE*, vite 4.0.0–6.4.5). A moderate `semver` ReDoS rides along.

*Practical exposure is low:* `frontend/package.json`'s `dev` script is `vite build --watch`, which starts no server. And the game templates users actually scaffold (`src/templates/web/{2d,3d}/package.json`) already pin `vite ^8.3.4` and are unaffected — the real dev server is already on a fixed line. But the lockfile is what `release-exe.yml` runs `npm ci` against, and the bundle ships from it, so this is worth closing on its own terms. `npm audit fix` resolves it.

**(b) `pip-audit` → "Audit the release lock, the exact tree the .exe ships" — 31 advisories.**
`packaging/build-requirements.lock` is the hash-pinned tree PyInstaller bundles into the downloadable `BuildersGate.exe`:

- **`filelock 4.2.10` — 30 CVEs, fixed in 4.3.0.** All are `ReadWriteLock`/SQLite-lock-database correctness bugs requiring another local account with write access to the lock DB. Low real severity, purely transitive (nothing in `src/` imports `filelock`), and a clean one-line bump.
- **`pillow 13.0.0` — CVE-2026-137940, no upstream fix yet.** `ImageMath`'s integer divide/modulo overflow on `INT32_MIN / -1`, reachable via a crafted mode-`I` TIFF.

  **Not exploitable here.** The only `ImageMath` caller is `src/bgate_core/art/chroma.py`, and its expressions are deliberately division-free — the code comments say so outright ("Doubled to keep it division-free"). No `/` or `%` appears in any bound expression. This one wants triaging and documenting, not a code change; 13.0.0 is the newest Pillow published, so there is nowhere to upgrade to. It will also start failing the *floors* step, which was still green on Dec 21 — the advisory is newer than that run.

### Dependabot raises npm alerts but opens no npm PRs

`.github/dependabot.yml` covers `pip` and `github-actions` but has no `npm` ecosystem entry, even though `frontend/package-lock.json` is committed and its build output ships in the executable.

To be precise about the two halves of Dependabot: **security alerts** are driven by the dependency graph, not by `dependabot.yml`, so the npm advisory *was* detected. Pushing to this repo prints it:

```
GitHub found 1 vulnerability on Thepizzapie/BuildersGate's default branch (1 critical).
https://github.com/Thepizzapie/BuildersGate/security/dependabot/18
```

That is almost certainly the vite finding — one critical is exactly what `npm audit` reports locally, though I could not read the alert body to confirm (the session token lacks `security_events`). So the failure mode is narrower than "nothing was watching": the alert fired, and nobody saw it, because no **version update** entry exists to turn it into a pull request the way the `pip` entry does.

### Silent failure is the dominant maintainability risk

- **1,220** `except Exception` handlers in `src/`
- **~396** handlers whose entire body is `pass`
- **4 of 323** source files import `logging`

Hotspots:

| Swallowed-with-`pass` | File |
|---|---|
| 35 | `src/bgate_ui/agents/dispatch.py` |
| 34 | `src/bgate_mcp/server.py` |
| 13 | `src/bgate_ui/app.py` |
| 12 | `src/bgate_core/board/queue.py` |
| 11 | `src/bgate_ui/agents/followup.py` |
| 11 | `src/bgate_ui/agents/directorsession.py` |
| 11 | `src/bgate_adapters/blender.py` |

Many are defensible individually — `progress()` in `board/jobs.py` is explicitly "best-effort by design", and a telemetry write should not take the dashboard down. But `dispatch.py` spawns agents that **cost money**, and 35 silent swallows there means a paid run can fail in a way nobody can reconstruct afterward. There is no log file to go back to.

### Front-end has no linter and no static analysis

- No ESLint, Biome, or Prettier config anywhere in the repo, for ~64k LOC of JS/TS.
- `frontend/package.json` offers only `tsc --noEmit`, which does not cover the 83 plain-`.js` files in `frontend/public/` at all.
- **CodeQL runs `languages: python` only** — the 83 JS + 74 TSX + 48 TS files get no static analysis, despite 176 `innerHTML` assignment sites.
- One E2E spec (`frontend/e2e/critical.spec.ts`) for the whole dashboard UI.

To be fair to the code: I checked the XSS surface and the escaping discipline is good. 20 of 24 `innerHTML`-using files define an HTML escaper, `brainstorm.js` documents the invariant in a comment, and the four files without one assign only static strings. But that discipline is enforced by convention alone — nothing in CI would catch the first lapse.

### `server.py` is 11,357 lines

The largest files are well past comfortable review size:

```
11357  src/bgate_mcp/server.py
 6466  src/bgate_adapters/blender.py
 4160  src/bgate_adapters/godot.py
 3519  src/bgate_ui/agents/dispatch.py
 3270  src/bgate_core/cine/cinematic.py
```

`server.py` already has siblings (`tools_level.py`, `tools_web.py`, `padserver.py`), so the module-splitting pattern exists — it just has not been applied to the main server.

### What is in good shape

Credit where it is due; this is a more careful codebase than most:

- **`ruff check .` passes clean** on the repo's own rule set.
- **4 TODO/FIXME/HACK markers in ~250k LOC.** Effectively no marker debt.
- **No SQL injection.** All 12 f-string `execute()` sites interpolate column or table names drawn from literals and allowlists (`_RUN_FIELDS`, `sets`, `quoted`); every value is parameterized.
- **No `eval`/`exec` on untrusted input.** Every `exec` is Blender-script generation inside a subprocess the tool itself authored.
- **Path traversal is handled carefully.** `safe_under()` in `deps.py` and `_audio()` in `routes/audiolab.py` do resolve-then-`relative_to`, and `_contained()` re-proves containment with `realpath` on every *derived* path — with a comment explaining exactly why a guard that only ran on the input is the wrong guard. I checked all 9 route files taking a `rel` parameter; the one with no guard (`world.py`) uses `rel` as a graph relation name, not a path.
- **Auth is sound.** Constant-time `secrets.compare_digest` everywhere, a per-project 0600 token in gitignored `.bgate/`, and a Host-header gate that is deliberately not disableable by `BGATE_NO_AUTH` — including a correct refusal of `0.0.0.0`, the rebinding bypass most projects miss.
- **SQLite is tuned properly:** WAL, `busy_timeout`, `foreign_keys = ON`, per-thread connection caching. The 244 `db.connect()` call sites are not 244 connections.
- **`SECURITY.md` is unusually honest** about the tool being "a build system with a shell in it."

---

## 3. Suggested Enhancements

Prioritized by impact.

### 1. Get `security.yml` green again — security

Three changes, all small:

```bash
# (a) the critical one: vite 6.4.5 -> fixed line
cd frontend && npm audit fix

# (b) the shipped .exe tree: filelock 4.2.10 -> 4.3.0 (with hashes)
#     in packaging/build-requirements.lock
```

For **(c) Pillow**, there is nowhere to upgrade — 13.0.0 is current and the advisory has no fix version. Add an ignore with an expiry note rather than letting the job stay red, since the vulnerable code path (`ImageMath` divide/modulo) is provably unreachable from `chroma.py`:

```yaml
# pillow 13.0.0 / CVE-2026-137940: ImageMath integer-divide overflow.
# Unreachable here — chroma.py's expressions are division-free by design.
# Remove this when Pillow ships a fix.
run: ... pip_audit --ignore-vuln CVE-2026-137940
```

A gate that has been red for three weeks is a gate that has stopped working — the Pillow advisory landing *after* Dec 21 is already hiding behind the two older failures.

### 2. Add npm to Dependabot — security

```yaml
  - package-ecosystem: "npm"
    directory: "/frontend"
    schedule:
      interval: "weekly"
    open-pull-requests-limit: 3
    labels: ["dependencies"]
```

The alert already exists (#18); what is missing is the entry that turns it into a PR someone reviews. Consider a second entry for `src/templates/web/2d` and `/3d` so the scaffolded templates do not drift either — those are the ones that run a real dev server.

Worth checking the alert inbox directly at **Settings → Code security → Dependabot alerts** while you are there; a scheduled audit cannot read it, and an alert nobody opens is the same as no alert.

### 3. Extend CodeQL to JavaScript/TypeScript — security

```yaml
languages: [python, javascript-typescript]
```

64k LOC and 176 `innerHTML` sites currently have zero static analysis. The escaping discipline is good today and held entirely by convention; this makes it enforceable.

While you are in that file, one class-level issue worth a look even though CodeQL may not flag it: `wf_steps_templates.js:181` interpolates `esc(s.id)` into an inline `onclick="WF.openSaved('…')"`. HTML-escaping is the wrong escaper inside an event-handler attribute — the browser HTML-decodes the attribute *before* parsing it as JS, so `&#39;` becomes `'` again and closes the string literal. `s.id` round-trips verbatim through the client-written `/api/workspace/studio/wf-index` blob. The impact is bounded (self-XSS on a loopback dashboard), but the fix is cheap: attach the listener with `addEventListener` and read the id from a `data-` attribute instead of building JS inside HTML.

### 4. Introduce logging and stop swallowing silently — maintainability

The highest-value version of this is narrow, not a 396-site sweep:

1. Add a `bgate` logger writing to `.bgate/bgate.log` (already gitignored, and the redaction filter in `board/streamer.py` can be reused so keys never reach it).
2. Convert `except Exception: pass` to `log.debug("…", exc_info=True)` in the three paid or destructive paths first: `agents/dispatch.py`, `adapters/blender.py`, `adapters/unity.py`.
3. Leave the genuinely best-effort ones (`jobs.progress`, telemetry appends) alone, but comment *why* so the next reader can tell the two kinds apart.

This pays for itself the first time a user reports "the agent just stopped" and there is a log to read.

### 5. Add a front-end linter, and split `server.py` — maintainability

ESLint with `eslint:recommended` plus `no-unsanitized` would cover both the `.js` files `tsc` cannot see and the `innerHTML` discipline. Wire it into `ci.yml`'s existing `lint` job.

Separately, `src/bgate_mcp/server.py` at 11,357 lines should be carved along the seams the repo already uses — `tools_level.py` and `tools_web.py` show the pattern. This is the lowest-urgency item here, but it compounds: it is the file every new MCP tool touches.

---

## Summary

**No secrets are exposed in this repository**, in the working tree or in 124 commits of history — confirmed explicitly. One minor PII item: a personal email address on a single commit's author field, best addressed by prevention rather than a history rewrite.

The code itself is in better shape than its size suggests: lint-clean, four TODOs in 250k lines, no SQL injection, careful path containment, and an auth model that closes DNS rebinding properly.

The real finding is process, not code. The repo built a genuinely good security pipeline — floor audits, release-lock audits, CodeQL, Dependabot — and then stopped watching it. It has been failing for three weeks, the one critical advisory raised an alert that never became a pull request, and CodeQL never covered the 64k LOC where the XSS surface lives.
