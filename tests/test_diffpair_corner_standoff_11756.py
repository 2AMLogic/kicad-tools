"""Corner standoff of the coupled-trunk retention pass (Issue #11756).

The retention pass (Issue #11635) re-runs the gated cascade at tighter
chamfer shapes and swaps in the shape that keeps the most coupled trunk.  A
tighter chamfer turns closer to the pad the half leaves, and a corner inside
a pad's mask opening exposes copper beside the owner: on board 06 the
retention bump moved ``USB3_TX2+``'s first turn ahead of its surveyed
``J1/B2`` trunk junction, and the strict JLCPCB DRC reported
``mask_to_copper``.

:func:`_corner_standoff` measures, for each half the cascade rebuilt, the
nearest distance for each route end (a pad exit or a via) to a corner the
cascade added, and :func:`_keep_coupled_trunk` takes no shape that reduces
any of the ladder's distances.  The pass tests script the cascades, so
every other bar (trunk kept, uncoupled figure) is held equal and the standoff
bar is the only thing that decides.

Two fixtures are real copper: ``USB3_RX1``'s pre-tune route from the 06rf
lattice (``tests/test_diffpair_tuner_capacity_7864.py``), where the pass must
still fire, and board 06's ``USB3_TX2+`` escape at ``J1/B2`` before and after
the ladder's bumps and the retention shape that regressed the board.
"""

from __future__ import annotations

import math
from pathlib import Path
from unittest.mock import patch

import pytest

from kicad_tools.router import diffpair_length_tuning as tuning
from kicad_tools.router.diffpair import (
    DifferentialPair,
    DifferentialPairType,
    DifferentialSignal,
)
from kicad_tools.router.diffpair_detection import DetectedPair, DetectionSource
from kicad_tools.router.diffpair_length_tuning import (
    COUPLED_TRUNK_RETENTION_MIN,
    _corner_standoff,
    _keep_coupled_trunk,
    _trunk_retention,
)
from kicad_tools.router.layers import Layer
from kicad_tools.router.primitives import Route, Segment, Via
from tests import test_diffpair_tuner_capacity_7864 as rx1
from tests.test_diffpair_trunk_retention_11635 import _no_retention, _retention, _tune

W = 0.275
F, B = Layer.F_CU, Layer.B_CU
P_ID, N_ID = 21, 22

#: A horizontal 12 mm host whose pad exit sits at the origin.
HOST = [(0.0, 0.0), (12.0, 0.0)]


def _pair() -> DetectedPair:
    def sig(name: str, net_id: int, pol: str) -> DifferentialSignal:
        return DifferentialSignal(
            net_name=name, net_id=net_id, base_name="PAIR", polarity=pol, notation="explicit"
        )

    return DetectedPair(
        pair=DifferentialPair(
            name="PAIR",
            positive=sig("PAIR+", P_ID, "P"),
            negative=sig("PAIR-", N_ID, "N"),
            pair_type=DifferentialPairType.USB3,
        ),
        source=DetectionSource.EXPLICIT,
    )


def _path(start: tuple[float, float], steps) -> list[tuple[float, float]]:
    """The polyline from ``start`` through ``(dx, dy)`` steps."""
    points = [start]
    for dx, dy in steps:
        points.append((points[-1][0] + dx, points[-1][1] + dy))
    return points


def _route(net: int, name: str, runs, vias=()) -> Route:
    """A route of single-layer ``runs``: ``(layer, points)`` in copper order."""
    segments = [
        Segment(x1, y1, x2, y2, W, layer, net=net, net_name=name)
        for layer, points in runs
        for (x1, y1), (x2, y2) in zip(points, points[1:], strict=False)
    ]
    return Route(
        net=net,
        net_name=name,
        segments=segments,
        vias=[Via(x, y, 0.3, 0.6, (F, B), net=net, net_name=name) for x, y in vias],
    )


def _p(runs, vias=()) -> Route:
    return _route(P_ID, "PAIR+", runs, vias)


def _n(runs=None, vias=()) -> Route:
    return _route(N_ID, "PAIR-", runs or [[F, [(0.0, 1.0), (12.0, 1.0)]]], vias)


def _bumped(lead: float, span: float = 1.6) -> list[tuple[float, float]]:
    """``HOST`` with one loop whose first turn is ``lead`` from the pad exit.

    By default the loop is 1.6 mm along the host: two 0.4 mm feet
    and a 0.8 mm top, 0.4 mm off the host line.
    """
    foot = span / 4
    return _path(
        HOST[0],
        [(lead, 0.0), (foot, foot), (2 * foot, 0.0), (foot, -foot), (12.0 - span - lead, 0.0)],
    )


def _outcome(tuned: Route, partner: Route) -> tuple[Route, Route, tuning.DiffPairTuneResult]:
    return (tuned, partner, tuning.DiffPairTuneResult(success=True, reason="tuned"))


def _standoff(outcome, routes: dict[int, Route]) -> float:
    return min(_corner_standoff(outcome, _pair(), routes).values(), default=math.inf)


# ---------------------------------------------------------------------------
# The measure: cascade-added corners against route ends
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("lead", [0.6, 1.0, 3.2, 5.1])
def test_standoff_is_the_first_turn_s_distance_from_the_pad_exit(lead: float) -> None:
    routes = {P_ID: _p([[F, HOST]]), N_ID: _n()}
    tuned = _p([[F, _bumped(lead)]])
    assert _standoff(_outcome(tuned, routes[N_ID]), routes) == pytest.approx(lead)


def test_a_tighter_turn_nearer_the_pad_is_the_smaller_figure() -> None:
    routes = {P_ID: _p([[F, HOST]]), N_ID: _n()}
    wide = _standoff(_outcome(_p([[F, _bumped(1.0)]]), routes[N_ID]), routes)
    tight = _standoff(_outcome(_p([[F, _bumped(0.6)]]), routes[N_ID]), routes)
    assert tight < wide


def test_a_collinear_lead_split_is_not_a_corner() -> None:
    routes = {P_ID: _p([[F, HOST]]), N_ID: _n()}
    split = [(0.0, 0.0), (0.6, 0.0)] + _bumped(3.2)[1:]
    tuned = _p([[F, split]])
    assert _standoff(_outcome(tuned, routes[N_ID]), routes) == pytest.approx(3.2)


def test_a_corner_the_untuned_route_already_had_is_not_counted() -> None:
    # The untuned escape turns 0.3 mm from its pad exit; that turn is not
    # the cascade's, and it is not a route end either.
    routes = {
        P_ID: _p([[F, [(0.0, 0.0), (0.3, 0.0), (0.3, 6.0)]]]),
        N_ID: _n(),
    }
    tuned = _p(
        [
            [
                F,
                _path(
                    (0.0, 0.0),
                    [(0.3, 0.0), (0.0, 2.0), (0.4, 0.4), (0.0, 0.8), (-0.4, 0.4), (0.0, 2.4)],
                ),
            ]
        ]
    )
    outcome = _outcome(tuned, routes[N_ID])
    assert _standoff(outcome, routes) == pytest.approx(math.hypot(0.3, 2.0))


def test_a_via_is_a_route_end() -> None:
    routes = {
        P_ID: _p([(F, [(0.0, 0.0), (10.0, 0.0)]), (B, [(10.0, 0.0), (10.0, 6.0)])], [(10.0, 0.0)]),
        N_ID: _n(),
    }
    tuned = _p(
        [
            (F, [(0.0, 0.0), (10.0, 0.0)]),
            (B, _path((10.0, 0.0), [(0.0, 0.8), (0.4, 0.4), (0.0, 0.8), (-0.4, 0.4), (0.0, 3.6)])),
        ],
        [(10.0, 0.0)],
    )
    assert _standoff(_outcome(tuned, routes[N_ID]), routes) == pytest.approx(0.8)


def test_the_far_route_end_counts_too() -> None:
    routes = {P_ID: _p([[F, HOST]]), N_ID: _n()}
    centred = _standoff(_outcome(_p([[F, _bumped(5.2)]]), routes[N_ID]), routes)
    # Farther from the pad exit, nearer the far end.
    shifted = _standoff(_outcome(_p([[F, _bumped(6.0)]]), routes[N_ID]), routes)
    assert centred == pytest.approx(5.2)
    assert shifted == pytest.approx(4.4)


def test_stored_direction_does_not_matter() -> None:
    routes = {P_ID: _p([[F, HOST]]), N_ID: _n()}
    tuned = _p([[F, _bumped(3.2)]])
    flipped = Route(
        net=P_ID,
        net_name="PAIR+",
        segments=[
            Segment(s.x2, s.y2, s.x1, s.y1, W, s.layer, net=P_ID, net_name="PAIR+")
            for s in reversed(tuned.segments)
        ],
    )
    assert _standoff(_outcome(flipped, routes[N_ID]), routes) == pytest.approx(3.2)


def test_a_half_that_gained_no_corner_is_infinite() -> None:
    routes = {P_ID: _p([[F, HOST]]), N_ID: _n()}
    split = _p([[F, [(0.0, 0.0), (5.0, 0.0), (12.0, 0.0)]]])  # a cut, not a turn
    assert _standoff(_outcome(split, routes[N_ID]), routes) == math.inf
    assert _standoff(_outcome(routes[P_ID], routes[N_ID]), routes) == math.inf


def test_both_rebuilt_halves_are_measured() -> None:
    routes = {P_ID: _p([[F, HOST]]), N_ID: _n()}
    n_tuned = _n(
        [[F, _path((0.0, 1.0), [(0.5, 0.0), (0.4, -0.4), (0.8, 0.0), (0.4, 0.4), (10.3, 0.0)])]]
    )
    assert _standoff(_outcome(_p([[F, _bumped(2.0)]]), n_tuned), routes) == pytest.approx(0.5)
    assert _standoff(_outcome(_p([[F, _bumped(2.0)]]), routes[N_ID]), routes) == pytest.approx(2.0)


# ---------------------------------------------------------------------------
# The bar in the retention pass
# ---------------------------------------------------------------------------


def _run_pass(
    routes: dict[int, Route],
    reference: tuple[Route, Route, tuning.DiffPairTuneResult],
    candidates: list[tuple[tuple[float, float | None], tuple, float]],
) -> tuple[Route, Route, tuning.DiffPairTuneResult]:
    """:func:`_keep_coupled_trunk` over scripted cascades.

    ``candidates`` are ``(shape, outcome, trunk kept)`` in the order the pass
    tries them.  The ladder's outcome kept 90% of the trunk (under the 95%
    target) and every outcome's uncoupled figure is equal, so trunk kept and
    the standoff are the only bars that decide.
    """
    kept = {id(reference[0]): 0.90}
    outcomes = {}
    for shape, outcome, trunk in candidates:
        outcomes[shape] = outcome
        kept[id(outcome[0])] = trunk

    def once(*, plain_chamfer_widths: float, plain_foot_chamfer_mm: float | None, **_) -> tuple:
        return outcomes[(plain_chamfer_widths, plain_foot_chamfer_mm)]

    with (
        patch.object(tuning, "SKEW_BUMP_RETENTION_SHAPES", tuple(outcomes)),
        patch.object(
            tuning, "_trunk_retention", lambda outcome, pair, routes_by_net: kept[id(outcome[0])]
        ),
        patch.object(tuning, "_pair_uncoupled_mm", lambda a, b: 0.0),
    ):
        return _keep_coupled_trunk(reference, once, _pair(), routes, set())


_NEAR, _FAR = (0.15, 0.02), (0.25, 0.02)


def test_a_shape_turning_nearer_the_pad_exit_than_the_ladder_is_not_taken() -> None:
    routes = {P_ID: _p([[F, HOST]]), N_ID: _n()}
    reference = _outcome(_p([[F, _bumped(1.0, span=4.0)]]), routes[N_ID])
    near = _outcome(_p([[F, _bumped(0.6)]]), routes[N_ID])
    # The nearer shape keeps the most trunk; the farther one is taken instead.
    best = _run_pass(
        routes,
        reference,
        [(_NEAR, near, 0.99), (_FAR, _outcome(_p([[F, _bumped(2.0)]]), routes[N_ID]), 0.97)],
    )
    assert best[0] is not near[0] and best[0] is not reference[0]
    assert _standoff(best, routes) == pytest.approx(2.0)
    # Alone, the nearer shape leaves the ladder's bumps standing.
    assert _run_pass(routes, reference, [(_NEAR, near, 0.99)]) is reference


@pytest.mark.parametrize("lead", [1.0, 2.0])
def test_a_shape_turning_no_nearer_than_the_ladder_is_taken(lead: float) -> None:
    routes = {P_ID: _p([[F, HOST]]), N_ID: _n()}
    reference = _outcome(_p([[F, _bumped(1.0, span=4.0)]]), routes[N_ID])
    candidate = _outcome(_p([[F, _bumped(lead)]]), routes[N_ID])
    best = _run_pass(routes, reference, [(_NEAR, candidate, 0.97)])
    assert best[0] is candidate[0]


def test_the_standoff_bar_is_the_ladder_s_own_bumps() -> None:
    """Nothing is too near a pad exit by itself: only nearer than the ladder."""
    routes = {P_ID: _p([[F, HOST]]), N_ID: _n()}
    # The ladder's first turn is 0.4 mm from the pad exit; a shape equally
    # near, with more trunk, is taken.
    reference = _outcome(_p([[F, _bumped(0.4)]]), routes[N_ID])
    candidate = _outcome(_p([[F, _bumped(0.4)]]), routes[N_ID])
    best = _run_pass(routes, reference, [(_NEAR, candidate, 0.97)])
    assert _standoff(best, routes) == pytest.approx(0.4)
    assert best[0] is candidate[0]


def test_the_bar_is_the_ladder_s_figure_not_the_shape_already_taken() -> None:
    routes = {P_ID: _p([[F, HOST]]), N_ID: _n()}
    reference = _outcome(_p([[F, _bumped(1.0, span=4.0)]]), routes[N_ID])
    taken = _outcome(_p([[F, _bumped(3.0)]]), routes[N_ID])
    later = _outcome(_p([[F, _bumped(2.0)]]), routes[N_ID])
    # The later shape keeps less trunk than the one taken, so it loses on trunk.
    best = _run_pass(routes, reference, [(_NEAR, taken, 0.98), (_FAR, later, 0.97)])
    assert best[0] is taken[0]
    # With more trunk it wins: 2.0 mm is still no nearer than the ladder's 1.0 mm.
    best = _run_pass(routes, reference, [(_NEAR, taken, 0.97), (_FAR, later, 0.98)])
    assert best[0] is later[0]


def test_far_pad_regression_cannot_be_hidden_by_near_pad_improvement() -> None:
    routes = {P_ID: _p([[F, HOST]]), N_ID: _n()}
    reference = _outcome(_p([[F, _bumped(0.4)]]), routes[N_ID])
    candidate = _outcome(_p([[F, _bumped(9.8)]]), routes[N_ID])
    before = _corner_standoff(reference, _pair(), routes)
    after = _corner_standoff(candidate, _pair(), routes)
    far_pad = (P_ID, *tuning._vertex(*HOST[1]), F)
    assert before[far_pad] == pytest.approx(10.0)
    assert after[far_pad] == pytest.approx(0.6)
    assert min(after.values()) > min(before.values())
    assert _run_pass(routes, reference, [(_NEAR, candidate, 0.99)]) is reference


def test_via_regression_cannot_be_hidden_by_another_end() -> None:
    # A via terminates the F.Cu host and starts the B.Cu run.
    back = (B, [(12.0, 0.0), (12.0, 5.0)])
    routes = {P_ID: _p([(F, HOST), back], [(12.0, 0.0)]), N_ID: _n()}
    reference = _outcome(_p([(F, _bumped(0.4)), back], [(12.0, 0.0)]), routes[N_ID])
    candidate = _outcome(_p([(F, _bumped(9.8)), back], [(12.0, 0.0)]), routes[N_ID])
    before = _corner_standoff(reference, _pair(), routes)
    after = _corner_standoff(candidate, _pair(), routes)
    for layer in (F, B):
        via = (P_ID, *tuning._vertex(12.0, 0.0), layer)
        assert before[via] == pytest.approx(10.0)
        assert after[via] == pytest.approx(0.6)
    assert _run_pass(routes, reference, [(_NEAR, candidate, 0.99)]) is reference


def test_one_half_cannot_hide_the_other_halfs_regression() -> None:
    routes = {P_ID: _p([(F, HOST)]), N_ID: _n()}

    def negative_bump(lead):
        return _n([(F, [(x, y + 1.0) for x, y in _bumped(lead)])])

    reference = _outcome(_p([(F, _bumped(0.4, span=4.0))]), negative_bump(1.0))
    candidate = _outcome(_p([(F, _bumped(0.6))]), negative_bump(0.8))
    before = _corner_standoff(reference, _pair(), routes)
    after = _corner_standoff(candidate, _pair(), routes)
    assert min(after.values()) > min(before.values())
    assert _run_pass(routes, reference, [(_NEAR, candidate, 0.99)]) is reference


@pytest.mark.parametrize("other_layer", [False, True])
def test_new_turn_at_an_existing_vertex_is_counted(other_layer: bool) -> None:
    if other_layer:
        runs = [(F, HOST), (B, [(0.6, -1.0), (0.6, 0.0), (1.6, 0.0)])]
    else:
        runs = [(F, [(0.0, 0.0), (0.6, 0.0), (12.0, 0.0)])]
    routes = {P_ID: _p(runs), N_ID: _n()}

    def bumped(lead):
        return _outcome(_p([(F, _bumped(lead)), *runs[1:]]), routes[N_ID])

    reference, candidate = bumped(1.0), bumped(0.6)
    near_pad = (P_ID, *tuning._vertex(*HOST[0]), F)
    assert _corner_standoff(candidate, _pair(), routes)[near_pad] == pytest.approx(0.6)
    assert _run_pass(routes, reference, [(_NEAR, candidate, 0.99)]) is reference


def test_closed_half_has_no_standoff_constraint() -> None:
    p = _p([(F, [(0.0, 0.0), (28.5, 0.0), (28.5, 2.0), (0.0, 2.0), (0.0, 0.0)])])
    n = _n([(F, [(0.0, -0.35), (62.2, -0.35)])])
    for segment in p.segments + n.segments:
        segment.width = 0.2
    routes = {P_ID: p, N_ID: n}
    with patch.object(tuning, "_corner_standoff", wraps=_corner_standoff) as measure:
        tuned_p, tuned_n, result = tuning.tune_diff_pair_skew(
            _pair(),
            routes,
            tolerance_mm=0.127,
            intra_pair_clearance_mm=0.15,
            fixed_segment_ids={id(segment) for segment in p.segments[1:]},
        )
    assert result.success, result.message
    assert measure.call_count >= 1
    assert tuned_p is not p and tuned_n is n
    standoff = _corner_standoff((tuned_p, tuned_n, result), _pair(), routes)
    assert not any(key[0] == P_ID for key in standoff)


# ---------------------------------------------------------------------------
# Real copper: the pass still fires on 06rf USB3_RX1
# ---------------------------------------------------------------------------


def test_rx1_retention_shape_turns_no_nearer_than_the_ladder() -> None:
    routes, p, n, result = _tune()
    assert result.success, result.message
    with _no_retention():
        _ladder_routes, ladder_p, ladder_n, ladder = _tune()
    pair = rx1._pair()
    kept = _retention(pair, routes, p, n)
    assert kept >= COUPLED_TRUNK_RETENTION_MIN
    # The retention pass fired: its result is not the ladder's.
    assert _trunk_retention((p, n, result), pair, routes) > _trunk_retention(
        (ladder_p, ladder_n, ladder), pair, routes
    )
    reference = _corner_standoff((ladder_p, ladder_n, ladder), pair, routes)
    assert any(math.isfinite(distance) for distance in reference.values())
    candidate = _corner_standoff((p, n, result), pair, routes)
    assert all(candidate[key] >= distance - 1e-9 for key, distance in reference.items())


def test_rx1_time_budget_retains_trunk_without_regressing_any_end() -> None:
    """The 06rf checker-driven tuner needs an alternative first placement."""
    from kicad_tools.router.kicad_length import KicadLengthModel
    from kicad_tools.router.pair_skew_target import resolve_pair_skew_target, skew_stackup
    from kicad_tools.router.rules import net_class_map_from_path
    from kicad_tools.router.skew_ledger import build_skew_ledger
    from kicad_tools.schema.pcb import PCB

    board = (
        Path(__file__).resolve().parents[1]
        / "boards/06-diffpair-test/regression-fixture/diffpair_test.kicad_pcb"
    )
    classes = net_class_map_from_path(board.parent / "net_class_map.json", pcb_path=board)
    target = resolve_pair_skew_target(classes, "USB3_RX1+", "USB3_RX1-", skew_stackup(board, 4))
    model = KicadLengthModel.from_pcb(PCB.load(str(board)))
    routes = rx1._routes()
    # The captured copper predates the PCB's translation to its local origin.
    # Align it with the committed pads for the checker length measurement.
    for route in routes.values():
        for segment in route.segments:
            segment.x1 -= 98.5
            segment.x2 -= 98.5
            segment.y1 -= 47.5
            segment.y2 -= 47.5
        for via in route.vias:
            via.x -= 98.5
            via.y -= 47.5

    pair = rx1._pair()
    kwargs = {
        "tolerance_mm": target.tolerance_mm,
        "skew_target": target,
        "route_parts": model.route_length_parts,
        "route_length": model.route_length,
        "intra_pair_clearance_mm": rx1.GAP,
        "ledger": build_skew_ledger(routes[rx1.P_ID], routes[rx1.N_ID]),
        "extra_clearance_ok": rx1._usb3_class_gate(routes),
    }
    with _no_retention():
        reference = tuning.tune_diff_pair_skew(pair, routes, **kwargs)
    candidate = tuning.tune_diff_pair_skew(pair, routes, **kwargs)
    assert reference[2].success and candidate[2].success
    assert candidate[2].skew_after_ps <= target.budget_ps
    assert _trunk_retention(reference, pair, routes) < COUPLED_TRUNK_RETENTION_MIN
    assert _trunk_retention(candidate, pair, routes) >= COUPLED_TRUNK_RETENTION_MIN
    before = _corner_standoff(reference, pair, routes)
    after = _corner_standoff(candidate, pair, routes)
    assert all(after[key] >= distance - 1e-9 for key, distance in before.items())


# ---------------------------------------------------------------------------
# Real copper: board 06 USB3_TX2 at J1/B2, the shape that regressed the board
# ---------------------------------------------------------------------------


def _points(text: str) -> list[tuple[float, float]]:
    """``"x y x y ..."`` rows as ``(x, y)`` points."""
    values = [float(v) for v in text.split()]
    return list(zip(values[0::2], values[1::2], strict=True))


# ``USB3_TX2+`` on board 06 (recipe, seed 42) as the tuner saw it: F.Cu,
# 0.275 mm, leaving ``J1`` pad ``B2`` at the first point.  The ladder's
# 0.25-width bumps and the retention shape (0.15-width crowns on 0.02 mm
# feet) both replace the escape's one long diagonal, from the same entry to
# the same rejoin.  ``USB3_TX2-`` is never rebuilt, so only ``+`` is carried.
_TX2_ESCAPE = [
    (118.0, 57.5),
    (118.0, 57.65),
    (118.0, 57.8657),
    (129.5343, 69.4),
    (129.75, 69.4),
    (150.3, 69.4),
    (150.94, 70.04),
    (150.96, 70.04),
]

_TX2_LADDER_BUMPS = _points(
    """
    118.583363 58.449063  118.680590 58.449063  118.747550 58.382103  118.844777 58.382103
    119.428141 58.965466  119.428141 59.062693  119.361181 59.129653  119.361181 59.226881
    119.944544 59.810244  120.041771 59.810244  120.108731 59.743284  120.205958 59.743284
    120.789321 60.326647  120.789321 60.423874  120.722361 60.490834  120.722361 60.588061
    121.305724 61.171424  121.402951 61.171424  121.469911 61.104464  121.567139 61.104464
    122.150502 61.687827  122.150502 61.785055  122.083542 61.852014  122.083542 61.949242
    122.666905 62.532605  122.764132 62.532605  122.831092 62.465645  122.928319 62.465645
    123.511682 63.049008  123.511682 63.146235  123.444722 63.213195  123.444722 63.310422
    124.028085 63.893785  124.125312 63.893785  124.192272 63.826825  124.289500 63.826825
    124.872863 64.410188  124.872863 64.507416  124.805903 64.574376  124.805903 64.671603
    125.389266 65.254966  125.486493 65.254966  125.553453 65.188006  125.650680 65.188006
    126.234043 65.771369  126.234043 65.868596  126.167083 65.935556  126.167083 66.032783
    126.750446 66.616146  126.847674 66.616146  126.914634 66.549186  127.011861 66.549186
    127.595224 67.132550  127.595224 67.229777  127.528264 67.296737  127.528264 67.393964
    """
)

_TX2_RETENTION_BUMPS = _points(
    """
    118.583363 58.449063  118.611647 58.449063  118.743834 58.316877  118.802170 58.316877
    119.385533 58.900240  119.385533 58.958576  119.253347 59.090762  119.253347 59.119047
    119.836710 59.702410  119.864994 59.702410  119.997180 59.570224  120.055517 59.570224
    120.638880 60.153587  120.638880 60.211923  120.506694 60.344109  120.506694 60.372394
    121.090057 60.955757  121.118341 60.955757  121.250527 60.823570  121.308863 60.823570
    121.892227 61.406934  121.892227 61.465270  121.760040 61.597456  121.760040 61.625740
    122.343403 62.209103  122.371688 62.209103  122.503874 62.076917  122.562210 62.076917
    123.145573 62.660280  123.145573 62.718617  123.013387 62.850803  123.013387 62.879087
    123.596750 63.462450  123.625034 63.462450  123.757221 63.330264  123.815557 63.330264
    124.398920 63.913627  124.398920 63.971963  124.266734 64.104150  124.266734 64.132434
    """
)

# The retention shape that closed ``USB3_TX2`` on board 06 is ``_NEAR``
# (0.15-width crowns on 0.02 mm feet).  On the board it kept 96.2% of the
# trunk where the ladder kept 88.2%, at 9.117 mm uncoupled against the
# ladder's 12.079 mm.
_TX2_RETENTION_KEPT = 0.9625


def _tx2(bumps=()) -> Route:
    points = _TX2_ESCAPE[:3] + list(bumps) + _TX2_ESCAPE[3:]
    return _route(P_ID, "PAIR+", [[F, points]])


def test_board06_tx2_retention_shape_turns_nearer_the_pad_than_the_ladder() -> None:
    routes = {P_ID: _tx2(), N_ID: _n()}
    ladder = _standoff(_outcome(_tx2(_TX2_LADDER_BUMPS), routes[N_ID]), routes)
    retention = _standoff(_outcome(_tx2(_TX2_RETENTION_BUMPS), routes[N_ID]), routes)
    # Both enter the bump at the same turn, 1.114 mm from the pad; the tighter
    # feet then lengthen the rise, whose end turns nearer the pad than the
    # ladder's bumps ever do.
    assert ladder == pytest.approx(1.1140, abs=1e-3)
    assert retention == pytest.approx(1.1048, abs=1e-3)
    assert retention < ladder


def test_board06_tx2_keeps_the_ladder_s_bumps() -> None:
    routes = {P_ID: _tx2(), N_ID: _n()}
    ladder = _outcome(_tx2(_TX2_LADDER_BUMPS), routes[N_ID])
    retention = _outcome(_tx2(_TX2_RETENTION_BUMPS), routes[N_ID])
    candidates = [(_NEAR, retention, _TX2_RETENTION_KEPT)]
    assert _run_pass(routes, ladder, candidates) is ladder
    # Without the bar the tighter shape is taken, as it was on the red CI run.
    with patch.object(tuning, "_standoff_preserved", return_value=True):
        best = _run_pass(routes, ladder, candidates)
    assert best[0] is retention[0]
