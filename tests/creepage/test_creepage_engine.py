"""Engine unit tests for the HV creepage/clearance audit (Issue #4327).

Covers:

* the pure surface-path geometry (``surface_path_length``): creepage ==
  clearance with no intervening slot; creepage > clearance (by the detour
  length) when a slot lies on the straight path; a mounting-hole cutout that
  is NOT between the pair does not lengthen the path; multiple slots in
  series.
* the board-level census (``compute_creepage_census``): a slot between the HV
  net and a neighbor yields creepage > clearance; the same board without the
  slot yields creepage == clearance; a board with no HV nets yields an empty
  census.
* HV net selection via a net-class map with a name-pattern fallback.
"""

from __future__ import annotations

import math

import pytest

from kicad_tools._shapely import has_shapely
from kicad_tools.creepage.engine import (
    BOARD_EDGE_LABEL,
    compute_creepage_census,
    is_mains_suspect_name,
    mains_suspect_nets,
    resolve_hv_nets,
    surface_path_length,
)

from .fixtures import (
    board_mains_named_source,
    board_net0_island_source,
    board_net0_npth_source,
    board_no_hv_source,
    board_open_outline_source,
    board_routed_edge_source,
    board_same_footprint_attach_residual_source,
    board_same_footprint_fail_source,
    board_same_footprint_hides_board_source,
    board_same_footprint_only_source,
    board_samefp_with_island_source,
    board_source,
)

pytestmark = pytest.mark.skipif(not has_shapely(), reason="creepage requires shapely")


# ---------------------------------------------------------------------------
# Pure geometry: surface_path_length
# ---------------------------------------------------------------------------


def _box(x0, y0, x1, y1):
    from shapely.geometry import box

    return box(x0, y0, x1, y1)


def test_no_obstacle_creepage_equals_clearance():
    a = _box(0.0, -0.5, 1.0, 0.5)
    b = _box(9.0, -0.5, 10.0, 0.5)
    clearance, creepage = surface_path_length(a, b, obstacles=[])
    assert clearance == pytest.approx(8.0, abs=1e-6)
    assert creepage == pytest.approx(clearance, abs=1e-9)


def test_slot_on_path_lengthens_creepage():
    # Thin copper centered on y=0 so nearest points are (0,0) and (10,0).
    a = _box(-1.0, -1e-3, 0.0, 1e-3)
    b = _box(10.0, -1e-3, 11.0, 1e-3)
    slot = _box(4.9, -3.0, 5.1, 3.0)  # tall bar straddling the straight path

    clearance, creepage = surface_path_length(a, b, obstacles=[slot], dimension_x_mm=0)
    assert clearance == pytest.approx(10.0, abs=1e-3)
    # Detour: (0,0)->(4.9,3)->(5.1,3)->(10,0) (or the symmetric bottom route).
    expected = 2 * math.hypot(4.9, 3.0) + 0.2
    assert creepage > clearance
    assert creepage == pytest.approx(expected, abs=0.05)


def test_rounded_slot_visibility_reuses_obstacle_interiors(monkeypatch):
    from shapely.geometry import LineString
    from shapely.geometry.base import BaseGeometry

    a = _box(-1.5, -0.2, -1.0, 0.2)
    b = _box(1.0, -0.2, 1.5, 0.2)
    slot = LineString([(0, -1), (0, 1)]).buffer(0.5, quad_segs=16)
    calls = 0
    buffer = BaseGeometry.buffer

    def counted_buffer(self, *args, **kwargs):
        nonlocal calls
        calls += 1
        return buffer(self, *args, **kwargs)

    monkeypatch.setattr(BaseGeometry, "buffer", counted_buffer)
    clearance, creepage = surface_path_length(a, b, [slot], dimension_x_mm=0)
    assert clearance == pytest.approx(2.0)
    # Reference result from the original scalar, positive-length edge test.
    assert creepage == pytest.approx(3.4333759396433754, abs=1e-9)
    assert calls <= 2  # nearest segment and graph construction


def test_census_slot_graph_reused_with_independent_source_and_sink_edges(monkeypatch):
    from kicad_tools.creepage import engine

    slot = _box(-0.2, -1, 0.2, 1)
    cutouts = engine._CensusCutouts([slot])
    build = engine._slot_visibility
    builds = []

    def counted(obstacles):
        builds.append(len(obstacles))
        return build(obstacles)

    left = _box(-3, -0.2, -2.8, 0.2)
    right = _box(2.8, -0.2, 3, 0.2)
    lower = _box(2.8, -0.7, 3, -0.6)
    expected = [surface_path_length(left, pad, [slot], _bridged=True) for pad in (right, lower)]
    monkeypatch.setattr(engine, "_slot_visibility", counted)
    actual = [surface_path_length(left, pad, cutouts, _bridged=True) for pad in (right, lower)]
    assert actual == expected
    assert builds == [1]


def _reference_seed(geom, segments, node, interiors):
    """Scalar endpoint search used before the batched implementation (#10818)."""
    import numpy as np
    from shapely.geometry import Point

    from kicad_tools.creepage import engine

    if geom.distance(Point(node)) <= 0.0:
        return 0.0
    if len(segments) == 0:
        return math.inf
    feet = engine._feet_on_segments(node[None, :], segments)[0]
    starts = np.concatenate([feet, segments[:, 0, :], segments[:, 1, :]])
    lengths = np.hypot(starts[:, 0] - node[0], starts[:, 1] - node[1])
    return engine._first_admissible(
        lengths, starts, np.broadcast_to(node, starts.shape), interiors, math.inf
    )


def test_batched_seeds_match_scalar_for_random_shapes_and_slots(monkeypatch):
    import numpy as np
    from shapely.geometry import GeometryCollection, LineString, MultiPolygon, Point, Polygon

    from kicad_tools.creepage import engine

    # Exercise multiple chunks and progressive candidate batches on these small fixtures.
    monkeypatch.setattr(engine, "_SEED_BATCH_CANDIDATES", 32)
    rng = np.random.default_rng(10818)
    for _ in range(12):
        x, y = rng.uniform(-2, 2, size=2)
        slot = LineString([(x, -1), (y, 1)]).buffer(0.5, quad_segs=8)
        interiors = engine._obstacle_interiors([slot, _box(3, -3, 4, -2)])
        nodes = np.vstack([np.asarray(slot.exterior.coords)[:-1], rng.uniform(-5, 5, size=(12, 2))])
        shapes = [
            Point(x - 2, y),
            LineString([(x - 3, y), (x, y + 1)]),
            MultiPolygon([_box(-5, -4, -4, -3), _box(x, y, x + 1, y + 1)]),
            Polygon([(-5, -5), (-5, 5), (5, 5), (5, -5)], [list(slot.exterior.coords)]),
            GeometryCollection(),
        ]
        for geom in shapes:
            segments = engine._boundary_segments(geom)
            expected = [_reference_seed(geom, segments, node, interiors) for node in nodes]
            actual = engine._seed_lengths(geom, segments, nodes, interiors)
            assert actual.tobytes() == np.asarray(expected, dtype=float).tobytes()


def test_detour_batches_seed_visibility_on_a_warm_slot(monkeypatch):
    import shapely
    from shapely.geometry import LineString

    from kicad_tools.creepage import engine

    slot = LineString([(0, -1), (0, 1)]).buffer(0.5, quad_segs=16)
    cutouts = engine._CensusCutouts([slot])
    vertex_count = len(cutouts.visibility.vertices)
    intersects = shapely.intersects
    calls = 0

    def counted(*args, **kwargs):
        nonlocal calls
        calls += 1
        return intersects(*args, **kwargs)

    monkeypatch.setattr(shapely, "intersects", counted)
    a, b = _box(-1.5, -0.2, -1.0, 0.2), _box(1.0, -0.2, 1.5, 0.2)
    assert engine._shortest_detour(a, b, cutouts) == pytest.approx(3.4333759396433754, abs=1e-9)
    assert calls < vertex_count  # The scalar seeder called intersects once per vertex per end.


def test_seed_boundary_contact_and_occlusion():
    import numpy as np
    from shapely.geometry import Point, Polygon

    from kicad_tools.creepage import engine

    shape = _box(-2, -1, -1, 1)
    nodes = np.asarray([(-1.5, 0), (-1, 1), (0, 0), (2, 0)], dtype=float)
    barrier = _box(-0.5, -2, 0.5, 2)
    segments = engine._boundary_segments(shape)
    expected = [0.0, 0.0, math.inf, math.inf]
    assert engine._seed_lengths(shape, segments, nodes, [barrier]).tolist() == expected
    assert engine._seed_lengths(shape, segments[:0], nodes, []).tolist() == expected
    assert engine._seed_lengths(shape, segments, nodes[:0], []).size == 0

    # A single point of contact with the shrunk interior blocks an endpoint seed.
    point = Point(-1, 0)
    tangent = Polygon([(0, 0), (1, 1), (-1, 1)])
    tangent_seed = engine._seed_lengths(
        point, engine._boundary_segments(point), np.array([[1.0, 0.0]]), [tangent]
    )
    assert tangent_seed[0] == math.inf


def test_offset_cutout_not_between_pair_does_not_lengthen():
    # A mounting-hole cutout well above the straight path must not detour it.
    a = _box(0.0, -0.5, 1.0, 0.5)
    b = _box(9.0, -0.5, 10.0, 0.5)
    hole = _box(4.5, 5.0, 5.5, 6.0)  # entirely off the y~0 straight line

    clearance, creepage = surface_path_length(a, b, obstacles=[hole])
    assert creepage == pytest.approx(clearance, abs=1e-9)


def test_multiple_slots_in_series_sum_detours():
    a = _box(-1.0, -1e-3, 0.0, 1e-3)
    b = _box(20.0, -1e-3, 21.0, 1e-3)
    slot1 = _box(4.9, -3.0, 5.1, 3.0)
    slot2 = _box(14.9, -3.0, 15.1, 3.0)

    clearance, creepage = surface_path_length(a, b, obstacles=[slot1, slot2], dimension_x_mm=0)
    assert clearance == pytest.approx(20.0, abs=1e-3)
    # Two slots each force a detour up to y=3 and back -- creepage exceeds the
    # single-slot detour and, of course, the straight clearance.
    assert creepage > clearance + 1.0


def _pads():
    return _box(-1.0, -1.0, 1.0, 0.2), _box(-1.0, 2.2, 1.0, 3.0)


def test_detour_not_pinned_to_nearest_point_pair():
    # Wide (1.2 mm along the path) slot: not bridged at X=1.0.  The shortest
    # path leaves the pads at their corners, not at the straight nearest pair.
    a, b = _pads()
    slot = _box(-3.0, 0.6, 3.0, 1.8)
    expected = 2 * math.hypot(2.0, 0.4) + 1.2
    _, creepage = surface_path_length(a, b, obstacles=[slot], dimension_x_mm=0.0)
    assert creepage == pytest.approx(expected, abs=1e-3)
    # The X opening rounds the sharp slot corners (radius X/2), which can only
    # shorten the path: conservative, never overstated.
    _, bridged = surface_path_length(a, b, obstacles=[slot], dimension_x_mm=1.0)
    assert 2.2 + 1.0 < bridged <= expected + 1e-3


def test_narrow_slot_unbridged_follows_detour_and_bridged_is_clearance():
    a, b = _pads()
    slot = _box(-3.0, 1.0, 3.0, 1.4)  # 0.4 mm along the path
    clearance, c0 = surface_path_length(a, b, obstacles=[slot], dimension_x_mm=0)
    assert c0 == pytest.approx(2 * math.hypot(2.0, 0.8) + 0.4, abs=1e-3)
    _, c1 = surface_path_length(a, b, obstacles=[slot], dimension_x_mm=1.0)
    assert clearance == pytest.approx(2.0, abs=1e-9)
    assert c1 == pytest.approx(clearance, abs=1e-9)


def test_dimension_x_boundary():
    a, b = _pads()
    # Exactly X wide along the path: a groove, not bridged.
    _, exact = surface_path_length(a, b, obstacles=[_box(-3.0, 0.7, 3.0, 1.7)], dimension_x_mm=1.0)
    assert exact > 2.0 + 0.1
    _, under = surface_path_length(a, b, obstacles=[_box(-3.0, 0.7, 3.0, 1.69)], dimension_x_mm=1.0)
    assert under == pytest.approx(2.0, abs=1e-9)


def test_narrow_then_wide_slots_only_wide_detours():
    a, b = _pads()
    narrow = _box(-3.0, 0.4, 3.0, 0.6)
    wide = _box(-3.0, 0.8, 3.0, 2.0)
    _, both = surface_path_length(a, b, obstacles=[narrow, wide], dimension_x_mm=1.0)
    _, only_wide = surface_path_length(a, b, obstacles=[wide], dimension_x_mm=1.0)
    assert both == pytest.approx(only_wide, abs=1e-3)
    assert both > 2.0 + 0.5


def test_multipolygon_source_and_multilinestring_target():
    from shapely.geometry import MultiLineString, MultiPolygon

    a1, b = _pads()
    src = MultiPolygon([a1, _box(-20.0, -1.0, -19.0, 0.2)])
    slot = _box(-3.0, 0.6, 3.0, 1.8)
    expected = 2 * math.hypot(2.0, 0.4) + 1.2
    _, c = surface_path_length(src, b, obstacles=[slot], dimension_x_mm=0)
    assert c == pytest.approx(expected, abs=1e-3)
    edge = MultiLineString([[(-1.0, 2.2), (1.0, 2.2)], [(-1.0, 2.2), (-1.0, 3.0)]])
    _, c = surface_path_length(a1, edge, obstacles=[slot], dimension_x_mm=0)
    assert c == pytest.approx(expected, abs=1e-3)


def _far_part_geometries():
    from shapely.geometry import MultiPolygon
    from shapely.ops import unary_union

    near = _box(-1.0, -1.0, 1.0, 0.2)  # behind the slot
    far = _box(5.0, -0.5, 6.0, 0.0)  # clear straight view of B
    multi = MultiPolygon([near, far])
    # Same pads joined by a trace: one irregular (non-convex) polygon.
    irregular = unary_union([near, far, _box(0.0, -1.0, 6.0, -0.8)])
    return multi, irregular


@pytest.mark.parametrize("which", [0, 1])
@pytest.mark.parametrize("x", [0.0, 1.0])
def test_best_path_from_non_nearest_part_is_not_overstated(which, x):
    # The shortest path is the straight drop from the far pad's corner (5, 0)
    # onto an EDGE of B -- a vertex-to-edge foot, not a vertex pair and not the
    # global nearest pair (#7058 review: was 3.091 / 3.000 mm).
    src = _far_part_geometries()[which]
    b = _box(-10.0, 2.2, 10.0, 3.0)
    slot = _box(-3.0, 0.6, 3.0, 1.8)
    _, creepage = surface_path_length(src, b, obstacles=[slot], dimension_x_mm=x)
    assert creepage == pytest.approx(2.2, abs=1e-6)


@pytest.mark.parametrize("which", [0, 1])
def test_board_edge_target_uses_edge_foot(which):
    from shapely.geometry import MultiLineString

    src = _far_part_geometries()[which]
    edge = MultiLineString([[(-10.0, 2.2), (10.0, 2.2)], [(10.0, 2.2), (10.0, -5.0)]])
    slot = _box(-3.0, 0.6, 3.0, 1.8)
    _, creepage = surface_path_length(src, edge, obstacles=[slot])
    assert creepage == pytest.approx(2.2, abs=1e-6)


def test_obstacle_vertex_seeds_onto_far_edge_foot():
    # Path must wrap a slot corner and then drop perpendicular onto a long
    # edge of B whose vertices are all far away.
    a = _box(-0.1, 0.0, 0.1, 0.2)
    b = _box(-50.0, 2.2, 50.0, 2.4)
    slot = _box(-2.0, 0.6, 2.0, 1.8)
    _, creepage = surface_path_length(a, b, obstacles=[slot], dimension_x_mm=0)
    assert creepage == pytest.approx(math.hypot(1.9, 0.4) + 1.2 + 0.4, abs=1e-6)


def test_rounded_slot_wider_than_x_is_untouched_by_bridging():
    # A router-milled 1.2 mm slot with r=0.5 (>= X/2) ends is wider than X=1.0,
    # so the dimension-X opening must leave it unchanged.
    from shapely.geometry import box

    slot = box(-3, -0.6, 3, 0.6).buffer(-0.5).buffer(0.5, quad_segs=16)
    pairs = [
        (box(1, -2, 2.5, -1), box(1, 1, 2.5, 2)),
        (box(-2.5, -1.2, 2.5, -0.8), box(-2.5, 0.8, 2.5, 1.2)),
    ]
    for a, b in pairs:
        _, c0 = surface_path_length(a, b, obstacles=[slot], dimension_x_mm=0)
        _, c1 = surface_path_length(a, b, obstacles=[slot], dimension_x_mm=1.0)
        # eps (X/2 - 1e-4) and arc discretisation shave a sub-micron sliver.
        assert c1 == pytest.approx(c0, abs=2e-3)
        assert c1 <= c0 + 1e-9


def test_fully_occluded_dense_pair_is_fast():
    # A slot running past both copper ends blocks every direct line, so the
    # direct-hop search must not test every vertex/foot candidate one batch
    # at a time (quadratic; hours on a real census).
    import time

    from shapely.geometry import LineString, Polygon, box

    def pour(y0, y1, n=500):
        ring = [(-20 + 40 * i / n, y0) for i in range(n + 1)]
        ring += [(20, y1), (-20, y1)]
        return Polygon(ring)

    a, b = pour(-3.0, -2.0), pour(2.0, 3.0)
    slot = box(-30, -0.5, 30, 0.5)
    assert LineString([(0, -2), (0, 2)]).intersects(slot)
    t0 = time.perf_counter()
    _, creepage = surface_path_length(a, b, obstacles=[slot], dimension_x_mm=0)
    elapsed = time.perf_counter() - t0
    # Around the slot end: foot -> corner, across the end, corner -> foot.
    assert creepage == pytest.approx(2 * math.hypot(10.0, 1.5) + 1.0, abs=1e-6)
    assert elapsed < 5.0


def test_census_records_dimension_x(tmp_path):
    pcb = _load(tmp_path, board_source(with_slot=True))
    report = compute_creepage_census(pcb, resolve_hv_nets(pcb, "HV"), min_mm=1.0)
    assert report.dimension_x_mm == 1.0


def test_overlapping_geometries_have_zero_creepage():
    a = _box(0.0, 0.0, 5.0, 5.0)
    b = _box(4.0, 0.0, 9.0, 5.0)  # overlaps a
    clearance, creepage = surface_path_length(a, b, obstacles=[_box(2.0, 2.0, 3.0, 3.0)])
    assert clearance <= 0.0
    assert creepage == clearance


# ---------------------------------------------------------------------------
# Board-level census
# ---------------------------------------------------------------------------


def _load(tmp_path, source, name="board.kicad_pcb"):
    from kicad_tools.schema.pcb import PCB

    p = tmp_path / name
    p.write_text(source)
    return PCB.load(p)


def _hv_map():
    from kicad_tools.router.rules import net_class_map_from_dict

    return net_class_map_from_dict({"L_MAINS": {"name": "HV"}})


def _conductor_pair(report, net_b):
    for pair in report.pairs:
        if pair.kind == "conductor" and pair.net_b == net_b:
            return pair
    raise AssertionError(f"no conductor pair against {net_b!r} in census")


def test_census_no_slot_creepage_equals_clearance(tmp_path):
    pcb = _load(tmp_path, board_source(with_slot=False))
    hv = resolve_hv_nets(pcb, "HV", _hv_map())
    assert set(hv.values()) == {"L_MAINS"}

    report = compute_creepage_census(pcb, hv, min_mm=1.5)
    pair = _conductor_pair(report, "GND")
    assert pair.clearance_mm == pytest.approx(18.0, abs=1e-3)
    assert pair.creepage_mm == pytest.approx(pair.clearance_mm, abs=1e-6)


def test_census_slot_lengthens_creepage(tmp_path):
    pcb = _load(tmp_path, board_source(with_slot=True))
    hv = resolve_hv_nets(pcb, "HV", _hv_map())
    report = compute_creepage_census(pcb, hv, min_mm=1.5)

    pair = _conductor_pair(report, "GND")
    assert pair.clearance_mm == pytest.approx(18.0, abs=1e-3)
    # The milled slot forces the surface path to detour around it.
    assert pair.creepage_mm > pair.clearance_mm + 2.0
    # Clearance and creepage are genuinely distinct values.
    assert pair.creepage_mm != pytest.approx(pair.clearance_mm)


def test_census_reports_board_edge_pair(tmp_path):
    pcb = _load(tmp_path, board_source(with_slot=False))
    hv = resolve_hv_nets(pcb, "HV", _hv_map())
    report = compute_creepage_census(pcb, hv, min_mm=1.5)

    edge_pairs = [p for p in report.pairs if p.kind == "edge"]
    assert len(edge_pairs) == 1
    assert edge_pairs[0].net_b == BOARD_EDGE_LABEL
    assert edge_pairs[0].net_a == "L_MAINS"
    # L_MAINS pad edge at x=111 vs board edge at x=100 -> 11 mm to the wall.
    assert edge_pairs[0].clearance_mm == pytest.approx(9.0, abs=1.5)


def test_pass_flag_and_margin(tmp_path):
    pcb = _load(tmp_path, board_source(with_slot=False))
    hv = resolve_hv_nets(pcb, "HV", _hv_map())

    report = compute_creepage_census(pcb, hv, min_mm=1.5)
    assert report.passed  # all gaps are >> 1.5 mm
    pair = _conductor_pair(report, "GND")
    assert pair.margin_mm == pytest.approx(pair.creepage_mm - 1.5, abs=1e-6)

    strict = compute_creepage_census(pcb, hv, min_mm=100.0)
    assert not strict.passed  # 18 mm < 100 mm required
    assert not _conductor_pair(strict, "GND").passed


def test_no_hv_nets_yields_empty_census(tmp_path):
    pcb = _load(tmp_path, board_no_hv_source())
    hv = resolve_hv_nets(pcb, "HV", _hv_map())
    assert hv == {}

    report = compute_creepage_census(pcb, hv, min_mm=1.5)
    assert report.pairs == []
    assert report.hv_nets == []
    assert report.passed  # vacuously true -> exit 0


def test_name_pattern_fallback_without_map(tmp_path):
    # No map: 'GND' matches the built-in GROUND name pattern, so --net-class
    # ground selects it via classify_from_name (no new classifier).
    pcb = _load(tmp_path, board_source(with_slot=False))
    hv = resolve_hv_nets(pcb, "ground", net_class_map=None)
    assert set(hv.values()) == {"GND"}


# ---------------------------------------------------------------------------
# Mains/HV name detection + broadened HV fallback (issue #4354)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    [
        "AC_LINE",
        "AC_NEUTRAL",
        "ACLINE",
        "FUSED_LINE",
        "FUSED",
        "MAINS_L",
        "L_MAINS",
        "MAINS_IN",
        "HV_BUS",
        "HV",
        "L_LINE",
        "N_LINE",
        "LIVE",
        "NEUTRAL",
        "/AC_LINE",  # hierarchical leading slash
    ],
)
def test_is_mains_suspect_name_positive(name):
    assert is_mains_suspect_name(name) is True


@pytest.mark.parametrize(
    "name",
    [
        "GND",
        "SDA",
        "SCL",
        "USB_DP",
        "USB_DM",
        "SIG",
        "VCC",
        "ONLINE",  # 'LINE' substring, no token boundary -> must NOT match
        "REMAINS",  # 'MAINS' substring, no token boundary -> must NOT match
        # Bare LINE/HOT/PRIMARY tokens no longer match (issue #4365): they
        # over-matched benign nets and were dropped from MAINS_NAME_RE.
        "PRIMARY",
        "LINE",
        "HOT",
        "LINE_A",
        "SPI_LINE",
        "LINE_IN",
        "HOT_SWAP",
        "PRIMARY_CLK",
        "KEEP_ALIVE",  # 'LIVE' preceded by 'A', not a token boundary
        "",
        None,
    ],
)
def test_is_mains_suspect_name_negative(name):
    assert is_mains_suspect_name(name) is False


def test_mains_suspect_nets_lists_only_mains_named(tmp_path):
    pcb = _load(tmp_path, board_mains_named_source())
    # GND is excluded; the three mains nets are listed (sorted).
    assert mains_suspect_nets(pcb) == ["AC_LINE", "AC_NEUTRAL", "FUSED_LINE"]


def test_broadened_hv_fallback_classifies_mains_without_map(tmp_path):
    # The NetClass enum has no HV member, so this only works via the #4354
    # broadened mains/HV name fallback -- with NO net-class-map at all.
    pcb = _load(tmp_path, board_mains_named_source())
    hv = resolve_hv_nets(pcb, "HV", net_class_map=None)
    assert set(hv.values()) == {"AC_LINE", "AC_NEUTRAL", "FUSED_LINE"}
    assert "GND" not in set(hv.values())


def test_explicit_map_still_governs_over_fallback(tmp_path):
    # A map that classifies the mains nets as a NON-HV class must exclude them
    # from the HV group (explicit operator classification wins; the broadened
    # fallback never double-adds a mapped net).
    from kicad_tools.router.rules import net_class_map_from_dict

    pcb = _load(tmp_path, board_mains_named_source())
    generic = net_class_map_from_dict(
        {
            "AC_LINE": {"name": "Power"},
            "AC_NEUTRAL": {"name": "Power"},
            "FUSED_LINE": {"name": "Power"},
        }
    )
    hv = resolve_hv_nets(pcb, "HV", generic)
    assert hv == {}


def test_broadened_fallback_only_applies_to_hv_target(tmp_path):
    # Asking for a non-HV class must NOT pull in mains-named nets via the #4354
    # fallback (it is gated on target == "hv").
    pcb = _load(tmp_path, board_mains_named_source())
    hv = resolve_hv_nets(pcb, "power", net_class_map=None)
    assert "AC_LINE" not in set(hv.values())


# ---------------------------------------------------------------------------
# Per-net voltage model + pairwise |dV| requirement (Issue #4371)
# ---------------------------------------------------------------------------


def _std():
    from kicad_tools.creepage.standards import get_standard

    return get_standard("iec60664")


def _census_map(pcb, hv, vmap, *, edge=0.0, pd=2, mg="IIIa"):
    from kicad_tools.creepage.engine import voltage_map_from_dict

    std = _std()
    # Route through the shared parser so the census receives the interval-typed
    # map exactly as the CLI does (scalars -> degenerate intervals, #4411).
    parsed, _edge = voltage_map_from_dict(vmap)
    return compute_creepage_census(
        pcb,
        hv,
        None,
        standard="iec60664",
        standard_edition=std.edition,
        pollution_degree=pd,
        material_group=mg,
        voltage_map=parsed,
        standard_obj=std,
        edge_voltage=edge,
    )


def _both_hv_map():
    from kicad_tools.router.rules import net_class_map_from_dict

    return net_class_map_from_dict({"L_MAINS": {"name": "HV"}, "GND": {"name": "HV"}})


def test_voltage_map_from_dict_parses_nets_reserved_keys_and_edge():
    from kicad_tools.creepage.engine import VoltageInterval, voltage_map_from_dict

    voltages, edge = voltage_map_from_dict(
        {
            "/AC_LINE": 150,
            "/AC_NEUTRAL": 0,
            "_edge_voltage": 12.0,
            "_comment": "ignored documentation",
        }
    )
    # Each scalar entry becomes a degenerate interval (v, v) (#4411).
    assert voltages == {
        "/AC_LINE": VoltageInterval(150.0, 150.0),
        "/AC_NEUTRAL": VoltageInterval(0.0, 0.0),
    }
    assert all(iv.is_degenerate for iv in voltages.values())
    assert edge == 12.0


def test_voltage_map_from_dict_accepts_range_and_normalises_order():
    # A {min,max} entry becomes a closed interval; author order is irrelevant
    # (both {min,max} and {max,min} normalise to (min, max)) (#4411).
    from kicad_tools.creepage.engine import VoltageInterval, voltage_map_from_dict

    voltages, _edge = voltage_map_from_dict(
        {
            "/SRC_NEG": {"min": -170, "max": 90},
            "/SRC_NEG_REV": {"min": 90, "max": -170},  # inverted author order
            "/STATIC": 42,
        }
    )
    assert voltages["/SRC_NEG"] == VoltageInterval(-170.0, 90.0)
    assert voltages["/SRC_NEG_REV"] == VoltageInterval(-170.0, 90.0)
    # A scalar alongside ranges stays degenerate.
    assert voltages["/STATIC"] == VoltageInterval(42.0, 42.0)


@pytest.mark.parametrize(
    "bad",
    [
        {"NET": {"min": 0}},  # missing 'max'
        {"NET": {"max": 0}},  # missing 'min'
        {"NET": {"min": 0, "max": 1, "typ": 0.5}},  # extra key
        {"NET": {"min": "x", "max": 1}},  # non-numeric endpoint
        {"NET": {"min": 0, "max": True}},  # bool endpoint
        {"NET": {"min": 0, "max": float("nan")}},  # NaN endpoint
        {"_edge_voltage": {"min": 0, "max": 1}},  # edge stays scalar-only
    ],
)
def test_voltage_map_from_dict_rejects_malformed_range(bad):
    from kicad_tools.creepage.engine import voltage_map_from_dict

    with pytest.raises(ValueError):
        voltage_map_from_dict(bad)


@pytest.mark.parametrize(
    "bad",
    [
        {"NET": "not-a-number"},
        {"NET": True},  # bool is not a voltage
        {"NET": None},
        {"NET": float("nan")},
        {"_edge_voltage": "x"},
    ],
)
def test_voltage_map_from_dict_rejects_non_numeric(bad):
    from kicad_tools.creepage.engine import voltage_map_from_dict

    with pytest.raises((ValueError, TypeError)):
        voltage_map_from_dict(bad)


def test_voltage_map_from_dict_rejects_non_dict():
    from kicad_tools.creepage.engine import voltage_map_from_dict

    with pytest.raises(TypeError):
        voltage_map_from_dict([("A", 1)])


def test_load_voltage_sidecar_passes_object_through_and_rejects_non_object(tmp_path):
    """The shared sidecar read keeps the file loaders' ``ValueError`` contract (#9755)."""
    from kicad_tools.creepage.engine import load_voltage_sidecar

    good = tmp_path / "v.json"
    good.write_text('{"/AC_LINE": 150, "_comment": "doc"}')
    assert load_voltage_sidecar(good) == {"/AC_LINE": 150, "_comment": "doc"}

    bad = tmp_path / "arr.json"
    bad.write_text("[1, 2, 3]")
    with pytest.raises(ValueError, match="voltage map must be a JSON object, got list"):
        load_voltage_sidecar(bad)


def test_same_potential_pair_requires_zero_and_skips_lookup(tmp_path):
    # Two nets at equal mapped voltage -> dv == 0 -> required 0.0, trivial PASS,
    # and NO standard-table lookup (no creepage provenance attached).
    pcb = _load(tmp_path, board_source(with_slot=False))
    hv = resolve_hv_nets(pcb, "HV", _hv_map())
    report = _census_map(pcb, hv, {"L_MAINS": 90.0, "GND": 90.0})
    pair = _conductor_pair(report, "GND")
    assert pair.required_creepage_mm == 0.0
    assert pair.required_clearance_mm == 0.0
    assert pair.passed is True
    v = pair.provenance["voltage"]
    assert v["delta_v_v"] == 0.0
    assert v["same_potential"] is True
    assert "creepage" not in pair.provenance  # lookup was short-circuited


def test_cross_domain_pair_matches_flat_voltage_lookup(tmp_path):
    # V_a=150, V_b=0 -> requirement equals the flat-150V step-up row.
    pcb = _load(tmp_path, board_source(with_slot=False))
    hv = resolve_hv_nets(pcb, "HV", _hv_map())
    report = _census_map(pcb, hv, {"L_MAINS": 150.0})  # GND unmapped -> 0 V
    pair = _conductor_pair(report, "GND")
    expected, _ = _std().required_creepage(150.0, 2, "IIIa")
    assert pair.required_creepage_mm == pytest.approx(expected)
    assert pair.provenance["voltage"]["delta_v_v"] == 150.0


@pytest.mark.parametrize(
    ("voltages", "missing"),
    [
        ({"L_MAINS": 0, "GND": 0}, set()),
        ({"L_MAINS": 0}, {"GND"}),
        ({"GND": 0}, {"L_MAINS"}),
        ({}, {"L_MAINS", "GND"}),
    ],
)
def test_pair_provenance_identifies_implicit_zero(tmp_path, voltages, missing):
    pcb = _load(tmp_path, board_source(with_slot=False))
    hv = resolve_hv_nets(pcb, "HV", _hv_map())
    report = _census_map(pcb, hv, voltages, edge=5.0)
    pair = _conductor_pair(report, "GND")
    assert pair.provenance["voltage"]["same_potential"]
    assert set(pair.provenance["voltage"].get("defaulted_to_zero_v", [])) == missing
    edge = next(p for p in report.pairs if p.kind == "edge")
    assert set(edge.provenance["voltage"].get("defaulted_to_zero_v", [])) == missing & {"L_MAINS"}


def test_pair_bound_lowers_census_requirement_and_is_listed(tmp_path):
    # #8043: a device bound caps the pair dV; provenance lists unbounded dV + why.
    from kicad_tools.creepage.engine import compute_creepage_census, voltage_map_from_dict

    pcb = _load(tmp_path, board_source(with_slot=False))
    hv = resolve_hv_nets(pcb, "HV", _hv_map())
    std = _std()
    parsed, _ = voltage_map_from_dict({"L_MAINS": 150.0})

    def run(bounds):
        return compute_creepage_census(
            pcb,
            hv,
            None,
            standard="iec60664",
            standard_edition=std.edition,
            pollution_degree=2,
            material_group="IIIa",
            voltage_map=parsed,
            standard_obj=std,
            pair_bounds=bounds,
        )

    plain = _conductor_pair(run(None), "GND")
    assert "pair_bound" not in plain.provenance["voltage"]
    bounded = _conductor_pair(run({frozenset({"L_MAINS", "GND"}): (50.0, "dev rating")}), "GND")
    expected, _ = std.required_creepage(50.0, 2, "IIIa")
    assert bounded.required_creepage_mm == pytest.approx(expected)
    assert bounded.required_creepage_mm < plain.required_creepage_mm
    assert bounded.provenance["voltage"]["pair_bound"] == {
        "unbounded_delta_v_v": 150.0,
        "max_dv_v": 50.0,
        "why": "dev rating",
    }
    # A bound above the worst case changes nothing (and adds no provenance).
    big = _conductor_pair(run({frozenset({"L_MAINS", "GND"}): (500.0, "x")}), "GND")
    assert big.provenance == plain.provenance


def test_sub_50v_steps_up_to_nearest_tabulated_row(tmp_path):
    # dv=30 V steps up to the 32 V row of Table F.4 (issue #4402: the sub-50 V
    # rows are now tabulated, so a 30 V pair no longer jumps to the 50 V row).
    pcb = _load(tmp_path, board_source(with_slot=False))
    hv = resolve_hv_nets(pcb, "HV", _hv_map())
    report = _census_map(pcb, hv, {"L_MAINS": 30.0})
    pair = _conductor_pair(report, "GND")
    expected, _ = _std().required_creepage(32.0, 2, "IIIa")
    assert pair.required_creepage_mm == pytest.approx(expected)
    assert pair.provenance["creepage"]["voltage_row_used_v"] == 32.0


def test_board_edge_uses_edge_voltage_default_zero(tmp_path):
    pcb = _load(tmp_path, board_source(with_slot=False))
    hv = resolve_hv_nets(pcb, "HV", _hv_map())
    report = _census_map(pcb, hv, {"L_MAINS": 90.0})
    edge = next(p for p in report.pairs if p.kind == "edge")
    assert edge.provenance["voltage"]["delta_v_v"] == 90.0  # |90 - 0|


def test_board_edge_voltage_override(tmp_path):
    pcb = _load(tmp_path, board_source(with_slot=False))
    hv = resolve_hv_nets(pcb, "HV", _hv_map())
    report = _census_map(pcb, hv, {"L_MAINS": 90.0}, edge=90.0)
    edge = next(p for p in report.pairs if p.kind == "edge")
    assert edge.provenance["voltage"]["delta_v_v"] == 0.0  # |90 - 90|
    assert edge.required_creepage_mm == 0.0


def test_map_present_net_absent_from_copper_is_ignored(tmp_path):
    # A net named in the map but with no copper must not crash or add pairs.
    pcb = _load(tmp_path, board_source(with_slot=False))
    hv = resolve_hv_nets(pcb, "HV", _hv_map())
    report = _census_map(pcb, hv, {"L_MAINS": 150.0, "NOT_ON_BOARD": 300.0})
    assert all(p.net_a != "NOT_ON_BOARD" and p.net_b != "NOT_ON_BOARD" for p in report.pairs)


def test_hv_vs_hv_pair_formed_in_map_mode(tmp_path):
    # With BOTH nets in the HV class, map mode relaxes the HV-vs-HV skip so a
    # same-class pair at different potentials is evaluated (bank-vs-bank).
    pcb = _load(tmp_path, board_source(with_slot=False))
    hv = resolve_hv_nets(pcb, "HV", _both_hv_map())
    assert set(hv.values()) == {"L_MAINS", "GND"}
    report = _census_map(pcb, hv, {"L_MAINS": 150.0, "GND": 0.0})
    conductor = [p for p in report.pairs if p.kind == "conductor"]
    # Exactly one canonical HV-HV conductor pair (not both directions).
    assert len(conductor) == 1
    assert conductor[0].provenance["voltage"]["delta_v_v"] == 150.0


def test_hv_vs_hv_skipped_without_map(tmp_path):
    # Legacy single-voltage mode still skips HV-vs-HV pairs entirely.
    pcb = _load(tmp_path, board_source(with_slot=False))
    hv = resolve_hv_nets(pcb, "HV", _both_hv_map())
    report = compute_creepage_census(pcb, hv, min_mm=1.5)
    assert [p for p in report.pairs if p.kind == "conductor"] == []


def test_over_range_delta_v_raises_loud(tmp_path):
    from kicad_tools.creepage.standards import StandardLookupError

    pcb = _load(tmp_path, board_source(with_slot=False))
    hv = resolve_hv_nets(pcb, "HV", _hv_map())
    with pytest.raises(StandardLookupError):
        _census_map(pcb, hv, {"L_MAINS": 1_000_000.0})


def test_no_voltage_map_leaves_report_in_single_voltage_mode(tmp_path):
    pcb = _load(tmp_path, board_source(with_slot=False))
    hv = resolve_hv_nets(pcb, "HV", _hv_map())
    report = compute_creepage_census(pcb, hv, min_mm=1.5)
    assert report.voltage_map is None
    assert report.uses_voltage_map is False


# ---------------------------------------------------------------------------
# Worst-case interval ΔV (Issue #4411): swinging nodes can no longer hide the
# real pairwise stress behind a single dominant static value.
# ---------------------------------------------------------------------------


def test_swinging_node_not_reported_same_potential(tmp_path):
    # SCAP_POS(+90) vs TRK_POS[-146..+90]: the two nets share their DOMINANT
    # state (+90) so a scalar model would derive dv == 0 (a same-potential false
    # PASS).  The interval model derives the worst-case excursion:
    #   dv = max(|90 - 90|, |90 - (-146)|) = 236 V  -> a mains-class requirement.
    pcb = _load(tmp_path, board_source(with_slot=False))
    hv = resolve_hv_nets(pcb, "HV", _both_hv_map())
    report = _census_map(
        pcb,
        hv,
        {"L_MAINS": {"min": -146.0, "max": 90.0}, "GND": 90.0},
    )
    conductor = [p for p in report.pairs if p.kind == "conductor"]
    assert len(conductor) == 1
    pair = conductor[0]
    v = pair.provenance["voltage"]
    assert v["same_potential"] is False
    assert v["delta_v_v"] == pytest.approx(236.0)
    # A real, non-trivial creepage requirement is derived (NOT the 0.0 of a
    # same-potential pair).
    assert pair.required_creepage_mm is not None and pair.required_creepage_mm > 0.0
    expected, _ = _std().required_creepage(236.0, 2, "IIIa")
    assert pair.required_creepage_mm == pytest.approx(expected)


def test_worst_case_provenance_records_governing_endpoints(tmp_path):
    # The binding ΔV came from L_MAINS's low endpoint against GND's high endpoint
    # (or the symmetric assignment) -- provenance must name which endpoints won.
    pcb = _load(tmp_path, board_source(with_slot=False))
    hv = resolve_hv_nets(pcb, "HV", _both_hv_map())
    report = _census_map(
        pcb,
        hv,
        {"L_MAINS": {"min": -146.0, "max": 90.0}, "GND": 90.0},
    )
    pair = next(p for p in report.pairs if p.kind == "conductor")
    v = pair.provenance["voltage"]
    assert {"net_a_endpoint", "net_b_endpoint"} <= set(v)
    # The governing endpoints are the two that are 236 V apart: one net's -146
    # extreme and the other's +90.  net_a_v / net_b_v echo those governing values.
    assert {v["net_a_v"], v["net_b_v"]} == {-146.0, 90.0}


def test_edge_pair_uses_worst_case_swing_vs_edge(tmp_path):
    # A net swinging about earth: TRK[-146..+90] vs the board edge (0 V) must use
    # the worst-case magnitude 146 V, not the +90 dominant value.
    pcb = _load(tmp_path, board_source(with_slot=False))
    hv = resolve_hv_nets(pcb, "HV", _hv_map())
    report = _census_map(pcb, hv, {"L_MAINS": {"min": -146.0, "max": 90.0}})
    edge = next(p for p in report.pairs if p.kind == "edge")
    assert edge.provenance["voltage"]["delta_v_v"] == pytest.approx(146.0)


def test_degenerate_range_equals_scalar_and_stays_byte_identical(tmp_path):
    # {min:v, max:v} is exactly the scalar v: same requirement, same provenance
    # (including NO endpoint keys, so scalar-map JSON is unchanged).
    pcb = _load(tmp_path, board_source(with_slot=False))
    hv = resolve_hv_nets(pcb, "HV", _hv_map())
    scalar = _census_map(pcb, hv, {"L_MAINS": 150.0})
    ranged = _census_map(pcb, hv, {"L_MAINS": {"min": 150.0, "max": 150.0}})
    ps = _conductor_pair(scalar, "GND")
    pr = _conductor_pair(ranged, "GND")
    assert ps.required_creepage_mm == pr.required_creepage_mm
    assert ps.provenance == pr.provenance
    # Degenerate pairs carry NO endpoint provenance (arbitrary when lo == hi).
    assert "net_a_endpoint" not in ps.provenance["voltage"]


def test_scalar_map_report_echo_serialises_as_scalar(tmp_path):
    # Backward-compat: an all-scalar map echoes bare scalars in to_dict (no
    # {min,max} wrapping), while a genuine range surfaces as {min,max}.
    pcb = _load(tmp_path, board_source(with_slot=False))
    hv = resolve_hv_nets(pcb, "HV", _both_hv_map())
    scalar = _census_map(pcb, hv, {"L_MAINS": 150.0, "GND": 0.0}).to_dict()
    assert scalar["voltage_map"] == {"L_MAINS": 150.0, "GND": 0.0}
    ranged = _census_map(pcb, hv, {"L_MAINS": {"min": -146.0, "max": 90.0}, "GND": 0.0}).to_dict()
    assert ranged["voltage_map"] == {"L_MAINS": {"min": -146.0, "max": 90.0}, "GND": 0.0}


def test_resolve_hv_union_pulls_in_net_swinging_across_threshold(tmp_path):
    # A net whose DOMINANT state is below threshold but whose swing crosses it
    # must still be pulled into the census by worst-case magnitude (#4411).
    from kicad_tools.creepage.engine import VoltageInterval

    pcb = _load(tmp_path, board_no_hv_source())  # nets: SIG, GND
    # SIG dominant +5 V (below 30 V), but swings to -150 V -> worst-case 150 V.
    hv = resolve_hv_nets(
        pcb,
        "HV",
        net_class_map=None,
        voltage_map={"SIG": VoltageInterval(-150.0, 5.0)},
        census_threshold=30.0,
    )
    assert set(hv.values()) == {"SIG"}

    # Dominant +5 V AND a shallow -5 V swing: worst-case 5 V stays below 30 V.
    hv2 = resolve_hv_nets(
        pcb,
        "HV",
        net_class_map=None,
        voltage_map={"SIG": VoltageInterval(-5.0, 5.0)},
        census_threshold=30.0,
    )
    assert hv2 == {}


# ---------------------------------------------------------------------------
# Voltage-derived census membership union (issue #4401)
# ---------------------------------------------------------------------------


def test_voltage_union_selects_high_v_non_hv_class_net(tmp_path):
    # The repro: a high-|V| net (SIG at 150 V) that is NEITHER mains-named NOR
    # class-HV. Without a voltage map it is invisible to the census; with the
    # map + threshold it is pulled in by the voltage-derived union.
    pcb = _load(tmp_path, board_no_hv_source())  # nets: SIG, GND
    base = resolve_hv_nets(pcb, "HV", net_class_map=None)
    assert base == {}  # neither SIG nor GND is HV by class/name

    hv = resolve_hv_nets(
        pcb,
        "HV",
        net_class_map=None,
        voltage_map={"SIG": 150.0},
        census_threshold=30.0,
    )
    assert set(hv.values()) == {"SIG"}


def test_voltage_union_is_union_not_replace(tmp_path):
    # A class-HV net at a LOW/unmapped voltage must remain selected even though
    # the voltage-derived pass would not add it (union, not replace); a separate
    # high-|V| non-HV net is added on top.
    pcb = _load(tmp_path, board_source(with_slot=False))  # L_MAINS (HV via map), GND
    hv = resolve_hv_nets(
        pcb,
        "HV",
        _hv_map(),  # classifies L_MAINS as HV
        voltage_map={"L_MAINS": 5.0, "GND": 150.0},  # L_MAINS below threshold
        census_threshold=30.0,
    )
    # L_MAINS kept via class selection despite 5 V; GND added via voltage union.
    assert set(hv.values()) == {"L_MAINS", "GND"}


def test_voltage_union_edge_voltage_shifts_reference(tmp_path):
    # Membership keys on |V - edge_voltage|, not raw |V|.  With edge_voltage=140
    # a 150 V net is only 10 V above the reference -> below the 30 V threshold.
    pcb = _load(tmp_path, board_no_hv_source())
    hv = resolve_hv_nets(
        pcb,
        "HV",
        net_class_map=None,
        voltage_map={"SIG": 150.0},
        edge_voltage=140.0,
        census_threshold=30.0,
    )
    assert hv == {}

    # Same net, edge_voltage=0 -> 150 V >= 30 V -> selected.
    hv2 = resolve_hv_nets(
        pcb,
        "HV",
        net_class_map=None,
        voltage_map={"SIG": 150.0},
        edge_voltage=0.0,
        census_threshold=30.0,
    )
    assert set(hv2.values()) == {"SIG"}


def test_voltage_union_threshold_boundary_is_inclusive(tmp_path):
    # A net exactly AT the threshold is selected (>= boundary).
    pcb = _load(tmp_path, board_no_hv_source())
    hv = resolve_hv_nets(
        pcb,
        "HV",
        net_class_map=None,
        voltage_map={"SIG": 30.0},
        census_threshold=30.0,
    )
    assert set(hv.values()) == {"SIG"}

    # Just below the threshold -> excluded.
    hv2 = resolve_hv_nets(
        pcb,
        "HV",
        net_class_map=None,
        voltage_map={"SIG": 29.999},
        census_threshold=30.0,
    )
    assert hv2 == {}


def test_voltage_union_key_normalization_matches_census(tmp_path):
    # A leading-'/' voltage-map key resolves the same net as the bare name
    # (reuses _norm_net_key, matching the census's own lookup convention).
    pcb = _load(tmp_path, board_no_hv_source())
    hv = resolve_hv_nets(
        pcb,
        "HV",
        net_class_map=None,
        voltage_map={"/SIG": 150.0},  # hierarchical leading slash
        census_threshold=30.0,
    )
    assert set(hv.values()) == {"SIG"}


def test_voltage_union_negative_potential_uses_magnitude(tmp_path):
    # A -150 V net is |−150 − 0| = 150 V from the edge reference -> selected.
    pcb = _load(tmp_path, board_no_hv_source())
    hv = resolve_hv_nets(
        pcb,
        "HV",
        net_class_map=None,
        voltage_map={"SIG": -150.0},
        census_threshold=30.0,
    )
    assert set(hv.values()) == {"SIG"}


def test_no_map_output_byte_identical_to_baseline(tmp_path):
    # The no-op path: passing voltage_map=None (or census_threshold=None) must
    # yield exactly the class/name selection with no voltage influence.
    pcb = _load(tmp_path, board_source(with_slot=False))
    baseline = resolve_hv_nets(pcb, "HV", _hv_map())

    # census_threshold=None disables the union even when a map is present.
    same_no_threshold = resolve_hv_nets(
        pcb, "HV", _hv_map(), voltage_map={"GND": 150.0}, census_threshold=None
    )
    assert same_no_threshold == baseline

    # voltage_map=None disables the union even when a threshold is present.
    same_no_map = resolve_hv_nets(pcb, "HV", _hv_map(), voltage_map=None, census_threshold=30.0)
    assert same_no_map == baseline


# ---------------------------------------------------------------------------
# Same-footprint classification + gate_passed (Issue #4403)
# ---------------------------------------------------------------------------


def _census_samefp(pcb, min_mm=1.0):
    hv = resolve_hv_nets(pcb, "HV", _hv_map())
    return compute_creepage_census(pcb, hv, min_mm=min_mm)


def test_intra_footprint_pad_gap_classifies_same_footprint(tmp_path):
    # FET1 holds L_MAINS + SRC_NEG pads 0.4 mm apart; SRC_NEG exists on no other
    # footprint, so the binding L_MAINS<->SRC_NEG gap is component-internal.
    report = _census_samefp(_load(tmp_path, board_same_footprint_fail_source()))
    assert _conductor_pair(report, "SRC_NEG").relationship == "same_footprint"


def test_net_to_net_board_approach_classifies_board(tmp_path):
    # P1(L_MAINS) and P2(GND) are distinct footprints 0.4 mm apart -> board.
    report = _census_samefp(_load(tmp_path, board_same_footprint_fail_source()))
    assert _conductor_pair(report, "GND").relationship == "board"


def test_shared_footprint_but_board_binds_classifies_board(tmp_path):
    # FET2 holds L_MAINS + DIV_MID 1.7 mm apart, but P3/P4 approach to 0.4 mm.
    # Because the binding minimum (0.4) is NOT the intra-footprint gap (1.7),
    # the pair is board-level -- the equality-check guard.
    report = _census_samefp(_load(tmp_path, board_same_footprint_fail_source()))
    div = _conductor_pair(report, "DIV_MID")
    assert div.clearance_mm == pytest.approx(0.4, abs=1e-3)
    assert div.relationship == "board"


def test_edge_pair_is_always_board(tmp_path):
    report = _census_samefp(_load(tmp_path, board_same_footprint_fail_source()))
    edge = next(p for p in report.pairs if p.kind == "edge")
    assert edge.relationship == "board"


def test_relationship_defaults_board_for_plain_board(tmp_path):
    # The single-pad-per-footprint board has no same-footprint pairs at all.
    pcb = _load(tmp_path, board_source(with_slot=False))
    report = compute_creepage_census(pcb, resolve_hv_nets(pcb, "HV", _hv_map()), min_mm=1.5)
    assert all(p.relationship == "board" for p in report.pairs)


def test_gate_passed_excludes_waived_pairs_but_passed_does_not(tmp_path):
    # A board whose ONLY sub-requirement fail is a same-footprint pair: once that
    # pair is waived, gate_passed is True while the raw passed stays False.
    report = _census_samefp(_load(tmp_path, board_same_footprint_only_source()))
    assert report.passed is False  # SRC_NEG (same_footprint) fails
    assert report.gate_passed is False  # nothing waived yet

    for p in report.pairs:
        if p.relationship == "same_footprint":
            p.waived = True
    assert report.gate_passed is True  # waived pair drops out of the gate
    assert report.passed is False  # raw result still counts it (safety gate)


def test_gate_passed_still_fails_on_a_board_pair_after_waiver(tmp_path):
    # With a board-level fail present, waiving same-footprint pairs must NOT
    # rescue the gate.
    report = _census_samefp(_load(tmp_path, board_same_footprint_fail_source()))
    for p in report.pairs:
        if p.relationship == "same_footprint":
            p.waived = True
    assert report.gate_passed is False  # GND / DIV_MID board fails remain
    assert report.passed is False


def test_relationship_serialized_always_and_waived_only_when_true(tmp_path):
    report = _census_samefp(_load(tmp_path, board_same_footprint_only_source()))
    same_fp = _conductor_pair(report, "SRC_NEG")
    board = _conductor_pair(report, "GND")
    # relationship is always present; waived only appears once set True.
    assert same_fp.to_dict()["relationship"] == "same_footprint"
    assert "waived" not in same_fp.to_dict()
    same_fp.waived = True
    assert same_fp.to_dict()["waived"] is True
    assert board.to_dict()["relationship"] == "board"
    assert "waived" not in board.to_dict()


# ---------------------------------------------------------------------------
# Report-level verdict serialization: gate_passed + waived_count (Issue #4687)
# ---------------------------------------------------------------------------


def test_report_counts_distinct_measured_pairs_and_raw_failures():
    from kicad_tools.creepage.engine import CreepagePair, CreepageReport

    report = CreepageReport(net_class="HV", min_mm=1.0)
    assert report.to_dict()["measured_net_pair_count"] == 0
    report.pairs = [
        CreepagePair("A", "B", "conductor", "F.Cu", 0.5, 0.5, min_mm=1.0, waived=True),
        CreepagePair("B", "A", "conductor", "B.Cu", 2.0, 2.0, min_mm=1.0),
        CreepagePair("A", BOARD_EDGE_LABEL, "edge", "*", 2.0, 2.0, min_mm=1.0),
    ]
    report.selected_pairs = [("A", "B"), ("A", BOARD_EDGE_LABEL), ("A", "MISSING")]
    report.unresolved_pairs = [{"net_a": "A", "net_b": "MISSING"}]
    result = report.to_dict()
    assert result["pair_count"] == 3
    assert result["measured_net_pair_count"] == 2
    assert result["failing_measured_net_pair_count"] == 1
    assert result["unresolved_pairs"] == report.unresolved_pairs


def test_to_dict_phase1_serializes_gate_passed_and_waived_count(tmp_path):
    # The phase-1 (no standard) schema always carries BOTH verdicts plus the
    # waived count -- gate_passed is what the CLI exit code follows.
    report = _census_samefp(_load(tmp_path, board_same_footprint_only_source()))
    d = report.to_dict()
    assert d["passed"] is False
    assert d["gate_passed"] is False  # no waiver active: identical to passed
    assert d["waived_count"] == 0

    for p in report.pairs:
        if p.relationship == "same_footprint":
            p.waived = True
    n_waived = sum(1 for p in report.pairs if p.waived)
    assert n_waived >= 1
    d = report.to_dict()
    assert d["passed"] is False  # raw verdict unchanged (kct audit gate, #4403)
    assert d["gate_passed"] is True  # the exit-code verdict (#4687)
    assert d["waived_count"] == n_waived


def test_to_dict_phase2_serializes_gate_passed_and_waived_count(tmp_path):
    # The phase-2 (standard) schema branch carries the same verdict fields.
    report = _census_samefp(_load(tmp_path, board_same_footprint_only_source()))
    report.standard = "iec60664"  # exercise the phase-2 serialization branch
    report.standard_edition = "2007"
    for p in report.pairs:
        if p.relationship == "same_footprint":
            p.waived = True
    n_waived = sum(1 for p in report.pairs if p.waived)
    d = report.to_dict()
    assert d["standard"] == "iec60664"
    assert d["passed"] is False
    assert d["gate_passed"] is True
    assert d["waived_count"] == n_waived


def test_to_dict_empty_report_verdicts_vacuously_true():
    # Zero pairs: both verdicts vacuously true, zero waived (#4687 edge case).
    from kicad_tools.creepage.engine import CreepageReport

    d = CreepageReport(net_class="HV", min_mm=1.0).to_dict()
    assert d["passed"] is True
    assert d["gate_passed"] is True
    assert d["waived_count"] == 0


def _disc_opening_len(a, b, obs, x):
    """Creepage with ``obs`` replaced by its true disc opening (reference)."""
    r = x / 2.0 - 1e-4
    opened = obs.buffer(-r, quad_segs=64).buffer(r, quad_segs=64).intersection(obs)
    _, c = surface_path_length(a, b, obstacles=[opened], dimension_x_mm=0)
    return c


@pytest.mark.parametrize(
    "name, obs, a, b, expected",
    [
        (
            # Wedge slot, local width <= 0.9 mm where the path crosses it.
            "wedge",
            lambda: __import__("shapely.geometry", fromlist=["Polygon"]).Polygon(
                [(0, 0), (4, -0.6), (4, 0.6)]
            ),
            lambda: _box(2.7, -3.0, 3.3, -1.0),
            lambda: _box(2.7, 1.0, 3.3, 3.0),
            2.0,
        ),
        (
            # Wide body plus a 0.7 mm-wide tapered leg crossed by the path.
            "taper",
            lambda: __import__("shapely.ops", fromlist=["unary_union"]).unary_union(
                [
                    _box(-3, 0, 3, 1.5),
                    __import__("shapely.geometry", fromlist=["Polygon"]).Polygon(
                        [(-0.05, 0), (0.05, 0), (0.8, -2.5), (-0.8, -2.5)]
                    ),
                ]
            ),
            lambda: _box(-5, -1.2, -4, -0.8),
            lambda: _box(4, -1.2, 5, -0.8),
            8.0,
        ),
    ],
)
def test_bridging_never_keeps_material_narrower_than_x(name, obs, a, b, expected):
    # The mitre opening regrew sharp corners where no X-disc fits, so tapers
    # and wedges stayed unbridged and creepage was overstated (#7058 review).
    obs, a, b = obs(), a(), b()
    _, c1 = surface_path_length(a, b, obstacles=[obs], dimension_x_mm=1.0)
    assert c1 <= _disc_opening_len(a, b, obs, 1.0) + 1e-3
    assert c1 == pytest.approx(expected, abs=2e-3)


def test_bridging_stub_at_30_degrees_and_two_bar_neck():
    from shapely.affinity import rotate
    from shapely.geometry import box
    from shapely.ops import unary_union

    stub = unary_union([box(-3, 0, 3, 1.5), rotate(box(0, -0.3, 6, 0.3), 30, origin=(0, 0))])
    stub = stub.intersection(box(-10, 0, 10, 10))
    a, b = box(-1, -0.0, 0, 0.1), box(2.5, 1.2, 3.5, 1.4)
    c1 = surface_path_length(a, b, obstacles=[stub], dimension_x_mm=1.0)[1]
    assert c1 <= _disc_opening_len(a, b, stub, 1.0) + 1e-3

    # Two wide bars joined through a 0.10 mm neck: the neck must be bridged.
    neck = unary_union([box(-3, -1, -0.05, 1), box(0.05, -1, 3, 1), box(-0.05, -0.2, 0.05, 0.2)])
    a, b = box(-4, -3, -3.5, -2.5), box(3.5, -3, 4, -2.5)
    c1 = surface_path_length(a, b, obstacles=[neck], dimension_x_mm=1.0)[1]
    assert c1 <= _disc_opening_len(a, b, neck, 1.0) + 1e-3


# ---------------------------------------------------------------------------
# #8332: the #8232 residual ``board`` row gets attach-zone classification
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("jog", [False, True])
def test_same_footprint_residual_row_in_attach_zone_is_classified(tmp_path, jog):
    from kicad_tools.router.pairwise_clearance import build_attach_zones

    pcb = _load(tmp_path, board_same_footprint_attach_residual_source(jog=jog))
    hv = resolve_hv_nets(pcb, "HV", _hv_map())
    plain = compute_creepage_census(pcb, hv, min_mm=1.0)
    zoned = compute_creepage_census(
        pcb, hv, min_mm=1.0, attach_zones=build_attach_zones(pcb.footprints)
    )
    gnd_plain = [p for p in plain.pairs if p.kind == "conductor" and p.net_b == "GND"]
    gnd_zoned = [p for p in zoned.pairs if p.kind == "conductor" and p.net_b == "GND"]
    assert [p.relationship for p in gnd_plain] == ["same_footprint", "board"]
    # Without zones the residual row stays a plain board row (unchanged behaviour).
    assert gnd_plain[1].residual_creepage_mm is None
    # With zones the residual row is classified like a primary board minimum.
    assert [p.relationship for p in gnd_zoned] == ["same_footprint", "attach_zone"]
    row = gnd_zoned[1]
    # Raw measurement is identical; only the classification differs.
    assert row.creepage_mm == pytest.approx(gnd_plain[1].creepage_mm)
    assert row.residual_layer is None or isinstance(row.residual_layer, str)
    assert row.residual_creepage_mm is None  # all copper is inside the zone


# ---------------------------------------------------------------------------
# Closest-point witness per row (Issue #8301)
# ---------------------------------------------------------------------------


def test_board_row_witness_points_and_items(tmp_path):
    pcb = _load(tmp_path, board_source(with_slot=False))
    report = compute_creepage_census(pcb, resolve_hv_nets(pcb, "HV", _hv_map()), min_mm=1.5)
    row = _conductor_pair(report, "GND")
    w = row.witness
    assert w is not None
    # L_MAINS pad edge at x=11, GND pad edge at x=29.
    assert w["point_a_mm"][0] == pytest.approx(11.0, abs=1e-6)
    assert w["point_b_mm"][0] == pytest.approx(29.0, abs=1e-6)
    # Single-pad fixtures carry no refdes/uuid -> bare ``pad`` fallback label.
    assert w["item_a"] == "pad"
    assert w["item_b"] == "pad"
    d = row.to_dict()["witness"]
    assert set(d) == {"point_a_mm", "point_b_mm", "item_a", "item_b"}


def test_edge_row_witness_names_edge_cuts(tmp_path):
    pcb = _load(tmp_path, board_source(with_slot=False))
    report = compute_creepage_census(pcb, resolve_hv_nets(pcb, "HV", _hv_map()), min_mm=1.5)
    edge = next(p for p in report.pairs if p.kind == "edge")
    assert edge.witness is not None
    assert edge.witness["item_b"] == "Edge.Cuts"
    assert edge.witness["item_a"] == "pad"
    assert "witness" in edge.to_dict()


@pytest.mark.parametrize(
    ("slot", "open_line", "boundary", "gap"),
    [
        (False, False, "external_perimeter", 9.0),
        (True, False, "interior_contour", 8.0),
        (False, True, "unclassified", 4.0),
    ],
)
def test_edge_witness_distinguishes_profile_and_slot(tmp_path, slot, open_line, boundary, gap):
    from kicad_tools.cli.commands.creepage import _witness_cell

    source = board_source(with_slot=slot)
    if open_line:
        source = (
            source.rstrip()[:-1]
            + '(gr_line (start 115 109) (end 115 111) (layer "Edge.Cuts") (width 0.1)))'
        )
    pcb = _load(tmp_path, source)
    report = compute_creepage_census(pcb, resolve_hv_nets(pcb, "HV", _hv_map()), min_mm=8.5)
    row = next(p for p in report.pairs if p.kind == "edge")
    witness = row.to_dict()["witness"]
    assert row.clearance_mm == pytest.approx(gap)
    assert row.to_dict()["pass"] == (gap >= 8.5)
    assert witness["item_b"] == "Edge.Cuts"
    assert witness["edge_boundary"] == boundary
    assert boundary.replace("_", " ") in _witness_cell(row)
    if open_line:
        assert "external_perimeter_clearance_mm" not in witness
        assert witness["edge_boundary_note"] == (
            "Edge.Cuts linework does not close into simple rings"
        )
        assert witness["edge_boundary_note"] in _witness_cell(row)
    else:
        assert witness["external_perimeter_clearance_mm"] == pytest.approx(9.0)
        assert "edge_boundary_note" not in witness
        assert witness["edge_contour_id"] == (
            "perimeter" if boundary == "external_perimeter" else witness["edge_contour_id"]
        )
        if boundary == "interior_contour":
            assert witness["edge_contour_id"].startswith("cutout@(")
        pa = witness["external_perimeter_point_a_mm"]
        pb = witness["external_perimeter_point_b_mm"]
        assert math.dist(pa, pb) == pytest.approx(9.0, abs=1e-3)
        assert "perimeter" in _witness_cell(row)
        assert f"{pb[0]:.3f},{pb[1]:.3f}" in _witness_cell(row)
    if open_line:
        assert "edge_contour_id" not in witness
        assert "external_perimeter_point_a_mm" not in witness


@pytest.mark.parametrize("tip_x, boundary", [(112.5, "unclassified"), (113, "external_perimeter")])
def test_edge_witness_at_shared_notch_and_cutout_vertex(tmp_path, tip_x, boundary):
    from itertools import pairwise

    from kicad_tools.cli.commands.creepage import _witness_cell

    # From the L_MAINS pad the nearest point is the re-entrant notch at
    # (112.5, 108). A closed triangular cutout can end on that same point.
    def lines(points):
        return "\n".join(
            f'(gr_line (start {x} {y}) (end {u} {v}) (layer "Edge.Cuts") (width 0.1))'
            for (x, y), (u, v) in pairwise(points)
        )

    source = board_source(with_slot=False).replace(
        '(gr_line (start 100 100) (end 140 100) (layer "Edge.Cuts") (width 0.1))',
        lines([(100, 100), (108, 100), (112.5, 108), (117, 100), (140, 100)]),
    )
    cutout = lines([(tip_x, 108), (117.5, 108.5), (117.5, 110), (tip_x, 108)])
    pcb = _load(tmp_path, source.rstrip()[:-1] + cutout + ")")
    report = compute_creepage_census(pcb, resolve_hv_nets(pcb, "HV", _hv_map()), min_mm=2)
    row = next(p for p in report.pairs if p.kind == "edge")
    witness = row.to_dict()["witness"]
    assert witness["point_b_mm"] == [12.5, 8.0]
    assert row.clearance_mm == pytest.approx((1.5**2 + 1) ** 0.5)
    assert witness["edge_boundary"] == boundary
    assert ("external_perimeter_clearance_mm" in witness) == (boundary == "external_perimeter")
    assert ("edge_contour_id" in witness) == (boundary == "external_perimeter")
    assert ("external_perimeter_point_b_mm" in witness) == (boundary == "external_perimeter")
    if boundary == "unclassified":
        assert witness["edge_boundary_note"] == (
            "witness point is shared by an external perimeter and an interior contour"
        )
        assert witness["edge_boundary_note"] in _witness_cell(row)
    else:
        assert "edge_boundary_note" not in witness


def test_edge_witness_overlapping_notch_rect_reports_unclassified_note(tmp_path):
    from itertools import pairwise

    def lines(points):
        return "\n".join(
            f'(gr_line (start {x} {y}) (end {u} {v}) (layer "Edge.Cuts") (width 0.1))'
            for (x, y), (u, v) in pairwise(points)
        )

    # A closed notch rectangle overlapping the outer edge creates degree-3
    # junctions, so Edge.Cuts does not decompose into simple unbranched rings.
    notch = lines([(108, 100), (112, 100), (112, 104), (108, 104), (108, 100)])
    source = board_source(with_slot=False).rstrip()[:-1] + notch + ")"
    pcb = _load(tmp_path, source)
    report = compute_creepage_census(pcb, resolve_hv_nets(pcb, "HV", _hv_map()), min_mm=2)
    row = next(p for p in report.pairs if p.kind == "edge")
    witness = row.to_dict()["witness"]
    assert witness["edge_boundary"] == "unclassified"
    assert witness["edge_boundary_note"] == "Edge.Cuts linework does not close into simple rings"
    assert "external_perimeter_clearance_mm" not in witness


def test_external_perimeter_keeps_disjoint_profiles_and_omits_their_cutouts():
    from shapely.geometry import box
    from shapely.ops import unary_union

    from kicad_tools.creepage.engine import _external_perimeter

    a, b = box(0, 0, 10, 10).boundary, box(14, 0, 18, 5).boundary
    slot = box(3, 3, 4, 6).boundary
    assert _external_perimeter(unary_union([a, b, slot])).equals(unary_union([a, b]))


@pytest.mark.parametrize("with_nested_slot", [False, True])
def test_external_perimeter_keeps_body_nested_inside_a_window(tmp_path, with_nested_slot):
    from itertools import pairwise

    from shapely.geometry import Point, box
    from shapely.ops import unary_union

    from kicad_tools.creepage.engine import _external_perimeter

    outer = box(100, 100, 150, 130).boundary
    window = box(104, 104, 146, 126).boundary
    body = box(115, 108, 135, 122).boundary
    geoms = [outer, window, body]
    if with_nested_slot:
        # Depth-3 slot inside the nested body is dropped from external perimeter.
        geoms.append(box(125, 110, 127, 120).boundary)
    result = _external_perimeter(unary_union(geoms))
    assert result.equals(unary_union([outer, body]))
    assert result.distance(Point(114.4, 115)) == pytest.approx(0.6)

    # End-to-end census check: a 2x2 pad centered at (116.6, 115) has its left
    # copper edge at x=115.6, 0.6 mm from the nested body's exterior wall x=115.
    def rect_lines(x0, y0, x1, y1):
        pts = [(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)]
        return "\n".join(
            f'  (gr_line (start {x} {y}) (end {u} {v}) (layer "Edge.Cuts") (width 0.1))'
            for (x, y), (u, v) in pairwise(pts)
        )

    cuts = [
        rect_lines(100, 100, 150, 130),
        rect_lines(104, 104, 146, 126),
        rect_lines(115, 108, 135, 122),
    ]
    if with_nested_slot:
        cuts.append(rect_lines(125, 110, 127, 120))
    source = (
        '(kicad_pcb (version 20240108) (generator "test_creepage") (general (thickness 1.6))\n'
        '  (layers (0 "F.Cu" signal) (44 "Edge.Cuts" user))\n'
        "  (setup (pad_to_mask_clearance 0))\n"
        '  (net 0 "") (net 1 "L_MAINS") (net 2 "GND")\n'
        + "\n".join(cuts)
        + '\n  (footprint "test:pad" (layer "F.Cu") (at 116.6 115)\n'
        '    (pad "1" smd rect (at 0 0) (size 2 2) (layers "F.Cu") (net 1 "L_MAINS")))\n'
        '  (footprint "test:pad" (layer "F.Cu") (at 132 115)\n'
        '    (pad "1" smd rect (at 0 0) (size 2 2) (layers "F.Cu") (net 2 "GND")))\n'
        ")\n"
    )
    pcb = _load(tmp_path, source)
    report = compute_creepage_census(pcb, resolve_hv_nets(pcb, "HV", _hv_map()), min_mm=2.0)
    row = next(p for p in report.pairs if p.kind == "edge")
    witness = row.to_dict()["witness"]
    assert row.clearance_mm == pytest.approx(0.6)
    assert witness["edge_boundary"] == "external_perimeter"
    assert witness["external_perimeter_clearance_mm"] == pytest.approx(0.6)
    assert "edge_boundary_note" not in witness


def test_same_footprint_and_extra_board_row_have_distinct_witnesses(tmp_path):
    pcb = _load(tmp_path, board_same_footprint_hides_board_source(board_gap_mm=0.8))
    report = _census_samefp(pcb)
    rows = [p for p in report.pairs if p.net_b == "DIV_MID"]
    same = next(p for p in rows if p.relationship == "same_footprint")
    board = next(p for p in rows if p.relationship == "board")
    assert {same.witness["item_a"], same.witness["item_b"]} == {"R1.1", "R1.2"}
    # The board row names the cross-footprint approach, not the waived pair.
    assert board.witness["item_a"] == "R1.1"
    assert board.witness["item_b"] == "D1.1"
    assert board.witness["point_b_mm"][1] < same.witness["point_b_mm"][1]


def test_segment_and_zone_item_labels_and_missing_uuid_fallback():
    from kicad_tools.creepage.engine import _item_label

    assert _item_label("segment", "abc") == "segment:abc"
    assert _item_label("via", "") == "via"
    assert _item_label("zone", None) == "zone"


# ---------------------------------------------------------------------------
# Net-0 (netless) copper as floating conductors (#8548)
# ---------------------------------------------------------------------------


def _island_report(tmp_path, islands, min_mm=5.0):
    pcb = _load(tmp_path, board_net0_island_source(islands))
    hv = resolve_hv_nets(pcb, "HV", _hv_map())
    return compute_creepage_census(pcb, hv, min_mm=min_mm)


def test_floating_island_between_hv_and_lv_fails_pair(tmp_path):
    # Direct gap 6 mm passes min 5; island 2 mm from each side -> 4 mm path fails.
    report = _island_report(tmp_path, [(114, 110)])
    pair = _conductor_pair(report, "GND")
    assert pair.creepage_mm == pytest.approx(4.0, abs=1e-3)
    assert not pair.passed
    d = pair.to_dict()
    assert d["via_floating"] == "pad"  # fixture footprints carry no refdes
    assert report.netless_items == 1
    out = report.to_dict()
    assert out["netless_items"] == 1
    assert out["netless_treatment"] == "floating"
    assert out["pair_count"] == len(report.pairs)


def test_floating_island_chain_is_searched(tmp_path):
    # HV edge x=111, GND edge x=117.  Islands span 111.5-113.5 and 114.5-116.5:
    # chain 0.5 + 1.0 + 0.5 = 2.0 mm; the best single hop is 4.0 mm (#8579).
    report = _island_report(tmp_path, [(112.5, 110), (115.5, 110)])
    pair = _conductor_pair(report, "GND")
    assert pair.creepage_mm == pytest.approx(2.0, abs=1e-3)
    assert not pair.passed
    assert pair.to_dict()["via_floating"] == "pad"
    assert report.to_dict()["netless_treatment"] == "floating"


def test_floating_island_chain_never_exceeds_direct(tmp_path):
    # Two islands well off the HV->GND axis cannot lengthen the 6 mm direct gap.
    baseline = _island_report(tmp_path, [])
    report = _island_report(tmp_path, [(112.5, 118), (115.5, 118)])
    assert _conductor_pair(report, "GND").creepage_mm == pytest.approx(
        _conductor_pair(baseline, "GND").creepage_mm
    )


def test_floating_island_far_away_leaves_pair_unchanged(tmp_path):
    baseline = _island_report(tmp_path, [])
    report = _island_report(tmp_path, [(114, 118)])
    pair = _conductor_pair(report, "GND")
    assert pair.creepage_mm == pytest.approx(_conductor_pair(baseline, "GND").creepage_mm)
    assert pair.passed
    assert "via_floating" not in pair.to_dict()
    assert len(report.pairs) == len(baseline.pairs)
    assert report.netless_items == 1


def test_disjoint_floating_islands_are_not_one_conductor(tmp_path):
    # A is 2 mm from HV only, B is 2 mm from GND only; merged they would give 4 mm.
    report = _island_report(tmp_path, [(111, 106), (117, 106)])
    pair = _conductor_pair(report, "GND")
    assert pair.passed
    assert pair.creepage_mm == pytest.approx(6.0, abs=1e-3)
    assert "via_floating" not in pair.to_dict()
    assert report.netless_items == 2


def test_no_netless_copper_reports_zero(tmp_path):
    report = _island_report(tmp_path, [])
    assert report.netless_items == 0
    assert report.to_dict()["netless_items"] == 0
    assert report.to_dict()["netless_treatment"] == "floating"


def test_samefp_waiver_does_not_hide_island_path_on_board_row(tmp_path):
    # Direct board gap 7.4 mm passes min 6, but the island path is 5.4 mm (#8548).
    pcb = _load(tmp_path, board_samefp_with_island_source())
    hv = resolve_hv_nets(pcb, "HV", _hv_map())
    report = compute_creepage_census(pcb, hv, min_mm=6.0)
    gnd = [p for p in report.pairs if p.net_b == "GND"]
    same = [p for p in gnd if p.relationship == "same_footprint"]
    board = [p for p in gnd if p.relationship != "same_footprint"]
    assert same and board
    assert board[0].creepage_mm == pytest.approx(5.4, abs=1e-3)
    assert not board[0].passed
    for p in same:
        p.waived = True
    assert report.gate_passed is False


def test_bare_npth_hole_is_not_a_floating_conductor(tmp_path):
    pcb = _load(tmp_path, board_net0_npth_source(copper_ring=False))
    hv = resolve_hv_nets(pcb, "HV", _hv_map())
    report = compute_creepage_census(pcb, hv, min_mm=5.0)
    pair = _conductor_pair(report, "GND")
    assert pair.creepage_mm == pytest.approx(6.0, abs=1e-3)
    assert pair.passed
    assert "via_floating" not in pair.to_dict()
    assert report.netless_items == 0


def test_npth_with_annular_copper_is_a_floating_conductor(tmp_path):
    # Ring edges at x=111.8 / 116.2: 0.8 + ... bridged path shorter than 6 mm.
    pcb = _load(tmp_path, board_net0_npth_source(copper_ring=True))
    hv = resolve_hv_nets(pcb, "HV", _hv_map())
    report = compute_creepage_census(pcb, hv, min_mm=5.0)
    pair = _conductor_pair(report, "GND")
    assert pair.creepage_mm == pytest.approx(0.8 + 0.8, abs=1e-2)
    assert not pair.passed
    assert report.netless_items == 1


def test_classified_rings_assign_stable_contour_ids():
    from shapely.geometry import box
    from shapely.ops import unary_union

    from kicad_tools.creepage.engine import _classified_rings

    outer = box(0, 0, 40, 30).exterior
    cut = box(10, 10, 20, 20).exterior
    got = {cid: role for role, cid, _ in _classified_rings(unary_union([outer, cut]))}
    assert got == {"perimeter": "external_perimeter", "cutout@(15.0,15.0)": "interior_contour"}

    two = unary_union([box(0, 0, 10, 10).exterior, box(20, 0, 30, 10).exterior])
    ids = sorted(cid for _r, cid, _ in _classified_rings(two))
    assert ids == ["exterior@(25.0,5.0)", "exterior@(5.0,5.0)"]

    nested = unary_union(
        [box(0, 0, 40, 40).exterior, box(5, 5, 35, 35).exterior, box(10, 10, 30, 30).exterior]
    )
    roles = sorted(cid.split("@")[0] for _r, cid, _ in _classified_rings(nested))
    assert roles == ["cutout", "exterior", "exterior"]


def test_contracted_perimeter_keeps_board_nested_in_panel_window():
    """A board inside a panel window keeps its own contracted exterior (#10929)."""
    from shapely.geometry import Point, box
    from shapely.ops import unary_union

    from kicad_tools.creepage.engine import _contracted_perimeter

    frame = box(100, 100, 150, 130).exterior
    window = box(104, 104, 146, 126).exterior
    board = box(115, 108, 135, 122).exterior
    result = _contracted_perimeter(unary_union([frame, window, board]), 0.2)
    assert result is not None
    contracted, rings = result

    # The window is not board material, so the nested board is not absorbed.
    assert not contracted.contains(Point(110, 115))
    assert contracted.contains(Point(125, 115))
    # The nested board's own edge is inset: a pad at 2.05 mm artwork gap is 1.85 mm away.
    pad = box(116.05, 114, 118.05, 116)
    gap = pad.distance(box(115.2, 108.2, 134.8, 121.8).exterior)
    assert pad.distance(contracted.boundary) == pytest.approx(gap, abs=1e-6)
    # Copper crossing the contracted nested edge is not covered by the body.
    crossing = box(115.1, 114, 117.1, 116)
    assert not crossing.covered_by(contracted)

    # Frame-side control: copper on the frame is measured to the contracted
    # external ring (0.2 mm inset), never to the window wall.
    frame_pad = box(101, 114, 103, 116)
    assert frame_pad.distance(rings) == pytest.approx(
        frame_pad.distance(box(100.2, 100.2, 149.8, 129.8).exterior), abs=1e-6
    )
    assert frame_pad.distance(rings) < frame_pad.distance(window)
    # The window wall bounds the body but is not one of the external rings.
    assert not rings.intersects(window)

    # A plain slot (no nested body) stays an obstacle, not a hole in the body.
    slotted = _contracted_perimeter(
        unary_union([box(0, 0, 40, 30).exterior, box(10, 10, 20, 20).exterior]), 0.2
    )
    assert slotted is not None and slotted[0].contains(Point(15, 15))


def test_concentric_contour_ids_survive_outline_reordering():
    from shapely.geometry import box
    from shapely.ops import unary_union

    from kicad_tools.creepage.engine import _classified_rings

    # Two nested board bodies, each with a hole. All four centres are (30, 30).
    rings = [box(lo, lo, 60 - lo, 60 - lo).exterior for lo in (0, 5, 15, 25)]

    def identities(outline):
        return {
            ring.bounds[0]: (role, cid)
            for role, cid, ring in _classified_rings(unary_union(outline))
        }

    expected = {
        0: ("external_perimeter", "exterior@(30.0,30.0)#1"),
        5: ("interior_contour", "cutout@(30.0,30.0)#1"),
        15: ("external_perimeter", "exterior@(30.0,30.0)#2"),
        25: ("interior_contour", "cutout@(30.0,30.0)#2"),
    }
    assert identities(rings) == expected
    assert identities([ring.reverse() for ring in reversed(rings)]) == expected


@pytest.mark.parametrize("second", [(20, 15, 28, 20)])
def test_edge_witness_two_cutouts_sharing_a_vertex_is_unclassified(tmp_path, second):
    """Two interior rings touching at the witness point must not pick one ID."""
    from kicad_tools.cli.commands.creepage import _witness_cell

    def ring(pts):
        return "\n".join(
            f'(gr_line (start {a} {b}) (end {c} {d}) (layer "Edge.Cuts") (width 0.1))'
            for (a, b), (c, d) in zip(pts, pts[1:], strict=False)
        )

    # Pad witness lands on the shared vertex (file 111, 108): two cutouts meet there.
    source = board_source(with_slot=False).rstrip()[:-1]
    left = ring([(107, 104), (111, 104), (111, 108), (107, 108), (107, 104)])
    right = ring([(111, 108), (115, 108), (115, 104), (111, 108)])
    source += left + right + ")"
    pcb = _load(tmp_path, source)
    report = compute_creepage_census(pcb, resolve_hv_nets(pcb, "HV", _hv_map()), min_mm=2)
    row = next(p for p in report.pairs if p.kind == "edge")
    witness = row.to_dict()["witness"]
    assert witness["point_b_mm"] == [11.0, 8.0]
    assert witness["edge_boundary"] == "unclassified"
    assert "edge_contour_id" not in witness
    assert "external_perimeter_point_a_mm" not in witness
    assert "several contours" in witness["edge_boundary_note"]
    assert witness["edge_boundary_note"] in _witness_cell(row)


# ---------------------------------------------------------------------------
# Routed-edge tolerance: contracted external perimeter (Issue #10929)
# ---------------------------------------------------------------------------


def _outline(**overrides):
    from kicad_tools.creepage.engine import OutlineUncertainty

    fields = {
        "process": "cnc_regular",
        "displacement_assumption": "full_dimensional_tolerance_inward",
        "inward_displacement_mm": 0.2,
        "dimensional_tolerance_mm": 0.2,
        "basis": "capability_page",
        "source": "https://jlcpcb.com/capabilities/pcb-capabilities/",
        "retrieved": "2026-11-30",
    }
    return OutlineUncertainty(**{**fields, **overrides})


def _edge_census(pcb, outline, *, pairs=None):
    from kicad_tools.creepage.engine import voltage_map_from_dict

    std = _std()
    parsed, _edge = voltage_map_from_dict({"SRC": 170})
    return compute_creepage_census(
        pcb,
        {},
        None,
        standard="iec60664",
        standard_edition=std.edition,
        pollution_degree=2,
        material_group="IIIa",
        voltage_map=parsed,
        standard_obj=std,
        selected_pairs=pairs if pairs is not None else [("SRC", BOARD_EDGE_LABEL)],
        outline_uncertainty=outline,
    )


def _edge_row(report):
    (row,) = [p for p in report.pairs if p.kind == "edge"]
    return row


def test_contracted_perimeter_reports_artwork_and_contracted_verdicts(tmp_path):
    pcb = _load(tmp_path, board_routed_edge_source(track_x=102.311))
    report = _edge_census(pcb, _outline())
    row = _edge_row(report)
    data = row.to_dict()
    # Artwork: 2.311 - 0.25 - 2.0 = 2.061 mm nominal, clearing the 2.0 mm bound.
    assert data["clearance_mm"] == pytest.approx(2.061)
    assert data["creepage_mm"] == pytest.approx(2.061)
    assert data["artwork_margin_mm"] == pytest.approx(0.061)
    assert data["artwork_pass"] is True
    # Contracted cnc_regular: the outer profile moves 0.2 mm inward to x=100.2.
    contracted = data["contracted_perimeter"]
    assert contracted["clearance_mm"] == pytest.approx(1.861)
    assert contracted["creepage_mm"] == pytest.approx(1.861)
    assert contracted["margin_mm"] == pytest.approx(-0.139)
    assert contracted["pass"] is False
    assert contracted["witness"]["item_b"].startswith("Edge.Cuts")
    # Census witnesses are board-relative (the parser subtracts the (100,100)
    # sheet origin), in the same frame as the artwork witness beside them.
    ax, ay = contracted["witness"]["point_a_mm"]
    bx, by = contracted["witness"]["point_b_mm"]
    assert (ax, bx) == (2.061, 0.2) and ay == by and 17 <= ay <= 23
    assert (
        data["witness"]["point_b_mm"][0] == 0.0
    )  # the artwork witness stays on the artwork profile
    # The row gates on both, so it fails and its margin is the binding one.
    assert data["pass"] is False
    assert data["margin_mm"] == pytest.approx(-0.139)
    assert report.passed is False and report.gate_passed is False
    assert report.to_dict()["outline"] == {
        "process": "cnc_regular",
        "dimensional_tolerance_mm": 0.2,
        "displacement_assumption": "full_dimensional_tolerance_inward",
        "inward_displacement_mm": 0.2,
        "basis": "capability_page",
        "source": "https://jlcpcb.com/capabilities/pcb-capabilities/",
        "retrieved": "2026-11-30",
    }


def test_regular_and_precision_displacements_screen_differently(tmp_path):
    precision = _outline(
        process="cnc_precision", inward_displacement_mm=0.1, dimensional_tolerance_mm=0.1
    )
    # At the issue's position the artwork clears 2.0 mm and both processes fail.
    tight = _load(tmp_path, board_routed_edge_source(track_x=102.311))
    regular = _edge_row(_edge_census(tight, _outline())).to_dict()["contracted_perimeter"]
    fine = _edge_row(_edge_census(tight, precision)).to_dict()["contracted_perimeter"]
    assert (regular["pass"], regular["margin_mm"]) == (False, pytest.approx(-0.139))
    assert (fine["pass"], fine["margin_mm"]) == (False, pytest.approx(-0.039))
    # 0.089 mm further out, the high-precision screen clears where regular fails.
    loose = _load(tmp_path, board_routed_edge_source(track_x=102.4))
    regular = _edge_row(_edge_census(loose, _outline())).to_dict()["contracted_perimeter"]
    fine = _edge_row(_edge_census(loose, precision)).to_dict()
    assert (regular["clearance_mm"], regular["pass"]) == (pytest.approx(1.95), False)
    assert (fine["contracted_perimeter"]["clearance_mm"], fine["pass"]) == (
        pytest.approx(2.05),
        True,
    )


@pytest.mark.parametrize(
    ("track_x", "slot_left_x", "slot_gap", "perimeter_gap", "contracted_gap"),
    [
        (110.3, 112.65, 2.05, 10.0, 9.8),  # interior slot farther from the perimeter
        (102.35, 104.7, 2.05, 2.05, 1.85),  # equal slot and perimeter gaps
        (102.35, 103.49, 0.84, 2.05, 1.85),  # closer slot, failing perimeter
    ],
)
def test_interior_slot_stays_at_artwork_while_outer_profile_contracts(
    tmp_path, track_x, slot_left_x, slot_gap, perimeter_gap, contracted_gap
):
    pcb = _load(tmp_path, board_routed_edge_source(track_x=track_x, slot_left_x=slot_left_x))
    report = _edge_census(pcb, _outline())
    row = _edge_row(report)
    data = row.to_dict()
    artwork = min(slot_gap, perimeter_gap) + 0.05  # the 0.5 mm artwork track is 0.05 wider per side
    # The artwork row still measures every Edge.Cuts contour, slot included.
    assert data["clearance_mm"] == pytest.approx(artwork)
    if slot_gap != perimeter_gap:  # an exact tie has no single nearest contour
        assert data["witness"]["edge_boundary"] == (
            "interior_contour" if slot_gap < perimeter_gap else "external_perimeter"
        )
    assert data["witness"]["external_perimeter_clearance_mm"] == pytest.approx(perimeter_gap + 0.05)
    # Only the outer profile contracts: the slot is neither widened nor allowed
    # to mask the contracted outer-perimeter spacing.
    contracted = data["contracted_perimeter"]
    assert contracted["clearance_mm"] == pytest.approx(contracted_gap + 0.05)
    assert contracted["creepage_mm"] == pytest.approx(contracted_gap + 0.05)
    assert contracted["pass"] is (contracted_gap + 0.05 >= 2.0)
    bx, by = contracted["witness"]["point_b_mm"]
    assert bx == 0.2 and 17 <= by <= 23  # contracted profile, not the slot
    assert contracted["witness"]["item_b"].startswith("Edge.Cuts")
    assert data["pass"] is (slot_gap >= 2.0 - 0.05 and contracted_gap + 0.05 >= 2.0)


def test_copper_crossing_contracted_perimeter_reports_zero(tmp_path):
    pcb = _load(tmp_path, board_routed_edge_source(track_x=100.4))
    report = _edge_census(pcb, _outline())
    data = _edge_row(report).to_dict()
    # Artwork: copper spans x in [100.15, 100.65], so 0.15 mm remains.
    assert data["clearance_mm"] == pytest.approx(0.15)
    # The contracted profile at x=100.2 lies inside the copper: never a
    # positive distance measured back out to the ring.
    contracted = data["contracted_perimeter"]
    assert contracted["clearance_mm"] == 0.0
    assert contracted["creepage_mm"] == 0.0
    assert contracted["pass"] is False
    assert "crosses" in contracted["note"]
    assert contracted["witness"]["item_a"].startswith("segment")


def test_unclosed_outline_fails_closed_when_outline_uncertainty_is_active(tmp_path):
    pcb = _load(tmp_path, board_open_outline_source())
    report = _edge_census(pcb, _outline())
    row = _edge_row(report)
    assert row.clearance_mm == pytest.approx(2.061)
    assert row.witness["edge_boundary"] == "unclassified"
    contracted = row.to_dict()["contracted_perimeter"]
    assert contracted["clearance_mm"] == 0.0
    assert contracted["creepage_mm"] == 0.0
    assert contracted["pass"] is False
    assert contracted["witness"] is None
    assert "does not close" in contracted["note"]
    assert row.passed is False


def test_missing_perimeter_segment_fails_closed_when_outline_uncertainty_is_active(tmp_path):
    pcb = _load(tmp_path, board_open_outline_source(missing_edge=True))
    report = _edge_census(pcb, _outline())
    row = _edge_row(report)
    assert row.to_dict()["contracted_perimeter"]["pass"] is False
    assert row.passed is False


def test_without_outline_uncertainty_edge_rows_are_unchanged(tmp_path):
    pcb = _load(tmp_path, board_routed_edge_source(track_x=102.311, slot_left_x=103.49))
    report = _edge_census(pcb, None)
    data = _edge_row(report).to_dict()
    assert "contracted_perimeter" not in data
    assert "artwork_margin_mm" not in data and "artwork_pass" not in data
    assert data["clearance_mm"] == pytest.approx(0.929)  # the nearer, uncontracted slot
    assert data["margin_mm"] == pytest.approx(0.929 - 2.0)
    assert "outline" not in report.to_dict()
    assert report.passed is False  # the 0.929 mm slot gap still fails on its own


def test_registered_guarantee_replaces_process_tolerance(tmp_path):
    pcb = _load(tmp_path, board_routed_edge_source(track_x=102.311))
    report = _edge_census(
        pcb,
        _outline(
            process="cnc_precision",
            displacement_assumption="documented_registration_guarantee",
            inward_displacement_mm=0.05,
            dimensional_tolerance_mm=0.1,
            basis="project_declared",
            source="JLCPCB order 4815 registration note",
            retrieved=None,
        ),
    )
    contracted = _edge_row(report).to_dict()["contracted_perimeter"]
    assert contracted["clearance_mm"] == pytest.approx(2.011)
    assert contracted["pass"] is True
    assert report.passed is True


def test_full_census_edge_rows_carry_the_contracted_verdict(tmp_path):
    pcb = _load(tmp_path, board_source(with_slot=False))
    hv = resolve_hv_nets(pcb, "HV", _hv_map())
    report = compute_creepage_census(pcb, hv, min_mm=8.5, outline_uncertainty=_outline())
    row = _edge_row(report)
    # The 2x2 L_MAINS pad at x=110 has its edge 9 mm from x=100; contracted 8.8.
    assert row.to_dict()["contracted_perimeter"]["clearance_mm"] == pytest.approx(8.8)
    assert row.passed is True
    strict = compute_creepage_census(pcb, hv, min_mm=8.9, outline_uncertainty=_outline())
    assert _edge_row(strict).passed is False
    assert strict.gate_passed is False


@pytest.mark.parametrize(
    "overrides",
    [
        {"process": "laser"},
        {"displacement_assumption": "guess"},
        {"inward_displacement_mm": -0.1},
        {"inward_displacement_mm": True},
        {"inward_displacement_mm": float("nan")},
        {"basis": "wiki"},
        {"source": " "},
        {"retrieved": "20261130"},
        {"retrieved": None},
        {"dimensional_tolerance_mm": -1},
        {"dimensional_tolerance_mm": None},
        {"dimensional_tolerance_mm": 0.4},
        {"displacement_assumption": "documented_registration_guarantee"},
    ],
)
def test_outline_uncertainty_rejects_inconsistent_declarations(overrides):
    with pytest.raises(ValueError):
        _outline(**overrides)


def test_outline_uncertainty_accepts_a_project_declared_registration():
    # A registration guarantee is the one declaration allowed to differ from
    # the published figure and to carry no retrieval date (project.kct has none).
    resolved = _outline(
        process="cnc_precision",
        displacement_assumption="documented_registration_guarantee",
        inward_displacement_mm=0.05,
        dimensional_tolerance_mm=0.1,
        basis="project_declared",
        source="JLCPCB order 4815 registration note",
        retrieved=None,
    )
    assert resolved.to_dict() == {
        "process": "cnc_precision",
        "dimensional_tolerance_mm": 0.1,
        "displacement_assumption": "documented_registration_guarantee",
        "inward_displacement_mm": 0.05,
        "basis": "project_declared",
        "source": "JLCPCB order 4815 registration note",
        "retrieved": None,
    }


@pytest.mark.parametrize("faces", [("F.Cu", "B.Cu"), ("B.Cu",), ()])
def test_buried_pair_reports_direct_outer_face_gaps(tmp_path, faces):
    from kicad_tools.cli.commands.creepage import _outer_face_lines

    source = board_source(with_slot=False).split("  (footprint")[0]
    source = source.replace('(31 "B.Cu" signal)', '(1 "In1.Cu" signal)\n    (31 "B.Cu" signal)')
    for layer, gap in [("In1.Cu", 0.2), ("F.Cu", 1.0), ("B.Cu", 2.5)]:
        if layer != "In1.Cu" and layer not in faces:
            continue
        for net, y in [(1, 107), (2, 108 + gap)]:
            source += (
                f'(segment (start 110 {y}) (end 130 {y}) (width 1) (layer "{layer}") (net {net}))\n'
            )
    pcb = _load(tmp_path, source + ")")
    report = compute_creepage_census(pcb, resolve_hv_nets(pcb, "HV", _hv_map()), min_mm=1.5)
    pair = _conductor_pair(report, "GND")
    assert pair.layer == "In1.Cu" and pair.clearance_mm == pytest.approx(0.2, abs=1e-4)
    assert not report.gate_passed
    payload = pair.to_dict()
    assert payload["witness_layer_location"] == "internal_copper_layer"
    face_gaps = payload["net_pair_outer_face_copper_gaps"]
    assert set(face_gaps) == {"F.Cu", "B.Cu"}
    assert "solid-insulation" in payload["net_pair_outer_face_copper_gaps_basis"]
    text = "\n".join(_outer_face_lines(pair))
    assert "not a solid-insulation qualification" in text
    for layer in ("F.Cu", "B.Cu"):
        gap = face_gaps[layer]
        if layer not in faces:
            assert gap == {"status": "no common pair"}
            assert f"{layer}: no common pair" in text
            continue
        assert gap["direct_gap_mm"] == (1.0 if layer == "F.Cu" else 2.5)
        assert math.dist(gap["point_a_mm"], gap["point_b_mm"]) == pytest.approx(
            gap["direct_gap_mm"]
        )
        assert gap["item_a"].startswith("segment") and gap["item_b"].startswith("segment")
        assert f"{layer}: {gap['direct_gap_mm']:.4f} mm" in text
    for edge in (row for row in report.pairs if row.kind == "edge"):
        assert "witness_layer_location" not in edge.to_dict()


def test_buried_pair_with_undeclared_net_does_not_raise(tmp_path):
    """An inner-layer binding pair on a net number the net table omits must
    degrade (no outer-face field), not raise ``KeyError`` (#10984)."""
    source = board_source(with_slot=False).split("  (footprint")[0]
    source = source.replace('(31 "B.Cu" signal)', '(1 "In1.Cu" signal)\n    (31 "B.Cu" signal)')
    for net, y in [(1, 107), (7, 108.2)]:
        source += (
            f'(segment (start 110 {y}) (end 130 {y}) (width 1) (layer "In1.Cu") (net {net}))\n'
        )
    pcb = _load(tmp_path, source + ")")
    report = compute_creepage_census(pcb, resolve_hv_nets(pcb, "HV", _hv_map()), min_mm=1.5)
    for pair in report.pairs:
        assert "net_pair_outer_face_copper_gaps" not in pair.to_dict() or pair.net_b != "net7"
