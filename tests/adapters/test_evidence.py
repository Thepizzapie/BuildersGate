"""Structured visual evidence — DESIGN.md §9 on the shipped screenshot path.

Split deliberately in two. The manifest ASSERTIONS (`check_ui_matches`) are pure
functions over a dict and always run. The capture itself needs a real display and
a real engine, so those tests skip without Godot rather than mocking the boundary
— mocking would only prove the mock works, and every bug this code can have lives
in the boundary.
"""
from __future__ import annotations
import os

import json
import subprocess
from pathlib import Path

import pytest

from bgate_adapters import godot


# --- assertions over a manifest (no engine needed) -------------------------


MANIFEST = {
    "frame": "beauty.png",
    "buffers": ["beauty", "collision", "ui_layout"],
    "viewport": [1280, 720],
    "entities": {
        "Tommy": {"screen_bounds": [110, 232, 154, 270], "visible": True,
                  "class": "AnimatedSprite2D", "z": 0},
        "Scoville": {"screen_bounds": [400, 232, 444, 270], "visible": True,
                     "class": "AnimatedSprite2D", "z": 0},
        "OffScreen": {"screen_bounds": [-90, 10, -40, 60], "visible": True,
                      "class": "Sprite2D", "z": 0},
    },
    "ui": {
        "PlayerHealth": {"screen_bounds": [36, 24, 310, 32],
                         "value": {"value": 92.0, "max": 150.0}, "visible": True},
        "RoundLabel": {"screen_bounds": [600, 20, 680, 40],
                       "value": {"text": "ROUND 1"}, "visible": True},
    },
}


class TestUiAssertions:
    def test_mismatched_value_fails_with_both_numbers(self):
        got = godot.check_ui_matches(MANIFEST, {"PlayerHealth": 60.0})
        assert got["ok"] is False
        check = got["checks"][0]
        assert check["expected"] == 60.0 and check["actual"] == 92.0
        # The bounds come back too, so a failure can be pointed at on the frame.
        assert check["screen_bounds"] == [36, 24, 310, 32]

    def test_tolerance_absorbs_a_tweening_bar(self):
        """A health bar animating toward its target is legitimately a hair off
        for a few frames. Exact equality would fail on animation, not on a bug."""
        assert godot.check_ui_matches(MANIFEST, {"PlayerHealth": 92.4})["ok"] is True
        assert godot.check_ui_matches(
            MANIFEST, {"PlayerHealth": 92.4}, tolerance=0.01)["ok"] is False

    def test_text_values_compare_as_strings(self):
        assert godot.check_ui_matches(MANIFEST, {"RoundLabel": "ROUND 1"})["ok"] is True
        assert godot.check_ui_matches(MANIFEST, {"RoundLabel": "ROUND 2"})["ok"] is False

    def test_missing_node_is_a_failure_not_a_crash(self):
        """A renamed HUD node must fail the check, loudly. Silently passing
        because the node vanished is the worst possible outcome for a QA gate."""
        got = godot.check_ui_matches(MANIFEST, {"Nonexistent": 1})
        assert got["ok"] is False
        assert "not found" in got["checks"][0]["error"]

    def test_several_checks_report_individually(self):
        got = godot.check_ui_matches(
            MANIFEST, {"PlayerHealth": 92.0, "RoundLabel": "WRONG"})
        assert got["ok"] is False
        assert [c["ok"] for c in got["checks"]] == [True, False]


class TestManifestShape:
    def test_offscreen_entity_is_detectable_from_bounds(self):
        """"Is it on screen at all" is a question a beauty frame cannot answer
        and this manifest can — negative bounds against the viewport width."""
        width, height = MANIFEST["viewport"]
        offscreen = [
            name for name, e in MANIFEST["entities"].items()
            if e["screen_bounds"][2] < 0 or e["screen_bounds"][0] > width
            or e["screen_bounds"][3] < 0 or e["screen_bounds"][1] > height
        ]
        assert offscreen == ["OffScreen"]

    def test_buffers_are_from_the_schema_enum(self):
        """Matches schemas/evidence_manifest.schema.json's closed buffer enum."""
        allowed = {"beauty", "entity_id", "collision", "navigation", "depth",
                   "ui_layout", "bone_overlay"}
        assert set(MANIFEST["buffers"]) <= allowed


# --- an injected autoload that fails to load (no engine needed) ------------


# Verbatim from Godot 4.4.1 on a project with unused_variable=2: the script
# fails to parse, the autoload is skipped, and the game runs on with nothing to
# quit it.
GODOT_441_PARSE_FAILURE = (
    "Godot Engine v4.4.1.stable.official.49a5bc7b6 - https://godotengine.org\n"
    'SCRIPT ERROR: Parse Error: The local variable "unused" is declared but '
    'never used in the block. If this is intended, prefix it with an '
    'underscore: "_unused". (Warning treated as error.)\n'
    "   at: GDScript::reload (res://.godot/bgate_run/bgate_evidence.gd:4)\n"
    'ERROR: Failed to load script "res://.godot/bgate_run/bgate_evidence.gd" '
    'with error "Parse error".\n'
    "   at: load (modules/gdscript/gdscript.cpp:3022)\n"
    "ERROR: Failed to instantiate an autoload, script "
    "'res://.godot/bgate_run/bgate_evidence.gd' does not inherit from 'Node'.\n"
    "   at: start (main/main.cpp:4075)\n")


class TestAutoloadFailure:
    def test_names_the_parse_error_file_and_line(self):
        got = godot.autoload_failure(GODOT_441_PARSE_FAILURE, "bgate_evidence.gd")
        assert got["autoload_failed"] is True
        assert got["parse_error"] == {
            "message": got["parse_error"]["message"],
            "file": "res://.godot/bgate_run/bgate_evidence.gd", "line": 4}
        assert "declared but never used" in got["parse_error"]["message"]
        assert "res://.godot/bgate_run/bgate_evidence.gd:4" in got["error"]

    def test_another_scripts_error_is_not_ours(self):
        """A parse error in the game's own script is the game's to report; the
        capture autoload still loaded and will still quit."""
        other = GODOT_441_PARSE_FAILURE.replace("bgate_evidence.gd", "player.gd")
        assert godot.autoload_failure(other, "bgate_evidence.gd") is None
        assert godot.autoload_failure("Godot Engine v4.4.1\n", "bgate_evidence.gd") is None

    def test_a_load_failure_without_a_parse_line_is_still_reported(self):
        text = ("ERROR: Failed to instantiate an autoload, script "
                "'res://.godot/bgate_run/bgate_shot.gd' does not inherit from 'Node'.\n")
        got = godot.autoload_failure(text, "bgate_shot.gd")
        assert got["autoload_failed"] is True and "parse_error" not in got
        assert "does not inherit" in got["error"]

    def test_the_run_ends_at_the_failure_not_at_the_timeout(self, tmp_path):
        """A child that prints the failure and then never exits, like the game
        does once its quitting autoload is gone."""
        import sys
        import time
        child = tmp_path / "game.py"
        child.write_text("import sys, time\n"
                         f"sys.stderr.write({GODOT_441_PARSE_FAILURE!r})\n"
                         "sys.stderr.flush()\n"
                         "time.sleep(120)\n", encoding="utf-8")
        t0 = time.monotonic()
        with pytest.raises(godot.AutoloadFailed) as caught:
            godot._run_capture([sys.executable, str(child)], timeout=60,
                               env=None, script_name="bgate_evidence.gd")
        assert time.monotonic() - t0 < 20
        assert caught.value.info["parse_error"]["line"] == 4

    def test_a_clean_run_returns_its_output(self, tmp_path):
        import sys
        child = tmp_path / "game.py"
        child.write_text("print('BGATE_EV_DONE')\n", encoding="utf-8")
        proc = godot._run_capture([sys.executable, str(child)], timeout=60,
                                  env=None, script_name="bgate_evidence.gd")
        assert proc.returncode == 0 and "BGATE_EV_DONE" in proc.stdout


# --- guard rails (no engine needed) ----------------------------------------


class TestGuards:
    def test_missing_project_is_reported(self, tmp_path):
        got = godot.evidence(str(tmp_path), str(tmp_path / "out"))
        assert got["ok"] is False
        assert "project.godot" in got["error"]

    def test_refuses_to_clobber_an_existing_override(self, tmp_path):
        """The capture injects an autoload via override.cfg. A project that
        already has one is someone's real config — never overwrite it."""
        (tmp_path / "project.godot").write_text("config_version=5\n",
                                                encoding="utf-8")
        (tmp_path / "override.cfg").write_text("[autoload]\n", encoding="utf-8")
        got = godot.evidence(str(tmp_path), str(tmp_path / "out"))
        assert got["ok"] is False
        assert "refusing to clobber" in got["error"]

    def test_injection_is_removed_even_when_the_run_fails(self, tmp_path,
                                                          monkeypatch):
        """A leftover override.cfg silently changes how the user's project runs
        forever after. The cleanup must survive the failure path."""
        project = tmp_path / "proj"
        project.mkdir()
        (project / "project.godot").write_text("config_version=5\n",
                                               encoding="utf-8")

        def boom(cmd, **kwargs):
            raise godot.subprocess.TimeoutExpired(cmd, 1)

        monkeypatch.setattr(godot, "_run_capture", boom)
        monkeypatch.setattr(godot, "find_godot", lambda *a, **k: "godot.exe")

        got = godot.evidence(str(project), str(tmp_path / "out"), timeout=1)
        assert got["ok"] is False
        assert not (project / "override.cfg").exists()
        assert not (project / ".bgate_evidence.gd").exists()

    def test_override_relaxes_the_projects_warning_policy(self, tmp_path,
                                                          monkeypatch):
        """cat-cafe treats a GDScript warning as an error, so the injected
        autoload failed to PARSE, Godot started the game without it, and every
        capture reported "did not exit within 120s" — a parse error dressed as
        a hang. The override.cfg that wires the autoload must also switch the
        policy off for the run, in the same file, so the project is untouched."""
        project = tmp_path / "proj"
        project.mkdir()
        (project / "project.godot").write_text("config_version=5\n",
                                               encoding="utf-8")
        seen = {}

        def peek(cmd, **kwargs):
            seen["override"] = (project / "override.cfg").read_text(
                encoding="utf-8")
            raise godot.subprocess.TimeoutExpired(cmd, 1)

        monkeypatch.setattr(godot, "_run_capture", peek)
        monkeypatch.setattr(godot, "find_godot", lambda *a, **k: "godot.exe")

        godot.evidence(str(project), str(tmp_path / "out"), timeout=1)
        text = seen["override"]
        assert text.startswith("[autoload]\n")
        assert "[debug]" in text
        assert "gdscript/warnings/enable=false" in text
        assert "gdscript/warnings/treat_warnings_as_errors=false" in text
        assert "gdscript/warnings/inferred_declaration=0" in text
        # and the leftover rule still holds
        assert not (project / "override.cfg").exists()

    def test_a_parse_failure_comes_back_as_the_parse_error(self, tmp_path,
                                                           monkeypatch):
        """The capture used to wait out its timeout and say "did not exit"."""
        project = tmp_path / "proj"
        project.mkdir()
        (project / "project.godot").write_text("config_version=5\n",
                                               encoding="utf-8")

        def fails(cmd, **kwargs):
            raise godot.AutoloadFailed(
                godot.autoload_failure(GODOT_441_PARSE_FAILURE, "bgate_evidence.gd"))

        monkeypatch.setattr(godot, "_run_capture", fails)
        monkeypatch.setattr(godot, "find_godot", lambda *a, **k: "godot.exe")
        got = godot.evidence(str(project), str(tmp_path / "out"), timeout=1)
        assert got["ok"] is False and got["autoload_failed"] is True
        assert "did not exit" not in got["error"]
        assert "bgate_evidence.gd:4" in got["error"]
        assert not (project / "override.cfg").exists()

    def test_gdscript_uses_tabs_not_spaces(self):
        """GDScript rejects mixed indentation. A space-indented line in the
        injected autoload is a parse error at capture time, in a file no editor
        ever opens — cheap to assert here, baffling to debug there."""
        for line in godot._EVIDENCE_GD.splitlines():
            if line.strip() and line[:1] == " ":
                pytest.fail(f"space-indented GDScript line: {line!r}")

    def test_animated_sprites_are_measured(self):
        """AnimatedSprite2D has NO get_rect() in Godot 4 though Sprite2D does.

        Measured on haymaker: without an explicit branch the manifest came back
        with 27 entities and not one of them a fighter — a complete HUD map and
        no game. Regression guard for the asymmetry, not for the syntax.
        """
        assert "node is AnimatedSprite2D" in godot._EVIDENCE_GD
        assert "get_frame_texture" in godot._EVIDENCE_GD

# --- live capture (needs the real engine + a display) ----------------------


# A REAL PROJECT TO POINT AT, supplied by the environment rather than hardcoded.
# These tests only mean anything against a project that actually exists on disk,
# and hardcoding one names a private directory and makes the test dead for every
# other reader. Unset -> skipped, which is the correct outcome for a stranger.
_REAL_PROJECT = os.environ.get("BGATE_TEST_PROJECT", "")
HAYMAKER = os.path.join(_REAL_PROJECT, "game") if _REAL_PROJECT else ""


@pytest.mark.skipif(not godot.available()["available"],
                    reason="Godot not installed")
class TestLiveCapture:
    @staticmethod
    def _strict_project(root):
        """A scratch project that raises a warning #110's list does not name."""
        root.mkdir()
        (root / "project.godot").write_text(
            'config_version=5\n\n[application]\nrun/main_scene="res://main.tscn"\n'
            "\n[debug]\ngdscript/warnings/unused_variable=2\n", encoding="utf-8")
        (root / "main.tscn").write_text(
            '[gd_scene format=3]\n\n[node name="Main" type="Node2D"]\n',
            encoding="utf-8")
        return root

    def test_the_projects_warning_policy_cannot_fail_the_capture(self, tmp_path,
                                                                 monkeypatch):
        project = self._strict_project(tmp_path / "strict")
        monkeypatch.setattr(godot, "_SHOT_GD", godot._SHOT_GD.replace(
            "func _shoot() -> void:\n", "func _shoot() -> void:\n\tvar unused := 3\n"))
        got = godot.screenshot(str(project), str(tmp_path / "shot.png"),
                               at=0.2, timeout=60)
        assert got["ok"] is True, got

    def test_a_broken_autoload_returns_its_parse_error_fast(self, tmp_path,
                                                            monkeypatch):
        import time
        project = self._strict_project(tmp_path / "strict")
        monkeypatch.setattr(godot, "_SHOT_GD", godot._SHOT_GD + "\nfunc broken(:\n")
        t0 = time.monotonic()
        got = godot.screenshot(str(project), str(tmp_path / "shot.png"),
                               at=0.2, timeout=60)
        assert time.monotonic() - t0 < 30
        assert got["ok"] is False and got["autoload_failed"] is True, got
        assert got["parse_error"]["file"].endswith("/bgate_shot.gd"), got
        assert not (project / "override.cfg").exists()

    def test_captures_manifest_from_a_real_project(self, tmp_path):
        import os
        if not os.path.exists(os.path.join(HAYMAKER, "project.godot")):
            pytest.skip("haymaker project not present")

        out = tmp_path / "ev"
        got = godot.evidence(HAYMAKER, str(out), at=1.5, timeout=180)
        assert got["ok"] is True, got
        assert got["counts"]["entities"] > 0, "walked the tree and found nothing"

        manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        for entry in manifest["entities"].values():
            assert len(entry["screen_bounds"]) == 4
            assert isinstance(entry["visible"], bool)

    def test_both_fighters_survive_their_shared_node_name(self, tmp_path):
        """Both combatants' sprites are named `Sprite`. Keying the manifest by
        node.name alone would silently drop one — the collision path must give
        the second one its full path instead. Real case, not hypothetical."""
        import os
        if not os.path.exists(os.path.join(HAYMAKER, "project.godot")):
            pytest.skip("haymaker project not present")

        got = godot.evidence(HAYMAKER, str(tmp_path / "ev"), at=3.0,
                             scene="res://scenes/main.tscn", timeout=200)
        assert got["ok"] is True, got

        sprites = {k: v for k, v in got["entities"].items()
                   if v["class"] == "AnimatedSprite2D"}
        assert len(sprites) == 2, f"expected both fighters, got {list(sprites)}"
        # Distinct nodes, distinct bounds — not one entry written twice.
        bounds = [tuple(v["screen_bounds"]) for v in sprites.values()]
        assert bounds[0] != bounds[1]
        assert any("/" in k for k in sprites), "collision key should be a path"

    def test_reports_the_viewport_to_window_scale(self, tmp_path):
        """Bounds are in viewport space; the PNG is at window resolution. For
        Commodity Brawler that is a 640x360 stage rendered at 1280x720 — a 2x
        factor that silently breaks any overlay drawn without it."""
        import os
        if not os.path.exists(os.path.join(HAYMAKER, "project.godot")):
            pytest.skip("haymaker project not present")

        got = godot.evidence(HAYMAKER, str(tmp_path / "ev"), at=1.5, timeout=180)
        assert got["ok"] is True, got
        assert got["bounds_space"] == "viewport"
        assert got["window"] == [1280, 720]

        vp_w, vp_h = got["viewport"]
        sx, sy = got["scale"]
        assert sx == pytest.approx(1280 / vp_w)
        assert sy == pytest.approx(720 / vp_h)


def test_a_queued_capture_still_has_its_autoload_when_its_turn_comes(tmp_path, monkeypatch):
    """Two agents screenshot at once: the one that finishes first used to delete
    the override.cfg the waiting one had already written, so that game never
    captured and never quit."""
    import threading
    import time

    (tmp_path / "project.godot").write_text("config_version=5\n", encoding="utf-8")
    monkeypatch.setattr(godot, "find_godot", lambda: "godot")
    seen = []

    def run(cmd, *, timeout, env, script_name):
        time.sleep(.4)
        seen.append((tmp_path / "override.cfg").exists()
                    and (godot._scratch(tmp_path) / script_name).exists())
        Path(env["BGATE_SHOT_PATH"]).write_bytes(b"png")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(godot, "_run_capture", run)
    both = [threading.Thread(target=godot.screenshot, args=(str(tmp_path), str(tmp_path / f"{i}.png")))
            for i in range(2)]
    for t in both:
        t.start()
    for t in both:
        t.join(30)
    assert seen == [True, True]
    assert not (tmp_path / "override.cfg").exists()
