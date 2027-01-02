"""Audit, reports and routing complexity must agree on outline dimensions (#12114)."""

import json
from pathlib import Path

import pytest

from kicad_tools.analysis import ComplexityAnalyzer
from kicad_tools.audit import ManufacturingAudit
from kicad_tools.cli import audit_cmd
from kicad_tools.drc import GeometricDRCResult
from kicad_tools.report.collector import ReportDataCollector
from kicad_tools.schema.pcb import PCB


def _board(tmp_path: Path, graphics: str) -> Path:
    path = tmp_path / "board.kicad_pcb"
    path.write_text(f"""(kicad_pcb (version 20240108) (generator "test")
      (general (thickness 1.6))
      (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (40 "Dwgs.User" user) (44 "Edge.Cuts" user))
      (net 0 "")
      (gr_rect (start 0 0) (end 900 900) (layer "Dwgs.User"))
      {graphics})""")
    return path


def _check_reports(path: Path, pcb: PCB, width: float, height: float) -> None:
    summary = ReportDataCollector(path).collect_board_summary(pcb)
    assert summary["board_width_mm"] == round(width, 2)
    assert summary["board_height_mm"] == round(height, 2)
    report = ComplexityAnalyzer().analyze(pcb)
    assert (report.board_width_mm, report.board_height_mm) == pytest.approx((width, height))
    assert report.board_area_mm2 == pytest.approx(width * height)


@pytest.mark.parametrize(
    ("shape", "width", "height", "exit_code"),
    [
        ("gr_poly (pts (xy 10 20) (xy 520 20) (xy 520 60) (xy 10 60))", 510, 40, 2),
        ("gr_rect (start 10 20) (end 520 60)", 510, 40, 2),
        ("gr_poly (pts (xy 10 20) (xy 50 20) (xy 50 530) (xy 10 530))", 40, 510, 2),
        ("gr_poly (pts (xy 420 20) (xy 470 20) (xy 470 60) (xy 420 60))", 50, 40, 0),
    ],
    ids=["wide-polygon", "wide-rectangle", "tall-polygon", "translated-polygon"],
)
def test_audit_checks_size_independently_of_shape_and_position(
    tmp_path, monkeypatch, capsys, shape, width, height, exit_code
):
    path = _board(tmp_path, f'({shape} (layer "Edge.Cuts"))')
    # Isolate the manufacturer verdict from the host's KiCad installation.
    monkeypatch.setattr(
        "kicad_tools.drc.run_geometric_drc", lambda path: GeometricDRCResult(ran=True)
    )
    result = audit_cmd.main([str(path), "--skip-erc", "--mfr", "jlcpcb", "--format", "json"])
    data = json.loads(capsys.readouterr().out)
    size = data["compatibility"]["board_size_mm"]
    assert size["actual"] == [width, height]
    assert size["pass"] is (exit_code == 0)
    assert data["verdict"] == ("ready" if exit_code == 0 else "not_ready")
    assert result == data["exit_code"] == exit_code
    _check_reports(path, PCB.load(path), width, height)


def test_circular_outline(tmp_path):
    path = _board(tmp_path, '(gr_circle (center 150 80) (end 165 80) (layer "Edge.Cuts"))')
    pcb = PCB.load(path)
    assert ManufacturingAudit(path)._check_compatibility(pcb).board_size[0] == (30, 30)
    _check_reports(path, pcb, 30, 30)


def test_arc_extremum_between_authored_points(tmp_path):
    # The semicircle reaches y=40 even though its mid point is at y=38.
    path = _board(
        tmp_path,
        """(gr_arc (start 20 30) (mid 24 38) (end 40 30) (layer "Edge.Cuts"))
        (gr_line (start 40 30) (end 20 30) (layer "Edge.Cuts"))""",
    )
    pcb = PCB.load(path)
    assert ManufacturingAudit(path)._check_compatibility(pcb).board_size[0] == pytest.approx(
        (20, 10)
    )
    _check_reports(path, pcb, 20, 10)


def test_interior_circle_does_not_extend_bounds_to_origin(tmp_path):
    path = _board(
        tmp_path,
        """(gr_rect (start 100 100) (end 150 140) (layer "Edge.Cuts"))
        (gr_circle (center 105 105) (end 107 105) (layer "Edge.Cuts"))
        (segment (start 110 120) (end 130 120) (width 1) (layer "F.Cu") (net 0))""",
    )
    pcb = PCB.load(path)
    audit = ManufacturingAudit(path)
    assert audit._check_compatibility(pcb).board_size[0] == (50, 40)
    # 20 mm² of copper on a 2,000 mm² board.
    assert audit._check_layer_utilization(pcb).utilization["F.Cu"] == 1.0
    _check_reports(path, pcb, 50, 40)


def test_rotated_footprint_outline():
    path = Path(__file__).parent / "fixtures/footprint_edge_cuts/fp_outline_only.kicad_pcb"
    pcb = PCB.load(path)
    assert pcb.board_size == pytest.approx((49.64, 45.98), abs=0.005)
    assert ManufacturingAudit(path)._check_compatibility(pcb).board_size[0] == pcb.board_size
    _check_reports(path, pcb, *pcb.board_size)


@pytest.mark.parametrize("malformed", [False, True])
def test_missing_and_malformed_outlines(tmp_path, malformed):
    path = _board(tmp_path, '(gr_rect (start 10 20) (layer "Edge.Cuts"))' if malformed else "")
    pcb = PCB.load(path)
    compat = ManufacturingAudit(path)._check_compatibility(pcb)
    if malformed:
        assert not compat.passed
        assert "Edge.Cuts" in compat.details
    else:
        assert compat.passed
        assert compat.board_size[0] == (100, 100)

    summary = ReportDataCollector(path).collect_board_summary(pcb)
    assert (summary["board_width_mm"], summary["board_height_mm"]) == (0, 0)
    report = ComplexityAnalyzer().analyze(pcb)
    assert (report.board_width_mm, report.board_height_mm) == (100, 100)
