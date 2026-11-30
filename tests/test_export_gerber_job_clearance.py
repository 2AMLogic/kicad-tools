import json
from pathlib import Path
from zipfile import ZipFile

import pytest

from kicad_tools.export.assembly import AssemblyPackageResult
from kicad_tools.export.manufacturing import (
    ManufacturingConfig,
    ManufacturingPackage,
    ManufacturingResult,
)
from kicad_tools.export.preflight import PreflightConfig


@pytest.mark.parametrize(
    ("floor", "spacing", "warn"),
    [
        (0.16, -0.0, True),
        (0.16, -0.01, True),
        (0.16, 0.16, False),
        (None, 0, False),
        (0, 0, False),
        (0.16, None, False),
        (0.16, False, False),
        (0.16, "0", False),
        (0.16, float("nan"), False),
    ],
)
def test_packaged_job_track_clearance(tmp_path, floor, spacing, warn):
    board = tmp_path / "example.kicad_pcb"
    board.write_text("(kicad_pcb)")
    rules = {"min_clearance": floor} if floor is not None else {}
    board.with_suffix(".kicad_pro").write_text(
        json.dumps({"board": {"design_settings": {"rules": rules}}})
    )
    package = ManufacturingPackage(board, manufacturer="jlcpcb")
    archive = tmp_path / "gerbers.zip"
    rows = [{"Layers": "Outer", "TrackToTrack": 0.16}, {"Layers": "Inner", "TrackToTrack": spacing}]
    with ZipFile(archive, "w") as bundle:
        bundle.writestr("example-job.gbrjob", json.dumps({"DesignRules": rows}))
    result = ManufacturingResult(tmp_path, AssemblyPackageResult(tmp_path, gerber_path=archive))
    package._check_gerber_job_clearance(result)
    if warn:
        (finding,) = result.preflight_results
        assert finding.name == "gerber_job_clearance" and finding.status == "WARN"
        assert finding.data == {
            "member": "example-job.gbrjob",
            "layers": "Inner",
            "track_to_track_mm": spacing,
            "project_min_clearance_mm": floor,
        }
    else:
        assert not result.preflight_results


# Preflight active (not ``--skip-preflight``) minus the two kicad-cli-backed
# checks, so the export runs wherever the suite does.
ACTIVE = PreflightConfig(skip_drc=True, skip_erc=True)

BOARD = """(kicad_pcb
  (version 20250114)
  (generator "pcbnew")
  (general (thickness 1.6))
  (paper "A4")
  (layers
    (0 "F.Cu" signal)
    (31 "B.Cu" signal)
    (38 "B.Mask" user)
    (39 "F.Mask" user)
    (44 "Edge.Cuts" user)
  )
  (setup (pad_to_mask_clearance 0))
  (net 0 "")
  (net 1 "PGND")
  (gr_rect (start 100 100) (end 140 120) (stroke (width 0.1) (type default)) (fill none) (layer "Edge.Cuts"))
)
"""


def _job(spacing) -> str:
    rows = [{"Layers": "Outer", "TrackToTrack": 0.16}, {"Layers": "Inner", "TrackToTrack": spacing}]
    return json.dumps({"DesignRules": rows})


def _export(tmp_path: Path, *, preflight: PreflightConfig, job_text: str):
    """Drive ``ManufacturingPackage.export`` with the Gerber stage replaced by one archive.

    Returns the result and the bytes the archive held before the export.
    """
    proj = tmp_path / "project"
    proj.mkdir(parents=True)
    pcb = proj / "board.kicad_pcb"
    pcb.write_text(BOARD)
    pcb.with_suffix(".kicad_pro").write_text(
        json.dumps({"board": {"design_settings": {"rules": {"min_clearance": 0.16}}}})
    )
    config = ManufacturingConfig(
        include_report=False,
        include_project_zip=False,
        latest_report_only=False,
        emit_drc_constraints=False,
        bom_source="pcb",
        preflight=preflight,
    )
    pkg = ManufacturingPackage(pcb_path=pcb, manufacturer="generic", config=config)
    staged = tmp_path / "staged.zip"
    with ZipFile(staged, "w") as bundle:
        bundle.writestr("board-job.gbrjob", job_text)
    before = staged.read_bytes()

    def fake_assembly(out_dir: Path, result):
        target = out_dir / "gerbers" / "gerbers.zip"
        target.parent.mkdir(parents=True, exist_ok=True)
        staged.replace(target)
        result.assembly_result = AssemblyPackageResult(output_dir=out_dir, gerber_path=target)
        return True

    pkg._generate_assembly = fake_assembly
    return pkg.export(tmp_path / "out"), before


def _findings(result):
    return [pr for pr in result.preflight_results if pr.name == "gerber_job_clearance"]


def test_export_records_the_job_clearance_warning(tmp_path: Path):
    result, before = _export(tmp_path, preflight=ACTIVE, job_text=_job(-0.0))

    assert result.success, result.errors
    (finding,) = _findings(result)
    assert finding.status == "WARN"
    assert finding.data == {
        "member": "board-job.gbrjob",
        "layers": "Inner",
        "track_to_track_mm": -0.0,
        "project_min_clearance_mm": 0.16,
    }
    manifest = json.loads((tmp_path / "out" / "manifest.json").read_text())
    shipped = [p for p in manifest["preflight"] if p["name"] == "gerber_job_clearance"]
    assert shipped == [finding.to_dict()]
    assert shipped[0]["status"] == "WARN"
    assert (tmp_path / "out" / "gerbers" / "gerbers.zip").read_bytes() == before


def test_skip_preflight_skips_the_job_clearance_check(tmp_path: Path):
    result, before = _export(
        tmp_path, preflight=PreflightConfig(skip_all=True), job_text=_job(-0.0)
    )

    assert result.success, result.errors
    assert _findings(result) == []
    manifest = json.loads((tmp_path / "out" / "manifest.json").read_text())
    assert "preflight" not in manifest
    assert (tmp_path / "out" / "gerbers" / "gerbers.zip").read_bytes() == before


@pytest.mark.parametrize(
    "job_text",
    [pytest.param(_job(0.16), id="positive"), pytest.param("{not json", id="unreadable")],
)
def test_export_without_a_nonpositive_job_clearance_records_nothing(tmp_path: Path, job_text):
    result, before = _export(tmp_path, preflight=ACTIVE, job_text=job_text)

    assert result.success, result.errors
    assert _findings(result) == []
    assert (tmp_path / "out" / "gerbers" / "gerbers.zip").read_bytes() == before
