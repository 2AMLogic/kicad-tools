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


@pytest.mark.parametrize("swap_units", [False, True], ids=["unit1_first", "unit2_first"])
def test_pull_resistor_reroutes_away_from_the_unit_that_owns_the_pin(sheet, swap_units):
    # INB now sits at (99.06, 55.88), left of its unit's center, and a wire blocks
    # the straight path down. Turning towards the center would land on shared pin 8.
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
    sch.add_wire((97.79, 57.15), (100.33, 57.15))
    sch.save()
    before = {(w.start, w.end) for w in sch.wires}

    args = [str(sheet), "--ref", "U1", "--pin", "5", "--direction", "down"]
    assert sch_add_pull_resistor.main([*args, "--value", "10k", "--offset", "7.62"]) == 0
    added = [w for w in Schematic.load(sheet).wires if (w.start, w.end) not in before]
    assert ((99.06, 55.88), (96.52, 55.88)) in {(w.start, w.end) for w in added}
    assert not any(w.contains_point((101.6, 55.88)) for w in added)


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
