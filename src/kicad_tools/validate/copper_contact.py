"""One copper-contact model for every connectivity consumer (Issue #6452).

Before this module four places decided "does this copper touch that copper"
with four different rules: ``NetStatusAnalyzer``'s per-zone fill
union-find, ``ConnectivityValidator.validate()``'s pad-centre matching (nets
without fills), its item graph plus a nearest-fill heuristic (nets with
fills), and the label-free LVS partition.  They disagreed with each other and
with ``kicad-cli pcb drc`` (Issues #6452, #6453, #6470).

:func:`build_copper_contact_graph` is the single replacement.  Every piece of
copper is a node:

* each **pad** occurrence (exact outline, :func:`pad_copper_outline`);
* each **via** (its physical annulus, bridging every layer it spans);
* each **track** segment or arc (its swept capsule on one layer);
* each **fill** (one hole-aware ``filled_polygon``).

Two nodes bond only where their copper really meets on a shared copper layer:

==============  ==============================================================
pair            bond when
==============  ==============================================================
pad - pad       exact outlines touch -- overlap, or share an edge within
                ``_TOUCH`` (2.5 um, Issue #6490) -- e.g. an exposed pad over
                its thermal-via pads (#6435); disjoint same-number pads stay
                separate (Issue #5151)
pad - via       annulus overlaps the outline by positive area (#5133)
pad - track     the track centreline enters the outline, or its copper
                penetrates the outline by more than 1 um (#4678, #5060)
pad - fill      exact outline touches the solid -- overlap, or a shared
                edge within ``_TOUCH`` (#6453, #6490)
via - via       annuli overlap by positive area
via - track     the track copper penetrates the via disk by more than 1 um
via - fill      annulus intersects the solid (#5382)
track - track   same-layer swept copper touches (#5060)
track - fill    track copper intersects the solid
fill - fill     different zones: solids intersect; the same zone: only when
                the stroked-fill encoding makes them continuous (#5362)
==============  ==============================================================

A pad/via centre within ``POSITION_TOLERANCE`` (0.01 mm) of another centre
or of a track endpoint on a shared layer also bonds, as do the endpoints of a
width-less track, so degenerate zero-size fixtures keep working.

The graph is built either label-free (every item on the board -- the LVS
partition, which must see shorts) or scoped to one net (every item carrying
that net -- net-status and ``validate()``).  Fills of *different* zones are
nodes of one graph, so a via joining two zones' fills is a bridge (#6452).

Copper fragments that reach no pad are their own components.  KiCad's
ratsnest counts a detached track or via as an unconnected item -- and a fill
island once a track or via sits on it -- so
:meth:`CopperContactGraph.open_count` includes them.  A component made
*only* of fill copper (a lone fill island that nothing touches) is the one
exception: ``kicad-cli pcb drc`` does not report it, so it is left out of
the count (:meth:`CopperContactGraph.fill_only_components`).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from functools import cached_property
from typing import TYPE_CHECKING, Any

from kicad_tools.core.geometry import require_finite_track
from kicad_tools.geometry.copper import (
    CONTACT_AREA_EPSILON,
    collinear_overlap_length,
    pad_board_center,
    pad_copper_outline,
    pad_outline_is_exact,
    padstack_copper_outlines,
    segment_copper_polygon,
    segments_copper_touch,
)

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from kicad_tools.schema.pcb import PCB, Segment
    from kicad_tools.validate.connectivity import ConnectivityValidator

# Endpoint/centre coincidence radius (mm); mirrors ``POSITION_TOLERANCE``.
_TOLERANCE = 0.01
# Strictly positive contact depth (mm) a track needs into a pad or via, so
# copper separated by a real clearance moat never fuses (steps 2a2/2a3).
_PENETRATION = 1e-3
# Distance (mm) within which two *exact* pad outlines -- or an exact pad
# outline and a fill -- count as touching (Issue #6490).  kicad-cli treats
# copper sharing an edge as touching (a same-net bond, a different-net
# short), but a shared edge has zero intersection area and polygonised
# circles (``quad_segs=32``) tangent off-axis do not even ``intersects()``:
# the two chords leave a gap of up to ``2 * r * (1 - cos(pi / 128))``, about
# 1.5 um at r = 2.5 mm and 2.4 um at r = 4 mm (an M4 mounting pad).  This is
# a tessellation allowance, not a clearance -- KiCad never routes a
# micron-scale gap.  It must stay below the ~4.6 um gap of
# ``test_roundrect_box_corner_does_not_touch_foreign_fill`` (a fill clear of
# a roundrect's rounded corner but over its box corner), so 2.5 um sits in
# the (2.4, 4.6) um window with margin on both sides.
_TOUCH = 2.5e-3

PAD = "pad"
VIA = "via"
TRACK = "track"
FILL = "fill"
_KIND_ORDER = {PAD: 0, VIA: 1, TRACK: 2, FILL: 3}


@dataclass
class CopperItem:
    """One piece of copper in the contact graph.

    ``key`` identifies the source object: ``(footprint_index, pad_index)``
    for a pad, the via index, ``("segment", i)`` / ``("arc", i)`` for a
    track, and ``(zone_index, fill_index)`` for a fill.
    """

    kind: str
    key: Any
    net: int
    layers: frozenset[str]
    geom: Any
    center: tuple[float, float] | None = None
    exact: bool = True
    # Track centreline geometry and half width; via disk/annulus.
    line: Any = None
    half_width: float = 0.0
    radius: float = 0.0
    annulus: Any = None
    endpoints: tuple[tuple[float, float], ...] = ()
    straight: bool = True
    zone: int = -1
    layer_geoms: dict[str, Any] | None = None

    def geom_on(self, layer: str) -> Any:
        """The item's copper on one of its ``layers``.

        For a padstack pad, ``layer_geoms`` is its own land per copper layer
        and this is the land on ``layer``, which differs from the pad's front
        land; ``geom`` is then the union of its lands, kept for spatial
        indexing. Every other item has one geometry on all of its layers.
        """
        if self.layer_geoms is None:
            return self.geom
        return self.layer_geoms[layer]


@dataclass
class CopperContactGraph:
    """Items plus their connected-component labels.

    ``bonds`` lists every bonded item-index pair ``(a, b)`` with
    ``a < b`` -- the full *edge* set of the contact model, including the
    pairs that close cycles, so consumers needing more than component
    labels (e.g. the weighted pad-to-pad path graph in
    :mod:`kicad_tools.analysis.trace_length`) can walk real adjacency
    instead of re-deciding contact themselves (Issue #9117).  Populated
    only by ``build_copper_contact_graph(..., with_bonds=True)``; the
    default component-only build never runs the full predicate pass and
    leaves it empty.
    """

    items: list[CopperItem]
    component: list[int] = field(default_factory=list)
    bonds: list[tuple[int, int]] = field(default_factory=list)

    @cached_property
    def covered_collinear_tracks(self) -> dict[int, set[int]]:
        """Map each covered PCB segment index to the collinear strokes containing all its copper."""
        return self._covered_tracks(collinear_only=True)

    @cached_property
    def covered_tracks(self) -> dict[int, set[int]]:
        """Straight segments whose entire copper is already present in another segment."""
        return self._covered_tracks(collinear_only=False)

    def _straight_track_bonds(self) -> Iterator[tuple[int, int]]:
        for a, b in self.bonds:
            first, second = self.items[a], self.items[b]
            if (
                first.kind == second.kind == TRACK
                and first.straight
                and second.straight
                and first.net == second.net
                and first.layers == second.layers
            ):
                yield a, b

    @cached_property
    def uniform_track_lanes(self) -> tuple[dict[int, int], set[tuple[int, int]]]:
        """Item-to-lane index and direct bonds between continuous uniform centrelines."""
        from kicad_tools.router.connectivity import _UnionFind

        runs = _UnionFind()
        continuous: set[tuple[int, int]] = set()
        for a, b in self._straight_track_bonds():
            first, second = self.items[a], self.items[b]
            if first.half_width != second.half_width:
                continue
            p, q = first.endpoints
            r, s = second.endpoints
            if collinear_overlap_length(p, q, r, s) is not None:
                runs.union(a, b)
                continuous.add((a, b))
        return {i: runs.find(i) for bond in continuous for i in bond}, continuous

    @cached_property
    def split_track_carriers(self) -> dict[int, list[frozenset[int]]]:
        """PCB segment indices jointly covering a narrower stroke across a cut in one lane."""
        from shapely.ops import unary_union  # type: ignore[import-untyped]

        lanes, _ = self.uniform_track_lanes
        candidates: dict[tuple[int, int], set[int]] = {}
        for a, b in self._straight_track_bonds():
            if self.items[a].half_width > self.items[b].half_width:
                a, b = b, a
            if b in lanes and self.items[a].half_width < self.items[b].half_width:
                candidates.setdefault((a, lanes[b]), set()).add(b)

        covered: dict[int, list[frozenset[int]]] = {}
        for (a, _), neighbors in candidates.items():
            if len(neighbors) < 2:
                continue
            narrow = self.items[a]
            carriers = frozenset(self.items[i].key[1] for i in neighbors)
            if not carriers.isdisjoint(self.covered_tracks.get(narrow.key[1], ())):
                continue
            if unary_union([self.items[i].geom for i in neighbors]).covers(narrow.geom):
                covered.setdefault(narrow.key[1], []).append(carriers)
        return covered

    @cached_property
    def _straight_segment_geoms(self) -> dict[int, Any]:
        return {
            item.key[1]: item.geom
            for item in self.items
            if item.kind == TRACK and item.key[0] == "segment"
        }

    def carriers_cover(self, narrow: int, carriers: frozenset[int] | set[int]) -> bool:
        """Whether the union of ``carriers`` wholly covers straight segment ``narrow``.

        A covering run from :attr:`split_track_carriers` may include an
        off-route track whose round cap merely touches the buried stroke;
        whether the stroke is carried by *declared* copper is decided by the
        subset of the run that is on the resolved path, so the caller passes
        that subset here and the union is re-tested without it (#10085).
        """
        from shapely.ops import unary_union

        geoms = self._straight_segment_geoms
        target = geoms.get(narrow)
        pieces = [geoms[i] for i in carriers if i in geoms]
        return target is not None and bool(pieces) and unary_union(pieces).covers(target)

    def _covered_tracks(self, *, collinear_only: bool) -> dict[int, set[int]]:
        covered: dict[int, set[int]] = {}
        for a, b in self._straight_track_bonds():
            first, second = self.items[a], self.items[b]
            p, q = first.endpoints
            r, s = second.endpoints
            if collinear_only and collinear_overlap_length(p, q, r, s) is None:
                continue
            i, j = first.key[1], second.key[1]
            if first.geom.covers(second.geom):
                covered.setdefault(j, set()).add(i)
            elif second.geom.covers(first.geom):
                covered.setdefault(i, set()).add(j)
        return covered

    def components(self) -> list[list[int]]:
        """Item indices per component, ordered by first item."""
        groups: dict[int, list[int]] = {}
        for index, root in enumerate(self.component):
            groups.setdefault(root, []).append(index)
        return list(groups.values())

    def preserves_connections(self, previous: CopperContactGraph) -> bool:
        """Whether every previous group still connects after a geometry-only edit.

        Existing items keep their source keys. Additional tracks and joins
        between previously separate groups are allowed.
        """
        membership = {
            (item.kind, item.key): group
            for item, group in zip(self.items, self.component, strict=True)
        }
        destinations: dict[int, int] = {}
        for item, old_group in zip(previous.items, previous.component, strict=True):
            new_group = membership.get((item.kind, item.key))
            if new_group is None or destinations.setdefault(old_group, new_group) != new_group:
                return False
        return True

    def _kinds(self, members: list[int]) -> set[str]:
        return {self.items[i].kind for i in members}

    def pad_components(self) -> list[list[CopperItem]]:
        """Pad items grouped by component (components without pads dropped)."""
        out: list[list[CopperItem]] = []
        for members in self.components():
            pads = [self.items[i] for i in members if self.items[i].kind == PAD]
            if pads:
                out.append(pads)
        return out

    def fill_bonded_pads(self) -> set[Any]:
        """Keys of pads whose component contains fill copper (Issue #6315)."""
        bonded: set[Any] = set()
        for members in self.components():
            if FILL in self._kinds(members):
                bonded.update(self.items[i].key for i in members if self.items[i].kind == PAD)
        return bonded

    def terminal_components(self) -> list[list[int]]:
        """Components holding a pad or a fill solid."""
        return [m for m in self.components() if self._kinds(m) & {PAD, FILL}]

    def orphan_components(self) -> list[list[int]]:
        """Track/via-only fragments that reach no pad and no fill."""
        return [m for m in self.components() if not self._kinds(m) & {PAD, FILL}]

    def is_fill_only(self, members: list[int]) -> bool:
        """True for a component made solely of fill copper (no pad/via/track)."""
        return self._kinds(members) == {FILL}

    def fill_only_components(self) -> list[list[int]]:
        """Lone fill islands: components whose every item is fill copper.

        ``kicad-cli pcb drc`` does not report these as unconnected items; a
        fill island only becomes one once a track or via sits on it.
        """
        return [m for m in self.components() if self.is_fill_only(m)]

    def counted_components(self) -> list[list[int]]:
        """Components KiCad's ratsnest counts: everything but lone fill islands."""
        return [m for m in self.components() if not self.is_fill_only(m)]

    def open_count(self) -> int:
        """Remaining ratsnest connections (KiCad parity).

        Counted components - 1, where a counted component holds at least one
        pad, via or track.  Lone fill islands are excluded.
        """
        return max(len(self.counted_components()) - 1, 0)


def _expand_copper_layers(cv: ConnectivityValidator, layers: list[str]) -> frozenset[str]:
    """Concrete copper layers of a pad layer list (``*.Cu`` and ``F&B.Cu`` aware)."""
    out: set[str] = set()
    for layer in layers:
        if layer == "F&B.Cu":
            out.update(("F.Cu", "B.Cu"))
        elif layer == "*.Cu":
            out.update(cv._copper_layer_order())
        elif layer.endswith(".Cu"):
            out.add(layer)
    return frozenset(out)


def _fill_layer(zone: Any, index: int) -> str:
    """Layer of ``zone.filled_polygons[index]`` (duck-typed zones fall back)."""
    getter = getattr(zone, "filled_polygon_layer", None)
    return str(getter(index)) if getter is not None else str(zone.layer)


def _close(a: tuple[float, float], b: tuple[float, float]) -> bool:
    return (a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 < _TOLERANCE * _TOLERANCE


def _area_contact(a: Any, b: Any) -> bool:
    if not a.intersects(b):
        return False
    return bool(a.intersection(b).area > CONTACT_AREA_EPSILON)


def _edge_contact(a: Any, b: Any) -> bool:
    """Exact outlines touch: they overlap or meet within ``_TOUCH`` (#6490)."""
    return bool(a.distance(b) <= _TOUCH)


def _straight_track_item(index: int, seg: Segment) -> CopperItem | None:
    from shapely.geometry import LineString, Point  # type: ignore[import-untyped]

    # In-memory edits can bypass the checks in the parser and add_trace().
    require_finite_track(seg.start, seg.end)
    poly = segment_copper_polygon(seg.start, seg.end, seg.width)
    if poly is None:
        return None
    line = Point(seg.start) if seg.start == seg.end else LineString([seg.start, seg.end])
    return CopperItem(
        kind=TRACK,
        key=("segment", index),
        net=seg.net_number,
        layers=frozenset({seg.layer}),
        geom=poly,
        line=line,
        half_width=max(seg.width or 0.0, 0.0) / 2.0,
        endpoints=(seg.start, seg.end),
    )


def collect_copper_items(
    cv: ConnectivityValidator,
    net_number: int | None = None,
    *,
    include_all_pads: bool = False,
) -> list[CopperItem]:
    """Collect copper geometry with the pad selection used by connectivity.

    For clearance checks, ``include_all_pads`` also includes pads omitted from
    connectivity by their footprint reference or pad number, such as fiducials.
    Each item's layer set identifies the copper layers on which it is present.
    A pad whose padstack :func:`padstack_copper_outlines` resolves is present
    with its modeled land on each resolved layer (Issue #11465). Layers
    without a modeled land use the pad's front outline.
    """
    from shapely.geometry import LineString, Point
    from shapely.ops import unary_union

    pcb = cv.pcb
    items: list[CopperItem] = []

    def wanted(net: int) -> bool:
        return net_number is None or net == net_number

    for fi, fp in enumerate(pcb.footprints):
        if not include_all_pads and (not fp.reference or fp.reference.startswith("#")):
            continue
        for pi, pad in enumerate(fp.pads):
            if not wanted(pad.net_number):
                continue
            if not include_all_pads and net_number is None and pad.number in (None, ""):
                continue
            geom = pad_copper_outline(pad, fp.position, fp.rotation)
            if geom is None:
                continue
            layers = _expand_copper_layers(cv, pad.layers)
            stack = padstack_copper_outlines(fp, pad, layers) or None
            if stack is not None:
                for layer in layers - stack.keys():
                    stack[layer] = geom
            items.append(
                CopperItem(
                    kind=PAD,
                    key=(fi, pi),
                    net=pad.net_number,
                    layers=layers,
                    geom=unary_union(list(stack.values())) if stack is not None else geom,
                    center=pad_board_center(pad, fp.position, fp.rotation),
                    exact=pad_outline_is_exact(pad),
                    layer_geoms=stack,
                )
            )

    for index, via in enumerate(pcb.vias):
        if not wanted(via.net_number):
            continue
        radius = max(getattr(via, "size", 0.0) or 0.0, 0.0) / 2.0
        if radius > 0:
            disk = Point(via.position).buffer(radius, quad_segs=64)
            annulus = cv._physical_via_annulus(via)
        else:
            disk = annulus = Point(via.position)
        items.append(
            CopperItem(
                kind=VIA,
                key=index,
                net=via.net_number,
                layers=cv._via_bridged_layers(via.layers),
                geom=disk,
                center=via.position,
                radius=radius,
                annulus=annulus,
            )
        )

    for index, seg in enumerate(pcb.segments):
        if not wanted(seg.net_number):
            continue
        item = _straight_track_item(index, seg)
        if item is not None:
            items.append(item)

    # Duck-typed boards (tests, adapters) may carry no arcs attribute.
    for index, arc in enumerate(getattr(pcb, "arcs", None) or ()):
        if not wanted(arc.net_number):
            continue
        # Same tessellation bound as NetStatusAnalyzer._segment_poly.
        error = min(0.00001, arc.width / 1000)
        radius = arc.width / 2
        step = 4 * math.asin(math.sqrt(min(error / (2 * radius), 0.5)))
        quad_segs = max(16, math.ceil(math.pi / (2 * step)))
        line = LineString(arc.centerline_points(error))
        items.append(
            CopperItem(
                kind=TRACK,
                key=("arc", index),
                net=arc.net_number,
                layers=frozenset({arc.layer}),
                geom=line.buffer(radius, quad_segs=quad_segs),
                line=line,
                half_width=radius,
                endpoints=(arc.start, arc.end),
                straight=False,
            )
        )

    for zone_index, zone in enumerate(pcb.zones):
        if not wanted(zone.net_number):
            continue
        for fill_index, points in enumerate(zone.filled_polygons):
            region = cv._fill_solid_region(points)
            if region is None:
                continue
            layer = _fill_layer(zone, fill_index)
            # One stored ``filled_polygon`` is one KiCad connectivity item,
            # even when repairing its fractured contour yields several
            # solids: KiCad keeps them joined through the fracture bridges
            # (fresh lattice board 03 reports 0 unconnected with three such
            # pieces on its B.Cu GND fill).
            items.append(
                CopperItem(
                    kind=FILL,
                    key=(zone_index, fill_index),
                    net=zone.net_number,
                    layers=frozenset({layer}),
                    geom=region,
                    zone=zone_index,
                )
            )
    return items


def track_replacement_keeps_contacts(
    pcb: PCB, removed: Sequence[Segment], replacement: Sequence[Segment]
) -> bool:
    """Check direct copper bonds before replacing a connected, single-layer run.

    The removed segments are from this board. Find their contacts with the
    connectivity graph's predicates, including mid-track landings and pad edges.
    """
    from kicad_tools.validate.connectivity import ConnectivityValidator

    if not removed or not replacement:
        return False
    net, layer = removed[0].net_number, removed[0].layer
    if any(seg.net_number != net or seg.layer != layer for seg in (*removed, *replacement)):
        return False
    removed_ids = {id(seg) for seg in removed}
    removed_keys = {("segment", i) for i, seg in enumerate(pcb.segments) if id(seg) in removed_ids}
    items = collect_copper_items(ConnectivityValidator(pcb), net, include_all_pads=True)
    old_tracks = [item for item in items if item.key in removed_keys]
    if len(old_tracks) != len(removed):
        return False
    new_tracks = []
    for index, seg in enumerate(replacement):
        track = _straight_track_item(index, seg)
        if track is None:
            return False
        new_tracks.append(track)
    for item in items:
        if item.key in removed_keys or layer not in item.layers:
            continue
        if not any(_bonded(track, item) for track in old_tracks):
            continue
        if item.kind == TRACK:
            # Tangent track caps can become an open on the saved board (#10781).
            # Require copper penetration at a new landing, as for pads and vias.
            kept = any(_track_reaches(track, item.line, item.half_width) for track in new_tracks)
        else:
            kept = any(_bonded(track, item) for track in new_tracks)
        if not kept:
            return False
    return True


def _track_reaches(track: CopperItem, target: Any, extra: float) -> bool:
    """Track centreline within ``half_width + extra - 1 um`` of ``target``.

    ``extra`` is zero for a pad outline, the radius for a via centre point,
    or the other track's half-width for its centreline.
    """
    dist = track.line.distance(target)
    if dist == 0.0 and extra == 0.0:
        return True
    return bool(dist < track.half_width + extra - _PENETRATION)


def _bonded(a: CopperItem, b: CopperItem) -> bool:
    """Decide contact between two items already known to share a layer.

    The copper compared is each item's on a layer they share. Only a padstack
    pad has a different land per layer (:attr:`CopperItem.layer_geoms`); every
    other pair is decided once on its single geometry.
    """
    if a.layer_geoms is None and b.layer_geoms is None:
        return _bonded_on(a, b, a.geom, b.geom)
    return any(
        _bonded_on(a, b, a.geom_on(layer), b.geom_on(layer)) for layer in a.layers & b.layers
    )


def bonded_layers(a: CopperItem, b: CopperItem) -> frozenset[str]:
    """Layers on which an already bonded pair meets, respecting padstack lands."""
    shared = a.layers & b.layers
    if a.layer_geoms is None and b.layer_geoms is None:
        return shared
    return frozenset(
        layer for layer in shared if _bonded_on(a, b, a.geom_on(layer), b.geom_on(layer))
    )


def _bonded_on(a: CopperItem, b: CopperItem, geom_a: Any, geom_b: Any) -> bool:
    """Contact between ``a`` and ``b`` on one shared layer, by their copper there."""
    if _KIND_ORDER[a.kind] > _KIND_ORDER[b.kind]:
        a, b = b, a
        geom_a, geom_b = geom_b, geom_a
    kinds = (a.kind, b.kind)
    if kinds == (PAD, PAD):
        if a.center is not None and b.center is not None and _close(a.center, b.center):
            return True
        if a.exact and b.exact:
            return _edge_contact(geom_a, geom_b)
        return bool(geom_a.intersects(geom_b))
    if kinds == (PAD, VIA):
        if a.center is not None and b.center is not None and _close(a.center, b.center):
            return True
        if a.exact:
            return _area_contact(geom_a, b.annulus)
        from shapely.geometry import Point

        return bool(geom_a.intersects(Point(b.center)))
    if kinds == (PAD, TRACK):
        if a.center is not None and any(_close(a.center, p) for p in b.endpoints):
            return True
        return _track_reaches(b, geom_a, 0.0)
    if kinds == (PAD, FILL):
        if a.exact:
            return _edge_contact(geom_a, geom_b)
        return bool(geom_a.intersects(geom_b))
    if kinds == (VIA, VIA):
        if a.center is not None and b.center is not None and _close(a.center, b.center):
            return True
        return _area_contact(a.annulus, b.annulus)
    if kinds == (VIA, TRACK):
        if a.center is not None and any(_close(a.center, p) for p in b.endpoints):
            return True
        if a.radius <= 0:
            return False
        from shapely.geometry import Point

        return _track_reaches(b, Point(a.center), a.radius)
    if kinds == (VIA, FILL):
        return bool(a.annulus.intersects(b.geom))
    if kinds == (TRACK, TRACK):
        # Endpoint tolerance only rescues width-less (degenerate) fixtures:
        # real copper 0.009 mm apart is not contact (Issue #4176).
        degenerate = a.half_width <= 0 or b.half_width <= 0
        if degenerate and any(_close(p, q) for p in a.endpoints for q in b.endpoints):
            return True
        if a.straight and b.straight:
            (a0, a1), (b0, b1) = a.endpoints, b.endpoints
            return segments_copper_touch(a0, a1, 2 * a.half_width, b0, b1, 2 * b.half_width)
        return bool(a.geom.intersects(b.geom))
    if kinds == (TRACK, FILL):
        return bool(a.geom.intersects(b.geom))
    # FILL - FILL of different zones (same-zone pairs are decided by the
    # stroke-adjacency pass, Issue #5362).
    if a.zone == b.zone:
        return False
    return bool(a.geom.intersects(b.geom))


def _adjacent_fill_pairs(
    regions: Sequence[Any | None],
    fill_layers: Sequence[str],
    reach: float,
) -> list[tuple[int, int]]:
    """Position pairs of same-layer fill solids within ``reach`` of each other.

    ``reach`` is the summed stroke half-width the two stored outlines are
    inflated by to recover real copper (Issue #5362); the limit is inclusive.
    Callers group fragments by zone and skip solid-encoded fills.  Uses an
    ``STRtree`` ``dwithin`` query so a zone fractured into hundreds of
    ``filled_polygon`` entries costs O(n log n) rather than O(n^2) pairwise
    ``distance`` calls.  Returns *positions within the inputs*, not
    board-level indices; a ``None`` region keeps its position but never pairs.
    """
    from shapely.strtree import STRtree  # type: ignore[import-untyped]

    indices = [i for i, region in enumerate(regions) if region is not None]
    if len(indices) < 2:
        return []
    tree = STRtree([regions[i] for i in indices])
    pairs: list[tuple[int, int]] = []
    for position, i in enumerate(indices):
        for candidate in tree.query(regions[i], predicate="dwithin", distance=reach):
            other = int(candidate)
            if other <= position:
                continue
            j = indices[other]
            if fill_layers[i] == fill_layers[j]:
                pairs.append((i, j))
    return pairs


def build_copper_contact_graph(
    cv: ConnectivityValidator,
    net_number: int | None = None,
    *,
    with_bonds: bool = False,
) -> CopperContactGraph:
    """Build the copper-contact graph for one net, or label-free for the board.

    Args:
        cv: Validator supplying the board and its layer/fill helpers.
        net_number: Restrict the graph to items carrying this net.  ``None``
            includes every item on the board and never consults a net label
            (the independent-LVS partition, Issue #3742).
        with_bonds: Record the full bonded edge set in
            :attr:`CopperContactGraph.bonds`, cycles included.  Costs one
            ``_bonded`` predicate per already-connected candidate pair
            (the default skips those via union-find, which is why its
            bonds -- when inspected -- would form a spanning forest);
            component labels are identical either way and never need the
            closing edges, so the default stays off the hot LVS path.

    Requires shapely (callers keep their own core-only fallbacks).
    """
    from shapely.strtree import STRtree

    items = collect_copper_items(cv, net_number)
    parent = list(range(len(items)))

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def union(left: int, right: int) -> None:
        lr, rr = find(left), find(right)
        if lr != rr:
            parent[rr] = lr

    bonds: list[tuple[int, int]] = []
    if len(items) > 1:
        tree = STRtree([item.geom for item in items])
        left, right = tree.query(
            [item.geom for item in items], predicate="dwithin", distance=_TOLERANCE * 1.01
        )
        for a, b in zip(left.tolist(), right.tolist(), strict=True):
            if a >= b:
                continue
            ia, ib = items[a], items[b]
            if not ia.layers & ib.layers:
                continue
            if not with_bonds and find(a) == find(b):
                continue
            if _bonded(ia, ib):
                if with_bonds:
                    bonds.append((a, b))
                union(a, b)

    # Same-zone fill fragments: continuous iff their REAL copper meets, which
    # depends on the fill encoding (Issue #5362): ``fill_inflation`` is
    # ``min_thickness / 2`` on a stroked fill and zero on a solid one.
    zone_fills: dict[int, list[int]] = {}
    for index, item in enumerate(items):
        if item.kind == FILL:
            zone_fills.setdefault(item.zone, []).append(index)
    for zone_index, members in zone_fills.items():
        zone = cv.pcb.zones[zone_index]
        inflation = zone.fill_inflation() if hasattr(zone, "fill_inflation") else 0.0
        if inflation <= 0.0 or len(members) < 2:
            continue
        geoms = [items[i].geom for i in members]
        layers = [next(iter(items[i].layers)) for i in members]
        for a_pos, b_pos in _adjacent_fill_pairs(geoms, layers, 2.0 * inflation):
            if with_bonds:
                bonds.append(
                    (min(members[a_pos], members[b_pos]), max(members[a_pos], members[b_pos]))
                )
            union(members[a_pos], members[b_pos])

    return CopperContactGraph(
        items=items, component=[find(i) for i in range(len(items))], bonds=bonds
    )


def pad_items_by_key(graph: CopperContactGraph) -> dict[Any, CopperItem]:
    """Map ``(footprint_index, pad_index)`` -> pad item."""
    return {item.key: item for item in graph.items if item.kind == PAD}


def describe_item(cv: ConnectivityValidator, item: CopperItem) -> tuple[str, str]:
    """Stable id and human description for a relationship endpoint."""
    if item.kind == PAD:
        fi, pi = item.key
        fp = cv.pcb.footprints[fi]
        pad = fp.pads[pi]
        name = f"{fp.reference}.{pad.number}"
        return f"pad:{name}", f"Pad {name}"
    if item.kind == VIA:
        return f"via:{item.key}", f"Via {item.key}"
    if item.kind == TRACK:
        kind, index = item.key
        label = "Segment" if kind == "segment" else "Arc"
        return f"{kind}:{index}", f"{label} {index}"
    zone_index, fill_index = item.key
    layer = next(iter(item.layers))
    item_id = f"zone[{zone_index}].fill[{fill_index}]@{layer}"
    return item_id, f"Zone island {item_id}"


# Slack (mm) between a stored fill and its zone outline before the fill is
# treated as stale.  A refill never writes copper outside the outline; this
# only absorbs coordinate rounding.
_OUTLINE_SLACK = 0.02
# Overlap area (mm^2) with foreign-net copper above which a fill is stale: a
# fresh refill always leaves a clearance moat around other nets' copper.
_FOREIGN_OVERLAP_AREA = 1e-4


def _no_pour_rule_areas(cv: ConnectivityValidator) -> list[tuple[frozenset[str], Any]]:
    """``(layers, polygon)`` for every rule area that excludes copper pours."""
    from shapely.geometry import Polygon

    out: list[tuple[frozenset[str], Any]] = []
    for zone in [*cv.pcb.rule_areas, *cv.pcb.footprint_rule_areas]:
        if zone.keepout is None or zone.keepout.copperpour_allowed or len(zone.polygon) < 3:
            continue
        layers: set[str] = set()
        for name in zone.layers or [zone.layer]:
            if name == "*.Cu":
                layers.update({"F.Cu", "B.Cu"} | {f"In{n}.Cu" for n in range(1, 31)})
            elif name == "F&B.Cu":
                layers.update({"F.Cu", "B.Cu"})
            else:
                layers.add(name)
        area = Polygon(zone.polygon)
        out.append((frozenset(layers), area if area.is_valid else area.buffer(0)))
    return out


def _current_fill_indices(
    cv: ConnectivityValidator, items: list[CopperItem], net_number: int
) -> set[int]:
    """Indices of ``FILL`` items that look like a CURRENT refill (Issue #10136).

    The stored ``filled_polygon`` data is only evidence of copper while it
    matches the board it sits on.  A fill is rejected when

    * its zone has no outline polygon, or the fill is a stroked encoding
      (the stored outline is then not the real copper), or
    * the fill reaches outside its zone's outline (the outline was edited
      after the last refill), or
    * the fill overlaps another net's pad, via or track by positive area (a
      fresh refill always retreats from foreign copper, so the copper was
      routed after the last refill), or
    * the fill overlaps by positive area a rule area that excludes copper
      pours on a shared layer (a refill carves that region out, so the rule
      area was added after the last refill).

    Rejected fills simply do not exist for the caller's purposes.
    """
    from shapely.geometry import Polygon
    from shapely.strtree import STRtree

    foreign = [
        item
        for item in collect_copper_items(cv, None)
        if item.kind in (PAD, VIA, TRACK) and item.net != net_number
    ]
    tree = STRtree([item.geom for item in foreign]) if foreign else None
    no_pour = _no_pour_rule_areas(cv)
    outlines: dict[int, Any] = {}
    current: set[int] = set()
    for index, item in enumerate(items):
        if item.kind != FILL:
            continue
        zone = cv.pcb.zones[item.zone]
        if zone.is_stroked_fill() or len(zone.polygon) < 3:
            continue
        if item.zone not in outlines:
            outline = Polygon(zone.polygon)
            outlines[item.zone] = (outline if outline.is_valid else outline.buffer(0)).buffer(
                _OUTLINE_SLACK
            )
        if not outlines[item.zone].covers(item.geom):
            continue
        if any(
            layers & item.layers and area.intersection(item.geom).area > _FOREIGN_OVERLAP_AREA
            for layers, area in no_pour
        ):
            continue
        if tree is not None:
            hits = tree.query(item.geom, predicate="intersects")
            if any(
                foreign[hit].geom_on(layer).intersection(item.geom).area > _FOREIGN_OVERLAP_AREA
                for hit in hits.tolist()
                for layer in foreign[hit].layers & item.layers
            ):
                continue
        current.add(index)
    return current


def pads_bonded_to_plane(
    cv: ConnectivityValidator,
    net_number: int,
    plane_layers: frozenset[str] | None,
) -> dict[tuple[int, int], str]:
    """Pads of ``net_number`` provably bonded to the net's plane by fill (Issue #10136).

    A pad qualifies only when ALL of these hold on the board as written:

    1. it touches CURRENT filled copper of its own net on one of its layers
       (:func:`_current_fill_indices`), and the zone's effective connection to
       that pad (the pad's / footprint's ``zone_connect`` override, else the
       zone's ``connect_pads``) is not ``none`` -- a zone outline, a stale
       fill, or a disabled pad connection is no bond;
    2. that bond reaches the *intended plane component*: the same-net contact
       component (fill, vias, tracks) holding the most current fill area on
       ``plane_layers``.  ``None`` means "a layer other than the pad's own".
       Unlike :meth:`CopperContactGraph.fill_bonded_pads`, which accepts ANY
       fill in the component, a pad on an isolated surface island is rejected.

    Returns ``{(footprint_index, pad_index): reason}``; absent pads need a
    cross-layer path.  Requires shapely (callers guard).
    """
    from kicad_tools.validate.rules.thermal_asymmetry import NONE, effective_mode

    graph = build_copper_contact_graph(cv, net_number, with_bonds=True)
    items = graph.items
    current = _current_fill_indices(cv, items, net_number)
    usable = {i for i, item in enumerate(items) if item.kind != FILL or i in current}

    def pad_bond_allowed(pad_item: CopperItem, fill_item: CopperItem) -> bool:
        fi, pi = pad_item.key
        footprint = cv.pcb.footprints[fi]
        zone = cv.pcb.zones[fill_item.zone]
        mode = effective_mode(
            footprint.pads[pi], zone.connect_pads, getattr(footprint, "zone_connect", None)
        )
        return mode != NONE

    parent = list(range(len(items)))

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    direct_fill: dict[int, list[int]] = {}
    for a, b in graph.bonds:
        if a not in usable or b not in usable:
            continue
        ia, ib = items[a], items[b]
        if {ia.kind, ib.kind} == {PAD, FILL}:
            pad_idx, fill_idx = (a, b) if ia.kind == PAD else (b, a)
            if not pad_bond_allowed(items[pad_idx], items[fill_idx]):
                continue
            direct_fill.setdefault(pad_idx, []).append(fill_idx)
        parent[find(b)] = find(a)

    def on_plane(item: CopperItem, pad_layers: frozenset[str] | None = None) -> bool:
        if plane_layers is not None:
            return bool(item.layers & plane_layers)
        return pad_layers is not None and not item.layers <= pad_layers

    # The intended plane component carries the most current plane-layer fill.
    # The plane is resolved from the copper, not from the caller's target layer
    # (which follows zone order): when the net has current fill on inner
    # layers those are the plane; otherwise the caller's layers apply.
    inner = frozenset(
        layer
        for index in current
        for layer in items[index].layers
        if layer.startswith("In") and layer.endswith(".Cu")
    )
    if inner:
        plane_layers = inner
    plane_area: dict[int, float] = {}
    for index in current:
        item = items[index]
        if plane_layers is None or item.layers & plane_layers:
            plane_area[find(index)] = plane_area.get(find(index), 0.0) + item.geom.area
    if not plane_area:
        return {}
    plane_root = max(plane_area, key=lambda root: plane_area[root])

    bonded: dict[tuple[int, int], str] = {}
    for pad_idx, fills in direct_fill.items():
        pad_item = items[pad_idx]
        if find(pad_idx) != plane_root:
            continue
        # The component must hold fill on a plane layer that is not merely the
        # pad's own surface layer: an isolated surface island is no plane.
        reaches = any(
            on_plane(items[i], pad_item.layers) and not items[i].layers <= pad_item.layers
            for i in current
            if find(i) == plane_root
        )
        if not reaches:
            continue
        fill_layers = sorted({layer for i in fills for layer in items[i].layers})
        bonded[pad_item.key] = (
            f"already bonded to the plane by current {', '.join(fill_layers)} filled copper "
            "(solid or thermal connection reaches the plane component)"
        )
    return bonded


__all__ = [
    "CopperContactGraph",
    "CopperItem",
    "build_copper_contact_graph",
    "collect_copper_items",
    "describe_item",
    "pad_items_by_key",
    "pads_bonded_to_plane",
]
