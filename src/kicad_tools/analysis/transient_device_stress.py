"""Simultaneous MOSFET terminal voltage, current and SOA witnesses (Issue #11485).

A switching fault can stay inside a MOSFET's absolute drain-voltage and
drain-current ratings while briefly leaving its forward safe operating area:
the voltage and the current only matter *together*, at one sample.
``kct transient-pair-stress`` (#11273) reports simultaneous voltage
differences; this module reports, per declared device, the simultaneous
``Vds x Id`` product from a CSV capture of that device, so a simulation and a
first-article bench capture can be compared mechanically.

Nothing here judges the design.  Every unit, sign convention and channel
binding comes from the spec file, a device's three channels are always read
from **one** capture and paired at the same row (another device or another
acquisition never supplies a channel), no sample is resampled or
interpolated, and an SOA curve is never extrapolated.  The report records the
sha256 of every input.  It is run through
``kct transient-device-stress SPEC.json [--capture CAPTURE.csv]``.

The spec is a JSON object (unknown fields are refused)::

    {
      "capture": "run.csv",                       # optional default capture
      "devices": [
        {"id": "Q1",
         "capture": "run.csv",                    # optional, wins over defaults
         "drain_voltage_channel": "V(d)",
         "source_voltage_channel": "V(s)",
         "drain_current_channel": "I(d)",
         "time_column": "time", "time_unit": "us",
         "voltage_unit": "V", "current_unit": "A",
         "current_sign_convention": "into_drain_positive",
         "case_id": "fault-3",                    # and/or a run/case column
         "power_threshold_w": 2000.0,             # optional
         "capture_case_temperature_c": 25.0,      # optional
         "model_assumptions": {"gate_charge": "..."},   # optional, verbatim
         "soa": {"points": [{"vds_v": 10, "id_a": 100}, {"vds_v": 100, "id_a": 10}],
                 "vds_max_v": 150,
                 "case_temperature_c": 25, "pulse_duration_s": 1e-4}}   # optional
      ]
    }

Semantics (also emitted in the report's ``conventions``):

* ``Vds = V(drain) - V(source)`` and the drain current is normalised to
  *positive into the drain* from the declared sign convention, row by row.
* Forward quadrant: ``Vds > 0`` and ``Id > 0``.  Reverse conduction:
  ``Vds < 0`` and ``Id < 0``.  Samples with ``Vds * Id < 0`` return reactive
  energy to the source of the capture; samples on an axis carry no power.
* Terminal energy is the trapezoidal integral of ``Vds * Id`` over the
  capture, split by those categories (each category's series is zero outside
  its quadrant, so the three parts sum exactly to the net).  It is the
  *terminal* electrical energy: it includes the reactive output-capacitance
  displacement energy and is **not** resistive channel dissipation, and no
  field is labelled as such.
* Peak and span witnesses are actual capture rows; the first row wins a tie
  and ``tie_count`` says how many rows tied.
* SOA: forward-quadrant samples whose ``Vds`` lies inside the polyline's
  voltage domain are compared with the log-log linear interpolation of the
  declared vertices.  Forward samples outside the domain are counted and
  witnessed as ``undefined_domain``, never extrapolated, and prevent an
  unqualified ``within_soa`` status.  Temperature or pulse conditions that the
  spec and capture cannot establish become structured ``information_gaps``.

A refusal (bad spec or bad capture) raises :class:`DeviceStressError`.
"""

from __future__ import annotations

import bisect
import csv
import hashlib
import io
import json
import math
import statistics
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

COMMAND = "transient-device-stress"
SCHEMA_VERSION = 1

TIME_UNITS: dict[str, float] = {"s": 1.0, "ms": 1e-3, "us": 1e-6, "ns": 1e-9}
VOLTAGE_UNITS: dict[str, float] = {"V": 1.0, "mV": 1e-3, "kV": 1e3}
CURRENT_UNITS: dict[str, float] = {"A": 1.0, "mA": 1e-3, "uA": 1e-6, "kA": 1e3}
SIGN_CONVENTIONS: dict[str, float] = {"into_drain_positive": 1.0, "out_of_drain_positive": -1.0}

#: Case/run id column names recognised when a device does not name its own.
DEFAULT_CASE_COLUMNS = ("run", "case", "case_id", "run_id")

# Stable information-gap codes.
GAP_SOA_TEMPERATURE = "soa_case_temperature_missing"
GAP_CAPTURE_TEMPERATURE = "capture_case_temperature_missing"
GAP_CAPTURE_HOTTER = "capture_temperature_exceeds_soa_temperature"
GAP_SOA_PULSE = "soa_pulse_duration_missing"
GAP_SPAN_LONGER = "excursion_exceeds_soa_pulse_duration"
GAP_MULTIPLE_EXCURSIONS = "multiple_excursions_vs_single_pulse_curve"
GAP_COARSE_SAMPLING = "sample_spacing_exceeds_soa_pulse_duration"

STATUS_EXCEEDS = "exceeds_soa"
STATUS_UNDEFINED = "undefined_domain"
STATUS_WITHIN = "within_soa"
STATUS_WITHIN_UNQUALIFIED = "within_soa_unqualified"

CONVENTIONS: dict[str, str] = {
    "row_index": "0-based data row; the CSV header is not a row",
    "pairing": (
        "a device's drain voltage, source voltage, drain current and time are read from one "
        "capture and paired at the same row; no channel is supplied by another device or capture"
    ),
    "vds": "Vds = V(drain) - V(source), both in volts",
    "drain_current": (
        "id_a is positive into the drain after the declared current_sign_convention; "
        "id_raw is the capture value in the declared current_unit before normalisation"
    ),
    "forward_quadrant": "Vds > 0 and Id > 0; power_w = Vds * Id",
    "reverse_conduction": "Vds < 0 and Id < 0; excluded from forward peaks and the SOA comparison",
    "negative_terminal_power": "Vds * Id < 0 (reactive return); a sample on an axis carries 0 W",
    "terminal_energy": (
        "trapezoidal integral of Vds * Id over the capture samples, split by quadrant; it is "
        "external terminal energy including reactive Coss displacement energy, not resistive "
        "channel dissipation"
    ),
    "tie_rule": "the first row attaining a peak is the witness; tie_count counts the tied rows",
    "spans": (
        "contiguous sample-aligned row runs; duration_s is last_time - first_time (0 for a "
        "single sample, whose extent is bracketed by prev_time_s/next_time_s)"
    ),
    "soa_interpolation": (
        "log-log linear between declared vertices inside [vds_v min, vds_v max]; never "
        "extrapolated, no resampling of capture rows"
    ),
    "vds_rating": "vds_max_v exceedance counts every sample with Vds > vds_max_v",
}

_SPEC_FIELDS = frozenset({"capture", "devices"})
_DEVICE_FIELDS = frozenset(
    {
        "id",
        "capture",
        "drain_voltage_channel",
        "source_voltage_channel",
        "drain_current_channel",
        "time_column",
        "time_unit",
        "voltage_unit",
        "current_unit",
        "current_sign_convention",
        "case_id",
        "case_column",
        "power_threshold_w",
        "capture_case_temperature_c",
        "model_assumptions",
        "soa",
    }
)
_SOA_FIELDS = frozenset({"points", "vds_max_v", "case_temperature_c", "pulse_duration_s"})
_POINT_FIELDS = frozenset({"vds_v", "id_a"})
_REQUIRED_TEXT = (
    "drain_voltage_channel",
    "source_voltage_channel",
    "drain_current_channel",
    "time_column",
)


class DeviceStressError(ValueError):
    """The spec or a capture cannot be used; the report refuses to run."""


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
class SoaCurve:
    """A declared single-pulse SOA polyline (``vds_v`` strictly increasing)."""

    points: tuple[tuple[float, float], ...]
    vds_max_v: float
    case_temperature_c: float | None
    pulse_duration_s: float | None

    @property
    def v_min(self) -> float:
        return self.points[0][0]

    @property
    def v_max(self) -> float:
        return self.points[-1][0]

    def limit_a(self, vds: float) -> float:
        """Log-log linear SOA current limit at ``vds`` (within the curve's domain only)."""
        if not math.isfinite(vds) or vds < self.v_min or vds > self.v_max:
            raise ValueError(
                f"vds {vds!r} is outside SOA curve domain [{self.v_min:g}, {self.v_max:g}] V"
            )
        volts = [p[0] for p in self.points]
        k = bisect.bisect_right(volts, vds) - 1
        if k >= len(self.points) - 1:
            return self.points[-1][1]
        v0, i0 = self.points[k]
        if vds == v0:
            return i0
        v1, i1 = self.points[k + 1]
        exponent = math.log(i1 / i0) / math.log(v1 / v0)
        return float(i0 * (vds / v0) ** exponent)


@dataclass(frozen=True)
class DeviceSpec:
    id: str
    capture: Path
    drain_voltage_channel: str
    source_voltage_channel: str
    drain_current_channel: str
    time_column: str
    time_unit: str
    voltage_unit: str
    current_unit: str
    current_sign_convention: str
    case_id: str | None
    case_column: str | None
    power_threshold_w: float | None
    capture_case_temperature_c: float | None
    model_assumptions: Any
    soa: SoaCurve | None


@dataclass(frozen=True)
class _RawCapture:
    path: Path
    sha256: str
    header: tuple[str, ...]
    rows: tuple[tuple[str, ...], ...]


# ---------------------------------------------------------------------------
# Spec validation
# ---------------------------------------------------------------------------


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _object(record: Any, allowed: frozenset[str], name: str, problems: list[str]) -> bool:
    if not isinstance(record, dict):
        problems.append(f"{name}: object required")
        return False
    for key in sorted(set(record) - allowed):
        problems.append(f"{name}: unknown field {key!r}")
    return True


def _finite(value: Any, name: str, problems: list[str], *, positive: bool = False) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        problems.append(f"{name}: finite number required")
        return None
    number = float(value)
    if not math.isfinite(number):
        problems.append(f"{name}: finite number required")
        return None
    if positive and number <= 0:
        problems.append(f"{name}: must be positive")
        return None
    return number


def _soa(record: Any, name: str, problems: list[str]) -> SoaCurve | None:
    if not _object(record, _SOA_FIELDS, name, problems):
        return None
    before = len(problems)
    raw_points = record.get("points")
    points: list[tuple[float, float]] = []
    if not isinstance(raw_points, list) or len(raw_points) < 2:
        problems.append(f"{name}: points must be an array of at least 2 vertices")
    else:
        for index, point in enumerate(raw_points):
            label = f"{name}: point {index}"
            if not _object(point, _POINT_FIELDS, label, problems):
                continue
            v = _finite(point.get("vds_v"), f"{label}: vds_v", problems, positive=True)
            i = _finite(point.get("id_a"), f"{label}: id_a", problems, positive=True)
            if v is not None and i is not None:
                points.append((v, i))
    vds_max = _finite(record.get("vds_max_v"), f"{name}: vds_max_v", problems, positive=True)
    temperature = None
    if record.get("case_temperature_c") is not None:
        temperature = _finite(record["case_temperature_c"], f"{name}: case_temperature_c", problems)
    pulse = None
    if record.get("pulse_duration_s") is not None:
        pulse = _finite(
            record["pulse_duration_s"], f"{name}: pulse_duration_s", problems, positive=True
        )
    if len(problems) > before:
        return None
    for (v0, _), (v1, _) in zip(points, points[1:], strict=False):
        if v1 <= v0:
            problems.append(f"{name}: vds_v must be strictly increasing")
            return None
    assert vds_max is not None
    if points[-1][0] > vds_max:
        problems.append(f"{name}: a polyline point exceeds vds_max_v ({vds_max:g})")
        return None
    return SoaCurve(tuple(points), vds_max, temperature, pulse)


def _device(
    record: Any,
    index: int,
    base: Path,
    default_capture: Path | None,
    ids: set[str],
    problems: list[str],
) -> DeviceSpec | None:
    label = f"device {index}"
    if not _object(record, _DEVICE_FIELDS, label, problems):
        return None
    before = len(problems)
    raw_id = record.get("id")
    device_id: str | None = None
    if not _text(raw_id):
        problems.append(f"{label}: id must be a non-empty string")
    else:
        device_id = raw_id.strip()
        if device_id in ids:
            problems.append(f"{label}: duplicate device id {device_id!r}")
        else:
            ids.add(device_id)
            label = f"device {device_id!r}"
    for field in _REQUIRED_TEXT:
        if not _text(record.get(field)):
            problems.append(f"{label}: {field} must be a non-empty string")
    for field, table in (
        ("time_unit", TIME_UNITS),
        ("voltage_unit", VOLTAGE_UNITS),
        ("current_unit", CURRENT_UNITS),
        ("current_sign_convention", SIGN_CONVENTIONS),
    ):
        value = record.get(field)
        if not isinstance(value, str) or value not in table:
            problems.append(f"{label}: {field} must be one of {', '.join(table)}")
    channels = [record.get(f) for f in _REQUIRED_TEXT]
    if all(_text(c) for c in channels) and len({c.strip() for c in channels}) != len(channels):
        problems.append(f"{label}: time and channel columns must all be different")
    capture: Path | None = default_capture
    if record.get("capture") is not None:
        if not _text(record["capture"]):
            problems.append(f"{label}: capture must be a non-empty string")
        else:
            capture = base / record["capture"]
    elif capture is None:
        problems.append(f"{label}: no capture (set device capture, spec capture or --capture)")
    case_id = record.get("case_id")
    if case_id is not None and not _text(case_id):
        problems.append(f"{label}: case_id must be a non-empty string")
    case_column = record.get("case_column")
    if case_column is not None and not _text(case_column):
        problems.append(f"{label}: case_column must be a non-empty string")
    threshold = None
    if record.get("power_threshold_w") is not None:
        threshold = _finite(
            record["power_threshold_w"], f"{label}: power_threshold_w", problems, positive=True
        )
    temperature = None
    if record.get("capture_case_temperature_c") is not None:
        temperature = _finite(
            record["capture_case_temperature_c"], f"{label}: capture_case_temperature_c", problems
        )
    assumptions = record.get("model_assumptions")
    if assumptions is not None and not isinstance(assumptions, dict):
        problems.append(f"{label}: model_assumptions must be an object")
    soa = None
    if record.get("soa") is not None:
        soa = _soa(record["soa"], f"{label}: soa", problems)
    if len(problems) > before or capture is None or device_id is None:
        return None
    return DeviceSpec(
        id=device_id,
        capture=capture,
        drain_voltage_channel=record["drain_voltage_channel"].strip(),
        source_voltage_channel=record["source_voltage_channel"].strip(),
        drain_current_channel=record["drain_current_channel"].strip(),
        time_column=record["time_column"].strip(),
        time_unit=record["time_unit"],
        voltage_unit=record["voltage_unit"],
        current_unit=record["current_unit"],
        current_sign_convention=record["current_sign_convention"],
        case_id=case_id.strip() if case_id is not None else None,
        case_column=case_column.strip() if case_column is not None else None,
        power_threshold_w=threshold,
        capture_case_temperature_c=temperature,
        model_assumptions=assumptions,
        soa=soa,
    )


def load_spec(path: Path, capture_override: Path | None = None) -> tuple[list[DeviceSpec], str]:
    """Read and validate the spec file; returns the devices and the file's sha256."""
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise DeviceStressError(f"cannot read spec {path}: {exc.strerror}") from exc
    try:
        raw = json.loads(data, object_pairs_hook=_no_duplicates)
    except _DuplicateKeyError as exc:
        raise DeviceStressError(f"spec {path} is ambiguous: {exc}") from exc
    except (ValueError, UnicodeDecodeError) as exc:
        raise DeviceStressError(f"spec {path} is not valid JSON: {exc}") from exc
    problems: list[str] = []
    if not _object(raw, _SPEC_FIELDS, "spec", problems):
        raise DeviceStressError("; ".join(problems))
    base = path.parent
    default_capture: Path | None = None
    if capture_override is not None:
        default_capture = capture_override
    elif raw.get("capture") is not None:
        if _text(raw["capture"]):
            default_capture = base / raw["capture"]
        else:
            problems.append("spec: capture must be a non-empty string")
    records = raw.get("devices")
    if not isinstance(records, list) or not records:
        problems.append("spec: devices must be a non-empty array")
        records = []
    ids: set[str] = set()
    devices: list[DeviceSpec] = []
    for index, record in enumerate(records):
        device = _device(record, index, base, default_capture, ids, problems)
        if device is not None:
            devices.append(device)
    if problems:
        raise DeviceStressError("; ".join(problems))
    return devices, hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# Capture loading
# ---------------------------------------------------------------------------


def _load_raw(path: Path) -> _RawCapture:
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise DeviceStressError(f"cannot read capture {path}: {exc.strerror}") from exc
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise DeviceStressError(f"capture {path} is not UTF-8 text: {exc}") from exc
    try:
        rows = [row for row in csv.reader(io.StringIO(text)) if row]
    except csv.Error as exc:
        raise DeviceStressError(f"capture {path} is not a readable CSV: {exc}") from exc
    if not rows:
        raise DeviceStressError(f"capture {path} is empty")
    header = tuple(cell.strip() for cell in rows[0])
    seen: set[str] = set()
    for name in header:
        if not name:
            continue
        if name in seen:
            raise DeviceStressError(f"capture {path}: duplicate column name {name!r}")
        seen.add(name)
    body: list[tuple[str, ...]] = []
    for index, row in enumerate(rows[1:]):
        if len(row) != len(header):
            raise DeviceStressError(
                f"capture {path}: row {index} has {len(row)} values, header has {len(header)}"
            )
        body.append(tuple(row))
    return _RawCapture(path, hashlib.sha256(data).hexdigest(), header, tuple(body))


def _column(raw: _RawCapture, device: str, name: str) -> list[float]:
    """One mapped column as finite floats; unmapped columns are never parsed."""
    if name not in raw.header:
        raise DeviceStressError(
            f"device {device!r}: column {name!r} not found in capture {raw.path}"
        )
    position = raw.header.index(name)
    values: list[float] = []
    for index, row in enumerate(raw.rows):
        cell = row[position].strip()
        try:
            number = float(cell)
        except ValueError:
            raise DeviceStressError(
                f"capture {raw.path}: row {index}, {name!r}: non-numeric value {cell!r}"
            ) from None
        if not math.isfinite(number):
            raise DeviceStressError(
                f"capture {raw.path}: row {index}, {name!r}: non-finite value {cell!r}"
            )
        values.append(number)
    return values


def _case(raw: _RawCapture, device: DeviceSpec) -> tuple[str, str | None]:
    """Resolve the run id: the declared one and/or a single-valued case column."""
    column = device.case_column
    if column is not None and column not in raw.header:
        raise DeviceStressError(
            f"device {device.id!r}: case column {column!r} not found in capture {raw.path}"
        )
    if column is None:
        column = next((c for c in DEFAULT_CASE_COLUMNS if c in raw.header), None)
    observed: str | None = None
    if column is not None:
        position = raw.header.index(column)
        values = {row[position].strip() for row in raw.rows}
        if len(values) != 1 or "" in values:
            raise DeviceStressError(
                f"device {device.id!r}: case column {column!r} in {raw.path} is not "
                f"single-valued (mixed runs: {', '.join(repr(v) for v in sorted(values))})"
            )
        observed = next(iter(values))
    if device.case_id is not None and observed is not None and device.case_id != observed:
        raise DeviceStressError(
            f"device {device.id!r}: declared case_id {device.case_id!r} does not match "
            f"capture case column {column!r} value {observed!r}"
        )
    case_id = device.case_id if device.case_id is not None else observed
    if case_id is None:
        raise DeviceStressError(
            f"device {device.id!r}: no case_id (declare one or provide a "
            f"{'/'.join(DEFAULT_CASE_COLUMNS)} column in the capture)"
        )
    return case_id, column


# ---------------------------------------------------------------------------
# Analysis
# ---------------------------------------------------------------------------


def _runs(flags: list[bool]) -> list[tuple[int, int]]:
    """Inclusive ``(first, last)`` index pairs of contiguous true runs."""
    runs: list[tuple[int, int]] = []
    start: int | None = None
    for index, flag in enumerate(flags):
        if flag and start is None:
            start = index
        elif not flag and start is not None:
            runs.append((start, index - 1))
            start = None
    if start is not None:
        runs.append((start, len(flags) - 1))
    return runs


def _trapezoid(t: list[float], y: list[float]) -> float:
    return math.fsum(0.5 * (y[i] + y[i + 1]) * (t[i + 1] - t[i]) for i in range(len(t) - 1))


def _peak(values: list[float], rows: list[int]) -> tuple[int, int] | None:
    """First row attaining the maximum of ``values`` over ``rows`` and its tie count."""
    best: int | None = None
    ties = 0
    for i in rows:
        if best is None or values[i] > values[best]:
            best, ties = i, 1
        elif values[i] == values[best]:
            ties += 1
    return None if best is None else (best, ties)


def _span(
    first: int, last: int, t: list[float], values: list[float], peak_key: str
) -> dict[str, Any]:
    peak_row = _peak(values, list(range(first, last + 1)))
    assert peak_row is not None
    return {
        "start_row": first,
        "end_row": last,
        "start_time_s": t[first],
        "end_time_s": t[last],
        "duration_s": t[last] - t[first],
        "sample_count": last - first + 1,
        peak_key: values[peak_row[0]],
        "peak_row": peak_row[0],
        "prev_time_s": t[first - 1] if first > 0 else None,
        "next_time_s": t[last + 1] if last + 1 < len(t) else None,
    }


def _analyze(device: DeviceSpec, raw: _RawCapture) -> dict[str, Any]:
    case_id, case_column = _case(raw, device)
    t_raw = _column(raw, device.id, device.time_column)
    vd_raw = _column(raw, device.id, device.drain_voltage_channel)
    vs_raw = _column(raw, device.id, device.source_voltage_channel)
    id_raw = _column(raw, device.id, device.drain_current_channel)
    n = len(t_raw)
    if n < 2:
        raise DeviceStressError(
            f"device {device.id!r}: capture {raw.path} needs at least 2 samples"
        )
    t_scale = TIME_UNITS[device.time_unit]
    v_scale = VOLTAGE_UNITS[device.voltage_unit]
    i_scale = CURRENT_UNITS[device.current_unit] * SIGN_CONVENTIONS[device.current_sign_convention]
    t = [x * t_scale for x in t_raw]
    for i in range(1, n):
        if not t[i] > t[i - 1]:
            raise DeviceStressError(
                f"device {device.id!r}: time column {device.time_column!r} in {raw.path} is not "
                f"strictly increasing at row {i}"
            )
    vd = [x * v_scale for x in vd_raw]
    vs = [x * v_scale for x in vs_raw]
    vds = [vd[i] - vs[i] for i in range(n)]
    idr = [x * i_scale for x in id_raw]
    power = [vds[i] * idr[i] for i in range(n)]

    forward = [vds[i] > 0 and idr[i] > 0 for i in range(n)]
    reverse = [vds[i] < 0 and idr[i] < 0 for i in range(n)]
    negative = [power[i] < 0 for i in range(n)]
    forward_rows = [i for i in range(n) if forward[i]]
    reverse_rows = [i for i in range(n) if reverse[i]]

    def row(i: int, **extra: Any) -> dict[str, Any]:
        return {
            "row_index": i,
            "time_s": t[i],
            "vds_v": vds[i],
            "id_a": idr[i],
            "power_w": power[i],
            **extra,
        }

    def sample(i: int, ties: int) -> dict[str, Any]:
        return {
            "row_index": i,
            "time_s": t[i],
            "vds_v": vds[i],
            "id_a": idr[i],
            "vd_v": vd[i],
            "vs_v": vs[i],
            "id_raw": id_raw[i],
            "power_w": power[i],
            "tie_count": ties,
            "case_id": case_id,
            "capture": str(raw.path),
        }

    peak_f = _peak(power, forward_rows)
    peak_r = _peak(power, reverse_rows)

    def category(flags: list[bool]) -> float:
        return _trapezoid(t, [power[i] if flags[i] else 0.0 for i in range(n)])

    forward_energy = category(forward)
    reverse_energy = category(reverse)
    negative_energy = category(negative)
    steps = [t[i + 1] - t[i] for i in range(n - 1)]
    coverage = {
        "sample_count": n,
        "first_time_s": t[0],
        "last_time_s": t[-1],
        "duration_s": t[-1] - t[0],
        "min_step_s": min(steps),
        "max_step_s": max(steps),
        "median_step_s": statistics.median(steps),
    }

    fwd_power = [power[i] if forward[i] else 0.0 for i in range(n)]
    threshold_spans: list[dict[str, Any]] | None = None
    above_count = 0
    if device.power_threshold_w is not None:
        limit = device.power_threshold_w
        above = [forward[i] and power[i] >= limit for i in range(n)]
        above_count = sum(above)
        threshold_spans = [_span(a, b, t, fwd_power, "peak_power_w") for a, b in _runs(above)]
    power_threshold = None
    if threshold_spans is not None:
        power_threshold = {
            "power_threshold_w": device.power_threshold_w,
            "above_threshold_sample_count": above_count,
            "total_span_duration_s": math.fsum(s["duration_s"] for s in threshold_spans),
            "spans": threshold_spans,
        }

    gaps: list[dict[str, str]] = []
    soa_record = None
    if device.soa is not None:
        soa_record = _soa_report(
            device, t, vds, idr, power, forward, row, coverage, threshold_spans, gaps
        )

    return {
        "id": device.id,
        "case_id": case_id,
        "case_column": case_column,
        "capture": {
            "path": str(raw.path),
            "sha256": raw.sha256,
            "rows": len(raw.rows),
            "columns": list(raw.header),
        },
        "channels": {
            "drain_voltage": device.drain_voltage_channel,
            "source_voltage": device.source_voltage_channel,
            "drain_current": device.drain_current_channel,
            "time": device.time_column,
        },
        "declared_units": {
            "time": device.time_unit,
            "voltage": device.voltage_unit,
            "current": device.current_unit,
        },
        "current_sign_convention": device.current_sign_convention,
        "capture_case_temperature_c": device.capture_case_temperature_c,
        "coverage": coverage,
        "forward_quadrant_sample_count": len(forward_rows),
        "peak_forward_power": None if peak_f is None else sample(*peak_f),
        "reverse_conduction": {
            "sample_count": len(reverse_rows),
            "peak_power": None if peak_r is None else sample(*peak_r),
            "energy_j": reverse_energy,
        },
        "terminal_energy": {
            "forward_terminal_energy_j": forward_energy,
            "reverse_conduction_energy_j": reverse_energy,
            "negative_terminal_energy_j": negative_energy,
            "net_terminal_energy_j": forward_energy + reverse_energy + negative_energy,
        },
        "power_threshold": power_threshold,
        "soa": soa_record,
        "model_assumptions": device.model_assumptions,
        "information_gaps": gaps,
    }


def _soa_report(
    device: DeviceSpec,
    t: list[float],
    vds: list[float],
    idr: list[float],
    power: list[float],
    forward: list[bool],
    row: Callable[..., dict[str, Any]],
    coverage: dict[str, Any],
    threshold_spans: list[dict[str, Any]] | None,
    gaps: list[dict[str, str]],
) -> dict[str, Any]:
    soa = device.soa
    assert soa is not None
    n = len(t)
    ratio = [0.0] * n
    limit = [0.0] * n
    in_domain: list[int] = []
    below: list[int] = []
    above: list[int] = []
    for i in range(n):
        if not forward[i]:
            continue
        if vds[i] < soa.v_min:
            below.append(i)
        elif vds[i] > soa.v_max:
            above.append(i)
        else:
            limit[i] = soa.limit_a(vds[i])
            ratio[i] = idr[i] / limit[i]
            in_domain.append(i)
    exceeded = [i for i in in_domain if idr[i] > limit[i]]
    exceeded_flags = [False] * n
    for i in exceeded:
        exceeded_flags[i] = True

    def soa_row(i: int) -> dict[str, Any]:
        return row(i, soa_id_limit_a=limit[i], ratio=ratio[i])

    max_ratio = _peak(ratio, in_domain)
    worst = _peak(ratio, exceeded)
    peak_power = _peak(power, exceeded)
    spans = [_span(a, b, t, ratio, "peak_ratio") for a, b in _runs(exceeded_flags)]
    for span in spans:
        span["peak_power_w"] = max(power[i] for i in range(span["start_row"], span["end_row"] + 1))

    over_v = [i for i in range(n) if vds[i] > soa.vds_max_v]
    over_v_peak = _peak(vds, over_v)

    below_peak = _peak(power, below)
    above_peak = _peak(power, above)

    # Information gaps: conditions the spec and capture cannot establish.
    if soa.case_temperature_c is None:
        gaps.append(
            {
                "code": GAP_SOA_TEMPERATURE,
                "message": "soa.case_temperature_c is not declared; the curve's case "
                "temperature cannot be established",
            }
        )
    if device.capture_case_temperature_c is None:
        gaps.append(
            {
                "code": GAP_CAPTURE_TEMPERATURE,
                "message": "capture_case_temperature_c is not declared; the device's case "
                "temperature during the capture cannot be established",
            }
        )
    if (
        soa.case_temperature_c is not None
        and device.capture_case_temperature_c is not None
        and device.capture_case_temperature_c > soa.case_temperature_c
    ):
        gaps.append(
            {
                "code": GAP_CAPTURE_HOTTER,
                "message": f"capture case temperature {device.capture_case_temperature_c:g} C "
                f"exceeds the SOA curve's {soa.case_temperature_c:g} C; the curve does not "
                "apply without derating",
            }
        )
    if soa.pulse_duration_s is None:
        gaps.append(
            {
                "code": GAP_SOA_PULSE,
                "message": "soa.pulse_duration_s is not declared; the curve's pulse "
                "duration cannot be established",
            }
        )
    else:
        longest = max(
            [s["duration_s"] for s in spans] + [s["duration_s"] for s in (threshold_spans or [])],
            default=0.0,
        )
        if longest > soa.pulse_duration_s:
            gaps.append(
                {
                    "code": GAP_SPAN_LONGER,
                    "message": f"an observed excursion lasts {longest:g} s, longer than the "
                    f"SOA pulse duration {soa.pulse_duration_s:g} s",
                }
            )
        if coverage["max_step_s"] > soa.pulse_duration_s:
            gaps.append(
                {
                    "code": GAP_COARSE_SAMPLING,
                    "message": f"largest sample step {coverage['max_step_s']:g} s exceeds the "
                    f"SOA pulse duration {soa.pulse_duration_s:g} s; a pulse can fall "
                    "between samples",
                }
            )
    if len(spans) > 1 or len(threshold_spans or []) > 1:
        gaps.append(
            {
                "code": GAP_MULTIPLE_EXCURSIONS,
                "message": "the capture holds several distinct excursions; a single-pulse "
                "curve does not bound repeated pulses",
            }
        )

    if exceeded or over_v:
        status = STATUS_EXCEEDS
    elif below or above:
        status = STATUS_UNDEFINED
    elif gaps:
        status = STATUS_WITHIN_UNQUALIFIED
    else:
        status = STATUS_WITHIN

    return {
        "status": status,
        "points": [{"vds_v": v, "id_a": i} for v, i in soa.points],
        "vds_max_v": soa.vds_max_v,
        "case_temperature_c": soa.case_temperature_c,
        "pulse_duration_s": soa.pulse_duration_s,
        "domain_v": {"min": soa.v_min, "max": soa.v_max},
        "in_domain_sample_count": len(in_domain),
        "max_ratio_witness": None if max_ratio is None else soa_row(max_ratio[0]),
        "exceeded_sample_count": len(exceeded),
        "exceedance_spans": spans,
        "worst_exceedance_witness": None if worst is None else soa_row(worst[0]),
        "peak_power_exceedance_witness": None if peak_power is None else soa_row(peak_power[0]),
        "vds_max_exceedance": {
            "exceeded_sample_count": len(over_v),
            "witness": None if over_v_peak is None else row(over_v_peak[0]),
        },
        "undefined_domain": {
            "below_min_count": len(below),
            "above_max_count": len(above),
            "below_min_witness": None if below_peak is None else row(below_peak[0]),
            "above_max_witness": None if above_peak is None else row(above_peak[0]),
        },
    }


def build_device_stress_report(
    spec_path: Path, capture_override: Path | None = None
) -> dict[str, Any]:
    """Build the per-device report; raises :class:`DeviceStressError` on any refusal."""
    devices, spec_sha = load_spec(spec_path, capture_override)
    cache: dict[Path, _RawCapture] = {}
    current_owner: dict[tuple[Path, str], str] = {}
    records: list[dict[str, Any]] = []
    for device in devices:
        key = device.capture.resolve()
        owner = current_owner.setdefault((key, device.drain_current_channel), device.id)
        if owner != device.id:
            raise DeviceStressError(
                f"devices {owner!r} and {device.id!r} share drain_current_channel "
                f"{device.drain_current_channel!r} on capture {device.capture}"
            )
        if key not in cache:
            cache[key] = _load_raw(device.capture)
        records.append(_analyze(device, cache[key]))
    soa_records = [r["soa"] for r in records if r["soa"] is not None]
    return {
        "command": COMMAND,
        "schema_version": SCHEMA_VERSION,
        "units": {"time": "s", "voltage": "V", "current": "A", "power": "W", "energy": "J"},
        "conventions": dict(CONVENTIONS),
        "inputs": {
            "spec": {"path": str(spec_path), "sha256": spec_sha},
            "capture_override": None if capture_override is None else str(capture_override),
        },
        "devices": records,
        "summary": {
            "devices": len(records),
            "devices_with_information_gaps": sum(1 for r in records if r["information_gaps"]),
            "devices_exceeding_soa": sum(1 for s in soa_records if s["status"] == STATUS_EXCEEDS),
        },
        "success": True,
    }
