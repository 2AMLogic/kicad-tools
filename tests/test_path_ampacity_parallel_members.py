"""Saved mixed-layer rails and controls for the DC sharing screen (Issue #10927)."""

import json
from dataclasses import replace

import pytest

from kicad_tools.cli.check_cmd import _print_violation, print_path_ampacity_screenings_stanza
from kicad_tools.drc.compat import drc_results_to_report
from kicad_tools.drc.report import parse_json_report
from kicad_tools.manufacturers import TraceWidthTolerance, get_profile
from kicad_tools.mcp.tools.analysis import _convert_violation
from kicad_tools.physics.stackup import stackup_copper_oz
from kicad_tools.router.current_paths import (
    CurrentPathSpec,
    PathEndpoint,
    TraceWidthToleranceOverrides,
)
from kicad_tools.schema.pcb import PCB
from kicad_tools.validate.rules.path_ampacity import PathAmpacityRule

LAYERS = ("F.Cu", "In1.Cu", "In2.Cu", "B.Cu")
SPEC = CurrentPathSpec(
    name="rail",
    net_name="P",
    source=PathEndpoint("J1", "1"),
    sink=PathEndpoint("J2", "1"),
    continuous_a=0.1,
    pulsed_a=30.0,
    pulse_duration_s=0.5,
    duty_cycle=0.2,
)


def _board(tmp_path, *, flare=False, extra="", layers=LAYERS):
    """Use 7.25 mm necks and 9.45 mm flares on each external layer in the second fixture."""
    declarations = (
        '(0 "F.Cu" signal) (4 "In1.Cu" power) (6 "In2.Cu" power) '
        '(2 "B.Cu" signal) (25 "Edge.Cuts" user)'
    )
    stackup, tracks = [], []
    for index, layer in enumerate(LAYERS):
        outer = layer in ("F.Cu", "B.Cu")
        thickness = 0.070 if outer else 0.061
        stackup.append(f'(layer "{layer}" (type "copper") (thickness {thickness}))')
        if index < 3:
            stackup.append(f'(layer "dielectric {index + 1}" (type "core") (thickness 0.45))')
        if layer not in layers:
            continue
        widths = [(10, 26.7, 2.55 if outer else 2.615)]
        if outer and flare:
            widths = [(10, 17.25, 2.615), (17.25, 26.7, 3.70)]
        for start, end, width in widths:
            tracks.append(
                f"(segment (start {start} 20) (end {end} 20) "
                f'(width {width}) (layer "{layer}") (net 1))'
            )
    pads = [
        f'(footprint "Test:Terminal" (layer "F.Cu") (at {x} 20) '
        f'(property "Reference" "{ref}" (at 0 2) (layer "F.SilkS")) '
        '(pad "1" thru_hole circle (at 0 0) (size 3 3) (drill 1) '
        '(layers "*.Cu" "*.Mask") (net 1 "P")))'
        for ref, x in (("J1", 10), ("J2", 26.7))
    ]
    path = tmp_path / "rail.kicad_pcb"
    path.write_text(
        "\n".join(
            [
                '(kicad_pcb (version 20241229) (generator "pcbnew") (general (thickness 1.6))',
                f"(layers {declarations}) (setup (stackup {' '.join(stackup)}))",
                '(net 0 "") (net 1 "P")',
                *pads,
                *tracks,
                extra,
                ")",
            ]
        )
    )
    return PCB.load(path)


def _check(pcb, spec=SPEC, *, manufacturer="jlcpcb", rules=None, **kwargs):
    rule = PathAmpacityRule([spec], manufacturer_id=manufacturer, **kwargs)
    if rules is None:
        rules = get_profile("jlcpcb").get_design_rules(4, 2)
        outer, inner = stackup_copper_oz(pcb)
        if outer and inner:
            rules = replace(rules, outer_copper_oz=outer, inner_copper_oz=inner)
    results = rule.check(pcb, rules)
    return rule.screenings[0], results


def test_pooled_pass_can_hide_a_hot_buried_member(tmp_path, capsys):
    record, results = _check(_board(tmp_path))
    (pooled,) = record["elements"]
    assert pooled["status"] == "pass"
    assert pooled["derated_capacity"] == pytest.approx(1.01600, abs=0.00001)
    assert record["status"] == "parallel_member_over_target"
    assert record["thermal_current_a"] == pytest.approx(13.416706)
    (estimate,) = record["parallel_thermal"]
    assert estimate["status"] == "over_target"
    inner = next(m for m in estimate["members"] if m["layer"] == "In1.Cu")
    assert inner["copper_thickness_mm"] == 0.061
    assert inner["nominal"]["estimated_rise_c"] == pytest.approx(7.50868, abs=0.0001)
    lower = inner["all_lower"]
    assert lower["current_fraction"] == pytest.approx(0.23595846)
    assert lower["current_a"] == pytest.approx(3.165785)
    assert lower["capacity_at_target_a"] == pytest.approx(3.054736)
    assert lower["estimated_rise_c"] == pytest.approx(10.845383)
    worst = inner["independent_worst"]
    assert worst["width_scale"] == pytest.approx(0.98257585)
    assert worst["estimated_rise_c"] == pytest.approx(10.946420)
    assert sum(m["nominal"]["current_a"] for m in estimate["members"]) == pytest.approx(13.416706)
    assert len(results.errors) == 1
    assert results.errors[0].actual_value == pytest.approx(10.946420)
    assert results.errors[0].to_dict()["value_unit"] == "°C"
    assert drc_results_to_report(results).violations[0].actual_value_mm is None
    assert _convert_violation(results.errors[0], 0).required_value_mm is None
    # Third mm-named sink: the kct-check JSON loader must not read °C as mm.
    payload = {"summary": {}, "manufacturer": "jlcpcb", "violations": [results.errors[0].to_dict()]}
    reloaded = parse_json_report(json.dumps(payload)).violations[0]
    assert reloaded.actual_value_mm is None
    assert reloaded.required_value_mm is None
    _print_violation(results.errors[0], verbose=True)
    print_path_ampacity_screenings_stanza([record])
    out = capsys.readouterr().out
    assert "Actual: 10.946 °C, Required: 10.000 °C" in out
    assert "equipotential" in out and "In1.Cu" in out and "10.95" in out


def test_passing_rms_does_not_hide_member_pulse_fusing(tmp_path):
    spec = replace(SPEC, pulsed_a=100.0, duty_cycle=0.001)
    record, results = _check(_board(tmp_path), spec)
    failed = [v for v in results.errors if "would fuse" in v.message]
    assert failed and record["parallel_thermal"][0]["status"] == "pass"
    assert record["status"] == "pulse_fusing_failure"
    assert len(record["pulse_fusing_failures"]) == len(failed)
    for failure in record["pulse_fusing_failures"]:
        assert failure["whole_path_peak_a"] == 100.0
        assert 0 < failure["fusing_limit_a"] < 100.0
        assert failure["parallel_member"]


def test_pulse_fusing_locations_follow_the_findings_frame(tmp_path, monkeypatch):
    from kicad_tools.validate.checker import DRCChecker

    monkeypatch.setattr(PCB, "board_origin", property(lambda self: (100.0, 200.0)))
    spec = replace(SPEC, pulsed_a=100.0, duty_cycle=0.001)
    checker = DRCChecker(_board(tmp_path), layers=len(LAYERS), current_path_specs=[spec])
    results = checker.check_path_ampacity()
    errors = [v for v in results.errors if "would fuse" in v.message]
    failures = checker.path_ampacity_screenings[0]["pulse_fusing_failures"]
    assert errors and len(failures) == len(errors)
    assert sorted(tuple(f["location"]) for f in failures) == sorted(
        tuple(e.location) for e in errors
    )


def test_segmented_flared_rails_lower_inner_member_rise(tmp_path):
    record, results = _check(_board(tmp_path, flare=True))
    assert not results.errors
    (estimate,) = record["parallel_thermal"]
    assert estimate["status"] == "pass"
    inner = next(m for m in estimate["members"] if m["layer"] == "In1.Cu")
    assert inner["independent_worst"]["estimated_rise_c"] == pytest.approx(8.59, abs=0.02)
    outer = next(m for m in estimate["members"] if m["layer"] == "F.Cu")
    resistance = 1000 / 5.8e7 * (7.25 / (2.615 * 0.070) + 9.45 / (3.70 * 0.070))
    assert outer["nominal"]["resistance_ohm"] == pytest.approx(resistance)
    assert outer["nominal"]["limiting_width_mm"] == 2.615
    assert outer["limiting_section"]["length_mm"] == pytest.approx(7.25)


def test_intermediate_via_is_indeterminate(tmp_path):
    via = '(via (at 18 20) (size 0.8) (drill 0.4) (layers "F.Cu" "B.Cu") (net 1))'
    record, _ = _check(_board(tmp_path, extra=via))
    assert record["parallel_thermal"]
    for estimate in record["parallel_thermal"]:
        assert estimate["status"] == "indeterminate" and estimate["members"] == []
        assert "via" in estimate["limitation"].lower()


def test_no_assumed_foil_or_upper_width(tmp_path):
    pcb = _board(tmp_path)
    record, _ = _check(pcb, manufacturer=None)
    (estimate,) = record["parallel_thermal"]
    assert estimate["members"][0]["independent_worst"] is None
    assert "upper" in estimate["limitation"].lower()
    pcb.setup.stackup.clear()
    record, _ = _check(pcb)
    (estimate,) = record["parallel_thermal"]
    assert estimate["status"] == "indeterminate" and estimate["members"] == []
    assert "thickness" in estimate["limitation"]


def test_three_layers_and_separate_pulse_fusing(tmp_path):
    pcb = _board(tmp_path, layers=("F.Cu", "In1.Cu", "B.Cu"))
    pulse = replace(SPEC, pulsed_a=300, duty_cycle=0.000001)
    record, results = _check(pcb, pulse)
    assert len(record["parallel_thermal"][0]["members"]) == 3
    with_model = sorted(v.message for v in results.errors if "would fuse" in v.message)
    outer, inner = stackup_copper_oz(pcb)
    rules = replace(
        get_profile("jlcpcb").get_design_rules(4, 2), outer_copper_oz=outer, inner_copper_oz=inner
    )
    pcb.setup.stackup.clear()
    _, without = _check(pcb, pulse, rules=rules)
    assert with_model and with_model == sorted(
        v.message for v in without.errors if "would fuse" in v.message
    )


def test_absolute_bounds_on_segmented_members_use_one_scale_per_layer(tmp_path):
    tolerance = TraceWidthTolerance(
        minus_mm=0.4,
        plus_mm=0.2,
        basis="order_confirmed",
        source="test order",
        retrieved="2026-11-29",
    )
    record, _ = _check(
        _board(tmp_path, flare=True),
        trace_width_tolerances=TraceWidthToleranceOverrides(default=tolerance),
    )
    (estimate,) = record["parallel_thermal"]
    outer = next(m for m in estimate["members"] if m["layer"] == "F.Cu")
    inner = next(m for m in estimate["members"] if m["layer"] == "In1.Cu")
    # The wider 3.70 mm segment limits both common scale factors. All-lower
    # retains the distinct absolute losses of the two physical sections.
    assert outer["width_scale_bounds"] == pytest.approx((1 - 0.4 / 3.7, 1 + 0.2 / 3.7))
    assert outer["all_lower"]["limiting_width_mm"] == pytest.approx(2.215)
    gd = {m["layer"]: 1 / m["nominal"]["resistance_ohm"] for m in estimate["members"]}

    def rise(f):
        g = gd["In1.Cu"] * f
        other = sum(
            gd[m["layer"]] * m["width_scale_bounds"][0]
            for m in estimate["members"]
            if m["layer"] != "In1.Cu"
        )
        current = record["thermal_current_a"] * g / (g + other)
        return (current / (0.024 * (2.615 * 0.061 * f / 0.0254**2) ** 0.725)) ** (1 / 0.44)

    lo, hi = inner["width_scale_bounds"]
    sampled = max(rise(lo + (hi - lo) * i / 1000) for i in range(1001))
    assert inner["independent_worst"]["estimated_rise_c"] == pytest.approx(sampled, rel=1e-6)


def test_unrelated_manufacturer_and_nominal_only_have_explicit_scope(tmp_path):
    board = _board(tmp_path)
    record, _ = _check(board, manufacturer="jlc")
    assert record["parallel_thermal"][0]["members"][0]["independent_worst"] is not None
    record, _ = _check(board, manufacturer="pcbway")
    assert "upper" in record["parallel_thermal"][0]["limitation"]
    record, results = _check(board, apply_trace_width_tolerance=False)
    estimate = record["parallel_thermal"][0]
    assert not results.errors and estimate["status"] == "pass"
    assert all(
        m["all_lower"] is None and m["independent_worst"] is None for m in estimate["members"]
    )


def test_same_layer_merged_copper_is_one_bar():
    from tests.test_path_ampacity_check import _same_layer_doubled_ampacity_pcb, _trunk_spec

    record, _ = _check(_same_layer_doubled_ampacity_pcb(3.5, 3.0), _trunk_spec(1))
    estimate = record["parallel_thermal"][0]
    assert estimate["status"] == "indeterminate" and estimate["members"] == []
    assert "same layer" in estimate["limitation"]


def test_offset_but_connected_layers_are_reported_as_indeterminate(tmp_path):
    board = _board(tmp_path)
    path = tmp_path / "rail.kicad_pcb"
    contents = path.read_text()
    original = '(segment (start 10 20) (end 26.7 20) (width 2.55) (layer "F.Cu") (net 1))'
    offset = [
        f'(segment (start {start}) (end {end}) (width 2.55) (layer "F.Cu") (net 1))'
        for start, end in (("10 20", "14 20.1"), ("14 20.1", "22 20.1"), ("22 20.1", "26.7 20"))
    ]
    assert original in contents and len(board.segments) == 4
    path.write_text(contents.replace(original, "\n".join(offset)))
    record, _ = _check(PCB.load(path))
    estimate = record["parallel_thermal"][0]
    assert estimate["status"] == "indeterminate" and estimate["members"] == []
    assert "coextensive" in estimate["limitation"]
