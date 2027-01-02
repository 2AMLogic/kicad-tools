"""Tests for centering a PCB on its drawing sheet (kct pcb center-on-sheet).

Root cause covered: generated boards either sat at a fixed (100, 100) origin
on A4 (large boards overlap the title block) or on a tight (paper "User")
page (board hugs the frame corner).  The centering transform is a rigid,
grid-snapped translation of ALL geometry done with pure text editing and
exact decimal arithmetic, so routing / 45-degree copper / DRC are preserved.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from kicad_tools.pcb.center_sheet import (
    DEFAULT_FRAME_MARGIN_MM,
    DEFAULT_TITLE_BLOCK_MM,
    CenterReport,
    center_on_sheet,
    center_pcb_text,
    centered_origin,
    edge_cuts_bbox,
    select_paper,
    translate_pcb_text,
    usable_area,
)
from kicad_tools.schema.pcb import PCB

# --------------------------------------------------------------------------
# Fixtures
# --------------------------------------------------------------------------


def make_pcb(paper: str = '(paper "A4")', extra: str = "") -> str:
    """A minimal .kicad_pcb text with a 30x20 board at (100, 100)."""
    return f"""(kicad_pcb
\t(version 20240108)
\t(generator "test")
\t{paper}
\t(layers
\t\t(0 "F.Cu" signal)
\t\t(31 "B.Cu" signal)
\t)
\t(net 0 "")
\t(net 1 "GND")
\t(gr_rect
\t\t(start 100 100)
\t\t(end 130 120)
\t\t(layer "Edge.Cuts")
\t\t(width 0.1)
\t)
\t(footprint "Lib:FP"
\t\t(layer "F.Cu")
\t\t(at 105 110 90)
\t\t(pad "1" smd rect
\t\t\t(at -0.9125 0 90)
\t\t\t(size 1 1)
\t\t\t(layers "F.Cu")
\t\t)
\t)
\t(segment
\t\t(start 105 110)
\t\t(end 110.05 115.05)
\t\t(width 0.25)
\t\t(layer "F.Cu")
\t\t(net 1)
\t)
\t(via
\t\t(at 110.05 115.05)
\t\t(size 0.6)
\t\t(drill 0.3)
\t\t(layers "F.Cu" "B.Cu")
\t\t(net 1)
\t)
\t(zone
\t\t(net 1)
\t\t(net_name "GND")
\t\t(layer "F.Cu")
\t\t(polygon
\t\t\t(pts
\t\t\t\t(xy 100 100)
\t\t\t\t(xy 130 100)
\t\t\t\t(xy 130 120)
\t\t\t\t(xy 100 120)
\t\t\t)
\t\t)
\t\t(filled_polygon
\t\t\t(layer "F.Cu")
\t\t\t(pts
\t\t\t\t(xy 100.25 100.25)
\t\t\t\t(xy 129.75 100.25)
\t\t\t\t(xy 129.75 119.75)
\t\t\t)
\t\t)
\t)
{extra})
"""


A4_W, A4_H = 297.0, 210.0
USABLE_CX = (DEFAULT_FRAME_MARGIN_MM + (A4_W - DEFAULT_FRAME_MARGIN_MM)) / 2  # 148.5
USABLE_CY = (
    DEFAULT_FRAME_MARGIN_MM + (A4_H - DEFAULT_FRAME_MARGIN_MM - DEFAULT_TITLE_BLOCK_MM)
) / 2  # 87.5


# --------------------------------------------------------------------------
# Sheet geometry helpers
# --------------------------------------------------------------------------


class TestSheetGeometry:
    def test_usable_area_a4(self):
        assert usable_area(297, 210) == (10.0, 10.0, 287.0, 165.0)

    def test_select_paper_small_board(self):
        assert select_paper(30, 25) == "A4"

    def test_select_paper_respects_title_block(self):
        # 130 mm tall board: A4 usable height is 155, slack (155-130)/2 < 15
        assert select_paper(100, 130) == "A3"

    def test_select_paper_huge_board_returns_none(self):
        assert select_paper(2000, 2000) is None

    def test_centered_origin_a4(self):
        # 30x20 board on A4: usable center (148.5, 87.5)
        assert centered_origin(30, 20) == (133.5, 77.5)

    def test_centered_origin_snaps_to_grid(self):
        ox, oy = centered_origin(33.333, 20.777)
        assert round(ox / 0.05, 6) == round(ox / 0.05)
        assert round(oy / 0.05, 6) == round(oy / 0.05)

    def test_centered_origin_unknown_paper(self):
        with pytest.raises(ValueError, match="Unknown paper"):
            centered_origin(30, 20, "B5")


# --------------------------------------------------------------------------
# Bounding box discovery
# --------------------------------------------------------------------------


class TestEdgeCutsBbox:
    def test_rect_outline(self):
        assert edge_cuts_bbox(make_pcb()) == (100.0, 100.0, 130.0, 120.0)

    def test_line_outline(self):
        text = """(kicad_pcb
\t(paper "A4")
\t(gr_line (start 10 20) (end 50 20) (layer "Edge.Cuts"))
\t(gr_line (start 50 20) (end 50 60) (layer "Edge.Cuts"))
\t(gr_line (start 10 21) (end 50 21) (layer "F.SilkS"))
)
"""
        assert edge_cuts_bbox(text) == (10.0, 20.0, 50.0, 60.0)

    def test_no_outline(self):
        text = '(kicad_pcb\n\t(paper "A4")\n)\n'
        assert edge_cuts_bbox(text) is None


# --------------------------------------------------------------------------
# Rigid translation exactness
# --------------------------------------------------------------------------


class TestTranslationExactness:
    def test_centers_bbox_in_usable_area(self):
        new_text, report = center_pcb_text(make_pcb())
        bbox = edge_cuts_bbox(new_text)
        assert bbox is not None
        cx = (bbox[0] + bbox[2]) / 2
        cy = (bbox[1] + bbox[3]) / 2
        assert cx == pytest.approx(USABLE_CX, abs=0.025)
        assert cy == pytest.approx(USABLE_CY, abs=0.025)

    def test_delta_is_grid_snapped(self):
        _, report = center_pcb_text(make_pcb())
        assert round(report.dx_mm / 0.05, 6) == round(report.dx_mm / 0.05)
        assert round(report.dy_mm / 0.05, 6) == round(report.dy_mm / 0.05)

    def test_coordinates_are_exact_decimal_strings(self):
        # 30x20 board at (100,100) on A4: dx=33.5, dy=-22.5 exactly.
        new_text, report = center_pcb_text(make_pcb())
        assert (report.dx_mm, report.dy_mm) == (33.5, -22.5)
        # segment endpoints shifted exactly, no float noise
        assert "(start 138.5 87.5)" in new_text  # 105+33.5, 110-22.5
        assert "(end 143.55 92.55)" in new_text  # 110.05+33.5, 115.05-22.5

    def test_45_degree_segment_stays_45(self):
        new_text, _ = center_pcb_text(make_pcb())
        # the fixture segment runs (105,110)->(110.05,115.05): exact 45 deg
        assert "(start 138.5 87.5)" in new_text
        assert "(end 143.55 92.55)" in new_text
        # dx == dy still holds exactly in decimal (no float round-trip)
        from decimal import Decimal

        run = Decimal("143.55") - Decimal("138.5")
        rise = Decimal("92.55") - Decimal("87.5")
        assert run == rise == Decimal("5.05")

    def test_footprint_moves_but_pad_relative_coords_do_not(self):
        new_text, _ = center_pcb_text(make_pcb())
        assert "(at 138.5 87.5 90)" in new_text  # footprint at, angle kept
        assert "(at -0.9125 0 90)" in new_text  # pad-relative at untouched

    def test_rotation_angle_preserved(self):
        new_text, _ = center_pcb_text(make_pcb())
        assert new_text.count(" 90)") >= 2  # both (at ... 90) survive

    def test_zone_polygon_and_filled_polygon_translate(self):
        new_text, _ = center_pcb_text(make_pcb())
        assert "(xy 133.5 77.5)" in new_text  # polygon vertex 100,100
        assert "(xy 133.75 77.75)" in new_text  # filled_polygon 100.25,100.25
        assert "(xy 163.25 97.25)" in new_text  # filled_polygon 129.75,119.75

    def test_only_coordinate_atoms_change(self):
        original = make_pcb()
        new_text, _ = center_pcb_text(original)
        # strip all digits: the non-numeric skeleton must be identical
        import re

        skel = re.compile(r"-?\d+(?:\.\d+)?")
        assert skel.sub("#", original) == skel.sub("#", new_text)

    def test_via_translates(self):
        new_text, _ = center_pcb_text(make_pcb())
        assert "(at 143.55 92.55)" in new_text

    def test_gr_text_translates_but_string_content_untouched(self):
        extra = '\t(gr_text "at 100 100"\n\t\t(at 102 118)\n\t\t(layer "F.SilkS")\n\t)\n'
        new_text, _ = center_pcb_text(make_pcb(extra=extra))
        assert '"at 100 100"' in new_text  # quoted string untouched
        assert "(at 135.5 95.5)" in new_text  # gr_text position moved


# --------------------------------------------------------------------------
# Idempotency
# --------------------------------------------------------------------------


def _a4_rect(width: float, height: float, x: float = 100, y: float = 100) -> str:
    return f"""(kicad_pcb
    (paper "A4")
    (gr_rect (start {x} {y}) (end {x + width:.6f} {y + height:.6f}) (layer "Edge.Cuts"))
)
"""


class TestIdempotency:
    def test_second_run_is_noop(self):
        first, r1 = center_pcb_text(make_pcb())
        second, r2 = center_pcb_text(first)
        assert r1.changed
        assert not r2.changed
        assert second == first
        assert (r2.dx_mm, r2.dy_mm) == (0.0, 0.0)

    def test_file_roundtrip_idempotent(self, tmp_path: Path):
        p = tmp_path / "board.kicad_pcb"
        p.write_text(make_pcb())
        r1 = center_on_sheet(p)
        assert r1.changed
        blob = p.read_bytes()
        r2 = center_on_sheet(p)
        assert not r2.changed
        assert p.read_bytes() == blob

    @pytest.mark.parametrize(
        "width, height, grid",
        [
            (30.05, 20, 0.05),
            (10.25, 20, 0.05),
            (30, 10.05, 0.05),
            (30.05, 10.05, 0.05),
            (30.1, 20, 0.1),
            (96.950001, 20, 0.049999),  # Half a step is 24,999.5 nm.
        ],
    )
    def test_half_step_second_run_is_noop(self, tmp_path, width, height, grid):
        pcb = tmp_path / "board.kicad_pcb"
        pcb.write_text(_a4_rect(width, height))
        first = center_on_sheet(pcb, grid=grid)
        assert first.changed
        for delta in (first.dx_mm, first.dy_mm):
            assert delta / grid == pytest.approx(round(delta / grid), abs=1e-12)

        blob = pcb.read_bytes()
        bbox = edge_cuts_bbox(blob.decode())
        assert bbox is not None
        x0, y0, x1, y1 = bbox
        # Either side of a tie is valid. Allow for float noise at the boundary.
        assert (x0 + x1) / 2 == pytest.approx(USABLE_CX, abs=grid / 2 + 1e-12)
        assert (y0 + y1) / 2 == pytest.approx(USABLE_CY, abs=grid / 2 + 1e-12)

        second = center_on_sheet(pcb, grid=grid)
        assert not second.changed
        assert pcb.read_bytes() == blob

    @pytest.mark.parametrize("width", [10.05, 30.05])
    def test_half_step_at_centered_origin_is_noop(self, width):
        text = _a4_rect(width, 20, *centered_origin(width, 20))
        result, report = center_pcb_text(text)
        assert not report.changed
        assert result == text


# --------------------------------------------------------------------------
# Paper handling
# --------------------------------------------------------------------------


class TestPaperHandling:
    def test_user_paper_switches_to_a4(self):
        text = make_pcb(paper='(paper "User" 40 30)')
        new_text, report = center_pcb_text(text)
        assert report.paper_before == "User"
        assert report.paper_after == "A4"
        assert '(paper "A4")' in new_text
        assert "User" not in new_text.split("\n")[3]

    def test_user_paper_large_board_picks_a3(self):
        # 130 mm tall board on a User sheet -> needs A3 for 15 mm slack
        text = """(kicad_pcb
\t(paper "User" 110 140)
\t(gr_rect (start 5 5) (end 105 135) (layer "Edge.Cuts"))
)
"""
        new_text, report = center_pcb_text(text)
        assert report.paper_after == "A3"
        assert '(paper "A3")' in new_text

    def test_standard_paper_kept_when_board_fits(self):
        _, report = center_pcb_text(make_pcb())
        assert report.paper_before == "A4"
        assert report.paper_after == "A4"
        assert not report.paper_changed

    def test_keep_refuses_oversized_board(self):
        text = """(kicad_pcb
\t(paper "User" 40 30)
\t(gr_rect (start 5 5) (end 35 25) (layer "Edge.Cuts"))
)
"""
        with pytest.raises(ValueError, match="does not fit"):
            center_pcb_text(text, paper="keep")

    def test_explicit_paper_forced(self):
        new_text, report = center_pcb_text(make_pcb(), paper="A3")
        assert report.paper_after == "A3"
        assert '(paper "A3")' in new_text

    def test_unknown_paper_rejected(self):
        with pytest.raises(ValueError, match="Unknown paper"):
            center_pcb_text(make_pcb(), paper="B5")

    def test_missing_outline_raises(self):
        with pytest.raises(ValueError, match="Edge.Cuts"):
            center_pcb_text('(kicad_pcb\n\t(paper "A4")\n)\n')


# --------------------------------------------------------------------------
# Title-block avoidance
# --------------------------------------------------------------------------


class TestTitleBlockAvoidance:
    def test_board_lands_above_title_block(self):
        # tall board: 100x130 on A3 (usable y: 10..252-35=252? no: 297h)
        text = """(kicad_pcb
\t(paper "A4")
\t(gr_rect (start 100 100) (end 200 195) (layer "Edge.Cuts"))
)
"""
        new_text, report = center_pcb_text(text)
        # A4 usable bottom edge: 210 - 10 - 35 = 165
        assert report.bbox_after[3] <= 165.0
        assert report.bbox_after[1] >= 10.0

    def test_report_usable_area_matches_constants(self):
        _, report = center_pcb_text(make_pcb())
        assert report.usable_area == (10.0, 10.0, 287.0, 165.0)

    def test_custom_title_block_height(self):
        _, report = center_pcb_text(make_pcb(), title_block=0.0)
        # without a title block the usable center is the frame center
        cy = (report.bbox_after[1] + report.bbox_after[3]) / 2
        assert cy == pytest.approx(105.0, abs=0.025)


# --------------------------------------------------------------------------
# Report / dataclass behavior
# --------------------------------------------------------------------------


class TestReport:
    def test_changed_flags(self):
        _, report = center_pcb_text(make_pcb())
        assert isinstance(report, CenterReport)
        assert report.changed
        assert not report.paper_changed

    def test_dry_run_does_not_write(self, tmp_path: Path):
        p = tmp_path / "board.kicad_pcb"
        p.write_text(make_pcb())
        blob = p.read_bytes()
        report = center_on_sheet(p, dry_run=True)
        assert report.changed
        assert p.read_bytes() == blob

    def test_output_path_leaves_input_untouched(self, tmp_path: Path):
        src = tmp_path / "in.kicad_pcb"
        dst = tmp_path / "out.kicad_pcb"
        src.write_text(make_pcb())
        blob = src.read_bytes()
        center_on_sheet(src, output_path=dst)
        assert src.read_bytes() == blob
        assert dst.exists()
        assert edge_cuts_bbox(dst.read_text()) == (133.5, 77.5, 163.5, 97.5)


# --------------------------------------------------------------------------
# translate_pcb_text (explicit-delta rigid translation; board-07 routing
# frame sandwich, PR #4015)
# --------------------------------------------------------------------------


class TestTranslatePcbText:
    def test_translates_all_geometry_by_explicit_delta(self):
        moved = translate_pcb_text(make_pcb(), 6.5, -60.0)
        assert edge_cuts_bbox(moved) == (106.5, 40.0, 136.5, 60.0)
        assert "(at 111.5 50 90)" in moved  # footprint (at ...) moved
        assert "(at -0.9125 0 90)" in moved  # pad-relative coords untouched
        assert "(start 111.5 50)" in moved  # segment
        assert "(xy 106.75 40.25)" in moved  # filled_polygon vertex

    def test_zero_delta_is_identity(self):
        text = make_pcb()
        assert translate_pcb_text(text, 0.0, 0.0) == text

    def test_round_trip_is_byte_exact(self):
        # The board-07 recipe relies on this: centering then un-centering
        # (and vice versa) must restore every coordinate exactly.
        text = make_pcb()
        there = translate_pcb_text(text, -6.5, -60.0)
        back = translate_pcb_text(there, 6.5, 60.0)
        assert back == text

    def test_delta_snaps_to_grid(self):
        # 6.51 snaps to 6.5 on the default 0.05 mm grid.
        assert translate_pcb_text(make_pcb(), 6.51, 0.0) == translate_pcb_text(make_pcb(), 6.5, 0.0)

    def test_paper_node_is_never_touched(self):
        moved = translate_pcb_text(make_pcb(), 10.0, 10.0)
        assert '(paper "A4")' in moved

    def test_45_degree_copper_stays_exact(self):
        moved = translate_pcb_text(make_pcb(), 3.35, -7.15)
        # fixture segment is exactly 45 deg: (105,110)->(110.05,115.05)
        assert "(start 108.35 102.85)" in moved
        assert "(end 113.4 107.9)" in moved


# --------------------------------------------------------------------------
# Drill/place origin follows the artwork (Issue #11411)
# --------------------------------------------------------------------------


def make_origin_pcb(
    setup: str = "(setup (pad_to_mask_clearance 0) (aux_axis_origin 20 30))",
) -> str:
    """The issue's repro board: 40x20 outline at (20, 30), U1 at (27, 39)."""
    return f"""(kicad_pcb (version 20241229) (generator pcbnew)
  (general (thickness 1.6)) (paper "A4")
  (layers (0 "F.Cu" signal) (2 "B.Cu" signal) (37 "F.SilkS" user "F.Silkscreen") (5 "F.Paste" user "F.Paste") (1 "F.Mask" user "F.Mask") (25 "Edge.Cuts" user))
  {setup}
  (gr_rect (start 20 30) (end 60 50) (stroke (width 0.05) (type default)) (fill none) (layer "Edge.Cuts"))
  (footprint "Test:Mark" (layer "F.Cu") (at 27 39) (attr smd)
    (property "Reference" "U1" (at 0 -1) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15))))
    (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu" "F.Paste" "F.Mask")))
)
"""


def cpl_with_drill_origin(board: Path) -> str:
    """CPL in the frame of ``kicad-cli pcb export pos --use-drill-file-origin``."""
    from kicad_tools.export.pnp import export_pnp
    from kicad_tools.schema.pcb import PCB

    pcb = PCB.load(board)
    return export_pnp(pcb.footprints, pcb_path=board)


class TestDrillPlaceOrigin:
    def test_explicit_origin_shifts_by_the_artwork_delta(self):
        new_text, report = center_pcb_text(make_origin_pcb(), paper="keep")
        assert (report.dx_mm, report.dy_mm) == (108.5, 47.5)
        assert "(aux_axis_origin 128.5 77.5)" in new_text
        assert "(at 135.5 86.5)" in new_text

    def test_translate_pcb_text_shifts_origin_by_explicit_delta(self):
        moved = translate_pcb_text(make_origin_pcb(), -7.25, 3.5)
        assert "(aux_axis_origin 12.75 33.5)" in moved
        assert "(at 19.75 42.5)" in moved

    def test_only_the_origin_node_changes_inside_setup(self):
        setup = (
            "(setup (pad_to_mask_clearance 0.05) (grid_origin 1 2)\n"
            '  (pcbplotparams (plotframeref no) (gerberprecision 6) (outputdirectory ""))\n'
            "  (aux_axis_origin 20 30))"
        )
        new_text, _ = center_pcb_text(make_origin_pcb(setup=setup), paper="keep")
        assert "(pad_to_mask_clearance 0.05) (grid_origin 1 2)" in new_text
        assert (
            '(pcbplotparams (plotframeref no) (gerberprecision 6) (outputdirectory ""))' in new_text
        )
        assert "(aux_axis_origin 128.5 77.5)" in new_text

    @pytest.mark.parametrize(
        "origin, expected",
        [
            ("(aux_axis_origin -3.75 1.2)", "(aux_axis_origin 104.75 48.7)"),
            ("(aux_axis_origin 0 0)", "(aux_axis_origin 108.5 47.5)"),
            ("(aux_axis_origin 20 30.0)", "(aux_axis_origin 128.5 77.5)"),
        ],
    )
    def test_negative_and_fractional_origins(self, origin, expected):
        new_text, _ = center_pcb_text(make_origin_pcb(setup=f"(setup {origin})"), paper="keep")
        assert expected in new_text

    def test_no_origin_leaves_setup_byte_identical(self):
        setup = "(setup (pad_to_mask_clearance 0) (grid_origin 1 2))"
        new_text, _ = center_pcb_text(make_origin_pcb(setup=setup), paper="keep")
        assert setup in new_text
        assert "aux_axis_origin" not in new_text

    def test_legacy_module_board_origin_shifts(self):
        text = make_origin_pcb().replace('(footprint "Test:Mark"', '(module "Test:Mark"')
        new_text, _ = center_pcb_text(text, paper="keep")
        assert "(aux_axis_origin 128.5 77.5)" in new_text
        assert "(at 135.5 86.5)" in new_text

    def test_second_run_is_noop_with_origin(self):
        first, r1 = center_pcb_text(make_origin_pcb(), paper="keep")
        second, r2 = center_pcb_text(first, paper="keep")
        assert r1.changed
        assert not r2.changed
        assert second == first

    def test_round_trip_with_origin_is_byte_exact(self):
        text = make_origin_pcb()
        there = translate_pcb_text(text, 108.5, 47.5)
        assert translate_pcb_text(there, -108.5, -47.5) == text
        centered, report = center_pcb_text(text, paper="keep")
        assert translate_pcb_text(centered, -report.dx_mm, -report.dy_mm) == text

    def test_in_place_centering_keeps_drill_origin_cpl(self, tmp_path: Path):
        board = tmp_path / "origin.kicad_pcb"
        board.write_text(make_origin_pcb())
        before = cpl_with_drill_origin(board)
        assert "U1,,Test:Mark,7.0000,-9.0000" in before
        report = center_on_sheet(board, paper="keep")
        assert report.changed
        assert cpl_with_drill_origin(board) == before

    def test_output_copy_centering_keeps_drill_origin_cpl(self, tmp_path: Path):
        src = tmp_path / "origin.kicad_pcb"
        dst = tmp_path / "centered.kicad_pcb"
        src.write_text(make_origin_pcb())
        before = cpl_with_drill_origin(src)
        center_on_sheet(src, paper="keep", output_path=dst)
        assert src.read_text() == make_origin_pcb()
        assert cpl_with_drill_origin(dst) == before


# --------------------------------------------------------------------------
# Reinforcement sidecar follows the board (Issue #10250)
# --------------------------------------------------------------------------

import json  # noqa: E402
import re  # noqa: E402

from kicad_tools.pcb.reinforcement_sidecar import (  # noqa: E402
    load_wires,
    render_sidecar,
    sidecar_path,
    translate_sidecar_wires,
)


def _pt(x: float, y: float) -> dict[str, float]:
    return {"x": x, "y": y}


def _wires() -> list[dict]:
    """One plain wire anchored on the fixture via, one parallel-copy record."""
    return [
        {
            "net": "GND",
            "layer": "F.Cu",
            "kind": "run",
            "paths": [],
            "leg_start": _pt(105.0, 110.0),
            "leg_end": _pt(110.05, 115.05),
            "anchors": [_pt(105.0, 110.0), _pt(110.05, 115.05)],
            "length_mm": 7.1418,
            "straight_line_mm": 7.1418,
            "wire_gauge_awg": 30,
            "bare_diameter_mm": 0.255,
            "mask_opening": None,
            "status": "ok",
            "reason": "",
        },
        {
            "net": "GND",
            "layer": "F.Cu",
            "kind": "run",
            "strategy": "parallel",
            "copy_layer": "B.Cu",
            "leg_start": _pt(101.0, 101.0),
            "leg_end": _pt(102.0, 101.0),
            "anchors": [],
            "polyline": [_pt(101.0, 101.0), _pt(102.0, 101.0)],
            "copy_segments": [
                {"start": _pt(101.0, 102.0), "end": _pt(102.0, 102.0), "width_mm": 0.3}
            ],
            "stitch_vias": [_pt(101.5, 102.0)],
            "stitch_via_size_mm": 0.6,
            "length_mm": 1.0,
        },
    ]


def _write_reinforced(tmp_path: Path, name: str = "board.kicad_pcb") -> Path:
    pcb = tmp_path / name
    pcb.write_text(make_pcb())
    sidecar_path(pcb).write_text(render_sidecar(_wires()))
    return pcb


def _via_xy(pcb_text: str) -> tuple[float, float]:
    m = re.search(r"\(via\s*\(at ([-\d.]+) ([-\d.]+)\)", pcb_text)
    assert m is not None
    return float(m.group(1)), float(m.group(2))


def _put(record: dict, path: str, value) -> None:
    """Damage the value of ``record`` at dotted ``path`` (``copy_segments.0.end.y``)."""
    keys = [int(key) if key.isdigit() else key for key in path.split(".")]
    node = record
    for key in keys[:-1]:
        node = node[key]
    node[keys[-1]] = value


_MALFORMED_POINTS = [
    pytest.param(
        0,
        ("anchors.0", "not-a-point"),
        ".anchors[0] is a string, expected an object with numeric 'x' and 'y'",
        id="anchor",
    ),
    pytest.param(
        0, ("leg_end.y", True), ".leg_end.y is a boolean, expected a number", id="leg-end"
    ),
    pytest.param(
        1, ("polyline.1", {"y": 101.0}), ".polyline[1] has no 'x', expected a number", id="polyline"
    ),
    pytest.param(
        1,
        ("stitch_vias", {"x": 101.5, "y": 102.0}),
        ".stitch_vias is an object, expected an array of points",
        id="stitch-vias",
    ),
    pytest.param(
        1,
        ("copy_segments.0.start", 7),
        ".copy_segments[0].start is a number, expected an object with numeric 'x' and 'y'",
        id="segment-start",
    ),
    pytest.param(
        1,
        ("copy_segments.0.end.y", "102.0"),
        ".copy_segments[0].end.y is a string, expected a number",
        id="segment-end",
    ),
]


class TestReinforcementSidecar:
    @pytest.mark.parametrize(
        ("bad", "kind"),
        [(None, "null"), ("wire", "a string"), (7, "a number"), ([["net", "GND"]], "an array")],
    )
    def test_refuses_non_object_before_translating(self, tmp_path: Path, bad, kind):
        pcb = _write_reinforced(tmp_path)
        record = sidecar_path(pcb)
        data = json.loads(record.read_bytes())
        data["wires"][1] = bad
        record.write_text(json.dumps(data))
        original_pcb = pcb.read_bytes()
        original_record = record.read_bytes()

        with pytest.raises(ValueError) as error:
            center_on_sheet(pcb)

        assert str(error.value) == f"{record}: wires[1] is {kind}, not a JSON object"
        assert pcb.read_bytes() == original_pcb
        assert record.read_bytes() == original_record

    @pytest.mark.parametrize("dry_run", [False, True], ids=["save", "dry-run"])
    @pytest.mark.parametrize(("index", "damage", "diagnostic"), _MALFORMED_POINTS)
    def test_refuses_a_malformed_point_before_translating(
        self, tmp_path: Path, dry_run, index, damage, diagnostic
    ):
        """Each case damages one coordinate field a translation moves, as
        ``(record index in the file, dotted path, end of the diagnostic)``: it
        is refused before anything is written, on a dry run too, and the
        publication lock is released (Issue #10559)."""
        pcb = _write_reinforced(tmp_path)
        record = sidecar_path(pcb)
        data = json.loads(record.read_bytes())
        _put(data["wires"][index], *damage)
        record.write_text(json.dumps(data))
        original_pcb = pcb.read_bytes()
        original_record = record.read_bytes()

        with pytest.raises(ValueError) as error:
            center_on_sheet(pcb, dry_run=dry_run)

        assert str(error.value) == f"{record}: wires[{index}]{diagnostic}"
        assert pcb.read_bytes() == original_pcb
        assert record.read_bytes() == original_record
        assert sorted(p.name for p in tmp_path.iterdir()) == [pcb.name, record.name]

    @pytest.mark.parametrize("fmt", ["text", "json"])
    def test_cli_refuses_a_malformed_point_before_translating(self, tmp_path: Path, capsys, fmt):
        """The CLI reports the field instead of the raw TypeError and exits 1."""
        from kicad_tools.cli import main

        pcb = _write_reinforced(tmp_path)
        record = sidecar_path(pcb)
        data = json.loads(record.read_bytes())
        _put(data["wires"][1], "copy_segments.0.end.y", "102.0")
        record.write_text(json.dumps(data))
        original = (pcb.read_bytes(), record.read_bytes())

        assert main(["pcb", "center-on-sheet", str(pcb), "--format", fmt]) == 1

        captured = capsys.readouterr()
        expected = f"{record}: wires[1].copy_segments[0].end.y is a string, expected a number"
        if fmt == "json":
            assert json.loads(captured.out) == {"error": expected}
            assert captured.err == ""
        else:
            assert captured.out == "" and f"Error: {expected}" in captured.err
        assert "Traceback" not in captured.err
        assert (pcb.read_bytes(), record.read_bytes()) == original
        assert sorted(p.name for p in tmp_path.iterdir()) == [pcb.name, record.name]

    def test_already_centered_copy_keeps_a_malformed_record_verbatim(self, tmp_path: Path):
        """No move, no arithmetic: an already-centered pair is copied as it stands."""
        pcb = _write_reinforced(tmp_path)
        center_on_sheet(pcb)
        record = sidecar_path(pcb)
        data = json.loads(record.read_bytes())
        data["wires"][0]["anchors"][0] = "not-a-point"
        record.write_text(json.dumps(data))
        out = tmp_path / "copy.kicad_pcb"

        report = center_on_sheet(pcb, output_path=out)

        assert not report.changed and report.sidecar == sidecar_path(out)
        assert sidecar_path(out).read_bytes() == record.read_bytes()

    def test_anchor_matches_moved_via(self, tmp_path: Path):
        pcb = _write_reinforced(tmp_path)
        report = center_on_sheet(pcb)
        assert (report.dx_mm, report.dy_mm) == (33.5, -22.5)
        assert report.sidecar == sidecar_path(pcb)
        via = _via_xy(pcb.read_text())
        assert via == (143.55, 92.55)
        wires = load_wires(sidecar_path(pcb))
        plain = next(w for w in wires if "strategy" not in w)
        assert (plain["anchors"][1]["x"], plain["anchors"][1]["y"]) == via

    def test_non_coordinate_fields_unchanged_and_format_kept(self, tmp_path: Path):
        pcb = _write_reinforced(tmp_path)
        before = {w["leg_start"]["x"]: w for w in load_wires(sidecar_path(pcb))}
        center_on_sheet(pcb)
        raw = sidecar_path(pcb).read_text()
        assert raw == json.dumps(json.loads(raw), indent=2, sort_keys=True) + "\n"
        after = load_wires(sidecar_path(pcb))
        assert len(after) == len(before)
        coord_keys = {
            "leg_start", "leg_end", "anchors", "polyline", "copy_segments", "stitch_vias",
        }  # fmt: skip
        for w in after:
            orig = before[round(w["leg_start"]["x"] - 33.5, 4)]
            for key, value in orig.items():
                if key not in coord_keys:
                    assert w[key] == value, key

    def test_parallel_record_coordinates_translate(self, tmp_path: Path):
        moved = translate_sidecar_wires(_wires(), 33.5, -22.5)
        par = next(w for w in moved if w.get("strategy") == "parallel")
        assert par["polyline"][0] == _pt(134.5, 78.5)
        assert par["copy_segments"][0]["start"] == _pt(134.5, 79.5)
        assert par["copy_segments"][0]["end"] == _pt(135.5, 79.5)
        assert par["copy_segments"][0]["width_mm"] == 0.3
        assert par["stitch_vias"] == [_pt(135.0, 79.5)]

    def test_declared_solder_land_coordinates_translate(self):
        """A ``lands`` entry's contact and tail move with the record (Issue #11294)."""
        wires = _wires()
        plain = next(w for w in wires if "strategy" not in w)
        plain["lands"] = [
            {
                "ref": "J1",
                "pad": "2",
                "contact": [{"x": 97.7945, "y": 105.0}, {"x": 102.2055, "y": 107.0}],
                "tail": {
                    "points": [{"x": 100.0, "y": 106.0}, {"x": 106.0, "y": 106.0}],
                    "width_mm": 1.291,
                },
            },
            {"ref": "J1", "pad": "3", "contact": ["not-a-point"]},
            "not an object",
        ]
        (moved,) = [w for w in translate_sidecar_wires(wires, 33.5, -22.5) if "lands" in w]
        land, unreadable, raw = moved["lands"]
        assert land["ref"] == "J1" and land["pad"] == "2"
        assert land["contact"] == [_pt(131.2945, 82.5), _pt(135.7055, 84.5)]
        assert land["tail"] == {"points": [_pt(133.5, 83.5), _pt(139.5, 83.5)], "width_mm": 1.291}
        assert unreadable == {"ref": "J1", "pad": "3", "contact": ["not-a-point"]}
        assert raw == "not an object"

    def test_translate_is_pure_and_handles_empty(self):
        wires = _wires()
        snapshot = json.dumps(wires, sort_keys=True)
        translate_sidecar_wires(wires, 1.0, 2.0)
        assert json.dumps(wires, sort_keys=True) == snapshot
        assert translate_sidecar_wires([], 1.0, 2.0) == []

    def test_output_path_pair(self, tmp_path: Path):
        pcb = _write_reinforced(tmp_path)
        out = tmp_path / "out.kicad_pcb"
        pcb_blob, side_blob = pcb.read_bytes(), sidecar_path(pcb).read_bytes()
        report = center_on_sheet(pcb, output_path=out)
        assert pcb.read_bytes() == pcb_blob
        assert sidecar_path(pcb).read_bytes() == side_blob
        assert report.sidecar == sidecar_path(out)
        plain = next(w for w in load_wires(sidecar_path(out)) if "strategy" not in w)
        assert (plain["anchors"][1]["x"], plain["anchors"][1]["y"]) == _via_xy(out.read_text())

    def test_export_between_the_two_source_replacements(self, tmp_path: Path, monkeypatch):
        import os

        pcb = _write_reinforced(tmp_path)
        record = sidecar_path(pcb)
        out = _write_reinforced(tmp_path, "out.kicad_pcb")
        original = (out.read_bytes(), sidecar_path(out).read_bytes())
        replace = os.replace
        attempts = []

        def export_after_record(src, dst):
            replace(src, dst)
            if Path(dst) == record:
                # The live record has moved, while the live PCB still has the old vias.
                with pytest.raises(ValueError, match="publishing the input"):
                    center_on_sheet(pcb, output_path=out)
                attempts.append((out.read_bytes(), sidecar_path(out).read_bytes()))

        monkeypatch.setattr(os, "replace", export_after_record)
        center_on_sheet(pcb)
        assert attempts == [original]
        center_on_sheet(pcb, output_path=out)
        assert out.read_bytes() == pcb.read_bytes()
        assert sidecar_path(out).read_bytes() == record.read_bytes()
        plain = next(w for w in load_wires(record) if "strategy" not in w)
        assert plain["anchors"][1] == _pt(*_via_xy(out.read_text()))

    def test_record_replaced_during_copy_preserves_destination(self, tmp_path, monkeypatch):
        from kicad_tools.pcb import reinforcement_sidecar

        pcb = _write_reinforced(tmp_path)
        out = _write_reinforced(tmp_path, "out.kicad_pcb")
        original = (out.read_bytes(), sidecar_path(out).read_bytes())
        record = sidecar_path(pcb)
        replacement = tmp_path / "replacement.json"
        replacement.write_text(render_sidecar([]))
        translate = reinforcement_sidecar.translate_sidecar_wires

        def edit_after_read(wires, dx, dy):
            replacement.replace(record)
            return translate(wires, dx, dy)

        monkeypatch.setattr(reinforcement_sidecar, "translate_sidecar_wires", edit_after_read)
        with pytest.raises(ValueError, match="record changed"):
            center_on_sheet(pcb, output_path=out)
        assert load_wires(record) == []
        assert (out.read_bytes(), sidecar_path(out).read_bytes()) == original

    def test_export_from_read_only_input_directory(self, tmp_path):
        source_dir = tmp_path / "inputs"
        source_dir.mkdir()
        pcb = _write_reinforced(source_dir)
        original = (pcb.read_bytes(), sidecar_path(pcb).read_bytes())
        source_dir.chmod(0o555)
        try:
            out = tmp_path / "out.kicad_pcb"
            center_on_sheet(pcb, output_path=out)
        finally:
            source_dir.chmod(0o755)
        assert (pcb.read_bytes(), sidecar_path(pcb).read_bytes()) == original
        plain = next(w for w in load_wires(sidecar_path(out)) if "strategy" not in w)
        assert plain["anchors"][1] == _pt(*_via_xy(out.read_text()))

    def test_dry_run_reports_but_writes_nothing(self, tmp_path: Path):
        pcb = _write_reinforced(tmp_path)
        pcb_blob, side_blob = pcb.read_bytes(), sidecar_path(pcb).read_bytes()
        report = center_on_sheet(pcb, dry_run=True)
        assert report.sidecar == sidecar_path(pcb)
        assert pcb.read_bytes() == pcb_blob
        assert sidecar_path(pcb).read_bytes() == side_blob
        assert not list(tmp_path.glob("*.tmp-*"))

    @pytest.mark.parametrize("bad", ["{not json", '{"version": 99, "wires": []}'])
    def test_bad_sidecar_fails_before_writing(self, tmp_path: Path, bad: str):
        pcb = _write_reinforced(tmp_path)
        sidecar_path(pcb).write_text(bad)
        pcb_blob = pcb.read_bytes()
        for dry in (False, True):
            with pytest.raises(ValueError):
                center_on_sheet(pcb, dry_run=dry)
        assert pcb.read_bytes() == pcb_blob
        assert sidecar_path(pcb).read_text() == bad

    def test_pcb_write_failure_restores_sidecar(self, tmp_path: Path, monkeypatch):
        import os

        pcb = _write_reinforced(tmp_path)
        pcb_blob, side_blob = pcb.read_bytes(), sidecar_path(pcb).read_bytes()
        real_replace = os.replace

        def flaky(src, dst):
            if Path(dst) == pcb:
                raise OSError("disk full")
            return real_replace(src, dst)

        monkeypatch.setattr(os, "replace", flaky)
        with pytest.raises(OSError):
            center_on_sheet(pcb)
        assert pcb.read_bytes() == pcb_blob
        assert sidecar_path(pcb).read_bytes() == side_blob
        assert not list(tmp_path.glob("*.tmp-*"))

    def test_already_centered_leaves_sidecar_alone(self, tmp_path: Path):
        pcb = _write_reinforced(tmp_path)
        center_on_sheet(pcb)
        side_blob = sidecar_path(pcb).read_bytes()
        mtime = sidecar_path(pcb).stat().st_mtime_ns
        report = center_on_sheet(pcb)
        assert not report.changed
        assert report.sidecar is None
        assert sidecar_path(pcb).read_bytes() == side_blob
        assert sidecar_path(pcb).stat().st_mtime_ns == mtime

    def test_no_sidecar_creates_none(self, tmp_path: Path):
        pcb = tmp_path / "board.kicad_pcb"
        pcb.write_text(make_pcb())
        report = center_on_sheet(pcb)
        assert report.changed
        assert report.sidecar is None
        assert not sidecar_path(pcb).exists()

    def test_plain_input_cannot_inherit_existing_output_wires(self, tmp_path: Path):
        pcb = tmp_path / "plain.kicad_pcb"
        pcb.write_text(make_pcb())
        out = _write_reinforced(tmp_path, "out.kicad_pcb")
        before = (out.read_bytes(), sidecar_path(out).read_bytes())
        with pytest.raises(ValueError, match="reinforcement"):
            center_on_sheet(pcb, output_path=out)
        assert (out.read_bytes(), sidecar_path(out).read_bytes()) == before

    @pytest.mark.parametrize("alias", ["input-record", "output-record", "hardlink"])
    def test_output_alias_keeps_input_pair_intact(self, tmp_path: Path, alias: str):
        pcb = _write_reinforced(tmp_path)
        out = tmp_path / "out.kicad_pcb"
        if alias == "input-record":
            out = sidecar_path(pcb)
        elif alias == "output-record":
            sidecar_path(out).symlink_to(pcb)
        else:
            out.hardlink_to(sidecar_path(pcb))
        before = (pcb.read_bytes(), sidecar_path(pcb).read_bytes())
        with pytest.raises(ValueError, match="overlap"):
            center_on_sheet(pcb, output_path=out)
        assert (pcb.read_bytes(), sidecar_path(pcb).read_bytes()) == before

    @pytest.mark.parametrize("fail_second_write", [False, True])
    def test_in_place_links_and_private_modes_survive(
        self, tmp_path: Path, monkeypatch, fail_second_write: bool
    ):
        import os
        from stat import S_IMODE

        pcb = _write_reinforced(tmp_path)
        side = sidecar_path(pcb)
        alias = tmp_path / "alias.kicad_pcb"
        alias.symlink_to(pcb)
        alias_record = tmp_path / "alias.kicad_pcb.reinforcement.json"
        alias_record.symlink_to(side)
        pcb.chmod(0o600)
        side.chmod(0o640)
        before = (pcb.read_bytes(), side.read_bytes())
        if fail_second_write:
            replace = os.replace

            def fail_board(src, dst):
                if Path(dst).resolve() == pcb:
                    raise OSError("forced PCB write failure")
                return replace(src, dst)

            monkeypatch.setattr(os, "replace", fail_board)
            with pytest.raises(OSError, match="forced PCB"):
                center_on_sheet(alias)
            assert (pcb.read_bytes(), side.read_bytes()) == before
        else:
            center_on_sheet(alias)
            assert pcb.read_bytes() != before[0]
            assert side.read_bytes() != before[1]
        assert alias.is_symlink() and alias_record.is_symlink()
        assert (S_IMODE(pcb.stat().st_mode), S_IMODE(side.stat().st_mode)) == (0o600, 0o640)

    def test_paper_only_change_validates_existing_sidecar(self, tmp_path: Path):
        pcb = _write_reinforced(tmp_path)
        center_on_sheet(pcb, paper="A3")
        pcb.write_text(pcb.read_text().replace('(paper "A3")', '(paper "A4")'))
        sidecar_path(pcb).write_text('{"version": 99, "wires": []}')
        before = pcb.read_bytes()
        with pytest.raises(ValueError):
            center_on_sheet(pcb, paper="A3")
        assert pcb.read_bytes() == before

    def test_centering_board_link_uses_its_canonical_record(self, tmp_path: Path):
        pcb = _write_reinforced(tmp_path)
        alias = tmp_path / "alias.kicad_pcb"
        alias.symlink_to(pcb.name)
        before = sidecar_path(pcb).read_bytes()
        report = center_on_sheet(alias)
        assert alias.is_symlink() and report.sidecar == sidecar_path(pcb)
        assert sidecar_path(pcb).read_bytes() != before
        assert not (tmp_path / "alias.kicad_pcb.reinforcement.json").exists()

    def test_distinct_hard_link_record_names_cannot_diverge(self, tmp_path):
        pcb = _write_reinforced(tmp_path)
        alias = tmp_path / "alias.kicad_pcb"
        alias.symlink_to(pcb.name)
        record = sidecar_path(pcb)
        alias_record = tmp_path / "alias.kicad_pcb.reinforcement.json"
        alias_record.hardlink_to(record)
        original = (pcb.read_bytes(), record.read_bytes())
        with pytest.raises(ValueError, match="two different reinforcement records"):
            center_on_sheet(alias)
        assert (alias.read_bytes(), alias_record.read_bytes()) == original
        assert alias_record.samefile(record)

    @pytest.mark.parametrize("fail_at", ["canonical record", "alias record", "board"])
    def test_legacy_output_publish_failure_restores_files(self, tmp_path, monkeypatch, fail_at):
        import os
        from stat import S_IMODE

        source = _write_reinforced(tmp_path)
        board = _write_reinforced(tmp_path, "working.kicad_pcb")
        alias = tmp_path / "review.kicad_pcb"
        alias.symlink_to(board.name)
        canonical = sidecar_path(board)
        legacy = tmp_path / "review.kicad_pcb.reinforcement.json"
        canonical.rename(legacy)
        legacy.write_text(render_sidecar([]))
        legacy.chmod(0o600)
        before = (source.read_bytes(), sidecar_path(source).read_bytes(), board.read_bytes())
        old_record = legacy.read_bytes()
        target = {"canonical record": canonical, "alias record": legacy, "board": board}[fail_at]
        replace = os.replace

        def fail_write(src, dst):
            if dst == target:
                raise OSError("forced publication failure")
            return replace(src, dst)

        monkeypatch.setattr(os, "replace", fail_write)
        with pytest.raises(OSError, match="forced publication failure"):
            center_on_sheet(source, output_path=alias)
        assert (
            source.read_bytes(),
            sidecar_path(source).read_bytes(),
            board.read_bytes(),
        ) == before
        assert alias.is_symlink() and not legacy.is_symlink()
        assert not os.path.lexists(canonical)
        assert legacy.read_bytes() == old_record and S_IMODE(legacy.stat().st_mode) == 0o600
        assert not list(tmp_path.glob(".center-*"))

    @pytest.mark.parametrize("linked_record", [False, True])
    def test_legacy_input_is_bound_only_when_published_in_place(self, tmp_path, linked_record):
        pcb = _write_reinforced(tmp_path)
        center_on_sheet(pcb)
        original = pcb.stat().st_mtime_ns
        canonical = sidecar_path(pcb)
        record_bytes = canonical.read_bytes()
        alias = tmp_path / "review.kicad_pcb"
        alias.symlink_to(pcb.name)
        legacy = tmp_path / "review.kicad_pcb.reinforcement.json"
        storage = tmp_path / "shared-wires.json" if linked_record else legacy
        canonical.rename(storage)
        if linked_record:
            legacy.symlink_to(storage.name)

        copy = tmp_path / "copy.kicad_pcb"
        center_on_sheet(alias, output_path=copy)
        assert sidecar_path(copy).read_bytes() == record_bytes
        assert center_on_sheet(alias, dry_run=True).sidecar == canonical
        assert not canonical.exists() and legacy.is_symlink() == linked_record
        assert storage.read_bytes() == record_bytes and pcb.stat().st_mtime_ns == original

        report = center_on_sheet(alias)
        assert not report.changed and report.output is None and report.sidecar == canonical
        assert pcb.stat().st_mtime_ns == original
        assert canonical.samefile(legacy) and canonical.read_bytes() == record_bytes
        assert canonical.is_symlink() == linked_record
        assert legacy.is_symlink()
        center_on_sheet(pcb, paper="A3")
        assert legacy.read_bytes() == canonical.read_bytes() != record_bytes
        if linked_record:
            assert canonical.samefile(storage)

    @pytest.mark.parametrize("existing_record", [False, True])
    def test_list_wires_through_requested_output_alias(self, tmp_path, capsys, existing_record):
        from kicad_tools.cli import main

        pcb = _write_reinforced(tmp_path)
        target = tmp_path / "canonical.kicad_pcb"
        target.write_text(make_pcb())
        if existing_record:
            sidecar_path(target).write_text(render_sidecar([]))
        alias = tmp_path / "review.kicad_pcb"
        alias.symlink_to(target.name)
        assert main(["pcb", "center-on-sheet", str(pcb), "-o", str(alias), "--format", "json"]) == 0
        report = json.loads(capsys.readouterr().out)
        assert report["output"] == str(alias)
        assert report["sidecar"] == str(sidecar_path(target))
        for path in (report["output"], str(target)):
            assert main(["pcb", "reinforce", path, "--list-wires", "--format", "json"]) == 0
            inventory = json.loads(capsys.readouterr().out)
            assert inventory["wires"] == load_wires(sidecar_path(target))
            plain = next(w for w in inventory["wires"] if "strategy" not in w)
            assert plain["anchors"][1] == _pt(*_via_xy(target.read_text()))

    def test_already_centered_copy_writes_both_files(self, tmp_path: Path):
        pcb = _write_reinforced(tmp_path)
        center_on_sheet(pcb)
        out = tmp_path / "copy.kicad_pcb"
        report = center_on_sheet(pcb, output_path=out)
        assert not report.changed and report.output == out and report.sidecar == sidecar_path(out)
        assert pcb.read_bytes() == out.read_bytes()
        assert sidecar_path(pcb).read_bytes() == sidecar_path(out).read_bytes()

    def test_cli_json_lists_sidecar(self, tmp_path: Path, capsys):
        from kicad_tools.cli.pcb_center_on_sheet import run_center_on_sheet

        pcb = _write_reinforced(tmp_path)
        assert run_center_on_sheet(pcb, dry_run=True, output_format="json") == 0
        assert json.loads(capsys.readouterr().out)["sidecar"] == str(sidecar_path(pcb))
        plain = tmp_path / "plain.kicad_pcb"
        plain.write_text(make_pcb())
        assert run_center_on_sheet(plain, dry_run=True, output_format="json") == 0
        assert json.loads(capsys.readouterr().out)["sidecar"] is None


def test_new_export_honors_private_umask(tmp_path):
    import os

    from kicad_tools.cli import main

    src = _write_reinforced(tmp_path, "source.kicad_pcb")
    src.chmod(0o644)
    sidecar_path(src).chmod(0o644)
    out = tmp_path / "out.kicad_pcb"
    old = os.umask(0o077)
    try:
        assert main(["pcb", "center-on-sheet", str(src), "--paper", "keep", "-o", str(out)]) == 0
    finally:
        os.umask(old)
    assert out.stat().st_mode & 0o777 == 0o600
    assert sidecar_path(out).stat().st_mode & 0o777 == 0o600


def test_in_place_alias_migration_keeps_private_record_mode(tmp_path):
    import os

    from kicad_tools.cli import main

    board = tmp_path / "board.kicad_pcb"
    board.write_text(make_pcb())
    alias = tmp_path / "review.kicad_pcb"
    alias.symlink_to(board)
    legacy = alias.with_name(alias.name + ".reinforcement.json")
    legacy.write_text(render_sidecar(_wires()))
    legacy.chmod(0o600)
    old = os.umask(0o022)
    try:
        assert main(["pcb", "center-on-sheet", str(alias), "--paper", "keep"]) == 0
    finally:
        os.umask(old)
    assert sidecar_path(board).stat().st_mode & 0o777 == 0o600
    assert alias.with_name(alias.name + ".reinforcement.json").stat().st_mode & 0o777 == 0o600


def test_distinct_output_alias_migration_keeps_private_destination_record_mode(tmp_path):
    import os

    from kicad_tools.cli import main
    from kicad_tools.cli.commands.pcb import run_pcb_command
    from kicad_tools.pcb.reinforcement_sidecar import sidecar_path
    from tests.test_pcb_reinforce_sidecar import _args, _two_net_pcb

    src = tmp_path / "src.kicad_pcb"
    other = tmp_path / "other.kicad_pcb"
    for path in (src, other):
        _two_net_pcb().save(path)
        assert run_pcb_command(_args(path, "NET_A")) == 0
    out = tmp_path / "review.kicad_pcb"
    out.symlink_to(other)
    legacy = out.with_name(out.name + ".reinforcement.json")
    canonical = sidecar_path(other)
    legacy.write_bytes(canonical.read_bytes())
    canonical.unlink()  # only the alias-side legacy record remains
    legacy.chmod(0o600)
    old = os.umask(0o022)
    try:
        assert main(["pcb", "center-on-sheet", str(src), "--paper", "A3", "-o", str(out)]) == 0
    finally:
        os.umask(old)
    assert sidecar_path(out).stat().st_mode & 0o777 == 0o600


def _off_center_pcb(tmp_path: Path, name: str = "plain.kicad_pcb") -> Path:
    pcb = tmp_path / name
    pcb.write_text(make_pcb())
    return pcb


def test_recordless_noop_keeps_a_different_existing_output(tmp_path):
    """No record on either side: an already-centered input must not rewrite -o."""
    src = _off_center_pcb(tmp_path)
    center_on_sheet(src)  # now centered
    other = tmp_path / "other.kicad_pcb"
    other.write_text(make_pcb(extra='(net 9 "OUTPUT_ONLY")'))
    before = other.read_bytes()
    report = center_on_sheet(src, output_path=other)
    assert report.changed is False
    assert other.read_bytes() == before
    fresh = tmp_path / "fresh.kicad_pcb"
    center_on_sheet(src, output_path=fresh)
    assert not fresh.exists()


def test_recordless_move_needs_no_lock_file_and_keeps_hard_links(tmp_path):
    """No record: plain in-place write, no lock file, hard-linked names stay one inode."""
    pcb = _off_center_pcb(tmp_path)
    twin = tmp_path / "twin.kicad_pcb"
    twin.hardlink_to(pcb)
    report = center_on_sheet(pcb)
    assert report.changed is True
    assert pcb.read_bytes() == twin.read_bytes()
    assert pcb.samefile(twin)
    assert not list(tmp_path.glob(".*.center.lock"))


def test_recordless_move_in_read_only_directory(tmp_path):
    pcb = _off_center_pcb(tmp_path)
    tmp_path.chmod(0o555)
    try:
        assert center_on_sheet(pcb).changed
    finally:
        tmp_path.chmod(0o755)


# --------------------------------------------------------------------------
# Footprint-owned zones move with their footprint (Issue #11412)
# --------------------------------------------------------------------------
# KiCad stores a ``(zone ...)`` nested in a footprint -- an antenna keepout, a
# footprint copper pour -- in board coordinates, unlike every other footprint
# child (pads, ``fp_*`` graphics, text, ``model``), which are
# footprint-relative.  The translation used to move only the footprint's
# ``(at ...)``, so the zone stayed behind at its old board position and native
# DRC silently lost the rule it encoded.

#: The issue's reproducer: a footprint keepout at (29, 38)-(31, 40) in board
#: coordinates around its owner at (27, 39), with a track running through it.
KEEPOUT_REPRO = """(kicad_pcb (version 20241229) (generator pcbnew)
  (general (thickness 1.6)) (paper "A4")
  (layers (0 "F.Cu" signal) (2 "B.Cu" signal) (37 "F.SilkS" user "F.Silkscreen") (5 "F.Paste" user "F.Paste") (1 "F.Mask" user "F.Mask") (25 "Edge.Cuts" user))
  (setup (pad_to_mask_clearance 0) )
  (gr_rect (start 20 30) (end 60 50) (stroke (width 0.05) (type default)) (fill none) (layer "Edge.Cuts"))
  (footprint "Test:Mark" (layer "F.Cu") (at 27 39) (attr smd)
    (property "Reference" "U1" (at 0 -1) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15))))
    (zone (net "") (layers "F.Cu" "B.Cu") (hatch edge 0.5)
      (connect_pads (clearance 0)) (min_thickness 0.25)
      (keepout (tracks not_allowed) (vias not_allowed) (pads not_allowed) (copperpour not_allowed) (footprints not_allowed))
      (polygon (pts (xy 29 38) (xy 31 38) (xy 31 40) (xy 29 40))))
    (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu" "F.Paste" "F.Mask")))
  (segment (start 29.4 39) (end 30.6 39) (width 0.25) (layer "F.Cu") (net 0))
)
"""

#: The reproducer with two zones in the footprint -- the keepout and a copper
#: pour carrying its saved fill in both spellings -- beside footprint-relative
#: children whose numbers deliberately repeat the keepout's offset from the
#: footprint, so an edit that shifted them too would be caught.
KEEPOUT_MULTI = """(kicad_pcb (version 20241229) (generator pcbnew)
  (general (thickness 1.6)) (paper "A4")
  (layers (0 "F.Cu" signal) (2 "B.Cu" signal) (37 "F.SilkS" user "F.Silkscreen") (5 "F.Paste" user "F.Paste") (1 "F.Mask" user "F.Mask") (25 "Edge.Cuts" user))
  (setup (pad_to_mask_clearance 0) )
  (gr_rect (start 20 30) (end 60 50) (stroke (width 0.05) (type default)) (fill none) (layer "Edge.Cuts"))
  (footprint "Test:Mark" (layer "F.Cu") (at 27 39) (attr smd)
    (zone (net "") (layers "F.Cu" "B.Cu") (hatch edge 0.5)
      (connect_pads (clearance 0)) (min_thickness 0.25)
      (keepout (tracks not_allowed) (vias not_allowed) (pads not_allowed) (copperpour not_allowed) (footprints not_allowed))
      (polygon (pts (xy 29 38) (xy 31 38) (xy 31 40) (xy 29 40))))
    (zone (net 1) (net_name "GND") (layer "F.Cu") (hatch edge 0.5)
      (connect_pads (clearance 0.25)) (min_thickness 0.25)
      (polygon (pts (xy 26 37) (xy 33 37) (xy 33 41) (xy 26 41)))
      (filled_polygon (layer "F.Cu") (pts (xy 26.25 37.25) (xy 32.75 37.25) (xy 32.75 40.75) (xy 26.25 40.75)))
      (fill_segments (pts (xy 26.5 38) (xy 32.5 38))))
    (fp_line (start 2 -1) (end 4 -1) (stroke (width 0.1) (type default)) (layer "F.SilkS"))
    (property "Reference" "U1" (at 2 -1 180) (layer "F.SilkS"))
    (pad "1" smd rect (at 2 -1) (size 1 1) (layers "F.Cu" "F.Paste" "F.Mask"))
    (model "/models/mark.wrl" (at 2 -1 0) (scale 1 1 1) (rotate 0 0 0)))
  (segment (start 29.4 39) (end 30.6 39) (width 0.25) (layer "F.Cu") (net 0))
)
"""

#: The keepout outline and the track once the reproducer is centered: every
#: board coordinate moved by the report's (+108.5, +47.5) exactly.
_KEEPOUT_CENTERED = (
    "(at 135.5 86.5)",
    "(polygon (pts (xy 137.5 85.5) (xy 139.5 85.5) (xy 139.5 87.5) (xy 137.5 87.5))))",
    "(segment (start 137.9 86.5) (end 139.1 86.5)",
)


def _keepout_offsets(text: str, tmp_path: Path) -> list[tuple[float, float]]:
    """Keepout vertices relative to the owning footprint, via the schema parser."""
    board = tmp_path / "board.kicad_pcb"
    board.write_text(text)
    pcb = PCB.load(str(board))
    (fp,) = pcb.footprints
    return [
        (x - fp.position[0], y - fp.position[1]) for x, y in pcb.footprint_rule_areas[0].polygon
    ]


class TestFootprintZoneTranslates:
    def test_reproducer_keepout_keeps_its_offset_to_footprint_and_track(self, tmp_path: Path):
        before = _keepout_offsets(KEEPOUT_REPRO, tmp_path)
        assert before == [(2.0, -1.0), (4.0, -1.0), (4.0, 1.0), (2.0, 1.0)]
        new_text, report = center_pcb_text(KEEPOUT_REPRO, paper="keep")
        assert (report.dx_mm, report.dy_mm) == (108.5, 47.5)
        assert _keepout_offsets(new_text, tmp_path) == before
        for fragment in _KEEPOUT_CENTERED:
            assert fragment in new_text

    def test_legacy_module_tag(self):
        legacy = KEEPOUT_REPRO.replace('(footprint "Test:Mark"', '(module "Test:Mark"')
        new_text, _ = center_pcb_text(legacy, paper="keep")
        assert '(module "Test:Mark" (layer "F.Cu") (at 135.5 86.5)' in new_text
        for fragment in _KEEPOUT_CENTERED[1:]:
            assert fragment in new_text

    def test_rotated_footprint_shifts_by_the_same_delta(self):
        rotated = KEEPOUT_REPRO.replace("(at 27 39)", "(at 27 39 90)")
        new_text, _ = center_pcb_text(rotated, paper="keep")
        assert "(at 135.5 86.5 90)" in new_text  # the angle is not a coordinate
        for fragment in _KEEPOUT_CENTERED[1:]:
            assert fragment in new_text

    def test_every_nested_zone_moves_including_saved_fill(self):
        new_text, _ = center_pcb_text(KEEPOUT_MULTI, paper="keep")
        assert (
            "(polygon (pts (xy 137.5 85.5) (xy 139.5 85.5) (xy 139.5 87.5) (xy 137.5 87.5))))"
            in new_text
        )
        assert (
            "(polygon (pts (xy 134.5 84.5) (xy 141.5 84.5) (xy 141.5 88.5) (xy 134.5 88.5)))"
            in new_text
        )
        assert (
            "(pts (xy 134.75 84.75) (xy 141.25 84.75) (xy 141.25 88.25) (xy 134.75 88.25)))"
            in new_text
        )
        assert "(fill_segments (pts (xy 135 85.5) (xy 141 85.5))))" in new_text

    def test_footprint_relative_children_stay_put(self):
        new_text, _ = center_pcb_text(KEEPOUT_MULTI, paper="keep")
        assert "(fp_line (start 2 -1) (end 4 -1)" in new_text
        assert '(property "Reference" "U1" (at 2 -1 180)' in new_text
        assert '(pad "1" smd rect (at 2 -1)' in new_text
        assert '(model "/models/mark.wrl" (at 2 -1 0)' in new_text

    def test_only_coordinate_atoms_change(self):
        new_text, _ = center_pcb_text(KEEPOUT_MULTI, paper="keep")
        skel = re.compile(r"-?\d+(?:\.\d+)?")
        assert skel.sub("#", KEEPOUT_MULTI) == skel.sub("#", new_text)

    def test_second_run_is_noop(self):
        first, r1 = center_pcb_text(KEEPOUT_MULTI, paper="keep")
        second, r2 = center_pcb_text(first, paper="keep")
        assert r1.changed and not r2.changed
        assert second == first

    def test_explicit_delta_round_trip_is_byte_exact(self):
        there = translate_pcb_text(KEEPOUT_MULTI, -6.5, -60.0)
        assert "(at 20.5 -21)" in there
        assert "(xy 22.5 -22)" in there  # keepout vertex (29, 38)
        assert "(start 2 -1) (end 4 -1)" in there  # fp_line is still footprint-relative
        assert translate_pcb_text(there, 6.5, 60.0) == KEEPOUT_MULTI


def _items_not_allowed(board: Path, report: Path) -> list[str]:
    """Descriptions of the items native DRC reports inside a rule area."""
    from kicad_tools.cli.runner import run_drc

    run_drc(board, output_path=report, format="json", schematic_parity=False)
    return [
        item["description"]
        for violation in json.loads(report.read_text())["violations"]
        if violation["type"] == "items_not_allowed"
        for item in violation["items"]
    ]


@pytest.mark.parametrize(
    "board_text",
    [KEEPOUT_REPRO, KEEPOUT_REPRO.replace("(at 27 39)", "(at 27 39 90)")],
    ids=["upright", "rotated"],
)
def test_native_drc_keeps_the_keepout_finding_across_centering(tmp_path: Path, board_text: str):
    """The issue's three commands: centering must not change what the keepout prohibits."""
    # The session fixture puts the pinned Docker shim on PATH after collection.
    if shutil.which("kicad-cli") is None:
        pytest.skip("native DRC requires kicad-cli")

    before = tmp_path / "before.kicad_pcb"
    before.write_text(board_text)
    after = tmp_path / "after.kicad_pcb"
    after.write_text(center_pcb_text(board_text, paper="keep")[0])
    findings = _items_not_allowed(before, tmp_path / "before.json")
    assert len(findings) == 1 and "Track" in findings[0]
    assert _items_not_allowed(after, tmp_path / "after.json") == findings


class TestSurfaceStripsSurviveCentering:
    """Issue #11472: ``surface_strips`` name pads and a graphic, never a point."""

    STRIPS = [
        {
            "layer": "B.Mask",
            "graphic_uuid": "72aa04a6-05d0-4a28-beef-27e9b3a63731",
            "pads": [{"ref": "Q2B", "pad": "3"}, {"ref": "Q2A", "pad": "3"}],
        }
    ]

    def test_centering_a_board_keeps_the_strips_and_moves_only_the_wires(self, tmp_path: Path):
        pcb = tmp_path / "board.kicad_pcb"
        pcb.write_text(make_pcb())
        record = sidecar_path(pcb)
        record.write_text(render_sidecar(_wires(), self.STRIPS))

        report = center_on_sheet(pcb)

        assert report.dx_mm or report.dy_mm
        data = json.loads(record.read_text())
        assert data["surface_strips"] == self.STRIPS
        assert data["wires"] == translate_sidecar_wires(_wires(), report.dx_mm, report.dy_mm)

    def test_a_sidecar_without_strips_gains_none(self, tmp_path: Path):
        pcb = _write_reinforced(tmp_path)
        center_on_sheet(pcb)
        assert "surface_strips" not in json.loads(sidecar_path(pcb).read_text())

    def test_strip_only_sidecar_with_no_wires_is_carried(self, tmp_path: Path):
        pcb = tmp_path / "board.kicad_pcb"
        pcb.write_text(make_pcb())
        sidecar_path(pcb).write_text(render_sidecar([], self.STRIPS))
        center_on_sheet(pcb)
        assert json.loads(sidecar_path(pcb).read_text()) == {
            "version": 1,
            "wires": [],
            "surface_strips": self.STRIPS,
        }


# --------------------------------------------------------------------------
# Curved and footprint-owned outlines (Issue #12156)
# --------------------------------------------------------------------------
# The command used to measure the outline with a scan of its own that read
# only the stored points of each top-level graphic: a circle's centre and one
# rim point, an arc's start/mid/end, and nothing drawn inside a footprint.  A
# round board was therefore placed off-centre, or left on a sheet it does not
# fit.  It now measures with the shared ``board_outline_bounds``, as
# ``kct pcb page-fit`` does.


def _outline_pcb(body: str) -> str:
    """The issue's reproducer board on an A4 sheet, with *body* as its outline."""
    return f"""(kicad_pcb (version 20240108) (generator "test")
 (general (thickness 1.6))
 (paper "A4")
 (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
 (setup (pad_to_mask_clearance 0))
 (net 0 "")
{body})
"""


_EDGE = '(stroke (width 0.1) (type default)) (fill none) (layer "Edge.Cuts")'

CIRCLE_50 = f" (gr_circle (center 110 110) (end 135 110) {_EDGE})\n"
CIRCLE_200 = f" (gr_circle (center 110 110) (end 210 110) {_EDGE})\n"
SQUARE_200 = f" (gr_rect (start 10 10) (end 210 210) {_EDGE})\n"
#: A 180 mm circle about (110, 110) with its right side cut flat at x = 164:
#: the chord is 54 mm from the centre and reaches 72 mm either side of it.
FLAT_SIDED_180 = (
    f" (gr_arc (start 164 38) (mid 20 110) (end 164 182) {_EDGE})\n"
    f" (gr_line (start 164 182) (end 164 38) {_EDGE})\n"
)
#: A 50 mm square that exists only as a graphic inside a footprint.
FOOTPRINT_SQUARE_50 = f""" (footprint "Lib:Outline" (layer "F.Cu") (at 60 50)
  (fp_rect (start -25 -25) (end 25 25) {_EDGE}))
"""
#: 200 x 100 mm as drawn, 100 x 200 mm on the board: too tall for A4.
FOOTPRINT_ROTATED_200 = f""" (footprint "Lib:Outline" (layer "F.Cu") (at 150 110 90)
  (fp_rect (start -100 -50) (end 100 50) {_EDGE}))
"""

A3_USABLE = (10.0, 10.0, 410.0, 252.0)

#: body, outline bounds as authored, sheet chosen, outline bounds once centered
OUTLINE_CASES = [
    pytest.param(CIRCLE_50, (85, 85, 135, 135), "A4", (123.5, 62.5, 173.5, 112.5), id="circle-50"),
    pytest.param(CIRCLE_200, (10, 10, 210, 210), "A3", (110, 31, 310, 231), id="circle-200"),
    pytest.param(
        FLAT_SIDED_180, (20, 20, 164, 200), "A3", (138, 41, 282, 221), id="flat-sided-circle-180"
    ),
    pytest.param(
        FOOTPRINT_SQUARE_50,
        (35, 25, 85, 75),
        "A4",
        (123.5, 62.5, 173.5, 112.5),
        id="footprint-square-50",
    ),
    pytest.param(
        FOOTPRINT_ROTATED_200,
        (100, 10, 200, 210),
        "A3",
        (160, 31, 260, 231),
        id="footprint-rotated-200x100",
    ),
]


class TestCurvedAndFootprintOutlines:
    @pytest.mark.parametrize(("body", "before", "paper", "after"), OUTLINE_CASES)
    def test_sheet_choice_and_position(self, body, before, paper, after):
        new_text, report = center_pcb_text(_outline_pcb(body))

        assert report.bbox_before == pytest.approx(before)
        assert (report.paper_before, report.paper_after) == ("A4", paper)
        assert f'(paper "{paper}")' in new_text
        assert report.usable_area == (A3_USABLE if paper == "A3" else usable_area(A4_W, A4_H))
        # Where the outline really is afterwards, measured from the moved text.
        moved = edge_cuts_bbox(new_text)
        assert moved == pytest.approx(after)
        assert report.bbox_after == pytest.approx(after)
        x0, y0, x1, y1 = report.usable_area
        assert x0 <= moved[0] and y0 <= moved[1] and moved[2] <= x1 and moved[3] <= y1
        assert (moved[0] + moved[2]) / 2 == pytest.approx((x0 + x1) / 2)
        assert (moved[1] + moved[3]) / 2 == pytest.approx((y0 + y1) / 2)

    @pytest.mark.parametrize(("body", "before", "paper", "after"), OUTLINE_CASES)
    def test_second_run_is_noop(self, body, before, paper, after):
        first, r1 = center_pcb_text(_outline_pcb(body))
        second, r2 = center_pcb_text(first)
        assert r1.changed
        assert not r2.changed
        assert second == first

    def test_round_board_gets_the_sheet_and_place_of_a_square_of_its_extent(self):
        _, circle = center_pcb_text(_outline_pcb(CIRCLE_200))
        _, square = center_pcb_text(_outline_pcb(SQUARE_200))
        assert circle.paper_after == square.paper_after == "A3"
        assert circle.bbox_after == square.bbox_after
        assert (circle.dx_mm, circle.dy_mm) == (square.dx_mm, square.dy_mm)

    @pytest.mark.parametrize("paper", ["keep", "A4"])
    def test_round_board_too_tall_for_the_sheet_is_refused(self, paper):
        # 200 mm across, against the 155 mm of usable height on A4.
        with pytest.raises(ValueError, match=r"200 x 200 mm\) does not fit"):
            center_pcb_text(_outline_pcb(CIRCLE_200), paper=paper)

    def test_circle_is_written_centered(self, tmp_path: Path):
        pcb = tmp_path / "board.kicad_pcb"
        pcb.write_text(_outline_pcb(CIRCLE_50))
        report = center_on_sheet(pcb)
        assert (report.dx_mm, report.dy_mm) == (38.5, -22.5)
        assert "(gr_circle (center 148.5 87.5) (end 173.5 87.5)" in pcb.read_text()

    def test_footprint_outline_moves_with_its_footprint(self):
        new_text, report = center_pcb_text(_outline_pcb(FOOTPRINT_SQUARE_50))
        assert (report.dx_mm, report.dy_mm) == (88.5, 37.5)
        assert "(at 148.5 87.5)" in new_text
        assert "(fp_rect (start -25 -25) (end 25 25)" in new_text  # footprint-relative

    def test_cli_reports_the_round_board_at_its_full_size(self, tmp_path: Path, capsys):
        from kicad_tools.cli import main

        pcb = tmp_path / "board.kicad_pcb"
        pcb.write_text(_outline_pcb(CIRCLE_200))
        original = pcb.read_bytes()

        assert main(["pcb", "center-on-sheet", str(pcb), "--dry-run"]) == 0

        out = capsys.readouterr().out
        assert "[200 x 200 mm]" in out
        assert "Paper: A4 -> A3" in out
        assert pcb.read_bytes() == original


#: An otherwise centrable 30 x 20 mm board carrying one Edge.Cuts graphic the
#: shared bounds refuse, and the message the refusal gives.
MALFORMED_OUTLINES = [
    pytest.param(
        f' (gr_text "REV A" (at 110 110) (layer "Edge.Cuts"))\n'
        f" (gr_rect (start 100 100) (end 130 120) {_EDGE})\n",
        "Unsupported Edge.Cuts geometry: gr_text",
        id="text-on-edge-cuts",
    ),
    pytest.param(
        f" (gr_rect (start 100 100) (end 130 120) {_EDGE})\n"
        f" (gr_arc (start 100 100) (mid 115 100) (end 130 100) {_EDGE})\n",
        "Malformed Edge.Cuts gr_arc: collinear arc points",
        id="collinear-arc",
    ),
]


class TestMalformedOutlineIsRefused:
    """A board whose outline cannot be measured is left exactly as it was."""

    @pytest.mark.parametrize(("body", "message"), MALFORMED_OUTLINES)
    def test_no_partial_measurement(self, body, message):
        with pytest.raises(ValueError, match=re.escape(message)):
            center_pcb_text(_outline_pcb(body))

    @pytest.mark.parametrize("fmt", ["text", "json"])
    @pytest.mark.parametrize(("body", "message"), MALFORMED_OUTLINES)
    def test_cli_exits_1_without_writing(self, tmp_path: Path, capsys, fmt, body, message):
        from kicad_tools.cli import main

        pcb = tmp_path / "board.kicad_pcb"
        pcb.write_text(_outline_pcb(body))
        original = pcb.read_bytes()

        assert main(["pcb", "center-on-sheet", str(pcb), "--format", fmt]) == 1

        captured = capsys.readouterr()
        if fmt == "json":
            assert json.loads(captured.out) == {"error": message}
            assert captured.err == ""
        else:
            assert captured.out == "" and f"Error: {message}" in captured.err
        assert "Traceback" not in captured.err
        assert pcb.read_bytes() == original
        assert [p.name for p in tmp_path.iterdir()] == [pcb.name]

    @pytest.mark.parametrize(("body", "message"), MALFORMED_OUTLINES)
    def test_cli_creates_no_output_copy(self, tmp_path: Path, capsys, body, message):
        from kicad_tools.cli import main

        pcb = tmp_path / "board.kicad_pcb"
        pcb.write_text(_outline_pcb(body))
        original = pcb.read_bytes()
        out = tmp_path / "centered.kicad_pcb"

        assert main(["pcb", "center-on-sheet", str(pcb), "-o", str(out)]) == 1

        assert f"Error: {message}" in capsys.readouterr().err
        assert pcb.read_bytes() == original
        assert [p.name for p in tmp_path.iterdir()] == [pcb.name]
