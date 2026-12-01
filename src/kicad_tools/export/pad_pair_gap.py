"""Named THT-to-SMD pad pair gaps measured on the shipped Gerbers (Issue #11280).

The board-wide ``tht_smd_spacing`` rule reports only the pairs *below* the
profile's warning band and measures the board file, so once a layout clears the
band the pairs disappear from the report and there is no kct-side way to
confirm the copper the package will ship. The opt-in ``pad_pair_gap`` result
answers that for *named* physical lands: ``kct export --pad-pair
REF.PIN:REF.PIN[:MIN_MM]`` (repeatable) measures each requested pair on the
Gerber archive of the package and appends one
:class:`~kicad_tools.export.preflight.PreflightResult`, passing pairs
included. A standard export does not run it and its output is unchanged.

Selection
    A land is selected strictly by its X2 ``%TO.P`` reference and pin, read
    with :func:`~kicad_tools.validate.gerber_geometry.parse_gerber_geometry`
    (``with_features=True``) from the face's copper member. Two earth pins of
    one connector on the same net are independently selectable: the second is
    never substituted for the one asked for, and nothing is matched by net. A
    land that matches more than one plotted object on a face is never guessed
    at: that pair is ``unmeasured`` with a reason naming the requested pair,
    the side and ``ambiguous:<n>``, and coverage is ``incomplete``. A
    through-hole land is plotted on every copper face, so a pair is measured
    on each face that plots both lands; a face that plots only one of them is
    where the pair does not meet, not a finding. A land absent from every face
    is ``unmeasured`` with ``not_found``.

Limit
    ``MIN_MM`` of the request, or the active manufacturer profile's
    ``tht_smd_warning_mm`` -- the band the board-wide rule grades against,
    read from the rules the board's layer count, copper weight and recognised
    construction select -- or, where the profile sets none, the rule's
    calibrated default. Every pair records its limit and what supplied it.
    ``margin_mm`` is ``distance_mm - limit_mm``: a pair fails when its margin
    is negative. A margin within a nanometre of zero is at the limit, the
    reading ``tht_smd_spacing`` gives exactly 3.05 mm; a Gerber coordinate is
    quantised at a micrometre and a curve approximated to a nanometre, so that
    is float noise, not copper.

Record
    ``PreflightResult.data`` is the versioned dictionary below, serialized
    as-is by ``kct export --format json`` and by ``manifest.json``::

        {
          "schema_version": 1,
          "archive": "gerbers/gerbers.zip",
          "archive_sha256": "...",
          "coordinate_frame": "sheet-absolute, y down, mm",
          "plot_origin_mm": [100.0, 50.0],
          "default_limit_mm": 3.05,
          "default_limit_source": "jlcpcb profile tht_smd_warning_mm",
          "rule": "...", "scope": "...", "selection": "...",
          "pairs": [
            {"request": "J2.1:R53.2",
             "a": {"component": "J2", "pad": "1"}, "b": {"component": "R53", "pad": "2"},
             "limit_mm": 3.05, "limit_source": "jlcpcb profile tht_smd_warning_mm",
             "status": "pass", "reason": null,
             "measurements": [
               {"face": "F", "layer": "F.Cu", "member": "board-F_Cu.gtl", "sha256": "...",
                "status": "pass", "reason": null,
                "distance_mm": 3.275, "margin_mm": 0.225,
                "closest_points_mm": [[110.0, 60.85], [110.0, 64.125]]}
             ]},
            {"request": "J9.1:R70.1",
             "a": {"component": "J9", "pad": "1"}, "b": {"component": "R70", "pad": "1"},
             "limit_mm": 3.05, "limit_source": "jlcpcb profile tht_smd_warning_mm",
             "status": "unmeasured", "reason": "J9.1 not_found", "measurements": []}
          ],
          "summary": {"requested": 2, "pass": 1, "fail": 0, "unmeasured": 1},
          "coverage": {"status": "incomplete", "reasons": ["J9.1:R70.1: J9.1 not_found"]}
        }

    ``closest_points_mm`` are in the board's sheet frame: the plot frame of
    the copper member shifted by ``plot_origin_mm``. The gaps do not depend on
    it. A pair's ``status`` is ``fail`` when any face fails, else
    ``unmeasured`` when any face could not be measured or none plots both
    lands, else ``pass``. ``coverage.status`` is ``complete`` only when both
    copper members were read and every pair is measured; otherwise ``reasons``
    names ``<Layer>:missing_artwork`` and each unmeasured pair. A failing pair
    is measured, not incomplete. The result is ``OK`` only with complete
    coverage and no failing pair, ``WARN`` otherwise, and never ``FAIL``: a
    spacing band does not block an export.
"""

from __future__ import annotations

import math
import zipfile
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from zipfile import ZipFile

from shapely.ops import nearest_points  # type: ignore[import-untyped]

from ..validate.gerber_geometry import GerberFeature
from .exposed_space_screen import (
    COMPLETE,
    FACE_OF,
    INCOMPLETE,
    LAYERS,
    MISSING_ARTWORK,
    _Copper,
    _load_copper,
    _member_bytes,
)
from .preflight import PreflightResult

CHECK_NAME = "pad_pair_gap"
SCHEMA_VERSION = 1

PASS: Literal["pass"] = "pass"
FAIL: Literal["fail"] = "fail"
UNMEASURED: Literal["unmeasured"] = "unmeasured"
NOT_FOUND = "not_found"
AMBIGUOUS = "ambiguous"
NO_SHARED_FACE = "no face plots both lands"

#: The profile band the board-wide rule grades against, and the rule module's
#: calibrated default where a profile sets none.
WARNING_FIELD = "tht_smd_warning_mm"
CALIBRATED_SOURCE = f"{WARNING_FIELD} calibrated default (tht_smd_spacing)"
EXPLICIT_SOURCE = "--pad-pair MIN_MM"

#: A margin within this of zero (mm) is at the limit rather than below it.
_AT_LIMIT_MM = 1e-9

SCOPE = (
    "edge-to-edge copper distance of named pad pairs on the shipped Gerber "
    "archive, each held to the tht_smd_spacing warning band or an explicit "
    "limit: a fabrication spacing check, not creepage, insulation certification "
    "or order acceptance"
)
SELECTION = (
    "X2 %TO.P reference and pin, matched exactly; a second pad of the same "
    "footprint or net is never substituted, and an absent or multiply-matching "
    "attribute leaves the pair unmeasured"
)
RULE = (
    "fail when distance_mm < limit_mm; margin_mm = distance_mm - limit_mm, and a "
    "margin within 1 nm of zero is at the limit"
)


# --------------------------------------------------------------------------- the request


def _land(text: str, spec: str) -> tuple[str, str]:
    """``REF.PIN``: the reference before the first dot and the pin after it."""
    reference, dot, pin = text.strip().partition(".")
    if not dot or not reference or not pin:
        raise ValueError(f"--pad-pair takes REF.PIN:REF.PIN[:MIN_MM], got {spec!r}")
    return reference, pin


def _limit(text: str, spec: str) -> float:
    """``MIN_MM``: positive and finite, never a default."""
    try:
        limit = float(text.strip())
    except ValueError:
        raise ValueError(f"--pad-pair limit must be a number of mm, got {spec!r}") from None
    if not math.isfinite(limit) or limit <= 0.0:
        raise ValueError(f"--pad-pair limit must be positive and finite, got {spec!r}")
    return limit


def _side(land: tuple[str, str]) -> dict[str, str]:
    return {"component": land[0], "pad": land[1]}


def _named(land: tuple[str, str]) -> str:
    return f"{land[0]}.{land[1]}"


@dataclass(frozen=True)
class PadPair:
    """One requested pair of physical lands, each selected by X2 reference and pin.

    ``a`` and ``b`` are ``(reference, pin)``. ``limit_mm`` is the explicit
    ``MIN_MM`` of the request or ``None`` for the profile's band. A malformed
    request raises ``ValueError`` from :meth:`parse`, so nothing is measured on
    a guessed reading of the flag.
    """

    a: tuple[str, str]
    b: tuple[str, str]
    limit_mm: float | None = None

    @classmethod
    def parse(cls, text: str) -> PadPair:
        """``REF.PIN:REF.PIN[:MIN_MM]``, with every part checked."""
        parts = text.split(":")
        if len(parts) not in (2, 3):
            raise ValueError(f"--pad-pair takes REF.PIN:REF.PIN[:MIN_MM], got {text!r}")
        a = _land(parts[0], text)
        b = _land(parts[1], text)
        limit = _limit(parts[2], text) if len(parts) == 3 else None
        return cls(a, b, limit)

    @property
    def request(self) -> str:
        """The pair as asked, without its limit."""
        return f"{_named(self.a)}:{_named(self.b)}"


# --------------------------------------------------------------------------- the limit


@dataclass(frozen=True)
class Limit:
    """The gap a pair is held to, and what supplied it."""

    mm: float
    source: str


def profile_limit(
    manufacturer: str,
    *,
    layers: int = 2,
    copper_oz: float = 1.0,
    construction: str | None = None,
) -> Limit:
    """The active profile's ``tht_smd_warning_mm``, or the rule's calibrated default.

    The band is read from the rules the board's layer count, copper weight and
    recognised construction select, exactly as the generated ``.kicad_dru``
    selects them, so the limit is the one the board-wide rule grades against. A
    profile that sets no band, or a manufacturer without a profile (``generic``),
    falls back to :data:`tht_smd_spacing.WARNING_MM` and says so.
    """
    from ..manufacturers import canonical_manufacturer_id, get_profile
    from ..validate.rules.tht_smd_spacing import WARNING_MM

    try:
        profile = get_profile(manufacturer)
    except ValueError:
        return Limit(
            WARNING_MM, f"no manufacturer profile for {manufacturer!r}; {CALIBRATED_SOURCE}"
        )
    rules = profile.get_design_rules(layers=layers, copper_oz=copper_oz, construction=construction)
    band = getattr(rules, WARNING_FIELD, None)
    who = canonical_manufacturer_id(manufacturer)
    if band is None:
        return Limit(WARNING_MM, f"{who} profile sets no {WARNING_FIELD}; {CALIBRATED_SOURCE}")
    return Limit(float(band), f"{who} profile {WARNING_FIELD}")


def _pair_limit(pair: PadPair, default: Limit) -> Limit:
    if pair.limit_mm is None:
        return default
    return Limit(pair.limit_mm, EXPLICIT_SOURCE)


# --------------------------------------------------------------------------- one pair


def _lands(features: Sequence[GerberFeature], land: tuple[str, str]) -> list[GerberFeature]:
    """The plotted objects whose X2 reference and pin are exactly ``land``'s."""
    return [
        f for f in features if f.pad is not None and f.pad[0] == land[0] and f.pad[1] == land[1]
    ]


def _face(
    copper: _Copper, status: str, reason: str | None = None, **measured: Any
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "face": FACE_OF[copper.layer],
        "layer": copper.layer,
        "member": copper.member,
        "sha256": copper.sha256,
        "status": status,
        "reason": reason,
        "distance_mm": None,
        "margin_mm": None,
        "closest_points_mm": None,
    }
    row.update(measured)
    return row


def _mm(value: float) -> float:
    """A millimetre to 6 decimals, with a negative zero normalised."""
    return round(value, 6) + 0.0


@dataclass
class _Measured:
    """One requested pair across the archive's faces, and where each land was seen."""

    measurements: list[dict[str, Any]]
    seen_a: bool = False
    seen_b: bool = False


def _measure_pair(
    pair: PadPair, coppers: Mapping[str, _Copper], origin: tuple[float, float], limit: Limit
) -> _Measured:
    """Measure one pair on every face that plots both of its lands.

    A face that plots only one land is where the pair does not meet (a
    through-hole land is on every face; an SMD land on one) and contributes
    nothing. A face that plots both but matches one of them more than once is
    unmeasured there rather than guessed. The distance is the shortest
    edge-to-edge distance of the two lands' copper.
    """
    measured = _Measured([])
    for layer in LAYERS:
        copper = coppers[layer]
        if copper.problem:
            continue
        a = _lands(copper.features, pair.a)
        b = _lands(copper.features, pair.b)
        measured.seen_a |= bool(a)
        measured.seen_b |= bool(b)
        if not a or not b:
            continue
        if len(a) > 1 or len(b) > 1:
            reasons = []
            if len(a) > 1:
                reasons.append(f"{_named(pair.a)} {AMBIGUOUS}:{len(a)}")
            if len(b) > 1:
                reasons.append(f"{_named(pair.b)} {AMBIGUOUS}:{len(b)}")
            measured.measurements.append(_face(copper, UNMEASURED, "; ".join(reasons)))
            continue
        geometry_a, geometry_b = a[0].geometry, b[0].geometry
        distance = float(geometry_a.distance(geometry_b))
        on_a, on_b = nearest_points(geometry_a, geometry_b)
        margin = distance - limit.mm
        status: Literal["pass", "fail"] = FAIL if margin < -_AT_LIMIT_MM else PASS
        measured.measurements.append(
            _face(
                copper,
                status,
                distance_mm=_mm(distance),
                margin_mm=_mm(margin),
                closest_points_mm=[
                    [_mm(on_a.x + origin[0]), _mm(on_a.y + origin[1])],
                    [_mm(on_b.x + origin[0]), _mm(on_b.y + origin[1])],
                ],
            )
        )
    return measured


def _pair_status(
    measured: _Measured, pair: PadPair, coppers: Mapping[str, _Copper]
) -> tuple[str, str | None]:
    """The pair's status across its faces, and why it is not a pass."""
    rows = measured.measurements
    if not rows:
        unreadable = [f"{layer}:{MISSING_ARTWORK}" for layer in LAYERS if coppers[layer].problem]
        if len(unreadable) == len(LAYERS):
            # Nothing was looked at, so no land is "not found": say what was not read.
            return UNMEASURED, "; ".join(unreadable)
        reasons = []
        if not measured.seen_a:
            reasons.append(f"{_named(pair.a)} {NOT_FOUND}")
        if not measured.seen_b:
            reasons.append(f"{_named(pair.b)} {NOT_FOUND}")
        if not reasons:
            reasons.append(NO_SHARED_FACE)
        reasons.extend(unreadable)
        return UNMEASURED, "; ".join(reasons)
    statuses = {row["status"] for row in rows}
    why = "; ".join(r for row in rows if (r := row["reason"])) or None
    if FAIL in statuses:
        return FAIL, why
    if UNMEASURED in statuses:
        return UNMEASURED, why
    return PASS, None


def _pair_record(
    pair: PadPair, measured: _Measured, limit: Limit, coppers: Mapping[str, _Copper]
) -> dict[str, Any]:
    status, reason = _pair_status(measured, pair, coppers)
    return {
        "request": pair.request,
        "a": _side(pair.a),
        "b": _side(pair.b),
        "limit_mm": limit.mm,
        "limit_source": limit.source,
        "status": status,
        "reason": reason,
        "measurements": list(measured.measurements),
    }


# --------------------------------------------------------------------------- record


def _origin(plot_origin_mm: tuple[float, float]) -> tuple[float, float]:
    values = []
    for value in plot_origin_mm:
        value = float(value)
        if not math.isfinite(value):
            raise ValueError("plot_origin_mm must be finite")
        values.append(value)
    return (values[0], values[1])


def _record(
    pairs: Sequence[PadPair],
    default: Limit,
    archive_name: str | None,
    archive_sha256: str | None,
    origin: tuple[float, float],
) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "archive": archive_name,
        "archive_sha256": archive_sha256,
        "coordinate_frame": "sheet-absolute, y down, mm",
        "plot_origin_mm": [origin[0], origin[1]],
        "default_limit_mm": default.mm,
        "default_limit_source": default.source,
        "rule": RULE,
        "scope": SCOPE,
        "selection": SELECTION,
        "pairs": [],
        "summary": {"requested": len(pairs), "pass": 0, "fail": 0, "unmeasured": 0},
        "coverage": {"status": COMPLETE, "reasons": []},
    }


def _point_mm(value: float) -> str:
    return f"{value:.5f}".rstrip("0").rstrip(".")


def _describe_measurement(row: dict[str, Any]) -> str:
    if row["closest_points_mm"] is None:
        return f"{row['face']} {row['layer']} unmeasured ({row['reason']})"
    (ax, ay), (bx, by) = row["closest_points_mm"]
    return (
        f"{row['face']} {row['layer']} {row['distance_mm']:.5f} mm, "
        f"margin {row['margin_mm']:+.5f} mm ({row['status']}) between "
        f"({_point_mm(ax)}, {_point_mm(ay)}) and ({_point_mm(bx)}, {_point_mm(by)})"
    )


def _details(data: dict[str, Any]) -> str:
    """The listing ``kct export`` prints for a non-OK result: one entry per pair."""
    parts: list[str] = []
    for pair in data["pairs"]:
        head = f"{pair['request']} at the {pair['limit_mm']:g} mm limit ({pair['limit_source']}): "
        if pair["measurements"]:
            head += "; ".join(_describe_measurement(row) for row in pair["measurements"])
        else:
            head += f"unmeasured ({pair['reason']})"
        parts.append(head)
    return "; ".join(parts)


def _finish(data: dict[str, Any]) -> PreflightResult:
    """Turn a measured or unmeasured record into the appended preflight result."""
    counts = data["summary"]
    reasons: list[str] = data["coverage"]["reasons"]
    total = counts["requested"]
    noun = "pair" + ("" if total == 1 else "s")
    status: Literal["OK", "WARN"]
    if counts["fail"] or counts["unmeasured"] or reasons:
        message = (
            f"Pad pair gaps: of {total} requested {noun}, {counts['fail']} below limit, "
            f"{counts['unmeasured']} unmeasured, {counts['pass']} at or above limit"
        )
        if reasons:
            message += f" (coverage incomplete: {', '.join(reasons)})"
        status = "WARN"
    else:
        message = (
            f"Pad pair gaps: all {total} requested {noun} at or above their limit "
            "on the shipped copper (coverage complete)"
        )
        status = "OK"
    return PreflightResult(CHECK_NAME, status, message, _details(data), data)


# --------------------------------------------------------------------------- entry points


def unmeasured_pad_pair_gap(
    reasons: Iterable[str],
    pairs: Sequence[PadPair],
    default: Limit,
    *,
    archive_name: str | None = None,
    archive_sha256: str | None = None,
    plot_origin_mm: tuple[float, float] = (0.0, 0.0),
) -> PreflightResult:
    """The result for an export whose archive could not be measured at all.

    Args:
        reasons: Why nothing was measured (``archive_missing``, ``archive_unreadable``).
        pairs: The requested pairs, each recorded as unmeasured.
        default: The profile limit, recorded with the result.
        archive_name: Bundle-relative archive name, when it is known.
        archive_sha256: Archive digest, when it was hashed.
        plot_origin_mm: Where the export's plot put its origin, in the sheet frame.

    Returns:
        A ``WARN`` result whose pairs are all unmeasured and whose coverage is incomplete.
    """
    origin = _origin(plot_origin_mm)
    data = _record(pairs, default, archive_name, archive_sha256, origin)
    why = "; ".join(reasons)
    for pair in pairs:
        limit = _pair_limit(pair, default)
        data["pairs"].append(
            {
                "request": pair.request,
                "a": _side(pair.a),
                "b": _side(pair.b),
                "limit_mm": limit.mm,
                "limit_source": limit.source,
                "status": UNMEASURED,
                "reason": why,
                "measurements": [],
            }
        )
    data["summary"]["unmeasured"] = len(pairs)
    data["coverage"] = {"status": INCOMPLETE, "reasons": list(reasons)}
    return _finish(data)


def measure_pad_pair_gap(
    archive: str | Path | Mapping[str, str] | ZipFile | None,
    pairs: Sequence[PadPair],
    default: Limit,
    *,
    plot_origin_mm: tuple[float, float] = (0.0, 0.0),
    archive_name: str | None = None,
    archive_sha256: str | None = None,
) -> PreflightResult:
    """Measure each requested pair on the shipped archive's copper.

    Args:
        archive: The Gerber ZIP the package will ship, a directory holding the
            same members loose, a mapping of member names to their text, or
            ``None`` for a package with no Gerbers.
        pairs: The requested pairs; each is measured on every face that plots
            both of its lands.
        default: The limit a pair without its own ``MIN_MM`` is held to; see
            :func:`profile_limit`.
        plot_origin_mm: Where kicad-cli put the plot's origin in the sheet
            frame. Only the reported locations depend on it.
        archive_name: Bundle-relative archive name for the record; defaults to
            the file's own name.
        archive_sha256: Archive digest for the record when ``archive`` is not
            a file (a mapping or an open ZIP carries none of its own).

    Returns:
        The ``pad_pair_gap`` result to append to ``preflight_results``.
    """
    origin = _origin(plot_origin_mm)
    source = Path(archive) if isinstance(archive, (str, Path)) else None
    problem = None
    payloads: dict[str, tuple[bytes, str | None]] = {}
    digest = None
    try:
        payloads, digest = _member_bytes(archive)
    except (OSError, zipfile.BadZipFile) as exc:
        problem = f"Gerber archive unreadable: {exc}"
    coppers = (
        {layer: _Copper(layer, problem=problem) for layer in LAYERS}
        if problem
        else _load_copper(payloads)
    )
    data = _record(
        pairs,
        default,
        archive_name or (source.name if source is not None else None),
        archive_sha256 or digest,
        origin,
    )
    reasons: list[str] = []
    if problem:
        reasons.append(problem)
    reasons.extend(f"{layer}:{MISSING_ARTWORK}" for layer in LAYERS if coppers[layer].problem)
    for pair in pairs:
        limit = _pair_limit(pair, default)
        record = _pair_record(pair, _measure_pair(pair, coppers, origin, limit), limit, coppers)
        data["pairs"].append(record)
        data["summary"][record["status"]] += 1
        if record["reason"] is not None:
            reasons.append(f"{record['request']}: {record['reason']}")
    data["coverage"] = {"status": INCOMPLETE if reasons else COMPLETE, "reasons": reasons}
    return _finish(data)
