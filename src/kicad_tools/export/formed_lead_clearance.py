"""Nominal geometry of a formed load lead lap-soldered to the reinforcement (Issue #11181).

A formed lead is a round conductor whose stripped end enters a plated bore,
is bent on the installed face and laid along the board's own reinforcement
copper, where it is lap-soldered over a contact span: a plated-hole entry, a
three-dimensional formed end and a distributed wire-to-wire joint. It is
declared in the ``<board>.formed-leads.json`` sidecar: the conductor's 3D
centreline, the prepared bundle gauge with its tolerance, the bore with its
finished diameter and usable depth, the assembly envelope's height, the
minimum bend radius of the gauge, the intended contact span, the position and
height of the counter-conductor and other protrusions, the installed face, the
common net, the solder bond's state and the owner's allowances. ``kct export``
measures that declaration against the artwork the package will ship, for
engineering review only.

**The frame.** ``x`` and ``y`` are sheet-absolute like the flat-link sidecar.
``z`` is the conductor centreline's height above the installed face's copper
surface, positive away from the board: a bundle of radius ``r`` lying on the
face has ``z = r``, and the portion that passes through the bore is negative.

**What is measured.** The bore is placed the way a flat link's eye is -- on a
plated drill centre of the shipped Excellon members, on its net's plotted
copper and on a plotted mask opening of the installed face -- and then the
declared fit: the finished bore against the prepared bundle at tolerance, the
finished bore against the drill that made it, and the lead's path through the
bore's usable depth. The wettable lap length is the length of the contact
span's centreline that is seated (at or below the seating height within the
placement tolerance) and lies on exposed copper of the common net on the
installed face; a mask opening that stops short shortens it. The lead's rise
above the face (its greatest centreline height plus the prepared radius) is
set against the declared envelope height, the tightest bend of the centreline
against the declared minimum, and each declared protrusion's plan distance,
overlap and height against the lead's footprint. On both faces the footprint
-- the plan projection of the lead grown by the prepared radius, the solder
reach and the placement tolerance -- gets the flat link's two edge-to-edge
minima and the distance to the finished edge. Each number names its nearest
witness: a vertex of the centreline, a protrusion's label, a net, a pad, a
member and its SHA-256 digest.

**No verdict, no sharing figure.** The report measures geometry. It applies no
threshold, it never fails an export, and the path-ampacity results are neither
read nor changed. The unreinforced current result the record declares is
carried beside the geometry unchanged; the lead's minimum share is the
declared load less that result when the bond is declared closed, and nothing
when it is declared open. Establishing current sharing needs a measured or
explicitly modelled contact resistance and conductor terminations: such a
declaration is reported as declared, never evaluated here.

Coverage is reported, never guessed
===================================

* ``malformed_record`` -- the entry lacks a face, a net, a centreline of at
  least two finite points, a valid contact span, or carries an invalid bond.
* ``prepared_missing`` / ``prepared_invalid`` -- the prepared bundle's
  diameter or tolerance is absent, not positive or negative.
* ``bore_missing`` / ``bore_invalid`` -- the bore's position, finished
  diameter or usable depth is absent or not positive.
* ``envelope_missing`` / ``envelope_invalid`` -- the assembly envelope's
  height is absent or not positive.
* ``bend_radius_missing`` / ``bend_radius_invalid`` -- the minimum bend radius
  is absent or not positive.
* ``protrusions_invalid`` -- a protrusion lacks a label, a position, a height
  or a positive diameter.
* ``current_invalid`` -- the declared current figures are not finite,
  non-negative numbers.
* ``allowance_missing`` / ``allowance_invalid`` -- the record does not supply
  the solder, placement and board-edge allowances as finite, non-negative mm.
* ``film_conflict`` -- the record names a film already named with a different
  archive; the first declaration is kept and this record is not measured.
* ``missing_artwork`` / ``missing_drill`` -- a copper or mask member of a film,
  or the Excellon members, are absent or unreadable.
* ``no_drill_at_bore`` / ``non_plated_drill`` / ``plating_unknown`` /
  ``net_mismatch`` / ``missing_net_attribute`` / ``unverified_registration`` /
  ``bore_not_open`` -- the bore is not registered, for the reasons a flat
  link's eye is not.
* ``bore_exceeds_drill`` -- the declared finished bore exceeds the drill that
  stands on it.
* ``lead_not_in_bore`` -- no part of the centreline lies between the installed
  face and the bore's usable depth.
* ``unattributed_copper`` -- copper plotted without an X2 net attribute could
  be the nearest conductor.
* ``missing_edge`` -- the Edge.Cuts member is absent or unreadable.
* ``protrusions_undeclared`` / ``current_undeclared`` -- the record carries no
  protrusion list or no current figures; the measurement that needs them is
  reported as missing, never assumed.
"""

from __future__ import annotations

import json
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from shapely.geometry import LineString, Point, Polygon  # type: ignore[import-untyped]
from shapely.ops import unary_union  # type: ignore[import-untyped]

from .flat_link_clearance import (
    NOMINAL,
    Eye,
    _describe_minimum,
    _Drill,
    _edge_measurement,
    _face_measurement,
    _Film,
    _load_drill,
    _load_film,
    _measure_eye,
    _net_name,
    _number,
    _point,
    _Refused,
    _same_archive,
    _unmeasured_edge,
    _unmeasured_face,
)
from .preflight import PreflightResult
from .reinforcement_clearance import _UNCERTAINTY_MM, SIDES, _Face

SCHEMA = "kct.formed-lead-clearance.v1"
CHECK_NAME = "formed_lead_clearance"
SCOPE = (
    "nominal geometry of a formed lead lap-soldered to the reinforcement, against the shipped "
    "films, for engineering review; no clearance, ampacity or current-sharing verdict"
)
STATEMENT = (
    "The measurements earn no ampacity, thermal or electrical credit and apply no threshold: "
    "the path-ampacity results are not read or changed, the unreinforced current result is "
    "carried as declared, and current sharing needs a measured or explicitly modelled contact "
    "resistance and conductor terminations, which this report declares but never evaluates."
)
SIDECAR_VERSION = 1
SIDECAR_SUFFIX = ".formed-leads.json"
#: The owner's allowances, in mm, that every record supplies.
ALLOWANCES = ("solder", "placement", "board_edge")
BONDS = ("closed", "open")
#: The reasons a flat link's eye refuses, as the bore names them.
_BORE_REASONS = {"no_drill_at_eye": "no_drill_at_bore", "eye_not_open": "bore_not_open"}
#: A bore refused for one of these still has its drill, copper and mask standing
#: on it: the footprint's position is proven, so its faces, edge and lap are measured.
_PROVEN_BORE = ("bore_not_open", "bore_exceeds_drill", "lead_not_in_bore")
_COORDINATE_FRAME = (
    "sheet-absolute (sidecar frame), y down, mm; z is the conductor centreline's height above "
    "the installed face's copper surface"
)
_PROJECTED_DETAIL = (
    "the lead has no portion on this face: the installed face's footprint is projected here"
)


# --------------------------------------------------------------------------- records


@dataclass
class Bore:
    """The plated hole the lead enters: where, how wide when finished, how deep is usable."""

    x: float
    y: float
    finished_diameter: float
    depth: float


@dataclass
class Protrusion:
    """A body standing on the installed face near the lead: the counter-conductor or another."""

    label: str
    x: float
    y: float
    height: float
    diameter: float
    net: str | None


@dataclass
class FormedLead:
    """One sidecar record resolved, not yet measured."""

    label: str
    face: str
    net: str
    centerline: list[tuple[float, float, float]]
    prepared_diameter: float
    prepared_tolerance: float
    bore: Bore
    envelope_height: float
    min_bend_radius: float
    span: tuple[int, int]
    bond: str
    protrusions: list[Protrusion] | None
    current: dict[str, float] | None
    contact_resistance: dict[str, Any] | None
    terminations: dict[str, Any] | None
    allowances: dict[str, float]
    films: dict[str, str]


@dataclass
class FormedLeadSidecar:
    """A board's ``<board>.formed-leads.json`` as read, or why it could not be."""

    path: Path
    records: list[Any]
    problem: str | None = None


def read_formed_lead_sidecar(board: Path) -> FormedLeadSidecar | None:
    """The board's formed-lead declaration; ``None`` when the board declares none.

    An unreadable file is returned with its ``problem`` rather than skipped:
    a declaration the owner wrote and the export cannot read is reported,
    never a silent pass. The file is never rewritten.
    """
    path = board.with_name(board.name + SIDECAR_SUFFIX)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return FormedLeadSidecar(path, [], f"{path.name}: unreadable: {exc}")
    if not isinstance(data, dict) or data.get("version") != SIDECAR_VERSION:
        return FormedLeadSidecar(
            path, [], f"{path.name}: not a version {SIDECAR_VERSION} formed-lead sidecar"
        )
    records = data.get("formed_leads")
    if not isinstance(records, list):
        return FormedLeadSidecar(path, [], f"{path.name}: missing 'formed_leads' list")
    return FormedLeadSidecar(path, records)


def _point3(value: Any) -> tuple[float, float, float] | None:
    """A finite ``(x, y, z)`` from an ``[x, y, z]`` triple."""
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        return None
    x, y, z = (_number(component) for component in value)
    return None if x is None or y is None or z is None else (x, y, z)


def _index(value: Any) -> int | None:
    """A non-negative Python ``int``; ``bool`` is not one."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _declaration(value: Any) -> tuple[bool, dict[str, Any] | None]:
    """``(valid, echo)`` of an optional model or measurement declaration."""
    if value is None:
        return True, None
    if not isinstance(value, dict) or not value:
        return False, None
    return True, dict(value)


def parse_formed_lead(record: Any, index: int) -> FormedLead | _Refused:
    """Resolve one record; every refusal names the record and what is wrong with it."""
    if not isinstance(record, dict):
        return _Refused(
            f"formed_leads[{index}]", "malformed_record", "the entry is not a JSON object"
        )
    name = record.get("label")
    label = name if isinstance(name, str) and name.strip() else f"formed_leads[{index}]"

    def refuse(reason: str, detail: str) -> _Refused:
        return _Refused(label, reason, detail)

    face = record.get("face")
    if face not in SIDES:
        return refuse("malformed_record", f"face is {face!r}, expected 'B' or 'F'")
    net = record.get("net")
    if not isinstance(net, str) or not net:
        return refuse("malformed_record", "net must be a non-empty net name")
    raw_points = record.get("centerline_mm")
    if not isinstance(raw_points, list) or len(raw_points) < 2:
        return refuse("malformed_record", "centerline_mm must list at least two [x, y, z] points")
    centerline = []
    for position, value in enumerate(raw_points):
        point = _point3(value)
        if point is None:
            return refuse(
                "malformed_record",
                f"centerline_mm[{position}] is not a triple of finite numbers",
            )
        centerline.append(point)

    prepared = record.get("prepared_mm")
    if not isinstance(prepared, dict):
        return refuse(
            "prepared_missing", "prepared_mm must supply diameter_mm and tolerance_mm, in mm"
        )
    diameter = _number(prepared.get("diameter_mm"))
    tolerance = _number(prepared.get("tolerance_mm"))
    if diameter is None or tolerance is None:
        missing = ", ".join(key for key in ("diameter_mm", "tolerance_mm") if key not in prepared)
        return refuse("prepared_missing", f"prepared_mm is missing {missing or 'finite mm values'}")
    if diameter <= 0.0 or tolerance < 0.0:
        return refuse(
            "prepared_invalid",
            "prepared_mm.diameter_mm must be positive and prepared_mm.tolerance_mm not negative",
        )

    raw_bore = record.get("bore")
    if not isinstance(raw_bore, dict):
        return refuse(
            "bore_missing", "bore must supply x, y, finished_diameter_mm and depth_mm, in mm"
        )
    centre = _point(raw_bore)
    finished = _number(raw_bore.get("finished_diameter_mm"))
    depth = _number(raw_bore.get("depth_mm"))
    if centre is None or finished is None or depth is None:
        missing = ", ".join(
            key
            for key, value in (
                ("x, y", centre),
                ("finished_diameter_mm", finished),
                ("depth_mm", depth),
            )
            if value is None
        )
        return refuse("bore_missing", f"bore is missing {missing}")
    if finished <= 0.0 or depth <= 0.0:
        return refuse(
            "bore_invalid", "bore.finished_diameter_mm and bore.depth_mm must be positive"
        )

    envelope = record.get("envelope_mm")
    height = _number(envelope.get("height_mm")) if isinstance(envelope, dict) else None
    if height is None:
        return refuse("envelope_missing", "envelope_mm.height_mm is missing")
    if height <= 0.0:
        return refuse("envelope_invalid", "envelope_mm.height_mm must be positive")

    radius = _number(record.get("min_bend_radius_mm"))
    if radius is None:
        return refuse("bend_radius_missing", "min_bend_radius_mm is missing")
    if radius <= 0.0:
        return refuse("bend_radius_invalid", "min_bend_radius_mm must be positive")

    span = record.get("contact_span")
    start = _index(span.get("from_index")) if isinstance(span, dict) else None
    end = _index(span.get("to_index")) if isinstance(span, dict) else None
    if start is None or end is None or not start < end or end >= len(centerline):
        return refuse(
            "malformed_record",
            "contact_span must name two centerline_mm indices {from_index, to_index} with "
            "from_index below to_index and both within the centerline",
        )
    bond = record.get("bond", "closed")
    if bond not in BONDS:
        return refuse("malformed_record", f"bond is {bond!r}, expected 'closed' or 'open'")

    raw_protrusions = record.get("protrusions")
    protrusions: list[Protrusion] | None = None
    if raw_protrusions is not None:
        if not isinstance(raw_protrusions, list):
            return refuse("protrusions_invalid", "protrusions must be a list of objects")
        protrusions = []
        for position, raw in enumerate(raw_protrusions):
            where = f"protrusions[{position}]"
            if not isinstance(raw, dict):
                return refuse("protrusions_invalid", f"{where} is not a JSON object")
            body = raw.get("label")
            at = _point(raw)
            tall = _number(raw.get("height_mm"))
            wide = _number(raw.get("diameter_mm"))
            on = raw.get("net")
            if (
                not isinstance(body, str)
                or not body
                or at is None
                or tall is None
                or wide is None
                or wide <= 0.0
                or (on is not None and not isinstance(on, str))
            ):
                return refuse(
                    "protrusions_invalid",
                    f"{where} needs a label, finite x, y and height_mm, a positive "
                    "diameter_mm and an optional net name",
                )
            protrusions.append(Protrusion(body, at[0], at[1], tall, wide, on))

    raw_current = record.get("current")
    current: dict[str, float] | None = None
    if raw_current is not None:
        if not isinstance(raw_current, dict):
            return refuse("current_invalid", "current must be an object of amperes")
        rms = _number(raw_current.get("rms_load_a"))
        foil = _number(raw_current.get("foil_screen_a"))
        if rms is None or foil is None or rms < 0.0 or foil < 0.0:
            return refuse(
                "current_invalid",
                "current must supply finite, non-negative rms_load_a and foil_screen_a",
            )
        current = {"rms_load_a": rms, "foil_screen_a": foil}
    valid, contact_resistance = _declaration(record.get("contact_resistance"))
    if not valid:
        return refuse(
            "malformed_record",
            "contact_resistance must be an object describing the model or measurement",
        )
    valid, terminations = _declaration(record.get("terminations"))
    if not valid:
        return refuse(
            "malformed_record",
            "terminations must be an object describing the conductor terminations",
        )

    raw_allowances = record.get("allowances_mm")
    if not isinstance(raw_allowances, dict):
        return refuse(
            "allowance_missing", "allowances_mm must supply " + ", ".join(ALLOWANCES) + ", in mm"
        )
    allowances: dict[str, float] = {}
    for name in ALLOWANCES:
        if name not in raw_allowances:
            return refuse("allowance_missing", f"allowances_mm.{name} is missing")
        value = _number(raw_allowances[name])
        if value is None or value < 0.0:
            return refuse(
                "allowance_invalid",
                f"allowances_mm.{name} must be a finite mm value, not negative",
            )
        allowances[name] = value
    films = record.get("films") or {}
    if not isinstance(films, dict) or not all(
        isinstance(key, str) and key and isinstance(path, str) and path
        for key, path in films.items()
    ):
        return refuse("malformed_record", "films must map a film name to a Gerber archive path")
    return FormedLead(
        label,
        face,
        net,
        centerline,
        diameter,
        tolerance,
        Bore(centre[0], centre[1], finished, depth),
        height,
        radius,
        (start, end),
        bond,
        protrusions,
        current,
        contact_resistance,
        terminations,
        allowances,
        dict(films),
    )


# --------------------------------------------------------------------------- centreline geometry


def _clip_z(
    points: list[tuple[float, float, float]], z_lo: float, z_hi: float
) -> list[list[tuple[float, float, float]]]:
    """Pieces of the 3D polyline whose ``z`` lies within ``[z_lo, z_hi]``, cut where it leaves."""
    pieces: list[list[tuple[float, float, float]]] = []
    run: list[tuple[float, float, float]] = []
    for p, q in zip(points, points[1:], strict=False):
        t0, t1 = 0.0, 1.0
        dz = q[2] - p[2]
        if dz == 0.0:
            if not z_lo <= p[2] <= z_hi:
                if run:
                    pieces.append(run)
                    run = []
                continue
        else:
            ta, tb = (z_lo - p[2]) / dz, (z_hi - p[2]) / dz
            ta, tb = min(ta, tb), max(ta, tb)
            t0, t1 = max(t0, ta), min(t1, tb)
            if t0 > t1:
                if run:
                    pieces.append(run)
                    run = []
                continue
        a = (p[0] + t0 * (q[0] - p[0]), p[1] + t0 * (q[1] - p[1]), p[2] + t0 * (q[2] - p[2]))
        b = (p[0] + t1 * (q[0] - p[0]), p[1] + t1 * (q[1] - p[1]), p[2] + t1 * (q[2] - p[2]))
        if run and math.dist(run[-1], a) > 1e-9:
            pieces.append(run)
            run = []
        if not run:
            run.append(a)
        run.append(b)
    if run:
        pieces.append(run)
    return pieces


def _length(pieces: Iterable[list[tuple[float, float, float]]]) -> float:
    """The 3D length of the pieces."""
    return sum(math.dist(p, q) for piece in pieces for p, q in zip(piece, piece[1:], strict=False))


def _plan(
    pieces: Iterable[list[tuple[float, float, float]]],
    offset: float,
    origin: list[float],
) -> Any:
    """The pieces' plan projection in the plot frame, grown by ``offset`` when positive.

    A piece that stands upright (the through-bore portion) projects to a
    point, which is kept as one: a zero-length line would union away.
    """
    shapes: list[Any] = []
    for piece in pieces:
        plan = [(x - origin[0], y - origin[1]) for x, y, _ in piece]
        if len(plan) >= 2 and any(math.dist(plan[0], other) > 0.0 for other in plan[1:]):
            shapes.append(LineString(plan))
        else:
            shapes.append(Point(plan[0]))
    geometry = unary_union(shapes) if shapes else Polygon()
    return geometry.buffer(offset) if offset > 0.0 else geometry


def _plan_lines(
    pieces: Iterable[list[tuple[float, float, float]]], origin: list[float]
) -> list[Any]:
    return [
        LineString([(x - origin[0], y - origin[1]) for x, y, _ in piece])
        for piece in pieces
        if len(piece) >= 2
    ]


def _bend_radius(p0: Any, p1: Any, p2: Any) -> float:
    """The radius of the circle through three points; ``inf`` when they are collinear."""
    a, b, c = math.dist(p1, p2), math.dist(p0, p2), math.dist(p0, p1)
    u = [p1[k] - p0[k] for k in range(3)]
    v = [p2[k] - p0[k] for k in range(3)]
    cross = math.sqrt(
        (u[1] * v[2] - u[2] * v[1]) ** 2
        + (u[2] * v[0] - u[0] * v[2]) ** 2
        + (u[0] * v[1] - u[1] * v[0]) ** 2
    )
    return math.inf if cross <= 1e-12 else a * b * c / (2.0 * cross)


def _z_at(points: list[tuple[float, float, float]], x: float, y: float) -> float | None:
    """The centreline's ``z`` where its plan projection comes nearest to ``(x, y)``."""
    best, height = math.inf, None
    for p, q in zip(points, points[1:], strict=False):
        dx, dy = q[0] - p[0], q[1] - p[1]
        denominator = dx * dx + dy * dy
        t = (
            0.0
            if denominator == 0.0
            else min(1.0, max(0.0, ((x - p[0]) * dx + (y - p[1]) * dy) / denominator))
        )
        distance = math.hypot(x - (p[0] + t * dx), y - (p[1] + t * dy))
        if distance < best:
            best, height = distance, p[2] + t * (q[2] - p[2])
    return height


# --------------------------------------------------------------------------- measurements


@dataclass
class LeadMeasurement:
    """One formed lead: its bore, lap, depth, bend, protrusions, current, footprint and films."""

    label: str
    face: str | None
    net: str | None
    status: str
    reason: str | None
    detail: str | None
    centerline_mm: list[list[float]] | None = None
    prepared_mm: dict[str, Any] = field(default_factory=dict)
    allowances_mm: dict[str, Any] = field(default_factory=dict)
    bond: str | None = None
    bore: dict[str, Any] | None = None
    lap: dict[str, Any] | None = None
    depth: dict[str, Any] | None = None
    bend_radius: dict[str, Any] | None = None
    protrusions: dict[str, Any] | None = None
    current: dict[str, Any] | None = None
    footprint: dict[str, Any] | None = None
    films: dict[str, dict[str, Any]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        films = {}
        for name, result in self.films.items():
            films[name] = {
                "faces": [measured.to_dict() for measured in result["faces"]],
                "board_edge": result["board_edge"],
            }
        return {
            "label": self.label,
            "face": self.face,
            "net": self.net,
            "status": self.status,
            "reason": self.reason,
            "detail": self.detail,
            "centerline_mm": self.centerline_mm,
            "prepared_mm": self.prepared_mm,
            "allowances_mm": self.allowances_mm,
            "bond": self.bond,
            "bore": self.bore,
            "lap": self.lap,
            "depth": self.depth,
            "bend_radius": self.bend_radius,
            "protrusions": self.protrusions,
            "current": self.current,
            "footprint": self.footprint,
            "films": films,
        }


#: The blocks of a measured lead that carry a status, in the order the lead is named by.
_BLOCKS = ("bore", "lap", "depth", "bend_radius", "protrusions", "current")


def _statuses(lead: LeadMeasurement) -> Iterable[str]:
    yield lead.status
    for block in _BLOCKS:
        measured = getattr(lead, block)
        if measured is not None:
            yield measured["status"]
    for result in lead.films.values():
        for measured in result["faces"]:
            yield measured.status
        yield result["board_edge"]["status"]


def _measure_bore(
    lead: FormedLead, film: _Film, drill: _Drill, origin: list[float]
) -> dict[str, Any]:
    """Place the bore as a flat link's eye, then measure the declared fit against it."""
    bore = lead.bore
    prepared_max = lead.prepared_diameter + lead.prepared_tolerance
    record: dict[str, Any] = {
        "status": "complete",
        "reason": None,
        "detail": None,
        "sheet": [bore.x, bore.y],
        "net": lead.net,
        "drill": None,
        "solder_opening": None,
        "finished_diameter_mm": bore.finished_diameter,
        "depth_mm": bore.depth,
        "prepared_max_mm": prepared_max,
        "fit_margin_mm": round(bore.finished_diameter - prepared_max, 6),
        "drill_margin_mm": None,
        "in_bore_length_mm": None,
        "max_offset_mm": None,
        "bore_fit_margin_mm": None,
        "passes_through": None,
    }
    eye = _measure_eye(0, Eye(bore.x, bore.y, lead.net), lead.face, film, drill, origin)
    record["drill"], record["solder_opening"] = eye.drill, eye.solder_opening

    def fail(reason: str, detail: str) -> dict[str, Any]:
        record["status"], record["reason"], record["detail"] = "incomplete", reason, detail
        return record

    if eye.status != "complete":
        detail = (eye.detail or "").replace("eye 1 at", "the bore at").replace("eye 1", "the bore")
        reason = eye.reason or ""
        return fail(_BORE_REASONS.get(reason, reason), detail)
    drilled = record["drill"]["diameter_mm"]
    record["drill_margin_mm"] = round(drilled - bore.finished_diameter, 6)
    if drilled < bore.finished_diameter:
        return fail(
            "bore_exceeds_drill",
            f"the declared finished bore, {bore.finished_diameter:.3f} mm, exceeds the "
            f"{drilled:.3f} mm drill that stands on it",
        )
    inside = _clip_z(lead.centerline, -bore.depth, 0.0)
    if not inside:
        return fail(
            "lead_not_in_bore",
            f"no part of the centerline lies between the installed face and the bore's "
            f"{bore.depth:.3f} mm usable depth: the lead does not enter the bore",
        )
    record["in_bore_length_mm"] = round(_length(inside), 6)
    offset = max(math.hypot(x - bore.x, y - bore.y) for piece in inside for x, y, _ in piece)
    record["max_offset_mm"] = round(offset, 6)
    record["bore_fit_margin_mm"] = round(
        bore.finished_diameter / 2.0 - lead.prepared_diameter / 2.0 - offset, 6
    )
    through = any(z <= -bore.depth + lead.allowances["placement"] for _, _, z in lead.centerline)
    record["passes_through"] = through
    plating = {True: "plated", False: "non-plated"}.get(
        record["drill"]["plated"], "plating unknown"
    )
    fit = record["fit_margin_mm"]
    record["detail"] = (
        f"the bore is a {plating} {drilled:.3f} mm drill, finished {bore.finished_diameter:.3f} mm "
        f"and {bore.depth:.3f} mm deep; the prepared bundle is {lead.prepared_diameter:.3f} mm "
        f"+{lead.prepared_tolerance:.3f} mm, "
        + (
            f"{fit:.3f} mm of fit on the diameter"
            if fit >= 0.0
            else f"{-fit:.3f} mm beyond the finished bore"
        )
        + f"; {record['in_bore_length_mm']:.3f} mm of lead lies in the bore, "
        + ("through to the far face" if through else "not through to the far face")
    )
    return record


def _measure_lap(
    lead: FormedLead, face: _Face, origin: list[float], unplaced: dict[str, Any] | None
) -> dict[str, Any]:
    """The length of the contact span seated on exposed copper of the common net."""
    start, end = lead.span
    span = lead.centerline[start : end + 1]
    radius = lead.prepared_diameter / 2.0
    seating = radius + lead.allowances["placement"]
    record: dict[str, Any] = {
        "status": "complete",
        "reason": None,
        "detail": None,
        "span": {
            "from_index": start,
            "to_index": end,
            "start_mm": list(span[0]),
            "end_mm": list(span[-1]),
        },
        "intended_length_mm": round(_length([span]), 6),
        "seating_height_mm": round(seating, 6),
        "seated_length_mm": None,
        "wettable_length_mm": None,
        "footprint_area_mm2": None,
        "wettable_area_mm2": None,
        "members": face.members(),
    }

    def fail(reason: str, detail: str) -> dict[str, Any]:
        record["status"], record["reason"], record["detail"] = "incomplete", reason, detail
        return record

    if unplaced is not None:
        return fail(unplaced["reason"], unplaced["detail"])
    problem = face.problem()
    if problem:
        return fail("missing_artwork", problem)
    seated = _clip_z(span, -math.inf, seating)
    seated_length = _length(seated)
    record["seated_length_mm"] = round(seated_length, 6)
    footprint = _plan(seated, radius, origin)
    record["footprint_area_mm2"] = round(footprint.area, 6)
    if lead.net not in face.by_net:
        return fail(
            "missing_net_attribute",
            f"no plotted copper on {face.copper.layer} carries X2 net {lead.net!r}, so the lap "
            "has no copper of the common net to wet",
        )
    exposed = [
        geometry
        for geometry in (face.exposed(feature) for feature in face.by_net[lead.net])
        if geometry is not None
    ]
    wettable_copper = unary_union(exposed) if exposed else Polygon()
    wettable_length = sum(
        line.intersection(wettable_copper).length for line in _plan_lines(seated, origin)
    )
    wettable_area = footprint.intersection(wettable_copper).area
    record["wettable_length_mm"] = round(wettable_length, 6)
    record["wettable_area_mm2"] = round(wettable_area, 6)
    intended = record["intended_length_mm"]
    rise = max(z for _, _, z in span)
    if not seated:
        record["detail"] = (
            f"the span stands {rise - radius:.3f} mm above the prepared bundle's seating height "
            f"of {radius:.3f} mm: no part of it is seated on {face.copper.layer}"
        )
    elif wettable_length <= 0.0:
        record["detail"] = (
            f"{seated_length:.3f} mm of the span is seated on {face.copper.layer}, but "
            f"{face.mask.layer} leaves the {lead.net!r} copper under it covered: nothing is wettable"
        )
    else:
        record["detail"] = (
            f"{wettable_length:.3f} of {intended:.3f} mm intended lies seated on exposed "
            f"{lead.net!r} copper on {face.copper.layer} ({face.mask.layer} opening); "
            f"{wettable_area:.3f} mm² of the {footprint.area:.3f} mm² footprint is wettable"
        )
    return record


def _measure_depth(lead: FormedLead) -> dict[str, Any]:
    """The lead's rise above the installed face against the declared envelope height."""
    radius = lead.prepared_diameter / 2.0
    index, top = max(enumerate(lead.centerline), key=lambda pair: pair[1][2])
    rise = top[2] + radius
    available = lead.envelope_height - rise
    return {
        "status": "complete",
        "reason": None,
        "detail": (
            f"the lead rises {rise:.3f} mm above the installed face at vertex {index + 1} "
            f"({top[0]:.3f}, {top[1]:.3f}, {top[2]:.3f}) mm; the envelope allows "
            f"{lead.envelope_height:.3f} mm, "
            + (
                f"{available:.3f} mm remain"
                if available >= 0.0
                else f"{-available:.3f} mm beyond it"
            )
        ),
        "envelope_height_mm": lead.envelope_height,
        "prepared_radius_mm": radius,
        "rise_mm": round(rise, 6),
        "available_mm": round(available, 6),
        "within_envelope": available >= 0.0,
        "witness": {"vertex": index + 1, "point_mm": list(top)},
    }


def _measure_bend(lead: FormedLead) -> dict[str, Any]:
    """The tightest bend of the centreline against the declared minimum radius."""
    points = lead.centerline
    record: dict[str, Any] = {
        "status": "complete",
        "reason": None,
        "detail": None,
        "declared_min_mm": lead.min_bend_radius,
        "measured_min_mm": None,
        "shortfall_mm": None,
        "below_declared": None,
        "witness": None,
    }
    bends = [
        (index, _bend_radius(points[index - 1], points[index], points[index + 1]))
        for index in range(1, len(points) - 1)
    ]
    if not bends:
        record["detail"] = "the centerline has no interior vertex: there is no bend to measure"
        record["shortfall_mm"], record["below_declared"] = 0.0, False
        return record
    index, radius = min(bends, key=lambda pair: pair[1])
    straight = math.isinf(radius)
    shortfall = 0.0 if straight else max(0.0, lead.min_bend_radius - radius)
    record["measured_min_mm"] = None if straight else round(radius, 6)
    record["shortfall_mm"] = round(shortfall, 6)
    record["below_declared"] = shortfall > 0.0
    record["witness"] = {"vertex": index + 1, "point_mm": list(points[index])}
    where = points[index]
    record["detail"] = (
        f"the tightest bend is {'straight' if straight else f'{radius:.3f} mm'} at vertex "
        f"{index + 1} ({where[0]:.3f}, {where[1]:.3f}, {where[2]:.3f}) mm; the declared minimum "
        f"is {lead.min_bend_radius:.3f} mm"
        + (f", {shortfall:.3f} mm short of it" if shortfall > 0.0 else "")
    )
    return record


def _measure_protrusions(lead: FormedLead, hull: Any, origin: list[float]) -> dict[str, Any]:
    """Each declared protrusion's plan distance, overlap and height against the lead's footprint."""
    if lead.protrusions is None:
        return {
            "status": "incomplete",
            "reason": "protrusions_undeclared",
            "detail": (
                "protrusions is absent: the position and height of the counter-conductor and "
                "other protrusions are not declared, so no joint clearance is measured"
            ),
            "items": [],
            "nearest": None,
        }
    radius = lead.prepared_diameter / 2.0
    items: list[dict[str, Any]] = []
    for protrusion in lead.protrusions:
        disc = Point(protrusion.x - origin[0], protrusion.y - origin[1]).buffer(
            protrusion.diameter / 2.0
        )
        distance = hull.distance(disc)
        if distance <= _UNCERTAINTY_MM:
            distance = 0.0
        overlap = hull.intersection(disc).area if distance == 0.0 else 0.0
        z = _z_at(lead.centerline, protrusion.x, protrusion.y)
        items.append(
            {
                "label": protrusion.label,
                "net": protrusion.net,
                "same_net": protrusion.net == lead.net,
                "sheet_mm": [protrusion.x, protrusion.y],
                "height_mm": protrusion.height,
                "diameter_mm": protrusion.diameter,
                "distance_mm": round(distance, 6),
                "overlap_mm2": round(overlap, 6),
                "lead_z_mm": None if z is None else round(z, 6),
                "body_overlap": bool(
                    overlap > 0.0 and z is not None and protrusion.height > z - radius
                ),
            }
        )
    nearest = min(items, key=lambda item: item["distance_mm"]) if items else None
    if nearest is None:
        detail = "no protrusion is declared near the lead"
    else:
        who = _net_name(nearest["net"]) if nearest["net"] is not None else "no net declared"
        detail = (
            f"the nearest declared protrusion is {nearest['label']} ({who}), "
            f"{nearest['distance_mm']:.3f} mm from the lead's footprint, "
            f"{nearest['height_mm']:.3f} mm high"
        )
        if not nearest["same_net"]:
            detail += "; it is foreign to the lead's net"
    return {
        "status": "complete",
        "reason": None,
        "detail": detail,
        "items": items,
        "nearest": nearest,
    }


def _measure_current(lead: FormedLead) -> dict[str, Any]:
    """The declared unreinforced result beside the bond, with no sharing figure derived."""
    if lead.current is None:
        return {
            "status": "incomplete",
            "reason": "current_undeclared",
            "detail": (
                "current is absent: the unreinforced current result and the load are not "
                "declared, so no lead share is reported"
            ),
            "bond": lead.bond,
            "declared": None,
            "contact_resistance": lead.contact_resistance,
            "terminations": lead.terminations,
            "sharing": None,
        }
    rms, foil = lead.current["rms_load_a"], lead.current["foil_screen_a"]
    share = None if lead.bond == "open" else round(rms - foil, 6)
    sharing: dict[str, Any]
    if lead.bond == "open":
        sharing = {
            "status": "not_established",
            "reason": "bond_declared_open",
            "detail": (
                "the bond is declared open: the lead carries no current and the unreinforced "
                "result stands alone"
            ),
        }
        detail = (
            f"the declared load is {rms:.3f} A RMS and the unreinforced foil screen "
            f"{foil:.3f} A; with the bond open the lead carries none of the difference"
        )
    elif lead.contact_resistance is not None and lead.terminations is not None:
        sharing = {
            "status": "declared",
            "reason": None,
            "detail": (
                "a contact-resistance and termination model or measurement is declared; this "
                "report applies none and derives no sharing figure"
            ),
        }
        detail = (
            f"the declared load is {rms:.3f} A RMS and the unreinforced foil screen "
            f"{foil:.3f} A; by those figures the lead must carry {share:.3f} A, and a contact "
            "model is declared but not evaluated"
        )
    else:
        sharing = {
            "status": "not_established",
            "reason": "no_contact_model",
            "detail": (
                "current sharing needs a measured or explicitly modelled contact resistance and "
                "conductor terminations; the record declares neither"
            ),
        }
        detail = (
            f"the declared load is {rms:.3f} A RMS and the unreinforced foil screen "
            f"{foil:.3f} A; by those figures the lead must carry {share:.3f} A, and no contact "
            "model or measurement is declared"
        )
    return {
        "status": "complete",
        "reason": None,
        "detail": detail,
        "bond": lead.bond,
        "declared": {
            "rms_load_a": rms,
            "foil_screen_a": foil,
            "lead_minimum_a": share,
        },
        "contact_resistance": lead.contact_resistance,
        "terminations": lead.terminations,
        "sharing": sharing,
    }


def _measure_lead(
    lead: FormedLead | _Refused, films: dict[str, _Film], drill: _Drill, origin: list[float]
) -> LeadMeasurement:
    if isinstance(lead, _Refused):
        return LeadMeasurement(lead.label, None, None, "incomplete", lead.reason, lead.detail)
    radius = lead.prepared_diameter / 2.0
    placement = lead.allowances["placement"]
    offset = radius + lead.allowances["solder"] + placement
    installed = _clip_z(lead.centerline, -placement, math.inf) or [lead.centerline]
    far = _clip_z(lead.centerline, -math.inf, 0.0)
    installed_hull = _plan(installed, offset, origin)
    far_hull = _plan(far, offset, origin) if far else None
    nominal = films[NOMINAL]
    bore = _measure_bore(lead, nominal, drill, origin)
    unplaced = None if bore["status"] == "complete" or bore["reason"] in _PROVEN_BORE else bore
    lap = _measure_lap(lead, nominal.faces[lead.face], origin, unplaced)
    order = (lead.face, "F" if lead.face == "B" else "B")
    allowance = lead.allowances["board_edge"]
    results: dict[str, dict[str, Any]] = {}
    for name, film in films.items():
        if unplaced is None:
            faces = [
                _face_measurement(
                    film.faces[lead.face], True, (lead.net,), installed_hull, origin, lead.label
                )
            ]
            projected = far_hull if far_hull is not None else installed_hull
            other = _face_measurement(
                film.faces[order[1]], False, (lead.net,), projected, origin, lead.label
            )
            if far_hull is None:
                other.detail = other.detail or _PROJECTED_DETAIL
            faces.append(other)
            edge = _edge_measurement(film.edge, installed_hull, origin, allowance)
        else:
            faces = [
                _unmeasured_face(
                    film.faces[side],
                    side == lead.face,
                    unplaced["reason"],
                    unplaced["detail"],
                    lead.label,
                )
                for side in order
            ]
            edge = _unmeasured_edge(film.edge, unplaced["reason"], unplaced["detail"], allowance)
        results[name] = {"faces": faces, "board_edge": edge}
    minx, miny, maxx, maxy = installed_hull.bounds
    footprint: dict[str, Any] = {
        "offset_mm": round(offset, 6),
        "prepared_radius_mm": radius,
        "installed_bounds_mm": [
            round(minx + origin[0], 6),
            round(miny + origin[1], 6),
            round(maxx + origin[0], 6),
            round(maxy + origin[1], 6),
        ],
        "installed_area_mm2": round(installed_hull.area, 6),
        "other_face": "portion" if far_hull is not None else "projected",
    }
    if far_hull is not None:
        footprint["other_bounds_mm"] = [
            round(value + shift, 6)
            for value, shift in zip(
                far_hull.bounds, (origin[0], origin[1], origin[0], origin[1]), strict=True
            )
        ]
    measurement = LeadMeasurement(
        lead.label,
        lead.face,
        lead.net,
        "complete",
        None,
        None,
        [[x, y, z] for x, y, z in lead.centerline],
        {
            "diameter_mm": lead.prepared_diameter,
            "tolerance_mm": lead.prepared_tolerance,
            "max_mm": round(lead.prepared_diameter + lead.prepared_tolerance, 6),
            "radius_mm": radius,
        },
        dict(lead.allowances),
        lead.bond,
        bore,
        lap,
        _measure_depth(lead),
        _measure_bend(lead),
        _measure_protrusions(lead, installed_hull, origin),
        _measure_current(lead),
        footprint,
        results,
    )
    # The first incomplete block names the lead: its bore, then its lap, depth,
    # bend, protrusions and current, then its faces and edges.
    blocks = [getattr(measurement, block) for block in _BLOCKS]
    unmeasured = [block for block in blocks if block is not None and block["status"] != "complete"]
    if unmeasured:
        measurement.status, measurement.reason, measurement.detail = (
            "incomplete",
            unmeasured[0]["reason"],
            unmeasured[0]["detail"],
        )
    else:
        faces = [f for r in results.values() for f in r["faces"] if f.status != "complete"]
        edges = [
            r["board_edge"] for r in results.values() if r["board_edge"]["status"] != "complete"
        ]
        if faces:
            measurement.status, measurement.reason, measurement.detail = (
                "incomplete",
                faces[0].reason,
                faces[0].detail,
            )
        elif edges:
            measurement.status, measurement.reason, measurement.detail = (
                "incomplete",
                edges[0]["reason"],
                edges[0]["detail"],
            )
    return measurement


# --------------------------------------------------------------------------- report


@dataclass
class FormedLeadClearanceReport:
    """The nominal measurements of the films against the board's formed-lead declaration."""

    coverage: str
    films: dict[str, dict[str, Any]]
    drill: dict[str, Any]
    sidecar: dict[str, Any]
    leads: list[LeadMeasurement]
    plot_origin_mm: list[float]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": SCHEMA,
            "scope": SCOPE,
            "coverage": self.coverage,
            "verdict": None,
            "statement": STATEMENT,
            "coordinate_frame": _COORDINATE_FRAME,
            "plot_origin_mm": self.plot_origin_mm,
            "sidecar": self.sidecar,
            "films": self.films,
            "drill": self.drill,
            "leads": [lead.to_dict() for lead in self.leads],
        }

    def preflight_result(self) -> PreflightResult:
        """The report as one entry of the package's preflight report.

        The status says only whether every lead could be measured; a
        declaration with no lead is ``OK``, there was nothing to measure. It
        never judges a distance, a fit or a rise, so it never becomes an export
        failure.
        """
        status: Literal["OK", "WARN"] = "OK" if self.coverage in ("complete", "not_run") else "WARN"
        complete = sum(1 for lead in self.leads if lead.status == "complete")
        if self.sidecar["status"] == "unreadable":
            message = "Formed-lead clearance: the sidecar could not be read (nominal, no verdict)"
        elif self.coverage == "not_run":
            message = (
                "Formed-lead clearance: no formed leads declared, nothing to measure "
                "(nominal, no verdict)"
            )
        elif status == "OK":
            message = (
                f"Formed-lead clearance: {complete} lead(s) measured on the shipped films "
                "(nominal, no verdict)"
            )
        else:
            message = (
                f"Formed-lead clearance: {complete} of {len(self.leads)} lead(s) complete on "
                "the shipped films (nominal, no verdict)"
            )
        details = "; ".join(describe_lead(lead.to_dict()) for lead in self.leads)
        return PreflightResult(
            name=CHECK_NAME,
            status=status,
            message=message,
            details=details or self.sidecar["detail"] or "",
            data=self.to_dict(),
        )


def describe_lead(lead: dict[str, Any]) -> str:
    """One line per lead: its bore, lap, depth, bend, protrusions and bond, then the films."""
    if lead["status"] == "incomplete" and lead["bore"] is None:
        return f"{lead['label']}: incomplete ({lead['reason']}); {lead['detail']}"
    parts = []
    bore = lead["bore"]
    if bore["status"] != "complete":
        parts.append(f"bore: incomplete ({bore['reason']})")
    else:
        fit = bore["fit_margin_mm"]
        parts.append(
            f"bore: {bore['drill']['diameter_mm']:.3f} mm drill, finished "
            f"{bore['finished_diameter_mm']:.3f} mm, prepared {bore['prepared_max_mm']:.3f} mm "
            + (f"max, {fit:.3f} mm of fit" if fit >= 0.0 else f"max, {-fit:.3f} mm too wide")
        )
    lap = lead["lap"]
    if lap["status"] != "complete":
        parts.append(f"lap: incomplete ({lap['reason']})")
    else:
        parts.append(
            f"lap: {lap['wettable_length_mm']:.3f} of {lap['intended_length_mm']:.3f} mm "
            f"intended wettable on {lead['net']!r}"
        )
    depth = lead["depth"]
    if depth["within_envelope"]:
        parts.append(
            f"depth: rises {depth['rise_mm']:.3f} mm in a {depth['envelope_height_mm']:.3f} mm "
            f"envelope, {depth['available_mm']:.3f} mm left"
        )
    else:
        parts.append(
            f"depth: rises {depth['rise_mm']:.3f} mm, {-depth['available_mm']:.3f} mm beyond a "
            f"{depth['envelope_height_mm']:.3f} mm envelope"
        )
    bend = lead["bend_radius"]
    measured = bend["measured_min_mm"]
    parts.append(
        "bend: "
        + ("straight" if measured is None else f"{measured:.3f} mm tightest")
        + f" against a {bend['declared_min_mm']:.3f} mm minimum"
        + (f", {bend['shortfall_mm']:.3f} mm short" if bend["below_declared"] else "")
    )
    protrusions = lead["protrusions"]
    if protrusions["status"] != "complete":
        parts.append(f"protrusions: incomplete ({protrusions['reason']})")
    elif protrusions["nearest"] is None:
        parts.append("protrusions: none declared")
    else:
        nearest = protrusions["nearest"]
        parts.append(
            f"protrusions: nearest {nearest['label']} {nearest['distance_mm']:.3f} mm away, "
            f"{nearest['height_mm']:.3f} mm high"
        )
    current = lead["current"]
    if current["status"] != "complete":
        parts.append(f"current: incomplete ({current['reason']})")
    else:
        declared = current["declared"]
        share = declared["lead_minimum_a"]
        parts.append(
            f"current: load {declared['rms_load_a']:.3f} A RMS, foil screen "
            f"{declared['foil_screen_a']:.3f} A, bond {current['bond']}"
            + (
                f", lead must carry {share:.3f} A by those figures"
                if share is not None
                else ", lead carries none"
            )
            + "; no sharing figure derived"
        )
    for film, result in lead["films"].items():
        for face in result["faces"]:
            side = "installed"
            if not face["installed"]:
                side = (
                    "far portion" if lead["footprint"]["other_face"] == "portion" else "projected"
                )
            where = f"{film} {face['face']} {side}"
            if face["status"] != "complete":
                parts.append(f"{where}: incomplete ({face['reason']})")
            else:
                parts.append(
                    f"{where}: {_describe_minimum(face['all_copper'])}; "
                    f"{_describe_minimum(face['exposed'])}"
                )
        edge = result["board_edge"]
        if edge["status"] == "complete":
            parts.append(
                f"{film} edge: {edge['distance_mm']:.3f} mm to the finished edge "
                f"(allowance {edge['allowance_mm']:g} mm)"
            )
        else:
            parts.append(f"{film} edge: incomplete ({edge['reason']})")
    return f"{lead['label']} on {lead['face']} ({lead['net']}): " + "; ".join(parts)


def summary_lines(report: dict[str, Any]) -> list[str]:
    """A ``to_dict()`` report as README lines: the films, one line per lead, the statement."""
    films = ", ".join(
        f"{name} ({film['archive']['member']})" for name, film in report["films"].items()
    )
    lines = [f"  Films: {films}"]
    if report["sidecar"]["status"] == "unreadable":
        lines.append(f"  Formed-lead sidecar unreadable: {report['sidecar']['detail']}")
    lines.extend(f"  {describe_lead(lead)}" for lead in report["leads"])
    lines.append(f"  {STATEMENT}")
    return lines


# --------------------------------------------------------------------------- entry point


def _origin(plot_origin_mm: tuple[float, float]) -> list[float]:
    origin = []
    for value in plot_origin_mm:
        value = float(value)
        if not math.isfinite(value):
            raise ValueError("plot_origin_mm must be finite")
        origin.append(value)
    return origin


def measure_formed_lead_clearance(
    gerber_archive: str | Path | None,
    leads: Any,
    *,
    plot_origin_mm: tuple[float, float] = (0.0, 0.0),
    films: Mapping[str, str | Path | None] | None = None,
    base_dir: str | Path | None = None,
) -> FormedLeadClearanceReport:
    """Measure the shipped films against the board's formed-lead declaration (Issue #11181).

    ``gerber_archive`` is the Gerber ZIP the package will ship -- the nominal
    film, whose Excellon members also place the bore -- or a directory holding
    the same members loose; ``None`` is a package with no Gerbers and every
    lead is then ``missing_artwork``. ``leads`` is the
    :class:`FormedLeadSidecar` :func:`read_formed_lead_sidecar` returned, or
    the records themselves; with none the report is ``not_run``. ``films``
    names further archives (``{"max_width": ...}``); a record's own ``films``
    are resolved against ``base_dir`` or the sidecar's directory, and a record
    naming a film already named with a different archive is refused as
    ``film_conflict``. ``plot_origin_mm`` is where the plot put its origin in
    the sidecar's sheet-absolute frame. It is corroborated, never trusted: the
    bore counts only where a plated bore of the shipped drill members, its
    net's plotted copper and a mask opening all stand on it.

    The result is nominal geometry for engineering review. No threshold is
    applied, nothing here reads or changes a path-ampacity verdict, and the
    call never raises for a defect in the artwork: every gap is an
    ``incomplete`` with its reason.
    """
    origin = _origin(plot_origin_mm)
    sidecar = leads if isinstance(leads, FormedLeadSidecar) else None
    records = list(sidecar.records if sidecar else leads or ())
    base = (
        Path(base_dir) if base_dir is not None else (sidecar.path.parent if sidecar else Path.cwd())
    )
    sidecar_record = {
        "member": sidecar.path.name if sidecar else None,
        "status": "unreadable" if sidecar and sidecar.problem else "read",
        "detail": sidecar.problem if sidecar else None,
    }
    parsed = [parse_formed_lead(record, index) for index, record in enumerate(records)]

    sources: dict[str, Path | None] = {
        NOMINAL: None if gerber_archive is None else Path(gerber_archive)
    }
    for name, path in (films or {}).items():
        sources[str(name)] = None if path is None else Path(path)
    for index, item in enumerate(parsed):
        if not isinstance(item, FormedLead):
            continue
        declared: dict[str, Path] = {}
        conflict: tuple[str, Path, Path | None] | None = None
        for name, path in item.films.items():
            if name == NOMINAL:
                continue
            target = Path(path)
            target = target if target.is_absolute() else base / path
            if name not in sources:
                declared[name] = target
            elif conflict is None and not _same_archive(target, sources[name]):
                conflict = (name, target, sources[name])
        if conflict is None:
            sources.update(declared)
            continue
        name, mine, kept = conflict
        already = (
            f"{kept} is already the {name} film"
            if kept is not None
            else f"the {name} film is already declared absent"
        )
        parsed[index] = _Refused(
            item.label,
            "film_conflict",
            f"films.{name} is declared as {mine} by {item.label}, but {already}",
        )
    loaded = {name: _load_film(name, source) for name, source in sources.items()}
    nominal_source = sources[NOMINAL]
    drill = _load_drill(nominal_source, nominal_source.stem if nominal_source else "")
    measured = [_measure_lead(item, loaded, drill, origin) for item in parsed]
    if sidecar and sidecar.problem:
        coverage = "incomplete"
    elif not measured:
        coverage = "not_run"
    elif all(status == "complete" for lead in measured for status in _statuses(lead)):
        coverage = "complete"
    else:
        coverage = "incomplete"
    drill_record = {
        "status": "missing_drill" if drill.problem else "read",
        "reason": "missing_drill" if drill.problem else None,
        "detail": drill.problem,
        "members": drill.members,
    }
    return FormedLeadClearanceReport(
        coverage,
        {name: film.record() for name, film in loaded.items()},
        drill_record,
        sidecar_record,
        measured,
        origin,
    )
