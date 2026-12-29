"""The mesh router respects the true outer ``Edge.Cuts`` ring (issue #11955).

It used to replace the outline with its bounding box, so on a concave, notched,
chamfered or rounded board it laid copper off the board.  Both constructors are
covered: ``MeshPathfinder.from_board`` and ``Autorouter._ensure_mesh_pathfinder``
(the one ``kct route --route-engine mesh`` uses).  Assertions are exact shapely
geometry, independent of the router's own predicates.
"""

from __future__ import annotations

import math
from pathlib import Path

import pytest
from shapely.geometry import LineString, Point, Polygon

from kicad_tools.router.io import _extract_edge_segments, load_pcb_for_routing
from kicad_tools.router.layers import Layer
from kicad_tools.router.mesh.pathfinder import MeshPathfinder, outer_edge_rings
from kicad_tools.router.primitives import Pad, Route
from kicad_tools.router.rules import DesignRules

pytestmark = pytest.mark.requires_router_cpp

# Two 10 mm arms; the bounding box is 30 x 30.
_L = [(0, 0), (10, 0), (10, 20), (30, 20), (30, 30), (0, 30)]
_L_PADS = [(8.0, 3.0), (27.0, 22.0)]
_TOL = 1e-4


def _lines(ring: list[tuple[float, float]], *, closed: bool = True) -> str:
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


def _pcb(edges: str, pads: list[tuple[float, float]]) -> str:
    footprints = "".join(
        f'(footprint "p" (layer "F.Cu") (at {x} {y}) (property "Reference" "R{i}") '
        '(pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "A")))\n'
        for i, (x, y) in enumerate(pads)
    )
    return (
        '(kicad_pcb (version 20240108) (generator "t") '
        '(layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user)) '
        f'(net 0 "") (net 1 "A")\n{edges}{footprints})'
    )


def _pad(x: float, y: float, net: int = 1, ref: str = "R1") -> Pad:
    return Pad(
        x=x,
        y=y,
        width=1.0,
        height=1.0,
        net=net,
        net_name=f"N{net}",
        layer=Layer.F_CU,
        ref=ref,
        pin="1",
    )


def _core(tmp_path: Path, text: str, *, ec: float | None = 0.0):
    pcb = tmp_path / "board.kicad_pcb"
    pcb.write_text(text)
    router, _ = load_pcb_for_routing(
        str(pcb), validate_drc=False, use_pcb_rules=False, edge_clearance=ec, strategy="mesh"
    )
    return router


def _assert_on_board(route: Route, ring: list, required: float) -> None:
    board = Polygon(ring)
    for seg in route.segments:
        line = LineString([(seg.x1, seg.y1), (seg.x2, seg.y2)])
        assert board.buffer(1e-9).covers(line), f"off board: {line.wkt}"
        assert line.distance(board.exterior) - seg.width / 2 >= required - _TOL, line.wkt
    for via in route.vias:
        point = Point(via.x, via.y)
        assert board.contains(point), point.wkt
        assert point.distance(board.exterior) - via.diameter / 2 >= required - _TOL, point.wkt


@pytest.mark.parametrize("ec", [0.0, 0.3, 1.0])
@pytest.mark.parametrize("entry", ["from_board", "core"])
def test_l_shaped_board_routes_through_the_arm(tmp_path, entry, ec):
    text = _pcb(_lines(_L), _L_PADS)
    if entry == "from_board":
        pf = MeshPathfinder.from_board(text)
        pf.edge_clearance = ec
    else:
        pf = _core(tmp_path, text, ec=ec)._ensure_mesh_pathfinder()
    start, end = pf.pads

    route = pf.route(start, end)

    assert route is not None and route.segments
    _assert_on_board(route, _L, ec)


@pytest.mark.parametrize("ec", [0.0, 0.3])
def test_rounded_corners_keep_clearance_plus_chord_error(ec):
    # Pads hug two rounded corners, so a box outline would let copper cut them.
    text = _pcb(_rounded_rect(30, 20, 6), [(2.5, 2.5), (27.5, 2.5)])
    segments = _extract_edge_segments(text)
    assert segments.max_error_mm > 0
    ring = outer_edge_rings(segments)[0]
    pf = MeshPathfinder.from_board(text)
    pf.edge_clearance = ec
    assert pf.outline_margin == segments.max_error_mm

    route = pf.route(*pf.pads)

    assert route is not None and route.segments
    _assert_on_board(route, ring, ec + segments.max_error_mm)
    radius = pf.rules.via_diameter / 2
    # Inside the bounding box, but in the area the corner arc removes.
    assert not pf._via_allowed_at((0.5, 0.5), 1, radius, (0, 1), {})


@pytest.mark.parametrize("ec", [0.0, 0.3])
def test_via_sites_stay_in_the_board_and_off_its_edge(ec):
    pf = MeshPathfinder([(float(x), float(y)) for x, y in _L], [], DesignRules())
    pf.edge_clearance = ec
    radius = pf.rules.via_diameter / 2
    need = radius + ec

    def allowed(site):
        return pf._via_allowed_at(site, 1, radius, (0, 1), {})

    assert not allowed((20.0, 10.0)), "via in the notch"
    assert not allowed((10.0 - need + 0.05, 10.0)), "via too close to the notch edge"
    assert not allowed((need - 0.05, 10.0)), "via too close to the left edge"
    assert allowed((10.0 - need - 0.05, 10.0))
    assert allowed((5.0, 25.0))


def test_via_injection_on_a_concave_board_keeps_its_vias_on_board():
    # An L with 30 mm arms; a foreign wall of F.Cu pads spans the lower one,
    # so the net has to dip to B.Cu.
    ring = [(0.0, 0.0), (30.0, 0.0), (30.0, 40.0), (60.0, 40.0), (60.0, 60.0), (0.0, 60.0)]
    wall = [_pad(0.5 + i, 18.0, net=2, ref=f"W{i}") for i in range(30)]
    start, end = _pad(5, 6), _pad(50, 50, ref="R2")
    pf = MeshPathfinder(ring, [start, end, *wall], DesignRules())
    pf.edge_clearance = 0.3

    routes, _ = pf.route_netset([("k", start, end, None)])

    assert routes["k"].vias
    _assert_on_board(routes["k"], ring, 0.3)


@pytest.mark.parametrize(
    ("edges", "pour"),
    [
        pytest.param(_lines(_L), [(5, 10), (20, 25), (5, 25)], id="edge-across-notch"),
        pytest.param(_lines(_L), [(8, 8), (25, 8), (25, 15), (8, 15)], id="into-notch"),
        pytest.param(_rounded_rect(30, 20, 6), [(0, 0), (8, 0), (8, 8), (0, 8)], id="past-corner"),
    ],
)
def test_pour_leaving_the_outline_does_not_break_the_mesh(edges, pour):
    ring = outer_edge_rings(_extract_edge_segments(_pcb(edges, [])))[0]
    board = Polygon(ring)
    pf = MeshPathfinder.from_board(_pcb(edges, [(5.0, 18.0), (9.0, 14.0)]), pours=[pour])

    assert pf._pour_holes() == []
    mesh = pf.build()

    assert mesh.triangles
    for tri in mesh.triangles:
        assert Polygon([mesh.vertices[i] for i in tri]).difference(board).area < 1e-9


@pytest.mark.parametrize(
    ("edges", "message"),
    [
        pytest.param(_lines(_L, closed=False), "not closed", id="unclosed"),
        pytest.param("", "no Edge.Cuts", id="empty"),
        pytest.param(
            # Open outer outline around a closed hole: the hole is not the board.
            _lines(_L, closed=False) + _lines([(2, 24), (4, 24), (4, 26), (2, 26)]),
            "not closed",
            id="unclosed-with-hole",
        ),
    ],
)
def test_from_board_names_the_outline_problem(edges, message):
    with pytest.raises(ValueError, match=f"Board outline: .*{message}"):
        MeshPathfinder.from_board(_pcb(edges, _L_PADS))


def test_core_refuses_an_unclosed_outline_instead_of_using_the_bbox(tmp_path):
    router = _core(tmp_path, _pcb(_lines(_L, closed=False), _L_PADS))
    with pytest.raises(ValueError, match="Mesh route engine.*not closed"):
        router._ensure_mesh_pathfinder()


def test_panel_keeps_every_board_and_never_crosses_the_gap(tmp_path):
    left = [(0, 0), (20, 0), (20, 20), (0, 20)]
    right = [(25, 0), (40, 0), (40, 20), (25, 20)]
    pads = [(3.0, 10.0), (15.0, 10.0), (28.0, 10.0), (37.0, 10.0)]
    pf = _core(tmp_path, _pcb(_lines(left) + _lines(right), pads))._ensure_mesh_pathfinder()
    a, b, c, d = pf.pads

    _assert_on_board(pf.route(a, b), left, 0.0)
    _assert_on_board(pf.route(c, d), right, 0.0)
    assert pf.route(b, c) is None


def test_rectangular_outline_is_triangulated_as_before():
    # Scrambled direction and a split side: still the canonical four corners.
    ring = [(30, 20), (30, 0), (12, 0), (0, 0), (0, 20)]
    assert outer_edge_rings(_extract_edge_segments(_pcb(_lines(ring), []))) == [
        [(0.0, 0.0), (30.0, 0.0), (30.0, 20.0), (0.0, 20.0)]
    ]
