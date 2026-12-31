"""Building a tile set: seams, even edges, colliders, diamonds and blocks.

Every sheet here is synthetic, drawn with masks chosen up front, because the
question is whether the build matches what was drawn.
"""
from __future__ import annotations

from bgate_core.art import tilemask
from bgate_core.art.autotile import E, N, S, W

GREEN = (90, 150, 40, 255)
GREY = (130, 125, 125, 255)


def _tile(draw, tx, ty, size, body, sides):
    """One tile: body colour, with `sides` painted as the OTHER terrain."""
    other = GREY if body == GREEN else GREEN
    x0, y0 = tx * size, ty * size
    draw.rectangle([x0, y0, x0 + size - 1, y0 + size - 1], fill=body)
    band = max(2, size // 8)
    if "N" in sides:
        draw.rectangle([x0, y0, x0 + size - 1, y0 + band - 1], fill=other)
    if "S" in sides:
        draw.rectangle([x0, y0 + size - band, x0 + size - 1, y0 + size - 1],
                       fill=other)
    if "W" in sides:
        draw.rectangle([x0, y0, x0 + band - 1, y0 + size - 1], fill=other)
    if "E" in sides:
        draw.rectangle([x0 + size - band, y0, x0 + size - 1, y0 + size - 1],
                       fill=other)


def _sheet(layout, size=16):
    """layout: [(body, sides)] laid left to right."""
    from PIL import Image, ImageDraw

    img = Image.new("RGBA", (size * len(layout), size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    for i, (body, sides) in enumerate(layout):
        _tile(draw, i, 0, size, body, sides)
    return img


ALL = N | E | S | W
#: Floor then void, the pair every call below classifies against.
COLOURS = [GREY[:3], GREEN[:3]]
#: What `_uneven_set` holds for the floor: a full tile, and one open to the west.
FLOOR_TABLE = {ALL: (0, 0), ALL & ~W: (1, 0)}


def _uneven_set():
    """Full floor, then two edge tiles drawn at WILDLY different insets."""
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (16 * 3, 16), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, 15, 15], fill=GREY)
    d.rectangle([16, 0, 31, 15], fill=GREY)
    d.rectangle([16, 0, 18, 15], fill=GREEN)          # thin void band
    d.rectangle([32, 0, 47, 15], fill=GREY)
    d.rectangle([32, 0, 43, 15], fill=GREEN)          # fat void band
    return img


class TestSeams:
    def test_tiles_whose_terrain_continues_are_clean(self):
        sheet = _sheet([(GREY, ""), (GREEN, "")])
        rep = tilemask.seam_report(sheet, {ALL: (0, 0)}, tile_size=(16, 16),
                                   colours=COLOURS)
        assert rep["findings"] == []

    def test_a_join_that_changes_terrain_is_flagged(self):
        """The mask says stone continues west; the tile shows grass on that
        edge, so the ground does not continue across the join."""
        sheet = _sheet([(GREY, ""), (GREY, "W"), (GREEN, "")])
        rep = tilemask.seam_report(sheet, {ALL: (1, 0)}, tile_size=(16, 16),
                                   colours=COLOURS, limit=0.05)
        assert rep["checked"] > 0
        assert rep["findings"]


class TestNormaliseEdges:
    """The defect that survived every other check: generated tiles draw each
    edge at a DIFFERENT depth, so neighbours disagree about where the floor
    stops and the boundary bulges. Measured on real art: one-void tiles
    61-82% floor, two-void 28-73%."""

    def test_every_tile_ends_up_with_the_same_inset(self):
        import numpy as np
        norm = tilemask.normalise_edges(_uneven_set(), dict(FLOOR_TABLE),
                                        list(range(16)), tile_size=(16, 16),
                                        colours=COLOURS)
        assert norm["ok"] is True
        arr = np.asarray(norm["image"].convert("RGB")).astype(int)
        lum = arr.mean(axis=2)
        by_voids = {}
        for m in range(16):
            tx, ty = norm["table"][m]
            frac = float((lum[ty*16:(ty+1)*16, tx*16:(tx+1)*16] > 60).mean())
            by_voids.setdefault(4 - bin(m).count("1"), []).append(frac)
        for voids, fracs in by_voids.items():
            assert max(fracs) - min(fracs) < 0.12, (voids, fracs)

    def test_it_refuses_without_a_full_floor_tile_to_build_from(self):
        out = tilemask.normalise_edges(_uneven_set(), {3: (0, 0)},
                                       list(range(16)), tile_size=(16, 16),
                                       colours=COLOURS)
        assert out["ok"] is False and "full-floor" in out["reason"]


class TestCollisionPolygons:
    def test_a_fully_open_tile_has_no_collider(self):
        polys = tilemask.collision_polygons([N | E | S | W], tile_size=(32, 32))
        assert polys[N | E | S | W] == []

    def test_one_band_per_void_side(self):
        polys = tilemask.collision_polygons([N | E | S, N | S, 0],
                                            tile_size=(32, 32))
        assert len(polys[N | E | S]) == 1        # void on W only
        assert len(polys[N | S]) == 2            # corridor: void E and W
        assert len(polys[0]) == 4                # isolated: void all round

    def test_coordinates_are_centred_on_the_tile(self):
        """Godot's tile collision space puts (0,0) at the MIDDLE."""
        [band] = tilemask.collision_polygons([N | E | S], tile_size=(32, 32))[N | E | S]
        xs = [p[0] for p in band]
        assert min(xs) == -16.0, band


class TestVoidIsAHole:
    """The defect that made every room read as a protrusion and every one-cell
    corridor as a black crack: the void band was painted with the void
    TERRAIN, opaque, so the floor layer covered the wall layer beneath it.
    Nothing in the tileset or the scene could show that — it only appears on a
    composited map, which is why it survived the engine gate."""

    def _norm(self, **kw):
        return tilemask.normalise_edges(_uneven_set(), dict(FLOOR_TABLE),
                                        list(range(16)), tile_size=(16, 16),
                                        colours=COLOURS, **kw)

    def test_carving_makes_the_band_a_hole(self):
        import numpy as np
        out = self._norm(clear=True)
        a = np.asarray(out["image"])
        assert (a[..., 3] == 0).any(), "nothing was carved"
        # the fully-open tile keeps all four sides
        tx, ty = out["table"][N | E | S | W]
        assert (a[ty*16:(ty+1)*16, tx*16:(tx+1)*16, 3] == 255).all()
        # an isolated tile is void on all four sides, so its rim is a hole
        tx, ty = out["table"][0]
        assert a[ty*16, tx*16, 3] == 0

    def test_the_default_stays_opaque_because_the_wall_fill_is_behind_it(self):
        """Settled by a screenshot of the running game, not by the sheet: with a
        wall FILL behind the floor layer the band is the wall face, and carving
        it punches through to the clear colour — a light seam traced around
        every room."""
        import numpy as np
        a = np.asarray(self._norm()["image"])
        assert (a[..., 3] == 255).all(), "the default must stay opaque"


class TestColliderIsNotTheArtLip:
    """These were one constant. Reducing the drawn lip to 0.1 — correct, because
    the wall layer draws the wall — would have shrunk every collider to three
    pixels, and the player would walk most of a tile into stone."""

    def test_the_collider_does_not_follow_edge_inset(self):
        assert tilemask.COLLIDER_INSET > tilemask.EDGE_INSET
        [band] = tilemask.collision_polygons([N | E | S],
                                             tile_size=(32, 32))[N | E | S]
        width = max(p[0] for p in band) - min(p[0] for p in band)
        assert width == round(32 * tilemask.COLLIDER_INSET)

    def test_a_wall_layer_asks_for_the_whole_tile(self):
        polys = tilemask.collision_polygons([N | E | S | W, 0],
                                            tile_size=(32, 32), full=True)
        for mask, got in polys.items():
            assert len(got) == 1, mask
            assert got[0] == [(-16.0, -16.0), (16.0, -16.0),
                              (16.0, 16.0), (-16.0, 16.0)], mask


class TestDiagonalsAreWhySixteenIsNotEnough:
    """The defect: the shadow band along a wall BREAKS at every step in a room's
    outline. A 4-bit mask cannot say "floor north and east, void at the
    north-east corner", so there is no tile to draw there and the boundary has a
    notch. The corner is a nibble out of the tile — pure geometry — so all 47
    can be built from a 16-tile generation rather than asking a model for
    corners it draws badly."""

    def _built(self, masks):
        return tilemask.normalise_edges(_uneven_set(), dict(FLOOR_TABLE), masks,
                                        tile_size=(16, 16), colours=COLOURS,
                                        clear=True)

    def test_all_forty_seven_masks_come_out(self):
        from bgate_core.art import autotile
        masks = autotile.blob47_masks()
        out = self._built(masks)
        assert out["ok"] is True
        assert len(out["table"]) == 47
        assert out["image"].size[0] // 16 == 8, "blob47 packs eight wide"

    def test_a_missing_corner_bit_carves_that_corner(self):
        import numpy as np
        from bgate_core.art.autotile import E, N, NE, S, W
        both = N | E | S | W
        out = self._built([both | NE, both])        # with the corner, without
        a = np.asarray(out["image"])
        tx, ty = out["table"][both]                 # NE bit clear -> nibble
        assert a[ty*16, tx*16 + 15, 3] == 0, "the north-east corner is void"
        tx, ty = out["table"][both | NE]            # NE bit set -> unbroken
        assert a[ty*16, tx*16 + 15, 3] == 255

    def test_a_four_bit_set_is_not_notched_at_its_corners(self):
        """The bug this inference exists for: in a 4-bit set the corner bits are
        absent, not clear, so "the NE bit is unset" must not carve — it notched
        all four corners out of every tile, the fully open one included."""
        import numpy as np
        from bgate_core.art.autotile import E, N, S, W
        out = self._built(list(range(16)))
        a = np.asarray(out["image"])
        tx, ty = out["table"][N | E | S | W]
        assert (a[ty*16:(ty+1)*16, tx*16:(tx+1)*16, 3] == 255).all()

    def test_a_corner_bit_is_ignored_when_its_sides_are_not_floor(self):
        """canonical8's rule, and the tile has to agree with it: a north-east
        corner only describes a shape when north AND east are both filled."""
        import numpy as np
        from bgate_core.art.autotile import E, N, NE, canonical8
        assert canonical8(NE) == 0
        out = self._built([N | NE])                 # east is void anyway
        a = np.asarray(out["image"])
        tx, ty = out["table"][N | NE]
        assert (a[ty*16:(ty+1)*16, tx*16 + 15, 3] == 0).all(), \
            "the whole east band is void, corner or not"
        assert E  # keeps the import honest


class TestTheDiamond:
    """Isometric tiles — the geometry a square carve cannot express."""

    def _mats(self, tw=64, th=32):
        from PIL import Image
        return (Image.new("RGBA", (tw, th), (200, 170, 120, 255)),
                Image.new("RGBA", (tw, th), (20, 10, 30, 255)))

    def _tile(self, got, mask, tw=64, th=32):
        tx, ty = got["table"][mask]
        return got["image"].crop((tx * tw, ty * th,
                                  (tx + 1) * tw, (ty + 1) * th))

    def test_the_corners_are_transparent_and_the_centre_is_not(self):
        """That is what makes the tile a diamond rather than a square."""
        floor, void = self._mats()
        got = tilemask.diamond_tiles(floor, void, list(range(16)),
                                     tile_size=(64, 32))
        assert got["ok"]
        full = tilemask.BIT_N | tilemask.BIT_E | tilemask.BIT_S | tilemask.BIT_W
        tile = self._tile(got, full)
        px = tile.load()
        for corner in ((0, 0), (63, 0), (0, 31), (63, 31)):
            assert px[corner][3] == 0, f"corner {corner} is opaque"
        assert px[32, 16][3] == 255, "the middle of the diamond is a hole"

    def test_every_mask_is_built_so_coverage_cannot_be_partial(self):
        floor, void = self._mats()
        got = tilemask.diamond_tiles(floor, void, list(range(16)),
                                     tile_size=(64, 32))
        assert sorted(got["table"]) == list(range(16))

    def test_a_missing_neighbour_darkens_ITS_edge_and_no_other(self):
        """The mapping that makes this isometric rather than decorative: in
        DIAMOND_DOWN the cell's east neighbour renders down-RIGHT, so the E
        bit owns the lower-right edge of the diamond."""
        floor, void = self._mats()
        full = tilemask.BIT_N | tilemask.BIT_E | tilemask.BIT_S | tilemask.BIT_W
        got = tilemask.diamond_tiles(floor, void, [full, full & ~tilemask.BIT_E],
                                     tile_size=(64, 32))
        no_east = self._tile(got, full & ~tilemask.BIT_E).load()
        # (48, 23) sits inside the diamond and within the band, in the
        # +u/+v quadrant — the lower-right edge, which E owns.
        assert no_east[48, 23][:3] == (20, 10, 30), "east edge not carved"
        # (15, 23) is its mirror across the vertical axis: same distance from
        # the outline, lower-LEFT edge, owned by S — which is still floor.
        assert no_east[15, 23][:3] == (200, 170, 120), "south edge was touched"
        # and the full tile has neither carved
        both = self._tile(got, full).load()
        assert both[48, 23][:3] == (200, 170, 120)

    def test_the_collider_is_the_diamond_not_a_rectangle(self):
        poly = tilemask.diamond_polygon((64, 32))
        assert len(poly) == 4
        xs = sorted(p[0] for p in poly)
        ys = sorted(p[1] for p in poly)
        assert xs[0] == -32.0 and xs[-1] == 32.0
        assert ys[0] == -16.0 and ys[-1] == 16.0
        # every vertex sits ON an axis — that is what a diamond is
        assert all(p[0] == 0.0 or p[1] == 0.0 for p in poly)


class TestTheBlock:
    """Walls and elevation are one primitive: a raised cell."""

    def _mat(self, tw=64, th=32):
        from PIL import Image
        return Image.new("RGBA", (tw, th), (180, 160, 130, 255))

    def _block(self, lift=32, tw=64, th=32):
        mat = self._mat(tw, th)
        full = tilemask.BIT_N | tilemask.BIT_E | tilemask.BIT_S | tilemask.BIT_W
        sheet = tilemask.diamond_tiles(mat, mat, [full], tile_size=(tw, th))
        top = tilemask.crop_tile(sheet["image"], sheet["table"][full], (tw, th))
        return tilemask.iso_block(top, mat, tile_size=(tw, th), lift=lift)

    def test_the_art_is_taller_than_the_cell_and_says_by_how_much(self):
        got = self._block(lift=32)
        assert got["ok"] and got["size"] == (64, 64)
        # texture_origin = art_h/2 - tile_h/2, which is tilemap.tile_rect's
        # rule stated from the other end: it lands the art's BOTTOM edge on
        # the diamond's bottom vertex, so the top face sits `lift` above the
        # floor plane. Get the sign wrong and every wall sinks into the floor.
        assert got["origin"] == (0, 16)

    def test_the_two_visible_faces_are_different_values(self):
        """Equal faces read as a flat hexagon. The whole isometric illusion
        is that two planes at different angles to the light differ."""
        px = self._block(lift=32)["image"].load()
        left = px[8, 30]
        right = px[56, 30]
        assert left[3] == 255 and right[3] == 255, "a face is missing"
        assert sum(left[:3]) > sum(right[:3]), "left face is not the lit one"

    def test_the_faces_hang_from_the_diamond_not_from_a_rectangle(self):
        """A block whose sides start at the tile rect would be a box with the
        diamond floating inside it."""
        px = self._block(lift=32)["image"].load()
        # the far left column's diamond boundary is at y = th/2 = 16, so the
        # face runs 16..48 there and nothing is drawn above it
        assert px[0, 8][3] == 0, "art above the diamond's left vertex"
        assert px[0, 20][3] == 255, "no face below the left vertex"
        # the centre column's boundary is the bottom vertex at y = 32
        assert px[32, 20][3] == 255, "the top face has a hole"
        assert px[32, 60][3] == 255, "no face below the bottom vertex"
        assert px[32, 63][3] == 255

    def test_a_lift_of_nothing_is_not_a_block(self):
        got = self._block(lift=0)
        assert got["ok"] is False and "block" in got["reason"]
