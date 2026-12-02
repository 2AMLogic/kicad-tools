"""Per-package mechanical envelope check for ``kct check`` (issue #11189).

``model_coverage`` verifies that a footprint *has* a 3D model; nothing compares
the body that model draws to the part's declared mechanical envelope.  A stock
model can therefore look plausible (a 16.1 mm can) while the datasheet permits
27 mm, which silently invalidates an enclosure-clearance screen.  Native DRC
cannot see this.

A project declares envelopes in a ``<board>.package-envelopes.json`` sidecar
next to the PCB (the ``<board>.flat-links.json`` convention, #11078).  Without
the sidecar the category adds nothing to a ``kct check`` report.

What is measured
----------------
The *placed solid geometry*: every ``CARTESIAN_POINT`` the model file's solid
topology actually references (``VERTEX_POINT``, ``POLY_LOOP``), plus the full
extent of closed circular edges.  A point the file carries but no solid
references -- a construction point, a placement origin, a B-spline control
point -- is never counted, so a stray point at Z = 99 mm cannot make a short
body read as adequate.  A body whose extremes lie only on free-form surfaces
may read slightly short: the conservative direction for this check.

Height is read along the model's own Z after the ``(model ...)`` offset /
scale / rotate, *from an explicit seating datum* the record declares (the Z of
the seating face in the model file's own frame).  The datum has to be declared
because a bounding box alone cannot tell the can from the leads: body height is
the extent above the datum, tail depth the extent below it.  A back-side
footprint mirrors the model through the board, so the model-local measurement
is the same on both faces.

Transform convention (established black-box on the pinned kicad-cli image with
``pcb export stl --component-filter``, never from KiCad source): each written
rotation angle acts as a right-handed rotation of the *negated* angle, X first
then Y then Z, in a y-up model frame; the offset is added after scaling and is
not rotated.

Findings (all ``warning``, advisory like ``model_coverage``)
-----------------------------------------------------------
``package_envelope_short_body``       body below ``max_body_height_mm`` on either face
``package_envelope_short_tail``       tails below ``max_tail_depth_mm`` (when declared)
``package_envelope_nominal_model``    the model is not the approved worst-case STEP
``package_envelope_model_missing``    no model, hidden, or the file is not there
``package_envelope_model_unreadable`` the file yields no measurable solid
``package_envelope_datum_missing``    the record declares neither the envelope
                                      height nor the seating datum: unknown, never a pass
``package_envelope_not_placed``       a declared reference is not on the board
``package_envelope_malformed``        the sidecar could not be read as declared

One finding per package per kind lists every affected reference with its
measured dimension.  A model that resolves only through a host library
(``${KICAD10_3DMODEL_DIR}``, an absolute path) is ``nominal_model`` on every
host; its *measurement* is a stderr note, never a serialized finding, so
committed evidence never depends on which libraries a host has (#7743).
"""

from __future__ import annotations

import json
import math
import os
import re
from collections import deque
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .violations import DRCResults, DRCViolation

__all__ = [
    "ENVELOPE_TOLERANCE_MM",
    "RULE_IDS",
    "SIDECAR_SUFFIX",
    "SIDECAR_VERSION",
    "EnvelopeFinding",
    "ModelTransform",
    "PackageEnvelope",
    "PackageEnvelopeReport",
    "PackageEnvelopeSidecar",
    "PlacedBody",
    "StepError",
    "check_package_envelopes",
    "measure_step_solid",
    "package_envelope_sidecar_path",
    "parse_package_envelope",
    "place_solid",
    "projected_step_solids",
    "read_package_envelope_sidecar",
    "sidecar_declared",
]

SIDECAR_VERSION = 1
SIDECAR_SUFFIX = ".package-envelopes.json"

#: A body is short when it falls more than this below the declared maximum.
ENVELOPE_TOLERANCE_MM = 0.01

RULE_SHORT_BODY = "package_envelope_short_body"
RULE_SHORT_TAIL = "package_envelope_short_tail"
RULE_NOMINAL_MODEL = "package_envelope_nominal_model"
RULE_MODEL_MISSING = "package_envelope_model_missing"
RULE_MODEL_UNREADABLE = "package_envelope_model_unreadable"
RULE_DATUM_MISSING = "package_envelope_datum_missing"
RULE_NOT_PLACED = "package_envelope_not_placed"
RULE_MALFORMED = "package_envelope_malformed"

RULE_IDS: tuple[str, ...] = (
    RULE_SHORT_BODY,
    RULE_SHORT_TAIL,
    RULE_NOMINAL_MODEL,
    RULE_MODEL_MISSING,
    RULE_MODEL_UNREADABLE,
    RULE_DATUM_MISSING,
    RULE_NOT_PLACED,
    RULE_MALFORMED,
)
_MEASURED_RULES = (RULE_SHORT_BODY, RULE_SHORT_TAIL)

_RECORD_KEYS = frozenset(
    {
        "label",
        "lib_id",
        "references",
        "max_body_height_mm",
        "max_tail_depth_mm",
        "seating_datum_mm",
        "approved_model",
        "source",
    }
)
_PROJECT_VARIABLE = "${KIPRJMOD}"
_VARIABLE = re.compile(r"\$\{([^}]+)\}")
_EMBED_PREFIX = "kicad-embed://"
_WINDOWS_ABSOLUTE = re.compile(r"^[A-Za-z]:/")
#: Model-audit classes whose ``path`` is a file this check can open.
_READABLE_CLASSES = frozenset({"resolved", "placeholder", "lcsc_content_changed"})
_GAP_REASONS = {
    "dangling": "model file not found",
    "unresolved_var": "model path variable is undefined",
    "lcsc_cache_miss": "LCSC STEP not in the cache",
}


class StepError(ValueError):
    """A model file that yields no measurable solid, with the reason."""


# --------------------------------------------------------------------------
# Sidecar
# --------------------------------------------------------------------------


@dataclass
class PackageEnvelope:
    """One declared package envelope, as read."""

    label: str
    lib_id: str | None = None
    references: list[str] | None = None
    max_body_height_mm: float | None = None
    max_tail_depth_mm: float | None = None
    seating_datum_mm: float | None = None
    approved_model: str | None = None
    source: str | None = None

    def matches(self, lib_id: str, reference: str) -> bool:
        if self.lib_id is not None and lib_id == self.lib_id:
            return True
        return self.references is not None and reference in self.references


@dataclass
class PackageEnvelopeSidecar:
    """A board's ``<board>.package-envelopes.json`` as read."""

    path: Path
    records: list[PackageEnvelope] = field(default_factory=list)
    #: Everything that could not be read as declared, one line each.
    problems: list[str] = field(default_factory=list)


def package_envelope_sidecar_path(pcb_path: Path | str) -> Path:
    board = Path(pcb_path)
    return board.with_name(board.name + SIDECAR_SUFFIX)


def sidecar_declared(pcb_path: Path | None) -> bool:
    """True when a package-envelope sidecar sits next to *pcb_path*."""
    return pcb_path is not None and package_envelope_sidecar_path(pcb_path).is_file()


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def parse_package_envelope(record: Any, index: int) -> PackageEnvelope | str:
    """Resolve one record; a refusal is the problem text, naming the record."""
    label = f"packages[{index}]"
    if not isinstance(record, dict):
        return f"{label}: the entry is not a JSON object"
    name = record.get("label")
    if isinstance(name, str) and name.strip():
        label = name.strip()
    unknown = sorted(set(record) - _RECORD_KEYS)
    if unknown:
        return f"{label}: unknown key(s) {', '.join(unknown)}"

    lib_id = record.get("lib_id")
    if lib_id is not None and (not isinstance(lib_id, str) or not lib_id.strip()):
        return f"{label}: lib_id must be a non-empty string"
    references = record.get("references")
    if references is not None:
        if not isinstance(references, list) or not references:
            return f"{label}: references must be a non-empty list of reference designators"
        if any(not isinstance(r, str) or not r.strip() for r in references):
            return f"{label}: references must list non-empty reference designators"
        references = [r.strip() for r in references]
    if lib_id is None and references is None:
        return f"{label}: names neither a lib_id nor references"

    height = record.get("max_body_height_mm")
    if height is not None:
        height = _number(height)
        if height is None or height <= 0:
            return f"{label}: max_body_height_mm must be a positive number of millimetres"
    tail = record.get("max_tail_depth_mm")
    if tail is not None:
        tail = _number(tail)
        if tail is None or tail < 0:
            return f"{label}: max_tail_depth_mm must be a non-negative number of millimetres"
    datum = record.get("seating_datum_mm")
    if datum is not None:
        datum = _number(datum)
        if datum is None:
            return f"{label}: seating_datum_mm must be a finite number of millimetres"

    approved = record.get("approved_model")
    if approved is not None:
        if not isinstance(approved, str) or not approved.strip():
            return f"{label}: approved_model must be a project-relative STEP path"
        approved = approved.strip().replace("\\", "/")
        if os.path.isabs(approved) or approved.startswith("~") or _WINDOWS_ABSOLUTE.match(approved):
            return f"{label}: approved_model {approved!r} is absolute; it must be project-relative"
        foreign = [m.group(1) for m in _VARIABLE.finditer(approved) if m.group(1) != "KIPRJMOD"]
        if foreign:
            return f"{label}: approved_model may use only ${{KIPRJMOD}}, not ${{{foreign[0]}}}"
    source = record.get("source")
    if source is not None and not isinstance(source, str):
        return f"{label}: source must be a string"

    return PackageEnvelope(
        label=label,
        lib_id=lib_id.strip() if lib_id else None,
        references=references,
        max_body_height_mm=height,
        max_tail_depth_mm=tail,
        seating_datum_mm=datum,
        approved_model=approved,
        source=source,
    )


def read_package_envelope_sidecar(pcb_path: Path | str) -> PackageEnvelopeSidecar | None:
    """The board's envelope declarations; ``None`` when the board declares none.

    An unreadable file is returned with its ``problems`` rather than skipped:
    a declaration the owner wrote and the check cannot read is reported, never
    a silent pass.  Well-formed records beside a malformed one still run.
    """
    path = package_envelope_sidecar_path(pcb_path)
    if not path.is_file():
        return None
    sidecar = PackageEnvelopeSidecar(path=path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        sidecar.problems.append(f"{path.name}: unreadable: {exc}")
        return sidecar
    if not isinstance(data, dict) or data.get("version") != SIDECAR_VERSION:
        sidecar.problems.append(
            f"{path.name}: not a version {SIDECAR_VERSION} package-envelope sidecar"
        )
        return sidecar
    unknown = sorted(set(data) - {"version", "packages"})
    if unknown:
        sidecar.problems.append(f"{path.name}: unknown key(s) {', '.join(unknown)}")
    records = data.get("packages")
    if not isinstance(records, list):
        sidecar.problems.append(f"{path.name}: missing 'packages' list")
        return sidecar
    for index, record in enumerate(records):
        parsed = parse_package_envelope(record, index)
        if isinstance(parsed, str):
            sidecar.problems.append(f"{path.name}: {parsed}")
        else:
            sidecar.records.append(parsed)
    return sidecar


# --------------------------------------------------------------------------
# The (model ...) transform
# --------------------------------------------------------------------------

Vec3 = tuple[float, float, float]


@dataclass(frozen=True)
class ModelTransform:
    """Offset, scale and rotation of one ``(model ...)`` node.

    Coordinates are in the model's placement frame: +y up (the board's -y) and
    +z away from the seating face, before the board-side mirror that a
    back-side footprint applies.  Heights and lateral coordinates share this datum.
    """

    offset: Vec3 = (0.0, 0.0, 0.0)
    scale: Vec3 = (1.0, 1.0, 1.0)
    rotate: Vec3 = (0.0, 0.0, 0.0)

    @classmethod
    def from_node(cls, node: Any) -> ModelTransform:
        def triple(tag: str, default: Vec3) -> Vec3:
            child = node.find(tag) if node is not None else None
            xyz = child.find("xyz") if child is not None else None
            if xyz is None:
                return default
            parts: list[float] = []
            for i in range(3):
                value = xyz.get_float(i)
                parts.append(
                    default[i] if value is None or not math.isfinite(value) else float(value)
                )
            return (parts[0], parts[1], parts[2])

        return cls(
            triple("offset", (0.0, 0.0, 0.0)),
            triple("scale", (1.0, 1.0, 1.0)),
            triple("rotate", (0.0, 0.0, 0.0)),
        )

    def placed_direction(self, v: Vec3) -> Vec3:
        """Scale and rotate a vector without translating its origin."""
        x, y, z = (v[i] * self.scale[i] for i in range(3))
        ax, ay, az = (-math.radians(a) for a in self.rotate)
        y, z = y * math.cos(ax) - z * math.sin(ax), y * math.sin(ax) + z * math.cos(ax)
        x, z = x * math.cos(ay) + z * math.sin(ay), -x * math.sin(ay) + z * math.cos(ay)
        return x * math.cos(az) - y * math.sin(az), x * math.sin(az) + y * math.cos(az), z

    def placed_point(self, p: Vec3) -> Vec3:
        x, y, z = self.placed_direction(p)
        return x + self.offset[0], y + self.offset[1], z + self.offset[2]

    @property
    def _z_row(self) -> Vec3:
        # Third row of Rz(-rz) . Ry(-ry) . Rx(-rx).
        ax, ay = -math.radians(self.rotate[0]), -math.radians(self.rotate[1])
        return (-math.sin(ay), math.cos(ay) * math.sin(ax), math.cos(ay) * math.cos(ax))

    def placed_z(self, p: Vec3) -> float:
        row = self._z_row
        q = (p[0] * self.scale[0], p[1] * self.scale[1], p[2] * self.scale[2])
        return row[0] * q[0] + row[1] * q[1] + row[2] * q[2] + self.offset[2]

    def direction_z(self, v: Vec3) -> float:
        """The placed-Z component of a direction vector (scaled, rotated)."""
        row = self._z_row
        return (
            row[0] * v[0] * self.scale[0]
            + row[1] * v[1] * self.scale[1]
            + row[2] * v[2] * self.scale[2]
        )

    @property
    def tilted(self) -> bool:
        """True when a rotation about X or Y takes the seating plane off the board."""
        return any((math.radians(a) % math.pi) > 1e-9 for a in self.rotate[:2])


# --------------------------------------------------------------------------
# STEP: the solid's own geometry
# --------------------------------------------------------------------------

# Statements are scanned in sequence: the next label after the previous
# statement's ``;``, then the right-hand side up to the ``;`` outside strings
# and comments.  Each token is made atomic with ``(?=(X))\1`` (the pre-3.11
# idiom; possessive quantifiers need 3.11), so a corrupt file -- an
# unterminated string, a run of quotes, a truncated tail -- fails in linear
# time instead of backtracking through every way to split the quotes.
_LHS_RE = re.compile(r"#\s*(\d+)\s*=(?!=)")
_RHS_RE = re.compile(
    r"\s*((?:(?=([^;'/\"]+(?![^;'/\"])))\2"
    r"|(?=(\"[^\"]*(?:\"\"[^\"]*)*\"))\3"
    r"|(?=('[^']*(?:''[^']*)*'))\4"
    r"|(?=(/\*[^*]*(?:\*(?!/)[^*]*)*\*/))\5"
    r"|/(?!\*))*)\s*;",
    re.S,
)
_NAME_RE = re.compile(r"^\s*([A-Za-z_][A-Za-z_0-9]*)\s*\(")
_STRING_LEAD_RE = re.compile(r"^\s*'[^']*(?:''[^']*)*'", re.S)
_NUMBER = r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?"
_XYZ_RE = re.compile(rf"\(\s*({_NUMBER})\s*,\s*({_NUMBER})\s*,\s*({_NUMBER})\s*\)")
_REF_RE = re.compile(r"#\s*(\d+)")
_METRE_UNIT_RE = re.compile(r"SI_UNIT\s*\(\s*(\.[A-Z]+\.|[$*])\s*,\s*\.METRE\.\s*\)")

_SOLID_TYPES = frozenset(
    {"MANIFOLD_SOLID_BREP", "BREP_WITH_VOIDS", "FACETED_BREP", "SHELL_BASED_SURFACE_MODEL"}
)
_REPRESENTATION_TYPES = frozenset(
    {
        "ADVANCED_BREP_SHAPE_REPRESENTATION",
        "FACETED_BREP_SHAPE_REPRESENTATION",
        "MANIFOLD_SURFACE_SHAPE_REPRESENTATION",
        "GEOMETRICALLY_BOUNDED_SURFACE_SHAPE_REPRESENTATION",
        "GEOMETRICALLY_BOUNDED_WIREFRAME_SHAPE_REPRESENTATION",
        "SHAPE_REPRESENTATION",
    }
)
#: Entities whose every reference is part of the solid's topology.
_TOPOLOGY_TYPES = (
    _SOLID_TYPES
    | _REPRESENTATION_TYPES
    | frozenset(
        {
            "CLOSED_SHELL",
            "OPEN_SHELL",
            "ORIENTED_CLOSED_SHELL",
            "ORIENTED_OPEN_SHELL",
            "CONNECTED_FACE_SET",
            "ADVANCED_FACE",
            "FACE_SURFACE",
            "FACE",
            "ORIENTED_FACE",
            "FACE_BOUND",
            "FACE_OUTER_BOUND",
            "EDGE_LOOP",
            "VERTEX_LOOP",
            "POLY_LOOP",
            "ORIENTED_EDGE",
        }
    )
)
#: Curves that wrap the basis curve an edge's geometry sits behind.
_WRAPPER_TYPES = frozenset({"TRIMMED_CURVE", "SURFACE_CURVE", "SEAM_CURVE", "INTERSECTION_CURVE"})
#: Instanced geometry needs a placement transform this check does not apply,
#: so such a file is reported rather than guessed at.
_UNMEASURED_TYPES = frozenset({"MAPPED_ITEM", "CONTEXT_DEPENDENT_SHAPE_REPRESENTATION"})
_KEPT_TYPES = (
    _TOPOLOGY_TYPES
    | _WRAPPER_TYPES
    | {
        "PLANE",
        "CYLINDRICAL_SURFACE",
        "CONICAL_SURFACE",
        "LINE",
        "EDGE_CURVE",
        "VERTEX_POINT",
        "CIRCLE",
        "ELLIPSE",
        "AXIS2_PLACEMENT_3D",
        "CARTESIAN_POINT",
        "DIRECTION",
    }
)


def _top_level_fields(text: str) -> list[str]:
    """Split *text* on the commas that are outside parentheses and strings."""
    fields: list[str] = []
    depth = 0
    start = 0
    in_string = False
    i = 0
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
        elif ch == "," and depth == 0:
            fields.append(text[start:i])
            start = i + 1
        i += 1
    fields.append(text[start:])
    return fields


def _ref_of(field_text: str | None) -> int | None:
    if field_text is None:
        return None
    match = _REF_RE.search(field_text)
    return int(match.group(1)) if match else None


def _float_of(field_text: str | None) -> float | None:
    if field_text is None:
        return None
    try:
        value = float(field_text.strip())
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def _xyz(text: str) -> Vec3 | None:
    match = _XYZ_RE.search(text)
    if match is None:
        return None
    x, y, z = (_float_of(match.group(i)) for i in (1, 2, 3))
    if x is None or y is None or z is None:
        return None
    return (x, y, z)


@dataclass
class _StepEntities:
    solids: set[int] = field(default_factory=set)
    surfaces: dict[int, str] = field(default_factory=dict)
    face_surfaces: dict[int, int | None] = field(default_factory=dict)
    line_curves: set[int] = field(default_factory=set)
    points: dict[int, Vec3] = field(default_factory=dict)
    directions: dict[int, Vec3] = field(default_factory=dict)
    #: placement id -> (location point, axis direction, reference direction)
    placements: dict[int, tuple[int | None, int | None, int | None]] = field(default_factory=dict)
    vertex_points: dict[int, int | None] = field(default_factory=dict)
    poly_loops: dict[int, list[int]] = field(default_factory=dict)
    #: edge id -> (start vertex, end vertex, curve)
    edge_curves: dict[int, tuple[int | None, int | None, int | None]] = field(default_factory=dict)
    circles: dict[int, tuple[int | None, float]] = field(default_factory=dict)
    ellipses: dict[int, tuple[int | None, float, float]] = field(default_factory=dict)
    wrappers: dict[int, int | None] = field(default_factory=dict)
    topology: dict[int, list[int]] = field(default_factory=dict)
    roots: list[int] = field(default_factory=list)
    #: representations a product definition points at (SHAPE_DEFINITION_REPRESENTATION)
    product_reps: list[int] = field(default_factory=list)
    #: representation id -> representations related to it
    rep_relations: dict[int, list[int]] = field(default_factory=dict)
    unmeasured: set[str] = field(default_factory=set)

    def reachable(self, starts: Iterable[int]) -> Iterator[int]:
        seen: set[int] = set()
        queue = deque(starts)
        while queue:
            item = queue.popleft()
            if item not in seen:
                seen.add(item)
                yield item
                queue.extend(self.topology.get(item, ()))


def _fields_at(fields: list[str], count: int) -> list[str | None]:
    return [(fields[i] if i < len(fields) else None) for i in range(count)]


def _parse_step(text: str) -> _StepEntities:
    entities = _StepEntities()
    pos = 0
    while (lhs := _LHS_RE.search(text, pos)) is not None:
        rest = _RHS_RE.match(text, lhs.end())
        if rest is None:
            # A corrupt statement.  Resume after the next ``;`` rather than
            # after the label: an unterminated string would otherwise be
            # rescanned to end of file by every label it swallowed.
            nxt = text.find(";", lhs.end())
            pos = len(text) if nxt < 0 else nxt + 1
            continue
        pos = rest.end()
        rhs = rest.group(1)
        name_match = _NAME_RE.match(rhs)
        if name_match is None:
            continue
        name = name_match.group(1).upper()
        if name in _UNMEASURED_TYPES:
            entities.unmeasured.add(name)
            continue
        if name in ("SHAPE_DEFINITION_REPRESENTATION", "SHAPE_REPRESENTATION_RELATIONSHIP"):
            refs = [int(m.group(1)) for m in _REF_RE.finditer(rhs[name_match.end() :])]
            if name == "SHAPE_DEFINITION_REPRESENTATION":
                if len(refs) >= 2:
                    entities.product_reps.append(refs[1])
            elif len(refs) >= 2:
                entities.rep_relations.setdefault(refs[-2], []).append(refs[-1])
                entities.rep_relations.setdefault(refs[-1], []).append(refs[-2])
            continue
        if name not in _KEPT_TYPES:
            continue
        entity_id = int(lhs.group(1))
        # Drop the entity name and its leading name string, then the entity's
        # own closing parenthesis, so only the parameters remain.
        body = _STRING_LEAD_RE.sub("", rhs[name_match.end() :], count=1)
        body = body.strip().lstrip(",").strip()
        if body.endswith(")"):
            body = body[:-1].rstrip()
        if name in _SOLID_TYPES:
            entities.solids.add(entity_id)
        if name in ("ADVANCED_FACE", "FACE_SURFACE"):
            fields = _top_level_fields(body)
            entities.face_surfaces[entity_id] = _ref_of(fields[1]) if len(fields) > 1 else None
        if name in ("PLANE", "CYLINDRICAL_SURFACE", "CONICAL_SURFACE"):
            entities.surfaces[entity_id] = name
        elif name == "LINE":
            entities.line_curves.add(entity_id)
        elif name == "CARTESIAN_POINT":
            point = _xyz(body)
            if point is not None:
                entities.points[entity_id] = point
        elif name == "DIRECTION":
            direction = _xyz(body)
            if direction is not None:
                entities.directions[entity_id] = direction
        elif name == "AXIS2_PLACEMENT_3D":
            location, axis, ref = _fields_at(_top_level_fields(body), 3)
            entities.placements[entity_id] = (_ref_of(location), _ref_of(axis), _ref_of(ref))
        elif name == "VERTEX_POINT":
            entities.vertex_points[entity_id] = _ref_of(_fields_at(_top_level_fields(body), 1)[0])
        elif name == "EDGE_CURVE":
            start, end, curve = _fields_at(_top_level_fields(body), 3)
            entities.edge_curves[entity_id] = (_ref_of(start), _ref_of(end), _ref_of(curve))
        elif name == "CIRCLE":
            placement, radius = _fields_at(_top_level_fields(body), 2)
            entities.circles[entity_id] = (_ref_of(placement), _float_of(radius) or 0.0)
        elif name == "ELLIPSE":
            placement, major, minor = _fields_at(_top_level_fields(body), 3)
            entities.ellipses[entity_id] = (
                _ref_of(placement),
                _float_of(major) or 0.0,
                _float_of(minor) or 0.0,
            )
        elif name in _WRAPPER_TYPES:
            entities.wrappers[entity_id] = _ref_of(_fields_at(_top_level_fields(body), 1)[0])
        elif name == "POLY_LOOP":
            entities.poly_loops[entity_id] = [int(m.group(1)) for m in _REF_RE.finditer(body)]
        else:
            entities.topology[entity_id] = [int(m.group(1)) for m in _REF_RE.finditer(body)]
    # Only geometry the placed product reaches is measured: a solid the file
    # carries but no product representation references is not part of the
    # part KiCad exports, so it must not move the measurement.
    seen: set[int] = set()
    queue = deque(entities.product_reps)
    while queue:
        rep = queue.popleft()
        if rep in seen:
            continue
        seen.add(rep)
        if rep in entities.topology:
            entities.roots.append(rep)
        queue.extend(entities.rep_relations.get(rep, ()))
    return entities


def _length_unit_scale(text: str) -> float:
    """Scale from the file's length unit to millimetres.

    Only millimetres are interpreted.  How the exporter treats another unit is
    not something this check can vouch for, so such a file is refused, not
    converted.
    """
    prefixes = _METRE_UNIT_RE.findall(text)
    if not prefixes:
        raise StepError("STEP file declares no metre length unit")
    unusual = sorted({p for p in prefixes if p != ".MILLI."})
    if unusual:
        raise StepError(
            "STEP length unit is not millimetres (SI_UNIT prefix "
            + ", ".join("none" if p in ("$", "*") else p for p in unusual)
            + ")"
        )
    return 1.0


@dataclass(frozen=True)
class PlacedBody:
    """The placed extent of one model along the model's Z."""

    z_min: float
    z_max: float
    vertices: int
    closed_curves: int


def _unit(v: Vec3) -> Vec3 | None:
    length = math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2])
    if length < 1e-12:
        return None
    return (v[0] / length, v[1] / length, v[2] / length)


def _cross(a: Vec3, b: Vec3) -> Vec3:
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def _lookup(table: dict[int, Vec3], key: int | None) -> Vec3 | None:
    if key is not None and key not in table:
        raise StepError(f"STEP geometry references missing entity #{key}")
    return table[key] if key is not None else None


def _circle_axes(entities: _StepEntities, placement_id: int | None) -> tuple[Vec3, Vec3, Vec3]:
    """Centre, in-plane axis ``u`` (the reference direction) and ``v = axis x u``."""
    placement = entities.placements.get(placement_id) if placement_id is not None else None
    location, axis_ref, ref_ref = placement or (None, None, None)
    center = _lookup(entities.points, location)
    axis = _unit(_lookup(entities.directions, axis_ref) or (0.0, 0.0, 1.0)) or (0.0, 0.0, 1.0)
    u = (
        _unit(_lookup(entities.directions, ref_ref) or (0.0, 0.0, 0.0))
        if ref_ref is not None
        else None
    )
    if u is None or abs(sum(a * b for a, b in zip(axis, u, strict=True))) > 1 - 1e-9:
        # No usable reference direction: any unit vector perpendicular to the axis.
        basis = (1.0, 0.0, 0.0) if abs(axis[0]) < 0.9 else (0.0, 1.0, 0.0)
        u = _unit(_cross(axis, basis)) or (1.0, 0.0, 0.0)
    return center or (0.0, 0.0, 0.0), u, _unit(_cross(axis, u)) or (0.0, 1.0, 0.0)


def _basis_curve(entities: _StepEntities, curve: int | None) -> int | None:
    seen: set[int] = set()
    while curve is not None and curve in entities.wrappers and curve not in seen:
        seen.add(curve)
        curve = entities.wrappers[curve]
    return curve


def _curve_axes(
    entities: _StepEntities, curve: int | None, *, require_placement: bool = False
) -> tuple[Vec3, Vec3, Vec3, float, float] | None:
    if curve is None:
        return None
    if curve in entities.circles:
        placement, ru = entities.circles[curve]
        rv = ru
    elif curve in entities.ellipses:
        placement, ru, rv = entities.ellipses[curve]
    else:
        return None
    if require_placement:
        if placement is None or placement not in entities.placements or ru <= 0 or rv <= 0:
            raise StepError("STEP curve is missing its placement or radius")
        if entities.placements[placement][0] is None:
            raise StepError("STEP curve has no center point")
    center, u, v = _circle_axes(entities, placement)
    return center, u, v, ru, rv


def _place_closed_curve(
    entities: _StepEntities,
    curve_id: int | None,
    transform: ModelTransform,
    scale: float,
    zs: list[float],
) -> bool:
    """Contribute a closed edge's full circle or ellipse; True when it did."""
    axes = _curve_axes(entities, _basis_curve(entities, curve_id))
    if axes is None:
        return False
    center, u, v, ru, rv = axes
    center_z = transform.placed_z((center[0] * scale, center[1] * scale, center[2] * scale))
    half = math.hypot(ru * scale * transform.direction_z(u), rv * scale * transform.direction_z(v))
    zs.extend((center_z - half, center_z + half))
    return True


def place_solid(text: str, transform: ModelTransform) -> PlacedBody:
    """Place the solid geometry of a STEP file's *text* through *transform*.

    Only points the solid topology references are measured, plus the full
    extent of closed circular and elliptical edges.  Raises :class:`StepError`
    when nothing measurable is found.
    """
    entities = _parse_step(text)
    if entities.unmeasured:
        raise StepError(
            "instanced geometry (" + ", ".join(sorted(entities.unmeasured)) + ") is not measured"
        )
    if not entities.roots:
        raise StepError("no solid geometry found (no product shape representation reaches a solid)")
    scale = _length_unit_scale(text)
    zs: list[float] = []
    vertices = 0
    closed_curves = 0

    def point_z(point_id: int | None) -> None:
        nonlocal vertices
        p = entities.points.get(point_id) if point_id is not None else None
        if p is not None:
            vertices += 1
            zs.append(transform.placed_z((p[0] * scale, p[1] * scale, p[2] * scale)))

    for entity_id in entities.reachable(entities.roots):
        if entity_id in entities.vertex_points:
            point_z(entities.vertex_points[entity_id])
        elif entity_id in entities.poly_loops:
            for point_id in entities.poly_loops[entity_id]:
                point_z(point_id)
        elif entity_id in entities.edge_curves:
            start, end, curve = entities.edge_curves[entity_id]
            point_z(entities.vertex_points.get(start) if start is not None else None)
            point_z(entities.vertex_points.get(end) if end is not None else None)
            if start is not None and start == end:
                closed_curves += _place_closed_curve(entities, curve, transform, scale, zs)
    if not zs:
        raise StepError("no solid geometry found (no referenced vertices)")
    return PlacedBody(min(zs), max(zs), vertices, closed_curves)


def _solid_boundary(
    entities: _StepEntities, solid: int, transform: ModelTransform
) -> Iterator[tuple[int, list[Vec3]]]:
    """Yield placed loops and edges of the solid, refusing unbounded surfaces."""
    for item in entities.reachable([solid]):
        if item in entities.face_surfaces and entities.face_surfaces[item] not in entities.surfaces:
            raise StepError("unsupported STEP face surface")
        if item in entities.poly_loops:
            try:
                yield (
                    item,
                    [transform.placed_point(entities.points[p]) for p in entities.poly_loops[item]],
                )
            except KeyError as exc:
                raise StepError("STEP polygon has an unresolved point") from exc
        elif item in entities.edge_curves:
            start, end, curve = entities.edge_curves[item]
            curve = _basis_curve(entities, curve)
            if curve in entities.line_curves:
                endpoints = []
                for vertex in (start, end):
                    point = _lookup(
                        entities.points,
                        entities.vertex_points.get(vertex) if vertex is not None else None,
                    )
                    if point is None:
                        raise StepError("STEP edge has an unresolved vertex")
                    endpoints.append(transform.placed_point(point))
                yield item, endpoints
                continue

            axes = _curve_axes(entities, curve, require_placement=True)
            if axes is None or start is None or start != end:
                raise StepError("STEP edge must be straight or a closed circle/ellipse")
            center, u, v, ru, rv = axes
            c = transform.placed_point(center)
            du = transform.placed_direction(u)
            dv = transform.placed_direction(v)
            # Include exact placed Z extrema even on an oblique ellipse.
            peak = math.atan2(rv * dv[2], ru * du[2])
            angles = sorted(
                {i * math.tau / 128 for i in range(128)}
                | {peak % math.tau, (peak + math.pi) % math.tau}
            )
            # Intersect consecutive tangents: the polygon encloses the curve.
            # Tangents at the Z extrema keep the axial height exact.
            ring = []
            for first, last in zip(angles, angles[1:] + [math.tau], strict=True):
                mid = (first + last) / 2
                scale = 1 / math.cos((last - first) / 2)
                a, b = ru * math.cos(mid) * scale, rv * math.sin(mid) * scale
                ring.append(
                    (
                        c[0] + a * du[0] + b * dv[0],
                        c[1] + a * du[1] + b * dv[1],
                        c[2] + a * du[2] + b * dv[2],
                    )
                )
            yield item, ring


def projected_step_solids(
    path: Path, transform: ModelTransform, opposite: bool, thickness: float
) -> list[tuple[list[tuple[float, float]], float]]:
    """Clip each placed solid at the cavity face. Keep separate pins and bodies separate."""
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    if "ISO-10303" not in text[:4096]:
        raise StepError("not a STEP file")
    _length_unit_scale(text)
    entities = _parse_step(text)
    if entities.unmeasured:
        raise StepError("instanced STEP geometry is unsupported")
    solids = entities.solids.intersection(entities.reachable(entities.roots))
    if not solids:
        raise StepError("no product representation reaches a solid")
    result = []
    for solid in sorted(solids):
        points: list[tuple[float, float]] = []
        height = -math.inf
        boundaries: dict[int, list[Vec3]] = {}
        for edge, loop in _solid_boundary(entities, solid, transform):
            clipped = [(x, y, -thickness - z if opposite else z) for x, y, z in loop]
            boundaries[edge] = clipped
            for p, q in zip(clipped, clipped[1:] + clipped[:1], strict=True):
                height = max(height, p[2])
                if p[2] > 0:
                    points.append((p[0], p[1]))
                if (p[2] > 0) != (q[2] > 0):
                    f = p[2] / (p[2] - q[2])
                    points.append((p[0] + f * (q[0] - p[0]), p[1] + f * (q[1] - p[1])))
        # A cone or tilted cylinder can intersect the board between its two
        # rims. Its one STEP seam cannot describe that cross-section. Slice the
        # convex hull of this face's boundary, keeping unrelated solids apart.
        for face in entities.reachable([solid]):
            surface = entities.face_surfaces.get(face)
            if surface is None or entities.surfaces.get(surface) not in (
                "CYLINDRICAL_SURFACE",
                "CONICAL_SURFACE",
            ):
                continue
            rim = {p for edge in entities.reachable([face]) for p in boundaries.get(edge, ())}
            above = [p for p in rim if p[2] > 0]
            below = [p for p in rim if p[2] <= 0]
            for p in above:
                for q in below:
                    f = p[2] / (p[2] - q[2])
                    points.append((p[0] + f * (q[0] - p[0]), p[1] + f * (q[1] - p[1])))
        if height == -math.inf:
            raise StepError("STEP solid has no referenced boundary")
        if height > 0:
            result.append((points, height))
    return result


def measure_step_solid(path: Path | str, transform: ModelTransform) -> PlacedBody:
    """Place the solid geometry of the STEP file at *path* through *transform*."""
    try:
        text = Path(path).read_text(encoding="utf-8-sig", errors="replace")
    except OSError as exc:
        raise StepError(f"cannot read model: {exc}") from exc
    if "ISO-10303" not in text[:4096]:
        raise StepError("not a STEP file (no ISO-10303 header)")
    return place_solid(text, transform)


# --------------------------------------------------------------------------
# The check
# --------------------------------------------------------------------------


@dataclass
class EnvelopeFinding:
    """One per-package finding being grouped, before it becomes a violation."""

    rule_id: str
    detail: list[str] = field(default_factory=list)
    references: list[str] = field(default_factory=list)
    values: list[float] = field(default_factory=list)
    required: float | None = None
    paths: list[str] = field(default_factory=list)


@dataclass
class PackageEnvelopeReport:
    """What :func:`check_package_envelopes` found, with the per-host detail."""

    results: DRCResults
    #: Footprints whose envelope depends on a host model library.  Their
    #: measurement is a note, never a finding, so evidence stays portable.
    host_library_refs: int = 0
    #: Lines for stderr: host-only measurements and absent libraries.
    notes: list[str] = field(default_factory=list)


def _fmt(value: float) -> str:
    return f"{value:.3f} mm"


def _is_hidden(model_node: Any) -> bool:
    hidden = model_node.get("hide")
    return hidden is not None and hidden.get_first_atom() != "no"


def _portable(raw: str) -> bool:
    """True when the model ref travels with the board."""
    if not raw or raw.startswith(_EMBED_PREFIX) or raw.startswith("~"):
        return False
    if os.path.isabs(raw) or _WINDOWS_ABSOLUTE.match(raw):
        return False
    from ..pcb.model_audit import is_library_rooted_ref

    return not is_library_rooted_ref(raw)


def _read_footprints(pcb_path: Path, pcb_dir: Path) -> list[dict[str, Any]]:
    from ..cli.runner import _get_fp_reference
    from ..pcb.model_audit import build_environment, classify_footprint
    from ..schema.pcb import _is_footprint_tag
    from ..sexp import parse_file

    doc = parse_file(pcb_path)
    if doc.name != "kicad_pcb":
        raise ValueError("Expected kicad_pcb root for package envelopes")
    variables = build_environment("host", pcb_path=pcb_path)
    footprints: list[dict[str, Any]] = []
    for footprint in doc.children:
        if not _is_footprint_tag(footprint.name):
            continue
        reference = _get_fp_reference(footprint) or "<unknown>"
        layer_node = footprint.find("layer")
        layer = (layer_node.get_string(0) if layer_node is not None else None) or "F.Cu"
        visible = [m for m in footprint.find_all("model") if not _is_hidden(m)]
        entry: dict[str, Any] = {
            "reference": reference,
            "lib_id": str(footprint.get_first_atom() or ""),
            "layer": layer,
            "models": [],
            "no_model_reason": None,
            "missing_root": None,
        }
        if not footprint.find_all("model"):
            entry["no_model_reason"] = "footprint has no model"
        elif not visible:
            entry["no_model_reason"] = "every model is hidden"
        else:
            audit, rows = classify_footprint(footprint, variables, pcb_dir, set(), reference)
            entry["missing_root"] = audit.missing_root
            for node, (_ref, raw, klass, path) in zip(visible, rows, strict=True):
                entry["models"].append(
                    {
                        "raw": raw,
                        "klass": klass,
                        "path": path,
                        "portable": _portable(raw),
                        "embedded": raw.startswith(_EMBED_PREFIX),
                        "transform": ModelTransform.from_node(node),
                    }
                )
        footprints.append(entry)
    return footprints


def _emit(
    results: DRCResults,
    label: str,
    source: str | None,
    rule_id: str,
    finding: EnvelopeFinding,
) -> None:
    message = f"{label}: " + "; ".join(finding.detail)
    if finding.paths:
        message += f" [model: {', '.join(dict.fromkeys(finding.paths))}]"
    if rule_id in _MEASURED_RULES:
        if source:
            message += f" (envelope source: {source})"
    results.add(
        DRCViolation(
            rule_id=rule_id,
            severity="warning",
            message=message,
            items=tuple(dict.fromkeys(finding.references)),
            actual_value=(
                finding.values[0]
                if finding.values and max(finding.values) - min(finding.values) < 1e-6
                else None
            ),
            required_value=finding.required,
        )
    )


@dataclass
class _Measured:
    """What measuring one footprint's models produced."""

    bodies: list[PlacedBody] = field(default_factory=list)
    #: the model each of ``bodies`` came from, in the same order
    models: list[dict[str, Any]] = field(default_factory=list)
    paths: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    unreadable: list[str] = field(default_factory=list)
    host_bodies: list[PlacedBody] = field(default_factory=list)
    host_models: list[dict[str, Any]] = field(default_factory=list)
    #: why a host-library model could not be read: host detail, never a finding
    host_unreadable: list[str] = field(default_factory=list)


def _measure_models(fp: dict[str, Any]) -> _Measured:
    """Measure a footprint's models.

    Project-relative bodies become findings.  A host-library model is measured
    for a stderr note only, and a failure to read one is part of that note: a
    file's presence on this host must never change the portable result.
    """
    out = _Measured()
    for m in fp["models"]:
        if m["embedded"]:
            out.unreadable.append(f"{m['raw']}: embedded model data is not read")
        elif m["klass"] in _READABLE_CLASSES and m["path"]:
            try:
                body = measure_step_solid(m["path"], m["transform"])
            except StepError as exc:
                if m["portable"]:
                    out.unreadable.append(f"{m['path']}: {exc}")
                else:
                    out.host_models.append(m)
                    out.host_unreadable.append(f"{m['raw']}: {exc}")
                continue
            if m["portable"]:
                out.bodies.append(body)
                out.models.append(m)
                out.paths.append(m["path"])
            else:
                out.host_bodies.append(body)
                out.host_models.append(m)
        elif m["portable"]:
            out.missing.append(f"{m['raw']}: {_GAP_REASONS.get(m['klass'], m['klass'])}")
        else:
            out.host_models.append(m)
    return out


def _datum_model(models: list[dict[str, Any]], approved_real: str | None) -> dict[str, Any] | None:
    """The model the seating datum is declared in, independent of model order.

    The datum is a coordinate in the approved model's own frame.  Without an
    approved model among them, it is only meaningful when one model is measured.
    """
    if approved_real is not None:
        for m in models:
            if m["path"] and os.path.realpath(m["path"]) == approved_real:
                return m
    return models[0] if len(models) == 1 else None


def _host_note(
    fp: dict[str, Any],
    measured: _Measured,
    record: PackageEnvelope,
) -> str:
    where = f"{fp['reference']} ({fp['layer']})"
    host_bodies = measured.host_bodies
    refs = ", ".join(m["raw"] for m in measured.host_models)
    datum_model = _datum_model(measured.host_models, None)
    if host_bodies and record.seating_datum_mm is not None and datum_model is not None:
        datum_z = datum_model["transform"].placed_z((0.0, 0.0, record.seating_datum_mm))
        body = max(b.z_max for b in host_bodies) - datum_z
        tail = datum_z - min(b.z_min for b in host_bodies)
        measured_text = f"measures {_fmt(body)} body / {_fmt(tail)} tails from the seating datum"
    elif host_bodies:
        span = max(b.z_max for b in host_bodies) - min(b.z_min for b in host_bodies)
        measured_text = f"spans {_fmt(span)} along Z"
    else:
        measured_text = "not measured on this host"
        if measured.host_unreadable:
            measured_text += " (" + "; ".join(measured.host_unreadable) + ")"
        elif fp["missing_root"]:
            measured_text += f" (no model library at ${{{fp['missing_root']}}})"
    return (
        f"NOTE: {where}: host-library model ({refs}) {measured_text} "
        "(not a finding: the model is not project-relative; replace it with the "
        "approved project-relative STEP to judge the envelope)"
    )


def check_package_envelopes(pcb_path: Path | str) -> PackageEnvelopeReport:
    """Judge every footprint the board's package-envelope sidecar names."""
    pcb_path = Path(pcb_path)
    sidecar = read_package_envelope_sidecar(pcb_path)
    results = DRCResults()
    report = PackageEnvelopeReport(results=results)
    if sidecar is None:
        return report
    for problem in sidecar.problems:
        results.add(
            DRCViolation(
                rule_id=RULE_MALFORMED,
                severity="warning",
                message=f"package-envelope sidecar: {problem}",
            )
        )
    if not sidecar.records:
        return report

    pcb_dir = pcb_path.resolve().parent
    footprints = _read_footprints(pcb_path, pcb_dir)
    placed = {f["reference"] for f in footprints}

    for record in sidecar.records:
        if record.references:
            absent = [r for r in record.references if r not in placed]
            if absent:
                results.add(
                    DRCViolation(
                        rule_id=RULE_NOT_PLACED,
                        severity="warning",
                        message=(
                            f"{record.label}: declared reference(s) not on the board: "
                            + ", ".join(absent)
                        ),
                        items=tuple(absent),
                    )
                )
        matched = [f for f in footprints if record.matches(f["lib_id"], f["reference"])]
        if not matched:
            continue

        groups: dict[str, EnvelopeFinding] = {}

        def group(rule_id: str) -> EnvelopeFinding:
            return groups.setdefault(rule_id, EnvelopeFinding(rule_id))

        approved_real: str | None = None
        if record.approved_model is not None:
            approved = Path(record.approved_model.replace(_PROJECT_VARIABLE, str(pcb_dir)))
            if not approved.is_absolute():
                approved = pcb_dir / approved
            approved_real = os.path.realpath(approved) if approved.is_file() else None

        judge_body = record.seating_datum_mm is not None and record.max_body_height_mm is not None
        judge_tail = record.seating_datum_mm is not None and record.max_tail_depth_mm is not None

        for fp in matched:
            where = f"{fp['reference']} ({fp['layer']})"
            if not fp["models"]:
                finding = group(RULE_MODEL_MISSING)
                finding.detail.append(f"{where}: {fp['no_model_reason']}")
                finding.references.append(fp["reference"])
                continue

            # Provenance first: a fact about the ref text, the same on every host.
            shown = next((m["raw"] for m in fp["models"] if m["path"]), fp["models"][0]["raw"])
            if record.approved_model is None:
                nominal = "no approved_model is declared for this package"
            elif approved_real is None:
                nominal = f"approved model {record.approved_model!r} is not in the project"
            elif not any(
                m["portable"] and m["path"] and os.path.realpath(m["path"]) == approved_real
                for m in fp["models"]
            ):
                nominal = f"not the approved model {record.approved_model}"
            else:
                nominal = None
            if nominal:
                finding = group(RULE_NOMINAL_MODEL)
                finding.detail.append(f"{where}: {shown}: {nominal}")
                finding.references.append(fp["reference"])

            # Then the measurement: project-relative models become findings; a
            # host-library model is measured for a stderr note and nothing else.
            measured = _measure_models(fp)
            bodies, paths = measured.bodies, measured.paths
            if measured.unreadable:
                finding = group(RULE_MODEL_UNREADABLE)
                finding.detail.extend(f"{where}: {u}" for u in measured.unreadable)
                finding.references.append(fp["reference"])
            if measured.missing:
                finding = group(RULE_MODEL_MISSING)
                finding.detail.extend(f"{where}: {u}" for u in measured.missing)
                finding.references.append(fp["reference"])
            if measured.host_models:
                report.host_library_refs += 1
                report.notes.append(_host_note(fp, measured, record))
            if not bodies:
                continue

            z_min = min(b.z_min for b in bodies)
            z_max = max(b.z_max for b in bodies)
            if not (judge_body or judge_tail):
                absent = [
                    name
                    for name, value in (
                        ("seating_datum_mm", record.seating_datum_mm),
                        ("max_body_height_mm", record.max_body_height_mm),
                        ("max_tail_depth_mm", record.max_tail_depth_mm),
                    )
                    if value is None
                ]
                finding = group(RULE_DATUM_MISSING)
                finding.detail.append(
                    f"{where}: envelope cannot be judged, {', '.join(absent)} not declared "
                    f"(model spans {_fmt(z_max - z_min)} along Z; body and tails not separated)"
                )
                finding.references.append(fp["reference"])
                finding.paths.extend(paths)
                continue

            datum_model = _datum_model(measured.models, approved_real)
            if datum_model is None:
                finding = group(RULE_DATUM_MISSING)
                finding.detail.append(
                    f"{where}: envelope cannot be judged, the seating datum is declared in "
                    f"the approved model's frame but {len(measured.models)} models are "
                    "measured and none is the approved model"
                )
                finding.references.append(fp["reference"])
                finding.paths.extend(paths)
                continue
            transform = datum_model["transform"]
            datum_z = transform.placed_z((0.0, 0.0, record.seating_datum_mm))
            body = z_max - datum_z
            tail = datum_z - z_min
            tilt = (
                " (seating plane tilted by the model rotation; read along the board normal)"
                if transform.tilted
                else ""
            )
            if judge_body and record.max_body_height_mm - body > ENVELOPE_TOLERANCE_MM:
                finding = group(RULE_SHORT_BODY)
                finding.detail.append(f"{where}: body {_fmt(body)} above the seating datum{tilt}")
                finding.references.append(fp["reference"])
                finding.values.append(body)
                finding.required = record.max_body_height_mm
                finding.paths.extend(paths)
            if judge_tail and record.max_tail_depth_mm - tail > ENVELOPE_TOLERANCE_MM:
                finding = group(RULE_SHORT_TAIL)
                finding.detail.append(f"{where}: tails {_fmt(tail)} below the seating datum{tilt}")
                finding.references.append(fp["reference"])
                finding.values.append(tail)
                finding.required = record.max_tail_depth_mm
                finding.paths.extend(paths)

        for rule_id in RULE_IDS:
            grouped = groups.get(rule_id)
            if grouped is not None:
                _emit(results, record.label, record.source, rule_id, grouped)

    return report
