"""Copper transplant between two revisions of the same placement (issues #8311, #11166).

:func:`transplant_nets` copies the tracks (segments, arcs) and vias of the
named nets from a SOURCE board onto a DESTINATION board: DST's copper on those
nets is removed and SRC's inserted.  Nets match by *name*; SRC's net numbers
are remapped to DST's.  Everything else in DST's S-expression tree is left
untouched.  The swap is refused when the pads of any named net sit at
different positions in the two boards (different placements).

:func:`transplant_circuit` moves a *bounded piece* of a circuit instead, for
a routed local circuit that hangs off a net SRC shares with other circuitry
and DST splits (one gate-bias net in SRC, two per-channel bias nets in DST).
Each :class:`CircuitSelection` names the footprints it hangs off, a
``net_map`` from SRC net names to DST net names and a ``boundary`` rectangle
(mm, SRC coordinates) bounding the copper to take.  SRC tracks and arcs on the
mapped nets are clipped where they cross the boundary; vias are taken when
their centre lies inside it.  Nothing in DST is removed.  The pad check
covers only the listed footprints, compared under ``net_map``.  Incoming
copper closer than a minimum clearance to DST copper on another net is a
conflict: the write is refused unless ``force`` is set.
Selections that assign touching copper on a shared layer to different nets
are refused before the plan can be applied.
"""

from __future__ import annotations

import copy
import math
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field, replace

from kicad_tools.core.geometry import segment_to_segment_distance
from kicad_tools.core.layers import COPPER_LAYER_ORDER
from kicad_tools.pcb._layout_copper import PadShape, board_pads, via_layers
from kicad_tools.schema.pcb import PCB, Arc, Footprint, Segment, Via
from kicad_tools.sexp import SExp
from kicad_tools.validate.spatial import candidate_pairs

__all__ = [
    "CircuitPlan",
    "CircuitSelection",
    "CircuitTransplantResult",
    "ClippedEnd",
    "Conflict",
    "EndpointMismatch",
    "OpenEnd",
    "SelectionReport",
    "TransplantError",
    "TransplantResult",
    "circuit_selections_from_spec",
    "describe_conflict",
    "plan_circuit",
    "transplant_circuit",
    "transplant_nets",
]

_COPPER_TAGS = ("segment", "arc", "via")
#: Pad-position agreement tolerance in mm.
PAD_TOLERANCE_MM = 0.001


class TransplantError(Exception):
    """The transplant was refused; nothing was changed.

    ``report`` carries the fully computed :class:`CircuitTransplantResult`
    when :func:`transplant_circuit` refused over copper conflicts, ``None``
    otherwise.
    """

    report: CircuitTransplantResult | None = None


@dataclass
class NetCounts:
    removed_tracks: int = 0
    removed_vias: int = 0
    added_tracks: int = 0
    added_vias: int = 0


@dataclass
class TransplantResult:
    """What a transplant did, per net name."""

    nets: dict[str, NetCounts] = field(default_factory=dict)

    @property
    def total(self) -> NetCounts:
        t = NetCounts()
        for c in self.nets.values():
            t.removed_tracks += c.removed_tracks
            t.removed_vias += c.removed_vias
            t.added_tracks += c.added_tracks
            t.added_vias += c.added_vias
        return t


def _net_by_name(pcb: PCB, name: str) -> int | None:
    for num, net in pcb.nets.items():
        if net.name == name and num != 0:
            return num
    return None


def _pad_positions(pcb: PCB, names: set[str]) -> dict[str, dict[str, tuple[float, float]]]:
    """``net name -> {"REF/PAD": (x, y)}`` for pads on the named nets."""
    out: dict[str, dict[str, tuple[float, float]]] = {n: {} for n in names}
    for fp in pcb.footprints:
        for pad in fp.pads:
            net = pad.net_name or (
                pcb.nets[pad.net_number].name if pad.net_number in pcb.nets else ""
            )
            if net not in names:
                continue
            pos = pcb.get_pad_position(fp.reference, pad.number)
            if pos is not None:
                out[net][f"{fp.reference}/{pad.number}"] = pos
    return out


def _check_pads(src: PCB, dst: PCB, names: set[str]) -> None:
    sp, dp = _pad_positions(src, names), _pad_positions(dst, names)
    bad: list[str] = []
    for net in sorted(names):
        for key in sorted(set(sp[net]) | set(dp[net])):
            a, b = sp[net].get(key), dp[net].get(key)
            if a is None or b is None:
                where = "SRC" if a is None else "DST"
                bad.append(f"{net}: {key} missing in {where}")
            elif math.hypot(a[0] - b[0], a[1] - b[1]) > PAD_TOLERANCE_MM:
                bad.append(f"{net}: {key} SRC ({a[0]:g}, {a[1]:g}) vs DST ({b[0]:g}, {b[1]:g})")
    if bad:
        raise TransplantError(
            "pad positions differ between SRC and DST (different placements); "
            "refusing:\n  " + "\n  ".join(bad)
        )


def _node_net(node, pcb: PCB) -> str:
    """Net name of a segment/arc/via S-expression node ('' when none)."""
    net = node.find("net")
    if net is None:
        return ""
    num = net.get_int(0)
    if num is None:  # KiCad 10 name-only form: (net "name")
        return net.get_string(0) or ""
    if num in pcb.nets:
        return pcb.nets[num].name
    return net.get_string(1) or ""


def _copper_nodes(pcb: PCB, names: set[str]) -> dict[str, list]:
    out: dict[str, list] = {n: [] for n in names}
    for child in pcb._sexp.children:
        if child.is_atom or child.name not in _COPPER_TAGS:
            continue
        name = _node_net(child, pcb)
        if name in names:
            out[name].append(child)
    return out


def transplant_nets(src: PCB, dst: PCB, net_names: list[str]) -> TransplantResult:
    """Replace ``dst``'s tracks/vias on ``net_names`` with ``src``'s.

    Mutates ``dst`` in memory (save it to persist).  Raises
    :class:`TransplantError`, before any mutation, when a net is missing from
    either board or when the pads of a named net moved.
    """
    names = set(net_names)
    if not names:
        raise TransplantError("no nets named")
    for label, pcb in (("SRC", src), ("DST", dst)):
        missing = sorted(n for n in names if _net_by_name(pcb, n) is None)
        if missing:
            raise TransplantError(f"net(s) not found in {label}: {', '.join(missing)}")
    _check_pads(src, dst, names)

    dst_numbers = {n: _net_by_name(dst, n) for n in names}
    result = TransplantResult()
    removed = _copper_nodes(dst, names)
    incoming = _copper_nodes(src, names)

    for name in sorted(names):
        c = result.nets.setdefault(name, NetCounts())
        for node in removed[name]:
            if node.name == "via":
                c.removed_vias += 1
            else:
                c.removed_tracks += 1

    for node in [n for nodes in removed.values() for n in nodes]:
        dst._sexp.remove(node)
    # New copper lands after DST's remaining copper (else at the end).
    insert_at = len(dst._sexp.children)
    for i, child in enumerate(dst._sexp.children):
        if not child.is_atom and child.name in _COPPER_TAGS:
            insert_at = i + 1

    for name in sorted(names):
        c = result.nets[name]
        for node in incoming[name]:
            new = copy.deepcopy(node)
            net = new.find("net")
            if net is not None and net.get_int(0) is not None:
                net.set_value(0, dst_numbers[name])
            dst._sexp.insert(insert_at, new)
            insert_at += 1
            if new.name == "via":
                c.added_vias += 1
            else:
                c.added_tracks += 1
    return result


# ---------------------------------------------------------------------------
# Circuit transplant (issue #11166)
# ---------------------------------------------------------------------------

XY = tuple[float, float]
#: ``(x_min, y_min, x_max, y_max)`` in mm.
Box = tuple[float, float, float, float]
#: Centre, radius, start angle and signed sweep of the circle an arc lies on.
_Circle = tuple[XY, float, float, float]

#: Clearance the conflict check demands when the caller names none: KiCad's
#: built-in Default netclass clearance, in mm.
DEFAULT_MIN_CLEARANCE_MM = 0.2
#: How far a copper end may sit from a pad edge or a via rim, in mm, and still
#: count as landing on it.
LANDING_TOLERANCE_MM = 0.001
#: Sagitta of the polyline standing in for an arc in the clearance check (mm).
_ARC_CHORD_ERROR_MM = 0.0001
#: Clip results shorter than this (mm) are dropped rather than written.
_MIN_PIECE_LENGTH_MM = 0.001
_GEOM_EPS = 1e-6
_PARAM_EPS = 1e-12
_KIND_WORD = {"segment": "track", "arc": "arc", "via": "via", "pad": "pad"}


def _is_name(value: object) -> bool:
    return isinstance(value, str) and bool(value)


def _spec_number(where: str, value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise TransplantError(f"{where} must be a finite number")
    return float(value)


def _spec_boundary(where: str, value: object) -> Box:
    if isinstance(value, dict):
        try:
            raw: list[object] = [value[k] for k in ("x_min", "y_min", "x_max", "y_max")]
        except KeyError:
            raise TransplantError(
                f"{where}: 'boundary' object needs x_min, y_min, x_max and y_max"
            ) from None
    elif isinstance(value, list) and len(value) == 4:
        raw = value
    else:
        raise TransplantError(f"{where}: 'boundary' must be [x_min, y_min, x_max, y_max] in mm")
    x0, y0, x1, y1 = (_spec_number(f"{where}: boundary[{i}]", v) for i, v in enumerate(raw))
    if x0 > x1 or y0 > y1:
        raise TransplantError(f"{where}: boundary needs x_min <= x_max and y_min <= y_max")
    return (x0, y0, x1, y1)


@dataclass
class CircuitSelection:
    """One bounded piece of a circuit to move from SRC onto DST.

    ``footprints`` are the references of the parts the piece hangs off (they
    must exist in both boards), ``net_map`` is ``SRC net name -> DST net
    name``, and ``boundary`` is ``(x_min, y_min, x_max, y_max)`` in mm, SRC
    coordinates.  Tracks and arcs on the mapped nets are clipped where they
    cross the boundary; vias are taken when their centre lies inside it.
    """

    footprints: list[str]
    net_map: dict[str, str]
    boundary: Box
    name: str = ""

    @classmethod
    def from_spec(cls, spec: object, index: int = 0) -> CircuitSelection:
        """Build one selection from its ``--circuit`` JSON entry."""
        where = f"selection {index + 1}"
        if not isinstance(spec, dict):
            raise TransplantError(f"{where} must be an object")
        refs = spec.get("footprints")
        if not isinstance(refs, list) or not refs or not all(map(_is_name, refs)):
            raise TransplantError(f"{where}: 'footprints' must be a non-empty list of references")
        net_map = spec.get("net_map")
        if (
            not isinstance(net_map, dict)
            or not net_map
            or not all(map(_is_name, net_map))
            or not all(map(_is_name, net_map.values()))
        ):
            raise TransplantError(
                f"{where}: 'net_map' must be a non-empty object mapping SRC net names "
                "to DST net names"
            )
        name = spec.get("name", "")
        if not isinstance(name, str):
            raise TransplantError(f"{where}: 'name' must be a string")
        return cls(
            footprints=[str(r) for r in refs],
            net_map={str(k): str(v) for k, v in net_map.items()},
            boundary=_spec_boundary(where, spec.get("boundary")),
            name=name or where,
        )


def circuit_selections_from_spec(doc: object) -> list[CircuitSelection]:
    """Parse the JSON document behind ``kct pcb transplant --circuit``."""
    if not isinstance(doc, list):
        raise TransplantError("circuit spec must be a JSON list of selections")
    if not doc:
        raise TransplantError("circuit spec has no selections")
    return [CircuitSelection.from_spec(item, i) for i, item in enumerate(doc)]


@dataclass
class ClippedEnd:
    """A track or arc cut where it crossed a selection boundary."""

    kind: str  # "segment" | "arc"
    src_net: str
    dst_net: str
    layer: str
    point: XY  # the cut, on the boundary
    uuid: str = ""


@dataclass
class OpenEnd:
    """A cut end landing on no selected pad and no kept via."""

    kind: str
    dst_net: str
    layer: str
    point: XY
    uuid: str = ""


@dataclass
class Conflict:
    """Incoming copper closer than the minimum clearance to DST copper on another net."""

    incoming: str  # "segment" | "arc" | "via"
    incoming_net: str
    against: str  # "segment" | "arc" | "via" | "pad"
    against_net: str
    against_ref: str  # the DST item's uuid, or "REF/PAD"
    against_at: XY
    layer: str  # a layer both items share
    clearance: float  # edge to edge; negative means overlap
    required: float


@dataclass
class EndpointMismatch:
    """An incoming copper end landing on a DST pad whose net is not the mapped one."""

    pad: str  # "REF/PAD"
    expected: str
    found: str
    incoming: str
    point: XY
    uuid: str = ""


def _pt(p: XY) -> list[float]:
    return [round(p[0], 6), round(p[1], 6)]


@dataclass
class SelectionReport:
    """What one selection brings, and everything found wrong with it."""

    name: str
    footprints: list[str]
    net_map: dict[str, str]
    boundary: Box
    added_tracks: int = 0
    added_vias: int = 0
    clipped: list[ClippedEnd] = field(default_factory=list)
    left_open: list[OpenEnd] = field(default_factory=list)
    conflicts: list[Conflict] = field(default_factory=list)
    mismatches: list[EndpointMismatch] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "footprints": list(self.footprints),
            "net_map": dict(self.net_map),
            "boundary": list(self.boundary),
            "added_tracks": self.added_tracks,
            "added_vias": self.added_vias,
            "clipped": [
                {
                    "kind": c.kind,
                    "src_net": c.src_net,
                    "dst_net": c.dst_net,
                    "layer": c.layer,
                    "point": _pt(c.point),
                    "uuid": c.uuid,
                }
                for c in self.clipped
            ],
            "left_open": [
                {
                    "kind": o.kind,
                    "dst_net": o.dst_net,
                    "layer": o.layer,
                    "point": _pt(o.point),
                    "uuid": o.uuid,
                }
                for o in self.left_open
            ],
            "conflicts": [
                {
                    "incoming": c.incoming,
                    "incoming_net": c.incoming_net,
                    "against": c.against,
                    "against_net": c.against_net,
                    "against_ref": c.against_ref,
                    "against_at": _pt(c.against_at),
                    "layer": c.layer,
                    "clearance": round(c.clearance, 6),
                    "required": c.required,
                }
                for c in self.conflicts
            ],
            "mismatches": [
                {
                    "pad": m.pad,
                    "expected": m.expected,
                    "found": m.found,
                    "incoming": m.incoming,
                    "point": _pt(m.point),
                    "uuid": m.uuid,
                }
                for m in self.mismatches
            ],
        }


@dataclass
class CircuitTransplantResult:
    """What a circuit transplant would do or did, per selection."""

    selections: list[SelectionReport]

    @property
    def clipped(self) -> list[ClippedEnd]:
        return [c for s in self.selections for c in s.clipped]

    @property
    def left_open(self) -> list[OpenEnd]:
        return [o for s in self.selections for o in s.left_open]

    @property
    def conflicts(self) -> list[Conflict]:
        return [c for s in self.selections for c in s.conflicts]

    @property
    def mismatches(self) -> list[EndpointMismatch]:
        return [m for s in self.selections for m in s.mismatches]

    def to_dict(self) -> dict:
        return {"selections": [s.to_dict() for s in self.selections]}


@dataclass
class _Piece:
    """One copper item a selection takes: a clipped deep copy of the SRC node."""

    node: SExp
    kind: str
    dst_net: str
    src_uuid: str
    source: SExp  # Original node, including on older boards without a UUID.
    span: tuple[float, float]  # Retained parameter interval on that source item.
    layers: frozenset[str]
    points: list[XY]  # centreline polyline; a via is its centre twice
    width: float  # track width, or a via's diameter
    cut: list[XY]  # the ends clipping created
    bbox: Box  # of the copper, half-width included
    selection: CircuitSelection
    arc_geometry: tuple[float, float, float, float, float] | None = None  # cx, cy, r, start, sweep

    def touches_same_source(self, other: _Piece) -> bool:
        """Do two cuts of the same segment, arc or via share physical copper?"""
        if max(self.span[0], other.span[0]) <= min(self.span[1], other.span[1]):
            return True
        # On one straight line or circle, disjoint intervals are closest at
        # their ends. Both cuts have the source width and rounded end caps.
        distance = min(
            math.dist(a, b)
            for a in (self.points[0], self.points[-1])
            for b in (other.points[0], other.points[-1])
        )
        # Subtracting board coordinates can round an exact tangency up.
        return distance <= self.width or math.isclose(
            distance, self.width, abs_tol=1e-12, rel_tol=1e-12
        )

    def touches(self, other: _Piece) -> bool:
        """Whether the copper retained in the two selections touches."""
        if self.source is other.source:
            return self.touches_same_source(other)
        if self.layers.isdisjoint(other.layers) or not _near(self.bbox, other.bbox, _GEOM_EPS):
            return False
        if self.arc_geometry is not None:
            from kicad_tools.validate.rules.clearance import (
                _arc_arc_distance,
                _segment_arc_distance,
            )

            if other.arc_geometry is not None:
                distance = _arc_arc_distance(self.arc_geometry, other.arc_geometry)[0]
            else:
                distance = _segment_arc_distance(
                    *other.points[0], *other.points[-1], self.arc_geometry
                )[0]
        elif other.arc_geometry is not None:
            return other.touches(self)
        else:
            distance = segment_to_segment_distance(
                *self.points[0], *self.points[-1], *other.points[0], *other.points[-1]
            )
        reach = (self.width + other.width) / 2
        return distance <= reach or math.isclose(distance, reach, abs_tol=1e-12, rel_tol=1e-12)


@dataclass
class _DstCopper:
    kind: str
    net: str
    layers: frozenset[str]
    points: list[XY]
    width: float
    ref: str
    at: XY
    bbox: Box


def _inside(p: XY, box: Box) -> bool:
    return box[0] <= p[0] <= box[2] and box[1] <= p[1] <= box[3]


def _bbox(points: Sequence[XY], pad: float = 0.0) -> Box:
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    return (min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad)


def _near(a: Box, b: Box, margin: float) -> bool:
    return (
        a[0] <= b[2] + margin
        and b[0] <= a[2] + margin
        and a[1] <= b[3] + margin
        and b[1] <= a[3] + margin
    )


def _item_net(pcb: PCB, net_number: int, net_name: str) -> str:
    """An item's net by name, resolved from its number when the node carries none."""
    return net_name or (pcb.nets[net_number].name if net_number in pcb.nets else "")


def _track_layers(layer: str) -> frozenset[str]:
    return frozenset({layer}) - {""}


def _shared_layer(layers: frozenset[str]) -> str:
    order = {name: i for i, name in enumerate(COPPER_LAYER_ORDER)}
    return min(layers, key=lambda n: (order.get(n, len(order)), n))


def _clip_segment(a: XY, b: XY, box: Box) -> tuple[float, float] | None:
    """Liang-Barsky: the parameter span of ``a``-``b`` that lies inside ``box``."""
    dx, dy = b[0] - a[0], b[1] - a[1]
    t0, t1 = 0.0, 1.0
    for p, q in (
        (-dx, a[0] - box[0]),
        (dx, box[2] - a[0]),
        (-dy, a[1] - box[1]),
        (dy, box[3] - a[1]),
    ):
        if p == 0:
            if q < 0:
                return None
            continue
        r = q / p
        if p < 0:
            if r > t1:
                return None
            if r > t0:
                t0 = r
        else:
            if r < t0:
                return None
            if r < t1:
                t1 = r
    return (t0, t1) if t0 <= t1 else None


def _lerp(a: XY, b: XY, t: float) -> XY:
    return (a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1]))


def _arc_point(circle: _Circle, t: float) -> XY:
    (cx, cy), radius, a0, sweep = circle
    angle = a0 + sweep * t
    return (cx + radius * math.cos(angle), cy + radius * math.sin(angle))


def _arc_crossings(circle: _Circle, box: Box) -> list[float]:
    """Parameters (0..1 along the arc) where it meets the boundary of ``box``."""
    (cx, cy), radius, a0, sweep = circle
    x0, y0, x1, y1 = box

    def param(x: float, y: float) -> float:
        angle = math.atan2(y - cy, x - cx)
        if sweep > 0:
            return ((angle - a0) % math.tau) / sweep
        return ((a0 - angle) % math.tau) / -sweep

    ts: list[float] = []
    for x in (x0, x1):
        d = x - cx
        if abs(d) <= radius:
            h = math.sqrt(max(radius * radius - d * d, 0.0))
            ts += [param(x, y) for y in (cy - h, cy + h) if y0 - _GEOM_EPS <= y <= y1 + _GEOM_EPS]
    for y in (y0, y1):
        d = y - cy
        if abs(d) <= radius:
            h = math.sqrt(max(radius * radius - d * d, 0.0))
            ts += [param(x, y) for x in (cx - h, cx + h) if x0 - _GEOM_EPS <= x <= x1 + _GEOM_EPS]
    out: list[float] = []
    for t in sorted(ts):
        if _PARAM_EPS < t < 1 - _PARAM_EPS and (not out or t - out[-1] > _PARAM_EPS):
            out.append(t)
    return out


def _arc_spans(circle: _Circle, box: Box) -> list[tuple[float, float]]:
    """The parameter intervals of the arc that lie inside ``box``, in order.

    An excursion shorter than :data:`_MIN_PIECE_LENGTH_MM` (an arc merely
    tangent to an edge) does not split the span or count as leaving it.
    """
    _, radius, _, sweep = circle
    breaks = [0.0, *_arc_crossings(circle, box), 1.0]
    spans: list[tuple[float, float]] = []
    for ta, tb in zip(breaks, breaks[1:], strict=False):
        if not _inside(_arc_point(circle, (ta + tb) / 2), box):
            continue
        if spans and radius * abs(sweep) * (ta - spans[-1][1]) < _MIN_PIECE_LENGTH_MM:
            spans[-1] = (spans[-1][0], tb)
        else:
            spans.append((ta, tb))
    return spans


def _arc_polyline(circle: _Circle, ta: float, tb: float) -> list[XY]:
    """The arc between parameters ``ta`` and ``tb`` as a polyline of known sagitta."""
    (cx, cy), radius, a0, sweep = circle
    span = abs(sweep) * (tb - ta)
    step = 4 * math.asin(math.sqrt(min(_ARC_CHORD_ERROR_MM / (2 * radius), 0.5)))
    count = max(1, math.ceil(span / step))
    return [
        (cx + radius * math.cos(a0 + sweep * t), cy + radius * math.sin(a0 + sweep * t))
        for t in (ta + (tb - ta) * i / count for i in range(count + 1))
    ]


def _set_point(node: SExp | None, p: XY) -> None:
    if node is not None:
        node.set_value(0, p[0])
        node.set_value(1, p[1])


def _select_copper(
    src: PCB, sel: CircuitSelection, copper: list[str], report: SelectionReport
) -> list[_Piece]:
    """The SRC copper inside ``sel.boundary`` on the mapped nets, clipped, as pieces."""
    box = sel.boundary
    pieces: list[_Piece] = []
    nodes_by_net = _copper_nodes(src, set(sel.net_map))
    for src_net in sorted(sel.net_map):
        dst_net = sel.net_map[src_net]
        for node in nodes_by_net[src_net]:
            if node.name == "via":
                via = Via.from_sexp(node)
                if not _inside(via.position, box):
                    continue
                center = [via.position, via.position]
                pieces.append(
                    _Piece(
                        copy.deepcopy(node),
                        "via",
                        dst_net,
                        via.uuid,
                        node,
                        (0.0, 1.0),
                        via_layers(via.layers, copper),
                        center,
                        via.size,
                        [],
                        _bbox(center, via.size / 2),
                        sel,
                    )
                )
                continue
            if node.name == "arc":
                arc = Arc.from_sexp(node)
                circle = arc.circular_geometry()
                (cx, cy), radius, start, sweep = circle
                for ta, tb in _arc_spans(circle, box):
                    if arc.length * (tb - ta) < _MIN_PIECE_LENGTH_MM:
                        continue
                    pa, pb = _arc_point(circle, ta), _arc_point(circle, tb)
                    clipped = ([pa] if ta > _PARAM_EPS else []) + (
                        [pb] if tb < 1 - _PARAM_EPS else []
                    )
                    for p in clipped:
                        report.clipped.append(
                            ClippedEnd("arc", src_net, dst_net, arc.layer, p, arc.uuid)
                        )
                    points = _arc_polyline(circle, ta, tb)
                    pieces.append(
                        _Piece(
                            _clipped_copy(node, clipped, pa, pb, _arc_point(circle, (ta + tb) / 2)),
                            "arc",
                            dst_net,
                            arc.uuid,
                            node,
                            (ta, tb),
                            _track_layers(arc.layer),
                            points,
                            arc.width,
                            clipped,
                            # Enclose the true sweep between the polyline's vertices.
                            _bbox(points, arc.width / 2 + _ARC_CHORD_ERROR_MM),
                            sel,
                            arc_geometry=(cx, cy, radius, start + ta * sweep, (tb - ta) * sweep),
                        )
                    )
                continue
            seg = Segment.from_sexp(node)
            span = _clip_segment(seg.start, seg.end, box)
            if span is None:
                continue
            t0, t1 = span
            pa, pb = _lerp(seg.start, seg.end, t0), _lerp(seg.start, seg.end, t1)
            if math.hypot(pb[0] - pa[0], pb[1] - pa[1]) < _MIN_PIECE_LENGTH_MM:
                continue
            clipped = ([pa] if t0 > _PARAM_EPS else []) + ([pb] if t1 < 1 - _PARAM_EPS else [])
            for p in clipped:
                report.clipped.append(
                    ClippedEnd("segment", src_net, dst_net, seg.layer, p, seg.uuid)
                )
            points = [pa, pb]
            pieces.append(
                _Piece(
                    _clipped_copy(node, clipped, pa, pb),
                    "segment",
                    dst_net,
                    seg.uuid,
                    node,
                    span,
                    _track_layers(seg.layer),
                    points,
                    seg.width,
                    clipped,
                    _bbox(points, seg.width / 2),
                    sel,
                )
            )
    return pieces


def _clipped_copy(node: SExp, clipped: list[XY], start: XY, end: XY, mid: XY | None = None) -> SExp:
    """A deep copy of a track node, its endpoints moved to where it was cut."""
    new = copy.deepcopy(node)
    if clipped:
        _set_point(new.find("start"), start)
        if mid is not None:
            _set_point(new.find("mid"), mid)
        _set_point(new.find("end"), end)
    return new


def _dst_pads(dst: PCB, copper: list[str]) -> list[PadShape]:
    """DST's copper pads in file (sheet-absolute) coordinates.

    ``board_pads`` works in the board-relative frame ``PCB`` exposes; the
    boundary, the SRC copper and the inserted nodes are all sheet-absolute,
    so every check here is done in that frame.
    """
    ox, oy = dst.board_origin
    numbered = {(fp.reference, pad.number): pad for fp in dst.footprints for pad in fp.pads}
    out: list[PadShape] = []
    for shape in board_pads(dst, {}, copper):
        net = shape.net
        if not net:
            pad = numbered.get((shape.ref, shape.number))
            if pad is not None and pad.net_number in dst.nets:
                net = dst.nets[pad.net_number].name
        out.append(replace(shape, net=net, center=(shape.center[0] + ox, shape.center[1] + oy)))
    return out


def _dst_copper(dst: PCB, copper: list[str]) -> list[_DstCopper]:
    """DST's tracks, arcs and vias, read from the tree so they are in file coordinates."""
    out: list[_DstCopper] = []
    for node in dst._sexp.children:
        if node.is_atom or node.name not in _COPPER_TAGS:
            continue
        net = _node_net(node, dst)
        item: _DstCopper
        if node.name == "via":
            via = Via.from_sexp(node)
            points = [via.position, via.position]
            item = _DstCopper(
                "via",
                net,
                via_layers(via.layers, copper),
                points,
                via.size,
                via.uuid,
                via.position,
                _bbox(points, via.size / 2),
            )
        elif node.name == "arc":
            arc = Arc.from_sexp(node)
            points = arc.centerline_points(_ARC_CHORD_ERROR_MM)
            item = _DstCopper(
                "arc",
                net,
                _track_layers(arc.layer),
                points,
                arc.width,
                arc.uuid,
                arc.start,
                _bbox(points, arc.width / 2),
            )
        else:
            seg = Segment.from_sexp(node)
            points = [seg.start, seg.end]
            item = _DstCopper(
                "segment",
                net,
                _track_layers(seg.layer),
                points,
                seg.width,
                seg.uuid,
                seg.start,
                _bbox(points, seg.width / 2),
            )
        out.append(item)
    return out


def _polyline_distance(a: Sequence[XY], b: Sequence[XY]) -> float:
    best = math.inf
    for (ax, ay), (bx, by) in zip(a, a[1:], strict=False):
        for (cx, cy), (dx, dy) in zip(b, b[1:], strict=False):
            d = segment_to_segment_distance(ax, ay, bx, by, cx, cy, dx, dy)
            if d < best:
                best = d
                if best == 0.0:
                    return best
    return best


def _pad_reach(pad: PadShape) -> float:
    return math.hypot(*pad.size) / 2


def _check_open_ends(
    pieces: Sequence[_Piece],
    sel: CircuitSelection,
    pads: Sequence[PadShape],
    report: SelectionReport,
) -> None:
    refs = set(sel.footprints)
    own_pads = [p for p in pads if p.ref in refs]
    vias = [p for p in pieces if p.kind == "via"]
    for piece in pieces:
        for p in piece.cut:
            on_pad = any(
                pad.net == piece.dst_net
                and pad.layers & piece.layers
                and pad.distance_to_point(p) <= LANDING_TOLERANCE_MM
                for pad in own_pads
            )
            on_via = any(
                v.layers & piece.layers
                and math.hypot(p[0] - v.points[0][0], p[1] - v.points[0][1])
                <= v.width / 2 + LANDING_TOLERANCE_MM
                for v in vias
            )
            if not (on_pad or on_via):
                report.left_open.append(
                    OpenEnd(
                        piece.kind, piece.dst_net, _shared_layer(piece.layers), p, piece.src_uuid
                    )
                )


def _check_landings(
    pieces: Sequence[_Piece], pads: Sequence[PadShape], report: SelectionReport
) -> None:
    """Report each pad an incoming end lands on despite the net, once per pad and point."""
    seen: set[tuple[str, XY]] = set()
    for piece in pieces:
        ends = [piece.points[0]] if piece.kind == "via" else [piece.points[0], piece.points[-1]]
        for p in dict.fromkeys(ends):
            for pad in pads:
                if pad.net == piece.dst_net or not pad.layers & piece.layers:
                    continue
                if math.hypot(p[0] - pad.center[0], p[1] - pad.center[1]) > (
                    _pad_reach(pad) + LANDING_TOLERANCE_MM
                ):
                    continue
                key = (f"{pad.ref}/{pad.number}", p)
                if pad.distance_to_point(p) <= LANDING_TOLERANCE_MM and key not in seen:
                    seen.add(key)
                    report.mismatches.append(
                        EndpointMismatch(
                            key[0], piece.dst_net, pad.net, piece.kind, p, piece.src_uuid
                        )
                    )


def _check_piece_ownership(pieces: Sequence[_Piece]) -> None:
    for i, j in candidate_pairs([piece.bbox for piece in pieces], _GEOM_EPS):
        first, second = pieces[i], pieces[j]
        if first.selection is second.selection or first.dst_net == second.dst_net:
            continue
        if first.touches(second):
            first_owner = first.selection.name or ", ".join(first.selection.footprints)
            second_owner = second.selection.name or ", ".join(second.selection.footprints)
            items = f"{second.kind} {second.src_uuid or second.points[0]}"
            if first.source is not second.source:
                items = f"{first.kind} {first.src_uuid or first.points[0]} and {items}"
            raise TransplantError(
                f"selections {first_owner!r} and {second_owner!r} assign overlapping SRC "
                f"{items} to {first.dst_net} and {second.dst_net}"
            )


def _check_conflicts(
    pieces: Sequence[_Piece],
    dst_copper: Sequence[_DstCopper],
    pads: Sequence[PadShape],
    min_clearance: float,
    report: SelectionReport,
) -> None:
    for piece in pieces:
        for item in dst_copper:
            if item.net == piece.dst_net or not item.layers & piece.layers:
                continue
            if not _near(piece.bbox, item.bbox, min_clearance):
                continue
            gap = _polyline_distance(piece.points, item.points) - piece.width / 2 - item.width / 2
            if gap < min_clearance - _GEOM_EPS:
                report.conflicts.append(
                    Conflict(
                        piece.kind,
                        piece.dst_net,
                        item.kind,
                        item.net,
                        item.ref,
                        item.at,
                        _shared_layer(piece.layers & item.layers),
                        gap,
                        min_clearance,
                    )
                )
        for pad in pads:
            if pad.net == piece.dst_net or not pad.layers & piece.layers:
                continue
            if not _near(piece.bbox, _bbox([pad.center]), _pad_reach(pad) + min_clearance):
                continue
            gap = (
                min(
                    pad.distance_to_segment(a, b)
                    for a, b in zip(piece.points, piece.points[1:], strict=False)
                )
                - piece.width / 2
            )
            if gap < min_clearance - _GEOM_EPS:
                report.conflicts.append(
                    Conflict(
                        piece.kind,
                        piece.dst_net,
                        "pad",
                        pad.net,
                        f"{pad.ref}/{pad.number}",
                        pad.center,
                        _shared_layer(piece.layers & pad.layers),
                        gap,
                        min_clearance,
                    )
                )


def _footprints_by_ref(pcb: PCB) -> dict[str, Footprint]:
    return {fp.reference: fp for fp in pcb.footprints}


def _sheet_pad_position(pcb: PCB, ref: str, number: str) -> XY | None:
    """A pad's position in file coordinates (``get_pad_position`` is board-relative)."""
    pos = pcb.get_pad_position(ref, number)
    if pos is None:
        return None
    return (pos[0] + pcb.board_origin[0], pos[1] + pcb.board_origin[1])


def _check_selection_refs(src: PCB, dst: PCB, selections: Sequence[CircuitSelection]) -> None:
    for sel in selections:
        for label, pcb in (("SRC", src), ("DST", dst)):
            missing = [r for r in sel.footprints if pcb.get_footprint(r) is None]
            if missing:
                raise TransplantError(
                    f"{sel.name}: footprint(s) not found in {label}: {', '.join(missing)}"
                )
        missing = sorted(n for n in sel.net_map if _net_by_name(src, n) is None)
        if missing:
            raise TransplantError(f"{sel.name}: net(s) not found in SRC: {', '.join(missing)}")
        missing = sorted(n for n in set(sel.net_map.values()) if _net_by_name(dst, n) is None)
        if missing:
            raise TransplantError(f"{sel.name}: net(s) not found in DST: {', '.join(missing)}")


def _check_selection_pads(src: PCB, dst: PCB, selections: Sequence[CircuitSelection]) -> None:
    """Listed footprints only: same pads, same positions, nets agreeing under ``net_map``."""
    src_fps, dst_fps = _footprints_by_ref(src), _footprints_by_ref(dst)
    bad: list[str] = []
    for sel in selections:
        for ref in sel.footprints:
            spads = {p.number: p for p in src_fps[ref].pads}
            dpads = {p.number: p for p in dst_fps[ref].pads}
            for num in sorted(set(spads) | set(dpads)):
                key = f"{sel.name}: {ref}/{num}"
                if num not in spads:
                    bad.append(f"{key} missing in SRC")
                    continue
                if num not in dpads:
                    bad.append(f"{key} missing in DST")
                    continue
                s_net = _item_net(src, spads[num].net_number, spads[num].net_name)
                d_net = _item_net(dst, dpads[num].net_number, dpads[num].net_name)
                expected = sel.net_map.get(s_net)
                if expected is not None and d_net != expected:
                    bad.append(
                        f"{key}: SRC net {s_net} maps to {expected} but the DST pad is on "
                        f"{d_net or '<no net>'}"
                    )
                a, b = _sheet_pad_position(src, ref, num), _sheet_pad_position(dst, ref, num)
                if (
                    a is not None
                    and b is not None
                    and math.hypot(a[0] - b[0], a[1] - b[1]) > PAD_TOLERANCE_MM
                ):
                    bad.append(f"{key} SRC ({a[0]:g}, {a[1]:g}) vs DST ({b[0]:g}, {b[1]:g})")
    if bad:
        raise TransplantError(
            "selected pads differ between SRC and DST (the placement moved, or the schematic "
            "change is not covered by net_map); refusing:\n  " + "\n  ".join(bad)
        )


@dataclass
class CircuitPlan:
    """What :func:`transplant_circuit` will insert, fully checked, before DST is touched."""

    report: CircuitTransplantResult
    pieces: list[_Piece]
    dst_numbers: dict[str, int]

    def apply(self, dst: PCB, *, force: bool = False) -> CircuitTransplantResult:
        """Insert the planned copper into ``dst`` (in memory) and return the report.

        Raises :class:`TransplantError`, before any mutation, when the plan
        found conflicts and ``force`` is not set; the exception's ``report``
        carries them.
        """
        if self.report.conflicts and not force:
            error = TransplantError(_conflicts_message(self.report))
            error.report = self.report
            raise error
        insert_at = len(dst._sexp.children)
        for i, child in enumerate(dst._sexp.children):
            if not child.is_atom and child.name in _COPPER_TAGS:
                insert_at = i + 1
        for piece in self.pieces:
            node = copy.deepcopy(piece.node)
            _renet(node, piece.dst_net, self.dst_numbers[piece.dst_net])
            _refresh_uuid(node)
            dst._sexp.insert(insert_at, node)
            insert_at += 1
        return self.report


def _renet(node: SExp, dst_net: str, number: int) -> None:
    net = node.find("net")
    if net is None:
        return
    if net.get_int(0) is not None:
        net.set_value(0, number)
        if net.get_string(1) is not None:
            net.children[1] = SExp.quoted_atom(dst_net)
    else:  # KiCad 10 name-only form: (net "name")
        net.children[0] = SExp.quoted_atom(dst_net)


def _refresh_uuid(node: SExp) -> None:
    """Give inserted copper a fresh id so it cannot duplicate a DST item's."""
    new = str(uuid.uuid4())
    for tag in ("uuid", "tstamp"):
        if (found := node.find(tag)) is not None:
            found.set_value(0, new)
            return
    child = SExp.list("uuid", new)
    net = node.find("net")
    if net is None:
        node.append(child)
    else:
        node.children.insert(node.children.index(net), child)


def describe_conflict(c: Conflict) -> str:
    what = _KIND_WORD[c.against]
    where = (
        c.against_ref if c.against == "pad" else f"at ({c.against_at[0]:g}, {c.against_at[1]:g})"
    )
    other = c.against_net or "<no net>"
    if c.clearance <= _GEOM_EPS:
        gap = f"overlaps {what} on {other} {where}"
    else:
        gap = f"is {c.clearance:.3f} mm from {what} on {other} {where}"
    return f"{c.layer} {_KIND_WORD[c.incoming]} on {c.incoming_net} {gap} (min {c.required:g} mm)"


def _conflicts_message(report: CircuitTransplantResult) -> str:
    lines = [
        f"{sel.name}: {describe_conflict(c)}" for sel in report.selections for c in sel.conflicts
    ]
    return (
        f"{len(lines)} copper conflict(s) with DST on another net; refusing "
        "(re-run with force to write anyway):\n  " + "\n  ".join(lines)
    )


def plan_circuit(
    src: PCB,
    dst: PCB,
    selections: Sequence[CircuitSelection],
    *,
    min_clearance: float = DEFAULT_MIN_CLEARANCE_MM,
) -> CircuitPlan:
    """Check a circuit transplant and compute its report without touching ``dst``.

    Raises :class:`TransplantError` when a selection names a footprint or net
    missing from either board, when a listed footprint's pads moved or sit on
    a net ``net_map`` does not lead to, when selections assign touching copper
    on a shared layer to different destination nets, or when ``min_clearance``
    is not a finite non-negative number of mm. The report lists conflicts
    with destination copper, clipped tracks, open ends and endpoint mismatches.
    """
    if (
        isinstance(min_clearance, bool)
        or not isinstance(min_clearance, (int, float))
        or not math.isfinite(min_clearance)
        or min_clearance < 0
    ):
        raise TransplantError(
            f"min_clearance must be a finite, non-negative number of mm, got {min_clearance!r}"
        )
    if not selections:
        raise TransplantError("no selections")
    _check_selection_refs(src, dst, selections)
    _check_selection_pads(src, dst, selections)
    copper = [layer.name for layer in dst.copper_layers]
    pads = _dst_pads(dst, copper)
    dst_items = _dst_copper(dst, copper)
    report = CircuitTransplantResult(selections=[])
    pieces: list[_Piece] = []
    for sel in selections:
        sel_report = SelectionReport(
            sel.name, list(sel.footprints), dict(sel.net_map), sel.boundary
        )
        taken = _select_copper(src, sel, copper, sel_report)
        sel_report.added_tracks = sum(p.kind != "via" for p in taken)
        sel_report.added_vias = sum(p.kind == "via" for p in taken)
        _check_open_ends(taken, sel, pads, sel_report)
        _check_landings(taken, pads, sel_report)
        _check_conflicts(taken, dst_items, pads, min_clearance, sel_report)
        report.selections.append(sel_report)
        pieces.extend(taken)
    if len(selections) > 1:
        _check_piece_ownership(pieces)
    dst_numbers: dict[str, int] = {}
    for sel in selections:
        for name in sel.net_map.values():
            number = _net_by_name(dst, name)
            if number is not None:
                dst_numbers[name] = number
    return CircuitPlan(report=report, pieces=pieces, dst_numbers=dst_numbers)


def transplant_circuit(
    src: PCB,
    dst: PCB,
    selections: Sequence[CircuitSelection],
    *,
    min_clearance: float = DEFAULT_MIN_CLEARANCE_MM,
    force: bool = False,
) -> CircuitTransplantResult:
    """Insert the copper of each :class:`CircuitSelection` from ``src`` into ``dst``.

    Mutates ``dst`` in memory (save it to persist); nothing in DST is removed.
    Raises :class:`TransplantError`, before any mutation, for a bad selection
    (see :func:`plan_circuit`) and, unless ``force`` is set, when incoming
    copper comes closer than ``min_clearance`` to DST copper on another net.
    """
    plan = plan_circuit(src, dst, selections, min_clearance=min_clearance)
    return plan.apply(dst, force=force)
