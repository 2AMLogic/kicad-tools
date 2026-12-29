"""Copper-rim and drill-wall clearance to Edge.Cuts (Issue #11988)."""

import json
from dataclasses import replace

import pytest

from kicad_tools.cli.check_cmd import main
from kicad_tools.core.geometry import point_to_segment_distance
from kicad_tools.schema.pcb import PCB
from kicad_tools.validate import DRCChecker


def _write_board(
    tmp_path, *, outline="gr_rect (start 0 0) (end 20 20)", at="0.60 4", drill="(drill 0.20)"
):
    path = tmp_path / "via.kicad_pcb"
    path.write_text(f"""(kicad_pcb (version 20241229) (generator pcbnew)
      (layers (0 "F.Cu" signal) (1 "In1.Cu" signal) (2 "In2.Cu" signal)
              (3 "In3.Cu" signal) (4 "In4.Cu" signal) (31 "B.Cu" signal))
      (net 0 "") (net 1 "GND")
      ({outline} (stroke (width 0.05) (type default)) (fill none) (layer "Edge.Cuts"))
      (via (at {at}) (size 0.50) {drill} (layers "F.Cu" "B.Cu") (net 1)))""")
    return path


@pytest.mark.parametrize("drill, expected_rc", [("(drill 0.20)", 0), ("", 2)])
def test_six_layer_manufacturer_check(tmp_path, capsys, drill, expected_rc):
    path = _write_board(tmp_path, drill=drill)
    rc = main(
        [
            str(path),
            "--mfr",
            "jlcpcb",
            "--layers",
            "6",
            "--only",
            "edge",
            "--drc-only",
            "--format",
            "json",
        ]
    )
    assert rc == expected_rc
    violations = json.loads(capsys.readouterr().out)["violations"]
    if drill:
        rules = DRCChecker(PCB.load(path), manufacturer="jlcpcb", layers=6).design_rules
        assert (rules.min_copper_to_edge_mm, rules.min_hole_to_edge_mm) == (0.30, 0.40)
        assert violations == []
    else:
        (finding,) = violations
        assert finding["type"] == "edge_clearance_via"
        assert finding["key"] == "edge_clearance_via|Net 1||F.Cu"
        assert "drill diameter unavailable" in finding["message"]
        assert finding["actual_value"] == pytest.approx(0.35)
        assert finding["required_value"] == 0.40


@pytest.mark.parametrize(
    "copper_min, hole_min, failures",
    [
        (0.30, 0.40, ()),
        (0.40, 0.30, ("copper rim",)),
        (0.30, 0.55, ("drill wall",)),
        (0.40, 0.55, ("copper rim", "drill wall")),
        (0.35, 0.40, ()),
        (0.350500, 0.40, ()),
        (0.350501, 0.40, ("copper rim",)),
        (0.30, 0.50, ()),
        (0.30, 0.500099, ()),
        (0.30, 0.500101, ("drill wall",)),
    ],
)
def test_straight_edge_limits(tmp_path, copper_min, hole_min, failures):
    checker = DRCChecker(PCB.load(_write_board(tmp_path)), layers=6)
    checker.design_rules = replace(
        checker.design_rules, min_copper_to_edge_mm=copper_min, min_hole_to_edge_mm=hole_min
    )
    errors = checker.check_edge_clearances().errors
    assert len(errors) == len(failures)
    assert len({v.key for v in errors}) == len(failures)
    for feature in failures:
        (finding,) = [v for v in errors if feature in v.message]
        assert finding.rule_id == "edge_clearance_via"
        assert finding.location == pytest.approx((0.60, 4))
        actual, required = (0.35, copper_min) if feature == "copper rim" else (0.50, hole_min)
        assert finding.actual_value == pytest.approx(actual)
        assert finding.required_value == required


def test_translated_circle_accounts_for_chord_error_on_both_gaps(tmp_path):
    path = _write_board(
        tmp_path, outline="gr_circle (center 110 210) (end 120 210)", at="119.4 210"
    )
    pcb = PCB.load(path)
    edges = pcb.get_board_outline_segments()
    assert edges.max_error_mm > 0
    (via,) = pcb.vias
    chord_distance = min(point_to_segment_distance(*via.position, *a, *b) for a, b in edges)

    checker = DRCChecker(pcb, layers=6)
    checker.design_rules = replace(
        checker.design_rules, min_copper_to_edge_mm=0.4, min_hole_to_edge_mm=0.55
    )
    errors = checker.check_edge_clearances().errors
    assert len(errors) == 2
    for feature, radius in (("copper rim", 0.25), ("drill wall", 0.10)):
        (finding,) = [v for v in errors if feature in v.message]
        assert finding.actual_value == pytest.approx(
            chord_distance - radius - edges.max_error_mm, abs=1e-10
        )
        assert finding.location == pytest.approx((119.4, 210))
