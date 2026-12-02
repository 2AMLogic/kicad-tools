"""Assembly package-lead air clearance for ``kct creepage`` (Issue #11438).

The creepage census screens 2D PCB copper.  A board therefore passes whenever
its lands and tracks clear the requirement even when the fitted component's
exposed 3D leads have a smaller through-air gap (a TO-247 whose shoulders sit
closer than its lands).  This module adds a separate, opt-in result that keeps
the two verdicts apart:

* ``board_passed`` -- the PCB copper census verdict, unchanged;
* ``assembly_clearance`` -- one row per component pin pair that bridges an
  audited net pair, either *assessed* (a measured through-air distance between
  the two pins' mapped conductor solids) or *unassessed* (a structured reason:
  no pin-to-solid assignment, a single fused solid, no readable portable STEP
  model, non-planar geometry).  An unassessed row is never a pass.

Pin-to-solid assignments come from a reviewed sidecar (``<board>.package-
leads.json`` or ``--package-leads``); nothing is inferred from pad proximity,
because bent leads, exposed tabs and fused compounds make that unsafe.

Geometry is read with a pure-Python / NumPy STEP reader (no ``cadquery``) for
planar solids: every planar face of an assigned solid becomes a planar polygon
with holes, and the distance between two solids is the exact minimum over
vertex-to-face and edge-to-edge candidates -- the only two places the closest
points of disjoint polyhedra can lie -- with ``0.0 mm`` when the surfaces cross
or one solid contains the other.  When an assigned conductor carries curved or
free-form STEP surfaces (for example bent leads with ``CIRCLE`` and
``CYLINDRICAL_SURFACE`` shanks), the optional ``models`` extra (Open CASCADE
``OCP`` / ``BRepExtrema_DistShapeShape``) is queried lazily for the exact
B-rep minimum and witness points; if the optional backend is absent or cannot
establish a minimum for the complete conductors, the pair stays unassessed
under ``non_planar_step_geometry`` rather than being approximated.

Placement: the footprint's ``(model ...)`` node is applied as
``Rz(-rz) . Ry(-ry) . Rx(-rx) . (scale * p) + offset`` in the y-up model frame
(the convention :class:`kicad_tools.validate.package_envelope.ModelTransform`
documents), the result is mapped ``(x, -y, z)`` into the footprint's y-down
frame, a back-side footprint is turned under the board ``(x, y, -z)`` -- the
y mirror KiCad applies to a flipped footprint's children, plus the side swap
-- and the footprint's ``(at x y rot)`` is applied through
:func:`kicad_tools.core.geometry.rotate_pad_offset`, the pcbnew-verified pad
rotation.  Within a STEP assembly, occurrences are placed by their
``ITEM_DEFINED_TRANSFORMATION``: per ISO 10303-43 its first item lies in the
child's frame and its second in the parent's, so the child is carried into the
parent by ``M(item_2) . M(item_1)^-1``; a relation whose child side no product
structure identifies is skipped rather than traversed in a guessed direction.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np

from kicad_tools._shapely import require_shapely
from kicad_tools.creepage._json import unique_fields
from kicad_tools.creepage.engine import _PASS_TOLERANCE, BOARD_EDGE_LABEL
from kicad_tools.pcb.model_audit import is_library_rooted_ref
from kicad_tools.validate.package_envelope import (
    _LHS_RE,
    _NAME_RE,
    _RHS_RE,
    ModelTransform,
    StepError,
    _is_hidden,
    _ref_of,
    _top_level_fields,
    _xyz,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from collections.abc import Sequence

    from kicad_tools.creepage.engine import CreepageReport
    from kicad_tools.schema.pcb import PCB

__all__ = [
    "ASSEMBLY_CLEARANCE_NOTICE",
    "GEOMETRY_BASES",
    "SIDECAR_SUFFIX",
    "SIDECAR_VERSION",
    "UNASSESSED_REASONS",
    "AssemblyClearanceReport",
    "PackageLeadDeclaration",
    "PackageLeadDeclarationError",
    "PinPairClearance",
    "evaluate_assembly_clearance",
    "package_leads_from_dict",
    "package_leads_sidecar_path",
    "read_package_leads_sidecar",
]

SIDECAR_VERSION = 1
SIDECAR_SUFFIX = ".package-leads.json"

#: What a declared model's geometry is: a nominal STEP body, or a model built
#: at the manufacturer's guaranteed worst-case minimum dimensions.
GEOMETRY_BASES: tuple[str, ...] = ("nominal_step", "manufacturer_min")

ASSEMBLY_CLEARANCE_NOTICE = (
    "assembly_clearance evaluates through-air distance between mapped conductor "
    "solids only; molded-package surface creepage requires separate evidence."
)

#: Where ``point_a_mm`` / ``point_b_mm`` live: the census ``witness`` frame.
POINT_FRAME = "board mm in the pairs[].witness frame; z above the footprint's copper face"

STATUS_PASS = "pass"
STATUS_FAIL = "fail"
STATUS_UNASSESSED = "unassessed"

REASON_MISSING_PIN_ASSIGNMENTS = "missing_pin_assignments"
REASON_SINGLE_FUSED_SOLID = "single_fused_solid"
REASON_NO_MODEL = "no_model"
REASON_NON_PORTABLE_MODEL = "non_portable_model"
REASON_MODEL_MISSING = "model_missing"
REASON_MODEL_UNREADABLE = "model_unreadable"
REASON_NON_PLANAR = "non_planar_step_geometry"
UNASSESSED_REASONS: tuple[str, ...] = (
    REASON_MISSING_PIN_ASSIGNMENTS,
    REASON_SINGLE_FUSED_SOLID,
    REASON_NO_MODEL,
    REASON_NON_PORTABLE_MODEL,
    REASON_MODEL_MISSING,
    REASON_MODEL_UNREADABLE,
    REASON_NON_PLANAR,
)

CLEARANCE_SOURCE_DERIVED = "derived"
CLEARANCE_SOURCE_MANUAL = "manual (--min)"

_PROJECT_VARIABLE = "KIPRJMOD"
_VARIABLE = re.compile(r"\$\{([^}]+)\}")
_EMBED_PREFIX = "kicad-embed://"
_WINDOWS_ABSOLUTE = re.compile(r"^[A-Za-z]:/")

_TOP_LEVEL_KEYS = frozenset({"version", "packages"})
_PACKAGE_KEYS = frozenset(
    {"references", "lib_id", "model", "geometry_basis", "source", "pin_solids"}
)

# Geometric tolerances (mm).
_PLANAR_TOL = 1e-6
_COINCIDENT_TOL = 1e-9


# ---------------------------------------------------------------------------
# Sidecar
# ---------------------------------------------------------------------------


class PackageLeadDeclarationError(ValueError):
    """A package-lead declaration that cannot be honoured exactly as written."""


@dataclass(frozen=True)
class PackageLeadDeclaration:
    """One package's pin-to-solid assignment, as declared."""

    references: tuple[str, ...] | None
    lib_id: str | None
    #: Project-relative STEP path (``${KIPRJMOD}/...``), or ``None`` to use the
    #: footprint's own ``(model ...)`` reference.
    model: str | None
    geometry_basis: str
    source: str | None
    #: pad number -> solid names belonging exclusively to that pin
    pin_solids: dict[str, tuple[str, ...]]

    def matches(self, reference: str, lib_id: str) -> bool:
        if self.references is not None and reference in self.references:
            return True
        return self.lib_id is not None and lib_id == self.lib_id


def package_leads_sidecar_path(pcb_path: Path | str) -> Path:
    board = Path(pcb_path)
    return board.with_suffix(SIDECAR_SUFFIX)


def _project_relative(label: str, value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise PackageLeadDeclarationError(
            f"{label}: model must be a non-empty project-relative STEP path"
        )
    text = value.strip().replace("\\", "/")
    if (
        text.startswith(_EMBED_PREFIX)
        or text.startswith("~")
        or os.path.isabs(text)
        or _WINDOWS_ABSOLUTE.match(text)
    ):
        raise PackageLeadDeclarationError(
            f"{label}: model {text!r} is absolute or embedded; it must be project-relative"
        )
    foreign = [m.group(1) for m in _VARIABLE.finditer(text) if m.group(1) != _PROJECT_VARIABLE]
    if foreign:
        raise PackageLeadDeclarationError(
            f"{label}: model may use only ${{{_PROJECT_VARIABLE}}}, not ${{{foreign[0]}}}"
        )
    return text


def _parse_package(record: Any, index: int) -> PackageLeadDeclaration:
    label = f"packages[{index}]"
    if not isinstance(record, dict):
        raise PackageLeadDeclarationError(f"{label}: the entry is not a JSON object")
    unknown = sorted(set(record) - _PACKAGE_KEYS)
    if unknown:
        raise PackageLeadDeclarationError(f"{label}: unknown key(s) {', '.join(unknown)}")

    references: tuple[str, ...] | None = None
    raw_refs = record.get("references")
    if raw_refs is not None:
        if not isinstance(raw_refs, list) or not raw_refs:
            raise PackageLeadDeclarationError(
                f"{label}: references must be a non-empty list of reference designators"
            )
        if any(not isinstance(r, str) or not r.strip() for r in raw_refs):
            raise PackageLeadDeclarationError(
                f"{label}: references must list non-empty reference designators"
            )
        references = tuple(r.strip() for r in raw_refs)
    lib_id = record.get("lib_id")
    if lib_id is not None and (not isinstance(lib_id, str) or not lib_id.strip()):
        raise PackageLeadDeclarationError(f"{label}: lib_id must be a non-empty string")
    if references is None and lib_id is None:
        raise PackageLeadDeclarationError(f"{label}: names neither references nor a lib_id")

    model = record.get("model")
    model = _project_relative(label, model) if model is not None else None

    basis = record.get("geometry_basis")
    if basis not in GEOMETRY_BASES:
        raise PackageLeadDeclarationError(
            f"{label}: geometry_basis must be one of {', '.join(GEOMETRY_BASES)}"
        )
    source = record.get("source")
    if source is not None and not isinstance(source, str):
        raise PackageLeadDeclarationError(f"{label}: source must be a string")

    pin_solids_raw = record.get("pin_solids")
    if not isinstance(pin_solids_raw, dict) or not pin_solids_raw:
        raise PackageLeadDeclarationError(
            f"{label}: pin_solids must be a non-empty object of pad number -> solid name(s)"
        )
    pin_solids: dict[str, tuple[str, ...]] = {}
    for pad, names in pin_solids_raw.items():
        pad_label = f"{label}: pin_solids[{pad!r}]"
        if not isinstance(pad, str) or not pad.strip():
            raise PackageLeadDeclarationError(
                f"{pad_label}: the pad number must be a non-empty string"
            )
        if isinstance(names, str):
            names = [names]
        if (
            not isinstance(names, list)
            or not names
            or any(not isinstance(n, str) or not n.strip() for n in names)
        ):
            raise PackageLeadDeclarationError(
                f"{pad_label}: must name one solid or a non-empty list of solids"
            )
        pin_solids[pad.strip()] = tuple(dict.fromkeys(n.strip() for n in names))

    return PackageLeadDeclaration(
        references=references,
        lib_id=lib_id.strip() if lib_id else None,
        model=model,
        geometry_basis=basis,
        source=source,
        pin_solids=pin_solids,
    )


def package_leads_from_dict(
    data: Any, *, source: str = "package-lead declaration"
) -> list[PackageLeadDeclaration]:
    """Validate a package-lead declaration; every refusal names the offending entry."""
    if not isinstance(data, dict):
        raise PackageLeadDeclarationError(f"{source}: not a JSON object")
    if data.get("version") != SIDECAR_VERSION:
        raise PackageLeadDeclarationError(
            f"{source}: not a version {SIDECAR_VERSION} package-lead declaration"
        )
    unknown = sorted(set(data) - _TOP_LEVEL_KEYS)
    if unknown:
        raise PackageLeadDeclarationError(f"{source}: unknown key(s) {', '.join(unknown)}")
    packages = data.get("packages")
    if not isinstance(packages, list):
        raise PackageLeadDeclarationError(f"{source}: missing 'packages' list")
    return [_parse_package(record, i) for i, record in enumerate(packages)]


def read_package_leads_sidecar(pcb_path: Path | str) -> list[PackageLeadDeclaration] | None:
    """The board's declarations, or ``None`` when the board carries no sidecar."""
    path = package_leads_sidecar_path(pcb_path)
    if not path.is_file():
        board = Path(pcb_path)
        path = board.with_name(board.name + SIDECAR_SUFFIX)
        if not path.is_file():
            return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_fields)
    except (OSError, ValueError) as exc:
        raise PackageLeadDeclarationError(f"{path.name}: unreadable: {exc}") from exc
    return package_leads_from_dict(data, source=path.name)


# ---------------------------------------------------------------------------
# Report model
# ---------------------------------------------------------------------------


@dataclass
class PinPairClearance:
    """One component pin pair on an audited net pair."""

    footprint: str
    pin_pair: tuple[str, str]
    nets: tuple[str, str]
    applicable_clearance_mm: float
    clearance_source: str
    status: str = STATUS_UNASSESSED
    reason: str | None = None
    detail: str | None = None
    air_clearance_mm: float | None = None
    margin_mm: float | None = None
    point_a_mm: tuple[float, float, float] | None = None
    point_b_mm: tuple[float, float, float] | None = None
    solid_a: str | None = None
    solid_b: str | None = None
    model: dict[str, Any] | None = None

    @property
    def passed(self) -> bool | None:
        """``None`` for an unassessed row -- an unassessed termination is never a pass."""
        if self.status == STATUS_UNASSESSED or self.air_clearance_mm is None:
            return None
        return self.air_clearance_mm >= self.applicable_clearance_mm - _PASS_TOLERANCE

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "footprint": self.footprint,
            "pin_pair": [self.pin_pair[0], self.pin_pair[1]],
            "nets": [self.nets[0], self.nets[1]],
            "status": self.status,
            "applicable_clearance_mm": round(self.applicable_clearance_mm, 4),
            "clearance_source": self.clearance_source,
            "air_clearance_mm": (
                round(self.air_clearance_mm, 4) if self.air_clearance_mm is not None else None
            ),
            "margin_mm": round(self.margin_mm, 4) if self.margin_mm is not None else None,
            "point_a_mm": [round(v, 4) for v in self.point_a_mm] if self.point_a_mm else None,
            "point_b_mm": [round(v, 4) for v in self.point_b_mm] if self.point_b_mm else None,
            "solid_a": self.solid_a,
            "solid_b": self.solid_b,
            "pass": self.passed,
        }
        if self.status == STATUS_UNASSESSED:
            d["reason"] = self.reason
            d["detail"] = self.detail
        if self.model is not None:
            d["model"] = self.model
        return d


@dataclass
class AssemblyClearanceReport:
    """The separate assembly lead-clearance result attached to a census."""

    pin_pairs: list[PinPairClearance] = field(default_factory=list)
    basis: str = ASSEMBLY_CLEARANCE_NOTICE

    @property
    def assessed_count(self) -> int:
        return sum(1 for r in self.pin_pairs if r.status != STATUS_UNASSESSED)

    @property
    def failing_count(self) -> int:
        return sum(1 for r in self.pin_pairs if r.status == STATUS_FAIL)

    @property
    def unassessed_count(self) -> int:
        return sum(1 for r in self.pin_pairs if r.status == STATUS_UNASSESSED)

    @property
    def status(self) -> str:
        if self.failing_count:
            return STATUS_FAIL
        if self.unassessed_count:
            return STATUS_UNASSESSED
        return STATUS_PASS

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "basis": self.basis,
            "point_frame": POINT_FRAME,
            "pin_pair_count": len(self.pin_pairs),
            "assessed_count": self.assessed_count,
            "failing_count": self.failing_count,
            "unassessed_count": self.unassessed_count,
            "pin_pairs": [r.to_dict() for r in self.pin_pairs],
        }


# ---------------------------------------------------------------------------
# The board: footprints, their models and their pins
# ---------------------------------------------------------------------------


@dataclass
class _ModelNode:
    raw: str
    transform: ModelTransform
    portable: bool
    resolved: Path | None


@dataclass
class _BoardFootprint:
    reference: str
    lib_id: str
    back: bool
    anchor: tuple[float, float]
    rotation: float
    models: list[_ModelNode] = field(default_factory=list)
    #: pad number -> the distinct net names its connected pads carry
    pins: dict[str, list[str]] = field(default_factory=dict)
    pad_numbers: set[str] = field(default_factory=set)


def _is_portable(raw: str) -> bool:
    if not raw or raw.startswith(_EMBED_PREFIX) or raw.startswith("~"):
        return False
    if os.path.isabs(raw) or _WINDOWS_ABSOLUTE.match(raw):
        return False
    return not is_library_rooted_ref(raw)


def _resolve_project_path(raw: str, pcb_dir: Path) -> Path:
    expanded = raw.replace("${" + _PROJECT_VARIABLE + "}", str(pcb_dir))
    path = Path(expanded).expanduser()
    return path if path.is_absolute() else pcb_dir / path


def _board_footprints(pcb: PCB, pcb_path: Path) -> list[_BoardFootprint]:
    """Footprints in file order with their visible ``(model ...)`` nodes and pins.

    A footprint's library id is its ``(footprint "lib:name" ...)`` name, the
    ``Footprint.name`` field.  Pads sharing a number (thermal pads, split
    pads) are one pin; a pin on several nets keeps each of them.
    """
    pcb_dir = pcb_path.resolve().parent
    out: list[_BoardFootprint] = []
    for fp in pcb.footprints:
        entry = _BoardFootprint(
            reference=fp.reference,
            lib_id=fp.name,
            back=fp.layer.startswith("B."),
            anchor=(float(fp.position[0]), float(fp.position[1])),
            rotation=float(fp.rotation),
        )
        for pad in fp.pads:
            entry.pad_numbers.add(pad.number)
            if pad.net_name:
                nets = entry.pins.setdefault(pad.number, [])
                if pad.net_name not in nets:
                    nets.append(pad.net_name)
        node = fp.__dict__.get("_sexp_node")
        for model in node.find_all("model") if node is not None else ():
            if _is_hidden(model):
                continue
            raw = str(model.get_first_atom() or "")
            portable = _is_portable(raw)
            entry.models.append(
                _ModelNode(
                    raw=raw,
                    transform=ModelTransform.from_node(model),
                    portable=portable,
                    resolved=_resolve_project_path(raw, pcb_dir) if portable else None,
                )
            )
        out.append(entry)
    return out


# ---------------------------------------------------------------------------
# STEP: entities
# ---------------------------------------------------------------------------

Vec3 = tuple[float, float, float]

_PART_NAME_RE = re.compile(r"([A-Za-z_][A-Za-z_0-9]*)\s*\(")
_STRING_RE = re.compile(r"'((?:[^']|'')*)'")
_REF_RE = re.compile(r"#\s*(\d+)")
_WRAPPER_CURVES = frozenset({"TRIMMED_CURVE", "SURFACE_CURVE", "SEAM_CURVE", "INTERSECTION_CURVE"})
_RELATIONSHIP_TYPES = frozenset(
    {
        "REPRESENTATION_RELATIONSHIP",
        "REPRESENTATION_RELATIONSHIP_WITH_TRANSFORMATION",
        "SHAPE_REPRESENTATION_RELATIONSHIP",
    }
)
_REP_TYPES = frozenset(
    {
        "SHAPE_REPRESENTATION",
        "ADVANCED_BREP_SHAPE_REPRESENTATION",
        "MANIFOLD_SURFACE_SHAPE_REPRESENTATION",
        "GEOMETRICALLY_BOUNDED_SURFACE_SHAPE_REPRESENTATION",
        "GEOMETRICALLY_BOUNDED_WIREFRAME_SHAPE_REPRESENTATION",
        "EDGE_BASED_WIREFRAME_SHAPE_REPRESENTATION",
    }
)


def _matching_paren(text: str, open_index: int) -> int:
    depth = 0
    in_string = False
    i = open_index
    n = len(text)
    while i < n:
        ch = text[i]
        if in_string:
            if ch == "'":
                if i + 1 < n and text[i + 1] == "'":
                    i += 2
                    continue
                in_string = False
        elif ch == "'":
            in_string = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _unquote(text: str) -> str:
    match = _STRING_RE.fullmatch(text.strip())
    if match is None:
        return "" if text.strip() in ("$", "*") else text.strip()
    return match.group(1).replace("''", "'")


def _flag(field_text: str | None) -> bool:
    return field_text is None or field_text.strip().upper() != ".F."


def _refs(field_text: str | None) -> list[int]:
    if not field_text:
        return []
    return [int(m.group(1)) for m in _REF_RE.finditer(field_text)]


def _field(fields: list[str], index: int) -> str | None:
    return fields[index] if index < len(fields) else None


def _instance_parts(rhs: str) -> list[tuple[str, list[str]]]:
    """``(name, fields)`` for a simple instance, or every part of a complex one."""
    s = rhs.strip()
    if not s.startswith("("):
        match = _NAME_RE.match(s)
        if match is None:
            return []
        close = _matching_paren(s, match.end() - 1)
        if close < 0:
            return []
        return [(match.group(1).upper(), _top_level_fields(s[match.end() : close]))]
    close = _matching_paren(s, 0)
    inner = s[1:] if close < 0 else s[1:close]
    parts: list[tuple[str, list[str]]] = []
    pos = 0
    while (match := _PART_NAME_RE.search(inner, pos)) is not None:
        part_close = _matching_paren(inner, match.end() - 1)
        if part_close < 0:
            break
        parts.append((match.group(1).upper(), _top_level_fields(inner[match.end() : part_close])))
        pos = part_close + 1
    return parts


def _statements(text: str):
    """``(entity id, right-hand side)`` for every statement, in linear time."""
    pos = 0
    while (lhs := _LHS_RE.search(text, pos)) is not None:
        rest = _RHS_RE.match(text, lhs.end())
        if rest is None:
            nxt = text.find(";", lhs.end())
            pos = len(text) if nxt < 0 else nxt + 1
            continue
        pos = rest.end()
        yield int(lhs.group(1)), rest.group(1)


def _header_description(text: str) -> str:
    start = text.find("FILE_DESCRIPTION")
    if start < 0:
        return ""
    open_index = text.find("(", start)
    if open_index < 0:
        return ""
    close = _matching_paren(text, open_index)
    if close < 0:
        return ""
    inner = text[open_index + 1 : close]
    # The description set is the first, parenthesised parameter; what follows
    # it is the implementation level, which is not a description.
    list_open = inner.find("(")
    if list_open < 0:
        return ""
    list_close = _matching_paren(inner, list_open)
    if list_close < 0:
        return ""
    return "; ".join(_STRING_RE.findall(inner[list_open + 1 : list_close]))


@dataclass
class _StepData:
    names: dict[int, frozenset[str]] = field(default_factory=dict)
    points: dict[int, Vec3] = field(default_factory=dict)
    directions: dict[int, Vec3] = field(default_factory=dict)
    placements: dict[int, tuple[int | None, int | None, int | None]] = field(default_factory=dict)
    vertex_points: dict[int, int | None] = field(default_factory=dict)
    edge_curves: dict[int, tuple[int | None, int | None, int | None]] = field(default_factory=dict)
    wrappers: dict[int, int | None] = field(default_factory=dict)
    oriented_edges: dict[int, tuple[int | None, bool]] = field(default_factory=dict)
    edge_loops: dict[int, list[int]] = field(default_factory=dict)
    poly_loops: dict[int, list[int]] = field(default_factory=dict)
    face_bounds: dict[int, tuple[int | None, bool]] = field(default_factory=dict)
    outer_bounds: set[int] = field(default_factory=set)
    faces: dict[int, tuple[list[int], int | None]] = field(default_factory=dict)
    oriented_faces: dict[int, tuple[int | None, bool]] = field(default_factory=dict)
    shells: dict[int, list[int]] = field(default_factory=dict)
    solids: dict[int, tuple[str, list[int]]] = field(default_factory=dict)
    reps: dict[int, list[int]] = field(default_factory=dict)
    rep_context: dict[int, int | None] = field(default_factory=dict)
    context_units: dict[int, list[int]] = field(default_factory=dict)
    millimetres: set[int] = field(default_factory=set)
    product_names: dict[int, str] = field(default_factory=dict)
    pdf_product: dict[int, int | None] = field(default_factory=dict)
    pdef_pdf: dict[int, int | None] = field(default_factory=dict)
    pds_definition: dict[int, int | None] = field(default_factory=dict)
    sdr: dict[int, int] = field(default_factory=dict)
    nau: dict[int, list[int]] = field(default_factory=dict)
    cdsr: list[tuple[int | None, int | None]] = field(default_factory=list)
    rep_rel: dict[int, tuple[str, int | None, int | None, list[int]]] = field(default_factory=dict)
    idt: dict[int, tuple[int | None, int | None]] = field(default_factory=dict)
    rep_maps: dict[int, tuple[int | None, int | None]] = field(default_factory=dict)
    mapped_items: dict[int, tuple[int | None, int | None]] = field(default_factory=dict)


def _scan_step(text: str) -> _StepData:
    data = _StepData()
    for entity_id, rhs in _statements(text):
        parts = _instance_parts(rhs)
        if not parts:
            continue
        data.names[entity_id] = frozenset(name for name, _ in parts)
        if any(name in _RELATIONSHIP_TYPES for name, _ in parts):
            _scan_relationship(data, entity_id, parts)
            continue
        for name, f in parts:
            _scan_entity(data, entity_id, name, f)
    return data


def _scan_relationship(data: _StepData, entity_id: int, parts: list[tuple[str, list[str]]]) -> None:
    """Record a representation relationship, plain or with a transformation.

    Part 21 writes a relationship with a transformation as a complex instance
    whose ``REPRESENTATION_RELATIONSHIP`` part carries name, description and
    the two representations while the ``..._WITH_TRANSFORMATION`` part carries
    only the operator, so the parts are read together; a flat single-part
    spelling of the whole relationship is accepted as well.
    """
    bases = [
        f
        for name, f in parts
        if name in ("REPRESENTATION_RELATIONSHIP", "SHAPE_REPRESENTATION_RELATIONSHIP")
    ]
    transformed = [
        f for name, f in parts if name == "REPRESENTATION_RELATIONSHIP_WITH_TRANSFORMATION"
    ]
    operator_part: list[str] | None = transformed[0] if transformed else None
    base = next((f for f in bases if len(f) >= 4), [])
    if operator_part is None:
        data.rep_rel[entity_id] = ("plain", _ref_of(_field(base, 2)), _ref_of(_field(base, 3)), [])
        return
    if len(operator_part) >= 5:
        base, operator_part = operator_part, operator_part[4:]
    operators = _refs(_field(operator_part, 0)) if operator_part else []
    data.rep_rel[entity_id] = (
        "transform",
        _ref_of(_field(base, 2)),
        _ref_of(_field(base, 3)),
        operators,
    )


def _scan_entity(data: _StepData, entity_id: int, name: str, f: list[str]) -> None:
    if name == "CARTESIAN_POINT":
        point = _xyz(f[1]) if len(f) > 1 else None
        if point is not None:
            data.points[entity_id] = point
    elif name == "DIRECTION":
        direction = _xyz(f[1]) if len(f) > 1 else None
        if direction is not None:
            data.directions[entity_id] = direction
    elif name == "AXIS2_PLACEMENT_3D":
        data.placements[entity_id] = (
            _ref_of(_field(f, 1)),
            _ref_of(_field(f, 2)),
            _ref_of(_field(f, 3)),
        )
    elif name == "VERTEX_POINT":
        data.vertex_points[entity_id] = _ref_of(_field(f, 1))
    elif name == "EDGE_CURVE":
        data.edge_curves[entity_id] = (
            _ref_of(_field(f, 1)),
            _ref_of(_field(f, 2)),
            _ref_of(_field(f, 3)),
        )
    elif name in _WRAPPER_CURVES:
        data.wrappers[entity_id] = _ref_of(_field(f, 1))
    elif name == "ORIENTED_EDGE":
        data.oriented_edges[entity_id] = (_ref_of(_field(f, 3)), _flag(_field(f, 4)))
    elif name == "EDGE_LOOP":
        data.edge_loops[entity_id] = _refs(_field(f, 1))
    elif name == "POLY_LOOP":
        data.poly_loops[entity_id] = _refs(_field(f, 1))
    elif name == "FACE_OUTER_BOUND":
        data.face_bounds[entity_id] = (_ref_of(_field(f, 1)), _flag(_field(f, 2)))
        data.outer_bounds.add(entity_id)
    elif name == "FACE_BOUND":
        data.face_bounds[entity_id] = (_ref_of(_field(f, 1)), _flag(_field(f, 2)))
    elif name in ("ADVANCED_FACE", "FACE_SURFACE"):
        data.faces[entity_id] = (_refs(_field(f, 1)), _ref_of(_field(f, 2)))
    elif name == "ORIENTED_FACE":
        data.oriented_faces[entity_id] = (_ref_of(_field(f, 3)), _flag(_field(f, 4)))
    elif name in ("CLOSED_SHELL", "OPEN_SHELL"):
        data.shells[entity_id] = _refs(_field(f, 1))
    elif name in ("ORIENTED_CLOSED_SHELL", "ORIENTED_OPEN_SHELL"):
        data.shells[entity_id] = _refs(_field(f, 3))
    elif name == "MANIFOLD_SOLID_BREP":
        data.solids[entity_id] = (_unquote(_field(f, 0) or ""), _refs(_field(f, 1)))
    elif name == "BREP_WITH_VOIDS":
        data.solids[entity_id] = (
            _unquote(_field(f, 0) or ""),
            _refs(_field(f, 1)) + _refs(_field(f, 2)),
        )
    elif name == "FACETED_BREP":
        data.solids[entity_id] = (_unquote(_field(f, 0) or ""), _refs(_field(f, 1)))
    elif name in _REP_TYPES:
        data.reps[entity_id] = _refs(_field(f, 1))
        data.rep_context[entity_id] = _ref_of(_field(f, 2))
    elif name == "GLOBAL_UNIT_ASSIGNED_CONTEXT":
        data.context_units[entity_id] = _refs(f[-1]) if f else []
    elif name == "SI_UNIT" and [part.strip().upper() for part in f] == [".MILLI.", ".METRE."]:
        data.millimetres.add(entity_id)
    elif name == "PRODUCT":
        data.product_names[entity_id] = _unquote(_field(f, 1) or _field(f, 0) or "")
    elif name == "PRODUCT_DEFINITION_FORMATION":
        data.pdf_product[entity_id] = _ref_of(_field(f, 2))
    elif name == "PRODUCT_DEFINITION":
        data.pdef_pdf[entity_id] = _ref_of(_field(f, 2))
    elif name == "PRODUCT_DEFINITION_SHAPE":
        data.pds_definition[entity_id] = _ref_of(_field(f, 2))
    elif name == "SHAPE_DEFINITION_REPRESENTATION":
        definition, representation = _ref_of(_field(f, 0)), _ref_of(_field(f, 1))
        if definition is not None and representation is not None:
            data.sdr[definition] = representation
    elif name == "NEXT_ASSEMBLY_USAGE_OCCURRENCE":
        data.nau[entity_id] = [ref for field_text in f[3:] for ref in _refs(field_text)]
    elif name == "CONTEXT_DEPENDENT_SHAPE_REPRESENTATION":
        data.cdsr.append((_ref_of(_field(f, 0)), _ref_of(_field(f, 1))))
    elif name == "ITEM_DEFINED_TRANSFORMATION":
        data.idt[entity_id] = (_ref_of(_field(f, 2)), _ref_of(_field(f, 3)))
    elif name == "REPRESENTATION_MAP":
        data.rep_maps[entity_id] = (_ref_of(_field(f, 0)), _ref_of(_field(f, 1)))
    elif name == "MAPPED_ITEM":
        data.mapped_items[entity_id] = (_ref_of(_field(f, 1)), _ref_of(_field(f, 2)))


def _unit(v: Vec3 | None) -> np.ndarray | None:
    if v is None:
        return None
    arr = np.asarray(v, dtype=float)
    norm = float(np.linalg.norm(arr))
    return arr / norm if norm > 1e-12 else None


def _placement_matrix(data: _StepData, placement_id: int | None) -> np.ndarray | None:
    """The 4x4 matrix of an ``AXIS2_PLACEMENT_3D`` (columns x, y, z; origin).

    ``None`` when the x axis cannot be established -- a reference direction
    parallel to the axis, or a missing one on an axis that ``(1, 0, 0)``, the
    reader default, does not span.  A guessed rotation would place the leads
    where the model never put them, so such a placement is refused rather than
    approximated.  A ``$`` target (``placement_id`` ``None``) is the identity.
    """
    if placement_id is None:
        return np.eye(4)
    placement = data.placements.get(placement_id)
    if placement is None:
        return None
    location, axis_ref, ref_ref = placement
    if location is None or location not in data.points:
        return None
    origin = np.asarray(data.points[location], dtype=float)
    z = _unit(data.directions.get(axis_ref)) if axis_ref is not None else None
    if z is None:
        return None
    x = _unit(data.directions.get(ref_ref)) if ref_ref is not None else None
    if x is None:
        x = np.array([1.0, 0.0, 0.0])
    if abs(float(np.dot(x, z))) > 1 - 1e-9:
        return None
    x = x - z * float(np.dot(x, z))
    x = x / float(np.linalg.norm(x))
    y = np.cross(z, x)
    m = np.eye(4)
    m[:3, 0], m[:3, 1], m[:3, 2], m[:3, 3] = x, y, z, origin
    return m


def _rigid_inverse(m: np.ndarray) -> np.ndarray:
    out = np.eye(4)
    rot = m[:3, :3]
    out[:3, :3] = rot.T
    out[:3, 3] = -rot.T @ m[:3, 3]
    return out


def _transform_points(points: np.ndarray, matrix: np.ndarray) -> np.ndarray:
    placed: np.ndarray = points @ matrix[:3, :3].T + matrix[:3, 3]
    return placed


def _model_matrix(transform: ModelTransform) -> np.ndarray:
    """``Rz(-rz) . Ry(-ry) . Rx(-rx) . (S p) + o`` as a 4x4 matrix."""
    ax, ay, az = (-math.radians(v) for v in transform.rotate)
    cx, sx, cy, sy, cz, sz = (
        math.cos(ax),
        math.sin(ax),
        math.cos(ay),
        math.sin(ay),
        math.cos(az),
        math.sin(az),
    )
    m = np.eye(4)
    m[:3, :3] = np.array(
        [
            (cz * cy, cz * sy * sx - sz * cx, cz * sy * cx + sz * sx),
            (sz * cy, sz * sy * sx + cz * cx, sz * sy * cx - cz * sx),
            (-sy, cy * sx, cy * cx),
        ]
    ) @ np.diag(transform.scale)
    m[:3, 3] = transform.offset
    return m


# ---------------------------------------------------------------------------
# STEP: solids as planar polygons
# ---------------------------------------------------------------------------


@dataclass
class _RawFace:
    outer: np.ndarray
    holes: list[np.ndarray]


@dataclass
class _RawSolid:
    name: str
    faces: list[_RawFace] = field(default_factory=list)
    non_planar: list[str] = field(default_factory=list)
    problem: str | None = None


def _curve_problem(data: _StepData, curve_id: int | None) -> str | None:
    """``None`` for a straight edge (or one carrying no geometry), else the curve type."""
    seen: set[int] = set()
    current = curve_id
    while current is not None and current in data.wrappers and current not in seen:
        seen.add(current)
        current = data.wrappers[current]
    if current is None:
        return None
    names = data.names.get(current)
    if not names or "LINE" in names:
        return None
    return " ".join(sorted(names - {"REPRESENTATION_ITEM", "GEOMETRIC_REPRESENTATION_ITEM"}))


def _loop_segment(data: _StepData, element_id: int) -> tuple[int | None, int | None, str | None]:
    """``(start vertex, end vertex, curve problem)`` of one loop element, in loop direction."""
    flag = True
    current: int | None = element_id
    seen: set[int] = set()
    while current is not None and current in data.oriented_edges and current not in seen:
        seen.add(current)
        ref, sense = data.oriented_edges[current]
        if not sense:
            flag = not flag
        current = ref
    if current is None or current not in data.edge_curves:
        return None, None, "unresolved edge"
    start, end, curve = data.edge_curves[current]
    problem = _curve_problem(data, curve)
    return (start, end, problem) if flag else (end, start, problem)


def _vertex_xyz(data: _StepData, vertex_id: int | None) -> Vec3 | None:
    point_id = data.vertex_points.get(vertex_id) if vertex_id is not None else None
    return data.points.get(point_id) if point_id is not None else None


def _loop_ring(data: _StepData, loop_id: int | None) -> tuple[list[Vec3], str | None]:
    """The loop's vertices in order, or a problem token when it is not a straight-edged ring."""
    if loop_id in data.poly_loops:
        return [data.points[p] for p in data.poly_loops[loop_id] if p in data.points], None
    if loop_id not in data.edge_loops:
        names = data.names.get(loop_id) if loop_id is not None else None
        return [], " ".join(sorted(names)) if names else "missing loop"
    segments: list[tuple[Vec3, Vec3]] = []
    problems: list[str] = []
    for element_id in data.edge_loops[loop_id]:
        start, end, problem = _loop_segment(data, element_id)
        if problem:
            problems.append(problem)
        a, b = _vertex_xyz(data, start), _vertex_xyz(data, end)
        if a is None or b is None:
            return [], "edge without vertices"
        segments.append((a, b))
    if problems:
        return [], ", ".join(sorted(set(problems)))
    if not segments:
        return [], "empty loop"
    ring = [segments[0][0], segments[0][1]]
    for a, b in segments[1:]:
        if np.allclose(a, ring[-1], atol=_COINCIDENT_TOL):
            ring.append(b)
        elif np.allclose(b, ring[-1], atol=_COINCIDENT_TOL):
            ring.append(a)
        else:
            return [], "loop does not chain"
    if len(ring) < 4 or not np.allclose(ring[-1], ring[0], atol=_COINCIDENT_TOL):
        return [], "loop does not close"
    return ring[:-1], None


def _raw_faces(data: _StepData, face_id: int) -> tuple[list[_RawFace], list[str], str | None]:
    face = data.faces.get(face_id)
    if face is None:
        return [], [], "unsupported face"
    bound_ids, surface_id = face
    surface_names = data.names.get(surface_id) if surface_id is not None else None
    non_planar: list[str] = []
    if not surface_names or "PLANE" not in surface_names:
        non_planar.append(" ".join(sorted(surface_names)) if surface_names else "missing surface")
    rings: list[tuple[np.ndarray, bool]] = []
    for bound_id in bound_ids:
        if bound_id not in data.face_bounds:
            non_planar.append(" ".join(sorted(data.names.get(bound_id) or ["missing bound"])))
            continue
        loop_id = data.face_bounds[bound_id][0]
        loop_names = data.names.get(loop_id) if loop_id is not None else None
        if loop_names and "VERTEX_LOOP" in loop_names:
            continue
        ring, problem = _loop_ring(data, loop_id)
        if problem:
            non_planar.append(problem)
            continue
        if len(ring) >= 3:
            rings.append((np.asarray(ring, dtype=float), bound_id in data.outer_bounds))
    if not rings:
        return [], non_planar, None
    outer_index = next((i for i, (_, is_outer) in enumerate(rings) if is_outer), 0)
    holes = [ring for i, (ring, _) in enumerate(rings) if i != outer_index]
    return [_RawFace(outer=rings[outer_index][0], holes=holes)], non_planar, None


# ---------------------------------------------------------------------------
# STEP: product structure and assembly placement
# ---------------------------------------------------------------------------


def _product_name(data: _StepData, pdef_id: int | None) -> str:
    if pdef_id is None:
        return ""
    pdf_id = data.pdef_pdf.get(pdef_id)
    if pdf_id is None:
        return ""
    product_id = data.pdf_product.get(pdf_id)
    return data.product_names.get(product_id, "") if product_id is not None else ""


def _nauo_pdefs(data: _StepData, nau_id: int) -> tuple[int, int] | None:
    """``(parent, child)`` product definitions of a ``NEXT_ASSEMBLY_USAGE_OCCURRENCE``.

    Both operands are normally product definitions; a file naming a product
    definition formation instead is resolved through ``PRODUCT_DEFINITION``.
    """
    refs = data.nau.get(nau_id, [])
    found = [ref for ref in refs if ref in data.pdef_pdf]
    for ref in refs:
        for pdef_id, pdf_id in data.pdef_pdf.items():
            if pdf_id is not None and pdf_id == ref and pdef_id not in found:
                found.append(pdef_id)
    return (found[0], found[1]) if len(found) >= 2 else None


@dataclass(frozen=True)
class _Occurrence:
    """One placed child: the transform carries the child-side frame into the parent's."""

    parent: int
    child: int
    matrix: np.ndarray
    owner: int | None


def _child_side(
    data: _StepData,
    rep_1: int,
    rep_2: int,
    pair: tuple[int, int] | None,
    pds_id: int | None,
    rep_of_pdef: dict[int, int],
) -> int | None:
    """Which of an occurrence relation's two representations is the child's.

    The child's own product representation names it directly in a file that
    transforms the part itself; an OCCT-style file instead relates a
    per-occurrence representation, which the occurrence's
    ``PRODUCT_DEFINITION_SHAPE`` maps to.  Failing both, the parent's
    representation picks the other side.  No evidence means ``None``: the
    relation is skipped rather than traversed in a guessed direction.
    """
    if pair is not None and rep_of_pdef.get(pair[1]) in (rep_1, rep_2):
        return rep_of_pdef[pair[1]]
    if pds_id is not None and data.sdr.get(pds_id) in (rep_1, rep_2):
        return data.sdr[pds_id]
    if pair is not None:
        if rep_of_pdef.get(pair[0]) == rep_1:
            return rep_2
        if rep_of_pdef.get(pair[0]) == rep_2:
            return rep_1
    return None


def _occurrences(
    data: _StepData, rep_of_pdef: dict[int, int]
) -> tuple[list[_Occurrence], dict[int, list[int]]]:
    """Placed child occurrences, and the representations each one shares a frame with."""
    pds_of_rel: dict[int, int] = {}
    for rel_id, pds_id in data.cdsr:
        if rel_id is not None and pds_id is not None:
            pds_of_rel[rel_id] = pds_id
    occurrences: list[_Occurrence] = []
    same_frame: dict[int, list[int]] = {}
    for rel_id, (kind, rep_1, rep_2, operators) in data.rep_rel.items():
        if rep_1 is None or rep_2 is None or rep_1 == rep_2:
            continue
        if kind != "transform":
            same_frame.setdefault(rep_1, []).append(rep_2)
            same_frame.setdefault(rep_2, []).append(rep_1)
            continue
        if not operators or operators[0] not in data.idt:
            continue
        item_1, item_2 = data.idt[operators[0]]
        if item_1 is None or item_2 is None:
            continue
        first = _placement_matrix(data, item_1)
        second = _placement_matrix(data, item_2)
        if first is None or second is None:
            continue
        pds_id = pds_of_rel.get(rel_id)
        definition = data.pds_definition.get(pds_id) if pds_id is not None else None
        pair = _nauo_pdefs(data, definition) if definition in data.nau else None
        child = _child_side(data, rep_1, rep_2, pair, pds_id, rep_of_pdef)
        if child is None:
            continue
        # ISO 10303-43: transform_item_1 lies in rep_1's frame and
        # transform_item_2 in rep_2's, so ``second . first^-1`` carries
        # rep_1 into rep_2 -- and its inverse rep_2 into rep_1.
        rep1_to_rep2 = second @ _rigid_inverse(first)
        if child == rep_1:
            occurrences.append(_Occurrence(rep_2, rep_1, rep1_to_rep2, pair[1] if pair else None))
        else:
            occurrences.append(
                _Occurrence(rep_1, rep_2, _rigid_inverse(rep1_to_rep2), pair[1] if pair else None)
            )
    return occurrences, same_frame


def _root_solids(data: _StepData) -> list[tuple[int, np.ndarray, int | None]]:
    """``(solid id, transform into the root frame, owning product definition)`` per placed solid."""
    rep_of_pdef: dict[int, int] = {}
    for pds_id, rep_id in data.sdr.items():
        definition = data.pds_definition.get(pds_id)
        if definition is not None and definition in data.pdef_pdf:
            rep_of_pdef[definition] = rep_id

    children = {pair[1] for nau_id in data.nau if (pair := _nauo_pdefs(data, nau_id)) is not None}
    starts: list[tuple[int, np.ndarray, int | None]] = [
        (rep_id, np.eye(4), pdef_id)
        for pdef_id, rep_id in sorted(rep_of_pdef.items())
        if pdef_id not in children
    ]
    if not starts:
        starts = [(rep_id, np.eye(4), None) for rep_id in sorted(set(data.sdr.values()))]
    occurrences, same_frame = _occurrences(data, rep_of_pdef)
    placed_under: dict[int, list[_Occurrence]] = {}
    for occurrence in occurrences:
        placed_under.setdefault(occurrence.parent, []).append(occurrence)

    out: list[tuple[int, np.ndarray, int | None]] = []
    visited: set[tuple[int, bytes]] = set()

    def walk(rep_id: int, to_root: np.ndarray, owner: int | None) -> None:
        # ``+ 0.0`` folds a rounded -0.0 into 0.0 so the same matrix has one key.
        key = (rep_id, (np.round(to_root, 9) + 0.0).tobytes())
        if key in visited:
            return
        visited.add(key)
        context = data.rep_context.get(rep_id)
        units = data.context_units.get(context, []) if context is not None else []
        lengths = [unit for unit in units if "LENGTH_UNIT" in data.names.get(unit, ())]
        if len(lengths) != 1 or lengths[0] not in data.millimetres:
            raise StepError(f"representation #{rep_id} requires a millimetre length unit")
        for item in data.reps.get(rep_id, []):
            if item in data.solids:
                out.append((item, to_root, owner))
            elif item in data.mapped_items:
                rep_map_id, target_id = data.mapped_items[item]
                rep_map = data.rep_maps.get(rep_map_id) if rep_map_id is not None else None
                if rep_map is None:
                    continue
                origin_id, child_rep = rep_map
                target = _placement_matrix(data, target_id)
                origin = _placement_matrix(data, origin_id)
                if child_rep is not None and target is not None and origin is not None:
                    walk(child_rep, to_root @ target @ _rigid_inverse(origin), owner)
        for sibling in same_frame.get(rep_id, []):
            walk(sibling, to_root, owner)
        for occurrence in placed_under.get(rep_id, []):
            walk(occurrence.child, to_root @ occurrence.matrix, occurrence.owner)

    for rep_id, matrix, owner in starts:
        walk(rep_id, matrix, owner)
    return out


@dataclass
class _Model:
    path: Path
    sha256: str
    description: str
    #: raw solids in their own frame, with the matrix that places each into the root frame
    solids: list[tuple[_RawSolid, np.ndarray]] = field(default_factory=list)
    problem: str | None = None


def load_step_model(path: Path) -> _Model:
    """Read a STEP file's solids; ``problem`` is set when it yields none."""
    try:
        payload = path.read_bytes()
    except OSError as exc:
        raise StepError(f"cannot read model: {exc}") from exc
    model = _Model(path=path, sha256=hashlib.sha256(payload).hexdigest(), description="")
    text = payload.decode("utf-8-sig", errors="replace")
    if "ISO-10303" not in text[:4096]:
        model.problem = "not a STEP file (no ISO-10303 header)"
        return model
    model.description = _header_description(text)
    data = _scan_step(text)
    try:
        placed = _root_solids(data)
    except StepError as exc:
        model.problem = str(exc)
        return model
    if not placed:
        model.problem = "no solid geometry found"
        return model
    for solid_id, matrix, owner in placed:
        name, shell_ids = data.solids[solid_id]
        raw = _RawSolid(name=name or _product_name(data, owner) or f"#{solid_id}")
        face_ids: list[int] = []
        for shell_id in shell_ids:
            for face_id in data.shells.get(shell_id, []):
                if face_id in data.oriented_faces:
                    target = data.oriented_faces[face_id][0]
                    face_ids.append(target if target is not None else -1)
                else:
                    face_ids.append(face_id)
        for face_id in dict.fromkeys(face_ids):
            faces, non_planar, problem = _raw_faces(data, face_id)
            raw.faces.extend(faces)
            raw.non_planar.extend(non_planar)
            raw.problem = raw.problem or problem
        if raw.faces or raw.non_planar or raw.problem:
            model.solids.append((raw, matrix))
    if not model.solids:
        model.problem = "no solid geometry found"
    return model


# ---------------------------------------------------------------------------
# Placed solids and the exact distance between them
# ---------------------------------------------------------------------------


@dataclass
class _Face:
    origin: np.ndarray
    normal: np.ndarray
    u: np.ndarray
    v: np.ndarray
    geom: Any


@dataclass
class _PlacedSolid:
    name: str
    faces: list[_Face] = field(default_factory=list)
    vertices: np.ndarray = field(default_factory=lambda: np.zeros((0, 3)))
    edges: np.ndarray = field(default_factory=lambda: np.zeros((0, 2, 3)))
    lo: np.ndarray = field(default_factory=lambda: np.zeros(3))
    hi: np.ndarray = field(default_factory=lambda: np.zeros(3))
    non_planar: list[str] = field(default_factory=list)
    problem: str | None = None


def _shapely_api() -> tuple[Any, Any, Any, Any]:
    """``(shapely, Point, Polygon, nearest_points)``, imported on first geometric use."""
    import shapely  # type: ignore[import-untyped]
    from shapely.geometry import Point, Polygon  # type: ignore[import-untyped]
    from shapely.ops import nearest_points  # type: ignore[import-untyped]

    return shapely, Point, Polygon, nearest_points


def _newell_normal(ring: np.ndarray) -> np.ndarray:
    normal: np.ndarray = np.cross(ring, np.roll(ring, -1, axis=0)).sum(axis=0)
    return normal


def _place_solid(raw: _RawSolid, matrix: np.ndarray) -> _PlacedSolid:
    _, _, _Polygon, _ = _shapely_api()
    solid = _PlacedSolid(name=raw.name, non_planar=list(raw.non_planar), problem=raw.problem)
    rings: list[np.ndarray] = []
    for face in raw.faces:
        outer = _transform_points(face.outer, matrix)
        holes = [_transform_points(hole, matrix) for hole in face.holes]
        rings.extend([outer, *holes])
        normal = _newell_normal(outer)
        norm = float(np.linalg.norm(normal))
        if norm < 1e-12 or len(outer) < 3:
            continue
        normal = normal / norm
        origin = outer[0]
        coplanar = np.abs((np.vstack([outer, *holes]) - origin) @ normal)
        if float(coplanar.max()) > _PLANAR_TOL:
            solid.problem = solid.problem or "face is not planar"
            continue
        u = np.cross(normal, [1.0, 0.0, 0.0] if abs(normal[0]) < 0.9 else [0.0, 1.0, 0.0])
        u = u / float(np.linalg.norm(u))
        v = np.cross(normal, u)

        def flat(ring: np.ndarray) -> np.ndarray:
            rel = ring - origin
            return np.stack([rel @ u, rel @ v], axis=1)

        geom = _Polygon(flat(outer), [flat(hole) for hole in holes])
        if not geom.is_valid:
            geom = geom.buffer(0)
        solid.faces.append(_Face(origin=origin, normal=normal, u=u, v=v, geom=geom))
    if rings:
        solid.vertices = np.unique(np.round(np.vstack(rings), 9), axis=0)
        solid.lo = solid.vertices.min(axis=0)
        solid.hi = solid.vertices.max(axis=0)
        edges = np.concatenate([np.stack([r, np.roll(r, -1, axis=0)], axis=1) for r in rings])
        edges = edges[np.linalg.norm(edges[:, 1] - edges[:, 0], axis=1) > 1e-12]
        if len(edges):
            # An undirected edge is a pair of vertex IDs. Keep each XYZ triple intact.
            _, vertex_ids = np.unique(
                np.round(edges.reshape(-1, 3), 9), axis=0, return_inverse=True
            )
            keys = np.sort(vertex_ids.reshape(-1, 2), axis=1)
            _, unique_index = np.unique(keys, axis=0, return_index=True)
            solid.edges = edges[np.sort(unique_index)]
    return solid


def _points_to_face_distances(points: np.ndarray, face: _Face) -> np.ndarray:
    """Exact distance from every point to the planar face region (holes excluded)."""
    shapely, _, _, _ = _shapely_api()
    rel = points - face.origin
    height = rel @ face.normal
    flat = np.stack([rel @ face.u, rel @ face.v], axis=1)
    distances: np.ndarray = np.hypot(height, shapely.distance(shapely.points(flat), face.geom))
    return distances


def _closest_on_face(point: np.ndarray, face: _Face) -> np.ndarray:
    """The point of *face* (region, holes excluded) nearest to *point*."""
    _, _Point, _, _nearest_points = _shapely_api()
    rel = point - face.origin
    flat = _Point(float(rel @ face.u), float(rel @ face.v))
    if flat.distance(face.geom) <= 0.0:
        nearest = (flat.x, flat.y)
    else:
        nearest = _nearest_points(flat, face.geom)[1].coords[0]
    on_face: np.ndarray = face.origin + nearest[0] * face.u + nearest[1] * face.v
    return on_face


def _segment_distance(a: np.ndarray, b: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Closest points and exact distances for every edge of ``a`` against every edge of ``b``."""
    p1, q1 = a[:, None, 0, :], a[:, None, 1, :]
    p2, q2 = b[None, :, 0, :], b[None, :, 1, :]
    d1, d2 = q1 - p1, q2 - p2
    r = p1 - p2
    aa = (d1 * d1).sum(axis=2)
    ee = (d2 * d2).sum(axis=2)
    ff = (d2 * r).sum(axis=2)
    cc = (d1 * r).sum(axis=2)
    bb = (d1 * d2).sum(axis=2)
    denom = aa * ee - bb * bb
    safe_denom = np.where(denom != 0.0, denom, 1.0)
    safe_aa = np.where(aa > 0.0, aa, 1.0)
    safe_ee = np.where(ee > 0.0, ee, 1.0)
    eps = 1e-30
    degenerate_1 = aa <= eps
    degenerate_2 = ee <= eps
    s = np.where(denom != 0.0, np.clip((bb * ff - cc * ee) / safe_denom, 0.0, 1.0), 0.0)
    raw_t = (bb * s + ff) / safe_ee
    low, high = raw_t < 0.0, raw_t > 1.0
    s = np.where(low, np.clip(-cc / safe_aa, 0.0, 1.0), s)
    s = np.where(high, np.clip((bb - cc) / safe_aa, 0.0, 1.0), s)
    t = np.clip(raw_t, 0.0, 1.0)
    # A degenerate segment is a point: clamp the other parameter outright.
    s = np.where(degenerate_1, 0.0, s)
    t = np.where(degenerate_1, np.clip(ff / safe_ee, 0.0, 1.0), t)
    s = np.where(degenerate_2, np.clip(-cc / safe_aa, 0.0, 1.0), s)
    t = np.where(degenerate_2, 0.0, t)
    c1 = p1 + d1 * s[..., None]
    c2 = p2 + d2 * t[..., None]
    return np.linalg.norm(c1 - c2, axis=2), c1, c2


def _piercing_point(edges: np.ndarray, faces: list[_Face]) -> np.ndarray | None:
    """A point where an edge crosses a face's interior, if the surfaces intersect there."""
    shapely, _, _, _ = _shapely_api()
    for face in faces:
        starts = edges[:, 0, :]
        deltas = edges[:, 1, :] - starts
        denom = deltas @ face.normal
        numer = (face.origin - starts) @ face.normal
        t = numer / np.where(denom == 0.0, 1.0, denom)
        usable = (np.abs(denom) > 1e-12) & (t >= 0.0) & (t <= 1.0)
        if not usable.any():
            continue
        hits = starts[usable] + t[usable, None] * deltas[usable]
        rel = hits - face.origin
        flat = np.stack([rel @ face.u, rel @ face.v], axis=1)
        inside = shapely.contains(face.geom, shapely.points(flat))
        if inside.any():
            hit: np.ndarray = hits[inside][0]
            return hit
    return None


_RAY_DIRECTIONS = (
    (0.37139068, 0.55219053, 0.74445645),
    (0.91236444, 0.19354296, 0.36184997),
    (0.17349387, 0.88211997, 0.43804605),
    (0.62491473, 0.47726927, 0.61859866),
)


def _point_inside(point: np.ndarray, solid: _PlacedSolid) -> bool:
    """Ray parity against the closed faces; a direction that grazes an edge is retried."""
    _, _Point, _, _ = _shapely_api()
    for direction in _RAY_DIRECTIONS:
        ray = np.asarray(direction)
        crossings = 0
        degenerate = False
        for face in solid.faces:
            denom = float(ray @ face.normal)
            if abs(denom) < 1e-12:
                continue
            t = float((face.origin - point) @ face.normal) / denom
            if t <= 1e-9:
                continue
            rel = point + t * ray - face.origin
            probe = _Point(float(rel @ face.u), float(rel @ face.v))
            if face.geom.boundary.distance(probe) < 1e-7:
                degenerate = True
                break
            if face.geom.contains(probe):
                crossings += 1
        if not degenerate:
            return crossings % 2 == 1
    return False


def _aabb_gap(a: _PlacedSolid, b: _PlacedSolid) -> float:
    return float(np.linalg.norm(np.maximum(0.0, np.maximum(a.lo - b.hi, b.lo - a.hi))))


def _solid_distance(a: _PlacedSolid, b: _PlacedSolid) -> tuple[float, np.ndarray, np.ndarray]:
    """Exact minimum distance between two closed planar solids, and the witness points."""
    # ``on_a`` is the first point of the winning candidate when it lies on ``a``.
    best: tuple[float, np.ndarray, np.ndarray, bool] = (math.inf, np.zeros(3), np.zeros(3), True)
    for source, target in ((a, b), (b, a)):
        for face in target.faces:
            if not len(source.vertices):
                continue
            distances = _points_to_face_distances(source.vertices, face)
            index = int(np.argmin(distances))
            if distances[index] < best[0]:
                point = source.vertices[index]
                best = (
                    float(distances[index]),
                    point.copy(),
                    _closest_on_face(point, face),
                    source is a,
                )
    if len(a.edges) and len(b.edges):
        distances, c1, c2 = _segment_distance(a.edges, b.edges)
        edge_index = np.unravel_index(int(np.argmin(distances)), distances.shape)
        if distances[edge_index] < best[0]:
            best = (
                float(distances[edge_index]),
                c1[edge_index].copy(),
                c2[edge_index].copy(),
                True,
            )
    distance, first, second, first_on_a = best
    if not first_on_a:
        first, second = second, first
    if distance <= _COINCIDENT_TOL:
        return distance, first, second
    hit = _piercing_point(a.edges, b.faces)
    if hit is None:
        hit = _piercing_point(b.edges, a.faces)
    if hit is not None:
        return 0.0, hit.copy(), hit.copy()
    for source, target in ((a, b), (b, a)):
        if len(source.vertices) and target.faces and _point_inside(source.vertices[0], target):
            return 0.0, source.vertices[0].copy(), source.vertices[0].copy()
    return distance, first, second


# ---------------------------------------------------------------------------
# Evaluation
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Requirement:
    clearance_mm: float
    source: str


def _audited_requirements(report: CreepageReport) -> dict[frozenset[str], _Requirement]:
    """Net pairs the census measured, with the through-air clearance that applies to each."""
    audited: dict[frozenset[str], _Requirement] = {}
    for row in report.pairs:
        if row.kind != "conductor" or BOARD_EDGE_LABEL in (row.net_a, row.net_b):
            continue
        if row.required_clearance_mm is not None:
            requirement = _Requirement(float(row.required_clearance_mm), CLEARANCE_SOURCE_DERIVED)
        elif row.min_mm is not None:
            requirement = _Requirement(float(row.min_mm), CLEARANCE_SOURCE_MANUAL)
        else:
            continue
        key = frozenset((row.net_a, row.net_b))
        current = audited.get(key)
        if current is None or requirement.clearance_mm > current.clearance_mm:
            audited[key] = requirement
    return audited


def _natural_key(text: str) -> tuple:
    return tuple(int(part) if part.isdigit() else part for part in re.split(r"(\d+)", text))


def _audited_pin_pairs(
    footprint: _BoardFootprint, audited: dict[frozenset[str], _Requirement]
) -> list[tuple[str, str, str, str, _Requirement]]:
    """Every distinct-net pin pair of *footprint* whose nets the census audited."""
    pins = sorted((p for p, nets in footprint.pins.items() if nets), key=_natural_key)
    pairs = []
    for i, pin_a in enumerate(pins):
        for pin_b in pins[i + 1 :]:
            for net_a in footprint.pins[pin_a]:
                for net_b in footprint.pins[pin_b]:
                    requirement = audited.get(frozenset((net_a, net_b)))
                    if net_a != net_b and requirement is not None:
                        pairs.append((pin_a, pin_b, net_a, net_b, requirement))
    return pairs


def _validate_declarations(
    declarations: Sequence[PackageLeadDeclaration], footprints: list[_BoardFootprint]
) -> None:
    by_reference = {fp.reference for fp in footprints}
    lib_ids = {fp.lib_id for fp in footprints}
    for decl in declarations:
        for reference in decl.references or ():
            if reference not in by_reference:
                raise PackageLeadDeclarationError(
                    f"references {reference!r}: no footprint with that reference on the board"
                )
        if decl.lib_id is not None and decl.lib_id not in lib_ids:
            raise PackageLeadDeclarationError(
                f"lib_id {decl.lib_id!r}: no footprint with that lib_id on the board"
            )
        for fp in footprints:
            if not decl.matches(fp.reference, fp.lib_id):
                continue
            for pad in decl.pin_solids:
                if pad not in fp.pad_numbers:
                    raise PackageLeadDeclarationError(
                        f"{fp.reference}: pin_solids names pad {pad!r}, "
                        "which the footprint does not have"
                    )


def _declaration_for(
    footprint: _BoardFootprint, declarations: Sequence[PackageLeadDeclaration]
) -> PackageLeadDeclaration | None:
    by_reference = [d for d in declarations if footprint.reference in (d.references or ())]
    if len(by_reference) > 1:
        raise PackageLeadDeclarationError(
            f"{footprint.reference}: matched by {len(by_reference)} package-lead declarations"
        )
    if by_reference:
        return by_reference[0]
    by_lib = [d for d in declarations if d.lib_id is not None and d.lib_id == footprint.lib_id]
    if len(by_lib) > 1:
        raise PackageLeadDeclarationError(
            f"{footprint.reference}: matched by {len(by_lib)} package-lead declarations "
            "through lib_id"
        )
    return by_lib[0] if by_lib else None


@dataclass
class _ResolvedModel:
    provenance: dict[str, Any]
    placed: list[_PlacedSolid]
    path: Path
    transform: ModelTransform


@dataclass(frozen=True)
class _OcpApi:
    """Lazy bundle of Open CASCADE classes from the optional ``models`` extra."""

    BRepBuilderAPI_GTransform: Any
    BRepExtrema_DistShapeShape: Any
    IFSelect_RetDone: Any
    STEPCAFControl_Reader: Any
    TCollection_ExtendedString: Any
    TDF_Label: Any
    TDF_LabelSequence: Any
    TDataStd_Name: Any
    TDocStd_Document: Any
    TopAbs_FACE: Any
    TopAbs_SOLID: Any
    TopExp_Explorer: Any
    TopLoc_Location: Any
    XCAFDoc_DocumentTool: Any
    gp_GTrsf: Any
    gp_Mat: Any
    gp_XYZ: Any


@dataclass
class _OcpModel:
    """Named Open CASCADE solids in the STEP root frame, or ``problem`` on load failure."""

    solids: dict[str, list[Any]] = field(default_factory=dict)
    problem: str | None = None


def _import_ocp_backend() -> _OcpApi | None:
    """Import Open CASCADE lazily; returns ``None`` when the ``models`` extra is absent."""
    try:
        from OCP.BRepBuilderAPI import BRepBuilderAPI_GTransform
        from OCP.BRepExtrema import BRepExtrema_DistShapeShape
        from OCP.gp import gp_GTrsf, gp_Mat, gp_XYZ
        from OCP.IFSelect import IFSelect_RetDone
        from OCP.STEPCAFControl import STEPCAFControl_Reader
        from OCP.TCollection import TCollection_ExtendedString
        from OCP.TDataStd import TDataStd_Name
        from OCP.TDF import TDF_Label, TDF_LabelSequence
        from OCP.TDocStd import TDocStd_Document
        from OCP.TopAbs import TopAbs_FACE, TopAbs_SOLID
        from OCP.TopExp import TopExp_Explorer
        from OCP.TopLoc import TopLoc_Location
        from OCP.XCAFDoc import XCAFDoc_DocumentTool
    except ImportError:
        return None
    return _OcpApi(
        BRepBuilderAPI_GTransform=BRepBuilderAPI_GTransform,
        BRepExtrema_DistShapeShape=BRepExtrema_DistShapeShape,
        IFSelect_RetDone=IFSelect_RetDone,
        STEPCAFControl_Reader=STEPCAFControl_Reader,
        TCollection_ExtendedString=TCollection_ExtendedString,
        TDF_Label=TDF_Label,
        TDF_LabelSequence=TDF_LabelSequence,
        TDataStd_Name=TDataStd_Name,
        TDocStd_Document=TDocStd_Document,
        TopAbs_FACE=TopAbs_FACE,
        TopAbs_SOLID=TopAbs_SOLID,
        TopExp_Explorer=TopExp_Explorer,
        TopLoc_Location=TopLoc_Location,
        XCAFDoc_DocumentTool=XCAFDoc_DocumentTool,
        gp_GTrsf=gp_GTrsf,
        gp_Mat=gp_Mat,
        gp_XYZ=gp_XYZ,
    )


def _load_ocp_model(path: Path, api: _OcpApi) -> _OcpModel:
    """Read a STEP assembly via XDE and return named ``TopAbs_SOLID``s in the root frame."""
    try:
        doc = api.TDocStd_Document(api.TCollection_ExtendedString("MDTV-XCAF"))
        reader = api.STEPCAFControl_Reader()
        reader.SetNameMode(True)
        if reader.ReadFile(str(path)) != api.IFSelect_RetDone:
            return _OcpModel(problem="STEP reader could not read file")
        if not reader.Transfer(doc):
            return _OcpModel(problem="STEP reader could not transfer document")
        shape_tool = api.XCAFDoc_DocumentTool.ShapeTool_s(doc.Main())
        transfer_reader = reader.Reader().WS().TransferReader()
    except Exception as exc:
        return _OcpModel(problem=f"could not load STEP model: {exc}")

    name_id = api.TDataStd_Name.GetID_s()

    def label_name(label: Any) -> str:
        # Guard FindAttribute with IsAttribute to avoid dereferencing a null handle in OCP.
        if label.IsAttribute(name_id):
            attr = api.TDataStd_Name()
            if label.FindAttribute(name_id, attr):
                return str(attr.Get().ToExtString())
        return ""

    def entity_solid_name(solid: Any) -> str:
        ent = transfer_reader.EntityFromShapeResult(solid, 1)
        if ent is None and not solid.Location().IsIdentity():
            ent = transfer_reader.EntityFromShapeResult(solid.Located(api.TopLoc_Location()), 1)
        if ent is not None and hasattr(ent, "Name"):
            raw = ent.Name()
            if raw is not None:
                return str(raw.ToCString() or "")
        return ""

    def has_faces(solid: Any) -> bool:
        return bool(api.TopExp_Explorer(solid, api.TopAbs_FACE).More())

    solids: dict[str, list[Any]] = {}

    def walk(label: Any, loc: Any, fallback_name: str = "", depth: int = 0) -> None:
        if depth > 64:
            return
        own_name = label_name(label)
        if shape_tool.IsReference_s(label):
            ref_loc = shape_tool.GetLocation_s(label)
            target = api.TDF_Label()
            if shape_tool.GetReferredShape_s(label, target):
                walk(target, loc.Multiplied(ref_loc), own_name or fallback_name, depth + 1)
            return
        if shape_tool.IsAssembly_s(label):
            comps = api.TDF_LabelSequence()
            shape_tool.GetComponents_s(label, comps)
            for i in range(1, comps.Length() + 1):
                walk(comps.Value(i), loc, "", depth + 1)
            return
        shape = shape_tool.GetShape_s(label)
        if shape.IsNull():
            return
        part_name = own_name or fallback_name
        explorer = api.TopExp_Explorer(shape, api.TopAbs_SOLID)
        while explorer.More():
            solid = explorer.Current()
            if not solid.IsNull() and has_faces(solid):
                solid_name = entity_solid_name(solid)
                if not solid_name:
                    sub_label = shape_tool.FindShape(solid, False)
                    if not sub_label.IsNull() and not sub_label.IsEqual(label):
                        solid_name = label_name(sub_label)
                name = solid_name or part_name
                if name:
                    solids.setdefault(name, []).append(solid.Moved(loc))
            explorer.Next()

    try:
        free = api.TDF_LabelSequence()
        shape_tool.GetFreeShapes(free)
        for i in range(1, free.Length() + 1):
            walk(free.Value(i), api.TopLoc_Location())
    except Exception as exc:
        return _OcpModel(problem=f"could not traverse STEP assembly: {exc}")

    if not solids:
        return _OcpModel(problem="no named complete solids transferred")
    return _OcpModel(solids=solids)


def _ocp_transform_shape(shape: Any, matrix: np.ndarray, api: _OcpApi) -> Any:
    """Apply an arbitrary 4x4 affine matrix to an Open CASCADE shape."""
    m = matrix[:3, :3]
    t = matrix[:3, 3]
    gtrsf = api.gp_GTrsf()
    gtrsf.SetVectorialPart(
        api.gp_Mat(
            float(m[0, 0]),
            float(m[0, 1]),
            float(m[0, 2]),
            float(m[1, 0]),
            float(m[1, 1]),
            float(m[1, 2]),
            float(m[2, 0]),
            float(m[2, 1]),
            float(m[2, 2]),
        )
    )
    gtrsf.SetTranslationPart(api.gp_XYZ(float(t[0]), float(t[1]), float(t[2])))
    op = api.BRepBuilderAPI_GTransform(shape, gtrsf, True)
    if not op.IsDone():
        raise RuntimeError("non-uniform model transform failed")
    transformed = op.Shape()
    if transformed.IsNull():
        raise RuntimeError("non-uniform model transform produced null shape")
    return transformed


def _ocp_solid_distance(
    solid_a: Any, solid_b: Any, transform: ModelTransform, api: _OcpApi
) -> tuple[float, np.ndarray, np.ndarray]:
    """Exact minimum distance and witness pair between two Open CASCADE solids in the model frame."""
    matrix = _model_matrix(transform)
    sx, sy, sz = (abs(float(v)) for v in transform.scale)
    if min(sx, sy, sz) <= _COINCIDENT_TOL:
        raise RuntimeError("model transform has zero scale")
    uniform_scale = abs(sx - sy) <= 1e-12 and abs(sx - sz) <= 1e-12
    if uniform_scale:
        shape_a, shape_b = solid_a, solid_b
    else:
        shape_a = _ocp_transform_shape(solid_a, matrix, api)
        shape_b = _ocp_transform_shape(solid_b, matrix, api)

    extrema = api.BRepExtrema_DistShapeShape(shape_a, shape_b)
    extrema.Perform()
    if not extrema.IsDone() or extrema.NbSolution() < 1:
        raise RuntimeError("BRepExtrema_DistShapeShape found no solution")
    raw_distance = float(extrema.Value())
    if not math.isfinite(raw_distance) or raw_distance < -_COINCIDENT_TOL:
        raise RuntimeError(f"invalid extrema distance {raw_distance!r}")
    raw_distance = max(0.0, raw_distance)
    p1 = extrema.PointOnShape1(1)
    p2 = extrema.PointOnShape2(1)
    pt_a = np.array([float(p1.X()), float(p1.Y()), float(p1.Z())], dtype=float)
    pt_b = np.array([float(p2.X()), float(p2.Y()), float(p2.Z())], dtype=float)
    if not (np.all(np.isfinite(pt_a)) and np.all(np.isfinite(pt_b))):
        raise RuntimeError("non-finite witness coordinates")
    separation = float(np.linalg.norm(pt_a - pt_b))
    if abs(separation - raw_distance) > max(1e-4, 1e-4 * raw_distance):
        raise RuntimeError(
            f"witness separation {separation:.6f} mm disagrees with distance {raw_distance:.6f} mm"
        )
    if uniform_scale:
        distance = raw_distance * sx
        local_a: np.ndarray = matrix[:3, :3] @ pt_a + matrix[:3, 3]
        local_b: np.ndarray = matrix[:3, :3] @ pt_b + matrix[:3, 3]
    else:
        distance = raw_distance
        local_a = pt_a
        local_b = pt_b
    return distance, local_a, local_b


def _curved_pair_distance(
    model: _ResolvedModel,
    names_a: tuple[str, ...],
    names_b: tuple[str, ...],
    non_planar: list[str],
    ocp_cache: dict[Path, _OcpModel],
) -> tuple[tuple[float, np.ndarray, np.ndarray, str, str] | None, str | None]:
    """Compute exact distance for a curved pin pair via Open CASCADE, or return an unassessed detail."""
    tokens = ", ".join(non_planar)
    api = _import_ocp_backend()
    if api is None:
        return (
            None,
            f"assigned conductor solids use {tokens}; install the optional 'models' extra "
            "(Open CASCADE) to assess curved STEP geometry",
        )
    if model.path not in ocp_cache:
        ocp_cache[model.path] = _load_ocp_model(model.path, api)
    ocp_model = ocp_cache[model.path]
    if ocp_model.problem is not None:
        return (
            None,
            f"assigned conductor solids use {tokens}; Open CASCADE solver failed: "
            f"{ocp_model.problem}",
        )
    shapes_a: list[tuple[str, Any]] = []
    shapes_b: list[tuple[str, Any]] = []
    for target, names in ((shapes_a, names_a), (shapes_b, names_b)):
        for name in names:
            hits = ocp_model.solids.get(name, [])
            if len(hits) != 1:
                why = (
                    f"solid {name!r} could not be resolved as a complete solid"
                    if not hits
                    else f"solid {name!r} is ambiguous ({len(hits)} solids)"
                )
                return (
                    None,
                    f"assigned conductor solids use {tokens}; Open CASCADE solver failed: {why}",
                )
            target.append((name, hits[0]))

    best: tuple[float, np.ndarray, np.ndarray, str, str] | None = None
    for name_a, solid_a in shapes_a:
        for name_b, solid_b in shapes_b:
            try:
                distance, local_a, local_b = _ocp_solid_distance(
                    solid_a, solid_b, model.transform, api
                )
            except Exception as exc:
                return (
                    None,
                    f"assigned conductor solids use {tokens}; Open CASCADE solver failed "
                    f"for {name_a!r} vs {name_b!r}: {exc}",
                )
            if best is None or distance < best[0]:
                best = (distance, local_a, local_b, name_a, name_b)
    if best is None:
        return (
            None,
            f"assigned conductor solids use {tokens}; Open CASCADE solver failed: "
            "no conductor solid pairs to evaluate",
        )
    return best, None


def _resolve_model(
    footprint: _BoardFootprint,
    decl: PackageLeadDeclaration,
    pcb_dir: Path,
    cache: dict[Path, _Model],
) -> tuple[_ResolvedModel | None, str | None, str | None]:
    """The footprint's placed solids, or ``(None, reason, detail)`` when they cannot be read."""
    if not footprint.models:
        return None, REASON_NO_MODEL, "footprint has no visible 3D model"
    node: _ModelNode | None = None
    declared_path: Path | None = None
    path_text: str | None = None
    if decl.model is not None:
        declared_path = _resolve_project_path(decl.model, pcb_dir)
        path_text = decl.model
        matches = [m for m in footprint.models if m.resolved == declared_path]
        if matches:
            node = matches[0]
        elif len(footprint.models) == 1:
            node = footprint.models[0]
        else:
            return (
                None,
                REASON_NO_MODEL,
                (
                    f"declared model {decl.model!r} matches none of the footprint's "
                    f"{len(footprint.models)} visible (model ...) nodes"
                ),
            )
    elif len(footprint.models) == 1:
        node = footprint.models[0]
        path_text = node.raw
    else:
        return (
            None,
            REASON_NO_MODEL,
            (
                f"footprint has {len(footprint.models)} visible models and the declaration names none"
            ),
        )
    if declared_path is None and not node.portable:
        return None, REASON_NON_PORTABLE_MODEL, f"model {node.raw!r} is not project-relative"
    path = declared_path if declared_path is not None else node.resolved
    if path is None or not path.is_file():
        return None, REASON_MODEL_MISSING, f"model file not found: {path_text}"
    if path not in cache:
        try:
            cache[path] = load_step_model(path)
        except StepError as exc:
            cache[path] = _Model(path=path, sha256="", description="", problem=str(exc))
    model = cache[path]
    if model.problem is not None:
        return None, REASON_MODEL_UNREADABLE, model.problem
    matrix = _model_matrix(node.transform)
    placed = [_place_solid(raw, matrix @ to_root) for raw, to_root in model.solids]
    provenance: dict[str, Any] = {
        "path": path_text or node.raw,
        "sha256": model.sha256,
        "geometry_basis": decl.geometry_basis,
    }
    if model.description:
        provenance["description"] = model.description
    if decl.source:
        provenance["source"] = decl.source
    return (
        _ResolvedModel(provenance=provenance, placed=placed, path=path, transform=node.transform),
        None,
        None,
    )


def _check_solid_names(decl: PackageLeadDeclaration, placed: list[_PlacedSolid]) -> None:
    for pad, names in decl.pin_solids.items():
        for name in names:
            hits = [s for s in placed if s.name == name]
            if not hits:
                raise PackageLeadDeclarationError(
                    f"pin_solids[{pad!r}]: no STEP solid named {name!r} "
                    f"(solids: {', '.join(s.name for s in placed) or 'none'})"
                )
            if len(hits) > 1:
                raise PackageLeadDeclarationError(
                    f"pin_solids[{pad!r}]: solid name {name!r} is ambiguous ({len(hits)} solids)"
                )


def _board_point(local: np.ndarray, footprint: _BoardFootprint) -> Vec3:
    """Footprint-local (y-down, z away from the front face) point into board millimetres."""
    from kicad_tools.core.geometry import rotate_pad_offset

    x, y = rotate_pad_offset(float(local[0]), float(local[1]), footprint.rotation)
    return (footprint.anchor[0] + x, footprint.anchor[1] + y, float(local[2]))


def _unassessed(
    footprint: _BoardFootprint,
    pin_a: str,
    pin_b: str,
    net_a: str,
    net_b: str,
    requirement: _Requirement,
    reason: str,
    detail: str,
    provenance: dict[str, Any] | None,
) -> PinPairClearance:
    return PinPairClearance(
        footprint=footprint.reference,
        pin_pair=(pin_a, pin_b),
        nets=(net_a, net_b),
        applicable_clearance_mm=requirement.clearance_mm,
        clearance_source=requirement.source,
        status=STATUS_UNASSESSED,
        reason=reason,
        detail=detail,
        model=provenance,
    )


def _shared_solid_detail(decl: PackageLeadDeclaration, footprint: _BoardFootprint) -> str | None:
    """Why *footprint*'s pin solids cannot be told apart, when two pins share one.

    Only pins on different nets matter: a drain pin and its tab legitimately
    name the same conductor solid.  Once any two differently-netted pins do,
    no pair of the component can be trusted, so the whole component is
    reported rather than the one pair that happens to share.
    """
    pins = list(decl.pin_solids)
    for i, pin_a in enumerate(pins):
        for pin_b in pins[i + 1 :]:
            shared = sorted(set(decl.pin_solids[pin_a]) & set(decl.pin_solids[pin_b]))
            nets_a, nets_b = footprint.pins.get(pin_a, []), footprint.pins.get(pin_b, [])
            if shared and any(net_a != net_b for net_a in nets_a for net_b in nets_b):
                return f"pins {pin_a} and {pin_b} map to the same solid: {', '.join(shared)}"
    return None


def _pin_pair_row(
    footprint: _BoardFootprint,
    decl: PackageLeadDeclaration,
    pin_a: str,
    pin_b: str,
    net_a: str,
    net_b: str,
    requirement: _Requirement,
    by_name: dict[str, _PlacedSolid],
    model: _ResolvedModel,
    ocp_cache: dict[Path, _OcpModel],
) -> PinPairClearance:
    provenance = model.provenance

    def unassessed(reason: str, detail: str) -> PinPairClearance:
        return _unassessed(
            footprint, pin_a, pin_b, net_a, net_b, requirement, reason, detail, provenance
        )

    names_a = decl.pin_solids.get(pin_a)
    names_b = decl.pin_solids.get(pin_b)
    if names_a is None or names_b is None:
        missing = pin_a if names_a is None else pin_b
        return unassessed(REASON_MISSING_PIN_ASSIGNMENTS, f"pin {missing} has no pin_solids entry")
    solids_a = [by_name[name] for name in names_a]
    solids_b = [by_name[name] for name in names_b]
    non_planar = sorted({token for solid in (*solids_a, *solids_b) for token in solid.non_planar})
    best: tuple[float, np.ndarray, np.ndarray, str, str] | None = None
    if non_planar:
        best, curved_detail = _curved_pair_distance(model, names_a, names_b, non_planar, ocp_cache)
        if best is None:
            assert curved_detail is not None
            return unassessed(REASON_NON_PLANAR, curved_detail)
    else:
        problems = sorted({solid.problem for solid in (*solids_a, *solids_b) if solid.problem})
        if problems:
            return unassessed(REASON_MODEL_UNREADABLE, "; ".join(problems))
        for candidate_a in solids_a:
            for candidate_b in solids_b:
                if (
                    best is not None
                    and _aabb_gap(candidate_a, candidate_b) > best[0] + _COINCIDENT_TOL
                ):
                    continue
                distance, point_a, point_b = _solid_distance(candidate_a, candidate_b)
                if best is None or distance < best[0]:
                    best = (distance, point_a, point_b, candidate_a.name, candidate_b.name)
    assert best is not None
    distance, local_a, local_b, solid_a, solid_b = best
    mirror = np.array([1.0, 1.0 if footprint.back else -1.0, -1.0 if footprint.back else 1.0])
    passed = distance >= requirement.clearance_mm - _PASS_TOLERANCE
    return PinPairClearance(
        footprint=footprint.reference,
        pin_pair=(pin_a, pin_b),
        nets=(net_a, net_b),
        applicable_clearance_mm=requirement.clearance_mm,
        clearance_source=requirement.source,
        status=STATUS_PASS if passed else STATUS_FAIL,
        air_clearance_mm=distance,
        margin_mm=distance - requirement.clearance_mm,
        point_a_mm=_board_point(local_a * mirror, footprint),
        point_b_mm=_board_point(local_b * mirror, footprint),
        solid_a=solid_a,
        solid_b=solid_b,
        model=provenance,
    )


def evaluate_assembly_clearance(
    pcb: PCB,
    pcb_path: Path | str,
    report: CreepageReport,
    declarations: Sequence[PackageLeadDeclaration],
) -> AssemblyClearanceReport:
    """Screen every component pin pair that bridges an audited net pair of ``report``.

    Raises :class:`PackageLeadDeclarationError` when a declaration names a
    footprint, pad or STEP solid that does not resolve: such a selector can
    never be honoured, so the run fails closed instead of screening nothing.
    """
    require_shapely("assembly clearance screening")
    pcb_path = Path(pcb_path)
    pcb_dir = pcb_path.resolve().parent
    audited = _audited_requirements(report)
    footprints = _board_footprints(pcb, pcb_path)
    _validate_declarations(declarations, footprints)

    cache: dict[Path, _Model] = {}
    ocp_cache: dict[Path, _OcpModel] = {}
    declared = [_declaration_for(fp, declarations) for fp in footprints]
    resolved: list[tuple[_ResolvedModel | None, str | None, str | None]] = []
    # Every declared model is read and its solid names checked, even for a
    # footprint on no audited pair: a selector naming no solid fails closed.
    for fp, decl in zip(footprints, declared, strict=True):
        if decl is None:
            resolved.append((None, None, None))
            continue
        outcome = _resolve_model(fp, decl, pcb_dir, cache)
        resolved.append(outcome)
        if outcome[0] is not None:
            _check_solid_names(decl, outcome[0].placed)

    rows: list[PinPairClearance] = []
    for fp, decl, (model, reason, detail) in zip(footprints, declared, resolved, strict=True):
        pin_pairs = _audited_pin_pairs(fp, audited)
        if not pin_pairs:
            continue
        provenance = model.provenance if model is not None else None
        by_name: dict[str, _PlacedSolid] = {}
        for solid in model.placed if model is not None else ():
            by_name.setdefault(solid.name, solid)
        shared = _shared_solid_detail(decl, fp) if decl is not None else None
        for pin_a, pin_b, net_a, net_b, requirement in pin_pairs:
            if decl is None:
                rows.append(
                    _unassessed(
                        fp,
                        pin_a,
                        pin_b,
                        net_a,
                        net_b,
                        requirement,
                        REASON_MISSING_PIN_ASSIGNMENTS,
                        f"no package-lead declaration for {fp.reference}",
                        None,
                    )
                )
            elif model is None:
                assert reason is not None and detail is not None
                rows.append(
                    _unassessed(fp, pin_a, pin_b, net_a, net_b, requirement, reason, detail, None)
                )
            elif len(model.placed) == 1:
                rows.append(
                    _unassessed(
                        fp,
                        pin_a,
                        pin_b,
                        net_a,
                        net_b,
                        requirement,
                        REASON_SINGLE_FUSED_SOLID,
                        "the STEP model carries a single solid",
                        provenance,
                    )
                )
            elif shared is not None:
                rows.append(
                    _unassessed(
                        fp,
                        pin_a,
                        pin_b,
                        net_a,
                        net_b,
                        requirement,
                        REASON_SINGLE_FUSED_SOLID,
                        shared,
                        provenance,
                    )
                )
            else:
                assert decl is not None and model is not None
                rows.append(
                    _pin_pair_row(
                        fp,
                        decl,
                        pin_a,
                        pin_b,
                        net_a,
                        net_b,
                        requirement,
                        by_name,
                        model,
                        ocp_cache,
                    )
                )
    return AssemblyClearanceReport(pin_pairs=rows)
