"""An intermediate plated component hole can be the only layer transfer."""

from dataclasses import replace

import pytest

from kicad_tools.physics.ampacity import via_barrel_current_capacity
from kicad_tools.router.current_paths import (
    BRANCH_CHECK_CONSERVATIVE,
    CurrentPathSpec,
    PathEndpoint,
    audit_current_paths,
    resolve_current_path,
)
from kicad_tools.schema.pcb import PCB
from kicad_tools.validate.rules.path_ampacity import PathAmpacityRule
from tests.test_current_paths import _add_pad_footprint
from tests.test_path_ampacity_check import _design_rules_2oz


def fixture(back="B.Cu"):
    pcb = PCB.create(layers=2)
    for ref, x in (("J1", 10), ("TP1", 40), ("J2", 70)):
        _add_pad_footprint(pcb, ref=ref, x=x, y=20, net="P")
    pcb.add_trace((10, 20), (40, 20), width=6, layer="F.Cu", net="P")
    pcb.add_trace((40, 20), (70, 20), width=6, layer=back, net="P")
    return pcb, CurrentPathSpec(
        name="power",
        net_name="P",
        source=PathEndpoint("J1", "1"),
        sink=PathEndpoint("J2", "1"),
        continuous_a=6.0,
    )


@pytest.mark.parametrize("reverse", [True, False])
def test_round_pad_barrel_is_a_series_change(reverse):
    pcb, spec = fixture()
    if reverse:
        spec = replace(spec, source=spec.sink, sink=spec.source)
    result = resolve_current_path(pcb, spec)
    assert result.ok
    (change,) = result.series_layer_changes
    assert change.plated_pad == "TP1.1"
    assert change.position == (40, 20)
    assert change.from_layer == ("B.Cu" if reverse else "F.Cu")
    assert change.drill == 0.5
    assert change.current_capacity_a() == pytest.approx(via_barrel_current_capacity(0.5))
    (finding,) = PathAmpacityRule([spec]).check(pcb, _design_rules_2oz())
    assert "plated pad TP1.1" in finding.message
    assert finding.actual_value == pytest.approx(change.current_capacity_a())


def test_same_face_or_endpoint_does_not_spend_a_barrel():
    pcb, spec = fixture("F.Cu")
    assert resolve_current_path(pcb, spec).series_layer_changes == ()
    assert not PathAmpacityRule([spec]).check(pcb, _design_rules_2oz()).violations


def test_slot_at_intermediate_transfer_requires_separate_capacity_evidence():
    pcb, spec = fixture()
    pcb.footprints[1].pads[0].drill_size = (0.50, 0.90)
    result = resolve_current_path(pcb, spec)
    assert result.status == "ambiguous"
    assert "TP1.1" in result.reason


def test_two_independent_intermediate_holes_keep_their_physical_locations():
    pcb = PCB.create(layers=2)
    for ref, x in (("J1", 10), ("W1", 30), ("W2", 50), ("J2", 70)):
        _add_pad_footprint(pcb, ref=ref, x=x, y=20, net="P")
    for x, face in ((10, "F.Cu"), (30, "B.Cu"), (50, "F.Cu")):
        pcb.add_trace((x, 20), (x + 20, 20), width=6, layer=face, net="P")
    _, spec = fixture()
    result = resolve_current_path(pcb, spec)
    assert [(c.plated_pad, c.position) for c in result.series_layer_changes] == [
        ("W1.1", (30, 20)),
        ("W2.1", (50, 20)),
    ]


def _parallel_feeder_kicad_pcb(*, incoming_order: tuple[str, str], out_layer: str) -> str:
    """Saved 2-layer KiCad PCB with identical records/UUIDs and selectable segment order."""
    footprints = "\n".join(
        f"""\t(footprint "TH:Pad" (layer "F.Cu") (at {x} 20)
\t\t(property "Reference" "{ref}" (at 0 -2 0) (layer "F.SilkS"))
\t\t(property "Value" "TP" (at 0 2 0) (layer "F.Fab"))
\t\t(pad "1" thru_hole circle (at 0 0) (size 1 1) (drill 0.5) (layers "*.Cu") (net 1 "P"))
\t)"""
        for ref, x in (("J1", 10), ("TP1", 40), ("J2", 70))
    )
    incoming_uuids = {
        "F.Cu": "11111111-1111-4111-8111-111111111111",
        "B.Cu": "22222222-2222-4222-8222-222222222222",
    }
    segments = [
        f'\t(segment (start 10 20) (end 40 20) (width 6) (layer "{layer}") (net 1) (uuid "{incoming_uuids[layer]}"))'
        for layer in incoming_order
    ]
    segments.append(
        f'\t(segment (start 40 20) (end 70 20) (width 6) (layer "{out_layer}") (net 1) (uuid "33333333-3333-4333-8333-333333333333"))'
    )
    return (
        '(kicad_pcb (version 20240108) (generator "test")\n'
        '\t(layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n'
        '\t(net 0 "")\n'
        '\t(net 1 "P")\n'
        f"{footprints}\n" + "\n".join(segments) + "\n)\n"
    )


@pytest.mark.parametrize("out_layer", ["F.Cu", "B.Cu"])
@pytest.mark.parametrize("reverse", [False, True])
def test_parallel_feeder_at_intermediate_pad_is_order_and_direction_invariant(
    tmp_path, out_layer, reverse
):
    """Reordering two parallel incoming segment records in a saved PCB must not
    flip whether the audit or path_ampacity claims a full-load series barrel."""
    first_path = tmp_path / "f_first.kicad_pcb"
    second_path = tmp_path / "b_first.kicad_pcb"
    first_path.write_text(
        _parallel_feeder_kicad_pcb(incoming_order=("F.Cu", "B.Cu"), out_layer=out_layer)
    )
    second_path.write_text(
        _parallel_feeder_kicad_pcb(incoming_order=("B.Cu", "F.Cu"), out_layer=out_layer)
    )

    _, spec = fixture()
    if reverse:
        spec = replace(spec, source=spec.sink, sink=spec.source)

    results = []
    findings = []
    for path in (first_path, second_path):
        loaded = PCB.load(path)
        (resolution,) = audit_current_paths(loaded, [spec]).resolutions
        results.append(resolution)
        drc = PathAmpacityRule([spec]).check(loaded, _design_rules_2oz())
        findings.append(
            sorted((v.severity, v.message, v.location, v.actual_value) for v in drc.violations)
        )

    assert results[0].status == results[1].status == "ambiguous"
    assert results[0].reason == results[1].reason
    assert "TP1.1" in results[0].reason
    assert results[0].layer_changes == results[1].layer_changes == ()
    assert results[0].series_layer_changes == results[1].series_layer_changes == ()
    assert findings[0] == findings[1]
    assert not any("changes layer" in message for _, message, _, _ in findings[0])


@pytest.mark.parametrize("in_order", [("F.Cu", "B.Cu"), ("B.Cu", "F.Cu")])
@pytest.mark.parametrize("out_order", [("F.Cu", "B.Cu"), ("B.Cu", "F.Cu")])
@pytest.mark.parametrize("reverse", [False, True])
def test_symmetric_parallel_pass_through_pad_spends_no_barrel(in_order, out_order, reverse):
    pcb = PCB.create(layers=2)
    for ref, x in (("J1", 10), ("TP1", 40), ("J2", 70)):
        _add_pad_footprint(pcb, ref=ref, x=x, y=20, net="P")
    for layer in in_order:
        pcb.add_trace((10, 20), (40, 20), width=6, layer=layer, net="P")
    for layer in out_order:
        pcb.add_trace((40, 20), (70, 20), width=6, layer=layer, net="P")
    _, spec = fixture()
    if reverse:
        spec = replace(spec, source=spec.sink, sink=spec.source)
    result = resolve_current_path(pcb, spec)
    assert result.ok
    assert result.layer_changes == ()
    assert result.series_layer_changes == ()


@pytest.mark.parametrize("in_order", [("F.Cu", "B.Cu"), ("B.Cu", "F.Cu")])
def test_width_swapped_parallel_pass_through_pad_reports_ambiguous(in_order):
    pcb = PCB.create(layers=2)
    for ref, x in (("J1", 10), ("TP1", 40), ("J2", 70)):
        _add_pad_footprint(pcb, ref=ref, x=x, y=20, net="P")
    in_widths = {"F.Cu": 6.0, "B.Cu": 2.0}
    out_widths = {"F.Cu": 2.0, "B.Cu": 6.0}
    for layer in in_order:
        pcb.add_trace((10, 20), (40, 20), width=in_widths[layer], layer=layer, net="P")
    for layer in ("F.Cu", "B.Cu"):
        pcb.add_trace((40, 20), (70, 20), width=out_widths[layer], layer=layer, net="P")
    _, spec = fixture()
    result = resolve_current_path(pcb, spec)
    assert result.status == "ambiguous"
    assert "TP1.1" in result.reason
    assert result.layer_changes == ()


def test_merged_same_layer_bars_changing_layer_through_pad_stay_series():
    pcb = PCB.create(layers=2)
    for ref, x in (("J1", 10), ("TP1", 40), ("J2", 70)):
        _add_pad_footprint(pcb, ref=ref, x=x, y=20, net="P")
    for start_x, layer in ((10, "F.Cu"), (40, "B.Cu")):
        pcb.add_trace((start_x, 20), (start_x + 30, 20), width=3, layer=layer, net="P")
        pcb.add_trace((start_x, 20), (start_x + 5, 21), width=3, layer=layer, net="P")
        pcb.add_trace((start_x + 5, 21), (start_x + 25, 21), width=3, layer=layer, net="P")
        pcb.add_trace((start_x + 25, 21), (start_x + 30, 20), width=3, layer=layer, net="P")
    _, spec = fixture()
    result = resolve_current_path(pcb, spec)
    assert result.ok
    (change,) = result.series_layer_changes
    assert change.plated_pad == "TP1.1"
    assert (change.from_layer, change.to_layer) == ("F.Cu", "B.Cu")


def test_conservative_branch_check_screens_pad_transfer_independent_of_order():
    _, base_spec = fixture()
    spec = replace(base_spec, branch_check=BRANCH_CHECK_CONSERVATIVE)
    outcomes = []
    for order in (("F.Cu", "B.Cu"), ("B.Cu", "F.Cu")):
        pcb = PCB.create(layers=2)
        for ref, x in (("J1", 10), ("TP1", 40), ("J2", 70)):
            _add_pad_footprint(pcb, ref=ref, x=x, y=20, net="P")
        for layer in order:
            pcb.add_trace((10, 20), (40, 20), width=6, layer=layer, net="P")
        pcb.add_trace((40, 20), (70, 20), width=6, layer="F.Cu", net="P")
        res = resolve_current_path(pcb, spec)
        drc = PathAmpacityRule([spec]).check(pcb, _design_rules_2oz())
        outcomes.append(
            (
                res.status,
                res.series_layer_changes,
                res.layer_change_directions,
                sorted((v.severity, v.message) for v in drc.violations if v.severity != "info"),
            )
        )
    assert outcomes[0] == outcomes[1]
    assert outcomes[0][0] == "resolved"
    (change,) = outcomes[0][1]
    assert change.plated_pad == "TP1.1"
    assert (change.from_layer, change.to_layer) == ("B.Cu", "F.Cu")
    assert outcomes[0][2] == (1,)


def test_operating_case_transfer_names_the_plated_pad_not_a_via():
    """Only the combined case fails; its message must name the pad carrier (#11289)."""
    from tests.test_path_ampacity_check import _case

    pcb, spec = fixture()
    first = replace(spec, name="A", continuous_a=1.5)
    second = replace(spec, name="B", continuous_a=1.5)
    rule = PathAmpacityRule(specs=[first, second], cases=[_case("both", ("A", 1.5), ("B", 1.5))])
    result = rule.check(pcb, _design_rules_2oz())
    transfers = [v for v in result.violations if v.message.startswith("Operating case")]
    assert transfers, [v.message for v in result.violations]
    for finding in transfers:
        assert "plated pad TP1.1" in finding.message
        assert "via(s)" not in finding.message
