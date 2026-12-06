"""Object-specific factory spacing, separate from generic electrical clearance.

Native DRC remains authoritative for graphics our geometry model does not
support and for anything KiCad could not measure. These checks never
substitute a blanket same-net clearance.

Epic #5509 Phase 4d scope note
-------------------------------
This module is named in issue #5857's group-18 file list, but neither of its
two checks is switched onto Epic #5509's shared exact-geometry kernel:

* :func:`check_pth_hole_clearance` already measures *exact* shapely geometry
  (``hole.distance(geom)``) -- there is no approximation here for the kernel
  to replace.  The PTH hole itself can be **oval and drill-offset**
  (:func:`_hole_geometry`), which the kernel's ``KPad``/``KVia`` models do not
  represent (a drilled hole is always a circle centred on the shape's own
  ``cx``/``cy`` there).  Routing it through the kernel would mean adding an
  oval/offset hole primitive -- a kernel *model* change, which scope guard #3
  reserves for a phase that updates the kernel's own parity suite alongside
  it, not this one.
* :func:`check_silk_pad_clearance` compares printed ink to apertures with
  shapely. For the strict stencil minimum, it uses the kernel's board-space
  pad core and radius to measure rounded lands between polygon vertices.

Both stay on their current, already-exact shapely implementations.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import replace
from typing import TYPE_CHECKING, Any, NamedTuple

from kicad_tools._shapely import require_shapely

from ..violations import DRCResults, DRCViolation
from .base import DRC_TOLERANCE

if TYPE_CHECKING:
    from kicad_tools.manufacturers import DesignRules
    from kicad_tools.schema.pcb import PCB, Footprint, Pad


# Allocate at most one tenth of the checker tolerance to each curved construction.
_SILK_CHORD_ERROR_MM = DRC_TOLERANCE / 10
# Pinned native DRC reports a stencil shortfall of one file unit (0.000001 mm).
STENCIL_FLOAT_EPSILON_MM = 1e-9


def _quadrant_segments(radius: float, max_error_mm: float) -> int:
    from kicad_tools.core.board_outline import circle_segment_count

    if radius <= 0:
        return 16
    return max(16, (circle_segment_count(radius, max_error_mm) + 3) // 4)


def silk_clearance_buffer(geometry: Any, radius: float) -> Any:
    """Buffer a mask or line keepout within the silk clearance chord-error budget."""
    return geometry.buffer(radius, quad_segs=_quadrant_segments(radius, _SILK_CHORD_ERROR_MM))


def _hole_geometry(pad: Pad, footprint: Footprint, *, max_error_mm: float | None = None):
    """Round/slotted drill at the pad anchor. KiCad offsets move the copper land."""
    from shapely.affinity import rotate, translate  # type: ignore[import-untyped]
    from shapely.geometry import LineString, Point  # type: ignore[import-untyped]

    from .clearance import _transform_pad_position

    width = height = pad.drill
    node = pad._sexp_node.find("drill") if pad._sexp_node is not None else None
    if node is not None and node.get_string(0) == "oval":
        width, height = node.get_float(1) or 0, node.get_float(2) or 0
    if width <= 0 or height <= 0:
        return None
    radius = min(width, height) / 2
    half_line = abs(width - height) / 2
    ends = (
        ((-half_line, 0), (half_line, 0)) if width >= height else ((0, -half_line), (0, half_line))
    )
    segments = 64 if max_error_mm is None else _quadrant_segments(radius, max_error_mm)
    geom = (LineString(ends) if half_line else Point(0, 0)).buffer(radius, quad_segs=segments)
    geom = rotate(geom, -pad.rotation, origin=(0, 0))
    return translate(geom, *_transform_pad_position(pad, footprint))


def check_pth_hole_clearance(pcb: PCB, rules: DesignRules) -> DRCResults:
    """Different-net PTH-hole to track (outer) or all copper (inner)."""
    results = DRCResults()
    if rules.min_pth_hole_to_track_mm is None and rules.min_inner_pth_hole_to_copper_mm is None:
        return results
    require_shapely("PTH hole clearance")
    import shapely  # type: ignore[import-untyped]
    from shapely import STRtree
    from shapely.geometry import LineString

    from .clearance import (
        ClearanceRule,
        _arc_copper_geom,
        _collect_zone_fills,
        _element_to_shapely_geom,
        _pad_on_layer,
        _transform_pad_position,
    )

    holes = [
        (fp, pad, _hole_geometry(pad, fp))
        for fp in pcb.footprints
        for pad in fp.pads
        if pad.type == "thru_hole"
    ]
    fills = (
        _collect_zone_fills(pcb, include_unassigned=True)
        if rules.min_inner_pth_hole_to_copper_mm is not None
        else {}
    )
    for layer in pcb.copper_layers:
        inner = layer.name not in ("F.Cu", "B.Cu")
        inner_minimum = rules.min_inner_pth_hole_to_copper_mm if inner else None
        minimum = max(rules.min_pth_hole_to_track_mm or 0, inner_minimum or 0)
        if not minimum:
            continue
        copper = []
        for elem in ClearanceRule()._collect_elements(pcb, layer.name):
            if elem.element_type == "segment":
                x1, y1, x2, y2, width = elem.geometry
                geom = LineString(((x1, y1), (x2, y2))).buffer(width / 2, quad_segs=64)
            elif elem.element_type == "arc":
                # Issue #9673: arcs are track copper on their own layer, so
                # they count on inner AND outer layers like the segment arm
                # above -- the covering chord footprint the pairwise rules
                # measure (``_arc_copper_geom``), never a pad/via shape.
                geom = _arc_copper_geom(elem)
            elif inner_minimum is not None:
                geom = _element_to_shapely_geom(elem)
            else:
                continue
            if geom is not None:
                copper.append((elem.net_number, geom, elem.reference, elem.source_pad))
        if inner_minimum is not None:
            copper.extend(
                (fill.net_number, fill.polygon, f"Zone [{fill.net_name}]", None)
                for fill in fills.get(layer.name, [])
            )
        if not copper:
            continue
        tree = STRtree([geom for _, geom, _, _ in copper])
        for fp, pad, hole in holes:
            if hole is None or not _pad_on_layer(pad, layer.name):
                continue
            minx, miny, maxx, maxy = hole.bounds
            query_box = shapely.box(minx - minimum, miny - minimum, maxx + minimum, maxy + minimum)
            for idx in tree.query(query_box):
                net, geom, reference, source_pad = copper[int(idx)]
                # A hole is part of its own pad even without an assigned net.
                # Other net-0 objects have no proven electrical relationship.
                if source_pad is pad or (net != 0 and net == pad.net_number):
                    continue
                distance = hole.distance(geom)
                if distance + DRC_TOLERANCE < minimum:
                    results.add(
                        DRCViolation(
                            rule_id="pth_hole_clearance",
                            severity="error",
                            message=f"PTH hole to copper clearance {distance:.4f}mm < {minimum}mm",
                            location=_transform_pad_position(pad, fp),
                            layer=layer.name,
                            actual_value=distance,
                            required_value=minimum,
                            items=(f"{fp.reference}-{pad.number} hole", reference),
                        )
                    )
    results.rules_checked = 1
    return results


class SilkPadAperture(NamedTuple):
    shape: Any
    reference: str
    stencil_core: Any | None = None
    rounding_radius: float = 0.0

    @property
    def stencil_only(self) -> bool:
        return self.stencil_core is not None

    def ink_gap(self, ink: Any, ink_radius: float) -> float:
        core = self.stencil_core if self.stencil_core is not None else self.shape
        return max(0.0, float(ink.distance(core)) - self.rounding_radius - ink_radius)


def _stencil_aperture(pad: Pad, fp: Footprint, nominal: Any, label: str) -> SilkPadAperture:
    from shapely import MultiPoint

    from ..clearance_shapes import pad_shape

    # The native floor has no copper/mask tolerance band. An exact core and
    # radius reach the rounded land between vertices of its index polygon.
    if pad.shape in ("circle", "oval", "obround", "roundrect"):
        land = pad_shape(pad, fp)
        return SilkPadAperture(
            nominal, label, MultiPoint(land.core).convex_hull, land.corner_radius
        )
    return SilkPadAperture(nominal, label, nominal)


class _StencilInk(NamedTuple):
    shape: Any
    pen_radius: float
    arc: tuple[float, ...] | None = None

    def gap(self, aperture: SilkPadAperture) -> float:
        if self.arc is None:
            return aperture.ink_gap(self.shape, self.pen_radius)

        from kicad_tools.router.fixed_copper_kernel import polygon_rings

        from .clearance import _arc_region_distance, _point_arc_distance, _segment_arc_distance

        core = aperture.stencil_core
        assert core is not None
        if core.geom_type == "Point":
            distance = _point_arc_distance(core.x, core.y, self.arc)[0]
        elif core.geom_type == "LineString":
            start, end = core.coords
            distance = _segment_arc_distance(start[0], start[1], end[0], end[1], self.arc)[0]
        else:
            distance = min(
                _arc_region_distance(self.arc, tuple(tuple(ring) for ring in rings))
                for rings in polygon_rings(core)
            )
        return max(0.0, distance - self.pen_radius - aperture.rounding_radius)


class _PrintedInk(NamedTuple):
    """One printed silk shape with the frame and identity the findings report."""

    shape: Any
    pen_radius: float
    stencil: _StencilInk | None
    side: str
    layer: str
    location: tuple[float, float]
    item: str


def _stencil_ink(graphic, transform, geom, stroke_radius) -> _StencilInk:
    """Retain the true pen and circular centerline at the strict native boundary."""
    from shapely import LineString, MultiPoint, Point, box

    from kicad_tools.core.arcs import arc_sweep

    from .silkscreen import _silk_graphic_style, _stroke_geometry

    filled, width = _silk_graphic_style(graphic)
    half_width = width / 2
    if graphic.graphic_type == "circle" and graphic.center is not None:
        cx, cy = transform(graphic.center) if transform else graphic.center
        radius = math.dist(graphic.center, graphic.end)
        if filled or radius <= half_width:
            return _StencilInk(Point(cx, cy), radius + half_width)
        # A drawn ring can enclose the pad while leaving a legal interior gap.
        return _StencilInk(
            box(cx - radius, cy - radius, cx + radius, cy + radius),
            half_width,
            (cx, cy, radius, 0.0, math.tau),
        )
    if graphic.graphic_type == "arc" and graphic.mid is not None:
        points = [graphic.start, graphic.mid, graphic.end]
        if transform:
            points = [transform(p) for p in points]
        sweep = arc_sweep(*points)
        if sweep is None:
            return _StencilInk(LineString([points[0], points[-1]]), half_width)
        angle = sweep.sweep if sweep.counter_clockwise else -sweep.sweep
        bounds = MultiPoint([*points, *sweep.axis_extreme_points()]).envelope
        return _StencilInk(
            bounds, half_width, (*sweep.center, sweep.radius, sweep.start_angle, angle)
        )
    if graphic.graphic_type in ("poly", "rect"):
        solid = replace(graphic, fill="yes", stroke_width=0.0, legacy_width=0.0)
        outline = _stroke_geometry(solid, transform)
        if outline is not None:
            return _StencilInk(outline if filled else outline.boundary, half_width)
    return _StencilInk(geom, stroke_radius)


def silk_pad_apertures(
    footprints: Iterable[Footprint],
    default_margin: float | None,
    *,
    board_declared: bool = False,
    board_version: int = 0,
) -> dict[str, list[SilkPadAperture]]:
    """Pad shapes measured by the clearance rule, in the footprints' coordinate frame.

    ``default_margin`` is the board-level margin, the last resort of the
    ``mask_geometry.pad_mask_margin`` precedence (pad, then footprint, then
    board — Issue #10326). An unknown (``None``) board value behaves as the
    native default of zero. For an NPTH pad, the issued pad rule reaches the
    outermost of the nominal pad and the actual drill on each copper or mask
    side. With copper on the pad, a mask margin expands its nominal shape
    on the side it opens. KiCad plots a mask-only NPTH at its nominal size.
    On a stencil-only face the native rule measures the nominal pad. Drill
    clearance is independent, as are paste expansion and its plotted size.
    """
    from shapely import union_all

    from ..mask_geometry import pad_mask_margin, pad_mask_sides
    from .clearance import _pad_has_no_copper, _pad_polygon

    by_side: dict[str, list[SilkPadAperture]] = {"F": [], "B": []}
    board_margin = default_margin if default_margin is not None else 0.0
    for fp in footprints:
        for pad in fp.pads:
            if pad.type not in ("smd", "thru_hole", "connect", "np_thru_hole"):
                continue
            npth = pad.type == "np_thru_hole"
            if npth:
                segments = _quadrant_segments(min(pad.size) / 2, _SILK_CHORD_ERROR_MM)
                nominal = _pad_polygon(pad, fp, quad_segs=segments)
                drill = _hole_geometry(pad, fp, max_error_mm=_SILK_CHORD_ERROR_MM)
            else:
                nominal, drill = _pad_polygon(pad, fp), None
            # union_all ignores a missing nominal outline or an absent drill.
            base = union_all((nominal, drill)) if npth else nominal
            if base is None or base.is_empty:
                continue
            margin, _source = pad_mask_margin(
                pad, fp, board_margin, board_declared, board_version=board_version
            )
            mask_sides = pad_mask_sides(pad)
            aperture = base
            # KiCad 10.0.6 Gerbers apply an NPTH mask margin when the pad
            # declares copper, including copper on the opposite face.
            expand_mask = not npth or not _pad_has_no_copper(pad)
            if mask_sides and nominal is not None and expand_mask:
                expansion = max(margin or 0, 0)
                expanded = (
                    silk_clearance_buffer(nominal, expansion) if npth else nominal.buffer(expansion)
                )
                aperture = expanded.union(drill) if drill is not None else expanded
            label = f"{fp.reference}-{pad.number}" if pad.number else fp.reference
            if npth and not pad.number:
                label += " (NPTH)"
            stencil = None
            for side in ("F", "B"):
                on_copper = any(layer in pad.layers for layer in ("*.Cu", "F&B.Cu", f"{side}.Cu"))
                exposed = side in mask_sides
                shape = aperture if exposed else base
                if (on_copper or (npth and exposed)) and not shape.is_empty:
                    by_side[side].append(SilkPadAperture(shape, label))
                elif (
                    npth
                    and nominal is not None
                    and not nominal.is_empty
                    and any(
                        layer in pad.layers for layer in (f"{side}.Paste", "*.Paste", "F&B.Paste")
                    )
                ):
                    # The issued pad rule measures the nominal land on this
                    # face. The independent hole rule still measures the bore.
                    if stencil is None:
                        stencil = _stencil_aperture(pad, fp, nominal, label)
                    by_side[side].append(stencil)
    return by_side


def check_silk_pad_clearance(pcb: PCB, rules: DesignRules) -> DRCResults:
    """Exact modeled silk strokes and rendered text versus pad apertures on the same side.

    Graphics come from the geometry model. Visible silk text -- ``gr_text``,
    footprint fields and ``fp_text``, text boxes and table cells -- is
    measured as the glyph ink KiCad renders, never as a bounding box: a
    fabricator reads gerbers, where text is printed like any other stroke
    (Issue #11617). Hidden text and text on the other silk side are not
    measured. Text KiCad could not measure is reported as
    ``silk_pad_clearance_geometry_unverified`` instead of reading as clear.
    The existing text advisory checks stay available.
    """
    results = DRCResults()
    native_minimum = rules.min_silk_to_pad_clearance_mm
    minimum = native_minimum
    danger = rules.silk_to_pad_danger_mm
    warning = rules.silk_to_pad_warning_mm
    if danger is not None or warning is not None:
        # Two-tier mode (Issue #8844): error <= danger, warning <= warning.
        if danger is None:
            danger = minimum if minimum is not None else 0.0
        if warning is None or warning < danger:
            warning = danger
        minimum = warning
    else:
        danger = warning = None
    if minimum is None:
        return results
    require_shapely("silk pad clearance")
    import shapely
    from shapely import STRtree
    from shapely.geometry import LineString

    from ..mask_geometry import board_mask_margin
    from ..native_silk_text import printed_text_shapes
    from .silkscreen import (
        _board_frame_shift,
        _fp_transform,
        _graphic_anchor,
        _silk_graphic_style,
        _silk_side,
        _stroke_geometry,
    )

    strokes: list[tuple[Any, Any, str, tuple[float, float]]] = []
    for fp in pcb.footprints:
        for graphic in fp.graphics:
            strokes.append((graphic, _fp_transform(fp), fp.reference, fp.position))
    # Board-level gr_* keep the file's sheet-absolute coordinates while pads
    # are board-relative; shift strokes and reported locations (Issue #9642).
    to_board = _board_frame_shift(pcb)
    has_origin = any(getattr(pcb, "_board_origin", (0.0, 0.0)))
    board_xf = to_board if has_origin else None
    strokes.extend(
        (graphic, board_xf, "board", to_board(_graphic_anchor(graphic))) for graphic in pcb.graphics
    )
    board_margin, board_declared = board_mask_margin(pcb)
    apertures_by_side = silk_pad_apertures(
        pcb.footprints,
        board_margin,
        board_declared=board_declared,
        board_version=pcb._file_version(),
    )
    trees: dict[str, Any] = {
        side: STRtree([entry.shape for entry in entries])
        for side, entries in apertures_by_side.items()
        if entries
    }
    stencil_sides = {
        s for s, entries in apertures_by_side.items() if any(a.stencil_only for a in entries)
    }

    inks: list[_PrintedInk] = []
    for graphic, transform, reference, location in strokes:
        silk_side = _silk_side(graphic.layer)
        if silk_side is None or silk_side not in trees:
            continue
        stroke_radius = 0.0
        if graphic.graphic_type == "line" and graphic.start != graphic.end:
            # A round-ended line is its centreline swept by a disc. Subtract
            # the true pen radius so even a wide, off-axis cap measures exactly.
            endpoints = [graphic.start, graphic.end]
            geom = LineString([transform(p) for p in endpoints] if transform else endpoints)
            stroke_radius = _silk_graphic_style(graphic)[1] / 2
        else:
            geom = _stroke_geometry(graphic, transform)
        if geom is None:
            continue
        # Same-label siblings (a footprint's several fp_poly / fp_line silk
        # strokes all read as "U10 poly") are otherwise indistinguishable in
        # ``items``; append the element's own UUID so a finding points at one
        # specific shape in the board file.  Mirrors the ``silk_overlap``
        # convention from #4987 (Issue #5811).
        silk_uuid = getattr(graphic, "uuid", "")
        silk_item = f"{reference} {graphic.graphic_type}"
        if silk_uuid:
            silk_item = f"{silk_item} {{{silk_uuid}}}"
        inks.append(
            _PrintedInk(
                geom,
                stroke_radius,
                _stencil_ink(graphic, transform, geom, stroke_radius)
                if silk_side in stencil_sides
                else None,
                silk_side,
                graphic.layer,
                location,
                silk_item,
            )
        )

    for side, label, layer, ink, location, failure in printed_text_shapes(pcb, trees, pcb.path):
        if failure:
            results.add(
                DRCViolation(
                    rule_id="silk_pad_clearance_geometry_unverified",
                    severity="error",
                    message=f"Could not check {label} against pads. {failure}",
                    location=None,
                    layer=layer,
                    items=(label, "pad clearance"),
                )
            )
            continue
        if ink.is_empty:
            continue
        # Glyph ink is already the printed shape, polygonized by KiCad to
        # DRC_TOLERANCE inward, the error every threshold here absorbs. On a
        # stencil-only face it is its own exact ink: there is no pen to subtract.
        inks.append(
            _PrintedInk(
                ink,
                0.0,
                _StencilInk(ink, 0.0) if side in stencil_sides else None,
                side,
                layer,
                location,
                label,
            )
        )

    for ink in inks:
        side_entries = apertures_by_side[ink.side]
        minx, miny, maxx, maxy = ink.shape.bounds
        if ink.stencil is not None and ink.stencil.arc is not None:
            # The ordinary arc is tessellated and can miss its true extrema.
            x0, y0, x1, y1 = ink.stencil.shape.bounds
            pen = ink.stencil.pen_radius
            minx, miny = min(minx, x0 - pen), min(miny, y0 - pen)
            maxx, maxy = max(maxx, x1 + pen), max(maxy, y1 + pen)
        reach = max(minimum, native_minimum or 0) + ink.pen_radius + DRC_TOLERANCE
        query_box = shapely.box(minx - reach, miny - reach, maxx + reach, maxy + reach)
        for idx in trees[ink.side].query(query_box):
            aperture = side_entries[int(idx)]
            if aperture.stencil_only:
                assert ink.stencil is not None
                distance = ink.stencil.gap(aperture)
                if native_minimum is None or distance + STENCIL_FLOAT_EPSILON_MM >= native_minimum:
                    continue
                severity, required = "warning", native_minimum
            else:
                distance = aperture.ink_gap(ink.shape, ink.pen_radius)
                if danger is None:
                    if distance + DRC_TOLERANCE >= minimum:
                        continue
                    severity, required = "error", minimum
                elif distance <= danger + DRC_TOLERANCE:
                    severity, required = "error", danger
                elif distance <= minimum + DRC_TOLERANCE:
                    severity, required = "warning", minimum
                else:
                    continue
            precision = 6 if aperture.stencil_only else 4
            results.add(
                DRCViolation(
                    rule_id="silk_pad_clearance",
                    severity=severity,
                    message=f"Silk to pad clearance {distance:.{precision}f}mm < {required}mm",
                    location=ink.location,
                    layer=ink.layer,
                    actual_value=distance,
                    required_value=required,
                    items=(ink.item, aperture.reference),
                )
            )
    results.rules_checked = 1
    return results
