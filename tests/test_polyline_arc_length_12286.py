"""Arc length along a polyline, shared by the wire placer and its checks (#12286)."""

from __future__ import annotations

import math
import subprocess
import sys

import pytest

from kicad_tools.core.geometry import arc_length_of_nearest_point, cumulative_arc_lengths

BEND = [(0.0, 0.0), (10.0, 0.0), (10.0, 10.0)]


@pytest.mark.parametrize(
    ("points", "expected"),
    [
        ([], [0.0]),
        ([(3.0, 4.0)], [0.0]),
        ([(0.0, 0.0), (3.0, 4.0), (3.0, 10.0)], [0.0, 5.0, 11.0]),
        ([(0.0, 0.0), (3.0, 4.0), (3.0, 4.0), (3.0, 5.0)], [0.0, 5.0, 5.0, 6.0]),
    ],
    ids=["empty", "single", "bend", "duplicate-vertex"],
)
def test_cumulative_arc_lengths(points, expected):
    assert cumulative_arc_lengths(points) == expected


@pytest.mark.parametrize(
    ("points", "p", "expected"),
    [
        ([], (1.0, 1.0), 0.0),
        ([(3.0, 4.0)], (1.0, 1.0), 0.0),
        (BEND, (4.0, 1.0), 4.0),
        (BEND, (11.0, 6.0), 16.0),
        (BEND, (-5.0, 1.0), 0.0),
        (BEND, (10.0, 25.0), 20.0),
        # (8, 2) is 2 mm from both edges: arc 8 on the first, 12 on the second.
        (BEND, (8.0, 2.0), 8.0),
        ([(0.0, 0.0), (5.0, 0.0), (5.0, 0.0), (9.0, 0.0)], (7.0, 1.0), 7.0),
    ],
    ids=[
        "empty",
        "single",
        "first-edge",
        "second-edge",
        "clamped-to-start",
        "clamped-to-end",
        "tie-goes-to-first-edge",
        "duplicate-vertex",
    ],
)
def test_arc_length_of_nearest_point(points, p, expected):
    assert arc_length_of_nearest_point(points, cumulative_arc_lengths(points), p) == expected


def test_degenerate_edge_threshold():
    """Squared length 1e-18 is still a point; anything above it is projected on."""
    at = math.sqrt(1e-18)
    assert at * at <= 1e-18
    for length, expected in ((at, 0.0), (2e-9, 2e-9)):
        points = [(0.0, 0.0), (length, 0.0)]
        cum = cumulative_arc_lengths(points)
        assert arc_length_of_nearest_point(points, cum, (1.0, 0.0)) == pytest.approx(
            expected, abs=1e-15
        )


def test_ampacity_rule_does_not_import_the_placer():
    code = (
        "import sys, kicad_tools.validate.rules.path_ampacity\n"
        "assert 'kicad_tools.pcb.reinforce' not in sys.modules"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
