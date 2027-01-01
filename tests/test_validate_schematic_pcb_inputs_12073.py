"""One schematic/PCB input contract for three ``kct validate`` modes (issue #12073).

``--consistency``, ``--lvs`` and ``--placement`` each take a project file,
``--schematic`` and ``--pcb`` and turn them into the pair they compare.  That
declaration and resolution used to be written out three times; it now lives in
``kicad_tools.cli._schematic_pcb_inputs``.  Every case here runs against each
mode's own ``main(argv)``, so the three cannot drift apart again and the order
of operations the copies shared stays fixed:

1. a named project is loaded first, and a load failure wins even over an
   override that would have made the project's own file irrelevant;
2. ``--schematic``/``--pcb`` then replace what the project found;
3. whatever is still missing is reported, schematic before PCB.

The fixture is board 01 (``boards/01-voltage-divider``), which all three
checks pass, so an exit code of 1 below comes from input handling alone.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

from kicad_tools.cli import (
    validate_consistency_cmd,
    validate_lvs_cmd,
    validate_placement_cmd,
)

BOARD01 = Path(__file__).resolve().parents[1] / "boards" / "01-voltage-divider" / "output"
SCH = BOARD01 / "voltage_divider.kicad_sch"
PCB = BOARD01 / "voltage_divider.kicad_pcb"

#: mode -> (command module, name of the validator class it constructs)
MODES: dict[str, tuple[ModuleType, str]] = {
    "consistency": (validate_consistency_cmd, "SchematicPCBChecker"),
    "lvs": (validate_lvs_cmd, "SchematicPCBChecker"),
    "placement": (validate_placement_cmd, "BOMPlacementVerifier"),
}

NO_INPUTS = "Error: Must provide either project file or both --schematic and --pcb"
NO_SCHEMATIC = "Error: Could not find schematic file in project"
NO_PCB = "Error: Could not find PCB file in project"


class Mode:
    """One mode's ``main`` plus a record of the pairs its validator was given."""

    def __init__(self, name: str, monkeypatch: pytest.MonkeyPatch) -> None:
        module, validator = MODES[name]
        real = getattr(module, validator)
        self.pairs: list[tuple[Path, Path]] = []

        def recording(schematic: Path, pcb: Path) -> object:
            self.pairs.append((schematic, pcb))
            return real(schematic, pcb)

        monkeypatch.setattr(module, validator, recording)
        self.main = module.main


@pytest.fixture(params=sorted(MODES))
def mode(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Mode:
    return Mode(request.param, monkeypatch)


def _project(directory: Path, *, schematic: bool = True, pcbs: tuple[str, ...] = ()) -> Path:
    """Write ``proj.kicad_pro`` in *directory* with the named board 01 copies."""
    assert SCH.exists() and PCB.exists(), "board 01 artifacts are committed with the repo"
    directory.mkdir(parents=True, exist_ok=True)
    project = directory / "proj.kicad_pro"
    project.write_text("{}")
    if schematic:
        shutil.copy(SCH, directory / "proj.kicad_sch")
    for name in pcbs:
        shutil.copy(PCB, directory / name)
    return project


def _errors(capsys: pytest.CaptureFixture[str]) -> list[str]:
    """The diagnostics on stderr, without any log lines a handler put there."""
    return [line for line in capsys.readouterr().err.splitlines() if line.startswith("Error")]


def test_ambiguous_project_fails_before_a_valid_pcb_override_applies(
    mode: Mode, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Two sibling boards and no canonical one: the load error is the answer.

    ``--pcb`` names a board that would pass, so applying the override before
    loading the project would exit 0.
    """
    project = _project(tmp_path, pcbs=("a.kicad_pcb", "b.kicad_pcb"))

    assert mode.main([str(project), "--pcb", str(tmp_path / "a.kicad_pcb")]) == 1

    (error,) = _errors(capsys)
    assert error.startswith("Error loading project: ")
    assert "a.kicad_pcb, b.kicad_pcb" in error
    assert mode.pairs == []


def test_project_with_neither_file_reports_schematic_then_pcb(
    mode: Mode, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    project = _project(tmp_path, schematic=False)

    assert mode.main([str(project)]) == 1

    assert _errors(capsys) == [NO_SCHEMATIC, NO_PCB]
    assert mode.pairs == []


@pytest.mark.parametrize("overridden", ["schematic", "pcb"])
def test_single_file_override_keeps_the_projects_other_file(
    overridden: str, mode: Mode, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    project = _project(tmp_path / "project", pcbs=("proj.kicad_pcb",))
    found = {
        "schematic": project.with_suffix(".kicad_sch"),
        "pcb": project.with_suffix(".kicad_pcb"),
    }
    other = tmp_path / "elsewhere" / f"other.kicad_{'sch' if overridden == 'schematic' else 'pcb'}"
    other.parent.mkdir()
    shutil.copy(found[overridden], other)

    assert mode.main([str(project), f"--{overridden}", str(other)]) == 0

    expected = {**found, overridden: other}
    assert _errors(capsys) == []
    assert mode.pairs == [(expected["schematic"], expected["pcb"])]


@pytest.mark.parametrize(
    ("kept", "flag", "expected"),
    [("schematic", "--schematic", NO_PCB), ("pcb", "--pcb", NO_SCHEMATIC)],
)
def test_override_supplies_only_the_file_it_names(
    kept: str,
    flag: str,
    expected: str,
    mode: Mode,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A project with neither file plus one override still lacks the other."""
    project = _project(tmp_path, schematic=False)
    given = SCH if kept == "schematic" else PCB

    assert mode.main([str(project), flag, str(given)]) == 1

    assert _errors(capsys) == [expected]
    assert mode.pairs == []


@pytest.mark.parametrize(
    "argv",
    [[], ["--schematic", str(SCH)], ["--pcb", str(PCB)]],
    ids=["nothing", "schematic_only", "pcb_only"],
)
def test_without_a_project_both_files_are_required(
    argv: list[str], mode: Mode, capsys: pytest.CaptureFixture[str]
) -> None:
    assert mode.main(argv) == 1

    assert _errors(capsys) == [NO_INPUTS]
    assert mode.pairs == []


def test_both_files_without_a_project_are_used_as_given(
    mode: Mode, capsys: pytest.CaptureFixture[str]
) -> None:
    assert mode.main(["-s", str(SCH), "-p", str(PCB)]) == 0

    assert _errors(capsys) == []
    assert mode.pairs == [(SCH, PCB)]


def test_missing_project_file_is_reported_before_any_override(
    mode: Mode, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    project = tmp_path / "absent.kicad_pro"

    assert mode.main([str(project), "--schematic", str(SCH), "--pcb", str(PCB)]) == 1

    assert _errors(capsys) == [f"Error: Project file not found: {project}"]
    assert mode.pairs == []


def test_named_files_that_do_not_exist_report_the_schematic_alone(
    mode: Mode, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Existence is checked schematic first and stops at the first miss."""
    schematic, pcb = tmp_path / "absent.kicad_sch", tmp_path / "absent.kicad_pcb"

    assert mode.main(["--schematic", str(schematic), "--pcb", str(pcb)]) == 1
    assert _errors(capsys) == [f"Error: Schematic not found: {schematic}"]

    assert mode.main(["--schematic", str(SCH), "--pcb", str(pcb)]) == 1
    assert _errors(capsys) == [f"Error: PCB not found: {pcb}"]
    assert mode.pairs == []


@pytest.mark.parametrize("name", ["lvs", "placement"])
def test_mode_still_runs_as_a_script(name: str) -> None:
    """``python validate_lvs_cmd.py`` has no parent package for a relative import.

    The shared helper is imported absolutely for that reason.  ``--consistency``
    is left out: its ``from ._gate import`` predates this and already stops it.
    """
    script = Path(MODES[name][0].__file__ or "")
    done = subprocess.run(
        [sys.executable, str(script), "--help"], capture_output=True, text=True, check=False
    )

    assert done.returncode == 0, done.stderr
    assert f"usage: kct validate --{name}" in done.stdout
    for option in ("project", "--schematic", "--pcb"):
        assert option in done.stdout
