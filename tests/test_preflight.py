"""Tests for the pre-flight validation checker."""

import csv
import json
import re
from pathlib import Path

import pytest

from kicad_tools.export.preflight import (
    PreflightChecker,
    PreflightConfig,
    PreflightResult,
    _smd_edge_budget,
    smd_edge_budget_report_lines,
)

# ---------------------------------------------------------------------------
# PreflightResult tests
# ---------------------------------------------------------------------------


class TestPreflightResult:
    """Tests for the PreflightResult dataclass."""

    def test_to_dict_basic(self):
        r = PreflightResult(name="test", status="OK", message="all good")
        d = r.to_dict()
        assert d["name"] == "test"
        assert d["status"] == "OK"
        assert d["message"] == "all good"
        assert "details" not in d

    def test_to_dict_with_details(self):
        r = PreflightResult(name="test", status="FAIL", message="bad", details="extra info")
        d = r.to_dict()
        assert d["details"] == "extra info"

    def test_status_values(self):
        for status in ("OK", "WARN", "FAIL"):
            r = PreflightResult(name="t", status=status, message="m")
            assert r.status == status


# ---------------------------------------------------------------------------
# PreflightChecker -- PCB file checks
# ---------------------------------------------------------------------------


class TestPreflightPCBFile:
    """Tests for the PCB file check."""

    def test_missing_pcb_fails(self, tmp_path):
        checker = PreflightChecker(
            pcb_path=tmp_path / "nonexistent.kicad_pcb",
            config=PreflightConfig(skip_drc=True, skip_erc=True),
        )
        results = checker.run_all()
        pcb_result = _find_result(results, "pcb_file")
        assert pcb_result is not None
        assert pcb_result.status == "FAIL"

    def test_valid_pcb_ok(self, tmp_path):
        pcb = _create_minimal_pcb(tmp_path)
        checker = PreflightChecker(
            pcb_path=pcb,
            config=PreflightConfig(skip_drc=True, skip_erc=True),
        )
        results = checker.run_all()
        pcb_result = _find_result(results, "pcb_file")
        assert pcb_result is not None
        assert pcb_result.status == "OK"

    def test_unparseable_pcb_fails(self, tmp_path):
        pcb = tmp_path / "broken.kicad_pcb"
        pcb.write_text("this is not valid s-expression")
        checker = PreflightChecker(
            pcb_path=pcb,
            config=PreflightConfig(skip_drc=True, skip_erc=True),
        )
        results = checker.run_all()
        pcb_result = _find_result(results, "pcb_file")
        assert pcb_result is not None
        assert pcb_result.status == "FAIL"


# ---------------------------------------------------------------------------
# PreflightChecker -- schematic checks
# ---------------------------------------------------------------------------


class TestPreflightSchematic:
    """Tests for the schematic file check."""

    def test_no_schematic_warns(self, tmp_path):
        pcb = _create_minimal_pcb(tmp_path)
        checker = PreflightChecker(
            pcb_path=pcb,
            schematic_path=None,
            config=PreflightConfig(skip_drc=True, skip_erc=True),
        )
        results = checker.run_all()
        sch_result = _find_result(results, "schematic_file")
        assert sch_result is not None
        assert sch_result.status in ("OK", "WARN")

    def test_missing_schematic_warns(self, tmp_path):
        pcb = _create_minimal_pcb(tmp_path)
        checker = PreflightChecker(
            pcb_path=pcb,
            schematic_path=tmp_path / "nonexistent.kicad_sch",
            config=PreflightConfig(skip_drc=True, skip_erc=True),
        )
        results = checker.run_all()
        sch_result = _find_result(results, "schematic_file")
        assert sch_result is not None
        assert sch_result.status == "WARN"

    def test_existing_schematic_ok(self, tmp_path):
        pcb = _create_minimal_pcb(tmp_path)
        sch = tmp_path / "board.kicad_sch"
        sch.write_text('(kicad_sch (version 20231120) (generator "eeschema"))')
        checker = PreflightChecker(
            pcb_path=pcb,
            schematic_path=sch,
            config=PreflightConfig(skip_drc=True, skip_erc=True),
        )
        results = checker.run_all()
        sch_result = _find_result(results, "schematic_file")
        assert sch_result is not None
        assert sch_result.status == "OK"

    def test_auto_detect_schematic(self, tmp_path):
        """If schematic_path is None, auto-detect from PCB name."""
        pcb = _create_minimal_pcb(tmp_path)
        # Create matching schematic
        sch = tmp_path / "board.kicad_sch"
        sch.write_text('(kicad_sch (version 20231120) (generator "eeschema"))')
        checker = PreflightChecker(
            pcb_path=pcb,
            schematic_path=None,
            config=PreflightConfig(skip_drc=True, skip_erc=True),
        )
        results = checker.run_all()
        sch_result = _find_result(results, "schematic_file")
        assert sch_result is not None
        assert sch_result.status == "OK"
        assert "auto-detected" in sch_result.message


# ---------------------------------------------------------------------------
# PreflightChecker -- schematic footprint completeness gate (issue #3866)
# ---------------------------------------------------------------------------


_SCH_WITH_MISSING_FP = """(kicad_sch
    (version 20231120)
    (generator "test")
    (uuid "00000000-0000-0000-0000-0000000000ff")
    (paper "A4")
    (lib_symbols)
    (symbol
        (lib_id "Device:R")
        (at 50 50 0)
        (unit 1)
        (in_bom yes)
        (on_board yes)
        (dnp no)
        (uuid "11111111-1111-1111-1111-111111111111")
        (property "Reference" "R1" (at 0 0 0))
        (property "Value" "10k" (at 0 0 0))
        (property "Footprint" "" (at 0 0 0))
        (pin "1" (uuid "11111111-1111-1111-1111-000000000001"))
        (pin "2" (uuid "11111111-1111-1111-1111-000000000002"))
        (instances (project "test" (path "/" (reference "R1") (unit 1))))
    )
    (sheet_instances (path "/" (page "1")))
)
"""

_SCH_ALL_FP_SET = """(kicad_sch
    (version 20231120)
    (generator "test")
    (uuid "00000000-0000-0000-0000-0000000000fe")
    (paper "A4")
    (lib_symbols)
    (symbol
        (lib_id "Device:R")
        (at 50 50 0)
        (unit 1)
        (in_bom yes)
        (on_board yes)
        (dnp no)
        (uuid "22222222-2222-2222-2222-222222222222")
        (property "Reference" "R1" (at 0 0 0))
        (property "Value" "10k" (at 0 0 0))
        (property "Footprint" "Resistor_SMD:R_0402_1005Metric" (at 0 0 0))
        (pin "1" (uuid "22222222-2222-2222-2222-000000000001"))
        (pin "2" (uuid "22222222-2222-2222-2222-000000000002"))
        (instances (project "test" (path "/" (reference "R1") (unit 1))))
    )
    (sheet_instances (path "/" (page "1")))
)
"""


class TestPreflightSchematicFootprints:
    """The schematic-footprint completeness gate fails loud (issue #3866)."""

    def test_missing_footprint_fails(self, tmp_path):
        pcb = _create_minimal_pcb(tmp_path)
        sch = tmp_path / "board.kicad_sch"
        sch.write_text(_SCH_WITH_MISSING_FP)
        checker = PreflightChecker(
            pcb_path=pcb,
            schematic_path=sch,
            config=PreflightConfig(skip_drc=True, skip_erc=True),
        )
        results = checker.run_all()
        fp_result = _find_result(results, "schematic_footprints")
        assert fp_result is not None
        assert fp_result.status == "FAIL"
        assert "R1" in fp_result.details
        assert "assign-footprints" in fp_result.details
        # The overall preflight is blocked.
        assert checker.has_failures(results)

    def test_all_footprints_present_ok(self, tmp_path):
        pcb = _create_minimal_pcb(tmp_path)
        sch = tmp_path / "board.kicad_sch"
        sch.write_text(_SCH_ALL_FP_SET)
        checker = PreflightChecker(
            pcb_path=pcb,
            schematic_path=sch,
            config=PreflightConfig(skip_drc=True, skip_erc=True),
        )
        results = checker.run_all()
        fp_result = _find_result(results, "schematic_footprints")
        assert fp_result is not None
        assert fp_result.status == "OK"

    def test_blank_schematic_footprint_but_placed_on_pcb_ok(self, tmp_path):
        """Export reconciliation: a schematic-blank Footprint field whose
        component IS placed on the PCB with a footprint must NOT block
        export (issue #3866 / board-05).

        The export gate runs on a routed PCB about to be manufactured. A
        component that is on the PCB with a concrete footprint is
        manufacturable even if its *schematic* Footprint field is blank
        (e.g. a generator that builds the PCB but never writes footprints
        back into the schematic -- the board-05 case). This is the
        reconciliation the Judge required."""
        pcb = _create_pcb_with_footprints(tmp_path, ["R1"])
        sch = tmp_path / "board.kicad_sch"
        # R1 has a BLANK schematic Footprint field...
        sch.write_text(_SCH_WITH_MISSING_FP)
        checker = PreflightChecker(
            pcb_path=pcb,
            schematic_path=sch,
            config=PreflightConfig(skip_drc=True, skip_erc=True),
        )
        results = checker.run_all()
        fp_result = _find_result(results, "schematic_footprints")
        assert fp_result is not None
        # ...but R1 IS on the PCB with a footprint -> manufacturable -> OK.
        assert fp_result.status == "OK", fp_result.details
        assert not checker.has_failures(results)

    def test_blank_schematic_footprint_absent_from_pcb_fails(self, tmp_path):
        """Export reconciliation: a schematic component with a blank
        Footprint field that is ALSO absent from the PCB is genuinely
        unmanufacturable and MUST block export (issue #3866)."""
        # PCB has a different component (C9), so R1 from the schematic is
        # absent from the PCB entirely.
        pcb = _create_pcb_with_footprints(tmp_path, ["C9"])
        sch = tmp_path / "board.kicad_sch"
        sch.write_text(_SCH_WITH_MISSING_FP)
        checker = PreflightChecker(
            pcb_path=pcb,
            schematic_path=sch,
            config=PreflightConfig(skip_drc=True, skip_erc=True),
        )
        results = checker.run_all()
        fp_result = _find_result(results, "schematic_footprints")
        assert fp_result is not None
        assert fp_result.status == "FAIL", fp_result.message
        assert "R1" in fp_result.details
        assert "assign-footprints" in fp_result.details
        assert checker.has_failures(results)

    def test_blank_schematic_footprint_on_pcb_without_footprint_fails(self, tmp_path):
        """Export reconciliation: a schematic component present on the PCB
        but WITHOUT a library footprint name is unmanufacturable and MUST
        block export (issue #3866)."""
        # A PCB footprint for R1 with an EMPTY library footprint name.
        pcb_content = """(kicad_pcb (version 20231014) (generator "pcbnew")
  (general (thickness 1.6) (legacy_teardrops no))
  (paper "A4")
  (layers
    (0 "F.Cu" signal)
    (31 "B.Cu" signal)
    (44 "Edge.Cuts" user)
  )
  (net 0 "")
  (gr_line (start 0 0) (end 50 0) (layer "Edge.Cuts") (width 0.1))
  (gr_line (start 50 0) (end 50 50) (layer "Edge.Cuts") (width 0.1))
  (gr_line (start 50 50) (end 0 50) (layer "Edge.Cuts") (width 0.1))
  (gr_line (start 0 50) (end 0 0) (layer "Edge.Cuts") (width 0.1))
  (footprint ""
    (layer "F.Cu")
    (at 25 25)
    (attr smd)
    (fp_text reference "R1" (at 0 -1.5) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15))))
    (fp_text value "10k" (at 0 1.5) (layer "F.Fab") (effects (font (size 1 1) (thickness 0.15))))
    (pad "1" smd rect (at -0.5 0) (size 0.6 0.5) (layers "F.Cu" "F.Paste" "F.Mask") (net 0 ""))
  )
)
"""
        pcb = tmp_path / "board.kicad_pcb"
        pcb.write_text(pcb_content)
        sch = tmp_path / "board.kicad_sch"
        sch.write_text(_SCH_WITH_MISSING_FP)
        checker = PreflightChecker(
            pcb_path=pcb,
            schematic_path=sch,
            config=PreflightConfig(skip_drc=True, skip_erc=True),
        )
        results = checker.run_all()
        fp_result = _find_result(results, "schematic_footprints")
        assert fp_result is not None
        assert fp_result.status == "FAIL", fp_result.message
        assert "R1" in fp_result.details
        assert checker.has_failures(results)


# ---------------------------------------------------------------------------
# PreflightChecker -- board outline checks
# ---------------------------------------------------------------------------


class TestPreflightBoardOutline:
    """Tests for board outline validation."""

    def test_no_outline_fails(self, tmp_path):
        pcb = _create_minimal_pcb(tmp_path, include_outline=False)
        checker = PreflightChecker(
            pcb_path=pcb,
            config=PreflightConfig(skip_drc=True, skip_erc=True),
        )
        results = checker.run_all()
        outline_result = _find_result(results, "board_outline")
        assert outline_result is not None
        assert outline_result.status == "FAIL"

    def test_closed_outline_ok(self, tmp_path):
        pcb = _create_minimal_pcb(tmp_path, include_outline=True)
        checker = PreflightChecker(
            pcb_path=pcb,
            config=PreflightConfig(skip_drc=True, skip_erc=True),
        )
        results = checker.run_all()
        outline_result = _find_result(results, "board_outline")
        assert outline_result is not None
        assert outline_result.status == "OK"

    def test_gr_rect_outline_ok(self, tmp_path):
        """Board outline defined via gr_rect on Edge.Cuts should pass."""
        pcb_content = """(kicad_pcb (version 20231014) (generator "pcbnew")
  (general
    (thickness 1.6)
    (legacy_teardrops no)
  )
  (paper "A4")
  (layers
    (0 "F.Cu" signal)
    (31 "B.Cu" signal)
    (44 "Edge.Cuts" user)
  )
  (net 0 "")
  (gr_rect (start 0 0) (end 50 50)
    (stroke (width 0.1) (type default))
    (fill none)
    (layer "Edge.Cuts")
    (uuid "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"))
)
"""
        pcb_path = tmp_path / "board.kicad_pcb"
        pcb_path.write_text(pcb_content)
        checker = PreflightChecker(
            pcb_path=pcb_path,
            config=PreflightConfig(skip_drc=True, skip_erc=True),
        )
        results = checker.run_all()
        outline_result = _find_result(results, "board_outline")
        assert outline_result is not None
        assert outline_result.status == "OK"

    def test_no_outline_error_message_empty(self, tmp_path):
        """When Edge.Cuts has no content, message says 'No board outline found'."""
        pcb = _create_minimal_pcb(tmp_path, include_outline=False)
        checker = PreflightChecker(
            pcb_path=pcb,
            config=PreflightConfig(skip_drc=True, skip_erc=True),
        )
        results = checker.run_all()
        outline_result = _find_result(results, "board_outline")
        assert outline_result is not None
        assert "No board outline found" in outline_result.message


# ---------------------------------------------------------------------------
# PreflightChecker -- board dimensions checks
# ---------------------------------------------------------------------------


class TestPreflightBoardDimensions:
    """Tests for board dimension validation."""

    def test_normal_size_ok(self, tmp_path):
        pcb = _create_minimal_pcb(tmp_path, include_outline=True)
        checker = PreflightChecker(
            pcb_path=pcb,
            config=PreflightConfig(skip_drc=True, skip_erc=True),
        )
        results = checker.run_all()
        dim_result = _find_result(results, "board_dimensions")
        assert dim_result is not None
        assert dim_result.status == "OK"


# ---------------------------------------------------------------------------
# PreflightChecker -- drill holes check
# ---------------------------------------------------------------------------


class TestPreflightDrillHoles:
    """Tests for drill holes presence check."""

    def test_no_drill_holes_warns(self, tmp_path):
        pcb = _create_minimal_pcb(tmp_path, include_outline=True)
        checker = PreflightChecker(
            pcb_path=pcb,
            config=PreflightConfig(skip_drc=True, skip_erc=True),
        )
        results = checker.run_all()
        drill_result = _find_result(results, "drill_holes")
        assert drill_result is not None
        # A minimal board with no components: WARN expected
        assert drill_result.status == "WARN"

    def test_with_vias_ok(self, tmp_path):
        pcb = _create_pcb_with_via(tmp_path)
        checker = PreflightChecker(
            pcb_path=pcb,
            config=PreflightConfig(skip_drc=True, skip_erc=True),
        )
        results = checker.run_all()
        drill_result = _find_result(results, "drill_holes")
        assert drill_result is not None
        assert drill_result.status == "OK"


# ---------------------------------------------------------------------------
# PreflightChecker -- assembly lead fit (issue #10299)
# ---------------------------------------------------------------------------

# The fabricator's lower finished-hole tolerance (4-space indented for the
# ``requirements.manufacturing`` block).
_LEAD_FIT_TOLERANCE_YAML = (
    "    finished_hole_tolerance_mm: -0.08\n"
    "    finished_hole_tolerance_source: JLCPCB capabilities, through-hole tolerances\n"
)

# The STW70N60DM2 lead from the original report (issue #10299): a
# 1.40 x 0.80 mm rectangular lead whose 1.61245 mm diagonal exceeds a
# 1.50 mm finished hole.
_RECT_LEAD_YAML = (
    "  - ref: Q1\n"
    "    part: STW70N60DM2\n"
    "    lead:\n"
    "      shape: rectangular\n"
    "      width_mm: 1.40\n"
    "      thickness_mm: 0.80\n"
    '      source: "STW70N60DM2 datasheet package drawing, pp. 9-10"\n'
)


def _create_pcb_with_lead_pads(
    directory: Path,
    ref_pads: dict[str, list[str]],
    filename: str = "board.kicad_pcb",
    lib_ids: dict[str, str] | None = None,
) -> Path:
    """Create a PCB whose footprints carry raw ``(pad ...)`` node strings.

    Each *ref_pads* value is a list of full pad S-expression strings, so
    tests control the drill geometry (round, slot, non-plated, SMD)
    exactly.  A closed board outline is included so other checks pass.
    *lib_ids* overrides a reference's footprint library id.
    """
    footprints = []
    for i, (ref, pads) in enumerate(ref_pads.items()):
        x = 10.0 + i * 10.0
        pad_block = "\n    ".join(pads)
        lib_id = (lib_ids or {}).get(ref, "Package_TO_SOT_THT:TO-247-3_Vertical")
        footprints.append(
            f"""  (footprint "{lib_id}"
    (layer "F.Cu")
    (at {x} 25)
    (attr through_hole)
    (fp_text reference "{ref}" (at 0 -1.5) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15))))
    (fp_text value "PART" (at 0 1.5) (layer "F.Fab") (effects (font (size 1 1) (thickness 0.15))))
    {pad_block}
  )"""
        )

    fp_block = "\n".join(footprints)
    content = f"""(kicad_pcb (version 20231014) (generator "pcbnew")
  (general
    (thickness 1.6)
    (legacy_teardrops no)
  )
  (paper "A4")
  (layers
    (0 "F.Cu" signal)
    (31 "B.Cu" signal)
    (44 "Edge.Cuts" user)
  )
  (net 0 "")
  (gr_line (start 0 0) (end 50 0) (layer "Edge.Cuts") (width 0.1))
  (gr_line (start 50 0) (end 50 50) (layer "Edge.Cuts") (width 0.1))
  (gr_line (start 50 50) (end 0 50) (layer "Edge.Cuts") (width 0.1))
  (gr_line (start 0 50) (end 0 0) (layer "Edge.Cuts") (width 0.1))
{fp_block}
)
"""
    pcb_path = directory / filename
    pcb_path.write_text(content)
    return pcb_path


def _tht_pad(number: str, drill: float) -> str:
    """A plated round-hole through-hole pad."""
    return (
        f'(pad "{number}" thru_hole circle (at 0 0) (size 2.7 2.7) '
        f'(drill {drill}) (layers "*.Cu" "*.Mask") (net 0 ""))'
    )


def _tht_pad_at(number: str, drill: float, x: float, y: float = 0.0) -> str:
    """A plated round-hole through-hole pad at a footprint-local position."""
    return (
        f'(pad "{number}" thru_hole circle (at {x} {y}) (size 2.7 2.7) '
        f'(drill {drill}) (layers "*.Cu" "*.Mask") (net 0 ""))'
    )


def _slot_pad(number: str, w: float, h: float) -> str:
    """A plated slot-hole through-hole pad."""
    return (
        f'(pad "{number}" thru_hole oval (at 0 0) (size 2.7 3.9) '
        f'(drill oval {w} {h}) (layers "*.Cu" "*.Mask") (net 0 ""))'
    )


def _np_pad(number: str, drill: float) -> str:
    """A non-plated through-hole pad (np_thru_hole)."""
    return (
        f'(pad "{number}" np_thru_hole circle (at 0 0) (size 2.7 2.7) '
        f'(drill {drill}) (layers "*.Cu" "*.Mask") (net 0 ""))'
    )


def _smd_pad(number: str) -> str:
    return (
        f'(pad "{number}" smd rect (at 0 0) (size 1.0 1.0) '
        f'(layers "F.Cu" "F.Paste" "F.Mask") (net 0 ""))'
    )


def _write_lead_spec(
    directory: Path,
    entries: str = "",
    manufacturing: str = "",
    wires: str = "",
    no_lead: str = "",
) -> Path:
    """Write ``project.kct`` with optional ``bom_entries`` and manufacturing block.

    *entries* is the (already 2-space indented) ``bom_entries`` list YAML;
    *manufacturing* is the (already 4-space indented) content of
    ``requirements.manufacturing``; *wires* is the (already 2-space
    indented) ``wire_terminations`` list YAML; *no_lead* is the (already
    2-space indented) ``no_lead_pads`` list YAML.
    """
    text = "kct_version: '1.0'\nproject:\n  name: T\n"
    if manufacturing:
        text += "requirements:\n  manufacturing:\n" + manufacturing
    if entries:
        text += "bom_entries:\n" + entries
    if wires:
        text += "wire_terminations:\n" + wires
    if no_lead:
        text += "no_lead_pads:\n" + no_lead
    spec_file = directory / "project.kct"
    spec_file.write_text(text)
    return spec_file


def _run_lead_fit(pcb_path: Path):
    checker = PreflightChecker(
        pcb_path=pcb_path,
        config=PreflightConfig(skip_drc=True, skip_erc=True),
    )
    results = checker.run_all()
    result = _find_result(results, "assembly_lead_fit")
    assert result is not None, "assembly_lead_fit result missing from run_all()"
    return result


# Issue #10473: a wire landing on a 3.00 mm finished hole at -0.08 mm
# tolerance (2.92 mm minimum).  A 2.40 mm prepared end clears by +0.52 mm;
# a 3.10 mm ferrule barrel interferes by -0.18 mm.
_WIRE_HOLE_MM = 3.00
_WIRE_SOURCE = "harness drawing H-101, tinned 18 AWG tip measured with calipers"
_FERRULE_SOURCE = "ferrule datasheet, maximum barrel outside diameter"

# The populated through-hole component on the wire fixture: its own MPN,
# LCSC part number and lead profile.
_CONTROL_YAML = (
    "  - ref: Q1\n"
    "    part: CONTROL\n"
    "    lcsc: C12345\n"
    "    lead: {shape: round, diameter_mm: 1.0, source: drawing}\n"
)


def _wire_yaml(pad, diameter: str = "2.40", source: str = _WIRE_SOURCE, ref: str = "J1") -> str:
    """One 2-space indented wire_terminations declaration for ref / pad."""
    return f"  - ref: {ref}\n    pad: {pad}\n    diameter_mm: {diameter}\n    source: {source}\n"


# Three wires on J1 and two on R5, every prepared end 2.40 mm.
_LANDING_YAML = "".join(
    [_wire_yaml(n) for n in (1, 2, 3)] + [_wire_yaml(n, ref="R5") for n in (1, 2)]
)

# The same landing with J1 pad 2 changed to a 3.10 mm ferrule.
_FERRULE_LANDING_YAML = (
    _wire_yaml(1)
    + _wire_yaml(2, "3.10", _FERRULE_SOURCE)
    + _wire_yaml(3)
    + _wire_yaml(1, ref="R5")
    + _wire_yaml(2, ref="R5")
)


def _wire_board(directory: Path) -> Path:
    """J1 takes three wires, R5 lands a remote chassis resistor on two wire pads
    and Q1 is the populated through-hole component (the control)."""
    return _create_pcb_with_lead_pads(
        directory,
        {
            "J1": [_tht_pad(str(n), _WIRE_HOLE_MM) for n in (1, 2, 3)],
            "R5": [_tht_pad(str(n), _WIRE_HOLE_MM) for n in (1, 2)],
            "Q1": [_tht_pad("1", 2.20)],
        },
    )


def _by_pad(result: PreflightResult) -> dict:
    """Index a lead-fit result's per-pad findings by reference and pad."""
    return {(f["reference"], f["pad"]): f for f in result.data["pads"]}


class TestPreflightLeadFit:
    """Through-hole lead dimensions vs the finished plated hole (issue #10299)."""

    @pytest.mark.parametrize("no_spec", [False, True])
    def test_export_spec_selection(self, tmp_path, no_spec):
        from kicad_tools.cli.export_cmd import build_manufacturing_config
        from kicad_tools.export.manufacturing import ManufacturingPackage

        pcb = _create_pcb_with_lead_pads(tmp_path, {"Q1": [_tht_pad("1", 1.5)]})
        _write_lead_spec(
            tmp_path,
            _RECT_LEAD_YAML.replace("STW70N60DM2", "SMALL").replace("1.40", "0.4"),
            _LEAD_FIT_TOLERANCE_YAML,
        )
        variant = tmp_path / "variant"
        variant.mkdir()
        selected = _write_lead_spec(variant, _RECT_LEAD_YAML, _LEAD_FIT_TOLERANCE_YAML)
        config = build_manufacturing_config(
            output_dir=tmp_path,
            spec_path=selected,
            no_spec=no_spec,
            strict_preflight=True,
            skip_drc=True,
            skip_erc=True,
        )
        results = ManufacturingPackage(pcb_path=pcb, config=config)._run_preflight()
        result = _find_result(results, "assembly_lead_fit")
        (pad,) = result.data["pads"]
        if no_spec:
            assert result.status == "WARN"
            assert pad["status"] == "unassessed" and pad["mpn"] is None
        else:
            assert result.status == "FAIL"
            assert pad["mpn"] == "STW70N60DM2"

    @pytest.mark.parametrize(
        ("profile", "reason"),
        [
            ("{shape: rectangular, width_mm: 1.4, source: drawing}", "thickness_mm"),
            ("{shape: oval, source: drawing}", "shape"),
        ],
    )
    def test_invalid_profile_is_local(self, tmp_path, profile, reason):
        pcb = _create_pcb_with_lead_pads(
            tmp_path,
            {
                "Q1": [_tht_pad("1", 1.5), _tht_pad("2", 1.5)],
                "Q2": [_tht_pad("1", 1.5)],
            },
        )
        _write_lead_spec(
            tmp_path,
            _RECT_LEAD_YAML
            + f'    pad_leads:\n      "2": {profile}\n'
            + f"  - ref: Q2\n    part: SECOND\n    lead: {profile}\n",
            _LEAD_FIT_TOLERANCE_YAML,
        )
        result = _run_lead_fit(pcb)
        assert result.status == "FAIL"
        good, override, other = result.data["pads"]
        assert good["status"] == "fail" and good["mpn"] == "STW70N60DM2"
        assert override["mpn"] == good["mpn"] and other["mpn"] == "SECOND"
        for finding in (override, other):
            assert finding["status"] == "unassessed"
            assert reason in finding["reason"]

    @pytest.mark.parametrize(
        ("overrides", "manufacturing", "pad_error", "tolerance_error"),
        [
            (
                "{1: {shape: round, diameter_mm: 1, source: drawing}}",
                _LEAD_FIT_TOLERANCE_YAML,
                None,
                None,
            ),
            ("[]", _LEAD_FIT_TOLERANCE_YAML, "pad_leads", None),
            ("{1: {shape: oval, source: drawing}}", _LEAD_FIT_TOLERANCE_YAML, "shape", None),
            (
                '{"1": {shape: round, diameter_mm: 1, source: drawing}}',
                "    finished_hole_tolerance_mm: -0.08\n",
                None,
                "finished_hole_tolerance_source",
            ),
            (
                "[]",
                "    finished_hole_tolerance_mm: 0.08\n",
                "pad_leads",
                "finished_hole_tolerance_mm",
            ),
        ],
    )
    def test_preserve_nominal_fit_and_exported_assignment(
        self, tmp_path, overrides, manufacturing, pad_error, tolerance_error
    ):
        from kicad_tools.export.assembly import AssemblyConfig, AssemblyPackage

        pcb = _create_pcb_with_lead_pads(
            tmp_path, {ref: [_tht_pad("1", 1.5)] for ref in ("Q1", "Q2")}
        )
        _write_lead_spec(
            tmp_path,
            _RECT_LEAD_YAML
            + "    lcsc: C12345\n  - ref: Q2\n    part: SECOND\n"
            + "    lead: {shape: round, diameter_mm: 2, source: drawing}\n"
            + f"    pad_leads: {overrides}\n",
            manufacturing,
        )
        result = _run_lead_fit(pcb)
        assert result.status == "FAIL"
        q1, q2 = result.data["pads"]
        assert q1["mpn"] == "STW70N60DM2"
        assert q1["nominal_status"] == "fail"
        assert q1["nominal_margin_mm"] == -0.112
        if tolerance_error:
            assert q1["tolerance"]["status"] == "unassessed"
            assert tolerance_error in q1["tolerance"]["reason"]
            assert "minimum_margin_mm" not in q1["tolerance"]
        else:
            assert q1["tolerance"]["minimum_margin_mm"] == -0.192
        assert q2["mpn"] == "SECOND"
        if pad_error:
            assert q2["status"] == "unassessed"
            assert pad_error in q2["reason"]
        else:
            assert q2["nominal_margin_mm"] == 0.5

        package = AssemblyPackage(
            pcb_path=pcb,
            schematic_path=None,
            config=AssemblyConfig(bom_source="pcb", auto_lcsc=False),
        )
        exported = package.export(tmp_path / "assembly")
        with exported.bom_path.open(newline="", encoding="utf-8-sig") as bom:
            assignments = {row["Designator"]: row["LCSC Part #"] for row in csv.DictReader(bom)}
        assert assignments["Q1"] == "C12345"

    @pytest.mark.parametrize(
        ("fab", "status"), [("pcbway", "unassessed"), ("jlcpcb-tier1", "pass")]
    )
    def test_fabricator_tolerance(self, tmp_path, fab, status):
        pcb = _create_pcb_with_lead_pads(tmp_path, {"Q1": [_tht_pad("1", 2.2)]})
        _write_lead_spec(
            tmp_path, _RECT_LEAD_YAML, "    target_fab: jlcpcb\n" + _LEAD_FIT_TOLERANCE_YAML
        )
        results = PreflightChecker(pcb, manufacturer=fab).run_all()
        (pad,) = _find_result(results, "assembly_lead_fit").data["pads"]
        assert pad["nominal_status"] == "pass"
        assert pad["tolerance"]["status"] == status
        if status == "unassessed":
            assert fab in pad["tolerance"]["reason"]
            assert "minimum_margin_mm" not in pad["tolerance"]

    @pytest.mark.parametrize(("diameter", "status"), [(1.10, "pass"), (1.10001, "fail")])
    def test_minimum_clearance_before_display_rounding(self, tmp_path, diameter, status):
        pcb = _create_pcb_with_lead_pads(tmp_path, {"Q1": [_tht_pad("1", 1.2)]})
        _write_lead_spec(
            tmp_path,
            f"  - ref: Q1\n    part: ROUND\n    lead: {{shape: round, diameter_mm: {diameter}, source: drawing}}\n",
            _LEAD_FIT_TOLERANCE_YAML.replace("-0.08", "-0.10"),
        )
        (pad,) = _run_lead_fit(pcb).data["pads"]
        assert pad["status"] == status
        assert pad["tolerance"]["status"] == status
        assert pad["tolerance"]["minimum_margin_mm"] == 0.0

    def test_dnp_footprint_excluded(self, tmp_path):
        pcb = _create_pcb_with_lead_pads(tmp_path, {"Q1": [_tht_pad("1", 1.5)]})
        pcb.write_text(pcb.read_text().replace("(attr through_hole)", "(attr through_hole dnp)"))
        _write_lead_spec(tmp_path, _RECT_LEAD_YAML, _LEAD_FIT_TOLERANCE_YAML)
        result = _run_lead_fit(pcb)
        assert result.status == "OK"
        assert result.data["pads"] == []

    def test_rectangular_lead_fails_nominal_fit_on_1_50_mm_hole(self, tmp_path):
        """The original report's case: 1.61245 mm diagonal vs a 1.50 mm hole."""
        pcb = _create_pcb_with_lead_pads(tmp_path, {"Q1": [_tht_pad("1", 1.50)]})
        _write_lead_spec(tmp_path, _RECT_LEAD_YAML, _LEAD_FIT_TOLERANCE_YAML)

        result = _run_lead_fit(pcb)

        assert result.status == "FAIL"
        (finding,) = result.data["pads"]
        assert finding["status"] == "fail"
        assert finding["nominal_status"] == "fail"
        assert finding["nominal_margin_mm"] == pytest.approx(-0.112)
        assert finding["required_diameter_mm"] == pytest.approx(1.612)
        assert finding["tolerance"]["minimum_hole_mm"] == pytest.approx(1.42)
        assert finding["tolerance"]["minimum_margin_mm"] == pytest.approx(-0.192)

    def test_assessed_finding_carries_full_evidence(self, tmp_path):
        """Each finding identifies MPN, reference, pad, hole, lead and source."""
        pcb = _create_pcb_with_lead_pads(tmp_path, {"Q1": [_tht_pad("2", 2.20)]})
        _write_lead_spec(tmp_path, _RECT_LEAD_YAML, _LEAD_FIT_TOLERANCE_YAML)

        result = _run_lead_fit(pcb)

        (finding,) = result.data["pads"]
        assert finding["reference"] == "Q1"
        assert finding["pad"] == "2"
        assert finding["mpn"] == "STW70N60DM2"
        assert finding["hole"] == {"shape": "round", "diameter_mm": pytest.approx(2.2)}
        assert finding["lead"]["shape"] == "rectangular"
        assert finding["lead"]["width_mm"] == pytest.approx(1.4)
        assert finding["lead"]["thickness_mm"] == pytest.approx(0.8)
        assert finding["lead"]["source"] == "STW70N60DM2 datasheet package drawing, pp. 9-10"
        assert finding["status"] == "pass"
        # details carries the same evidence in prose
        assert "Q1 pad 2 [STW70N60DM2]" in result.details
        assert "STW70N60DM2 datasheet package drawing, pp. 9-10" in result.details

    def test_rectangular_lead_passes_on_2_20_mm_hole(self, tmp_path):
        """2.20 mm hole at -0.08 mm tolerance keeps +0.508 mm clearance."""
        pcb = _create_pcb_with_lead_pads(tmp_path, {"Q1": [_tht_pad("1", 2.20)]})
        _write_lead_spec(tmp_path, _RECT_LEAD_YAML, _LEAD_FIT_TOLERANCE_YAML)

        result = _run_lead_fit(pcb)

        assert result.status == "OK"
        (finding,) = result.data["pads"]
        assert finding["status"] == "pass"
        assert finding["tolerance"]["minimum_hole_mm"] == pytest.approx(2.12)
        assert finding["tolerance"]["minimum_margin_mm"] == pytest.approx(0.508)
        assert finding["tolerance"]["tolerance_mm"] == pytest.approx(-0.08)
        assert finding["tolerance"]["source"] == "JLCPCB capabilities, through-hole tolerances"

    def test_rectangular_lead_fails_at_tolerance_on_1_65_mm_hole(self, tmp_path):
        """+0.038 mm nominal turns into -0.042 mm at minimum finish."""
        pcb = _create_pcb_with_lead_pads(tmp_path, {"Q1": [_tht_pad("1", 1.65)]})
        _write_lead_spec(tmp_path, _RECT_LEAD_YAML, _LEAD_FIT_TOLERANCE_YAML)

        result = _run_lead_fit(pcb)

        assert result.status == "FAIL"
        (finding,) = result.data["pads"]
        assert finding["nominal_status"] == "pass"
        assert finding["nominal_margin_mm"] == pytest.approx(0.038)
        assert finding["tolerance"]["status"] == "fail"
        assert finding["tolerance"]["minimum_margin_mm"] == pytest.approx(-0.042)
        assert finding["status"] == "fail"

    def test_round_lead_passes_with_tolerance_margin(self, tmp_path):
        """A 1.00 mm round lead in a 1.20 mm hole keeps +0.120 mm minimum."""
        pcb = _create_pcb_with_lead_pads(tmp_path, {"Q1": [_tht_pad("1", 1.20)]})
        _write_lead_spec(
            tmp_path,
            "  - ref: Q1\n"
            "    part: LEAD-R1\n"
            "    lead:\n"
            "      shape: round\n"
            "      diameter_mm: 1.00\n"
            '      source: "measured with calipers 2026-11-20"\n',
            _LEAD_FIT_TOLERANCE_YAML,
        )

        result = _run_lead_fit(pcb)

        assert result.status == "OK"
        (finding,) = result.data["pads"]
        assert finding["required_diameter_mm"] == pytest.approx(1.0)
        assert finding["nominal_margin_mm"] == pytest.approx(0.2)
        assert finding["tolerance"]["minimum_margin_mm"] == pytest.approx(0.120)
        assert finding["status"] == "pass"

    @pytest.mark.parametrize("slot", [(2.50, 1.65), (1.65, 2.50)])
    def test_oriented_rectangular_slot_minimum_finish(self, tmp_path, slot):
        pcb = _create_pcb_with_lead_pads(tmp_path, {"Q1": [_slot_pad("1", *slot)]})
        lead = _RECT_LEAD_YAML.replace(
            "      width_mm:", "      slot_angle_deg: 0\n      width_mm:"
        )
        order = _LEAD_FIT_TOLERANCE_YAML + (
            "    target_fab: jlcpcb\n"
            "    finished_slot_tolerance: {lower_mm: -0.13, source: plated-slot table}\n"
        )
        _write_lead_spec(tmp_path, lead, order)
        result = _run_lead_fit(pcb)
        (row,) = result.data["pads"]
        assert result.status == "OK"
        assert sorted(row["tolerance"]["minimum_size_mm"]) == [1.52, 2.37]
        assert row["tolerance"]["wall_clearance_mm"] == pytest.approx(0.275)
        assert "plated-slot table" in result.details

    @pytest.mark.parametrize(("angle", "status"), [(0, "pass"), (90, "fail"), (45, "fail")])
    def test_slot_corners_and_lead_orientation(self, tmp_path, angle, status):
        pcb = _create_pcb_with_lead_pads(tmp_path, {"Q1": [_slot_pad("1", 1.85, 1.15)]})
        lead = _RECT_LEAD_YAML.replace(
            "      width_mm:", f"      slot_angle_deg: {angle}\n      width_mm:"
        )
        _write_lead_spec(tmp_path, lead, _LEAD_FIT_TOLERANCE_YAML)
        result = _run_lead_fit(pcb)
        (row,) = result.data["pads"]
        assert row["nominal_status"] == status
        assert row["tolerance"]["status"] == "unassessed"
        assert result.status == ("WARN" if status == "pass" else "FAIL")

    def test_slot_corner_overhang_fails_despite_bounding_box_fit(self, tmp_path):
        """Issue #10957: a lead that fits the slot's bounding box but overhangs a rounded end.

        Half-extents 1.20 <= 1.25 and 0.80 <= 0.825 pass a bounding-box check, yet the
        corner sits 1.114 mm from the capsule centreline against a 0.825 mm radius.
        """
        pcb = _create_pcb_with_lead_pads(tmp_path, {"Q1": [_slot_pad("1", 2.50, 1.65)]})
        lead = (
            _RECT_LEAD_YAML.replace("      width_mm: 1.40", "      width_mm: 2.40")
            .replace("      thickness_mm: 0.80", "      thickness_mm: 1.60")
            .replace("      width_mm:", "      slot_angle_deg: 0\n      width_mm:")
        )
        _write_lead_spec(tmp_path, lead, _LEAD_FIT_TOLERANCE_YAML)
        result = _run_lead_fit(pcb)
        (row,) = result.data["pads"]
        assert row["nominal_status"] == "fail"
        assert row["nominal_wall_clearance_mm"] < 0
        assert row["nominal_wall_clearance_mm"] == pytest.approx(-0.289)
        assert result.status == "FAIL"

    def test_finished_slot_failure_binding_and_recovery(self, tmp_path):
        pcb = _create_pcb_with_lead_pads(
            tmp_path, {"Q1": [_slot_pad("1", 1.85, 1.15), _tht_pad("2", 2.20)]}
        )
        lead = _RECT_LEAD_YAML.replace(
            "      width_mm:", "      slot_angle_deg: 0\n      width_mm:"
        )
        for fab, lower, source, verdict in [
            ("jlcpcb", -0.30, "order", "fail"),
            ("pcbway", -0.30, "order", "unassessed"),
            ("jlcpcb", -0.30, "  ", "unassessed"),
        ]:
            order = (
                _LEAD_FIT_TOLERANCE_YAML
                + f'    target_fab: {fab}\n    finished_slot_tolerance: {{lower_mm: {lower}, source: "{source}"}}\n'
            )
            _write_lead_spec(tmp_path, lead, order)
            result = _run_lead_fit(pcb)
            slot, other = result.data["pads"]
            assert slot["nominal_status"] == other["nominal_status"] == "pass"
            assert slot["tolerance"]["status"] == verdict
            assert other["tolerance"]["status"] == ("unassessed" if fab == "pcbway" else "pass")

    def test_slot_hole_unassessed_with_both_axes(self, tmp_path):
        """A slot's long axis must not be mistaken for a round hole diameter."""
        pcb = _create_pcb_with_lead_pads(tmp_path, {"Q1": [_slot_pad("1", 1.00, 2.20)]})
        _write_lead_spec(tmp_path, _RECT_LEAD_YAML, _LEAD_FIT_TOLERANCE_YAML)

        result = _run_lead_fit(pcb)

        assert result.status == "WARN"
        (finding,) = result.data["pads"]
        assert finding["status"] == "unassessed"
        assert finding["hole"] == {
            "shape": "slot",
            "size_mm": [pytest.approx(1.0), pytest.approx(2.2)],
        }
        assert "slot" in finding["reason"]
        assert "1.000" in finding["reason"]
        assert "2.200" in finding["reason"]
        assert "slot hole 1.000 x 2.200 mm" in result.details

    def test_reference_range_and_pad_override(self, tmp_path):
        """A range entry covers multiple refs; one pad number can override."""
        pcb = _create_pcb_with_lead_pads(
            tmp_path,
            {
                "Q1": [_tht_pad("1", 2.20), _tht_pad("2", 1.20)],
                "Q2": [_tht_pad("1", 2.20)],
            },
        )
        _write_lead_spec(
            tmp_path,
            "  - ref: Q1-Q2\n"
            "    part: STW70N60DM2\n"
            "    lead:\n"
            "      shape: rectangular\n"
            "      width_mm: 1.40\n"
            "      thickness_mm: 0.80\n"
            '      source: "STW70N60DM2 datasheet package drawing, pp. 9-10"\n'
            "    pad_leads:\n"
            "      '2':\n"
            "        shape: round\n"
            "        diameter_mm: 1.00\n"
            '        source: "measured with calipers 2026-11-20"\n',
            _LEAD_FIT_TOLERANCE_YAML,
        )

        result = _run_lead_fit(pcb)

        assert result.status == "OK"
        by_pad = {(f["reference"], f["pad"]): f for f in result.data["pads"]}
        assert set(by_pad) == {("Q1", "1"), ("Q1", "2"), ("Q2", "1")}
        # The part-level rectangular lead applies to Q1 pad 1 and Q2 pad 1
        for key in (("Q1", "1"), ("Q2", "1")):
            f = by_pad[key]
            assert f["mpn"] == "STW70N60DM2"
            assert f["lead"]["shape"] == "rectangular"
            assert f["lead"]["source"] == "STW70N60DM2 datasheet package drawing, pp. 9-10"
            assert f["status"] == "pass"
            assert f["tolerance"]["minimum_margin_mm"] == pytest.approx(0.508)
        # The pad-number override applies to Q1 pad 2 only
        override = by_pad[("Q1", "2")]
        assert override["lead"]["shape"] == "round"
        assert override["lead"]["diameter_mm"] == pytest.approx(1.0)
        assert override["lead"]["source"] == "measured with calipers 2026-11-20"
        assert override["tolerance"]["minimum_margin_mm"] == pytest.approx(0.120)

    def test_missing_lead_data_does_not_hide_other_pad_failure(self, tmp_path):
        """One pad's missing data must not hide another pad's failure."""
        pcb = _create_pcb_with_lead_pads(
            tmp_path,
            {
                "Q1": [_tht_pad("1", 1.50)],
                "J1": [_tht_pad("1", 1.00)],
            },
        )
        _write_lead_spec(tmp_path, _RECT_LEAD_YAML, _LEAD_FIT_TOLERANCE_YAML)

        result = _run_lead_fit(pcb)

        assert result.status == "FAIL"
        by_ref = {f["reference"]: f for f in result.data["pads"]}
        assert by_ref["Q1"]["status"] == "fail"
        unassessed = by_ref["J1"]
        assert unassessed["status"] == "unassessed"
        assert unassessed["mpn"] is None
        assert "J1" in unassessed["reason"]
        assert "no bom_entries assignment" in unassessed["reason"]

    def test_entry_without_lead_reports_unassessed_with_mpn(self, tmp_path):
        """A declared part without lead dimensions is named in the reason."""
        pcb = _create_pcb_with_lead_pads(tmp_path, {"Q1": [_tht_pad("1", 1.50)]})
        _write_lead_spec(tmp_path, "  - ref: Q1\n    part: NOPART\n")

        result = _run_lead_fit(pcb)

        assert result.status == "WARN"
        (finding,) = result.data["pads"]
        assert finding["status"] == "unassessed"
        assert finding["mpn"] == "NOPART"
        assert "no verified lead dimensions declared for pad 1 of NOPART" in finding["reason"]

    def test_pad_override_missing_on_mixed_package(self, tmp_path):
        """A pad without an override on an override-only entry is unassessed."""
        pcb = _create_pcb_with_lead_pads(
            tmp_path, {"Q1": [_tht_pad("1", 1.20), _tht_pad("2", 1.50)]}
        )
        _write_lead_spec(
            tmp_path,
            "  - ref: Q1\n"
            "    part: MIXED\n"
            "    pad_leads:\n"
            "      '1':\n"
            "        shape: round\n"
            "        diameter_mm: 1.00\n"
            '        source: "measured"\n',
        )

        result = _run_lead_fit(pcb)

        by_pad = {f["pad"]: f for f in result.data["pads"]}
        assert by_pad["1"]["status"] == "pass"
        assert by_pad["2"]["status"] == "unassessed"
        assert "pad 2" in by_pad["2"]["reason"]

    def test_unknown_tolerance_reports_nominal_and_marks_tolerance_unassessed(self, tmp_path):
        """Valid lead data + unknown tolerance: nominal fit, tolerance unassessed."""
        pcb = _create_pcb_with_lead_pads(tmp_path, {"Q1": [_tht_pad("1", 2.20)]})
        _write_lead_spec(tmp_path, _RECT_LEAD_YAML)

        result = _run_lead_fit(pcb)

        assert result.status == "WARN"
        (finding,) = result.data["pads"]
        assert finding["status"] == "pass"
        assert finding["nominal_margin_mm"] == pytest.approx(0.588)
        assert finding["tolerance"]["status"] == "unassessed"
        assert "finished-hole tolerance" in finding["tolerance"]["reason"]
        assert "minimum_hole_mm" not in finding["tolerance"]
        assert result.data["summary"]["tolerance_unassessed"] == 1
        assert "tolerance unassessed" in result.details

    def test_non_plated_smd_and_via_pads_excluded(self, tmp_path):
        """np_thru_hole, SMD pads and vias never produce lead-fit findings."""
        pcb = _create_pcb_with_lead_pads(
            tmp_path,
            {"Q1": [_np_pad("1", 1.50), _smd_pad("2"), _tht_pad("3", 1.50)]},
        )
        content = pcb.read_text()
        content = content.replace(
            '(net 0 "")\n',
            '(net 0 "")\n  (via (at 25 25) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 0))\n',
        )
        pcb.write_text(content)
        _write_lead_spec(tmp_path, _RECT_LEAD_YAML, _LEAD_FIT_TOLERANCE_YAML)

        result = _run_lead_fit(pcb)

        findings = result.data["pads"]
        assert [f["pad"] for f in findings] == ["3"]
        assert result.status == "FAIL"  # pad 3 is the 1.50 mm failure

    def test_no_declarations_cannot_produce_fit_claim(self, tmp_path):
        """A board with no lead declarations reports unassessed, never a fit."""
        pcb = _create_pcb_with_lead_pads(tmp_path, {"Q1": [_tht_pad("1", 2.20)]})
        # A spec with BOM entries but no lead declarations anywhere.
        _write_lead_spec(tmp_path, "  - ref: Q1\n    part: STW70N60DM2\n")

        result = _run_lead_fit(pcb)

        assert result.status == "WARN"
        (finding,) = result.data["pads"]
        assert finding["status"] == "unassessed"
        assert result.message.startswith("Through-hole lead fit unverified")

    def test_no_spec_cannot_produce_fit_claim(self, tmp_path):
        """With no .kct at all, every plated pad is unassessed."""
        pcb = _create_pcb_with_lead_pads(tmp_path, {"Q1": [_tht_pad("1", 2.20)]})

        result = _run_lead_fit(pcb)

        assert result.status == "WARN"
        assert result.data["summary"]["unassessed"] == 1
        assert result.data["summary"]["failed"] == 0

    def test_no_through_hole_pads_ok(self, tmp_path):
        """An all-SMD board has nothing to assess."""
        pcb = _create_pcb_with_lead_pads(tmp_path, {"R1": [_smd_pad("1"), _smd_pad("2")]})

        result = _run_lead_fit(pcb)

        assert result.status == "OK"
        assert "not applicable" in result.message
        assert result.data["pads"] == []

    def test_run_all_serializes_findings(self, tmp_path):
        """The normal preflight entry point exposes per-pad evidence."""
        pcb = _create_pcb_with_lead_pads(tmp_path, {"Q1": [_tht_pad("1", 1.50)]})
        _write_lead_spec(tmp_path, _RECT_LEAD_YAML, _LEAD_FIT_TOLERANCE_YAML)

        checker = PreflightChecker(
            pcb_path=pcb,
            config=PreflightConfig(skip_drc=True, skip_erc=True),
        )
        results = checker.run_all()
        lead_result = _find_result(results, "assembly_lead_fit")
        assert lead_result is not None

        serialized = lead_result.to_dict()
        assert serialized["status"] == "FAIL"
        assert "pads" in serialized["data"]
        # The manifest serializes this dict as JSON.
        json.dumps(serialized)
        (finding,) = serialized["data"]["pads"]
        assert finding["mpn"] == "STW70N60DM2"
        assert finding["reference"] == "Q1"
        assert finding["pad"] == "1"
        assert finding["nominal_margin_mm"] == pytest.approx(-0.112)

    def test_strict_export_blocked_by_lead_fit_failure(self, tmp_path, monkeypatch):
        """A confirmed interference fails the export through strict preflight."""
        from kicad_tools.export import assembly
        from kicad_tools.export.manufacturing import ManufacturingConfig, ManufacturingPackage

        project_dir = tmp_path / "project"
        project_dir.mkdir()
        pcb = _create_pcb_with_lead_pads(project_dir, {"Q1": [_tht_pad("1", 1.50)]})
        _write_lead_spec(project_dir, _RECT_LEAD_YAML, _LEAD_FIT_TOLERANCE_YAML)
        (project_dir / "board.kicad_sch").write_text(
            '(kicad_sch (version 20231120) (generator "eeschema"))'
        )
        (project_dir / "board.kicad_pro").write_text("{}")

        def fake_export(self, output_dir=None):
            od = Path(output_dir) if output_dir else self.config.output_dir
            od.mkdir(parents=True, exist_ok=True)
            return assembly.AssemblyPackageResult(output_dir=od)

        monkeypatch.setattr(assembly.AssemblyPackage, "export", fake_export)

        config = ManufacturingConfig(
            include_report=False,
            strict_preflight=True,
            preflight=PreflightConfig(skip_drc=True, skip_erc=True),
        )
        pkg = ManufacturingPackage(
            pcb_path=pcb,
            manufacturer="jlcpcb",
            config=config,
        )
        result = pkg.export(tmp_path / "output")

        assert not result.success
        assert any("assembly_lead_fit" in e for e in result.errors)
        lead = [pr for pr in result.preflight_results if pr.name == "assembly_lead_fit"]
        assert lead and lead[0].status == "FAIL"

    # -- Issue #10473: wire and ferrule landings without a component MPN -----

    def test_wire_landing_assessed_without_bom_assignment(self, tmp_path):
        """Three wires on J1 and two on the remote resistor R5, plus a populated control."""
        pcb = _wire_board(tmp_path)
        _write_lead_spec(tmp_path, _CONTROL_YAML, _LEAD_FIT_TOLERANCE_YAML, wires=_LANDING_YAML)

        result = _run_lead_fit(pcb)

        assert result.status == "OK"
        by_pad = _by_pad(result)
        assert set(by_pad) == {
            ("J1", "1"),
            ("J1", "2"),
            ("J1", "3"),
            ("R5", "1"),
            ("R5", "2"),
            ("Q1", "1"),
        }
        for key in (("J1", "1"), ("J1", "2"), ("J1", "3"), ("R5", "1"), ("R5", "2")):
            f = by_pad[key]
            assert f["status"] == "pass"
            assert f["mpn"] is None
            assert f["lead"] is None
            assert f["wire"] == {"diameter_mm": pytest.approx(2.4), "source": _WIRE_SOURCE}
            assert f["required_diameter_mm"] == pytest.approx(2.4)
            assert f["nominal_status"] == "pass"
            assert f["nominal_margin_mm"] == pytest.approx(0.6)
            assert f["tolerance"]["status"] == "pass"
            assert f["tolerance"]["minimum_hole_mm"] == pytest.approx(2.92)
            assert f["tolerance"]["minimum_margin_mm"] == pytest.approx(0.52)
        control = by_pad[("Q1", "1")]
        assert control["status"] == "pass"
        assert control["mpn"] == "CONTROL"
        assert control["wire"] is None
        assert control["lead"]["shape"] == "round"
        assert control["lead"]["diameter_mm"] == pytest.approx(1.0)
        assert (
            "J1 pad 2: hole 3.000 mm round vs wire termination dia 2.400 mm "
            "(needs 2.400 mm dia) per '" + _WIRE_SOURCE + "'"
        ) in result.details
        assert "R5 pad 1: hole 3.000 mm round vs wire termination" in result.details
        assert (
            "Q1 pad 1 [CONTROL]: hole 2.200 mm round vs round lead dia 1.000 mm" in result.details
        )

    def test_ferrule_interference_fails_only_its_pad(self, tmp_path):
        """Changing J1 pad 2 to a 3.10 mm ferrule fails that pad alone."""
        pcb = _wire_board(tmp_path)
        _write_lead_spec(
            tmp_path,
            _CONTROL_YAML,
            _LEAD_FIT_TOLERANCE_YAML,
            wires=_FERRULE_LANDING_YAML,
        )

        result = _run_lead_fit(pcb)

        assert result.status == "FAIL"
        assert result.message == "Through-hole lead fit fails on 1 pad(s): J1 pad 2"
        assert result.data["summary"]["failed"] == 1
        by_pad = _by_pad(result)
        ferrule = by_pad[("J1", "2")]
        assert ferrule["status"] == "fail"
        assert ferrule["mpn"] is None
        assert ferrule["lead"] is None
        assert ferrule["wire"] == {
            "diameter_mm": pytest.approx(3.1),
            "source": _FERRULE_SOURCE,
        }
        assert ferrule["required_diameter_mm"] == pytest.approx(3.1)
        assert ferrule["nominal_status"] == "fail"
        assert ferrule["nominal_margin_mm"] == pytest.approx(-0.1)
        assert ferrule["tolerance"]["status"] == "fail"
        assert ferrule["tolerance"]["minimum_hole_mm"] == pytest.approx(2.92)
        assert ferrule["tolerance"]["minimum_margin_mm"] == pytest.approx(-0.18)
        for key in (("J1", "1"), ("J1", "3"), ("R5", "1"), ("R5", "2"), ("Q1", "1")):
            assert by_pad[key]["status"] == "pass"
        assert (
            "J1 pad 2: hole 3.000 mm round vs wire termination dia 3.100 mm "
            "(needs 3.100 mm dia) per '" + _FERRULE_SOURCE + "'; "
            "nominal margin -0.100 mm (fail); tolerance -0.080 mm per "
            "'JLCPCB capabilities, through-hole tolerances' -> min hole 2.920 mm, "
            "min margin -0.180 mm (fail)"
        ) in result.details

    def test_strict_export_reports_failing_wire_pad_and_blocks(self, tmp_path, monkeypatch):
        """A ferrule interference fails the export through strict preflight."""
        from kicad_tools.export import assembly
        from kicad_tools.export.manufacturing import ManufacturingConfig, ManufacturingPackage

        project_dir = tmp_path / "project"
        project_dir.mkdir()
        pcb = _wire_board(project_dir)
        _write_lead_spec(
            project_dir,
            _CONTROL_YAML,
            _LEAD_FIT_TOLERANCE_YAML,
            wires=_FERRULE_LANDING_YAML,
        )
        (project_dir / "board.kicad_sch").write_text(
            '(kicad_sch (version 20231120) (generator "eeschema"))'
        )
        (project_dir / "board.kicad_pro").write_text("{}")

        def fake_export(self, output_dir=None):
            od = Path(output_dir) if output_dir else self.config.output_dir
            od.mkdir(parents=True, exist_ok=True)
            return assembly.AssemblyPackageResult(output_dir=od)

        monkeypatch.setattr(assembly.AssemblyPackage, "export", fake_export)

        config = ManufacturingConfig(
            include_report=False,
            strict_preflight=True,
            preflight=PreflightConfig(skip_drc=True, skip_erc=True),
        )
        pkg = ManufacturingPackage(
            pcb_path=pcb,
            manufacturer="jlcpcb",
            config=config,
        )
        result = pkg.export(tmp_path / "output")

        assert not result.success
        failure = "\n".join(e for e in result.errors if "assembly_lead_fit" in e)
        assert "Through-hole lead fit fails on 1 pad(s): J1 pad 2" in failure
        assert "J1 pad 2: hole 3.000 mm round vs wire termination dia 3.100 mm" in failure
        lead = [pr for pr in result.preflight_results if pr.name == "assembly_lead_fit"]
        assert lead and lead[0].status == "FAIL"

    @pytest.mark.parametrize(
        ("declaration", "missing"),
        [
            ("  - ref: J1\n    pad: 3\n", "without a prepared diameter"),
            ("  - ref: J1\n    pad: 3\n    diameter_mm: 2.40\n", "source"),
        ],
    )
    def test_wire_without_diameter_or_source_stays_unassessed(self, tmp_path, declaration, missing):
        """An unverified wire on one pad never hides a confirmed failure on another."""
        pcb = _wire_board(tmp_path)
        _write_lead_spec(
            tmp_path,
            _CONTROL_YAML,
            _LEAD_FIT_TOLERANCE_YAML,
            wires=(
                _wire_yaml(1)
                + _wire_yaml(2, "3.10", _FERRULE_SOURCE)
                + declaration
                + _wire_yaml(1, ref="R5")
                + _wire_yaml(2, ref="R5")
            ),
        )

        result = _run_lead_fit(pcb)

        assert result.status == "FAIL"
        by_pad = _by_pad(result)
        unverified = by_pad[("J1", "3")]
        assert unverified["status"] == "unassessed"
        assert missing in unverified["reason"]
        assert "J1 pad 3: unassessed:" in result.details
        assert by_pad[("J1", "2")]["status"] == "fail"
        assert by_pad[("R5", "1")]["status"] == "pass"

    @pytest.mark.parametrize("diameter", ["0", "-1", "thick"])
    def test_invalid_wire_dimension_is_local(self, tmp_path, diameter):
        """A bad dimension drops out its own pad only; nothing else is discarded."""
        from kicad_tools.export.assembly import AssemblyConfig, AssemblyPackage

        pcb = _wire_board(tmp_path)
        _write_lead_spec(
            tmp_path,
            _CONTROL_YAML,
            _LEAD_FIT_TOLERANCE_YAML,
            wires=(
                _wire_yaml(1)
                + _wire_yaml(2, "3.10", _FERRULE_SOURCE)
                + _wire_yaml(3, diameter)
                + _wire_yaml(1, ref="R5")
                + _wire_yaml(2, ref="R5")
            ),
        )

        result = _run_lead_fit(pcb)

        assert result.status == "FAIL"
        by_pad = _by_pad(result)
        bad = by_pad[("J1", "3")]
        assert bad["status"] == "unassessed"
        assert "invalid diameter_mm" in bad["reason"]
        assert bad["wire"] == {"diameter_mm": None, "source": None}
        # Sibling wires and the component's own profile are still assessed.
        assert by_pad[("J1", "1")]["status"] == "pass"
        assert by_pad[("J1", "2")]["status"] == "fail"
        assert by_pad[("R5", "1")]["status"] == "pass"
        control = by_pad[("Q1", "1")]
        assert control["mpn"] == "CONTROL"
        assert control["lead"]["diameter_mm"] == pytest.approx(1.0)

        package = AssemblyPackage(
            pcb_path=pcb,
            schematic_path=None,
            config=AssemblyConfig(
                bom_source="pcb",
                auto_lcsc=False,
                merge_lcsc=False,
                include_gerbers=False,
            ),
        )
        exported = package.export(tmp_path / "assembly")
        with exported.bom_path.open(newline="", encoding="utf-8-sig") as bom:
            assignments = {row["Designator"]: row["LCSC Part #"] for row in csv.DictReader(bom)}
        assert assignments["Q1"] == "C12345"

    @pytest.mark.parametrize(
        ("landing", "status"),
        [(_LANDING_YAML, "WARN"), (_FERRULE_LANDING_YAML, "FAIL")],
    )
    def test_unattached_wire_declaration_keeps_other_evidence(self, tmp_path, landing, status):
        """A declaration with no ref/pad is reported and never hides the rest."""
        pcb = _wire_board(tmp_path)
        _write_lead_spec(
            tmp_path,
            _CONTROL_YAML,
            _LEAD_FIT_TOLERANCE_YAML,
            wires="  - diameter_mm: 2.40\n    source: ref and pad forgotten\n" + landing,
        )

        result = _run_lead_fit(pcb)

        assert result.status == status
        by_pad = _by_pad(result)
        failed = {key for key, f in by_pad.items() if f["status"] == "fail"}
        assert failed == (set() if status == "WARN" else {("J1", "2")})
        assert by_pad[("Q1", "1")]["mpn"] == "CONTROL"
        (note,) = result.data["wire_terminations_not_applied"]
        assert note.startswith("wire_terminations[0]: ") and "Field required" in note
        assert f"Wire termination declaration not applied: {note}" in result.details
        if status == "WARN":
            assert "1 wire termination declaration(s) not applied" in result.message

    @pytest.mark.parametrize(
        ("wires", "note", "status"),
        [
            (
                "  ref: J1\n  pad: 2\n  diameter_mm: 3.10\n  source: drawing\n",
                "wire_terminations: ",
                "WARN",
            ),
            ("  - drawing\n", "wire_terminations[0]: ", "FAIL"),
        ],
    )
    def test_malformed_wire_list_keeps_component_evidence(self, tmp_path, wires, note, status):
        """A wire_terminations list of the wrong shape never fails the whole spec."""
        pcb = _wire_board(tmp_path)
        landing = "" if status == "WARN" else _FERRULE_LANDING_YAML
        _write_lead_spec(tmp_path, _CONTROL_YAML, _LEAD_FIT_TOLERANCE_YAML, wires=wires + landing)

        result = _run_lead_fit(pcb)

        assert result.status == status
        (reported,) = result.data["wire_terminations_not_applied"]
        assert reported.startswith(note)
        assert (
            "Q1 pad 1 [CONTROL]: hole 2.200 mm round vs round lead dia 1.000 mm" in result.details
        )
        if landing:
            assert _by_pad(result)[("J1", "2")]["status"] == "fail"

    @pytest.mark.parametrize(
        ("invalid_j1_pad3", "expected_error"),
        [
            (_wire_yaml(3, "-1"), "invalid diameter_mm"),
            ("  - ref: J1\n    pad: 3\n    diameter_mm: 2.40\n", "invalid source"),
        ],
    )
    def test_dropped_wire_row_before_invalid_row_keeps_error_indices_aligned(
        self, tmp_path, invalid_j1_pad3, expected_error
    ):
        """Dropping an unattached row must renumber wire errors so later valid rows still fail."""
        pcb = _wire_board(tmp_path)
        _write_lead_spec(
            tmp_path,
            _CONTROL_YAML,
            _LEAD_FIT_TOLERANCE_YAML,
            wires=(
                "  - diameter_mm: 2.40\n    source: forgot ref and pad\n"  # row 0 -> dropped
                + invalid_j1_pad3  # row 1 -> errors.wires
                + _wire_yaml(2, "3.10", _FERRULE_SOURCE)  # row 2 -> valid, must FAIL
                + "  - ref: J1\n    diameter_mm: 2.40\n    source: forgot pad\n"  # row 3 -> dropped
                + _wire_yaml(2, "0", ref="R5")  # row 4 -> errors.wires
                + _wire_yaml(1, ref="R5")  # row 5 -> valid, must PASS
            ),
        )

        result = _run_lead_fit(pcb)

        assert result.status == "FAIL"
        assert "J1 pad 2" in result.message
        by_pad = _by_pad(result)
        ferrule = by_pad[("J1", "2")]
        assert ferrule["status"] == "fail"
        assert ferrule["wire"] == {
            "diameter_mm": pytest.approx(3.1),
            "source": _FERRULE_SOURCE,
        }
        assert ferrule["nominal_margin_mm"] == pytest.approx(-0.1)
        assert ferrule["tolerance"]["minimum_margin_mm"] == pytest.approx(-0.18)

        bad_j1 = by_pad[("J1", "3")]
        assert bad_j1["status"] == "unassessed"
        assert expected_error in bad_j1["reason"]

        bad_r5 = by_pad[("R5", "2")]
        assert bad_r5["status"] == "unassessed"
        assert "invalid diameter_mm" in bad_r5["reason"]

        assert by_pad[("R5", "1")]["status"] == "pass"

        not_applied = result.data["wire_terminations_not_applied"]
        assert len(not_applied) == 2
        assert not_applied[0].startswith("wire_terminations[0]: ")
        assert not_applied[1].startswith("wire_terminations[3]: ")

    def test_unmatched_wire_declaration_reported_as_not_applied(self, tmp_path):
        """A wire declaration targeting a nonexistent or non-plated pad is reported."""
        pcb = _create_pcb_with_lead_pads(
            tmp_path,
            {"J1": [_tht_pad("1", _WIRE_HOLE_MM), _tht_pad("2", _WIRE_HOLE_MM)]},
        )
        # Only a typo'd reference declared: both real pads stay unassessed, and the typo is listed.
        _write_lead_spec(
            tmp_path,
            "",
            _LEAD_FIT_TOLERANCE_YAML,
            wires=_wire_yaml(2, "3.10", _FERRULE_SOURCE, ref="J11"),
        )
        result = _run_lead_fit(pcb)
        assert result.status == "WARN"
        assert result.data["wire_terminations_not_applied"] == [
            "J11 pad 2: no matching plated through-hole pad on PCB"
        ]
        assert "1 wire termination declaration(s) not applied" in result.message
        assert (
            "Wire termination declaration not applied: "
            "J11 pad 2: no matching plated through-hole pad on PCB"
        ) in result.details

        # All real pads pass, plus an extra typo'd declaration -> WARN (not OK).
        _write_lead_spec(
            tmp_path,
            "",
            _LEAD_FIT_TOLERANCE_YAML,
            wires=(_wire_yaml(1) + _wire_yaml(2) + _wire_yaml(9, "2.40", _WIRE_SOURCE, ref="J1")),
        )
        result = _run_lead_fit(pcb)
        assert result.status == "WARN"
        assert result.data["wire_terminations_not_applied"] == [
            "J1 pad 9: no matching plated through-hole pad on PCB"
        ]

        # A real failure still fails while also reporting the unmatched declaration.
        _write_lead_spec(
            tmp_path,
            "",
            _LEAD_FIT_TOLERANCE_YAML,
            wires=(
                _wire_yaml(1)
                + _wire_yaml(2, "3.10", _FERRULE_SOURCE)
                + _wire_yaml(2, "2.40", _WIRE_SOURCE, ref="J11")
            ),
        )
        result = _run_lead_fit(pcb)
        assert result.status == "FAIL"
        assert result.data["wire_terminations_not_applied"] == [
            "J11 pad 2: no matching plated through-hole pad on PCB"
        ]

    def test_unmatched_wire_declaration_on_smd_only_board_warns(self, tmp_path):
        """An all-SMD board with a wire declaration warns instead of silently reporting OK."""
        pcb = _create_pcb_with_lead_pads(tmp_path, {"R1": [_smd_pad("1"), _smd_pad("2")]})
        _write_lead_spec(
            tmp_path,
            "",
            _LEAD_FIT_TOLERANCE_YAML,
            wires=_wire_yaml(1, "2.40", _WIRE_SOURCE, ref="J1"),
        )
        result = _run_lead_fit(pcb)
        assert result.status == "WARN"
        assert result.data["pads"] == []
        assert result.data["wire_terminations_not_applied"] == [
            "J1 pad 1: no matching plated through-hole pad on PCB"
        ]
        assert "1 wire termination declaration(s) not applied" in result.message

    def test_wire_pad_without_tolerance_reports_nominal_only(self, tmp_path):
        """An unknown hole tolerance leaves a wire pad a nominal result only."""
        pcb = _wire_board(tmp_path)
        _write_lead_spec(tmp_path, _CONTROL_YAML, wires=_LANDING_YAML)

        result = _run_lead_fit(pcb)

        assert result.status == "WARN"
        by_pad = _by_pad(result)
        for key in (("J1", "1"), ("J1", "2"), ("J1", "3"), ("R5", "1"), ("R5", "2")):
            f = by_pad[key]
            assert f["status"] == "pass"
            assert f["nominal_margin_mm"] == pytest.approx(0.6)
            assert f["tolerance"]["status"] == "unassessed"
            assert "minimum_margin_mm" not in f["tolerance"]
        assert result.data["summary"]["tolerance_unassessed"] == 6

    def test_wire_pad_keeps_slot_and_plating_rules(self, tmp_path):
        """A round wire fits the nominal slot, whose finish needs its own tolerance."""
        pcb = _create_pcb_with_lead_pads(
            tmp_path,
            {"J1": [_slot_pad("1", 3.00, 4.00), _np_pad("2", 3.00), _tht_pad("3", 3.00)]},
        )
        _write_lead_spec(
            tmp_path,
            "",
            _LEAD_FIT_TOLERANCE_YAML,
            wires="".join(_wire_yaml(n) for n in (1, 2, 3)),
        )

        result = _run_lead_fit(pcb)

        assert result.status == "WARN"
        slot, wired = result.data["pads"]
        assert (slot["pad"], wired["pad"]) == ("1", "3")
        assert slot["nominal_status"] == "pass"
        assert slot["nominal_wall_clearance_mm"] == 0.3
        assert slot["tolerance"]["status"] == "unassessed"
        assert slot["wire"]["diameter_mm"] == pytest.approx(2.4)
        assert wired["status"] == "pass"

    def test_declared_wire_replaces_component_lead_on_that_pad(self, tmp_path):
        """A declared pad is assessed by its wire; sibling pads keep the part lead."""
        pcb = _wire_board(tmp_path)
        _write_lead_spec(
            tmp_path,
            "  - ref: J1\n"
            "    part: LANDING\n"
            "    lead: {shape: round, diameter_mm: 1.0, source: drawing}\n" + _CONTROL_YAML,
            _LEAD_FIT_TOLERANCE_YAML,
            wires=_wire_yaml(2, "3.10", _FERRULE_SOURCE),
        )

        result = _run_lead_fit(pcb)

        assert result.status == "FAIL"
        by_pad = _by_pad(result)
        wire = by_pad[("J1", "2")]
        assert wire["status"] == "fail"
        assert wire["mpn"] is None
        assert wire["lead"] is None
        assert wire["wire"]["diameter_mm"] == pytest.approx(3.1)
        for pad in ("1", "3"):
            lead = by_pad[("J1", pad)]
            assert lead["status"] == "pass"
            assert lead["mpn"] == "LANDING"
            assert lead["wire"] is None
            assert lead["lead"]["diameter_mm"] == pytest.approx(1.0)

    def test_duplicate_wire_declarations_are_unassessed(self, tmp_path):
        """Two declarations for one pad contradict; neither is silently chosen."""
        pcb = _wire_board(tmp_path)
        _write_lead_spec(
            tmp_path,
            "",
            _LEAD_FIT_TOLERANCE_YAML,
            wires=_wire_yaml(2) + _wire_yaml(2, "3.10", _FERRULE_SOURCE),
        )

        result = _run_lead_fit(pcb)

        assert result.status == "WARN"
        by_pad = _by_pad(result)
        assert "2 wire terminations declared for J1 pad 2" in by_pad[("J1", "2")]["reason"]
        assert by_pad[("J1", "1")]["status"] == "unassessed"

    def test_wire_declarations_preserve_bom_and_placement_records(self, tmp_path):
        """Declarations add no fictitious component; Q1 keeps its own assignment."""
        from kicad_tools.export.assembly import AssemblyConfig, AssemblyPackage

        pcb = _wire_board(tmp_path)
        records = []
        for variant, wires in (("plain", ""), ("wired", _LANDING_YAML)):
            directory = tmp_path / variant
            directory.mkdir()
            spec = _write_lead_spec(directory, _CONTROL_YAML, _LEAD_FIT_TOLERANCE_YAML, wires=wires)
            package = AssemblyPackage(
                pcb_path=pcb,
                schematic_path=None,
                config=AssemblyConfig(
                    bom_source="pcb",
                    auto_lcsc=False,
                    merge_lcsc=False,
                    include_gerbers=False,
                    spec_path=spec,
                ),
            )
            exported = package.export(directory / "out")
            assert exported.success
            with exported.bom_path.open(newline="", encoding="utf-8-sig") as bom:
                bom_rows = list(csv.DictReader(bom))
            with exported.pnp_path.open(newline="", encoding="utf-8-sig") as cpl:
                cpl_rows = list(csv.DictReader(cpl))
            records.append((bom_rows, cpl_rows))
        plain, wired = records

        assert wired == plain
        bom, cpl = wired
        assert [row for row in bom if "J1" in row["Designator"]] == [
            {
                "Comment": "PART",
                "Designator": "J1,R5",
                "Footprint": "Package_TO_SOT_THT:TO-247-3_Vertical",
                "LCSC Part #": "",
            }
        ]
        control = [row for row in bom if row["Designator"] == "Q1"]
        assert [row["LCSC Part #"] for row in control] == ["C12345"]
        assert sorted(row["Designator"] for row in cpl) == ["J1", "Q1", "R5"]

    # -- Issue #10812: bare plated probe points with no inserted lead --------

    def test_no_lead_pad_reported_distinctly_and_excluded_from_unassessed(self, tmp_path):
        """A declared no-lead pad reports status='no_lead', stays out of unassessed, and keeps OK."""
        pcb = _create_pcb_with_lead_pads(
            tmp_path,
            {"Q1": [_tht_pad("1", 2.20)], "TP0": [_tht_pad("1", 1.00)]},
        )
        source = "assembly drawing note 4, bare plated probe point"
        _write_lead_spec(
            tmp_path,
            _CONTROL_YAML,
            _LEAD_FIT_TOLERANCE_YAML,
            no_lead=f"  - ref: TP0\n    pad: 1\n    source: {source}\n",
        )

        result = _run_lead_fit(pcb)

        assert result.status == "OK"
        assert "1 pad(s) declared no-lead" in result.message
        assert result.data["summary"]["pads"] == 2
        assert result.data["summary"]["failed"] == 0
        assert result.data["summary"]["unassessed"] == 0
        assert result.data["summary"]["no_lead"] == 1
        assert result.data["no_lead_pads_not_applied"] == []

        by_pad = _by_pad(result)
        tp0 = by_pad[("TP0", "1")]
        assert tp0["status"] == "no_lead"
        assert tp0["no_lead"] == {"source": source}
        assert tp0["lead"] is None
        assert tp0["wire"] is None
        assert tp0["mpn"] is None
        assert source in tp0["reason"]
        assert f"TP0 pad 1: no inserted lead declared: {source}" in result.details

        q1 = by_pad[("Q1", "1")]
        assert q1["status"] == "pass"
        assert q1["no_lead"] is None

        # A board with only declared no-lead pads and no hole tolerance stays OK.
        only_probe_dir = tmp_path / "only_probe"
        only_probe_dir.mkdir()
        only_pcb = _create_pcb_with_lead_pads(only_probe_dir, {"TP0": [_tht_pad("1", 1.00)]})
        _write_lead_spec(
            only_probe_dir,
            no_lead=f"  - ref: TP0\n    pad: 1\n    source: {source}\n",
        )
        only_result = _run_lead_fit(only_pcb)
        assert only_result.status == "OK"
        assert only_result.data["summary"]["no_lead"] == 1
        assert only_result.data["summary"]["unassessed"] == 0
        assert only_result.data["summary"]["tolerance_unassessed"] == 0
        assert "1 plated through-hole pad(s) declared no-lead" in only_result.message

    def test_no_lead_range_expansion_and_no_prefix_or_wildcard(self, tmp_path):
        """Explicit ranges expand; prefixes, wildcards and reversed ranges match only literally."""
        pcb = _create_pcb_with_lead_pads(
            tmp_path,
            {f"TP{i}": [_tht_pad("1", 1.00)] for i in range(4)},
        )
        source = "test plan section 3"
        _write_lead_spec(
            tmp_path,
            "",
            _LEAD_FIT_TOLERANCE_YAML,
            no_lead=f"  - ref: TP0-TP2\n    pad: 1\n    source: {source}\n",
        )

        result = _run_lead_fit(pcb)

        assert result.status == "WARN"
        assert result.data["summary"]["no_lead"] == 3
        assert result.data["summary"]["unassessed"] == 1
        assert result.data["no_lead_pads_not_applied"] == []
        by_pad = _by_pad(result)
        for i in range(3):
            assert by_pad[(f"TP{i}", "1")]["status"] == "no_lead"
        assert by_pad[("TP3", "1")]["status"] == "unassessed"

        # Prefix, wildcard, and inverted range must never match TP0..TP3.
        for bad_ref in ("TP", "TP*", "TP3-TP0"):
            _write_lead_spec(
                tmp_path,
                "",
                _LEAD_FIT_TOLERANCE_YAML,
                no_lead=f"  - ref: '{bad_ref}'\n    pad: 1\n    source: {source}\n",
            )
            bad_result = _run_lead_fit(pcb)
            assert bad_result.status == "WARN"
            assert bad_result.data["summary"]["no_lead"] == 0
            assert bad_result.data["summary"]["unassessed"] == 4
            assert bad_result.data["no_lead_pads_not_applied"] == [
                f"{bad_ref} pad 1: no matching plated through-hole pad on PCB"
            ]

    def test_no_lead_does_not_expand_a_comma_separated_bom_selector(self, tmp_path):
        selector = "TP01-TP02,TP01"
        pcb = _create_pcb_with_lead_pads(
            tmp_path,
            {ref: [_tht_pad("1", 1.00)] for ref in ("TP1", "TP2", "TP01", "TP02")},
        )
        _write_lead_spec(
            tmp_path,
            "",
            _LEAD_FIT_TOLERANCE_YAML,
            no_lead=f"  - ref: '{selector}'\n    pad: 1\n    source: published test plan\n",
        )
        result = _run_lead_fit(pcb)
        assert result.data["summary"]["no_lead"] == 0
        assert result.data["summary"]["unassessed"] == 4
        assert result.data["no_lead_pads_not_applied"] == [
            f"{selector} pad 1: no matching plated through-hole pad on PCB"
        ]

    def test_no_lead_range_preserves_literal_zero_padded_spelling(self, tmp_path):
        """TP01-TP02 covers TP01/TP02 only; a board with TP1/TP2 reports the declaration missing."""
        source = "test plan section 3"
        spec_kwargs = {
            "no_lead": f"  - ref: TP01-TP02\n    pad: 1\n    source: {source}\n",
        }

        padded = tmp_path / "padded"
        padded.mkdir()
        pcb = _create_pcb_with_lead_pads(
            padded, {"TP01": [_tht_pad("1", 1.00)], "TP02": [_tht_pad("1", 1.00)]}
        )
        _write_lead_spec(padded, "", _LEAD_FIT_TOLERANCE_YAML, **spec_kwargs)
        result = _run_lead_fit(pcb)
        assert result.status == "OK"
        assert result.data["summary"]["no_lead"] == 2
        assert result.data["no_lead_pads_not_applied"] == []

        bare = tmp_path / "bare"
        bare.mkdir()
        pcb = _create_pcb_with_lead_pads(
            bare, {"TP1": [_tht_pad("1", 1.00)], "TP2": [_tht_pad("1", 1.00)]}
        )
        _write_lead_spec(bare, "", _LEAD_FIT_TOLERANCE_YAML, **spec_kwargs)
        result = _run_lead_fit(pcb)
        assert result.status == "WARN"
        assert result.data["summary"]["no_lead"] == 0
        assert result.data["summary"]["unassessed"] == 2
        assert result.data["no_lead_pads_not_applied"] == [
            "TP01 pad 1: no matching plated through-hole pad on PCB",
            "TP02 pad 1: no matching plated through-hole pad on PCB",
        ]

    def test_undeclared_test_point_and_populated_test_loop_remain_unassessed(self, tmp_path):
        """TP prefix, missing MPN, or populated test loop without lead data stay unassessed."""
        pcb = _create_pcb_with_lead_pads(
            tmp_path,
            {"TP0": [_tht_pad("1", 1.00)], "TP1": [_tht_pad("1", 1.00)]},
        )
        _write_lead_spec(
            tmp_path,
            "  - ref: TP1\n    part: KEYSTONE-5000\n",
            _LEAD_FIT_TOLERANCE_YAML,
        )

        result = _run_lead_fit(pcb)

        assert result.status == "WARN"
        assert result.data["summary"]["no_lead"] == 0
        assert result.data["summary"]["unassessed"] == 2
        by_pad = _by_pad(result)
        assert by_pad[("TP0", "1")]["status"] == "unassessed"
        assert by_pad[("TP1", "1")]["status"] == "unassessed"
        assert by_pad[("TP1", "1")]["mpn"] == "KEYSTONE-5000"

    def test_no_lead_stale_reference_and_non_plated_or_smd_warns(self, tmp_path):
        """Declarations naming absent, NPTH, or SMD pads appear in no_lead_pads_not_applied."""
        pcb = _create_pcb_with_lead_pads(
            tmp_path,
            {
                "TP0": [_tht_pad("1", 1.00)],
                "H1": [_np_pad("1", 3.20)],
                "R1": [_smd_pad("1"), _smd_pad("2")],
            },
        )
        source = "test plan"
        _write_lead_spec(
            tmp_path,
            "",
            _LEAD_FIT_TOLERANCE_YAML,
            no_lead=(
                f"  - ref: TP0\n    pad: 1\n    source: {source}\n"
                f"  - ref: TP99\n    pad: 1\n    source: {source}\n"
                f"  - ref: TP0\n    pad: 2\n    source: {source}\n"
                f"  - ref: H1\n    pad: 1\n    source: {source}\n"
                f"  - ref: R1\n    pad: 1\n    source: {source}\n"
            ),
        )

        result = _run_lead_fit(pcb)

        assert result.status == "WARN"
        assert result.data["summary"]["no_lead"] == 1
        assert result.data["summary"]["unassessed"] == 0
        assert result.data["no_lead_pads_not_applied"] == [
            "TP99 pad 1: no matching plated through-hole pad on PCB",
            "TP0 pad 2: no matching plated through-hole pad on PCB",
            "H1 pad 1: no matching plated through-hole pad on PCB",
            "R1 pad 1: no matching plated through-hole pad on PCB",
        ]
        assert "4 no-lead pad declaration(s) not applied" in result.message
        assert (
            "No-lead pad declaration not applied: "
            "TP99 pad 1: no matching plated through-hole pad on PCB"
        ) in result.details

        # All-SMD board with a stale no_lead declaration warns instead of OK.
        smd_dir = tmp_path / "smd_only"
        smd_dir.mkdir()
        smd_pcb = _create_pcb_with_lead_pads(smd_dir, {"R1": [_smd_pad("1"), _smd_pad("2")]})
        _write_lead_spec(
            smd_dir,
            "",
            _LEAD_FIT_TOLERANCE_YAML,
            no_lead=f"  - ref: TP0\n    pad: 1\n    source: {source}\n",
        )
        smd_result = _run_lead_fit(smd_pcb)
        assert smd_result.status == "WARN"
        assert smd_result.data["pads"] == []
        assert smd_result.data["no_lead_pads_not_applied"] == [
            "TP0 pad 1: no matching plated through-hole pad on PCB"
        ]
        assert "1 no-lead pad declaration(s) not applied" in smd_result.message

    @pytest.mark.parametrize(
        ("wire_yaml", "expected_pad_status", "expected_result_status"),
        [
            ("  - ref: J1\n    pad: 1\n", "unassessed", "WARN"),
            (_wire_yaml(1, "2.40", _WIRE_SOURCE), "pass", "WARN"),
            (_wire_yaml(1, "3.10", _FERRULE_SOURCE), "fail", "FAIL"),
        ],
        ids=["wire-unassessed", "wire-pass", "wire-fail"],
    )
    def test_no_lead_conflicts_with_wire_termination(
        self, tmp_path, wire_yaml, expected_pad_status, expected_result_status
    ):
        """A no-lead declaration conflicting with wire_terminations keeps the wire assessment."""
        pcb = _create_pcb_with_lead_pads(tmp_path, {"J1": [_tht_pad("1", _WIRE_HOLE_MM)]})
        _write_lead_spec(
            tmp_path,
            "",
            _LEAD_FIT_TOLERANCE_YAML,
            wires=wire_yaml,
            no_lead="  - ref: J1\n    pad: 1\n    source: accidental probe declaration\n",
        )

        result = _run_lead_fit(pcb)

        assert result.status == expected_result_status
        assert result.data["summary"]["no_lead"] == 0
        (pad,) = result.data["pads"]
        assert pad["status"] == expected_pad_status
        assert pad["no_lead"] is None
        assert pad["wire"] is not None
        (conflict,) = result.data["no_lead_pads_not_applied"]
        assert "J1 pad 1" in conflict and "wire" in conflict.lower()
        assert f"No-lead pad declaration not applied: {conflict}" in result.details

    def test_no_lead_conflicts_with_component_lead_and_pad_leads(self, tmp_path):
        """Conflicts with bom_entries lead/pad_leads keep the lead assessment and warn."""
        pcb = _create_pcb_with_lead_pads(
            tmp_path,
            {
                "Q1": [_tht_pad("1", 2.20)],
                "J2": [_tht_pad("1", 2.20), _tht_pad("2", 2.20)],
            },
        )
        _write_lead_spec(
            tmp_path,
            _CONTROL_YAML
            + (
                "  - ref: J2\n"
                "    part: HDR-2\n"
                "    pad_leads:\n"
                "      '1': {shape: round, diameter_mm: 1.0, source: header datasheet}\n"
            ),
            _LEAD_FIT_TOLERANCE_YAML,
            no_lead=(
                "  - ref: Q1\n    pad: 1\n    source: wrong part-level conflict\n"
                "  - ref: J2\n    pad: 1\n    source: wrong pad_leads conflict\n"
                "  - ref: J2\n    pad: 2\n    source: pin 2 omitted on assembly drawing\n"
            ),
        )

        result = _run_lead_fit(pcb)

        assert result.status == "WARN"
        assert result.data["summary"]["no_lead"] == 1
        assert result.data["summary"]["unassessed"] == 0
        by_pad = _by_pad(result)
        assert by_pad[("Q1", "1")]["status"] == "pass"
        assert by_pad[("Q1", "1")]["no_lead"] is None
        assert by_pad[("J2", "1")]["status"] == "pass"
        assert by_pad[("J2", "1")]["no_lead"] is None
        assert by_pad[("J2", "2")]["status"] == "no_lead"
        assert by_pad[("J2", "2")]["no_lead"] == {"source": "pin 2 omitted on assembly drawing"}

        conflicts = result.data["no_lead_pads_not_applied"]
        assert len(conflicts) == 2
        assert any("Q1 pad 1" in c and "component lead" in c.lower() for c in conflicts)
        assert any("J2 pad 1" in c and "component lead" in c.lower() for c in conflicts)

    def test_no_lead_conflict_with_failing_component_lead_keeps_failure(self, tmp_path):
        """A no-lead declaration never hides a failing component lead interference."""
        pcb = _create_pcb_with_lead_pads(tmp_path, {"Q1": [_tht_pad("1", 1.50)]})
        _write_lead_spec(
            tmp_path,
            _RECT_LEAD_YAML,
            _LEAD_FIT_TOLERANCE_YAML,
            no_lead="  - ref: Q1\n    pad: 1\n    source: mistaken no-lead entry\n",
        )

        result = _run_lead_fit(pcb)

        assert result.status == "FAIL"
        assert result.data["summary"]["failed"] == 1
        assert result.data["summary"]["no_lead"] == 0
        (pad,) = result.data["pads"]
        assert pad["status"] == "fail"
        assert pad["no_lead"] is None
        (conflict,) = result.data["no_lead_pads_not_applied"]
        assert "Q1 pad 1" in conflict and "component lead" in conflict.lower()

    def test_duplicate_no_lead_declarations_are_not_applied(self, tmp_path):
        """Overlapping no-lead declarations for the same pad warn instead of silently choosing."""
        pcb = _create_pcb_with_lead_pads(tmp_path, {"TP0": [_tht_pad("1", 1.00)]})
        _write_lead_spec(
            tmp_path,
            "",
            _LEAD_FIT_TOLERANCE_YAML,
            no_lead=(
                "  - ref: TP0-TP1\n    pad: 1\n    source: note A\n"
                "  - ref: TP0\n    pad: 1\n    source: note B\n"
            ),
        )

        result = _run_lead_fit(pcb)

        assert result.status == "WARN"
        assert result.data["summary"]["no_lead"] == 0
        assert result.data["summary"]["unassessed"] == 1
        (pad,) = result.data["pads"]
        assert pad["status"] == "unassessed"
        assert any(
            "TP0 pad 1" in note and "2 no-lead" in note
            for note in result.data["no_lead_pads_not_applied"]
        )
        assert any(
            "TP1 pad 1: no matching plated through-hole pad on PCB" in note
            for note in result.data["no_lead_pads_not_applied"]
        )

    def test_no_lead_conflict_with_malformed_component_lead_stays_unassessed(self, tmp_path):
        """A no-lead declaration cannot excuse a pad whose declared component lead is invalid."""
        pcb = _create_pcb_with_lead_pads(tmp_path, {"Q1": [_tht_pad("1", 2.20)]})
        _write_lead_spec(
            tmp_path,
            "  - ref: Q1\n    part: CONTROL\n    lead: {shape: round, diameter_mm: -1, source: ds}\n",
            _LEAD_FIT_TOLERANCE_YAML,
            no_lead="  - ref: Q1\n    pad: 1\n    source: probe attempt\n",
        )

        result = _run_lead_fit(pcb)

        assert result.status == "WARN"
        assert result.data["summary"]["no_lead"] == 0
        assert result.data["summary"]["unassessed"] == 1
        (pad,) = result.data["pads"]
        assert pad["status"] == "unassessed"
        assert "invalid lead" in pad["reason"]
        (conflict,) = result.data["no_lead_pads_not_applied"]
        assert "Q1 pad 1" in conflict

    @pytest.mark.parametrize(
        ("bad_row", "expected_prefix"),
        [
            ("  - ref: TP0\n    pad: 1\n", "no_lead_pads[0]: "),
            ("  - ref: TP0\n    pad: 1\n    source: '   '\n", "no_lead_pads[0]: "),
            ("  - pad: 1\n    source: missing ref\n", "no_lead_pads[0]: "),
            ("  - just-a-string\n", "no_lead_pads[0]: "),
        ],
        ids=["missing-source", "blank-source", "missing-ref", "non-dict-row"],
    )
    def test_malformed_no_lead_row_dropped_without_disabling_siblings(
        self, tmp_path, bad_row, expected_prefix
    ):
        """Malformed no_lead_pads rows are dropped individually; valid siblings still apply."""
        pcb = _create_pcb_with_lead_pads(
            tmp_path,
            {"TP0": [_tht_pad("1", 1.00)], "TP1": [_tht_pad("1", 1.00)]},
        )
        _write_lead_spec(
            tmp_path,
            "",
            _LEAD_FIT_TOLERANCE_YAML,
            no_lead=bad_row + "  - ref: TP1\n    pad: 1\n    source: valid sibling note\n",
        )

        result = _run_lead_fit(pcb)

        assert result.status == "WARN"
        by_pad = _by_pad(result)
        assert by_pad[("TP0", "1")]["status"] == "unassessed"
        assert by_pad[("TP1", "1")]["status"] == "no_lead"
        assert result.data["summary"]["no_lead"] == 1
        assert result.data["summary"]["unassessed"] == 1
        (note,) = result.data["no_lead_pads_not_applied"]
        assert note.startswith(expected_prefix)
        assert f"No-lead pad declaration not applied: {note}" in result.details

    def test_malformed_no_lead_list_shape_keeps_component_evidence(self, tmp_path):
        """A non-list no_lead_pads value never fails the whole spec."""
        pcb = _create_pcb_with_lead_pads(
            tmp_path,
            {"Q1": [_tht_pad("1", 2.20)], "TP0": [_tht_pad("1", 1.00)]},
        )
        _write_lead_spec(
            tmp_path,
            _CONTROL_YAML,
            _LEAD_FIT_TOLERANCE_YAML,
            no_lead="  ref: TP0\n  pad: 1\n  source: wrong shape\n",
        )

        result = _run_lead_fit(pcb)

        assert result.status == "WARN"
        by_pad = _by_pad(result)
        assert by_pad[("Q1", "1")]["status"] == "pass"
        assert by_pad[("TP0", "1")]["status"] == "unassessed"
        (note,) = result.data["no_lead_pads_not_applied"]
        assert note.startswith("no_lead_pads: ")

    def test_no_lead_slot_hole_pad_declared(self, tmp_path):
        """A declared plated slot pad is reported as no_lead; an undeclared slot stays unassessed."""
        pcb = _create_pcb_with_lead_pads(
            tmp_path,
            {"TP0": [_slot_pad("1", 1.20, 2.40)], "TP1": [_slot_pad("1", 1.20, 2.40)]},
        )
        source = "slotted probe land, no hardware"
        _write_lead_spec(
            tmp_path,
            "",
            _LEAD_FIT_TOLERANCE_YAML,
            no_lead=f"  - ref: TP0\n    pad: 1\n    source: {source}\n",
        )

        result = _run_lead_fit(pcb)

        assert result.status == "WARN"
        assert result.data["summary"]["no_lead"] == 1
        assert result.data["summary"]["unassessed"] == 1
        by_pad = _by_pad(result)
        tp0 = by_pad[("TP0", "1")]
        assert tp0["status"] == "no_lead"
        assert tp0["hole"] == {"shape": "slot", "size_mm": [1.2, 2.4]}
        assert tp0["no_lead"] == {"source": source}
        assert by_pad[("TP1", "1")]["status"] == "unassessed"

    def test_no_lead_int_and_string_pad_numbers(self, tmp_path):
        """Both integer and alphanumeric string pad numbers match PCB pads."""
        pcb = _create_pcb_with_lead_pads(
            tmp_path,
            {"TP0": [_tht_pad("1", 1.00), _tht_pad("A1", 1.00)]},
        )
        _write_lead_spec(
            tmp_path,
            "",
            _LEAD_FIT_TOLERANCE_YAML,
            no_lead=(
                "  - ref: TP0\n    pad: 1\n    source: int pad\n"
                "  - ref: TP0\n    pad: 'A1'\n    source: string pad\n"
            ),
        )

        result = _run_lead_fit(pcb)

        assert result.status == "OK"
        assert result.data["summary"]["no_lead"] == 2
        assert result.data["summary"]["unassessed"] == 0
        by_pad = _by_pad(result)
        assert by_pad[("TP0", "1")]["status"] == "no_lead"
        assert by_pad[("TP0", "A1")]["status"] == "no_lead"

    def test_bank_fixture_41_probe_points_80_leads_2_wire_pads(self, tmp_path):
        """Fixture mirroring issue #10812: 80 assessed leads, 2 unassessed wires, 41 no-lead probes."""
        footprints: dict[str, list[str]] = {}
        for i in range(1, 41):
            footprints[f"BT{i}"] = [_tht_pad("1", 2.00), _tht_pad("2", 2.00)]
        footprints["J1"] = [_tht_pad("1", 3.00), _tht_pad("2", 3.00)]
        for i in range(41):
            footprints[f"TP{i}"] = [_tht_pad("1", 1.00)]
        pcb = _create_pcb_with_lead_pads(tmp_path, footprints)

        _write_lead_spec(
            tmp_path,
            entries=(
                "  - ref: BT1-BT40\n"
                "    part: CELL-TAB\n"
                "    lead: {shape: round, diameter_mm: 1.00, source: cell drawing p. 2}\n"
            ),
            manufacturing=_LEAD_FIT_TOLERANCE_YAML,
            wires="  - ref: J1\n    pad: 1\n  - ref: J1\n    pad: 2\n",
            no_lead=(
                "  - ref: TP0-TP40\n"
                "    pad: 1\n"
                "    source: bank assembly drawing note 7, bare plated probe points\n"
            ),
        )

        result = _run_lead_fit(pcb)

        assert result.status == "WARN"
        assert result.data["summary"]["pads"] == 123
        assert result.data["summary"]["failed"] == 0
        assert result.data["summary"]["unassessed"] == 2
        assert result.data["summary"]["no_lead"] == 41
        assert result.data["no_lead_pads_not_applied"] == []
        assert result.data["wire_terminations_not_applied"] == []
        assert "2 pad(s) unassessed" in result.message
        assert "41 pad(s) declared no-lead" in result.message

        by_pad = _by_pad(result)
        assert by_pad[("J1", "1")]["status"] == "unassessed"
        assert by_pad[("J1", "2")]["status"] == "unassessed"
        for i in range(41):
            assert by_pad[(f"TP{i}", "1")]["status"] == "no_lead"
        for i in range(1, 41):
            assert by_pad[(f"BT{i}", "1")]["status"] == "pass"
            assert by_pad[(f"BT{i}", "2")]["status"] == "pass"


# ---------------------------------------------------------------------------
# PreflightChecker -- assembly mounting-hole fit (issue #10476)
# ---------------------------------------------------------------------------

_MOUNTING_SOURCE = "Nichicon LGU drawing, p. 1"
_MOUNTING_ORDER_SOURCE = "JLCPCB capabilities, through-hole tolerances"
_MOUNTING_GUARANTEE_SOURCE = "JLCPCB order 48210 engineering confirmation"

# A conventional relay: lead-only, so it must never grow mounting findings.
_RELAY_ENTRY_YAML = (
    "  - ref: K1\n"
    "    part: RELAY-SPDT\n"
    "    lead: {shape: round, diameter_mm: 0.90, source: relay datasheet}\n"
)


def _snap_in_pads(drill: float = 2.00, second_y: float = 5.00) -> list[str]:
    """Pads 1 and 2 of a snap-in capacitor: 10.00 mm apart on a vertical line."""
    return [_tht_pad_at("1", drill, 0.0, -5.0), _tht_pad_at("2", drill, 0.0, second_y)]


def _create_mounting_pcb(
    directory: Path, c1: list[str] | None = None, c2: list[str] | None = None
) -> Path:
    """Snap-in capacitors C1 and C2 beside the four-pad lead-only relay K1."""
    return _create_pcb_with_lead_pads(
        directory,
        {
            "K1": [_tht_pad_at(str(n), 1.20, (n - 3) * 2.54) for n in (1, 2, 3, 4)],
            "C1": _snap_in_pads() if c1 is None else c1,
            "C2": _snap_in_pads() if c2 is None else c2,
        },
        lib_ids={
            "K1": "Relay_THT:Relay_SPDT_Omron-G5LE-1",
            "C1": "Capacitor_THT:CP_Radial_D10.0mm_P5.00mm",
            "C2": "Capacitor_THT:CP_Radial_D10.0mm_P5.00mm",
        },
    )


def _snap_in_order_yaml(
    upper_mm: str | None = "0.13", lower_mm: str = "-0.08", *, pitch_mm: str | None = "0.05"
) -> str:
    """JLCPCB's ordinary -0.08/+0.13 mm through-hole tolerance for the spec."""
    text = f"    target_fab: jlcpcb\n    finished_hole_tolerance_mm: {lower_mm}\n"
    if upper_mm is not None:
        text += f"    finished_hole_tolerance_upper_mm: {upper_mm}\n"
    if pitch_mm is not None:
        text += f"    hole_to_hole_pitch_tolerance_mm: {pitch_mm}\n    hole_to_hole_pitch_tolerance_source: PTH pitch drawing\n"
    return text + f"    finished_hole_tolerance_source: {_MOUNTING_ORDER_SOURCE}\n"


def _snap_in_entry_yaml(
    pitch: bool = True,
    ref: str = "C1-C2",
    min_diameter: str = "1.90",
    max_diameter: str = "2.10",
) -> str:
    """The LGU standard snap-in pattern: 2.0 +-0.1 mm holes on 10.0 +-0.1 mm centres."""
    text = (
        f"  - ref: {ref}\n"
        "    part: LGU2E471MELB\n"
        "    mounting_holes:\n"
        "      pads: ['1', '2']\n"
        f"      hole_diameter: {{min_mm: {min_diameter}, max_mm: {max_diameter}}}\n"
    )
    if pitch:
        text += "      pitch: {min_mm: 9.90, max_mm: 10.10}\n"
    return text + f"      source: {_MOUNTING_SOURCE}\n"


def _guarantee_item(
    refs: str = "C1",
    low: str = "1.90",
    high: str = "2.10",
    source: str = _MOUNTING_GUARANTEE_SOURCE,
) -> str:
    """One documented finished-hole interval the fab guaranteed for *refs*."""
    return (
        f"      - refs: [{refs}]\n"
        f"        min_mm: {low}\n"
        f"        max_mm: {high}\n"
        f"        source: {source}\n"
    )


def _guarantee_yaml(*items: str) -> str:
    """The spec's ``finished_hole_guarantees`` block holding *items*."""
    return "    finished_hole_guarantees:\n" + "".join(items)


def _write_snap_in_spec(
    directory: Path, entries: str | None = None, order: str | None = None
) -> Path:
    return _write_lead_spec(
        directory,
        _RELAY_ENTRY_YAML + (_snap_in_entry_yaml() if entries is None else entries),
        _snap_in_order_yaml() if order is None else order,
    )


def _run_mounting_fit(pcb_path: Path, manufacturer: str = "jlcpcb"):
    checker = PreflightChecker(
        pcb_path=pcb_path,
        manufacturer=manufacturer,
        config=PreflightConfig(skip_drc=True, skip_erc=True),
    )
    results = checker.run_all()
    result = _find_result(results, "assembly_mounting_hole_fit")
    assert result is not None, "assembly_mounting_hole_fit result missing from run_all()"
    return result


def _holes(result) -> dict[tuple[str, str], dict]:
    return {(f["reference"], f["pad"]): f for f in result.data["diameters"]}


def _fake_assembly_export(self, output_dir=None):
    from kicad_tools.export import assembly

    od = Path(output_dir) if output_dir else self.config.output_dir
    od.mkdir(parents=True, exist_ok=True)
    return assembly.AssemblyPackageResult(output_dir=od)


def _export_project(tmp_path, order: str | None = None, c1: list[str] | None = None) -> Path:
    """A snap-in project directory whose board and spec sit together."""
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    pcb = _create_mounting_pcb(project_dir, c1=c1)
    _write_snap_in_spec(project_dir, order=order)
    symbols = "\n".join(
        f'(symbol (lib_id "{lib_id}") (unit 1) (in_bom yes) (on_board yes)'
        f' (property "Reference" "{ref}") (property "Value" "{value}"))'
        for ref, lib_id, value in (
            ("C1", "Device:C_Polarized", "LGU2E471MELB"),
            ("C2", "Device:C_Polarized", "LGU2E471MELB"),
            ("K1", "Relay:Relay_SPDT", "RELAY-SPDT"),
        )
    )
    (project_dir / "board.kicad_sch").write_text(
        f'(kicad_sch (version 20231120) (generator "eeschema") {symbols})'
    )
    (project_dir / "board.kicad_pro").write_text("{}")
    return pcb


@pytest.mark.parametrize(
    ("mfr", "upper", "status", "exit_code"),
    [
        ("custom-shop", "0.0762", "OK", 0),
        ("other-shop", "0.0762", "WARN", 0),
        ("custom-shop", "0.13", "FAIL", 1),
    ],
)
def test_check_fit_cli_for_quoted_process(tmp_path, capsys, mfr, upper, status, exit_code):
    from kicad_tools.cli import main

    pcb = _create_mounting_pcb(tmp_path)
    order = _snap_in_order_yaml(upper_mm=upper, lower_mm="-0.0762", pitch_mm="0.0508")
    _write_snap_in_spec(
        tmp_path, order=order.replace("target_fab: jlcpcb", "target_fab: custom-shop")
    )
    original = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    assert main(["footprint", "check-fit", str(pcb), "--mfr", mfr, "--format", "json"]) == exit_code
    report = json.loads(capsys.readouterr().out)
    assert report["manufacturer"] == mfr
    assert report["spec"] == str(tmp_path / "project.kct")
    checks = {r["name"]: r for r in report["checks"]}
    mounting = checks["assembly_mounting_hole_fit"]
    assert mounting["status"] == status
    assert mounting["data"]["summary"]["holes"] == 4
    assert mounting["data"]["summary"]["pitch_pairs"] == 2
    assert mounting["data"]["summary"]["order_unassessed"] == (4 if status == "WARN" else 0)
    assert "assembly_lead_fit" in checks and "assembly_smd_land_pattern" in checks
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == original


def test_check_fit_cli_missing_inputs(tmp_path, capsys):
    from kicad_tools.cli import main

    args = ["--mfr", "custom-shop", "--format", "json"]
    assert main(["footprint", "check-fit", str(tmp_path / "missing.kicad_pcb"), *args]) == 1
    assert json.loads(capsys.readouterr().out)["checks"][0]["status"] == "FAIL"
    pcb = _create_mounting_pcb(tmp_path)
    assert (
        main(["footprint", "check-fit", str(pcb), "--spec", str(tmp_path / "missing.kct"), *args])
        == 2
    )
    report = json.loads(capsys.readouterr().out)
    assert report["checks"][-1]["name"] == "project_spec"
    assert report["spec"] == str(tmp_path / "missing.kct")


def test_assembly_fit_discovers_the_project_quote_above_the_board(tmp_path):
    board_dir = tmp_path / "kicad"
    board_dir.mkdir()
    pcb = _create_mounting_pcb(board_dir)
    order = _snap_in_order_yaml(upper_mm="0.0762", lower_mm="-0.0762", pitch_mm="0.0508")
    _write_snap_in_spec(
        tmp_path, order=order.replace("target_fab: jlcpcb", "target_fab: custom-shop")
    )

    found = PreflightChecker(pcb, manufacturer="custom-shop").run_assembly_fit()
    explicit = PreflightChecker(
        pcb, manufacturer="custom-shop", spec_path=tmp_path / "project.kct"
    ).run_assembly_fit()
    assert [result.to_dict() for result in found] == [result.to_dict() for result in explicit]
    mounting = _find_result(found, "assembly_mounting_hole_fit")
    assert mounting is not None and mounting.status == "OK"
    assert mounting.data["summary"]["holes"] == 4
    assert mounting.data["summary"]["pitch_pairs"] == 2


def test_assembly_fit_identifies_an_unreadable_discovered_quote(tmp_path):
    pcb = _create_mounting_pcb(tmp_path)
    spec = tmp_path / "project.kct"
    spec.write_text("version: deliberately-invalid\n")

    result = PreflightChecker(pcb, manufacturer="custom-shop").run_assembly_fit()[-1]
    assert result.name == "project_spec" and result.status == "FAIL"
    assert str(spec) in result.message


def test_check_fit_cli_absent_spec_is_an_error(tmp_path, capsys):
    from kicad_tools.cli import main

    pcb = _create_mounting_pcb(tmp_path)
    args = ["footprint", "check-fit", str(pcb), "--mfr", "custom-shop"]
    assert main([*args, "--format", "json"]) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["spec"] is None
    assert report["checks"][-1]["name"] == "project_spec"
    assert report["checks"][-1]["status"] == "FAIL"
    assert not any(r["name"].startswith("assembly_") for r in report["checks"])
    assert main(args) == 2
    out = capsys.readouterr().out
    assert "Spec: (none found)" in out and "[FAIL] project_spec" in out


class TestPreflightMountingHoleFit:
    """Snap-in mounting holes vs a sourced drawing and the fab's finished-hole interval."""

    def test_diameter_only_reports_every_relay_terminal(self, tmp_path):
        pads = ["A1", "A2", "13", "14", "21"]
        pcb = _create_pcb_with_lead_pads(
            tmp_path,
            {
                "K1": [
                    _tht_pad_at(pad, 1.50 if pad == "21" else 1.35, i * 5)
                    for i, pad in enumerate(pads)
                ]
            },
        )
        entries = (
            "  - ref: K1\n    part: 1393258-5\n    mounting_holes:\n"
            "      pads: [A1, A2, '13', '14', '21', '22']\n"
            "      hole_diameter: {min_mm: 1.30, max_mm: 1.40}\n"
            "      source: TE SR2M PCB layout\n"
        )
        _write_lead_spec(tmp_path, entries, _snap_in_order_yaml(lower_mm="-0.05", upper_mm="0.05"))
        result = _run_mounting_fit(pcb)
        assert result.status == "FAIL"
        assert {row["pad"]: row["status"] for row in result.data["diameters"]} == {
            "A1": "pass",
            "A2": "pass",
            "13": "pass",
            "14": "pass",
            "21": "fail",
            "22": "unassessed",
        }
        assert result.data["pitch"] == []

    @pytest.mark.parametrize(
        ("second_y", "side"),
        [(5.08, "upper"), (4.92, "lower"), (5.05, None), (4.95, None)],
    )
    def test_finished_pitch_interval(self, tmp_path, second_y, side):
        pcb = _create_mounting_pcb(tmp_path, c1=_snap_in_pads(second_y=second_y))
        order = _snap_in_order_yaml(upper_mm="0.1")
        _write_snap_in_spec(tmp_path, order=order)
        result = _run_mounting_fit(pcb)
        by_ref = {p["reference"]: p for p in result.data["pitch"]}
        assert by_ref["C1"]["nominal"]["status"] == "pass"
        assert by_ref["C2"]["fabricated"]["status"] == "pass"
        interval = by_ref["C1"]["fabricated"]
        assert interval["min_mm"] == pytest.approx(second_y + 5 - 0.05)
        assert interval["max_mm"] == pytest.approx(second_y + 5 + 0.05)
        assert interval["basis"] == "artwork_only"
        assert interval["source"] == "PTH pitch drawing"
        assert "finished pitch" in result.details
        assert "(artwork only)" in result.details
        if side is None:
            assert result.status == "OK"
            assert interval["status"] == "pass"
        else:
            assert result.status == "FAIL"
            end = "min" if side == "lower" else "max"
            assert interval[end] == {"status": "fail", "side": side, "overrun_mm": 0.03}

    @pytest.mark.parametrize(
        ("field", "target", "manufacturer", "reason"),
        [
            ("", "jlcpcb", "jlcpcb", "no finished hole-to-hole pitch tolerance declared"),
            ("-0.1\n    hole_to_hole_pitch_tolerance_source: spec", "jlcpcb", "jlcpcb", "invalid"),
            ("0.1\n    hole_to_hole_pitch_tolerance_source: '  '", "jlcpcb", "jlcpcb", "invalid"),
            (
                "0.1\n    hole_to_hole_pitch_tolerance_source: spec",
                "",
                "jlcpcb",
                "requires a target_fab",
            ),
            (
                "0.1\n    hole_to_hole_pitch_tolerance_source: spec",
                "jlcpcb",
                "pcbway",
                "no applicable",
            ),
        ],
    )
    def test_finished_pitch_needs_applicable_evidence(
        self, tmp_path, field, target, manufacturer, reason
    ):
        pcb = _create_mounting_pcb(tmp_path)
        order = _snap_in_order_yaml(upper_mm="0.1", pitch_mm=None).replace(
            "    target_fab: jlcpcb\n", f"    target_fab: {target}\n" if target else ""
        )
        if field:
            order += f"    hole_to_hole_pitch_tolerance_mm: {field}\n"
        _write_snap_in_spec(tmp_path, order=order)
        result = _run_mounting_fit(pcb, manufacturer=manufacturer)
        assert len(result.data["diameters"]) == 4
        assert result.status == "WARN"
        assert result.data["summary"]["pitch_order_unassessed"] == 2
        for pitch in result.data["pitch"]:
            assert pitch["nominal"]["status"] == "pass"
            assert pitch["fabricated"]["status"] == "unassessed"
            assert reason in pitch["fabricated"]["reason"]

    def test_snap_in_holes_report_upper_order_overrun(self, tmp_path):
        """The reported case: four nominally correct 2.00 mm holes overrun 2.10 mm by 0.03 mm."""
        pcb = _create_mounting_pcb(tmp_path)
        _write_snap_in_spec(tmp_path)

        result = _run_mounting_fit(pcb)

        assert result.status == "FAIL"
        holes = _holes(result)
        assert set(holes) == {("C1", "1"), ("C1", "2"), ("C2", "1"), ("C2", "2")}
        for finding in holes.values():
            assert finding["mpn"] == "LGU2E471MELB"
            assert finding["hole"] == {"shape": "round", "diameter_mm": pytest.approx(2.00)}
            assert finding["drawing"] == {
                "source": _MOUNTING_SOURCE,
                "min_mm": pytest.approx(1.90),
                "max_mm": pytest.approx(2.10),
            }
            assert finding["nominal"] == {"status": "pass"}
            order = finding["order"]
            assert order["kind"] == "general"
            assert order["source"] == _MOUNTING_ORDER_SOURCE
            assert order["min_mm"] == pytest.approx(1.92)
            assert order["max_mm"] == pytest.approx(2.13)
            assert order["min"] == {"status": "pass"}
            assert order["max"] == {
                "status": "fail",
                "side": "upper",
                "overrun_mm": pytest.approx(0.03),
            }
            assert order["status"] == "fail"
            assert finding["status"] == "fail"
        pitch = {f["reference"]: f for f in result.data["pitch"]}
        assert set(pitch) == {"C1", "C2"}
        for finding in pitch.values():
            assert finding["pads"] == ["1", "2"]
            assert finding["mpn"] == "LGU2E471MELB"
            assert finding["measured_mm"] == pytest.approx(10.00)
            assert finding["drawing"] == {
                "source": _MOUNTING_SOURCE,
                "min_mm": pytest.approx(9.90),
                "max_mm": pytest.approx(10.10),
            }
            assert finding["nominal"] == {"status": "pass"}
            assert finding["status"] == "pass"
        assert result.message == (
            "Mounting-hole fit fails on 4 measurement(s): C1 pad 1, C1 pad 2, C2 pad 1, C2 pad 2"
        )
        assert "C1 pad 1 [LGU2E471MELB]" in result.details
        assert "exceeds drawing max by 0.030 mm" in result.details
        assert "C1 pads 1-2 [LGU2E471MELB]: pitch 10.000 mm" in result.details

    def test_lead_only_relay_keeps_its_lead_fit_result(self, tmp_path):
        """The relay has no mounting findings; the capacitors have no lead findings."""
        pcb = _create_mounting_pcb(tmp_path)
        _write_snap_in_spec(tmp_path)

        checker = PreflightChecker(
            pcb_path=pcb, config=PreflightConfig(skip_drc=True, skip_erc=True)
        )
        results = checker.run_all()
        by_ref: dict[str, list[dict]] = {}
        for finding in _find_result(results, "assembly_lead_fit").data["pads"]:
            by_ref.setdefault(finding["reference"], []).append(finding)
        assert [f["status"] for f in by_ref["K1"]] == ["pass"] * 4
        assert {f["mpn"] for f in by_ref["K1"]} == {"RELAY-SPDT"}
        for finding in by_ref["C1"] + by_ref["C2"]:
            assert finding["status"] == "unassessed"
            assert finding["lead"] is None
            assert "no verified lead dimensions declared" in finding["reason"]

        mounting = _find_result(results, "assembly_mounting_hole_fit")
        assert {f["reference"] for f in mounting.data["diameters"]} == {"C1", "C2"}
        assert {f["reference"] for f in mounting.data["pitch"]} == {"C1", "C2"}

    def test_guarantee_takes_precedence_for_the_selected_holes(self, tmp_path):
        """C1's documented 1.90-2.10 mm guarantee passes; C2 keeps the ordinary overrun."""
        pcb = _create_mounting_pcb(tmp_path)
        _write_snap_in_spec(
            tmp_path, order=_snap_in_order_yaml() + _guarantee_yaml(_guarantee_item(refs="C1"))
        )

        result = _run_mounting_fit(pcb)

        assert result.status == "FAIL"
        holes = _holes(result)
        for pad in ("1", "2"):
            guaranteed = holes["C1", pad]
            assert guaranteed["nominal"] == {"status": "pass"}
            assert guaranteed["order"] == {
                "kind": "guarantee",
                "source": _MOUNTING_GUARANTEE_SOURCE,
                "min_mm": pytest.approx(1.90),
                "max_mm": pytest.approx(2.10),
                "min": {"status": "pass"},
                "max": {"status": "pass"},
                "status": "pass",
            }
            assert guaranteed["status"] == "pass"
            ordinary = holes["C2", pad]
            assert ordinary["order"]["kind"] == "general"
            assert ordinary["order"]["source"] == _MOUNTING_ORDER_SOURCE
            assert ordinary["order"]["max"] == {
                "status": "fail",
                "side": "upper",
                "overrun_mm": pytest.approx(0.03),
            }
            assert ordinary["status"] == "fail"
        assert result.message == "Mounting-hole fit fails on 2 measurement(s): C2 pad 1, C2 pad 2"

    @pytest.mark.parametrize(
        ("drill", "max_diameter", "max_result"),
        [
            ("2.00", "2.13", {"status": "pass"}),
            ("2.001", "2.13", {"status": "fail", "side": "upper", "overrun_mm": 0.001}),
            ("2.0001", "2.13", {"status": "fail", "side": "upper", "overrun_mm": 0.0001}),
        ],
    )
    def test_order_limit_is_inclusive_and_judged_before_display_rounding(
        self, tmp_path, drill, max_diameter, max_result
    ):
        """2.13 mm at a 2.13 mm limit passes; 2.1301 mm fails by 0.0001 mm."""
        pcb = _create_mounting_pcb(
            tmp_path,
            c1=[_tht_pad_at("1", float(drill), 0.0, -5.0), _tht_pad_at("2", 2.00, 0.0, 5.0)],
            c2=[_tht_pad_at("1", 2.00, 0.0, -5.0), _tht_pad_at("2", 2.00, 0.0, 5.0)],
        )
        _write_snap_in_spec(
            tmp_path,
            entries=_snap_in_entry_yaml(max_diameter=max_diameter),
            order=_snap_in_order_yaml() + _guarantee_yaml(_guarantee_item(refs="C2")),
        )

        result = _run_mounting_fit(pcb)

        assert _holes(result)["C1", "1"]["order"]["max"] == max_result
        assert _holes(result)["C1", "1"]["status"] == max_result["status"]
        if max_result["status"] == "fail":
            assert result.status == "FAIL"
            assert result.message == "Mounting-hole fit fails on 1 measurement(s): C1 pad 1"
        else:
            assert result.status == "OK"

    def test_pitch_verdict_precedes_display_rounding(self, tmp_path):
        """A 10.1004 mm pitch is over a 10.10 mm limit by 0.0004 mm."""
        pcb = _create_mounting_pcb(tmp_path, c1=_snap_in_pads(second_y=5.1004))
        _write_snap_in_spec(
            tmp_path, order=_snap_in_order_yaml() + _guarantee_yaml(_guarantee_item(refs="C1, C2"))
        )

        result = _run_mounting_fit(pcb)

        assert result.status == "FAIL"
        (finding,) = [f for f in result.data["pitch"] if f["reference"] == "C1"]
        assert finding["measured_mm"] == pytest.approx(10.1004)
        assert finding["nominal"]["status"] == "fail"
        assert finding["nominal"]["side"] == "upper"
        assert finding["nominal"]["overrun_mm"] == 0.0004

    @pytest.mark.parametrize(
        ("second_x", "expected"),
        [(0.0, "pass"), (0.002, "fail"), (0.004, "fail")],
    )
    def test_pitch_overrun_below_report_resolution_fails(self, tmp_path, second_x, expected):
        """A 10.1000002 mm pitch is over the inclusive 10.10 mm limit despite 6-decimal rounding."""
        pads = [
            _tht_pad_at("1", 2.00, 0.0, 0.0),
            _tht_pad_at("2", 2.00, second_x, 10.10),
        ]
        pcb = _create_mounting_pcb(tmp_path, c1=pads)
        _write_snap_in_spec(
            tmp_path,
            order=_snap_in_order_yaml(pitch_mm="0.0")
            + _guarantee_yaml(_guarantee_item(refs="C1, C2")),
        )

        result = _run_mounting_fit(pcb)

        (finding,) = [f for f in result.data["pitch"] if f["reference"] == "C1"]
        assert finding["status"] == expected

    def test_guarantee_without_target_fab_is_not_applied(self, tmp_path):
        """An order-specific guarantee needs an identifiable matching fab to override the tolerance."""
        pcb = _create_mounting_pcb(tmp_path)
        order = (
            "    finished_hole_tolerance_mm: -0.08\n"
            "    finished_hole_tolerance_upper_mm: 0.13\n"
            f"    finished_hole_tolerance_source: {_MOUNTING_ORDER_SOURCE}\n"
        ) + _guarantee_yaml(_guarantee_item(refs="C1"))
        _write_snap_in_spec(tmp_path, order=order)

        result = _run_mounting_fit(pcb, manufacturer="pcbway")

        holes = _holes(result)
        for pad in ("1", "2"):
            assert holes["C1", pad]["order"].get("kind") != "guarantee"
            assert holes["C1", pad]["status"] == "fail"

    def test_rotated_footprint_pitch_honours_inclusive_limit(self, tmp_path):
        """A -179 degree placement computes 5.079999999999999 mm for an exact 5.08 mm pitch."""
        pads = [_tht_pad_at("1", 2.00, 0.635, 0.0), _tht_pad_at("2", 2.00, 5.715, 0.0)]
        pcb = _create_mounting_pcb(tmp_path, c1=pads, c2=pads)
        pcb.write_text(pcb.read_text().replace("(at 20 25)", "(at 20 25 -179)"))
        _write_snap_in_spec(
            tmp_path,
            entries=_snap_in_entry_yaml().replace(
                "{min_mm: 9.90, max_mm: 10.10}", "{min_mm: 5.08, max_mm: 5.18}"
            ),
            order=_snap_in_order_yaml(pitch_mm="0.0")
            + _guarantee_yaml(_guarantee_item(refs="C1, C2")),
        )

        result = _run_mounting_fit(pcb)

        assert result.status == "OK"
        pitch = {f["reference"]: f for f in result.data["pitch"]}
        assert pitch["C1"]["measured_mm"] == pytest.approx(5.08)
        assert pitch["C1"]["nominal"] == {"status": "pass"}
        assert pitch["C2"]["measured_mm"] == pytest.approx(5.08)

    def test_missing_upper_tolerance_leaves_upper_side_unassessed(self, tmp_path):
        """Without an upper tolerance the 1.92 mm minimum is assessed; the maximum is not."""
        pcb = _create_mounting_pcb(tmp_path)
        _write_snap_in_spec(tmp_path, order=_snap_in_order_yaml(upper_mm=None))

        result = _run_mounting_fit(pcb)

        assert result.status == "WARN"
        for finding in result.data["diameters"]:
            assert finding["nominal"] == {"status": "pass"}
            order = finding["order"]
            assert order["min_mm"] == pytest.approx(1.92)
            assert order["min"] == {"status": "pass"}
            assert "max_mm" not in order
            assert order["max"]["status"] == "unassessed"
            assert "upper finished-hole tolerance" in order["max"]["reason"]
            assert order["status"] == "unassessed"
            assert finding["status"] == "unassessed"
        assert result.data["summary"]["failed"] == 0
        assert result.data["summary"]["order_unassessed"] == 4
        assert result.message.startswith("Mounting-hole fit unverified")
        assert "max unassessed" in result.details

    def test_missing_upper_tolerance_preserves_lower_overrun(self, tmp_path):
        """A drawing minimum of 2.00 mm is undercut by the 1.92 mm order minimum."""
        pcb = _create_mounting_pcb(tmp_path)
        _write_snap_in_spec(
            tmp_path,
            entries=_snap_in_entry_yaml(min_diameter="2.00"),
            order=_snap_in_order_yaml(upper_mm=None),
        )

        result = _run_mounting_fit(pcb)

        assert result.status == "FAIL"
        for finding in result.data["diameters"]:
            assert finding["nominal"] == {"status": "pass"}
            assert finding["order"]["min"] == {
                "status": "fail",
                "side": "lower",
                "overrun_mm": pytest.approx(0.08),
            }
            assert finding["order"]["max"]["status"] == "unassessed"
            assert finding["status"] == "fail"

    def test_pitch_mismatch_identifies_the_pair(self, tmp_path):
        """Moving one hole to 10.20 mm fails that pair's pitch and nothing else."""
        pcb = _create_mounting_pcb(tmp_path, c1=_snap_in_pads(second_y=5.20))
        _write_snap_in_spec(
            tmp_path, order=_snap_in_order_yaml() + _guarantee_yaml(_guarantee_item(refs="C1, C2"))
        )

        result = _run_mounting_fit(pcb)

        assert result.status == "FAIL"
        assert [f["status"] for f in result.data["diameters"]] == ["pass"] * 4
        pitch = {f["reference"]: f for f in result.data["pitch"]}
        assert pitch["C2"]["status"] == "pass"
        assert pitch["C1"]["measured_mm"] == pytest.approx(10.20)
        assert pitch["C1"]["nominal"] == {
            "status": "fail",
            "side": "upper",
            "overrun_mm": pytest.approx(0.10),
        }
        assert pitch["C1"]["status"] == "fail"
        assert result.message == "Mounting-hole fit fails on 1 measurement(s): C1 pads 1-2"
        assert "C1 pads 1-2 [LGU2E471MELB]: pitch 10.200 mm" in result.details

    @pytest.mark.parametrize(
        ("drill", "nominal_result"),
        [
            ("2.12", {"status": "fail", "side": "upper", "overrun_mm": 0.02}),
            ("1.85", {"status": "fail", "side": "lower", "overrun_mm": 0.05}),
        ],
    )
    def test_nominal_diameter_mismatch_identifies_the_pad(self, tmp_path, drill, nominal_result):
        """A 2.12 mm nominal hole is a nominal mismatch, distinct from an order overrun."""
        pcb = _create_mounting_pcb(
            tmp_path,
            c1=[_tht_pad_at("1", float(drill), 0.0, -5.0), _tht_pad_at("2", 2.00, 0.0, 5.0)],
        )
        _write_snap_in_spec(
            tmp_path, order=_snap_in_order_yaml() + _guarantee_yaml(_guarantee_item(refs="C1, C2"))
        )

        result = _run_mounting_fit(pcb)

        assert result.status == "FAIL"
        holes = _holes(result)
        assert holes["C1", "1"]["nominal"] == nominal_result
        assert holes["C1", "1"]["status"] == "fail"
        assert holes["C1", "1"]["order"]["status"] == "pass"
        assert holes["C1", "2"]["status"] == "pass"
        assert [f["status"] for f in result.data["pitch"]] == ["pass", "pass"]
        assert result.message == "Mounting-hole fit fails on 1 measurement(s): C1 pad 1"

    def test_missing_pad_unassessed_while_other_holes_report(self, tmp_path):
        pcb = _create_mounting_pcb(tmp_path, c1=[_tht_pad_at("1", 2.00, 0.0, -5.0)])
        _write_snap_in_spec(tmp_path)

        result = _run_mounting_fit(pcb)

        holes = _holes(result)
        assert holes["C1", "2"] == {
            "reference": "C1",
            "pad": "2",
            "mpn": "LGU2E471MELB",
            "hole": None,
            "drawing": {
                "source": _MOUNTING_SOURCE,
                "min_mm": pytest.approx(1.90),
                "max_mm": pytest.approx(2.10),
            },
            "status": "unassessed",
            "reason": "declared pad 2 not found on C1",
        }
        assert holes["C1", "1"]["nominal"] == {"status": "pass"}
        assert holes["C1", "1"]["order"]["max"]["status"] == "fail"
        assert holes["C2", "1"]["status"] == "fail"
        pitch = {f["reference"]: f for f in result.data["pitch"]}
        assert pitch["C1"]["status"] == "unassessed"
        assert pitch["C1"]["reason"] == "declared pad 2 not found on C1"
        assert pitch["C2"]["status"] == "pass"
        assert "C1 pad 2 [LGU2E471MELB]: unassessed: declared pad 2 not found on C1" in (
            result.details
        )

    def test_slot_unassessed_with_both_axes(self, tmp_path):
        """A slot's long axis must not be mistaken for a round hole diameter or a pitch."""
        pcb = _create_mounting_pcb(
            tmp_path, c2=[_tht_pad_at("1", 2.00, 0.0, -5.0), _slot_pad("2", 1.00, 2.20)]
        )
        _write_snap_in_spec(tmp_path)

        result = _run_mounting_fit(pcb)

        holes = _holes(result)
        slot = holes["C2", "2"]
        assert slot["status"] == "unassessed"
        assert slot["hole"] == {
            "shape": "slot",
            "size_mm": [pytest.approx(1.0), pytest.approx(2.2)],
        }
        assert slot["reason"] == "slot hole 1.000 x 2.200 mm; only round holes are assessed"
        assert holes["C2", "1"]["order"]["max"]["status"] == "fail"
        pitch = {f["reference"]: f for f in result.data["pitch"]}
        assert pitch["C2"]["status"] == "unassessed"
        assert "slot" in pitch["C2"]["reason"]
        assert pitch["C1"]["status"] == "pass"

    @pytest.mark.parametrize(
        ("order", "manufacturer", "reason"),
        [
            ("", "jlcpcb", "no finished-hole tolerance declared"),
            (
                "    target_fab: jlcpcb\n    finished_hole_tolerance_mm: -0.08\n"
                f"    finished_hole_tolerance_source: {_MOUNTING_ORDER_SOURCE}\n",
                "pcbway",
                "no applicable tolerance for pcbway",
            ),
            (
                "    target_fab: jlcpcb\n"
                f"    finished_hole_tolerance_source: {_MOUNTING_ORDER_SOURCE}\n"
                + _guarantee_yaml(_guarantee_item(refs="C1, C2")),
                "pcbway",
                "no applicable tolerance for pcbway",
            ),
        ],
    )
    def test_missing_or_inapplicable_order_evidence_cannot_pass(
        self, tmp_path, order, manufacturer, reason
    ):
        """Neither an undeclared nor another fab's tolerance or guarantee yields a pass."""
        pcb = _create_mounting_pcb(tmp_path)
        _write_snap_in_spec(tmp_path, order=order)

        result = _run_mounting_fit(pcb, manufacturer=manufacturer)

        assert result.status == "WARN"
        assert result.data["summary"]["failed"] == 0
        for finding in result.data["diameters"]:
            assert finding["nominal"] == {"status": "pass"}
            assert finding["order"]["status"] == "unassessed"
            assert reason in json.dumps(finding["order"])
            assert finding["status"] == "unassessed"
        assert all(f["nominal"]["status"] == "pass" for f in result.data["pitch"])
        assert [f["status"] for f in result.data["pitch"]] == ["unassessed", "unassessed"]
        expected = (
            "order unassessed: no applicable tolerance for pcbway"
            if manufacturer == "pcbway"
            else "min unassessed: no finished-hole tolerance declared"
        )
        assert expected in result.details

    @pytest.mark.parametrize(
        ("c2", "hole_reason", "pitch_reason"),
        [
            (
                [_tht_pad_at("1", 2.00, 0.0, -5.0), _np_pad("2", 2.00)],
                "declared pad 2 on C2 is not a plated through-hole pad",
                "declared pad 2 on C2 is not a plated through-hole pad",
            ),
            (
                [_tht_pad_at("1", 2.00, 0.0, -5.0), _smd_pad("2")],
                "declared pad 2 on C2 is not a plated through-hole pad",
                "declared pad 2 on C2 is not a plated through-hole pad",
            ),
            (
                [
                    _tht_pad_at("1", 2.00, 0.0, -5.0),
                    _tht_pad_at("2", 2.00, 0.0, 5.0),
                    _tht_pad_at("2", 2.00, 0.0, 5.0),
                ],
                None,
                "declared pad 2 matches 2 pads; the pair is ambiguous",
            ),
            (
                [
                    _tht_pad_at("1", 2.00, 0.0, -5.0),
                    '(pad "2" thru_hole circle (at 0 5) (size 2.7 2.7) (drill 2.00 (offset 0.5 0)) '
                    '(layers "*.Cu" "*.Mask") (net 0 ""))',
                ],
                None,
                "declared pad 2 has an offset drill; its hole centre is not measured",
            ),
            (
                [_tht_pad_at("1", 2.00, 0.0, -5.0), _tht_pad_at("2", 0.0, 0.0, 5.0)],
                "through-hole pad has no drill diameter",
                "declared pad 2 has no drill diameter",
            ),
        ],
    )
    def test_unmeasurable_pair_is_unassessed_with_its_reason(
        self, tmp_path, c2, hole_reason, pitch_reason
    ):
        """Each unusable member is named; C1 and C2 pad 1 still report their results."""
        pcb = _create_mounting_pcb(tmp_path, c2=c2)
        _write_snap_in_spec(
            tmp_path, order=_snap_in_order_yaml() + _guarantee_yaml(_guarantee_item(refs="C1, C2"))
        )

        result = _run_mounting_fit(pcb)

        assert result.status == "WARN"
        holes = _holes(result)
        assert holes["C1", "1"]["status"] == "pass"
        assert holes["C2", "1"]["status"] == "pass"
        if hole_reason is None:
            assert all(f["status"] == "pass" for (ref, pad), f in holes.items() if pad == "2")
        else:
            unassessed = holes["C2", "2"]
            assert unassessed["status"] == "unassessed"
            assert unassessed["reason"] == hole_reason
        pitch = {f["reference"]: f for f in result.data["pitch"]}
        assert pitch["C1"]["status"] == "pass"
        assert pitch["C2"]["status"] == "unassessed"
        assert pitch["C2"]["reason"] == pitch_reason
        assert pitch["C2"]["pads"] == ["1", "2"]

    def test_first_guarantee_declared_for_a_reference_applies(self, tmp_path):
        pcb = _create_mounting_pcb(tmp_path)
        _write_snap_in_spec(
            tmp_path,
            order=_snap_in_order_yaml()
            + _guarantee_yaml(
                _guarantee_item(refs="C1"),
                _guarantee_item(refs="C1", low="2.00", high="2.00", source="later note"),
                _guarantee_item(refs="C2"),
            ),
        )

        result = _run_mounting_fit(pcb)

        assert result.status == "OK"
        order = _holes(result)["C1", "1"]["order"]
        assert order["source"] == _MOUNTING_GUARANTEE_SOURCE
        assert (order["min_mm"], order["max_mm"]) == (pytest.approx(1.90), pytest.approx(2.10))

    def test_guarantee_range_covers_each_reference(self, tmp_path):
        pcb = _create_mounting_pcb(tmp_path)
        _write_snap_in_spec(
            tmp_path, order=_snap_in_order_yaml() + _guarantee_yaml(_guarantee_item(refs="C1-C2"))
        )

        result = _run_mounting_fit(pcb)

        assert result.status == "OK"
        for finding in result.data["diameters"]:
            assert finding["order"]["kind"] == "guarantee"

    def test_lead_and_mounting_declarations_are_independent(self, tmp_path):
        """One assignment may declare both; each check reports its own verdict."""
        pcb = _create_mounting_pcb(tmp_path)
        _write_snap_in_spec(
            tmp_path,
            entries=_snap_in_entry_yaml().replace(
                "    mounting_holes:",
                "    lead: {shape: rectangular, width_mm: 1.00, thickness_mm: 0.80, "
                "source: snap terminal drawing}\n    mounting_holes:",
            ),
            order=_snap_in_order_yaml() + _guarantee_yaml(_guarantee_item(refs="C1, C2")),
        )

        checker = PreflightChecker(
            pcb_path=pcb, config=PreflightConfig(skip_drc=True, skip_erc=True)
        )
        results = checker.run_all()

        lead = _find_result(results, "assembly_lead_fit")
        capacitors = [f for f in lead.data["pads"] if f["reference"] != "K1"]
        assert [f["status"] for f in capacitors] == ["pass"] * 4
        assert {f["lead"]["shape"] for f in capacitors} == {"rectangular"}
        mounting = _find_result(results, "assembly_mounting_hole_fit")
        assert mounting.status == "OK"
        assert [f["status"] for f in mounting.data["diameters"]] == ["pass"] * 4

    def test_invalid_lower_tolerance_is_listed_and_leaves_order_unassessed(self, tmp_path):
        """A dropped tolerance declaration is named once and yields no order verdict."""
        pcb = _create_mounting_pcb(tmp_path)
        _write_snap_in_spec(
            tmp_path,
            order=(
                "    target_fab: jlcpcb\n"
                "    finished_hole_tolerance_mm: 0.08\n"
                f"    finished_hole_tolerance_source: {_MOUNTING_ORDER_SOURCE}\n"
            ),
        )

        result = _run_mounting_fit(pcb)

        assert result.status == "WARN"
        (listed,) = result.data["invalid_declarations"]
        assert listed["field"] == "finished_hole_tolerance_mm"
        assert "finished_hole_tolerance_mm" in listed["reason"]
        for finding in result.data["diameters"]:
            assert finding["order"]["status"] == "unassessed"
            assert finding["order"]["min"]["reason"] == listed["reason"]
            assert finding["order"]["max"]["reason"] == listed["reason"]
        assert "invalid declaration finished_hole_tolerance_mm" in result.details

    def test_no_pitch_limits_declares_no_pitch_finding(self, tmp_path):
        """A drawing without a pitch tolerance verifies only the hole diameters."""
        pcb = _create_mounting_pcb(tmp_path)
        _write_snap_in_spec(
            tmp_path,
            entries=_snap_in_entry_yaml(pitch=False),
            order=_snap_in_order_yaml() + _guarantee_yaml(_guarantee_item(refs="C1, C2")),
        )

        result = _run_mounting_fit(pcb)

        assert result.status == "OK"
        assert result.data["pitch"] == []
        assert [f["status"] for f in result.data["diameters"]] == ["pass"] * 4
        assert "verified" in result.message

    @pytest.mark.parametrize("declarations", [None, "lead", "assignment"])
    def test_no_mounting_declaration_is_not_applicable(self, tmp_path, declarations):
        pcb = _create_mounting_pcb(tmp_path)
        if declarations == "lead":
            _write_lead_spec(tmp_path, _RELAY_ENTRY_YAML, _snap_in_order_yaml())
        elif declarations == "assignment":
            _write_lead_spec(
                tmp_path,
                _RELAY_ENTRY_YAML + "  - ref: C1-C2\n    part: LGU2E471MELB\n",
                _snap_in_order_yaml(),
            )

        result = _run_mounting_fit(pcb)

        assert result.status == "OK"
        assert "not applicable" in result.message
        assert result.data["diameters"] == []
        assert result.data["pitch"] == []
        assert result.data["invalid_declarations"] == []

    def test_invalid_mounting_declaration_preserves_assignment(self, tmp_path):
        """A malformed mounting drawing leaves the BOM assignment and other checks intact."""
        from kicad_tools.export.assembly import AssemblyConfig, AssemblyPackage

        pcb = _create_mounting_pcb(tmp_path)
        _write_lead_spec(
            tmp_path,
            _RELAY_ENTRY_YAML + "  - ref: C1-C2\n    part: LGU2E471MELB\n    lcsc: C51423\n"
            "    mounting_holes:\n      pads: ['1', '2']\n"
            "      hole_diameter: {min_mm: 2.10, max_mm: 1.90}\n"
            f"      source: {_MOUNTING_SOURCE}\n",
            _snap_in_order_yaml(),
        )

        checker = PreflightChecker(
            pcb_path=pcb, config=PreflightConfig(skip_drc=True, skip_erc=True)
        )
        results = checker.run_all()
        result = _find_result(results, "assembly_mounting_hole_fit")

        assert result.status == "WARN"
        assert result.data["diameters"] == []
        assert result.data["pitch"] == []
        (invalid,) = result.data["invalid_declarations"]
        assert invalid["field"] == "bom_entries[1].mounting_holes"
        assert invalid["refs"] == ["C1", "C2"]
        assert "min_mm <= max_mm" in invalid["reason"]
        assert "bom_entries[1].mounting_holes" in result.details
        relay = [
            f["status"]
            for f in _find_result(results, "assembly_lead_fit").data["pads"]
            if f["reference"] == "K1"
        ]
        assert relay == ["pass"] * 4

        package = AssemblyPackage(
            pcb_path=pcb,
            schematic_path=None,
            config=AssemblyConfig(bom_source="pcb", auto_lcsc=False),
        )
        exported = package.export(tmp_path / "assembly")
        with exported.bom_path.open(newline="", encoding="utf-8-sig") as bom:
            grouped = {row["Designator"]: row["LCSC Part #"] for row in csv.DictReader(bom)}
        assert grouped["C1,C2"] == "C51423"

    def test_invalid_guarantee_is_dropped_alone(self, tmp_path):
        """One malformed guarantee neither drops the valid one nor the BOM assignments."""
        from kicad_tools.export.bom_spec_overlay import load_assembly_spec

        pcb = _create_mounting_pcb(tmp_path)
        spec_file = _write_snap_in_spec(
            tmp_path,
            entries=_snap_in_entry_yaml(ref="C1-C2")
            + _snap_in_entry_yaml(ref="C3", pitch=False).replace(
                "part: LGU2E471MELB", "part: OTHER"
            ),
            order=_snap_in_order_yaml()
            + _guarantee_yaml(_guarantee_item(refs="C2", high="1.00"), _guarantee_item()),
        )

        spec, errors = load_assembly_spec(spec_file)
        assert errors.guarantees == {
            "finished_hole_guarantees[0]": "invalid finished_hole_guarantees[0]: Value error, "
            "limits require min_mm <= max_mm"
        }
        assert spec is not None and spec.bom_entries is not None
        assert spec.bom_entries[0].lead is not None
        assert spec.bom_entries[1].mounting_holes is not None
        assert spec.bom_entries[2].mounting_holes is not None
        assert spec.requirements is not None
        assert spec.requirements.manufacturing is not None
        assert len(spec.requirements.manufacturing.finished_hole_guarantees or []) == 1

        result = _run_mounting_fit(pcb)

        (invalid,) = result.data["invalid_declarations"]
        assert invalid == {
            "field": "finished_hole_guarantees[0]",
            "refs": [],
            "reason": "invalid finished_hole_guarantees[0]: Value error, limits require "
            "min_mm <= max_mm",
        }
        assert "finished_hole_guarantees[0]" in result.details
        holes = _holes(result)
        assert holes["C1", "1"]["order"]["kind"] == "guarantee"
        assert holes["C1", "1"]["status"] == "pass"
        assert holes["C2", "1"]["order"]["kind"] == "general"
        assert holes["C2", "1"]["status"] == "fail"

    def test_invalid_upper_tolerance_keeps_lower_side(self, tmp_path):
        pcb = _create_mounting_pcb(tmp_path)
        _write_snap_in_spec(tmp_path, order=_snap_in_order_yaml(upper_mm="-0.05"))

        result = _run_mounting_fit(pcb)

        assert result.status == "WARN"
        for finding in result.data["diameters"]:
            assert finding["order"]["min"] == {"status": "pass"}
            assert finding["order"]["max"]["status"] == "unassessed"
            assert "finished_hole_tolerance_upper_mm" in finding["order"]["max"]["reason"]
        (invalid,) = result.data["invalid_declarations"]
        assert invalid["field"] == "finished_hole_tolerance_upper_mm"

    def test_dnp_footprint_excluded(self, tmp_path):
        pcb = _create_mounting_pcb(tmp_path)
        pcb.write_text(pcb.read_text().replace("(attr through_hole)", "(attr through_hole dnp)"))
        _write_snap_in_spec(tmp_path)

        result = _run_mounting_fit(pcb)

        assert result.status == "OK"
        assert result.data["diameters"] == []
        assert result.data["pitch"] == []

    def test_run_all_serializes_findings(self, tmp_path):
        pcb = _create_mounting_pcb(tmp_path)
        _write_snap_in_spec(tmp_path)

        serialized = _run_mounting_fit(pcb).to_dict()
        json.dumps(serialized)

        assert serialized["name"] == "assembly_mounting_hole_fit"
        assert serialized["status"] == "FAIL"
        assert len(serialized["data"]["diameters"]) == 4
        assert len(serialized["data"]["pitch"]) == 2
        assert serialized["data"]["summary"]["holes"] == 4
        assert serialized["data"]["summary"]["pitch_pairs"] == 2
        assert serialized["data"]["summary"]["failed"] == 4
        assert serialized["data"]["summary"]["unassessed"] == 0

    @pytest.mark.parametrize("lower_mm", ["-0.08", "0.08"], ids=["valid-lower", "invalid-lower"])
    def test_strict_export_blocked_by_overrun(self, tmp_path, monkeypatch, lower_mm):
        """A confirmed order overrun fails the export through strict preflight."""
        from kicad_tools.export import assembly
        from kicad_tools.export.manufacturing import ManufacturingConfig, ManufacturingPackage

        pcb = _export_project(tmp_path, order=_snap_in_order_yaml(lower_mm=lower_mm))
        monkeypatch.setattr(assembly.AssemblyPackage, "export", _fake_assembly_export)

        config = ManufacturingConfig(
            include_report=False,
            strict_preflight=True,
            preflight=PreflightConfig(skip_drc=True, skip_erc=True),
        )
        pkg = ManufacturingPackage(
            pcb_path=pcb,
            manufacturer="jlcpcb",
            config=config,
        )
        result = pkg.export(tmp_path / "output")

        assert not result.success
        assert any("assembly_mounting_hole_fit" in e for e in result.errors)
        assert [pr.name for pr in result.preflight_results if pr.status == "FAIL"] == [
            "assembly_mounting_hole_fit"
        ]
        mounting = [
            pr for pr in result.preflight_results if pr.name == "assembly_mounting_hole_fit"
        ]
        assert mounting and mounting[0].status == "FAIL"
        assert result.manifest_path is None
        holes = _holes(mounting[0])
        assert set(holes) == {("C1", "1"), ("C1", "2"), ("C2", "1"), ("C2", "2")}
        for finding in holes.values():
            order = finding["order"]
            assert order["source"] == _MOUNTING_ORDER_SOURCE
            assert order["max_mm"] == pytest.approx(2.13)
            assert order["max"]["overrun_mm"] == pytest.approx(0.03)
        if lower_mm == "0.08":
            (invalid,) = mounting[0].data["invalid_declarations"]
            assert invalid["field"] == "finished_hole_tolerance_mm"
            for finding in holes.values():
                assert finding["order"]["min"] == {
                    "status": "unassessed",
                    "reason": invalid["reason"],
                }

    def _export_mounting_record(self, pcb, output_dir, monkeypatch):
        """Without strict preflight the export proceeds and the manifest carries the findings."""
        from kicad_tools.export import assembly
        from kicad_tools.export.manufacturing import ManufacturingConfig, ManufacturingPackage

        monkeypatch.setattr(assembly.AssemblyPackage, "export", _fake_assembly_export)

        config = ManufacturingConfig(
            include_report=False,
            preflight=PreflightConfig(skip_drc=True, skip_erc=True),
        )
        pkg = ManufacturingPackage(
            pcb_path=pcb,
            manufacturer="jlcpcb",
            config=config,
        )
        result = pkg.export(output_dir)

        assert result.success, result.errors
        assert any("assembly_mounting_hole_fit" in warning for warning in result.warnings)
        manifest = json.loads(result.manifest_path.read_text())
        (recorded,) = [
            entry
            for entry in manifest["preflight"]
            if entry["name"] == "assembly_mounting_hole_fit"
        ]
        assert recorded["status"] == "FAIL"
        return recorded

    def test_finished_pitch_survives_manifest_serialization(self, tmp_path, monkeypatch):
        order = _snap_in_order_yaml(upper_mm="0.10")
        pcb = _export_project(tmp_path, order=order, c1=_snap_in_pads(second_y=5.08))
        record = self._export_mounting_record(pcb, tmp_path / "out", monkeypatch)
        pitch = next(p for p in record["data"]["pitch"] if p["reference"] == "C1")
        assert record["status"] == "FAIL"
        assert pitch["fabricated"]["max_mm"] == 10.13
        assert pitch["fabricated"]["max"]["overrun_mm"] == 0.03

    def test_small_overruns_survive_manifest_serialization(self, tmp_path, monkeypatch):
        order = _snap_in_order_yaml() + _guarantee_yaml(_guarantee_item(high="2.1004"))
        pcb = _export_project(
            tmp_path,
            order=order,
            c1=[_tht_pad_at("1", 1.8999, 0, 0), _tht_pad_at("2", 2, 0.002, 10.10)],
        )

        recorded = self._export_mounting_record(pcb, tmp_path / "output", monkeypatch)
        hole = next(
            f for f in recorded["data"]["diameters"] if f["reference"] == "C1" and f["pad"] == "1"
        )
        assert hole["nominal"] == {"status": "fail", "side": "lower", "overrun_mm": 0.0001}
        assert hole["order"]["max"] == {"status": "fail", "side": "upper", "overrun_mm": 0.0004}
        pitch = next(f for f in recorded["data"]["pitch"] if f["reference"] == "C1")
        assert pitch["nominal"] == {
            "status": "fail",
            "side": "upper",
            "overrun_mm": pytest.approx(1.980198e-7),
        }
        assert "undercuts drawing min by 0.0001 mm" in recorded["details"]
        assert "exceeds drawing max by 0.0004 mm" in recorded["details"]
        assert "exceeds drawing max by 1.98e-07 mm" in recorded["details"]

    def test_ordinary_export_records_findings_in_manifest(self, tmp_path, monkeypatch):
        pcb = _export_project(tmp_path)
        recorded = self._export_mounting_record(pcb, tmp_path / "output", monkeypatch)
        overruns = [
            f for f in recorded["data"]["diameters"] if f["order"]["max"]["status"] == "fail"
        ]
        assert {(f["reference"], f["pad"]) for f in overruns} == {
            ("C1", "1"),
            ("C1", "2"),
            ("C2", "1"),
            ("C2", "2"),
        }
        assert all(f["order"]["max"]["overrun_mm"] == pytest.approx(0.03) for f in overruns)
        assert {f["reference"] for f in recorded["data"]["pitch"]} == {"C1", "C2"}


# ---------------------------------------------------------------------------
# PreflightChecker -- SMD land-pattern check (Issue #10505)
# ---------------------------------------------------------------------------

_STACKPOLE_RHC2512_YAML = (
    "  - ref: R40-R41\n"
    "    part: RHC2512FT4K70\n"
    "    land_pattern:\n"
    "      pad_shape: rect\n"
    "      pad_depth_mm: 3.00\n"
    "      pad_width_mm: 3.50\n"
    "      outer_span_mm: 8.00\n"
    '      source: "Stackpole RHC series, page 2"\n'
)

# Synthetic identifiers only: the round-pad MPN and drawing name no real product.
_SYNTHETIC_ROUND_PAD_YAML = (
    "  - ref: R40\n"
    "    part: SYN-ROUND-PAD-2TERM\n"
    "    land_pattern:\n"
    "      pad_shape: circle\n"
    "      pad_depth_mm: 1.50\n"
    "      pad_width_mm: 1.50\n"
    "      outer_span_mm: 5.00\n"
    '      source: "Synthetic round-pad drawing, page 1"\n'
)


def _rhc2512_land_pattern_yaml(source: str) -> str:
    """Indent-4 ``land_pattern`` block for the Stackpole RHC2512 drawing."""
    return (
        "    land_pattern:\n"
        "      pad_shape: rect\n"
        "      pad_depth_mm: 3.00\n"
        "      pad_width_mm: 3.50\n"
        "      outer_span_mm: 8.00\n"
        f'      source: "{source}"\n'
    )


def _smd_chip_pad(
    number: str,
    x: float,
    y: float,
    w: float,
    h: float,
    *,
    shape: str = "rect",
    rotation: float = 0.0,
    side: str = "F",
) -> str:
    """Format one copper SMD pad S-expression."""
    at = f"{x} {y} {rotation}" if rotation else f"{x} {y}"
    rratio = " (roundrect_rratio 0.204082)" if shape == "roundrect" else ""
    layers = f'"{side}.Cu" "{side}.Paste" "{side}.Mask"'
    return (
        f'(pad "{number}" smd {shape} (at {at}) (size {w} {h})'
        f'{rratio} (layers {layers}) (net 0 ""))'
    )


def _stock_2512_pads(*, rotation: float = 0.0, side: str = "F") -> list[str]:
    """KiCad stock R_2512_6332Metric copper pads (1.225 x 3.35 mm, ±2.9625 mm)."""
    return [
        _smd_chip_pad(
            "1", -2.9625, 0.0, 1.225, 3.35, shape="roundrect", rotation=rotation, side=side
        ),
        _smd_chip_pad(
            "2", 2.9625, 0.0, 1.225, 3.35, shape="roundrect", rotation=rotation, side=side
        ),
    ]


def _stackpole_rhc2512_pads(
    *,
    rotation: float = 0.0,
    side: str = "F",
    pad1_shape: str = "rect",
    pad2_shape: str = "rect",
    pad_depth: float = 3.00,
    pad_width: float = 3.50,
    pitch: float = 5.00,
) -> list[str]:
    """Stackpole RHC2512 drawing copper pads (3.00 x 3.50 mm, 5.00 mm pitch, 8.00 mm outer)."""
    half = pitch / 2.0
    return [
        _smd_chip_pad(
            "1", -half, 0.0, pad_depth, pad_width, shape=pad1_shape, rotation=rotation, side=side
        ),
        _smd_chip_pad(
            "2", half, 0.0, pad_depth, pad_width, shape=pad2_shape, rotation=rotation, side=side
        ),
    ]


def _transverse_2512_pads(*, rotation: float = 0.0, side: str = "F") -> list[str]:
    """Stackpole RHC2512 copper pads stacked along local Y with no per-pad angle.

    ``size[0]`` (3.5 mm) is transverse to the terminal axis and ``size[1]``
    (3.0 mm) runs along it, so the pads only measure correctly when the two
    size operands are swapped.
    """
    sign = 1.0 if side == "B" else -1.0
    return [
        _smd_chip_pad("1", 0.0, sign * 2.5, 3.50, 3.00, rotation=rotation, side=side),
        _smd_chip_pad("2", 0.0, -sign * 2.5, 3.50, 3.00, rotation=rotation, side=side),
    ]


def _round_pad_pair(*, pad2_height: float = 1.50) -> list[str]:
    """Two 1.5 mm circular copper pads on a 3.5 mm pitch (5.00 mm outer span)."""
    return [
        _smd_chip_pad("1", -1.75, 0.0, 1.50, 1.50, shape="circle"),
        _smd_chip_pad("2", 1.75, 0.0, 1.50, pad2_height, shape="circle"),
    ]


_SOT23_LIB_ID = "Package_TO_SOT_SMD:SOT-23"


def _sot23_pads() -> list[str]:
    """Three copper SMD pads of a SOT-23 (a multi-pad part no drawing covers)."""
    return [
        _smd_chip_pad("1", -0.95, 1.1, 0.6, 0.7),
        _smd_chip_pad("2", 0.95, 1.1, 0.6, 0.7),
        _smd_chip_pad("3", 0.0, -1.1, 0.6, 0.7),
    ]


def _hybrid_tht_footprint(ref: str) -> dict:
    """A through-hole connector with two numbered pins beside three SMD shield pads."""
    return {
        "ref": ref,
        "lib_id": "Connector:USB_A",
        "attr": "through_hole",
        "pads": [
            _tht_pad_at("1", 1.0, 0.0),
            _tht_pad_at("2", 1.0, 2.5),
            _smd_chip_pad("S1", -4.0, 0.0, 1.2, 1.8),
            _smd_chip_pad("S2", 4.0, 0.0, 1.2, 1.8),
            _smd_chip_pad("S3", 0.0, 5.0, 1.2, 1.8),
        ],
    }


def _create_pcb_with_smd_footprints(
    directory: Path,
    footprints: list[dict],
    *,
    filename: str = "board.kicad_pcb",
    paste_layers: bool = False,
    version: int = 20240108,
    setup: str = "",
) -> Path:
    """Write a minimal valid PCB containing the specified SMD footprints.

    Each entry in *footprints* is a dict with keys:
    ``ref``, ``pads`` (list of pad s-expr strings), and optional
    ``lib_id`` (default ``Resistor_SMD:R_2512_6332Metric``),
    ``layer`` (default ``F.Cu``), ``rotation`` (default ``0``),
    ``attr`` (default ``smd``), ``value`` (default ``4k7``) and ``props``
    (ordered ``(name, value)`` pairs emitted as footprint properties
    after Reference and Value).

    ``paste_layers`` adds ``F.Paste``/``B.Paste`` to the layer table (a real
    KiCad board always lists them; the minimal table does not), ``version``
    sets the ``(version N)`` header and ``setup`` is raw text placed inside
    the board's ``(setup ...)`` block (Issue #11021).  A footprint dict's
    optional ``extra`` holds raw footprint-level tokens emitted after
    ``(attr ...)``.
    """
    fp_blocks = []
    for idx, spec in enumerate(footprints):
        ref = spec["ref"]
        lib_id = spec.get("lib_id", "Resistor_SMD:R_2512_6332Metric")
        layer = spec.get("layer", "F.Cu")
        rot = spec.get("rotation", 0.0)
        attr = spec.get("attr", "smd")
        value = spec.get("value", "4k7")
        at = f"{10 + idx * 15} 20 {rot}" if rot else f"{10 + idx * 15} 20"
        pad_lines = "\n    ".join(spec["pads"])
        prop_lines = "".join(
            f'    (property "{name}" "{prop_value}" (at 0 0) (layer "{layer[0]}.Fab"))\n'
            for name, prop_value in spec.get("props", ())
        )
        extra_lines = "".join(f"    ({line})\n" for line in spec.get("extra", ()))
        fp_blocks.append(
            f'  (footprint "{lib_id}" (layer "{layer}")\n'
            f"    (at {at})\n"
            f'    (property "Reference" "{ref}" (at 0 0) (layer "{layer[0]}.SilkS"))\n'
            f'    (property "Value" "{value}" (at 0 2) (layer "{layer[0]}.Fab"))\n'
            f"{prop_lines}"
            f"    (attr {attr})\n"
            f"{extra_lines}"
            f"    {pad_lines}\n"
            f"  )"
        )
    fp_block = "\n".join(fp_blocks)
    paste_block = '    (35 "F.Paste" user)\n    (36 "B.Paste" user)\n' if paste_layers else ""
    setup_block = f"  (setup\n{setup}  )\n" if setup else ""
    content = f"""(kicad_pcb (version {version}) (generator "test")
  (general (thickness 1.6))
  (layers
    (0 "F.Cu" signal)
    (31 "B.Cu" signal)
{paste_block}    (44 "Edge.Cuts" user)
  )
  (net 0 "")
  (gr_line (start 0 0) (end 80 0) (layer "Edge.Cuts") (width 0.1))
  (gr_line (start 80 0) (end 80 50) (layer "Edge.Cuts") (width 0.1))
  (gr_line (start 80 50) (end 0 50) (layer "Edge.Cuts") (width 0.1))
  (gr_line (start 0 50) (end 0 0) (layer "Edge.Cuts") (width 0.1))
{setup_block}{fp_block}
)
"""
    pcb_path = directory / filename
    pcb_path.write_text(content)
    return pcb_path


def _run_smd_land_pattern(pcb_path: Path, *, manufacturer: str = "jlcpcb"):
    checker = PreflightChecker(
        pcb_path=pcb_path,
        manufacturer=manufacturer,
        config=PreflightConfig(skip_drc=True, skip_erc=True),
    )
    results = checker.run_all()
    result = _find_result(results, "assembly_smd_land_pattern")
    assert result is not None, "assembly_smd_land_pattern result missing from run_all()"
    return result


class TestPreflightSmdLandPattern:
    """MPN-specific two-terminal SMD land-pattern checks (Issue #10505)."""

    @pytest.mark.parametrize("selector", ["R40,R42", "R40,R42,"])
    def test_discrete_reference_group_assigns_only_the_listed_lands(self, tmp_path, selector):
        pcb = _create_pcb_with_smd_footprints(
            tmp_path,
            [{"ref": ref, "pads": _stackpole_rhc2512_pads()} for ref in ("R40", "R41", "R42")],
        )
        _write_lead_spec(tmp_path, _STACKPOLE_RHC2512_YAML.replace("R40-R41", selector))
        result = _run_smd_land_pattern(pcb)
        assert {c["reference"]: c["status"] for c in result.data["components"]} == {
            "R40": "pass",
            "R41": "unassessed",
            "R42": "pass",
        }

    def test_stock_2512_fails_and_is_invariant_to_rotation_and_back_flip(self, tmp_path):
        """Stock KiCad R_2512_6332Metric fails Stackpole RHC2512FT4K70 at 0, 90 and B.Cu."""
        pcb = _create_pcb_with_smd_footprints(
            tmp_path,
            [
                {
                    "ref": "R40",
                    "layer": "F.Cu",
                    "rotation": 0,
                    "pads": _stock_2512_pads(rotation=0, side="F"),
                },
                {
                    "ref": "R41",
                    "layer": "B.Cu",
                    "rotation": 90,
                    "pads": _stock_2512_pads(rotation=90, side="B"),
                },
            ],
        )
        _write_lead_spec(tmp_path, _STACKPOLE_RHC2512_YAML)
        before_bytes = pcb.read_bytes()

        result = _run_smd_land_pattern(pcb)

        assert pcb.read_bytes() == before_bytes
        assert result.status == "FAIL"
        by_ref = {c["reference"]: c for c in result.data["components"]}
        assert set(by_ref) == {"R40", "R41"}
        for ref in ("R40", "R41"):
            finding = by_ref[ref]
            assert finding["mpn"] == "RHC2512FT4K70"
            assert finding["source"] == "Stackpole RHC series, page 2"
            assert finding["status"] == "fail"
            assert finding["expected"] == {
                "pad_shape": "rect",
                "pad_depth_mm": pytest.approx(3.0),
                "pad_width_mm": pytest.approx(3.5),
                "pitch_mm": pytest.approx(5.0),
                "outer_span_mm": pytest.approx(8.0),
                "source": "Stackpole RHC series, page 2",
            }
            assert finding["measured"] == {
                "pads": [
                    {
                        "pad": "1",
                        "shape": "roundrect",
                        "depth_mm": pytest.approx(1.225),
                        "width_mm": pytest.approx(3.35),
                    },
                    {
                        "pad": "2",
                        "shape": "roundrect",
                        "depth_mm": pytest.approx(1.225),
                        "width_mm": pytest.approx(3.35),
                    },
                ],
                "pitch_mm": pytest.approx(5.925),
                "outer_span_mm": pytest.approx(7.150),
            }
            assert set(finding["mismatched_fields"]) == {
                "pad 1 shape",
                "pad 1 depth_mm",
                "pad 1 width_mm",
                "pad 2 shape",
                "pad 2 depth_mm",
                "pad 2 width_mm",
                "pitch_mm",
                "outer_span_mm",
            }
        # Same physical pattern yields identical measurements after rotation and flip
        assert by_ref["R40"]["measured"] == by_ref["R41"]["measured"]
        assert by_ref["R40"]["mismatched_fields"] == by_ref["R41"]["mismatched_fields"]
        assert "R40 [RHC2512FT4K70]" in result.details
        assert "Stackpole RHC series, page 2" in result.details

    @pytest.mark.parametrize(
        ("layer", "rotation"),
        [("F.Cu", 0), ("F.Cu", 90), ("B.Cu", 0), ("B.Cu", 90)],
    )
    def test_stackpole_drawing_passes_across_orientations_and_sides(
        self, tmp_path, layer, rotation
    ):
        """Stackpole drawing pads pass identically at 0/90 deg on F.Cu and B.Cu."""
        side = layer[0]
        pcb = _create_pcb_with_smd_footprints(
            tmp_path,
            [
                {
                    "ref": "R40",
                    "layer": layer,
                    "rotation": rotation,
                    "pads": _stackpole_rhc2512_pads(rotation=rotation, side=side),
                },
                {
                    "ref": "R41",
                    "layer": "F.Cu",
                    "rotation": 0,
                    "pads": _stackpole_rhc2512_pads(rotation=0, side="F"),
                },
            ],
        )
        _write_lead_spec(tmp_path, _STACKPOLE_RHC2512_YAML)

        result = _run_smd_land_pattern(pcb)

        assert result.status == "OK"
        by_ref = {c["reference"]: c for c in result.data["components"]}
        assert by_ref["R40"]["status"] == "pass"
        assert by_ref["R41"]["status"] == "pass"
        assert by_ref["R40"]["mismatched_fields"] == []
        assert by_ref["R40"]["measured"] == by_ref["R41"]["measured"]
        assert by_ref["R40"]["measured"]["pitch_mm"] == pytest.approx(5.0)
        assert by_ref["R40"]["measured"]["outer_span_mm"] == pytest.approx(8.0)

    def test_vertical_local_pads_with_pad_angle_invariant_after_back_flip(self, tmp_path):
        """Vertically-authored pads with non-zero local angles match after B.Cu flip + rotation."""
        # Front at 0 deg: pads along Y at (0, -2.5) and (0, +2.5), each pad rotated 90 deg
        # so its size[0]=3.00 aligns with Y (terminal axis) and size[1]=3.50 with X.
        front_pads = [
            _smd_chip_pad("1", 0.0, -2.5, 3.00, 3.50, shape="rect", rotation=90.0, side="F"),
            _smd_chip_pad("2", 0.0, 2.5, 3.00, 3.50, shape="rect", rotation=90.0, side="F"),
        ]
        # Flipped to B.Cu (y negated, local angle -> -90) and footprint rotated +90 deg
        # (board-absolute pad angle = -90 + 90 = 0 deg).
        back_rot90_pads = [
            _smd_chip_pad("1", 0.0, 2.5, 3.00, 3.50, shape="rect", rotation=0.0, side="B"),
            _smd_chip_pad("2", 0.0, -2.5, 3.00, 3.50, shape="rect", rotation=0.0, side="B"),
        ]
        pcb = _create_pcb_with_smd_footprints(
            tmp_path,
            [
                {"ref": "R40", "layer": "F.Cu", "rotation": 0, "pads": front_pads},
                {"ref": "R41", "layer": "B.Cu", "rotation": 90, "pads": back_rot90_pads},
            ],
        )
        _write_lead_spec(tmp_path, _STACKPOLE_RHC2512_YAML)

        result = _run_smd_land_pattern(pcb)

        assert result.status == "OK"
        by_ref = {c["reference"]: c for c in result.data["components"]}
        assert by_ref["R40"]["measured"] == by_ref["R41"]["measured"]
        assert by_ref["R40"]["status"] == "pass"
        assert by_ref["R41"]["status"] == "pass"

    def test_single_pad_shape_mismatch_and_unassessed_siblings(self, tmp_path):
        """One rounded pad flags only that pad's shape; sibling unassessed parts preserve findings."""
        from kicad_tools.export.assembly import AssemblyConfig, AssemblyPackage

        pcb = _create_pcb_with_smd_footprints(
            tmp_path,
            [
                {
                    "ref": "R40",
                    "pads": _stackpole_rhc2512_pads(pad1_shape="rect", pad2_shape="roundrect"),
                },
                {
                    # Another 2512 MPN in the same family, no drawing declared.
                    "ref": "R42",
                    "pads": _stock_2512_pads(),
                },
                {
                    # Source-less land_pattern declaration.
                    "ref": "R43",
                    "pads": _stock_2512_pads(),
                },
                {
                    # Missing MPN (no bom_entries row at all).
                    "ref": "R44",
                    "pads": _stock_2512_pads(),
                },
            ],
        )
        _write_lead_spec(
            tmp_path,
            "  - ref: R40\n"
            "    part: RHC2512FT4K70\n"
            "    land_pattern:\n"
            "      pad_shape: rect\n"
            "      pad_depth_mm: 3.00\n"
            "      pad_width_mm: 3.50\n"
            "      outer_span_mm: 8.00\n"
            '      source: "Stackpole RHC series, page 2"\n'
            "  - ref: R42\n"
            "    part: RHC2512FT10K0\n"
            "  - ref: R43\n"
            "    part: CRCW25124K70FKEG\n"
            "    lcsc: C54321\n"
            "    land_pattern:\n"
            "      pad_shape: rect\n"
            "      pad_depth_mm: 3.00\n"
            "      pad_width_mm: 3.50\n"
            "      outer_span_mm: 8.00\n",
        )

        result = _run_smd_land_pattern(pcb)

        assert result.status == "FAIL"
        by_ref = {c["reference"]: c for c in result.data["components"]}

        # R40: only pad 2 shape mismatches; dimensions and pad 1 match
        r40 = by_ref["R40"]
        assert r40["status"] == "fail"
        assert r40["mismatched_fields"] == ["pad 2 shape"]

        # R42: same 2512 footprint and RHC2512 family name, different exact MPN -> unassessed
        r42 = by_ref["R42"]
        assert r42["status"] == "unassessed"
        assert r42["mpn"] == "RHC2512FT10K0"
        assert "RHC2512FT10K0" in r42["reason"]
        assert r42["measured"] is not None

        # R43: source-less declaration -> unassessed with source reason, MPN retained
        r43 = by_ref["R43"]
        assert r43["status"] == "unassessed"
        assert r43["mpn"] == "CRCW25124K70FKEG"
        assert "source" in r43["reason"].lower()

        # R44: no BOM assignment -> unassessed with missing MPN reason
        r44 = by_ref["R44"]
        assert r44["status"] == "unassessed"
        assert r44["mpn"] is None
        assert "bom_entries" in r44["reason"]

        # Invalid land_pattern on R43 must not break BOM export assignment
        package = AssemblyPackage(
            pcb_path=pcb,
            schematic_path=None,
            config=AssemblyConfig(bom_source="pcb", auto_lcsc=False),
        )
        exported = package.export(tmp_path / "assembly")
        with exported.bom_path.open(newline="", encoding="utf-8-sig") as bom:
            assignments = {row["Designator"]: row["LCSC Part #"] for row in csv.DictReader(bom)}
        assert assignments["R43"] == "C54321"

    def test_blank_mpn_unassessed(self, tmp_path):
        """A BOM entry with a blank MPN cannot claim verification even with a pattern."""
        pcb = _create_pcb_with_smd_footprints(
            tmp_path,
            [{"ref": "R40", "pads": _stackpole_rhc2512_pads()}],
        )
        _write_lead_spec(
            tmp_path,
            "  - ref: R40\n"
            '    part: ""\n'
            "    land_pattern:\n"
            "      pad_shape: rect\n"
            "      pad_depth_mm: 3.00\n"
            "      pad_width_mm: 3.50\n"
            "      outer_span_mm: 8.00\n"
            '      source: "Stackpole RHC series, page 2"\n',
        )

        result = _run_smd_land_pattern(pcb)

        assert result.status == "WARN"
        (finding,) = result.data["components"]
        assert finding["status"] == "unassessed"
        assert finding["mpn"] is None
        assert "MPN" in finding["reason"]

    def test_unusable_geometry_reports_specific_unassessed_reason(self, tmp_path):
        """Skewed pads, unsupported shapes and coincident centers report unassessed."""
        pcb = _create_pcb_with_smd_footprints(
            tmp_path,
            [
                {
                    "ref": "R40",
                    "pads": [
                        _smd_chip_pad("1", -2.5, 0.0, 3.0, 3.5, shape="custom"),
                        _smd_chip_pad("2", 2.5, 0.0, 3.0, 3.5, shape="rect"),
                    ],
                },
                {
                    "ref": "R41",
                    "pads": [
                        _smd_chip_pad("1", -2.5, 0.0, 3.0, 3.5, shape="rect", rotation=30.0),
                        _smd_chip_pad("2", 2.5, 0.0, 3.0, 3.5, shape="rect", rotation=0.0),
                    ],
                },
            ],
        )
        _write_lead_spec(tmp_path, _STACKPOLE_RHC2512_YAML)

        result = _run_smd_land_pattern(pcb)

        assert result.status == "WARN"
        by_ref = {c["reference"]: c for c in result.data["components"]}
        assert by_ref["R40"]["status"] == "unassessed"
        assert "custom" in by_ref["R40"]["reason"]
        assert by_ref["R41"]["status"] == "unassessed"
        assert "axis-aligned" in by_ref["R41"]["reason"]

    def test_dnp_tht_and_multi_terminal_footprints_excluded(self, tmp_path):
        """DNP, through-hole and >2-terminal SMD parts do not create chip findings.

        Excluded multi-pad parts also stay out of the land-coverage list: it
        names the undeclared multi-pad SMD part and nothing else (Issue #11242).
        """
        pcb = _create_pcb_with_smd_footprints(
            tmp_path,
            [
                {"ref": "R40", "attr": "smd dnp", "pads": _stock_2512_pads()},
                {"ref": "Q1", "lib_id": _SOT23_LIB_ID, "pads": _sot23_pads()},
                {"ref": "Q2", "lib_id": _SOT23_LIB_ID, "attr": "smd dnp", "pads": _sot23_pads()},
                {
                    "ref": "Q3",
                    "lib_id": _SOT23_LIB_ID,
                    "attr": "smd board_only",
                    "pads": _sot23_pads(),
                },
                {
                    "ref": "Q4",
                    "lib_id": _SOT23_LIB_ID,
                    "attr": "smd exclude_from_bom",
                    "pads": _sot23_pads(),
                },
                {
                    "ref": "J1",
                    "lib_id": "Connector_PinHeader:PinHeader_1x02",
                    "attr": "through_hole",
                    "pads": [_tht_pad("1", 1.0), _tht_pad("2", 1.0)],
                },
                _hybrid_tht_footprint("J2"),
            ],
        )
        _write_lead_spec(tmp_path, _STACKPOLE_RHC2512_YAML)

        result = _run_smd_land_pattern(pcb)

        assert result.status == "OK"
        assert result.data["components"] == []
        assert result.data["undeclared_multi_pad_references"] == ["Q1"]
        assert (
            result.message == "No SMD land patterns assessed. "
            "1 multi-pad SMD component(s) had no applicable land-pattern declaration"
        )

    @pytest.mark.parametrize(
        "footprint",
        [
            pytest.param(
                {"ref": "Q1", "lib_id": _SOT23_LIB_ID, "attr": "smd dnp", "pads": _sot23_pads()},
                id="dnp",
            ),
            pytest.param(
                {
                    "ref": "Q2",
                    "lib_id": _SOT23_LIB_ID,
                    "attr": "smd board_only",
                    "pads": _sot23_pads(),
                },
                id="board_only",
            ),
            pytest.param(
                {
                    "ref": "Q3",
                    "lib_id": _SOT23_LIB_ID,
                    "attr": "smd exclude_from_bom",
                    "pads": _sot23_pads(),
                },
                id="exclude_from_bom",
            ),
            pytest.param(_hybrid_tht_footprint("J1"), id="through_hole"),
        ],
    )
    def test_excluded_multi_pad_footprint_adds_no_land_coverage_entry(self, tmp_path, footprint):
        """An excluded multi-pad part on its own leaves the coverage list key absent."""
        pcb = _create_pcb_with_smd_footprints(tmp_path, [footprint])
        _write_lead_spec(tmp_path, _STACKPOLE_RHC2512_YAML)

        result = _run_smd_land_pattern(pcb)

        assert result.status == "OK"
        assert result.data["components"] == []
        assert "undeclared_multi_pad_references" not in result.data
        assert (
            result.message
            == "No populated two-terminal SMD chips; SMD land-pattern check not applicable"
        )

    @pytest.mark.parametrize(("delta", "expected_status"), [(0.001, "pass"), (0.002, "fail")])
    def test_numerical_comparison_precision_boundary(self, tmp_path, delta, expected_status):
        """Comparison tolerance is +/-0.001 mm: 1 um passes, 2 um fails."""
        pcb = _create_pcb_with_smd_footprints(
            tmp_path,
            [
                {
                    "ref": "R40",
                    "pads": _stackpole_rhc2512_pads(pad_width=3.50 + delta),
                }
            ],
        )
        _write_lead_spec(tmp_path, _STACKPOLE_RHC2512_YAML)

        result = _run_smd_land_pattern(pcb)

        assert result.data["tolerance_mm"] == pytest.approx(0.001)
        (finding,) = result.data["components"]
        assert finding["status"] == expected_status

    def test_strict_export_blocked_and_pcb_stays_byte_identical(self, tmp_path, monkeypatch):
        """A confirmed SMD land-pattern mismatch blocks strict export without modifying the PCB."""
        from kicad_tools.export import assembly
        from kicad_tools.export.manufacturing import ManufacturingConfig, ManufacturingPackage

        project_dir = tmp_path / "project"
        project_dir.mkdir()
        pcb = _create_pcb_with_smd_footprints(
            project_dir,
            [
                {"ref": "R40", "pads": _stock_2512_pads()},
                {"ref": "R41", "rotation": 90, "pads": _stock_2512_pads(rotation=90)},
            ],
        )
        _write_lead_spec(project_dir, _STACKPOLE_RHC2512_YAML)
        (project_dir / "board.kicad_sch").write_text(
            '(kicad_sch (version 20231120) (generator "eeschema"))'
        )
        (project_dir / "board.kicad_pro").write_text("{}")

        original_bytes = pcb.read_bytes()

        def fake_export(self, output_dir=None):
            od = Path(output_dir) if output_dir else self.config.output_dir
            od.mkdir(parents=True, exist_ok=True)
            return assembly.AssemblyPackageResult(output_dir=od)

        monkeypatch.setattr(assembly.AssemblyPackage, "export", fake_export)

        config = ManufacturingConfig(
            include_report=False,
            strict_preflight=True,
            preflight=PreflightConfig(skip_drc=True, skip_erc=True),
        )
        pkg = ManufacturingPackage(
            pcb_path=pcb,
            manufacturer="jlcpcb",
            config=config,
        )
        result = pkg.export(tmp_path / "output")

        assert not result.success
        assert any("assembly_smd_land_pattern" in e for e in result.errors)
        smd = [pr for pr in result.preflight_results if pr.name == "assembly_smd_land_pattern"]
        assert smd and smd[0].status == "FAIL"
        json.dumps(smd[0].to_dict())
        assert pcb.read_bytes() == original_bytes

    @pytest.mark.parametrize("no_spec", [False, True])
    def test_export_spec_selection(self, tmp_path, no_spec):
        """SMD land-pattern check honors explicit --spec and --no-spec selection."""
        from kicad_tools.cli.export_cmd import build_manufacturing_config
        from kicad_tools.export.manufacturing import ManufacturingPackage

        pcb = _create_pcb_with_smd_footprints(
            tmp_path, [{"ref": "R40", "pads": _stock_2512_pads()}]
        )
        _write_lead_spec(
            tmp_path,
            "  - ref: R40\n    part: OTHER\n",
        )
        variant = tmp_path / "variant"
        variant.mkdir()
        selected = _write_lead_spec(variant, _STACKPOLE_RHC2512_YAML)
        config = build_manufacturing_config(
            output_dir=tmp_path,
            spec_path=selected,
            no_spec=no_spec,
            strict_preflight=True,
            skip_drc=True,
            skip_erc=True,
        )
        results = ManufacturingPackage(pcb_path=pcb, config=config)._run_preflight()
        result = _find_result(results, "assembly_smd_land_pattern")
        assert result is not None
        (comp,) = result.data["components"]
        if no_spec:
            assert result.status == "WARN"
            assert comp["status"] == "unassessed" and comp["mpn"] is None
        else:
            assert result.status == "FAIL"
            assert comp["mpn"] == "RHC2512FT4K70"

    def test_asymmetric_single_pad_depth_flags_only_offending_pad_and_outer_span(self, tmp_path):
        """Changing only pad 1 depth flags pad 1 depth_mm and outer_span_mm, not pad 2 or pitch."""
        pcb = _create_pcb_with_smd_footprints(
            tmp_path,
            [
                {
                    "ref": "R40",
                    "pads": [
                        _smd_chip_pad("1", -2.5, 0.0, 2.00, 3.50, shape="rect"),
                        _smd_chip_pad("2", 2.5, 0.0, 3.00, 3.50, shape="rect"),
                    ],
                }
            ],
        )
        _write_lead_spec(tmp_path, _STACKPOLE_RHC2512_YAML)

        result = _run_smd_land_pattern(pcb)

        assert result.status == "FAIL"
        (finding,) = result.data["components"]
        assert finding["mismatched_fields"] == ["pad 1 depth_mm", "outer_span_mm"]
        assert finding["measured"]["pitch_mm"] == pytest.approx(5.0)
        assert finding["measured"]["outer_span_mm"] == pytest.approx(7.5)

    @pytest.mark.parametrize(
        ("layer", "rotation"),
        [("F.Cu", 0), ("F.Cu", 90), ("B.Cu", 0), ("B.Cu", 90)],
    )
    def test_vertical_pads_without_per_pad_angle_swap_depth_and_width(
        self, tmp_path, layer, rotation
    ):
        """Pads stacked along local Y with no per-pad angle take depth from ``size[1]``."""
        pcb = _create_pcb_with_smd_footprints(
            tmp_path,
            [
                {
                    "ref": "R40",
                    "layer": layer,
                    "rotation": rotation,
                    "pads": _transverse_2512_pads(rotation=rotation, side=layer[0]),
                }
            ],
        )
        _write_lead_spec(tmp_path, _STACKPOLE_RHC2512_YAML)

        result = _run_smd_land_pattern(pcb)

        assert result.status == "OK"
        (finding,) = result.data["components"]
        assert finding["reference"] == "R40"
        assert finding["status"] == "pass"
        assert finding["mismatched_fields"] == []
        assert finding["measured"] == {
            "pads": [
                {
                    "pad": "1",
                    "shape": "rect",
                    "depth_mm": pytest.approx(3.0),
                    "width_mm": pytest.approx(3.5),
                },
                {
                    "pad": "2",
                    "shape": "rect",
                    "depth_mm": pytest.approx(3.0),
                    "width_mm": pytest.approx(3.5),
                },
            ],
            "pitch_mm": pytest.approx(5.0),
            "outer_span_mm": pytest.approx(8.0),
        }

    def test_circle_pads_with_equal_axes_pass(self, tmp_path):
        """Equal-axis circle pads measure depth equal to width and pass a circle declaration."""
        pcb = _create_pcb_with_smd_footprints(tmp_path, [{"ref": "R40", "pads": _round_pad_pair()}])
        _write_lead_spec(tmp_path, _SYNTHETIC_ROUND_PAD_YAML)

        result = _run_smd_land_pattern(pcb)

        assert result.status == "OK"
        (finding,) = result.data["components"]
        assert finding["status"] == "pass"
        assert finding["mismatched_fields"] == []
        assert finding["expected"]["pad_shape"] == "circle"
        assert finding["measured"] == {
            "pads": [
                {
                    "pad": "1",
                    "shape": "circle",
                    "depth_mm": pytest.approx(1.5),
                    "width_mm": pytest.approx(1.5),
                },
                {
                    "pad": "2",
                    "shape": "circle",
                    "depth_mm": pytest.approx(1.5),
                    "width_mm": pytest.approx(1.5),
                },
            ],
            "pitch_mm": pytest.approx(3.5),
            "outer_span_mm": pytest.approx(5.0),
        }
        assert "expected circle 1.500 x 1.500 mm" in result.details

    def test_circle_pad_with_unequal_axes_unassessed(self, tmp_path):
        """A circular pad whose axes differ by more than 0.001 mm is unassessed, naming the pad."""
        pcb = _create_pcb_with_smd_footprints(
            tmp_path, [{"ref": "R40", "pads": _round_pad_pair(pad2_height=1.502)}]
        )
        _write_lead_spec(tmp_path, _SYNTHETIC_ROUND_PAD_YAML)

        result = _run_smd_land_pattern(pcb)

        assert result.status == "WARN"
        (finding,) = result.data["components"]
        assert finding["reference"] == "R40"
        assert finding["status"] == "unassessed"
        assert finding["reason"] == "circular pad 2 has unequal axes (1.500 x 1.502 mm)"
        assert finding["measured"] is None
        assert finding["expected"]["pad_shape"] == "circle"
        assert (
            "R40 [SYN-ROUND-PAD-2TERM]: unassessed: "
            "circular pad 2 has unequal axes (1.500 x 1.502 mm)"
        ) in result.details

    def test_circle_pad_axis_difference_within_tolerance_is_measured(self, tmp_path):
        """A circular pad whose axes differ by exactly 0.001 mm stays inside the tolerance."""
        pcb = _create_pcb_with_smd_footprints(
            tmp_path, [{"ref": "R40", "pads": _round_pad_pair(pad2_height=1.501)}]
        )
        _write_lead_spec(tmp_path, _SYNTHETIC_ROUND_PAD_YAML)

        result = _run_smd_land_pattern(pcb)

        assert result.status == "OK"
        (finding,) = result.data["components"]
        assert finding["status"] == "pass"
        assert finding["mismatched_fields"] == []

    def test_same_mpn_row_without_declaration_borrows_sole_declaration(self, tmp_path):
        """A row sharing an exact MPN with one declaring row is assessed against that drawing."""
        pcb = _create_pcb_with_smd_footprints(
            tmp_path,
            [
                {"ref": "R40", "pads": _stackpole_rhc2512_pads()},
                {"ref": "R41", "pads": _stackpole_rhc2512_pads()},
                {"ref": "R42", "pads": _stock_2512_pads()},
            ],
        )
        _write_lead_spec(
            tmp_path,
            "  - ref: R40\n"
            "    part: RHC2512FT4K70\n"
            + _rhc2512_land_pattern_yaml("Stackpole RHC series, page 2")
            + "  - ref: R41-R42\n"
            "    part: RHC2512FT4K70\n",
        )

        result = _run_smd_land_pattern(pcb)

        assert result.status == "FAIL"
        by_ref = {c["reference"]: c for c in result.data["components"]}
        assert by_ref["R40"]["status"] == "pass"

        # R41 declares nothing: it borrows R40's drawing and passes against it.
        r41 = by_ref["R41"]
        assert r41["status"] == "pass"
        assert r41["mpn"] == "RHC2512FT4K70"
        assert r41["source"] == "Stackpole RHC series, page 2"
        assert r41["expected"] == by_ref["R40"]["expected"]

        # R42 borrows the same drawing, so stock KiCad copper fails against it.
        r42 = by_ref["R42"]
        assert r42["status"] == "fail"
        assert r42["source"] == "Stackpole RHC series, page 2"
        assert r42["expected"] == by_ref["R40"]["expected"]
        assert "pad 1 depth_mm" in r42["mismatched_fields"]

        assert "R41 [RHC2512FT4K70]: pass per 'Stackpole RHC series, page 2'" in result.details

    def test_inherited_drawing_keeps_wrong_pad_count_in_report(self, tmp_path):
        """Every placement of the reviewed MPN is covered even when a pad is missing."""
        pads = _stackpole_rhc2512_pads()
        pcb = _create_pcb_with_smd_footprints(
            tmp_path, [{"ref": "R40", "pads": pads}, {"ref": "R41", "pads": pads[:1]}]
        )
        _write_lead_spec(
            tmp_path,
            "  - ref: R40\n    part: RHC2512FT4K70\n"
            + _rhc2512_land_pattern_yaml("Stackpole RHC series, page 2")
            + "  - ref: R41\n    part: RHC2512FT4K70\n",
        )

        result = _run_smd_land_pattern(pcb)

        assert result.status == "WARN"
        findings = {row["reference"]: row for row in result.data["components"]}
        assert findings["R40"]["status"] == "pass"
        assert findings["R41"]["status"] == "unassessed"
        assert "expected 2 copper SMD pads, found 1" in findings["R41"]["reason"]

    def test_direct_declaration_with_one_pad_reports_the_inherited_reason(self, tmp_path):
        """A directly declared drawing and an inherited one report a missing pad identically."""
        pads = _stackpole_rhc2512_pads()
        pcb = _create_pcb_with_smd_footprints(
            tmp_path,
            [{"ref": "R40", "pads": pads[:1]}, {"ref": "R41", "pads": pads[:1]}],
        )
        _write_lead_spec(
            tmp_path,
            "  - ref: R40\n    part: RHC2512FT4K70\n"
            + _rhc2512_land_pattern_yaml("Stackpole RHC series, page 2")
            + "  - ref: R41\n    part: RHC2512FT4K70\n",
        )

        result = _run_smd_land_pattern(pcb)

        assert result.status == "WARN"
        findings = {row["reference"]: row for row in result.data["components"]}
        assert set(findings) == {"R40", "R41"}

        # R40 declares the drawing itself and R41 inherits it: both are reported
        # with the same pad-count reason and the same named drawing.
        r40, r41 = findings["R40"], findings["R41"]
        expected_reason = (
            "expected 2 copper SMD pads, found 1; only two-terminal SMD chips are assessed"
        )
        for finding in (r40, r41):
            assert finding["mpn"] == "RHC2512FT4K70"
            assert finding["status"] == "unassessed"
            assert finding["reason"] == expected_reason
            assert finding["source"] == "Stackpole RHC series, page 2"
            assert finding["expected"]["pad_shape"] == "rect"
            assert finding["measured"] is None
        assert r40["expected"] == r41["expected"]
        assert f"R40 [RHC2512FT4K70]: unassessed: {expected_reason}" in result.details

    def test_one_pad_placement_without_any_declaration_stays_skipped(self, tmp_path):
        """The pad-count report needs an applicable drawing; an undeclared part is still skipped."""
        pcb = _create_pcb_with_smd_footprints(
            tmp_path, [{"ref": "R40", "pads": _stackpole_rhc2512_pads()[:1]}]
        )
        _write_lead_spec(tmp_path, "  - ref: R40\n    part: RHC2512FT10K0\n")

        result = _run_smd_land_pattern(pcb)

        assert result.status == "OK"
        assert result.data["components"] == []

    def test_inherited_drawing_with_zero_copper_pads_is_unassessed(self, tmp_path):
        """A placement of the reviewed MPN with no copper at all is reported, not skipped."""
        pcb = _create_pcb_with_smd_footprints(
            tmp_path,
            [
                {"ref": "R40", "pads": _stackpole_rhc2512_pads()},
                {"ref": "R41", "pads": []},
            ],
        )
        _write_lead_spec(
            tmp_path,
            "  - ref: R40\n    part: RHC2512FT4K70\n"
            + _rhc2512_land_pattern_yaml("Stackpole RHC series, page 2")
            + "  - ref: R41\n    part: RHC2512FT4K70\n",
        )

        result = _run_smd_land_pattern(pcb)

        assert result.status == "WARN"
        findings = {row["reference"]: row for row in result.data["components"]}
        assert findings["R40"]["status"] == "pass"
        r41 = findings["R41"]
        assert r41["mpn"] == "RHC2512FT4K70"
        assert r41["status"] == "unassessed"
        assert (
            r41["reason"]
            == "expected 2 copper SMD pads, found 0; only two-terminal SMD chips are assessed"
        )
        assert r41["source"] == "Stackpole RHC series, page 2"
        assert r41["measured"] is None

    def test_same_mpn_conflicting_declarations_leave_undeclared_row_unassessed(self, tmp_path):
        """Same geometry with different source text conflicts for an undeclared third row."""
        pcb = _create_pcb_with_smd_footprints(
            tmp_path,
            [
                {"ref": "R40", "pads": _stackpole_rhc2512_pads()},
                {"ref": "R41", "pads": _stackpole_rhc2512_pads()},
                {"ref": "R42", "pads": _stackpole_rhc2512_pads()},
            ],
        )
        _write_lead_spec(
            tmp_path,
            "  - ref: R40\n"
            "    part: RHC2512FT4K70\n"
            + _rhc2512_land_pattern_yaml("Stackpole RHC series, page 2")
            + "  - ref: R41\n"
            "    part: RHC2512FT4K70\n"
            + _rhc2512_land_pattern_yaml("Stackpole RHC series, p. 2")
            + "  - ref: R42\n"
            "    part: RHC2512FT4K70\n",
        )

        result = _run_smd_land_pattern(pcb)

        assert result.status == "WARN"
        assert result.data["summary"] == {
            "components": 3,
            "passed": 2,
            "failed": 0,
            "unassessed": 1,
        }
        by_ref = {c["reference"]: c for c in result.data["components"]}

        # Each declaring row is assessed against its own declaration.
        assert by_ref["R40"]["status"] == "pass"
        assert by_ref["R40"]["source"] == "Stackpole RHC series, page 2"
        assert by_ref["R41"]["status"] == "pass"
        assert by_ref["R41"]["source"] == "Stackpole RHC series, p. 2"

        # The undeclared row cannot choose between the two declarations.
        r42 = by_ref["R42"]
        assert r42["mpn"] == "RHC2512FT4K70"
        assert r42["status"] == "unassessed"
        assert r42["reason"] == "conflicting SMD land-pattern declarations for MPN RHC2512FT4K70"
        assert r42["source"] is None
        assert r42["expected"] is None
        assert r42["measured"] is not None
        assert (
            "R42 [RHC2512FT4K70]: unassessed: "
            "conflicting SMD land-pattern declarations for MPN RHC2512FT4K70"
        ) in result.details

    def test_same_mpn_conflicting_declarations_report_undeclared_row_missing_a_pad(self, tmp_path):
        """An undeclared row with a missing pad is reported with both the conflict and pad-count reasons."""
        pads = _stackpole_rhc2512_pads()
        pcb = _create_pcb_with_smd_footprints(
            tmp_path,
            [
                {"ref": "R40", "pads": pads},
                {"ref": "R41", "pads": pads},
                {"ref": "R42", "pads": pads[:1]},
            ],
        )
        _write_lead_spec(
            tmp_path,
            "  - ref: R40\n"
            "    part: RHC2512FT4K70\n"
            + _rhc2512_land_pattern_yaml("Stackpole RHC series, page 2")
            + "  - ref: R41\n"
            "    part: RHC2512FT4K70\n"
            + _rhc2512_land_pattern_yaml("Stackpole RHC series, p. 2")
            + "  - ref: R42\n"
            "    part: RHC2512FT4K70\n",
        )

        result = _run_smd_land_pattern(pcb)

        assert result.status == "WARN"
        assert result.data["summary"] == {
            "components": 3,
            "passed": 2,
            "failed": 0,
            "unassessed": 1,
        }
        by_ref = {c["reference"]: c for c in result.data["components"]}
        assert by_ref["R40"]["status"] == "pass"
        assert by_ref["R41"]["status"] == "pass"

        # R42 is reported rather than skipped, and names both reasons.
        expected_reason = (
            "conflicting SMD land-pattern declarations for MPN RHC2512FT4K70; "
            "expected 2 copper SMD pads, found 1; only two-terminal SMD chips are assessed"
        )
        r42 = by_ref["R42"]
        assert r42["mpn"] == "RHC2512FT4K70"
        assert r42["status"] == "unassessed"
        assert r42["reason"] == expected_reason
        assert r42["source"] is None
        assert r42["expected"] is None
        assert r42["measured"] is None
        assert f"R42 [RHC2512FT4K70]: unassessed: {expected_reason}" in result.details

    @pytest.mark.parametrize(
        ("pads", "expected_reason"),
        [
            pytest.param(
                [
                    _smd_chip_pad("1", -0.95, 1.1, 0.6, 0.7),
                    _smd_chip_pad("2", 0.95, 1.1, 0.6, 0.7),
                    _smd_chip_pad("3", 0.0, -1.1, 0.6, 0.7),
                ],
                "expected 2 copper SMD pads, found 3; only two-terminal SMD chips are assessed",
                id="three-pads",
            ),
            pytest.param(
                [
                    _smd_chip_pad("1", -2.5, 0.0, 3.0, 3.5, side="F"),
                    _smd_chip_pad("2", 2.5, 0.0, 3.0, 3.5, side="B"),
                ],
                "copper SMD pads 1 (F.Cu) and 2 (B.Cu) are on different copper layers",
                id="different-copper-layers",
            ),
            pytest.param(
                [
                    _smd_chip_pad("1", -2.5, 0.0, 0.0, 3.5),
                    _smd_chip_pad("2", 2.5, 0.0, 3.0, 3.5),
                ],
                "pad 1 has non-positive size (0.0, 3.5) mm",
                id="non-positive-size",
            ),
            pytest.param(
                [
                    _smd_chip_pad("1", 0.0, 0.0, 3.0, 3.5),
                    _smd_chip_pad("2", 0.0, 0.0, 3.0, 3.5),
                ],
                "copper SMD pads have coincident centers; terminal axis is undefined",
                id="coincident-centers",
            ),
        ],
    )
    def test_remaining_unusable_geometry_reasons(self, tmp_path, pads, expected_reason):
        """Pad count, layer, size and coincident-center faults each report their own reason."""
        pcb = _create_pcb_with_smd_footprints(tmp_path, [{"ref": "R40", "pads": pads}])
        _write_lead_spec(tmp_path, _STACKPOLE_RHC2512_YAML)

        result = _run_smd_land_pattern(pcb)

        assert result.status == "WARN"
        assert result.data["summary"] == {
            "components": 1,
            "passed": 0,
            "failed": 0,
            "unassessed": 1,
        }
        (finding,) = result.data["components"]
        assert finding["reference"] == "R40"
        assert finding["mpn"] == "RHC2512FT4K70"
        assert finding["status"] == "unassessed"
        assert finding["reason"] == expected_reason
        assert finding["measured"] is None
        assert finding["expected"]["pad_shape"] == "rect"
        assert f"R40 [RHC2512FT4K70]: unassessed: {expected_reason}" in result.details

    def test_no_pcb_loaded_reports_ok_with_zero_components(self, tmp_path):
        """Without a loaded PCB the check reports OK and an empty component list."""
        checker = PreflightChecker(
            pcb_path=tmp_path / "missing.kicad_pcb",
            config=PreflightConfig(skip_drc=True, skip_erc=True),
        )

        result = checker._check_assembly_smd_land_pattern()

        assert result.name == "assembly_smd_land_pattern"
        assert result.status == "OK"
        assert result.message == "No PCB loaded; SMD land pattern not assessed"
        assert result.data["components"] == []
        assert result.data["summary"] == {
            "components": 0,
            "passed": 0,
            "failed": 0,
            "unassessed": 0,
        }
        assert result.data["tolerance_mm"] == pytest.approx(0.001)

    def test_failure_message_names_five_references_and_counts_the_rest(self, tmp_path):
        """The summary message lists at most five failing references; ``data`` keeps them all."""
        refs = [f"R{40 + i}" for i in range(6)]
        pcb = _create_pcb_with_smd_footprints(
            tmp_path,
            [{"ref": ref, "pads": _stock_2512_pads()} for ref in refs],
        )
        _write_lead_spec(
            tmp_path,
            "  - ref: R40-R45\n"
            "    part: RHC2512FT4K70\n"
            + _rhc2512_land_pattern_yaml("Stackpole RHC series, page 2"),
        )

        result = _run_smd_land_pattern(pcb)

        assert result.status == "FAIL"
        assert result.message == (
            "SMD land pattern mismatch on 6 component(s): R40, R41, R42, R43, R44 (and 1 more)"
        )
        assert result.data["summary"] == {
            "components": 6,
            "passed": 0,
            "failed": 6,
            "unassessed": 0,
        }
        assert [c["reference"] for c in result.data["components"]] == refs
        assert all(c["status"] == "fail" for c in result.data["components"])
        assert "R45 [RHC2512FT4K70]: fail" in result.details

    def test_unassigned_reference_reports_pcb_mpn_with_provenance(self, tmp_path):
        """An unassigned reference surfaces its placed footprint MPN as PCB-sourced (Issue #10830)."""
        pcb = _create_pcb_with_smd_footprints(
            tmp_path,
            [
                {
                    "ref": "R23",
                    "lib_id": "Resistor_SMD:R_0201_6031Metric",
                    "pads": _stock_2512_pads(),
                    "props": [("MPN", "201007F6802T4E")],
                },
                {"ref": "R40", "pads": _stackpole_rhc2512_pads()},
            ],
        )
        _write_lead_spec(tmp_path, _STACKPOLE_RHC2512_YAML)

        result = _run_smd_land_pattern(pcb)

        assert result.status == "WARN"
        by_ref = {c["reference"]: c for c in result.data["components"]}
        r23 = by_ref["R23"]
        assert r23["mpn"] is None
        assert r23["pcb_mpn"] == "201007F6802T4E"
        assert r23["mpn_source"] == "pcb_property"
        assert r23["status"] == "unassessed"
        assert r23["source"] is None
        assert "no bom_entries assignment" in r23["reason"]
        assert "R23 [pcb MPN 201007F6802T4E]: unassessed: " in result.details
        assert "R23 [201007F6802T4E]" not in result.details

        # Control: the assigned reference with a declared drawing is unchanged.
        r40 = by_ref["R40"]
        assert r40["status"] == "pass"
        assert r40["mpn"] == "RHC2512FT4K70"
        assert r40["source"] == "Stackpole RHC series, page 2"
        assert r40["pcb_mpn"] is None
        assert r40["mpn_source"] == "bom_entries"
        assert "R40 [RHC2512FT4K70]: pass" in result.details
        assert result.data["summary"] == {
            "components": 2,
            "passed": 1,
            "failed": 0,
            "unassessed": 1,
        }

    @pytest.mark.parametrize(
        ("props", "expected"),
        [
            ([("MPN", "SYN-ALIAS-PN")], "SYN-ALIAS-PN"),
            ([("mfr_pn", "SYN-ALIAS-PN")], "SYN-ALIAS-PN"),
            ([("Manufacturer_PN", "SYN-ALIAS-PN")], "SYN-ALIAS-PN"),
            ([("pn", "SYN-ALIAS-PN")], "SYN-ALIAS-PN"),
            ([("MPN", "SYN-FIRST"), ("pn", "SYN-SECOND")], "SYN-SECOND"),
            ([("MPN", "SYN-FIRST"), ("pn", "   ")], "SYN-FIRST"),
            ([("pn", ""), ("MPN", "SYN-SECOND")], "SYN-SECOND"),
            ([("MPN", "   ")], None),
            ([], None),
        ],
    )
    def test_pcb_mpn_aliases_and_precedence_match_bom_reader(self, tmp_path, props, expected):
        """The PCB MPN shares the BOM reader's aliases and last-populated-wins order."""
        from kicad_tools.schema.bom import extract_bom_from_pcb

        pcb = _create_pcb_with_smd_footprints(
            tmp_path, [{"ref": "R44", "pads": _stock_2512_pads(), "props": props}]
        )
        _write_lead_spec(tmp_path)

        result = _run_smd_land_pattern(pcb)

        (finding,) = result.data["components"]
        (item,) = extract_bom_from_pcb(str(pcb)).items
        assert finding["pcb_mpn"] == expected
        assert item.mpn == (expected or "")
        assert finding["mpn_source"] == ("pcb_property" if expected else None)

    @pytest.mark.parametrize("value", ["R_0201_6031Metric", "201007F6802T4E"])
    def test_footprint_without_mpn_property_never_infers_one(self, tmp_path, value):
        """A footprint name or value alone never yields an MPN; the finding is otherwise unchanged."""
        pcb = _create_pcb_with_smd_footprints(
            tmp_path,
            [
                {
                    "ref": "R44",
                    "lib_id": "Resistor_SMD:R_0201_6031Metric",
                    "value": value,
                    "pads": _stock_2512_pads(),
                }
            ],
        )
        _write_lead_spec(tmp_path)

        result = _run_smd_land_pattern(pcb)

        assert result.status == "WARN"
        (finding,) = result.data["components"]
        assert finding["mpn"] is None
        assert finding["pcb_mpn"] is None
        assert finding["mpn_source"] is None
        assert finding["status"] == "unassessed"
        assert "no bom_entries assignment" in finding["reason"]
        assert result.details.startswith("R44: unassessed: ")
        assert "R44 [" not in result.details

    def test_pcb_mpn_matching_another_references_drawing_stays_unassessed(self, tmp_path):
        """A drawing declared for an MPN on another reference never adopts an unassigned one."""
        pcb = _create_pcb_with_smd_footprints(
            tmp_path,
            [
                {"ref": "R40", "pads": _stackpole_rhc2512_pads()},
                {
                    "ref": "R45",
                    "pads": _stackpole_rhc2512_pads(),
                    "props": [("MPN", "RHC2512FT4K70")],
                },
            ],
        )
        _write_lead_spec(tmp_path, _STACKPOLE_RHC2512_YAML)

        result = _run_smd_land_pattern(pcb)

        assert result.status == "WARN"
        by_ref = {c["reference"]: c for c in result.data["components"]}
        assert by_ref["R40"]["status"] == "pass"
        r45 = by_ref["R45"]
        assert r45["status"] == "unassessed"
        assert r45["mpn"] is None
        assert r45["pcb_mpn"] == "RHC2512FT4K70"
        assert r45["mpn_source"] == "pcb_property"
        assert r45["source"] is None
        assert r45["expected"] is None
        assert r45["mismatched_fields"] == []
        assert "no bom_entries assignment" in r45["reason"]
        assert result.data["summary"] == {
            "components": 2,
            "passed": 1,
            "failed": 0,
            "unassessed": 1,
        }


# ---------------------------------------------------------------------------
# PreflightChecker -- two-terminal SMD drawing limits and etch allowance (Issue #11122)
# ---------------------------------------------------------------------------

# UNI-ROYAL land patterns whose drawings give the inner and outer copper edges
# directly, each +/-0.10 mm.  2010 (the R23 control): gap 3.60, land depth 1.30,
# land width 2.60, outer span 6.20 mm.  1206: gap 2.00, depth 1.10, width 1.60,
# outer span 4.20 mm.
_UNI_ROYAL_2010_MPN = "201007F6802T4E"
_UNI_ROYAL_2010_SOURCE = "UNI-ROYAL 2010 land pattern, section 8"
_UNI_ROYAL_1206_MPN = "1206W4F1001T5E"
_UNI_ROYAL_1206_SOURCE = "UNI-ROYAL 1206 land pattern, section 11.3"
# The engineer's conditional etch allowance: each copper edge may move by up to
# 0.0254 mm either way until the board quotation states the real value.
_FAB_ALLOWANCE_MM = 0.0254
_FAB_ALLOWANCE_SOURCE = "Engineer assumption pending the board quotation"


def _limited_land_pattern_yaml(
    ref: str,
    mpn: str,
    *,
    depth: float,
    width: float,
    pitch: float,
    source: str,
    limits: dict[str, tuple[float, float]] | None = None,
    allowance: tuple[float, str] | None = None,
) -> str:
    """One ``bom_entries`` row declaring a two-terminal ``land_pattern`` with drawing limits.

    *limits* maps each ``drawing_limits`` dimension to its ``(min_mm, max_mm)``
    window; *allowance* is the ``(fab_edge_allowance_mm, fab_edge_allowance_source)``
    pair.
    """
    lines = [
        f"  - ref: {ref}\n",
        f'    part: "{mpn}"\n',
        "    land_pattern:\n",
        "      pad_shape: rect\n",
        f"      pad_depth_mm: {depth:.4f}\n",
        f"      pad_width_mm: {width:.4f}\n",
        f"      pitch_mm: {pitch:.4f}\n",
        f'      source: "{source}"\n',
    ]
    if limits:
        lines.append("      drawing_limits:\n")
        for name in ("pad_depth", "pad_width", "inner_gap", "outer_span"):
            if name in limits:
                low, high = limits[name]
                lines.append(f"        {name}: {{min_mm: {low:.4f}, max_mm: {high:.4f}}}\n")
    if allowance is not None:
        lines.append(f"      fab_edge_allowance_mm: {allowance[0]}\n")
        lines.append(f'      fab_edge_allowance_source: "{allowance[1]}"\n')
    return "".join(lines)


def _uni_royal_limits(
    depth: float, width: float, gap: float, outer: float
) -> dict[str, tuple[float, float]]:
    """A UNI-ROYAL drawing's four windows, each nominal +/-0.10 mm."""
    return {
        "pad_depth": (depth - 0.10, depth + 0.10),
        "pad_width": (width - 0.10, width + 0.10),
        "inner_gap": (gap - 0.10, gap + 0.10),
        "outer_span": (outer - 0.10, outer + 0.10),
    }


def _chip_pads(
    depth: float,
    width: float,
    pitch: float,
    *,
    rotation: float = 0.0,
    side: str = "F",
    pad2_size: tuple[float, float] | None = None,
) -> list[str]:
    """Rectangular lands of ``depth x width`` mm on ``pitch`` mm centres.

    ``pad2_size`` overrides pad 2's ``(depth, width)`` for an unequal pair.
    """
    half = pitch / 2.0
    depth2, width2 = pad2_size or (depth, width)
    return [
        _smd_chip_pad("1", -half, 0.0, depth, width, rotation=rotation, side=side),
        _smd_chip_pad("2", half, 0.0, depth2, width2, rotation=rotation, side=side),
    ]


class TestPreflightSmdDrawingLimits:
    """Two-terminal lands against drawing intervals and a conditional etch allowance (Issue #11122)."""

    @staticmethod
    def _r23_yaml(**overrides) -> str:
        fields = {
            "depth": 1.30,
            "width": 2.60,
            "pitch": 4.90,
            "source": _UNI_ROYAL_2010_SOURCE,
            "limits": _uni_royal_limits(1.30, 2.60, 3.60, 6.20),
        }
        fields.update(overrides)
        return _limited_land_pattern_yaml("R23", _UNI_ROYAL_2010_MPN, **fields)

    @staticmethod
    def _feature(check: dict, feature: str) -> dict:
        (record,) = [r for r in check["features"] if r["feature"] == feature]
        return record

    def test_narrow_artwork_passes_the_limits_while_the_nominal_fit_still_runs(self, tmp_path):
        """R23 control: 2.55 mm wide lands clear the 2.50 mm lower bound by 0.0500 mm."""
        pcb = _create_pcb_with_smd_footprints(
            tmp_path, [{"ref": "R23", "pads": _chip_pads(1.30, 2.55, 4.90)}]
        )
        _write_lead_spec(tmp_path, self._r23_yaml())

        result = _run_smd_land_pattern(pcb)

        assert result.status == "OK"
        (finding,) = result.data["components"]
        assert finding["status"] == "pass"
        assert finding["mismatched_fields"] == []
        assert finding["expected"] == {
            "pad_shape": "rect",
            "pad_depth_mm": pytest.approx(1.30),
            "pad_width_mm": pytest.approx(2.60),
            "pitch_mm": pytest.approx(4.90),
            "outer_span_mm": pytest.approx(6.20),
            "source": _UNI_ROYAL_2010_SOURCE,
            "drawing_limits": {
                "pad_depth": {"min_mm": 1.20, "max_mm": 1.40},
                "pad_width": {"min_mm": 2.50, "max_mm": 2.70},
                "inner_gap": {"min_mm": 3.50, "max_mm": 3.70},
                "outer_span": {"min_mm": 6.10, "max_mm": 6.30},
            },
        }
        assert "fab_edge_allowance_mm" not in finding["expected"]
        assert "finished" not in finding
        # The nominal comparison still runs; a limited dimension no longer decides the verdict.
        assert finding["nominal"] == {
            "status": "fail",
            "mismatched_fields": ["pad 1 width_mm", "pad 2 width_mm"],
        }
        artwork = finding["artwork"]
        assert artwork["status"] == "pass"
        assert [r["feature"] for r in artwork["features"]] == [
            "pad 1 depth_mm",
            "pad 1 width_mm",
            "pad 2 depth_mm",
            "pad 2 width_mm",
            "inner_gap_mm",
            "outer_span_mm",
        ]
        assert all(r["status"] == "pass" for r in artwork["features"])
        assert self._feature(artwork, "pad 1 width_mm") == {
            "feature": "pad 1 width_mm",
            "status": "pass",
            "value_mm": 2.55,
            "min_mm": 2.55,
            "max_mm": 2.55,
            "bound": "min",
            "limit_mm": 2.50,
            "margin_mm": 0.05,
        }
        assert self._feature(artwork, "pad 2 width_mm")["margin_mm"] == pytest.approx(0.05)
        gap = self._feature(artwork, "inner_gap_mm")
        assert gap["value_mm"] == pytest.approx(3.60) and gap["margin_mm"] == pytest.approx(0.10)
        assert self._feature(artwork, "outer_span_mm")["margin_mm"] == pytest.approx(0.10)

        (line,) = result.details.splitlines()[:1]
        assert line.startswith(
            "R23 [201007F6802T4E]: pass per 'UNI-ROYAL 2010 land pattern, section 8'; "
            "expected rect 1.300 x 2.600 mm, pitch 4.900 mm, outer span 6.200 mm; "
            "measured pad 1 rect 1.300 x 2.550 mm, pad 2 rect 1.300 x 2.550 mm, "
            "pitch 4.900 mm, outer span 6.200 mm; "
        )
        assert line.endswith(
            "nominal drawing fit: fail (pad 1 width_mm, pad 2 width_mm); "
            "artwork within drawing limits: pass "
            "(worst pad 1 width_mm 2.5500 mm vs >= 2.5000 mm, margin +0.0500 mm)"
        )
        assert "finished copper" not in result.details

    def test_narrow_artwork_fails_the_conditional_finished_copper_check(self, tmp_path):
        """With +/-0.0254 mm per edge the finished width 2.4992 mm misses the 2.50 mm limit by 0.0008 mm."""
        pcb = _create_pcb_with_smd_footprints(
            tmp_path, [{"ref": "R23", "pads": _chip_pads(1.30, 2.55, 4.90)}]
        )
        _write_lead_spec(
            tmp_path, self._r23_yaml(allowance=(_FAB_ALLOWANCE_MM, _FAB_ALLOWANCE_SOURCE))
        )

        result = _run_smd_land_pattern(pcb)

        assert result.status == "FAIL"
        assert result.message == "SMD land pattern mismatch on 1 component(s): R23"
        assert result.data["summary"] == {
            "components": 1,
            "passed": 0,
            "failed": 1,
            "unassessed": 0,
        }
        (finding,) = result.data["components"]
        assert finding["status"] == "fail"
        assert finding["mismatched_fields"] == [
            "pad 1 width_mm (finished)",
            "pad 2 width_mm (finished)",
        ]
        assert finding["expected"]["fab_edge_allowance_mm"] == _FAB_ALLOWANCE_MM
        assert finding["artwork"]["status"] == "pass"
        finished = finding["finished"]
        assert finished["status"] == "fail"
        assert finished["conditional"] is True
        assert finished["edge_allowance_mm"] == _FAB_ALLOWANCE_MM
        assert finished["edge_allowance_source"] == _FAB_ALLOWANCE_SOURCE
        assert self._feature(finished, "pad 1 width_mm") == {
            "feature": "pad 1 width_mm",
            "status": "fail",
            "value_mm": 2.55,
            "min_mm": 2.4992,
            "max_mm": 2.6008,
            "bound": "min",
            "limit_mm": 2.50,
            "margin_mm": -0.0008,
        }
        assert self._feature(finished, "pad 2 width_mm") == {
            "feature": "pad 2 width_mm",
            "status": "fail",
            "value_mm": 2.55,
            "min_mm": 2.4992,
            "max_mm": 2.6008,
            "bound": "min",
            "limit_mm": 2.50,
            "margin_mm": -0.0008,
        }
        for feature in ("pad 1 depth_mm", "pad 2 depth_mm", "inner_gap_mm", "outer_span_mm"):
            record = self._feature(finished, feature)
            assert record["status"] == "pass"
            assert record["margin_mm"] == pytest.approx(0.0492)

        (line,) = result.details.splitlines()[:1]
        assert line.startswith(
            "R23 [201007F6802T4E]: fail "
            "(mismatches: pad 1 width_mm (finished), pad 2 width_mm (finished)) "
            "per 'UNI-ROYAL 2010 land pattern, section 8'; "
        )
        assert line.endswith(
            "nominal drawing fit: fail (pad 1 width_mm, pad 2 width_mm); "
            "artwork within drawing limits: pass "
            "(worst pad 1 width_mm 2.5500 mm vs >= 2.5000 mm, margin +0.0500 mm); "
            "finished copper (conditional on +/-0.0254 mm per edge "
            "per 'Engineer assumption pending the board quotation'): fail "
            "(pad 1 width_mm 2.4992-2.6008 mm vs >= 2.5000 mm, margin -0.0008 mm; "
            "pad 2 width_mm 2.4992-2.6008 mm vs >= 2.5000 mm, margin -0.0008 mm)"
        )

    def test_nominal_lands_retain_the_finished_margin_on_every_part(self, tmp_path):
        """Corrected artwork: 12 x 1206 and 4 x 2010 keep a 0.0492 mm finished margin at every feature."""
        footprints = [{"ref": f"R{n}", "pads": _chip_pads(1.10, 1.60, 3.10)} for n in range(1, 13)]
        footprints += [
            {"ref": f"R{n}", "pads": _chip_pads(1.30, 2.60, 4.90)} for n in range(13, 17)
        ]
        pcb = _create_pcb_with_smd_footprints(tmp_path, footprints)
        allowance = (_FAB_ALLOWANCE_MM, _FAB_ALLOWANCE_SOURCE)
        _write_lead_spec(
            tmp_path,
            _limited_land_pattern_yaml(
                "R1-R12",
                _UNI_ROYAL_1206_MPN,
                depth=1.10,
                width=1.60,
                pitch=3.10,
                source=_UNI_ROYAL_1206_SOURCE,
                limits=_uni_royal_limits(1.10, 1.60, 2.00, 4.20),
                allowance=allowance,
            )
            + _limited_land_pattern_yaml(
                "R13-R16",
                _UNI_ROYAL_2010_MPN,
                depth=1.30,
                width=2.60,
                pitch=4.90,
                source=_UNI_ROYAL_2010_SOURCE,
                limits=_uni_royal_limits(1.30, 2.60, 3.60, 6.20),
                allowance=allowance,
            ),
        )

        result = _run_smd_land_pattern(pcb)

        assert result.status == "OK"
        findings = result.data["components"]
        assert len(findings) == 16
        assert sum(f["mpn"] == _UNI_ROYAL_1206_MPN for f in findings) == 12
        assert sum(f["mpn"] == _UNI_ROYAL_2010_MPN for f in findings) == 4
        for finding in findings:
            assert finding["status"] == "pass"
            assert finding["mismatched_fields"] == []
            assert finding["nominal"] == {"status": "pass", "mismatched_fields": []}
            assert len(finding["artwork"]["features"]) == 6
            assert all(
                r["margin_mm"] == pytest.approx(0.10) for r in finding["artwork"]["features"]
            )
            assert len(finding["finished"]["features"]) == 6
            assert all(r["status"] == "pass" for r in finding["finished"]["features"])
            assert all(
                r["margin_mm"] == pytest.approx(0.0492) for r in finding["finished"]["features"]
            )
        (r13,) = [f for f in findings if f["reference"] == "R13"]
        assert self._feature(r13["finished"], "pad 1 width_mm") == {
            "feature": "pad 1 width_mm",
            "status": "pass",
            "value_mm": 2.60,
            "min_mm": 2.5492,
            "max_mm": 2.6508,
            "bound": "min",
            "limit_mm": 2.50,
            "margin_mm": 0.0492,
        }
        (r13_line,) = [line for line in result.details.splitlines() if line.startswith("R13 ")]
        assert r13_line.endswith(
            "nominal drawing fit: pass; "
            "artwork within drawing limits: pass "
            "(worst pad 1 depth_mm 1.3000 mm vs >= 1.2000 mm, margin +0.1000 mm); "
            "finished copper (conditional on +/-0.0254 mm per edge "
            "per 'Engineer assumption pending the board quotation'): pass "
            "(worst pad 1 depth_mm 1.2492-1.3508 mm vs >= 1.2000 mm, margin +0.0492 mm)"
        )

    def test_unequal_lands_report_the_limiting_land_and_the_actual_gap(self, tmp_path):
        """An oversized pad 2 fails on its own depth and width and on the gap and span of the two actual lands."""
        pcb = _create_pcb_with_smd_footprints(
            tmp_path,
            [{"ref": "R23", "pads": _chip_pads(1.30, 2.50, 4.90, pad2_size=(1.60, 2.72))}],
        )
        _write_lead_spec(tmp_path, self._r23_yaml())

        result = _run_smd_land_pattern(pcb)

        assert result.status == "FAIL"
        (finding,) = result.data["components"]
        assert finding["status"] == "fail"
        assert finding["mismatched_fields"] == [
            "pad 2 depth_mm (artwork)",
            "pad 2 width_mm (artwork)",
            "inner_gap_mm (artwork)",
            "outer_span_mm (artwork)",
        ]
        artwork = finding["artwork"]
        assert artwork["status"] == "fail"
        # Pad 1 sits exactly on the inclusive lower bound.
        assert self._feature(artwork, "pad 1 width_mm") == {
            "feature": "pad 1 width_mm",
            "status": "pass",
            "value_mm": 2.50,
            "min_mm": 2.50,
            "max_mm": 2.50,
            "bound": "min",
            "limit_mm": 2.50,
            "margin_mm": 0.0,
        }
        assert self._feature(artwork, "pad 2 depth_mm") == {
            "feature": "pad 2 depth_mm",
            "status": "fail",
            "value_mm": 1.60,
            "min_mm": 1.60,
            "max_mm": 1.60,
            "bound": "max",
            "limit_mm": 1.40,
            "margin_mm": -0.20,
        }
        assert self._feature(artwork, "pad 2 width_mm") == {
            "feature": "pad 2 width_mm",
            "status": "fail",
            "value_mm": 2.72,
            "min_mm": 2.72,
            "max_mm": 2.72,
            "bound": "max",
            "limit_mm": 2.70,
            "margin_mm": -0.02,
        }
        # gap = pitch - (d1 + d2) / 2 = 4.90 - 1.45, from the two actual lands.
        assert self._feature(artwork, "inner_gap_mm") == {
            "feature": "inner_gap_mm",
            "status": "fail",
            "value_mm": 3.45,
            "min_mm": 3.45,
            "max_mm": 3.45,
            "bound": "min",
            "limit_mm": 3.50,
            "margin_mm": -0.05,
        }
        assert self._feature(artwork, "outer_span_mm") == {
            "feature": "outer_span_mm",
            "status": "fail",
            "value_mm": 6.35,
            "min_mm": 6.35,
            "max_mm": 6.35,
            "bound": "max",
            "limit_mm": 6.30,
            "margin_mm": -0.05,
        }
        (line,) = result.details.splitlines()[:1]
        assert line.endswith(
            "artwork within drawing limits: fail "
            "(pad 2 depth_mm 1.6000 mm vs <= 1.4000 mm, margin -0.2000 mm; "
            "pad 2 width_mm 2.7200 mm vs <= 2.7000 mm, margin -0.0200 mm; "
            "inner_gap_mm 3.4500 mm vs >= 3.5000 mm, margin -0.0500 mm; "
            "outer_span_mm 6.3500 mm vs <= 6.3000 mm, margin -0.0500 mm)"
        )

    @pytest.mark.parametrize(
        ("layer", "rotation"),
        [("F.Cu", 0), ("F.Cu", 90), ("B.Cu", 0), ("B.Cu", 90)],
    )
    def test_limit_results_are_invariant_to_rotation_and_back_flip(self, tmp_path, layer, rotation):
        """The same physical R23 control gives identical artwork and finished results at 0/90 deg on either side."""
        allowance = (_FAB_ALLOWANCE_MM, _FAB_ALLOWANCE_SOURCE)
        pcb = _create_pcb_with_smd_footprints(
            tmp_path,
            [
                {
                    "ref": "R23",
                    "layer": layer,
                    "rotation": rotation,
                    "pads": _chip_pads(1.30, 2.55, 4.90, rotation=rotation, side=layer[0]),
                },
                {
                    "ref": "R24",
                    "layer": "F.Cu",
                    "rotation": 0,
                    "pads": _chip_pads(1.30, 2.55, 4.90),
                },
            ],
        )
        _write_lead_spec(
            tmp_path,
            self._r23_yaml(allowance=allowance)
            + _limited_land_pattern_yaml(
                "R24",
                _UNI_ROYAL_2010_MPN,
                depth=1.30,
                width=2.60,
                pitch=4.90,
                source=_UNI_ROYAL_2010_SOURCE,
                limits=_uni_royal_limits(1.30, 2.60, 3.60, 6.20),
                allowance=allowance,
            ),
        )

        result = _run_smd_land_pattern(pcb)

        assert result.status == "FAIL"
        by_ref = _by_reference(result)
        for ref in ("R23", "R24"):
            assert by_ref[ref]["status"] == "fail"
            assert by_ref[ref]["artwork"]["status"] == "pass"
            assert by_ref[ref]["finished"]["status"] == "fail"
        assert by_ref["R23"]["artwork"] == by_ref["R24"]["artwork"]
        assert by_ref["R23"]["finished"] == by_ref["R24"]["finished"]

    def test_allowance_larger_than_a_land_reports_an_etched_away_land(self, tmp_path):
        """A land thinner than twice the allowance finishes at zero width, never a negative one."""
        pcb = _create_pcb_with_smd_footprints(
            tmp_path, [{"ref": "R23", "pads": _chip_pads(1.30, 2.60, 4.90)}]
        )
        _write_lead_spec(
            tmp_path, self._r23_yaml(allowance=(0.70, "Illustrative oversized allowance"))
        )

        result = _run_smd_land_pattern(pcb)

        assert result.status == "FAIL"
        (finding,) = result.data["components"]
        assert finding["artwork"]["status"] == "pass"
        finished = finding["finished"]
        assert finished["status"] == "fail"
        # The etched-away land finishes at zero width; the wider upper bound is the worse violation.
        assert self._feature(finished, "pad 1 depth_mm") == {
            "feature": "pad 1 depth_mm",
            "status": "fail",
            "value_mm": 1.30,
            "min_mm": 0.0,
            "max_mm": 2.70,
            "bound": "max",
            "limit_mm": 1.40,
            "margin_mm": -1.30,
        }
        assert self._feature(finished, "pad 1 width_mm") == {
            "feature": "pad 1 width_mm",
            "status": "fail",
            "value_mm": 2.60,
            "min_mm": 1.20,
            "max_mm": 4.00,
            "bound": "min",
            "limit_mm": 2.50,
            "margin_mm": -1.30,
        }
        for feature in ("pad 1 width_mm", "pad 2 width_mm", "inner_gap_mm", "outer_span_mm"):
            record = self._feature(finished, feature)
            assert record["status"] == "fail"
            assert record["margin_mm"] == pytest.approx(-1.30)

    @pytest.mark.parametrize(
        ("ref", "mpn", "gap", "depth", "width", "artwork_margin", "margin"),
        [
            (
                "C3",
                "CL21B105KBFNNNE",
                (0.70, 0.75, 0.725),
                (0.75, 0.80, 0.775),
                (1.25, 1.30, 1.275),
                0.025,
                -0.0258,
            ),
            (
                "C18",
                "CL21A475KAQNNNE",
                (0.81, 0.91, 0.86),
                (0.90, 1.00, 0.95),
                (1.30, 1.40, 1.35),
                0.05,
                -0.0008,
            ),
        ],
    )
    def test_midpoint_artwork_exceeds_its_window_after_etch(
        self, tmp_path, ref, mpn, gap, depth, width, artwork_margin, margin
    ):
        """Samsung 0805 windows are asymmetric: each triple is the drawing's (min, max, plotted) mm."""
        pcb = _create_pcb_with_smd_footprints(
            tmp_path,
            [{"ref": ref, "pads": _chip_pads(depth[2], width[2], round(gap[2] + depth[2], 4))}],
        )
        _write_lead_spec(
            tmp_path,
            _limited_land_pattern_yaml(
                ref,
                mpn,
                depth=depth[2],
                width=width[2],
                pitch=gap[2] + depth[2],
                source=f"Samsung {mpn} drawing, p. 32",
                limits={
                    "inner_gap": gap[:2],
                    "pad_depth": depth[:2],
                    "pad_width": width[:2],
                },
                allowance=(_FAB_ALLOWANCE_MM, _FAB_ALLOWANCE_SOURCE),
            ),
        )

        result = _run_smd_land_pattern(pcb)

        assert result.status == "FAIL"
        (finding,) = result.data["components"]
        assert finding["nominal"] == {"status": "pass", "mismatched_fields": []}
        assert finding["artwork"]["status"] == "pass"
        assert all(
            r["margin_mm"] == pytest.approx(artwork_margin) for r in finding["artwork"]["features"]
        )
        finished = finding["finished"]
        assert finished["status"] == "fail"
        assert [r["feature"] for r in finished["features"]] == [
            "pad 1 depth_mm",
            "pad 1 width_mm",
            "pad 2 depth_mm",
            "pad 2 width_mm",
            "inner_gap_mm",
        ]
        assert all(r["status"] == "fail" for r in finished["features"])
        assert all(r["margin_mm"] == pytest.approx(margin) for r in finished["features"])

    def test_dimensions_without_limits_keep_their_nominal_verdict(self, tmp_path):
        """Only pad_width is limited: the depth and outer-span deviations from the nominal still fail."""
        pcb = _create_pcb_with_smd_footprints(
            tmp_path, [{"ref": "R23", "pads": _chip_pads(1.20, 2.55, 4.90)}]
        )
        _write_lead_spec(tmp_path, self._r23_yaml(limits={"pad_width": (2.50, 2.70)}))

        result = _run_smd_land_pattern(pcb)

        assert result.status == "FAIL"
        (finding,) = result.data["components"]
        assert finding["status"] == "fail"
        assert finding["mismatched_fields"] == ["pad 1 depth_mm", "pad 2 depth_mm", "outer_span_mm"]
        assert finding["nominal"] == {
            "status": "fail",
            "mismatched_fields": [
                "pad 1 depth_mm",
                "pad 1 width_mm",
                "pad 2 depth_mm",
                "pad 2 width_mm",
                "outer_span_mm",
            ],
        }
        assert finding["expected"]["drawing_limits"] == {
            "pad_width": {"min_mm": 2.50, "max_mm": 2.70}
        }
        assert [r["feature"] for r in finding["artwork"]["features"]] == [
            "pad 1 width_mm",
            "pad 2 width_mm",
        ]
        assert finding["artwork"]["status"] == "pass"
        assert "finished" not in finding

    def test_nominal_only_declaration_output_is_unchanged(self, tmp_path):
        """SCHURTER 0031.8221: nominal 6 x 6 mm lands on 17 mm pitch with no interval on that view."""
        pcb = _create_pcb_with_smd_footprints(
            tmp_path, [{"ref": "X1", "pads": _chip_pads(6.0, 6.0, 17.0)}]
        )
        _write_lead_spec(
            tmp_path,
            _limited_land_pattern_yaml(
                "X1",
                "0031.8221",
                depth=6.0,
                width=6.0,
                pitch=17.0,
                source="SCHURTER 0031.8221 pad drawing",
            ),
        )

        result = _run_smd_land_pattern(pcb)

        assert result.status == "OK"
        (finding,) = result.data["components"]
        assert set(finding) == {
            "reference",
            "mpn",
            "pcb_mpn",
            "mpn_source",
            "footprint",
            "source",
            "expected",
            "measured",
            "mismatched_fields",
            "status",
        }
        assert finding["status"] == "pass"
        assert finding["mismatched_fields"] == []
        assert finding["expected"] == {
            "pad_shape": "rect",
            "pad_depth_mm": 6.0,
            "pad_width_mm": 6.0,
            "pitch_mm": 17.0,
            "outer_span_mm": 23.0,
            "source": "SCHURTER 0031.8221 pad drawing",
        }
        assert result.details.splitlines() == [
            "X1 [0031.8221]: pass per 'SCHURTER 0031.8221 pad drawing'; "
            "expected rect 6.000 x 6.000 mm, pitch 17.000 mm, outer span 23.000 mm; "
            "measured pad 1 rect 6.000 x 6.000 mm, pad 2 rect 6.000 x 6.000 mm, "
            "pitch 17.000 mm, outer span 23.000 mm",
            "Dimensional comparison tolerance: +/-0.001 mm "
            "(two-terminal SMD copper pads; placement rotation and mirroring undone).",
        ]

    def test_nominal_outside_its_limit_is_an_unassessed_declaration(self, tmp_path):
        pcb = _create_pcb_with_smd_footprints(
            tmp_path, [{"ref": "R23", "pads": _chip_pads(1.30, 2.55, 4.90)}]
        )
        _write_lead_spec(tmp_path, self._r23_yaml(limits={"pad_width": (2.70, 2.90)}))

        checker = PreflightChecker(
            pcb_path=pcb, config=PreflightConfig(skip_drc=True, skip_erc=True)
        )
        _spec, spec_errors = checker._load_project_spec()
        assert "invalid land_pattern:" in spec_errors.land_patterns[0]
        assert (
            "drawing_limits.pad_width (2.7-2.9 mm) must contain the declared nominal (2.6 mm)"
            in spec_errors.land_patterns[0]
        )

        result = _run_smd_land_pattern(pcb)

        assert result.status == "WARN"
        (finding,) = result.data["components"]
        assert finding["status"] == "unassessed"
        assert "must contain the declared nominal" in finding["reason"]

    def test_a_different_allowance_for_the_same_mpn_is_a_conflicting_declaration(self, tmp_path):
        """Two rows that differ only in the allowance do not describe one pattern for their MPN."""
        pcb = _create_pcb_with_smd_footprints(
            tmp_path,
            [
                {"ref": "R23", "pads": _chip_pads(1.30, 2.55, 4.90)},
                {"ref": "R24", "pads": _chip_pads(1.30, 2.55, 4.90)},
                {"ref": "R25", "pads": _chip_pads(1.30, 2.55, 4.90)},
            ],
        )
        _write_lead_spec(
            tmp_path,
            self._r23_yaml()
            + _limited_land_pattern_yaml(
                "R24",
                _UNI_ROYAL_2010_MPN,
                depth=1.30,
                width=2.60,
                pitch=4.90,
                source=_UNI_ROYAL_2010_SOURCE,
                limits=_uni_royal_limits(1.30, 2.60, 3.60, 6.20),
                allowance=(_FAB_ALLOWANCE_MM, _FAB_ALLOWANCE_SOURCE),
            )
            + f'  - ref: R25\n    part: "{_UNI_ROYAL_2010_MPN}"\n',
        )

        result = _run_smd_land_pattern(pcb)

        # R24 fails on its own row's finished copper; that failure outranks R25's unassessed conflict.
        assert result.status == "FAIL"
        by_ref = _by_reference(result)
        assert by_ref["R23"]["status"] == "pass"
        assert "finished" not in by_ref["R23"]
        assert by_ref["R24"]["status"] == "fail"
        assert "finished" in by_ref["R24"]
        # R25 names the MPN but declares no pattern, and must not borrow either differently-allowed one.
        r25 = by_ref["R25"]
        assert r25["status"] == "unassessed"
        assert r25["reason"] == "conflicting SMD land-pattern declarations for MPN 201007F6802T4E"
        assert r25["expected"] is None
        assert result.data["summary"] == {
            "components": 3,
            "passed": 1,
            "failed": 1,
            "unassessed": 1,
        }


# ---------------------------------------------------------------------------
# PreflightChecker -- the derived finished-copper edge budget (Issue #11274)
# ---------------------------------------------------------------------------

# The issue's reproducible pair: two 0.625 x 0.800 mm rect lands on 1.500 mm
# centres give a 0.875 mm inner gap and a 2.125 mm outer span.  Every binding
# window edge is 0.025 mm from the plotted artwork (depth and gap minima, span
# maximum), so the artwork tolerates 0.0125 mm per edge; the 0.800 mm width
# sits 0.050 mm inside its window and never limits.
_BOUNDARY_MPN = "0603-boundary-fixture"
_BOUNDARY_SOURCE = "UNI-ROYAL 0603 land pattern, section 8"
_BOUNDARY_LIMITS = {
    "pad_depth": (0.60, 0.70),
    "pad_width": (0.75, 0.85),
    "inner_gap": (0.85, 0.95),
    "outer_span": (2.05, 2.15),
}
_BOUNDARY_ENTRY = {
    "basis": "derived_design_budget",
    "status": "pass",
    "max_edge_allowance_mm": 0.0125,
    "limiting": [
        {"feature": "pad 1 depth_mm", "bound": "min", "limit_mm": 0.60},
        {"feature": "pad 2 depth_mm", "bound": "min", "limit_mm": 0.60},
        {"feature": "inner_gap_mm", "bound": "min", "limit_mm": 0.85},
        {"feature": "outer_span_mm", "bound": "max", "limit_mm": 2.15},
    ],
    "failed": [],
    "reason": None,
}
_BOUNDARY_SEGMENT = (
    "edge budget: <= 0.012500 mm per edge (derived design budget, not a fabricator "
    "capability) limited by pad 1 depth_mm >= 0.6000 mm, pad 2 depth_mm >= 0.6000 mm, "
    "inner_gap_mm >= 0.8500 mm, outer_span_mm <= 2.1500 mm"
)


def _boundary_yaml(ref: str, *, allowance: tuple[float, str] | None = None, limits=None) -> str:
    """One ``bom_entries`` row declaring the boundary pair, with or without an allowance."""
    return _limited_land_pattern_yaml(
        ref,
        _BOUNDARY_MPN,
        depth=0.625,
        width=0.800,
        pitch=1.500,
        source=_BOUNDARY_SOURCE,
        limits=_BOUNDARY_LIMITS if limits is None else limits,
        allowance=allowance,
    )


class TestPreflightSmdEdgeBudget:
    """The per-edge budget the artwork's own margins support, before any allowance is declared (Issue #11274)."""

    def test_boundary_artwork_derives_the_budget_with_no_allowance_declared(self, tmp_path):
        pcb = _create_pcb_with_smd_footprints(
            tmp_path, [{"ref": "R1", "pads": _chip_pads(0.625, 0.800, 1.500)}]
        )
        _write_lead_spec(tmp_path, _boundary_yaml("R1"))

        result = _run_smd_land_pattern(pcb)

        assert result.status == "OK"
        (finding,) = result.data["components"]
        assert finding["status"] == "pass"
        assert finding["artwork"]["status"] == "pass"
        assert "finished" not in finding
        assert "fab_edge_allowance_mm" not in finding["expected"]
        assert finding["edge_budget"] == _BOUNDARY_ENTRY
        assert "width_mm" not in {entry["feature"] for entry in finding["edge_budget"]["limiting"]}
        assert result.data["edge_budget"] == {
            "basis": "derived_design_budget",
            "max_edge_allowance_mm": 0.0125,
            "limiting_references": ["R1"],
            "failed_references": [],
            "unassessed_references": [],
        }
        (line,) = result.details.splitlines()[:1]
        assert line == (
            f"R1 [{_BOUNDARY_MPN}]: pass per '{_BOUNDARY_SOURCE}'; "
            "expected rect 0.625 x 0.800 mm, pitch 1.500 mm, outer span 2.125 mm; "
            "measured pad 1 rect 0.625 x 0.800 mm, pad 2 rect 0.625 x 0.800 mm, "
            "pitch 1.500 mm, outer span 2.125 mm; "
            f"{_BOUNDARY_SEGMENT}; "
            "nominal drawing fit: pass; "
            "artwork within drawing limits: pass "
            "(worst pad 1 depth_mm 0.6250 mm vs >= 0.6000 mm, margin +0.0250 mm)"
        )
        assert "finished copper" not in line

    @pytest.mark.parametrize(
        ("allowance", "finding_status", "result_status"),
        [(0.0125, "pass", "OK"), (0.025, "fail", "FAIL")],
    )
    def test_the_derived_budget_is_the_boundary_of_the_conditional_finished_check(
        self, tmp_path, allowance, finding_status, result_status
    ):
        """+/-0.0125 mm per edge lands exactly on the inclusive limits; +/-0.025 mm breaches all four."""
        pcb = _create_pcb_with_smd_footprints(
            tmp_path, [{"ref": "R1", "pads": _chip_pads(0.625, 0.800, 1.500)}]
        )
        _write_lead_spec(tmp_path, _boundary_yaml("R1", allowance=(allowance, "Assumption")))

        result = _run_smd_land_pattern(pcb)

        assert result.status == result_status
        (finding,) = result.data["components"]
        assert finding["status"] == finding_status
        assert finding["finished"]["status"] == finding_status
        # The budget is a property of the artwork: the declared allowance never changes it.
        assert finding["edge_budget"] == _BOUNDARY_ENTRY
        assert result.data["edge_budget"]["max_edge_allowance_mm"] == 0.0125
        assert _BOUNDARY_SEGMENT in result.details.splitlines()[0]
        if finding_status == "pass":
            for feature in ("pad 1 depth_mm", "pad 2 depth_mm", "inner_gap_mm", "outer_span_mm"):
                assert self._feature(finding["finished"], feature)["margin_mm"] == 0.0
        else:
            assert finding["mismatched_fields"] == [
                "pad 1 depth_mm (finished)",
                "pad 2 depth_mm (finished)",
                "inner_gap_mm (finished)",
                "outer_span_mm (finished)",
            ]

    @staticmethod
    def _feature(check: dict, feature: str) -> dict:
        (record,) = [r for r in check["features"] if r["feature"] == feature]
        return record

    def test_unequal_lands_name_the_one_depth_that_limits(self, tmp_path):
        """A 0.650 mm pad 2 clears both depth bounds by 0.050 mm; only pad 1's 0.025 mm remains."""
        limits = {
            "pad_depth": (0.60, 0.70),
            "pad_width": (0.75, 0.85),
            "inner_gap": (0.80, 0.95),
            "outer_span": (2.05, 2.20),
        }
        pcb = _create_pcb_with_smd_footprints(
            tmp_path,
            [{"ref": "R1", "pads": _chip_pads(0.625, 0.800, 1.500, pad2_size=(0.650, 0.800))}],
        )
        _write_lead_spec(tmp_path, _boundary_yaml("R1", limits=limits))

        result = _run_smd_land_pattern(pcb)

        assert result.status == "OK"
        (finding,) = result.data["components"]
        assert finding["status"] == "pass"
        # gap 0.8625 and span 2.1375 come from the two actual lands and clear by 0.0625 mm.
        assert self._feature(finding["artwork"], "inner_gap_mm")["margin_mm"] == 0.0625
        assert self._feature(finding["artwork"], "outer_span_mm")["margin_mm"] == 0.0625
        assert self._feature(finding["artwork"], "pad 2 depth_mm")["margin_mm"] == 0.05
        budget = finding["edge_budget"]
        assert budget["status"] == "pass" and budget["max_edge_allowance_mm"] == 0.0125
        assert budget["limiting"] == [
            {"feature": "pad 1 depth_mm", "bound": "min", "limit_mm": 0.60}
        ]
        assert "limited by pad 1 depth_mm >= 0.6000 mm;" in result.details

    def test_a_nominal_out_of_window_site_has_no_budget_and_withholds_the_board_budget(
        self, tmp_path
    ):
        """R2's 0.59 mm lands sit under the 0.60 mm depth minimum: no negative budget, no board budget."""
        pcb = _create_pcb_with_smd_footprints(
            tmp_path,
            [
                {"ref": "R1", "pads": _chip_pads(0.625, 0.800, 1.500)},
                {"ref": "R2", "pads": _chip_pads(0.59, 0.800, 1.500)},
                {"ref": "R3", "pads": _chip_pads(0.625, 0.800, 1.500)},
            ],
        )
        _write_lead_spec(tmp_path, _boundary_yaml("R1-R3"))

        result = _run_smd_land_pattern(pcb)

        assert result.status == "FAIL"
        assert result.message == "SMD land pattern mismatch on 1 component(s): R2"
        by_ref = _by_reference(result)
        assert by_ref["R1"]["edge_budget"] == _BOUNDARY_ENTRY
        assert by_ref["R3"]["edge_budget"] == _BOUNDARY_ENTRY
        r2 = by_ref["R2"]
        assert r2["status"] == "fail"
        assert r2["mismatched_fields"] == ["pad 1 depth_mm (artwork)", "pad 2 depth_mm (artwork)"]
        assert r2["edge_budget"] == {
            "basis": "derived_design_budget",
            "status": "fail",
            "max_edge_allowance_mm": None,
            "limiting": [],
            "failed": [
                {"feature": "pad 1 depth_mm", "bound": "min", "limit_mm": 0.60},
                {"feature": "pad 2 depth_mm", "bound": "min", "limit_mm": 0.60},
            ],
            "reason": "nominal artwork lies outside its declared limits: pad 1 depth_mm, pad 2 depth_mm",
        }
        assert result.data["edge_budget"] == {
            "basis": "derived_design_budget",
            "max_edge_allowance_mm": None,
            "limiting_references": [],
            "failed_references": ["R2"],
            "unassessed_references": [],
        }
        (r2_line,) = [line for line in result.details.splitlines() if line.startswith("R2 ")]
        assert (
            "edge budget: none (nominal artwork outside its declared limits: "
            "pad 1 depth_mm >= 0.6000 mm, pad 2 depth_mm >= 0.6000 mm); "
            "nominal drawing fit: fail (pad 1 depth_mm, pad 2 depth_mm, outer_span_mm); "
            "artwork within drawing limits: fail (pad 1 depth_mm 0.5900 mm vs >= 0.6000 mm, "
            "margin -0.0100 mm; pad 2 depth_mm 0.5900 mm vs >= 0.6000 mm, margin -0.0100 mm)"
        ) in r2_line
        (r1_line,) = [line for line in result.details.splitlines() if line.startswith("R1 ")]
        assert _BOUNDARY_SEGMENT in r1_line

    def test_unmeasurable_artwork_leaves_the_budget_unassessed(self, tmp_path):
        """A 45-degree land has no depth to margin: the budget is unassessed with the finding's reason."""
        pcb = _create_pcb_with_smd_footprints(
            tmp_path,
            [
                {
                    "ref": "R1",
                    "pads": [
                        _smd_chip_pad("1", -0.75, 0.0, 0.625, 0.800, rotation=45.0),
                        _smd_chip_pad("2", 0.75, 0.0, 0.625, 0.800),
                    ],
                }
            ],
        )
        _write_lead_spec(tmp_path, _boundary_yaml("R1"))

        result = _run_smd_land_pattern(pcb)

        assert result.status == "WARN"
        (finding,) = result.data["components"]
        assert finding["status"] == "unassessed"
        assert "artwork" not in finding
        assert finding["edge_budget"] == {
            "basis": "derived_design_budget",
            "status": "unassessed",
            "max_edge_allowance_mm": None,
            "limiting": [],
            "failed": [],
            "reason": finding["reason"],
        }
        assert "not axis-aligned" in finding["edge_budget"]["reason"]
        assert result.data["edge_budget"] == {
            "basis": "derived_design_budget",
            "max_edge_allowance_mm": None,
            "limiting_references": [],
            "failed_references": [],
            "unassessed_references": ["R1"],
        }

    def test_board_budget_takes_the_tightest_placement_and_names_every_reference_tied(
        self, tmp_path
    ):
        """R3 and R4 plot 0.760 mm widths, 0.010 mm inside the window: they set the board budget."""
        pcb = _create_pcb_with_smd_footprints(
            tmp_path,
            [
                {"ref": "R1", "pads": _chip_pads(0.625, 0.800, 1.500)},
                {"ref": "R2", "pads": _chip_pads(0.625, 0.800, 1.500)},
                {"ref": "R3", "pads": _chip_pads(0.625, 0.760, 1.500)},
                {"ref": "R4", "pads": _chip_pads(0.625, 0.760, 1.500)},
            ],
        )
        _write_lead_spec(tmp_path, _boundary_yaml("R1-R4"))

        result = _run_smd_land_pattern(pcb)

        assert result.status == "OK"
        by_ref = _by_reference(result)
        for ref in ("R3", "R4"):
            assert by_ref[ref]["status"] == "pass"
            # The nominal 0.800 mm width still mismatches, but the dimension is limited.
            assert by_ref[ref]["nominal"]["mismatched_fields"] == [
                "pad 1 width_mm",
                "pad 2 width_mm",
            ]
            assert by_ref[ref]["edge_budget"]["max_edge_allowance_mm"] == 0.005
            assert by_ref[ref]["edge_budget"]["limiting"] == [
                {"feature": "pad 1 width_mm", "bound": "min", "limit_mm": 0.75},
                {"feature": "pad 2 width_mm", "bound": "min", "limit_mm": 0.75},
            ]
        assert result.data["edge_budget"] == {
            "basis": "derived_design_budget",
            "max_edge_allowance_mm": 0.005,
            "limiting_references": ["R3", "R4"],
            "failed_references": [],
            "unassessed_references": [],
        }

    def test_a_feature_exactly_on_its_bound_leaves_a_zero_budget(self, tmp_path):
        pcb = _create_pcb_with_smd_footprints(
            tmp_path, [{"ref": "R1", "pads": _chip_pads(0.625, 0.750, 1.500)}]
        )
        _write_lead_spec(tmp_path, _boundary_yaml("R1"))

        result = _run_smd_land_pattern(pcb)

        assert result.status == "OK"
        (finding,) = result.data["components"]
        assert self._feature(finding["artwork"], "pad 1 width_mm")["margin_mm"] == 0.0
        budget = finding["edge_budget"]
        assert budget["status"] == "pass" and budget["max_edge_allowance_mm"] == 0.0
        assert budget["limiting"] == [
            {"feature": "pad 1 width_mm", "bound": "min", "limit_mm": 0.75},
            {"feature": "pad 2 width_mm", "bound": "min", "limit_mm": 0.75},
        ]
        assert result.data["edge_budget"]["max_edge_allowance_mm"] == 0.0
        assert "edge budget: <= 0.000000 mm per edge (derived design budget" in result.details

    @pytest.mark.parametrize(
        ("layer", "rotation"), [("F.Cu", 0), ("F.Cu", 90), ("B.Cu", 0), ("B.Cu", 90)]
    )
    def test_edge_budget_is_invariant_to_rotation_and_back_flip(self, tmp_path, layer, rotation):
        pcb = _create_pcb_with_smd_footprints(
            tmp_path,
            [
                {
                    "ref": "R1",
                    "layer": layer,
                    "rotation": rotation,
                    "pads": _chip_pads(0.625, 0.800, 1.500, rotation=rotation, side=layer[0]),
                },
                {"ref": "R2", "pads": _chip_pads(0.625, 0.800, 1.500)},
            ],
        )
        _write_lead_spec(tmp_path, _boundary_yaml("R1-R2"))

        result = _run_smd_land_pattern(pcb)

        by_ref = _by_reference(result)
        assert by_ref["R1"]["edge_budget"] == _BOUNDARY_ENTRY
        assert by_ref["R2"]["edge_budget"] == _BOUNDARY_ENTRY
        assert result.data["edge_budget"]["limiting_references"] == ["R1", "R2"]

    def test_a_nominal_only_pattern_emits_no_edge_budget(self, tmp_path):
        pcb = _create_pcb_with_smd_footprints(
            tmp_path, [{"ref": "R1", "pads": _chip_pads(0.625, 0.800, 1.500)}]
        )
        _write_lead_spec(
            tmp_path,
            _limited_land_pattern_yaml(
                "R1",
                _BOUNDARY_MPN,
                depth=0.625,
                width=0.800,
                pitch=1.500,
                source=_BOUNDARY_SOURCE,
                limits=None,
            ),
        )

        result = _run_smd_land_pattern(pcb)

        assert result.status == "OK"
        (finding,) = result.data["components"]
        assert finding["status"] == "pass"
        assert "edge_budget" not in finding
        assert "edge_budget" not in result.data
        assert "edge budget" not in result.details

    # A width-only window whose exact budget, (0.825155 - 0.800) / 2 = 0.0125775 mm,
    # is not representable in the record's six decimals: rounding to nearest
    # publishes 0.012578 mm (and four decimals 0.0126 mm), both of which the
    # inclusive finished check rejects.
    @staticmethod
    def _width_window_yaml(allowance: float | None = None) -> str:
        return _boundary_yaml(
            "R1",
            limits={"pad_width": (0.75, 0.8252)},
            allowance=None if allowance is None else (allowance, "Assumption"),
        ).replace("max_mm: 0.8252", "max_mm: 0.825155")

    def _width_window_result(self, root: Path, allowance: float | None = None):
        root.mkdir()
        pcb = _create_pcb_with_smd_footprints(
            root, [{"ref": "R1", "pads": _chip_pads(0.625, 0.800, 1.500)}]
        )
        _write_lead_spec(root, self._width_window_yaml(allowance))
        return _run_smd_land_pattern(pcb)

    def test_every_published_budget_passes_the_finished_check_when_supplied_back(self, tmp_path):
        """Site JSON, board JSON and the text figure are each a usable ``fab_edge_allowance_mm``."""
        result = self._width_window_result(tmp_path / "derive")

        assert result.status == "OK"
        (finding,) = result.data["components"]
        site = finding["edge_budget"]["max_edge_allowance_mm"]
        board = result.data["edge_budget"]["max_edge_allowance_mm"]
        # Rounded down from 0.0125775, never to the nearest 0.012578.
        assert site == board == 0.012577
        assert finding["edge_budget"]["limiting"] == [
            {"feature": "pad 1 width_mm", "bound": "max", "limit_mm": 0.825155},
            {"feature": "pad 2 width_mm", "bound": "max", "limit_mm": 0.825155},
        ]
        (text,) = re.findall(r"edge budget: <= (\d+\.\d+) mm per edge", result.details)
        assert text == "0.012577"
        report = smd_edge_budget_report_lines(result.data)
        (board_text,) = re.findall(r"board edge budget: <= (\d+\.\d+) mm", report[0])
        assert board_text == "0.012577"

        for name, copied in (
            ("site", site),
            ("board", board),
            ("text", float(text)),
            ("report", float(board_text)),
        ):
            supplied = self._width_window_result(tmp_path / name, copied)
            (again,) = supplied.data["components"]
            assert supplied.status == "OK", name
            assert again["finished"]["status"] == "pass", name
            assert all(r["margin_mm"] >= 0 for r in again["finished"]["features"]), name
            assert again["edge_budget"] == finding["edge_budget"]

        # The budget is tight: the next representable step is already outside the window.
        beyond = self._width_window_result(tmp_path / "beyond", 0.012578)
        (over,) = beyond.data["components"]
        assert beyond.status == "FAIL"
        assert over["mismatched_fields"] == [
            "pad 1 width_mm (finished)",
            "pad 2 width_mm (finished)",
        ]

    def test_the_budget_is_derived_from_exact_margins_not_the_display_rounded_ones(self):
        """Display margins of 0.025155 mm hide an exact 0.0251546 mm: the budget rounds down from the latter."""
        from decimal import Decimal

        from kicad_tools.export.preflight import _SmdLimitCheck

        artwork = _SmdLimitCheck(
            {
                "status": "pass",
                "features": [
                    {
                        "feature": "pad 1 width_mm",
                        "status": "pass",
                        "bound": "max",
                        "limit_mm": 0.825155,
                        "margin_mm": 0.025155,
                    }
                ],
            }
        )
        artwork.exact_margins = [Decimal("0.0251546")]

        assert _smd_edge_budget(artwork)["max_edge_allowance_mm"] == 0.012577
        # A hand-built record without exact margins still never rounds up.
        assert _smd_edge_budget(dict(artwork))["max_edge_allowance_mm"] == 0.012577

    def test_text_report_lines_carry_the_budget_of_a_passing_board(self, tmp_path):
        """``kct export`` prints no ``details`` for an OK check; these lines are what it prints instead."""
        result = self._width_window_result(tmp_path / "pass")

        assert result.status == "OK"
        assert smd_edge_budget_report_lines(result.data) == [
            "board edge budget: <= 0.012577 mm per edge (derived design budget, not a "
            "fabricator capability) limited by R1",
            f"R1 [{_BOUNDARY_MPN}]: edge budget: <= 0.012577 mm per edge (derived design "
            "budget, not a fabricator capability) limited by pad 1 width_mm <= 0.8252 mm, "
            "pad 2 width_mm <= 0.8252 mm",
        ]
        assert smd_edge_budget_report_lines(result.data, sites=False) == [
            "board edge budget: <= 0.012577 mm per edge (derived design budget, not a "
            "fabricator capability) limited by R1"
        ]

    def test_text_report_lines_are_empty_without_design_limits(self):
        assert smd_edge_budget_report_lines(None) == []
        assert smd_edge_budget_report_lines({"components": [{"reference": "R1"}]}) == []

    def test_an_unassessed_site_states_its_budget_status_in_details_and_the_report(self, tmp_path):
        """A 45-degree land: the detail line and the report both say the budget is unassessed."""
        pcb = _create_pcb_with_smd_footprints(
            tmp_path,
            [
                {
                    "ref": "R1",
                    "pads": [
                        _smd_chip_pad("1", -0.75, 0.0, 0.625, 0.800, rotation=45.0),
                        _smd_chip_pad("2", 0.75, 0.0, 0.625, 0.800),
                    ],
                }
            ],
        )
        _write_lead_spec(tmp_path, _boundary_yaml("R1"))

        result = _run_smd_land_pattern(pcb)

        (finding,) = result.data["components"]
        line = result.details.splitlines()[0]
        assert line.startswith(f"R1 [{_BOUNDARY_MPN}]: unassessed: {finding['reason']}")
        assert line.endswith("; edge budget unassessed: same reason")
        report = smd_edge_budget_report_lines(result.data)
        assert report[0] == "board edge budget: none (unassessed: R1)"
        assert report[1] == f"R1 [{_BOUNDARY_MPN}]: edge budget unassessed: {finding['reason']}"

    def test_a_failing_site_withholds_the_board_budget_in_the_report(self, tmp_path):
        pcb = _create_pcb_with_smd_footprints(
            tmp_path,
            [
                {"ref": "R1", "pads": _chip_pads(0.625, 0.800, 1.500)},
                {"ref": "R2", "pads": _chip_pads(0.590, 0.800, 1.500)},
            ],
        )
        _write_lead_spec(tmp_path, _boundary_yaml("R1") + _boundary_yaml("R2"))

        result = _run_smd_land_pattern(pcb)

        assert smd_edge_budget_report_lines(result.data, sites=False) == [
            "board edge budget: none (nominal artwork outside its declared limits: R2)"
        ]

    def test_a_site_whose_limited_pattern_was_dropped_withholds_the_board_budget(self, tmp_path):
        """R2 declares limits but its drawing source is missing: unassessed, never an overstated board budget."""
        pcb = _create_pcb_with_smd_footprints(
            tmp_path,
            [
                {"ref": "R1", "pads": _chip_pads(0.625, 0.800, 1.500)},
                {"ref": "R2", "pads": _chip_pads(0.625, 0.800, 1.500)},
            ],
        )
        r2 = _boundary_yaml("R2").replace(f'      source: "{_BOUNDARY_SOURCE}"\n', "")
        assert r2 != _boundary_yaml("R2")
        _write_lead_spec(tmp_path, _boundary_yaml("R1") + r2)

        result = _run_smd_land_pattern(pcb)

        by_ref = _by_reference(result)
        assert by_ref["R2"]["status"] == "unassessed"
        assert by_ref["R2"]["edge_budget"]["status"] == "unassessed"
        assert result.data["edge_budget"]["max_edge_allowance_mm"] is None
        assert result.data["edge_budget"]["unassessed_references"] == ["R2"]

    def test_abbreviated_site_lines_keep_the_governing_site_visible(self):
        """With more sites than the line cap, the site that sets the board budget is still listed."""

        def site(ref, budget):
            return {
                "reference": ref,
                "mpn": "M",
                "status": "pass",
                "edge_budget": {
                    "basis": "derived_design_budget",
                    "status": "pass",
                    "max_edge_allowance_mm": budget,
                    "limiting": [{"feature": "pad 1 width_mm", "bound": "max", "limit_mm": 0.8}],
                    "failed": [],
                    "reason": None,
                },
            }

        components = [site(f"R{n}", 0.01) for n in range(1, 41)] + [site("R41", 0.005)]
        data = {
            "components": components,
            "edge_budget": {
                "basis": "derived_design_budget",
                "max_edge_allowance_mm": 0.005,
                "limiting_references": ["R41"],
                "failed_references": [],
                "unassessed_references": [],
            },
        }

        report = smd_edge_budget_report_lines(data)

        assert any(line.startswith("R41 ") for line in report)
        assert report[-1] == "(and 1 more sites in data.components)"

    @pytest.mark.parametrize("limited", [True, False])
    def test_kct_export_text_prints_the_budget_on_a_passing_board(
        self, tmp_path, monkeypatch, capsys, limited
    ):
        """The public text report shows the budget when the check is OK, and nothing new without limits."""
        from kicad_tools.cli.export_cmd import main as export_main
        from kicad_tools.export import manufacturing

        root = tmp_path / "board"
        root.mkdir()
        pcb = _create_pcb_with_smd_footprints(
            root, [{"ref": "R1", "pads": _chip_pads(0.625, 0.800, 1.500)}]
        )
        _write_lead_spec(
            root,
            self._width_window_yaml()
            if limited
            else _limited_land_pattern_yaml(
                "R1",
                _BOUNDARY_MPN,
                depth=0.625,
                width=0.800,
                pitch=1.500,
                source=_BOUNDARY_SOURCE,
                limits=None,
            ),
        )
        result = _run_smd_land_pattern(pcb)
        assert result.status == "OK"

        def fake_export(self, output_dir=None):
            return manufacturing.ManufacturingResult(
                output_dir=Path(output_dir), preflight_results=[result]
            )

        monkeypatch.setattr(manufacturing.ManufacturingPackage, "export", fake_export)

        rc = export_main([str(pcb), "--mfr", "jlcpcb", "-o", str(tmp_path / "out"), "--no-report"])

        console = capsys.readouterr().out
        assert rc == 0
        assert f"[OK]   assembly_smd_land_pattern: {result.message}" in console
        budget_lines = [line.strip() for line in console.splitlines() if "edge budget" in line]
        assert budget_lines == (smd_edge_budget_report_lines(result.data) if limited else [])
        assert bool(budget_lines) is limited

    def test_a_min_bound_at_or_below_zero_cannot_bind(self):
        """The span is floored at zero, so a ``min`` bound of 0 mm never constrains an edge."""
        artwork = {
            "status": "pass",
            "features": [
                {
                    "feature": "gap 1-2",
                    "status": "pass",
                    "bound": "min",
                    "limit_mm": 0.0,
                    "margin_mm": 0.5,
                },
                {
                    "feature": "pad 1 width",
                    "status": "pass",
                    "bound": "max",
                    "limit_mm": 0.60,
                    "margin_mm": 0.02,
                },
            ],
        }
        budget = _smd_edge_budget(artwork)
        assert budget["status"] == "pass" and budget["max_edge_allowance_mm"] == 0.01
        assert budget["limiting"] == [{"feature": "pad 1 width", "bound": "max", "limit_mm": 0.60}]

        only_unbindable = {"status": "pass", "features": [artwork["features"][0]]}
        budget = _smd_edge_budget(only_unbindable)
        assert budget["status"] == "unassessed" and budget["max_edge_allowance_mm"] is None
        assert budget["reason"] == "no declared limit can constrain a copper edge"


# ---------------------------------------------------------------------------
# PreflightChecker -- numbered multi-pad SMD land patterns (Issue #11021)
# ---------------------------------------------------------------------------

# Hanxia HX PZ2.54-1x6P TP-YQ (LCSC C41417363), Type A top view: six 1.02 x
# 3.20 mm rectangular lands on a 2.54 mm pin pitch, odd pins centred +1.60 mm
# across the mating row and even pins -1.60 mm.  Type B reverses the two rows.
_HEADER_MPN = "PZ2.54-1x6P TP-YQ"
_HEADER_SOURCE = "Hanxia HX PZ2.54-1x6P TP-YQ drawing, page 1"
_HEADER_LIB = "Connector_Hanxia_HX:HX_PZ2.54-1x6P_TP-YQ"
_HEADER_PITCH_MM = 2.54
_HEADER_ROW_OFFSET_MM = 1.60
_HEADER_LAND_W_MM = 1.02  # along the pin row (footprint-local X)
_HEADER_LAND_H_MM = 3.20  # across the pin row (footprint-local Y)
_HEADER_PINS = ("1", "2", "3", "4", "5", "6")
_COPPER_ONLY_LAYERS = '"F.Cu" "F.Mask"'
_PASTE_ONLY_LAYERS = '"F.Paste"'


def _header_land(position: int, kind: str = "A") -> tuple[float, float]:
    """Front-local centre of the *position*-th (1-based) land of a Type A or B header."""
    odd = position % 2 == 1
    positive = odd if kind == "A" else not odd
    return _HEADER_PITCH_MM * (position - 1), _HEADER_ROW_OFFSET_MM * (1.0 if positive else -1.0)


def _header_pad(
    number: str,
    x: float,
    y: float,
    *,
    w: float = _HEADER_LAND_W_MM,
    h: float = _HEADER_LAND_H_MM,
    rotation: float = 0.0,
    side: str = "F",
    layers: str | None = None,
    shape: str = "rect",
    extra: str = "",
) -> str:
    """Format one header pad; *extra* carries optional tokens such as paste margins."""
    at = f"{x} {y} {rotation}" if rotation else f"{x} {y}"
    if layers is None:
        layers = f'"{side}.Cu" "{side}.Paste" "{side}.Mask"'
    return (
        f'(pad "{number}" smd {shape} (at {at}) (size {w} {h}) (layers {layers}){extra} (net 0 ""))'
    )


def _header_pads(
    *,
    kind: str = "A",
    side: str = "F",
    rotation: float = 0.0,
    pad_angle: float = 0.0,
    numbers: tuple[str, ...] = _HEADER_PINS,
    drop: str | None = None,
    extra_pad: bool = False,
    layers: str | None = None,
    pad_kw: dict | None = None,
) -> list[str]:
    """The header's pads as KiCad stores them for the given placement.

    Positions follow the Type A/B drawing; *numbers* relabels them in place.
    On ``B.Cu`` KiCad mirrors the local Y and negates the local pad angle; the
    stored pad angle is board-absolute (footprint rotation plus local angle).
    """
    pad_kw = pad_kw or {}
    pads: list[str] = []
    for position, number in enumerate(numbers, start=1):
        if number == drop:
            continue
        x, y = _header_land(position, kind)
        if side == "B":
            y = -y
        w, h = (
            (_HEADER_LAND_H_MM, _HEADER_LAND_W_MM)
            if pad_angle
            else (_HEADER_LAND_W_MM, _HEADER_LAND_H_MM)
        )
        angle = rotation + pad_angle if side == "F" else rotation - pad_angle
        pads.append(
            _header_pad(number, x, y, w=w, h=h, rotation=angle, side=side, layers=layers, **pad_kw)
        )
    if extra_pad:
        x, y = _header_land(7, kind)
        if side == "B":
            y = -y
        pads.append(_header_pad("7", x, y, rotation=rotation, side=side, layers=layers, **pad_kw))
    return pads


def _header_paste_only_pads(
    *, size: tuple[float, float], numbered: bool = True, side: str = "F"
) -> list[str]:
    """Paste-only apertures of *size* centred on every header land."""
    pads = []
    for position in range(1, 7):
        x, y = _header_land(position)
        if side == "B":
            y = -y
        pads.append(
            _header_pad(
                str(position) if numbered else "",
                x,
                y,
                w=size[0],
                h=size[1],
                layers=_PASTE_ONLY_LAYERS,
            )
        )
    return pads


def _header_land_pattern_yaml(
    *, kind: str = "A", paste: tuple[float, float] | None = None, source: str = _HEADER_SOURCE
) -> str:
    """Indent-4 ``land_pattern`` block declaring the six numbered lands of a Type A or B header."""
    lines = ["    land_pattern:\n", f'      source: "{source}"\n', "      pads:\n"]
    for position in range(1, 7):
        x, y = _header_land(position, kind)
        lines.append(
            f"        {position}:\n          shape: rect\n          x_mm: {x:.2f}\n"
            f"          y_mm: {y:.2f}\n          width_mm: {_HEADER_LAND_W_MM}\n"
            f"          height_mm: {_HEADER_LAND_H_MM}\n"
        )
    if paste is not None:
        lines.append(f"      paste:\n        width_mm: {paste[0]}\n        height_mm: {paste[1]}\n")
    return "".join(lines)


def _header_bom_yaml(refs: str, land_pattern: str | None = None, *, mpn: str = _HEADER_MPN) -> str:
    return f"  - ref: {refs}\n    part: {mpn}\n" + (land_pattern or "")


def _header_footprint(ref: str, pads: list[str], **spec) -> dict:
    return {"ref": ref, "lib_id": _HEADER_LIB, "value": "Conn_01x06", "pads": pads, **spec}


def _deviations(record: dict) -> tuple:
    return (record["dx_mm"], record["dy_mm"], record["dwidth_mm"], record["dheight_mm"])


def _by_reference(result) -> dict[str, dict]:
    return {c["reference"]: c for c in result.data["components"]}


class TestPreflightSmdLandPatternNumberedPads:
    """Pin-numbered multi-pad SMD lands against a manufacturer drawing (Issue #11021)."""

    @pytest.mark.parametrize(
        ("layer", "rotation"),
        [
            ("F.Cu", 0),
            ("F.Cu", 90),
            ("F.Cu", 180),
            ("F.Cu", 270),
            ("B.Cu", 0),
            ("B.Cu", 90),
            ("B.Cu", 180),
            ("B.Cu", 270),
        ],
    )
    def test_type_a_passes_identically_on_both_sides_and_all_rotations(
        self, tmp_path, layer, rotation
    ):
        """A Type A header matches its drawing with identical measurements on F.Cu/B.Cu at 0-270 deg."""
        side = layer[0]
        pcb = _create_pcb_with_smd_footprints(
            tmp_path,
            [
                _header_footprint(
                    "J12",
                    _header_pads(side=side, rotation=rotation),
                    layer=layer,
                    rotation=rotation,
                ),
                # Same lands authored with a 90-degree pad angle (size operands swapped).
                _header_footprint("J13", _header_pads(pad_angle=90.0)),
                _header_footprint(
                    "J14",
                    _header_pads(side="B", rotation=90, pad_angle=90.0),
                    layer="B.Cu",
                    rotation=90,
                ),
            ],
        )
        _write_lead_spec(tmp_path, _header_bom_yaml("J12-J14", _header_land_pattern_yaml()))
        before = pcb.read_bytes()

        result = _run_smd_land_pattern(pcb)

        assert pcb.read_bytes() == before
        assert result.status == "OK"
        assert (
            result.message
            == "SMD land pattern verified: all 3 SMD component(s) match declared drawings"
        )
        by_ref = _by_reference(result)
        assert set(by_ref) == {"J12", "J13", "J14"}
        for finding in by_ref.values():
            assert finding["mode"] == "pads"
            assert finding["mpn"] == _HEADER_MPN and finding["mpn_source"] == "bom_entries"
            assert finding["source"] == _HEADER_SOURCE
            assert finding["status"] == "pass"
            assert finding["coverage"] == ["copper"]
            assert finding["reason"] is None and finding["mismatched_fields"] == []
            assert finding["checks"] == {
                "copper": {
                    "status": "pass",
                    "reason": None,
                    "missing_pads": [],
                    "extra_pads": [],
                    "unassessed_pads": [],
                    "mismatched_fields": [],
                }
            }
            assert finding["measured"]["paste"] is None
            assert [p["pad"] for p in finding["measured"]["pads"]] == list(_HEADER_PINS)
            assert all(_deviations(p) == (0.0, 0.0, 0.0, 0.0) for p in finding["measured"]["pads"])
            assert finding["expected"]["pads"][2] == {
                "pad": "3",
                "shape": "rect",
                "x_mm": 5.08,
                "y_mm": 1.6,
                "width_mm": 1.02,
                "height_mm": 3.2,
                "paste": None,
            }
        # The same physical pattern measures identically across side, placement
        # rotation and the pad angle it was authored with.
        reference = by_ref["J12"]["measured"]
        assert all(by_ref[ref]["measured"] == reference for ref in by_ref)
        assert reference["pads"][1] == {
            "pad": "2",
            "status": "pass",
            "shape": "rect",
            "x_mm": 2.54,
            "y_mm": -1.6,
            "width_mm": 1.02,
            "height_mm": 3.2,
            "dx_mm": 0.0,
            "dy_mm": 0.0,
            "dwidth_mm": 0.0,
            "dheight_mm": 0.0,
            "mismatched_fields": [],
        }
        assert (
            f"J12 [{_HEADER_MPN}]: pass per '{_HEADER_SOURCE}'; coverage: copper; copper pass; "
            "6 numbered pad(s) match"
        ) in result.details
        assert "(SMD copper pads; placement rotation and mirroring undone)" in result.details
        json.dumps(result.to_dict())

    @pytest.mark.parametrize(("layer", "rotation"), [("F.Cu", 0), ("B.Cu", 90)])
    def test_wrong_handed_type_b_fails_with_transverse_deviation_on_every_pad(
        self, tmp_path, layer, rotation
    ):
        """Type B has both rows on the wrong side: every pad is off by 3.200 mm across the row."""
        side = layer[0]
        pcb = _create_pcb_with_smd_footprints(
            tmp_path,
            [
                _header_footprint(
                    "J12",
                    _header_pads(kind="B", side=side, rotation=rotation),
                    layer=layer,
                    rotation=rotation,
                ),
                _header_footprint("J13", _header_pads(kind="A")),
            ],
        )
        _write_lead_spec(tmp_path, _header_bom_yaml("J12-J13", _header_land_pattern_yaml()))

        result = _run_smd_land_pattern(pcb)

        assert result.status == "FAIL"
        assert result.message == "SMD land pattern mismatch on 1 component(s): J12"
        by_ref = _by_reference(result)
        wrong = by_ref["J12"]
        assert wrong["status"] == "fail" and wrong["coverage"] == ["copper"]
        assert wrong["mismatched_fields"] == [f"pad {n} y_mm" for n in _HEADER_PINS]
        assert wrong["checks"]["copper"]["status"] == "fail"
        for pin, record in enumerate(wrong["measured"]["pads"], start=1):
            dx, dy, dw, dh = _deviations(record)
            assert (dx, dw, dh) == (0.0, 0.0, 0.0)
            assert abs(dy) == pytest.approx(2 * _HEADER_ROW_OFFSET_MM)
            assert dy == pytest.approx(-3.2 if pin % 2 else 3.2)
            assert record["status"] == "fail"
        assert by_ref["J13"]["status"] == "pass"
        assert (
            f"J12 [{_HEADER_MPN}]: fail per '{_HEADER_SOURCE}'; coverage: copper; "
            "mismatches: pad 1 y_mm, pad 2 y_mm, pad 3 y_mm, pad 4 y_mm, pad 5 y_mm, pad 6 y_mm; "
            "copper fail; pad 1: y_mm -1.6000 (dy_mm -3.2000 mm); "
            "pad 2: y_mm 1.6000 (dy_mm +3.2000 mm)"
        ) in result.details

    def test_type_b_declaration_matches_type_b_footprint(self, tmp_path):
        """The Type B check is about handedness: a Type B drawing accepts the Type B footprint."""
        pcb = _create_pcb_with_smd_footprints(
            tmp_path,
            [
                _header_footprint(
                    "J12",
                    _header_pads(kind="B", side="B", rotation=270),
                    layer="B.Cu",
                    rotation=270,
                )
            ],
        )
        _write_lead_spec(tmp_path, _header_bom_yaml("J12", _header_land_pattern_yaml(kind="B")))

        result = _run_smd_land_pattern(pcb)

        assert result.status == "OK"
        (finding,) = _by_reference(result).values()
        assert finding["status"] == "pass" and finding["mismatched_fields"] == []

    def test_swapped_and_reversed_pin_numbers_fail_on_the_offending_pads_only(self, tmp_path):
        """A two-pin swap deviates only those two lands; reversed numbering deviates all six."""
        pcb = _create_pcb_with_smd_footprints(
            tmp_path,
            [
                _header_footprint("J12", _header_pads(numbers=("2", "1", "3", "4", "5", "6"))),
                _header_footprint(
                    "J13",
                    _header_pads(side="B", rotation=180, numbers=tuple(reversed(_HEADER_PINS))),
                    layer="B.Cu",
                    rotation=180,
                ),
            ],
        )
        _write_lead_spec(tmp_path, _header_bom_yaml("J12-J13", _header_land_pattern_yaml()))

        result = _run_smd_land_pattern(pcb)

        assert result.status == "FAIL"
        by_ref = _by_reference(result)
        swapped = by_ref["J12"]
        assert swapped["mismatched_fields"] == [
            "pad 1 x_mm",
            "pad 1 y_mm",
            "pad 2 x_mm",
            "pad 2 y_mm",
        ]
        deviations = {p["pad"]: _deviations(p) for p in swapped["measured"]["pads"]}
        assert deviations["1"] == (pytest.approx(2.54), pytest.approx(-3.2), 0.0, 0.0)
        assert deviations["2"] == (pytest.approx(-2.54), pytest.approx(3.2), 0.0, 0.0)
        for pin in ("3", "4", "5", "6"):
            assert deviations[pin] == (0.0, 0.0, 0.0, 0.0)

        reversed_finding = by_ref["J13"]
        assert reversed_finding["status"] == "fail"
        assert set(reversed_finding["mismatched_fields"]) == {
            f"pad {n} {field}" for n in _HEADER_PINS for field in ("x_mm", "y_mm")
        }
        assert all(abs(p["dx_mm"]) > 2.53 for p in reversed_finding["measured"]["pads"])
        assert "mismatches: pad 1 x_mm, pad 1 y_mm, pad 2 x_mm, pad 2 y_mm" in result.details

    def test_missing_and_extra_pins_are_listed_and_fail(self, tmp_path):
        """A five-land footprint reports pin 6 missing, a seven-land one reports pad 7 extra."""
        pcb = _create_pcb_with_smd_footprints(
            tmp_path,
            [
                _header_footprint("J12", _header_pads(drop="6")),
                _header_footprint("J13", _header_pads(extra_pad=True)),
                _header_footprint("J14", _header_pads()[:2]),
            ],
        )
        _write_lead_spec(tmp_path, _header_bom_yaml("J12-J14", _header_land_pattern_yaml()))

        result = _run_smd_land_pattern(pcb)

        assert result.status == "FAIL"
        assert result.data["summary"] == {
            "components": 3,
            "passed": 0,
            "failed": 3,
            "unassessed": 0,
        }
        by_ref = _by_reference(result)
        missing = by_ref["J12"]
        assert missing["missing_pads"] == ["6"] and missing["extra_pads"] == []
        assert missing["mismatched_fields"] == ["missing pad 6"]
        assert missing["checks"]["copper"]["missing_pads"] == ["6"]
        assert [p["pad"] for p in missing["measured"]["pads"]] == ["1", "2", "3", "4", "5"]
        assert all(p["status"] == "pass" for p in missing["measured"]["pads"])
        extra = by_ref["J13"]
        assert extra["extra_pads"] == ["7"] and extra["missing_pads"] == []
        assert extra["mismatched_fields"] == ["extra pad 7"]
        assert extra["checks"]["copper"]["extra_pads"] == ["7"]
        assert "7" not in {p["pad"] for p in extra["measured"]["pads"]}
        assert by_ref["J14"]["missing_pads"] == ["3", "4", "5", "6"]
        assert by_ref["J14"]["mismatched_fields"] == [
            "missing pad 3",
            "missing pad 4",
            "missing pad 5",
            "missing pad 6",
        ]
        assert "mismatches: missing pad 6" in result.details
        assert "mismatches: extra pad 7" in result.details

    def test_unmeasurable_pad_is_unassessed_without_failing_its_neighbours(self, tmp_path):
        """A custom-shaped land leaves its own record unassessed; the other five still measure 0.000."""
        pads = _header_pads()
        pads[3] = _header_pad("4", 7.62, 1.6, shape="custom")
        pcb = _create_pcb_with_smd_footprints(tmp_path, [_header_footprint("J12", pads)])
        _write_lead_spec(tmp_path, _header_bom_yaml("J12", _header_land_pattern_yaml()))

        result = _run_smd_land_pattern(pcb)

        assert result.status == "WARN"
        assert result.message == (
            "SMD land pattern unverified: 1 SMD component(s) unassessed "
            "(missing MPN, source, or usable geometry); no failures"
        )
        (finding,) = _by_reference(result).values()
        assert finding["status"] == "unassessed" and finding["coverage"] == []
        assert finding["checks"]["copper"]["status"] == "unassessed"
        assert finding["checks"]["copper"]["unassessed_pads"] == [
            {
                "pad": "4",
                "reason": "pad 4 has unsupported shape 'custom'; "
                "only rect, roundrect, oval and circle pads are assessed",
            }
        ]
        assert finding["reason"] == (
            "pad 4 has unsupported shape 'custom'; only rect, roundrect, oval and circle pads are assessed"
        )
        by_pad = {p["pad"]: p for p in finding["measured"]["pads"]}
        assert by_pad["4"] == {
            "pad": "4",
            "status": "unassessed",
            "reason": finding["reason"],
            "mismatched_fields": [],
        }
        for pin in ("1", "2", "3", "5", "6"):
            assert by_pad[pin]["status"] == "pass"
            assert _deviations(by_pad[pin]) == (0.0, 0.0, 0.0, 0.0)
        assert (
            f"J12 [{_HEADER_MPN}]: unassessed per '{_HEADER_SOURCE}'; coverage: none; "
            "copper unassessed: pad 4 has unsupported shape 'custom'"
        ) in result.details

    def test_skewed_pad_stays_reported_beside_a_confirmed_mismatch(self, tmp_path):
        """A 45-degree land is unassessed; a displaced neighbour still makes the check FAIL."""
        pads = _header_pads()
        pads[3] = _header_pad("4", 7.62, 1.6, rotation=45.0)
        pads[4] = _header_pad("5", 10.66, 1.6)
        pcb = _create_pcb_with_smd_footprints(tmp_path, [_header_footprint("J12", pads)])
        _write_lead_spec(tmp_path, _header_bom_yaml("J12", _header_land_pattern_yaml()))

        result = _run_smd_land_pattern(pcb)

        assert result.status == "FAIL"
        (finding,) = _by_reference(result).values()
        assert finding["status"] == "fail" and finding["coverage"] == ["copper"]
        assert finding["mismatched_fields"] == ["pad 5 x_mm"]
        copper = finding["checks"]["copper"]
        assert copper["status"] == "fail"
        assert copper["unassessed_pads"] == [
            {
                "pad": "4",
                "reason": "pad 4 is rotated 45.00 deg in the footprint frame; "
                "only 90-degree multiples are assessed",
            }
        ]
        assert "pad 4 unassessed: pad 4 is rotated 45.00 deg" in result.details
        assert "pad 5: x_mm 10.6600 (dx_mm +0.5000 mm)" in result.details

    def test_duplicate_pin_number_is_unassessed_for_both_checks(self, tmp_path):
        """Two copper pads numbered 3 cannot be attributed; copper and stencil are both unassessed."""
        pads = _header_pads() + [_header_pad("3", 20.0, 0.0)]
        pcb = _create_pcb_with_smd_footprints(tmp_path, [_header_footprint("J12", pads)])
        _write_lead_spec(
            tmp_path, _header_bom_yaml("J12", _header_land_pattern_yaml(paste=(0.82, 3.0)))
        )

        result = _run_smd_land_pattern(pcb)

        assert result.status == "WARN"
        (finding,) = _by_reference(result).values()
        assert finding["status"] == "unassessed" and finding["coverage"] == []
        attribution = (
            "copper SMD pad number(s) 3 occur more than once on the footprint; "
            "lands cannot be attributed to pin numbers"
        )
        assert finding["checks"]["copper"]["reason"] == attribution
        assert finding["checks"]["stencil"]["status"] == "unassessed"
        assert (
            finding["checks"]["stencil"]["reason"]
            == f"paste apertures cannot be attributed: {attribution}"
        )
        assert finding["reason"] == (
            f"copper: {attribution}; stencil: paste apertures cannot be attributed: {attribution}"
        )

    def test_mixed_copper_layers_are_unassessed(self, tmp_path):
        """A back-side land on a front-side footprint leaves the pattern unassessed."""
        pads = _header_pads()
        pads[2] = _header_pad("3", 5.08, 1.6, side="B")
        pcb = _create_pcb_with_smd_footprints(tmp_path, [_header_footprint("J12", pads)])
        _write_lead_spec(tmp_path, _header_bom_yaml("J12", _header_land_pattern_yaml()))

        result = _run_smd_land_pattern(pcb)

        assert result.status == "WARN"
        (finding,) = _by_reference(result).values()
        assert finding["status"] == "unassessed"
        assert finding["reason"] == "copper SMD pads are on different copper layers (B.Cu, F.Cu)"
        assert finding["measured"] == {"pads": [], "paste": None}

    def test_undeclared_multi_pad_part_stays_out_while_a_declared_mpn_is_borrowed(self, tmp_path):
        """Multi-pad parts need a drawing for their exact MPN; a sole declaration on the MPN is borrowed."""
        pcb = _create_pcb_with_smd_footprints(
            tmp_path,
            [
                _header_footprint("J12", _header_pads()),
                _header_footprint(
                    "J13", _header_pads(side="B", rotation=180), layer="B.Cu", rotation=180
                ),
                _header_footprint("J14", _header_pads(kind="B")),
                {
                    "ref": "Q1",
                    "lib_id": "Package_TO_SOT_SMD:SOT-23",
                    "pads": [
                        _smd_chip_pad("1", -0.95, 1.1, 0.6, 0.7),
                        _smd_chip_pad("2", 0.95, 1.1, 0.6, 0.7),
                        _smd_chip_pad("3", 0.0, -1.1, 0.6, 0.7),
                    ],
                },
            ],
        )
        _write_lead_spec(
            tmp_path,
            _header_bom_yaml("J12", _header_land_pattern_yaml())
            + _header_bom_yaml("J13")
            + _header_bom_yaml("J14", mpn="SYN-OTHER-1X6P")
            + "  - ref: Q1\n    part: SYN-SOT23\n",
        )

        result = _run_smd_land_pattern(pcb)

        by_ref = _by_reference(result)
        assert set(by_ref) == {"J12", "J13"}
        assert by_ref["J12"]["status"] == "pass"
        borrowed = by_ref["J13"]
        assert borrowed["status"] == "pass"
        assert borrowed["mpn"] == _HEADER_MPN and borrowed["source"] == _HEADER_SOURCE
        assert borrowed["expected"] == by_ref["J12"]["expected"]
        assert borrowed["measured"] == by_ref["J12"]["measured"]
        assert result.status == "OK"
        assert (
            result.message
            == "SMD land pattern verified: 2 assessed SMD component(s) match declared drawings. "
            "2 multi-pad SMD component(s) had no applicable land-pattern declaration"
        )

        assert result.data["undeclared_multi_pad_references"] == ["J14", "Q1"]

    def test_undeclared_multi_pad_footprints_report_coverage(self, tmp_path):
        """Without any drawing for its MPN a six-land connector creates no finding, as before."""
        pcb = _create_pcb_with_smd_footprints(
            tmp_path,
            [
                _header_footprint("J12", _header_pads()),
                _header_footprint("J13", _header_pads(kind="B")),
            ],
        )
        _write_lead_spec(tmp_path, _header_bom_yaml("J12-J13"))

        result = _run_smd_land_pattern(pcb)

        assert result.status == "OK"
        assert result.data["components"] == []
        assert (
            result.message == "No SMD land patterns assessed. "
            "2 multi-pad SMD component(s) had no applicable land-pattern declaration"
        )

        assert result.data["undeclared_multi_pad_references"] == ["J12", "J13"]

    def test_undeclared_multi_pad_references_are_in_natural_reference_order(self, tmp_path):
        """The coverage list reads Q1, Q3, Q10 like the sibling ``components`` list (Issue #11241)."""
        pads = [
            _smd_chip_pad("1", -0.95, 1.1, 0.6, 0.7),
            _smd_chip_pad("2", 0.95, 1.1, 0.6, 0.7),
            _smd_chip_pad("3", 0.0, -1.1, 0.6, 0.7),
        ]
        pcb = _create_pcb_with_smd_footprints(
            tmp_path,
            [
                {"ref": ref, "lib_id": "Package_TO_SOT_SMD:SOT-23", "pads": pads}
                for ref in ("Q10", "Q1", "Q3")
            ],
        )
        _write_lead_spec(tmp_path)

        result = _run_smd_land_pattern(pcb)

        assert result.data["undeclared_multi_pad_references"] == ["Q1", "Q3", "Q10"]

    def test_undeclared_multi_pad_references_sort_mixed_prefixes_before_numbers(self, tmp_path):
        """A different prefix sorts ahead of the Q parts instead of interleaving by string."""
        pads = [
            _smd_chip_pad("1", -0.95, 1.1, 0.6, 0.7),
            _smd_chip_pad("2", 0.95, 1.1, 0.6, 0.7),
            _smd_chip_pad("3", 0.0, -1.1, 0.6, 0.7),
        ]
        pcb = _create_pcb_with_smd_footprints(
            tmp_path,
            [
                {"ref": ref, "lib_id": "Package_TO_SOT_SMD:SOT-23", "pads": pads}
                for ref in ("Q10", "C2", "Q3")
            ],
        )
        _write_lead_spec(tmp_path)

        result = _run_smd_land_pattern(pcb)

        assert result.data["undeclared_multi_pad_references"] == ["C2", "Q3", "Q10"]

    def test_two_terminal_declaration_on_a_six_land_footprint_stays_unassessed(self, tmp_path):
        """A scalar two-terminal drawing never verifies a six-land part."""
        pcb = _create_pcb_with_smd_footprints(tmp_path, [_header_footprint("J12", _header_pads())])
        _write_lead_spec(
            tmp_path,
            f"  - ref: J12\n    part: {_HEADER_MPN}\n"
            + _rhc2512_land_pattern_yaml("Stackpole RHC series, page 2"),
        )

        result = _run_smd_land_pattern(pcb)

        assert result.status == "WARN"
        (finding,) = _by_reference(result).values()
        assert finding["status"] == "unassessed"
        assert (
            finding["reason"]
            == "expected 2 copper SMD pads, found 6; only two-terminal SMD chips are assessed"
        )
        assert "mode" not in finding

    @pytest.mark.parametrize(
        ("version", "setup", "fp_extra", "pad_extra", "expected"),
        [
            pytest.param(
                20240108, "", (), " (solder_paste_margin -0.1)", (0.82, 3.0), id="pad-margin"
            ),
            pytest.param(
                20240108, "", ("solder_paste_ratio -0.1",), "", (0.816, 2.56), id="footprint-ratio"
            ),
            pytest.param(
                20240108,
                "    (pad_to_paste_clearance -0.05)\n    (pad_to_paste_clearance_ratio -0.05)\n",
                (),
                "",
                (0.818, 2.78),
                id="board-clearance",
            ),
            pytest.param(
                20240108,
                "",
                ("solder_paste_ratio -0.1",),
                " (solder_paste_margin_ratio 0)",
                (0.816, 2.56),
                id="old-format-zero-inherits",
            ),
            pytest.param(
                20241229,
                "",
                ("solder_paste_ratio -0.1",),
                " (solder_paste_margin_ratio 0)",
                (1.02, 3.2),
                id="new-format-explicit-zero-overrides",
            ),
        ],
    )
    def test_paste_aperture_from_clearance_covers_copper_and_stencil(
        self, tmp_path, version, setup, fp_extra, pad_extra, expected
    ):
        """A declared aperture is checked against the plotted paste: pad, footprint then board clearance."""
        pcb = _create_pcb_with_smd_footprints(
            tmp_path,
            [
                _header_footprint("J12", _header_pads(pad_kw={"extra": pad_extra}), extra=fp_extra),
                _header_footprint(
                    "J13",
                    _header_pads(
                        side="B", rotation=270, pad_angle=90.0, pad_kw={"extra": pad_extra}
                    ),
                    layer="B.Cu",
                    rotation=270,
                    extra=fp_extra,
                ),
            ],
            paste_layers=True,
            version=version,
            setup=setup,
        )
        _write_lead_spec(
            tmp_path, _header_bom_yaml("J12-J13", _header_land_pattern_yaml(paste=expected))
        )

        result = _run_smd_land_pattern(pcb)

        assert result.status == "OK", result.details
        by_ref = _by_reference(result)
        for finding in by_ref.values():
            assert finding["status"] == "pass"
            assert finding["coverage"] == ["copper", "stencil"]
            assert finding["checks"]["copper"]["status"] == "pass"
            assert finding["checks"]["stencil"]["status"] == "pass"
            assert finding["checks"]["stencil"]["reason"] is None
            assert finding["mismatched_fields"] == []
            paste = finding["measured"]["paste"]
            assert [p["pad"] for p in paste] == list(_HEADER_PINS)
            for record in paste:
                assert record["status"] == "pass" and record["aperture"] == "pad"
                assert (record["width_mm"], record["height_mm"]) == pytest.approx(expected)
                assert _deviations(record) == (0.0, 0.0, 0.0, 0.0)
            assert finding["expected"]["pads"][3]["paste"] == {
                "shape": "rect",
                "x_mm": 7.62,
                "y_mm": -1.6,
                "width_mm": pytest.approx(expected[0]),
                "height_mm": pytest.approx(expected[1]),
            }
        assert by_ref["J12"]["measured"] == by_ref["J13"]["measured"]
        assert "coverage: copper, stencil; copper pass; stencil pass" in result.details
        json.dumps(result.to_dict())

    def test_paste_only_pads_supply_the_stencil_aperture(self, tmp_path):
        """A copper land without paste takes its aperture from a numbered or contained unnumbered pad."""
        reduced = (0.82, 3.0)
        split = (
            _header_pads(layers=_COPPER_ONLY_LAYERS)
            + [
                _header_pad("", -0.25, 1.6, w=0.4, h=3.0, layers=_PASTE_ONLY_LAYERS),
                _header_pad("", 0.25, 1.6, w=0.4, h=3.0, layers=_PASTE_ONLY_LAYERS),
            ]
            + _header_paste_only_pads(size=reduced, numbered=False)[1:]
        )
        pcb = _create_pcb_with_smd_footprints(
            tmp_path,
            [
                _header_footprint(
                    "J12",
                    _header_pads(layers=_COPPER_ONLY_LAYERS)
                    + _header_paste_only_pads(size=reduced),
                ),
                _header_footprint(
                    "J13",
                    _header_pads(layers=_COPPER_ONLY_LAYERS)
                    + _header_paste_only_pads(size=reduced, numbered=False),
                ),
                _header_footprint("J14", _header_pads(layers=_COPPER_ONLY_LAYERS)),
                _header_footprint("J15", split),
            ],
            paste_layers=True,
        )
        _write_lead_spec(
            tmp_path, _header_bom_yaml("J12-J15", _header_land_pattern_yaml(paste=reduced))
        )

        result = _run_smd_land_pattern(pcb)

        by_ref = _by_reference(result)
        for ref in ("J12", "J13"):
            finding = by_ref[ref]
            assert finding["status"] == "pass" and finding["coverage"] == ["copper", "stencil"]
            assert all(p["aperture"] == "paste_only_pad" for p in finding["measured"]["paste"])
        assert by_ref["J12"]["measured"]["paste"] == by_ref["J13"]["measured"]["paste"]

        bare = by_ref["J14"]
        assert bare["status"] == "fail"
        assert bare["checks"]["copper"]["status"] == "pass"
        assert bare["checks"]["stencil"]["status"] == "fail"
        assert bare["checks"]["stencil"]["missing_pads"] == list(_HEADER_PINS)
        assert bare["mismatched_fields"] == [
            f"stencil pad {n} paste aperture missing" for n in _HEADER_PINS
        ]
        assert all(p["aperture"] is None for p in bare["measured"]["paste"])
        assert "stencil pad 1 has no paste aperture" in result.details

        windows = by_ref["J15"]
        assert windows["status"] == "unassessed" and windows["coverage"] == ["copper"]
        assert windows["checks"]["copper"]["status"] == "pass"
        assert windows["checks"]["stencil"]["status"] == "unassessed"
        assert windows["checks"]["stencil"]["unassessed_pads"] == [
            {
                "pad": "1",
                "reason": "pad 1 has 2 split paste windows; only a single aperture per land is assessed",
            }
        ]
        assert [p["status"] for p in windows["measured"]["paste"]] == [
            "unassessed",
            "pass",
            "pass",
            "pass",
            "pass",
            "pass",
        ]

    def test_wrong_paste_size_fails_the_stencil_check_only(self, tmp_path):
        """Copper that matches but a reduced stencil that does not fails on stencil alone."""
        pcb = _create_pcb_with_smd_footprints(
            tmp_path,
            [
                _header_footprint(
                    "J12", _header_pads(pad_kw={"extra": " (solder_paste_margin -0.1)"})
                )
            ],
            paste_layers=True,
        )
        _write_lead_spec(
            tmp_path, _header_bom_yaml("J12", _header_land_pattern_yaml(paste=(0.70, 2.80)))
        )

        result = _run_smd_land_pattern(pcb)

        assert result.status == "FAIL"
        (finding,) = _by_reference(result).values()
        assert finding["status"] == "fail" and finding["coverage"] == ["copper", "stencil"]
        assert finding["checks"]["copper"]["status"] == "pass"
        assert finding["checks"]["stencil"]["status"] == "fail"
        assert finding["mismatched_fields"] == [
            f"stencil pad {n} {field}" for n in _HEADER_PINS for field in ("width_mm", "height_mm")
        ]
        for record in finding["measured"]["paste"]:
            assert record["width_mm"] == pytest.approx(0.82)
            assert record["height_mm"] == pytest.approx(3.0)
            assert _deviations(record) == (0.0, 0.0, pytest.approx(0.12), pytest.approx(0.20))
        assert all(p["status"] == "pass" for p in finding["measured"]["pads"])
        assert (
            "mismatches: stencil pad 1 width_mm, stencil pad 1 height_mm, stencil pad 2 width_mm"
        ) in result.details
        assert (
            "stencil pad 1: width_mm 0.8200 (dwidth_mm +0.1200 mm), "
            "height_mm 3.0000 (dheight_mm +0.2000 mm)"
        ) in result.details
        json.dumps(result.to_dict())

    @pytest.mark.parametrize(
        ("paste_layers", "manufacturer", "reason_fragment"),
        [
            pytest.param(
                False, "jlcpcb", "board layer table declares no F.Paste layer", id="no-paste-layer"
            ),
            pytest.param(
                True,
                "oshpark",
                "the oshpark preset does not plot solder paste",
                id="paste-less-preset",
            ),
        ],
    )
    def test_missing_stencil_evidence_leaves_stencil_unassessed(
        self, tmp_path, paste_layers, manufacturer, reason_fragment
    ):
        """Without a plotted paste layer the copper check still runs; the stencil is reported unassessed."""
        passing = _header_footprint(
            "J12", _header_pads(pad_kw={"extra": " (solder_paste_margin -0.1)"})
        )
        failing = _header_footprint(
            "J13", _header_pads(kind="B", pad_kw={"extra": " (solder_paste_margin -0.1)"})
        )
        land_pattern = _header_land_pattern_yaml(paste=(0.82, 3.0))
        warn_dir, fail_dir = tmp_path / "warn", tmp_path / "fail"
        warn_dir.mkdir()
        fail_dir.mkdir()
        warn_pcb = _create_pcb_with_smd_footprints(warn_dir, [passing], paste_layers=paste_layers)
        fail_pcb = _create_pcb_with_smd_footprints(fail_dir, [failing], paste_layers=paste_layers)
        _write_lead_spec(warn_dir, _header_bom_yaml("J12", land_pattern))
        _write_lead_spec(fail_dir, _header_bom_yaml("J13", land_pattern))

        warn = _run_smd_land_pattern(warn_pcb, manufacturer=manufacturer)
        fail = _run_smd_land_pattern(fail_pcb, manufacturer=manufacturer)

        assert warn.status == "WARN"
        (finding,) = _by_reference(warn).values()
        assert finding["status"] == "unassessed" and finding["coverage"] == ["copper"]
        assert finding["checks"]["copper"]["status"] == "pass"
        assert finding["checks"]["stencil"]["status"] == "unassessed"
        assert reason_fragment in finding["checks"]["stencil"]["reason"]
        assert finding["measured"]["paste"] is None
        assert f"stencil unassessed: {finding['checks']['stencil']['reason']}" in warn.details

        assert fail.status == "FAIL"
        (finding,) = _by_reference(fail).values()
        assert finding["status"] == "fail" and finding["coverage"] == ["copper"]
        assert finding["checks"]["copper"]["status"] == "fail"
        assert finding["checks"]["stencil"]["status"] == "unassessed"
        assert finding["mismatched_fields"] == [f"pad {n} y_mm" for n in _HEADER_PINS]

    def test_custom_copper_with_numbered_paste_only_pads_covers_stencil_only(self, tmp_path):
        """Unusable copper leaves the stencil check to run on the numbered paste-only pads."""
        pads = [
            _header_pad(number, x, y, shape="custom", layers=_COPPER_ONLY_LAYERS)
            for number, (x, y) in zip(_HEADER_PINS, map(_header_land, range(1, 7)), strict=True)
        ] + _header_paste_only_pads(size=(0.82, 3.0))
        pcb = _create_pcb_with_smd_footprints(
            tmp_path, [_header_footprint("J12", pads)], paste_layers=True
        )
        _write_lead_spec(
            tmp_path, _header_bom_yaml("J12", _header_land_pattern_yaml(paste=(0.82, 3.0)))
        )

        result = _run_smd_land_pattern(pcb)

        assert result.status == "WARN"
        (finding,) = _by_reference(result).values()
        assert finding["status"] == "unassessed" and finding["coverage"] == ["stencil"]
        assert finding["checks"]["copper"]["status"] == "unassessed"
        assert [p["pad"] for p in finding["checks"]["copper"]["unassessed_pads"]] == list(
            _HEADER_PINS
        )
        assert finding["checks"]["stencil"]["status"] == "pass"
        assert all(p["aperture"] == "paste_only_pad" for p in finding["measured"]["paste"])
        assert (
            "coverage: stencil; copper unassessed: pad 1 has unsupported shape 'custom'"
            in result.details
        )
        assert "; stencil pass" in result.details

    def test_invalid_numbered_declaration_is_isolated_per_row(self, tmp_path):
        """An overlapping-pads declaration is dropped for its row only; the BOM assignment survives."""
        from kicad_tools.export.assembly import AssemblyConfig, AssemblyPackage

        # Pad 2 moved onto pad 1's land: the two declared copper boxes overlap.
        overlapping = _header_land_pattern_yaml().replace(
            "          x_mm: 2.54\n          y_mm: -1.60\n",
            "          x_mm: 0.50\n          y_mm: 1.60\n",
            1,
        )
        pcb = _create_pcb_with_smd_footprints(
            tmp_path,
            [_header_footprint("J12", _header_pads()), _header_footprint("J13", _header_pads())],
        )
        _write_lead_spec(
            tmp_path,
            f"  - ref: J12\n    part: {_HEADER_MPN}\n    lcsc: C41417363\n"
            + overlapping
            + _header_bom_yaml("J13", _header_land_pattern_yaml()),
        )

        checker = PreflightChecker(
            pcb_path=pcb,
            config=PreflightConfig(skip_drc=True, skip_erc=True),
        )
        _spec, spec_errors = checker._load_project_spec()
        assert "invalid land_pattern:" in spec_errors.land_patterns[0]
        assert "pads 1 and 2 overlap" in spec_errors.land_patterns[0]
        assert 1 not in spec_errors.land_patterns

        result = _run_smd_land_pattern(pcb)

        # The invalid row is unassessed on its own; the valid row is still verified.
        assert result.status == "WARN"
        by_ref = _by_reference(result)
        invalid = by_ref["J12"]
        assert invalid["status"] == "unassessed" and invalid["mpn"] == _HEADER_MPN
        assert (
            "invalid land_pattern:" in invalid["reason"]
            and "pads 1 and 2 overlap" in invalid["reason"]
        )
        assert by_ref["J13"]["status"] == "pass"

        package = AssemblyPackage(
            pcb_path=pcb,
            schematic_path=None,
            config=AssemblyConfig(bom_source="pcb", auto_lcsc=False),
        )
        exported = package.export(tmp_path / "assembly")
        with exported.bom_path.open(newline="", encoding="utf-8-sig") as bom:
            assignments = {row["Designator"]: row["LCSC Part #"] for row in csv.DictReader(bom)}
        assert assignments["J12"] == "C41417363"

    def test_strict_export_blocked_and_pcb_stays_byte_identical(self, tmp_path, monkeypatch):
        """A wrong-handed connector blocks strict export without modifying the PCB."""
        from kicad_tools.export import assembly
        from kicad_tools.export.manufacturing import ManufacturingConfig, ManufacturingPackage

        project_dir = tmp_path / "project"
        project_dir.mkdir()
        pcb = _create_pcb_with_smd_footprints(
            project_dir,
            [
                _header_footprint(
                    "J12",
                    _header_pads(
                        kind="B",
                        side="B",
                        rotation=90,
                        pad_kw={"extra": " (solder_paste_margin -0.1)"},
                    ),
                    layer="B.Cu",
                    rotation=90,
                )
            ],
            paste_layers=True,
        )
        _write_lead_spec(
            project_dir, _header_bom_yaml("J12", _header_land_pattern_yaml(paste=(0.82, 3.0)))
        )
        (project_dir / "board.kicad_sch").write_text(
            '(kicad_sch (version 20231120) (generator "eeschema"))'
        )
        (project_dir / "board.kicad_pro").write_text("{}")
        original_bytes = pcb.read_bytes()

        def fake_export(self, output_dir=None):
            od = Path(output_dir) if output_dir else self.config.output_dir
            od.mkdir(parents=True, exist_ok=True)
            return assembly.AssemblyPackageResult(output_dir=od)

        monkeypatch.setattr(assembly.AssemblyPackage, "export", fake_export)
        config = ManufacturingConfig(
            include_report=False,
            strict_preflight=True,
            # The silk pass repairs a Reference text that overlaps a land before
            # preflight runs; it is switched off so the byte comparison below
            # measures only what this check does to the authored board.
            silk_fix=False,
            preflight=PreflightConfig(skip_drc=True, skip_erc=True),
        )
        result = ManufacturingPackage(pcb_path=pcb, manufacturer="jlcpcb", config=config).export(
            tmp_path / "output"
        )

        assert not result.success
        assert any("assembly_smd_land_pattern" in e for e in result.errors)
        (smd,) = [pr for pr in result.preflight_results if pr.name == "assembly_smd_land_pattern"]
        assert smd.status == "FAIL"
        (recorded,) = smd.data["components"]
        assert recorded["status"] == "fail"
        assert recorded["checks"]["copper"]["status"] == "fail"
        assert recorded["checks"]["stencil"]["status"] == "fail"
        assert recorded["coverage"] == ["copper", "stencil"]
        json.dumps(smd.to_dict())
        assert pcb.read_bytes() == original_bytes

    def test_paste_clearance_fields_are_parsed_read_only(self, tmp_path):
        """Pad, footprint and setup paste clearances parse, and stay out of the save edit check."""
        from kicad_tools.schema.pcb import PCB

        pcb_path = _create_pcb_with_smd_footprints(
            tmp_path,
            [
                _header_footprint(
                    "J12",
                    _header_pads(pad_kw={"extra": " (solder_paste_margin -0.1)"}),
                    extra=("solder_paste_margin -0.02", "solder_paste_ratio -0.1"),
                )
            ],
            paste_layers=True,
            setup="    (pad_to_paste_clearance -0.05)\n    (pad_to_paste_clearance_ratio -0.05)\n",
        )
        pcb = PCB.load(pcb_path)
        (fp,) = pcb.footprints
        assert fp.solder_paste_margin == pytest.approx(-0.02)
        assert fp.solder_paste_ratio == pytest.approx(-0.1)
        assert all(p.solder_paste_margin == pytest.approx(-0.1) for p in fp.pads)
        assert all(p.solder_paste_margin_ratio is None for p in fp.pads)
        assert pcb.setup is not None
        assert pcb.setup.pad_to_paste_clearance == pytest.approx(-0.05)
        assert pcb.setup.pad_to_paste_clearance_ratio == pytest.approx(-0.05)
        assert {"F.Paste", "B.Paste"} <= {layer.name for layer in pcb.layers.values()}

        bare = PCB.load(
            _create_pcb_with_smd_footprints(
                tmp_path,
                [_header_footprint("J13", _header_pads())],
                filename="bare.kicad_pcb",
                setup="    (pad_to_mask_clearance 0.05)\n",
            )
        )
        (fp,) = bare.footprints
        assert fp.solder_paste_margin is None and fp.solder_paste_ratio is None
        assert all(
            p.solder_paste_margin is None and p.solder_paste_margin_ratio is None for p in fp.pads
        )
        assert bare.setup is not None
        assert bare.setup.pad_to_mask_clearance == pytest.approx(0.05)
        assert bare.setup.pad_to_paste_clearance is None
        assert bare.setup.pad_to_paste_clearance_ratio is None

        copy = tmp_path / "copy.kicad_pcb"
        pcb.save(copy)
        saved = copy.read_text()
        assert "(solder_paste_margin -0.1)" in saved
        assert "(solder_paste_ratio -0.1)" in saved
        assert "(pad_to_paste_clearance_ratio -0.05)" in saved


# ---------------------------------------------------------------------------
# PreflightChecker -- DRC check
# ---------------------------------------------------------------------------


class TestPreflightDRC:
    """Tests for the DRC check."""

    def test_no_report_warns(self, tmp_path):
        pcb = _create_minimal_pcb(tmp_path)
        checker = PreflightChecker(
            pcb_path=pcb,
            config=PreflightConfig(skip_erc=True),
        )
        results = checker.run_all()
        drc_result = _find_result(results, "drc")
        assert drc_result is not None
        assert drc_result.status == "WARN"

    def test_skip_drc(self, tmp_path):
        pcb = _create_minimal_pcb(tmp_path)
        checker = PreflightChecker(
            pcb_path=pcb,
            config=PreflightConfig(skip_drc=True, skip_erc=True),
        )
        results = checker.run_all()
        drc_result = _find_result(results, "drc")
        assert drc_result is None  # Should not appear when skipped

    # -- Issue #7091: opens and source binding ---------------------------------

    @staticmethod
    def _write_kicad_cli_drc(
        path: Path,
        source: str,
        violations: list | None = None,
        unconnected: list | None = None,
    ) -> Path:
        """Write a kicad-cli-format DRC JSON report."""
        path.write_text(
            json.dumps(
                {
                    "$schema": "https://schemas.kicad.org/drc.v1.json",
                    "source": source,
                    "date": "2026-10-18T00:00:00+0000",
                    "kicad_version": "10.0.6",
                    "coordinate_units": "mm",
                    "violations": violations or [],
                    "unconnected_items": unconnected or [],
                    "schematic_parity": [],
                }
            )
        )
        return path

    @staticmethod
    def _open(severity: str = "error") -> dict:
        return {
            "type": "unconnected_items",
            "severity": severity,
            "description": "Missing connection between items",
            "items": [
                {"description": "Pad 1 [VCC] of C1", "pos": {"x": 1.0, "y": 1.0}},
                {"description": "Pad 1 [VCC] of C2", "pos": {"x": 2.0, "y": 1.0}},
            ],
        }

    def _drc(self, pcb: Path, report: Path) -> PreflightResult:
        checker = PreflightChecker(
            pcb_path=pcb,
            config=PreflightConfig(drc_report_path=str(report)),
        )
        return checker._check_drc()

    def test_unconnected_items_only_fails(self, tmp_path):
        """A report with only error-severity opens FAILs (was OK before #7091)."""
        pcb = _create_minimal_pcb(tmp_path)
        report = self._write_kicad_cli_drc(
            tmp_path / "drc_report.json", "board.kicad_pcb", unconnected=[self._open()] * 3
        )
        result = self._drc(pcb, report)
        assert result.status == "FAIL", result
        assert "0 error(s), 3 unconnected item(s)" in result.message
        assert "unconnected_items" in result.details

    def test_unconnected_items_fail_blocks_export(self, tmp_path):
        """The FAIL is what --strict-preflight blocks on."""
        pcb = _create_minimal_pcb(tmp_path)
        self._write_kicad_cli_drc(
            tmp_path / "drc_report.json", "board.kicad_pcb", unconnected=[self._open()]
        )
        checker = PreflightChecker(pcb_path=pcb, config=PreflightConfig(skip_erc=True))
        results = checker.run_all()
        assert _find_result(results, "drc").status == "FAIL"
        assert PreflightChecker.has_failures(results)

    def test_warning_severity_unconnected_items_do_not_fail(self, tmp_path):
        pcb = _create_minimal_pcb(tmp_path)
        report = self._write_kicad_cli_drc(
            tmp_path / "drc_report.json",
            "board.kicad_pcb",
            unconnected=[self._open("warning")],
        )
        assert self._drc(pcb, report).status == "OK"

    def test_matching_clean_report_ok(self, tmp_path):
        pcb = _create_minimal_pcb(tmp_path)
        report = self._write_kicad_cli_drc(
            tmp_path / "drc_report.json", "/other/host/abs/path/board.kicad_pcb"
        )
        result = self._drc(pcb, report)
        assert result.status == "OK", result
        assert result.message == "DRC: 0 errors, 0 warnings"

    def test_report_for_other_board_warns_auto_discovered(self, tmp_path):
        """The ``*_routed`` sibling's clean report is not evidence for this board."""
        pcb = _create_minimal_pcb(tmp_path, filename="x.kicad_pcb")
        self._write_kicad_cli_drc(tmp_path / "drc_report.json", "x_routed.kicad_pcb")
        checker = PreflightChecker(pcb_path=pcb, config=PreflightConfig(skip_erc=True))
        result = _find_result(checker.run_all(), "drc")
        assert result.status == "WARN", result
        assert result.message == "DRC report is for x_routed.kicad_pcb, not x.kicad_pcb"

    def test_report_for_other_board_warns_explicit(self, tmp_path):
        pcb = _create_minimal_pcb(tmp_path, filename="x.kicad_pcb")
        report = self._write_kicad_cli_drc(
            tmp_path / "custom.json", "C:\\boards\\x_routed.kicad_pcb"
        )
        result = self._drc(pcb, report)
        assert result.status == "WARN"
        assert "x_routed.kicad_pcb" in result.message

    def test_report_without_source_judged_as_before(self, tmp_path):
        pcb = _create_minimal_pcb(tmp_path)
        report = self._write_kicad_cli_drc(
            tmp_path / "drc_report.json", "", unconnected=[self._open()]
        )
        assert self._drc(pcb, report).status == "FAIL"

    def test_text_report_unconnected_items_fail(self, tmp_path):
        """Text ``.rpt`` reports keep opens in ``violations``; still FAIL."""
        pcb = _create_minimal_pcb(tmp_path)
        report = tmp_path / "drc_report.txt"
        report.write_text(
            "** Drc report for board.kicad_pcb **\n"
            "** Created on 2026-10-18T00:00:00 **\n\n"
            "** Found 0 DRC violations **\n\n"
            "** Found 1 unconnected pads **\n"
            "[unconnected_items]: Missing connection between items\n"
            "    Local override; error\n"
            "    @(1.0000 mm, 1.0000 mm): Pad 1 [VCC] of C1\n"
            "    @(2.0000 mm, 1.0000 mm): Pad 1 [VCC] of C2\n\n"
            "** End of Report **\n"
        )
        result = self._drc(pcb, report)
        assert result.status == "FAIL", result
        assert "1 unconnected item(s)" in result.message


# ---------------------------------------------------------------------------
# PreflightChecker -- ERC check
# ---------------------------------------------------------------------------


class TestPreflightERC:
    """Tests for the ERC check."""

    def test_no_report_warns(self, tmp_path):
        pcb = _create_minimal_pcb(tmp_path)
        checker = PreflightChecker(
            pcb_path=pcb,
            config=PreflightConfig(skip_drc=True),
        )
        results = checker.run_all()
        erc_result = _find_result(results, "erc")
        assert erc_result is not None
        assert erc_result.status == "WARN"

    def test_skip_erc(self, tmp_path):
        pcb = _create_minimal_pcb(tmp_path)
        checker = PreflightChecker(
            pcb_path=pcb,
            config=PreflightConfig(skip_drc=True, skip_erc=True),
        )
        results = checker.run_all()
        erc_result = _find_result(results, "erc")
        assert erc_result is None

    # -- Issue #7091: source binding -------------------------------------------

    @staticmethod
    def _write_erc(path: Path, source: str | None) -> Path:
        data: dict = {
            "$schema": "https://schemas.kicad.org/erc.v1.json",
            "kicad_version": "10.0.6",
            "coordinate_units": "mm",
            "sheets": [{"path": "/", "uuid_path": "/", "violations": []}],
        }
        if source is not None:
            data["source"] = source
        path.write_text(json.dumps(data))
        return path

    def _erc(self, tmp_path: Path, sch_name: str, report: Path) -> PreflightResult:
        pcb = _create_minimal_pcb(tmp_path)
        sch = tmp_path / sch_name
        sch.write_text("(kicad_sch)")
        checker = PreflightChecker(
            pcb_path=pcb,
            schematic_path=sch,
            config=PreflightConfig(skip_drc=True, erc_report_path=str(report)),
        )
        return checker._check_erc()

    def test_report_for_other_schematic_warns(self, tmp_path):
        report = self._write_erc(tmp_path / "erc_report.json", "/elsewhere/other.kicad_sch")
        result = self._erc(tmp_path, "board.kicad_sch", report)
        assert result.status == "WARN", result
        assert result.message == "ERC report is for other.kicad_sch, not board.kicad_sch"

    def test_matching_schematic_ok(self, tmp_path):
        report = self._write_erc(tmp_path / "erc_report.json", "board.kicad_sch")
        assert self._erc(tmp_path, "board.kicad_sch", report).status == "OK"

    def test_sourceless_report_no_false_warn(self, tmp_path):
        """``source_file`` falls back to the report's own path; not a mismatch."""
        report = self._write_erc(tmp_path / "erc_report.json", None)
        assert self._erc(tmp_path, "board.kicad_sch", report).status == "OK"

    def test_no_schematic_skips_comparison(self, tmp_path):
        pcb = _create_minimal_pcb(tmp_path)
        report = self._write_erc(tmp_path / "erc_report.json", "other.kicad_sch")
        checker = PreflightChecker(
            pcb_path=pcb,
            config=PreflightConfig(skip_drc=True, erc_report_path=str(report)),
        )
        assert checker._check_erc().status == "OK"

    # -- Issue #11225: exclusions in a text report -------------------------------

    @pytest.mark.parametrize(
        ("severity_line", "status", "message"),
        [
            ("    ; error (excluded)", "OK", "ERC: 0 errors, 0 warnings"),
            ("    ; warning (excluded)", "OK", "ERC: 0 errors, 0 warnings"),
            ("    ; error", "FAIL", "ERC has 1 error(s)"),
            ("    ; warning", "WARN", "ERC passed with 1 warning(s)"),
        ],
    )
    def test_text_report_exclusions(self, tmp_path, severity_line, status, message):
        """kicad-cli marks an excluded entry by suffixing its severity line."""
        report = tmp_path / "erc_report.rpt"
        report.write_text(
            "ERC report (2026-12-01T02:53:33, Encoding UTF8)\n"
            "Report includes: Errors, Warnings, Exclusions\n"
            "\n"
            "***** Sheet /\n"
            "[footprint_link_issues]: Footprint link issue\n"
            f"{severity_line}\n"
            "    @(25.40 mm, 160.02 mm): Symbol J1 [Conn_01x02]\n"
        )

        result = self._erc(tmp_path, "board.kicad_sch", report)

        assert (result.status, result.message) == (status, message), result


# ---------------------------------------------------------------------------
# PreflightChecker -- BOM/PCB match severity
# ---------------------------------------------------------------------------


class TestPreflightBomPcbMatchSeverity:
    """Tests for bom_pcb_match FAIL vs WARN based on mismatch direction."""

    def _make_checker_with_mocks(
        self, monkeypatch, bom_items, pcb_refs, exclude_from_bom=(), board_only=()
    ):
        """Create a PreflightChecker with mocked BOM and PCB data.

        Args:
            monkeypatch: pytest monkeypatch fixture.
            bom_items: list of BOMItem instances for the BOM.
            pcb_refs: list of reference strings for PCB footprints.
            exclude_from_bom: refs whose footprint has ``exclude_from_bom``.
            board_only: refs whose footprint has the ``board_only`` attr flag.
        """
        from unittest.mock import MagicMock

        from kicad_tools.schema.bom import BOM

        checker = PreflightChecker.__new__(PreflightChecker)
        checker.config = PreflightConfig()

        # Mock _pcb with footprints that have .reference attributes
        mock_pcb = MagicMock()
        fps = []
        for ref in pcb_refs:
            fp = MagicMock()
            fp.reference = ref
            # Explicit values: a bare MagicMock attribute is truthy and would
            # silently exempt every footprint.
            fp.exclude_from_bom = ref in exclude_from_bom
            fp.attr_flags = frozenset({"board_only"}) if ref in board_only else frozenset()
            fps.append(fp)
        mock_pcb.footprints = fps
        checker._pcb = mock_pcb

        # Mock _load_bom to return our BOM
        bom = BOM(items=bom_items)
        monkeypatch.setattr(checker, "_load_bom", lambda: bom)

        return checker

    def _make_bom_item(self, reference, **kwargs):
        from kicad_tools.schema.bom import BOMItem

        defaults = {
            "value": "100nF",
            "footprint": "C_0402",
            "lib_id": "Device:C",
        }
        defaults.update(kwargs)
        return BOMItem(reference=reference, **defaults)

    def test_all_match_ok(self, monkeypatch):
        """When BOM and PCB refs match exactly, status is OK."""
        items = [self._make_bom_item("C1"), self._make_bom_item("R1")]
        checker = self._make_checker_with_mocks(monkeypatch, items, ["C1", "R1"])

        result = checker._check_bom_footprint_match()
        assert result.status == "OK"
        assert "2 components" in result.message

    def test_unplaced_components_fail(self, monkeypatch):
        """BOM refs not on PCB (unplaced) should produce FAIL."""
        items = [
            self._make_bom_item("C1"),
            self._make_bom_item("R1"),
            self._make_bom_item("U1"),
        ]
        # PCB only has C1 -- R1 and U1 are unplaced
        checker = self._make_checker_with_mocks(monkeypatch, items, ["C1"])

        result = checker._check_bom_footprint_match()
        assert result.status == "FAIL"
        assert "in BOM but not on PCB" in result.details

    def test_orphaned_footprints_warn(self, monkeypatch):
        """PCB refs not in BOM (orphaned) should produce WARN, not FAIL."""
        items = [self._make_bom_item("C1")]
        # PCB has C1 plus extra MH1 (mounting hole)
        checker = self._make_checker_with_mocks(monkeypatch, items, ["C1", "MH1"])

        result = checker._check_bom_footprint_match()
        assert result.status == "WARN"
        assert "on PCB but not in BOM" in result.details

    def test_both_directions_fail_takes_precedence(self, monkeypatch):
        """When both unplaced and orphaned exist, FAIL takes precedence."""
        items = [self._make_bom_item("C1"), self._make_bom_item("R1")]
        # PCB has C1 and MH1 -- R1 is unplaced, MH1 is orphaned
        checker = self._make_checker_with_mocks(monkeypatch, items, ["C1", "MH1"])

        result = checker._check_bom_footprint_match()
        assert result.status == "FAIL"
        assert "in BOM but not on PCB" in result.details
        assert "on PCB but not in BOM" in result.details

    def test_virtual_and_dnp_excluded(self, monkeypatch):
        """Virtual and DNP items should not cause mismatches."""
        items = [
            self._make_bom_item("C1"),
            # Power symbol (virtual -- lib_id starts with "power:")
            self._make_bom_item("PWR1", lib_id="power:VCC"),
            # DNP component
            self._make_bom_item("R99", dnp=True),
        ]
        checker = self._make_checker_with_mocks(monkeypatch, items, ["C1"])

        result = checker._check_bom_footprint_match()
        assert result.status == "OK"

    def test_empty_bom_with_pcb_warns(self, monkeypatch):
        """Empty BOM with PCB footprints should WARN (orphaned footprints)."""
        checker = self._make_checker_with_mocks(monkeypatch, [], ["C1", "R1"])

        result = checker._check_bom_footprint_match()
        assert result.status == "WARN"

    def test_bom_with_empty_pcb_fails(self, monkeypatch):
        """BOM items with no PCB footprints should FAIL (unplaced)."""
        items = [self._make_bom_item("C1"), self._make_bom_item("R1")]
        checker = self._make_checker_with_mocks(monkeypatch, items, [])

        result = checker._check_bom_footprint_match()
        assert result.status == "FAIL"

    def test_has_failures_blocks_export(self, monkeypatch):
        """Verify that FAIL from bom_pcb_match is detected by has_failures."""
        items = [self._make_bom_item("C1"), self._make_bom_item("R1")]
        checker = self._make_checker_with_mocks(monkeypatch, items, ["C1"])

        result = checker._check_bom_footprint_match()
        assert result.status == "FAIL"
        assert PreflightChecker.has_failures([result]) is True

    def test_orphaned_only_does_not_block_export(self, monkeypatch):
        """Verify that WARN from orphaned footprints does NOT block export."""
        items = [self._make_bom_item("C1")]
        checker = self._make_checker_with_mocks(monkeypatch, items, ["C1", "MH1"])

        result = checker._check_bom_footprint_match()
        assert result.status == "WARN"
        assert PreflightChecker.has_failures([result]) is False

    def test_excluded_fiducials_do_not_warn(self, monkeypatch):
        """Footprints flagged exclude_from_bom / board_only are not orphans."""
        items = [self._make_bom_item("C1")]
        checker = self._make_checker_with_mocks(
            monkeypatch,
            items,
            ["C1", "FID1", "FID2", "TP1"],
            exclude_from_bom={"FID1"},
            board_only={"FID2", "TP1"},
        )

        result = checker._check_bom_footprint_match()
        assert result.status == "OK"

    def test_footprint_without_exempt_attrs_still_warns(self, monkeypatch):
        """A non-exempt footprint missing from the BOM still warns."""
        items = [self._make_bom_item("C1")]
        checker = self._make_checker_with_mocks(
            monkeypatch,
            items,
            ["C1", "FID1", "R7"],
            exclude_from_bom={"FID1"},
        )

        result = checker._check_bom_footprint_match()
        assert result.status == "WARN"
        assert "R7" in result.details
        assert "FID1" not in result.details

    def test_excluded_footprint_in_bom_still_matches(self, monkeypatch):
        """An exempt footprint that is also in the BOM is not a FAIL."""
        items = [self._make_bom_item("C1"), self._make_bom_item("FID1")]
        checker = self._make_checker_with_mocks(
            monkeypatch, items, ["C1", "FID1"], exclude_from_bom={"FID1"}
        )

        result = checker._check_bom_footprint_match()
        assert result.status == "OK"


# ---------------------------------------------------------------------------
# PreflightChecker -- bom_fields LCSC spec-overlay awareness (issue #3926)
# ---------------------------------------------------------------------------


class TestPreflightBomFieldsSpecOverlay:
    """`_check_bom_fields` must not falsely warn about LCSC that the spec fills.

    Preflight loads a *raw* BOM (Step 0) before the assembly pipeline applies
    the ``.kct`` spec overlay (Step 1).  Items whose LCSC will be populated
    from the spec are not genuinely missing -- warning about them is the false
    positive fixed in issue #3926.
    """

    def _make_checker(self, monkeypatch, bom_items, spec_lcsc_refs):
        """Build a bare checker with mocked BOM and spec-resolution."""
        from kicad_tools.schema.bom import BOM

        checker = PreflightChecker.__new__(PreflightChecker)
        checker.config = PreflightConfig()
        checker.pcb_path = Path("board.kicad_pcb")

        bom = BOM(items=bom_items)
        monkeypatch.setattr(checker, "_load_bom", lambda: bom)
        monkeypatch.setattr(checker, "_spec_lcsc_refs", lambda: set(spec_lcsc_refs))
        return checker

    def _item(self, reference, **kwargs):
        from kicad_tools.schema.bom import BOMItem

        defaults = {"value": "100nF", "footprint": "C_0402", "lib_id": "Device:C", "lcsc": ""}
        defaults.update(kwargs)
        return BOMItem(reference=reference, **defaults)

    def test_all_missing_lcsc_covered_by_spec_no_warn(self, monkeypatch):
        """When every missing-LCSC item is spec-covered, no WARN fires."""
        items = [self._item("C1"), self._item("R1", lib_id="Device:R")]
        checker = self._make_checker(monkeypatch, items, {"C1", "R1"})

        result = checker._check_bom_fields()

        assert result.status == "OK"
        assert "missing LCSC" not in result.message
        assert "missing LCSC" not in result.details
        assert "spec overlay" in result.details

    def test_partial_spec_coverage_warns_only_uncovered(self, monkeypatch):
        """Only the items NOT covered by the spec are counted in the WARN."""
        items = [
            self._item("C1"),
            self._item("C2"),
            self._item("R1", lib_id="Device:R"),
        ]
        # Spec covers only C1, C2 -- R1 remains genuinely missing.
        checker = self._make_checker(monkeypatch, items, {"C1", "C2"})

        result = checker._check_bom_fields()

        assert result.status == "WARN"
        assert "1/3 active item(s) missing LCSC part number" in result.details
        assert "2 resolvable from spec" in result.details

    def test_no_spec_all_missing_still_warns(self, monkeypatch):
        """With no spec coverage, every missing-LCSC item still warns."""
        items = [self._item("C1"), self._item("R1", lib_id="Device:R")]
        checker = self._make_checker(monkeypatch, items, set())

        result = checker._check_bom_fields()

        assert result.status == "WARN"
        assert "2/2 active item(s) missing LCSC part number" in result.details
        assert "resolvable from spec" not in result.details

    def test_items_with_lcsc_never_warn(self, monkeypatch):
        """Items that already carry an LCSC are never counted as missing."""
        items = [self._item("C1", lcsc="C111"), self._item("R1", lcsc="C222")]
        checker = self._make_checker(monkeypatch, items, set())

        result = checker._check_bom_fields()

        assert result.status == "OK"
        assert "missing LCSC" not in result.details

    def test_spec_lcsc_refs_reads_kct_file(self, monkeypatch, tmp_path):
        """`_spec_lcsc_refs` resolves refs (incl. ranges) from a real .kct."""
        (tmp_path / "project.kct").write_text(
            'kct_version: "1.0"\n'
            "project:\n"
            '  name: "T"\n'
            '  revision: "A"\n'
            "bom_entries:\n"
            "  - ref: C1\n"
            "    part: MPN1\n"
            "    lcsc: C111\n"
            "  - ref: R1-R3\n"
            "    part: MPN2\n"
            "    lcsc: C222\n"
            "  - ref: U1\n"  # MPN only, no lcsc -> must NOT be resolved
            "    part: MPN3\n"
        )
        # No .git boundary in tmp_path, so find_spec_file finds project.kct.
        checker = PreflightChecker(pcb_path=tmp_path / "board.kicad_pcb")

        refs = checker._spec_lcsc_refs()

        assert refs == {"C1", "R1", "R2", "R3"}
        assert "U1" not in refs

    def test_spec_lcsc_refs_no_spec_returns_empty(self, monkeypatch, tmp_path):
        """No .kct within the project -> empty set, preserving legacy warn behaviour."""
        # No .kct in tmp_path; the .git boundary stops find_spec_file there
        # rather than letting it walk up past pytest's basetemp (Issue #11404).
        (tmp_path / ".git").mkdir()
        checker = PreflightChecker(pcb_path=tmp_path / "board.kicad_pcb")

        assert checker._spec_lcsc_refs() == set()


# ---------------------------------------------------------------------------
# PreflightChecker -- skip all
# ---------------------------------------------------------------------------


class TestPreflightSkipAll:
    """Tests for skip_all config."""

    def test_skip_all_returns_empty(self, tmp_path):
        pcb = _create_minimal_pcb(tmp_path)
        checker = PreflightChecker(
            pcb_path=pcb,
            config=PreflightConfig(skip_all=True),
        )
        results = checker.run_all()
        assert results == []


# ---------------------------------------------------------------------------
# PreflightChecker -- static helpers
# ---------------------------------------------------------------------------


class TestPreflightStaticHelpers:
    """Tests for static helper methods."""

    def test_has_failures_true(self):
        results = [
            PreflightResult(name="a", status="OK", message="ok"),
            PreflightResult(name="b", status="FAIL", message="bad"),
        ]
        assert PreflightChecker.has_failures(results) is True

    def test_has_failures_false(self):
        results = [
            PreflightResult(name="a", status="OK", message="ok"),
            PreflightResult(name="b", status="WARN", message="meh"),
        ]
        assert PreflightChecker.has_failures(results) is False

    def test_has_warnings_true(self):
        results = [
            PreflightResult(name="a", status="OK", message="ok"),
            PreflightResult(name="b", status="WARN", message="meh"),
        ]
        assert PreflightChecker.has_warnings(results) is True

    def test_has_warnings_false(self):
        results = [
            PreflightResult(name="a", status="OK", message="ok"),
        ]
        assert PreflightChecker.has_warnings(results) is False

    def test_has_failures_empty(self):
        assert PreflightChecker.has_failures([]) is False

    def test_has_warnings_empty(self):
        assert PreflightChecker.has_warnings([]) is False


# ---------------------------------------------------------------------------
# Integration -- manufacturing package with preflight
# ---------------------------------------------------------------------------


class TestPreflightManufacturingIntegration:
    """Tests for preflight integration in ManufacturingPackage."""

    def test_export_with_preflight_ok(self, tmp_path, monkeypatch):
        """Manufacturing export should succeed when preflight passes."""
        project_dir = tmp_path / "project"
        project_dir.mkdir()
        pcb = _create_minimal_pcb(project_dir, include_outline=True)
        (project_dir / "board.kicad_sch").write_text(
            '(kicad_sch (version 20231120) (generator "eeschema"))'
        )
        (project_dir / "board.kicad_pro").write_text("{}")

        from kicad_tools.export import assembly
        from kicad_tools.export.manufacturing import ManufacturingConfig, ManufacturingPackage
        from kicad_tools.export.preflight import PreflightConfig

        def fake_export(self, output_dir=None):
            od = Path(output_dir) if output_dir else self.config.output_dir
            od.mkdir(parents=True, exist_ok=True)
            bom = od / "bom_jlcpcb.csv"
            bom.write_text("Comment,Designator\n")
            return assembly.AssemblyPackageResult(output_dir=od, bom_path=bom)

        monkeypatch.setattr(assembly.AssemblyPackage, "export", fake_export)

        config = ManufacturingConfig(
            include_report=False,
            preflight=PreflightConfig(skip_drc=True, skip_erc=True),
        )
        pkg = ManufacturingPackage(
            pcb_path=pcb,
            manufacturer="jlcpcb",
            config=config,
        )
        result = pkg.export(tmp_path / "output")

        assert result.success, f"Errors: {result.errors}"
        assert len(result.preflight_results) > 0
        assert not PreflightChecker.has_failures(result.preflight_results)

    def test_export_blocked_by_preflight_fail(self, tmp_path):
        """Manufacturing export should fail when the PCB cannot be loaded.

        Previously this test relied on the preflight ``file_exists`` check
        catching a missing PCB.  After issue #2741 the export pipeline
        constructs an ``AssemblyPackage`` up-front (so a missing schematic
        cannot leak a partial package), which means a missing PCB now
        fails in ``AssemblyPackage.__init__`` before preflight runs.  The
        observable contract -- "export fails, nothing is written" -- is
        unchanged.
        """
        from kicad_tools.export.manufacturing import ManufacturingConfig, ManufacturingPackage
        from kicad_tools.export.preflight import PreflightConfig

        config = ManufacturingConfig(
            include_report=False,
            preflight=PreflightConfig(skip_drc=True, skip_erc=True),
        )
        # Non-existent PCB will cause a fatal failure
        pkg = ManufacturingPackage(
            pcb_path=tmp_path / "nonexistent.kicad_pcb",
            manufacturer="jlcpcb",
            config=config,
        )
        out_dir = tmp_path / "output"
        result = pkg.export(out_dir)

        assert not result.success
        assert any("PCB file not found" in e for e in result.errors)
        # No output directory should be created on the fail-fast path
        assert not out_dir.exists()

    def test_skip_preflight_bypasses_checks(self, tmp_path, monkeypatch):
        """With skip_all=True, preflight checks are not run."""
        project_dir = tmp_path / "project"
        project_dir.mkdir()
        pcb = _create_minimal_pcb(project_dir, include_outline=True)
        (project_dir / "board.kicad_pro").write_text("{}")
        # A sibling .kicad_sch is needed because AssemblyPackage now fails
        # fast when the BOM is schematic-sourced and the schematic cannot
        # be auto-discovered (regression: see issue #2741).
        (project_dir / "board.kicad_sch").write_text("(kicad_sch)")

        from kicad_tools.export import assembly
        from kicad_tools.export.manufacturing import ManufacturingConfig, ManufacturingPackage
        from kicad_tools.export.preflight import PreflightConfig

        def fake_export(self, output_dir=None):
            od = Path(output_dir) if output_dir else self.config.output_dir
            od.mkdir(parents=True, exist_ok=True)
            return assembly.AssemblyPackageResult(output_dir=od)

        monkeypatch.setattr(assembly.AssemblyPackage, "export", fake_export)

        config = ManufacturingConfig(
            include_report=False,
            preflight=PreflightConfig(skip_all=True),
        )
        pkg = ManufacturingPackage(
            pcb_path=pcb,
            manufacturer="jlcpcb",
            config=config,
        )
        result = pkg.export(tmp_path / "output")

        assert result.success
        assert result.preflight_results == []

    def test_preflight_results_in_manifest(self, tmp_path, monkeypatch):
        """Preflight results should be included in manifest.json."""
        project_dir = tmp_path / "project"
        project_dir.mkdir()
        pcb = _create_minimal_pcb(project_dir, include_outline=True)
        (project_dir / "board.kicad_sch").write_text(
            '(kicad_sch (version 20231120) (generator "eeschema"))'
        )
        (project_dir / "board.kicad_pro").write_text("{}")

        from kicad_tools.export import assembly
        from kicad_tools.export.manufacturing import ManufacturingConfig, ManufacturingPackage
        from kicad_tools.export.preflight import PreflightConfig

        def fake_export(self, output_dir=None):
            od = Path(output_dir) if output_dir else self.config.output_dir
            od.mkdir(parents=True, exist_ok=True)
            bom = od / "bom_jlcpcb.csv"
            bom.write_text("Comment,Designator\n")
            return assembly.AssemblyPackageResult(output_dir=od, bom_path=bom)

        monkeypatch.setattr(assembly.AssemblyPackage, "export", fake_export)

        config = ManufacturingConfig(
            include_report=False,
            preflight=PreflightConfig(skip_drc=True, skip_erc=True),
        )
        pkg = ManufacturingPackage(
            pcb_path=pcb,
            manufacturer="jlcpcb",
            config=config,
        )
        result = pkg.export(tmp_path / "output")

        assert result.success
        assert result.manifest_path is not None
        assert result.manifest_path.exists()

        manifest = json.loads(result.manifest_path.read_text())
        assert "preflight" in manifest
        assert isinstance(manifest["preflight"], list)
        assert len(manifest["preflight"]) > 0
        # Each entry should have name, status, message
        for entry in manifest["preflight"]:
            assert "name" in entry
            assert "status" in entry
            assert "message" in entry


# ---------------------------------------------------------------------------
# CLI integration tests
# ---------------------------------------------------------------------------


class TestPreflightCLI:
    """Tests for preflight CLI flags."""

    def test_skip_preflight_flag(self, tmp_path, monkeypatch):
        """--skip-preflight should skip all checks."""
        project_dir = tmp_path / "project"
        project_dir.mkdir()
        pcb = _create_minimal_pcb(project_dir, include_outline=True)
        (project_dir / "board.kicad_pro").write_text("{}")
        # Sibling .kicad_sch needed: AssemblyPackage now fails fast when
        # the BOM is schematic-sourced and no schematic is discoverable
        # (regression: see issue #2741).
        (project_dir / "board.kicad_sch").write_text("(kicad_sch)")

        from kicad_tools.export import assembly

        def fake_export(self, output_dir=None):
            od = Path(output_dir) if output_dir else self.config.output_dir
            od.mkdir(parents=True, exist_ok=True)
            return assembly.AssemblyPackageResult(output_dir=od)

        monkeypatch.setattr(assembly.AssemblyPackage, "export", fake_export)

        from kicad_tools.cli.export_cmd import main as export_main

        rc = export_main(
            [
                str(pcb),
                "--skip-preflight",
                "--no-report",
                "--no-project-zip",
                "-o",
                str(tmp_path / "out"),
            ]
        )
        assert rc == 0

    def test_skip_drc_flag(self, tmp_path, monkeypatch):
        """--skip-drc should skip only DRC."""
        project_dir = tmp_path / "project"
        project_dir.mkdir()
        pcb = _create_minimal_pcb(project_dir, include_outline=True)
        (project_dir / "board.kicad_sch").write_text(
            '(kicad_sch (version 20231120) (generator "eeschema"))'
        )
        (project_dir / "board.kicad_pro").write_text("{}")

        from kicad_tools.export import assembly

        def fake_export(self, output_dir=None):
            od = Path(output_dir) if output_dir else self.config.output_dir
            od.mkdir(parents=True, exist_ok=True)
            bom = od / "bom_jlcpcb.csv"
            bom.write_text("Comment,Designator\n")
            return assembly.AssemblyPackageResult(output_dir=od, bom_path=bom)

        monkeypatch.setattr(assembly.AssemblyPackage, "export", fake_export)

        from kicad_tools.cli.export_cmd import main as export_main

        rc = export_main(
            [
                str(pcb),
                "--skip-drc",
                "--skip-erc",
                "--no-report",
                "--no-project-zip",
                "-o",
                str(tmp_path / "out"),
            ]
        )
        assert rc == 0

    def test_json_format_output(self, tmp_path, monkeypatch, capsys):
        """--format json should produce JSON output."""
        project_dir = tmp_path / "project"
        project_dir.mkdir()
        pcb = _create_minimal_pcb(project_dir, include_outline=True)
        (project_dir / "board.kicad_pro").write_text("{}")
        # Sibling .kicad_sch needed: AssemblyPackage now fails fast when
        # the BOM is schematic-sourced and no schematic is discoverable
        # (regression: see issue #2741).
        (project_dir / "board.kicad_sch").write_text("(kicad_sch)")

        from kicad_tools.export import assembly

        def fake_export(self, output_dir=None):
            od = Path(output_dir) if output_dir else self.config.output_dir
            od.mkdir(parents=True, exist_ok=True)
            return assembly.AssemblyPackageResult(output_dir=od)

        monkeypatch.setattr(assembly.AssemblyPackage, "export", fake_export)

        from kicad_tools.cli.export_cmd import main as export_main

        rc = export_main(
            [
                str(pcb),
                "--skip-preflight",
                "--no-report",
                "--no-project-zip",
                "--format",
                "json",
                "-o",
                str(tmp_path / "out"),
            ]
        )
        assert rc == 0

        captured = capsys.readouterr()
        data = json.loads(captured.out)
        assert "success" in data
        assert data["success"] is True

    def test_parser_recognizes_preflight_flags(self):
        """The main parser should recognize preflight flags."""
        from kicad_tools.cli.parser import create_parser

        parser = create_parser()
        args = parser.parse_args(
            [
                "export",
                "board.kicad_pcb",
                "--skip-preflight",
                "--skip-drc",
                "--skip-erc",
                "--drc-report",
                "/tmp/drc.json",
                "--erc-report",
                "/tmp/erc.json",
                "--format",
                "json",
            ]
        )
        assert args.export_skip_preflight is True
        assert args.export_skip_drc is True
        assert args.export_skip_erc is True
        assert args.export_drc_report == "/tmp/drc.json"
        assert args.export_erc_report == "/tmp/erc.json"
        assert args.export_format == "json"


# ---------------------------------------------------------------------------
# PreflightChecker -- BOM/CPL match check
# ---------------------------------------------------------------------------


class TestPreflightBomCplMatch:
    """Tests for the BOM/CPL cross-reference check."""

    def test_bom_cpl_match_ok(self, tmp_path, monkeypatch):
        """When BOM refs and CPL-eligible PCB refs match, result is OK."""
        pcb = _create_pcb_with_footprints(tmp_path, ["R1", "R2", "C1"])
        sch = tmp_path / "board.kicad_sch"
        sch.write_text('(kicad_sch (version 20231120) (generator "eeschema"))')

        checker = PreflightChecker(
            pcb_path=pcb,
            schematic_path=sch,
            config=PreflightConfig(skip_drc=True, skip_erc=True),
        )
        # Parse PCB first
        checker.run_all()

        # Monkeypatch _load_bom to return matching refs
        from kicad_tools.schema.bom import BOM, BOMItem

        bom = BOM(
            items=[
                BOMItem(reference="R1", value="10k", footprint="R_0402", lib_id="Device:R"),
                BOMItem(reference="R2", value="10k", footprint="R_0402", lib_id="Device:R"),
                BOMItem(reference="C1", value="100nF", footprint="C_0402", lib_id="Device:C"),
            ]
        )
        monkeypatch.setattr(checker, "_load_bom", lambda: bom)

        result = checker._check_bom_cpl_match()
        assert result.name == "bom_cpl_match"
        assert result.status == "OK"
        assert "3 components" in result.message

    def test_bom_cpl_match_bom_only(self, tmp_path, monkeypatch):
        """Items in BOM but not in CPL should cause FAIL."""
        pcb = _create_pcb_with_footprints(tmp_path, ["R1", "C1"])
        sch = tmp_path / "board.kicad_sch"
        sch.write_text('(kicad_sch (version 20231120) (generator "eeschema"))')

        checker = PreflightChecker(
            pcb_path=pcb,
            schematic_path=sch,
            config=PreflightConfig(skip_drc=True, skip_erc=True),
        )
        checker.run_all()

        from kicad_tools.schema.bom import BOM, BOMItem

        bom = BOM(
            items=[
                BOMItem(reference="R1", value="10k", footprint="R_0402", lib_id="Device:R"),
                BOMItem(reference="R2", value="10k", footprint="R_0402", lib_id="Device:R"),
                BOMItem(reference="C1", value="100nF", footprint="C_0402", lib_id="Device:C"),
            ]
        )
        monkeypatch.setattr(checker, "_load_bom", lambda: bom)

        result = checker._check_bom_cpl_match()
        assert result.status == "FAIL"
        assert "R2" in result.details
        assert "in BOM but not in CPL" in result.details

    def test_bom_cpl_match_cpl_only(self, tmp_path, monkeypatch):
        """Items in CPL but not in BOM should cause FAIL."""
        pcb = _create_pcb_with_footprints(tmp_path, ["R1", "R2", "C1"])
        sch = tmp_path / "board.kicad_sch"
        sch.write_text('(kicad_sch (version 20231120) (generator "eeschema"))')

        checker = PreflightChecker(
            pcb_path=pcb,
            schematic_path=sch,
            config=PreflightConfig(skip_drc=True, skip_erc=True),
        )
        checker.run_all()

        from kicad_tools.schema.bom import BOM, BOMItem

        bom = BOM(
            items=[
                BOMItem(reference="R1", value="10k", footprint="R_0402", lib_id="Device:R"),
            ]
        )
        monkeypatch.setattr(checker, "_load_bom", lambda: bom)

        result = checker._check_bom_cpl_match()
        assert result.status == "FAIL"
        assert "in CPL but not in BOM" in result.details

    def test_bom_cpl_match_dnp_excluded(self, tmp_path, monkeypatch):
        """DNP items in BOM should be excluded from comparison."""
        pcb = _create_pcb_with_footprints(tmp_path, ["R1", "C1"])
        sch = tmp_path / "board.kicad_sch"
        sch.write_text('(kicad_sch (version 20231120) (generator "eeschema"))')

        checker = PreflightChecker(
            pcb_path=pcb,
            schematic_path=sch,
            config=PreflightConfig(skip_drc=True, skip_erc=True),
        )
        checker.run_all()

        from kicad_tools.schema.bom import BOM, BOMItem

        bom = BOM(
            items=[
                BOMItem(reference="R1", value="10k", footprint="R_0402", lib_id="Device:R"),
                BOMItem(
                    reference="R2", value="10k", footprint="R_0402", lib_id="Device:R", dnp=True
                ),
                BOMItem(reference="C1", value="100nF", footprint="C_0402", lib_id="Device:C"),
            ]
        )
        monkeypatch.setattr(checker, "_load_bom", lambda: bom)

        result = checker._check_bom_cpl_match()
        assert result.status == "OK"
        assert "2 components" in result.message

    def test_bom_cpl_match_virtual_excluded(self, tmp_path, monkeypatch):
        """Virtual (power symbol) items in BOM should be excluded."""
        pcb = _create_pcb_with_footprints(tmp_path, ["R1"])
        sch = tmp_path / "board.kicad_sch"
        sch.write_text('(kicad_sch (version 20231120) (generator "eeschema"))')

        checker = PreflightChecker(
            pcb_path=pcb,
            schematic_path=sch,
            config=PreflightConfig(skip_drc=True, skip_erc=True),
        )
        checker.run_all()

        from kicad_tools.schema.bom import BOM, BOMItem

        bom = BOM(
            items=[
                BOMItem(reference="R1", value="10k", footprint="R_0402", lib_id="Device:R"),
                BOMItem(reference="#PWR01", value="GND", footprint="", lib_id="power:GND"),
            ]
        )
        monkeypatch.setattr(checker, "_load_bom", lambda: bom)

        result = checker._check_bom_cpl_match()
        assert result.status == "OK"

    def test_bom_cpl_match_no_pcb(self, tmp_path):
        """Without a loaded PCB, check should return WARN."""
        sch = tmp_path / "board.kicad_sch"
        sch.write_text('(kicad_sch (version 20231120) (generator "eeschema"))')

        checker = PreflightChecker(
            pcb_path=tmp_path / "nonexistent.kicad_pcb",
            schematic_path=sch,
            config=PreflightConfig(skip_drc=True, skip_erc=True),
        )
        # PCB won't be loaded since file doesn't exist
        result = checker._check_bom_cpl_match()
        assert result.status == "WARN"
        assert "PCB not loaded" in result.message

    def test_bom_cpl_match_bom_load_fails(self, tmp_path, monkeypatch):
        """If BOM cannot be loaded, check should return WARN."""
        pcb = _create_pcb_with_footprints(tmp_path, ["R1"])
        sch = tmp_path / "board.kicad_sch"
        sch.write_text('(kicad_sch (version 20231120) (generator "eeschema"))')

        checker = PreflightChecker(
            pcb_path=pcb,
            schematic_path=sch,
            config=PreflightConfig(skip_drc=True, skip_erc=True),
        )
        checker.run_all()

        monkeypatch.setattr(
            checker, "_load_bom", lambda: (_ for _ in ()).throw(RuntimeError("parse error"))
        )

        result = checker._check_bom_cpl_match()
        assert result.status == "WARN"
        assert "parse error" in result.message

    def test_bom_cpl_match_in_run_all(self, tmp_path, monkeypatch):
        """The bom_cpl_match check should appear in run_all() results."""
        pcb = _create_pcb_with_footprints(tmp_path, ["R1"])
        sch = tmp_path / "board.kicad_sch"
        sch.write_text('(kicad_sch (version 20231120) (generator "eeschema"))')

        from kicad_tools.schema.bom import BOM, BOMItem

        bom = BOM(
            items=[
                BOMItem(reference="R1", value="10k", footprint="R_0402", lib_id="Device:R"),
            ]
        )

        checker = PreflightChecker(
            pcb_path=pcb,
            schematic_path=sch,
            config=PreflightConfig(skip_drc=True, skip_erc=True),
        )
        monkeypatch.setattr(
            "kicad_tools.export.preflight.PreflightChecker._load_bom",
            lambda self: bom,
        )

        results = checker.run_all()
        cpl_result = _find_result(results, "bom_cpl_match")
        assert cpl_result is not None
        assert cpl_result.status == "OK"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _find_result(results: list[PreflightResult], name: str) -> PreflightResult | None:
    """Find a preflight result by check name."""
    for r in results:
        if r.name == name:
            return r
    return None


def _create_minimal_pcb(
    directory: Path,
    filename: str = "board.kicad_pcb",
    include_outline: bool = True,
) -> Path:
    """Create a minimal valid KiCad PCB file for testing."""
    outline = ""
    if include_outline:
        # A closed rectangular outline on Edge.Cuts
        outline = """
  (gr_line (start 0 0) (end 50 0) (layer "Edge.Cuts") (width 0.1))
  (gr_line (start 50 0) (end 50 50) (layer "Edge.Cuts") (width 0.1))
  (gr_line (start 50 50) (end 0 50) (layer "Edge.Cuts") (width 0.1))
  (gr_line (start 0 50) (end 0 0) (layer "Edge.Cuts") (width 0.1))
"""

    content = f"""(kicad_pcb (version 20231014) (generator "pcbnew")
  (general
    (thickness 1.6)
    (legacy_teardrops no)
  )
  (paper "A4")
  (layers
    (0 "F.Cu" signal)
    (31 "B.Cu" signal)
    (44 "Edge.Cuts" user)
  )
  (net 0 "")
{outline}
)
"""
    pcb_path = directory / filename
    pcb_path.write_text(content)
    return pcb_path


def _create_pcb_with_via(directory: Path) -> Path:
    """Create a PCB with a via for drill hole testing."""
    content = """(kicad_pcb (version 20231014) (generator "pcbnew")
  (general
    (thickness 1.6)
    (legacy_teardrops no)
  )
  (paper "A4")
  (layers
    (0 "F.Cu" signal)
    (31 "B.Cu" signal)
    (44 "Edge.Cuts" user)
  )
  (net 0 "")
  (net 1 "VCC")
  (gr_line (start 0 0) (end 50 0) (layer "Edge.Cuts") (width 0.1))
  (gr_line (start 50 0) (end 50 50) (layer "Edge.Cuts") (width 0.1))
  (gr_line (start 50 50) (end 0 50) (layer "Edge.Cuts") (width 0.1))
  (gr_line (start 0 50) (end 0 0) (layer "Edge.Cuts") (width 0.1))
  (via (at 25 25) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1))
)
"""
    pcb_path = directory / "board.kicad_pcb"
    pcb_path.write_text(content)
    return pcb_path


def _create_pcb_with_footprints(
    directory: Path,
    references: list[str],
    filename: str = "board.kicad_pcb",
) -> Path:
    """Create a PCB with footprints for BOM/CPL testing.

    Each reference in *references* becomes a simple SMD footprint on F.Cu.
    A closed board outline is included so that other checks pass.
    """
    footprints = []
    for i, ref in enumerate(references):
        x = 10.0 + i * 5.0
        footprints.append(
            f"""  (footprint "Resistor_SMD:R_0402_1005Metric"
    (layer "F.Cu")
    (at {x} 25)
    (attr smd)
    (fp_text reference "{ref}" (at 0 -1.5) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15))))
    (fp_text value "10k" (at 0 1.5) (layer "F.Fab") (effects (font (size 1 1) (thickness 0.15))))
    (pad "1" smd rect (at -0.5 0) (size 0.6 0.5) (layers "F.Cu" "F.Paste" "F.Mask") (net 0 ""))
    (pad "2" smd rect (at 0.5 0) (size 0.6 0.5) (layers "F.Cu" "F.Paste" "F.Mask") (net 0 ""))
  )"""
        )

    fp_block = "\n".join(footprints)
    content = f"""(kicad_pcb (version 20231014) (generator "pcbnew")
  (general
    (thickness 1.6)
    (legacy_teardrops no)
  )
  (paper "A4")
  (layers
    (0 "F.Cu" signal)
    (31 "B.Cu" signal)
    (44 "Edge.Cuts" user)
  )
  (net 0 "")
  (gr_line (start 0 0) (end 50 0) (layer "Edge.Cuts") (width 0.1))
  (gr_line (start 50 0) (end 50 50) (layer "Edge.Cuts") (width 0.1))
  (gr_line (start 50 50) (end 0 50) (layer "Edge.Cuts") (width 0.1))
  (gr_line (start 0 50) (end 0 0) (layer "Edge.Cuts") (width 0.1))
{fp_block}
)
"""
    pcb_path = directory / filename
    pcb_path.write_text(content)
    return pcb_path


def _create_pcb_with_mixed_footprints(
    directory: Path,
    smd_refs: list[str],
    tht_refs: list[str],
    dnp_refs: list[str] | None = None,
    filename: str = "board.kicad_pcb",
) -> Path:
    """Create a PCB with SMD and THT footprints for testing.

    Args:
        directory: Directory to write the PCB file.
        smd_refs: References for SMD footprints.
        tht_refs: References for through-hole footprints.
        dnp_refs: References for DNP footprints (added as SMD with dnp flag).
        filename: Output filename.
    """
    footprints = []
    x = 10.0
    for ref in smd_refs:
        footprints.append(
            f"""  (footprint "Resistor_SMD:R_0402_1005Metric"
    (layer "F.Cu")
    (at {x} 25)
    (attr smd)
    (fp_text reference "{ref}" (at 0 -1.5) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15))))
    (fp_text value "10k" (at 0 1.5) (layer "F.Fab") (effects (font (size 1 1) (thickness 0.15))))
    (pad "1" smd rect (at -0.5 0) (size 0.6 0.5) (layers "F.Cu" "F.Paste" "F.Mask") (net 0 ""))
    (pad "2" smd rect (at 0.5 0) (size 0.6 0.5) (layers "F.Cu" "F.Paste" "F.Mask") (net 0 ""))
  )"""
        )
        x += 5.0

    for ref in tht_refs:
        footprints.append(
            f"""  (footprint "Connector_PinHeader_2.54mm:PinHeader_1x04_P2.54mm_Vertical"
    (layer "F.Cu")
    (at {x} 25)
    (attr through_hole)
    (fp_text reference "{ref}" (at 0 -1.5) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15))))
    (fp_text value "Conn_01x04" (at 0 1.5) (layer "F.Fab") (effects (font (size 1 1) (thickness 0.15))))
    (pad "1" thru_hole rect (at 0 0) (size 1.7 1.7) (drill 1.0) (layers "*.Cu" "*.Mask") (net 0 ""))
  )"""
        )
        x += 5.0

    for ref in dnp_refs or []:
        footprints.append(
            f"""  (footprint "Resistor_SMD:R_0402_1005Metric"
    (layer "F.Cu")
    (at {x} 25)
    (attr smd dnp)
    (fp_text reference "{ref}" (at 0 -1.5) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15))))
    (fp_text value "DNP" (at 0 1.5) (layer "F.Fab") (effects (font (size 1 1) (thickness 0.15))))
    (pad "1" smd rect (at -0.5 0) (size 0.6 0.5) (layers "F.Cu" "F.Paste" "F.Mask") (net 0 ""))
    (pad "2" smd rect (at 0.5 0) (size 0.6 0.5) (layers "F.Cu" "F.Paste" "F.Mask") (net 0 ""))
  )"""
        )
        x += 5.0

    fp_block = "\n".join(footprints)
    content = f"""(kicad_pcb (version 20231014) (generator "pcbnew")
  (general
    (thickness 1.6)
    (legacy_teardrops no)
  )
  (paper "A4")
  (layers
    (0 "F.Cu" signal)
    (31 "B.Cu" signal)
    (44 "Edge.Cuts" user)
  )
  (net 0 "")
  (gr_line (start 0 0) (end 50 0) (layer "Edge.Cuts") (width 0.1))
  (gr_line (start 50 0) (end 50 50) (layer "Edge.Cuts") (width 0.1))
  (gr_line (start 50 50) (end 0 50) (layer "Edge.Cuts") (width 0.1))
  (gr_line (start 0 50) (end 0 0) (layer "Edge.Cuts") (width 0.1))
{fp_block}
)
"""
    pcb_path = directory / filename
    pcb_path.write_text(content)
    return pcb_path


# ---------------------------------------------------------------------------
# THT-in-CPL preflight check tests
# ---------------------------------------------------------------------------


class TestPreflightTHTInCPL:
    """Tests for the THT-in-CPL preflight check."""

    def test_no_tht_components(self, tmp_path):
        """All-SMD board should produce OK result."""
        pcb = _create_pcb_with_footprints(tmp_path, ["R1", "R2"])
        checker = PreflightChecker(
            pcb_path=pcb,
            config=PreflightConfig(skip_drc=True, skip_erc=True),
        )
        checker.run_all()
        result = checker._check_tht_in_cpl()
        assert result.status == "OK"
        assert "No through-hole" in result.message

    @pytest.fixture
    def smt_only_jlcpcb(self, monkeypatch):
        """Model a still-SMT-only fab (JLCPCB itself assembles THT, issue #7239)."""
        monkeypatch.setattr(PreflightChecker, "_SMT_ONLY_MANUFACTURERS", {"jlcpcb"})

    def test_tht_present_jlcpcb_default_included(self, tmp_path):
        """JLCPCB assembles THT (issue #7239): default includes THT in the CPL."""
        pcb = _create_pcb_with_mixed_footprints(tmp_path, ["R1"], ["J1"])
        for mfr in ("jlcpcb", "jlcpcb-tier1"):
            checker = PreflightChecker(
                pcb_path=pcb,
                manufacturer=mfr,
                config=PreflightConfig(skip_drc=True, skip_erc=True),
            )
            assert checker._exclude_tht is False, mfr
            checker.run_all()
            result = checker._check_tht_in_cpl()
            assert result.status == "OK", mfr
            assert "included in CPL" in result.message
            assert "J1" in result.details

    def test_tht_present_jlcpcb_excluded(self, tmp_path, smt_only_jlcpcb):
        """An SMT-only fab with THT should show excluded message."""
        pcb = _create_pcb_with_mixed_footprints(tmp_path, ["R1"], ["J1"])
        checker = PreflightChecker(
            pcb_path=pcb,
            manufacturer="jlcpcb",
            config=PreflightConfig(skip_drc=True, skip_erc=True),
        )
        checker.run_all()
        result = checker._check_tht_in_cpl()
        assert result.status == "OK"
        assert "excluded from CPL" in result.message
        assert "J1" in result.details

    def test_tht_present_jlcpcb_include_override(self, tmp_path, smt_only_jlcpcb):
        """JLCPCB with explicit exclude_tht=False should warn about THT."""
        pcb = _create_pcb_with_mixed_footprints(tmp_path, ["R1"], ["J1"])
        checker = PreflightChecker(
            pcb_path=pcb,
            manufacturer="jlcpcb",
            exclude_tht=False,
            config=PreflightConfig(skip_drc=True, skip_erc=True),
        )
        checker.run_all()
        result = checker._check_tht_in_cpl()
        assert result.status == "WARN"
        assert "SMT-only" in result.message

    def test_tht_present_generic_ok(self, tmp_path):
        """Generic manufacturer with THT should show included message."""
        pcb = _create_pcb_with_mixed_footprints(tmp_path, ["R1"], ["J1"])
        checker = PreflightChecker(
            pcb_path=pcb,
            manufacturer="generic",
            config=PreflightConfig(skip_drc=True, skip_erc=True),
        )
        checker.run_all()
        result = checker._check_tht_in_cpl()
        assert result.status == "OK"
        assert "included" in result.message


class TestPreflightBomCplMatchTHT:
    """Tests for BOM/CPL match check accounting for THT exclusions."""

    def test_tht_excluded_not_false_positive(self, tmp_path, monkeypatch):
        monkeypatch.setattr(PreflightChecker, "_SMT_ONLY_MANUFACTURERS", {"jlcpcb"})
        """THT components excluded from CPL should not cause BOM/CPL mismatch."""
        pcb = _create_pcb_with_mixed_footprints(tmp_path, ["R1", "C1"], ["J1"])
        sch = tmp_path / "board.kicad_sch"
        sch.write_text('(kicad_sch (version 20231120) (generator "eeschema"))')

        checker = PreflightChecker(
            pcb_path=pcb,
            schematic_path=sch,
            manufacturer="jlcpcb",
            config=PreflightConfig(skip_drc=True, skip_erc=True),
        )
        checker.run_all()

        from kicad_tools.schema.bom import BOM, BOMItem

        bom = BOM(
            items=[
                BOMItem(reference="R1", value="10k", footprint="R_0402", lib_id="Device:R"),
                BOMItem(reference="C1", value="100nF", footprint="C_0402", lib_id="Device:C"),
                BOMItem(
                    reference="J1", value="Conn", footprint="PinHeader", lib_id="Connector:Conn"
                ),
            ]
        )
        monkeypatch.setattr(checker, "_load_bom", lambda: bom)

        result = checker._check_bom_cpl_match()
        assert result.status == "OK"
        assert "THT excluded" in result.message

    def test_dnp_excluded_not_false_positive(self, tmp_path, monkeypatch):
        """DNP components on PCB should not cause BOM/CPL mismatch."""
        pcb = _create_pcb_with_mixed_footprints(tmp_path, ["R1"], [], dnp_refs=["R2"])
        sch = tmp_path / "board.kicad_sch"
        sch.write_text('(kicad_sch (version 20231120) (generator "eeschema"))')

        checker = PreflightChecker(
            pcb_path=pcb,
            schematic_path=sch,
            manufacturer="jlcpcb",
            config=PreflightConfig(skip_drc=True, skip_erc=True),
        )
        checker.run_all()

        from kicad_tools.schema.bom import BOM, BOMItem

        bom = BOM(
            items=[
                BOMItem(reference="R1", value="10k", footprint="R_0402", lib_id="Device:R"),
            ]
        )
        monkeypatch.setattr(checker, "_load_bom", lambda: bom)

        result = checker._check_bom_cpl_match()
        assert result.status == "OK"
        assert "DNP excluded" in result.message


# ---------------------------------------------------------------------------
# Capability-tier manufacturers resolve THT policy via the fab family (#4591)
# ---------------------------------------------------------------------------


class TestPreflightFabFamilyTHT:
    """``jlcpcb-tier1`` must inherit the ``jlcpcb`` SMT-only THT policy.

    The CPL writer resolves the fab *family* (``get_fab_family()``) before
    picking a formatter, so a preflight that keyed off the raw ``--mfr``
    string predicted "THT included" for a CPL that in fact excluded THT --
    producing a false ``tht_in_cpl`` OK and a spurious ``bom_cpl_match``
    FAIL (issue #4591).
    """

    @pytest.fixture(autouse=True)
    def _smt_only_jlcpcb(self, monkeypatch):
        """Model a still-SMT-only fab (JLCPCB itself assembles THT, issue #7239)."""
        monkeypatch.setattr(PreflightChecker, "_SMT_ONLY_MANUFACTURERS", {"jlcpcb"})

    def test_tier_id_resolves_exclude_tht(self, tmp_path):
        pcb = _create_pcb_with_mixed_footprints(tmp_path, ["R1"], ["J1"])
        base = PreflightChecker(
            pcb_path=pcb,
            manufacturer="jlcpcb",
            config=PreflightConfig(skip_drc=True, skip_erc=True),
        )
        tier = PreflightChecker(
            pcb_path=pcb,
            manufacturer="jlcpcb-tier1",
            config=PreflightConfig(skip_drc=True, skip_erc=True),
        )
        assert base._exclude_tht is True
        assert tier._exclude_tht is True
        assert tier._fab_family == "jlcpcb"

    def test_tier_id_tht_in_cpl_reports_excluded(self, tmp_path):
        pcb = _create_pcb_with_mixed_footprints(tmp_path, ["R1"], ["J1", "J2"])
        checker = PreflightChecker(
            pcb_path=pcb,
            manufacturer="jlcpcb-tier1",
            config=PreflightConfig(skip_drc=True, skip_erc=True),
        )
        checker.run_all()
        result = checker._check_tht_in_cpl()
        assert result.status == "OK"
        assert "excluded from CPL" in result.message
        assert "included in CPL" not in result.message
        # Details still enumerate the THT references.
        assert "J1" in result.details
        assert "J2" in result.details

    def test_tier_id_bom_cpl_match_no_false_fail(self, tmp_path, monkeypatch):
        """A BOM/CPL delta that is purely THT exclusion must report OK."""
        pcb = _create_pcb_with_mixed_footprints(tmp_path, ["R1", "C1"], ["J1"])
        sch = tmp_path / "board.kicad_sch"
        sch.write_text('(kicad_sch (version 20231120) (generator "eeschema"))')

        checker = PreflightChecker(
            pcb_path=pcb,
            schematic_path=sch,
            manufacturer="jlcpcb-tier1",
            config=PreflightConfig(skip_drc=True, skip_erc=True),
        )
        checker.run_all()

        from kicad_tools.schema.bom import BOM, BOMItem

        # J1 is on the PCB but absent from the BOM -- exactly the shape that
        # produced "1 in CPL but not in BOM" FAIL before the fix.
        bom = BOM(
            items=[
                BOMItem(reference="R1", value="10k", footprint="R_0402", lib_id="Device:R"),
                BOMItem(reference="C1", value="100nF", footprint="C_0402", lib_id="Device:C"),
            ]
        )
        monkeypatch.setattr(checker, "_load_bom", lambda: bom)

        result = checker._check_bom_cpl_match()
        assert result.status == "OK"
        assert "THT excluded" in result.message

    def test_include_tht_override_wins_for_both_ids(self, tmp_path):
        """Explicit ``exclude_tht=False`` (--include-tht) keeps precedence."""
        pcb = _create_pcb_with_mixed_footprints(tmp_path, ["R1"], ["J1"])
        for mfr in ("jlcpcb", "jlcpcb-tier1"):
            checker = PreflightChecker(
                pcb_path=pcb,
                manufacturer=mfr,
                exclude_tht=False,
                config=PreflightConfig(skip_drc=True, skip_erc=True),
            )
            assert checker._exclude_tht is False, mfr
            checker.run_all()
            result = checker._check_tht_in_cpl()
            assert result.status == "WARN", mfr
            assert "SMT-only" in result.message
            # The user-facing message names the ID the user actually passed.
            assert mfr in result.message

    def test_non_jlc_family_still_includes_tht(self, tmp_path):
        pcb = _create_pcb_with_mixed_footprints(tmp_path, ["R1"], ["J1"])
        checker = PreflightChecker(
            pcb_path=pcb,
            manufacturer="generic",
            config=PreflightConfig(skip_drc=True, skip_erc=True),
        )
        assert checker._exclude_tht is False
        checker.run_all()
        result = checker._check_tht_in_cpl()
        assert result.status == "OK"
        assert "included in CPL" in result.message

    def test_drc_limits_still_use_full_manufacturer_id(self, tmp_path, monkeypatch):
        """Tier DRC limits must NOT be resolved through the fab family."""
        import kicad_tools.manufacturers as mfr_mod

        seen: list[str] = []
        real_get_profile = mfr_mod.get_profile

        def _spy(manufacturer_id: str):
            seen.append(manufacturer_id)
            return real_get_profile(manufacturer_id)

        monkeypatch.setattr(mfr_mod, "get_profile", _spy)

        pcb = _create_pcb_with_footprints(tmp_path, ["R1"])
        checker = PreflightChecker(
            pcb_path=pcb,
            manufacturer="jlcpcb-tier1",
            config=PreflightConfig(skip_drc=True, skip_erc=True),
        )
        checker._get_manufacturer_limits()
        assert seen == ["jlcpcb-tier1"]


class TestPairedLeadPitch:
    entry = (
        "  - ref: C1\n    part: RADIAL\n"
        "    lead: {shape: round, diameter_mm: 0.85, source: lead drawing}\n"
        "    lead_pitch: {pads: [1, 2], pitch: {min_mm: 7.0, max_mm: 8.0}, source: cell drawing}\n"
    )

    def check(self, tmp_path, pads, order=None, entry=None):
        pcb = _create_pcb_with_lead_pads(tmp_path, {"C1": pads})
        _write_lead_spec(
            tmp_path,
            entries=self.entry if entry is None else entry,
            manufacturing=_snap_in_order_yaml(pitch_mm="0.152") if order is None else order,
        )
        results = PreflightChecker(
            pcb_path=pcb, config=PreflightConfig(skip_drc=True, skip_erc=True)
        ).run_all()
        result = _find_result(results, "assembly_lead_pitch")
        assert result is not None
        return result

    @pytest.mark.parametrize(
        ("holes", "status", "margin"),
        [
            ((1.2, 1.2), "FAIL", -0.382),
            ((1.65, 1.65), "OK", 0.068),
            ((1.55, 1.75), "OK", 0.068),
            ((1.582, 1.582), "OK", 0.0),
            ((1.58199, 1.58199), "FAIL", -0.00001),
        ],
    )
    def test_pitch_and_individual_holes(self, tmp_path, holes, status, margin):
        # A reversed vertical footprint has the same 7.5 mm centre distance.
        pads = [_tht_pad_at("1", holes[0], 0, 7.5), _tht_pad_at("2", holes[1], 0, 0)]
        r = self.check(tmp_path, pads)
        assert r.status == status
        row = r.data["pairs"][0]
        assert row["fabricated"]["pitch_margin_mm"] == pytest.approx(margin)
        assert row["reference"] == "C1" and row["pads"] == ["1", "2"]

    def test_single_oversized_lead_cannot_borrow_other_hole(self, tmp_path):
        r = self.check(tmp_path, [_tht_pad_at("1", 0.84, 0), _tht_pad_at("2", 3.8, 7.5)])
        row = r.data["pairs"][0]
        assert r.status == "FAIL" and row["nominal"]["individual_margins_mm"][0] < 0
        assert row["nominal"]["pitch_margin_mm"] > 0

    @pytest.mark.parametrize(("hole", "status"), [(1.65, "WARN"), (1.2, "FAIL")])
    def test_missing_order_pitch(self, tmp_path, hole, status):
        r = self.check(
            tmp_path,
            [_tht_pad_at("1", hole, 0), _tht_pad_at("2", hole, 7.5)],
            order=_snap_in_order_yaml(pitch_mm=None),
        )
        assert r.status == status
        assert r.data["pairs"][0]["fabricated"]["status"] == "unassessed"

    def test_unsupported_slot(self, tmp_path):
        r = self.check(
            tmp_path,
            [
                _tht_pad_at("1", 1.65, 0),
                _tht_pad_at("2", 1.65, 7.5).replace("(drill 1.65)", "(drill oval 2.4 1.2)"),
            ],
        )
        assert r.status == "WARN" and "slot" in r.details

    def test_invalid_and_absent_declarations(self, tmp_path):
        r = self.check(
            tmp_path,
            [_tht_pad_at("1", 1.65, 0)],
            entry=self.entry.replace("C1", "C1-C2").replace("pads: [1, 2]", "pads: [1, 1]"),
        )
        assert r.status == "WARN" and "distinct" in r.details
        assert {p["reference"] for p in r.data["pairs"]} == {"C1", "C2"}

    @pytest.mark.parametrize(
        ("geometry", "hole", "expected_status", "low", "high"),
        [
            ("per_axis", 1.65, "WARN", 7.35, (7.65**2 + 0.15**2) ** 0.5),
            ("radial", 1.65, "WARN", 7.35, 7.65),
            ("per_axis", 1.57, "FAIL", 7.35, (7.65**2 + 0.15**2) ** 0.5),
        ],
    )
    def test_per_hole_position_model(self, tmp_path, geometry, hole, expected_status, low, high):
        order = _snap_in_order_yaml(pitch_mm=None) + (
            f"    hole_position_tolerance: {{geometry: {geometry}, maximum_mm: 0.075, source: drill drawing}}\n"
        )
        r = self.check(
            tmp_path, [_tht_pad_at("1", hole, 0), _tht_pad_at("2", hole, 7.5)], order=order
        )
        row = r.data["pairs"][0]
        assert r.status == expected_status
        assert row["fabricated"]["status"] == "unassessed"
        screen = row["position_model"]
        assert screen["bound"]["source"] == "drill drawing"
        assert screen["hole_pitch_interval_mm"] == pytest.approx([low, high])
        assert screen["pitch_margin_mm"] == pytest.approx(hole - 0.08 - 0.85 - (high - 7))
        assert screen["status"] == ("fail" if expected_status == "FAIL" else "pass")

    def test_rotated_per_axis_model(self, tmp_path):
        from math import sqrt

        order = _snap_in_order_yaml(pitch_mm=None) + (
            "    hole_position_tolerance: {geometry: per_axis, maximum_mm: 0.075, source: drill drawing}\n"
        )
        self.check(tmp_path, [_tht_pad_at("1", 1.65, 0), _tht_pad_at("2", 1.65, 7.5)], order=order)
        pcb = tmp_path / "board.kicad_pcb"
        original = pcb.read_text()
        assert "(at 10.0 25)" in original
        pcb.write_text(original.replace("(at 10.0 25)", "(at 10.0 25 45)"))
        checker = PreflightChecker(
            pcb_path=pcb, config=PreflightConfig(skip_drc=True, skip_erc=True)
        )
        row = _find_result(checker.run_all(), "assembly_lead_pitch").data["pairs"][0]
        assert row["position_model"]["hole_pitch_interval_mm"] == pytest.approx(
            [7.5 - sqrt(2) * 0.15, 7.5 + sqrt(2) * 0.15]
        )

    def test_malformed_position_model_keeps_existing_hole_findings(self, tmp_path):
        order = _snap_in_order_yaml(pitch_mm=None) + (
            "    hole_position_tolerance: {geometry: ambiguous, maximum_mm: 0.075, source: drill drawing}\n"
        )
        r = self.check(
            tmp_path, [_tht_pad_at("1", 1.2, 0), _tht_pad_at("2", 1.2, 7.5)], order=order
        )
        row = r.data["pairs"][0]
        assert r.status == "FAIL" and row["nominal"]["status"] == "fail"
        assert row["position_model"]["status"] == "unassessed"
        assert "invalid hole_position_tolerance" in row["position_model"]["reason"]

    @pytest.mark.parametrize(
        "order",
        [
            _snap_in_order_yaml(pitch_mm=None).replace("target_fab: jlcpcb", "target_fab: pcbway"),
            _snap_in_order_yaml(pitch_mm=None).replace("    target_fab: jlcpcb\n", ""),
            "    target_fab: jlcpcb\n",
        ],
    )
    def test_position_model_requires_applicable_order_and_diameter(self, tmp_path, order):
        order += "    hole_position_tolerance: {geometry: radial, maximum_mm: 0.075, source: drill drawing}\n"
        r = self.check(
            tmp_path, [_tht_pad_at("1", 1.65, 0), _tht_pad_at("2", 1.65, 7.5)], order=order
        )
        row = r.data["pairs"][0]
        assert row["position_model"]["status"] == "unassessed"
        assert row["nominal"]["status"] == "pass"

    def test_position_model_does_not_supersede_direct_pitch(self, tmp_path):
        order = _snap_in_order_yaml(pitch_mm="0.05") + (
            "    hole_position_tolerance: {geometry: radial, maximum_mm: 0.5, source: drill drawing}\n"
        )
        r = self.check(
            tmp_path, [_tht_pad_at("1", 1.65, 0), _tht_pad_at("2", 1.65, 7.5)], order=order
        )
        row = r.data["pairs"][0]
        assert r.status == "OK" and row["fabricated"]["status"] == "pass"
        assert "position_model" not in row

    def test_tight_pitch_fails_even_without_finished_diameter(self, tmp_path):
        order = (
            "    target_fab: jlcpcb\n    hole_to_hole_pitch_tolerance_mm: 0.20\n"
            "    hole_to_hole_pitch_tolerance_source: finished pitch drawing\n"
        )
        r = self.check(
            tmp_path, [_tht_pad_at("1", 1.45, 0), _tht_pad_at("2", 1.45, 7.5)], order=order
        )
        row = r.data["pairs"][0]
        assert r.status == "FAIL" and row["nominal"]["status"] == "pass"
        assert row["nominal_holes_at_finished_pitch"]["pitch_margin_mm"] == pytest.approx(-0.1)

    def test_invalid_override_and_missing_footprint_stay_unassessed(self, tmp_path):
        entry = (
            self.entry.replace("C1", "C1-C2")
            + "    pad_leads: {'1': {shape: round, diameter_mm: -1, source: typo}}\n"
        )
        r = self.check(
            tmp_path, [_tht_pad_at("1", 1.65, 0), _tht_pad_at("2", 1.65, 7.5)], entry=entry
        )
        assert r.status == "WARN"
        assert len(r.data["pairs"]) == 2 and all(
            p["status"] == "unassessed" for p in r.data["pairs"]
        )


def _create_pcb_with_thickness_config(
    directory: Path,
    ref_pads: dict[str, list[str]],
    *,
    general_thickness: float | None = 1.6,
    stackup_thicknesses: list[float] | None = None,
    filename: str = "board.kicad_pcb",
) -> Path:
    """Create a PCB with explicit general/stackup thickness control (Issue #11491)."""
    pcb_path = _create_pcb_with_lead_pads(directory, ref_pads, filename=filename)
    text = pcb_path.read_text()
    if general_thickness is None:
        text = text.replace("    (thickness 1.6)\n", "")
    elif general_thickness != 1.6:
        text = text.replace("    (thickness 1.6)\n", f"    (thickness {general_thickness})\n")
    if stackup_thicknesses is not None:
        layer_lines = "\n".join(
            f'      (layer "dielectric {i + 1}" (type "core") (thickness {t}))'
            for i, t in enumerate(stackup_thicknesses)
        )
        setup_block = f"  (setup\n    (stackup\n{layer_lines}\n    )\n  )\n"
        text = text.replace('  (paper "A4")\n', f'  (paper "A4")\n{setup_block}')
    pcb_path.write_text(text)
    return pcb_path


class TestPreflightFormedLeadReachAndBoreSweep:
    """Formed through-hole lead reach and swept-bore slot entry (Issue #11491)."""

    _SLOT_ORDER_YAML = (
        "    target_fab: jlcpcb\n"
        "    order_thickness_mm: 1.60\n"
        "    finished_slot_tolerance:\n"
        "      lower_mm: -0.13\n"
        '      source: "JLCPCB capabilities, plated slot size tolerance"\n'
        "    finished_thickness_tolerance:\n"
        "      upper_mm: 0.16\n"
        '      source: "JLCPCB capabilities, board thickness tolerance (+10%)"\n'
    )

    @staticmethod
    def _stw70_entry(
        *,
        min_free_length_mm: float = 14.20,
        standoff_mm: float = 7.30,
        bend_angle_deg: float = 90,
        bend_radius_mm: float = 1.30,
        transverse_offset_mm: float = 6.51,
        upper_straight_mm: float | None = None,
        bend_plane: str = "thickness",
        slot_angle_deg: float = 0,
    ) -> str:
        up_line = (
            f"        upper_straight_mm: {upper_straight_mm}\n"
            if upper_straight_mm is not None
            else ""
        )
        return (
            "  - ref: Q1\n"
            "    part: STW70N60DM2\n"
            "    lead:\n"
            "      shape: rectangular\n"
            "      width_mm: 1.40\n"
            "      thickness_mm: 0.80\n"
            f"      slot_angle_deg: {slot_angle_deg}\n"
            f"      min_free_length_mm: {min_free_length_mm}\n"
            f"      standoff_mm: {standoff_mm}\n"
            "      form:\n"
            "        kind: two_bend_offset\n"
            f"        bend_angle_deg: {bend_angle_deg}\n"
            f"        bend_radius_mm: {bend_radius_mm}\n"
            f"        transverse_offset_mm: {transverse_offset_mm}\n"
            f"{up_line}"
            f"        bend_plane: {bend_plane}\n"
            '        source: "Softstart Rev E forming drawing"\n'
            '      source: "STW70N60DM2 datasheet Table 8 and Figure 19"\n'
        )

    def test_stw70_90deg_reach_deficit_fails_while_transverse_slot_fit_passes(self, tmp_path):
        """STW70N60DM2 90 deg jog: +0.255 mm slot clearance passes, -0.094/-0.254 mm reach fails."""
        pcb = _create_pcb_with_lead_pads(tmp_path, {"Q1": [_slot_pad("1", 2.90, 1.44)]})
        _write_lead_spec(tmp_path, self._stw70_entry(), self._SLOT_ORDER_YAML)

        result = _run_lead_fit(pcb)

        assert result.status == "FAIL"
        (pad,) = result.data["pads"]
        assert pad["transverse_status"] == "pass"
        assert pad["nominal_wall_clearance_mm"] == pytest.approx(0.320)
        assert pad["tolerance"]["wall_clearance_mm"] == pytest.approx(0.255)
        assert pad["tolerance"]["status"] == "pass"

        reach = pad["reach"]
        assert reach["evidence_declared"] is True
        assert reach["min_free_length_mm"] == pytest.approx(14.20)
        assert reach["standoff_mm"] == pytest.approx(7.30)
        assert reach["board_thickness_mm"] == pytest.approx(1.60)
        assert reach["board_thickness_source"] == "order"
        assert reach["extra_developed_length_mm"] == pytest.approx(5.394)
        assert reach["vertical_reach_below_front_copper_mm"] == pytest.approx(1.506)
        assert reach["nominal_projection_mm"] == pytest.approx(-0.094)
        assert reach["nominal_status"] == "fail"
        assert reach["tolerance"]["status"] == "fail"
        assert reach["tolerance"]["max_board_thickness_mm"] == pytest.approx(1.76)
        assert reach["tolerance"]["projection_mm"] == pytest.approx(-0.254)
        assert reach["status"] == "fail"

        sweep = pad["bore_sweep"]
        assert sweep["bend_ends_at_z_mm"] == pytest.approx(-4.700)
        assert sweep["curved_metal_in_bore"] is False
        assert sweep["nominal_wall_clearance_mm"] == pytest.approx(0.320)
        assert sweep["tolerance"]["wall_clearance_mm"] == pytest.approx(0.255)
        assert sweep["status"] == "pass"

        assert pad["status"] == "fail"
        assert result.data["summary"]["reach_failed"] == 1
        assert result.data["summary"]["bore_sweep_failed"] == 0
        assert "+0.255 mm" in result.details
        assert "-0.094 mm" in result.details
        assert "-0.254 mm" in result.details

    def test_14_35mm_lead_passes_nominal_1_60mm_but_fails_1_76mm_tolerance(self, tmp_path):
        """Nominal 1.60 mm passes (+0.056 mm), upper board thickness 1.76 mm fails (-0.104 mm)."""
        pcb = _create_pcb_with_lead_pads(tmp_path, {"Q1": [_slot_pad("1", 2.90, 1.44)]})
        _write_lead_spec(
            tmp_path,
            self._stw70_entry(min_free_length_mm=14.35),
            self._SLOT_ORDER_YAML,
        )

        result = _run_lead_fit(pcb)

        assert result.status == "FAIL"
        (pad,) = result.data["pads"]
        assert pad["transverse_status"] == "pass"
        assert pad["reach"]["nominal_projection_mm"] == pytest.approx(0.056)
        assert pad["reach"]["nominal_status"] == "pass"
        assert pad["reach"]["tolerance"]["projection_mm"] == pytest.approx(-0.104)
        assert pad["reach"]["tolerance"]["status"] == "fail"
        assert pad["reach"]["status"] == "fail"
        assert pad["bore_sweep"]["status"] == "pass"
        assert pad["status"] == "fail"

    @pytest.mark.parametrize(
        ("angle_deg", "upper_straight", "expected_extra", "expected_proj", "expected_z_end"),
        [
            (40, None, 2.292, 3.008, 1.405),
            (45, 0.5, 2.585, 2.715, 0.787),
        ],
    )
    def test_shallower_bend_regains_reach_but_fails_swept_bore_slot_entry(
        self, tmp_path, angle_deg, upper_straight, expected_extra, expected_proj, expected_z_end
    ):
        """Centered tip fits (+0.255 mm) and reach passes, yet curved metal hits slot entrance."""
        pcb = _create_pcb_with_lead_pads(tmp_path, {"Q1": [_slot_pad("1", 2.90, 1.44)]})
        _write_lead_spec(
            tmp_path,
            self._stw70_entry(bend_angle_deg=angle_deg, upper_straight_mm=upper_straight),
            self._SLOT_ORDER_YAML,
        )

        result = _run_lead_fit(pcb)

        assert result.status == "FAIL"
        (pad,) = result.data["pads"]
        assert pad["transverse_status"] == "pass"
        assert pad["tolerance"]["wall_clearance_mm"] == pytest.approx(0.255)
        assert pad["reach"]["extra_developed_length_mm"] == pytest.approx(expected_extra)
        assert pad["reach"]["nominal_projection_mm"] == pytest.approx(expected_proj)
        assert pad["reach"]["status"] == "pass"

        sweep = pad["bore_sweep"]
        assert sweep["bend_ends_at_z_mm"] == pytest.approx(expected_z_end)
        assert sweep["curved_metal_in_bore"] is True
        assert sweep["nominal_wall_clearance_mm"] < 0
        assert sweep["nominal_status"] == "fail"
        assert sweep["tolerance"]["wall_clearance_mm"] < 0
        assert sweep["tolerance"]["status"] == "fail"
        assert sweep["status"] == "fail"
        assert pad["status"] == "fail"
        assert result.data["summary"]["reach_failed"] == 0
        assert result.data["summary"]["bore_sweep_failed"] == 1

    def test_bend_plane_width_clears_slot_where_thickness_fails(self, tmp_path):
        """Bending along the slot long axis (bend_plane: width) clears at 45 deg, upper 0.5 mm."""
        pcb = _create_pcb_with_lead_pads(tmp_path, {"Q1": [_slot_pad("1", 2.90, 1.44)]})
        _write_lead_spec(
            tmp_path,
            self._stw70_entry(bend_angle_deg=45, upper_straight_mm=0.5, bend_plane="width"),
            self._SLOT_ORDER_YAML,
        )

        result = _run_lead_fit(pcb)

        (pad,) = result.data["pads"]
        assert pad["transverse_status"] == "pass"
        assert pad["reach"]["status"] == "pass"
        assert pad["bore_sweep"]["curved_metal_in_bore"] is True
        assert pad["bore_sweep"]["nominal_wall_clearance_mm"] > 0
        assert pad["bore_sweep"]["tolerance"]["wall_clearance_mm"] > 0
        assert pad["bore_sweep"]["status"] == "pass"
        assert pad["status"] == "pass"
        assert result.status == "OK"

    def test_straight_cross_section_only_leads_stay_compatible(self, tmp_path):
        """Cross-section-only round and slot leads stay OK with unassessed reach/bore_sweep."""
        pcb = _create_pcb_with_lead_pads(
            tmp_path,
            {"Q1": [_slot_pad("1", 2.90, 1.44), _tht_pad("2", 2.20)]},
        )
        entries = (
            "  - ref: Q1\n"
            "    part: STW70N60DM2\n"
            "    lead:\n"
            "      shape: rectangular\n"
            "      width_mm: 1.40\n"
            "      thickness_mm: 0.80\n"
            "      slot_angle_deg: 0\n"
            '      source: "datasheet"\n'
        )
        order = (
            _LEAD_FIT_TOLERANCE_YAML
            + "    target_fab: jlcpcb\n"
            + "    finished_slot_tolerance: {lower_mm: -0.13, source: slot table}\n"
        )
        _write_lead_spec(tmp_path, entries, order)

        result = _run_lead_fit(pcb)

        assert result.status == "OK"
        for pad in result.data["pads"]:
            assert pad["transverse_status"] == "pass"
            assert pad["status"] == "pass"
            assert pad["reach"]["status"] == "unassessed"
            assert pad["reach"]["evidence_declared"] is False
            assert pad["bore_sweep"]["status"] == "unassessed"
            assert pad["bore_sweep"]["evidence_declared"] is False
        assert result.data["summary"]["reach_unassessed"] == 0
        assert result.data["summary"]["bore_sweep_unassessed"] == 0

    def test_explicit_straight_form_zero_projection_passes_and_sub_micron_deficit_fails(
        self, tmp_path
    ):
        """Zero projection (flush) passes with no assumed floor; -0.0004 mm fails before rounding."""
        pcb = _create_pcb_with_lead_pads(
            tmp_path,
            {"Q1": [_tht_pad("1", 2.20), _tht_pad("2", 2.20)]},
        )
        entries = (
            "  - ref: Q1\n"
            "    part: STRAIGHT-1\n"
            "    pad_leads:\n"
            "      '1':\n"
            "        shape: round\n"
            "        diameter_mm: 1.00\n"
            "        min_free_length_mm: 8.90\n"
            "        standoff_mm: 7.30\n"
            "        form: {kind: straight}\n"
            '        source: "datasheet"\n'
            "      '2':\n"
            "        shape: round\n"
            "        diameter_mm: 1.00\n"
            "        min_free_length_mm: 8.8996\n"
            "        standoff_mm: 7.30\n"
            "        form: {kind: straight}\n"
            '        source: "datasheet"\n'
        )
        order = (
            _LEAD_FIT_TOLERANCE_YAML
            + "    target_fab: jlcpcb\n"
            + "    order_thickness_mm: 1.60\n"
            + "    finished_thickness_tolerance: {upper_mm: 0.0, source: exact}\n"
        )
        _write_lead_spec(tmp_path, entries, order)

        result = _run_lead_fit(pcb)

        by_pad = {p["pad"]: p for p in result.data["pads"]}
        assert by_pad["1"]["reach"]["extra_developed_length_mm"] == 0.0
        assert by_pad["1"]["reach"]["nominal_projection_mm"] == 0.0
        assert by_pad["1"]["reach"]["nominal_status"] == "pass"
        assert by_pad["1"]["reach"]["status"] == "pass"
        assert by_pad["1"]["bore_sweep"]["curved_metal_in_bore"] is False
        assert by_pad["1"]["bore_sweep"]["status"] == "pass"
        assert by_pad["1"]["status"] == "pass"

        assert by_pad["2"]["reach"]["nominal_status"] == "fail"
        assert by_pad["2"]["reach"]["status"] == "fail"
        assert by_pad["2"]["status"] == "fail"
        assert result.status == "FAIL"

    def test_incomplete_jog_fails_reach_explicitly(self, tmp_path):
        """A lead shorter than upper_straight + ds_jog fails reach cleanly."""
        pcb = _create_pcb_with_lead_pads(tmp_path, {"Q1": [_slot_pad("1", 2.90, 1.44)]})
        _write_lead_spec(
            tmp_path,
            self._stw70_entry(min_free_length_mm=5.00),
            self._SLOT_ORDER_YAML,
        )

        result = _run_lead_fit(pcb)

        assert result.status == "FAIL"
        (pad,) = result.data["pads"]
        assert pad["transverse_status"] == "pass"
        assert pad["reach"]["status"] == "fail"
        assert pad["reach"]["jog_complete"] is False
        assert "shorter than" in pad["reach"]["reason"]
        assert pad["status"] == "fail"

    def test_partial_axial_and_form_evidence_warns(self, tmp_path):
        """Partial declarations (form without length, or length+standoff without form) warn."""
        pcb = _create_pcb_with_lead_pads(
            tmp_path, {"Q1": [_slot_pad("1", 2.90, 1.44), _slot_pad("2", 2.90, 1.44)]}
        )
        entries = (
            "  - ref: Q1\n"
            "    part: STW70N60DM2\n"
            "    pad_leads:\n"
            "      '1':\n"
            "        shape: rectangular\n"
            "        width_mm: 1.40\n"
            "        thickness_mm: 0.80\n"
            "        slot_angle_deg: 0\n"
            "        standoff_mm: 7.30\n"
            "        form:\n"
            "          kind: two_bend_offset\n"
            "          bend_angle_deg: 90\n"
            "          bend_radius_mm: 1.30\n"
            "          transverse_offset_mm: 6.51\n"
            "          bend_plane: thickness\n"
            '          source: "forming"\n'
            '        source: "datasheet"\n'
            "      '2':\n"
            "        shape: rectangular\n"
            "        width_mm: 1.40\n"
            "        thickness_mm: 0.80\n"
            "        slot_angle_deg: 0\n"
            "        min_free_length_mm: 14.20\n"
            "        standoff_mm: 7.30\n"
            '        source: "datasheet"\n'
        )
        _write_lead_spec(tmp_path, entries, self._SLOT_ORDER_YAML)

        result = _run_lead_fit(pcb)

        assert result.status == "WARN"
        by_pad = {p["pad"]: p for p in result.data["pads"]}
        assert by_pad["1"]["transverse_status"] == "pass"
        assert by_pad["1"]["reach"]["status"] == "unassessed"
        assert by_pad["1"]["reach"]["evidence_declared"] is True
        assert "min_free_length_mm" in by_pad["1"]["reach"]["reason"]
        assert by_pad["2"]["reach"]["status"] == "unassessed"
        assert "form" in by_pad["2"]["reach"]["reason"]
        assert by_pad["2"]["bore_sweep"]["status"] == "unassessed"
        assert result.data["summary"]["reach_unassessed"] == 2

    def test_board_thickness_missing_conflicting_and_stackup_sources(self, tmp_path):
        """Missing or conflicting PCB thickness stays unassessed; never defaults to 1.60 mm."""
        entry = self._stw70_entry(min_free_length_mm=16.00)
        order_no_thick = (
            "    target_fab: jlcpcb\n"
            "    finished_slot_tolerance: {lower_mm: -0.13, source: slot table}\n"
            "    finished_thickness_tolerance: {upper_mm: 0.16, source: thickness table}\n"
        )

        # Missing thickness entirely
        pcb_none = _create_pcb_with_thickness_config(
            tmp_path, {"Q1": [_slot_pad("1", 2.90, 1.44)]}, general_thickness=None
        )
        _write_lead_spec(tmp_path, entry, order_no_thick)
        res_none = _run_lead_fit(pcb_none)
        assert res_none.status == "WARN"
        assert res_none.data["pads"][0]["reach"]["status"] == "unassessed"

        # Conflicting general (1.6) vs stackup (2.0)
        pcb_conflict = _create_pcb_with_thickness_config(
            tmp_path,
            {"Q1": [_slot_pad("1", 2.90, 1.44)]},
            general_thickness=1.6,
            stackup_thicknesses=[1.0, 1.0],
        )
        res_conflict = _run_lead_fit(pcb_conflict)
        assert res_conflict.status == "WARN"
        assert res_conflict.data["pads"][0]["reach"]["status"] == "unassessed"
        assert "conflicting" in res_conflict.data["pads"][0]["reach"]["reason"]

        # Unambiguous stackup (general=None, stackup=1.6)
        pcb_stackup = _create_pcb_with_thickness_config(
            tmp_path,
            {"Q1": [_slot_pad("1", 2.90, 1.44)]},
            general_thickness=None,
            stackup_thicknesses=[0.8, 0.8],
        )
        res_stackup = _run_lead_fit(pcb_stackup)
        assert res_stackup.status == "OK"
        assert res_stackup.data["pads"][0]["reach"]["board_thickness_source"] == "stackup"

        # Unambiguous general (general=1.6, no stackup)
        pcb_general = _create_pcb_with_thickness_config(
            tmp_path, {"Q1": [_slot_pad("1", 2.90, 1.44)]}, general_thickness=1.6
        )
        res_general = _run_lead_fit(pcb_general)
        assert res_general.status == "OK"
        assert res_general.data["pads"][0]["reach"]["board_thickness_source"] == "general"

    def test_thickness_tolerance_missing_wrong_fab_and_malformed_isolated(self, tmp_path):
        """Missing, wrong-fab, or malformed finished_thickness_tolerance leaves tolerance unassessed."""
        pcb = _create_pcb_with_lead_pads(tmp_path, {"Q1": [_slot_pad("1", 2.90, 1.44)]})
        entry = self._stw70_entry(min_free_length_mm=16.00)

        for label, order in [
            (
                "missing",
                "    target_fab: jlcpcb\n"
                "    order_thickness_mm: 1.60\n"
                "    finished_slot_tolerance: {lower_mm: -0.13, source: slot table}\n",
            ),
            (
                "wrong_fab",
                "    target_fab: pcbway\n"
                "    order_thickness_mm: 1.60\n"
                "    finished_slot_tolerance: {lower_mm: -0.13, source: slot table}\n"
                "    finished_thickness_tolerance: {upper_mm: 0.16, source: pcbway table}\n",
            ),
            (
                "malformed",
                "    target_fab: jlcpcb\n"
                "    order_thickness_mm: 1.60\n"
                "    finished_slot_tolerance: {lower_mm: -0.13, source: slot table}\n"
                "    finished_thickness_tolerance: {upper_mm: -0.10, source: bad}\n",
            ),
        ]:
            _write_lead_spec(tmp_path, entry, order)
            result = _run_lead_fit(pcb)
            (pad,) = result.data["pads"]
            assert result.status == "WARN", label
            assert pad["transverse_status"] == "pass", label
            assert pad["reach"]["nominal_status"] == "pass", label
            assert pad["reach"]["tolerance"]["status"] == "unassessed", label
            assert result.data["summary"]["reach_tolerance_unassessed"] == 1, label

    def test_malformed_axial_and_form_fields_isolated_from_transverse_fit(self, tmp_path):
        """Malformed form/axial fields keep valid cross-section transverse fit passing."""
        pcb = _create_pcb_with_lead_pads(
            tmp_path, {"Q1": [_slot_pad("1", 2.90, 1.44), _slot_pad("2", 2.90, 1.44)]}
        )
        entries = (
            "  - ref: Q1\n"
            "    part: STW70N60DM2\n"
            "    pad_leads:\n"
            "      '1':\n"
            "        shape: rectangular\n"
            "        width_mm: 1.40\n"
            "        thickness_mm: 0.80\n"
            "        slot_angle_deg: 0\n"
            "        min_free_length_mm: -5.0\n"
            "        standoff_mm: 7.30\n"
            '        source: "datasheet"\n'
            "      '2':\n"
            "        shape: rectangular\n"
            "        width_mm: 1.40\n"
            "        thickness_mm: 0.80\n"
            "        slot_angle_deg: 0\n"
            "        min_free_length_mm: 14.20\n"
            "        standoff_mm: 7.30\n"
            "        form:\n"
            "          kind: two_bend_offset\n"
            "          bend_angle_deg: 90\n"
            "          bend_radius_mm: 0.20\n"
            "          transverse_offset_mm: 6.51\n"
            "          bend_plane: thickness\n"
            '          source: "impossible inner radius"\n'
            '        source: "datasheet"\n'
        )
        _write_lead_spec(tmp_path, entries, self._SLOT_ORDER_YAML)

        result = _run_lead_fit(pcb)

        assert result.status == "WARN"
        by_pad = {p["pad"]: p for p in result.data["pads"]}
        for pad_no in ("1", "2"):
            assert by_pad[pad_no]["transverse_status"] == "pass"
            assert by_pad[pad_no]["tolerance"]["wall_clearance_mm"] == pytest.approx(0.255)
            assert by_pad[pad_no]["reach"]["status"] == "unassessed"
            assert by_pad[pad_no]["reach"]["evidence_declared"] is True
            assert by_pad[pad_no]["bore_sweep"]["status"] == "unassessed"

    def test_formed_round_lead_in_slot_and_round_hole(self, tmp_path):
        """Formed round lead in a slot needs bend_slot_angle_deg; round hole sweeps radially."""
        pcb = _create_pcb_with_lead_pads(
            tmp_path,
            {"Q1": [_slot_pad("1", 2.90, 1.44), _slot_pad("2", 2.90, 1.44), _tht_pad("3", 1.60)]},
        )
        entries = (
            "  - ref: Q1\n"
            "    part: ROUND-FORM\n"
            "    pad_leads:\n"
            "      '1':\n"
            "        shape: round\n"
            "        diameter_mm: 1.00\n"
            "        min_free_length_mm: 14.20\n"
            "        standoff_mm: 7.30\n"
            "        form:\n"
            "          kind: two_bend_offset\n"
            "          bend_angle_deg: 40\n"
            "          bend_radius_mm: 1.30\n"
            "          transverse_offset_mm: 6.51\n"
            '          source: "forming"\n'
            '        source: "datasheet"\n'
            "      '2':\n"
            "        shape: round\n"
            "        diameter_mm: 1.00\n"
            "        min_free_length_mm: 14.20\n"
            "        standoff_mm: 7.30\n"
            "        form:\n"
            "          kind: two_bend_offset\n"
            "          bend_angle_deg: 40\n"
            "          bend_radius_mm: 1.30\n"
            "          transverse_offset_mm: 6.51\n"
            "          bend_slot_angle_deg: 0\n"
            '          source: "forming"\n'
            '        source: "datasheet"\n'
            "      '3':\n"
            "        shape: round\n"
            "        diameter_mm: 1.00\n"
            "        min_free_length_mm: 14.20\n"
            "        standoff_mm: 7.30\n"
            "        form:\n"
            "          kind: two_bend_offset\n"
            "          bend_angle_deg: 40\n"
            "          bend_radius_mm: 1.30\n"
            "          transverse_offset_mm: 6.51\n"
            '          source: "forming"\n'
            '        source: "datasheet"\n'
        )
        order = self._SLOT_ORDER_YAML + _LEAD_FIT_TOLERANCE_YAML
        _write_lead_spec(tmp_path, entries, order)

        result = _run_lead_fit(pcb)

        by_pad = {p["pad"]: p for p in result.data["pads"]}
        # Pad 1: round formed lead in slot without bend_slot_angle_deg -> bore_sweep unassessed
        assert by_pad["1"]["transverse_status"] == "pass"
        assert by_pad["1"]["reach"]["status"] == "pass"
        assert by_pad["1"]["bore_sweep"]["status"] == "unassessed"
        assert "bend_slot_angle_deg" in by_pad["1"]["bore_sweep"]["reason"]

        # Pad 2: round formed lead in slot bent along major axis (0 deg) -> clears nominal, fails min
        assert by_pad["2"]["bore_sweep"]["curved_metal_in_bore"] is True
        assert by_pad["2"]["bore_sweep"]["nominal_wall_clearance_mm"] == pytest.approx(0.016)
        assert by_pad["2"]["bore_sweep"]["nominal_status"] == "pass"
        assert by_pad["2"]["bore_sweep"]["tolerance"]["status"] == "fail"

        # Pad 3: round formed lead in 1.60 mm round hole -> centered shank passes, swept bend fails
        assert by_pad["3"]["transverse_status"] == "pass"
        assert by_pad["3"]["reach"]["status"] == "pass"
        assert by_pad["3"]["bore_sweep"]["curved_metal_in_bore"] is True
        assert by_pad["3"]["bore_sweep"]["nominal_wall_clearance_mm"] < 0
        assert by_pad["3"]["bore_sweep"]["status"] == "fail"
        assert result.status == "FAIL"

    def test_schema_validators_reject_invalid_lead_form_and_thickness_tolerance(self):
        """Schema rejects impossible bends, mismatched planes, and invalid thickness tolerance."""
        from pydantic import ValidationError

        from kicad_tools.spec.schema import (
            FinishedBoardThicknessTolerance,
            LeadFormProfile,
            LeadProfile,
        )

        # Negative middle straight length: 2 * 1.30 * (1 - cos(90)) = 2.60 > 2.50
        with pytest.raises(ValidationError):
            LeadFormProfile(
                kind="two_bend_offset",
                bend_angle_deg=90,
                bend_radius_mm=1.30,
                transverse_offset_mm=2.50,
                bend_plane="thickness",
                source="forming",
            )

        # Bend fields rejected on kind="straight"
        with pytest.raises(ValidationError):
            LeadFormProfile(kind="straight", bend_angle_deg=45)

        # Inner radius < half in-plane dimension (0.30 < 0.80 / 2)
        with pytest.raises(ValidationError):
            LeadProfile(
                shape="rectangular",
                width_mm=1.40,
                thickness_mm=0.80,
                source="ds",
                form=LeadFormProfile(
                    kind="two_bend_offset",
                    bend_angle_deg=90,
                    bend_radius_mm=0.30,
                    transverse_offset_mm=6.51,
                    bend_plane="thickness",
                    source="forming",
                ),
            )

        # Rectangular formed lead requires bend_plane and rejects bend_slot_angle_deg
        with pytest.raises(ValidationError):
            LeadProfile(
                shape="rectangular",
                width_mm=1.40,
                thickness_mm=0.80,
                source="ds",
                form=LeadFormProfile(
                    kind="two_bend_offset",
                    bend_angle_deg=90,
                    bend_radius_mm=1.30,
                    transverse_offset_mm=6.51,
                    source="forming",
                ),
            )
        with pytest.raises(ValidationError):
            LeadProfile(
                shape="rectangular",
                width_mm=1.40,
                thickness_mm=0.80,
                source="ds",
                form=LeadFormProfile(
                    kind="two_bend_offset",
                    bend_angle_deg=90,
                    bend_radius_mm=1.30,
                    transverse_offset_mm=6.51,
                    bend_plane="thickness",
                    bend_slot_angle_deg=0,
                    source="forming",
                ),
            )

        # Round lead rejects bend_plane
        with pytest.raises(ValidationError):
            LeadProfile(
                shape="round",
                diameter_mm=1.00,
                source="ds",
                form=LeadFormProfile(
                    kind="two_bend_offset",
                    bend_angle_deg=90,
                    bend_radius_mm=1.30,
                    transverse_offset_mm=6.51,
                    bend_plane="thickness",
                    source="forming",
                ),
            )

        # Negative upper_mm or blank source rejected on FinishedBoardThicknessTolerance
        with pytest.raises(ValidationError):
            FinishedBoardThicknessTolerance(upper_mm=-0.1, source="fab")
        with pytest.raises(ValidationError):
            FinishedBoardThicknessTolerance(upper_mm=0.16, source="   ")

    def test_unassessed_slot_orientation_does_not_hide_reach_failure(self, tmp_path):
        """Missing slot_angle_deg leaves transverse/bore_sweep unassessed but still fails reach."""
        pcb = _create_pcb_with_lead_pads(tmp_path, {"Q1": [_slot_pad("1", 2.90, 1.44)]})
        entry = self._stw70_entry().replace("      slot_angle_deg: 0\n", "")
        _write_lead_spec(tmp_path, entry, self._SLOT_ORDER_YAML)

        result = _run_lead_fit(pcb)

        assert result.status == "FAIL"
        (pad,) = result.data["pads"]
        assert pad["transverse_status"] == "unassessed"
        assert pad["reach"]["status"] == "fail"
        assert pad["reach"]["nominal_projection_mm"] == pytest.approx(-0.094)
        assert pad["bore_sweep"]["status"] == "unassessed"
        assert pad["status"] == "fail"
        assert "-0.094 mm" in result.details

    def test_round_lead_angled_bend_plane_in_slot(self, tmp_path):
        """Non-cardinal bend_slot_angle_deg (45 deg) evaluates the elliptical swept boundary."""
        pcb = _create_pcb_with_lead_pads(tmp_path, {"Q1": [_slot_pad("1", 2.90, 1.44)]})
        entry = (
            "  - ref: Q1\n"
            "    part: ROUND-45\n"
            "    lead:\n"
            "      shape: round\n"
            "      diameter_mm: 1.00\n"
            "      min_free_length_mm: 14.20\n"
            "      standoff_mm: 7.30\n"
            "      form:\n"
            "        kind: two_bend_offset\n"
            "        bend_angle_deg: 40\n"
            "        bend_radius_mm: 1.30\n"
            "        transverse_offset_mm: 6.51\n"
            "        bend_slot_angle_deg: 45\n"
            '        source: "forming"\n'
            '      source: "datasheet"\n'
        )
        _write_lead_spec(tmp_path, entry, self._SLOT_ORDER_YAML)

        result = _run_lead_fit(pcb)

        assert result.status == "FAIL"
        (pad,) = result.data["pads"]
        assert pad["transverse_status"] == "pass"
        assert pad["reach"]["status"] == "pass"
        assert pad["bore_sweep"]["curved_metal_in_bore"] is True
        assert pad["bore_sweep"]["nominal_wall_clearance_mm"] == pytest.approx(-0.414)
        assert pad["bore_sweep"]["status"] == "fail"
