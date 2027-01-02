"""Pair-specific drill (hole-to-hole) spacing on JLCPCB profiles (Issue #11983).

JLCPCB publishes "Via Hole-to-Hole Spacing 0.2mm" and "Pad Hole-to-Hole
Spacing 0.45mm"; every other pair keeps the 0.5 mm design margin.  All gaps
below are drill edge to edge.
"""

from __future__ import annotations

import json
import math
import random
from itertools import combinations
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
from kicad_tools.validate.rules import dimensions
from kicad_tools.validate.rules.base import DRC_TOLERANCE
from kicad_tools.validate.rules.dimensions import DimensionRules

VIA_DRILL = 0.2
PAD_DRILL = 0.8
JLC = ("jlcpcb", "jlcpcb-tier1")


def _rules(mfr: str = "jlcpcb", layers: int = 6):
    return get_profile(mfr).get_design_rules(layers=layers)


def _via(
    x: float, net: int = 1, kind: str = "", layers: str = '"F.Cu" "B.Cu"', y: float = 10.0
) -> str:
    return (
        f"(via {kind} (at {x:.4f} {y:.4f}) (size 0.5) (drill {VIA_DRILL}) "
        f"(layers {layers}) (net {net}))"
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


# --- Pair search (Issue #12105) ----------------------------------------------
# The rule measures only the pairs whose drill boxes come within the largest
# resolved requirement.  ``_checked`` holds a layout to the ordered result of
# the same rule measuring every pair.


def _every_pair(bounds, margin):
    return combinations(range(len(bounds)), 2)


def _checked(monkeypatch, pcb: PCB, rules, floor: float | None = None):
    """Hole findings, once the whole ordered result matches an every-pair run."""
    searched = DimensionRules(floor).check(pcb, rules)
    with monkeypatch.context() as patch:
        patch.setattr(dimensions, "candidate_pairs", _every_pair)
        exhaustive = DimensionRules(floor).check(pcb, rules)
    assert searched.violations == exhaustive.violations
    return [v for v in searched.violations if v.rule_id == "hole_to_hole_clearance"]


def _measured(monkeypatch, pcb: PCB, rules, floor: float | None = None) -> int:
    """How many exact distances one check computes."""
    calls = []
    edge_distance = dimensions._edge_distance

    def counting(a, b):
        calls.append((a.item, b.item))
        return edge_distance(a, b)

    with monkeypatch.context() as patch:
        patch.setattr(dimensions, "_edge_distance", counting)
        DimensionRules(floor).check(pcb, rules)
    return len(calls)


@pytest.mark.parametrize("rotation", [0, 45, 90, 135])
def test_rotated_slot_ends_are_searched(tmp_path, monkeypatch, rotation):
    # A 0.6 x 3.0 mm slot reaches 1.5 mm from its centre along its axis and
    # 0.3 mm across it.  Of eight vias 2.0 mm out, one per 45 degrees, only
    # the two off its ends are 0.4 mm from it.  A box around the pad centre,
    # or around the unrotated slot, stops short of them.
    ring = [
        _via(20 + 2.0 * math.cos(math.radians(a)), y=20 + 2.0 * math.sin(math.radians(a)))
        for a in range(0, 360, 45)
    ]
    slot = _pad("J1", 20, drill="(drill oval 0.6 3.0)", y=20, rotation=rotation)
    findings = _checked(monkeypatch, _board(tmp_path, slot, *ring), _rules())
    assert [v.actual_value for v in findings] == [pytest.approx(0.4, abs=1e-3)] * 2
    assert {v.items[1] for v in findings} == {"J1-1:A"}


def test_project_floor_above_the_profile_widens_the_search(tmp_path, monkeypatch):
    # 0.7 mm gaps clear every profile figure (0.5 mm at most).  They fail only
    # the 0.75 mm project minimum, which the search then has to reach.
    pcb = _board(
        tmp_path,
        _via(10),
        _via(10 + VIA_DRILL + 0.7),
        _via(50),
        _pad("J1", 30),
        _pad("J2", 30 + PAD_DRILL + 0.7),
        _pad("J3", 50 + (VIA_DRILL + PAD_DRILL) / 2 + 0.7),
    )
    assert _checked(monkeypatch, pcb, _rules()) == []
    assert _checked(monkeypatch, pcb, _rules(), floor=0.5) == []  # echoes the profile scalar
    findings = _checked(monkeypatch, pcb, _rules(), floor=0.75)
    assert [v.items for v in findings] == [("A", "A"), ("A", "J3-1:A"), ("J1-1:A", "J2-1:A")]
    for finding in findings:
        assert finding.required_value == 0.75
        assert finding.actual_value == pytest.approx(0.7)
        assert "project minimum" in finding.message


@pytest.mark.parametrize(
    ("builder", "mfr", "layers"), [(_mixed_pair, "jlcpcb", 6), (_via_pair, "pcbway", 4)]
)
@pytest.mark.parametrize(
    ("steps", "expected"),
    # One step below 0.5 mm the comparison turns on float rounding, so only
    # the every-pair match is asserted there.
    [(-3, 1), (-2, 1), (-1, None), (0, 0), (1, 0), (2, 0), (3, 0)],
)
def test_gaps_around_the_tolerance_match_every_pair(
    tmp_path, monkeypatch, builder, mfr, layers, steps, expected
):
    # Side-by-side holes are the tightest case for the search: their boxes are
    # exactly the drill gap apart.  Both pairs carry their profile's largest
    # requirement, 0.5 mm, so the steps cross the failure threshold
    # (0.5 mm - tolerance) and then the search margin (0.5 mm + tolerance).
    pcb = builder(tmp_path, 0.5 + steps * DRC_TOLERANCE)
    findings = _checked(monkeypatch, pcb, _rules(mfr, layers))
    if expected is not None:
        assert len(findings) == expected


def test_net_relationship_and_shared_footprint_do_not_narrow_the_search(tmp_path, monkeypatch):
    # Each pair is 0.1 mm apart.  Same-net and floating pairs fail like any
    # other, and two pads of one footprint stay a warning.
    pcb = _board(
        tmp_path,
        _via(10, 1),
        _via(10.3, 1),
        _via(20, 0),
        _via(20.3, 0),
        _via(30, 1),
        _via(30.3, 2),
        '(footprint "t:J1" (layer "F.Cu") (at 40 10) '
        '(property "Reference" "J1" (at 0 0) (layer "F.SilkS")) '
        '(pad "1" thru_hole circle (at 0 0) (size 1.2 1.2) (drill 0.8) (layers "*.Cu")) '
        '(pad "2" thru_hole circle (at 0.9 0) (size 1.2 1.2) (drill 0.8) (layers "*.Cu")))',
    )
    findings = _checked(monkeypatch, pcb, _rules())
    assert [(v.severity, v.nets, v.required_value) for v in findings] == [
        ("error", ("A", "A"), 0.2),
        ("error", ("", ""), 0.2),
        ("error", ("A", "B"), 0.2),
        ("warning", ("net:0", "net:0"), 0.45),
    ]
    assert [v.actual_value for v in findings] == [pytest.approx(0.1)] * 4


def test_widely_spaced_vias_are_not_measured_pair_by_pair(tmp_path, monkeypatch):
    # 144 vias on a 2 mm grid and one more 0.1 mm from the first: 10,440
    # pairs, of which only that close one is near enough to measure.
    grid = [_via(10 + 2 * col, y=10 + 2 * row) for row in range(12) for col in range(12)]
    pcb = _board(tmp_path, *grid, _via(10.3))
    assert _measured(monkeypatch, pcb, _rules()) == 1
    (finding,) = _checked(monkeypatch, pcb, _rules())
    assert finding.actual_value == pytest.approx(0.1)


@pytest.mark.parametrize(
    ("attribute", "value"),
    [
        ("drill", 0.0),
        ("drill", -0.2),
        ("drill", math.inf),
        ("position", (math.nan, 10.0)),
        ("position", (math.inf, 10.0)),
    ],
)
def test_hole_without_a_finite_positive_drill_keeps_every_pair(
    tmp_path, monkeypatch, attribute, value
):
    # Five vias, four of them 5 mm apart.  One malformed hole takes the search
    # out: all ten pairs are measured, and the close pair is still reported.
    pcb = _board(tmp_path, *(_via(10 + 5 * n) for n in range(4)), _via(10.3))
    setattr(pcb.vias[2], attribute, value)
    assert _measured(monkeypatch, pcb, _rules()) == math.comb(5, 2)
    assert ("A", "A") in [v.items for v in _checked(monkeypatch, pcb, _rules())]


def test_infinite_requirement_keeps_every_pair(tmp_path, monkeypatch):
    pcb = _board(tmp_path, *(_via(10 + 5 * n) for n in range(4)))
    assert _measured(monkeypatch, pcb, _rules(), floor=math.inf) == math.comb(4, 2)
    assert len(_checked(monkeypatch, pcb, _rules(), floor=math.inf)) == math.comb(4, 2)


@pytest.mark.parametrize("seed", range(6))
def test_mixed_layouts_match_every_pair(tmp_path, monkeypatch, seed):
    # Vias, round pads and slots at arbitrary rotations, crowded enough to
    # fail and spread enough to prune.  A repeated reference stands in for
    # one multi-pad footprint.
    rng = random.Random(seed)
    items = []
    for _ in range(36):
        x, y = rng.uniform(10, 22), rng.uniform(10, 22)
        kind = rng.choice(["via", "pad", "slot"])
        if kind == "via":
            items.append(_via(x, rng.choice([0, 1, 2]), y=y))
        else:
            drill = (
                f"(drill {PAD_DRILL})"
                if kind == "pad"
                else rng.choice([SLOT, "(drill oval 2.4 0.5)"])
            )
            ref = f"J{rng.randrange(6)}"
            items.append(_pad(ref, x, rng.choice([1, 2]), drill, y, rng.choice([0, 30, 90, 225])))
    pcb = _board(tmp_path, *items)
    settings = [
        (_rules(), None),
        (_rules(), 0.75),
        (_rules("pcbway", 4), None),
        (_overridden(0.6), None),
    ]
    for rules, floor in settings:
        assert _checked(monkeypatch, pcb, rules, floor)
        assert _measured(monkeypatch, pcb, rules, floor) < math.comb(36, 2) / 2
