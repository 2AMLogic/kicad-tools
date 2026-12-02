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
from itertools import chain
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from zipfile import ZipFile

from kicad_tools.geometry.copper import segment_centerline_distance

from .drill_via_match import DrillHit, DrillSlot, ParsedDrill, _PointIndex, parse_excellon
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
    from ..schema.pcb import PCB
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
class DeclaredSlot:
    """One declared pad, with its expected undirected axis in front-view degrees."""

    reference: str
    pad: str
    expected_axis_deg: float | None = None
    invalid: str | None = None


@dataclass(frozen=True)
class Declarations:
    """The declared pairs of the selected spec, and the revision it names."""

    pairs: tuple[DeclaredPair, ...]
    revision: str
    slots: tuple[DeclaredSlot, ...] = ()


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


def _declared_slots(
    spec: ProjectSpec, board: PCB, errors: AssemblySpecErrors
) -> tuple[DeclaredSlot, ...]:
    """Select per-pad lead declarations with an oval drill or an explicit slot angle."""
    from .bom_spec_overlay import expand_ref_range

    footprints = {fp.reference: fp for fp in board.footprints}
    slots: list[DeclaredSlot] = []
    for row, entry in enumerate(spec.bom_entries or []):
        for ref in expand_ref_range(entry.ref):
            fp = footprints.get(ref)
            if fp is not None and fp.dnp:
                continue
            profiles = entry.pad_leads or {}
            numbers = set(profiles) | {
                pin for index, pin in errors.profiles if index == row and pin
            }
            for pin in numbers:
                profile = profiles.get(pin)
                pads = [pad for pad in fp.pads if pad.number == pin] if fp is not None else []
                ovals = [pad for pad in pads if pad.drill_size and pad.type == "thru_hole"]
                mentions_slot = profile and (
                    profile.slot_angle_deg is not None
                    or (profile.form and profile.form.bend_slot_angle_deg is not None)
                )
                if not (ovals or mentions_slot):
                    continue
                angle = None
                problem = errors.profiles.get((row, pin)) or errors.axial_profiles.get((row, pin))
                if len(pads) == len(ovals) == 1:
                    pad = ovals[0]
                    assert pad.drill_size is not None
                    x, y = pad.drill_size
                    if x != y:
                        angle = (pad.rotation + (90 if y > x else 0)) % 180
                if angle is None:
                    problem = problem or "board_slot_geometry_unknown"
                slots.append(DeclaredSlot(ref, pin, angle, problem))
    return tuple(sorted(slots, key=lambda slot: (_natural(slot.reference), _natural(slot.pad))))


def load_declared_pairs(
    spec_path: Path, *, dnp: Iterable[str] = (), slot_board: PCB | None = None
) -> Declarations:
    """The declared pairs of the spec at ``spec_path`` and the revision it names.

    Args:
        spec_path: The selected ``.kct`` spec.
        dnp: References whose board footprint is marked DNP.
        slot_board: When supplied, also select slotted pad_leads and read their expected axes.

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
    slots = _declared_slots(spec, slot_board, errors) if slot_board is not None else ()
    return Declarations(tuple(declared_pairs(spec, errors, raw_entries, dnp=dnp)), revision, slots)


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


def _copper_site(
    coppers: Mapping[str, _Copper], reference: str, pad: str, *, require_both: bool = False
) -> tuple[tuple[float, float], float] | str:
    """Return the attributed flash center in the drill frame, or the reason it is unresolved."""
    faces: dict[str, tuple[tuple[float, float], float]] = {}
    for layer in LAYERS:
        copper = coppers[layer]
        if copper.problem:
            continue
        flashes = _flashes(copper, reference, pad)
        if len(flashes) > 1:
            return f"{layer}:{AMBIGUOUS_COPPER_FLASH}:{len(flashes)}"
        if require_both and not flashes:
            return f"{layer}:{COPPER_FLASH_NOT_FOUND}"
        if flashes:
            faces[layer] = (flashes[0], copper.resolution_mm)
    if not faces:
        return COPPER_FLASH_NOT_FOUND
    if len(faces) == 2:
        (fx, fy), f_res = faces["F.Cu"]
        (bx, by), b_res = faces["B.Cu"]
        agreement = max(f_res, b_res) + _FACE_AGREEMENT_MM
        if abs(fx - bx) > agreement or abs(fy - by) > agreement:
            return COPPER_FACE_MISMATCH
    # The feature frame is y down; the front view (and the drill files) are y up.
    (x, y_down), resolution = faces.get("F.Cu") or faces["B.Cu"]
    return (x, -y_down), resolution


def _locate_pad(
    coppers: Mapping[str, _Copper], drills: _Drills, reference: str, pad: str
) -> _PadSite:
    """Locate one declared pad on the artwork and join it to its plated drill hit."""
    flash = _copper_site(coppers, reference, pad)
    if isinstance(flash, str):
        return _PadSite(reasons=[flash])
    site = _PadSite()
    near = drills.near(*flash)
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


SLOT_GEOMETRY_COLUMNS = (
    "center_x_mm",
    "center_y_mm",
    "nominal_length_mm",
    "nominal_width_mm",
    "axis_deg",
    "drill_classification",
)
SLOT_ACTUAL_COLUMNS = (
    "actual_length_mm",
    "actual_width_mm",
    "actual_axis_deg",
)

SLOT_COLUMNS = ("pad", *SLOT_GEOMETRY_COLUMNS, *SLOT_ACTUAL_COLUMNS)


def _overlaps_other_cut(
    slot: DrillSlot, candidates: Sequence[tuple[_DrillMember, DrillSlot]], hits: Sequence[DrillHit]
) -> bool:
    """Whether another tool's swept disk meets this slot, including its two round ends."""
    paths = chain(
        ((hit.center_mm, hit.center_mm, hit.diameter_mm) for hit in hits),
        ((cut.start_mm, cut.end_mm, cut.width_mm) for _, cut in candidates if cut is not slot),
    )
    return any(
        segment_centerline_distance(slot.start_mm, slot.end_mm, start, end)
        <= (slot.width_mm + width) / 2 + _BOUNDARY_MM
        for start, end, width in paths
    )


def _slot_rows(
    data: dict[str, Any],
    slots: Sequence[DeclaredSlot],
    coppers: Mapping[str, _Copper],
    drills: _Drills,
    coverage: Sequence[str],
) -> None:
    # Preserve separate occurrences even when two tools cut identical geometry.
    candidates = [(m, cut) for m in drills.members for cut in m.parsed.slots]
    owners: dict[int, list[tuple[DeclaredSlot, dict[str, str]]]] = {}
    for slot in slots:
        row = dict.fromkeys(data["columns"], "")
        row.update(
            board_revision=data["board_revision"],
            designator=slot.reference,
            declaration="pad_leads",
            pad=slot.pad,
            **data["frame"],
            status=REVIEW,
            gerber_archive_sha256=data["archive_sha256"] or "",
            f_cu_sha256=coppers["F.Cu"].sha256 or "",
            b_cu_sha256=coppers["B.Cu"].sha256 or "",
        )
        data["rows"].append(row)
        if coverage or slot.invalid:
            row["review_reason"] = "; ".join(coverage) or slot.invalid or INVALID_DECLARATION
            continue
        flash = _copper_site(coppers, slot.reference, slot.pad, require_both=True)
        if isinstance(flash, str):
            row["review_reason"] = flash
            continue
        (x, y), resolution = flash
        near = [
            i
            for i, (_, cut) in enumerate(candidates)
            if abs(cut.center_mm[0] - x) <= cut.tolerance_mm[0] + resolution + _BOUNDARY_MM
            and abs(cut.center_mm[1] - y) <= cut.tolerance_mm[1] + resolution + _BOUNDARY_MM
        ]
        if not near:
            row["review_reason"] = "no_plated_slot"
            continue
        if len(near) > 1 or drills.near((x, y), resolution):
            row["review_reason"] = AMBIGUOUS_DRILL_HIT
            continue
        owners.setdefault(near[0], []).append((slot, row))

    for index, claims in owners.items():
        if len(claims) > 1:
            for _, row in claims:
                row["review_reason"] = SHARED_DRILL_HIT
            continue
        [(slot, row)] = claims
        member, cut = candidates[index]
        row.update(drill_file=member.name, drill_sha256=member.sha256)
        if cut.plated is not True or not cut.component:
            row["review_reason"] = "not_plated_component_slot"
            continue
        if _overlaps_other_cut(cut, candidates, drills.hits):
            row["review_reason"] = AMBIGUOUS_DRILL_HIT
            continue
        if slot.expected_axis_deg is not None:
            # Endpoint rounding bounds the transverse error in the tool-center vector.
            travel = cut.length_mm - cut.width_mm
            deviation = travel * abs(math.sin(math.radians(cut.axis_deg - slot.expected_axis_deg)))
            if deviation > 2 * math.hypot(*cut.tolerance_mm) + _BOUNDARY_MM:
                row["review_reason"] = "slot_axis_mismatch"
                continue
        row.update(
            status=OK,
            center_x_mm=_mm(cut.center_mm[0]),
            center_y_mm=_mm(cut.center_mm[1]),
            nominal_length_mm=_mm(cut.length_mm),
            nominal_width_mm=_mm(cut.width_mm),
            axis_deg=_mm(cut.axis_deg),
            drill_classification="plated_component",
        )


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


def _extend_slot_record(data: dict[str, Any], slots: Sequence[DeclaredSlot]) -> None:
    data["schema_version"] = 2
    data["summary"]["declared"] += len(slots)
    if data["rows"]:
        data["columns"].extend(SLOT_COLUMNS)
        for row in data["rows"]:
            row.update(dict.fromkeys(SLOT_COLUMNS, ""))
    else:
        data["columns"] = [
            "board_revision",
            "designator",
            "declaration",
            "pad",
            "units",
            "view",
            "origin",
            *SLOT_GEOMETRY_COLUMNS,
            "status",
            "review_reason",
            "gerber_archive_sha256",
            "drill_file",
            "drill_sha256",
            "f_cu_sha256",
            "b_cu_sha256",
            *SLOT_ACTUAL_COLUMNS,
            "inspector_notes",
        ]


def _describe(row: Mapping[str, str]) -> str:
    if row["declaration"] == "pad_leads":
        return f"{row['designator']} {row['pad']} [slot]: {row['status']} {row['review_reason']}".rstrip()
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
    if data["schema_version"] == 2:
        message = (
            f"Plated-hole inspection sheet: {total} declared sites, "
            f"{counts['ok']} ok, {counts['review']} review"
        )
    elif total == 0:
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
    slots: Sequence[DeclaredSlot] | None = None,
    board_revision: str = "",
    use_aux_origin: bool | None = None,
    archive_name: str | None = None,
    archive_sha256: str | None = None,
) -> PreflightResult:
    """The result for an export whose archive could not be measured at all.

    Args:
        reasons: Why nothing was measured (``archive_missing``, ``archive_unreadable``).
        declarations: The declared pairs, each recorded as ``review``.
        slots: Optional individual slots, also recorded for review.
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
    reasons = list(reasons)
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
    if slots is not None:
        _extend_slot_record(data, slots)
        for slot in slots:
            row = dict.fromkeys(data["columns"], "")
            row.update(
                board_revision=board_revision,
                designator=slot.reference,
                pad=slot.pad,
                declaration="pad_leads",
                status=REVIEW,
                review_reason=why,
                gerber_archive_sha256=archive_sha256 or "",
                **data["frame"],
            )
            data["rows"].append(row)
    data["summary"]["review"] = len(data["rows"])
    data["coverage"] = {"status": INCOMPLETE, "reasons": list(reasons)}
    return _finish(data)


def measure_plated_hole_inspection(
    archive: str | Path | Mapping[str, str] | ZipFile | None,
    declarations: Sequence[DeclaredPair],
    *,
    slots: Sequence[DeclaredSlot] | None = None,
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
        slots: Optional individual slots to locate against both outer copper faces.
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
    if slots is not None:
        _extend_slot_record(data, slots)
        coverage.extend(f"{m.name}:{reason}" for m in members for reason in m.parsed.slot_reasons)
        _slot_rows(data, slots, coppers, drills, coverage)
    for row in data["rows"]:
        data["summary"][row["status"]] += 1
    data["coverage"] = {
        "status": INCOMPLETE if coverage else COMPLETE,
        "reasons": coverage,
    }
    return _finish(data)
