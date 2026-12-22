"""Issue #11860: the initial negotiated pass bounds each net by the stage time left.

``route_all_negotiated`` enforces its stage ``timeout`` only BETWEEN nets.
The rip-up loop derives each net's cap from the budget remaining (#3989),
but the initial pass handed every net the standing ``--per-net-timeout``
(the 30 s CLI default) unchanged, so a net that dropped to the pure-Python
A* fallback ran ~37 s with ~2 s of stage budget left.

Three pieces make the bound hold:

* the initial pass hands each net ``min(standing cap, max(floor, R))`` for
  ``R`` seconds of stage budget left, and binds ``max(floor, R)`` as the
  thread's *search wall* (``wall_deadline.search_wall``);
* every search the net runs is clamped to that wall -- the search entry
  points through ``clamp_search_timeout``, and inside one search the
  escape-hint multiplier (3x the per-net budget) and the C++ backend's
  fresh retries through the ``clamp_search_wall*`` helpers -- so a second
  search never starts on a fresh copy of the cap.

The real-route bound on the ``_wall_board`` fixture lives next to the
fixture, in ``tests/test_route_audit_9599.py``.
"""

from __future__ import annotations

import logging
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from kicad_tools.router import wall_deadline
from kicad_tools.router.algorithms import (
    PER_NET_CAP_FLOOR_S,
    derive_initial_pass_budget,
    derive_per_net_cap,
)
from kicad_tools.router.core import Autorouter
from kicad_tools.router.cpp_backend import CppGrid, CppPathfinder, router_cpp
from kicad_tools.router.grid import RoutingGrid
from kicad_tools.router.pathfinder import Router
from tests.test_grid_router_own_net_pad_band_9019 import (
    EDGE,
    _pad,
    _rules,
    _single_layer_stack,
)
from tests.test_router_pathfinder import (
    _make_grid,
    _make_lqfp_west_corner_geometry,
    _make_pad,
)

_MIN = wall_deadline.MIN_SEARCH_TIMEOUT_S


class TestDeriveInitialPassBudget:
    """``derive_initial_pass_budget`` -> ``(per-net cap, search wall seconds)``."""

    def test_no_stage_budget_keeps_the_standing_cap(self):
        # ``remaining_budget=None`` (unbudgeted stage): nothing to clamp, no wall.
        assert derive_initial_pass_budget(30.0, None) == (30.0, None)
        assert derive_initial_pass_budget(None, None) == (None, None)

    def test_plentiful_budget_leaves_the_standing_cap_alone(self):
        # A 300 s stage with no explicit cap already has a 30 s standing cap.
        standing_cap = derive_per_net_cap(None, 300.0)
        assert derive_initial_pass_budget(standing_cap, 40.0) == (30.0, 40.0)

    def test_remaining_budget_caps_a_net_near_the_deadline(self):
        # 12 s left: the net may use the 12 s the stage still has, no more.
        assert derive_initial_pass_budget(30.0, 12.0) == (12.0, 12.0)

    def test_floor_keeps_a_late_net_usable(self):
        # Under the floor the net still gets PER_NET_CAP_FLOOR_S, never a
        # sub-second cap; a stage already past its deadline is the same case.
        floor = PER_NET_CAP_FLOOR_S
        assert derive_initial_pass_budget(30.0, 2.0) == (floor, floor)
        assert derive_initial_pass_budget(30.0, -4.0) == (floor, floor)
        # No standing cap at all: the wall is the only budget.
        assert derive_initial_pass_budget(None, 2.0) == (floor, floor)

    def test_explicit_tighter_cap_is_never_loosened(self):
        # An operator's ``--per-net-timeout 3`` stays 3 however much is left.
        assert derive_initial_pass_budget(3.0, 50.0) == (3.0, 50.0)
        assert derive_initial_pass_budget(3.0, 2.0) == (3.0, PER_NET_CAP_FLOOR_S)


class TestSearchWall:
    """``wall_deadline.search_wall`` -- a per-thread bound only searches read."""

    def test_no_wall_leaves_every_helper_an_identity(self):
        assert wall_deadline.search_wall_remaining() is None
        assert wall_deadline.search_wall_deadline() is None
        assert wall_deadline.clamp_search_timeout(30.0) == 30.0
        assert wall_deadline.clamp_search_timeout(None) is None
        assert wall_deadline.clamp_search_wall(30.0) == 30.0
        assert wall_deadline.clamp_search_wall_deadline(1234.5) == 1234.5
        assert wall_deadline.clamp_search_wall_deadline(None) is None

    def test_wall_clamps_each_search_budget(self):
        with wall_deadline.search_wall(10.0):
            t0 = time.monotonic()
            assert 9.5 <= wall_deadline.search_wall_remaining() <= 10.0
            # The entry choke point: a budgeted and an unbudgeted search alike.
            assert 9.5 <= wall_deadline.clamp_search_timeout(30.0) <= 10.0
            assert 9.5 <= wall_deadline.clamp_search_timeout(None) <= 10.0
            # A C++ "0 = no deadline" launch inside the call is bounded too.
            assert 9.5 <= wall_deadline.clamp_search_wall(0.0) <= 10.0
            # An absolute search deadline never starts past the wall.
            far = wall_deadline.clamp_search_wall_deadline(t0 + 500.0)
            assert far is not None and t0 + 9.5 <= far <= t0 + 10.0
            bare = wall_deadline.clamp_search_wall_deadline(None)
            assert bare == far
            # ... and an earlier deadline of the search's own is kept.
            assert wall_deadline.clamp_search_wall_deadline(t0 + 1.0) == t0 + 1.0

    def test_wall_is_released_on_exit_even_on_error(self):
        with pytest.raises(RuntimeError):
            with wall_deadline.search_wall(3.0):
                assert wall_deadline.search_wall_remaining() is not None
                raise RuntimeError("boom")
        assert wall_deadline.search_wall_remaining() is None

    def test_nested_wall_never_loosens_the_outer_one(self):
        with wall_deadline.search_wall(5.0):
            with wall_deadline.search_wall(50.0):
                assert 4.5 <= wall_deadline.search_wall_remaining() <= 5.0
            with wall_deadline.search_wall(2.0):
                assert 1.5 <= wall_deadline.search_wall_remaining() <= 2.0
            assert 4.5 <= wall_deadline.search_wall_remaining() <= 5.0
        assert wall_deadline.search_wall_remaining() is None

    def test_spent_wall_leaves_the_minimum_search_budget(self):
        with wall_deadline.search_wall(0.0):
            assert wall_deadline.clamp_search_timeout(30.0) == _MIN
            assert wall_deadline.clamp_search_wall(0.0) == _MIN

    def test_excursion_deadline_and_wall_take_the_tighter(self):
        with wall_deadline.deadline(100.0):
            with wall_deadline.search_wall(3.0):
                assert 2.5 <= wall_deadline.clamp_search_timeout(500.0) <= 3.0
            assert 99.0 <= wall_deadline.clamp_search_timeout(500.0) <= 100.0
        with wall_deadline.search_wall(50.0):
            with wall_deadline.deadline(2.0):
                assert 1.5 <= wall_deadline.clamp_search_timeout(500.0) <= 2.0

    def test_wall_is_not_an_excursion_deadline(self):
        # Only the search choke points read the wall: the excursion helpers
        # that pure-Python stages poll never see it, so binding one promises
        # nothing about the result (no ``abandon`` contract).
        with wall_deadline.search_wall(0.0):
            assert wall_deadline.active() is False
            assert wall_deadline.remaining() is None
            assert wall_deadline.expired() is False
            assert wall_deadline.abandon("x") is False

    def test_suspended_hides_the_wall(self):
        with wall_deadline.search_wall(5.0):
            with wall_deadline.suspended():
                assert wall_deadline.search_wall_remaining() is None
                assert wall_deadline.clamp_search_timeout(30.0) == 30.0
            assert wall_deadline.search_wall_remaining() is not None

    def test_wall_is_per_thread(self):
        # The region-parallel initial pass routes nets on worker threads:
        # one thread's wall must neither leak into nor be hidden by another's.
        seen: dict[str, float | None] = {}

        def worker() -> None:
            seen["inherited"] = wall_deadline.search_wall_remaining()
            with wall_deadline.search_wall(20.0):
                seen["own"] = wall_deadline.search_wall_remaining()

        with wall_deadline.search_wall(5.0):
            thread = threading.Thread(target=worker)
            thread.start()
            thread.join()
            assert 4.0 <= wall_deadline.search_wall_remaining() <= 5.0
        assert seen["inherited"] is None
        assert seen["own"] is not None and 19.0 <= seen["own"] <= 20.0


class _Clock:
    """``time.time()`` returns ``self.now`` without auto-advancing; every other
    attribute of the real ``time`` module (``monotonic`` & co.) passes through."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def __getattr__(self, name: str):
        return getattr(time, name)


def _three_net_router() -> Autorouter:
    """Three two-pad nets on a 20x20 board, each trivially routable."""
    ar = Autorouter(width=20.0, height=20.0)
    for idx, y in enumerate((2.0, 10.0, 18.0), start=1):
        ar.add_component(
            f"R{idx}",
            [
                {"number": "1", "x": 2.0, "y": y, "net": idx, "net_name": f"NET{idx}"},
                {"number": "2", "x": 18.0, "y": y, "net": idx, "net_name": f"NET{idx}"},
            ],
        )
    return ar


class TestInitialPassBudgetHandedToNets:
    """Each initial-pass net receives a cap and a wall derived from the time left."""

    def _run(
        self, clock_cost: float, route_kwargs: dict, *, arm_expansion_cap: bool = False
    ) -> list[tuple[float | None, float | None]]:
        """Drive ``route_all_negotiated``; each net ``costs`` ``clock_cost``
        seconds of stage time (never more than the cap it was handed), exactly
        as a deadline-respecting search behaves.  Returns ``(cap, wall left)``
        as each initial-pass net saw them at entry."""
        ar = _three_net_router()
        if arm_expansion_cap:
            ar._max_search_iterations = 50_000
        clock = _Clock()
        seen: list[tuple[float | None, float | None]] = []
        orig = ar._route_net_negotiated

        def recording_net(net, present_factor, per_net_timeout=None, **_kw):
            seen.append((per_net_timeout, wall_deadline.search_wall_remaining()))
            cost = clock_cost
            if per_net_timeout is not None:
                cost = min(cost, per_net_timeout)
            clock.now += cost
            return orig(net, present_factor, per_net_timeout=per_net_timeout)

        ar._route_net_negotiated = recording_net  # type: ignore[method-assign]
        with patch("kicad_tools.router.core.time.time", clock):
            ar.route_all_negotiated(adaptive=False, perturbation=False, **route_kwargs)
        # Three nets: the first three calls are the initial pass.
        return seen[:3]

    def test_cap_and_wall_shrink_with_the_stage_time_left(self):
        # 24 s stage, 30 s standing cap, each net spends 8 s: the nets start
        # with 24 / 16 / 8 s left and receive exactly that as cap and wall.
        seen = self._run(8.0, {"timeout": 24.0, "per_net_timeout": 30.0})
        assert [cap for cap, _ in seen] == [24.0, 16.0, 8.0]
        for (_, wall), expected in zip(seen, (24.0, 16.0, 8.0), strict=True):
            assert wall is not None, "an initial-pass net must run under a search wall"
            assert expected - 0.5 <= wall <= expected

    def test_wall_is_the_floor_once_the_stage_is_nearly_spent(self):
        # 7 s stage: net 1 gets 7 s, the next two start with 5 s / 3 s left.
        # The cap stays usable via the floor rather than shrinking to a sliver.
        seen = self._run(2.0, {"timeout": 7.0, "per_net_timeout": 30.0})
        assert [cap for cap, _ in seen] == [7.0, PER_NET_CAP_FLOOR_S, PER_NET_CAP_FLOOR_S]
        walls = [wall for _, wall in seen]
        assert all(wall is not None for wall in walls)
        assert walls[0] is not None and 6.5 <= walls[0] <= 7.0
        assert all(PER_NET_CAP_FLOOR_S - 0.5 <= w <= PER_NET_CAP_FLOOR_S for w in walls[1:])

    def test_explicit_tighter_cap_is_not_loosened(self):
        seen = self._run(1.0, {"timeout": 60.0, "per_net_timeout": 3.0})
        assert [cap for cap, _ in seen] == [3.0, 3.0, 3.0]
        for (_, wall), expected in zip(seen, (60.0, 59.0, 58.0), strict=True):
            assert wall is not None and expected - 0.5 <= wall <= expected

    @pytest.mark.parametrize(("stage_timeout", "expected_cap"), [(300.0, 30.0), (40.0, 5.0)])
    @pytest.mark.parametrize("region_parallel", [False, True])
    def test_derived_standing_cap_still_binds_between_floor_and_deadline(
        self, stage_timeout, expected_cap, region_parallel
    ):
        seen = self._run(
            1.0,
            {
                "timeout": stage_timeout,
                "region_parallel": region_parallel,
                "region_parallel_min_nets_per_region": 0,
            },
        )
        assert [cap for cap, _ in seen] == [expected_cap] * 3
        for elapsed, (_, wall) in enumerate(seen):
            expected = stage_timeout - elapsed
            assert wall is not None and expected - 0.5 <= wall <= expected

    def test_no_stage_budget_hands_no_wall(self):
        # ``timeout=None`` is the legacy unbudgeted stage: the standing cap
        # passes through and nothing is bound.
        seen = self._run(1.0, {"timeout": None, "per_net_timeout": 30.0})
        assert seen == [(30.0, None), (30.0, None), (30.0, None)]

    @pytest.mark.parametrize("deterministic_rescue", [False, True])
    @pytest.mark.parametrize("region_parallel", [False, True])
    def test_iteration_bounded_initial_pass_has_no_wall(
        self, deterministic_rescue, region_parallel
    ):
        seen = self._run(
            1.0,
            {
                "timeout": 60.0,
                "deterministic_rescue": deterministic_rescue,
                "region_parallel": region_parallel,
                "region_parallel_min_nets_per_region": 0,
            },
            arm_expansion_cap=True,
        )
        assert seen == [(None, None), (None, None), (None, None)]

    def test_wall_is_released_after_the_net_returns(self):
        seen = self._run(1.0, {"timeout": 60.0, "per_net_timeout": 30.0})
        assert all(wall is not None for _, wall in seen)
        assert wall_deadline.search_wall_remaining() is None


def _band_wall_fixture() -> tuple[Router, object, object]:
    """The #9019 own-net slab: every planar crossing steps through the slit
    band the gate refuses, so a failed gated search retries once gate-off."""
    rules = _rules(EDGE)
    grid = RoutingGrid(width=12.0, height=6.0, rules=rules, layer_stack=_single_layer_stack())
    a, b = _pad(2.0, 3.0), _pad(10.0, 3.0)
    for p in (a, b, _pad(6.0, 3.0, w=0.6, h=7.0)):
        grid.add_pad(p)
    return Router(grid, rules, diagonal_routing=True), a, b


def _cpp_launch_budgets() -> list[float]:
    """Wall budgets the C++ wrapper hands its native search on every launch
    (the first search and each fresh retry) for one ``route()`` call whose
    native searches all end ``FAILURE_NO_PATH`` with one band refusal.

    The real native pathfinder is wrapped so the outcome is injected, and the
    Python fallback is stubbed out, so the result is machine-independent.
    ``timeout_s`` is ``route_resumable``'s 19th positional argument.
    """
    router, a, b = _band_wall_fixture()
    cpp = CppPathfinder(CppGrid.from_routing_grid(router.grid), router.rules)
    impl = cpp._impl
    launches: list[float] = []

    class NoPathImpl:
        def __getattr__(self, name):
            return getattr(impl, name)

        def route_resumable(self, *args, **kwargs):
            launches.append(args[18])
            return SimpleNamespace(success=False, failure_reason=int(router_cpp.FAILURE_NO_PATH))

        def own_net_band_rejects(self) -> int:
            return 1

    cpp._impl = NoPathImpl()  # type: ignore[assignment]
    cpp._try_python_fallback = lambda *args, **kwargs: None  # type: ignore[method-assign]
    assert cpp.route(a, b, per_net_timeout=30.0) is None
    return launches


class TestBandRetryUnderTheWall:
    """The gate-off retry (#9019) is a second search, not a second budget."""

    def _searches_under_fake_impl(self, monkeypatch) -> list[tuple[float | None, float | None]]:
        """Run one ``route()`` whose two fake searches both exhaust; return
        ``(per_net_timeout, wall left)`` as each search saw them at entry."""
        router, a, b = _band_wall_fixture()
        calls: list[tuple[float | None, float | None]] = []

        def fake_route_impl(*args, **kwargs):
            calls.append((kwargs.get("per_net_timeout"), wall_deadline.search_wall_remaining()))
            if len(calls) == 1:
                router._own_net_band_refusals += 1  # the gate DID refuse a step ...
            router.last_route_deadline_hit = False  # ... but the budget did not fire
            return None

        monkeypatch.setattr(router, "_route_impl", fake_route_impl)
        assert router.route(a, b, per_net_timeout=30.0) is None
        return calls

    def test_both_searches_run_under_one_wall(self, monkeypatch):
        with wall_deadline.search_wall(7.0):
            calls = self._searches_under_fake_impl(monkeypatch)
        assert len(calls) == 2, "ordinary no-path exhaustion retries gate-off exactly once"
        first_wall = calls[0][1]
        assert first_wall is not None and 6.5 <= first_wall <= 7.0
        for budget, wall in calls:
            assert wall is not None, "each search must see the net's wall"
            assert wall <= first_wall, "the retry must not reset the wall"
            # The entry clamp hands both searches the same budget argument;
            # it is the absolute wall that keeps the second from a fresh copy.
            assert 6.5 <= budget <= 7.0

    def test_without_a_wall_the_retry_keeps_its_legacy_budget(self, monkeypatch):
        # No stage bound in force: the retry's fresh copy of the cap is the
        # pre-#11860 behaviour and is left alone.
        calls = self._searches_under_fake_impl(monkeypatch)
        assert len(calls) == 2
        assert calls == [(30.0, None), (30.0, None)]

    def test_generous_wall_keeps_the_rescue(self):
        # Real searches: under a wall that does not bind, the gate-off retry
        # still keeps the connection exactly as without one.
        router, a, b = _band_wall_fixture()
        with wall_deadline.search_wall(60.0):
            route = router.route(a, b, per_net_timeout=30.0)
        assert route is not None
        assert router._own_net_band_fallbacks == 1

    @pytest.mark.requires_router_cpp
    def test_cpp_fresh_searches_are_clamped_to_the_wall(self):
        # The C++ wrapper launches each retry (slit-band, escape fence) on a
        # fresh copy of the entry budget; under a wall every launch is
        # clamped instead.
        with wall_deadline.search_wall(5.0):
            launches = _cpp_launch_budgets()
        assert len(launches) == 2, "a gate-refused no-path search retries once gate-off"
        assert all(0.0 < launched <= 5.0 for launched in launches), launches
        assert launches[1] <= launches[0], "the retry must not start on a fresh budget"

    @pytest.mark.requires_router_cpp
    def test_cpp_launch_charges_grid_setup_to_the_wall(self, monkeypatch):
        clock = _Clock()
        monkeypatch.setattr(wall_deadline, "time", SimpleNamespace(monotonic=clock))
        sync = CppPathfinder._sync_stored_routes

        def timed_sync(self, grid):
            sync(self, grid)
            clock.now += 4.0

        monkeypatch.setattr(CppPathfinder, "_sync_stored_routes", timed_sync)
        with wall_deadline.search_wall(5.0):
            assert _cpp_launch_budgets() == [1.0, _MIN]

    @pytest.mark.requires_router_cpp
    def test_cpp_fresh_searches_keep_their_budget_without_a_wall(self):
        assert _cpp_launch_budgets() == [30.0, 30.0]


class TestSearchWallBoundsEscapeMultiplier:
    """``_ESCAPE_HINT_DEADLINE_MULT`` (3x) never widens a bound search wall."""

    def _corner_router(self, monkeypatch) -> tuple[Router, object, object]:
        """The board-04 NRST corner-flanked pad with the 3x multiplier forced on."""
        grid = _make_grid()
        router = Router(grid, grid.rules)
        target = _make_lqfp_west_corner_geometry(grid)
        dest = _make_pad(x=18.0, y=10.0, net=target.net, net_name="NRST", ref="J1", pin="5")
        grid.add_pad(dest)
        # Force the corner-flank predicate so the multiplier is in play whatever
        # the synthetic grid build decides.
        monkeypatch.setattr(router, "_detect_escape_hint", lambda pad, layers: (-1, 0))
        return router, target, dest

    def test_multiplied_deadline_is_clamped_to_the_wall(self, monkeypatch):
        router, target, dest = self._corner_router(monkeypatch)
        t0 = time.monotonic()
        with wall_deadline.search_wall(2.0):
            route = router.route(target, dest, per_net_timeout=60.0)
        elapsed = time.monotonic() - t0

        # 3 x 60 s without the wall; the wall is absolute.
        assert router.last_route_deadline is not None
        assert router.last_route_deadline <= t0 + 2.0 + 0.25
        assert router.last_route_deadline_hit is True
        assert route is None
        # The search would keep going for seconds past the wall otherwise.
        assert elapsed < 15.0

    def test_without_a_wall_the_multiplier_still_extends_the_budget(self, monkeypatch):
        router, target, dest = self._corner_router(monkeypatch)
        t0 = time.monotonic()
        route = router.route(target, dest, per_net_timeout=60.0)

        # Unchanged behaviour for an unbudgeted stage: the corner-flanked net
        # keeps its 3x allowance.
        assert router.last_route_deadline is not None
        assert router.last_route_deadline >= t0 + 3 * 60.0 - 1.0
        assert route is not None

    def test_unbudgeted_search_takes_the_wall(self, monkeypatch):
        # ``per_net_timeout=None`` (the C++ "0 = no deadline" convention) is
        # unbounded -- except under a bound wall.
        router, target, dest = self._corner_router(monkeypatch)
        t0 = time.monotonic()
        with wall_deadline.search_wall(1.0):
            assert router.route(target, dest, per_net_timeout=None) is None
        assert router.last_route_deadline is not None
        assert router.last_route_deadline <= t0 + 1.0 + 0.25
        assert router.last_route_deadline_hit is True


def test_band_retry_log_line_is_unchanged_under_a_wall(caplog) -> None:
    """The retry is still counted and logged under a bound wall."""
    router, a, b = _band_wall_fixture()
    with caplog.at_level(logging.INFO, logger="kicad_tools.router.pathfinder"):
        with wall_deadline.search_wall(60.0):
            assert router.route(a, b, per_net_timeout=30.0) is not None
    assert router._own_net_band_fallbacks == 1
    assert any("gate suspended" in r.message for r in caplog.records)
