"""KiCad 6 ``Sheet file`` / ``Sheet name`` spelling is read by every walker (issue #7617)."""

from __future__ import annotations

import logging
import shutil
import zipfile
from pathlib import Path

import pytest

from kicad_tools.cli.sch_wire_common import _collect_schematic_files
from kicad_tools.core.sheet_properties import (
    SHEET_FILE_KEYS,
    SHEET_NAME_KEYS,
    subsheet_file_names,
)
from kicad_tools.export.manufacturing import _create_project_zip
from kicad_tools.operations.netlist import _get_sheet_entries, build_netlist_from_schematic
from kicad_tools.report.utils import walk_schematic_hierarchy
from kicad_tools.schema import Schematic
from kicad_tools.schema.bom import extract_bom
from kicad_tools.schema.hierarchy import build_hierarchy

FIXTURES = Path(__file__).parent / "fixtures" / "hierarchical"
# A KiCad-readable project: ``board.kicad_sch`` with one sub-sheet, ``power.kicad_sch``.
ARCHIVE_PROJECT = Path(__file__).parent / "fixtures" / "project_archive_10108"


def _copy_project(dest: Path, *, kicad6: bool) -> Path:
    dest.mkdir()
    for f in FIXTURES.glob("*.kicad_sch"):
        text = f.read_text(encoding="utf-8")
        if kicad6:
            text = text.replace('"Sheetfile"', '"Sheet file"').replace(
                '"Sheetname"', '"Sheet name"'
            )
        (dest / f.name).write_text(text, encoding="utf-8")
    return dest / "root.kicad_sch"


@pytest.fixture
def projects(tmp_path):
    new = _copy_project(tmp_path / "new", kicad6=False)
    old = _copy_project(tmp_path / "old", kicad6=True)
    assert "Sheetfile" not in old.read_text(encoding="utf-8")
    return new, old


def test_key_tuples_cover_both_spellings():
    assert SHEET_FILE_KEYS == ("Sheetfile", "Sheet file")
    assert SHEET_NAME_KEYS == ("Sheetname", "Sheet name")


def test_build_hierarchy_matches(projects):
    new, old = projects
    h_new, h_old = build_hierarchy(str(new)), build_hierarchy(str(old))
    names = lambda h: sorted((n.name, Path(n.path).name) for n in h.all_nodes())  # noqa: E731
    assert len(h_new.all_nodes()) > 1
    assert names(h_old) == names(h_new)


def test_schematic_sheets_match(projects):
    new, old = projects
    key = lambda p: [(s.name, s.filename) for s in Schematic.load(p).sheets]  # noqa: E731
    assert key(new)
    assert key(old) == key(new)


def test_collect_schematic_files_matches(projects):
    new, old = projects
    rel = lambda p: [f.name for f in _collect_schematic_files(p)]  # noqa: E731
    assert len(rel(new)) > 1
    assert rel(old) == rel(new)


def test_extract_bom_matches(projects):
    new, old = projects
    refs = lambda p: sorted(i.reference for i in extract_bom(str(p)).items)  # noqa: E731
    assert refs(old) == refs(new)


def test_netlist_walker_matches(projects):
    new, old = projects
    key = lambda p: [(e.filename, e.sheetname) for e in _get_sheet_entries(p)]  # noqa: E731
    assert key(new)
    assert key(old) == key(new)
    comps = lambda p: sorted(c.reference for c in build_netlist_from_schematic(p).components)  # noqa: E731
    assert comps(old) == comps(new)


def test_mixed_spellings_across_sheets(tmp_path):
    root = _copy_project(tmp_path / "mixed", kicad6=False)
    text = root.read_text(encoding="utf-8")
    # Convert only the first sheet to the KiCad 6 spelling.
    text = text.replace('"Sheetfile"', '"Sheet file"', 1).replace('"Sheetname"', '"Sheet name"', 1)
    root.write_text(text, encoding="utf-8")
    assert len(Schematic.load(root).sheets) == len(
        Schematic.load(FIXTURES / "root.kicad_sch").sheets
    )
    assert [f.name for f in _collect_schematic_files(root)] == [
        f.name for f in _collect_schematic_files(FIXTURES / "root.kicad_sch")
    ]


def test_sheet_without_file_property_is_reported(tmp_path, caplog):
    root = _copy_project(tmp_path / "nofile", kicad6=False)
    root.write_text(
        root.read_text(encoding="utf-8").replace('"Sheetfile"', '"Bogus"'), encoding="utf-8"
    )
    with caplog.at_level(logging.WARNING):
        h = build_hierarchy(str(root))
        entries = _get_sheet_entries(root)
    assert len(h.all_nodes()) == 1
    assert entries == []
    assert "no file property" in caplog.text


# ---------------------------------------------------------------------------
# The text scan behind ``kct export`` and ``kct readiness`` (issue #12162)
# ---------------------------------------------------------------------------


def _archive_project(tmp_path: Path, *replacements: tuple[str, str]) -> Path:
    """Copy the archive fixture, rewriting its root sheet; returns the design directory."""
    design = tmp_path / "design"
    shutil.copytree(ARCHIVE_PROJECT, design)
    root = design / "board.kicad_sch"
    text = root.read_text(encoding="utf-8")
    for old, new in replacements:
        assert old in text
        text = text.replace(old, new)
    root.write_text(text, encoding="utf-8")
    return design


def _zipped_files(design: Path, tmp_path: Path) -> list[str]:
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    archive = _create_project_zip(
        design / "board_v07.kicad_pcb", bundle, schematic_path=design / "board.kicad_sch"
    )
    with zipfile.ZipFile(archive) as zf:
        return sorted(zf.namelist())


def _zipped_sheets(design: Path, tmp_path: Path) -> list[str]:
    return [name for name in _zipped_files(design, tmp_path) if name.endswith(".kicad_sch")]


def test_subsheet_file_names_reads_both_spellings_and_never_a_sheet_name():
    text = (
        '(sheet (property "Sheetname" "a_v2.kicad_sch") (property "Sheetfile" "a.kicad_sch"))\n'
        '(sheet (property "Sheet name" "b_v2.kicad_sch")\n'
        '\t(property\t"Sheet file"  "sub/b.kicad_sch" (at 0 0 0)))\n'
        # A reference is not required to carry the suffix.
        '(sheet (property "Sheetfile" "c"))\n'
    )
    assert subsheet_file_names(text) == ["a.kicad_sch", "sub/b.kicad_sch", "c"]


def test_subsheet_file_names_reads_only_properties_directly_inside_a_sheet():
    text = (
        '(kicad_sch (lib_symbols (symbol "R" (property "Sheetfile" "lib.txt")))\n'
        ' (symbol (property "Sheet file" "notes.txt") (property "Sheetfile" "x.kicad_sch"))\n'
        # Quoted text neither opens a sheet nor closes one.
        ' (text "(sheet (property \\"Sheetfile\\"" (property "Sheetfile" "text.txt"))\n'
        ' (sheet (property "Sheetname" "a) b") (fill (color 0 0 0 0))\n'
        '  (property "Sheetfile" "a.kicad_sch")\n'
        '  (pin "P" input (property "Sheetfile" "nested.txt")))\n'
        ' (sheet_instances (property "Sheetfile" "instances.txt")))\n'
    )
    assert subsheet_file_names(text) == ["a.kicad_sch"]


def test_walk_schematic_hierarchy_matches(projects):
    new, old = projects
    walked_new, walked_old = walk_schematic_hierarchy(new), walk_schematic_hierarchy(old)
    names = lambda walked: [sheet.name for sheet in walked.sheets]  # noqa: E731
    assert names(walked_new) == [
        "nested.kicad_sch",
        "root.kicad_sch",
        "sub_a.kicad_sch",
        "sub_b.kicad_sch",
    ]
    assert names(walked_old) == names(walked_new)
    assert not walked_old.missing and not walked_old.outside


def test_walk_schematic_hierarchy_keeps_missing_outside_and_cycles(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    root = project / "root.kicad_sch"
    root.write_text(
        '(kicad_sch (sheet (property "Sheet file" "child.kicad_sch"))'
        ' (sheet (property "Sheet file" "gone.kicad_sch"))'
        ' (sheet (property "Sheet file" "../shared.kicad_sch")))\n'
    )
    # The child refers back to the root: the walk must terminate.
    (project / "child.kicad_sch").write_text(
        '(kicad_sch (sheet (property "Sheet file" "root.kicad_sch")))\n'
    )
    (tmp_path / "shared.kicad_sch").write_text("(kicad_sch)\n")

    walked = walk_schematic_hierarchy(root, lambda sheet: sheet.is_relative_to(project.resolve()))

    assert [sheet.name for sheet in walked.sheets] == ["child.kicad_sch", "root.kicad_sch"]
    assert [sheet.name for sheet in walked.missing] == ["gone.kicad_sch"]
    assert walked.outside == [(tmp_path / "shared.kicad_sch").resolve()]


@pytest.mark.parametrize("kicad6", [False, True], ids=["Sheetfile", "Sheet file"])
def test_project_zip_contains_the_sub_sheet(tmp_path, kicad6):
    replacements = [('"Sheetfile"', '"Sheet file"'), ('"Sheetname"', '"Sheet name"')]
    design = _archive_project(tmp_path, *(replacements if kicad6 else []))
    assert ('"Sheet file"' in (design / "board.kicad_sch").read_text()) is kicad6
    assert _zipped_sheets(design, tmp_path) == ["board.kicad_sch", "power.kicad_sch"]


def test_sheet_named_like_a_schematic_file_exports_without_a_missing_sheet(tmp_path):
    # The display name ends in ``.kicad_sch`` but no such file is referenced:
    # only ``power.kicad_sch`` is.  An explicit root refuses an incomplete
    # hierarchy, so following the name raised ``ProjectIdentityError`` here.
    design = _archive_project(tmp_path, ('"Sheetname" "Power"', '"Sheetname" "power_v2.kicad_sch"'))
    assert not (design / "power_v2.kicad_sch").exists()
    walked = walk_schematic_hierarchy(design / "board.kicad_sch")
    assert walked.missing == []
    assert _zipped_sheets(design, tmp_path) == ["board.kicad_sch", "power.kicad_sch"]


@pytest.mark.parametrize("file_key", SHEET_FILE_KEYS)
@pytest.mark.parametrize("exists", [False, True], ids=["absent", "present"])
def test_symbol_field_named_like_a_sheet_file_is_not_bundled(tmp_path, file_key, exists):
    # A symbol may carry any field name; its value is BOM metadata, not a sheet.
    (tmp_path / "plain").mkdir()
    (tmp_path / "field").mkdir()
    expected = _zipped_files(_archive_project(tmp_path / "plain"), tmp_path / "plain")
    assert "power.kicad_sch" in expected

    design = _archive_project(tmp_path / "field")
    power = design / "power.kicad_sch"
    text = power.read_text(encoding="utf-8")
    anchor = '(property "Reference" "R1"'
    assert anchor in text
    field = f'(property "{file_key}" "notes.txt" (at 0 0 0))'
    power.write_text(text.replace(anchor, f"{field} {anchor}", 1), encoding="utf-8")
    if exists:
        (design / "notes.txt").write_text("private\n")

    assert walk_schematic_hierarchy(design / "board.kicad_sch").missing == []
    assert _zipped_files(design, tmp_path / "field") == expected


def test_sheet_reference_without_the_suffix_is_bundled(tmp_path):
    design = _archive_project(tmp_path, ('"Sheetfile" "power.kicad_sch"', '"Sheetfile" "power"'))
    (design / "power.kicad_sch").rename(design / "power")
    assert "power" in _zipped_files(design, tmp_path)
