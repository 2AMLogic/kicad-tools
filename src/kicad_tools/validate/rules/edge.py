"""Edge clearance DRC rules.

This module implements board edge validation rules that check minimum
copper-to-edge and hole-to-edge clearances.
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING

from kicad_tools.core.geometry import point_to_segment_distance as _core_pt_seg_dist

from ..clearance_shapes import (
    ALL_LAYERS,
    min_gap_to_outline,
    outline_shapes,
    pad_local_drill_offset,
)
from ..clearance_shapes import inside_filled_outline_region as _kernel_inside_region
from ..clearance_shapes import make_pad as _kernel_make_pad
from ..clearance_shapes import pad_center as _kernel_pad_center
from ..clearance_shapes import segment_shape as _kernel_segment_shape
from ..clearance_shapes import via_shape as _kernel_via_shape
from ..violations import DRCResults, DRCViolation
from .base import DRCRule, drc_clear

if TYPE_CHECKING:
    from collections.abc import Sequence

    from rtree.index import Index

    from kicad_tools.core.board_outline import Point
    from kicad_tools.manufacturers import DesignRules
    from kicad_tools.schema.pcb import PCB, FilledOutlineRegion, Footprint, Pad


# Floating-point tolerance for the *hole-minimum* edge comparisons (0.1
# micron).  Zone boundaries inset by exactly ``edge_clearance`` via Shapely
# ``buffer`` can land at distances like 0.29999... instead of 0.300 due to
# IEEE-754 rounding.  A 0.1-micron epsilon is well below manufacturing
# precision and prevents false-positive DRC violations at exact boundaries.
#
# Issue #9724: the *copper-to-edge* comparisons (traces, vias, SMD pads, zones)
# no longer use this epsilon -- they moved onto the probed KiCad acceptance
# band via :func:`~kicad_tools.validate.rules.base.drc_clear` (black-box
# probe on pinned kicad-cli 10.0.6, straight rectangular edge, 0.5 mm
# ``min_copper_edge_clearance``: a 500 nm shortfall is accepted and 501 nm
# is flagged -- the same cut-off as the copper-clearance band of #9619;
# pinned in ``tests/test_clearance_slack_kicad_band_9619.py``).  Comparisons
# against ``min_hole_to_edge_mm`` keep this plain float epsilon.
_CLEARANCE_EPSILON_MM = 1e-4

# On short straight outlines a scalar scan costs less than an R-tree query.
_ZONE_INDEX_MIN_EDGES = 64


def _outline_geometry_error(
    outline_segments: Sequence[tuple[tuple[float, float], tuple[float, float]]],
) -> float:
    """Certified chord-chain error to subtract from measured edge clearances."""
    return float(getattr(outline_segments, "max_error_mm", 0.0) or 0.0)


def _zone_edge_index(segments: Sequence[tuple[Point, Point]], reach: float) -> Index:
    """Index the area around each segment where a vertex could fail clearance.

    Any vertex within ``reach`` of a segment lies in its expanded bounding
    box. The scalar distance and acceptance band decide the verdict.
    """
    from rtree.index import Index

    return Index(
        (
            i,
            (
                min(x1, x2) - reach,
                min(y1, y2) - reach,
                max(x1, x2) + reach,
                max(y1, y2) + reach,
            ),
            None,
        )
        for i, ((x1, y1), (x2, y2)) in enumerate(segments)
    )


def _pad_kernel_shape(pad: Pad, footprint: Footprint):
    """This pad's exact kernel shape, for the board-edge gap.

    Mirrors :func:`kicad_tools.validate.clearance_shapes.pad_shape`, the
     canonical board-file pad translation, but reads ``shape`` /
     ``roundrect_rratio`` / ``rotation`` / ``drill`` / ``drill_offset`` through
     ``getattr`` with the same defaults a plain rectangle pad would have.  A real
     :class:`~kicad_tools.schema.pcb.Pad` always carries every one of these
     fields, so this is a no-op there; several of this rule's own regression
     tests drive it with a bare ``SimpleNamespace`` carrying only
     ``position``/``size``, and this is what keeps those fixtures valid
     without requiring them to restate KiCad's own defaults.  The drill offset
     moves the copper off the anchor, never the hole (Issue #11441).
    """
    cx, cy = _kernel_pad_center(pad, footprint)
    offset_x, offset_y = pad_local_drill_offset(pad)
    return _kernel_make_pad(
        getattr(pad, "shape", "rect"),
        pad.size[0],
        pad.size[1],
        getattr(pad, "roundrect_rratio", 0.25),
        getattr(pad, "rotation", 0.0),
        cx,
        cy,
        ALL_LAYERS,
        getattr(pad, "drill", 0.0),
        offset_x,
        offset_y,
    )


def _first_point_inside_region(
    regions: Sequence[FilledOutlineRegion],
    points: Sequence[tuple[float, float]],
) -> tuple[FilledOutlineRegion, tuple[float, float]] | None:
    """The first of ``points`` that lies inside a filled cut-out region.

    Returns the hit region together with the point, so a gap-0 finding can
    name the cut-out shape that caused it.  ``None`` when no point is
    inside any region -- the caller keeps its stroke-only gap.
    """
    for point in points:
        region = _kernel_inside_region(regions, point[0], point[1])
        if region is not None:
            return region, point
    return None


class EdgeClearanceRule(DRCRule):
    """Check copper and hole clearances to board edge.

    Validates that all copper elements (traces, pads, zones) and holes (vias)
    maintain minimum clearance from the board edge as specified by
    manufacturer design rules.

    Rule IDs generated:
        - edge_clearance_trace: Trace too close to board edge
        - edge_clearance_pad: Pad too close to board edge
        - edge_clearance_via: Via too close to board edge
        - edge_clearance_zone: Zone copper too close to board edge
    """

    rule_id = "edge_clearance"
    name = "Edge Clearance"
    description = "Check copper-to-edge and hole-to-edge clearances"

    def check(
        self,
        pcb: PCB,
        design_rules: DesignRules,
    ) -> DRCResults:
        """Check all edge clearance rules.

        Args:
            pcb: The PCB to check
            design_rules: Design rules from the manufacturer profile

        Returns:
            DRCResults containing edge clearance violations
        """
        results = DRCResults()

        # Get board outline segments for distance calculations.
        # These are now in board-relative coordinates.
        outline_segments = pcb.get_board_outline_segments()
        # Filled Edge.Cuts shapes are cut-out regions: copper inside one is
        # at gap 0 (Issue #9690).  The stroke geometry carries every
        # shape's boundary (rect edges, poly chains, circle rings), so
        # copper that only straddles a cut-out boundary -- all sample
        # points outside -- is measured by the gap below.
        filled_regions = pcb.get_board_outline_filled_regions()
        if not outline_segments and not filled_regions:
            # No board outline defined, can't check edge clearances
            return results

        # Board origin needed to convert sheet-absolute element coordinates
        # (segments, vias, zones) into board-relative space so they match
        # the outline coordinate frame.
        origin = pcb.board_origin

        # Check each type of copper element
        self._check_segments(pcb, outline_segments, design_rules, results, origin, filled_regions)
        self._check_vias(pcb, outline_segments, design_rules, results, origin, filled_regions)
        self._check_pads(pcb, outline_segments, design_rules, results, filled_regions)
        self._check_zones(pcb, outline_segments, design_rules, results, origin, filled_regions)

        return results

    def _check_segments(
        self,
        pcb: PCB,
        outline_segments: list[tuple[tuple[float, float], tuple[float, float]]],
        design_rules: DesignRules,
        results: DRCResults,
        origin: tuple[float, float] = (0.0, 0.0),
        filled_regions: Sequence[FilledOutlineRegion] = (),
    ) -> None:
        """Check trace segment clearances to board edge.

        Epic #5509 Phase 4d: the gap is the shared clearance kernel's exact
        segment-to-polyline distance (:func:`~kicad_tools.validate.clearance_shapes.min_gap_to_outline`
        on the *whole* segment), not the old "check both endpoints against the
        outline, ignore the interior" reading.  That mattered whenever an
        outline *vertex* pokes closest to a point in the middle of a trace --
        invisible to an endpoints-only scan but not to kicad-cli.

        Issue #9690: a filled Edge.Cuts shape is a cut-out region, so a
        trace whose start, end or midpoint lies inside one is at gap 0 --
        the interior test runs on those reference points while the stroke
        gap keeps catching boundary-straddling copper.

        ``segment.start`` / ``segment.end`` are board-relative after
        :meth:`PCB.load` (see ``_detect_board_origin`` docstring), so we
        compare them directly against the board-relative outline.  The
        ``origin`` parameter is retained for API stability but is no
        longer used to translate segment endpoints.
        """
        min_clearance = design_rules.min_copper_to_edge_mm
        del origin  # board-relative invariant: no per-call translation needed

        # Issue #9724: copper-to-edge verdicts ride KiCad's probed 500 nm
        # acceptance band (``drc_clear``), so a shortfall kicad-cli accepts
        # is not flagged here.  The gap still carries #9689's conservative
        # arc-tessellation error term, applied above/below unchanged.
        geometry_error = _outline_geometry_error(outline_segments)
        edges = outline_shapes(outline_segments)

        for segment in pcb.segments:
            gap = min_gap_to_outline(_kernel_segment_shape(segment), edges) - geometry_error

            # Reference points for the filled cut-out interior test: the
            # endpoints plus the midpoint, so a track that passes clean
            # through a cut-out is still caught even when both endpoints
            # sit outside it.
            hit = _first_point_inside_region(
                filled_regions,
                (
                    segment.start,
                    segment.end,
                    (
                        (segment.start[0] + segment.end[0]) / 2.0,
                        (segment.start[1] + segment.end[1]) / 2.0,
                    ),
                ),
            )

            if hit is not None:
                gap = 0.0

            if not drc_clear(gap, min_clearance):
                # Build the finding's witness only now that a finding is
                # being raised: the two O(outline-edges) distance calls
                # below are pure waste on the vast majority of segments
                # that clear the edge (Issue #9715).
                if hit is not None:
                    region, point = hit
                    items: tuple[str, ...] = (
                        f"Net {segment.net_number}",
                        f"Inside filled {region.shape_type} cut-out",
                    )
                else:
                    # Report at whichever endpoint sits closer to the
                    # outline -- the same witness the old endpoints-only
                    # scan would have picked, so a finding still points
                    # near the trouble spot even though the *verdict* now
                    # comes from the full segment.
                    dist_start = self._min_distance_to_outline(segment.start, outline_segments)
                    dist_end = self._min_distance_to_outline(segment.end, outline_segments)
                    point = segment.start if dist_start <= dist_end else segment.end
                    items = (f"Net {segment.net_number}",)
                results.add(
                    DRCViolation(
                        rule_id="edge_clearance_trace",
                        severity="error",
                        message=(
                            f"Trace to board edge {gap:.3f}mm < minimum {min_clearance:.2f}mm"
                        ),
                        location=point,
                        layer=segment.layer,
                        actual_value=gap,
                        required_value=min_clearance,
                        items=items,
                    )
                )

        results.rules_checked += 1

    def _check_vias(
        self,
        pcb: PCB,
        outline_segments: list[tuple[tuple[float, float], tuple[float, float]]],
        design_rules: DesignRules,
        results: DRCResults,
        origin: tuple[float, float] = (0.0, 0.0),
        filled_regions: Sequence[FilledOutlineRegion] = (),
    ) -> None:
        """Check the via copper rim and drill wall against their respective edge limits."""
        copper_min = design_rules.min_copper_to_edge_mm
        hole_min = design_rules.min_hole_to_edge_mm
        del origin  # via.position and the outline are both board-relative

        geometry_error = _outline_geometry_error(outline_segments)
        edges = outline_shapes(outline_segments)

        for via in pcb.vias:
            has_drill = via.drill > 0
            region = _kernel_inside_region(filled_regions, *via.position)
            if region is not None:
                copper_gap = hole_gap = 0.0
            else:
                copper_gap = min_gap_to_outline(_kernel_via_shape(via), edges) - geometry_error
                # Concentric circles share the nearest edge. Adjust the signed
                # gap by the radius difference, retaining the tessellation bound.
                # Without a drill diameter, use the outer rim as a conservative bound.
                hole_gap = copper_gap
                if has_drill:
                    hole_gap += (via.size - via.drill) / 2

            for feature, gap, minimum, clears in (
                ("copper rim", copper_gap, copper_min, drc_clear(copper_gap, copper_min)),
                ("drill wall", hole_gap, hole_min, hole_gap >= hole_min - _CLEARANCE_EPSILON_MM),
            ):
                if clears:
                    continue
                items: tuple[str, ...] = (f"Net {via.net_number}",)
                if region is not None:
                    items += (f"Inside filled {region.shape_type} cut-out",)
                detail = ""
                # Keep the historical finding key for the hole limit and give
                # the new copper constraint its own key for independent waivers.
                if feature == "copper rim":
                    items += (feature,)
                elif not has_drill:
                    detail = " (drill diameter unavailable, using copper rim)"
                results.add(
                    DRCViolation(
                        rule_id="edge_clearance_via",
                        severity="error",
                        message=(
                            f"Via {feature} to board edge{detail} "
                            f"{gap:.6f}mm < minimum {minimum:.6f}mm"
                        ),
                        location=via.position,
                        layer=via.layers[0] if via.layers else None,
                        actual_value=gap,
                        required_value=minimum,
                        items=items,
                    )
                )

        results.rules_checked += 1

    def _check_pads(
        self,
        pcb: PCB,
        outline_segments: list[tuple[tuple[float, float], tuple[float, float]]],
        design_rules: DesignRules,
        results: DRCResults,
        filled_regions: Sequence[FilledOutlineRegion] = (),
    ) -> None:
        """Check pad clearances to board edge.

        Through-hole pads use min_hole_to_edge_mm.
        SMD pads use min_copper_to_edge_mm.

        Epic #5509 Phase 4d: the gap is the shared clearance kernel's exact
        rotated pad polygon (:func:`_pad_kernel_shape`) against the outline,
        in place of the retired "circle of radius ``max(w, h) / 2`` centred
        on the pad" reading.  That circle over-reported copper at every
        corner of a non-square or rotated pad -- an over-rejection, the same
        ``roundrect-corner-gap`` failure mode fixed for pad-vs-pad pairs in
        :mod:`kicad_tools.validate.rules.clearance`.  A through-hole pad's
        *hole* is not modelled here, matching the pre-existing convention:
        this rule has always measured the pad's copper envelope for both
        the SMD and through-hole branches, only switching which rule
        threshold (``min_copper_to_edge_mm`` vs. ``min_hole_to_edge_mm``)
        applies to it.

        Issue #9690: a pad centred inside a filled Edge.Cuts cut-out is at
        gap 0, tested on the pad centre.
        """
        min_copper_clearance = design_rules.min_copper_to_edge_mm
        min_hole_clearance = design_rules.min_hole_to_edge_mm

        geometry_error = _outline_geometry_error(outline_segments)
        edges = outline_shapes(outline_segments)

        for footprint in pcb.footprints:
            fp_x, fp_y = footprint.position
            # KiCad applies the footprint orientation as a NEGATED angle relative
            # to standard CCW math (verified vs pcbnew, issue #3739). Use -rotation
            # so the 2D rotation matrix below matches KiCad's pad world positions.
            fp_rotation = math.radians(-footprint.rotation)
            cos_rot = math.cos(fp_rotation)
            sin_rot = math.sin(fp_rotation)

            for pad in footprint.pads:
                # Transform pad position to board coordinates -- kept
                # alongside _pad_kernel_shape's own (equivalent) pad-centre
                # computation so the violation's reported location is
                # unchanged by this switch.
                pad_local_x, pad_local_y = pad.position
                pad_x = fp_x + (pad_local_x * cos_rot - pad_local_y * sin_rot)
                pad_y = fp_y + (pad_local_x * sin_rot + pad_local_y * cos_rot)
                pad_pos = (pad_x, pad_y)

                kernel_pad = _pad_kernel_shape(pad, footprint)
                gap = min_gap_to_outline(kernel_pad, edges) - geometry_error
                # A drill offset moves the copper off the hole anchor, so test
                # containment at the displaced copper centre (the mean of the
                # core vertices), not at ``pad_pos`` (Issue #11441).
                if kernel_pad.core:
                    copper_pos = (
                        sum(x for x, _ in kernel_pad.core) / len(kernel_pad.core),
                        sum(y for _, y in kernel_pad.core) / len(kernel_pad.core),
                    )
                else:
                    copper_pos = pad_pos
                hit = _first_point_inside_region(filled_regions, (copper_pos,))

                if hit is not None:
                    gap = 0.0

                # Select clearance rule based on pad type.  The through-hole
                # branch keeps the plain epsilon (no probe evidence for a
                # separate hole minimum, #9724); the SMD branch rides the
                # probed copper-to-edge band.
                if pad.type == "thru_hole":
                    min_clearance = min_hole_clearance
                    rule_id = "edge_clearance_pad_hole"
                    violates = gap < min_clearance - _CLEARANCE_EPSILON_MM
                else:
                    min_clearance = min_copper_clearance
                    rule_id = "edge_clearance_pad"
                    violates = not drc_clear(gap, min_clearance)

                if violates:
                    items: tuple[str, ...] = (footprint.reference, f"Pad {pad.number}")
                    if hit is not None:
                        items = (
                            footprint.reference,
                            f"Pad {pad.number}",
                            f"Inside filled {hit[0].shape_type} cut-out",
                        )
                    results.add(
                        DRCViolation(
                            rule_id=rule_id,
                            severity="error",
                            message=(
                                f"Pad {pad.number} to board edge {gap:.3f}mm "
                                f"< minimum {min_clearance:.2f}mm"
                            ),
                            location=pad_pos,
                            layer=footprint.layer,
                            actual_value=gap,
                            required_value=min_clearance,
                            items=items,
                        )
                    )

        results.rules_checked += 1

    def _check_zones(
        self,
        pcb: PCB,
        outline_segments: list[tuple[tuple[float, float], tuple[float, float]]],
        design_rules: DesignRules,
        results: DRCResults,
        origin: tuple[float, float] = (0.0, 0.0),
        filled_regions: Sequence[FilledOutlineRegion] = (),
    ) -> None:
        """Check zone copper clearances to board edge.

        Checks the filled polygon vertices of each zone.

        Issue #9690: a zone vertex inside a filled Edge.Cuts cut-out puts
        that zone copper at gap 0.

        Zone polygon vertices are board-relative after :meth:`PCB.load`;
        the ``origin`` parameter is retained for API stability.
        """
        min_clearance = design_rules.min_copper_to_edge_mm
        del origin  # board-relative invariant: no per-call translation needed

        geometry_error = _outline_geometry_error(outline_segments)

        # Add the certified chord error before pruning: it is deducted from
        # the measured gap below. The index is shared by all checked polygons.
        reach = max(0.0, min_clearance + geometry_error)
        index = None

        for zone in pcb.zones:
            # Rule areas prohibit copper; their boundary is not copper, even
            # when it extends to (or beyond) the board edge.
            if getattr(zone, "keepout", None) is not None:
                continue
            # Check filled polygons (actual copper) rather than boundary
            polygons_to_check = zone.filled_polygons if zone.filled_polygons else [zone.polygon]

            for polygon in polygons_to_check:
                if index is None and polygon and len(outline_segments) >= _ZONE_INDEX_MIN_EDGES:
                    index = _zone_edge_index(outline_segments, reach)
                for point in polygon:
                    region = _kernel_inside_region(filled_regions, *point)
                    if region is not None:
                        distance = 0.0
                    else:
                        candidates = outline_segments
                        if index is not None:
                            candidates = [outline_segments[i] for i in index.intersection(point)]
                        distance = self._min_distance_to_outline(point, candidates) - geometry_error

                    # Issue #9724: zone copper rides the probed copper-to-edge
                    # band, like traces and SMD pads.
                    if not drc_clear(distance, min_clearance):
                        items: tuple[str, ...] = (zone.net_name or f"Net {zone.net_number}",)
                        if region is not None:
                            items = (
                                zone.net_name or f"Net {zone.net_number}",
                                f"Inside filled {region.shape_type} cut-out",
                            )
                        results.add(
                            DRCViolation(
                                rule_id="edge_clearance_zone",
                                severity="error",
                                message=(
                                    f"Zone copper to board edge {distance:.3f}mm "
                                    f"< minimum {min_clearance:.2f}mm"
                                ),
                                location=point,
                                layer=zone.layer,
                                actual_value=distance,
                                required_value=min_clearance,
                                items=items,
                            )
                        )

        results.rules_checked += 1

    def _min_distance_to_outline(
        self,
        point: tuple[float, float],
        outline_segments: list[tuple[tuple[float, float], tuple[float, float]]],
    ) -> float:
        """Calculate minimum distance from a point to the board outline.

        Args:
            point: (x, y) coordinate in mm
            outline_segments: List of line segments forming the board outline

        Returns:
            Minimum distance in mm from point to any outline segment
        """
        min_dist = float("inf")

        for seg_start, seg_end in outline_segments:
            dist = self._point_to_segment_distance(point, seg_start, seg_end)
            min_dist = min(min_dist, dist)

        return min_dist

    @staticmethod
    def _point_to_segment_distance(
        point: tuple[float, float],
        seg_start: tuple[float, float],
        seg_end: tuple[float, float],
    ) -> float:
        """Calculate distance from a point to a line segment.

        Thin wrapper around :func:`kicad_tools.core.geometry.point_to_segment_distance`
        that accepts tuple arguments for API compatibility.

        Args:
            point: (x, y) coordinate
            seg_start: Start of line segment (x, y)
            seg_end: End of line segment (x, y)

        Returns:
            Distance from point to the closest point on the segment
        """
        return _core_pt_seg_dist(
            point[0], point[1], seg_start[0], seg_start[1], seg_end[0], seg_end[1]
        )
