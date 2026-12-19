"""Coupled-trunk retention of the skew tuner's bumps (Issue #11635).

The Phase 5 target of Issue #7856: a tuned pair keeps at least 95% of the
coupled trunk it had untuned, as ``scripts/research/diffpair_bench.py``
measures it (``coupled_trunk_mm``, the coupled length of each half).  On 06rf
lattice seed 42 the ladder's 0.25-width loops close ``USB3_RX1`` but leave
94.1% of it: every loop's two legs stand the bumped half off its partner's
direction for ``2 * (crown + foot)`` of host, whatever the loop adds.

:tune_diff_pair_skew now re-runs the cascade at the other chamfer shapes
(``SKEW_BUMP_RETENTION_SHAPES``) when the ladder's tuned pair keeps less than
``COUPLED_TRUNK_RETENTION_MIN`` of the bumped half's trunk, and the shape
that reaches the target with the most trunk kept wins.  A shape that would
raise the pair's uncoupled figure never does (trunk is not traded for
uncoupled copper), and when no shape reaches the target the ladder's bumps
stand.

The fixture is ``USB3_RX1``'s real pre-tune copper from the 06rf lattice
route (``tests/test_diffpair_tuner_capacity_7864.py``).
"""

from __future__ import annotations

import math
from unittest.mock import patch

import pytest

from kicad_tools.router import diffpair_length_tuning as tuning
from kicad_tools.router.diffpair import (
    DifferentialPair,
    DifferentialPairType,
    DifferentialSignal,
)
from kicad_tools.router.diffpair_bump_gates import MAX_EXCURSION_GAPS, MIN_JOG_WIDTHS
from kicad_tools.router.diffpair_detection import DetectedPair, DetectionSource
from kicad_tools.router.diffpair_length_tuning import (
    COUPLED_TRUNK_RETENTION_MIN,
    SKEW_BUMP_CHAMFER_LADDER,
    SKEW_BUMP_CHAMFER_WIDTHS,
    SKEW_BUMP_FOOT_CHAMFER_MM,
    SKEW_BUMP_RETENTION_SHAPES,
    _coupled_trunk_mm,
    _trunk_retention,
    tune_diff_pair_skew,
)
from kicad_tools.router.layers import Layer
from kicad_tools.router.primitives import Route, Segment
from kicad_tools.router.skew_ledger import build_skew_ledger
from kicad_tools.validate.rules.clearance import CopperElement
from kicad_tools.validate.rules.diffpair_routing_continuity import DiffPairRoutingContinuityRule
from tests import test_diffpair_tuner_capacity_7864 as rx1
from tests.test_chamfered_bumps_7546 import _write

W = rx1.W
GAP = rx1.GAP


def _no_retention():
    """The tuner as it was before Issue #11635: the ladder's bumps stand."""
    return patch.object(tuning, "SKEW_BUMP_RETENTION_SHAPES", ())


def _tune(**kwargs):
    routes = rx1._routes()
    p, n, result = tune_diff_pair_skew(
        rx1._pair(),
        routes,
        tolerance_mm=rx1.TOLERANCE,
        intra_pair_clearance_mm=GAP,
        ledger=build_skew_ledger(routes[rx1.P_ID], routes[rx1.N_ID]),
        extra_clearance_ok=rx1._usb3_class_gate(routes),
        **kwargs,
    )
    return routes, p, n, result


def _retention(pair: DetectedPair, routes: dict[int, Route], p: Route, n: Route) -> float:
    return _trunk_retention((p, n, None), pair, routes)


def _turn_deg(a: Segment, b: Segment) -> float:
    ax, ay = a.x2 - a.x1, a.y2 - a.y1
    bx, by = b.x2 - b.x1, b.y2 - b.y1
    cos = (ax * bx + ay * by) / (math.hypot(ax, ay) * math.hypot(bx, by))
    return math.degrees(math.acos(max(-1.0, min(1.0, cos))))


def _point_to_segment(x: float, y: float, s: Segment) -> float:
    dx, dy = s.x2 - s.x1, s.y2 - s.y1
    t = max(0.0, min(1.0, ((x - s.x1) * dx + (y - s.y1) * dy) / (dx * dx + dy * dy)))
    return math.hypot(x - (s.x1 + t * dx), y - (s.y1 + t * dy))


def _off_route(x: float, y: float, route: Route) -> float:
    """Distance from ``(x, y)`` to ``route``'s polyline."""
    return min(_point_to_segment(x, y, s) for s in route.segments)


def _parallel(a: Segment, b: Segment) -> bool:
    cross = (a.x2 - a.x1) * (b.y2 - b.y1) - (a.y2 - a.y1) * (b.x2 - b.x1)
    return abs(cross) < 1e-6 * math.hypot(a.x2 - a.x1, a.y2 - a.y1) * math.hypot(
        b.x2 - b.x1, b.y2 - b.y1
    )


# ---------------------------------------------------------------------------
# The fixture: USB3_RX1 on 06rf
# ---------------------------------------------------------------------------


def test_fixture_bumps_cost_the_ladder_a_twentieth_of_the_trunk() -> None:
    routes, p, n, result = _tune()
    assert result.success, result.message
    assert _retention(rx1._pair(), routes, p, n) >= COUPLED_TRUNK_RETENTION_MIN
    with _no_retention():
        before_routes, before_p, before_n, before = _tune()
    assert before.success
    assert _retention(rx1._pair(), before_routes, before_p, before_n) < (
        COUPLED_TRUNK_RETENTION_MIN
    )
    assert _coupled_trunk_mm(p, n) > _coupled_trunk_mm(before_p, before_n)


def test_pair_is_closed_and_only_the_shorter_half_is_rebuilt() -> None:
    routes, p, n, result = _tune()
    assert result.reason == "tuned"
    assert result.skew_after_mm <= rx1.TOLERANCE
    assert n is routes[rx1.N_ID] and n.segments is routes[rx1.N_ID].segments
    assert p is not routes[rx1.P_ID]


def test_preserving_skew_bumps_keeps_the_ladder_geometry() -> None:
    with _no_retention():
        _, ladder_p, ladder_n, ladder_result = _tune()

    with patch.object(tuning, "_keep_coupled_trunk") as retention:
        _, p, n, result = _tune(retain_coupled_trunk=False)

    retention.assert_not_called()
    assert result.success and result == ladder_result
    assert p.segments == ladder_p.segments
    assert n.segments == ladder_n.segments


def test_bumps_are_gated_chamfered_plain_copper() -> None:
    """Every gate the ladder's bumps pass, the retention shape's pass too."""
    routes, p, _n, result = _tune()
    assert result.success
    assert all(s.tuning_pattern is None for s in p.segments)  # plain copper (Q32)
    original = routes[rx1.P_ID]
    kept = {id(s) for s in original.segments}
    new = [s for s in p.segments if id(s) not in kept]
    raised = [
        s
        for s in new
        if any(_off_route(x, y, original) > 1e-6 for x, y in ((s.x1, s.y1), (s.x2, s.y2)))
    ]
    assert raised
    # Excursion: within 2x the gap of the untuned route.
    assert (
        max(_off_route(x, y, original) for s in raised for x, y in ((s.x1, s.y1), (s.x2, s.y2)))
        <= MAX_EXCURSION_GAPS * GAP + 1e-6
    )
    # Jog: every raised run parallel to the host it left is at least three widths long.
    for s in raised:
        host = min(
            original.segments,
            key=lambda o: _point_to_segment((s.x1 + s.x2) / 2, (s.y1 + s.y2) / 2, o),
        )
        if _parallel(s, host):
            assert math.hypot(s.x2 - s.x1, s.y2 - s.y1) >= MIN_JOG_WIDTHS * W - 1e-6
    # Clearance: the USB3 class gate and the partner at the gap.
    assert rx1._usb3_class_gate(rx1._routes())(raised, rx1.P_ID)
    from kicad_tools.core.geometry import segment_clearance

    for s in raised:
        for o in routes[rx1.N_ID].segments:
            if o.layer == s.layer:
                assert (
                    segment_clearance(
                        s.x1, s.y1, s.x2, s.y2, s.width, o.x1, o.y1, o.x2, o.y2, o.width
                    )
                    + 1e-9
                    >= GAP
                )
    # Q32: the new copper turns 45 degrees or not at all, never 90.
    for a, b in zip(new, new[1:], strict=False):
        if (a.x2, a.y2) == (b.x1, b.y1):
            turn = _turn_deg(a, b)
            assert turn == pytest.approx(0.0, abs=1e-6) or turn == pytest.approx(45.0, abs=1e-3)


def test_uncoupled_figure_is_not_traded_for_trunk() -> None:
    _routes, p, n, result = _tune()
    assert result.success
    with _no_retention():
        ladder = _tune()
    assert tuning._pair_uncoupled_mm(p, n) <= tuning._pair_uncoupled_mm(ladder[1], ladder[2]) + 1e-6


# ---------------------------------------------------------------------------
# When the retention pass leaves the ladder alone
# ---------------------------------------------------------------------------


def _pair() -> DetectedPair:
    def sig(net_name: str, net_id: int, polarity: str) -> DifferentialSignal:
        return DifferentialSignal(
            net_name=net_name, net_id=net_id, base_name="D", polarity=polarity, notation="pn_suffix"
        )

    return DetectedPair(
        pair=DifferentialPair(
            name="D",
            positive=sig("D_P", 1, "P"),
            negative=sig("D_N", 2, "N"),
            pair_type=DifferentialPairType.USB3,
        ),
        source=DetectionSource.EXPLICIT,
    )


def _straight(net: int, name: str, y: float, x2: float, width: float = 0.2) -> Route:
    return Route(
        net=net,
        net_name=name,
        segments=[Segment(100.0, y, x2, y, width, Layer.F_CU, net, name)],
    )


def _segments(route: Route) -> list[tuple[float, float, float, float]]:
    return [
        (round(s.x1, 9), round(s.y1, 9), round(s.x2, 9), round(s.y2, 9)) for s in route.segments
    ]


def _tune_n_short(n_end: float, gap: float, **kw):
    """D_P a 30 mm run, D_N below it ending at ``n_end``."""
    routes = {
        1: _straight(1, "D_P", 100.0, 130.0),
        2: _straight(2, "D_N", 100.0 + 0.2 + gap, n_end),
    }
    p, n, result = tune_diff_pair_skew(_pair(), routes, intra_pair_clearance_mm=gap, **kw)
    return routes, p, n, result


def test_bumps_that_keep_the_trunk_are_left_as_the_ladder_tuned_them() -> None:
    """A small bump on a long host keeps well over 95%: same copper with or without the pass."""
    routes, p, n, result = _tune_n_short(129.88, 0.25, tolerance_mm=0.05)
    assert result.reason == "tuned"
    assert _retention(_pair(), routes, p, n) >= COUPLED_TRUNK_RETENTION_MIN
    with _no_retention():
        before = _tune_n_short(129.88, 0.25, tolerance_mm=0.05)
    assert _segments(n) == _segments(before[2])


def test_no_shape_reaching_the_target_leaves_the_ladder_bumps() -> None:
    """2 mm of skew on a 28 mm host: the best shape still keeps under 95%."""
    routes, p, n, result = _tune_n_short(128.0, 0.25, tolerance_mm=0.127)
    assert result.reason == "tuned"
    assert _retention(_pair(), routes, p, n) < COUPLED_TRUNK_RETENTION_MIN
    with _no_retention():
        before = _tune_n_short(128.0, 0.25, tolerance_mm=0.127)
    assert _segments(n) == _segments(before[2])
    diagonal = [s for s in n.segments if abs(s.x2 - s.x1) > 1e-9 and abs(s.y2 - s.y1) > 1e-9]
    assert all(abs(s.x2 - s.x1) == pytest.approx(0.11, abs=1e-6) for s in diagonal)


def test_failed_ladder_is_not_retried_for_retention(monkeypatch: pytest.MonkeyPatch) -> None:
    """At the 1x excursion cap no shape closes the pair; the cascade is as before."""
    from kicad_tools.router import diffpair_bump_gates as gates

    monkeypatch.setattr(gates, "MAX_EXCURSION_GAPS", 1.0)
    _routes, p, n, result = _tune()
    with _no_retention():
        before = _tune()
    assert result.reason == "post_insertion_drc_violation"
    assert _segments(p) == _segments(before[1])
    assert _segments(n) == _segments(before[2])


def test_retention_shapes_are_the_ladder_and_its_asymmetric_twins() -> None:
    assert {crown for crown, _foot in SKEW_BUMP_RETENTION_SHAPES} == set(SKEW_BUMP_CHAMFER_LADDER)
    for crown in SKEW_BUMP_CHAMFER_LADDER:
        assert (crown, SKEW_BUMP_FOOT_CHAMFER_MM) in SKEW_BUMP_RETENTION_SHAPES
        assert ((crown, None) in SKEW_BUMP_RETENTION_SHAPES) == (crown != SKEW_BUMP_CHAMFER_WIDTHS)
    costs = [
        crown * W + (crown * W if foot is None else foot)
        for crown, foot in SKEW_BUMP_RETENTION_SHAPES
    ]
    assert costs == sorted(costs)


# ---------------------------------------------------------------------------
# Either half, and the ruler
# ---------------------------------------------------------------------------


def test_a_rebuilt_negative_half_keeps_its_trunk_too() -> None:
    """N the shorter half: the pass measures the half it rebuilt, P or N."""
    routes, p, n, result = _tune_n_short(128.5, 0.15, tolerance_mm=0.127)
    assert result.reason == "tuned"
    assert p is routes[1]
    assert _retention(_pair(), routes, p, n) >= COUPLED_TRUNK_RETENTION_MIN
    with _no_retention():
        before = _tune_n_short(128.5, 0.15, tolerance_mm=0.127)
    assert _retention(_pair(), before[0], before[1], before[2]) < COUPLED_TRUNK_RETENTION_MIN
    assert _coupled_trunk_mm(n, p) > _coupled_trunk_mm(before[2], before[1])


def test_in_tuner_ruler_is_the_bench_ruler(tmp_path) -> None:
    """``_coupled_trunk_mm`` reads what ``measure_pairs`` reads on the written board."""
    from kicad_tools.schema.pcb import PCB

    _routes, p, n, _result = _tune_n_short(128.0, 0.25, tolerance_mm=0.127)
    pcb = PCB.load(str(_write(tmp_path, "trunk_ruler", [p, n])))
    ids = {net.name: net.number for net in pcb.nets.values() if net.name}
    segs: dict[int, list[CopperElement]] = {}
    for s in pcb.segments:
        if s.net_number:
            segs.setdefault(s.net_number, []).append(CopperElement.from_segment(s))
    rule = DiffPairRoutingContinuityRule(engaged_pairs=set())
    p_id, n_id = ids["D_P"], ids["D_N"]
    assert _coupled_trunk_mm(p, n) == pytest.approx(rule._coupled_length(segs[p_id], segs[n_id]))
    assert _coupled_trunk_mm(n, p) == pytest.approx(rule._coupled_length(segs[n_id], segs[p_id]))


def test_trunk_retention_is_none_for_an_untouched_pair() -> None:
    routes = rx1._routes()
    untuned = (routes[rx1.P_ID], routes[rx1.N_ID], None)
    assert _trunk_retention(untuned, rx1._pair(), routes) is None
