"""Editing commands must use pins from the units placed on the sheet (#12041)."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from kicad_tools.cli import (
    sch_add_no_connect,
    sch_add_pull_resistor,
    sch_disconnect,
    sch_move_component,
    sch_reconnect_pin,
    sch_remove_component,
)
from kicad_tools.operations.netlist import build_netlist_from_schematic
from kicad_tools.schema import Schematic

# U1A and U1B have outputs at the same local offset, wired to different nets.
# The third wire ends where pin 4 would be if unit 3 were placed at U1A.
MULTI_UNIT = """\
(kicad_sch (version 20231120) (generator "test")
  (uuid "00000000-0000-4000-8000-000000000001") (paper "A4")
  (lib_symbols
    (symbol "Test:Dual"
      (symbol "Dual_0_1"
        (pin passive line (at 0 -5.08 90) (length 2.54) (name "COMMON") (number "8")))
      (symbol "Dual_1_1"
        (pin output line (at 5.08 0 180) (length 2.54) (name "OUTA") (number "1"))
        (pin input line (at -5.08 0 0) (length 2.54) (name "INA") (number "2")))
      (symbol "Dual_2_1"
        (pin output line (at 5.08 0 180) (length 2.54) (name "OUTB") (number "7"))
        (pin input line (at -5.08 0 0) (length 2.54) (name "INB") (number "5")))
      (symbol "Dual_3_1"
        (pin power_in line (at 0 5.08 270) (length 2.54) (name "VCC") (number "4"))))
    (symbol "Device:R" (symbol "R_1_1"
      (pin passive line (at 0 3.81 270) (length 1.27) (name "~") (number "1"))
      (pin passive line (at 0 -3.81 90) (length 1.27) (name "~") (number "2"))))
    (symbol "power:GND" (symbol "GND_1_1"
      (pin power_in line (at 0 0 0) (length 0) (name "GND") (number "1")))))
  (symbol (lib_id "Test:Dual") (at 50.8 50.8 0) (unit 1)
    (uuid "00000000-0000-4000-8000-000000000002")
    (property "Reference" "U1" (at 50.8 48.26 0)))
  (symbol (lib_id "Test:Dual") (at 101.6 50.8 0) (unit 2)
    (uuid "00000000-0000-4000-8000-000000000003")
    (property "Reference" "U1" (at 101.6 48.26 0)))
  (wire (pts (xy 55.88 50.8) (xy 60.96 50.8)))
  (label "OUTA" (at 60.96 50.8 0))
  (wire (pts (xy 106.68 50.8) (xy 111.76 50.8)))
  (label "OUTB" (at 111.76 50.8 0))
  (wire (pts (xy 50.8 45.72) (xy 50.8 40.64))))
"""


@pytest.fixture
def sheet(tmp_path: Path) -> Path:
    path = tmp_path / "multi.kicad_sch"
    path.write_text(MULTI_UNIT)
    return path


def test_disconnect_removes_only_second_output(sheet):
    assert sch_disconnect.main([str(sheet), "--ref", "U1", "--pin", "7"]) == 0
    assert {w.start for w in Schematic.load(sheet).wires} == {(55.88, 50.8), (50.8, 45.72)}


def test_disconnect_rejects_unplaced_unit_without_touching_wire(sheet):
    assert sch_disconnect.main([str(sheet), "--ref", "U1", "--pin", "4"]) == 1
    assert sheet.read_text() == MULTI_UNIT


def test_reconnect_replaces_only_second_output(sheet):
    args = [str(sheet), "--ref", "U1", "--pin", "7", "--to-net", "NEW"]
    assert sch_reconnect_pin.main(args) == 0
    sch = Schematic.load(sheet)
    assert [label.text for label in sch.labels] == ["OUTA"]
    assert [(label.text, label.position) for label in sch.global_labels] == [
        ("NEW", (111.76, 50.8))
    ]


def test_pull_resistor_connects_to_second_input(sheet):
    args = [str(sheet), "--ref", "U1", "--pin", "5", "--direction", "down", "--value", "10k"]
    assert sch_add_pull_resistor.main(args) == 0
    assert (96.52, 50.8) in {w.start for w in Schematic.load(sheet).wires}


PULL_DOWN_INB = ["--ref", "U1", "--pin", "5", "--direction", "down", "--value", "10k"]
BOTH_ORDERS = pytest.mark.parametrize(
    "swap_units", [False, True], ids=["unit1_first", "unit2_first"]
)


def _block_straight_path_from_inb(sheet, swap_units, blocker_left_x, *extra_wires):
    """Move INB beside shared pin 8 and block its straight path down.

    INB lands at (99.06, 55.88), left of its unit's center, with pin 8 on the
    same row at (101.6, 55.88). The blocker runs from *blocker_left_x* to
    100.33 at y=57.15. Returns the wires on the saved sheet.
    """
    text = MULTI_UNIT.replace(
        '(at -5.08 0 0) (length 2.54) (name "INB")',
        '(at -2.54 -5.08 90) (length 2.54) (name "INB")',
    )
    if swap_units:
        start = text.index('  (symbol (lib_id "Test:Dual") (at 50.8')
        middle = text.index('  (symbol (lib_id "Test:Dual") (at 101.6')
        end = text.index("  (wire (pts (xy 55.88")
        text = text[:start] + text[middle:end] + text[start:middle] + text[end:]
    sheet.write_text(text)
    sch = Schematic.load(sheet)
    assert [sym.unit for sym in sch.symbols] == ([2, 1] if swap_units else [1, 2])
    sch.add_wire((blocker_left_x, 57.15), (100.33, 57.15))
    for wire_start, wire_end in extra_wires:
        sch.add_wire(wire_start, wire_end)
    sch.save()
    return {(w.start, w.end) for w in sch.wires}


def _net_of(sheet, pin):
    """Every pin, power symbols included, on the saved sheet's net that holds *pin*.

    kicad-cli 10.0.9 lists the same pins on the nets checked here.
    """
    netlist = build_netlist_from_schematic(sheet, include_symbol_pins=True)
    nets = [sorted(f"{node.reference}.{node.pin}" for node in net.nodes) for net in netlist.nets]
    (nodes,) = [net for net in nets if pin in net]
    return nodes


@BOTH_ORDERS
def test_pull_resistor_reroutes_away_from_the_unit_that_owns_the_pin(sheet, swap_units):
    # Turning towards the unit's center would land on shared pin 8.
    before = _block_straight_path_from_inb(sheet, swap_units, 97.79)

    assert sch_add_pull_resistor.main([str(sheet), *PULL_DOWN_INB, "--offset", "7.62"]) == 0
    added = [w for w in Schematic.load(sheet).wires if (w.start, w.end) not in before]
    assert ((99.06, 55.88), (96.52, 55.88)) in {(w.start, w.end) for w in added}
    assert not any(w.contains_point((101.6, 55.88)) for w in added)
    assert _net_of(sheet, "R1.1") == ["R1.1", "U1.5"]


@BOTH_ORDERS
def test_pull_resistor_reroute_does_not_bend_on_a_shared_pin(sheet, swap_units):
    # The longer blocker crosses the columns on the left out to 95.25. The
    # nearest column with a clear vertical leg is 101.6, where the bend would
    # sit on shared pin 8 and join it to the signal (#12070).
    before = _block_straight_path_from_inb(sheet, swap_units, 95.25)

    assert sch_add_pull_resistor.main([str(sheet), *PULL_DOWN_INB, "--offset", "7.62"]) == 0
    added = [w for w in Schematic.load(sheet).wires if (w.start, w.end) not in before]
    assert not any(w.contains_point((101.6, 55.88)) for w in added)
    assert _net_of(sheet, "R1.1") == ["R1.1", "U1.5"]


@BOTH_ORDERS
@pytest.mark.parametrize(
    "extra_wire",
    [
        ((92.71, 58.42), (105.41, 58.42)),  # crosses every candidate column
        ((92.71, 58.42), (95.25, 58.42)),  # the columns left open bend on or run across pin 8
    ],
    ids=["every_column_crossed", "open_columns_reach_pin_8"],
)
def test_pull_resistor_without_a_safe_route_leaves_the_sheet_unchanged(
    sheet, swap_units, extra_wire, capsys
):
    _block_straight_path_from_inb(sheet, swap_units, 95.25, extra_wire)
    before = sheet.read_bytes()

    assert sch_add_pull_resistor.main([str(sheet), *PULL_DOWN_INB, "--offset", "7.62"]) == 1
    assert "Cannot find a clear wire path" in capsys.readouterr().err
    assert sheet.read_bytes() == before


def test_pull_resistor_does_not_end_its_straight_wire_on_another_pin(sheet):
    # A ground symbol sits where the straight wire down from INA would end.
    ground = """\
  (symbol (lib_id "power:GND") (at 45.72 52.07 0) (unit 1)
    (uuid "00000000-0000-4000-8000-000000000004")
    (property "Reference" "#PWR01" (at 45.72 52.07 0))
    (property "Value" "GND" (at 45.72 52.07 0)))
"""
    sheet.write_text(MULTI_UNIT.replace("  (wire (pts", ground + "  (wire (pts", 1))

    args = [str(sheet), "--ref", "U1", "--pin", "2", "--direction", "down", "--value", "10k"]
    assert sch_add_pull_resistor.main(args) == 0
    assert _net_of(sheet, "R1.1") == ["R1.1", "U1.2"]


@pytest.fixture(params=[False, True], ids=["unit1_first", "unit2_first"])
def inb_sheet(sheet, request):
    """Place INB at (99.06, 55.88), on the same row as shared pin 8 at x=101.6."""
    swap_units = request.param
    text = MULTI_UNIT.replace(
        '(at -5.08 0 0) (length 2.54) (name "INB")',
        '(at -2.54 -5.08 90) (length 2.54) (name "INB")',
    )
    if swap_units:
        start = text.index('  (symbol (lib_id "Test:Dual") (at 50.8')
        middle = text.index('  (symbol (lib_id "Test:Dual") (at 101.6')
        end = text.index("  (wire (pts (xy 55.88")
        text = text[:start] + text[middle:end] + text[start:middle] + text[end:]
    sheet.write_text(text)
    sch = Schematic.load(sheet)
    assert [sym.unit for sym in sch.symbols] == ([2, 1] if swap_units else [1, 2])
    return sch


def _pull_down_inb(sheet, *options):
    args = [str(sheet), "--ref", "U1", "--pin", "5", "--direction", "down"]
    return sch_add_pull_resistor.main([*args, "--value", "10k", "--offset", "7.62", *options])


def _assert_inb_connectivity(sheet, signal_name=None):
    netlist = build_netlist_from_schematic(sheet, include_symbol_pins=True)
    signal = netlist.get_net_by_pin("U1", "5")
    assert signal is not None
    assert sorted((n.reference, n.pin) for n in signal.nodes) == [("R1", "1"), ("U1", "5")]
    if signal_name:
        assert signal.name == signal_name
    outb = netlist.get_net("OUTB")
    assert outb is not None
    assert [(n.reference, n.pin) for n in outb.nodes] == [("U1", "7")]


@pytest.mark.parametrize(
    ("blocked", "contact", "wire_start"),
    [
        pytest.param(False, (99.06, 59.69), (99.06, 64.77), id="straight_pin"),
        pytest.param(True, (96.52, 59.69), (96.52, 64.77), id="rerouted_pin"),
        pytest.param(True, (96.52, 58.42), (97.79, 58.42), id="vertical_leg"),
    ],
)
@pytest.mark.parametrize("wire", [False, True], ids=["label", "wire"])
def test_pull_resistor_routes_around_outb(sheet, inb_sheet, blocked, contact, wire_start, wire):
    if blocked:
        inb_sheet.add_wire((97.79, 57.15), (100.33, 57.15))
    if wire:
        inb_sheet.add_wire(wire_start, contact)
    inb_sheet.add_label("OUTB", wire_start if wire else contact)
    inb_sheet.save()

    assert _pull_down_inb(sheet) == 0
    _assert_inb_connectivity(sheet)


def test_pull_resistor_checks_where_offset_resistor_pins_land(sheet, inb_sheet):
    # Both resistor pins sit 1.27 mm right of the symbol origin, so the column at
    # x=97.79 puts pin 1 on the OUTB wire below the target.
    text = sheet.read_text()
    for pin in ("3.81 270", "-3.81 90"):
        assert text.count(f"(at 0 {pin})") == 1
        text = text.replace(f"(at 0 {pin})", f"(at 1.27 {pin})")
    sheet.write_text(text)
    sch = Schematic.load(sheet)
    sch.add_label("INPUT", (99.06, 55.88))
    sch.add_wire((100.33, 59.69), (105.41, 59.69))
    sch.add_label("INPUT", (105.41, 59.69))
    sch.add_wire((99.06, 64.77), (99.06, 59.69))
    sch.add_label("OUTB", (99.06, 64.77))
    sch.save()

    assert _pull_down_inb(sheet) == 0
    _assert_inb_connectivity(sheet, "INPUT")


def test_pull_resistor_refuses_when_every_power_contact_is_occupied(sheet, inb_sheet, capsys):
    # The signal path is clear at x=97.79, but the OUTB wire runs under the power
    # pin there and in every column further left.
    inb_sheet.add_label("INPUT", (99.06, 55.88))
    inb_sheet.add_wire((99.06, 59.69), (105.41, 59.69))
    inb_sheet.add_label("INPUT", (105.41, 59.69))
    inb_sheet.add_wire((93.98, 67.31), (97.79, 67.31))
    inb_sheet.add_label("OUTB", (93.98, 67.31))
    inb_sheet.save()
    before = sheet.read_bytes()

    assert _pull_down_inb(sheet, "--backup") == 1
    assert "Cannot find a clear wire path" in capsys.readouterr().err
    assert sheet.read_bytes() == before
    assert not list(sheet.parent.glob("*.backup-*"))


@pytest.mark.parametrize("blocked", [False, True], ids=["straight", "rerouted"])
@pytest.mark.parametrize("contact", ["label", "wire", "pin"])
def test_pull_resistor_moves_power_contact_off_other_nets(sheet, inb_sheet, blocked, contact):
    column = 99.06
    if blocked:
        # Block only the straight column, so the first detour is x=97.79.
        inb_sheet.add_label("OTHER", (99.06, 57.15))
        column = 97.79
    power_pin = (column, 67.31)
    if contact == "pin":
        inb_sheet.add_symbol("Device:R", "R9", "1k", "", position=(column, 71.12))
    elif contact == "wire":
        inb_sheet.add_wire((column, 72.39), power_pin)
        inb_sheet.add_label("OUTB", (column, 72.39))
    else:
        inb_sheet.add_label("OUTB", power_pin)
    inb_sheet.save()

    assert _pull_down_inb(sheet, "--reference", "R1") == 0
    netlist = build_netlist_from_schematic(sheet, include_symbol_pins=True)
    power = netlist.get_net_by_pin("R1", "2")
    assert power is not None
    assert {n.reference for n in power.nodes} == {"R1", "#PWR01"}
    signal = netlist.get_net_by_pin("U1", "5")
    assert signal is not None
    assert sorted((n.reference, n.pin) for n in signal.nodes) == [("R1", "1"), ("U1", "5")]


def test_pull_resistor_can_turn_right_when_the_left_bend_is_occupied(sheet, inb_sheet):
    # Block only the straight column, leaving room to turn before pin 8.
    inb_sheet.add_label("OUTB", (99.06, 57.15))
    inb_sheet.add_wire((97.79, 50.8), (97.79, 55.88))
    inb_sheet.add_label("OUTB", (97.79, 50.8))
    inb_sheet.save()

    assert _pull_down_inb(sheet) == 0
    _assert_inb_connectivity(sheet)


@pytest.mark.parametrize(
    ("add_label", "anchor", "wire_end"),
    [
        pytest.param(Schematic.add_label, (96.52, 50.8), (96.52, 55.88), id="wire_at_bend"),
        pytest.param(Schematic.add_label, (96.52, 55.88), None, id="local_at_bend"),
        pytest.param(Schematic.add_global_label, (96.52, 55.88), None, id="global_at_bend"),
        pytest.param(Schematic.add_hierarchical_label, (96.52, 55.88), None, id="hier_at_bend"),
        pytest.param(Schematic.add_label, (97.79, 55.88), None, id="horizontal_label"),
        pytest.param(Schematic.add_label, (97.79, 50.8), (97.79, 55.88), id="horizontal_wire"),
    ],
)
def test_pull_resistor_avoids_outb_along_first_leg_and_bend(
    sheet, inb_sheet, add_label, anchor, wire_end, capsys
):
    # The blocker rules out the three closest columns. Every further route to
    # the left touches OUTB, and routes to the right would touch shared pin 8.
    inb_sheet.add_wire((97.79, 57.15), (100.33, 57.15))
    if wire_end:
        inb_sheet.add_wire(anchor, wire_end)
    add_label(inb_sheet, "OUTB", anchor)
    inb_sheet.save()
    before = sheet.read_bytes()

    assert _pull_down_inb(sheet) == 1
    assert "Cannot find a clear wire path" in capsys.readouterr().err
    assert sheet.read_bytes() == before


def test_pull_resistor_only_open_column_has_wire_at_bend(sheet, inb_sheet, capsys):
    inb_sheet.add_wire((92.71, 57.15), (95.25, 57.15))
    inb_sheet.add_wire((97.79, 57.15), (105.41, 57.15))
    inb_sheet.add_wire((96.52, 50.8), (96.52, 55.88))
    inb_sheet.add_label("OUTB", (96.52, 50.8))
    inb_sheet.save()
    before = sheet.read_bytes()

    assert _pull_down_inb(sheet) == 1
    assert "Cannot find a clear wire path" in capsys.readouterr().err
    assert sheet.read_bytes() == before


@pytest.mark.parametrize("blocked", [False, True], ids=["straight", "rerouted"])
@pytest.mark.parametrize("wire", [False, True], ids=["label", "wire"])
def test_pull_resistor_keeps_input_at_target_pin(sheet, inb_sheet, blocked, wire):
    if blocked:
        inb_sheet.add_wire((97.79, 57.15), (100.33, 57.15))
    if wire:
        inb_sheet.add_wire((99.06, 50.8), (99.06, 55.88))
    inb_sheet.add_label("INPUT", (99.06, 50.8 if wire else 55.88))
    inb_sheet.save()

    assert _pull_down_inb(sheet) == 0
    _assert_inb_connectivity(sheet, "INPUT")


def test_force_keeps_straight_wire_despite_endpoint_label(sheet, inb_sheet):
    inb_sheet.add_label("OUTB", (99.06, 59.69))
    inb_sheet.save()
    assert _pull_down_inb(sheet, "--force") == 0
    assert ((99.06, 55.88), (99.06, 59.69)) in {
        (w.start, w.end) for w in Schematic.load(sheet).wires
    }


# KiCad 10.0.9 connects a sheet pin on its sheet's outline, not at a saved
# position off it, so the sheet is drawn with SP on its right edge.
SHEET_PIN = """\
  (sheet (at {left} {top}) (size 12.7 5.08) (uuid "00000000-0000-4000-8000-0000000000aa")
    (property "Sheetname" "sub" (at {left} {top} 0))
    (property "Sheetfile" "sub.kicad_sch" (at {left} {top} 0))
    (pin "SP" bidirectional (at {x} {y} 0) (uuid "00000000-0000-4000-8000-0000000000ab"))))
"""


def _add_sheet_pin(sheet, inb_sheet, pin, blocked=False):
    """Save *inb_sheet* with sheet pin SP at *pin* and return the saved bytes.

    *blocked* adds the wire that blocks the straight path down from INB.
    """
    if blocked:
        inb_sheet.add_wire((97.79, 57.15), (100.33, 57.15))
    inb_sheet.save()
    x, y = pin
    text = sheet.read_text().rstrip()
    assert text.endswith(")")
    sheet.write_text(
        text[:-1] + SHEET_PIN.format(left=round(x - 12.7, 2), top=round(y - 2.54, 2), x=x, y=y)
    )
    return sheet.read_bytes()


def _touches(sheet, point):
    """Whether a saved wire, a pin of new resistor R1 or the power symbol is on *point*."""
    sch = Schematic.load(sheet)
    ((x, y),) = [sym.position for sym in sch.symbols if sym.reference == "R1"]
    pins = [(x, y - 3.81), (x, y + 3.81)]
    pins += [sym.position for sym in sch.symbols if sym.lib_id == "power:GND"]
    return any(wire.contains_point(point) for wire in sch.wires) or any(
        math.dist(pin, point) < 0.1 for pin in pins
    )


@pytest.mark.parametrize(
    ("blocked", "pin"),
    [
        pytest.param(False, (99.06, 58.42), id="along_straight_wire"),
        pytest.param(False, (99.06, 59.69), id="straight_signal_pin"),
        pytest.param(True, (96.52, 59.69), id="rerouted_signal_pin"),
        pytest.param(False, (99.06, 67.31), id="straight_power_pin"),
        pytest.param(True, (96.52, 67.31), id="rerouted_power_pin"),
    ],
)
def test_pull_resistor_moves_off_a_sheet_pin(sheet, inb_sheet, blocked, pin):
    # Touching SP would join the child sheet's net to INB or to ground (#12130).
    _add_sheet_pin(sheet, inb_sheet, pin, blocked)

    assert _pull_down_inb(sheet) == 0
    assert not _touches(sheet, pin)


@pytest.mark.parametrize("pin", [(96.52, 55.88), (97.79, 55.88)], ids=["bend", "first_leg"])
def test_pull_resistor_refuses_when_every_route_touches_a_sheet_pin(sheet, inb_sheet, pin, capsys):
    # The blocker rules out the three closest columns. Every further route to
    # the left touches SP, and routes to the right would touch shared pin 8.
    before = _add_sheet_pin(sheet, inb_sheet, pin, blocked=True)

    assert _pull_down_inb(sheet, "--backup") == 1
    assert "Cannot find a clear wire path" in capsys.readouterr().err
    assert sheet.read_bytes() == before
    assert not list(sheet.parent.glob("*.backup-*"))


def test_pull_resistor_names_the_sheet_pin_on_its_straight_path(sheet, inb_sheet, capsys):
    # The wire crosses every candidate column, so the straight path is reported.
    inb_sheet.add_wire((92.71, 57.15), (105.41, 57.15))
    _add_sheet_pin(sheet, inb_sheet, (99.06, 58.42))

    assert _pull_down_inb(sheet) == 1
    assert "Wire path touches sheet pin 'SP' at (99.06,58.42)" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("blocked", "first_wire_end"),
    [
        pytest.param(False, (99.06, 59.69), id="straight"),
        pytest.param(True, (96.52, 55.88), id="rerouted"),
    ],
)
def test_pull_resistor_keeps_sheet_pin_at_target_pin(sheet, inb_sheet, blocked, first_wire_end):
    # SP already shares INB's net, so the new wire may start on it.
    _add_sheet_pin(sheet, inb_sheet, (99.06, 55.88), blocked)

    assert _pull_down_inb(sheet) == 0
    wires = {(w.start, w.end) for w in Schematic.load(sheet).wires}
    assert ((99.06, 55.88), first_wire_end) in wires


def test_force_keeps_straight_wire_despite_sheet_pin(sheet, inb_sheet):
    _add_sheet_pin(sheet, inb_sheet, (99.06, 59.69))

    assert _pull_down_inb(sheet, "--force") == 0
    assert ((99.06, 55.88), (99.06, 59.69)) in {
        (w.start, w.end) for w in Schematic.load(sheet).wires
    }


def test_explicit_no_connect_marks_second_input(sheet):
    assert sch_add_no_connect.main([str(sheet), "--ref", "U1", "--pin", "5"]) == 0
    assert [nc.position for nc in Schematic.load(sheet).no_connects] == [(96.52, 50.8)]


def test_auto_no_connect_marks_only_open_inputs_and_shared_pins(sheet):
    assert sch_add_no_connect.main([str(sheet), "--auto"]) == 0
    assert sorted(nc.position for nc in Schematic.load(sheet).no_connects) == [
        (45.72, 50.8),
        (50.8, 55.88),
        (96.52, 50.8),
        (101.6, 55.88),
    ]


def test_move_adjusts_only_first_unit_wire(sheet, capsys):
    args = [str(sheet), "--ref", "U1", "--to", "38.1", "50.8", "--format", "json"]
    assert sch_move_component.main([*args, "--dry-run"]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["pins"] == 3
    assert preview["wires_to_adjust"] == 1
    assert sch_move_component.main(args) == 0
    assert {w.start for w in Schematic.load(sheet).wires} == {
        (43.18, 50.8),
        (106.68, 50.8),
        (50.8, 45.72),
    }


def test_remove_preserves_unrelated_wire_and_second_unit(sheet, capsys):
    args = [str(sheet), "--ref", "U1", "--format", "json"]
    assert sch_remove_component.main([*args, "--dry-run"]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["pins"] == 3
    assert preview["wires_connected"] == 1
    assert preview["wires_exclusive"] == 0
    assert sch_remove_component.main(args) == 0
    sch = Schematic.load(sheet)
    assert [sym.unit for sym in sch.symbols] == [2]
    assert {w.start for w in sch.wires} == {(55.88, 50.8), (106.68, 50.8), (50.8, 45.72)}


def test_remove_preserves_wire_shared_with_another_unit_of_the_same_reference(sheet):
    sch = Schematic.load(sheet)
    sch.add_wire((50.8, 55.88), (101.6, 55.88))
    sch.save()
    assert sch_remove_component.main([str(sheet), "--ref", "U1"]) == 0
    assert (50.8, 55.88) in {w.start for w in Schematic.load(sheet).wires}


def test_remove_pinless_unit_preserves_wires_through_its_origin(sheet, capsys):
    # U1A has only graphics. U1B's output wire bends at U1A's origin.
    text = MULTI_UNIT
    for pin in (
        '(pin passive line (at 0 -5.08 90) (length 2.54) (name "COMMON") (number "8"))',
        '(pin output line (at 5.08 0 180) (length 2.54) (name "OUTA") (number "1"))',
        '(pin input line (at -5.08 0 0) (length 2.54) (name "INA") (number "2"))',
    ):
        assert pin in text
        text = text.replace(pin, "")
    text = (
        text[: text.index("  (wire (pts")]
        + """\
  (wire (pts (xy 106.68 50.8) (xy 106.68 40.64)))
  (wire (pts (xy 106.68 40.64) (xy 50.8 40.64)))
  (wire (pts (xy 50.8 40.64) (xy 50.8 50.8)))
  (wire (pts (xy 50.8 50.8) (xy 25.4 50.8)))
  (label "OUTB" (at 25.4 50.8 0)))
"""
    )
    sheet.write_text(text)
    before = [(w.start, w.end) for w in Schematic.load(sheet).wires]
    assert len(before) == 4

    args = [str(sheet), "--ref", "U1", "--format", "json"]
    assert sch_remove_component.main([*args, "--dry-run"]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["pins"] == 0
    assert preview["wires_connected"] == 0
    assert preview["wires_exclusive"] == 0
    assert sch_remove_component.main(args) == 0
    sch = Schematic.load(sheet)
    assert [sym.unit for sym in sch.symbols] == [2]
    assert [(w.start, w.end) for w in sch.wires] == before
