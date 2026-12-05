"""Reference boards carry their symbols' purchasing fields onto the PCB (issue #11598).

Issue #11596 made ``kct create-pcb`` copy ``LCSC``/``MPN``/``Manufacturer``
from each symbol onto its footprint, and ``kct validate --sync`` report a
footprint whose field is missing from its symbol. Boards 03, 07 and 09 are
built by their own generators, which never went through that path: their
schematics carried the fields, their footprints did not, and a BOM or CPL
built from the PCB alone had nothing to order from.

Board 07's physical source is a hash-bound fixture. Like the pad pin types
(issue #6025) and the library IDs (issue #7213), the fields are carried onto
each *copy* by editing its text only, which is what
``annotate_pcb_file_purchasing_fields`` does.
"""

from __future__ import annotations

import difflib
import importlib.util
import json
import shutil
import sys
from pathlib import Path

import pytest

from kicad_tools.operations.purchasing import annotate_pcb_file_purchasing_fields
from kicad_tools.schema.bom import extract_bom, extract_bom_from_pcb, purchasing_fields
from kicad_tools.schema.pcb import PCB
from kicad_tools.validate.netlist import NetlistValidator

REPO_ROOT = Path(__file__).resolve().parents[1]
BOARDS = REPO_ROOT / "boards"
PROJECT = Path(__file__).parent / "fixtures" / "removed_pad_scan_project"


def load(relative: str):
    """Import a board script by path, the way the board's own tests do."""
    path = REPO_ROOT / relative
    spec = importlib.util.spec_from_file_location("board_script_" + path.stem, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def symbol_purchasing(schematic: Path) -> dict[str, dict[str, str]]:
    """``{reference: fields}`` for every placed symbol, as ``validate --sync`` reads them."""
    return {
        item.reference: purchasing_fields(
            {"Manufacturer": item.manufacturer, "MPN": item.mpn, "LCSC": item.lcsc}
        )
        for item in extract_bom(schematic, hierarchical=True).items
        if not item.is_power_symbol
    }


def hidden_properties(pcb: PCB, reference: str) -> dict[str, str]:
    footprint = pcb.get_footprint(reference)
    return {
        node.get_string(0): node.get_string(1)
        for node in footprint._sexp_node.find_children("property")
        if node.find_child("hide") is not None
    }


def assert_footprints_carry_symbol_fields(schematic: Path, pcb_path: Path, what: str) -> None:
    """Every symbol field is on its footprint, hidden, and ``validate --sync`` is quiet."""
    pcb = PCB.load(pcb_path)
    for reference, expected in symbol_purchasing(schematic).items():
        for name, value in expected.items():
            assert pcb.get_footprint(reference).properties.get(name) == value, (
                f"{what}: {reference} {name}"
            )
            assert hidden_properties(pcb, reference).get(name) == value, (
                f"{what}: {reference} {name} is not hidden"
            )
    mismatches = NetlistValidator(schematic, pcb_path).validate().property_mismatches
    assert mismatches == [], f"{what}: {mismatches}"


def assert_pcb_bom_lists_symbol_lcsc(schematic: Path, pcb_path: Path, what: str) -> None:
    """``--bom-source pcb`` lists an LCSC part for every row whose symbol has one."""
    rows = {item.reference: item for item in extract_bom_from_pcb(pcb_path).items}
    with_lcsc = {
        ref: fields["LCSC"]
        for ref, fields in symbol_purchasing(schematic).items()
        if fields.get("LCSC")
    }
    assert with_lcsc, what
    for reference, lcsc in with_lcsc.items():
        assert rows[reference].lcsc == lcsc, f"{what}: {reference}"


def require_kicad_libraries() -> None:
    from kicad_tools.footprints.library_path import detect_kicad_library_path
    from kicad_tools.schematic.registry import _default_symbol_paths

    if not _default_symbol_paths() or detect_kicad_library_path() is None:
        pytest.skip("KiCad symbol/footprint libraries not installed")


# --------------------------------------------------------------------------- board 09
def test_board09_generator_carries_symbol_purchasing_fields(tmp_path) -> None:
    """``generate_design.py`` places footprints through ``PCB.add_footprint``."""
    require_kicad_libraries()
    load("boards/09-usbc-pd-power/generate_design.py").generate(tmp_path)

    schematic = tmp_path / "usbc_pd_power.kicad_sch"
    pcb = tmp_path / "usbc_pd_power.kicad_pcb"
    assert sum(bool(fields.get("LCSC")) for fields in symbol_purchasing(schematic).values()) == 21
    assert_footprints_carry_symbol_fields(schematic, pcb, "board 09")
    assert_pcb_bom_lists_symbol_lcsc(schematic, pcb, "board 09")


# --------------------------------------------------------------------------- text-preserving carry
PADS = """\t\t(pad "1" smd rect (at -1 0) (size 1 1) (layers "F.Cu" "F.Paste" "F.Mask") (net 1 "GND") (uuid "44444444-4444-4444-8444-444444444444"))
\t\t(pad "2" smd rect (at 1 0) (size 1 1) (layers "F.Cu" "F.Paste" "F.Mask") (net 1 "GND") (uuid "55555555-5555-4555-8555-555555555555"))
"""
#: A generator's board: one node per line for the placement, single-line fields.
COMPACT_BOARD = f"""(kicad_pcb
\t(version 20231120)
\t(generator "kicadtools_test")
\t(net 0 "")
\t(net 1 "GND")
\t(footprint "scanlib:ProjFP" (layer "F.Cu")
\t\t(uuid "11111111-1111-4111-8111-111111111111")
\t\t(at 100 50)
\t\t(property "Reference" "R1" (at 0 -1.43 0) (layer "F.SilkS") (uuid "22222222-2222-4222-8222-222222222222") (effects (font (size 1 1))))
\t\t(property "Value" "ProjFP" (at 0 1.43 0) (layer "F.Fab") (uuid "33333333-3333-4333-8333-333333333333") (effects (font (size 1 1))))
\t\t(attr smd)
{PADS}\t)
)
"""
#: The same board as KiCad saves it: every child of a field on its own line.
KICAD_BOARD = """(kicad_pcb
\t(version 20231120)
\t(generator "kicadtools_test")
\t(net 0 "")
\t(net 1 "GND")
\t(footprint "scanlib:ProjFP"
\t\t(layer "F.Cu")
\t\t(uuid "11111111-1111-4111-8111-111111111111")
\t\t(at 100 50)
\t\t(property "Reference" "R1"
\t\t\t(at 0 -1.43 0)
\t\t\t(layer "F.SilkS")
\t\t\t(uuid "22222222-2222-4222-8222-222222222222")
\t\t\t(effects
\t\t\t\t(font
\t\t\t\t\t(size 1 1)
\t\t\t\t\t(thickness 0.15)
\t\t\t\t)
\t\t\t)
\t\t)
\t\t(property "Value" "ProjFP"
\t\t\t(at 0 1.43 0)
\t\t\t(layer "F.Fab")
\t\t\t(uuid "33333333-3333-4333-8333-333333333333")
\t\t\t(effects
\t\t\t\t(font
\t\t\t\t\t(size 1 1)
\t\t\t\t\t(thickness 0.15)
\t\t\t\t)
\t\t\t)
\t\t)
\t\t(attr smd)
\t\t(pad "1" smd rect
\t\t\t(at -1 0)
\t\t\t(size 1 1)
\t\t\t(layers "F.Cu" "F.Paste" "F.Mask")
\t\t\t(net 1 "GND")
\t\t\t(uuid "44444444-4444-4444-8444-444444444444")
\t\t)
\t\t(pad "2" smd rect
\t\t\t(at 1 0)
\t\t\t(size 1 1)
\t\t\t(layers "F.Cu" "F.Paste" "F.Mask")
\t\t\t(net 1 "GND")
\t\t\t(uuid "55555555-5555-4555-8555-555555555555")
\t\t)
\t)
)
"""
#: Board 07's authored fixture opens each footprint across two lines.
AUTHORED_BOARD = KICAD_BOARD.replace(
    '\t(footprint "scanlib:ProjFP"\n\t\t(layer "F.Cu")',
    '\t(footprint\n\t\t"scanlib:ProjFP"\n\t\t(layer "F.Cu")',
)


def write_project(tmp_path: Path, board: str, symbol_fields: dict[str, str]) -> tuple[Path, Path]:
    """The one-resistor fixture project, with ``board`` as its PCB and ``symbol_fields`` on R1."""
    root = shutil.copytree(PROJECT, tmp_path / "board")
    schematic, pcb = root / "removed_pad_scan.kicad_sch", root / "removed_pad_scan.kicad_pcb"
    hidden = "".join(
        f'(property "{name}" "{value}" (at 0 0 0) (layer "F.Fab") (hide yes) (effects (font (size 1 1))))\n\t\t'
        for name, value in symbol_fields.items()
    )
    schematic.write_text(
        schematic.read_text().replace(
            '(property "Reference" "R1"', f'{hidden}(property "Reference" "R1"', 1
        )
    )
    pcb.write_text(board)
    return schematic, pcb


def assert_only_inserted(before: str, after: str) -> None:
    """``after`` is ``before`` plus inserted text: not one existing byte moved."""
    changed = [
        op
        for op in difflib.SequenceMatcher(None, before, after, autojunk=False).get_opcodes()
        if op[0] != "equal"
    ]
    assert changed and all(op[0] == "insert" for op in changed), changed


@pytest.mark.parametrize("board", [COMPACT_BOARD, KICAD_BOARD, AUTHORED_BOARD])
def test_annotate_file_writes_hidden_fields_and_keeps_every_other_byte(tmp_path, board) -> None:
    schematic, pcb = write_project(tmp_path, board, {"LCSC": "C25804", "MPN": "RC0603FR-0710KL"})

    result = annotate_pcb_file_purchasing_fields(pcb, schematic)

    assert (result.written, result.replaced, result.unchanged) == (["R1.MPN", "R1.LCSC"], [], 0)
    assert_only_inserted(board, pcb.read_text())
    assert_footprints_carry_symbol_fields(schematic, pcb, "fixture")
    assert_pcb_bom_lists_symbol_lcsc(schematic, pcb, "fixture")


@pytest.mark.parametrize(
    ("board", "written"),
    [
        (
            COMPACT_BOARD,
            '(property "LCSC" "C25804" (at 0 0 0) (layer "F.Fab") (hide yes) (uuid "',
        ),
        (
            KICAD_BOARD,
            '\t\t(property "LCSC" "C25804"\n\t\t\t(at 0 0 0)\n\t\t\t(layer "F.Fab")\n\t\t\t(hide yes)\n',
        ),
    ],
    ids=["compact", "kicad"],
)
def test_annotate_file_lays_the_property_out_like_its_neighbours(tmp_path, board, written) -> None:
    schematic, pcb = write_project(tmp_path, board, {"LCSC": "C25804"})

    annotate_pcb_file_purchasing_fields(pcb, schematic)

    assert written in pcb.read_text()


def test_annotate_file_is_idempotent_and_dry_run_writes_nothing(tmp_path) -> None:
    schematic, pcb = write_project(tmp_path, KICAD_BOARD, {"LCSC": "C25804"})

    first = annotate_pcb_file_purchasing_fields(pcb, schematic)
    once = pcb.read_bytes()
    dry = annotate_pcb_file_purchasing_fields(pcb, schematic, dry_run=True)
    again = annotate_pcb_file_purchasing_fields(pcb, schematic)

    assert (first.written, first.unchanged) == (["R1.LCSC"], 0)
    assert (dry.written, dry.unchanged) == ([], 1)
    assert (again.written, again.unchanged) == ([], 1)
    assert pcb.read_bytes() == once


def test_dry_run_leaves_a_board_that_needs_the_fields_untouched(tmp_path) -> None:
    schematic, pcb = write_project(tmp_path, KICAD_BOARD, {"LCSC": "C25804"})

    result = annotate_pcb_file_purchasing_fields(pcb, schematic, dry_run=True)

    assert result.written == ["R1.LCSC"]
    assert pcb.read_text() == KICAD_BOARD


def test_annotate_file_rewrites_a_stale_alias_in_place(tmp_path) -> None:
    """A library default such as ``JLCPCB`` must not survive as a second opinion."""
    stale = KICAD_BOARD.replace(
        "\t\t(attr smd)",
        '\t\t(property "JLCPCB" "C00000" (at 0 0 0) (layer "F.Fab") (hide yes) (uuid "66666666-6666-4666-8666-666666666666") (effects (font (size 1 1))))\n\t\t(attr smd)',
    )
    schematic, pcb = write_project(tmp_path, stale, {"LCSC": "C25804"})

    result = annotate_pcb_file_purchasing_fields(pcb, schematic)

    assert (result.replaced, result.written) == (["R1.JLCPCB"], ["R1.LCSC"])
    text = pcb.read_text()
    assert (
        '(property "JLCPCB" "C25804" (at 0 0 0) (layer "F.Fab") (hide yes) (uuid "66666666-6666-4666-8666-666666666666")'
        in text
    )
    # The alias kept its place, UUID and display settings; only its value moved.
    assert_only_inserted(stale, text.replace('"JLCPCB" "C25804"', '"JLCPCB" "C00000"'))
    assert_footprints_carry_symbol_fields(schematic, pcb, "stale alias")


@pytest.mark.parametrize("empty", ["", "~"])
@pytest.mark.parametrize("name", ["LCSC", "JLCPCB"])
def test_annotate_file_fills_an_empty_or_placeholder_property_in_place(
    tmp_path, name, empty
) -> None:
    """An existing ``""`` / ``"~"`` property is replaced, never skipped as "carried"."""
    seeded = KICAD_BOARD.replace(
        "\t\t(attr smd)",
        f'\t\t(property "{name}" "{empty}" (at 0 0 0) (layer "F.Fab") (hide yes) (uuid "77777777-7777-4777-8777-777777777777") (effects (font (size 1 1))))\n\t\t(attr smd)',
    )
    schematic, pcb = write_project(tmp_path, seeded, {"LCSC": "C25804"})

    result = annotate_pcb_file_purchasing_fields(pcb, schematic)

    assert f"R1.{name}" in result.replaced
    assert f'(property "{name}" "C25804" (at 0 0 0)' in pcb.read_text()
    assert_footprints_carry_symbol_fields(schematic, pcb, f"empty {name}")
    assert_pcb_bom_lists_symbol_lcsc(schematic, pcb, f"empty {name}")


@pytest.mark.parametrize("symbol_fields", [{}, {"MPN": "   ", "LCSC": "~"}])
def test_annotate_file_leaves_a_footprint_without_fields_alone(tmp_path, symbol_fields) -> None:
    """A footprint is never asked for a field its symbol does not carry."""
    schematic, pcb = write_project(tmp_path, KICAD_BOARD, symbol_fields)

    result = annotate_pcb_file_purchasing_fields(pcb, schematic)

    assert (result.written, result.replaced, result.unchanged) == ([], [], 1)
    assert pcb.read_text() == KICAD_BOARD


def test_annotate_file_skips_a_board_only_footprint(tmp_path) -> None:
    """A board-only footprint has no symbol link to copy a field from."""
    board_only = KICAD_BOARD.replace("\t\t(attr smd)", "\t\t(attr smd board_only)")
    schematic, pcb = write_project(tmp_path, board_only, {"LCSC": "C25804"})

    result = annotate_pcb_file_purchasing_fields(pcb, schematic)

    assert (result.written, result.unchanged) == ([], 0)
    assert pcb.read_text() == board_only


def test_annotate_file_mints_the_property_uuid_set_footprint_property_would(tmp_path) -> None:
    """The file editor and ``PCB.set_footprint_property`` agree on a new property's UUID."""
    schematic, pcb = write_project(tmp_path, KICAD_BOARD, {"LCSC": "C25804"})
    board = PCB.load(pcb)
    expected = board.mint_uuid("property", board.get_footprint("R1").uuid, "LCSC")

    annotate_pcb_file_purchasing_fields(pcb, schematic)

    node = next(
        n
        for n in PCB.load(pcb).get_footprint("R1")._sexp_node.find_children("property")
        if n.get_string(0) == "LCSC"
    )
    assert node.find_child("uuid").get_string(0) == expected


def test_validate_sync_json_of_a_carried_board_has_no_property_mismatch(tmp_path, capsys) -> None:
    from kicad_tools.cli.validate_sync_cmd import main as validate_sync_main

    schematic, pcb = write_project(tmp_path, KICAD_BOARD, {"LCSC": "C25804"})
    assert validate_sync_main([str(schematic), str(pcb), "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["summary"]["property_mismatches"] == 1

    annotate_pcb_file_purchasing_fields(pcb, schematic)

    assert validate_sync_main([str(schematic), str(pcb), "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["summary"]["property_mismatches"] == 0


# --------------------------------------------------------------------------- committed fleet
def committed_boards() -> list[tuple[Path, Path]]:
    """``(schematic, PCB)`` for every committed board PCB, evidence copies included."""
    pairs = []
    for pcb in sorted(BOARDS.glob("[0-9][0-9]-*/**/*.kicad_pcb")):
        if "manufacturing" in pcb.relative_to(BOARDS).parts:
            continue
        directory = pcb.parent
        while directory != BOARDS:
            schematics = sorted(directory.glob("*.kicad_sch"))
            if len(schematics) == 1:
                pairs.append((schematics[0], pcb))
                break
            directory = directory.parent
    return pairs


COMMITTED = [
    pytest.param(schematic, pcb, id=pcb.relative_to(BOARDS).as_posix())
    for schematic, pcb in committed_boards()
]


def test_the_fleet_survey_covers_every_reference_board() -> None:
    assert {schematic.relative_to(BOARDS).parts[0] for schematic, _ in committed_boards()} >= {
        "00-simple-led",
        "03-usb-joystick",
        "07-matchgroup-test",
        "09-usbc-pd-power",
    }


@pytest.mark.parametrize(("schematic", "pcb"), COMMITTED)
def test_committed_board_carries_its_symbols_purchasing_fields(schematic: Path, pcb: Path) -> None:
    """``kct validate --sync`` finds no footprint missing or contradicting a symbol field."""
    assert_footprints_carry_symbol_fields(schematic, pcb, pcb.relative_to(BOARDS).as_posix())


@pytest.mark.parametrize(
    "pcb",
    [
        "matchgroup_test.kicad_pcb",
        "matchgroup_test_routed.kicad_pcb",
        "readiness/checked.kicad_pcb",
    ],
)
def test_committed_board07_copy_is_the_text_carry_fixed_point(pcb: str) -> None:
    """Board 07 is published from hash-bound fixtures, so its copies are edited in place."""
    output = BOARDS / "07-matchgroup-test" / "output"
    before = (output / pcb).read_bytes()

    result = annotate_pcb_file_purchasing_fields(output / pcb, output / "matchgroup_test.kicad_sch")

    assert (result.written, result.replaced, result.unchanged) == ([], [], 43)
    assert (output / pcb).read_bytes() == before


@pytest.mark.parametrize(
    ("board", "schematic", "pcb", "rows"),
    [
        ("03-usb-joystick", "usb_joystick", "usb_joystick_routed", 38),
        ("07-matchgroup-test", "matchgroup_test", "matchgroup_test_routed", 43),
        ("09-usbc-pd-power", "usbc_pd_power", "usbc_pd_power", 21),
    ],
)
def test_pcb_sourced_bom_lists_every_symbol_lcsc_part(
    board: str, schematic: str, pcb: str, rows: int
) -> None:
    """``kct export <board>.kicad_pcb --bom-source pcb`` has an LCSC part for each such row."""
    output = BOARDS / board / "output"
    symbol_fields = symbol_purchasing(output / f"{schematic}.kicad_sch")
    assert sum(bool(fields.get("LCSC")) for fields in symbol_fields.values()) == rows
    assert_pcb_bom_lists_symbol_lcsc(
        output / f"{schematic}.kicad_sch", output / f"{pcb}.kicad_pcb", board
    )
