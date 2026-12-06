"""Board 03's routed silkscreen and its drilled holes (Issues #9065, #8900).

Board 03's shared finalizer runs on placement and after routing, so the
checks, fill and manufacturing package read finished artwork.

Both profiles must clear component and NPTH holes. Filled-via findings use
the shared informational grading from the #9795 operator ruling.
The final artwork must also be stable when the shared export pass runs again.
"""

from __future__ import annotations

import runpy
import shutil
from pathlib import Path

import pytest

from kicad_tools.manufacturers import get_profile
from kicad_tools.schema.pcb import PCB
from kicad_tools.validate.checker import DRCChecker
from kicad_tools.validate.rules.silkscreen import check_all_silkscreen, check_silk_hole_overlap

pytestmark = pytest.mark.usefixtures("unmeasured_silk_text_off")

BOARD = Path(__file__).resolve().parent.parent / "boards" / "03-usb-joystick"
ROUTED = BOARD / "output" / "usb_joystick_routed.kicad_pcb"
PROFILES = ("jlcpcb", "jlcpcb-tier1")


@pytest.mark.parametrize("profile", PROFILES)
def test_shipped_board_clears_component_and_npth_holes_on_both_profiles(profile: str):
    pcb = PCB.load(ROUTED)
    rules = get_profile(profile).get_design_rules(layers=4)
    assert not check_silk_hole_overlap(pcb, rules, include_vias=False).violations
    for finding in check_all_silkscreen(pcb, rules).violations:
        assert (finding.rule_id, finding.severity) == ("silk_hole_overlap", "info")
        assert finding.items[1].startswith("via at "), finding


@pytest.mark.parametrize("profile", PROFILES)
def test_pin1_marker_findings_stay_at_zero(profile: str):
    results = DRCChecker(PCB.load(ROUTED), manufacturer=profile, layers=4).check_pin1_markers()
    assert [v.rule_id for v in results.violations] == []


def test_the_shared_silk_pass_changes_nothing_on_the_shipped_board(tmp_path: Path):
    """The shared pass is at its fixed point on the committed bytes.

    It is the pass ``kct export`` runs; because it rewrites nothing here, the
    DRC and LVS reports describe the bytes that ship (the Board 04 defect of
    #10449).
    """
    for path in ROUTED.parent.glob("usb_joystick_routed.kicad_*"):
        shutil.copy2(path, tmp_path / path.name)
    for name in ("fabrication_overrides.json", "net_class_map.json"):
        shutil.copy2(ROUTED.parent / name, tmp_path / name)
    board = tmp_path / ROUTED.name
    recipe = runpy.run_path(str(BOARD / "generate_design.py"))

    report = recipe["finalize_silk"](board)

    assert (report["total_fixed"], report["total_moved"]) == (0, 0)
    assert board.read_bytes() == ROUTED.read_bytes()
