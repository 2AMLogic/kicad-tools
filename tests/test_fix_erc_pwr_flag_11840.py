"""Where ``kct fix-erc`` puts a PWR_FLAG for ``power_pin_not_driven`` (issue #11840).

A PWR_FLAG pin ends at the flag's own position, so the flag clears the
violation only when that position is a point of the undriven pin's net.
"""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path

import pytest

from kicad_tools.cli.fix_erc_cmd import _apply_fixes, main
from kicad_tools.cli.runner import find_kicad_cli, run_erc
from kicad_tools.erc.report import ERCReport
from kicad_tools.erc.violation import ERCViolation, ERCViolationType, Severity
from kicad_tools.schematic.models import Schematic
from tests._fix_erc_fixtures import (
    ground,
    plus5v,
    pwr_flag,
    regulator,
    resistor,
    wire,
    write_schematic,
)

REPO = Path(__file__).resolve().parents[1]
BOARD01_SCHEMATIC = REPO / "boards/01-voltage-divider/output/voltage_divider.kicad_sch"

UNRESOLVED_TYPES = (
    ERCViolationType.POWER_PIN_NOT_DRIVEN,
    ERCViolationType.PIN_NOT_CONNECTED,
    ERCViolationType.NO_CONNECT_DANGLING,
    ERCViolationType.NO_CONNECT_CONNECTED,
)


def _undriven(x: float, y: float, sheet: str = "/") -> ERCViolation:
    return ERCViolation(
        type=ERCViolationType.POWER_PIN_NOT_DRIVEN,
        type_str="power_pin_not_driven",
        severity=Severity.ERROR,
        description="Input Power pin not driven by any Output Power pins",
        sheet=sheet,
        pos_x=x,
        pos_y=y,
        items=[],
    )


def _report(*violations: ERCViolation) -> ERCReport:
    return ERCReport(source_file="board.kicad_sch", violations=list(violations))


def _flags(sch_file: Path) -> list[tuple[float, float]]:
    """Positions of the PWR_FLAGs on ``sch_file``, sorted."""
    sch = Schematic.load(sch_file)
    return sorted((pwr.x, pwr.y) for pwr in sch.power_symbols if pwr.is_power_flag)


def _run_json(sch_file: Path, report: ERCReport, *extra: str) -> tuple[int, dict]:
    report_file = sch_file.parent / "erc.json"
    report_file.write_text(
        json.dumps(
            {
                "sheets": [
                    {
                        "path": v.sheet or "/",
                        "violations": [
                            {
                                "type": v.type_str,
                                "severity": "error",
                                "description": v.description,
                                "pos": {"x": v.pos_x, "y": v.pos_y},
                                "items": [],
                            }
                        ],
                    }
                    for v in report.violations
                ]
            }
        )
    )
    stdout = io.StringIO()
    with contextlib.redirect_stdout(stdout):
        code = main([str(sch_file), "--erc-report", str(report_file), "--format", "json", *extra])
    return code, json.loads(stdout.getvalue())


# ── The flag lands on the undriven pin ─────────────────────────────────


class TestFlagGoesOnTheUndrivenPin:
    @pytest.mark.parametrize("reported", [(25.4, 30.48), (25.405, 30.475)])
    def test_power_pin_at_the_end_of_a_wire(self, tmp_path, reported):
        """The flag goes on the pin itself, at the end of a horizontal wire."""
        sch_file = write_schematic(
            tmp_path, ground(1, 25.4, 30.48), wire(2, (25.4, 30.48), (44.45, 30.48))
        )

        result = _apply_fixes(sch_file, _report(_undriven(*reported)), dry_run=False, quiet=True)

        assert [(a.x, a.y) for a in result.actions] == [(25.4, 30.48)]
        assert _flags(sch_file) == [(25.4, 30.48)]
        assert result.skipped_no_target == 0

    @pytest.mark.parametrize(
        ("rotation", "pin_end"), [(0, (60.035, 34.92)), (180, (60.035, 45.08))]
    )
    def test_component_power_pin_end_not_the_symbol_origin(self, tmp_path, rotation, pin_end):
        """A component's power-input pin anchors the flag at the pin's end."""
        sch_file = write_schematic(tmp_path, regulator(1, 60.035, 40.0, rotation=rotation))

        result = _apply_fixes(sch_file, _report(_undriven(*pin_end)), dry_run=False, quiet=True)

        assert _flags(sch_file) == [pin_end]
        assert result.pwr_flag_inserted == 1

    def test_dry_run_plans_the_same_flag_and_writes_nothing(self, tmp_path):
        dry_file = write_schematic(tmp_path / "dry", ground(1, 25.4, 30.48))
        apply_file = write_schematic(tmp_path / "apply", ground(1, 25.4, 30.48))
        report = _report(_undriven(25.4, 30.48))
        before = dry_file.read_bytes()

        planned = _apply_fixes(dry_file, report, dry_run=True, quiet=True)
        applied = _apply_fixes(apply_file, report, dry_run=False, quiet=True)

        assert planned.actions == applied.actions
        assert [(a.x, a.y) for a in planned.actions] == [(25.4, 30.48)]
        assert dry_file.read_bytes() == before
        assert _flags(dry_file) == []
        assert _flags(apply_file) == [(25.4, 30.48)]

    def test_repeated_violations_on_one_pin_insert_one_flag(self, tmp_path):
        sch_file = write_schematic(tmp_path, ground(1, 25.4, 30.48))

        result = _apply_fixes(
            sch_file,
            _report(_undriven(25.4, 30.48), _undriven(25.4, 30.48)),
            dry_run=False,
            quiet=True,
        )

        assert result.pwr_flag_inserted == 1
        assert result.skipped_duplicate == 1
        assert _flags(sch_file) == [(25.4, 30.48)]


# ── Nothing to connect to: the schematic stays as it is ────────────────


class TestNothingToConnectTo:
    def test_wire_end_without_a_power_pin_leaves_the_schematic_untouched(self, tmp_path):
        """A wire end where no power-input pin ends is nothing to connect a flag to."""
        sch_file = write_schematic(tmp_path, wire(1, (25.4, 33.02), (44.45, 33.02)))
        before = sch_file.read_bytes()

        code, data = _run_json(sch_file, _report(_undriven(25.4, 33.02)))

        assert sch_file.read_bytes() == before
        assert data["pwr_flag_inserted"] == 0
        assert data["total_fixed"] == 0
        assert data["skipped_no_target"] == 1
        assert code == 1

    def test_violation_on_another_sheet_is_not_repaired_here(self, tmp_path):
        sch_file = write_schematic(tmp_path, ground(1, 25.4, 30.48))
        before = sch_file.read_bytes()

        result = _apply_fixes(
            sch_file, _report(_undriven(25.4, 30.48, sheet="/sub")), dry_run=False, quiet=True
        )

        assert sch_file.read_bytes() == before
        assert result.pwr_flag_inserted == 0
        assert result.skipped_no_target == 1

    def test_a_pwr_flag_is_not_a_power_pin(self, tmp_path):
        sch_file = write_schematic(tmp_path, pwr_flag(1, 25.4, 30.48))
        before = sch_file.read_bytes()

        result = _apply_fixes(sch_file, _report(_undriven(25.4, 30.48)), dry_run=False, quiet=True)

        assert sch_file.read_bytes() == before
        assert result.pwr_flag_inserted == 0
        assert result.skipped_no_target == 1

    def test_mixed_report_fixes_what_it_can_and_exits_nonzero(self, tmp_path):
        sch_file = write_schematic(tmp_path, ground(1, 25.4, 30.48))

        code, data = _run_json(sch_file, _report(_undriven(25.4, 30.48), _undriven(25.4, 149.86)))

        assert _flags(sch_file) == [(25.4, 30.48)]
        assert data["pwr_flag_inserted"] == 1
        assert data["skipped_no_target"] == 1
        assert code == 1


# ── A flag already on the pin ─────────────────────────────────────────


class TestFlagAlreadyThere:
    def test_a_flag_already_on_the_pin_is_not_duplicated(self, tmp_path):
        """A stale report naming a pin that already carries a flag adds nothing."""
        sch_file = write_schematic(tmp_path, ground(1, 25.4, 30.48), pwr_flag(2, 25.4, 30.48))
        before = sch_file.read_bytes()

        code, data = _run_json(sch_file, _report(_undriven(25.4, 30.48)))

        assert sch_file.read_bytes() == before
        assert data["pwr_flag_inserted"] == 0
        assert data["skipped_duplicate"] == 1
        assert code == 0

    def test_nearby_flag_is_not_a_duplicate(self, tmp_path):
        sch_file = write_schematic(
            tmp_path,
            plus5v(1, 25.4, 43.18),
            ground(2, 25.404, 43.18),
            pwr_flag(3, 25.404, 43.18),
        )
        code, data = _run_json(sch_file, _report(_undriven(25.4, 43.18)))
        assert code == 0
        assert data["skipped_duplicate"] == 0
        assert data["pwr_flag_inserted"] == 1
        assert _flags(sch_file) == [(25.4, 43.18), (25.404, 43.18)]

    def test_planned_flag_prevents_conflicting_no_connect(self, tmp_path):
        sch_file = write_schematic(tmp_path, regulator(1, 50.8, 50.8))
        undriven = _undriven(50.8, 45.72)
        unconnected = ERCViolation(
            type=ERCViolationType.PIN_NOT_CONNECTED,
            type_str="pin_not_connected",
            severity=Severity.ERROR,
            description="Pin not connected",
            sheet="/",
            pos_x=50.8,
            pos_y=45.72,
            items=[],
        )
        report = _report(undriven, unconnected)
        original = sch_file.read_bytes()
        dry_code, dry = _run_json(sch_file, report, "--dry-run")
        assert sch_file.read_bytes() == original
        code, applied = _run_json(sch_file, report)
        assert code == dry_code == 1
        assert dry.pop("dry_run") is True
        assert applied.pop("dry_run") is False
        assert dry == applied
        assert applied["pwr_flag_inserted"] == 1
        assert applied["no_connect_inserted"] == 0
        assert applied["skipped_no_target"] == 1
        assert not Schematic.load(sch_file).no_connects


# ── A kicad-cli text report ───────────────────────────────────────────


class TestKicadTextReport:
    def test_reported_pin_position_receives_the_flag(self, tmp_path):
        """The ``@(x mm, y mm)`` line of a text report names the pin to flag."""
        report_file = tmp_path / "erc.rpt"
        report_file.write_text(
            "ERC report (2026-12-21T20:14:05, Encoding UTF8)\n"
            "Report includes: Errors, Warnings, Exclusions\n"
            "\n"
            "***** Sheet /\n"
            "[power_pin_not_driven]: Input Power pin not driven by any Output Power pins\n"
            "    ; error\n"
            "    @(25.40 mm, 30.48 mm): Symbol #PWR01 Pin 1 [VIN, Power input, Line]\n"
        )
        sch_file = write_schematic(tmp_path, ground(1, 25.4, 30.48))

        code = main([str(sch_file), "--erc-report", str(report_file), "--quiet"])

        assert code == 0
        assert _flags(sch_file) == [(25.4, 30.48)]


# ── ERC, fix-erc, ERC again, on kicad-cli ─────────────────────────────


class TestErcRoundTrip:
    @staticmethod
    def _erc(sch_file: Path, tag: str) -> ERCReport:
        cli = find_kicad_cli()
        if cli is None:
            pytest.skip("kicad-cli not installed")
        output = sch_file.parent / f"{tag}.json"
        result = run_erc(sch_file, output_path=output, format="json", kicad_cli=cli)
        assert result.success, result.stderr
        return ERCReport.load(output)

    @classmethod
    def _round_trip(cls, sch_file: Path) -> tuple[ERCReport, ERCReport]:
        before = cls._erc(sch_file, "before")
        code = main(
            [str(sch_file), "--erc-report", str(sch_file.parent / "before.json"), "--quiet"]
        )
        assert code == 0
        return before, cls._erc(sch_file, "after")

    @staticmethod
    def _undriven_positions(report: ERCReport) -> list[tuple[float, float]]:
        return sorted(
            (v.pos_x, v.pos_y) for v in report.by_type(ERCViolationType.POWER_PIN_NOT_DRIVEN)
        )

    @staticmethod
    def _left_unresolved(report: ERCReport) -> list[tuple[str, float, float]]:
        return sorted(
            (v.type_str, v.pos_x, v.pos_y)
            for v in report.violations
            if v.type in UNRESOLVED_TYPES and not v.excluded
        )

    def test_board01_power_pins_without_flags(self, tmp_path):
        """Board 01 with its two PWR_FLAGs deleted: the issue's reproduction."""
        sch_file = tmp_path / "voltage_divider.kicad_sch"
        sch = Schematic.load(BOARD01_SCHEMATIC)
        assert sum(1 for pwr in sch.power_symbols if pwr.is_power_flag) == 2
        sch.power_symbols = [pwr for pwr in sch.power_symbols if not pwr.is_power_flag]
        sch.write(sch_file)

        before, after = self._round_trip(sch_file)

        assert self._undriven_positions(before) == [(25.4, 30.48), (25.4, 149.86)]
        assert self._left_unresolved(after) == []
        assert _flags(sch_file) == [(25.4, 30.48), (25.4, 149.86)]

    def test_vertical_rail_and_pin_to_pin_power(self, tmp_path):
        """+5V sitting on a resistor pin, and GND below a vertical wire."""
        sch_file = write_schematic(
            tmp_path,
            resistor(1, 26.035, 46.99),
            plus5v(2, 26.035, 43.18),
            wire(3, (26.035, 50.8), (26.035, 60.96)),
            ground(4, 26.035, 60.96),
        )

        before, after = self._round_trip(sch_file)

        assert self._undriven_positions(before) == [(26.035, 43.18), (26.035, 60.96)]
        assert self._left_unresolved(after) == []
        assert _flags(sch_file) == [(26.035, 43.18), (26.035, 60.96)]

    def test_nearby_flag_on_another_net(self, tmp_path):
        sch_file = write_schematic(
            tmp_path,
            resistor(1, 25.4, 46.99),
            plus5v(2, 25.4, 43.18),
            ground(3, 25.4, 50.8),
            ground(4, 25.404, 43.18),
            pwr_flag(5, 25.404, 43.18),
        )
        before, after = self._round_trip(sch_file)
        assert self._undriven_positions(before) == [(25.4, 43.18)]
        assert self._left_unresolved(after) == []
        assert _flags(sch_file) == [(25.4, 43.18), (25.404, 43.18)]

    def test_flag_on_open_power_pin_does_not_add_no_connect(self, tmp_path):
        sch_file = write_schematic(
            tmp_path,
            regulator(1, 50.8, 50.8),
            ground(2, 50.8, 55.88),
        )
        before = self._erc(sch_file, "before")
        assert self._undriven_positions(before) == [(50.8, 45.72)]
        assert before.by_type(ERCViolationType.PIN_NOT_CONNECTED)
        original = sch_file.read_bytes()
        dry = _apply_fixes(sch_file, before, dry_run=True, quiet=True)
        assert sch_file.read_bytes() == original
        applied = _apply_fixes(sch_file, before, dry_run=False, quiet=True)
        assert dry == applied
        assert applied.pwr_flag_inserted == 1
        assert applied.no_connect_inserted == 0
        assert applied.skipped_no_target == 1
        after = self._erc(sch_file, "after")
        assert self._left_unresolved(after) == [("pin_not_connected", 50.8, 45.72)]
        code, data = _run_json(sch_file, after)
        assert code == 1
        assert data["skipped_no_target"] == 1
        assert data["no_connect_inserted"] == 0
