"""Nominal clearance of installed flat electrical links against the shipped films (Issue #11078).

A hand-soldered flat link -- a copper part with two eyes on existing plated
bores, laid on one face of the board -- is declared in the
``<board>.flat-links.json`` sidecar: its B.Fab flat-pattern outline, both eye
centres with the net each must land on, the face it is installed on, and the
owner's allowances. ``kct export`` measures that declaration against the
artwork the package will ship, for engineering review only.

**Which geometry.** The installed hull is the true outline grown by the
profile, registration and solder allowances together -- an offset hull, never
a radial envelope around the eye centres, which is what a round wire or an
"equivalent AWG" would give and what loses the outline.

**What is measured.** Each film (the shipped archive as ``nominal``, plus any
the record names, such as a maximum-width plot) is read the way the round-wire
measurement reads it: the X2 copper and mask members by their full names, with
a SHA-256 digest per member. On both outer faces the hull gets two
edge-to-edge minima, in mm: to any plotted copper of another net, covered or
not, and to the part of it that face's mask leaves exposed. Each minimum names
its nearest net, the pad when the X2 attributes identify one, the member and
digest it was measured against and the face. The installed face is marked; the
other is the outline projected there, for the review of the other-side trial.
The distance to the finished board edge is taken on the Edge.Cuts member's cut
path, with the owner's board-edge allowance and the margin it leaves.

**What the films prove.** An eye is complete only when a plated drill centre
of the shipped Excellon members stands on it, copper attributed to its
declared net stands on it on the installed face, and a plotted mask opening
does too (the joint can be made). The films carry no flat pattern, so the
hull's orientation about the eye axis is the record's declaration and the
report says so; a mirror that moves an eye off its bore is refused. A record
the films cannot vouch for is ``incomplete`` with a reason naming the eye, and
its faces are left unmeasured when the hull's own position is what failed.

**No verdict.** The outline earns no ampacity, thermal or electrical credit:
current sharing and the two physical joints need independent evidence, the
path-ampacity results are neither read nor changed, and no threshold is
applied. The numbers never fail an export.

Coverage is reported, never guessed
==================================

* ``missing_artwork`` -- a copper or mask member of a film is absent from the
  archive, ambiguous, unreadable, or not the layer its name claims.
* ``missing_drill`` -- the archive holds no readable Excellon member or no
  round drill hit.
* ``no_drill_at_eye`` -- no drill centre stands on the eye within the
  registration tolerance: a mirrored or shifted placement, or a wrong hole.
* ``non_plated_drill`` -- the bore the eye stands on is not plated.
* ``plating_unknown`` -- the drill member does not say whether the bore is
  plated.
* ``net_mismatch`` -- the eye stands on copper of another net than declared.
* ``missing_net_attribute`` -- no attributed copper stands on the eye and no
  plotted copper on the installed face carries the eye's X2 net.
* ``unverified_registration`` -- no attributed copper stands on the eye, though
  its net is plotted on the face: the plot origin does not match the sidecar.
* ``eye_not_open`` -- no plotted mask opening stands on the eye on the
  installed face. The hull's position is proven by then, so its faces are
  still measured.
* ``unattributed_copper`` -- copper plotted without an X2 net attribute could
  be the nearest conductor.
* ``missing_edge`` -- the Edge.Cuts member is absent or unreadable.
* ``allowance_missing`` / ``allowance_invalid`` -- the record does not supply
  all four allowances as finite, non-negative numbers.
* ``malformed_record`` -- the entry lacks a face, a closed outline or two
  eyes.
* ``film_conflict`` -- the record names a film that is already named with a
  different archive; the first declaration is kept and this record is not
  measured.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import zipfile
import zlib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from shapely.geometry import LineString, Point, Polygon  # type: ignore[import-untyped]
from shapely.ops import nearest_points, polygonize, unary_union  # type: ignore[import-untyped]

from ..validate.gerber_geometry import parse_gerber_geometry
from ..validate.rules.reinforcement_incomplete import MASK_TOLERANCE_MM
from .drill_via_match import DrillHit, parse_excellon
from .preflight import PreflightResult
from .reinforcement_clearance import (
    _FILE_FUNCTION_RE,
    _UNCERTAINTY_MM,
    ALL_COPPER,
    EXPOSED,
    SIDES,
    ClearanceMinimum,
    _describe_minimum,
    _Face,
    _Layer,
    _load_layers,
    _measure,
)

SCHEMA = "kct.flat-link-clearance.v1"
CHECK_NAME = "flat_link_clearance"
SCOPE = (
    "nominal geometry of installed flat links against the shipped films for engineering "
    "review; no clearance or ampacity verdict"
)
STATEMENT = (
    "The outline earns no ampacity, thermal or electrical credit: current sharing and the "
    "two physical joints need independent evidence, and the path-ampacity results are not "
    "read or changed."
)
SIDECAR_VERSION = 1
SIDECAR_SUFFIX = ".flat-links.json"
#: The shipped archive is the nominal film; a record may name further films.
NOMINAL = "nominal"
#: The owner's allowances, in mm, that every record supplies.
ALLOWANCES = ("profile", "registration", "solder", "board_edge")
EDGE_LAYER = "Edge.Cuts"
_EDGE_MEMBER_RE = re.compile(r"-Edge_Cuts\.[A-Za-z0-9]+$")
_EDGE_FILE_FUNCTION = "Profile"
_DRILL_SUFFIXES = (".drl", "-drl.gbr")
#: An eye stands on a drill centre, its copper and its opening within this (mm).
_EYE_TOLERANCE_MM = MASK_TOLERANCE_MM + _UNCERTAINTY_MM
_AREA_EPSILON_MM2 = 1e-9
_DECLARED_ORIENTATION = (
    "declared; the films carry no flat pattern, so the hull's orientation about the eye "
    "axis is not proven"
)


# --------------------------------------------------------------------------- records


@dataclass
class Eye:
    """One eye of a link: where it must land and the net it must land on."""

    x: float
    y: float
    net: str


@dataclass
class FlatLink:
    """One sidecar record resolved, not yet measured."""

    label: str
    face: str
    outline: list[tuple[float, float]]
    eyes: list[Eye]
    allowances: dict[str, float]
    films: dict[str, str]


@dataclass
class _Refused:
    """A record that cannot be measured at all, with why."""

    label: str
    reason: str
    detail: str


@dataclass
class FlatLinkSidecar:
    """A board's ``<board>.flat-links.json`` as read, or why it could not be."""

    path: Path
    records: list[Any]
    problem: str | None = None


def read_flat_link_sidecar(board: Path) -> FlatLinkSidecar | None:
    """The board's flat-link declaration; ``None`` when the board declares none.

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
        return FlatLinkSidecar(path, [], f"{path.name}: unreadable: {exc}")
    if not isinstance(data, dict) or data.get("version") != SIDECAR_VERSION:
        return FlatLinkSidecar(
            path, [], f"{path.name}: not a version {SIDECAR_VERSION} flat-link sidecar"
        )
    records = data.get("flat_links")
    if not isinstance(records, list):
        return FlatLinkSidecar(path, [], f"{path.name}: missing 'flat_links' list")
    return FlatLinkSidecar(path, records)


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _point(value: Any) -> tuple[float, float] | None:
    """A finite ``(x, y)`` from an ``[x, y]`` pair or an ``{"x", "y"}`` object."""
    if isinstance(value, dict):
        if "x" not in value or "y" not in value:
            return None
        value = (value["x"], value["y"])
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        return None
    x, y = _number(value[0]), _number(value[1])
    return None if x is None or y is None else (x, y)


def parse_flat_link(record: Any, index: int) -> FlatLink | _Refused:
    """Resolve one record; every refusal names the record and what is wrong with it."""
    if not isinstance(record, dict):
        label = f"flat_links[{index}]"
        return _Refused(label, "malformed_record", "the entry is not a JSON object")
    name = record.get("label")
    label = name if isinstance(name, str) and name.strip() else f"flat_links[{index}]"

    def refuse(reason: str, detail: str) -> _Refused:
        return _Refused(label, reason, detail)

    face = record.get("face")
    if face not in SIDES:
        return refuse("malformed_record", f"face is {face!r}, expected 'B' or 'F'")
    points = record.get("outline_mm")
    if not isinstance(points, list) or len(points) < 3:
        return refuse("malformed_record", "outline_mm must list at least three [x, y] points")
    outline = []
    for position, value in enumerate(points):
        pair = _point(value)
        if pair is None:
            return refuse(
                "malformed_record", f"outline_mm[{position}] is not a pair of finite numbers"
            )
        outline.append(pair)
    polygon = Polygon(outline)
    if polygon.is_empty or not polygon.is_valid or polygon.area <= 0.0:
        return refuse("malformed_record", "outline_mm is not a simple closed polygon")
    raw_eyes = record.get("eyes")
    if not isinstance(raw_eyes, list) or len(raw_eyes) < 2:
        return refuse(
            "malformed_record",
            "a flat link needs two eyes: eyes must list at least two {x, y, net} objects",
        )
    eyes = []
    for position, raw in enumerate(raw_eyes):
        pair = _point(raw) if isinstance(raw, dict) else None
        net = raw.get("net") if isinstance(raw, dict) else None
        if pair is None or not isinstance(net, str) or not net:
            return refuse("malformed_record", f"eyes[{position}] needs finite x, y and a net name")
        eyes.append(Eye(pair[0], pair[1], net))
    raw_allowances = record.get("allowances_mm")
    if not isinstance(raw_allowances, dict):
        return refuse(
            "allowance_missing",
            "allowances_mm must supply " + ", ".join(ALLOWANCES) + ", in mm",
        )
    allowances: dict[str, float] = {}
    for name in ALLOWANCES:
        if name not in raw_allowances:
            return refuse("allowance_missing", f"allowances_mm.{name} is missing")
        value = _number(raw_allowances[name])
        if value is None or value < 0.0:
            return refuse(
                "allowance_invalid", f"allowances_mm.{name} must be a finite mm value, not negative"
            )
        allowances[name] = value
    films = record.get("films") or {}
    if not isinstance(films, dict) or not all(
        isinstance(key, str) and key and isinstance(path, str) and path
        for key, path in films.items()
    ):
        return refuse("malformed_record", "films must map a film name to a Gerber archive path")
    return FlatLink(label, face, outline, eyes, allowances, dict(films))


# --------------------------------------------------------------------------- films


@dataclass
class _Edge:
    """The Edge.Cuts member of one film, as its cut path."""

    member: str | None = None
    sha256: str | None = None
    line: Any = None
    problem: str | None = None
    #: the coverage reason of a missing member; a missing archive is artwork.
    reason: str = "missing_edge"

    def record(self) -> dict[str, Any]:
        return {
            "layer": EDGE_LAYER,
            "status": self.reason if self.problem else "read",
            "member": self.member,
            "sha256": self.sha256,
            "detail": self.problem,
        }


@dataclass
class _Film:
    """One Gerber archive: the four outer copper and mask members and the edge."""

    name: str
    source: Path | None
    sha256: str | None = None
    layers: dict[str, _Layer] = field(default_factory=dict)
    edge: _Edge = field(default_factory=_Edge)
    faces: dict[str, _Face] = field(default_factory=dict)
    problem: str | None = None

    def load(self, names: Iterable[str], read: Callable[[str], bytes], digest: str | None) -> None:
        names = list(names)
        self.sha256 = digest
        self.layers = _load_layers(names, read)
        self.edge = _load_edge(names, read)
        self.faces = {side: _Face(side, self.layers) for side in SIDES}

    def refuse(self, problem: str) -> None:
        self.problem = problem
        self.layers = {layer: _Layer(layer, problem=problem) for layer in self.layers or _LAYERS}
        self.edge = _Edge(problem=problem, reason="missing_artwork")
        self.faces = {side: _Face(side, self.layers) for side in SIDES}

    def record(self) -> dict[str, Any]:
        return {
            "archive": {
                "member": self.source.name if self.source is not None else None,
                "sha256": self.sha256,
                "status": "missing_artwork" if self.problem else "read",
                "detail": self.problem,
            },
            "members": {layer: entry.record() for layer, entry in self.layers.items()},
            "edge": self.edge.record(),
        }


#: The outer copper and mask layers, in the order the sibling reports them.
_LAYERS = ("B.Cu", "F.Cu", "B.Mask", "F.Mask")


def _read_source(
    source: Path | None, consume: Callable[[list[str], Callable[[str], bytes], str | None], None]
) -> str | None:
    """Run ``consume`` over a ZIP's or a loose directory's members; returns why it could not."""
    if source is None:
        return "the package has no Gerber archive"
    try:
        if source.is_dir():
            names = sorted(p.name for p in source.iterdir() if p.is_file())
            consume(names, lambda name: (source / name).read_bytes(), None)
        else:
            with zipfile.ZipFile(source) as archive_file:
                digest = hashlib.sha256(source.read_bytes()).hexdigest()
                consume(archive_file.namelist(), archive_file.read, digest)
    except (OSError, zipfile.BadZipFile) as exc:
        return f"Gerber archive unreadable: {exc}"
    return None


def _same_archive(first: Path | None, second: Path | None) -> bool:
    """Whether two film sources are one archive; ``None`` matches only ``None``."""
    if first is None or second is None:
        return first is None and second is None
    try:
        return first.resolve() == second.resolve()
    except OSError:
        return first == second


def _accept_record_films(
    sources: dict[str, Path | None], base: Path, label: str, films: Mapping[str, str]
) -> _Refused | None:
    """Add one record's ``films`` to a report's ``sources``, or say why the record is refused.

    A relative path is read against ``base``. A name ``sources`` already holds
    -- from the caller, from an earlier record, or as ``None`` for a film
    declared absent -- keeps its archive, and a record naming a different one
    is refused as ``film_conflict`` on the first such name. ``sources`` changes
    only once the whole record agrees, so a refused record adds no film, not
    even one it named before the conflict. The ``nominal`` key is the shipped
    archive's and is never taken from a record.
    """
    declared: dict[str, Path] = {}
    for name, path in films.items():
        if name == NOMINAL:
            continue
        target = Path(path)
        target = target if target.is_absolute() else base / path
        if name not in sources:
            declared[name] = target
            continue
        kept = sources[name]
        if _same_archive(target, kept):
            continue
        already = (
            f"{kept} is already the {name} film"
            if kept is not None
            else f"the {name} film is already declared absent"
        )
        return _Refused(
            label,
            "film_conflict",
            f"films.{name} is declared as {target} by {label}, but {already}",
        )
    sources.update(declared)
    return None


def _load_film(name: str, source: Path | None) -> _Film:
    film = _Film(name, source)
    problem = _read_source(source, film.load)
    if problem:
        film.refuse(problem)
    return film


def _load_edge(names: Iterable[str], read: Callable[[str], bytes]) -> _Edge:
    """Select the Edge.Cuts member by its full name before reading its payload."""
    matches = sorted(name for name in names if _EDGE_MEMBER_RE.search(name))
    edge = _Edge()
    if not matches:
        edge.problem = "no archive member for Edge.Cuts"
    elif len(matches) > 1:
        edge.problem = "ambiguous archive members: " + ", ".join(matches)
    else:
        edge.member = matches[0]
        try:
            data = read(matches[0])
        except (OSError, EOFError, zipfile.BadZipFile, RuntimeError, zlib.error) as exc:
            edge.problem = f"archive member unreadable: {exc}"
        else:
            edge.sha256 = hashlib.sha256(data).hexdigest()
            edge.problem = _read_edge(edge, data)
    return edge


def _read_edge(edge: _Edge, data: bytes) -> str | None:
    """Fill ``edge`` from the member's bytes; returns why it could not be read.

    The cut path is the centreline of what was drawn: a stroke's end points,
    and the material of a flashed or filled cut-out. The finished edge is
    where the tool runs, not the full width of the plotted line.
    """
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return "member is not text"
    function = _FILE_FUNCTION_RE.search(text)
    if function and not function.group(1).startswith(_EDGE_FILE_FUNCTION):
        return f"FileFunction is {function.group(1)}, not the board profile"
    try:
        parsed = parse_gerber_geometry(text, with_features=True)
    except ValueError as exc:
        return f"unreadable Gerber: {exc}"
    pieces = []
    for feature in parsed.features:
        if feature.operation == "draw" and feature.start and feature.end:
            pieces.append(LineString([feature.start, feature.end]))
        else:
            pieces.append(feature.geometry)
    edge.line = unary_union(pieces) if pieces else Polygon()
    if edge.line.is_empty:
        return "the Edge.Cuts member plots no outline"
    return None


# --------------------------------------------------------------------------- drill


@dataclass
class _Drill:
    """Every round hit of the archive's Excellon members, with the member it came from."""

    members: list[dict[str, Any]] = field(default_factory=list)
    hits: list[tuple[DrillHit, dict[str, Any]]] = field(default_factory=list)
    problem: str | None = None


def _load_drill(source: Path | None, board_name: str) -> _Drill:
    drill = _Drill()

    def consume(names: list[str], read: Callable[[str], bytes], _digest: str | None) -> None:
        members = sorted(name for name in names if name.lower().endswith(_DRILL_SUFFIXES))
        if not members:
            drill.problem = "the archive holds no Excellon drill member"
            return
        for name in members:
            record: dict[str, Any] = {
                "member": name,
                "sha256": None,
                "status": "unreadable",
                "detail": None,
                "hits": 0,
                "plated_hits": 0,
            }
            drill.members.append(record)
            try:
                data = read(name)
            except (OSError, EOFError, zipfile.BadZipFile, RuntimeError, zlib.error) as exc:
                record["detail"] = f"archive member unreadable: {exc}"
                continue
            record["sha256"] = hashlib.sha256(data).hexdigest()
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                record["detail"] = "member is not text"
                continue
            parsed = parse_excellon(name, text, board_name)
            if parsed.units is None:
                record["detail"] = "unreadable Excellon: " + ", ".join(parsed.reasons)
                continue
            record["status"] = "read"
            record["detail"] = ", ".join(parsed.reasons) or None
            record["hits"] = len(parsed.hits)
            record["plated_hits"] = sum(1 for hit in parsed.hits if hit.plated is True)
            drill.hits.extend((hit, record) for hit in parsed.hits)
        if not drill.hits:
            drill.problem = "the drill members plot no round drill hit"

    problem = _read_source(source, consume)
    drill.problem = drill.problem or problem
    return drill


# --------------------------------------------------------------------------- measurements


@dataclass
class EyeMeasurement:
    """One eye against its bore, its net's copper and the installed face's mask."""

    eye: int
    sheet: list[float]
    net: str | None
    status: str
    reason: str | None
    detail: str | None
    drill: dict[str, Any] | None = None
    solder_opening: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "eye": self.eye,
            "sheet": self.sheet,
            "net": self.net,
            "status": self.status,
            "reason": self.reason,
            "detail": self.detail,
            "drill": self.drill,
            "solder_opening": self.solder_opening,
        }


@dataclass
class FaceMeasurement:
    """The hull's two minima on one face of one film."""

    face: str
    installed: bool
    status: str
    reason: str | None
    detail: str | None
    all_copper: ClearanceMinimum
    exposed: ClearanceMinimum

    def to_dict(self) -> dict[str, Any]:
        return {
            "face": self.face,
            "installed": self.installed,
            "status": self.status,
            "reason": self.reason,
            "detail": self.detail,
            "all_copper": self.all_copper.to_dict(),
            "exposed": self.exposed.to_dict(),
        }


@dataclass
class LinkMeasurement:
    """One flat link: its eyes, its hull's minima per film and face, and the edge."""

    label: str
    face: str | None
    status: str
    reason: str | None
    detail: str | None
    outline_mm: list[list[float]] | None = None
    eyes: list[EyeMeasurement] = field(default_factory=list)
    allowances_mm: dict[str, Any] = field(default_factory=dict)
    hull: dict[str, Any] | None = None
    placement: dict[str, Any] | None = None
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
            "status": self.status,
            "reason": self.reason,
            "detail": self.detail,
            "outline_mm": self.outline_mm,
            "eyes": [measured.to_dict() for measured in self.eyes],
            "allowances_mm": self.allowances_mm,
            "hull": self.hull,
            "placement": self.placement,
            "films": films,
        }


def _statuses(link: LinkMeasurement) -> Iterable[str]:
    yield link.status
    for measured in link.eyes:
        yield measured.status
    for result in link.films.values():
        for measured in result["faces"]:
            yield measured.status
        yield result["board_edge"]["status"]


def _net_name(net: str | None) -> str:
    return "(no net)" if net == "" else repr(net)


def _drill_record(
    hit: DrillHit, record: dict[str, Any], distance: float, origin: list[float]
) -> dict[str, Any]:
    """The bore an eye was matched to, its centre in the sheet frame."""
    return {
        "member": record["member"],
        "sha256": record["sha256"],
        "center_mm": [
            round(hit.center_mm[0] + origin[0], 6),
            round(origin[1] - hit.center_mm[1], 6),
        ],
        "diameter_mm": hit.diameter_mm,
        "plated": hit.plated,
        "offset_mm": round(distance, 6),
    }


def _measure_eye(
    index: int, eye: Eye, side: str, film: _Film, drill: _Drill, origin: list[float]
) -> EyeMeasurement:
    """Place one eye on a plated bore, on its net's copper and on a mask opening."""
    number = index + 1
    where = f"eye {number} at ({eye.x:.3f}, {eye.y:.3f}) mm"
    plot = Point(eye.x - origin[0], eye.y - origin[1])
    face = film.faces[side]

    def fail(reason: str, detail: str, bore: dict[str, Any] | None = None) -> EyeMeasurement:
        return EyeMeasurement(number, [eye.x, eye.y], eye.net, "incomplete", reason, detail, bore)

    problem = face.problem()
    if problem:
        return fail("missing_artwork", problem)
    if drill.problem:
        return fail("missing_drill", drill.problem)
    # Excellon is y-up; the drill frame shares the plot's origin.
    target = (plot.x, -plot.y)
    standing = [
        (hit, record)
        for hit, record in drill.hits
        if abs(hit.center_mm[0] - target[0]) <= _EYE_TOLERANCE_MM + hit.tolerance_mm[0]
        and abs(hit.center_mm[1] - target[1]) <= _EYE_TOLERANCE_MM + hit.tolerance_mm[1]
    ]
    if not standing:
        hit, record = min(drill.hits, key=lambda pair: math.dist(pair[0].center_mm, target))
        distance = math.dist(hit.center_mm, target)
        return fail(
            "no_drill_at_eye",
            f"{where} has no drill centre within {_EYE_TOLERANCE_MM:.3f} mm; the nearest bore "
            f"({_describe_bore(hit)}) is {distance:.3f} mm away: a mirrored or shifted placement, "
            "or a wrong hole",
            _drill_record(hit, record, distance, origin),
        )
    hit, record = min(standing, key=lambda pair: math.dist(pair[0].center_mm, target))
    distance = math.dist(hit.center_mm, target)
    bore = _drill_record(hit, record, distance, origin)
    if hit.plated is False:
        return fail(
            "non_plated_drill",
            f"{where} stands on a non-plated {hit.diameter_mm:.3f} mm bore; a solder joint "
            "needs a plated hole",
            bore,
        )
    if hit.plated is None:
        return fail(
            "plating_unknown",
            f"{where} stands on a {hit.diameter_mm:.3f} mm bore whose drill member does not "
            "say whether it is plated",
            bore,
        )
    if not face.on_copper(plot, eye.net, _EYE_TOLERANCE_MM):
        # What does stand there decides the diagnosis: copper of another net
        # is a wrong declaration; nothing attributed is an unregistered eye.
        others = sorted(
            name for name in face.by_net if face.on_copper(plot, name, _EYE_TOLERANCE_MM)
        )
        if others:
            return fail(
                "net_mismatch",
                f"{where} stands on copper of net {', '.join(_net_name(n) for n in others)} on "
                f"{face.copper.layer}, not the declared {eye.net!r}",
                bore,
            )
        if eye.net not in face.by_net:
            return fail(
                "missing_net_attribute",
                f"no plotted copper on {face.copper.layer} carries X2 net {eye.net!r}, and no "
                f"attributed copper stands on eye {number}",
                bore,
            )
        return fail(
            "unverified_registration",
            f"{where} stands on no {eye.net!r} copper plotted on {face.copper.layer}: the plot "
            "origin does not match the sidecar",
            bore,
        )
    opening = face.anchor_opening(plot, _EYE_TOLERANCE_MM)
    if not opening:
        away = face.mask.image.distance(plot)
        return fail(
            "eye_not_open",
            f"no plotted {face.mask.layer} opening stands on eye {number} (tolerance "
            f"{_EYE_TOLERANCE_MM:.3f} mm); the nearest plotted mask material is {away:.3f} mm away",
            bore,
        )
    return EyeMeasurement(
        number,
        [eye.x, eye.y],
        eye.net,
        "complete",
        None,
        None,
        bore,
        {
            "status": "complete",
            "reason": None,
            "detail": f"{len(opening)} plotted {face.mask.layer} opening(s) stand on the eye",
            "member": face.mask.member,
            "sha256": face.mask.sha256,
        },
    )


def _describe_bore(hit: DrillHit) -> str:
    if hit.plated is True:
        plating = "plated"
    elif hit.plated is False:
        plating = "non-plated"
    else:
        plating = "plating unknown"
    return f"{plating}, {hit.diameter_mm:.3f} mm"


def _unmeasured_face(
    face: _Face, installed: bool, reason: str | None, detail: str | None, label: str
) -> FaceMeasurement:
    """A face no minimum is taken on, carrying the refusal on both its minima."""

    def minimum(kind: str) -> ClearanceMinimum:
        return ClearanceMinimum(
            kind,
            "incomplete",
            reason,
            detail,
            members=face.members(),
            run=label,
            face=face.side,
            opening="hull",
        )

    return FaceMeasurement(
        face.side, installed, "incomplete", reason, detail, minimum(ALL_COPPER), minimum(EXPOSED)
    )


def _face_measurement(
    face: _Face, installed: bool, own: tuple[str, ...], hull: Any, origin: list[float], label: str
) -> FaceMeasurement:
    """The hull's two minima on one face, or why the face cannot be measured."""
    problem = face.problem()
    if problem:
        return _unmeasured_face(face, installed, "missing_artwork", problem, label)
    all_copper = _measure(hull, face, own, ALL_COPPER, origin)
    exposed = _measure(hull, face, own, EXPOSED, origin)
    for measured in (all_copper, exposed):
        measured.run, measured.face, measured.opening = label, face.side, "hull"
    failing = next((m for m in (all_copper, exposed) if m.status != "complete"), None)
    return FaceMeasurement(
        face.side,
        installed,
        "incomplete" if failing else "complete",
        failing.reason if failing else None,
        failing.detail if failing else None,
        all_copper,
        exposed,
    )


def _unmeasured_edge(
    edge: _Edge, reason: str | None, detail: str | None, allowance: float
) -> dict[str, Any]:
    return {
        "status": "incomplete",
        "reason": reason,
        "detail": detail,
        "distance_mm": None,
        "location_mm": None,
        "margin_mm": None,
        "allowance_mm": allowance,
        "crosses_edge": None,
        "outside_board": None,
        "members": {"edge": edge.record()},
    }


def _edge_measurement(
    edge: _Edge, hull: Any, origin: list[float], allowance: float
) -> dict[str, Any]:
    """The hull's distance to the finished edge and the margin over the owner's allowance."""
    if edge.problem:
        return _unmeasured_edge(edge, edge.reason, edge.problem, allowance)
    distance = hull.distance(edge.line)
    if distance <= _UNCERTAINTY_MM:
        distance = 0.0
    point = nearest_points(hull, edge.line)[0]
    return {
        "status": "complete",
        "reason": None,
        "detail": None,
        "distance_mm": round(distance, 6),
        "location_mm": [round(point.x + origin[0], 6), round(point.y + origin[1], 6)],
        "margin_mm": round(distance - allowance, 6),
        "allowance_mm": allowance,
        "crosses_edge": bool(hull.intersects(edge.line)),
        "outside_board": _outside_board(edge.line, hull),
        "members": {"edge": edge.record()},
    }


def _outside_board(line: Any, hull: Any) -> bool | None:
    """Whether the hull leaves the board the cut path encloses; ``None`` when it encloses nothing."""
    parts = sorted(polygonize(line), key=lambda part: part.area, reverse=True)
    if not parts:
        return None
    board = parts[0]
    for part in parts[1:]:
        if board.contains(part):
            board = board.difference(part)
    return bool(hull.difference(board).area > _AREA_EPSILON_MM2)


def _measure_link(
    link: FlatLink | _Refused, films: dict[str, _Film], drill: _Drill, origin: list[float]
) -> LinkMeasurement:
    if isinstance(link, _Refused):
        return LinkMeasurement(link.label, None, "incomplete", link.reason, link.detail)
    offset = sum(link.allowances[name] for name in ("profile", "registration", "solder"))
    polygon = Polygon([(x - origin[0], y - origin[1]) for x, y in link.outline])
    hull = polygon.buffer(offset) if offset > 0.0 else polygon
    own = tuple(dict.fromkeys(eye.net for eye in link.eyes))
    eyes = [
        _measure_eye(index, eye, link.face, films[NOMINAL], drill, origin)
        for index, eye in enumerate(link.eyes)
    ]
    # A failed bore, net or artwork check leaves the hull's position unproven,
    # so no minimum is taken. A closed mask at an eye does not move the hull.
    unplaced = next(
        (
            measured
            for measured in eyes
            if measured.status != "complete" and measured.reason != "eye_not_open"
        ),
        None,
    )
    order = (link.face, "F" if link.face == "B" else "B")
    allowance = link.allowances["board_edge"]
    results: dict[str, dict[str, Any]] = {}
    for name, film in films.items():
        if unplaced is None:
            faces = [
                _face_measurement(
                    film.faces[side], side == link.face, own, hull, origin, link.label
                )
                for side in order
            ]
            edge = _edge_measurement(film.edge, hull, origin, allowance)
        else:
            faces = [
                _unmeasured_face(
                    film.faces[side],
                    side == link.face,
                    unplaced.reason,
                    unplaced.detail,
                    link.label,
                )
                for side in order
            ]
            edge = _unmeasured_edge(film.edge, unplaced.reason, unplaced.detail, allowance)
        results[name] = {"faces": faces, "board_edge": edge}
    minx, miny, maxx, maxy = hull.bounds
    if unplaced is not None:
        placement_detail = unplaced.detail
    else:
        nets = ", ".join(_net_name(n) for n in own)
        layer = films[NOMINAL].faces[link.face].copper.layer
        placement_detail = (
            f"both eyes stand on plated bores and on {nets} copper plotted on {layer}"
        )
    measurement = LinkMeasurement(
        link.label,
        link.face,
        "complete",
        None,
        None,
        [[x, y] for x, y in link.outline],
        eyes,
        dict(link.allowances),
        {
            "offset_mm": round(offset, 6),
            "area_mm2": round(polygon.area, 6),
            "hull_area_mm2": round(hull.area, 6),
            "bounds_mm": [
                round(minx + origin[0], 6),
                round(miny + origin[1], 6),
                round(maxx + origin[0], 6),
                round(maxy + origin[1], 6),
            ],
            "exterior_mm": [
                [round(x + origin[0], 6), round(y + origin[1], 6)] for x, y in hull.exterior.coords
            ],
        },
        {
            "face": link.face,
            "registration": "unregistered" if unplaced is not None else "registered",
            "orientation": _DECLARED_ORIENTATION,
            "detail": placement_detail,
        },
        results,
    )
    # The first incomplete item names the link: its eyes, then its faces, then its edges.
    unmeasured = [
        *eyes,
        *(f for r in results.values() for f in r["faces"]),
    ]
    unmeasured = [item for item in unmeasured if item.status != "complete"]
    if unmeasured:
        measurement.status, measurement.reason, measurement.detail = (
            "incomplete",
            unmeasured[0].reason,
            unmeasured[0].detail,
        )
    else:
        edges = [
            r["board_edge"] for r in results.values() if r["board_edge"]["status"] != "complete"
        ]
        if edges:
            measurement.status, measurement.reason, measurement.detail = (
                "incomplete",
                edges[0]["reason"],
                edges[0]["detail"],
            )
    return measurement


# --------------------------------------------------------------------------- report


@dataclass
class FlatLinkClearanceReport:
    """The nominal measurements of the films against the board's flat-link declaration."""

    coverage: str
    films: dict[str, dict[str, Any]]
    drill: dict[str, Any]
    sidecar: dict[str, Any]
    links: list[LinkMeasurement]
    plot_origin_mm: list[float]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": SCHEMA,
            "scope": SCOPE,
            "coverage": self.coverage,
            "verdict": None,
            "statement": STATEMENT,
            "coordinate_frame": "sheet-absolute (sidecar frame), y down, mm",
            "plot_origin_mm": self.plot_origin_mm,
            "sidecar": self.sidecar,
            "films": self.films,
            "drill": self.drill,
            "links": [link.to_dict() for link in self.links],
        }

    def preflight_result(self) -> PreflightResult:
        """The report as one entry of the package's preflight report.

        The status says only whether every link could be measured; a
        declaration with no link is ``OK``, there was nothing to measure. It
        never judges a distance, so it never becomes an export failure.
        """
        status: Literal["OK", "WARN"] = "OK" if self.coverage in ("complete", "not_run") else "WARN"
        complete = sum(1 for link in self.links if link.status == "complete")
        if self.sidecar["status"] == "unreadable":
            message = "Flat-link clearance: the sidecar could not be read (nominal, no verdict)"
        elif self.coverage == "not_run":
            message = (
                "Flat-link clearance: no flat links declared, nothing to measure "
                "(nominal, no verdict)"
            )
        elif status == "OK":
            message = (
                f"Flat-link clearance: {complete} link(s) measured on the shipped films "
                "(nominal, no verdict)"
            )
        else:
            message = (
                f"Flat-link clearance: {complete} of {len(self.links)} link(s) complete on "
                "the shipped films (nominal, no verdict)"
            )
        details = "; ".join(describe_link(link.to_dict()) for link in self.links)
        return PreflightResult(
            name=CHECK_NAME,
            status=status,
            message=message,
            details=details or self.sidecar["detail"] or "",
            data=self.to_dict(),
        )


def describe_link(link: dict[str, Any]) -> str:
    """One line per link: every film's faces and edge, or why it is incomplete."""
    if link["status"] == "incomplete":
        return f"{link['label']}: incomplete ({link['reason']}); {link['detail']}"
    parts = []
    for film, result in link["films"].items():
        for measured in result["faces"]:
            where = (
                f"{film} {measured['face']} {'installed' if measured['installed'] else 'projected'}"
            )
            if measured["status"] != "complete":
                parts.append(f"{where}: incomplete ({measured['reason']})")
            else:
                parts.append(
                    f"{where}: {_describe_minimum(measured['all_copper'])}; "
                    f"{_describe_minimum(measured['exposed'])}"
                )
        edge = result["board_edge"]
        if edge["status"] == "complete":
            parts.append(
                f"{film} edge: {edge['distance_mm']:.3f} mm to the finished edge "
                f"(allowance {edge['allowance_mm']:g} mm)"
            )
        else:
            parts.append(f"{film} edge: incomplete ({edge['reason']})")
    return f"{link['label']} on {link['face']}: " + "; ".join(parts)


def summary_lines(report: dict[str, Any]) -> list[str]:
    """A ``to_dict()`` report as README lines: the films, one line per link, the statement."""
    films = ", ".join(
        f"{name} ({film['archive']['member']})" for name, film in report["films"].items()
    )
    lines = [f"  Films: {films}"]
    if report["sidecar"]["status"] == "unreadable":
        lines.append(f"  Flat-link sidecar unreadable: {report['sidecar']['detail']}")
    lines.extend(f"  {describe_link(link)}" for link in report["links"])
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


def measure_flat_link_clearance(
    gerber_archive: str | Path | None,
    links: Any,
    *,
    plot_origin_mm: tuple[float, float] = (0.0, 0.0),
    films: Mapping[str, str | Path | None] | None = None,
    base_dir: str | Path | None = None,
) -> FlatLinkClearanceReport:
    """Measure the shipped films against the board's flat-link declaration (Issue #11078).

    ``gerber_archive`` is the Gerber ZIP the package will ship -- the nominal
    film, whose Excellon members also place the eyes -- or a directory holding
    the same members loose; ``None`` is a package with no Gerbers and every
    link is then ``missing_artwork``. ``links`` is the
    :class:`FlatLinkSidecar` :func:`read_flat_link_sidecar` returned, or the
    records themselves; with none the report is ``not_run``. ``films`` names
    further archives (``{"max_width": ...}``); a record's own ``films`` are
    resolved against ``base_dir`` or the sidecar's directory, and a record
    naming a film already named with a different archive is refused as
    ``film_conflict``. ``plot_origin_mm`` is where the plot put its origin in the sidecar's
    sheet-absolute frame. It is corroborated, never trusted: an eye counts
    only where a plated bore of the shipped drill members and its net's
    plotted copper both stand on it.

    The result is nominal geometry for engineering review. No threshold is
    applied, nothing here reads or changes a path-ampacity verdict, and the
    call never raises for a defect in the artwork: every gap is an
    ``incomplete`` with its reason.
    """
    origin = _origin(plot_origin_mm)
    sidecar = links if isinstance(links, FlatLinkSidecar) else None
    records = list(sidecar.records if sidecar else links or ())
    base = (
        Path(base_dir) if base_dir is not None else (sidecar.path.parent if sidecar else Path.cwd())
    )
    sidecar_record = {
        "member": sidecar.path.name if sidecar else None,
        "status": "unreadable" if sidecar and sidecar.problem else "read",
        "detail": sidecar.problem if sidecar else None,
    }
    parsed = [parse_flat_link(record, index) for index, record in enumerate(records)]

    sources: dict[str, Path | None] = {
        NOMINAL: None if gerber_archive is None else Path(gerber_archive)
    }
    for name, path in (films or {}).items():
        sources[str(name)] = None if path is None else Path(path)
    for index, item in enumerate(parsed):
        if isinstance(item, FlatLink):
            refused = _accept_record_films(sources, base, item.label, item.films)
            if refused is not None:
                parsed[index] = refused
    loaded = {name: _load_film(name, source) for name, source in sources.items()}
    nominal_source = sources[NOMINAL]
    drill = _load_drill(nominal_source, nominal_source.stem if nominal_source else "")
    measured = [_measure_link(item, loaded, drill, origin) for item in parsed]
    if sidecar and sidecar.problem:
        coverage = "incomplete"
    elif not measured:
        coverage = "not_run"
    elif all(status == "complete" for link in measured for status in _statuses(link)):
        coverage = "complete"
    else:
        coverage = "incomplete"
    drill_record = {
        "status": "missing_drill" if drill.problem else "read",
        "reason": "missing_drill" if drill.problem else None,
        "detail": drill.problem,
        "members": drill.members,
    }
    return FlatLinkClearanceReport(
        coverage,
        {name: film.record() for name, film in loaded.items()},
        drill_record,
        sidecar_record,
        measured,
        origin,
    )
