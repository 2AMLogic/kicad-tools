"""Exercise the #11306 USB launch staging patch on the published and BTN2/VBUS routing plans.

The patch (``boards/03-usb-joystick/engineering/usb-launch-11306.patch``) is
the copper ``kct repair-plane-split`` derived on the staged Board 03 of
#8900, replayed onto the published routing plan as the VCC neck staging patch
is (``tests/test_board03_vcc_neck_via_move_11256.py``).  It must change only
USB_D+ and USB_CC1 records, keep the USB_D+ net's length and every USB_D-
record, take off the three obstructions the issue names, and leave the
physical circuit and the plan's own USB geometry untouched.  The geometry it
writes is what the tool plans on the staged board, read back from a dry run.
"""

import hashlib
import json
import math
import re
import subprocess
import tarfile
from collections import Counter
from pathlib import Path

import pytest

from kicad_tools.router.quantize import verify_segment_45
from kicad_tools.sexp import parse_string

FIXTURES = Path(__file__).parent / "fixtures"
BOARD = FIXTURES.parents[1] / "boards/03-usb-joystick"
PATCH = BOARD / "engineering/usb-launch-11306.patch"
NECK = BOARD / "engineering/u1-vcc-neck-11071.patch"
BTN2_VBUS = FIXTURES / "board03_btn2_vbus_8900.patch"

#: The obstruction the issue names, by UUID on the staged board.
LAUNCH_VIA = "b02c026e-7b00-56a6-8bd3-154b0f7e49ff"
CC1_CULPRIT = "aa2b5573-e3fd-5737-a9ef-9991839d2d7c"
DPLUS_CULPRIT = "19c95838-d977-5a38-89f2-e105d74ad40a"
MOVED_VIA = (145.55, 65.25)
CC1_VIA = (140.287868, 66.512132)


@pytest.fixture(scope="module")
def captured_plan(tmp_path_factory):
    scratch = tmp_path_factory.mktemp("board03-capture")
    pcb = scratch / "usb_joystick_routed.kicad_pcb"
    with tarfile.open(FIXTURES / "board03_plane_split_11100.tar.xz") as archive:
        with archive.extractfile(pcb.name) as source:
            pcb.write_bytes(source.read())
    plan = scratch / "routing-plan.json"
    runpy = __import__("runpy")
    runpy.run_path(str(BOARD / "routing_plan.py"))["save_plan"](pcb, plan)
    return plan.read_bytes()


def _staged(tmp_path: Path, captured: bytes, btn2_vbus: bool, neck: bool = True) -> Path:
    plan = tmp_path / "routing-plan.json"
    plan.write_bytes(captured)
    for patch in ([BTN2_VBUS] if btn2_vbus else []) + ([NECK] if neck else []):
        subprocess.run(["git", "apply", str(patch)], cwd=tmp_path, check=True)
    return plan


def _records(plan: Path, net: str) -> list[dict]:
    data = json.loads(plan.read_bytes())
    out = []
    for row in data["copper"]:
        node = parse_string(row)
        if node.find_child("net").get_string() != net:
            continue
        record = {"kind": node.name, "uuid": node.find_child("uuid").get_string()}
        if node.name == "via":
            at = node.find_child("at")
            record["at"] = (at.get_float(0), at.get_float(1))
            record["size"] = node.find_child("size").get_float(0)
            record["drill"] = node.find_child("drill").get_float(0)
        else:
            start, end = node.find_child("start"), node.find_child("end")
            record["start"] = (start.get_float(0), start.get_float(1))
            record["end"] = (end.get_float(0), end.get_float(1))
            record["layer"] = node.find_child("layer").get_string(0)
            record["width"] = node.find_child("width").get_float(0)
        out.append(record)
    return out


def _copper_length(records: list[dict]) -> float:
    return sum(math.dist(r["start"], r["end"]) for r in records if r["kind"] == "segment")


@pytest.mark.parametrize("btn2_vbus", [False, True], ids=["published", "btn2-vbus"])
def test_launch_patch_changes_only_the_usb_launch_copper(tmp_path, captured_plan, btn2_vbus):
    plan = _staged(tmp_path, captured_plan, btn2_vbus)
    before = json.loads(plan.read_bytes())
    subprocess.run(["git", "apply", str(PATCH)], cwd=tmp_path, check=True)
    after = json.loads(plan.read_bytes())

    old, new = Counter(before.pop("copper")), Counter(after.pop("copper"))
    assert before == after  # the physical circuit and the plan's USB geometry
    assert len(old - new) == 22 and len(new - old) == 9
    gone = [parse_string(row) for row in (old - new).elements()]
    added = [parse_string(row) for row in (new - old).elements()]
    touched = {n.find_child("net").get_string() for n in gone + added}
    assert touched == {"USB_D+", "USB_CC1"}
    gone_ids = {n.find_child("uuid").get_string() for n in gone}
    assert {LAUNCH_VIA, CC1_CULPRIT, DPLUS_CULPRIT} <= gone_ids
    assert not {n.find_child("uuid").get_string() for n in added} & gone_ids


def test_launch_patch_replays_the_tool_derived_geometry(tmp_path, captured_plan):
    plan = _staged(tmp_path, captured_plan, btn2_vbus=True)
    subprocess.run(["git", "apply", str(PATCH)], cwd=tmp_path, check=True)
    plus = _records(plan, "USB_D+")

    # USB_D+: the launch via sits on its own front track's column, the back
    # track from J1.A6 is a 45-degree staircase to it, and the front track
    # from it down to U2 is the staged board's.
    vias = [r for r in plus if r["kind"] == "via"]
    (launch,) = [v for v in vias if v["at"] == MOVED_VIA]
    assert (launch["size"], launch["drill"]) == (0.6, 0.3)
    assert all(v["at"] != (146.1, 64.7) for v in vias)
    back = {
        (r["start"], r["end"])
        for r in plus
        if r["kind"] == "segment" and r["layer"] == "B.Cu" and r["start"][1] < 65.3
    }
    assert back == {((146.925, 63.3), (145.55, 64.675)), ((145.55, 64.675), MOVED_VIA)}
    front = [r for r in plus if r["kind"] == "segment" and r["layer"] == "F.Cu"]
    assert any(r["start"] == MOVED_VIA and r["end"] == (145.55, 66.8625) for r in front)
    assert all(r["start"] != (146.1, 64.7) and r["end"] != (146.1, 64.7) for r in front)

    # USB_CC1: nothing left on F.Cu between J1.A5 and the new via, whose
    # stub to R1.1 is two straight legs; the run leaves J1.A5 on B.Cu and
    # reaches the via with 45-degree or orthogonal legs.
    cc1 = _records(plan, "USB_CC1")
    (via,) = [r for r in cc1 if r["kind"] == "via"]
    assert via["at"] == CC1_VIA and (via["size"], via["drill"]) == (0.6, 0.3)
    front = [r for r in cc1 if r["kind"] == "segment" and r["layer"] == "F.Cu"]
    assert {(r["start"], r["end"]) for r in front} == {
        ((138.5, 67.325), (139.312868, 66.512132)),
        ((139.312868, 66.512132), CC1_VIA),
    }
    back = [r for r in cc1 if r["kind"] == "segment" and r["layer"] == "B.Cu"]
    assert len(back) == 3
    # Walk the run from where it leaves J1.A5 to the via, leg by leg.
    point, chain = (147.67, 63.6), []
    while back:
        leg = next(r for r in back if point in (r["start"], r["end"]))
        chain.append(leg)
        back.remove(leg)
        point = leg["end"] if leg["start"] == point else leg["start"]
    assert point == CC1_VIA
    for r in cc1:
        if r["kind"] == "segment":
            verify_segment_45(*r["start"], *r["end"], strict=True)
    assert all(r["width"] == 0.2 for r in cc1 if r["kind"] == "segment")


def test_launch_patch_keeps_the_pair_s_length_and_its_partner(tmp_path, captured_plan):
    staged = _staged(tmp_path, captured_plan, btn2_vbus=True)
    before_plus, before_minus = _records(staged, "USB_D+"), _records(staged, "USB_D-")
    subprocess.run(["git", "apply", str(PATCH)], cwd=tmp_path, check=True)
    after_plus, after_minus = _records(staged, "USB_D+"), _records(staged, "USB_D-")
    assert _copper_length(before_plus) == pytest.approx(_copper_length(after_plus), abs=1e-6)
    assert before_minus == after_minus


def test_launch_patch_refuses_a_changed_record(tmp_path, captured_plan):
    plan = _staged(tmp_path, captured_plan, btn2_vbus=False)
    data = json.loads(plan.read_bytes())
    (index,) = [i for i, row in enumerate(data["copper"]) if LAUNCH_VIA in row]
    data["copper"][index] = data["copper"][index].replace("(at 146.1 64.7)", "(at 146.15 64.7)")
    changed = json.dumps(data, indent=2) + "\n"
    plan.write_text(changed)
    assert (
        subprocess.run(["git", "apply", str(PATCH)], cwd=tmp_path, capture_output=True).returncode
        != 0
    )
    assert plan.read_text() == changed


def test_launch_patch_is_what_the_tool_plans_on_the_staged_board(tmp_path, captured_plan):
    """The staged copper is the dry run's geometry, read back from the staged board."""
    from kicad_tools.drc.repair_plane_split import repair_plane_splits
    from kicad_tools.router.board_clearance_rules import BoardClearanceRules
    from kicad_tools.schema.pcb import PCB

    with tarfile.open(FIXTURES / "board03_usb_launch_11306.tar.xz") as archive:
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
    result = repair_plane_splits(
        PCB.load(board),
        referee=None,
        clearances=BoardClearanceRules.from_board(board),
        max_span_mm=60.0,
        dry_run=True,
    )
    assert [a.action for a in result.actions] == ["slide_via", "transfer_to_layer"]
    slide, transfer = result.actions
    plan = _staged(tmp_path, captured_plan, btn2_vbus=True)
    subprocess.run(["git", "apply", str(PATCH)], cwd=tmp_path, check=True)
    data = json.loads(plan.read_bytes())
    uuids = {re.search(r'\(uuid "([^"]+)"\)', row).group(1): row for row in data["copper"]}
    # Every record the tool takes off is gone from the staged plan, and every
    # segment and via it puts on is there, at the same place.
    for action in (slide, transfer):
        assert not set(action.removed) & set(uuids)
        assert not set(action.removed_vias) & set(uuids)
    placed = set()
    for action in (slide, transfer):
        for via in action.added_vias:
            placed.add(("via", tuple(via["at"])))
        for seg in action.added_segments:
            placed.add(("segment", seg["layer"], tuple(seg["start"]), tuple(seg["end"])))
    staged = set()
    for row in uuids.values():
        node = parse_string(row)
        if node.find_child("net").get_string() not in ("USB_D+", "USB_CC1"):
            continue
        if node.name == "via":
            at = node.find_child("at")
            staged.add(("via", (at.get_float(0), at.get_float(1))))
        else:
            start, end = node.find_child("start"), node.find_child("end")
            staged.add(
                (
                    "segment",
                    node.find_child("layer").get_string(0),
                    (start.get_float(0), start.get_float(1)),
                    (end.get_float(0), end.get_float(1)),
                )
            )
    # The stub the tool cuts at the via is rewritten by the referee's
    # staircase cleanup into the two legs the plan carries; everything else
    # the tool placed is the plan's copper verbatim.
    assert {p for p in placed if p[0] == "via"} <= staged
    assert {p for p in placed if p[0] == "segment" and p[1] == "B.Cu"} <= staged
    assert {p for p in placed if p[0] == "segment" and p[1] == "F.Cu"} - staged == {
        ("segment", "F.Cu", CC1_VIA, (140.1, 66.7))
    }


# -- the committed measurement -----------------------------------------------------

RECORD = BOARD / "engineering/usb-launch-11306.json"
NOTE = BOARD / "engineering/usb-launch-11306.md"
SCRIPT = BOARD / "engineering/usb_launch_11306.py"


def _script():
    import importlib.util

    spec = importlib.util.spec_from_file_location("board03_usb_launch_measurement", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_committed_note_is_what_the_script_renders_from_the_committed_record():
    record = json.loads(RECORD.read_bytes())
    assert record["schema"] == "board03-usb-launch-measurement/1" and record["issue"] == 11306
    assert _script().render_note(record) == NOTE.read_text()
    producer = record["producer"]
    assert producer["script_sha256"] == hashlib.sha256(SCRIPT.read_bytes()).hexdigest()


def test_record_measures_the_staged_board_the_fixture_carries():
    record = json.loads(RECORD.read_bytes())
    with tarfile.open(FIXTURES / "board03_usb_launch_11306.tar.xz") as archive:
        staged = archive.extractfile("usb_joystick_routed.kicad_pcb")
        assert staged is not None
        assert hashlib.sha256(staged.read()).hexdigest() == record["input"]["sha256"]
    assert record["toolchain"]["kicad_version"] == "10.0.6"
    assert "/tmp/" not in RECORD.read_text() and "/home/" not in RECORD.read_text()
    input_stage, repaired = record["stages"]["input"], record["stages"]["repaired"]
    assert input_stage["gerber"]["regions_with_contacts"] == [47, 2]
    assert repaired["gerber"]["regions_with_contacts"] == [49]
    assert repaired["gerber"]["contacts"] == input_stage["gerber"]["contacts"] == 49
    for stage in (input_stage, repaired):
        for key in ("native_saved", "native_refilled"):
            assert (stage[key]["violations"], stage[key]["opens"]) == (0, 0)
        assert (stage["pad_groups"]["groups"], stage["pad_groups"]["pads"]) == (27, 142)
        assert stage["lvs"]["copper_clean"] and stage["lvs"]["label_clean"]
        assert stage["lvs"]["copper_bound_pad_count"] == 129 and stage["lvs"]["mismatches"] == 0
    assert repaired["pad_groups"] == input_stage["pad_groups"]
    assert repaired["usb_geometry"] == input_stage["usb_geometry"]
    geometry = repaired["usb_geometry"]
    assert geometry["common_coupled_mm"] == pytest.approx(4.070927, abs=1e-6)
    assert geometry["branch_skew_mm"] == pytest.approx(0.007652, abs=1e-6)
    assert geometry["lengths_mm"]["USB_D+"] == pytest.approx(15.917195, abs=1e-6)
    strict = input_stage["strict_manufacturing_check"]["summary"]
    assert (strict["errors"], strict["waived"]) == (0, 0)
    assert repaired["strict_manufacturing_check"]["summary"]["warnings"] == strict["warnings"] - 1
    assert repaired["input_unchanged"] and repaired["saved"] and repaired["exit"] == 0
    assert (
        record["stages"]["dry_run"]["input_unchanged"] and record["stages"]["dry_run"]["exit"] == 0
    )
    assert [a["detail"] for a in record["stages"]["dry_run"]["actions"]] == [
        a["detail"] for a in repaired["actions"]
    ]


def test_record_names_the_derived_moves_and_the_controls():
    record = json.loads(RECORD.read_bytes())
    slide, transfer = record["stages"]["repaired"]["actions"]
    assert (slide["action"], slide["net"]) == ("slide_via", "USB_D+")
    assert slide["removed_vias"] == [LAUNCH_VIA] and DPLUS_CULPRIT in slide["removed"]
    assert slide["detail"].startswith(
        "slid [USB_D+] via from (146.100, 64.700) to (145.550, 65.250)"
    )
    assert (transfer["action"], transfer["net"]) == ("transfer_to_layer", "USB_CC1")
    assert CC1_CULPRIT in transfer["removed"] and transfer["removed_vias"] == []
    assert "anchored on through-hole pad J1.A5" in transfer["detail"]
    assert [v["at"] for v in transfer["added_vias"]] == [list(CC1_VIA)]
    controls = record["controls"]
    locked = controls["locked_via"]
    assert (locked["exit"], locked["saved"], locked["input_unchanged"]) == (2, False, True)
    assert not locked["output_written"] and "locked_via" in locked["unrepaired"][0]["detail"]
    for name in ("slide_alone", "reroute_alone"):
        control = controls[name]
        assert control["gerber"]["regions_with_contacts"] == [47, 2]
        assert control["native_refilled"]["violations"] == 0


def test_record_staircase_cleanup_names_its_points_in_sheet_coordinates():
    """Issue #11400: ``detail`` and ``added`` of one record share a coordinate system.

    The staged board's origin is (108.5, 57.5) mm; the cleanup record used to
    list its added legs in sheet coordinates and the same points in ``detail``
    board-relative.
    """
    record = json.loads(RECORD.read_bytes())
    (cleanup,) = record["stages"]["repaired"]["actions"][1]["staircase_cleanup"]
    first, second = cleanup["added"]
    assert (first["start"], first["end"]) == ([138.5, 67.325], [139.3129, 66.5121])
    assert (second["start"], second["end"]) == ([139.3129, 66.5121], [140.2879, 66.5121])
    assert cleanup["detail"] == (
        "replaced 7 segment(s) with 2: (138.500, 67.325) -> (139.313, 66.512) -> (140.288, 66.512)"
    )
    assert len(cleanup["removed"]) == 7 and cleanup["trimmed"] == []
