"""Issue #11973: the bounding-box rejection in ``seg_rect_intersect``.

The rejection is a pure speed-up of the lattice pad-mask build, so the
verdict must equal the plain four-side test everywhere -- above all at
boundary contact and within the 1e-12 graze tolerance.
"""

from __future__ import annotations

import random

import pytest

from kicad_tools.router.lattice.geometry import (
    Pt,
    Rect,
    pt_in_rect,
    seg_rect_intersect,
    seg_seg_dist,
    segs_intersect,
)

RECT: Rect = (10.0, 20.0, 11.0, 22.0)


def _four_side_test(a: Pt, b: Pt, rect: Rect) -> bool:
    """The predicate without the early rejection."""
    if pt_in_rect(a, rect) or pt_in_rect(b, rect):
        return True
    x0, y0, x1, y1 = rect
    corners = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
    return any(
        segs_intersect(a, b, c1, c2) or seg_seg_dist(a, b, c1, c2) < 1e-12
        for c1, c2 in zip(corners, corners[1:] + corners[:1], strict=True)
    )


@pytest.mark.parametrize(
    ("a", "b", "expected"),
    [
        # Boundary contact: along a side, ending on a side, through a corner.
        ((9.0, 20.0), (12.0, 20.0), True),
        ((11.0, 19.0), (11.0, 23.0), True),
        ((10.5, 19.0), (10.5, 20.0), True),
        ((11.0, 22.0), (12.0, 23.0), True),
        ((9.0, 21.0), (11.0, 19.0), True),
        # Grazing inside the tolerance, just outside each side.
        ((9.0, 20.0 - 1e-13), (12.0, 20.0 - 1e-13), True),
        ((9.0, 22.0 + 1e-13), (12.0, 22.0 + 1e-13), True),
        ((10.0 - 1e-13, 19.0), (10.0 - 1e-13, 23.0), True),
        ((11.0 + 1e-13, 19.0), (11.0 + 1e-13, 23.0), True),
        # Clear misses, barely and widely.
        ((9.0, 20.0 - 1e-6), (12.0, 20.0 - 1e-6), False),
        ((11.0 + 1e-6, 19.0), (11.0 + 1e-6, 23.0), False),
        ((0.0, 0.0), (1.0, 1.0), False),
        # Crosses with both endpoints outside.
        ((9.0, 21.0), (12.0, 21.0), True),
        # Bounding boxes overlap but the diagonal passes the corner.
        ((10.5, 19.0), (12.5, 21.0), False),
        # Degenerate point probes.
        ((10.0, 20.0), (10.0, 20.0), True),
        ((9.0, 21.0), (9.0, 21.0), False),
    ],
)
def test_contact_and_grazing_verdicts(a: Pt, b: Pt, expected: bool) -> None:
    for p, q in ((a, b), (b, a)):
        assert seg_rect_intersect(p, q, RECT) is expected
        assert _four_side_test(p, q, RECT) is expected


def test_matches_four_side_test_near_the_boundary() -> None:
    """Seeded sweep over points on, beside and far from the rectangle lines."""
    rng = random.Random(11973)
    x0, y0, x1, y1 = RECT
    offsets = (0.0, 1e-15, -1e-15, 1e-13, -1e-13, 1e-10, -1e-10, 1e-9, -1e-9, 2e-9, -2e-9)

    def coord(lo: float, hi: float) -> float:
        if rng.random() < 0.7:
            return rng.choice((lo, hi)) + rng.choice(offsets)
        return rng.uniform(lo - 2.0, hi + 2.0)

    for _ in range(20_000):
        a = (coord(x0, x1), coord(y0, y1))
        b = (coord(x0, x1), coord(y0, y1))
        assert seg_rect_intersect(a, b, RECT) is _four_side_test(a, b, RECT), (a, b)
