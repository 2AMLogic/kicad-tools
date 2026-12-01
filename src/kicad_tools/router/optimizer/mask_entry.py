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

The other arrangement the router leaves is an axis-aligned stub into the pad
with a 45 degree leg bending at the stub's end, beside the opening it does not
enter (board 05's SENSE_IN at U2/13, PG_DELAY at U3/7 and HALL_A at J3/3).
:func:`pad_exit_slides` moves that leg off the opening: the joint backs off
along the stub and the 45 degree leg moves onto the parallel line through the
new joint, or the two legs change places.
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

    *axis* is the signed unit step of the travel; the stub leaves *centre* along ``-axis``.  The opening is convex and lies
    along the travel from *centre* -- which it holds (:func:`pad_entry_stubs`) or reaches from outside
    (:func:`pad_exit_slides`) -- so a step of the opening's own span plus the clearance and the width
    along ``-axis`` always lands a track end clear of it, which bounds the scan.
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
    caller takes the first proposal it accepts and then offers the chain
    again, so a chain defective at both ends is re-seated at each.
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


def _lattice_direction(a: tuple[float, float], b: tuple[float, float]) -> tuple[int, int] | None:
    """The 45 degree lattice step from *a* to *b*, else ``None``.

    An axis-aligned step is ``(±1, 0)`` or ``(0, ±1)`` and a true diagonal is
    ``(±1, ±1)``; a zero step or any other angle is not a lattice leg.
    """
    from ..quantize import is_45_aligned

    dx, dy = b[0] - a[0], b[1] - a[1]
    if (dx == 0) == (dy == 0):
        if dx == 0 or not is_45_aligned(dx, dy):
            return None
        return (1 if dx > 0 else -1, 1 if dy > 0 else -1)
    if dx == 0:
        return (0, 1 if dy > 0 else -1)
    return (1 if dx > 0 else -1, 0)


def _crossing(
    axis_dir: tuple[int, int],
    axis_point: tuple[float, float],
    diagonal_dir: tuple[int, int],
    diagonal_point: tuple[float, float],
) -> tuple[float, float]:
    """Where the 45 degree line through *diagonal_point* crosses the axis-aligned line through *axis_point*."""
    if axis_dir[0]:
        x = diagonal_point[0] + (axis_point[1] - diagonal_point[1]) * (
            diagonal_dir[0] / diagonal_dir[1]
        )
        return (x, axis_point[1])
    y = diagonal_point[1] + (axis_point[0] - diagonal_point[0]) * (
        diagonal_dir[1] / diagonal_dir[0]
    )
    return (axis_point[0], y)


def _along(
    a: tuple[float, float], b: tuple[float, float], direction: tuple[int, int], minimum: float
) -> bool:
    """Whether *b* lies from *a* along *direction*, at least *minimum* away."""
    dx, dy = b[0] - a[0], b[1] - a[1]
    if abs(dx * direction[1] - dy * direction[0]) > 1e-6:
        return False
    return (dx * direction[0] + dy * direction[1]) / math.hypot(*direction) >= minimum - 1e-6


def _grew(a: tuple[float, float], b: tuple[float, float], direction: tuple[int, int]) -> bool:
    """Whether *b* is a new point from *a* along *direction*: the leg gained copper there."""
    return _along(a, b, direction, 0) and abs(b[0] - a[0]) + abs(b[1] - a[1]) > 1e-9


def pad_exit_slides(
    segments: list[Segment], guard: MaskOpeningGuard, pitch: float
) -> Iterator[tuple[list[Segment], list[Segment]]]:
    """Yield ``(new copper, whole chain)`` for each end of *segments* with a 45 degree leg beside its own pad.

    An end qualifies when its closing legs are an axis-aligned stub whose end
    lies strictly inside a same-net opening on the chain's layer, and a true
    diagonal that turns 45 degrees out of the stub outside the opening and is a
    mask defect against it: copper beside the opening it does not enter.  The
    diagonal has to move off the opening; each proposal keeps every turn a
    multiple of 45 degrees, leaves the chain's two ends where they are and no
    leg shorter than the track width:

    * a slide -- the joint backs off along the stub by whole grid steps until
      the diagonal's end keeps ``seat_clearance`` from the opening, and the
      diagonal moves onto the parallel line through the new joint.  The leg
      beyond the diagonal, which a 45 degree chain makes axis-aligned, either
      keeps its line and changes length, or, when that would leave the
      diagonal shorter than its width, translates with the diagonal and its
      own far end lands where the diagonal beyond it meets it;
    * a swap -- when the chain has no leg beyond the diagonal to slide it
      against, the two legs change places: the stub leaves the diagonal's far
      end and the diagonal, translated, enters the pad at 45 degrees.

    The first item of a proposal is only the copper it adds, for the caller's
    clearance check; an end that cannot qualify yields nothing.
    """
    if len(segments) < 2 or pitch <= 0:
        return
    net, layer = segments[0].net, segments[0].layer

    def leg(a: tuple[float, float], b: tuple[float, float], model: Segment) -> Segment:
        return Segment(*a, *b, model.width, layer, net, model.net_name)

    def same_leg(other: Segment, end: Segment) -> bool:
        return (
            other.end == end.start
            and other.width == end.width
            and other.layer == layer
            and other.net == net
        )

    def axis_direction(leg_: Segment) -> tuple[int, int] | None:
        """The lattice direction of *leg_* when it is axis-aligned, else ``None``."""
        step = _lattice_direction(leg_.start, leg_.end)
        return step if step is not None and not (step[0] and step[1]) else None

    for reverse in (False, True):

        def toward_end(count: int) -> list[Segment]:
            """The ``count`` legs at this end of the chain, read toward its end."""
            return _reverse_path(segments[:count]) if reverse else segments[-count:]

        diag, stub = toward_end(2)
        if not same_leg(diag, stub):
            continue
        travel = _lattice_direction(stub.start, stub.end)
        heading = _lattice_direction(diag.start, diag.end)
        if (
            travel is None
            or heading is None
            or not (heading[0] and heading[1])
            # A 45 degree turn out of the stub, not a V back over it.
            or travel[0] * heading[0] + travel[1] * heading[1] <= 0
        ):
            continue
        centre = (stub.x2, stub.y2)
        found = guard.entry_opening(*centre, net, layer)
        if found is None:
            continue
        opening, land, kind = found
        joint = (diag.x2, diag.y2)
        # A joint inside the opening is an own-pad entry the rule judges by
        # its allowance, not copper beside the opening.
        if guard.entry_opening(*joint, net, layer) is not None:
            continue
        if not guard.is_defect(diag, guard.copper(diag), opening, land, kind):
            continue
        width = stub.width

        def seated(replaced: int, legs: list[Segment], copper: list[Segment]):
            """``(copper, chain)``: *legs*, read toward this end, in place of the ``replaced`` legs there."""
            if reverse:
                legs = _reverse_path(legs)
                return copper, [*legs, *segments[replaced:]]
            return copper, [*segments[:-replaced], *legs]

        length = _stub_length(joint, travel, width, opening, guard, pitch)
        if length is not None:
            back = (travel[0] * length, travel[1] * length)
            seat = (joint[0] - back[0], joint[1] - back[1])
            growth = leg(joint, seat, stub)
            far = toward_end(3)[0] if len(segments) >= 3 else None
            far_dir = axis_direction(far) if far is not None and same_leg(far, diag) else None
            if far is not None and far_dir is not None:
                # The diagonal ends where its new line meets the far leg's own line.
                join = _crossing(far_dir, far.start, heading, seat)
                if _along(far.start, join, far_dir, width) and _along(join, seat, heading, width):
                    copper = [growth, leg(join, seat, diag)]
                    if _grew(diag.start, join, far_dir):
                        copper.append(leg(diag.start, join, far))
                    yield seated(
                        3,
                        [leg(far.start, join, far), leg(join, seat, diag), leg(seat, centre, stub)],
                        copper,
                    )
                elif (far_dir[0] == 0) != (travel[0] == 0) and len(segments) >= 4:
                    # Or the far leg translates with the diagonal and the
                    # diagonal beyond it meets its translated line.
                    beyond = toward_end(4)[0]
                    beyond_dir = (
                        _lattice_direction(beyond.start, beyond.end)
                        if same_leg(beyond, far)
                        else None
                    )
                    if beyond_dir is not None and beyond_dir[0] and beyond_dir[1]:
                        shifted = (diag.x1 - back[0], diag.y1 - back[1])
                        join = _crossing(far_dir, shifted, beyond_dir, beyond.start)
                        if _along(beyond.start, join, beyond_dir, width) and _along(
                            join, shifted, far_dir, width
                        ):
                            copper = [growth, leg(shifted, seat, diag), leg(join, shifted, far)]
                            if _grew(beyond.end, join, beyond_dir):
                                copper.append(leg(beyond.end, join, beyond))
                            yield seated(
                                4,
                                [
                                    leg(beyond.start, join, beyond),
                                    leg(join, shifted, far),
                                    leg(shifted, seat, diag),
                                    leg(seat, centre, stub),
                                ],
                                copper,
                            )
        # Or, with no leg in the chain to slide the diagonal against, the two
        # legs swap places: the stub leaves the diagonal's end and the diagonal
        # enters the pad at 45 degrees.
        if len(segments) == 2:
            offset = (centre[0] - joint[0], centre[1] - joint[1])
            turn = (diag.x1 + offset[0], diag.y1 + offset[1])
            yield seated(
                2,
                [leg(diag.start, turn, stub), leg(turn, centre, diag)],
                [leg(diag.start, turn, stub), leg(turn, centre, diag)],
            )
