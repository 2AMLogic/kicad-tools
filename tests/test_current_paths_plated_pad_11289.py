"""An intermediate plated component hole can be the only layer transfer."""

from dataclasses import replace

import pytest

from kicad_tools.physics.ampacity import via_barrel_current_capacity
from kicad_tools.router.current_paths import CurrentPathSpec, PathEndpoint, resolve_current_path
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
