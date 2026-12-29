"""One exhaustive lattice search cannot spend the whole netset budget (#11966).

On the 280-link dense fixture four A* searches took 323 s of a 496 s
negotiation deadline and 176 links were never reached.  ``--per-net-timeout``
was pooled into one netset deadline, so nothing capped a single search.

Every search of a negotiation round is now capped at the fair share of the
time left over the round's connections, doubling each round.  A search cut by
the cap is declined ``search-budget`` -- apart from the netset's own
``deadline-exceeded`` -- and comes back next round with more time.  The
deadline, the default clearance and the DRC rules are unchanged.
"""

from __future__ import annotations

import re
from types import SimpleNamespace

from kicad_tools.cli import route_cmd
from kicad_tools.router.lattice import pathfinder
from kicad_tools.router.lattice.pathfinder import LatticePathfinder
from kicad_tools.router.lattice.round_cap import lattice_open_summary
from kicad_tools.router.partial_rescue import UnroutableLink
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
# The --complete link report
# ---------------------------------------------------------------------------


def test_complete_report_flags_a_cap_cut_link_as_budget_cut(tmp_path, capsys):
    """A cap-cut link is not reported as declined on its merits."""
    reasons = {(1, 0): "search-budget", (2, 0): "deadline-exceeded", (3, 0): "no-path"}
    router = SimpleNamespace(
        _lattice_negotiation_stats=SimpleNamespace(
            deadline_hit=False, elapsed_s=1.0, budget_s=30.0
        ),
        _lattice_failure_reasons=reasons,
        _lattice_connection_endpoints={},
        _lattice_attempted_keys=frozenset(reasons),
        net_names={1: "A", 2: "B", 3: "C"},
    )
    report = route_cmd._build_complete_link_report(router, tmp_path / "x.kicad_pcb")
    assert report is not None
    links = {entry["reason"]: entry for entry in report["unroutable_links"]}
    assert links["search-budget"]["budget_cut"] is True
    assert links["search-budget"]["deadline_hit"] is False
    assert links["deadline-exceeded"]["budget_cut"] is True
    assert links["no-path"]["budget_cut"] is False
    assert UnroutableLink.from_report_entry(links["search-budget"]).budget_cut is True

    route_cmd._print_complete_link_report(report)
    assert capsys.readouterr().out.count("cut by the per-search cap") == 1
