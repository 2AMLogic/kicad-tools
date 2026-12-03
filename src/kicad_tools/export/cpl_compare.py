"""Compare a proposed CPL export with a previous assembly package (issue #11163).

A CPL angle is ``(KiCad angle + correction) % 360``.  Between two revisions of
a board the exported angle can therefore move for two very different reasons:
the part was rotated on the board (a genuine change in assembly orientation),
or the correction that resolved for it changed -- a renamed footprint no
longer matches the shipped ``SOT-23*`` glob, a project ``by_lcsc`` override
was added, a catalog calibration was removed.  The export on its own lists the
latter placements only as "unreviewed"; nothing shows that the angle moved
against the package that was actually ordered.

:func:`compare_cpl_rotations` compares the CPL a board *would* export
(re-derived from the ``.kicad_pcb`` with the current sidecar and shipped
tables, through the same filters and formatter as
:func:`kicad_tools.export.assembly.review_cpl_rotations`) with a previous
package, per retained designator, and attributes each angle change to the
placement or to the correction using whatever the previous package still
proves:

* ``cpl_<mfr>.csv`` -- always required; angles, footprint names, sides.
* ``bom_<mfr>.csv`` -- the catalog part per designator, so a part replacement
  is kept apart from the same device.
* ``readiness.json`` ``cpl_rotations`` block -- the saved correction record
  (source and degrees per reference).
* ``previous_pcb`` -- the previous numbered-pad frame.  Pad centres, not land
  sizes, define the frame, so narrower lands that keep their pad centres stay
  comparable; a footprint whose pads were redrawn rotated inside the library
  is reported as such.

A rigid rotation and translation of the whole placement set (the board was
turned on the sheet, the aux origin moved) is fitted from the retained
positions and removed before any angle is judged, so a board rotation is not
read as every part having turned.  An unavailable prior value stays unknown
and is named in the limitations.

The physical assembly orientation of a part is still only established by the
assembler's own placement preview for that part; this comparison detects
cross-revision drift in the exported numbers.  Nothing here writes to either
package.
"""

from __future__ import annotations

import csv
import json
import math
import re
import statistics
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..core.geometry import rotate_pad_offset
from .assembly import profile_rotation_corrections
from .pnp import (
    PnPExportConfig,
    _aux_origin_of,
    _ref_sort_key,
    extract_placements,
    get_pnp_formatter,
)
from .rotation_overrides import (
    RotationOverrides,
    discover_rotation_overrides,
    load_rotation_overrides,
    normalize_lcsc,
    resolve_rotation_correction,
)

if TYPE_CHECKING:
    from ..schema.pcb import PCB

ANGLE_TOL = 0.1
"""Degrees within which a change is at or below the CPL's written resolution."""
FRAME_TOL = 0.01
"""Millimetres within which numbered-pad centres did not move."""
MOVE_TOL = 0.01
"""Millimetres within which a placement follows the rigid board transform."""
_MIN_SEGMENT_MM = 0.5
"""Shortest placement pair whose direction estimates the board rotation."""

STATUS_UNCHANGED = "unchanged"
STATUS_ORIENTATION_CHANGED = "orientation_changed"
STATUS_ANGLE_DRIFT = "angle_drift"
STATUS_PIN_FRAME_CHANGED = "pin_frame_changed"
STATUS_ANGLE_CHANGED = "angle_changed"
STATUS_SIDE_CHANGED = "side_changed"

REVIEW_STATUSES = frozenset({STATUS_ANGLE_DRIFT, STATUS_ANGLE_CHANGED, STATUS_PIN_FRAME_CHANGED})
"""An exported angle moved without an established orientation change."""

SOURCE_LABELS = {
    "by_reference": "project override by reference",
    "by_lcsc": "project override by part",
    "catalog_lcsc": "shipped catalog calibration",
    "footprint_glob": "footprint table",
}


class CplCompareError(ValueError):
    """The previous package could not be read."""


def normalise_degrees(degrees: float) -> float:
    """Map an angle onto ``(-180, 180]`` so ``0`` and ``360`` compare equal."""
    return -(((-degrees + 180.0) % 360.0) - 180.0) + 0.0


def _tenths(degrees: float) -> float:
    """An angle at the CPL's written resolution (``%.1f``)."""
    return round(degrees * 10.0) / 10.0


def _signed(degrees: float) -> str:
    return f"{normalise_degrees(degrees):+.1f}"


@dataclass(frozen=True)
class Correction:
    """One placement's resolved correction; a ``None`` source means nothing matched."""

    degrees: float
    source: str | None

    def describe(self) -> str:
        if self.source is None:
            return "none"
        return f"{SOURCE_LABELS.get(self.source, self.source)} {self.degrees:+g}"

    def to_dict(self) -> dict[str, Any]:
        return {"degrees": self.degrees, "source": self.source}


@dataclass(frozen=True)
class ComparedPlacement:
    """One designator's row on one side of the comparison."""

    angle: float
    footprint: str
    lcsc: str
    correction: Correction | None
    position: tuple[float, float] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "angle": self.angle,
            "footprint": self.footprint,
            "lcsc": self.lcsc or None,
            "correction": None if self.correction is None else self.correction.to_dict(),
            "position": None if self.position is None else [round(v, 4) for v in self.position],
        }


@dataclass
class RotationChange:
    """What changed for one retained designator, and what establishes it."""

    reference: str
    layer: str
    previous: ComparedPlacement
    proposed: ComparedPlacement
    angle_change: float
    """Normalised exported-angle change with the board rotation removed."""
    status: str
    source_changed: bool | None = None
    """``None`` when the previous correction source is not on record."""
    footprint_changed: bool = False
    pin_frame_rotation: float | None = None
    """How far the numbered pads turned on the board; ``None`` when unknown."""
    local_frame_rotation: float | None = None
    """How far the pads are drawn rotated inside the proposed footprint."""
    kicad_angle_change: float | None = None
    """Placement (pre-correction) angle change when the previous side proves it."""
    moved: bool | None = None
    """Position not explained by the rigid board transform; ``None`` if undetermined."""
    notes: list[str] = field(default_factory=list)

    @property
    def same_part(self) -> bool | None:
        """``None`` when either side's catalog part is unknown."""
        if not self.previous.lcsc or not self.proposed.lcsc:
            return None
        return self.previous.lcsc == self.proposed.lcsc

    @property
    def needs_review(self) -> bool:
        if (
            self.status == STATUS_SIDE_CHANGED
            and self.source_changed
            and _tenths(self.angle_change)
        ):
            # A flip prevents comparing pin frames, but both correction values are
            # still in the same CPL convention. A usable sparse record omits zeroes.
            previous = self.previous.correction.degrees if self.previous.correction else 0.0
            proposed = self.proposed.correction
            return (
                proposed is not None
                and _tenths(normalise_degrees(proposed.degrees - previous)) != 0
            )
        return self.status in REVIEW_STATUSES

    def to_dict(self) -> dict[str, Any]:
        return {
            "reference": self.reference,
            "layer": self.layer,
            "same_part": self.same_part,
            "previous": self.previous.to_dict(),
            "proposed": self.proposed.to_dict(),
            "angle_change": self.angle_change,
            "status": self.status,
            "needs_review": self.needs_review,
            "source_changed": self.source_changed,
            "footprint_changed": self.footprint_changed,
            "pin_frame_rotation": self.pin_frame_rotation,
            "local_frame_rotation": self.local_frame_rotation,
            "kicad_angle_change": self.kicad_angle_change,
            "moved": self.moved,
            "notes": list(self.notes),
        }


@dataclass
class CplRotationComparison:
    """Result of :func:`compare_cpl_rotations`."""

    proposed_pcb: Path
    manufacturer: str
    sidecar: Path | None
    sidecar_sha256: str | None
    previous_cpl: Path
    previous_bom: Path | None = None
    previous_record: Path | None = None
    previous_pcb: Path | None = None
    board_rotation: float | None = None
    """Rigid rotation of the retained placement set; ``None`` when not established."""
    board_translation: tuple[float, float] | None = None
    moved: list[str] = field(default_factory=list)
    same_part: list[RotationChange] = field(default_factory=list)
    part_replaced: list[RotationChange] = field(default_factory=list)
    unknown_part: list[RotationChange] = field(default_factory=list)
    unchanged: int = 0
    added: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    limitations: list[str] = field(default_factory=list)

    @property
    def retained(self) -> int:
        listed = sum(
            len(group) for group in (self.same_part, self.part_replaced, self.unknown_part)
        )
        return listed + self.unchanged

    @property
    def needs_review(self) -> bool:
        """An exported angle moved without an established orientation change."""
        return any(
            row.needs_review
            for group in (self.same_part, self.part_replaced, self.unknown_part)
            for row in group
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "proposed_pcb": str(self.proposed_pcb),
            "manufacturer": self.manufacturer,
            "sidecar": None if self.sidecar is None else str(self.sidecar),
            "sidecar_sha256": self.sidecar_sha256,
            "previous_cpl": str(self.previous_cpl),
            "previous_bom": None if self.previous_bom is None else str(self.previous_bom),
            "previous_record": None if self.previous_record is None else str(self.previous_record),
            "previous_pcb": None if self.previous_pcb is None else str(self.previous_pcb),
            "retained": self.retained,
            "unchanged": self.unchanged,
            "added": list(self.added),
            "removed": list(self.removed),
            "board_rotation": self.board_rotation,
            "board_translation": None
            if self.board_translation is None
            else [round(v, 4) for v in self.board_translation],
            "moved": list(self.moved),
            "same_part": [row.to_dict() for row in self.same_part],
            "part_replaced": [row.to_dict() for row in self.part_replaced],
            "unknown_part": [row.to_dict() for row in self.unknown_part],
            "limitations": list(self.limitations),
            "needs_review": self.needs_review,
        }

    def summary_lines(self) -> list[str]:
        """Human-readable report (unindented lines)."""
        if self.sidecar is not None and self.sidecar_sha256:
            sidecar = f"{self.sidecar.name} (sha256 {self.sidecar_sha256[:12]})"
        else:
            sidecar = "no sidecar"
        found = [
            label
            for label, source in (
                ("BOM", self.previous_bom),
                ("correction record", self.previous_record),
                ("PCB", self.previous_pcb),
            )
            if source is not None
        ]
        lines = [
            f"CPL rotation comparison ({self.manufacturer})",
            f"  proposed:  {self.proposed_pcb.name} with {sidecar}",
            f"  previous:  {self.previous_cpl}"
            + (f" (also found: {', '.join(found)})" if found else " (CSV only)"),
            f"  retained {self.retained} placement(s), {self.unchanged} unchanged; "
            f"{len(self.added)} added, {len(self.removed)} removed",
        ]
        if self.board_rotation is None:
            lines.append("  board rotation of the retained placements: not established")
        else:
            motion = []
            translation = self.board_translation or (0.0, 0.0)
            if self.board_rotation != 0.0 or math.hypot(*translation) > MOVE_TOL:
                motion.append(f"{self.board_rotation:.1f} deg")
                motion.append(f"translation ({translation[0]:.4f}, {translation[1]:.4f}) mm")
            if self.moved:
                motion.append(f"moved relative to the others: {', '.join(self.moved)}")
            lines.append(
                "  board rotation of the retained placements: "
                + ("; ".join(motion) if motion else "none")
            )
        for title, group in (
            ("Same catalog part", self.same_part),
            ("Part replaced (different catalog part)", self.part_replaced),
            ("Catalog part not established", self.unknown_part),
        ):
            if not group:
                continue
            lines.append(f"  {title} -- {len(group)} placement(s):")
            for row in group:
                lines.extend(f"    {line}" for line in _describe(row))
        if self.limitations:
            lines.append("  Limitations:")
            lines.extend(f"    - {line}" for line in self.limitations)
        return lines


def _describe(row: RotationChange) -> list[str]:
    part = row.proposed.lcsc or row.previous.lcsc or "part unknown"
    lines = [
        f"{row.reference}  {row.layer or '?'}  {part}  "
        f"angle {row.previous.angle:.1f} -> {row.proposed.angle:.1f}  [{row.status}]"
    ]
    if row.footprint_changed:
        lines.append(f"      footprint: {row.previous.footprint} -> {row.proposed.footprint}")
    before = row.previous.correction.describe() if row.previous.correction else "not on record"
    after = row.proposed.correction.describe() if row.proposed.correction else "none"
    lines.append(f"      correction: {before} -> {after}")
    if row.moved:
        lines.append("      position moved relative to the other placements")
    lines.extend(f"      {note}" for note in row.notes)
    return lines


# --------------------------------------------------------------------------
# Geometry
# --------------------------------------------------------------------------


def _centroid(points: Iterable[tuple[float, float]]) -> tuple[float, float]:
    xs = [x for x, _ in points]
    ys = [y for _, y in points]
    return sum(xs) / len(xs), sum(ys) / len(ys)


def _frame_rotation(
    before: dict[str, tuple[float, float]],
    after: dict[str, tuple[float, float]],
) -> tuple[float, bool] | None:
    """Rotation (KiCad convention) taking pad frame *before* onto *after*.

    Returns ``(degrees, preserved)`` where ``preserved`` means the numbered
    pads are one frame rigidly moved (every centre within :data:`FRAME_TOL`
    after the rotation).  ``None`` when the frames do not share at least two
    numbered pads, so no orientation is defined.
    """
    if len(before) < 2 or set(before) != set(after):
        return None
    bx, by = _centroid(before.values())
    ax, ay = _centroid(after.values())
    cross = 0.0
    dot = 0.0
    for number, (x, y) in before.items():
        vx, vy = x - bx, y - by
        wx, wy = after[number][0] - ax, after[number][1] - ay
        cross += vx * wy - vy * wx
        dot += vx * wx + vy * wy
    if cross == 0.0 and dot == 0.0:
        return None
    degrees = normalise_degrees(-math.degrees(math.atan2(cross, dot)))
    if abs(degrees) < 1e-9:
        degrees = 0.0
    preserved = True
    for number, (x, y) in before.items():
        rx, ry = rotate_pad_offset(x - bx, y - by, degrees)
        if math.hypot(rx - (after[number][0] - ax), ry - (after[number][1] - ay)) > FRAME_TOL:
            preserved = False
    return degrees, preserved


def _ccw(x: float, y: float, degrees: float) -> tuple[float, float]:
    angle = math.radians(degrees)
    return x * math.cos(angle) - y * math.sin(angle), x * math.sin(angle) + y * math.cos(angle)


def _rigid_transform(
    pairs: list[tuple[tuple[float, float], tuple[float, float]]],
) -> tuple[float, tuple[float, float], list[int]] | None:
    """Rigid motion taking the previous CPL positions onto the proposed ones.

    CPL coordinates are Y up, in which a KiCad rotation of *R* appears as a
    counter-clockwise turn of *R*, so the returned angle is already in the
    KiCad convention.  The angle is the mode over every pair of placements
    long enough to measure, so a part that moved on its own does not sway it.
    Returns ``(rotation, translation, inlier indexes)``.
    """
    candidates: list[float] = []
    for i, ((px, py), (sx, sy)) in enumerate(pairs):
        for (qx, qy), (tx, ty) in pairs[i + 1 :]:
            vx, vy = qx - px, qy - py
            wx, wy = tx - sx, ty - sy
            if math.hypot(vx, vy) < _MIN_SEGMENT_MM or math.hypot(wx, wy) < _MIN_SEGMENT_MM:
                continue
            candidates.append(math.degrees(math.atan2(vx * wy - vy * wx, vx * wx + vy * wy)))
    if not candidates:
        return None
    candidates.sort()
    extended = candidates + [c + 360.0 for c in candidates]
    best_start, best_count, j = candidates[0], 0, 0
    for i, start in enumerate(candidates):
        while j < len(extended) and extended[j] <= start + ANGLE_TOL:
            j += 1
        if j - i > best_count:
            best_start, best_count = start, j - i
    members = [c for c in extended if best_start <= c <= best_start + ANGLE_TOL]
    rotation = normalise_degrees(sum(members) / len(members))
    shifts = []
    for (px, py), (qx, qy) in pairs:
        rx, ry = _ccw(px, py, rotation)
        shifts.append((qx - rx, qy - ry))
    translation = (
        statistics.median(sx for sx, _ in shifts),
        statistics.median(sy for _, sy in shifts),
    )
    inliers = [
        i
        for i, (sx, sy) in enumerate(shifts)
        if math.hypot(sx - translation[0], sy - translation[1]) <= MOVE_TOL
    ]
    return rotation, translation, inliers


# --------------------------------------------------------------------------
# Previous package readers
# --------------------------------------------------------------------------

_TOP = frozenset({"top", "t", "front", "f.cu"})
_BOTTOM = frozenset({"bottom", "b", "back", "b.cu"})


@dataclass
class _PreviousRow:
    reference: str
    angle: float
    footprint: str
    side: str
    position: tuple[float, float] | None
    lcsc: str = ""
    correction: Correction | None = None


@dataclass(frozen=True)
class _Record:
    path: Path
    corrections: dict[str, Correction]


def _read_csv(path: Path) -> tuple[list[str], list[dict[str, str]]]:
    try:
        with open(path, newline="", encoding="utf-8-sig") as fh:
            reader = csv.DictReader(fh)
            header = [h.strip().lower() for h in (reader.fieldnames or [])]
            rows = [
                {
                    (k or "").strip().lower(): (v or "").strip()
                    for k, v in row.items()
                    if k is not None
                }
                for row in reader
            ]
    except (OSError, UnicodeDecodeError, csv.Error) as exc:
        raise CplCompareError(f"cannot read {path}: {exc}") from exc
    return header, rows


def _column(header: list[str], names: tuple[str, ...]) -> int | None:
    return next((header.index(n) for n in names if n in header), None)


def _layer(value: str) -> str:
    lowered = value.lower()
    if lowered in _TOP:
        return "top"
    if lowered in _BOTTOM:
        return "bottom"
    return ""


def _parse_cpl(path: Path, *, delivered: bool = False) -> dict[str, _PreviousRow]:
    header, rows = _read_csv(path)
    ref_col = _column(header, ("designator", "reference", "ref"))
    rot_col = _column(header, ("rotation", "rot"))
    if ref_col is None or rot_col is None:
        raise CplCompareError(f"{path}: no designator/rotation columns in {header}")
    pkg_col = _column(header, ("package", "footprint"))
    layer_col = _column(header, ("layer", "side"))
    x_col = _column(header, ("mid x", "posx", "x"))
    y_col = _column(header, ("mid y", "posy", "y"))
    placements: dict[str, _PreviousRow] = {}
    for index, row in enumerate(rows):
        reference = row.get(header[ref_col], "")
        if delivered and (not reference or reference in placements):
            raise CplCompareError(f"{path}: empty or duplicate designator on row {index + 2}")
        if not reference:
            continue
        try:
            angle = float(row[header[rot_col]])
            if not math.isfinite(angle):
                raise ValueError("non-finite angle")
            if not delivered:
                angle = _tenths(angle)
            x = float(row[header[x_col]].removesuffix("mm")) if x_col is not None else None
            y = float(row[header[y_col]].removesuffix("mm")) if y_col is not None else None
        except (KeyError, ValueError) as exc:
            raise CplCompareError(f"{path}: row {index + 2} has no numeric angle: {exc}") from exc
        if delivered and (x is None or y is None or not all(map(math.isfinite, (x, y)))):
            raise CplCompareError(f"{path}: missing or non-finite CPL center for {reference}")
        placements[reference] = _PreviousRow(
            reference=reference,
            angle=angle,
            footprint=row.get(header[pkg_col], "") if pkg_col is not None else "",
            side=_layer(row.get(header[layer_col], "")) if layer_col is not None else "",
            position=(x, y) if x is not None and y is not None else None,
        )
    return placements


def _parse_bom(path: Path, *, delivered: bool = False) -> dict[str, str]:
    """Reference -> LCSC part from a JLCPCB-style BOM CSV."""
    header, rows = _read_csv(path)
    ref_col = next((i for i, h in enumerate(header) if h.startswith("designator")), None)
    lcsc_col = next((i for i, h in enumerate(header) if h.startswith("lcsc")), None)
    if ref_col is None or lcsc_col is None:
        if delivered:
            raise CplCompareError(f"{path}: expected Designator and LCSC part columns")
        return {}
    parts: dict[str, str] = {}
    for row in rows:
        designators, lcsc = row.get(header[ref_col], ""), row.get(header[lcsc_col], "")
        if lcsc:
            for reference in re.split(r"[,;\s]+", designators):
                if reference:
                    part = normalize_lcsc(lcsc)
                    if delivered and reference in parts and parts[reference] != part:
                        raise CplCompareError(f"{path}: conflicting BOM parts for {reference}")
                    parts[reference] = part
    return parts


def _read_record(path: Path) -> tuple[_Record | None, str | None]:
    """The saved ``cpl_rotations`` block, or the reason it was skipped."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CplCompareError(f"cannot read correction record {path}: {exc}") from exc
    block = data.get("cpl_rotations") if isinstance(data, dict) else None
    if not isinstance(block, dict):
        return None, None
    skipped = block.get("rederivation_skipped")
    if isinstance(skipped, str):
        return None, skipped
    corrections: dict[str, Correction] = {}
    for entry in block.get("applied") or []:
        if isinstance(entry, dict) and isinstance(entry.get("reference"), str):
            source = entry.get("source")
            try:
                degrees = float(entry.get("degrees") or 0.0)
            except (TypeError, ValueError):
                continue
            corrections[entry["reference"]] = Correction(
                degrees, source if isinstance(source, str) else None
            )
    for entry in block.get("unreviewed") or []:
        if isinstance(entry, dict) and isinstance(entry.get("reference"), str):
            corrections[entry["reference"]] = Correction(0.0, None)
    return _Record(path, corrections), None


@dataclass(frozen=True)
class _Frame:
    """A footprint's numbered pads and placement as one revision stored them."""

    kicad_angle: float
    side: str
    on_board: dict[str, tuple[float, float]]
    local: dict[str, tuple[float, float]]


def _pad_frames(board: PCB) -> dict[str, _Frame]:
    """Reference -> numbered-pad frame (``local`` is empty for pad-less footprints)."""
    frames: dict[str, _Frame] = {}
    for fp in board.footprints:
        local = {
            pad.number: (float(pad.position[0]), float(pad.position[1]))
            for pad in fp.pads
            if pad.number
        }
        ox, oy = fp.sheet_position
        on_board = {}
        for number, (lx, ly) in local.items():
            rx, ry = rotate_pad_offset(lx, ly, fp.rotation)
            on_board[number] = (ox + rx, oy + ry)
        frames[fp.reference] = _Frame(
            kicad_angle=float(fp.rotation),
            side="bottom" if fp.layer == "B.Cu" else "top",
            on_board=on_board,
            local=local,
        )
    return frames


def _same_footprint(before: str, after: str) -> bool:
    """Equal names, allowing the bare and ``Library:``-qualified forms of one name."""
    if before == after:
        return True
    if (":" in before) == (":" in after):
        return False
    return before.rpartition(":")[2] == after.rpartition(":")[2]


# --------------------------------------------------------------------------
# Comparison
# --------------------------------------------------------------------------


def _find_previous_cpl(previous: Path, fab_family: str) -> Path:
    if previous.is_file():
        return previous
    if not previous.is_dir():
        raise CplCompareError(f"previous package not found: {previous}")
    named = previous / f"cpl_{fab_family}.csv"
    if named.is_file():
        return named
    return next(iter(sorted(previous.glob("cpl*.csv"))), named)


def _find_previous_bom(previous: Path, fab_family: str) -> Path | None:
    if previous.is_file():
        previous = previous.parent
    named = previous / f"bom_{fab_family}.csv"
    if named.is_file():
        return named
    return next(iter(sorted(previous.glob("bom*.csv"))), None)


def _find_record(previous: Path) -> Path | None:
    if previous.is_file():
        previous = previous.parent
    for candidate in (previous / "readiness.json", previous.parent / "readiness.json"):
        if candidate.is_file():
            return candidate
    return None


def _reportable(row: RotationChange) -> bool:
    if row.same_part is False:
        return True
    return row.status != STATUS_UNCHANGED or row.source_changed is True


def _status_and_frames(
    previous_side: str,
    proposed_side: str,
    relative_change: float,
    board_rotation: float | None,
    previous_frame: _Frame | None,
    proposed_frame: _Frame | None,
) -> tuple[str, float | None, float | None]:
    """``(status, pin_frame_rotation, local_frame_rotation)``.

    ``pin_frame_rotation`` is how far the numbered pads turned on the board
    with the board rotation removed; ``local_frame_rotation`` is how far the
    proposed footprint draws those pads rotated inside its own library frame.
    """
    if previous_side and proposed_side and previous_side != proposed_side:
        return STATUS_SIDE_CHANGED, None, None
    if relative_change == 0.0:
        return STATUS_UNCHANGED, None, None
    if previous_frame is None or proposed_frame is None:
        return STATUS_ANGLE_CHANGED, None, None
    board = _frame_rotation(previous_frame.on_board, proposed_frame.on_board)
    if board is None:
        return STATUS_ANGLE_CHANGED, None, None
    turn, preserved = board
    turn = normalise_degrees(turn - (board_rotation or 0.0))
    if not preserved:
        return STATUS_PIN_FRAME_CHANGED, turn, None
    if abs(normalise_degrees(relative_change - turn)) <= ANGLE_TOL:
        status = STATUS_ORIENTATION_CHANGED
    else:
        status = STATUS_ANGLE_DRIFT
    local = _frame_rotation(previous_frame.local, proposed_frame.local)
    return status, turn, (local[0] if local is not None and local[1] else None)


def compare_cpl_rotations(
    pcb: str | Path,
    previous: str | Path,
    *,
    manufacturer: str = "jlcpcb",
    previous_pcb: str | Path | None = None,
    bom: str | Path | None = None,
    overrides_path: str | Path | None = None,
    no_rotation_overrides: bool = False,
    pnp_config: PnPExportConfig | None = None,
) -> CplRotationComparison:
    """Compare the CPL *pcb* would export with the *previous* package.

    Args:
        pcb: The proposed ``.kicad_pcb``.  Its CPL is re-derived here with the
            sidecar next to it and the shipped tables, through the same
            placement filters and formatter as the export.
        previous: The previous package directory (``cpl_<mfr>.csv`` plus,
            optionally, ``bom_<mfr>.csv`` and ``readiness.json``), or a CPL CSV.
        manufacturer: Manufacturer ID or capability tier of both packages.
        previous_pcb: The previous revision's ``.kicad_pcb``; supplies the
            previous numbered-pad frames and placement angles.
        bom: The proposed package's BOM CSV (reference -> LCSC); the
            footprint's own LCSC property is the fallback, as in the export.
        overrides_path: Explicit ``cpl_rotations.yaml``; ``None`` discovers it.
        no_rotation_overrides: Ignore any sidecar for the proposed side.
        pnp_config: Explicit PnP config; ``None`` takes the fab's defaults.

    Raises:
        CplCompareError: the previous CPL is missing or unparsable, or the
            correction record cannot be read.
        RotationOverridesError: the proposed side's sidecar is invalid.
    """
    from ..manufacturers import get_fab_family
    from ..schema.pcb import PCB

    pcb_path = Path(pcb)
    manufacturer = manufacturer.lower()
    fab_family = get_fab_family(manufacturer)
    previous_dir = Path(previous)
    previous_cpl = _find_previous_cpl(previous_dir, fab_family)
    if not previous_cpl.is_file():
        raise CplCompareError(f"previous CPL not found: {previous_cpl}")

    previous_rows = _parse_cpl(previous_cpl)
    previous_bom = _find_previous_bom(previous_dir, fab_family)
    if previous_bom is not None:
        parts = _parse_bom(previous_bom)
        for reference, previous_row in previous_rows.items():
            previous_row.lcsc = parts.get(reference, "")
    record_path = _find_record(previous_dir)
    record: _Record | None = None
    record_skipped: str | None = None
    if record_path is not None:
        record, record_skipped = _read_record(record_path)

    sidecar: Path | None = None
    if not no_rotation_overrides:
        sidecar = Path(overrides_path) if overrides_path else discover_rotation_overrides(pcb_path)
    overrides: RotationOverrides | None = load_rotation_overrides(sidecar) if sidecar else None
    board = PCB.load(str(pcb_path))
    corrections = profile_rotation_corrections(manufacturer)
    formatter = get_pnp_formatter(fab_family, pnp_config, corrections, overrides)
    lcsc_by_reference = _parse_bom(Path(bom)) if bom is not None else None
    placements = formatter.filter_placements(
        extract_placements(
            list(board.footprints), formatter.config, _aux_origin_of(board.setup), lcsc_by_reference
        )
    )
    proposed_frames = _pad_frames(board)
    previous_frames = _pad_frames(PCB.load(str(previous_pcb))) if previous_pcb is not None else {}

    proposed: dict[str, ComparedPlacement] = {}
    proposed_meta: dict[str, tuple[str, float]] = {}
    for placement in placements:
        transformed = formatter.apply_transforms(placement)
        degrees, source = resolve_rotation_correction(
            placement, corrections, overrides, formatter.catalog_corrections
        )
        proposed[placement.reference] = ComparedPlacement(
            angle=_tenths(transformed.rotation),
            footprint=placement.footprint,
            lcsc=normalize_lcsc(placement.lcsc),
            correction=Correction(degrees, source),
            position=(transformed.x, transformed.y),
        )
        proposed_meta[placement.reference] = (
            "bottom" if placement.layer == "B.Cu" else "top",
            float(placement.rotation),
        )

    comparison = CplRotationComparison(
        proposed_pcb=pcb_path,
        manufacturer=manufacturer,
        sidecar=sidecar,
        sidecar_sha256=overrides.sha256 if overrides is not None else None,
        previous_cpl=previous_cpl,
        previous_bom=previous_bom,
        previous_record=record.path if record is not None else None,
        previous_pcb=Path(previous_pcb) if previous_pcb is not None else None,
    )
    if previous_bom is None:
        comparison.limitations.append(
            "Previous catalog parts are unknown (no BOM CSV beside the previous CPL): a part "
            "replacement cannot be told from the same device."
        )
    elif previous_rows and not any(row.lcsc for row in previous_rows.values()):
        comparison.limitations.append(
            "Previous catalog parts are unknown (the previous BOM supplied no LCSC numbers "
            "for the designators in the previous CPL)."
        )
    if record is None:
        reason = f" ({record_skipped})" if record_skipped else ""
        comparison.limitations.append(
            "Previous correction sources are unknown (no usable readiness.json correction "
            f"record){reason}: a correction change that restores the previous angle cannot "
            "be reported."
        )
    if previous_pcb is None:
        comparison.limitations.append(
            "Previous numbered-pad frames are unknown (no previous PCB): an angle change "
            "cannot be attributed to the part's orientation or to the correction."
        )

    retained = sorted((ref for ref in proposed if ref in previous_rows), key=_ref_sort_key)
    comparison.added = sorted(
        (ref for ref in proposed if ref not in previous_rows), key=_ref_sort_key
    )
    comparison.removed = sorted(
        (ref for ref in previous_rows if ref not in proposed), key=_ref_sort_key
    )

    positioned: list[tuple[str, tuple[float, float], tuple[float, float]]] = []
    for ref in retained:
        before_pos, after_pos = previous_rows[ref].position, proposed[ref].position
        if before_pos is not None and after_pos is not None:
            positioned.append((ref, before_pos, after_pos))
    rigid = _rigid_transform([(before, after) for _, before, after in positioned])
    positioned_refs = {ref for ref, _, _ in positioned}
    inliers: set[str] = set()
    board_rotation: float | None = None
    if rigid is not None and len(rigid[2]) >= 2 and 2 * len(rigid[2]) > len(positioned):
        board_rotation = rigid[0]
        comparison.board_rotation = board_rotation
        comparison.board_translation = rigid[1]
        inliers = {positioned[i][0] for i in rigid[2]}
        comparison.moved = [ref for ref, _, _ in positioned if ref not in inliers]
    elif retained:
        comparison.limitations.append(
            "Board rotation of the retained placements is not established (their positions are "
            "not one rigid motion of the previous package, or fewer than two have positions); "
            "angles are compared directly."
        )

    for ref in retained:
        moved = (
            ref in positioned_refs and ref not in inliers if board_rotation is not None else None
        )
        row = _compare_placement(
            previous_rows[ref],
            proposed[ref],
            proposed_meta[ref],
            record=record,
            previous_frame=previous_frames.get(ref),
            proposed_frame=proposed_frames.get(ref),
            board_rotation=board_rotation,
            moved=moved,
        )
        if not _reportable(row):
            comparison.unchanged += 1
        elif row.same_part is True:
            comparison.same_part.append(row)
        elif row.same_part is False:
            comparison.part_replaced.append(row)
        else:
            comparison.unknown_part.append(row)
    return comparison


def _compare_placement(
    previous_row: _PreviousRow,
    after: ComparedPlacement,
    proposed_meta: tuple[str, float],
    *,
    record: _Record | None,
    previous_frame: _Frame | None,
    proposed_frame: _Frame | None,
    board_rotation: float | None,
    moved: bool | None,
) -> RotationChange:
    """Attribute one retained placement's exported-angle change."""
    side, proposed_kicad = proposed_meta
    previous_correction = record.corrections.get(previous_row.reference) if record else None
    before = ComparedPlacement(
        angle=previous_row.angle,
        footprint=previous_row.footprint,
        lcsc=previous_row.lcsc,
        correction=previous_correction,
        position=previous_row.position,
    )
    delta = normalise_degrees(after.angle - before.angle)
    if board_rotation:
        relative = normalise_degrees(delta - board_rotation)
        unchanged = abs(relative) <= ANGLE_TOL
    else:
        relative = delta
        unchanged = relative == 0.0
    previous_side = previous_row.side or (previous_frame.side if previous_frame is not None else "")
    if previous_side and side and previous_side != side:
        status, pin_turn, local_turn = STATUS_SIDE_CHANGED, None, None
    elif unchanged:
        status, pin_turn, local_turn = STATUS_UNCHANGED, None, None
    else:
        status, pin_turn, local_turn = _status_and_frames(
            previous_side, side, relative, board_rotation, previous_frame, proposed_frame
        )
    after_correction = after.correction
    if record is None:
        source_changed: bool | None = None
    elif previous_correction is not None and after_correction is not None:
        source_changed = previous_correction != after_correction
    elif after_correction is None:
        source_changed = False
    else:
        # Not in the saved record: the record lists only non-zero or explicitly
        # keyed corrections, so flag only a correction that is now non-zero.
        source_changed = after_correction.degrees != 0
    if previous_frame is not None:
        previous_kicad: float | None = previous_frame.kicad_angle
    elif previous_correction is not None:
        previous_kicad = normalise_degrees(before.angle - previous_correction.degrees)
    else:
        previous_kicad = None
    notes: list[str] = []
    if status == STATUS_ANGLE_DRIFT and pin_turn is not None:
        if abs(pin_turn) <= ANGLE_TOL:
            notes.append(
                "the numbered pads did not turn on the board; the exported angle "
                f"changed {_signed(relative)} deg"
            )
        else:
            notes.append(
                f"the numbered pads turned {_signed(pin_turn)} deg on the board while the "
                f"exported angle changed {_signed(relative)} deg"
            )
    elif status == STATUS_ORIENTATION_CHANGED and pin_turn is not None:
        notes.append(
            f"the numbered pads turned {_signed(pin_turn)} deg on the board and the "
            "exported angle followed"
        )
    elif status == STATUS_PIN_FRAME_CHANGED:
        notes.append(
            "the numbered-pad geometry changed, so it cannot establish the reason "
            f"for the {_signed(relative)} deg change in the exported angle"
        )
    elif status == STATUS_SIDE_CHANGED:
        notes.append(
            f"moved from {previous_side} to {side}; the exported angle is not compared "
            "across the mirror"
        )
    if local_turn is not None and abs(local_turn) > ANGLE_TOL:
        notes.append(
            "the proposed footprint draws its numbered pads rotated "
            f"{_signed(local_turn)} deg inside its library frame"
        )
    if previous_kicad is not None:
        notes.append(
            f"KiCad placement angle {previous_kicad % 360:.1f} -> {proposed_kicad % 360:.1f}"
        )
    if status == STATUS_UNCHANGED and source_changed:
        notes.append("a different correction reproduces the previous angle")
    if not before.lcsc:
        notes.append("catalog part unknown on the previous side")
    if not after.lcsc:
        notes.append("catalog part unknown on the proposed side")
    return RotationChange(
        reference=previous_row.reference,
        layer=side or previous_side,
        previous=before,
        proposed=after,
        angle_change=relative,
        status=status,
        source_changed=source_changed,
        footprint_changed=not _same_footprint(before.footprint, after.footprint),
        pin_frame_rotation=pin_turn,
        local_frame_rotation=local_turn,
        kicad_angle_change=(
            normalise_degrees(proposed_kicad - previous_kicad)
            if previous_kicad is not None
            else None
        ),
        moved=moved,
        notes=notes,
    )
