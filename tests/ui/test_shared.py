"""One answer for everybody asking at once, and never an old one."""
from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient

from bgate_core.board import queue
from bgate_core.store import assets
from bgate_ui import app as ui_app


@pytest.fixture()
def client(root, monkeypatch):
    monkeypatch.setenv("BGATE_ROOT", str(root))
    return TestClient(ui_app.app)


def test_an_unchanged_board_is_built_once_and_a_known_copy_costs_nothing(
        client, root, monkeypatch):
    queue.add(root, "art", "a cat")
    built = []
    real = ui_app._listing
    monkeypatch.setattr(ui_app, "_listing",
                        lambda *a, **k: built.append(1) or real(*a, **k))
    first = client.get("/api/queue")
    assert client.get("/api/queue").json() == first.json() and len(built) == 1
    again = client.get("/api/queue", headers={"If-None-Match": first.headers["etag"]})
    assert again.status_code == 304 and not again.content


def test_a_commit_is_seen_at_once(client, root):
    one = queue.add(root, "art", "a cat")["id"]
    assert client.get("/api/queue").json()["items"][0]["status"] == "queued"
    queue.set_status(root, one, "cancelled")
    assert client.get("/api/queue").json()["items"][0]["status"] == "cancelled"


def test_lean_keeps_everything_but_the_long_text(client, root):
    first = queue.add(root, "art", "a cat", brief="b" * 5000)["id"]
    second = queue.add(root, "tech", "wire the cat", depends_on=first)["id"]
    queue.add_dependency(root, second, queue.add(root, "audio", "a purr")["id"])
    full = {i["id"]: i for i in client.get("/api/queue").json()["items"]}
    lean = {i["id"]: i for i in client.get("/api/queue?lean=1").json()["items"]}
    assert len(full[first]["brief"]) == 5000 and len(lean[first]["brief"]) == 300
    for i in full:
        drop = ("brief", "result")
        assert ({k: v for k, v in full[i].items() if k not in drop}
                == {k: v for k, v in lean[i].items() if k not in drop})


def test_the_whole_board_and_one_item_agree_on_what_blocks_it(root):
    first = queue.add(root, "art", "a cat")["id"]
    second = queue.add(root, "tech", "wire the cat", depends_on=first)["id"]
    queue.add_dependency(root, second, queue.add(root, "audio", "a purr")["id"])
    links = queue.links(root)
    for i in links["items"]:
        assert queue.parents(root, i, links) == queue.parents(root, i)
        assert queue.blocker(root, i, links) == queue.blocker(root, i)
    assert queue.blocker(root, second)["also_waiting_on"]


def test_the_repeating_check_reads_only_what_changed(root, monkeypatch):
    blend = root / "c.blend"
    blend.write_bytes(b"v1")
    assets.track(root, blend)
    read, real, hashes = [], assets.file_hash, {}
    monkeypatch.setattr(assets, "file_hash", lambda p: read.append(p) or real(p))
    assert assets.verify(root, hashes=hashes)["clean"] == ["c.blend"]
    assert assets.verify(root, hashes=hashes)["clean"] == ["c.blend"] and len(read) == 1
    blend.write_bytes(b"stomped")
    assert assets.verify(root, hashes=hashes)["modified"][0]["path"] == "c.blend"


def test_the_app_is_loaded_under_one_name(client):
    """`bgate.js?v=1` and the `./bgate.js` its own chunks import are two
    modules to a browser: two copies of the app, two sets of polls."""
    page = client.get("/").text
    names = re.findall(r'src="([^"]*bgate\.js[^"]*)"', page)
    assert len(names) == 1 and re.fullmatch(r"/static/build/\d+/bgate\.js", names[0])
    folder = names[0].rsplit("/", 1)[0]
    assert client.get(names[0]).status_code == 200
    assert f'{folder}/bgate.css' in page
    assert client.get(f"{folder}/bgate-nav.js").status_code == 200
    assert "/static/events.js?v=" in page
    assert client.get("/static/events.js").headers["cache-control"] == "no-cache"
