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
from kicad_tools.router.net_class import is_power_rail_name, rail_voltage_from_name
from kicad_tools.validate.rules.led_drive_current import evaluate_led_drive_currents
from tests.test_led_drive_current import _branch, _load_pcb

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
        # A hyphen or slash between two words separates them; it is no sign.
        ("VDD-3V3", 3.3),
        ("+5V-USB", 5.0),
        ("5V-OUT", 5.0),
        ("+5V/USB", 5.0),
        ("+5V{slash}USB", 5.0),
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
        "GND_5V",
        "VSS_5V",
        # A voltage that is not at the head of the name, and free text.
        "VDD_MCU_3V3",
        "5V OUTPUT",
        "12-24V INPUT",
    ],
)
def test_names_that_state_no_voltage(name):
    assert rail_voltage_from_name(name) is None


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
