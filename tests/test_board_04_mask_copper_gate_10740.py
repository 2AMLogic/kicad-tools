"""The board-04 CI gate's ``mask_to_copper`` leg, seeded (Issue #10740).

The reviewed paid-drill validator does not select ``mask_to_copper``, so until
``scripts/ci/check_routed_drc_internal.py`` added the leg, the board-04 gate
could not see a mask finding on a fresh regen.  Here the leg runs for real on
the committed board and on a copy that carries the copper the issue measured:
a USER_LED track through the band beside its own U2/25 pad opening.

The native pass needs a qualified KiCad plot profile (the pinned image via
``KCT_KICAD_DOCKER=1``, or a qualified ``kicad-cli``).  Where neither is
reachable the control skips, as ``test_board_04_mask_repair_10664`` does; the
fail-closed half of the contract, a pass that measured nothing, is pinned with
a stubbed report in ``test_check_routed_drc_advisory.py``.
"""

from __future__ import annotations

import importlib.util
import shutil
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
BOARD = REPO_ROOT / "boards" / "04-stm32-devboard"
ROUTED = BOARD / "output" / "stm32_devboard_routed.kicad_pcb"
GATE = REPO_ROOT / "scripts" / "ci" / "check_routed_drc_internal.py"

#: The escape a fresh regen carried when the issue was filed: board-relative
#: mm, on the line ``x + y = 60.7`` that clips U2/25's opening.
SEEDED_USER_LED = ((35.3, 25.4), (48.15, 12.55))


def _load_gate():
    sys.path.insert(0, str(GATE.parent))
    spec = importlib.util.spec_from_file_location("check_routed_drc_internal_10740", GATE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _stage(name: str, tmp_path: Path) -> Path:
    staged = tmp_path / name
    shutil.copy2(ROUTED, staged)
    for suffix in (".kicad_pro", ".kicad_dru"):
        shutil.copy2(ROUTED.with_suffix(suffix), staged.with_suffix(suffix))
    return staged


def _mask_errors(pcb_path: Path) -> int | None:
    from kicad_tools.recipes.mask_repair import mask_error_count

    return mask_error_count(pcb_path, "jlcpcb-tier1")


def test_the_leg_fails_on_a_seeded_mask_violation(tmp_path: Path) -> None:
    from kicad_tools.schema.pcb import PCB

    clean = _stage("clean.kicad_pcb", tmp_path)
    clean_errors = _mask_errors(clean)
    if clean_errors is None:
        pytest.skip("the mask assessment needs the qualified KiCad plot profile")
    assert clean_errors == 0

    seeded = _stage("seeded.kicad_pcb", tmp_path)
    pcb = PCB.load(seeded)
    pcb.add_trace(*SEEDED_USER_LED, width=0.2, layer="F.Cu", net="USER_LED")
    pcb.save(seeded)
    assert _mask_errors(seeded) > 0

    gate = _load_gate()
    assert gate._run_mask_copper_check(clean, "jlcpcb-tier1", None).raw_blocking == 0
    outcome = gate._run_mask_copper_check(seeded, "jlcpcb-tier1", None)
    assert outcome.raw_blocking >= 1 and not outcome.applied
