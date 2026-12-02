"""
Overlay BOM fields from a .kct project spec onto BOM items.

Reads ``bom_entries`` from a :class:`~kicad_tools.spec.schema.ProjectSpec`
and writes MPN / LCSC fields onto matching :class:`~kicad_tools.schema.bom.BOMItem`
instances **in place**.  Items that match a spec entry are tagged with
``source="spec"`` in the returned :class:`SpecOverlayReport` so that
downstream enrichment (e.g. LCSC auto-match) can skip them.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..schema.bom import BOMItem
    from ..spec.schema import BOMEntry, ProjectSpec

logger = logging.getLogger(__name__)


@dataclass
class AssemblySpecErrors:
    """Optional declarations a malformed spec lost; everything else stays usable."""

    profiles: dict[tuple[int, str | None], str] = field(default_factory=dict)
    axial_profiles: dict[tuple[int, str | None], str] = field(default_factory=dict)
    """Invalid axial/form fields isolated from a valid cross-section lead profile (Issue #11491)."""
    pad_containers: dict[int, str] = field(default_factory=dict)
    land_patterns: dict[int, str] = field(default_factory=dict)
    limited_land_patterns: set[int] = field(default_factory=set)
    """Rows whose dropped ``land_pattern`` declared ``drawing_limits`` or ``project_limits`` (Issue #11274)."""
    tolerance: str | None = None
    tolerance_upper: str | None = None
    slot_tolerance: str | None = None
    thickness_tolerance: str | None = None
    pitch_tolerance: str | None = None
    hole_position: str | None = None
    lead_pitch: dict[int, str] = field(default_factory=dict)
    mounting: dict[int, str] = field(default_factory=dict)
    guarantees: dict[str, str] = field(default_factory=dict)
    wires: dict[int, str] = field(default_factory=dict)
    """Invalid prepared diameter or source, keyed by the wire declaration's row (Issue #10473)."""
    unattached_wires: list[str] = field(default_factory=list)
    """Wire declarations that name no usable pad, as ``wire_terminations[<row>]: <reason>``."""
    unattached_no_lead: list[str] = field(default_factory=list)
    """Malformed no-lead pad declarations dropped at load time, as ``no_lead_pads[<row>]: <reason>``."""
    pin_in_paste: list[str] = field(default_factory=list)
    """Malformed pin-in-paste pad declarations dropped at load time, as ``pin_in_paste_pads[<row>]: <reason>`` (Issue #11275)."""


def load_assembly_spec(path: Path) -> tuple[ProjectSpec, AssemblySpecErrors]:
    """Keep BOM assignments usable when an optional assembly declaration is invalid.

    Profile errors identify the BOM row and pad (None for the part-level lead).
    Land-pattern errors identify the BOM row. Wire errors identify the termination row.
    A malformed mounting declaration, upper finished-hole tolerance,
    finished-hole guarantee (Issue #10476), hole-to-hole pitch tolerance
    and source pair (Issue #10825) or pin-in-paste pad (Issue #11275)
    is dropped alone, so the valid declarations beside it keep their effect.
    Other schema errors retain the regular spec loader's strict behavior.
    """
    from pydantic import ValidationError

    from ..spec.parser import load_spec_data
    from ..spec.schema import LeadProfile, ProjectSpec

    _AXIAL_LEAD_FIELDS = ("min_free_length_mm", "standoff_mm", "form")

    data = load_spec_data(path)
    errors = AssemblySpecErrors()
    try:
        return ProjectSpec.model_validate(data), errors
    except ValidationError as exc:
        dropped_guarantees: set[int] = set()
        dropped: set[int] = set()
        dropped_no_lead: set[int] = set()
        dropped_pin_in_paste: set[int] = set()
        for error in exc.errors():
            loc = error["loc"]
            if loc[:3] == ("requirements", "manufacturing", "hole_position_tolerance"):
                data["requirements"]["manufacturing"].pop("hole_position_tolerance", None)
                errors.hole_position = f"invalid hole_position_tolerance: {error['msg']}"
                continue
            if loc[:3] == ("requirements", "manufacturing", "finished_slot_tolerance"):
                data["requirements"]["manufacturing"].pop("finished_slot_tolerance", None)
                errors.slot_tolerance = f"invalid finished_slot_tolerance: {error['msg']}"
                continue
            if loc[:3] == ("requirements", "manufacturing", "finished_thickness_tolerance"):
                data["requirements"]["manufacturing"].pop("finished_thickness_tolerance", None)
                errors.thickness_tolerance = f"invalid finished_thickness_tolerance: {error['msg']}"
                continue
            if loc == ("requirements", "manufacturing", "finished_hole_tolerance_mm"):
                data["requirements"]["manufacturing"].pop("finished_hole_tolerance_mm", None)
                errors.tolerance = f"invalid {loc[-1]}: {error['msg']}"
                continue
            if loc == ("requirements", "manufacturing", "finished_hole_tolerance_source"):
                manufacturing = data["requirements"]["manufacturing"]
                manufacturing.pop("finished_hole_tolerance_mm", None)
                manufacturing.pop("finished_hole_tolerance_source", None)
                manufacturing.pop("finished_hole_tolerance_upper_mm", None)
                errors.tolerance = f"invalid {loc[-1]}: {error['msg']}"
                continue
            if loc == ("requirements", "manufacturing", "finished_hole_tolerance_upper_mm"):
                data["requirements"]["manufacturing"].pop("finished_hole_tolerance_upper_mm", None)
                errors.tolerance_upper = f"invalid {loc[-1]}: {error['msg']}"
                continue
            if loc[:2] == ("requirements", "manufacturing") and loc[2:] in (
                ("hole_to_hole_pitch_tolerance_mm",),
                ("hole_to_hole_pitch_tolerance_source",),
            ):
                manufacturing = data["requirements"]["manufacturing"]
                manufacturing.pop("hole_to_hole_pitch_tolerance_mm", None)
                manufacturing.pop("hole_to_hole_pitch_tolerance_source", None)
                errors.pitch_tolerance = f"invalid {loc[2]}: {error['msg']}"
                continue
            if loc[:3] == ("requirements", "manufacturing", "finished_hole_guarantees"):
                manufacturing = data["requirements"]["manufacturing"]
                if len(loc) == 3 or not isinstance(loc[3], int):
                    manufacturing.pop("finished_hole_guarantees", None)
                    errors.guarantees.setdefault(
                        "finished_hole_guarantees",
                        f"invalid finished_hole_guarantees: {error['msg']}",
                    )
                else:
                    dropped_guarantees.add(loc[3])
                    where = f"finished_hole_guarantees[{loc[3]}]"
                    errors.guarantees.setdefault(where, f"invalid {where}: {error['msg']}")
                continue
            if loc and loc[0] == "wire_terminations":
                if len(loc) < 2 or not isinstance(loc[1], int):
                    # The list itself is unusable: none of it can be tied to a pad.
                    if "wire_terminations" in data:
                        del data["wire_terminations"]
                        errors.unattached_wires.append(f"wire_terminations: {error['msg']}")
                elif loc[1] not in dropped:
                    row = loc[1]
                    declaration = data["wire_terminations"][row]
                    if loc[2:] in (("diameter_mm",), ("source",)) and isinstance(declaration, dict):
                        declaration.pop("diameter_mm", None)
                        declaration.pop("source", None)
                        errors.wires[row] = f"invalid {loc[2]}: {error['msg']}"
                    else:
                        # Without a usable reference and pad the declaration
                        # names no pad; drop it and keep its siblings.
                        dropped.add(row)
                        errors.wires.pop(row, None)
                        where = ".".join(map(str, loc[2:]))
                        errors.unattached_wires.append(
                            f"wire_terminations[{row}]: {where + ': ' if where else ''}{error['msg']}"
                        )
                continue
            if loc and loc[0] == "no_lead_pads":
                if len(loc) < 2 or not isinstance(loc[1], int):
                    if "no_lead_pads" in data:
                        del data["no_lead_pads"]
                        errors.unattached_no_lead.append(f"no_lead_pads: {error['msg']}")
                elif loc[1] not in dropped_no_lead:
                    row = loc[1]
                    dropped_no_lead.add(row)
                    where = ".".join(map(str, loc[2:]))
                    errors.unattached_no_lead.append(
                        f"no_lead_pads[{row}]: {where + ': ' if where else ''}{error['msg']}"
                    )
                continue
            if loc[:3] == ("requirements", "manufacturing", "pin_in_paste_pads"):
                manufacturing = data["requirements"]["manufacturing"]
                if len(loc) == 3 or not isinstance(loc[3], int):
                    # The list itself is unusable: none of it names a pad.
                    manufacturing.pop("pin_in_paste_pads", None)
                    errors.pin_in_paste.append(f"pin_in_paste_pads: {error['msg']}")
                elif loc[3] not in dropped_pin_in_paste:
                    dropped_pin_in_paste.add(loc[3])
                    where = ".".join(map(str, loc[4:]))
                    errors.pin_in_paste.append(
                        f"pin_in_paste_pads[{loc[3]}]: {where + ': ' if where else ''}{error['msg']}"
                    )
                continue
            if len(loc) < 3 or loc[0] != "bom_entries" or not isinstance(loc[1], int):
                raise
            row = loc[1]
            if loc[2] == "lead":
                pad: str | None = None
                sub_loc = loc[3:]
                profile_key = (row, pad)
                if profile_key in errors.profiles:
                    continue
                field_path = ".".join(map(str, loc[2:]))
                raw_profile = data["bom_entries"][row].get("lead")
                if isinstance(raw_profile, dict) and (
                    (bool(sub_loc) and sub_loc[0] in _AXIAL_LEAD_FIELDS)
                    or (not sub_loc and any(k in raw_profile for k in _AXIAL_LEAD_FIELDS))
                ):
                    stripped = {k: v for k, v in raw_profile.items() if k not in _AXIAL_LEAD_FIELDS}
                    try:
                        LeadProfile.model_validate(stripped)
                    except ValidationError:
                        pass
                    else:
                        data["bom_entries"][row]["lead"] = stripped
                        msg = f"invalid {field_path}: {error['msg']}"
                        if profile_key in errors.axial_profiles:
                            errors.axial_profiles[profile_key] += f"; {msg}"
                        else:
                            errors.axial_profiles[profile_key] = msg
                        continue
                data["bom_entries"][row].pop("lead", None)
                errors.axial_profiles.pop(profile_key, None)
            elif loc[2] == "land_pattern":
                dropped_pattern = data["bom_entries"][row].pop("land_pattern", None)
                if isinstance(dropped_pattern, dict) and (
                    dropped_pattern.get("drawing_limits") is not None
                    or dropped_pattern.get("project_limits") is not None
                ):
                    errors.limited_land_patterns.add(row)
                field_path = ".".join(map(str, loc[2:]))
                msg = f"invalid {field_path}: {error['msg']}"
                if row in errors.land_patterns:
                    errors.land_patterns[row] += f"; {msg}"
                else:
                    errors.land_patterns[row] = msg
                continue
            elif loc[2] == "pad_leads" and len(loc) >= 4 and isinstance(loc[3], str):
                pad = loc[3]
                sub_loc = loc[4:]
                profile_key = (row, pad)
                if profile_key in errors.profiles:
                    continue
                field_path = ".".join(map(str, loc[2:]))
                overrides = data["bom_entries"][row]["pad_leads"]
                matched_keys = [key for key in list(overrides) if str(key) == pad]
                raw_profile = overrides[matched_keys[0]] if matched_keys else None
                if isinstance(raw_profile, dict) and (
                    (bool(sub_loc) and sub_loc[0] in _AXIAL_LEAD_FIELDS)
                    or (not sub_loc and any(k in raw_profile for k in _AXIAL_LEAD_FIELDS))
                ):
                    stripped = {k: v for k, v in raw_profile.items() if k not in _AXIAL_LEAD_FIELDS}
                    try:
                        LeadProfile.model_validate(stripped)
                    except ValidationError:
                        pass
                    else:
                        for key in matched_keys:
                            overrides[key] = stripped
                        msg = f"invalid {field_path}: {error['msg']}"
                        if profile_key in errors.axial_profiles:
                            errors.axial_profiles[profile_key] += f"; {msg}"
                        else:
                            errors.axial_profiles[profile_key] = msg
                        continue
                # Match the raw YAML key to the normalized KiCad pad number.
                for key in matched_keys:
                    del overrides[key]
                errors.axial_profiles.pop(profile_key, None)
            elif loc[2:] == ("pad_leads",):
                data["bom_entries"][row].pop("pad_leads", None)
                errors.pad_containers[row] = f"invalid pad_leads: {error['msg']}"
                continue
            elif loc[2] == "lead_pitch":
                data["bom_entries"][row].pop("lead_pitch", None)
                errors.lead_pitch[row] = f"invalid lead_pitch: {error['msg']}"
                continue
            elif loc[2] == "mounting_holes":
                data["bom_entries"][row].pop("mounting_holes", None)
                errors.mounting[row] = f"invalid mounting_holes: {error['msg']}"
                continue
            else:
                raise
            field_path = ".".join(map(str, loc[2:]))
            errors.profiles[row, pad] = f"invalid {field_path}: {error['msg']}"
        if dropped_guarantees:
            manufacturing = data["requirements"]["manufacturing"]
            kept_guarantees = [
                guarantee
                for index, guarantee in enumerate(
                    manufacturing.get("finished_hole_guarantees") or []
                )
                if index not in dropped_guarantees
            ]
            if kept_guarantees:
                manufacturing["finished_hole_guarantees"] = kept_guarantees
            else:
                manufacturing.pop("finished_hole_guarantees", None)
        if dropped:
            kept: list[object] = []
            remapped: dict[int, str] = {}
            for row, declaration in enumerate(data["wire_terminations"]):
                if row in dropped:
                    continue
                if row in errors.wires:
                    remapped[len(kept)] = errors.wires[row]
                kept.append(declaration)
            data["wire_terminations"] = kept
            errors.wires = remapped
        if dropped_no_lead:
            data["no_lead_pads"] = [
                declaration
                for row, declaration in enumerate(data["no_lead_pads"])
                if row not in dropped_no_lead
            ]
        if dropped_pin_in_paste:
            manufacturing = data["requirements"]["manufacturing"]
            kept_pin_in_paste = [
                declaration
                for row, declaration in enumerate(manufacturing.get("pin_in_paste_pads") or [])
                if row not in dropped_pin_in_paste
            ]
            if kept_pin_in_paste:
                manufacturing["pin_in_paste_pads"] = kept_pin_in_paste
            else:
                manufacturing.pop("pin_in_paste_pads", None)
    return ProjectSpec.model_validate(data), errors


# ---------------------------------------------------------------------------
# Reference-range expansion
# ---------------------------------------------------------------------------

_REF_RE = re.compile(r"^([A-Za-z]+)(\d+)([A-Za-z]*)$")


def expand_ref_range(
    ref_spec: str, *, preserve_spelling: bool = False, allow_groups: bool = True
) -> list[str]:
    """Expand reference groups and ranges, preserving their first occurrence.

    Examples::

        expand_ref_range("U1")              -> ["U1"]
        expand_ref_range("Q1-Q4")           -> ["Q1", "Q2", "Q3", "Q4"]
        expand_ref_range("Q1A-Q3A")         -> ["Q1A", "Q2A", "Q3A"]
        expand_ref_range("Q09A-Q10A")       -> ["Q09A", "Q10A"]
        expand_ref_range("Q01A-Q1A")        -> ["Q01A-Q1A"]  (mixed spelling: literal)
        expand_ref_range("R01-R02")         -> ["R1", "R2"]
        expand_ref_range("R10-R12")         -> ["R10", "R11", "R12"]
        expand_ref_range("R30,R32,R36-R38") -> ["R30", "R32", "R36", "R37", "R38"]
        expand_ref_range("R1,,R4,")         -> ["R1", "R4"]

    Empty comma-separated members are skipped unless all members are empty.
    A range that cannot be parsed selects its literal spelling.
    Callers that accept only a single selector can disable comma grouping.

    With ``preserve_spelling=True`` unsuffixed ranges keep the starting digit
    width as well (``TP01-TP02`` -> ``["TP01", "TP02"]``), so the expansion
    names the literal designators written, never their normalised forms.
    """
    if allow_groups and "," in ref_spec:
        refs: dict[str, None] = {}
        for member in ref_spec.split(","):
            if not member.strip():
                continue
            for ref in expand_ref_range(member, preserve_spelling=preserve_spelling):
                refs[ref] = None
        return list(refs) if refs else [ref_spec.strip()]

    if "-" not in ref_spec:
        return [ref_spec.strip()]

    parts = ref_spec.split("-", 1)
    start_match = _REF_RE.match(parts[0].strip())
    end_match = _REF_RE.match(parts[1].strip())

    if not start_match or not end_match:
        # Not a valid range -- return the raw string
        return [ref_spec.strip()]

    prefix, _, suffix = start_match.groups()
    if (prefix, suffix) != (end_match.group(1), end_match.group(3)):
        return [ref_spec.strip()]

    start_digits = start_match.group(2)
    end_digits = end_match.group(2)
    num_start = int(start_digits)
    num_end = int(end_digits)

    if num_start > num_end:
        return [ref_spec.strip()]

    numbers = range(num_start, num_end + 1)
    if not suffix and not preserve_spelling:
        # Existing unsuffixed intervals identify parts by prefix and integer.
        return [f"{prefix}{n}" for n in numbers]

    # Suffixed designators preserve the starting digit width. Both endpoints
    # must agree with that spelling before the interval selects physical parts.
    width = len(start_digits)
    if f"{num_end:0{width}d}" != end_digits:
        return [ref_spec.strip()]

    return [f"{prefix}{n:0{width}d}{suffix}" for n in numbers]


# ---------------------------------------------------------------------------
# Overlay report
# ---------------------------------------------------------------------------


@dataclass
class SpecOverlayEntry:
    """Record of a single spec-to-BOM overlay application."""

    reference: str
    mpn: str
    lcsc: str
    matched: bool  # True if a BOM item with this reference was found


@dataclass
class SpecOverlayReport:
    """Summary of spec overlay results."""

    entries: list[SpecOverlayEntry] = field(default_factory=list)

    @property
    def total(self) -> int:
        return len(self.entries)

    @property
    def matched(self) -> int:
        return len([e for e in self.entries if e.matched])

    @property
    def unmatched(self) -> int:
        return len([e for e in self.entries if not e.matched])

    @property
    def unmatched_refs(self) -> list[str]:
        return [e.reference for e in self.entries if not e.matched]

    def summary_lines(self) -> list[str]:
        lines = [f"Spec overlay: {self.matched} applied, {self.unmatched} unmatched"]
        if self.unmatched_refs:
            lines.append(f"  Unmatched spec refs: {', '.join(self.unmatched_refs)}")
        return lines


def resolved_refs(report: SpecOverlayReport) -> set[str]:
    """Return references the spec overlay explicitly resolved.

    A reference counts as resolved if a matching spec ``bom_entries`` entry
    set either an LCSC part number directly, **or** an explicit manufacturer
    part number (``mpn``) with no LCSC -- a deliberate non-LCSC supplier
    selection (e.g. a Samtec/Digikey-only connector).

    Both cases must be exempted from downstream generic (value, footprint)
    LCSC auto-matching: an MPN-only match still represents explicit
    sourcing intent that a generic catalog search cannot verify, and must
    never be silently overridden by a guessed LCSC part (issue #4995).
    Previously only entries with a non-empty ``lcsc`` were included here,
    so an MPN-only spec entry (no LCSC) remained eligible for generic
    auto-matching -- exactly the gap that let a Samtec header pick up an
    unrelated JLCPCB catalog part.
    """
    return {e.reference for e in report.entries if e.matched and (e.mpn or e.lcsc)}


def declared_exemptions(bom_entries: list[BOMEntry]) -> dict[str, tuple[str, str]]:
    """Map each ref declared ``exempt`` in the spec to ``(category, reason)``.

    Ranges (``Q1-Q4``) are expanded.  Only entries carrying ``exempt`` are
    returned; the spec schema guarantees a non-empty reason (issue #8261).
    """
    out: dict[str, tuple[str, str]] = {}
    for entry in bom_entries:
        cat = entry.exempt
        if cat is None:
            continue
        for ref in expand_ref_range(entry.ref):
            out[ref] = (str(cat), entry.exempt_reason or "")
    return out


# ---------------------------------------------------------------------------
# Spec auto-detection
# ---------------------------------------------------------------------------


def _find_spec_in_dir(directory: Path) -> Path | None:
    """Check a single directory for a ``.kct`` spec file.

    Prefers ``project.kct``; falls back to the first ``.kct`` found.
    Warns if multiple ``.kct`` files exist and none is named ``project.kct``.

    Returns ``None`` when no spec file is found in *directory*.
    """
    project_kct = directory / "project.kct"
    if project_kct.is_file():
        return project_kct

    kct_files = sorted(directory.glob("*.kct"))
    if not kct_files:
        return None

    if len(kct_files) > 1:
        logger.warning(
            "Multiple .kct files found in %s; using %s. "
            "Rename the primary spec to 'project.kct' to suppress this warning.",
            directory,
            kct_files[0].name,
        )

    return kct_files[0]


def find_spec_file(project_dir: Path) -> Path | None:
    """Locate a ``.kct`` spec file in *project_dir* or its ancestors.

    Searches *project_dir* first, then walks up parent directories until a
    ``.kct`` file is found, the filesystem root is reached, or a ``.git``
    directory is encountered (to avoid escaping the repository).

    Within each directory, ``project.kct`` is preferred over other ``.kct``
    files.

    Returns ``None`` when no spec file is found.
    """
    current = project_dir.resolve()

    while True:
        result = _find_spec_in_dir(current)
        if result is not None:
            if current != project_dir.resolve():
                logger.info(
                    "Auto-detected spec file in parent directory: %s",
                    result,
                )
            return result

        # Stop if we hit a .git boundary (don't escape the repo)
        if (current / ".git").exists():
            return None

        parent = current.parent
        # Stop at filesystem root
        if parent == current:
            return None

        current = parent


# ---------------------------------------------------------------------------
# Core overlay function
# ---------------------------------------------------------------------------


def apply_spec_overlay(
    items: list[BOMItem],
    bom_entries: list[BOMEntry],
) -> SpecOverlayReport:
    """Apply spec BOM entries onto *items* in place.

    For each :class:`BOMEntry`, the function expands reference ranges and
    looks for a ``BOMItem`` with a matching ``reference``.  When found the
    item's ``mpn`` and ``lcsc`` fields are overwritten with the spec values
    (if the spec value is non-empty / non-None).

    Args:
        items: BOM items to mutate.
        bom_entries: Entries from the project spec.

    Returns:
        A :class:`SpecOverlayReport` summarising what was applied.
    """
    report = SpecOverlayReport()

    # Build lookup: reference -> BOMItem
    ref_to_item: dict[str, BOMItem] = {item.reference: item for item in items}

    for entry in bom_entries:
        refs = expand_ref_range(entry.ref)
        for ref in refs:
            item = ref_to_item.get(ref)
            if item is None:
                logger.warning(
                    "Spec BOM entry ref '%s' does not match any schematic component",
                    ref,
                )
                report.entries.append(
                    SpecOverlayEntry(
                        reference=ref,
                        mpn=entry.part,
                        lcsc=entry.lcsc or "",
                        matched=False,
                    )
                )
                continue

            # Overlay MPN
            if entry.part:
                item.mpn = entry.part

            # Overlay LCSC
            if entry.lcsc:
                item.lcsc = entry.lcsc

            report.entries.append(
                SpecOverlayEntry(
                    reference=ref,
                    mpn=entry.part,
                    lcsc=entry.lcsc or "",
                    matched=True,
                )
            )
            logger.info(
                "Spec overlay: %s -> mpn=%s lcsc=%s",
                ref,
                entry.part,
                entry.lcsc or "(none)",
            )

    return report
