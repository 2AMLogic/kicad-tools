"""Tests for ``kct sch add-headers`` (issue #11933).

Covers local, global and power-symbol nets, dry run, error cases that must
leave the input byte-identical, hierarchical sub-sheets, re-run behaviour,
the follow-up ``kct pcb sync-netlist`` step, and a black-box check against
kicad-cli's own netlister when it is installed.

The fixtures give unit sub-symbols their short name (``R_0_1``) and carry
``(power)`` on every power definition, so kicad-cli loads each file as-is.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from kicad_tools.cli.parser import create_parser
from kicad_tools.cli.sch_add_headers import (
    DEFAULT_FOOTPRINT,
    HEADER_LIB_ID,
)
from kicad_tools.cli.sch_add_headers import (
    main as add_headers_main,
)
from kicad_tools.operations.netlist import Netlist, build_netlist_from_schematic
from kicad_tools.schema import Schematic
from kicad_tools.sexp.power import has_power_flag

ROOT_UUID = "00000000-0000-0000-0000-0000000000a1"
SUB_SHEET_UUID = "00000000-0000-0000-0000-0000000000b1"
SUB_UUID = "00000000-0000-0000-0000-0000000000c1"

_LIB_R = """\
    (symbol "Device:R"
      (property "Reference" "R" (at 0 0 0) (effects (font (size 1.27 1.27))))
      (property "Value" "R" (at 0 0 0) (effects (font (size 1.27 1.27))))
      (property "Footprint" "" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
      (property "Datasheet" "" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
      (symbol "R_0_1"
        (rectangle (start -1.016 -2.54) (end 1.016 2.54) (stroke (width 0.254)) (fill (type none)))
      )
      (symbol "R_1_1"
        (pin passive line (at 0 3.81 270) (length 1.27) (name "~" (effects (font (size 1.27 1.27)))) (number "1" (effects (font (size 1.27 1.27)))))
        (pin passive line (at 0 -3.81 90) (length 1.27) (name "~" (effects (font (size 1.27 1.27)))) (number "2" (effects (font (size 1.27 1.27)))))
      )
    )
"""

_LIB_C = """\
    (symbol "Device:C"
      (property "Reference" "C" (at 0 0 0) (effects (font (size 1.27 1.27))))
      (property "Value" "C" (at 0 0 0) (effects (font (size 1.27 1.27))))
      (property "Footprint" "" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
      (property "Datasheet" "" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
      (symbol "C_0_1"
        (polyline (pts (xy -2.032 -0.762) (xy 2.032 -0.762)) (stroke (width 0.508)) (fill (type none)))
        (polyline (pts (xy -2.032 0.762) (xy 2.032 0.762)) (stroke (width 0.508)) (fill (type none)))
      )
      (symbol "C_1_1"
        (pin passive line (at 0 3.81 270) (length 2.794) (name "~" (effects (font (size 1.27 1.27)))) (number "1" (effects (font (size 1.27 1.27)))))
        (pin passive line (at 0 -3.81 90) (length 2.794) (name "~" (effects (font (size 1.27 1.27)))) (number "2" (effects (font (size 1.27 1.27)))))
      )
    )
"""

_LIB_IC = """\
    (symbol "test:IC"
      (property "Reference" "U" (at 0 0 0) (effects (font (size 1.27 1.27))))
      (property "Value" "IC" (at 0 0 0) (effects (font (size 1.27 1.27))))
      (property "Footprint" "" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
      (property "Datasheet" "" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
      (symbol "IC_1_1"
        (pin input line (at -5.08 0 180) (length 1.27) (name "IN" (effects (font (size 1.27 1.27)))) (number "1" (effects (font (size 1.27 1.27)))))
        (pin power_in line (at 0 -5.08 270) (length 1.27) (name "VDD" (effects (font (size 1.27 1.27)))) (number "4" (effects (font (size 1.27 1.27)))))
        (pin power_in line (at 0 5.08 90) (length 1.27) (name "GND" (effects (font (size 1.27 1.27)))) (number "8" (effects (font (size 1.27 1.27)))))
      )
    )
"""


def _power_lib(name: str) -> str:
    return f"""\
    (symbol "power:{name}"
      (power)
      (pin_numbers hide)
      (pin_names (offset 0) hide)
      (property "Reference" "#PWR" (at 0 0 0) (effects (font (size 1.27 1.27))))
      (property "Value" "{name}" (at 0 0 0) (effects (font (size 1.27 1.27))))
      (property "Footprint" "" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
      (property "Datasheet" "" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
      (symbol "{name}_0_1"
        (polyline (pts (xy 0 0) (xy 0 -1.27)) (stroke (width 0) (type default)) (fill (type none)))
      )
      (symbol "{name}_1_1"
        (pin power_in line (at 0 0 0) (length 0) (name "{name}" (effects (font (size 1.27 1.27)))) (number "1" (effects (font (size 1.27 1.27)))))
      )
    )
"""


def _two_pin(
    ref: str, lib: str, value: str, footprint: str, uid: str, x: float, y: float, sheet: str
) -> str:
    return f"""\
  (symbol (lib_id "{lib}") (at {x} {y} 0) (unit 1)
    (in_bom yes) (on_board yes)
    (uuid "{uid}")
    (property "Reference" "{ref}" (at {x} {y - 5} 0) (effects (font (size 1.27 1.27))))
    (property "Value" "{value}" (at {x} {y - 3} 0) (effects (font (size 1.27 1.27))))
    (property "Footprint" "{footprint}" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
    (pin "1" (uuid "{uid}-p1"))
    (pin "2" (uuid "{uid}-p2"))
    (instances (project "test" (path "/{sheet}" (reference "{ref}") (unit 1))))
  )
"""


def _power(lib: str, ref: str, uid: str, x: float, y: float, sheet: str = ROOT_UUID) -> str:
    return f"""\
  (symbol (lib_id "power:{lib}") (at {x} {y} 0) (unit 1)
    (in_bom yes) (on_board yes)
    (uuid "{uid}")
    (property "Reference" "{ref}" (at {x} {y + 5} 0) (effects (font (size 1.27 1.27)) (hide yes)))
    (property "Value" "{lib}" (at {x} {y + 6} 0) (effects (font (size 1.27 1.27))))
    (pin "1" (uuid "{uid}-p1"))
    (instances (project "test" (path "/{sheet}" (reference "{ref}") (unit 1))))
  )
"""


def _wire(x1: float, y1: float, x2: float, y2: float, uid: str) -> str:
    return (
        f"  (wire (pts (xy {x1} {y1}) (xy {x2} {y2}))"
        f' (stroke (width 0) (type default)) (uuid "{uid}"))\n'
    )


def _label(text: str, x: float, y: float, uid: str) -> str:
    return (
        f'  (label "{text}" (at {x} {y} 0)'
        f' (effects (font (size 1.27 1.27)) (justify left bottom)) (uuid "{uid}"))\n'
    )


def _wrap(uuid: str, body: str) -> str:
    return (
        "(kicad_sch\n"
        "  (version 20231120)\n"
        '  (generator "test")\n'
        '  (generator_version "8.0")\n'
        f'  (uuid "{uuid}")\n'
        '  (paper "A4")\n'
        f"{body})\n"
    )


R_FP = "Resistor_SMD:R_0402_1005Metric"
C_FP = "Capacitor_SMD:C_0402_1005Metric"


def _write_flat(tmp_path: Path) -> Path:
    """U1 (IN / VDD / GND), R1 across SIG_A and GND, an unconnected C1, R5 on AGND.

    SIG_A is a local label, SIG_B a global label, VCC and GND power symbols
    and AGND a second local label.
    """
    body = (
        "  (lib_symbols\n"
        f"{_LIB_R}{_LIB_C}{_LIB_IC}{_power_lib('GND')}{_power_lib('VCC')}"
        "  )\n"
        f"""\
  (symbol (lib_id "test:IC") (at 100 80 0) (unit 1)
    (in_bom yes) (on_board yes)
    (uuid "00000000-0000-0000-0000-0000000000d1")
    (property "Reference" "U1" (at 100 75 0) (effects (font (size 1.27 1.27))))
    (property "Value" "IC" (at 100 77 0) (effects (font (size 1.27 1.27))))
    (property "Footprint" "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
    (pin "4" (uuid "u1-p4"))
    (pin "1" (uuid "u1-p1"))
    (pin "8" (uuid "u1-p8"))
    (instances (project "test" (path "/{ROOT_UUID}" (reference "U1") (unit 1))))
  )
"""
        + _two_pin(
            "R1", "Device:R", "10k", R_FP, "00000000-0000-0000-0000-0000000000d2", 80, 80, ROOT_UUID
        )
        + _two_pin(
            "C1",
            "Device:C",
            "100nF",
            C_FP,
            "00000000-0000-0000-0000-0000000000d3",
            60,
            80,
            ROOT_UUID,
        )
        + _two_pin(
            "R5", "Device:R", "0R", R_FP, "00000000-0000-0000-0000-0000000000d6", 120, 80, ROOT_UUID
        )
        + _power("GND", "#PWR01", "00000000-0000-0000-0000-0000000000d4", 80, 90)
        + _power("VCC", "#PWR02", "00000000-0000-0000-0000-0000000000d5", 100, 90)
        + _power("GND", "#PWR03", "00000000-0000-0000-0000-0000000000d7", 120, 90)
        + _wire(94.92, 80, 80, 80, "w-a1")
        + _wire(80, 80, 80, 76.19, "w-a2")
        + _wire(80, 83.81, 80, 90, "w-g1")
        + _wire(100, 74.92, 100, 70, "w-b")
        + _wire(100, 85.08, 100, 90, "w-v")
        + _wire(120, 76.19, 120, 70, "w-agnd")
        + _wire(120, 83.81, 120, 90, "w-r5g")
        + _label("SIG_A", 88, 80, "l-sig-a")
        + _label("AGND", 120, 70, "l-agnd")
        + '  (global_label "SIG_B" (shape output) (at 100 70 0)'
        ' (effects (font (size 1.27 1.27)) (justify left)) (uuid "gl-sig-b"))\n'
        '  (sheet_instances (path "/" (page "1")))\n'
    )
    path = tmp_path / "flat.kicad_sch"
    path.write_text(_wrap(ROOT_UUID, body))
    return path


def _write_hierarchical(tmp_path: Path) -> Path:
    """Root with R1 (ROOT_SIG), R3 (DUP) and sheet ``Sub``; Sub has R2 (SUB_SIG), R4 (DUP)."""

    def sheet_body(
        first_ref: str, first_value: str, second_ref: str, uid: str, sheet: str, first_label: str
    ) -> str:
        return (
            "  (lib_symbols\n"
            f"{_LIB_R}{_power_lib('GND')}"
            "  )\n"
            + _two_pin(first_ref, "Device:R", first_value, R_FP, f"{uid}1", 80, 80, sheet)
            + _two_pin(second_ref, "Device:R", first_value, R_FP, f"{uid}2", 60, 80, sheet)
            + _power("GND", "#PWR01", f"{uid}3", 80, 90, sheet)
            + _power("GND", "#PWR02", f"{uid}4", 60, 90, sheet)
            + _wire(80, 76.19, 80, 70, f"{uid}w1")
            + _wire(80, 83.81, 80, 90, f"{uid}w2")
            + _wire(60, 76.19, 60, 70, f"{uid}w3")
            + _wire(60, 83.81, 60, 90, f"{uid}w4")
            + _label(first_label, 80, 70, f"{uid}l1")
            + _label("DUP", 60, 70, f"{uid}l2")
        )

    root_body = (
        sheet_body("R1", "10k", "R3", "00000000-0000-0000-0000-0000000000e", ROOT_UUID, "ROOT_SIG")
        + f"""\
  (sheet
    (at 150 30) (size 40 30)
    (stroke (width 0.1524) (type solid))
    (fill (color 255 255 194 1.0))
    (uuid "{SUB_SHEET_UUID}")
    (property "Sheetname" "Sub" (at 150 29 0) (effects (font (size 1.27 1.27)) (justify left bottom)))
    (property "Sheetfile" "sub.kicad_sch" (at 150 61 0) (effects (font (size 1.27 1.27)) (justify left top) hide))
  )
  (sheet_instances (path "/" (page "1")))
"""
    )
    sub_body = (
        sheet_body("R2", "4.7k", "R4", "00000000-0000-0000-0000-0000000000f", SUB_UUID, "SUB_SIG")
        + '  (sheet_instances (path "/" (page "2")))\n'
    )
    root = tmp_path / "hier.kicad_sch"
    root.write_text(_wrap(ROOT_UUID, root_body))
    (tmp_path / "sub.kicad_sch").write_text(_wrap(SUB_UUID, sub_body))
    return root


def _write_hier_label(tmp_path: Path) -> Path:
    """Root R1.1 reaches Sub R2.1 through hierarchical label HSIG.

    The root also carries a VCC power symbol, while Sub has an unrelated
    local label VCC of its own.
    """
    libs = f"  (lib_symbols\n{_LIB_R}{_power_lib('GND')}{_power_lib('VCC')}  )\n"
    root_body = (
        libs
        + _two_pin(
            "R1", "Device:R", "10k", R_FP, "00000000-0000-0000-0000-0000000000a1", 80, 80, ROOT_UUID
        )
        + _two_pin(
            "R3", "Device:R", "10k", R_FP, "00000000-0000-0000-0000-0000000000a2", 60, 80, ROOT_UUID
        )
        + _power("GND", "#PWR01", "00000000-0000-0000-0000-0000000000a3", 80, 90)
        + _power("VCC", "#PWR02", "00000000-0000-0000-0000-0000000000a4", 60, 90)
        + _wire(80, 76.19, 80, 70, "rw1")
        + _wire(80, 70, 80, 50, "rw2")
        + _wire(80, 50, 150, 50, "rw3")
        + _wire(80, 83.81, 80, 90, "rw4")
        + _wire(60, 76.19, 60, 70, "rw5")
        + _wire(60, 83.81, 60, 90, "rw6")
        + _label("ROOT_SIG", 60, 70, "rl1")
        + f"""\
  (sheet
    (at 150 30) (size 40 30)
    (stroke (width 0.1524) (type solid))
    (fill (color 255 255 194 1.0))
    (uuid "{SUB_SHEET_UUID}")
    (property "Sheetname" "Sub" (at 150 29 0) (effects (font (size 1.27 1.27)) (justify left bottom)))
    (property "Sheetfile" "sub.kicad_sch" (at 150 61 0) (effects (font (size 1.27 1.27)) (justify left top) hide))
    (pin "HSIG" input (at 150 50 180) (effects (font (size 1.27 1.27)) (justify left)) (uuid "sheet-pin-hsig"))
  )
  (sheet_instances (path "/" (page "1")))
"""
    )
    sub_body = (
        libs
        + _two_pin(
            "R2", "Device:R", "4.7k", R_FP, "00000000-0000-0000-0000-0000000000b1", 80, 80, SUB_UUID
        )
        + _two_pin(
            "R4", "Device:R", "4.7k", R_FP, "00000000-0000-0000-0000-0000000000b2", 60, 80, SUB_UUID
        )
        + _power("GND", "#PWR01", "00000000-0000-0000-0000-0000000000b3", 80, 90, SUB_UUID)
        + _power("GND", "#PWR02", "00000000-0000-0000-0000-0000000000b4", 60, 90, SUB_UUID)
        + _wire(80, 76.19, 80, 70, "sw1")
        + _wire(80, 83.81, 80, 90, "sw2")
        + _wire(60, 76.19, 60, 70, "sw3")
        + _wire(60, 83.81, 60, 90, "sw4")
        + _label("VCC", 60, 70, "sl1")
        + '  (hierarchical_label "HSIG" (shape input) (at 80 70 180)'
        ' (effects (font (size 1.27 1.27)) (justify right)) (uuid "hl-hsig"))\n'
        + '  (sheet_instances (path "/" (page "2")))\n'
    )
    root = tmp_path / "hierlbl.kicad_sch"
    root.write_text(_wrap(ROOT_UUID, root_body))
    (tmp_path / "sub.kicad_sch").write_text(_wrap(SUB_UUID, sub_body))
    return root


def _add_legacy_chip(path: Path) -> None:
    """Add U2, whose VDD / VSS power-in pins are hidden (no power symbols)."""
    legacy_lib = """\
    (symbol "test:LEGACY"
      (property "Reference" "U" (at 0 0 0) (effects (font (size 1.27 1.27))))
      (property "Value" "LEGACY" (at 0 0 0) (effects (font (size 1.27 1.27))))
      (symbol "LEGACY_1_1"
        (pin input line (at -5.08 0 180) (length 1.27) (name "A" (effects (font (size 1.27 1.27)))) (number "1" (effects (font (size 1.27 1.27)))))
        (pin power_in line (at 0 5.08 90) (length 1.27) hide (name "VDD" (effects (font (size 1.27 1.27)))) (number "14" (effects (font (size 1.27 1.27)))))
        (pin power_in line (at 0 -5.08 270) (length 1.27) hide (name "VSS" (effects (font (size 1.27 1.27)))) (number "7" (effects (font (size 1.27 1.27)))))
      )
    )
"""
    instance = f"""\
  (symbol (lib_id "test:LEGACY") (at 140 80 0) (unit 1)
    (in_bom yes) (on_board yes)
    (uuid "00000000-0000-0000-0000-0000000000e1")
    (property "Reference" "U2" (at 140 75 0) (effects (font (size 1.27 1.27))))
    (property "Value" "LEGACY" (at 140 77 0) (effects (font (size 1.27 1.27))))
    (property "Footprint" "Package_DIP:DIP-14_W7.62mm" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
    (pin "1" (uuid "u2-p1"))
    (pin "14" (uuid "u2-p14"))
    (pin "7" (uuid "u2-p7"))
    (instances (project "test" (path "/{ROOT_UUID}" (reference "U2") (unit 1))))
  )
"""
    text = path.read_text()
    text = text.replace('    (symbol "test:IC"', legacy_lib + '    (symbol "test:IC"')
    path.write_text(text.replace("  (wire ", instance + "  (wire ", 1))


def _pin_nets(path: Path) -> dict[tuple[str, str], str]:
    return {
        (node.reference, node.pin): net.name
        for net in build_netlist_from_schematic(path).nets
        for node in net.nodes
    }


def _run(path: Path, *args: str) -> int:
    return add_headers_main([str(path), *args])


def _snapshot(paths: list[Path]) -> dict[Path, bytes]:
    return {path: path.read_bytes() for path in paths}


class TestFlatSchematic:
    def test_local_global_and_power_nets_each_get_a_header(self, tmp_path):
        path = _write_flat(tmp_path)
        before = _pin_nets(path)
        assert before[("R1", "1")] == "SIG_A"
        assert before[("U1", "8")] == "SIG_B"
        assert before[("U1", "4")] == "VCC"

        assert _run(path, "SIG_A", "SIG_B", "VCC") == 0

        after = _pin_nets(path)
        assert {pin: after[pin] for pin in after if pin not in before} == {
            ("J1", "1"): "SIG_A",
            ("J1", "2"): "GND",
            ("J2", "1"): "SIG_B",
            ("J2", "2"): "GND",
            ("J3", "1"): "VCC",
            ("J3", "2"): "GND",
        }
        assert {pin: after[pin] for pin in before} == before
        assert set(after.values()) == set(before.values())

    def test_headers_have_footprint_and_unique_references(self, tmp_path):
        path = _write_flat(tmp_path)
        assert _run(path, "SIG_A", "SIG_B") == 0
        sch = Schematic.load(path)
        headers = [s for s in sch.symbols if s.lib_id == HEADER_LIB_ID]
        assert sorted(s.reference for s in headers) == ["J1", "J2"]
        assert len({s.reference for s in sch.symbols}) == len(sch.symbols)
        assert {s.footprint for s in headers} == {DEFAULT_FOOTPRINT}
        assert all(s.in_bom and s.on_board for s in headers)
        assert sch.get_lib_symbol(HEADER_LIB_ID) is not None
        assert [p.number for p in headers[0].pins] == ["1", "2"]

    def test_attachment_mirrors_the_kind_of_net(self, tmp_path):
        path = _write_flat(tmp_path)
        original = path.read_text()
        assert _run(path, "SIG_A", "SIG_B", "VCC") == 0
        text = Schematic.load(path).sexp.to_string()
        assert text.count('(label "SIG_A"') == original.count('(label "SIG_A"') + 1
        assert text.count('(global_label "SIG_B"') == original.count('(global_label "SIG_B"') + 1
        assert text.count('(global_label "SIG_B" (shape output)') == 2
        assert text.count('(lib_id "power:VCC")') == original.count('(lib_id "power:VCC")') + 1
        assert text.count('(lib_id "power:GND")') == original.count('(lib_id "power:GND")') + 3

    def test_local_label_ground_net(self, tmp_path):
        path = _write_flat(tmp_path)
        assert _run(path, "SIG_A", "--ground-net", "AGND") == 0
        pins = _pin_nets(path)
        assert pins[("J1", "1")] == "SIG_A"
        assert pins[("J1", "2")] == "AGND"
        assert pins[("R5", "1")] == "AGND"
        assert Schematic.load(path).sexp.to_string().count('(label "AGND"') == 2

    def test_unflagged_power_definition_gets_a_warning(self, tmp_path, capsys):
        from kicad_tools.cli import sch_add_headers as mod

        path = _write_flat(tmp_path)
        path.write_text(path.read_text().replace("      (power)\n", ""))
        design = mod._load_design(path)
        assert not has_power_flag(design.lib_symbols["power:GND"])

        assert _run(path, "SIG_A") == 0

        assert "no (power) flag" in capsys.readouterr().err
        assert _pin_nets(path)[("J1", "2")] == "GND"

    def test_power_definition_is_copied_only_when_flagged(self, tmp_path):
        from kicad_tools.cli import sch_add_headers as mod

        (tmp_path / "unflagged").mkdir()
        (tmp_path / "other").mkdir()
        unflagged = _write_flat(tmp_path / "unflagged")
        unflagged.write_text(unflagged.read_text().replace("      (power)\n", ""))
        design = mod._load_design(unflagged)
        flagged = mod._load_design(_write_flat(tmp_path))
        design.lib_symbols["power:VCC"] = flagged.lib_symbols["power:VCC"]
        sch = Schematic.load(_write_flat(tmp_path / "other"))
        sch.lib_symbols.remove(sch.get_lib_symbol("power:GND"))
        sch.lib_symbols.remove(sch.get_lib_symbol("power:VCC"))

        mod._ensure_power_symbol(sch, design, "GND")
        mod._ensure_power_symbol(sch, design, "VCC")

        assert has_power_flag(sch.get_lib_symbol("power:GND"))
        assert "ki_keywords" in sch.get_lib_symbol("power:GND").to_string()
        assert has_power_flag(sch.get_lib_symbol("power:VCC"))
        assert "ki_keywords" not in sch.get_lib_symbol("power:VCC").to_string()

    def test_custom_footprint_and_value(self, tmp_path):
        path = _write_flat(tmp_path)
        assert _run(path, "SIG_A", "--footprint", "MyLib:HDR2", "--value", "PROBE") == 0
        header = Schematic.load(path).get_symbol("J1")
        assert header.footprint == "MyLib:HDR2"
        assert header.value == "PROBE"

    def test_hidden_power_pin_net_gets_a_synthesized_power_symbol(self, tmp_path):
        path = _write_flat(tmp_path)
        _add_legacy_chip(path)
        before = _pin_nets(path)
        assert before[("U2", "14")] == "VDD"
        assert before[("U2", "7")] == "VSS"

        assert _run(path, "VDD", "VSS") == 0

        after = _pin_nets(path)
        assert {pin: after[pin] for pin in after if pin not in before} == {
            ("J1", "1"): "VDD",
            ("J1", "2"): "GND",
            ("J2", "1"): "VSS",
            ("J2", "2"): "GND",
        }
        assert {pin: after[pin] for pin in before} == before
        sch = Schematic.load(path)
        assert has_power_flag(sch.get_lib_symbol("power:VDD"))
        assert has_power_flag(sch.get_lib_symbol("power:VSS"))
        assert [p.number for p in sch.get_lib_symbol_resolved("power:VDD").pins] == ["1"]

    def test_dry_run_lists_plan_and_writes_nothing(self, tmp_path, capsys):
        path = _write_flat(tmp_path)
        original = path.read_bytes()

        assert _run(path, "SIG_A", "SIG_B", "--dry-run") == 0

        out = capsys.readouterr().out
        assert path.read_bytes() == original
        assert "DRY RUN" in out
        assert "J1" in out and "'SIG_A' (local label)" in out
        assert "J2" in out and "'SIG_B' (global label)" in out
        assert out.count("'GND' (power symbol)") == 2

    def test_json_summary(self, tmp_path, capsys):
        path = _write_flat(tmp_path)
        assert _run(path, "SIG_A", "--format", "json") == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["command"] == "add-headers"
        assert payload["success"] is True
        assert payload["dry_run"] is False
        assert payload["ground_net"] == "GND"
        assert payload["skipped"] == []
        assert payload["files"] == [str(path)]
        (header,) = payload["headers"]
        assert header["reference"] == "J1"
        assert header["net"] == "SIG_A"
        assert header["ground"] == "GND"
        assert header["sheet"] == "/"
        assert len(header["position"]) == 2

    def test_backup_writes_a_copy(self, tmp_path):
        path = _write_flat(tmp_path)
        original = path.read_bytes()
        assert _run(path, "SIG_A", "--backup") == 0
        backups = list(tmp_path.glob("flat.kicad_sch.backup-*"))
        assert len(backups) == 1
        assert backups[0].read_bytes() == original
        assert path.read_bytes() != original

    def test_headers_land_below_existing_content(self, tmp_path):
        path = _write_flat(tmp_path)
        assert _run(path, "SIG_A", "SIG_B") == 0
        sch = Schematic.load(path)
        header_ys = sorted(sym.position[1] for sym in sch.symbols if sym.lib_id == HEADER_LIB_ID)
        assert header_ys[0] > 96.0
        assert header_ys[1] - header_ys[0] == pytest.approx(10.16)
        for wire in sch.wires:
            if wire.start[1] > 96.0:
                assert wire.start[1] == wire.end[1]


class TestErrors:
    def test_unknown_net_leaves_file_identical_even_with_valid_nets(self, tmp_path, capsys):
        path = _write_flat(tmp_path)
        original = path.read_bytes()

        assert _run(path, "NOPE", "SIG_A") == 1

        err = capsys.readouterr().err
        assert path.read_bytes() == original
        assert "'NOPE'" in err
        assert "not found" in err

    def test_missing_ground_net(self, tmp_path, capsys):
        path = _write_flat(tmp_path)
        original = path.read_bytes()

        assert _run(path, "SIG_A", "--ground-net", "GNDD") == 1

        err = capsys.readouterr().err
        assert path.read_bytes() == original
        assert "'GNDD'" in err

    def test_auto_named_net_is_rejected_with_hint(self, tmp_path, capsys):
        path = _write_flat(tmp_path)
        original = path.read_bytes()
        auto = next(net for net in _pin_nets(path).values() if net.startswith("Net-("))

        assert _run(path, auto) == 1

        err = capsys.readouterr().err
        assert path.read_bytes() == original
        assert auto in err
        assert "no label" in err

    def test_same_net_requested_twice(self, tmp_path, capsys):
        path = _write_flat(tmp_path)
        original = path.read_bytes()

        assert _run(path, "SIG_A", "/SIG_A") == 1

        assert path.read_bytes() == original
        assert "same net" in capsys.readouterr().err

    def test_missing_schematic(self, tmp_path, capsys):
        assert _run(tmp_path / "missing.kicad_sch", "SIG_A") == 1
        assert "not found" in capsys.readouterr().err

    def test_json_error_document(self, tmp_path, capsys):
        path = _write_flat(tmp_path)
        original = path.read_bytes()

        assert _run(path, "SIG_A", "NOPE", "--format", "json") == 1

        captured = capsys.readouterr()
        payload = json.loads(captured.out)
        assert payload["success"] is False
        assert "NOPE" in payload["error"]
        assert "NOPE" in captured.err
        assert path.read_bytes() == original


class TestHierarchical:
    def test_subsheet_local_net_gets_header_on_subsheet(self, tmp_path):
        root = _write_hierarchical(tmp_path)
        sub = tmp_path / "sub.kicad_sch"
        root_before = root.read_bytes()
        before = _pin_nets(root)
        assert before[("R2", "1")] == "/Sub/SUB_SIG"

        assert _run(root, "SUB_SIG") == 0

        assert root.read_bytes() == root_before
        after = _pin_nets(root)
        assert {pin: after[pin] for pin in after if pin not in before} == {
            ("J1", "1"): "/Sub/SUB_SIG",
            ("J1", "2"): "GND",
        }
        assert {pin: after[pin] for pin in before} == before
        text = sub.read_text()
        assert '(lib_id "Connector_Generic:Conn_01x02")' in text
        assert '(property "Reference" "J1"' in text
        assert f'(path "/{ROOT_UUID}/{SUB_SHEET_UUID}" (reference "J1")' in text

    def test_sheet_qualified_name_resolves_to_same_net(self, tmp_path):
        root = _write_hierarchical(tmp_path)

        assert _run(root, "/Sub/SUB_SIG") == 0

        assert _pin_nets(root)[("J1", "1")] == "/Sub/SUB_SIG"

    def test_root_net_gets_header_on_root(self, tmp_path):
        root = _write_hierarchical(tmp_path)
        sub_before = (tmp_path / "sub.kicad_sch").read_bytes()

        assert _run(root, "ROOT_SIG", "GND") == 0

        assert (tmp_path / "sub.kicad_sch").read_bytes() == sub_before
        pins = _pin_nets(root)
        assert pins[("J1", "1")] == "/ROOT_SIG"
        assert pins[("J1", "2")] == "GND"
        assert pins[("J2", "1")] == "GND" and pins[("J2", "2")] == "GND"
        assert Schematic.load(root).sexp.to_string().count('(lib_id "power:GND")') == 5

    def test_same_local_name_on_two_sheets_is_ambiguous(self, tmp_path, capsys):
        root = _write_hierarchical(tmp_path)
        sub = tmp_path / "sub.kicad_sch"
        snapshot = _snapshot([root, sub])

        assert _run(root, "SUB_SIG", "DUP") == 1

        err = capsys.readouterr().err
        assert _snapshot([root, sub]) == snapshot
        assert "'DUP'" in err and "ambiguous" in err
        assert "/DUP" in err and "/Sub/DUP" in err

    def test_qualified_name_disambiguates(self, tmp_path):
        root = _write_hierarchical(tmp_path)
        sub = tmp_path / "sub.kicad_sch"
        sub_before = sub.read_bytes()

        assert _run(root, "/Sub/DUP") == 0

        pins = _pin_nets(root)
        assert pins[("J1", "1")] == "/Sub/DUP"
        assert pins[("J1", "2")] == "GND"
        assert sub.read_bytes() != sub_before

    def test_local_ground_cannot_reach_subsheet_net(self, tmp_path, capsys):
        root = _write_hierarchical(tmp_path)
        sub = tmp_path / "sub.kicad_sch"
        snapshot = _snapshot([root, sub])

        assert _run(root, "SUB_SIG", "--ground-net", "ROOT_SIG") == 1

        err = capsys.readouterr().err
        assert _snapshot([root, sub]) == snapshot
        assert "'ROOT_SIG'" in err and "'SUB_SIG'" in err

    def test_local_ground_reaches_nets_on_its_own_sheet(self, tmp_path):
        root = _write_hierarchical(tmp_path)
        sub = tmp_path / "sub.kicad_sch"
        sub.write_text(sub.read_text().replace('(label "DUP"', '(label "SUB_GND"'))
        before = _pin_nets(root)
        assert before[("R4", "1")] == "/Sub/SUB_GND"

        assert _run(root, "SUB_SIG", "--ground-net", "SUB_GND") == 0

        pins = _pin_nets(root)
        assert pins[("J1", "1")] == "/Sub/SUB_SIG"
        assert pins[("J1", "2")] == "/Sub/SUB_GND"


class TestHierarchicalLabels:
    def test_hierarchical_label_net_gets_header_on_its_sheet(self, tmp_path):
        root = _write_hier_label(tmp_path)
        sub = tmp_path / "sub.kicad_sch"
        root_before = root.read_bytes()
        before = _pin_nets(root)
        assert before[("R2", "1")] == "/Sub/HSIG"

        assert _run(root, "HSIG") == 0

        assert root.read_bytes() == root_before
        after = _pin_nets(root)
        assert after[("J1", "1")] == "/Sub/HSIG"
        assert after[("J1", "2")] == "GND"
        assert {pin: after[pin] for pin in before} == before
        assert '(label "HSIG"' in sub.read_text()

    def test_global_name_wins_over_a_local_label_with_the_same_text(self, tmp_path):
        root = _write_hier_label(tmp_path)
        sub_before = (tmp_path / "sub.kicad_sch").read_bytes()
        before = _pin_nets(root)
        assert before[("R3", "2")] == "VCC"
        assert before[("R4", "1")] == "/Sub/VCC"

        assert _run(root, "VCC") == 0

        assert (tmp_path / "sub.kicad_sch").read_bytes() == sub_before
        after = _pin_nets(root)
        assert after[("J1", "1")] == "VCC"
        assert Schematic.load(root).sexp.to_string().count('(lib_id "power:VCC")') == 2

    def test_sheet_qualified_local_name_beats_the_global_namesake(self, tmp_path):
        root = _write_hier_label(tmp_path)

        assert _run(root, "/Sub/VCC") == 0

        pins = _pin_nets(root)
        assert pins[("J1", "1")] == "/Sub/VCC"
        assert pins[("J1", "2")] == "GND"

    def test_ground_stub_that_would_merge_nets_is_refused(self, tmp_path, capsys):
        root = _write_hier_label(tmp_path)
        sub = tmp_path / "sub.kicad_sch"
        snapshot = _snapshot([root, sub])
        before = _pin_nets(root)
        assert before[("R3", "2")] == "VCC" and before[("R4", "1")] == "/Sub/VCC"

        assert _run(root, "/Sub/VCC", "--ground-net", "VCC") == 1

        err = capsys.readouterr().err
        assert _snapshot([root, sub]) == snapshot
        assert "'/Sub/VCC'" in err and "would join" in err

    def test_post_write_verification_restores_files(self, tmp_path, capsys, monkeypatch):
        from kicad_tools.cli import sch_add_headers

        root = _write_hier_label(tmp_path)
        sub = tmp_path / "sub.kicad_sch"
        snapshot = _snapshot([root, sub])
        monkeypatch.setattr(sch_add_headers, "_attach_conflict", lambda design, net, ground: None)

        assert _run(root, "/Sub/VCC", "--ground-net", "VCC") == 1

        captured = capsys.readouterr()
        assert _snapshot([root, sub]) == snapshot
        assert "files restored" in captured.err
        assert "moved from" in captured.err


class TestRerun:
    def test_rerun_adds_no_duplicate_headers(self, tmp_path, capsys):
        path = _write_flat(tmp_path)
        assert _run(path, "SIG_A", "SIG_B") == 0
        first = path.read_bytes()
        after_first = _pin_nets(path)

        assert _run(path, "SIG_A", "SIG_B") == 0

        out = capsys.readouterr().out
        assert path.read_bytes() == first
        assert _pin_nets(path) == after_first
        assert "J1" in out and "J2" in out
        assert "skip" in out

    def test_rerun_only_adds_for_new_nets(self, tmp_path):
        path = _write_flat(tmp_path)
        assert _run(path, "SIG_A") == 0
        assert _run(path, "SIG_A", "SIG_B") == 0
        pins = _pin_nets(path)
        assert pins[("J1", "1")] == "SIG_A"
        assert pins[("J2", "1")] == "SIG_B"
        assert [s.reference for s in Schematic.load(path).symbols if s.lib_id == HEADER_LIB_ID] == [
            "J1",
            "J2",
        ]

    def test_force_adds_another_header(self, tmp_path):
        path = _write_flat(tmp_path)
        assert _run(path, "SIG_A") == 0
        assert _run(path, "SIG_A", "--force") == 0
        pins = _pin_nets(path)
        assert pins[("J1", "1")] == "SIG_A" and pins[("J2", "1")] == "SIG_A"
        assert pins[("J1", "2")] == "GND" and pins[("J2", "2")] == "GND"

    def test_reference_numbering_continues_across_sheets(self, tmp_path):
        root = _write_hierarchical(tmp_path)
        assert _run(root, "/Sub/SUB_SIG", "/DUP") == 0
        refs = [
            s.reference
            for p in (root, tmp_path / "sub.kicad_sch")
            for s in Schematic.load(p).symbols
            if s.lib_id == HEADER_LIB_ID
        ]
        assert sorted(refs) == ["J1", "J2"]


PCB_WITH_EXISTING_PARTS = """(kicad_pcb
  (version 20240108)
  (generator "test")
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))
  (net 0 "")
  (net 1 "GND")
  (net 2 "SIG_A")
  (net 3 "VCC")
  (net 4 "SIG_B")
  (net 5 "AGND")
  (footprint "Resistor_SMD:R_0402_1005Metric"
    (layer "F.Cu")
    (uuid "fp-r1")
    (at 100 100)
    (property "Reference" "R1" (at 0 -1.5 0) (layer "F.SilkS"))
    (property "Value" "10k" (at 0 1.5 0) (layer "F.Fab"))
    (pad "1" smd roundrect (at -0.48 0) (size 0.56 0.62) (layers "F.Cu") (net 2 "SIG_A"))
    (pad "2" smd roundrect (at 0.48 0) (size 0.56 0.62) (layers "F.Cu") (net 1 "GND"))
  )
  (footprint "Capacitor_SMD:C_0402_1005Metric"
    (layer "F.Cu")
    (uuid "fp-c1")
    (at 110 100)
    (property "Reference" "C1" (at 0 -1.5 0) (layer "F.SilkS"))
    (property "Value" "100nF" (at 0 1.5 0) (layer "F.Fab"))
    (pad "1" smd roundrect (at -0.48 0) (size 0.56 0.62) (layers "F.Cu"))
    (pad "2" smd roundrect (at 0.48 0) (size 0.56 0.62) (layers "F.Cu"))
  )
  (footprint "Resistor_SMD:R_0402_1005Metric"
    (layer "F.Cu")
    (uuid "fp-r5")
    (at 115 100)
    (property "Reference" "R5" (at 0 -1.5 0) (layer "F.SilkS"))
    (property "Value" "0R" (at 0 1.5 0) (layer "F.Fab"))
    (pad "1" smd roundrect (at -0.48 0) (size 0.56 0.62) (layers "F.Cu") (net 5 "AGND"))
    (pad "2" smd roundrect (at 0.48 0) (size 0.56 0.62) (layers "F.Cu") (net 1 "GND"))
  )
  (footprint "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm"
    (layer "F.Cu")
    (uuid "fp-u1")
    (at 120 100)
    (property "Reference" "U1" (at 0 -1.5 0) (layer "F.SilkS"))
    (property "Value" "IC" (at 0 1.5 0) (layer "F.Fab"))
    (pad "1" smd roundrect (at -2.4 0) (size 0.6 0.6) (layers "F.Cu") (net 2 "SIG_A"))
    (pad "4" smd roundrect (at 0 2.4) (size 0.6 0.6) (layers "F.Cu") (net 3 "VCC"))
    (pad "8" smd roundrect (at 0 -2.4) (size 0.6 0.6) (layers "F.Cu") (net 4 "SIG_B"))
  )
)
"""


class TestSyncNetlistAfterwards:
    def test_sync_netlist_adds_header_footprint_with_expected_nets(self, tmp_path, monkeypatch):
        from kicad_tools.cli.pcb_sync_netlist import sync_netlist
        from kicad_tools.schema.pcb import PCB

        fixture = (
            Path(__file__).parent
            / "fixtures"
            / "sch_add_headers.pretty"
            / "PinHeader_1x02_P2.54mm_Vertical.kicad_mod"
        )

        class _Paths:
            found = True
            footprints_path = tmp_path

            @staticmethod
            def get_footprint_file(library, name):
                return fixture if name == "PinHeader_1x02_P2.54mm_Vertical" else None

        monkeypatch.setattr("kicad_tools.schema.pcb.detect_kicad_library_path", lambda: _Paths)

        sch = _write_flat(tmp_path)
        pcb_path = tmp_path / "flat.kicad_pcb"
        pcb_path.write_text(PCB_WITH_EXISTING_PARTS)
        assert _run(sch, "SIG_A", "SIG_B") == 0

        result = sync_netlist(sch, pcb_path, dry_run=False)

        assert sorted(a.reference for a in result.added) == ["J1", "J2"]
        assert not result.errors
        pcb = PCB.load(pcb_path)
        for ref, signal in (("J1", "SIG_A"), ("J2", "SIG_B")):
            header = pcb.get_footprint(ref)
            assert header.name == DEFAULT_FOOTPRINT
            assert {pad.number: pad.net_name for pad in header.pads} == {"1": signal, "2": "GND"}


def _kicad_cli_pin_nets(sch: Path, out: Path) -> dict[tuple[str, str], str]:
    proc = subprocess.run(
        [
            "kicad-cli",
            "sch",
            "export",
            "netlist",
            "--format",
            "kicadsexpr",
            "-o",
            str(out),
            str(sch),
        ],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, f"kicad-cli: {proc.stdout} {proc.stderr}"
    netlist = Netlist.load(out)
    return {(n.reference, n.pin): net.name for net in netlist.nets for n in net.nodes}


@pytest.mark.skipif(shutil.which("kicad-cli") is None, reason="kicad-cli not installed")
def test_kicad_cli_netlist_agrees_flat(tmp_path):
    path = _write_flat(tmp_path)
    before = _kicad_cli_pin_nets(path, tmp_path / "before.net")
    assert _run(path, "SIG_A", "SIG_B", "VCC") == 0
    after = _kicad_cli_pin_nets(path, tmp_path / "after.net")
    assert {pin: after[pin] for pin in after if pin not in before} == {
        ("J1", "1"): "/SIG_A",
        ("J1", "2"): "GND",
        ("J2", "1"): "SIG_B",
        ("J2", "2"): "GND",
        ("J3", "1"): "VCC",
        ("J3", "2"): "GND",
    }
    assert {pin: after[pin] for pin in before} == before


@pytest.mark.skipif(shutil.which("kicad-cli") is None, reason="kicad-cli not installed")
def test_kicad_cli_netlist_agrees_hierarchical(tmp_path):
    root = _write_hierarchical(tmp_path)
    assert _run(root, "SUB_SIG", "/DUP") == 0
    pins = _kicad_cli_pin_nets(root, tmp_path / "hier.net")
    assert pins[("J1", "1")] == "/Sub/SUB_SIG"
    assert pins[("J1", "2")] == "GND"
    assert pins[("J2", "1")] == "/DUP"
    assert pins[("J2", "2")] == "GND"


@pytest.mark.skipif(shutil.which("kicad-cli") is None, reason="kicad-cli not installed")
def test_kicad_cli_netlist_agrees_hierarchical_label(tmp_path):
    root = _write_hier_label(tmp_path)
    before = _kicad_cli_pin_nets(root, tmp_path / "before.net")
    assert before[("R1", "1")] == before[("R2", "1")]
    assert _run(root, "HSIG", "/Sub/VCC") == 0
    after = _kicad_cli_pin_nets(root, tmp_path / "after.net")
    assert after[("J1", "1")] == before[("R1", "1")]
    assert after[("J1", "2")] == "GND"
    assert after[("J2", "1")] == before[("R4", "1")]
    assert {pin: after[pin] for pin in before} == before


@pytest.mark.skipif(shutil.which("kicad-cli") is None, reason="kicad-cli not installed")
def test_kicad_cli_netlist_agrees_synthesized_power_symbol(tmp_path):
    path = _write_flat(tmp_path)
    _add_legacy_chip(path)
    assert _run(path, "VDD", "VSS") == 0
    pins = _kicad_cli_pin_nets(path, tmp_path / "legacy.net")
    assert pins[("J1", "1")] == "VDD"
    assert pins[("J1", "2")] == "GND"
    assert pins[("J2", "1")] == "VSS"
    assert pins[("U2", "14")] == "VDD"


class TestCliWiring:
    def test_sch_add_headers_dispatch(self, tmp_path):
        from kicad_tools.cli.commands.schematic import run_sch_command

        path = _write_flat(tmp_path)
        args = create_parser().parse_args(["sch", "add-headers", str(path), "SIG_A", "SIG_B"])
        assert run_sch_command(args) == 0
        assert _pin_nets(path)[("J2", "1")] == "SIG_B"

    def test_error_path_through_outer_parser(self, tmp_path, capsys):
        from kicad_tools.cli.commands.schematic import run_sch_command

        path = _write_flat(tmp_path)
        original = path.read_bytes()
        args = create_parser().parse_args(["sch", "add-headers", str(path), "SIG_A", "NOPE"])

        assert run_sch_command(args) == 1

        assert path.read_bytes() == original
        assert "NOPE" in capsys.readouterr().err

    def test_outer_parser_json(self, tmp_path, capsys):
        from kicad_tools.cli.commands.schematic import run_sch_command

        path = _write_flat(tmp_path)
        args = create_parser().parse_args(
            ["sch", "add-headers", str(path), "SIG_A", "--dry-run", "--format", "json"]
        )
        assert run_sch_command(args) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["dry_run"] is True
        assert payload["headers"][0]["net"] == "SIG_A"
