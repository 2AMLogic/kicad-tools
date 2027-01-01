"""Opt-in physical gap check on the boundary of the per-layer copper union.

Electrical net membership never excludes a candidate. Joining primitive edges
are removed by union before measuring air between facing boundary edges.

Epic #5509 Phase 4d scope note
-------------------------------
This module is named in issue #5857's group-18 file list, but
:func:`check_physical_copper_gap` is not switched onto Epic #5509's shared
exact-geometry kernel (the one ``router/clearance_shapes.py`` and
``validate/clearance_shapes.py`` both translate into).  The kernel answers
one question -- the gap between two *named* shapes (a segment, a via, a pad,
a zone fill, the board edge) -- and this check asks a different one: scan the
boundary of the whole per-layer copper **union** (every object on that layer
merged into one shapely geometry, regardless of net) for any two facing
boundary edges closer than the slit threshold, with no electrical-pair
identity at all.  There is no kernel call this rewrites, since the predicate
itself (facing-edge screening over an arbitrary merged polygon's boundary) has
no (shape, shape) counterpart in the kernel's fifteen pair kinds.  The pad
model it imports (:func:`~kicad_tools.validate.rules.clearance._pad_polygon`
via :func:`~kicad_tools.validate.rules.clearance._pad_on_layer` /
:func:`~kicad_tools.validate.rules.clearance._repair_fill_polygon`) is
already the canonical reference model the kernel's own ``KPad`` was ported
*from* (Phase 1b), so this module stays in lock-step with the dedup even
though it never calls the kernel module directly.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from functools import cache
from typing import Any

from ...schema.pcb import _fill_token_is_filled
from ..copper_refs import board_origin, segment_ref, via_ref
from ..violations import DRCResults, DRCViolation
from .clearance import (
    _pad_has_no_copper,
    _pad_on_layer,
    _pad_polygon,
    _repair_fill_polygon,
    _transform_pad_position,
)

# Polygon approximation and comparison tolerance, in millimetres.
TOLERANCE = 0.001
# Coordinate subtraction can place an exact fab band edge a few ulps below
# its decimal value. One picometre is well below KiCad's nanometre grid.
_BAND_EDGE_EPS_MM = 1e-9
# Per-end shave of a gap connector for the cheap copper-crossing prefilter; twice
# this stays within the 1e-8 mm overlap threshold, so results are unchanged.
_CONNECTOR_SHAVE_MM = 4e-9
# Both boundaries must face the gap within 60 degrees, and at least one
# within 25 degrees. The router uses the 60-degree threshold to derive the
# same-net pad union depth because a via that barely overlaps its own pad
# leaves a wedge that this screen still grades (issue #9424).
FACING_COS_FIRST = math.cos(math.radians(25))
FACING_COS_SECOND = 0.5

# Fab-view gap bands are NOT constants anymore (issue #8938): they come from
# the resolved stackup's ``dfm_thresholds`` entry via :class:`FabGapPolicy`,
# resolved by the CLI into ``DRCChecker(fab_view_gap_policy=...)``.  The mask
# bridge below stays a constant: it is the only copper-weight-dependent
# threshold in this module and only judges a declared 2 oz outer weight.
FAB_VIEW_MASK_BRIDGE_2OZ_MM = 0.20  # pad-to-pad mask-bridge spacing on 2 oz copper
FAB_VIEW_MASK_BRIDGE_OZ = 2.0

# Solder mask exists only as F.Mask / B.Mask, which sit over F.Cu / B.Cu, so a
# mask bridge is definitionally an outer-layer feature (Issue #8913).  Same
# spelling as ``validate/pour_ampacity.py`` and ``rules/ampacity.py``.
_EXTERNAL_LAYERS = ("F.Cu", "B.Cu")


@dataclass
class CopperSource:
    geometry: Any
    layer: str
    net: str
    identity: str
    kind: str = ""
    # Issue #9420: position of the owning footprint in ``pcb.footprints`` (pads
    # only; "" for tracks/vias/zones).  An index, not the reference or uuid, so
    # two footprints sharing a reference or a hand-duplicated uuid never alias.
    footprint: str = ""
    # Stable across a repair even when the geometry-based public identity changes.
    witness: str = ""


@dataclass(frozen=True)
class CopperGap:
    """An open facing-edge gap, including the sources that own its two ends."""

    distance: float
    nets: tuple[str, ...]
    ids: tuple[str, ...]
    kinds: set[str]
    a: Any
    b: Any
    layer: str
    witnesses: tuple[str, ...] = ()


@dataclass(frozen=True)
class SlitGrade:
    """How one checker grades a measured slit (Issue #12043).

    ``headline`` names the gap and its limit; the finding's message is the
    headline, the closest boundaries and ``suffix``, in that order.
    """

    severity: str
    headline: str
    required_value: float | None = None
    fab_band: str | None = None
    suffix: str = ""


# The board's copper, on demand: ``_collect(pcb)`` or a wrapper that answers
# it once for several judgments over the same board.
CollectCopper = Callable[[], tuple[list[CopperSource], list[str]]]


@dataclass(frozen=True)
class GapBand:
    """One population's fab-view severity bands, in millimetres (issue #8938).

    A gap strictly below :attr:`error_edge_mm` is an ``error``; a gap between
    the error edge and :attr:`detection_edge_mm` is a ``warning``; a gap at or
    above the detection edge is not a fab finding for this population (the fab
    does not flag it).

    The two recorded edges are **not** consistently ordered across stackups:
    for ``4layer_2oz`` ``pad_spacing`` the table records ``warning_mm`` (0.13)
    *below* ``danger_mm`` (0.15) -- the tighter edge errors, the looser warns,
    which reproduces the fab's recorded 8 danger / 2 warning counts.  Band
    logic must never assume ``danger_mm <= warning_mm``.
    """

    danger_mm: float
    warning_mm: float | None

    def __post_init__(self) -> None:
        if not math.isfinite(self.danger_mm) or self.danger_mm <= 0:
            raise ValueError(f"danger_mm must be finite and positive, got {self.danger_mm!r}")
        if self.warning_mm is not None and (
            not math.isfinite(self.warning_mm) or self.warning_mm <= 0
        ):
            raise ValueError(f"warning_mm must be finite and positive, got {self.warning_mm!r}")

    @property
    def error_edge_mm(self) -> float:
        """The tighter edge: a gap below it is an error.

        With no recorded ``warning_mm`` this is simply ``danger_mm`` -- an
        explicitly absent warning band is *not* defaulted to 0 or copied from
        the danger edge silently; it means the fab's warning tier is unknown
        and unused here (documented in the stackup's ``PARITY_TABLE`` row).
        """
        if self.warning_mm is None:
            return self.danger_mm
        return min(self.danger_mm, self.warning_mm)

    @property
    def detection_edge_mm(self) -> float:
        """Gaps at or above this edge are not fab findings for this population."""
        if self.warning_mm is None:
            return self.danger_mm
        return max(self.danger_mm, self.warning_mm)

    def severity_for(self, distance_mm: float) -> str | None:
        """``"error"`` / ``"warning"`` / ``None`` (not a fab finding)."""
        if distance_mm < self.error_edge_mm - _BAND_EDGE_EPS_MM:
            return "error"
        if distance_mm < self.detection_edge_mm - _BAND_EDGE_EPS_MM:
            return "warning"
        return None


@dataclass(frozen=True)
class FabGapPolicy:
    """Fab-view bands per copper population, from a ``dfm_thresholds`` entry.

    The JLCDFM categories this rule spans get one band each:

    * ``pad`` -- a pad is on either side of the gap (the fab's ``pad_spacing``);
    * ``trace`` -- no pad and no zone fill involved (the fab's ``trace_spacing``).

    Zone-fill (pour) gaps are their own population and are **not tiered**:
    JLCDFM does not judge zone-fill clearance -- on the recorded #8938 board
    1,516 pour-to-pad gaps at 0.10-0.13 mm went unflagged -- so in fab view
    they report at ``info`` and never block.
    """

    trace: GapBand
    pad: GapBand
    stackup_key: str | None = None  # provenance: the resolved dfm_thresholds key
    inner_trace: GapBand | None = None

    def band_for(self, layer: str, kinds: set[str]) -> tuple[str, GapBand]:
        """Select the physical spacing band for a non-pour copper gap.

        A construction can specify a separate inner-foil spacing. Its SMD
        pad-spacing figure describes the external lands. Through-hole pad
        copper on an inner layer is measured against the inner copper band.
        Entries without a layer split keep their recorded population bands.
        """
        if self.inner_trace is not None and layer not in _EXTERNAL_LAYERS:
            return "trace", self.inner_trace
        if "pad" in kinds:
            return "pad", self.pad
        return "trace", self.trace

    @property
    def detection_edge_mm(self) -> float:
        """The widest population edge: the pair-prefilter distance."""
        bands = (self.trace, self.pad, self.inner_trace)
        return max(band.detection_edge_mm for band in bands if band is not None)


def fab_gap_policy_from_entry(entry) -> FabGapPolicy | None:
    """Map a ``DfmEntry`` (manufacturers) to a :class:`FabGapPolicy`.

    ``warning_mm`` is carried as recorded -- ``None`` when the stackup does
    not record one (:class:`GapBand` documents what that means); the entries'
    inverted-ordering case is handled by :attr:`GapBand.error_edge_mm`.
    ``None`` when either base band is missing (a construction
    entry may leave an unsourced number out, Issue #10925): the caller then
    fails closed exactly as for a missing entry.
    """
    trace = entry.thresholds.get("trace_spacing")
    pad = entry.thresholds.get("pad_spacing")
    if trace is None or pad is None:
        return None
    inner = entry.thresholds.get("inner_trace_spacing")
    return FabGapPolicy(
        trace=GapBand(trace.danger_mm, trace.warning_mm),
        pad=GapBand(pad.danger_mm, pad.warning_mm),
        stackup_key=entry.key,
        inner_trace=GapBand(inner.danger_mm, inner.warning_mm) if inner is not None else None,
    )


def track_arc_copper_geometry(node, origin=(0.0, 0.0)):
    """Flatten a modern start/mid/end track arc with <=0.1um chord error.

    The raw s-expression is in sheet coordinates while the loaded ``PCB``
    model is board-relative; ``origin`` (``pcb.board_origin``) is subtracted
    so arcs share the frame of every other copper source (issue #6058).
    """
    from shapely.geometry import LineString  # type: ignore[import-untyped]

    points = []
    for key in ("start", "mid", "end"):
        point = node.find_child(key)
        if point is None:
            raise ValueError("unsupported legacy or incomplete copper arc")
        points.append((point.get_float(0) - origin[0], point.get_float(1) - origin[1]))
    (x1, y1), (x2, y2), (x3, y3) = points
    determinant = 2 * (x1 * (y2 - y3) + x2 * (y3 - y1) + x3 * (y1 - y2))
    if abs(determinant) < 1e-12:
        raise ValueError("degenerate copper arc")
    q1, q2, q3 = x1 * x1 + y1 * y1, x2 * x2 + y2 * y2, x3 * x3 + y3 * y3
    cx = (q1 * (y2 - y3) + q2 * (y3 - y1) + q3 * (y1 - y2)) / determinant
    cy = (q1 * (x3 - x2) + q2 * (x1 - x3) + q3 * (x2 - x1)) / determinant
    radius = math.hypot(x1 - cx, y1 - cy)
    angles = [math.atan2(y - cy, x - cx) for x, y in points]
    sweep = (angles[2] - angles[0]) % math.tau
    if (angles[1] - angles[0]) % math.tau > sweep:
        sweep -= math.tau
    step = 2 * math.acos(max(-1.0, 1 - 0.0001 / radius))
    count = max(2, math.ceil(abs(sweep) / max(step, 1e-6)))
    width = node.find_child("width")
    if width is None or width.get_float(0) <= 0:
        raise ValueError("missing copper arc width")
    return LineString(
        [
            (
                cx + radius * math.cos(angles[0] + sweep * i / count),
                cy + radius * math.sin(angles[0] + sweep * i / count),
            )
            for i in range(count + 1)
        ]
    ).buffer(width.get_float(0) / 2, quad_segs=64)


def _footprint_transform(footprint):
    """Return the footprint-local -> board coordinate transform.

    KiCad applies the footprint orientation as a negated angle relative to
    the standard counter-clockwise matrix (``core.geometry.rotate_pad_offset``,
    issue #3739), which is what the pad path already uses.

    Mirroring needs no separate term: flipping a footprint to the back side
    rewrites each child's stored local vertices about the local X axis *and*
    negates the stored orientation, and ``mirror_y(R(theta) v)`` is exactly
    ``R(-theta) mirror_y(v)``. So the same rotate-and-translate applied to the
    file's local coordinates reproduces the mirrored board geometry, while the
    child's own ``(layer "B.Cu")`` carries the side.
    """
    origin_x, origin_y = footprint.position
    angle = math.radians(-footprint.rotation)
    cos_a, sin_a = math.cos(angle), math.sin(angle)

    def transform(point):
        local_x, local_y = point
        return (
            origin_x + local_x * cos_a - local_y * sin_a,
            origin_y + local_x * sin_a + local_y * cos_a,
        )

    return transform


def _fp_poly_geometry(graphic, transform):
    """Return board-frame copper for a filled or stroked footprint polygon.

    A filled ``fp_poly`` (``(fill yes)``, legacy ``(fill solid)``) prints its
    whole interior, dilated by half the stroke when the outline is also
    stroked -- a net tie's pad-joining copper is exactly this shape, usually
    with ``(stroke (width 0))``. An unfilled polygon prints only its closed
    vertex ring, so its interior stays air and a genuine slit inside it must
    still be measurable. Returns ``None`` when nothing is printed; callers
    treat that as unsupported rather than as clean copper.
    """
    from shapely.geometry import LineString, Polygon

    points = [transform(point) for point in graphic.boundary_points]
    if len(points) < 3:
        return None
    width = graphic.stroke_width or 0.0
    if graphic.is_filled:
        polygon = _repair_fill_polygon(Polygon(points))
        if width > 0:
            polygon = polygon.buffer(width / 2, quad_segs=64)
        return polygon
    if width <= 0:
        return None
    return LineString([*points, points[0]]).buffer(width / 2, quad_segs=64)


def _fp_poly_issues(node, layers):
    """Validate a raw footprint copper polygon before any geometry is built.

    Mirrors the pad/zone contract in :func:`_raw_geometry_issues`: recovered or
    defaulted values must never manufacture supported copper, so anything this
    rule cannot model exactly is reported as incomplete coverage instead.
    Non-copper polygons (silkscreen, fabrication) are outside this rule.
    """
    layer_node = node.find_child("layer")
    name = layer_node.get_string(0) if layer_node is not None else None
    if not isinstance(name, str) or not name.endswith(".Cu"):
        return []
    if name not in layers:
        return [f"unresolved fp_poly copper layer: {name}"]

    issues = []
    pts = node.find_child("pts")
    vertices = [child for child in pts.children if child.name == "xy"] if pts is not None else []
    if len(vertices) < 3:
        issues.append("invalid fp_poly points: at least three vertices required")
    for xy in vertices:
        values = [xy.get_float(i) for i in range(len(xy.children))]
        if len(values) != 2 or any(
            not isinstance(value, (int, float))
            or isinstance(value, bool)
            or not math.isfinite(value)
            for value in values
        ):
            issues.append("invalid fp_poly coordinates: finite numeric geometry required")
            break

    stroke = node.find_child("stroke")
    width_node = stroke.find_child("width") if stroke is not None else None
    width = width_node.get_float(0) if width_node is not None else 0.0
    if width is None or not math.isfinite(width) or width < 0:
        issues.append("invalid fp_poly stroke: finite non-negative width required")
        width = 0.0

    fill = node.find_child("fill")
    token = (fill.get_string(0) or "") if fill is not None else ""
    if not _fill_token_is_filled(token) and width <= 0:
        # Neither an interior nor an outline: KiCad prints nothing, but an
        # unprinted copper primitive is ambiguous enough to stay fail-closed.
        issues.append("unsupported fp_poly: neither filled nor stroked copper")
    return issues


def _raw_copper_graphic_issues(pcb):
    """Inventory raw layer-bearing objects the typed copper model omits."""
    issues = []
    text_kinds = {"gr_text", "fp_text", "property", "gr_text_box", "fp_text_box"}

    def hidden(node):
        # Native text supports legacy bare hide, effects/hide, and hide yes.
        containers = [node]
        effects = node.find_child("effects")
        if effects is not None:
            containers.append(effects)
        for container in containers:
            prefix = (2 if node.name in {"fp_text", "property"} else 1) if container is node else 0
            for child in container.children[prefix:]:
                if child.is_atom and child.value == "hide" and not child._originally_quoted:
                    return True
                if child.name == "hide" and (not child.children or child.get_string(0) == "yes"):
                    return True
        return False

    def inspect(container, supported):
        for index, node in enumerate(container.children):
            if node.name in supported or node.is_atom:
                continue
            layers = [c for c in node.children if c.name in {"layer", "layers"}]
            if not any(
                isinstance(atom.value, str) and atom.value.endswith(".Cu")
                for layer in layers
                for atom in layer.children
                if atom.is_atom
            ):
                continue
            if node.name in text_kinds and hidden(node):
                continue
            issues.append(f"unsupported copper graphic: {container.name}/{node.name}:{index}")

    inspect(pcb._sexp, {"segment", "arc", "via", "zone", "footprint", "module"})
    for node in pcb._sexp.children:
        if node.name in {"footprint", "module"}:
            inspect(node, {"pad", "zone", "fp_poly"})
    return issues


def _raw_geometry_issues(pcb):
    """Do not let tolerant schema recovery manufacture supported copper.

    An invalid source primitive makes this invocation incomplete before any
    recovered/defaulted geometry is used. Chamfer modifiers are native geometry
    outside this rule's current supported pad subset.
    """
    issues = []
    layers = {layer.name for layer in pcb.copper_layers}

    def numeric(node, tag, lengths, *, required=True, positive=False):
        fields = [c for c in node.children if c.name == tag]
        if not fields and not required:
            return
        if len(fields) != 1:
            issues.append(f"invalid {node.name} {tag}: missing or repeated field")
            return
        atoms = fields[0].children
        values = [fields[0].get_float(i) for i in range(len(atoms))]
        if len(values) not in lengths or any(
            not c.is_atom
            or isinstance(v, bool)
            or not isinstance(v, (int, float))
            or not math.isfinite(v)
            or (positive and v <= 0)
            for c, v in zip(atoms, values, strict=True)
        ):
            issues.append(f"invalid {node.name} {tag}: finite numeric geometry required")

    for node in pcb._sexp.children:
        if node.name in {"segment", "arc"}:
            for tag in ("start", "end"):
                numeric(node, tag, {2})
            if node.name == "arc":
                numeric(node, "mid", {2})
            numeric(node, "width", {1}, positive=True)
            layer = node.find_child("layer")
            if layer is None or layer.get_string(0) not in layers:
                issues.append(f"unresolved {node.name} copper layer")
        elif node.name == "via":
            if node.find_child("padstack") is not None:
                issues.append("unsupported via padstack: layer-specific copper unresolved")
            numeric(node, "at", {2})
            numeric(node, "size", {1}, positive=True)
            span = node.find_child("layers")
            if (
                span is None
                or len(span.children) != 2
                or any(c.value not in layers for c in span.children)
            ):
                issues.append("unresolved via layer span")
        elif node.name in {"footprint", "module"}:
            numeric(node, "at", {2, 3}, required=False)
            for pad in node.find_all("pad"):
                if pad.get_string(1) == "np_thru_hole":
                    continue
                if pad.find_child("padstack") is not None:
                    issues.append("unsupported pad padstack: layer-specific copper unresolved")
                numeric(pad, "at", {2, 3})
                numeric(pad, "size", {2}, positive=True)
                numeric(pad, "roundrect_rratio", {1}, required=False)
                ratio = pad.find_child("roundrect_rratio")
                if ratio is not None:
                    value = ratio.get_float(0)
                    if value is None or not 0 <= value <= 0.5:
                        issues.append("invalid pad roundrect ratio")
                if any(pad.find_child(tag) is not None for tag in ("chamfer", "chamfer_ratio")):
                    issues.append("unsupported pad chamfer geometry")
            # find_all (not find_children) so validation reaches exactly the
            # nodes Footprint.from_sexp turns into typed poly graphics.
            for poly in node.find_all("fp_poly"):
                issues.extend(_fp_poly_issues(poly, layers))
        elif node.name == "zone":
            for fill in node.find_all("filled_polygon"):
                pts = fill.find_child("pts")
                if pts is None:
                    issues.append("invalid filled polygon: missing points")
                else:
                    for xy in pts.children:
                        if xy.name == "xy":
                            values = [xy.get_float(i) for i in range(len(xy.children))]
                            if len(values) != 2 or any(
                                not isinstance(v, (int, float)) or not math.isfinite(v)
                                for v in values
                            ):
                                issues.append("invalid filled polygon coordinates")
    return issues


def _collect(pcb):
    from shapely.geometry import LineString, Point, Polygon

    sources: list[CopperSource] = []
    unsupported = _raw_geometry_issues(pcb) + _raw_copper_graphic_issues(pcb)
    if unsupported:
        return sources, unsupported
    layer_names = [layer.name for layer in pcb.copper_layers]

    def net_name(number):
        return pcb.nets[number].name if number in pcb.nets else str(number)

    # Issue #6106: tracks, arcs and vias are named by sheet-frame geometry
    # (``copper_refs``, Issue #6088), not UUID, so a re-route that reproduces
    # the same copper keeps its finding keys and evidence hashes.
    origin = board_origin(pcb)
    for index, segment in enumerate(pcb.segments):
        sources.append(
            CopperSource(
                LineString([segment.start, segment.end]).buffer(segment.width / 2, quad_segs=64),
                segment.layer,
                net_name(segment.net_number),
                segment_ref(segment, origin),
                witness=getattr(segment, "uuid", ""),
            )
        )
    for fp_index, fp in enumerate(pcb.footprints):
        # Filled/stroked footprint copper polygons -- a standard net tie joins
        # its pads with exactly this primitive (issue #5817). Net membership is
        # irrelevant to a physical gap, and an fp_poly carries no net, so the
        # source records the empty net the same way unnetted copper does.
        transform = None
        for index, graphic in enumerate(fp.graphics):
            if graphic.graphic_type != "poly" or graphic.layer not in layer_names:
                continue
            if transform is None:
                transform = _footprint_transform(fp)
            identity = graphic.uuid or f"{fp.reference}:fp_poly:{index}"
            geom = _fp_poly_geometry(graphic, transform)
            if geom is None or geom.is_empty:
                unsupported.append(f"degenerate fp_poly: {identity}")
                continue
            sources.append(CopperSource(geom, graphic.layer, "", identity))
        for index, pad in enumerate(fp.pads):
            if pad.type == "np_thru_hole":
                continue
            if _pad_has_no_copper(pad):
                # Issue #9528: a pad with no copper layer (paste-only custom
                # pads in the stock library) has nothing to measure, and must
                # not surface as unsupported/unresolved coverage.
                continue
            if pad.shape == "custom":
                # Issue #9498: a custom pad contributes its real
                # anchor-plus-primitives copper whenever the shared outline
                # builder produces it; a refusal is a named incomplete entry
                # (pad and primitive kind), never a silent anchor-only source.
                from kicad_tools.geometry.copper import custom_pad_outline_detail

                geom, refusal = custom_pad_outline_detail(pad, _transform_pad_position(pad, fp))
                if geom is None:
                    unsupported.append(
                        f"custom pad copper unresolved: {fp.reference}:{pad.number} "
                        f"({refusal or 'source pad node unavailable'}); gap around "
                        f"its primitives is unjudged, not cleared"
                    )
                    continue
            else:
                if pad.shape not in {"circle", "rect", "oval", "obround", "roundrect"}:
                    unsupported.append(f"unsupported pad shape: {fp.reference}:{pad.number}")
                    continue
                geom = _pad_polygon(pad, fp)
                if geom is None:
                    unsupported.append(f"degenerate pad: {fp.reference}:{pad.number}")
                    continue
            for layer in layer_names:
                if _pad_on_layer(pad, layer):
                    sources.append(
                        CopperSource(
                            geom,
                            layer,
                            net_name(pad.net_number),
                            pad.uuid or f"{fp.reference}:pad:{index}",
                            "pad",
                            str(fp_index),
                        )
                    )
    for index, via in enumerate(pcb.vias):
        # A barrel occupies every layer between the declared endpoints.
        if any(layer not in layer_names for layer in via.layers):
            unsupported.append(f"unresolved via layers: {via.uuid}")
            continue
        first, last = sorted(layer_names.index(layer) for layer in via.layers)
        for layer in layer_names[first : last + 1]:
            sources.append(
                CopperSource(
                    Point(via.position).buffer(via.size / 2, quad_segs=64),
                    layer,
                    net_name(via.net_number),
                    via_ref(via, origin),
                    witness=getattr(via, "uuid", ""),
                )
            )
    for index, zone in enumerate(pcb.zones):
        if not zone.filled_polygons and not zone.keepout:
            unsupported.append(f"unfilled zone: {zone.uuid or index}")
        for fill_index, points in enumerate(zone.filled_polygons):
            if len(points) >= 3:
                sources.append(
                    CopperSource(
                        _repair_fill_polygon(Polygon(points)),
                        zone.filled_polygon_layer(fill_index),
                        zone.net_name or net_name(zone.net_number),
                        zone.uuid or f"zone:{index}",
                        "zone",
                    )
                )
    # Copper track arcs are not represented in PCB.segments; read only these
    # nodes from the source tree instead of silently dropping them.
    for index, node in enumerate(pcb._sexp.children):
        if node.name != "arc":
            continue
        layer_node = node.find_child("layer")
        layer = layer_node.get_string(0) if layer_node else ""
        if layer not in layer_names:
            continue
        try:
            geom = track_arc_copper_geometry(node, tuple(getattr(pcb, "board_origin", (0.0, 0.0))))
        except (ValueError, TypeError) as exc:
            unsupported.append(str(exc))
            continue
        try:
            # The raw node is already in the sheet frame: no origin shift.
            from ...schema.pcb import Arc

            arc_name = segment_ref(Arc.from_sexp(node))
        except (ValueError, TypeError):
            identifier = node.find_child("uuid")
            arc_name = identifier.get_string(0) if identifier else f"arc:{index}"
        net = node.find_child("net")
        value = net.get_first_atom() if net else 0
        sources.append(
            CopperSource(
                geom,
                layer,
                net_name(value) if isinstance(value, int) else str(value),
                arc_name,
            )
        )
    return sources, unsupported


def _facing_edge_pairs(tree, edges, normals, distance_mm):
    """Ordered ``(i, j)``, ``i < j`` edge pairs within ``distance_mm`` that face
    each other (outward-normal dot <= -0.64).

    Candidates come from a cheap bounding-box query (a box expanded by
    ``distance_mm`` is a superset of ``dwithin``), the normal screen runs
    vectorised, and the exact ``dwithin`` runs only on the survivors.
    """
    import numpy as np
    import shapely  # type: ignore[import-untyped]

    if not edges:
        return []
    edge_array = np.asarray(edges, dtype=object)
    bounds = shapely.bounds(edge_array)
    boxes = shapely.box(
        bounds[:, 0] - distance_mm,
        bounds[:, 1] - distance_mm,
        bounds[:, 2] + distance_mm,
        bounds[:, 3] + distance_mm,
    )
    hits = tree.query(boxes)
    left, right = hits[0], hits[1]
    keep = right > left
    left, right = left[keep], right[keep]
    if left.size == 0:
        return []
    n = np.asarray(normals, dtype=float)
    dots = n[left, 0] * n[right, 0] + n[left, 1] * n[right, 1]
    keep = dots <= -0.64
    left, right = left[keep], right[keep]
    if left.size == 0:
        return []
    keep = shapely.dwithin(edge_array[left], edge_array[right], distance_mm)
    left, right = left[keep], right[keep]
    order = np.lexsort((right, left))
    return list(zip(left[order].tolist(), right[order].tolist(), strict=True))


def _owner_join(local, vertex_counts, joins, left, right):
    """The copper sources ``left`` and ``right`` share, or ``None`` when apart.

    ``joins`` memoises the answer for one scan by unordered index pair: a
    pour with many antipads owns thousands of slit witnesses and the pair
    predicate is the same for each of them (Issue #11993). The more complex
    geometry is the prepared left operand, so GEOS scans the small side.
    Indices, never nets or public identities: both alias across sources.
    """
    key = (left, right) if left < right else (right, left)
    if key not in joins:
        first, second = key
        if vertex_counts[first] < vertex_counts[second]:
            first, second = second, first
        joins[key] = (
            local[first].geometry.intersection(local[second].geometry)
            if local[first].geometry.intersects(local[second].geometry)
            else None
        )
    return joins[key]


def _layer_slit_candidates(local, minimum_mm):
    """Yield each measured slit gap on one layer's copper union.

    Shared by the whole-board scans and the staircase shortcut oracle
    (Issue #9862).  ``local`` is one layer's :class:`CopperSource` list
    (non-empty geometries); each yield is ``(distance, owner_indices, a, b)``
    in the same order the whole-board scan visits them, already screened by
    the tolerance window, the facing-normal test, the open-connector
    (no third copper) test and the local-shoulder join exemption.
    """
    import numpy as np
    import shapely
    from shapely import STRtree, union_all
    from shapely.geometry import LineString
    from shapely.geometry.polygon import orient  # type: ignore[import-untyped]
    from shapely.ops import nearest_points  # type: ignore[import-untyped]

    union = union_all([s.geometry for s in local])
    polygons = [union] if union.geom_type == "Polygon" else list(union.geoms)
    edges, normals = [], []
    for polygon in polygons:
        polygon = orient(polygon, sign=1)
        for ring in [polygon.exterior, *polygon.interiors]:
            coordinates = list(ring.coords)
            for a, b in zip(coordinates, coordinates[1:], strict=False):
                dx, dy = b[0] - a[0], b[1] - a[1]
                length = math.hypot(dx, dy)
                if length <= 1e-12:
                    continue
                edges.append(LineString([a, b]))
                normals.append((dy / length, -dx / length))  # outward into air
    tree = STRtree(edges)
    source_tree = STRtree([s.geometry for s in local])
    prepared = np.asarray([s.geometry for s in local], dtype=object)
    shapely.prepare(prepared)
    boundaries = [s.geometry.boundary for s in local]
    vertex_counts = shapely.get_num_coordinates(prepared)
    joins: dict[tuple[int, int], Any] = {}
    # One vectorised bulk query + numpy normal screen replaces ~one STRtree
    # query and a Python dot product per edge (Issue #8843: this pass is
    # now default-on under jlcpcb, and was ~24 s on board 07). Same pair
    # set, same (i, j) order as the per-edge loop, so results are unchanged.
    pairs = _facing_edge_pairs(tree, edges, normals, minimum_mm)
    for i, j in pairs:
        edge, other = edges[i], edges[j]
        closest = nearest_points(edge, other)
        candidates = [closest]
        # Parallel exposed edges can share a whole interval of minima. GEOS
        # can pick a different end in each direction, with different owners.
        on_other, on_edge = nearest_points(other, edge)
        if (on_edge, on_other) != closest:
            candidates.append((on_edge, on_other))
        middle = edge.interpolate(0.5, normalized=True)
        candidates.append((middle, nearest_points(middle, other)[1]))
        middle = other.interpolate(0.5, normalized=True)
        candidates.append((nearest_points(middle, edge)[1], middle))
        for a, b in candidates:
            distance = a.distance(b)
            if distance <= TOLERANCE or distance >= minimum_mm - TOLERANCE:
                continue
            dx, dy = (b.x - a.x) / distance, (b.y - a.y) / distance
            # Unrelated copper can change the order of the union's edges.
            facing_a = normals[i][0] * dx + normals[i][1] * dy
            facing_b = -(normals[j][0] * dx + normals[j][1] * dy)
            if (
                min(facing_a, facing_b) < FACING_COS_SECOND
                or max(facing_a, facing_b) < FACING_COS_FIRST
            ):
                continue
            connector = LineString([a, b])
            # The open connector must contain no copper from a third
            # primitive; union provenance alone is not electrical isolation.
            # Clip against only the sources whose bbox touches the connector
            # (intersecting the whole-layer union dominated runtime, #8843).
            near = source_tree.query(connector)
            if near.size:
                # Cheap exact prefilter: shave 4e-9 mm off each end. If the
                # shaved line misses a source (indexed, prepared test), its
                # overlap is confined to the two shaved ends, <= 1e-8 mm, so
                # the ``> 1e-8`` test below could not fire for it either.
                # Only sources the shaved line touches pay for the exact
                # intersection.
                ux, uy = (b.x - a.x) / distance, (b.y - a.y) / distance
                shaved_line = LineString(
                    [
                        (a.x + ux * _CONNECTOR_SHAVE_MM, a.y + uy * _CONNECTOR_SHAVE_MM),
                        (b.x - ux * _CONNECTOR_SHAVE_MM, b.y - uy * _CONNECTOR_SHAVE_MM),
                    ]
                )
                touched = near[shapely.intersects(prepared[near], shaved_line)]
                if any(
                    connector.intersection(local[int(k)].geometry).length > 1e-8 for k in touched
                ):
                    continue
            owner_indices = [
                [
                    int(k)
                    for k in source_tree.query(point, predicate="dwithin", distance=TOLERANCE)
                    if boundaries[int(k)].distance(point) <= TOLERANCE
                ]
                for point in (a, b)
            ]
            # Local shoulders at a pad escape or joined track are not
            # slits. Exclude only the neighbourhood of the actual join,
            # never a whole connected component or an entire source pair.
            if any(
                left != right
                and (join := _owner_join(local, vertex_counts, joins, left, right)) is not None
                and connector.distance(join) < minimum_mm
                for left in owner_indices[0]
                for right in owner_indices[1]
            ):
                continue
            yield distance, owner_indices, a, b


def _slit_finding(gap: CopperGap, grade: SlitGrade, ox: float, oy: float) -> DRCViolation:
    """The one place a measured slit's fields become a ``physical_copper_gap`` finding."""
    a, b = gap.a, gap.b
    return DRCViolation(
        "physical_copper_gap",
        grade.severity,
        f"{grade.headline}; closest boundaries ({a.x + ox:.6f}, {a.y + oy:.6f}) and "
        f"({b.x + ox:.6f}, {b.y + oy:.6f}){grade.suffix}",
        location=((a.x + b.x) / 2, (a.y + b.y) / 2),
        layer=gap.layer,
        actual_value=gap.distance,
        required_value=grade.required_value,
        items=gap.ids,
        witnesses=gap.witnesses,
        nets=gap.nets,
        closest_locations=((a.x, a.y), (b.x, b.y)),
        same_net=len(gap.nets) == 1,
        fab_band=grade.fab_band,
    )


def _scan_copper_gaps(
    collect: CollectCopper,
    minimum_mm: float,
    grade: Callable[[CopperGap], SlitGrade | None],
    ox: float,
    oy: float,
) -> DRCResults:
    """Shared slit scan over the copper ``collect()`` returns; *grade* classifies one slit.

    *grade* receives each measured :class:`CopperGap` and returns its
    :class:`SlitGrade`, or ``None`` for a gap the checker does not judge
    (e.g. one the fab does not flag). A graded gap replaces any earlier one
    for the same copper pair when it measures closer.
    """
    if not math.isfinite(minimum_mm) or minimum_mm <= 0:
        raise ValueError("Physical copper gap must be finite and positive")
    sources, unsupported = collect()
    # Measure in the board-relative frame; report coordinates in the message
    # in sheet frame like every other finding (violation fields are shifted
    # by DRCChecker._absolutize).
    results = DRCResults(rules_checked=1)
    for detail in sorted(set(unsupported)):
        results.add(
            DRCViolation(
                "physical_copper_gap_incomplete",
                "error",
                f"Physical gap coverage incomplete: {detail}",
            )
        )
    findings: dict[tuple[str, tuple[str, ...], tuple[str, ...]], DRCViolation] = {}
    for gap in iter_source_gaps(sources, minimum_mm):
        key = gap.layer, gap.ids, gap.nets
        if key in findings and (findings[key].actual_value or 0) <= gap.distance:
            continue
        graded = grade(gap)
        if graded is not None:
            findings[key] = _slit_finding(gap, graded, ox, oy)
    for key in sorted(findings):
        results.add(findings[key])
    return results


def iter_source_gaps(sources: list[CopperSource], minimum_mm: float) -> Iterator[CopperGap]:
    """Measure open slits on the copper union, excluding shoulders at actual joins."""
    for layer in sorted({source.layer for source in sources}):
        local = [s for s in sources if s.layer == layer and not s.geometry.is_empty]
        for distance, owner_indices, a, b in _layer_slit_candidates(local, minimum_mm):
            owners = [
                sorted((local[k].identity, local[k].net) for k in side) for side in owner_indices
            ]
            ids = tuple(sorted({identity for side in owners for identity, _ in side}))
            nets = tuple(sorted({net for side in owners for _, net in side}))
            kinds = {local[k].kind for side in owner_indices for k in side}
            witnesses = {
                local[k].witness or local[k].identity for side in owner_indices for k in side
            }
            yield CopperGap(distance, nets, ids, kinds, a, b, layer, tuple(sorted(witnesses)))


def check_physical_copper_gap(
    pcb, minimum_mm: float, *, error_below_mm: float | None = None
) -> DRCResults:
    """Report open gaps; never reinterpret a copper join as zero clearance.

    ``error_below_mm`` enables two severity tiers (Issue #8843): a gap below
    it is an ``error``, a gap in ``[error_below_mm, minimum_mm)`` is a
    ``warning``. Every gap is still listed. ``None`` keeps the historical
    single-tier behaviour (everything ``error``).

    Issue #8938: a slit whose two sides are the same net is **no longer**
    downgraded to a warning -- the fab cannot see nets and fails the board on
    a sub-danger slit regardless. Same-net findings are labelled
    (``DRCViolation.same_net``) so a project can waive the class deliberately
    through ``.kct_waivers.json`` instead of never seeing it.

    Facing-edge screening excludes local corners. This is a slit detector,
    not a guarantee about acute notches, etching chemistry or stale zone fills.
    """
    ox, oy = getattr(pcb, "board_origin", (0.0, 0.0))
    return _scan_copper_gaps(
        lambda: _collect(pcb),
        minimum_mm,
        _explicit_slit_grade(minimum_mm, error_below_mm),
        ox,
        oy,
    )


def _explicit_slit_grade(
    minimum_mm: float, error_below_mm: float | None
) -> Callable[[CopperGap], SlitGrade]:
    """Grade every slit against one explicit threshold (the Issue #8843 tiers are optional)."""

    def grade(gap: CopperGap) -> SlitGrade:
        tiered_warning = error_below_mm is not None and gap.distance >= error_below_mm
        return SlitGrade(
            "warning" if tiered_warning else "error",
            f"Physical copper gap {gap.distance:.4f}mm < {minimum_mm:.4f}mm",
            required_value=minimum_mm,
        )

    return grade


def check_physical_copper_gap_fab_view(pcb, policy: FabGapPolicy) -> DRCResults:
    """Fab-view pass under a resolved :class:`FabGapPolicy` (issue #8938).

    Severity follows the fab's recorded bands per copper population:

    * inner copper with a recorded inner band and no zone fill -> ``inner_trace_spacing``;
    * otherwise a pad on either side with no zone fill -> ``pad_spacing``;
    * other copper without a zone fill -> ``trace_spacing``;
    * a zone fill on either side -> ``info``, never tiered: JLCDFM does not
      judge zone-fill clearance (on the recorded #8938 board 1,516 pour-to-pad
      gaps at 0.10-0.13 mm went unflagged), so tiering them would turn
      geometry the fab accepts into build-blocking errors.

    A gap at or above its population's detection edge is not a fab finding
    and is not listed: with no recorded ``warning_mm`` the warning band does
    not exist, and gaps the fab does not judge must not be severity-graded
    from guessed edges.
    """
    ox, oy = getattr(pcb, "board_origin", (0.0, 0.0))
    return _scan_copper_gaps(
        lambda: _collect(pcb), policy.detection_edge_mm, _fab_view_slit_grade(policy), ox, oy
    )


def _fab_view_slit_grade(policy: FabGapPolicy) -> Callable[[CopperGap], SlitGrade | None]:
    """Grade a slit by the fab's recorded bands, or ``None`` where the fab has no verdict."""

    def grade(gap: CopperGap) -> SlitGrade | None:
        if "zone" in gap.kinds:
            return SlitGrade(
                "info",
                f"Zone-fill clearance gap {gap.distance:.4f}mm",
                suffix="; zone-fill (pour) copper is not judged by JLCDFM (issue #8938)",
            )
        band_name, band = policy.band_for(gap.layer, gap.kinds)
        severity = band.severity_for(gap.distance)
        if severity is None:
            return None
        edge = band.error_edge_mm if severity == "error" else band.detection_edge_mm
        return SlitGrade(
            severity,
            f"Physical copper gap {gap.distance:.4f}mm < {edge:.4f}mm",
            required_value=edge,
            # Issue #8972: the population this gap was graded against, so
            # parity attribution can file it under the matching fab category
            # without splitting the user-visible rule id.
            fab_band=band_name,
        )

    return grade


class StaircaseSlitOracle:
    """Judge a staircase shortcut against ``physical_copper_gap`` (Issue #9862).

    The staircase legality gates model netclass clearance, mask entries and
    terminal contact, but not the net-independent copper slit floor this
    rule enforces: same-net copper is exempt from pair clearance and absent
    from the foreign-element list, so a shortcut whose replacement copper
    hugs another branch of the *same* net -- or a pour -- passes every gate
    and still opens a slit the physical-gap pass reports once applied.  This
    oracle re-judges a candidate with this rule's own model -- copper
    sources (filled zone polygons included), the union merge, the
    facing-edge slit predicate, the join exemption and the tolerance --
    evaluated against the copper that remains after the original chain is
    removed, locally around the changed copper.

    Threshold policy mirrors ``DRCChecker.check_physical_copper_gap``: an
    explicit ``minimum_mm`` rejects any slit below it, against filled zone
    copper on the candidate's layer too; a :class:`FabGapPolicy` grades each
    slit by its population band, with zone-fill gaps staying informational
    (issue #8938) and never rejecting a candidate.

    Only slits the replacement copper itself takes part in reject a
    candidate: an unrelated pre-existing slit elsewhere on the layer does
    not.  A slit *reopened* between two remaining sources by removing the
    chain is outside this local check.  Coverage fails closed: geometry
    ``_collect`` cannot model exactly makes no candidate provably legal.
    """

    def __init__(
        self, pcb, minimum_mm: float | None = None, fab_policy: FabGapPolicy | None = None
    ):
        if minimum_mm is None and fab_policy is None:
            raise ValueError("one of minimum_mm / fab_policy is required")
        if minimum_mm is not None and fab_policy is not None:
            raise ValueError("pass only one of minimum_mm / fab_policy")
        if minimum_mm is not None and (not math.isfinite(minimum_mm) or minimum_mm <= 0):
            raise ValueError("Physical copper gap must be finite and positive")
        self._pcb = pcb
        self._minimum_mm = minimum_mm
        self._fab_policy = fab_policy
        scan_mm: float
        if minimum_mm is not None:
            scan_mm = float(minimum_mm)
        else:
            assert fab_policy is not None  # guaranteed by the checks above
            scan_mm = fab_policy.detection_edge_mm
        self._scan_mm = scan_mm
        self._sources: dict[str, list[CopperSource]] | None = None
        self._unsupported = False

    def _layer_sources(self, layer: str) -> list[CopperSource]:
        """This rule's copper sources for ``layer``, collected once (cached)."""
        if self._sources is None:
            sources, unsupported = _collect(self._pcb)
            self._unsupported = bool(unsupported)
            grouped: dict[str, list[CopperSource]] = {}
            for source in sources:
                if not source.geometry.is_empty:
                    grouped.setdefault(source.layer, []).append(source)
            self._sources = grouped
        return self._sources.get(layer, [])

    def rejects(self, layer: str, chain: list, candidate: list, width: float) -> bool:
        """``True`` when the replacement must not be reported.

        ``chain`` is the segment list the shortcut replaces and ``candidate``
        the replacement polyline, checked complete at its emitted ``width``
        against the layer's copper minus the chain.  Also ``True`` when
        coverage is incomplete: no shortcut is then provably legal.
        """
        from shapely.geometry import LineString

        local = self._layer_sources(layer)
        if self._unsupported:
            return True
        origin = board_origin(self._pcb)
        removed = {segment_ref(seg, origin) for seg in chain}
        net = chain[0].net_number
        nets = getattr(self._pcb, "nets", None) or {}
        net_label = nets[net].name if net in nets else str(net)
        scan_mm = self._scan_mm
        # Local check around the changed copper: only sources that can face
        # the replacement within the scan distance take part, so unaffected
        # copper is never re-judged.
        cand_geom = LineString(candidate).buffer(width / 2, quad_segs=64)
        minx, miny, maxx, maxy = cand_geom.bounds
        reach = scan_mm + TOLERANCE
        windowed = []
        for source in local:
            if source.identity in removed:
                continue
            bounds = source.geometry.bounds
            if (
                bounds[2] < minx - reach
                or bounds[0] > maxx + reach
                or bounds[3] < miny - reach
                or bounds[1] > maxy + reach
            ):
                continue
            windowed.append(source)
        candidate_index = len(windowed)
        windowed.append(CopperSource(cand_geom, layer, net_label, "staircase-candidate"))
        for distance, owner_indices, _a, _b in _layer_slit_candidates(windowed, scan_mm):
            if not any(candidate_index in side for side in owner_indices):
                continue
            if self._blocking(layer, distance, owner_indices, windowed):
                return True
        return False

    def _blocking(self, layer: str, distance: float, owner_indices: list, local: list) -> bool:
        """Would this measured slit be reported (and block) under the policy?"""
        if self._fab_policy is None:
            return True  # explicit threshold: every scanned slit is an error
        kinds = {local[k].kind for side in owner_indices for k in side}
        if "zone" in kinds:
            return False  # info-only pour gap (issue #8938): never rejects
        _, band = self._fab_policy.band_for(layer, kinds)
        return band.severity_for(distance) is not None


def check_pad_mask_bridge(pcb, copper_oz: float | None) -> DRCResults:
    """Pad-to-pad mask-bridge spacing on 2 oz **outer** copper (Issue #8843).

    Net-agnostic: two distinct pads on one outer copper layer whose copper
    boundaries are closer than :data:`FAB_VIEW_MASK_BRIDGE_2OZ_MM` leave no room
    for a solder mask bridge. Only the 2 oz threshold is known (epic #8838);
    other weights are not judged here (the versioned table is epic item 2).

    Outer layers only (:data:`_EXTERNAL_LAYERS`, Issue #8913). ``_collect``
    deliberately expands a through-hole pad onto every copper layer because
    :func:`check_physical_copper_gap` genuinely needs inner-layer copper, but
    there is no inner-layer solder mask to bridge, so an inner-layer finding
    here is simply wrong. One THT pad pair therefore yields at most one finding
    per outer side (two), not one per copper layer.

    This is also why ``copper_oz`` is the correct weight to judge against even
    though callers pass the *outer* weight (``resolved_copper_outer``, see
    ``cli/check_cmd.py``): :data:`FAB_VIEW_MASK_BRIDGE_2OZ_MM` is the only
    copper-weight-dependent threshold in this module -- the fab-view gap bands
    (:class:`FabGapPolicy`, issue #8938) do not scale with weight -- and it now
    runs only on layers whose weight *is* the outer weight. A per-weight /
    per-layer-class threshold table (which would need the inner weight,
    already plumbed as ``DRCChecker(copper_oz_inner=...)``) is epic #8838 item 2.

    Fail closed: ``copper_oz is None`` (weight not declared by stackup or
    ``--copper``) reports a ``physical_copper_gap_incomplete`` *info* finding instead
    of assuming 1 oz (listed, never blocking).
    """
    ox, oy = getattr(pcb, "board_origin", (0.0, 0.0))
    return _pad_mask_bridge(copper_oz, lambda: _collect(pcb), ox, oy)


def _pad_mask_bridge(
    copper_oz: float | None, collect: CollectCopper, ox: float, oy: float
) -> DRCResults:
    """:func:`check_pad_mask_bridge` over the copper ``collect()`` returns.

    Nothing is collected unless the weight is the one this check judges.
    """
    from shapely import STRtree

    results = DRCResults(rules_checked=1)
    if copper_oz is None:
        results.add(
            DRCViolation(
                "physical_copper_gap_incomplete",
                # Reported (never a silent pass) at info: the mask-bridge check
                # only judges 2 oz, so an error/warning here would block (or,
                # under --strict, fail) every board with no declared stackup
                # weight.
                "info",
                "Pad mask-bridge check incomplete: copper weight unknown "
                "(declare a stackup copper weight or pass --copper)",
            )
        )
        return results
    if abs(copper_oz - FAB_VIEW_MASK_BRIDGE_OZ) > 1e-6:
        return results
    limit = FAB_VIEW_MASK_BRIDGE_2OZ_MM
    sources, unsupported = collect()
    if unsupported:
        # The gap pass already reports incomplete geometry; stay quiet here.
        return results
    for layer in sorted({s.layer for s in sources} & set(_EXTERNAL_LAYERS)):
        pads = [
            s for s in sources if s.layer == layer and s.kind == "pad" and not s.geometry.is_empty
        ]
        tree = STRtree([p.geometry for p in pads])
        seen: set[tuple[int, int]] = set()
        for i, pad in enumerate(pads):
            for raw_j in tree.query(pad.geometry, predicate="dwithin", distance=limit):
                j = int(raw_j)
                if j <= i or (i, j) in seen:
                    continue
                seen.add((i, j))
                other = pads[j]
                distance = pad.geometry.distance(other.geometry)
                # distance ~0 means touching/overlapping pads: not a mask gap.
                if distance <= TOLERANCE or distance >= limit - TOLERANCE:
                    continue
                from shapely.ops import nearest_points

                a, b = nearest_points(pad.geometry, other.geometry)
                ids = tuple(sorted((pad.identity, other.identity)))
                # Issue #9420: two pads of ONE footprint on ONE identical,
                # non-empty net are the land pattern (a stock module's ground
                # pad array), which a consumer cannot edit.  Still listed, at
                # info, with distance and items intact.  Any other pair --
                # different footprints, different nets, no net -- keeps the
                # error.  Located fab evidence (#9420): JLCDFM measured these
                # pairs at 0.19 mm and rated them Good under pad spacing, with
                # an empty soldermask-bridge row for the whole board.
                own_footprint = bool(
                    pad.footprint
                    and pad.footprint == other.footprint
                    and pad.net
                    and pad.net == other.net
                )
                results.add(
                    DRCViolation(
                        "physical_copper_gap",
                        "info" if own_footprint else "error",
                        f"Pad mask bridge {distance:.4f}mm < {limit:.4f}mm on "
                        f"{copper_oz:g} oz copper"
                        f"{' (same-net pads of one footprint: land pattern)' if own_footprint else ''}"
                        f"; closest boundaries "
                        f"({a.x + ox:.6f}, {a.y + oy:.6f}) and ({b.x + ox:.6f}, {b.y + oy:.6f})",
                        location=((a.x + b.x) / 2, (a.y + b.y) / 2),
                        layer=layer,
                        actual_value=distance,
                        required_value=limit,
                        items=ids,
                        nets=tuple(sorted({pad.net, other.net})),
                        closest_locations=((a.x, a.y), (b.x, b.y)),
                        # Issue #8972: pad-population finding (the fab's
                        # pad_spacing), same label the graded branch carries.
                        fab_band="pad",
                    )
                )
    return results


def check_fab_view_copper_gaps(
    pcb, policy: FabGapPolicy | None, copper_oz: float | None
) -> DRCResults:
    """The fab view of this rule: slit bands and 2 oz mask bridges over one collection.

    Both judgments read the same board copper, so it is collected once per
    call and dropped with the results -- the next call sees the next board
    edit (Issue #12043). ``DRCChecker.check_physical_copper_gap`` calls this
    under ``fab_view``.

    A resolved ``policy`` grades the slits (:func:`check_physical_copper_gap_fab_view`).
    Without one there is no slit scan and an ``info``
    ``physical_copper_gap_incomplete`` finding stands in for it: the bands
    are unknown and must not be guessed (issue #8938). The pad mask bridge
    runs either way (:func:`check_pad_mask_bridge`), and still fails closed
    on an unknown weight.
    """
    results = DRCResults()
    if policy is None:
        results.add(
            DRCViolation(
                "physical_copper_gap_incomplete",
                # Info, mirroring the mask-bridge fail-closed shape: a
                # stackup with no DFM entry already drives the verdict to
                # incomplete upstream (_apply_dfm_table), so this must not
                # invent a blocking finding from an unknown band.
                "info",
                "Fab-view copper gap check incomplete: no DFM threshold "
                "entry for this stackup (gap severity bands unknown)",
            )
        )

    @cache
    def collect():
        return _collect(pcb)

    ox, oy = getattr(pcb, "board_origin", (0.0, 0.0))
    if policy is not None:
        results.merge(
            _scan_copper_gaps(
                collect, policy.detection_edge_mm, _fab_view_slit_grade(policy), ox, oy
            )
        )
    results.merge(_pad_mask_bridge(copper_oz, collect, ox, oy))
    return results
