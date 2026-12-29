# Public repo audit — Thepizzapie/BuildersGate

Run: 2026-12-29 · scheduled audit · commit `6e6bfa2` (branch `claude/confident-johnson-ce3eh1`)
Scope: 1,267 tracked files · 189k LOC `src/` · 91k LOC `tests/`

---

## 1. Secrets & PII — CLEAN

**No live credentials, tokens, keys or personal data were found.** Specifically:

| Check | Result |
|---|---|
| Credential patterns (`sk-`, `sk-ant-`, `AKIA`, `ghp_`, `github_pat_`, `xox[bapr]-`, `AIza`, JWTs, PEM private keys) in tracked files | 13 hits, **all synthetic test fixtures** (`AAAA…`, `NOTREAL`, `EXAMPLE`, `do-not-leak`) |
| Same patterns across available git history (594k lines of diffs, 124 commits) | none |
| Tracked `.env` / `.pem` / `.key` / credential files | none — only `.env.example`, which has empty values |
| Email addresses | none real; the only hits are an upstream vendor LICENSE, Inno Setup `@2x.bmp` filenames, and `hunter2@github.com` / `someone@someone.tmi.twitch.tv` in redaction tests |
| Personal filesystem paths (`C:\Users\…`, `/home/…`, `/Users/…`) | none real; all are fixtures for the path-redaction code (`marta`, `nina`, `robin`, `bryan`) |
| Internal/private hostnames | none; `169.254.169.254`, `100.64.0.9`, `192.168.1.40` all appear only as SSRF-guard and tailnet-bind test inputs |
| Image metadata on 137 PNGs | no embedded text/EXIF; dashboard screenshots spot-checked, no paths, usernames or keys on screen |
| Files deleted from history matching `.env`/`key`/`secret`/`token` | none |

`.gitignore` correctly covers `.env`, `.env.*` (with an `!.env.example` escape), `.bgate/` (which holds the UI bearer token), `.claude/` and `export_presets.cfg`. `bgate key set` takes no key argument and prompts with echo off — credentials cannot reach a shell history or a command line.

### Two caveats worth recording

1. **This clone is shallow** (`git rev-parse --is-shallow-repository` → `true`, 124 commits). The history scan above covers only what is present locally. `.github/workflows/security.yml` states in its own comments that this repo *"has already had once (a committed API key)"*. A full-history answer requires **GitHub secret scanning with push protection** — a repository setting, not a workflow. The API returns `security_and_analysis: null` for this session's token, so **I could not verify whether it is enabled.** If it is not on, turn it on (Settings → Code security); it is free on public repos and scans the whole history.
2. If that historical key has never been rotated at the provider, enabling scanning does not help — removing a key from history does not revoke it. Worth confirming independently.

---

## 2. Code Quality — strong, with one failing gate

### What is in good shape

- **Tests: 7,328 passed, 95 skipped, 318 deselected in 4m06s** on Linux (`pytest -m 'not slow'`). No failures, no errors.
- **Lint: clean.** `ruff check .` passes on the configured `E9,F` rule set.
- **Zero `TODO` / `FIXME` / `HACK` / `XXX` markers** anywhere in `src/`. Two uppercase `BUG` mentions are both deliberate explanatory prose.
- **No SQL injection.** All four `S608` flags (`orchestrator.py:241`, `qa_bots.py:826,828`, `systems.py:73`) build only `?` placeholders and fixed clause fragments from server-side state; every user value is bound as a parameter.
- **No real closure bugs.** All seven `B023` (loop-variable capture) hits were inspected individually; in each case the closure is consumed within the same iteration.
- **`exec` use is confined to the Blender runners** (`_blender_runner.py`, `_blender_sprites.py`) — documented behaviour, not a defect.
- **Startup is fast.** `bgate --help` is 26 ms (imports are lazy); importing `bgate_mcp.server` is 711 ms, of which 363 ms is the upstream `mcp` SDK and 173 ms the module itself.
- **Dependencies are current.** Only `mcp` (1.30.0, capped `<2` while 2.4.1 is out) and `ruff` (pinned `<0.13` on purpose) lag.
- The dependency-floor-as-security-control design in `pyproject.toml`, the three-layer loopback guard in `api.py`, the log redaction in `board/streamer.py`, and the candour of `SECURITY.md` are all well above what a project this size usually carries.

### Issues

**Q1 — `.getdata()` will break on Pillow 14 (Oct 2027).** `Image.Image.getdata` is deprecated and scheduled for removal; the test run emitted it 1,204 times. It is used in **11 `src/` files** (`art/spritekit.py`, `art/chroma.py`, `art/framegate.py`, `art/tilemask.py`, `art/vfx.py`, `art/artdirection.py`, `level/roomqa.py`, `adapters/blender.py`, `adapters/sprites.py`, …) and 10 test files. `pyproject.toml` declares `Pillow>=13.0.0` with **no upper cap**, so the day Pillow 14 ships, a fresh `pip install builders-gate` resolves to it and the art pipeline breaks. Replacement is `get_flattened_data`.

**Q2 — `src/bgate_mcp/server.py` is 11,357 lines** (580 KB), roughly 3× the next-largest module. 13% is comment, so it is readable, but it is a single-file bottleneck for merges and for finding anything.

**Q3 — two dangling documentation references.**
- `.github/SECURITY.md` tells vulnerability reporters to check `docs/qa-nitpick-audit.md` before filing. **That file does not exist** and does not appear anywhere in available history. A security policy that points researchers at a missing file costs their time and yours.
- `docs/decisions/0.1.0.md` links to `SECURITY.md` relative to `docs/decisions/`; the file lives at `.github/SECURITY.md`. Broken link.

---

## 3. Suggested Enhancements — prioritized

### ① Unblock the security workflow — it has been red for 3 consecutive weekly runs (SECURITY, HIGH)

`security.yml` has failed on `main` on **2026-12-15, 2026-12-21 and 2026-12-28**. The latest run has 3 of 4 jobs failing.

The consequence is worse than the individual advisories. The `pip-audit` job fails at its *first* step, so steps 5, 6 and 7 are **`skipped`**:

```
4. Audit the dependencies this project actually resolves to -> failure
5. Audit the FLOORS, the oldest versions a user can legally install -> skipped
6. Audit the release lock, the exact tree the .exe ships     -> skipped
7. Audit the release extras' floors                          -> skipped
```

Those three are exactly the audits the workflow's own comments argue are the ones that catch what the resolved-tree run cannot — the comment notes the floors once "rotted to 23 known-vulnerable versions" while the resolved audit stayed green. **The floors, the shipped `.exe` lock and the release extras have been unaudited for two weeks.**

Fixes, in order:

- **Triage the Pillow advisory and ignore it with a reason.** `pillow 13.0.0` / `CVE-2026-137940` (`GHSA-rr9w-vmjp-9cg9`) has **no fix version** — 13.0.0 is the latest release, so no upgrade closes it. It is an `ImageMath` integer-overflow crash reachable only by running a **divide or modulo** against a `-1` operand on a **mode-`I`** image from a crafted TIFF. This codebase's only `ImageMath` use is `src/bgate_core/art/chroma.py`, whose expressions use `+ - *`, comparisons, `min`, `max` and `convert` and **contain no division or modulo** (one comment even reads *"Doubled to keep it division-free"*), operating on 8-bit RGBA bands from generated art, never on mode-`I` TIFF input. **Not reachable here.** Add `--ignore-vuln GHSA-rr9w-vmjp-9cg9` to the four pip-audit steps with that reasoning and a revisit date inline, rather than leaving the gate red. `security.yml`'s own CodeQL comment makes the argument: *"a gate nobody can make green is a gate everyone learns to ignore."*
- **Bump vite to 6.4.6.** `GHSA-p4f5-76q4-ffq7` is rated **critical** (dev-server RCE) against `vite 4.0.0 – 6.4.5`; the lockfile pins 6.4.5. `6.4.6` is released and already satisfies the declared `^6.0.11`, so this is a lockfile bump with no manifest change. Real-world exposure is low — `package.json` only ever runs `vite build` / `vite build --watch`, never the dev server — but it is what fails the gate. **Note:** the `frontend-drift` CI job hashes the committed `src/bgate_ui/static/dist/` bundle against a fresh build, so this change must be accompanied by a rebuild-and-commit of that bundle.
- **Decide on the semver ReDoS.** `GHSA-rfgr-cjwv-66j6` (moderate, `semver 6.0.0–6.3.1`, transitive) sits below the job's `--audit-level=high` threshold, so it will not fail CI on its own. `npm audit fix` clears it alongside vite.

### ② Add npm to Dependabot (SECURITY, HIGH — and it is why ① happened)

`.github/dependabot.yml` configures `pip` and `github-actions` only. **There is no `npm` entry** for `frontend/`. The front end ships — `release-exe.yml` runs `npm ci` and bundles the output.

GitHub's own alerting *did* fire: pushing to this repo prints `GitHub found 1 vulnerability on Thepizzapie/BuildersGate's default branch (1 critical)`, which is Dependabot alert #18 (the vite advisory). But **there is no open Dependabot pull request** — so the alert is sitting in the Security tab with nothing proposing the fix. Adding the npm entry below covers the version-update path; separately, check that **Dependabot security updates** are enabled under Settings → Code security, since that toggle (not `dependabot.yml`) is what opens a PR against an alert. I could not read the alert list or those settings from this session — `GET /dependabot/alerts` returns 403 for this token.

```yaml
  - package-ecosystem: "npm"
    directory: "/frontend"
    schedule:
      interval: "weekly"
    open-pull-requests-limit: 5
    labels: ["dependencies"]
```

### ③ Cap Pillow and migrate off `.getdata()` (MAINTAINABILITY, MEDIUM)

Two moves, the first immediate and the second scheduled. Change `Pillow>=13.0.0` to `Pillow>=13.0.0,<14` so a Pillow 14 release cannot silently break a fresh install of the art pipeline — this matches the reasoning already written above `[tool.ruff]` for the ruff cap. Then migrate the 11 `src/` call sites from `.getdata()` to `get_flattened_data`, which also removes 1,204 warnings per test run and makes a real new warning visible again.

### ④ Fix the two documentation pointers (MAINTAINABILITY, LOW — but it is the security policy)

Either restore `docs/qa-nitpick-audit.md` or drop the paragraph in `.github/SECURITY.md` that sends reporters to it. Correct the `SECURITY.md` link in `docs/decisions/0.1.0.md` to `../../.github/SECURITY.md`. A one-line CI link-check over `*.md` would hold this (the whole repo currently has exactly one broken internal markdown link, so the gate starts green).

### ⑤ Split `bgate_mcp/server.py` (MAINTAINABILITY, LOW)

The `tools_*.py` modules (`tools_level`, `tools_blender`, `tools_cinematic`, `tools_agentplay`, …) already establish the pattern. Carving the remaining tool registrations out of the 11,357-line `server.py` along those seams would follow a convention the codebase already uses, and would shrink the 173 ms that module contributes to MCP startup. Low urgency — nothing is broken — but it is the one place where the architecture's own convention is not applied to its largest file.

---

## Verification commands

```bash
pytest -q -m 'not slow'                      # 7328 passed, 95 skipped, 4m06s
ruff check .                                 # All checks passed!
pip-audit                                    # pillow 13.0.0 CVE-2026-137940, no fix version
cd frontend && npm audit --audit-level=high  # exit 1 — vite critical
gh api repos/Thepizzapie/BuildersGate/actions/workflows/security.yml/runs
```
