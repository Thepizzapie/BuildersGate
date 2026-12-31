# Surfaces reference

What each surface does, and how to call it. The [README](../README.md) is the
short version, [design-notes.md](design-notes.md) covers why the choices were
made, and [gotchas.md](gotchas.md) covers what went wrong on the way.

Verified against the source on 2026-08-12.

Two gates run throughout: the project boundary refuses a write into any other
tree (lanes inside it are advisory by default, an out-of-lane write lands and
is reported), and watchdogs kill a wedged run. There is no money gate: Builders
Gate keeps no ledger and holds no budget, and the only balance that exists is
the one `provider_status` reads off your own provider account. Approval is human-only. An agent records a
verdict, it does not sign off.

## The dashboard

```bash
bgate serve [--port 7788]     # from inside a project, or BGATE_ROOT
bgate app  [--port N]         # same dashboard in a desktop window
```

It prints the URL and the project it opened. With no project it shows a
first-run screen that creates one.

Twelve views, grouped in the nav rail:

| Group | View | What it is |
|---|---|---|
| Command | Overview | Live agents, the queue, the build, a play/record panel |
| Command | Agents | Dispatch work to a seat, then watch and steer it live. A run spawns on a captured git base commit, so its work reads as per-file diffs and undoes with a scoped revert. The revert is refused if anything it touched changed since, unless you look at the diff and insist |
| Command | Settings | Every switch from one registry: dispatch, approval gate, follow-up, notifications, limits, console. Each row says whether the value is default, stored, or overridden by an environment variable. A switch that widens a safety guard (`dispatch.allow_dirty`) asks before it is turned off and records that it was |
| Build | Studio | Node editors over the existing endpoints: workflow graphs and a Godot-style game workspace. Steps queue seat work, consistency nodes carry a measured score, and a `gate` node stops the run until a human approves or rejects |
| Build | Seat workspaces | One workspace per seat. Art's shows every candidate revision beside the reference it was drawn against, two frames stacked with an opacity slider, a `difference` blend, a palette delta, batch approve-reject over a selection, and a dispatch button for an independent QA reviewer |
| Build | Playtests | Recorded sessions: video, transcript, telemetry, the director's triage, editable repro steps, and a bug report exported as markdown or as a zip with linked frames |
| Edit | Sprite editor | Direct sprite painting and frame work, full-stage |
| Edit | Audio lab | Direct audio editing, full-stage |
| Edit | 3D viewer | Inspect delivered meshes |
| Library | Assets | Immutable revisions grouped by logical asset, with an integrity audit |
| Library | Atlas | Every screen wired to every asset it uses, derived live from scenes, scripts and SpriteFrames. Click a node to file work against it. Four modes: the map, a wiring graph, a scene builder, and a code editor that lists everything a scene reaches (its resources, plus one hop through what its scripts `preload`), edits them in place, and plays the rebuilt web build in the same pane |
| Library | World bible | A write surface: pillars, core loop, constraints and references, editable in place and drag-ordered within their kind, plus the lore graph. Every narrative write runs `canon_check` first. A conflict is a 409 carrying its flags, and only a human may override it |

Brainstorm is not a rail view. It is the second mode on the console composer,
beside `dispatch`: the conversation files nothing, and Deploy shows the plan and
the agents it would dispatch before anything is queued.

Saves in the Atlas code editor are refused if the file changed on disk since the
tab opened, and refused again if a seat holds a lock on it. The previous bytes
land under `.bgate_out/edits/` either way.

The header carries a bell fed by the event table the follow-up router drives
(`src/bgate_core/store/events.py`). It reaches you only while the page is open. `bgate app`
puts the count in the window title, and one optional https webhook is the only
channel that leaves the machine.

The cockpit owns user-facing mutations: queue and dispatch, recording, feedback
disposition, bible authoring, artifact approval. Production mutations stay MCP
tools attributable to a seat. The dashboard identifies an agent session by
`BGATE_ACTOR` and refuses it the bible, the scope filing, provider keys, the
revert, a workflow gate, and promoting a candidate to the build.

127.0.0.1 is not a security boundary: any page in your browser can POST to
localhost. Every mutation must be same-origin and carry a per-project bearer
token from `.bgate/ui-token`, which is gitignored and 0600. The page is served
with the token injected and `fetch` wrapped to send it same-origin only.
`BGATE_NO_AUTH=1` opts out for a scripted run. See
[SECURITY.md](../.github/SECURITY.md).

No CDN, and no build step for anyone installing a wheel or the `.exe`. The
dashboard's source is `frontend/`, `frontend/public/` for the classic pages,
stylesheet and modules, `frontend/src/` for the React parts, and `npm run
build` in that directory writes `src/bgate_ui/static/`: `public/` copied in
verbatim, plus the React bundle under `dist/`. Only `dist/` is committed
(`.gitignore` keeps the rest out, because it is a copy of `public/`). A source
checkout needs no node either: `bgate serve` copies `public/` into `static/`
at startup when `index.html` is missing. Building a wheel or the `.exe` from a
checkout does need `npm run build` first, so the wheel carries the whole
tree, `ci.yml`'s `wheel-smoke` job and `release-exe.yml` both run it before
packaging. `src/bgate_ui/static/` is build output: editing it is editing a
file the next build overwrites.

The floor's paintings (`/static/img/floor`, ~8MB) are not in `frontend/` at all. They are a separate package,
`builders-gate-floor-assets`, with its source in `packaging/floor-assets/`;
`pip install "builders-gate[floor]"` (or `pip install -e packaging/floor-assets`
from a checkout) installs it and the server mounts it. Without it the floor
draws its procedural fallback.

`/static/floor-overlay.html` is that floor on its own with a transparent
background, live from the board: add it to OBS as a browser source and the
agents walk around over the game.

## Seats

Nine stable identities: director, narrative, gameplay, level, tech, art, audio,
cinematic, qa. A seat is an identity a working agent adopts, not a spawned
process. There is no per-task registration.

| Tool | Does |
|---|---|
| `seat_list()` | This project's seat table |
| `seat_brief(role)` | Mission, lanes, bible with the scope cut applied, canon entities, promoted feedback routed to that seat, locks, notes |
| `seat_can_write(role, path)` | The write oracle: two gates, both must pass |
| `seat_post_note(role, body, topic)` / `seat_notes(...)` | The blackboard between seats |
| `seat_configure(role, ...)` | Per-project lane and mission overrides, or disable a seat |
| `handoff_note(kind, text)` / `handoff_read(...)` | Cross-run handoff records |

`seat_can_write` is what the PreToolUse hook asks. The path must be inside the
seat's lanes and not locked by another seat. Being in-lane does not excuse
stomping art's locked `.blend`, so lanes and locks are separate gates. Unknown
or disabled seats fail closed.

## Asset locking

Binary files do not merge. Two agents editing one `.blend` loses someone's work.

```text
asset_lock(path, seat)      # claim BEFORE editing; a held lock errors, not queues
   …edit…
asset_release(path, seat)   # frees it and records the new content hash
asset_verify()              # audits everything and names silent clobbers
asset_status(kind, locked_only)   # what is tracked and who holds it
asset_track(path)           # register a file the pipeline did not produce
```

`asset_verify` is the drift detector. A changed hash with no lock held means
someone stomped the file outside the discipline, and it is named rather than
absorbed. Locked files are expected to differ and are not drift.

`godot_import_asset` auto-registers what it lands. Locks are advisory at this
layer; enforcement is the PreToolUse hook described in [setup.md](setup.md).
Verify makes violations visible without it.

**Delivered is not integrated.** `asset_verify` also answers the three questions
a presence check cannot: `dangling` (a reference to a file that is not there),
`delivered_but_unwired` (the artifact ledger says a seat produced it and nothing
consumes it, named with the item that paid for it), and `freshness` (whether the
engine is serving the bytes on disk or an older import). The release gate now
runs it and refuses on those findings; it used to be a tool nobody called.
Where a project builds resource paths at run time, `dynamic_load_sites` is
non-zero and an unwired asset is reported as a **candidate**, not a verdict, no
static scan follows a path built at run time.

## The release gate

`greenlight_status(section='presentation')` reconciles five sections, and a
release candidate cannot close around any of them (`webbuild` calls
`release_guard`; there is no waiver for this gate).

```text
default_scene  godot_evidence with NO scene argument, then an assertion about
               what is IN the frame (evidence_assert)
assets         asset_verify: dangling, delivered_but_unwired, stale imports
rooms          a full-room composition review per playable room
scale          every delivered asset measured BY A TOOL COMPETENT FOR THIS
               PROJECT'S DIMENSION
audio          cues heard in a gameplay capture, not file metrics
```

Every row carries the tool that produced it, its inputs, and the measurement
behind it. Rows come in four kinds and the distinction is about *who acts*:

| kind | means | who clears it |
|---|---|---|
| `blocking` | ordinary work, and it names a runnable action | whoever owns the path |
| `judgement` | a person has to look. Correct, not a defect | a human, or the QA seat |
| `unfinished` | nobody has done it yet | backlog |
| `impossible` | **no valid action clears it, a harness bug** | fix the tool, then supersede the row |

The gate audits its own rows for satisfiability before it refuses anything. A
row no correct action can clear is worse than no row: it teaches operators to
route around the gate.

**Retracting a false finding.** `greenlight_supersede(finding_id, why, ...)`
withdraws a row a later, authoritative measurement has disproved. The retraction
is itself recorded: the finding stops blocking and stays readable, carrying what
replaced it, with what tool, and why. Fixing the tool is not enough on its own -
the bad finding is already in the ledger.
`greenlight_status(section='findings')` lists them with ids.

## The Blender to Godot round trip

An agent models in Blender, exports glTF, and the asset lands usable in Godot,
verified in the engine rather than on disk.

```text
blender_export_gltf(out_path, blend_file=None, script="…")   # modifiers APPLIED
godot_import_asset(godot_project, src_path, dest_rel="assets")
   → engine_view: {total_tris, meshes:[{tris, has_uv, material, aabb}]}
```

`godot_import_asset` does not trust the file. It loads the resource inside a
real headless Godot and reports the mesh the engine built. A `.glb` that imports
with zero surfaces is a silent failure, and comparing tri counts on both ends
catches it. Measured: a beveled shard came out 106 tris on both sides, UVs and
material intact, which only happens because export applies modifiers. Blender
defaults that off.

`blender_export_gltf` also returns game-readiness issues:

- no UVs, so it cannot be textured
- n-gons, which triangulate unpredictably per exporter
- unapplied or non-uniform scale, which shears children

This leg is not covered by CI. See the README status section.

## Proving a character can be animated

`blender_rig` answers one question, were weights written, with the unweighted
vertex count. Two more tools finish the sentence.

```text
blender_rig(model, out_path, kind="humanoid", symmetrize="auto")
   → audit.shells        connected components. A real generation arrived as 940;
                         heat will not cross the gaps and loose islands weight to
                         whatever bone is nearest.
   → audit.symmetry      how far the body is from its own mirror image, as a
                         fraction of its height. Also the gate on the next line.
   → symmetrised         skin weights averaged across the centre plane, only when
                         the audit says the two sides match. Heat fails
                         differently on each side: one clean elbow and one bound
                         to the ribs is the normal outcome.

blender_flex(model, out_dir="", stem="flex")
   → volume_ratio     posed over rest. A good bind costs 2-6% on a 115° elbow.
   → worst_pinch      the joint that lost the most cross-section. 1.0 is rigid,
                      0.6 is a visible waist, under 0.4 is a straw.
   → new_self_pairs   faces that intersect in this pose and did not at rest. The
                      increase, not the count: a generated mesh arrives with
                      overlapping shells and the absolute number is noise.
   → render           a PNG per pose. Look at them.
```

`blender_flex` refuses to pass an inert rig: no armature modifier, no vertex
groups, or no vertex that moves. The first run of this gate passed a model where
nothing was bound at all, with six green poses and zero issues, because nothing
that cannot move can pinch.

Then ask the engine whether the rig is a humanoid it can retarget onto:

```text
godot_retarget_check(godot_project, res_path="res://assets/hero.glb",
                     bone_map_res="res://hero_bonemap.tres")
   → missing / extra     coverage against SkeletonProfileHumanoid, by exact name
   → chain[].propagates  rotating a shoulder moves the hand
   → clip.drives         a profile-authored rotation track turns the bone
   → retargetable        the verdict
```

The chain check is the one nothing else catches. A `.glb` can carry 23
correctly-named bones in a flat hierarchy: `blender_rig` reports 0 unweighted,
`godot_deliver_asset` photographs it happily, and the character can be animated
by nothing except a clip authored for it alone.

Related mesh gates: `blender_weights`, `blender_silhouette`,
`blender_template_deviation`, `animation_curves`, `blender_turnaround`.

## Four legs

`blender_rig(kind="quadruped")` measures leg columns, spine line, neck and
tail off the mesh and builds `QUADRUPED_BONES` on them; `blender_animate`
reads the front legs off the bones and switches to the four-legged gaits
(walk, trot, gallop, plus sit / alert / pounce and keyed clips). Same proof
sheets, same support gate, `animation_contacts(feet=[...Foot])` for the paws.

## Putting clips on it

`blender_animate` is the step after the rig proves out. It authors clips ON
the rig it is given - forward, left and leg length measured off the bones,
feet solved by IK, spine bending cumulatively, arms counter-swinging - and
renders a proof sheet per clip that comes back as images.

```text
blender_animate(model="out/hero_rigged.glb", out_path="out/hero_anim.glb")
   → clips[]           idle, walk, run, crouch_idle, pickup, look_around by
                       default; kinds also sneak, wave, hit, jump, and "keyed"
                       for a clip authored in character terms (lean, hips_up,
                       reach_r, ...) - never a bone rotation. Or a LIBRARY
                       clip, {"clip": "Walk_Loop", "name": "walk"}: animator-
                       keyed CC0 motion retargeted onto the rig. Prefer it
                       where the pack has the motion.
   → sheets[]          one PNG per clip: side row over three-quarter row. LOOK.
   → support           foot contact off the exported file, per clip, judged
                       against what the clip was meant to be
   → facing            whether the skin's toes agree with the skeleton's foot
                       bones about forward. `refused` True is this gate; pass
                       facing="repair" to re-aim the foot bones to the skin
   → strays            unbound meshes found inside the rig, dropped
```

## Putting it in the game

`godot_character_wire` is the step nothing did: it writes
`scenes/characters/<name>.tscn` (body + model + fitted capsule + an
AnimationTree running `scripts/character_animator.gd`), resolves the clips
to idle / walk / run / jump / fall / land / actions by name, forces the
locomotion clips to loop, and PROVES the state machine in the engine.

```text
godot_character_wire(godot_project="game", glb="out/hero_anim.glb")
   → scene              res://scenes/characters/hero_anim.tscn
   → resolved           {locomotion: [idle, walk, run], jump, fall, land, actions}
   → probe.steps        the state reached after stop / walk / run / jump /
                        fall / touchdown / one action - read it
   → warnings           roles with no clip; clips forced to loop
   → probe.ik           each foot's distance from the ramp under it
```

`godot_clip_retarget` puts a whole pack on the character through Godot's
own retarget (BoneMaps, silhouette fix, saved AnimationLibrary, every clip
played back as proof; root motion kept), and `godot_clip_capture`
photographs every clip in the real renderer - the sheet a human judges.

```text
godot_clip_retarget(godot_project="game", character_res="res://assets/hero_anim.glb",
                    source="quaternius-ual", clips=["Walk_Loop", "Roll_RM"])
   → library            res://assets/anim/quaternius-ual.res  (+ .res.json)
   → drives / dead      which clips moved the limbs when played
godot_character_wire(..., libraries=["res://assets/anim/quaternius-ual.res"])
godot_clip_capture(godot_project="game", scene="res://scenes/characters/hero.tscn")
   → sheets[]           one PNG per clip, side + two three-quarters. LOOK.
```

Do not hand-write a bpy pose script for a humanoid. It was done once: every
clip walked backwards with its feet planted and every gate green.

The pack is fetched once per machine by the owner, never by a tool:

```text
bgate animlib fetch quaternius-ual   # CC0, commit-pinned, SHA-256 checked
bgate animlib list quaternius-ual    # 46 clips: locomotion, crouch, jump, sit,
                                     # pickup, combat, hits, death, dance, swim
animation_library(pack="quaternius-ual")   # the same list, from a seat
```

## Cutout characters: parts on a skeleton

The other way to animate in 2D. The frame pipeline pays per character per
animation; a cutout character pays once per template.

```text
cutout_templates()                          # slots, bones, clips, parts list
cutout_kit_generate(name="hero", reference="hero_ref")   # ~9 paid parts, assembled
cutout_part_rerun(name="hero", slot="forearm_near", note="bare skin")
cutout_assemble(name="hero", parts={...}, template="biped_v1")   # from loose parts
cutout_status(name="hero")                  # missing parts, stale pivots/reference, origin
cutout_equip(name="hero", slot="weapon", texture=…)   # the grip is in the hand bone
```

You get a Godot scene whose bones are Node2Ds and whose parts are Sprite2Ds,
shipping with idle, walk, run, attack_melee, hurt and death baked onto that
character's rest pose. Equipment is a texture swap on one slot, at author time
or at runtime. The cost is a puppet, not a painting: rigid parts, no mesh
deformation, no squash. For a hero seen in close-up the frame pipeline is
better.

Two contracts to know before authoring one:

- **Feet contact (0, 0), +y up.** The document is in doc space, and the emitter
  is the single place the flip into Godot's +y-down happens.
- **Clips are deltas from the template rest pose**, baked to absolute values at
  emit time. A per-character adjustment therefore survives frame one of every
  clip instead of being erased by it.

## The art providers, and what routes where

Three keys, not interchangeable. See [setup.md](setup.md) for where a key lives
and which layer wins.

| Provider | Catalogue | Anchored (reference) work |
|---|---|---|
| OpenAI `gpt-image` | one model, four quality tiers | edits the references. Refuses multi-pose sheet prompts, see [gotchas.md](gotchas.md) |
| Krea | 14 image models + 5 image-to-3D | models split into **style** models, which follow a look, and **edit** models, which take reference images. Only the second holds a character through a pose change |
| kie.ai | 3 image models, Suno music, Seedance video | the default image model takes no references; `flux-2-pro-edit` (a list) and `qwen-edit` (one) do, over a hosted URL `kie.upload_file` mints from a local file, expiring in three days. No 3D |

**Character work is routed, not defaulted.** `providers.provider_for(task_kind)`
sends the character kinds (`sprite`, `sheet`, `animation`, `anchor`, `portrait`)
to Krea and `nano-banana-2` whenever `KREA_API_KEY` is set, ahead of the general
`openai → krea → kie` order used for everything else. An explicit `provider=`
always wins, including when its key is missing: the caller gets that provider's
own error rather than a silent substitution it pays for.

Measured 2026-08-10, one pinned character, identical prompt and reference, a
16-frame NE/SE walk sheet, through every reference-capable model on both
providers:

| Model | Verdict |
|---|---|
| `nano-banana-2` ($0.06) | **won.** Eight frames a row, correct back and front rows, clean key |
| `flux-kontext`, `seedream-5-lite`, `gpt-image`, `krea-2-medium` | clean |
| `flux-1-dev` ($0.007) | clean, and the cheapest that passed |
| `krea-2-large` (the old default) | **failed** the alpha audit at 14% hollow interior, and drew near-identical frames with no direction change |
| `nano-banana-pro`, `z-image` | failed: background bleed |
| `ideogram-3` | rejects 1536x1024 outright |

Why a style reference loses is in `src/bgate_adapters/krea.py` and in
[sprite-animation-research.md](sprite-animation-research.md): asked for four back
views out of eight, `krea-2-medium` drew a face in seven.

### What a call costs

Krea prices per model and per payload. `krea-2-large` is $0.06 plain, $0.065
with style references attached, $0.07 with a moodboard, so an estimate has to
read the request rather than the model name. Every price in `krea.MODELS` comes
off that model's own API reference.

kie publishes no per-model price. Its quickstart bands (images "typically 10-50
credits", video "100-500") are per call, so they under-count a long shot.
Measured on one invoice: a 5-second `seedance-2` shot consumed 205 credits, and
$1.025 of account spend gives $0.005 per credit, about 41 credits or $0.205 per
second of video. That is one account, so the shipped estimate
(`kie.VIDEO_CREDITS`) still spreads the band's ceiling across the model's 4-15s
range at 33.3 credits/second, under-quoting a long sequence by roughly a quarter
against the measured figure. Two environment variables replace both numbers:

```bash
BGATE_KIE_USD_PER_CREDIT=0.005                              # your account's rate
BGATE_KIE_VIDEO_CREDITS='{"seedance-2":{"per_second":41}}'  # what invoices say
```

A model with no rate yields `known: false` and no number rather than zero. A
fabricated figure reads as "free", not "unpriced". kie reports
`creditsConsumed` on the finished record, so with the rate set a finished call
reports exact dollars.

**Known gap:** `imagegen.IMAGE_PRICE_USD` prices gpt-image by quality tier only
and ignores size, although gpt-image-1's published price moves with resolution.
A 1024x1536 generation is quoted as a 1024x1024 one. No corrected numbers have
been measured, so none are stated here.

## Local generation, no API key

Both the 2D and 3D paths can run on the user's own GPU through one ComfyUI on
loopback. Nothing here imports torch, ships a model, or downloads one. The
workflow graph is the user's own export and the licence is the declared model's.

```text
image_status()                       # both legs: hosted key, and the local server
local_status()                       # the local server in detail
bgate doctor                         # local_image row, optional like ffmpeg
image_generate(..., provider="local")
blender_generate(image, out_path, parts=True)   # part-aware image-to-3D
```

`parts=True` is the better request for a character: a monolithic generation
gives one blob and bone heat has to guess where the arm stops. A part-aware
graph returns head, torso, arms and legs as separate meshes with a `combine`
list ready for `blender_combine`. A run that comes back with one mesh is flagged
rather than reported as a success.

| Environment variable | Sets |
|---|---|
| `BGATE_COMFY_URL` | The ComfyUI base URL |
| `BGATE_COMFY_T2I_WORKFLOW` | Text-to-image workflow export |
| `BGATE_COMFY_EDIT_WORKFLOW` | Reference-edit workflow export |
| `BGATE_COMFY_WORKFLOW` | Single-mesh image-to-3D workflow export |
| `BGATE_COMFY_PARTS_WORKFLOW` | Part-aware image-to-3D workflow, one file per part |
| `BGATE_LOCAL_IMAGE_MODEL` | The declared model, a licence statement |

## Templates

```bash
bgate init emberfall --kind 2d                # or 3d; --engine web for vite + TypeScript
godot_scaffold(name="Emberfall", kind="2d")   # the same slice, from an agent
engine_scaffold(name="Emberfall", kind="2d")  # whichever engine the project records
godot_check_project(godot_project)            # import + validate headless
engine_check()                                # the same question, engine-neutral
```

Templates live at `src/templates/<engine>/<kind>`. All four are runnable
slices: a player, ground, something to jump onto, and the telemetry wired
(the BGate autoloads for Godot; `src/bgate/telemetry.ts` for web, which
reports through the dashboard's `/api/playtest` routes via the vite proxy).

A web project's seats get lanes in its own layout (`src/**`, `public/**`,
`index.html`, the config files), `playtest_start` launches the dev server
and a browser tab, the Tests tab runs vitest, and the asset scan reads
`.ts` and `.html` for references.

A Unity project is either scaffolded or adopted. `bgate init --engine unity`
has the editor create the project (`-createProject`) and builds
`Assets/Scenes/Main.unity` from code, so no hand-written scene YAML ships.
`bgate adopt` records `engine=unity` on an existing one, stamps a Unity
briefing, and `unity_install_scripts` puts the telemetry MonoBehaviour and the
editor capture script under `Assets/BGate/`. `engine_check` is a batchmode
compile, `unity_test_run` the Test Framework scored into the shared history,
`engine_screenshot` an editor-rendered still of the scene, and `playtest_start`
opens the editor with `BGATE_TELEMETRY` set so pressing Play records. Lanes
land on `Assets/Scripts`, `Assets/Art`, `Assets/Tests` and so on, and the
asset scan follows `.meta` GUIDs instead of filenames.

The 2D slice is a side-on platformer reading exactly three actions: `move_left`
(A or left arrow), `move_right` (D or right arrow), `jump` (Space). Anything
else you see advertised is not in the template. Its feel tunables (`gravity`,
`fall_multiplier`, `coyote_time`) are exported and emitted on every jump and
land, so the first playtest already produces the join that makes "the jump feels
floaty" actionable.

**F1 opens a live tuning overlay** over the running game. Every `@export` the
current scene exposes gets a control bound to the live node, and moving a slider
moves the game. There is no apply button. Values persist to
`.bgate/tunables.json` and are re-applied at boot, the same file the iteration
snapshot reads as `overrides`. A release export is inert: no input hook, no file
access, no overlay.

`BGATE_AUTOQUIT=<seconds>` runs a build unattended for headless smoke tests and
CI. Without `BGATE_TELEMETRY` set, the autoload is inert and opening the game
normally writes nothing.

## Kits

```bash
kit_list()                                    # the shelf, with what is already in this game
kit_install(name="topdown_controller")        # scripts in, actions bound, engine compiles it
kit_remove(name="topdown_controller")         # back out; refuses a file you edited
bgate kit list | install NAME | remove NAME   # the same, from the shell
```

A kit is a system a project takes one at a time: a manifest and scripts under
`src/templates/kits/godot/<name>/`. Eight ship:

| Kit | Dimension | What it is |
|---|---|---|
| `topdown_controller` | 2D | Four-way (or eight-way) CharacterBody2D that remembers its facing and drives an optional AnimatedSprite2D |
| `platformer_controller` | 2D | The 2D template's player: coyote time, jump buffer, fall multiplier, jump/land telemetry |
| `interaction_2d` | 2D | Area2D interactables, a player probe that focuses the nearest, a bobbing pickup that fills an inventory |
| `third_person_controller` | 3D | Camera-relative body that turns to face travel, sprint, interaction probe, plus the SpringArm3D rig |
| `vehicle_controller` | 3D | The arcade car, plus the chase camera |
| `interaction_3d` | 3D | Area3D interactables, pickups and trigger volumes |
| `inventory` | any | Stackable string-id slots with a capacity; every mutation returns what did not fit |
| `health` | any | Hit points with an invulnerability window; `died` is a signal, never a `queue_free` |

The manifest declares what the kit needs (input actions with default keys,
autoloads, other kits) and what it provides (signals, exports, groups). Install
copies the scripts into `scripts/`, **never overwriting**: a file already there
is reported with whether it matches, and `force=True` is the only way past
that (a timestamped `.bak` is kept). Missing input actions are appended to
`project.godot` with the manifest's keys; an action that exists is never
rebound. Then every installed script is loaded inside the running project and
the result says whether the engine compiled it, because `--import` does not
compile a script nothing references, and a freshly installed kit is exactly
that.

The kits that reuse a template script (`interaction_3d`, `third_person_controller`)
point at the scaffold's own file (`template:godot/3d/scripts/interactable.gd`),
so the scaffold and the kit cannot drift. `godot_character_wire` installs the
third-person controller the same way.

`.bgate/kits.json` records what was installed and each file's hash, which is
how `kit_list` tells `installed` from `modified` (edited here since) from
`stale` (the kit changed upstream), and how `kit_remove` knows to refuse a
file you edited. Kits are GDScript, so they register for Godot projects only.

## The asset library

```bash
library_search(query="paladin")                        # before generating: what the machine already has
library_publish(paths=["assets/characters"], tags=["hero"], collection="paladin")
library_import(ids=["c7e337593980"], dest="assets/library")
bgate library list | search TEXT | publish PATH... | import ID... | forget ID | migrate
```

With a studio set (`bgate studio init DIR`), the store one game publishes to
and the next imports from is `<studio>/shared/assets`. Without one it is
`~/.bgate/library` (`BGATE_HOME` moves it), machine-wide and in no
repository, the same shape as the key store and `animlib`: the asset follows
the person, not the game. `bgate library migrate` copies `~/.bgate/library`
into the studio store, merges entries it already holds, and deletes nothing. `blobs/<sha256><ext>` holds the bytes once however many entries share
them; `index.json` holds each entry's name, kind, tags, collection, size, image
dimensions, and the project and path it came from.

Publish takes files or directories inside the project (a directory publishes
every image, audio, model, resource, scene and script under it, never an
`.import`). A sheet's `.rig.json` sidecar rides with it and comes back on
import. Import lands under `dest` in the engine project, refuses to overwrite
a file that differs, tracks each landed file under its content hash so
`asset_verify` covers it from birth, and returns its `res://` path.

Deleting is `bgate library forget`, a CLI command and deliberately not a tool:
a store every project on the machine shares must not be emptiable by an
agent. The dashboard's Library view still shows this project's own assets;
the shared library has no pane yet.

## The studio

```bash
bgate studio init D:/studio            # lay out the folder and remember it
bgate studio adopt ./emberfall         # index a project where it is
bgate studio adopt ./emberfall --move  # copy it into games/, check, repoint
bgate studio status [--json]
```

A studio is one folder for every game and what they share:

```
<studio>/games/<name>/                               projects made or adopted here
<studio>/shared/modules/<engine>/<name>/<version>/   reusable modules
<studio>/shared/assets/                              the shared asset store
<studio>/studio.json                                 index: games, modules
```

`bgate studio init` writes the folder to `~/.bgate/studio-dir.json`;
`BGATE_STUDIO` overrides it. A folder without `studio.json` is not a studio,
so a typo in the variable cannot make an arbitrary directory the place new
games go. Once a studio is set, `bgate init` creates new games under
`games/` unless `--dir` says otherwise. With none set, nothing changes.

`adopt --move` copies the project, compares the copy file for file, and only
then points the registry (and the active project, if it was this one) at the
copy. It never deletes the original; it prints the path for you to remove.
Games inside the studio are indexed by relative path, so the whole folder can
be moved. `project_status` and the session-start block name the studio.

## Level generation

`level_plan` lays out a level and shows it as ASCII. `level_generate` does the
same and writes it into a scene as `TileMapLayer` nodes.

```bash
level_plan(width=48, height=32, seed=3)              # look at `ascii`, change seed
level_generate(godot_project, scene="scenes/level.tscn",
               tileset="tiles/dungeon.tres", seed=3, create=True)
```

The layout is BSP: cut the map in two until a piece holds one room, put a room
in each piece, then join the two halves of every cut on the way back up. The
join builds a spanning tree, so every room is reachable from every other by
construction. The result reports `connected`, checked with a flood fill.

For a 3D game the same plan feeds `blockout_generate(from_plan=<that result>,
cell_m=1.5)`, or you write the rooms in metres yourself:

```bash
blockout_generate(godot_project, spec={
  "out_scene": "res://scenes/blockout/house.tscn",
  "player": {"height": 1.8, "radius": 0.4}, "auto_doors": True,
  "rooms": [{"name": "Kitchen", "x": 0, "z": 0, "w": 6, "d": 5,
             "props": [{"name": "Counter", "x": 0, "z": 0, "w": 4, "h": 0.92, "d": 0.6}]},
            {"name": "Hall", "kind": "corridor", "x": 6, "z": 1.5, "w": 4, "d": 1.6},
            {"name": "Lounge", "x": 10, "z": 0, "w": 7, "d": 6}],
  "spawn": {"room": "Kitchen"}, "goals": [{"name": "Exit", "room": "Lounge"}]})
```

The scene is node-shaped (one wall per shared edge, doors with lintels, props
that rest on the floor by construction, a baked `NavigationRegion3D`, `Goals`
volumes for `traversal_prove`) and the report is the point: walkable floor per
room after the props, door and corridor widths against the agent, and a real
navmesh path from the spawn to every room. `report.ok` false names the fix.

Which sprite goes in each cell is a neighbour bitmask, the same job Godot's
terrain sets do in the editor. Builders Gate writes `tile_map_data` directly and
never opens the editor. `wall_layout` says how the sheet is arranged:

| layout | mask | tiles | for |
|---|---|---|---|
| `blob47` | 8-bit, sides + corners | 47 | walls with proper inside corners |
| `grid16` | 4-bit, sides only | 16 | wall one cell thick |
| `solid` | none | 1 | floors, and sheets with no variants |
| `none` | none | none | floor layer only |

**The row-major-ascending-mask order is this tool's convention, not a standard.**
A sheet from Tilesetter or an asset pack has its own, and a wrong order draws a
complete, confident, wrong-looking level. Look at the first screenshot.

Checked before anything is written: every atlas coordinate the layout will emit
must be a tile the `.tres` defines. A cell pointing at an undefined tile draws
nothing and reports nothing. A 47-blob asked to sit on a 16-tile sheet is
refused with the list.

Re-running replaces the layers it wrote rather than appending, so iterating on
`seed` leaves one `Floor` and one `Walls`. A pre-existing node of that name that
is not a `TileMapLayer` is refused rather than overwritten.

Wave Function Collapse is not used for structure: it gives no global guarantee
of a reachable exit or a room count, and it can fail and need restarting.

## Scene editing

The level generator writes terrain. Everything else in a scene (a prop, a
camera, a script, a texture swap) is node-level surgery on the `.tscn`.
`bgate_core.level.scenewire` does it as text with no engine involved: `load_steps`
accounting, `ext_resource` ids, name uniquing, a dry run on every mutation, and
a timestamped backup on every write.

| Tool | Does |
|---|---|
| `scene_outline` | Read the tree: paths, types, roles, scripts, resources |
| `scene_wire` | Put an asset in as a new node, typed from the file |
| `scene_unwire` | Remove a node, sweeping resources left referenced by nothing |
| `scene_node_add` | Add a plain node (Camera2D, Timer, CanvasLayer) |
| `scene_set_property` | Set or clear one property. This is the move tool |
| `scene_swap_resource` | Point a node at a different file |
| `scene_attach_script` | Attach a `.gd` to a node that exists |
| `scene_rename_node` | Rename, and repair every path that named it |
| `scene_reparent_node` | Move a node and its subtree under a different parent |
| `tscn_export` | The scene as JSON (tile layers, tilesets, node instances), for a port |

```bash
scene_outline(godot_project, scene="scenes/floor.tscn", match="desk")
scene_set_property(godot_project, scene="scenes/floor.tscn",
                   node="Props/Desk_12", key="position", value="Vector2(320, 96)")
```

**Read before you address.** Every mutation names a node by path, and
`scene_outline` is where a path comes from. It filters (`match`, `role`,
`parent`) and truncates loudly: a baked floor plate is fifteen hundred nodes,
and dumping the whole tree buries the task in furniture.

### 3D scenes

Every tool above reads the scene's dimension off its root. In a scene whose
root is a Node3D, `scene_wire` makes a `.png` a Sprite3D, a mesh `.tres` a
MeshInstance3D, and a `.glb`/`.gltf`/`.obj` an instance (Godot imports a
model as a PackedScene, so it is the same line a `.tscn` gets);
`scene_set_property` accepts `Vector3(...)`, `Transform3D(...)`, `Basis`,
`Quaternion` and `AABB` literals; the node palette offers bodies, lights,
CollisionShape3D and Camera3D instead of their 2D siblings.

The Atlas viewport does the same one dimension up. `/api/scene/render`
answers a 3D scene with world matrices and shapes rather than a paint list
(`dimension: "3d"`), and `sceneview3d.js` builds them in three.js: primitive
meshes with Godot's defaults, collision shapes as wire, lights and the
camera as glyphs, `.glb` instances through `/api/model3d/raw`, and ArrayMesh
geometry the editor left inline in the file decoded from its base64
surfaces through `/api/scene/mesh` (positions and indices; both the
compressed and float32 layouts). Orbit, click to select, W/E/R for the
move/rotate/scale gizmo; a drag stages a write in the spelling the node
already uses (`transform =`, or position/rotation/scale) and nothing touches
the file until `apply`. Frames are drawn on demand (only when something
changed) unless `live` is on; `stop` releases the GPU entirely and `start`
rebuilds from the server's cache. Two conventions are pinned by tests because they
were measured wrong: the twelve numbers of a `Transform3D` are the basis
ROWS then the origin, and `rotation` is YXZ euler in radians.

A street of 5,000 nodes and 265 lights is the measured case: the parse is
memoised on the text, the render on the file's mtime, and the viewport lights
eight of the lights and draws the rest as glyphs, because a forward renderer
with 265 point lights compiles a shader that takes the tab down.

**Every write checks the lock.** A scene held by another seat is refused, from
an agent and from the dashboard alike, because the holder may be mid-edit and
about to write its own copy over yours. A seat is never blocked by its own lock.
`force=True` is the deliberate override, and `dry_run=True` is never blocked:
refusing to look at a locked file helps nobody.

**A generated scene is the wrong file to edit.** If a `.tscn` is bake output,
its header says so, and the generator's input is the authority. An edit here
survives until the next bake while the runtime keeps reading the source. Read
the top of the file before moving anything in it.

The dashboard reaches the same functions through `/api/scene/*`, which is what
Atlas drags against.

## Publishing: the arcade

One command turns every game on this machine into a static site anyone can play
in a browser.

```bash
bgate publish                          # -> ./arcade, ready to deploy
bgate publish --dry-run                # what would ship, and what would not
bgate publish --serve [PORT]           # preview exactly as the host serves it
bgate publish --project emberfall      # just this one (repeatable)
bgate publish --rebuild stale|always|never
bgate publish --out <dir> --config <file> --force --json
```

It finds projects through the machine-wide registry (`~/.bgate/projects.json`),
re-exports any game whose Web build is older than its source, and writes:

```text
arcade/index.html                    the grid
arcade/games/<slug>/index.html       title, description, real controls, the embed
arcade/games/<slug>/build/           the Godot Web export, verbatim
arcade/_headers                      COOP/COEP + the compression rules below
arcade/games.json                    machine-readable index of what shipped
```

**Every game gets a page, not just a canvas.** Controls come from the project's
own input map, read by the same reader the dashboard uses, so the keys listed
are the keys bound. A game with no custom actions says so instead of inventing a
scheme.

Per-game copy lives in `<project>/.bgate/site.json` and overrides the store:

```json
{ "title": "Salt Circuit", "tagline": "The loser draws the track.",
  "description": "Two cars, one pencil.\n\nLast place draws the next 200m.",
  "tags": ["racing", "2 players"], "cover": "art/cover.png",
  "credits": "Music placeholder.", "order": 1, "hidden": false }
```

Site-wide settings (title, author, links) come from `arcade.json` in the cwd, or
`--config`. A missing or malformed file degrades to defaults rather than
aborting a build that is otherwise fine.

### The 25 MiB problem, handled

Godot 4's release `index.wasm` is about 38 MiB, and Cloudflare Pages and Workers
reject any asset over 25 MiB, so a naive deploy fails after the upload.

`bgate publish` measures every file against the target host's ceiling and gzips
the ones that break it under their original names, emitting the matching
`Content-Encoding` rules into `_headers`. 37.7 MiB becomes 9.6 MiB and the
browser unwraps it at the transport layer.

| `--host` | Per-file limit | Pre-compress |
|---|---|---|
| `cloudflare` (default) | 25 MiB | yes |
| `netlify` | 25 MiB | yes |
| `github` | 100 MiB | no |
| `itch` | 1000 MiB | no |
| `none` | no limit | no |

A file still over the limit after compression is reported as an error with the
URL and the size, rather than discovered from a failed deploy.

`--serve` reads the generated `_headers` and applies it, so the preview is the
deployment. A plain `python -m http.server` would hand the browser gzip bytes
labelled `application/wasm` and the game would die at the loader.

The shipped Web preset (`src/templates/godot/shared/export_presets.cfg`) exports without
threads. Threaded builds need cross-origin isolation on the host, which free
static hosts and iOS Safari do not reliably give you. `_headers` still sets
COOP/COEP, so flipping `variant/thread_support=true` later is a re-export, not a
hosting migration.

## Playtest mode

Play the game, talk out loud, get an agent-readable brief.

```text
playtest_check    → preflight: ffmpeg, mic SIGNAL, transcriber, target window
playtest_start    → snapshots the iteration; records game + voice
   …play, and say what you like / what needs fixing…
playtest_stop     → transcribes, classifies, aligns, extracts frames
playtest_brief    → what the agents read
playtest_promote  → YOU decide what becomes work
```

Also: `playtest_devices` (list mics), `playtest_list`, `playtest_dismiss`,
`playtest_telemetry_contract`.

**Agents cannot watch video.** The mp4 is for you. The brief is transcript, plus
frames pulled at each remark, plus game telemetry joined on one clock, so "the
jump feels floaty" arrives next to `jump {air_time: 0.94}`. The game emits JSONL
events matching `playtest_telemetry_contract`.

Items land as `new` and stay there until you promote them. Thinking out loud
mid-play is not a decision to build.

Native Godot sessions append telemetry to the session JSONL path. Web builds
loaded inside the cockpit post the same event contract to the active session API
using the `bgate_session` query parameter. The review screen marks sessions with
zero telemetry rather than presenting them as aligned.

Each start records the Git commit and dirty fingerprint, source fingerprint,
exported PCK hash, artifact revision IDs, tunables and overrides, the latest
automated-check result, and the telemetry schema version.
`iteration_record_checks` updates the check snapshot; `iteration_status` returns
the causal history.

## Tool index

232 MCP tools are registered (the count is easy to let rot; tests/mcp/test_seat_briefs.py reads the real surface off the source). The families, so you know what to look for:

| Family | Prefix | Covers |
|---|---|---|
| Project | `project_*`, `bgate_doctor`, `recall` | Create, select, dimension, status, dependency check, search |
| Bible and lore | `bible_*`, `lore_*`, `canon_check` | Pillars, constraints, references, the entity graph, the canon gate |
| Seats and board | `seat_*`, `queue_*`, `board_digest`, `plan_status`, `agent_steer`, `ask_human`, `handoff_*` | Identity, lanes, work items, chains, dependencies, escalation |
| Blender | `blender_*`, `character_generate`, `animation_curves` | Modelling, rigging, weights, flex, texture, turnaround, sprites, image-to-3D |
| Godot | `godot_*`, `evidence_check_ui` | Run, test, scaffold, import, deliver, screenshot, inspect, retarget |
| Scene | `scene_*`, `level_plan`, `level_generate`, `blockout_generate`, `track_generate` | Node surgery and level layout (2D tiles, 3D rooms, circuits) |
| 3D gates | `godot_scene_audit`, `godot_export_verify` | Boot scene, shared sub_resources, support, headroom, colliders; editor-vs-pck diff |
| Live Blender | `blender_live_status`, `blender_live_run`, `blender_live_view`, `blender_live_export`, `blender_live_reset` | The same kit inside a Blender that stays open (Blender Lab MCP extension): persistent scene, the human's viewport, no relaunch |
| 3D forms | `blender_hull`, `blender_skin`, `blender_blob`, `blender_tube`, `blender_rock` | The smooth shape built FIRST: a body from its silhouettes, a creature from a stick figure, merged blobs, swept tubes, seeded boulders |
| 3D surfaces | `blender_fuse`, `blender_shade`, `blender_lathe`, `blender_loft`, `blender_material`, `blender_bake`, `blender_decal`, `blender_tree`, `blender_scatter`, `blender_look_audit` | Continuous forms instead of tacked shells; material presets baked to real maps; conformed decals; trees and scatter; the tacked-together audit |
| Images | `image_*`, `sprite_*`, `item_*`, `vfx_animate`, `ref_*`, `profile_*`, `consistency_check`, `art_qa_verdict`, `art_tournament_*` | Generation, sprite sheets, items, references, consistency, art review |
| Cutout | `cutout_*` | 2D part-on-skeleton characters |
| Audio | `voice_*`, `sfx_*`, `music_*`, `dialogue_*` | Speech, sound effects, music generation and selection, dialogue trees |
| Cinematic | `cinematic_*`, `storyboard_*`, `kie_video_generate` | Shot planning, generation, assembly, delivery, boards |
| Assets | `asset_*`, `pending_decisions` | Locks, tracking, integrity audit |
| Kits | `kit_*` | Reusable systems (controllers, inventory, health, interaction) installed one at a time, never overwriting |
| Library | `library_*` | The machine-wide asset library: publish from one game, search and import into the next |
| Playtest | `playtest_*`, `iteration_*`, `causal_*` | Recording, briefs, promotion, iteration snapshots |
| Brainstorm | `brainstorm_*` | Sessions, synthesis, deploy to the board |
| Local | `image_status`, `local_status`, `kie_status` | Which providers and local servers are reachable |

## Repository layout

```text
src/              every importable package, and the data tree that must sit
                  beside them in site-packages:
  bgate_cli/      the `bgate` console script: init, adopt, use, projects,
                  serve, app, publish, doctor, key, panic, hook-*, un-adopt
  bgate_core/     ten subpackages, one per craft, and nothing at the top level:
                  store/    db, project, settings, assets, artifacts, events
                  board/    seats, queue, workflows, runlimits, gates, gitwork
                  design/   bible, lore, canon, decisions, greenlight, brainstorm
                  runtime/  providers, doctor, external binaries, proc
                  art/      chroma, sprites, tiles, items, props, styles
                  three_d/  cutout rigs, mesh sidecars, the scale contract
                  audio/    music, sfx, audiolab, loudness
                  cine/     cinematic, storyboard, the cut and its check
                  level/    levelgen, traversal, scenes, controls
                  qa/       playtest, feedback, chat feedback
  bgate_mcp/      FastMCP server (stdio), 251 registered tools
  bgate_adapters/ blender, godot, imagegen, krea, kie, localgen, sprites,
                  recorder, transcribe
  bgate_ui/       dashboard backend: app.py and api.py at the top, then
                  routes/ (one auto-registered module per endpoint group),
                  agents/ (dispatch, runners, follow-up, the QA gate),
                  pumps/ (the background loops), window/ (`bgate app`), and
                  static/, which is the built front end and is generated
  bgate_site/     `bgate publish`: the static arcade + its theme/
  templates/      Godot project skeletons (2d, 3d, cutout, humanoid, shared)
frontend/         the front end's only source: public/ (the classic page,
                  app.css and its modules) and src/ (the React shell)
packaging/        the PyInstaller spec, the installer script, the icons
scripts/          one-off and repeatable generators (the dashboard's floor art,
                  the Pulsiron panel CLI, the build-dependency lock)
docs/             onboarding, findings from real production runs, the audits,
                  and engine/, a design proposal that ships nothing
tests/            grouped to mirror the packages above (store/, board/, art/,
                  ui/, adapters/, mcp/, packaging/, ...)
```
