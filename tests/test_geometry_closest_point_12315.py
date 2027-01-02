"""Tests for the shared clamped segment projection (Issue #12315)."""

from __future__ import annotations

import pytest

from kicad_tools.core.geometry import closest_point_on_segment


@pytest.mark.parametrize(
    ("point", "segment", "expected"),
    [
        pytest.param((5, 3), (0, 0, 10, 0), (5, 0), id="interior"),
        pytest.param((-5, 0), (0, 0, 10, 0), (0, 0), id="clamped-to-start"),
        pytest.param((15, 0), (0, 0, 10, 0), (10, 0), id="clamped-to-end"),
        pytest.param((8, 9), (5, 5, 5, 5), (5, 5), id="zero-length"),
        pytest.param((0, 10), (0, 0, 10, 10), (5, 5), id="diagonal"),
    ],
)
def test_closest_point(point, segment, expected):
    assert closest_point_on_segment(*point, *segment) == pytest.approx(expected, abs=1e-6)


def test_short_segment_cutoff():
    """Below a squared length of 1e-10 the start point is returned unprojected."""
    assert closest_point_on_segment(1, 0, 0, 0, 0.9e-5, 0) == (0, 0)
    assert closest_point_on_segment(1, 0, 0, 0, 1.1e-5, 0) == (1.1e-5, 0)
