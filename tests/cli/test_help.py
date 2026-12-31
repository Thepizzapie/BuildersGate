"""`bgate <command> --help` explains; it never runs the command."""
from __future__ import annotations

import sys

import pytest

from bgate_cli import main as cli


@pytest.mark.parametrize("command", [
    "init", "adopt", "un-adopt", "serve", "app", "panic", "publish",
    "hook-install", "hook-uninstall", "connect", "key", "doctor", "wait"])
def test_help_never_runs_the_command(command, tmp_path, monkeypatch, capsys):
    def ran(*_a, **_k):
        raise AssertionError(f"{command} --help ran {command}")

    for name in ("init_project", "adopt_project", "panic", "publish",
                 "install_hook", "uninstall_hook", "connect", "keys", "doctor",
                 "board_wait"):
        monkeypatch.setattr(cli, name, ran)
    monkeypatch.setattr("bgate_ui.app.serve", ran)
    monkeypatch.setattr("bgate_ui.window.desktop.run", ran)
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".bgate").mkdir()
    monkeypatch.setattr(sys, "argv", ["bgate", command, "--yes", "--help"])

    assert cli.main() == 0
    assert "bgate serve" in capsys.readouterr().out
    assert [p.name for p in tmp_path.iterdir()] == [".bgate"]


@pytest.mark.parametrize("group", ["kit", "library", "studio", "animlib"])
def test_a_command_group_prints_its_own_usage(group, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["bgate", group, "--help"])
    assert cli.main() == 0
    assert f"bgate {group}" in capsys.readouterr().out
