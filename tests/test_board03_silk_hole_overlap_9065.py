"""Board 03's routed silkscreen and its drilled holes (Issues #9065, #8900).

PR #9061 shipped ``kct fix-silkscreen --clip-to-holes`` and
``kct place-silk-refs --over-holes`` but did not call them from board 03's
recipe.  The #8900 reissue runs both (their library equivalents) after
routing, then the shared legalisation pass every export runs (#9799), so the
checks, the fill and the package all read finished artwork.

The committed board had 5 ``silk_hole_overlap`` findings before the reissue.
It now has no error or warning, and one informational finding the tools do
not agree on (Issue #11429): the over-holes placer moves R4's reference off a
VBUS via, and the shared pass moves it back.  That via is filled and capped, which is why
the rule grades the overlap ``info`` (operator ruling #9795: silk over a via
is acceptable).  These tests hold the count there and name the one finding,
so a second one, or a worse grade, fails.
"""

from __future__ import annotations

import runpy
import shutil
from collections import Counter
from pathlib import Path

import pytest

from kicad_tools.manufacturers import get_profile
from kicad_tools.schema.pcb import PCB
from kicad_tools.validate.checker import DRCChecker
from kicad_tools.validate.rules.silkscreen import check_all_silkscreen

BOARD = Path(__file__).resolve().parent.parent / "boards" / "03-usb-joystick"
ROUTED = BOARD / "output" / "usb_joystick_routed.kicad_pcb"
PROFILES = ("jlcpcb", "jlcpcb-tier1")

#: The one finding left, as the rule words it.
R4_OVER_CAPPED_VIA = "Silkscreen R4 (reference) overlaps drilled hole of via at (146.100, 73.900)"


def _silk(profile: str, board: Path = ROUTED) -> list:
    rules = get_profile(profile).get_design_rules(layers=4)
    return check_all_silkscreen(PCB.load(board), rules).violations


@pytest.mark.parametrize("profile", PROFILES)
def test_no_silk_hole_overlap_is_an_error_or_a_warning(profile: str):
    overlaps = [v for v in _silk(profile) if v.rule_id == "silk_hole_overlap"]
    assert [(str(v.severity), v.message) for v in overlaps] == [("info", R4_OVER_CAPPED_VIA)]


@pytest.mark.parametrize("profile", PROFILES)
def test_the_silk_steps_leave_no_other_silk_finding(profile: str):
    """The clip and the moves did not trade hole overlap for pad findings."""
    counts = Counter(v.rule_id for v in _silk(profile))
    assert counts == {"silk_hole_overlap": 1}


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
