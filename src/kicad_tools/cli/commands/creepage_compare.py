"""``kct creepage-compare BEFORE AFTER`` command handler (Issue #11268).

Read-only diff of two saved ``kct creepage --format json`` reports of a board
revision: the pairs a manual edit resolved, the ones it made fail and the ones
it pushed further under their requirement, listed separately for creepage and
clearance with the before/after layers, distances and witness items.  The
computation lives in :mod:`kicad_tools.creepage.compare`; no board is read, no
census is re-run and nothing is written.

Exit codes: ``0`` no pair newly fails or worsened -- also when comparisons are
unavailable, so a partial comparison keeps working; ``2`` a pair newly fails or
worsened, or ``--fail-on-unavailable`` was given and a comparison is
unavailable; ``1`` an input could not be read or is not a creepage report.

Machine output (``--format json``, issue #4674): one document with
``comparable``, ``scope``, a ``creepage`` and a ``clearance`` block (each with
``resolved``, ``newly_failing``, ``worsened``, ``improved``, ``unavailable``)
and ``regression``; failures emit ``{"error": ..., "success": false}`` with
exit 1.  See ``docs/reference/machine-output.md``.
"""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

from ..format_options import FORMAT_JSON, emit_json

if TYPE_CHECKING:  # pragma: no cover - typing only
    from kicad_tools.creepage.compare import (
        CompareResult,
        MetricComparison,
        SideMeasurement,
    )

#: Exit code of a regression, and of an unavailable comparison under
#: ``--fail-on-unavailable`` (the "something differs" code of the diff-like
#: commands; ``1`` stays reserved for inputs that could not be read).
EXIT_REGRESSION = 2

_LISTS: tuple[tuple[str, str], ...] = (
    ("resolved", "Resolved"),
    ("newly_failing", "Newly failing"),
    ("worsened", "Worsened"),
    ("improved", "Improved, still failing"),
    ("unavailable", "Unavailable"),
)


def _fail(as_json: bool, message: str) -> int:
    """Report an input failure as a document (JSON) or prose (text)."""
    if as_json:
        emit_json({"command": "creepage-compare", "error": message, "success": False})
    else:
        print(f"Error: {message}", file=sys.stderr)
    return 1


def _side_line(side: SideMeasurement | None) -> str:
    if side is None:
        return "not measured"
    waived = ", waived" if side.waived else ""
    return (
        f"{side.layer or '-'} {side.measured_mm:.4f} mm, required {side.required_mm:.4f}, "
        f"{side.item_a or '-'} / {side.item_b or '-'}{waived}"
    )


def _print_metric(block: MetricComparison) -> None:
    if not block.scored:
        print(f"\n{block.metric.capitalize()}: not scored (no requirement in either report)")
        return
    print(
        f"\n{block.metric.capitalize()} (mm): {block.failing_before} failing before, "
        f"{block.failing_after} failing after"
    )
    for name, label in _LISTS:
        changes = getattr(block, name)
        print(f"  {label} ({len(changes)}):")
        for change in changes:
            print(f"    {change.net_a} vs {change.net_b} [{change.kind}, {change.relationship}]")
            if change.reason is not None:
                print(f"      unavailable: {change.reason} -- {change.detail}")
                continue
            print(f"      before: {_side_line(change.before)}")
            print(f"      after:  {_side_line(change.after)}")
    print(f"  Unchanged failing: {block.unchanged_failing}")


def _print_text(
    result: CompareResult, before: str, after: str, *, fail_on_unavailable: bool
) -> None:
    print(f"kct creepage-compare: {before} -> {after}")
    if result.comparable:
        print("Assumptions: comparable")
    else:
        shown = "; ".join(
            f"{diff.key} {diff.before!r} -> {diff.after!r}" for diff in result.assumption_diffs
        )
        print(f"Assumptions: NOT comparable ({', '.join(result.comparable_reasons)}) -- {shown}")
    if result.scope_differs:
        print(
            f"Scope: differs -- BEFORE is a {result.scope_before.label}, AFTER is a {result.scope_after.label}"
        )
    else:
        print(f"Scope: {result.scope_before.label} on both sides")
    for label, summary in (("BEFORE", result.before_summary), ("AFTER", result.after_summary)):
        print(
            f"{label}: {summary.get('pair_count', 0)} pair rows, "
            f"{summary.get('failing_net_pair_count', 0)} failing net pairs"
        )
    for block in result.metrics.values():
        _print_metric(block)

    newly = sum(len(block.newly_failing) for block in result.metrics.values())
    worsened = sum(len(block.worsened) for block in result.metrics.values())
    print()
    if result.regression:
        print(
            f"REGRESSION: {newly} pair(s) newly failing, {worsened} worsened (exit {EXIT_REGRESSION})."
        )
    else:
        print("NO REGRESSION: no pair newly fails or worsened (exit 0).")
    if result.unavailable_count:
        note = (
            f"exit {EXIT_REGRESSION} (--fail-on-unavailable)"
            if fail_on_unavailable
            else "exit 0; pass --fail-on-unavailable to fail on this"
        )
        print(f"Unavailable: {result.unavailable_count} comparison(s) could not be made ({note}).")


def run_creepage_compare_command(args) -> int:
    """Handle ``creepage-compare``.  Returns the process exit code."""
    from kicad_tools.creepage.compare import ReportError, compare_reports, load_report

    as_json = getattr(args, "format", "text") == FORMAT_JSON
    fail_on_unavailable = bool(getattr(args, "fail_on_unavailable", False))
    before_spec, after_spec = str(args.before), str(args.after)

    reports = []
    for label, spec in (("BEFORE", before_spec), ("AFTER", after_spec)):
        try:
            reports.append(load_report(spec))
        except ReportError as exc:
            return _fail(as_json, str(exc))

    result = compare_reports(
        reports[0], reports[1], label_before=before_spec, label_after=after_spec
    )
    if as_json:
        emit_json(
            {
                "command": "creepage-compare",
                "before": before_spec,
                "after": after_spec,
                "fail_on_unavailable": fail_on_unavailable,
                **result.to_dict(),
                "success": True,
            }
        )
    else:
        _print_text(result, before_spec, after_spec, fail_on_unavailable=fail_on_unavailable)

    if result.regression or (fail_on_unavailable and result.unavailable_count):
        return EXIT_REGRESSION
    return 0
