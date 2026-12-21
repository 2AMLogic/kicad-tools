"""``--errors-only`` is a view filter for ``kct validate --consistency`` (Issue #11805).

The handler computed its exit code from the *filtered* result, so
``--strict --errors-only`` exited 0 on a pair whose only finding was a
value-mismatch warning.  It now gates on every finding and discloses what the
filter hid (``summary.hidden_by_view_filter``), as ``validate --sync`` does
(#7230).

The pair is the issue's: ``MINIMAL_SCHEMATIC`` wants 10k at R1 while
``PCB_WITH_VALUE_MISMATCH`` carries 4.7k.  Renaming the PCB's ``GND`` net to
``Net-(R1-1)`` leaves the value difference as the only finding, a warning;
keeping ``GND`` adds a net mismatch on R1.1, an error.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from kicad_tools.cli import validate_consistency_cmd
from kicad_tools.validate.consistency import ConsistencyIssue, ConsistencyResult
from tests.conftest import MINIMAL_PCB, MINIMAL_SCHEMATIC
from tests.test_consistency import PCB_WITH_VALUE_MISMATCH

ISOLATED_VALUE_DIFFERENCE = "Net-(R1-1)"
WITH_NET_MISMATCH = "GND"
HIDDEN_WARNING = "1 hidden: 0 error(s), 1 warning(s)"


def _pair(tmp_path: Path, pcb_text: str) -> list[str]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    sch = tmp_path / "a.kicad_sch"
    pcb = tmp_path / "a.kicad_pcb"
    sch.write_text(MINIMAL_SCHEMATIC)
    pcb.write_text(pcb_text)
    return ["-s", str(sch), "-p", str(pcb)]


def _value_mismatch_pair(tmp_path: Path, net: str = ISOLATED_VALUE_DIFFERENCE) -> list[str]:
    return _pair(tmp_path, PCB_WITH_VALUE_MISMATCH.replace('"GND"', f'"{net}"'))


@pytest.mark.parametrize("extra", [[], ["--errors-only"]])
def test_strict_exits_2_on_warning_pair_with_or_without_errors_only(tmp_path, extra):
    args = _value_mismatch_pair(tmp_path)
    assert validate_consistency_cmd.main([*args, "--strict", *extra]) == 2


def test_filtered_json_lists_nothing_and_discloses_the_hidden_warning(tmp_path, capsys):
    args = _value_mismatch_pair(tmp_path)
    rc = validate_consistency_cmd.main([*args, "--strict", "--errors-only", "--format", "json"])
    assert rc == 2
    data = json.loads(capsys.readouterr().out)
    assert data["issues"] == []
    assert data["summary"]["warnings"] == 0
    assert data["summary"]["hidden_by_view_filter"] == {"errors": 0, "warnings": 1}


def test_non_strict_errors_only_exits_0_on_warning_pair(tmp_path):
    args = _value_mismatch_pair(tmp_path)
    assert validate_consistency_cmd.main([*args, "--errors-only"]) == 0


@pytest.mark.parametrize("extra", [[], ["--errors-only"]])
def test_strict_exits_1_and_keeps_the_error_with_the_net_mismatch(tmp_path, capsys, extra):
    args = _value_mismatch_pair(tmp_path, WITH_NET_MISMATCH)
    rc = validate_consistency_cmd.main([*args, "--strict", "--format", "json", *extra])
    assert rc == 1
    issues = json.loads(capsys.readouterr().out)["issues"]
    assert [i["severity"] for i in issues if i["reference"] == "R1.1"] == ["error"]


def test_json_has_no_hidden_key_when_nothing_is_hidden(tmp_path, capsys):
    unfiltered = _value_mismatch_pair(tmp_path / "unfiltered")
    validate_consistency_cmd.main([*unfiltered, "--strict", "--format", "json"])
    assert "hidden_by_view_filter" not in json.loads(capsys.readouterr().out)["summary"]

    errors_only = _pair(tmp_path / "errors-only", MINIMAL_PCB)
    assert validate_consistency_cmd.main([*errors_only, "--errors-only", "--format", "json"]) == 1
    assert "hidden_by_view_filter" not in json.loads(capsys.readouterr().out)["summary"]


def test_table_and_summary_disclose_the_hidden_warning(tmp_path, capsys):
    args = _value_mismatch_pair(tmp_path)
    assert validate_consistency_cmd.main([*args, "--errors-only"]) == 0
    out = capsys.readouterr().out
    assert HIDDEN_WARNING in out
    assert "CONSISTENT - No issues found" not in out

    validate_consistency_cmd.main([*args, "--errors-only", "--format", "summary"])
    assert HIDDEN_WARNING in capsys.readouterr().out


def test_top_level_validate_consistency_passes_both_flags_to_the_gate(tmp_path):
    from kicad_tools.cli import main

    args = _value_mismatch_pair(tmp_path)
    assert main(["validate", "--consistency", *args, "--strict", "--errors-only"]) == 2


def test_unfiltered_exit_codes_are_unchanged(tmp_path):
    warn = _value_mismatch_pair(tmp_path / "warn")
    err = _value_mismatch_pair(tmp_path / "err", WITH_NET_MISMATCH)
    assert validate_consistency_cmd.main(warn) == 0
    assert validate_consistency_cmd.main([*warn, "--strict"]) == 2
    assert validate_consistency_cmd.main(err) == 1
    assert validate_consistency_cmd.main([*err, "--strict"]) == 1


def _mocked(monkeypatch, severities: list[str], tmp_path: Path) -> list[str]:
    issues = [
        ConsistencyIssue("mismatch", "property", "10k", "4.7k", f"R{i}", sev, "fix")
        for i, sev in enumerate(severities)
    ]

    class _Checker:
        def __init__(self, *a, **k):
            pass

        def check(self):
            return ConsistencyResult(issues=issues)

    monkeypatch.setattr(validate_consistency_cmd, "SchematicPCBChecker", _Checker)
    sch = tmp_path / "a.kicad_sch"
    pcb = tmp_path / "a.kicad_pcb"
    sch.write_text("")
    pcb.write_text("")
    return ["-s", str(sch), "-p", str(pcb)]


@pytest.mark.parametrize(
    ("severities", "extra", "expected"),
    [
        ((), ["--errors-only"], 0),
        ((), ["--errors-only", "--strict"], 0),
        (("warning",), ["--errors-only"], 0),
        (("warning",), ["--errors-only", "--strict"], 2),
        (("error",), ["--errors-only"], 1),
        (("error",), ["--errors-only", "--strict"], 1),
        (("error", "warning"), ["--errors-only"], 1),
        (("error", "warning"), ["--errors-only", "--strict"], 1),
    ],
)
def test_exit_code_ignores_the_filter(monkeypatch, tmp_path, severities, extra, expected):
    args = _mocked(monkeypatch, list(severities), tmp_path)
    assert validate_consistency_cmd.main([*args, *extra]) == expected
