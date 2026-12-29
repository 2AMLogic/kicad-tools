"""The lattice router follows the true ``Edge.Cuts`` outline (issue #11971).

Both constructors are covered: ``LatticePathfinder.from_board`` and
``Autorouter._ensure_lattice_pathfinder`` (the one ``kct route --route-engine
lattice`` uses).  Geometry assertions are exact shapely, independent of the
router's own predicates.
"""

from __future__ import annotations

import math
from pathlib import Path

import pytest
from shapely.geometry import LineString, Point, Polygon

from kicad_tools.router.io import _extract_edge_segments, load_pcb_for_routing
from kicad_tools.router.lattice.pathfinder import LatticePathfinder
from kicad_tools.router.mesh.pathfinder import outer_edge_rings
from kicad_tools.router.primitives import Route

# Two 10 mm arms; the bounding box is 30 x 30.
_L = [(0, 0), (10, 0), (10, 20), (30, 20), (30, 30), (0, 30)]
_L_PADS = [(8.0, 3.0), (27.0, 22.0)]
_NOTCH = Polygon([(10, 0), (30, 0), (30, 20), (10, 20)])
_TOL = 1e-4
_ENTRIES = ["from_board", "core"]


def _lines(ring: list, *, closed: bool = True) -> str:
    ends = ring[1:] + ring[:1] if closed else ring[1:]
    return "".join(
        f'(gr_line (start {a[0]} {a[1]}) (end {b[0]} {b[1]}) (layer "Edge.Cuts") (width 0.05))\n'
        for a, b in zip(ring, ends, strict=False)
    )


def _rounded_rect(w: float, h: float, r: float) -> str:
    """A ``w`` x ``h`` outline with four ``gr_arc`` corners of radius ``r``."""
    k = r * (1 - math.sqrt(0.5))
    lines = [
        ((r, 0), (w - r, 0)),
        ((w, r), (w, h - r)),
        ((w - r, h), (r, h)),
        ((0, h - r), (0, r)),
    ]
    arcs = [
        ((w - r, 0), (w - k, k), (w, r)),
        ((w, h - r), (w - k, h - k), (w - r, h)),
        ((r, h), (k, h - k), (0, h - r)),
        ((0, r), (k, k), (r, 0)),
    ]
    text = "".join(
        f'(gr_line (start {a[0]} {a[1]}) (end {b[0]} {b[1]}) (layer "Edge.Cuts") (width 0.05))\n'
        for a, b in lines
    )
    return text + "".join(
        f"(gr_arc (start {a[0]} {a[1]}) (mid {m[0]} {m[1]}) (end {b[0]} {b[1]}) "
        '(layer "Edge.Cuts") (width 0.05))\n'
        for a, m, b in arcs
    )


def _pcb(edges: str, pads: list, *, nets: list[int] | None = None) -> str:
    nets = nets or [1] * len(pads)
    footprints = "".join(
        f'(footprint "p" (layer "F.Cu") (at {x} {y}) (property "Reference" "R{i}") '
        f'(pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net {net} "N{net}")))\n'
        for i, ((x, y), net) in enumerate(zip(pads, nets, strict=True))
    )
    declared = "".join(f'(net {n} "N{n}") ' for n in sorted(set(nets)))
    return (
        '(kicad_pcb (version 20240108) (generator "t") '
        '(layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user)) '
        f'(net 0 "") {declared}\n{edges}{footprints})'
    )


def _build(entry: str, tmp_path: Path, text: str, ec: float = 0.0) -> LatticePathfinder:
    if entry == "from_board":
        return LatticePathfinder.from_board(text, edge_clearance=ec)
    return _core(tmp_path, text, ec)._ensure_lattice_pathfinder()


def _core(tmp_path: Path, text: str, ec: float = 0.0):
    pcb = tmp_path / "board.kicad_pcb"
    pcb.write_text(text)
    router, _ = load_pcb_for_routing(
        str(pcb), validate_drc=False, use_pcb_rules=False, edge_clearance=ec, strategy="lattice"
    )
    return router


def _pads(pf: LatticePathfinder, *refs: str) -> list:
    by_ref = {p.ref: p for p in pf.pads}
    return [by_ref[r] for r in refs]


def _assert_on_board(route: Route, board: Polygon, required: float) -> None:
    """Every segment and via is in the material, ``required`` mm off its edge."""
    edge = board.boundary
    for seg in route.segments:
        line = LineString([(seg.x1, seg.y1), (seg.x2, seg.y2)])
        assert board.buffer(1e-9).covers(line), f"off board: {line.wkt}"
        assert line.distance(edge) - seg.width / 2 >= required - _TOL, line.wkt
    for via in route.vias:
        point = Point(via.x, via.y)
        assert board.contains(point), point.wkt
        assert point.distance(edge) - via.diameter / 2 >= required - _TOL, point.wkt


def _nodes_strictly_inside(pf: LatticePathfinder, region: Polygon) -> list:
    inner = region.buffer(-1e-6)
    return [p for p in pf.build().nodes.values() if inner.contains(Point(p))]


@pytest.mark.parametrize("ec", [0.0, 0.3])
@pytest.mark.parametrize("entry", _ENTRIES)
def test_l_shaped_board_routes_through_the_arm(tmp_path, entry, ec):
    pf = _build(entry, tmp_path, _pcb(_lines(_L), _L_PADS), ec)

    route = pf.route(*_pads(pf, "R0", "R1"))

    assert route is not None and route.segments
    _assert_on_board(route, Polygon(_L), ec)


@pytest.mark.parametrize("entry", _ENTRIES)
def test_the_notch_is_unavailable(tmp_path, entry):
    pf = _build(entry, tmp_path, _pcb(_lines(_L), _L_PADS))

    assert _nodes_strictly_inside(pf, _NOTCH) == []
    assert not pf._escape_boundary.segment_clear((20, 10), (20, 10), 0.1)
    assert not pf._via_ok_at((20.0, 10.0), 1, pf._fresh_committed())
    lattice = pf.build()
    assert all(a in lattice.nodes and b in lattice.nodes for a, b in lattice.edges)


@pytest.mark.parametrize("ec", [0.0, 0.3])
@pytest.mark.parametrize("entry", _ENTRIES)
def test_rounded_corners_keep_clearance_plus_chord_error(tmp_path, entry, ec):
    # Pads hug two rounded corners, so a box outline would let copper cut them.
    text = _pcb(_rounded_rect(30, 20, 6), [(2.5, 2.5), (27.5, 2.5)])
    segments = _extract_edge_segments(text)
    error = segments.max_error_mm
    assert error > 0
    board = Polygon(outer_edge_rings(segments)[0])
    pf = _build(entry, tmp_path, text, ec)

    route = pf.route(*_pads(pf, "R0", "R1"))

    assert route is not None and route.segments
    _assert_on_board(route, board, ec + error)
    # Inside the bounding box, but in the area the corner arc removes.
    assert not pf._via_ok_at((0.5, 0.5), 1, pf._fresh_committed())

    # A via at the floor, either side of it, against the straight bottom edge.
    need = pf.rules.via_diameter / 2 + ec + error
    assert pf._via_ok_at((15.0, need + 1e-3), 1, pf._fresh_committed())
    assert not pf._via_ok_at((15.0, need - 1e-3), 1, pf._fresh_committed())


@pytest.mark.parametrize("ec", [0.0, 0.3])
@pytest.mark.parametrize("entry", _ENTRIES)
def test_emitted_vias_keep_the_floor(tmp_path, entry, ec):
    # A foreign F.Cu wall spans the lower arm, so the net must dip to B.Cu.
    wall = [(0.5 + i, 12.0) for i in range(10)]
    text = _pcb(_lines(_L), [*_L_PADS, *wall], nets=[1, 1] + [2] * len(wall))
    pf = _build(entry, tmp_path, text, ec)

    route = pf.route(*_pads(pf, "R0", "R1"))

    assert route is not None and route.vias
    _assert_on_board(route, Polygon(_L), ec)


@pytest.mark.parametrize("entry", _ENTRIES)
def test_interior_cutout_is_not_crossed(tmp_path, entry):
    ring = [(0, 0), (30, 0), (30, 20), (0, 20)]
    hole = [(12, 4), (18, 4), (18, 16), (12, 16)]
    pf = _build(entry, tmp_path, _pcb(_lines(ring) + _lines(hole), [(5, 10), (25, 10)]), 0.3)

    route = pf.route(*_pads(pf, "R0", "R1"))

    assert route is not None and route.segments
    _assert_on_board(route, Polygon(ring, [hole]), 0.3)
    assert _nodes_strictly_inside(pf, Polygon(hole)) == []


@pytest.mark.parametrize(
    ("edges", "message"),
    [
        pytest.param(_lines(_L, closed=False), "not closed", id="open-chain"),
        pytest.param(
            _lines([(0, 0), (15, 0), (15, 30), (0, 30)])
            + _lines([(15, 0), (30, 0), (30, 30), (15, 30)]),
            "branches",
            id="two-loops-sharing-an-edge",
        ),
        pytest.param(
            _lines([(0, 0), (30, 0), (30, 30), (0, 30)])
            + _lines([(12, 12), (18, 18)], closed=False),
            "simple closed contours",
            id="stray-edge",
        ),
    ],
)
@pytest.mark.parametrize("entry", _ENTRIES)
def test_unusable_outline_is_named(tmp_path, entry, edges, message):
    match = f"Board outline: .*{message}"
    if entry == "core":
        match = "Lattice route engine cannot route this board. " + match
    with pytest.raises(ValueError, match=match):
        _build(entry, tmp_path, _pcb(edges, _L_PADS))


def test_from_board_without_edge_cuts_says_so():
    with pytest.raises(ValueError, match="Board outline: there are no Edge.Cuts"):
        LatticePathfinder.from_board(_pcb("", _L_PADS))


def test_core_without_edge_cuts_data_falls_back_to_the_rectangle(tmp_path):
    router = _core(tmp_path, _pcb(_lines(_L), _L_PADS))
    router._edge_segments = None

    pf = router._ensure_lattice_pathfinder()

    assert pf._escape_boundary.segment_clear((20, 10), (20, 10), 0.1)
    assert _nodes_strictly_inside(pf, _NOTCH)


def test_hairline_endpoint_gap_is_chained(tmp_path):
    edges = _lines([(0, 0), (30, 0), (30, 20), (0, 20), (0, 0.0005)], closed=False)
    pf = _build("from_board", tmp_path, _pcb(edges, [(5, 10), (25, 10)]))

    assert pf.route(*_pads(pf, "R0", "R1")) is not None


def test_replacing_the_outline_rebuilds_the_nodes(tmp_path):
    router = _core(tmp_path, _pcb(_lines(_L), _L_PADS))
    pf = router._ensure_lattice_pathfinder()
    assert _nodes_strictly_inside(pf, _NOTCH) == []
    lattice = pf.build()
    assert router._ensure_lattice_pathfinder().build() is lattice  # unchanged: kept

    router._edge_segments = None
    assert _nodes_strictly_inside(router._ensure_lattice_pathfinder(), _NOTCH)


def test_localized_region_over_the_notch_is_a_subset_of_the_board(tmp_path):
    text = _pcb(_lines(_L), [(8.0, 3.0), (8.0, 25.0)])
    whole = _build("core", tmp_path, text).build()
    router = _core(tmp_path, text)
    router._lattice_region_world = (4.0, 8.0, 24.0, 27.0)

    local_pf = router._ensure_lattice_pathfinder()
    local = local_pf.build()

    assert 0 < len(local.nodes) < len(whole.nodes)
    world = {(round(x, 6), round(y, 6)) for x, y in whole.nodes.values()}
    assert {(round(x, 6), round(y, 6)) for x, y in local.nodes.values()} <= world
    assert _nodes_strictly_inside(local_pf, _NOTCH) == []
