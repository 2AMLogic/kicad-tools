"""The lattice engine skips the adaptive grid's Phase 1 only (Issue #11978).

Phase 1 marks grid escape stubs the lattice cannot see (#4271).  Skipping it
by leaving the adaptive branch (#11966) also swapped the Phase 2 dispatch --
``route_all_with_diffpairs`` with no strategy loops ``route_net`` instead of
delegating to ``route_all`` -- and that, not the grid state, is what changed
board 07's copper.  So under ``--route-engine lattice`` the adaptive branch
and its Phase 2 call stay, and only the pad escape is switched off.

The ``kct route`` tests drive the real CLI and the real ``route_adaptive``,
stubbing the plan and the routing entry points.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from kicad_tools.cli import route_cmd
from kicad_tools.router.adaptive_grid import AdaptiveGridRouter
from kicad_tools.router.core import Autorouter
from kicad_tools.router.subgrid import SubGridRouter
from tests.test_route_adaptive_escape_precedence_6666 import _cell_state, _plan, _ssop_board

_LATTICE = ["--route-engine", "lattice", "--strategy", "basic"]
_GRID = ["--route-engine", "grid", "--strategy", "basic"]


def _run(pcb: Path, tmp_path: Path, argv: list[str]) -> list[str]:
    calls: list[str] = []

    def _phase1(self, pads):
        from kicad_tools.router.subgrid import SubGridResult

        calls.append("phase1")
        return SubGridResult(), [], {}

    def _escape_search(self, *args, **kwargs):
        calls.append("escape_search")
        raise AssertionError("no sub-grid escape search expected here")

    def _route_all(self, *args, **kwargs):
        calls.append("route_all")
        return []

    def _diffpairs(self, config, **kwargs):
        calls.append("route_all_with_diffpairs")
        strategy = kwargs.get("non_diffpair_strategy")
        if strategy is not None:
            calls.append("strategy")
            return strategy(), []
        return [], []

    with (
        patch("kicad_tools.router.io.compute_multi_resolution_plan", return_value=_plan()),
        patch.object(Autorouter, "detect_dense_packages", lambda self: []),
        patch.object(Autorouter, "route_all", _route_all),
        patch.object(Autorouter, "route_all_with_diffpairs", _diffpairs),
        patch.object(AdaptiveGridRouter, "_phase1_pad_escape", _phase1),
        patch.object(SubGridRouter, "generate_escape_segments", _escape_search),
    ):
        route_cmd.main(
            [
                str(pcb),
                "-o",
                str(tmp_path / "routed.kicad_pcb"),
                "--grid",
                "auto",
                "--layers",
                "2",
                "--no-auto-layers",
                "--no-cache",
                "--skip-drc",
                "--allow-unsafe-grid",
                "--force",
                # No --timeout: a finite budget runs the route in a supervised
                # worker process, where these in-process patches don't apply.
                *argv,
            ]
        )
    return calls


def test_lattice_skips_phase1(routing_test_pcb, tmp_path, capsys):
    calls = _run(routing_test_pcb, tmp_path, _LATTICE)
    out = capsys.readouterr().out
    assert "phase1" not in calls
    assert "escape_search" not in calls
    assert "route_all" in calls
    assert "Using adaptive multi-resolution grid strategy" in out
    assert "Phase 1 (pad escape) skipped for --route-engine lattice" in out
    assert "Phase 1 (pad escape): skipped" in out
    assert "sub-grid escape routing enabled" not in out


def test_lattice_diffpairs_keep_the_phase2_strategy(routing_test_pcb, tmp_path):
    """Non-pair nets still go through ``route_all``, not a bare ``route_net`` loop."""
    calls = _run(routing_test_pcb, tmp_path, [*_LATTICE, "--differential-pairs"])
    assert "phase1" not in calls
    first = calls.index("route_all_with_diffpairs")
    assert calls[first : first + 3] == ["route_all_with_diffpairs", "strategy", "route_all"]


def test_grid_engine_keeps_phase1(routing_test_pcb, tmp_path, capsys):
    calls = _run(routing_test_pcb, tmp_path, _GRID)
    out = capsys.readouterr().out
    assert calls[:2] == ["phase1", "route_all"]
    assert "Phase 1 (pad escape) skipped" not in out
    assert "sub-grid escape routing enabled" in out


@pytest.mark.parametrize("preview", [False, True])
def test_route_adaptive_without_pad_escape_leaves_the_grid_alone(preview):
    grid, rules, pads = _ssop_board()
    adaptive = AdaptiveGridRouter(grid, rules)
    if preview:
        adaptive.preview_phase1(pads)
    before = _cell_state(grid)

    result = adaptive.route_adaptive({}, pads, route_fn=list, pad_escape=False)

    assert _cell_state(grid) == before
    assert result.escape_result is None
    assert result.escape_routes == []
    assert "Phase 1 (pad escape): skipped" in result.format_summary()

    # A skipped call must consume the preview even when the next pad selection changes.
    key = ("U1", "1")
    followup = adaptive.route_adaptive({}, {key: pads[key]}, route_fn=list)
    fresh_grid, fresh_rules, fresh_pads = _ssop_board()
    fresh = AdaptiveGridRouter(fresh_grid, fresh_rules).route_adaptive(
        {}, {key: fresh_pads[key]}, route_fn=list
    )
    assert followup.escape_routes == fresh.escape_routes
    assert _cell_state(grid) == _cell_state(fresh_grid)
