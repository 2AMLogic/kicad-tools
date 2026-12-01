"""A recipient can discover the exact current-path declarations the exporter checked."""

import json
import zipfile
from dataclasses import replace

import pytest

from kicad_tools.cli import readiness_cmd
from kicad_tools.export.manufacturing import (
    ManufacturingConfig,
    ManufacturingPackage,
    ManufacturingResult,
)
from kicad_tools.pcb.reinforcement_sidecar import sidecar_path
from kicad_tools.router.current_paths import discover_current_paths_sidecar
from tests.test_project_archive_identity_10108 import generate, options_for, reseal, staged_design


@pytest.mark.parametrize("generic", [False, True])
def test_export_rediscovery_after_rename(tmp_path, generic):
    board = staged_design(tmp_path)
    design = board / "output"
    pcb = design / "board_v07.kicad_pcb"
    expected = b'{"paths": []}\n'
    selected = design / ("current_paths.json" if generic else "board_v07.current_paths.json")
    if not generic:
        (design / "current_paths.json").write_bytes(b"[]")
    selected.write_bytes(expected)
    (design / "other.current_paths.json").write_bytes(b"[]")
    dest = tmp_path / "bundle"
    dest.mkdir()
    result = ManufacturingResult(output_dir=dest)
    ManufacturingPackage(pcb, schematic_path=design / "board.kicad_sch")._generate_project_zip(
        dest, result
    )
    assert result.project_zip_path is not None, result.errors
    recipient = tmp_path / "recipient"
    with zipfile.ZipFile(result.project_zip_path) as archive:
        assert [n for n in archive.namelist() if n.endswith("current_paths.json")] == [
            "board.current_paths.json"
        ]
        archive.extractall(recipient)
    assert discover_current_paths_sidecar(recipient / "board.kicad_pcb").read_bytes() == expected


def test_suppressing_current_paths_preserves_the_wire_record(tmp_path):
    design = staged_design(tmp_path) / "output"
    pcb = design / "board_v07.kicad_pcb"
    pcb.with_suffix(".current_paths.json").write_text('{"paths":[]}')
    wire = b'{"version":1,"wires":[]}\n'
    sidecar_path(pcb).write_bytes(wire)
    dest = tmp_path / "bundle"
    dest.mkdir()
    package = ManufacturingPackage(
        pcb,
        schematic_path=design / "board.kicad_sch",
        config=ManufacturingConfig(archive_current_paths=False),
    )
    result = ManufacturingResult(output_dir=dest)
    package._generate_project_zip(dest, result)
    assert result.project_zip_path is not None, result.errors
    with zipfile.ZipFile(result.project_zip_path) as archive:
        assert not any(name.endswith("current_paths.json") for name in archive.namelist())
        assert archive.read("board.kicad_pcb.reinforcement.json") == wire


def test_readiness_uses_the_current_path_input_selected_by_check(tmp_path):
    board = staged_design(tmp_path)
    design = board / "output"
    args = ("--sch", str(design / "board.kicad_sch"))
    generate(board, *args)
    options = options_for(board, *args)
    selected = board / "qualified.json"
    selected.write_text(json.dumps({"paths": []}) + "\n")
    explicit = replace(options, check_args=("--current-paths", str(selected)))
    readiness_cmd._normalize_project_archive(explicit)
    assert readiness_cmd._verify_project_provenance(explicit) == []
    with zipfile.ZipFile(explicit.output_dir / "kicad_project.zip") as archive:
        assert archive.read("board.current_paths.json") == selected.read_bytes()
    reseal(explicit, lambda contents: contents.update({"board.current_paths.json": b"[]"}))
    readiness_cmd._normalize_project_archive(explicit)
    assert any(
        "differs from the checked source" in p
        for p in readiness_cmd._verify_project_provenance(explicit)
    )
    suppressed = replace(options, check_args=("--no-current-paths",))
    assert any(
        "no checked source" in p for p in readiness_cmd._verify_project_provenance(suppressed)
    )


@pytest.mark.parametrize(
    "stray, selected",
    [
        ("other.current_paths.json", "board.current_paths.json"),
        ("current_paths.json", "board.current_paths.json"),
        ("other.current_paths.json", "current_paths.json"),
    ],
    ids=["other-board", "stray-bare", "bare-selected"],
)
def test_resealed_current_paths_declaration_for_another_board_is_rejected(
    tmp_path, stray, selected
):
    board = staged_design(tmp_path)
    design = board / "output"
    args = ("--sch", str(design / "board.kicad_sch"))
    generate(board, *args)
    options = options_for(board, *args)
    qualified = board / "qualified.json"
    qualified.write_text(json.dumps({"paths": []}) + "\n")
    explicit = replace(options, check_args=("--current-paths", str(qualified)))
    readiness_cmd._normalize_project_archive(explicit)
    assert readiness_cmd._verify_project_provenance(explicit) == []

    def plant_stray(members):
        members[selected] = members.pop("board.current_paths.json")
        members[stray] = b'{"paths":[]}'

    reseal(explicit, plant_stray)
    assert readiness_cmd._verify_project_provenance(explicit) == [
        f"{stray} inside kicad_project.zip has no checked source"
    ]
