"""Pours-as-obstacles for mesh-router P2 (#4269).

P1 modeled pad keep-outs only; P2 adds filled-copper pour polygons BOTH as
poly2tri mesh holes (so corridors route around them) and as obstacle-model
polygons (so the 45-fit declines any leg entering a pour, or -- Issue #11954 --
passing closer than the clearance to it).  These tests prove the
segment-vs-polygon clearance predicate and that a net whose pour-blind P1
corridor cut straight through a pour now routes cleanly around it.  Issue
#11970 applies the same requirement to via bodies.
"""

from __future__ import annotations

import pytest
from shapely.geometry import LineString, Point, Polygon

from kicad_tools.router.clearance_kernel import CLEARANCE_EPSILON_MM
from kicad_tools.router.layers import Layer
from kicad_tools.router.mesh.geometry import point_in_polygon, segments_intersect
from kicad_tools.router.mesh.navmesh import NavMesh
from kicad_tools.router.mesh.obstacles import ObstacleModel
from kicad_tools.router.mesh.pathfinder import MeshPathfinder
from kicad_tools.router.primitives import Pad
from kicad_tools.router.rules import DesignRules, NetClassRouting

pytestmark = pytest.mark.requires_router_cpp

# A pour occupying the middle band of a 40x40 board, leaving open space above
# and below.  A horizontal net at y=20 crosses it head-on.
_POUR = [(15.0, 17.0), (25.0, 17.0), (25.0, 23.0), (15.0, 23.0)]
_OUTLINE = [(0.0, 0.0), (40.0, 0.0), (40.0, 40.0), (0.0, 40.0)]


def _pad(x: float, y: float, ref: str) -> Pad:
    return Pad(
        x=x, y=y, width=1.0, height=1.0, net=1, net_name="SIG", layer=Layer.F_CU, ref=ref, pin="1"
    )


def _segment_enters_polygon(
    p1: tuple[float, float], p2: tuple[float, float], poly: list[tuple[float, float]]
) -> bool:
    """True if segment ``p1-p2`` intersects (or lies within) polygon ``poly``.

    Local test-only helper: standalone check that emitted copper clears the
    pour, independent of whatever clearance predicate ``ObstacleModel``/
    ``MeshPathfinder`` use internally (formerly
    ``geometry.segment_intersects_polygon``, retired as production-dead by
    #5685 once Epic #5509 Phase 3e moved ``is_clear`` onto the shared
    clearance kernel).
    """
    n = len(poly)
    if n < 3:
        return False
    if point_in_polygon(p1, poly) or point_in_polygon(p2, poly):
        return True
    return any(segments_intersect(p1, p2, poly[i], poly[(i + 1) % n]) for i in range(n))


def _route_crosses_pour(route) -> bool:
    return any(_segment_enters_polygon((s.x1, s.y1), (s.x2, s.y2), _POUR) for s in route.segments)


def test_obstacle_model_rejects_leg_entering_pour() -> None:
    model = ObstacleModel(_OUTLINE, [], pours=[_POUR])
    assert not model.is_clear((10.0, 20.0), (30.0, 20.0))  # crosses pour -> not clear
    assert model.is_clear((10.0, 30.0), (30.0, 30.0))  # above pour -> clear


def test_obstacle_model_backward_compatible_without_pours() -> None:
    # P1 call site: ObstacleModel(outline, keepouts) with no pours is unchanged.
    model = ObstacleModel(_OUTLINE, [])
    assert model.is_clear((10.0, 20.0), (30.0, 20.0))  # no pour -> the leg is clear


def test_pour_blind_p1_path_crosses_but_p2_routes_around() -> None:
    rules = DesignRules()
    a, b = _pad(5.0, 20.0, "R1"), _pad(35.0, 20.0, "R2")

    # P1 behaviour (no pour modeling): the straight corridor cuts through the
    # pour -- a short to the pour net.
    p1 = MeshPathfinder(_OUTLINE, [a, b], rules)
    p1_route = p1.route(a, b)
    assert p1_route is not None and p1_route.segments
    assert _route_crosses_pour(p1_route), "precondition: the pour-blind path shorts through"

    # P2 behaviour (pour modeled): the net still routes, but the emitted copper
    # detours around the pour and no segment enters it.
    p2 = MeshPathfinder(_OUTLINE, [a, b], rules, pours=[_POUR])
    p2_route = p2.route(a, b)
    assert p2_route is not None and p2_route.segments, "the pour-crossing net must still route"
    assert not _route_crosses_pour(p2_route), "P2 copper must clear the pour"
    # And it actually connects the two pads.
    assert p2_route.segments[0].x1 == a.x and p2_route.segments[0].y1 == a.y
    assert p2_route.segments[-1].x2 == b.x and p2_route.segments[-1].y2 == b.y


def test_pour_is_a_mesh_hole() -> None:
    # The pour enters the static triangulation as a hole: the navmesh has no
    # triangle whose centroid falls inside the pour interior.
    a, b = _pad(5.0, 20.0, "R1"), _pad(35.0, 20.0, "R2")
    pf = MeshPathfinder(_OUTLINE, [a, b], DesignRules(), pours=[_POUR])
    nm = pf.build()
    assert nm.triangles
    for cx, cy in nm._centroids:
        inside = 15.0 < cx < 25.0 and 17.0 < cy < 23.0
        assert not inside, "no triangle centroid may fall inside the pour hole"


# -- Issue #11954: raw pour outlines need the trace width and clearance --------

_HALF = 0.125
_CLEARANCE = 0.20
_RULES = DesignRules(trace_width=2 * _HALF, trace_clearance=_CLEARANCE)

_SMALL_OUTLINE = [(0.0, 0.0), (30.0, 0.0), (30.0, 20.0), (0.0, 20.0)]
# Ends at y = 5.0 and sits 0.1 mm off the board edge, so it gets no mesh hole.
_EDGE_POUR = [(10.0, 0.1), (20.0, 0.1), (20.0, 5.0), (10.0, 5.0)]


def _min_copper_gap(route, pour: list[tuple[float, float]]) -> float:
    """Smallest segment-copper-to-pour gap, measured independently with shapely."""
    area = Polygon(pour)
    return min(
        LineString([(s.x1, s.y1), (s.x2, s.y2)]).distance(area) - s.width / 2
        for s in route.segments
    )


def _pair(ax: float, ay: float, bx: float, by: float) -> tuple[Pad, Pad]:
    return _pad(ax, ay, "R1"), _pad(bx, by, "R2")


@pytest.mark.parametrize(("offset", "clear"), [(0.10, False), (0.30, False), (0.33, True)])
def test_pour_leg_keeps_half_width_plus_clearance(offset: float, clear: bool) -> None:
    model = ObstacleModel(_SMALL_OUTLINE, [], pours=[_EDGE_POUR], half=_HALF, clearance=_CLEARANCE)
    assert model.is_clear((5.0, 5.0 + offset), (25.0, 5.0 + offset)) is clear


def test_capsule_keeps_touch_semantics() -> None:
    # Pre-inflated committed copper takes no second clearance term.
    model = ObstacleModel(
        _SMALL_OUTLINE, [], capsules=[_EDGE_POUR], half=_HALF, clearance=_CLEARANCE
    )
    assert not model.is_clear((5.0, 5.0), (25.0, 5.0))  # exact contact
    assert model.is_clear((5.0, 5.001), (25.0, 5.001))


def test_edge_adjacent_pour_without_mesh_hole_is_never_violated() -> None:
    a, b = _pair(5.0, 5.30, 25.0, 5.30)
    pf = MeshPathfinder(_SMALL_OUTLINE, [a, b], _RULES, pours=[_EDGE_POUR])
    assert pf._pour_holes() == [], "precondition: only the leg validator guards this pour"

    route = pf.route(a, b)
    if route is not None:
        assert _min_copper_gap(route, _EDGE_POUR) >= _CLEARANCE - CLEARANCE_EPSILON_MM


def test_legal_straight_route_alongside_pour_is_kept() -> None:
    a, b = _pair(5.0, 5.33, 25.0, 5.33)
    route = MeshPathfinder(_SMALL_OUTLINE, [a, b], _RULES, pours=[_EDGE_POUR]).route(a, b)
    assert route is not None
    assert len(route.segments) == 1
    assert _min_copper_gap(route, _EDGE_POUR) == pytest.approx(0.205)


def test_detour_around_interior_pour_meets_clearance() -> None:
    a, b = _pair(5.0, 20.0, 35.0, 20.0)
    rules = DesignRules()
    route = MeshPathfinder(_OUTLINE, [a, b], rules, pours=[_POUR]).route(a, b)
    assert route is not None
    assert (route.segments[0].x1, route.segments[0].y1) == (a.x, a.y)
    assert (route.segments[-1].x2, route.segments[-1].y2) == (b.x, b.y)
    assert _min_copper_gap(route, _POUR) >= rules.trace_clearance - CLEARANCE_EPSILON_MM


def test_close_pours_share_one_hole_and_still_route() -> None:
    # 0.3 mm apart: less than two agent radii, so their offset holes overlap.
    left = [(15.0, 17.0), (19.85, 17.0), (19.85, 23.0), (15.0, 23.0)]
    right = [(20.15, 17.0), (25.0, 17.0), (25.0, 23.0), (20.15, 23.0)]
    a, b = _pair(5.0, 20.0, 35.0, 20.0)
    rules = DesignRules()
    pf = MeshPathfinder(_OUTLINE, [a, b], rules, pours=[left, right])
    assert len(pf._pour_holes()) == 1
    route = pf.route(a, b)
    assert route is not None
    for pour in (left, right):
        assert _min_copper_gap(route, pour) >= rules.trace_clearance - CLEARANCE_EPSILON_MM


def test_hole_offset_never_swallows_a_pad_centre() -> None:
    # The pad centre is inside the mitred corner but outside the radial growth.
    a, b = _pair(14.72, 16.72, 35.0, 16.72)
    pf = MeshPathfinder(_OUTLINE, [a, b], DesignRules(), pours=[_POUR])
    (hole,) = pf._pour_holes()
    assert not point_in_polygon((a.x, a.y), hole)


def test_layered_fallback_measures_pours_on_every_layer(monkeypatch) -> None:
    a, b = _pair(5.0, 12.0, 25.0, 12.0)
    pf = MeshPathfinder(_SMALL_OUTLINE, [a, b], _RULES, pours=[_EDGE_POUR])
    models: dict[int, ObstacleModel] = {}

    def capture(navmesh, corridor, start, end, net, trace_w, obstacles_by_layer, committed):
        models.update(obstacles_by_layer)

    monkeypatch.setattr(pf, "_build_multilayer_route", capture)
    pf._route_via_injection(a, b, None, {}, present_cost_factor=0.0)

    assert len(models) >= 2
    for model in models.values():
        assert not model.is_clear((5.0, 5.30), (25.0, 5.30))
        assert model.is_clear((5.0, 5.33), (25.0, 5.33))


@pytest.mark.parametrize(("pitch", "routed"), [(0.451, 2), (0.450, 1)])
def test_parallel_lane_pitch_against_committed_copper(pitch: float, routed: int) -> None:
    pads = [
        Pad(
            x=x, y=y, width=0.2, height=0.2, net=net, net_name=f"N{net}",
            layer=Layer.F_CU, ref=f"R{net}", pin=pin,
        )
        for net, y in ((1, 10.0), (2, 10.0 + pitch))
        for pin, x in (("1", 5.0), ("2", 25.0))
    ]  # fmt: skip
    pf = MeshPathfinder(_SMALL_OUTLINE, pads, _RULES)
    conns = [((n, 0), pads[2 * n - 2], pads[2 * n - 1], None) for n in (1, 2)]
    routes, stats = pf.route_netset(conns)
    assert stats.routed == routed


# -- Issue #11970: via bodies need the same clearance from raw pour outlines ----

# Far enough from every side of the board to get a mesh hole.
_INNER_POUR = [(10.0, 5.0), (20.0, 5.0), (20.0, 10.0), (10.0, 10.0)]
# Via body radius plus the default clearance.
_VIA_REACH = _RULES.via_diameter / 2 + _CLEARANCE


def _layer_pad(x: float, y: float, net: int, layer: Layer, height: float = 1.0) -> Pad:
    return Pad(
        x=x, y=y, width=1.0, height=height, net=net, net_name=f"N{net}",
        layer=layer, ref=f"P{net}-{x}", pin="1",
    )  # fmt: skip


def _min_via_gap(route, pour: list[tuple[float, float]]) -> float:
    """Smallest via-body-to-pour gap, measured independently with shapely."""
    area = Polygon(pour)
    return min(Point(v.x, v.y).distance(area) - v.diameter / 2 for v in route.vias)


@pytest.mark.parametrize(
    ("pour", "site", "allowed"),
    [
        # Interior pour, measured off its top side (y = 10).
        (_INNER_POUR, (15.0, 7.5), False),  # inside
        (_INNER_POUR, (15.0, 10.0), False),  # on the outline
        (_INNER_POUR, (15.0, 10.2), False),  # body overlaps
        (_INNER_POUR, (15.0, 10.0 + _VIA_REACH - 0.15), False),  # 0.05 mm gap
        (_INNER_POUR, (15.0, 10.0 + _VIA_REACH), True),  # exactly at clearance
        (_INNER_POUR, (15.0, 11.0), True),
        # Off a corner the distance is radial, not the bounding box's.
        (_INNER_POUR, (20.3, 10.3), False),
        (_INNER_POUR, (20.4, 10.4), True),
        # Edge-adjacent pour (no mesh hole), top side at y = 5.
        (_EDGE_POUR, (15.0, 2.5), False),
        (_EDGE_POUR, (15.0, 5.0), False),
        (_EDGE_POUR, (15.0, 5.2), False),
        (_EDGE_POUR, (15.0, 5.0 + _VIA_REACH - 0.15), False),
        (_EDGE_POUR, (15.0, 5.0 + _VIA_REACH), True),
        (_EDGE_POUR, (15.0, 6.0), True),
    ],
)
def test_via_keeps_clearance_from_pour(
    pour: list[tuple[float, float]], site: tuple[float, float], allowed: bool
) -> None:
    pf = MeshPathfinder(_SMALL_OUTLINE, [], _RULES, pours=[pour])
    assert bool(pf._pour_holes()) is (pour is _INNER_POUR), "precondition: hole / no hole"
    assert pf._via_allowed_at(site, 1, _VIA_REACH, (0, 1), {}) is allowed
    # Without pours the same site is free.
    bare = MeshPathfinder(_SMALL_OUTLINE, [], _RULES)
    assert bare._via_allowed_at(site, 1, _VIA_REACH, (0, 1), {}) is True


@pytest.mark.parametrize(
    ("floors", "net_class"),
    [
        ({}, NetClassRouting(name="HV", priority=1, clearance=0.5)),
        ({1: 0.5}, None),
    ],
    ids=["net-class", "authored-floor"],
)
def test_via_uses_the_routed_nets_clearance(monkeypatch, floors, net_class) -> None:
    rules = DesignRules(net_clearance_floors=floors)
    a = _layer_pad(3.0, 15.0, 1, Layer.F_CU)
    b = _layer_pad(27.0, 15.0, 1, Layer.B_CU)
    pf = MeshPathfinder(_SMALL_OUTLINE, [a, b], rules, pours=[_EDGE_POUR])
    gates = []

    def capture(*args, **kwargs):
        gates.append(args[7])  # ``via_allowed``

    monkeypatch.setattr(NavMesh, "astar_layered", capture)
    pf._route_via_injection(a, b, net_class, {}, present_cost_factor=0.0)

    (via_allowed,) = gates
    body = rules.via_diameter / 2
    assert not via_allowed((15.0, 5.0 + body + 0.4), 0, 1)
    assert via_allowed((15.0, 5.0 + body + 0.5), 0, 1)


def _slot_fixture(height: float):
    """A layer change forced into a slot of ``height`` mm between two pours.

    The other-net walls block B.Cu at x = 10 and F.Cu at x = 20, so the F.Cu ->
    B.Cu via has to sit between them, where only the slot is free of pour.
    """
    lo, hi = 10.0 - height / 2, 10.0 + height / 2
    pours = [
        [(11.0, 1.0), (19.0, 1.0), (19.0, lo), (11.0, lo)],
        [(11.0, hi), (19.0, hi), (19.0, 19.0), (11.0, 19.0)],
    ]
    pads = [
        _layer_pad(3.0, 10.0, 1, Layer.F_CU),
        _layer_pad(27.0, 10.0, 1, Layer.B_CU),
        _layer_pad(10.0, 10.0, 2, Layer.B_CU, height=19.6),
        _layer_pad(20.0, 10.0, 3, Layer.F_CU, height=19.6),
    ]
    return pads, pours


def _edge_via_fixture():
    """A layer change whose cheapest site sits 0.15 mm off a hole-less pour."""
    pads = [_layer_pad(5.5, 16.5, 1, Layer.F_CU), _layer_pad(24.0, 13.0, 1, Layer.B_CU)]
    return pads, [[(5.0, 0.1), (12.5, 0.1), (12.5, 6.0), (5.0, 6.0)]]


@pytest.mark.parametrize(
    ("fixture", "holes", "routed"),
    [
        (_edge_via_fixture(), False, True),
        (_slot_fixture(1.2), True, True),  # room for the via
        (_slot_fixture(0.9), True, False),  # room for the trace only
    ],
    ids=["edge-pour", "wide-slot", "narrow-slot"],
)
def test_layer_change_near_pour_never_violates(fixture, holes: bool, routed: bool) -> None:
    pads, pours = fixture
    pf = MeshPathfinder(_SMALL_OUTLINE, pads, _RULES, pours=pours)
    assert bool(pf._pour_holes()) is holes

    result = pf._route_via_injection(pads[0], pads[1], None, {}, present_cost_factor=0.0)

    if not routed:
        assert result is None
        return
    assert result is not None
    route = result[0]
    assert route.vias
    for pour in pours:
        assert _min_via_gap(route, pour) >= _CLEARANCE - CLEARANCE_EPSILON_MM
