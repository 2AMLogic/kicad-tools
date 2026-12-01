"""Plane-split repair: transfer a signal span to the other outer layer (Issue #11100).

``plane_split`` (``validate/rules/plane_split.py``, Issue #9591) reports a
pour that other nets' tracks cut into several pad-bearing pieces.  Nothing
repaired it: the caller had to pick the signal and place the layer change by
hand, and ``kct route-link`` between the chosen vias left its track ends
0.24-0.27 mm off the via centres.  This module makes the repair from the
board's own geometry, one transfer at a time:

* **Splits** are read with the rule's shared machinery (:func:`zone_pieces`
  over the zone outline, with and without the foreign tracks), so the repair
  and the check count pieces identically.  A zone/layer is a split when it has
  more pad-bearing pieces with the foreign tracks than without.  Foreign
  copper is carved at the clearance the fill will keep from it -- the zone's
  own, or the project's rule for that pair when it is larger -- so a join the
  filler would drop (a neck under the zone's ``min_thickness``) is never
  planned.
* **Candidates** are spans of one foreign net's track on the split layer: a
  plain chain of segments -- no tap, pad or via at an interior node -- whose
  two end nodes each keep a same-net track of their own on that layer.  The
  span's segments come off, a via pair goes on its end nodes (exactly on the
  existing segment endpoints, which keeps every remaining stub and the new
  path centred on its via), and a straight or 45-degree path joins the vias
  on the other outer layer.  Spans are tried shortest first, so the transfer
  kept is the shortest one that joins pieces.  A chain may also start at a
  layer-change via with this one track on the split layer and a single one on
  the other (Issue #11283): the via is then relocated to the span's far end
  with its back track, which is re-routed from the via, pad or branch it is
  anchored to, so no stub is left where the via stood.  A relocated via whose
  end node is too tight slides along its own track to the first point where
  it fits, cutting that segment and keeping its far part as the stub.
* **Gates** before an edit is applied: locked, generator-owned or grouped
  copper is never touched; a differential-pair member is never transferred
  (its coupled length is a signal constraint this repair cannot keep); each
  new via clears every pad, keepout, hole, foreign copper and the board edge
  on every layer it spans; each new path leg clears keepouts, foreign copper
  and the edge on its layer; the split zone/layer has strictly fewer
  pad-bearing pieces after the edit, and no other pour zone/layer has more.
* **Verification** after: the caller's referee scores the edited board
  (native DRC violations and opens; under the CLI also ``kct check``'s own
  rule set) and a transfer that raises any count is put back and reported.
  Without a working referee nothing is edited.

Usage:
    result = repair_plane_splits(pcb, referee=referee)
    pcb.save("board-fixed.kicad_pcb")
"""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import numpy as np
from shapely.geometry import LineString, Point, Polygon  # type: ignore[import-untyped]
from shapely.ops import unary_union  # type: ignore[import-untyped]
from shapely.validation import make_valid  # type: ignore[import-untyped]

from kicad_tools._shapely import require_shapely
from kicad_tools.core.layers import via_spans_layer
from kicad_tools.core.pcb_item_locks import BoardItemLocks
from kicad_tools.router.board_clearance_rules import (
    BoardClearanceRules,
    ItemProps,
    pad_clearance_override,
)
from kicad_tools.router.board_clearance_rules import item_props_for_type as _props
from kicad_tools.validate.rules.base import drc_clear
from kicad_tools.validate.rules.clearance import _pad_polygon
from kicad_tools.validate.rules.dangling_copper import _segment_copper
from kicad_tools.validate.rules.plane_split import (
    _Group,
    _Item,
    _keepout_covers,
    _layers_of,
    collect_copper_items,
    keepout_geometry,
    zone_pieces,
)

from ..sexp import SExp
from .repair_redundant_copper import _pair_partners

if TYPE_CHECKING:
    from kicad_tools.manufacturers.base import DesignRules
    from kicad_tools.schema.pcb import PCB, Segment, Via, Zone

Point2 = tuple[float, float]
ZoneKey = tuple[str, str]
EdgeKey = tuple[Point2, Point2, float]
#: ``(category -> count)`` for one board, or ``None`` when it cannot run.
Referee = Callable[["PCB"], Mapping[str, int] | None]

RULE_ID = "plane_split"
#: The outer-layer pair a transfer moves copper between (a through via).
OUTER_LAYERS: tuple[str, str] = ("F.Cu", "B.Cu")
#: Longest span considered, in mm.
DEFAULT_MAX_SPAN_MM = 15.0
#: Transfers one run keeps at most.
DEFAULT_MAX_TRANSFERS = 8
#: Referee-rejected candidates tried per split and round before it is left alone
#: (a rejected candidate is not tried again in the same run).
REFEREE_TRIES = 4
#: Most segments in one span.
_MAX_SPAN_SEGMENTS = 12
#: Step (mm) at which a via crowded off a chain node slides along its own
#: track looking for room: finer than any clearance the via gate applies.
_SLIDE_STEP_MM = 0.1
#: Most candidates whose piece count is evaluated per split and round.
_MAX_PIECE_CHECKS = 200
#: Node identity (mm): the board's 1 nm grid.
_NODE_TOL = 1e-6
#: Slack (mm) for a ring that only grazes something it must not touch.
_TOUCH_TOL = 1e-9
#: Via size / drill used when neither the board nor the profile shows one (mm).
_DEFAULT_VIA = (0.6, 0.3)

# Refusal tiers: the candidate that got furthest names why a split was left alone.
_TIER_GATE, _TIER_PIECES, _TIER_REFEREE = 0, 1, 2


@dataclass(frozen=True)
class _Cut:
    """The far end of the segment a slid via lands inside, and that segment's width.

    The part beyond the via stays on the split layer as the start of the
    remaining stub.
    """

    far: Point2
    width: float


@dataclass(frozen=True)
class TransferSpan:
    """One candidate transfer: what comes off the split layer and what replaces it.

    ``removed`` holds every segment of the span, copper duplicates included (a
    board may carry two segments on the same line).  ``new_vias`` are the end
    nodes that need a via; an end node that already has a same-net through via
    keeps it.  ``path`` is the replacement centreline on ``target_layer``,
    from ``via_a`` to ``via_b`` through the via centres.

    ``removed_vias`` marks a relocation (Issue #11283): the span starts at a
    layer-change via with this one track on ``layer`` and one on
    ``target_layer``, and the via comes off together with the span and that
    back track (also in ``removed``).  The via goes back on at ``via_b``
    unless that node already has a same-net through via, which then serves
    (Issue #11330); ``path`` then runs on ``target_layer`` from ``via_a``, the
    via, pad or branch the back track was anchored to, so ``via_a`` is only a
    path end.

    ``cut`` is set when the via lands inside the span's last segment instead
    of on its end node (a crowded node the via slid past): the whole segment
    is in ``removed`` and the part from ``via_b`` to ``cut.far`` goes back on
    ``layer`` as the start of the remaining stub.
    """

    net_number: int
    net_name: str
    layer: str
    target_layer: str
    removed: tuple[Segment, ...]
    removed_mm: float
    via_a: Point2
    via_b: Point2
    new_vias: tuple[Point2, ...]
    via_size: float
    via_drill: float
    width: float
    path: tuple[Point2, ...]
    removed_vias: tuple[Via, ...] = ()
    cut: _Cut | None = None

    @property
    def new_mm(self) -> float:
        return sum(math.dist(a, b) for a, b in zip(self.path, self.path[1:], strict=False))

    def describe(self) -> str:
        net = self.net_name or "unassigned"
        if self.removed_vias:
            moved = self.removed_vias[0].position
            return (
                f"[{net}] via relocation, {len(self.removed)} segment(s) / {self.removed_mm:.3f} mm, "
                f"via ({moved[0]:.3f}, {moved[1]:.3f}) to ({self.via_b[0]:.3f}, {self.via_b[1]:.3f}), "
                f"its {self.layer} track onto {self.target_layer} from "
                f"({self.via_a[0]:.3f}, {self.via_a[1]:.3f})"
            )
        return (
            f"[{net}] span, {len(self.removed)} segment(s) / {self.removed_mm:.3f} mm, "
            f"{self.layer} -> {self.target_layer} between ({self.via_a[0]:.3f}, {self.via_a[1]:.3f}) "
            f"and ({self.via_b[0]:.3f}, {self.via_b[1]:.3f})"
        )


@dataclass
class _Relocation:
    """The layer-change via a span starts at, and the back track it takes along."""

    via: Via
    #: The back track's plain segments on the target layer, from the via back
    #: to its anchor.
    tail: tuple[Segment, ...]
    #: The first via, pad or branch the back track reaches away from the
    #: relocated via.  The replacement path starts here.
    anchor: Point2


@dataclass
class PlaneSplitAction:
    """Record of one applied (or, in a dry run, predicted) transfer."""

    action: str = "transfer_to_layer"
    net_name: str = ""
    zone_net: str = ""
    layer: str = ""
    target_layer: str = ""
    detail: str = ""
    removed: list[str] = field(default_factory=list)
    removed_vias: list[str] = field(default_factory=list)
    added_segments: list[dict[str, Any]] = field(default_factory=list)
    added_vias: list[dict[str, Any]] = field(default_factory=list)
    pieces_before: int = 0
    pieces_after: int = 0
    removed_mm: float = 0.0
    added_mm: float = 0.0
    staircase_cleanup: list[dict[str, Any]] = field(default_factory=list)

    def __str__(self) -> str:
        return self.detail

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "net": self.net_name,
            "zone_net": self.zone_net,
            "layer": self.layer,
            "target_layer": self.target_layer,
            "detail": self.detail,
            "removed": list(self.removed),
            "removed_vias": list(self.removed_vias),
            "added_segments": [dict(s) for s in self.added_segments],
            "added_vias": [dict(v) for v in self.added_vias],
            "pieces_before": self.pieces_before,
            "pieces_after": self.pieces_after,
            "removed_mm": round(self.removed_mm, 4),
            "added_mm": round(self.added_mm, 4),
            "staircase_cleanup": self.staircase_cleanup,
        }


@dataclass
class PlaneSplitUnrepaired:
    """A split no transfer could clear, and why."""

    zone_net: str
    layer: str
    reason: str
    detail: str = ""
    pieces: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "zone_net": self.zone_net,
            "layer": self.layer,
            "reason": self.reason,
            "detail": self.detail,
            "pieces": self.pieces,
        }


@dataclass
class PlaneSplitPieces:
    """Pad-bearing pieces of one split zone/layer before and after the run.

    ``anchors_*`` lists the contacts (pads and vias) of each piece, so a
    report can show how many separated contacts a transfer joined.
    """

    zone_net: str
    layer: str
    before: int
    after: int
    anchors_before: list[list[str]] = field(default_factory=list)
    anchors_after: list[list[str]] = field(default_factory=list)

    @property
    def improved(self) -> bool:
        return self.after < self.before

    def to_dict(self) -> dict[str, Any]:
        return {
            "zone_net": self.zone_net,
            "layer": self.layer,
            "before": self.before,
            "after": self.after,
            "contacts_before": [len(a) for a in self.anchors_before],
            "contacts_after": [len(a) for a in self.anchors_after],
            "anchors_before": [sorted(a) for a in self.anchors_before],
            "anchors_after": [sorted(a) for a in self.anchors_after],
        }


@dataclass
class PlaneSplitResult:
    """What one repair run found, kept and left alone."""

    total_splits: int = 0
    repaired: int = 0
    actions: list[PlaneSplitAction] = field(default_factory=list)
    unrepaired: list[PlaneSplitUnrepaired] = field(default_factory=list)
    pieces: list[PlaneSplitPieces] = field(default_factory=list)
    refused_reason: str | None = None
    referee_before: dict[str, int] | None = None
    referee_after: dict[str, int] | None = None

    @property
    def changed(self) -> bool:
        return bool(self.actions)

    @property
    def splits_remaining(self) -> int:
        """Split zone/layers that still have more pieces than their tracks allow."""
        return len(self.unrepaired)

    def refuse(self, reason: str, detail: str) -> None:
        """Report the input state when no verified edit can be published."""
        self.refused_reason = detail
        self.actions.clear()
        self.repaired = 0
        self.referee_after = self.referee_before
        self.unrepaired = []
        for piece in self.pieces:
            piece.after = piece.before
            piece.anchors_after = piece.anchors_before
            self.unrepaired.append(
                PlaneSplitUnrepaired(piece.zone_net, piece.layer, reason, detail, piece.before)
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_splits": self.total_splits,
            "repaired": self.repaired,
            "changed": self.changed,
            "splits_remaining": self.splits_remaining,
            "refused_reason": self.refused_reason,
            "actions": [a.to_dict() for a in self.actions],
            "unrepaired": [u.to_dict() for u in self.unrepaired],
            "pieces": [p.to_dict() for p in self.pieces],
            "referee_before": self.referee_before,
            "referee_after": self.referee_after,
        }


# ---------------------------------------------------------------------------
# Small geometry helpers
# ---------------------------------------------------------------------------


def _r(p: Point2) -> Point2:
    return (round(p[0], 6), round(p[1], 6))


def _edge_key(a: Point2, b: Point2, width: float) -> EdgeKey:
    lo, hi = sorted((_r(a), _r(b)))
    return (lo, hi, round(width, 6))


def _edge_other(edge: EdgeKey, node: Point2) -> Point2:
    return edge[1] if edge[0] == node else edge[0]


def _edge_len(edge: EdgeKey) -> float:
    return math.dist(edge[0], edge[1])


def _opposite(layer: str) -> str | None:
    return {"F.Cu": "B.Cu", "B.Cu": "F.Cu"}.get(layer)


def _near(
    geom: Any, minx: float, miny: float, maxx: float, maxy: float, reach: float = 0.0
) -> bool:
    g_minx, g_miny, g_maxx, g_maxy = geom.bounds
    return not (
        g_maxx + reach < minx
        or maxx + reach < g_minx
        or g_maxy + reach < miny
        or maxy + reach < g_miny
    )


def _anchor_lists(pieces: Sequence[_Group]) -> list[list[str]]:
    return [sorted(g.anchors) for g in pieces]


def _regressed(score: Mapping[str, int], baseline: Mapping[str, int]) -> dict[str, int]:
    return {
        k: score.get(k, 0) - baseline.get(k, 0)
        for k in sorted(set(score) | set(baseline))
        if score.get(k, 0) > baseline.get(k, 0)
    }


def _regressed_reason(rises: Mapping[str, int]) -> str:
    return "referee rejected (" + ", ".join(f"{k} +{n}" for k, n in rises.items()) + ")"


# ---------------------------------------------------------------------------
# Board state
# ---------------------------------------------------------------------------


@dataclass
class _PadRef:
    poly: Any
    net_number: int
    label: str
    drill: float
    props: ItemProps
    clearance: float | None


@dataclass
class _Hole:
    centre: Point2
    diameter: float
    props: ItemProps
    label: str


@dataclass
class _Graph:
    """One net's track on one layer: de-duplicated edges and what sits on a node."""

    edges: dict[EdgeKey, list[Segment]]
    adj: dict[Point2, list[tuple[EdgeKey, Point2]]]
    vias_at: dict[Point2, list[Via]]
    pads_at: dict[Point2, list[str]]


class _Planner:
    """Read the board's splits, gate candidate transfers, and apply or put them back."""

    def __init__(
        self,
        pcb: PCB,
        *,
        clearances: BoardClearanceRules | None,
        design_rules: DesignRules | None,
        max_span_mm: float,
    ) -> None:
        self.pcb = pcb
        self.rules = clearances or BoardClearanceRules()
        self.design_rules = design_rules
        self.max_span_mm = max_span_mm
        self.reload()

    # -- state ---------------------------------------------------------------

    def reload(self) -> None:
        pcb = self.pcb
        self.names = {n.number: n.name for n in pcb.nets.values() if n.name}
        self.by_number = {v: k for k, v in self.names.items()}
        self.copper_layers = [layer.name for layer in pcb.copper_layers] or list(OUTER_LAYERS)
        self.by_layer = collect_copper_items(pcb, self.copper_layers, self.resolve)
        self._item_wkb: dict[int, str] = {}
        self._segment_wkb: dict[str, str] = {}
        self._anchors: dict[tuple[int, str], list[Any]] = {}
        self._zone_props_cache: dict[int, ItemProps] = {}
        self._carved_cache: dict[tuple[int, int], _Item] = {}
        # Verdicts of via_node_reason: a pure function of the loaded board, so
        # slides over the same node (many walks cross one) answer once.
        self._bounds_cache: dict[str, Any] = {}
        self._via_node_cache: dict[tuple[Point2, int, float, float], str | None] = {}
        self._persistent: set[int] = {
            id(item) for items in self.by_layer.values() for item in items
        }
        self.keepouts = [z for z in pcb.zones if getattr(z, "keepout", None) is not None]
        self.pours = [z for z in pcb.zones if getattr(z, "keepout", None) is None and z.polygon]
        self.outlines: dict[int, Any] = {}
        self._obstacles: dict[str, list[Any]] = {}
        self.locks = BoardItemLocks(pcb._sexp)
        self._segment_nodes = self._nodes_named("segment")
        self._via_nodes = self._nodes_named("via")
        self.pairs = _pair_partners(pcb)
        self.board_dims, self.net_dims = self._via_dimensions()
        self.pads: list[_PadRef] = []
        self.holes: list[_Hole] = []
        self.pad_props: dict[str, ItemProps] = {}
        self.pad_override: dict[str, float | None] = {}
        self._collect_pads_and_holes()
        self.board_poly = self._board_polygon()
        self._graphs: dict[tuple[int, str], _Graph | None] = {}
        self.reach = max(
            0.5,
            self.rules.min_hole_clearance,
            self.rules.min_hole_to_hole,
            *self.rules.class_clearance.values(),
            self.rules.min_clearance or 0.0,
            *(value for rule in self.rules.dru_rules for _kind, value in rule.constraints),
        )

    def _nodes_named(self, name: str) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for node in self.pcb._sexp.children:
            if node.is_atom or node.name != name:
                continue
            uuid_node = node.find("uuid") or node.find("tstamp")
            value = uuid_node.get_string(0) if uuid_node is not None else None
            if value:
                out[value] = node
        return out

    def resolve(self, number: int, name: str) -> int:
        if number == 0 and name:
            return self.by_number.get(name, 0)
        return number

    def net_name(self, number: int) -> str:
        return self.names.get(number, "")

    def zone_key(self, zone: Zone, layer: str) -> ZoneKey:
        number = self.resolve(zone.net_number, zone.net_name)
        return (zone.net_name or f"net {number}", layer)

    def _via_dimensions(self) -> tuple[tuple[float, float], dict[int, tuple[float, float]]]:
        per_net: dict[int, Counter[tuple[float, float]]] = defaultdict(Counter)
        board: Counter[tuple[float, float]] = Counter()
        for via in self.pcb.vias:
            if via.size <= 0 or via.drill <= 0:
                continue
            dims = (via.size, via.drill)
            per_net[self.resolve(via.net_number, via.net_name)][dims] += 1
            board[dims] += 1
        if not board:
            rules = self.design_rules
            if rules is not None:
                return (
                    (
                        max(float(rules.min_via_diameter_mm), _DEFAULT_VIA[0]),
                        max(float(rules.min_via_drill_mm), _DEFAULT_VIA[1]),
                    ),
                    {},
                )
            return _DEFAULT_VIA, {}
        return board.most_common(1)[0][0], {n: c.most_common(1)[0][0] for n, c in per_net.items()}

    def via_dimensions(self, net_number: int) -> tuple[float, float]:
        return self.net_dims.get(net_number, self.board_dims)

    def _collect_pads_and_holes(self) -> None:
        for via in self.pcb.vias:
            if via.drill <= 0:
                continue
            number = self.resolve(via.net_number, via.net_name)
            self.holes.append(
                _Hole(
                    _r(via.position),
                    via.drill,
                    _props(
                        "via",
                        self.net_name(number),
                        plated=True,
                        footprint_ref="",
                        footprint_lib_id="",
                    ),
                    f"via at ({via.position[0]:.2f}, {via.position[1]:.2f})",
                )
            )
        for fp in self.pcb.footprints:
            for pad in fp.pads:
                poly = _pad_polygon(pad, fp)
                if poly is None:
                    continue
                number = self.resolve(pad.net_number, pad.net_name)
                label = f"{fp.reference or '?'}.{pad.number}"
                props = _props(
                    "pad",
                    self.net_name(number),
                    plated=pad.type == "thru_hole",
                    pad_type=pad.type,
                    layer=getattr(fp, "layer", None),
                    footprint_ref=getattr(fp, "reference", None),
                    footprint_lib_id=getattr(fp, "name", None),
                )
                override = pad_clearance_override(fp, pad)
                self.pads.append(_PadRef(poly, number, label, pad.drill, props, override))
                key = poly.wkb_hex
                self.pad_props[key] = props
                self.pad_override[key] = override
                if pad.drill > 0:
                    centre = poly.centroid
                    self.holes.append(
                        _Hole(_r((centre.x, centre.y)), pad.drill, props, f"pad {label} hole")
                    )

    def _board_polygon(self) -> Any | None:
        try:
            outline = self.pcb.get_board_outline()
        except Exception:  # noqa: BLE001 - no edge model: the referee still sees the edge
            return None
        if len(outline) < 3:
            return None
        poly = Polygon(outline)
        return None if (poly.is_empty or not poly.is_valid) else poly

    def outline(self, zone: Zone) -> Any | None:
        key = id(zone)
        if key not in self.outlines:
            poly = None
            if len(zone.polygon) >= 3:
                candidate = Polygon(zone.polygon)
                if not candidate.is_valid:
                    candidate = make_valid(candidate)
                poly = None if candidate.is_empty else candidate
            self.outlines[key] = poly
        return self.outlines[key]

    def obstacles(self, layer: str) -> list[Any]:
        """Copper-pour keepout polygons covering ``layer`` (the rule's own obstacles)."""
        if layer not in self._obstacles:
            geoms = (keepout_geometry(k) for k in self.keepouts if _keepout_covers(k, layer))
            self._obstacles[layer] = [g for g in geoms if g is not None]
        return self._obstacles[layer]

    def _inside_board(self, geom: Any) -> bool:
        if self.board_poly is None:
            return True
        return bool(self.board_poly.buffer(-self.rules.min_edge_clearance).covers(geom))

    # -- pieces ---------------------------------------------------------------

    def _zone_props(self, zone: Zone) -> ItemProps:
        key = id(zone)
        if key not in self._zone_props_cache:
            number = self.resolve(zone.net_number, zone.net_name)
            self._zone_props_cache[key] = ItemProps("Zone", self.net_name(number))
        return self._zone_props_cache[key]

    def item_clearance(self, zone: Zone, item: _Item, layer: str) -> float:
        """What the zone's fill keeps from a foreign item on ``layer``.

        The zone's own clearance, or the project's rule for the pair when that
        is larger -- a custom ``.kicad_dru`` zone rule (Board 03 keeps 0.3 mm
        around its GND pours while the zone says 0.2) carves the fill deeper
        than the zone's own figure, so a neck the zone's figure leaves open
        may never be filled.
        """
        own = max(float(zone.clearance), 0.0)
        return max(
            own, self.rules.clearance(self._zone_props(zone), self._props_of(item, layer), layer)
        )

    def _carved(self, zone: Zone, layer: str, items: Sequence[_Item]) -> list[_Item]:
        """``items`` with every foreign one grown by the clearance the fill keeps from it."""
        net = self.resolve(zone.net_number, zone.net_name)
        out: list[_Item] = []
        for item in items:
            if item.net_number == net:
                out.append(item)
                continue
            key = (id(zone), id(item))
            grown = self._carved_cache.get(key) if id(item) in self._persistent else None
            if grown is None:
                clearance = self.item_clearance(zone, item, layer)
                geom = item.geom.buffer(clearance) if clearance > 0 else item.geom
                grown = _Item(item.kind, geom, item.net_number, item.net_name, item.label)
                if id(item) in self._persistent:
                    self._carved_cache[key] = grown
            out.append(grown)
        return out

    def pieces(self, zone: Zone, layer: str, items: Sequence[_Item] | None = None) -> list[_Group]:
        """The rule's pad-bearing pieces of ``zone`` on ``layer`` (shared ``zone_pieces``).

        Foreign copper is carved at :meth:`item_clearance` -- the zone's own
        clearance unless the project's rules ask for more -- so the pieces are
        the ones KiCad's filler will plot.
        """
        outline = self.outline(zone)
        if outline is None:
            return []
        net = self.resolve(zone.net_number, zone.net_name)
        if items is None:
            items = self.by_layer.get(layer, [])
        return zone_pieces(
            outline, net, self._carved(zone, layer, items), self.obstacles(layer), 0.0
        )

    def splits(self) -> list[tuple[int, Zone, str, list[_Group], int]]:
        """``(index, zone, layer, pieces, pieces without foreign tracks)`` for every split."""
        out = []
        for index, zone in enumerate(self.pours):
            net = self.resolve(zone.net_number, zone.net_name)
            outline = self.outline(zone)
            if net == 0 or outline is None:
                continue
            for layer in _layers_of(zone):
                items = self.by_layer.get(layer, [])
                near = [it for it in items if it.geom.intersects(outline)]
                if not any(it.kind == "track" and it.net_number != net for it in near):
                    continue
                base = self.pieces(
                    zone, layer, [it for it in items if it.kind != "track" or it.net_number == net]
                )
                cut = self.pieces(zone, layer, items)
                if len(cut) > len(base):
                    out.append((index, zone, layer, cut, len(base)))
        return out

    def piece_counts(self) -> dict[tuple[int, str], int]:
        """Pad-bearing pieces of every pour zone/layer, keyed by ``(pour index, layer)``."""
        counts: dict[tuple[int, str], int] = {}
        for index, zone in enumerate(self.pours):
            if self.resolve(zone.net_number, zone.net_name) == 0:
                continue
            for layer in _layers_of(zone):
                counts[(index, layer)] = len(self.pieces(zone, layer))
        return counts

    # -- candidates ---------------------------------------------------------------

    def _wkb(self, item: _Item) -> str:
        key = id(item)
        if key not in self._item_wkb:
            self._item_wkb[key] = item.geom.wkb_hex
        return self._item_wkb[key]

    def graph(self, net_number: int, layer: str) -> _Graph | None:
        """The net's track on ``layer`` as a graph, or ``None`` when it has none there."""
        cache_key = (net_number, layer)
        if cache_key in self._graphs:
            return self._graphs[cache_key]
        edges: dict[EdgeKey, list[Segment]] = defaultdict(list)
        for seg in self.pcb.segments:
            if seg.layer != layer or seg.width <= 0 or _r(seg.start) == _r(seg.end):
                continue
            if self.resolve(seg.net_number, seg.net_name) == net_number:
                edges[_edge_key(seg.start, seg.end, seg.width)].append(seg)
        if not edges:
            self._graphs[(net_number, layer)] = None
            return None
        adj: dict[Point2, list[tuple[EdgeKey, Point2]]] = defaultdict(list)
        for key in edges:
            adj[key[0]].append((key, key[1]))
            adj[key[1]].append((key, key[0]))
        vias_at: dict[Point2, list[Via]] = defaultdict(list)
        target = _opposite(layer)
        for via in self.pcb.vias:
            if via.size <= 0 or self.resolve(via.net_number, via.net_name) != net_number:
                continue
            if (
                target is not None
                and via_spans_layer(via.layers, layer)
                and via_spans_layer(via.layers, target)
            ):
                vias_at[_r(via.position)].append(via)
        pads_at: dict[Point2, list[str]] = defaultdict(list)

        for node in adj:
            probe = Point(node)
            for pad in self.pads:
                if pad.poly.covers(probe):
                    pads_at[node].append(pad.label)
        graph = _Graph(dict(edges), dict(adj), dict(vias_at), dict(pads_at))
        self._graphs[(net_number, layer)] = graph
        return graph

    def foreign_nets(self, zone: Zone, layer: str) -> list[int]:
        """Foreign nets with a track on ``layer`` inside the zone outline, in board order."""
        net = self.resolve(zone.net_number, zone.net_name)
        outline = self.outline(zone)
        if outline is None:
            return []
        nets: list[int] = []
        for it in self.by_layer.get(layer, []):
            if it.kind == "track" and it.net_number != net and it.geom.intersects(outline):
                if it.net_number not in nets:
                    nets.append(it.net_number)
        return nets

    def path_options(self, a: Point2, b: Point2) -> list[tuple[Point2, ...]]:
        """Straight, then the two 45-degree doglegs, from ``a`` to ``b`` (1 nm grid)."""
        dx, dy = b[0] - a[0], b[1] - a[1]
        if abs(dx) < _NODE_TOL or abs(dy) < _NODE_TOL or abs(abs(dx) - abs(dy)) < _NODE_TOL:
            return [(a, b)]
        sx = 1.0 if dx > 0 else -1.0
        sy = 1.0 if dy > 0 else -1.0
        m = min(abs(dx), abs(dy))
        return [
            (a, _r((a[0] + sx * m, a[1] + sy * m)), b),
            (a, _r((b[0] - sx * m, b[1] - sy * m)), b),
        ]

    def candidates(
        self,
        zone: Zone,
        layer: str,
        pieces: Sequence[_Group],
        transferable: Callable[[str], bool] | None,
    ) -> list[TransferSpan]:
        """Every candidate transfer for the split, fewest new vias and shortest first.

        Only spans that take off a segment lying between two pad-bearing pieces
        (the rule's culprits) can join anything, so the others are dropped here.
        A chain with one track on ``layer`` is walked only from a layer-change
        via, which the span then relocates (Issue #11283).
        """
        if _opposite(layer) is None:
            return []
        culprits = self.culprit_wkbs(zone, layer, pieces)
        out: dict[tuple[frozenset[EdgeKey], frozenset[Point2]], TransferSpan] = {}
        for net_number in self.foreign_nets(zone, layer):
            if transferable is not None and not transferable(self.net_name(net_number)):
                continue
            if net_number in self.pairs:
                continue
            dims = self.via_dimensions(net_number)
            graph = self.graph(net_number, layer)
            if graph is None:
                continue
            for start in graph.adj:
                if start in graph.pads_at:
                    continue
                start_dims, relocation = dims, None
                if len(graph.adj[start]) < 2:
                    relocation = self._relocation(net_number, layer, graph, start)
                    if relocation is None:
                        continue
                    start_dims = (relocation.via.size, relocation.via.drill)
                for first, _node in list(graph.adj[start]):
                    for span in self._walk(graph, start, first, start_dims, relocation=relocation):
                        if not any(self._seg_wkb(seg) in culprits for seg in span.removed):
                            continue
                        key = (
                            frozenset(_edge_key(s.start, s.end, s.width) for s in span.removed),
                            frozenset(span.path),
                        )
                        out.setdefault(key, span)
        spans = list(out.values())
        spans.sort(key=lambda s: (len(s.new_vias), s.removed_mm, len(s.path), s.new_mm))
        return spans

    def _relocation(
        self, net_number: int, layer: str, graph: _Graph, start: Point2
    ) -> _Relocation | None:
        """What the layer-change via at ``start`` takes with it, or ``None``.

        The via has one track on ``layer`` and one on the target layer; with
        more on either side it is a junction that stays.  Its back track is
        followed through plain nodes to the first via, pad or branch -- the
        anchor the replacement path starts from -- and that plain chain comes
        off with the via, so the new path never leaves a colinear stub behind.
        """
        target = _opposite(layer)
        vias = graph.vias_at.get(start)
        if target is None or not vias:
            return None
        back = self.graph(net_number, target)
        if back is None or len(back.adj.get(start, ())) != 1:
            return None
        tail: list[Segment] = []
        node, prev = start, None
        while True:
            onward = [edge for edge, _n in back.adj[node] if edge != prev]
            if len(onward) != 1:
                return None
            edge = onward[0]
            tail.extend(back.edges[edge])
            prev, node = edge, _edge_other(edge, node)
            if node in back.vias_at or node in back.pads_at or len(back.adj[node]) != 2:
                break
            if len(tail) > _MAX_SPAN_SEGMENTS:
                return None
        return _Relocation(vias[0], tuple(tail), node)

    def culprit_wkbs(self, zone: Zone, layer: str, pieces: Sequence[_Group]) -> set[str]:
        """Copper of the foreign tracks that touch two or more pad-bearing pieces."""
        net = self.resolve(zone.net_number, zone.net_name)
        grown: dict[float, list[Any]] = {}
        out: set[str] = set()
        for item in self.by_layer.get(layer, []):
            if item.kind != "track" or item.net_number == net:
                continue
            reach = round(self.item_clearance(zone, item, layer) + _TOUCH_TOL, 9)
            if reach not in grown:
                grown[reach] = [g.geom.buffer(reach) for g in pieces]
            probe = item.geom.buffer(_TOUCH_TOL)
            if sum(1 for g in grown[reach] if g.intersects(probe)) >= 2:
                out.add(self._wkb(item))
        return out

    def _seg_wkb(self, seg: Segment) -> str:
        wkb = self._segment_wkb.get(seg.uuid)
        if wkb is None:
            geom = _segment_copper(seg)
            wkb = geom.wkb_hex if geom is not None else ""
            self._segment_wkb[seg.uuid] = wkb
        return wkb

    def anchors(self, zone: Zone, layer: str) -> list[Any]:
        """Copper of the zone net's pads and vias on ``layer``."""
        key = (id(zone), layer)
        if key not in self._anchors:
            net = self.resolve(zone.net_number, zone.net_name)
            self._anchors[key] = [
                it.geom
                for it in self.by_layer.get(layer, [])
                if it.net_number == net and it.kind in ("pad", "via")
            ]
        return self._anchors[key]

    def thick_count(
        self, pieces: Sequence[_Group], anchors: Sequence[Any], min_thickness: float
    ) -> int:
        """Pad-bearing pieces as KiCad's filler keeps them.

        A neck narrower than ``min_thickness`` is dropped by the fill, so each
        piece is eroded by half of it first; what is still one region and
        still holds a pad or a via is a piece the plotted copper will show.
        """
        if min_thickness <= 0:
            return len(pieces)
        count = 0
        for group in pieces:
            eroded = group.geom.buffer(-min_thickness / 2.0)
            for part in getattr(eroded, "geoms", [eroded]):
                if part.is_empty or part.geom_type != "Polygon":
                    continue
                minx, miny, maxx, maxy = part.bounds
                if any(_near(a, minx, miny, maxx, maxy) and part.intersects(a) for a in anchors):
                    count += 1
        return count

    def _walk(
        self,
        graph: _Graph,
        start: Point2,
        first: EdgeKey,
        dims: tuple[float, float],
        relocation: _Relocation | None = None,
    ) -> Iterator[TransferSpan]:
        """Spans from ``start`` along the plain chain that begins with edge ``first``."""
        path = [first]
        length = _edge_len(first)
        cur = _edge_other(first, start)
        seen = {start}
        while cur not in seen:
            seen.add(cur)
            nxt = self._plain_next(graph, cur, path[-1])
            if any(edge not in path for edge, _n in graph.adj[cur]) and cur not in graph.pads_at:
                yield from self._spans_for(graph, start, cur, path, dims, relocation)
                if relocation is not None and nxt is not None:
                    yield from self._slide(graph, start, cur, nxt, path, dims, relocation, length)
            if len(path) >= _MAX_SPAN_SEGMENTS:
                return
            if nxt is None:
                return
            path.append(nxt)
            length += _edge_len(nxt)
            if length > self.max_span_mm:
                return
            cur = _edge_other(nxt, cur)

    def _plain_next(self, graph: _Graph, node: Point2, prev: EdgeKey) -> EdgeKey | None:
        """The one edge a plain node (degree 2, no via, no pad) continues on."""
        at = graph.adj[node]
        if len(at) != 2 or node in graph.vias_at or node in graph.pads_at:
            return None
        others = [edge for edge, _n in at if edge != prev]
        return others[0] if len(others) == 1 else None

    def _slide(
        self,
        graph: _Graph,
        start: Point2,
        node: Point2,
        edge: EdgeKey,
        path: list[EdgeKey],
        dims: tuple[float, float],
        relocation: _Relocation,
        length: float,
    ) -> Iterator[TransferSpan]:
        """The span whose via slides from the crowded ``node`` along ``edge`` to where it fits.

        A relocated via has nowhere else to go when the node it reaches is
        too tight, so it moves on along its own track to the first point
        where the via gate passes; the segment is cut there and its far part
        stays as the stub.  Only the first fitting point is offered.
        """
        net_number = self.resolve(relocation.via.net_number, relocation.via.net_name)
        if self.via_node_reason(node, net_number, dims[0], dims[1]) is None:
            return
        far = _edge_other(edge, node)
        edge_mm = _edge_len(edge)
        cut = _Cut(far, max(s.width for s in graph.edges[edge]))
        for i in range(1, math.ceil(edge_mm / _SLIDE_STEP_MM)):
            offset = i * _SLIDE_STEP_MM
            if length + offset > self.max_span_mm:
                return
            point = _r(
                (
                    node[0] + (far[0] - node[0]) * offset / edge_mm,
                    node[1] + (far[1] - node[1]) * offset / edge_mm,
                )
            )
            if self.via_node_reason(point, net_number, dims[0], dims[1]) is None:
                yield from self._spans_for(
                    graph, start, point, [*path, edge], dims, relocation, cut
                )
                return

    def _spans_for(
        self,
        graph: _Graph,
        start: Point2,
        end: Point2,
        path: list[EdgeKey],
        dims: tuple[float, float],
        relocation: _Relocation | None = None,
        cut: _Cut | None = None,
    ) -> Iterator[TransferSpan]:
        segments = tuple(s for edge in path for s in graph.edges[edge])
        first = segments[0]
        target = _opposite(first.layer)
        if target is None:
            return
        net_number = self.resolve(first.net_number, first.net_name)
        via_a = graph.vias_at[start][0].position if start in graph.vias_at else start
        via_b = graph.vias_at[end][0].position if end in graph.vias_at else end
        new_vias = tuple(
            p for p, node in ((via_a, start), (via_b, end)) if node not in graph.vias_at
        )
        width = max(s.width for s in segments)
        removed_mm = sum(_edge_len(edge) for edge in path)
        if cut is not None:
            # The via lands inside the last segment: only the part up to it is off.
            removed_mm -= math.dist(end, cut.far)
        removed_vias: tuple[Via, ...] = ()
        if relocation is not None:
            # The via comes off with its back track; the path runs from where
            # that track was anchored, not from where the via stood.
            segments += relocation.tail
            width = max(width, *(s.width for s in relocation.tail))
            removed_mm += sum(math.dist(s.start, s.end) for s in relocation.tail)
            via_a, removed_vias = relocation.anchor, (relocation.via,)
            new_vias = () if end in graph.vias_at else (via_b,)
        for route in self.path_options(via_a, via_b):
            yield TransferSpan(
                net_number,
                self.net_name(net_number),
                first.layer,
                target,
                segments,
                removed_mm,
                via_a,
                via_b,
                new_vias,
                dims[0],
                dims[1],
                width,
                route,
                removed_vias,
                cut,
            )

    # -- gates ---------------------------------------------------------------

    def lock_reason(self, segments: Iterable[Segment], vias: Iterable[Via] = ()) -> str | None:
        for seg in segments:
            if seg.locked:
                return "locked_segment"
            node = self._segment_nodes.get(seg.uuid)
            if node is None:
                return "segment_not_found"
            if self.locks.is_locked(node):
                return "locked_segment"
            if self.locks.is_generator_owned(node):
                return "generator_owned"
            if self.locks.is_group_member(node):
                return "group_member"
        for via in vias:
            if via.locked:
                return "locked_via"
            node = self._via_nodes.get(via.uuid)
            if node is None:
                return "via_not_found"
            if self.locks.is_locked(node):
                return "locked_via"
            if self.locks.is_generator_owned(node):
                return "generator_owned"
            if self.locks.is_group_member(node):
                return "group_member"
        return None

    def _props_of(self, item: _Item, layer: str) -> ItemProps:
        if item.kind == "track":
            return _props(
                "track", item.net_name, layer=layer, footprint_ref="", footprint_lib_id=""
            )
        if item.kind == "via":
            return _props("via", item.net_name, plated=True, footprint_ref="", footprint_lib_id="")
        return self.pad_props.get(self._wkb(item)) or _props(
            "pad", item.net_name, layer=None, footprint_ref=None, footprint_lib_id=None
        )

    def _describe(self, item: _Item, layer: str) -> str:
        if item.label:
            return f"{item.kind} {item.label} on net {item.net_name or 'unassigned'}"
        return f"track on net {item.net_name or 'unassigned'} on {layer}"

    def _near_items(self, layer: str, bounds: tuple[float, float, float, float]) -> list[_Item]:
        """The layer's items whose bounding box is within ``reach`` of ``bounds``, in order."""
        items = self.by_layer.get(layer, [])
        table = self._bounds_cache.get(layer)
        if table is None:
            table = np.array([it.geom.bounds for it in items], dtype=float).reshape(-1, 4)
            self._bounds_cache[layer] = table
        minx, miny, maxx, maxy = bounds
        reach = self.reach
        hit = np.nonzero(
            ~(
                (table[:, 2] + reach < minx)
                | (maxx + reach < table[:, 0])
                | (table[:, 3] + reach < miny)
                | (maxy + reach < table[:, 1])
            )
        )[0]
        return [items[i] for i in hit]

    def _copper_reason(
        self, copper: Any, props: ItemProps, net_number: int, layer: str, what: str
    ) -> str | None:
        """Why ``copper`` of ``net_number`` cannot go on ``layer``, or ``None``."""
        for item in self._near_items(layer, copper.bounds):
            if item.net_number == net_number:
                continue
            other = self._props_of(item, layer)
            required = self.rules.clearance(props, other, layer)
            if item.kind == "pad":
                override = self.pad_override.get(self._wkb(item))
                if override is not None:
                    required = max(override, self.rules.min_clearance or 0.0)
            required = max(required, self.rules.physical_clearance(props, other, layer))
            gap = copper.distance(item.geom)
            if not drc_clear(gap, required):
                return (
                    f"{what} too close to {self._describe(item, layer)} "
                    f"({gap:.3f} mm < {required:.3f} mm)"
                )
        return None

    def _keepout_name(self, keepout: Zone) -> str:
        return keepout.name or keepout.uuid or "rule area"

    def via_node_reason(
        self, node: Point2, net_number: int, size: float, drill: float
    ) -> str | None:
        """Why a via cannot go at ``node``, or ``None`` when it can."""

        key = (node, net_number, size, drill)
        if key in self._via_node_cache:
            return self._via_node_cache[key]
        reason = self._via_node_reason(node, net_number, size, drill)
        self._via_node_cache[key] = reason
        return reason

    def _via_node_reason(
        self, node: Point2, net_number: int, size: float, drill: float
    ) -> str | None:
        ring = Point(node).buffer(size / 2.0)
        hole = Point(node).buffer(drill / 2.0)
        name = self.net_name(net_number)
        via_props = _props("via", name, plated=True, footprint_ref="", footprint_lib_id="")
        minx, miny, maxx, maxy = ring.bounds
        for pad in self.pads:
            if not _near(pad.poly, minx, miny, maxx, maxy, self.reach):
                continue
            if pad.net_number == net_number:
                if pad.poly.intersects(ring):
                    return f"via would land on pad {pad.label}"
                continue
            required = self.rules.clearance(via_props, pad.props)
            if pad.clearance is not None:
                required = max(pad.clearance, self.rules.min_clearance or 0.0)
            required = max(required, self.rules.physical_clearance(via_props, pad.props))
            gap = ring.distance(pad.poly)
            if not drc_clear(gap, required):
                return f"via too close to pad {pad.label} ({gap:.3f} mm < {required:.3f} mm)"
            if not drc_clear(
                hole.distance(pad.poly), self.rules.hole_clearance(via_props, pad.props)
            ):
                return f"via hole too close to pad {pad.label}"
        for keepout in self.keepouts:
            flags = keepout.keepout
            if flags is None or flags.vias_allowed:
                continue
            if not any(_keepout_covers(keepout, L) for L in self.copper_layers):
                continue
            geom = self.outline(keepout)
            if geom is not None and geom.intersects(ring):
                return f"via in keepout {self._keepout_name(keepout)}"
        if not self._inside_board(ring):
            return "via too close to the board edge"
        for layer in self.copper_layers:
            reason = self._copper_reason(ring, via_props, net_number, layer, "via")
            if reason is not None:
                return reason
            for item in self._near_items(layer, hole.bounds):
                if item.kind == "pad" or item.net_number == net_number:
                    continue
                if not drc_clear(
                    hole.distance(item.geom),
                    self.rules.hole_clearance(via_props, self._props_of(item, layer), layer),
                ):
                    return f"via hole too close to {self._describe(item, layer)}"
        for ref in self.holes:
            gap = math.dist(node, ref.centre) - (drill + ref.diameter) / 2.0
            if not drc_clear(gap, self.rules.hole_to_hole(via_props, ref.props)):
                return f"via hole too close to {ref.label}"
        return None

    def path_reason(
        self, path: Sequence[Point2], net_number: int, layer: str, width: float
    ) -> str | None:
        """Why the replacement path cannot go on ``layer``, or ``None`` when it can."""

        name = self.net_name(net_number)
        track_props = _props("track", name, layer=layer, footprint_ref="", footprint_lib_id="")
        for a, b in zip(path, path[1:], strict=False):
            copper = LineString([a, b]).buffer(width / 2.0)
            if not self._inside_board(copper):
                return "path too close to the board edge"
            for keepout in self.keepouts:
                flags = keepout.keepout
                if flags is None or flags.tracks_allowed or not _keepout_covers(keepout, layer):
                    continue
                geom = self.outline(keepout)
                if geom is not None and geom.intersects(copper):
                    return f"path in keepout {self._keepout_name(keepout)}"
            reason = self._copper_reason(copper, track_props, net_number, layer, "path")
            if reason is not None:
                return reason
            minx, miny, maxx, maxy = copper.bounds
            for ref in self.holes:
                bore = Point(ref.centre).buffer(ref.diameter / 2.0)
                if ref.props.net_name == name or not _near(
                    bore, minx, miny, maxx, maxy, self.reach
                ):
                    continue
                if not drc_clear(
                    copper.distance(bore), self.rules.hole_clearance(track_props, ref.props, layer)
                ):
                    return f"path too close to {ref.label}"
        return None

    def piece_reason(
        self,
        span: TransferSpan,
        zone: Zone,
        zone_index: int,
        layer: str,
        cut: Sequence[_Group],
        counts_before: Mapping[tuple[int, str], int],
    ) -> tuple[str | None, int]:
        """``(reason, pieces after)``: the split must improve and no other pour may worsen."""

        removed = {self._seg_wkb(s) for s in span.removed}
        for via in span.removed_vias:
            # A through via is carved out of every layer it spans.
            removed.add(Point(via.position).buffer(via.size / 2.0).wkb_hex)
        via_items = [
            _Item(
                "via",
                Point(p).buffer(span.via_size / 2.0),
                span.net_number,
                span.net_name,
                f"via@({p[0]:.2f}, {p[1]:.2f})",
            )
            for p in span.new_vias
        ]
        track_items = [
            _Item(
                "track", LineString([a, b]).buffer(span.width / 2.0), span.net_number, span.net_name
            )
            for a, b in zip(span.path, span.path[1:], strict=False)
        ]
        stub_items = []
        if span.cut is not None:
            # The far part of the cut segment goes back on the split layer.
            stub_items.append(
                _Item(
                    "track",
                    LineString([span.via_b, span.cut.far]).buffer(span.cut.width / 2.0),
                    span.net_number,
                    span.net_name,
                )
            )
        after_layer = [it for it in self.by_layer.get(layer, []) if self._wkb(it) not in removed]
        after_layer += via_items + stub_items
        cut_after = self.pieces(zone, layer, after_layer)
        if len(cut_after) >= len(cut):
            return f"no piece joined ({len(cut)} pad-bearing pieces after the transfer)", len(
                cut_after
            )
        min_thickness = float(zone.min_thickness)
        if min_thickness > 0:
            anchors = self.anchors(zone, layer)
            if self.thick_count(cut_after, anchors, min_thickness) >= self.thick_count(
                cut, anchors, min_thickness
            ):
                return (
                    f"no piece joined (only a neck narrower than the zone's "
                    f"{min_thickness:.2f} mm min_thickness)",
                    len(cut_after),
                )
        touched = unary_union([it.geom for it in (*via_items, *track_items, *stub_items)])
        touched = touched.buffer(1.0)
        for index, other in enumerate(self.pours):
            for other_layer in _layers_of(other):
                if (index, other_layer) == (zone_index, layer):
                    continue
                outline = self.outline(other)
                if outline is None or not touched.intersects(outline):
                    continue
                items = [
                    it for it in self.by_layer.get(other_layer, []) if self._wkb(it) not in removed
                ]
                items += via_items
                if other_layer == layer:
                    items += stub_items
                if other_layer == span.target_layer:
                    items += track_items
                after = self.pieces(other, other_layer, items)
                before = counts_before.get((index, other_layer), len(after))
                if len(after) > before:
                    key = self.zone_key(other, other_layer)
                    return (
                        f"would split zone [{key[0]}] on {other_layer} "
                        f"({before} -> {len(after)} pad-bearing pieces)",
                        len(cut_after),
                    )
        return None, len(cut_after)

    # -- edits ---------------------------------------------------------------

    def snapshot(self) -> tuple[list[Any], list[Segment], list[Any]]:
        """The tree and parsed copper lists, to put a transfer back exactly."""
        return (list(self.pcb._sexp.children), list(self.pcb._segments), list(self.pcb._vias))

    def restore(self, snapshot: tuple[list[Any], list[Segment], list[Any]]) -> None:
        children, segments, vias = snapshot
        self.pcb._sexp.children[:] = children
        self.pcb._segments = segments
        self.pcb._vias = vias
        self.pcb._invalidate_dedup_keys()
        self.reload()

    def apply(
        self, span: TransferSpan, zone: Zone, pieces_before: int, pieces_after: int
    ) -> PlaneSplitAction:
        """Put the transfer on the board: span off, vias and path on."""
        pcb = self.pcb
        removed = [s.uuid for s in span.removed]
        pcb.remove_segments(list(span.removed))
        removed_vias = [v.uuid for v in span.removed_vias]
        if span.removed_vias:
            pcb.remove_vias(list(span.removed_vias))
        added_vias: list[dict[str, Any]] = []
        for p in span.new_vias:
            via = pcb.add_via(
                p[0],
                p[1],
                size=span.via_size,
                drill=span.via_drill,
                layers=OUTER_LAYERS,
                net=span.net_number,
                dedupe=False,
            )
            if via is not None:
                added_vias.append(
                    {
                        "uuid": via.uuid,
                        "at": list(via.position),
                        "size": via.size,
                        "drill": via.drill,
                        "layers": list(via.layers),
                    }
                )
        added_segments: list[dict[str, Any]] = []

        def record(seg: Segment) -> None:
            added_segments.append(
                {
                    "uuid": seg.uuid,
                    "start": list(seg.start),
                    "end": list(seg.end),
                    "width": seg.width,
                    "layer": seg.layer,
                }
            )

        for a, b in zip(span.path, span.path[1:], strict=False):
            for seg in pcb.add_trace(
                a, b, width=span.width, layer=span.target_layer, net=span.net_number, dedupe=True
            ):
                record(seg)
        if span.cut is not None:
            # The via landed inside this segment: its far part stays as the stub.
            for seg in pcb.add_trace(
                span.via_b,
                span.cut.far,
                width=span.cut.width,
                layer=span.layer,
                net=span.net_number,
                dedupe=True,
            ):
                record(seg)
        self.reload()
        zone_net = self.zone_key(zone, span.layer)[0]
        net = span.net_name or "unassigned"
        if span.removed_vias and not span.new_vias:
            vias = f"onto the existing via at ({span.via_b[0]:.3f}, {span.via_b[1]:.3f})"
        else:
            # A relocation's path starts at its anchor, which is not a new via.
            ends = span.new_vias if span.removed_vias else (span.via_a, span.via_b)
            vias = f"{len(added_vias)} via(s) at " + (
                " and ".join(f"({p[0]:.3f}, {p[1]:.3f})" for p in ends) or "none"
            )
        counts = (
            f"{len(removed)} segment(s) / {span.removed_mm:.3f} mm off"
            + (", the far part of the cut one back on" if span.cut is not None else "")
            + f", {vias}"
            + f", {span.new_mm:.3f} mm on; "
            f"zone [{zone_net}] on {span.layer}: {pieces_before} -> {pieces_after} "
            "pad-bearing pieces"
        )
        if span.removed_vias:
            moved = span.removed_vias[0].position
            detail = (
                f"relocated [{net}] via from ({moved[0]:.3f}, {moved[1]:.3f}) to "
                f"({span.via_b[0]:.3f}, {span.via_b[1]:.3f}) with its {span.layer} track "
                f"onto {span.target_layer}: {counts}"
            )
        else:
            detail = f"transferred [{net}] from {span.layer} to {span.target_layer}: {counts}"
        return PlaneSplitAction(
            action="relocate_via" if span.removed_vias else "transfer_to_layer",
            net_name=span.net_name,
            zone_net=zone_net,
            layer=span.layer,
            target_layer=span.target_layer,
            detail=detail,
            removed=removed,
            removed_vias=removed_vias,
            added_segments=added_segments,
            added_vias=added_vias,
            pieces_before=pieces_before,
            pieces_after=pieces_after,
            removed_mm=span.removed_mm,
            added_mm=span.new_mm,
        )


# ---------------------------------------------------------------------------
# The repair
# ---------------------------------------------------------------------------


def _span_key(span: TransferSpan) -> tuple[frozenset[EdgeKey], tuple[Point2, ...]]:
    return (
        frozenset(_edge_key(s.start, s.end, s.width) for s in span.removed),
        span.path,
    )


def _repair_split(
    planner: _Planner,
    zone: Zone,
    zone_index: int,
    layer: str,
    cut: Sequence[_Group],
    counts_before: Mapping[tuple[int, str], int],
    transferable: Callable[[str], bool] | None,
    referee: Referee | None,
    baseline: dict[str, int] | None,
    rejected: dict[tuple[frozenset[EdgeKey], tuple[Point2, ...]], str] | None = None,
    clean_staircases: Callable[[PCB, PCB, TransferSpan], list[dict[str, Any]]] | None = None,
) -> tuple[PlaneSplitAction | None, tuple[int, str, str]]:
    """``(action, refusal)`` for one split: the first transfer that passes every gate.

    ``refusal`` is ``(tier, reason, detail)`` of the candidate that got
    furthest -- a geometric gate, the piece count, or the referee -- so the
    report names the binding constraint rather than the shortest candidate's.
    ``rejected`` remembers the transfers the referee put back earlier in the
    run (``span key -> reason``); they are not tried again, so every round's
    referee tries go to candidates the referee has not seen.
    """
    candidates = planner.candidates(zone, layer, cut, transferable)
    if not candidates:
        key = planner.zone_key(zone, layer)
        return None, (
            _TIER_GATE,
            "no_eligible_signal",
            f"zone [{key[0]}] on {layer}: no foreign track span can carry a transfer",
        )
    best: tuple[int, str, str] | None = None
    piece_checks = 0
    referee_tries = 0
    rejections: list[str] = []
    for span in candidates:
        earlier = (rejected or {}).get(_span_key(span))
        if earlier is not None:
            if best is None or best[0] < _TIER_REFEREE:
                best = (_TIER_REFEREE, earlier, f"{earlier} -- {span.describe()}")
            continue
        reason = planner.lock_reason(span.removed, span.removed_vias)
        if reason is None:
            for node in span.new_vias:
                reason = planner.via_node_reason(
                    node, span.net_number, span.via_size, span.via_drill
                )
                if reason is not None:
                    break
        if reason is None:
            reason = planner.path_reason(span.path, span.net_number, span.target_layer, span.width)
        if reason is not None:
            best = best or (_TIER_GATE, reason, span.describe())
            continue
        if piece_checks >= _MAX_PIECE_CHECKS:
            continue
        piece_checks += 1
        reason, after = planner.piece_reason(span, zone, zone_index, layer, cut, counts_before)
        if reason is not None:
            if best is None or best[0] < _TIER_PIECES:
                best = (_TIER_PIECES, reason, span.describe())
            continue
        if referee is None:
            return planner.apply(span, zone, len(cut), after), (_TIER_REFEREE, "", "")
        if referee_tries >= REFEREE_TRIES:
            break
        referee_tries += 1
        snapshot = planner.snapshot()
        action = planner.apply(span, zone, len(cut), after)
        score = referee(planner.pcb)
        if (
            score is not None
            and clean_staircases is not None
            and _regressed(score, baseline or {}).keys() == {"kct:redundant_copper_staircase"}
        ):
            from kicad_tools.schema.pcb import PCB

            # The snapshot still holds the input to this particular transfer,
            # including any edits accepted in earlier rounds.
            before = PCB(
                SExp(name=planner.pcb._sexp.name, children=snapshot[0]), planner.pcb.source_path
            )
            edits = clean_staircases(before, planner.pcb, span)
            if edits:
                planner.reload()
                counts = planner.piece_counts()
                if counts[zone_index, layer] < len(cut) and all(
                    count <= counts_before[key] for key, count in counts.items()
                ):
                    action.pieces_after = counts[zone_index, layer]
                    action.staircase_cleanup = edits
                    score = referee(planner.pcb)
        if score is None:
            planner.restore(snapshot)
            return None, (
                _TIER_REFEREE,
                "referee_unavailable",
                "the referee stopped answering; the transfer was put back",
            )
        rises = _regressed(score, baseline or {})
        if rises:
            planner.restore(snapshot)
            if rejected is not None:
                rejected[_span_key(span)] = _regressed_reason(rises)
            rejections.append(f"{_regressed_reason(rises)} -- {span.describe()}")
            first = (
                best[1]
                if best is not None and best[0] == _TIER_REFEREE
                else _regressed_reason(rises)
            )
            best = (_TIER_REFEREE, first, "; ".join(rejections))
            continue
        if baseline is not None:
            # The kept board's score replaces the baseline: a category that
            # dropped to zero is gone, not carried along.
            baseline.clear()
            baseline.update(score)
        return action, (_TIER_REFEREE, "", "")
    if best is None:
        return None, (_TIER_GATE, "no_eligible_signal", "no candidate reached the referee")
    return None, best


def repair_plane_splits(
    pcb: PCB,
    *,
    referee: Referee | None,
    clearances: BoardClearanceRules | None = None,
    design_rules: DesignRules | None = None,
    max_span_mm: float = DEFAULT_MAX_SPAN_MM,
    max_transfers: int = DEFAULT_MAX_TRANSFERS,
    transferable: Callable[[str], bool] | None = None,
    dry_run: bool = False,
    clean_staircases: Callable[[PCB, PCB, TransferSpan], list[dict[str, Any]]] | None = None,
) -> PlaneSplitResult:
    """Join the separated pad-bearing pieces of every split pour on ``pcb``.

    Args:
        pcb: The board, edited in place by every kept transfer.  Under
            ``dry_run`` the board is restored before returning.
        referee: Scores a candidate board as ``{category: count}`` (native DRC
            violation types and ``unconnected``; the CLI adds ``kct check``'s
            rules).  A transfer that raises any count is put back.  ``None``
            counts as no referee: nothing is edited.
        clearances: The board's ``.kicad_pro`` / ``.kicad_dru`` rules
            (:meth:`BoardClearanceRules.from_board`); KiCad's defaults when
            not given.
        design_rules: The manufacturer profile's rules, for a via size when
            the board shows none.
        max_span_mm: Longest span of track one transfer moves.
        max_transfers: Transfers one run keeps at most.
        transferable: ``net_name -> bool`` for the signal nets a transfer may
            move; every net when ``None``.
        dry_run: Plan and report the transfers without a referee, leaving
            ``pcb`` as it was.
        clean_staircases: Stage repairs for a staircase exposed at a transfer
            endpoint. The full referee must approve the combined edit.

    Returns:
        The :class:`PlaneSplitResult` of the run.
    """
    require_shapely("plane split repair")
    planner = _Planner(
        pcb, clearances=clearances, design_rules=design_rules, max_span_mm=max_span_mm
    )
    result = PlaneSplitResult()
    initial = planner.splits()
    result.total_splits = len(initial)
    result.pieces = [
        PlaneSplitPieces(
            planner.zone_key(zone, layer)[0],
            layer,
            len(cut),
            len(cut),
            _anchor_lists(cut),
            _anchor_lists(cut),
        )
        for _index, zone, layer, cut, _base in initial
    ]
    if not initial:
        return result

    start = planner.snapshot()
    baseline: dict[str, int] | None = None
    if not dry_run:
        if referee is None:
            result.refused_reason = "no referee; no edits applied"
        else:
            score = referee(pcb)
            if score is None:
                result.refused_reason = (
                    "referee unavailable (kicad-cli could not run); no edits applied"
                )
            else:
                baseline = dict(score)
                result.referee_before = dict(score)
    if baseline is None and not dry_run:
        result.refuse("referee_unavailable", result.refused_reason or "")
        return result

    refusals: dict[tuple[int, str], tuple[int, str, str]] = {}
    rejected: dict[tuple[frozenset[EdgeKey], tuple[Point2, ...]], str] = {}
    for _round in range(max(1, max_transfers)):
        progressed = False
        counts_before = planner.piece_counts()
        for index, zone, layer, cut, _base in planner.splits():
            identity = (index, layer)
            key = planner.zone_key(zone, layer)
            if layer not in OUTER_LAYERS:
                refusals[identity] = (
                    _TIER_GATE,
                    "inner_layer",
                    f"zone [{key[0]}] on {layer}: transfers are made between {OUTER_LAYERS[0]} and {OUTER_LAYERS[1]} only",
                )
                continue
            if len(result.actions) >= max_transfers:
                refusals[identity] = (
                    _TIER_GATE,
                    "max_transfers",
                    f"kept {max_transfers} transfer(s) already",
                )
                continue
            action, refusal = _repair_split(
                planner,
                zone,
                index,
                layer,
                cut,
                counts_before,
                transferable,
                referee,
                baseline,
                rejected,
                clean_staircases,
            )
            if action is not None:
                result.actions.append(action)
                refusals.pop(identity, None)
                progressed = True
            else:
                refusals[identity] = refusal
        if not progressed:
            break

    final = {(_index, _layer): cut for _index, _z, _layer, cut, _base in planner.splits()}
    for record, (index, zone, layer, cut, _base) in zip(result.pieces, initial, strict=True):
        now = final.get((index, layer))
        if now is None:
            now = planner.pieces(zone, layer)
        record.after = len(now)
        record.anchors_after = _anchor_lists(now)
    result.unrepaired = []
    for record, (index, _zone, layer, cut, _base) in zip(result.pieces, initial, strict=True):
        if (index, layer) not in final:
            continue
        # A partial improvement on the last allowed transfer has no refusal
        # entry because the next round never ran. The split is still present.
        left = refusals.get(
            (index, layer),
            (_TIER_GATE, "max_transfers", f"kept {max_transfers} transfer(s) already"),
        )
        result.unrepaired.append(
            PlaneSplitUnrepaired(record.zone_net, layer, left[1], left[2], record.after)
        )
    result.repaired = len(result.actions)
    result.referee_after = dict(baseline) if baseline is not None else None
    if dry_run:
        planner.restore(start)
    return result
