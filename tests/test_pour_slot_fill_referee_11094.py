"""The pour-slot referee gates acceptance on the refilled pour, not the slot census (Issue #11094).

A reroute or spread used to be kept as soon as the parallel-track detector stopped reporting the
pair and native DRC was no worse.  On Board 03 that disagreed with the plotted F.Cu fill: a
replacement approach could clear the census while the gap it opened stayed empty, or orphan a
piece of the pour.  The CLI referee now refills each candidate through the shared kicad-cli path
and scores the refilled pour against the unedited board:

* ``pour_fill`` -- pour area lost, per layer, in whole mm^2 rounded up;
* ``pour_fill@<layer> (x, y)`` -- 1 when a gap the edit meant to fill is still empty.

Both rise only when the edit is worse, so ``_no_worse`` refuses it and ``_regressed_reason``
names the category like any other.  ``cleanup_pour_slots`` tells a referee that accepts a
``goal`` keyword which gaps a spread, reroute or bus re-pitch means to fill; a packing removes
the strip on purpose and is refereed without one.

The native controls run on whatever ``kicad-cli`` is installed and skip without one.  They use
the two reductions in ``tests/fixtures/pour_slot_fill_referee_11094.py``: ``walled`` (census
clears, DRC clean, gap stays empty, pour area unchanged to the last digit) and ``open_to_pour``
(gap fills, pour grows).  The window check does not consult the census, so an approach sitting
exactly at the threshold -- which clears the detector while the fill drops the strip -- is the
``walled`` case too.
"""

from __future__ import annotations

import math
import shutil
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from shapely.geometry import LineString, Point, Polygon, box

from kicad_tools.cli import optimize_cmd
from kicad_tools.optim.pour_slot_cleanup import (
    PourSlotGap,
    _no_worse,
    _referee_score,
    _regressed_reason,
    _takes_goal,
    cleanup_pour_slots,
)
from kicad_tools.schema.pcb import PCB
from kicad_tools.validate.rules.pour_slot import iter_pour_slot_pairs
from tests.fixtures.pour_slot_fill_referee_11094 import open_to_pour, walled
from tests.fixtures.pour_slot_reroute_11025 import BOARD

needs_kicad = pytest.mark.skipif(
    not shutil.which("kicad-cli"), reason="native refill requires kicad-cli"
)

#: The 11025 reduction's pair in PCB coordinates (the board origin ``(3, 3)`` is subtracted):
#: the pad-ended 0.50 mm VCC run ``M`` beside the 0.25 mm ``USB_MCU_D-`` run.
REDUCTION_GAP = PourSlotGap(
    "F.Cu",
    ((7.0, 5.7), (7.0, 7.0), 0.5),
    ((6.0, 5.1), (6.0, 6.25), 0.25),
    ("VCC", "USB_MCU_D-"),
    (6.4375, 5.975),
)
WHERE = "F.Cu (6.44, 5.97)"


def _fill(*polys) -> optimize_cmd._PourFill:
    return optimize_cmd._PourFill(tuple(polys))


def _load(tmp_path: Path, text: str) -> PCB:
    path = tmp_path / "board.kicad_pcb"
    path.write_text(text)
    return PCB.load(str(path))


def _geometry(pcb: PCB) -> list:
    return sorted((s.start, s.end, s.net_name, s.width) for s in pcb.segments)


def _counts(reference, after, gaps=()):
    return optimize_cmd._pour_fill_counts(reference, after, tuple(gaps))


def _gap(*runs, layer="F.Cu", nets=("A", "B"), location=(0.0, 0.0)) -> PourSlotGap:
    first, second = runs
    return PourSlotGap(layer, first, second, nets, location)


# -- the gap and its window ----------------------------------------------------


def test_gap_of_a_pair_carries_the_runs_as_they_are_before_the_edit(tmp_path: Path):
    (pair,) = iter_pour_slot_pairs(_load(tmp_path, BOARD))
    gap = PourSlotGap.of(pair)
    assert gap.layer == pair.layer and gap.location == pair.location
    assert gap.nets == ("VCC", "USB_MCU_D-") and gap.where == WHERE
    for run, (start, end, width) in (
        (gap.first, ((7.0, 5.7), (7.0, 7.0), 0.5)),
        (gap.second, REDUCTION_GAP.second),
    ):
        assert run[0] == pytest.approx(start) and run[1] == pytest.approx(end)
        assert run[2] == width


def test_gap_window_is_the_strip_between_the_runs_over_their_overlap():
    window = REDUCTION_GAP.window()
    # 0.625 mm between the facing edges over the 0.55 mm the two runs share.
    assert window.area == pytest.approx(0.625 * 0.55)
    assert window.bounds == pytest.approx((6.125, 5.7, 6.75, 6.25))
    assert window.covers(Point(6.4, 6.0))  # the middle of the old slot


def test_gap_window_follows_either_side_and_stays_clear_of_skewed_runs():
    a = ((0.0, 0.0), (10.0, 0.0), 0.4)
    right = _gap(a, ((2.0, 1.0), (8.0, 1.0), 0.2), location=(5.0, 0.5))
    left = _gap(a, ((2.0, -1.0), (8.0, -1.0), 0.2), location=(5.0, -0.5))
    assert right.window().area == pytest.approx(0.7 * 6) and left.window().area == pytest.approx(
        0.7 * 6
    )
    assert right.window().bounds == pytest.approx((2.0, 0.2, 8.0, 0.9))
    assert left.window().bounds == pytest.approx((2.0, -0.9, 8.0, -0.2))
    skewed = _gap(a, ((2.0, 0.6), (8.0, 1.4), 0.2), location=(5.0, 0.5))
    window = skewed.window()
    assert window.area == pytest.approx(0.7 * 6, rel=0.05)  # a trapezoid, not a rectangle
    assert window.covers(Point(5.0, 0.55))  # midway between the runs where they are 0.8 apart
    for run in (a, skewed.second):
        assert window.intersection(
            LineString([run[0], run[1]]).buffer(run[2] / 2)
        ).area == pytest.approx(0.0, abs=1e-9)


def test_gap_window_is_empty_when_the_runs_do_not_overlap():
    apart = _gap(((0.0, 0.0), (4.0, 0.0), 0.4), ((6.0, 0.8), (9.0, 0.8), 0.2))
    assert apart.window().is_empty and apart.window().area == 0.0


# -- the counts ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("lost", "count"),
    [(0.0, 0), (1e-9, 0), (0.18, 1), (1.0, 1), (1.0000001, 1), (1.0000015, 2), (6.0, 6), (-3.0, 0)],
)
def test_pour_fill_is_the_area_lost_rounded_up_to_whole_mm2(lost, count):
    reference = _fill(("F.Cu", "GND", box(0, 0, 10, 10)))
    after = _fill(("F.Cu", "GND", box(0, 0, 10 - lost / 10, 10)))
    assert _counts(reference, after) == {"pour_fill": count}


def test_pour_fill_loss_on_one_layer_is_not_hidden_by_a_gain_on_another():
    reference = _fill(("F.Cu", "GND", box(0, 0, 10, 10)), ("B.Cu", "GND", box(0, 0, 10, 10)))
    after = _fill(("F.Cu", "GND", box(0, 0, 9.9, 10)), ("B.Cu", "GND", box(0, 0, 20, 10)))
    assert _counts(reference, after) == {"pour_fill": 1}
    # A pour that leaves a layer altogether loses everything it held there.
    gone = _fill(("B.Cu", "GND", box(0, 0, 20, 10)))
    assert _counts(reference, gone) == {"pour_fill": 100}


def test_a_gap_that_stays_empty_adds_a_pour_fill_key_naming_where():
    empty = _fill(("F.Cu", "GND", box(0, 0, 20, 20).difference(REDUCTION_GAP.window().buffer(0.3))))
    assert _counts(empty, empty, [REDUCTION_GAP]) == {"pour_fill": 0, f"pour_fill@{WHERE}": 1}


def test_a_gap_that_fills_adds_no_key_and_the_total_still_counts_the_rest():
    before = _fill(("F.Cu", "GND", box(0, 0, 20, 20).difference(box(6.0, 5.0, 7.0, 7.0))))
    after = _fill(("F.Cu", "GND", box(0, 0, 20, 20).difference(box(6.0, 5.0, 7.0, 6.0))))
    assert _counts(before, after, [REDUCTION_GAP]) == {"pour_fill": 0}
    # Fill returns in the gap but whole mm^2 go missing elsewhere: the total names it.
    shrunk = _fill(("F.Cu", "GND", after.polys[0][2].difference(box(15, 15, 18, 16))))
    assert _counts(before, shrunk, [REDUCTION_GAP]) == {"pour_fill": 2}
    assert _regressed_reason({"pour_fill": 2}, {}) == "referee rejected (pour_fill +2)"


def test_a_gap_key_alone_refuses_the_candidate_and_names_the_place():
    nothing = _fill()
    score = _counts(nothing, nothing, [REDUCTION_GAP])
    assert score == {"pour_fill": 0, f"pour_fill@{WHERE}": 1}
    assert not _no_worse(score, {})
    assert _regressed_reason(score, {}) == f"referee rejected (pour_fill +1 at {WHERE})"
    assert _no_worse({"pour_fill": 0, f"pour_fill@{WHERE}": 0}, {})


def test_fill_of_the_runs_own_nets_does_not_count_as_the_pour_returning():
    vcc = _fill(("F.Cu", "VCC", REDUCTION_GAP.window()))
    assert _counts(vcc, vcc, [REDUCTION_GAP]) == {"pour_fill": 0, f"pour_fill@{WHERE}": 1}
    gnd = _fill(("F.Cu", "VCC", REDUCTION_GAP.window()), ("F.Cu", "GND", box(6.3, 5.8, 6.4, 6.1)))
    assert _counts(gnd, gnd, [REDUCTION_GAP]) == {"pour_fill": 0}


def test_a_zero_area_gap_is_not_asked_to_fill():
    apart = _gap(((0.0, 0.0), (4.0, 0.0), 0.4), ((6.0, 0.8), (9.0, 0.8), 0.2))
    nothing = _fill()
    assert _counts(nothing, nothing, [apart, REDUCTION_GAP]) == {
        "pour_fill": 0,
        f"pour_fill@{WHERE}": 1,
    }


# -- reading the saved fill ----------------------------------------------------


def _with_fill(text: str, *fills: str) -> str:
    old = "(polygon (pts (xy 4 4) (xy 18 4) (xy 18 16) (xy 4 16)))\n\t)"
    assert old in text
    return text.replace(old, old[:-2] + "\n" + "\n".join(f"\t\t{f}" for f in fills) + "\n\t)")


SQUARE = '(filled_polygon (layer "{layer}") (pts (xy 5 5) (xy 6 5) (xy 6 6) (xy 5 6)))'
#: The first file version whose stored fill outline is the copper itself (Issue #5362).
SOLID_FILL_BOARD = BOARD.replace("(version 20241229)", "(version 20250210)")


def test_read_pour_fill_reads_every_filled_polygon_with_its_layer_and_net(tmp_path: Path):
    board = tmp_path / "b.kicad_pcb"
    board.write_text(
        _with_fill(SOLID_FILL_BOARD, SQUARE.format(layer="F.Cu"), SQUARE.format(layer="B.Cu"))
    )
    fill = optimize_cmd._read_pour_fill(board)
    assert fill is not None
    assert sorted((layer, net) for layer, net, _ in fill.polys) == [
        ("B.Cu", "GND"),
        ("F.Cu", "GND"),
    ]
    assert fill.area_by_layer() == {"F.Cu": 1.0, "B.Cu": 1.0}  # origin-shifted, still 1 mm^2
    assert (
        fill.area_in("F.Cu", box(2, 2, 3, 3)) == 1.0
        and fill.area_in("B.Cu", box(2, 2, 3, 3)) == 1.0
        and fill.area_in("F.Cu", box(10, 10, 11, 11)) == 0.0
    )


def test_read_pour_fill_grows_a_stroked_outline_to_the_copper_it_stands_for(tmp_path: Path):
    board = tmp_path / "b.kicad_pcb"
    board.write_text(_with_fill(BOARD, SQUARE.format(layer="F.Cu")))  # a KiCad 9 format board
    fill = optimize_cmd._read_pour_fill(board)
    # The stored outline is the centre-line; the copper is it grown by min_thickness / 2.
    assert fill is not None
    assert fill.polys[0][2].area == pytest.approx(1 + 0.6 + math.pi * 0.15**2, rel=1e-3)


def test_read_pour_fill_refuses_a_pour_that_was_not_filled(tmp_path: Path):
    board = tmp_path / "b.kicad_pcb"
    board.write_text(BOARD)  # a GND zone, no filled_polygon: the refill never reached it
    assert optimize_cmd._read_pour_fill(board) is None
    board.write_text("((not a board")
    assert optimize_cmd._read_pour_fill(board) is None


# -- the cleanup hands over the goal and honours the count ----------------------


def test_a_referee_that_takes_a_goal_is_told_what_a_reroute_means_to_fill(tmp_path: Path):
    goals = []

    def referee(_pcb, *, goal=()):
        goals.append(goal)
        return {"clearance": 0, "unconnected": 0, "pour_fill": 0}

    pcb = _load(tmp_path, BOARD)
    result = cleanup_pour_slots(pcb, referee=referee)
    assert result.rerouted == 1
    assert goals[0] == ()  # the baseline of the unedited board: nothing is meant to fill yet
    (gap,) = goals[1]
    assert (
        gap.layer == REDUCTION_GAP.layer and gap.nets == REDUCTION_GAP.nets and gap.where == WHERE
    )
    for run, expected in ((gap.first, REDUCTION_GAP.first), (gap.second, REDUCTION_GAP.second)):
        assert run[0] == pytest.approx(expected[0]) and run[1] == pytest.approx(expected[1])
    assert all(g == goals[1] for g in goals[1:])  # every candidate: the same pre-edit gap


def test_a_referee_without_the_keyword_is_called_with_the_board_alone(tmp_path: Path):
    calls = []

    def plain(_pcb):
        calls.append(_pcb)
        return {"clearance": 0, "unconnected": 0}

    result = cleanup_pour_slots(_load(tmp_path, BOARD), referee=plain)
    assert result.rerouted == 1 and len(calls) == 2
    assert (
        not _takes_goal(plain)
        and _takes_goal(lambda _p, *, goal=(): {})
        and _takes_goal(lambda _p, **kw: {})
    )

    class Callable_:
        def __call__(self, _pcb, goal=None):
            return {}

    assert _takes_goal(Callable_()) and not _takes_goal("not callable")
    assert _referee_score(plain, None) == {"clearance": 0, "unconnected": 0}
    assert _referee_score(Callable_(), None, (REDUCTION_GAP,)) == {}


@dataclass
class _Zone:
    rule_area_contours: list = field(default_factory=list)
    polygon = ((-50, -50), (100, -50), (100, 100), (-50, 100))
    layer: str = "F.Cu"
    layers: list = field(default_factory=list)
    keepout: object = None
    clearance: float = 0.3
    min_thickness: float = 0.25


def _shiftable_board():
    pcb = PCB.create(width=50, height=50, center=False)
    pcb.zones.append(_Zone())
    pcb.add_trace((10, 10), (20, 10), width=0.2, layer="F.Cu", net="A")
    pcb.add_trace((10, 10.9), (20, 10.9), width=0.2, layer="F.Cu", net="B")
    return pcb


def test_a_spread_is_told_its_gap_and_a_packing_is_not(tmp_path: Path):
    goals = []

    def referee(_pcb, *, goal=()):
        goals.append(goal)
        return {"clearance": 0, "unconnected": 0}

    pcb = _shiftable_board()
    pcb.add_via(15, 11.4, size=0.6, net="C")  # blocks spreading B
    pcb.add_via(15, 9.3, size=0.6, net="C")  # blocks spreading A
    result = cleanup_pour_slots(pcb, referee=referee, pack=True)
    assert result.packed == 1 and result.spread == 0
    assert goals == [(), ()]  # the baseline, then the packing: no gap is meant to fill

    goals.clear()
    result = cleanup_pour_slots(_shiftable_board(), referee=referee)
    assert result.spread == 1
    assert len(goals) == 2 and goals[0] == ()
    (gap,) = goals[1]
    assert gap.layer == "F.Cu" and gap.nets == ("A", "B")
    assert gap.window().area == pytest.approx(0.7 * 10)  # the 0.7 mm gap over the shared 10 mm


@pytest.mark.parametrize(("lost", "rerouted", "why"), [(0, 1, None), (6, 0, "pour_fill +6")])
def test_the_cleanup_refuses_a_reroute_that_loses_fill_and_keeps_the_original(
    tmp_path: Path, lost, rerouted, why
):
    calls = []

    def referee(_pcb):
        calls.append(1)
        counts = {"clearance": 0, "unconnected": 0, "pour_fill": 0 if len(calls) == 1 else lost}
        return counts

    pcb = _load(tmp_path, BOARD)
    before = _geometry(pcb)
    result = cleanup_pour_slots(pcb, referee=referee)
    assert result.rerouted == rerouted and result.changed == bool(rerouted)
    assert (_geometry(pcb) != before) if rerouted else (_geometry(pcb) == before)
    if why:
        assert result.left_alone == 1
        (reason,) = result.left_alone_reasons
        assert reason.endswith(f"VCC: referee rejected ({why})")


# -- the CLI referee: never passes without a fill to read -----------------------


def test_cli_referee_reports_itself_unavailable_when_the_refill_cannot_run(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setattr(optimize_cmd, "_kicad_cli_drc_counts", lambda *a, **kw: {})
    monkeypatch.setattr(
        optimize_cmd, "_refill_written_board", lambda *a, **kw: (False, "kicad-cli not found")
    )
    board = tmp_path / "board.kicad_pcb"
    board.write_text(walled())
    before = _geometry(PCB.load(str(board)))
    summary = optimize_cmd._run_pour_slot_pass(board, board)
    assert (
        summary["refused_reason"]
        == "referee unavailable (kicad-cli could not run); no edits applied"
    )
    assert summary["rerouted"] == 0 and _geometry(PCB.load(str(board))) == before


def test_cli_referee_reports_itself_unavailable_when_nothing_was_refilled(
    tmp_path: Path, monkeypatch
):
    """A refill that saves no fill is not a board that lost nothing."""
    monkeypatch.setattr(optimize_cmd, "_kicad_cli_drc_counts", lambda *a, **kw: {})
    monkeypatch.setattr(optimize_cmd, "_refill_written_board", lambda *a, **kw: (True, None))
    board = tmp_path / "board.kicad_pcb"
    board.write_text(walled())
    summary = optimize_cmd._run_pour_slot_pass(board, board)
    assert (
        summary["refused_reason"]
        == "referee unavailable (kicad-cli could not run); no edits applied"
    )
    assert summary["rerouted"] == 0


def test_cli_referee_refuses_a_candidate_it_could_not_measure(tmp_path: Path, monkeypatch):
    """The baseline measured; every candidate's refill failed: refused, never passed."""
    monkeypatch.setattr(optimize_cmd, "_kicad_cli_drc_counts", lambda *a, **kw: {})
    refills = []

    def refill(written, rules_from=None):
        refills.append(written)
        return (len(refills) == 1, None if len(refills) == 1 else "refill failed")

    monkeypatch.setattr(optimize_cmd, "_refill_written_board", refill)
    monkeypatch.setattr(
        optimize_cmd, "_read_pour_fill", lambda board: _fill() if len(refills) == 1 else None
    )
    board = tmp_path / "board.kicad_pcb"
    board.write_text(walled())
    before = _geometry(PCB.load(str(board)))
    summary = optimize_cmd._run_pour_slot_pass(board, board)
    assert (
        summary["refused_reason"] is None
        and summary["rerouted"] == 0
        and summary["left_alone"] == 1
    )
    assert len(refills) > 1 and _geometry(PCB.load(str(board))) == before
    (reason,) = summary["left_alone_by_reason"]
    assert reason.endswith("VCC: referee unavailable for candidate")


# -- native controls -----------------------------------------------------------


def _record(monkeypatch):
    """Wrap the two native measurements so each referee call's counts are kept."""
    fill_calls, drc_calls = [], []
    real_fill, real_drc = optimize_cmd._pour_fill_counts, optimize_cmd._kicad_cli_drc_counts

    def fill(reference, after, gaps):
        counts = real_fill(reference, after, gaps)
        fill_calls.append(dict(counts))
        return counts

    def drc(*args, **kwargs):
        counts = real_drc(*args, **kwargs)
        drc_calls.append(None if counts is None else dict(counts))
        return counts

    monkeypatch.setattr(optimize_cmd, "_pour_fill_counts", fill)
    monkeypatch.setattr(optimize_cmd, "_kicad_cli_drc_counts", drc)
    return fill_calls, drc_calls


@needs_kicad
def test_native_reroute_that_leaves_the_gap_empty_is_refused_and_the_original_kept(
    tmp_path: Path, monkeypatch
):
    board = tmp_path / "board.kicad_pcb"
    board.write_text(walled())
    before = _geometry(PCB.load(str(board)))
    fill_calls, drc_calls = _record(monkeypatch)
    summary = optimize_cmd._run_pour_slot_pass(board, board)
    assert summary["rerouted"] == 0 and summary["spread"] == 0 and summary["left_alone"] == 1
    assert _geometry(PCB.load(str(board))) == before
    (reason,) = summary["left_alone_by_reason"]
    assert "referee rejected (pour_fill" in reason
    # The first approach clears the census and is DRC-clean -- main kept it -- but the
    # refilled pour never comes back into the gap, which is all that refuses it.
    assert fill_calls[0] == {"pour_fill": 0} and drc_calls[1] == drc_calls[0]
    assert fill_calls[1] == {"pour_fill": 0, f"pour_fill@{WHERE}": 1}


@needs_kicad
def test_native_reroute_that_restores_the_fill_is_kept(tmp_path: Path, monkeypatch):
    board = tmp_path / "board.kicad_pcb"
    board.write_text(open_to_pour())
    pcb = PCB.load(str(board))
    window = PourSlotGap.of(next(iter_pour_slot_pairs(pcb))).window()
    original = tmp_path / "original.kicad_pcb"
    original.write_text(open_to_pour())
    assert optimize_cmd._refill_written_board(original, rules_from=original) == (True, None)
    assert _gnd_in(PCB.load(str(original)), window) == 0.0  # the slot, as the user sees it
    fill_calls, drc_calls = _record(monkeypatch)
    summary = optimize_cmd._run_pour_slot_pass(board, board)
    assert summary["rerouted"] == 1 and summary["pairs_after"] == 0
    assert summary["left_alone_by_reason"] == {}
    assert (
        len(fill_calls) == 2 and fill_calls[1] == {"pour_fill": 0} and drc_calls[1] == drc_calls[0]
    )
    saved = PCB.load(str(board))  # the written board, refilled on save
    assert list(iter_pour_slot_pairs(saved)) == []
    assert _gnd_in(saved, window) > 0.3


def _gnd_in(saved: PCB, window) -> float:
    return sum(
        Polygon(ring).intersection(window).area
        for zone in saved.zones
        for i, ring in enumerate(zone.filled_polygons)
        if zone.filled_polygon_layer(i) == "F.Cu"
    )


#: A pad-ended VCC run beside a free USB_MCU_D- run at the 11025 gap: the free run can spread,
#: the other can only be rerouted, and nothing is left to route it to.
MIXED = """(kicad_pcb
	(version 20241229)
	(generator "kct")
	(general (thickness 1.6))
	(paper "A4")
	(layers
		(0 "F.Cu" signal)
		(31 "B.Cu" signal)
		(36 "B.SilkS" user "B.Silkscreen")
		(37 "F.SilkS" user "F.Silkscreen")
		(38 "B.Mask" user)
		(39 "F.Mask" user)
		(44 "Edge.Cuts" user)
	)
	(setup
		(pad_to_mask_clearance 0)
		(allow_soldermask_bridges_in_footprints no)
	)
	(net 0 "")
	(net 1 "VCC")
	(net 2 "USB_MCU_D-")
	(net 3 "GND")
	(footprint "Reduction:U1"
		(layer "F.Cu")
		(uuid "00000000-0000-0000-0000-000000000001")
		(at 0 0)
		(property "Reference" "U1" (at 0 0) (layer "F.SilkS") (uuid "00000000-0000-0000-0000-0000000000a1"))
		(property "Value" "MCU" (at 0 0) (layer "F.Fab") (uuid "00000000-0000-0000-0000-0000000000a2"))
		(pad "2" smd rect (at 10 10) (size 0.3 1.5) (layers "F.Cu" "F.Mask") (net 1 "VCC") (uuid "00000000-0000-0000-0000-0000000000b2"))
	)
	(zone
		(net 3)
		(net_name "GND")
		(layer "F.Cu")
		(uuid "00000000-0000-0000-0000-0000000000e1")
		(hatch edge 0.5)
		(connect_pads (clearance 0.25))
		(min_thickness 0.3)
		(fill yes (thermal_gap 0.3) (thermal_bridge_width 0.3))
		(polygon (pts (xy 4 4) (xy 18 4) (xy 18 16) (xy 4 16)))
	)
	(gr_rect (start 3 3) (end 19 17) (stroke (width 0.1) (type default)) (fill none) (layer "Edge.Cuts") (uuid "00000000-0000-0000-0000-0000000000f1"))
	(segment (start 9 6.5) (end 9 8.5) (width 0.25) (layer "F.Cu") (uuid "00000000-0000-0000-0000-000000000011") (net 2))
	(segment (start 10 7) (end 10 10) (width 0.5) (layer "F.Cu") (uuid "00000000-0000-0000-0000-000000000012") (net 1))
)
"""


def test_a_refused_shift_is_named_beside_the_other_runs_failed_reroute(tmp_path: Path):
    calls = []

    def referee(_pcb):
        calls.append(1)
        return {"clearance": 0, "unconnected": 0, "pour_fill": 0 if len(calls) == 1 else 1}

    pcb = _load(tmp_path, MIXED)
    (pair,) = iter_pour_slot_pairs(pcb)
    assert pair.gap == pytest.approx(0.625) and {pair.first.net_name, pair.second.net_name} == {
        "VCC",
        "USB_MCU_D-",
    }
    before = _geometry(pcb)
    result = cleanup_pour_slots(pcb, referee=referee)
    assert result.left_alone == 1 and len(calls) == 2 and _geometry(pcb) == before
    assert result.left_alone_reasons == [
        "endpoint on a pad; reroute VCC: no VCC copper left to join U1.2 to"
        "; shift referee rejected (pour_fill +1)"
    ]
