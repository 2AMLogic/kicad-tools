"""Schematic validation uses the netlist's connectivity (issue #12164).

``Schematic.validate_power_nets()`` built its own copy of the schematic's
connections. The copy ignored labels and joined a pin to any wire crossing it,
so it disagreed with ``extract_netlist()`` and with KiCad in both directions.
``Schematic.validate()`` shared the crossing rule. The layouts below were
checked against ``kicad-cli sch erc`` (10.0.8) and the labelled crossings
against KiCad 10.0.9 netlist export and ERC.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from kicad_tools.schematic.models import Schematic
from kicad_tools.schematic.models.elements import (
    GlobalLabel,
    HierarchicalLabel,
    Junction,
    Label,
    PowerSymbol,
    Wire,
)
from kicad_tools.schematic.models.pin import Pin
from kicad_tools.schematic.models.symbol import SymbolDef, SymbolInstance

ROOT = Path(__file__).resolve().parents[1]

RAIL = "+3.3V"


def _place(sch: Schematic, ref: str, x: float, y: float, pin_name: str, pin_type: str) -> None:
    """Place a one-pin part whose pin connects at ``(x, y)``."""
    pin = Pin(name=pin_name, number="1", x=0, y=0, angle=0, length=0, pin_type=pin_type)
    sym_def = SymbolDef(lib_id=f"test:{ref}", name=ref, raw_sexp="", pins=[pin])
    sch.symbols.append(
        SymbolInstance(symbol_def=sym_def, x=x, y=y, rotation=0, reference=ref, value=ref)
    )


def _rail(sch: Schematic, x: float, *ys: float) -> None:
    """Draw a vertical rail through ``ys`` with a power symbol at each end."""
    sch.wires.extend(Wire(x, a, x, b) for a, b in zip(ys, ys[1:], strict=False))
    for y in (ys[0], ys[-1]):
        ref = f"#PWR{len(sch.power_symbols) + 1:02d}"
        sch.power_symbols.append(PowerSymbol(f"power:{RAIL}", x, y, 0, ref))


def _output_at_rail(layout: str, pin_type: str = "power_out") -> Schematic:
    """Return U1 with its only pin at (100, 100) and a +3.3V rail nearby.

    ``layout`` is the one thing that varies: how the rail meets the pin.
    """
    sch = Schematic("Output at rail")
    _place(sch, "U1", 100, 100, "VO", pin_type)
    if layout == "crossing":
        _rail(sch, 100, 90, 110)
    elif layout == "junction":
        _rail(sch, 100, 90, 110)
        sch.junctions.append(Junction(100, 100))
    elif layout == "wire_ends":
        _rail(sch, 100, 90, 100, 110)
    elif layout == "label":
        sch.wires.append(Wire(100, 100, 110, 100))
        sch.labels.append(Label(RAIL, 110, 100))
        _rail(sch, 130, 90, 110)
    else:  # pragma: no cover - guards the parametrize lists below
        raise ValueError(layout)
    return sch


def _power_findings(sch: Schematic) -> list[tuple[str, str]]:
    return [(issue.net, issue.issue_type) for issue in sch.validate_power_nets()]


def _unconnected(sch: Schematic) -> list[dict]:
    return [issue for issue in sch.validate() if issue["type"].startswith("unconnected")]


@pytest.mark.parametrize("layout", ["junction", "wire_ends", "label"])
def test_connected_output_is_clean_in_the_netlist_and_both_validators(layout):
    """A junction, a wire end or a shared label each connect the output."""
    sch = _output_at_rail(layout)

    assert sch.get_net_for_pin("U1", "1") == RAIL
    assert _power_findings(sch) == []
    assert _unconnected(sch) == []


def test_wire_crossing_an_output_leaves_the_pin_and_rail_reported():
    """A wire passing over a pin without ending on it does not connect it."""
    sch = _output_at_rail("crossing")

    assert sch.get_net_for_pin("U1", "1") is None
    assert _power_findings(sch) == [(RAIL, "not_driven")]
    (finding,) = _unconnected(sch)
    assert finding["type"] == "unconnected_power_pin"
    assert finding["severity"] == "error"
    assert finding["location"] == (100, 100)
    assert "VO" in finding["message"] and "U1" in finding["message"]


def test_wire_crossing_a_signal_pin_is_an_unconnected_pin():
    sch = _output_at_rail("crossing", pin_type="input")

    (finding,) = _unconnected(sch)
    assert finding["type"] == "unconnected_pin"
    assert finding["severity"] == "error"


def _add_label(sch: Schematic, kind: type, name: str, x: float, y: float) -> None:
    labels = {
        Label: sch.labels,
        GlobalLabel: sch.global_labels,
        HierarchicalLabel: sch.hier_labels,
    }[kind]
    labels.append(kind(name, x, y))


@pytest.mark.parametrize("kind", [Label, GlobalLabel, HierarchicalLabel])
def test_matching_label_on_a_crossed_pin_connects_it(kind):
    """The label joins the pin to the rail by name; the crossing wire does not."""
    sch = _output_at_rail("crossing")
    _add_label(sch, kind, RAIL, 100, 100)

    assert sch.get_net_for_pin("U1", "1") == RAIL
    assert _power_findings(sch) == []
    assert _unconnected(sch) == []


def _input_with_remote_driver(layout: str, kind: type, name: str = "VREG") -> Schematic:
    """U1 sits under the rail, U2 drives a separate net and U3 loads the rail."""
    sch = _output_at_rail(layout, pin_type="power_in")
    _place(sch, "U2", 150, 100, "VO", "power_out")
    _place(sch, "U3", 100, 110, "VI", "power_in")
    sch.wires.append(Wire(150, 100, 140, 100))
    _add_label(sch, kind, name, 140, 100)
    return sch


@pytest.mark.parametrize("kind", [Label, GlobalLabel, HierarchicalLabel])
@pytest.mark.parametrize("layout", ["crossing", "junction"])
def test_label_on_input_does_not_supply_a_passing_rail_without_a_junction(kind, layout):
    sch = _input_with_remote_driver(layout, kind)
    _add_label(sch, kind, "VREG", 100, 100)

    assert _unconnected(sch) == []
    if layout == "crossing":
        assert sch.get_net_for_pin("U1", "1") == sch.get_net_for_pin("U2", "1") == "VREG"
        assert sch.get_net_for_pin("U3", "1") == RAIL
        assert _power_findings(sch) == [(RAIL, "not_driven")]
    else:
        assert sch.are_connected("U1", "1", "U2", "1")
        assert sch.are_connected("U1", "1", "U3", "1")
        assert _power_findings(sch) == []


@pytest.mark.parametrize("kind", [Label, GlobalLabel])
@pytest.mark.parametrize("wire_end", [100, 110], ids=["one_ends", "both_pass"])
def test_label_on_a_pin_still_joins_two_wires_at_the_crossing(kind, wire_end):
    """KiCad joins both wires through the label even with a pin there (#12196)."""
    sch = _output_at_rail("crossing", pin_type="power_in")
    sch.wires.append(Wire(90, 100, wire_end, 100))
    _place(sch, "U2", 90, 100, "VO", "power_out")
    _place(sch, "U3", 100, 110, "VI", "power_in")
    _add_label(sch, kind, "VREG", 100, 100)

    assert sch.are_connected("U1", "1", "U2", "1")
    assert sch.are_connected("U1", "1", "U3", "1")
    assert _power_findings(sch) == []
    assert _unconnected(sch) == []


@pytest.mark.parametrize("power", ["VCC", "PWR_FLAG"])
def test_label_on_a_power_symbol_does_not_join_a_passing_wire(power):
    sch = Schematic("Label on a power pin")
    _rail(sch, 100, 90, 110)
    _place(sch, "U1", 100, 110, "VI", "power_in")
    sch.power_symbols.append(PowerSymbol(f"power:{power}", 100, 100))
    _add_label(sch, GlobalLabel, "OTHER", 100, 100)

    assert sch.get_net_for_pin("U1", "1") == RAIL
    assert (RAIL, "not_driven") in _power_findings(sch)


@pytest.mark.parametrize("kind", [Label, GlobalLabel])
def test_label_used_nowhere_else_does_not_connect_a_crossed_pin(kind):
    """Two labels at one point are still one place, so the pin reaches nothing."""
    sch = _output_at_rail("crossing")
    _add_label(sch, kind, "OTHER", 100, 100)
    _add_label(sch, kind, "OTHER", 100, 100)

    assert sch.get_net_for_pin("U1", "1") == "OTHER"
    assert _power_findings(sch) == [(RAIL, "not_driven")]
    (finding,) = _unconnected(sch)
    assert finding["type"] == "unconnected_power_pin"
    assert finding["location"] == (100, 100)


def test_hierarchical_label_on_a_crossed_pin_connects_it_to_the_parent_sheet():
    sch = _output_at_rail("crossing")
    _add_label(sch, HierarchicalLabel, "OTHER", 100, 100)

    assert _unconnected(sch) == []


@pytest.mark.parametrize("kind", [Label, GlobalLabel])
def test_labels_placed_on_two_pins_connect_them_without_wires(kind):
    """Covers the pin findings only.

    ``validate()`` still reports each label as ``disconnected_label``: that
    separate check accepts a label only on a wire.
    """
    sch = Schematic("Labels on pins")
    for ref, x, pin_type in (("U1", 100, "power_out"), ("U2", 150, "power_in")):
        _place(sch, ref, x, 100, "VDD", pin_type)
        _add_label(sch, kind, "OTHER", x, 100)

    assert sch.get_net_for_pin("U1", "1") == sch.get_net_for_pin("U2", "1") == "OTHER"
    assert _unconnected(sch) == []


def test_label_naming_a_hidden_power_pin_connects_both_pins():
    """A hidden power input is a global net named after the pin."""
    sch = _output_at_rail("crossing")
    _add_label(sch, GlobalLabel, "VCC", 100, 100)
    assert len(_unconnected(sch)) == 1

    _place(sch, "U2", 150, 100, "VCC", "power_in")
    sch.symbols[-1].symbol_def.pins[0].hidden = True
    assert sch.are_connected("U1", "1", "U2", "1")
    assert _unconnected(sch) == []


@pytest.mark.parametrize("name", ["VREG", "OTHER"])
def test_hidden_input_under_a_rail_needs_a_matching_name(name):
    sch = _input_with_remote_driver("crossing", GlobalLabel, name)
    pin = sch.symbols[0].symbol_def.pins[0]
    pin.name, pin.hidden = "VREG", True
    sch.power_symbols.append(PowerSymbol("power:PWR_FLAG", 100, 90))

    assert sch.get_net_for_pin("U1", "1") == "VREG"
    assert sch.get_net_for_pin("U3", "1") == RAIL
    if name == "VREG":
        assert _unconnected(sch) == []
        assert _power_findings(sch) == []
    else:
        (finding,) = _unconnected(sch)
        assert finding["type"] == "unconnected_power_pin"
        assert finding["location"] == (100, 100)
        assert _power_findings(sch) == [("(unconnected)", "undriven_input")]


@pytest.mark.parametrize("name", ["", "~"])
def test_unnamed_hidden_power_pin_does_not_match_a_label(name):
    sch = _output_at_rail("crossing")
    _add_label(sch, GlobalLabel, name, 100, 100)
    _place(sch, "U2", 150, 100, name, "power_in")
    sch.symbols[-1].symbol_def.pins[0].hidden = True

    assert not sch.are_connected("U1", "1", "U2", "1")
    assert [f["location"] for f in _unconnected(sch)] == [(100, 100), (150, 100)]


@pytest.mark.parametrize("crossed", [True, False])
def test_touching_pins_of_two_symbols_connect_without_joining_the_wire(crossed):
    """Pins placed point to point connect; a wire over them stays separate."""
    sch = _output_at_rail("crossing")
    if not crossed:
        sch.wires.clear()
    _place(sch, "U2", 100, 100, "VI", "power_in")

    nets = [{str(pin) for pin in pins} for pins in sch.extract_netlist().values()]
    assert {"U1.1", "U2.1"} in nets
    assert sch.get_net_for_pin("U1", "1") != RAIL
    assert _power_findings(sch) == [(RAIL, "not_driven")]
    assert _unconnected(sch) == []


def test_separated_pins_under_a_crossing_wire_are_both_unconnected():
    sch = _output_at_rail("crossing")
    _place(sch, "U2", 102.54, 100, "VI", "power_in")

    assert [f["location"] for f in _unconnected(sch)] == [(100, 100), (102.54, 100)]


def test_pins_stacked_on_one_symbol_do_not_connect_each_other():
    """Stacked pins share a net but reach nothing outside the part."""
    sch = _output_at_rail("crossing")
    pins = sch.symbols[0].symbol_def.pins
    pins.append(Pin("VO", "2", x=0, y=0, angle=0, length=0, pin_type="power_out"))

    assert [f["location"] for f in _unconnected(sch)] == [(100, 100), (100, 100)]


def test_another_units_pin_does_not_touch_a_crossed_pin():
    """Only the placed unit's pins are at its position."""
    sch = _output_at_rail("crossing")
    _place(sch, "U2", 100, 100, "VI", "power_in")
    sch.symbols[-1].symbol_def.pins[0].unit = 2

    (finding,) = _unconnected(sch)
    assert "U1" in finding["message"]

    sch.symbols[-1].unit = 2
    assert _unconnected(sch) == []


def _labelled_supply_pin(sch: Schematic) -> None:
    """Place U2 with a power input fed by a +3.3V label partway along its wire."""
    _place(sch, "U2", 150, 100, "VDD", "power_in")
    sch.wires.append(Wire(150, 100, 130, 100))
    sch.labels.append(Label(RAIL, 140, 100))


def test_part_supplied_through_a_label_is_driven():
    """A regulator and a load that share only a net label are one power net."""
    sch = _output_at_rail("label")
    _labelled_supply_pin(sch)

    assert sch.get_net_for_pin("U2", "1") == RAIL
    assert _power_findings(sch) == []
    assert _unconnected(sch) == []


def test_label_does_not_hide_a_rail_with_no_driver():
    """A labelled supply still needs a power output somewhere on the net."""
    sch = Schematic("No driver")
    _labelled_supply_pin(sch)
    assert _power_findings(sch) == [("(unconnected)", "undriven_input")]

    _rail(sch, 170, 90, 110)
    assert _power_findings(sch) == [(RAIL, "not_driven")]


def test_committed_board_schematics_have_no_power_findings():
    """KiCad's ERC reports no power problem on these; neither may we."""
    listed = subprocess.check_output(
        ["git", "ls-files", "-z", "--", "boards/*.kicad_sch"], cwd=ROOT, text=True
    )
    paths = [name for name in listed.split("\0") if name]
    assert paths, "no committed board schematics found"

    findings = {
        name: found
        for name in paths
        if (found := _power_findings(Schematic.load(str(ROOT / name))))
    }
    assert findings == {}
