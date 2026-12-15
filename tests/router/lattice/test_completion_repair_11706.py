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

import pytest

import kicad_tools.router.lattice.pathfinder as pfmod
from kicad_tools.router.lattice.pathfinder import LatticePathfinder, _RouteResult
from kicad_tools.router.layers import Layer, LayerStack
from kicad_tools.router.primitives import Pad, Route
from kicad_tools.router.rules import DesignRules

OUTLINE = [(0.0, 0.0), (30.0, 0.0), (30.0, 20.0), (0.0, 20.0)]

# Net 1 runs along y = 5; net 2's straight corridor crosses it at (12, 5).
STRAIGHT_1 = [(3.0, 5.0), (20.0, 5.0)]
STRAIGHT_2 = [(12.0, 2.0), (12.0, 18.0)]
DETOUR_2 = [(12.0, 2.0), (22.0, 2.0), (22.0, 18.0), (12.0, 18.0)]
STRAIGHT_3 = [(14.0, 9.0), (20.0, 9.0)]

# The history key the negotiation's demand loop bumps for net 1's corridor.
PRESSURE_1 = ("scripted", "A1", "straight")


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


def _board(with_third: bool = True) -> tuple[LatticePathfinder, list]:
    pads = [_pad(*STRAIGHT_1[0], 1, "A1"), _pad(*STRAIGHT_1[1], 1, "A2")]
    conns = [((1, 0), pads[0], pads[1], None)]
    pads += [_pad(*STRAIGHT_2[0], 2, "B1"), _pad(*STRAIGHT_2[1], 2, "B2")]
    conns.append(((2, 0), pads[2], pads[3], None))
    if with_third:
        pads += [_pad(*STRAIGHT_3[0], 3, "C1"), _pad(*STRAIGHT_3[1], 3, "C2")]
        conns.append(((3, 0), pads[4], pads[5], None))
    pf = LatticePathfinder(OUTLINE, pads, DesignRules(), LayerStack.two_layer())
    return pf, conns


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


def _script(monkeypatch, detour: Callable[[float], bool]) -> list[tuple[str, str]]:
    """Decline and probe with scripted copper; return the probes as ``(pad, corridor)``.

    Every connection has one straight corridor; net 2 also has a detour
    around the east end of net 1's, offered only when ``detour(pressure)``
    is true for the history pressure on net 1's corridor at the time of the
    search -- after its straight corridor, or before it under pressure.
    """
    probes: list[tuple[str, str]] = []

    def fake_route(self, start, end, net_class, **kwargs):
        pressure = kwargs["present"] * kwargs["history"].get(PRESSURE_1, 0.0)
        candidates = {1: {"straight": STRAIGHT_1}, 3: {"straight": STRAIGHT_3}}
        candidates[2] = {"straight": STRAIGHT_2, "detour": DETOUR_2}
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
                return (
                    _RouteResult(
                        route=Route(start.net, start.net_name),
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
