"""Purchasing fields travel from symbols to PCB footprints (issue #11596).

The first pcba-bench matrix failed every kicad-tools board on "missing LCSC
field in footprint": the schematic symbols carried the part number, the
footprints ``kct create-pcb`` wrote did not, and a BOM or CPL built from the
PCB alone therefore had nothing to order from.

``kct create-pcb`` now carries the fields (``tests/test_create_pcb_cmd.py``).
These tests cover the two commands that deal with boards that predate it:
``kct validate --sync`` reports a footprint whose field is missing from or
differs from its symbol, and ``kct sync --apply`` fills or corrects it.
"""

from __future__ import annotations

import json
import shutil
from collections.abc import Sequence
from pathlib import Path

import pytest

from kicad_tools.cli.sync_cmd import main as sync_cmd_main
from kicad_tools.cli.validate_sync_cmd import main as validate_sync_main
from kicad_tools.schema.pcb import PCB
from kicad_tools.sexp import parse_string
from kicad_tools.validate.netlist import NetlistValidator

# A one-resistor project.  Its PCB footprint is swapped for the schematic's
# below, so the only drift left is whatever fields a test injects.
FIXTURE = Path(__file__).parent / "fixtures" / "removed_pad_scan_project"
SCHEMATIC = "removed_pad_scan.kicad_sch"
BOARD = "removed_pad_scan.kicad_pcb"


def _hidden(name: str, value: str) -> str:
    """A hidden property node, as KiCad writes one."""
    return f'(property "{name}" "{value}" (at 0 0 0) (layer "F.Fab") (hide yes))'


def _project(
    tmp_path: Path,
    *,
    symbol_fields: Sequence[str] = (),
    board_fields: Sequence[str] = (),
    board_only: bool = False,
) -> tuple[Path, Path]:
    """Copy the fixture and inject ``(property ...)`` nodes on either side."""
    root = shutil.copytree(FIXTURE, tmp_path / "board")
    schematic, pcb = root / SCHEMATIC, root / BOARD
    if symbol_fields:
        injected = " ".join(symbol_fields)
        schematic.write_text(
            schematic.read_text().replace(
                '(property "Reference"', f'{injected} (property "Reference"', 1
            )
        )
    board = parse_string(pcb.read_text())
    footprint = board.find("footprint")
    footprint.children[0].value = "scanlib:ProjFP"
    if board_only:
        footprint.append(parse_string("(attr board_only)"))
    for node in board_fields:
        footprint.append(parse_string(node))
    pcb.write_text(board.to_string())
    return schematic, pcb


def _pcb_lcsc(pcb: Path) -> tuple[str, str]:
    """The saved footprint's LCSC value and whether its property is hidden."""
    placed = PCB.load(str(pcb)).get_footprint("R1")
    prop = next(n for n in placed._sexp_node.find_children("property") if n.get_string(0) == "LCSC")
    return placed.properties["LCSC"], prop.find_child("hide").get_string(0)


@pytest.mark.parametrize("field", ["LCSC", "MPN", "Manufacturer"])
@pytest.mark.parametrize("differs", [False, True], ids=["missing", "differing"])
def test_validate_sync_reports_footprint_field(tmp_path, capsys, field, differs):
    """A footprint's LCSC/MPN/Manufacturer is checked against its symbol's.

    A differing value assembles a different part, so it is an error.  A
    missing one is a warning: boards written before the field was carried
    are otherwise sound, and ``kct sync --apply`` fills it.
    """
    schematic, pcb = _project(
        tmp_path,
        symbol_fields=[_hidden(field, "C1234")],
        board_fields=[_hidden(field, "C0000")] if differs else (),
    )
    severity = "error" if differs else "warning"
    message = (
        f'R1 {field} mismatch: schematic has "C1234", PCB has "C0000"'
        if differs
        else f'R1 missing {field} on PCB: schematic has "C1234"'
    )
    result = NetlistValidator(schematic, pcb).validate()

    [issue] = result.property_mismatches
    assert issue.severity == severity
    assert issue.category == "property_mismatch"
    assert (issue.reference, issue.property_name) == ("R1", field)
    assert issue.message == message
    assert "kct sync --apply" in issue.suggestion
    assert result.error_count == (1 if differs else 0)
    assert "Property mismatches: 1" in result.summary()
    assert issue.to_dict()["property"] == field

    assert validate_sync_main([str(schematic), str(pcb)]) == (1 if differs else 0)
    out = capsys.readouterr().out
    assert "PROPERTY MISMATCHES (1)" in out
    assert message in out


def test_validate_sync_json_lists_property_mismatches(tmp_path, capsys):
    schematic, pcb = _project(tmp_path, symbol_fields=[_hidden("LCSC", "C1234")])

    assert validate_sync_main([str(schematic), str(pcb), "--format", "json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["summary"]["property_mismatches"] == 1
    [issue] = doc["issues"]
    assert (issue["category"], issue["reference"], issue["property"]) == (
        "property_mismatch",
        "R1",
        "LCSC",
    )


def test_validate_sync_verbose_names_the_field(tmp_path, capsys):
    schematic, pcb = _project(tmp_path, symbol_fields=[_hidden("LCSC", "C1234")])

    validate_sync_main([str(schematic), str(pcb), "--verbose"])
    assert "Field: LCSC" in capsys.readouterr().out


def test_validate_sync_ignores_fields_the_symbol_lacks(tmp_path):
    """A footprint is never asked for a field its symbol does not carry."""
    schematic, pcb = _project(
        tmp_path,
        board_fields=[_hidden("LCSC", "C9999"), _hidden("MPN", "")],
    )

    assert NetlistValidator(schematic, pcb).validate().property_mismatches == []


def test_validate_sync_skips_board_only_footprints(tmp_path):
    """A board-only footprint has no symbol link to copy a field from."""
    schematic, pcb = _project(tmp_path, symbol_fields=[_hidden("LCSC", "C1234")], board_only=True)

    assert NetlistValidator(schematic, pcb).validate().property_mismatches == []


def test_validate_sync_checks_every_alias_spelling(tmp_path):
    """Each PCB alias must agree, since ``kct sync`` rewrites each one."""
    schematic, pcb = _project(
        tmp_path,
        symbol_fields=[_hidden("LCSC", "C1234")],
        board_fields=[_hidden("JLCPCB", "C1234"), _hidden("LCSC", "C0000")],
    )

    issues = NetlistValidator(schematic, pcb).validate().property_mismatches
    assert [(i.severity, i.property_name, i.message) for i in issues] == [
        ("error", "LCSC", 'R1 LCSC mismatch: schematic has "C1234", PCB has "C0000"')
    ]


def test_validate_sync_names_a_differing_alias_as_spelled_on_the_pcb(tmp_path):
    schematic, pcb = _project(
        tmp_path,
        symbol_fields=[_hidden("LCSC", "C1234")],
        board_fields=[_hidden("JLC", "C0000")],
    )

    [issue] = NetlistValidator(schematic, pcb).validate().property_mismatches
    assert issue.property_name == "JLC"
    assert issue.message == 'R1 LCSC mismatch: schematic has "C1234", PCB JLC has "C0000"'


def test_validate_sync_passes_a_field_that_matches(tmp_path):
    schematic, pcb = _project(
        tmp_path, symbol_fields=[_hidden("LCSC", "C1234")], board_fields=[_hidden("LCSC", "C1234")]
    )

    result = NetlistValidator(schematic, pcb).validate()
    assert result.property_mismatches == []
    assert result.in_sync


@pytest.mark.parametrize(
    "board_fields",
    [(), (_hidden("LCSC", "C0000"),)],
    ids=["missing", "differing"],
)
def test_sync_apply_fills_and_corrects_lcsc(tmp_path, capsys, board_fields):
    """``kct sync --apply`` gives an existing board's footprint the symbol's LCSC."""
    schematic, pcb = _project(
        tmp_path, symbol_fields=[_hidden("LCSC", "C1234")], board_fields=board_fields
    )
    assert len(NetlistValidator(schematic, pcb).validate().property_mismatches) == 1

    argv = ["--apply", "--confirm", "--schematic", str(schematic), "--pcb", str(pcb)]
    assert sync_cmd_main([*argv, "--format", "json"]) == 0
    changes = json.loads(capsys.readouterr().out)["changes"]
    assert changes == [
        {
            "reference": "R1",
            "change_type": "update_property",
            "old_value": "C0000" if board_fields else "",
            "new_value": "C1234",
            "applied": True,
            "property": "LCSC",
        }
    ]

    assert _pcb_lcsc(pcb) == ("C1234", "yes")
    assert NetlistValidator(schematic, pcb).validate().property_mismatches == []

    # Nothing left to do: a second apply leaves the file untouched.
    before = pcb.read_bytes()
    assert sync_cmd_main(argv) == 0
    assert pcb.read_bytes() == before


def test_sync_apply_never_erases_a_field_the_symbol_lacks(tmp_path):
    schematic, pcb = _project(tmp_path, board_fields=[_hidden("LCSC", "C9999")])

    argv = ["--apply", "--confirm", "--schematic", str(schematic), "--pcb", str(pcb)]
    assert sync_cmd_main(argv) == 0

    assert _pcb_lcsc(pcb) == ("C9999", "yes")


def test_validate_sync_accepts_a_loaded_schematic_object(tmp_path):
    """A ``Schematic`` object (``Project.check_sync``) unwraps SymbolProperty values."""
    from kicad_tools.schema.schematic import Schematic

    schematic, pcb = _project(
        tmp_path,
        symbol_fields=[_hidden("LCSC", "C1234")],
        board_fields=[_hidden("LCSC", "C9999")],
    )

    result = NetlistValidator(Schematic.load(schematic), PCB.load(str(pcb))).validate()

    assert [m for m in result.property_mismatches if "LCSC" in str(m)]
