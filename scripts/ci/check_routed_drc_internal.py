#!/usr/bin/env python3
"""kicad-tools-internal routed-DRC gate: generic gate + board04 paid-drill dispatch.

``scripts/ci/check_routed_drc.py`` is vendored into consumer repos by
``scripts/install-kct.sh`` and must stay consumer-generic (Issue #8134).  This
wrapper is NOT vendored: it adds kicad-tools' own board04 reviewed
paid-mechanical-drill dispatch (#5009) on top of the generic gate and then runs
the generic ``main()``.  Every other PCB goes through the generic
``count_errors`` unchanged.

Board04 uses a paid mechanical-drill option, not laser microvias.  Its reviewed
validator checks the actual geometry, option selection and native floors before
applying scoped rules.  Stock tier1 alone cannot express that process.  Never
turn this into an error-count allowance.

The reviewed validator does not select ``mask_to_copper``, so the board04
dispatch also judges that one rule's population from the public ``kct check``
(Issue #10740): before this leg the gate could not see a mask finding on a
fresh board04 regen at all.  Only that population is read from the public
report -- its stock-tier1 via dimensions are the reviewed process's to judge.

Exit codes and CLI are identical to ``check_routed_drc.py``.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_routed_drc as _generic  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]
PAID_DRILL_BOARD = REPO_ROOT / "boards/04-stm32-devboard/output/stm32_devboard_routed.kicad_pcb"

MASK_RULE = "mask_to_copper"
MASK_INCOMPLETE_RULE = "mask_to_copper_incomplete"

_generic_count_errors = _generic.count_errors


def _run_paid_drill_check(
    pcb_path: Path, allowance: dict[tuple[str, str], int] | None
) -> tuple[int, dict[str, int], _generic.IdentityOutcome]:
    checker = REPO_ROOT / "boards/04-stm32-devboard/check_manufacturing.py"
    with tempfile.TemporaryDirectory(prefix="kct-paid-drill-check-") as tmp:
        report = Path(tmp) / "check.json"
        proc = subprocess.run(
            [sys.executable, str(checker), str(pcb_path.resolve()), str(report)],
            capture_output=True,
            text=True,
            check=False,
            timeout=180,
        )
        if proc.returncode != 0 or not report.is_file():
            detail = proc.stderr.strip() or proc.stdout.strip()
            if report.is_file():
                try:
                    failed = json.loads(report.read_text())
                    detail += "\n" + json.dumps(
                        {"summary": failed.get("summary"), "meta_checks": failed.get("meta_checks")}
                    )
                except (OSError, ValueError):
                    pass
            raise RuntimeError(
                f"Reviewed paid-drill validation failed (exit {proc.returncode}): "
                f"{detail.strip() or 'no report or diagnostic output'}"
            )
        try:
            data = json.loads(report.read_text())
            if data.get("meta_checks", {}).get("overall") != "PASSED":
                raise ValueError("reviewed process meta-checks did not pass")
            outcome = _generic.identity_outcome(data, allowance)
            _blocking, advisory = _generic.count_blocking_errors(data)
            blocking = len(outcome.unallowed) if outcome.applied else outcome.raw_blocking
            return blocking, advisory, outcome
        except (ValueError, TypeError, KeyError) as exc:
            raise RuntimeError(f"Invalid reviewed paid-drill report: {exc}") from exc


def _run_mask_copper_check(
    pcb_path: Path, mfr: str, allowance: dict[tuple[str, str], int] | None
) -> _generic.IdentityOutcome:
    """The public ``mask_to_copper`` verdict on ``pcb_path`` (Issue #10740).

    Runs the public ``kct check`` and keeps only the ``mask_to_copper``
    population, judged by the same identity machinery as every other board.
    A pass that did not run to completion is a failure, never a clean board
    (#8914): the report then carries no mask finding because nothing was
    measured.
    """
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "kicad_tools.cli",
            "check",
            str(pcb_path),
            "--mfr",
            mfr,
            "--format",
            "json",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=600,
    )
    brace = proc.stdout.find("{")
    # Exit 1 = tool failure; 0 = clean; 2 = errors found (both emit JSON).
    if proc.returncode not in (0, 2) or brace < 0:
        raise RuntimeError(
            f"kct check failed on {pcb_path} (exit {proc.returncode}). stderr:\n"
            f"{proc.stderr.strip()}"
        )
    try:
        data = json.loads(proc.stdout[brace:])
        violations = data["violations"]
    except (ValueError, KeyError, TypeError) as exc:
        raise RuntimeError(f"Invalid kct check report on {pcb_path}: {exc}") from exc

    reasons = [
        v["message"]
        for v in violations
        if isinstance(v, dict) and v.get("rule_id") == MASK_INCOMPLETE_RULE
    ]
    reasons += [
        reason
        for assessment in data.get("mask_copper_assessments") or []
        if assessment.get("coverage") != "complete"
        for reason in (assessment.get("reasons") or ["coverage incomplete"])[:3]
    ]
    if reasons:
        raise RuntimeError(
            f"{MASK_RULE} did not run to completion on {pcb_path}; its zero findings "
            "mean nothing was measured, not that the board is clean. Run the gate on the "
            "pinned KiCad toolchain (KCT_KICAD_DOCKER=1 or a qualified kicad-cli): "
            + "; ".join(reasons)
        )

    mask = {**data, "violations": [v for v in violations if v.get("rule_id") == MASK_RULE]}
    for violation in mask["violations"]:
        if violation.get("severity") == "error":
            print(f"{MASK_RULE}: {violation.get('message')}", file=sys.stderr)
    return _generic.identity_outcome(mask, allowance)


def count_errors(
    pcb_path: Path,
    mfr: str = _generic.DEFAULT_MANUFACTURER,
    allowance: dict[tuple[str, str], int] | None = None,
) -> tuple[int, dict[str, int], _generic.IdentityOutcome]:
    """Generic ``count_errors`` plus the board04 paid-drill dispatch.

    The paid-drill report is judged by the same identity machinery
    (:func:`check_routed_drc.identity_outcome`) as the generic path, so an
    allowance applies uniformly.  (Board 04's reviewed rule selection does
    not currently include ``mask_to_copper``, so it carries no
    ``RELEASE_BOARD_ALLOWANCES`` entry; the plumbing stays symmetric for
    the day it does.)  The public ``mask_to_copper`` population is added to
    the reviewed count (Issue #10740).
    """
    if pcb_path.resolve() == PAID_DRILL_BOARD:
        if mfr != "jlcpcb-tier1":
            raise RuntimeError("Board04 requires its reviewed tier1 paid-drill process")
        print("Using board04 reviewed paid mechanical-drill validator (#5009).", file=sys.stderr)
        blocking, advisory, reviewed = _run_paid_drill_check(pcb_path, allowance)
        mask = _run_mask_copper_check(pcb_path, mfr, allowance)
        return (
            blocking + (len(mask.unallowed) if mask.applied else mask.raw_blocking),
            advisory,
            _generic.IdentityOutcome(
                reviewed.raw_blocking + mask.raw_blocking,
                reviewed.applied or mask.applied,
                reviewed.unallowed + mask.unallowed,
                reviewed.stale + mask.stale,
            ),
        )
    return _generic_count_errors(pcb_path, mfr, allowance)


def main(argv: list[str] | None = None) -> int:
    # The generic main() resolves count_errors from its module globals.
    _generic.count_errors = count_errors
    return _generic.main(argv)


if __name__ == "__main__":
    sys.exit(main())
