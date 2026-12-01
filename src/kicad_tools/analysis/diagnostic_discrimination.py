"""Whether a diagnostic measurement separates healthy from fault cases (#11228).

A reviewed policy sidecar declares, for one diagnostic decision, the healthy
and the fault corner observations of a measured quantity across component
tolerances, the acceptance window of each command step, and the measurement
uncertainty. The evaluator reports whether a one-dimensional acceptance window
can accept every healthy corner while rejecting a declared fault, which corners
witness an overlap, and whether the evidence of every step belongs to one
operating point and polarity. Nothing here runs a simulator, infers a polarity
or an operating point from a schematic, synthesizes a multi-dimensional
classifier or approves a release.

Run as a module with the policy sidecar::

    python -m kicad_tools.analysis.diagnostic_discrimination policy.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeGuard

SCOPE = (
    "A verdict applies only to the declared operating point, polarity, command states and "
    "supplied corner observations; it is not a simulator run, a device rating, a "
    "multi-dimensional classifier or release approval"
)
_POLICY_FIELDS = frozenset({"schema_version", "decisions"})
_DECISION_FIELDS = frozenset(
    {
        "id",
        "unit",
        "polarity",
        "operating_point",
        "faults",
        "steps",
        "measurement",
        "branch",
        "assumptions",
    }
)
_STEP_FIELDS = frozenset(
    {
        "id",
        "command_state",
        "polarity",
        "operating_point",
        "acceptance_window",
        "uncertainty",
        "healthy",
        "faults",
    }
)
_WINDOW_FIELDS = frozenset({"lower", "upper"})
_OBSERVATION_FIELDS = frozenset(
    {"command_state", "polarity", "operating_point", "unit", "source", "corners"}
)
_CORNER_FIELDS = frozenset({"corner", "value"})


@dataclass(frozen=True)
class _Corner:
    """One named corner observation."""

    label: str
    value: float


@dataclass
class _Observation:
    """One declared observation set: its own scope and its named corners."""

    who: str
    source: str | None
    corners: list[_Corner]
    command_state: str | None
    polarity: str | None
    operating_point: dict[str, float | str] | None
    unit: str | None


@dataclass
class _Range:
    """Raw extrema with their witness corners and the uncertainty-expanded interval."""

    raw_min: float
    raw_max: float
    min_corner: str
    max_corner: str
    meas_min: float
    meas_max: float


def _text(value: Any) -> TypeGuard[str]:
    return isinstance(value, str) and bool(value.strip())


def _fields(
    record: Any, allowed: frozenset[str], name: str, problems: list[str]
) -> TypeGuard[dict[str, Any]]:
    """Reject a record that is not an object or that carries unknown fields."""
    if not isinstance(record, dict):
        problems.append(f"{name}: object required")
        return False
    for key in sorted(set(record) - allowed, key=repr):
        problems.append(f"{name}: unknown field {key!r}")
    return True


class _DuplicateKeyError(ValueError):
    """A JSON object repeated a key, so its meaning is ambiguous."""


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateKeyError(f"duplicate object key {key!r}")
        result[key] = value
    return result


def _reject_constant(token: str) -> Any:
    raise ValueError(f"non-finite number {token} is not permitted")


def _finite(value: Any) -> float | None:
    """Return ``value`` as a finite float, or None if absent, non-numeric or unrepresentable."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _number(value: Any, name: str, problems: list[str]) -> float | None:
    number = _finite(value)
    if number is None:
        problems.append(f"{name}: finite number required")
    return number


def _declared_text(value: Any, name: str, problems: list[str]) -> str | None:
    """A required non-empty string; its absence is itself a diagnostic."""
    if _text(value):
        return value
    problems.append(f"{name}: nonempty text required")
    return None


def _optional_text(value: Any, name: str, problems: list[str]) -> str | None:
    if value is None or _text(value):
        return value
    problems.append(f"{name}: text required when present")
    return None


def _operating_point(value: Any, name: str, problems: list[str]) -> dict[str, float | str] | None:
    """Copy a nonempty mapping of condition names to finite numbers or text."""
    if not isinstance(value, dict) or not value:
        problems.append(f"{name}: operating_point must be a nonempty object of conditions")
        return None
    echo: dict[str, float | str] = {}
    valid = True
    for key, item in value.items():
        if not _text(key):
            problems.append(f"{name}: operating_point condition names must be nonempty text")
            valid = False
            continue
        number = _finite(item)
        if number is not None:
            echo[key] = number
        elif _text(item):
            echo[key] = item
        else:
            problems.append(f"{name}: operating_point {key!r} must be a finite number or text")
            valid = False
    return echo if valid else None


def _conditions(operating_point: dict[str, float | str] | None) -> str:
    if operating_point is None:
        return "<undeclared>"
    parts = []
    for key in sorted(operating_point):
        value = operating_point[key]
        parts.append(f"{key}={value:g}" if isinstance(value, float) else f"{key}='{value}'")
    return "{" + ", ".join(parts) + "}"


def _observation(value: Any, name: str, problems: list[str]) -> _Observation | None:
    if not _fields(value, _OBSERVATION_FIELDS, name, problems):
        return None
    corners_value = value.get("corners")
    if not isinstance(corners_value, list) or not corners_value:
        problems.append(f"{name}: corners must be a nonempty array; no evidence is assessed")
        return None
    corners: list[_Corner] = []
    seen: set[str] = set()
    for index, item in enumerate(corners_value):
        label = f"{name}: corner {index}"
        if not _fields(item, _CORNER_FIELDS, label, problems):
            return None
        corner = item.get("corner")
        if not _text(corner):
            problems.append(f"{label}: corner label absent")
            return None
        if corner in seen:
            problems.append(f"{label}: duplicate corner label {corner!r}")
            return None
        number = _number(item.get("value"), f"{label} value", problems)
        if number is None:
            return None
        seen.add(corner)
        corners.append(_Corner(corner, number))
    return _Observation(
        who=name,
        source=value.get("source") if _text(value.get("source")) else None,
        corners=corners,
        command_state=value.get("command_state") if _text(value.get("command_state")) else None,
        polarity=value.get("polarity") if _text(value.get("polarity")) else None,
        operating_point=_operating_point(value.get("operating_point"), name, problems),
        unit=value.get("unit") if _text(value.get("unit")) else None,
    )


def _bind_scope(
    observation: _Observation,
    command_state: str | None,
    polarity: str | None,
    operating_point: dict[str, float | str] | None,
    unit: str | None,
    problems: list[str],
) -> None:
    """An observation set must declare the exact scope of the step it is used in."""
    who = observation.who
    if command_state is None or observation.command_state != command_state:
        problems.append(
            f"{who}: command_state {observation.command_state!r} does not match the step "
            f"command_state {command_state!r}"
        )
    if polarity is None or observation.polarity != polarity:
        problems.append(
            f"{who}: polarity {observation.polarity!r} does not match the step polarity "
            f"{polarity!r}"
        )
    if operating_point is None or observation.operating_point != operating_point:
        problems.append(
            f"{who}: operating_point {_conditions(observation.operating_point)} does not match "
            f"the step operating_point {_conditions(operating_point)}"
        )
    if unit is None or observation.unit != unit:
        problems.append(
            f"{who}: unit {observation.unit!r} does not match the decision unit {unit!r}"
        )


def _range(observation: _Observation, uncertainty: float, problems: list[str]) -> _Range | None:
    values = [corner.value for corner in observation.corners]
    low = min(range(len(values)), key=values.__getitem__)
    high = max(range(len(values)), key=values.__getitem__)
    raw_min, raw_max = values[low], values[high]
    meas_min, meas_max = raw_min - uncertainty, raw_max + uncertainty
    if not (math.isfinite(meas_min) and math.isfinite(meas_max)):
        problems.append(
            f"{observation.who}: uncertainty-expanded range is not representable as finite numbers"
        )
        return None
    return _Range(
        raw_min=raw_min,
        raw_max=raw_max,
        min_corner=observation.corners[low].label,
        max_corner=observation.corners[high].label,
        meas_min=meas_min,
        meas_max=meas_max,
    )


def _range_row(
    observation: _Observation, uncertainty: float, problems: list[str]
) -> tuple[dict[str, Any], _Range | None]:
    span = _range(observation, uncertainty, problems)
    row: dict[str, Any] = {
        "source": observation.source,
        "corners": [{"corner": c.label, "value": c.value} for c in observation.corners],
        "corner_count": len(observation.corners),
        "raw_min": None,
        "raw_max": None,
        "min_corner": None,
        "max_corner": None,
        "meas_min": None,
        "meas_max": None,
    }
    if span is not None:
        row.update(
            raw_min=span.raw_min,
            raw_max=span.raw_max,
            min_corner=span.min_corner,
            max_corner=span.max_corner,
            meas_min=span.meas_min,
            meas_max=span.meas_max,
        )
    return row, span


def _window_violations(
    healthy: _Range, who: str, lower: float, upper: float, problems: list[str]
) -> list[dict[str, Any]]:
    """One entry per violated side; a measurement equal to a limit does not violate it."""
    violations: list[dict[str, Any]] = []
    if healthy.meas_min < lower:
        violations.append(
            {
                "side": "lower",
                "limit": lower,
                "measured": healthy.meas_min,
                "corner": healthy.min_corner,
                "raw_value": healthy.raw_min,
                "excursion": lower - healthy.meas_min,
            }
        )
    if healthy.meas_max > upper:
        violations.append(
            {
                "side": "upper",
                "limit": upper,
                "measured": healthy.meas_max,
                "corner": healthy.max_corner,
                "raw_value": healthy.raw_max,
                "excursion": healthy.meas_max - upper,
            }
        )
    if not all(math.isfinite(item["excursion"]) for item in violations):
        problems.append(f"{who}: excursion is not representable as a finite number")
        return []
    return violations


def _overlap(healthy: _Range, fault: _Range, who: str, problems: list[str]) -> dict[str, Any]:
    """Compare the uncertainty-expanded intervals and name the witness corners.

    ``lower_bound`` names the set and corner attaining ``max(H.min, F.min)`` and
    ``upper_bound`` the one attaining ``min(H.max, F.max)``; when the intervals
    are disjoint those two corners are the closest approach.
    """
    lower_from = "healthy" if healthy.meas_min >= fault.meas_min else "fault"
    upper_from = "healthy" if healthy.meas_max <= fault.meas_max else "fault"
    ov_lo = max(healthy.meas_min, fault.meas_min)
    ov_hi = min(healthy.meas_max, fault.meas_max)
    row: dict[str, Any] = {
        "overlaps": ov_lo <= ov_hi,
        "lower_bound": {
            "set": lower_from,
            "corner": healthy.min_corner if lower_from == "healthy" else fault.min_corner,
            "value": ov_lo,
        },
        "upper_bound": {
            "set": upper_from,
            "corner": healthy.max_corner if upper_from == "healthy" else fault.max_corner,
            "value": ov_hi,
        },
    }
    if row["overlaps"]:
        width = ov_hi - ov_lo
        if math.isfinite(width):
            row["overlap_interval"] = [ov_lo, ov_hi]
            row["overlap_width"] = width
        else:
            problems.append(f"{who}: overlap width is not representable as a finite number")
    else:
        margin = ov_lo - ov_hi
        if math.isfinite(margin):
            row["separation_margin"] = margin
        else:
            problems.append(f"{who}: separation margin is not representable as a finite number")
    return row


def _fault_row() -> dict[str, Any]:
    return {
        "outcome": "unassessed",
        "reasons": [],
        "rejected_by_window": None,
        "overlaps": None,
        "lower_bound": None,
        "upper_bound": None,
    }


def _step(
    item: dict[str, Any],
    decision_name: str,
    unit: str | None,
    polarity: str | None,
    operating_point: dict[str, float | str] | None,
    declared_faults: list[str],
) -> dict[str, Any]:
    """Assess one command step; its own problems block every fault of the decision."""
    problems: list[str] = []
    row: dict[str, Any] = {
        "id": "<unnamed>",
        "command_state": None,
        "polarity": None,
        "operating_point": None,
        "unit": unit,
        "acceptance_window": None,
        "uncertainty": None,
        "healthy": None,
        "faults": {},
        "outcome": "unassessed",
        "reasons": problems,
    }
    if not _fields(item, _STEP_FIELDS, f"{decision_name}: step", problems):
        return row
    step_id = item.get("id")
    if _text(step_id):
        row["id"] = step_id
    else:
        problems.append(f"{decision_name}: step id absent")
    name = f"{decision_name}: step {row['id']!r}"
    row["command_state"] = _declared_text(
        item.get("command_state"), f"{name}: command_state", problems
    )
    row["polarity"] = _declared_text(item.get("polarity"), f"{name}: polarity", problems)
    row["operating_point"] = _operating_point(item.get("operating_point"), name, problems)
    if polarity is None or row["polarity"] != polarity:
        problems.append(
            f"{name}: polarity {row['polarity']!r} does not match the decision polarity "
            f"{polarity!r}; evidence from incompatible polarities is not combined"
        )
    if operating_point is None or row["operating_point"] != operating_point:
        problems.append(
            f"{name}: operating_point {_conditions(row['operating_point'])} does not match the "
            f"decision operating_point {_conditions(operating_point)}; evidence from "
            "incompatible operating points is not combined"
        )
    window = item.get("acceptance_window")
    lower = upper = None
    if _fields(window, _WINDOW_FIELDS, f"{name}: acceptance_window", problems):
        lower = _number(window.get("lower"), f"{name}: acceptance_window lower", problems)
        upper = _number(window.get("upper"), f"{name}: acceptance_window upper", problems)
        if lower is not None and upper is not None:
            if lower > upper:
                problems.append(f"{name}: acceptance_window lower exceeds upper")
            else:
                row["acceptance_window"] = {"lower": lower, "upper": upper}
    uncertainty = _number(item.get("uncertainty"), f"{name}: uncertainty", problems)
    if uncertainty is not None:
        if uncertainty < 0:
            problems.append(f"{name}: uncertainty must be a nonnegative half-width")
            uncertainty = None
        else:
            row["uncertainty"] = uncertainty
    faults_value = item.get("faults")
    if not isinstance(faults_value, dict):
        problems.append(f"{name}: faults must be an object mapping each declared fault to evidence")
        faults_value = {}
    for fault_id in sorted(set(faults_value) - set(declared_faults), key=repr):
        problems.append(f"{name}: fault {fault_id!r} is not a declared target fault")
    healthy_span: _Range | None = None
    healthy = _observation(item.get("healthy"), f"{name}: healthy", problems)
    if healthy is not None:
        _bind_scope(
            healthy,
            row["command_state"],
            row["polarity"],
            row["operating_point"],
            unit,
            problems,
        )
        healthy_row, healthy_span = _range_row(healthy, uncertainty or 0.0, problems)
        healthy_row.update(within_window=None, window_violations=[])
        if not problems and healthy_span is not None and lower is not None and upper is not None:
            violations = _window_violations(
                healthy_span, f"{name}: healthy", lower, upper, problems
            )
            healthy_row["window_violations"] = violations
            healthy_row["within_window"] = not violations
        row["healthy"] = healthy_row
    # Recomputed after the healthy observation is bound: a scope defect found there
    # makes the whole step unassessable, so nothing below may assert on it.
    assessable = not problems
    for fault_id in declared_faults:
        who = f"{name}: fault {fault_id!r}"
        fault_row = _fault_row()
        row["faults"][fault_id] = fault_row
        fault_problems: list[str] = fault_row["reasons"]
        if fault_id not in faults_value:
            fault_problems.append("declared fault has no evidence in this step")
            continue
        observation = _observation(faults_value[fault_id], who, fault_problems)
        if observation is None:
            continue
        _bind_scope(
            observation,
            row["command_state"],
            row["polarity"],
            row["operating_point"],
            unit,
            fault_problems,
        )
        range_row, span = _range_row(observation, uncertainty or 0.0, fault_problems)
        fault_row.update(range_row)
        if fault_problems or not assessable or healthy_span is None or span is None:
            continue
        fault_row.update(_overlap(healthy_span, span, who, fault_problems))
        if lower is not None and upper is not None:
            fault_row["rejected_by_window"] = max(span.meas_min, lower) > min(span.meas_max, upper)
        if not fault_problems:
            fault_row["outcome"] = "assessed"
    row["outcome"] = "assessed" if not problems and row["healthy"] is not None else "unassessed"
    return row


def _decision_scope(
    decision_id: str,
    operating_point: dict[str, float | str] | None,
    polarity: str | None,
    command_states: list[str | None],
) -> str:
    if operating_point is None or polarity is None or not command_states or None in command_states:
        return (
            f"Decision {decision_id!r} declares no complete operating point, polarity or command "
            "sequence, so nothing is assessed"
        )
    states = ", ".join(repr(state) for state in command_states)
    return (
        f"Decision {decision_id!r} applies only to operating_point "
        f"{_conditions(operating_point)} with polarity {polarity!r} across command states "
        f"[{states}]; it does not extend to other operating points, polarities, command "
        "sequences or undeclared faults, and it is not release approval"
    )


def _decision(item: Any, inherited: list[str]) -> dict[str, Any]:
    problems = list(inherited)
    row: dict[str, Any] = {
        "id": "<unnamed>",
        "unit": None,
        "polarity": None,
        "operating_point": None,
        "measurement": None,
        "branch": None,
        "assumptions": [],
        "scope": None,
        "status": "unassessed",
        "steps": [],
        "faults": [],
        "reasons": problems,
    }
    if not _fields(item, _DECISION_FIELDS, "decision", problems):
        return row
    declared_id = item.get("id")
    if _text(declared_id):
        row["id"] = declared_id
    else:
        problems.append("decision: id absent")
    name = f"decision {row['id']!r}"
    row["unit"] = _declared_text(item.get("unit"), f"{name}: unit", problems)
    row["polarity"] = _declared_text(
        item.get("polarity"),
        f"{name}: polarity",
        problems,
    )
    row["operating_point"] = _operating_point(item.get("operating_point"), name, problems)
    for key in ("measurement", "branch"):
        row[key] = _optional_text(item.get(key), f"{name}: {key}", problems)
    assumptions = item.get("assumptions")
    if assumptions is not None:
        if isinstance(assumptions, list) and all(map(_text, assumptions)):
            row["assumptions"] = list(assumptions)
        else:
            problems.append(f"{name}: assumptions must be an array of nonempty text")
    faults = item.get("faults")
    declared: list[str] = []
    if isinstance(faults, list) and faults and all(map(_text, faults)):
        declared = list(dict.fromkeys(faults))
        if len(declared) != len(faults):
            problems.append(f"{name}: duplicate target fault id")
    else:
        problems.append(
            f"{name}: faults must be a nonempty array of unique fault ids; without declared "
            "fault evidence nothing is assessed"
        )
    steps = item.get("steps")
    if not isinstance(steps, list) or not steps:
        problems.append(f"{name}: steps must be a nonempty array")
        steps = []
    for index, step in enumerate(steps):
        if not isinstance(step, dict):
            problems.append(f"{name}: step {index}: object required")
            continue
        row["steps"].append(
            _step(step, name, row["unit"], row["polarity"], row["operating_point"], declared)
        )
    row["scope"] = _decision_scope(
        row["id"],
        row["operating_point"],
        row["polarity"],
        [step["command_state"] for step in row["steps"]],
    )
    blocking = list(problems)
    for step in row["steps"]:
        blocking.extend(step["reasons"])
    healthy_failed = [
        step["id"] for step in row["steps"] if (step["healthy"] or {}).get("within_window") is False
    ]
    fault_rows: list[dict[str, Any]] = []
    for fault_id in declared:
        fault_row: dict[str, Any] = {
            "fault": fault_id,
            "outcome": "unassessed",
            "distinguishing_steps": [],
            "rejected_by_steps": [],
            "reasons": [],
        }
        rejected = [
            step["id"]
            for step in row["steps"]
            if step["faults"].get(fault_id, {}).get("rejected_by_window") is True
        ]
        fault_row["rejected_by_steps"] = rejected
        own = [
            reason
            for step in row["steps"]
            for reason in step["faults"].get(fault_id, {}).get("reasons", [])
        ]
        if blocking:
            fault_row["reasons"].append(
                "decision scope, step scope or healthy evidence is not assessable; see "
                "decision reasons"
            )
        elif own:
            fault_row["reasons"].extend(own)
        elif healthy_failed:
            fault_row["outcome"] = "undistinguished"
            fault_row["reasons"].append(
                "healthy observations violate the acceptance window of step(s) "
                f"{', '.join(repr(item) for item in healthy_failed)}; an acceptance window that "
                "healthy does not pass distinguishes no fault"
            )
        elif rejected:
            fault_row["outcome"] = "distinguished"
            fault_row["distinguishing_steps"] = rejected
        else:
            fault_row["outcome"] = "undistinguished"
            fault_row["reasons"].append(
                "no step acceptance window rejects the fault while accepting every healthy corner"
            )
        fault_rows.append(fault_row)
    row["faults"] = fault_rows
    outcomes = {fault_row["outcome"] for fault_row in fault_rows}
    if healthy_failed or "undistinguished" in outcomes:
        row["status"] = "failed"
    elif blocking or "unassessed" in outcomes or not fault_rows:
        row["status"] = "unassessed"
    else:
        row["status"] = "passed"
    return row


def evaluate_diagnostics(policy: dict[str, Any]) -> dict[str, Any]:
    """Compare declared healthy and fault corners with each step's acceptance window."""
    report: dict[str, Any] = {
        "schema_version": 1,
        "status": "unassessed",
        "release_eligible": False,
        "policy_sha256": None,
        "scope": SCOPE,
        "decisions": [],
        "issues": [],
    }
    issues: list[str] = report["issues"]
    if not _fields(policy, _POLICY_FIELDS, "policy", issues):
        return report
    version = policy.get("schema_version")
    if isinstance(version, bool) or version != 1:
        issues.append("Unsupported policy schema")
        return report
    decisions = policy.get("decisions")
    if not isinstance(decisions, list) or not decisions:
        issues.append("No decisions declared")
    seen: set[str] = set()
    for index, item in enumerate(decisions if isinstance(decisions, list) else []):
        if not isinstance(item, dict):
            issues.append(f"Decision {index}: object required")
            continue
        decision = _decision(item, [])
        if decision["id"] in seen:
            issues.append(f"Duplicate decision id: {decision['id']}")
        seen.add(decision["id"])
        report["decisions"].append(decision)
    statuses = {decision["status"] for decision in report["decisions"]}
    report["status"] = (
        "failed"
        if "failed" in statuses
        else "unassessed"
        if issues or "unassessed" in statuses
        else "passed"
    )
    return report


def analyze_diagnostics(policy_path: str | Path) -> dict[str, Any]:
    """Read a policy sidecar, bind the report to its digest and evaluate it."""
    raw = Path(policy_path).read_bytes()
    try:
        policy = json.loads(raw, object_pairs_hook=_no_duplicates, parse_constant=_reject_constant)
    except _DuplicateKeyError as exc:
        report = evaluate_diagnostics({})
        report["issues"] = [f"Policy is ambiguous: {exc}"]
    except ValueError as exc:
        report = evaluate_diagnostics({})
        report["issues"] = [f"Policy is not valid JSON: {exc}"]
    else:
        report = evaluate_diagnostics(policy)
    report["policy_sha256"] = hashlib.sha256(raw).hexdigest()
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("policy", type=Path)
    args = parser.parse_args(argv)
    try:
        report = analyze_diagnostics(args.policy)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        report = evaluate_diagnostics({})
        report["issues"] = [str(exc)]
    print(json.dumps(report, indent=2, allow_nan=False))
    return {"failed": 1, "passed": 0}.get(report["status"], 2)


if __name__ == "__main__":
    raise SystemExit(main())
