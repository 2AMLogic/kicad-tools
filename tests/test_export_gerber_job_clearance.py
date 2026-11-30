import json
from zipfile import ZipFile

import pytest

from kicad_tools.export.assembly import AssemblyPackageResult
from kicad_tools.export.manufacturing import ManufacturingPackage, ManufacturingResult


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
