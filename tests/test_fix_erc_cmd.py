"""Tests for the fix-erc command."""

import contextlib
import io
import json
import re
import shutil
from pathlib import Path

import pytest

from kicad_tools.cli.fix_erc_cmd import FixERCResult, _apply_fixes, main
from kicad_tools.erc.report import ERCReport
from kicad_tools.erc.violation import ERCViolation, ERCViolationType, Severity

# ── Fixture paths ─────────────────────────────────────────────────────

FIXTURE_DIR = Path(__file__).parent / "fixtures"
ERC_FIXTURE_DIR = FIXTURE_DIR / "erc"
SAMPLE_ERC_FIXABLE = FIXTURE_DIR / "sample_erc_fixable.json"
# Real ``kicad-cli sch erc`` output from the pinned 10.0.6 image (issue #11811).
PIN_SCHEMATIC = ERC_FIXTURE_DIR / "kicad10_unconnected_pin_11811.kicad_sch"
PIN_REPORT = ERC_FIXTURE_DIR / "kicad10_unconnected_pin_11811.json"
PIN_REPORT_TEXT = ERC_FIXTURE_DIR / "kicad10_unconnected_pin_11811.rpt"
WIRE_SCHEMATIC = ERC_FIXTURE_DIR / "kicad10_floating_wire_7170.kicad_sch"
WIRE_REPORT = ERC_FIXTURE_DIR / "kicad10_floating_wire_7170.json"

# Minimal schematic for error handling
MINIMAL_SCHEMATIC = """\
(kicad_sch
\t(version 20231120)
\t(generator "kicadtools_test")
\t(uuid "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")
\t(paper "A4")
\t(lib_symbols
\t\t(symbol "power:PWR_FLAG"
\t\t\t(power)
\t\t\t(symbol "PWR_FLAG_0_0"
\t\t\t\t(pin power_out line
\t\t\t\t\t(at 0 0 270)
\t\t\t\t\t(length 0)
\t\t\t\t\t(name "pwr")
\t\t\t\t\t(number "1")
\t\t\t\t)
\t\t\t)
\t\t)
\t)
)
"""


# ── Helpers to build schematics whose pin ends sit at known positions ─


def _uuid(n: int) -> str:
    return f"{n:08x}-0000-4000-8000-{n:012x}"


_PIN_LIB_SYMBOL = """\
\t\t(symbol "test:Pin"
\t\t\t(pin_names (offset 1.016) hide)
\t\t\t(symbol "Pin_1_1"
\t\t\t\t(pin passive line (at 0 0 180)
\t\t\t\t\t(length 2.54)
\t\t\t\t\t(name "~")
\t\t\t\t\t(number "1")
\t\t\t\t)
\t\t\t)
\t\t)
"""
_PWR_IN_LIB_SYMBOL = """\
\t\t(symbol "test:PwrIn"
\t\t\t(symbol "PwrIn_1_1"
\t\t\t\t(pin power_in line (at 0 0 90)
\t\t\t\t\t(length 0)
\t\t\t\t\t(name "VCC")
\t\t\t\t\t(number "1")
\t\t\t\t)
\t\t\t)
\t\t)
"""
_GND_LIB_SYMBOL = """\
\t\t(symbol "power:GND"
\t\t\t(power)
\t\t\t(pin_names (offset 0) hide)
\t\t\t(symbol "GND_1_1"
\t\t\t\t(pin power_in line (at 0 0 270)
\t\t\t\t\t(length 0)
\t\t\t\t\t(name "GND")
\t\t\t\t\t(number "1")
\t\t\t\t)
\t\t\t)
\t\t)
"""


def _coord(value: float) -> str:
    return str(float(value))


def _placed(n: int, lib_id: str, x: float, y: float, ref: str) -> str:
    at = f"{_coord(x)} {_coord(y)} 0"
    return (
        "\t(symbol\n"
        f'\t\t(lib_id "{lib_id}")\n'
        f"\t\t(at {at})\n"
        "\t\t(unit 1)\n"
        f'\t\t(uuid "{_uuid(n)}")\n'
        f'\t\t(property "Reference" "{ref}"\n'
        f"\t\t\t(at {at})\n"
        "\t\t\t(effects\n"
        "\t\t\t\t(font\n"
        "\t\t\t\t\t(size 1.27 1.27)\n"
        "\t\t\t\t)\n"
        "\t\t\t\t(hide yes)\n"
        "\t\t\t)\n"
        "\t\t)\n"
        '\t\t(property "Value" "X"\n'
        f"\t\t\t(at {at})\n"
        "\t\t\t(effects\n"
        "\t\t\t\t(font\n"
        "\t\t\t\t\t(size 1.27 1.27)\n"
        "\t\t\t\t)\n"
        "\t\t\t\t(hide yes)\n"
        "\t\t\t)\n"
        "\t\t)\n"
        '\t\t(pin "1"\n'
        f'\t\t\t(uuid "{_uuid(1000 + n)}")\n'
        "\t\t)\n"
        "\t\t(instances\n"
        '\t\t\t(project "test"\n'
        f'\t\t\t\t(path "/{_uuid(0)}"\n'
        f'\t\t\t\t\t(reference "{ref}")\n'
        "\t\t\t\t\t(unit 1)\n"
        "\t\t\t\t)\n"
        "\t\t\t)\n"
        "\t\t)\n"
        "\t)\n"
    )


def _wire(n: int, start: tuple[float, float], end: tuple[float, float]) -> str:
    return (
        "\t(wire\n"
        "\t\t(pts\n"
        f"\t\t\t(xy {_coord(start[0])} {_coord(start[1])}) (xy {_coord(end[0])} {_coord(end[1])})\n"
        "\t\t)\n"
        "\t\t(stroke\n"
        "\t\t\t(width 0)\n"
        "\t\t\t(type default)\n"
        "\t\t)\n"
        f'\t\t(uuid "{_uuid(n)}")\n'
        "\t)\n"
    )


def _no_connect(n: int, at: tuple[float, float]) -> str:
    return (
        f'\t(no_connect\n\t\t(at {_coord(at[0])} {_coord(at[1])})\n\t\t(uuid "{_uuid(n)}")\n\t)\n'
    )


def _schematic_text(
    pins: list[tuple[float, float]] = (),
    power_in: list[tuple[float, float]] = (),
    gnds: list[tuple[float, float]] = (),
    wires: list[tuple[tuple[float, float], tuple[float, float]]] = (),
    no_connects: list[tuple[float, float]] = (),
) -> str:
    """A schematic whose pin ends sit exactly at *pins*, *power_in* and *gnds*."""
    n = 10
    body: list[str] = []
    for x, y in pins:
        n += 1
        body.append(_placed(n, "test:Pin", x, y, f"J{n}"))
    for x, y in power_in:
        n += 1
        body.append(_placed(n, "test:PwrIn", x, y, f"U{n}"))
    for x, y in gnds:
        n += 1
        body.append(_placed(n, "power:GND", x, y, f"#PWR{n}"))
    for start, end in wires:
        n += 1
        body.append(_wire(n, start, end))
    for at in no_connects:
        n += 1
        body.append(_no_connect(n, at))
    return (
        "(kicad_sch\n"
        "\t(version 20231120)\n"
        '\t(generator "kicadtools_test")\n'
        f'\t(uuid "{_uuid(0)}")\n'
        '\t(paper "A4")\n'
        "\t(lib_symbols\n"
        + _PIN_LIB_SYMBOL
        + _PWR_IN_LIB_SYMBOL
        + _GND_LIB_SYMBOL
        + "\t)\n"
        + "".join(body)
        + "\t(sheet_instances\n"
        '\t\t(path "/"\n'
        '\t\t\t(page "1")\n'
        "\t\t)\n"
        "\t)\n"
        ")\n"
    )


def _write_schematic(directory: Path, **layout) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "board.kicad_sch"
    path.write_text(_schematic_text(**layout))
    return path


# ── Helpers to build reports ──────────────────────────────────────────


def _make_violation(
    vtype: ERCViolationType,
    type_str: str,
    description: str,
    pos_x: float,
    pos_y: float,
    sheet: str = "/",
) -> ERCViolation:
    return ERCViolation(
        type=vtype,
        type_str=type_str,
        severity=Severity.ERROR,
        description=description,
        sheet=sheet,
        pos_x=pos_x,
        pos_y=pos_y,
        items=[],
    )


def _make_report(violations: list[ERCViolation]) -> ERCReport:
    return ERCReport(
        source_file="test.kicad_sch",
        kicad_version="8.0.0",
        coordinate_units="mm",
        violations=violations,
    )


def _item_violation(
    type_str: str,
    x: float,
    y: float,
    *,
    severity: str = "error",
    description: str = "Pin not connected",
    sheet: str = "/",
) -> dict:
    """A violation shaped like kicad-cli's: no violation-level ``pos``, one item."""
    return {
        "sheet": sheet,
        "type": type_str,
        "severity": severity,
        "description": description,
        "items": [
            {
                "description": "Symbol J2 Pin 2 [Pin_2, Passive, Line]",
                "pos": {"x": x, "y": y},
                "uuid": "77777777-7777-7777-7777-777777777777",
            }
        ],
    }


def _kicad_report(version: str, violations: list[dict]) -> str:
    sheets: dict[str, list[dict]] = {}
    for violation in violations:
        item = dict(violation)
        item.pop("sheet", None)
        sheets.setdefault(violation.get("sheet", "/"), []).append(item)
    return json.dumps(
        {
            "source": "board.kicad_sch",
            "kicad_version": version,
            "coordinate_units": "mm",
            "sheets": [{"path": path, "violations": items} for path, items in sheets.items()],
        }
    )


def _write_report(tmp_path: Path, text: str, name: str = "erc.json") -> Path:
    path = tmp_path / name
    path.write_text(text)
    return path


def _run_json(sch: Path, report: Path, *extra: str) -> tuple[int, dict]:
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = main([str(sch), "--erc-report", str(report), "--format", "json", *extra])
    return code, json.loads(buffer.getvalue())


def _pin_not_connected_at(x: float, y: float) -> ERCViolation:
    return _make_violation(
        ERCViolationType.PIN_NOT_CONNECTED,
        "pin_not_connected",
        "Pin not connected",
        pos_x=x,
        pos_y=y,
    )


def _power_pin_not_driven_at(x: float, y: float) -> ERCViolation:
    return _make_violation(
        ERCViolationType.POWER_PIN_NOT_DRIVEN,
        "power_pin_not_driven",
        "Input Power pin not driven",
        pos_x=x,
        pos_y=y,
    )


# ── Tests: dry-run prints plan without modifying files ────────────────


class TestDryRun:
    """Dry-run should preview fixes without writing any files."""

    def test_dry_run_no_file_modification(self, tmp_path):
        """--dry-run should not modify the schematic file."""
        sch_file = _write_schematic(
            tmp_path,
            power_in=[(100.0, 50.0), (150.0, 75.0)],
            pins=[(120.0, 60.0), (130.0, 70.0), (200.0, 100.0)],
        )
        original_content = sch_file.read_text()

        report_file = tmp_path / "erc.json"
        report_file.write_text(SAMPLE_ERC_FIXABLE.read_text())

        main([str(sch_file), "--erc-report", str(report_file), "--dry-run", "--format", "json"])

        # File should be unchanged
        assert sch_file.read_text() == original_content

    def test_dry_run_reports_fix_count(self, tmp_path, capsys):
        """--dry-run should report the number of fixes it would apply."""
        sch_file = _write_schematic(
            tmp_path,
            power_in=[(100.0, 50.0), (150.0, 75.0)],
            pins=[(120.0, 60.0), (130.0, 70.0), (200.0, 100.0)],
        )

        report_file = tmp_path / "erc.json"
        report_file.write_text(SAMPLE_ERC_FIXABLE.read_text())

        exit_code = main(
            [str(sch_file), "--erc-report", str(report_file), "--dry-run", "--format", "json"]
        )

        captured = capsys.readouterr()
        data = json.loads(captured.out)
        assert data["dry_run"] is True
        # 2 pwr_flag + 2 no_connect; the fifth violation is on /subsheet
        assert data["total_fixed"] == 4
        assert data["pwr_flag_inserted"] == 2
        assert data["no_connect_inserted"] == 2
        assert data["skipped_no_target"] == 1
        assert exit_code == 1

    def test_dry_run_and_apply_agree(self, tmp_path):
        """The dry-run plan lists exactly the repairs an apply run makes."""
        layout = {"pins": [(160.02, 90.17), (160.02, 92.71)]}
        report = _write_report(
            tmp_path,
            _kicad_report(
                "10.0.6",
                [
                    _item_violation("pin_not_connected", 1.6002, 0.9017),
                    _item_violation("pin_not_connected", 1.6002, 0.9271),
                ],
            ),
        )

        dry_sch = _write_schematic(tmp_path / "dry", **layout)
        _, dry = _run_json(dry_sch, report, "--dry-run")
        apply_sch = _write_schematic(tmp_path / "apply", **layout)
        _, applied = _run_json(apply_sch, report)

        assert dry["actions"] == applied["actions"]
        assert [(a["x"], a["y"]) for a in applied["actions"]] == [(160.02, 90.17), (160.02, 92.71)]


# ── Tests: power_pin_not_driven fix ──────────────────────────────────


class TestPowerPinNotDriven:
    """power_pin_not_driven violations should produce PWR_FLAG insertions."""

    def test_pwr_flag_coordinates(self, tmp_path):
        """PWR_FLAG should be placed on the power pin the violation reports."""
        violations = [_power_pin_not_driven_at(100.0, 50.0)]
        report = _make_report(violations)
        sch_file = _write_schematic(tmp_path, power_in=[(100.0, 50.0)])

        result = _apply_fixes(sch_file, report, dry_run=True, quiet=True)

        assert result.pwr_flag_inserted == 1
        assert len(result.actions) == 1
        action = result.actions[0]
        assert action.action == "insert_pwr_flag"
        assert action.x == 100.0
        assert action.y == pytest.approx(50.0, abs=0.01)

    def test_multiple_pwr_flags(self, tmp_path):
        """Multiple power_pin_not_driven violations each get a PWR_FLAG."""
        violations = [
            _power_pin_not_driven_at(100.0, 50.0),
            _power_pin_not_driven_at(150.0, 75.0),
        ]
        report = _make_report(violations)
        sch_file = _write_schematic(tmp_path, power_in=[(100.0, 50.0), (150.0, 75.0)])

        result = _apply_fixes(sch_file, report, dry_run=True, quiet=True)

        assert result.pwr_flag_inserted == 2

    def test_stock_power_symbol_pin_is_a_target(self, tmp_path):
        """A power symbol's own pin counts as the power pin the report points at."""
        violations = [_power_pin_not_driven_at(25.4, 149.86)]
        report = _make_report(violations)
        sch_file = _write_schematic(tmp_path, gnds=[(25.4, 149.86)])

        result = _apply_fixes(sch_file, report, dry_run=True, quiet=True)

        assert result.pwr_flag_inserted == 1

    def test_no_power_pin_at_position_leaves_schematic_untouched(self, tmp_path, monkeypatch):
        """Without a power pin at the violation position nothing is inserted."""
        inserted: list[tuple[float, float]] = []
        monkeypatch.setattr(
            "kicad_tools.schematic.models.elements_mixin.SchematicElementsMixin.add_pwr_flag",
            lambda self, x, y: inserted.append((x, y)),
        )
        sch_file = _write_schematic(tmp_path, pins=[(100.0, 50.0)])
        original = sch_file.read_bytes()
        report = _make_report([_power_pin_not_driven_at(100.0, 50.0)])

        result = _apply_fixes(sch_file, report, dry_run=False, quiet=True)

        assert inserted == []
        assert result.pwr_flag_inserted == 0
        assert result.skipped_no_target == 1
        assert sch_file.read_bytes() == original


# ── Tests: pin_not_connected fix ─────────────────────────────────────


class TestPinNotConnected:
    """pin_not_connected violations should produce no-connect markers."""

    def test_no_connect_at_exact_position(self, tmp_path):
        """No-connect marker should be placed at the exact pin position."""
        violations = [_pin_not_connected_at(120.0, 60.0)]
        report = _make_report(violations)
        sch_file = _write_schematic(tmp_path, pins=[(120.0, 60.0)])

        result = _apply_fixes(sch_file, report, dry_run=True, quiet=True)

        assert result.no_connect_inserted == 1
        assert len(result.actions) == 1
        action = result.actions[0]
        assert action.action == "insert_no_connect"
        assert action.x == 120.0
        assert action.y == 60.0

    def test_multiple_no_connects(self, tmp_path):
        """Multiple pin_not_connected violations each get a no-connect marker."""
        violations = [_pin_not_connected_at(120.0, 60.0), _pin_not_connected_at(130.0, 70.0)]
        report = _make_report(violations)
        sch_file = _write_schematic(tmp_path, pins=[(120.0, 60.0), (130.0, 70.0)])

        result = _apply_fixes(sch_file, report, dry_run=True, quiet=True)

        assert result.no_connect_inserted == 2


# ── Tests: unknown violations are skipped ────────────────────────────


class TestUnknownViolations:
    """Unknown/unhandled violation types should be skipped, not cause errors."""

    def test_unknown_type_skipped(self):
        """UNKNOWN violations should be counted as skipped."""
        violations = [
            _make_violation(
                ERCViolationType.UNKNOWN,
                "some_exotic_rule",
                "Exotic check failed",
                pos_x=50.0,
                pos_y=50.0,
            ),
        ]
        report = _make_report(violations)

        result = _apply_fixes(Path("dummy.kicad_sch"), report, dry_run=True, quiet=True)

        assert result.skipped_unknown == 1
        assert result.total_fixed == 0
        assert result.total_violations == 0  # unknown not counted in targeted

    def test_unknown_with_fixable_mixed(self, tmp_path):
        """Unknown violations mixed with fixable ones; fixable are processed normally."""
        violations = [
            _make_violation(
                ERCViolationType.UNKNOWN,
                "unknown_rule",
                "Some unknown check",
                pos_x=10.0,
                pos_y=10.0,
            ),
            _pin_not_connected_at(100.0, 50.0),
        ]
        report = _make_report(violations)
        sch_file = _write_schematic(tmp_path, pins=[(100.0, 50.0)])

        result = _apply_fixes(sch_file, report, dry_run=True, quiet=True)

        assert result.skipped_unknown == 1
        assert result.no_connect_inserted == 1
        assert result.total_fixed == 1

    def test_unknown_generates_warning(self, capsys):
        """Unknown violations should produce a warning message."""
        violations = [
            _make_violation(
                ERCViolationType.UNKNOWN,
                "exotic_check",
                "Exotic check failed",
                pos_x=50.0,
                pos_y=50.0,
            ),
        ]
        report = _make_report(violations)

        _apply_fixes(Path("dummy.kicad_sch"), report, dry_run=True, quiet=False)

        captured = capsys.readouterr()
        assert "Warning: Skipping UNKNOWN violation type 'exotic_check'" in captured.err


# ── Tests: exit code behavior ────────────────────────────────────────


class TestExitCode:
    """Exit code should reflect fix completeness."""

    def test_exit_code_zero_when_all_fixed(self, tmp_path):
        """Exit code 0 when all targeted violations are fixed."""
        sch_file = _write_schematic(tmp_path, pins=[(100.0, 50.0)])

        report_data = {
            "source": "board.kicad_sch",
            "kicad_version": "8.0.0",
            "coordinate_units": "mm",
            "sheets": [
                {
                    "path": "/",
                    "violations": [
                        {
                            "type": "pin_not_connected",
                            "severity": "error",
                            "description": "Pin 1 not connected",
                            "pos": {"x": 100, "y": 50},
                            "items": [],
                            "excluded": False,
                        }
                    ],
                }
            ],
        }
        report_file = tmp_path / "erc.json"
        report_file.write_text(json.dumps(report_data))

        # dry-run so we don't need a real schematic
        exit_code = main([str(sch_file), "--erc-report", str(report_file), "--dry-run", "--quiet"])
        assert exit_code == 0

    def test_exit_code_zero_no_violations(self, tmp_path):
        """Exit code 0 when there are zero violations."""
        sch_file = tmp_path / "board.kicad_sch"
        sch_file.write_text(MINIMAL_SCHEMATIC)

        report_data = {
            "source": "board.kicad_sch",
            "kicad_version": "8.0.0",
            "coordinate_units": "mm",
            "sheets": [],
        }
        report_file = tmp_path / "erc.json"
        report_file.write_text(json.dumps(report_data))

        exit_code = main([str(sch_file), "--erc-report", str(report_file), "--quiet"])
        assert exit_code == 0

    def test_exit_code_zero_when_duplicates_all_resolved(self, tmp_path):
        """Exit code 0 when all violations share a position and one fix covers them all.

        Regression test for the skipped_duplicate accounting bug: when two violations
        share the same coordinates, total_violations==2, total_fixed==1, and
        skipped_duplicate==1.  The exit-code formula must subtract skipped_duplicate
        so that remaining==0 and the command returns 0.
        """
        sch_file = _write_schematic(tmp_path, pins=[(100.0, 50.0)])

        report_data = {
            "source": "board.kicad_sch",
            "kicad_version": "8.0.0",
            "coordinate_units": "mm",
            "sheets": [
                {
                    "path": "/",
                    "violations": [
                        {
                            "type": "pin_not_connected",
                            "severity": "error",
                            "description": "Pin 1 not connected",
                            "pos": {"x": 100, "y": 50},
                            "items": [],
                            "excluded": False,
                        },
                        {
                            "type": "pin_not_connected",
                            "severity": "error",
                            "description": "Pin 2 not connected",
                            "pos": {"x": 100, "y": 50},
                            "items": [],
                            "excluded": False,
                        },
                    ],
                }
            ],
        }
        report_file = tmp_path / "erc.json"
        report_file.write_text(json.dumps(report_data))

        exit_code = main([str(sch_file), "--erc-report", str(report_file), "--dry-run", "--quiet"])
        assert exit_code == 0


# ── Tests: duplicate position handling ───────────────────────────────


class TestDuplicatePositions:
    """Multiple violations at the same position should not insert duplicate markers."""

    def test_duplicate_no_connect_position(self, tmp_path):
        """Two pin_not_connected at same position should insert only one marker."""
        violations = [_pin_not_connected_at(120.0, 60.0), _pin_not_connected_at(120.0, 60.0)]
        report = _make_report(violations)
        sch_file = _write_schematic(tmp_path, pins=[(120.0, 60.0)])

        result = _apply_fixes(sch_file, report, dry_run=True, quiet=True)

        assert result.no_connect_inserted == 1
        assert result.skipped_duplicate == 1

    def test_duplicate_pwr_flag_position(self, tmp_path):
        """Two power_pin_not_driven at same position should insert only one PWR_FLAG."""
        violations = [_power_pin_not_driven_at(100.0, 50.0)] * 2
        report = _make_report(violations)
        sch_file = _write_schematic(tmp_path, power_in=[(100.0, 50.0)])

        result = _apply_fixes(sch_file, report, dry_run=True, quiet=True)

        assert result.pwr_flag_inserted == 1
        assert result.skipped_duplicate == 1

    def test_pin_already_marked_is_not_marked_twice(self, tmp_path):
        """A pin that already carries a no-connect counts as resolved and is left alone."""
        sch_file = _write_schematic(tmp_path, pins=[(120.0, 60.0)], no_connects=[(120.0, 60.0)])
        original = sch_file.read_bytes()
        report = _make_report([_pin_not_connected_at(120.0, 60.0)])

        result = _apply_fixes(sch_file, report, dry_run=False, quiet=True)

        assert result.no_connect_inserted == 0
        assert result.skipped_duplicate == 1
        assert sch_file.read_bytes() == original


# ── Tests: JSON fixture loading ──────────────────────────────────────


class TestFixtureLoading:
    """Test loading the sample_erc_fixable.json fixture."""

    def test_fixture_loads(self):
        """The fixture should parse correctly as an ERC report."""
        report = ERCReport.load(SAMPLE_ERC_FIXABLE)
        assert report.violation_count == 5
        assert len(report.by_type(ERCViolationType.POWER_PIN_NOT_DRIVEN)) == 2
        assert len(report.by_type(ERCViolationType.PIN_NOT_CONNECTED)) == 3

    def test_fixture_has_subsheet_violations(self):
        """Fixture should include violations from subsheet paths."""
        report = ERCReport.load(SAMPLE_ERC_FIXABLE)
        subsheet_violations = report.by_sheet("/subsheet")
        assert len(subsheet_violations) == 1


# ── Tests: output format ─────────────────────────────────────────────


class TestOutputFormat:
    """Test the different output formats."""

    def test_json_output(self, tmp_path, capsys):
        """JSON output should be valid JSON with expected fields."""
        sch_file = _write_schematic(
            tmp_path,
            power_in=[(100.0, 50.0), (150.0, 75.0)],
            pins=[(120.0, 60.0), (130.0, 70.0), (200.0, 100.0)],
        )

        report_file = tmp_path / "erc.json"
        report_file.write_text(SAMPLE_ERC_FIXABLE.read_text())

        main([str(sch_file), "--erc-report", str(report_file), "--dry-run", "--format", "json"])

        captured = capsys.readouterr()
        data = json.loads(captured.out)
        assert "total_violations" in data
        assert "total_fixed" in data
        assert "skipped_no_target" in data
        assert "actions" in data
        assert isinstance(data["actions"], list)

    def test_summary_output(self, tmp_path, capsys):
        """Summary output should include fix counts."""
        sch_file = _write_schematic(
            tmp_path,
            power_in=[(100.0, 50.0), (150.0, 75.0)],
            pins=[(120.0, 60.0), (130.0, 70.0), (200.0, 100.0)],
        )

        report_file = tmp_path / "erc.json"
        report_file.write_text(SAMPLE_ERC_FIXABLE.read_text())

        main([str(sch_file), "--erc-report", str(report_file), "--dry-run", "--format", "summary"])

        captured = capsys.readouterr()
        assert "Would fix" in captured.out
        assert "PWR_FLAG" in captured.out
        assert "No repair target in this schematic: 1" in captured.out

    def test_text_output_names_unrepaired_violations(self, tmp_path, capsys):
        """Text output should say how many violations had no repair target."""
        sch_file = _write_schematic(tmp_path, pins=[(160.02, 92.71)])
        report_file = _write_report(
            tmp_path,
            _kicad_report(
                "10.0.8",
                [
                    _item_violation("pin_not_connected", 160.02, 92.71),
                    _item_violation("pin_not_connected", 170.0, 100.0),
                ],
            ),
        )

        main([str(sch_file), "--erc-report", str(report_file), "--dry-run"])

        captured = capsys.readouterr()
        assert "NO REPAIR TARGET (1 violation(s))" in captured.out
        assert "1 violation(s) remain unfixed" in captured.out


# ── Tests: error handling ────────────────────────────────────────────


class TestErrorHandling:
    """Test error cases."""

    def test_missing_schematic_file(self, capsys):
        """Should return error when schematic file doesn't exist."""
        exit_code = main(["nonexistent.kicad_sch", "--erc-report", "dummy.json"])
        assert exit_code == 1

    def test_wrong_file_extension(self, tmp_path, capsys):
        """Should return error for non-.kicad_sch files."""
        wrong_file = tmp_path / "board.kicad_pcb"
        wrong_file.write_text("")
        exit_code = main([str(wrong_file)])
        assert exit_code == 1

    def test_missing_erc_report(self, tmp_path, capsys):
        """Should return error when ERC report path doesn't exist."""
        sch_file = tmp_path / "board.kicad_sch"
        sch_file.write_text(MINIMAL_SCHEMATIC)
        exit_code = main([str(sch_file), "--erc-report", str(tmp_path / "missing.json")])
        assert exit_code == 1


# ── Tests: FixERCResult dataclass ────────────────────────────────────


class TestFixERCResult:
    """Test FixERCResult properties."""

    def test_total_fixed(self):
        result = FixERCResult(pwr_flag_inserted=2, no_connect_inserted=3)
        assert result.total_fixed == 5

    def test_total_skipped(self):
        result = FixERCResult(skipped_unknown=1, skipped_duplicate=2)
        assert result.total_skipped == 3


# ── Tests: unhandled but non-UNKNOWN types ───────────────────────────


class TestUnhandledTypes:
    """Non-fixable, non-UNKNOWN types should not be in the fix count."""

    def test_label_dangling_not_fixed(self):
        """LABEL_DANGLING is not auto-fixable; should not count as targeted."""
        violations = [
            _make_violation(
                ERCViolationType.LABEL_DANGLING,
                "label_dangling",
                "Label not connected",
                pos_x=50.0,
                pos_y=50.0,
            ),
        ]
        report = _make_report(violations)

        result = _apply_fixes(Path("dummy.kicad_sch"), report, dry_run=True, quiet=True)

        assert result.total_violations == 0
        assert result.total_fixed == 0
        # Not counted as unknown since it has a known type
        assert result.skipped_unknown == 0

    def test_warning_types_not_skipped_as_unknown(self):
        """pin_to_pin, isolated_pin_label, single_global_label should not count as unknown."""
        violations = [
            _make_violation(
                ERCViolationType.PIN_TO_PIN,
                "pin_to_pin",
                "Conflicting pin types on net",
                pos_x=50.0,
                pos_y=50.0,
            ),
            _make_violation(
                ERCViolationType.ISOLATED_PIN_LABEL,
                "isolated_pin_label",
                "Label connected to only one pin",
                pos_x=60.0,
                pos_y=60.0,
            ),
            _make_violation(
                ERCViolationType.SINGLE_GLOBAL_LABEL,
                "single_global_label",
                "Global label appears only once",
                pos_x=70.0,
                pos_y=70.0,
            ),
        ]
        report = _make_report(violations)

        result = _apply_fixes(Path("dummy.kicad_sch"), report, dry_run=True, quiet=True)

        assert result.skipped_unknown == 0
        assert result.total_fixed == 0
        # These are known types, not auto-fixable, so not in targeted count
        assert result.total_violations == 0

    def test_lib_symbol_mismatch_not_skipped_as_unknown(self):
        """lib_symbol_mismatch and footprint_link_issues should not count as unknown."""
        violations = [
            _make_violation(
                ERCViolationType.LIB_SYMBOL_MISMATCH,
                "lib_symbol_mismatch",
                "Symbol does not match library",
                pos_x=80.0,
                pos_y=80.0,
            ),
            _make_violation(
                ERCViolationType.FOOTPRINT_LINK_ISSUES,
                "footprint_link_issues",
                "Footprint does not match filters",
                pos_x=90.0,
                pos_y=90.0,
            ),
        ]
        report = _make_report(violations)

        result = _apply_fixes(Path("dummy.kicad_sch"), report, dry_run=True, quiet=True)

        assert result.skipped_unknown == 0

    def test_mixed_new_types_with_fixable(self, tmp_path):
        """New types mixed with fixable pin_not_connected; fixable processed normally."""
        violations = [
            _make_violation(
                ERCViolationType.LIB_SYMBOL_MISMATCH,
                "lib_symbol_mismatch",
                "Symbol mismatch",
                pos_x=50.0,
                pos_y=50.0,
            ),
            _pin_not_connected_at(100.0, 50.0),
        ]
        report = _make_report(violations)
        sch_file = _write_schematic(tmp_path, pins=[(100.0, 50.0)])

        result = _apply_fixes(sch_file, report, dry_run=True, quiet=True)

        assert result.skipped_unknown == 0
        assert result.no_connect_inserted == 1
        assert result.total_fixed == 1


# ── Tests: repairs land on the violation, not the sheet origin (#11811) ─

PIN_1 = (160.02, 90.17)
PIN_2 = (160.02, 92.71)


def _no_connect_positions(text: str) -> list[tuple[float, float]]:
    return [
        (float(x), float(y))
        for x, y in re.findall(r"\(no_connect\s+\(at ([\d.]+) ([\d.]+)\)", text)
    ]


class TestRepairLandsOnViolation:
    """A repair is written where the report's item position says, on every release."""

    @pytest.mark.parametrize(
        ("version", "factor"),
        [("10.0.6", 0.01), ("8.0.9", 0.01), ("9.0.9", 0.01), ("10.0.7", 1.0), ("10.0.8", 1.0)],
    )
    def test_no_connect_lands_on_each_unconnected_pin(self, tmp_path, version, factor):
        """The item ``pos`` becomes schematic mm for the reporting release."""
        sch_file = tmp_path / "board.kicad_sch"
        shutil.copy(PIN_SCHEMATIC, sch_file)
        report = _write_report(
            tmp_path,
            _kicad_report(
                version,
                [
                    _item_violation("pin_not_connected", PIN_1[0] * factor, PIN_1[1] * factor),
                    _item_violation("pin_not_connected", PIN_2[0] * factor, PIN_2[1] * factor),
                ],
            ),
        )

        exit_code, data = _run_json(sch_file, report)

        assert exit_code == 0
        assert data["total_fixed"] == 2
        assert data["skipped_no_target"] == 0
        assert [(a["x"], a["y"]) for a in data["actions"]] == [PIN_1, PIN_2]
        assert _no_connect_positions(sch_file.read_text()) == [PIN_1, PIN_2]

    def test_pinned_image_report_repairs_j2(self, tmp_path):
        """Real kicad-cli 10.0.6 output: the markers land on J2 pins 1 and 2."""
        sch_file = tmp_path / "board.kicad_sch"
        shutil.copy(PIN_SCHEMATIC, sch_file)

        exit_code, data = _run_json(sch_file, PIN_REPORT)

        assert exit_code == 0
        assert data["total_fixed"] == 2
        assert data["actions"][1]["x"] == PIN_2[0]
        assert data["actions"][1]["y"] == PIN_2[1]
        assert _no_connect_positions(sch_file.read_text()) == [PIN_1, PIN_2]

    def test_pinned_image_text_report_makes_the_same_edit(self, tmp_path):
        """The ``--format report`` output of the same run yields the same schematic edit."""
        json_sch = tmp_path / "json" / "board.kicad_sch"
        text_sch = tmp_path / "text" / "board.kicad_sch"
        for sch in (json_sch, text_sch):
            sch.parent.mkdir()
            shutil.copy(PIN_SCHEMATIC, sch)

        assert main([str(json_sch), "--erc-report", str(PIN_REPORT), "--quiet"]) == 0
        assert main([str(text_sch), "--erc-report", str(PIN_REPORT_TEXT), "--quiet"]) == 0

        assert _no_connect_positions(json_sch.read_text()) == [PIN_1, PIN_2]
        assert _no_connect_positions(text_sch.read_text()) == [PIN_1, PIN_2]

    def test_violation_without_item_position_leaves_schematic_identical(self, tmp_path):
        """No position in the report means no edit and a non-zero exit."""
        sch_file = tmp_path / "board.kicad_sch"
        shutil.copy(PIN_SCHEMATIC, sch_file)
        original = sch_file.read_bytes()
        report = _write_report(
            tmp_path,
            _kicad_report(
                "10.0.8",
                [
                    {
                        "type": "pin_not_connected",
                        "severity": "error",
                        "description": "Pin not connected",
                        "items": [{"description": "Symbol J2 Pin 2 [Pin_2, Passive, Line]"}],
                    }
                ],
            ),
        )

        exit_code, data = _run_json(sch_file, report)

        assert sch_file.read_bytes() == original
        assert exit_code == 1
        assert data["total_fixed"] == 0
        assert data["skipped_no_target"] == 1

    def test_origin_is_never_a_fallback_position(self, tmp_path):
        """A position-less violation is not repaired even where a pin ends at (0, 0)."""
        sch_file = _write_schematic(tmp_path, pins=[(0.0, 0.0)])
        original = sch_file.read_bytes()
        report = _write_report(
            tmp_path,
            _kicad_report(
                "10.0.8",
                [
                    {
                        "type": "pin_not_connected",
                        "severity": "error",
                        "description": "Pin not connected",
                        "items": [],
                    }
                ],
            ),
        )

        exit_code, data = _run_json(sch_file, report)

        assert sch_file.read_bytes() == original
        assert exit_code == 1
        assert data["total_fixed"] == 0

    @pytest.mark.parametrize(
        ("version", "x", "y"),
        [
            ("10.0.8", 170.0, 100.0),
            ("10.0.8", 1.6002, 0.9271),
            ("10.0.6", 160.02, 92.71),
        ],
    )
    def test_position_without_a_pin_end_leaves_schematic_identical(self, tmp_path, version, x, y):
        """Nothing is written where the schematic holds no pin end, wrong scale included."""
        sch_file = tmp_path / "board.kicad_sch"
        shutil.copy(PIN_SCHEMATIC, sch_file)
        original = sch_file.read_bytes()
        report = _write_report(
            tmp_path, _kicad_report(version, [_item_violation("pin_not_connected", x, y)])
        )

        exit_code, data = _run_json(sch_file, report)

        assert sch_file.read_bytes() == original
        assert exit_code == 1
        assert data["total_fixed"] == 0
        assert data["skipped_no_target"] == 1

    def test_pin_joined_by_a_wire_is_not_marked(self, tmp_path):
        """A wire end at the position means the report no longer describes this schematic."""
        sch_file = _write_schematic(
            tmp_path, pins=[(120.0, 60.0)], wires=[((120.0, 60.0), (140.0, 60.0))]
        )
        original = sch_file.read_bytes()
        report = _make_report([_pin_not_connected_at(120.0, 60.0)])

        result = _apply_fixes(sch_file, report, dry_run=False, quiet=True)

        assert result.no_connect_inserted == 0
        assert result.skipped_no_target == 1
        assert sch_file.read_bytes() == original

    def test_violation_on_another_sheet_is_not_repaired_in_this_file(self, tmp_path):
        """Only the file's own sheet is edited; a sub-sheet finding is left to that file."""
        sch_file = _write_schematic(tmp_path, pins=[(200.0, 100.0)])
        original = sch_file.read_bytes()
        report = _write_report(
            tmp_path,
            _kicad_report(
                "10.0.8",
                [_item_violation("pin_not_connected", 200.0, 100.0, sheet="/subsheet")],
            ),
        )

        exit_code, data = _run_json(sch_file, report)

        assert sch_file.read_bytes() == original
        assert exit_code == 1
        assert data["skipped_no_target"] == 1

    def test_wire_types_from_real_kicad10_report(self, tmp_path):
        """Real 10.0.6 output on the floating-wire schematic: every dangling wire goes."""
        sch_file = tmp_path / "board.kicad_sch"
        shutil.copy(WIRE_SCHEMATIC, sch_file)

        exit_code, data = _run_json(sch_file, WIRE_REPORT)

        assert exit_code == 0
        assert data["total_violations"] == 3
        assert data["total_fixed"] + data["skipped_duplicate"] == 3
        assert data["wires_removed"] >= 1
        assert "(wire" not in sch_file.read_text()

    def test_wire_removal_keeps_neighbouring_wires(self, tmp_path):
        """Only the wire at the violation position is removed, not one 2.54 mm away."""
        neighbour = ((50.8, 53.34), (76.2, 53.34))
        sch_file = _write_schematic(tmp_path, wires=[((50.8, 50.8), (76.2, 50.8)), neighbour])
        report = _make_report(
            [
                _make_violation(
                    ERCViolationType.UNCONNECTED_WIRE_ENDPOINT,
                    "unconnected_wire_endpoint",
                    "Unconnected wire endpoint",
                    pos_x=50.8,
                    pos_y=50.8,
                )
            ]
        )

        result = _apply_fixes(sch_file, report, dry_run=False, quiet=True)

        assert result.wires_removed == 1
        assert result.skipped_no_target == 0
        assert f"(xy {_coord(neighbour[0][0])} {_coord(neighbour[0][1])})" in sch_file.read_text()

    def test_wire_position_without_a_wire_end_leaves_schematic_identical(self, tmp_path):
        """No wire end at the position: no edit and a non-zero exit."""
        sch_file = tmp_path / "board.kicad_sch"
        shutil.copy(WIRE_SCHEMATIC, sch_file)
        original = sch_file.read_bytes()
        report = _write_report(
            tmp_path, _kicad_report("10.0.8", [_item_violation("wire_dangling", 60.0, 50.8)])
        )

        exit_code, data = _run_json(sch_file, report)

        assert sch_file.read_bytes() == original
        assert exit_code == 1
        assert data["skipped_no_target"] == 1

    def test_dangling_group_is_planned_once(self, tmp_path):
        """Both wires of a dangling group are removed, and only that group is reported."""
        sch_file = tmp_path / "board.kicad_sch"
        shutil.copy(WIRE_SCHEMATIC, sch_file)

        _, dry = _run_json(sch_file, WIRE_REPORT, "--dry-run")

        assert dry["dry_run"] is True
        assert dry["wires_removed"] == 1
        assert dry["skipped_duplicate"] == 2
        assert "(wire" in sch_file.read_text()


def test_kicad_cli_round_trip_clears_the_finding(tmp_path):
    """ERC, fix-erc, ERC: the pin finding is gone and no dangling marker replaces it."""
    from kicad_tools.cli.runner import find_kicad_cli, run_erc

    if find_kicad_cli() is None:
        pytest.skip("kicad-cli not installed")

    sch_file = tmp_path / "board.kicad_sch"
    shutil.copy(PIN_SCHEMATIC, sch_file)

    assert main([str(sch_file), "--quiet"]) == 0

    result = run_erc(sch_file)
    assert result.success
    try:
        remaining = {v.type for v in ERCReport.load(result.output_path).violations}
    finally:
        result.output_path.unlink(missing_ok=True)

    assert ERCViolationType.PIN_NOT_CONNECTED not in remaining
    assert ERCViolationType.NO_CONNECT_DANGLING not in remaining
    assert _no_connect_positions(sch_file.read_text()) == [PIN_1, PIN_2]
