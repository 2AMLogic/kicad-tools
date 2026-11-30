"""Re-seat an entry joint the router parked inside its own pad's mask clearance (Issue #9424).

``kct check --mfr`` judges every track segment against each mask opening of
its own net.  A chain that enters a pad through a 45 degree leg whose joint
with the axis-aligned leg before it sits within the fab's mask-to-copper
clearance of the opening is a ``mask_to_copper`` error: the axis leg's rounded
end is copper beside the opening it does not enter (a disjoint pass-through, or
an overlap that is not one clean entry).  Board 05's unattended route carried
two of them on Linux, both from the router's own path and kept by the trace
optimizer's veto, which only declines a rewrite that *grows* the defect count:
SPEED at RV1/2 (0.014 mm) and SENSE_IN at R4/2.

The repair keeps every turn at 45 degrees and the chain monotone.  For the two
closing legs ``axis leg -> 45 degree leg -> pad centre`` it backs the joint off
along the axis leg by the length of an entry stub, translates the 45 degree leg
with it, and lays that stub axis-aligned from the new joint into the pad.  The
stub is a straight entry at 90 degrees with an authored end strictly inside,
the shape the rule reports as ``within_own_pad`` info, and the 45 degree leg now
ends far enough from the opening to be clear of it.  The caller accepts the
rewrite only through the optimizer's ordinary gates -- the chain's anchors,
the net's own copper, the clearance model and the mask veto -- and only when
the chain carries strictly fewer mask defects than before.
"""

from __future__ import annotations

import math
from collections.abc import Iterator

from ..primitives import Segment
from .algorithms import _reverse_path
from .pad_slits import MaskOpeningGuard


def _stub_length(
    centre: tuple[float, float],
    axis: tuple[int, int],
    width: float,
    opening,
    guard: MaskOpeningGuard,
    pitch: float,
) -> float | None:
    """The shortest whole-grid-step stub whose far end keeps ``seat_clearance`` from *opening*.

    *axis* is the signed unit step of the travel; the stub leaves *centre* along ``-axis``.  The opening is convex and holds
    the centre, so the distance from the stepped point to it never decreases;
    a step past the opening's far side is always clear, which bounds the scan.
    """
    min_x, min_y, max_x, max_y = opening.bounds
    span = (max_y - min_y) if axis[1] else (max_x - min_x)
    steps = int(math.ceil((span + guard.seat_clearance + width) / pitch)) + 1
    for step in range(1, steps + 1):
        length = step * pitch
        if guard.clears(centre[0] - axis[0] * length, centre[1] - axis[1] * length, width, opening):
            return length
    return None


def pad_entry_stubs(
    segments: list[Segment], guard: MaskOpeningGuard, pitch: float
) -> Iterator[tuple[list[Segment], list[Segment]]]:
    """Yield ``(new legs, whole chain)`` for each end of *segments* that can be re-seated.

    An end qualifies when its last two legs are an axis-aligned leg turning 45
    degrees into a true diagonal that ends strictly inside a same-net opening
    on the chain's layer, and the axis leg is a mask defect against that
    opening.  The axis leg must keep at least its own width once the joint has
    backed off; an end that cannot, or does not, qualify yields nothing.  The
    caller takes the first proposal it accepts, so a chain defective at both
    ends is re-seated at one end per optimizer pass.
    """
    from ..quantize import is_45_aligned

    if len(segments) < 2 or pitch <= 0:
        return
    net, layer = segments[0].net, segments[0].layer
    for reverse in (False, True):
        axis_leg, entry = _reverse_path(segments[:2]) if reverse else segments[-2:]
        if (
            axis_leg.end != entry.start
            or axis_leg.width != entry.width
            or axis_leg.layer != entry.layer
            or entry.net != net
            or entry.layer != layer
        ):
            continue
        ex, ey = entry.x2 - entry.x1, entry.y2 - entry.y1
        if ex == 0 or ey == 0 or not is_45_aligned(ex, ey):
            continue
        dx, dy = axis_leg.x2 - axis_leg.x1, axis_leg.y2 - axis_leg.y1
        if (dx == 0) == (dy == 0):
            continue
        # A 45 degree turn, not a V: the axis leg travels toward the pad along
        # the axis the diagonal moves on.
        axis = (1 if dx else 0, 1 if dy else 0)
        travel = math.copysign(1.0, dx or dy)
        if travel != math.copysign(1.0, ex if axis[0] else ey):
            continue
        # From here ``axis`` is the signed unit step of the travel, so the stub
        # and the joint's back-off follow the leg in any of the four directions.
        axis = (axis[0] * int(travel), axis[1] * int(travel))
        centre = (entry.x2, entry.y2)
        found = guard.entry_opening(*centre, net, layer)
        if found is None:
            continue
        opening, land, kind = found
        if not guard.is_defect(axis_leg, guard.copper(axis_leg), opening, land, kind):
            continue
        length = _stub_length(centre, axis, axis_leg.width, opening, guard, pitch)
        if length is None:
            continue
        back = (axis[0] * length, axis[1] * length)
        joint = (axis_leg.x2 - back[0], axis_leg.y2 - back[1])
        # Signed along the travel: a joint that backs off past the leg's start
        # would turn the leg around, and a stub of a leg is a sliver.
        ahead = (joint[0] - axis_leg.x1) * axis[0] + (joint[1] - axis_leg.y1) * axis[1]
        if ahead < axis_leg.width:
            continue
        seat = (centre[0] - back[0], centre[1] - back[1])
        points = [(axis_leg.x1, axis_leg.y1), joint, seat, centre]
        legs = [
            Segment(*a, *b, axis_leg.width, layer, net, axis_leg.net_name)
            for a, b in zip(points, points[1:], strict=False)
        ]
        if reverse:
            legs = _reverse_path(legs)
            yield legs, [*legs, *segments[2:]]
        else:
            yield legs, [*segments[:-2], *legs]
