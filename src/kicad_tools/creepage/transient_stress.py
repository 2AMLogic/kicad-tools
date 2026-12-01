"""Time-aligned pair voltage stress from a transient capture (#11273).

The per-net ``{min, max}`` voltage maps that ``kct creepage`` / ``kct audit``
consume (#4411, merged into an envelope by ``kct voltage-map-merge``, #9582)
bound every net pair by independent interval differencing,
``max(|max(a) - min(b)|, |max(b) - min(a)|)``.  That bound is conservative by
construction -- it assumes every net hits its extreme at the same instant --
so nets that move together (common mode) are overstated: in the issue's 120 V
supercapacitor bank the two connector pins' independent ranges allow 578.71 V
while the largest simultaneous differential is 120.03 V.

This module derives the *simultaneous* figure from a time-aligned capture
(CSV: one row per sample, one column per channel, a shared time column in
seconds, values in volts relative to one common reference) and reports, per
net pair, the largest |V(a) - V(b)| over the rows with the actual **witness**
row, beside the range bound -- so a reviewer can see when the pair really
reached its stress and tell common-mode movement from a differential
excursion.  Several captures may be given when the channels live in separate
files; they must carry the same sample set (no resampling: the witness is an
actual row of every capture it cites).

The report is descriptive only.  The caller labels the capture class
(:data:`CAPTURE_CLASSES`) and the report records it -- no insulation or
creepage rule is applied, that needs separate design inputs.  The
``--voltage-map`` workflow is untouched.

Refusals (:exc:`TransientStressError`) -- nothing is derived from a capture
that is not one time-aligned event:

* a mapped channel missing from every capture, or present in more than one;
* a net mapped from two channels;
* mixed runs: more than one distinct value in the run/case id column, or
  case ids that disagree between captures;
* differing sample sets between captures;
* non-numeric or non-finite (NaN/inf) samples in the time column or a
  mapped channel (unmapped columns are ignored);
* non-monotonic or duplicate time values (strictly increasing is required);
* fewer than two samples;
* a missing reference, or a ``reference`` name that is neither a capture
  column nor a mapped net.
"""

from __future__ import annotations

import csv
import hashlib
import math
from collections import Counter
from dataclasses import dataclass
from itertools import combinations
from pathlib import Path
from typing import Any

from .engine import _norm_net_key

#: Caller-supplied classification of the capture; recorded only.
CAPTURE_CLASSES: tuple[str, ...] = ("fault", "switching_transient", "working_voltage")

DEFAULT_TIME_COLUMN = "time_s"

#: Column names (case-insensitive) taken as the run/case id when no explicit
#: case column is given; scanned across every capture's header in capture order.
DEFAULT_CASE_COLUMNS: tuple[str, ...] = ("run", "case", "case_id", "run_id")

SCHEMA_VERSION = 1

TIE_RULE = (
    "the witness is the first row (lowest row_index) attaining max_abs_dv; "
    "later rows with an equal |dV| are not reported (tie_count counts them)"
)
ROW_INDEX_RULE = "0-based index of the sample in the capture; the header row is excluded"
DV_SIGN_RULE = "dv_signed = value(nets[0]) - value(nets[1]) at the witness row"


class TransientStressError(ValueError):
    """The capture, mapping or reference is not one time-aligned event."""


@dataclass
class Capture:
    """One CSV capture: its header, time column, case id and mapped channels.

    ``values`` holds only the mapped channels present in this file, each a
    per-sample list parallel to ``times``.
    """

    path: Path
    sha256: str
    columns: list[str]
    times: list[float]
    case_id: str | None
    values: dict[str, list[float]]


@dataclass
class AlignedCapture:
    """Mapped channels from one or more captures, all on the first's time column."""

    times: list[float]
    values: dict[str, list[float]]
    source: dict[str, Path]
    case_id: str | None


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                digest.update(chunk)
    except OSError as e:
        raise TransientStressError(f"cannot read capture {path}: {e}") from e
    return digest.hexdigest()


def _read_header(path: Path) -> list[str]:
    try:
        with path.open(newline="", encoding="utf-8-sig") as fh:
            header = next(csv.reader(fh), None)
    except (OSError, csv.Error) as e:
        raise TransientStressError(f"cannot read capture {path}: {e}") from e
    if not header or not any(cell.strip() for cell in header):
        raise TransientStressError(f"capture {path} has no header row")
    names = [cell.strip() for cell in header]
    dupes = sorted(name for name, count in Counter(names).items() if count > 1)
    if dupes:
        raise TransientStressError(f"capture {path} has duplicate column(s): {', '.join(dupes)}")
    return names


def _data_rows(path: Path, header: list[str]):
    """Yield ``(row_index, cells)`` for every non-blank data row."""
    width = len(header)
    row_index = 0
    try:
        with path.open(newline="", encoding="utf-8-sig") as fh:
            reader = csv.reader(fh)
            next(reader, None)
            for cells in reader:
                if not cells or (len(cells) == 1 and not cells[0].strip()):
                    continue
                if len(cells) != width:
                    raise TransientStressError(
                        f"capture {path} row {row_index} has {len(cells)} field(s), "
                        f"header has {width}"
                    )
                yield row_index, cells
                row_index += 1
    except (OSError, csv.Error) as e:
        raise TransientStressError(f"cannot read capture {path}: {e}") from e


def _number(text: str, *, path: Path, row_index: int, column: str) -> float:
    try:
        value = float(text.strip())
    except ValueError:
        raise TransientStressError(
            f"capture {path} row {row_index}: column '{column}' is not numeric: {text!r}"
        ) from None
    if not math.isfinite(value):
        raise TransientStressError(
            f"capture {path} row {row_index}: column '{column}' is not finite: {text!r}"
        )
    return value


def read_capture(
    path: Path | str,
    *,
    time_column: str,
    channels: list[str],
    case_column: str | None = None,
) -> Capture:
    """Read one CSV capture and validate it as a single run.

    ``channels`` are the mapped channel names; only those present in the file
    are parsed (missing ones are reported by :func:`align_captures`, which
    knows every capture).
    """
    path = Path(path)
    header = _read_header(path)
    missing = [c for c in (time_column, case_column) if c is not None and c not in header]
    if missing:
        raise TransientStressError(
            f"capture {path} is missing column(s): {', '.join(repr(c) for c in missing)} "
            f"(has: {', '.join(header)})"
        )
    present = [c for c in channels if c in header]
    index = {
        name: header.index(name)
        for name in (time_column, case_column, *present)
        if name is not None
    }
    times: list[float] = []
    values: dict[str, list[float]] = {c: [] for c in present}
    case_values: set[str] = set()
    for row_index, cells in _data_rows(path, header):
        t = _number(cells[index[time_column]], path=path, row_index=row_index, column=time_column)
        if times and t <= times[-1]:
            kind = "duplicate" if t == times[-1] else "non-monotonic"
            raise TransientStressError(
                f"capture {path} row {row_index}: {kind} time in column '{time_column}' "
                f"({t!r} after {times[-1]!r}); the time column must be strictly increasing"
            )
        times.append(t)
        for c in present:
            values[c].append(_number(cells[index[c]], path=path, row_index=row_index, column=c))
        if case_column is not None:
            case_values.add(cells[index[case_column]].strip())
    if len(times) < 2:
        raise TransientStressError(f"capture {path} has fewer than 2 samples (got {len(times)})")
    if len(case_values) > 1:
        listed = ", ".join(repr(v) for v in sorted(case_values))
        raise TransientStressError(
            f"capture {path} mixes runs: column '{case_column}' has "
            f"{len(case_values)} distinct values ({listed}); give one capture per run"
        )
    return Capture(
        path=path,
        sha256=_sha256(path),
        columns=header,
        times=times,
        case_id=next(iter(case_values)) if case_values else None,
        values=values,
    )


def align_captures(captures: list[Capture], mapping: dict[str, str]) -> AlignedCapture:
    """Join captures on their shared time column and assign each channel its file."""
    if not captures:
        raise TransientStressError("no captures given")
    first = captures[0]
    for cap in captures[1:]:
        if len(cap.times) != len(first.times):
            raise TransientStressError(
                f"captures have differing sample sets: {first.path} has "
                f"{len(first.times)} samples, {cap.path} has {len(cap.times)} samples"
            )
        for i, (ta, tb) in enumerate(zip(first.times, cap.times, strict=True)):
            if ta != tb:
                raise TransientStressError(
                    f"captures have differing sample sets: {first.path} row {i} is at "
                    f"t={ta!r} s but {cap.path} row {i} is at t={tb!r} s "
                    "(captures are not resampled)"
                )
    case_ids = {cap.case_id for cap in captures}
    if len(case_ids) > 1:
        listed = ", ".join(f"{cap.path}: {cap.case_id!r}" for cap in captures)
        raise TransientStressError(f"captures mix runs, case ids disagree ({listed})")
    values: dict[str, list[float]] = {}
    source: dict[str, Path] = {}
    for channel in mapping:
        owners = [cap for cap in captures if channel in cap.values]
        if not owners:
            raise TransientStressError(
                f"mapped channel '{channel}' (net '{mapping[channel]}') is missing from "
                f"every capture (columns of {first.path}: {', '.join(first.columns)})"
            )
        if len(owners) > 1:
            listed = ", ".join(str(cap.path) for cap in owners)
            raise TransientStressError(
                f"mapped channel '{channel}' is present in more than one capture ({listed}); "
                "each channel must come from exactly one capture"
            )
        values[channel] = owners[0].values[channel]
        source[channel] = owners[0].path
    return AlignedCapture(
        times=list(first.times), values=values, source=source, case_id=first.case_id
    )


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def _validate_mapping(mapping: dict[str, str]) -> dict[str, str]:
    if not mapping:
        raise TransientStressError("no channel->net mapping given")
    cleaned: dict[str, str] = {}
    for channel, net in mapping.items():
        channel, net = channel.strip(), net.strip()
        if not channel:
            raise TransientStressError("empty channel name in the mapping")
        if not net:
            raise TransientStressError(f"channel '{channel}' maps to an empty net name")
        cleaned[channel] = net
    by_net: dict[str, str] = {}
    for channel, net in cleaned.items():
        key = _norm_net_key(net)
        if key in by_net:
            raise TransientStressError(
                f"net '{net}' is mapped from two channels: '{by_net[key]}' and '{channel}'"
            )
        by_net[key] = channel
    return cleaned


def _detect_case_column(header: list[str], exclude: set[str]) -> str | None:
    known = {name.lower() for name in DEFAULT_CASE_COLUMNS}
    for name in header:
        if name.lower() in known and name not in exclude:
            return name
    return None


def _resolve_pairs(
    mapping: dict[str, str], requested: list[str] | None
) -> list[tuple[str, str, str, str]]:
    """Return ``(net_a, net_b, channel_a, channel_b)`` in report order."""
    by_net = {_norm_net_key(net): (net, channel) for channel, net in mapping.items()}
    if not requested:
        return [
            (by_net[a][0], by_net[b][0], by_net[a][1], by_net[b][1])
            for a, b in combinations(sorted(by_net), 2)
        ]
    out: list[tuple[str, str, str, str]] = []
    seen: set[tuple[str, str]] = set()
    for spec in requested:
        parts = [part.strip() for part in spec.split(",")]
        if len(parts) != 2 or not all(parts):
            raise TransientStressError(f"--pair expects NET_A,NET_B (got {spec!r})")
        keys = [_norm_net_key(part) for part in parts]
        for part, key in zip(parts, keys, strict=True):
            if key not in by_net:
                raise TransientStressError(
                    f"--pair names unmapped net '{part}' (mapped: {', '.join(sorted(by_net))})"
                )
        if keys[0] == keys[1]:
            raise TransientStressError(f"--pair names the same net twice: {spec!r}")
        lo, hi = sorted(keys)
        unordered = (lo, hi)
        if unordered in seen:
            continue
        seen.add(unordered)
        out.append((by_net[keys[0]][0], by_net[keys[1]][0], by_net[keys[0]][1], by_net[keys[1]][1]))
    return out


def _resolve_reference(
    reference: str | None,
    reference_note: str | None,
    *,
    columns: set[str],
    mapping: dict[str, str],
) -> dict[str, str | None]:
    if reference is None:
        if reference_note is None:
            raise TransientStressError(
                "exactly one reference is required: --reference NAME (a capture column or "
                "a mapped net) or --reference-note TEXT"
            )
        return {"kind": "note", "name": None, "note": reference_note}
    if reference_note is not None:
        raise TransientStressError(
            "exactly one reference is required: --reference NAME or --reference-note TEXT, not both"
        )
    name = reference.strip()
    if name in columns:
        return {"kind": "channel", "name": name, "note": None}
    if _norm_net_key(name) in {_norm_net_key(net) for net in mapping.values()}:
        return {"kind": "net", "name": name, "note": None}
    raise TransientStressError(
        f"unknown reference '{name}': not a capture column "
        f"({', '.join(sorted(columns))}) or a mapped net ({', '.join(sorted(mapping.values()))})"
    )


# ---------------------------------------------------------------------------
# Pair scan
# ---------------------------------------------------------------------------


def pair_stress(times: list[float], va: list[float], vb: list[float]) -> dict[str, Any]:
    """Largest |a - b| over aligned samples, with its witness row.

    Ties keep the first row attaining the maximum; ``tie_count`` is the
    number of rows that attain it.
    """
    best_abs = -1.0
    best_dv = 0.0
    best_row = -1
    ties = 0
    for i, (a, b) in enumerate(zip(va, vb, strict=True)):
        dv = a - b
        if dv == 0:
            dv = 0.0  # normalise -0.0
        ad = abs(dv)
        if ad > best_abs:
            best_abs, best_dv, best_row, ties = ad, dv, i, 1
        elif ad == best_abs:
            ties += 1
    return {
        "max_abs_dv": best_abs,
        "dv_signed": best_dv,
        "row_index": best_row,
        "tie_count": ties,
    }


def _range(values: list[float]) -> dict[str, float | int]:
    lo = hi = values[0]
    lo_row = hi_row = 0
    for i, v in enumerate(values[1:], 1):
        if v < lo:
            lo, lo_row = v, i
        if v > hi:
            hi, hi_row = v, i
    return {"min": lo, "min_row_index": lo_row, "max": hi, "max_row_index": hi_row}


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------


def build_pair_stress_report(
    captures: list[Path | str],
    mapping: dict[str, str],
    *,
    capture_class: str,
    reference: str | None = None,
    reference_note: str | None = None,
    time_column: str = DEFAULT_TIME_COLUMN,
    case_column: str | None = None,
    pairs: list[str] | None = None,
) -> dict[str, Any]:
    """Build the ``kct transient-pair-stress`` document.

    Args:
        captures: one or more CSV captures sharing ``time_column`` (seconds).
            Every capture must carry the time column and the case column; a
            mapped channel must appear in exactly one of them.
        mapping: ``{channel: net}`` -- capture column -> KiCad net name.
        capture_class: one of :data:`CAPTURE_CLASSES`; recorded only.
        reference: the common reference as a capture column or mapped net name.
        reference_note: the common reference as a free-form label, when it is
            neither.  Exactly one of the two spellings is required.
        time_column: the shared time column (seconds).
        case_column: the run/case id column.  ``None`` takes the first column
            named ``run`` / ``case`` / ``case_id`` / ``run_id`` across the
            captures' headers (in capture order), when one exists; every
            capture must then carry it.
        pairs: restrict to these ``"NET_A,NET_B"`` specs; ``None`` reports every
            pair of mapped nets in sorted net order.

    Raises:
        TransientStressError: on any of the refusals listed in the module
            docstring.
    """
    if capture_class not in CAPTURE_CLASSES:
        raise TransientStressError(
            f"unknown capture class {capture_class!r}; expected one of: "
            f"{', '.join(CAPTURE_CLASSES)}"
        )
    mapping = _validate_mapping(mapping)
    channels = list(mapping)
    if time_column in channels:
        raise TransientStressError(
            f"time column '{time_column}' is also a mapped channel; map it to a net "
            "only if it holds samples"
        )
    if not captures:
        raise TransientStressError("no captures given")
    paths = [Path(p) for p in captures]
    for path in paths:
        if not path.is_file():
            raise TransientStressError(f"capture not found: {path}")

    resolved_case = case_column
    if resolved_case is None:
        header = [column for path in paths for column in _read_header(path)]
        resolved_case = _detect_case_column(header, exclude={time_column, *channels})
    if resolved_case == time_column:
        raise TransientStressError(f"case column '{resolved_case}' is the time column")
    if resolved_case in channels:
        raise TransientStressError(
            f"case column '{resolved_case}' is also a mapped channel; name the run/case "
            "id column explicitly with --case-column"
        )

    read = [
        read_capture(path, time_column=time_column, channels=channels, case_column=resolved_case)
        for path in paths
    ]
    aligned = align_captures(read, mapping)
    ref = _resolve_reference(
        reference,
        reference_note,
        columns={c for cap in read for c in cap.columns},
        mapping=mapping,
    )

    times = aligned.times
    steps = [t2 - t1 for t1, t2 in zip(times, times[1:], strict=False)]
    ranges = {channel: _range(values) for channel, values in aligned.values.items()}
    pair_docs = []
    for net_a, net_b, ch_a, ch_b in _resolve_pairs(mapping, pairs):
        scan = pair_stress(times, aligned.values[ch_a], aligned.values[ch_b])
        ra, rb = ranges[ch_a], ranges[ch_b]
        a_minus = ra["max"] - rb["min"]
        b_minus = rb["max"] - ra["min"]
        bound = max(abs(a_minus), abs(b_minus))
        row = scan["row_index"]
        pair_docs.append(
            {
                "nets": [net_a, net_b],
                "channels": [ch_a, ch_b],
                "max_abs_dv": scan["max_abs_dv"],
                "witness": {
                    "row_index": row,
                    "time_s": times[row],
                    "dv_signed": scan["dv_signed"],
                    "tie_count": scan["tie_count"],
                    "case_id": aligned.case_id,
                    "nodes": {
                        net_a: {
                            "channel": ch_a,
                            "value": aligned.values[ch_a][row],
                            "capture": str(aligned.source[ch_a]),
                        },
                        net_b: {
                            "channel": ch_b,
                            "value": aligned.values[ch_b][row],
                            "capture": str(aligned.source[ch_b]),
                        },
                    },
                },
                "range_bound": {
                    "a_min": ra["min"],
                    "a_max": ra["max"],
                    "b_min": rb["min"],
                    "b_max": rb["max"],
                    "max_a_minus_min_b": a_minus,
                    "max_b_minus_min_a": b_minus,
                    "max_abs_dv": bound,
                },
                "range_bound_excess": max(0.0, bound - scan["max_abs_dv"]),
                "ranges": {net_a: ra, net_b: rb},
            }
        )

    return {
        "command": "transient-pair-stress",
        "schema_version": SCHEMA_VERSION,
        "success": True,
        "capture_class": capture_class,
        "insulation_rule_applied": False,
        "units": {"voltage": "V", "time": "s"},
        "coverage": {
            "sample_count": len(times),
            "first_time_s": times[0],
            "last_time_s": times[-1],
            "duration_s": times[-1] - times[0],
            "min_step_s": min(steps),
            "max_step_s": max(steps),
        },
        "conventions": {
            "row_index": ROW_INDEX_RULE,
            "tie_rule": TIE_RULE,
            "dv_sign": DV_SIGN_RULE,
        },
        "inputs": {
            "captures": [
                {
                    "path": str(cap.path),
                    "sha256": cap.sha256,
                    "columns": cap.columns,
                    "channels_used": [c for c in channels if c in cap.values],
                    "rows": len(cap.times),
                    "case_id": cap.case_id,
                }
                for cap in read
            ],
            "mapping": mapping,
            "time_column": time_column,
            "case_column": resolved_case,
            "reference": ref,
        },
        "pairs": pair_docs,
    }
