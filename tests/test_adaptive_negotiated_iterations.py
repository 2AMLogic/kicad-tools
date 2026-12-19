"""``RoutingResult.iterations_used`` reports the negotiated iterations actually run.

Issue #11733: ``Autorouter.route_all_negotiated`` can leave its rip-up loop
long before ``max_iterations`` -- the initial pass converges, the #3101
best-metric patience trips, a progress callback cancels -- yet
``AdaptiveAutorouter.route`` copied the budget into ``iterations_used``.

``Autorouter.last_negotiated_iterations`` is the counter of the last rip-up
iteration that started work.  It is reset on every call and stays ``0`` when
the call never ran one: initial-pass convergence, or a call that delegated to
``route_all_two_phase`` (``hierarchical=True``) or to the sequential N+1
prototype (``_ripup_strategy == "sequential-n1"``).
"""

from __future__ import annotations

import pytest

from kicad_tools.router.adaptive import AdaptiveAutorouter
from kicad_tools.router.core import Autorouter
from kicad_tools.router.layers import Layer

# Every stranded-board call carries these so the run is short and its exit is
# decided by the knob under test, not by a wall clock.
STRANDED_KWARGS = {"timeout": 120.0, "seed": 42, "per_net_timeout": 0.3}


def _trivial_router() -> Autorouter:
    """Two two-pad nets the initial pass routes without conflicts."""
    router = Autorouter(width=20.0, height=20.0)
    router.add_component(
        "R1",
        [
            {"number": "1", "x": 2.0, "y": 10.0, "net": 1, "net_name": "NET1"},
            {"number": "2", "x": 18.0, "y": 10.0, "net": 1, "net_name": "NET1"},
        ],
    )
    router.add_component(
        "R2",
        [
            {"number": "1", "x": 10.0, "y": 2.0, "net": 2, "net_name": "NET2"},
            {"number": "2", "x": 10.0, "y": 18.0, "net": 2, "net_name": "NET2"},
        ],
    )
    return router


def _stranded_router() -> Autorouter:
    """NET1 routes on the initial pass; NET2 straddles a wall on both layers.

    NET2 can never connect, so the rip-up loop is entered and only the
    iteration budget or an early-stop gate ends it.
    """
    router = Autorouter(width=20.0, height=20.0)
    router.add_component(
        "R1",
        [
            {"number": "1", "x": 2.0, "y": 16.0, "net": 1, "net_name": "NET1"},
            {"number": "2", "x": 8.0, "y": 16.0, "net": 1, "net_name": "NET1"},
        ],
    )
    router.add_component(
        "R2",
        [
            {"number": "1", "x": 6.0, "y": 4.0, "net": 2, "net_name": "NET2"},
            {"number": "2", "x": 14.0, "y": 4.0, "net": 2, "net_name": "NET2"},
        ],
    )
    for layer in (Layer.F_CU, Layer.B_CU):
        router.add_obstacle(10.0, 10.0, 1.0, 20.0, layer)
    return router


def _cancel_at(cancel_iteration: int):
    """Progress callback that cancels at the top of ``cancel_iteration``."""

    def callback(progress: float, message: str, is_iteration: bool) -> bool:
        if is_iteration and message.startswith(f"Iteration {cancel_iteration}/"):
            return False
        return True

    return callback


class TestAutorouterLastNegotiatedIterations:
    def test_initialised_to_zero(self):
        assert Autorouter(width=20.0, height=20.0).last_negotiated_iterations == 0

    def test_initial_pass_convergence_runs_no_ripup_iteration(self):
        router = _trivial_router()
        routes = router.route_all_negotiated(max_iterations=10, timeout=30.0)
        assert isinstance(routes, list)
        assert router.last_negotiated_iterations == 0

    def test_stale_count_is_reset_on_every_call(self):
        router = _trivial_router()
        router.last_negotiated_iterations = 7
        router.route_all_negotiated(max_iterations=10, timeout=30.0)
        assert router.last_negotiated_iterations == 0

    @pytest.mark.parametrize("max_iterations", [1, 3])
    def test_full_budget_exhaustion_reports_max_iterations(self, max_iterations):
        router = _stranded_router()
        routes = router.route_all_negotiated(
            max_iterations=max_iterations,
            adaptive=False,
            perturbation=False,
            best_stall_patience=None,
            **STRANDED_KWARGS,
        )
        assert isinstance(routes, list)
        assert router.last_negotiated_iterations == max_iterations

    def test_best_stall_early_stop_reports_iterations_executed(self):
        router = _stranded_router()
        routes = router.route_all_negotiated(max_iterations=5, **STRANDED_KWARGS)
        assert isinstance(routes, list)
        assert 0 < router.last_negotiated_iterations < 5

    @pytest.mark.parametrize(
        ("cancel_at", "expected"),
        [(2, 1), (3, 2), (5, 4)],
        ids=["top-of-2", "top-of-3", "top-of-5"],
    )
    def test_cancelled_iteration_is_not_counted(self, cancel_at, expected):
        router = _stranded_router()
        routes = router.route_all_negotiated(
            max_iterations=5,
            adaptive=False,
            perturbation=False,
            best_stall_patience=None,
            progress_callback=_cancel_at(cancel_at),
            **STRANDED_KWARGS,
        )
        assert isinstance(routes, list)
        assert router.last_negotiated_iterations == expected

    def test_hierarchical_delegation_reports_zero(self):
        router = _trivial_router()
        router.last_negotiated_iterations = 4
        routes = router.route_all_negotiated(max_iterations=10, timeout=30.0, hierarchical=True)
        assert isinstance(routes, list)
        assert router.last_negotiated_iterations == 0

    def test_sequential_n1_delegation_reports_zero(self):
        router = _trivial_router()
        router._ripup_strategy = "sequential-n1"
        router.last_negotiated_iterations = 4
        routes = router.route_all_negotiated(max_iterations=10, timeout=30.0)
        assert isinstance(routes, list)
        assert router.last_negotiated_iterations == 0


class TestAdaptiveAutorouterIterationsUsed:
    def _adaptive(self, router: Autorouter, monkeypatch) -> AdaptiveAutorouter:
        adaptive = AdaptiveAutorouter(
            width=20.0,
            height=20.0,
            components=[],
            net_map={"NET1": 1, "NET2": 2},
            max_layers=2,
            verbose=False,
        )
        monkeypatch.setattr(adaptive, "_create_autorouter", lambda stack: router)
        return adaptive

    def _stranded_adaptive(self, monkeypatch, **loop_kwargs) -> AdaptiveAutorouter:
        """Adaptive router over the stranded board, with the fast loop knobs."""
        router = _stranded_router()
        real = router.route_all_negotiated

        def route_all_negotiated(max_iterations=10):
            return real(max_iterations=max_iterations, **loop_kwargs, **STRANDED_KWARGS)

        monkeypatch.setattr(router, "route_all_negotiated", route_all_negotiated)
        return self._adaptive(router, monkeypatch)

    def test_initial_pass_convergence_is_not_reported_as_the_budget(self, monkeypatch):
        adaptive = self._adaptive(_trivial_router(), monkeypatch)
        result = adaptive.route(method="negotiated", max_iterations=10)
        assert result.converged is True
        assert result.iterations_used == 0

    def test_early_exit_reports_iterations_executed(self, monkeypatch):
        adaptive = self._stranded_adaptive(monkeypatch)
        result = adaptive.route(method="negotiated", max_iterations=5)
        assert result.converged is False
        assert 0 < result.iterations_used < 5
        assert result.iterations_used == adaptive._autorouter.last_negotiated_iterations

    def test_full_budget_exhaustion_reports_max_iterations(self, monkeypatch):
        adaptive = self._stranded_adaptive(
            monkeypatch, adaptive=False, perturbation=False, best_stall_patience=None
        )
        result = adaptive.route(method="negotiated", max_iterations=3)
        assert result.converged is False
        assert result.iterations_used == 3

    def test_simple_method_still_reports_one_iteration(self, monkeypatch):
        adaptive = self._adaptive(_trivial_router(), monkeypatch)
        result = adaptive.route(method="simple")
        assert result.iterations_used == 1
