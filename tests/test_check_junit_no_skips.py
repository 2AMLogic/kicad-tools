"""Tests for ``scripts/ci/check_junit_no_skips.py`` (issue #11500).

The gate behind the nightly ``models``-extra job: a skipped, failed or absent
case must turn pytest's exit-0 skip into a red job.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "ci" / "check_junit_no_skips.py"


@pytest.fixture(scope="module")
def gate():
    spec = importlib.util.spec_from_file_location("check_junit_no_skips", SCRIPT_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _report(tmp_path: Path, *cases: str) -> Path:
    path = tmp_path / "results.xml"
    path.write_text(
        '<?xml version="1.0" encoding="utf-8"?><testsuites name="pytest tests">'
        '<testsuite name="pytest">' + "".join(cases) + "</testsuite></testsuites>"
    )
    return path


PASSING = '<testcase classname="tests.test_x" name="test_ok" time="0.1" />'
PARAM = '<testcase classname="tests.test_x" name="test_scale[uniform-2]" time="0.1" />'
SKIPPED = (
    '<testcase classname="tests.test_x" name="test_curved" time="0.0">'
    '<skipped type="pytest.skip" message="could not import \'cadquery\': '
    "No module named 'cadquery'\" /></testcase>"
)
FAILED = (
    '<testcase classname="tests.test_x" name="test_scale[x-half]" time="0.0">'
    '<failure message="assert 2.75 == 1.375 &#177; 1.0e-04">traceback</failure></testcase>'
)


def test_clean_report_passes(gate, tmp_path, capsys):
    assert gate.main([str(_report(tmp_path, PASSING, PARAM)), "--pytest-rc", "0"]) == 0
    assert (
        "PASS: all 2 case(s) in results.xml ran and passed; none skipped" in capsys.readouterr().out
    )


def test_a_skip_fails_the_job_and_names_the_case(gate, tmp_path, capsys):
    report = _report(tmp_path, PASSING, SKIPPED)
    assert gate.main([str(report)]) == 1
    out = capsys.readouterr().out
    assert "SKIPPED  tests.test_x::test_curved: could not import 'cadquery'" in out
    assert "FAIL: 2 case(s) in results.xml, 1 problem(s) above" in out


def test_a_failure_fails_the_job(gate, tmp_path, capsys):
    assert gate.main([str(_report(tmp_path, FAILED))]) == 1
    out = capsys.readouterr().out
    assert "FAILED   tests.test_x::test_scale[x-half]: assert 2.75 == 1.375" in out


def test_an_empty_report_fails(gate, tmp_path, capsys):
    assert gate.main([str(_report(tmp_path))]) == 1
    assert "EMPTY   the report holds no test case" in capsys.readouterr().out


def test_a_nonzero_pytest_rc_fails_a_clean_report(gate, tmp_path, capsys):
    assert gate.main([str(_report(tmp_path, PASSING)), "--pytest-rc", "5"]) == 1
    assert "EXIT    pytest exited 5" in capsys.readouterr().out


@pytest.mark.parametrize("body", [None, "this is not xml"], ids=["missing", "not-xml"])
def test_a_missing_or_non_xml_report_is_unreadable(gate, tmp_path, capsys, body):
    report = tmp_path / "results.xml"
    if body is not None:
        report.write_text(body)
    assert gate.main([str(report)]) == 2
    assert "junit report unreadable" in capsys.readouterr().out


def test_the_cli_gates_a_report_written_by_real_pytest(tmp_path):
    """End to end on pytest's own output: one pass and one ``importorskip`` skip."""
    (tmp_path / "test_inner.py").write_text(
        "import pytest\n\n"
        "def test_runs():\n    assert True\n\n"
        "def test_needs_an_extra():\n    pytest.importorskip('kct_no_such_module_gate_test')\n"
    )
    env = {**os.environ, "PYTEST_ADDOPTS": ""}
    run = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-o",
            "addopts=",
            "-p",
            "no:cacheprovider",
            "-q",
            f"--junitxml={tmp_path / 'results.xml'}",
            "test_inner.py",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert run.returncode == 0, run.stdout + run.stderr  # a skip is green to pytest
    gate = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            str(tmp_path / "results.xml"),
            f"--pytest-rc={run.returncode}",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert gate.returncode == 1, gate.stdout + gate.stderr
    # pytest's own id: the rootdir-relative module name, no ``.py``.
    assert "SKIPPED  test_inner::test_needs_an_extra" in gate.stdout
