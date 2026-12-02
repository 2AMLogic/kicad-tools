#!/usr/bin/env python3
"""Fail a job whose pytest JUnit report skipped, failed or ran no case (issue #11500).

``.github/workflows/nightly-models-ocp.yml`` runs the two test modules that
``importorskip("cadquery")`` against the real Open CASCADE backend.  pytest
exits 0 on a skip, so a missing or broken ``models`` extra reads as a green run
in which the backend never executed -- exactly the blind spot that job exists to
close.  The workflow therefore keeps pytest's exit status and runs this script
over the ``--junitxml`` report afterwards.

Every ``<testcase>`` in the report counts; one that carries a ``<skipped>``,
``<failure>`` or ``<error>`` child is a problem.

    exit 0   every case passed, there is at least one, and pytest exited 0
    exit 1   a case skipped, failed or errored; the report holds no case (an
             empty run); or pytest itself exited nonzero
    exit 2   the report is missing or is not XML (a usage error also exits 2)

Usage::

    scripts/ci/check_junit_no_skips.py results.xml --pytest-rc 0

Only that nightly calls this script, so the ordinary ``--extra dev`` suite keeps
its quiet optional-dependency skips.
"""

from __future__ import annotations

import argparse
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

PASS = 0
FAIL = 1
UNREADABLE = 2

_PROBLEM_TAGS = (("skipped", "SKIPPED"), ("failure", "FAILED"), ("error", "ERROR"))


def summarise(report: Path) -> tuple[int, list[str]]:
    """Return ``(case_count, problems)`` for a pytest JUnit report.

    ``problems`` holds one line per skipped, failed or errored case.  Raises
    ``OSError`` or ``ET.ParseError`` when the report is missing or not XML.
    """
    cases = list(ET.parse(report).getroot().iter("testcase"))
    problems: list[str] = []
    for case in cases:
        case_id = f"{case.get('classname', '')}::{case.get('name', '')}"
        for tag, verb in _PROBLEM_TAGS:
            found = case.find(tag)
            if found is not None:
                reason = (found.get("message") or "").strip().splitlines()
                problems.append(f"{verb:<8} {case_id}" + (f": {reason[0]}" if reason else ""))
    return len(cases), problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("report", type=Path, help="the pytest --junitxml file")
    parser.add_argument(
        "--pytest-rc",
        type=int,
        default=0,
        help="pytest's own exit status; nonzero fails the check even when the report looks clean",
    )
    args = parser.parse_args(argv)
    try:
        count, problems = summarise(args.report)
    except (OSError, ET.ParseError) as exc:
        print(f"junit report unreadable: {args.report}: {exc}")
        return UNREADABLE
    if count == 0:
        problems.append("EMPTY   the report holds no test case")
    if args.pytest_rc != 0:
        problems.append(f"EXIT    pytest exited {args.pytest_rc}")
    for line in problems:
        print(line)
    if problems:
        print(f"FAIL: {count} case(s) in {args.report.name}, {len(problems)} problem(s) above")
        return FAIL
    print(f"PASS: all {count} case(s) in {args.report.name} ran and passed; none skipped")
    return PASS


if __name__ == "__main__":
    sys.exit(main())
