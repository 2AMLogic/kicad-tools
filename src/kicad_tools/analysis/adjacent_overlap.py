"""Projected copper overlap and voltage stress across adjacent dielectrics (Issue #11297).

A same-face spacing check -- native DRC, or the exposed-space screen of
``kct export`` -- holds copper on one face against other copper on that same
face. It correctly says nothing about a trace on one copper layer that runs
over copper of another net on the next copper layer: nothing on either face is
close to anything, and the only thing between the two conductors is the
dielectric. This review measures that quantity from the Gerber plots the
package will ship, so a designer can compare candidate routing layers before
the board goes for stackup review.

What is measured
    The finished copper of a selected net on a subject copper layer -- every
    plotted object carrying that net's X2 ``%TO.N`` attribute, after every
    later clear-polarity object has been erased, so the attribution survives a
    plot-polarity subtraction -- intersected with every foreign-net object on
    each adjacent copper layer (the previous and next copper layer of the
    board's own layer order). Each connected piece of each intersection is one
    :class:`Overlap`: its layer and net names, its area, an interior witness
    point, and the potential difference ``|V(selected) - V(foreign)|`` in every
    operating state of an explicit
    :class:`~kicad_tools.analysis.component_stress.OperatingStateManifest`.

    Copper of the selected net itself, copper on a layer that is not adjacent,
    and copper a clear-polarity object removed contribute no overlap. Copper
    plotted with no X2 net attribute that lies under the selected copper is a
    coverage gap, never a guess.

What is reported, not judged
    The dielectric between each pair of neighbours is read from the board's
    ``setup`` stackup as the explicit plies between them. A board that declares
    no stackup gets a nominal one synthesized from its copper count, and the
    dimension is then reported as unknown rather than as that nominal figure.
    The report is a design input for a stackup review: the CAD stack describes
    nominal dimensions only and establishes neither material nor process
    withstand, so no threshold is applied and no verdict is returned. A
    qualified solid-insulation construction, a same-face spacing check and this
    projected overlap are three different quantities.

Record
    :meth:`AdjacentOverlapReview.to_dict` is the versioned dictionary that
    ``kct analyze adjacent-overlap --format json`` prints::

        {
          "schema_version": 1, "check": "adjacent_overlap", "selected_net": "SENSE",
          "coordinate_frame": "...", "units": {"length": "mm", "area": "mm2", "potential": "V"},
          "copper_order": ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"],
          "stack": {"explicit": true, "board_thickness_mm": 1.51, "source": "..."},
          "states": ["mains_negative", "startup"],
          "subjects": [{"layer": "In1.Cu", "net": "SENSE", "copper_mm2": 2.205238,
            "status": "measured", "detail": null,
            "neighbors": [{"layer": "F.Cu", "member": "board-F_Cu.gtl", "sha256": "...",
              "dielectric": {"thickness_mm": 0.2, "status": "explicit", "detail": null,
                             "plies": [{"name": "dielectric 1", "material": "FR4", "thickness_mm": 0.2}]},
              "status": "complete", "reasons": [], "detail": null, "unattributed": 0,
              "overlaps": [
                {"layer": "F.Cu", "net": "HV_NEG", "kind": "trace", "component": null,
                 "pad": null, "index": 0, "area_mm2": 0.072, "point_mm": [2.15, -1.12],
                 "states": [{"state": "mains_negative", "selected_v": 120.0, "foreign_v": -187.0,
                             "stress_v": 307.0},
                            {"state": "startup", "selected_v": 0.0, "foreign_v": -17.0,
                             "stress_v": 17.0}]}]}]}],
          "missing": {"potentials": [...], "dielectrics": [...], "artwork": [...],
                      "unattributed": [...]},
          "coverage": {"status": "complete", "reasons": []},
          "summary": {"overlaps": 4, "unknown_stress": 0, "max_stress_v": 307.0},
          "scope": {...}
        }

    ``point_mm`` is in the sheet frame of the plots (millimetres, y down), the
    frame :func:`~kicad_tools.validate.gerber_geometry.parse_gerber_geometry`
    returns, and is ``representative_point`` of the intersection piece: a point
    guaranteed inside it and the same for the same polygons. ``coverage.status``
    is ``complete`` only when every consulted layer was read, every dielectric
    between neighbours is explicit, no unattributed copper lies under the
    selected copper and every overlap has a potential in every state;
    ``coverage.reasons`` names what is missing and ``missing`` lists each item.
"""

from __future__ import annotations

import hashlib
import io
import re
import zipfile
import zlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..validate.gerber_geometry import GerberFeature, parse_gerber_geometry

if TYPE_CHECKING:
    from ..physics.stackup import Stackup
    from ..schema.pcb import PCB
    from .component_stress import OperatingState, OperatingStateManifest

__all__ = [
    "AdjacentOverlapReview",
    "Dielectric",
    "NeighborReview",
    "Overlap",
    "StateStress",
    "SubjectReview",
    "review_adjacent_overlaps",
]

CHECK_NAME = "adjacent_overlap"
SCHEMA_VERSION = 1
COORDINATE_FRAME = "sheet frame of the Gerber plots, mm, y down"
UNITS = {"length": "mm", "area": "mm2", "potential": "V"}

#: Whether the dielectric between a pair of neighbouring copper layers is known.
EXPLICIT = "explicit"
UNKNOWN = "unknown"
#: Coverage of a neighbour, and of the review.
COMPLETE = "complete"
INCOMPLETE = "incomplete"
#: Status of a subject layer.
MEASURED = "measured"
NO_COPPER = "no_copper"
#: What left a neighbour or the review incomplete.
MISSING_ARTWORK = "missing_artwork"
UNATTRIBUTED_COPPER = "unattributed_copper"
UNKNOWN_DIELECTRIC = "unknown_dielectric"
UNKNOWN_POTENTIAL = "unknown_potential"

SCOPE = {
    "measure": (
        "projected overlap of the finished copper of a selected net with "
        "foreign-net copper on each adjacent copper layer, and the potential "
        "difference across the intervening dielectric in each declared operating "
        "state: a design input for stackup review"
    ),
    "same_face": (
        "conductor spacing on one face is a separate check (native DRC, kct export "
        "exposed-space screen) and is not measured here"
    ),
    "verdict": (
        "a projected overlap is not a clearance violation and no withstand or "
        "creepage threshold is applied: this is not an insulation verdict"
    ),
    "stack": (
        "the CAD stackup describes nominal dimensions only; it does not establish "
        "material or process withstand, which a qualified solid-insulation "
        "construction does"
    ),
}

#: An intersection this small (mm2) is edge contact, not overlap.
_AREA_EPSILON_MM2 = 1e-12

_PLOT_SUFFIX_RE = re.compile(r"\.g[a-z0-9]{1,3}$", re.IGNORECASE)
_MEMBER_RE = re.compile(r"-(F|B|In\d+)_Cu\.[A-Za-z0-9]+$", re.IGNORECASE)
_FILE_FUNCTION_RE = re.compile(r"%TF\.FileFunction,([^*%\s]+)\*%")
_UNREADABLE = (OSError, EOFError, RuntimeError, NotImplementedError, zipfile.BadZipFile, zlib.error)


# --------------------------------------------------------------------------- record


@dataclass(frozen=True)
class StateStress:
    """The two declared potentials of one overlap in one operating state."""

    state: str
    selected_v: float | None
    foreign_v: float | None

    @property
    def stress_v(self) -> float | None:
        """``|V(selected) - V(foreign)|``, or ``None`` when either is undeclared."""
        if self.selected_v is None or self.foreign_v is None:
            return None
        return abs(self.selected_v - self.foreign_v)

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "selected_v": self.selected_v,
            "foreign_v": self.foreign_v,
            "stress_v": self.stress_v,
        }


@dataclass(frozen=True)
class Overlap:
    """One connected piece of selected copper over one foreign-net object."""

    layer: str
    net: str
    kind: str
    component: str | None
    pad: str | None
    index: int
    area_mm2: float
    point_mm: tuple[float, float]
    states: tuple[StateStress, ...]

    @property
    def unknown_states(self) -> tuple[str, ...]:
        """The states in which this overlap has no potential difference."""
        return tuple(stress.state for stress in self.states if stress.stress_v is None)

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer": self.layer,
            "net": self.net,
            "kind": self.kind,
            "component": self.component,
            "pad": self.pad,
            "index": self.index,
            "area_mm2": self.area_mm2,
            "point_mm": [self.point_mm[0], self.point_mm[1]],
            "states": [stress.to_dict() for stress in self.states],
        }


@dataclass(frozen=True)
class Dielectric:
    """What lies between two neighbouring copper layers, as the board declares it."""

    thickness_mm: float | None
    plies: tuple[dict[str, Any], ...]
    status: str
    detail: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "thickness_mm": self.thickness_mm,
            "plies": [dict(ply) for ply in self.plies],
            "status": self.status,
            "detail": self.detail,
        }


@dataclass
class NeighborReview:
    """The foreign copper of one adjacent layer under the selected copper."""

    layer: str
    dielectric: Dielectric
    member: str | None = None
    sha256: str | None = None
    problems: list[str] = field(default_factory=list)
    details: list[str] = field(default_factory=list)
    unattributed: int = 0
    overlaps: list[Overlap] = field(default_factory=list)

    @property
    def status(self) -> str:
        return INCOMPLETE if self.problems else COMPLETE

    def flag(self, reason: str, detail: str) -> None:
        self.problems.append(reason)
        self.details.append(detail)

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer": self.layer,
            "member": self.member,
            "sha256": self.sha256,
            "dielectric": self.dielectric.to_dict(),
            "status": self.status,
            "reasons": list(self.problems),
            "detail": "; ".join(self.details) or None,
            "unattributed": self.unattributed,
            "overlaps": [overlap.to_dict() for overlap in self.overlaps],
        }


@dataclass
class SubjectReview:
    """The selected net's copper on one copper layer, against each adjacent layer."""

    layer: str
    net: str
    copper_mm2: float
    status: str
    neighbors: list[NeighborReview] = field(default_factory=list)
    problem: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer": self.layer,
            "net": self.net,
            "copper_mm2": self.copper_mm2,
            "status": self.status,
            "detail": self.problem,
            "neighbors": [neighbor.to_dict() for neighbor in self.neighbors],
        }


@dataclass
class AdjacentOverlapReview:
    """The whole review: every subject layer of the selected net."""

    net: str
    copper_order: tuple[str, ...]
    stack_explicit: bool
    board_thickness_mm: float
    states: tuple[str, ...]
    subjects: list[SubjectReview] = field(default_factory=list)
    #: ``(layer, reason)`` of every layer consulted whose member could not be read.
    unreadable: list[tuple[str, str]] = field(default_factory=list)

    @property
    def neighbors(self) -> list[NeighborReview]:
        return [neighbor for subject in self.subjects for neighbor in subject.neighbors]

    @property
    def overlaps(self) -> list[Overlap]:
        return [overlap for neighbor in self.neighbors for overlap in neighbor.overlaps]

    def missing(self) -> dict[str, list[dict[str, Any]]]:
        """Every datum the review could not supply, by kind."""
        potentials = [
            {
                "state": stress.state,
                "nets": [
                    name
                    for name, value in (
                        (subject.net, stress.selected_v),
                        (overlap.net, stress.foreign_v),
                    )
                    if value is None
                ],
                "subject": subject.layer,
                "layer": overlap.layer,
                "point_mm": [overlap.point_mm[0], overlap.point_mm[1]],
            }
            for subject in self.subjects
            for neighbor in subject.neighbors
            for overlap in neighbor.overlaps
            for stress in overlap.states
            if stress.stress_v is None
        ]
        dielectrics = [
            {
                "between": [subject.layer, neighbor.layer],
                "reason": neighbor.dielectric.detail,
            }
            for subject in self.subjects
            for neighbor in subject.neighbors
            if neighbor.dielectric.status == UNKNOWN
        ]
        artwork = [{"layer": layer, "reason": reason} for layer, reason in self.unreadable]
        unattributed = [
            {"layer": neighbor.layer, "overlapping_objects": neighbor.unattributed}
            for neighbor in self.neighbors
            if neighbor.unattributed
        ]
        return {
            "potentials": potentials,
            "dielectrics": dielectrics,
            "artwork": artwork,
            "unattributed": unattributed,
        }

    def coverage(self) -> dict[str, Any]:
        """``complete`` only when nothing the review needs is missing."""
        reasons = [f"{layer}:{MISSING_ARTWORK}" for layer, _ in self.unreadable]
        reasons.extend(
            f"{subject.layer}:{subject.status}"
            for subject in self.subjects
            if subject.status == NO_COPPER
        )
        for neighbor in self.neighbors:
            # An unreadable neighbour is already listed once, by its layer.
            reasons.extend(
                f"{neighbor.layer}:{reason}"
                for reason in neighbor.problems
                if reason != MISSING_ARTWORK
            )
        return {
            "status": COMPLETE if not reasons else INCOMPLETE,
            "reasons": reasons,
        }

    def summary(self) -> dict[str, Any]:
        stresses = [
            stress.stress_v
            for overlap in self.overlaps
            for stress in overlap.states
            if stress.stress_v is not None
        ]
        return {
            "overlaps": len(self.overlaps),
            "unknown_stress": sum(len(overlap.unknown_states) for overlap in self.overlaps),
            "max_stress_v": max(stresses) if stresses else None,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "check": CHECK_NAME,
            "selected_net": self.net,
            "coordinate_frame": COORDINATE_FRAME,
            "units": dict(UNITS),
            "copper_order": list(self.copper_order),
            "stack": {
                "explicit": self.stack_explicit,
                "board_thickness_mm": self.board_thickness_mm,
                "source": (
                    "the board's setup stackup"
                    if self.stack_explicit
                    else "a nominal stack synthesized from the copper count: the board "
                    "declares no stackup"
                ),
            },
            "states": list(self.states),
            "subjects": [subject.to_dict() for subject in self.subjects],
            "missing": self.missing(),
            "coverage": self.coverage(),
            "summary": self.summary(),
            "scope": dict(SCOPE),
        }


def review_adjacent_overlaps(
    gerbers: str | Path | Mapping[str, str] | zipfile.ZipFile,
    pcb: PCB | str | Path,
    net: str,
    manifest: OperatingStateManifest,
    *,
    layer: str | None = None,
) -> AdjacentOverlapReview:
    """Intersect a selected net's finished copper with the copper above and below it.

    ``gerbers`` is the plotted copper -- a directory of loose plots, a ZIP of
    them, a mapping of member name to Gerber text or an open ZIP -- read as
    KiCad plots it (X2 ``TF.FileFunction`` and ``TO.N``). ``pcb`` is the board
    the plots came from, which supplies the copper layer order and the stackup;
    ``manifest`` the declared operating states. ``layer`` selects the copper
    layer of ``net`` to review; without it every copper layer carrying the net
    is a subject. Raises ``ValueError`` for a layer the board does not have.
    """
    from shapely.ops import unary_union  # type: ignore[import-untyped]

    from ..core.layers import COPPER_LAYER_ORDER, is_declared_copper_layer
    from ..physics.stackup import Stackup
    from ..schema.pcb import PCB as Board

    board = Board.load(pcb) if isinstance(pcb, (str, Path)) else pcb
    stack = Stackup.from_pcb(board)
    if stack.has_explicit_data and stack.copper_layers:
        order = tuple(copper.name for copper in stack.copper_layers)
    else:
        enabled = {
            copper.name
            for copper in board.layers.values()
            if is_declared_copper_layer(copper.name, copper.type)
        }
        order = tuple(name for name in COPPER_LAYER_ORDER if name in enabled)
    if layer is not None and layer not in order:
        raise ValueError(
            f"{layer!r} is not a copper layer of this board; "
            f"copper layers: {', '.join(order) or 'none'}"
        )
    coppers = _load_copper(_members(gerbers), order)
    states = tuple(manifest.states.values())
    review = AdjacentOverlapReview(
        net=net,
        copper_order=order,
        stack_explicit=stack.has_explicit_data,
        board_thickness_mm=stack.board_thickness_mm,
        states=tuple(state.name for state in states),
    )
    consulted: set[str] = set()
    for index, subject in enumerate(order):
        copper = coppers[subject]
        if layer is None:
            if copper.problem:
                # The net may have copper on a layer that could not be read.
                consulted.add(subject)
                continue
            if not any(f.net == net for f in copper.features):
                continue
        elif subject != layer:
            continue
        consulted.add(subject)
        selected = [f for f in copper.features if f.net == net]
        if copper.problem or not selected:
            review.subjects.append(
                SubjectReview(
                    subject,
                    net,
                    0.0,
                    MISSING_ARTWORK if copper.problem else NO_COPPER,
                    [],
                    copper.problem or f"net {net!r} has no attributed copper on this layer",
                )
            )
            continue
        geometry = unary_union([f.geometry for f in selected])
        neighbors = []
        for adjacent in (index - 1, index + 1):
            if 0 <= adjacent < len(order):
                name = order[adjacent]
                consulted.add(name)
                neighbors.append(
                    _review_neighbor(subject, name, coppers[name], stack, net, geometry, states)
                )
        review.subjects.append(
            SubjectReview(subject, net, round(geometry.area, 6), MEASURED, neighbors)
        )
    for name in order:
        problem = coppers[name].problem
        if name in consulted and problem is not None:
            review.unreadable.append((name, problem))
    return review


# --------------------------------------------------------------------------- one neighbour


def _review_neighbor(
    subject: str,
    name: str,
    copper: _Copper,
    stack: Stackup,
    net: str,
    selected: Any,
    states: Sequence[OperatingState],
) -> NeighborReview:
    """Every foreign-net object of one adjacent layer under the selected copper."""
    from shapely import STRtree  # type: ignore[import-untyped]

    review = NeighborReview(name, _dielectric(stack, subject, name), copper.member, copper.sha256)
    if review.dielectric.status == UNKNOWN:
        review.flag(UNKNOWN_DIELECTRIC, review.dielectric.detail or "")
    if copper.problem:
        review.flag(MISSING_ARTWORK, copper.problem)
        return review
    foreign = [f for f in copper.features if f.net is not None and f.net != net]
    if foreign:
        tree = STRtree([f.geometry for f in foreign])
        for hit in tree.query(selected, predicate="intersects"):
            feature = foreign[hit]
            stresses = tuple(
                StateStress(state.name, state.potential(net), state.potential(feature.net))
                for state in states
            )
            for piece in _pieces(selected.intersection(feature.geometry)):
                review.overlaps.append(
                    Overlap(
                        name,
                        feature.net or "",
                        _kind(feature),
                        (feature.pad[0] if feature.pad else None) or feature.component,
                        feature.pad[1] if feature.pad else None,
                        feature.index,
                        round(piece.area, 9),
                        _point(piece),
                        stresses,
                    )
                )
        if any(overlap.unknown_states for overlap in review.overlaps):
            review.flag(
                UNKNOWN_POTENTIAL,
                "an overlap has no declared potential for one of its nets in some state",
            )
    unattributed = [f for f in copper.features if f.net is None]
    if unattributed:
        tree = STRtree([f.geometry for f in unattributed])
        under = [
            unattributed[hit]
            for hit in tree.query(selected, predicate="intersects")
            if _pieces(selected.intersection(unattributed[hit].geometry))
        ]
        review.unattributed = len(under)
        if under:
            review.flag(
                UNATTRIBUTED_COPPER,
                f"{len(under)} copper object(s) plotted without an X2 net attribute lie "
                "under the selected copper, so a foreign neighbour may be unreported",
            )
    # By witness point, so the report does not depend on the plot's object order.
    review.overlaps.sort(key=lambda overlap: (*overlap.point_mm, overlap.net))
    return review


def _kind(feature: GerberFeature) -> str:
    """``trace``, ``region``, ``pad`` or ``via``: what the plotted object is."""
    if feature.operation == "draw":
        return "trace"
    if feature.operation == "region":
        return "region"
    return "pad" if feature.pad and feature.pad[0] else "via"


def _pieces(geometry: Any) -> list[Any]:
    """The polygonal pieces of an intersection that carry area."""
    if geometry.is_empty:
        return []
    if geometry.geom_type == "Polygon":
        return [geometry] if geometry.area > _AREA_EPSILON_MM2 else []
    return [piece for part in getattr(geometry, "geoms", ()) for piece in _pieces(part)]


def _point(piece: Any) -> tuple[float, float]:
    """An interior witness of ``piece``: a point inside it, the same for the same polygon."""
    point = piece.representative_point()
    return (round(point.x, 6), round(point.y, 6))


def _dielectric(stack: Stackup, above: str, below: str) -> Dielectric:
    """The explicit dielectric plies between two neighbouring copper layers."""
    if not stack.has_explicit_data:
        return Dielectric(
            None,
            (),
            UNKNOWN,
            "the board declares no stackup, so the nominal stack was synthesized from the "
            "copper count and this dimension is unknown",
        )
    positions: dict[str, int] = {}
    for index, layer in enumerate(stack.layers):
        if layer.is_copper and layer.name in (above, below) and layer.name not in positions:
            positions[layer.name] = index
    absent = [name for name in (above, below) if name not in positions]
    if absent:
        return Dielectric(None, (), UNKNOWN, f"{', '.join(absent)} is not in the board stackup")
    low, high = sorted((positions[above], positions[below]))
    between = stack.layers[low + 1 : high]
    if any(ply.is_copper for ply in between):
        return Dielectric(
            None,
            (),
            UNKNOWN,
            f"{above} and {below} are not adjacent in the board stackup",
        )
    dielectric = [ply for ply in between if ply.is_dielectric]
    if not dielectric:
        return Dielectric(
            None,
            (),
            UNKNOWN,
            f"the board stackup declares no dielectric between {above} and {below}",
        )
    thin = [ply.name for ply in dielectric if not ply.thickness_mm > 0]
    return Dielectric(
        None if thin else round(sum(ply.thickness_mm for ply in dielectric), 6),
        tuple(_ply(ply) for ply in dielectric),
        UNKNOWN if thin else EXPLICIT,
        f"no thickness declared for {', '.join(thin)}" if thin else None,
    )


def _ply(layer: Any) -> dict[str, Any]:
    return {"name": layer.name, "material": layer.material, "thickness_mm": layer.thickness_mm}


# --------------------------------------------------------------------------- archive members


@dataclass
class _Copper:
    """One copper member of the plots, read into features."""

    layer: str
    member: str | None = None
    sha256: str | None = None
    features: tuple[GerberFeature, ...] = ()
    problem: str | None = None


def _member_name(name: str) -> str:
    return name.replace("\\", "/").rsplit("/", 1)[-1]


def _members(
    gerbers: str | Path | Mapping[str, str] | zipfile.ZipFile,
) -> dict[str, tuple[bytes, str | None]]:
    """``(member name -> (bytes, read error))`` of every plot in ``gerbers``."""
    if isinstance(gerbers, Mapping):
        return {name: (text.encode("utf-8"), None) for name, text in gerbers.items()}
    if isinstance(gerbers, zipfile.ZipFile):
        return _zip_members(gerbers)
    source = Path(gerbers)
    if source.is_dir():
        return {
            path.name: (path.read_bytes(), None)
            for path in sorted(source.iterdir())
            if path.is_file() and _PLOT_SUFFIX_RE.search(path.name)
        }
    with zipfile.ZipFile(io.BytesIO(source.read_bytes())) as archive:
        return _zip_members(archive)


def _zip_members(archive: zipfile.ZipFile) -> dict[str, tuple[bytes, str | None]]:
    payloads: dict[str, tuple[bytes, str | None]] = {}
    for member in archive.infolist():
        if member.is_dir() or not _PLOT_SUFFIX_RE.search(_member_name(member.filename)):
            continue
        try:
            payloads[member.filename] = (archive.read(member), None)
        except _UNREADABLE as exc:
            payloads[member.filename] = (b"", f"archive member unreadable: {exc}")
    return payloads


def _claims(name: str, text: str, order: Sequence[str]) -> tuple[frozenset[str], str | None]:
    """The copper layers member ``name`` claims, and why its two claims disagree.

    A member is identified by its X2 ``TF.FileFunction`` (``Copper,L<n>``, the
    one-based copper ordinal, or ``Copper,Top`` / ``Copper,Bot`` /
    ``Copper,In<k>``) and falls back to KiCad's ``<board>-<Layer>.<ext>``
    name. When both speak they must agree: a plot made for another layer must
    not be read as this one.
    """
    claimed: set[str] = set()
    if match := _MEMBER_RE.search(_member_name(name)):
        token = match[1].lower()
        layer = f"In{int(token[2:])}.Cu" if token.startswith("in") else f"{token.upper()}.Cu"
        if layer in order:
            claimed.add(layer)
    if function := _FILE_FUNCTION_RE.search(text):
        parts = [part.strip().lower() for part in function[1].split(",")]
        declared: set[str] = set()
        if parts[0] == "copper" and len(parts) > 1:
            if ordinal := re.fullmatch(r"l(\d+)", parts[1]):
                index = int(ordinal[1]) - 1
            elif parts[1] == "top":
                index = 0
            elif parts[1] == "bot":
                index = len(order) - 1
            elif inner := re.fullmatch(r"in(\d+)", parts[1]):
                index = (
                    order.index(f"In{int(inner[1])}.Cu") if f"In{int(inner[1])}.Cu" in order else -1
                )
            else:
                index = -1
            if 0 <= index < len(order):
                declared.add(order[index])
        if claimed and declared != claimed:
            # The member stays with the layer its name claims, which reports it.
            return frozenset(claimed), (
                f"FileFunction is {function[1]}, not the layer its name claims"
            )
        claimed |= declared
    return frozenset(claimed), None


def _load_copper(
    members: Mapping[str, tuple[bytes, str | None]], order: Sequence[str]
) -> dict[str, _Copper]:
    """Select each copper layer's member by its claim, then read it."""
    coppers = {layer: _Copper(layer) for layer in order}
    claims: dict[str, list[str]] = {layer: [] for layer in order}
    mismatches: dict[str, str] = {}
    for name, (data, error) in members.items():
        text = "" if error else data.decode("utf-8", errors="replace")
        layers, mismatch = _claims(name, text, order)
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
            data, error = members[found[0]]
            copper.problem = error or mismatches.get(found[0])
            if copper.problem is None:
                copper.sha256 = hashlib.sha256(data).hexdigest()
                copper.problem = _read(copper, data)
    return coppers


def _read(copper: _Copper, data: bytes) -> str | None:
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
