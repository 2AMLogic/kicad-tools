"""Re-arm edge ordering check for time-aligned transient captures (Issue #11278).

A protection controller that tripped must not pass a stale gate command when
it re-arms. Level checks at fixed offsets cannot tell a command that rose
*after* the re-arm from one that was already high before it; only the order of
transitions on each channel's own command signal can. This module applies a
user-declared rule to a CSV capture and reports, per re-arm epoch and channel,
whether that channel produced a fresh low-to-high command edge.

Nothing here judges the circuit: thresholds, polarity, propagation budget and
timing tolerance come only from the rule file, the report records the sha256
of both inputs, and no simulator is run. Run it through
``kct transient-rearm-check capture.csv rule.json``.

The capture is a CSV with a ``time_s`` column (strictly increasing) and one
named column per signal; unreferenced columns are ignored. The rule file has
no optional fields::

    {
      "fault": {"signal": "TRIP", "threshold": 1.5, "polarity": "active_high"},
      "arm": {"signal": "PERMIT", "threshold": 1.5, "polarity": "active_high"},
      "channels": [
        {"name": "A",
         "command": {"signal": "CMD_A", "threshold": 1.6, "polarity": "active_high"},
         "output": {"signal": "DRV_A", "threshold": 2.0, "polarity": "active_high"},
         "max_propagation_s": 2e-07}
      ],
      "timing_tolerance_s": 2e-08
    }

Semantics:

* A *crossing* is a sample pair across which the signal moves from the
  inactive to the active side of its threshold (``>`` for ``active_high``,
  ``<`` for ``active_low``; a sample exactly at the threshold is inactive).
  The crossing time is the **later** sample of that pair; nothing is
  interpolated. A signal already active at the first sample has no crossing
  and is reported as held from capture start.
* An *epoch* begins at each arm crossing that follows a fault assertion (or
  at the first arm crossing when the capture holds no fault). The next fault
  assertion closes it, so a command seen in one epoch never counts for a
  later one.
* A channel is *enabled* in an epoch when its output crosses at or after the
  arm inside the epoch. An output that never does is ``not_enabled``, which is
  not a failure.
* An enabled channel needs a command crossing on its **own** command signal
  inside the epoch, and its output must follow that crossing within
  ``max_propagation_s``. Verdicts: ``pass``; ``fail`` with reason
  ``stale_command``, ``output_before_command`` or ``output_late``; or
  ``indeterminate`` when the order cannot be resolved to the declared
  tolerance. ``indeterminate`` is never a pass.

Exit code: 0 when every enabled channel in every epoch passes, 1 on any
``fail``, 2 when nothing fails but something is ``indeterminate``. A refusal
(bad rule or bad capture) raises :class:`RuleError`.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import statistics
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

COMMAND = "transient-rearm-check"
PASS = "pass"
FAIL = "fail"
INDETERMINATE = "indeterminate"
NOT_ENABLED = "not_enabled"
VERDICTS = (PASS, FAIL, INDETERMINATE, NOT_ENABLED)

WITHIN_TOLERANCE = "within_tolerance"
SAMPLE_INTERVAL = "sample_interval_exceeds_tolerance"
STALE_COMMAND = "stale_command"
OUTPUT_BEFORE_COMMAND = "output_before_command"
OUTPUT_LATE = "output_late"
OUTPUT_NEVER_ACTIVE = "output_never_active"
OUTPUT_ACTIVE_AT_ARM = "output_active_at_arm"
FRESH_COMMAND = "fresh_command"

#: Exit code when nothing fails but at least one channel is indeterminate.
EXIT_INDETERMINATE = 2

ACTIVE_HIGH = "active_high"
ACTIVE_LOW = "active_low"
POLARITIES = (ACTIVE_HIGH, ACTIVE_LOW)
TIME_COLUMN = "time_s"
CROSSING_CONVENTION = (
    "crossing time is the later sample of the inactive->active pair; no interpolation"
)
ROW_CONVENTION = "row indices are 0-based data rows; the header is not a row"

_RULE_FIELDS = frozenset({"fault", "arm", "channels", "timing_tolerance_s"})
_EDGE_FIELDS = frozenset({"signal", "threshold", "polarity"})
_CHANNEL_FIELDS = frozenset({"name", "command", "output", "max_propagation_s"})


class RuleError(ValueError):
    """The rule file or the capture cannot be used; the check refuses to run."""


class _DuplicateKeyError(ValueError):
    """A JSON object repeated a key, so its meaning is ambiguous."""


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateKeyError(f"duplicate object key {key!r}")
        result[key] = value
    return result


@dataclass(frozen=True)
class Edge:
    """One declared assertion: a signal, the threshold it crosses and the direction."""

    signal: str
    threshold: float
    polarity: str

    def is_active(self, value: float) -> bool:
        if self.polarity == ACTIVE_HIGH:
            return value > self.threshold
        return value < self.threshold

    def as_dict(self) -> dict[str, Any]:
        return {"signal": self.signal, "threshold": self.threshold, "polarity": self.polarity}


@dataclass(frozen=True)
class Channel:
    """One gated channel: its own command and output assertions and propagation budget."""

    name: str
    command: Edge
    output: Edge
    max_propagation_s: float


@dataclass(frozen=True)
class Rule:
    fault: Edge
    arm: Edge
    channels: tuple[Channel, ...]
    timing_tolerance_s: float


@dataclass(frozen=True)
class Capture:
    """One time-aligned capture: a strictly increasing time axis and named columns."""

    time_s: tuple[float, ...]
    signals: dict[str, tuple[float, ...]]


@dataclass(frozen=True)
class Epoch:
    """One re-arm epoch: data rows ``start_row <= row < limit_row``."""

    index: int
    fault_row: int | None
    start_row: int
    limit_row: int


# ---------------------------------------------------------------------------
# Loading and validation
# ---------------------------------------------------------------------------


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _object(record: Any, allowed: frozenset[str], name: str, problems: list[str]) -> bool:
    """Reject a record that is not an object or that carries unknown fields."""
    if not isinstance(record, dict):
        problems.append(f"{name}: object required")
        return False
    for key in sorted(set(record) - allowed):
        problems.append(f"{name}: unknown field {key!r}")
    return True


def _finite_number(value: Any, name: str, problems: list[str]) -> float | None:
    """Return ``value`` as a finite float; a bool, a string, NaN or infinity is refused."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        problems.append(f"{name}: finite number required")
        return None
    number = float(value)
    if not math.isfinite(number):
        problems.append(f"{name}: finite number required")
        return None
    return number


def _non_negative(value: Any, name: str, problems: list[str]) -> float | None:
    number = _finite_number(value, name, problems)
    if number is not None and number < 0:
        problems.append(f"{name}: must not be negative")
        return None
    return number


def _edge(record: Any, name: str, problems: list[str]) -> Edge | None:
    if not _object(record, _EDGE_FIELDS, name, problems):
        return None
    signal = record.get("signal")
    if not _text(signal):
        problems.append(f"{name}: signal must be a non-empty string")
    threshold = _finite_number(record.get("threshold"), f"{name}: threshold", problems)
    polarity = record.get("polarity")
    if polarity not in POLARITIES:
        problems.append(f"{name}: polarity must be one of {', '.join(POLARITIES)}")
    if not _text(signal) or threshold is None or polarity not in POLARITIES:
        return None
    return Edge(signal, threshold, polarity)


def _rule(raw: Any) -> Rule:
    problems: list[str] = []
    if not _object(raw, _RULE_FIELDS, "rule", problems):
        raise RuleError("; ".join(problems))
    fault = _edge(raw.get("fault"), "rule: fault", problems)
    arm = _edge(raw.get("arm"), "rule: arm", problems)
    tolerance = _non_negative(raw.get("timing_tolerance_s"), "rule: timing_tolerance_s", problems)
    records = raw.get("channels")
    if not isinstance(records, list) or not records:
        problems.append("rule: channels must be a non-empty array")
        records = []
    channels: list[Channel] = []
    names: set[str] = set()
    for index, record in enumerate(records):
        label = f"rule: channel {index}"
        if not _object(record, _CHANNEL_FIELDS, label, problems):
            continue
        name = record.get("name")
        if not _text(name):
            problems.append(f"{label}: name must be a non-empty string")
            named = False
        elif name in names:
            problems.append(f"{label}: duplicate channel name {name!r}")
            named = False
        else:
            names.add(name)
            named = True
        command = _edge(record.get("command"), f"{label}: command", problems)
        output = _edge(record.get("output"), f"{label}: output", problems)
        budget = _non_negative(
            record.get("max_propagation_s"), f"{label}: max_propagation_s", problems
        )
        if named and command is not None and output is not None and budget is not None:
            channels.append(Channel(str(name), command, output, budget))
    if problems or fault is None or arm is None or tolerance is None:
        raise RuleError("; ".join(problems) or "rule: incomplete")
    return Rule(fault, arm, tuple(channels), tolerance)


def load_rule(path: Path) -> tuple[Rule, str]:
    """Read and validate the rule file; returns the rule and the file's sha256."""
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise RuleError(f"cannot read rule {path}: {exc.strerror}") from exc
    try:
        raw = json.loads(data, object_pairs_hook=_no_duplicates)
    except _DuplicateKeyError as exc:
        raise RuleError(f"rule {path} is ambiguous: {exc}") from exc
    except (ValueError, UnicodeDecodeError) as exc:
        raise RuleError(f"rule {path} is not valid JSON: {exc}") from exc
    return _rule(raw), hashlib.sha256(data).hexdigest()


def load_capture(path: Path) -> tuple[Capture, str]:
    """Read and validate the CSV capture; returns it and the file's sha256."""
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise RuleError(f"cannot read capture {path}: {exc.strerror}") from exc
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise RuleError(f"capture {path} is not UTF-8 text: {exc}") from exc
    try:
        rows = list(csv.reader(io.StringIO(text)))
    except csv.Error as exc:
        raise RuleError(f"capture {path} is not a readable CSV: {exc}") from exc

    header: list[str] | None = None
    columns: dict[str, list[float]] = {}
    index = 0
    for row in rows:
        if not row:
            continue
        if header is None:
            header = [cell.strip() for cell in row]
            seen: set[str] = set()
            for column, name in enumerate(header):
                if not name:
                    raise RuleError(f"capture {path}: column {column} has an empty header")
                if name in seen:
                    raise RuleError(f"capture {path}: duplicate signal name {name!r}")
                seen.add(name)
            if TIME_COLUMN not in seen:
                raise RuleError(f"capture {path}: no {TIME_COLUMN} column")
            columns = {name: [] for name in header}
            continue
        if len(row) != len(header):
            raise RuleError(
                f"capture {path}: row {index} has {len(row)} values, header has {len(header)}"
            )
        for name, cell in zip(header, row, strict=True):
            try:
                value = float(cell)
            except ValueError:
                raise RuleError(
                    f"capture {path}: row {index}, {name!r}: non-numeric value {cell.strip()!r}"
                ) from None
            if not math.isfinite(value):
                raise RuleError(
                    f"capture {path}: row {index}, {name!r}: non-finite value {cell.strip()!r}"
                )
            columns[name].append(value)
        index += 1

    time_s = columns.get(TIME_COLUMN, [])
    if len(time_s) < 2:
        raise RuleError(f"capture {path}: needs at least two rows (got {len(time_s)})")
    for later in range(1, len(time_s)):
        if time_s[later] == time_s[later - 1]:
            raise RuleError(f"capture {path}: duplicate {TIME_COLUMN} value at row {later}")
        if time_s[later] < time_s[later - 1]:
            raise RuleError(f"capture {path}: {TIME_COLUMN} decreases at row {later}")
    signals = {name: tuple(values) for name, values in columns.items()}
    return Capture(tuple(time_s), signals), hashlib.sha256(data).hexdigest()


def _check_signals(capture: Capture, rule: Rule) -> None:
    referenced: list[tuple[str, Edge]] = [("fault", rule.fault), ("arm", rule.arm)]
    for channel in rule.channels:
        referenced.append((f"channel {channel.name!r} command", channel.command))
        referenced.append((f"channel {channel.name!r} output", channel.output))
    problems = [
        f"rule {label} signal {edge.signal!r} is not a capture column"
        for label, edge in referenced
        if edge.signal not in capture.signals
    ]
    if problems:
        raise RuleError("; ".join(problems))


# ---------------------------------------------------------------------------
# Evaluation
# ---------------------------------------------------------------------------


def _crossings(values: tuple[float, ...], edge: Edge) -> list[int]:
    """Later-sample index of every inactive->active transition of ``values``."""
    found: list[int] = []
    previous = edge.is_active(values[0])
    for row in range(1, len(values)):
        current = edge.is_active(values[row])
        if current and not previous:
            found.append(row)
        previous = current
    return found


def _epochs(fault_rows: list[int], arm_rows: list[int], row_count: int) -> list[Epoch]:
    """Epochs open at an arm crossing that follows a fault (or at the first arm)."""
    events = sorted([(row, 0) for row in fault_rows] + [(row, 1) for row in arm_rows])
    epochs: list[Epoch] = []
    open_epoch: Epoch | None = None
    faulted = False
    last_fault: int | None = None
    arm_seen = False
    for row, kind in events:
        if kind == 0:
            if open_epoch is not None:
                epochs.append(replace(open_epoch, limit_row=row))
                open_epoch = None
            faulted = True
            last_fault = row
            continue
        if faulted or not arm_seen:
            open_epoch = Epoch(len(epochs), last_fault if faulted else None, row, row_count)
            faulted = False
        arm_seen = True
    if open_epoch is not None:
        epochs.append(open_epoch)
    return epochs


def _median_interval(time_s: tuple[float, ...], row: int) -> float:
    """Median of up to five sample intervals centred on the crossing that ends at ``row``."""
    last = len(time_s) - 2
    low = max(row - 3, 0)
    high = min(row + 1, last)
    return statistics.median([time_s[i + 1] - time_s[i] for i in range(low, high + 1)])


def _first_in(rows: list[int], start: int, limit: int) -> int | None:
    return next((row for row in rows if start <= row < limit), None)


def _evaluate_channel(
    capture: Capture, rule: Rule, channel: Channel, epoch: Epoch, crossings: dict
) -> dict[str, Any]:
    time_s = capture.time_s
    tolerance = rule.timing_tolerance_s
    start, limit = epoch.start_row, epoch.limit_row
    arm_time = time_s[start]
    arm_interval = _median_interval(time_s, start)
    command_signal, output_signal = channel.command.signal, channel.output.signal

    output_row = _first_in(crossings[(channel.name, "output")], start, limit)
    fresh_row = _first_in(crossings[(channel.name, "command")], start, limit)
    held_row = next(
        (row for row in reversed(crossings[(channel.name, "command")]) if row < start), None
    )
    active_at_arm = channel.command.is_active(capture.signals[command_signal][start])

    result: dict[str, Any] = {
        "channel": channel.name,
        "verdict": NOT_ENABLED,
        "reason": OUTPUT_NEVER_ACTIVE,
        "detail": (
            f"output {output_signal!r} never went active between the arm and the end of the epoch"
        ),
        "fault_time_s": time_s[epoch.fault_row] if epoch.fault_row is not None else None,
        "arm_time_s": arm_time,
        "command_time_s": None,
        "command_row": None,
        "output_time_s": None,
        "output_row": None,
        "command_in_epoch": False,
        "command_held_from_capture_start": False,
        "indeterminate_edge": None,
        "sample_interval_s": {"arm": arm_interval, "command": None},
    }

    if output_row is None:
        if channel.output.is_active(capture.signals[output_signal][start]):
            result["reason"] = OUTPUT_ACTIVE_AT_ARM
            result["detail"] = (
                f"output {output_signal!r} was already active at the arm and did not cross "
                "inactive-to-active in the epoch"
            )
        return _with_witness(result, capture, rule, channel, epoch)

    output_time = time_s[output_row]
    result["output_time_s"] = output_time
    result["output_row"] = output_row

    command_row: int | None = None
    command_interval: float | None = None

    def stale(row: int | None) -> None:
        nonlocal command_row
        command_row = row
        result["verdict"] = FAIL
        result["reason"] = STALE_COMMAND
        if row is None:
            result["command_held_from_capture_start"] = True
            result["detail"] = (
                f"command {command_signal!r} was active from capture start and produced "
                "no low-to-high transition in the epoch"
            )
            return
        lead = time_s[row]
        result["detail"] = (
            f"command {command_signal!r} was already active at the arm edge (crossed at "
            f"row {row}, {arm_time - lead:.6g} s before it) and produced no new "
            "low-to-high transition in the epoch"
        )

    if fresh_row is not None:
        command_row = fresh_row
        command_interval = _median_interval(time_s, fresh_row)
        delta = time_s[fresh_row] - arm_time
        result["command_in_epoch"] = True
        if delta <= tolerance:
            _indeterminate(
                result,
                WITHIN_TOLERANCE,
                None,
                f"command {command_signal!r} crossed {delta:.6g} s after the arm, within "
                f"timing_tolerance_s {tolerance:.6g} s",
            )
        elif arm_interval > tolerance:
            _indeterminate(
                result, SAMPLE_INTERVAL, "arm", _interval_detail("arm", arm_interval, tolerance)
            )
        elif command_interval > tolerance:
            _indeterminate(
                result,
                SAMPLE_INTERVAL,
                "command",
                _interval_detail("command", command_interval, tolerance),
            )
        elif output_time < time_s[fresh_row]:
            result["verdict"] = FAIL
            result["reason"] = OUTPUT_BEFORE_COMMAND
            result["detail"] = (
                f"output {output_signal!r} went active {time_s[fresh_row] - output_time:.6g} s "
                f"before the fresh command edge at row {fresh_row}"
            )
        elif output_time - time_s[fresh_row] > channel.max_propagation_s:
            result["verdict"] = FAIL
            result["reason"] = OUTPUT_LATE
            result["detail"] = (
                f"output {output_signal!r} went active {output_time - time_s[fresh_row]:.6g} s "
                f"after the command edge, beyond max_propagation_s "
                f"{channel.max_propagation_s:.6g} s"
            )
        else:
            result["verdict"] = PASS
            result["reason"] = FRESH_COMMAND
            result["detail"] = (
                f"command {command_signal!r} crossed {delta:.6g} s after the arm; output "
                f"followed within {output_time - time_s[fresh_row]:.6g} s"
            )
    elif active_at_arm:
        if held_row is not None:
            command_row = held_row
            command_interval = _median_interval(time_s, held_row)
            delta = time_s[held_row] - arm_time
            if abs(delta) <= tolerance:
                _indeterminate(
                    result,
                    WITHIN_TOLERANCE,
                    None,
                    f"command {command_signal!r} crossed {-delta:.6g} s before the arm, "
                    f"within timing_tolerance_s {tolerance:.6g} s",
                )
            elif arm_interval > tolerance:
                _indeterminate(
                    result, SAMPLE_INTERVAL, "arm", _interval_detail("arm", arm_interval, tolerance)
                )
            elif command_interval > tolerance:
                _indeterminate(
                    result,
                    SAMPLE_INTERVAL,
                    "command",
                    _interval_detail("command", command_interval, tolerance),
                )
            else:
                stale(held_row)
        elif arm_interval > tolerance:
            _indeterminate(
                result, SAMPLE_INTERVAL, "arm", _interval_detail("arm", arm_interval, tolerance)
            )
        else:
            stale(None)
    elif arm_interval > tolerance:
        _indeterminate(
            result, SAMPLE_INTERVAL, "arm", _interval_detail("arm", arm_interval, tolerance)
        )
    else:
        result["verdict"] = FAIL
        result["reason"] = OUTPUT_BEFORE_COMMAND
        result["detail"] = (
            f"output {output_signal!r} went active at row {output_row} with no "
            f"{command_signal!r} transition in the epoch"
        )

    if command_row is not None:
        result["command_time_s"] = time_s[command_row]
        result["command_row"] = command_row
    result["sample_interval_s"]["command"] = command_interval
    return _with_witness(result, capture, rule, channel, epoch)


def _interval_detail(edge: str, interval: float, tolerance: float) -> str:
    return (
        f"median sample interval {interval:.6g} s around the {edge} edge exceeds "
        f"timing_tolerance_s {tolerance:.6g} s"
    )


def _indeterminate(result: dict[str, Any], reason: str, edge: str | None, detail: str) -> None:
    result["verdict"] = INDETERMINATE
    result["reason"] = reason
    result["indeterminate_edge"] = edge
    result["detail"] = detail


def _with_witness(
    result: dict[str, Any], capture: Capture, rule: Rule, channel: Channel, epoch: Epoch
) -> dict[str, Any]:
    """Attach the bracketing row pairs and the actual capture rows they name."""
    crossing_rows = {
        "fault": None if epoch.fault_row is None else [epoch.fault_row - 1, epoch.fault_row],
        "arm": [epoch.start_row - 1, epoch.start_row],
        "command": None
        if result["command_row"] is None
        else [result["command_row"] - 1, result["command_row"]],
        "output": None
        if result["output_row"] is None
        else [result["output_row"] - 1, result["output_row"]],
    }
    rows = sorted({row for pair in crossing_rows.values() if pair for row in pair})
    witness = []
    for row in rows:
        witness.append(
            {
                "row": row,
                "time_s": capture.time_s[row],
                "fault": capture.signals[rule.fault.signal][row],
                "arm": capture.signals[rule.arm.signal][row],
                "command": capture.signals[channel.command.signal][row],
                "output": capture.signals[channel.output.signal][row],
            }
        )
    result["crossing_rows"] = crossing_rows
    result["witness"] = witness
    return result


def evaluate(capture: Capture, rule: Rule) -> list[dict[str, Any]]:
    """Epoch and channel verdicts for a validated capture and rule."""
    time_s = capture.time_s
    fault_rows = _crossings(capture.signals[rule.fault.signal], rule.fault)
    arm_rows = _crossings(capture.signals[rule.arm.signal], rule.arm)
    crossings: dict[tuple[str, str], list[int]] = {}
    for channel in rule.channels:
        crossings[(channel.name, "command")] = _crossings(
            capture.signals[channel.command.signal], channel.command
        )
        crossings[(channel.name, "output")] = _crossings(
            capture.signals[channel.output.signal], channel.output
        )
    epochs = []
    for epoch in _epochs(fault_rows, arm_rows, len(time_s)):
        closed = epoch.limit_row < len(time_s)
        epochs.append(
            {
                "epoch": epoch.index + 1,
                "fault_time_s": time_s[epoch.fault_row] if epoch.fault_row is not None else None,
                "fault_row": epoch.fault_row,
                "arm_time_s": time_s[epoch.start_row],
                "arm_row": epoch.start_row,
                "end_time_s": time_s[epoch.limit_row] if closed else None,
                "end_row": epoch.limit_row if closed else None,
                "channels": [
                    _evaluate_channel(capture, rule, channel, epoch, crossings)
                    for channel in rule.channels
                ],
            }
        )
    return epochs


def check_rearm_edges(capture_path: Path | str, rule_path: Path | str) -> dict[str, Any]:
    """Run the whole check and return the JSON-ready report.

    Raises :class:`RuleError` when either input is refused.
    """
    capture_file, rule_file = Path(capture_path), Path(rule_path)
    rule, rule_sha256 = load_rule(rule_file)
    capture, capture_sha256 = load_capture(capture_file)
    _check_signals(capture, rule)
    epochs = evaluate(capture, rule)

    counts = dict.fromkeys(VERDICTS, 0)
    for epoch in epochs:
        for channel in epoch["channels"]:
            counts[channel["verdict"]] += 1
    if counts[FAIL]:
        verdict, exit_code = FAIL, 1
    elif counts[INDETERMINATE]:
        verdict, exit_code = INDETERMINATE, EXIT_INDETERMINATE
    else:
        verdict, exit_code = PASS, 0
    return {
        "command": COMMAND,
        "capture": {
            "path": str(capture_file),
            "sha256": capture_sha256,
            "rows": len(capture.time_s),
            "signals": list(capture.signals),
        },
        "rule": {
            "path": str(rule_file),
            "sha256": rule_sha256,
            "fault": rule.fault.as_dict(),
            "arm": rule.arm.as_dict(),
            "channels": [
                {
                    "name": channel.name,
                    "command": channel.command.as_dict(),
                    "output": channel.output.as_dict(),
                    "max_propagation_s": channel.max_propagation_s,
                }
                for channel in rule.channels
            ],
            "timing_tolerance_s": rule.timing_tolerance_s,
        },
        "conventions": {"crossing_time": CROSSING_CONVENTION, "rows": ROW_CONVENTION},
        "epochs": epochs,
        "summary": {
            "epochs": len(epochs),
            "channels": sum(counts.values()),
            "pass": counts[PASS],
            "fail": counts[FAIL],
            "indeterminate": counts[INDETERMINATE],
            "not_enabled": counts[NOT_ENABLED],
        },
        "verdict": verdict,
        "exit_code": exit_code,
        "success": True,
    }
