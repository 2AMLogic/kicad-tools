"""Board 03's routed silkscreen and its drilled holes (Issues #9065, #8900).

PR #9061 shipped ``kct fix-silkscreen --clip-to-holes`` and
``kct place-silk-refs --over-holes`` but did not call them from board 03's
recipe.  The #8900 reissue runs both (their library equivalents) after
routing, then the shared legalisation pass every export runs (#9799), so the
checks, the fill and the package all read finished artwork.

The five original hole overlaps must remain cleared on both JLCPCB profiles.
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
from kicad_tools.validate.rules.silkscreen import check_all_silkscreen

BOARD = Path(__file__).resolve().parent.parent / "boards" / "03-usb-joystick"
ROUTED = BOARD / "output" / "usb_joystick_routed.kicad_pcb"
PROFILES = ("jlcpcb", "jlcpcb-tier1")


@pytest.mark.parametrize("profile", PROFILES)
def test_shipped_board_has_no_silkscreen_findings(profile: str):
    rules = get_profile(profile).get_design_rules(layers=4)
    findings = check_all_silkscreen(PCB.load(ROUTED), rules).violations
    assert [(violation.rule_id, violation.message) for violation in findings] == []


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
