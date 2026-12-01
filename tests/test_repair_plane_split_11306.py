"""A pair member's launch via slides so a pad-anchored transfer rejoins the pour (Issue #11306).

On Board 03, ``U2.2`` and its ground via sit in a pocket of the front GND pour
that the USB_D+ / USB_D- launch vias close above and the USB_CC1 run cuts off
from the main region on the left.  Every track that bounds the pocket is a
differential-pair member, so ``kct repair-plane-split`` found no eligible
signal.  The repair now derives the maintainer's comparison from the board:

* the USB_D+ launch via slides along its own staircase to where the pour
  passes between it and the USB_D- via, a move that keeps the net's copper
  length exactly, so the pair's skew is untouched and the differential-pair
  protection stays in force for transfers;
* the USB_CC1 run leaves F.Cu whole, anchored on its through-hole pad
  ``J1.A5``, with one new via near ``R1.1`` -- the pad-anchored span the
  span planner could not offer before, because it needs no via at the pad;
* neither edit joins the pocket alone, so the slide is staged and the split
  replanned on the staged board, and the referee scores both together.

The controls are reductions of the staged Board 03 geometry in
``tests/fixtures/plane_split_launch_11306.py``.  ``tests/test_repair_plane_split_11100.py``
keeps the span-transfer controls, including the pair member that is never
transferred.
"""

from __future__ import annotations

import json
import math
import shutil
from pathlib import Path

import pytest

from kicad_tools.drc import repair_plane_split as module
from kicad_tools.drc.repair_plane_split import (
    _LENGTH_TOL_MM,
    repair_plane_splits,
)
from kicad_tools.router.board_clearance_rules import BoardClearanceRules
from kicad_tools.schema.pcb import PCB
from tests.fixtures.plane_split_launch_11306 import (
    DANGLING_BACK,
    DETOURED_BACK,
    LAUNCH,
    LOCKED_VIA,
    RULES,
)

LAUNCH_VIA = (146.1, 64.7)
CC1_CULPRIT = (146.1, 63.9, 145.3, 64.7)
DPLUS_CULPRIT = (146.1, 64.7, 145.55, 65.25)
POCKET = {"U2.2", "via@(146.49, 67.94)"}


def _load(tmp_path: Path, text: str, name: str = "board.kicad_pcb") -> PCB:
    (tmp_path / name).write_text(text)
    (tmp_path / name).with_suffix(".kicad_dru").write_text(RULES)
    return PCB.load(tmp_path / name)


def _rules(tmp_path: Path) -> BoardClearanceRules:
    return BoardClearanceRules.from_board(tmp_path / "board.kicad_pcb")


def _length(pcb: PCB, net: str) -> float:
    return sum(math.dist(s.start, s.end) for s in pcb.segments if s.net_name == net)


def _sheet(pcb: PCB, point: tuple) -> tuple[float, float]:
    """A schema position (board-relative) back in the file's coordinates."""
    ox, oy = pcb.board_origin
    return (round(point[0] + ox, 6), round(point[1] + oy, 6))


def _has(pcb: PCB, net: str, layer: str, start: tuple, end: tuple) -> bool:
    return any(
        s.net_name == net
        and s.layer == layer
        and {_sheet(pcb, s.start), _sheet(pcb, s.end)} == {start, end}
        for s in pcb.segments
    )


def _vias(pcb: PCB, net: str) -> list[tuple[float, float]]:
    return sorted(_sheet(pcb, v.position) for v in pcb.vias if v.net_name == net)


def _ok(_pcb) -> dict[str, int]:
    return {"clearance": 0, "unconnected": 0}


# -- the fixture is the Board 03 split ---------------------------------------


def test_the_launch_fixture_reproduces_the_split_and_its_three_obstructions(tmp_path: Path):
    pcb = _load(tmp_path, LAUNCH)
    planner = module._Planner(pcb, clearances=_rules(tmp_path), design_rules=None, max_span_mm=60.0)
    (split,) = planner.splits()
    _index, _zone, layer, cut, base = split
    assert layer == "F.Cu" and base == 1
    assert sorted(len(g.anchors) for g in cut) == [2, 7]
    pocket = min(cut, key=lambda g: len(g.anchors))
    assert set(pocket.anchors) == POCKET
    # The obstruction the issue names: a USB_CC1 track, a USB_D+ track and the
    # USB_D+ launch via, all still where the staged Board 03 has them.
    assert _has(pcb, "USB_CC1", "F.Cu", CC1_CULPRIT[:2], CC1_CULPRIT[2:])
    assert _has(pcb, "USB_D+", "F.Cu", DPLUS_CULPRIT[:2], DPLUS_CULPRIT[2:])
    assert [v for v in _vias(pcb, "USB_D+") if v == LAUNCH_VIA] == [LAUNCH_VIA]
    assert {planner.net_name(n) for n in planner.pairs} == {"USB_D+", "USB_D-"}
    # Nothing a single transfer can move bounds a second pad-bearing piece.
    assert planner.candidates(*split[1:4], None) == []
    assert planner.pad_chains(*split[1:4], None) == []


def test_no_slide_of_the_launch_via_changes_its_net_s_length(tmp_path: Path):
    pcb = _load(tmp_path, LAUNCH)
    planner = module._Planner(pcb, clearances=_rules(tmp_path), design_rules=None, max_span_mm=60.0)
    split = planner.splits()[0]
    slides = planner.slides(*split[1:4], None)
    assert len(slides) > 20
    for span in slides:
        assert span.net_name == "USB_D+" and span.removed_vias
        assert abs(span.new_mm - span.removed_mm) <= _LENGTH_TOL_MM
        # Every slide stays on the via's own front track, between the old
        # position and U2.3.
        x, y = span.describe(planner.origin).split("to (")[1].split(")")[0].split(", ")
        assert 145.55 <= float(x) <= 146.1 and 64.7 <= float(y) <= 66.8625
    assert [round(s.removed_mm, 3) for s in slides] == sorted(
        round(s.removed_mm, 3) for s in slides
    )


# -- the repair ----------------------------------------------------------------


def test_the_slide_and_the_pad_anchored_transfer_rejoin_the_pocket_together(tmp_path: Path):
    seen: list[dict[str, list[tuple[float, float]]]] = []

    def referee(candidate: PCB) -> dict[str, int]:
        seen.append({net: _vias(candidate, net) for net in ("USB_D+", "USB_CC1")})
        return _ok(candidate)

    pcb = _load(tmp_path, LAUNCH)
    before = {net: _length(pcb, net) for net in ("USB_D+", "USB_D-", "USB_CC1")}
    result = repair_plane_splits(
        pcb, referee=referee, clearances=_rules(tmp_path), max_span_mm=60.0
    )

    assert (result.total_splits, result.repaired, result.unrepaired) == (1, 2, [])
    assert result.changed and result.refused_reason is None
    (record,) = result.pieces
    assert (record.before, record.after) == (2, 1)
    assert sorted(record.anchors_after) == [sorted(a for g in record.anchors_before for a in g)]
    slide, transfer = result.actions
    # The USB_D+ launch via slid along its own track, taking the issue's
    # USB_D+ track off, and the net's copper length did not change.
    assert (slide.action, slide.net_name) == ("slide_via", "USB_D+")
    assert slide.removed_vias
    assert not _has(pcb, "USB_D+", "F.Cu", DPLUS_CULPRIT[:2], DPLUS_CULPRIT[2:])
    assert slide.detail.startswith("slid [USB_D+] via from (146.100, 64.700) to (")
    (via,) = [v["at"] for v in slide.added_vias]
    assert 145.55 <= via[0] <= 146.1 and 64.7 < via[1] <= 66.8625
    assert abs(slide.removed_mm - slide.added_mm) <= _LENGTH_TOL_MM
    # The USB_CC1 run left F.Cu whole from its through-hole pad, taking the
    # issue's USB_CC1 track off, with one new via and the stubs to R1.1 kept.
    assert (transfer.action, transfer.net_name) == ("transfer_to_layer", "USB_CC1")
    assert "anchored on through-hole pad J1.A5" in transfer.detail
    assert not _has(pcb, "USB_CC1", "F.Cu", CC1_CULPRIT[:2], CC1_CULPRIT[2:])
    (via,) = transfer.added_vias
    assert via["layers"] == ["F.Cu", "B.Cu"] and (via["size"], via["drill"]) == (0.6, 0.3)
    assert 138.5 < via["at"][0] < 143.7 and 66.3 <= via["at"][1] <= 67.4
    legs = [(s["layer"], tuple(s["start"]), tuple(s["end"])) for s in transfer.added_segments]
    assert all(leg[0] == "B.Cu" for leg in legs[:-1]) and legs[-1][0] == "F.Cu"
    assert legs[0][1] == (147.67, 63.6)  # inside J1.A5, where the run leaves the pad
    assert legs[-2][2] == tuple(via["at"]) and legs[-1][1] == tuple(via["at"])
    assert legs[-1][2] == (140.1, 66.7)  # the far part of the cut segment, kept on F.Cu
    for a, b in zip(legs, legs[1:], strict=False):
        assert a[2] == b[1]
    for _layer, (x0, y0), (
        x1,
        y1,
    ) in legs:  # every leg is straight, horizontal, vertical or 45 degrees
        assert (
            math.isclose(x0, x1, abs_tol=1e-6)
            or math.isclose(y0, y1, abs_tol=1e-6)
            or math.isclose(abs(x1 - x0), abs(y1 - y0), abs_tol=1e-6)
        )
    assert _has(pcb, "USB_CC1", "F.Cu", (138.5, 67.325), (138.525, 67.3))
    # The pair's skew is untouched: USB_D- was not edited, USB_D+ kept its length.
    assert _length(pcb, "USB_D-") == before["USB_D-"]
    assert abs(_length(pcb, "USB_D+") - before["USB_D+"]) <= _LENGTH_TOL_MM
    # The referee scored the input, then the board carrying both edits -- never
    # the slide on its own.
    assert len(seen) == 2
    assert seen[0] == {"USB_D+": [(145.505, 70.2154), (146.1, 64.7)], "USB_CC1": []}
    assert [v[0] for v in seen[1]["USB_D+"] if v[1] < 70] != [146.1]
    assert len(seen[1]["USB_CC1"]) == 1
    assert result.referee_before == result.referee_after == {"clearance": 0, "unconnected": 0}


def test_a_dry_run_names_the_moves_in_sheet_coordinates_and_leaves_the_board_alone(
    tmp_path: Path, capsys
):
    board = tmp_path / "launch.kicad_pcb"
    board.write_text(LAUNCH)
    board.with_suffix(".kicad_dru").write_text(RULES)
    before = board.read_bytes()
    argv = [
        "repair-plane-split",
        str(board),
        "--dry-run",
        "--max-span-mm",
        "60",
        "--format",
        "json",
        "--no-rule-set",
    ]
    from kicad_tools.cli import main

    capsys.readouterr()
    code = main(argv)
    report = json.loads(capsys.readouterr().out)
    assert code == 0 and report["dry_run"] and not report["saved"]
    assert board.read_bytes() == before
    assert report["plotted_contacts_after"] == {}  # nothing refilled, nothing written
    assert [a["action"] for a in report["actions"]] == ["slide_via", "transfer_to_layer"]
    slide, transfer = report["actions"]
    assert slide["detail"].startswith("slid [USB_D+] via from (146.100, 64.700) to (145.")
    assert slide["removed_vias"] and "net length unchanged" in slide["detail"]
    assert transfer["detail"].startswith(
        "transferred [USB_CC1] from F.Cu to B.Cu, anchored on through-hole pad J1.A5"
    )
    # The issue's three obstructions are the copper the two moves take off.
    assert report["pieces"][0]["contacts_before"] == [7, 2]
    assert report["pieces"][0]["contacts_after"] == [9]


# -- the pair is one decision -----------------------------------------------------


def test_a_referee_rejection_puts_both_edits_back(tmp_path: Path):
    calls: list[int] = []

    def referee(candidate: PCB) -> dict[str, int]:
        calls.append(len(candidate.vias))
        return {"clearance": 1 if len(calls) > 1 else 0, "unconnected": 0}

    pcb = _load(tmp_path, LAUNCH)
    before = sorted((s.layer, s.start, s.end, s.net_name) for s in pcb.segments)
    vias = sorted(v.position for v in pcb.vias)
    result = repair_plane_splits(
        pcb, referee=referee, clearances=_rules(tmp_path), max_span_mm=60.0
    )
    assert result.actions == [] and result.repaired == 0 and not result.changed
    (left,) = result.unrepaired
    assert left.reason == "no_eligible_signal"
    assert "48 length-neutral pair-member via slide(s) tried, none kept" in left.detail
    assert "referee rejected (clearance +1)" in left.detail
    assert sorted((s.layer, s.start, s.end, s.net_name) for s in pcb.segments) == before
    assert sorted(v.position for v in pcb.vias) == vias
    # Each referee try is a whole pair: the slide and the transfer are on the
    # board together or not at all.
    assert len(calls) == 1 + module.REFEREE_TRIES
    assert all(count == calls[1] for count in calls[1:])


def test_a_staircase_the_transfer_exposes_is_cleaned_under_the_same_referee(tmp_path: Path):
    scores = iter(
        [
            {"clearance": 0, "unconnected": 0},
            {"clearance": 0, "unconnected": 0, "kct:redundant_copper_staircase": 1},
            {"clearance": 0, "unconnected": 0},
        ]
    )
    cleaned: list[tuple[str, str]] = []

    def clean_staircases(before: PCB, candidate: PCB, span) -> list[dict]:
        cleaned.append((span.net_name, span.layer))
        assert abs(_length(candidate, "USB_D+") - _length(before, "USB_D+")) <= _LENGTH_TOL_MM
        # Only the transfer's stub exposes a staircase; the slide's track
        # continues straight.
        return (
            [{"kind": "rewrite_chain", "net": span.net_name}] if span.net_name == "USB_CC1" else []
        )

    pcb = _load(tmp_path, LAUNCH)
    result = repair_plane_splits(
        pcb,
        referee=lambda _pcb: next(scores),
        clearances=_rules(tmp_path),
        max_span_mm=60.0,
        clean_staircases=clean_staircases,
    )
    assert len(result.actions) == 2
    assert result.actions[-1].staircase_cleanup == [{"kind": "rewrite_chain", "net": "USB_CC1"}]
    # The cleanup is offered at an end of each edit, the slide first.
    assert cleaned == [("USB_D+", "F.Cu"), ("USB_CC1", "F.Cu")]


def test_a_slide_that_rejoins_by_itself_is_kept_as_one_relocation(tmp_path: Path):
    """Without the USB_CC1 run in the way, the slide alone opens the pocket."""
    pcb = _load(tmp_path, LAUNCH)
    ox, oy = pcb.board_origin
    for seg in [
        s
        for s in pcb.segments
        if s.net_name == "USB_CC1" and s.start[1] + oy < 65.2 and s.end[1] + oy < 65.2
    ]:
        pcb.remove_segments([seg])
    seen: list[list[tuple[float, float]]] = []

    def referee(candidate: PCB) -> dict[str, int]:
        seen.append(_vias(candidate, "USB_D+"))
        return _ok(candidate)

    result = repair_plane_splits(
        pcb, referee=referee, clearances=_rules(tmp_path), max_span_mm=60.0
    )
    (action,) = result.actions
    assert action.action == "slide_via" and action.net_name == "USB_D+"
    assert (result.pieces[0].before, result.pieces[0].after) == (2, 1)
    assert len(seen) == 2  # the input, then the relocation: no staged search
    assert [v[0] for v in seen[1] if v[1] < 70] != [146.1]


def test_only_the_selected_nets_are_moved(tmp_path: Path):
    pcb = _load(tmp_path, LAUNCH)
    result = repair_plane_splits(
        pcb,
        referee=_ok,
        clearances=_rules(tmp_path),
        max_span_mm=60.0,
        transferable=lambda name: name == "USB_D+",
    )
    # The slide is allowed but the transfer it needs is not: nothing is kept.
    assert result.actions == []
    assert "none lets a transfer join" not in result.unrepaired[0].detail
    assert "none kept" in result.unrepaired[0].detail


# -- controls --------------------------------------------------------------------


@pytest.mark.parametrize("name", ["LOCKED_VIA", "DETOURED_BACK", "DANGLING_BACK"])
def test_controls_refuse_the_slide_and_leave_the_input_unchanged(tmp_path: Path, name: str):
    text = {
        "LOCKED_VIA": LOCKED_VIA,
        "DETOURED_BACK": DETOURED_BACK,
        "DANGLING_BACK": DANGLING_BACK,
    }[name]
    pcb = _load(tmp_path, text)
    before = sorted((s.layer, s.start, s.end, s.net_name) for s in pcb.segments)
    vias = sorted((v.position, v.locked) for v in pcb.vias)
    calls: list[int] = []
    result = repair_plane_splits(
        pcb,
        referee=lambda candidate: (calls.append(1), _ok(candidate))[1],
        clearances=_rules(tmp_path),
        max_span_mm=60.0,
    )
    assert result.actions == [] and (result.pieces[0].before, result.pieces[0].after) == (2, 2)
    assert sorted((s.layer, s.start, s.end, s.net_name) for s in pcb.segments) == before
    assert sorted((v.position, v.locked) for v in pcb.vias) == vias
    assert calls == [1]  # the input only: no candidate reached the referee
    (left,) = result.unrepaired
    assert left.reason == "no_eligible_signal"
    if name == "LOCKED_VIA":
        # The via is locked, so every slide of it is refused before anything
        # else is tried.
        assert "48 length-neutral pair-member via slide(s) tried, none kept (locked_via --" in (
            left.detail
        )
    else:
        # A back track longer than the staircase it would replace, or one that
        # ends in mid-air: no slide keeps the net's length, none is offered.
        assert "no pair-member via on a culprit track can slide" in left.detail


def test_a_dry_run_on_the_controls_leaves_the_board_byte_identical(tmp_path: Path):
    for text in (LOCKED_VIA, DETOURED_BACK, DANGLING_BACK):
        pcb = _load(tmp_path, text)
        path = tmp_path / "board.kicad_pcb"
        pcb.save(path)
        before = path.read_bytes()
        result = repair_plane_splits(
            pcb, referee=None, clearances=_rules(tmp_path), max_span_mm=60.0, dry_run=True
        )
        assert result.actions == [] and result.unrepaired
        pcb.save(path)
        assert path.read_bytes() == before


def test_a_span_transfer_of_a_pair_member_is_still_refused(tmp_path: Path):
    """The slide is the only licence a pair member gets."""
    pcb = _load(tmp_path, LAUNCH)
    planner = module._Planner(pcb, clearances=_rules(tmp_path), design_rules=None, max_span_mm=60.0)
    split = planner.splits()[0]
    assert all(
        span.net_number not in planner.pairs for span in planner.candidates(*split[1:4], None)
    )
    for chain in planner.pad_chains(*split[1:4], None):
        assert all(span.net_number not in planner.pairs for span in chain)
    # A pair member whose launch via has two front tracks is a junction that
    # stays: no slide, no transfer.
    ox, oy = pcb.board_origin
    pcb.add_trace(
        (146.1 - ox, 64.7 - oy), (146.6 - ox, 64.7 - oy), width=0.2, layer="F.Cu", net="USB_D+"
    )
    planner = module._Planner(pcb, clearances=_rules(tmp_path), design_rules=None, max_span_mm=60.0)
    split = planner.splits()[0]
    assert planner.slides(*split[1:4], None) == []


# -- the staged Board 03, on the pinned toolchain ---------------------------------

BOARD_DIR = Path(__file__).parent.parent / "boards/03-usb-joystick"
BOARD03 = BOARD_DIR / "output"
FIXTURE = Path(__file__).parent / "fixtures" / "board03_usb_launch_11306.tar.xz"
needs_kicad = pytest.mark.skipif(
    not shutil.which("kicad-cli"), reason="native DRC requires kicad-cli"
)

#: The staged Board 03 plan of #8900 (PCB 5155eba5…, the ISP_MISO comparison
#: with the VCC neck) replayed from this repository's own #11100 fixture, the
#: BTN2/VBUS and VCC neck staging patches and the ISP_MISO records: the same
#: copper, saved by this tree's serializer rather than the maintainer's.
STAGED_PCB_SHA256 = "f697147bfb440fdd728eb7929ef08b5db811ef7c8aa11c360276fafcfe4060f9"
#: The obstruction the issue names, by UUID on the staged board.
LAUNCH_VIA_UUID = "b02c026e-7b00-56a6-8bd3-154b0f7e49ff"
CC1_CULPRIT_UUID = "aa2b5573-e3fd-5737-a9ef-9991839d2d7c"
DPLUS_CULPRIT_UUID = "19c95838-d977-5a38-89f2-e105d74ad40a"


def _native(board: Path, tmp_path: Path, *, refill: bool) -> dict:
    from kicad_tools.cli.runner import run_drc

    report = tmp_path / f"{board.stem}-{'refilled' if refill else 'saved'}-drc.json"
    run_drc(board, output_path=report, format="json", schematic_parity=False, refill_zones=refill)
    return json.loads(report.read_text())


def _assert_native_clean(report: dict) -> None:
    assert [v["type"] for v in report["violations"] if v["type"] != "lib_footprint_issues"] == []
    assert report["unconnected_items"] == []


def _usb_geometry(board: Path) -> dict:
    import runpy

    return runpy.run_path(str(BOARD_DIR / "routing_plan.py"))["usb_geometry"](board)


def _staged(tmp_path: Path) -> Path:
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
    with tarfile.open(FIXTURE) as archive:
        for member in (
            "usb_joystick_routed.kicad_pcb",
            "usb_joystick_routed.kicad_pro",
            "usb_joystick_routed.kicad_dru",
            "net_class_map.json",
        ):
            data = archive.extractfile(member)
            assert data is not None
            (tmp_path / member).write_bytes(data.read())
    return tmp_path / "usb_joystick_routed.kicad_pcb"


@needs_kicad
@pytest.mark.timeout(900)
def test_public_repair_derives_the_usb_launch_repair_on_the_staged_board03(tmp_path: Path, capsys):
    """``kct repair-plane-split BOARD --max-span-mm 60`` on the staged Board 03.

    The run referees with native DRC on whatever ``kicad-cli`` is installed
    (CI's pinned image; ``KCT_KICAD_DOCKER=1`` elsewhere) and the board's own
    project rules.  Every number the issue reports is read back here: the
    three obstructions come off, the USB_D+ launch via lands on its own track
    between the old position and U2.3, the USB_CC1 run re-anchors on J1.A5,
    and the refilled front GND pour plots all 49 contacts on one region.
    """
    import hashlib

    from kicad_tools.cli import main
    from kicad_tools.cli.repair_plane_split_cmd import plotted_contacts

    board = _staged(tmp_path)
    source = hashlib.sha256(board.read_bytes()).hexdigest()
    assert source == STAGED_PCB_SHA256
    assert plotted_contacts(PCB.load(board))["GND", "F.Cu"] == [47, 2]
    geometry_before = _usb_geometry(board)
    # The copy keeps the board's name so its project rules apply to it too.
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    for sidecar in (
        "usb_joystick_routed.kicad_pro",
        "usb_joystick_routed.kicad_dru",
        "net_class_map.json",
        "fabrication_overrides.json",
        "manufacturing-requirements.json",
        "usb_joystick.kicad_sch",
    ):
        shutil.copy2(tmp_path / sidecar, out_dir / sidecar)
    output = out_dir / "usb_joystick_routed.kicad_pcb"

    capsys.readouterr()
    code = main(
        [
            "repair-plane-split",
            str(board),
            "-o",
            str(output),
            "--mfr",
            "jlcpcb",
            "--layers",
            "4",
            "--max-span-mm",
            "60",
            "--format",
            "json",
            "--quiet",
        ]
    )
    document = json.loads(capsys.readouterr().out)
    assert code == 0 and document["exit_status"] == 0 and document["saved"]
    assert document["splits_remaining"] == 0 and document["unrepaired"] == []
    # The input is preserved; the result went to the copy.
    assert hashlib.sha256(board.read_bytes()).hexdigest() == source
    # The dry run names the same moves and leaves the input alone.
    capsys.readouterr()
    assert (
        main(
            [
                "repair-plane-split",
                str(board),
                "--dry-run",
                "--max-span-mm",
                "60",
                "--format",
                "json",
                "--quiet",
            ]
        )
        == 0
    )
    dry = json.loads(capsys.readouterr().out)
    assert not dry["saved"] and hashlib.sha256(board.read_bytes()).hexdigest() == source
    assert [a["detail"] for a in dry["actions"]] == [a["detail"] for a in document["actions"]]

    slide, transfer = document["actions"]
    assert [a["action"] for a in (slide, transfer)] == ["slide_via", "transfer_to_layer"]
    # The USB_D+ launch via slid along its own track to U2.3's column, taking
    # the issue's USB_D+ track with it; USB_D- was not touched.
    assert slide["net"] == "USB_D+" and slide["removed_vias"] == [LAUNCH_VIA_UUID]
    assert DPLUS_CULPRIT_UUID in slide["removed"]
    assert "net length unchanged" in slide["detail"]
    assert slide["detail"].startswith(
        "slid [USB_D+] via from (146.100, 64.700) to (145.550, 65.250)"
    )
    assert slide["added_mm"] == pytest.approx(slide["removed_mm"], abs=_LENGTH_TOL_MM)
    # The USB_CC1 run left F.Cu whole from its through-hole pad J1.A5, taking
    # the issue's USB_CC1 track off, with one new via and the stubs to R1.1 kept.
    assert transfer["net"] == "USB_CC1" and transfer["removed_vias"] == []
    assert CC1_CULPRIT_UUID in transfer["removed"]
    assert "anchored on through-hole pad J1.A5" in transfer["detail"]
    # The cleanup record's detail names its added legs where the record puts
    # them, in sheet coordinates (Issue #11400).
    (cleanup,) = transfer["staircase_cleanup"]
    legs = [(tuple(s["start"]), tuple(s["end"])) for s in cleanup["added"]]
    ends = [legs[0][0], *(end for _start, end in legs)]
    assert cleanup["detail"] == "replaced 7 segment(s) with 2: " + " -> ".join(
        f"({x:.3f}, {y:.3f})" for x, y in ends
    )
    (via,) = transfer["added_vias"]
    assert via["layers"] == ["F.Cu", "B.Cu"] and (via["size"], via["drill"]) == (0.6, 0.3)
    legs = {(s["layer"], tuple(s["start"]), tuple(s["end"])) for s in transfer["added_segments"]}
    assert any(layer == "B.Cu" and start == (147.67, 63.6) for layer, start, _end in legs)
    assert all(
        math.isclose(a[0], b[0], abs_tol=1e-6)
        or math.isclose(a[1], b[1], abs_tol=1e-6)
        or math.isclose(abs(a[0] - b[0]), abs(a[1] - b[1]), abs_tol=1e-6)
        for _layer, a, b in legs
    )
    # Refilled by KiCad: one front GND region with all 49 contacts, and no
    # other pour or referee count rose.
    assert document["plotted_contacts_before"]["GND/F.Cu"] == [47, 2]
    assert document["plotted_contacts_after"]["GND/F.Cu"] == [49]
    for key in ("GND/B.Cu", "GND/In1.Cu", "VCC/In2.Cu"):
        assert document["plotted_contacts_after"][key] == document["plotted_contacts_before"][key]
    before, after = document["referee_before"], document["referee_after"]
    assert before["kct:plane_split"] == 1 and "kct:plane_split" not in after
    assert before["plotted_regions"] == 5 and after["plotted_regions"] == 4
    assert all(after.get(key, 0) <= count for key, count in before.items())
    # The saved output is what KiCad plots and refills without a finding.
    assert plotted_contacts(PCB.load(output))["GND", "F.Cu"] == [49]
    _assert_native_clean(_native(output, tmp_path, refill=False))
    _assert_native_clean(_native(output, tmp_path, refill=True))
    # The recipe's USB bounds: all four lengths, the coupled run and the skew
    # are the staged board's own.
    geometry_after = _usb_geometry(output)
    for net, length in geometry_before["lengths_mm"].items():
        assert geometry_after["lengths_mm"][net] == pytest.approx(length, abs=_LENGTH_TOL_MM)
    assert geometry_after["common_coupled_mm"] == pytest.approx(4.070927, abs=1e-6)
    assert geometry_after["branch_skew_mm"] == pytest.approx(0.007652, abs=1e-6)
