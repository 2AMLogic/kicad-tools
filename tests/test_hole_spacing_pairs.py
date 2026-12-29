"""Pair-specific drill (hole-to-hole) spacing on JLCPCB profiles (Issue #11983).

JLCPCB publishes "Via Hole-to-Hole Spacing 0.2mm" and "Pad Hole-to-Hole
Spacing 0.45mm"; every other pair keeps the 0.5 mm design margin.  All gaps
below are drill edge to edge.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from kicad_tools.drc.checker import CheckResult, check_manufacturer_rules
from kicad_tools.drc.report import DRCReport
from kicad_tools.drc.violation import DRCViolation, Severity, ViolationType
from kicad_tools.manufacturers import get_profile
from kicad_tools.manufacturers.base import conservative_hole_spacing
from kicad_tools.manufacturers.fabrication_overrides import (
    FabricationOverride,
    apply_fabrication_overrides,
)
from kicad_tools.manufacturers.project_generator import build_project_rules
from kicad_tools.router.mfr_limits import get_mfr_limits
from kicad_tools.schema.pcb import PCB
from kicad_tools.validate.rules.dimensions import DimensionRules

VIA_DRILL = 0.2
PAD_DRILL = 0.8
JLC = ("jlcpcb", "jlcpcb-tier1")


def _rules(mfr: str = "jlcpcb", layers: int = 6):
    return get_profile(mfr).get_design_rules(layers=layers)


def _via(x: float, net: int = 1, kind: str = "", layers: str = '"F.Cu" "B.Cu"') -> str:
    return (
        f"(via {kind} (at {x:.4f} 10) (size 0.5) (drill {VIA_DRILL}) (layers {layers}) (net {net}))"
    )


def _pad(
    ref: str,
    x: float,
    net: int = 1,
    drill: str = f"(drill {PAD_DRILL})",
    y: float = 10.0,
    rotation: float = 0,
) -> str:
    name = {1: "A", 2: "B"}[net]
    return (
        f'(footprint "t:{ref}" (layer "F.Cu") (at {x:.4f} {y:.4f}) '
        f'(property "Reference" "{ref}" (at 0 0) (layer "F.SilkS")) '
        f'(pad "1" thru_hole circle (at 0 0 {rotation}) (size 1.2 1.2) {drill} '
        f'(layers "*.Cu") (net {net} "{name}")))'
    )


def _board(tmp_path: Path, *items: str) -> PCB:
    path = tmp_path / "holes.kicad_pcb"
    path.write_text(
        '(kicad_pcb (version 20241229) (generator "t") '
        '(layers (0 "F.Cu" signal) (4 "In1.Cu" signal) (6 "In2.Cu" signal) '
        '(2 "B.Cu" signal)) (net 0 "") (net 1 "A") (net 2 "B") ' + " ".join(items) + ")",
        encoding="utf-8",
    )
    return PCB.load(path)


def _findings(pcb: PCB, rules):
    results = DimensionRules().check(pcb, rules)
    return [v for v in results.violations if v.rule_id == "hole_to_hole_clearance"]


def _via_pair(tmp_path: Path, gap: float, other_net: int = 1) -> PCB:
    return _board(tmp_path, _via(10), _via(10 + VIA_DRILL + gap, other_net))


def _pad_pair(tmp_path: Path, gap: float, other_net: int = 1) -> PCB:
    return _board(tmp_path, _pad("J1", 10), _pad("J2", 10 + PAD_DRILL + gap, other_net))


def _mixed_pair(tmp_path: Path, gap: float, other_net: int = 1) -> PCB:
    centre = (VIA_DRILL + PAD_DRILL) / 2 + gap
    return _board(tmp_path, _via(10), _pad("J1", 10 + centre, other_net))


@pytest.mark.parametrize("mfr", JLC)
def test_every_jlc_stackup_declares_both_pair_figures(mfr):
    stackups = get_profile(mfr).design_rules
    assert stackups
    for name, rules in stackups.items():
        assert (
            rules.min_via_hole_to_hole_mm,
            rules.min_pad_hole_to_hole_mm,
            rules.min_hole_to_hole_mm,
        ) == (0.2, 0.45, 0.5), name


@pytest.mark.parametrize("mfr", JLC)
@pytest.mark.parametrize("other_net", [1, 2])
@pytest.mark.parametrize("gap", [0.4, 0.2])
def test_via_pair_passes_at_and_above_published_figure(tmp_path, mfr, other_net, gap):
    assert _findings(_via_pair(tmp_path, gap, other_net), _rules(mfr)) == []


@pytest.mark.parametrize("other_net", [1, 2])
def test_via_pair_fails_just_below_published_figure(tmp_path, other_net):
    (finding,) = _findings(_via_pair(tmp_path, 0.199, other_net), _rules())
    assert finding.required_value == 0.2
    assert finding.severity == "error"
    assert "minimum 0.200mm (via-to-via, manufacturer capability)" in finding.message


@pytest.mark.parametrize("mfr", JLC)
@pytest.mark.parametrize("other_net", [1, 2])
def test_pad_pair_passes_at_published_figure(tmp_path, mfr, other_net):
    assert _findings(_pad_pair(tmp_path, 0.45, other_net), _rules(mfr)) == []


@pytest.mark.parametrize("other_net", [1, 2])
@pytest.mark.parametrize("gap", [0.4, 0.449])
def test_pad_pair_fails_below_published_figure(tmp_path, other_net, gap):
    (finding,) = _findings(_pad_pair(tmp_path, gap, other_net), _rules())
    assert finding.required_value == 0.45
    assert "(pad-to-pad, manufacturer capability)" in finding.message


@pytest.mark.parametrize("other_net", [1, 2])
def test_via_to_pad_keeps_conservative_fallback(tmp_path, other_net):
    assert _findings(_mixed_pair(tmp_path, 0.5, other_net), _rules()) == []
    (finding,) = _findings(_mixed_pair(tmp_path, 0.4, other_net), _rules())
    assert finding.required_value == 0.5
    assert "(unspecified pair, conservative fallback)" in finding.message


def test_close_via_to_pad_regression_3842_still_fails(tmp_path):
    (finding,) = _findings(_mixed_pair(tmp_path, 0.1516), _rules())
    assert finding.severity == "error"
    assert finding.actual_value == pytest.approx(0.1516, abs=1e-4)


@pytest.mark.parametrize(
    ("kind", "layers"),
    [
        ("micro", '"F.Cu" "In1.Cu"'),
        ("blind", '"F.Cu" "In1.Cu"'),
        ("buried", '"In1.Cu" "In2.Cu"'),
    ],
)
def test_non_through_vias_use_fallback(tmp_path, kind, layers):
    for partner in (_via(10), _via(10, kind=kind, layers=layers)):
        pcb = _board(tmp_path, partner, _via(10 + VIA_DRILL + 0.4, kind=kind, layers=layers))
        (finding,) = _findings(pcb, _rules())
        assert finding.required_value == 0.5


SLOT = "(drill oval 0.6 1.6)"  # 0.6 wide, 1.6 long along local Y


def test_slot_pairs_use_fallback(tmp_path):
    # Side by side along X: gap is measured between the 0.6 mm widths.
    partners = {
        "slot": (_pad("J2", 10 + 0.6 + 0.47, drill=SLOT), 0.47),
        "round pad": (_pad("J2", 10 + 0.3 + 0.4 + 0.47), 0.47),
        "via": (_via(10 + 0.3 + 0.1 + 0.47), 0.47),
    }
    for name, (partner, gap) in partners.items():
        (finding,) = _findings(_board(tmp_path, _pad("J1", 10, drill=SLOT), partner), _rules())
        assert finding.required_value == 0.5, name
        assert finding.actual_value == pytest.approx(gap), name


def test_slot_gap_follows_pad_rotation(tmp_path):
    # Rotated 90 degrees the 1.6 mm length points along X, so the same centres
    # leave 0.4 mm between the slot's end and the via instead of 0.9 mm.
    via = _via(10 + 0.8 + 0.1 + 0.4)
    assert _findings(_board(tmp_path, _pad("J1", 10, drill=SLOT), via), _rules()) == []
    (finding,) = _findings(_board(tmp_path, _pad("J1", 10, drill=SLOT, rotation=90), via), _rules())
    assert finding.actual_value == pytest.approx(0.4)


def test_diagonal_slot_uses_kicad_rotation_direction(tmp_path):
    # Along the +45 degree slot axis the via is 0.8 mm right and 0.8 mm up.
    # With the opposite rotation it lies across the slot instead.
    via = _via(10.8)
    toward = _pad("J1", 10, drill="(drill oval 1.6 0.6)", y=10.8, rotation=45)
    away = _pad("J1", 10, drill="(drill oval 1.6 0.6)", y=10.8, rotation=-45)
    (finding,) = _findings(_board(tmp_path, toward, via), _rules())
    assert finding.actual_value == pytest.approx(math.hypot(0.8, 0.8) - 0.8 - VIA_DRILL / 2)
    assert _findings(_board(tmp_path, away, via), _rules()) == []


def test_equal_axis_oval_is_a_round_pad_hole(tmp_path):
    oval = "(drill oval 0.8 0.8)"
    pcb = _board(tmp_path, _pad("J1", 10, drill=oval), _pad("J2", 10 + PAD_DRILL + 0.4, drill=oval))
    (finding,) = _findings(pcb, _rules())
    assert finding.required_value == 0.45


def test_same_footprint_pad_pair_stays_a_warning(tmp_path):
    pcb = _board(
        tmp_path,
        '(footprint "t:J1" (layer "F.Cu") (at 10 10) '
        '(property "Reference" "J1" (at 0 0) (layer "F.SilkS")) '
        '(pad "1" thru_hole circle (at 0 0) (size 1.2 1.2) (drill 0.8) (layers "*.Cu")) '
        '(pad "2" thru_hole circle (at 1.2 0) (size 1.2 1.2) (drill 0.8) (layers "*.Cu")))',
    )
    (finding,) = _findings(pcb, _rules())
    assert finding.severity == "warning"
    assert finding.required_value == 0.45


def _overridden(value: float):
    override = FabricationOverride(
        field="min_hole_to_hole_mm",
        value=value,
        manufacturer_id="jlcpcb",
        source="https://jlcpcb.com/capabilities/pcb-capabilities/",
        reason="test",
        tracking_issue="#11983",
    )
    return apply_fabrication_overrides(_rules(), [override], manufacturer_id="jlcpcb")


@pytest.mark.parametrize(
    ("override", "via", "pad", "mixed"),
    [
        (0.45, 0.2, 0.45, 0.45),  # relaxes the margin; never tightens via pairs
        (0.47, 0.2, 0.47, 0.47),
        (0.5, 0.5, 0.5, 0.5),  # explicit, so stricter than the pair figures
        (0.6, 0.6, 0.6, 0.6),
    ],
)
def test_board_override_semantics(tmp_path, override, via, pad, mixed):
    rules = _overridden(override)
    for builder, required in ((_via_pair, via), (_pad_pair, pad), (_mixed_pair, mixed)):
        assert _findings(builder(tmp_path, required), rules) == []
        (finding,) = _findings(builder(tmp_path, required - 0.001), rules)
        assert finding.required_value == required
        if required == override != 0.45:  # 0.45 pad pairs are still the capability
            assert "board override" in finding.message


def test_profile_without_pair_figures_is_unchanged(tmp_path):
    rules = _rules("pcbway", layers=4)
    for builder in (_via_pair, _pad_pair, _mixed_pair):
        (finding,) = _findings(builder(tmp_path, 0.4), rules)
        assert finding.required_value == 0.5
        assert finding.message.endswith("minimum 0.500mm")


@pytest.mark.parametrize("mfr", JLC)
def test_shared_scalar_consumers_are_not_lowered(mfr):
    """Generated constraints, repair and routing read the 0.5 mm scalar."""
    assert _rules(mfr).min_hole_to_hole_mm == 0.5
    assert get_mfr_limits(mfr).min_hole_to_hole == 0.5


@pytest.mark.parametrize(
    ("items", "actual", "limit"),
    [
        (["Via [A] on F.Cu - B.Cu", "Via [B] on F.Cu - B.Cu"], 0.4, 0.2),
        (["PTH pad 1 [A] of J1", "PTH pad 2 [B] of J2"], 0.46, 0.45),
        (["Via [A] on F.Cu - B.Cu", "PTH pad 1 [B] of J2"], 0.4, 0.5),
        (["Micro via [A] on F.Cu - In1.Cu", "Via [A] on F.Cu - B.Cu"], 0.4, 0.5),
        (["Via [A] on F.Cu - B.Cu", "NPTH pad of J6"], 0.4, 0.5),
    ],
)
def test_native_findings_judged_by_pair(items, actual, limit):
    violation = DRCViolation(
        type=ViolationType.HOLE_TO_HOLE_CLEARANCE,
        type_str="hole_to_hole",
        severity=Severity.WARNING,
        message="Drilled hole too close to other hole",
        items=items,
        actual_value_mm=actual,
    )
    report = DRCReport(
        source_file="t.rpt",
        created_at=None,
        pcb_name="t",
        violations=[violation],
    )
    (check,) = check_manufacturer_rules(report, "jlcpcb", layers=6)
    assert check.manufacturer_limit == limit
    assert check.result == (CheckResult.PASS if actual >= limit else CheckResult.FAIL)


def test_copper_writing_gates_keep_the_design_margin(tmp_path):
    """``fix-drc``, the trace optimizer and recipe reroutes are not relaxed."""
    rules = conservative_hole_spacing(_rules())
    for builder in (_via_pair, _pad_pair, _mixed_pair):
        (finding,) = _findings(builder(tmp_path, 0.499), rules)
        assert finding.required_value == 0.5
        assert finding.message.endswith("minimum 0.500mm")


def test_fix_drc_python_checker_still_reports_close_via_pair(tmp_path):
    from kicad_tools.cli.fix_drc_cmd import _run_python_drc

    _via_pair(tmp_path, 0.4)  # passes ``kct check``; a repair still needs 0.5 mm
    report = _run_python_drc(tmp_path / "holes.kicad_pcb", manufacturer="jlcpcb", layers=6)
    holes = [v for v in report.violations if v.type == ViolationType.HOLE_TO_HOLE_CLEARANCE]
    assert [v.required_value_mm for v in holes] == [0.5]


def _check_dimensions(board: Path, mfr: str, layers: int) -> int:
    from kicad_tools.cli import main

    return main(
        [
            "check",
            str(board),
            "--mfr",
            mfr,
            "--layers",
            str(layers),
            "--only",
            "dimensions",
            "--drc-only",
        ]
    )


@pytest.mark.parametrize(("floor", "expected"), [(None, 0), (0.1, 0), (0.5, 0), (0.6, 2)])
def test_check_project_drill_floor(tmp_path, capsys, floor, expected):
    _via_pair(tmp_path, 0.4)
    board = tmp_path / "holes.kicad_pcb"
    if floor is not None:
        project = {"board": {"design_settings": {"rules": {"min_hole_to_hole": floor}}}}
        board.with_suffix(".kicad_pro").write_text(json.dumps(project))
    assert _check_dimensions(board, "jlcpcb", 6) == expected
    if expected:
        assert f"minimum {floor:.3f}mm (via-to-via, project minimum)" in capsys.readouterr().out


@pytest.mark.parametrize("mfr", JLC)
def test_check_generated_project_keeps_pair_figures(tmp_path, mfr):
    """The scalar kct writes into its own projects does not cancel the via figure."""
    _via_pair(tmp_path, 0.4)
    board = tmp_path / "holes.kicad_pcb"
    generated = build_project_rules(_rules(mfr))
    assert generated["min_hole_to_hole"] == 0.5
    project = {"board": {"design_settings": {"rules": generated}}}
    board.with_suffix(".kicad_pro").write_text(json.dumps(project))
    assert _check_dimensions(board, mfr, 6) == 0


@pytest.mark.parametrize(
    ("override", "floor", "via", "mixed"),
    [
        (0.45, 0.45, 0.2, 0.45),  # project echoes the overridden scalar
        (0.45, 0.5, 0.2, 0.45),  # project generated before the override
        (0.45, 0.6, 0.6, 0.6),
        (None, 0.3, 0.3, 0.5),  # not an echo: still a project tightening
    ],
)
def test_project_floor_echo_and_tightening(tmp_path, override, floor, via, mixed):
    rules = _rules() if override is None else _overridden(override)
    for builder, required in ((_via_pair, via), (_mixed_pair, mixed)):
        pcb = builder(tmp_path, 0.1)
        results = DimensionRules(floor).check(pcb, rules)
        (finding,) = [v for v in results.violations if v.rule_id == "hole_to_hole_clearance"]
        assert finding.required_value == required


@pytest.mark.parametrize(("mfr", "expected"), [("pcbway", 0), ("jlcpcb", 2), ("jlcpcb-tier1", 2)])
def test_check_slot_spacing_by_profile(tmp_path, mfr, expected):
    _board(tmp_path, _pad("J1", 10, drill=SLOT), _via(10.87))
    assert _check_dimensions(tmp_path / "holes.kicad_pcb", mfr, 4) == expected


def test_routing_aware_placement_keeps_drill_margin(tmp_path, capsys):
    from kicad_tools.cli.placement_cmd import main

    _board(
        tmp_path,
        _via(10, 2),
        _via(10.6, 2),
        _pad("J1", 15).replace("(at 0 0)", "(at 0 3)"),
        _pad("J2", 20).replace("(at 0 0)", "(at 0 3)"),
        '(segment (start 15 10) (end 20 10) (width 0.2) (layer "F.Cu") (net 1))',
        '(gr_rect (start 0 0) (end 30 30) (stroke (width 0.1) (type default)) (fill none) (layer "Edge.Cuts"))',
    )
    status = main(
        [
            "optimize",
            str(tmp_path / "holes.kicad_pcb"),
            "--routing-aware",
            "--iterations",
            "1",
            "--dry-run",
            "--format",
            "json",
            "--quiet",
        ]
    )
    result = json.loads(capsys.readouterr().out)
    assert result["routes_completed"] == 1
    assert result["message"] == "DRC violations: 1 errors"
    assert result["converged"] is False
    assert status == 1
