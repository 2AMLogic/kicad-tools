"""Board 03's acute-branch measurement record (Issue #10732).

``boards/03-usb-joystick/engineering/acute_branch_10732.py`` measured the
repair on the pinned KiCad toolchain and committed its JSON record and the
markdown note it renders from that record. The input is the tool-generated
Board 03 reissue candidate tracked in #8900.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
BOARD = ROOT / "boards" / "03-usb-joystick"
ENGINEERING = BOARD / "engineering"
SCRIPT = ENGINEERING / "acute_branch_10732.py"
RECORD = ENGINEERING / "acute-branch-10732.json"
NOTE = ENGINEERING / "acute-branch-10732.md"


def _script():
    spec = importlib.util.spec_from_file_location("board03_acute_branch_10732", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_committed_note_is_what_the_script_renders_from_the_committed_record():
    record = json.loads(RECORD.read_text())
    assert _script().render_note(record) == NOTE.read_text()


def test_unreleased_fragment_reports_the_coordinated_input_counts():
    fragment = ROOT / "changelog.d" / "10732.added.md"
    if not fragment.exists():
        # The release assembler freezes the entry and removes the fragment.
        assert "(Issue #10732)" in (ROOT / "CHANGELOG.md").read_text()
        return

    stage = json.loads(RECORD.read_text())["stages"]["acute-branch"]
    expected = (
        "On the coordinated Board 03 reissue input it repaired "
        f"{stage['repaired']} of {stage['findings']} junctions."
    )
    assert expected in " ".join(fragment.read_text().split())


def test_note_names_the_measured_board_plan_and_each_taps_disposition():
    record = json.loads(RECORD.read_text())
    record["input"] = {"path": "candidate/rebuilt.kicad_pcb", "sha256": "board-digest"}
    record["routing_plan"] = {"path": "candidate/reviewed.json", "sha256": "plan-digest"}
    stage = record["stages"]["acute-branch"]
    seed = {"layer": "F.Cu", "y": 2.0, "angle_deg": 45.0, "corner_class": "junction"}
    stage["sharp_trace_corner"] = [{**seed, "net": "SIG", "x": x} for x in (5.0, 8.0)]
    stage["unrepaired"] = [
        {"net": "SIG", "layer": "F.Cu", "location": [x, 2.0], "uuid": uid, "reason": reason}
        for x, uid, reason in [
            (8.0, "tap-b", "locked_segment"),
            (5.0, "vertex-a", "no_branch"),
            (8.0, "tap-c", "no_legal_landing"),
        ]
    ]
    note = _script().render_note(record)
    for identity in (
        "candidate/rebuilt.kicad_pcb",
        "board-digest",
        "candidate/reviewed.json",
        "plan-digest",
    ):
        assert identity in note
    for x, uid, reason in [
        (5, "vertex-a", "no_branch"),
        (8, "tap-b", "locked_segment"),
        (8, "tap-c", "no_legal_landing"),
    ]:
        assert any(f"({x}." in row and uid in row and reason in row for row in note.splitlines())
    assert "public stand-in" not in note and "Each residual is a tap" not in note


def test_note_renders_a_record_whose_acute_branch_stage_cleared_every_corner():
    record = json.loads(RECORD.read_text())
    stage = record["stages"]["acute-branch"]
    stage["sharp_trace_corner"] = []
    stage["unrepaired"] = []
    note = _script().render_note(record)
    assert "| `acute-branch` | 0 |" in note
    residual_table = note.split("| Residual site", 1)[1].split("## Saved and refilled copper", 1)[0]
    assert not any(line.startswith("| `") for line in residual_table.splitlines())


def test_explicit_routing_plan_is_checked_against_the_physical_board(tmp_path):
    measurement = _script()
    import check_manufacturing

    board = BOARD / "output" / "usb_joystick_routed.kicad_pcb"
    plan = json.loads((BOARD / "routing-plan.json").read_text())
    alternate = tmp_path / "reviewed.json"
    alternate.write_text(json.dumps(plan))
    checker = measurement._manufacturing_checker(alternate)
    assert checker.make_checker(board).pcb is not None
    plan["physical_sha256"] = "wrong-revision"
    alternate.write_text(json.dumps(plan))
    with pytest.raises(ValueError, match="Physical circuit differs"):
        checker.make_checker(board)
    assert check_manufacturing.PLAN == BOARD / "routing-plan.json"


def test_record_names_its_input_toolchain_and_producer():
    record = json.loads(RECORD.read_text())
    # The coordinated input and its reviewed routing plan from #8900.
    assert (
        record["input"]["sha256"]
        == "28abe0206cc0f39302c0338056bc112d4878abbc9650cec2a80444153fe06bbf"
    )
    assert (
        record["routing_plan"]["sha256"]
        == "1a061a05d8adb37f54e85bad5d63c8d8ce79ce06a6cbdf0d6a3f8709fc14679b"
    )
    assert record["toolchain"]["kicad_version"] == "10.0.6"  # the pinned evidence toolchain
    assert record["producer"]["script_sha256"] == hashlib.sha256(SCRIPT.read_bytes()).hexdigest()
    assert record["producer"]["dirty"] is False
    assert list(record["stages"]) == ["input", "dedupe", "redundant-copper", "acute-branch"]


def test_acute_branch_stage_carries_the_criterion_and_each_residuals_reason():
    """Every measurement the acceptance names is on the result, and each site
    the rule still reports has a reason."""
    record = json.loads(RECORD.read_text())
    last = record["stages"]["acute-branch"]
    for key in (
        "native_saved",
        "native_refilled",
        "pad_groups",
        "lvs",
        "usb_geometry",
        "kct_check",
    ):
        assert key in last, key
    assert last["kct_check"]["mask_assessment_coverage"] == ["complete"]
    assert last["native_saved"]["ran"] and last["native_refilled"]["ran"]
    residuals = {
        (site["net"], site["layer"], site["x"], site["y"]) for site in last["sharp_trace_corner"]
    }
    assert residuals == {
        (item["net"], item["layer"], *item["location"]) for item in last["unrepaired"]
    }
    assert all(item["reason"] for item in last["unrepaired"])
    # The tap repair clears every sharp corner left by redundant-copper cleanup.
    before = len(record["stages"]["redundant-copper"]["sharp_trace_corner"])
    assert (before, last["repaired"], len(residuals)) == (19, 19, 0)
    assert f"cleared {last['repaired']} sharp corners" in NOTE.read_text()
    for stage in (record["stages"]["input"], last):
        for key in ("native_saved", "native_refilled"):
            assert (stage[key]["violations"], stage[key]["opens"]) == (0, 0)
        assert stage["lvs"]["copper_clean"] and stage["lvs"]["label_clean"]
        assert stage["lvs"]["copper_bound_pad_count"] == 129
        assert stage["pad_groups"] == stage["native_refilled"]["pad_groups"]
    assert last["pad_groups"] == record["stages"]["input"]["pad_groups"]
