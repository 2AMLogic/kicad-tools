"""A staircase that opens at a replacement's last leg is compressed too (Issue #9424).

On board 05's unattended route the ``nFAULT`` B.Cu chain between two vias is
``diag, step, diag, step, diag, step, diag``.  The 45 degree line through the
first via runs 0.0137 mm from a ``DRIVER_SLEEP`` via and the one through the
step's end runs into ``EN_C``'s parallel diagonal, so the long monotone run is
refused and only its strict prefix is replaced (``step, diag``).  The scan
then resumed inside the tail and never looked at the leg just emitted, so
``diag, step, diag`` survived and ``kct check`` reported
``redundant_copper_staircase`` although its own one-bend shortcut is legal.
"""

from __future__ import annotations

import math

from shapely.geometry import LineString, Point

from kicad_tools.router.layers import Layer
from kicad_tools.router.optimizer import OptimizationConfig
from kicad_tools.router.optimizer.algorithms import compress_staircase
from kicad_tools.router.primitives import Segment

#: Board 05's chain with the first via at the origin (mm).
CHAIN = [
    (0.0, 0.0),
    (0.455, 0.455),
    (0.65, 0.455),
    (1.755, 1.56),
    (1.755, 1.82),
    (5.395, 5.46),
    (6.11, 5.46),
    (6.825, 6.175),
]
#: What the scan left before the seam was read: the strict prefix replaced,
#: the tail replaced on its own, the step in the middle kept.
WITHOUT_SEAM = [
    (0.0, 0.0, 0.195, 0.0),
    (0.195, 0.0, 1.755, 1.56),
    (1.755, 1.56, 1.755, 1.82),
    (1.755, 1.82, 6.11, 6.175),
    (6.11, 6.175, 6.825, 6.175),
]
WITH_SEAM = [
    (0.0, 0.0, 0.195, 0.0),
    (0.195, 0.0, 6.37, 6.175),
    (6.37, 6.175, 6.825, 6.175),
]
#: The ``DRIVER_SLEEP`` via beside the first via's 45 degree line.
FOREIGN_VIA = (0.455, 1.04)
FOREIGN_VIA_D = 0.6
#: ``EN_C``'s parallel diagonal on the other side of the corridor.
FOREIGN_DIAG = ((-1.625, -2.405), (5.395, 4.615))
WIDTH = 0.2
#: Longer than any leg of the chain (the tail's diagonal is 6.159 mm) and
#: shorter than the one-bend shortcut (8.732 mm): a cap here refuses the
#: shortcut and nothing the scan may otherwise keep or propose.
LONGEST_KEPT_LEG = 7.0


def _path(points=CHAIN) -> list[Segment]:
    return [
        Segment(
            x1=a[0],
            y1=a[1],
            x2=b[0],
            y2=b[1],
            width=WIDTH,
            layer=Layer.B_CU,
            net=10,
            net_name="nFAULT",
        )
        for a, b in zip(points, points[1:], strict=False)
    ]


def _shape(seg: Segment):
    return LineString([(seg.x1, seg.y1), (seg.x2, seg.y2)]).buffer(seg.width / 2, quad_segs=64)


def _clearance_model(clearance: float = 0.15, longest_leg: float | None = None):
    """A ``path_is_clear`` holding the route's 0.15 mm against the corridor."""

    def clear(seg: Segment) -> bool:
        if longest_leg is not None and math.hypot(seg.x2 - seg.x1, seg.y2 - seg.y1) > longest_leg:
            return False
        shape = _shape(seg)
        return (
            shape.distance(_via_shape()) >= clearance
            and shape.distance(LineString(FOREIGN_DIAG).buffer(WIDTH / 2, quad_segs=64))
            >= clearance
        )

    return clear


def _via_shape():
    return Point(*FOREIGN_VIA).buffer(FOREIGN_VIA_D / 2, quad_segs=64)


def _xyxz(segs: list[Segment]) -> list[tuple[float, float, float, float]]:
    return [(s.x1, s.y1, s.x2, s.y2) for s in segs]


def _close(a, b) -> bool:
    return len(a) == len(b) and all(
        math.isclose(p, q, abs_tol=1e-9)
        for leg_a, leg_b in zip(a, b, strict=False)
        for p, q in zip(leg_a, leg_b, strict=True)
    )


def test_seam_staircase_is_compressed_after_the_strict_fallback():
    out = compress_staircase(_path(), OptimizationConfig(), _clearance_model())

    # One horizontal escape, one diagonal, one horizontal arrival: 2 bends
    # where the chain had 4, the path ``kct check`` proposes.
    assert _close(_xyxz(out), WITH_SEAM)
    assert all(_clearance_model()(seg) for seg in out)
    # The diagonal clears the via by the 0.15 mm the route enforces.
    assert _shape(out[1]).distance(_via_shape()) > 0.15


def test_seam_staircase_stays_when_the_shortcut_is_not_clear():
    """The control: the same chain, the one-bend shortcut refused."""
    clear = _clearance_model(longest_leg=LONGEST_KEPT_LEG)
    out = compress_staircase(_path(), OptimizationConfig(), clear)
    assert _close(_xyxz(out), WITHOUT_SEAM)
    assert all(clear(seg) for seg in out)


def test_seam_replacement_passes_the_fabrication_gates():
    """The seam candidate is held to ``replacement_is_clear`` like any other."""
    calls: list[list[Segment]] = []

    def replacement_is_clear(original, candidate, kept):
        calls.append(list(original))
        # Decline every seam run: its first leg is the diagonal just emitted
        # from (0.195, 0); a run of the chain handed in starts elsewhere.
        return abs(original[0].x1 - 0.195) > 1e-6

    out = compress_staircase(
        _path(), OptimizationConfig(), _clearance_model(), (), replacement_is_clear
    )
    assert _close(_xyxz(out), WITHOUT_SEAM)
    # The run it was asked about opens at the emitted diagonal and spans the
    # step, so a growth-only gate sees the copper the rewrite removes.
    seam_calls = [c for c in calls if abs(c[0].x1 - 0.195) < 1e-6]
    assert seam_calls
    assert math.isclose(seam_calls[0][1].x1, 1.755) and math.isclose(seam_calls[0][1].y2, 1.82)
    assert math.isclose(seam_calls[0][-1].x2, 6.825)


def test_no_seam_scan_when_the_monotone_run_was_replaced():
    """After the longer run is replaced, a turn back is left to the scan."""
    pts = [
        (0.0, 0.0),
        (1.0, 1.0),
        (2.0, 1.0),
        (3.0, 2.0),
        (4.0, 2.0),
        (5.0, 3.0),
        (5.0, 2.0),
        (6.0, 2.0),
        (6.0, 1.0),
        (7.0, 1.0),
    ]
    out = compress_staircase(_path(pts), OptimizationConfig(), lambda seg: True)
    assert _close(
        _xyxz(out),
        [(0.0, 0.0, 3.0, 3.0), (3.0, 3.0, 5.0, 3.0), (5.0, 3.0, 7.0, 1.0)],
    )
