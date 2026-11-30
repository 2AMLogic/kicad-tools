"""Exposed-face copper spacing at a sourced conductor-space reduction (Issue #10995).

A fabricator that publishes a percentage reduction in *conductor space* states
a model distinct from a track-width tolerance: the finished gap between two
conductors is ``nominal_gap * (1 - reduction)``, and it applies to every
different-net pair on an exposed face, pad-to-trace and pad-to-pad included.
Native DRC measures the nominal artwork, so a 2.53702 mm gap that a 30 %
reduction takes to 1.77591 mm passes it and misses a 2.50 mm project target.
``kct export --exposed-space-reduction PCT --exposed-space-target MM
--exposed-space-reduction-source TEXT --exposed-space-target-source TEXT``
reports it. The screen measures the Gerber copper the package will ship --
not the board file -- and appends one
:class:`~kicad_tools.export.preflight.PreflightResult` named
``exposed_space_screen``. A standard export does not run it.

Inputs
    All four are required together and none has a default. ``PCT`` is the
    fabricator's space reduction in percent, strictly between 0 and 100. ``MM``
    is the finished gap the project asks for, positive and finite. The two
    sources say where each figure comes from: a supplier document or URL, and
    the target's origin such as a project routing class. No percentage is
    baked in from a profile, and a missing or invalid input is an error, never
    a default (:class:`SpaceReduction` refuses to be built otherwise).

What is measured
    Every plotted object of the face's copper member, with the X2 object
    attributes active when it was drawn: traces (draws), pad and via flashes,
    and regions. For every pair of copper of *different* nets whose reduced
    gap falls below the target, a finding reports the nominal edge-to-edge
    gap, the reduced bound, the face and layer, the net pair, the closest
    points of the two boundaries, the object kinds, and the target and the
    reduction with their sources.

    A same-net pair is excluded: copper of one named net is not spaced against
    itself. Copper plotted with an empty net (a plotted "no net") has no net
    to share, so it is measured against every neighbour. A zero gap is a
    tangent (``overlap_mm2`` zero) or an overlap (``overlap_mm2`` positive);
    both are findings.

Coverage
    ``coverage.status`` is ``complete`` only when both faces' copper members
    were read and no copper without an X2 net attribute lies within the reach
    of another object. Otherwise it is ``incomplete`` and ``coverage.reasons``
    names ``<Layer>:missing_artwork`` (member absent, ambiguous, unreadable,
    or not the layer its name claims) or ``<Layer>:unattributed_copper``
    (copper whose net is unknown lies close enough to be of another net and
    hide a finding). Findings on measured faces are kept either way, and a
    zero is only a measured zero under complete coverage.

Separation
    The bound is a layout target. It is not an insulation or creepage verdict
    and no voltage-based threshold is applied. The supplier's
    submitted-artwork minimum (``min_artwork_gap_mm`` of ``kct finished-width``)
    and the track-width tolerance models (#10809, #10917) are separate inputs:
    neither is read here, and no percentage is stacked on geometry another
    model already widened. Edge-to-board, mask-to-copper, cross-layer and slot
    or drill checks have their own models.

Record
    ``PreflightResult.data`` is the versioned dictionary below, serialized
    as-is by ``kct export --format json`` and by ``manifest.json``::

        {
          "schema_version": 1,
          "archive": "gerbers/gerbers.zip",
          "archive_sha256": "...",
          "coordinate_frame": "sheet-absolute, y down, mm",
          "plot_origin_mm": [100.0, 50.0],
          "model": {
            "space_reduction_pct": 30.0, "reduction_factor": 0.7, "target_mm": 2.5,
            "reach_mm": 3.571429,
            "reduction_source": "https://www.multi-circuit-boards.eu/...",
            "target_source": "project routing class",
            "bound": "nominal_gap_mm * reduction_factor; a finding when bound_mm < target_mm",
            "scope": "...", "same_net": "excluded ...", "separate_inputs": "..."
          },
          "faces": {
            "F": {"layer": "F.Cu", "member": "board-F_Cu.gtl", "sha256": "...",
                  "status": "complete", "reasons": [], "detail": null,
                  "features": 12, "attributed": 12, "unattributed": 0,
                  "unattributed_in_reach": 0, "candidate_pairs": 3, "findings": 1},
            "B": {"...": "..."}
          },
          "findings": [
            {"face": "F", "layer": "F.Cu", "net_a": "GND", "net_b": "VCC",
             "a": {"kind": "pad", "net": "GND", "component": "U1", "pad": "3", "index": 2},
             "b": {"kind": "trace", "net": "VCC", "component": null, "pad": null, "index": 5},
             "nominal_gap_mm": 2.53702, "bound_mm": 1.775914, "target_mm": 2.5,
             "overlap_mm2": 0.0, "closest_points_mm": [[110.0, 60.5], [110.0, 63.03702]],
             "space_reduction_pct": 30.0, "reduction_source": "...", "target_source": "..."}
          ],
          "summary": {"findings": 1, "by_face": {"F": 1, "B": 0}},
          "coverage": {"status": "complete", "reasons": []}
        }

    ``closest_points_mm`` are in the board's sheet frame: the plot frame of the
    copper member shifted by ``plot_origin_mm``, which the export takes from
    its Gerber configuration. The gaps themselves do not depend on it. The
    status is ``OK`` only with complete coverage and no finding, ``WARN``
    otherwise, and never ``FAIL``: a layout target does not block an export.
"""

from __future__ import annotations

import hashlib
import io
import math
import re
import zipfile
import zlib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import numpy as np
import shapely  # type: ignore[import-untyped]
from shapely import STRtree
from shapely.ops import nearest_points  # type: ignore[import-untyped]

from ..validate.gerber_geometry import GerberFeature, parse_gerber_geometry
from .preflight import PreflightResult

CHECK_NAME = "exposed_space_screen"
SCHEMA_VERSION = 1
SCOPE = (
    "exposed-face copper spacing of the shipped Gerber archive at a sourced "
    "conductor-space reduction; a layout target, not an insulation verdict"
)
SAME_NET = (
    "excluded: copper of one named net is not spaced against itself; copper plotted "
    "with no net is measured against every neighbour"
)
SEPARATE_INPUTS = (
    "the supplier's submitted-artwork minimum (kct finished-width min_artwork_gap_mm) and "
    "track-width tolerances are separate inputs, not read here; edge, mask, cross-layer and "
    "slot checks have their own models"
)

#: The exposed copper layers, in the order they are reported.
LAYERS = ("F.Cu", "B.Cu")
FACE_OF = {"F.Cu": "F", "B.Cu": "B"}
_MEMBER_SUFFIX = {"F.Cu": "F_Cu", "B.Cu": "B_Cu"}
#: ``%TF.FileFunction`` of each layer as KiCad writes it: ``(kind, side)``.
_FILE_FUNCTION = {"F.Cu": ("Copper", "Top"), "B.Cu": ("Copper", "Bot")}
_MEMBER_RE = {
    layer: re.compile(rf"-{suffix}\.[A-Za-z0-9]+$") for layer, suffix in _MEMBER_SUFFIX.items()
}
_FILE_FUNCTION_RE = re.compile(r"%TF\.FileFunction,([^*\s]+)\*%")
_PLOT_SUFFIX_RE = re.compile(r"\.(g[a-z0-9]{1,3}|drl)$", re.IGNORECASE)

COMPLETE = "complete"
INCOMPLETE = "incomplete"
MISSING_ARTWORK = "missing_artwork"
UNATTRIBUTED_COPPER = "unattributed_copper"

#: A plotted "no net" (``%TO.N,*%``), as distinct from no net attribute at all.
NO_NET = ""
#: A gap this small is edge contact or overlap, so the overlap area is taken.
_CONTACT_MM = 1e-9
#: The tree query is padded by this so a pair exactly at the reach is still
#: measured exactly instead of dropped by the query's own rounding.
_QUERY_SLACK_MM = 1e-6
_DETAIL_ROWS = 20

_FIELDS = ("space_reduction_pct", "target_mm", "space_reduction_source", "space_target_source")


def _finite(value: Any, name: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be a number, got {value!r}") from None
    if not math.isfinite(number):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return number


def _source(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must name where the figure comes from, got {value!r}")
    return value.strip()


@dataclass(frozen=True)
class SpaceReduction:
    """A sourced conductor-space reduction and the finished gap it is judged against.

    ``reduction_pct`` is strictly between 0 and 100: zero is no reduction and
    100 a vanishing gap, and neither is a tolerance. ``target_mm`` is positive
    and finite. Both sources are non-empty, which is what makes the figures
    sourced rather than assumed. Any other input raises ``ValueError``, so an
    invalid specification never runs with a default.
    """

    reduction_pct: float
    target_mm: float
    reduction_source: str
    target_source: str

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "reduction_pct", _finite(self.reduction_pct, "space_reduction_pct")
        )
        object.__setattr__(self, "target_mm", _finite(self.target_mm, "target_mm"))
        if not 0.0 < self.reduction_pct < 100.0:
            raise ValueError(
                f"space_reduction_pct must be strictly between 0 and 100, got {self.reduction_pct!r}"
            )
        if self.target_mm <= 0.0:
            raise ValueError(f"target_mm must be positive, got {self.target_mm!r}")
        object.__setattr__(
            self, "reduction_source", _source(self.reduction_source, "space_reduction_source")
        )
        object.__setattr__(
            self, "target_source", _source(self.target_source, "space_target_source")
        )

    @classmethod
    def opt_in(
        cls,
        reduction_pct: float | None,
        target_mm: float | None,
        reduction_source: str | None,
        target_source: str | None,
    ) -> SpaceReduction | None:
        """The specification when every input was supplied, ``None`` when none was.

        Raises ``ValueError`` when only some were: the screen has no defaults,
        so a partial specification fails closed rather than running on a guess.
        """
        values = (reduction_pct, target_mm, reduction_source, target_source)
        if all(value is None for value in values):
            return None
        missing = [name for name, value in zip(_FIELDS, values, strict=True) if value is None]
        if missing:
            raise ValueError(
                "the exposed space screen needs space_reduction_pct, target_mm, "
                "space_reduction_source and space_target_source together; missing "
                + ", ".join(missing)
            )
        return cls(reduction_pct, target_mm, reduction_source, target_source)  # type: ignore[arg-type]

    @property
    def fraction(self) -> float:
        """The reduction as a fraction of the nominal gap."""
        return self.reduction_pct / 100.0

    @property
    def factor(self) -> float:
        """What remains of a nominal gap after the reduction."""
        return 1.0 - self.fraction

    @property
    def reach_mm(self) -> float:
        """The nominal gap whose bound equals the target; nothing farther is a finding."""
        return self.target_mm / self.factor

    def bound_mm(self, gap_mm: float) -> float:
        """The finished gap a nominal ``gap_mm`` is reduced to."""
        return gap_mm * self.factor

    def to_dict(self) -> dict[str, Any]:
        return {
            "space_reduction_pct": self.reduction_pct,
            "reduction_factor": self.factor,
            "target_mm": self.target_mm,
            "reach_mm": round(self.reach_mm, 6),
            "reduction_source": self.reduction_source,
            "target_source": self.target_source,
            "bound": "nominal_gap_mm * reduction_factor; a finding when bound_mm < target_mm",
            "scope": SCOPE,
            "same_net": SAME_NET,
            "separate_inputs": SEPARATE_INPUTS,
        }


# --------------------------------------------------------------------------- archive members


@dataclass
class _Copper:
    """One exposed copper member of the archive, read into features."""

    layer: str
    member: str | None = None
    sha256: str | None = None
    features: tuple[GerberFeature, ...] = ()
    problem: str | None = None


def _member_name(name: str) -> str:
    """The file name inside a member path, with any directory removed."""
    return name.replace("\\", "/").rsplit("/", 1)[-1]


def _claim(name: str, text: str) -> tuple[frozenset[str], str | None]:
    """The layers member ``name`` claims, and why such a claim contradicts itself.

    A member is identified by its X2 ``TF.FileFunction`` and falls back to
    KiCad's ``<board>-<Layer>.<ext>`` name. When both speak they must agree:
    a plot made for another layer must not be measured as this one.
    """
    short = _member_name(name)
    named = frozenset(layer for layer, pattern in _MEMBER_RE.items() if pattern.search(short))
    declared: frozenset[str] = frozenset()
    mismatch = None
    if function := _FILE_FUNCTION_RE.search(text):
        parts = [part.strip() for part in function[1].split(",")]
        key = (parts[0], parts[-1])
        declared = frozenset(layer for layer, expected in _FILE_FUNCTION.items() if key == expected)
        if named and declared != named:
            mismatch = f"FileFunction is {function[1]}, not the layer its name claims"
    return named or declared, mismatch


def _zip_bytes(archive: zipfile.ZipFile) -> dict[str, tuple[bytes, str | None]]:
    """Every plot member's bytes, or why it could not be read."""
    payloads: dict[str, tuple[bytes, str | None]] = {}
    for member in archive.infolist():
        if member.is_dir() or not _PLOT_SUFFIX_RE.search(_member_name(member.filename)):
            continue
        try:
            payloads[member.filename] = (archive.read(member), None)
        except (OSError, EOFError, zipfile.BadZipFile, RuntimeError, zlib.error) as exc:
            payloads[member.filename] = (b"", f"archive member unreadable: {exc}")
    return payloads


def _member_bytes(
    archive: str | Path | Mapping[str, str] | zipfile.ZipFile | None,
) -> tuple[dict[str, tuple[bytes, str | None]], str | None]:
    """``(member name -> (bytes, read error), archive SHA-256)`` of an archive's plots.

    A directory is read like a ZIP of loose members and has no archive digest;
    a mapping is taken as the members themselves. ``None`` is no archive.
    """
    if archive is None:
        return {}, None
    if isinstance(archive, Mapping):
        return {name: (text.encode("utf-8"), None) for name, text in archive.items()}, None
    if isinstance(archive, zipfile.ZipFile):
        return _zip_bytes(archive), None
    source = Path(archive)
    if source.is_dir():
        return {
            path.name: (path.read_bytes(), None)
            for path in sorted(source.iterdir())
            if path.is_file() and _PLOT_SUFFIX_RE.search(path.name)
        }, None
    data = source.read_bytes()
    with zipfile.ZipFile(io.BytesIO(data)) as opened:
        return _zip_bytes(opened), hashlib.sha256(data).hexdigest()


def _load_copper(payloads: Mapping[str, tuple[bytes, str | None]]) -> dict[str, _Copper]:
    """Select each exposed copper layer by its member's claim, then read it."""
    coppers = {layer: _Copper(layer) for layer in LAYERS}
    claims: dict[str, list[str]] = {layer: [] for layer in LAYERS}
    mismatches: dict[str, str] = {}
    for name, (data, error) in payloads.items():
        layers, mismatch = _claim(name, "" if error else data.decode("utf-8", errors="replace"))
        if mismatch:
            mismatches[name] = mismatch
        for layer in layers:
            claims[layer].append(name)
    for layer, copper in coppers.items():
        found = sorted(claims[layer])
        if not found:
            copper.problem = "no archive member for this layer"
        elif len(found) > 1:
            copper.problem = "ambiguous archive members: " + ", ".join(found)
        else:
            copper.member = found[0]
            data, error = payloads[found[0]]
            copper.problem = error or mismatches.get(found[0])
            if copper.problem is None:
                copper.sha256 = hashlib.sha256(data).hexdigest()
                copper.problem = _read_copper(copper, data)
    return coppers


def _read_copper(copper: _Copper, data: bytes) -> str | None:
    """Fill ``copper`` from one member's bytes; returns why it could not be read."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return "member is not text"
    try:
        parsed = parse_gerber_geometry(text, with_features=True)
    except ValueError as exc:
        return f"unreadable Gerber: {exc}"
    copper.features = parsed.features
    return None


# --------------------------------------------------------------------------- one face


@dataclass
class _FaceMeasurement:
    """The different-net pairs within reach on one face, and what could not be judged."""

    copper: _Copper
    status: str = COMPLETE
    reason: str | None = None
    detail: str | None = None
    unattributed_in_reach: int = 0
    candidate_pairs: int = 0
    findings: list[dict[str, Any]] = field(default_factory=list)

    def record(self) -> dict[str, Any]:
        features = self.copper.features
        unattributed = sum(f.net is None for f in features)
        return {
            "layer": self.copper.layer,
            "member": self.copper.member,
            "sha256": self.copper.sha256,
            "status": self.status,
            "reasons": [self.reason] if self.reason else [],
            "detail": self.detail,
            "features": len(features),
            "attributed": len(features) - unattributed,
            "unattributed": unattributed,
            "unattributed_in_reach": self.unattributed_in_reach,
            "candidate_pairs": self.candidate_pairs,
            "findings": len(self.findings),
        }


def _kind(feature: GerberFeature) -> str:
    """``trace``, ``region``, ``pad`` or ``via``: what the plotted object is.

    A flash that names a component is a pad. One that names none is a via
    flash: a KiCad plot writes a via with its net attribute only.
    """
    if feature.operation == "draw":
        return "trace"
    if feature.operation == "region":
        return "region"
    if feature.pad and feature.pad[0]:
        return "pad"
    return "via"


def _describe(feature: GerberFeature) -> dict[str, Any]:
    reference, number = (feature.pad[0], feature.pad[1]) if feature.pad else (None, None)
    return {
        "kind": _kind(feature),
        "net": feature.net,
        "component": reference or feature.component,
        "pad": number,
        "index": feature.index,
    }


def _finding(
    copper: _Copper,
    spec: SpaceReduction,
    origin: tuple[float, float],
    features: list[GerberFeature],
    geometries: list[Any],
    left: int,
    right: int,
    gap: float,
) -> dict[str, Any]:
    a, b = features[left], features[right]
    on_a, on_b = nearest_points(geometries[left], geometries[right])
    overlap = 0.0
    if gap <= _CONTACT_MM:
        overlap = geometries[left].intersection(geometries[right]).area
    return {
        "face": FACE_OF[copper.layer],
        "layer": copper.layer,
        "net_a": a.net,
        "net_b": b.net,
        "a": _describe(a),
        "b": _describe(b),
        "nominal_gap_mm": round(gap, 6),
        "bound_mm": round(spec.bound_mm(gap), 6),
        "target_mm": spec.target_mm,
        "overlap_mm2": round(overlap, 9),
        "closest_points_mm": [
            [round(on_a.x + origin[0], 6), round(on_a.y + origin[1], 6)],
            [round(on_b.x + origin[0], 6), round(on_b.y + origin[1], 6)],
        ],
        "space_reduction_pct": spec.reduction_pct,
        "reduction_source": spec.reduction_source,
        "target_source": spec.target_source,
    }


def _measure_face(
    copper: _Copper, spec: SpaceReduction, origin: tuple[float, float]
) -> _FaceMeasurement:
    """Every different-net pair on the face whose bound is below the target.

    A bounding-box query returns every pair within the reach, self-pairs
    included; those are dropped, the same named net is excluded, and copper
    with no net attribute is counted as unattributed rather than guessed.
    """
    measurement = _FaceMeasurement(copper)
    if copper.problem:
        measurement.status, measurement.reason = INCOMPLETE, MISSING_ARTWORK
        measurement.detail = copper.problem
        return measurement
    features = list(copper.features)
    if len(features) < 2:
        return measurement
    geometries = [feature.geometry for feature in features]
    tree = STRtree(geometries)
    hits = tree.query(geometries, predicate="dwithin", distance=spec.reach_mm + _QUERY_SLACK_MM)
    left, right = hits[0], hits[1]
    keep = left < right
    left, right = left[keep], right[keep]
    if not len(left):
        return measurement
    nets = np.array([feature.net for feature in features], dtype=object)
    net_a, net_b = nets[left], nets[right]
    unknown = np.array([net is None for net in net_a]) | np.array([net is None for net in net_b])
    same = np.array(
        [a is not None and a == b and a != NO_NET for a, b in zip(net_a, net_b, strict=True)]
    )
    measure = ~unknown & ~same
    measurement.candidate_pairs = int(measure.sum())
    if unknown.any():
        flagged = {int(i) for i in left[unknown]} | {int(j) for j in right[unknown]}
        measurement.unattributed_in_reach = sum(features[i].net is None for i in flagged)
        measurement.status, measurement.reason = INCOMPLETE, UNATTRIBUTED_COPPER
        measurement.detail = (
            f"{measurement.unattributed_in_reach} copper object(s) plotted without an X2 net "
            f"attribute lie within the {spec.reach_mm:.3f} mm reach of another object, so a "
            "different-net pair among them may be unreported"
        )
    chosen_left, chosen_right = left[measure], right[measure]
    if not len(chosen_left):
        return measurement
    array = np.array(geometries, dtype=object)
    gaps = shapely.distance(array[chosen_left], array[chosen_right])
    below = gaps * spec.factor < spec.target_mm
    for position in np.flatnonzero(below):
        i, j = int(chosen_left[position]), int(chosen_right[position])
        measurement.findings.append(
            _finding(copper, spec, origin, features, geometries, i, j, float(gaps[position]))
        )
    return measurement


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
    spec: SpaceReduction,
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
        "model": spec.to_dict(),
        "faces": {},
        "findings": [],
        "summary": {"findings": 0, "by_face": {}},
        "coverage": {"status": INCOMPLETE, "reasons": []},
    }


def _who(side: dict[str, Any]) -> str:
    text = f"{side['net'] or '(no net)'} {side['kind']}"
    if side["component"]:
        text += f" {side['component']}"
        if side["pad"]:
            text += f"/{side['pad']}"
    return text


def _mm(value: float) -> str:
    """A millimetre to 5 decimals without trailing zeros: ``110.5``, ``62.28702``."""
    return f"{value:.5f}".rstrip("0").rstrip(".")


def _describe_finding(row: dict[str, Any]) -> str:
    (ax, ay), (bx, by) = row["closest_points_mm"]
    return (
        f"{row['face']} {row['layer']}: {_who(row['a'])} to {_who(row['b'])}: "
        f"{row['nominal_gap_mm']:.5f} mm nominal, {row['bound_mm']:.5f} mm bound "
        f"< {row['target_mm']:g} mm between ({_mm(ax)}, {_mm(ay)}) and ({_mm(bx)}, {_mm(by)})"
    )


def _details(data: dict[str, Any]) -> str:
    """The listing ``kct export`` prints for a non-OK result.

    Each face line carries its coverage reason by name, so what ``data`` says
    can be found in the console output too.
    """
    parts: list[str] = []
    for face, info in data["faces"].items():
        if MISSING_ARTWORK in info["reasons"]:
            parts.append(
                f"{face} {info['layer']}: not measured ({MISSING_ARTWORK}: {info['detail']})"
            )
            continue
        text = (
            f"{face} {info['layer']}: {info['attributed']} attributed object(s), "
            f"{info['candidate_pairs']} different-net pair(s) within reach, "
            f"{info['findings']} below target"
        )
        if UNATTRIBUTED_COPPER in info["reasons"]:
            text += (
                f" ({UNATTRIBUTED_COPPER}: {info['unattributed_in_reach']} object(s) within reach)"
            )
        parts.append(text)
    rows: list[dict[str, Any]] = data["findings"]
    parts.extend(_describe_finding(row) for row in rows[:_DETAIL_ROWS])
    if len(rows) > _DETAIL_ROWS:
        parts.append(f"... and {len(rows) - _DETAIL_ROWS} more in data.findings")
    return "; ".join(parts)


def _finish(data: dict[str, Any]) -> PreflightResult:
    """Turn a measured or unmeasured record into the appended preflight result."""
    findings: list[dict[str, Any]] = data["findings"]
    reasons: list[str] = data["coverage"]["reasons"]
    model = data["model"]
    unmeasured = all(MISSING_ARTWORK in info["reasons"] for info in data["faces"].values())
    if unmeasured:
        message = f"Exposed space screen not measured ({', '.join(reasons)})"
    else:
        target = (
            f"the {model['target_mm']:g} mm target at a "
            f"{model['space_reduction_pct']:g}% conductor-space reduction"
        )
        if findings:
            noun = "gap" + ("" if len(findings) == 1 else "s")
            verb = "falls" if len(findings) == 1 else "fall"
            message = (
                f"Exposed space screen: {len(findings)} different-net {noun} on the shipped "
                f"copper {verb} below {target} (a layout target, not an insulation verdict)"
            )
        else:
            message = (
                "Exposed space screen: no different-net gap on the shipped copper falls below "
                f"{target} (a layout target, not an insulation verdict)"
            )
        message += (
            f" (coverage incomplete: {', '.join(reasons)})" if reasons else " (coverage complete)"
        )
    status: Literal["OK", "WARN"] = "WARN" if reasons or findings else "OK"
    return PreflightResult(CHECK_NAME, status, message, _details(data), data)


def unmeasured_exposed_space_screen(
    reasons: Iterable[str],
    spec: SpaceReduction,
    *,
    archive_name: str | None = None,
    archive_sha256: str | None = None,
    plot_origin_mm: tuple[float, float] = (0.0, 0.0),
) -> PreflightResult:
    """The result for an export whose archive could not be measured at all.

    Args:
        reasons: Why nothing was measured (``archive_missing``, ``archive_unreadable``).
        spec: The opt-in specification, recorded with the result.
        archive_name: Bundle-relative archive name, when it is known.
        archive_sha256: SHA-256 of the archive, when it was hashed.
        plot_origin_mm: Where the export's plot put its origin, in the sheet frame.

    Returns:
        A ``WARN`` result whose faces are unmeasured and whose coverage is incomplete.
    """
    origin = _origin(plot_origin_mm)
    data = _record(spec, archive_name, archive_sha256, origin)
    detail = "; ".join(reasons)
    for layer in LAYERS:
        measurement = _measure_face(_Copper(layer, problem=detail), spec, origin)
        data["faces"][FACE_OF[layer]] = measurement.record()
    data["coverage"] = {
        "status": INCOMPLETE,
        "reasons": [f"{layer}:{MISSING_ARTWORK}" for layer in LAYERS],
    }
    return _finish(data)


def measure_exposed_space_screen(
    archive: str | Path | Mapping[str, str] | zipfile.ZipFile | None,
    spec: SpaceReduction,
    *,
    plot_origin_mm: tuple[float, float] = (0.0, 0.0),
    archive_name: str | None = None,
    archive_sha256: str | None = None,
) -> PreflightResult:
    """Measure the shipped archive's exposed copper against ``spec``.

    Args:
        archive: The Gerber ZIP the package will ship, a directory holding the
            same members loose, a mapping of member names to their text, or
            ``None`` for a package with no Gerbers.
        spec: The sourced reduction and target; see :class:`SpaceReduction`.
        plot_origin_mm: Where kicad-cli put the plot's origin in the sheet
            frame (``--use-drill-file-origin`` shifts the artwork by the
            board's aux origin). Only the reported locations depend on it.
        archive_name: Bundle-relative archive name for the record; defaults to
            the file's own name.
        archive_sha256: Archive digest for the record when ``archive`` is not
            a file (a mapping or an open ZIP carries none of its own).

    Returns:
        The ``exposed_space_screen`` result to append to ``preflight_results``.
    """
    origin = _origin(plot_origin_mm)
    source = Path(archive) if isinstance(archive, (str, Path)) else None
    data = _record(
        spec, archive_name or (source.name if source is not None else None), None, origin
    )
    problem = None
    payloads: dict[str, tuple[bytes, str | None]] = {}
    try:
        payloads, digest = _member_bytes(archive)
        data["archive_sha256"] = archive_sha256 or digest
    except (OSError, zipfile.BadZipFile) as exc:
        problem = f"Gerber archive unreadable: {exc}"
    coppers = (
        {layer: _Copper(layer, problem=problem) for layer in LAYERS}
        if problem
        else _load_copper(payloads)
    )
    reasons: list[str] = []
    for layer in LAYERS:
        measurement = _measure_face(coppers[layer], spec, origin)
        data["faces"][FACE_OF[layer]] = measurement.record()
        data["findings"].extend(measurement.findings)
        reasons.extend(f"{layer}:{reason}" for reason in data["faces"][FACE_OF[layer]]["reasons"])
    data["findings"].sort(
        key=lambda row: (
            LAYERS.index(row["layer"]),
            row["nominal_gap_mm"],
            row["net_a"] or "",
            row["net_b"] or "",
            row["closest_points_mm"],
        )
    )
    data["summary"] = {
        "findings": len(data["findings"]),
        "by_face": {face: info["findings"] for face, info in data["faces"].items()},
    }
    data["coverage"] = {"status": INCOMPLETE if reasons else COMPLETE, "reasons": list(reasons)}
    return _finish(data)
