"""One UI at a time: another program can take the seat, and the dashboard goes."""
from __future__ import annotations

import json
import time

import pytest
from fastapi.testclient import TestClient

from bgate_ui import api
from bgate_ui.app import app
from bgate_ui.routes import uiseat


@pytest.fixture()
def client(root, tmp_path, monkeypatch):
    monkeypatch.setenv("BGATE_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("BGATE_ROOT", str(root))
    monkeypatch.delenv("BGATE_NO_AUTH", raising=False)
    monkeypatch.setattr(uiseat, "_READ_EVERY_S", 0.0)
    monkeypatch.setattr(uiseat, "_cache", (-1.0, {}))
    made = TestClient(app, base_url="http://127.0.0.1:7788")
    made.token = api.ensure_token(root)
    return made


def take(tmp_path, seen=None, **more):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    (home / "ui-seat.json").write_text(json.dumps(
        {"id": "a1", "name": "the studio", "seen": time.time() if seen is None else seen, **more}))


def test_nobody_has_the_seat(client):
    assert client.get("/api/ui").json()["away"] is False
    assert uiseat.HEADER not in client.get("/api/health").headers
    assert "BGATE_TOKEN" in client.get("/").text


def test_a_taken_seat_unloads_the_dashboard(client, tmp_path):
    take(tmp_path)
    page = client.get("/")
    assert "the studio" in page.text and "/static/" not in page.text
    assert page.headers["cache-control"] == "no-store"
    assert client.get("/api/health").headers[uiseat.HEADER] == "away"


def test_the_dashboard_takes_it_back(client, tmp_path):
    take(tmp_path)
    assert client.post("/api/ui/dashboard").status_code == 401
    got = client.post("/api/ui/dashboard", headers={"X-Bgate-Token": client.token})
    assert got.status_code == 200 and client.get("/api/ui").json()["away"] is False
    # What the other UI reads to learn it has to close.
    assert json.loads((tmp_path / "home" / "ui-seat.json").read_text())["id"] == ""


@pytest.mark.parametrize("seen", [0, "junk", 1e12])
def test_a_holder_that_died_does_not_keep_it(client, tmp_path, seen):
    take(tmp_path, seen=seen)
    assert client.get("/api/ui").json()["away"] is False


def test_a_half_written_file_changes_nothing(client, tmp_path):
    take(tmp_path)
    assert client.get("/api/ui").json()["away"] is True
    (tmp_path / "home" / "ui-seat.json").write_text('{"id": "a')
    assert client.get("/api/ui").json()["away"] is True


def test_the_name_cannot_carry_markup(client, tmp_path):
    take(tmp_path, name="</script><b>x")
    assert "</script><b>x" not in client.get("/").text
