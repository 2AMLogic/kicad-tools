"""Regression tests for the schematic point index."""

import pytest

from kicad_tools.geometry.point_index import PointIndex


@pytest.mark.parametrize("tolerance", [0.01, 0.001])
def test_extreme_finite_points_remain_searchable(tolerance: float) -> None:
    # Dividing either extreme coordinate by the cell size overflows a float.
    index = PointIndex(tolerance)
    index.add(1e308, 0.0, 1)
    index.add(0.0, -1e308, 2)

    assert list(index.near(1e308, 0.0)) == [1]
    assert list(index.near(1e308, 2 * tolerance)) == []
    assert list(index.near(-tolerance, -1e308)) == [2]
