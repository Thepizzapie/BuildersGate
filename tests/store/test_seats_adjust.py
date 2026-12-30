"""The seat-panel audit fixes: approval that actually ships, and panels that
cannot quietly go green.

Two halves. The Python half exercises the one behaviour a seat panel cannot
fake - approving a revision has to put THAT revision's pixels at the path the
game loads, and only a human may do it. The JS half is static: these panels
have no test harness, so the assertions below pin the exact lines the audit
found (default-to-PASS, /review instead of /react, a hardcoded flow whitelist,
a hardcoded .png suffix) so a regression is a red test rather than a re-audit.
"""
from __future__ import annotations

import re


import pytest

from bgate_core.store import artifacts, assets, db
from bgate_core.board import queue
from bgate_core.art import refs


# ---------------------------------------------------------------------------
# Approval installs the approved revision at the live path
# ---------------------------------------------------------------------------

@pytest.fixture()
def sheet(root):
    """A stable sheet path with two archived revisions, the way the generators
    leave it: r1 approved-worthy, r2 rejected, and r2's bytes still on disk."""
    live = root / "game" / "assets" / "hero_sheet.png"
    live.parent.mkdir(parents=True, exist_ok=True)
    archive = root / ".bgate_out" / "art"
    archive.mkdir(parents=True, exist_ok=True)

    made = []
    for revision, blob in ((1, b"\x89PNG-one" + b"a" * 64), (2, b"\x89PNG-two" + b"b" * 64)):
        snapshot = archive / f"hero_sheet.r{revision}.png"
        snapshot.write_bytes(blob)
        live.write_bytes(blob)      # every generation overwrites the same path
        made.append(artifacts.register(
            root, "hero_sheet", live, producer="image_sprites",
            metadata={"preview": str(snapshot)}))
    return {"live": live, "r1": made[0], "r2": made[1]}


class TestApprovalIsIntegration:
    def test_approving_r1_puts_r1_back_on_disk(self, root, sheet):
        """The blocker: r2 is what is on disk, so approving r1 has to move it."""
        assert sheet["live"].read_bytes() == b"\x89PNG-two" + b"b" * 64

        got = artifacts.review(root, sheet["r1"]["id"], "approved", "on model")

        assert sheet["live"].read_bytes() == b"\x89PNG-one" + b"a" * 64
        assert got["status"] == "integrated"       # it had to be installed
        assert got["metadata"]["integration"]["promoted"] is True
        assert got["metadata"]["integration"]["path"] == "game/assets/hero_sheet.png"

    def test_the_registry_follows_the_file(self, root, sheet):
        artifacts.review(root, sheet["r1"]["id"], "approved")
        tracked = assets.get(root, sheet["live"])
        assert tracked["hash"] == sheet["r1"]["hash"]

    def test_approving_what_is_already_live_does_not_pretend_to_move_it(self, root, sheet):
        got = artifacts.review(root, sheet["r2"]["id"], "approved")
        assert got["status"] == "approved"         # nothing had to be installed
        assert got["metadata"]["integration"] == {
            "ok": True, "promoted": False,
            "path": "game/assets/hero_sheet.png",
            "detail": "already the live file"}
        assert sheet["live"].read_bytes() == b"\x89PNG-two" + b"b" * 64

    def test_an_approval_that_cannot_ship_says_so_loudly(self, root):
        """No archived render and a divergent live file: the decision lands, but
        it must not claim to be live."""
        live = root / "art" / "boss.png"
        live.parent.mkdir(parents=True)
        live.write_bytes(b"first")
        item = artifacts.register(root, "boss", live, producer="image_generate")
        live.write_bytes(b"a later, unregistered render")

        got = artifacts.review(root, item["id"], "approved")

        assert got["status"] == "approved"
        assert got["metadata"]["integration"]["ok"] is False
        assert "cannot be reinstalled" in got["metadata"]["integration"]["detail"]
        assert live.read_bytes() == b"a later, unregistered render"

    def test_integration_is_human_only_and_moves_nothing_for_an_agent(
            self, root, sheet, monkeypatch):
        monkeypatch.setenv("BGATE_ACTOR", "agent:item-9")
        with pytest.raises(PermissionError):
            artifacts.review(root, sheet["r1"]["id"], "approved")
        # the rejected revision is still the file on disk - no side effect
        assert sheet["live"].read_bytes() == b"\x89PNG-two" + b"b" * 64
        assert artifacts.get(root, sheet["r1"]["id"])["status"] == "candidate"

    def test_rejecting_never_touches_the_live_file(self, root, sheet):
        artifacts.review(root, sheet["r1"]["id"], "rejected", "off model")
        assert sheet["live"].read_bytes() == b"\x89PNG-two" + b"b" * 64

    def test_workspace_surfaces_whether_the_approved_revision_is_live(self, root, sheet):
        artifacts.review(root, sheet["r1"]["id"], "approved")
        group = artifacts.workspace(root)[0]
        assert group["approved"]["id"] == sheet["r1"]["id"]
        assert group["approved"]["integration"]["promoted"] is True
        # the shape art.js and the asset workspace view read, unchanged
        for key in ("logical_name", "approved", "candidates", "revisions", "feedback"):
            assert key in group
        for key in ("profile", "consistency", "engine_import", "ref_drift",
                    "lock", "work_item", "used_in_current_build"):
            assert key in group["revisions"][0]


# ---------------------------------------------------------------------------
# workspace() reads a fixed number of queries
# ---------------------------------------------------------------------------

def _count_workspace_queries(root) -> int:
    conn = db.connect(root)
    seen: list[str] = []
    conn.set_trace_callback(seen.append)
    try:
        artifacts.workspace(root)
    finally:
        conn.set_trace_callback(None)
    return len(seen)


def _seed(root, groups: int, per_group: int) -> None:
    for g in range(groups):
        path = root / "art" / f"asset_{g}.png"
        path.parent.mkdir(parents=True, exist_ok=True)
        work = queue.add(root, "art", f"make asset {g}")
        for r in range(per_group):
            path.write_bytes(f"asset-{g}-r{r}".encode())
            artifacts.register(root, f"asset_{g}", path, producer="art",
                               work_item_id=work["id"])


class TestWorkspaceDoesNotFanOut:
    def test_query_count_does_not_scale_with_revisions(self, root):
        _seed(root, groups=2, per_group=2)
        small = _count_workspace_queries(root)
        _seed(root, groups=8, per_group=6)      # 4 -> 52 revisions
        large = _count_workspace_queries(root)
        assert len(artifacts.list_revisions(root, limit=500)) > 50
        assert large == small, (
            f"workspace() ran {large} queries for 52 revisions and {small} for 4 "
            "— a per-revision query is back")

    def test_ref_drift_still_reports_a_repinned_anchor(self, root):
        """The batched pin index has to catch drift the per-row read caught."""
        anchor = root / "anchor.png"
        anchor.write_bytes(b"anchor-one")
        refs.pin(root, "tommy", str(anchor), kind="character")

        out = root / "art" / "tommy_idle.png"
        out.parent.mkdir(parents=True)
        out.write_bytes(b"idle")
        art = artifacts.register(root, "tommy_idle", out, producer="art",
                                 refs=["tommy"])
        assert artifacts.ref_drift(root, art) == []

        anchor.write_bytes(b"anchor-two")           # re-pin: same name, new image
        refs.pin(root, "tommy", str(anchor), kind="character")

        drift = artifacts.ref_drift(root, artifacts.get(root, art["id"]))
        assert len(drift) == 1
        assert drift[0]["name"] == "tommy"
        assert drift[0]["current_revision"] == 2
        assert artifacts.workspace(root)[0]["revisions"][0]["ref_drift"] == drift


# ---------------------------------------------------------------------------
# The panels themselves - static assertions on what the audit found
# ---------------------------------------------------------------------------
