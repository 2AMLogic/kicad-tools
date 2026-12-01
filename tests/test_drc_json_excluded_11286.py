"""kicad-cli's ``"excluded": true`` flag keeps a waived finding out of the gate (Issue #11286).

``kicad-cli pcb drc --format json --severity-all`` keeps a finding the board
owner excluded in KiCad: the finding keeps its own ``"severity"`` and gains a
boolean ``"excluded": true`` (non-excluded findings carry no such key).
``_parse_kicad_cli_json`` never read that key, so an excluded error or warning
counted as live and failed the ``kct drc`` gate on a waived finding.  This is
the JSON counterpart of the `` (excluded)`` text suffix (Issue #11265).

Only a ``--severity-all`` report lists exclusions at all: without the flag
kicad-cli omits an excluded entry outright (``kct drc <board>`` runs without
it), whereas ``run_geometric_drc`` and ``kct readiness`` request all severities
and gate on ``is_error`` of the parsed report.

An excluded finding classifies ``Severity.INFO`` -- the non-gating value
``_JSON_SEVERITIES`` already gives KiCad's ``exclusion`` / ``ignore`` -- and
stays listed, adding nothing to ``error_count`` / ``warning_count`` / ``passed``.
Only the boolean ``true`` establishes an exclusion: an absent key, ``false``
or a malformed value keeps the original severity.

The fixtures are byte-faithful captures of real ``kicad-cli pcb drc --format
json --severity-all`` output (kicad-cli ``CAPTURE_KICAD_VERSION`` with the
pinned ``src/kicad_tools/data/kicad-config/10.0`` tables in a scratch
``KICAD_CONFIG_HOME``), taken on a scratch copy of
``tests/fixtures/drc_7188/case_a.kicad_pcb`` beside a ``case_a.kicad_pro``
whose ``board.design_settings.drc_exclusions`` and ``board.drc_exclusions``
both hold::

    lib_footprint_mismatch|141000000|87500000|b2281a9a-5484-5f92-b7c3-38e5a4261e90|00000000-0000-0000-0000-000000000000

(J1, at (141, 87.5) mm).  ``kicad10_excluded_11286.json`` is the board as
committed, with ``lib_footprint_mismatch`` at its default ``warning``;
``kicad10_excluded_error_11286.json`` is the same board with the project's
``board.design_settings.rule_severities.lib_footprint_mismatch`` set to
``"error"``.  Both carry three ``lib_footprint_mismatch`` findings -- R1 and D1
live, J1 excluded -- plus the unrouted board's three error ``unconnected_items``.

ON A KICAD-CLI BUMP: re-capture both fixtures as above, reconcile any diff,
then bump ``CAPTURE_KICAD_VERSION`` to the payload's ``kicad_version``.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from kicad_tools.cli import drc_cmd
from kicad_tools.drc import DRCReport, Severity
from kicad_tools.drc.report import parse_json_report

FIXTURES = Path(__file__).parent / "fixtures" / "drc"

# KiCad version the fixtures were captured from. Bump when re-capturing.
CAPTURE_KICAD_VERSION = "10.0.8"

J1_UUID = "b2281a9a-5484-5f92-b7c3-38e5a4261e90"

# (fixture, severity kicad-cli gave every lib_footprint_mismatch finding)
CAPTURES = [
    ("kicad10_excluded_11286.json", "warning"),
    ("kicad10_excluded_error_11286.json", "error"),
]
LIVE_SEVERITY = {"warning": Severity.WARNING, "error": Severity.ERROR}


def _fixture(name: str) -> Path:
    return FIXTURES / name


def _by_reference(report: DRCReport) -> dict[str, object]:
    """The report's geometric findings keyed by their affected footprint."""
    return {v.items[0].removeprefix("Footprint "): v for v in report.violations}


# Hand-authored kicad-cli JSON findings, in the shape the captures pin.
LIVE = {
    "type": "lib_footprint_mismatch",
    "severity": "error",
    "description": "Footprint 'R_0805_2012Metric' does not match copy in library 'Resistor_SMD'",
    "items": [{"description": "Footprint R1", "pos": {"x": 148.5, "y": 85.5}}],
}
EXCLUDED = {
    **LIVE,
    "comment": "",
    "description": (
        "Footprint 'PinHeader_1x02_P2.54mm_Vertical' does not match copy in "
        "library 'Connector_PinHeader_2.54mm'"
    ),
    "excluded": True,
    "items": [{"description": "Footprint J1", "pos": {"x": 141.0, "y": 87.5}}],
}
OPEN = {
    "type": "unconnected_items",
    "severity": "error",
    "description": "Missing connection between items",
    "items": [
        {"description": "PTH pad 1 [VCC] of J1", "pos": {"x": 141.0, "y": 86.23}},
        {"description": "Pad 1 [VCC] of R1 on F.Cu", "pos": {"x": 147.5, "y": 85.5}},
    ],
}
PARITY = {
    "type": "footprint_missing_on_board",
    "severity": "error",
    "description": "Footprint 'R1' not found on board",
    "items": [],
}


def _kicad_cli_report(
    violations: list[dict] | None = None,
    *,
    unconnected: list[dict] | None = None,
    parity: list[dict] | None = None,
) -> dict:
    return {
        "source": "case_a.kicad_pcb",
        "date": "2026-12-01T09:22:08",
        "coordinate_units": "mm",
        "included_severities": ["error", "warning", "exclusion"],
        "kicad_version": CAPTURE_KICAD_VERSION,
        "violations": violations or [],
        "unconnected_items": unconnected or [],
        "schematic_parity": parity or [],
    }


def _write(tmp_path: Path, data: dict, name: str = "drc_report.json") -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(data))
    return path


# ---------------------------------------------------------------------------
# The captures pin what kicad-cli really emits
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("fixture", "live"), CAPTURES)
def test_capture_pins_the_real_flag_shape(fixture, live):
    data = json.loads(_fixture(fixture).read_text())
    assert data["kicad_version"] == CAPTURE_KICAD_VERSION
    # ``--severity-all`` is what makes kicad-cli list exclusions at all.
    assert data["included_severities"] == ["error", "warning", "exclusion"]
    by_ref = {v["items"][0]["description"]: v for v in data["violations"]}
    assert set(by_ref) == {"Footprint R1", "Footprint D1", "Footprint J1"}
    assert by_ref["Footprint J1"]["excluded"] is True
    assert "excluded" not in by_ref["Footprint R1"]
    assert "excluded" not in by_ref["Footprint D1"]
    # kicad-cli leaves the severity alone: an excluded ERROR stays "error".
    assert {v["severity"] for v in by_ref.values()} == {live}


def test_capture_is_the_board_behind_the_drc_7188_fixture():
    """The excluded finding is J1 of ``case_a.kicad_pcb``."""
    board = (Path(__file__).parent / "fixtures" / "drc_7188" / "case_a.kicad_pcb").read_text()
    assert J1_UUID in board
    data = json.loads(_fixture("kicad10_excluded_11286.json").read_text())
    assert data["source"] == "case_a.kicad_pcb"
    assert data["violations"][-1]["items"][0]["uuid"] == J1_UUID


# ---------------------------------------------------------------------------
# Parsed report
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("fixture", "live"), CAPTURES)
def test_excluded_finding_is_info_and_keeps_its_details(fixture, live):
    report = parse_json_report(_fixture(fixture).read_text(), fixture)
    assert report.report_source == "kicad-cli"
    # Listed, not dropped.
    assert len(report.violations) == 3
    j1 = _by_reference(report)["J1"]
    assert j1.severity == Severity.INFO
    assert j1.is_info and not j1.is_error and not j1.is_warning
    # Only the severity changes: type, items, position and uuid are kicad-cli's.
    assert j1.type_str == "lib_footprint_mismatch"
    assert j1.items == ["Footprint J1"]
    assert [(loc.x_mm, loc.y_mm) for loc in j1.locations] == [(141.0, 87.5)]
    assert j1.item_uuids == [J1_UUID]
    assert j1.message.startswith("Footprint 'PinHeader_1x02_P2.54mm_Vertical' does not match")
    for ref in ("R1", "D1"):
        assert _by_reference(report)[ref].severity == LIVE_SEVERITY[live]
    assert report.infos == [j1]


@pytest.mark.parametrize(
    ("fixture", "live", "counts", "passed"),
    [
        ("kicad10_excluded_11286.json", "warning", (0, 2, 1), True),
        ("kicad10_excluded_error_11286.json", "error", (2, 0, 1), False),
    ],
)
def test_excluded_finding_adds_nothing_to_the_gate(fixture, live, counts, passed):
    report = parse_json_report(_fixture(fixture).read_text())
    assert (report.error_count, report.warning_count, report.info_count) == counts
    assert report.passed is passed
    summary = report.summary()
    assert (summary["errors"], summary["warnings"], summary["infos"]) == counts
    # The unrouted board's opens are a separate collection, untouched.
    assert len(report.unconnected_items) == 3
    assert all(u.severity == Severity.ERROR for u in report.unconnected_items)
    assert report.blocking_count == 3 + counts[0]


@pytest.mark.parametrize(("fixture", "live"), CAPTURES)
def test_report_load_agrees_with_parse_json_report(fixture, live):
    report = DRCReport.load(_fixture(fixture))
    assert report.report_source == "kicad-cli"
    assert _by_reference(report)["J1"].severity == Severity.INFO
    assert _by_reference(report)["R1"].severity == LIVE_SEVERITY[live]
    assert report.info_count == 1


@pytest.mark.parametrize(
    ("fixture", "live", "counts"),
    [
        ("kicad10_excluded_11286.json", "warning", (0, 3, 0)),
        ("kicad10_excluded_error_11286.json", "error", (3, 0, 0)),
    ],
)
def test_removing_the_exclusion_restores_the_finding(tmp_path, fixture, live, counts):
    """Without the flag kicad-cli emits the same finding with no ``excluded`` key."""
    data = json.loads(_fixture(fixture).read_text())
    for v in data["violations"]:
        v.pop("excluded", None)
        v.pop("comment", None)
    report = DRCReport.load(_write(tmp_path, data))
    assert _by_reference(report)["J1"].severity == LIVE_SEVERITY[live]
    assert (report.error_count, report.warning_count, report.info_count) == counts
    assert report.passed is (live == "warning")


@pytest.mark.parametrize(
    "extra",
    [
        pytest.param({}, id="absent"),
        pytest.param({"excluded": False}, id="false"),
        pytest.param({"excluded": "false"}, id="string-false"),
        pytest.param({"excluded": "true"}, id="string-true"),
        pytest.param({"excluded": 1}, id="one"),
        pytest.param({"excluded": 0}, id="zero"),
        pytest.param({"excluded": None}, id="null"),
        pytest.param({"excluded": [True]}, id="list"),
        pytest.param({"excluded": {"value": True}}, id="object"),
    ],
)
def test_only_the_boolean_true_establishes_an_exclusion(extra):
    report = parse_json_report(json.dumps(_kicad_cli_report([{**LIVE, **extra}])))
    assert [v.severity for v in report.violations] == [Severity.ERROR]
    assert report.error_count == 1


def test_every_section_honors_the_flag_in_its_own_collection():
    """The sections share a decoder; the flag does not move a finding between them."""
    report = parse_json_report(
        json.dumps(
            _kicad_cli_report(
                [EXCLUDED, LIVE],
                unconnected=[{**OPEN, "excluded": True}],
                parity=[{**PARITY, "excluded": True}],
            )
        )
    )
    assert [v.items for v in report.violations] == [["Footprint J1"], ["Footprint R1"]]
    assert [v.severity for v in report.violations] == [Severity.INFO, Severity.ERROR]
    assert [v.severity for v in report.unconnected_items] == [Severity.INFO]
    assert [v.severity for v in report.schematic_parity] == [Severity.INFO]
    assert report.schematic_parity[0].type_str == "footprint_missing_on_board"
    # An excluded open is a waived open: it is not a blocking connectivity error.
    assert report.connectivity_errors() == []
    assert [v.items for v in report.blocking_items()] == [["Footprint R1"]]


@pytest.mark.parametrize("severity", ["exclusion", "ignore"])
def test_kicad_severity_spellings_stay_info(severity):
    report = parse_json_report(json.dumps(_kicad_cli_report([{**LIVE, "severity": severity}])))
    assert [v.severity for v in report.violations] == [Severity.INFO]
    assert report.passed


def test_kct_check_schema_does_not_read_the_flag():
    """``kct check --output`` has its own schema: an ``excluded`` key is not its contract."""
    report = parse_json_report(
        json.dumps(
            {
                "file": "board.kicad_pcb",
                "summary": {"errors": 1, "warnings": 0, "rules_checked": 1, "passed": False},
                "violations": [
                    {
                        "rule_id": "courtyards_overlap",
                        "severity": "error",
                        "message": "x",
                        "excluded": True,
                    }
                ],
            }
        )
    )
    assert report.report_source == "kct-check"
    assert report.error_count == 1


# ---------------------------------------------------------------------------
# kct drc
# ---------------------------------------------------------------------------


def test_unconnected_exclusion_does_not_gate(tmp_path, capsys):
    report = _write(
        tmp_path, _kicad_cli_report([EXCLUDED], unconnected=[{**OPEN, "excluded": True}])
    )
    assert drc_cmd.main([str(report), "--allow-incomplete", "--format", "json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert (data["summary"]["errors"], data["summary"]["warnings"]) == (0, 0)
    assert [v["severity"] for v in data["violations"]] == ["info", "info"]

    report = _write(tmp_path, _kicad_cli_report([EXCLUDED], unconnected=[OPEN]), "live.json")
    assert drc_cmd.main([str(report), "--allow-incomplete", "--format", "json"]) == 1
    assert json.loads(capsys.readouterr().out)["summary"]["errors"] == 1


@pytest.mark.parametrize(
    ("violations", "errors", "warnings", "strict_rc", "rc"),
    [
        pytest.param([EXCLUDED], 0, 0, 0, 0, id="excluded-error-alone"),
        pytest.param(
            [{**EXCLUDED, "severity": "warning"}], 0, 0, 0, 0, id="excluded-warning-alone"
        ),
        pytest.param([LIVE, EXCLUDED], 1, 0, 1, 1, id="live-error-beside-it"),
        pytest.param(
            [{**LIVE, "severity": "warning"}, EXCLUDED], 0, 1, 2, 0, id="live-warning-beside-it"
        ),
        pytest.param(
            [
                {**EXCLUDED, "severity": "warning"},
                {**EXCLUDED, "items": [{"description": "Footprint D1"}]},
            ],
            0,
            0,
            0,
            0,
            id="two-excluded-warnings",
        ),
    ],
)
def test_exit_counts_only_live_findings(
    tmp_path, capsys, violations, errors, warnings, strict_rc, rc
):
    report = _write(tmp_path, _kicad_cli_report(violations))
    assert (
        drc_cmd.main([str(report), "--strict", "--allow-incomplete", "--format", "json"])
        == strict_rc
    )
    data = json.loads(capsys.readouterr().out)
    assert (data["summary"]["errors"], data["summary"]["warnings"]) == (errors, warnings)
    assert data["exit_code"] == strict_rc
    assert drc_cmd.main([str(report), "--allow-incomplete", "--format", "json"]) == rc
    # Listed either way: an exclusion is not a view filter.
    assert len(json.loads(capsys.readouterr().out)["violations"]) == len(violations)


def test_json_output_lists_the_excluded_finding_as_info(tmp_path, capsys):
    report = _write(tmp_path, _kicad_cli_report([LIVE, EXCLUDED]))
    assert drc_cmd.main([str(report), "--allow-incomplete", "--format", "json"]) == 1
    data = json.loads(capsys.readouterr().out)
    assert [v["severity"] for v in data["violations"]] == ["error", "info"]
    assert "waived" not in data["violations"][1]


def test_table_lists_the_excluded_finding_as_info(tmp_path, capsys):
    report = _write(tmp_path, _kicad_cli_report([LIVE, EXCLUDED]))
    assert drc_cmd.main([str(report), "--allow-incomplete"]) == 1
    out = capsys.readouterr().out
    assert re.search(r"^\s*lib_footprint_mismatch: 1 error, 1 info$", out, re.M)
    assert "lib_footprint_mismatch: 2 errors" not in out
    assert "INFO (informational, non-gating):" in out
    assert re.search(r"^\s*\[i\] lib_footprint_mismatch$", out, re.M)
    assert re.search(r"^\s*Errors:\s+1$", out, re.M)
    assert re.search(r"^\s*Infos:\s+1$", out, re.M)


@pytest.mark.parametrize(("fixture", "live"), CAPTURES)
def test_kct_drc_reads_the_captured_report(capsys, fixture, live):
    """The real capture through ``kct drc``: R1 and D1 gate, J1 does not."""
    report = _fixture(fixture)
    strict_rc = 2 if live == "warning" else 1
    rc = drc_cmd.main(
        [str(report), "--ignore-unconnected", "--strict", "--allow-incomplete", "--format", "json"]
    )
    data = json.loads(capsys.readouterr().out)
    assert rc == strict_rc == data["exit_code"]
    assert data["summary"]["errors"] == (0 if live == "warning" else 2)
    assert data["summary"]["warnings"] == (2 if live == "warning" else 0)
    assert sorted(v["severity"] for v in data["violations"]) == sorted([live, live, "info"])
    j1 = next(v for v in data["violations"] if v["items"] == ["Footprint J1"])
    assert j1["severity"] == "info"
    assert j1["type_str"] == "lib_footprint_mismatch"
    assert j1["locations"] == [{"x_mm": 141.0, "y_mm": 87.5, "layer": ""}]

    rc = drc_cmd.main([str(report), "--ignore-unconnected", "--allow-incomplete"])
    assert rc == (0 if live == "warning" else 1)
    out = capsys.readouterr().out
    assert re.search(r"^\s*\[i\] lib_footprint_mismatch$", out, re.M)
    assert re.search(r"^\s*Infos:\s+1$", out, re.M)
