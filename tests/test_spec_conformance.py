"""``spec_conformance`` coverage category (Issue #7292, PR-B of #7250)."""

from __future__ import annotations

import json
import shutil
from dataclasses import replace
from pathlib import Path

import pytest

from kicad_tools.schema.pcb import PCB
from kicad_tools.validate.spec_conformance import (
    check_spec_conformance,
    coverage_for,
)

REPO = Path(__file__).resolve().parent.parent
BOARD02 = REPO / "boards" / "02-charlieplex-led"
PCB_NAME = "charlieplex_3x3_routed.kicad_pcb"


@pytest.fixture
def board(tmp_path: Path) -> Path:
    """Board 02 with a 0.15 mm spacing floor for unrelated spec checks."""
    shutil.copytree(BOARD02 / "output", tmp_path / "output")
    shutil.copy(BOARD02 / "project.kct", tmp_path / "project.kct")
    path = tmp_path / "output" / PCB_NAME
    _edit(path, ('min_space: "0.2mm"', 'min_space: "0.15mm"'))
    return path


def _edit(pcb_path: Path, *pairs: tuple[str, str]) -> None:
    kct = pcb_path.parent.parent / "project.kct"
    text = kct.read_text()
    for old, new in pairs:
        assert old in text, old
        text = text.replace(old, new)
    kct.write_text(text)


def _run(pcb_path: Path, mfr: str | None = None):
    return check_spec_conformance(PCB.load(str(pcb_path)), pcb_path, mfr)


def _ids(results, severity: str) -> list[str]:
    return sorted(v.rule_id for v in results.violations if v.severity == severity)


def test_unmodified_board_has_no_findings() -> None:
    clean = REPO / "boards/01-voltage-divider/output/voltage_divider_routed.kicad_pcb"
    assert _run(clean, "jlcpcb").violations == []


def test_mutation_yields_two_errors_and_trace_warning(board: Path) -> None:
    _edit(
        board,
        ('width: "50mm"', 'width: "20mm"'),
        ('height: "55mm"', 'height: "20mm"'),
        ("preferred: 2", "preferred: 6"),
        ('min_trace: "0.2mm"', 'min_trace: "0.5mm"'),
    )
    results = _run(board, "jlcpcb")
    assert _ids(results, "error") == [
        "spec_conformance_dimensions",
        "spec_conformance_layers",
    ]
    assert _ids(results, "warning") == ["spec_conformance_min_trace"]


def test_rotated_outline_is_not_a_mismatch(board: Path) -> None:
    _edit(board, ('width: "50mm"', 'width: "55mm"'), ('height: "55mm"', 'height: "50mm"'))
    assert _run(board, "jlcpcb").violations == []


def test_layers_max_exceeded(board: Path) -> None:
    _edit(board, ("preferred: 2", "preferred: 2\n      max: 1"))
    results = _run(board, "jlcpcb")
    assert _ids(results, "error") == ["spec_conformance_layers"]
    assert "max" in results.violations[0].message


def test_target_fab_mismatch_is_warning(board: Path) -> None:
    results = _run(board, "jlcpcb-tier1")
    assert _ids(results, "warning") == ["spec_conformance_target_fab"]
    assert _ids(results, "error") == []


def test_no_spec_is_skipped_and_silent(board: Path) -> None:
    (board.parent.parent / "project.kct").unlink()
    assert coverage_for("spec_conformance", board).status == "skipped:no_project_kct"
    assert _run(board).violations == []


def test_spec_without_mechanical_does_not_check_dimensions(board: Path) -> None:
    _edit(board, ('width: "50mm"', 'width: "1mm"'))
    kct = board.parent.parent / "project.kct"
    text = kct.read_text().replace("  mechanical:\n    dimensions:\n", "  _x:\n    dimensions:\n")
    kct.write_text(text)
    assert "spec_conformance_dimensions" not in _ids(_run(board, "jlcpcb"), "error")


def test_unknown_requirement_key_makes_coverage_unknown(board: Path) -> None:
    _edit(board, ("  compliance:", "  board_size: 50x55\n  compliance:"))
    status = coverage_for("spec_conformance", board).status
    assert status.startswith("unknown:unread_spec_keys:")
    assert "requirements.board_size" in status


def test_category_is_not_blocking() -> None:
    from kicad_tools.validate.coverage import BLOCKING_CATEGORIES

    assert "spec_conformance" not in BLOCKING_CATEGORIES
    assert coverage_for("spec_conformance", None).blocking is False


def test_fixture_dir_never_adopts_parent_board_spec(board: Path, tmp_path: Path) -> None:
    """Issue #7320: a regression fixture nested under a board folder with a
    different spec must not inherit the parent's project.kct."""
    # Parent spec demands a layer count the fixture does not have.
    _edit(board, ("preferred: 2", "preferred: 6"))
    assert _ids(_run(board, "jlcpcb"), "error") == ["spec_conformance_layers"]
    out = tmp_path / "regression-output"
    out.mkdir()
    pcb = out / PCB_NAME
    shutil.copy(board, pcb)
    assert coverage_for("spec_conformance", pcb).state == "skipped"
    assert _run(pcb, "jlcpcb").violations == []
    # With the fixture's own spec beside the PCB it is used.
    shutil.copy(tmp_path / "project.kct", out / "project.kct")
    assert coverage_for("spec_conformance", pcb).state != "skipped"
    assert _ids(_run(pcb, "jlcpcb"), "error") == ["spec_conformance_layers"]


def test_recipe_prepare_copies_fixture_spec(tmp_path: Path) -> None:
    import importlib.util

    helper_path = REPO / "scripts/ci/board_recipe_artifacts.py"
    spec = importlib.util.spec_from_file_location("board_recipe_artifacts", helper_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    fx = tmp_path / "regression-fixture"
    fx.mkdir()
    (fx / "project.kct").write_text("x")
    out = mod.recipe_output_dir(tmp_path, prepare=True)
    assert (out / "project.kct").read_text() == "x"


def test_sibling_revision_is_not_held_to_the_named_boards_spec(board: Path, tmp_path: Path) -> None:
    """Issue #9637: a sibling revision under the same project.kct is not the
    spec's board -- coverage is skipped with a reason and nothing is reported."""
    # Spec demands a layer count the board does not have, so the named board fails.
    _edit(board, ("preferred: 2", "preferred: 6"))
    assert _ids(_run(board, "jlcpcb"), "error") == ["spec_conformance_layers"]
    assert coverage_for("spec_conformance", board).state != "skipped"

    other = tmp_path / "output_rev_b"
    other.mkdir()
    pcb_b = other / PCB_NAME
    shutil.copy(board, pcb_b)
    cov = coverage_for("spec_conformance", pcb_b)
    assert cov.status == "skipped:board_not_spec_artifact"
    skipped = _run(pcb_b, "jlcpcb")
    assert skipped.violations == []
    assert skipped.rules_checked == 0
    assert skipped.rules_checked_by_rule == {}


def test_counts_only_comparisons_with_requirements_and_measurements(board: Path) -> None:
    """A passing check counts even when other declared rules lack inputs."""
    results = _run(board)
    assert results.rules_checked_by_rule["spec_conformance_dimensions"] == 1
    assert results.rules_checked_by_rule["spec_conformance_layers"] == 1
    assert results.rules_checked_by_rule["spec_conformance_min_trace"] == 1
    assert results.rules_checked_by_rule["spec_conformance_min_space"] == 1
    assert "spec_conformance_target_fab" not in results.rules_checked_by_rule
    assert results.rules_checked == sum(results.rules_checked_by_rule.values())

    no_spec_board = board.parent / "unrelated" / "copy" / board.name
    no_spec_board.parent.mkdir(parents=True)
    shutil.copy(board, no_spec_board)
    missing = _run(no_spec_board)
    assert missing.rules_checked == 0
    assert missing.rules_checked_by_rule == {}


def _spacing_board(tmp_path: Path, copper: str, floor: str | None = "0.20mm") -> Path:
    path = tmp_path / "spacing.kicad_pcb"
    (tmp_path / "project.kct").write_text(
        'kct_version: "1.0"\nproject:\n  name: spacing\n'
        "  artifacts:\n    pcb: spacing.kicad_pcb\n"
        + (f'requirements:\n  manufacturing:\n    min_space: "{floor}"\n' if floor else "")
    )
    path.write_text(
        f"""(kicad_pcb (version 20240108) (generator pcbnew)
        (layers (0 "F.Cu" signal) (2 "In1.Cu" power) (4 "In2.Cu" power)
                (31 "B.Cu" signal) (44 "Edge.Cuts" user))
        (net 0 "") (net 1 "HV") (net 2 "SIG")
        (gr_rect (start 100 100) (end 120 120) (stroke (width 0.1) (type default))
                 (fill none) (layer "Edge.Cuts"))
        {copper})"""
    )
    return path


_TRACK_PAIR = """
    (segment (start 103 105) (end 111 105) (width 0.2) (layer "F.Cu") (net 1))
    (segment (start 103 105.38) (end 111 105.38) (width 0.2) (layer "F.Cu") (net 2))
"""


@pytest.mark.parametrize("class_floor", [0.15, 0.30])
def test_project_copper_spacing_through_cli(tmp_path: Path, class_floor: float) -> None:
    from kicad_tools.cli.check_cmd import main
    from tests.router.test_authored_netclass_board import project

    path = _spacing_board(tmp_path, _TRACK_PAIR)
    settings = project("spacing")
    hv_class = next(c for c in settings["net_settings"]["classes"] if c["name"] == "HV")
    hv_class["clearance"] = class_floor
    path.with_suffix(".kicad_pro").write_text(json.dumps(settings))
    report_path = tmp_path / "report.json"
    main(
        [
            str(path),
            "--only",
            "spec_conformance,netclass_clearance_copper",
            "--mfr",
            "jlcpcb",
            "--allow-incomplete",
            "--format",
            "json",
            "--output",
            str(report_path),
        ]
    )
    findings = json.loads(report_path.read_text())["violations"]
    (gap,) = [v for v in findings if v["rule_id"] == "spec_conformance_min_space"]
    assert gap["severity"] == "warning"
    assert gap["actual_value"] == pytest.approx(0.18)
    assert gap["required_value"] == pytest.approx(0.20)
    assert gap["layer"] == "F.Cu" and set(gap["nets"]) == {"HV", "SIG"}
    assert len(gap["items"]) == 2 and all(gap["items"])
    x, y = gap["location"]
    assert 103 <= x <= 111 and 105 <= y <= 105.38
    assert "project.kct manufacturing.min_space" in gap["message"]
    class_findings = [v for v in findings if v["rule_id"] == "netclass_clearance_copper"]
    assert [v["required_value"] for v in class_findings] == ([0.30] if class_floor == 0.30 else [])
    assert coverage_for("spec_conformance", path).state == "checked"


@pytest.mark.parametrize("floor", [None, "invalid", "12V", "inf", "0mm", "-1mm", "0.15mm"])
def test_project_spacing_counts_only_a_usable_floor(tmp_path: Path, floor: str | None) -> None:
    results = _run(_spacing_board(tmp_path, _TRACK_PAIR, floor))
    assert not results.violations
    assert results.rules_checked_by_rule.get("spec_conformance_min_space", 0) == int(
        floor == "0.15mm"
    )


def test_project_spacing_measures_inner_layer_via_to_track(tmp_path: Path) -> None:
    path = _spacing_board(
        tmp_path,
        """
        (segment (start 103 105) (end 111 105) (width 0.2) (layer "In1.Cu") (net 1))
        (via (at 106 105.58) (size 0.60) (drill 0.3) (layers "F.Cu" "B.Cu") (net 2))
    """,
    )
    (gap,) = _run(path).violations
    assert gap.rule_id == "spec_conformance_min_space" and gap.layer == "In1.Cu"
    assert set(gap.nets) == {"HV", "SIG"}
    assert gap.actual_value == pytest.approx(0.18)


def test_project_spacing_excludes_manufacturer_pad_and_hole_floors(tmp_path: Path) -> None:
    from kicad_tools.validate.checker import DRCChecker
    from kicad_tools.validate.rules.clearance import ClearanceRule

    path = _spacing_board(
        tmp_path,
        """
        (footprint "Test:A" (layer "F.Cu") (at 104 106) (property "Reference" "A1")
            (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "HV")))
        (footprint "Test:B" (layer "F.Cu") (at 105.12 106) (property "Reference" "B1")
            (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 2 "SIG")))
        (footprint "Test:C" (layer "F.Cu") (at 110 110) (property "Reference" "C1")
            (pad "1" thru_hole circle (at 0 0) (size 0.8 0.8) (drill 0.6)
                 (layers "*.Cu" "*.Mask") (net 1 "HV")))
        (segment (start 108 110.64) (end 112 110.64) (width 0.20) (layer "F.Cu") (net 2))
    """,
        "0.10mm",
    )
    pcb = PCB.load(str(path))
    rules = replace(
        DRCChecker(pcb).design_rules,
        min_clearance_mm=0.10,
        min_smd_pad_clearance_mm=0.15,
        min_pth_hole_to_track_mm=0.50,
    )
    findings = ClearanceRule().check(pcb, rules).violations
    assert {v.rule_id for v in findings} >= {"clearance_pad_pad", "pth_hole_clearance"}
    assert check_spec_conformance(pcb, path).violations == []


@pytest.mark.parametrize("floor", ["0.2032 mm", "8mil", "0.008in"])
def test_project_spacing_uses_length_units(tmp_path: Path, floor: str) -> None:
    (gap,) = _run(_spacing_board(tmp_path, _TRACK_PAIR, floor)).violations
    assert gap.actual_value == pytest.approx(0.18)
    assert gap.required_value == pytest.approx(0.2032)


def test_project_spacing_excludes_unassigned_bridges_and_coverage_notes(tmp_path: Path) -> None:
    from kicad_tools.validate.checker import DRCChecker

    path = _spacing_board(
        tmp_path,
        """
        (footprint "Test:A" (layer "F.Cu") (at 103 105) (property "Reference" "A1")
            (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "HV")))
        (footprint "Test:B" (layer "F.Cu") (at 111 105) (property "Reference" "B1")
            (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 2 "SIG")))
        (segment (start 103 105) (end 111 105) (width 0.25) (layer "F.Cu") (net 0))
        (footprint "Test:C" (layer "F.Cu") (at 112 112) (property "Reference" "C1")
            (pad "1" smd custom (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "HV")
                (options (clearance outline) (anchor rect))
                (primitives (gr_rect (start 1 0) (end 2 0.9)
                                     (stroke (width 0.2) (type default)) (fill yes)))))
    """,
    )
    pcb = PCB.load(str(path))
    other_ids = {v.rule_id for v in DRCChecker(pcb).check_clearances().violations}
    assert other_ids >= {"clearance_net0_bridge", "clearance_incomplete"}
    assert check_spec_conformance(pcb, path).violations == []
