"""One exhaustive lattice search cannot spend the whole netset budget (#11966).

On the 280-link dense fixture four A* searches took 323 s of a 496 s
negotiation deadline and 176 links were never reached.  ``--per-net-timeout``
was pooled into one netset deadline, so nothing capped a single search.

Every search of a negotiation round is now capped at the fair share of the
time left over the round's connections, doubling each round.  A search cut by
the cap is declined ``search-budget`` -- apart from the netset's own
``deadline-exceeded`` -- and comes back next round with more time.  The
deadline, the default clearance and the DRC rules are unchanged.

Under ``--route-engine lattice`` the adaptive grid's Phase 1 (pad escape) is
skipped too: the lattice cannot see grid stubs (#4271), the stubs were never
written, and on the fixture the escape search alone cost 35 s.
"""

from __future__ import annotations

import re
from pathlib import Path
from unittest.mock import patch

from kicad_tools.cli import route_cmd
from kicad_tools.router.adaptive_grid import AdaptiveGridRouter
from kicad_tools.router.core import Autorouter
from kicad_tools.router.io import FineZone, MultiResolutionGridPlan
from kicad_tools.router.lattice import pathfinder
from kicad_tools.router.lattice.pathfinder import LatticePathfinder
from kicad_tools.router.lattice.round_cap import lattice_open_summary
from tests.test_route_finishing_time_limit_11962 import _lattice_route

# ---------------------------------------------------------------------------
# The report
# ---------------------------------------------------------------------------


def test_open_summary_counts_a_cap_cut_apart_from_a_deadline_cut():
    reasons = {
        (1, 0): "deadline-exceeded",
        (2, 0): "no-path",
        (3, 0): "deadline-exceeded",
        (4, 0): "search-budget",
        (5, 0): "search-budget",
    }
    text = lattice_open_summary(reasons, {(2, 0), (3, 0), (4, 0), (5, 0)})
    assert "open: 5 connection(s) -- 1 never attempted before the deadline" in text
    assert "1 searched and declined" in text
    assert "1 cut by the deadline without a verdict" in text
    assert "2 cut by the per-search cap without a verdict" in text


# ---------------------------------------------------------------------------
# The A* loop
# ---------------------------------------------------------------------------


def _record_searches(monkeypatch, *, cut_calls: set[int] = frozenset()):
    """Wrap ``_route_search``: record ``(cap seen, reason)`` per call.

    A call whose index is in ``cut_calls`` runs with an already-expired
    per-search cap while the negotiation deadline is still far away -- the
    situation of one exhaustive search on a dense board.
    """
    monkeypatch.setattr(pathfinder, "_SEARCH_DEADLINE_CHECK_POPS", 1)
    original = LatticePathfinder._route_search
    seen: list[tuple[float | None, str | None]] = []

    def recording(self, *args, **kwargs):
        cap = self._search_cap_s
        if len(seen) in cut_calls:
            self._search_cap_s = -1.0
        try:
            result, reason = original(self, *args, **kwargs)
        finally:
            self._search_cap_s = cap
        seen.append((cap, reason))
        return result, reason

    monkeypatch.setattr(LatticePathfinder, "_route_search", recording)
    return seen


def test_a_search_past_the_cap_declines_search_budget_not_deadline(tmp_path, monkeypatch, capsys):
    """The A* loop tells the per-search cap from the netset deadline."""
    seen = _record_searches(monkeypatch, cut_calls=frozenset(range(1000)))
    _lattice_route(tmp_path, "--timeout", "300")
    assert seen, "no search ran"
    assert {reason for _cap, reason in seen} == {"search-budget"}
    assert all(cap is not None and cap > 0 for cap, _reason in seen)
    # Twelve rounds of two links, and no demand probe for a cap-cut link.
    assert len(seen) == 24
    out = capsys.readouterr().out
    assert "Lattice round 1/12: 0/2 connections routed, 2 cut by the per-search cap" in out
    assert "Lattice negotiation: 0/2 connections" in out
    assert "decline[search-budget]: 2 connection(s) on 2 net(s)" in out
    assert "decline[deadline-exceeded]" not in out


def test_a_cut_search_comes_back_next_round_with_a_larger_cap(tmp_path, monkeypatch, capsys):
    """Round 1 cuts one search; round 2, with twice the cap, routes it."""
    seen = _record_searches(monkeypatch, cut_calls={0})
    _lattice_route(tmp_path, "--timeout", "300")
    assert seen[0][1] == "search-budget"
    assert any(reason == "ok" for _cap, reason in seen[1:]), "the cut search was never retried"
    first_cap = seen[0][0]
    later_caps = [cap for cap, _reason in seen[1:] if cap is not None]
    assert first_cap is not None and later_caps
    assert max(later_caps) > 1.5 * first_cap, "the cap must grow between rounds"
    # Two rounds of two links and nothing else: a cap-cut link's empty-board
    # demand probe is skipped (it would be cut at the same cap).
    assert [reason for _cap, reason in seen] == ["search-budget", "ok", "ok", "ok"]
    out = capsys.readouterr().out
    assert "Lattice round 1/12: 1/2 connections routed, 1 cut by the per-search cap" in out
    assert "Lattice round 2/12: 2/2 connections routed" in out
    assert "Lattice negotiation: 2/2 connections" in out
    assert "decline[search-budget]" not in out


def test_the_cap_is_the_fair_share_of_the_deadline_and_lifts_afterwards(
    tmp_path, monkeypatch, capsys
):
    """With a deadline every search sees a cap; without one none does."""
    seen = _record_searches(monkeypatch)
    _lattice_route(tmp_path, "--timeout", "300")
    assert seen and all(cap is not None for cap, _reason in seen)
    # 300 s over 2 connections: the first round's cap is the fair share.
    assert all(0 < cap <= 150.0 + 1.0 for cap, _reason in seen)
    out = capsys.readouterr().out
    assert re.search(
        r"Per-search cap: \d+\.\ds in round 1 \(the deadline's fair share over 2 "
        r"connection\(s\)\), x2 each round",
        out,
    )
    assert "cut by the per-search cap" not in out
    assert "Lattice negotiation: 2/2 connections" in out

    seen.clear()
    # Neither bound: no deadline, so no cap -- the pre-#11966 unbudgeted loop.
    _lattice_route(tmp_path, "--per-net-timeout", "0")
    assert seen and all(cap is None for cap, _reason in seen)
    assert "Per-search cap" not in capsys.readouterr().out


def test_a_cap_cut_is_not_repaired_as_a_near_miss(tmp_path, monkeypatch, capsys):
    """A cut search has no corridor to hand its link; no repair runs for it."""
    repairs: list[int] = []
    original = LatticePathfinder._repair_near_miss

    def counting(self, failed, *args, **kwargs):
        repairs.append(len(failed))
        return original(self, failed, *args, **kwargs)

    monkeypatch.setattr(LatticePathfinder, "_repair_near_miss", counting)
    _record_searches(monkeypatch, cut_calls={0})
    _lattice_route(tmp_path, "--timeout", "300")
    assert repairs == []
    assert "Lattice completion repair" not in capsys.readouterr().out


# ---------------------------------------------------------------------------
# The adaptive grid under the lattice engine
# ---------------------------------------------------------------------------


def _plan() -> MultiResolutionGridPlan:
    zone = FineZone(ref="U1", x_min=0.0, y_min=0.0, x_max=10.0, y_max=10.0, resolution=0.05)
    return MultiResolutionGridPlan(
        coarse_resolution=0.1,
        fine_zones=[zone],
        total_cell_estimate=1000,
        uniform_fallback=0.1,
    )


def _run_lattice(pcb: Path, tmp_path: Path, *, extra: list[str] | None = None):
    calls: list[str] = []

    def _adaptive(self, *args, **kwargs):
        calls.append("route_adaptive")
        raise RuntimeError("stub: stop after branch selection")

    def _route_all(self, *args, **kwargs):
        calls.append("route_all")
        return []

    with (
        patch("kicad_tools.router.io.compute_multi_resolution_plan", return_value=_plan()),
        patch.object(AdaptiveGridRouter, "route_adaptive", _adaptive),
        patch.object(AdaptiveGridRouter, "preview_phase1", _adaptive),
        patch.object(Autorouter, "route_all", _route_all),
    ):
        route_cmd.main(
            [
                str(pcb),
                "-o",
                str(tmp_path / "routed.kicad_pcb"),
                "--grid",
                "auto",
                "--route-engine",
                "lattice",
                "--strategy",
                "basic",
                "--layers",
                "2",
                "--no-auto-layers",
                "--no-cache",
                "--skip-drc",
                "--allow-unsafe-grid",
                "--force",
                *(extra or []),
            ]
        )
    return calls


def test_lattice_skips_the_adaptive_phase1(routing_test_pcb, tmp_path, capsys):
    """A multi-resolution plan under the lattice engine runs no grid pad escape."""
    calls = _run_lattice(routing_test_pcb, tmp_path)
    assert calls == ["route_all"]
    out = capsys.readouterr().out
    assert "Using adaptive multi-resolution grid strategy" not in out
    assert "pads escaped" not in out
    assert (
        "Adaptive grid Phase 1 (pad escape) skipped for --route-engine lattice: pads are "
        "reached by exact geometry, and the lattice cannot see grid escape stubs (#11966)" in out
    )
