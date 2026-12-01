"""Plated footprint holes against the same-face mask opening, stencil opening and SMD land.

Issue #11271, the companion of :mod:`~kicad_tools.export.via_land_overlap`
(#10357). ``kct export --via-land-overlap`` appends this
``footprint_hole_land_overlap`` result right after the ``via_land_overlap``
one; there is no separate flag, and a standard export runs neither.

What qualifies
    A footprint's own plated hole -- a ``thru_hole`` pad with a round drill,
    such as the five thermal holes numbered like the exposed land they sit in
    on an ESP32-C3-WROOM-02 -- that an Excellon hit of the shipped archive
    drilled, and whose exported disk meets an SMD land on an outer face the pad
    has copper on. The hole is paired with the board by position, never by
    proximity to a land, so the stencil windows may be separate unnumbered
    apertures and the mask opening may be the land's. Routed vias, non-plated
    holes and holes with no same-face SMD land around them are not this
    population; the routed vias are ``via_land_overlap``'s.

    Every such hole is one observation per face and land. ``overlap_area_mm2``
    is what its disk shares with the mask opening, the stencil opening and the
    land together, zero included: a hole between four stencil windows is
    reported with zero area and the distance from its edge to the nearest
    window in ``stencil_clearance_mm``, which is ``null`` when the face has no
    window at all and ``0`` once the drill meets one.

Where the geometry comes from
    As for vias: drill centers and diameters are the shipped Excellon values,
    mask and paste openings are reconstructed from the plotted members, layers
    are identified by X2 ``TF.FileFunction`` or KiCad's member name, and the
    disk is shrunk by the drill file's resolution. A footprint hole is located
    by its pad anchor, which is where KiCad drills it: a drill offset moves
    the copper, never the hole.

Declared process disposition
    Each observation carries every declaration that applies to it and is kept
    either way:

    ``pin_in_paste``
        The project spec lists this very hole for pin-in-paste reflow
        (Issue #11275): ``requirements.manufacturing.pin_in_paste_pads`` names
        it by footprint reference and pad number, matched against
        ``hole_reference`` and ``hole_pad``. The selection records intent only
        and outranks the declarations below for the reported disposition; they
        stay listed beside it.
    ``filled_capped``
        The bundle's declared via-in-pad
        :class:`~kicad_tools.manufacturers.fabrication_process.FabricationProcess`
        publishes a drill window the exported hole lies inside.
    ``exposed_thermal``
        The land or the hole's own pad carries KiCad's ``pad_prop_heatsink``
        pad property. A pad number or name such as ``EP`` is not a declaration.
    ``undeclared``
        None applies.

Coverage
    ``coverage.status`` is ``complete`` only when every plated footprint hole
    matched exactly one drill hit and no declared component hit was left over,
    every tool of a plated drill member carries a classification, every reached
    face has a readable, registered mask plot and a readable paste plot, and no
    hole sat on two lands at once. Otherwise it is ``partial`` and
    ``coverage.reasons`` names ``registration_unknown``,
    ``classification_unknown``, ``unmatched_hole``, ``unmatched_hit``,
    ``ambiguous_hit``, ``<Layer>:missing``, ``<Layer>:unsupported``,
    ``<Layer>:duplicate``, ``<Layer>:unregistered`` (that face is left
    unmeasured), the drill parser's own reasons (``format_unknown``, ...), or
    ``ambiguous_land`` for a hole on two different lands at once, of which only
    the shared part is withheld. Observations on measured faces are kept either
    way, and a zero is only a measured zero under complete coverage. The result
    is ``OK`` when coverage is complete and every overlapping observation is
    declared, ``WARN`` otherwise, and never ``FAIL``.

Record
    ``PreflightResult.data`` is the versioned dictionary below, serialized
    as-is by ``kct export --format json`` and by ``manifest.json``::

        {
          "schema_version": 1,
          "archive": "gerbers/gerbers.zip",
          "archive_sha256": "...",
          "frame": {"name": "excellon", "units": "mm", "origin": "aux_axis_origin"},
          "expected_holes": 12, "matched_holes": 12,
          "distinct_holes": 5, "overlapping_holes": 5,
          "observations": [
            {"face": "F", "reference": "U1", "pad": "19", "hole_reference": "U1",
             "hole_pad": "19", "drill_file": "board-PTH.drl",
             "drill_center_mm": [12.7, -3.4], "drill_diameter_mm": 0.3,
             "overlap_area_mm2": 0.070014, "stencil_clearance_mm": 0.0,
             "process_disposition": "pin_in_paste",
             "declarations": [
               {"source": "project_spec", "name": "pin_in_paste_pads", "ref": "U1", "pad": "19",
                "declaration_source": "assembly drawing note 4"},
               {"source": "pad_property", "name": "pad_prop_heatsink"}]}
          ],
          "dispositions": {"undeclared": 0, "filled_capped": 0, "exposed_thermal": 0,
                           "pin_in_paste": 5},
          "faces": {"F": {"measured": true, "distinct_holes": 5,
                          "overlapping_holes": 5, "observations": 5, "reasons": []}},
          "coverage": {"status": "complete", "reasons": []}
        }

    ``reference`` and ``pad`` name the SMD land the hole sits in;
    ``hole_reference`` and ``hole_pad`` the drilled pad, whose number may be
    empty. ``drill_center_mm`` is the coordinate as printed in ``drill_file``.
    A ``project_spec`` declaration names the matched pad (``ref``, ``pad``) and
    carries its spec entry's ``source`` as ``declaration_source``; the first
    declaration is the one the disposition reports.
    ``expected_holes`` counts the board's plated round ``thru_hole`` pads and
    ``matched_holes`` those paired with exactly one plated hit. A hole is
    counted once in ``distinct_holes`` however many faces or lands observe it,
    and once in ``overlapping_holes`` when any of them shares area;
    ``dispositions`` counts the overlapping observations. An archive that
    could not be measured reports ``null`` counts.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from functools import reduce
from operator import or_
from typing import TYPE_CHECKING, Any, Literal
from zipfile import BadZipFile, ZipFile

from kicad_tools.core.layers import COPPER_LAYER_ORDER, is_declared_copper_layer
from kicad_tools.schema.physical_identity import physical_pad_position

from .drill_via_match import DrillHit, _filename_span, _members, _PointIndex
from .preflight import PreflightResult
from .via_land_overlap import (
    AMBIGUOUS_LAND,
    DISPOSITIONS,
    FACE_LAYERS,
    HEATSINK_PAD_PROPERTY,
    PIN_IN_PASTE,
    PROJECT_SPEC,
    UNDECLARED,
    _certain_disk,
    _disposition,
    _disposition_name,
    _drill_members,
    _Drilled,
    _face_openings,
    _filled_capped_process,
    _identify_plots,
    _Land,
    _lands,
    _member_texts,
    _natural,
    _Opening,
    _origin_name,
    _pad_has_property,
    _plot_shift,
    _registered,
)

if TYPE_CHECKING:
    from kicad_tools.schema.pcb import PCB
    from kicad_tools.spec.schema import PinInPastePad

CHECK_NAME = "footprint_hole_land_overlap"
SCHEMA_VERSION = 1

CLASSIFICATION_UNKNOWN = "classification_unknown"
UNMATCHED_HIT = "unmatched_hit"
UNMATCHED_HOLE = "unmatched_hole"
AMBIGUOUS_HIT = "ambiguous_hit"
FOOTPRINT_DISPOSITIONS = (*DISPOSITIONS, PIN_IN_PASTE)
PIN_IN_PASTE_PADS = "pin_in_paste_pads"
_HEATSINK: dict[str, str] = {"source": "pad_property", "name": HEATSINK_PAD_PROPERTY}
_DETAIL_ROWS = 20


@dataclass(frozen=True)
class _Hole:
    """One plated footprint hole: a ``thru_hole`` pad with a round drill."""

    reference: str
    pad: str
    position: tuple[float, float]  # board-relative, y down, as ``PCB.load`` gives it
    faces: tuple[str, ...]  # outer faces the pad has copper on
    heatsink: bool


@dataclass(frozen=True)
class HoleMatch:
    """A footprint hole paired with the plated Excellon hit that drilled it."""

    hole_index: int
    reference: str
    pad: str
    filename: str
    center_mm: tuple[float, float]
    diameter_mm: float
    faces: tuple[str, ...]
    tolerance_mm: tuple[float, float] = (0.0, 0.0)
    heatsink: bool = False


@dataclass(frozen=True)
class HoleCoverage:
    expected: int
    matches: tuple[HoleMatch, ...]
    reasons: tuple[str, ...]

    @property
    def matched(self) -> int:
        return len(self.matches)


def _holes(board: PCB) -> list[_Hole]:
    """The board's plated round footprint holes, in the board-relative frame."""
    holes: list[_Hole] = []
    for footprint in board.footprints:
        for pad in footprint.pads:
            # Oval and slotted holes are routed or canned slots, never round hits.
            if pad.type != "thru_hole" or not pad.drill or pad.drill_size:
                continue
            layers = set(pad.layers)
            holes.append(
                _Hole(
                    footprint.reference,
                    pad.number,
                    physical_pad_position(footprint, pad),
                    tuple(
                        face
                        for face, (copper, _mask, _paste) in FACE_LAYERS.items()
                        if {"*.Cu", copper} & layers
                    ),
                    _pad_has_property(pad, HEATSINK_PAD_PROPERTY),
                )
            )
    return holes


def _is_footprint_hit(hit: DrillHit) -> bool:
    """Whether a plated hit may be a footprint's own hole.

    A ``ComponentDrill`` is one; a declared ``ViaDrill`` is not; a tool the
    writer never classified is matched by position and flagged, never trusted.
    """
    return hit.component or not hit.classified


def match_footprint_holes(
    board: PCB, files: Mapping[str, str] | ZipFile, *, use_aux_origin: bool | None = None
) -> HoleCoverage:
    """Pair the plated component hits of a KiCad drill set with the board's own holes.

    The drill frame is registered exactly as :func:`match_drill_vias`
    registers it. Pass the actual ``GerberConfig.use_aux_origin``; with no
    known origin nothing is matched. Returned centers stay in the drill frame.
    """
    holes = _holes(board)
    if use_aux_origin is None or (use_aux_origin and board.setup is None):
        return HoleCoverage(len(holes), (), ("registration_unknown",))
    ox, oy = board.setup.aux_axis_origin if use_aux_origin and board.setup else (0.0, 0.0)
    index = _PointIndex(hole.position for hole in holes)
    enabled = {
        layer.name
        for layer in board.layers.values()
        if is_declared_copper_layer(layer.name, layer.type)
    }
    stack = [name for name in COPPER_LAYER_ORDER if name in enabled]
    reasons: set[str] = set()
    candidates: dict[int, HoleMatch] = {}
    ambiguous: set[int] = set()
    board_name = board.path.stem if board.path else ""
    bx, by = board.board_origin
    for file in _members(files, board_name):
        reasons.update(file.reasons)
        span = _filename_span(file.filename, board_name)
        if file.layer_numbers is not None:
            first, last = file.layer_numbers
            if not (1 <= first < last <= len(stack)):
                reasons.add("span_unknown")
                continue
            declared = stack[first - 1], stack[last - 1]
            if span and span != declared:
                reasons.add("span_unknown")
                continue
            span = declared
        for hit in file.hits:
            if hit.plated is not True or not _is_footprint_hit(hit):
                continue
            if span is None:
                reasons.add("span_unknown")
                continue
            if not hit.classified:
                reasons.add(CLASSIFICATION_UNKNOWN)
            # Drill frame -> sheet frame -> the board-relative frame PCB.load()
            # applies to every pad position; the hole is drilled at the pad anchor.
            center = ox + hit.center_mm[0] - bx, oy - hit.center_mm[1] - by
            owners = list(index.near(center, hit.tolerance_mm))
            if not owners:
                if hit.component:
                    reasons.add(UNMATCHED_HIT)
                continue
            if len(owners) > 1:
                ambiguous.update(owners)
            for i in owners:
                if i in candidates:
                    ambiguous.add(i)
                else:
                    hole = holes[i]
                    faces = tuple(
                        face
                        for face, (copper, _mask, _paste) in FACE_LAYERS.items()
                        if copper in span and face in hole.faces
                    )
                    candidates[i] = HoleMatch(
                        i,
                        hole.reference,
                        hole.pad,
                        file.filename,
                        hit.center_mm,
                        hit.diameter_mm,
                        faces,
                        hit.tolerance_mm,
                        hole.heatsink,
                    )
    if ambiguous:
        reasons.add(AMBIGUOUS_HIT)
    matches = tuple(row for i, row in sorted(candidates.items()) if i not in ambiguous)
    if len(candidates) < len(holes):
        reasons.add(UNMATCHED_HOLE)
    return HoleCoverage(len(holes), matches, tuple(sorted(reasons)))


def _record(
    *,
    archive: str | None,
    archive_sha256: str | None,
    use_aux_origin: bool | None,
    expected: int | None,
    matched: int | None,
) -> dict[str, Any]:
    """The empty record every result is filled in from."""
    return {
        "schema_version": SCHEMA_VERSION,
        "archive": archive,
        "archive_sha256": archive_sha256,
        "frame": {"name": "excellon", "units": "mm", "origin": _origin_name(use_aux_origin)},
        "expected_holes": expected,
        "matched_holes": matched,
        "distinct_holes": None,
        "overlapping_holes": None,
        "observations": [],
        "dispositions": dict.fromkeys(FOOTPRINT_DISPOSITIONS, 0),
        "faces": {},
        "coverage": {"status": "partial", "reasons": []},
    }


def _details(data: dict[str, Any]) -> str:
    """The single-line listing ``kct export`` prints for a non-OK result."""
    parts: list[str] = []
    if data["distinct_holes"] is not None:
        for face, info in data["faces"].items():
            state = "measured" if info["measured"] else "not measured"
            suffix = f" ({', '.join(info['reasons'])})" if info["reasons"] else ""
            parts.append(
                f"{face} {state}: {info['distinct_holes']} distinct hole(s), "
                f"{info['overlapping_holes']} overlapping, "
                f"{info['observations']} observation(s){suffix}"
            )
        rows: list[dict[str, Any]] = data["observations"]
        for row in rows[:_DETAIL_ROWS]:
            x, y = row["drill_center_mm"]
            clearance = row["stencil_clearance_mm"]
            gap = (
                "no stencil window"
                if clearance is None
                else f"{clearance:.4g} mm stencil clearance"
            )
            parts.append(
                f"{row['face']} {row['reference']} pad {row['pad']} (hole {row['hole_pad']!r}): "
                f"drill {row['drill_diameter_mm']:.3f} mm at ({x:g}, {y:g}) mm in "
                f"{row['drill_file']}, {row['overlap_area_mm2']:.4g} mm2 overlap, {gap}, "
                f"{row['process_disposition']}"
            )
        if len(rows) > _DETAIL_ROWS:
            parts.append(f"... and {len(rows) - _DETAIL_ROWS} more in data.observations")
    reasons: list[str] = data["coverage"]["reasons"]
    if reasons:
        parts.append(f"coverage partial: {', '.join(reasons)}")
    return "; ".join(parts)


def _finish(data: dict[str, Any]) -> PreflightResult:
    """Turn a measured or unmeasured record into the appended preflight result."""
    reasons: list[str] = data["coverage"]["reasons"]
    dispositions: dict[str, int] = data["dispositions"]
    distinct = data["distinct_holes"]
    partial = bool(reasons)
    if distinct is None:
        message = "footprint hole land overlap not measured"
    else:
        expected, matched = data["expected_holes"], data["matched_holes"]
        message = ""
        if expected != matched:
            message = (
                f"{expected} expected, {matched} matched plated drill hits for footprint holes; "
            )
        overlapping = data["overlapping_holes"]
        if distinct:
            noun = "plated footprint hole" + ("" if distinct == 1 else "s")
            verb = "overlaps" if overlapping == 1 else "overlap"
            message += (
                f"{overlapping} of {distinct} {noun} in an SMD land {verb} the solder-mask "
                "opening, stencil opening and the land"
            )
        else:
            message += "no plated footprint hole lies in an SMD land"
        declared = [
            f"{dispositions[name]} {name}" for name in FOOTPRINT_DISPOSITIONS if dispositions[name]
        ]
        if declared:
            message += ": " + ", ".join(declared)
    message += f" (coverage partial: {', '.join(reasons)})" if partial else " (coverage complete)"
    status: Literal["OK", "WARN"] = "WARN" if partial or dispositions[UNDECLARED] else "OK"
    return PreflightResult(CHECK_NAME, status, message, _details(data), data)


def unmeasured_footprint_hole_land_overlap(
    reasons: Iterable[str],
    *,
    archive: str | None = None,
    archive_sha256: str | None = None,
    use_aux_origin: bool | None = None,
) -> PreflightResult:
    """The result for an export whose archive could not be measured at all.

    Args:
        reasons: Why nothing was measured (``archive_missing``, ...).
        archive: Bundle-relative archive name, when it is known.
        archive_sha256: SHA-256 of the archive, when it was hashed.
        use_aux_origin: The ``GerberConfig.use_aux_origin`` the export plotted with.

    Returns:
        A ``WARN`` result whose counts are ``None`` and whose coverage is partial.
    """
    data = _record(
        archive=archive,
        archive_sha256=archive_sha256,
        use_aux_origin=use_aux_origin,
        expected=None,
        matched=None,
    )
    data["coverage"] = {"status": "partial", "reasons": sorted(set(reasons))}
    return _finish(data)


def _reached_faces(matches: Iterable[HoleMatch]) -> dict[str, list[int]]:
    """Map each outer face to the indexes of the matched holes that reach it."""
    reached: dict[str, list[int]] = {}
    for index, match in enumerate(matches):
        for face in match.faces:
            reached.setdefault(face, []).append(index)
    return reached


def _nominal_disk(match: _Drilled, shift: tuple[float, float]) -> Any:
    """The drill disk as plotted, unshrunk, in the board frame."""
    from shapely.geometry import Point  # type: ignore[import-untyped]

    center = Point(match.center_mm[0] + shift[0], -match.center_mm[1] + shift[1])
    return center.buffer(match.diameter_mm / 2.0, quad_segs=64)


def _stencil_clearance(disk: Any, paste: _Opening) -> float | None:
    """Distance from the drill edge to the nearest stencil window.

    ``0`` once the drill meets a window, ``None`` when the face has none.
    """
    geometry = paste.geometry
    if geometry.is_empty:
        return None
    if paste.plotted_is_opening:
        if disk.intersects(geometry):
            return 0.0
        return round(float(disk.distance(geometry)), 9)
    if not geometry.contains(disk):
        return 0.0  # part of the drill already lies clear of the plotted material
    return round(float(disk.distance(geometry.boundary)), 9)


def _pin_in_paste(
    pads: Iterable[PinInPastePad] | None,
) -> dict[tuple[str, str], dict[str, str]]:
    """Index the project's pin-in-paste pad declarations by (reference, pad number).

    The declaration a row carries names the matched pad and carries the spec
    entry's ``source`` as ``declaration_source``, so the bundle explains the
    disposition by itself. A pair declared twice keeps its first declaration.
    """
    indexed: dict[tuple[str, str], dict[str, str]] = {}
    for pad in pads or ():
        indexed.setdefault(
            (pad.ref, pad.pad),
            {
                "source": PROJECT_SPEC,
                "name": PIN_IN_PASTE_PADS,
                "ref": pad.ref,
                "pad": pad.pad,
                "declaration_source": pad.source,
            },
        )
    return indexed


def _declarations(
    match: HoleMatch,
    land: _Land,
    process: Any | None,
    pin_in_paste: Mapping[tuple[str, str], dict[str, str]],
) -> list[dict[str, str]]:
    """The declarations that apply to one footprint hole in ``land``, strongest first.

    The project's explicit pad selection names this very hole, so it leads;
    the process and the land's own property follow and stay listed.
    """
    declarations = _disposition(match.diameter_mm, land, process)
    if match.heatsink and _HEATSINK not in declarations:
        declarations.append(_HEATSINK)
    selected = pin_in_paste.get((match.reference, match.pad))
    if selected is not None:
        declarations.insert(0, selected)
    return declarations


def _observe_hole(
    match: HoleMatch,
    face: str,
    *,
    mask: _Opening,
    paste: _Opening,
    lands: list[_Land],
    tree: Any,
    shift: tuple[float, float],
    process: Any | None,
    pin_in_paste: Mapping[tuple[str, str], dict[str, str]],
) -> tuple[list[dict[str, Any]], bool]:
    """Attribute one footprint hole on ``face`` to the SMD lands it sits in.

    Returns the rows and whether any part of the hole belonged to two
    different lands at once.
    """
    located = _certain_disk(match, shift)
    if located is None:
        return [], False
    disk, _center = located
    clearance = _stencil_clearance(_nominal_disk(match, shift), paste)
    region = disk
    for opening in (mask, paste):
        if opening.plotted_is_opening:
            region = region.intersection(opening.geometry)
        else:
            region = region.difference(opening.geometry)
    candidates = [int(i) for i in tree.query(disk, predicate="intersects")]
    ambiguous = False
    rows: list[dict[str, Any]] = []
    for i in candidates:
        land = lands[i]
        inside = disk.intersection(land.geometry)
        if inside.area <= 0.0:
            continue
        window = region.intersection(land.geometry)
        if len(candidates) != 1:
            other = reduce(or_, (lands[j].geometry for j in candidates if j != i))
            ambiguous |= inside.intersection(other).area > 0.0
            inside = inside.difference(other)
            window = window.difference(other)
        if inside.area <= 0.0:
            continue
        declarations = _declarations(match, land, process, pin_in_paste)
        rows.append(
            {
                "face": face,
                "reference": land.reference,
                "pad": land.pad,
                "hole_reference": match.reference,
                "hole_pad": match.pad,
                "drill_file": match.filename,
                "drill_center_mm": list(match.center_mm),
                "drill_diameter_mm": match.diameter_mm,
                "overlap_area_mm2": round(window.area, 9),
                "stencil_clearance_mm": clearance,
                "process_disposition": _disposition_name(declarations),
                "declarations": declarations,
            }
        )
    return rows, ambiguous


def measure_footprint_hole_land_overlap(
    board: PCB,
    archive: Mapping[str, str] | ZipFile,
    *,
    use_aux_origin: bool | None,
    fabrication_process: Mapping[str, Any] | None = None,
    pin_in_paste_pads: Iterable[PinInPastePad] | None = None,
    archive_name: str | None = None,
    archive_sha256: str | None = None,
) -> PreflightResult:
    """Measure the shipped archive's plated footprint holes against same-face SMD lands.

    Args:
        board: The PCB the archive was plotted from, as ``PCB.load`` returns it.
        archive: The shipped ``gerbers.zip`` (loose plot files are not read), or
            a mapping of archive member names to their text.
        use_aux_origin: The ``GerberConfig.use_aux_origin`` the archive was
            plotted with. ``None`` leaves the drill frame unregistered.
        fabrication_process: ``ManufacturingResult.fabrication_process`` of the
            same export, the bundle's declared via-in-pad process.
        pin_in_paste_pads: ``requirements.manufacturing.pin_in_paste_pads`` of
            the project spec the export selected (Issue #11275). A hole whose
            drilled pad a declaration names by reference and pad number reads
            ``pin_in_paste``; ``None`` declares nothing.
        archive_name: Bundle-relative archive name for the record.
        archive_sha256: SHA-256 of the archive for the record.

    Returns:
        The ``footprint_hole_land_overlap`` result to append to ``preflight_results``.
    """
    from shapely import STRtree  # type: ignore[import-untyped]

    from kicad_tools._shapely import require_shapely

    require_shapely("footprint hole land overlap measurement")
    try:
        texts = _member_texts(archive)
    except (BadZipFile, OSError):
        return unmeasured_footprint_hole_land_overlap(
            ["archive_unreadable"],
            archive=archive_name,
            archive_sha256=archive_sha256,
            use_aux_origin=use_aux_origin,
        )
    drills = match_footprint_holes(
        board,
        archive if isinstance(archive, ZipFile) else _drill_members(texts),
        use_aux_origin=use_aux_origin,
    )
    data = _record(
        archive=archive_name,
        archive_sha256=archive_sha256,
        use_aux_origin=use_aux_origin,
        expected=drills.expected,
        matched=drills.matched,
    )
    reasons: set[str] = set(drills.reasons)
    reached = _reached_faces(drills.matches)
    rows: list[dict[str, Any]] = []
    observed: dict[str, set[int]] = {}
    overlapped: dict[str, set[int]] = {}
    if reached:
        claims = _identify_plots(texts)
        process = _filled_capped_process(fabrication_process)
        pin_in_paste = _pin_in_paste(pin_in_paste_pads)
        shift = _plot_shift(board, use_aux_origin)
        for face in (name for name in FACE_LAYERS if name in reached):
            openings, unreadable = _face_openings(face, texts, claims, shift)
            face_rows: list[dict[str, Any]] = []
            seen: set[int] = set()
            overlapped_face: set[int] = set()
            ambiguous = False
            lands = [] if unreadable else _lands(board, face)
            if lands and _registered(lands, openings[0]) is False:
                unreadable = [f"{layer}:unregistered" for layer in FACE_LAYERS[face][1:]]
                lands = []
            if lands:
                mask, paste = openings
                tree = STRtree([land.geometry for land in lands])
                for index in reached[face]:
                    found, unsure = _observe_hole(
                        drills.matches[index],
                        face,
                        mask=mask,
                        paste=paste,
                        lands=lands,
                        tree=tree,
                        shift=shift,
                        process=process,
                        pin_in_paste=pin_in_paste,
                    )
                    ambiguous |= unsure
                    if found:
                        face_rows.extend(found)
                        seen.add(index)
                        if any(row["overlap_area_mm2"] > 0.0 for row in found):
                            overlapped_face.add(index)
            reasons.update(unreadable)
            if ambiguous:
                reasons.add(AMBIGUOUS_LAND)
            rows.extend(face_rows)
            observed[face] = seen
            overlapped[face] = overlapped_face
            data["faces"][face] = {
                "measured": not unreadable,
                "distinct_holes": len(seen),
                "overlapping_holes": len(overlapped_face),
                "observations": len(face_rows),
                "reasons": [*unreadable, *([AMBIGUOUS_LAND] if ambiguous else [])],
            }
    rows.sort(
        key=lambda row: (
            _natural(row["reference"]),
            _natural(row["pad"]),
            row["drill_center_mm"],
        )
    )
    data["observations"] = rows
    data["distinct_holes"] = len(set().union(*observed.values()))
    data["overlapping_holes"] = len(set().union(*overlapped.values()))
    for row in rows:
        if row["overlap_area_mm2"] > 0.0:
            data["dispositions"][row["process_disposition"]] += 1
    data["coverage"] = {"status": "partial" if reasons else "complete", "reasons": sorted(reasons)}
    return _finish(data)
