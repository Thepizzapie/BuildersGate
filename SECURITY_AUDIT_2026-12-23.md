# Builders Gate — Security & Code Audit
**Date:** 2026-12-23 · **Commit:** 6e6bfa2 · **Branch:** claude/confident-johnson-aoqeg9
**Repo visibility:** public

> **Status: the findings below were fixed on 2026-12-23**, in commits `ff3c04d`,
> `77a5e69`, `dcc8c87`, `ef99838` on `claude/confident-johnson-aoqeg9`. Each finding
> carries its own status. Full suite after the changes: **7328 passed, 0 failed**,
> `ruff` clean — identical to the pre-change baseline.
>
> | # | Finding | Status |
> |---|---|---|
> | — | Personal Gmail in commit `4051fc7` | **Open** — needs a `git config` on your machine; not rewritable from here |
> | A | `Image.getdata()` removed in Pillow 14 | **Fixed** — capped `<14`, 48 call sites migrated |
> | B | `bgate_mcp/server.py` is 11,357 lines | **Open** — deliberately not attempted unattended |
> | C | Containment check written six times | **Fixed** — `bgate_core/safepath.py` |
> | D | Dependabot blind to `frontend/` | **Fixed** — npm ecosystem added, audit bar raised to moderate |
> | E | No CI secret-scanning gate | **Fixed** — gitleaks over full history, custom rules verified |
> | F | Tests reaching the real internet | **Fixed** — socket guard, with its proxy blind spot documented |
> | G | Pillow floor on an unfixed critical CVE | **Accepted** — not reachable; analysis recorded in `docs/decisions/` |
> | H | `BGATE_ROOT` leaked between tests | **Fixed** — found while verifying; was breaking a real test |

---

## 1. Secrets & PII (critical)

### No secrets found. Confirmed explicitly.

Scans run:

| Check | Result |
|---|---|
| Tracked files vs. known credential formats (OpenAI `sk-`, Anthropic `sk-ant-`, GitHub `ghp_`/`github_pat_`/`gho_`, AWS `AKIA`, Google `AIza`, Slack `xox[baprs]`, GitLab `glpat-`, DigitalOcean `dop_v1_`, SendGrid `SG.`, JWT `eyJ`, PEM private keys, Twitch `oauth:`) | **Clean** |
| Full git history, all branches (`git log --all -p`) | **Clean** |
| Tracked filenames (`.env`, `*.pem`, `*.key`, `*.p12`, `id_rsa`, keystores, credentials) | **Clean** — only `.env.example`, values empty |
| `.gitignore` coverage | **Correct** — `.env` + `.env.*` ignored, `!.env.example` re-included |

The only credential-shaped strings in the tree are:
- **`src/bgate_core/board/streamer.py`** — the project's own secret-scrubber regexes. This is defensive code, not a leak.
- **Test fixtures** — `sk-ant-api03-AAAA…`, `AKIAIOSFODNN7EXAMPLE`, `sk-do-not-leak-this-value`, `kie-test-not-a-real-key`. All non-functional by construction.

### One real PII finding (low severity, easy to leave alone)

**Commit `4051fc7` on public `main` carries a personal Gmail address in its author field.**
123 of the other 124 commits use `Thepizzapie@users.noreply.github.com`. This one was
evidently made from an environment where `git config user.email` was not set to the
privacy address.

- Impact: an email address permanently in public commit metadata, harvestable by scrapers.
- Rewriting history on a published `main` is usually not worth it for one address. The
  durable fix is preventing the next one: set the noreply address globally, and turn on
  GitHub's *Block command line pushes that expose my email* (Settings → Emails).

```bash
git config --global user.email "Thepizzapie@users.noreply.github.com"
```

### Nothing else that shouldn't be public

- Local paths with personal-looking names (`C:\Users\marta`, `/home/bryan`, `nina`, `robin`)
  are **fictional placeholders in docstrings and test fixtures** — several exist precisely to
  assert the scrubber redacts them. Not real.
- No internal hostnames or private URLs. All endpoints are public provider APIs or loopback.
- `.pulsiron/` is selectively tracked (panels + routines only; `feeds/` and two panels ignored).
- `src/bgate_ui/static/dist/` is committed build output — intentional, so wheel/exe installs
  work without Node. CI has a dedicated `frontend-drift` job that rebuilds and byte-compares
  it, so it cannot silently go stale.

---

## 2. Code Quality

**This codebase is in unusually good shape.** Baseline measurements:

| Metric | Value |
|---|---|
| Test suite | **7328 passed, 95 skipped, 0 failed** (318s) |
| Lint (`ruff check src/`) | **All checks passed** |
| Source | ~190k LOC |
| Tests | ~91k LOC (≈48% ratio) |
| `TODO`/`FIXME`/`HACK`/`XXX` in source | **0** |
| Dead code | **None found** |

### What is already handled well — do not "fix" these

- **Dependency hygiene.** Version floors in `pyproject.toml` are treated as a security
  control, with a comment explaining why, and `security.yml` audits the resolved tree, the
  floors derived from pyproject by `scripts/dep_floors.py`, the hashed release lock, and the
  release extras' floors. CI runs `pip-audit` (5 steps), `npm audit`, and CodeQL. Resolved
  versions are current (fastapi 0.168.4, starlette 1.7.0, mcp 1.30.0). **One exception, which
  the floor audit correctly catches — see finding G.**
- **Path traversal.** All 10 file-serving routes resolve-then-contain before serving, each
  with an extension allowlist. The playtest video route is narrowed further to
  `.bgate/playtests`. Correct, and consistently applied.
- **Dashboard auth.** The host-allowlist → same-origin → bearer-token chain in
  `bgate_ui/api.py` is well-reasoned (the DNS-rebinding analysis is correct, and the host gate
  is deliberately *not* disabled by `BGATE_NO_AUTH`), documented in `SECURITY.md`, and covered
  by `tests/ui/test_auth_guard.py` and `tests/test_remote_guard.py`.
- **Threat model.** `.github/SECURITY.md` states plainly what the tool does and does not
  defend against. The `exec()` calls in the Blender adapters and arbitrary GDScript via
  `godot_run` are documented design, not oversights — this is a build system with a shell in
  it, and it says so.
- **`shell=True` in `agents/claudeusage.py:142`** runs the user's *own* previously-configured
  status-line command, read from their own `~/.claude/settings.json`. Not attacker-reachable.
- **The 10 "unreferenced" modules in `bgate_ui/routes/`** are auto-discovered via
  `pkgutil.iter_modules` in `routes/__init__.py`. Not dead code. (Verified.)

### Genuine issues found

**A. `Image.getdata()` is removed in Pillow 14 (2027-10-15) — 30 call sites, unbounded floor** · **FIXED**

`Pillow>=13.0.0` has no upper bound, so a resolver will install Pillow 14 the day it ships
and the art pipeline breaks at runtime. The deprecation already fires 1200+ times per test run.

- **30 call sites across 11 source files**, concentrated in the art pipeline:
  `art/spritekit.py`, `art/vfx.py`, `art/chroma.py`, `art/framegate.py`, `art/tilemask.py`,
  `art/artdirection.py`, `level/roomqa.py`, `cine/cinecut.py`, `adapters/blender.py`,
  `adapters/sprites.py`, `bgate_mcp/server.py`
- Plus 19 in tests. `putdata` is also used in 3 places and worth checking at the same time.
- This is the only Pillow deprecation in the warning set — a single, mechanical migration
  to `get_flattened_data()`.

**B. `src/bgate_mcp/server.py` is 11,357 lines** · **OPEN**

The largest file by 1.7×. It holds tool registration, image manipulation
(`Image.eval`, `putdata`, palette quantization at lines 2489–7350), and dispatch together.
Everything else in the tree is modular; this one file is the exception.

**C. The path-containment check is reimplemented six times** · **FIXED**

`deps.safe_under()`, `routes/audio_ws._safe_audio()`, `board/proof.image_path()`, and three
inline copies in `app.py` (lines ~1037, ~2032, ~2137). All six are currently correct, but
`proof.image_path` uses `os.path.commonpath` where the others use `.relative_to()` — the
drift has already started. A security-critical invariant copy-pasted six ways is one
forgetful new route away from a hole.

**D. Dependabot does not cover npm** · **FIXED**

`.github/dependabot.yml` configures `pip` and `github-actions` only. `frontend/` has a
`package-lock.json` with React 19, Vite 6, and Mantine 9, but gets no automated update PRs —
it is covered only reactively by `npm audit --audit-level=high` in CI, which also lets
*moderate* advisories pass silently.

**E. No CI secret-scanning gate** · **FIXED**

There is an excellent *runtime* scrubber (`streamer.py`) but nothing stops a key from being
committed in the first place. Notable because the provider keys here are custom formats
(`KREA_API_KEY`, `KIE_API_KEY`, `rdpk-…`) that GitHub's native push protection does not
recognize — and `CLAUDE.md` records that an earlier draft of its own instructions already
caused a committed key once.

**G. The Pillow floor sits on an unfixed critical advisory (CVE-2026-137940)** · **ACCEPTED**

GitHub reports 1 critical Dependabot alert on the default branch. Reproduced locally with the
project's own floor audit (`scripts/dep_floors.py` | `pip-audit`):

```
pillow 13.0.0  CVE-2026-137940  Fix Versions: (none)
```

**CVE-2026-137940 / GHSA-rr9w-vmjp-9cg9.** Pillow's `ImageMath` integer divide and modulo
macros guard against a zero divisor but not against `INT32_MIN / -1`, which overflows and
traps (SIGFPE, hard crash). A mode-`I` image carrying `INT32_MIN` is obtainable from a crafted
TIFF (`SampleFormat=2`, `BitsPerSample=32`). **There is no patched release yet** — the floor
cannot simply be raised.

**It is not exploitable in this codebase.** Verified, rather than assumed:

- Every `ImageMath` expression in the tree was enumerated. Two contain division:
  `convert(int((r+g+b)/3), 'L')` and `convert(int((c+m)/2), 'L')`, both in `art/chroma.py:368-370`.
  **Both divisors are hardcoded positive integer literals** (`3`, `2`). No expression anywhere
  binds a divisor to a variable, and none uses `%`.
- The operands are `L`-mode bands from `img.split()` on RGBA art (0-255), not mode-`I`.
- Nothing decodes a TIFF through Pillow. `.tif`/`.tiff` appears once in the whole tree, in
  Unity's texture-extension list (`adapters/unity.py:852`), which is not a Pillow path.

Pleasingly, the near miss is not luck: the one band expression that *would* have divided was
deliberately restructured to be division-free (`is_pinker_than`, "Doubled on both sides ...
so there is no division and therefore no rounding to disagree about"). That was done for a
floor-rounding correctness reason and happens to sidestep this CVE entirely.

**So: no action is urgent, but the alert will stay red until Pillow ships a fix.** Worth a
`.github/dependabot.yml` dismissal note or a tracking issue recording the reachability
analysis above, so the next person to see a critical alert does not re-derive it. If the art
pipeline ever gains a variable divisor inside `ImageMath`, this becomes live.

**F. A few tests attempt real outbound HTTPS** · **FIXED**

During the full run, 9 connections to `api.openai.com`, `api.retrodiffusion.ai`, and
`api.kie.ai` were blocked by the sandbox proxy. The suite passed anyway, so the code degrades
gracefully, and the adapters are correct (`available()` is presence-only; `balance()` is
documented as "the one probe that touches the network"). But a test that reaches the real
internet is a latent CI flake, and would spend money on a machine with live keys. I could not
isolate which tests from the aggregate proxy log.

**H. `BGATE_ROOT` leaked between tests, and it was breaking one** · **FIXED**

Found while verifying the changes above, not in the first pass.
`tests/ui/test_routes_smoke.py`'s module-scoped client fixtures set `BGATE_ROOT`
through `os.environ` — `monkeypatch` is function-scoped, so they had to — and never
restored it. That variable is what `bgate_cli.hook._contain` reads to decide which
project an agent is pinned to, so the leftover value was not inert: **any run that
collected `tests/ui` before `tests/board` failed**
`test_hook_bypasses.py::TestPowerShellIsFenced::test_an_in_lane_write_passes_the_seat`,
because aegis saw the write land in a different project from the stale pin and denied
it with the wrong reason. It passed alone and failed in the sweep.

The suite was green in CI only because the collection order happened to be kind. The
fixtures now save and restore, mirroring `_isolated_user_dir_session` in
`tests/conftest.py`.

---

## 3. Suggested Enhancements

Prioritized by impact against effort.

### 1. Pin Pillow at both ends and plan the `getdata()` migration — *security/correctness, highest value*
Pillow is now the subject of both the dated break (**A**) and the critical alert (**G**), so
treat it as one piece of work. Ship the cap today, migrate before 2027-10-15.
```toml
"Pillow>=13.0.0,<14",
```
The cap alone converts a future silent runtime break into a resolver decision you control.
Then migrate the 30 call sites to `get_flattened_data()` and drop the cap. Mechanical, and
the art tests already cover these paths well enough to catch a mistake. Raise the lower bound
the moment CVE-2026-137940 has a patched release; until then the floor audit stays red, which
is the correct and honest state for it to be in.

### 2. Add a secret-scanning gate to `security.yml` — *security*
Closes the one gap in otherwise comprehensive CI, and the one with a prior incident behind it.
Add `gitleaks` with a custom rule set for the four provider key formats, running on push and
PR. A `.gitleaksignore` handles the known test fixtures and the scrubber regexes in
`streamer.py`. Cheap to add; prevents the exact class of mistake `CLAUDE.md` warns about.

### 3. Add npm to Dependabot and tighten the audit threshold — *security/maintenance*
```yaml
  - package-ecosystem: "npm"
    directory: "/frontend"
    schedule:
      interval: "weekly"
    open-pull-requests-limit: 5
    labels: ["dependencies"]
```
And consider `npm audit --audit-level=moderate` to match the care the Python floors get.

### 4. Collapse the six path-containment checks into one helper — *security/maintainability*
Promote `deps.safe_under()` to the single implementation, give it a suffix-allowlist
parameter, and route all six call sites through it (including `proof.image_path`, whose
`commonpath` idiom should go). Then one test proves containment for every file-serving route,
and a new route that forgets the check is visibly missing a call rather than quietly unsafe.

### 5. Split `bgate_mcp/server.py` — *maintainability*
The image-manipulation helpers (lines ~2489, ~4211, ~4657, ~4779, ~7346) have no business
living in the tool-dispatch module and already have a natural home in `bgate_core/art/`.
Lifting just those is a low-risk first cut that shrinks the file substantially without
touching tool registration. `tools_level.py` shows the pattern already works.

### Also worth doing, smaller
- Block sockets in the test suite (a `conftest.py` autouse fixture that patches
  `socket.socket`, or `pytest-socket`) so finding **F** cannot regress.
- `pytest-timeout` is referenced nowhere but would make the 5-minute suite fail loudly
  instead of hanging in CI.

---

## Bottom line

**No secrets are exposed.** The single PII item is one commit's author email on public `main`,
worth preventing going forward rather than rewriting history over.

**The one critical Dependabot alert is real but not reachable here** (finding **G**), and it
has no patched release to move to. It needs a tracking note, not a scramble.

The security engineering here is genuinely above average for a solo project — the threat model
is honest about its own limits, the DNS-rebinding defense is correct and deliberately
non-optional, path containment is right everywhere it matters, and dependency floors are
maintained as a security control with CI that audits both the floors and the resolved tree.
The findings above were hardening and forward-maintenance, not open holes, and all but
**B** and the commit email are now closed. **G** stays red until upstream ships a Pillow
fix, which is the correct state for a floor audit to be in rather than something to
allowlist away.

Two things still want a human. The commit email needs a `git config` on your own machine
(and GitHub's email-exposure push block), neither of which is reachable from here.
Splitting `server.py` was left alone deliberately: it is a large refactor of the
tool-dispatch surface, and it wants a review rather than an unattended run.
