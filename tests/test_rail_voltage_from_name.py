"""One parser for the voltage a rail name states (issue #12137).

``kct analyze electrical-rating`` and the ``kct check`` LED rule each read a
voltage out of a net name with their own regex, and disagreed: the first
failed a 10 V capacitor on an ``EN_12V`` enable signal and passed one "at
0 V" on an unknown rail, the second left LEDs on ``+3V3_A`` and ``+5V_OUT``
unchecked.  Both now ask
:func:`kicad_tools.router.net_class.rail_voltage_from_name`.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from kicad_tools.analysis import ElectricalRatingAnalyzer, infer_rail_voltage
from kicad_tools.operations.netlist import build_netlist_from_schematic
from kicad_tools.router.net_class import (
    is_power_rail_name,
    is_zero_volt_name,
    rail_voltage_from_name,
)
from kicad_tools.validate.rules.led_drive_current import evaluate_led_drive_currents
from tests.test_led_drive_current import _branch, _fp_two_pad, _load_pcb

CAPS = Path(__file__).parent / "fixtures" / "electrical_rating" / "caps.kicad_sch"

# Every name the two parsers disagreed on, with the one answer.
ISSUE_TABLE = [
    ("EN_12V", None),  # signal; was 12 V to electrical-rating
    ("FB_12V", None),  # signal; was 12 V to electrical-rating
    ("3V3_EN", None),  # signal; was 3.3 V to electrical-rating
    ("1P8V", 1.8),  # was 8 V to electrical-rating
    ("V3P3", 3.3),  # was unknown to electrical-rating
    ("0V", None),  # ground; was a 0 V supply to electrical-rating
    ("+5VA", 5.0),  # was unknown to the LED rule
    ("+3V3_A", 3.3),  # was unknown to the LED rule
    ("+5V_OUT", 5.0),  # was unknown to the LED rule
]


@pytest.mark.parametrize(("name", "expected"), ISSUE_TABLE)
def test_issue_table_through_both_callers(tmp_path, name, expected):
    assert rail_voltage_from_name(name) == expected

    # kct analyze electrical-rating: C1 (rated 16 V) sits between the net and GND.
    sch = tmp_path / "caps.kicad_sch"
    sch.write_text(CAPS.read_text().replace('(label "+12V"', f'(label "{name}"'))
    cap = next(r for r in ElectricalRatingAnalyzer().analyze(sch) if r.reference == "C1")

    # kct check: the net feeds D1 (red, Vf 2.0 V) through R1 = 1k3, back to GND.
    nets = [name, "MID", "GND"]
    _, pcb = _load_pcb(tmp_path, nets, _branch(nets, name, "GND", "A"))
    (led,) = evaluate_led_drive_currents(pcb)

    if expected is None:
        assert (cap.status, cap.reason) == ("SKIP", "unknown rail voltage")
        assert led.status == "not_checked"
        assert led.supply_voltage_v is None
        assert led.current_ma is None
    else:
        assert cap.status == "PASS"
        assert (cap.rail_net, cap.rail_voltage_v) == (name, expected)
        assert led.status in ("ok", "warning")
        assert (led.supply_net, led.supply_voltage_v) == (name, expected)
        assert led.current_ma == pytest.approx(max(0.0, expected - 2.0) / 1.3)


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        # The voltage token leads the name.
        ("+3.3V", 3.3),
        ("3V3", 3.3),
        ("3v3", 3.3),
        ("12V0", 12.0),
        ("+0.9V", 0.9),
        ("-12V", -12.0),
        ("-3V3", -3.3),
        # Analog/digital marker, and words naming what the rail feeds.
        ("+5VD", 5.0),
        ("3V3A", 3.3),
        ("3V3_MCU", 3.3),
        ("5V_USB", 5.0),
        ("12V_IN", 12.0),
        # P / V prefix.
        ("P3V3", 3.3),
        ("P12V_IN", 12.0),
        ("V3V3", 3.3),
        ("V5V0", 5.0),
        ("V1P8", 1.8),
        # Sheet path and padding.
        ("/+5V", 5.0),
        ("/MCU/VCCIO_1.8V", 1.8),
        ("  +5V  ", 5.0),
        # Behind a supply word.
        ("VDD_3V3", 3.3),
        ("VDD3V3", 3.3),
        ("AVDD_3V3", 3.3),
        ("VCCINT_1V0", 1.0),
        ("VIN_12V", 12.0),
        ("+VIN_12V", 12.0),
        ("VSYS_5V", 5.0),
        ("VBUS_20V", 20.0),
        ("PWR_5V", 5.0),
        ("VEE_-5V", -5.0),
        ("PWR_-12V", -12.0),
        ("VDD_3V3_ADC", 3.3),
        # Shared rail rules also separate words at spaces, hyphens and slashes.
        ("5V OUTPUT", 5.0),
        ("VDD 3V3", 3.3),
        ("VDD-3V3", 3.3),
        ("+5V-USB", 5.0),
        ("5V-OUT", 5.0),
        ("+5V/USB", 5.0),
        ("+5V{slash}USB", 5.0),
        ("/12V{slash}OUT", 12.0),
        ("/{slash}+5V", 5.0),  # label "/+5V" on the root sheet
        # An explicit sign settles the polarity that "NEG" leaves open.
        ("-12V_NEG", -12.0),
        # Not rail names to is_power_rail_name, but they do state a voltage.
        ("RAIL_5V", 5.0),
        ("VREG_1V2", 1.2),
        # USB convention.
        ("VBUS", 5.0),
        ("+VBUS", 5.0),
    ],
)
def test_names_that_state_a_voltage(name, expected):
    assert rail_voltage_from_name(name) == expected


@pytest.mark.parametrize(
    "name",
    [
        # No voltage in the name.
        "VCC",
        "VBAT",
        "+VIN",
        "VBUS_FUSED",
        "GND",
        "GNDA",
        "",
        None,
        # Zero volts names a ground, not a supply.
        "0V",
        "+0V",
        "0V0",
        "0.0V",
        "/PWR/0V0",
        # The return of a supply, which may sit at ground.
        "12V_RTN",
        "/5V-RTN",
        "5V RET",
        "+12V_RETURN1",
        "-12V_RTN",
        "12V_NEG",
        "5V_N",
        # A ground named after the supply it returns.
        "12V_GND",
        "+12V_GND",
        "5V_GND",
        "/PSU/12V_AGND",
        "12V-GND",
        "12V GND",
        "+5V_GND_A",  # ground word in the middle makes the polarity unknown
        # KiCad's auto-generated names.
        "Net-(R1-2)",
        "Net-(J1-5V)",
        "unconnected-(U1-5V-Pad3)",
        # A signal derived from a rail, with or without the leading "+".
        "3V3_EN",
        "3V3_PG1",
        "3V3_ADC",
        "P1V8_EN",
        "VOUT_5V_FB",
        "VIN_12V_SENSE",
        "+12V_SENSE",
        "+3V3_EN",
        "3V3-EN",
        "5V EN",
        "VIN-12V-SENSE",
        # A voltage behind a word that is not a supply rail.
        "EN_12V",
        "FB_12V",
        "PG_3V3",
        "TRIGGER_5V",
        "RESET_5V",
        "USB_5V",
        "REF_1V65",
        "USB-5V",
        "/EN{slash}12V",
        "GND_5V",
        "VSS_5V",
        # A voltage that is not at the head of the name, and free text.
        "VDD_MCU_3V3",
        "12-24V INPUT",
    ],
)
def test_names_that_state_no_voltage(name):
    assert rail_voltage_from_name(name) is None


@pytest.mark.parametrize(
    ("name", "zero"),
    [
        *((n, True) for n in ("0V", "+0V", "0.0V", "0V0", "/PWR/0V0", "V0P0", "PWR_0V")),
        *((n, False) for n in ("0V9", "+0.9V", "0V_ISO", "0V_EN", "EN_0V", "GND", "VCC", "", None)),
    ],
)
def test_zero_volt_names(name, zero):
    assert is_zero_volt_name(name) is zero


@pytest.mark.parametrize(
    ("label", "pcb_net", "expected"),
    [
        ("12V/OUT", "/12V{slash}OUT", 12.0),
        ("12V{slash}OUT", "/12V{slash}OUT", 12.0),
        ("/12V", "/{slash}12V", 12.0),
        ("EN/12V", "/EN{slash}12V", None),
    ],
)
def test_slash_in_a_label_through_both_callers(tmp_path, label, pcb_net, expected):
    # The schematic holds the literal label; the PCB holds KiCad's spelling of it.
    sch = tmp_path / "caps.kicad_sch"
    sch.write_text(CAPS.read_text().replace('(label "+12V"', f'(label "{label}"'))
    cap = next(r for r in ElectricalRatingAnalyzer().analyze(sch) if r.reference == "C2")
    led = _led_branch(tmp_path, pcb_net, "MID", "GND", "A")
    assert led.supply_voltage_v == expected
    assert cap.rail_voltage_v == expected
    assert cap.status == ("SKIP" if expected is None else "FAIL")
    assert cap.rail_net == (None if expected is None else label)


@pytest.mark.parametrize(
    ("label", "expected"), [("+12V", 12.0), ("12V/OUT", 12.0), ("EN/12V", None)]
)
def test_sheet_path_in_front_of_a_label_is_not_part_of_it(tmp_path, label, expected):
    # With a child sheet, the netlist writes local labels with their sheet path.
    child = '(kicad_sch (version 20231120) (generator "test") (paper "A4") (lib_symbols))'
    (tmp_path / "child.kicad_sch").write_text(child)
    sheet = """(sheet (at 200 40) (size 20 20) (uuid "00000000-0000-0000-0000-0000000000aa")
      (property "Sheetname" "Child" (at 200 39 0))
      (property "Sheetfile" "child.kicad_sch" (at 200 61 0)))"""
    text = CAPS.read_text().replace('(label "+12V"', f'(label "{label}"').rstrip()
    sch = tmp_path / "caps.kicad_sch"
    sch.write_text(f"{text[:-1]}{sheet})")
    assert build_netlist_from_schematic(sch).qualified_labels[f"/{label}"] == label

    cap = next(r for r in ElectricalRatingAnalyzer().analyze(sch) if r.reference == "C2")
    assert cap.rail_voltage_v == expected
    assert cap.rail_net == (None if expected is None else f"/{label}")


@pytest.mark.parametrize(
    "word",
    [
        *("VDD", "VCC", "VEE", "AVDD", "DVDD", "IOVDD", "VDDA", "VCCIO"),
        *("VBAT", "VIN", "PVIN", "VOUT", "VSYS", "VMOT", "VM", "VUSB", "PWR", "POWER", "+BATT"),
        *("EN", "FB", "PG", "USB", "REF", "LED", "SWD", "UART", "GND", "AGND"),
    ],
)
def test_word_before_the_voltage_follows_the_shared_rail_rules(word):
    """``<word>_3V3`` states 3.3 V exactly when ``<word>`` is itself a supply rail.

    The parser keeps no list of supply words of its own, so it cannot drift
    from :func:`is_power_rail_name`.
    """
    expected = 3.3 if is_power_rail_name(word) else None
    assert rail_voltage_from_name(f"{word}_3V3") == expected


@pytest.mark.parametrize("name", ["-12V", "-3V3", "VEE_-5V", "+5V", "1P8V", "EN_12V", "0V", None])
def test_electrical_rating_reads_the_magnitude(name):
    # A capacitor on -12 V is stressed by 12 V; the LED rule needs the sign.
    volts = rail_voltage_from_name(name)
    assert infer_rail_voltage(name) == (None if volts is None else abs(volts))


def _led_branch(tmp_path, resistor_end, junction, led_end, mid_terminal, extra_resistor=None):
    """Evaluate D1 (red, Vf 2.0 V) behind R1 = 1k3, with *junction* between them."""
    nets = list(dict.fromkeys([resistor_end, junction, led_end]))
    parts = _branch(nets, resistor_end, led_end, mid_terminal, junction=junction)
    if extra_resistor:
        parts.append(
            _fp_two_pad(
                nets,
                fp_name="Resistor_SMD:R_0603",
                ref="R2",
                value="10k",
                net1=extra_resistor[0],
                net2=extra_resistor[1],
            )
        )
    _, pcb = _load_pcb(tmp_path, nets, parts)
    (led,) = evaluate_led_drive_currents(pcb)
    return led


@pytest.mark.parametrize("supply", ["+3V3", "+12V"])
def test_led_returning_to_a_ground_named_after_a_supply(tmp_path, supply):
    # "12V_GND" read as 12 V gave a false 0 mA warning with 12V_GND as the supply.
    led = _led_branch(tmp_path, supply, "MID", "12V_GND", "A")
    assert led.status == "not_checked"
    assert led.reason.startswith("return path on net '12V_GND' could not be resolved")
    assert led.supply_net is None


@pytest.mark.parametrize("return_net", ["/5V-RTN", "5V_RTN", "5V_RET", "5V RETURN"])
def test_led_return_named_after_a_supply_is_not_read_as_that_supply(tmp_path, return_net):
    # Read as +5 V, this return gave an "ok" at 7 V across the branch.
    led = _led_branch(tmp_path, "+12V", "MID", return_net, "A")
    assert led.status == "not_checked"
    assert led.reason.startswith("return path on net")


@pytest.mark.parametrize("ground", ["0V", "0V0", "+0V", "0.0V", "/PWR/0V0"])
@pytest.mark.parametrize("high_side", [True, False])
def test_led_returning_to_a_zero_volt_net_is_checked(tmp_path, ground, high_side):
    ends = ("+5V", "MID", ground, "A") if high_side else (ground, "MID", "+5V", "K")
    led = _led_branch(tmp_path, *ends)
    assert (led.status, led.supply_net) == ("warning", "+5V")
    assert led.current_ma == pytest.approx(3.0 / 1.3)


@pytest.mark.parametrize(
    ("supply", "junction", "current_ma"),
    [
        ("+3V3", "3V3_LED", 1.0),
        ("+3V3", "3V3 LED", 1.0),
        ("+3V3", "3V3_LED_A", 1.0),
        ("+3V3", "+5V_LED", 1.0),  # "5 V good" indicator powered from 3.3 V
        ("+5V", "+5V_LED", 3.0 / 1.3),
        ("+5V", "+5V-LED", 3.0 / 1.3),
        ("+5V", "+5V{slash}LED", 3.0 / 1.3),
    ],
)
@pytest.mark.parametrize("high_side", [True, False])
def test_led_junction_named_after_its_rail_is_checked(
    tmp_path, supply, junction, current_ma, high_side
):
    # The name states a voltage, but the net is the LED side of R1, not a supply.
    ends = (supply, junction, "GND", "A") if high_side else ("GND", junction, supply, "K")
    led = _led_branch(tmp_path, *ends)
    assert (led.resistor_ref, led.mid_net, led.supply_net) == ("R1", junction, supply)
    assert led.current_ma == pytest.approx(current_ma)


@pytest.mark.parametrize(
    ("rail", "mid_terminal", "current_ma"),
    [("+5V_OUT", "K", 3.0 / 1.3), ("-5V_OUT", "A", 3.0 / 1.3)],
)
def test_bleeder_on_a_supply_is_not_the_led_resistor(tmp_path, rail, mid_terminal, current_ma):
    # R2 from the supply to ground cannot carry the LED current; R1 does.
    led = _led_branch(tmp_path, "GND", "MID", rail, mid_terminal, extra_resistor=(rail, "GND"))
    assert (led.resistor_ref, led.supply_net) == ("R1", rail)
    assert led.current_ma == pytest.approx(current_ma)


@pytest.mark.parametrize("rail", ["+3V3", "VDD_3V3", "+3V3A", "VBUS"])
def test_net_whose_name_ends_with_its_voltage_is_a_supply(tmp_path, rail):
    # Same parts as a junction, but the name is a plain rail: D1 has no resistor.
    led = _led_branch(tmp_path, "+12V", rail, "GND", "A")
    assert (led.status, led.reason) == ("not_checked", "no series resistor found")
