"""A near-miss negotiation pass is repaired instead of left one connection short (Issue #11706).

The lattice negotiation moves the one declined connection between nets from
pass to pass on board 05 (56/57 on six passes of twelve) without ever
routing all of them.  A pass that leaves one or two ordinary connections
declined is now repaired on the spot: the declined connection takes the
corridor it wants on an empty board, the connections whose committed copper
lies on that corridor are lifted and routed again around it; when one of
them cannot, the declined connection and the lifted set are negotiated
alone against everything that stayed.

The search is scripted here so each test is about the repair alone.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import replace

import pytest

import kicad_tools.router.lattice.pathfinder as pfmod
from kicad_tools.router.lattice.coupled import CoupledConnection
from kicad_tools.router.lattice.pairwise import LatticePairwise
from kicad_tools.router.lattice.pathfinder import LatticePathfinder, _PairResult, _RouteResult
from kicad_tools.router.layers import Layer, LayerStack
from kicad_tools.router.primitives import Pad, Route, Segment
from kicad_tools.router.rules import DesignRules, NetClassRouting

OUTLINE = [(0.0, 0.0), (30.0, 0.0), (30.0, 20.0), (0.0, 20.0)]

# Net 1 runs along y = 5; net 2's straight corridor crosses it at (12, 5).
STRAIGHT_1 = [(3.0, 5.0), (20.0, 5.0)]
STRAIGHT_2 = [(12.0, 2.0), (12.0, 18.0)]
DETOUR_2 = [(12.0, 2.0), (22.0, 2.0), (22.0, 18.0), (12.0, 18.0)]
STRAIGHT_3 = [(14.0, 9.0), (20.0, 9.0)]

# The history keys the negotiation's demand loop bumps for net 1's straight
# corridor and for net 2's: net 2 crosses the first, the diff pair wants the
# second.  Pressure on either turns net 2 onto its detour.
PRESSURE_1 = ("scripted", "A1", "straight")
PRESSURE_2 = ("scripted", "B1", "straight")

# A diff pair east of every single's corridor; its two legs run straight.
PAIR_P = [(25.0, 3.0), (25.0, 17.0)]
PAIR_N = [(25.5, 3.0), (25.5, 17.0)]
PAIR_KEY = ("pair", 4, 5)
_PAIR_CLASS = NetClassRouting(
    name="PAIR",
    trace_width=0.2,
    clearance=0.15,
    intra_pair_clearance=0.3,
    coupled_routing=True,
)


def _pad(x: float, y: float, net: int, name: str) -> Pad:
    return Pad(
        x=x,
        y=y,
        width=0.4,
        height=0.4,
        net=net,
        net_name=name,
        layer=Layer.F_CU,
        ref=name,
        pin="1",
    )


def _singles(with_third: bool = True) -> tuple[list[Pad], list]:
    pads = [_pad(*STRAIGHT_1[0], 1, "A1"), _pad(*STRAIGHT_1[1], 1, "A2")]
    conns = [((1, 0), pads[0], pads[1], None)]
    pads += [_pad(*STRAIGHT_2[0], 2, "B1"), _pad(*STRAIGHT_2[1], 2, "B2")]
    conns.append(((2, 0), pads[2], pads[3], None))
    if with_third:
        pads += [_pad(*STRAIGHT_3[0], 3, "C1"), _pad(*STRAIGHT_3[1], 3, "C2")]
        conns.append(((3, 0), pads[4], pads[5], None))
    return pads, conns


def _board(with_third: bool = True) -> tuple[LatticePathfinder, list]:
    pads, conns = _singles(with_third)
    pf = LatticePathfinder(OUTLINE, pads, DesignRules(), LayerStack.two_layer())
    return pf, conns


def _pair_board() -> tuple[LatticePathfinder, list, CoupledConnection]:
    """The three singles plus a diff pair clear of every single's corridor."""
    pads, conns = _singles()
    p_a, n_a, p_b, n_b = (
        _pad(*PAIR_P[0], 4, "D+"),
        _pad(*PAIR_N[0], 5, "D-"),
        _pad(*PAIR_P[1], 4, "D+"),
        _pad(*PAIR_N[1], 5, "D-"),
    )
    pf = LatticePathfinder(
        OUTLINE, pads + [p_a, n_a, p_b, n_b], DesignRules(), LayerStack.two_layer()
    )
    pc = CoupledConnection(
        key=PAIR_KEY,
        pair_name="D",
        pad_p_a=p_a,
        pad_n_a=n_a,
        pad_p_b=p_b,
        pad_n_b=n_b,
        net_class=_PAIR_CLASS,
        pitch=0.5,
    )
    return pf, conns, pc


def _samples(points: list) -> list:
    """Every 0.25 mm along ``points``, ends included."""
    out = []
    for a, b in zip(points, points[1:], strict=False):
        steps = max(1, math.ceil(math.hypot(b[0] - a[0], b[1] - a[1]) / 0.25))
        out.extend(
            (a[0] + (b[0] - a[0]) * i / steps, a[1] + (b[1] - a[1]) * i / steps)
            for i in range(steps)
        )
    out.append(tuple(points[-1]))
    return out


def _script(
    monkeypatch,
    detour: Callable[[float], bool],
    *,
    legs: dict[int, list] | None = None,
    handed: dict[str, list[Route]] | None = None,
) -> list[tuple[str, str]]:
    """Decline and probe with scripted copper; return the probes as ``(pad, corridor)``.

    Every connection has one straight corridor; net 2 also has a detour
    around the east end of net 1's, offered only when ``detour(pressure)``
    is true for the history pressure on the two contested straight corridors
    at the time of the search -- after its own straight corridor, or before
    it under pressure.  ``legs`` gives each extra net (a diff pair's
    fallback legs) a straight corridor of its own, and ``handed`` collects
    the routes returned per net name.
    """
    probes: list[tuple[str, str]] = []

    def fake_route(self, start, end, net_class, **kwargs):
        history = kwargs["history"]
        pressure = kwargs["present"] * (history.get(PRESSURE_1, 0.0) + history.get(PRESSURE_2, 0.0))
        candidates = {1: {"straight": STRAIGHT_1}, 3: {"straight": STRAIGHT_3}}
        candidates[2] = {"straight": STRAIGHT_2, "detour": DETOUR_2}
        for net, points in (legs or {}).items():
            candidates[net] = {"straight": points}
        names = ["straight"]
        if start.net == 2 and detour(pressure):
            names.append("detour")
            if pressure > 0.0:
                names.reverse()
        committed = kwargs["committed"]
        for name in names:
            points = candidates[start.net][name]
            if all(committed.node_clear(q, 0, start.net, 0.1, 0.2) for q in _samples(points)):
                probes.append((start.net_name, name))
                route = Route(start.net, start.net_name)
                if handed is not None:
                    handed.setdefault(start.net_name, []).append(route)
                return (
                    _RouteResult(
                        route=route,
                        runs=[(0, points, [0.2] * (len(points) - 1))],
                        via_points=[],
                        resources={("scripted", start.net_name, name)},
                    ),
                    "ok",
                )
        probes.append((start.net_name, "blocked"))
        return None, "no-path"

    monkeypatch.setattr(LatticePathfinder, "_route_impl", fake_route)
    return probes


def _pair_script(monkeypatch, pf: LatticePathfinder) -> None:
    """Decline the pair's coupled run once, then couple it every time."""
    outcomes: list[str] = []
    coupled = _PairResult(
        routes=[Route(4, "D+"), Route(5, "D-")],
        runs=[(4, 0, PAIR_P), (5, 0, PAIR_N)],
        # The coupled run wants net 2's straight corridor, so its decline
        # puts history pressure there.
        resources={PRESSURE_2},
    )

    def fake_pair(item, **kwargs):
        if not outcomes:
            outcomes.append("declined")
            return None, "pair-blocked-congestion"
        outcomes.append("coupled")
        return coupled, "ok"

    monkeypatch.setattr(pf, "_route_pair_impl", fake_pair)


def test_lone_declined_connection_takes_its_corridor_and_the_occupant_moves(monkeypatch):
    pf, conns = _board()
    probes = _script(monkeypatch, lambda _pressure: True)
    routes, stats = pf.route_netset(conns, max_iterations=3)
    assert (stats.routed, stats.total, stats.converged, stats.iterations) == (3, 3, True, 1)
    # Pass 1: the shorter net 2 crosses net 1's corridor and net 1 declines.
    # The repair then commits net 1's corridor and routes net 2 around it;
    # net 3, clear of that corridor, is lifted and searched not at all.
    assert probes == [
        ("C1", "straight"),
        ("B1", "straight"),
        ("A1", "blocked"),
        ("A1", "straight"),
        ("B1", "detour"),
    ]
    assert set(routes) == {c[0] for c in conns} and not pf.failure_reasons
    assert len(stats.repairs) == 1
    assert "A1 A1.1->A2.1 declined no-path" in stats.repairs[0]
    assert (
        "lifted 1 connection(s) within 0 mm of its corridor and re-routed all of them"
        in stats.repairs[0]
    )


def test_unrepairable_pass_is_kept_as_it_was(monkeypatch):
    pf, conns = _board()
    probes = _script(monkeypatch, lambda _pressure: False)
    routes, stats = pf.route_netset(conns, max_iterations=3)
    assert (stats.routed, stats.total, stats.converged) == (2, 3, False)
    assert stats.iterations == 3 and stats.repairs == ()
    assert set(routes) == {(2, 0), (3, 0)}
    assert pf.failure_reasons == {(1, 0): "no-path"}
    # Every pass is offered the repair; none finds net 2 another corridor:
    # net 1 declines once per pass and four times in the local negotiation
    # that follows the three reaches.
    assert probes.count(("A1", "blocked")) == 3 * (1 + 4)
    assert ("B1", "detour") not in probes


def test_occupant_that_only_moves_under_pressure_is_negotiated_with_the_declined_connection(
    monkeypatch,
):
    pf, conns = _board()
    probes = _script(monkeypatch, lambda pressure: pressure > 0.0)
    routes, stats = pf.route_netset(conns, max_iterations=3)
    assert (stats.routed, stats.total, stats.converged, stats.iterations) == (3, 3, True, 1)
    # No history yet when the pass ends, so net 2 cannot move around the
    # committed corridor at any reach; the local negotiation that follows
    # leaves net 1 declined in its first pass, its demand then turns net 2
    # aside, and its second pass routes all.
    assert probes[:3] == [("C1", "straight"), ("B1", "straight"), ("A1", "blocked")]
    assert probes[3:] == [
        ("A1", "straight"),
        ("B1", "blocked"),
        ("B1", "blocked"),
        ("B1", "blocked"),
        ("B1", "straight"),
        ("A1", "blocked"),
        ("A1", "straight"),
        ("B1", "detour"),
        ("A1", "straight"),
    ]
    assert set(routes) == {c[0] for c in conns} and not pf.failure_reasons
    assert len(stats.repairs) == 1
    assert (
        "negotiated it with the 1 connection(s) within 1.5 mm of its corridor" in stats.repairs[0]
    )


def test_repair_notes_do_not_outlive_the_pass_they_describe(monkeypatch):
    # Issue #11736: a repaired pass is not always the last one.  Pass 1
    # repairs net 1 behind net 2's detour but serves the diff pair on its
    # uncoupled fallback, and a pair that still couples on an empty board
    # keeps the negotiation going.  Pass 2 couples it and, with the pair's
    # decline having turned net 2 aside, routes every single unaided: the
    # same completion with one more coupled pair, so it supersedes the
    # repaired pass.  The routes are then pass 2's, and the repair pass 1
    # made must not be reported against them.
    pf, conns, pc = _pair_board()
    handed: dict[str, list[Route]] = {}
    probes = _script(
        monkeypatch, lambda _pressure: True, legs={4: PAIR_P, 5: PAIR_N}, handed=handed
    )
    _pair_script(monkeypatch, pf)
    routes, stats = pf.route_netset(conns, coupled=[pc], uncoupled_fallback=True, max_iterations=3)
    assert (stats.converged, stats.iterations, stats.routed, stats.total) == (True, 2, 4, 4)
    # Pass 1 routes net 2 straight and declines net 1; the repair lifts net 2
    # onto its detour behind net 1's corridor.  Pass 2 takes the detour first.
    singles = [p for p in probes if p[0] in {"A1", "B1", "C1"}]
    assert singles[:5] == [
        ("C1", "straight"),
        ("B1", "straight"),
        ("A1", "blocked"),
        ("A1", "straight"),
        ("B1", "detour"),
    ]
    assert singles[5:] == [("C1", "straight"), ("B1", "detour"), ("A1", "straight")]
    assert pf.pair_outcomes == {pc.key: "coupled"} and not pf.failure_reasons
    assert set(routes) == {(1, 0), (2, 0), (3, 0), (pc.key, "P"), (pc.key, "N")}
    assert routes[(1, 0)] is handed["A1"][-1]
    assert routes[(2, 0)] is handed["B1"][-1]
    assert routes[(3, 0)] is handed["C1"][-1]
    assert stats.repairs == ()


def test_helpers_match_copper_on_shared_layers_and_through_vias():
    via_radius = 0.3
    a = pfmod._copper_shape([(0, [(0.0, 0.0), (10.0, 0.0)], [0.2, 0.2])], [], via_radius)
    b = pfmod._copper_shape([(0, [(5.0, 1.0), (5.0, 5.0)], [0.2, 0.2])], [], via_radius)
    c = pfmod._copper_shape([(1, [(5.0, 0.5), (5.0, 5.0)], [0.2, 0.2])], [], via_radius)
    d = pfmod._copper_shape([], [(5.0, 1.2)], via_radius)
    # b ends 0.6 mm from a's centreline: 0.2 mm edge to edge.
    assert pfmod._copper_gap(a, b, via_radius, 1.0) == pytest.approx(0.6)
    # c shares no layer with a, and its vias are none: apart.
    assert pfmod._copper_gap(a, c, via_radius, 1.0) == math.inf
    # d's via body is 0.6 mm from a's edge on every layer.
    assert pfmod._copper_gap(a, d, via_radius, 1.0) == pytest.approx(1.2 - via_radius - 0.2)
    # A gap already below the limit is reported without being the least one.
    assert pfmod._copper_gap(a, b, via_radius, 2.0) == pytest.approx(0.6)


def test_journal_replays_a_pass_without_the_lifted_connections():
    pf, _conns = _board()
    committed = pf._fresh_committed()
    kept = pfmod._Commit(("k", 0), 1, [(0, [(0.0, 0.0), (1.0, 0.0)], [0.2], 1, 0.2)], [], 0.2)
    lifted = pfmod._Commit(
        ("k", 1), 2, [(0, [(0.0, 1.0), (1.0, 1.0)], [0.2], 2, 0.2)], [((2.0, 2.0), 2, 0.2)], 0.2
    )
    pf._replay_commits(committed, [kept, lifted], frozenset())
    assert not committed.node_clear((0.5, 1.0), 0, 3, 0.1, 0.2)
    assert not committed.node_clear((2.0, 2.0), 1, 3, 0.1, 0.2)
    replayed = pf._fresh_committed()
    pf._replay_commits(replayed, [kept, lifted], frozenset({("k", 1)}))
    assert replayed.node_clear((0.5, 1.0), 0, 3, 0.1, 0.2)
    assert replayed.node_clear((2.0, 2.0), 1, 3, 0.1, 0.2)
    assert not replayed.node_clear((0.5, 0.0), 0, 3, 0.1, 0.2)


def test_near_miss_cannot_close_two_pairwise_spaced_traces_through_one_slot():
    outline = [(0.0, 0.0), (18.0, 0.0), (18.0, 12.0), (0.0, 12.0)]
    pads = [
        replace(_pad(x, y, net, f"J{net}{i}"), width=0.5, height=0.5)
        for net, y in [(1, 2.5), (2, 9.5)]
        for i, x in enumerate((1.5, 16.5))
    ]
    wall = Route(
        3,
        "WALL",
        segments=[
            Segment(9.0, lo, 9.0, hi, 0.25, Layer.F_CU, 3, "WALL")
            for lo, hi in [(-1.0, 4.7), (7.3, 13.0)]
        ],
    )
    rules = DesignRules(allowed_layers=["F.Cu"])
    pf = LatticePathfinder(outline, pads, rules, LayerStack.two_layer(), coarse=0.8, fine=0.2)
    pf.set_pairwise(LatticePairwise({(1, 2): 3.2}, (), {1: 3.2, 2: 3.2}))
    routes, stats = pf.route_netset(
        [(1, *pads[:2], None), (2, *pads[2:], None)], fixed_copper=[wall], max_iterations=1
    )
    assert (len(routes), stats.routed, stats.total, stats.converged) == (1, 1, 2, False)
    assert stats.repairs == ()


def test_near_miss_rechecks_same_net_via_spacing_between_branches(monkeypatch):
    pf, conns = _board(with_third=False)
    a0, a1 = conns[0][1:3]
    b0, b1 = (replace(pad, net=1) for pad in conns[1][1:3])
    pf.pads = [a0, a1, b0, b1]
    sites = {a0.ref: (6.0, 6.0), b0.ref: (6.2, 6.2)}
    repair_checks = []
    via_clear = pfmod.CommittedCopper.via_clear

    def check_via(self, point, net, clearance=None):
        clear = via_clear(self, point, net, clearance)
        if self.vias:
            repair_checks.append(clear)
        return clear

    def fake_route(self, start, end, net_class, *, committed, **kwargs):
        site = sites[start.ref]
        if not via_clear(committed, site, start.net):
            return None, "no-path"
        return _RouteResult(Route(start.net, start.net_name), [], [site], set()), "ok"

    monkeypatch.setattr(pfmod.CommittedCopper, "via_clear", check_via)
    monkeypatch.setattr(LatticePathfinder, "_route_impl", fake_route)
    routes, stats = pf.route_netset([(0, a0, a1, None), (1, b0, b1, None)], max_iterations=1)
    assert (len(routes), stats.routed, stats.converged) == (1, 1, False)
    assert repair_checks and not any(repair_checks)


@pytest.mark.parametrize("deadline, expected", [(1.0, True), (None, False)])
def test_near_miss_stops_after_the_last_ordinary_search(monkeypatch, deadline, expected):
    pf, conns = _board(with_third=False)
    now = 0.0
    searches = []
    monkeypatch.setattr(pfmod.time, "monotonic", lambda: now)
    monkeypatch.setattr(pfmod, "_REPAIR_MIN_BUDGET_S", 1.0)

    def fake_route(self, start, end, net_class, **kwargs):
        nonlocal now
        searches.append(now)
        if len(searches) == 1:
            return _RouteResult(Route(start.net, start.net_name), [], [], set()), "ok"
        now += 1.5
        return None, "no-path"

    monkeypatch.setattr(LatticePathfinder, "_route_impl", fake_route)
    routes, stats = pf.route_netset(conns, max_iterations=1, deadline=deadline)
    assert searches == ([0.0, 0.0] if expected else [0.0, 0.0, 1.5])
    assert (len(routes), stats.routed, stats.converged, stats.deadline_hit) == (
        1,
        1,
        False,
        expected,
    )


def test_local_repair_does_not_search_demand_after_stop(monkeypatch):
    pf, conns = _board(with_third=False)
    now = 0.0
    searches = []
    monkeypatch.setattr(pfmod.time, "monotonic", lambda: now)

    def fake_route(self, start, end, net_class, **kwargs):
        nonlocal now
        searches.append(now)
        now = 1.5
        return None, "no-path"

    monkeypatch.setattr(LatticePathfinder, "_route_impl", fake_route)
    assert pf._negotiate_local(conns[:1], [], present_growth=1.6, stop=1.0) is None
    assert searches == [0.0]
