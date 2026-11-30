"""Pad-ended pour-slot runs are rerouted to same-net copper (Issue #11025).

Board 03's last VCC pour slot terminated on a fixed MCU pad: the run could not
be shifted (``endpoint on a pad``) and the pair was left alone.  The cleanup now
cuts such a run and lets the link router derive a replacement from the pad to
a track of the same net, under the project rules and at the run's own width.

The control is a committed reduction of that geometry
(``tests/fixtures/pour_slot_reroute_11025.py``): the same 0.625 mm edge gap
over a 0.800 mm threshold, the pad-ended 0.50 mm VCC run, and VCC copper
reachable from inside the package.  The native controls below run on whatever
``kicad-cli`` is installed and skip without one.
"""

from __future__ import annotations

import json
import math
import shutil
from pathlib import Path

import pytest

from kicad_tools.cli import optimize_cmd
from kicad_tools.optim.pour_slot_cleanup import _REROUTE_REFEREE_TRIES, cleanup_pour_slots
from kicad_tools.router.board_clearance_rules import BoardClearanceRules
from kicad_tools.router.quantize import ANGLE_TOL_DEG, off_angle_degrees
from kicad_tools.schema.pcb import PCB
from kicad_tools.validate.rules.pour_slot import iter_pour_slot_pairs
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

    def no_route(_board, _number, name, *args, **kwargs):
        attempts.append(name)
        return None

    monkeypatch.setattr(link_router, "route_link", no_route)
    pcb, result, removed, added = _reroute(tmp_path, _ok)
    assert not removed and not added
    assert set(attempts) == {"VCC"}
    (reason,) = result.left_alone_reasons
    assert f"VCC: no routable approach to the offered junctions ({len(attempts)} tried)" in reason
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
