"""Plated-hole inspection sites located on the shipped fabrication artwork (Issue #11453).

A first-article inspector measures each declared through-hole pair on the
exact artwork that was submitted for quotation. The CPL cannot locate those
holes -- it omits hand-installed parts and reports footprint centroids, not
individual bores -- and a sheet copied from a previous revision keeps the
right nominal pitch while pointing metres of translation away from the holes.
The opt-in ``plated_hole_inspection.csv`` answers that from the package
itself: ``kct export --plated-hole-inspection`` writes one row per declared
pair with its coordinates *as plotted*, the plated tool that drilled it, the
nominal pitch and the SHA-256 of every fabrication file the row was read
from. A standard export does not write it and its output is unchanged.

What is declared
    The project spec already declares checked through-hole pairs:
    ``bom_entries[].mounting_holes`` with a ``pitch`` (two pads) and
    ``bom_entries[].lead_pitch``. Every declared pair is one row, including
    hand-soldered and consigned parts the CPL omits; a footprint marked DNP
    on the board is skipped. A malformed declaration the spec loader dropped
    is kept as a ``review`` row, never silently lost. Rows are ordered by
    natural reference, then declaration kind, in the declared pad order.

How a pad is located
    Never from ``.kicad_pcb`` pad positions: those cannot show an artwork
    or drill shift, a missing X2 attribute or a stale archive. A pad is the
    ``flash`` plotted on an outer copper layer with exactly its X2 ``%TO.P``
    reference and pad number, taken at the exact flashed coordinate in the
    front-view frame (Y up, the frame of the drill files). Both faces must
    agree when both plot it. That coordinate is then joined to the round
    hits of every Excellon member within the drill file's own quantization
    plus the Gerber's; only a plated ``ComponentDrill`` / ``MechanicalDrill``
    satisfies the match. An unplated hit never does: a mounting hole is not
    a plated component hole. The reported coordinate and diameter are the
    drill file's -- the submitted fabrication data -- never the board's.

Review
    A row is ``ok`` only when both pads are uniquely matched and verified and
    the archive was read completely. Anything else is ``review`` with a
    specific reason and blank unresolved fields: copper the two faces
    disagree on, a missing or duplicated flash, no plated hit (a shifted
    drill, an offset drill, a routed slot), a duplicated or shared hit, a via
    drill alone, an unclassified tool, an unreadable copper layer or drill
    member. The finished measurements (``actual_*``) and the inspector's
    notes stay blank for the inspector. The preflight result is ``OK`` or
    ``WARN`` and never ``FAIL``: an inspection sheet does not block an export.

Record
    ``PreflightResult.data`` is the dictionary below, serialized as-is by
    ``kct export --format json`` and ``manifest.json``; ``render_inspection_csv``
    writes ``columns`` and ``rows`` as the CSV::

        {
          "schema_version": 1,
          "archive": "gerbers/gerbers.zip", "archive_sha256": "...",
          "board_revision": "B",
          "frame": {"units": "mm", "view": "front_y_up", "origin": "aux_axis_origin"},
          "columns": [...],
          "rows": [{"board_revision": "B", "designator": "C1", "declaration": "mounting_holes",
                    "pad_1": "1", "pad_2": "2", "units": "mm", "view": "front_y_up",
                    "origin": "aux_axis_origin",
                    "pad_1_x_mm": "80.7500", "pad_1_y_mm": "-35.5000",
                    "pad_1_drill_diameter_mm": "1.6500",
                    "pad_2_x_mm": "73.2500", "pad_2_y_mm": "-35.5000",
                    "pad_2_drill_diameter_mm": "1.6500", "nominal_pitch_mm": "7.5000",
                    "status": "ok", "review_reason": "",
                    "gerber_archive_sha256": "...", "drill_file": "board-PTH.drl",
                    "drill_sha256": "...", "f_cu_sha256": "...", "b_cu_sha256": "...",
                    "actual_pad_1_diameter_mm": "", "actual_pad_2_diameter_mm": "",
                    "actual_pitch_mm": "", "inspector_notes": ""}],
          "summary": {"declared": 1, "ok": 1, "review": 0},
          "coverage": {"status": "complete", "reasons": []}
        }
"""

from __future__ import annotations

import csv
import hashlib
import io
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from zipfile import ZipFile

from .drill_via_match import DrillHit, ParsedDrill, _PointIndex, parse_excellon
from .exposed_space_screen import (
    COMPLETE,
    INCOMPLETE,
    LAYERS,
    MISSING_ARTWORK,
    _Copper,
    _load_copper,
    _member_bytes,
)
from .preflight import PreflightResult
from .via_land_overlap import _DRILL_SUFFIXES, _member_name, _natural, _origin_name

if TYPE_CHECKING:
    from ..spec.schema import ProjectSpec
    from .bom_spec_overlay import AssemblySpecErrors

CHECK_NAME = "plated_hole_inspection"
SCHEMA_VERSION = 1

#: The two spec declarations that name a checked through-hole pair.
MOUNTING_HOLES = "mounting_holes"
LEAD_PITCH = "lead_pitch"
DECLARATIONS = (MOUNTING_HOLES, LEAD_PITCH)

OK: Literal["ok"] = "ok"
REVIEW: Literal["review"] = "review"

UNITS = "mm"
VIEW = "front_y_up"

COLUMNS: tuple[str, ...] = (
    "board_revision",
    "designator",
    "declaration",
    "pad_1",
    "pad_2",
    "units",
    "view",
    "origin",
    "pad_1_x_mm",
    "pad_1_y_mm",
    "pad_1_drill_diameter_mm",
    "pad_2_x_mm",
    "pad_2_y_mm",
    "pad_2_drill_diameter_mm",
    "nominal_pitch_mm",
    "status",
    "review_reason",
    "gerber_archive_sha256",
    "drill_file",
    "drill_sha256",
    "f_cu_sha256",
    "b_cu_sha256",
    # Left blank for the inspector.
    "actual_pad_1_diameter_mm",
    "actual_pad_2_diameter_mm",
    "actual_pitch_mm",
    "inspector_notes",
)

AMBIGUOUS_COPPER_FLASH = "ambiguous_copper_flash"
COPPER_FACE_MISMATCH = "copper_face_mismatch"
COPPER_FLASH_NOT_FOUND = "copper_flash_not_found"
UNPLATED_HIT_ONLY = "unplated_hit_only"
VIA_DRILL_ONLY = "via_drill_only"
CLASSIFICATION_UNKNOWN = "classification_unknown"
NO_PLATED_HIT = "no_plated_hit"
AMBIGUOUS_DRILL_HIT = "ambiguous_drill_hit"
SHARED_DRILL_HIT = "shared_drill_hit"
INVALID_DECLARATION = "invalid_declaration"

#: Two faces' flashes agree when their coordinates differ by no more than the
#: coarser face's coordinate step plus this float-noise allowance (mm).
_FACE_AGREEMENT_MM = 1e-6
#: A nanometre fraction absorbs float error at a quantization boundary.
_BOUNDARY_MM = 1e-9
_DETAIL_ROWS = 20


# --------------------------------------------------------------------------- declarations


@dataclass(frozen=True)
class DeclaredPair:
    """One checked through-hole pair the project spec declares for a reference.

    ``declaration`` is ``mounting_holes`` or ``lead_pitch``; ``pads`` keeps the
    declared order. ``invalid`` is why the spec loader dropped the declaration,
    or ``None`` for a valid one: an invalid pair is still one ``review`` row.
    """

    reference: str
    declaration: str
    pads: tuple[str, str]
    invalid: str | None = None


@dataclass(frozen=True)
class Declarations:
    """The declared pairs of the selected spec, and the revision it names."""

    pairs: tuple[DeclaredPair, ...]
    revision: str


def _order(pair: DeclaredPair) -> tuple[tuple[int, int, str], ...]:
    """Natural reference order (``1 < 2 < 10``), then declaration kind: the sheet's row order."""
    kind = DECLARATIONS.index(pair.declaration) if pair.declaration in DECLARATIONS else -1
    parts = [
        (0, part, "") if isinstance(part, int) else (1, 0, part)
        for part in _natural(pair.reference)
    ]
    parts.append((2, kind, ""))
    return tuple(parts)


def _raw_pads(declaration: Any) -> tuple[str, str]:
    """The first two pad numbers of a raw (dropped) declaration, as written."""
    if isinstance(declaration, Mapping):
        pads = declaration.get("pads")
        if isinstance(pads, (list, tuple)) and len(pads) >= 2:
            first, second = pads[0], pads[1]
            if isinstance(first, (str, int)) and isinstance(second, (str, int)):
                return str(first).strip(), str(second).strip()
    return "", ""


def declared_pairs(
    spec: ProjectSpec | None,
    errors: AssemblySpecErrors,
    raw_entries: Sequence[Mapping[str, Any]] = (),
    *,
    dnp: Iterable[str] = (),
) -> list[DeclaredPair]:
    """Every declared through-hole pair of ``spec``, DNP references skipped.

    Args:
        spec: The loaded project spec, or ``None`` for none.
        errors: The spec loader's retained errors; a dropped ``mounting_holes``
            or ``lead_pitch`` becomes a ``review`` pair rather than vanishing.
        raw_entries: The spec's raw ``bom_entries`` mappings, read to recover
            the pad numbers a dropped declaration named.
        dnp: References whose board footprint is marked DNP.

    Returns:
        The pairs ordered by natural reference, then declaration kind.
    """
    from .bom_spec_overlay import expand_ref_range

    skipped = set(dnp)
    pairs: list[DeclaredPair] = []
    entries = (spec.bom_entries or []) if spec is not None else []
    for row, entry in enumerate(entries):
        refs = [ref for ref in expand_ref_range(entry.ref) if ref not in skipped]
        if not refs:
            continue
        raw: Mapping[str, Any] = raw_entries[row] if row < len(raw_entries) else {}
        dropped = ((MOUNTING_HOLES, errors.mounting), (LEAD_PITCH, errors.lead_pitch))
        holes = entry.mounting_holes
        for ref in refs:
            for kind, faults in dropped:
                if faults.get(row) is not None:
                    pairs.append(
                        DeclaredPair(
                            ref,
                            kind,
                            _raw_pads(raw.get(kind)),
                            f"{INVALID_DECLARATION}:{faults[row]}",
                        )
                    )
            if holes is not None and holes.pitch is not None:
                pairs.append(DeclaredPair(ref, MOUNTING_HOLES, (holes.pads[0], holes.pads[1])))
            if entry.lead_pitch is not None:
                lead = entry.lead_pitch.pads
                pairs.append(DeclaredPair(ref, LEAD_PITCH, (lead[0], lead[1])))
    pairs.sort(key=_order)
    return pairs


def load_declared_pairs(spec_path: Path, *, dnp: Iterable[str] = ()) -> Declarations:
    """The declared pairs of the spec at ``spec_path`` and the revision it names.

    Args:
        spec_path: The selected ``.kct`` spec.
        dnp: References whose board footprint is marked DNP.

    Returns:
        The pairs and ``spec.project.revision``; an unreadable spec declares nothing.
    """
    from ..spec.parser import load_spec_data
    from .bom_spec_overlay import AssemblySpecErrors, load_assembly_spec

    errors = AssemblySpecErrors()
    try:
        spec, errors = load_assembly_spec(spec_path)
        raw = load_spec_data(spec_path)
    except (ImportError, OSError, ValueError):
        return Declarations((), "")
    entries = raw.get("bom_entries") if isinstance(raw, Mapping) else None
    raw_entries = (
        [entry for entry in entries if isinstance(entry, Mapping)]
        if isinstance(entries, list)
        else []
    )
    revision = spec.project.revision if spec.project.revision.strip() else ""
    return Declarations(tuple(declared_pairs(spec, errors, raw_entries, dnp=dnp)), revision)


# --------------------------------------------------------------------------- the join


@dataclass(frozen=True)
class _DrillMember:
    """One Excellon member of the archive with the hits it yielded."""

    name: str
    sha256: str
    parsed: ParsedDrill


@dataclass
class _PadSite:
    """One declared pad, located on the artwork and joined to the drill that made it.

    ``x`` / ``y`` are set only by a clean match; anything else leaves them
    ``None`` and names why in ``reasons``.
    """

    x: float | None = None
    y: float | None = None
    diameter: float | None = None
    member: int | None = None
    hit: int | None = None
    reasons: list[str] = field(default_factory=list)


class _Drills:
    """Every hit of every Excellon member, indexed for a tolerance-aware lookup."""

    def __init__(self, members: Sequence[_DrillMember]) -> None:
        self.members = list(members)
        self.hits: list[DrillHit] = []
        self.owners: list[int] = []
        for index, member in enumerate(self.members):
            self.hits.extend(member.parsed.hits)
            self.owners.extend([index] * len(member.parsed.hits))
        reach = [(0.0, 0.0)]
        reach.extend(hit.tolerance_mm for hit in self.hits)
        self.reach = (max(t[0] for t in reach), max(t[1] for t in reach))
        self.index = _PointIndex(hit.center_mm for hit in self.hits)

    def near(self, center: tuple[float, float], resolution: float) -> list[int]:
        """The hits within their own quantization plus the Gerber's of ``center``."""
        x, y = center
        found = []
        reach = (self.reach[0] + resolution, self.reach[1] + resolution)
        for i in self.index.near(center, reach):
            hit = self.hits[i]
            tx = hit.tolerance_mm[0] + resolution + _BOUNDARY_MM
            ty = hit.tolerance_mm[1] + resolution + _BOUNDARY_MM
            if abs(hit.center_mm[0] - x) <= tx and abs(hit.center_mm[1] - y) <= ty:
                found.append(i)
        return found


def _flashes(copper: _Copper, reference: str, pad: str) -> list[tuple[float, float]]:
    """Where one face flashed the pad: exactly its X2 reference and pad number."""
    return [
        f.flash_point
        for f in copper.features
        if f.operation == "flash"
        and f.flash_point is not None
        and f.pad is not None
        and f.pad[0] == reference
        and f.pad[1] == pad
    ]


def _locate_pad(
    coppers: Mapping[str, _Copper], drills: _Drills, reference: str, pad: str
) -> _PadSite:
    """Locate one declared pad on the artwork and join it to its plated drill hit."""
    site = _PadSite()
    faces: dict[str, tuple[tuple[float, float], float]] = {}
    for layer in LAYERS:
        copper = coppers[layer]
        if copper.problem:
            continue
        flashes = _flashes(copper, reference, pad)
        if len(flashes) > 1:
            site.reasons.append(f"{layer}:{AMBIGUOUS_COPPER_FLASH}:{len(flashes)}")
            return site
        if flashes:
            faces[layer] = (flashes[0], copper.resolution_mm)
    if not faces:
        site.reasons.append(COPPER_FLASH_NOT_FOUND)
        return site
    if len(faces) == 2:
        (fx, fy), f_res = faces["F.Cu"]
        (bx, by), b_res = faces["B.Cu"]
        agreement = max(f_res, b_res) + _FACE_AGREEMENT_MM
        if abs(fx - bx) > agreement or abs(fy - by) > agreement:
            site.reasons.append(COPPER_FACE_MISMATCH)
            return site
    # The feature frame is y down; the front view (and the drill files) are y up.
    (x, y_down), resolution = faces.get("F.Cu") or faces["B.Cu"]
    near = drills.near((x, -y_down), resolution)
    hits = drills.hits
    satisfying = [i for i in near if hits[i].plated is True and hits[i].component]
    unplated = [i for i in near if hits[i].plated is False]
    vias = [
        i for i in near if hits[i].plated is True and hits[i].classified and not hits[i].component
    ]
    unclassified = [i for i in near if hits[i].plated is True and not hits[i].classified]
    if unclassified:
        # A tool the writer never labelled may be a via: matched by position, never trusted.
        site.reasons.append(CLASSIFICATION_UNKNOWN)
    elif len(satisfying) > 1:
        site.reasons.append(f"{AMBIGUOUS_DRILL_HIT}:{len(satisfying)}")
    elif satisfying:
        hit = hits[satisfying[0]]
        site.x, site.y, site.diameter = hit.center_mm[0], hit.center_mm[1], hit.diameter_mm
        site.member, site.hit = drills.owners[satisfying[0]], satisfying[0]
        return site
    elif unplated:
        site.reasons.append(UNPLATED_HIT_ONLY)
    elif vias:
        site.reasons.append(VIA_DRILL_ONLY)
    else:
        site.reasons.append(NO_PLATED_HIT)
    return site


# --------------------------------------------------------------------------- rows


def _mm(value: float) -> str:
    """A millimetre to four decimals, with a negative zero normalised."""
    text = f"{value:.4f}"
    return "0.0000" if text == "-0.0000" else text


def _text(value: float | None) -> str:
    """A resolved millimetre as the sheet prints it; blank when unresolved."""
    return "" if value is None else _mm(value)


def _row(
    pair: DeclaredPair,
    first: _PadSite | None,
    second: _PadSite | None,
    reasons: Sequence[str],
    *,
    board_revision: str,
    origin: str,
    archive_sha256: str | None,
    f_sha256: str | None,
    b_sha256: str | None,
    drills: Sequence[_DrillMember],
) -> dict[str, str]:
    first = first or _PadSite()
    second = second or _PadSite()
    ok = not reasons
    files: list[int] = []
    for site in (first, second):
        if site.member is not None and site.member not in files:
            files.append(site.member)
    pitch = ""
    if (
        ok
        and first.x is not None
        and first.y is not None
        and second.x is not None
        and second.y is not None
    ):
        pitch = _mm(math.hypot(second.x - first.x, second.y - first.y))
    return {
        "board_revision": board_revision,
        "designator": pair.reference,
        "declaration": pair.declaration,
        "pad_1": pair.pads[0],
        "pad_2": pair.pads[1],
        "units": UNITS,
        "view": VIEW,
        "origin": origin,
        "pad_1_x_mm": _text(first.x),
        "pad_1_y_mm": _text(first.y),
        "pad_1_drill_diameter_mm": _text(first.diameter),
        "pad_2_x_mm": _text(second.x),
        "pad_2_y_mm": _text(second.y),
        "pad_2_drill_diameter_mm": _text(second.diameter),
        "nominal_pitch_mm": pitch,
        "status": OK if ok else REVIEW,
        "review_reason": "; ".join(reasons),
        "gerber_archive_sha256": archive_sha256 or "",
        "drill_file": "; ".join(drills[i].name for i in files),
        "drill_sha256": "; ".join(drills[i].sha256 for i in files),
        "f_cu_sha256": f_sha256 or "",
        "b_cu_sha256": b_sha256 or "",
        # The finished measurements are the inspector's to take.
        "actual_pad_1_diameter_mm": "",
        "actual_pad_2_diameter_mm": "",
        "actual_pitch_mm": "",
        "inspector_notes": "",
    }


def _unresolved(pair: DeclaredPair, reason: str, **frame: Any) -> dict[str, str]:
    return _row(pair, None, None, [reason], **frame)


def _record(
    declarations: Sequence[DeclaredPair],
    *,
    board_revision: str,
    use_aux_origin: bool | None,
    archive_name: str | None,
    archive_sha256: str | None,
) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "archive": archive_name,
        "archive_sha256": archive_sha256,
        "board_revision": board_revision,
        "frame": {"units": UNITS, "view": VIEW, "origin": _origin_name(use_aux_origin)},
        "columns": list(COLUMNS),
        "rows": [],
        "summary": {"declared": len(declarations), "ok": 0, "review": 0},
        "coverage": {"status": COMPLETE, "reasons": []},
    }


def _describe(row: Mapping[str, str]) -> str:
    text = (
        f"{row['designator']} {row['pad_1']},{row['pad_2']} [{row['declaration']}]: {row['status']}"
    )
    if row["nominal_pitch_mm"]:
        text += f", pitch {row['nominal_pitch_mm']} mm"
    return text + (f" ({row['review_reason']})" if row["review_reason"] else "")


def _details(data: Mapping[str, Any]) -> str:
    rows: list[Mapping[str, str]] = data["rows"]
    parts = [_describe(row) for row in rows[:_DETAIL_ROWS]]
    if len(rows) > _DETAIL_ROWS:
        parts.append(f"... and {len(rows) - _DETAIL_ROWS} more in data.rows")
    reasons: list[str] = data["coverage"]["reasons"]
    if reasons:
        parts.append(f"coverage incomplete: {', '.join(reasons)}")
    return "; ".join(parts)


def _finish(data: dict[str, Any]) -> PreflightResult:
    counts = data["summary"]
    reasons: list[str] = data["coverage"]["reasons"]
    total = counts["declared"]
    noun = "pair" + ("" if total == 1 else "s")
    if total == 0:
        message = "Plated-hole inspection sheet: no declared through-hole pairs"
    else:
        message = (
            f"Plated-hole inspection sheet: {total} declared {noun}, "
            f"{counts['ok']} ok, {counts['review']} review"
        )
    status: Literal["OK", "WARN"] = "WARN" if reasons or counts["review"] else "OK"
    if reasons:
        message += f" (coverage incomplete: {', '.join(reasons)})"
    return PreflightResult(CHECK_NAME, status, message, _details(data), data)


# --------------------------------------------------------------------------- entry points


def render_inspection_csv(data: Mapping[str, Any]) -> str:
    """The inspection sheet as UTF-8 CSV text: ``columns`` then every ``row``."""
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\n")
    columns = list(data["columns"])
    writer.writerow(columns)
    for row in data["rows"]:
        writer.writerow([row.get(column, "") for column in columns])
    return buffer.getvalue()


def unmeasured_plated_hole_inspection(
    reasons: Iterable[str],
    declarations: Sequence[DeclaredPair],
    *,
    board_revision: str = "",
    use_aux_origin: bool | None = None,
    archive_name: str | None = None,
    archive_sha256: str | None = None,
) -> PreflightResult:
    """The result for an export whose archive could not be measured at all.

    Args:
        reasons: Why nothing was measured (``archive_missing``, ``archive_unreadable``).
        declarations: The declared pairs, each recorded as ``review``.
        board_revision: The board revision the sheet names.
        use_aux_origin: The ``GerberConfig.use_aux_origin`` the export plotted with.
        archive_name: Bundle-relative archive name, when it is known.
        archive_sha256: SHA-256 of the archive, when it was hashed.

    Returns:
        A ``WARN`` result whose coverage is incomplete; no CSV is written for it.
    """
    declarations = sorted(declarations, key=_order)
    data = _record(
        declarations,
        board_revision=board_revision,
        use_aux_origin=use_aux_origin,
        archive_name=archive_name,
        archive_sha256=archive_sha256,
    )
    why = "; ".join(reasons)
    for pair in declarations:
        data["rows"].append(
            _unresolved(
                pair,
                why,
                board_revision=board_revision,
                origin=data["frame"]["origin"],
                archive_sha256=archive_sha256,
                f_sha256=None,
                b_sha256=None,
                drills=(),
            )
        )
    data["summary"]["review"] = len(declarations)
    data["coverage"] = {"status": INCOMPLETE, "reasons": list(reasons)}
    return _finish(data)


def measure_plated_hole_inspection(
    archive: str | Path | Mapping[str, str] | ZipFile | None,
    declarations: Sequence[DeclaredPair],
    *,
    board_revision: str = "",
    board_name: str = "",
    use_aux_origin: bool | None = None,
    archive_name: str | None = None,
    archive_sha256: str | None = None,
) -> PreflightResult:
    """Locate every declared pair on the shipped archive's copper and drill files.

    Args:
        archive: The Gerber ZIP the package will ship, a directory holding the
            same members loose, a mapping of member names to their text, or an
            open ZIP.
        declarations: The declared pairs, DNP references already skipped.
        board_revision: The board revision the sheet names.
        board_name: The board's file stem, so KiCad's ``<board>-PTH.drl``
            member names resolve their plating.
        use_aux_origin: The ``GerberConfig.use_aux_origin`` the archive was
            plotted with; only the recorded origin label depends on it.
        archive_name: Bundle-relative archive name for the record; defaults to
            the file's own name.
        archive_sha256: Archive digest for the record when ``archive`` is not
            a file (a mapping or an open ZIP carries none of its own).

    Returns:
        The ``plated_hole_inspection`` result to append to ``preflight_results``.

    Raises:
        OSError, zipfile.BadZipFile: When the archive cannot be read.
    """
    declarations = sorted(declarations, key=_order)
    source = Path(archive) if isinstance(archive, (str, Path)) else None
    payloads, digest = _member_bytes(archive)
    coppers = _load_copper(payloads)
    members: list[_DrillMember] = []
    for name, (payload, error) in payloads.items():
        if not _member_name(name).lower().endswith(_DRILL_SUFFIXES):
            continue
        text = "" if error else payload.decode("utf-8", errors="replace")
        members.append(
            _DrillMember(
                name,
                hashlib.sha256(payload).hexdigest(),
                parse_excellon(name, text, board_name),
            )
        )
    members.sort(key=lambda member: member.name)
    drills = _Drills(members)
    data = _record(
        declarations,
        board_revision=board_revision,
        use_aux_origin=use_aux_origin,
        archive_name=archive_name or (source.name if source is not None else None),
        archive_sha256=archive_sha256 or digest,
    )
    # An unreadable copper layer or drill member leaves every site to review:
    # nothing can be cross-checked against what was not read.
    coverage = [f"{layer}:{MISSING_ARTWORK}" for layer in LAYERS if coppers[layer].problem]
    coverage.extend(
        f"{member.name}:{reason}" for member in members for reason in member.parsed.reasons
    )
    frame = {
        "board_revision": board_revision,
        "origin": data["frame"]["origin"],
        "archive_sha256": data["archive_sha256"],
        "f_sha256": coppers["F.Cu"].sha256,
        "b_sha256": coppers["B.Cu"].sha256,
        "drills": members,
    }
    # Each distinct pad is located once: two declarations may name the same
    # physical pair, which is one site, not a shared bore.
    located: dict[tuple[str, str], _PadSite] = {}
    owners: dict[int, set[tuple[str, str]]] = {}
    for pair in declarations:
        if pair.invalid is not None:
            continue
        for pad in pair.pads:
            key = (pair.reference, pad)
            if key in located:
                continue
            site = _locate_pad(coppers, drills, *key)
            located[key] = site
            if site.hit is not None:
                owners.setdefault(site.hit, set()).add(key)
    shared = {hit for hit, keys in owners.items() if len(keys) > 1}
    for pair in declarations:
        if pair.invalid is not None:
            data["rows"].append(_unresolved(pair, pair.invalid or INVALID_DECLARATION, **frame))
            continue
        reasons = list(coverage)
        sites = [located[(pair.reference, pad)] for pad in pair.pads]
        for site in sites:
            reasons.extend(site.reasons)
            if site.hit is not None and site.hit in shared:
                # Two distinct declared pads cannot be the one bore: neither is located.
                site.x = site.y = site.diameter = site.member = None
                reasons.append(SHARED_DRILL_HIT)
        pad_1, pad_2 = sites
        data["rows"].append(_row(pair, pad_1, pad_2, list(dict.fromkeys(reasons)), **frame))
    for row in data["rows"]:
        data["summary"][row["status"]] += 1
    data["coverage"] = {
        "status": INCOMPLETE if coverage else COMPLETE,
        "reasons": coverage,
    }
    return _finish(data)
