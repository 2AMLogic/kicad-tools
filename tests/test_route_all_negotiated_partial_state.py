"""Tests for the terminal-stall early bail in ``route_all_negotiated``
(Issue #4406).

When the negotiated loop reaches the ``Neighborhood rip-up did not improve``
plateau with every stuck net blocked by committed copper, grinding out the
rest of the stage budget cannot help; the loop bails to the saved partial
result instead.  A stuck net with no committed blocker may merely be
budget-starved, so it keeps the full budget.

This module covers:

- ``Autorouter._stuck_nets_all_non_budget_starved`` -- the grid-domain proxy
  that decides whether the bail is authorized.
- ``Autorouter.route_all_negotiated`` -- the bail itself, on a router whose
  second net is forced to stay stranded at overflow 0.

The best-of-iterations restore (Issue #2540) of the corridor loop is covered
in ``test_best_state_tracking.py``.
"""

from __future__ import annotations

import io
from contextlib import redirect_stdout

from kicad_tools.router.core import Autorouter
from kicad_tools.router.primitives import Route

# =============================================================================
# Issue #4406: terminal-stall early bail
# =============================================================================


class _FakeBlockerRouter:
    """Minimal NegotiatedRouter stand-in exposing only
    ``find_blocking_nets_for_connection`` for the grid-domain proxy
    classifier (Issue #4406).  Maps an unordered ``frozenset`` pad pair to
    the set of committed blocking net numbers to return."""

    def __init__(self, blockers_by_pair: dict[frozenset, set[int]] | None = None):
        self._map = blockers_by_pair or {}

    def find_blocking_nets_for_connection(self, pad_a, pad_b) -> set[int]:
        return set(self._map.get(frozenset((pad_a, pad_b)), set()))


def _autorouter_with_net_names(net_names: dict[int, str]) -> Autorouter:
    """Bare Autorouter with a controlled ``net_names`` map -- enough to
    exercise ``_stuck_nets_all_non_budget_starved`` in isolation (no
    routing is performed)."""
    ar = Autorouter(width=20.0, height=20.0)
    ar.net_names = dict(net_names)
    return ar


class TestStuckProxyClassifier:
    """Unit tests for ``Autorouter._stuck_nets_all_non_budget_starved`` --
    the grid-domain proxy that decides whether the terminal-stall bail is
    authorized (Issue #4406, Approach A)."""

    def test_net_with_committed_blockers_is_non_starved(self):
        ar = _autorouter_with_net_names({2: "NET2", 9: "BLOCKER"})
        neg = _FakeBlockerRouter({frozenset(("p1", "p2")): {9}})
        pads_by_net = {2: ["p1", "p2"]}

        all_non_starved, labels = ar._stuck_nets_all_non_budget_starved([2], pads_by_net, neg)

        assert all_non_starved is True
        cls, reason = labels[2]
        assert cls == "CONGESTION_SATURATED"
        # The blocker name must be surfaced for the AC2 emission.
        assert "BLOCKER" in reason

    def test_net_without_blockers_is_possibly_budget_starved(self):
        ar = _autorouter_with_net_names({2: "NET2"})
        neg = _FakeBlockerRouter({})  # no blockers for any pair
        pads_by_net = {2: ["p1", "p2"]}

        all_non_starved, labels = ar._stuck_nets_all_non_budget_starved([2], pads_by_net, neg)

        # A net with no committed blockers might be budget-starved -> do NOT
        # authorize a bail (AC4 conservatism).
        assert all_non_starved is False
        assert labels[2][0] == "BUDGET_STARVED?"

    def test_mixed_set_does_not_authorize_bail(self):
        # Edge case (a): a mix of blocked + no-blocker nets must NOT bail.
        ar = _autorouter_with_net_names({2: "NET2", 3: "NET3", 9: "BLK"})
        neg = _FakeBlockerRouter({frozenset(("a1", "a2")): {9}})
        pads_by_net = {2: ["a1", "a2"], 3: ["b1", "b2"]}  # net 3 has no blockers

        all_non_starved, labels = ar._stuck_nets_all_non_budget_starved([2, 3], pads_by_net, neg)

        assert all_non_starved is False
        assert labels[2][0] == "CONGESTION_SATURATED"
        assert labels[3][0] == "BUDGET_STARVED?"

    def test_all_blocked_nets_authorize_bail(self):
        ar = _autorouter_with_net_names({2: "NET2", 3: "NET3", 9: "BLK"})
        neg = _FakeBlockerRouter(
            {
                frozenset(("a1", "a2")): {9},
                frozenset(("b1", "b2")): {9},
            }
        )
        pads_by_net = {2: ["a1", "a2"], 3: ["b1", "b2"]}

        all_non_starved, labels = ar._stuck_nets_all_non_budget_starved([2, 3], pads_by_net, neg)

        assert all_non_starved is True
        assert labels[2][0] == "CONGESTION_SATURATED"
        assert labels[3][0] == "CONGESTION_SATURATED"

    def test_fewer_than_two_pads_is_conservative(self):
        ar = _autorouter_with_net_names({2: "NET2"})
        neg = _FakeBlockerRouter({})
        pads_by_net = {2: ["only_one"]}

        all_non_starved, labels = ar._stuck_nets_all_non_budget_starved([2], pads_by_net, neg)

        # Cannot classify -> must not authorize a bail.
        assert all_non_starved is False
        assert labels[2][0] == "UNKNOWN"

    def test_empty_stuck_set_does_not_authorize_bail(self):
        # Vacuous safety: an empty stuck set must never authorize a bail.
        ar = _autorouter_with_net_names({})
        neg = _FakeBlockerRouter({})
        all_non_starved, labels = ar._stuck_nets_all_non_budget_starved([], {}, neg)
        assert all_non_starved is False
        assert labels == {}

    def test_multi_segment_net_blocker_on_any_pair_counts(self):
        # A blocker on ANY pin-to-pin hop of a >2-pad net marks it non-starved.
        ar = _autorouter_with_net_names({2: "NET2", 9: "BLK"})
        neg = _FakeBlockerRouter({frozenset(("p2", "p3")): {9}})
        pads_by_net = {2: ["p1", "p2", "p3"]}

        all_non_starved, labels = ar._stuck_nets_all_non_budget_starved([2], pads_by_net, neg)
        assert all_non_starved is True
        assert labels[2][0] == "CONGESTION_SATURATED"


def _build_stranded_terminal_stall_router() -> Autorouter:
    """Build a router whose NET2 is unrouted-and-stranded at overflow 0 so
    the standard-path negotiated loop reaches the ``Neighborhood rip-up did
    not improve`` bail site (Issue #4406).

    NET1 (R1-R2) routes trivially.  NET2 (U1-U2-U3) is forced to hard-fail
    every ``_route_net_negotiated`` attempt (empty frontier => zero
    overflow), and the real-routing rescue paths are disabled so it stays
    stranded across iterations -- reproducing the board-07 terminal
    plateau.  NET1 and NET2 corridors are disjoint, so under the *real*
    proxy classifier NET2 has no committed blockers (i.e. it reads as
    *possibly* budget-starved and the full budget is preserved).
    """
    ar = Autorouter(width=20.0, height=20.0)
    ar.add_component("R1", [{"number": "1", "x": 2.0, "y": 2.0, "net": 1, "net_name": "NET1"}])
    ar.add_component("R2", [{"number": "1", "x": 18.0, "y": 2.0, "net": 1, "net_name": "NET1"}])
    ar.add_component("U1", [{"number": "1", "x": 2.0, "y": 10.0, "net": 2, "net_name": "NET2"}])
    ar.add_component("U2", [{"number": "1", "x": 8.0, "y": 10.0, "net": 2, "net_name": "NET2"}])
    ar.add_component("U3", [{"number": "1", "x": 17.0, "y": 15.0, "net": 2, "net_name": "NET2"}])

    orig = ar._route_net_negotiated

    def fake(net: int, present_factor: float, per_net_timeout=None):
        if net == 2:
            return []  # instant hard-fail, zero overflow
        return orig(net, present_factor, per_net_timeout=per_net_timeout)

    ar._route_net_negotiated = fake
    # Disable the real-routing rescue paths so NET2 (geometrically routable)
    # cannot be salvaged behind the loop's back -- the plateau must persist.
    ar._post_negotiation_rescue = False
    ar._relief_rescue = lambda *a, **k: False  # type: ignore[assignment]
    return ar


def _run_negotiated(ar: Autorouter, **kwargs) -> tuple[str, list[Route]]:
    """Run ``route_all_negotiated`` capturing stdout.  ``best_stall_patience``
    is disabled so the ONLY early exit under test is the #4406 terminal-stall
    bail (otherwise the #3101 best-metric stall would mask it)."""
    buf = io.StringIO()
    with redirect_stdout(buf):
        routes = ar.route_all_negotiated(
            max_iterations=6,
            timeout=60.0,
            perturbation=False,
            best_stall_patience=None,
            **kwargs,
        )
    return buf.getvalue(), routes


class TestTerminalStallEarlyBail:
    """Issue #4406: the negotiated loop must bail to PARTIAL when a
    zero-progress neighborhood rip-up leaves only non-BUDGET_STARVED stuck
    nets, and must preserve the full budget otherwise."""

    def test_early_bail_to_partial_when_all_non_budget_starved(self):
        """All stuck nets non-BUDGET_STARVED -> break early to PARTIAL and
        emit the per-net classification (AC1 + AC2)."""
        ar = _build_stranded_terminal_stall_router()
        # Force the proxy verdict to "all confidently non-starved".
        ar._stuck_nets_all_non_budget_starved = lambda su, pbn, nr: (  # type: ignore[assignment]
            True,
            dict.fromkeys(su, ("CONGESTION_SATURATED", "boxed in by committed copper")),
        )

        out, routes = _run_negotiated(ar)

        # The loop reached the neighborhood-rip-up stall site...
        assert "Neighborhood rip-up did not improve" in out
        # ...and bailed there instead of grinding to the iteration budget.
        assert "Terminal-stall early bail (#4406)" in out
        assert "--- Iteration 6:" not in out, "loop should break before max_iterations"
        # AC2: per-net classification emitted at the bail.
        assert "NET2: CONGESTION_SATURATED" in out
        # AC: the banked PARTIAL is returned (NET1 only; NET2 stranded).
        assert sorted({r.net for r in routes}) == [1]

    def test_budget_preserved_when_possibly_budget_starved(self):
        """Real proxy classifier: NET2 has no committed blockers (disjoint
        corridor) so it reads as *possibly* budget-starved -> NO bail, full
        iteration budget consumed (AC4)."""
        ar = _build_stranded_terminal_stall_router()  # uses the REAL classifier

        out, routes = _run_negotiated(ar)

        assert "Neighborhood rip-up did not improve" in out
        # The real classifier must refuse the bail...
        assert "Terminal-stall early bail (#4406)" not in out
        # ...and the loop runs to the full iteration budget.
        assert "--- Iteration 6:" in out
        assert sorted({r.net for r in routes}) == [1]

    def test_toggle_off_restores_grind_to_budget(self):
        """``early_bail_terminal_stall=False`` must force the historical
        grind-to-budget behavior even when the classifier would authorize a
        bail (bisection guard)."""
        ar = _build_stranded_terminal_stall_router()
        ar._stuck_nets_all_non_budget_starved = lambda su, pbn, nr: (  # type: ignore[assignment]
            True,
            dict.fromkeys(su, ("CONGESTION_SATURATED", "boxed in")),
        )

        out, routes = _run_negotiated(ar, early_bail_terminal_stall=False)

        assert "Neighborhood rip-up did not improve" in out
        assert "Terminal-stall early bail (#4406)" not in out
        assert "--- Iteration 6:" in out, "toggle off must grind to full budget"
        assert sorted({r.net for r in routes}) == [1]
