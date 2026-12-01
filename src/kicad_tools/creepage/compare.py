"""Before/after comparison of two saved ``kct creepage --format json`` reports (Issue #11268).

``kct creepage`` is a per-run census: nothing says how one run differs from
another, so a reviewer of a manual route edit who sees the same failing-pair
count before and after has to script a pair-by-pair comparison to learn that
the edit resolved two failures and introduced two others (Issue #11268).  The
repair audit (:mod:`kicad_tools.creepage.output_audit`) gates only the moves
``repair-creepage`` makes itself, and ``kct creepage-coverage`` checks which
pairs a selection *requested*, measuring nothing.

This module diffs two saved reports and nothing else: no board is read, no
census is re-run (re-measuring would reintroduce the assumption drift the
saved reports already pin) and nothing is written.

Pair identity is ``(unordered net pair, kind, relationship)`` -- deliberately
not :func:`~kicad_tools.creepage.output_audit.pair_key`, which binds the copper
layer: the binding witness of a revised pair often moves to another layer, and
that move is exactly what the comparison must show.  ``board`` rows stay
separate from ``same_footprint`` / ``attach_zone`` rows of the same nets (a
component's own pin pitch is not a layout defect, #4403).  Where several rows
share an identity (per-pad-pair exception rows, #10317) the worst row per
metric is the one compared.

Each metric (``creepage``, ``clearance``) is classified independently with
:func:`~kicad_tools.creepage.output_audit.metric_shortfalls`, so whole-row and
per-metric waivers are honoured exactly as the census exit code honours them:

* ``resolved`` -- failed before, passes (or is no longer measured) after.
* ``newly_failing`` -- passed or was absent before, fails after.
* ``worsened`` -- fails on both sides and the shortfall grew.
* ``improved`` -- fails on both sides and the shortfall shrank (still failing).
* ``unavailable`` -- no verdict is possible; see the reason tokens below.

Only pairs with an unwaived failure on at least one side are listed: a pair
that passes on both sides, or disappears while passing, is not a finding.

Comparability is read from the reports themselves.  A differing standard
context (``standard_differs``) or voltage map (``voltage_map_differs``) sets
``comparable`` false and turns every failing pair ``unavailable`` -- the same
measured distance can pass one requirement and fail the other, so no verdict
is guessed.  When the contexts agree, a pair whose governing *requirement*
still differs between the sides is ``requirement_differs`` (reports from
different releases, say), and a pair present on one side only because the
other side's ``--pair`` / ``--pair-groups`` selection never asked for it, or
asked and could not measure it, is ``not_measured_before`` /
``not_measured_after``.  A pair absent on one side of two same-scope censuses
has no copper left to fail: that is a resolution or a new failure, as
``output_audit.worse_pairs`` treats it.

The exit-code policy (``2`` on any ``newly_failing`` / ``worsened`` entry)
belongs to the CLI.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from kicad_tools.creepage._json import unique_fields
from kicad_tools.creepage.output_audit import metric_shortfalls

__all__ = [
    "ASSUMPTION_KEYS",
    "FULL_CENSUS",
    "METRICS",
    "NOT_MEASURED_AFTER",
    "NOT_MEASURED_BEFORE",
    "REQUIREMENT_DIFFERS",
    "SELECTED_PAIRS",
    "STANDARD_DIFFERS",
    "UNAVAILABLE_REASONS",
    "VOLTAGE_MAP_DIFFERS",
    "AssumptionDiff",
    "CompareResult",
    "MetricComparison",
    "PairChange",
    "ReportError",
    "ReportScope",
    "SideMeasurement",
    "assumption_diffs",
    "compare_reports",
    "load_report",
    "pair_identity",
    "validate_report",
]

#: The two scored metrics, in the order the report lists them.
METRICS: tuple[str, ...] = ("creepage", "clearance")

REQUIREMENT_DIFFERS = "requirement_differs"
NOT_MEASURED_BEFORE = "not_measured_before"
NOT_MEASURED_AFTER = "not_measured_after"
STANDARD_DIFFERS = "standard_differs"
VOLTAGE_MAP_DIFFERS = "voltage_map_differs"

#: Every ``unavailable`` reason, in the order a report legend lists them.
UNAVAILABLE_REASONS: tuple[str, ...] = (
    REQUIREMENT_DIFFERS,
    NOT_MEASURED_BEFORE,
    NOT_MEASURED_AFTER,
    STANDARD_DIFFERS,
    VOLTAGE_MAP_DIFFERS,
)

#: Report-level keys that fix what a census measured against, each with the
#: reason a difference carries.  ``min_mm`` is the manual override that can
#: govern a row; ``dimension_x_mm`` and ``outline`` change how a measurement is
#: taken (cutout bridging, routed-edge tolerance), so equal requirements on
#: both sides would still not make the figures comparable.
ASSUMPTION_KEYS: tuple[tuple[str, str], ...] = (
    ("standard", STANDARD_DIFFERS),
    ("standard_edition", STANDARD_DIFFERS),
    ("pollution_degree", STANDARD_DIFFERS),
    ("material_group", STANDARD_DIFFERS),
    ("insulation", STANDARD_DIFFERS),
    ("min_mm", STANDARD_DIFFERS),
    ("dimension_x_mm", STANDARD_DIFFERS),
    ("outline", STANDARD_DIFFERS),
    ("voltage_map", VOLTAGE_MAP_DIFFERS),
    ("edge_voltage_v", VOLTAGE_MAP_DIFFERS),
    ("working_voltage_v", VOLTAGE_MAP_DIFFERS),
)

FULL_CENSUS = "full_census"
SELECTED_PAIRS = "selected_pairs"

#: Reporting precision of the census (mm): two requirements agree when they
#: are equal at this precision, which keeps float noise out of the verdict.
_PRECISION_MM = 4


class ReportError(ValueError):
    """An input is unreadable or is not a ``kct creepage`` JSON report."""


def pair_identity(row: Mapping[str, Any]) -> tuple[tuple[str, str], str, str]:
    """``(unordered net pair, kind, relationship)`` of a census row."""

    def text(key: str, default: str) -> str:
        value = row.get(key, default)
        return value if isinstance(value, str) else default

    first, second = sorted((text("net_a", ""), text("net_b", "")))
    return (first, second), text("kind", ""), text("relationship", "board")


@dataclass(frozen=True)
class ReportScope:
    """What a report measured: the full census, or a selected-pair diagnostic."""

    mode: str
    requested_pair_count: int | None = None

    @property
    def label(self) -> str:
        if self.mode == SELECTED_PAIRS:
            return f"selected-pair diagnostic ({self.requested_pair_count} requested)"
        return "full census"

    def to_dict(self) -> dict[str, Any]:
        return {"mode": self.mode, "requested_pair_count": self.requested_pair_count}


@dataclass(frozen=True)
class AssumptionDiff:
    """A report-level key that differs between the two reports."""

    key: str
    reason: str
    before: Any
    after: Any

    def to_dict(self) -> dict[str, Any]:
        return {"key": self.key, "reason": self.reason, "before": self.before, "after": self.after}


@dataclass(frozen=True)
class SideMeasurement:
    """One side's binding row of a pair, for one metric."""

    net_a: str
    net_b: str
    layer: str | None
    measured_mm: float
    required_mm: float
    margin_mm: float
    shortfall_units: int
    item_a: str | None
    item_b: str | None
    waived: bool
    footprint: str | None = None
    pads: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "layer": self.layer,
            "measured_mm": self.measured_mm,
            "required_mm": self.required_mm,
            "margin_mm": self.margin_mm,
            "item_a": self.item_a,
            "item_b": self.item_b,
            "waived": self.waived,
        }
        if self.footprint is not None:
            out["footprint"] = self.footprint
        if self.pads:
            out["pads"] = list(self.pads)
        return out


@dataclass(frozen=True)
class PairChange:
    """One pair's verdict for one metric.

    ``before`` / ``after`` are the pair's binding rows, ``None`` on a side that
    did not measure it; ``reason`` and ``detail`` are set on ``unavailable``
    entries only.
    """

    net_a: str
    net_b: str
    kind: str
    relationship: str
    before: SideMeasurement | None
    after: SideMeasurement | None
    reason: str | None = None
    detail: str = ""

    def to_dict(self, metric: str) -> dict[str, Any]:
        out: dict[str, Any] = {
            "metric": metric,
            "net_a": self.net_a,
            "net_b": self.net_b,
            "kind": self.kind,
            "relationship": self.relationship,
            "before": self.before.to_dict() if self.before is not None else None,
            "after": self.after.to_dict() if self.after is not None else None,
        }
        if self.reason is not None:
            out["reason"] = self.reason
            out["detail"] = self.detail
        return out


@dataclass
class MetricComparison:
    """The per-pair verdicts of one metric."""

    metric: str
    scored: bool = False
    failing_before: int = 0
    failing_after: int = 0
    resolved: list[PairChange] = field(default_factory=list)
    newly_failing: list[PairChange] = field(default_factory=list)
    worsened: list[PairChange] = field(default_factory=list)
    improved: list[PairChange] = field(default_factory=list)
    unavailable: list[PairChange] = field(default_factory=list)
    unchanged_failing: int = 0

    @property
    def regression(self) -> bool:
        return bool(self.newly_failing or self.worsened)

    def to_dict(self) -> dict[str, Any]:
        return {
            "metric": self.metric,
            "scored": self.scored,
            "failing_before": self.failing_before,
            "failing_after": self.failing_after,
            "resolved": [change.to_dict(self.metric) for change in self.resolved],
            "newly_failing": [change.to_dict(self.metric) for change in self.newly_failing],
            "worsened": [change.to_dict(self.metric) for change in self.worsened],
            "improved": [change.to_dict(self.metric) for change in self.improved],
            "unavailable": [change.to_dict(self.metric) for change in self.unavailable],
            "unchanged_failing": self.unchanged_failing,
        }


@dataclass
class CompareResult:
    """The diff of two saved census reports."""

    comparable: bool = True
    comparable_reasons: list[str] = field(default_factory=list)
    assumption_diffs: list[AssumptionDiff] = field(default_factory=list)
    scope_before: ReportScope = field(default_factory=lambda: ReportScope(FULL_CENSUS))
    scope_after: ReportScope = field(default_factory=lambda: ReportScope(FULL_CENSUS))
    scope_differs: bool = False
    before_summary: dict[str, Any] = field(default_factory=dict)
    after_summary: dict[str, Any] = field(default_factory=dict)
    metrics: dict[str, MetricComparison] = field(default_factory=dict)

    @property
    def regression(self) -> bool:
        """``True`` when any pair newly fails or worsened on any metric."""
        return any(comparison.regression for comparison in self.metrics.values())

    @property
    def unavailable_count(self) -> int:
        return sum(len(comparison.unavailable) for comparison in self.metrics.values())

    def to_dict(self) -> dict[str, Any]:
        """JSON-ready document body (lists are plain copies)."""
        return {
            "comparable": self.comparable,
            "comparable_reasons": list(self.comparable_reasons),
            "assumption_diffs": [diff.to_dict() for diff in self.assumption_diffs],
            "scope": {
                "before": self.scope_before.to_dict(),
                "after": self.scope_after.to_dict(),
                "differs": self.scope_differs,
            },
            "before_summary": dict(self.before_summary),
            "after_summary": dict(self.after_summary),
            **{metric: comparison.to_dict() for metric, comparison in self.metrics.items()},
            "regression": self.regression,
            "unavailable_count": self.unavailable_count,
        }


# ---------------------------------------------------------------------------
# Reading the reports
# ---------------------------------------------------------------------------


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _validate_row(row: Any, label: object) -> None:
    if not isinstance(row, Mapping):
        raise ReportError(f"{label}: not a creepage report (a pair row is not a JSON object)")
    for key in ("net_a", "net_b", "kind"):
        if not isinstance(row.get(key), str):
            raise ReportError(f"{label}: not a creepage report (a pair row lacks {key!r})")
    for key in ("margin_mm", "creepage_mm", "clearance_mm"):
        if not _is_number(row.get(key)):
            raise ReportError(f"{label}: not a creepage report (a pair row lacks {key!r})")
    if row.get("clearance_pass") is False and not _is_number(row.get("clearance_margin_mm")):
        raise ReportError(
            f"{label}: not a creepage report (a pair row lacks 'clearance_margin_mm')"
        )
    if "exception" in row and not isinstance(row["exception"], Mapping):
        raise ReportError(
            f"{label}: not a creepage report (a pair row's 'exception' is not an object)"
        )


def validate_report(data: Any, label: object) -> dict[str, Any]:
    """Return ``data`` when it is a ``kct creepage`` JSON document, else raise
    :class:`ReportError`.

    Every key the comparison indexes is checked here, so :func:`compare_reports`
    never has to guess what a malformed row meant.
    """
    if not isinstance(data, Mapping) or not isinstance(data.get("pairs"), list):
        raise ReportError(
            f'{label}: not a creepage report (expected a JSON object with a "pairs" list)'
        )
    for row in data["pairs"]:
        _validate_row(row, label)
    return dict(data)


def load_report(path: Path | str) -> dict[str, Any]:
    """Read a saved ``kct creepage --format json`` document from ``path``."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ReportError(f"cannot read {path}: {exc}") from exc
    try:
        data = json.loads(text, object_pairs_hook=unique_fields)
    except ValueError as exc:
        raise ReportError(f"{path}: not a creepage report (invalid JSON: {exc})") from exc
    return validate_report(data, path)


# ---------------------------------------------------------------------------
# Report-level context
# ---------------------------------------------------------------------------


def assumption_diffs(before: Mapping[str, Any], after: Mapping[str, Any]) -> list[AssumptionDiff]:
    """Every report-level key in :data:`ASSUMPTION_KEYS` whose value differs."""
    return [
        AssumptionDiff(key, reason, before.get(key), after.get(key))
        for key, reason in ASSUMPTION_KEYS
        if before.get(key) != after.get(key)
    ]


def _scope(report: Mapping[str, Any]) -> ReportScope:
    """Whether ``report`` is a full census or a selected-pair diagnostic (#10342)."""
    diagnostic = report.get("diagnostic")
    if not isinstance(diagnostic, Mapping) or diagnostic.get("mode") != SELECTED_PAIRS:
        return ReportScope(FULL_CENSUS)
    requested = diagnostic.get("requested_pairs")
    return ReportScope(SELECTED_PAIRS, len(requested) if isinstance(requested, list) else 0)


def _requested_pairs(report: Mapping[str, Any]) -> set[frozenset[str]]:
    """The nets of each pair a selected-pair diagnostic asked for."""
    diagnostic = report.get("diagnostic")
    requested = diagnostic.get("requested_pairs") if isinstance(diagnostic, Mapping) else None
    return {
        frozenset(str(net) for net in pair)
        for pair in (requested if isinstance(requested, list) else [])
    }


def _unresolved(report: Mapping[str, Any]) -> dict[frozenset[str], str]:
    """Requested pairs a diagnostic could not measure, by net pair."""
    out: dict[frozenset[str], str] = {}
    for entry in report.get("unresolved_pairs") or []:
        if isinstance(entry, Mapping):
            nets = frozenset(str(net) for net in entry.get("nets") or [])
            out[nets] = str(entry.get("reason", ""))
    return out


def _summary(report: Mapping[str, Any]) -> dict[str, Any]:
    """The report's own headline counts."""
    rows = report["pairs"]
    failing = report.get("failing_measured_net_pair_count")
    if not isinstance(failing, int):
        failing = len(
            {frozenset((row["net_a"], row["net_b"])) for row in rows if not row.get("pass", True)}
        )
    pair_count = report.get("pair_count")
    return {
        "pair_count": pair_count if isinstance(pair_count, int) else len(rows),
        "failing_net_pair_count": failing,
    }


# ---------------------------------------------------------------------------
# Row-level views
# ---------------------------------------------------------------------------


def _side(row: Mapping[str, Any], metric: str) -> SideMeasurement | None:
    """``row`` as seen by ``metric``, or ``None`` when the row does not score it.

    The requirement is the row's own ``required_<metric>_mm`` when it carries
    one; a phase-1 row (manual ``--min`` only) has none, and its requirement is
    ``measured - margin``.
    """
    margin_key = "margin_mm" if metric == "creepage" else "clearance_margin_mm"
    if not _is_number(row.get(margin_key)):
        return None
    measured = float(row[f"{metric}_mm"])
    margin = float(row[margin_key])
    required = row.get(f"required_{metric}_mm")
    if isinstance(required, (int, float)) and not isinstance(required, bool):
        required_mm = float(required)
    else:
        required_mm = round(measured - margin, _PRECISION_MM)
    witness = row.get("witness")
    witness = witness if isinstance(witness, Mapping) else {}
    pads = row.get("pads")
    return SideMeasurement(
        net_a=row["net_a"],
        net_b=row["net_b"],
        layer=row.get("layer") if isinstance(row.get("layer"), str) else None,
        measured_mm=measured,
        required_mm=required_mm,
        margin_mm=margin,
        shortfall_units=metric_shortfalls(row).get(metric, 0),
        item_a=witness.get("item_a"),
        item_b=witness.get("item_b"),
        waived=bool(row.get("waived")) or metric in (row.get("exception") or {}),
        footprint=row.get("footprint") if isinstance(row.get("footprint"), str) else None,
        pads=tuple(str(pad) for pad in pads) if isinstance(pads, list) else (),
    )


def _worst(rows: Iterable[Mapping[str, Any]], metric: str) -> SideMeasurement | None:
    """The row of ``rows`` (one identity) that binds ``metric``.

    The unwaived failure with the largest shortfall when there is one, else the
    unwaived row with the smallest margin, else the smallest margin overall --
    so a waived row can never hide a failing sibling (#8028).  The returned
    ``shortfall_units`` is the largest unwaived shortfall among the rows.
    """
    sides = [side for side in (_side(row, metric) for row in rows) if side is not None]
    if not sides:
        return None
    failing = [side for side in sides if side.shortfall_units > 0]
    if failing:
        worst = max(failing, key=lambda side: (side.shortfall_units, -side.margin_mm))
    else:
        unwaived = [side for side in sides if not side.waived]
        worst = min(unwaived or sides, key=lambda side: side.margin_mm)
    return replace(worst, shortfall_units=max(side.shortfall_units for side in sides))


def _binding(
    rows: list[Mapping[str, Any]], metric: str
) -> dict[tuple[tuple[str, str], str, str], SideMeasurement]:
    """``{identity: binding row}`` of ``rows`` for ``metric``."""
    grouped: dict[tuple[tuple[str, str], str, str], list[Mapping[str, Any]]] = {}
    for row in rows:
        grouped.setdefault(pair_identity(row), []).append(row)
    out: dict[tuple[tuple[str, str], str, str], SideMeasurement] = {}
    for identity, group in grouped.items():
        worst = _worst(group, metric)
        if worst is not None:
            out[identity] = worst
    return out


# ---------------------------------------------------------------------------
# The comparison
# ---------------------------------------------------------------------------

Identity = tuple[tuple[str, str], str, str]


def _change(
    identity: Identity, before: SideMeasurement | None, after: SideMeasurement | None
) -> PairChange:
    nets, kind, relationship = identity
    side = after if after is not None else before
    assert side is not None
    return PairChange(
        net_a=side.net_a,
        net_b=side.net_b,
        kind=kind,
        relationship=relationship,
        before=before,
        after=after,
    )


def _mark_unavailable(
    result: MetricComparison, change: PairChange, reason: str, detail: str
) -> None:
    result.unavailable.append(replace(change, reason=reason, detail=detail))


def _classify_both(
    result: MetricComparison, change: PairChange, units_before: int, units_after: int
) -> None:
    """Verdict of a pair both reports measured."""
    assert change.before is not None and change.after is not None
    if round(change.before.required_mm, _PRECISION_MM) != round(
        change.after.required_mm, _PRECISION_MM
    ):
        _mark_unavailable(
            result,
            change,
            REQUIREMENT_DIFFERS,
            f"required {change.before.required_mm:.4f} mm before, "
            f"{change.after.required_mm:.4f} mm after",
        )
    elif units_before and not units_after:
        result.resolved.append(change)
    elif units_after and not units_before:
        result.newly_failing.append(change)
    elif units_after > units_before:
        result.worsened.append(change)
    elif units_after < units_before:
        result.improved.append(change)
    else:
        result.unchanged_failing += 1


def _compare_metric(
    before: Mapping[str, Any],
    after: Mapping[str, Any],
    metric: str,
    *,
    reasons: list[str],
    diffs: list[AssumptionDiff],
    scope_differs: bool,
    unresolved_before: Mapping[frozenset[str], str],
    unresolved_after: Mapping[frozenset[str], str],
) -> MetricComparison:
    binding_before = _binding(before["pairs"], metric)
    binding_after = _binding(after["pairs"], metric)
    result = MetricComparison(metric=metric, scored=bool(binding_before or binding_after))
    result.failing_before = sum(1 for side in binding_before.values() if side.shortfall_units)
    result.failing_after = sum(1 for side in binding_after.values() if side.shortfall_units)
    scope_before, scope_after = _scope(before), _scope(after)
    not_comparable = "; ".join(f"{diff.key} {diff.before!r} -> {diff.after!r}" for diff in diffs)
    for identity in sorted(set(binding_before) | set(binding_after)):
        side_before = binding_before.get(identity)
        side_after = binding_after.get(identity)
        units_before = side_before.shortfall_units if side_before is not None else 0
        units_after = side_after.shortfall_units if side_after is not None else 0
        if not units_before and not units_after:
            continue
        change = _change(identity, side_before, side_after)
        if reasons:
            # Not comparable: no verdict is guessed for any pair, measured on
            # both sides or one -- the same distance can pass one requirement
            # and fail the other.
            _mark_unavailable(result, change, reasons[0], f"reports differ: {not_comparable}")
            continue
        if side_before is not None and side_after is not None:
            _classify_both(result, change, units_before, units_after)
            continue
        assert side_before is not None or side_after is not None
        # Measured on one side only.  The measured side fails (a pair passing
        # on its only side was skipped above), so the question is whether the
        # other side could have measured it.
        if side_after is None:
            missing, unresolved = NOT_MEASURED_AFTER, unresolved_after
        else:
            missing, unresolved = NOT_MEASURED_BEFORE, unresolved_before
        nets = frozenset(identity[0])
        if nets in unresolved:
            _mark_unavailable(
                result, change, missing, f"requested, but unresolved: {unresolved[nets]}"
            )
        elif scope_differs:
            _mark_unavailable(
                result,
                change,
                missing,
                f"scope differs: BEFORE is a {scope_before.label}, AFTER is a {scope_after.label}",
            )
        elif side_after is None:
            result.resolved.append(change)
        else:
            result.newly_failing.append(change)
    return result


def compare_reports(
    before: Mapping[str, Any],
    after: Mapping[str, Any],
    *,
    label_before: object = "BEFORE",
    label_after: object = "AFTER",
) -> CompareResult:
    """Diff two saved ``kct creepage --format json`` documents.

    Both inputs are validated first (a non-report raises :class:`ReportError`),
    so a caller that has already called :func:`load_report` pays nothing extra.
    """
    before = validate_report(before, label_before)
    after = validate_report(after, label_after)
    diffs = assumption_diffs(before, after)
    reasons = [
        reason for reason in UNAVAILABLE_REASONS if any(diff.reason == reason for diff in diffs)
    ]
    scope_before, scope_after = _scope(before), _scope(after)
    scope_differs = (
        before.get("net_class") != after.get("net_class")
        or scope_before.mode != scope_after.mode
        or (
            scope_before.mode == SELECTED_PAIRS
            and _requested_pairs(before) != _requested_pairs(after)
        )
    )
    result = CompareResult(
        comparable=not reasons,
        comparable_reasons=reasons,
        assumption_diffs=diffs,
        scope_before=scope_before,
        scope_after=scope_after,
        scope_differs=scope_differs,
        before_summary=_summary(before),
        after_summary=_summary(after),
    )
    for metric in METRICS:
        result.metrics[metric] = _compare_metric(
            before,
            after,
            metric,
            reasons=reasons,
            diffs=diffs,
            scope_differs=scope_differs,
            unresolved_before=_unresolved(before),
            unresolved_after=_unresolved(after),
        )
    return result
