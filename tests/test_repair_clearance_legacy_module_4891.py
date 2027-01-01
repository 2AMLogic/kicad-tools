"""Clearance repair must find pads and footprints on pre-KiCad-6 boards (#4891).

The copper index and footprint lookup must both recognize legacy ``(module ...)``
containers alongside modern ``(footprint ...)`` containers.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from kicad_tools.drc.repair_clearance import ClearanceRepairer

# Two 0402 resistors with opposite pad-to-net assignments.
_LEGACY_MODULE_BOARD = """(kicad_pcb (version 4)
  (net 0 "")
  (net 1 "GND")
  (net 2 "+3.3V")
  (module R_0402 (layer F.Cu) (at 100 100)
    (fp_text reference R1 (at 0 1.5) (layer F.SilkS))
    (pad 1 smd roundrect (at -0.5 0) (size 0.5 0.6) (layers F.Cu F.Paste F.Mask) (net 1 "GND"))
    (pad 2 smd roundrect (at 0.5 0) (size 0.5 0.6) (layers F.Cu F.Paste F.Mask) (net 2 "+3.3V"))
  )
  (module R_0402 (layer F.Cu) (at 101.1 100)
    (fp_text reference R2 (at 0 1.5) (layer F.SilkS))
    (pad 1 smd roundrect (at -0.5 0) (size 0.5 0.6) (layers F.Cu F.Paste F.Mask) (net 2 "+3.3V"))
    (pad 2 smd roundrect (at 0.5 0) (size 0.5 0.6) (layers F.Cu F.Paste F.Mask) (net 1 "GND"))
  )
)
"""

# The same board, modern (footprint ...) spelling + quoted references.
_MODERN_FOOTPRINT_BOARD = """(kicad_pcb (version 20241229)
  (net 0 "")
  (net 1 "GND")
  (net 2 "+3.3V")
  (footprint "R_0402" (layer "F.Cu") (at 100 100)
    (fp_text reference "R1" (at 0 1.5) (layer "F.SilkS"))
    (pad "1" smd roundrect (at -0.5 0) (size 0.5 0.6) (layers "F.Cu" "F.Paste" "F.Mask") (net 1 "GND"))
    (pad "2" smd roundrect (at 0.5 0) (size 0.5 0.6) (layers "F.Cu" "F.Paste" "F.Mask") (net 2 "+3.3V"))
  )
  (footprint "R_0402" (layer "F.Cu") (at 101.1 100)
    (fp_text reference "R2" (at 0 1.5) (layer "F.SilkS"))
    (pad "1" smd roundrect (at -0.5 0) (size 0.5 0.6) (layers "F.Cu" "F.Paste" "F.Mask") (net 2 "+3.3V"))
    (pad "2" smd roundrect (at 0.5 0) (size 0.5 0.6) (layers "F.Cu" "F.Paste" "F.Mask") (net 1 "GND"))
  )
)
"""


def _write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "legacy.kicad_pcb"
    path.write_text(text)
    return path


@pytest.mark.parametrize(
    "board", [_LEGACY_MODULE_BOARD, _MODERN_FOOTPRINT_BOARD], ids=["module", "footprint"]
)
def test_indexed_pad_lookup(tmp_path: Path, board: str):
    repairer = ClearanceRepairer(_write(tmp_path, board))
    pads = [item for item in repairer._ensure_index() if item.kind == "pad"]
    assert len(pads) == 4

    by_ref_and_number = {}
    for pad in pads:
        assert pad.fp_node is not None
        ref = repairer._footprint_ref(pad.fp_node)
        by_ref_and_number[ref, str(pad.node.get_first_atom())] = pad

    assert {key: pad.net for key, pad in by_ref_and_number.items()} == {
        ("R1", "1"): "GND",
        ("R1", "2"): "+3.3V",
        ("R2", "1"): "+3.3V",
        ("R2", "2"): "GND",
    }
    resolved = repairer._resolve_item("R1-2", uuid="", loc=None, other=None)
    assert resolved is by_ref_and_number["R1", "2"]


class TestFindFootprintByRefLegacyModuleBoards:
    """``_find_footprint_by_ref`` must find a ``(module ...)`` footprint by reference."""

    def test_finds_module_footprint_by_reference(self, tmp_path: Path):
        repairer = ClearanceRepairer(_write(tmp_path, _LEGACY_MODULE_BOARD))

        result = repairer._find_footprint_by_ref("R1")

        assert result is not None, "footprint R1 not found inside (module ...) block (issue #4891)"
        fp_node, ref, x, y, locked, pad_count, is_connector = result
        assert ref == "R1"
        assert (x, y) == (100.0, 100.0)
        assert pad_count == 2

    def test_returns_none_for_missing_reference(self, tmp_path: Path):
        repairer = ClearanceRepairer(_write(tmp_path, _LEGACY_MODULE_BOARD))

        assert repairer._find_footprint_by_ref("U99") is None
