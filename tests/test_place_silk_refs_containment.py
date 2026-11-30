"""Reference placement must remain on board material, including cutouts."""

from pathlib import Path

import pytest
from shapely.geometry import Polygon, box

from kicad_tools.core.board_outline import board_outline_bounds
from kicad_tools.schema.pcb import PCB
from kicad_tools.sexp import parse_string
from kicad_tools.silkscreen.place_refs import SilkRefPlacer, _oriented_text_geometry


def _rect(x0, y0, x1, y1):
    return f'(gr_rect (start {x0} {y0}) (end {x1} {y1}) (layer "Edge.Cuts") (width .05))'


def _board(tmp_path: Path, edges: str, *, position=(1, 10), keepout=False):
    obstacle = (
        """
      (footprint "Keepout" (layer "F.Cu") (at 0 0)
        (fp_rect (start 0 0) (end 100 60) (layer "F.CrtYd")
          (stroke (width .05) (type solid)) (fill none)))
    """
        if keepout
        else ""
    )
    path = tmp_path / "containment.kicad_pcb"
    path.write_text(f"""(kicad_pcb (version 20240108) (generator test)
      (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (37 "F.SilkS" user))
      {edges}
      (footprint "Test" (layer "F.Cu") (at {position[0]} {position[1]})
        (fp_text reference "R1" (at 0 0) (layer "F.SilkS")
          (effects (font (size 1 1) (thickness .15)))))
      {obstacle})""")
    return path


def _envelope(placement):
    return _oriented_text_geometry(
        "R1", (1, 1), 0.15, placement.new_position, placement.new_rotation
    )


def test_impossible_edge_placement_cannot_escape_board(tmp_path):
    path = _board(tmp_path, _rect(0, 0, 100, 60), keepout=True)
    before = path.read_bytes()
    placer = SilkRefPlacer(path)
    result = placer.plan(max_offset_mm=3)
    ref = result.placements[0]
    assert ref.status == "unplaceable"
    assert ref.new_position == ref.old_position
    assert placer.apply(result) == 0
    assert path.read_bytes() == before


def test_reference_in_cutout_moves_onto_material(tmp_path):
    path = _board(tmp_path, _rect(0, 0, 100, 60) + _rect(8, 8, 12, 12), position=(10, 10))
    placer = SilkRefPlacer(path)
    result = placer.plan(edge_clearance_mm=0.5)
    ref = result.placements[0]
    material = box(0, 0, 100, 60).difference(box(8, 8, 12, 12))
    assert ref.status == "moved"
    assert material.covers(_envelope(ref))
    assert material.boundary.distance(_envelope(ref)) >= 0.5 - 1e-4
    placer.apply(result)
    placer.save()
    reparsed = SilkRefPlacer(path).plan(edge_clearance_mm=0.5).placements[0]
    assert reparsed.status == "unchanged"
    assert material.covers(_envelope(reparsed))


def test_nested_island_remains_material(tmp_path):
    path = _board(
        tmp_path,
        _rect(0, 0, 100, 60) + _rect(10, 10, 30, 30) + _rect(15, 15, 25, 25),
        position=(20, 20),
    )
    ref = SilkRefPlacer(path).plan().placements[0]
    assert ref.status == "unchanged"


@pytest.mark.parametrize("gap", [0.001, 0.005])
def test_shuffled_line_segments_with_small_closing_gap(tmp_path, gap):
    edges = f"""
      (gr_line (start 100 60) (end 0 60) (layer "Edge.Cuts") (width .05))
      (gr_line (start 0 0) (end 100 0) (layer "Edge.Cuts") (width .05))
      (gr_line (start 0 60) (end 0 {gap}) (layer "Edge.Cuts") (width .05))
      (gr_line (start 100 0) (end 100 60) (layer "Edge.Cuts") (width .05))
    """
    path = _board(tmp_path, edges, position=(10, 10))
    assert SilkRefPlacer(path).plan().placements[0].status == "unchanged"


def test_polygon_outline_and_nonzero_origin(tmp_path):
    edges = '(gr_poly (pts (xy 100 100) (xy 120 100) (xy 120 110) (xy 110 110) (xy 110 120) (xy 100 120)) (layer "Edge.Cuts") (width .05))'
    path = _board(tmp_path, edges, position=(115, 115))
    placer = SilkRefPlacer(path)
    ref = placer.plan().placements[0]
    ox, oy = placer.pcb._board_origin
    material = Polygon(
        [
            (100 - ox, 100 - oy),
            (120 - ox, 100 - oy),
            (120 - ox, 110 - oy),
            (110 - ox, 110 - oy),
            (110 - ox, 120 - oy),
            (100 - ox, 120 - oy),
        ]
    )
    assert ref.status == "moved"
    assert material.covers(_envelope(ref))


@pytest.mark.parametrize(
    "edges",
    [
        "",
        '(gr_line (start 0 0) (end 100 0) (layer "Edge.Cuts") (width .05))',
        _rect(0, 0, 100, 60) + '(gr_line (start 5 5) (end 6 5) (layer "Edge.Cuts") (width .05))',
        _rect(0, 0, 100, 60) + _rect(90, 30, 110, 70),
        '(gr_poly (pts (xy 0 0) (xy 20 20) (xy 0 20) (xy 20 0)) (layer "Edge.Cuts") (width .05))',
        _rect(0, 0, 100, 60)
        + '(gr_circle (center 10 10) (end 12 10) (layer "Edge.Cuts") (width .05))',
        _rect(0, 0, 100, 60)
        + '(gr_arc (start 8 10) (mid 10 8) (end 12 10) (layer "Edge.Cuts") (width .05))',
    ],
)
def test_unavailable_outline_is_reported_without_moving(tmp_path, edges):
    path = _board(tmp_path, edges)
    placer = SilkRefPlacer(path)
    ref = placer.plan().placements[0]
    assert ref.status == "unplaceable"
    assert ref.new_position == ref.old_position
    assert "board outline unavailable" in ref.reason


@pytest.mark.parametrize(
    "geometry",
    [
        '(gr_rect (start 0 0) (end 100) (layer "Edge.Cuts") (width .05))',
        '(gr_line (start 0 0) (layer "Edge.Cuts") (width .05))',
    ],
)
def test_unsupported_or_malformed_additional_edges_cannot_be_ignored(tmp_path, geometry):
    path = _board(tmp_path, _rect(0, 0, 100, 60) + geometry)
    ref = SilkRefPlacer(path).plan().placements[0]
    assert ref.status == "unplaceable"
    assert "board outline unavailable" in ref.reason


def test_footprint_edge_cuts_cutout_is_supported_not_ignored(tmp_path):
    # Issue #9593: a footprint-local fp_rect cut-out on Edge.Cuts is board
    # outline per KiCad; silkscreen planning must resolve the material (with
    # the cut-out as a hole) instead of refusing the whole board.
    geometry = (
        '(footprint "Cutout" (layer "F.Cu") (at 10 10)'
        ' (fp_rect (start -2 -2) (end 2 2) (layer "Edge.Cuts") (stroke (width .05) (type solid))))'
    )
    path = _board(tmp_path, _rect(0, 0, 100, 60) + geometry, position=(10, 10))
    ref = SilkRefPlacer(path).plan().placements[0]
    assert ref.status == "moved"
    material = box(0, 0, 100, 60).difference(box(8, 8, 12, 12))
    assert material.covers(_envelope(ref))


@pytest.mark.parametrize(
    "edge",
    [
        '(gr_rect (start 100 100) (end 120) (layer "Edge.Cuts") (width .05))',
        '(gr_line (start 100 100) (layer "Edge.Cuts") (width .05))',
    ],
)
def test_malformed_outline_is_diagnostic_only_for_silkscreen(tmp_path, edge):
    path = _board(tmp_path, _rect(100, 100, 120, 120) + edge, position=(110, 110))
    before = path.read_bytes()
    # Issue #5274: the shared reader keeps its fail-loud contract for every
    # caller that asks for bounds directly (routing, board_size, ...), but
    # PCB.load() tolerates the board and records why the origin is unproven --
    # repair tools such as ``fix-vias --search-alternatives`` need to load a
    # known-imperfect board in order to refuse on their own terms.
    with pytest.raises(ValueError, match="Malformed Edge.Cuts"):
        board_outline_bounds(parse_string(path.read_text()))
    pcb = PCB.load(path)
    assert "Malformed Edge.Cuts" in pcb.outline_error
    assert pcb.board_origin == (0.0, 0.0)
    placer = SilkRefPlacer(path)
    result = placer.plan()
    ref = result.placements[0]
    assert ref.status == "unplaceable"
    assert ref.old_position == ref.new_position == (110, 110)
    assert "board outline unavailable" in ref.reason
    assert placer.apply(result) == 0
    assert path.read_bytes() == before


@pytest.mark.parametrize("position, expected", [((50, 30), "unchanged"), ((10, 10), "moved")])
def test_rounded_footprint_slot(tmp_path, position, expected):
    from shapely.geometry import LineString

    slot = (
        '(footprint "Relay" (layer "F.Cu") (at 10 10)'
        ' (fp_line (start -2 -1) (end 2 -1) (layer "Edge.Cuts") (stroke (width .05) (type solid)))'
        ' (fp_arc (start 2 -1) (mid 3 0) (end 2 1) (layer "Edge.Cuts") (stroke (width .05) (type solid)))'
        ' (fp_line (start 2 1) (end -2 1) (layer "Edge.Cuts") (stroke (width .05) (type solid)))'
        ' (fp_arc (start -2 1) (mid -3 0) (end -2 -1) (layer "Edge.Cuts") (stroke (width .05) (type solid))))'
    )
    path = _board(tmp_path, _rect(0, 0, 100, 60) + slot, position=position)
    ref = SilkRefPlacer(path).plan(edge_clearance_mm=0.5).placements[0]
    assert ref.status == expected
    hole = LineString([(8, 10), (12, 10)]).buffer(1, quad_segs=128)
    assert _envelope(ref).distance(hole) >= 0.5 - 1e-4


def test_collinear_arc_cannot_complete_a_valid_perimeter(tmp_path):
    edges = (
        '(gr_arc (start 0 0) (mid 50 0) (end 100 0) (layer "Edge.Cuts") (width .05))'
        '(gr_line (start 100 0) (end 100 60) (layer "Edge.Cuts") (width .05))'
        '(gr_line (start 100 60) (end 0 60) (layer "Edge.Cuts") (width .05))'
        '(gr_line (start 0 60) (end 0 0) (layer "Edge.Cuts") (width .05))'
    )
    ref = SilkRefPlacer(_board(tmp_path, edges)).plan().placements[0]
    assert ref.status == "unplaceable"
    assert "collinear arc" in ref.reason


def _line(x0, y0, x1, y1):
    return f'(gr_line (start {x0} {y0}) (end {x1} {y1}) (layer "Edge.Cuts") (width .05))'


def _arc(x0, y0, xm, ym, x1, y1):
    return f'(gr_arc (start {x0} {y0}) (mid {xm} {ym}) (end {x1} {y1}) (layer "Edge.Cuts") (width .05))'


def _curved_board(arc_start, arc_end):
    """100 x 60 mm board whose top-left corner is the arc ``arc_start`` -> ``arc_end``."""
    return (
        _line(0, 0, 100, 0)
        + _line(100, 0, 100, 60)
        + _line(100, 60, 10, 60)
        + _arc(arc_start[0], arc_start[1], 4, 57, arc_end[0], arc_end[1])
        + _line(0, 50, 0, 0)
    )


_ARC_JOIN_GAP = "board outline unavailable: gap < 0.01 mm at an arc join (open contour)"
_OPEN_CONTOUR = "board outline unavailable: open or branched contour"


def test_arc_join_gap_under_straight_tolerance_is_named(tmp_path):
    # Issue #10811: a curved outline joins only coincident endpoints, so an
    # authored 0.001 mm gap -- one a straight outline absorbs -- opens the
    # contour. The refusal stays fail-closed but names the gap instead of the
    # generic walk failure.
    path = _board(tmp_path, _curved_board((10.001, 60), (0, 50)))
    before = path.read_bytes()
    placer = SilkRefPlacer(path)
    result = placer.plan()
    ref = result.placements[0]
    assert ref.status == "unplaceable"
    assert ref.reason == _ARC_JOIN_GAP
    assert ref.new_position == ref.old_position
    assert placer.apply(result) == 0
    assert path.read_bytes() == before


def test_arc_join_exact_places(tmp_path):
    path = _board(tmp_path, _curved_board((10, 60), (0, 50)), position=(50, 30))
    ref = SilkRefPlacer(path).plan().placements[0]
    assert ref.status == "unchanged"
    assert ref.reason == ""


def test_arc_join_gaps_at_both_ends_are_named(tmp_path):
    path = _board(tmp_path, _curved_board((10.002, 60), (0, 50.002)), position=(50, 30))
    ref = SilkRefPlacer(path).plan().placements[0]
    assert ref.status == "unplaceable"
    assert ref.reason == _ARC_JOIN_GAP


@pytest.mark.parametrize(
    ("arc_start", "reason"),
    [
        ((9.990001, 60), _ARC_JOIN_GAP),
        ((9.990000, 60), _OPEN_CONTOUR),
        ((9.989999, 60), _OPEN_CONTOUR),
        ((9.994, 59.992), _OPEN_CONTOUR),  # 6-8-10 micrometre diagonal
        ((10.02, 60), _OPEN_CONTOUR),
    ],
)
def test_arc_join_gap_has_strict_straight_tolerance(tmp_path, arc_start, reason):
    path = _board(tmp_path, _curved_board(arc_start, (0, 50)))
    ref = SilkRefPlacer(path).plan().placements[0]
    assert ref.status == "unplaceable"
    assert ref.reason == reason


@pytest.mark.parametrize(
    "edges",
    [
        # The 0.500 mm radius puts an already-joined chord vertex 0.00623 mm
        # from the loose arc end. The two loose ends are 0.200 mm apart.
        _line(0, 0, 100, 0)
        + _line(100, 0, 100, 60)
        + _line(100, 60, 0.7, 60)
        + _arc(0.5, 60, 0.146447, 59.853553, 0, 59.5)
        + _line(0, 59.5, 0, 0),
        # The same opening with a straight edge split 0.004 mm from its tip.
        _curved_board((9.8, 60), (0, 50)).replace(
            _line(100, 60, 10, 60), _line(100, 60, 10.004, 60) + _line(10.004, 60, 10, 60)
        ),
    ],
    ids=["short-arc-chord", "short-straight-segment"],
)
def test_joined_vertex_cannot_make_a_large_gap_look_small(tmp_path, edges):
    path = _board(tmp_path, edges, position=(50, 30))
    ref = SilkRefPlacer(path).plan().placements[0]
    assert ref.status == "unplaceable"
    assert ref.reason == _OPEN_CONTOUR


def test_arc_cutout_join_gap_is_named(tmp_path):
    cutout = (
        _line(20, 20, 30, 20)
        + _line(30, 20, 30, 30)
        + _line(30, 30, 20, 30)
        + _arc(20.001, 30, 15, 25, 20, 20)
    )
    path = _board(tmp_path, _rect(0, 0, 100, 60) + cutout, position=(25, 25))
    ref = SilkRefPlacer(path).plan().placements[0]
    assert ref.status == "unplaceable"
    assert ref.reason == _ARC_JOIN_GAP


def test_straight_join_gap_on_curved_outline_is_named(tmp_path):
    # The arcs still force the coincident-endpoint walk, but this gap is between
    # two straight segments: the reason must not claim it sits at an arc join.
    edges = _curved_board((10, 60), (0, 50)).replace(_line(0, 0, 100, 0), _line(0, 0, 99.995, 0))
    path = _board(tmp_path, edges, position=(50, 30))
    ref = SilkRefPlacer(path).plan().placements[0]
    assert ref.status == "unplaceable"
    assert (
        ref.reason
        == "board outline unavailable: gap < 0.01 mm in an outline with arcs (open contour)"
    )
