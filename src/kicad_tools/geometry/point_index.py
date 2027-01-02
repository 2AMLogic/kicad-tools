"""Spatial lookup for points with a fixed per-axis tolerance."""

from __future__ import annotations

import math
from collections.abc import Iterator
from fractions import Fraction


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

    def _cell_key(self, x: float, y: float) -> tuple[int, int] | None:
        if not (math.isfinite(x) and math.isfinite(y)):
            return None
        try:
            return math.floor(x / self._cell), math.floor(y / self._cell)
        except OverflowError:
            # Dividing a finite coordinate by a small cell can produce infinity.
            # Floor the exact ratios only in this exceptional case.
            cell = Fraction(self._cell)
            return Fraction(x) // cell, Fraction(y) // cell

    def add(self, x: float, y: float, item: int) -> None:
        if (key := self._cell_key(x, y)) is not None:
            self._grid.setdefault(key, []).append((x, y, item))

    def near(self, x: float, y: float) -> Iterator[int]:
        key = self._cell_key(x, y)
        if key is None:
            return
        cx, cy = key
        tol = self._tolerance
        for i in (cx - 1, cx, cx + 1):
            for j in (cy - 1, cy, cy + 1):
                for px, py, item in self._grid.get((i, j), ()):
                    if abs(px - x) <= tol and abs(py - y) <= tol:
                        yield item
