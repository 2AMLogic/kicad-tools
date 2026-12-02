"""A split pour is rejoined by moving a signal span to the other outer layer (Issue #11100).

``kct check``'s ``plane_split`` advisory reports a pour that a foreign track
cuts into several pad-bearing pieces; nothing repaired it, and ``kct
route-link`` between hand-chosen vias left its track ends 0.24-0.27 mm off the
via centres.  The repair (``kicad_tools.drc.repair_plane_split``) now picks
the signal and the transfer from the board: the shortest span of a foreign
net's track that, moved to the other outer layer between two vias on its own
endpoints, joins pieces -- gated on locked copper, keepouts, clearance, the
piece count and a referee's verdict on the saved, refilled board.

The three two-layer controls are committed reductions in
``tests/fixtures/plane_split_repair_11100.py``: a GND pour that a SIG track
splits between two through-hole GND pads (kept connected around the split by a
B.Cu GND track), the same with a B.Cu rule area over the span, and the same
with the span already on B.Cu.  A fourth (Issue #11283) reaches the pour
through a layer-change via with one track on each outer layer, which the
repair relocates along its own track with its back track; its end-via variant
(Issue #11330) has a same-net via at the chain's end already, which the
relocation lands on without adding one.  The native
controls run on whatever ``kicad-cli`` is installed and skip without one.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import runpy
import shutil
import tarfile
from pathlib import Path

import pytest

from kicad_tools.cli import repair_plane_split_cmd
from kicad_tools.drc.repair_plane_split import (
    DEFAULT_MAX_SPAN_MM,
    OUTER_LAYERS,
    REFEREE_TRIES,
    TransferSpan,
    _Planner,
    repair_plane_splits,
)
from kicad_tools.schema.pcb import PCB
from kicad_tools.validate.rules.plane_split import PlaneSplitRule
from tests.fixtures.plane_split_repair_11100 import (
    BACK_LINE,
    BACK_UUID,
    BACK_VIA,
    BRANCH_END,
    CHAIN_UUID,
    CONTINUOUS,
    END_VIA,
    END_VIA_LINE,
    END_VIA_UUID,
    KEEPOUT,
    SPAN,
    SPLIT,
    VIA_LINE,
    VIA_SPLIT,
    VIA_SPLIT_END_VIA,
    VIA_SPLIT_STEPPED,
    VIA_SPLIT_STEPPED_END_VIA,
    VIA_UUID,
)

SPAN_UUID = "00000000-0000-0000-0000-000000000016"
SPAN_LINE = f'(uuid "{SPAN_UUID}") (net 2))'
GND_PADS = ("J1.1", "J2.1")


def _load(tmp_path: Path, text: str, name: str = "board.kicad_pcb") -> PCB:
    path = tmp_path / name
    path.write_text(text)
    return PCB.load(path)


def _ok(_pcb) -> dict[str, int]:
    return {"clearance": 0, "unconnected": 0}


def _geometry(pcb: PCB) -> list:
    return sorted((s.layer, s.start, s.end, s.width, s.net_name) for s in pcb.segments)


def _vias(pcb: PCB) -> list:
    return sorted((v.position, v.size, v.drill, tuple(v.layers), v.net_name) for v in pcb.vias)


def _net(pcb: PCB, name: str, layer: str) -> list:
    return sorted((s.start, s.end) for s in pcb.segments if s.net_name == name and s.layer == layer)


def _findings(pcb: PCB) -> list:
    return PlaneSplitRule().check(pcb, None).violations


def _scores(*scores: dict[str, int] | None):
    """A referee that answers with ``scores`` in order (the last one repeats)."""
    calls: list[int] = []

    def referee(_candidate: PCB) -> dict[str, int] | None:
        index = min(len(calls), len(scores) - 1)
        calls.append(index)
        return scores[index]

    referee.calls = calls  # type: ignore[attr-defined]
    return referee


def _candidates(tmp_path: Path, text: str) -> list[TransferSpan]:
    """The planner's candidates for the board's one split, in the order it tries them."""
    planner = _Planner(
        _load(tmp_path, text, "candidates.kicad_pcb"),
        clearances=None,
        design_rules=None,
        max_span_mm=DEFAULT_MAX_SPAN_MM,
    )
    _index, zone, layer, cut, _base = next(iter(planner.splits()))
    return planner.candidates(zone, layer, cut, None)


# -- the controls reproduce the split ---------------------------------------


def test_the_split_board_has_two_pieces_and_the_continuous_one_none(tmp_path: Path):
    (finding,) = _findings(_load(tmp_path, SPLIT))
    assert finding.rule_id == "plane_split" and finding.layer == "F.Cu"
    assert "piece 1: J1.1" in finding.message and "piece 2: J2.1" in finding.message
    assert "track(s) of [SIG]" in finding.message
    assert _findings(_load(tmp_path, CONTINUOUS)) == []
    assert _findings(_load(tmp_path, KEEPOUT))


# -- control 1: an unobstructed signal transfer joins the contacts ----------


def test_control_1_unobstructed_signal_is_transferred_and_joins_the_contacts(tmp_path: Path):
    seen: list[int] = []

    def referee(candidate: PCB) -> dict[str, int]:
        seen.append(len(candidate.vias))
        return _ok(candidate)

    pcb = _load(tmp_path, SPLIT)
    result = repair_plane_splits(pcb, referee=referee)

    assert (result.total_splits, result.repaired, result.unrepaired) == (1, 1, [])
    assert result.changed and result.refused_reason is None
    (action,) = result.actions
    assert action.action == "transfer_to_layer" and action.net_name == "SIG"
    assert (action.layer, action.target_layer) == OUTER_LAYERS
    assert (action.pieces_before, action.pieces_after) == (2, 1)
    assert action.removed == [SPAN_UUID]  # exactly the segment inside the pour
    # The span is off F.Cu and the stubs to the pads stay where they were.
    assert _net(pcb, "SIG", "F.Cu") == [((15.0, 2.5), (15.0, 4.5)), ((15.0, 15.5), (15.0, 17.5))]
    assert _net(pcb, "SIG", "B.Cu") == [(SPAN[0], SPAN[1])]
    assert _vias(pcb) == [
        (SPAN[0], 0.6, 0.3, OUTER_LAYERS, "SIG"),
        (SPAN[1], 0.6, 0.3, OUTER_LAYERS, "SIG"),
    ]
    assert _findings(pcb) == []
    # The plotted contact groups: two pieces of one contact -> one piece of two.
    (record,) = result.pieces
    assert (record.before, record.after) == (2, 1)
    assert record.anchors_before == [["J1.1"], ["J2.1"]]
    assert record.anchors_after == [["J1.1", "J2.1"]]
    assert result.to_dict()["pieces"][0]["contacts_after"] == [2]
    # The referee saw the input, then the edited board carrying two new vias.
    assert seen == [0, 2]
    assert result.referee_before == result.referee_after == {"clearance": 0, "unconnected": 0}


def test_new_segments_land_exactly_on_the_via_centres(tmp_path: Path):
    pcb = _load(tmp_path, SPLIT)
    repair_plane_splits(pcb, referee=_scores(_ok(None)))
    centres = [v.position for v in pcb.vias]
    for seg in pcb.segments:
        if seg.net_name != "SIG":
            continue
        # Every SIG end that is not on a pad is a via centre -- exactly, not 0.25 mm off.
        assert seg.start in centres or seg.start in ((15.0, 2.5), (15.0, 17.5))
        assert seg.end in centres or seg.end in ((15.0, 2.5), (15.0, 17.5))
        assert math.dist(seg.start, seg.end) > 0
    for via in pcb.vias:
        assert sum(1 for seg in pcb.segments if via.position in (seg.start, seg.end)) == 2
    saved = tmp_path / "saved.kicad_pcb"
    pcb.save(saved)
    text = saved.read_text()
    assert re.search(r"\(via\s+\(at 15 4\.5\)", text)
    assert re.search(r"\(segment\s+\(start 15 4\.5\)", text)
    assert re.search(r"\(end 15 4\.5\)", text)


def test_a_replacement_path_that_is_not_straight_doglegs_onto_both_via_centres(tmp_path: Path):
    """The span's end nodes are not on an H/V/45-degree line: the path is a dogleg."""
    old = f'\t(segment (start 15 4.5) (end 15 15.5) (width 0.2) (layer "F.Cu") (uuid "{SPAN_UUID}") (net 2))\n'
    assert old in SPLIT
    skewed = (
        SPLIT.replace(old, "")
        .replace("(at 15 17.5)", "(at 18 17.5)")
        .replace(
            '\t(segment (start 15 15.5) (end 15 17.5) (width 0.2) (layer "F.Cu") (uuid "00000000-0000-0000-0000-000000000015") (net 2))\n',
            f'\t(segment (start 15 4.5) (end 18 6.5) (width 0.2) (layer "F.Cu") (uuid "{SPAN_UUID}") (net 2))\n'
            '\t(segment (start 18 6.5) (end 18 15.5) (width 0.2) (layer "F.Cu") (uuid "00000000-0000-0000-0000-000000000019") (net 2))\n'
            '\t(segment (start 18 15.5) (end 18 17.5) (width 0.2) (layer "F.Cu") (uuid "00000000-0000-0000-0000-000000000015") (net 2))\n',
        )
    )
    pcb = _load(tmp_path, skewed)
    (finding,) = _findings(pcb)
    assert "track(s) of [SIG]" in finding.message
    result = repair_plane_splits(pcb, referee=_scores(_ok(None)))
    assert result.repaired == 1
    (action,) = result.actions
    assert action.removed == [SPAN_UUID]  # the skewed segment alone opens the pour
    assert sorted(v.position for v in pcb.vias) == [(15.0, 4.5), (18.0, 6.5)]
    path = [(s.start, s.end) for s in pcb.segments if s.layer == "B.Cu" and s.net_name == "SIG"]
    assert len(path) == 2
    ends = {p for leg in path for p in leg}
    assert (15.0, 4.5) in ends and (18.0, 6.5) in ends
    # A 45-degree leg and a straight one, every coordinate on the 1 nm grid.
    (elbow,) = ends - {(15.0, 4.5), (18.0, 6.5)}
    assert elbow in ((17.0, 6.5), (16.0, 4.5))
    for leg in path:
        dx, dy = abs(leg[0][0] - leg[1][0]), abs(leg[0][1] - leg[1][1])
        assert dx == 0 or dy == 0 or dx == pytest.approx(dy)
    assert _findings(pcb) == []


# -- control 2: a bottom-layer keepout blocks every transfer ----------------


def test_control_2_bottom_layer_keepout_blocks_every_valid_transfer(tmp_path: Path):
    pcb = _load(tmp_path, KEEPOUT)
    before = _geometry(pcb)
    referee = _scores(_ok(None))
    result = repair_plane_splits(pcb, referee=referee)

    assert (result.total_splits, result.repaired) == (1, 0)
    assert not result.changed and result.refused_reason is None
    (left,) = result.unrepaired
    assert left.zone_net == "GND" and left.layer == "F.Cu" and left.pieces == 2
    assert left.reason.startswith("via in keepout") and "[SIG]" in left.detail
    assert referee.calls == [0]  # only the baseline: no candidate reached the referee
    assert _geometry(pcb) == before and _vias(pcb) == []
    assert len(_findings(pcb)) == 1
    assert result.pieces[0].after == 2


# -- control 3: an already continuous pour needs no transfer ----------------


def test_control_3_continuous_pour_needs_no_transfer(tmp_path: Path):
    pcb = _load(tmp_path, CONTINUOUS)
    before = _geometry(pcb)

    def referee(_candidate: PCB) -> dict[str, int]:
        pytest.fail("a board with no split must not be refereed")

    result = repair_plane_splits(pcb, referee=referee)
    assert (result.total_splits, result.repaired, result.unrepaired, result.pieces) == (
        0,
        0,
        [],
        [],
    )
    assert not result.changed
    assert _geometry(pcb) == before


# -- a move that regresses is put back ---------------------------------------


def test_a_transfer_that_worsens_a_manufacturing_finding_is_put_back(tmp_path: Path):
    pcb = _load(tmp_path, SPLIT)
    before = _geometry(pcb)
    result = repair_plane_splits(
        pcb, referee=_scores(_ok(None), {"clearance": 0, "track_dangling": 1})
    )

    assert result.repaired == 0 and not result.changed
    (left,) = result.unrepaired
    assert left.reason == "referee rejected (track_dangling +1)"
    assert "[SIG]" in left.detail
    assert _geometry(pcb) == before and _vias(pcb) == []
    assert len(_findings(pcb)) == 1
    assert result.referee_after == {"clearance": 0, "unconnected": 0}


def test_a_transfer_that_breaks_native_connectivity_is_put_back(tmp_path: Path):
    pcb = _load(tmp_path, SPLIT)
    before = _geometry(pcb)
    result = repair_plane_splits(
        pcb, referee=_scores(_ok(None), {"clearance": 0, "unconnected": 1})
    )

    assert result.repaired == 0
    (left,) = result.unrepaired
    assert left.reason == "referee rejected (unconnected +1)"
    assert _geometry(pcb) == before and _vias(pcb) == []


@pytest.mark.parametrize("residual", [{}, {"kct:pour_slot": 1}, None])
def test_staircase_cleanup_and_transfer_share_one_referee_decision(tmp_path: Path, residual):
    pcb = _load(tmp_path, SPLIT)
    original = _geometry(pcb)

    def cleanup(before, staged, span):
        assert _geometry(before) == original and not before.vias
        (leg,) = [
            s
            for s in staged.segments
            if s.layer == span.target_layer and s.net_name == span.net_name
        ]
        mid = ((leg.start[0] + leg.end[0]) / 2, (leg.start[1] + leg.end[1]) / 2)
        staged.remove_segments([leg])
        for start, end in ((leg.start, mid), (mid, leg.end)):
            staged.add_trace(start, end, width=leg.width, layer=leg.layer, net=leg.net_number)
        return [{"net": span.net_name}]

    checked_lengths = []

    def referee(staged):
        legs = _net(staged, "SIG", "B.Cu")
        checked_lengths.append(len(legs))
        if len(legs) == 0:
            return {}
        if len(legs) == 1:
            return {"kct:redundant_copper_staircase": 1}
        return residual

    result = repair_plane_splits(pcb, referee=referee, clean_staircases=cleanup)
    assert checked_lengths[:3] == [0, 1, 2]
    if residual == {}:
        assert result.actions[0].staircase_cleanup == [{"net": "SIG"}]
        assert len(_net(pcb, "SIG", "B.Cu")) == 2
    else:
        assert not result.changed
        assert _geometry(pcb) == original and not pcb.vias


def test_a_referee_rejection_leaves_the_board_editable_and_the_reason_complete(tmp_path: Path):
    """The board goes back exactly as it was, so the next split still sees it."""
    referee = _scores({"clearance": 0, "unconnected": 0}, {"clearance": 1})
    pcb = _load(tmp_path, SPLIT)
    result = repair_plane_splits(pcb, referee=referee)
    assert referee.calls == [0, 1]  # the baseline and the one candidate
    assert result.repaired == 0 and referee.calls.count(1) <= REFEREE_TRIES
    assert len(pcb.segments) == 6 and len(pcb.vias) == 0


def test_without_a_working_referee_nothing_is_edited(tmp_path: Path):
    pcb = _load(tmp_path, SPLIT)
    before = _geometry(pcb)
    result = repair_plane_splits(pcb, referee=lambda _c: None)
    assert result.refused_reason and "referee unavailable" in result.refused_reason
    assert not result.changed and _geometry(pcb) == before
    assert [u.reason for u in result.unrepaired] == ["referee_unavailable"]

    result = repair_plane_splits(pcb, referee=None)
    assert result.refused_reason == "no referee; no edits applied"
    assert not result.changed and _geometry(pcb) == before


def test_a_referee_that_stops_answering_puts_the_transfer_back(tmp_path: Path):
    pcb = _load(tmp_path, SPLIT)
    before = _geometry(pcb)
    result = repair_plane_splits(pcb, referee=_scores(_ok(None), None))
    assert result.repaired == 0 and _geometry(pcb) == before
    (left,) = result.unrepaired
    assert left.reason == "referee_unavailable"


def test_a_rejected_transfer_is_not_tried_again_in_the_same_run(tmp_path: Path):
    """Two signals cross the pour; the referee refuses the first and keeps the
    second.  The refused one is not put to the referee again next round."""
    other = SPLIT.replace('(net 2 "SIG")', '(net 2 "SIG")\n\t(net 3 "SIG2")').replace(
        "\t(gr_rect",
        '\t(footprint "Reduction:R3"\n\t\t(layer "F.Cu")\n\t\t(uuid "00000000-0000-0000-0000-000000000005")\n'
        '\t\t(at 20 2.5)\n\t\t(property "Reference" "R3" (at 2 0) (layer "F.SilkS") (uuid "00000000-0000-0000-0000-0000000000a9"))\n'
        '\t\t(property "Value" "SIG2_A" (at 0 0) (layer "F.Fab") (uuid "00000000-0000-0000-0000-0000000000aa"))\n'
        '\t\t(attr smd)\n\t\t(pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu" "F.Paste" "F.Mask") (net 3 "SIG2") (uuid "00000000-0000-0000-0000-0000000000b5"))\n\t)\n'
        '\t(footprint "Reduction:R4"\n\t\t(layer "F.Cu")\n\t\t(uuid "00000000-0000-0000-0000-000000000006")\n'
        '\t\t(at 20 17.5)\n\t\t(property "Reference" "R4" (at 2 0) (layer "F.SilkS") (uuid "00000000-0000-0000-0000-0000000000ab"))\n'
        '\t\t(property "Value" "SIG2_B" (at 0 0) (layer "F.Fab") (uuid "00000000-0000-0000-0000-0000000000ac"))\n'
        '\t\t(attr smd)\n\t\t(pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu" "F.Paste" "F.Mask") (net 3 "SIG2") (uuid "00000000-0000-0000-0000-0000000000b6"))\n\t)\n'
        '\t(via (at 17.5 10) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1) (uuid "00000000-0000-0000-0000-00000000001d"))\n'
        '\t(segment (start 20 2.5) (end 20 4.5) (width 0.2) (layer "F.Cu") (uuid "00000000-0000-0000-0000-00000000001e") (net 3))\n'
        '\t(segment (start 20 4.5) (end 20 15.5) (width 0.2) (layer "F.Cu") (uuid "00000000-0000-0000-0000-00000000001f") (net 3))\n'
        '\t(segment (start 20 15.5) (end 20 17.5) (width 0.2) (layer "F.Cu") (uuid "00000000-0000-0000-0000-000000000020") (net 3))\n'
        "\t(gr_rect",
    )
    pcb = _load(tmp_path, other)
    (finding,) = _findings(pcb)
    assert "is cut into 3 pad-bearing pieces" in finding.message
    calls: list[set[str]] = []

    def referee(candidate: PCB) -> dict[str, int]:
        calls.append({s.net_name for s in candidate.segments if s.layer == "B.Cu"})
        if len(calls) == 2:  # the first candidate is refused whatever it is
            return {"clearance": 0, "track_dangling": 1}
        return {"clearance": 0, "track_dangling": 0}

    result = repair_plane_splits(pcb, referee=referee)
    assert result.repaired == 1
    refused, kept = (calls[1] - {"GND"}).pop(), (calls[2] - {"GND"}).pop()
    assert {refused, kept} == {"SIG", "SIG2"} and result.actions[0].net_name == kept
    assert (result.pieces[0].before, result.pieces[0].after) == (3, 2)
    assert len(calls) == 3  # the input, one refused, one kept -- the refused one never asked again
    (left,) = result.unrepaired
    assert left.reason == "referee rejected (track_dangling +1)"
    assert f"[{refused}]" in left.detail and f"[{kept}]" not in left.detail


# -- the gates -----------------------------------------------------------------


def test_a_locked_signal_is_never_transferred(tmp_path: Path):
    text = SPLIT.replace(SPAN_LINE, f'(uuid "{SPAN_UUID}") (net 2) (locked yes))')
    assert text != SPLIT
    pcb = _load(tmp_path, text)
    before = _geometry(pcb)
    result = repair_plane_splits(pcb, referee=_scores(_ok(None)))
    assert result.repaired == 0 and _geometry(pcb) == before
    (left,) = result.unrepaired
    assert left.reason == "locked_segment"


def test_a_differential_pair_member_is_never_transferred(tmp_path: Path):
    text = SPLIT.replace('"SIG"', '"USB_D+"').replace(
        '(net 2 "USB_D+")', '(net 2 "USB_D+")\n\t(net 3 "USB_D-")'
    )
    assert text != SPLIT and '"SIG"' not in text
    pcb = _load(tmp_path, text)
    before = _geometry(pcb)
    result = repair_plane_splits(pcb, referee=_scores(_ok(None)))
    assert result.repaired == 0 and _geometry(pcb) == before
    (left,) = result.unrepaired
    assert left.reason == "no_eligible_signal"


def test_a_signal_without_an_interior_node_has_no_via_site(tmp_path: Path):
    """One pad-to-pad segment: both ends are pads, so no via can sit on the span."""
    text = SPLIT
    for uuid in (
        "00000000-0000-0000-0000-000000000014",
        SPAN_UUID,
        "00000000-0000-0000-0000-000000000015",
    ):
        text = re.sub(rf'\t\(segment [^\n]*\(uuid "{uuid}"\) \(net 2\)\)\n', "", text)
    text = text.replace(
        "\t(zone\n",
        '\t(segment (start 15 2.5) (end 15 17.5) (width 0.2) (layer "F.Cu") (uuid "00000000-0000-0000-0000-00000000001a") (net 2))\n\t(zone\n',
    )
    pcb = _load(tmp_path, text)
    assert len(_findings(pcb)) == 1
    result = repair_plane_splits(pcb, referee=_scores(_ok(None)))
    assert result.repaired == 0
    (left,) = result.unrepaired
    assert left.reason == "no_eligible_signal"


def test_only_the_selected_signal_nets_are_transferred(tmp_path: Path):
    pcb = _load(tmp_path, SPLIT)
    result = repair_plane_splits(
        pcb, referee=_scores(_ok(None)), transferable=lambda name: name != "SIG"
    )
    assert result.repaired == 0 and result.unrepaired[0].reason == "no_eligible_signal"
    assert _vias(pcb) == []

    pcb = _load(tmp_path, SPLIT)
    result = repair_plane_splits(
        pcb, referee=_scores(_ok(None)), transferable=lambda name: name == "SIG"
    )
    assert result.repaired == 1


def test_a_via_or_path_that_would_crowd_foreign_copper_is_refused(tmp_path: Path):
    """OTHER tracks on B.Cu: beside the span the via ring is refused; across the
    span the replacement path is."""

    def with_other(segment: str) -> str:
        return SPLIT.replace('(net 2 "SIG")', '(net 2 "SIG")\n\t(net 3 "OTHER")').replace(
            "\t(zone\n", f"\t{segment}\n\t(zone\n"
        )

    beside = '(segment (start 15.5 4.5) (end 15.5 15.5) (width 0.2) (layer "B.Cu") (uuid "00000000-0000-0000-0000-00000000001b") (net 3))'
    across = '(segment (start 10 10) (end 20 10) (width 0.2) (layer "B.Cu") (uuid "00000000-0000-0000-0000-00000000001c") (net 3))'

    pcb = _load(tmp_path, with_other(beside))
    before = _geometry(pcb)
    result = repair_plane_splits(pcb, referee=_scores(_ok(None)))
    assert result.repaired == 0 and _geometry(pcb) == before
    assert result.unrepaired[0].reason.startswith("via too close to track on net OTHER on B.Cu")

    pcb = _load(tmp_path, with_other(across))
    before = _geometry(pcb)
    result = repair_plane_splits(pcb, referee=_scores(_ok(None)))
    assert result.repaired == 0 and _geometry(pcb) == before
    assert result.unrepaired[0].reason.startswith("path too close to track on net OTHER on B.Cu")
    assert "0.000 mm < 0.200 mm" in result.unrepaired[0].reason


def test_a_dry_run_reports_the_plan_and_leaves_the_board_alone(tmp_path: Path):
    pcb = _load(tmp_path, SPLIT)
    before = _geometry(pcb)
    result = repair_plane_splits(pcb, referee=None, dry_run=True)
    assert (result.total_splits, result.repaired) == (1, 1)
    assert result.actions[0].removed == [SPAN_UUID]
    assert result.pieces[0].after == 1
    assert _geometry(pcb) == before and _vias(pcb) == []
    assert result.referee_before is None and result.referee_after is None


# -- via relocation: a layer-change via moves with its two tracks (Issue #11283) --


def test_a_layer_change_via_with_one_track_a_side_is_relocated_with_them(tmp_path: Path):
    seen: list[int] = []

    def referee(candidate: PCB) -> dict[str, int]:
        seen.append(len(candidate.vias))
        return _ok(candidate)

    pcb = _load(tmp_path, VIA_SPLIT)
    assert len(_findings(pcb)) == 1  # the via's F.Cu chain cuts the pour like the span does
    result = repair_plane_splits(pcb, referee=referee)

    assert (result.total_splits, result.repaired, result.unrepaired) == (1, 1, [])
    (action,) = result.actions
    assert action.action == "relocate_via" and action.net_name == "SIG"
    assert (action.layer, action.target_layer) == OUTER_LAYERS
    assert (action.pieces_before, action.pieces_after) == (2, 1)
    # The via comes off with its F.Cu chain and its B.Cu back track, and goes
    # back on where the chain still has track of its own, at the via's own size.
    assert action.removed_vias == [VIA_UUID]
    assert sorted(action.removed) == sorted([CHAIN_UUID, BACK_UUID])
    assert [tuple(v["at"]) for v in action.added_vias] == [(15.0, 15.5)]
    assert [(v["size"], v["drill"]) for v in action.added_vias] == [(0.6, 0.3)]
    # The back track is re-routed from where it is anchored as one path, so no
    # colinear stub stays where the via used to be.
    legs = [(tuple(s["start"]), tuple(s["end"]), s["layer"]) for s in action.added_segments]
    assert legs == [(BACK_VIA, (15.0, 15.5), "B.Cu")]
    assert _net(pcb, "SIG", "F.Cu") == [((15.0, 1.5), BACK_VIA), ((15.0, 15.5), (15.0, 17.5))]
    assert _net(pcb, "SIG", "B.Cu") == [(BACK_VIA, (15.0, 15.5))]
    assert _vias(pcb) == [
        (BACK_VIA, 0.6, 0.3, OUTER_LAYERS, "SIG"),
        ((15.0, 15.5), 0.6, 0.3, OUTER_LAYERS, "SIG"),
    ]
    assert _findings(pcb) == []
    (record,) = result.pieces
    assert record.anchors_before == [["J1.1"], ["J2.1"]]
    assert record.anchors_after == [["J1.1", "J2.1"]]
    assert result.to_dict()["actions"][0]["removed_vias"] == [VIA_UUID]
    # The referee saw the input, then the edited board: one via off, one on.
    assert seen == [2, 2]


def test_a_relocation_goes_to_the_nearest_end_node_that_joins_a_piece(tmp_path: Path):
    """A node halfway down the chain: the pour opens over the via there, so the
    via stops at it, and the lower half's two-via transfer is not taken."""
    pcb = _load(tmp_path, VIA_SPLIT_STEPPED)
    result = repair_plane_splits(pcb, referee=_scores(_ok(None)))
    assert (result.repaired, result.pieces[0].after) == (1, 1)
    (action,) = result.actions
    assert action.action == "relocate_via"
    assert [tuple(v["at"]) for v in action.added_vias] == [(15.0, 10.0)]
    assert sorted(action.removed) == sorted([CHAIN_UUID, BACK_UUID])
    # One via moved and none added.
    assert _vias(pcb) == [
        (BACK_VIA, 0.6, 0.3, OUTER_LAYERS, "SIG"),
        ((15.0, 10.0), 0.6, 0.3, OUTER_LAYERS, "SIG"),
    ]
    assert _net(pcb, "SIG", "B.Cu") == [(BACK_VIA, (15.0, 10.0))]
    assert _net(pcb, "SIG", "F.Cu") == [
        ((15.0, 1.5), BACK_VIA),
        ((15.0, 10.0), (15.0, 15.5)),
        ((15.0, 15.5), (15.0, 17.5)),
    ]


# -- a relocation onto a node that already has a via (Issue #11330) ----------


def test_a_relocation_onto_a_same_net_via_adds_none_and_saves_one_via_there(tmp_path: Path):
    """The chain ends at a SIG through via that takes a branch on to B.Cu: the
    relocation lands on it, the via it moved comes off for good and the saved
    board carries one via there."""
    seen: list[int] = []

    def referee(candidate: PCB) -> dict[str, int]:
        seen.append(len(candidate.vias))
        return _ok(candidate)

    pcb = _load(tmp_path, VIA_SPLIT_END_VIA)
    assert len(_findings(pcb)) == 1  # the chain still cuts the pour
    result = repair_plane_splits(pcb, referee=referee)

    assert (result.total_splits, result.repaired, result.unrepaired) == (1, 1, [])
    (action,) = result.actions
    assert action.action == "relocate_via" and action.net_name == "SIG"
    assert (action.pieces_before, action.pieces_after) == (2, 1)
    assert action.removed_vias == [VIA_UUID]
    assert sorted(action.removed) == sorted([CHAIN_UUID, BACK_UUID])
    assert action.added_vias == []
    assert "onto the existing via at (15.000, 15.500)" in action.detail
    assert _net(pcb, "SIG", "F.Cu") == [((15.0, 1.5), BACK_VIA), (END_VIA, (15.0, 17.5))]
    assert _net(pcb, "SIG", "B.Cu") == [(BACK_VIA, END_VIA), (END_VIA, BRANCH_END)]
    # The referee saw the input, then the edited board: one via off, none on.
    assert seen == [3, 2]
    (record,) = result.pieces
    assert (record.anchors_before, record.anchors_after) == (
        [["J1.1"], ["J2.1"]],
        [["J1.1", "J2.1"]],
    )
    saved = tmp_path / "saved.kicad_pcb"
    pcb.save(saved)
    reloaded = PCB.load(saved)
    assert _vias(reloaded) == [
        (BACK_VIA, 0.6, 0.3, OUTER_LAYERS, "SIG"),
        (END_VIA, 0.6, 0.3, OUTER_LAYERS, "SIG"),
    ]
    assert [v.uuid for v in reloaded.vias if v.position == END_VIA] == [END_VIA_UUID]
    assert _findings(reloaded) == []


def test_a_relocation_onto_an_existing_via_ranks_ahead_of_one_that_adds_a_via(tmp_path: Path):
    """The stepped chain offers the move to its halfway node, which needs a via,
    and the move on to its end node, which has one.  Fewest new vias first, the
    end node wins; without the end via the halfway node does."""
    cands = _candidates(tmp_path, VIA_SPLIT_STEPPED_END_VIA)
    (onto_via, *rest) = cands
    assert (onto_via.removed_vias != (), onto_via.via_b, onto_via.new_vias) == (
        True,
        END_VIA,
        (),
    )
    assert rest and all(len(c.new_vias) == 1 for c in rest)
    (halfway,) = [c for c in rest if c.removed_vias]
    assert (halfway.via_b, halfway.new_vias) == ((15.0, 10.0), ((15.0, 10.0),))

    pcb = _load(tmp_path, VIA_SPLIT_STEPPED_END_VIA)
    result = repair_plane_splits(pcb, referee=_scores(_ok(None)))
    assert (result.repaired, result.pieces[0].after) == (1, 1)
    (action,) = result.actions
    assert action.action == "relocate_via" and action.added_vias == []
    assert _vias(pcb) == [
        (BACK_VIA, 0.6, 0.3, OUTER_LAYERS, "SIG"),
        (END_VIA, 0.6, 0.3, OUTER_LAYERS, "SIG"),
    ]
    assert _net(pcb, "SIG", "B.Cu") == [(BACK_VIA, END_VIA), (END_VIA, BRANCH_END)]


def test_a_via_of_another_net_at_the_destination_is_not_reused(tmp_path: Path):
    """An OTHER through via sits at the chain's end node: it is not the landing
    via, so the move still plans its own there, which the crowd at that node
    refuses; the board keeps every via it had."""
    text = VIA_SPLIT_END_VIA.replace('(net 2 "SIG")', '(net 2 "SIG")\n\t(net 3 "OTHER")').replace(
        END_VIA_LINE, END_VIA_LINE.replace("(net 2)", "(net 3)")
    )
    assert text != VIA_SPLIT_END_VIA
    (cand, *_) = _candidates(tmp_path, text)
    assert (cand.removed_vias != (), cand.new_vias) == (True, (END_VIA,))
    pcb = _load(tmp_path, text)
    before, vias = _geometry(pcb), _vias(pcb)
    result = repair_plane_splits(pcb, referee=_scores(_ok(None)))
    assert result.repaired == 0 and _geometry(pcb) == before and _vias(pcb) == vias
    (left,) = result.unrepaired
    assert left.reason.startswith("via too close to via via@(15.00, 15.50) on net OTHER")


def test_a_crowded_via_slides_along_its_own_track_to_where_it_fits(tmp_path: Path):
    """An OTHER track on F.Cu 0.15 mm from the end node crowds the via there;
    0.8 mm further down, inside the same segment, the ring clears it.  The
    whole segment comes off and its far part goes back on F.Cu as the stub."""
    beside = '(segment (start 15.55 15) (end 15.55 16) (width 0.2) (layer "F.Cu") (uuid "00000000-0000-0000-0000-00000000001b") (net 3))'
    text = VIA_SPLIT.replace('(net 2 "SIG")', '(net 2 "SIG")\n\t(net 3 "OTHER")').replace(
        "\t(zone\n", f"\t{beside}\n\t(zone\n"
    )
    pcb = _load(tmp_path, text)
    result = repair_plane_splits(pcb, referee=_scores(_ok(None)))
    assert (result.repaired, result.pieces[0].after) == (1, 1)
    (action,) = result.actions
    assert [tuple(v["at"]) for v in action.added_vias] == [(15.0, 16.3)]
    stub_uuid = "00000000-0000-0000-0000-000000000015"  # (15, 15.5) -> (15, 17.5) of _HEAD
    assert sorted(action.removed) == sorted([CHAIN_UUID, stub_uuid, BACK_UUID])
    legs = sorted((tuple(s["start"]), tuple(s["end"]), s["layer"]) for s in action.added_segments)
    assert legs == [((15.0, 3.0), (15.0, 16.3), "B.Cu"), ((15.0, 16.3), (15.0, 17.5), "F.Cu")]
    assert _net(pcb, "SIG", "F.Cu") == [((15.0, 1.5), BACK_VIA), ((15.0, 16.3), (15.0, 17.5))]
    assert _net(pcb, "SIG", "B.Cu") == [(BACK_VIA, (15.0, 16.3))]


def test_a_via_with_nowhere_to_slide_to_is_refused_at_the_node(tmp_path: Path):
    """The crowd runs the whole length of the stub and the pad closes the end."""
    beside = '(segment (start 15.55 15) (end 15.55 16.6) (width 0.2) (layer "F.Cu") (uuid "00000000-0000-0000-0000-00000000001b") (net 3))'
    text = VIA_SPLIT.replace('(net 2 "SIG")', '(net 2 "SIG")\n\t(net 3 "OTHER")').replace(
        "\t(zone\n", f"\t{beside}\n\t(zone\n"
    )
    pcb = _load(tmp_path, text)
    before, vias = _geometry(pcb), _vias(pcb)
    result = repair_plane_splits(pcb, referee=_scores(_ok(None)))
    assert result.repaired == 0 and _geometry(pcb) == before and _vias(pcb) == vias
    (left,) = result.unrepaired
    assert left.reason.startswith("via too close to track on net OTHER on F.Cu")
    assert "0.150 mm < 0.200 mm" in left.reason


def test_a_locked_via_is_never_relocated(tmp_path: Path):
    text = VIA_SPLIT.replace(VIA_LINE, f'(uuid "{VIA_UUID}") (locked yes))')
    assert text != VIA_SPLIT
    pcb = _load(tmp_path, text)
    before, vias = _geometry(pcb), _vias(pcb)
    result = repair_plane_splits(pcb, referee=_scores(_ok(None)))
    assert result.repaired == 0 and _geometry(pcb) == before and _vias(pcb) == vias
    (left,) = result.unrepaired
    assert left.reason == "locked_via"


def test_a_via_in_a_locked_group_is_never_relocated(tmp_path: Path):
    text = VIA_SPLIT.replace(
        "\t(zone\n",
        '\t(group "" (id "00000000-0000-0000-0000-0000000000c1") (locked yes)'
        f' (members "{VIA_UUID}"))\n\t(zone\n',
    )
    assert text != VIA_SPLIT
    pcb = _load(tmp_path, text)
    before, vias = _geometry(pcb), _vias(pcb)
    result = repair_plane_splits(pcb, referee=_scores(_ok(None)))
    assert result.repaired == 0 and _geometry(pcb) == before and _vias(pcb) == vias
    (left,) = result.unrepaired
    assert left.reason == "locked_via"


def test_a_locked_back_track_is_never_relocated_with_its_via(tmp_path: Path):
    text = VIA_SPLIT.replace(BACK_LINE, f'(uuid "{BACK_UUID}") (locked yes) (net 2))')
    assert text != VIA_SPLIT
    pcb = _load(tmp_path, text)
    before, vias = _geometry(pcb), _vias(pcb)
    result = repair_plane_splits(pcb, referee=_scores(_ok(None)))
    assert result.repaired == 0 and _geometry(pcb) == before and _vias(pcb) == vias
    (left,) = result.unrepaired
    assert left.reason == "locked_segment"


def test_a_via_that_is_a_junction_on_the_back_layer_stays(tmp_path: Path):
    """Two back tracks meet the via: there is no single one to re-route."""
    text = VIA_SPLIT.replace(
        "\t(zone\n",
        '\t(segment (start 15 4.4) (end 16.5 4.4) (width 0.2) (layer "B.Cu")'
        ' (uuid "00000000-0000-0000-0000-00000000001d") (net 2))\n\t(zone\n',
    )
    pcb = _load(tmp_path, text)
    before, vias = _geometry(pcb), _vias(pcb)
    result = repair_plane_splits(pcb, referee=_scores(_ok(None)))
    assert result.repaired == 0 and _geometry(pcb) == before and _vias(pcb) == vias
    (left,) = result.unrepaired
    assert left.reason == "no_eligible_signal"


def test_a_relocated_via_or_its_path_that_would_crowd_foreign_copper_is_refused(tmp_path: Path):
    """OTHER tracks on B.Cu: beside the new via site the ring is refused; across
    the back track's replacement path the path is."""

    def with_other(segment: str) -> str:
        return VIA_SPLIT.replace('(net 2 "SIG")', '(net 2 "SIG")\n\t(net 3 "OTHER")').replace(
            "\t(zone\n", f"\t{segment}\n\t(zone\n"
        )

    beside = '(segment (start 15.5 14.5) (end 15.5 16.5) (width 0.2) (layer "B.Cu") (uuid "00000000-0000-0000-0000-00000000001b") (net 3))'
    across = '(segment (start 10 7) (end 20 7) (width 0.2) (layer "B.Cu") (uuid "00000000-0000-0000-0000-00000000001c") (net 3))'

    pcb = _load(tmp_path, with_other(beside))
    before, vias = _geometry(pcb), _vias(pcb)
    result = repair_plane_splits(pcb, referee=_scores(_ok(None)))
    assert result.repaired == 0 and _geometry(pcb) == before and _vias(pcb) == vias
    assert result.unrepaired[0].reason.startswith("via too close to track on net OTHER on B.Cu")

    pcb = _load(tmp_path, with_other(across))
    before, vias = _geometry(pcb), _vias(pcb)
    result = repair_plane_splits(pcb, referee=_scores(_ok(None)))
    assert result.repaired == 0 and _geometry(pcb) == before and _vias(pcb) == vias
    assert result.unrepaired[0].reason.startswith("path too close to track on net OTHER on B.Cu")
    assert "0.000 mm < 0.200 mm" in result.unrepaired[0].reason


def test_a_relocation_the_referee_rejects_puts_the_via_back(tmp_path: Path):
    pcb = _load(tmp_path, VIA_SPLIT)
    before, vias = _geometry(pcb), _vias(pcb)
    result = repair_plane_splits(
        pcb, referee=_scores(_ok(None), {"clearance": 0, "unconnected": 1})
    )
    assert result.repaired == 0 and _geometry(pcb) == before and _vias(pcb) == vias
    (left,) = result.unrepaired
    assert left.reason == "referee rejected (unconnected +1)"
    assert "via relocation" in left.detail


def test_a_dry_run_reports_the_relocation_and_leaves_the_via_alone(tmp_path: Path):
    pcb = _load(tmp_path, VIA_SPLIT)
    before, vias = _geometry(pcb), _vias(pcb)
    result = repair_plane_splits(pcb, referee=None, dry_run=True)
    assert (result.total_splits, result.repaired) == (1, 1)
    assert result.actions[0].action == "relocate_via"
    assert result.actions[0].removed_vias == [VIA_UUID]
    assert result.pieces[0].after == 1
    assert _geometry(pcb) == before and _vias(pcb) == vias


# -- the CLI ---------------------------------------------------------------


@pytest.fixture
def no_native(monkeypatch):
    monkeypatch.setattr(
        repair_plane_split_cmd, "native_counts", lambda *a, **kw: {"unconnected": 0}
    )
    monkeypatch.setattr(repair_plane_split_cmd, "rule_set_counts", lambda *a, **kw: {})
    from kicad_tools.cli import runner

    monkeypatch.setattr(runner, "run_refill_zones", lambda *a, **kw: _Refilled())


class _Refilled:
    success = True
    stderr = ""


def _main(argv: list[str]) -> int:
    from kicad_tools.cli import main

    return main(argv)


def test_cli_reports_and_saves_the_transfer(tmp_path: Path, capsys, no_native):
    board = tmp_path / "board.kicad_pcb"
    board.write_text(SPLIT)
    out = tmp_path / "fixed.kicad_pcb"
    assert _main(["repair-plane-split", str(board), "-o", str(out)]) == 0
    text = capsys.readouterr().out
    assert "Split: zone [GND] on F.Cu -- 2 pad-bearing piece(s)" in text
    assert "1. transferred [SIG] from F.Cu to B.Cu" in text
    assert "2 -> 1 pad-bearing pieces" in text
    assert "[1, 1] -> 1 piece(s) [2]" in text
    assert "Every split repaired." in text
    saved = PCB.load(out)
    assert _net(saved, "SIG", "B.Cu") == [(SPAN[0], SPAN[1])]
    assert sorted(v.position for v in saved.vias) == [SPAN[0], SPAN[1]]
    assert board.read_text() == SPLIT  # -o leaves the input alone


def test_cli_keeps_the_other_two_controls(tmp_path: Path, capsys, no_native):
    board = tmp_path / "keepout.kicad_pcb"
    board.write_text(KEEPOUT)
    assert _main(["repair-plane-split", str(board)]) == 2
    out = capsys.readouterr().out
    assert "Left alone: 1" in out and "via in keepout" in out
    assert "1 split(s) remain." in out
    assert board.read_text() == KEEPOUT

    board = tmp_path / "continuous.kicad_pcb"
    board.write_text(CONTINUOUS)
    capsys.readouterr()
    assert _main(["repair-plane-split", str(board)]) == 0
    out = capsys.readouterr().out
    assert "No plane split found. Nothing to repair." in out
    assert "Transfers kept: 0" in out
    assert board.read_text() == CONTINUOUS


def test_cli_exit_is_2_when_the_referee_cannot_run(tmp_path: Path, capsys, monkeypatch):
    monkeypatch.setattr(repair_plane_split_cmd, "native_counts", lambda *a, **kw: None)
    from kicad_tools.cli import runner

    monkeypatch.setattr(runner, "run_refill_zones", lambda *a, **kw: _Refilled())
    board = tmp_path / "board.kicad_pcb"
    board.write_text(SPLIT)
    assert _main(["repair-plane-split", str(board)]) == 2
    out = capsys.readouterr().out
    assert "Refused: referee unavailable" in out
    assert board.read_text() == SPLIT


@pytest.mark.parametrize("in_place", [True, False])
def test_final_refill_failure_preserves_the_board_and_receipt(
    tmp_path: Path, capsys, no_native, monkeypatch, in_place: bool
):
    from types import SimpleNamespace

    from kicad_tools.cli import runner

    def refill(probe, **kwargs):
        if probe.parent.name.startswith("kct_planesave_"):
            return SimpleNamespace(success=False, stderr="final refill failed")
        return _Refilled()

    monkeypatch.setattr(runner, "run_refill_zones", refill)
    board = tmp_path / "board.kicad_pcb"
    board.write_text(SPLIT)
    out = board if in_place else tmp_path / "prior.kicad_pcb"
    if not in_place:
        out.write_text(CONTINUOUS)
    prior = out.read_bytes()
    rc = _main(["repair-plane-split", str(board), "-o", str(out), "--format", "json"])
    report = json.loads(capsys.readouterr().out)
    assert rc == report["exit_status"] == 2
    assert not report["saved"] and not report["changed"] and report["actions"] == []
    assert report["referee_after"] == report["referee_before"]
    assert report["pieces"][0]["after"] == report["pieces"][0]["before"]
    assert report["unrepaired"][0]["reason"] == "final_refill_failed"
    assert out.read_bytes() == prior and board.read_text() == SPLIT


def test_cli_json_is_one_document(tmp_path: Path, capsys, no_native):
    board = tmp_path / "board.kicad_pcb"
    board.write_text(SPLIT)
    assert _main(["repair-plane-split", str(board), "--format", "json"]) == 0
    document = json.loads(capsys.readouterr().out)
    assert document["command"] == "repair-plane-split"
    assert (document["total_splits"], document["repaired"], document["splits_remaining"]) == (
        1,
        1,
        0,
    )
    assert document["saved"] and document["dry_run"] is False
    assert document["actions"][0]["net"] == "SIG"
    assert document["pieces"][0]["contacts_after"] == [2]
    assert document["unrepaired"] == []

    board.write_text(CONTINUOUS)
    capsys.readouterr()
    assert _main(["repair-plane-split", str(board), "--format", "json"]) == 0
    document = json.loads(capsys.readouterr().out)
    assert (document["total_splits"], document["repaired"], document["saved"]) == (0, 0, False)


def test_cli_dry_run_plans_without_a_referee(tmp_path: Path, capsys, monkeypatch):
    def never(*_a, **_k):
        pytest.fail("a dry run must not call the referee")

    monkeypatch.setattr(repair_plane_split_cmd, "native_counts", never)
    board = tmp_path / "board.kicad_pcb"
    board.write_text(SPLIT)
    assert _main(["repair-plane-split", str(board), "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "(dry run: nothing written)" in out and "Transfers kept: 1" in out
    assert board.read_text() == SPLIT


def test_cli_referee_scores_the_saved_refilled_board(tmp_path: Path, monkeypatch):
    """Native counts and kct check's rules, both on a probe that was refilled first."""
    seen: list[Path] = []
    rule_calls: list[tuple[Path, Path | None]] = []

    def refill(probe: Path) -> bool:
        seen.append(probe)
        return True

    def record_rules(project: Path, *, pcb: PCB, **_kwargs) -> dict[str, int]:
        rule_calls.append((project, pcb._path))
        return {"kct:pour_slot": 1}

    monkeypatch.setattr(
        repair_plane_split_cmd,
        "native_counts",
        lambda probe, *, refill=True: {"unconnected": 0} if not refill and probe in seen else None,
    )
    monkeypatch.setattr(repair_plane_split_cmd, "rule_set_counts", record_rules)
    board = tmp_path / "board.kicad_pcb"
    board.write_text(SPLIT)
    pcb = PCB.load(board)
    referee = repair_plane_split_cmd.make_referee(
        board, manufacturer="jlcpcb", layers=2, refiller=refill
    )
    assert referee(pcb) == {"unconnected": 0, "plotted_regions": 0, "kct:pour_slot": 1}
    assert rule_calls == [(board, seen[0])]  # source rules, refilled candidate geometry
    assert (pcb._path, pcb._source_path) == (
        board,
        board.absolute(),
    )  # the probe save moved nothing
    assert board.read_text() == SPLIT


def test_cli_referee_puts_back_a_transfer_that_raises_a_kct_finding(
    tmp_path: Path, capsys, monkeypatch
):
    calls: list[int] = []

    def rule_set_counts(*_a, **_k):
        calls.append(1)
        return {"kct:sharp_trace_corner": 1} if len(calls) > 1 else {}

    monkeypatch.setattr(
        repair_plane_split_cmd, "native_counts", lambda *a, **kw: {"unconnected": 0}
    )
    monkeypatch.setattr(repair_plane_split_cmd, "rule_set_counts", rule_set_counts)
    from kicad_tools.cli import runner

    monkeypatch.setattr(runner, "run_refill_zones", lambda *a, **kw: _Refilled())
    board = tmp_path / "board.kicad_pcb"
    board.write_text(SPLIT)
    assert _main(["repair-plane-split", str(board)]) == 2
    out = capsys.readouterr().out
    assert "referee rejected (kct:sharp_trace_corner +1)" in out
    assert board.read_text() == SPLIT


def test_cli_referee_puts_back_a_transfer_that_adds_a_plotted_region(
    tmp_path: Path, capsys, monkeypatch
):
    """KiCad's fill is the judge of the contact groups: a transfer whose refilled
    board plots one more region than before is put back."""
    plotted: list[int] = []

    def plotted_contacts(_pcb):
        plotted.append(1)
        if len(plotted) == 1:  # the input: two plotted regions
            return {("GND", "F.Cu"): [1, 1]}
        return {("GND", "F.Cu"): [2, 1, 1]}  # the candidate: three

    monkeypatch.setattr(repair_plane_split_cmd, "plotted_contacts", plotted_contacts)
    monkeypatch.setattr(
        repair_plane_split_cmd, "native_counts", lambda *a, **kw: {"unconnected": 0}
    )
    monkeypatch.setattr(repair_plane_split_cmd, "rule_set_counts", lambda *a, **kw: {})
    from kicad_tools.cli import runner

    monkeypatch.setattr(runner, "run_refill_zones", lambda *a, **kw: _Refilled())
    board = tmp_path / "board.kicad_pcb"
    board.write_text(SPLIT)
    assert _main(["repair-plane-split", str(board)]) == 2
    out = capsys.readouterr().out
    assert "referee rejected (plotted_regions +1)" in out
    assert board.read_text() == SPLIT


def test_cli_transferable_filters(tmp_path: Path, capsys, no_native):
    board = tmp_path / "board.kicad_pcb"
    board.write_text(SPLIT)
    assert _main(["repair-plane-split", str(board), "--exclude-net", "SIG"]) == 2
    assert "no_eligible_signal" in capsys.readouterr().out
    assert _main(["repair-plane-split", str(board), "--net", "SIG"]) == 0
    assert "Every split repaired." in capsys.readouterr().out


def test_cli_missing_board_is_an_error(tmp_path: Path, capsys):
    from kicad_tools.cli.repair_plane_split_cmd import run_repair_plane_split_command

    class Args:
        pcb = str(tmp_path / "absent.kicad_pcb")

    assert run_repair_plane_split_command(Args()) == 2  # type: ignore[arg-type]
    assert "not found" in capsys.readouterr().err


# -- native controls ---------------------------------------------------------


needs_kicad = pytest.mark.skipif(
    not shutil.which("kicad-cli"), reason="native DRC requires kicad-cli"
)


def _native(board: Path, tmp_path: Path, *, refill: bool = True) -> dict:
    from kicad_tools.cli.runner import run_drc

    report = tmp_path / f"{board.stem}-drc.json"
    run_drc(board, output_path=report, format="json", schematic_parity=False, refill_zones=refill)
    return json.loads(report.read_text())


def _native_types(report: dict) -> list[str]:
    return sorted(v["type"] for v in report["violations"] if v["type"] != "lib_footprint_issues")


def _assert_native_clean(report: dict) -> None:
    # Hand-written footprints carry lib_footprint_issues (the environment, not the
    # board: issue #6962); everything else must be absent, and nothing may be open.
    assert _native_types(report) == []
    assert report["unconnected_items"] == []
    assert all(v["type"] == "lib_footprint_issues" for v in report["violations"])


@needs_kicad
@pytest.mark.parametrize(("minimum", "allowed"), [("0.80mm", False), ("0.10mm", True)])
def test_public_repair_checks_new_vias_against_the_source_spec(
    tmp_path: Path, capsys, minimum: str, allowed: bool
):
    board = tmp_path / "output" / "split.kicad_pcb"
    board.parent.mkdir()
    board.write_text(SPLIT)
    (tmp_path / "project.kct").write_text(
        "kct_version: '1.0'\n"
        "project:\n"
        "  name: Plane split control\n"
        "  artifacts:\n"
        "    pcb_routed: output/split.kicad_pcb\n"
        "requirements:\n"
        "  manufacturing:\n"
        f"    min_via: {minimum}\n"
        f"    min_drill: {minimum}\n"
    )

    rc = _main(["repair-plane-split", str(board), "--format", "json"])
    report = json.loads(capsys.readouterr().out)
    assert report["saved"] is allowed
    if allowed:
        assert rc == 0
        assert [(v.size, v.drill) for v in PCB.load(board).vias] == [(0.6, 0.3)] * 2
    else:
        assert rc == 2
        assert board.read_text() == SPLIT
        (refusal,) = report["unrepaired"]
        assert "kct:spec_conformance_min_via +1" in refusal["reason"]
        assert "kct:spec_conformance_min_drill +1" in refusal["reason"]


@needs_kicad
@pytest.mark.parametrize("name", ["split", "keepout", "continuous"])
def test_controls_start_with_zero_native_violations_and_opens(tmp_path: Path, name: str):
    board = tmp_path / f"{name}.kicad_pcb"
    board.write_text({"split": SPLIT, "keepout": KEEPOUT, "continuous": CONTINUOUS}[name])
    _assert_native_clean(_native(board, tmp_path))


@needs_kicad
def test_control_1_ends_with_zero_native_violations_and_opens(tmp_path: Path):
    board = tmp_path / "split.kicad_pcb"
    board.write_text(SPLIT)
    from kicad_tools.cli.runner import run_refill_zones

    referee = repair_plane_split_cmd.make_referee(board, rule_set=False)
    pcb = PCB.load(board)
    baseline = referee(pcb)
    assert baseline == {"unconnected": 0, "plotted_regions": 2}  # two plotted regions, one pad each
    result = repair_plane_splits(pcb, referee=referee)
    assert result.repaired == 1
    assert result.referee_after == {"unconnected": 0, "plotted_regions": 1}
    saved = tmp_path / "saved.kicad_pcb"
    pcb.save(saved)
    assert run_refill_zones(
        saved, require_save=True
    ).success  # what the CLI does before handing over
    _assert_native_clean(_native(saved, tmp_path, refill=False))  # the saved board, as written
    # The plotted regions of the saved, refilled board: one region, both contacts.
    assert repair_plane_split_cmd.plotted_contacts(PCB.load(saved)) == {("GND", "F.Cu"): [2]}


@needs_kicad
def test_controls_2_and_3_end_with_zero_native_violations_and_opens(tmp_path: Path):
    from kicad_tools.cli.runner import run_refill_zones

    for name, text, repaired in (("keepout", KEEPOUT, 0), ("continuous", CONTINUOUS, 0)):
        board = tmp_path / f"{name}.kicad_pcb"
        board.write_text(text)
        referee = repair_plane_split_cmd.make_referee(board, rule_set=False)
        pcb = PCB.load(board)
        result = repair_plane_splits(pcb, referee=referee)
        assert result.repaired == repaired
        saved = tmp_path / f"{name}-saved.kicad_pcb"
        pcb.save(saved)
        assert run_refill_zones(saved, require_save=True).success
        _assert_native_clean(_native(saved, tmp_path, refill=False))
    plotted = repair_plane_split_cmd.plotted_contacts(
        PCB.load(tmp_path / "continuous-saved.kicad_pcb")
    )
    assert plotted == {("GND", "F.Cu"): [2]}


@needs_kicad
@pytest.mark.parametrize("text", [VIA_SPLIT, VIA_SPLIT_END_VIA])
def test_via_split_control_starts_and_ends_with_zero_native_violations_and_opens(
    tmp_path: Path, text: str
):
    from kicad_tools.cli.runner import run_refill_zones

    board = tmp_path / "via-split.kicad_pcb"
    board.write_text(text)
    _assert_native_clean(_native(board, tmp_path))
    referee = repair_plane_split_cmd.make_referee(board, rule_set=False)
    pcb = PCB.load(board)
    assert referee(pcb) == {"unconnected": 0, "plotted_regions": 2}
    result = repair_plane_splits(pcb, referee=referee)
    assert result.repaired == 1
    assert result.referee_after == {"unconnected": 0, "plotted_regions": 1}
    saved = tmp_path / "via-split-saved.kicad_pcb"
    pcb.save(saved)
    assert run_refill_zones(saved, require_save=True).success
    _assert_native_clean(_native(saved, tmp_path, refill=False))
    assert repair_plane_split_cmd.plotted_contacts(PCB.load(saved)) == {("GND", "F.Cu"): [2]}


# -- the Board 03 plan ----------------------------------------------------------


BOARD03 = Path(__file__).resolve().parent.parent / "boards" / "03-usb-joystick" / "output"


@needs_kicad
@pytest.mark.timeout(300)
def test_public_repair_rejoins_the_reported_board03_ground_region(tmp_path: Path, capsys):
    """Exercise the saved Board 03 replay of routing plan 57959a38…adcc from #11100."""
    import hashlib
    import tarfile

    for filename in (
        "fabrication_overrides.json",
        "fp-lib-table",
        "manufacturing-requirements.json",
        "usb_joystick.kicad_pro",
        "usb_joystick.kicad_sch",
    ):
        shutil.copy2(BOARD03 / filename, tmp_path / filename)
    for library in ("footprints", "3dshapes"):
        shutil.copytree(BOARD03 / library, tmp_path / library)
    fixture = Path(__file__).parent / "fixtures" / "board03_plane_split_11100.tar.xz"
    with tarfile.open(fixture) as archive:
        for member in (
            "usb_joystick_routed.kicad_pcb",
            "usb_joystick_routed.kicad_pro",
            "usb_joystick_routed.kicad_dru",
            "net_class_map.json",
        ):
            data = archive.extractfile(member)
            assert data is not None
            (tmp_path / member).write_bytes(data.read())

    board = tmp_path / "usb_joystick_routed.kicad_pcb"
    assert hashlib.sha256(board.read_bytes()).hexdigest() == (
        "47f2abcd84e1f067c6d2cfcd17e03b7406ea2449fdd290e838bc05df2ceac66e"
    )
    # ISP_MISO's one-via relocation (Issue #11283) sorts before the two-via
    # BTN2 transfer; excluded, this is the BTN2 transfer of #11100 on its own.
    rc = _main(
        [
            "repair-plane-split",
            str(board),
            "--mfr",
            "jlcpcb",
            "--layers",
            "4",
            "--exclude-net",
            "ISP_MISO",
            "--max-transfers",
            "1",
            "--format",
            "json",
        ]
    )
    report = json.loads(capsys.readouterr().out)
    assert rc == 2 and report["saved"] and report["unrepaired"]
    (action,) = report["actions"]
    assert action["net"] == "BTN2" and action["staircase_cleanup"][0]["net"] == "BTN2"
    # The cleanup record's detail names the added legs where the record puts
    # them, in sheet coordinates (Issue #11400).
    (ox, oy), (cleanup,) = PCB.load(board).board_origin, action["staircase_cleanup"]
    assert (ox, oy) != (0.0, 0.0)
    legs = [(tuple(s["start"]), tuple(s["end"])) for s in cleanup["added"]]
    ends = [legs[0][0], *(end for _start, end in legs)]
    path = " -> ".join(f"({x:.3f}, {y:.3f})" for x, y in ends)
    assert cleanup["detail"].endswith(": " + path)
    assert not cleanup["detail"].endswith(
        ": " + " -> ".join(f"({x - ox:.3f}, {y - oy:.3f})" for x, y in ends)
    )
    assert report["plotted_contacts_before"]["GND/F.Cu"] == [41, 2, 2, 2, 2]
    assert report["plotted_contacts_after"]["GND/F.Cu"] == [43, 2, 2, 2]
    for layer in ("GND/B.Cu", "GND/In1.Cu"):
        assert (
            report["plotted_contacts_before"][layer]
            == report["plotted_contacts_after"][layer]
            == [13]
        )
    assert all(n <= report["referee_before"].get(k, 0) for k, n in report["referee_after"].items())
    _assert_native_clean(_native(board, tmp_path, refill=False))
    _assert_native_clean(_native(board, tmp_path, refill=True))


@pytest.mark.skipif(not (BOARD03 / "usb_joystick_routed.kicad_pcb").exists(), reason="no Board 03")
@pytest.mark.timeout(300)
def test_board03_plan_transfers_the_shortest_spans_and_joins_the_u1_23_pocket(tmp_path: Path):
    """The pre-reissue Board 03 plan (``tests/fixtures/board03_pre8900.py``; the
    #8900 reissue applied the repair), planned geometrically (no referee): the U1.23
    pocket the issue describes is joined by a BTN2 transfer, and the USB
    connector regions by VBUS transfers; the U1.5 pocket goes first, to the
    ISP_MISO via relocation that needs one via (Issue #11283).

    The project's ``.kicad_dru`` keeps 0.3 mm around the GND pours (the zones
    say 0.2) and the planner carves at that, so the pour reads as seven pieces
    here and the spans that join only at 0.2 are not planned."""
    from kicad_tools.router.board_clearance_rules import BoardClearanceRules
    from tests.fixtures import board03_pre8900

    board = board03_pre8900.extract(tmp_path)
    pcb = PCB.load(board)
    result = repair_plane_splits(
        pcb, referee=None, clearances=BoardClearanceRules.from_board(board), dry_run=True
    )
    assert result.total_splits == 2  # the F.Cu pour and the B.Cu pour
    front = next(p for p in result.pieces if p.layer == "F.Cu")
    assert front.before == 7
    assert sorted((len(a) for a in front.anchors_before), reverse=True) == [33, 4, 4, 2, 2, 2, 2]
    assert (front.after, sorted((len(a) for a in front.anchors_after), reverse=True)) == (
        1,
        [49],
    )
    joined = max(front.anchors_after, key=len)
    assert {
        "U2.2",
        "via@(146.47, 67.85)",
        "U1.23",
        "U1.5",
        "via@(142.67, 92.30)",
        "J1.A12",
        "J1.B1",
    } <= set(joined)
    transfers = [a.net_name for a in result.actions]
    assert "BTN2" in transfers and transfers.count("VBUS") >= 2
    assert (result.actions[0].action, transfers[0]) == ("relocate_via", "ISP_MISO")
    assert all((a.layer, a.target_layer) == OUTER_LAYERS for a in result.actions)
    # The 1.37 mm BTN2 and VBUS spans join only at the zone's own 0.2 mm: at
    # the project's 0.3 mm they leave a neck under the min_thickness.
    for action in result.actions:
        assert (action.net_name, round(action.removed_mm, 3)) not in {
            ("BTN2", 1.366),
            ("VBUS", 1.366),
        }
    # Every transfer lands on its vias: each path runs from one via centre to
    # the other, and its only other point is an elbow shared by its two legs.
    # A relocation's path runs from its back track's anchor to the one via it
    # moved, and the kept stub starts on that via.
    for action in result.actions:
        centres = [tuple(v["at"]) for v in action.added_vias]
        legs = [(tuple(s["start"]), tuple(s["end"]), s["layer"]) for s in action.added_segments]
        if action.action == "relocate_via":
            (centre,) = centres
            path = [leg for leg in legs if leg[2] == action.target_layer]
            stub = [leg for leg in legs if leg[2] == action.layer]
            assert len(path) in (1, 2) and path[-1][1] == centre and path[0][0] != centre
            assert all(centre not in leg for leg in path[:-1]) and path[0][0] not in centres
            assert stub and all(leg[0] == centre for leg in stub)
            continue
        if action.action == "slide_via" or "anchored on through-hole pad" in action.detail:
            continue
        assert len(centres) == 2
        legs = [leg[:2] for leg in legs]
        assert len(legs) in (1, 2)
        assert legs[0][0] in centres and legs[-1][1] in centres and legs[0][0] != legs[-1][1]
        ends = [p for leg in legs for p in leg]
        assert all(ends.count(p) == (2 if p not in centres else 1) for p in ends)
    slide, reroute = result.actions[-2:]
    assert (slide.action, slide.net_name) == ("slide_via", "USB_D+")
    assert (reroute.action, reroute.net_name) == ("transfer_to_layer", "USB_CC1")
    assert "anchored on through-hole pad J1.A5" in reroute.detail
    assert [round(c, 6) for c in slide.added_vias[0]["at"]] == [145.746447, 65.853553]
    assert len(reroute.added_vias) == 1


# -- the staged Board 03 of #11260: the ISP_MISO via (Issue #11283) ----------


#: The ISP_MISO layer-change via whose F.Cu chain closes the U1.5 pocket.
STAGED_VIA = "f0c50384-9781-5db4-a6f8-bd66609934bc"
#: The published plan with the BTN2/VBUS and VCC-neck patches applied (plan
#: ``c1d41894…`` of #11260), its copper sorted so KiCad's record order on the
#: fixture does not matter.
STAGED_PLAN_DIGEST = "d44a666058ba848c5b5c782e1debd624c399567eac060aa86ed2cae567ea456a"


@pytest.fixture(scope="module")
def staged_plan(tmp_path_factory) -> bytes:
    """The #11100 fixture's routing plan with both Board 03 patches applied."""
    import subprocess

    scratch = tmp_path_factory.mktemp("board03-staged")
    root = Path(__file__).resolve().parent.parent
    board03 = root / "boards" / "03-usb-joystick"
    plan = scratch / "routing-plan.json"
    runpy.run_path(str(board03 / "routing_plan.py"))["save_plan"](_staged_fixture(scratch), plan)
    subprocess.run(["git", "init", "-q"], cwd=scratch, check=True)
    for patch in (
        root / "tests" / "fixtures" / "board03_btn2_vbus_8900.patch",
        board03 / "engineering" / "u1-vcc-neck-11071.patch",
    ):
        subprocess.run(["git", "apply", str(patch)], cwd=scratch, check=True)
    data = json.loads(plan.read_bytes())
    assert (
        hashlib.sha256(
            json.dumps({**data, "copper": sorted(data["copper"])}, sort_keys=True).encode()
        ).hexdigest()
        == STAGED_PLAN_DIGEST
    )
    return plan.read_bytes()


def _staged_fixture(scratch: Path) -> Path:
    """The #11100 Board 03 fixture (the published layout) and its project rules."""
    with tarfile.open(
        Path(__file__).parent / "fixtures" / "board03_plane_split_11100.tar.xz"
    ) as archive:
        for member in (
            "usb_joystick_routed.kicad_pcb",
            "usb_joystick_routed.kicad_pro",
            "usb_joystick_routed.kicad_dru",
        ):
            data = archive.extractfile(member)
            assert data is not None
            (scratch / member).write_bytes(data.read())
    return scratch / "usb_joystick_routed.kicad_pcb"


def _staged_board03(tmp_path: Path, staged_plan: bytes) -> Path:
    """The staged Board 03 of #11260 as the #11100 fixture carries its copper.

    The staged PCB is a producer output; its copper is the published plan's
    records with the BTN2/VBUS and VCC-neck patches applied, so the patched
    plan's records replace the fixture board's own in their ``(net "NAME")``
    form, as ``apply_plan`` does minus the per-board net numbering.  The
    planner reads copper, pads and pour outlines, never the fill.
    """
    from kicad_tools.sexp import parse_file, parse_string, serialize_sexp

    board = _staged_fixture(tmp_path)
    data = json.loads(staged_plan)
    doc = parse_file(board)
    doc.children = [n for n in doc.children if n.name not in {"segment", "via", "arc"}]
    for row in data["copper"]:
        doc.add(parse_string(row))
    plan_api = runpy.run_path(str(BOARD03.parent / "routing_plan.py"))
    for fp in doc.find_children("footprint"):
        replacements = [parse_string(s) for s in data["silkscreen"][plan_api["_reference"](fp)]]
        fp.children = [n for n in fp.children if not plan_api["_silk_text"](n)]
        for node in replacements:
            fp.add(node)
    board.write_text(serialize_sexp(doc))
    return board


def test_staged_board03_dry_run_derives_the_u1_5_repair_and_leaves_the_input_alone(
    tmp_path: Path, staged_plan: bytes
):
    """The issue's dry run: one ISP_MISO candidate that joins U1.5, nothing written."""
    from kicad_tools.router.board_clearance_rules import BoardClearanceRules

    board = _staged_board03(tmp_path, staged_plan)
    before = board.read_bytes()
    result = repair_plane_splits(
        PCB.load(board),
        referee=None,
        clearances=BoardClearanceRules.from_board(board),
        dry_run=True,
        transferable=lambda name: name == "ISP_MISO",
    )
    assert (result.total_splits, result.repaired) == (1, 1)
    (front,) = result.pieces
    assert sorted(map(len, front.anchors_before), reverse=True) == [45, 2, 2]
    assert sorted(map(len, front.anchors_after), reverse=True) == [47, 2]
    assert {"U1.5", "via@(147.30, 78.57)"} <= set(max(front.anchors_after, key=len))
    (action,) = result.actions
    assert (action.action, action.net_name) == ("relocate_via", "ISP_MISO")
    assert (action.layer, action.target_layer) == OUTER_LAYERS
    assert (action.pieces_before, action.pieces_after) == (3, 2)
    assert action.removed_vias == [STAGED_VIA]
    # R4.2 crowds the via at the chain's first node (0.080 mm), so it slid
    # 0.4 mm on along its own next segment, whose far part stayed on F.Cu; the
    # back track was re-routed from the anchor via as one 45-then-straight path.
    assert [tuple(v["at"]) for v in action.added_vias] == [(147.3, 75.5)]
    legs = sorted((tuple(s["start"]), tuple(s["end"]), s["layer"]) for s in action.added_segments)
    assert legs == [
        ((143.7, 77.5), (145.7, 75.5), "B.Cu"),
        ((145.7, 75.5), (147.3, 75.5), "B.Cu"),
        ((147.3, 75.5), (147.3, 73.9), "F.Cu"),
    ]
    assert board.read_bytes() == before


@pytest.mark.timeout(300)
def test_rejected_usb_repair_preserves_the_accepted_isp_relocation(
    tmp_path: Path, staged_plan: bytes
):
    from kicad_tools.router.board_clearance_rules import BoardClearanceRules

    board = _staged_board03(tmp_path, staged_plan)
    pcb = PCB.load(board)
    launch_via = "b02c026e-7b00-56a6-8bd3-154b0f7e49ff"
    cc1_segment = "aa2b5573-e3fd-5737-a9ef-9991839d2d7c"
    accepted = None
    refused = 0

    def referee(candidate: PCB) -> dict[str, int]:
        nonlocal accepted, refused
        vias = {v.uuid for v in candidate.vias}
        if STAGED_VIA in vias:
            return {}
        if launch_via in vias:
            accepted = (_geometry(candidate), _vias(candidate))
            return {}
        assert cc1_segment not in {s.uuid for s in candidate.segments}
        refused += 1
        return {"clearance": 1}

    result = repair_plane_splits(
        pcb,
        referee=referee,
        clearances=BoardClearanceRules.from_board(board),
        transferable=lambda name: name in {"ISP_MISO", "USB_D+", "USB_CC1"},
        max_span_mm=60.0,
    )
    assert [(a.action, a.net_name) for a in result.actions] == [("relocate_via", "ISP_MISO")]
    assert refused > 0
    assert (_geometry(pcb), _vias(pcb)) == accepted
    assert sorted(map(len, result.pieces[0].anchors_after), reverse=True) == [47, 2]


@needs_kicad
@pytest.mark.timeout(300)
def test_public_repair_relocates_the_staged_board03_isp_miso_via(
    tmp_path: Path, capsys, staged_plan: bytes
):
    """The issue's command on the staged Board 03 copper, then the write path."""
    for filename in (
        "fabrication_overrides.json",
        "fp-lib-table",
        "manufacturing-requirements.json",
        "usb_joystick.kicad_pro",
        "usb_joystick.kicad_sch",
    ):
        shutil.copy2(BOARD03 / filename, tmp_path / filename)
    for library in ("footprints", "3dshapes"):
        shutil.copytree(BOARD03 / library, tmp_path / library)
    board = _staged_board03(tmp_path, staged_plan)
    staged = board.read_bytes()
    usb_nets = ("USB_D+", "USB_D-", "USB_MCU_D+", "USB_MCU_D-")

    def usb_lengths(path: Path) -> dict[str, float]:
        pcb = PCB.load(path)
        return {
            n: sum(math.dist(s.start, s.end) for s in pcb.segments if s.net_name == n)
            for n in usb_nets
        }

    def vcc_neck(path: Path) -> list:
        pcb = PCB.load(path)
        return sorted(
            (s.layer, s.start, s.end, s.width) for s in pcb.segments if s.net_name == "VCC"
        )

    usb_before, neck_before = usb_lengths(board), vcc_neck(board)
    assert len(neck_before) > 0 and all(length > 0 for length in usb_before.values())
    command = [
        "repair-plane-split",
        str(board),
        "--net",
        "ISP_MISO",
        "--max-span-mm",
        "60",
        "--mfr",
        "jlcpcb",
        "--layers",
        "4",
        "--format",
        "json",
    ]
    rc = _main([*command, "--dry-run"])
    report = json.loads(capsys.readouterr().out)
    assert rc == 2 and report["repaired"] == 1 and not report["saved"]
    (action,) = report["actions"]
    assert (action["action"], action["net"], action["removed_vias"]) == (
        "relocate_via",
        "ISP_MISO",
        [STAGED_VIA],
    )
    assert board.read_bytes() == staged

    rc = _main(command)
    report = json.loads(capsys.readouterr().out)
    assert rc == 2 and report["saved"] and report["unrepaired"]
    (action,) = report["actions"]
    assert (action["net"], action["removed_vias"]) == ("ISP_MISO", [STAGED_VIA])
    (front,) = report["pieces"]
    assert (front["contacts_before"], front["contacts_after"]) == ([45, 2, 2], [47, 2])
    assert report["plotted_contacts_before"]["GND/F.Cu"] == [45, 2, 2]
    assert report["plotted_contacts_after"]["GND/F.Cu"] == [47, 2]
    for layer in ("GND/B.Cu", "GND/In1.Cu"):
        assert (
            report["plotted_contacts_before"][layer]
            == report["plotted_contacts_after"][layer]
            == [13]
        )
    assert all(n <= report["referee_before"].get(k, 0) for k, n in report["referee_after"].items())
    _assert_native_clean(_native(board, tmp_path, refill=False))
    _assert_native_clean(_native(board, tmp_path, refill=True))
    # The four USB lengths and the accepted VCC neck are as staged.
    assert usb_lengths(board) == usb_before
    assert vcc_neck(board) == neck_before


def test_plotted_contacts_unions_same_net_pads_into_the_fill(tmp_path: Path):
    """A same-net pad bridging two fill polygons makes one plotted region (Issue #11100).

    A thermal-relieved GND pad joins fill polygons the zone alone leaves apart;
    counting the fill polygons only reported two regions where the Gerber has one.
    """
    pcb = _load(tmp_path, SPLIT)
    zone = pcb.zones[0]
    # Two fills 0.2 mm apart at x = 8.4..8.6; the 1.6 mm J1.1 pad (7.2..8.8) spans the gap.
    zone.filled_polygons = [
        [(4.0, 4.0), (8.4, 4.0), (8.4, 16.0), (4.0, 16.0)],
        [(8.6, 4.0), (26.0, 4.0), (26.0, 16.0), (8.6, 16.0)],
    ]
    zone.filled_polygon_layers = ["F.Cu", "F.Cu"]
    assert repair_plane_split_cmd.plotted_contacts(pcb) == {("GND", "F.Cu"): [2]}
    # Without the bridging pad the two fills really are two regions.
    for fp in pcb.footprints:
        if fp.reference == "J1":
            fp.pads[0].net_number, fp.pads[0].net_name = 0, ""
    assert repair_plane_split_cmd.plotted_contacts(pcb) == {("GND", "F.Cu"): [1]}


def test_inner_film_combines_same_net_pours_and_counts_vias_that_span_it(tmp_path: Path):
    from dataclasses import replace

    pcb = _load(
        tmp_path,
        SPLIT.replace(
            '(31 "B.Cu" signal)', '(1 "In1.Cu" signal) (2 "In2.Cu" signal) (31 "B.Cu" signal)'
        ),
    )
    left = pcb.zones[0]
    left.layer = "In1.Cu"
    left.filled_polygon_layers = ["In1.Cu"]
    left.filled_polygons = [[(4, 4), (12, 4), (12, 16), (4, 16)]]
    right = replace(left, filled_polygons=[[(18, 4), (26, 4), (26, 16), (18, 16)]])
    pcb.zones.append(right)
    for x, ends in ((9, ("F.Cu", "B.Cu")), (23, ("F.Cu", "In1.Cu")), (24, ("In2.Cu", "B.Cu"))):
        pcb.add_via(x, 10, size=0.6, drill=0.3, layers=ends, net=1)
    # On In1 each pour connects its one through-hole pad to one via.
    assert repair_plane_split_cmd.plotted_contacts(pcb) == {("GND", "In1.Cu"): [2, 2]}
