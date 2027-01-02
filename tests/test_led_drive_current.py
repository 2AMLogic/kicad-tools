"""Tests for the LED drive-current advisory check (``led_drive_current``).

Covers Issue #11680 acceptance criteria and edge cases:
- 330 ohm series resistor on a 3.3 V red LED reports ~3.94 mA (Vf=2.0 V default),
  warns against the 1 mA target, reports resistor/LED power, and suggests 1.3 kOhm.
- Per-reference overrides (``bright: true``, per-ref ``target_ma``, ``vf``) and
  footprint properties suppress or retarget warnings.
- Unresolvable LEDs (no single series resistor, unknown supply net voltage,
  GPIO-driven with unknown/ambiguous I/O supply, multi-pin RGB, unparseable R,
  unconnected pad, shared LED node) emit ``led_drive_current_unchecked`` info
  findings listing "not checked" with the reason, never silently skipped.
- Registration in ``CHECK_CATEGORIES``, ``DRCChecker.CHECK_ALL_METHODS``,
  ``DRCChecker.RULE_CATEGORY``, ``NON_GATING_RULE_PREFIXES``, and ``kct check``
  CLI (``--only``, ``--skip``, ``--strict``, ``.kicad-tools.toml``, waivers).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from kicad_tools.cli import check_cmd
from kicad_tools.router.net_class import rail_voltage_from_name
from kicad_tools.schema.pcb import PCB
from kicad_tools.validate import DRCChecker
from kicad_tools.validate.known_warnings import NON_GATING_RULE_PREFIXES
from kicad_tools.validate.rules.led_drive_current import (
    DEFAULT_TARGET_MA,
    DEFAULT_TOLERANCE,
    LED_DRIVE_CURRENT_RULE_ID,
    LED_DRIVE_CURRENT_UNCHECKED_RULE_ID,
    LedDriveCurrentConfig,
    LedDriveCurrentRule,
    LedOverride,
    evaluate_led_drive_currents,
    nearest_e24,
    parse_current_ma,
    parse_resistance_ohms,
)


def _pcb_text(
    nets: list[str],
    footprints: list[str],
) -> str:
    net_lines = ['  (net 0 "")'] + [f'  (net {idx} "{name}")' for idx, name in enumerate(nets, 1)]
    return "\n".join(
        [
            "(kicad_pcb",
            "  (version 20240108)",
            '  (generator "pcbnew")',
            '  (generator_version "8.0")',
            "  (general (thickness 1.6))",
            '  (paper "A4")',
            "  (layers",
            '    (0 "F.Cu" signal)',
            '    (31 "B.Cu" signal)',
            '    (36 "B.SilkS" user "B.Silkscreen")',
            '    (37 "F.SilkS" user "F.Silkscreen")',
            '    (38 "B.Mask" user)',
            '    (39 "F.Mask" user)',
            '    (44 "Edge.Cuts" user)',
            '    (46 "B.CrtYd" user "B.Courtyard")',
            '    (47 "F.CrtYd" user "F.Courtyard")',
            '    (48 "B.Fab" user)',
            '    (49 "F.Fab" user)',
            "  )",
            "  (setup (pad_to_mask_clearance 0))",
            *net_lines,
            "  (gr_rect (start 0 0) (end 40 30)",
            "    (stroke (width 0.1) (type default)) (fill none)",
            '    (layer "Edge.Cuts"))',
            *footprints,
            ")",
            "",
        ]
    )


def _net_index(nets: list[str], name: str) -> int:
    if not name:
        return 0
    return nets.index(name) + 1


def _fp_two_pad(
    nets: list[str],
    *,
    fp_name: str,
    ref: str,
    value: str,
    net1: str,
    net2: str,
    pos: tuple[float, float] = (10.0, 10.0),
    properties: dict[str, str] | None = None,
    description: str = "",
    dnp: bool = False,
) -> str:
    n1 = _net_index(nets, net1)
    n2 = _net_index(nets, net2)
    extra_props = []
    for k, v in (properties or {}).items():
        extra_props.append(f'    (property "{k}" "{v}" (at 0 0 0) (layer "F.Fab") (hide yes))')
    desc_line = f'    (descr "{description}")' if description else ""
    attr_line = "    (attr smd dnp)" if dnp else "    (attr smd)"
    lines = [
        f'  (footprint "{fp_name}"',
        '    (layer "F.Cu")',
        f"    (at {pos[0]} {pos[1]})",
        desc_line,
        f'    (property "Reference" "{ref}" (at 0 -1.5 0) (layer "F.SilkS"))',
        f'    (property "Value" "{value}" (at 0 1.5 0) (layer "F.Fab"))',
        *extra_props,
        attr_line,
        f'    (pad "1" smd roundrect (at -0.8 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask") (net {n1} "{net1}"))',
        f'    (pad "2" smd roundrect (at 0.8 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask") (net {n2} "{net2}"))',
        "  )",
    ]
    return "\n".join(line for line in lines if line)


def _fp_multi_pad(
    nets: list[str],
    *,
    fp_name: str,
    ref: str,
    value: str,
    pads: list[tuple[str, str, str, str]],
    pos: tuple[float, float] = (20.0, 15.0),
) -> str:
    """pads: list of (pad_num, net_name, pinfunction, pintype)."""
    pad_lines = []
    for idx, (num, net_name, pinfn, pintype) in enumerate(pads):
        ni = _net_index(nets, net_name)
        fn_part = f' (pinfunction "{pinfn}")' if pinfn else ""
        pt_part = f' (pintype "{pintype}")' if pintype else ""
        pad_lines.append(
            f'    (pad "{num}" smd rect (at {idx * 1.0:.1f} 0) (size 0.5 0.8) '
            f'(layers "F.Cu" "F.Paste" "F.Mask") (net {ni} "{net_name}"){fn_part}{pt_part})'
        )
    return "\n".join(
        [
            f'  (footprint "{fp_name}"',
            '    (layer "F.Cu")',
            f"    (at {pos[0]} {pos[1]})",
            f'    (property "Reference" "{ref}" (at 0 -2 0) (layer "F.SilkS"))',
            f'    (property "Value" "{value}" (at 0 2 0) (layer "F.Fab"))',
            "    (attr smd)",
            *pad_lines,
            "  )",
        ]
    )


def _load_pcb(
    tmp_path: Path, nets: list[str], footprints: list[str], name: str = "board.kicad_pcb"
) -> tuple[Path, PCB]:
    path = tmp_path / name
    path.write_text(_pcb_text(nets, footprints))
    return path, PCB.load(str(path))


class TestHelpers:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("330", 330.0),
            ("330R", 330.0),
            ("330Ω", 330.0),
            ("330 ohm", 330.0),
            ("4R7", 4.7),
            ("1k", 1000.0),
            ("1.3k", 1300.0),
            ("1k2", 1200.0),
            ("4K7", 4700.0),
            ("10kΩ", 10000.0),
            ("1.5M", 1_500_000.0),
            ("1 MΩ", 1e6),
            ("1 mΩ", 1e-3),
            ("1 MOhm", 1e6),
            ("1 mohm", 1e-3),
            ("330R 1%", 330.0),
            ("1.2k 0603 1%", 1200.0),
            # Shunt spellings (Issue #12101): a leading R0 is the decimal point.
            ("R005", 0.005),
            ("R010", 0.01),
            ("R005 1% 2W", 0.005),
            ("5mR", 0.005),
            ("10m 1% 1W", 0.01),
            (".5R", 0.5),
            # The unit survives whatever separates it from a rating.
            ("200 mohm, 1% 1W", 0.2),
            ("5 mΩ, 1%", 0.005),
            ("1 kΩ, 1%", 1000.0),
            ("4k7, 1%", 4700.0),
            ("R005, 1%", 0.005),
            ("10k±1%", 10_000.0),
            ("0.1R/1W", 0.1),
            ("0.1R / 1W", 0.1),
            ("0.1R/2512", 0.1),
            ("0.1R/1%/1/4W", 0.1),
            ("1k3;1/10 W", 1300.0),
            ("330 3/4W", 330.0),
            ("R005 1% / 1/4 W", 0.005),
            ("R005, 50ppm/°C", 0.005),
            ("1k3;330 mW", 1300.0),
            ("1k3, 1206", 1300.0),
            # Compact ratings: no space before the sign, no leading zero.
            ("5 mohm+/-1%", 0.005),
            ("5 mohm/.5W", 0.005),
            ("5 mohm/3A", 0.005),
            ("5 mohm/50ppm", 0.005),
            # A bare number is ohms when a rating or package size follows it.
            ("10 1%", 10.0),
            ("10, 1%", 10.0),
            ("10 +/-5%", 10.0),
            ("330 0603", 330.0),
            ("330 0603 1%", 330.0),
            ("330 250mW", 330.0),
            ("330 .5W", 330.0),
            ("1 1/4W", 1.0),
        ],
    )
    def test_parse_resistance_ohms(self, raw: str, expected: float) -> None:
        assert parse_resistance_ohms(raw) == pytest.approx(expected)

    # ``R1`` / ``R10`` read as a reference or a placeholder as easily as a
    # shunt marking, so only the leading-zero form is a value (Issue #12101).
    @pytest.mark.parametrize("raw", ["", "TBD", "DNP", "LED", "100nF", "R1", "R10", "R100", "R0"])
    def test_parse_resistance_invalid_returns_none(self, raw: str) -> None:
        assert parse_resistance_ohms(raw) is None

    @pytest.mark.parametrize(
        "raw",
        [
            "10 nF",
            "1 µF",
            "10 mH",
            "3.3 V",
            "10 W",
            "1 Meg",
            "5 milliohm",
            "330 DNP",
            "1/4W",
            "10k/10k",
            "4,7k",
            "0,005R",
            "10 000",
            "5e-3R",
        ],
    )
    def test_parse_resistance_never_drops_what_it_cannot_read(self, raw: str) -> None:
        """An unknown unit gives None, not the number in front of it."""
        assert parse_resistance_ohms(raw) is None

    @pytest.mark.parametrize(
        "raw",
        [
            "1k3/4.7k",
            "1k3 / 4.7k",
            "1k3/4700 Ω",
            "1k3 / 4700 Ω",
            "1k3/4700",
            "1k3/1206 Ω",  # a chip size, but the unit makes it a value
            "330 1206 Ω",
            "1k3, 4.7k",
            "1k3;4k7",
            "1k3 1% / 4k7 1%",
            "1k3/1%/4700",
            "R005/R010",
            "R005,R010",
            "1k3;330",
            "1k3 (1%, 4k7)",
            "R005/1%,R010",
            "330 0603 / R010",
            "330 330/1%",
            "1k3, .5",
            "1k3, 1206 Ω",
            "1k3, 1206.5",  # only the integer 1206 is a package
        ],
    )
    def test_parse_resistance_rejects_a_second_resistance(self, raw: str) -> None:
        """Two resistances give None, not whichever comes first."""
        assert parse_resistance_ohms(raw) is None

    @pytest.mark.parametrize("separator", ["/", ",", ";"])
    @pytest.mark.parametrize("second", ["330", "R010", "4k7", "5 mΩ"])
    def test_parse_resistance_rejects_second_value_after_tolerance(
        self, separator: str, second: str
    ) -> None:
        assert parse_resistance_ohms(f"R005 1% {separator} {second} 1%") is None

    @pytest.mark.parametrize("separator", ["/", ",", ";"])
    @pytest.mark.parametrize("second", ["330", "1", "R010", "4k7"])
    @pytest.mark.parametrize("rating", ["1%", "±1%", "1W", "50V", "3A", "100ppm", "0603"])
    def test_parse_resistance_rejects_second_value_before_slash_rating(
        self, separator: str, second: str, rating: str
    ) -> None:
        """330/1% is a second resistance, not a fractional tolerance."""
        assert parse_resistance_ohms(f"1k3{separator}{second}/{rating}") is None

    def test_parse_resistance_keeps_milli_and_mega_apart(self) -> None:
        assert parse_resistance_ohms("10m") == pytest.approx(0.01)
        assert parse_resistance_ohms("10M") == pytest.approx(10e6)

    @pytest.mark.parametrize(
        "raw",
        ["500uA", "500UA", "500\u00b5A", "500\u03bcA", "500\u039cA", "500 u", "500\u00b5"],
    )
    def test_parse_current_microamp_spellings_agree(self, raw: str) -> None:
        # Every spelling the regex accepts must scale to 0.5 mA (micro sign
        # U+00B5, Greek mu U+03BC/U+039C, ASCII u in either case).
        assert parse_current_ma(raw) == pytest.approx(0.5)

    @pytest.mark.parametrize(
        ("raw", "expected"), [("4mA", 4.0), ("4MA", 4.0), ("4", 4.0), ("0.5A", 500.0)]
    )
    def test_parse_current_other_units(self, raw: str, expected: float) -> None:
        assert parse_current_ma(raw) == pytest.approx(expected)

    def test_nearest_e24(self) -> None:
        assert nearest_e24(1300.0) == pytest.approx(1300.0)
        assert nearest_e24(1240.0) == pytest.approx(1200.0)
        assert nearest_e24(1260.0) == pytest.approx(1300.0)
        assert nearest_e24(3000.0) == pytest.approx(3000.0)
        assert nearest_e24(330.0) == pytest.approx(330.0)


@pytest.mark.parametrize("with_resistor", [True, False])
def test_native_component_class_identifies_led(tmp_path, capsys, with_resistor):
    nets = ["+3.3V", "MID", "GND"]
    diode = """(footprint "Diode_SMD:D_0603"
      (layer "F.Cu") (at 20 10)
      (property "Reference" "D1") (property "Value" "LTST-C191KRKT")
      (property "Color" "Red")
      (component_classes (class "Front panel") (class "LED"))
      (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 3 "GND") (pinfunction "K"))
      (pad "2" smd rect (at 2 0) (size 1 1) (layers "F.Cu") (net 2 "MID") (pinfunction "A"))
    )"""
    parts = [diode]
    if with_resistor:
        parts.append(
            _fp_two_pad(
                nets,
                fp_name="Resistor_SMD:R_0603",
                ref="R1",
                value="330",
                net1="+3.3V",
                net2="MID",
            )
        )
    path, _ = _load_pcb(tmp_path, nets, parts)
    rc = check_cmd.main(
        [str(path), "--drc-only", "--only", "led_drive_current", "--strict", "--format", "json"]
    )
    (ev,) = json.loads(capsys.readouterr().out)["led_evaluations"]
    assert ev["reference"] == "D1"
    if with_resistor:
        assert rc == 2
        assert ev["status"] == "warning"
        assert ev["current_ma"] == pytest.approx(3.9394)
    else:
        assert rc == 0
        assert ev["status"] == "not_checked"
        assert ev["reason"] == "no series resistor found"


class TestDefaultFixtureAndCurrentMath:
    """Acceptance criterion 1: 330 ohm on 3.3 V red indicator warns and suggests ~1.3 kOhm."""

    def test_330r_on_3v3_red_indicator_warns_and_suggests_e24(self, tmp_path: Path) -> None:
        nets = ["+3.3V", "LED_A", "GND"]
        fps = [
            _fp_two_pad(
                nets,
                fp_name="Resistor_SMD:R_0603_1608Metric",
                ref="R1",
                value="330",
                net1="+3.3V",
                net2="LED_A",
                pos=(10.0, 10.0),
            ),
            _fp_two_pad(
                nets,
                fp_name="LED_SMD:LED_0603_1608Metric",
                ref="D1",
                value="Red",
                net1="GND",
                net2="LED_A",
                pos=(15.0, 10.0),
            ),
        ]
        _, pcb = _load_pcb(tmp_path, nets, fps)

        evals = evaluate_led_drive_currents(pcb)
        assert len(evals) == 1
        ev = evals[0]
        assert ev.reference == "D1"
        assert ev.status == "warning"
        assert ev.resistor_ref == "R1"
        assert ev.resistance_ohms == pytest.approx(330.0)
        assert ev.supply_voltage_v == pytest.approx(3.3)
        assert ev.vf_v == pytest.approx(2.0)
        assert "default" in (ev.vf_source or "").lower()
        assert "red" in (ev.vf_source or "").lower()
        assert ev.current_ma == pytest.approx(3.9394, abs=0.02)
        assert ev.power_resistor_mw == pytest.approx(5.121, abs=0.05)
        assert ev.power_led_mw == pytest.approx(7.879, abs=0.05)
        assert ev.suggested_e24_ohms == pytest.approx(1300.0)

        results = LedDriveCurrentRule().check(pcb, None)
        assert results.warning_count == 1
        assert results.error_count == 0
        v = results.violations[0]
        assert v.rule_id == LED_DRIVE_CURRENT_RULE_ID
        assert v.severity == "warning"
        assert v.items == ("D1", "R1")
        assert v.actual_value == pytest.approx(3.939, abs=0.01)
        assert v.required_value == pytest.approx(DEFAULT_TARGET_MA)
        assert "3.94 mA" in v.message
        assert "1.3 kΩ" in v.message
        assert "2.0 V" in v.message
        assert "default" in v.message.lower()

    def test_1k3_on_3v3_red_indicator_passes(self, tmp_path: Path) -> None:
        nets = ["+3.3V", "LED_A", "GND"]
        fps = [
            _fp_two_pad(
                nets,
                fp_name="Resistor_SMD:R_0603_1608Metric",
                ref="R1",
                value="1.3k",
                net1="+3.3V",
                net2="LED_A",
            ),
            _fp_two_pad(
                nets,
                fp_name="LED_SMD:LED_0603_1608Metric",
                ref="D1",
                value="Red",
                net1="GND",
                net2="LED_A",
            ),
        ]
        _, pcb = _load_pcb(tmp_path, nets, fps)
        results = LedDriveCurrentRule().check(pcb, None)
        assert results.violations == []
        evals = evaluate_led_drive_currents(pcb)
        assert len(evals) == 1
        assert evals[0].status == "ok"
        assert evals[0].current_ma == pytest.approx(1.0, abs=0.01)

    def test_low_side_series_resistor_resolves(self, tmp_path: Path) -> None:
        nets = ["3V3", "LED_K", "GND"]
        fps = [
            _fp_two_pad(
                nets,
                fp_name="LED_SMD:LED_0603_1608Metric",
                ref="LED1",
                value="RED",
                net1="LED_K",
                net2="3V3",
            ),
            _fp_two_pad(
                nets,
                fp_name="Resistor_SMD:R_0603_1608Metric",
                ref="R2",
                value="330R",
                net1="LED_K",
                net2="GND",
            ),
        ]
        _, pcb = _load_pcb(tmp_path, nets, fps)
        results = LedDriveCurrentRule().check(pcb, None)
        assert len(results.violations) == 1
        assert results.violations[0].rule_id == LED_DRIVE_CURRENT_RULE_ID
        assert results.violations[0].actual_value == pytest.approx(3.939, abs=0.01)

    def test_underdriven_and_below_vf_warn(self, tmp_path: Path) -> None:
        nets = ["+3.3V", "+1.8V", "MID1", "MID2", "GND"]
        fps = [
            _fp_two_pad(
                nets,
                fp_name="Resistor_SMD:R_0603_1608Metric",
                ref="R1",
                value="10k",
                net1="+3.3V",
                net2="MID1",
            ),
            _fp_two_pad(
                nets,
                fp_name="LED_SMD:LED_0603_1608Metric",
                ref="D1",
                value="Red",
                net1="GND",
                net2="MID1",
            ),
            _fp_two_pad(
                nets,
                fp_name="Resistor_SMD:R_0603_1608Metric",
                ref="R2",
                value="330",
                net1="+1.8V",
                net2="MID2",
            ),
            _fp_two_pad(
                nets,
                fp_name="LED_SMD:LED_0603_1608Metric",
                ref="D2",
                value="Red",
                net1="GND",
                net2="MID2",
            ),
        ]
        _, pcb = _load_pcb(tmp_path, nets, fps)
        results = LedDriveCurrentRule().check(pcb, None)
        assert results.warning_count == 2
        by_ref = {v.items[0]: v for v in results.violations}
        assert "below target" in by_ref["D1"].message
        assert "1.3 kΩ" in by_ref["D1"].message
        assert "0.00 mA" in by_ref["D2"].message
        assert "will not light" in by_ref["D2"].message.lower()


class TestColourAndVfResolution:
    @pytest.mark.parametrize(
        ("value", "expected_vf", "token"),
        [
            ("Red", 2.0, "red"),
            ("Amber", 2.0, "amber"),
            ("Yellow", 2.0, "yellow"),
            ("Green", 2.1, "green"),
            ("InGaN Green", 3.0, "ingan"),
            ("Blue", 3.0, "blue"),
            ("White", 3.0, "white"),
            ("Infrared", 1.2, "ir"),
            ("LED", 2.0, "unspecified"),
        ],
    )
    def test_colour_vf_defaults(
        self, tmp_path: Path, value: str, expected_vf: float, token: str
    ) -> None:
        nets = ["+5V", "MID", "GND"]
        fps = [
            _fp_two_pad(
                nets,
                fp_name="Resistor_SMD:R_0603_1608Metric",
                ref="R1",
                value="1k",
                net1="+5V",
                net2="MID",
            ),
            _fp_two_pad(
                nets,
                fp_name="LED_SMD:LED_0603_1608Metric",
                ref="D1",
                value=value,
                net1="GND",
                net2="MID",
            ),
        ]
        _, pcb = _load_pcb(tmp_path, nets, fps)
        ev = evaluate_led_drive_currents(pcb)[0]
        assert ev.vf_v == pytest.approx(expected_vf)
        assert token in (ev.vf_source or "").lower()

    def test_footprint_vf_property_overrides_colour_default(self, tmp_path: Path) -> None:
        nets = ["+3.3V", "MID", "GND"]
        fps = [
            _fp_two_pad(
                nets,
                fp_name="Resistor_SMD:R_0603_1608Metric",
                ref="R1",
                value="330",
                net1="+3.3V",
                net2="MID",
            ),
            _fp_two_pad(
                nets,
                fp_name="LED_SMD:LED_0603_1608Metric",
                ref="D1",
                value="Green",
                net1="GND",
                net2="MID",
                properties={"Vf": "2.95V"},
            ),
        ]
        _, pcb = _load_pcb(tmp_path, nets, fps)
        ev = evaluate_led_drive_currents(pcb)[0]
        assert ev.vf_v == pytest.approx(2.95)
        assert "property" in (ev.vf_source or "").lower()
        assert ev.current_ma == pytest.approx((3.3 - 2.95) / 330.0 * 1000.0, abs=0.01)
        assert ev.status == "ok"


class TestOverrides:
    """Acceptance criterion 2: An LED with an override is not flagged."""

    def test_bright_override_suppresses_warning(self, tmp_path: Path) -> None:
        nets = ["+3.3V", "MID", "GND"]
        fps = [
            _fp_two_pad(
                nets,
                fp_name="Resistor_SMD:R_0603_1608Metric",
                ref="R1",
                value="330",
                net1="+3.3V",
                net2="MID",
            ),
            _fp_two_pad(
                nets,
                fp_name="LED_SMD:LED_0603_1608Metric",
                ref="D1",
                value="Red",
                net1="GND",
                net2="MID",
            ),
        ]
        _, pcb = _load_pcb(tmp_path, nets, fps)
        cfg = LedDriveCurrentConfig(overrides={"D1": LedOverride(bright=True)})
        results = LedDriveCurrentRule(config=cfg).check(pcb, None)
        assert results.violations == []
        ev = evaluate_led_drive_currents(pcb, config=cfg)[0]
        assert ev.status == "overridden"

    @pytest.mark.parametrize("target", ["500uA", "500\u00b5A", "500\u03bcA", "500UA"])
    def test_microamp_footprint_target_spellings_agree(self, tmp_path: Path, target: str) -> None:
        # 3.3 V through 2.6k into a red LED is ~0.5 mA: on target for a 500 uA
        # indicator whatever the spelling of the prefix (was 500 mA for U+00B5).
        nets = ["+3.3V", "MID", "GND"]
        fps = [
            _fp_two_pad(
                nets,
                fp_name="Resistor_SMD:R_0603_1608Metric",
                ref="R1",
                value="2k6",
                net1="+3.3V",
                net2="MID",
            ),
            _fp_two_pad(
                nets,
                fp_name="LED_SMD:LED_0603_1608Metric",
                ref="D1",
                value="Red",
                net1="GND",
                net2="MID",
                properties={"KCT_LED_Target_mA": target},
            ),
        ]
        _, pcb = _load_pcb(tmp_path, nets, fps)
        results = LedDriveCurrentRule().check(pcb, None)
        assert results.violations == []

    def test_per_ref_target_override_allows_higher_current(self, tmp_path: Path) -> None:
        nets = ["+3.3V", "MID", "GND"]
        fps = [
            _fp_two_pad(
                nets,
                fp_name="Resistor_SMD:R_0603_1608Metric",
                ref="R1",
                value="330",
                net1="+3.3V",
                net2="MID",
            ),
            _fp_two_pad(
                nets,
                fp_name="LED_SMD:LED_0603_1608Metric",
                ref="D1",
                value="Red",
                net1="GND",
                net2="MID",
            ),
        ]
        _, pcb = _load_pcb(tmp_path, nets, fps)
        cfg = LedDriveCurrentConfig(overrides={"D1": LedOverride(target_ma=4.0)})
        results = LedDriveCurrentRule(config=cfg).check(pcb, None)
        assert results.violations == []

        # Still flags if per-ref target is far from actual current
        cfg_high = LedDriveCurrentConfig(overrides={"D1": LedOverride(target_ma=15.0)})
        results_high = LedDriveCurrentRule(config=cfg_high).check(pcb, None)
        assert results_high.warning_count == 1
        assert results_high.violations[0].required_value == pytest.approx(15.0)

    def test_footprint_property_overrides_work(self, tmp_path: Path) -> None:
        nets = ["+3.3V", "M1", "M2", "GND"]
        fps = [
            _fp_two_pad(
                nets,
                fp_name="Resistor_SMD:R_0603_1608Metric",
                ref="R1",
                value="100",
                net1="+3.3V",
                net2="M1",
            ),
            _fp_two_pad(
                nets,
                fp_name="LED_SMD:LED_0603_1608Metric",
                ref="D1",
                value="White",
                net1="GND",
                net2="M1",
                properties={"KCT_LED_Bright": "true"},
            ),
            _fp_two_pad(
                nets,
                fp_name="Resistor_SMD:R_0603_1608Metric",
                ref="R2",
                value="330",
                net1="+3.3V",
                net2="M2",
            ),
            _fp_two_pad(
                nets,
                fp_name="LED_SMD:LED_0603_1608Metric",
                ref="D2",
                value="Red",
                net1="GND",
                net2="M2",
                properties={"KCT_LED_Target_mA": "4.0"},
            ),
        ]
        _, pcb = _load_pcb(tmp_path, nets, fps)
        results = LedDriveCurrentRule().check(pcb, None)
        assert results.violations == []


class TestSupplyResolutionAndGpio:
    def test_net_voltage_map_resolves_vcc(self, tmp_path: Path) -> None:
        nets = ["VCC", "MID", "GND"]
        fps = [
            _fp_two_pad(
                nets,
                fp_name="Resistor_SMD:R_0603_1608Metric",
                ref="R1",
                value="330",
                net1="VCC",
                net2="MID",
            ),
            _fp_two_pad(
                nets,
                fp_name="LED_SMD:LED_0603_1608Metric",
                ref="D1",
                value="Red",
                net1="GND",
                net2="MID",
            ),
        ]
        _, pcb = _load_pcb(tmp_path, nets, fps)
        cfg = LedDriveCurrentConfig(net_voltages={"VCC": 3.3})
        results = LedDriveCurrentRule(config=cfg).check(pcb, None)
        assert results.warning_count == 1
        assert results.violations[0].rule_id == LED_DRIVE_CURRENT_RULE_ID
        assert results.violations[0].actual_value == pytest.approx(3.939, abs=0.01)

    def test_active_high_gpio_uses_ic_supply_rail(self, tmp_path: Path) -> None:
        nets = ["+3.3V", "GPIO_LED", "LED_A", "GND"]
        fps = [
            _fp_multi_pad(
                nets,
                fp_name="Package_QFP:LQFP-32",
                ref="U1",
                value="STM32",
                pads=[
                    ("1", "+3.3V", "VDD", "power_in"),
                    ("2", "GND", "VSS", "power_in"),
                    ("3", "GPIO_LED", "PA0", "bidirectional"),
                ],
            ),
            _fp_two_pad(
                nets,
                fp_name="Resistor_SMD:R_0603_1608Metric",
                ref="R1",
                value="330",
                net1="GPIO_LED",
                net2="LED_A",
            ),
            _fp_two_pad(
                nets,
                fp_name="LED_SMD:LED_0603_1608Metric",
                ref="D1",
                value="Red",
                net1="GND",
                net2="LED_A",
            ),
        ]
        _, pcb = _load_pcb(tmp_path, nets, fps)
        results = LedDriveCurrentRule().check(pcb, None)
        assert results.warning_count == 1
        v = results.violations[0]
        assert v.rule_id == LED_DRIVE_CURRENT_RULE_ID
        assert v.actual_value == pytest.approx(3.939, abs=0.01)
        assert "U1" in v.message

    def test_active_low_gpio_sink_resolves_supply_rail(self, tmp_path: Path) -> None:
        nets = ["+3.3V", "LED_A", "LED_CTRL", "GND"]
        fps = [
            _fp_multi_pad(
                nets,
                fp_name="Package_QFP:LQFP-32",
                ref="U1",
                value="MCU",
                pads=[
                    ("1", "+3.3V", "VDD", "power_in"),
                    ("2", "GND", "VSS", "power_in"),
                    ("3", "LED_CTRL", "PB0", "bidirectional"),
                ],
            ),
            _fp_two_pad(
                nets,
                fp_name="Resistor_SMD:R_0603_1608Metric",
                ref="R1",
                value="330",
                net1="+3.3V",
                net2="LED_A",
            ),
            _fp_two_pad(
                nets,
                fp_name="LED_SMD:LED_0603_1608Metric",
                ref="D1",
                value="Red",
                net1="LED_CTRL",
                net2="LED_A",
            ),
        ]
        _, pcb = _load_pcb(tmp_path, nets, fps)
        results = LedDriveCurrentRule().check(pcb, None)
        assert results.warning_count == 1
        assert results.violations[0].rule_id == LED_DRIVE_CURRENT_RULE_ID
        assert results.violations[0].actual_value == pytest.approx(3.939, abs=0.01)


class TestUnresolvableNotChecked:
    """Acceptance criterion 3: unresolvable LEDs are listed as 'not checked' with a reason."""

    def test_unknown_rail_voltage_is_not_checked(self, tmp_path: Path) -> None:
        nets = ["VCC", "LED_A", "GND"]
        fps = [
            _fp_two_pad(
                nets,
                fp_name="Resistor_SMD:R_0603_1608Metric",
                ref="R1",
                value="330",
                net1="VCC",
                net2="LED_A",
            ),
            _fp_two_pad(
                nets,
                fp_name="LED_SMD:LED_0603_1608Metric",
                ref="D1",
                value="Red",
                net1="GND",
                net2="LED_A",
            ),
        ]
        _, pcb = _load_pcb(tmp_path, nets, fps)
        results = LedDriveCurrentRule().check(pcb, None)
        assert results.warning_count == 0
        assert results.info_count == 1
        v = results.violations[0]
        assert v.rule_id == LED_DRIVE_CURRENT_UNCHECKED_RULE_ID
        assert v.severity == "info"
        assert "not checked" in v.message.lower()
        assert "VCC" in v.message

    def test_no_series_resistor_is_not_checked(self, tmp_path: Path) -> None:
        nets = ["+3.3V", "GND"]
        fps = [
            _fp_two_pad(
                nets,
                fp_name="LED_SMD:LED_0603_1608Metric",
                ref="D1",
                value="Red",
                net1="GND",
                net2="+3.3V",
            ),
            # Unrelated resistor on the same rails (parallel, NOT series)
            _fp_two_pad(
                nets,
                fp_name="Resistor_SMD:R_0603_1608Metric",
                ref="R99",
                value="10k",
                net1="+3.3V",
                net2="GND",
            ),
        ]
        _, pcb = _load_pcb(tmp_path, nets, fps)
        results = LedDriveCurrentRule().check(pcb, None)
        assert results.warning_count == 0
        assert results.info_count == 1
        v = results.violations[0]
        assert v.rule_id == LED_DRIVE_CURRENT_UNCHECKED_RULE_ID
        assert "not checked" in v.message.lower()
        assert "series resistor" in v.message.lower()

    def test_multiple_series_resistors_is_not_checked(self, tmp_path: Path) -> None:
        nets = ["+3.3V", "MID_A", "MID_K", "GND"]
        fps = [
            _fp_two_pad(
                nets,
                fp_name="Resistor_SMD:R_0603_1608Metric",
                ref="R1",
                value="330",
                net1="+3.3V",
                net2="MID_A",
            ),
            _fp_two_pad(
                nets,
                fp_name="LED_SMD:LED_0603_1608Metric",
                ref="D1",
                value="Red",
                net1="MID_K",
                net2="MID_A",
            ),
            _fp_two_pad(
                nets,
                fp_name="Resistor_SMD:R_0603_1608Metric",
                ref="R2",
                value="330",
                net1="MID_K",
                net2="GND",
            ),
        ]
        _, pcb = _load_pcb(tmp_path, nets, fps)
        results = LedDriveCurrentRule().check(pcb, None)
        assert results.info_count == 1
        v = results.violations[0]
        assert v.rule_id == LED_DRIVE_CURRENT_UNCHECKED_RULE_ID
        assert "not checked" in v.message.lower()
        assert "multiple series resistors" in v.message.lower()

    def test_gpio_driven_unknown_io_supply_is_not_checked(self, tmp_path: Path) -> None:
        nets = ["VCC", "GPIO_LED", "LED_A", "GND"]
        fps = [
            _fp_multi_pad(
                nets,
                fp_name="Package_QFP:LQFP-32",
                ref="U1",
                value="MCU",
                pads=[
                    ("1", "VCC", "VDD", "power_in"),
                    ("2", "GND", "VSS", "power_in"),
                    ("3", "GPIO_LED", "PA0", "bidirectional"),
                ],
            ),
            _fp_two_pad(
                nets,
                fp_name="Resistor_SMD:R_0603_1608Metric",
                ref="R1",
                value="330",
                net1="GPIO_LED",
                net2="LED_A",
            ),
            _fp_two_pad(
                nets,
                fp_name="LED_SMD:LED_0603_1608Metric",
                ref="D1",
                value="Red",
                net1="GND",
                net2="LED_A",
            ),
        ]
        _, pcb = _load_pcb(tmp_path, nets, fps)
        results = LedDriveCurrentRule().check(pcb, None)
        assert results.warning_count == 0
        assert results.info_count == 1
        v = results.violations[0]
        assert v.rule_id == LED_DRIVE_CURRENT_UNCHECKED_RULE_ID
        assert "not checked" in v.message.lower()
        assert "U1" in v.message
        assert "unknown" in v.message.lower()

    @pytest.mark.parametrize(
        ("first_rail", "expected_reason"),
        [("+1.8V", "ambiguous"), ("VCORE", "unknown I/O supply voltage for VDD1 on 'VCORE'")],
    )
    def test_gpio_driven_dual_rail_ic_is_not_checked(
        self, tmp_path: Path, first_rail: str, expected_reason: str
    ) -> None:
        nets = [first_rail, "+3.3V", "GPIO_LED", "LED_A", "GND"]
        fps = [
            _fp_multi_pad(
                nets,
                fp_name="Package_QFP:LQFP-32",
                ref="U1",
                value="SOC",
                pads=[
                    ("1", first_rail, "VDD1", "power_in"),
                    ("2", "+3.3V", "VDD2", "power_in"),
                    ("3", "GND", "VSS", "power_in"),
                    ("4", "GPIO_LED", "GPIO0", "bidirectional"),
                ],
            ),
            _fp_two_pad(
                nets,
                fp_name="Resistor_SMD:R_0603_1608Metric",
                ref="R1",
                value="1k3",
                net1="GPIO_LED",
                net2="LED_A",
            ),
            _fp_two_pad(
                nets,
                fp_name="LED_SMD:LED_0603_1608Metric",
                ref="D1",
                value="Red",
                net1="GND",
                net2="LED_A",
            ),
        ]
        _, pcb = _load_pcb(tmp_path, nets, fps)
        results = LedDriveCurrentRule().check(pcb, None)
        assert results.info_count == 1
        assert "not checked" in results.violations[0].message.lower()
        assert expected_reason in results.violations[0].message

    def test_multi_pin_rgb_led_is_not_checked(self, tmp_path: Path) -> None:
        nets = ["+3.3V", "R_NET", "G_NET", "B_NET"]
        fps = [
            _fp_multi_pad(
                nets,
                fp_name="LED_SMD:LED_RGB_5050-6",
                ref="D1",
                value="RGB_LED",
                pads=[
                    ("1", "+3.3V", "A", "passive"),
                    ("2", "R_NET", "RK", "passive"),
                    ("3", "G_NET", "GK", "passive"),
                    ("4", "B_NET", "BK", "passive"),
                ],
            ),
        ]
        _, pcb = _load_pcb(tmp_path, nets, fps)
        results = LedDriveCurrentRule().check(pcb, None)
        assert results.info_count == 1
        assert results.violations[0].rule_id == LED_DRIVE_CURRENT_UNCHECKED_RULE_ID
        assert "not checked" in results.violations[0].message.lower()

    def test_unparseable_resistor_and_unconnected_pad_are_not_checked(self, tmp_path: Path) -> None:
        nets = ["+3.3V", "MID1", "GND"]
        fps = [
            _fp_two_pad(
                nets,
                fp_name="Resistor_SMD:R_0603_1608Metric",
                ref="R1",
                value="TBD",
                net1="+3.3V",
                net2="MID1",
            ),
            _fp_two_pad(
                nets,
                fp_name="LED_SMD:LED_0603_1608Metric",
                ref="D1",
                value="Red",
                net1="GND",
                net2="MID1",
            ),
            _fp_two_pad(
                nets,
                fp_name="LED_SMD:LED_0603_1608Metric",
                ref="D2",
                value="Green",
                net1="",
                net2="GND",
            ),
        ]
        _, pcb = _load_pcb(tmp_path, nets, fps)
        results = LedDriveCurrentRule().check(pcb, None)
        assert results.warning_count == 0
        assert results.info_count == 2
        by_ref = {v.items[0]: v for v in results.violations}
        assert "unparseable" in by_ref["D1"].message.lower()
        assert "not checked" in by_ref["D2"].message.lower()


class TestFalsePositiveGuards:
    def test_regular_diodes_and_molded_parts_are_ignored(self, tmp_path: Path) -> None:
        nets = ["+3.3V", "SIG", "GND"]
        fps = [
            _fp_two_pad(
                nets,
                fp_name="Diode_SMD:D_SOD-123",
                ref="D1",
                value="1N4148",
                net1="GND",
                net2="SIG",
            ),
            _fp_two_pad(
                nets,
                fp_name="Inductor_SMD:L_0603_Molded_Shielded",
                ref="L1",
                value="10uH",
                net1="+3.3V",
                net2="SIG",
                properties={"KiLib_Generator": "SMD_2terminal_chip_molded"},
            ),
            _fp_two_pad(
                nets,
                fp_name="LED_SMD:LED_0603_1608Metric",
                ref="D2",
                value="Red",
                net1="GND",
                net2="+3.3V",
                dnp=True,
            ),
        ]
        _, pcb = _load_pcb(tmp_path, nets, fps)
        results = LedDriveCurrentRule().check(pcb, None)
        assert results.violations == []

    def test_other_resistors_on_gnd_and_testpoint_on_mid_net_do_not_interfere(
        self, tmp_path: Path
    ) -> None:
        nets = ["+3.3V", "LED_A", "OTHER", "GND"]
        fps = [
            _fp_two_pad(
                nets,
                fp_name="Resistor_SMD:R_0603_1608Metric",
                ref="R1",
                value="330",
                net1="+3.3V",
                net2="LED_A",
            ),
            _fp_two_pad(
                nets,
                fp_name="LED_SMD:LED_0603_1608Metric",
                ref="D1",
                value="Red",
                net1="GND",
                net2="LED_A",
            ),
            # Unrelated pull-downs on GND and pull-ups on +3.3V
            _fp_two_pad(
                nets,
                fp_name="Resistor_SMD:R_0603_1608Metric",
                ref="R2",
                value="10k",
                net1="OTHER",
                net2="GND",
            ),
            _fp_two_pad(
                nets,
                fp_name="Resistor_SMD:R_0603_1608Metric",
                ref="R3",
                value="4.7k",
                net1="+3.3V",
                net2="OTHER",
            ),
            # Test point probing LED_A
            _fp_multi_pad(
                nets,
                fp_name="TestPoint:TestPoint_Pad_D1.0mm",
                ref="TP1",
                value="TP",
                pads=[("1", "LED_A", "1", "passive")],
            ),
        ]
        _, pcb = _load_pcb(tmp_path, nets, fps)
        results = LedDriveCurrentRule().check(pcb, None)
        assert results.warning_count == 1
        assert results.violations[0].items == ("D1", "R1")


class TestRegistrationAndCliIntegration:
    def test_registered_in_checker_and_categories(self) -> None:
        assert "led_drive_current" in check_cmd.CHECK_CATEGORIES
        assert "check_led_drive_current" in DRCChecker.CHECK_ALL_METHODS
        assert (
            DRCChecker.category_for_rule(LED_DRIVE_CURRENT_RULE_ID) == DRCChecker.CATEGORY_ADVISORY
        )
        assert (
            DRCChecker.category_for_rule(LED_DRIVE_CURRENT_UNCHECKED_RULE_ID)
            == DRCChecker.CATEGORY_ADVISORY
        )
        assert "led_drive_current" in NON_GATING_RULE_PREFIXES

    def test_cli_only_skip_strict_and_toml_config(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        nets = ["+3.3V", "MID1", "MID2", "VCC", "MID3", "GND"]
        fps = [
            _fp_two_pad(
                nets,
                fp_name="Resistor_SMD:R_0603_1608Metric",
                ref="R1",
                value="330",
                net1="+3.3V",
                net2="MID1",
                pos=(10.0, 10.0),
            ),
            _fp_two_pad(
                nets,
                fp_name="LED_SMD:LED_0603_1608Metric",
                ref="D1",
                value="Red",
                net1="GND",
                net2="MID1",
                pos=(15.0, 10.0),
            ),
            _fp_two_pad(
                nets,
                fp_name="Resistor_SMD:R_0603_1608Metric",
                ref="R2",
                value="330",
                net1="+3.3V",
                net2="MID2",
                pos=(10.0, 15.0),
            ),
            _fp_two_pad(
                nets,
                fp_name="LED_SMD:LED_0603_1608Metric",
                ref="D2",
                value="Red",
                net1="GND",
                net2="MID2",
                pos=(15.0, 15.0),
            ),
            _fp_two_pad(
                nets,
                fp_name="Resistor_SMD:R_0603_1608Metric",
                ref="R3",
                value="330",
                net1="VCC",
                net2="MID3",
                pos=(10.0, 20.0),
            ),
            _fp_two_pad(
                nets,
                fp_name="LED_SMD:LED_0603_1608Metric",
                ref="D3",
                value="Red",
                net1="GND",
                net2="MID3",
                pos=(15.0, 20.0),
            ),
        ]
        board_path, _ = _load_pcb(tmp_path, nets, fps)

        # Default run (no config): D1, D2 warn; D3 not checked (info); exit 0 without --strict
        rc = check_cmd.main(
            [str(board_path), "--only", "led_drive_current", "--drc-only", "--format", "json"]
        )
        assert rc == 0
        data = json.loads(capsys.readouterr().out)
        rule_ids = [v["rule_id"] for v in data["violations"]]
        assert rule_ids.count(LED_DRIVE_CURRENT_RULE_ID) == 2
        assert rule_ids.count(LED_DRIVE_CURRENT_UNCHECKED_RULE_ID) == 1

        # --strict turns warnings into exit 2
        rc_strict = check_cmd.main(
            [str(board_path), "--only", "led_drive_current", "--drc-only", "--strict"]
        )
        capsys.readouterr()
        assert rc_strict == 2

        # --skip led_drive_current omits findings
        check_cmd.main(
            [str(board_path), "--skip", "led_drive_current", "--drc-only", "--format", "json"]
        )
        skipped = json.loads(capsys.readouterr().out)
        assert not [
            v
            for v in skipped["violations"]
            if v["rule_id"] in (LED_DRIVE_CURRENT_RULE_ID, LED_DRIVE_CURRENT_UNCHECKED_RULE_ID)
        ]

        # Add project .kicad-tools.toml with bright override, per-ref target, and net_voltages
        (tmp_path / ".kicad-tools.toml").write_text(
            "\n".join(
                [
                    "[led]",
                    "target_ma = 1.0",
                    "tolerance = 0.5",
                    "",
                    "[led.net_voltages]",
                    "VCC = 3.3",
                    "",
                    "[led.overrides.D1]",
                    "bright = true",
                    "",
                    "[led.overrides.D2]",
                    "target_ma = 4.0",
                    "",
                ]
            )
        )
        rc_cfg = check_cmd.main(
            [str(board_path), "--only", "led_drive_current", "--drc-only", "--format", "json"]
        )
        assert rc_cfg == 0
        cfg_data = json.loads(capsys.readouterr().out)
        # D1 suppressed by bright=true, D2 within target_ma=4.0, D3 now resolved via VCC=3.3 and warns!
        assert len(cfg_data["violations"]) == 1
        v3 = cfg_data["violations"][0]
        assert v3["rule_id"] == LED_DRIVE_CURRENT_RULE_ID
        assert v3["items"] == ["D3", "R3"]
        assert "3.94 mA" in v3["message"]

    def test_cli_waiver_suppresses_strict_failure(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        nets = ["+3.3V", "MID", "GND"]
        fps = [
            _fp_two_pad(
                nets,
                fp_name="Resistor_SMD:R_0603_1608Metric",
                ref="R1",
                value="330",
                net1="+3.3V",
                net2="MID",
            ),
            _fp_two_pad(
                nets,
                fp_name="LED_SMD:LED_0603_1608Metric",
                ref="D1",
                value="Red",
                net1="GND",
                net2="MID",
            ),
        ]
        board_path, _ = _load_pcb(tmp_path, nets, fps)
        (tmp_path / ".kct_waivers.json").write_text(
            json.dumps(
                {
                    "version": 2,
                    "waivers": [
                        {
                            "rule": "led_drive_current",
                            "items": ["D1", "R1"],
                            "reason": "Daylight-visible panel indicator",
                            "issue": "#11680",
                        }
                    ],
                }
            )
        )
        rc = check_cmd.main(
            [
                str(board_path),
                "--only",
                "led_drive_current",
                "--drc-only",
                "--strict",
                "--format",
                "json",
            ]
        )
        assert rc == 0
        data = json.loads(capsys.readouterr().out)
        assert data["summary"]["waived"] == 1
        assert data["summary"]["warnings"] == 0

    def test_cli_voltage_map_json_and_malformed_config(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        nets = ["VCC", "VLED", "M1", "M2", "GND"]
        fps = [
            _fp_two_pad(
                nets,
                fp_name="Resistor_SMD:R_0603_1608Metric",
                ref="R1",
                value="330",
                net1="VCC",
                net2="M1",
            ),
            _fp_two_pad(
                nets,
                fp_name="LED_SMD:LED_0603_1608Metric",
                ref="D1",
                value="Red",
                net1="GND",
                net2="M1",
            ),
            _fp_two_pad(
                nets,
                fp_name="Resistor_SMD:R_0603_1608Metric",
                ref="R2",
                value="3k",
                net1="VLED",
                net2="M2",
            ),
            _fp_two_pad(
                nets,
                fp_name="LED_SMD:LED_0603_1608Metric",
                ref="D2",
                value="Red",
                net1="GND",
                net2="M2",
            ),
        ]
        board_path, _ = _load_pcb(tmp_path, nets, fps)
        (tmp_path / "voltage_map.json").write_text(
            json.dumps({"VCC": 3.3, "VLED": {"min": 0.0, "max": 5.0}})
        )
        (tmp_path / ".kicad-tools.toml").write_text('[led]\nvoltage_map = "voltage_map.json"\n')

        rc = check_cmd.main(
            [str(board_path), "--only", "led_drive_current", "--drc-only", "--format", "json"]
        )
        assert rc == 0
        data = json.loads(capsys.readouterr().out)
        assert len(data["violations"]) == 1
        assert data["violations"][0]["items"] == ["D1", "R1"]

        (tmp_path / ".kicad-tools.toml").write_text("[led]\ntarget_ma = -2.0\n")
        rc_bad = check_cmd.main(
            [str(board_path), "--only", "led_drive_current", "--drc-only", "--format", "json"]
        )
        err = capsys.readouterr().err
        assert rc_bad == 1
        assert "target_ma" in err


class TestReview3SeriesPathAndVoltageMap:
    """Judge review of a7116c8f: branch endpoints and voltage-map handling."""

    def _run(self, tmp_path, capsys, nets, fps, vmap=None, *, junction_nets=()):
        board_path, _ = _load_pcb(tmp_path, nets, fps)
        if vmap is not None:
            (tmp_path / "voltage_map.json").write_text(json.dumps(vmap))
            config = '[led]\nvoltage_map = "voltage_map.json"\n'
            if junction_nets:
                config += f"junction_nets = {json.dumps(junction_nets)}\n"
            (tmp_path / ".kicad-tools.toml").write_text(config)
        rc = check_cmd.main(
            [
                str(board_path),
                "--only",
                "led_drive_current",
                "--drc-only",
                "--strict",
                "--format",
                "json",
            ]
        )
        out, err = capsys.readouterr()
        return rc, out, err

    @pytest.mark.parametrize(
        ("led_end", "resistor_end", "mid_terminal", "voltage_map"),
        [
            ("+3.3V", "GND", "K", None),
            ("VCC", "GND", "K", {"VCC": 3.3}),
            ("PWR_A", "GND", "K", {"PWR_A": 3.3}),
            ("RETURN", "+3.3V", "A", {"RETURN": 0.0}),
            ("SUPPLY", "GND", "K", {"SUPPLY": {"min": 3.3, "max": 3.6}, "MID": 1.3}),
        ],
    )
    def test_unrelated_resistor_does_not_hide_warning(
        self, tmp_path, capsys, led_end, resistor_end, mid_terminal, voltage_map
    ) -> None:
        nets = [led_end, resistor_end, "MID", "EN"]
        fps = [
            *_branch(nets, resistor_end, led_end, mid_terminal, resistance="330"),
            _fp_two_pad(
                nets,
                fp_name="Resistor_SMD:R_0603_1608Metric",
                ref="R2",
                value="10k",
                net1=led_end,
                net2="EN",
            ),
        ]
        junctions = ("MID",) if voltage_map and "MID" in voltage_map else ()
        rc, out, _ = self._run(tmp_path, capsys, nets, fps, voltage_map, junction_nets=junctions)
        (ev,) = json.loads(out)["led_evaluations"]
        assert rc == 2
        assert ev["status"] == "warning"
        assert ev["resistor_ref"] == "R1"
        assert ev["current_ma"] == pytest.approx(1.3 / 0.33, abs=0.0001)

    @pytest.mark.parametrize(
        ("supply", "return_net", "resistor_far", "resistor_near", "voltage_map"),
        [
            ("+3.3V", "GND", "+5V", "+3.3V", None),
            ("VCC", "GND", "+5V", "VCC", {"VCC": 3.3}),
            ("+3.3V", "RETURN", "-1.7V", "RETURN", {"RETURN": 0.0}),
            ("PWR_A", "GND", "+5V", "PWR_A", {"PWR_A": 3.3}),
            ("+3.3V", "ANA_RETURN", "-1.7V", "ANA_RETURN", {"ANA_RETURN": 0.0}),
            ("PWR_A", "GND", "+5V", "PWR_A", {"PWR_A": {"min": 3.3, "max": 3.6}}),
        ],
    )
    def test_direct_led_ignores_rail_resistor(
        self, tmp_path, capsys, supply, return_net, resistor_far, resistor_near, voltage_map
    ) -> None:
        nets = [supply, return_net, resistor_far]
        fps = [
            _fp_two_pad(
                nets,
                fp_name="LED_SMD:LED_0603_1608Metric",
                ref="D1",
                value="Red",
                net1=return_net,
                net2=supply,
            ),
            _fp_two_pad(
                nets,
                fp_name="Resistor_SMD:R_0603_1608Metric",
                ref="R1",
                value="3k",
                net1=resistor_far,
                net2=resistor_near,
            ),
        ]
        if voltage_map == {"PWR_A": 3.3}:
            (tmp_path / ".kicad-tools.toml").write_text("[led.net_voltages]\nPWR_A = 3.3\n")
            voltage_map = None
        rc, out, _ = self._run(tmp_path, capsys, nets, fps, voltage_map)
        (ev,) = json.loads(out)["led_evaluations"]
        assert ev["status"] == "not_checked"
        assert rc == 0
        assert ev["reason"] == "no series resistor found"
        assert ev["resistor_ref"] is None and ev["current_ma"] is None

    @pytest.mark.parametrize(
        ("measurement", "vf"),
        [(2.0, 2.0), ({"min": 1.9, "max": 2.1}, 1.9)],
    )
    def test_measured_junction_overrides_rail_name(self, tmp_path, capsys, measurement, vf):
        nets = ["+3V3", "3V3A", "GND"]
        parts = _branch(nets, "+3V3", "GND", "A", resistance="330", junction="3V3A")
        rc, out, _ = self._run(
            tmp_path, capsys, nets, parts, {"3V3A": measurement}, junction_nets=("3V3A",)
        )
        (ev,) = json.loads(out)["led_evaluations"]
        assert rc == 2
        assert (ev["status"], ev["resistor_ref"], ev["vf_v"]) == ("warning", "R1", vf)
        assert ev["vf_source"] == "voltage map ('3V3A')"
        assert ev["current_ma"] == pytest.approx((3.3 - vf) / 0.33, abs=0.0001)

    @pytest.mark.parametrize("junction", ["MID", "3V3A"])
    @pytest.mark.parametrize("high_side", [True, False])
    @pytest.mark.parametrize("probe", [True, False])
    def test_mapped_junction_requires_exclusive_connection(
        self, tmp_path, capsys, high_side, probe, junction
    ):
        nets = ["+3.3V", junction, "GND"]
        resistor, led = ("+3.3V", "GND") if high_side else ("GND", "+3.3V")
        parts = _branch(
            nets, resistor, led, "A" if high_side else "K", resistance="330", junction=junction
        )
        if probe:
            parts.append(
                _fp_multi_pad(
                    nets,
                    fp_name="TestPoint:Pad",
                    ref="TP1",
                    value="Test point",
                    pads=[("1", junction, "1", "passive")],
                )
            )
        else:
            parts.append(
                _fp_two_pad(
                    nets,
                    fp_name="Resistor_SMD:R_0603",
                    ref="R2",
                    value="10k",
                    net1=junction,
                    net2=led,
                )
            )
        rc, out, _ = self._run(
            tmp_path,
            capsys,
            nets,
            parts,
            {junction: 2.0 if high_side else 1.3},
            junction_nets=(junction,),
        )
        (ev,) = json.loads(out)["led_evaluations"]
        assert rc == 0
        assert ev["status"] == "not_checked"
        assert ev["reason"] == (
            f"possible external drive through TP1 on mapped net '{junction}'"
            if probe
            else "no series resistor found"
        )

    @pytest.mark.parametrize(
        ("terminal", "rail", "other", "equal", "level"),
        [
            ("K", "VLED", "GND", "+3.3V", 3.3),
            ("K", "3V3A", "GND", "+3.3V", 3.3),
            ("A", "ANA_RETURN", "+3.3V", "GND", 0.0),
        ],
    )
    def test_zero_drop_resistor_preserves_warning(
        self, tmp_path, capsys, terminal, rail, other, equal, level
    ):
        nets = [rail, other, equal, "MID"]
        fps = _branch(nets, other, rail, terminal, resistance="330")
        fps.append(
            _fp_two_pad(
                nets, fp_name="Resistor_SMD:R_0603", ref="R2", value="10k", net1=rail, net2=equal
            )
        )
        rc, out, _ = self._run(tmp_path, capsys, nets, fps, {rail: level}, junction_nets=(rail,))
        (ev,) = json.loads(out)["led_evaluations"]
        assert rc == 2
        assert ev["resistor_ref"] == "R1"
        assert ev["current_ma"] == pytest.approx(1.3 / 0.33, abs=0.0001)

    @pytest.mark.parametrize("high_side", [True, False])
    @pytest.mark.parametrize("measured", [True, False])
    def test_bleeder_and_junction(self, tmp_path, capsys, high_side, measured):
        nets = ["VLED", "RET", "MID"]
        end_res, end_led, terminal = ("VLED", "RET", "A") if high_side else ("RET", "VLED", "K")
        fps = _branch(nets, end_res, end_led, terminal, resistance="330")
        fps.append(
            _fp_two_pad(
                nets, fp_name="Resistor_SMD:R_0603", ref="R2", value="10k", net1="VLED", net2="RET"
            )
        )
        voltages = {"VLED": 3.3, "RET": 0.0}
        if measured:
            voltages["MID"] = 2.05 if high_side else 1.25
        rc, out, _ = self._run(
            tmp_path, capsys, nets, fps, voltages, junction_nets=("MID",) if measured else ()
        )
        (ev,) = json.loads(out)["led_evaluations"]
        assert rc == 2
        assert ev["resistor_ref"] == "R1"
        assert ev["current_ma"] == pytest.approx((1.25 if measured else 1.3) / 0.33, abs=0.0001)

    @pytest.mark.parametrize(
        ("part", "control", "common", "output"),
        [
            ("2N7002", "G", "S", "D"),
            ("MMBT3904", "B", "E", "C"),
        ],
    )
    @pytest.mark.parametrize("drive", ["GND", "-1V8", "FLOAT", "PULLDOWN"])
    def test_off_or_unresolved_control(
        self, tmp_path, capsys, part, control, common, output, drive
    ):
        nets = list(dict.fromkeys(["+3.3V", "MID", "OUT", "GND", drive]))
        fps = _branch(nets, "+3.3V", "OUT", "A")
        fps.append(
            _fp_multi_pad(
                nets,
                fp_name="Package_TO_SOT_SMD:SOT-23",
                ref="Q1",
                value=part,
                pads=[
                    ("1", drive, control, "input"),
                    ("2", "GND", common, "passive"),
                    ("3", "OUT", output, "passive"),
                ],
            )
        )
        if drive == "PULLDOWN":
            fps.append(
                _fp_two_pad(
                    nets,
                    fp_name="Resistor_SMD:R_0603",
                    ref="R2",
                    value="10k",
                    net1=drive,
                    net2="GND",
                )
            )
        _, out, _ = self._run(tmp_path, capsys, nets, fps)
        (ev,) = json.loads(out)["led_evaluations"]
        assert ev["status"] == "not_checked"
        assert "control" in ev["reason"] and "Q1" in ev["reason"]

    def test_voltage_range_checks_both_endpoints(self, tmp_path, capsys) -> None:
        nets = ["+5V", "M1", "GPIO"]
        fps = [
            _fp_two_pad(
                nets,
                fp_name="Resistor_SMD:R_0603_1608Metric",
                ref="R1",
                value="1.2k",
                net1="+5V",
                net2="M1",
            ),
            _fp_two_pad(
                nets,
                fp_name="LED_SMD:LED_0603_1608Metric",
                ref="D1",
                value="Red",
                net1="GPIO",
                net2="M1",
            ),
        ]
        rc, out, _ = self._run(tmp_path, capsys, nets, fps, {"GPIO": {"min": 0.0, "max": 1.8}})
        assert rc == 2
        assert "2.5" in out

    @pytest.mark.parametrize(
        ("circuit", "resistor_end", "led_end", "resistance", "voltage_map", "current_ma"),
        [
            ("junction", "+3.3V", "GND", "330", {"MID": 2.0}, 1.3 / 0.33),
            ("gpio", "GPIO", "GND", "1k3", {"VDDIO": {"min": 2.4, "max": 3.3}}, 0.4 / 1.3),
            ("sink", "VLED", "DRAIN", "1k", {"VLED": {"min": 0, "max": 5}}, 3.0),
        ],
    )
    def test_voltage_map_preserves_known_warning(
        self, tmp_path, capsys, circuit, resistor_end, led_end, resistance, voltage_map, current_ma
    ):
        nets = list(dict.fromkeys([resistor_end, led_end, "MID", "GND", "VDDIO", "+3.3V"]))
        fps = _branch(nets, resistor_end, led_end, "A", resistance=resistance)
        if circuit == "gpio":
            fps.append(
                _fp_multi_pad(
                    nets,
                    fp_name="Package_QFP:LQFP",
                    ref="U1",
                    value="MCU",
                    pads=[("1", "GPIO", "GPIO0", "output"), ("2", "VDDIO", "VDDIO", "power_in")],
                )
            )
        elif circuit == "sink":
            fps.append(_mosfet(nets, "DRAIN", gate="+3.3V"))
        rc, out, _ = self._run(
            tmp_path,
            capsys,
            nets,
            fps,
            voltage_map,
            junction_nets=("MID",) if circuit == "junction" else (),
        )
        (ev,) = json.loads(out)["led_evaluations"]
        assert rc == 2
        assert ev["status"] == "warning"
        assert ev["current_ma"] == pytest.approx(current_ma, abs=0.0001)

    def test_malformed_voltage_map_entry_is_config_error(self, tmp_path, capsys) -> None:
        nets = ["+5V", "M1", "GPIO"]
        fps = [
            _fp_two_pad(
                nets,
                fp_name="Resistor_SMD:R_0603_1608Metric",
                ref="R1",
                value="1.2k",
                net1="+5V",
                net2="M1",
            ),
            _fp_two_pad(
                nets,
                fp_name="LED_SMD:LED_0603_1608Metric",
                ref="D1",
                value="Red",
                net1="GPIO",
                net2="M1",
            ),
        ]
        rc, _, err = self._run(tmp_path, capsys, nets, fps, {"GPIO": {"min": "typo", "max": 1.8}})
        assert rc == 1
        assert "GPIO" in err


class TestAdditionalTopologiesAndConfigValidation:
    def test_low_side_transistor_sink_and_vddio_pin(self, tmp_path: Path) -> None:
        nets = ["+3.3V", "+1.8V", "MID1", "DRAIN", "GPIO_LED", "MID2", "GND"]
        fps = [
            _fp_two_pad(
                nets,
                fp_name="Resistor_SMD:R_0603_1608Metric",
                ref="R1",
                value="330",
                net1="+3.3V",
                net2="MID1",
            ),
            _fp_two_pad(
                nets,
                fp_name="LED_SMD:LED_0603_1608Metric",
                ref="D1",
                value="Red",
                net1="DRAIN",
                net2="MID1",
            ),
            _mosfet(nets, "DRAIN", gate="GPIO_LED"),
            _fp_multi_pad(
                nets,
                fp_name="Package_QFP:LQFP-32",
                ref="U1",
                value="SOC",
                pads=[
                    ("1", "+1.8V", "VDDCORE", "power_in"),
                    ("2", "+3.3V", "VDDIO", "power_in"),
                    ("3", "GND", "VSS", "power_in"),
                    ("4", "GPIO_LED", "GPIO0", "bidirectional"),
                ],
            ),
            _fp_two_pad(
                nets,
                fp_name="Resistor_SMD:R_0603_1608Metric",
                ref="R2",
                value="330",
                net1="GPIO_LED",
                net2="MID2",
            ),
            _fp_two_pad(
                nets,
                fp_name="LED_SMD:LED_0603_1608Metric",
                ref="D2",
                value="Red",
                net1="GND",
                net2="MID2",
            ),
        ]
        _, pcb = _load_pcb(tmp_path, nets, fps)
        results = LedDriveCurrentRule().check(pcb, None)
        assert results.warning_count == 2
        by_ref = {v.items[0]: v for v in results.violations}
        assert by_ref["D1"].actual_value == pytest.approx(3.939, abs=0.01)
        assert "Q1" in by_ref["D1"].message
        assert by_ref["D2"].actual_value == pytest.approx(3.939, abs=0.01)
        assert "U1" in by_ref["D2"].message

    def test_dnp_resistor_zero_ohm_and_parallel_resistors_not_checked(self, tmp_path: Path) -> None:
        nets = ["+3.3V", "M1", "M2", "M3", "GND"]
        fps = [
            _fp_two_pad(
                nets,
                fp_name="Resistor_SMD:R_0603_1608Metric",
                ref="R1",
                value="330",
                net1="+3.3V",
                net2="M1",
                dnp=True,
            ),
            _fp_two_pad(
                nets,
                fp_name="LED_SMD:LED_0603_1608Metric",
                ref="D1",
                value="Red",
                net1="GND",
                net2="M1",
            ),
            _fp_two_pad(
                nets,
                fp_name="Resistor_SMD:R_0603_1608Metric",
                ref="R2",
                value="0R",
                net1="+3.3V",
                net2="M2",
            ),
            _fp_two_pad(
                nets,
                fp_name="LED_SMD:LED_0603_1608Metric",
                ref="D2",
                value="Red",
                net1="GND",
                net2="M2",
            ),
            _fp_two_pad(
                nets,
                fp_name="Resistor_SMD:R_0603_1608Metric",
                ref="R3",
                value="680",
                net1="+3.3V",
                net2="M3",
            ),
            _fp_two_pad(
                nets,
                fp_name="Resistor_SMD:R_0603_1608Metric",
                ref="R4",
                value="680",
                net1="+3.3V",
                net2="M3",
            ),
            _fp_two_pad(
                nets,
                fp_name="LED_SMD:LED_0603_1608Metric",
                ref="D3",
                value="Red",
                net1="GND",
                net2="M3",
            ),
        ]
        _, pcb = _load_pcb(tmp_path, nets, fps)
        results = LedDriveCurrentRule().check(pcb, None)
        assert results.warning_count == 0
        assert results.info_count == 3
        by_ref = {v.items[0]: v for v in results.violations}
        assert "dnp" in by_ref["D1"].message.lower()
        assert "zero resistance" in by_ref["D2"].message.lower()
        assert "multiple resistors" in by_ref["D3"].message.lower()

    def test_config_load_and_find_led_config_validation(self, tmp_path: Path) -> None:
        import warnings

        from kicad_tools.config import Config, ConfigError, find_led_config

        assert LedDriveCurrentConfig().tolerance == pytest.approx(DEFAULT_TOLERANCE)
        assert LedDriveCurrentConfig().tolerance == pytest.approx(0.5)
        (tmp_path / ".kicad-tools.toml").write_text(
            '[led]\ntarget_ma = 2.0\ntolerance = 0.25\njunction_nets = ["MID"]\n'
            "[led.net_voltages]\nVCC = 3.3\nMID = 2.0\n"
            "[led.overrides.D1]\nbright = true\n"
        )
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            cfg = Config.load(tmp_path)
        assert not caught
        assert cfg.led.target_ma == pytest.approx(2.0)
        assert cfg.led.tolerance == pytest.approx(0.25)
        assert cfg.led.net_voltages == {"VCC": 3.3, "MID": 2.0}
        assert cfg.led.junction_nets == {"MID"}
        assert cfg.led.overrides["D1"].bright is True

        for bad_toml in (
            "[led]\nunknown_key = 1\n",
            "[led]\ntolerance = -0.1\n",
            '[led]\nvoltage_map = "../escape.json"\n',
            '[led]\njunction_nets = "MID"\n',
            '[led]\njunction_nets = ["MID"]\n',
            '[led.overrides.D1]\nbright = "yes"\n',
            "[led.overrides.D1]\nunknown = 1\n",
        ):
            (tmp_path / ".kicad-tools.toml").write_text(bad_toml)
            with pytest.raises(ConfigError):
                find_led_config(tmp_path)


@pytest.mark.parametrize(
    ("net", "expected"),
    [
        ("+3.3V", 3.3),
        ("-5V", -5),
        ("+5V", 5),
        ("-3V3", -3.3),
        ("V2P5", 2.5),
        ("1P8V", 1.8),
        ("/MCU/VCCIO_1.8V", 1.8),
        ("EN_3V3", None),
        ("RESET_5V", None),
        ("3V3_EN", None),
    ],
)
def test_rail_names(net, expected):
    assert rail_voltage_from_name(net) == expected


def _branch(nets, resistor_end, led_end, mid_terminal, *, resistance="1k3", junction="MID"):
    other_terminal = "K" if mid_terminal == "A" else "A"
    return [
        _fp_two_pad(
            nets,
            fp_name="Resistor_SMD:R_0603",
            ref="R1",
            value=resistance,
            net1=resistor_end,
            net2=junction,
        ),
        _fp_multi_pad(
            nets,
            fp_name="LED_SMD:LED_0603",
            ref="D1",
            value="Red",
            pads=[
                ("1", junction, mid_terminal, "passive"),
                ("2", led_end, other_terminal, "passive"),
            ],
        ),
    ]


def _mosfet(nets, drain, *, source="GND", gate="+3V3", value="2N7002"):
    return _fp_multi_pad(
        nets,
        fp_name="Package_TO_SOT_SMD:SOT-23",
        ref="Q1",
        value=value,
        pads=[
            ("1", gate, "G", "input"),
            ("2", source, "S", "passive"),
            ("3", drain, "D", "passive"),
        ],
    )


@pytest.mark.parametrize("high_side", [True, False])
@pytest.mark.parametrize(
    ("supply", "drain", "volts", "status"),
    [
        ("+12V", "12V_LED_K", 12.0, "warning"),
        ("+12V", "12VS", 12.0, "warning"),
        ("+12V", "+12V_SW", 12.0, "warning"),
        ("+12V", "12V_RTN", 12.0, "warning"),
        ("+5V", "5V_LED_N", 5.0, "warning"),
        ("+3V3", "5V_LED_K", 3.3, "ok"),
    ],
)
def test_rail_named_drain_uses_transistor_sink(tmp_path, high_side, supply, drain, volts, status):
    nets = list(dict.fromkeys([supply, "MID", drain, "+3V3", "GND"]))
    ends = (supply, drain, "A") if high_side else (drain, supply, "K")
    _, pcb = _load_pcb(tmp_path, nets, [*_branch(nets, *ends), _mosfet(nets, drain)])
    (ev,) = evaluate_led_drive_currents(pcb)
    assert (ev.status, ev.supply_net, ev.supply_voltage_v) == (status, supply, volts)
    assert "sunk by Q1" in ev.supply_source
    assert ev.current_ma == pytest.approx((volts - 2.0) / 1.3)


@pytest.mark.parametrize("source", ["0V", "0V0", "+0V", "0.0V", "/PWR/0V0"])
def test_switch_source_on_a_zero_volt_net_is_grounded(tmp_path, source):
    nets = ["+12V", "MID", "12V_RTN", "+3V3", source]
    parts = [*_branch(nets, "+12V", "12V_RTN", "A"), _mosfet(nets, "12V_RTN", source=source)]
    _, pcb = _load_pcb(tmp_path, nets, parts)
    (ev,) = evaluate_led_drive_currents(pcb)
    assert ev.status == "warning"
    assert "sunk by Q1" in ev.supply_source
    assert ev.current_ma == pytest.approx(10 / 1.3)


def test_rail_named_drain_with_mapped_junction_and_return(tmp_path):
    # The apparent 12 V at the far end of R1 must not rule out the measured
    # junction on the cathode before the sink is traced.
    nets = ["+12V", "MID", "12V_LED_K", "+3V3", "RETURN"]
    parts = _branch(nets, "12V_LED_K", "+12V", "K")
    parts.append(_mosfet(nets, "12V_LED_K", source="RETURN"))
    _, pcb = _load_pcb(tmp_path, nets, parts)
    config = LedDriveCurrentConfig(
        net_voltages={"MID": 10.0, "RETURN": 0.0}, junction_nets=frozenset({"MID"})
    )
    (ev,) = evaluate_led_drive_currents(pcb, config)
    assert ev.status == "warning"
    assert ev.current_ma == pytest.approx(10 / 1.3)


@pytest.mark.parametrize(
    "config",
    [
        LedDriveCurrentConfig(net_voltages={"5V_LED_K": 1.0}),
        LedDriveCurrentConfig(net_voltage_ranges={"5V_LED_K": (1.0, 2.0)}),
    ],
)
def test_voltage_map_takes_priority_over_rail_named_drain(tmp_path, config):
    nets = ["+5V", "MID", "5V_LED_K", "+3V3", "GND"]
    parts = _branch(nets, "+5V", "5V_LED_K", "A")
    _, pcb = _load_pcb(tmp_path, nets, [*parts, _mosfet(nets, "5V_LED_K")])
    (ev,) = evaluate_led_drive_currents(pcb, config)
    assert ev.supply_voltage_v == 4.0
    assert ev.current_ma == pytest.approx(2 / 1.3)


def test_rail_named_drain_without_grounded_source_remains_a_supply(tmp_path):
    nets = ["+5V_OUT", "MID", "GND", "+5V"]
    parts = _branch(nets, "+5V_OUT", "GND", "A")
    parts.append(_mosfet(nets, "+5V_OUT", source="+5V", gate="GND", value="BSS84"))
    _, pcb = _load_pcb(tmp_path, nets, parts)
    (ev,) = evaluate_led_drive_currents(pcb)
    assert (ev.supply_net, ev.supply_voltage_v) == ("+5V_OUT", 5.0)
    assert ev.current_ma == pytest.approx(3 / 1.3)


@pytest.mark.parametrize(
    ("source", "pin_type", "signal"),
    [
        (True, "output", "5V_LED"),
        (False, "output", "3V3_LED"),
        (True, "open_emitter", "5V_LED"),
        (False, "open_collector", "3V3_LED"),
        (True, "output", "5VS"),
        (False, "output", "5VS"),
    ],
)
def test_rail_named_gpio_uses_ic_drive(tmp_path, source, pin_type, signal):
    nets = ["+3V3", "GND", signal, "MID"]
    ends = (signal, "GND", "A") if source else ("+3V3", signal, "A")
    driver = _fp_multi_pad(
        nets,
        fp_name="Package_QFP:LQFP",
        ref="U1",
        value="MCU",
        pads=[
            ("1", signal, "PA0", pin_type),
            ("2", "+3V3", "VDDIO", "power_in"),
            ("3", "GND", "VSS", "power_in"),
        ],
    )
    _, pcb = _load_pcb(tmp_path, nets, [*_branch(nets, *ends), driver])
    (ev,) = evaluate_led_drive_currents(pcb)
    assert (ev.status, ev.supply_voltage_v) == ("ok", 3.3)
    assert ("via GPIO" if source else "sunk by U1") in ev.supply_source
    assert ev.current_ma == pytest.approx(1.0)


@pytest.mark.parametrize("active_high", [True, False])
@pytest.mark.parametrize("supplied_by", ["own_vdd", "other_ic", "regulator"])
def test_gpio_strapped_to_rail_keeps_supply_voltage(tmp_path, capsys, active_high, supplied_by):
    # PB1 is tied high. Only PA0 drives the LED.
    nets = ["+3.3V", "+3V3_MCU", "GPIO_LED", "MID", "GND", "+5V"]
    vdd = "+3.3V" if supplied_by == "own_vdd" else "+3V3_MCU"
    mcu = _fp_multi_pad(
        nets,
        fp_name="Package_QFP:LQFP-32",
        ref="U1",
        value="MCU",
        pads=[
            ("1", vdd, "VDD", "power_in"),
            ("2", "GND", "VSS", "power_in"),
            ("3", "GPIO_LED", "PA0", "bidirectional"),
            ("4", "+3.3V", "PB1", "bidirectional"),
        ],
    )
    ends = ("GPIO_LED", "GND") if active_high else ("+3.3V", "GPIO_LED")
    parts = [*_branch(nets, *ends, "A", resistance="330"), mcu]
    if supplied_by != "own_vdd":
        supply_pin = ("VCC", "power_in") if supplied_by == "other_ic" else ("VOUT", "power_out")
        parts.append(
            _fp_multi_pad(
                nets,
                fp_name="Package_TO_SOT_SMD:SOT-223",
                ref="U2",
                value="IC",
                pads=[
                    ("1", "GND", "GND", "power_in"),
                    ("2", "+3.3V", *supply_pin),
                    ("3", "+5V", "EN", "input"),
                ],
            )
        )
    path, pcb = _load_pcb(tmp_path, nets, parts)
    (ev,) = evaluate_led_drive_currents(pcb)
    assert (ev.status, ev.supply_voltage_v) == ("warning", 3.3)
    assert ev.current_ma == pytest.approx(1.3 / 0.33)
    args = ["--only", "led_drive_current", "--drc-only", "--strict", "--format", "json"]
    assert check_cmd.main([str(path), *args]) == 2
    capsys.readouterr()


@pytest.mark.parametrize("switch", ["transistor", "open_collector"])
@pytest.mark.parametrize(
    "ground_pin", ["GND", "GNDPWR", "VSSIO", "VSS_ADC", "GND/EP", "EP", "RTN", "V-"]
)
def test_switched_ground_pin_is_not_a_supply(tmp_path, capsys, switch, ground_pin):
    # U1's ground returns through the switch, so 12V_RTN is still a switched return.
    nets = ["+12V", "MID", "12V_RTN", "+3V3", "GND"]
    load = _fp_multi_pad(
        nets,
        fp_name="Package_SO:SOIC-8",
        ref="U1",
        value="Driver",
        pads=[("1", "+12V", "VCC", "power_in"), ("2", "12V_RTN", ground_pin, "power_in")],
    )
    sink = _mosfet(nets, "12V_RTN")
    if switch == "open_collector":
        sink = _fp_multi_pad(
            nets,
            fp_name="Package_SO:SOIC-16",
            ref="U2",
            value="ULN2003",
            pads=[("1", "12V_RTN", "O1", "open_collector"), ("2", "GND", "GND", "power_in")],
        )
    parts = [*_branch(nets, "+12V", "12V_RTN", "A"), sink, load]
    path, pcb = _load_pcb(tmp_path, nets, parts)
    (ev,) = evaluate_led_drive_currents(pcb)
    assert f"sunk by {'Q1' if switch == 'transistor' else 'U2'}" in ev.supply_source
    assert ev.current_ma == pytest.approx(10 / 1.3)
    args = ["--only", "led_drive_current", "--drc-only", "--strict", "--format", "json"]
    assert check_cmd.main([str(path), *args]) == 2
    capsys.readouterr()


@pytest.mark.parametrize("pin", ["VDD_OK", "VCC_PG", "VDDIO_OK", "PGOOD"])
@pytest.mark.parametrize("monitored", [False, True])
def test_supply_named_signal_pin_is_not_a_supply(tmp_path, capsys, pin, monitored):
    # U1 sinks the LED through a status output named after the rail it reports.
    nets = ["+5V", "MID", "1V8_LED", "+1V8", "GND"]
    power = [("2", "+1V8", "VDD", "power_in"), ("3", "GND", "GND", "power_in")]
    parts = _branch(nets, "+5V", "1V8_LED", "A")
    for ref, pin_type in [("U1", "open_collector"), ("U2", "input")][: 2 if monitored else 1]:
        parts.append(
            _fp_multi_pad(
                nets,
                fp_name="Package_SO:SOIC-8",
                ref=ref,
                value="IC",
                pads=[("1", "1V8_LED", pin, pin_type), *power],
            )
        )
    path, pcb = _load_pcb(tmp_path, nets, parts)
    (ev,) = evaluate_led_drive_currents(pcb)
    assert (ev.status, ev.supply_net, ev.supply_voltage_v) == ("warning", "+5V", 5.0)
    assert "sunk by U1" in ev.supply_source
    assert ev.current_ma == pytest.approx(3 / 1.3)
    args = ["--only", "led_drive_current", "--drc-only", "--strict", "--format", "json"]
    assert check_cmd.main([str(path), *args]) == 2
    capsys.readouterr()


@pytest.mark.parametrize("pin_type", ["", "passive", "unspecified"])
def test_untyped_supply_pin_keeps_strapped_rail_voltage(tmp_path, pin_type):
    nets = ["+3.3V", "MID", "GND"]
    mcu = _fp_multi_pad(
        nets,
        fp_name="Package_QFP:LQFP-32",
        ref="U1",
        value="MCU",
        pads=[
            ("1", "+3.3V", "VDD", pin_type),
            ("2", "GND", "VSS", "power_in"),
            ("3", "+3.3V", "PB1", "bidirectional"),
        ],
    )
    _, pcb = _load_pcb(tmp_path, nets, [*_branch(nets, "+3.3V", "GND", "A"), mcu])
    (ev,) = evaluate_led_drive_currents(pcb)
    assert (ev.status, ev.supply_net) == ("ok", "+3.3V")
    assert ev.supply_source == "net '+3.3V'"


def test_crowbar_on_regulator_output_remains_a_supply(tmp_path):
    nets = ["+5V_OUT", "MID", "GND", "+3V3"]
    regulator = _fp_multi_pad(
        nets,
        fp_name="Package_TO_SOT_SMD:SOT-223",
        ref="U1",
        value="LDO",
        pads=[("1", "GND", "GND", "power_in"), ("2", "+5V_OUT", "VOUT", "power_out")],
    )
    parts = [*_branch(nets, "+5V_OUT", "GND", "A"), regulator, _mosfet(nets, "+5V_OUT")]
    _, pcb = _load_pcb(tmp_path, nets, parts)
    (ev,) = evaluate_led_drive_currents(pcb)
    assert (ev.supply_net, ev.supply_voltage_v) == ("+5V_OUT", 5.0)


def test_rail_named_regulator_output_remains_a_supply(tmp_path):
    nets = ["+12V", "+5V_OUT", "MID", "GND"]
    regulator = _fp_multi_pad(
        nets,
        fp_name="Package_TO_SOT_SMD:SOT-223",
        ref="U1",
        value="LDO",
        pads=[
            ("1", "GND", "GND", "power_in"),
            ("2", "+5V_OUT", "VOUT", "power_out"),
            ("3", "+12V", "VIN", "power_in"),
        ],
    )
    _, pcb = _load_pcb(tmp_path, nets, [*_branch(nets, "+5V_OUT", "GND", "A"), regulator])
    (ev,) = evaluate_led_drive_currents(pcb)
    assert (ev.supply_net, ev.supply_voltage_v) == ("+5V_OUT", 5.0)
    assert ev.current_ma == pytest.approx(3 / 1.3)


@pytest.mark.parametrize(
    "value", ["1k3/4700 Ω", "1k3 / 4.7k", "1k3;330", "1k3;330/1%", "1k3/330/1%"]
)
def test_two_resistances_in_one_value_are_not_checked(tmp_path, value):
    """1k3 alone is ok at 1 mA; the other value would warn (Issue #12101)."""
    nets = ["+3.3V", "MID", "GND"]
    _, pcb = _load_pcb(tmp_path, nets, _branch(nets, "+3.3V", "GND", "A", resistance=value))
    (ev,) = evaluate_led_drive_currents(pcb)
    assert ev.status == "not_checked"
    assert ev.resistance_ohms is None


@pytest.mark.parametrize("junction", ["MID", "3V3_LED"])
@pytest.mark.parametrize("high_side", [True, False])
@pytest.mark.parametrize("forward", [True, False])
def test_strict_json_reports_polarized_current(tmp_path, capsys, high_side, forward, junction):
    nets = ["+3.3V", junction, "GND"]
    resistor, led = ("+3.3V", "GND") if high_side else ("GND", "+3.3V")
    parts = _branch(nets, resistor, led, "A" if high_side == forward else "K", junction=junction)
    path, _ = _load_pcb(tmp_path, nets, parts)
    report = tmp_path / "report.json"
    rc = check_cmd.main(
        [
            str(path),
            "--drc-only",
            "--only",
            "led_drive_current",
            "--strict",
            "--format",
            "json",
            "--output",
            str(report),
        ]
    )
    data = json.loads(capsys.readouterr().out)
    assert rc == (0 if forward else 2)
    assert len(data["violations"]) == (0 if forward else 1)
    assert data["led_evaluations"] == json.loads(report.read_text())["led_evaluations"]
    (ev,) = data["led_evaluations"]
    assert ev["reference"] == "D1" and ev["vf_source"]
    assert ev["current_ma"] == (1 if forward else 0)


@pytest.mark.parametrize("high_side", [True, False])
@pytest.mark.parametrize(
    ("return_net", "return_voltage", "resistance", "pin_type", "expected_ma"),
    [
        ("-3.3V", -3.3, "1k3", "output", 4.6 / 1.3),
        ("-3.3V", -3.3, "1k3", "open_emitter", 4.6 / 1.3),
        ("RETURN", 0.1, "330", "output", 1.2 / 0.33),
    ],
)
def test_strict_gpio_source_matches_mapped_high(
    tmp_path, capsys, high_side, return_net, return_voltage, resistance, pin_type, expected_ma
):
    nets = ["+3.3V", "GND", "GPIO", "MID", return_net]
    resistor, led = ("GPIO", return_net) if high_side else (return_net, "GPIO")
    parts = _branch(nets, resistor, led, "A" if high_side else "K", resistance=resistance)
    parts.append(
        _fp_multi_pad(
            nets,
            fp_name="Package_QFP:LQFP",
            ref="U1",
            value="MCU",
            pads=[
                ("1", "GPIO", "GPIO0", pin_type),
                ("2", "+3.3V", "VDDIO", "power_in"),
                ("3", "GND", "VSS", "power_in"),
            ],
        )
    )
    path, _ = _load_pcb(tmp_path, nets, parts)
    (tmp_path / ".kicad-tools.toml").write_text('[led]\nvoltage_map = "voltage_map.json"\n')
    args = [str(path), "--drc-only", "--only", "led_drive_current", "--strict", "--format", "json"]
    vmap = {return_net: return_voltage} if return_net == "RETURN" else {}
    for voltages in (vmap, {**vmap, "GPIO": 3.3}):
        (tmp_path / "voltage_map.json").write_text(json.dumps(voltages))
        rc = check_cmd.main(args)
        data = json.loads(capsys.readouterr().out)
        (ev,) = data["led_evaluations"]
        assert rc == 2
        assert ev["status"] == "warning"
        assert ev["current_ma"] == pytest.approx(expected_ma, abs=0.0001)
        assert len(data["violations"]) == 1


@pytest.mark.parametrize("source", [True, False])
@pytest.mark.parametrize(("pin_type", "dnp"), [("input", False), ("bidirectional", True)])
def test_path_needs_populated_output(tmp_path, source, pin_type, dnp):
    nets = ["+3.3V", "MID", "SIG", "GND"]
    resistor, led = ("SIG", "GND") if source else ("+3.3V", "SIG")
    driver = _fp_multi_pad(
        nets,
        fp_name="Package_QFP:LQFP",
        ref="U1",
        value="IC",
        pads=[
            ("1", "SIG", "AIN", pin_type),
            ("2", "+3.3V", "VDD", "power_in"),
            ("3", "GND", "GND", "power_in"),
        ],
    )
    if dnp:
        driver = driver.replace("(attr smd)", "(attr smd dnp)")
    _, pcb = _load_pcb(tmp_path, nets, [*_branch(nets, resistor, led, "A"), driver])
    (ev,) = evaluate_led_drive_currents(pcb)
    assert ev.status == "not_checked" and "populated" in ev.reason


def test_unmapped_io_rail_and_sheet_identity(tmp_path):
    nets = ["+1V2", "/MCU/VCC", "MID", "SIG", "GND"]
    driver = _fp_multi_pad(
        nets,
        fp_name="Package_QFP:LQFP",
        ref="U1",
        value="IC",
        pads=[
            ("1", "SIG", "GPIO", "output"),
            ("2", "+1V2", "VDD", "power_in"),
            ("3", "/MCU/VCC", "VDDIO", "power_in"),
            ("4", "GND", "GND", "power_in"),
        ],
    )
    _, pcb = _load_pcb(tmp_path, nets, [*_branch(nets, "SIG", "GND", "A"), driver])
    (ev,) = evaluate_led_drive_currents(pcb, LedDriveCurrentConfig(net_voltages={"/BAT/VCC": 12}))
    assert ev.status == "not_checked" and "/MCU/VCC" in ev.reason
    (ev,) = evaluate_led_drive_currents(pcb, LedDriveCurrentConfig(net_voltages={"/MCU/VCC": 3.3}))
    assert ev.current_ma == pytest.approx(1.0)


def test_branch_spanning_signed_rails_reports_forward_drop(tmp_path, capsys):
    nets = ["+5V", "MID", "-5V"]
    path, pcb = _load_pcb(tmp_path, nets, _branch(nets, "+5V", "-5V", "A"))
    (ev,) = evaluate_led_drive_currents(pcb)
    assert ev.supply_voltage_v == 10.0
    assert ev.current_ma == pytest.approx(8000 / 1300)
    assert check_cmd.main([str(path), "--drc-only", "--only", "led_drive_current"]) == 0
    assert f"LED D1: 6.1538 mA, Vf=2 V ({ev.vf_source})" in capsys.readouterr().out


@pytest.mark.parametrize("bright", [False, True])
def test_fitted_resistor_sets_current_with_dnp_alternative(tmp_path, capsys, bright):
    nets = ["+3.3V", "MID", "GND"]
    parts = _branch(nets, "+3.3V", "GND", "A", resistance="330")
    parts.append(
        _fp_two_pad(
            nets,
            fp_name="Resistor_SMD:R_0603",
            ref="R2",
            value="1k",
            net1="+3.3V",
            net2="MID",
            dnp=True,
        )
    )
    path, _ = _load_pcb(tmp_path, nets, parts)
    if bright:
        (tmp_path / ".kicad-tools.toml").write_text("[led.overrides.D1]\nbright = true\n")
    args = [str(path), "--drc-only", "--only", "led_drive_current", "--strict"]
    rc = check_cmd.main([*args, "--format", "json"])
    data = json.loads(capsys.readouterr().out)
    (ev,) = data["led_evaluations"]
    assert ev["status"] == ("overridden" if bright else "warning")
    assert ev["current_ma"] == pytest.approx(1300 / 330, abs=0.0001)
    assert ev["vf_source"] and ev["resistor_ref"] == "R1"
    assert len(data["violations"]) == (0 if bright else 1)
    assert rc == (0 if bright else 2)
    assert check_cmd.main(args) == rc
    assert "LED D1: 3.9394 mA" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("sense", "mapped"),
    [
        ("GND_DETECT", "OTHER"),
        ("VSS_MON", "OTHER"),
        ("/CTRL", "CTRL"),
        ("/IO/ctrl", "/IO/CTRL"),
    ],
)
def test_input_only_return_requires_its_own_voltage_mapping(tmp_path, sense, mapped):
    nets = ["+3.3V", "MID", "GND", sense, mapped]
    ic = _fp_multi_pad(
        nets,
        fp_name="Package_QFP:LQFP",
        ref="U1",
        value="IC",
        pads=[
            ("1", sense, "AIN", "input"),
            ("2", mapped, "GPIO", "output"),
            ("3", "GND", "GND", "power_in"),
        ],
    )
    _, pcb = _load_pcb(tmp_path, nets, [*_branch(nets, "+3.3V", sense, "A"), ic])
    (ev,) = evaluate_led_drive_currents(pcb, LedDriveCurrentConfig(net_voltages={mapped: 0.0}))
    assert ev.status == "not_checked" and sense in ev.reason
    (ev,) = evaluate_led_drive_currents(pcb, LedDriveCurrentConfig(net_voltages={sense: 0.0}))
    assert ev.current_ma == pytest.approx(1.0)


def test_unrelated_grounded_pulldowns_leave_one_led_evaluation(tmp_path):
    from unittest.mock import patch

    from kicad_tools.validate.rules import led_drive_current

    signals = [f"SIG{i}" for i in range(10)]
    nets = ["+3.3V", "MID", "GND", *signals]
    fps = _branch(nets, "+3.3V", "GND", "A")
    for i, signal in enumerate(signals, start=2):
        fps.append(
            _fp_two_pad(
                nets,
                fp_name="Resistor_SMD:R_0603",
                ref=f"R{i}",
                value="10k",
                net1=signal,
                net2="GND",
            )
        )
    _, pcb = _load_pcb(tmp_path, nets, fps)
    config = LedDriveCurrentConfig(net_voltage_ranges=dict.fromkeys(signals, (0.0, 3.3)))
    with patch.object(
        led_drive_current,
        "_evaluate_single_led_at",
        wraps=led_drive_current._evaluate_single_led_at,
    ) as evaluate:
        (ev,) = evaluate_led_drive_currents(pcb, config)
    assert ev.current_ma == pytest.approx(1.0)
    assert evaluate.call_count == 1
