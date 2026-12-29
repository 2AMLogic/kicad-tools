"""Six-layer JLCPCB through-via ring floor (Issue #11982).

JLC states the via rule as a *diameter* difference ("Via diameter should be
0.1mm (0.15mm preferred) larger than Via hole size"), so the radial ring floor
is 0.05 mm.  The 0.15 mm on the same page is the component PTH ring, which
must keep applying to soldered pads.
"""

from __future__ import annotations

import json

import pytest

from kicad_tools.cli.check_cmd import main as check_main
from kicad_tools.drc.checker import CheckResult, _check_violation
from kicad_tools.drc.violation import DRCViolation, Severity, ViolationType
from kicad_tools.manufacturers import get_profile
from kicad_tools.pcb.reinforce import clear_anchors, stitch_via_geometry
from kicad_tools.physics.wire_gauge import anchor_drill_for_awg
from kicad_tools.schema.pcb import PCB

VIA_FLOOR = 0.05
PTH_FLOOR = 0.15
RING_RULES = {"dimension_annular_ring", "annular_ring", "pth_annular_ring"}
SIX_LAYER = [("jlcpcb", 0.5), ("jlcpcb", 1.0), ("jlcpcb-tier1", 0.5)]

_COPPER = ["F.Cu", "In1.Cu", "In2.Cu", "In3.Cu", "In4.Cu", "B.Cu"]


def _board(tmp_path, *items, inner_oz=0.5):
    """A 10 x 10 mm six-layer board with 1 oz outer and ``inner_oz`` inner copper."""
    ids = [0, 1, 2, 3, 4, 31]
    layers = " ".join(f'({i} "{n}" signal)' for i, n in zip(ids, _COPPER, strict=True))
    stackup = " ".join(
        f'(layer "{n}" (type "copper") (thickness '
        f"{0.035 if n in ('F.Cu', 'B.Cu') else 0.035 * inner_oz}))"
        for n in _COPPER
    )
    path = tmp_path / "board.kicad_pcb"
    path.write_text(
        f"""(kicad_pcb (version 20240108) (generator pcbnew)
  (general (thickness 1.6))
  (layers {layers} (44 "Edge.Cuts" user))
  (setup (stackup {stackup}))
  (net 0 "") (net 1 "A")
  (gr_rect (start 0 0) (end 10 10) (layer "Edge.Cuts") (width 0.1))
  {"".join(items)}
)
"""
    )
    return path


def _via(size, drill):
    return f'(via (at 4 4) (size {size}) (drill {drill}) (layers "F.Cu" "B.Cu") (net 1))'


def _pth_pad(size, drill):
    return (
        '(footprint "T" (layer "F.Cu") (at 6 6) (property "Reference" "J1") '
        f'(pad "1" thru_hole circle (at 0 0) (size {size} {size}) (drill {drill}) '
        '(layers "*.Cu" "*.Mask") (net 1 "A") (uuid "p1")))'
    )


def _check(capsys, path, mfr, *, only="dimensions,annular_ring,solder_mask", extra=()):
    check_main(
        [str(path), "--mfr", mfr, "--layers", "6", "--only", only]
        + ["--drc-only", "--format", "json", *extra]
    )
    out = capsys.readouterr().out
    return json.loads(out[out.index("{") :])


def _ring_findings(report):
    return [v for v in report["violations"] if v["rule_id"] in RING_RULES]


def _dru_min(text, name):
    block = text[text.index(f'(rule "{name} - ') :]
    start = block.index("(constraint annular_width (min ") + len("(constraint annular_width (min ")
    return float(block[start : block.index("mm", start)])


@pytest.mark.parametrize(("mfr", "inner_oz"), SIX_LAYER)
def test_standard_via_clears_and_emitted_rules_agree(tmp_path, capsys, mfr, inner_oz):
    path = _board(tmp_path, _via(0.45, 0.20), inner_oz=inner_oz)
    report = _check(capsys, path, mfr, extra=["--emit-dru"])
    assert _ring_findings(report) == []
    dru = path.with_suffix(".kicad_dru").read_text()
    assert _dru_min(dru, "Annular Ring") == pytest.approx(VIA_FLOOR)
    assert _dru_min(dru, "PTH Annular Ring") == pytest.approx(PTH_FLOOR)


@pytest.mark.parametrize(("mfr", "inner_oz"), SIX_LAYER)
def test_resolved_floors(mfr, inner_oz):
    profile = get_profile(mfr)
    rules = profile.get_design_rules(layers=6, copper_oz=1.0, inner_copper_oz=inner_oz)
    assert rules.min_annular_ring_mm == pytest.approx(VIA_FLOOR)
    assert rules.min_pth_annular_ring_mm == pytest.approx(PTH_FLOOR)
    # Drill and diameter limits are separate and unchanged.
    assert (rules.min_via_drill_mm, rules.min_via_diameter_mm) == (0.2, 0.45)
    # Sizing helpers now honour the profile's own minimum via (was widened to 0.50).
    assert stitch_via_geometry(rules) == (pytest.approx(0.45), pytest.approx(0.2))


@pytest.mark.parametrize("inner_oz", [0.5, 1.0])
def test_dfm_table_entry(inner_oz):
    entry = get_profile("jlcpcb").get_dfm_entry(6, 1.0, inner_oz)
    via = entry.thresholds["annular_ring_via"]
    assert via.danger_mm == pytest.approx(VIA_FLOOR)
    assert via.retrieved == "2026-12-29"
    assert via.source_url == "https://jlcpcb.com/capabilities/pcb-capabilities"
    assert entry.thresholds["annular_ring_pth"].danger_mm == pytest.approx(PTH_FLOOR)


@pytest.mark.parametrize(("mfr", "inner_oz"), SIX_LAYER)
def test_boundary_via_passes_and_undersized_ring_is_the_only_finding(
    tmp_path, capsys, mfr, inner_oz
):
    # Both vias meet the 0.45 mm diameter and 0.20 mm drill minima.
    at_floor = _board(tmp_path, _via(0.45, 0.35), inner_oz=inner_oz)
    assert _check(capsys, at_floor, mfr, only="dimensions,annular_ring")["violations"] == []

    under = _board(tmp_path, _via(0.45, 0.36), inner_oz=inner_oz)
    found = _check(capsys, under, mfr, only="dimensions,annular_ring")["violations"]
    assert found
    assert {v["rule_id"] for v in found} <= {"dimension_annular_ring", "annular_ring"}
    assert "dimension_annular_ring" in {v["rule_id"] for v in found}
    assert {v["required_value"] for v in found} == {VIA_FLOOR}


@pytest.mark.parametrize(("mfr", "inner_oz"), SIX_LAYER)
def test_component_pad_with_thin_ring_still_fails(tmp_path, capsys, mfr, inner_oz):
    path = _board(tmp_path, _pth_pad(0.75, 0.5), inner_oz=inner_oz)  # ring 0.125
    found = _ring_findings(_check(capsys, path, mfr))
    assert "pth_annular_ring" in {v["rule_id"] for v in found}
    assert {v["required_value"] for v in found} == {PTH_FLOOR}


def test_stricter_project_via_ring_is_kept_in_emitted_rules(tmp_path, capsys):
    path = _board(tmp_path, _via(0.45, 0.20))
    path.with_suffix(".kicad_pro").write_text(
        json.dumps({"board": {"design_settings": {"rules": {"min_via_annular_width": 0.15}}}})
    )
    _check(capsys, path, "jlcpcb", extra=["--emit-dru"])
    dru = path.with_suffix(".kicad_dru").read_text()
    assert _dru_min(dru, "Annular Ring") == pytest.approx(0.15)


@pytest.mark.parametrize(
    ("item", "floor", "result"),
    [
        ("Via [A] on F.Cu - B.Cu", VIA_FLOOR, CheckResult.PASS),
        ("PTH pad 1 [A] of J1", PTH_FLOOR, CheckResult.FAIL),
        ("Pad 1 [A] of J1 on F.Cu", PTH_FLOOR, CheckResult.FAIL),
    ],
)
def test_kicad_cli_annular_report_judges_pads_at_the_component_floor(item, floor, result):
    violation = DRCViolation(
        type=ViolationType.VIA_ANNULAR_WIDTH,
        type_str="annular_width",
        severity=Severity.ERROR,
        message="Annular width",
        items=[item],
        actual_value_mm=0.125,
    )
    rules = get_profile("jlcpcb").get_design_rules(layers=6)
    check = _check_violation(violation, "jlcpcb", "JLCPCB", rules)
    assert check.manufacturer_limit == pytest.approx(floor)
    assert check.result == result


def test_wire_anchor_pads_keep_a_solderable_ring(tmp_path):
    rules = get_profile("jlcpcb").get_design_rules(layers=6)
    pcb = PCB.load(str(_board(tmp_path, _via(0.45, 0.20))))
    result = clear_anchors(pcb, "A", design_rules=rules, dry_run=True)
    drill = anchor_drill_for_awg(result.wire_gauge_awg)
    assert result.anchor_pad_mm == pytest.approx(drill + 2 * PTH_FLOOR)


@pytest.mark.parametrize(
    ("layers", "oz", "via_floor"),
    [(2, 1.0, 0.15), (2, 2.0, 0.15), (4, 1.0, 0.10), (4, 2.0, 0.10)],
)
def test_two_and_four_layer_via_floors_are_unchanged(layers, oz, via_floor):
    rules = get_profile("jlcpcb").get_design_rules(layers=layers, copper_oz=oz)
    assert rules.min_annular_ring_mm == pytest.approx(via_floor)
