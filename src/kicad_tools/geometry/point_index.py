"""Spatial lookup for points with a fixed per-axis tolerance."""

from __future__ import annotations

import math
from collections.abc import Iterator


class PointIndex:
    """Hash grid mapping points to integer IDs within an inclusive tolerance box.

    Cells are four times the tolerance, so a match always lies in the same
    or an adjacent cell, with room for rounding in the cell calculation.
    Recheck both coordinates exactly. Non-finite points can never match.
    """

    def __init__(self, tolerance: float) -> None:
        self._tolerance = tolerance
        self._cell = 4 * tolerance
        self._grid: dict[tuple[int, int], list[tuple[float, float, int]]] = {}

    def add(self, x: float, y: float, item: int) -> None:
        if math.isfinite(x) and math.isfinite(y):
            key = (math.floor(x / self._cell), math.floor(y / self._cell))
            self._grid.setdefault(key, []).append((x, y, item))

    def near(self, x: float, y: float) -> Iterator[int]:
        if not (math.isfinite(x) and math.isfinite(y)):
            return
        cx, cy = math.floor(x / self._cell), math.floor(y / self._cell)
        tol = self._tolerance
        for i in (cx - 1, cx, cx + 1):
            for j in (cy - 1, cy, cy + 1):
                for px, py, item in self._grid.get((i, j), ()):
                    if abs(px - x) <= tol and abs(py - y) <= tol:
                        yield item
