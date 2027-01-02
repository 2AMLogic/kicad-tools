"""Dimension DRC rules for trace width, via drill, and annular ring.

This module implements dimension validation rules that check minimum sizes
for traces, vias, and annular rings against manufacturer design rules.
"""

from __future__ import annotations

import math
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from itertools import combinations
from typing import TYPE_CHECKING

from kicad_tools.core.geometry import rotate_pad_offset, segment_to_segment_distance
from kicad_tools.manufacturers.base import (
    DEFAULT_HOLE_TO_HOLE_MM,
    HOLE_PAIR_OTHER,
    HOLE_PAIR_PAD,
    HOLE_PAIR_VIA,
    hole_to_hole_requirement,
)

from ..clearance_shapes import KVia as _KVia
from ..clearance_shapes import hole_gap as _kernel_hole_gap
from ..spatial import Bounds, candidate_pairs
from ..violations import DRCResults, DRCViolation
from .annular_ring import via_ring_or_nominal_mm
from .base import DRC_TOLERANCE, DRCRule
from .clearance import _transform_pad_position

if TYPE_CHECKING:
    from kicad_tools.manufacturers import DesignRules
    from kicad_tools.schema.pcb import PCB, Pad, Via


#: Outer copper layers: the only ones the #10173 JLCDFM trace-width evidence covers.
_OUTER_COPPER_LAYERS = frozenset({"F.Cu", "B.Cu"})

_SlotAxis = tuple[tuple[float, float], tuple[float, float]]


@dataclass(frozen=True)
class _DrillHole:
    """One drilled hole as the hole-to-hole check sees it (Issue #11983).

    ``pair_class`` is the pair this hole forms with another of the same class
    (an ordinary through via or a round plated pad drill), or
    ``HOLE_PAIR_OTHER`` for a hole no published figure covers. A slot is the
    capsule swept by a drill of diameter ``drill`` along ``slot_axis``.
    """

    position: tuple[float, float]
    drill: float
    item: str
    footprint: str  # "" for vias
    net: str
    pair_class: str
    slot_axis: _SlotAxis | None = None
    shape: _KVia = field(init=False)

    def __post_init__(self) -> None:
        # Reuse the drill-only kernel shape across all round-hole comparisons.
        object.__setattr__(self, "shape", _KVia(*self.position, diameter=0.0, drill=self.drill))


def _via_pair_class(via: Via) -> str:
    """Ordinary through via, or unspecified (micro, blind, buried, partial span)."""
    if getattr(via, "is_micro", False):
        return HOLE_PAIR_OTHER
    if getattr(via, "via_type", None) not in (None, "through"):
        return HOLE_PAIR_OTHER
    layers = getattr(via, "layers", None)
    if layers and set(layers) != _OUTER_COPPER_LAYERS:
        return HOLE_PAIR_OTHER
    return HOLE_PAIR_VIA


def _edge_distance(a: _DrillHole, b: _DrillHole) -> float:
    """Drill edge-to-edge distance in mm."""
    if a.slot_axis is not None or b.slot_axis is not None:
        # Round holes have a point centreline. The edge gap subtracts both
        # drill radii from the shortest distance between the centrelines.
        a_start, a_end = a.slot_axis or (a.position, a.position)
        b_start, b_end = b.slot_axis or (b.position, b.position)
        distance = segment_to_segment_distance(*a_start, *a_end, *b_start, *b_end)
        return distance - a.drill / 2 - b.drill / 2
    return _kernel_hole_gap(a.shape, b.shape)


def _drill_bounds(hole: _DrillHole) -> Bounds:
    """Box around the drilled area: the centre or slot axis, grown by the drill radius.

    ``hole.shape`` cannot supply it: its copper diameter is zero, so its copper
    box is the bare centre and leaves the drill radius out.
    """
    (x1, y1), (x2, y2) = hole.slot_axis or (hole.position, hole.position)
    radius = hole.drill / 2
    return (
        min(x1, x2) - radius,
        min(y1, y2) - radius,
        max(x1, x2) + radius,
        max(y1, y2) + radius,
    )


def _nearby_hole_pairs(drills: Sequence[_DrillHole], margin: float) -> Iterator[tuple[int, int]]:
    """Index pairs whose drill edges may lie within ``margin``, in exhaustive order.

    Two boxes more than ``margin`` apart along an axis hold drill edges more
    than ``margin`` apart, so only such pairs are left out (Issue #12105).
    :func:`_edge_distance` reads a drill that is not positive differently, and
    a value that is not finite has no box, so either one keeps every pair.
    """
    bounds = [_drill_bounds(hole) for hole in drills]
    if (
        math.isfinite(margin)
        and all(hole.drill > 0 for hole in drills)
        and all(math.isfinite(value) for box in bounds for value in box)
    ):
        return candidate_pairs(bounds, margin)
    return combinations(range(len(drills)), 2)


def _pad_drill_hole(
    pad: Pad, position: tuple[float, float]
) -> tuple[float, str, _SlotAxis | None] | None:
    """``(drill, pair_class, slot_axis)`` for a plated pad's hole, or ``None``.

    A slotted ``(drill oval W H)`` leaves the legacy ``pad.drill`` scalar at
    zero; both axes are in ``pad.drill_size``.  Equal axes are a round hole.
    """
    size = getattr(pad, "drill_size", None)
    if size is None:
        if pad.drill > 0:
            return pad.drill, HOLE_PAIR_PAD, None
        return None
    width, height = size
    if min(width, height) <= 0:
        return None
    if width == height:
        return width, HOLE_PAIR_PAD, None
    diameter = min(width, height)
    dx, dy = rotate_pad_offset(
        (width - diameter) / 2, (height - diameter) / 2, getattr(pad, "rotation", 0.0)
    )
    x, y = position
    return diameter, HOLE_PAIR_OTHER, ((x - dx, y - dy), (x + dx, y + dy))


class DimensionRules(DRCRule):
    """Check dimension rules for traces and vias.

    Validates:
    - Minimum trace width
    - Minimum via drill diameter
    - Minimum via outer diameter
    - Minimum annular ring: the narrowest copper around the drill on any layer
      the via's barrel crosses
    - Drill-to-drill clearance (hole edge to hole edge)
    - Minimum plated slot length relative to drill width, when specified
    """

    rule_id = "dimensions"
    name = "Dimension Rules"
    description = "Check trace width, via drill, and annular ring dimensions"

    def __init__(self, project_min_hole_to_hole_mm: float | None = None) -> None:
        self.project_min_hole_to_hole_mm = project_min_hole_to_hole_mm

    def check(
        self,
        pcb: PCB,
        design_rules: DesignRules,
    ) -> DRCResults:
        """Check all dimension rules.

        Args:
            pcb: The PCB to check
            design_rules: Design rules from the manufacturer profile

        Returns:
            DRCResults containing dimension violations
        """
        results = DRCResults()

        # Check trace widths
        self._check_trace_widths(pcb, design_rules, results)

        # Check via dimensions
        self._check_via_dimensions(pcb, design_rules, results)

        # Check drill-to-drill clearance
        self._check_drill_clearance(pcb, design_rules, results)

        results.rules_checked = 5
        ratio = getattr(design_rules, "min_plated_slot_length_width_ratio", None)
        if ratio is not None:
            self._check_plated_slots(pcb, ratio, results)
            results.rules_checked += 1

        return results

    def _check_plated_slots(self, pcb: PCB, ratio: float, results: DRCResults) -> None:
        """Check overall nominal plated slot length, including both round ends."""
        for fp in pcb.footprints:
            for pad in fp.pads:
                if pad.type != "thru_hole" or pad.drill_size is None:
                    continue
                width, length = sorted(pad.drill_size)
                if width <= 0 or length == width or length + DRC_TOLERANCE >= ratio * width:
                    continue
                item = f"{fp.reference}.{pad.number}"
                results.add(
                    DRCViolation(
                        rule_id="dimension_plated_slot_length",
                        severity="error",
                        message=(
                            f"{item} plated slot {length:g} × {width:g} mm has length/width "
                            f"{length / width:.3f}, below the {ratio:g}:1 minimum"
                        ),
                        location=_transform_pad_position(pad, fp),
                        actual_value=length,
                        required_value=ratio * width,
                        items=(item,),
                    )
                )

    def _check_trace_widths(
        self,
        pcb: PCB,
        design_rules: DesignRules,
        results: DRCResults,
    ) -> None:
        """Check minimum trace width for all segments.

        Below ``min_trace_width_mm`` is an error.  Separately (Issue #10173), an
        *outer-layer* track at or above that floor but narrower than the
        stackup's recorded ``trace_width_warning_mm`` receives an advisory.
        The threshold is the measured Good width on the reported board.
        Inner layers are never flagged by the warning (no evidence for them).
        """
        min_width = design_rules.min_trace_width_mm
        warn_width = getattr(design_rules, "trace_width_warning_mm", None)

        # Straight tracks and circular track arcs share the same width rules.
        for segment in [*pcb.segments, *getattr(pcb, "arcs", [])]:
            if (
                warn_width is not None
                and segment.layer in _OUTER_COPPER_LAYERS
                and segment.width + DRC_TOLERANCE >= min_width
                and segment.width + DRC_TOLERANCE < warn_width
            ):
                net = pcb.get_net(segment.net_number)
                net_name = net.name if net else f"net:{segment.net_number}"
                results.add(
                    DRCViolation(
                        rule_id="dimension_trace_width",
                        severity="warning",
                        message=(
                            f"Outer trace width {segment.width:.4f} mm is below the "
                            f"{warn_width:.4f} mm advisory threshold. JLCDFM graded "
                            "0.1016 mm Danger and 0.1524 mm Good on the reported board."
                        ),
                        location=segment.start,
                        layer=segment.layer,
                        actual_value=segment.width,
                        required_value=warn_width,
                        items=(net_name,),
                    )
                )
            if segment.width + DRC_TOLERANCE < min_width:
                # Get net name if available
                net = pcb.get_net(segment.net_number)
                net_name = net.name if net else f"net:{segment.net_number}"

                results.add(
                    DRCViolation(
                        rule_id="dimension_trace_width",
                        severity="error",
                        message=(f"Trace width {segment.width:.3f}mm < minimum {min_width:.3f}mm"),
                        location=segment.start,
                        layer=segment.layer,
                        actual_value=segment.width,
                        required_value=min_width,
                        items=(net_name,),
                    )
                )

    def _check_via_dimensions(
        self,
        pcb: PCB,
        design_rules: DesignRules,
        results: DRCResults,
    ) -> None:
        """Check via drill, diameter, and annular ring."""
        min_drill = design_rules.min_via_drill_mm
        min_diameter = design_rules.min_via_diameter_mm
        min_annular = design_rules.min_annular_ring_mm

        for via in pcb.vias:
            # Get net name for items list
            net = pcb.get_net(via.net_number)
            net_name = net.name if net else f"net:{via.net_number}"

            # Issue #3118: skip the standard min-via floors for vias
            # tagged as micro vias.  The schema :class:`Via` carries
            # ``via_type == "micro"`` when parsed from ``(via micro
            # ...)`` (round-trip preserved by #3124/#3126); the router
            # primitive :class:`Via` carries ``is_micro=True`` when
            # emitted by :meth:`EscapeRouter._try_in_pad_escape`'s
            # micro-via fallback or by ``kct stitch --micro-via``.
            # Accept either tag so the exemption survives both
            # parse-from-file (validate against a routed PCB) and
            # direct-from-router (validate on an in-memory PCB) call
            # sites.  These vias are intentionally smaller than the
            # manufacturer's standard via floor; jlcpcb-tier1's
            # published Capability+ supports 0.1 mm drill / 0.2 mm OD
            # comfortably so a flat exemption matches the process the
            # manufacturer ships.  Annular ring is still computed off
            # the via's own dimensions, but the check is skipped here
            # too -- the geometric reasoning for micro-via annular
            # rings (with laser-drilled holes) differs from standard
            # through-hole annular floors.
            if getattr(via, "via_type", None) == "micro" or getattr(via, "is_micro", False):
                continue

            # Check drill diameter
            if via.drill + DRC_TOLERANCE < min_drill:
                results.add(
                    DRCViolation(
                        rule_id="dimension_via_drill",
                        severity="error",
                        message=(f"Via drill {via.drill:.3f}mm < minimum {min_drill:.3f}mm"),
                        location=via.position,
                        layer=via.layers[0] if via.layers else None,
                        actual_value=via.drill,
                        required_value=min_drill,
                        items=(net_name,),
                    )
                )

            # Check via outer diameter
            if via.size + DRC_TOLERANCE < min_diameter:
                results.add(
                    DRCViolation(
                        rule_id="dimension_via_diameter",
                        severity="error",
                        message=(f"Via diameter {via.size:.3f}mm < minimum {min_diameter:.3f}mm"),
                        location=via.position,
                        layer=via.layers[0] if via.layers else None,
                        actual_value=via.size,
                        required_value=min_diameter,
                        items=(net_name,),
                    )
                )

            # Check annular ring: the narrowest copper around the drill on any
            # layer the barrel crosses (Issue #12138), not the front layer's
            # size alone.
            annular_ring = via_ring_or_nominal_mm(via, pcb)
            if annular_ring + DRC_TOLERANCE < min_annular:
                results.add(
                    DRCViolation(
                        rule_id="dimension_annular_ring",
                        severity="error",
                        message=(
                            f"Annular ring {annular_ring:.3f}mm < minimum {min_annular:.3f}mm"
                        ),
                        location=via.position,
                        layer=via.layers[0] if via.layers else None,
                        actual_value=annular_ring,
                        required_value=min_annular,
                        items=(net_name,),
                    )
                )

    def _check_drill_clearance(
        self,
        pcb: PCB,
        design_rules: DesignRules,
        results: DRCResults,
    ) -> None:
        """Check drill-to-drill (hole-to-hole) clearance, edge to edge.

        The required distance depends on the pair (Issue #11983), see
        :func:`~kicad_tools.manufacturers.base.hole_to_hole_requirement`:

        - two ordinary through vias: ``min_via_hole_to_hole_mm``;
        - two round plated pad drills: ``min_pad_hole_to_hole_mm``;
        - every other pair (via-to-pad, micro / blind / buried vias, slotted
          drills), and every pair of a profile without pair figures:
          ``min_hole_to_hole_mm``.

        These are dedicated fab specs, distinct from ``min_clearance_mm``
        (copper trace/space). Net relationship does not change the threshold.
        """
        requirements = {
            pair: hole_to_hole_requirement(design_rules, pair)
            for pair in (HOLE_PAIR_VIA, HOLE_PAIR_PAD, HOLE_PAIR_OTHER)
        }
        # Profiles without pair figures keep the plain, unannotated message.
        pair_specific = any(
            getattr(design_rules, name, None) is not None
            for name in ("min_via_hole_to_hole_mm", "min_pad_hole_to_hole_mm")
        )
        # A stricter project minimum can raise each pair independently. On a
        # profile with pair figures, a project value that only repeats the
        # profile scalar is not a tightening: kct writes that scalar into the
        # projects it generates, and applying it would cancel the pair figures.
        floor = self.project_min_hole_to_hole_mm
        if floor is not None and not (
            pair_specific
            and any(
                math.isclose(floor, echo)
                for echo in (DEFAULT_HOLE_TO_HOLE_MM, design_rules.min_hole_to_hole_mm)
            )
        ):
            for pair, (required, _) in requirements.items():
                if floor > required:
                    requirements[pair] = (floor, "project minimum")

        # Collect all drill holes: vias + through-hole pads
        drills: list[_DrillHole] = []

        # Add vias
        for via in pcb.vias:
            net = pcb.get_net(via.net_number)
            # Unconnected vias carry net_number == 0, a single canonical no-net
            # sentinel (schema/pcb.py: self._nets[0] = Net(0, "")), so this
            # fallback yields the identical "net:0" string for *every* floating
            # via -- distinct floating endpoints collide on it. The
            # net-relationship classifier (check_cmd._net_relationship, #4127)
            # is floating-aware and treats such collisions as different-net.
            net_name = net.name if net else f"net:{via.net_number}"
            drills.append(
                _DrillHole(via.position, via.drill, net_name, "", net_name, _via_pair_class(via))
            )

        # Add through-hole pads from footprints
        for fp in pcb.footprints:
            for pad in fp.pads:
                if pad.type != "thru_hole":
                    continue
                # Scalar-only profiles historically checked only round pad drills.
                if not pair_specific and pad.drill <= 0:
                    continue
                position = _transform_pad_position(pad, fp)
                hole = _pad_drill_hole(pad, position)
                if hole is None:
                    continue
                drill, pair_class, slot_axis = hole
                # As with vias above, every floating pad has net_number == 0
                # and net_name == "", so this fallback produces the same
                # "net:0" placeholder for all of them (they collide, not
                # distinct per-pad IDs). check_cmd._net_relationship is
                # floating-aware and classifies any such pair as
                # different-net (#4127).
                net_name = pad.net_name if pad.net_name else f"net:{pad.net_number}"
                drills.append(
                    _DrillHole(
                        position,
                        drill,
                        f"{fp.reference}-{pad.number}:{net_name}",
                        fp.reference,
                        net_name,
                        pair_class,
                        slot_axis,
                    )
                )

        # Check nearby pairs for clearance. A pair fails only with its edges
        # closer than its own requirement, so the largest one bounds the search.
        margin = max(0.0, *(required for required, _ in requirements.values())) + DRC_TOLERANCE
        for i, j in _nearby_hole_pairs(drills, margin):
            first, second = drills[i], drills[j]
            pair = first.pair_class if first.pair_class == second.pair_class else HOLE_PAIR_OTHER
            required, source = requirements[pair]
            edge_distance = _edge_distance(first, second)

            if edge_distance + DRC_TOLERANCE < required:
                # Downgrade to warning when both holes belong to the
                # same footprint (e.g. dense connector pads).  These
                # are intentional by design and should not block builds.
                same_footprint = first.footprint != "" and first.footprint == second.footprint
                severity = "warning" if same_footprint else "error"
                message_prefix = "(same-footprint) " if same_footprint else ""
                message_suffix = f" ({pair}, {source})" if pair_specific else ""

                # Use midpoint as violation location
                mid_x = (first.position[0] + second.position[0]) / 2
                mid_y = (first.position[1] + second.position[1]) / 2

                results.add(
                    DRCViolation(
                        # Issue #4353: the emitted rule_id is
                        # ``hole_to_hole_clearance`` (was
                        # ``dimension_drill_clearance``) so the report
                        # label matches the "Hole-to-hole clearance ..."
                        # message text below.  The old id still parses via
                        # the backwards-compat alias in
                        # ``ViolationType.from_string``.
                        rule_id="hole_to_hole_clearance",
                        severity=severity,
                        message=(
                            f"{message_prefix}Hole-to-hole clearance "
                            f"{edge_distance:.3f}mm < "
                            f"minimum {required:.3f}mm{message_suffix}"
                        ),
                        location=(mid_x, mid_y),
                        layer=None,  # Drills span multiple layers
                        actual_value=edge_distance,
                        required_value=required,
                        items=(first.item, second.item),
                        nets=(first.net, second.net),
                    )
                )
