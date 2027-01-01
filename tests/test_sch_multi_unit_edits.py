"""Editing commands must use pins from the units placed on the sheet (#12041)."""

from __future__ import annotations

import json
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
