"""Missing plated through-hole DRC rule (Issue #8840).

JLCDFM warns when a top-layer pad and a bottom-layer pad sit on the same
centre with no hole joining them: the designer meant a through-hole
connection but drew two SMD pads, so the layers are not connected.

Rule ID generated:
    - missing_plated_hole: an F.Cu-only SMD pad and a B.Cu-only SMD pad of
      one net have centres within :data:`COLOCATION_TOLERANCE_MM`, and no
      same-net plated hole (via or plated through-hole pad) has its centre
      on the copper of both pads.  A thermal pad whose top and bottom copper
      are joined by a via array is therefore clean even with no hole at its
      centre; a non-plated hole never counts, because it does not join the
      layers.

The copper is the shape ``kct check``'s clearance rules measure
(:meth:`CopperElement.kernel_shape`), not the pad's ``size`` rectangle
(Issue #12118): a hole beside a round pad, inside the corner of its bounding
box, joins nothing, and a hole on a custom pad's tab joins that pad outside
its anchor.
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING

from ..violations import DRCResults, DRCViolation
from .base import DRCRule

if TYPE_CHECKING:
    from collections.abc import Callable

    from kicad_tools.manufacturers import DesignRules
    from kicad_tools.schema.pcb import PCB, Footprint, Pad

    _OnCopper = Callable[[tuple[float, float]], bool]

MISSING_PLATED_HOLE_RULE_ID = "missing_plated_hole"

#: Centres closer than this (mm) count as co-located.
COLOCATION_TOLERANCE_MM = 0.05

#: A hole centre this far (mm) off a pad's copper still counts as on it.
_ON_COPPER_TOLERANCE_MM = 1e-6


def _on_copper_test(pad: Pad, footprint: Footprint) -> _OnCopper:
    """A predicate for "this hole centre lies on the pad's copper".

    Built once per pad from the shape the clearance rules measure, so rotated
    ovals, rounded corners, drill offsets and custom-pad primitives are the
    copper they are everywhere else in ``kct check``.
    """
    from kicad_tools.validate.clearance_shapes import KPad, KVia, copper_gap

    from .clearance import CopperElement

    shape = CopperElement.from_pad(pad, footprint).kernel_shape()
    tol = _ON_COPPER_TOLERANCE_MM

    if isinstance(shape, KPad) and shape.corner_radius == 0.0 and len(shape.core) == 4:
        # A sharp box: a ``rect`` pad, or the ``size`` box the kernel falls
        # back to for a shape it does not model.  The tolerance is applied
        # along each of the box's own axes, as it always was here; a radial
        # one would round the corners off by up to 0.4 um.
        (ax, ay), (bx, by), (cx, cy), (dx, dy) = shape.core
        mid_x, mid_y = (ax + cx) / 2, (ay + cy) / 2
        width, height = math.hypot(bx - ax, by - ay), math.hypot(dx - ax, dy - ay)
        wx, wy = (bx - ax) / width, (by - ay) / width
        hx, hy = (dx - ax) / height, (dy - ay) / height
        half_w, half_h = width / 2 + tol, height / 2 + tol

        def in_box(hole: tuple[float, float]) -> bool:
            px, py = hole[0] - mid_x, hole[1] - mid_y
            return abs(px * wx + py * wy) <= half_w and abs(px * hx + py * hy) <= half_h

        return in_box

    def on_shape(hole: tuple[float, float]) -> bool:
        return copper_gap(KVia(hole[0], hole[1], diameter=0.0), shape) <= tol

    return on_shape


class MissingPlatedHoleRule(DRCRule):
    """Flag co-located top/bottom SMD pads that have no hole between them."""

    rule_id = MISSING_PLATED_HOLE_RULE_ID
    name = "Missing Plated Hole"
    description = "Flags co-located top and bottom SMD pads without a plated hole"

    def check(self, pcb: PCB, design_rules: DesignRules) -> DRCResults:
        """Return one ``missing_plated_hole`` warning per co-located pad pair."""
        from kicad_tools.schema.pcb import iter_copper_pads
        from kicad_tools.validate.clearance_shapes import pad_center

        del design_rules
        results = DRCResults()
        results.rules_checked = 1
        top = []
        # Back pads and plated-hole centres by net number (0 included).  A
        # pair on different nets is never a missing hole -- joining card-edge
        # fingers A1/B1 with one would short the nets -- and only a same-net
        # plated hole joins the layers, so a front pad reads just its own
        # net's lists (Issue #12066).  Each list keeps board order.
        bottom: dict[int, list] = {}
        holes: dict[int, list[tuple[float, float]]] = {}
        # ``iter_copper_pads`` leaves out non-plated holes: they join nothing.
        for fp, pad in iter_copper_pads(pcb):
            centre = pad_center(pad, fp)
            if pad.type == "thru_hole" or pad.drill > 0:
                holes.setdefault(pad.net_number, []).append(centre)
            elif pad.type == "smd":
                if "F.Cu" in pad.layers and "B.Cu" not in pad.layers:
                    top.append((fp, pad, centre))
                elif "B.Cu" in pad.layers and "F.Cu" not in pad.layers:
                    bottom.setdefault(pad.net_number, []).append((fp, pad, centre))
        for via in pcb.vias:
            holes.setdefault(via.net_number, []).append((via.position[0], via.position[1]))

        # Copper tests are built only for a co-located pair that has a
        # same-net hole to try, and once per pad however many pairs it is in.
        on_copper: dict[int, _OnCopper] = {}

        def joins(fp: Footprint, pad: Pad) -> _OnCopper:
            test = on_copper.get(id(pad))
            if test is None:
                test = on_copper[id(pad)] = _on_copper_test(pad, fp)
            return test

        for fp_t, pad_t, c_t in top:
            net_holes = holes.get(pad_t.net_number, ())
            for fp_b, pad_b, c_b in bottom.get(pad_t.net_number, ()):
                if math.dist(c_t, c_b) > COLOCATION_TOLERANCE_MM:
                    continue
                if net_holes:
                    on_top, on_bottom = joins(fp_t, pad_t), joins(fp_b, pad_b)
                    if any(on_top(h) and on_bottom(h) for h in net_holes):
                        continue
                results.add(
                    DRCViolation(
                        rule_id=MISSING_PLATED_HOLE_RULE_ID,
                        severity="warning",
                        message=(
                            f"Top pad {fp_t.reference}.{pad_t.number} and bottom pad "
                            f"{fp_b.reference}.{pad_b.number} are co-located with no "
                            f"plated hole between them"
                        ),
                        location=c_t,
                        layer="F.Cu",
                        items=(
                            f"{fp_t.reference}.{pad_t.number}",
                            f"{fp_b.reference}.{pad_b.number}",
                        ),
                    )
                )
        return results
