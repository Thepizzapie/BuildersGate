"""Headless Blender adapter, the agent's eyes on its own geometry.

An agent writes a bpy script, this runs it in ``blender --background``, and hands
back tri counts, UV warnings, materials, and optionally a render. That return
trip is the whole point: bpy is an unforgiving generation target, and an agent
that cannot see what it made will confidently produce nothing.

Blender is discovered from BGATE_BLENDER, then PATH, then the usual install dirs.
"""
from __future__ import annotations

import inspect as _inspect
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from glob import glob
from pathlib import Path
from typing import Any, Optional, Sequence

from . import _blender_kit as _kit

# Windows: keep every subprocess from flashing a console window.
_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0

# Every Blender launch MUST go through this.
#
# stdin=DEVNULL is load-bearing, not hygiene. When the MCP server runs over
# stdio, its stdin IS the client's protocol channel. A child that inherits it
# blocks reading a stream meant for the server, Blender then sits at ~0% CPU
# forever, which reads as "slow render" and gets misdiagnosed as a GPU stall.
# It can also steal bytes off the wire and corrupt the session.
#
# Symptom to remember: works standalone (stdin is a terminal), hangs under the
# server (stdin is a pipe nobody will ever write to).
def _spawn(cmd: list[str], timeout: int) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        stdin=subprocess.DEVNULL,
        creationflags=_NO_WINDOW,
    )

RUNNER = Path(__file__).with_name("_blender_runner.py")

# EEVEE HAS TWO IDENTIFIERS AND WHICH ONE IS REAL DEPENDS ON THE BINARY.
# 4.2 shipped the rewrite as BLENDER_EEVEE_NEXT; 5.x dropped the legacy engine
# and took the plain BLENDER_EEVEE name back. Both spellings are accepted here
# and the choice between them is made INSIDE Blender, by _bg_engine below,
# against the enum that install actually offers, a version number parsed out
# here would be one more thing to get wrong on the next rename.
EEVEE = "BLENDER_EEVEE_NEXT"          # canonical spelling for this codebase
EEVEE_ALIASES = ("BLENDER_EEVEE_NEXT", "BLENDER_EEVEE")

ENGINES = ("BLENDER_WORKBENCH", *EEVEE_ALIASES, "CYCLES")
DEFAULT_ENGINE = "BLENDER_WORKBENCH"  # fast, GPU-optional, a preview, not a beauty pass

# Set scene.render.engine to `name`, trying EEVEE's other spelling before
# giving up. Injected into every script this adapter runs in Blender, because
# the three places that assign the engine are in three different files and two
# of them had no fallback at all: on 5.x they raised TypeError mid-render.
# Returns the identifier that took, which is what callers report.
ENGINE_SHIM = '''
def _bg_engine(scene, name):
    import bpy
    tried, aliases = [], {"BLENDER_EEVEE_NEXT": "BLENDER_EEVEE",
                          "BLENDER_EEVEE": "BLENDER_EEVEE_NEXT"}
    for candidate in (name, aliases.get(name)):
        if not candidate or candidate in tried:
            continue
        tried.append(candidate)
        try:
            scene.render.engine = candidate
            return candidate
        except TypeError:
            continue
    scene.render.engine = "BLENDER_WORKBENCH"
    return "BLENDER_WORKBENCH"
'''

# Measured on this machine (Blender 4.5, Windows): the FIRST EEVEE render after a
# cold boot blew past a 240s timeout; every run after it took 1-12s, and the same
# script that timed out later ran in 1.4s. Clearing Blender's own gl-shader-cache
# did NOT bring the stall back, so the warmup is below Blender, GPU driver shader
# cache or the OS first-loading its GPU DLLs. Cause unconfirmed; the cost is real.
#
# So: warmup() pays it once on purpose, and the first GPU-engine call gets a
# generous timeout. Never let an agent's first render be the one that eats this.
COLD_START_TIMEOUT = 420
GPU_ENGINES = (*EEVEE_ALIASES, "CYCLES")

_warmed: set[str] = set()

# EEVEE_NEXT, the engine warmup() defaults to and the one every GPU path in
# this adapter names, landed in Blender 4.2 and does not exist before it, so a
# 4.1 install is not "old", it is unusable here. bgate_core.runtime.doctor declares the
# same floor in MIN_REQUIRED; the two must stay equal or the health check and
# the adapter will disagree about the same binary.
MIN_VERSION = (4, 2)

_SEARCH_GLOBS = (
    r"C:\Program Files\Blender Foundation\Blender *\blender.exe",
    r"C:\Program Files (x86)\Blender Foundation\Blender *\blender.exe",
    "/Applications/Blender.app/Contents/MacOS/Blender",
    "/usr/bin/blender",
    "/usr/local/bin/blender",
    "/snap/bin/blender",
)


class BlenderNotFound(RuntimeError):
    pass


# Blender's Windows layout puts the version in a directory name
# ("C:\Program Files\Blender Foundation\Blender 4.5\blender.exe"), and the Linux
# packages sometimes do too ("/opt/blender-4.5.1/blender").
_DIR_VERSION = re.compile(r"blender[ _\-]*(\d+)\.(\d+)(?:\.(\d+))?", re.I)


def _path_version(path: str) -> tuple[int, ...]:
    """Version read out of the install PATH, or () when it carries none.

    From the name, never from `blender --version`: discovery is called by health
    polls and pytest skipifs, and spawning a process per candidate just to rank
    the list would turn a stat() into seconds. Unversioned layouts (a PATH entry,
    a custom dir) come back () and sort lowest, a known-good 4.5 beats a guess.
    """
    for part in reversed(Path(path).parts):
        match = _DIR_VERSION.search(part)
        if match:
            return tuple(int(g) for g in match.groups() if g is not None)
    return ()


def _pretty(version: tuple[int, ...]) -> str:
    return ".".join(str(n) for n in version)


def find_blender() -> str:
    """Locate the Blender executable. Newest usable version wins.

    "Newest" is by PARSED version, not by string: sorted() on the raw paths puts
    "Blender 4.10" BEFORE "Blender 4.9" (and "3.6" after "4.5" the moment a
    layout stops padding), so the lexicographic sort this used to do would hand
    an agent the older install and then blame Blender for the missing feature.

    Anything below MIN_VERSION is not a candidate, but it is not silence
    either: a too-old install is reported AS too old, with its version, because
    "Blender not found" sends the user hunting for an install they already have.
    """
    override = os.environ.get("BGATE_BLENDER")
    if override:
        if not Path(override).exists():
            raise BlenderNotFound(f"BGATE_BLENDER points at a missing file: {override}")
        return override

    on_path = shutil.which("blender")
    if on_path:
        return on_path

    found: list[str] = []
    for pattern in _SEARCH_GLOBS:
        found.extend(glob(pattern) if "*" in pattern else
                     ([pattern] if Path(pattern).exists() else []))

    if found:
        ranked = sorted(found, key=_path_version)
        usable = [p for p in ranked
                  if not _path_version(p) or _path_version(p) >= MIN_VERSION]
        if usable:
            return usable[-1]
        newest = ranked[-1]
        raise BlenderNotFound(
            f"Blender {_pretty(_path_version(newest))} is installed at {newest}, "
            f"but this adapter needs {_pretty(MIN_VERSION)} or newer, "
            "BLENDER_EEVEE_NEXT (the render engine every GPU path here uses) "
            f"does not exist before {_pretty(MIN_VERSION)}. Upgrade Blender, or "
            "point BGATE_BLENDER at a newer build."
        )

    raise BlenderNotFound(
        "Blender not found. Install it, put it on PATH, or set BGATE_BLENDER "
        "to the executable path."
    )


def available() -> dict:
    """Probe without running anything heavy, for health checks and tool errors."""
    try:
        path = find_blender()
    except BlenderNotFound as exc:
        return {"available": False, "reason": str(exc)}
    return {"available": True, "path": path}


def version() -> dict:
    exe = find_blender()
    proc = _spawn([exe, "--version"], timeout=60)
    first = (proc.stdout or "").strip().splitlines()
    return {"path": exe, "version": first[0] if first else "unknown"}


# ---------------------------------------------------------------------------
# The rig, across a glTF round trip
# ---------------------------------------------------------------------------
#
# glTF STORES BONE HEADS AND NOT BONE TAILS. A glTF joint is a node with a
# translation; where the bone POINTS is Blender's own idea, and nothing in the
# format carries it. So io_scene_gltf2 guesses on import, child head where a
# bone has exactly one child, and an invented stub for a leaf, and the guess is
# not the rig that was authored.
#
# MEASURED (Blender 4.5, the 940-vert bg_human base, 22 deform bones):
#
#   authored, weighted in the scene that built it   0 of 940 unweighted
#   exported to .glb, re-imported, bone heat        200 of 940 unweighted
#   ...the same after a merge-by-distance clean     200 of 940 unweighted
#   ...envelope weighting instead                     0 of 940 unweighted
#
# ALL 200 SAT BETWEEN z=1.546 AND z=1.800, the top of the skull, and nothing
# else. The Head bone is a LEAF, its authored tail reached z=1.786, and the
# importer's stub stopped at z=1.532: heat had no bone above the crown, so the
# crown got no weight. That is why the damage survives cleaning the mesh, the
# mesh was never the problem, and why combine() then stepped the whole body
# layer down to deform:nearest, which is rigid.
#
# TWO THINGS FIX IT, both measured back to 0 of 940:
#
#   * RESTORE. The exporting run writes every armature's rest pose into the
#     layer's .bgate.json record (see LAYER_RECORD_SUFFIX), and the importing
#     run puts the tails back. Exact, and it also restores roll and the
#     use_deform flags, the importer marks every bone deforming, including a
#     Root that was authored not to. Measured on the base above: 0 of 23 heads
#     moved, 7 of 23 tails did, and putting those 7 back is the whole fix.
#   * GROW. With no record to restore from, a .glb from somewhere else, each
#     LEAF bone is extended along its own axis until it spans the geometry
#     standing around that axis, capped at BGATE_LEAF_CAP times its imported
#     length. Measured 0 of 940 (adult), 0 of 940 (chibi) and 0 of 1350 (A-pose,
#     dense) against 200/0/362 unrepaired.
#
# The standard reconstruction, "a bone's tail is its child's head", is NOT
# one of them. Measured, it changed nothing at all (200 before, 200 after),
# because the importer already applies exactly that rule wherever it can. The
# bones it gets wrong are the ones with no child to ask.
_RIG_SOURCE = r'''
import bpy as _bpy
from mathutils import Vector as _Vec

# How far a leaf bone may be grown, as a multiple of its imported length. The
# cap binds on the Head bone of every base mesh measured, and it still reached.
BGATE_LEAF_CAP = 4.0


def bgate_rig_enter(rig):
    """Into edit mode on one armature, remembering what was selected."""
    previous = _bpy.context.view_layer.objects.active
    selected = [o for o in _bpy.context.view_layer.objects if o.select_get()]
    for obj in selected:
        obj.select_set(False)
    rig.select_set(True)
    _bpy.context.view_layer.objects.active = rig
    _bpy.ops.object.mode_set(mode="EDIT")
    return (rig, previous, selected)


def bgate_rig_leave(state):
    rig, previous, selected = state
    _bpy.ops.object.mode_set(mode="OBJECT")
    rig.select_set(False)
    for obj in selected:
        try:
            obj.select_set(True)
        except Exception:
            pass
    if previous is not None:
        _bpy.context.view_layer.objects.active = previous


def bgate_drop_shapes(objects):
    """Delete the glTF importer's bone custom shapes. Returns (kept, dropped).

    MEASURED (Blender 4.5): importing ANY .glb that carries an armature makes
    io_scene_gltf2 build a 42-vertex "Icosphere" at the world ORIGIN, link it
    into the scene and leave it PARENTLESS. It is not the asset. Left in, it is
    the one object that fails envelope weighting, which drags the whole layer
    down to rigid nearest-bone weights, it trips a no_material check that
    names a layer nobody authored, and it re-exports into the assembled .glb so
    the next import invents another one.
    """
    shapes = set()
    for rig in [o for o in objects if o.type == "ARMATURE"]:
        for posed in rig.pose.bones:
            if posed.custom_shape is not None:
                shapes.add(posed.custom_shape.name)
                posed.custom_shape = None
    kept = [o for o in objects if o.name not in shapes]
    for name in sorted(shapes):
        obj = _bpy.data.objects.get(name)
        if obj is not None:
            _bpy.data.objects.remove(obj, do_unlink=True)
    return kept, sorted(shapes)


def bgate_rig_dump(objects=None):
    """Every armature's REST pose, in ARMATURE space, ready to be written down.

    Armature space, not world: it is what edit_bone.head/.tail read and write,
    and it is preserved across the glTF round trip (measured, 0 of 23 bone
    HEADS moved), which is what makes putting the tails back meaningful.
    """
    pool = objects if objects is not None else list(_bpy.context.scene.objects)
    out = {}
    for rig in [o for o in pool if o.type == "ARMATURE"]:
        deform = {b.name: bool(b.use_deform) for b in rig.data.bones}
        bones = {}
        state = bgate_rig_enter(rig)
        try:
            for bone in rig.data.edit_bones:
                bones[bone.name] = {
                    "head": [round(v, 6) for v in bone.head],
                    "tail": [round(v, 6) for v in bone.tail],
                    "roll": round(bone.roll, 6),
                    "connect": bool(bone.use_connect),
                    "deform": deform.get(bone.name, True),
                }
        finally:
            bgate_rig_leave(state)
        if bones:
            out[rig.name] = {"bones": bones}
    return out


def bgate_rig_restore(rig, rest):
    """Put the authored tails, rolls and deform flags back. Returns how many
    tails actually moved, zero means the importer happened to guess right."""
    bones = (rest or {}).get("bones") or {}
    if not bones:
        return 0
    moved = 0
    state = bgate_rig_enter(rig)
    try:
        for name, spec in bones.items():
            bone = rig.data.edit_bones.get(name)
            if bone is None:
                continue
            tail = spec.get("tail")
            if tail and (bone.tail - _Vec(tail)).length > 1e-6:
                bone.tail = _Vec(tail)
                moved += 1
            roll = spec.get("roll")
            if roll is not None:
                bone.roll = float(roll)
    finally:
        bgate_rig_leave(state)
    for bone in rig.data.bones:
        spec = bones.get(bone.name)
        if spec is not None and "deform" in spec:
            bone.use_deform = bool(spec["deform"])
    return moved


def bgate_rig_repair(rig, meshes, cap=BGATE_LEAF_CAP):
    """No record: grow each LEAF bone until it spans the geometry around it.

    A leaf is the only bone the importer has nothing to guess FROM, and a leaf
    that stops short of the geometry it is supposed to move is exactly the
    unweighted skull cap. Only leaves are touched, every other bone's tail is
    already its child's head, which is both the importer's rule and the right
    answer. Returns {bone: growth factor} for what moved.
    """
    into = rig.matrix_world.inverted()
    points = []
    for mesh in meshes:
        if mesh.type != "MESH":
            continue
        onto = into @ mesh.matrix_world
        points.extend(onto @ v.co for v in mesh.data.vertices)
    if not points:
        return {}
    # A dense layer does not need every vertex to find its far edge.
    points = points[::max(1, len(points) // 4000)]

    grown = {}
    state = bgate_rig_enter(rig)
    try:
        bones = rig.data.edit_bones
        parents = {b.parent.name for b in bones if b.parent is not None}
        for bone in bones:
            if bone.name in parents:
                continue
            head = bone.head.copy()
            axis = bone.tail - head
            length = axis.length
            if length < 1e-9:
                continue
            axis = axis.normalized()
            far = length
            for point in points:
                offset = point - head
                along = offset.dot(axis)
                # Only geometry BEYOND the current tail can extend it, and only
                # geometry standing near the bone's own axis is its to move.
                if along <= far:
                    continue
                if (offset - axis * along).length <= length:
                    far = along
            far = min(far, length * cap)
            if far > length * 1.01:
                bone.tail = head + axis * far
                grown[bone.name] = round(far / length, 3)
    finally:
        bgate_rig_leave(state)
    return grown


def bgate_rig_fix(objects, rest, grow=True):
    """Undo the importer's tail guess across everything just imported."""
    report = {"restored": {}, "grown": {}}
    rigs = [o for o in objects if o.type == "ARMATURE"]
    meshes = [o for o in objects if o.type == "MESH"]
    rest = rest or {}
    for rig in rigs:
        spec = rest.get(rig.name)
        # One armature, one record, a name the exporter renamed: still its rig.
        if spec is None and len(rest) == 1 and len(rigs) == 1:
            spec = list(rest.values())[0]
        if spec:
            report["restored"][rig.name] = bgate_rig_restore(rig, spec)
        elif grow:
            report["grown"][rig.name] = bgate_rig_repair(rig, meshes)
    return report
'''


# Appended to any script that exports a .glb, so the rest pose the exporter is
# about to throw away is written down beside the file. Wrapped whole in a
# try/except: this runs after an agent's own script, and a capture that fails
# must not fail an export that worked.
_RIG_CAPTURE = r'''

try:
    import json as _bgate_json
    _bgate_rest = bgate_rig_dump()
    if _bgate_rest:
        with open(__RIG_OUT__, "w", encoding="utf-8") as _bgate_fh:
            _bgate_json.dump(_bgate_rest, _bgate_fh)
except Exception:
    pass
'''


def _read_json(path: Path) -> dict:
    """A dict off disk, or {}. Never raises, every caller here is a side
    channel whose absence must not fail the run it decorated."""
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def run_script(script: str, *, blend_file: Optional[str] = None,
               render: bool = False, out_dir: Optional[str] = None,
               engine: str = DEFAULT_ENGINE, timeout: int = 180,
               factory_startup: bool = True, kit: bool = True,
               export_glb: Optional[str] = None, record: bool = True) -> dict:
    """Execute a bpy script headless and report what came back.

    script         bpy source. `bpy` is pre-imported; importing it again is fine.
    kit            prepend the modelling kit (bg_clean, bg_mat, bg_unwrap,
                   bg_join, bg_mirror, bg_bone_chain, bg_finish...). ON by
                   default: measured on the first real character run, an agent
                   wrote 33 KB of these helpers itself before modelling
                   anything, and then lost twenty minutes to the mesh hygiene
                   `bg_clean` does in four lines. Pass kit=False for a script
                   that must run against bare bpy.
    blend_file     open this .blend first; None starts from an empty scene
                   (no default cube, scripts should build what they mean).
    render         also render the active camera to a PNG.
    export_glb     also export the scene to this .glb (modifiers applied).
    record         when a .glb is exported, write THIS SCRIPT into a sidecar
                   record beside it (see LAYER_RECORD_SUFFIX). That record is
                   what makes "re-run one layer later" true rather than a
                   promise: combine() folds it into the assembled asset's
                   manifest, so six months on the manifest names not just which
                   file a layer came from but the source that produced it.
                   Internal callers that build their own script (combine,
                   apply_texture, turnaround) pass record=False, the script
                   they run is this module's, not the layer's.
    out_dir        where renders land. Defaults to <cwd>/.bgate_out.
    engine         BLENDER_WORKBENCH (default, fast) | BLENDER_EEVEE_NEXT | CYCLES.

    Returns {ok, error, traceback, print, scene:{objects,totals,materials,...},
             issues:[game-readiness problems], glb:{...}, render:{...},
             exit_code, seconds}. A failing SCRIPT is a normal result with
     ok=False, not an exception. A failing BLENDER (missing binary, timeout,
     unparseable result) raises or reports ok=False with a reason.

    ONLY THE LAST 4000 CHARACTERS OF STDOUT COME BACK, AND THAT IS THE TRAP
    EVERY SCRIPT IN THIS MODULE HAS FALLEN INTO. The marked-report convention
, print MARK + json.dumps(...) and read it with _marked, needs the mark
    still at the start of its line, so a report bigger than the window arrives
    truncated and _marked returns {}. There is then NO error and NO traceback:
    an oversized success is indistinguishable from a crashed run, and the
    caller reports "no report from Blender" about a script that did everything
    right. It has cost this file twice, _TDEV_SCRIPT printed two joint tables
    at 3580 characters on a 23-bone rig and was three bones from silence, and
    the known-figure harness printed ten cells of landmarks and got nothing
    back at all.

    So a script either keeps its report SMALL, as _TDEV_SCRIPT now does, or it
    writes the report to a FILE whose path the payload carries and prints only
    a short acknowledgement, as the harness and the rig capture do. Do not
    print a report whose size depends on the model.
    """
    if engine not in ENGINES:
        raise ValueError(f"engine must be one of {ENGINES}, got {engine!r}")

    # First GPU-engine render in this process may hit the cold-start stall (see
    # COLD_START_TIMEOUT). Give it room rather than reporting a bogus failure.
    if render and engine in GPU_ENGINES and engine not in _warmed:
        timeout = max(timeout, COLD_START_TIMEOUT)

    exe = find_blender()
    out = Path(out_dir or (Path.cwd() / ".bgate_out"))
    out.mkdir(parents=True, exist_ok=True)

    # Everything from here down lives inside the try: the rmtree used to sit on
    # the last line, so the ONLY path that cleaned up was total success. A
    # timeout, a crashed Blender, an unreadable result.json, a missing
    # blend_file, every failure mode left its scratch dir in %TEMP%, and
    # failures are exactly what an agent produces in bulk while iterating.
    tmp = Path(tempfile.mkdtemp(prefix="bgate_blender_"))
    try:
        script_path = tmp / "agent_script.py"
        result_path = tmp / "result.json"
        rig_path = tmp / "rig.json"
        source = (_kit.KIT + "\n" + script) if kit else script
        if export_glb:
            # The rest pose, captured to a FILE rather than printed. The runner
            # truncates stdout to its last 4000 characters, and a 23-bone dump
            # is bigger than that, printing it would evict the agent's own
            # output and still arrive cut in half.
            source += ("\n\n" + _RIG_SOURCE + "\n" +
                       _RIG_CAPTURE.replace("__RIG_OUT__", json.dumps(str(rig_path))))
        script_path.write_text(source, encoding="utf-8")

        render_path = str(out / "render.png") if render else "-"
        glb_path = "-"
        if export_glb:
            glb_path = str(Path(export_glb).resolve())
            Path(glb_path).parent.mkdir(parents=True, exist_ok=True)

        cmd = [exe, "--background"]
        if blend_file:
            if not Path(blend_file).exists():
                raise FileNotFoundError(f"blend_file not found: {blend_file}")
            cmd.append(str(blend_file))
        if factory_startup:
            # Ignore the user's startup file and addons: agent runs must be
            # reproducible, and a stray addon changing defaults is a nightmare to
            # diagnose from a tool result.
            cmd.append("--factory-startup")
        cmd += ["--python", str(RUNNER), "--",
                str(script_path), str(result_path), render_path, engine, glb_path]

        import time
        started = time.monotonic()
        try:
            proc = _spawn(cmd, timeout=timeout)
        except subprocess.TimeoutExpired:
            hint = "infinite loop, a modal operator waiting on a UI, or a heavy render"
            if engine in GPU_ENGINES:
                hint = (f"{engine}'s first render on a cold machine can take minutes "
                        "(GPU shader warmup). Call warmup() once, use BLENDER_WORKBENCH "
                        "for iteration, or raise timeout.")
            return {"ok": False, "error": f"Blender timed out after {timeout}s",
                    "hint": hint, "seconds": timeout}
        finally:
            elapsed = round(time.monotonic() - started, 2)

        if render and engine in GPU_ENGINES:
            _warmed.add(engine)

        if not result_path.exists():
            # Blender died before the runner could write anything, a crash, a bad
            # .blend, or a startup failure. Surface its own words.
            return {
                "ok": False,
                "error": "Blender exited without producing a result",
                "exit_code": proc.returncode,
                "stderr": (proc.stderr or "")[-2000:],
                "stdout": (proc.stdout or "")[-1000:],
                "seconds": elapsed,
            }

        try:
            result = json.loads(result_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            return {"ok": False, "error": f"unreadable result from Blender: {exc}",
                    "exit_code": proc.returncode, "seconds": elapsed}

        result["exit_code"] = proc.returncode
        result["seconds"] = elapsed
        # THE SILENT NO-OP LINT. `bpy.ops.*` returns {'CANCELLED'} instead of
        # raising when its poll fails, so a script that calls one and discards
        # the return value can change nothing and report success. MEASURED:
        # three identical "rotated" exports were paid for before anybody
        # checked. This cannot see inside the run, but it can see the shape in
        # the source, and naming it costs nothing.
        discarded = _discarded_ops(script)
        if discarded:
            result.setdefault("issues", []).append({
                "kind": "unchecked_operator",
                "detail": ("these bpy.ops calls discard their return value: "
                           + ", ".join(discarded[:8])
                           + ". An operator that cannot run returns "
                             "{'CANCELLED'} and the script carries on, it does "
                             "NOT raise, and the run reports ok. Wrap them in "
                             "bg_op(...) so a no-op fails loudly, or use the "
                             "non-operator helper (bg_apply bakes transforms "
                             "without an operator for exactly this reason)."),
                "ops": discarded[:20],
            })
        if export_glb and result.get("ok"):
            fields: dict = {}
            # ARMATURES ARE RECORDED EVEN WHEN record=False. `record` governs
            # whose SCRIPT the sidecar claims, and combine/apply_texture run
            # this module's rather than the layer's. The rest pose is not
            # authorship, it is the thing glTF cannot carry, see _RIG_SOURCE -
            # and dropping it here is how the assembled asset would lose its
            # tails the moment anything re-imported it.
            armatures = _read_json(rig_path)
            if armatures:
                fields["armatures"] = armatures
            if record:
                fields.update({
                    "script": script,
                    "kit": bool(kit),
                    "blend_file": str(blend_file or ""),
                    "built_at": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()),
                })
            if fields:
                merge_layer_record(glb_path, fields)
        return result
    finally:
        # ignore_errors: a Blender killed on timeout can still hold a handle for
        # a beat on Windows, and a failed cleanup must not mask the result.
        shutil.rmtree(tmp, ignore_errors=True)


def warmup(engine: str = "BLENDER_EEVEE_NEXT", out_dir: Optional[str] = None) -> dict:
    """Pay the GPU cold-start cost once, on purpose, at a time of your choosing.

    Renders a trivial 32px scene. Do this at pipeline start (or after a reboot)
    so no agent's real render is the one that eats a multi-minute stall.
    """
    if engine not in GPU_ENGINES:
        return {"ok": True, "warmed": False, "reason": f"{engine} needs no warmup"}

    script = """
import bpy
bpy.ops.mesh.primitive_plane_add(size=1)
# run_script starts from an empty scene, so the render needs its own camera.
bpy.ops.object.camera_add(location=(0, -3, 2), rotation=(1.0, 0, 0))
bpy.context.scene.camera = bpy.context.active_object
bpy.context.scene.render.resolution_x = 32
bpy.context.scene.render.resolution_y = 32
"""
    import time
    started = time.monotonic()
    got = run_script(script, render=True, engine=engine, out_dir=out_dir,
                     timeout=COLD_START_TIMEOUT)
    return {
        "ok": bool(got.get("ok")),
        "warmed": bool(got.get("render", {}).get("rendered")),
        "engine": engine,
        "seconds": round(time.monotonic() - started, 2),
        "error": got.get("error"),
    }


#: Extensions Blender IMPORTS rather than OPENS. `blender --background <file>`
#: takes a .blend and nothing else; handed a mesh interchange file it fails to
#: load, runs no script and exits with no result - which surfaced to the agent
#: as the shrug "Blender exited without producing a result" and got retried
#: three times against the same .glb, because nothing in that sentence says the
#: file was the problem.
_IMPORTABLE = {".glb": "import_scene.gltf", ".gltf": "import_scene.gltf",
               ".fbx": "import_scene.fbx", ".obj": "wm.obj_import",
               ".dae": "wm.collada_import", ".stl": "wm.stl_import"}


def scene_stats(blend_file: str, timeout: int = 120) -> dict:
    """Report a .blend, or an importable mesh file, without changing it.

    THE READ-ONLY PATH, and the one most likely to be pointed at a .glb: every
    generated asset in this pipeline IS a .glb, so "what is in this thing" is
    asked of one constantly. It used to hand the path to `blender --background`
    regardless, which only opens .blend, so the answer for the commonest input
    was a failure message about Blender rather than about the file.
    """
    suffix = Path(blend_file).suffix.lower()
    if suffix in _IMPORTABLE:
        if not Path(blend_file).exists():
            return {"ok": False, "error": f"file not found: {blend_file}"}
        # Imported into an empty scene, so the stats describe the FILE and not
        # a default cube keeping it company.
        return run_script(
            f"bpy.ops.{_IMPORTABLE[suffix]}(filepath=r'{blend_file}')",
            timeout=timeout, factory_startup=True, kit=False, record=False)
    if suffix and suffix != ".blend":
        return {"ok": False,
                "error": f"{suffix} is not something Blender can open or "
                         f"import here. It takes .blend, or one of "
                         f"{', '.join(sorted(_IMPORTABLE))}."}
    return run_script("pass", blend_file=blend_file, timeout=timeout,
                      factory_startup=True)


#: Operators whose whole purpose is a side effect on geometry, so a CANCELLED
#: from one is always a bug rather than a no-op somebody meant. Deliberately a
#: list rather than "every bpy.ops": plenty of operator calls are genuinely
#: fire-and-forget, and a lint that fires on all of them gets ignored.
_EFFECTFUL_OPS = (
    "transform_apply", "modifier_apply", "join", "parent_set",
    "shade_smooth", "shade_flat", "convert", "duplicate",
    "origin_set", "make_single_user", "shape_key_add",
)

_OPS_CALL = re.compile(
    r"^[ 	]*bpy\.ops\.[A-Za-z_.]*?(" + "|".join(_EFFECTFUL_OPS) + r")\s*\(",
    re.MULTILINE)


def _discarded_ops(script: str) -> list[str]:
    """Effectful bpy.ops calls whose result nobody looks at. See run_script."""
    return sorted({m.group(1) for m in _OPS_CALL.finditer(str(script or ""))})


def export_gltf(out_path: str, *, blend_file: Optional[str] = None,
                script: str = "pass", timeout: int = 240) -> dict:
    """Export a .blend (or a script-built scene) to .glb for the engine.

    Modifiers are applied, Blender's exporter defaults that OFF, which silently
    ships the base mesh and makes an asset look right in Blender and wrong in the
    engine. Returns the run result plus glb{exported, bytes} and the
    game-readiness issues worth fixing before this reaches a level.
    """
    return run_script(script, blend_file=blend_file, export_glb=out_path,
                      timeout=timeout)


# ---------------------------------------------------------------------------
# Assembly, the layers, bound into one asset
# ---------------------------------------------------------------------------
#
# WHY A CHARACTER IS NOT ONE GENERATION. Asked for a whole figure in one pass, a
# model spends one budget of attention across body, clothing, hard accessories
# and the text printed on them, and the parts that lose that competition come
# back deformed. Measured on a user's baseball player: the pose read fine, the
# hands and the cap did not, and the team logo on the cap was scrambled.
#
# Modelling each layer on its own fixes the first half. This function is the
# second half, without an assemble step, "layers" is just a pile of files, and
# the seat that split the work has made the human's job worse rather than better.

COMBINE_SUFFIXES = (".glb", ".gltf", ".blend")

# The planning ceiling, enforced as a WARNING rather than a refusal. The rule
# that stops a baseball player becoming a five-hour run over every lace lives in
# the art seat's doctrine, where it costs nothing; by the time parts reach this
# function the money is already spent, and refusing to assemble what was paid
# for would only add a lost asset to a lost afternoon.
MAX_LAYERS = 8

# How far proud of its surface a decal sits, in Blender units, the FLOOR only.
#
# THIS NUMBER IS THE GLITCHING LOGO. A logo modelled flush against a cap is two
# surfaces at the same depth, and which one draws is undefined per frame, per
# angle, per driver, the artefact reads as the logo tearing or flickering, and
# it is invisible in the modelling viewport where nobody moves the camera.
# Shrinkwrap conforms the decal to the curve; the offset decides the argument.
#
# AN ABSOLUTE CONSTANT IS THE WRONG SHAPE FOR THIS. It is applied in the decal
# object's LOCAL space, after the layer's own scale, so the same 0.001 means a
# visible float on a 0.3 m prop and nothing at all on a 10 m one, and a layer
# scaled 0.1x divides it by ten again. The offset is derived from the TARGET's
# bounding-box diagonal and divided back out by the decal's world scale; this
# constant survives only as the floor for a degenerate target.
DECAL_OFFSET = 0.001

# Offset as a fraction of the target's bbox diagonal. 0.2% is under a pixel at
# any sane framing and still a decisive winner in the depth test.
DECAL_OFFSET_RATIO = 0.002

# SHRINKWRAP ONLY MOVES VERTICES IT ALREADY HAS. MEASURED (Blender 4.5): a
# 4-vertex plane of size 0.4 shrinkwrapped onto a sphere of radius 1.2 put its
# four corners on the surface and its face centre 0.030 INSIDE it, minimum
# radius 1.1696 against the sphere's 1.2. The decal reads as a hole. Subdivided
# to a max edge of 4% of the target's diagonal (25 verts here) the worst
# deviation dropped to 0.0083, exactly the requested offset, and every point sat
# proud of the surface. The subdivision is not a nicety; it is what makes the
# shrinkwrap mean anything.
DECAL_EDGE_RATIO = 0.04

# How far off the offset surface a decal may sit before it is called unfitted,
# as a fraction of the target's diagonal, on top of twice the offset itself.
# Sized from the measurement above: it passes the subdivided fit (0.0083 against
# a 0.0249 budget) and fails the sagging one (0.0301).
DECAL_TOLERANCE_RATIO = 0.002

# How many subdivision passes a decal gets before we stop. Each pass quadruples
# the face count; five is 1024x on a single quad, which is far past any decal
# worth conforming and keeps a mistaken decal_on from exploding the run.
DECAL_MAX_SUBDIVISIONS = 5

# The script prints its findings on one marked line. The runner already returns
# stdout, so this needs no change to the runner contract.
_PARTS_MARK = "BGATE_PARTS:"

_BIND_KINDS = ("deform", "none")   # plus "bone:<Name>", checked separately


def _bind_kind(value: str) -> str:
    """Validate one layer's binding, returning it normalised."""
    got = str(value or "none").strip()
    if got in _BIND_KINDS:
        return got
    if got.startswith("bone:") and got[5:].strip():
        return got
    raise ValueError(
        f"bind must be 'deform', 'none' or 'bone:<BoneName>', got {value!r}")


def _check_parts(parts: list) -> list[dict]:
    """Normalise and validate the layer list before Blender is ever launched.

    Every one of these is a mistake that would otherwise surface as a confusing
    bpy traceback several minutes in, or, worse, as an asset that assembled
    "successfully" with a layer silently missing.
    """
    if not parts:
        raise ValueError("combine needs at least one part")

    out: list[dict] = []
    for i, raw in enumerate(parts):
        if isinstance(raw, (str, os.PathLike)):
            raw = {"path": str(raw)}
        if not isinstance(raw, dict):
            raise TypeError(f"part {i} must be a path or a dict, got {type(raw).__name__}")

        path = Path(str(raw.get("path") or "")).expanduser()
        if not str(path):
            raise ValueError(f"part {i} has no path")
        if path.suffix.lower() not in COMBINE_SUFFIXES:
            raise ValueError(
                f"part {i} ({path.name}): combine reads {', '.join(COMBINE_SUFFIXES)}, "
                f"not {path.suffix or 'a suffixless file'}")
        if not path.is_file():
            raise FileNotFoundError(f"part {i}: no such file: {path}")

        out.append({
            "name": str(raw.get("name") or path.stem),
            "path": str(path.resolve()),
            "at": [float(v) for v in (raw.get("at") or (0, 0, 0))],
            "rotate": [float(v) for v in (raw.get("rotate") or (0, 0, 0))],
            "scale": raw.get("scale", 1.0),
            "bind": _bind_kind(raw.get("bind")),
            "decal_on": str(raw.get("decal_on") or ""),
        })

    names = [p["name"] for p in out]
    duplicated = {n for n in names if names.count(n) > 1}
    if duplicated:
        # Names are how a decal finds its surface, how a bind is reported, and
        # how the human matches what shipped against what they approved. Two
        # layers called "logo" make every one of those a coin flip.
        raise ValueError(f"layer names must be unique; repeated: {sorted(duplicated)}")

    for part in out:
        target = part["decal_on"]
        if target and target not in names:
            raise ValueError(
                f"layer {part['name']!r} is a decal on {target!r}, which is not "
                f"one of the parts ({', '.join(names)})")
        if target == part["name"]:
            raise ValueError(f"layer {part['name']!r} cannot be a decal on itself")
    return out


_COMBINE_SCRIPT = r'''
import bpy, bmesh, json, math
from mathutils import Euler, Matrix, Vector

P = json.loads(r"""__PAYLOAD__""")
notes = []


def wipe():
    """Start from nothing. --factory-startup loads Cube/Camera/Light, and an
    assembled character shipping with a stray default cube inside it is a bug
    somebody finds in the engine."""
    bpy.ops.object.select_all(action="SELECT")
    bpy.ops.object.delete()
    for block in list(bpy.data.meshes):
        if not block.users:
            bpy.data.meshes.remove(block)


def bring_in(part):
    """Import one part and return ONLY the objects it added, the importer's
    own junk removed, and the rig it guessed at put back."""
    path = part["path"]
    blended = path.lower().endswith(".blend")
    before = set(bpy.data.objects.keys())
    if blended:
        with bpy.data.libraries.load(path, link=False) as (src, dst):
            dst.objects = list(src.objects)
        for obj in dst.objects:
            if obj is not None:
                bpy.context.scene.collection.objects.link(obj)
    else:
        bpy.ops.import_scene.gltf(filepath=path)
    added = [bpy.data.objects[n]
             for n in sorted(set(bpy.data.objects.keys()) - before)]

    # THE IMPORTER'S BONE CUSTOM SHAPE IS NOT A LAYER. See bgate_drop_shapes:
    # left in, this 42-vertex Icosphere is the one object that fails envelope
    # weighting, and one failure steps the WHOLE layer down to rigid
    # nearest-bone weights. turnaround has filtered it since the day it was
    # measured; this import path had not.
    #
    # ONLY ON A glTF IMPORT. A .blend's custom shapes are a rigger's control
    # widgets, somebody put them there, and deleting an author's widgets
    # because a different importer invents lookalikes is not the same fix.
    dropped = []
    if not blended:
        added, dropped = bgate_drop_shapes(added)
    if dropped:
        notes.append({"layer": part["name"],
                      "note": "dropped the glTF importer's bone custom shape(s) %s, "
                              "not part of this layer" % ", ".join(dropped)})

    # A .blend carries its bone tails. Only glTF loses them, so only a glTF
    # import is repaired, growing a leaf on a rig that was loaded intact would
    # be inventing bone length nobody lost.
    fixed = {} if blended else bgate_rig_fix(added, part.get("rest") or {})
    for name, moved in (fixed.get("restored") or {}).items():
        if moved:
            notes.append({"layer": part["name"],
                          "note": "restored %d authored bone tail(s) on %s from the "
                                  "layer record, glTF does not carry them"
                                  % (moved, name)})
    for name, grown in (fixed.get("grown") or {}).items():
        if grown:
            notes.append({"layer": part["name"],
                          "note": "no rest record for %s; grew leaf bone(s) %s to span "
                                  "the geometry the importer's stub stopped short of"
                                  % (name, ", ".join(sorted(grown)))})
    return added


wipe()
root = bpy.data.objects.new(P["root"], None)
bpy.context.scene.collection.objects.link(root)

owned = {}
for part in P["parts"]:
    objects = bring_in(part)
    owned[part["name"]] = [o.name for o in objects]
    if not objects:
        notes.append({"layer": part["name"], "note": "imported nothing"})
        continue
    # matrix_world is a CACHE. MEASURED: setting obj.scale = (2,2,3) and reading
    # obj.matrix_world back on the next line still returns the old scale until
    # the depsgraph runs, so anything that composes onto the import's transform
    # has to ask for the update first or it composes onto a stale identity.
    bpy.context.view_layer.update()
    for obj in [o for o in objects if o.parent is None]:
        # COMPOSE, NEVER ASSIGN. Two measured failures lived on these lines:
        #   obj.scale = (s, s, s) CLOBBERED the imported node's own scale, a
        #     layer authored at (2, 2, 3) came out (1, 1, 1) the moment anyone
        #     passed a scale, and (1,1,1) is exactly what "scale: 1.0" means.
        #   obj.rotation_euler = ... was a SILENT NO-OP, because the glTF
        #     importer leaves rotation_mode == 'QUATERNION' and Blender reads
        #     the quaternion in that mode. rotate:[0,0,90] moved nothing.
        obj.rotation_mode = "XYZ"
        factors = part["scale"]
        if isinstance(factors, (int, float)):
            factors = (factors, factors, factors)
        location, rotation, scaling = obj.matrix_world.decompose()
        turn = Euler([math.radians(v) for v in part["rotate"]], "XYZ").to_quaternion()
        obj.matrix_world = Matrix.LocRotScale(
            Vector(location) + Vector(part["at"]),
            turn @ rotation,
            Vector([a * b for a, b in zip(scaling, factors)]))
        obj.parent = root
        obj.matrix_parent_inverse = root.matrix_world.inverted()

bpy.context.view_layer.update()


# --- decals: conform to the surface, then sit just proud of it ---------------
#
# See DECAL_EDGE_RATIO in blender.py for the measurement behind the subdivide:
# shrinkwrap moves the vertices a mesh HAS, and a 4-vertex plane has none in the
# middle to move, so its face sinks into the surface it was supposed to sit on.

def world_corners(obj):
    return [obj.matrix_world @ Vector(c) for c in obj.bound_box]


def world_diagonal(obj):
    corners = world_corners(obj)
    lo = Vector((min(c.x for c in corners), min(c.y for c in corners),
                 min(c.z for c in corners)))
    hi = Vector((max(c.x for c in corners), max(c.y for c in corners),
                 max(c.z for c in corners)))
    return max((hi - lo).length, 1e-6)


def world_scale(obj):
    return max(max(abs(v) for v in obj.matrix_world.to_scale()), 1e-6)


def subdivide_to(obj, target_edge):
    """Cut the decal down to a max WORLD edge length, so shrinkwrap has grip."""
    factor = world_scale(obj)
    for _ in range(P["decal_max_subdivisions"]):
        bm = bmesh.new()
        bm.from_mesh(obj.data)
        longest = max([e.calc_length() for e in bm.edges] or [0.0]) * factor
        if longest <= target_edge:
            bm.free()
            return
        bmesh.ops.subdivide_edges(bm, edges=list(bm.edges), cuts=1,
                                  use_grid_fill=True)
        bm.to_mesh(obj.data)
        bm.free()
    obj.data.update()


decal_fit = {}
for part in P["parts"]:
    if not part["decal_on"]:
        continue
    surfaces = [bpy.data.objects[n] for n in owned.get(part["decal_on"], [])
                if bpy.data.objects[n].type == "MESH"]
    if not surfaces:
        notes.append({"layer": part["name"],
                      "note": "decal target %r has no mesh to conform to" % part["decal_on"]})
        continue
    target = surfaces[0]
    diagonal = world_diagonal(target)
    offset = max(diagonal * P["decal_offset_ratio"], P["decal_offset"])
    for name in owned[part["name"]]:
        obj = bpy.data.objects[name]
        if obj.type != "MESH":
            continue
        subdivide_to(obj, diagonal * P["decal_edge_ratio"])
        mod = obj.modifiers.new("BGateDecalFit", "SHRINKWRAP")
        mod.target = target
        mod.wrap_method = "NEAREST_SURFACEPOINT"
        # The modifier's offset is in the DECAL's local space, which is why an
        # absolute constant here broke under any layer scale.
        mod.offset = offset / world_scale(obj)
        decal_fit[name] = {
            "target": target.name,
            "offset": offset,
            "tolerance": offset * 2.0 + diagonal * P["decal_tolerance_ratio"],
        }

bpy.context.view_layer.update()


def deform_bones(armature):
    """The bones that can actually MOVE a vertex.

    A vertex group named for anything else, a control bone, a leftover named
    'NotABone', carries weight that no bone reads. Counting those as "bound"
    is how a mesh reports zero unweighted vertices and still tears in-engine.
    """
    if armature is None:
        return set()
    return {b.name for b in armature.data.bones if b.use_deform}


def unweighted(meshes, bone_names):
    """Vertices carrying no DEFORM weight, the ones that stay at the rest pose."""
    total = 0
    for mesh in meshes:
        groups = mesh.vertex_groups
        for vert in mesh.data.vertices:
            if not any(g.weight > 0 and groups[g.group].name in bone_names
                       for g in vert.groups):
                total += 1
    return total


def parent_to(meshes, armature, kind):
    bpy.ops.object.select_all(action="DESELECT")
    for mesh in meshes:
        mesh.select_set(True)
    armature.select_set(True)
    bpy.context.view_layer.objects.active = armature
    bpy.ops.object.parent_set(type=kind)


def unparent(meshes):
    for mesh in meshes:
        mesh.parent = None
        for mod in [m for m in mesh.modifiers if m.type == "ARMATURE"]:
            mesh.modifiers.remove(mod)
        mesh.vertex_groups.clear()


def weight_layer(name, meshes, armature):
    """Bind a deforming layer, stepping down until nothing is left unweighted.

    heat -> envelope -> nearest bone. The last one is rigid and crude, and it
    is still better than shipping a mesh that tears: a layer bound stiffly
    animates wrongly, a layer half-bound comes apart.
    """
    bone_names = deform_bones(armature)
    for kind, label in (("ARMATURE_AUTO", "heat"),
                        ("ARMATURE_ENVELOPE", "envelope")):
        try:
            parent_to(meshes, armature, kind)
        except Exception as exc:
            notes.append({"layer": name, "note": "%s weighting failed: %s" % (label, exc)})
            unparent(meshes)
            continue
        loose = unweighted(meshes, bone_names)
        if not loose:
            return "deform:" + label
        notes.append({"layer": name,
                      "note": "%s weighting left %d vertices unweighted, stepping down"
                              % (label, loose)})
        unparent(meshes)

    # Last resort: every vertex to the closest bone, weight 1. Nothing deforms
    # smoothly, but nothing tears either, and the note says which layer settled.
    bones = [b for b in armature.data.bones]
    if not bones:
        return "none"
    for mesh in meshes:
        groups = {}
        for bone in bones:
            groups[bone.name] = (mesh.vertex_groups.get(bone.name)
                                 or mesh.vertex_groups.new(name=bone.name))
        world = mesh.matrix_world
        for vert in mesh.data.vertices:
            point = world @ vert.co
            closest = min(bones, key=lambda b: (
                (armature.matrix_world @ ((b.head_local + b.tail_local) / 2.0)) - point).length)
            groups[closest.name].add([vert.index], 1.0, "REPLACE")
        mod = mesh.modifiers.new("Armature", "ARMATURE")
        mod.object = armature
        mesh.parent = armature
    notes.append({"layer": name,
                  "note": "fell back to nearest-bone weights, rigid, but nothing tears"})
    return "deform:nearest"


# --- the rig: one armature, every layer bound to it --------------------------
armature = None
if P["rig"]:
    for name in owned.get(P["rig"], []):
        if bpy.data.objects[name].type == "ARMATURE":
            armature = bpy.data.objects[name]
            break
    if armature is None:
        notes.append({"layer": P["rig"],
                      "note": "named as the rig but contains no armature, nothing was bound"})
    else:
        armature.parent = root

bound = {}
if armature is not None:
    for part in P["parts"]:
        if part["bind"] == "none":
            continue
        meshes = [bpy.data.objects[n] for n in owned.get(part["name"], [])
                  if bpy.data.objects[n].type == "MESH"]
        if not meshes:
            continue
        if part["bind"] == "deform":
            # Automatic weights, and THEN THE FALLBACKS, because bone heat is
            # the single biggest time sink this pipeline has produced.
            #
            # MEASURED: on the first real character run an agent lost roughly
            # twenty minutes to "which authoring choice makes the glTF round
            # trip survivable for bone heat?" and "does cleaning the boolean
            # output fix weighting?", then boolean-unioned every layer and
            # rebuilt them all. Bone heat refuses doubled verts, loose
            # geometry, zero-area faces and multiple islands, which is exactly
            # what a per-layer glTF round trip hands it. It does not raise; it
            # silently leaves vertices at the rest pose, and the mesh tears.
            #
            # So: clean first, try heat, VERIFY it took, and step down rather
            # than reporting a bind that did not happen.
            for mesh in meshes:
                bg_clean(mesh)
            bound[part["name"]] = weight_layer(part["name"], meshes, armature)
        else:
            # Rigid: a cap does not bend, it rides a bone. Weighting it would
            # only let it deform, which for hard geometry is a defect.
            bone = part["bind"].split(":", 1)[1]
            if bone not in [b.name for b in armature.data.bones]:
                notes.append({"layer": part["name"],
                              "note": "bone %r is not in the armature (have: %s)"
                                      % (bone, ", ".join(b.name for b in armature.data.bones[:12]))})
                continue
            #
            # KEEP THE AUTHORED POSITION. parent_type='BONE' positions a child
            # relative to the bone's TAIL, in BONE-LOCAL space where the bone's
            # +Y runs along its own length, nothing like the armature object's
            # own space. MEASURED (Blender 4.5): a cap authored at (0, 0, 2),
            # bound to the default bone (head (0,0,0), tail (0,0,1)) with
            # matrix_parent_inverse = armature.matrix_world.inverted(), landed
            # at (0, -2, 1) rotated 90 degrees. Same probe with the world matrix
            # captured and restored: (0, 0, 2), rotation zero.
            #
            # Restoring matrix_world is also robust to whatever bone axis
            # convention the rig was authored with, which no hand-derived
            # correction matrix is.
            keep = [(mesh, mesh.matrix_world.copy()) for mesh in meshes]
            for mesh, _ in keep:
                mesh.parent = armature
                mesh.parent_type = "BONE"
                mesh.parent_bone = bone
                mesh.matrix_parent_inverse.identity()
            # The parent's effective matrix comes off the pose bone; it has to
            # be evaluated before matrix_world can be solved back through it.
            bpy.context.view_layer.update()
            for mesh, authored in keep:
                mesh.matrix_world = authored
            bpy.context.view_layer.update()
            bound[part["name"]] = part["bind"]

# --- the tests: what detaches in-engine, caught here -------------------------

def decal_deviation(obj, target):
    """Worst distance from the SHRINKWRAPPED result to the target's surface.

    Measured on the EVALUATED mesh, and on face centres as well as vertices -
    the sag that a decal_not_fitted check exists to catch happens BETWEEN the
    vertices, so a vertex-only sample reports a perfect fit on the exact mesh
    that has a hole in the middle of it.
    """
    depsgraph = bpy.context.evaluated_depsgraph_get()
    evaluated = obj.evaluated_get(depsgraph)
    try:
        mesh = evaluated.to_mesh()
    except Exception:
        return None
    try:
        into_target = target.matrix_world.inverted()
        points = [evaluated.matrix_world @ v.co for v in mesh.vertices]
        points += [evaluated.matrix_world @ p.center for p in mesh.polygons]
        if not points:
            return None
        # A dense decal does not need every point sampled to find its worst one.
        step = max(1, len(points) // 400)
        worst = 0.0
        for point in points[::step]:
            hit, spot, _normal, _index = target.closest_point_on_mesh(
                into_target @ point)
            if not hit:
                continue
            worst = max(worst, ((target.matrix_world @ spot) - point).length)
        return worst
    finally:
        try:
            evaluated.to_mesh_clear()
        except Exception:
            pass


def carries_image(material):
    """Does this material reach an actual image, or is it a colour somebody typed?"""
    if not material.use_nodes or material.node_tree is None:
        return False
    return any(node.type == "TEX_IMAGE" and node.image is not None
               for node in material.node_tree.nodes)


def layer_materials(names):
    found = {}
    for name in names:
        obj = bpy.data.objects.get(name)
        if obj is None or obj.type != "MESH":
            continue
        for slot in obj.data.materials:
            if slot is not None:
                found[slot.name] = slot
    return found


checks = []
bone_names = deform_bones(armature)
for part in P["parts"]:
    # WHICH LAYER TO RE-RUN. The asset-level no_textures gate below says the
    # assembly carries no image at all, which is true and useless: on a
    # six-layer character it names none of the six. An agent told "this asset
    # is untextured" re-runs everything or guesses. Per layer, it re-runs one.
    mats = layer_materials(owned.get(part["name"], []))
    if mats and not any(carries_image(m) for m in mats.values()):
        checks.append({"layer": part["name"],
                       "object": (owned.get(part["name"]) or [""])[0],
                       "check": "untextured",
                       "materials": sorted(mats),
                       "detail": "layer %r carries %d material(s) (%s) and not one "
                                 "image texture, it ships as a flat colour"
                                 % (part["name"], len(mats), ", ".join(sorted(mats))),
                       "fix": "generate a texture for %r and apply_texture it onto "
                              "that layer before combining" % part["name"]})
    # ANY bind that did not happen is a layer that stands still while the body
    # moves, a bone: bind that named a bone the armature does not have used to
    # leave nothing but a note, and notes are not checks.
    if part["bind"] != "none" and bound.get(part["name"], "none") == "none":
        checks.append({"layer": part["name"],
                       "object": (owned.get(part["name"]) or [""])[0],
                       "check": "unbound", "asked": part["bind"],
                       "detail": "asked for bind %r and nothing bound it" % part["bind"],
                       "fix": "this layer will stand still while the body moves"})
    for name in owned.get(part["name"], []):
        obj = bpy.data.objects[name]
        if obj.type != "MESH":
            continue
        rigged = any(m.type == "ARMATURE" for m in obj.modifiers)
        if rigged:
            # Against the DEFORM BONES, not against any vertex group that
            # happens to exist. MEASURED: a cube carrying one group named
            # "NotABone" reported 0 unweighted and tore in-engine.
            loose = unweighted([obj], bone_names)
            if loose:
                checks.append({"layer": part["name"], "object": name,
                               "check": "unweighted_verts", "count": loose,
                               "detail": "%d of %d vertices carry no deform weight"
                                         % (loose, len(obj.data.vertices)),
                               "fix": "they stay at the rest pose and tear the mesh"})
        if not part["decal_on"]:
            continue
        fit = decal_fit.get(name)
        if fit is None:
            checks.append({"layer": part["name"], "object": name, "check": "decal_not_fitted",
                           "detail": "decal layer with no shrinkwrap, it will z-fight",
                           "fix": "check the decal target has a mesh"})
            continue
        gap = decal_deviation(obj, bpy.data.objects[fit["target"]])
        if gap is None:
            continue
        if gap > fit["tolerance"]:
            checks.append({"layer": part["name"], "object": name,
                           "check": "decal_not_fitted",
                           "gap": round(gap, 5), "tolerance": round(fit["tolerance"], 5),
                           "detail": "decal sits up to %.4f from %s (budget %.4f), it "
                                     "sinks into the surface between its vertices"
                                     % (gap, fit["target"], fit["tolerance"]),
                           "fix": "give the decal more geometry, or model it closer "
                                  "to the shape it has to lie on"})

# What the exporter will actually ship. A layer pile that assembled cleanly and
# carries no material and no image is a grey blob, and it used to report ok.
# Only materials an object in the scene carries: bpy.data.materials also holds
# factory leftovers (4.2 kept a user on its default "Material"), which made an
# untextured pile look materialled and hid the no_materials gate.
shipped = {slot.material for obj in bpy.context.scene.objects
           for slot in getattr(obj, "material_slots", []) if slot.material}
materials = sorted(m.name for m in shipped)
images = set()
for material in shipped:
    if not material.use_nodes or material.node_tree is None:
        continue
    for node in material.node_tree.nodes:
        if node.type == "TEX_IMAGE" and node.image is not None:
            images.add(node.image.name)

print("BGATE_PARTS:" + json.dumps(
    {"owned": owned, "bound": bound, "checks": checks, "notes": notes,
     "materials": materials, "images": sorted(images),
     "armature": armature.name if armature is not None else ""}))
'''


# Which BSDF input each map drives, and the LABEL its image node carries so a
# second pass replaces the map instead of stacking another node behind the same
# socket. "normal" is the odd one: it cannot reach the socket directly, it has
# to go through a Normal Map node or the tangent-space vectors are read as
# colours and the surface lights as if it were painted with the map.
_MAP_SOCKETS = {
    "base_color": ("Base Color", "BGateBaseColor"),
    "roughness": ("Roughness", "BGateRoughness"),
    "metallic": ("Metallic", "BGateMetallic"),
    "normal": ("Normal", "BGateNormal"),
    "emission": ("Emission Color", "BGateEmission"),
}

_TEXTURE_SCRIPT = r'''
import bpy, os

# json.loads, not a bare literal: this payload carries booleans, and JSON's
# true/false are not Python's. Pasted straight in they are a NameError several
# minutes into a Blender launch.
P = json.loads(r"""__PAYLOAD__""")
bg_wipe()
path = P["model"]
before = set(bpy.data.objects.keys())
blended = path.lower().endswith(".blend")
if blended:
    with bpy.data.libraries.load(path, link=False) as (src, dst):
        dst.objects = list(src.objects)
    for obj in dst.objects:
        if obj is not None:
            bpy.context.scene.collection.objects.link(obj)
else:
    bpy.ops.import_scene.gltf(filepath=path)

# THIS PASS RE-EXPORTS, SO IT INHERITS THE ROUND TRIP'S DAMAGE. A texture run
# that imports a rigged layer, wires an image and writes it back out would ship
# the importer's GUESSED bone tails as if they were authored, and its own
# capture would then record the guess, so the record combine() later restores
# from would be wrong. Put the tails back before anything is written.
#
# Restore only, never grow: inventing bone length is a weighting repair, and a
# texture pass has no business changing the rig it was handed.
imported = [bpy.data.objects[n]
            for n in sorted(set(bpy.data.objects.keys()) - before)]
dropped_shapes = []
rig_fixed = {}
if not blended:
    # Only glTF invents the widget and only glTF loses the tails; a .blend
    # arrives with both intact and is left exactly as its author saved it.
    imported, dropped_shapes = bgate_drop_shapes(imported)
    rig_fixed = bgate_rig_fix(imported, P.get("rest") or {}, grow=False)

report = {"materials": [], "unwrapped": [], "slots": [], "wired": {},
          "dropped_shapes": dropped_shapes,
          "rig_restored": rig_fixed.get("restored") or {},
          "colorspaces": {}, "alpha": P["alpha"], "refused": "",
          "maps": {k: os.path.basename(v["path"]) for k, v in P["maps"].items()}}


def say(detail):
    """Print the findings BEFORE raising. The runner captures stdout even when
    the script dies, and it skips the .glb export when it does, so a refusal
    reports what it saw and writes no half-textured asset."""
    report["detail"] = detail
    print("BGATE_TEXTURE:" + json.dumps(report))


def load(kind):
    """One map, in the colour space its DATA needs.

    THIS IS THE HALF EVERYONE FORGETS. A roughness or normal map is measurement,
    not colour: read as sRGB it gets the display transfer curve applied on the
    way in, so every value is wrong, a 0.5 roughness lands near 0.21 and the
    surface reads far glossier than it was authored. Only the maps that feed a
    COLOUR socket stay sRGB.
    """
    spec = P["maps"][kind]
    image = bpy.data.images.load(spec["path"], check_existing=True)
    try:
        image.colorspace_settings.name = spec["colorspace"]
    except Exception as exc:
        report.setdefault("colorspace_errors", []).append("%s: %s" % (kind, exc))
    report["colorspaces"][kind] = image.colorspace_settings.name
    return image


images = {kind: load(kind) for kind in P["maps"]}


def node_for(tree, bsdf, label, row):
    for existing in tree.nodes:
        if existing.type == "TEX_IMAGE" and existing.label == label:
            return existing
    node = tree.nodes.new("ShaderNodeTexImage")
    node.label = label
    node.location = (bsdf.location.x - 600, bsdf.location.y - row * 300)
    return node


def principled(tree):
    """The glTF importer does not always leave the node called 'Principled
    BSDF', an imported material can carry a renamed one, and looking it up by
    name only is how a texture run reports success having wired nothing."""
    node = tree.nodes.get("Principled BSDF")
    if node is not None and node.type == "BSDF_PRINCIPLED":
        return node
    for candidate in tree.nodes:
        if candidate.type == "BSDF_PRINCIPLED":
            return candidate
    return None


def wire(material):
    material.use_nodes = True
    tree = material.node_tree
    bsdf = principled(tree)
    if bsdf is None:
        return []
    done = []
    for row, (kind, image) in enumerate(sorted(images.items())):
        socket, label = P["sockets"][kind]
        if socket not in bsdf.inputs:
            continue
        node = node_for(tree, bsdf, label, row)
        node.image = image
        if kind == "normal":
            mapper = None
            for existing in tree.nodes:
                if existing.type == "NORMAL_MAP" and existing.label == "BGateNormalMap":
                    mapper = existing
                    break
            if mapper is None:
                mapper = tree.nodes.new("ShaderNodeNormalMap")
                mapper.label = "BGateNormalMap"
                mapper.location = (node.location.x + 300, node.location.y)
            mapper.inputs["Strength"].default_value = P["normal_strength"]
            tree.links.new(node.outputs["Color"], mapper.inputs["Color"])
            tree.links.new(mapper.outputs["Normal"], bsdf.inputs[socket])
        else:
            tree.links.new(node.outputs["Color"], bsdf.inputs[socket])
        if kind == "emission" and "Emission Strength" in bsdf.inputs:
            if not bsdf.inputs["Emission Strength"].default_value:
                bsdf.inputs["Emission Strength"].default_value = 1.0
        done.append(kind)

    # --- alpha: the link that decides whether glTF says OPAQUE ---------------
    #
    # MEASURED (Blender 4.5, io_scene_gltf2): the exporter reads the ALPHA
    # SOCKET'S GRAPH, not blend_method or surface_render_method. Both of those
    # were set every which way and the exported alphaMode never moved.
    #   Alpha unlinked                              -> (no alphaMode) = OPAQUE
    #   image Alpha -> BSDF Alpha                   -> alphaMode BLEND
    #   image Alpha -> Math GREATER_THAN -> Alpha    -> alphaMode MASK,
    #                                                   alphaCutoff = threshold
    # A keyed decal wants MASK: BLEND is order-dependent and makes a logo on a
    # cap sort against the cap it is glued to.
    base = None
    for existing in tree.nodes:
        if existing.type == "TEX_IMAGE" and existing.label == P["sockets"]["base_color"][1]:
            base = existing
            break
    if "Alpha" in bsdf.inputs:
        for link in list(bsdf.inputs["Alpha"].links):
            tree.links.remove(link)
        for existing in [n for n in tree.nodes if n.label == "BGateAlphaClip"]:
            tree.nodes.remove(existing)
        bsdf.inputs["Alpha"].default_value = 1.0
        if base is not None and P["alpha"] in ("clip", "blend"):
            if P["alpha"] == "clip":
                clip = tree.nodes.new("ShaderNodeMath")
                clip.label = "BGateAlphaClip"
                clip.operation = "GREATER_THAN"
                clip.inputs[1].default_value = P["alpha_cutoff"]
                clip.location = (bsdf.location.x - 250, bsdf.location.y - 400)
                tree.links.new(base.outputs["Alpha"], clip.inputs[0])
                tree.links.new(clip.outputs[0], bsdf.inputs["Alpha"])
            else:
                tree.links.new(base.outputs["Alpha"], bsdf.inputs["Alpha"])
            done.append("alpha:" + P["alpha"])

    # Viewport/EEVEE only, the export does not read these (see above), but a
    # material that looks opaque when a human opens the .blend to check is its
    # own bug report.
    for attr, value in (("surface_render_method",
                         "BLENDED" if P["alpha"] == "blend" else "DITHERED"),
                        ("blend_method",
                         {"blend": "BLEND", "clip": "CLIP"}.get(P["alpha"], "OPAQUE"))):
        try:
            setattr(material, attr, value)
        except Exception:
            pass
    try:
        material.use_backface_culling = bool(P["backface_cull"])
    except Exception:
        pass
    return done


meshes = [o for o in bpy.context.scene.objects if o.type == "MESH"]

# COUNTED BEFORE THE FALLBACK MATERIALS ARE INVENTED. The ambiguity that
# matters is skin/eye/mouth, surfaces somebody AUTHORED as different. Grey
# placeholders this call created a line later are not a distinction anybody
# made, and refusing over them would break every untextured layer.
authored = set()
for obj in meshes:
    for slot in obj.data.materials:
        if slot is not None:
            authored.add(slot.name)

for obj in meshes:
    # NO UVs MEANS NO TEXTURE. A layer modelled without an unwrap silently
    # ignores every map you give it, which looks exactly like the texture
    # having failed to generate.
    if not obj.data.uv_layers:
        bg_unwrap(obj)
        report["unwrapped"].append(obj.name)
    if not obj.data.materials:
        bg_mat(obj, obj.name + "_mat", (0.8, 0.8, 0.8))

slots = {}
for obj in meshes:
    for slot in obj.data.materials:
        if slot is not None:
            slots[slot.name] = slot
report["slots"] = sorted(slots)
report["authored"] = sorted(authored)

wanted = P["material"]
if wanted:
    chosen = [slots[wanted]] if wanted in slots else []
    if not chosen:
        # ONE NAMED MATERIAL THAT MATCHED NOTHING IS A FAILED RUN. It used to
        # texture nothing, export a copy of the input and report ok=True, which
        # is the most expensive kind of success there is.
        report["refused"] = "no_such_material"
        say("material %r is not on this model (slots: %s)"
            % (wanted, ", ".join(report["slots"]) or "none"))
        raise RuntimeError("material %r is not on this model; it has %s"
                           % (wanted, ", ".join(report["slots"]) or "no materials"))
elif len(authored) > 1 and not P["all_slots"]:
    # ONE IMAGE ON EVERY SLOT IS NOT TEXTURING, IT IS A STAMP. A body layer
    # with skin/eye/mouth slots got the identical map on all three and shipped.
    report["refused"] = "ambiguous_material"
    say("%d authored material slots and no material named" % len(authored))
    raise RuntimeError(
        "this model has %d material slots (%s), name one with material=, or "
        "pass all_slots=True if the same maps really belong on every surface"
        % (len(authored), ", ".join(report["authored"])))
else:
    chosen = list(slots.values())

for material in chosen:
    kinds = wire(material)
    if kinds:
        report["materials"].append(material.name)
        report["wired"][material.name] = kinds

report["materials"] = sorted(set(report["materials"]))
say("wired %d material(s)" % len(report["materials"]))
'''


ALPHA_MODES = ("auto", "opaque", "clip", "blend")


def _has_transparency(path: Path) -> Optional[bool]:
    """Does this image actually carry transparent pixels? None = cannot tell.

    An RGBA file is not the same thing as a transparent one, and the difference
    decides whether the exported material claims MASK or OPAQUE. Guessing from
    the channel count marks every fully-opaque PNG as cut-out, which costs a
    render pass in the engine for nothing.
    """
    from PIL import Image
    try:
        with Image.open(path) as im:
            if im.mode not in ("RGBA", "LA", "PA") and "transparency" not in im.info:
                return False
            alpha = im.convert("RGBA").getchannel("A")
            return alpha.getextrema()[0] < 255
    except Exception:                                          # noqa: BLE001
        return None


def apply_texture(model: str | os.PathLike[str],
                  image: str | os.PathLike[str] | None,
                  out_path: str | os.PathLike[str], *, material: str = "",
                  all_slots: bool = False,
                  roughness: str | os.PathLike[str] | None = None,
                  metallic: str | os.PathLike[str] | None = None,
                  normal: str | os.PathLike[str] | None = None,
                  emission: str | os.PathLike[str] | None = None,
                  normal_strength: float = 1.0,
                  alpha: str = "auto", alpha_cutoff: float = 0.5,
                  backface_cull: Optional[bool] = None, decal: bool = False,
                  timeout: int = 240) -> dict:
    """Put generated maps on a layer's material and re-export it.

    THE MISSING HALF OF THE LAYERED PATH. Measured on the first real character
    run: the assembled asset carried 21 materials and ZERO images, every
    surface a flat colour an agent typed, because nothing connected the image
    adapter to the 3D layers. A flat colour is a blocking-in tool; the shipped
    surface is a generated texture, conditioned on the same pinned references
    every 2D asset in the project is conditioned on.

    ``image`` is the albedo/base colour map and is what the one-argument call
    has always meant. The rest are optional and each drives its own BSDF input:

        roughness   how glossy, per texel. WITHOUT IT EVERY SURFACE IS THE
                    SAME PLASTIC: the kit types rough=0.6, metal=0.0, so cloth,
                    leather, skin and steel all ship as one 0.6 dielectric and
                    the only thing that varies across an asset is its colour.
        metallic    0 for dielectrics, 1 for bare metal. Rarely a gradient.
        normal      tangent-space normals, through a Normal Map node.
        emission    what glows. Feeds Emission Color and lifts strength to 1.

    Every one of those is DATA, not colour, and is loaded Non-Color, see
    load() in the script for what sRGB does to a roughness value. ``image`` and
    ``emission`` feed colour sockets and stay sRGB.

    ``alpha``   auto | opaque | clip | blend. ``auto`` inspects the base image
                and picks clip when it actually has transparent pixels, which
                is what makes a keyed decal export as alphaMode MASK instead of
                a solid rectangle of key colour glued over the cap.
    ``decal``   shorthand for a conformed logo: implies backface culling.

    ``material`` names ONE slot. It is required whenever the model carries more
    than one AUTHORED material, because the same map on every slot of a body
    layer paints skin, eyes and mouth with one image and calls it textured;
    pass all_slots=True to say you meant it. (Grey placeholder materials this
    call invents for a mesh that had none do not count, nobody authored that
    distinction.) A named material that matches no slot is a FAILURE
    (ok=False), not an empty ``textured`` list beside a cheerful ok=True.

    Meshes without UVs are unwrapped first, otherwise the map is attached and
    silently ignored, which reads as the texture having failed.
    """
    src = Path(model)
    if not src.is_file():
        raise FileNotFoundError(f"no such model: {src}")
    if alpha not in ALPHA_MODES:
        raise ValueError(f"alpha must be one of {ALPHA_MODES}, got {alpha!r}")

    supplied = {"base_color": image, "roughness": roughness,
                "metallic": metallic, "normal": normal, "emission": emission}
    maps: dict[str, dict] = {}
    for kind, given in supplied.items():
        if given in (None, ""):
            continue
        path = Path(given)
        if not path.is_file():
            label = "texture" if kind == "base_color" else kind
            raise FileNotFoundError(f"no such {label} image: {path}")
        maps[kind] = {
            "path": str(path.resolve()),
            # sRGB ONLY WHERE THE DATA IS A COLOUR. Emission is a colour too;
            # loading it Non-Color would strip the transfer curve off pixels
            # that were authored with one and darken the glow.
            "colorspace": "sRGB" if kind in ("base_color", "emission") else "Non-Color",
        }
    if not maps:
        raise ValueError("apply_texture needs at least one map, pass an image, "
                         "or a roughness/metallic/normal/emission map")

    mode = alpha
    if mode == "auto":
        keyed = _has_transparency(Path(maps["base_color"]["path"])) if "base_color" in maps else False
        mode = "clip" if keyed else "opaque"

    inherited = read_layer_record(src)
    payload = {
        "model": str(src.resolve()),
        "material": material,
        "all_slots": bool(all_slots),
        "maps": maps,
        "sockets": {k: list(v) for k, v in _MAP_SOCKETS.items()},
        "alpha": mode,
        "alpha_cutoff": float(alpha_cutoff),
        "normal_strength": float(normal_strength),
        "backface_cull": bool(decal if backface_cull is None else backface_cull),
        # What glTF could not carry about this layer's rig, if the run that
        # exported it wrote the record down. See _RIG_SOURCE.
        "rest": inherited.get("armatures") or {},
    }
    script = ("import json\n" + _RIG_SOURCE + "\n" +
              _TEXTURE_SCRIPT.replace("__PAYLOAD__", json.dumps(payload)))
    result = run_script(script, export_glb=str(out_path), timeout=timeout,
                        record=False)

    report = _marked(result, "BGATE_TEXTURE:")
    textured = report.get("materials") or []
    refused = report.get("refused") or ""
    ok = bool(result.get("ok")) and not refused and bool(textured)
    error = result.get("error")
    if not ok and not error:
        error = ("no material was textured, the model's slots are %s"
                 % (", ".join(report.get("slots") or []) or "empty"))

    got = {**result,
           "ok": ok,
           "error": error,
           "textured": textured,
           "unwrapped": report.get("unwrapped") or [],
           "slots": report.get("slots") or [],
           "authored": report.get("authored") or [],
           "wired": report.get("wired") or {},
           "maps": report.get("maps") or {},
           "colorspaces": report.get("colorspaces") or {},
           "alpha": mode,
           "refused": refused,
           "rig_restored": report.get("rig_restored") or {},
           "dropped_shapes": report.get("dropped_shapes") or [],
           "out_path": str(Path(out_path).resolve())}
    note = _artifact_note(out_path)
    if note:
        got["artifact_note"] = note
    if ok:
        # Carry the layer's own record forward. The textured .glb is what
        # combine() is handed, so without this the assembled manifest would
        # know the surface and forget the script that built the geometry.
        merge_layer_record(out_path, {
            "script": inherited.get("script", ""),
            "kit": inherited.get("kit", True),
            "textured_from": str(src.resolve()),
            "material": material,
            "textures": {kind: spec["path"] for kind, spec in maps.items()},
            "colorspaces": got["colorspaces"],
            "alpha": mode,
            "textured_at": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()),
        })
    return got


# How much of a render may be pure white before it is called blown out, and how
# dark the mean may go before it is called black.
#
# THIS IS THE LOOK-BACK MADE MECHANICAL. Measured: four turnaround renders of a
# correctly-coloured model (purple 0.40/0.11/0.64, teal 0.04/0.72/0.74) came out
# white and pastel because the lights were far too hot, and were reported as
# finished without anybody opening them. The model was fine. The render was not,
# and nothing in the pipeline could tell the difference.
#
# THESE FRACTIONS ARE OF THE SUBJECT, NOT OF THE FRAME. Run over the whole
# image they measure the BACKGROUND: this rig paints an opaque linear
# (0.28, 0.29, 0.32) x 0.6, which encodes to about 114/255, and a humanoid
# covers 15-25% of a portrait frame. A figure blown to solid white therefore
# scored blown ~0.20 against a 0.35 threshold and PASSED, and mean could never
# fall to 24 because a pure-black render still scored ~97. So the verdict is
# taken from a matte pass rendered with film_transparent, over the pixels with
# alpha > 0 and nothing else.
BLOWN_FRACTION = 0.35
DARK_MEAN = 24.0

# Luma hides a railed channel: saturated (255, 0, 0) scores 76 and reads as
# perfectly exposed while every bit of red detail is gone. So a second term
# counts subject pixels with ANY channel at the ceiling.
CLIPPED_FRACTION = 0.5
CLIP_LEVEL = 250

# Below this share of the frame there is effectively nothing in shot. The
# failure it catches: a subject whose centre is metres off the world origin,
# framed by a camera that only ever centred Z, rendering an empty background
# that then passed every exposure test there was.
MIN_SUBJECT_FRACTION = 0.002

_TURNAROUND_SCRIPT = r'''
import bpy, math, os

P = __PAYLOAD__
bg_wipe()
path = P["model"]
if path.lower().endswith(".blend"):
    with bpy.data.libraries.load(path, link=False) as (src, dst):
        dst.objects = list(src.objects)
    for obj in dst.objects:
        if obj is not None:
            bpy.context.scene.collection.objects.link(obj)
else:
    bpy.ops.import_scene.gltf(filepath=path)

# THE IMPORTER'S OWN JUNK IS NOT THE SUBJECT. MEASURED (Blender 4.5): importing
# any .glb that carries an armature makes io_scene_gltf2 build a bone custom
# shape, a 2x2x2 "Icosphere" at the world ORIGIN, linked into the scene with
# hide_render False and NO PARENT. On a combine() product that is the only
# parentless mesh in the file, so the old pivot rotated it and nothing else; it
# also dragged the subject's bounding box back to the origin and rendered a grey
# ball over the top of the character.
shapes = set()
for rig in [o for o in bpy.context.scene.objects if o.type == "ARMATURE"]:
    for posed in rig.pose.bones:
        if posed.custom_shape is not None:
            shapes.add(posed.custom_shape.name)
            posed.custom_shape.hide_render = True

meshes = [o for o in bpy.context.scene.objects
          if o.type == "MESH" and o.name not in shapes]
if not meshes:
    raise RuntimeError("nothing to render, the model imported no meshes")

# Frame the subject from its own bounds. A fixed camera distance renders a
# thumbnail of a giant or a crop of a doll depending on the export scale.
lo = [1e9, 1e9, 1e9]
hi = [-1e9, -1e9, -1e9]
for obj in meshes:
    for corner in obj.bound_box:
        world = obj.matrix_world @ Vector(corner)
        for i in range(3):
            lo[i] = min(lo[i], world[i])
            hi[i] = max(hi[i], world[i])
centre = Vector([(lo[i] + hi[i]) / 2.0 for i in range(3)])
height = max(hi[2] - lo[2], 1e-3)
width = max(hi[0] - lo[0], hi[1] - lo[1], 1e-3)
reach = max(height, width)

# The eight bbox corners RELATIVE TO THE CENTRE, the frustum fit below needs
# them rotated per angle, and only the offsets rotate.
corners = [Vector((x, y, z)) - centre
           for x in (lo[0], hi[0]) for y in (lo[1], hi[1]) for z in (lo[2], hi[2])]

pivot = bpy.data.objects.new("BGatePivot", None)
bpy.context.scene.collection.objects.link(pivot)
pivot.location = centre
# matrix_world is a cache: without this the inverse taken below is the identity
# of a pivot that has not moved yet, and every child gets displaced by the whole
# of `centre`. MEASURED on a subject centred at (3, -5): three of four frames
# came back empty because the model had been shoved to (6, -10).
bpy.context.view_layer.update()

# PARENT THE ANCESTOR, NOT THE MESH. Only parentless meshes used to join the
# pivot, and a combine() product re-imports under an "Assembled" root, with its
# deforming layers parented to an armature, so NO mesh is parentless, nothing
# joined the pivot, and all four "angles" came back byte-identical fronts. Walk
# up to whatever sits at the top, whatever type it is.
tops = []
for obj in meshes:
    top = obj
    while top.parent is not None:
        top = top.parent
    if top is not pivot and top.name not in [t.name for t in tops]:
        tops.append(top)
for obj in tops:
    obj.parent = pivot
    obj.matrix_parent_inverse = pivot.matrix_world.inverted()
bpy.context.view_layer.update()

res_x, res_y = P["size"]
cam_data = bpy.data.cameras.new("BGateCam")
# Pin the sensor fit: with AUTO, cam.angle means the horizontal FOV on a
# landscape render and the vertical one on a portrait render, and the frustum
# maths below would silently mean a different thing per resolution.
cam_data.sensor_fit = "HORIZONTAL"
cam_data.angle = math.radians(P["fov"])
fov_h = cam_data.angle
fov_v = 2.0 * math.atan(math.tan(fov_h / 2.0) * float(res_y) / float(res_x))
cam = bpy.data.objects.new("BGateCam", cam_data)
bpy.context.scene.collection.objects.link(cam)
cam.rotation_euler = (math.radians(90), 0, 0)
bpy.context.scene.camera = cam


def frame_at(degrees):
    """Camera distance that FITS the subject at this angle, from the centre.

    A rotated bounding box is wider than an axis-aligned one, up to 1.41x
    against the 1.15x of visible width the old fixed 2.4x reach bought, which
    is why the 45 degree view was the one that came back cropped.
    """
    turn = math.radians(degrees)
    cos_t, sin_t = math.cos(turn), math.sin(turn)
    half_w = max(abs(c.x * cos_t - c.y * sin_t) for c in corners)
    half_h = max(abs(c.z) for c in corners)
    depth = max(abs(c.x * sin_t + c.y * cos_t) for c in corners)
    fit = max(half_w / math.tan(fov_h / 2.0), half_h / math.tan(fov_v / 2.0))
    return fit * P["margin"] + depth


# Three-point lighting at MODEST energy, scaled to the subject, PLACED AROUND
# THE SUBJECT. Everything here used to be measured from the world origin with X
# hardcoded to 0, so a model exported centred on (3, -5, 0), which is what any
# asset authored beside its neighbours looks like, was lit and framed several
# metres from where it actually was.
def lamp(name, offset, energy, size):
    data = bpy.data.lights.new(name, type="AREA")
    data.energy = energy
    data.size = size
    obj = bpy.data.objects.new(name, data)
    bpy.context.scene.collection.objects.link(obj)
    obj.location = centre + Vector(offset)
    direction = (centre - obj.location).normalized()
    obj.rotation_euler = direction.to_track_quat("-Z", "Y").to_euler()
    return obj


# ENERGY GOES AS REACH SQUARED. The lamps stand off at a distance proportional
# to reach, so irradiance falls as 1/reach**2 and a power that rose only
# linearly made exposure a function of how big the subject was: a 0.3 m prop
# took ~360 W/m2 where a 2 m character took ~16, a 20x swing, and the old
# max(reach, 1.0) clamp froze the power outright below 1 m while the lights
# kept closing in. Squared holds irradiance constant at every scale.
power = reach * reach
lamp("Key",  (-reach * 1.6, -reach * 1.8, reach), 220 * power, reach)
lamp("Fill", (reach * 1.8, -reach * 1.2, 0.0), 90 * power, reach * 1.4)
lamp("Rim",  (0.0, reach * 2.0, reach * 0.8), 140 * power, reach)

world = bpy.context.scene.world or bpy.data.worlds.new("BGateWorld")
bpy.context.scene.world = world
world.use_nodes = True
bg = world.node_tree.nodes.get("Background")
if bg:
    bg.inputs[0].default_value = (0.28, 0.29, 0.32, 1.0)
    bg.inputs[1].default_value = 0.6

scene = bpy.context.scene
_bg_engine(scene, P["engine"])
scene.render.resolution_x, scene.render.resolution_y = res_x, res_y
scene.render.image_settings.file_format = "PNG"
scene.render.image_settings.color_mode = "RGBA"
try:
    # AgX, not Standard. Standard clips: anything over 1.0 lands on 255 and the
    # whole highlight range collapses into one flat white, which is exactly the
    # artefact these renders exist to catch. AgX rolls it off, so a hot light
    # costs contrast rather than erasing the model.
    scene.view_settings.view_transform = "AgX"
except Exception:
    try:
        scene.view_settings.view_transform = "Standard"
    except Exception:
        pass
try:
    scene.view_settings.exposure = P["exposure"]
except Exception:
    pass

written = []
for index, (label, degrees) in enumerate(P["angles"]):
    pivot.rotation_euler = (0, 0, math.radians(degrees))
    bpy.context.view_layer.update()
    distance = frame_at(degrees)
    cam.location = (centre.x, centre.y - distance, centre.z)
    bpy.context.view_layer.update()

    out = os.path.join(P["out_dir"], "%s_%s.png" % (P["stem"], label))
    scene.render.film_transparent = False
    scene.render.filepath = out
    bpy.ops.render.render(write_still=True)

    # The MATTE PASS: the same frame with no background, so the exposure
    # verdict is computed over the subject's own pixels. Judging the composite
    # measures the backdrop, which is a constant nobody is worried about.
    matte = os.path.join(P["out_dir"], "%s_%s_matte.png" % (P["stem"], label))
    scene.render.film_transparent = True
    scene.render.filepath = matte
    bpy.ops.render.render(write_still=True)
    scene.render.film_transparent = False

    written.append({"label": label, "degrees": degrees, "path": out,
                    "matte": matte, "distance": round(distance, 4)})

print("BGATE_TURNAROUND:" + json.dumps(
    {"renders": written, "reach": reach,
     "centre": [round(v, 4) for v in centre]}))
'''

# THE LABEL IS A CLAIM ABOUT THE FACE, NOT ABOUT THE PIVOT.
#
# The rig above is fixed: the camera stands at -Y looking toward +Y, and the
# PIVOT turns the subject by `degrees` about Z. So the label that renders the
# face is whichever rotation brings the base's forward axis round to -Y.
#
# The base faces +Y (see BG_FORWARD in _blender_base, Blender +Y is glTF -Z,
# which is what Godot calls forward), so that rotation is 180, not 0. These
# used to be 0/45/90/180 against a base that faced -Y; every angle here is the
# old one plus 180, which is exactly what a base turned to face the other way
# needs and nothing else. frame_at() is unchanged and cannot notice: the bbox
# offsets it fits to are symmetric about the centre, so frame_at(d + 180)
# returns the same distance frame_at(d) did.
#
# LEFT UNLABELLED ON PURPOSE: "side" is one side, the same one it always was -
# 270 shows the figure's right, because 90 did.
TURNAROUND_ANGLES = (("front", 180), ("threequarter", 225), ("side", 270),
                     ("back", 0))


def _exposure_report(path: Path) -> dict:
    """Is this render legible, or is it a white sheet nobody looked at?

    MEASURED OVER THE SUBJECT. Given a matte pass (film_transparent), the
    statistics run only over pixels with alpha > 0; given an image with no
    transparency at all, every pixel is the subject and the numbers mean what
    they always did. See BLOWN_FRACTION for why the difference decides the
    verdict rather than shading it.
    """
    from PIL import Image
    try:
        with Image.open(path) as im:
            pixels = list(im.convert("RGBA").get_flattened_data())
    except Exception as exc:                                   # noqa: BLE001
        return {"checked": False, "error": str(exc)}
    if not pixels:
        return {"checked": False}

    frame = len(pixels)
    subject = [(r, g, b) for r, g, b, a in pixels if a > 0]
    covered = len(subject) / frame
    if not subject:
        return {"checked": True, "blown": 0.0, "clipped": 0.0, "mean": 0.0,
                "subject": 0.0, "ok": False,
                "verdict": "empty, nothing is in frame; the camera is not "
                           "looking at the subject"}

    # ITU-R 601, which is what PIL's own convert('L') uses, the thresholds
    # here were calibrated against those numbers.
    luma = [0.299 * r + 0.587 * g + 0.114 * b for r, g, b in subject]
    total = len(subject)
    blown = sum(1 for v in luma if v >= CLIP_LEVEL) / total
    clipped = sum(1 for r, g, b in subject if max(r, g, b) >= CLIP_LEVEL) / total
    mean = sum(luma) / total

    verdict = ""
    if covered < MIN_SUBJECT_FRACTION:
        verdict = (f"almost nothing in frame, the subject covers {covered:.2%} "
                   "of it; the camera is framing empty space")
    elif blown >= BLOWN_FRACTION:
        verdict = (f"blown out, {blown:.0%} of the SUBJECT is pure white; the "
                   "lights are too hot and the colours in the model are not "
                   "what you are looking at")
    elif clipped >= CLIPPED_FRACTION:
        verdict = (f"clipped, {clipped:.0%} of the subject has a colour channel "
                   "railed at full; that detail is gone even where the overall "
                   "brightness looks reasonable")
    elif mean <= DARK_MEAN:
        verdict = f"too dark to read, mean subject luminance {mean:.0f}/255"
    return {"checked": True, "blown": round(blown, 3), "clipped": round(clipped, 3),
            "mean": round(mean, 1), "subject": round(covered, 4),
            "ok": not verdict, "verdict": verdict}


def turnaround(model: str | os.PathLike[str], out_dir: str | os.PathLike[str], *,
               stem: str = "turnaround", angles=TURNAROUND_ANGLES,
               size=(640, 960), engine: str = "BLENDER_EEVEE_NEXT",
               exposure: float = 0.0, fov: float = 40.0, margin: float = 1.25,
               timeout: int = 480) -> dict:
    """Render a model from N angles under a fixed three-point rig, and JUDGE it.

    Every agent that renders a turnaround invents its own camera and lights, and
    the failure mode is always the same direction: too much light, a white
    figure, and a report of success written without opening the file. The rig
    here is scaled to the subject's own bounding box, PLACED AROUND ITS CENTRE,
    and every frame comes back with a blown-out/too-dark verdict attached,
    measured over the subject rather than over the backdrop.

    Each angle writes two files: ``path``, the frame to look at, and ``matte``,
    the same frame on transparent film that the verdict is computed from.

    ``fov``      horizontal field of view in degrees; the distance per angle is
                 fitted to it, so the rotated three-quarter view does not crop.
    ``margin``   headroom on that fit. 1.0 is edge-to-edge.
    ``angles``   ``[(label, degrees), ...]``. The degrees turn the SUBJECT, not
                 the camera, and "front" is 180 because the base faces +Y, see
                 TURNAROUND_ANGLES. Pass your own only for a model that does
                 not follow the base's facing.

    ``ok`` is False when any frame fails its exposure check, which is the whole
    point: a render nobody can read must not pass as a finished one. When it is
    False, ``error`` SAYS WHICH FRAMES AND WHY: an ok=False carrying error=None
    is rewritten downstream into "the call failed without stating a reason",
    which turns the one mechanical stop-signal this function has into what looks
    like a broken tool.
    """
    src = Path(model)
    if not src.is_file():
        raise FileNotFoundError(f"no such model: {src}")
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)

    payload = {"model": str(src.resolve()), "out_dir": str(out.resolve()),
               "stem": stem, "engine": engine, "exposure": float(exposure),
               "fov": float(fov), "margin": float(margin),
               "size": [int(size[0]), int(size[1])],
               "angles": [[str(a[0]), float(a[1])] for a in angles]}
    script = ("import json\nfrom mathutils import Vector\n" + ENGINE_SHIM +
              _TURNAROUND_SCRIPT.replace("__PAYLOAD__", json.dumps(payload)))
    if engine in GPU_ENGINES:
        timeout = max(timeout, COLD_START_TIMEOUT)
    result = run_script(script, engine=engine, out_dir=str(out), timeout=timeout)

    report = _marked(result, "BGATE_TURNAROUND:")
    renders = []
    for entry in report.get("renders") or []:
        path = Path(entry["path"])
        matte = Path(entry.get("matte") or entry["path"])
        renders.append({**entry, "exists": path.is_file(),
                        **_exposure_report(matte if matte.is_file() else path)})
    unreadable = [r for r in renders if r.get("checked") and not r.get("ok")]
    ok = bool(result.get("ok")) and not unreadable and bool(renders)

    error = result.get("error")
    if not ok and not error:
        if not renders:
            error = ("no frames came back, the render script produced no "
                     "turnaround report")
        else:
            error = "%d of %d frames unreadable: %s" % (
                len(unreadable), len(renders),
                "; ".join("%s: %s" % (r.get("label") or "?",
                                      r.get("verdict") or "no verdict")
                          for r in unreadable))
    return {**result, "renders": renders, "unreadable": unreadable,
            "centre": report.get("centre") or [], "ok": ok, "error": error}


def _marked(result: dict, mark: str) -> dict:
    """Pull one marked JSON line out of a run's stdout."""
    for line in (result.get("print") or "").splitlines():
        if line.startswith(mark):
            try:
                return json.loads(line[len(mark):])
            except ValueError:
                return {}
    return {}


def combine(parts: list, out_path: str | os.PathLike[str], *,
            root_name: str = "Assembled", rig: str = "",
            timeout: int = 300) -> dict:
    """Assemble separately-modelled layers into one rigged, exported asset.

    ``parts`` is the layer list, in assembly order. Each entry is a path, or a
    dict::

        {"path": "out/uniform.glb",     # .glb / .gltf / .blend
         "name": "uniform",             # how it is reported and referenced
         "at": [0, 0, 0],               # offset applied to the part's roots
         "rotate": [0, 0, 0],           # degrees
         "scale": 1.0,                  # number, or [x, y, z]
         "bind": "deform",              # deform | bone:<Name> | none
         "decal_on": "cap"}             # conform to that layer's surface

    ``rig`` names the layer holding the armature everything binds to. Without
    it nothing is bound and the result is a static assembly, which is a
    legitimate answer for a prop and the wrong one for a character.

    Returns the run result plus ``parts`` (per layer: its objects, tris, and how
    it bound), ``checks`` (the failures worth catching before the engine does),
    and ``warnings``. A layer that imported nothing, failed to bind, or carries
    unweighted vertices is NAMED, the whole reason to model in layers is that
    a bad one can be re-run alone, which needs knowing which one it was.
    """
    checked = _check_parts(parts)
    warnings: list[str] = []
    if len(checked) > MAX_LAYERS:
        warnings.append(
            f"{len(checked)} layers is above the planning ceiling of {MAX_LAYERS}, "
            "assembling anyway, but a subject that needs this many is usually two "
            "assets, and every extra layer is another generation somebody paid for")
    if rig and rig not in [p["name"] for p in checked]:
        raise ValueError(
            f"rig={rig!r} is not one of the parts "
            f"({', '.join(p['name'] for p in checked)})")
    if not rig and any(p["bind"] != "none" for p in checked):
        # Binding without a rig is the caller believing the asset animates when
        # it cannot. Say so here rather than shipping a static character.
        warnings.append("layers ask to bind but no rig was named, nothing will "
                        "deform; pass rig=<the layer holding the armature>")

    # Each layer's own record, read BEFORE the run: it carries the bone tails
    # glTF threw away, and the import inside the script needs them in hand.
    records = {part["name"]: read_layer_record(part["path"]) for part in checked}
    sent = [{**part, "rest": records[part["name"]].get("armatures") or {}}
            for part in checked]

    payload = {"root": root_name, "parts": sent, "rig": rig,
               "decal_offset": DECAL_OFFSET,
               "decal_offset_ratio": DECAL_OFFSET_RATIO,
               "decal_edge_ratio": DECAL_EDGE_RATIO,
               "decal_tolerance_ratio": DECAL_TOLERANCE_RATIO,
               "decal_max_subdivisions": DECAL_MAX_SUBDIVISIONS}
    script = _RIG_SOURCE + "\n" + _COMBINE_SCRIPT.replace("__PAYLOAD__",
                                                          json.dumps(payload))

    result = run_script(script, export_glb=str(out_path), timeout=timeout,
                        record=False)

    report = _marked(result, _PARTS_MARK)

    # Join the script's ownership map to the runner's per-object stats, so a
    # layer reports its own tri count rather than the caller reading a scene
    # total and guessing which layer blew the budget.
    stats = {o["name"]: o for o in (result.get("scene") or {}).get("objects") or []}
    owned = report.get("owned") or {}
    bound = report.get("bound") or {}
    layers = []
    for part in checked:
        objects = owned.get(part["name"], [])
        # Whatever the layer's own file remembers about how it was made: the
        # bpy script run_script exported it from, and the maps apply_texture
        # put on it. Folded in HERE, because after a sweep the layer file is
        # gone and this manifest is the only surviving copy.
        record = records[part["name"]]
        layers.append({
            "name": part["name"],
            # The file this layer came from, kept so a sweep knows exactly
            # which intermediates belong to THIS run and a re-run knows which
            # single layer to rebuild.
            "source": part["path"],
            # THE PLACEMENT ARGUMENTS, not just the file. Without these the
            # manifest cannot rebuild the asset: a layer put back at the origin,
            # unrotated and unscaled, is a different asset.
            "at": part["at"],
            "rotate": part["rotate"],
            "scale": part["scale"],
            "bind": part["bind"],
            "objects": objects,
            "tris": sum(int(stats.get(n, {}).get("tris") or 0) for n in objects),
            "meshes": sum(1 for n in objects if stats.get(n, {}).get("type") == "MESH"),
            "bound": bound.get(part["name"], "none"),
            "decal_on": part["decal_on"],
            "imported": bool(objects),
            "is_rig": part["name"] == rig,
            "textures": record.get("textures") or {},
            "textured_from": record.get("textured_from") or "",
            "script": record.get("script") or "",
        })

    missing = [layer["name"] for layer in layers if not layer["imported"]]
    if missing:
        warnings.append(f"layer(s) imported nothing: {', '.join(missing)}")

    checks = list(report.get("checks") or [])
    checks += _promoted_issues(result, owned, warnings)
    ok, blocking = _shippable(report, checks, warnings)

    got = {**result,
           "parts": layers,
           "armature": report.get("armature") or "",
           "checks": checks,
           "notes": report.get("notes") or [],
           "warnings": warnings,
           "materials": report.get("materials") or [],
           "images": report.get("images") or [],
           "rig": rig,
           "root_name": root_name,
           "ok": bool(result.get("ok")) and ok,
           "layers": len(layers)}
    if blocking and not got.get("error"):
        got["error"] = ("assembled, but the result is not an asset: "
                        + " and ".join(blocking))
    note = _artifact_note(out_path)
    if note:
        got["artifact_note"] = note
    got["manifest"] = write_manifest(out_path, got, recipe=checked)
    return got


# The wording turnaround's caller already uses when frames land outside the
# project. SAME SENTENCE ON PURPOSE: an assembled .glb and a textured layer are
# registered by exactly the same machinery, fail to register for exactly the
# same reason, and used to say nothing at all about it, so an agent got a
# cheerful ok=True over an asset no reviewer would ever be shown.
ARTIFACT_NOTE = (
    "no artifact can be registered for this file, out_path is outside the "
    "project root, so art QA and the dashboard cannot see it; write it into "
    "the project to put it on the ledger")


def _artifact_note(out_path: str | os.PathLike[str]) -> str:
    """``ARTIFACT_NOTE`` when this output cannot be put on the ledger, else "".

    Containment is decided the way the rest of Builders Gate decides it -
    BGATE_ROOT if the caller set one, otherwise the nearest ``.bgate`` walking
    up from the file's own directory. Never raises and never guesses: with
    bgate_core absent the adapter is being used standalone, there is no ledger
    to miss, and a note about one would be noise.
    """
    try:
        from bgate_core.store.db import resolve_root
    except Exception:                                          # noqa: BLE001
        return ""
    try:
        target = Path(out_path).resolve()
        hint = os.environ.get("BGATE_ROOT") or ""
        root = Path(hint).resolve() if hint else resolve_root(target.parent)
        if root is not None and (root == target.parent or root in target.parents):
            return ""
    except (OSError, ValueError):                              # noqa: BLE001
        return ""
    return ARTIFACT_NOTE


# The runner already measures these on every run (_blender_runner._game_readiness)
# and combine() used to drop them on the floor: `result` was merged wholesale so
# `issues` was PRESENT in the return, but nothing put them in `checks` and
# nothing put them in `warnings`, which are the two keys a caller reads. MEASURED:
# an end-to-end run reported ok=True, checks=[], warnings=[] over a .glb whose
# materials were None and whose image and texture counts were both zero.
_PROMOTED = {
    "no_material": "every surface will import as default grey",
    "no_uv": "cannot be textured at all, the map attaches and is ignored",
    "unapplied_scale": "the engine sees the wrong dimensions",
    "non_uniform_scale": "shears children and normals",
    "ngons": "triangulates unpredictably per exporter",
}


def _promoted_issues(result: dict, owned: dict, warnings: list[str]) -> list[dict]:
    """Lift the runner's game-readiness issues into checks, named by layer."""
    layer_of = {name: layer for layer, names in (owned or {}).items() for name in names}
    promoted: list[dict] = []
    counts: dict[str, int] = {}
    for issue in result.get("issues") or []:
        kind = issue.get("issue")
        if kind not in _PROMOTED:
            continue
        obj = issue.get("object") or ""
        counts[kind] = counts.get(kind, 0) + 1
        promoted.append({
            "layer": layer_of.get(obj, ""),
            "object": obj,
            "check": kind,
            "count": issue.get("count"),
            "detail": issue.get("detail") or _PROMOTED[kind],
            "fix": issue.get("fix") or "",
        })
    for kind, count in sorted(counts.items()):
        warnings.append(f"{count} object(s): {kind}, {_PROMOTED[kind]}")
    return promoted


def _shippable(report: dict, checks: list[dict], warnings: list[str]):
    """A grey untextured blob is not a finished asset. Refuse to call it one."""
    materials = report.get("materials") or []
    images = report.get("images") or []
    blocking: list[str] = []
    if not materials:
        blocking.append("the assembled scene has no materials at all")
        checks.append({"layer": "", "object": "", "check": "no_materials",
                       "detail": "nothing in the assembly carries a material",
                       "fix": "assign materials per layer, or run apply_texture"})
    if not images:
        blocking.append("no image texture reaches any material")
        checks.append({"layer": "", "object": "", "check": "no_textures",
                       "detail": "every surface is a flat colour somebody typed",
                       "fix": "generate a texture and apply_texture it onto the layer"})
    warnings.extend(blocking)
    return (not blocking), blocking


# ---------------------------------------------------------------------------
# The record, and cleaning up without erasing it
# ---------------------------------------------------------------------------
#
# A character run leaves a per-layer .glb, a .blend rig, the assembled asset and
# a set of renders, fourteen files for one request, and nothing on disk says
# which of them is the deliverable. Deleting the intermediates by hand means
# reading the directory and guessing; leaving them means every asset ships with
# its own scratch heap.
#
# The manifest answers "which of these is the thing", and it OUTLIVES the
# sweep, keeping what was built, from what, and what was removed. A cleanup that
# erases the record of the run is not cleanup, it is amnesia: the layer list is
# how you re-run one layer six months later.

MANIFEST_SUFFIX = ".manifest.json"

# What ONE layer file remembers about itself, written beside it. Distinct from
# the assembled asset's manifest on purpose: this sits next to an intermediate,
# survives being read into the manifest, and is what lets the texture step hand
# the geometry step's script forward instead of ending the chain.
LAYER_RECORD_SUFFIX = ".bgate.json"


def manifest_path(out_path: str | os.PathLike[str]) -> Path:
    target = Path(out_path)
    return target.with_name(target.name + MANIFEST_SUFFIX)


def layer_record_path(out_path: str | os.PathLike[str]) -> Path:
    target = Path(out_path)
    return target.with_name(target.name + LAYER_RECORD_SUFFIX)


def read_layer_record(out_path: str | os.PathLike[str]) -> dict:
    """What this layer file remembers, or {}. Never raises."""
    try:
        path = layer_record_path(out_path)
        if not path.is_file():
            return {}
        doc = json.loads(path.read_text(encoding="utf-8"))
        return doc if isinstance(doc, dict) else {}
    except (OSError, ValueError):
        return {}


def merge_layer_record(out_path: str | os.PathLike[str], fields: dict) -> str:
    """Update a layer's record in place. Never raises, a record that fails to
    write must not fail an export that succeeded."""
    doc = read_layer_record(out_path)
    doc.update({k: v for k, v in fields.items() if v not in (None, "")})
    doc["file"] = Path(out_path).name
    try:
        path = layer_record_path(out_path)
        path.write_text(json.dumps(doc, indent=2), encoding="utf-8")
        return str(path)
    except OSError:
        return ""


def write_manifest(out_path: str | os.PathLike[str], result: dict,
                   *, recipe: Optional[list] = None) -> str:
    """Record the run beside its output. Never raises, a manifest that fails
    to write must not fail an asset that assembled.

    THIS IS THE RE-RUN, NOT A RECEIPT. The old manifest recorded a layer's
    name, objects, tri count and source file and nothing else, so the sentence
    "re-run one layer later" was false in both directions. The placement
    arguments (``at``, ``rotate``, ``scale``, ``bind``), which layer held the
    rig, what the assembly root was called and which images went onto which
    surface were all discarded, and then sweep() deleted the sources. What
    survived could not rebuild the asset and could not even say what it had
    been. ``combine`` is now recoverable from ``recipe`` alone, see
    manifest_recipe().
    """
    target = Path(out_path)
    layers = result.get("parts") or []
    doc = {
        "asset": target.name,
        "assembled_at": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()),
        "armature": result.get("armature") or "",
        "rig": result.get("rig") or "",
        "root_name": result.get("root_name") or "",
        "ok": bool(result.get("ok")),
        # The exact normalised argument list combine() ran. Feed it back with
        # rig/root_name and you get this asset again.
        "recipe": {
            "root_name": result.get("root_name") or "",
            "rig": result.get("rig") or "",
            "parts": list(recipe if recipe is not None else []),
        },
        "layers": [{"name": p["name"], "objects": p["objects"], "tris": p["tris"],
                    "bound": p["bound"], "decal_on": p["decal_on"],
                    "source": p.get("source", ""),
                    "at": p.get("at") or [0.0, 0.0, 0.0],
                    "rotate": p.get("rotate") or [0.0, 0.0, 0.0],
                    "scale": p.get("scale", 1.0),
                    "bind": p.get("bind", "none"),
                    "is_rig": bool(p.get("is_rig")),
                    "textures": p.get("textures") or {},
                    "textured_from": p.get("textured_from") or "",
                    "script": p.get("script") or ""}
                   for p in layers],
        "checks": result.get("checks") or [],
        "warnings": result.get("warnings") or [],
        "kept": [target.name],
        "removed": [],
    }
    try:
        path = manifest_path(target)
        path.write_text(json.dumps(doc, indent=2), encoding="utf-8")
        return str(path)
    except OSError:
        return ""


def manifest_recipe(out_path: str | os.PathLike[str]) -> dict:
    """The combine() call that produced this asset, read back off its manifest.

    Returns ``{parts, rig, root_name, missing}``. ``missing`` names the layer
    sources that are no longer on disk, after a sweep that is most of them,
    which is the point: each entry carries the script that built it, so a layer
    can be rebuilt and the assembly re-run rather than guessed at.
    """
    path = manifest_path(out_path)
    if not path.is_file():
        raise FileNotFoundError(f"no manifest beside {Path(out_path).name}")
    doc = json.loads(path.read_text(encoding="utf-8"))
    recipe = doc.get("recipe") or {}
    parts = list(recipe.get("parts") or [])
    if not parts:
        # Pre-recipe manifests, and any manifest whose recipe was lost: rebuild
        # the argument list from the layer records instead of returning nothing.
        parts = [{"name": layer.get("name", ""), "path": layer.get("source", ""),
                  "at": layer.get("at") or [0.0, 0.0, 0.0],
                  "rotate": layer.get("rotate") or [0.0, 0.0, 0.0],
                  "scale": layer.get("scale", 1.0),
                  "bind": layer.get("bind", "none"),
                  "decal_on": layer.get("decal_on", "")}
                 for layer in doc.get("layers") or []]
    by_name = {layer.get("name", ""): layer for layer in doc.get("layers") or []}
    missing = []
    for part in parts:
        source = part.get("path") or ""
        if source and not Path(source).is_file():
            layer = by_name.get(part.get("name", ""), {})
            missing.append({"name": part.get("name", ""), "source": source,
                            "script": layer.get("script") or "",
                            "textures": layer.get("textures") or {}})
    return {"parts": parts,
            "rig": recipe.get("rig") or doc.get("rig") or "",
            "root_name": recipe.get("root_name") or doc.get("root_name") or "",
            "missing": missing}


def _confine(root: Path, candidate: Path) -> str:
    """Refuse a path that is not inside ``root``. Raises ValueError if it is not.

    Uses the registry's own normaliser so "inside the tree" means exactly what
    it means everywhere else in Builders Gate, including the resolution of
    ``..``, symlinks and drive-relative Windows paths, which is precisely where
    a hand-rolled ``str.startswith`` check leaks.
    """
    try:
        from bgate_core.store.assets import normalize_path
    except Exception:                                          # noqa: BLE001
        # bgate_core absent (adapter used standalone): fall back to the same
        # rule, resolved. Never fall back to no rule at all.
        resolved = candidate.resolve()
        if root not in resolved.parents:
            raise ValueError(f"{candidate} is outside the asset's tree {root}")
        return str(resolved.relative_to(root)).replace("\\", "/")
    return normalize_path(root, candidate)


def sweep(out_path: str | os.PathLike[str], *, dry_run: bool = False,
          keep_renders: bool = True) -> dict:
    """Remove a run's intermediate layer files, keeping the asset and the record.

    Reads the manifest written beside the assembled asset, so it deletes what
    THAT RUN produced and nothing else, a sweep that globs a directory takes
    the neighbouring asset's layers with it.

    Kept always: the assembled file, its manifest, the RIG layer, and (by
    default) renders. Removed: the per-layer sources listed in the manifest,
    and only those that sit INSIDE the assembled asset's own directory tree and
    carry a layer suffix. Everything else comes back under ``refused`` with the
    reason and is left alone, a manifest is an ordinary JSON file, and an
    unconfined unlink() of absolute paths read out of one is an arbitrary-delete
    primitive pointed wherever its last editor liked.

    What was removed, and what was refused, is written back into the manifest,
    so the run's history survives its files.
    """
    target = Path(out_path)
    path = manifest_path(target)
    if not path.is_file():
        raise FileNotFoundError(
            f"no manifest beside {target.name}, sweep only removes what a "
            f"recorded run produced, so there is nothing safe to do here")
    doc = json.loads(path.read_text(encoding="utf-8"))

    # THE TREE THIS SWEEP MAY TOUCH. Every candidate below is an absolute path
    # read back off a JSON file, and a manifest is an ordinary file an agent can
    # write. Unconfined, that made sweep an arbitrary-file-delete primitive
    # aimed by whoever last edited the manifest, with dry_run the only guard.
    root = target.resolve().parent
    protected = {target.resolve(), path.resolve()}
    rig = (doc.get("recipe") or {}).get("rig") or doc.get("rig") or ""

    removable, kept, refused = [], [], []

    def refuse(source: str, why: str) -> None:
        refused.append({"source": source, "reason": why})

    for layer in doc.get("layers") or []:
        source = layer.get("source") or ""
        if not source:
            continue
        candidate = Path(source)
        name = layer.get("name") or ""
        # THE RIG STAYS. It is the one layer that is not an intermediate: every
        # other layer is bound TO it, so a rebuilt layer with a deleted armature
        # can never be re-combined and the character is finished forever.
        if name and (name == rig or layer.get("is_rig")):
            kept.append(str(candidate))
            continue
        if not candidate.is_file():
            continue
        if candidate.resolve() in protected:
            continue
        if keep_renders and candidate.suffix.lower() in (".png", ".jpg", ".jpeg"):
            kept.append(str(candidate))
            continue
        # OUT OF TREE IS OUT OF BOUNDS. A shared models/base_human.blend passed
        # as a layer is not this asset's intermediate, swept once, it is gone
        # for every other asset that was built on it.
        try:
            _confine(root, candidate)
        except ValueError as exc:
            refuse(str(candidate), str(exc))
            continue
        if candidate.suffix.lower() not in COMBINE_SUFFIXES:
            # combine() only ever accepts these, so anything else in a `source`
            # field was put there by hand and is not a layer.
            refuse(str(candidate),
                   f"{candidate.suffix or 'a suffixless file'} is not a layer "
                   f"source ({', '.join(COMBINE_SUFFIXES)})")
            continue
        removable.append(candidate)

    freed = 0
    removed = []
    if not dry_run:
        for candidate in removable:
            size = candidate.stat().st_size
            try:
                candidate.unlink()
            except OSError:
                kept.append(str(candidate))
                continue
            removed.append(str(candidate))
            freed += size
        doc["removed"] = sorted(set((doc.get("removed") or []) + removed))
        doc["refused"] = refused
        doc["swept_at"] = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
        try:
            path.write_text(json.dumps(doc, indent=2), encoding="utf-8")
        except OSError:
            pass
    else:
        freed = sum(c.stat().st_size for c in removable)

    return {"ok": True, "manifest": str(path), "dry_run": dry_run,
            "removed": removed if not dry_run else [str(c) for c in removable],
            "kept": sorted(set(kept + [target.name, path.name])),
            "refused": refused,
            "root": str(root),
            "bytes_freed": freed}


_RIG_MARK = "BGATE_RIG:"

# Adopt and bind in ONE Blender session. Splitting them across a file is what
# produced a rigged-looking character with nothing bound: glTF re-import carries
# a root transform, so a skeleton built afterwards sits in a different space
# from the mesh, bone heat finds no vertices near any bone, and it creates all
# 22 vertex groups and fills NONE of them while reporting success. Measured:
# 64,878 of 64,878 unweighted through a round trip, 3 of 19,556 in one session,
# same mesh both times.
MEASURE = Path(__file__).with_name("bodymeasure.py")


def _measured(script: str) -> str:
    """A Blender script with the pure measurement module spliced in ahead of it.

    BY SOURCE, NOT BY COPY. bodymeasure.py is imported by tests as ordinary
    Python and pasted into the Blender script here, so a change to the crease
    finder or the parameter derivation cannot land in one world and miss the
    other. Same pattern as _RIG_SOURCE and _blender_kit.KIT, which are also
    text prepended to a script, the difference is that this one is a real
    module on both sides.

    READ AT CALL TIME, NOT AT IMPORT. bgate_adapters ships no .py on disk in a
    frozen build unless the spec says so, and reading this at import would turn
    a Blender feature that cannot run into an application that cannot start. It
    fails here instead, at the same boundary RUNNER already fails at, and says
    why.
    """
    try:
        return MEASURE.read_text(encoding="utf-8") + "\n\n" + script
    except OSError as exc:
        raise BlenderNotFound(
            "the measurement module %s is not on disk, so no measuring script "
            "can be built, this is a build that shipped bgate_adapters "
            "without its source, the same way it would ship without %s (%s)"
            % (MEASURE.name, RUNNER.name, exc)) from exc


def _rig_script() -> str:
    """The rig script, measurement module and all."""
    return _measured(_RIG_SCRIPT)


_RIG_SCRIPT = '''
import bpy, json
from mathutils import Vector

def landmarks(mesh):
    """Where the body actually is, the bpy adapter over bodymeasure.

    THREE LINES ON PURPOSE. Everything this used to do now lives in
    bgate_adapters/bodymeasure.py, which is plain Python a test can import;
    this is only the part that needs a mesh. The module's own source is
    spliced in above by _rig_script(), so what runs here and what a unit test
    runs are the same bytes rather than two copies that drift.
    """
    mw = mesh.matrix_world
    return body_landmarks([tuple(mw @ v.co) for v in mesh.data.vertices])


def fit_trunk(eb, L):
    """Hang the spine between two MEASURED heights instead of assuming both.

    THE TRUNK WAS THE LAST THING IN THIS FUNCTION STILL TAKEN ON FAITH. Arms,
    shoulders, legs, feet and toes were moved onto landmarks; Hips, Spine,
    Chest, UpperChest, Neck and Head came from bg_human_chain, which places
    every one of them at a fraction of CHIN HEIGHT on a 7.5-head figure scaled
    by total height alone. On a 4.44-head character 1.75 m tall that put the
    crotch 34 cm above the one its mesh has, the thigh bones 37.6 cm above
    their own joint, and the Neck and Head bones inside the skull, while every
    rig gate stayed green, because each of them compares the trunk against the
    same template that placed it.

    So: crotch below, shoulder line above, crown for the head, and the
    template's own proportions applied WITHIN those spans (bodymeasure's TRUNK_SPAN
    and HEAD_SPAN). The canon is kept; the assumption that the span
    it divides belongs to an adult is dropped.

    RETURNS WHAT IT DID, and says so when it did nothing. A trunk that could
    not be measured is left exactly where the template put it and reported as
    assumed, a caller must be able to tell a measured spine from an inherited
    one, which is the whole disease this sequence has been treating.
    """
    trunk = L.get("trunk") or {}
    if not trunk.get("fitted"):
        return {"fitted": False, "moved": [],
                "why": (trunk.get("crotch", {}).get("why")
                        or trunk.get("shoulder_line", {}).get("why")
                        or "no trunk anchors were measured"),
                "note": "TRUNK ASSUMED, these bones are the template's, "
                        "placed by total height, not this body's"}
    crotch = trunk["crotch"]["value"]
    shoulder = trunk["shoulder_line"]["value"]
    crown = trunk["crown"]["value"]
    span = shoulder - crotch
    at = {name: crotch + span * ratio
          for name, ratio in TRUNK_SPAN.items()}
    head_span = crown - shoulder
    # THE HEAD PIVOTS AT THE NECK, MEASURED WHERE THE NECK CAN BE FOUND. The
    # template's own shoulder-to-crown ratio is the fallback and it is only
    # right for a figure whose head is a seventh of it: on a 4.44-head
    # character it put the Neck bone 13 cm low, left UpperChest owning nothing
    # at all, and handed the Head bone 21.9% of the body.
    neck_mark = (L.get("trunk") or {}).get("neck_base") or {}
    if neck_mark.get("measured") and shoulder < neck_mark["value"] < crown:
        neck_top = neck_mark["value"]
        neck_from = "measured"
    else:
        neck_top = shoulder + head_span * HEAD_SPAN["neck"]
        neck_from = "derived from the template ratio: " + (
            neck_mark.get("why") or "no neck was measured")
    crown_inset = crown - head_span * HEAD_SPAN["crown_inset"]

    chain = (("Hips", at["hips"], at["waist"]),
             ("Spine", at["waist"], at["chest"]),
             ("Chest", at["chest"], at["upperchest"]),
             ("UpperChest", at["upperchest"], shoulder),
             ("Neck", shoulder, neck_top),
             ("Head", neck_top, crown_inset))
    moved = []
    # WHERE THE TEMPLATE HAD THEM, kept so the report can say how wrong the
    # height-only skeleton was for THIS body. On the owner that number was
    # 0.215 body heights at the hips (37.6 cm) with every gate green.
    template = {}
    height = float(L.get("height") or 0.0) or 1.0
    for name, head_z, tail_z in chain:
        bone = eb.get(name)
        if bone is None:
            continue
        template[name] = round(float(bone.head.z), 5)
        bone.head = Vector((0.0, 0.0, head_z))
        bone.tail = Vector((0.0, 0.0, tail_z))
        moved.append(name)
    shifts = {name: round((dict(((n, h) for n, h, _t in chain))[name] - template[name]) / height, 4)
              for name in template}
    worst_name = max(shifts, key=lambda n: abs(shifts[n])) if shifts else ""
    worst = abs(shifts[worst_name]) if worst_name else 0.0
    # THE SHOULDER BONES HANG OFF UpperChest, so their heads belong on the
    # measured shoulder line too. Left where the template put them they span
    # from inside the neck down to the joint, which is the 0.643 m "shoulder"
    # this whole sequence started from.
    for side, sgn in (("Left", -1.0), ("Right", 1.0)):
        bone = eb.get(f"{side}Shoulder")
        if bone is None:
            continue
        bone.head = Vector((sgn * abs(bone.head.x), bone.head.y, shoulder))
        moved.append(f"{side}Shoulder")
    # THE ROOT IS LEFT ALONE ON PURPOSE. It is the engine's transform handle
    # rather than a body part, glTF overwrites a parent's tail with its child's
    # head on the way out, and moving it changes nothing any gate can see. A
    # bone this function has no measurement for is a bone it does not touch.
    return {"fitted": True, "moved": moved, "why": "",
            "crotch": crotch, "shoulder_line": shoulder, "crown": crown,
            "heights": {name: round(value, 5) for name, value in at.items()},
            "neck": neck_top, "neck_from": neck_from,
            "head_tail": crown_inset,
            "template_heights": template,
            # Template-vs-mesh disagreement, in body heights, per trunk bone.
            # Above TDEV_BOUND the height-only skeleton would have been wrong
            # for this body: the fit corrected it, and the report says so.
            "template_shift": shifts, "template_worst": worst_name,
            "template_worst_shift": round(worst, 4),
            "template_disagrees": worst > TDEV_BOUND,
            "anchors": anchor_rows(L.get("trunk") or {})}


# What template_deviation calls a gross error, in body heights. Named here so
# the row below says which bound it is straddling rather than just "a gate".
TDEV_BOUND = 0.08


def anchor_rows(trunk, bound=TDEV_BOUND):
    """Each anchor with its error bar, and whether that bar reaches the bound.

    ON THE ROW, NOT IN A SUMMARY. Two of these landmarks have error bars wider
    than the threshold a downstream gate judges against, the shoulder line is
    worth 0.134 of body height against 0.08, the crotch 0.111, so a bone hung
    off either can fail template_deviation on measurement error alone, with
    nothing wrong with the rig. That is a different fact from "this character
    is mis-proportioned", and a reader who cannot tell them apart goes looking
    for a fault that is not there.

    `straddles` is the flag for it: measured, and this measurement cannot tell.
    The _unmeasured doctrine one step along, not unmeasured, but measured to a
    tolerance coarser than the question being asked of it.

    KEPT SHORT ON PURPOSE. This rides home inside the rig report, and
    run_script hands back 4000 characters of stdout. The first version of this
    function wrote a sentence per row and the whole rig came back as "no report
    from Blender", see run_script's own docstring for the rule it broke.
    """
    rows = {}
    for name in ("crotch", "shoulder_line", "neck_base", "crown"):
        row = trunk.get(name) or {}
        if not row:
            continue
        worst = row.get("worst_error") or 0.0
        rows[name] = {"value": row.get("value"),
                      "measured": row.get("measured", False),
                      "bar": worst, "straddles": worst >= bound}
    return rows


def fit_bones(arm, mesh):
    """Move the template's bones onto the measured body. Same bones, same
    names, same hierarchy, only their positions become this character's."""
    L = landmarks(mesh)
    bpy.context.view_layer.objects.active = arm
    bpy.ops.object.mode_set(mode="EDIT")
    eb = arm.data.edit_bones
    moved = []
    trunk = fit_trunk(eb, L)
    moved += trunk["moved"]
    for side in ("Left", "Right"):
        d = L.get(side) or {}
        if "shoulder" in d and "tip" in d:
            sh, tip = Vector(d["shoulder"]), Vector(d["tip"])
            # wrist sits back from the fingertip; hand bone spans the rest
            wrist = sh + (tip - sh) * 0.82
            elbow = sh + (tip - sh) * 0.45
            for name, head, tail in ((f"{side}UpperArm", sh, elbow),
                                     (f"{side}LowerArm", elbow, wrist),
                                     (f"{side}Hand", wrist, tip)):
                b = eb.get(name)
                if b:
                    b.head, b.tail = head, tail
                    moved.append(name)
            s = eb.get(f"{side}Shoulder")
            if s:
                s.tail = sh
                moved.append(f"{side}Shoulder")
        if "foot" in d:
            foot = Vector(d["foot"])
            hip_x = d.get("hip_x", abs(foot.x))
            # THE HIP JOINT IS THE CROTCH'S HEIGHT, MEASURED. It used to be
            # 52% of total height, which on this character's own mesh put the
            # thigh bones 37.6 cm above its crotch, inside the belly, and left
            # them 3.3 cm below the Hips bone's head, so the two disagreed
            # about where the leg starts. Both now read the same number.
            hip_z = (trunk["crotch"] if trunk["fitted"]
                     else L["floor"] + L["height"] * 0.52)
            hip = Vector((foot.x if abs(foot.x) > 0.01 else hip_x, 0.0, hip_z))
            hip.x = hip_x * (-1 if side == "Left" else 1)
            knee = hip.lerp(Vector((foot.x, 0.0, L["floor"])), 0.5)
            ankle = Vector((foot.x, foot.y * 0.4, L["floor"] + L["height"] * 0.055))
            toe = Vector((foot.x, foot.y, L["floor"] + L["height"] * 0.02))
            for name, head, tail in ((f"{side}UpperLeg", hip, knee),
                                     (f"{side}LowerLeg", knee, ankle),
                                     (f"{side}Foot", ankle, toe)):
                b = eb.get(name)
                if b:
                    b.head, b.tail = head, tail
                    moved.append(name)
            t = eb.get(f"{side}Toes")
            if t:
                t.head = toe
                t.tail = Vector((toe.x, toe.y - L["height"] * 0.03, toe.z))
                moved.append(f"{side}Toes")
    bpy.ops.object.mode_set(mode="OBJECT")
    # THE PER-SIDE MEASUREMENTS RIDE ALONG. They used to be dropped on the
    # floor by the isinstance filter, which is how a shoulder sitting on the
    # bicep stayed invisible in every report this ever wrote: the number that
    # was wrong was the one number nobody could see. `why` is present only when
    # something could not be measured, and its presence is the refusal.
    arms = {}
    for side in ("Left", "Right"):
        d = L.get(side) or {}
        arms[side] = {k: v for k, v in d.items()
                      if k in ("shoulder", "tip", "torso_w", "armpit_z",
                               "shoulder_z", "arm_verts", "why", "method",
                               "tube", "torso_below_arm", "crease_why")}
    return {"moved": moved, "arms": arms, "trunk": trunk,
            "landmarks": {k: v for k, v in L.items()
                          if not isinstance(v, dict)}}

def shells(mesh):
    """Connected components, largest first.

    THE NUMBER A GENERATOR WILL NOT TELL YOU. A real user's character came back
    as 940 separate shells; it renders, it has a volume, every well-formedness
    gate passes it, and bone heat then refuses to cross the gaps so the loose
    shells weight to whichever bone happens to be nearest, the fingers to the
    hip, the hair to the shoulder. Counting them before the bind is the cheapest
    warning available, and `decimation_target` / `budget` are the knobs on it.
    """
    import bmesh
    bm = bmesh.new()
    bm.from_mesh(mesh.data)
    bm.verts.ensure_lookup_table()
    seen, sizes = set(), []
    for start in bm.verts:
        if start.index in seen:
            continue
        seen.add(start.index)
        stack, size = [start], 0
        while stack:
            cur = stack.pop()
            size += 1
            for e in cur.link_edges:
                other = e.other_vert(cur)
                if other.index not in seen:
                    seen.add(other.index)
                    stack.append(other)
        sizes.append(size)
    total = len(bm.verts)
    bm.free()
    sizes.sort(reverse=True)
    return {"count": len(sizes), "verts": total,
            "largest": sizes[0] if sizes else 0,
            "largest_pct": round(100.0 * (sizes[0] if sizes else 0) /
                                 max(total, 1), 2),
            "sizes": sizes[:8]}


def symmetry(mesh, samples=2000):
    """How far this body is from being its own mirror image, as a fraction of
    its height.

    MEASURED, NOT ASSUMED, and it decides whether mirroring weights is allowed.
    An image-to-3D character is symmetric in the way a drawing is: close, never
    exact, and occasionally not at all (a cloak over one shoulder, a single
    pauldron). Mirroring weights across a body that is not symmetric pairs a
    vertex with the wrong partner and produces a worse bind than the one it
    replaced, so this number is the gate on that operation rather than a
    decoration on the report.
    """
    from mathutils.bvhtree import BVHTree
    mw = mesh.matrix_world
    verts = [mw @ v.co for v in mesh.data.vertices]
    if not verts:
        return {"ok": False, "reason": "no vertices"}
    zs = [v.z for v in verts]
    height = max(max(zs) - min(zs), 1e-6)
    # The plane is the body's OWN centre, not x=0. A character exported beside
    # its neighbours sits off-origin, and measuring against the world plane
    # would report a perfectly symmetric figure as wildly asymmetric.
    plane = sum(v.x for v in verts) / len(verts)
    tree = BVHTree.FromPolygons(
        [tuple(v) for v in verts],
        [tuple(p.vertices) for p in mesh.data.polygons], all_triangles=False)
    step = max(1, len(verts) // max(1, samples))
    taken, worst, total = 0, 0.0, 0.0
    for i in range(0, len(verts), step):
        v = verts[i]
        hit = tree.find_nearest(Vector((2.0 * plane - v.x, v.y, v.z)))
        if hit is None or hit[0] is None:
            continue
        d = (hit[0] - Vector((2.0 * plane - v.x, v.y, v.z))).length
        taken += 1
        total += d
        worst = max(worst, d)
    if not taken:
        return {"ok": False, "reason": "no nearest-surface hits"}
    return {"ok": True, "samples": taken, "plane_x": round(plane, 5),
            "mean": round(total / taken / height, 5),
            "worst": round(worst / height, 5), "height": round(height, 4)}


def mirror_weights(mesh, bone_names, plane_x, tol):
    """Make the skin weights symmetric by AVERAGING the two sides, not copying
    one over the other.

    Copying picks a winner, and on a generated character neither side is
    reliably the good one, heat fails differently on each. Averaging a vertex
    with its mirrored partner's Left/Right-swapped weights fixes the common
    failure, which is one elbow bound cleanly and the other bound to the ribs,
    without a coin flip. Vertices with no partner within `tol` are LEFT ALONE
    and counted, because that is exactly the cloak-over-one-shoulder case.
    """
    from mathutils.kdtree import KDTree
    data = mesh.data
    n = len(data.vertices)
    if not n:
        return {"ok": False, "reason": "no vertices"}
    tree = KDTree(n)
    for v in data.vertices:
        tree.insert(v.co, v.index)
    tree.balance()

    groups = {g.index: g.name for g in mesh.vertex_groups}
    by_name = {g.name: g for g in mesh.vertex_groups}
    weights = [{groups[g.group]: g.weight for g in v.groups
                if g.group in groups} for v in data.vertices]

    def flip(name):
        if name.startswith("Left"):
            return "Right" + name[4:]
        if name.startswith("Right"):
            return "Left" + name[5:]
        return name

    paired, orphan = 0, 0
    merged = [None] * n
    for v in data.vertices:
        target = Vector((2.0 * plane_x - v.co.x, v.co.y, v.co.z))
        co, index, dist = tree.find(target)
        if index is None or dist > tol:
            orphan += 1
            continue
        paired += 1
        mine = weights[v.index]
        theirs = {flip(k): w for k, w in weights[index].items()}
        names = set(mine) | set(theirs)
        combined = {k: (mine.get(k, 0.0) + theirs.get(k, 0.0)) / 2.0
                    for k in names}
        combined = {k: w for k, w in combined.items()
                    if w > 1e-4 and k in bone_names}
        total = sum(combined.values())
        if total > 1e-6:
            merged[v.index] = {k: w / total for k, w in combined.items()}

    for index, table in enumerate(merged):
        if table is None:
            continue
        for name in list(weights[index]):
            if name not in table and name in by_name:
                by_name[name].remove([index])
        for name, w in table.items():
            group = by_name.get(name) or mesh.vertex_groups.new(name=name)
            by_name[name] = group
            group.add([index], w, "REPLACE")
    return {"ok": True, "paired": paired, "unpaired": orphan,
            "tolerance": round(tol, 5)}


PAY = json.loads(r"""__PAYLOAD__""")

for o in list(bpy.context.scene.objects):
    bpy.data.objects.remove(o, do_unlink=True)
bpy.ops.import_scene.gltf(filepath=PAY["model"])
meshes = [o for o in bpy.context.scene.objects if o.type == "MESH"]
if not meshes:
    with open(PAY["dump"], "w") as _handle:
        json.dump({"ok": False, "error": "no mesh in " + PAY["model"]}, _handle)
    print("__MARK__" + json.dumps({"ok": False, "dumped": True}))
else:
    mesh = max(meshes, key=lambda o: len(o.data.polygons))
    out = {"ok": True, "imported_objects": len(meshes)}
    out["adopt"] = bg_adopt(mesh, kind=PAY["kind"], height=PAY["height"],
                            budget=PAY["budget"], orient=PAY["orient"])
    bpy.context.view_layer.update()

    # THE AUDIT RUNS BEFORE THE BIND, because both numbers in it predict how the
    # bind will go and neither can be recovered from afterwards. A high shell
    # count says heat is about to weight loose islands to whatever bone is
    # nearest; the symmetry number says whether the mirroring step below is
    # allowed to touch this character at all.
    out["audit"] = {"shells": shells(mesh), "symmetry": symmetry(mesh)}

    # HEIGHT ALONE IS NOT A FIT. bg_human's base stands in a wide A-pose and a
    # generated character rarely matches it. MEASURED on a pirate whose arms
    # hang closer to her sides: the hand bones landed at x=+/-0.693 against a
    # mesh half-width of 0.556, FOURTEEN CENTIMETRES outside her body, floating
    # in open air. Heat then weighted her fingers to a bone that is not where
    # her hand is, and posing dragged them into claws. Every bone read as
    # "bound" and the unweighted count was 3, because a bone outside the mesh
    # still claims the vertices nearest it.
    #
    # Hand reach scales linearly with `limbs` (0.693 / 0.638 / 0.583 / 0.528 at
    # 1.0 / 0.9 / 0.8 / 0.7), so one measurement gives the ratio and a second
    # build applies it. Solved, not searched.
    from mathutils import Vector as _V
    _bb = [mesh.matrix_world @ _V(c) for c in mesh.bound_box]
    half_w = max(abs(v.x) for v in _bb) or 0.01
    height_m = max(mesh.dimensions[2], 0.01)

    # THE HEAD COUNT IS THE CHARACTER'S, NOT AN ADULT'S, and until now there
    # was no way to say so: rig() took `height` and never `heads`, so every
    # character started from a 7.5-head skeleton whatever its own proportions
    # were. It is derived from the mesh's own neck-base-to-crown unless the
    # caller pins it. fit_bones moves most of these bones afterwards, but not
    # all of them, and the ones it leaves are exactly the ones nobody was
    # looking at.
    _marks = body_landmarks([mesh.matrix_world @ v.co
                             for v in mesh.data.vertices])
    _axes = derive_parameters(_marks, heads_pin=PAY.get("heads"))
    heads_m = _axes["heads"]["value"] or 7.5

    def _build(limbs):
        for stray in [x for x in bpy.context.scene.objects if x is not mesh]:
            bpy.data.objects.remove(stray, do_unlink=True)
        bg_human(height=height_m, heads=heads_m, limbs=limbs, rig=True,
                 name="RigBase", pose=PAY["pose"], finish=False)
        found = next((o for o in bpy.context.scene.objects
                      if o.type == "ARMATURE"), None)
        for stray in [x for x in bpy.context.scene.objects
                      if x.type == "MESH" and x is not mesh]:
            bpy.data.objects.remove(stray, do_unlink=True)
        return found

    arm = _build(1.0)
    fit = {"mesh_half_width": round(half_w, 4), "limbs": 1.0, "refitted": False}
    if arm is not None:
        hand = arm.data.bones.get("LeftHand") or arm.data.bones.get("RightHand")
        if hand:
            def _reach(a):
                b = a.data.bones.get("LeftHand") or a.data.bones.get("RightHand")
                return abs((a.matrix_world @ b.head_local).x) if b else 0.0

            reach = _reach(arm)
            fit["reach_at_1"] = round(reach, 4)
            target = half_w * 0.95   # wrist just inside the skin, not on it
            if reach > target:
                # AFFINE, NOT PROPORTIONAL. reach = shoulder_offset + limbs *
                # arm_length, and the shoulder half-width does not scale with
                # `limbs` at all. Solving reach/target as a plain ratio put the
                # wrist 6 mm OUTSIDE the mesh on the first attempt, right
                # direction, wrong model. Two probes give the line exactly.
                probe = _build(0.5)
                reach_half = _reach(probe) if probe else reach * 0.5
                slope = (reach - reach_half) / 0.5 or 1e-6
                offset = reach - slope
                limbs = max(0.25, min(1.0, (target - offset) / slope))
                arm = _build(limbs)
                fit.update({"limbs": round(limbs, 3), "refitted": True,
                            "reach_at_half": round(reach_half, 4),
                            "model": {"offset": round(offset, 4),
                                      "slope": round(slope, 4)},
                            "reach_fitted": round(_reach(arm), 4),
                            "target": round(target, 4)})
                fit["inside"] = fit["reach_fitted"] <= half_w
    out["fit"] = fit
    if arm is not None:
        # PLACEMENT, not just length. Scaling the template by height put
        # 16 of 24 bones more than 6 cm from any vertex, hands 13 cm out
        # in open air, and every check still passed, because a bone
        # outside the mesh still claims the vertices nearest it. Moving
        # the arm and leg chains onto landmarks measured off this mesh
        # takes that to 0 of 23 when the plate was posed to the template,
        # 5 of 23 when it was not.
        out["placed"] = fit_bones(arm, mesh)
        # THE ANATOMY VERDICT. A trunk hung from the template alone is the
        # owner's disease - thigh bones inside the belly, every gate green -
        # so an unmeasured trunk is a FAILED rig, not a note in a sub-dict.
        # A measured trunk that moved bones past TDEV_BOUND is reported as
        # the template having disagreed with this body; the fit corrected it.
        trunk = (out["placed"] or {}).get("trunk") or {}
        anatomy = {"trunk_measured": bool(trunk.get("fitted")),
                   "bound_body_heights": TDEV_BOUND}
        if trunk.get("fitted"):
            anatomy.update({
                "crotch": trunk.get("crotch"), "shoulder_line": trunk.get("shoulder_line"),
                "neck": trunk.get("neck"), "neck_from": trunk.get("neck_from"),
                "template_worst_bone": trunk.get("template_worst"),
                "template_worst_shift": trunk.get("template_worst_shift"),
                "template_disagreed": bool(trunk.get("template_disagrees")),
                "ok": True})
            if trunk.get("template_disagrees"):
                anatomy["note"] = ("the height-only template put %s %.1f%% of body height "
                                   "from where this mesh has it; bones were placed from "
                                   "the mesh" % (trunk.get("template_worst"),
                                                100.0 * float(trunk.get("template_worst_shift") or 0.0)))
        else:
            anatomy.update({"ok": False, "why": trunk.get("why") or "trunk not measured"})
            out["ok"] = False
            out["error"] = ("TRUNK ASSUMED: the crotch or shoulder line could not be "
                            "measured off this mesh (%s), so Hips/Spine/Chest/Neck/Head "
                            "sit where a 7.5-head template of this height puts them. "
                            "That is how a character shipped with thigh bones 37 cm above "
                            "its crotch. Fix the plate (neutral A/T pose, keyed backdrop, "
                            "strict side profile) or pass heads= and re-rig."
                            % (trunk.get("why") or "no reason recorded"))
        out["anatomy"] = anatomy

    if arm is None:
        out["ok"] = False
        out["error"] = "bg_human returned no armature"
    else:
        arm.name = PAY["armature_name"]
        out["bones"] = len(arm.data.bones)
        out["bone_names"] = [b.name for b in arm.data.bones]
        if bpy.context.mode != "OBJECT":
            bpy.ops.object.mode_set(mode="OBJECT")
        attempts = []
        for how in ("ARMATURE_AUTO", "ARMATURE_ENVELOPE"):
            for vg in mesh.vertex_groups[:]:
                mesh.vertex_groups.remove(vg)
            for mod in [m for m in mesh.modifiers if m.type == "ARMATURE"]:
                mesh.modifiers.remove(mod)
            bpy.ops.object.select_all(action="DESELECT")
            mesh.select_set(True)
            arm.select_set(True)
            bpy.context.view_layer.objects.active = arm
            try:
                with bpy.context.temp_override(
                        object=arm, active_object=arm,
                        selected_objects=[mesh, arm],
                        selected_editable_objects=[mesh, arm]):
                    bpy.ops.object.parent_set(type=how)
                err = ""
            except Exception as exc:
                err = str(exc)[:160]
            bpy.context.view_layer.update()
            total = len(mesh.data.vertices)
            loose = sum(1 for v in mesh.data.vertices if not v.groups)
            attempts.append({"bind": how, "verts": total, "unweighted": loose,
                             "pct": round(100.0 * loose / max(total, 1), 3),
                             "groups": len(mesh.vertex_groups), "error": err})
            # THE OPERATOR'S RETURN VALUE IS NOT EVIDENCE. parent_set succeeds
            # and vertex groups exist whether or not a single weight was
            # written. The unweighted count is the only thing that knows.
            if not err and loose <= max(8, total * PAY["tolerance"]):
                break
        out["attempts"] = attempts
        best = min(attempts, key=lambda a: a["unweighted"])
        out["bound_with"] = best["bind"]
        out["unweighted"] = best["unweighted"]
        out["unweighted_pct"] = best["pct"]
        out["rigged"] = bool(best["unweighted"] <=
                             max(8, best["verts"] * PAY["tolerance"]))
        if not out["rigged"]:
            out["reason"] = ("%d of %d vertices carry no bone weight (%.2f%%), "
                             "they will not deform. Heat refuses to cross "
                             "non-manifold junctions, so clean the mesh further "
                             "or accept a rigid envelope bind."
                             % (best["unweighted"], best["verts"], best["pct"]))
        if attempts[0]["unweighted"] > max(8, attempts[0]["verts"] * PAY["tolerance"]) \
                and len(attempts) > 1:
            out["heat_failed"] = attempts[0]

        # SYMMETRISE, AND ONLY WHEN THE BODY EARNS IT. "auto" is the default and
        # it reads the audit rather than the caller's optimism: a mean mirrored
        # distance above `sym_limit` of the character's height means the two
        # sides are genuinely different and pairing their vertices would move
        # weights onto the wrong anatomy. "force" is for a caller who knows the
        # asymmetry is cosmetic; "off" is off.
        want = PAY.get("symmetrize", "auto")
        sym = (out.get("audit") or {}).get("symmetry") or {}
        limit = PAY.get("sym_limit", 0.02)
        if want == "off" or not out.get("rigged"):
            out["symmetrised"] = {"ran": False,
                                  "reason": "disabled" if want == "off" else
                                            "nothing bound to mirror"}
        elif not sym.get("ok"):
            out["symmetrised"] = {"ran": False,
                                  "reason": "symmetry unmeasurable: %s"
                                            % sym.get("reason", "?")}
        elif want != "force" and sym.get("mean", 1.0) > limit:
            out["symmetrised"] = {
                "ran": False, "mean": sym.get("mean"), "limit": limit,
                "reason": ("this body is %.1f%% of its height away from its own "
                           "mirror image, over the %.1f%% limit, mirroring "
                           "would pair vertices with the wrong anatomy. Pass "
                           "symmetrize='force' if the asymmetry is cosmetic"
                           % (sym.get("mean", 0) * 100.0, limit * 100.0))}
        else:
            report = mirror_weights(
                mesh, bone_names=set(b.name for b in arm.data.bones
                                     if b.use_deform),
                plane_x=sym.get("plane_x", 0.0),
                tol=sym.get("height", 1.8) * PAY.get("sym_pair_tol", 0.01))
            bpy.context.view_layer.update()
            after = sum(1 for v in mesh.data.vertices if not v.groups)
            report["unweighted_after"] = after
            report["ran"] = bool(report.get("ok"))
            # A MIRROR THAT UNBOUND VERTICES IS A REGRESSION, and it is caught
            # here rather than in-engine. The count can only go up if the
            # averaging dropped every group on a vertex, which means the pairing
            # was wrong.
            if after > out["unweighted"]:
                report["regressed"] = True
                out["rigged"] = bool(after <= max(
                    8, len(mesh.data.vertices) * PAY["tolerance"]))
            out["unweighted"] = after
            out["unweighted_pct"] = round(
                100.0 * after / max(len(mesh.data.vertices), 1), 3)
            out["symmetrised"] = report
    # RIGID REGIONS STAY RIGID. Measured on a mascot: Neck and Spine weight
    # bleeding into a head the size of the torso smeared its texture on
    # every turn while the unweighted count read 0.
    if out.get("rigged") and PAY.get("rigid_bones"):
        out["hardened"] = bg_harden_weights(mesh, bones=tuple(PAY["rigid_bones"]),
                                            threshold=float(PAY.get("rigid_threshold", 0.35)),
                                            limit=int(PAY.get("influence_limit", 3)))
    # TO A FILE. This report grew past run_script's 4000-character stdout
    # window the moment the trunk fit and its anchors joined it, and the mark
    # at the start of its line went with the head of the string, so a rig that
    # had done everything right came back as "no report from Blender" with no
    # error and no traceback, and a perfectly good .glb on disk. Third time in
    # this file. See run_script's own docstring for the rule.
    with open(PAY["dump"], "w") as _handle:
        json.dump(out, _handle, default=str)
    print("__MARK__" + json.dumps({"ok": out.get("ok", False), "dumped": True}))
'''.replace("__MARK__", _RIG_MARK)



# ---------------------------------------------------------------------------
# The quadruped rig. Same session, same bind, same proof as the humanoid -
# only the skeleton comes from four-legged landmarks (bodymeasure.
# quadruped_landmarks) instead of a fitted template.
# ---------------------------------------------------------------------------
_QUAD_RIG_SCRIPT = '''
import bpy, json, math
from mathutils import Vector, Matrix

PAY = json.loads(r"""__PAYLOAD__""")

def _points(mesh):
    return [tuple(mesh.matrix_world @ v.co) for v in mesh.data.vertices]

def _turn(mesh, degrees):
    # The glTF importer leaves objects in QUATERNION rotation mode, where
    # rotation_euler is ignored by matrix_basis and bg_apply bakes nothing.
    # Measured: a 90-degree turn that reported itself done and moved no vertex.
    mesh.rotation_mode = "XYZ"
    mesh.rotation_euler = (0.0, 0.0, math.radians(degrees))
    bg_apply(mesh, location=False, rotation=True, scale=False)
    bpy.context.view_layer.update()

def _ground(mesh):
    bpy.context.view_layer.update()
    low = min((mesh.matrix_world @ v.co).z for v in mesh.data.vertices)
    mesh.location.z -= low
    bg_apply(mesh, location=True, rotation=False, scale=False)
    bpy.context.view_layer.update()

for o in list(bpy.context.scene.objects):
    bpy.data.objects.remove(o, do_unlink=True)
bpy.ops.import_scene.gltf(filepath=PAY["model"])
meshes = [o for o in bpy.context.scene.objects if o.type == "MESH"]
out = {"ok": True, "kind": "quadruped", "imported_objects": len(meshes)}
if not meshes:
    out.update(ok=False, error="no mesh in " + PAY["model"])
else:
    mesh = max(meshes, key=lambda o: len(o.data.polygons))
    for stray in [x for x in bpy.context.scene.objects if x is not mesh]:
        bpy.data.objects.remove(stray, do_unlink=True)
    # Adopt without orienting: bg_orient reads a FOOT and a quadruped has
    # four paws pointing the same way. The turn is decided below from the
    # head end instead.
    out["adopt"] = bg_adopt(mesh, kind="none", height=PAY["height"],
                            budget=PAY["budget"], orient=False)
    bpy.context.view_layer.update()
    orient = {"turned_deg": 0}
    if PAY["orient"]:
        # LENGTH ALONG Y. A generated animal arrives roughly axis-aligned and
        # either way round; the long horizontal axis is the body.
        d = mesh.dimensions
        if d.x > d.y * 1.05:
            _turn(mesh, 90.0)
            orient["turned_deg"] += 90
            orient["long_axis_was"] = "x"
        read = quadruped_front_sign(_points(mesh))
        orient["front"] = read
        sign = PAY.get("assume") if PAY.get("assume") in (1, -1) else read["sign"]
        if sign == -1:
            _turn(mesh, 180.0)
            orient["turned_deg"] += 180
        elif sign == 0:
            orient["note"] = ("could not read which end is the head (%s); left "
                              "as is - pass assume=+1/-1 if you know"
                              % read.get("why"))
            out.setdefault("warnings", []).append(orient["note"])
    _ground(mesh)
    # Centre on X so the two sides split on the midline.
    xs = [(mesh.matrix_world @ v.co).x for v in mesh.data.vertices]
    mesh.location.x -= (max(xs) + min(xs)) * 0.5
    bg_apply(mesh, location=True, rotation=False, scale=False)
    bpy.context.view_layer.update()
    out["orient"] = orient
    pts = _points(mesh)
    marks = quadruped_landmarks(pts)
    out["landmarks"] = {k: v for k, v in marks.items() if k != "legs"}
    out["landmarks"]["legs"] = {k: {a: b for a, b in v.items() if a in ("paw", "top", "why")}
                                for k, v in (marks.get("legs") or {}).items()}
    try:
        rows = quadruped_chain(marks, root_name="Root")
    except ValueError as exc:
        out.update(ok=False, error="THE BODY COULD NOT BE MEASURED: %s. A "
                   "quadruped rig needs four leg columns under a horizontal "
                   "trunk; check the plate is a standing side/three-quarter "
                   "view and the mesh is one animal." % exc)
        rows = None
    if rows is not None:
        arm = bg_bone_chain(PAY["armature_name"], rows)
        arm.data.bones["Root"].use_deform = False
        out["bones"] = len(arm.data.bones)
        out["bone_names"] = [b.name for b in arm.data.bones]
        out["anatomy"] = {"legs_measured": sum(1 for e in marks["legs"].values() if "top" in e),
                          "neck_measured": bool(marks["neck"]["measured"]),
                          "tail_measured": bool(marks["tail"].get("measured")),
                          "ok": marks.get("measured", 0) >= 4,
                          "why": marks.get("why")}
        if not out["anatomy"]["ok"]:
            out["ok"] = False
            out["error"] = "LEGS ASSUMED: only %d of 4 leg columns were measured (%s)" % (
                out["anatomy"]["legs_measured"], "; ".join(marks.get("why") or []))
        if bpy.context.mode != "OBJECT":
            bpy.ops.object.mode_set(mode="OBJECT")
        attempts = []
        for how in ("ARMATURE_AUTO", "ARMATURE_ENVELOPE"):
            for vg in mesh.vertex_groups[:]:
                mesh.vertex_groups.remove(vg)
            for mod in [m for m in mesh.modifiers if m.type == "ARMATURE"]:
                mesh.modifiers.remove(mod)
            bpy.ops.object.select_all(action="DESELECT")
            mesh.select_set(True)
            arm.select_set(True)
            bpy.context.view_layer.objects.active = arm
            try:
                with bpy.context.temp_override(
                        object=arm, active_object=arm,
                        selected_objects=[mesh, arm],
                        selected_editable_objects=[mesh, arm]):
                    bpy.ops.object.parent_set(type=how)
                err = ""
            except Exception as exc:
                err = str(exc)[:160]
            bpy.context.view_layer.update()
            total = len(mesh.data.vertices)
            loose = sum(1 for v in mesh.data.vertices if not v.groups)
            attempts.append({"bind": how, "verts": total, "unweighted": loose,
                             "pct": round(100.0 * loose / max(total, 1), 3),
                             "groups": len(mesh.vertex_groups), "error": err})
            if not err and loose <= max(8, total * PAY["tolerance"]):
                break
        out["attempts"] = attempts
        best = min(attempts, key=lambda a: a["unweighted"])
        out["bound_with"] = best["bind"]
        out["unweighted"] = best["unweighted"]
        out["unweighted_pct"] = best["pct"]
        out["rigged"] = bool(best["unweighted"] <= max(8, best["verts"] * PAY["tolerance"]))
        if not out["rigged"]:
            out["reason"] = ("%d of %d vertices carry no bone weight (%.2f%%)"
                             % (best["unweighted"], best["verts"], best["pct"]))
        # Root is the transform handle; skin on it stands still while the
        # body moves (the humanoid rig's wedge-at-toe-off defect).
        vg = mesh.vertex_groups.get("Root")
        if vg is not None:
            mesh.vertex_groups.remove(vg)
        if out.get("rigged") and PAY.get("rigid_bones"):
            out["hardened"] = bg_harden_weights(mesh, bones=tuple(PAY["rigid_bones"]),
                                                threshold=float(PAY.get("rigid_threshold", 0.35)),
                                                limit=int(PAY.get("influence_limit", 3)))
with open(PAY["dump"], "w") as _handle:
    json.dump(out, _handle, default=str)
print("__MARK__" + json.dumps({"ok": out.get("ok", False), "dumped": True}))
'''.replace("__MARK__", _RIG_MARK)


def _quad_rig_script() -> str:
    return _measured(_QUAD_RIG_SCRIPT)


def rig_quadruped(model, out_path, *, height: float = 1.0, budget: int = 0,
                  orient: bool = True, assume: Optional[int] = None,
                  armature_name: str = "Skeleton", tolerance: float = 0.01,
                  rigid_bones: Sequence[str] = ("Head",),
                  rigid_threshold: float = 0.35, influence_limit: int = 3,
                  timeout: int = 900) -> dict:
    """A four-legged twin of rig(): adopt, turn the head to +Y, measure the
    legs, trunk, neck and tail off the mesh, build QUADRUPED_BONES on them,
    bind, and PROVE the bind with the unweighted count.

    height   the animal's total height (crown of the head to the floor), the
             one number a person actually knows.
    assume   +1/-1 forces which end along Y is the head when the reading is
             ambiguous (a symmetric blob, a tail as big as the head).
    """
    src = Path(model)
    if not src.is_file():
        return {"ok": False, "error": f"no model at {src}"}
    payload = {"model": str(src).replace("\\", "/"), "height": float(height),
               "budget": int(budget), "orient": bool(orient),
               "assume": int(assume) if assume in (1, -1) else None,
               "armature_name": armature_name, "tolerance": float(tolerance),
               "rigid_bones": [str(b) for b in (rigid_bones or ())],
               "rigid_threshold": float(rigid_threshold),
               "influence_limit": int(influence_limit)}
    with tempfile.TemporaryDirectory(prefix="bgate_rig_") as tmp:
        dump = Path(tmp) / "rig.json"
        payload["dump"] = str(dump).replace("\\", "/")
        script = _quad_rig_script().replace("__PAYLOAD__", json.dumps(payload))
        result = run_script(script, export_glb=str(out_path), timeout=timeout,
                            record=False)
        marked = _marked(result, _RIG_MARK)
        if not marked:
            return {"ok": False,
                    "error": result.get("error") or "no report from Blender",
                    "traceback": (result.get("traceback") or "")[-800:]}
        if not dump.is_file():
            return {"ok": False, "error": "Blender acknowledged a report it "
                                          "did not write to " + str(dump)}
        report = json.loads(dump.read_text(encoding="utf-8"))
    report["out_path"] = str(out_path)
    report["seconds"] = result.get("seconds")
    if report.get("bone_names"):
        report["coverage"] = quadruped_coverage_verdict(report.get("bone_names"))
    return report


def rig(model: str | os.PathLike[str], out_path: str | os.PathLike[str], *,
        kind: str = "humanoid", height: float = 1.8,
        heads: Optional[float] = None, budget: int = 0,
        orient: bool = True, armature_name: str = "Skeleton", pose: str = "a",
        tolerance: float = 0.01, symmetrize: str = "auto",
        sym_limit: float = 0.02, rigid_bones: Sequence[str] = ("Head",),
        rigid_threshold: float = 0.35, influence_limit: int = 3,
        timeout: int = 900) -> dict:
    """Take a generated mesh to a bound, weighted, exported character.

    A generator hands back geometry and nothing else, `rigged: false` on every
    local backend. This is the step between that and something an engine can
    animate: adopt it (weld, decimate, scale, orient, ground), fit a skeleton to
    the mesh's own measured height, bind, and PROVE the bind took.

    THE PROOF IS THE UNWEIGHTED COUNT, and nothing cheaper works. `parent_set`
    returns cleanly, creates all 22 vertex groups, and can leave every one of
    them empty; the modifier is attached; Godot shows a Skeleton3D; the
    character animates not at all. Measured on a real generation: 64,878 of
    64,878 vertices unweighted, with every other check green.

    Bone heat first because it deforms properly, envelope only as a fallback
    because it is rigid and pinches at the joints. Whichever binds more is what
    ships, and `rigged` is False when neither reaches `tolerance`, a caller
    that ignores it is shipping a statue.
    """
    if kind == "quadruped":
        return rig_quadruped(model, out_path, height=height, budget=budget,
                             orient=orient, armature_name=armature_name,
                             tolerance=tolerance, rigid_bones=rigid_bones,
                             rigid_threshold=rigid_threshold,
                             influence_limit=influence_limit, timeout=timeout)
    if kind not in RIG_KINDS:
        return {"ok": False, "error": "kind must be one of %s" % (RIG_KINDS,)}
    src = Path(model)
    if not src.is_file():
        return {"ok": False, "error": f"no model at {src}"}
    payload = {"model": str(src).replace("\\", "/"), "kind": kind,
               "height": float(height), "budget": int(budget),
               # None means MEASURE it. A project whose character is adult
               # canon pins 7.5 and gets the strict starting skeleton.
               "heads": float(heads) if heads else None,
               "orient": bool(orient), "armature_name": armature_name,
               # A-POSE BY DEFAULT, not bg_human's T. Measured against a real
               # generation: the template's A-pose hand sits 8.9 cm from the
               # mesh's own half-width where the T-pose sits 13.7 cm out. The
               # generator draws characters with their arms down, so starting
               # from the stance it already favours means `limbs` compensates
               # less and two characters end up closer to each other.
               "pose": pose if pose in ("a", "t") else "a",
               "tolerance": float(tolerance),
               "symmetrize": (symmetrize if symmetrize in
                              ("auto", "off", "force") else "auto"),
               "sym_limit": float(sym_limit),
               # rigid_bones: any vertex carrying rigid_threshold of one of
               # these becomes its alone, then influences are capped.
               "rigid_bones": [str(b) for b in (rigid_bones or ())],
               "rigid_threshold": float(rigid_threshold),
               "influence_limit": int(influence_limit)}
    with tempfile.TemporaryDirectory(prefix="bgate_rig_") as tmp:
        dump = Path(tmp) / "rig.json"
        payload["dump"] = str(dump).replace("\\", "/")
        script = _rig_script().replace("__PAYLOAD__", json.dumps(payload))
        result = run_script(script, export_glb=str(out_path), timeout=timeout,
                            record=False)
        marked = _marked(result, _RIG_MARK)
        if not marked:
            return {"ok": False,
                    "error": result.get("error") or "no report from Blender",
                    "traceback": (result.get("traceback") or "")[-800:]}
        # THE ACK SAYS WHERE THE REPORT IS. `dumped` means the script wrote a
        # file and the marked line is only an acknowledgement; without it the
        # marked line IS the report, which is what a caller who replaced
        # run_script hands back and what a small enough report can still do.
        # Guarding on the flag rather than on the file existing is what keeps
        # an ack from ever being mistaken for the thing it acknowledges.
        if marked.get("dumped"):
            if not dump.is_file():
                return {"ok": False,
                        "error": "Blender acknowledged a report it did not "
                                 "write to " + str(dump)}
            report = json.loads(dump.read_text(encoding="utf-8"))
        else:
            report = marked
    report["out_path"] = str(out_path)
    report["seconds"] = result.get("seconds")
    if report.get("ok") and kind == "humanoid":
        report["coverage"] = humanoid_coverage_verdict(report.get("bone_names"))
    return report


# ---------------------------------------------------------------------------
# The deformation gate
# ---------------------------------------------------------------------------
# WHY THIS EXISTS, AND IT IS THE SAME DISEASE THE MESH GATES HAD. rig() proves a
# bind with the unweighted-vertex count, and that is the right proof that
# SOMETHING was written, but zero unweighted vertices is equally true of a rig
# whose elbow collapses to a straw the moment it bends, whose shoulder tears the
# torso open, and whose knee pushes the calf through the thigh. Every number in
# the rig report stays green while the character animates like a bag of spanners,
# because nothing in this module ever POSED the thing it certified.
#
# So: pose it, and measure what moving it did to the body.
#
#   volume       posed / rest. A skin that loses a fifth of its volume in one
#                bend is pinching somewhere, and this catches it without
#                knowing where.
#   pinch        per bone, the mean distance of its own vertices from its own
#                axis, posed against rest. This is the candy-wrapper detector:
#                a bad weight fan collapses the cross-section at the joint while
#                the limb's length and the vertex count stay exactly the same.
#   intersection faces passing through each other. ABSOLUTE COUNTS ARE
#                MEANINGLESS on a generated mesh, it arrives with overlapping
#                shells and the BVH epsilon reports some touching neighbours as
#                hits. The gate reads the INCREASE a pose causes, which cancels
#                that baseline exactly.
#
# And it renders every pose, because a number is not a picture and the whole
# lesson of the 3D path here is that green gates are not evidence anything looks
# right. The renders are the artefact a human or the art-QA seat actually judges.
_FLEX_MARK = "BGATE_FLEX:"

# WHAT TO BEND, and the sign is a STRESS TEST rather than anatomy. Blender poses
# in bone-local space where +Y runs along the bone, so "X"/"Z" bend and "Y"
# twists; a knee driven the wrong way hyperextends, which is a HARSHER test of
# the same weights, not a wrong one. Chosen to hit every joint a walk cycle
# moves, one bone at a time, a single-joint pose is diagnosable, a full pose
# only tells you something somewhere is wrong.
FLEX_POSES = (
    ("shoulder_raise", "LeftUpperArm",  "X",   80.0),
    ("elbow_bend",     "LeftLowerArm",  "X",  115.0),
    ("hip_flex",       "RightUpperLeg", "X",   75.0),
    ("knee_bend",      "RightLowerLeg", "X", -110.0),
    ("spine_twist",    "Spine",         "Y",   40.0),
    ("head_turn",      "Head",          "Z",   55.0),
)

_FLEX_SCRIPT = '''
import bpy, json, math, os
import bmesh
from mathutils import Vector
from mathutils.bvhtree import BVHTree

P = json.loads(r"""__PAYLOAD__""")


def set_engine(scene, name):
    """The kit's engine setter, inlined, this script runs with kit=False."""
    for candidate in (name, "BLENDER_EEVEE_NEXT", "BLENDER_WORKBENCH"):
        try:
            scene.render.engine = candidate
            return candidate
        except TypeError:
            continue
    return scene.render.engine


def eval_bm(obj, dg):
    """A bmesh of the object AS IT DEFORMS: modifiers applied, in world space.

    The armature modifier is the entire point, so the evaluated mesh is the only
    honest thing to measure. Reading obj.data would report the rest shape in
    every pose and the gate would pass everything.
    """
    ev = obj.evaluated_get(dg)
    me = ev.to_mesh()
    bm = bmesh.new()
    bm.from_mesh(me)
    bm.transform(ev.matrix_world)
    bm.verts.ensure_lookup_table()
    bm.faces.ensure_lookup_table()
    ev.to_mesh_clear()
    return bm


def volume_of(bm):
    try:
        return abs(bm.calc_volume(signed=True))
    except Exception:
        return 0.0


def self_pairs(bm):
    """Distinct pairs of faces that pass through each other."""
    try:
        tree = BVHTree.FromBMesh(bm, epsilon=1e-5)
        return len({(a, b) if a < b else (b, a)
                    for a, b in tree.overlap(tree) if a != b})
    except Exception:
        return -1


def dominant(mesh, bones):
    """vertex index -> the bone that owns it, by largest weight.

    Computed ONCE against the rest mesh and reused for every pose, so a pose
    cannot change which bone a vertex is attributed to and the ratios below
    compare the same set of vertices to itself.
    """
    names = {g.index: g.name for g in mesh.vertex_groups}
    owned = {}
    for v in mesh.data.vertices:
        best, weight = "", 0.0
        for g in v.groups:
            name = names.get(g.group, "")
            if name in bones and g.weight > weight:
                best, weight = name, g.weight
        if best:
            owned.setdefault(best, []).append(v.index)
    return owned


def segments(arm):
    """Every deform bone's posed head and tail, in world space."""
    mw = arm.matrix_world
    return {pb.name: (mw @ pb.head, mw @ pb.tail) for pb in arm.pose.bones}


def radii(bm, owned, segs):
    """Mean perpendicular distance of a bone's own vertices from its own axis.

    Measured against the POSED axis, which is what makes it a pinch detector
    rather than a displacement detector: a limb that swings 90 degrees and keeps
    its shape reports the same radius it had at rest.
    """
    out = {}
    for name, verts in owned.items():
        seg = segs.get(name)
        if not seg or not verts:
            continue
        head, tail = seg
        axis = tail - head
        length = axis.length
        if length < 1e-6:
            continue
        axis = axis / length
        total = 0.0
        for i in verts:
            d = bm.verts[i].co - head
            total += (d - axis * d.dot(axis)).length
        out[name] = total / len(verts)
    return out


def rest_pose(arm):
    for pb in arm.pose.bones:
        pb.rotation_mode = "XYZ"
        pb.rotation_euler = (0.0, 0.0, 0.0)
        pb.location = (0.0, 0.0, 0.0)
        pb.scale = (1.0, 1.0, 1.0)


for o in list(bpy.context.scene.objects):
    bpy.data.objects.remove(o, do_unlink=True)
bpy.ops.import_scene.gltf(filepath=P["model"])

arms = [o for o in bpy.context.scene.objects if o.type == "ARMATURE"]
meshes = [o for o in bpy.context.scene.objects if o.type == "MESH"]
out = {"ok": True, "model": P["model"], "armatures": len(arms),
       "meshes": len(meshes)}

if not arms or not meshes:
    out["ok"] = False
    out["error"] = ("no %s in %s, the deformation gate needs a RIGGED model, "
                    "which is what blender_rig produces"
                    % ("armature" if not arms else "mesh", P["model"]))
    print("__MARK__" + json.dumps(out))
else:
    arm = arms[0]
    mesh = max(meshes, key=lambda o: len(o.data.polygons))
    dg = bpy.context.evaluated_depsgraph_get()
    bones = {b.name for b in arm.data.bones if b.use_deform}
    out["deform_bones"] = len(bones)

    rest_pose(arm)
    bpy.context.view_layer.update()
    dg.update()
    bm = eval_bm(mesh, dg)

    # A GENERATIVE MODIFIER BREAKS THE INDEX CORRESPONDENCE, and silently. Every
    # ratio below pairs evaluated vertex i with rest vertex i; a subsurf or a
    # mirror in the stack renumbers them and the pinch table becomes noise that
    # reads like a verdict. Say so and drop that half of the report instead.
    aligned = len(bm.verts) == len(mesh.data.vertices)
    owned = dominant(mesh, bones) if aligned else {}
    rest_co = [v.co.copy() for v in bm.verts]
    rest = {"volume": volume_of(bm), "verts": len(bm.verts),
            "faces": len(bm.faces), "self_pairs": self_pairs(bm),
            "vertex_aligned": aligned,
            # IS THIS MESH EVEN DRIVEN BY THE ARMATURE? Caught the hard way: the
            # first real run of this gate reported "passed", six green poses and
            # zero issues, on a model whose mesh carried no armature modifier at
            # all. Nothing moved, so nothing could pinch, and a gate that passes
            # an inert object is worse than no gate. Everything below is
            # measured against this.
            "armature_modifier": any(m.type == "ARMATURE" and m.object is arm
                                     for m in mesh.modifiers),
            "vertex_groups": len(mesh.vertex_groups)}
    if not aligned:
        rest["note"] = ("a generative modifier changes the vertex count, so "
                        "per-bone pinch cannot be measured, volume and "
                        "intersection still can")
    rest_radii = radii(bm, owned, segments(arm))
    rest["owned_bones"] = len(owned)
    bm.free()
    out["rest"] = rest

    # --- the render rig: one camera that fits the REST silhouette, and it does
    # not move between poses. A camera refitted per pose hides exactly what this
    # is looking for, because a collapsed limb reframes as a smaller subject.
    if P["render"]:
        corners = [mesh.matrix_world @ Vector(c) for c in mesh.bound_box]
        centre = sum(corners, Vector()) / 8.0
        reach = max((c - centre).length for c in corners) or 1.0
        cam_data = bpy.data.cameras.new("FlexCam")
        cam_data.sensor_fit = "HORIZONTAL"
        cam_data.angle = math.radians(45.0)
        cam = bpy.data.objects.new("FlexCam", cam_data)
        bpy.context.scene.collection.objects.link(cam)
        cam.rotation_euler = (math.radians(90), 0, 0)
        # 2.6x reach, not a fitted distance: a raised arm and a folded knee both
        # leave the rest bounding box, and a frame that crops the pose crops the
        # evidence.
        cam.location = (centre.x, centre.y - reach * 2.6, centre.z)
        bpy.context.scene.camera = cam
        scene = bpy.context.scene
        set_engine(scene, P["engine"])
        scene.render.resolution_x, scene.render.resolution_y = P["size"]
        scene.render.image_settings.file_format = "PNG"
        scene.render.film_transparent = False
        try:
            shading = scene.display.shading
            shading.light = "STUDIO"
            shading.color_type = "SINGLE"
            shading.show_shadows = True
            shading.show_cavity = True
        except Exception:
            pass

    poses = []
    for label, bone, axis, degrees in P["poses"]:
        pb = arm.pose.bones.get(bone)
        record = {"label": label, "bone": bone, "axis": axis,
                  "degrees": degrees}
        if pb is None:
            record["skipped"] = "no bone %r on this armature" % bone
            poses.append(record)
            continue
        rest_pose(arm)
        pb.rotation_mode = "XYZ"
        angle = math.radians(degrees)
        pb.rotation_euler = {"X": (angle, 0, 0), "Y": (0, angle, 0),
                             "Z": (0, 0, angle)}[axis]
        bpy.context.view_layer.update()
        dg.update()
        posed = eval_bm(mesh, dg)
        record["volume_ratio"] = (round(volume_of(posed) / rest["volume"], 4)
                                  if rest["volume"] > 1e-9 else None)
        # DID ANYTHING MOVE. The cheapest possible fact and the one that decides
        # whether every other number in this record means anything.
        moved = 0.0
        if len(posed.verts) == len(rest_co):
            for i, co in enumerate(rest_co):
                d = (posed.verts[i].co - co).length
                if d > moved:
                    moved = d
        record["max_displacement"] = round(moved, 5)
        pairs = self_pairs(posed)
        record["self_pairs"] = pairs
        record["new_self_pairs"] = (pairs - rest["self_pairs"]
                                    if pairs >= 0 and rest["self_pairs"] >= 0
                                    else None)
        if aligned:
            now = radii(posed, owned, segments(arm))
            table = {}
            for name, value in now.items():
                base = rest_radii.get(name) or 0.0
                if base > 1e-6:
                    table[name] = round(value / base, 4)
            if table:
                worst = min(table.items(), key=lambda kv: kv[1])
                record["worst_pinch"] = {"bone": worst[0], "ratio": worst[1]}
            # ONLY THE BONES THAT MOVED. THE FULL TABLE DOES NOT FIT DOWN THE
            # PIPE. run_script keeps the last 4000 characters of stdout, a
            # 23-bone table per pose is ~1.1 KB, and six poses of it pushed the
            # front of the marked JSON line off the top, so the report parsed
            # as absent and flex() reported "no report from Blender" on a run
            # that had worked perfectly. Twenty entries reading 1.0 were never
            # the useful part anyway.
            record["pinch"] = dict(sorted(
                ((k, v) for k, v in table.items() if abs(v - 1.0) > 0.005),
                key=lambda kv: kv[1])[:6])
        posed.free()

        if P["render"]:
            path = os.path.join(P["out_dir"], "%s_%s.png" % (P["stem"], label))
            bpy.context.scene.render.filepath = path
            bpy.ops.render.render(write_still=True)
            record["render"] = path
        poses.append(record)

    rest_pose(arm)
    out["poses"] = poses
    print("__MARK__" + json.dumps(out, default=str))
'''.replace("__MARK__", _FLEX_MARK)


def flex(model: str | os.PathLike[str], out_dir: str | os.PathLike[str] = "", *,
         stem: str = "flex", poses: Optional[list] = None, render: bool = True,
         size: tuple[int, int] = (512, 512), engine: str = DEFAULT_ENGINE,
         volume_tolerance: float = 0.18, pinch_tolerance: float = 0.60,
         intersect_tolerance: float = 0.004, timeout: int = 600) -> dict:
    """Bend a rigged character and report what bending it did to the body.

    THE COMPANION PROOF TO `rig`, AND THE ONE THAT ANSWERS A DIFFERENT QUESTION.
    `rigged: true` means weights exist. This means the weights are usable: the
    volume holds, the joints do not collapse, and the limbs do not pass through
    the torso. A rig can pass the first and fail every part of the second, and
    until this existed nothing in the pipeline would have noticed.

    Returns {ok, rest, poses:[...], verdict:{passed, issues}}. `passed` False is
    a REFUSAL to call the character animatable, the same way `rigged` False is.
    The renders are on each pose record; look at them.

    volume_tolerance     how much volume a single-joint bend may lose (0.18 =
                         18%). Measured on a good bind: a 115-degree elbow costs
                         2-6%; a collapsed fan costs 25% and up.
    pinch_tolerance      the smallest acceptable posed/rest cross-section at a
                         joint. 1.0 is rigid perfection, 0.6 is a visible waist
                         on the elbow, below 0.4 is a straw.
    intersect_tolerance  new intersecting face pairs, as a fraction of face
                         count, before a pose counts as self-penetrating.
    """
    src = Path(model)
    if not src.is_file():
        return {"ok": False, "error": f"no model at {src}"}
    out = Path(out_dir or (src.parent / "flex"))
    if render:
        out.mkdir(parents=True, exist_ok=True)
    chosen = [list(p) for p in (poses or FLEX_POSES)]
    payload = {"model": str(src).replace("\\", "/"), "poses": chosen,
               "render": bool(render), "engine": engine,
               "size": [int(size[0]), int(size[1])], "stem": stem,
               "out_dir": str(out).replace("\\", "/")}
    script = _FLEX_SCRIPT.replace("__PAYLOAD__", json.dumps(payload))
    result = run_script(script, timeout=timeout, kit=False, record=False,
                        engine=engine, out_dir=str(out))
    report = _marked(result, _FLEX_MARK)
    if not report:
        return {"ok": False, "error": result.get("error") or "no report from Blender",
                "traceback": (result.get("traceback") or "")[-800:]}
    report["seconds"] = result.get("seconds")
    if report.get("ok"):
        report["verdict"] = flex_verdict(
            report, volume_tolerance=volume_tolerance,
            pinch_tolerance=pinch_tolerance,
            intersect_tolerance=intersect_tolerance)
    return report


def flex_verdict(report: dict, *, volume_tolerance: float = 0.18,
                 pinch_tolerance: float = 0.60,
                 intersect_tolerance: float = 0.004) -> dict:
    """The judgement, kept OUT of the Blender script on purpose.

    Thresholds are a policy and a caller may reasonably disagree with them; the
    measurement is a fact and it is expensive. Separating them means a project
    can re-judge a stored report without re-rendering a character.

    DEFERRED, LABELLED SO IT IS NOT LATER FILED AS A BUG: THE INTERSECT BUDGET
    MAY BE THE WRONG SHAPE RATHER THAN THE WRONG VALUE. It is
    max(8, faces * 0.004), a function of mesh density with no term for how far
    the pose actually moved the mesh. Contacts scale with displacement, and a
    pose that moves more geometry making more contacts is not obviously a
    defect. Measured when the shoulder joint was moved off the bicep and onto
    the shoulder: shoulder_raise went from 0 to 122 new face pairs and
    elbow_bend from 128 to 166, on a rig that had just got better, because the
    same rotation now swings the whole arm instead of the forearm, mean vertex
    displacement 2.910%h -> 7.099%h and 1.356%h -> 3.754%h. Giving the budget a
    displacement term is a DESIGN change and must not be done as a threshold
    tweak: retuning a threshold inside the change that moved the numbers
    destroys the evidence that the retune was justified.

    PRE-TRUNK BASELINE, and this is the control for the next change rather than
    a curiosity. In that same measurement two poses moved their intersection
    count with their displacement UNCHANGED, spine_twist 0 -> 33 new pairs at
    9.075%h -> 9.005%h, and knee_bend 40 -> 44 at 2.5268%h -> 2.5268%h,
    identical to four decimals. Neither pose drives an arm. That is the bind
    redistributing across bones the trunk work is about to move, so those four
    numbers are what the trunk change has to be read against.
    """
    rest = report.get("rest") or {}
    faces = int(rest.get("faces") or 0)
    budget = max(8, int(faces * intersect_tolerance))
    issues: list[dict] = []
    poses = report.get("poses") or []

    # INERTNESS IS CHECKED FIRST AND IT DOMINATES. A mesh that no bone drives
    # cannot lose volume, cannot pinch and cannot self-intersect, so every other
    # threshold here reports perfection on it. The first real run of this gate
    # passed exactly such a model, six green poses, zero issues, an armature
    # sitting inside a mesh that was never bound to it.
    displaced = [p.get("max_displacement") for p in poses
                 if p.get("max_displacement") is not None]
    if rest and not rest.get("armature_modifier"):
        issues.append({"pose": "*", "kind": "inert",
                       "note": "the mesh carries no armature modifier bound to "
                               "this skeleton, nothing here deforms, and every "
                               "other measurement in this report is vacuous"})
    elif rest and not rest.get("vertex_groups"):
        issues.append({"pose": "*", "kind": "inert",
                       "note": "the mesh has no vertex groups, the modifier is "
                               "attached but there are no weights for it to use"})
    elif displaced and max(displaced) < 1e-4:
        issues.append({"pose": "*", "kind": "inert",
                       "value": max(displaced),
                       "note": "no pose moved a single vertex more than 0.1 mm "
                               "- the bind is decorative"})

    for pose in poses:
        label = pose.get("label", "?")
        if pose.get("skipped"):
            issues.append({"pose": label, "kind": "skipped",
                           "note": pose["skipped"]})
            continue
        ratio = pose.get("volume_ratio")
        if ratio is not None and ratio < 1.0 - volume_tolerance:
            issues.append({"pose": label, "kind": "volume",
                           "value": ratio,
                           "note": f"body lost {(1 - ratio) * 100:.1f}% of its "
                                   "volume in one bend, a weight fan is "
                                   "collapsing the joint"})
        worst = pose.get("worst_pinch") or {}
        if worst and worst.get("ratio", 1.0) < pinch_tolerance:
            issues.append({"pose": label, "kind": "pinch",
                           "bone": worst.get("bone"), "value": worst.get("ratio"),
                           "note": f"{worst.get('bone')} keeps only "
                                   f"{worst.get('ratio', 0) * 100:.0f}% of its "
                                   "cross-section, candy-wrapper twist"})
        new_pairs = pose.get("new_self_pairs")
        if new_pairs is not None and new_pairs > budget:
            issues.append({"pose": label, "kind": "intersection",
                           "value": new_pairs,
                           "note": f"{new_pairs} face pairs that did not "
                                   "intersect at rest do in this pose, the "
                                   "limb is passing through the body"})
    return {"passed": not issues, "issues": issues,
            "checked": len(report.get("poses") or []),
            "intersect_budget": budget,
            "thresholds": {"volume": volume_tolerance,
                           "pinch": pinch_tolerance,
                           "intersect": intersect_tolerance}}


def _unmeasured(report: dict, measured, empty_note: str) -> list[dict]:
    """The guard every verdict in this file needs before it judges anything.

    AN UNKNOWN IS NOT A PASS. Each of these verdicts is a loop over a
    collection that appends an issue per fault and returns `passed=not issues`,
    which means an empty collection, a failed run, a model with no armature, a
    bind with no weights, a sweep where every pose was skipped, sails through
    as a clean bill of health. flex_verdict shipped exactly this bug and had an
    inertness clause added after a real run passed a mesh that was never bound
    to the skeleton sitting inside it; these three then reintroduced it, and a
    green `passed` with `checked: 0` is the least useful thing a gate can say.

    Returns the issues to refuse with, or [] when there is something to judge.
    """
    if not report.get("ok", False):
        return [{"kind": "unmeasured",
                 "note": "the measurement itself did not run, "
                         + (str(report.get("error") or "no report") )
                         + "; nothing was checked, so nothing can pass"}]
    if not measured:
        return [{"kind": "unmeasured", "note": empty_note}]
    return []


_WEIGHTS_MARK = "BGATE_WEIGHTS:"

_WEIGHTS_SCRIPT = '''
import bpy, json
import bmesh

P = json.loads(r"""__PAYLOAD__""")


def adjacency(bm):
    """Vertex adjacency over mesh edges, with EXACTLY coincident vertices fused.

    Mesh edges alone are the intuitive graph, and on a file that has been
    through glTF they are the wrong one. The exporter SPLITS a vertex wherever
    normals or UVs differ across it, so a single point on the surface comes
    back as two to six vertices at an identical position with no edge joining
    them. Measured on this project's own bind fixture: 940 authored vertices
    exported and re-imported as 1559, and every bone's weight set duly fell
    apart along those seams, RightUpperLeg read 14 islands where the welded
    graph shows 2. Uncorrected, this flags every bone of every clean automatic
    bind, which is worse than not checking at all: a gate that is always red
    teaches the agent to ignore it.

    Fusing only EXACT position matches is the point, and it keeps the promise
    the edge-only version was written to keep: two vertices a millimetre apart
    across a genuine seam still share no edge and still count separately. An
    exporter split is not a millimetre apart, it is one coordinate written
    twice, bit for bit, because both copies came from the same source vertex.
    """
    at = {}
    for v in bm.verts:
        at.setdefault(tuple(v.co), []).append(v.index)
    adj = {v.index: set() for v in bm.verts}
    for e in bm.edges:
        a, b = e.verts[0].index, e.verts[1].index
        adj[a].add(b)
        adj[b].add(a)
    for same_point in at.values():
        if len(same_point) > 1:
            for i in same_point:
                adj[i].update(j for j in same_point if j != i)
    return adj


def components(adj, indices):
    """Connected components of a vertex-index subset over `adj`."""
    remaining = set(indices)
    out = []
    while remaining:
        start = remaining.pop()
        seen = {start}
        stack = [start]
        while stack:
            i = stack.pop()
            for j in adj.get(i, ()):
                if j in remaining:
                    remaining.discard(j)
                    seen.add(j)
                    stack.append(j)
        out.append(seen)
    return out


for o in list(bpy.context.scene.objects):
    bpy.data.objects.remove(o, do_unlink=True)
bpy.ops.import_scene.gltf(filepath=P["model"])

arms = [o for o in bpy.context.scene.objects if o.type == "ARMATURE"]
meshes = [o for o in bpy.context.scene.objects if o.type == "MESH"]
out = {"ok": True, "model": P["model"]}

if not arms or not meshes:
    out["ok"] = False
    out["error"] = "no armature/mesh pair in %s" % P["model"]
    print("__MARK__" + json.dumps(out))
else:
    arm = arms[0]
    mesh = max(meshes, key=lambda o: len(o.data.polygons))
    bones = {b.name for b in arm.data.bones if b.use_deform}
    bm = bmesh.new()
    bm.from_mesh(mesh.data)
    bm.verts.ensure_lookup_table()

    groups = {g.index: g.name for g in mesh.vertex_groups}
    threshold = P["threshold"]
    by_bone = {}
    for v in mesh.data.vertices:
        for g in v.groups:
            name = groups.get(g.group, "")
            if name in bones and g.weight >= threshold:
                by_bone.setdefault(name, []).append(v.index)

    # THE MESH'S OWN SHELLS ARE THE BASELINE, NOT ONE.
    #
    # "One bone drives one contiguous patch" is only true of a mesh that is
    # itself one piece. This pipeline assembles characters from joined
    # primitives, so a body is routinely 9 disconnected shells and a hip bone
    # legitimately spans three of them; shells() elsewhere in this file records
    # a real user character at 940. Counting islands against a hardcoded 1 makes
    # every such bone a false positive. Counting them against the number of
    # shells the bone actually touches asks the question that was meant: does
    # the paint split WITHIN a piece of mesh, where nothing but a stray brush
    # stroke could have put it.
    adj = adjacency(bm)
    shell_of = {}
    for si, shell in enumerate(components(adj, [v.index for v in bm.verts])):
        for i in shell:
            shell_of[i] = si

    report = {}
    for name, indices in by_bone.items():
        sizes = sorted((len(c) for c in components(adj, indices)), reverse=True)
        touched = len({shell_of.get(i, -1) for i in indices})
        report[name] = {"vertex_count": len(indices), "islands": len(sizes),
                        "shells": touched,
                        "sizes": sizes[:8],
                        # Summed here, off the FULL list, because `sizes` above
                        # is truncated for the stdout budget and summing the
                        # truncated copy under-reports every bone past 8 islands.
                        "bleed_vertices": sum(sizes[touched:]),
                        "largest_fraction": round(sizes[0] / len(indices), 4)}
    bm.free()
    out["bones"] = report
    out["deform_bones"] = len(bones)
    out["mesh_shells"] = len(set(shell_of.values()))
    print("__MARK__" + json.dumps(out))
'''.replace("__MARK__", _WEIGHTS_MARK)


def weight_islands(model: str | os.PathLike[str], *, threshold: float = 0.02,
                   timeout: int = 300) -> dict:
    """Per deform bone, how many disconnected regions its weight paint covers.

    A bone that legitimately drives one contiguous patch of the mesh reports
    one island. More than one means paint landed on a second, unconnected
    patch too, a hand weighted partly to Spine because a brush stroke
    crossed empty space in the viewport rather than the mesh surface.

    Returns {ok, bones: {name: {vertex_count, islands, sizes, largest_fraction}}}.
    Measurement only, judge the result with weight_islands_verdict.
    """
    src = Path(model)
    if not src.is_file():
        return {"ok": False, "error": f"no model at {src}"}
    payload = {"model": str(src).replace("\\", "/"), "threshold": float(threshold)}
    script = _WEIGHTS_SCRIPT.replace("__PAYLOAD__", json.dumps(payload))
    result = run_script(script, timeout=timeout, kit=False, record=False)
    report = _marked(result, _WEIGHTS_MARK)
    if not report:
        return {"ok": False, "error": result.get("error") or "no report from Blender",
                "traceback": (result.get("traceback") or "")[-800:]}
    report["seconds"] = result.get("seconds")
    return report


def weight_islands_verdict(report: dict, *, min_bleed_vertices: int = 3) -> dict:
    """The judgement, kept OUT of the Blender script, same split as flex_verdict.

    A bone is flagged when its weights form MORE islands than the number of
    mesh shells it touches, paint that split inside a single connected piece
    of surface, which nothing but a stray stroke explains. Spanning several
    shells is not itself a fault; see the script's own note.

    min_bleed_vertices filters noise: a single stray vertex one brush stroke
    missed is a cleanup nit, not the failure this exists to catch.
    """
    issues = _unmeasured(report, report.get("bones"),
                         "no deform bone carried a single weight above the "
                         "threshold, nothing here was measured, and a pass "
                         "would mean 'clean' when it means 'empty'")
    if issues:
        return {"passed": False, "issues": issues, "checked": 0,
                "thresholds": {"min_bleed_vertices": min_bleed_vertices}}
    for name, info in (report.get("bones") or {}).items():
        islands = int(info.get("islands") or 0)
        shells = int(info.get("shells") or 1)
        bleed = int(info.get("bleed_vertices") or 0)
        if islands > shells and bleed >= min_bleed_vertices:
            issues.append({"bone": name, "kind": "bleed",
                           "islands": islands, "shells": shells,
                           "bleed_vertices": bleed,
                           "largest_fraction": info.get("largest_fraction"),
                           "note": f"{name}'s weight paint splits into "
                                   f"{islands} regions across {shells} piece"
                                   f"{'s' if shells != 1 else ''} of mesh, "
                                   f"{bleed} vertices sit off the bone's own "
                                   "patch on a surface it could not have "
                                   "reached by following the geometry"})
    return {"passed": not issues, "issues": issues,
            "checked": len(report.get("bones") or {}),
            "thresholds": {"min_bleed_vertices": min_bleed_vertices}}


# ---------------------------------------------------------------------------
# The shipped humanoid template
# ---------------------------------------------------------------------------
# WHY THIS SHIPS RATHER THAN BEING BUILT PER PROJECT. Every generated character
# used to invent its own proportions, so the skeleton had to be bent to fit each
# one and no two characters could share an animation. Conditioning the PLATE on
# a fixed reference inverts that: the art conforms to the skeleton, `limbs`
# stays at 1.0, and a clip authored for one character plays on the next.
#
# Measured on one character, bones further than 6 cm from any mesh vertex:
#   template scaled by height only ............ 16 of 24
#   landmark fitting alone ..................... 5 of 23
#   plate conditioned on this reference alone .. 8 of 23
#   both ....................................... 0 of 23, and 0 unweighted
# NOT templates/3d, that directory IS the Godot project scaffold that
# `bgate init --kind 3d` copies wholesale into a user's game, so anything
# dropped there lands in every new project root. templates/humanoid is
# shipped by the same package-data glob and copied by nothing.
TEMPLATE_DIR = Path(__file__).resolve().parent.parent / "templates" / "humanoid"
HUMANOID_SKELETON = TEMPLATE_DIR / "humanoid_skeleton.glb"
HUMANOID_POSE_FRONT = TEMPLATE_DIR / "humanoid_pose_front.png"
HUMANOID_POSE_SIDE = TEMPLATE_DIR / "humanoid_pose_side.png"

# The bone set every humanoid out of this pipeline carries. Godot's humanoid
# profile names, so BoneMap retargeting works and clips move between characters.
HUMANOID_BONES = (
    "Root", "Hips", "Spine", "Chest", "UpperChest", "Neck", "Head",
    "LeftShoulder", "LeftUpperArm", "LeftLowerArm", "LeftHand",
    "RightShoulder", "RightUpperArm", "RightLowerArm", "RightHand",
    "LeftUpperLeg", "LeftLowerLeg", "LeftFoot", "LeftToes",
    "RightUpperLeg", "RightLowerLeg", "RightFoot", "RightToes",
)

# THE SAME 15 NAMES godot.py's retarget_check calls `essential` (see
# godot.py's _RETARGET_GD, "what retargeting actually needs is the trunk and
# the four limbs"). Kept in sync by hand, not by import, one lives in
# embedded GDScript, the other in Python, so a change to either needs its
# twin updated too. This subset is checked HERE, in Blender, right after
# rig(), purely as a fast pre-check: a misnamed or missing essential bone is
# then visible before the Godot round-trip retarget_check requires, not
# instead of it. Coverage is the only question Blender can answer for
# itself, HIERARCHY (does rotating a shoulder move the hand) and BINDING
# (does a clip drive it) need Skeleton3D's own transform propagation and
# cannot be faked here, which is why retarget_check remains the authority on
# those two.
ESSENTIAL_HUMANOID_BONES = (
    "Hips", "Spine", "Head", "LeftUpperArm", "LeftLowerArm", "LeftHand",
    "RightUpperArm", "RightLowerArm", "RightHand", "LeftUpperLeg",
    "LeftLowerLeg", "LeftFoot", "RightUpperLeg", "RightLowerLeg", "RightFoot",
)


def humanoid_coverage_verdict(bone_names, essential=ESSENTIAL_HUMANOID_BONES) -> dict:
    """Are the bones a humanoid clip needs present, under the exact name.

    Exact-name, not fuzzy: a BoneMap-free retarget only works because the
    profile matches by string, so "LeftUpperArm_1" or "Left_Upper_Arm" is a
    miss even though a human reads it as the same bone.
    """
    present = set(bone_names or [])
    missing = [b for b in essential if b not in present]
    return {"passed": not missing, "missing": missing,
            "checked": len(essential), "found": len(essential) - len(missing)}

# THE QUADRUPED SKELETON. No engine profile names these - Godot has no
# quadruped SkeletonProfile - so they are chosen to READ, and every tool that
# takes a foot name (animation_contacts, the support gate, blender_animate's
# quadruped gaits) speaks them. See quadpose.py.
QUADRUPED_BONES = (
    "Root", "Hips", "Spine", "Chest", "Neck", "Head", "Tail1", "Tail2",
    "LeftFrontUpperLeg", "LeftFrontLowerLeg", "LeftFrontFoot",
    "RightFrontUpperLeg", "RightFrontLowerLeg", "RightFrontFoot",
    "LeftBackUpperLeg", "LeftBackLowerLeg", "LeftBackFoot",
    "RightBackUpperLeg", "RightBackLowerLeg", "RightBackFoot",
)
ESSENTIAL_QUADRUPED_BONES = tuple(
    b for b in QUADRUPED_BONES if b not in ("Root", "Tail1", "Tail2"))
QUADRUPED_FEET = ("LeftFrontFoot", "RightFrontFoot", "LeftBackFoot", "RightBackFoot")
RIG_KINDS = ("humanoid", "quadruped", "none")


def quadruped_coverage_verdict(bone_names) -> dict:
    return humanoid_coverage_verdict(bone_names, essential=ESSENTIAL_QUADRUPED_BONES)


# What a plate has to say to come back in the template's stance. Handed to the
# caller rather than hidden, because the art seat writes the rest of the prompt.
POSE_CLAUSE = (
    "standing in a T-pose exactly like the reference figure: arms straight out "
    "sideways at shoulder height, palms down, legs straight, feet flat and "
    "shoulder width apart, symmetrical, facing the camera. Entire body visible "
    "from head to feet with clear margin, even flat lighting, no cast shadows"
)


def humanoid_template() -> dict:
    """The shipped skeleton, its pose plates, and how to use them.

    Everything a caller needs to make a character that rigs on the first try:
    the reference image to condition the plate on, the bone names it will get,
    and the prompt clause that keeps the art in the template's stance.
    """
    present = HUMANOID_SKELETON.is_file() and HUMANOID_POSE_FRONT.is_file()
    return {
        "ok": present,
        "skeleton": str(HUMANOID_SKELETON),
        "pose_front": str(HUMANOID_POSE_FRONT),
        "pose_side": str(HUMANOID_POSE_SIDE),
        "bones": list(HUMANOID_BONES),
        "pose_clause": POSE_CLAUSE,
        "reason": "" if present else
                  f"template assets missing from {TEMPLATE_DIR}, a source "
                  "checkout without them, or a wheel built before they shipped",
        "how": [
            "image_generate(..., ref_images=[pose_front]), the plate comes "
            "back in the template's stance instead of inventing one",
            "KEY THE PLATE. An opaque background becomes geometry: measured "
            "2.8x slower and 21% non-manifold against 16% for the same subject",
            "blender_generate(plate, out), draft mesh",
            "blender_rig(mesh, out), adopt, fit, bind, and prove the bind",
            "godot_deliver_asset(project, rigged), .tscn, verified in-engine",
        ],
    }


_TDEV_MARK = "BGATE_TDEV:"

_TDEV_SCRIPT = '''
import bpy, json

P = json.loads(r"""__PAYLOAD__""")


def lengths_of(armature, height):
    """Every bone's LENGTH as a fraction of body height, plus its parent.

    LENGTHS, NOT HEAD POSITIONS, AND THE DIFFERENCE IS THE ENTIRE CHECK.

    A head position is stance-dependent, and the two sides of this comparison
    are never in the same stance: rig() defaults to pose="a" while a reference
    is built in whatever stance it was asked for. The first version of this
    check reported both hands 0.154 body-heights out against a 0.08 threshold,
    perfectly mirrored left to right, with every non-arm bone at exactly 0.0 -
    it was measuring the arm swing, not a fit fault, and it failed every
    correctly-rigged character in the pipeline.

    Bone length is invariant under both stance and translation: rotating a
    joint does not change the length of the bone below it, and neither does
    moving the whole rig off the origin. `parent` rides along so a rig that
    kept the 23 names but rewired the chain is still caught.

    ONE RULE FOR BOTH SIDES: a bone with children is measured to its FIRST
    CHILD'S HEAD, not to its own tail. That is what glTF can carry, it stores
    joints, not tails, so it is what an imported candidate's length already
    is, and applying it to a generated reference too is what keeps the two
    comparable. Measured when it was not applied: bg_human authors Root's tail
    at 0.1 of chin height while its child Hips sits at 0.26, so the reference
    read 0.0789 against a candidate's 0.3393 and the gate reported a quarter of
    a body height of "deviation" that was entirely the two sides measuring
    different things.
    """
    world = armature.matrix_world
    kids = {}
    for bone in armature.data.bones:
        if bone.parent is not None:
            kids.setdefault(bone.parent.name, []).append(bone)
    out = {}
    for bone in armature.data.bones:
        head = world @ bone.head_local
        mine = kids.get(bone.name)
        tail = (world @ mine[0].head_local) if mine else (
            world @ bone.tail_local)
        out[bone.name] = [round((tail - head).length / height, 5),
                          bone.parent.name if bone.parent else ""]
    return out


def from_file(path):
    for o in list(bpy.context.scene.objects):
        bpy.data.objects.remove(o, do_unlink=True)
    bpy.ops.import_scene.gltf(filepath=path)
    arms = [o for o in bpy.context.scene.objects if o.type == "ARMATURE"]
    meshes = [o for o in bpy.context.scene.objects if o.type == "MESH"]
    if not arms:
        return None, 0.0, None, "no armature in %s" % path
    if not meshes:
        # NOT a fallback to height 1.0. That silently left one side of the
        # comparison in metres while the other was height-normalised.
        return None, 0.0, None, ("no mesh in %s, body height is what every "
                                 "length here is a fraction of" % path)
    mesh = max(meshes, key=lambda o: len(o.data.polygons))
    height = max(mesh.dimensions[2], 1e-6)
    world = mesh.matrix_world
    marks = body_landmarks([tuple(world @ v.co) for v in mesh.data.vertices])
    return lengths_of(arms[0], height), height, marks, ""


def from_canon(axes):
    """A reference skeleton built at the candidate's OWN derived proportions.

    THE GATE NO LONGER JUDGES EVERY CHARACTER AGAINST AN ADULT. A 4.44-head
    figure is an art choice, and a gate that fires on style gets switched off
    inside a week, which is worse than never having shipped it. bg_human
    already takes the axes; this check simply was not using them.
    """
    for o in list(bpy.context.scene.objects):
        bpy.data.objects.remove(o, do_unlink=True)
    bg_human(height=axes["height"], heads=axes["heads"], build=axes["build"],
             limbs=axes["limbs"], shoulders=axes["shoulders"], rig=True,
             name="Canon", pose="t", finish=True)
    arms = [o for o in bpy.context.scene.objects if o.type == "ARMATURE"]
    meshes = [o for o in bpy.context.scene.objects if o.type == "MESH"]
    if not arms or not meshes:
        return None, 0.0, "bg_human built no %s" % (
            "armature" if not arms else "mesh")
    mesh = max(meshes, key=lambda o: len(o.data.polygons))
    return lengths_of(arms[0], max(mesh.dimensions[2], 1e-6)), \
        max(mesh.dimensions[2], 1e-6), ""


cand, cand_height, cand_marks, cand_error = from_file(P["candidate"])
axes = None
ref = ref_height = None
ref_error = ""
if cand_marks is not None:
    axes = derive_parameters(cand_marks, heads_pin=P.get("heads_pin"))
    if P.get("limbs_pin"):
        axes["limbs"] = {"value": float(P["limbs_pin"]), "measured": False,
                         "from": "pinned by the project", "why": ""}
if P.get("reference"):
    ref, ref_height, _ref_marks, ref_error = from_file(P["reference"])
elif axes is not None and axes["complete"]:
    ref, ref_height, ref_error = from_canon(
        {k: axes[k]["value"] for k in ("height", "heads", "limbs",
                                       "build", "shoulders")})
else:
    ref_error = ("the candidate's own proportions could not be derived, so "
                 "there is nothing to build a reference at: "
                 + ((axes or {}).get("heads", {}).get("why")
                    or (axes or {}).get("limbs", {}).get("why")
                    or "no landmarks"))

out = {"ok": bool(ref and cand),
       "reference_height": ref_height or 0.0, "candidate_height": cand_height,
       "reference_bones": ref or {}, "candidate_bones": cand or {},
       "axes": axes or {},
       "reference_from": "file" if P.get("reference") else "canon"}
if not out["ok"]:
    out["error"] = cand_error or ref_error or "nothing to compare"
# TO A FILE. Two bone tables came to 3580 characters on a 23-bone rig and were
# three bones from silence; the derivation pushes it past run_script's 4000.
with open(P["dump"], "w") as handle:
    json.dump(out, handle)
print("__MARK__" + json.dumps({"ok": out["ok"], "dumped": True}))
'''.replace("__MARK__", _TDEV_MARK)


def template_deviation(model: str | os.PathLike[str], *,
                       reference: Optional[str | os.PathLike[str]] = None,
                       heads: Optional[float] = None,
                       limbs: Optional[float] = None,
                       timeout: int = 300) -> dict:
    """How far a rigged character's proportions sit from the canon's, at ITS
    OWN head count, not an adult's.

    WHAT CHANGED AND WHY. This used to compare every character against one
    shipped 7.5-head skeleton, so a stylised figure failed for being stylised.
    A 4.44-head character is an art choice, and a gate that fires on style gets
    switched off inside a week, which is worse than never having shipped it.
    bg_proportions has always taken height, heads, build and limbs; the
    reference is now built at the candidate's own values for them.

    DERIVED, NEVER SOLVED. The axes come from landmarks measured off the
    candidate's MESH, crown, neck base, crotch, and never from whatever
    values would minimise the deviation. The safety property is structural
    rather than careful: the parameters come from the mesh and the comparison
    is of BONES, so moving a bone cannot move the reference it is judged
    against. See bodymeasure.derive_parameters, and the acceptance test that
    breaks a rig and checks the derivation does not absorb it.

    Two axes are deliberately NOT derived, `build`, which changes no length
    this compares, and `shoulders`, which changes only the single row it would
    be fitted to. Deriving that one would be solving.

    heads / limbs pin an axis: a project whose character IS adult canon says so
    and gets the strict comparison. A pin beats the measurement; the default is
    to measure.

    reference= still takes a file and then no derivation is used at all, which
    is the way to compare two specific rigs against each other.

    LENGTHS RATHER THAN JOINT POSITIONS because the two skeletons are never
    posed alike. NOT a weight comparison: RigNet-style weight-L1 needs both
    sides to share mesh topology, which is never true here.
    """
    src = Path(model)
    if not src.is_file():
        return {"ok": False, "error": f"no model at {src}"}
    ref = Path(reference) if reference else None
    if ref is not None and not ref.is_file():
        return {"ok": False, "error": f"no reference skeleton at {ref}"}
    with tempfile.TemporaryDirectory(prefix="bgate_tdev_") as tmp:
        dump = Path(tmp) / "tdev.json"
        payload = {"candidate": str(src).replace("\\", "/"),
                   "reference": str(ref).replace("\\", "/") if ref else "",
                   "heads_pin": heads, "limbs_pin": limbs,
                   "dump": str(dump).replace("\\", "/")}
        script = _measured(
            _TDEV_SCRIPT.replace("__PAYLOAD__", json.dumps(payload)))
        result = run_script(script, timeout=timeout, record=False)
        marked = _marked(result, _TDEV_MARK)
        if not marked or not dump.is_file():
            return {"ok": False,
                    "error": result.get("error") or "no report from Blender",
                    "traceback": (result.get("traceback") or "")[-800:]}
        report = json.loads(dump.read_text(encoding="utf-8"))
    report["seconds"] = result.get("seconds")
    return report


def _invented_tails(*tables: dict) -> set:
    """The bones whose LENGTH in these reports is an importer's invention.

    GLTF DOES NOT STORE BONE TAILS. It stores joint nodes, translation,
    rotation, scale, children, and nothing else; read straight out of the JSON
    chunk of the files this compares, the joint nodes carry exactly
    ['children', 'name', 'rotation', 'scale', 'translation'] and the files
    declare no extensions at all. So there is no field a tail could hide in.

    For a bone with children the importer's guess is not a guess: the tail goes
    to the child's head, which is the right answer and is what every rigger
    means by that bone's length. For a LEAF there is no child, and the importer
    hands it its parent's length. Measured on both sides at once: Head = Neck =
    0.0117, each Hand = its LowerArm, each Toes = its Foot. A leaf's row is
    therefore a DUPLICATE of its parent's row, and a duplicate is not a second
    measurement.

    That matters because of what it did to `checked`. Five of 23 rows carried
    no information of their own and every one read dev 0.0000, so a verdict
    reported 23 bones compared when 18 were compared and 5 were echoes -
    coverage overstated by 28%. An unknown is not a pass, and a number derived
    from an importer's guess is not a measurement; neither gets counted.

    A REFERENCE BUILT BY bg_human RATHER THAN IMPORTED still gets the same
    treatment, and deliberately so. Its leaves have real authored tails, but
    the candidate's do not, and comparing a real length against an invented one
    is worse than comparing two inventions. The rule is a property of what can
    be known about the CANDIDATE.

    Comparing leaf POSITIONS instead is not the way out. That is the version
    that reported both hands 0.154 body-heights out on a correctly-rigged
    character because the two skeletons were in different stances.

    AND THE SAME ARGUMENT RETIRES A FORK. A bone with SEVERAL children has no
    single length either: Hips carries Spine and both UpperLegs, so "how long
    is Hips" is "to the spine" (a torso length) or "to a hip joint" (half a
    pelvis width) depending only on which child gets picked, and the two are
    different quantities that happen to share a row. Whichever rule picks one,
    the number it produces is not a measurement of a named thing. Measured on a
    real character the choice moved that row by 0.078 of body height, most of
    the way to the bound it is judged against. Hips and UpperChest come out
    with the leaves.

    Returns every name whose length is not one well-defined quantity.
    """
    out = set()
    for table in tables:
        children = {}
        for name, row in table.items():
            if row[1]:
                children.setdefault(row[1], []).append(name)
        out |= {name for name in table if name not in children}      # leaves
        out |= {name for name, kids in children.items() if len(kids) > 1}
    return out


def template_deviation_verdict(report: dict, *, max_deviation: float = 0.08) -> dict:
    """The judgement, kept OUT of the Blender script, same split as flex_verdict.

    max_deviation is how far ONE bone's length may differ from the template's,
    as a fraction of body height. 0.08 carries over the tolerance band of the
    6 cm-on-a-1.8m-figure incident documented against humanoid_template, but
    note it is applied to a different quantity than it was when this compared
    joint positions, it is a gross-error line (a limb collapsed to nothing, or
    stretched across the body), not a proportional-fidelity one, and it has not
    been validated against a corpus of known-good characters. Fitting is MEANT
    to adapt the template to each body; only a length that no fit would produce
    should trip this. That admission stands: changing WHAT this compares
    against and changing HOW MUCH deviation it tolerates are two decisions, and
    only the first has been made.

    LEAF BONES ARE EXCLUDED FROM THE LENGTH COMPARISON, see _invented_tails
    for why their lengths are an importer's echo of their parents rather than a
    second measurement. Their PARENT is stored, so their hierarchy is still
    checked; `checked` counts only the lengths actually compared, and
    `excluded` names the rest.

    WHAT THIS DELIBERATELY LEAVES DARK, so it is not filed as a bug: with the
    leaves out, the gate says nothing about hand size, foot size or head size.
    It never honestly did, those five rows only ever repeated the forearm, the
    foot and the neck.

    DEFERRED, LABELLED: THERE IS NO FLOOR UNDER `checked`, AND IT NOW MOVES.
    Excluding the leaves turned coverage into a quantity that varies with the
    candidate, and nothing here refuses a nearly-empty comparison. `passed:
    True, checked: 2` is reachable two ways, a candidate sharing only a
    handful of names with the template, or a cascade of the only-child knock-off
    above, where reparenting one leaf costs its old parent too. Either way the
    verdict reads as "proportions verified" on a twelfth of a skeleton.

    This is the same padded-collection family as the invented tails, one step
    along: the EMPTY case refuses correctly through _unmeasured, and the nearly
    empty one sails through. Zero bones checked is not zero bones wrong, and
    neither is two.

    The fix is to report coverage as a ratio beside `checked` and refuse below
    a justified floor. It is deliberately NOT done here: it is small, and small
    is exactly why it must land alone rather than riding along with a change
    that moves the skeleton, every step in this sequence has been provable
    because only one thing moved at a time.
    """
    ref = report.get("reference_bones") or {}
    cand = report.get("candidate_bones") or {}
    both = sorted(set(ref) & set(cand))
    invented = _invented_tails(ref, cand)
    shared = [name for name in both if name not in invented]
    excluded = sorted(name for name in both if name in invented)
    if not report.get("ok", False):
        return {"passed": False, "checked": 0, "excluded": excluded,
                "deviations": {}, "threshold": max_deviation,
                "issues": _unmeasured(report, shared, "")}
    # THE HIERARCHY PASS RUNS EVEN WHEN NO LENGTH DOES. An early return here
    # meant a rig whose every shared bone was a leaf reported "unmeasured" and
    # never looked at the chain, but a leaf's PARENT is stored, so a rewired
    # skeleton was going unreported by the one check that could still see it.
    issues = []
    deviations = {}
    for name in both:
        ref_len, ref_parent = ref[name][0], ref[name][1]
        cand_len, cand_parent = cand[name][0], cand[name][1]
        if name not in invented:
            diff = abs(ref_len - cand_len)
            deviations[name] = round(diff, 4)
            if diff > max_deviation:
                issues.append({"bone": name, "kind": "proportion",
                               "value": round(diff, 4),
                               "reference": ref_len, "candidate": cand_len,
                               "note": f"{name} is {cand_len:.3f} body-heights "
                                       f"long where the template makes it "
                                       f"{ref_len:.3f}, a fit that mis-solved "
                                       "this limb rather than scaling it to "
                                       "the character"})
        # THE PARENT IS STORED even when the tail is not, so a leaf is still
        # held to the chain it hangs off.
        if ref_parent != cand_parent:
            issues.append({"bone": name, "kind": "hierarchy",
                           "reference": ref_parent, "candidate": cand_parent,
                           "note": f"{name} hangs off "
                                   f"{cand_parent or '(root)'} here and off "
                                   f"{ref_parent or '(root)'} in the template "
                                   "- same names, different chain, so nothing "
                                   "retargeted onto this rig will land right"})
    issues = _unmeasured(report, shared,
                         "no bone here has a length worth comparing, either "
                         "the two skeletons share no name (a candidate on a "
                         "different scheme, mixamorig:Hips and friends), or "
                         "every name they do share is a leaf whose tail the "
                         "importer invented. Zero bones checked is not zero "
                         "bones wrong") + issues
    return {"passed": not issues, "issues": issues, "checked": len(shared),
            "excluded": excluded, "hierarchy_checked": len(both),
            "excluded_note": "leaf bones, glTF stores no tail for them, so "
                             "their length is the importer repeating their "
                             "parent's and not a measurement of this rig",
            "deviations": deviations, "threshold": max_deviation}


# ---------------------------------------------------------------------------
# Silhouette across the flex pose sweep, EXPERIMENTAL
# ---------------------------------------------------------------------------
# WHY THIS IS A DIFFERENT QUESTION FROM flex(). Volume and pinch are 3D
# measures against the mesh itself; neither can see a failure that only shows
# up from a CAMERA'S point of view, a limb that folds directly behind the
# torso and vanishes from the silhouette while its 3D volume stays intact, or
# a shoulder that balloons outward on screen without losing any measured
# volume. This projects the SAME pose sweep flex() already runs through the
# SAME fixed, rest-fitted camera (never refit per pose, a refit-per-pose
# camera would reframe a collapsed limb back to looking normal-sized, which
# is precisely the failure flex()'s own docstring already warns about for its
# own camera) and measures the projected 2D convex-hull area.
#
# EXPERIMENTAL, and said so on purpose: no production rig-QA tool automates a
# pose-sweep silhouette check anywhere this project's research found, studios
# render sweeps and a human watches them. "Preserved" here means SANITY
# BOUNDS, not "unchanged": a pose is EXPECTED to change how a character reads
# on screen, so the verdict only flags collapse (the character nearly
# vanished from this camera) or explosion (geometry blew out far past what a
# joint rotation should produce), not any change at all.
#
# _hull_area is a real, standalone, unit-tested function rather than logic
# only inside the embedded bpy script, because this project cannot execute
# bpy code in every environment it develops in, the algorithm is validated
# here in plain Python (squares, triangles, degenerate/collinear inputs) and
# then copied verbatim into the script string below, so a bug in the geometry
# math would already have shown up in a test that runs anywhere.
def _hull_area(points: list[tuple[float, float]]) -> float:
    """2D convex hull area via the shoelace formula on Andrew's monotone chain.

    Degenerate inputs (fewer than 3 distinct points, or all collinear) report
    0.0 rather than raising, a limb that foreshortens to a line from this
    camera IS the pathology this exists to catch, not an error case to hide.
    """
    pts = sorted(set(points))
    if len(pts) < 3:
        return 0.0

    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    lower: list[tuple[float, float]] = []
    for p in pts:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 0:
            lower.pop()
        lower.append(p)
    upper: list[tuple[float, float]] = []
    for p in reversed(pts):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 0:
            upper.pop()
        upper.append(p)
    hull = lower[:-1] + upper[:-1]
    if len(hull) < 3:
        return 0.0
    area = 0.0
    for i in range(len(hull)):
        x1, y1 = hull[i]
        x2, y2 = hull[(i + 1) % len(hull)]
        area += x1 * y2 - x2 * y1
    return abs(area) / 2.0


_SILHOUETTE_MARK = "BGATE_SIL:"

# The hull_area()/cross() pair below is _hull_area ABOVE, copied verbatim -
# see the section note for why this is a deliberate duplication rather than a
# shared import (run_script's headless scripts are self-contained source
# text, not importable modules).
_SILHOUETTE_SCRIPT = '''
import bpy, json, math
from mathutils import Vector
from bpy_extras.object_utils import world_to_camera_view

P = json.loads(r"""__PAYLOAD__""")


def hull_area(points):
    pts = sorted(set(points))
    if len(pts) < 3:
        return 0.0

    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    lower = []
    for p in pts:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 0:
            lower.pop()
        lower.append(p)
    upper = []
    for p in reversed(pts):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 0:
            upper.pop()
        upper.append(p)
    hull = lower[:-1] + upper[:-1]
    if len(hull) < 3:
        return 0.0
    area = 0.0
    for i in range(len(hull)):
        x1, y1 = hull[i]
        x2, y2 = hull[(i + 1) % len(hull)]
        area += x1 * y2 - x2 * y1
    return abs(area) / 2.0


def projected(mesh_obj, dg, cam, scene):
    ev = mesh_obj.evaluated_get(dg)
    me = ev.to_mesh()
    mw = ev.matrix_world
    pts = []
    for v in me.vertices:
        ndc = world_to_camera_view(scene, cam, mw @ v.co)
        if ndc.z > 0:  # only what is actually in front of the camera
            pts.append((ndc.x, ndc.y))
    ev.to_mesh_clear()
    return pts


def rest_pose(arm):
    for pb in arm.pose.bones:
        pb.rotation_mode = "XYZ"
        pb.rotation_euler = (0.0, 0.0, 0.0)
        pb.location = (0.0, 0.0, 0.0)
        pb.scale = (1.0, 1.0, 1.0)


for o in list(bpy.context.scene.objects):
    bpy.data.objects.remove(o, do_unlink=True)
bpy.ops.import_scene.gltf(filepath=P["model"])

arms = [o for o in bpy.context.scene.objects if o.type == "ARMATURE"]
meshes = [o for o in bpy.context.scene.objects if o.type == "MESH"]
out = {"ok": True, "model": P["model"]}

if not arms or not meshes:
    out["ok"] = False
    out["error"] = "no armature/mesh pair in %s" % P["model"]
    print("__MARK__" + json.dumps(out))
else:
    arm = arms[0]
    mesh = max(meshes, key=lambda o: len(o.data.polygons))
    dg = bpy.context.evaluated_depsgraph_get()
    scene = bpy.context.scene

    # SAME camera fit flex() uses: fixed once off the REST silhouette, never
    # refit per pose.
    corners = [mesh.matrix_world @ Vector(c) for c in mesh.bound_box]
    centre = sum(corners, Vector()) / 8.0
    reach = max((c - centre).length for c in corners) or 1.0
    cam_data = bpy.data.cameras.new("SilCam")
    cam_data.sensor_fit = "HORIZONTAL"
    cam_data.angle = math.radians(45.0)
    cam = bpy.data.objects.new("SilCam", cam_data)
    scene.collection.objects.link(cam)
    cam.rotation_euler = (math.radians(90), 0, 0)
    cam.location = (centre.x, centre.y - reach * 2.6, centre.z)
    scene.camera = cam
    bpy.context.view_layer.update()
    dg.update()

    rest_pose(arm)
    bpy.context.view_layer.update()
    dg.update()
    rest_pts = projected(mesh, dg, cam, scene)
    rest_area = hull_area(rest_pts)
    out["rest_area"] = rest_area
    out["rest_points"] = len(rest_pts)

    poses = []
    for label, bone, axis, degrees in P["poses"]:
        pb = arm.pose.bones.get(bone)
        record = {"label": label, "bone": bone}
        if pb is None:
            record["skipped"] = "no bone %r on this armature" % bone
            poses.append(record)
            continue
        rest_pose(arm)
        pb.rotation_mode = "XYZ"
        angle = math.radians(degrees)
        pb.rotation_euler = {"X": (angle, 0, 0), "Y": (0, angle, 0),
                             "Z": (0, 0, angle)}[axis]
        bpy.context.view_layer.update()
        dg.update()
        pts = projected(mesh, dg, cam, scene)
        area = hull_area(pts)
        record["area"] = area
        record["points"] = len(pts)
        record["area_ratio"] = (round(area / rest_area, 4)
                                if rest_area > 1e-9 else None)
        poses.append(record)

    rest_pose(arm)
    out["poses"] = poses
    print("__MARK__" + json.dumps(out, default=str))
'''.replace("__MARK__", _SILHOUETTE_MARK)


def silhouette(model: str | os.PathLike[str], *, poses: Optional[list] = None,
               timeout: int = 600) -> dict:
    """The character's projected 2D outline, from flex's own fixed camera, at
    rest and after each pose in the walk-cycle sweep. See the section note
    above this function for what this catches that flex() cannot, and why it
    is marked experimental.

    Returns {ok, rest_area, rest_points, poses:[{label, area, points,
    area_ratio}]}. Judge with silhouette_verdict, this call only measures.
    """
    src = Path(model)
    if not src.is_file():
        return {"ok": False, "error": f"no model at {src}"}
    chosen = [list(p) for p in (poses or FLEX_POSES)]
    payload = {"model": str(src).replace("\\", "/"), "poses": chosen}
    script = _SILHOUETTE_SCRIPT.replace("__PAYLOAD__", json.dumps(payload))
    result = run_script(script, timeout=timeout, kit=False, record=False)
    report = _marked(result, _SILHOUETTE_MARK)
    if not report:
        return {"ok": False, "error": result.get("error") or "no report from Blender",
                "traceback": (result.get("traceback") or "")[-800:]}
    report["seconds"] = result.get("seconds")
    return report


def silhouette_verdict(report: dict, *, min_ratio: float = 0.15,
                       max_ratio: float = 4.0) -> dict:
    """SANITY BOUNDS ONLY, see silhouette()'s section note for why
    'preserved' does not mean 'unchanged'. A ratio this far from 1.0 in
    either direction is not an ordinary pose change; it is the character
    nearly vanishing from this camera or geometry ballooning past anything a
    single joint's rotation should produce.
    """
    measured = [p for p in (report.get("poses") or [])
                if not p.get("skipped") and p.get("area_ratio") is not None]
    issues = _unmeasured(report, measured,
                         "every pose in the sweep was skipped, the bones it "
                         "rotates are not on this armature, so no silhouette "
                         "was ever compared against rest")
    if issues:
        return {"passed": False, "issues": issues, "checked": 0,
                "thresholds": {"min_ratio": min_ratio, "max_ratio": max_ratio}}

    # INERTNESS, THE SAME CLAUSE flex_verdict NEEDED. A mesh no bone drives
    # projects to the identical outline in every pose, so each ratio comes back
    # at exactly 1.0 and the sanity bounds, which only fire far from 1.0 -
    # report a perfect sweep. Measured on this file's own unbound.glb fixture:
    # six poses, area_ratio 1.0 to the digit, passed.
    if all(abs(p["area_ratio"] - 1.0) < 1e-6 for p in measured):
        return {"passed": False, "checked": len(measured),
                "issues": [{"pose": "*", "kind": "inert",
                            "value": 1.0,
                            "note": "every pose projects the identical outline "
                                    "as rest, nothing in this sweep moved, so "
                                    "the mesh is not bound to the skeleton "
                                    "posing it and every ratio here is vacuous"}],
                "thresholds": {"min_ratio": min_ratio, "max_ratio": max_ratio}}

    checked = 0
    for pose in measured:
        ratio = pose["area_ratio"]
        checked += 1
        label = pose.get("label", "?")
        if ratio < min_ratio:
            issues.append({"pose": label, "kind": "collapsed", "value": ratio,
                           "note": f"projected silhouette shrank to "
                                   f"{ratio * 100:.0f}% of rest, the "
                                   "character nearly vanished from this "
                                   "camera in this pose"})
        elif ratio > max_ratio:
            issues.append({"pose": label, "kind": "exploded", "value": ratio,
                           "note": f"projected silhouette grew to "
                                   f"{ratio * 100:.0f}% of rest, geometry "
                                   "is blowing out far past what this "
                                   "joint's rotation should produce"})
    return {"passed": not issues, "issues": issues, "checked": checked,
            "thresholds": {"min_ratio": min_ratio, "max_ratio": max_ratio}}


def _plate_provider(name: str, root=None):
    """The module that generates a plate. krea or the gpt-image path.

    A blank name consults the project's preference (art.provider) and the
    identity routing before defaulting, the old shape was krea-only-if-
    literally-named, else openai, so the stored preference could never reach
    the one generation that decides what the whole character looks like. Only
    krea and openai can paint a plate here; any other answer (kie, local)
    keeps the gpt-image path it always took.
    """
    chosen = (name or "").strip().lower()
    if not chosen and root is not None:
        try:
            from bgate_core.runtime import providers as _providers

            chosen = _providers.provider_for("anchor", root=root)
        except Exception:
            chosen = ""
    if chosen == "krea":
        from bgate_adapters import krea
        return krea
    if chosen in ("", "openai"):
        from bgate_adapters import imagegen
        return imagegen
    # ANY OTHER CONFIGURED PROVIDER GOES THROUGH THE ART GATEWAY, because it is
    # the only thing that knows how to ANCHOR that provider. This used to fall
    # through to gpt-image, so provider="kie", this project's own character
    # provider, and on catnip-fiend the only funded one, silently painted the
    # plate at openai and died on a 429 naming an account nobody had chosen.
    # The seat then read "no credit" as "the pipeline is closed", which is the
    # exact turn that ends in a hand-modelled character.
    #
    # chroma.generate is not a re-implementation of any of this: kie's
    # reference fields are URLs, and it already uploads a local ref, picks a
    # model that declares reference capacity, and REFUSES rather than buying an
    # unanchored frame. keyed=False because this path keys its own plate with
    # despill off (see _key_plate) and must not be handed the sprite contract -
    # that was tried on this path and failed twice, which is why the plate
    # prompt above carries its own backdrop clause.
    return _GatewayPlate(chosen)


class _GatewayPlate:
    """A plate provider that is really the art gateway, pinned to one name."""

    def __init__(self, provider: str) -> None:
        self._provider = provider

    def generate(self, prompt: str, out_path: str, *, size: str = "1024x1024",
                 task_kind: str = "", ref_paths: Sequence[str] = (),
                 ref_strength: float = 0.5, root: Any = None) -> dict:
        from bgate_core.art import chroma

        return chroma.generate(prompt, out_path, provider=self._provider,
                               keyed=False, size=size, task_kind=task_kind,
                               ref_paths=list(ref_paths),
                               ref_strength=ref_strength, root=root)


def _key_plate(src: str, dst: str) -> tuple[float, str]:
    """Key a flat backdrop out of a generated plate. Returns (opacity, why).

    Tolerance is SWEPT rather than fixed, because the right value depends on
    how close the subject's darkest tones sit to the backdrop and a single
    guess gets it wrong in both directions: too low leaves a halo the
    reconstructor turns into geometry, too high eats the character. Measured on
    one plate, tol 5 to 20 all landed at ~0.12 opacity, the true subject area,
    and 30 dropped it to 0.09 by biting into her coat. So the sweep stops at the
    plateau rather than the first value that "works".
    """
    from PIL import Image
    from bgate_core.art import chroma

    im = Image.open(src).convert("RGBA")
    backdrop = im.getpixel((3, 3))[:3]
    best = 0.0
    for tol in (10, 18, 26, 34, 45):
        chroma.key(im.copy(), backdrop, tol=tol, despill=0).save(dst)
        opacity = chroma.opacity(dst)
        if 0.05 <= opacity <= 0.55:
            if best and opacity < best * 0.9:
                break          # past the plateau: it is eating the subject now
            best = opacity
        elif opacity > 0.55:
            continue           # still mostly background; open the tolerance up
        else:
            break
    if not best:
        return 0.0, ("nothing keyed cleanly, the plate's background is not "
                     "flat, or the subject fills the frame")
    return best, ""


# Under this, a generated humanoid does not survive the collapse. Stated
# rather than derived so a future author has to argue with a number.
HUMANOID_TRI_FLOOR = 20000


def character(prompt: str, out_dir: str | os.PathLike[str], *,
              name: str = "character", provider: str = "", backend: str = "",
              height: float = 1.8, budget: int = 45000, size: str = "1024x1536",
              godot_project: str = "", root: Any = None, dry_run: bool = False,
              timeout: int = 2400,
              ref_images: Sequence[str] = (), ref_strength: float = 0.6) -> dict:
    """"A model that looks like X", plate, mesh, rig, and into the engine.

    THE ONE CALL THIS PIPELINE DID NOT HAVE. Every stage existed and every stage
    was reachable, and a caller still had to know: condition the plate on the
    template or the skeleton will not fit; key it or the background becomes
    geometry; which backend takes which knobs; that a bind reports success
    having weighted nothing. Get any of them wrong and you find out ten GPU
    minutes later. Those are not judgement calls, they are the same five steps
    in the same order every time, which is what a tool is for.

    Each stage GATES the next, so a failure costs the stage that found it rather
    than the whole chain. Measured, on the runs this was built from:

      * an unkeyed plate: 605 s and 21% non-manifold, refused by the quality
        gate. The same subject keyed: 216 s and 16%, passes.
      * a plate under 1024px on the short side: detail in the result is
        invented rather than read.
      * a collapse that met its triangle budget and destroyed the asset -
        20,799 of 39,803 faces inside out, reported met=True.
      * a bind that created all 22 vertex groups and filled none of them:
        64,878 of 64,878 vertices carrying no weight, every other check green.

    dry_run quotes the plate and the mesh and stops. It is the honest default
    for a caller who has not decided to spend, `usd` is the sum, and
    a backend that publishes no rate reports None rather than 0.0.

    Returns every artifact by path, the gate result from each stage, and
    `stage` naming where it stopped. `ok` is True only if a RIGGED character
    came out the far end.
    """
    from bgate_adapters import imageto3d

    out = Path(out_dir)
    steps: list[dict] = []
    result: dict = {"ok": False, "stage": "template", "name": name,
                    "steps": steps, "usd": None}

    tpl = humanoid_template()
    if not tpl["ok"]:
        result["error"] = tpl["reason"]
        return result
    result["template"] = {"pose": tpl["pose_front"], "bones": len(tpl["bones"])}

    # THE DECIMATION CLIFF, IN THE QUOTE RATHER THAN IN THE RENDER. A budget
    # this path CAN meet and should not: rig()'s own note records 45-60k clean
    # and 8k shattering a character, and the docstring above records a collapse
    # that met its budget with 20,799 of 39,803 faces inside out. MEASURED
    # again on catnip-fiend's owner at budget=8000: 13,842 triangles (the
    # collapse could not even reach the number), 42% non-manifold, a face and
    # feet that came back as folded planes - off a plate that was a good
    # likeness. The number came from a procedural-mesh acceptance criterion
    # copied onto a generated one, which is exactly the mistake nothing here
    # was catching.
    #
    # A WARNING, NOT A REFUSAL, and it rides on the dry_run quote so it arrives
    # BEFORE the spend: a caller who has read this and still wants a low budget
    # is allowed to have one, and props legitimately live down there.
    if budget and budget < HUMANOID_TRI_FLOOR:
        result["warnings"] = [
            f"budget={budget} is below the measured floor of "
            f"{HUMANOID_TRI_FLOOR} for a GENERATED humanoid. 45-60k decimates "
            "clean; below ~20k the collapse folds the face and the feet into "
            "planes and leaves the mesh non-manifold, and it reports the "
            "budget as met. Decimate in a second pass off the raw mesh if the "
            "engine needs fewer, and look at the turnaround before shipping."]

    picked = backend or (imageto3d.choose(root) or {}).get("backend", "")
    mesh_quote = imageto3d.price_for(picked) if picked else None
    # An unnamed backend is not an error here, choose() REFUSES a conditional
    # licence on purpose, and the caller naming one after reading its terms is
    # the design, not a workaround. Say so rather than picking for them.
    if not picked:
        result["stage"] = "backend"
        result["error"] = ((imageto3d.choose(root) or {}).get("reason")
                           or "no image-to-3D backend is usable")
        return result

    if dry_run:
        return {**result, "ok": True, "stage": "quote", "dry_run": True,
                "backend": picked, "usd": mesh_quote,
                "note": "plate is billed separately by the image provider; "
                        "mesh quote is a floor, not a rate"}

    # 1. PLATE, conditioned on the template pose and keyed. Both are
    #    load-bearing: unconditioned, the skeleton has to be bent to fit
    #    whatever stance the generator chose; unkeyed, the backdrop arrives as
    #    geometry no bone can reach.
    out.mkdir(parents=True, exist_ok=True)
    plate = out / f"{name}_plate.png"
    raw_plate = out / f"{name}_plate_raw.png"

    # GENERATE FLAT, THEN KEY. NOT chroma.generate(keyed=True), which is the
    # 2D SPRITE path: it asks the model for a flat chroma background, audits
    # the result, and applies a sprite form clause. Tried on this path and it
    # failed twice, the model returned a mottled backdrop the audit correctly
    # refused, and the sprite clause turned a character sheet into pixel art.
    # A plate for reconstruction wants an illustration on an even background,
    # which is a different job from a sprite that must key perfectly.
    plate_prompt = (f"{prompt}. {tpl['pose_clause']}. Plain flat neutral grey "
                    "background, no gradient, no vignette, no props, no text, "
                    "no watermark.")
    # EXACTLY THE CALL THAT PRODUCED THE WORKING CHARACTER: the pose reference
    # as a conditioning image at 0.45, task_kind="character", 1024x1536, and
    # the project root so the key comes from the project.
    # The reference carries the STANCE, arms out, feet flat, symmetrical,
    # framed head to feet, which is what made the skeleton fit at limbs=1.0
    # with no compensation. Drop it and the generator invents a stance and the
    # skeleton has to be bent to whatever it chose.
    #
    # THE SUBJECT REFERENCE GOES IN FRONT OF THE POSE TEMPLATE. The template
    # alone says "a human, standing like this" and nothing about WHICH human,
    # so every re-run invented a different figure and no two plates of one
    # character matched. `ref_images`, the pinned concept, is what makes a
    # re-generation the SAME owner in a new pose rather than a new owner.
    # Ordered subject-first because the edit models read the first image as
    # the thing to edit and the rest as context, and carried at a higher
    # strength than the stance for the same reason.
    plate_refs = [str(p) for p in (ref_images or []) if str(p).strip()]
    plate_refs.append(tpl["pose_front"])
    # THE TWO PLATE PROVIDERS DO NOT SHARE A SIGNATURE, and this call used to
    # pass the union of both. krea.generate takes ref_strength and root;
    # imagegen.generate (the gpt-image path) takes neither - gpt-image has no
    # separate reference input at all, so it holds an anchor by delegating to
    # edit(), which has no strength knob to turn. The union raised TypeError on
    # the FIRST stage of the whole chain, so character_generate could only ever
    # run with provider="krea" and failed identically on the local and the
    # hosted mesh backend, which reads like a backend problem and is not one.
    # An unsupported knob is dropped and NAMED in the step rather than silently
    # promised: "the reference was held at 0.6" has to be false out loud.
    plate_call = _plate_provider(provider, root=root).generate
    plate_kwargs = {"size": size, "task_kind": "character",
                    "ref_paths": plate_refs,
                    "ref_strength": (ref_strength if plate_refs[:-1] else 0.45),
                    "root": root}
    params = _inspect.signature(plate_call).parameters
    takes_anything = any(q.kind is _inspect.Parameter.VAR_KEYWORD
                         for q in params.values())
    dropped = ([] if takes_anything
               else [k for k in plate_kwargs if k not in params])
    for key in dropped:
        plate_kwargs.pop(key)
    shot = plate_call(plate_prompt, str(raw_plate), **plate_kwargs)
    step = {"step": "plate", "ok": bool(shot.get("ok")),
            "usd": shot.get("usd"), "error": shot.get("error") or "",
            "refs": len(plate_refs), "unsupported": dropped}
    if shot.get("ok"):
        # Keyed HERE with despill off. Despill removes the key colour's spill
        # from the subject, which is right for green and wrong for grey: on a
        # neutral backdrop it strips saturation from the whole image, and it
        # took one plate's leather from brown to white before that was spotted.
        keyed, why = _key_plate(str(raw_plate), str(plate))
        step["ok"] = bool(keyed)
        step["path"] = str(plate) if keyed else ""
        step["opacity"] = keyed
        if not keyed:
            step["error"] = why
    steps.append(step)
    if not step["ok"]:
        result["stage"] = "plate"
        result["error"] = step.get("error") or "the plate could not be keyed"
        return result
    result["plate"] = str(plate)
    result["plate_raw"] = str(raw_plate)

    # 2. MESH. imageto3d re-checks the plate and refuses a bad one before it
    #    spends, which is the whole reason the plate step comes first.
    raw = out / f"{name}_raw.glb"
    # resolution="1024" because that is what was run. 1536 was not tried on a
    # 12 GB card and TRELLIS is where VRAM gets tight; a caller who wants more
    # can name a backend and pass it themselves.
    gen = imageto3d.generate(str(plate), str(raw), backend=picked, root=root,
                             timeout=timeout, logical_name=f"{name}_mesh",
                             resolution="1024")
    steps.append({"step": "mesh", "ok": bool(gen.get("ok")),
                  "path": str(raw) if gen.get("ok") else "",
                  "backend": picked, "usd": gen.get("usd"),
                  "warnings": list(gen.get("warnings") or []),
                  "error": gen.get("error") or ""})
    if not gen.get("ok"):
        result["stage"] = "mesh"
        result["error"] = gen.get("error")
        return result
    result["mesh"] = str(raw)

    # 3. RIG. Adopt, fit the template skeleton to this mesh, bind, and prove it.
    rigged_path = out / f"{name}_rigged.glb"
    rigged = rig(str(raw), str(rigged_path), kind="humanoid", height=height,
                 budget=budget, pose="t", timeout=timeout)
    quality = (rigged.get("adopt") or {}).get("quality") or {}
    steps.append({"step": "rig", "ok": bool(rigged.get("rigged")),
                  "path": str(rigged_path) if rigged.get("rigged") else "",
                  "bound_with": rigged.get("bound_with"),
                  "unweighted": rigged.get("unweighted"),
                  "quality_ok": quality.get("ok"),
                  "error": rigged.get("reason") or rigged.get("error") or ""})
    # A BOUND RIG WITH AN ASSUMED TRUNK IS NOT DONE. rig() says ok=False when
    # the shoulders or crotch could not be measured; this used to read only
    # `rigged` and hand back a knight whose arm bones sat at template
    # positions inside his chest, with `ok: True, stage: done`.
    if not rigged.get("rigged") or not rigged.get("ok"):
        result["stage"] = "rig"
        result["error"] = (rigged.get("reason") or rigged.get("error")
                           or "the bind weighted nothing, see steps")
        result["rig"] = rigged
        result["rigged"] = str(rigged_path) if rigged.get("rigged") else None
        return result
    result["rigged"] = str(rigged_path)
    result["rig"] = rigged

    result["usd"] = _sum_usd(steps)

    # 4. INTO THE ENGINE, only if asked. A caller who wants the .glb should not
    #    have a Godot project written into as a side effect.
    if godot_project:
        from bgate_adapters import godot
        sent = godot.deliver_asset(godot_project, str(rigged_path), name=name,
                                   timeout=min(timeout, 600))
        failed = [c for c in (sent.get("checks") or [])
                  if c.get("required") and not c.get("ok")]
        steps.append({"step": "deliver", "ok": bool(sent.get("ok")) and not failed,
                      "scene": sent.get("scene"), "failed_checks": failed})
        result["scene"] = sent.get("scene")
        result["delivery"] = sent

    result["ok"] = True
    result["stage"] = "done"
    return result


def _sum_usd(steps: list[dict]) -> Optional[float]:
    """Total spend, or None if any stage could not be priced.

    None rather than a partial sum on purpose: a number reads as the bill, and
    one that silently omits an unpriced stage is worse than admitting the total
    is unknown. Same rule imageto3d.price_for follows.
    """
    seen = [s.get("usd") for s in steps if "usd" in s]
    if not seen or any(v is None for v in seen):
        return None
    return round(sum(float(v) for v in seen), 4)


# ---------------------------------------------------------------------------
# Clip authoring, the animation layer
# ---------------------------------------------------------------------------
# WHY THIS EXISTS. rig() produces a bound humanoid with Godot's profile bone
# names, flex() proves it can bend, retarget_check proves an engine can drive
# it, and nothing could put a CLIP on it. Every agent asked for animations
# wrote its own bpy script from scratch, and the one that shipped assumed the
# rig faced +Y with its left on -X, aimed bones at absolute directions, and
# interpolated nine keys. MEASURED: every clip strode backwards, the torso
# never bent past 28 degrees, and all six gates passed it.
#
# The authoring lives in humanpose.py, PURE Python, spliced into this script
# by source the way bodymeasure.py is (see _measured): the same bytes the unit
# tests run are the bytes Blender runs. This script's own job is the part that
# needs bpy, dump the rig, check the SKIN agrees with the SKELETON about which
# way is forward, key what humanpose baked, and render the proof.
HUMANPOSE = Path(__file__).with_name("humanpose.py")
_ANIMATE_MARK = "BGATE_ANIMATE:"

# The gameplay-legible set a character ships with when the caller names none.
# The pack a library clip comes from when none is named.
DEFAULT_PACK = "quaternius-ual"

DEFAULT_CLIPS = ({"name": "idle", "kind": "idle"},
                 {"name": "walk", "kind": "walk"},
                 {"name": "run", "kind": "run"},
                 {"name": "crouch_idle", "kind": "crouch_idle"},
                 {"name": "pickup", "kind": "pickup"},
                 {"name": "look_around", "kind": "look_around"})

# What each shipped clip kind was MEANT to be, for the support gate: the same
# flight fraction is right for a run and impossible for a walk, and
# bonepaths.support_verdict refuses to guess from a name.
CLIP_GAITS = {"walk": "walk", "sneak": "walk", "run": "run", "idle": "stand",
              "crouch_idle": "stand", "look_around": "stand", "wave": "stand",
              # quadruped kinds (quadpose): a trot has a suspension a walk
              # gate would fail and a run gate would not require, so it is
              # measured and not judged; a gallop flies.
              "trot": "any", "gallop": "run", "sit": "stand", "alert": "stand",
              "pounce": "any"}

# What a four-legged character ships with when the caller names no clips.
QUAD_DEFAULT_CLIPS = ({"name": "idle", "kind": "idle"},
                      {"name": "walk", "kind": "walk"},
                      {"name": "trot", "kind": "trot"},
                      {"name": "gallop", "kind": "gallop"},
                      {"name": "alert", "kind": "alert"})
QUADPOSE = Path(__file__).with_name("quadpose.py")


def clip_gait(kind: str, clip: str = "") -> str:
    """What a clip was meant to be, for the support gate. Procedural kinds are
    a table; a library clip is read off its NAME the way an animator named it
    (Walk_Loop, Jog_Fwd_Loop, Sprint_Loop, Idle_Talking_Loop). Anything else
    is `any`: the gate then measures and refuses to judge."""
    if kind in CLIP_GAITS:
        return CLIP_GAITS[kind]
    label = (clip or kind or "").lower()
    if any(w in label for w in ("sprint", "run", "jog", "gallop")):
        return "run"
    if any(w in label for w in ("walk", "crouch_fwd", "sneak")):
        return "walk"
    if any(w in label for w in ("idle", "sitting", "aim_", "talking")):
        return "stand"
    return "any"

_ANIMATE_SCRIPT = '''
import bpy, json, math, os
from mathutils import Vector, Matrix

P = json.loads(r"""__PAYLOAD__""")
FPS = int(P["fps"])


def set_engine(scene, name):
    for candidate in (name, "BLENDER_WORKBENCH"):
        try:
            scene.render.engine = candidate
            return candidate
        except TypeError:
            continue
    return scene.render.engine


def rig_dump(arm):
    """Every bone's rest frame in ARMATURE space, what humanpose composes on."""
    out = {}
    for b in arm.data.bones:
        m = b.matrix_local
        out[b.name] = {"parent": b.parent.name if b.parent else None,
                       "head": tuple(b.head_local), "tail": tuple(b.tail_local),
                       "matrix": tuple(tuple(m[i][j] for j in range(3))
                                       for i in range(3))}
    return out


def facing_of(mesh, forward, up=Vector((0.0, 0.0, 1.0))):
    """Does the SKIN's front agree with the skeleton's? Reads the toe reach
    of the lowest slab along the rig's own forward, bg_facing's rule, run
    against the direction the bones claim rather than an axis."""
    pts = [mesh.matrix_world @ v.co for v in mesh.data.vertices]
    if not pts:
        return {"readable": False, "agrees": None, "why": "no geometry"}
    zs = [p.dot(up) for p in pts]
    floor, top = min(zs), max(zs)
    cut = floor + (top - floor) * 0.06
    along = [p.dot(forward) for p in pts]
    slab = [a for a, z in zip(along, zs) if z <= cut] or along
    body = sum(along) / len(along)
    ahead, behind = max(slab) - body, body - min(slab)
    ratio = max(ahead, behind) / max(min(ahead, behind), 1e-9)
    readable = ratio >= 1.25
    return {"readable": readable, "agrees": (ahead >= behind) if readable else None,
            "ratio": round(ratio, 3),
            "why": ("the toes reach %.2fx further than the heel along the "
                    "skeleton's forward" % ratio) if readable else
                   ("no readable front, the two sides reach %.2fx, which is "
                    "not a foot" % ratio)}


def facing_quad(mesh, forward, up=Vector((0.0, 0.0, 1.0))):
    """The quadruped facing gate: does the skin's HEAD end sit along the
    skeleton's forward? bodymeasure.quadruped_front_sign, run on the points
    expressed in the skeleton's own frame."""
    left = up.cross(forward).normalized()
    pts = [(v.dot(left), v.dot(forward), v.dot(up))
           for v in (mesh.matrix_world @ v.co for v in mesh.data.vertices)]
    read = quadruped_front_sign(pts)
    return {"readable": read["sign"] != 0,
            "agrees": (read["sign"] > 0) if read["sign"] else None,
            "ratio": read.get("ratio"), "why": read.get("why")}


def repair_feet(arm, forward):
    """Re-aim the Foot and Toes bones toward the skin's toes. The ONLY bones a
    facing mismatch is read from, so the only ones that need to move; the
    weights are by name and stay put."""
    bpy.context.view_layer.objects.active = arm
    bpy.ops.object.mode_set(mode="EDIT")
    moved = []
    for eb in arm.data.edit_bones:
        if not (eb.name.endswith("Foot") or eb.name.endswith("Toes")):
            continue
        d = eb.tail - eb.head
        f = d.dot(forward)
        eb.tail = eb.head + d - forward * (2.0 * f)
        moved.append(eb.name)
    # Toes hang off the foot's tail; re-seat their heads after the flip.
    for eb in arm.data.edit_bones:
        if eb.name.endswith("Toes") and eb.parent is not None:
            length = (eb.tail - eb.head).length
            d = (eb.tail - eb.head).normalized()
            eb.head = eb.parent.tail
            eb.tail = eb.head + d * length
    bpy.ops.object.mode_set(mode="OBJECT")
    return moved


def report_and_exit(out):
    with open(P["dump"], "w", encoding="utf-8") as handle:
        json.dump(out, handle, default=str)
    print("__MARK__" + json.dumps({"ok": bool(out.get("ok")), "dumped": True,
                                   "refused": bool(out.get("refused"))}))


def as_rows(m):
    """A mathutils 3x3 as the tuple-of-rows humanpose's algebra takes."""
    return tuple(tuple(float(m[i][j]) for j in range(3)) for i in range(3))


def nearest_mapped_parent(bone, smap):
    p = bone.parent
    while p is not None:
        if p.name in smap:
            return smap[p.name]
        p = p.parent
    return None


def retarget_clip(S, tgt_rig, smap, action, spec):
    """One library action onto the target rig, as a bake() record.

    WORLD-SPACE ROTATION DELTAS ONTO AN ALIGNED REST. For every mapped bone
    the source's posed world rotation is expressed as a delta from its own
    rest, turned by the yaw between the two rigs' measured forwards, and
    applied to the target bone's rest AFTER that rest has been aimed along
    the source's rest direction. The alignment is what lets a T-posed pack
    drive an A-posed rig without the arms sitting 24 degrees low; the delta
    is what makes bone roll irrelevant. Hips translation is scaled by the
    ratio of hip heights and turned by the same yaw.
    """
    inv = {}
    for src, prof in smap.items():
        inv.setdefault(prof, src)
    # The source rest, in PROFILE names, in world space, parents collapsed to
    # the nearest mapped ancestor - so RigFrame can read its forward and left
    # the same way it reads the target's.
    sdump = {}
    for src, prof in smap.items():
        b = S.data.bones.get(src)
        if b is None or prof in sdump:
            continue
        mw = S.matrix_world
        sdump[prof] = {"parent": nearest_mapped_parent(b, smap),
                       "head": tuple(mw @ b.head_local),
                       "tail": tuple(mw @ b.tail_local),
                       "matrix": as_rows((mw @ b.matrix_local).to_3x3())}
    src_rig = RigFrame(sdump)
    yaw = m_from_to(src_rig.forward, tgt_rig.forward)
    yaw_t = m_transpose(yaw)
    rest_world = {prof: as_rows((S.matrix_world @ S.data.bones[inv[prof]].matrix_local).to_3x3())
                  for prof in sdump}
    rest_head = {prof: sdump[prof]["head"] for prof in sdump}
    # TWO KINDS OF REST DIFFERENCE, AND ONLY ONE OF THEM IS CORRECTED BY
    # POSING. The arms differ because the rigs stand in different POSES
    # (a T-posed pack, an A-posed rig): the target arm is aimed along the
    # pack's rest direction first, and the delta rides on top - or every
    # hanging-arm clip lands 24 degrees inside the body. Feet, toes, legs,
    # trunk and head differ only by bone CONVENTION (where a foot bone points
    # between ankle and toe): posing those to the pack's direction rotated
    # every shoe 40 degrees in every frame, flattened them into the floor and
    # tore the trouser cuffs. Those bones keep the SKIN's own rest and the
    # delta is CONJUGATED into it - identity delta, skin exactly where it was.
    aligned, conj = {}, {}
    for prof in tgt_rig.order:
        if prof not in sdump:
            continue
        want = m_vec(yaw, src_rig.rest_dir(prof))
        have = tgt_rig.rest_dir(prof)
        turn = m_from_to(have, want)
        if any(prof.endswith(s) for s in ("Shoulder", "UpperArm", "LowerArm", "Hand")):
            aligned[prof] = m_mul(turn, tgt_rig.bones[prof]["matrix"])
            conj[prof] = None
        else:
            aligned[prof] = tgt_rig.bones[prof]["matrix"]
            conj[prof] = turn
    ratio = 1.0
    if src_rig.has("LeftUpperLeg", "LeftFoot") and tgt_rig.has("LeftUpperLeg", "LeftFoot"):
        s_span = src_rig.hip_height() - src_rig.ankle_height()
        if s_span > 1e-6:
            ratio = (tgt_rig.hip_height() - tgt_rig.ankle_height()) / s_span

    S.animation_data.action = action
    if hasattr(S.animation_data, "action_slot"):
        for slot in action.slots:
            S.animation_data.action_slot = slot
            break
    lo, hi = (int(round(x)) for x in action.frame_range)
    poses = []
    for f in range(lo, hi + 1):
        bpy.context.scene.frame_set(f)
        pose = Pose(tgt_rig)
        for prof in tgt_rig.order:
            if prof not in aligned:
                continue
            pb = S.pose.bones.get(inv[prof])
            if pb is None:
                continue
            world = S.matrix_world @ pb.matrix
            r_pose = as_rows(world.to_3x3())
            delta = m_mul(m_mul(yaw, m_mul(r_pose, m_transpose(rest_world[prof]))), yaw_t)
            turn = conj.get(prof)
            if turn is not None:
                delta = m_mul(m_mul(m_transpose(turn), delta), turn)
            pose.set_world_rotation(prof, m_mul(delta, aligned[prof]))
            if prof == "Hips":
                moved = v_sub(tuple(world.translation), rest_head["Hips"])
                pose.set_hips(m_vec(yaw, v_scale(moved, ratio)))
        poses.append(pose)
    S.animation_data.action = None
    loop = bool(spec.get("loop", action.name.endswith("_Loop")
                         or action.name.endswith("-loop")))
    # A cycle whose last frame already equals its first would hitch for one
    # frame when the loop key is appended; drop the duplicate.
    if loop and len(poses) > 2:
        a, b = poses[0].quaternions(), poses[-1].quaternions()
        same = all(abs(sum(x * y for x, y in zip(a.get(n, (1, 0, 0, 0)),
                                                b.get(n, (1, 0, 0, 0))))) > 0.9999
                   for n in tgt_rig.order)
        if same:
            poses.pop()
    # ARMS OUT, WHEN THE BODY NEEDS IT. A pack is keyed on a slim figure; on
    # a character with wider hips or a coat the hanging hands pass through
    # the thigh. overrides.arm_out abducts both upper arms by that many
    # degrees on every frame - the one correction a retarget cannot infer.
    arm_out = float((spec.get("overrides") or {}).get("arm_out") or 0.0)
    if arm_out:
        for pose in poses:
            pose.anatomical("LeftUpperArm", roll=arm_out)
            pose.anatomical("RightUpperArm", roll=-arm_out)
    rec = bake(tgt_rig, poses)
    rec.update(name=spec.get("name") or action.name, ok=True, loop=loop,
               notes={"kind": "library", "pack": spec.get("pack"),
                      "clip": action.name, "source_frames": hi - lo + 1,
                      "mapped": len(aligned), "yaw_deg": round(
                          math.degrees(math.atan2(yaw[1][0], yaw[0][0])), 1),
                      "hips_ratio": round(ratio, 4),
                      "unmapped_target": [n for n in tgt_rig.order
                                          if n not in aligned and n != "Root"]})
    return rec


for o in list(bpy.context.scene.objects):
    bpy.data.objects.remove(o, do_unlink=True)
# FPS BEFORE ANY IMPORT: the glTF importer lands keys on the scene's frame
# rate, so a library imported at Blender's default 24 would be resampled
# twice by the time it is keyed at 30.
bpy.context.scene.render.fps = FPS
bpy.ops.import_scene.gltf(filepath=P["model"])
arms = [o for o in bpy.context.scene.objects if o.type == "ARMATURE"]
meshes = [o for o in bpy.context.scene.objects if o.type == "MESH"]
out = {"ok": True, "model": P["model"], "clips": [], "renders": []}
# OBJECT TRANSFORMS ARE BAKED INTO THE DATA FIRST. The rig dump reads bone
# rests in ARMATURE space and the facing gate reads the mesh in WORLD space;
# a rig delivered with its correction on the armature OBJECT (owner_v7c
# carried a 180-degree turn and a 0.197 scale there) would have the two
# disagree about everything. Applying makes both spaces the same space.
for o in arms + meshes:
    if o.matrix_world != Matrix.Identity(4):
        out.setdefault("applied_transforms", []).append(o.name)
if out.get("applied_transforms"):
    bpy.ops.object.select_all(action="DESELECT")
    for o in arms + meshes:
        o.select_set(True)
    bpy.context.view_layer.objects.active = arms[0] if arms else meshes[0]
    bpy.ops.object.transform_apply(location=True, rotation=True, scale=True)

if not arms:
    out.update(ok=False, error="no armature in %s, blender_animate needs a "
               "RIGGED model, which is what blender_rig produces" % P["model"])
    report_and_exit(out)
else:
    arm = arms[0]

    def bound_to(o):
        if o.parent is arm:
            return True
        return any(m.type == "ARMATURE" and m.object is arm for m in o.modifiers)

    skin = [o for o in meshes if bound_to(o)]
    strays = [o for o in meshes if not bound_to(o)]
    # A MESH NOTHING DRIVES SHIPS AS A STATUE INSIDE THE CHARACTER. The shipped
    # template carried a 2 m debug sphere for weeks and it rode through every
    # export; the character measured 2.75 m tall and Godot drew a ball
    # through him. Dropped by default, always reported.
    out["strays"] = [{"name": o.name, "verts": len(o.data.vertices)}
                     for o in strays]
    if P["drop_strays"]:
        for o in strays:
            bpy.data.objects.remove(o, do_unlink=True)
    if not skin:
        out.update(ok=False, error="no mesh is bound to the armature %r"
                   % arm.name)
        report_and_exit(out)
    else:
        mesh = max(skin, key=lambda o: len(o.data.polygons))
        # A ROOT THAT OWNS SKIN IS A RIG DEFECT NO GATE NAMED. Root is the
        # engine's transform handle and runs up the midline between the legs;
        # a heat bind that could see it hands it the inner-calf vertices, which
        # then stand still while the leg swings and draw a wedge to the floor
        # at every toe-off. Measured: 30-65% Root weight on the vertices that
        # stretched 10x. Reported here so the wedge in the proof has a name.
        root_group = mesh.vertex_groups.get("Root")
        if root_group is not None:
            owned = sum(1 for v in mesh.data.vertices
                        if any(g.group == root_group.index and g.weight > 0.05
                               for g in v.groups))
            if owned:
                out.setdefault("skin_warnings", []).append(
                    "Root owns %d vertices (>5%% weight) - a non-deforming "
                    "bone with skin stands still while the limbs move; strip "
                    "it (rig() does, a hand bind does not)" % owned)
        dump = {"bones": rig_dump(arm), "up": (0.0, 0.0, 1.0)}
        # THE BONES SAY WHAT THIS IS. Front legs make it a quadruped and every
        # axis, gate and gait below switches on that - not on a caller's word.
        QUAD = is_quadruped(dump["bones"])
        Frame = QuadFrame if QUAD else RigFrame
        out["rig_kind"] = "quadruped" if QUAD else "humanoid"
        clips_wanted = P["clips"] if P.get("clips") is not None else \
            P["defaults"]["quadruped" if QUAD else "humanoid"]
        out["specs"] = clips_wanted
        rigf = Frame(dump["bones"])
        forward = Vector(rigf.forward)
        facing = facing_quad(mesh, forward) if QUAD else facing_of(mesh, forward)
        out["facing"] = facing
        out["rig"] = rigf.summary()
        if facing["readable"] and facing["agrees"] is False:
            if P["facing"] == "repair" and QUAD:
                out.update(ok=False, refused=True, error=(
                    "THE SKIN'S HEAD AND THE SKELETON'S FORWARD DISAGREE (%s). "
                    "facing='repair' re-aims foot bones, which is a humanoid "
                    "fix; a quadruped's forward is its whole trunk. Re-rig with "
                    "blender_rig(kind='quadruped', assume=+1 or -1), or pass "
                    "facing='skeleton' to trust the bones." % facing["why"]))
                report_and_exit(out)
            elif P["facing"] == "repair":
                out["facing"]["repaired"] = repair_feet(arm, forward)
                dump = {"bones": rig_dump(arm), "up": (0.0, 0.0, 1.0)}
                rigf = Frame(dump["bones"])
                out["rig"] = rigf.summary()
                out["facing"]["after"] = facing_of(mesh, Vector(rigf.forward))
            elif P["facing"] == "skeleton":
                out["facing"]["note"] = ("mismatch overridden by facing="
                                         "'skeleton', the bones' front wins")
            else:
                out.update(ok=False, refused=True, error=(
                    "THE SKIN AND THE SKELETON DISAGREE ABOUT WHICH WAY IS "
                    "FORWARD: the foot bones point one way and the mesh's toes "
                    "reach the other (%s). Every clip authored on this rig would "
                    "walk backwards with its feet planted and every contact "
                    "gate green. Fix it, do not override it: facing='repair' "
                    "re-aims the Foot/Toes bones toward the skin's toes (weights "
                    "untouched), or re-rig through blender_rig(orient=True) so "
                    "the skin is turned to the skeleton's front. facing="
                    "'skeleton' forces the bones' word." % facing["why"]))
                report_and_exit(out)
        if out["ok"] and P.get("orient", True):
            # THE CHARACTER FACES +Y, OR THE GAME PLAYS IT BACKWARDS. The
            # pipeline's convention (bg_orient, BG_FORWARD) is +Y in Blender
            # so the export lands on -Z, which is what Godot moves along. A
            # rig whose skin and skeleton agree with EACH OTHER can still
            # both face -Y - the owner did, having never been through rig() -
            # and every clip then walks away from the direction the body
            # travels. Turn mesh and armature together and apply, so nothing
            # downstream carries a transform.
            fwd_now = Vector(rigf.forward)
            if fwd_now.dot(Vector((0.0, 1.0, 0.0))) < -0.5:
                # INTO THE DATA, NOT ONTO THE OBJECTS. Rotating the armature
                # object and applying looked like it worked (FINISHED, every
                # rotation read 0) and changed nothing: the skin is the
                # armature's child, so the apply compensated it back. Bones
                # are turned through EditBone.matrix (head, direction and
                # roll together), the skin through Mesh.transform, and the
                # importer's custom normals - now pointing the old way - are
                # dropped so Blender recomputes them.
                turn = Matrix.Rotation(math.pi, 4, "Z")
                bpy.context.view_layer.objects.active = arm
                bpy.ops.object.mode_set(mode="EDIT")
                for eb in arm.data.edit_bones:
                    length = eb.length
                    eb.matrix = turn @ eb.matrix
                    eb.length = length
                bpy.ops.object.mode_set(mode="OBJECT")
                for o in skin:
                    o.data.transform(turn)
                    attr = o.data.attributes.get("custom_normal")
                    if attr is not None:
                        o.data.attributes.remove(attr)
                    o.data.update()
                bpy.context.view_layer.update()
                dump = {"bones": rig_dump(arm), "up": (0.0, 0.0, 1.0)}
                rigf = Frame(dump["bones"])
                out["rig"] = rigf.summary()
                out["oriented"] = {"turned_deg": 180,
                                   "now_forward": tuple(round(c, 3) for c in rigf.forward),
                                   "skin": (facing_quad if QUAD else facing_of)(
                                       mesh, Vector(rigf.forward))}
            elif abs(fwd_now.dot(Vector((0.0, 1.0, 0.0)))) < 0.5:
                out["oriented"] = {"turned_deg": 0, "note": "forward is not along Y; "
                                   "left as is - check the export faces -Z in the engine"}
        if out["ok"] and not QUAD:
            # THE ARMS CLEAR THE BODY. The trunk's widest half-width between the
            # crotch and the crown (a mascot's head, a coat, a belly) against
            # the shoulder joint and the arm's length gives the smallest hang
            # angle whose path misses the skin. humanpose.ARM_OUT_MIN floors
            # every clip's arm_out with it.
            try:
                sh = rigf.bones.get("LeftUpperArm") or rigf.bones.get("RightUpperArm")
                hand = rigf.bones.get("LeftHand") or rigf.bones.get("RightHand")
                if sh and hand:
                    shoulder_x = abs(v_dot(sh["head"], rigf.left))
                    arm_len = v_len(v_sub(hand["head"], sh["head"]))
                    crotch_z = rigf.hip_height() if rigf.has("LeftUpperLeg") else 0.0
                    left_v = Vector(rigf.left)
                    trunk = [(abs(p.dot(left_v)), p.z) for p in
                             (mesh.matrix_world @ v.co for v in mesh.data.vertices)
                             if abs(p.dot(left_v)) < shoulder_x + 0.02]
                    widest = max((w for w, z in trunk if z > crotch_z), default=0.0)
                    need = widest + 0.035 - shoulder_x
                    ang = math.degrees(math.asin(max(-1.0, min(1.0, need / max(arm_len, 1e-6))))) if need > 0 else 0.0
                    floor_deg = max(0.0, min(60.0, ang))
                    globals()["ARM_OUT_MIN"] = floor_deg
                    out["clearance"] = {"trunk_half_width": round(widest, 4),
                                        "shoulder_x": round(shoulder_x, 4),
                                        "arm_length": round(arm_len, 4),
                                        "arm_out_min_deg": round(floor_deg, 1)}
            except Exception as exc:
                out["clearance"] = {"error": str(exc)[:200]}
        if out["ok"]:
            procedural = [c for c in clips_wanted if c.get("kind") != "library"]
            library = [c for c in clips_wanted if c.get("kind") == "library"]
            baked = (bake_quad_clips if QUAD else bake_clips)(dump, procedural, fps=FPS)
            out["rig"] = baked["rig"]
            if library and QUAD:
                # The packs are humanoid; no quadruped bone map exists yet.
                for spec in library:
                    baked["clips"].append({"name": spec.get("name") or spec.get("clip"),
                                           "ok": False,
                                           "error": "library clips retarget onto "
                                                    "humanoids only; a quadruped "
                                                    "takes the procedural kinds"})
                library = []
            if library:
                tgt_rig = RigFrame(dump["bones"])
                sources = {}
                for pack, info in (P.get("library") or {}).items():
                    before = set(bpy.context.scene.objects)
                    before_actions = set(bpy.data.actions)
                    bpy.ops.import_scene.gltf(filepath=info["path"])
                    new = [o for o in bpy.context.scene.objects if o not in before]
                    S = next((o for o in new if o.type == "ARMATURE"), None)
                    for o in new:
                        if o.type != "ARMATURE":
                            bpy.data.objects.remove(o, do_unlink=True)
                    if S is None:
                        out.setdefault("library_errors", []).append(
                            "%s: no armature in %s" % (pack, info["path"]))
                        continue
                    if S.animation_data is None:
                        S.animation_data_create()
                    sources[pack] = {"arm": S, "map": info["bone_map"],
                                     "actions": {a.name: a for a in bpy.data.actions
                                                 if a not in before_actions}}
                for spec in library:
                    pack = spec.get("pack")
                    src = sources.get(pack)
                    label = spec.get("name") or spec.get("clip")
                    if src is None:
                        baked["clips"].append({"name": label, "ok": False,
                                               "error": "pack %r did not load" % pack})
                        continue
                    action = src["actions"].get(spec.get("clip"))
                    if action is None:
                        hits = [a for n, a in src["actions"].items()
                                if n.startswith(str(spec.get("clip")))]
                        action = hits[0] if len(hits) == 1 else None
                    if action is None:
                        baked["clips"].append({"name": label, "ok": False,
                                               "error": "no clip %r in %s; it has %s"
                                               % (spec.get("clip"), pack,
                                                  sorted(src["actions"])[:12])})
                        continue
                    try:
                        baked["clips"].append(retarget_clip(src["arm"], tgt_rig,
                                                            src["map"], action, spec))
                    except Exception as exc:
                        baked["clips"].append({"name": label, "ok": False,
                                               "error": "%s: %s" % (type(exc).__name__, exc)})
                for src in sources.values():
                    for a in src["actions"].values():
                        bpy.data.actions.remove(a)
                    bpy.data.objects.remove(src["arm"], do_unlink=True)

            if arm.animation_data is None:
                arm.animation_data_create()
            for pb in arm.pose.bones:
                pb.rotation_mode = "QUATERNION"
            longest = 1
            for clip in baked["clips"]:
                rec = {"name": clip["name"], "ok": clip["ok"]}
                if not clip["ok"]:
                    rec["error"] = clip.get("error")
                    out["clips"].append(rec)
                    continue
                name = clip["name"]
                if P["loop_suffix"] and clip.get("loop") and not name.endswith("-loop"):
                    name = name + "-loop"
                action = bpy.data.actions.new(name)
                action.use_fake_user = True
                arm.animation_data.action = action
                if hasattr(arm.animation_data, "action_slot"):
                    for slot in action.slots:
                        arm.animation_data.action_slot = slot
                        break
                n = clip["frames"]
                root = clip["root"]
                for i in range(n):
                    frame = i + 1
                    for bone in clip["bones"]:
                        pb = arm.pose.bones.get(bone)
                        if pb is None:
                            continue
                        pb.rotation_quaternion = clip["rotations"][bone][i]
                        pb.keyframe_insert("rotation_quaternion", frame=frame)
                        if bone == root:
                            pb.location = clip["root_location"][i]
                            pb.keyframe_insert("location", frame=frame)
                # A LOOPING CYCLE CLOSES ON ITS FIRST FRAME. The last key is
                # the frame BEFORE the cycle restarts, so one more key equal to
                # frame 1 makes the export's final sample equal its first and
                # the engine's loop seamless.
                if clip.get("loop"):
                    frame = n + 1
                    for bone in clip["bones"]:
                        pb = arm.pose.bones.get(bone)
                        if pb is None:
                            continue
                        pb.rotation_quaternion = clip["rotations"][bone][0]
                        pb.keyframe_insert("rotation_quaternion", frame=frame)
                        if bone == root:
                            pb.location = clip["root_location"][0]
                            pb.keyframe_insert("location", frame=frame)
                    n += 1
                # Blender 4.4+ slotted actions: `Action.fcurves` is gone in 5.x;
                # the curves live in layers -> strips -> channelbags.
                def _action_fcurves(act):
                    curves = getattr(act, "fcurves", None)
                    if curves is not None:
                        return list(curves)
                    found = []
                    for layer in getattr(act, "layers", []):
                        for strip in getattr(layer, "strips", []):
                            for bag in getattr(strip, "channelbags", []):
                                found.extend(bag.fcurves)
                    return found
                for fc in _action_fcurves(action):
                    for kp in fc.keyframe_points:
                        kp.interpolation = "LINEAR"
                rec.update(action=name, frames=n, seconds=round(n / FPS, 3),
                           loop=bool(clip.get("loop")), notes=clip.get("notes"))
                out["clips"].append(rec)
                longest = max(longest, n)
            scene = bpy.context.scene
            scene.render.fps = FPS
            scene.frame_start, scene.frame_end = 1, longest

            # --- SELF-COLLISION, MEASURED. Faces passing through each other per
            # sampled frame, against the rest pose's own count (a generated
            # mesh arrives with overlaps; the INCREASE is the pose's doing).
            import bmesh as _bmesh
            from mathutils.bvhtree import BVHTree as _BVH

            def _overlap_count(frame):
                scene.frame_set(frame)
                dg = bpy.context.evaluated_depsgraph_get()
                ev = mesh.evaluated_get(dg)
                bm = _bmesh.new()
                bm.from_mesh(ev.to_mesh())
                bm.transform(ev.matrix_world)
                try:
                    tree = _BVH.FromBMesh(bm, epsilon=1e-5)
                    n = len({(a, b) if a < b else (b, a)
                             for a, b in tree.overlap(tree) if a != b})
                except Exception:
                    n = -1
                bm.free()
                ev.to_mesh_clear()
                return n
            # THE BASELINE IS THE REST POSE, NOT THE LAST KEYED ONE. Clearing
            # the action stops the animation driving the bones; it does not
            # move them back. With clips=[walk, pickup], the pose bones still
            # held pickup's final frame, the "rest" count carried its arm and
            # chest overlaps, and a colliding walk passed by under-counting.
            arm.animation_data.action = None
            for pb in arm.pose.bones:
                pb.rotation_quaternion = (1.0, 0.0, 0.0, 0.0)
                pb.rotation_euler = (0.0, 0.0, 0.0)
                pb.location = (0.0, 0.0, 0.0)
                pb.scale = (1.0, 1.0, 1.0)
            rest_overlap = _overlap_count(1)
            out["self_intersection"] = {"rest": rest_overlap, "clips": {}}
            for clip in out["clips"]:
                if not clip["ok"]:
                    continue
                action = bpy.data.actions[clip["action"]]
                arm.animation_data.action = action
                if hasattr(arm.animation_data, "action_slot"):
                    for slot in action.slots:
                        arm.animation_data.action_slot = slot
                        break
                n = clip["frames"]
                picks = sorted({int(round(1 + (n - 1) * k / 7.0)) for k in range(8)})
                worst, worst_f = 0, 1
                for f in picks:
                    c = _overlap_count(f)
                    if c > worst:
                        worst, worst_f = c, f
                faces = max(len(mesh.data.polygons), 1)
                rec = {"worst": worst, "worst_frame": worst_f,
                       "increase": max(0, worst - max(rest_overlap, 0)),
                       "increase_pct": round(100.0 * max(0, worst - max(rest_overlap, 0)) / faces, 3)}
                out["self_intersection"]["clips"][clip["name"]] = rec
                clip["self_intersection"] = rec
            arm.animation_data.action = None

            # --- the proof: a strip of frames per clip, side and three-quarter.
            if P["proof_frames"] > 0:
                corners = [mesh.matrix_world @ Vector(c) for c in mesh.bound_box]
                centre = sum(corners, Vector()) / 8.0
                reach = max((c - centre).length for c in corners) or 1.0
                cam_data = bpy.data.cameras.new("ProofCam")
                cam_data.sensor_fit = "VERTICAL"
                cam_data.angle = math.radians(40.0)
                cam = bpy.data.objects.new("ProofCam", cam_data)
                scene.collection.objects.link(cam)
                scene.camera = cam
                set_engine(scene, P["engine"])
                size = list(P["size"])
                if QUAD and size[0] < size[1]:
                    # A four-legged body is long, not tall: a portrait frame
                    # cropped the nose and the tail off the side view.
                    size = [size[1], size[0]]
                scene.render.resolution_x, scene.render.resolution_y = size
                scene.render.image_settings.file_format = "PNG"
                scene.render.film_transparent = False
                try:
                    shading = scene.display.shading
                    shading.light = "STUDIO"
                    shading.color_type = "TEXTURE" if P["textured"] else "SINGLE"
                    shading.show_shadows = True
                    shading.show_cavity = True
                except Exception:
                    pass
                left = Vector(rigf.left)
                fwd = Vector(rigf.forward)
                # FOUR VIEWS. Side and three-quarter read the gait; front and
                # back are where a hand passing through a hip or a thigh
                # shows, and they were not on the sheet when exactly that
                # shipped.
                views = {"side": left, "front": fwd, "back": -fwd,
                         "front34": (fwd + left * 0.8).normalized()}
                for clip in out["clips"]:
                    if not clip["ok"]:
                        continue
                    action = bpy.data.actions[clip["action"]]
                    arm.animation_data.action = action
                    if hasattr(arm.animation_data, "action_slot"):
                        for slot in action.slots:
                            arm.animation_data.action_slot = slot
                            break
                    n = clip["frames"]
                    picks = sorted({int(round(1 + (n - 1) * k / max(P["proof_frames"] - 1, 1)))
                                    for k in range(P["proof_frames"])})
                    for label, direction in views.items():
                        cam.location = centre + direction * reach * (2.4 if QUAD else 2.7)
                        cam.rotation_euler = (centre - cam.location).to_track_quat(
                            "-Z", "Y").to_euler()
                        for f in picks:
                            scene.frame_set(f)
                            path = os.path.join(P["out_dir"], "%s_%s_%s_%03d.png"
                                                % (P["stem"], clip["name"], label, f))
                            scene.render.filepath = path
                            bpy.ops.render.render(write_still=True)
                            out["renders"].append({"clip": clip["name"],
                                                   "view": label, "frame": f,
                                                   "path": path})
                bpy.data.objects.remove(cam, do_unlink=True)
            # Leave no action assigned: the exporter walks every action with a
            # fake user, and an assigned one would also bake into the rest.
            arm.animation_data.action = None
            scene.frame_set(1)
            report_and_exit(out)
'''.replace("__MARK__", _ANIMATE_MARK)


def _with_humanpose(script: str) -> str:
    """A Blender script with bodymeasure.py, humanpose.py and quadpose.py
    spliced in ahead of it, by source, for the same reason _measured
    splices bodymeasure.py. quadpose's import of humanpose is guarded, so
    the order here IS its import. A `from __future__` line is legal only at
    the top of a file, and three files are being made into one, so those
    lines are dropped."""
    try:
        parts = [re.sub(r"^from __future__ import [^\n]*\n", "",
                        path.read_text(encoding="utf-8"), flags=re.M)
                 for path in (MEASURE, HUMANPOSE, QUADPOSE)]
        return "\n\n".join(parts) + "\n\n" + script
    except OSError as exc:
        raise BlenderNotFound(
            "the pose module %s is not on disk, so no clip can be authored, "
            "a build that shipped bgate_adapters without its source (%s)"
            % (HUMANPOSE.name, exc)) from exc


def animate(model: str | os.PathLike[str], out_path: str | os.PathLike[str], *,
            clips: Optional[list] = None, fps: int = 30,
            out_dir: str | os.PathLike[str] = "", stem: str = "proof",
            proof_frames: int = 6, size: tuple[int, int] = (360, 540),
            engine: str = DEFAULT_ENGINE, textured: bool = True,
            facing: str = "check", drop_strays: bool = True,
            loop_suffix: bool = False, orient: bool = True,
            timeout: int = 900) -> dict:
    """Author clips on a rigged humanoid, export them, and render the proof.

    clips     [{"name", "kind", ...}], see humanpose.CLIP_KINDS. None ships
              DEFAULT_CLIPS. A "keyed" clip carries its own keys in character
              terms (lean, hips_up, reach_r, ...), never bone rotations.
    facing    "check" refuses when the skin's toes and the skeleton's foot
              bones disagree about forward (the failure that walked a whole
              character backwards); "repair" re-aims the foot bones toward the
              skin's toes; "skeleton" trusts the bones.
    Returns {ok, clips:[{name, action, frames, loop, notes, support}],
             renders, sheets, rig, facing, strays, out_path}. `ok` False with
             `refused` True is the facing gate, read `error`.
    """
    src = Path(model)
    if not src.is_file():
        return {"ok": False, "error": f"no model at {src}"}
    out = Path(out_dir or (Path(out_path).parent / "anim_proof"))
    out.mkdir(parents=True, exist_ok=True)
    # None means THE RIG DECIDES: a humanoid gets DEFAULT_CLIPS, a quadruped
    # QUAD_DEFAULT_CLIPS, and which it is can only be read off the bones
    # inside Blender. The script reports what it chose as `specs`.
    chosen = [dict(c) for c in clips] if clips else None
    library: dict = {}
    for c in chosen or []:
        if c.get("clip") and not c.get("kind"):
            c["kind"] = "library"
        c.setdefault("name", c.get("clip") or c.get("kind"))
        c.setdefault("kind", c.get("name"))
        if c["kind"] == "library":
            pack = c.setdefault("pack", DEFAULT_PACK)
            if pack not in library:
                from bgate_adapters import animlib as _animlib
                resolved = _animlib.resolve(pack)
                if not resolved.get("ok"):
                    return {"ok": False, "error": resolved.get("error"),
                            "pack": pack}
                library[pack] = resolved
            if c.get("clip") not in library[pack]["clips"]:
                return {"ok": False,
                        "error": "no clip %r in pack %r; it has: %s"
                        % (c.get("clip"), pack,
                           ", ".join(sorted(library[pack]["clips"]))),
                        "pack": pack}
    if facing not in ("check", "repair", "skeleton"):
        return {"ok": False, "error": "facing must be check, repair or skeleton"}
    with tempfile.TemporaryDirectory(prefix="bgate_anim_") as tmp:
        dump = Path(tmp) / "animate.json"
        payload = {"model": str(src).replace("\\", "/"), "clips": chosen,
                   "defaults": {"humanoid": list(DEFAULT_CLIPS),
                                "quadruped": list(QUAD_DEFAULT_CLIPS)},
                   "fps": int(fps), "out_dir": str(out).replace("\\", "/"),
                   "stem": stem, "proof_frames": int(proof_frames),
                   "size": [int(size[0]), int(size[1])], "engine": engine,
                   "textured": bool(textured), "facing": facing,
                   "drop_strays": bool(drop_strays),
                   "loop_suffix": bool(loop_suffix), "orient": bool(orient),
                   "library": {k: {"path": v["path"], "bone_map": v["bone_map"]}
                               for k, v in library.items()},
                   "dump": str(dump).replace("\\", "/")}
        script = _with_humanpose(
            _ANIMATE_SCRIPT.replace("__PAYLOAD__", json.dumps(payload)))
        result = run_script(script, export_glb=str(out_path), timeout=timeout,
                            kit=False, record=False, engine=engine,
                            out_dir=str(out))
        marked = _marked(result, _ANIMATE_MARK)
        if not marked:
            return {"ok": False,
                    "error": result.get("error") or "no report from Blender",
                    "traceback": (result.get("traceback") or "")[-800:]}
        if not dump.is_file():
            return {"ok": False, "error": "Blender acknowledged a report it "
                                          "did not write to " + str(dump)}
        report = json.loads(dump.read_text(encoding="utf-8"))
    report["out_path"] = str(out_path)
    report["seconds"] = result.get("seconds")
    report["glb"] = result.get("glb")
    if not report.get("ok"):
        # THE RUNNER EXPORTS WHATEVER THE SCRIPT LEFT, refusal or not. A .glb
        # on disk after a refused run reads as delivered work - the exact
        # thing the facing gate exists to stop - so it does not survive.
        if report.get("refused"):
            try:
                Path(out_path).unlink()
            except OSError:
                pass
        return report
    report["sheets"] = _proof_sheets(report, out, stem)
    report["support"] = _support_gate(out_path, report,
                                      report.get("specs") or chosen or [])
    report["collisions"] = collision_verdict(report)
    return report


# A pose that pushes more than this share of the mesh's faces through
# itself is a collision a player sees: a hand in a hip, a club through a
# head. Measured floor: clean procedural clips on a generated humanoid run
# 0.0-0.3%; the arm-through-tomato swing ran 2.1%.
COLLISION_MAX_PCT = 1.0


def collision_verdict(report: dict, *, max_pct: float = COLLISION_MAX_PCT) -> dict:
    """Which clips self-intersect beyond the rest pose, and by how much."""
    si = report.get("self_intersection") or {}
    clips = si.get("clips") or {}
    if not clips:
        return {"measured": False, "reason": "no self-intersection sample"}
    failed = {n: r for n, r in clips.items() if float(r.get("increase_pct") or 0.0) > max_pct}
    return {"measured": True, "rest_overlaps": si.get("rest"), "max_pct": max_pct,
            "failed": sorted(failed), "worst": {n: r for n, r in failed.items()},
            "passed": not failed,
            "note": "" if not failed else
                    "raise overrides.arm_out on the flagged clips, or pass "
                    "clearance-aware keys; the frame number says where to look"}


def _proof_sheets(report: dict, out: Path, stem: str) -> list:
    """One PNG per clip: the side row over the three-quarter row. THE PICTURE
    IS THE ACCEPTANCE, a number cannot say whether a walk reads as a walk."""
    from PIL import Image
    sheets = []
    by_clip: dict = {}
    for r in report.get("renders") or []:
        by_clip.setdefault(r["clip"], {}).setdefault(r["view"], []).append(r)
    for clip, views in by_clip.items():
        rows = [sorted(views.get(v) or [], key=lambda r: r["frame"])
                for v in ("side", "front", "back", "front34")]
        rows = [row for row in rows if row]
        if not rows:
            continue
        tiles = []
        for row in rows:
            imgs = []
            for r in row:
                try:
                    imgs.append(Image.open(r["path"]).convert("RGB"))
                except OSError:
                    continue
            if imgs:
                tiles.append(imgs)
        if not tiles:
            continue
        w = max(sum(i.width for i in row) for row in tiles)
        h = sum(max(i.height for i in row) for row in tiles)
        sheet = Image.new("RGB", (w, h), (40, 40, 44))
        y = 0
        for row in tiles:
            x = 0
            for img in row:
                sheet.paste(img, (x, y))
                x += img.width
            y += max(i.height for i in row)
        path = out / f"{stem}_{clip}_sheet.png"
        sheet.save(path)
        sheets.append({"clip": clip, "path": str(path),
                       "frames": len(tiles[0]), "views": len(tiles)})
    return sheets


def _support_gate(glb: str | os.PathLike[str], report: dict, chosen: list) -> dict:
    """Forward kinematics off the EXPORTED file, judged against what each clip
    was meant to be. Read from the .glb and not from the poses the script
    keyed, so what is measured is what the engine will play."""
    try:
        from bgate_adapters import bonepaths as _bp
    except ImportError:
        return {"measured": False, "reason": "bonepaths unavailable"}
    paths = _bp.joint_paths(glb)
    if not paths.get("ok"):
        return {"measured": False, "reason": paths.get("reason")}
    kinds = {c.get("name"): (c.get("kind"), c.get("clip") or "") for c in chosen}
    verdicts = {}
    for entry in paths.get("clips") or []:
        if not entry.get("measured"):
            verdicts[entry["name"]] = {"measured": False,
                                      "reason": entry.get("reason")}
            continue
        base = entry["name"][:-5] if entry["name"].endswith("-loop") else entry["name"]
        kind, clip_name = kinds.get(base) or (base, "")
        gait = clip_gait(kind or base, clip_name or base)
        feet = [n for n in ("LeftFoot", "RightFoot") + QUADRUPED_FEET
                if n in entry["positions"]]
        if not feet:
            verdicts[entry["name"]] = {"measured": False,
                                      "reason": "no foot joints in the export"}
            continue
        support = _bp.support_phases(
            {n: entry["positions"][n] for n in feet}, entry["times"],
            model_height=paths.get("model_height"))
        verdict = _bp.support_verdict(support, gait)
        support.pop("counts", None)
        verdicts[entry["name"]] = {"gait": gait, **verdict,
                                  "flight_fraction": support.get("flight_fraction")}
    for rec in report.get("clips") or []:
        if rec.get("ok"):
            rec["support"] = verdicts.get(rec.get("action") or rec["name"])
    failed = [n for n, v in verdicts.items()
              if v.get("measured", True) and v.get("passed") is False]
    return {"measured": True, "clips": verdicts, "failed": failed,
            "passed": not failed}
