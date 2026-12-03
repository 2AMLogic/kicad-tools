"""Default silk-legalisation wiring across the pipeline (Issue #9799, #9795 phase 3).

``kct route`` / ``route-auto`` / ``optimize-placement`` / ``export`` run the
shared :func:`~kicad_tools.drc.repair_silkscreen.legalize_silk` pass on the
board they publish, after copper is written and before any gate judges silk.
The command output names the pass's result and every unresolved item; vias
are never clipped, moved or reported.  ``--no-silk-fix`` on each command
leaves authored silk byte-identical, and route-then-export is idempotent.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

import pytest

from kicad_tools._shapely import has_shapely

pytestmark = pytest.mark.skipif(not has_shapely(), reason="shapely not installed")

from kicad_tools.analysis.net_status import NetStatusAnalyzer  # noqa: E402
from kicad_tools.cli import main as kct_main  # noqa: E402
from kicad_tools.cli.runner import find_kicad_cli  # noqa: E402
from kicad_tools.export.manufacturing import (  # noqa: E402
    ManufacturingConfig,
    ManufacturingPackage,
)
from kicad_tools.export.preflight import PreflightResult  # noqa: E402
from kicad_tools.schema.pcb import PCB  # noqa: E402

FIXTURE = Path(__file__).parent / "fixtures" / "projects"

#: Authored defects injected into the shared test-project board: a
#: sub-minimum silk line (jlcpcb floor 0.15mm), a via a silk line crosses
#: (vias are never touched, #9795) and an unclippable arc over a PTH drill.
DEFECTS = """
	(gr_line (start 105 55) (end 115 55) (stroke (width 0.08) (type default)) (layer "F.SilkS") (uuid "silk-thin"))
	(gr_line (start 146 57) (end 150 57) (stroke (width 0.15) (type default)) (layer "F.SilkS") (uuid "silk-over-via"))
	(via (at 148 57) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 2) (uuid "via-under-silk"))
	(footprint "Test:PTH" (layer "F.Cu") (uuid "fp-u1-uuid") (at 130 58)
		(property "Reference" "U9" (at 0 -2.2) (layer "F.SilkS") (uuid "ref-u9"))
		(property "Value" "PTH" (at 0 2.2) (layer "F.Fab") (uuid "val-u9"))
		(fp_arc (start -1 0) (mid 0 -1) (end 1 0) (stroke (width 0.15) (type default)) (layer "F.SilkS") (uuid "arc-unfix"))
		(pad "1" thru_hole circle (at 0 -1) (size 1.2 1.2) (drill 0.8) (layers "*.Cu") (net 1 "VIN") (uuid "pad-u9"))
	)
"""

#: Three NPTHs on the routed fixture: bare crossing, expanded front-mask
#: crossing, and an already clear line 0.225 mm from the last bore.
_NPTH_PROBES = """
    (footprint "Test:Mounts" (layer "F.Cu") (at 126 40)
        (property "Reference" "H8" (at 0 -2) (layer "F.Fab"))
        (fp_line (start -3 0) (end 3 0) (stroke (width 0.15) (type solid)) (layer "F.SilkS"))
        (fp_line (start 5 0) (end 11 0) (stroke (width 0.15) (type solid)) (layer "F.SilkS"))
        (fp_line (start 16.8 0) (end 19 0) (stroke (width 0.15) (type solid)) (layer "F.SilkS"))
        (pad "" np_thru_hole circle (at 0 0) (size 1 1) (drill 1) (layers "*.Cu"))
        (pad "" np_thru_hole circle (at 8 0) (size 1 1) (drill 1) (layers "*.Cu" "F.Mask")
            (solder_mask_margin 0.2))
        (pad "" np_thru_hole circle (at 16 0) (size 1 1) (drill 1) (layers "*.Cu")))
"""


def _npth_lines(board: Path) -> list[tuple[float, float]]:
    footprint = next(fp for fp in PCB.load(board).footprints if fp.reference == "H8")
    return sorted(
        (line.start[0], line.end[0])
        for line in footprint.graphics
        if line.graphic_type == "line" and line.layer == "F.SilkS"
    )


def _defect_board(
    directory: Path, name: str = "board.kicad_pcb", *, extra_copper: str = ""
) -> Path:
    """The shared test project plus the authored silk defects above."""
    directory.mkdir(parents=True, exist_ok=True)
    for suffix in (".kicad_sch", ".kicad_pro"):
        shutil.copy(FIXTURE / f"test_project{suffix}", directory / f"board{suffix}")
    source = (FIXTURE / "test_project.kicad_pcb").read_text()
    closing = source.rstrip().rfind(")")
    pcb = directory / name
    pcb.write_text(source[:closing] + DEFECTS + extra_copper + source[closing:])
    return pcb


def _assert_net1_open(board: Path) -> None:
    """The input board starts with exactly one open NET1 connection."""
    signal = NetStatusAnalyzer(board, strict=True).analyze().get_net("NET1")
    assert signal is not None and signal.open_connections == 1


def _assert_routed_connectivity(out: Path) -> None:
    """The saved board connects all NET1 pads and completes every net."""
    routed = NetStatusAnalyzer(out, strict=True).analyze()
    routed_signal = routed.get_net("NET1")
    assert routed_signal is not None and routed_signal.connected_count == 3
    assert routed.complete_count == routed.total_nets == 3
    assert not routed.stranded


def _silk_lines(path: Path) -> list[tuple[str, float, float, float, float, float]]:
    """``(uuid, width, x1, y1, x2, y2)`` of every board-level F.SilkS line."""
    board = PCB.load(str(path))
    out = []
    for graphic in board.graphics:
        if graphic.layer == "F.SilkS" and graphic.graphic_type == "line":
            out.append(
                (
                    str(graphic.uuid),
                    float(graphic.stroke_width or 0.0),
                    graphic.start[0],
                    graphic.start[1],
                    graphic.end[0],
                    graphic.end[1],
                )
            )
    return out


def _silk_widths(path: Path) -> list[float]:
    """Stroke widths of every board-level F.SilkS line."""
    return [entry[1] for entry in _silk_lines(path)]


def _mock_assembly(monkeypatch, tmp_path: Path) -> None:
    """Replace AssemblyPackage.export so no kicad-cli / parts data is needed."""
    from kicad_tools.export import assembly

    def fake_export(self, output_dir=None):
        od = Path(output_dir) if output_dir else self.config.output_dir
        od.mkdir(parents=True, exist_ok=True)
        bom_path = od / f"bom_{self.manufacturer}.csv"
        bom_path.write_text("Comment,Designator,Footprint,LCSC Part #\n")
        cpl_path = od / f"cpl_{self.manufacturer}.csv"
        cpl_path.write_text("Designator,Val,Package,Mid X,Mid Y,Rotation,Layer\n")
        return assembly.AssemblyPackageResult(output_dir=od, bom_path=bom_path, pnp_path=cpl_path)

    monkeypatch.setattr(assembly.AssemblyPackage, "export", fake_export)


def _export_json(board: Path, out_dir: Path, capsys, *extra: str) -> dict:
    capsys.readouterr()
    assert (
        kct_main(
            [
                "export",
                str(board),
                "--mfr",
                "jlcpcb",
                "-o",
                str(out_dir),
                "--no-report",
                "--no-project-zip",
                "--skip-preflight",
                "--format",
                "json",
                *extra,
            ]
        )
        == 0
    )
    return json.loads(capsys.readouterr().out)


# ---------------------------------------------------------------------------
# kct route
# ---------------------------------------------------------------------------


def _route_silk_fixture(directory: Path, *extra_flags: str):
    # Connect the silk-crossing via to D1.2 so this board needs no GND pour.
    board = _defect_board(
        directory,
        extra_copper='(segment (start 141 50) (end 148 57) (width 0.25) (layer "F.Cu") '
        '(net 2) (uuid "silk-via-gnd-feed"))\n' + _NPTH_PROBES,
    )
    out = directory / "routed.kicad_pcb"
    output = StringIO()
    native_drc = find_kicad_cli() is not None
    with redirect_stdout(output):
        rc = kct_main(
            [
                "route",
                str(board),
                "-o",
                str(out),
                "--seed",
                "7",
                *([] if native_drc else ["--skip-drc"]),
                "--no-auto-pour",
                "--no-chain-complete",
                *extra_flags,
            ]
        )

    # The fixture deliberately includes the surviving U9 arc. With DRC
    # enabled the route writes its board and rules, then refuses this output.
    assert rc == (3 if native_drc else 0), output.getvalue()
    return board, out, output.getvalue()


@pytest.fixture(scope="module")
def routed_silk_witness(tmp_path_factory):
    return _route_silk_fixture(tmp_path_factory.mktemp("routed-silk"))


@pytest.fixture(scope="module")
def routed_silk_optout(tmp_path_factory):
    return _route_silk_fixture(tmp_path_factory.mktemp("routed-silk-optout"), "--no-silk-fix")


def test_route_runs_pass_and_names_unresolved(routed_silk_witness):
    board, out, text = routed_silk_witness
    _assert_net1_open(board)
    assert "--- Silk legalisation (default pass, jlcpcb) ---" in text
    assert "unresolved [silk_over_hole]" in text
    assert "U9 (fp_arc)" in text  # the unfixable item is named

    _assert_routed_connectivity(out)
    widths = _silk_widths(out)
    assert widths  # the authored lines survived the write
    assert all(w >= 0.15 for w in widths)  # ...and meet the jlcpcb floor


@pytest.mark.parametrize(
    "flags",
    [[], ["--no-auto-layers"], ["--adaptive-rules"], ["--adaptive-rules", "--no-auto-layers"]],
    ids=["layer-escalation", "direct", "combined-escalation", "rule-relaxation"],
)
def test_route_json_reports_published_silk(tmp_path, capsys, flags):
    board = _defect_board(tmp_path / "source")
    out = tmp_path / "routed.kicad_pcb"
    rc = kct_main(
        [
            "route",
            str(board),
            "-o",
            str(out),
            "--seed",
            "7",
            "--skip-drc",
            "--format",
            "json",
            "--quiet",
            *flags,
        ]
    )
    assert rc == 0
    repair = json.loads(capsys.readouterr().out)["silk_fix"]
    assert Path(repair["board"]) == out
    assert repair["manufacturer"] == "jlcpcb"
    assert repair["total_fixed"] > 0
    assert any(
        row["kind"] == "silk_over_hole" and "U9" in row["item"] for row in repair["unresolved"]
    )


@pytest.mark.parametrize("flag", ["--no-silk-fix", "--dry-run"])
def test_route_json_skips_silk_when_board_is_untouched(tmp_path, capsys, flag):
    board = _defect_board(tmp_path / "source")
    out = tmp_path / "routed.kicad_pcb"
    assert (
        kct_main(
            [
                "route",
                str(board),
                "-o",
                str(out),
                "--seed",
                "7",
                "--skip-drc",
                "--format",
                "json",
                "--quiet",
                flag,
            ]
        )
        == 0
    )
    assert "silk_fix" not in json.loads(capsys.readouterr().out)
    if flag == "--dry-run":
        assert not out.exists()
    else:
        assert next(line[1] for line in _silk_lines(out) if line[2] == 105.0) == 0.08


@pytest.mark.parametrize(
    "command,flags",
    [("route-auto", ["--net", "NET1"]), ("optimize-placement", ["--max-iterations", "3"])],
)
@pytest.mark.parametrize(
    "source_fab,destination_fab,width", [("jlcpcb", "oshpark", 0.15), ("oshpark", None, 0.127)]
)
def test_output_silk_uses_source_fabricator(
    tmp_path, capsys, command, flags, source_fab, destination_fab, width
):
    board = _defect_board(tmp_path / "source")
    out = tmp_path / "shipping" / "board.kicad_pcb"
    out.parent.mkdir()
    for directory, fab in ((board.parent, source_fab), (out.parent, destination_fab)):
        if fab:
            (directory / "project.kct").write_text(
                'kct_version: "1.0"\nproject:\n  name: silk-test\n'
                f"requirements:\n  manufacturing:\n    target_fab: {fab}\n"
            )
    assert kct_main([command, str(board), "-o", str(out), "--format", "json", *flags]) == 0
    assert json.loads(capsys.readouterr().out)["silk_fix"]["manufacturer"] == source_fab
    assert next(line[1] for line in _silk_lines(out) if line[2] == 105.0) == pytest.approx(width)


def test_route_reports_no_unresolved_for_via_only_crossing(routed_silk_witness):
    _, out, text = routed_silk_witness
    unresolved = [line for line in text.splitlines() if "unresolved [" in line]
    hole, pad = unresolved
    assert "unresolved [silk_over_hole]" in hole and "U9 (fp_arc)" in hole
    assert all("via" not in line for line in unresolved)
    # Check both physical witnesses on the board the route command wrote.
    routed = PCB.load(out)
    pth = next(fp for fp in routed.footprints if fp.reference == "U9")
    (arc,) = [g for g in pth.graphics if g.graphic_type == "arc"]
    assert f"unresolved [pad_clearance] U9 arc {{{arc.uuid}}} / U9-1" in pad
    origin_x, origin_y = routed.board_origin
    center = (148.0 - origin_x, 57.0 - origin_y)
    (via,) = [v for v in routed.vias if v.net_name == "GND" and v.position == pytest.approx(center)]
    assert (via.size, via.drill) == pytest.approx((0.6, 0.3))
    (line,) = [entry for entry in _silk_lines(out) if entry[2:4] == pytest.approx((146.0, 57.0))]
    assert line[1:] == pytest.approx((0.15, 146.0, 57.0, 150.0, 57.0))


def test_route_no_silk_fix_leaves_authored_silk(routed_silk_optout):
    board, out, text = routed_silk_optout
    assert "Silk legalisation" not in text
    # Real routing still ran: the opt-out arm must connect what the input left open.
    _assert_net1_open(board)
    _assert_routed_connectivity(out)
    # KiCad can assign UUIDs to the fixture's named lines during the route.
    authored = sorted(line[1:] for line in _silk_lines(board))
    assert (0.08, 105.0, 55.0, 115.0, 55.0) in authored
    assert sorted(line[1:] for line in _silk_lines(out)) == authored
    assert _npth_lines(out) == _npth_lines(board) == [(-3, 3), (5, 11), (16.8, 19)]


def test_route_clips_both_npth_line_ends_to_the_applicable_boundary(routed_silk_witness):
    _, out, _ = routed_silk_witness
    # Each centreline tip must clear the 0.5 mm bore, half the 0.15 mm
    # stroke and the JLCPCB 0.18 mm warning band. The second pad also
    # opens 0.20 mm of mask beyond the bore.
    left, right, mask_left, mask_right, safe = _npth_lines(out)
    assert (left[0], right[1], mask_left[0], mask_right[1]) == (-3, 3, 5, 11)
    assert safe == (16.8, 19)
    for extent, centre, radius in (
        (left[1], 0, 0.5),
        (right[0], 0, 0.5),
        (mask_left[1], 8, 0.7),
        (mask_right[0], 8, 0.7),
    ):
        gap = abs(extent - centre) - radius - 0.075
        assert 0.18 < gap < 0.182


@pytest.mark.skipif(find_kicad_cli() is None, reason="Native KiCad CLI is not installed")
def test_routed_npth_uses_the_issued_native_silk_rule(routed_silk_witness, routed_silk_optout):
    for (_, board, _), expected in (
        (routed_silk_optout, ["silk_over_copper", "silk_overlap"]),
        (routed_silk_witness, []),
    ):
        assert (
            "(constraint silk_clearance (min 0.15mm))"
            in board.with_suffix(".kicad_dru").read_text()
        )
        report = board.parent / "npth-native-drc.json"
        subprocess.run(
            [
                str(find_kicad_cli()),
                "pcb",
                "drc",
                "--severity-all",
                "--format",
                "json",
                "-o",
                str(report),
                str(board),
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=120,
        )
        violations = json.loads(report.read_text())["violations"]
        assert not any(v["type"] == "drc_rule_error" for v in violations)
        npth = [
            v
            for v in violations
            if "Silk to Pad - jlcpcb" in v["description"]
            and any("NPTH pad of H8" in item["description"] for item in v["items"])
        ]
        assert sorted(v["type"] for v in npth) == expected


# ---------------------------------------------------------------------------
# Idempotence across the pipeline: route, then export
# ---------------------------------------------------------------------------


def test_route_then_export_reports_zero_additional_edits(tmp_path: Path, monkeypatch, capsys):
    board = _defect_board(tmp_path / "run")
    out = tmp_path / "run" / "routed.kicad_pcb"
    assert kct_main(["route", str(board), "-o", str(out), "--seed", "7", "--skip-drc"]) == 0
    routed_silk = sorted(_silk_lines(out))
    before = out.read_bytes()

    _mock_assembly(monkeypatch, tmp_path)
    doc = _export_json(out, tmp_path / "run" / "manufacturing", capsys)

    assert doc["silk_fix"]["applied"] is True
    assert doc["silk_fix"]["total_fixed"] == 0  # zero additional edits
    assert doc["silk_fix"]["unresolved"]  # the arc is still named, never waived
    assert sorted(_silk_lines(out)) == routed_silk  # routed silk preserved
    assert out.read_bytes() == before  # a zero-edit board is not re-saved


def test_export_repairs_authored_defect_in_place(tmp_path: Path, monkeypatch, capsys):
    board = _defect_board(tmp_path / "run")

    _mock_assembly(monkeypatch, tmp_path)
    doc = _export_json(board, tmp_path / "run" / "manufacturing", capsys)

    assert doc["silk_fix"]["applied"] is True
    assert doc["silk_fix"]["total_fixed"] >= 1
    assert doc["silk_fix"]["unresolved"]
    assert all(w >= 0.15 for w in _silk_widths(board))  # checks, plots and
    # hashes below read these same repaired bytes.


def test_export_no_silk_fix_leaves_board_byte_identical(tmp_path: Path, monkeypatch, capsys):
    board = _defect_board(tmp_path / "run")
    before = board.read_bytes()

    _mock_assembly(monkeypatch, tmp_path)
    doc = _export_json(board, tmp_path / "run" / "manufacturing", capsys, "--no-silk-fix")

    assert "silk_fix" not in doc
    assert board.read_bytes() == before  # authored silk byte-identical


def test_export_non_default_profile_min_width(tmp_path: Path, monkeypatch, capsys):
    """A profile whose silk minimum differs widens to ITS floor, not jlcpcb's."""
    board = _defect_board(tmp_path / "run")

    _mock_assembly(monkeypatch, tmp_path)
    capsys.readouterr()
    assert (
        kct_main(
            [
                "export",
                str(board),
                "--mfr",
                "oshpark",
                "-o",
                str(tmp_path / "run" / "mfg"),
                "--no-report",
                "--no-project-zip",
                "--skip-preflight",
                "--format",
                "json",
            ]
        )
        == 0
    )
    doc = json.loads(capsys.readouterr().out)
    assert doc["silk_fix"]["applied"] is True

    # oshpark's 2-layer minimum silk width is 0.127mm (jlcpcb's is 0.15).
    (thin,) = [entry for entry in _silk_lines(board) if entry[2] == pytest.approx(105.0)]
    assert thin[1] == pytest.approx(0.127)


# ---------------------------------------------------------------------------
# kct export: the #8612 mutation notice for Step 0c's own PCB edit (Issue #11427)
# ---------------------------------------------------------------------------

#: The stock ``BindingStatus.MISMATCH`` wording of ``PreflightChecker`` (#7190).
_STALE = "(stale: content changed since it was generated)"
_STOCK_STALE_DETAILS = (
    "records a pcb_sha256 that differs from the current PCB's; its verdict describes "
    "an older version -- re-run kct check --output or pass --drc-report"
)
_SCRATCH_HEADER = (
    "The checked-out sources were not modified; these export notes describe "
    "the scratch copy the package was prepared from:"
)


def _bound_drc_report(board: Path, pcb_sha256: str | None = None) -> Path:
    """A passing kct-check-style ``drc_report.json`` beside *board*, bound to *pcb_sha256*."""
    if pcb_sha256 is None:
        pcb_sha256 = hashlib.sha256(board.read_bytes()).hexdigest()
    report = board.parent / "drc_report.json"
    report.write_text(
        json.dumps(
            {
                "file": board.name,
                "manufacturer": "jlcpcb",
                "summary": {"errors": 0, "warnings": 0, "passed": True},
                "violations": [],
                "pcb_sha256": pcb_sha256,
            }
        )
    )
    return report


def _strict_package(board: Path, **overrides: Any) -> ManufacturingPackage:
    """A strict export that prepares the board and runs preflight, and nothing else.

    No Gerber plot or project ZIP: the zone refill is never attempted, so the
    only step that can touch the PCB is the silk pass.
    """
    config = ManufacturingConfig(
        strict_preflight=True,
        include_gerbers=False,
        include_project_zip=False,
        **overrides,
    )
    return ManufacturingPackage(board, manufacturer="jlcpcb", config=config)


def _pcb_notices(result, board: Path) -> list[str]:
    """The #8612 mutation notices that name the PCB itself (not its sidecars)."""
    return [w for w in result.warnings if w.startswith(f"Export modified {board.name}")]


def _drc_result(result) -> PreflightResult:
    (drc,) = [pr for pr in result.preflight_results if pr.name == "drc"]
    return drc


def test_export_silk_edits_are_announced_and_explain_the_stale_drc_binding(tmp_path: Path):
    board = _defect_board(tmp_path / "run")
    report = _bound_drc_report(board)  # bound to the authored bytes, before export
    authored_sha256 = json.loads(report.read_text())["pcb_sha256"]

    result = _strict_package(board).export(tmp_path / "run" / "manufacturing")

    assert not result.success
    assert result.silk_fix is not None and result.silk_fix["output_sha256"]  # the PCB was rewritten
    # #8612: the PCB edit is announced beside the sidecar notices, naming the
    # board, the pass's counts, the consequence for bound DRC reports, and the opt-out.
    (notice,) = _pcb_notices(result, board)
    assert board.name in notice and "silk legalisation pass" in notice
    assert f"{result.silk_fix['total_fixed']} silk edit(s)" in notice
    assert f"{result.silk_fix['total_moved']} reference(s) moved" in notice
    assert "stale" in notice and "kct check --output" in notice and "--no-silk-fix" in notice
    # #7190 intact: strict preflight still refuses the report the pass staled,
    # and the refusal now names the export step that caused it.
    drc = _drc_result(result)
    assert drc.status == "FAIL" and _STALE in drc.message
    assert _STOCK_STALE_DETAILS in drc.details
    assert "silk legalisation pass" in drc.details and board.name in drc.details
    assert "kct check --output" in drc.details and "--no-silk-fix" in drc.details
    (error,) = [e for e in result.errors if e.startswith("Preflight FAIL [drc]")]
    assert drc.details in error
    # The report is designer-owned sign-off evidence: never rebound, never rewritten.
    assert json.loads(report.read_text())["pcb_sha256"] == authored_sha256


def test_export_second_run_makes_zero_edits_and_does_not_blame_the_silk_pass(tmp_path: Path):
    board = _defect_board(tmp_path / "run")
    _bound_drc_report(board)
    package = _strict_package(board)

    first = package.export(tmp_path / "run" / "manufacturing")
    assert len(_pcb_notices(first, board)) == 1
    assert "silk legalisation pass" in _drc_result(first).details

    # The board is legal now: this run edits nothing, so the still-stale report
    # is not this run's doing and keeps its stock wording.
    second = package.export(tmp_path / "run" / "manufacturing")
    assert second.silk_fix is not None and second.silk_fix["output_sha256"] is None
    assert _pcb_notices(second, board) == []
    drc = _drc_result(second)
    assert drc.status == "FAIL" and _STALE in drc.message
    assert drc.details.endswith(_STOCK_STALE_DETAILS)
    assert "silk" not in drc.details.lower()


def test_export_no_silk_fix_emits_no_pcb_notice_and_keeps_stale_drc_wording(tmp_path: Path):
    board = _defect_board(tmp_path / "run")
    authored = board.read_bytes()
    _bound_drc_report(board, pcb_sha256="0" * 64)  # stale before the export starts

    result = _strict_package(board, silk_fix=False).export(tmp_path / "run" / "manufacturing")

    assert result.silk_fix is None
    assert board.read_bytes() == authored
    assert _pcb_notices(result, board) == []
    drc = _drc_result(result)
    assert drc.status == "FAIL" and _STALE in drc.message
    assert drc.details.endswith(_STOCK_STALE_DETAILS)
    assert "silk" not in drc.details.lower()


@pytest.mark.parametrize(
    ("mutations", "present", "absent"),
    [
        (["default silk legalisation pass"], ["silk legalisation pass", "--no-silk-fix"], []),
        (["zone refill"], ["zone refill"], ["--no-silk-fix", "silk legalisation"]),
        (
            ["zone refill", "default silk legalisation pass"],
            ["zone refill", "silk legalisation pass", "--no-silk-fix"],
            [],
        ),
    ],
)
def test_stale_drc_details_name_every_export_step_that_touched_the_pcb(
    tmp_path: Path, mutations: list[str], present: list[str], absent: list[str]
):
    package = ManufacturingPackage(tmp_path / "board.kicad_pcb")
    package._export_pcb_mutations = list(mutations)
    stale = PreflightResult(
        name="drc",
        status="FAIL",
        message=f"DRC report is not bound to this PCB {_STALE}",
        details=f"drc_report.json {_STOCK_STALE_DETAILS}",
        drc_report_source="kct-check",
    )
    unbound_ok = PreflightResult(name="drc", status="OK", message="DRC: 0 errors, 0 warnings")
    stale_erc = PreflightResult(
        name="erc",
        status="FAIL",
        message=f"ERC report is not bound to this schematic {_STALE}",
        details="schematic_sha256 differs",
    )

    explained = package._explain_export_pcb_mutations([unbound_ok, stale, stale_erc])

    assert explained[0] is unbound_ok and explained[2] is stale_erc  # nothing else is explained
    drc = explained[1]
    assert drc.status == "FAIL" and drc.message == stale.message
    assert drc.drc_report_source == "kct-check"
    assert stale.details in drc.details and "kct check --output" in drc.details
    for fragment in present:
        assert fragment in drc.details
    for fragment in absent:
        assert fragment not in drc.details


def test_stale_drc_wording_is_untouched_when_export_touched_nothing(tmp_path: Path):
    package = ManufacturingPackage(tmp_path / "board.kicad_pcb")
    package._export_pcb_mutations = []
    stale = PreflightResult(
        name="drc",
        status="FAIL",
        message=f"DRC report is not bound to this PCB {_STALE}",
        details="x",
    )

    explained = package._explain_export_pcb_mutations([stale])

    assert explained == [stale] and explained[0] is stale


@pytest.mark.skipif(find_kicad_cli() is None, reason="Native KiCad CLI is not installed")
def test_reviewed_copper_export_emits_silk_notice_under_the_scratch_header(
    tmp_path: Path, monkeypatch, capsys
):
    """Issue #10492: the checkout stays untouched, so the notice is held back and
    released under the header that says it describes the scratch copy."""
    from tests.test_export_reviewed_copper import _EXPORT_ARGS, _four_layer_board

    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1700000000")
    board = _four_layer_board(tmp_path / "probe.kicad_pcb")
    # One authored defect the pass repairs: a sub-minimum silk line.  Silk is not
    # copper, so the reviewed-copper comparison still publishes the package.
    board.write_text(
        board.read_text()[:-2]
        + "  (gr_line (start 5 15) (end 15 15) (stroke (width 0.08) (type default)) "
        '(layer "F.SilkS") (uuid "silk-thin"))\n)\n'
    )
    saved = board.read_bytes()
    out = tmp_path / "mfg"

    capsys.readouterr()
    rc = kct_main(
        [
            "export",
            str(board),
            *_EXPORT_ARGS,
            "--verify-reviewed-copper",
            "-o",
            str(out),
            "--format",
            "json",
        ]
    )

    assert rc == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["silk_fix"]["output_sha256"]
    warnings = doc["warnings"]
    (notice,) = [w for w in warnings if w.startswith(f"Export modified {board.name}")]
    assert "silk legalisation pass" in notice
    assert _SCRATCH_HEADER in warnings
    assert warnings.index(_SCRATCH_HEADER) < warnings.index(notice)
    assert board.read_bytes() == saved  # the checked-out board is not modified


# ---------------------------------------------------------------------------
# kct route-auto
# ---------------------------------------------------------------------------


def test_route_auto_legalizes_published_output(tmp_path: Path, capsys):
    board = _defect_board(tmp_path / "run")
    out = tmp_path / "run" / "auto.kicad_pcb"

    capsys.readouterr()
    rc = kct_main(["route-auto", str(board), "--net", "NET1", "-o", str(out), "--format", "json"])

    assert rc == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["silk_fix"]["applied"] is True
    assert doc["silk_fix"]["total_fixed"] >= 1
    assert [u["kind"] for u in doc["silk_fix"]["unresolved"]] == ["silk_over_hole", "pad_clearance"]
    assert all(w >= 0.15 for w in _silk_widths(out))


def test_route_auto_no_silk_fix_preserves_authored_silk(tmp_path: Path, capsys):
    board = _defect_board(tmp_path / "run")
    out = tmp_path / "run" / "auto.kicad_pcb"

    capsys.readouterr()
    rc = kct_main(
        [
            "route-auto",
            str(board),
            "--net",
            "NET1",
            "-o",
            str(out),
            "--format",
            "json",
            "--no-silk-fix",
        ]
    )

    assert rc == 0
    doc = json.loads(capsys.readouterr().out)
    assert "silk_fix" not in doc
    (thin,) = [entry for entry in _silk_lines(out) if entry[2] == pytest.approx(105.0)]
    assert thin[1] == pytest.approx(0.08)


def test_route_auto_without_output_leaves_input_alone(tmp_path: Path, capsys):
    """A run with no board to publish must leave the input alone."""
    board = _defect_board(tmp_path / "run")
    before = board.read_bytes()

    capsys.readouterr()
    rc = kct_main(["route-auto", str(board), "--net", "NET1", "--format", "json"])

    assert rc == 0
    doc = json.loads(capsys.readouterr().out)
    assert "silk_fix" not in doc
    assert board.read_bytes() == before


def test_failed_route_auto_preserves_previous_output(tmp_path: Path, capsys):
    board = _defect_board(tmp_path / "run")
    out = _defect_board(tmp_path / "previous")
    before = out.read_bytes()

    rc = kct_main(
        ["route-auto", str(board), "--net", "MISSING", "-o", str(out), "--format", "json"]
    )

    assert rc == 1
    doc = json.loads(capsys.readouterr().out)
    assert doc["nets"][0]["success"] is False
    assert "silk_fix" not in doc
    assert out.read_bytes() == before


# ---------------------------------------------------------------------------
# kct optimize-placement
# ---------------------------------------------------------------------------


def test_optimize_placement_legalizes_written_board(tmp_path: Path, capsys):
    board = _defect_board(tmp_path / "run")
    out = tmp_path / "run" / "placed.kicad_pcb"

    rc = kct_main(["optimize-placement", str(board), "-o", str(out), "--max-iterations", "3"])

    assert rc == 0
    text = capsys.readouterr().out
    assert "--- Silk legalisation (default pass" in text
    assert "unresolved [silk_over_hole]" in text
    assert all(w >= 0.15 for w in _silk_widths(out))


def test_optimize_placement_no_silk_fix_bypasses_silk_edits(tmp_path: Path, capsys):
    board = _defect_board(tmp_path / "run")
    out = tmp_path / "run" / "placed.kicad_pcb"

    rc = kct_main(
        [
            "optimize-placement",
            str(board),
            "-o",
            str(out),
            "--max-iterations",
            "3",
            "--no-silk-fix",
        ]
    )

    assert rc == 0
    assert "Silk legalisation" not in capsys.readouterr().out
    # The opt-out bypasses the reference-move repairs too: the authored
    # sub-minimum line survives byte-identical (placement moved, silk not).
    (thin,) = [entry for entry in _silk_lines(out) if entry[2] == pytest.approx(105.0)]
    assert thin[1] == pytest.approx(0.08)


def test_optimize_placement_json_names_the_pass(tmp_path: Path, capsys):
    board = _defect_board(tmp_path / "run")
    out = tmp_path / "run" / "placed.kicad_pcb"

    capsys.readouterr()
    rc = kct_main(
        [
            "optimize-placement",
            str(board),
            "-o",
            str(out),
            "--max-iterations",
            "3",
            "--format",
            "json",
        ]
    )

    assert rc == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["silk_fix"]["applied"] is True
    assert doc["silk_fix"]["total_fixed"] >= 1
    assert doc["silk_fix"]["unresolved"]


# ---------------------------------------------------------------------------
# kct readiness --generate: the pass runs on the staged candidate BEFORE the
# gates judge silk, so checks, plots and hashes consume the repaired bytes.
# ---------------------------------------------------------------------------


def _readiness_board(tmp_path: Path) -> tuple[Path, Path]:
    """A ready board directory (fake engines) holding the real defect PCB."""
    from tests.test_kct_readiness_cmd import make_board

    board_dir = make_board(tmp_path)
    pcb = board_dir / "output" / "demo_routed.kicad_pcb"
    source = (FIXTURE / "test_project.kicad_pcb").read_text()
    closing = source.rstrip().rfind(")")
    pcb.write_text(source[:closing] + DEFECTS + source[closing:])
    return board_dir, pcb


def _preserving_engines(board_dir: Path):
    """FakeEngines whose refill keeps the candidate bytes (#9799).

    The shared fake's refill replaces the board with a stub line, which is
    fine for gate-order tests but leaves the default silk pass nothing real
    to legalise.  This subclass refills as a no-op and reports the board's
    own (empty) filled areas, so the zone_fill gate still passes.
    """
    from tests.test_kct_readiness_cmd import FakeEngines

    class PreservingEngines(FakeEngines):
        def refill(self, pcb: Path):
            self.calls.append("refill")
            from kicad_tools.cli.readiness_cmd import EngineRun

            return EngineRun(ok=True)

        def fill_areas(self, pcb: Path) -> dict[str, float]:
            return {}

    return PreservingEngines(board_dir)


def test_readiness_generate_legalizes_staged_candidate(tmp_path: Path):
    from tests.test_kct_readiness_cmd import run

    board_dir, pcb = _readiness_board(tmp_path)
    fake = _preserving_engines(board_dir)

    code, report = run(board_dir, fake)

    assert code == 0
    assert report["status"] == "ready"
    assert report["metrics"]["silk_fix"]["applied"] is True
    assert report["metrics"]["silk_fix"]["total_fixed"] >= 1
    assert [u["kind"] for u in report["metrics"]["silk_fix"]["unresolved"]] == [
        "silk_over_hole",
        "pad_clearance",
    ]
    # The published board carries the repaired geometry the checks, plots and
    # hashes consumed.
    assert all(w >= 0.15 for w in _silk_widths(pcb))


def test_readiness_generate_no_silk_fix_keeps_candidate_silk(tmp_path: Path):
    from tests.test_kct_readiness_cmd import run

    board_dir, pcb = _readiness_board(tmp_path)

    code, report = run(board_dir, _preserving_engines(board_dir), "--no-silk-fix")

    assert code == 0
    assert report["status"] == "ready"
    assert report["metrics"]["silk_fix"] is None
    (thin,) = [entry for entry in _silk_lines(pcb) if entry[2] == pytest.approx(105.0)]
    assert thin[1] == pytest.approx(0.08)  # authored silk byte-identical
