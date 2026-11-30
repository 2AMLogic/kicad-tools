"""The editable project's wire inventory follows the PCB that readiness checked."""

import argparse
import hashlib
import shutil
from dataclasses import replace
from pathlib import Path

import pytest

from kicad_tools.cli import readiness_cmd
from kicad_tools.export.project_identity import ProjectIdentityError
from kicad_tools.pcb.reinforcement_sidecar import sidecar_path
from tests.test_kct_readiness_cmd import FakeEngines
from tests.test_project_archive_identity_10108 import (
    ROOT,
    archive_members,
    generate,
    move_sheets,
    options_for,
    reseal,
    staged_design,
)

WIRE_RECORD = b'{"version":1,"wires":[]}\n'
OTHER_BYTES = b'{"version": 1, "wires": []}\n'


@pytest.fixture(scope="module")
def generated_board(tmp_path_factory):
    board = staged_design(tmp_path_factory.mktemp("reinforced-board"))
    design = board / "output"
    sheets = move_sheets(design)
    args = ("--sch", str(sheets / ROOT))
    options = options_for(board, *args)
    wire = sidecar_path(options.pcb)
    wire.write_bytes(WIRE_RECORD)
    sidecar_path(design / "other.kicad_pcb").write_bytes(OTHER_BYTES)
    generate(board, *args)
    return board


@pytest.fixture
def project(tmp_path, generated_board):
    board = tmp_path / "board"
    shutil.copytree(generated_board, board)
    options = options_for(board, "--sch", str(board / "output" / "sheets" / ROOT))
    return options, sidecar_path(options.pcb)


def test_selected_wire_record_follows_the_renamed_board(project):
    options, _ = project
    members = archive_members(options.output_dir)
    board_member = next(name for name in members if name.endswith(".kicad_pcb"))
    assert board_member.endswith("board.kicad_pcb")
    assert {
        name: data for name, data in members.items() if name.endswith(".reinforcement.json")
    } == {board_member + ".reinforcement.json": WIRE_RECORD}
    assert readiness_cmd._verify_project_provenance(options) == []


@pytest.mark.parametrize("problem", ["different", "missing", "unexpected", "other-board"])
def test_resealed_wire_record_is_checked_against_the_board(project, problem):
    options, wire = project
    member = "board.kicad_pcb.reinforcement.json"
    if problem == "different":
        reseal(options, lambda members: members.update({member: OTHER_BYTES}))
        expected = "differs from the checked source"
    elif problem == "missing":
        reseal(options, lambda members: members.pop(member, None))
        expected = "No reinforcement record"
    elif problem == "unexpected":
        wire.unlink()
        reseal(options, lambda members: members.update({member: WIRE_RECORD}))
        expected = "has no checked source"
    else:
        unrelated = "other.kicad_pcb.reinforcement.json"
        reseal(options, lambda members: members.update({unrelated: OTHER_BYTES}))
        expected = f"{unrelated} inside kicad_project.zip has no checked source"
    assert any(expected in error for error in readiness_cmd._verify_project_provenance(options))


def test_verifying_the_resealed_package_reports_a_stale_wire_record(project):
    options, _ = project
    member = "board.kicad_pcb.reinforcement.json"
    reseal(options, lambda members: members.update({member: OTHER_BYTES}))
    archive = options.output_dir / "kicad_project.zip"
    before = archive.read_bytes()
    result = readiness_cmd.run_readiness(
        replace(options, operation="verify"), FakeEngines(options.board_dir).bundle()
    )
    assert result.exit_code == 1
    assert any(member in blocker and "differs" in blocker for blocker in result.report["blockers"])
    assert archive.read_bytes() == before


def test_normalization_preserves_the_imported_bytes_and_rejects_collisions(project):
    options, wire = project
    delivered = "board.kicad_pcb.reinforcement.json"

    def use_checked_name(members):
        members.pop(delivered, None)
        members[wire.name] = OTHER_BYTES

    reseal(options, use_checked_name)
    readiness_cmd._normalize_project_archive(options)
    members = archive_members(options.output_dir)
    assert wire.name not in members
    assert members[delivered] == OTHER_BYTES
    assert any(
        "differs from the checked source" in p
        for p in readiness_cmd._verify_project_provenance(options)
    )

    reseal(options, lambda records: records.update({wire.name: WIRE_RECORD}))
    with pytest.raises(ProjectIdentityError, match="reinforcement"):
        readiness_cmd._normalize_project_archive(options)


@pytest.mark.parametrize("selection", ["board", "project", "suppressed"])
def test_generation_packages_the_current_paths_checked_in_the_candidate(tmp_path, selection):
    board = staged_design(tmp_path)
    options = options_for(
        board, "--sch", str(board / "output" / ROOT), "--project-root", str(tmp_path)
    )
    options.pcb.with_suffix(".current_paths.json").write_bytes(b'{"paths": []}\n')
    wire = sidecar_path(options.pcb)
    wire.write_bytes(WIRE_RECORD)
    selected = (tmp_path if selection == "project" else board) / "qualified.json"
    selected.write_bytes(b'{"paths":[]}\n')
    args = {
        "board": ("--current-paths", str(selected)),
        "project": (f"--current-paths={selected}",),
        "suppressed": ("--no-current-paths",),
    }[selection]
    checked = []

    class CurrentPathEngines(FakeEngines):
        def kct_check(self, pcb, mfr, report_path, extra):
            parser = argparse.ArgumentParser(add_help=False)
            parser.add_argument("--current-paths", type=Path)
            parser.add_argument("--no-current-paths", action="store_true")
            parsed, _ = parser.parse_known_args(extra)
            if selection == "suppressed":
                assert parsed.no_current_paths and parsed.current_paths is None
                checked.append(None)
            else:
                assert parsed.current_paths is not None and parsed.current_paths != selected
                checked.append(parsed.current_paths.read_bytes())
            return super().kct_check(pcb, mfr, report_path, extra)

    options = replace(options, operation="generate", check_args=args)
    result = readiness_cmd.run_readiness(options, CurrentPathEngines(board).bundle())
    assert result.exit_code == 0, result.report["blockers"]
    members = archive_members(options.output_dir)
    assert checked
    assert set(checked) == {members.get("board.current_paths.json")}
    assert members["board.kicad_pcb.reinforcement.json"] == WIRE_RECORD
    assert (
        result.report["inputs"][wire.relative_to(board).as_posix()]
        == hashlib.sha256(WIRE_RECORD).hexdigest()
    )
    if selection == "suppressed":
        assert "board.current_paths.json" not in members
    else:
        assert members["board.current_paths.json"] == selected.read_bytes()
        receipt = result.report["external_inputs" if selection == "project" else "inputs"]
        assert receipt[selected.name] == hashlib.sha256(selected.read_bytes()).hexdigest()
