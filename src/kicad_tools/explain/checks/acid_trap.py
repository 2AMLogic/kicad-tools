"""Acid trap (acute angle) detection.

Acute angles in traces can trap etchant during manufacturing,
leading to over-etching and reliability issues.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from itertools import chain, combinations
from typing import TYPE_CHECKING, Any

from ...validate.spatial import nearby_segment_pairs
from ..mistakes import Mistake, MistakeCategory

if TYPE_CHECKING:
    from ...schema.pcb import PCB


# Minimum angle to avoid acid traps (degrees)
MIN_TRACE_ANGLE_DEG = 90

# Tolerance below the minimum before a joint is reported (degrees).  A joint
# at 89.7 deg is a rounded right angle, not an acid trap (issue #8663).
ANGLE_TOLERANCE_DEG = 1.0

# Angles below this are collinear overlaps (a segment doubling back on
# another), not corners; they are a separate defect class (issue #8663).
MIN_CORNER_ANGLE_DEG = 1.0

# Guard at each edge of the sharp-corner window (degrees).  KiCad stores
# coordinates on a 1 nm grid, and rounding a short leg's endpoints to it moves
# the computed angle by up to about 1e-4 deg for 0.3 mm legs; ``acos`` is
# ill-conditioned near zero, so a nominal 1 deg corner reads below 1 deg on
# every host (issue #10690).
ANGLE_FLOAT_EPS_DEG = 1e-3

# Two endpoints are one junction when they are closer than this on each axis
# (mm, strict).  It is also the margin of the junction pair search, which is
# only complete while it is no smaller than the tolerance the match uses.
_JUNCTION_TOL = 0.01

# Below this many segments a net-and-layer group compares every pair: building
# a spatial index for a handful of tracks costs more than the comparisons it
# saves (issue #12071).
_PAIR_SEARCH_MIN_SEGMENTS = 16


def _junction_candidates(segments: Sequence[Any]) -> Iterable[tuple[Any, Any]]:
    """Segment pairs of one group that can share an endpoint, in all-pairs order.

    Every pair ``AcidTrapCheck._find_junction`` would join is included, once,
    in the order an exhaustive ``(i, j)`` walk visits it; the rest are pairs
    whose endpoint extents are more than the junction tolerance apart, which
    no endpoint match can span (issue #12071).  A group with a non-finite
    coordinate keeps the exhaustive walk, so malformed input is compared the
    way it always was instead of being handed to the spatial index.
    """
    if len(segments) < _PAIR_SEARCH_MIN_SEGMENTS or not all(
        map(math.isfinite, chain.from_iterable(chain(seg.start, seg.end) for seg in segments))
    ):
        return combinations(segments, 2)
    return ((segments[i], segments[j]) for i, j in nearby_segment_pairs(segments, _JUNCTION_TOL))


def is_acute_corner_angle(angle: float) -> bool:
    """Whether *angle* (degrees) lies in the sharp-corner window.

    The one definition of the acid-trap angle window: nominally ``[1, 89)``
    degrees -- at least ``MIN_CORNER_ANGLE_DEG`` and below ``MIN_TRACE_ANGLE_DEG``
    less ``ANGLE_TOLERANCE_DEG`` -- with each edge carrying the guard
    :data:`ANGLE_FLOAT_EPS_DEG` (issue #10690), so the effective window is
    ``[0.999, 88.999)``.  :class:`AcidTrapCheck`, the ``sharp_trace_corner``
    rule and the router's :mod:`~kicad_tools.router.acute_foldback` gate all
    call it, so the manufacturing rule and the router cannot disagree at an
    edge.

    A computed corner angle is never exactly the drawn one.  The stored
    coordinates of a nominal corner are perturbed by the platform ``libm`` (a
    few 1e-13 deg: the same nominal 89 deg corner read 88.99999999999999 deg
    on macOS and 89.0 deg on Linux, issue #10677) and, far more, by KiCad's
    1 nm coordinate grid: a nominal 89 deg corner with 0.3 mm legs reads
    88.9999458724 deg once its endpoints are rounded to the nanometre, and a
    nominal 1 deg corner reads below 1 deg on every host (0.9999999999999002
    deg for 8 mm legs).  Within the guard an angle takes the verdict of its
    nominal edge: a nominal 1 deg corner is a corner, a nominal 89 deg corner
    is a rounded right angle.  Deliberately drawn corners move with it -- 0.9995
    deg is flagged and 88.9995 deg is clear -- while the 0.1 deg controls
    (88.9 deg flagged, 89.1 deg clear) keep their verdicts, the guard being a
    hundred times smaller than that step.
    """
    return (
        MIN_CORNER_ANGLE_DEG - ANGLE_FLOAT_EPS_DEG
        <= angle
        < MIN_TRACE_ANGLE_DEG - ANGLE_TOLERANCE_DEG - ANGLE_FLOAT_EPS_DEG
    )


class AcidTrapCheck:
    """Check for acute angles in traces (acid traps).

    Acute angles (< 90°) in PCB traces can trap etchant during
    manufacturing, causing:
    - Over-etching at the angle vertex
    - Thin copper that may break
    - Reliability issues over time

    Also known as "acid traps" because etchant pools in the acute angle.
    """

    category = MistakeCategory.MANUFACTURABILITY

    def check(self, pcb: PCB) -> list[Mistake]:
        """Check for acid traps in traces.

        Args:
            pcb: The PCB to analyze

        Returns:
            List of Mistake objects for acid trap angles
        """
        mistakes: list[Mistake] = []

        # Group segments by net and layer to find connected segments
        segments_by_net_layer: dict[tuple[int, str], list] = {}
        for seg in pcb.segments:
            key = (seg.net_number, seg.layer)
            if key not in segments_by_net_layer:
                segments_by_net_layer[key] = []
            segments_by_net_layer[key].append(seg)

        # Check angles at segment junctions
        for (net_num, layer), segments in segments_by_net_layer.items():
            # Find connected segment pairs (sharing an endpoint)
            for seg1, seg2 in _junction_candidates(segments):
                junction = self._find_junction(seg1, seg2)
                if junction is None:
                    continue

                angle = self._calculate_angle(seg1, seg2, junction)
                if angle is not None and is_acute_corner_angle(angle):
                    net = pcb.get_net(net_num)
                    net_name = net.name if net else f"Net {net_num}"

                    mistakes.append(
                        Mistake(
                            category=MistakeCategory.MANUFACTURABILITY,
                            severity="warning",
                            title="Acute angle in trace (acid trap)",
                            components=[net_name, layer],
                            location=junction,
                            explanation=(
                                f"Trace on {net_name} ({layer}) has a {angle:.1f}° angle. "
                                f"Angles less than 90° can trap etchant during PCB "
                                f"manufacturing, causing over-etching at the vertex. "
                                f"This can weaken the trace and cause reliability issues."
                            ),
                            fix_suggestion=(
                                "Reroute the trace to use 45° or 90° angles instead. "
                                "If the acute angle is unavoidable, add a teardrop "
                                "at the junction to eliminate the sharp corner."
                            ),
                            learn_more_url="docs/mistakes/acid-traps.md",
                            measurements={"angle_deg": round(angle, 1)},
                        )
                    )

        return mistakes

    def _find_junction(self, seg1, seg2) -> tuple[float, float] | None:
        """Find the junction point between two segments if they connect."""
        tolerance = _JUNCTION_TOL

        # Pick the CLOSEST endpoint pair within tolerance, not the first: a
        # near-zero-length segment makes start~start match before the true
        # shared point (end==start) and yields a fake angle (PR #8848 review).
        best: tuple[float, tuple[float, float]] | None = None
        for p1 in (seg1.start, seg1.end):
            for p2 in (seg2.start, seg2.end):
                dx, dy = abs(p1[0] - p2[0]), abs(p1[1] - p2[1])
                if dx < tolerance and dy < tolerance:
                    d = math.hypot(dx, dy)
                    if best is None or d < best[0]:
                        best = (d, p1)
        return best[1] if best else None

    def _calculate_angle(
        self,
        seg1,
        seg2,
        junction: tuple[float, float],
    ) -> float | None:
        """Calculate the angle between two segments at a junction.

        Returns angle in degrees, or None if calculation fails.
        """
        # Get the vectors from junction to the other endpoints
        tolerance = 0.01

        def other_end(seg, junction):
            if (
                abs(seg.start[0] - junction[0]) < tolerance
                and abs(seg.start[1] - junction[1]) < tolerance
            ):
                return seg.end
            return seg.start

        p1 = other_end(seg1, junction)
        p2 = other_end(seg2, junction)

        # Calculate vectors
        v1 = (p1[0] - junction[0], p1[1] - junction[1])
        v2 = (p2[0] - junction[0], p2[1] - junction[1])

        # Calculate magnitudes
        mag1 = math.sqrt(v1[0] ** 2 + v1[1] ** 2)
        mag2 = math.sqrt(v2[0] ** 2 + v2[1] ** 2)

        # Near-zero-length segments carry no direction (rounding artefacts).
        if mag1 < tolerance or mag2 < tolerance:
            return None

        # Calculate dot product and angle
        dot = v1[0] * v2[0] + v1[1] * v2[1]
        cos_angle = dot / (mag1 * mag2)

        # Clamp to valid range for acos
        cos_angle = max(-1, min(1, cos_angle))

        angle_rad = math.acos(cos_angle)
        return math.degrees(angle_rad)
