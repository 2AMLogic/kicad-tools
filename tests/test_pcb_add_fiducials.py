"""Tests for ``kct pcb add-fiducials`` (pcb_add_fiducials module)."""

import json
import math

import pytest

from kicad_tools.cli.pcb_add_fiducials import (
    _collinear,
    _is_fiducial,
    eligible_sites,
    run_add_fiducials,
)
from kicad_tools.schema.pcb import PCB


def _board(width=60, height=40, origin=(0, 0), extra="", back_part=False) -> str:
    ox, oy = origin
    x0, y0, x1, y1 = ox, oy, ox + width, oy + height
    edge = "".join(
        f'(gr_line (start {a} {b}) (end {c} {d}) (layer "Edge.Cuts") (stroke (width 0.1) (type default)))\n'
        for a, b, c, d in [
            (x0, y0, x1, y0),
            (x1, y0, x1, y1),
            (x1, y1, x0, y1),
            (x0, y1, x0, y0),
        ]
    )
    cx, cy = ox + width / 2, oy + height / 2
    layer = "B.Cu" if back_part else "F.Cu"
    return f"""(kicad_pcb
  (version 20240108)
  (generator "test")
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
  (net 0 "")
  {edge}
  (footprint "Resistor_SMD:R_0402"
    (layer "{layer}")
    (uuid "fp-r1")
    (at {cx} {cy})
    (property "Reference" "R1" (at 0 -1.5 0) (layer "F.SilkS"))
    (property "Value" "10k" (at 0 1.5 0) (layer "F.Fab"))
    (pad "1" smd roundrect (at -0.5 0) (size 0.5 0.5) (layers "{layer}") (net 0 ""))
    (pad "2" smd roundrect (at 0.5 0) (size 0.5 0.5) (layers "{layer}") (net 0 ""))
  )
  {extra}
)
"""


def _write(tmp_path, text):
    p = tmp_path / "b.kicad_pcb"
    p.write_text(text)
    return p


def _fids(path):
    return [fp for fp in PCB.load(path).footprints if fp.reference.startswith("FID")]


class TestAddFiducials:
    def test_places_three_noncollinear_per_side(self, tmp_path):
        p = _write(tmp_path, _board())
        assert run_add_fiducials(p) == 0
        fids = _fids(p)
        assert len(fids) == 6
        for layer in ("F.Cu", "B.Cu"):
            pts = [f.position for f in fids if f.layer == layer]
            assert len(pts) == 3
            assert not _collinear(pts)

    def test_edge_margin_respected(self, tmp_path):
        p = _write(tmp_path, _board(origin=(100, 80)))
        assert run_add_fiducials(p, edge_margin=4.0) == 0
        for f in _fids(p):
            x, y = f.position
            assert 4 - 1e-6 <= x <= 56 + 1e-6  # PCB.load positions are board-relative
            assert 4 - 1e-6 <= y <= 36 + 1e-6

    def test_flags_exclude_from_bom_and_pos(self, tmp_path):
        p = _write(tmp_path, _board())
        assert run_add_fiducials(p, sides="front") == 0
        text = p.read_text()
        assert "board_only" in text
        for f in _fids(p):
            assert f.exclude_from_bom and f.exclude_from_pos_files
            assert "board_only" in f.attr_flags

    def test_dry_run_writes_nothing(self, tmp_path, capsys):
        p = _write(tmp_path, _board())
        before = p.read_text()
        assert run_add_fiducials(p, dry_run=True, output_format="json") == 0
        assert p.read_text() == before
        out = json.loads(capsys.readouterr().out)
        assert len(out["fiducials"]) == 6 and out["written"] is False

    def test_populated_sides_only_back(self, tmp_path):
        p = _write(tmp_path, _board(back_part=True))
        assert run_add_fiducials(p, sides="populated") == 0
        assert {f.layer for f in _fids(p)} == {"B.Cu"}

    def test_avoids_courtyards_and_copper(self, tmp_path):
        # Track hugging the top-left corner forces the site elsewhere.
        trk = '(segment (start 3 3) (end 12 3) (width 0.25) (layer "F.Cu") (net 0) (uuid "t1"))'
        p = _write(tmp_path, _board(extra=trk))
        assert run_add_fiducials(p, sides="front") == 0
        for f in _fids(p):
            x, y = f.position
            # distance from the segment (3,3)-(12,3) must exceed keepout + half width
            dx = max(3 - x, 0, x - 12)
            assert (dx**2 + (y - 3) ** 2) ** 0.5 >= 2.0

    def test_same_side_printed_ink_blocks_optical_site(self, tmp_path, capsys):
        # Absolute sheet coordinates, with a mark over the first front grid site.
        text = '(gr_text "X" (at 103.5 83.5) (layer "F.SilkS") (effects (font (size 1 1))))'
        board = _write(tmp_path, _board(origin=(100, 80), extra=text))
        assert run_add_fiducials(board, dry_run=True, output_format="json") == 0
        plan = json.loads(capsys.readouterr().out)["fiducials"]
        assert run_add_fiducials(board, output_format="json") == 0
        assert json.loads(capsys.readouterr().out)["fiducials"] == plan
        fids = _fids(board)
        assert (3.5, 3.5) in [f.position for f in fids if f.layer == "B.Cu"]
        for f in fids:
            if f.layer == "F.Cu":
                assert math.dist(f.position, (3.5, 3.5)) > 2.0
            ref = next(t for t in f.texts if t.text_type == "reference")
            assert ref.hidden
        r1 = PCB.load(board).get_footprint("R1")
        assert not next(t for t in r1.texts if t.text_type == "reference").hidden

    def test_no_free_site_fails_without_write(self, tmp_path, capsys):
        p = _write(tmp_path, _board(width=8, height=8))
        before = p.read_text()
        assert run_add_fiducials(p) == 1
        assert p.read_text() == before
        assert "free fiducial sites" in capsys.readouterr().err

    def test_second_run_is_idempotent(self, tmp_path, capsys):
        p = _write(tmp_path, _board(width=120, height=80))
        assert run_add_fiducials(p) == 0
        before = p.read_text()
        assert run_add_fiducials(p) == 0
        assert p.read_text() == before
        assert len(_fids(p)) == 6
        assert "already satisfied" in capsys.readouterr().out

    def test_back_fiducial_pads_on_back_layers(self, tmp_path):
        trk = '(segment (start 1 3.5) (end 20 3.5) (width 0.25) (layer "F.Cu") (net 0) (uuid "t1"))'
        p = _write(tmp_path, _board(extra=trk))
        assert run_add_fiducials(p, sides="back") == 0
        for f in _fids(p):
            assert f.layer == "B.Cu"
            for pad in f.pads:
                assert "F.Cu" not in pad.layers and "B.Cu" in pad.layers
                assert "B.Mask" in pad.layers

    def test_back_fiducial_text_is_mirrored(self, tmp_path):
        trk = '(segment (start 1 3.5) (end 20 3.5) (width 0.25) (layer "F.Cu") (net 0) (uuid "t1"))'
        p = _write(tmp_path, _board(extra=trk))
        assert run_add_fiducials(p, sides="back") == 0
        from kicad_tools.sexp import parse_sexp

        root = parse_sexp(p.read_text())
        checked = 0
        for fp in root.find_all("footprint"):
            if fp.find_child("layer").get_string(0) != "B.Cu":
                continue
            for t in fp.iter_children():
                if t.tag in ("property", "fp_text"):
                    layer = t.find_child("layer")
                    if layer is None or not layer.get_string(0).startswith("B."):
                        continue
                    if t.find_child("effects") is None:
                        continue
                    just = t.find_child("effects").find_child("justify")
                    assert just is not None and any(
                        c.is_atom and c.value == "mirror" for c in just.children
                    ), t.to_string()[:80]
                    checked += 1
        assert checked >= 6

    def test_bad_sides(self, tmp_path):
        p = _write(tmp_path, _board())
        assert run_add_fiducials(p, sides="top") == 1


def test_parser_has_add_fiducials():
    from kicad_tools.cli.parser import create_parser

    args = create_parser().parse_args(
        ["pcb", "add-fiducials", "x.kicad_pcb", "--sides", "front", "--count", "4", "--dry-run"]
    )
    assert args.pcb_command == "add-fiducials"
    assert args.count == 4 and args.dry_run and args.edge_margin == 3.0


def test_nonzero_origin_avoids_track(tmp_path):
    trk = '(segment (start 103 83) (end 112 83) (width 0.25) (layer "F.Cu") (net 0) (uuid "t1"))'
    p = _write(tmp_path, _board(origin=(100, 80), extra=trk))
    assert run_add_fiducials(p, sides="front") == 0
    for f in _fids(p):
        x, y = f.position
        dx = max(3 - x, 0, x - 12)
        assert (dx**2 + (y - 3) ** 2) ** 0.5 >= 2.0


def test_eligible_sites_are_in_grid_order(tmp_path):
    p = _write(tmp_path, _board())
    sites = eligible_sites(PCB.load(p), [], 2.0, 3.0)
    assert sites[:3] == [(3.5, 3.5), (3.5, 4.0), (3.5, 4.5)]
    assert sites == sorted(sites)  # x-major, then y: the order both scans walk


def test_eligible_sites_needs_a_closed_outline(tmp_path):
    p = _write(tmp_path, '(kicad_pcb (version 20240108) (generator "test") (net 0 ""))')
    with pytest.raises(ValueError, match="no closed Edge.Cuts outline"):
        eligible_sites(PCB.load(p), [], 2.0, 3.0)


def _sheet_rim(site, origin=(100, 80), size=(30, 20)) -> float:
    """Distance from a board-relative ``site`` to the nearest outer board edge, in mm."""
    x, y = site[0] + origin[0], site[1] + origin[1]
    x0, y0 = origin
    return min(x - x0, y - y0, x0 + size[0] - x, y0 + size[1] - y)


# Each opening spans sheet (102, 82) to (108, 88): 2 mm in from the top-left
# corner of the 30 x 20 mm board at (100, 80), so its 3 mm rim swallows the
# placer's usual (3.5, 3.5) site.
_CUTOUT_RECT = (
    "(gr_rect (start 102 82) (end 108 88) (stroke (width 0.1) (type default)) "
    '(fill none) (layer "Edge.Cuts"))'
)
_CUTOUT_CIRCLE = (
    "(gr_circle (center 105 85) (end 108 85) (stroke (width 0.1) (type default)) "
    '(fill none) (layer "Edge.Cuts"))'
)
_CUTOUT_FP_RECT = (
    '(footprint "Conn:Cutout" (layer "F.Cu") (at 105 85) '
    '(property "Reference" "X1" (at 0 0 0) (layer "F.Fab")) '
    "(fp_rect (start -3 -3) (end 3 3) (stroke (width 0.1) (type default)) "
    '(fill none) (layer "Edge.Cuts")))'
)


def _cutout_board(extra: str) -> str:
    """The issue's 30 x 20 mm board at (100, 80), with ``extra`` graphics."""
    return _board(width=30, height=20, origin=(100, 80), extra=extra)


@pytest.mark.parametrize(
    "cutout,first",
    [
        pytest.param(_CUTOUT_RECT, (3.5, 11.5), id="gr_rect"),
        pytest.param(_CUTOUT_CIRCLE, (3.5, 11.0), id="gr_circle"),
        pytest.param(_CUTOUT_FP_RECT, (3.5, 11.5), id="fp_rect"),
    ],
)
def test_sites_clear_the_rim_of_a_cutout(tmp_path, capsys, cutout, first):
    """Issue #12150: insetting only the largest contour put FID1 inside an opening."""
    from shapely.geometry import Point, box

    opening = box(102, 82, 108, 88)
    p = _write(tmp_path, _cutout_board(cutout))
    assert run_add_fiducials(p, sides="front", dry_run=True, output_format="json") == 0
    plan = [(f["x"], f["y"]) for f in json.loads(capsys.readouterr().out)["fiducials"]]
    assert run_add_fiducials(p, sides="front", output_format="json") == 0
    saved = [(f["x"], f["y"]) for f in json.loads(capsys.readouterr().out)["fiducials"]]
    assert plan == saved == [first, (26.5, 16.5), (3.5, 16.5)]
    for x, y in [f.position for f in _fids(p)]:  # the reloaded file, board-relative
        assert _sheet_rim((x, y)) >= 3.0
        assert opening.distance(Point(x + 100, y + 80)) >= 3.0


def test_diagonal_cutout_corner_keeps_the_full_edge_margin(tmp_path):
    """The polygonal inset admits (3.5, 3.5), just 2.996665 mm from the corner."""
    from shapely.geometry import Point, box

    cutout = _CUTOUT_RECT.replace("(start 102 82)", "(start 104.8 86.2)")
    p = _write(tmp_path, _cutout_board(cutout))
    opening = box(104.8, 86.2, 108, 88)
    assert run_add_fiducials(p, sides="front") == 0
    sites = [fp.position for fp in _fids(p)]
    assert len(sites) == 3
    for x, y in sites:
        assert opening.distance(Point(x + 100, y + 80)) >= 3.0


@pytest.mark.parametrize("dry_run", [True, False])
def test_cutout_rim_narrower_than_the_edge_margin_fails_without_writing(tmp_path, capsys, dry_run):
    """A 1 mm rim around an opening is board material, but not 3 mm of it."""
    rim = (
        "(gr_rect (start 101 81) (end 129 99) (stroke (width 0.1) (type default)) "
        '(fill none) (layer "Edge.Cuts"))'
    )
    p = _write(tmp_path, _cutout_board(rim))
    before = p.read_text()
    assert run_add_fiducials(p, sides="front", dry_run=dry_run, output_format="json") == 1
    assert "edge margin" in json.loads(capsys.readouterr().out)["error"]
    assert p.read_text() == before


def test_small_closure_gap_keeps_the_single_outline_behaviour(tmp_path):
    """The material scan refuses a 0.001 mm gap the schema joins; the outline still serves."""
    solid = _write(tmp_path, _board())
    assert run_add_fiducials(solid, sides="front") == 0
    expected = [f.position for f in _fids(solid)]
    assert expected == [(3.5, 3.5), (56.5, 36.5), (3.5, 36.5)]

    gapped = _board().replace("(end 0 0)", "(end 0 0.001)")  # last edge stops short
    (tmp_path / "gapped").mkdir()
    other = _write(tmp_path / "gapped", gapped)
    assert run_add_fiducials(other, sides="front") == 0
    assert [f.position for f in _fids(other)] == expected


def test_gapped_rounded_outline_is_still_a_lone_outline(tmp_path):
    """Arc corners and a 5 um gap: no edge may be mistaken for a second contour."""
    from kicad_tools.analysis.layout_quality import board_material_geometry

    k = 5 * (1 - 0.5**0.5)
    lines = [((5, 0), (55, 0)), ((60, 5), (60, 35)), ((55, 40), (5, 40)), ((0, 35), (0, 5.005))]
    arcs = [
        ((55, 0), (60 - k, k), (60, 5)),
        ((60, 35), (60 - k, 40 - k), (55, 40)),
        ((5, 40), (k, 40 - k), (0, 35)),
        ((0, 5), (k, k), (5, 0)),
    ]
    text = "".join(
        f"(gr_line (start {a} {b}) (end {c} {d}) "
        '(stroke (width 0.1) (type default)) (layer "Edge.Cuts"))\n'
        for (a, b), (c, d) in lines
    ) + "".join(
        f"(gr_arc (start {a} {b}) (mid {c:.6f} {d:.6f}) (end {e} {f}) "
        '(stroke (width 0.1) (type default)) (layer "Edge.Cuts"))\n'
        for (a, b), (c, d), (e, f) in arcs
    )
    p = _write(tmp_path, f'(kicad_pcb (version 20240108) (generator "test") (net 0 "") {text})')
    pcb = PCB.load(p)
    assert board_material_geometry(pcb) is None
    assert eligible_sites(pcb, [], 2.0, 3.0)


def _edge_rect(x0, y0, x1, y1, gap=0.0) -> str:
    """Four Edge.Cuts lines around a rectangle, the last stopping ``gap`` mm short."""
    pts = [(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0 + gap)]
    return "\n".join(
        f"(gr_line (start {ax} {ay}) (end {bx} {by}) "
        '(stroke (width 0.1) (type default)) (layer "Edge.Cuts"))'
        for (ax, ay), (bx, by) in zip(pts, pts[1:], strict=False)
    )


def _closed_footprint_slot(x, y, rotation=0) -> str:
    """A 2 x 13 mm slot with an ``fp_curve`` end, which the material scan refuses."""
    return (
        f'(footprint "Conn:Slot" (layer "F.Cu") (at {x} {y} {rotation}) '
        '(property "Reference" "X1" (at 0 0 0) (layer "F.Fab")) '
        '(fp_line (start 0 0) (end 2 0) (layer "Edge.Cuts")) '
        '(fp_line (start 2 0) (end 2 13) (layer "Edge.Cuts")) '
        '(fp_curve (pts (xy 2 13) (xy 2 14) (xy 0 14) (xy 0 13)) (layer "Edge.Cuts")) '
        '(fp_line (start 0 13) (end 0 0) (layer "Edge.Cuts")))'
    )


_STRAY_LINE = (
    '(gr_line (start 115 90) (end 120 90) (stroke (width 0.1) (type default)) (layer "Edge.Cuts"))'
)
_GAPPED_OUTER = ("(end 100 80)", "(end 100 80.005)")  # last outer edge stops 5 um short
_BIG_CUTOUT = _edge_rect(102, 82, 114, 94)  # wide enough to hold a whole 3 mm margin


@pytest.mark.parametrize(
    "slot",
    [
        pytest.param(_edge_rect(4.5, 2, 6.5, 15, gap=0.005), id="gapped-slot"),
        pytest.param(
            _closed_footprint_slot(4.5, 2),
            id="closed-footprint-slot",
        ),
    ],
)
def test_fallback_keeps_saved_sites_clear_of_semicircular_notch(tmp_path, slot):
    """The two chords through the arc's midpoint leave (10, 6.5) inside the notch."""
    from kicad_tools.analysis.layout_quality import board_material_geometry

    text = _board(width=60, height=50, extra=slot).replace(
        "(gr_line (start 0 0) (end 60 0)",
        '(gr_line (start 0 0) (end 8 0) (layer "Edge.Cuts")) '
        '(gr_arc (start 8 0) (mid 28 20) (end 48 0) (layer "Edge.Cuts")) '
        "(gr_line (start 48 0) (end 60 0)",
    )
    p = _write(tmp_path, text)
    assert board_material_geometry(PCB.load(p)) is None
    assert run_add_fiducials(p, sides="front") == 0
    sites = [fp.position for fp in _fids(p)]
    assert len(sites) == 3
    for x, y in sites:
        assert math.hypot(x - 28, y) >= 20 + 3


def _rect_outline_board(tmp_path, radius, extra=""):
    """A 60 x 50 mm board whose outer edge is one ``gr_rect`` with rounded corners."""
    return _write(
        tmp_path,
        '(kicad_pcb (version 20240108) (generator "test") (net 0 "") '
        f"(gr_rect (start 0 0) (end 60 50) (radius {radius}) "
        '(stroke (width 0.1) (type default)) (fill none) (layer "Edge.Cuts"))'
        f"{extra})",
    )


@pytest.mark.parametrize(
    "extra",
    [
        pytest.param(_closed_footprint_slot(20, 10), id="closed-footprint-slot"),
        pytest.param(_edge_rect(20, 10, 22, 23) * 2, id="duplicated-cutout"),
        pytest.param(_edge_rect(20, 10, 22, 23, gap=0.005), id="gapped-cutout"),
    ],
)
@pytest.mark.parametrize("radius", [10, 14])
def test_fallback_keeps_the_radius_of_a_rounded_outer_rect(tmp_path, extra, radius):
    """An unrelated cutout squared the outer corners: FID1 landed 0.849 mm off the board."""
    from kicad_tools.analysis.layout_quality import board_material_geometry

    plain = _rect_outline_board(tmp_path, radius)
    assert run_add_fiducials(plain, sides="front") == 0
    expected = [fp.position for fp in _fids(plain)]

    (tmp_path / "cutout").mkdir()
    p = _rect_outline_board(tmp_path / "cutout", radius, extra)
    assert board_material_geometry(PCB.load(p)) is None
    assert run_add_fiducials(p, sides="front") == 0
    sites = [fp.position for fp in _fids(p)]
    assert sites == expected  # the cutout is nowhere near the three corners
    for x, y in sites:
        # Inside the true outline by 3 mm: distance to the rectangle of corner centres.
        dx = max(radius - x, x - (60 - radius), 0)
        dy = max(radius - y, y - (50 - radius), 0)
        assert radius - math.hypot(dx, dy) >= 3.0


def test_fallback_places_a_rotated_footprint_curve_in_the_board_frame(tmp_path):
    """Rotated by 90 degrees, the slot runs along +x from (4.5, 6) and covers y 4 to 6."""
    from shapely.geometry import Point, box

    p = _write(tmp_path, _board(extra=_closed_footprint_slot(4.5, 6, 90)))
    assert run_add_fiducials(p, sides="front") == 0
    sites = [fp.position for fp in _fids(p)]
    assert len(sites) == 3
    for x, y in sites:
        assert box(4.5, 4, 17.5, 6).distance(Point(x, y)) >= 3.0


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("inset", [0.009, 0.1])
def test_opening_hugging_a_gapped_outer_edge_fails_without_writing(
    tmp_path, capsys, inset, dry_run
):
    """All four inner edges lie within the join tolerance of the outer edge."""
    from kicad_tools.analysis.layout_quality import board_material_geometry

    text = _cutout_board(
        f"(gr_rect (start {100 + inset} {80 + inset}) (end {130 - inset} {100 - inset}) "
        '(stroke (width 0.1) (type default)) (fill none) (layer "Edge.Cuts"))'
    )
    assert text.count("(end 100 80)") == 1
    p = _write(tmp_path, text.replace("(end 100 80)", "(end 100 80.001)"))
    assert board_material_geometry(PCB.load(p)) is None
    before = p.read_text()
    assert run_add_fiducials(p, sides="front", dry_run=dry_run, output_format="json") == 1
    assert "edge margin" in json.loads(capsys.readouterr().out)["error"]
    assert p.read_text() == before


@pytest.mark.parametrize(
    "last_edge",
    [
        pytest.param('(gr_line (start 0 40) (end 0 -0.005) (layer "Edge.Cuts"))', id="overshoot"),
        pytest.param(
            '(gr_arc (start 0 40) (mid 0 20) (end 0 0) (layer "Edge.Cuts"))', id="collinear-arc"
        ),
    ],
)
def test_lone_outline_the_material_scan_refuses_still_serves(tmp_path, last_edge):
    from kicad_tools.analysis.layout_quality import board_material_geometry

    lines = _board().splitlines()
    index = next(i for i, line in enumerate(lines) if "(start 0 40) (end 0 0)" in line)
    lines[index] = last_edge
    p = _write(tmp_path, "\n".join(lines))
    assert board_material_geometry(PCB.load(p)) is None
    assert run_add_fiducials(p, sides="front") == 0
    # The overshoot also moves the board origin by its 5 um.
    expected = [(3.5, 3.5), (56.5, 36.5), (3.5, 36.5)]
    for fid, site in zip(_fids(p), expected, strict=True):
        assert fid.position == pytest.approx(site, abs=0.01)


@pytest.mark.parametrize(
    "extra,gapped_outer,openings",
    [
        pytest.param(_CUTOUT_RECT, True, [(102, 82, 108, 88)], id="gapped-outer"),
        pytest.param(_BIG_CUTOUT, True, [(102, 82, 114, 94)], id="gapped-outer-12mm-opening"),
        pytest.param(_CUTOUT_CIRCLE, True, [(103, 83, 107, 87)], id="gapped-outer-circle"),
        pytest.param(
            _edge_rect(102, 82, 114, 94, gap=0.005), False, [(102, 82, 114, 94)], id="gapped-cutout"
        ),
        pytest.param(
            _edge_rect(102, 82, 114, 94, gap=0.005) + _edge_rect(114, 94, 116, 96),
            False,
            [(102, 82, 114, 94), (114, 94, 116, 96)],
            id="joinable-cutout-touching-closed-loop",
        ),
        pytest.param(_BIG_CUTOUT * 2, False, [(102, 82, 114, 94)], id="duplicated-cutout"),
        pytest.param(
            _edge_rect(102, 82, 110, 90) + _edge_rect(106, 82.5, 114, 90.5),
            False,
            [(102, 82, 110, 90), (106, 82.5, 114, 90.5)],
            id="overlapping-cutouts",
        ),
    ],
)
def test_sites_clear_a_cutout_the_material_scan_refuses(tmp_path, extra, gapped_outer, openings):
    """Without resolved material, the primary outline alone put FID1 in the opening."""
    from shapely.geometry import Point, box

    from kicad_tools.analysis.layout_quality import board_material_geometry

    text = _cutout_board(extra)
    if gapped_outer:
        assert text.count(_GAPPED_OUTER[0]) == 1
        text = text.replace(*_GAPPED_OUTER)
    p = _write(tmp_path, text)
    assert board_material_geometry(PCB.load(p)) is None
    assert run_add_fiducials(p, sides="front") == 0
    sites = [f.position for f in _fids(p)]
    assert len(sites) == 3
    for x, y in sites:
        assert _sheet_rim((x, y)) >= 3.0
        for opening in openings:
            assert box(*opening).distance(Point(x + 100, y + 80)) >= 3.0


@pytest.mark.parametrize(
    "extra",
    [
        pytest.param(_CUTOUT_RECT + _STRAY_LINE, id="stray-line"),
        pytest.param(_CUTOUT_RECT + _STRAY_LINE * 2, id="duplicated-open-line"),
        pytest.param(_edge_rect(102, 82, 114, 94, gap=0.05), id="cutout-gap-beyond-tolerance"),
        pytest.param(
            _edge_rect(102, 82, 114, 94, gap=0.05) + _edge_rect(114, 94, 116, 96),
            id="open-cutout-touching-closed-loop",
        ),
        pytest.param(
            _BIG_CUTOUT + '(gr_line (start 102 88) (end 114 88) (layer "Edge.Cuts"))',
            id="open-line-touching-loop-at-both-ends",
        ),
    ],
)
def test_open_contour_beside_the_outline_fails_without_writing(tmp_path, capsys, extra):
    p = _write(tmp_path, _cutout_board(extra))
    before = p.read_text()
    assert run_add_fiducials(p, sides="front", output_format="json") == 1
    assert "open contour" in json.loads(capsys.readouterr().out)["error"]
    assert p.read_text() == before


@pytest.mark.parametrize("outer", ["duplicated", "open"])
def test_cutout_is_not_taken_for_the_board_when_the_outer_edge_is_unusable(tmp_path, outer):
    """``get_board_outline`` then returns the opening, the only closed contour left."""
    text = _cutout_board(_BIG_CUTOUT)
    if outer == "duplicated":
        text = _cutout_board(_BIG_CUTOUT + _edge_rect(100, 80, 130, 100))
    else:
        text = text.replace("(end 100 80)", "(end 100 80.5)")
    p = _write(tmp_path, text)
    before = p.read_text()
    assert run_add_fiducials(p, sides="front") == 1
    assert p.read_text() == before


@pytest.mark.parametrize("owner", ["board", "footprint"])
@pytest.mark.parametrize(
    "layers,restrictions,blocked_layers",
    [
        ('(layers "F.Cu" "B.Cu")', "(pads not_allowed)", {"F.Cu", "B.Cu"}),
        ('(layers "F&B.Cu")', "(footprints not_allowed)", {"F.Cu", "B.Cu"}),
        ('(layer "F.Cu")', "(pads not_allowed) (footprints not_allowed)", {"F.Cu"}),
        ('(layer "B.Cu")', "(pads not_allowed)", {"B.Cu"}),
        ('(layers "F.Cu" "B.Cu")', "(vias not_allowed)", set()),
    ],
    ids=["pads-both", "footprints-both", "pads-and-footprints-front", "pads-back", "vias-only"],
)
def test_rule_area_limits_fiducials_on_its_copper_layers(
    tmp_path, owner, layers, restrictions, blocked_layers
):
    from shapely.geometry import Point, box

    from kicad_tools.cli import main
    from kicad_tools.cli.pcb_add_fiducials import DEFAULT_KEEPOUT_MM

    # KiCad stores rule-area vertices in board-file coordinates for either owner.
    zone = f"""(zone (net 0) (net_name "") {layers} (keepout {restrictions})
        (polygon (pts (xy 100 100) (xy 111 100) (xy 111 111) (xy 100 111))))"""
    if owner == "footprint":
        zone = f"""(footprint "RF:Antenna" (layer "F.Cu") (at 105 105)
            (property "Reference" "AE1" (at 0 0) (layer "F.SilkS") (hide yes)) {zone})"""
    path = _write(tmp_path, _board(origin=(100, 100), extra=zone))
    assert main(["pcb", "add-fiducials", str(path), "--sides", "front,back"]) == 0

    fids = _fids(path)
    region = box(0, 0, 11, 11)  # PCB.load returns board-relative positions.
    for layer in ("F.Cu", "B.Cu"):
        sites = [fp.position for fp in fids if fp.layer == layer]
        assert len(sites) == 3
        assert not _collinear(sites)
        if layer in blocked_layers:
            assert all(region.distance(Point(site)) > DEFAULT_KEEPOUT_MM for site in sites)
        else:
            assert (3.5, 3.5) in sites


class _FP:
    def __init__(self, name="", reference="", tags=""):
        self.name, self.reference, self.tags = name, reference, tags


@pytest.mark.parametrize(
    "fp,expected",
    [
        (_FP("Fiducial:Fiducial_1mm_Mask2mm"), True),
        (_FP("projlib:Fiducial_1mm_Mask2mm_Clear3mm", "FID1"), True),
        (_FP("Fiducial_NoColon"), True),
        (_FP("projlib:Mark", "FID12"), True),
        (_FP("projlib:Mark", "U1", "Global FiDuCial mark"), True),
        (_FP("Resistor_SMD:R_0603", "R1", "resistor"), False),
        (_FP("Resistor_SMD:R_0603", "R1"), False),
        (_FP("lib:NotAFiducialPrefix", "C1"), False),
    ],
)
def test_is_fiducial_predicate(fp, expected):
    assert _is_fiducial(fp) is expected


def test_project_library_fiducials_are_idempotent(tmp_path):
    fids = "".join(
        f"""(footprint "projlib:Fiducial_1mm_Mask2mm_Clear3mm"
    (layer "F.Cu") (uuid "fid-{i}") (at {x} {y})
    (property "Reference" "FID{i}" (at 0 0 0) (layer "F.SilkS"))
    (property "Value" "Fiducial" (at 0 0 0) (layer "F.Fab"))
    (pad "" smd circle (at 0 0) (size 1 1) (layers "F.Cu" "F.Mask")))
  """
        for i, (x, y) in enumerate([(5, 5), (55, 5), (30, 35)], start=1)
    )
    path = _write(tmp_path, _board(extra=fids))
    before = len(_fids(path))
    run_add_fiducials(path, sides="front")
    assert len(_fids(path)) == before


_THT_BACK_PART = """(footprint "Connector_PinHeader_2.54mm:PinHeader_1x02"
    (layer "B.Cu")
    (uuid "fp-j1")
    (at 10 10)
    (property "Reference" "J1" (at 0 -1.5 0) (layer "B.SilkS"))
    (property "Value" "hdr" (at 0 1.5 0) (layer "B.Fab"))
    (pad "1" thru_hole circle (at 0 0) (size 1.7 1.7) (drill 1.0) (layers "*.Cu" "*.Mask") (net 0 ""))
    (pad "2" thru_hole circle (at 0 2.54) (size 1.7 1.7) (drill 1.0) (layers "*.Cu" "*.Mask") (net 0 "")))"""


def test_populated_skips_side_with_only_through_hole_parts(tmp_path):
    p = _write(tmp_path, _board(extra=_THT_BACK_PART))
    assert run_add_fiducials(p, sides="populated") == 0
    fids = _fids(p)
    assert len(fids) == 3
    assert {f.layer for f in fids} == {"F.Cu"}


def test_populated_counts_smd_pads_without_attr_token(tmp_path):
    # ``_board`` footprints carry no ``(attr ...)`` token, only SMD pads.
    p = _write(tmp_path, _board(back_part=True))
    assert run_add_fiducials(p, sides="populated") == 0
    assert {f.layer for f in _fids(p)} == {"B.Cu"}


def test_populated_counts_attr_smd_without_smd_pads(tmp_path):
    part = """(footprint "X:Y" (layer "B.Cu") (uuid "fp-x") (at 10 10) (attr smd)
    (property "Reference" "U9" (at 0 0 0) (layer "B.SilkS"))
    (property "Value" "x" (at 0 0 0) (layer "B.Fab")))"""
    p = _write(tmp_path, _board(extra=part))
    assert run_add_fiducials(p, sides="populated") == 0
    assert {f.layer for f in _fids(p)} == {"F.Cu", "B.Cu"}


def test_populated_ignores_dnp_style_smd_on_back(tmp_path):
    part = """(footprint "Resistor_SMD:R_0402" (layer "B.Cu") (uuid "fp-r9") (at 10 10)
    (attr smd exclude_from_bom)
    (property "Reference" "R9" (at 0 0 0) (layer "B.SilkS"))
    (property "Value" "x" (at 0 0 0) (layer "B.Fab"))
    (pad "1" smd roundrect (at 0 0) (size 0.5 0.5) (layers "B.Cu") (net 0 "")))"""
    p = _write(tmp_path, _board(extra=part))
    assert run_add_fiducials(p, sides="populated") == 0
    assert {f.layer for f in _fids(p)} == {"F.Cu"}


_DNP_BACK_PART = """(footprint "Resistor_SMD:R_0402" (layer "B.Cu") (uuid "fp-r8") (at 10 10)
    (attr smd {attrs})
    (property "Reference" "R8" (at 0 0 0) (layer "B.SilkS"))
    (property "Value" "x" (at 0 0 0) (layer "B.Fab"))
    (pad "1" smd roundrect (at 0 0) (size 0.5 0.5) (layers "B.Cu") (net 0 "")))"""


@pytest.mark.parametrize("attrs", ["dnp", "dnp exclude_from_bom"])
def test_populated_ignores_bom_included_dnp_smd_on_back(tmp_path, attrs):
    """Issue #9480: an SMD+DNP part is not placed, so it populates no side."""
    p = _write(tmp_path, _board(extra=_DNP_BACK_PART.format(attrs=attrs)))
    assert run_add_fiducials(p, sides="populated") == 0
    fids = _fids(p)
    assert len(fids) == 3
    assert {f.layer for f in fids} == {"F.Cu"}


def test_populated_dnp_part_does_not_unpopulate_side_with_live_part(tmp_path):
    """Issue #9480: a second, non-DNP SMD part still populates the face."""
    live = _DNP_BACK_PART.format(attrs="").replace('"fp-r8"', '"fp-r7"').replace("R8", "R7")
    p = _write(tmp_path, _board(extra=_DNP_BACK_PART.format(attrs="dnp") + live))
    assert run_add_fiducials(p, sides="populated") == 0
    assert {f.layer for f in _fids(p)} == {"F.Cu", "B.Cu"}


def test_populated_through_hole_only_board_has_no_populated_side(tmp_path, capsys):
    body = (
        _board()
        .replace("Resistor_SMD:R_0402", "Resistor_THT:R_Axial")
        .replace("smd roundrect", "thru_hole circle")
    )
    p = _write(tmp_path, body)
    assert run_add_fiducials(p, sides="populated") != 0
    assert _fids(p) == []
