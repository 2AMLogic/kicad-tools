"""Board 05's editable project ships no 3D bodies (Issue #11919).

``kct export`` bundles every 3D body that resolves on the exporting host and
writes the packaged copy of the board with rewritten refs (#7688). Once the
pinned model cache is synced -- or a stock KiCad 3D library is installed --
``design.py`` therefore reached ``complete_editable_project`` with a PCB that
was no longer the checked routed board byte for byte, and exited 1. The recipe
now exports with ``--no-project-models`` and its archive gate holds the policy.
Stub bodies stand in for the library: no real model cache is synced here.
"""

from __future__ import annotations

import json
import re
import shutil
import sys
import zipfile
from pathlib import Path

import pytest

from kicad_tools.cli import runner
from kicad_tools.drc.report_binding import sha256_file
from kicad_tools.export.project_models import (
    ATTRIBUTION_MEMBER,
    MODELS_DIR,
    NOT_BUNDLED_REASON,
    bundle_project_models,
    unbundled_project_models,
)
from tests.test_board_05_revision_b import SOURCE, hardware, load  # noqa: F401

BOARD = SOURCE.parent
OUTPUT = BOARD / "output"
ROUTED = "bldc_controller_routed.kicad_pcb"
DELIVERED = "bldc_controller.kicad_pcb"
ARCHIVE = "manufacturing/kicad_project.zip"
SOURCES = (
    "bldc_controller.kicad_sch",
    "board05_revB.kicad_sym",
    "fp-lib-table",
    "sym-lib-table",
    ROUTED,
    "bldc_controller_routed.kicad_pro",
    "net_class_map.json",
    ARCHIVE,
)
_MODEL_RE = re.compile(r'\(model\s+"([^"]*)"')


@pytest.fixture
def package(hardware, monkeypatch):  # noqa: F811
    monkeypatch.setitem(sys.modules, "hardware", hardware)
    return load("package")


@pytest.fixture
def output(tmp_path: Path) -> Path:
    """The checked sources and the committed project archive, staged as the recipe leaves them."""
    staged = tmp_path / "output"
    for name in SOURCES:
        (staged / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(OUTPUT / name, staged / name)
    shutil.copytree(OUTPUT / "board05_revB.pretty", staged / "board05_revB.pretty")
    return staged


def archive_members(output: Path) -> dict[str, bytes]:
    with zipfile.ZipFile(output / ARCHIVE) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def rewrite_archive(output: Path, members: dict[str, bytes]) -> None:
    with zipfile.ZipFile(output / ARCHIVE, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in members.items():
            archive.writestr(name, data)


def stub_library(tmp_path: Path, board: bytes) -> dict[str, str]:
    """A resolution environment under which every ref of *board* resolves to a stub body."""
    root = tmp_path / "stock-3d"
    for ref in sorted(set(_MODEL_RE.findall(board.decode()))):
        body = root / ref.split("}", 1)[1].lstrip("/")
        body.parent.mkdir(parents=True, exist_ok=True)
        body.write_bytes(f"ISO-10303-21 stub {body.name}".encode())
    variables = {name: str(root) for name in runner.KICAD_3DMODEL_ENV_VARS}
    variables["KIPRJMOD"] = str(tmp_path / "output")
    return variables


def bundled_as_a_resolving_host_would(
    output: Path, tmp_path: Path
) -> tuple[dict, dict[str, bytes]]:
    """The pre-fix package: what the default exporter writes on a host that holds every body."""
    routed = output / ROUTED
    plan = bundle_project_models(
        routed.read_bytes(),
        pcb_path=routed,
        boundary=output,
        variables=stub_library(tmp_path, routed.read_bytes()),
    )
    members = archive_members(output)
    members[DELIVERED] = plan.pcb
    members.update(plan.members)
    return plan, members


def complete(package, output: Path):
    return package.complete_editable_project(output, output / ROUTED, output / "net_class_map.json")


def test_the_recipe_exports_without_project_models(package, tmp_path, monkeypatch):
    routed = tmp_path / ROUTED
    for suffix in (".kicad_pcb", ".kicad_pro", ".kicad_dru"):
        routed.with_suffix(suffix).write_text("checked input")
    (tmp_path / "net_class_map.json").write_text("checked map")
    (tmp_path / "readiness").mkdir()
    (tmp_path / "readiness/kct-check.json").write_text(
        json.dumps({"pcb_sha256": sha256_file(routed)})
    )
    commands = []

    def record(command, *args, **kwargs):
        commands.append(command)
        raise StopIteration

    monkeypatch.setattr(package.subprocess, "run", record)
    with pytest.raises(StopIteration):
        package.export_package(tmp_path)

    (export,) = commands
    assert export[1:4] == ["-m", "kicad_tools.cli", "export"]
    assert "--no-project-models" in export


def test_a_resolving_host_rewrites_the_checked_board_under_the_default_export(output, tmp_path):
    """The pre-fix failure: 16 stock refs are rewritten and the packaged PCB is not the checked one."""
    plan, members = bundled_as_a_resolving_host_would(output, tmp_path)
    checked = (output / ROUTED).read_bytes()

    assert len(plan.refs) == 42 and len(plan.rewrites) == 16
    assert len(members) == 12 + 16 + 1  # the archive, the bodies and their attribution
    assert ATTRIBUTION_MEMBER in members
    assert members[DELIVERED] != checked
    assert set(_MODEL_RE.findall(members[DELIVERED].decode())) == set(plan.rewrites.values())


def test_the_unbundled_board_keeps_every_checked_ref_and_the_committed_archive_passes(
    package, output
):
    checked = (output / ROUTED).read_bytes()
    plan = unbundled_project_models(checked)
    report = plan.to_dict()

    assert plan.pcb == checked and not plan.members
    assert report["counts"] == {"bundled": 0, "dangling": 0, "excluded": 16, "embedded": 0}
    assert {entry["reason"] for entry in report["excluded"]} == {NOT_BUNDLED_REASON}
    assert "bindings" not in report

    # The committed package already follows the policy.
    members = archive_members(output)
    assert MODELS_DIR not in {name.split("/")[0] for name in members}
    assert members[DELIVERED] == checked
    assert complete(package, output) == "bldc_controller.net_class_map.json"


def test_bundled_bodies_fail_the_archive_gate(package, output, tmp_path):
    _, members = bundled_as_a_resolving_host_would(output, tmp_path)
    rewrite_archive(output, members)

    with pytest.raises(ValueError, match="bundles 3D bodies, which its model policy forbids"):
        complete(package, output)


def test_a_rewritten_pcb_without_its_bodies_differs_from_the_checked_source(
    package, output, tmp_path
):
    _, members = bundled_as_a_resolving_host_would(output, tmp_path)
    rewrite_archive(
        output,
        {name: data for name, data in members.items() if not name.startswith(MODELS_DIR + "/")},
    )

    with pytest.raises(
        ValueError, match="differs from the checked source bldc_controller.kicad_pcb"
    ):
        complete(package, output)


def test_a_pcb_change_outside_the_model_refs_still_fails(package, output):
    members = archive_members(output)
    edited = members[DELIVERED].replace(b'"R13"', b'"R99"')
    assert edited != members[DELIVERED]
    rewrite_archive(output, {**members, DELIVERED: edited})

    with pytest.raises(
        ValueError, match="differs from the checked source bldc_controller.kicad_pcb"
    ):
        complete(package, output)
