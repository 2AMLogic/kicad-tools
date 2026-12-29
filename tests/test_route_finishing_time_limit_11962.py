"""A lattice run cut by ``--timeout`` still finishes and says what is left (#11962).

On the dense synthetic board the run was killed by the supervisor inside the
KiCad oracle completion of the pour nets: the loop's cost estimate (one DRC)
let it start an attempt that ran for over two minutes, and nothing
interrupted it.  The post-route DRC had the same hole (its estimate is 0 when
no zone fill was measured).  Both stages are now interrupted at the budget.

The other half is what the run prints: routed/total per negotiation round,
and which open connections were never searched.
"""

from __future__ import annotations

import argparse
import importlib.util
import subprocess
import sys
import time
from pathlib import Path

import pytest

from kicad_tools.cli import route_cmd
from kicad_tools.router.hard_limit import HardTimeLimit, hard_time_limit
from kicad_tools.router.lattice.round_cap import lattice_open_summary
from tests.test_cli_route_complete_4471 import STRANDED_BOARD

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX thread signals")

#: How long a stubbed stage would run if nothing interrupted it.
_OVERRUN_S = 40.0
#: Generous for a loaded CI host, far under ``_OVERRUN_S``.
_PROMPT_S = 20.0


# ---------------------------------------------------------------------------
# hard_time_limit
# ---------------------------------------------------------------------------


def test_hard_time_limit_kills_a_blocking_subprocess():
    started = time.monotonic()
    with pytest.raises(HardTimeLimit), hard_time_limit(0.5):
        subprocess.run(
            [sys.executable, "-c", f"import time; time.sleep({_OVERRUN_S})"], check=False
        )
    assert time.monotonic() - started < _PROMPT_S


def test_hard_time_limit_is_not_swallowed_by_except_exception():
    with pytest.raises(HardTimeLimit), hard_time_limit(0.1):
        try:
            time.sleep(_OVERRUN_S)
        except Exception:  # pragma: no cover - must not be reached
            pytest.fail("advisory handler swallowed the time limit")


def test_hard_time_limit_unbounded_nested_and_spent():
    with hard_time_limit(None):
        pass
    with pytest.raises(HardTimeLimit), hard_time_limit(0.0):
        pytest.fail("a spent budget must not run the block")
    # An inner limit leaves the outer bound standing, and nothing fires late.
    with hard_time_limit(30.0), hard_time_limit(0.05):
        time.sleep(0.2)
    with hard_time_limit(0.2):
        pass
    time.sleep(0.4)


# ---------------------------------------------------------------------------
# The two finishing stages
# ---------------------------------------------------------------------------


@pytest.fixture
def pour_board(tmp_path: Path) -> Path:
    """A routed board with a GND pour, so the oracle stage has a plane net."""
    pcb = tmp_path / "pour.kicad_pcb"
    zone = (
        '  (zone (net 1) (net_name "GND") (layer "B.Cu") (hatch edge 0.5)\n'
        "    (connect_pads (clearance 0.2)) (min_thickness 0.2) (fill)\n"
        "    (polygon (pts (xy 0 0) (xy 5 0) (xy 5 5) (xy 0 5))))\n)\n"
    )
    body = STRANDED_BOARD.rstrip()
    assert body.endswith(")")
    pcb.write_text(body[:-1].replace('(net 1 "NET1")', '(net 1 "GND")') + zone)
    return pcb


def test_oracle_stage_overrun_is_cut_at_the_timeout(pour_board, monkeypatch, capsys):
    """A closer attempt that outlives ``--timeout`` is interrupted and undone."""
    from kicad_tools.cli import runner
    from kicad_tools.drc.geometric import GeometricDRCResult
    from kicad_tools.drc.violation import DRCViolation, Location, Severity, ViolationType
    from kicad_tools.router import oracle_completion

    original = pour_board.read_bytes()
    link = DRCViolation(
        type=ViolationType.UNCONNECTED_ITEMS,
        type_str="unconnected_items",
        severity=Severity.ERROR,
        message="Missing connection between items",
        locations=[Location(1.0, 1.0), Location(0.0, 0.0)],
        items=["Pad 1 [GND] of R1 on F.Cu", "Zone [GND] on B.Cu"],
    )

    def oracle(_path):
        return GeometricDRCResult(ran=True, unconnected_items=[link])

    def slow_closer(self, pcb_path, links, banned):
        pcb_path.write_text("half-written")
        time.sleep(_OVERRUN_S)
        raise AssertionError("the closer ran past --timeout")

    monkeypatch.setattr(runner, "find_kicad_cli", lambda: Path("/usr/bin/kicad-cli"))
    monkeypatch.setattr(route_cmd, "_make_pour_oracle", lambda _args: oracle)
    monkeypatch.setattr(oracle_completion.PourLinkCloser, "__call__", slow_closer)

    budget = route_cmd._FINISHING_EXIT_MARGIN_SEC + 2.0
    args = argparse.Namespace(_wall_clock_deadline=time.monotonic() + budget)
    started = time.monotonic()
    left_open = route_cmd._run_pour_oracle_stage(pour_board, args=args)

    assert time.monotonic() - started < _PROMPT_S
    assert pour_board.read_bytes() == original, "the interrupted attempt must be undone"
    assert left_open == 1
    assert args._pour_completion_cut_by_timeout is True
    assert args._pour_connectivity_verified is False
    assert "deadline: interrupted a running call" in capsys.readouterr().out


def test_post_route_drc_overrun_reports_skipped(tmp_path, monkeypatch, capsys):
    """A DRC with no cost estimate that outlives ``--timeout`` is SKIPPED."""
    from kicad_tools.validate import DRCChecker

    pcb = tmp_path / "routed.kicad_pcb"
    pcb.write_text(STRANDED_BOARD)

    def slow_check(self):
        time.sleep(_OVERRUN_S)
        raise AssertionError("DRC ran past --timeout")

    monkeypatch.setattr(DRCChecker, "check_all", slow_check)

    started = time.monotonic()
    verdict = route_cmd.run_post_route_drc(pcb, "jlcpcb", 2, time_left=4.0)

    assert time.monotonic() - started < _PROMPT_S
    assert verdict == route_cmd.DRC_SKIPPED_FOR_TIME
    out = capsys.readouterr().out
    assert "SKIPPED: DRC did not finish within --timeout" in out
    assert "UNVERIFIED" in out


def test_oracle_limit_holds_back_the_drc_the_run_still_owes():
    def args(left: float, fill: float) -> argparse.Namespace:
        deadline = time.monotonic() + route_cmd._FINISHING_EXIT_MARGIN_SEC + left
        return argparse.Namespace(_wall_clock_deadline=deadline, _zone_fill_seconds=fill)

    assert route_cmd._oracle_hard_limit(argparse.Namespace()) is None
    # 100 s left, a 20 s zone fill: 30 s of DRC plus the exit margin are kept.
    assert route_cmd._oracle_hard_limit(args(100.0, 20.0)) == pytest.approx(60.0, abs=1.0)
    # What is owed never takes more than half of what is left.
    assert route_cmd._oracle_hard_limit(args(20.0, 60.0)) == pytest.approx(10.0, abs=1.0)


# ---------------------------------------------------------------------------
# What the run prints
# ---------------------------------------------------------------------------


def _lattice_route(tmp_path: Path, *extra: str) -> None:
    board = tmp_path / "in.kicad_pcb"
    board.write_text(STRANDED_BOARD)
    route_cmd._in_process_main(
        [
            str(board),
            "-o",
            str(tmp_path / "out.kicad_pcb"),
            "--route-engine",
            "lattice",
            "--strategy",
            "basic",
            "--layers",
            "2",
            "--no-cache",
            "--no-preserve-existing",
            *extra,
        ]
    )


def test_each_negotiation_round_reports_routed_of_total(tmp_path, capsys):
    _lattice_route(tmp_path)
    out = capsys.readouterr().out
    assert "Lattice round 1/12: 2/2 connections routed (" in out
    assert "s elapsed)" in out
    assert out.index("Lattice round 1/12") < out.index("Lattice negotiation: 2/2")


def test_a_long_round_reports_before_it_ends(tmp_path, capsys, monkeypatch):
    from kicad_tools.router.lattice.pathfinder import LatticePathfinder

    original = LatticePathfinder.route_netset

    def chatty(self, connections, **kwargs):
        self.progress_interval_s = 0.0
        return original(self, connections, **kwargs)

    monkeypatch.setattr(LatticePathfinder, "route_netset", chatty)
    _lattice_route(tmp_path)
    assert "Lattice progress, round 1/12: 1/2 connections routed, 1/2 searched" in (
        capsys.readouterr().out
    )


def test_deadline_run_says_which_links_were_never_searched(tmp_path, capsys):
    _lattice_route(tmp_path, "--timeout", "0.001")
    out = capsys.readouterr().out
    assert "decline[deadline-exceeded]" in out
    assert (
        "open: 2 connection(s) -- 2 never attempted before the deadline, 0 searched and declined"
    ) in out


def test_open_summary_separates_searched_from_unreached():
    reasons = {(1, 0): "deadline-exceeded", (2, 0): "no-path", (3, 0): "deadline-exceeded"}
    text = lattice_open_summary(reasons, {(2, 0), (3, 0)})
    assert "3 connection(s) -- 1 never attempted before the deadline" in text
    assert "1 searched and declined" in text
    assert "1 cut by the deadline without a verdict" in text


def test_one_long_search_is_cut_at_the_negotiation_deadline(tmp_path, monkeypatch, capsys):
    """The A* loop itself honors the deadline, not only the gaps between links."""
    from kicad_tools.router.lattice import pathfinder
    from kicad_tools.router.lattice.pathfinder import LatticePathfinder

    # The stranded board's searches are far shorter than the real interval.
    monkeypatch.setattr(pathfinder, "_SEARCH_DEADLINE_CHECK_POPS", 1)
    original = LatticePathfinder._route_search
    reasons: list[str] = []

    def search_after_the_deadline(self, *args, **kwargs):
        # The deadline passes while this search is already running.
        assert self._search_deadline is not None
        self._search_deadline = time.monotonic()
        result, reason = original(self, *args, **kwargs)
        reasons.append(reason)
        return result, reason

    monkeypatch.setattr(LatticePathfinder, "_route_search", search_after_the_deadline)
    _lattice_route(tmp_path, "--timeout", "300")
    assert "deadline-exceeded" in reasons
    assert "Lattice negotiation: 0/2 connections" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# The committed dense fixture
# ---------------------------------------------------------------------------


def test_dense_board_generator_is_seeded_and_at_the_reported_density():
    path = Path(__file__).parents[1] / "scripts" / "research" / "gen_dense_lattice_board.py"
    spec = importlib.util.spec_from_file_location("gen_dense_lattice_board", path)
    gen = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = gen
    spec.loader.exec_module(gen)

    parts = gen.build_board()
    assert gen.render(parts) == gen.render(gen.build_board())
    assert gen.render(parts) != gen.render(gen.build_board(seed=1))
    assert len(parts) == 300
    signal = {pad[5] for part in parts for pad in part.pads} - {"", gen.GND, gen.VCC}
    assert len(signal) == 240
    assert sum("LQFP-64" in p.footprint for p in parts) == 4
    assert sum("QFN-32" in p.footprint for p in parts) == 6
    assert sum("0402" in p.footprint for p in parts) == 290
