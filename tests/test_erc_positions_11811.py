"""ERC violation positions come from the report's items on KiCad 10 (issue #11811).

``kicad-cli sch erc --format json`` writes no violation-level ``pos`` on any
release measured for #11811; each item carries one instead, in hundredths of a
millimetre up to 10.0.6 and in millimetres from 10.0.7.  Both are labelled
``"coordinate_units": "mm"``.
"""

import json
from pathlib import Path

import pytest

from kicad_tools.cli.erc_cmd import main as erc_main
from kicad_tools.erc.report import (
    ERCReport,
    item_position_scale,
    parse_json_report,
    parse_text_report,
)
from kicad_tools.erc.violation import ERCViolationType

FIXTURES = Path(__file__).parent / "fixtures" / "erc"
PIN_REPORT = FIXTURES / "kicad10_unconnected_pin_11811.json"
PIN_REPORT_TEXT = FIXTURES / "kicad10_unconnected_pin_11811.rpt"
WIRE_REPORT = FIXTURES / "kicad10_floating_wire_7170.json"

PIN_1 = (160.02, 90.17)
PIN_2 = (160.02, 92.71)


def _json_report(version: str | None, violations: list[dict]) -> str:
    data: dict = {
        "source": "probe.kicad_sch",
        "coordinate_units": "mm",
        "sheets": [{"path": "/", "uuid_path": "/", "violations": violations}],
    }
    if version is not None:
        data["kicad_version"] = version
    return json.dumps(data)


def _pin_violation(x: float, y: float) -> dict:
    return {
        "type": "pin_not_connected",
        "severity": "error",
        "description": "Pin not connected",
        "items": [
            {
                "description": "Symbol J2 Pin 2 [Pin_2, Passive, Line]",
                "pos": {"x": x, "y": y},
                "uuid": "77777777-7777-7777-7777-777777777777",
            }
        ],
    }


class TestItemPositionScale:
    """Schematic millimetres per unit of an ERC JSON item ``pos``, by release."""

    @pytest.mark.parametrize("version", ["8.0.9", "9.0.9", "10.0.5", "10.0.6"])
    def test_hundredths_of_a_millimetre_before_10_0_7(self, version):
        report = parse_json_report(_json_report(version, [_pin_violation(1.6002, 0.9271)]))

        v = report.violations[0]
        assert v.pos_x == pytest.approx(PIN_2[0])
        assert v.pos_y == pytest.approx(PIN_2[1])

    @pytest.mark.parametrize("version", ["10.0.7", "10.0.8", "10.0.9", "11.0.0"])
    def test_millimetres_from_10_0_7(self, version):
        report = parse_json_report(_json_report(version, [_pin_violation(*PIN_2)]))

        v = report.violations[0]
        assert v.pos_x == pytest.approx(PIN_2[0])
        assert v.pos_y == pytest.approx(PIN_2[1])

    def test_report_without_version_keeps_reported_units(self):
        report = parse_json_report(_json_report(None, [_pin_violation(*PIN_2)]))

        v = report.violations[0]
        assert v.pos_x == pytest.approx(PIN_2[0])
        assert v.pos_y == pytest.approx(PIN_2[1])

    @pytest.mark.parametrize(
        ("version", "scale"),
        [
            ("8.0.9", 100.0),
            ("9.0.9", 100.0),
            ("10.0.6", 100.0),
            ("10.0.7", 1.0),
            ("10.0.8", 1.0),
            ("", 1.0),
            ("nightly-2026-12-21", 1.0),
        ],
    )
    def test_item_position_scale(self, version, scale):
        assert item_position_scale(version) == scale


class TestViolationPosition:
    def test_pinned_image_report_places_pins_at_schematic_mm(self):
        report = ERCReport.load(PIN_REPORT)
        assert report.kicad_version == "10.0.6"

        pins = report.by_type(ERCViolationType.PIN_NOT_CONNECTED)
        assert [(v.pos_x, v.pos_y) for v in pins] == [PIN_1, PIN_2]

    def test_text_report_places_pins_at_schematic_mm(self):
        report = ERCReport.load(PIN_REPORT_TEXT)

        pins = report.by_type(ERCViolationType.PIN_NOT_CONNECTED)
        assert [(v.pos_x, v.pos_y) for v in pins] == [PIN_1, PIN_2]

    def test_violation_level_pos_is_kept_as_reported(self):
        violation = _pin_violation(1.6002, 0.9271)
        violation["pos"] = {"x": 120.0, "y": 60.0}

        v = parse_json_report(_json_report("10.0.6", [violation])).violations[0]
        assert (v.pos_x, v.pos_y) == (120.0, 60.0)
        assert v.item_positions == [PIN_2]

    def test_every_item_position_is_kept(self):
        report = ERCReport.load(WIRE_REPORT)

        dangling = report.by_type(ERCViolationType.WIRE_DANGLING)[0]
        assert (dangling.pos_x, dangling.pos_y) == (50.8, 50.8)
        assert dangling.item_positions == [(50.8, 50.8), (76.2, 50.8)]
        endpoints = report.by_type(ERCViolationType.UNCONNECTED_WIRE_ENDPOINT)
        assert [(v.pos_x, v.pos_y) for v in endpoints] == [(50.8, 50.8), (76.2, 50.8)]

    def test_text_report_keeps_every_item_position_in_order(self):
        text = (
            "ERC report (2026-12-21T19:25:25, Encoding UTF8)\n"
            "***** Sheet /\n"
            "[wire_dangling]: Wires not connected to anything\n"
            "    ; error\n"
            "    @(50.80 mm, 50.80 mm): Horizontal Wire, length 25.40 mm\n"
            "    @(76.20 mm, 50.80 mm): Vertical Wire, length 12.70 mm\n"
        )

        v = parse_text_report(text).violations[0]
        assert (v.pos_x, v.pos_y) == (50.8, 50.8)
        assert v.item_positions == [(50.8, 50.8), (76.2, 50.8)]

    @pytest.mark.parametrize(
        "violation",
        [
            {**_pin_violation(1.6002, 0.9271), "items": []},
            {**_pin_violation(1.6002, 0.9271), "items": [{"description": "Symbol J2 Pin 2"}]},
            {
                **_pin_violation(1.6002, 0.9271),
                "items": [{"description": "Symbol J2 Pin 2", "pos": {"x": None, "y": None}}],
            },
        ],
    )
    def test_no_item_position_means_no_position(self, violation):
        v = parse_json_report(_json_report("10.0.8", [violation])).violations[0]

        assert v.pos_x is None
        assert v.pos_y is None
        assert not v.has_position
        assert v.position is None
        assert v.location_str == "/"
        assert v.to_dict()["position"] is None

    def test_text_violation_without_location_has_no_position(self):
        v = parse_text_report("[pin_not_connected]: Pin not connected\n    ; error\n").violations[0]

        assert v.pos_x is None
        assert v.pos_y is None
        assert not v.has_position
        assert v.location_str == ""
        assert v.to_dict()["position"] is None

    def test_to_dict_lists_item_positions(self):
        report = ERCReport.load(WIRE_REPORT)

        d = report.by_type(ERCViolationType.WIRE_DANGLING)[0].to_dict()
        assert d["position"] == {"x": 50.8, "y": 50.8}
        assert d["item_positions"] == [{"x": 50.8, "y": 50.8}, {"x": 76.2, "y": 50.8}]

    def test_location_and_str_use_the_item_position(self):
        v = parse_json_report(_json_report("10.0.6", [_pin_violation(1.6002, 0.9271)])).violations[
            0
        ]

        assert v.location_str == "/ at (160.0, 92.7)"
        assert str(v).endswith("at / at (160.0, 92.7)")


class TestErcJsonOutput:
    def test_position_is_null_when_the_report_has_none(self, tmp_path, capsys):
        path = tmp_path / "erc.json"
        path.write_text(_json_report("10.0.8", [{**_pin_violation(1.6002, 0.9271), "items": []}]))

        erc_main([str(path), "--format", "json"])

        data = json.loads(capsys.readouterr().out)
        assert data["violations"][0]["position"] is None

    def test_position_comes_from_items_on_a_kicad10_report(self, tmp_path, capsys):
        path = tmp_path / "erc.json"
        path.write_text(PIN_REPORT.read_text())

        erc_main([str(path), "--format", "json"])

        data = json.loads(capsys.readouterr().out)
        pins = [v for v in data["violations"] if v["type"] == "pin_not_connected"]
        assert [v["position"] for v in pins] == [
            {"x": PIN_1[0], "y": PIN_1[1]},
            {"x": PIN_2[0], "y": PIN_2[1]},
        ]
