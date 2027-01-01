"""Open acute wedge between two trace legs: one predicate for every detector.

The router's fold-back repair (:mod:`kicad_tools.router.acute_foldback`) and
``kct check``'s ``sharp_trace_corner`` rule
(:mod:`kicad_tools.validate.rules.sharp_trace_corner`) each decide whether two
traces leaving a shared vertex leave an open notch in the copper.  Both call
:func:`wedge_is_open` here (Issue #12036).  Until then each carried a private
copy and the copies drifted: at 0 deg the rule raised ``ZeroDivisionError``
while the router returned ``False`` (Issue #8930), and a parity suite was the
only thing that noticed.

A *leg* is anything with ``start``, ``end`` and ``width`` -- both
:class:`kicad_tools.router.primitives.Segment` and
:class:`kicad_tools.schema.pcb.Segment` qualify (:class:`Leg`).  This module
imports nothing but ``math`` and ``typing``, so importing it from validation
loads neither the router nor a geometry backend.
"""

from __future__ import annotations

import math
from typing import Protocol

__all__ = ["JUNCTION_TOL", "Leg", "far_end", "point_segment_dist", "wedge_is_open"]

#: Vertex coincidence tolerance in mm: how far a leg's endpoint may sit from
#: the junction and still count as *at* it.  The same value as
#: ``acute_foldback.JUNCTION_TOL``, ``sharp_trace_corner._JUNCTION_TOL`` and
#: ``AcidTrapCheck._find_junction``, so every engine picks the same far end.
JUNCTION_TOL = 0.01


class Leg(Protocol):
    """The slice of a trace segment the wedge predicate reads."""

    @property
    def start(self) -> tuple[float, float]: ...

    @property
    def end(self) -> tuple[float, float]: ...

    @property
    def width(self) -> float: ...


def far_end(seg: Leg, junction: tuple[float, float]) -> tuple[float, float]:
    """The endpoint of *seg* that is not *junction*."""
    if (
        abs(seg.start[0] - junction[0]) < JUNCTION_TOL
        and abs(seg.start[1] - junction[1]) < JUNCTION_TOL
    ):
        return (float(seg.end[0]), float(seg.end[1]))
    return (float(seg.start[0]), float(seg.start[1]))


def point_segment_dist(
    p: tuple[float, float],
    a: tuple[float, float],
    b: tuple[float, float],
) -> float:
    """Distance from *p* to the segment ``a``--``b``.

    Kept in the projection form (``a + t * (b - a)``) on purpose.  The margin
    test in :func:`wedge_is_open` is a ``<=`` against a width difference, and
    a thin leg's endpoint can sit on that margin to the last bit; the
    rebased-difference form of
    :func:`kicad_tools.core.geometry.point_to_segment_distance` rounds such a
    point just *above* the margin and turns a filled junction into a finding.
    ``tests/router/test_acute_foldback_parity_8930.py`` pins that geometry, so
    do not delegate to it from here.
    """
    ax, ay = a
    dx, dy = b[0] - ax, b[1] - ay
    len2 = dx * dx + dy * dy
    if len2 == 0:
        return math.dist(p, a)
    t = max(0.0, min(1.0, ((p[0] - ax) * dx + (p[1] - ay) * dy) / len2))
    return math.dist(p, (ax + t * dx, ay + t * dy))


def wedge_is_open(seg1: Leg, seg2: Leg, junction: tuple[float, float], angle_deg: float) -> bool:
    """Whether copper outlines of the two legs leave an unfilled acute notch.

    Judged from the copper outline, not the centrelines: the facing edges of
    the legs only separate at ``s0 = (w1 + w2) / (4 sin(theta / 2))`` along the
    legs, so a leg shorter than that (a width-filled hairpin) leaves solid
    copper, and a thin leg lying entirely inside a wider one adds no notch.
    The verdict is symmetric in *seg1* and *seg2*.

    No production caller reaches here outside the acute window
    (:func:`kicad_tools.explain.checks.acid_trap.is_acute_corner_angle`), but
    a collinear ``angle_deg`` of 0 is answered ``False`` rather than dividing
    by ``sin(0)`` (Issue #8930).
    """
    half = math.radians(angle_deg) / 2
    sin_half = math.sin(half)
    if sin_half <= 0.0:
        return False
    s0 = (seg1.width + seg2.width) / (4 * sin_half)
    p1, p2 = far_end(seg1, junction), far_end(seg2, junction)
    if min(math.dist(junction, p1), math.dist(junction, p2)) <= s0:
        return False
    for thin, wide in ((seg1, seg2), (seg2, seg1)):
        margin = wide.width / 2 - thin.width / 2
        if margin >= 0 and all(
            point_segment_dist(pt, wide.start, wide.end) <= margin for pt in (thin.start, thin.end)
        ):
            return False
    return True
