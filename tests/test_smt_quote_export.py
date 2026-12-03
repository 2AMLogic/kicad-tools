"""Matched factory and customer-fit order files on a mixed-technology board."""

import csv
import json
import shutil
import subprocess

import pytest

from kicad_tools.cli import main


@pytest.fixture
def board(tmp_path):
    parts = [
        ("R1", "Combo", "smd", "C123", "F.Cu"),
        ("U1", "Module", "smd", "C456", "B.Cu"),
        ("J1", "Combo", "through_hole", "C123", "F.Cu"),
        ("J2", "Header", "through_hole", "C123", "B.Cu"),
        ("Q1", "Power", "through_hole", "", "F.Cu"),
        ("Q2", "Power", "through_hole dnp", "C789", "F.Cu"),
        ("W1", "Wire", "exclude_from_pos_files exclude_from_bom", "", "F.Cu"),
    ]
    footprints = []
    for ref, name, attr, code, layer in parts:
        pads = '(pad "1" thru_hole circle (at 0 0) (size 2 2) (drill 1) (layers "*.Cu" "*.Mask"))'
        if attr == "smd":
            pads = f'(pad "2" smd rect (at 0 0) (size 1 1) (layers "{layer}"))' + (
                pads if ref == "U1" else ""
            )
        footprints.append(f'''(footprint "{name}" (layer "{layer}") (at 10 20) (attr {attr})
            (property "Reference" "{ref}") (property "Value" "{name}")
            (property "LCSC" "{code}") {pads})''')
    pcb = tmp_path / "mixed.kicad_pcb"
    pcb.write_text(
        '(kicad_pcb (version 20240108) (generator "test") '
        '(layers (0 "F.Cu" signal) (31 "B.Cu" signal))' + "".join(footprints) + ")"
    )
    (tmp_path / "cpl_rotations.yaml").write_text(
        "by_lcsc: {C456: 90}\ncenters_by_footprint_mm: {Module: [2, 1]}\n"
    )
    return pcb


def rows(path):
    with path.open(newline="") as stream:
        return list(csv.DictReader(stream))


def refs(bom):
    return sorted(ref for row in rows(bom) for ref in row["Designator"].split(","))


def test_mixed_board_quote(board, tmp_path, capsys):
    out = tmp_path / "quote"
    assignments = tmp_path / "assigned.csv"
    assignments.write_text("Comment,Footprint,LCSC Part #\nPower,Power,C789\n")
    args = [
        "export",
        str(board),
        "--mfr",
        "jlcpcb-tier1",
        "--bom-source",
        "pcb",
        "--no-gerbers",
        "--no-project-zip",
        "--no-report",
        "--skip-preflight",
        "--no-auto-lcsc",
        "--boards",
        "7",
        "-o",
        str(out),
    ]
    assert main([*args, "--merge-lcsc-from", str(assignments)]) == 0
    bom = out / "bom_jlcpcb.csv"
    cpl = out / "cpl_jlcpcb.csv"
    loose = out / "customer_fit.csv"
    fitted = ["J1", "J2", "Q1", "R1", "U1"]
    assert refs(bom) == fitted
    full = {row["Designator"]: row for row in rows(cpl)}
    assert sorted(full) == fitted
    assert not loose.exists()
    module = full["U1"]
    assert (module["Mid X"], module["Mid Y"], module["Rotation"], module["Layer"]) == (
        "12.0000mm",
        "-19.0000mm",
        "90.0",
        "Bottom",
    )

    capsys.readouterr()
    assert main([*args, "--smt-only", "--dry-run", "--format", "json"]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert {bom.name, cpl.name, loose.name} <= set(preview["files"])
    assert not loose.exists()
    assert main([*args, "--smt-only"]) == 0
    assert refs(bom) == ["R1", "U1"]
    assert rows(cpl) == [full["R1"], full["U1"]]
    assert [
        (row["Designator"], row["LCSC Part #"], row["Quantity per board"]) for row in rows(loose)
    ] == [("J1,J2", "C123", "2"), ("Q1", "C789", "1")]
    assert loose.name in json.loads((out / "manifest.json").read_text())["files"]
    assert loose.name in (out / "README.txt").read_text()

    assert main(args) == 0
    assert not loose.exists()
    assert refs(bom) == fitted
    assert next(row for row in rows(bom) if row["Designator"] == "Q1")["LCSC Part #"] == "C789"


def test_orderable_part_excluded_from_positions_is_customer_fit(board, tmp_path):
    from kicad_tools.export.assembly import AssemblyConfig, AssemblyPackage

    original = board.read_text()
    marker = '(attr through_hole)\n            (property "Reference" "J2")'
    assert marker in original
    board.write_text(
        original.replace(
            marker, marker.replace("through_hole", "through_hole exclude_from_pos_files")
        )
    )
    config = AssemblyConfig(smt_only=True, bom_source="pcb", auto_lcsc=False, include_gerbers=False)
    result = AssemblyPackage(board, config=config).export(tmp_path / "out")
    assert result.success
    assert refs(result.customer_fit_path) == ["J1", "J2", "Q1"]
    assert refs(result.pnp_path) == ["R1", "U1"]


@pytest.mark.skipif(shutil.which("kicad-cli") is None, reason="kicad-cli not installed")
def test_native_smt_membership(board, tmp_path):
    native = tmp_path / "native.csv"
    subprocess.run(
        [
            "kicad-cli",
            "pcb",
            "export",
            "pos",
            "--format",
            "csv",
            "--smd-only",
            "--exclude-dnp",
            "-o",
            str(native),
            str(board),
        ],
        check=True,
        capture_output=True,
    )
    assert sorted(row["Ref"] for row in rows(native)) == ["R1", "U1"]
