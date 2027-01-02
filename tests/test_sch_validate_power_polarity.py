"""Tests for power pin polarity error detection (VDD/GND swap)."""

from __future__ import annotations

import inspect
from pathlib import Path

import pytest

from kicad_tools.cli import sch_validate
from kicad_tools.cli.sch_validate import (
    _is_power_negative_net,
    _is_power_positive_net,
    check_power_pin_polarity,
)
from tests._sch_sexp_builders import (
    make_lib_symbol as _make_ic_lib_symbol,
)
from tests._sch_sexp_builders import (
    make_symbol_instance as _make_symbol_instance,
)

# ---------------------------------------------------------------------------
# Helpers to generate synthetic KiCad schematics
# ---------------------------------------------------------------------------
# Reuse the same pattern as test_sch_validate_power_short.py


def _make_single_ic_schematic(
    lib_id: str,
    pins: list[tuple[str, str, str]],
    pin_nets: dict[str, str],
    ref: str = "U1",
) -> str:
    """Build a schematic with a single IC."""
    lib_sym = _make_ic_lib_symbol(lib_id, pins)
    sym_inst = _make_symbol_instance(ref, lib_id, pins, 100.0, 50.0)

    wires = []
    labels = []
    for pin_idx, (pin_num, _, _) in enumerate(pins):
        if pin_num not in pin_nets:
            continue
        net_name = pin_nets[pin_num]
        pin_y = 50.0 - pin_idx * 2.54
        pin_x = 100.0
        label_x = pin_x + 10.0

        wires.append(
            f"""(wire
            (pts (xy {pin_x:.2f} {pin_y:.2f}) (xy {label_x:.2f} {pin_y:.2f}))
            (stroke (width 0) (type default))
            (uuid "wire-{ref.lower()}-{pin_num}")
        )"""
        )
        labels.append(
            f"""(label "{net_name}"
            (at {label_x:.2f} {pin_y:.2f} 0)
            (effects (font (size 1.27 1.27)) (justify left bottom))
            (uuid "lbl-{ref.lower()}-{pin_num}")
        )"""
        )

    wire_block = "\n".join(wires)
    label_block = "\n".join(labels)

    return f"""(kicad_sch
    (version 20231120)
    (generator "kicadtools_test")
    (uuid "test-power-polarity-uuid")
    (paper "A4")
    (lib_symbols
        {lib_sym}
    )
    {sym_inst}
    {wire_block}
    {label_block}
)
"""


def _make_power_symbol_schematic(
    net_name: str,
) -> str:
    """Build a schematic with a power symbol (lib_id power:...)."""
    lib_id = "power:GND"
    pins = [("1", "GND", "power_in")]
    lib_sym = _make_ic_lib_symbol(lib_id, pins)
    sym_inst = _make_symbol_instance("#PWR01", lib_id, pins, 100.0, 50.0)

    wire = """(wire
        (pts (xy 100.00 50.00) (xy 110.00 50.00))
        (stroke (width 0) (type default))
        (uuid "wire-pwr-1")
    )"""
    label = f"""(label "{net_name}"
        (at 110.00 50.00 0)
        (effects (font (size 1.27 1.27)) (justify left bottom))
        (uuid "lbl-pwr-1")
    )"""

    return f"""(kicad_sch
    (version 20231120)
    (generator "kicadtools_test")
    (uuid "test-power-sym-uuid")
    (paper "A4")
    (lib_symbols
        {lib_sym}
    )
    {sym_inst}
    {wire}
    {label}
)
"""


def _make_power_symbol_entry(
    lib_id: str,
    value: str,
    ref: str,
    x: float,
    y: float,
) -> tuple[str, str]:
    """Generate a power symbol's lib_symbols entry and symbol instance.

    Returns (lib_sym_sexp, symbol_instance_sexp).
    """
    part_name = lib_id.split(":")[-1] if ":" in lib_id else lib_id
    lib_sym = f"""(symbol "{lib_id}"
            (pin_names (offset 0))
            (symbol "{part_name}_0_1"
                (polyline
                    (pts (xy 0 0) (xy 0 -1.27))
                    (stroke (width 0))
                    (fill (type none))
                )
            )
            (symbol "{part_name}_1_1"
                (pin power_in line
                    (at 0 0 0)
                    (length 0)
                    (name "{value}")
                    (number "1")
                )
            )
        )"""
    sym_inst = f"""(symbol
        (lib_id "{lib_id}")
        (at {x} {y} 0)
        (unit 1)
        (in_bom yes)
        (on_board yes)
        (dnp no)
        (uuid "uuid-{ref.lower()}")
        (property "Reference" "{ref}"
            (at {x + 2} {y - 2} 0)
            (effects (font (size 1.27 1.27)) (justify left) hide)
        )
        (property "Value" "{value}"
            (at {x + 2} {y} 0)
            (effects (font (size 1.27 1.27)) (justify left))
        )
        (property "Footprint" ""
            (at {x} {y} 0)
            (effects (font (size 1.27 1.27)) hide)
        )
        (property "Datasheet" "~"
            (at {x} {y} 0)
            (effects (font (size 1.27 1.27)) hide)
        )
        (pin "1" (uuid "pin-{ref.lower()}-1"))
    )"""
    return lib_sym, sym_inst


def _make_ic_with_power_symbols_schematic(
    ic_lib_id: str,
    ic_pins: list[tuple[str, str, str]],
    pin_power_symbols: dict[str, tuple[str, str]],
    ic_ref: str = "U1",
) -> str:
    """Build a schematic with an IC and power symbols providing nets.

    Instead of labels, each IC power pin is connected via a wire to a
    power symbol (e.g., ``power:+3.3V``).

    Args:
        ic_lib_id: e.g. "IC:SomeChip"
        ic_pins: list of (pin_number, pin_name, pin_type) tuples
        pin_power_symbols: Maps IC pin_number -> (power_lib_id, power_value)
            e.g. {"1": ("power:+3V3", "+3.3V"), "2": ("power:GND", "GND")}
        ic_ref: reference designator for the IC
    """
    ic_lib_sym = _make_ic_lib_symbol(ic_lib_id, ic_pins)
    ic_sym_inst = _make_symbol_instance(
        ic_ref,
        ic_lib_id,
        ic_pins,
        100.0,
        50.0,
    )

    power_lib_syms = []
    power_sym_insts = []
    wires = []

    pwr_idx = 0
    for pin_idx, (pin_num, _, _) in enumerate(ic_pins):
        if pin_num not in pin_power_symbols:
            continue
        pwr_lib_id, pwr_value = pin_power_symbols[pin_num]
        pwr_ref = f"#PWR{pwr_idx:02d}"
        pwr_idx += 1

        pin_y = 50.0 - pin_idx * 2.54
        pin_x = 100.0
        pwr_x = pin_x + 10.0

        pwr_lib, pwr_inst = _make_power_symbol_entry(
            pwr_lib_id,
            pwr_value,
            pwr_ref,
            pwr_x,
            pin_y,
        )
        power_lib_syms.append(pwr_lib)
        power_sym_insts.append(pwr_inst)

        wires.append(
            f"""(wire
            (pts (xy {pin_x:.2f} {pin_y:.2f}) (xy {pwr_x:.2f} {pin_y:.2f}))
            (stroke (width 0) (type default))
            (uuid "wire-pwr-{ic_ref.lower()}-{pin_num}")
        )"""
        )

    all_lib_syms = ic_lib_sym + "\n" + "\n".join(power_lib_syms)
    all_sym_insts = ic_sym_inst + "\n" + "\n".join(power_sym_insts)
    wire_block = "\n".join(wires)

    return f"""(kicad_sch
    (version 20231120)
    (generator "kicadtools_test")
    (uuid "test-power-polarity-pwrsym-uuid")
    (paper "A4")
    (lib_symbols
        {all_lib_syms}
    )
    {all_sym_insts}
    {wire_block}
)
"""


def _make_ic_with_unresolved_pins_schematic(
    ic_lib_id: str,
    ic_pins: list[tuple[str, str, str]],
    ic_ref: str = "U1",
) -> str:
    """Build a schematic with an IC whose pins have no wires/labels.

    This simulates the case where ``resolve_pin_map`` returns ``net=None``
    for power pins because nothing connects them to a net name.
    """
    ic_lib_sym = _make_ic_lib_symbol(ic_lib_id, ic_pins)
    ic_sym_inst = _make_symbol_instance(
        ic_ref,
        ic_lib_id,
        ic_pins,
        100.0,
        50.0,
    )

    return f"""(kicad_sch
    (version 20231120)
    (generator "kicadtools_test")
    (uuid "test-power-polarity-unresolved-uuid")
    (paper "A4")
    (lib_symbols
        {ic_lib_sym}
    )
    {ic_sym_inst}
)
"""


# ---------------------------------------------------------------------------
# Integration tests
# ---------------------------------------------------------------------------


class TestCheckPowerPinPolarity:
    """Test check_power_pin_polarity against synthetic schematics."""

    def test_vdd_pin_on_gnd_net_flagged(self, tmp_path: Path):
        """VDD pin connected to a GND net should be flagged as error."""
        pins = [
            ("1", "VDD", "power_in"),
            ("2", "GND", "power_in"),
            ("3", "SDA", "bidirectional"),
        ]
        pin_nets = {
            "1": "GNDD",  # VDD pin on a ground net -- polarity error
            "2": "GND",  # GND pin on GND net -- correct
            "3": "I2C_SDA",
        }
        sch_text = _make_single_ic_schematic("IC:Oscillator", pins, pin_nets)
        sch_path = tmp_path / "vdd_on_gnd.kicad_sch"
        sch_path.write_text(sch_text)

        issues = check_power_pin_polarity(str(sch_path))
        polarity_errors = [
            i for i in issues if i.category == "power_polarity" and i.severity == "error"
        ]
        assert len(polarity_errors) == 1
        assert "VDD" in polarity_errors[0].message
        assert "GNDD" in polarity_errors[0].message
        assert "positive supply pin" in polarity_errors[0].message

    def test_gnd_pin_on_positive_net_flagged(self, tmp_path: Path):
        """GND pin connected to a positive supply net should be flagged."""
        pins = [
            ("1", "VDD", "power_in"),
            ("2", "GND", "power_in"),
        ]
        pin_nets = {
            "1": "+3.3V",  # Correct
            "2": "+3.3V",  # GND pin on positive net -- polarity error
        }
        sch_text = _make_single_ic_schematic("IC:Chip", pins, pin_nets)
        sch_path = tmp_path / "gnd_on_vcc.kicad_sch"
        sch_path.write_text(sch_text)

        issues = check_power_pin_polarity(str(sch_path))
        polarity_errors = [
            i for i in issues if i.category == "power_polarity" and i.severity == "error"
        ]
        assert len(polarity_errors) == 1
        assert "GND" in polarity_errors[0].message
        assert "+3.3V" in polarity_errors[0].message
        assert "ground pin" in polarity_errors[0].message

    def test_correct_wiring_no_issues(self, tmp_path: Path):
        """VDD on positive net and GND on negative net should not be flagged."""
        pins = [
            ("1", "VDD", "power_in"),
            ("2", "GND", "power_in"),
            ("3", "OUT", "output"),
        ]
        pin_nets = {
            "1": "+3.3V",
            "2": "GND",
            "3": "SIG_OUT",
        }
        sch_text = _make_single_ic_schematic("IC:NormalChip", pins, pin_nets)
        sch_path = tmp_path / "correct_wiring.kicad_sch"
        sch_path.write_text(sch_text)

        issues = check_power_pin_polarity(str(sch_path))
        polarity_errors = [
            i for i in issues if i.category == "power_polarity" and i.severity == "error"
        ]
        assert polarity_errors == []

    def test_ambiguous_pin_name_skipped(self, tmp_path: Path):
        """Pins with ambiguous names (EP, V+) should not produce false positives."""
        pins = [
            ("1", "EP", "power_in"),
            ("2", "NC", "power_in"),
        ]
        pin_nets = {
            "1": "GND",
            "2": "+3.3V",
        }
        sch_text = _make_single_ic_schematic("IC:QFN", pins, pin_nets)
        sch_path = tmp_path / "ambiguous_pin.kicad_sch"
        sch_path.write_text(sch_text)

        issues = check_power_pin_polarity(str(sch_path))
        polarity_errors = [
            i for i in issues if i.category == "power_polarity" and i.severity == "error"
        ]
        assert polarity_errors == []

    def test_power_symbol_skipped(self, tmp_path: Path):
        """Power symbols (lib_id power:*) should be skipped entirely."""
        sch_text = _make_power_symbol_schematic("+3.3V")
        sch_path = tmp_path / "power_sym.kicad_sch"
        sch_path.write_text(sch_text)

        issues = check_power_pin_polarity(str(sch_path))
        polarity_errors = [
            i for i in issues if i.category == "power_polarity" and i.severity == "error"
        ]
        assert polarity_errors == []

    def test_multiple_pins_only_swapped_reported(self, tmp_path: Path):
        """Multiple power pins on one symbol: only swapped ones reported."""
        pins = [
            ("1", "AVDD", "power_in"),
            ("2", "DVDD", "power_in"),
            ("3", "AGND", "power_in"),
            ("4", "DGND", "power_in"),
        ]
        pin_nets = {
            "1": "+3.3V",  # Correct
            "2": "GNDD",  # Swapped -- positive pin on negative net
            "3": "GND",  # Correct
            "4": "+5V",  # Swapped -- negative pin on positive net
        }
        sch_text = _make_single_ic_schematic("IC:MultiPower", pins, pin_nets)
        sch_path = tmp_path / "multi_power.kicad_sch"
        sch_path.write_text(sch_text)

        issues = check_power_pin_polarity(str(sch_path))
        polarity_errors = [
            i for i in issues if i.category == "power_polarity" and i.severity == "error"
        ]
        assert len(polarity_errors) == 2
        messages = [e.message for e in polarity_errors]
        # DVDD on GNDD
        assert any("DVDD" in m and "GNDD" in m for m in messages)
        # DGND on +5V
        assert any("DGND" in m and "+5V" in m for m in messages)

    def test_vcc_on_vss_net_flagged(self, tmp_path: Path):
        """VCC pin on VSS net should be flagged."""
        pins = [("1", "VCC", "power_in")]
        pin_nets = {"1": "VSS"}
        sch_text = _make_single_ic_schematic("IC:Chip", pins, pin_nets)
        sch_path = tmp_path / "vcc_on_vss.kicad_sch"
        sch_path.write_text(sch_text)

        issues = check_power_pin_polarity(str(sch_path))
        polarity_errors = [
            i for i in issues if i.category == "power_polarity" and i.severity == "error"
        ]
        assert len(polarity_errors) == 1
        assert "VCC" in polarity_errors[0].message
        assert "VSS" in polarity_errors[0].message

    def test_vss_on_vdd_net_flagged(self, tmp_path: Path):
        """VSS pin on VDD net should be flagged."""
        pins = [("1", "VSS", "power_in")]
        pin_nets = {"1": "VDD"}
        sch_text = _make_single_ic_schematic("IC:Chip", pins, pin_nets)
        sch_path = tmp_path / "vss_on_vdd.kicad_sch"
        sch_path.write_text(sch_text)

        issues = check_power_pin_polarity(str(sch_path))
        polarity_errors = [
            i for i in issues if i.category == "power_polarity" and i.severity == "error"
        ]
        assert len(polarity_errors) == 1
        assert "VSS" in polarity_errors[0].message
        assert "ground pin" in polarity_errors[0].message

    def test_non_power_pin_type_ignored(self, tmp_path: Path):
        """Non-power pin types should not be checked even if names match."""
        pins = [
            ("1", "VCC", "input"),  # Not power_in
            ("2", "GND", "passive"),  # Not power_in
        ]
        pin_nets = {
            "1": "GND",  # Would be a polarity error if power pin
            "2": "+3.3V",  # Would be a polarity error if power pin
        }
        sch_text = _make_single_ic_schematic("IC:Weird", pins, pin_nets)
        sch_path = tmp_path / "non_power_type.kicad_sch"
        sch_path.write_text(sch_text)

        issues = check_power_pin_polarity(str(sch_path))
        polarity_errors = [
            i for i in issues if i.category == "power_polarity" and i.severity == "error"
        ]
        assert polarity_errors == []

    def test_pin_on_non_power_net_skipped(self, tmp_path: Path):
        """Power pin on a non-power net (e.g. signal net) should be skipped."""
        pins = [("1", "VDD", "power_in")]
        pin_nets = {"1": "SOME_SIGNAL"}
        sch_text = _make_single_ic_schematic("IC:Chip", pins, pin_nets)
        sch_path = tmp_path / "signal_net.kicad_sch"
        sch_path.write_text(sch_text)

        issues = check_power_pin_polarity(str(sch_path))
        polarity_errors = [
            i for i in issues if i.category == "power_polarity" and i.severity == "error"
        ]
        assert polarity_errors == []

    def test_voltage_pattern_net_positive(self, tmp_path: Path):
        """Net names like +5V, +1.8V should be classified as positive."""
        pins = [("1", "GND", "power_in")]
        pin_nets = {"1": "+5V"}
        sch_text = _make_single_ic_schematic("IC:Chip", pins, pin_nets)
        sch_path = tmp_path / "voltage_net.kicad_sch"
        sch_path.write_text(sch_text)

        issues = check_power_pin_polarity(str(sch_path))
        polarity_errors = [
            i for i in issues if i.category == "power_polarity" and i.severity == "error"
        ]
        assert len(polarity_errors) == 1
        assert "GND" in polarity_errors[0].message
        assert "+5V" in polarity_errors[0].message


class TestPowerSymbolFixtures:
    """Tests using power symbols (power:+3.3V etc.) instead of labels."""

    def test_correct_wiring_with_power_symbols(self, tmp_path: Path):
        """VDD on +3.3V power symbol, GND on GND power symbol -- no errors."""
        ic_pins = [
            ("1", "VDD", "power_in"),
            ("2", "GND", "power_in"),
            ("3", "OUT", "output"),
        ]
        pin_power = {
            "1": ("power:+3V3", "+3.3V"),
            "2": ("power:GND", "GND"),
        }
        sch_text = _make_ic_with_power_symbols_schematic(
            "IC:NormalChip",
            ic_pins,
            pin_power,
        )
        sch_path = tmp_path / "correct_power_sym.kicad_sch"
        sch_path.write_text(sch_text)

        issues = check_power_pin_polarity(str(sch_path))
        polarity_errors = [
            i for i in issues if i.category == "power_polarity" and i.severity == "error"
        ]
        assert polarity_errors == []

    def test_reversed_vdd_gnd_with_power_symbols(self, tmp_path: Path):
        """VDD pin wired to GND power symbol should be flagged."""
        ic_pins = [
            ("1", "VDD", "power_in"),
            ("2", "GND", "power_in"),
        ]
        pin_power = {
            "1": ("power:GND", "GND"),  # Reversed -- VDD on GND
            "2": ("power:+3V3", "+3.3V"),  # Reversed -- GND on +3.3V
        }
        sch_text = _make_ic_with_power_symbols_schematic(
            "IC:Oscillator",
            ic_pins,
            pin_power,
        )
        sch_path = tmp_path / "reversed_power_sym.kicad_sch"
        sch_path.write_text(sch_text)

        issues = check_power_pin_polarity(str(sch_path))
        polarity_errors = [
            i for i in issues if i.category == "power_polarity" and i.severity == "error"
        ]
        assert len(polarity_errors) == 2
        messages = [e.message for e in polarity_errors]
        assert any("VDD" in m and "GND" in m for m in messages)
        assert any("GND" in m and "+3.3V" in m for m in messages)

    def test_single_reversed_vcc_with_power_symbol(self, tmp_path: Path):
        """VCC pin wired to GNDD power symbol -- only that pin flagged."""
        ic_pins = [
            ("1", "VCC", "power_in"),
            ("2", "GND", "power_in"),
            ("3", "SDA", "bidirectional"),
        ]
        pin_power = {
            "1": ("power:GNDD", "GNDD"),  # Reversed -- VCC on GNDD
            "2": ("power:GND", "GND"),  # Correct
        }
        sch_text = _make_ic_with_power_symbols_schematic(
            "IC:I2CChip",
            ic_pins,
            pin_power,
        )
        sch_path = tmp_path / "single_reversed_power_sym.kicad_sch"
        sch_path.write_text(sch_text)

        issues = check_power_pin_polarity(str(sch_path))
        polarity_errors = [
            i for i in issues if i.category == "power_polarity" and i.severity == "error"
        ]
        assert len(polarity_errors) == 1
        assert "VCC" in polarity_errors[0].message
        assert "GNDD" in polarity_errors[0].message
        assert "positive supply pin" in polarity_errors[0].message

    def test_multi_power_pins_with_power_symbols(self, tmp_path: Path):
        """Multiple power pins -- only swapped ones reported via power symbols."""
        ic_pins = [
            ("1", "AVDD", "power_in"),
            ("2", "DVDD", "power_in"),
            ("3", "AGND", "power_in"),
            ("4", "DGND", "power_in"),
        ]
        pin_power = {
            "1": ("power:+3V3", "+3.3V"),  # Correct
            "2": ("power:GNDD", "GNDD"),  # Swapped
            "3": ("power:GND", "GND"),  # Correct
            "4": ("power:+5V", "+5V"),  # Swapped
        }
        sch_text = _make_ic_with_power_symbols_schematic(
            "IC:MultiPower",
            ic_pins,
            pin_power,
        )
        sch_path = tmp_path / "multi_power_sym.kicad_sch"
        sch_path.write_text(sch_text)

        issues = check_power_pin_polarity(str(sch_path))
        polarity_errors = [
            i for i in issues if i.category == "power_polarity" and i.severity == "error"
        ]
        assert len(polarity_errors) == 2
        messages = [e.message for e in polarity_errors]
        assert any("DVDD" in m and "GNDD" in m for m in messages)
        assert any("DGND" in m and "+5V" in m for m in messages)


class TestUnresolvedPowerPinWarning:
    """Tests for the warning emitted when power pins have net=None."""

    def test_unresolved_power_pin_emits_warning(self, tmp_path: Path):
        """Power pin with no wire/label should emit a warning."""
        ic_pins = [
            ("1", "VDD", "power_in"),
            ("2", "GND", "power_in"),
            ("3", "OUT", "output"),
        ]
        sch_text = _make_ic_with_unresolved_pins_schematic(
            "IC:Floating",
            ic_pins,
        )
        sch_path = tmp_path / "unresolved_power.kicad_sch"
        sch_path.write_text(sch_text)

        issues = check_power_pin_polarity(str(sch_path))
        warnings = [
            i
            for i in issues
            if i.category == "power_polarity"
            and i.severity == "warning"
            and "no resolved net" in i.message
        ]
        # Both VDD and GND should get warnings
        assert len(warnings) == 2
        warning_msgs = [w.message for w in warnings]
        assert any("VDD" in m for m in warning_msgs)
        assert any("GND" in m for m in warning_msgs)

    def test_unresolved_non_power_pin_no_warning(self, tmp_path: Path):
        """Non-power pins with no net should not emit warnings."""
        ic_pins = [
            ("1", "SDA", "bidirectional"),
            ("2", "SCL", "bidirectional"),
        ]
        sch_text = _make_ic_with_unresolved_pins_schematic(
            "IC:I2C",
            ic_pins,
        )
        sch_path = tmp_path / "unresolved_signal.kicad_sch"
        sch_path.write_text(sch_text)

        issues = check_power_pin_polarity(str(sch_path))
        warnings = [
            i
            for i in issues
            if i.category == "power_polarity"
            and i.severity == "warning"
            and "no resolved net" in i.message
        ]
        assert warnings == []

    def test_unresolved_ambiguous_power_pin_no_warning(self, tmp_path: Path):
        """Power pins with ambiguous names (EP, NC) should not warn."""
        ic_pins = [
            ("1", "EP", "power_in"),
            ("2", "NC", "power_in"),
        ]
        sch_text = _make_ic_with_unresolved_pins_schematic(
            "IC:QFN",
            ic_pins,
        )
        sch_path = tmp_path / "unresolved_ambiguous.kicad_sch"
        sch_path.write_text(sch_text)

        issues = check_power_pin_polarity(str(sch_path))
        warnings = [
            i
            for i in issues
            if i.category == "power_polarity"
            and i.severity == "warning"
            and "no resolved net" in i.message
        ]
        assert warnings == []


# ---------------------------------------------------------------------------
# Rail-name spellings (issue #12104): net names go through the shared
# classifier, so the verdict must not depend on how the rail is spelled.
# ---------------------------------------------------------------------------


def _polarity_issues(tmp_path: Path, pin_name: str, net_name: str) -> list:
    """All ``power_polarity`` issues for one power pin labelled *net_name*."""
    pins = [("1", pin_name, "power_in")]
    sch_path = tmp_path / "rail_spelling.kicad_sch"
    sch_path.write_text(_make_single_ic_schematic("IC:Chip", pins, {"1": net_name}))
    return [i for i in check_power_pin_polarity(str(sch_path)) if i.category == "power_polarity"]


class TestRailNameSpellings:
    """check_power_pin_polarity across rail spellings the old keyword list missed."""

    @pytest.mark.parametrize("net", ["+1.8V", "+1V8", "+3V3A", "VBAT", "VIN", "0V9", "0.9V"])
    def test_gnd_pin_on_positive_supply_flagged(self, tmp_path: Path, net: str):
        issues = _polarity_issues(tmp_path, "GND", net)
        assert [i.severity for i in issues] == ["error"]
        assert "ground pin" in issues[0].message
        assert f"positive net '{net}'" in issues[0].message

    @pytest.mark.parametrize("net", ["GNDPWR", "VSSA", "1V8_GNDPWR", "VIN_GNDPWR", "12V_GROUND"])
    def test_vdd_pin_on_ground_flagged(self, tmp_path: Path, net: str):
        issues = _polarity_issues(tmp_path, "VDD", net)
        assert [i.severity for i in issues] == ["error"]
        assert "positive supply pin" in issues[0].message
        assert f"negative net '{net}'" in issues[0].message

    @pytest.mark.parametrize("pin", ["VSS", "GND"])
    @pytest.mark.parametrize("net", ["-5V", "-3V3", "-12V", "VEE", "VIN_RTN", "0V_ISO", "0V0"])
    def test_ground_pin_on_negative_supply_or_return_not_flagged(
        self, tmp_path: Path, pin: str, net: str
    ):
        """A negative supply or a supply return is not a *positive* rail.

        An empty list also rules out the "no resolved net" warning, so the
        label did resolve and the pin was really compared against *net*.
        """
        assert _polarity_issues(tmp_path, pin, net) == []

    @pytest.mark.parametrize(
        ("supply", "ground"),
        [
            ("VDD-USB", "GND-USB"),
            ("VDD_USB", "GND_USB"),
            ("VDD USB", "GND USB"),
            ("MCU_VDD_1", "MCU_VSS_1"),
            ("MCU_AVDD", "MCU_GNDA"),
            ("ADC_AVCC", "ADC_GNDA"),
            ("RF_DVDD", "RF_GNDD"),
            ("MCU_ADC_VDD", "MCU_ADC_GND"),
            # A literal "/" in a label is not a sheet path.
            ("VDD/USB", "GND/USB"),
            ("VDD{slash}USB", "GND{slash}USB"),
            ("1V8/USB", "GND/1V8"),
        ],
    )
    def test_swapped_pin_pair_on_qualified_rails_flagged(
        self, tmp_path: Path, supply: str, ground: str
    ):
        """A full VDD/GND swap is two errors, however the rails are qualified."""
        pins = [("1", "VDD", "power_in"), ("2", "GND", "power_in")]
        sch_path = tmp_path / "swap.kicad_sch"

        sch_path.write_text(_make_single_ic_schematic("IC:Chip", pins, {"1": ground, "2": supply}))
        messages = [i.message for i in check_power_pin_polarity(str(sch_path))]
        assert len(messages) == 2
        assert any(
            f"U1.VDD (pin 1) is a positive supply pin but connected to negative net '{ground}'" in m
            for m in messages
        )
        assert any(
            f"U1.GND (pin 2) is a ground pin but connected to positive net '{supply}'" in m
            for m in messages
        )

        sch_path.write_text(_make_single_ic_schematic("IC:Chip", pins, {"1": supply, "2": ground}))
        assert check_power_pin_polarity(str(sch_path)) == []

    @pytest.mark.parametrize(
        "net", ["VSS_1", "VSS_A", "VSS-1", "ISO_GND_1", "GND_3.3V", "AGND_3.3V", "VSS_3.3V"]
    )
    def test_vdd_pin_on_qualified_ground_flagged(self, tmp_path: Path, net: str):
        issues = _polarity_issues(tmp_path, "VDD", net)
        assert [i.severity for i in issues] == ["error"]
        assert f"negative net '{net}'" in issues[0].message

    @pytest.mark.parametrize(
        "net",
        [
            "3.3V_GNDA",
            "VIN_GNDD",
            "3.3V_GND_A",
            "VIN_GND_USB",
            "1V8_GNDPWR",
            "VIN_GNDPWR",
            "12V_GROUND",
        ],
    )
    def test_gnd_pin_on_ground_named_after_a_supply_not_flagged(self, tmp_path: Path, net: str):
        """The ground word decides, not the voltage or ``VIN`` before it."""
        assert _polarity_issues(tmp_path, "GND", net) == []

    @pytest.mark.parametrize("net", ["PWR_-12V", "POWER2_-1.8V"])
    def test_gnd_pin_on_signed_voltage_after_prefix(self, tmp_path: Path, net: str):
        """The voltage's own sign decides, also behind a ``PWR_`` prefix."""
        assert _polarity_issues(tmp_path, "GND", net) == []
        positive = net.replace("-", "+")
        assert [i.severity for i in _polarity_issues(tmp_path, "GND", positive)] == ["error"]


class TestRailNameMatchers:
    """The two net-name matchers behind the polarity, I2C, BOOT0, NRST and
    channel-symmetry rules."""

    @pytest.mark.parametrize(
        "net",
        [
            "+3V3",
            "+1.8V",
            "+1V8",
            "+3V3A",
            "3V3",
            "VBAT",
            "VIN",
            "VSYS",
            "VDD_CORE",
            # Label text, not a PCB net name: a leading "/" separates nothing.
            "/+5V",
            "/5V/OUT",
            "VDD-USB",
            "VCC-IO",
            "5V-USB",
            "MCU_VDD_1",
            "VDD USB",
            "MCU_AVDD",
            "SENSOR_DVDD",
            "MCU_IOVDD_1",
            # ADC names what the rail feeds, as in VDD_ADC.
            "MCU_ADC_VDD",
            "PWR_+12V",
            "0V01",
            "10V",
            "+0.90V",
            "V0P9",
            "P0V9",
            "VDD_0V9",
            "PWR_0.9V",
            # VCC/VDD/VBUS are positive, so this hyphen is a separator.
            "VCC-3V3",
            "VDDA-3.3V",
            "VBUS-5V",
            # A "/" inside a label separates words (issue #12154).
            "+5V/USB",
            "+5V{slash}USB",
            "VDD/USB",
            "VDD{slash}USB",
        ],
    )
    def test_positive_supply(self, net: str):
        assert _is_power_positive_net(net)
        assert not _is_power_negative_net(net)

    @pytest.mark.parametrize(
        "net",
        [
            "GND",
            "GNDPWR",
            "VSS",
            "VSSA",
            "AGND",
            "/mcu/GND",
            "VSS_1",
            "VSS_ADC",
            "GND-USB",
            "GND USB",
            "GND_3.3V",
            "MCU_GNDA",
            "3.3V_GNDA",
            "GND/USB",
            "GND/1V8",
            "GND{slash}1V8",
            "1V8/GND",
            "/GND/USB",
        ],
    )
    def test_ground(self, net: str):
        assert _is_power_negative_net(net)
        assert not _is_power_positive_net(net)

    @pytest.mark.parametrize(
        "net",
        [
            "-12V",
            "-5V",
            "-3V3",
            "/psu/-12V",
            "VEE",
            "AVEE",
            "DVEE",
            "PVEE",
            "VEE_ANA",
            "/psu/VEE",
            "VIN_RTN",
            "VIN_RTN1",
            "/psu/VIN_RTN",
            "12V_RET",
            "VIN_RETURN",
            "VOUT_NEG",
            "VOUT_N",
            "VIN-RTN",
            "VOUT-N",
            "VIN RTN",
            "VOUT N",
            "0V",
            "+0V0",
            "/psu/0.00V_ISO",
            "0V0A",
            "V0P0",
            "P0V",
            "VDD_0V0",
            "PWR_0V",
            "POWER2_+0.0V",
            "PWR_-12V",
            "PWR -12V",
            "/psu/POWER2_-1.8V",
            # The hyphen may be a sign here, so the polarity is unknown.
            "PWR-12V",
            "VOUT-5V",
            # A "/" inside a label separates words (issue #12154).
            "VIN{slash}RTN",
            "/psu/VOUT{slash}N",
            "0V{slash}ISO",
            "+5V/RTN",
        ],
    )
    def test_negative_supply_or_return_is_neither(self, net: str):
        """Supplies, but not positive ones -- and not grounds either."""
        assert not _is_power_positive_net(net)
        assert not _is_power_negative_net(net)

    @pytest.mark.parametrize("net", ["VDD_NET", "VIN_NTC", "VDD_N5V"])
    def test_return_guard_matches_whole_words_only(self, net: str):
        assert _is_power_positive_net(net)

    @pytest.mark.parametrize(
        "net",
        [
            "PG_3V3",
            "PG-3V3",
            "3V3_SENSE",
            "3V3_EN",
            "3V3-EN",
            "VBUS_DET",
            "VDD-SENSE",
            "VDD EN",
            "MCU_AVDD_EN",
            "VSS_SENSE",
            "SDA",
            "Net-(R1-Pad2)",
        ],
    )
    def test_signal_is_neither(self, net: str):
        """A signal derived from a rail is not the rail."""
        assert not _is_power_positive_net(net)
        assert not _is_power_negative_net(net)

    def test_single_positive_matcher_definition(self):
        """The I2C rule used to carry its own nested copy of the matcher."""
        assert inspect.getsource(sch_validate).count("def _is_power_positive_net") == 1
