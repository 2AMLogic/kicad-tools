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
from kicad_tools.validate.checker import DRCChecker
from kicad_tools.validate.rules.path_ampacity import PathAmpacityRule
from kicad_tools.validate.rules.reinforcement_incomplete import WiredLeg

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


def _board(
    tmp_path,
    *,
    flare=False,
    extra="",
    layers=LAYERS,
    width=None,
    thickness=(0.070, 0.061),
):
    """Use 7.25 mm necks and 9.45 mm flares on each external layer in the second fixture.

    ``width`` gives every layer one track of that width instead of the default
    necks; ``thickness`` is the outer/inner copper foil thickness in mm.
    """
    declarations = (
        '(0 "F.Cu" signal) (4 "In1.Cu" power) (6 "In2.Cu" power) '
        '(2 "B.Cu" signal) (25 "Edge.Cuts" user)'
    )
    stackup, tracks = [], []
    for index, layer in enumerate(LAYERS):
        outer = layer in ("F.Cu", "B.Cu")
        foil = thickness[0] if outer else thickness[1]
        stackup.append(f'(layer "{layer}" (type "copper") (thickness {foil}))')
        if index < 3:
            stackup.append(f'(layer "dielectric {index + 1}" (type "core") (thickness 0.45))')
        if layer not in layers:
            continue
        widths = [(10, 26.7, width if width is not None else 2.55 if outer else 2.615)]
        if outer and flare and width is None:
            widths = [(10, 17.25, 2.615), (17.25, 26.7, 3.70)]
        for start, end, width_mm in widths:
            tracks.append(
                f"(segment (start {start} 20) (end {end} 20) "
                f'(width {width_mm}) (layer "{layer}") (net 1))'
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


#: The issue's bank: four coextensive 3.45 mm tracks, 2 oz faces on 0.5 oz inner layers.
BANK = {"width": 3.45, "thickness": (0.070, 0.0175)}
#: The Onderdonk limit of each 3.45 mm track at 0.5 s, at its 80 % finished width.
LIMITS = {"F.Cu": 78.888, "B.Cu": 78.888, "In1.Cu": 19.722, "In2.Cu": 19.722}


def _findings(record, case):
    return [f for f in record["pulse_fusing"]["findings"] if f["case"] == case]


@pytest.mark.parametrize(
    "peak, duty, failing, intact_status",
    [
        (30.0, 0.2, {"In1.Cu", "In2.Cu"}, "pass"),
        (300.0, 0.001, set(LAYERS), "fuse"),
    ],
)
def test_pulse_fusing_record_separates_the_two_current_splits(
    tmp_path, peak, duty, failing, intact_status
):
    record, results = _check(
        _board(tmp_path, **BANK), replace(SPEC, pulsed_a=peak, duty_cycle=duty)
    )
    fused = [v for v in results.errors if "would fuse" in v.message]
    assert {v.layer for v in fused} == failing
    assert record["elements"][0]["status"] == "pass"
    (estimate,) = record["parallel_thermal"]
    assert estimate["status"] == "pass"
    assert record["status"] == "pulse_fusing_failure"
    pulse = record["pulse_fusing"]
    assert (pulse["peak_a"], pulse["duration_s"], pulse["status"]) == (
        peak,
        0.5,
        "pulse_fusing_failure",
    )
    assert pulse["intact_division_limitation"] is None
    conservative = _findings(record, "conservative_single_remaining_layer")
    intact = _findings(record, "intact_division")
    # At 30 A the 2 oz faces survive the whole pulse and need no finding: a
    # member that passes undivided passes under any division.
    assert {f["layer"] for f in conservative} == {f["layer"] for f in intact} == failing
    for finding in conservative:
        assert finding["parallel_member"] and finding["status"] == "fuse"
        assert finding["evaluated_a"] == finding["current_fraction"] * peak == peak
        assert finding["fusing_limit_a"] == pytest.approx(LIMITS[finding["layer"]], abs=0.001)
        assert finding["pulse_duration_s"] == 0.5
    for finding in intact:
        assert finding["evaluated_a"] == pytest.approx(peak * finding["current_fraction"])
        assert finding["evaluated_a"] < peak
        assert finding["fusing_limit_a"] == pytest.approx(LIMITS[finding["layer"]], abs=0.001)
        assert finding["status"] == intact_status
    # The 2 oz faces draw four times a 0.5 oz inner share. The inner member's
    # largest modelled share is its independent worst case, the screen's own.
    inner = next(f for f in intact if f["layer"] == "In1.Cu")
    assert inner["current_fraction"] == pytest.approx(1.2 / 8.4)
    member = next(m for m in estimate["members"] if m["layer"] == "In1.Cu")
    assert inner["current_fraction"] == member[inner["share_case"]]["current_fraction"]
    if "F.Cu" in failing:
        assert next(f for f in intact if f["layer"] == "F.Cu")["current_fraction"] == pytest.approx(
            0.4
        )
    # Each conservative finding is the emitted error beside it.
    for violation in fused:
        (match,) = [f for f in conservative if f["layer"] == violation.layer]
        assert match["evaluated_a"] == violation.actual_value
        assert match["fusing_limit_a"] == violation.required_value
        assert match["location"] == list(violation.location)


def test_outer_layer_only_revision_passes_the_whole_pulse(tmp_path):
    record, results = _check(_board(tmp_path, layers=("F.Cu", "B.Cu"), **BANK))
    assert not results.errors
    assert record["status"] == "pass"
    pulse = record["pulse_fusing"]
    assert (pulse["peak_a"], pulse["duration_s"], pulse["status"]) == (30.0, 0.5, "pass")
    assert pulse["findings"] == []


@pytest.mark.parametrize(
    "check_kwargs, evidence",
    [({"manufacturer": "pcbway"}, "upper"), ({"manufacturer": None}, "upper")],
)
def test_unbounded_member_split_falls_back_to_the_conservative_case(
    tmp_path, check_kwargs, evidence
):
    record, _ = _check(_board(tmp_path, **BANK), **check_kwargs)
    assert record["parallel_thermal"][0]["status"] == "partial"
    assert record["status"] == "pulse_fusing_failure"
    pulse = record["pulse_fusing"]
    assert {f["layer"] for f in _findings(record, "conservative_single_remaining_layer")} == {
        "In1.Cu",
        "In2.Cu",
    }
    assert _findings(record, "intact_division") == []
    assert evidence in pulse["intact_division_limitation"].lower()
    assert pulse["intact_division_limitation"] == record["parallel_thermal"][0]["limitation"]


def test_unmodelled_terminal_contacts_fall_back_to_the_conservative_case(tmp_path):
    # The via splits the bank into two groups; neither has proved terminals.
    via = '(via (at 18 20) (size 0.8) (drill 0.4) (layers "F.Cu" "B.Cu") (net 1))'
    record, _ = _check(_board(tmp_path, extra=via, **BANK))
    estimates = record["parallel_thermal"]
    assert len(estimates) > 1
    assert all(estimate["status"] == "indeterminate" for estimate in estimates)
    assert record["status"] == "pulse_fusing_failure"
    pulse = record["pulse_fusing"]
    assert {f["layer"] for f in _findings(record, "conservative_single_remaining_layer")} == {
        "In1.Cu",
        "In2.Cu",
    }
    assert _findings(record, "intact_division") == []
    assert pulse["intact_division_limitation"] == estimates[0]["limitation"]
    assert "via" in pulse["intact_division_limitation"].lower()


def test_wired_net_fall_back_to_the_conservative_case(tmp_path):
    # The wire credit rescues the face it is soldered on; the inner layers
    # still fail at the whole pulse and their split is not bounded.
    leg = WiredLeg(net="P", layer="F.Cu", points=((10, 20), (26.7, 20)), width=3.45, gauge=24)
    record, _ = _check(_board(tmp_path, **BANK), wired_legs=[leg])
    (estimate,) = record["parallel_thermal"]
    assert estimate["status"] == "indeterminate"
    assert record["status"] == "pulse_fusing_failure"
    conservative = _findings(record, "conservative_single_remaining_layer")
    assert {f["layer"] for f in conservative} == {"In1.Cu", "In2.Cu"}
    assert _findings(record, "intact_division") == []
    assert "wire with unmodelled contacts" in record["pulse_fusing"]["intact_division_limitation"]


def test_pulse_fusing_record_is_printed_and_shifted_with_the_findings(
    tmp_path, capsys, monkeypatch
):
    monkeypatch.setattr(PCB, "board_origin", property(lambda self: (100.0, 200.0)))
    checker = DRCChecker(
        _board(tmp_path, **BANK),
        layers=4,
        copper_oz_outer=2.0,
        copper_oz_inner=0.5,
        current_path_specs=[SPEC],
    )
    results = checker.check_path_ampacity()
    (record,) = checker.path_ampacity_screenings
    fused = [v for v in results.errors if "would fuse" in v.message]
    assert len(fused) == 2 and record["status"] == "pulse_fusing_failure"
    conservative = _findings(record, "conservative_single_remaining_layer")
    assert sorted(tuple(f["location"]) for f in conservative) == sorted(v.location for v in fused)
    assert all(location[0] >= 100.0 for location in (f["location"] for f in conservative))
    print_path_ampacity_screenings_stanza([record])
    out = capsys.readouterr().out
    assert "pulse_fusing_failure" in out
    assert "Pulse fusing (30A for 0.5s): pulse_fusing_failure" in out
    assert out.count("conservative single-remaining-layer 30A") == 2
    assert out.count("intact division 4.286A (14.3%) against 19.72A limit -> pass") == 2
    assert "not modelled" in out


def test_unbounded_member_split_prints_its_missing_evidence(tmp_path, capsys):
    via = '(via (at 18 20) (size 0.8) (drill 0.4) (layers "F.Cu" "B.Cu") (net 1))'
    record, _ = _check(_board(tmp_path, extra=via, **BANK))
    print_path_ampacity_screenings_stanza([record])
    out = capsys.readouterr().out
    assert "intact division not bounded" in out and "via" in out
    assert ": intact division" not in out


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


@pytest.mark.parametrize(("track_end", "status"), [("26.7", "pass"), ("26.69999", "indeterminate")])
def test_rotated_terminal_centres(tmp_path, track_end, status):
    _board(tmp_path, flare=True)
    path = tmp_path / "rail.kicad_pcb"
    lines = path.read_text().splitlines()
    for i, line in enumerate(lines):
        if '"Reference" "J2"' in line:
            # 37.6 - 10.9 and the parsed coordinate 26.7 differ by one float step.
            lines[i] = line.replace("(at 26.7 20)", "(at 37.6 20 180)").replace(
                "(at 0 0)", "(at 10.9 0 180)"
            )
        elif "(segment " in line:
            lines[i] = line.replace("(end 26.7 20)", f"(end {track_end} 20)")
    path.write_text("\n".join(lines))
    record, _ = _check(PCB.load(path))
    assert record["parallel_thermal"][0]["status"] == status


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
