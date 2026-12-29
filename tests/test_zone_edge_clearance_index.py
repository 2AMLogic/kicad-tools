"""Ordered scalar parity for poured-zone edge clearance (issue #11986)."""

from dataclasses import replace
from itertools import pairwise
from types import SimpleNamespace
from unittest.mock import patch

from kicad_tools.core.board_outline import OutlineSegments
from kicad_tools.core.outline_tessellation import tessellate_arc
from kicad_tools.schema.pcb import PCB, FilledOutlineRegion, Zone, ZoneKeepout
from kicad_tools.validate.checker import DRCChecker
from kicad_tools.validate.rules.edge import EdgeClearanceRule
from kicad_tools.validate.violations import DRCResults, DRCViolation


def _check(zones, outline, regions=()):
    results = DRCResults()
    EdgeClearanceRule()._check_zones(
        SimpleNamespace(zones=zones),
        outline,
        SimpleNamespace(min_copper_to_edge_mm=0.3),
        results,
        filled_regions=regions,
    )
    return results


def _finding(outline, point, zone, *, cutout=False):
    items = (zone.net_name or f"Net {zone.net_number}",)
    if cutout:
        gap = 0.0
        items += ("Inside filled circle cut-out",)
    else:
        # Compute the reference measurement against *every* original segment.
        gap = EdgeClearanceRule()._min_distance_to_outline(point, outline) - outline.max_error_mm
    return DRCViolation(
        rule_id="edge_clearance_zone",
        severity="error",
        message=f"Zone copper to board edge {gap:.3f}mm < minimum 0.30mm",
        location=point,
        layer=zone.layer,
        items=items,
        actual_value=gap,
        required_value=0.3,
    )


def test_ordered_zone_findings_on_segmented_straight_outline():
    # Subdivide the bottom edge. The isolated zero-length edge is the only
    # segment near the authored polygon's failing vertex.
    boundary = [(i / 4, 20) for i in range(81)] + [(20, 40), (0, 40), (0, 20)]
    outline = OutlineSegments([*pairwise(boundary), ((4, 24), (4, 24))])
    at_band = (5, 20.2995)
    past_band = (6, 20.299499)
    assert at_band[1] - 20 < 0.2995  # nominal 500 nm edge needs the float guard
    near_top = (8, 39.8)
    in_cutout = (10, 30)
    near_degenerate = (4.1, 24)
    clear = (5, 26)
    regions = [FilledOutlineRegion("circle", center=in_cutout, radius=1)]
    pour = Zone(
        1,
        "GND",
        "F.Cu",
        polygon=[near_degenerate],  # ignored when fills exist
        filled_polygons=[[at_band, past_band, clear, past_band], [near_top, clear, in_cutout]],
    )
    fallback = Zone(2, "", "B.Cu", polygon=[clear, near_degenerate, at_band])
    keepout = replace(fallback, keepout=ZoneKeepout(copperpour_allowed=False))

    assert _check([pour, keepout, fallback], outline, regions) == DRCResults(
        rules_checked=1,
        violations=[
            _finding(outline, past_band, pour),
            _finding(outline, past_band, pour),
            _finding(outline, near_top, pour),
            _finding(outline, in_cutout, pour, cutout=True),
            _finding(outline, near_degenerate, fallback),
        ],
    )


def test_certified_arc_error_can_bring_a_vertex_into_violation():
    error = 0.002
    top = tessellate_arc((20, 10), (10, 20), (0, 10), max_error=error)
    bottom = tessellate_arc((0, 10), (10, 0), (20, 10), max_error=error)
    outline = OutlineSegments([*pairwise(top), *pairwise(bottom)], max_error_mm=error)
    past_endpoint = (20.301, 10)  # outside even a 0.3 mm box around every chord
    near_chord = (17.05, 17.05)
    pour = Zone(1, "GND", "B.Cu", filled_polygons=[[(10, 10), past_endpoint, near_chord]])

    # Catch a return to exhaustive distance evaluations without timing CI.
    distance = EdgeClearanceRule._point_to_segment_distance
    with patch.object(EdgeClearanceRule, "_point_to_segment_distance", wraps=distance) as measure:
        result = _check([pour], outline)
    assert measure.call_count < len(outline)
    assert result == DRCResults(
        rules_checked=1,
        violations=[_finding(outline, point, pour) for point in (past_endpoint, near_chord)],
    )


def test_cutout_without_outline_segments():
    region = FilledOutlineRegion("circle", center=(5, 5), radius=1)
    pour = Zone(1, "", "F.Cu", polygon=[(0, 0), (5, 5), (1, 1)])
    assert _check([pour], [], [region]) == DRCResults(
        rules_checked=1, violations=[_finding([], (5, 5), pour, cutout=True)]
    )


def test_loaded_zone_locations_in_rule_and_checker(tmp_path):
    path = tmp_path / "offset.kicad_pcb"
    path.write_text(
        """(kicad_pcb (version 20241229) (generator pcbnew)
          (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
          (gr_circle (center 80 60) (end 90 60) (fill no) (layer "Edge.Cuts"))
          (zone (net 0) (net_name "") (layer "F.Cu")
            (polygon (pts (xy 85 60) (xy 89.875 60) (xy 85 61)))
            (filled_polygon (layer "F.Cu") (pts (xy 85 60) (xy 89.875 60) (xy 85 61)))))"""
    )
    pcb = PCB.load(path)
    assert pcb.board_origin == (70, 50)
    checker = DRCChecker(pcb)
    relative = EdgeClearanceRule().check(pcb, checker.design_rules)
    absolute = checker.check_edge_clearances()
    (finding,) = relative.violations
    assert relative.rules_checked == absolute.rules_checked == 4
    assert finding.rule_id == "edge_clearance_zone"
    assert finding.location == (19.875, 10)
    assert absolute.violations == [replace(finding, location=(89.875, 60))]
