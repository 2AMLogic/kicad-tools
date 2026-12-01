"""Pad-ended pour-slot runs are rerouted to same-net copper (Issue #11025).

Board 03's last VCC pour slot terminated on a fixed MCU pad: the run could not
be shifted (``endpoint on a pad``) and the pair was left alone.  The cleanup now
cuts such a run and lets the link router derive a replacement from the pad to
a track of the same net, under the project rules and at the run's own width.

The control is a committed reduction of that geometry
(``tests/fixtures/pour_slot_reroute_11025.py``): the same 0.625 mm edge gap
over a 0.800 mm threshold, the pad-ended 0.50 mm VCC run, and VCC copper
reachable from inside the package.

Issue #11071 adds the Board 03 case beside it
(``tests/fixtures/pour_slot_reroute_11071.py``): the search keeps the pour's
fill threshold from the tracks the run slots a pour with, a junction sits on
its own route grid, an approach that would run beside any track for longer
than the threshold is refused whatever its segments' directions, a far end a
same-net via meets is not left dangling, a refusal names the track the
detector finds an approach parallel to, and the original is kept with the
reason when nothing passes.  The native controls below run on whatever
``kicad-cli`` is installed and skip without one.
"""

from __future__ import annotations

import json
import math
import shutil
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from kicad_tools.cli import optimize_cmd
from kicad_tools.optim.pour_slot_cleanup import (
    _REROUTE_REFEREE_TRIES,
    SPREAD_MARGIN_MM,
    _alongside_runs,
    _pad_end,
    _reroute_rules,
    _track_copper,
    cleanup_pour_slots,
)
from kicad_tools.router.board_clearance_rules import BoardClearanceRules
from kicad_tools.router.quantize import ANGLE_TOL_DEG, off_angle_degrees
from kicad_tools.schema.pcb import PCB
from kicad_tools.validate.rules.pour_slot import _same_net_land, iter_pour_slot_pairs
from tests.fixtures import pour_slot_reroute_11071 as board03
from tests.fixtures.pour_slot_reroute_11025 import BOARD

VCC_PADS = (("U1", "2"), ("U1", "44"), ("C1", "1"))


def _load(tmp_path: Path, text: str = BOARD) -> PCB:
    path = tmp_path / "board.kicad_pcb"
    path.write_text(text)
    return PCB.load(str(path))


def _ok(_pcb):
    return {"clearance": 0, "unconnected": 0}


def _geometry(pcb: PCB) -> list:
    return sorted((s.start, s.end, s.net_name, s.width) for s in pcb.segments)


def _net(pcb: PCB, name: str) -> list:
    return [s for s in pcb.segments if s.net_name == name]


def _pad_land(pcb: PCB, ref: str, number: str):
    from kicad_tools.router.link_router import terminal_for_pad

    terminal = terminal_for_pad(pcb, ref, number)
    assert terminal is not None
    return terminal.layers["F.Cu"]


def _pads_share_one_island(pcb: PCB) -> bool:
    """True when every VCC pad lies on the net's one copper island."""
    from kicad_tools.router.link_router import _build_model, net_components

    model = _build_model(pcb)
    number = next(n for n, net in pcb.nets.items() if net.name == "VCC")
    components = net_components(model, number)
    lands = [_pad_land(pcb, ref, num) for ref, num in VCC_PADS]
    return len(components) == 1 and all(land.intersects(components[0]["F.Cu"]) for land in lands)


def _reroute(tmp_path: Path, referee, text: str = BOARD) -> tuple[PCB, object, list, list]:
    pcb = _load(tmp_path, text)
    before = _geometry(pcb)
    result = cleanup_pour_slots(pcb, referee=referee)
    after = _geometry(pcb)
    return pcb, result, [g for g in before if g not in after], [g for g in after if g not in before]


def _on_b_cu(text: str) -> str:
    """The reduction with its far VCC copper moved to B.Cu behind a via."""
    for uuid in ("13", "14", "15"):
        old = f'(layer "F.Cu") (uuid "00000000-0000-0000-0000-0000000000{uuid}")'
        assert old in text
        text = text.replace(old, old.replace('"F.Cu"', '"B.Cu"'))
    old = '(pad "44" smd rect (at 11.8 10) (size 0.3 1.5) (layers "F.Cu" "F.Mask")'
    assert old in text
    text = text.replace(old, old.replace('"F.Cu" "F.Mask"', '"B.Cu" "B.Mask"'))
    old = '(uuid "00000000-0000-0000-0000-000000000015") (net 1))'
    assert old in text
    return text.replace(
        old,
        old + '\n\t(via (at 10 8.7) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1)'
        ' (uuid "00000000-0000-0000-0000-000000000016"))',
    )


# -- the reduction ---------------------------------------------------------


def test_reduction_reproduces_the_board_03_slot(tmp_path: Path):
    pcb = _load(tmp_path)
    pairs = list(iter_pour_slot_pairs(pcb))
    assert len(pairs) == 1
    assert pairs[0].gap == pytest.approx(0.625)
    assert pairs[0].threshold == pytest.approx(0.8)
    assert {pairs[0].first.net_name, pairs[0].second.net_name} == {"VCC", "USB_MCU_D-"}
    assert _pads_share_one_island(pcb)


def test_a_shift_is_still_declined_for_the_pad_ended_run(tmp_path: Path):
    """The premise is kept: no edit may lift a run off its pad."""
    from kicad_tools.optim.pour_slot_cleanup import _pad_end, _pad_positions, _plan_shift

    pcb = _load(tmp_path)
    run = next(s for s in _net(pcb, "VCC") if s.start[0] == s.end[0])
    assert _pad_end(pcb, run) == ("U1", "2")
    for dx, dy in ((0.3, 0.0), (-0.3, 0.0), (0.175, 0.175)):
        plan, why = _plan_shift(pcb, run, dx, dy, _pad_positions(pcb))
        assert plan == [] and why == "endpoint on a pad"


# -- the reroute -----------------------------------------------------------


def test_reroute_derives_a_replacement_from_the_board(tmp_path: Path):
    """The approach is the tool's: only the board and a referee are given."""
    pcb, result, old, new = _reroute(tmp_path, _ok)
    assert (result.rerouted, result.spread, result.packed) == (1, 0, 0)
    assert result.left_alone == 0 and result.changed
    assert (result.pairs_before, result.pairs_after) == (1, 0)
    assert list(iter_pour_slot_pairs(pcb)) == []
    assert len(old) == 1 and old[0][2] == "VCC"  # the pad-ended run is gone
    assert new, "a replacement approach was written"
    assert all(net == "VCC" and width == pytest.approx(0.5) for _s, _e, net, width in new)
    added = [
        s
        for s in _net(pcb, "VCC")
        if (s.start, s.end, s.width) in {(g[0], g[1], g[3]) for g in new}
    ]
    assert all(s.layer == "F.Cu" for s in added)  # the run's layer: no via is placed
    assert max(off_angle_degrees(s.end[0] - s.start[0], s.end[1] - s.start[1]) for s in added) <= (
        ANGLE_TOL_DEG
    )
    # The approach bonds inside U1.2 and ends on a pre-existing VCC run's centreline.
    from shapely.geometry import LineString, Point

    land = _pad_land(pcb, "U1", "2")
    chain = sorted(added, key=lambda s: land.distance(Point(s.start)))
    assert land.covers(Point(chain[0].start))
    for a, b in zip(chain, chain[1:], strict=False):
        assert min(math.dist(p, q) for p in (a.start, a.end) for q in (b.start, b.end)) < 1e-6
    hosts = [
        s
        for s in _net(pcb, "VCC")
        if (s.start, s.end, s.width) not in {(g[0], g[1], g[3]) for g in new}
    ]
    assert any(LineString([h.start, h.end]).distance(Point(chain[-1].end)) < 1e-6 for h in hosts)
    assert _pads_share_one_island(pcb)


def test_reference_geometry_is_untouched(tmp_path: Path):
    pcb, _result, _old, _new = _reroute(tmp_path, _ok)
    reference = _load(tmp_path)
    assert [(s.uuid, s.start, s.end) for s in _net(pcb, "USB_MCU_D-")] == [
        (s.uuid, s.start, s.end) for s in _net(reference, "USB_MCU_D-")
    ]
    for ref, num in VCC_PADS:
        assert _pad_land(pcb, ref, num).equals(_pad_land(reference, ref, num))


def test_report_names_the_pad_and_the_joined_copper(tmp_path: Path):
    _pcb, result, _old, _new = _reroute(tmp_path, _ok)
    assert result.reroute_reports and result.reroute_reports[0].startswith(
        "VCC approach to U1.2 rerouted: "
    )
    assert "joined VCC copper at (" in result.reroute_reports[0]
    summary = result.to_dict()
    assert summary["rerouted"] == 1 and summary["reroute_reports"] == result.reroute_reports


# -- constrained controls: the original is retained ------------------------


def test_illegal_candidate_retains_the_original(tmp_path: Path):
    calls = []

    def referee(_pcb):
        calls.append(1)
        return {"clearance": 0, "unconnected": 0} if len(calls) == 1 else {"clearance": 1}

    _pcb, result, old, new = _reroute(tmp_path, referee)
    assert (result.rerouted, result.changed) == (0, False)
    assert result.left_alone == 1
    assert result.left_alone_reasons == [
        "endpoint on a pad; reroute USB_MCU_D-: no same-net track outside every pad to join"
        " / VCC: referee rejected (clearance +1)"
    ]
    assert not old and not new  # the original connection, untouched
    assert 1 < len(calls) <= 1 + _REROUTE_REFEREE_TRIES


def test_disconnected_candidate_retains_the_original(tmp_path: Path):
    calls = []

    def referee(_pcb):
        calls.append(1)
        return {"clearance": 0, "unconnected": 0} if len(calls) == 1 else {"unconnected": 1}

    _pcb, result, old, new = _reroute(tmp_path, referee)
    assert not result.changed and result.left_alone == 1
    assert result.left_alone_reasons == [
        "endpoint on a pad; reroute USB_MCU_D-: no same-net track outside every pad to join"
        " / VCC: referee rejected (unconnected +1)"
    ]
    assert not old and not new


def test_no_same_net_copper_on_the_layer_retains_the_original(tmp_path: Path):
    """The far VCC copper sits on B.Cu: nothing on F.Cu can be joined."""
    calls = []

    def referee(_pcb):
        calls.append(1)
        return {"clearance": 0, "unconnected": 0}

    pcb, result, old, new = _reroute(tmp_path, referee, text=_on_b_cu(BOARD))
    assert (result.rerouted, result.changed) == (0, False)
    assert result.left_alone == 1
    (why,) = result.left_alone_reasons
    assert "VCC: no VCC pad on F.Cu beside U1.2" in why
    assert not old and not new
    # Neither pad-ended run produces a candidate, so none reaches the referee.
    assert len(calls) == 1
    assert _geometry(pcb) == _geometry(_load(tmp_path, _on_b_cu(BOARD)))


def test_run_on_a_foreign_net_pad_is_not_rerouted(tmp_path: Path):
    """A run ending on another net's pad is a short, not a reroute candidate."""
    from kicad_tools.optim.pour_slot_cleanup import _pad_end

    old = '(pad "2" smd rect (at 10 10) (size 0.3 1.5) (layers "F.Cu" "F.Mask") (net 1 "VCC")'
    assert old in BOARD
    pcb = _load(tmp_path, BOARD.replace(old, old.replace('(net 1 "VCC")', '(net 3 "GND")')))
    run = next(s for s in _net(pcb, "VCC") if s.start[0] == s.end[0])
    assert _pad_end(pcb, run) is None
    before = _geometry(pcb)
    result = cleanup_pour_slots(pcb, referee=_ok)
    assert not result.changed and result.left_alone == 1
    assert result.left_alone_reasons[0].startswith("endpoint on a pad")
    assert _geometry(pcb) == before


def test_unavailable_referee_refuses_before_any_reroute(tmp_path: Path):
    pcb = _load(tmp_path)
    before = _geometry(pcb)
    result = cleanup_pour_slots(pcb, referee=lambda _p: None)
    assert result.refused_reason and not result.changed
    assert _geometry(pcb) == before


# -- the CLI pass ----------------------------------------------------------


@pytest.fixture
def no_native(monkeypatch):
    monkeypatch.setattr(optimize_cmd, "_kicad_cli_drc_counts", lambda *a, **kw: {})
    monkeypatch.setattr(optimize_cmd, "_refill_written_board", lambda *a, **kw: (True, None))
    # The fill half of the referee (Issue #11094): nothing lost, every gap filled.
    monkeypatch.setattr(optimize_cmd, "_make_pour_fill_referee", lambda *a, **kw: lambda p, g: {})


def test_cli_pass_reports_and_saves_the_reroute(tmp_path: Path, no_native):
    board = tmp_path / "board.kicad_pcb"
    board.write_text(BOARD)
    summary = optimize_cmd._run_pour_slot_pass(board, board)
    assert (summary["rerouted"], summary["spread"]) == (1, 0)
    assert (summary["pairs_before"], summary["pairs_after"]) == (1, 0)
    assert summary["reroute_reports"][0].startswith("VCC approach to U1.2 rerouted: ")
    saved = PCB.load(str(board))
    assert list(iter_pour_slot_pairs(saved)) == []
    assert _pads_share_one_island(saved)


@pytest.mark.parametrize(
    ("selector", "rerouted"),
    [
        ([], True),
        (["--net", "VCC"], True),
        (["--net-pattern", "VC*"], True),
        (["--net", "USB_MCU_D-"], False),
        (["--net-pattern", "USB*"], False),
        (["--net-pattern", "vc*"], False),
    ],
)
def test_cli_reroutes_only_selected_copper(tmp_path: Path, capsys, no_native, selector, rerouted):
    from kicad_tools.cli import main

    board = tmp_path / "board.kicad_pcb"
    board.write_text(BOARD)
    original = _geometry(PCB.load(board))
    argv = [
        "optimize-traces",
        str(board),
        "--pour-slots",
        "--no-merge",
        "--no-zigzag",
        "--no-45",
        "--no-jogs",
        "--no-staircase",
        "--no-pull-tight",
        "--no-detour",
        *selector,
    ]
    assert main(argv) == 0
    out = capsys.readouterr().out
    saved = _geometry(PCB.load(board))
    assert [s for s in saved if s[2] == "USB_MCU_D-"] == [
        s for s in original if s[2] == "USB_MCU_D-"
    ]
    if rerouted:
        assert "1 rerouted, " in out and "(1 -> 0 slot pairs)" in out
        assert "  rerouted: VCC approach to U1.2 rerouted: " in out
        assert saved != original
    else:
        assert "1 left alone (1 -> 1 slot pairs)" in out
        assert saved == original


def test_unroutable_junctions_report_the_attempted_nets(tmp_path: Path, monkeypatch):
    from kicad_tools.router import link_router

    attempts = []
    offered = []
    real_sites = link_router.junction_sites

    def no_route(_board, _number, name, *args, **kwargs):
        attempts.append(name)
        return None

    def counting_sites(*args, **kwargs):
        sites = real_sites(*args, **kwargs)
        offered.extend(sites)
        return sites

    monkeypatch.setattr(link_router, "route_link", no_route)
    monkeypatch.setattr(link_router, "junction_sites", counting_sites)
    pcb, result, removed, added = _reroute(tmp_path, _ok)
    assert not removed and not added
    assert set(attempts) == {"VCC"} and offered
    # Issue #11071: every junction is searched with the slot floors, then again
    # under the project rules alone; the reason counts junctions, not searches.
    assert len(attempts) == 2 * len(offered)
    (reason,) = result.left_alone_reasons
    assert f"VCC: no routable approach to the offered junctions ({len(offered)} tried)" in reason
    assert "USB_MCU_D-" in reason
    assert {s.uuid for s in pcb.segments} == {s.uuid for s in _load(tmp_path).segments}


# -- native controls -------------------------------------------------------

needs_kicad = pytest.mark.skipif(
    not shutil.which("kicad-cli"), reason="native DRC requires kicad-cli"
)


def _native_referee(tmp_path: Path, rules_from: Path):
    calls = []

    def referee(candidate):
        probe = tmp_path / "probe.kicad_pcb"
        candidate.save(probe)
        score = optimize_cmd._kicad_cli_drc_counts(probe, rules_from=rules_from)
        calls.append(score)
        return score

    referee.calls = calls  # type: ignore[attr-defined]
    return referee


def _drc(board: Path, tmp_path: Path, *, refill: bool) -> dict:
    from kicad_tools.cli.runner import run_drc

    report = tmp_path / "drc.json"
    run_drc(board, output_path=report, format="json", schematic_parity=False, refill_zones=refill)
    return json.loads(report.read_text())


def _types(report: dict) -> list[str]:
    return sorted(v["type"] for v in report["violations"])


@needs_kicad
def test_native_saved_and_refilled_boards_hold(tmp_path: Path):
    from kicad_tools.cli.runner import run_refill_zones

    pcb = _load(tmp_path)
    board = tmp_path / "board.kicad_pcb"
    rules = BoardClearanceRules.from_board(board)
    baseline = optimize_cmd._kicad_cli_drc_counts(board, rules_from=board)
    assert baseline is not None and baseline["unconnected"] == 0
    assert set(baseline) <= {"lib_footprint_issues", "unconnected"}
    referee = _native_referee(tmp_path, board)
    result = cleanup_pour_slots(pcb, referee=referee, netclass_clearances=rules)
    assert result.rerouted == 1 and result.pairs_after == 0
    assert referee.calls and all(score == baseline for score in referee.calls)
    saved = tmp_path / "saved.kicad_pcb"
    pcb.save(saved)
    assert run_refill_zones(saved).success  # what the CLI does before handing the file over
    report = _drc(saved, tmp_path, refill=False)  # the saved board, as written
    assert _types(report) == ["lib_footprint_issues"] * 3  # no clearance or mask finding
    assert report["unconnected_items"] == []
    assert run_refill_zones(saved).success  # an independent refill
    report = _drc(saved, tmp_path, refill=False)
    assert _types(report) == ["lib_footprint_issues"] * 3
    assert report["unconnected_items"] == []
    report = _drc(saved, tmp_path, refill=True)  # through the DRC's own refill
    assert _types(report) == ["lib_footprint_issues"] * 3 and report["unconnected_items"] == []
    reloaded = PCB.load(str(saved))
    assert list(iter_pour_slot_pairs(reloaded)) == []
    assert _pads_share_one_island(reloaded)


@needs_kicad
def test_native_negative_control_removal_reopens_the_supply(tmp_path: Path):
    pcb = _load(tmp_path)
    board = tmp_path / "board.kicad_pcb"
    rules = BoardClearanceRules.from_board(board)
    before = _geometry(pcb)
    result = cleanup_pour_slots(
        pcb, referee=_native_referee(tmp_path, board), netclass_clearances=rules
    )
    assert result.rerouted == 1
    added = [s for s in pcb.segments if (s.start, s.end, s.net_name, s.width) not in before]
    assert added
    pcb.remove_segments(added)
    reopened = tmp_path / "reopened.kicad_pcb"
    pcb.save(reopened)
    report = _drc(reopened, tmp_path, refill=True)
    assert len(report["unconnected_items"]) == 1
    assert any(
        "Pad 2 [VCC] of U1" in item["description"]
        for item in report["unconnected_items"][0]["items"]
    )


# -- Board 03: the pour clearance in the search (Issue #11071) -----------------

BOARD03_PADS = (("U1", "2"), ("C1", "1"))
SLOT_TRACK = board03.SLOT_TRACK
JUNCTION = (10.2, 7.0)
#: A 0.50 mm approach from inside U1.2 to the junction that zigzags beside the
#: ISP_MOSI track of ``second_run``: every segment is at 45 or 90 degrees to it,
#: so no segment is parallel and the slot detector reports nothing.
ZIGZAG = [((10.4 if k % 2 == 0 else 10.3), round(9.5 - 0.1 * k, 1)) for k in range(23)] + [
    (10.2, 7.1),
    JUNCTION,
]


def _point(p):
    from shapely.geometry import Point

    return Point(p)


def _slot(pcb: PCB):
    (pair,) = list(iter_pour_slot_pairs(pcb))
    run = next(s for s in _net(pcb, "VCC") if s.start[0] == s.end[0])
    track = next(s for s in pcb.segments if (s.start, s.end) == SLOT_TRACK)
    return pair, run, track


def _added(pcb: PCB, new: list) -> list:
    keys = {(g[0], g[1], g[3]) for g in new}
    return [s for s in _net(pcb, "VCC") if (s.start, s.end, s.width) in keys]


def _one_island(pcb: PCB, pads) -> bool:
    from kicad_tools.router.link_router import _build_model, net_components

    model = _build_model(pcb)
    number = next(n for n, net in pcb.nets.items() if net.name == "VCC")
    components = net_components(model, number)
    return len(components) == 1 and all(
        _pad_land(pcb, ref, num).intersects(components[0]["F.Cu"]) for ref, num in pads
    )


def _exposed_gap(pcb: PCB, approach: list, track) -> float:
    """Edge gap from the approach's copper outside VCC pad land to ``track``."""
    from shapely.ops import unary_union

    land = unary_union([_pad_land(pcb, ref, num) for ref, num in BOARD03_PADS])
    copper = unary_union(
        [_track_copper(s) for s in approach if not land.covers(_track_copper(s))]
    ).difference(land)
    return copper.distance(_track_copper(track))


def test_board03_reduction_reproduces_the_slot(tmp_path: Path):
    pcb = _load(tmp_path, board03.BOARD)
    pair, run, _track = _slot(pcb)
    assert pair.gap == pytest.approx(0.725) and pair.threshold == pytest.approx(0.8)
    assert {pair.first.net_name, pair.second.net_name} == {"VCC", "USB_MCU_D-"}
    assert run.width == pytest.approx(0.5) and run.end == JUNCTION
    assert _pad_end(pcb, run) == ("U1", "2")


def test_project_rules_alone_offer_the_slot_line_again(tmp_path: Path):
    """The premise: at the netclass clearance the only junction is reached along the run."""
    from copy import deepcopy

    from shapely.geometry import Point

    from kicad_tools.router import link_router

    pcb = _load(tmp_path, board03.BOARD)
    _pair, run, track = _slot(pcb)
    trial = deepcopy(pcb)
    trial.remove_segments([run])
    source = link_router.terminal_for_pad(trial, "U1", "2")
    model = link_router._build_model(trial)
    goal = link_router.LinkTerminal("junction F.Cu", JUNCTION, {"F.Cu": Point(JUNCTION)})

    def search(rules):
        route = link_router.route_link(
            trial,
            run.net_number,
            "VCC",
            source,
            goal,
            rules,
            model=model,
            allowed_layers=["F.Cu"],
            grid_anchor=JUNCTION,
            grid_digits=2,
        )
        assert route is not None and route.segments[-1][2:4] == JUNCTION
        return route.segments

    plain = search(_reroute_rules(pcb, run, _pair, None))
    assert len(plain) == 1 and plain[0][:2] == (10.2, 9.35)  # the run's own line
    floored = replace(
        _reroute_rules(pcb, run, _pair, None),
        slot_floors=((_track_copper(track), "F.Cu", _pair.threshold + SPREAD_MARGIN_MM),),
    )
    segments = search(floored)
    longest = max(segments, key=lambda s: math.hypot(s[2] - s[0], s[3] - s[1]))
    assert min(longest[0], longest[2]) >= 10.2 + 0.1  # the run beside the track, to its right


def test_reroute_keeps_the_fill_threshold_beside_the_slot_track(tmp_path: Path):
    pcb, result, old, new = _reroute(tmp_path, _ok, text=board03.BOARD)
    assert (result.rerouted, result.spread, result.packed) == (1, 0, 0)
    assert result.left_alone == 0 and (result.pairs_before, result.pairs_after) == (1, 0)
    assert len(old) == 1 and old[0][2] == "VCC"  # the pad-ended run is gone
    added = _added(pcb, new)
    assert added and all(s.layer == "F.Cu" and s.width == pytest.approx(0.5) for s in added)
    assert max(off_angle_degrees(s.end[0] - s.start[0], s.end[1] - s.start[1]) for s in added) <= (
        ANGLE_TOL_DEG
    )
    # It bonds inside U1.2, reaches the junction the run left behind, and keeps
    # the fill threshold (not the netclass clearance) from the slot track.
    chain = sorted(added, key=lambda s: _pad_land(pcb, "U1", "2").distance(_point(s.start)))
    assert _pad_land(pcb, "U1", "2").covers(_point(chain[0].start))
    assert any(JUNCTION in (s.start, s.end) for s in added)
    reference = _load(tmp_path, board03.BOARD)
    assert _exposed_gap(pcb, added, _slot(reference)[2]) >= 0.8 + SPREAD_MARGIN_MM - 1e-6
    assert _one_island(pcb, BOARD03_PADS)
    assert list(iter_pour_slot_pairs(pcb)) == []


def test_board03_reference_geometry_is_untouched(tmp_path: Path):
    pcb, _result, _old, _new = _reroute(tmp_path, _ok, text=board03.BOARD)
    reference = _load(tmp_path, board03.BOARD)
    assert [(s.uuid, s.start, s.end) for s in _net(pcb, "USB_MCU_D-")] == [
        (s.uuid, s.start, s.end) for s in _net(reference, "USB_MCU_D-")
    ]
    for ref, num in BOARD03_PADS:
        assert _pad_land(pcb, ref, num).equals(_pad_land(reference, ref, num))


@pytest.mark.parametrize(
    ("variant", "refusal"),
    [
        (
            board03.wedge,
            "no approach clears the slot (1 junction(s) offered); would run beside USB_MCU_D- for",
        ),
        (board03.sealed, "no routable approach to the offered junctions (1 tried)"),
        (board03.second_run, "would run beside ISP_MOSI for 1.75 mm, USB_MCU_D- for 1.35 mm"),
        (
            board03.short_run,
            "no slot-free approach found (reached 1 of 1 offered); would run beside USB_MCU_D- for"
            " 1.35 mm; would slot ISP_MOSI (0.75 mm)",
        ),
    ],
)
def test_board03_refusals_keep_the_original_with_the_reason(tmp_path: Path, variant, refusal):
    text = variant(board03.BOARD)
    pcb, result, old, new = _reroute(tmp_path, _ok, text=text)
    assert (result.rerouted, result.changed, result.left_alone) == (0, False, 1)
    (why,) = result.left_alone_reasons
    assert why.startswith("endpoint on a pad; reroute USB_MCU_D-: ") and refusal in why
    assert not old and not new  # the original connection, untouched
    assert _geometry(pcb) == _geometry(_load(tmp_path, text))


def test_second_run_joins_the_floors_and_the_junction_is_searched_again(
    tmp_path: Path, monkeypatch
):
    from kicad_tools.router import link_router

    floored = []
    real = link_router.route_link

    def recording(pcb_, _number, _name, _a, b, rules_, **kwargs):
        coppers = [copper for copper, _layer, _floor in getattr(rules_, "slot_floors", ())]
        if len(coppers) > 1:
            floored.append(tuple(sorted(c.bounds for c in coppers)))
        return real(pcb_, _number, _name, _a, b, rules_, **kwargs)

    monkeypatch.setattr(link_router, "route_link", recording)
    _pcb, result, _old, _new = _reroute(tmp_path, _ok, text=board03.second_run(board03.BOARD))
    assert result.rerouted == 0 and result.left_alone == 1
    mosi = next(s for s in _pcb.segments if s.net_name == "ISP_MOSI")
    (retry,) = floored
    assert _track_copper(mosi).bounds in retry
    assert _track_copper(_slot(_load(tmp_path, board03.BOARD))[2]).bounds in retry


def test_zigzag_beside_a_second_run_is_refused(tmp_path: Path, monkeypatch):
    """The detector is clear; the floor check is not."""
    from copy import deepcopy

    from kicad_tools.router import link_router

    text = board03.second_run(board03.BOARD)
    reference = _load(tmp_path, text)
    _pair, run, _track = _slot(reference)
    probe = deepcopy(reference)
    probe.remove_segments([run])
    for a, b in zip(ZIGZAG, ZIGZAG[1:], strict=False):
        probe.add_trace(a, b, width=0.5, layer="F.Cu", net="VCC", dedupe=False)
    assert list(iter_pour_slot_pairs(probe)) == []  # the blind spot
    seen = []
    real = link_router.route_link

    def zigzag_first(pcb_, _number, name, _a, b, rules_, **kwargs):
        floors = getattr(rules_, "slot_floors", ())
        if len(floors) == 1:
            seen.append(floors)
            return link_router.LinkRoute(
                _number,
                name,
                run.width,
                0.6,
                0.3,
                [
                    (x1, y1, x2, y2, "F.Cu")
                    for (x1, y1), (x2, y2) in zip(ZIGZAG, ZIGZAG[1:], strict=False)
                ],
            )
        return real(pcb_, _number, name, _a, b, rules_, **kwargs)

    monkeypatch.setattr(link_router, "route_link", zigzag_first)
    monkeypatch.setattr(link_router, "collapse_link_route", lambda route: route)
    pcb, result, old, new = _reroute(tmp_path, _ok, text=text)
    assert (result.rerouted, result.changed) == (0, False) and result.left_alone == 1
    assert "would run beside ISP_MOSI for 1.90 mm" in result.left_alone_reasons[0]
    assert not old and not new and _geometry(pcb) == _geometry(reference)
    assert len(seen) == 1  # offered once, then the second track was floored


def _first_junction_only(monkeypatch) -> None:
    """Offer the nearest junction alone, so the far end's own site cannot rescue an approach."""
    from kicad_tools.router import link_router

    real = link_router.junction_sites
    monkeypatch.setattr(link_router, "junction_sites", lambda *a, **kw: real(*a, **kw)[:1])


@pytest.mark.parametrize(("variant", "rerouted"), [(board03.via_held, 1), (board03.bare_end, 0)])
def test_a_via_beside_the_far_end_holds_it(tmp_path: Path, monkeypatch, variant, rerouted):
    """Board 03: KiCad joins the far end to a via its cap meets; the strand check did not."""
    _first_junction_only(monkeypatch)
    pcb, result, old, new = _reroute(tmp_path, _ok, text=variant(board03.BOARD))
    if rerouted:
        assert old == [((10.2, 10.0), (10.2, 7.0), "VCC", 0.5)]  # M alone is cut
        assert result.rerouted == 1 and (result.pairs_before, result.pairs_after) == (1, 0)
        assert result.reroute_reports[0].endswith("joined VCC copper at (12.00, 8.50)")
        added = _added(pcb, new)
        # The approach leaves H's end to the via: no added copper reaches it.
        assert added and all(
            _track_copper(s).distance(_point(board03.MOVER[1])) > 0.5 / 2 + 0.01 for s in added
        )
        assert ((10.2, 7.0), (12.0, 7.0), "VCC", 0.5) in _geometry(pcb)  # H stays
        assert _one_island(pcb, BOARD03_PADS)
        assert list(iter_pour_slot_pairs(pcb)) == []
    else:
        assert (result.rerouted, result.changed, result.left_alone) == (0, False, 1)
        (why,) = result.left_alone_reasons
        assert "no approach clears the slot (1 junction(s) offered)" in why
        assert "would leave the VCC track at (10.20, 7.00) dangling" in why
        assert not new and _geometry(pcb) == _geometry(_load(tmp_path, variant(board03.BOARD)))


@pytest.mark.parametrize(
    ("at", "rerouted"),
    [
        ((10.4998, 7.0), 1),  # 0.2998 mm along X: inside the 0.30 mm radius
        ((9.900561, 6.985290), 1),  # same distance off-axis: a polygon buffer misses it
        ((10.412, 7.212), 1),  # 45 degrees, 0.2998 mm out
        ((10.52, 7.0), 0),  # 0.32 mm: beyond both radii, a genuinely floating end
    ],
)
def test_a_via_holds_the_far_end_by_distance_not_a_polygon(
    tmp_path: Path, monkeypatch, at, rerouted
):
    """The contact test is a distance, so it does not change with the angle."""
    _first_junction_only(monkeypatch)
    _, result, _, _ = _reroute(tmp_path, _ok, text=board03.via_held_at(*at))
    assert result.rerouted == rerouted
    if not rerouted:
        assert "dangling" in result.left_alone_reasons[0]


def test_a_through_via_holds_the_far_end_on_an_inner_layer(tmp_path: Path, monkeypatch):
    """A via naming F.Cu/B.Cu is copper on In1.Cu too; a bare end there is still refused."""
    _first_junction_only(monkeypatch)
    text = board03.on_inner()
    _, result, _, _ = _reroute(tmp_path, _ok, text=text)
    assert result.rerouted == 1
    bare = text.replace(
        '(layers "F.Cu" "B.Cu") (net 1) (uuid "00000000-0000-0000-0000-000000000032")',
        '(layers "F.Cu" "B.Cu") (net 2) (uuid "00000000-0000-0000-0000-000000000032")',
    )
    assert bare != text
    _, result, _, _ = _reroute(tmp_path, _ok, text=bare)
    assert result.rerouted == 0 and "dangling" in result.left_alone_reasons[0]


def test_an_approach_the_detector_refuses_names_its_track(tmp_path: Path):
    """Board 03: the only departure slots ISP_MOSI, too briefly for the alongside check."""
    pcb, result, old, new = _reroute(tmp_path, _ok, text=board03.short_run(board03.BOARD))
    assert (result.rerouted, result.changed, result.left_alone) == (0, False, 1)
    (why,) = result.left_alone_reasons
    assert "no slot-free approach found (reached 1 of 1 offered)" in why
    assert "would slot ISP_MOSI (0.75 mm)" in why
    assert "USB_MCU_D- (" not in why  # the floored slot track is the search's own business
    assert not old and not new and _geometry(pcb) == _geometry(_load(tmp_path, board03.short_run()))


@needs_kicad
@pytest.mark.parametrize(("variant", "rerouted"), [(board03.via_held, 1), (board03.bare_end, 0)])
def test_native_via_beside_the_far_end_is_not_dangling(
    tmp_path: Path, monkeypatch, variant, rerouted
):
    """kicad-cli on the saved edit: no ``track_dangling`` while the via holds ``H``'s end."""
    from kicad_tools.cli.runner import run_refill_zones

    _first_junction_only(monkeypatch)
    text = variant(board03.BOARD)
    pcb = _load(tmp_path, text)
    board = tmp_path / "board.kicad_pcb"  # what _load wrote
    rules = BoardClearanceRules.from_board(board)
    baseline = optimize_cmd._kicad_cli_drc_counts(board, rules_from=board)
    assert baseline is not None and baseline["unconnected"] == 0
    assert set(baseline) <= {"lib_footprint_issues", "unconnected"}
    referee = _native_referee(tmp_path, board)
    result = cleanup_pour_slots(pcb, referee=referee, netclass_clearances=rules)
    if rerouted:
        assert result.rerouted == 1 and result.pairs_after == 0
        assert referee.calls == [baseline, baseline]  # the approach offered first is the one kept
        saved = tmp_path / "saved.kicad_pcb"
        pcb.save(saved)
        assert run_refill_zones(saved).success
        report = _drc(saved, tmp_path, refill=False)  # the saved board, as written
        assert _types(report) == ["lib_footprint_issues"] * 3  # H's end is not dangling
        assert report["unconnected_items"] == []
        report = _drc(saved, tmp_path, refill=True)  # an independent refill
        assert _types(report) == ["lib_footprint_issues"] * 3
        assert report["unconnected_items"] == []
    else:
        assert result.rerouted == 0 and result.left_alone == 1
        assert "dangling" in result.left_alone_reasons[0]
        assert referee.calls == [baseline]  # never offered: no kicad-cli run spent on it


def _foreign(pcb: PCB, layer: str = "F.Cu") -> tuple[list, Any]:
    """``(foreign, own_land)`` for ``_alongside_runs`` as the reroute builds them."""
    from shapely.geometry import LineString

    number = next(n for n, net in pcb.nets.items() if net.name == "VCC")
    land = _same_net_land(pcb, [layer], {layer: []})
    foreign = []
    seen = set()
    for s in pcb.segments:
        if s.layer != layer or s.net_number == number or (s.start, s.end) in seen:
            continue
        seen.add((s.start, s.end))
        foreign.append(
            (s, _track_copper(s), LineString([s.start, s.end]), land.get((layer, s.net_number)))
        )
    return foreign, land.get((layer, number))


def test_alongside_runs_measures_the_zigzag_not_a_pass_around_the_end(tmp_path: Path):
    layer = "F.Cu"
    floor = 0.8 + SPREAD_MARGIN_MM

    def runs(pcb: PCB, points: list) -> list:
        foreign, own = _foreign(pcb)
        found = _alongside_runs(
            [
                (x1, y1, x2, y2, layer)
                for (x1, y1), (x2, y2) in zip(points, points[1:], strict=False)
            ],
            0.5,
            layer,
            own,
            foreign,
            floor,
        )
        return [(s.net_name, round(span, 2)) for s, span in found]

    beside_mosi = _load(tmp_path, board03.second_run(board03.BOARD))
    assert runs(beside_mosi, ZIGZAG) == [("ISP_MOSI", 1.9)]
    # A perpendicular approach that ends beside the track covers none of its length.
    assert runs(beside_mosi, [(10.4, 7.0), (10.4, 6.2), (11.8, 6.2), (11.8, 7.0)]) == []

    plain = _load(tmp_path, board03.BOARD)
    # A run exactly at the fill threshold still fills, as the detector judges it.
    assert runs(plain, [(10.28, 9.4), (10.28, 7.9)]) == []
    # Copper under the approach's own pad land is not exposed; beside the pad it is.
    assert runs(plain, [(10.2, 9.56), (10.2, 10.44)]) == []
    assert runs(plain, [(10.2, 8.2), (10.2, 9.08)]) == [("USB_MCU_D-", 0.88)]


def test_slot_floor_rules_raise_only_the_named_track(tmp_path: Path):
    from kicad_tools.router import link_router

    pcb = _load(tmp_path, board03.second_run(board03.BOARD))
    _pair, run, track = _slot(pcb)
    model = link_router._build_model(pcb)
    plain = _reroute_rules(pcb, run, _pair, None)
    floored = replace(plain, slot_floors=((_track_copper(track), "F.Cu", 0.9),))
    slot_item = next(
        it for it in model.items if not it.is_pad and it.layers["F.Cu"].equals(_track_copper(track))
    )
    mosi = next(s for s in pcb.segments if s.net_name == "ISP_MOSI")
    mosi_item = next(
        it for it in model.items if not it.is_pad and it.layers["F.Cu"].equals(_track_copper(mosi))
    )
    parts = floored.clearance_parts(
        "VCC", slot_item.net, "F.Cu", slot_item.layers["F.Cu"], slot_item
    )
    assert parts and all(c == pytest.approx(0.9) for _geom, c in parts)
    assert floored.clearance_parts(
        "VCC", mosi_item.net, "F.Cu", mosi_item.layers["F.Cu"], mosi_item
    ) == (plain.clearance_parts("VCC", mosi_item.net, "F.Cu", mosi_item.layers["F.Cu"], mosi_item))
    # A via is not the approach: the floor does not reach it.
    assert floored.clearance_parts(
        "VCC", slot_item.net, "F.Cu", slot_item.layers["F.Cu"], slot_item, "Via"
    ) == plain.clearance_parts(
        "VCC", slot_item.net, "F.Cu", slot_item.layers["F.Cu"], slot_item, "Via"
    )


def test_every_junction_goal_sits_on_its_own_route_grid(tmp_path: Path, monkeypatch):
    """A junction snapped to a noisy track end matched no grid cell and was never reached."""
    from kicad_tools.router import link_router

    goals = []
    real = link_router.route_link

    def recording(pcb_, number, name, a, b, rules_, **kwargs):
        goals.append((b.point, kwargs["grid_digits"]))
        return real(pcb_, number, name, a, b, rules_, **kwargs)

    monkeypatch.setattr(link_router, "route_link", recording)
    pcb, result, _old, _new = _reroute(tmp_path, _ok)  # the reduced #11025 control
    assert result.rerouted == 1 and goals
    assert all(tuple(round(v, digits) for v in point) == point for point, digits in goals)
    # The host end that carries the board origin's float noise is searched too,
    # as the point its own grid stores.
    host = next(s for s in _net(_load(tmp_path), "VCC") if s.uuid.endswith("000000000013"))
    assert host.start[1] != 5.7  # 5.699999999999999
    assert (round(host.start[0], 2), round(host.start[1], 2)) in [point for point, _d in goals]


@pytest.mark.parametrize(
    ("variant", "rerouted"),
    [
        (lambda text: text, 1),
        (board03.wedge, 0),
        (board03.sealed, 0),
        (board03.second_run, 0),
        (board03.short_run, 0),
        (board03.via_held, 1),
        # Every junction offered: the far end's own site is reached once the first is
        # refused for leaving it dangling, so the original run is still replaced.
        (board03.bare_end, 1),
    ],
)
def test_cli_pass_saves_the_board03_reroute_or_the_original(
    tmp_path: Path, no_native, variant, rerouted
):
    text = variant(board03.BOARD)
    board = tmp_path / "board03.kicad_pcb"
    board.write_text(text)
    original = _geometry(PCB.load(board))
    summary = optimize_cmd._run_pour_slot_pass(board, board)
    saved = _geometry(PCB.load(board))
    assert [s for s in saved if s[2] == "USB_MCU_D-"] == [
        s for s in original if s[2] == "USB_MCU_D-"
    ]
    if rerouted:
        assert (summary["rerouted"], summary["pairs_before"], summary["pairs_after"]) == (1, 1, 0)
        assert summary["reroute_reports"][0].startswith("VCC approach to U1.2 rerouted: ")
        assert saved != original and list(iter_pour_slot_pairs(PCB.load(board))) == []
    else:
        assert (summary["rerouted"], summary["left_alone"]) == (0, 1)
        assert saved == original


@needs_kicad
def test_native_board03_reduction_holds_saved_and_refilled(tmp_path: Path):
    from kicad_tools.cli.runner import run_refill_zones

    pcb = _load(tmp_path, board03.BOARD)
    board = tmp_path / "board.kicad_pcb"  # what _load wrote
    rules = BoardClearanceRules.from_board(board)
    baseline = optimize_cmd._kicad_cli_drc_counts(board, rules_from=board)
    assert baseline is not None and baseline["unconnected"] == 0
    assert set(baseline) <= {"lib_footprint_issues", "unconnected"}
    referee = _native_referee(tmp_path, board)
    result = cleanup_pour_slots(pcb, referee=referee, netclass_clearances=rules)
    assert result.rerouted == 1 and result.pairs_after == 0
    assert referee.calls == [baseline, baseline]  # the approach offered first is the one kept
    saved = tmp_path / "saved03.kicad_pcb"
    pcb.save(saved)
    assert run_refill_zones(saved).success
    report = _drc(saved, tmp_path, refill=False)  # the saved board, as written
    assert _types(report) == ["lib_footprint_issues"] * 3  # the three footprints only
    assert report["unconnected_items"] == []
    assert run_refill_zones(saved).success  # an independent refill
    report = _drc(saved, tmp_path, refill=True)
    assert _types(report) == ["lib_footprint_issues"] * 3 and report["unconnected_items"] == []
    assert list(iter_pour_slot_pairs(PCB.load(str(saved)))) == []


@needs_kicad
def test_native_board03_negative_control_cut_reopens_u1_2(tmp_path: Path):
    pcb = _load(tmp_path, board03.BOARD)
    board = tmp_path / "board.kicad_pcb"  # what _load wrote
    rules = BoardClearanceRules.from_board(board)
    before = _geometry(pcb)
    result = cleanup_pour_slots(
        pcb, referee=_native_referee(tmp_path, board), netclass_clearances=rules
    )
    assert result.rerouted == 1
    added = [s for s in pcb.segments if (s.start, s.end, s.net_name, s.width) not in before]
    assert added
    pcb.remove_segments(added)
    reopened = tmp_path / "reopened03.kicad_pcb"
    pcb.save(reopened)
    report = _drc(reopened, tmp_path, refill=True)
    assert len(report["unconnected_items"]) == 1
    assert any(
        "Pad 2 [VCC] of U1" in item["description"]
        for item in report["unconnected_items"][0]["items"]
    )


@pytest.mark.parametrize(
    "start,end",
    [
        ((22.95, 16.03), (30.51, 23.59)),  # exact 45 degrees, 2-decimal grid
        ((12.90, 31.44), (18.46, 37.00)),
        ((10.0, 10.0), (17.0, 13.0)),  # off-angle 7:3
        ((10.0, 10.0), (10.0, 18.0)),  # axis-aligned control
    ],
)
def test_alongside_runs_measures_neighbours_off_the_axes(start, end):
    """A neighbour's centreline is not collinear with its own projection in float."""
    from types import SimpleNamespace

    from shapely.geometry import LineString

    line = LineString([start, end])
    copper = line.buffer(0.15)
    seg = SimpleNamespace(start=start, end=end)
    dx, dy = end[0] - start[0], end[1] - start[1]
    norm = math.hypot(dx, dy)
    ox, oy = -dy / norm * 0.45, dx / norm * 0.45  # 0.45 mm beside the centreline
    approach = [(start[0] + ox, start[1] + oy, end[0] + ox, end[1] + oy, "F.Cu")]
    found = _alongside_runs(approach, 0.3, "F.Cu", None, [(seg, copper, line, None)], 0.8)
    assert len(found) == 1 and found[0][1] == pytest.approx(norm, abs=0.1)


def test_alongside_runs_single_exposed_sample_is_not_an_error():
    assert _alongside_runs([(1.0, 1.0, 1.0, 1.0, "F.Cu")], 0.3, "F.Cu", None, [], 0.8) == []
