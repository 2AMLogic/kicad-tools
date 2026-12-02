"""``kct export`` must not write unmeetable/waived ampacity floors (#8612)."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest

from kicad_tools.export.manufacturing import (
    ManufacturingConfig,
    ManufacturingPackage,
    ManufacturingResult,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
BOARD_OUT = REPO_ROOT / "boards" / "05-bldc-motor-controller" / "output"
PCB_NAME = "bldc_controller_routed.kicad_pcb"


def _stage(tmp_path: Path) -> Path:
    for name in (PCB_NAME, "bldc_controller_routed.kicad_pro", "net_class_map.json"):
        shutil.copy(BOARD_OUT / name, tmp_path / name)
    return tmp_path / PCB_NAME


def _export(pcb: Path, **cfg) -> tuple[str, ManufacturingResult]:
    result = ManufacturingResult(output_dir=pcb.parent)
    ManufacturingPackage(pcb, config=ManufacturingConfig(**cfg))._write_drc_constraints(result)
    return pcb.with_suffix(".kicad_dru").read_text(encoding="utf-8"), result


def _amp(dru: str) -> str:
    return "\n".join(ManufacturingPackage._ampacity_block_text(dru))


def _waive(pcb: Path, net: str, rule: str = "ampacity") -> None:
    data = {
        "version": 2,
        "waivers": [{"rule": rule, "nets": [net], "reason": "wire reinforced", "issue": "x#1"}],
    }
    (pcb.parent / ".kct_waivers.json").write_text(json.dumps(data))


def test_unwaived_nets_keep_floors(tmp_path: Path) -> None:
    pcb = _stage(tmp_path)
    pcb.with_suffix(".kicad_dru").write_text("(version 1)\n")
    dru, result = _export(pcb)
    assert "Ampacity Min Width" in dru
    assert any("Export modified" in w and ".kicad_dru" in w for w in result.warnings)


def test_project_only_rewrite_reports_changed_settings(tmp_path: Path) -> None:
    pcb = _stage(tmp_path)
    _export(pcb)
    pro = pcb.with_suffix(".kicad_pro")
    data = json.loads(pro.read_text())
    data["board"]["design_settings"]["rule_severities"]["lib_footprint_mismatch"] = "warning"
    pro.write_text(json.dumps(data))

    _, changed = _export(pcb)
    assert any(
        f"Export modified {pro.name}" in w and f"`kicad-cli pcb drc` on {pcb.name}" in w
        for w in changed.warnings
    )
    assert not any("Export modified" in w and ".kicad_dru" in w for w in changed.warnings)
    _, unchanged = _export(pcb)
    assert not any("Export modified" in w for w in unchanged.warnings)


def test_project_line_ending_rewrite_is_reported(tmp_path: Path) -> None:
    pcb = _stage(tmp_path)
    _export(pcb)
    pro = pcb.with_suffix(".kicad_pro")
    pro.write_bytes(pro.read_bytes().replace(b"\n", b"\r\n"))

    _, result = _export(pcb)
    assert any(f"Export modified {pro.name}" in w for w in result.warnings)


def test_project_rewrite_reported_when_dru_write_fails(tmp_path: Path) -> None:
    pcb = _stage(tmp_path)
    _export(pcb)
    pro = pcb.with_suffix(".kicad_pro")
    dru = pcb.with_suffix(".kicad_dru")
    data = json.loads(pro.read_text())
    data["board"]["design_settings"]["rule_severities"]["lib_footprint_mismatch"] = "warning"
    pro.write_text(json.dumps(data))
    dru.chmod(0o444)
    try:
        if os.access(dru, os.W_OK):
            pytest.skip("read-only file is still writable (running as root)")
        _, result = _export(pcb)
    finally:
        dru.chmod(0o644)
    assert any("Could not write DRC constraints" in w for w in result.warnings)
    assert any(f"Export modified {pro.name}" in w for w in result.warnings)


@pytest.mark.parametrize(
    ("project", "valid_dru"),
    [
        ("authored", False),
        ("write_only", False),
        ("editor_replaces", False),
        ("editor_creates", False),
        ("editor_replaces", True),
        ("editor_replaces_read_only", True),
        ("editor_creates", True),
    ],
)
def test_rules_export_refusal_leaves_sidecars_intact(
    minimal_pcb: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch,
    project: str,
    valid_dru: bool,
) -> None:
    from kicad_tools.cli import main
    from kicad_tools.manufacturers import dru_generator

    pcb = minimal_pcb
    _export(pcb)
    pro, dru = pcb.with_suffix(".kicad_pro"), pcb.with_suffix(".kicad_dru")
    expected = b'{"text_variables": {"authored": "keep me"}}'
    pro.write_bytes(expected)
    if not valid_dru:
        dru.write_text(dru.read_text() + "; authored comment\n")
    dru_before = dru.read_bytes()

    if project.startswith("editor_"):
        if project == "editor_creates":
            pro.unlink()
        expected = b'{"text_variables": {"editor": "newer save"}}'
        editor_save = pcb.parent / "editor-save.tmp"
        editor_save.write_bytes(expected)
        if project == "editor_replaces_read_only":
            editor_save.chmod(0o444)
        merge = dru_generator.merge_dru_floors

        def save_then_merge(*args, **kwargs):
            editor_save.replace(pro)
            return merge(*args, **kwargs)

        monkeypatch.setattr(dru_generator, "merge_dru_floors", save_then_merge)

    try:
        if project == "write_only":
            pro.chmod(0o200)
            if os.access(pro, os.R_OK):
                pytest.skip("write-only file is still readable")
        rc = main(
            [
                "export",
                str(pcb),
                "--mfr",
                "jlcpcb",
                "--no-silk-fix",
                "--bom-source",
                "pcb",
                "--output",
                str(pcb.parent / "out"),
            ]
        )
    finally:
        if project == "write_only":
            pro.chmod(0o644)
    captured = capsys.readouterr()
    assert rc == 1
    if valid_dru:
        assert f"{pro.name} changed while rendering DRC constraints" in captured.err
    else:
        assert dru.name in captured.err and "';' comment" in captured.err
    assert "Export modified" not in captured.out + captured.err
    assert pro.read_bytes() == expected
    assert dru.read_bytes() == dru_before


def test_unreadable_project_replacement_is_reported(tmp_path: Path) -> None:
    pcb = _stage(tmp_path)
    pro = pcb.with_suffix(".kicad_pro")
    pro.write_text("{}")
    pro.chmod(0o200)
    try:
        if os.access(pro, os.R_OK):
            pytest.skip("write-only file is still readable (running as root)")
        _, result = _export(pcb)
    finally:
        pro.chmod(0o644)
    assert any(
        f"Export replaced {pro.name}" in w and "could not be read" in w for w in result.warnings
    )


def test_waived_net_gets_no_rule(tmp_path: Path) -> None:
    pcb = _stage(tmp_path)
    baseline, _ = _export(pcb)
    assert "A.NetName == 'VIN'" in _amp(baseline)
    pcb.with_suffix(".kicad_dru").unlink()
    _waive(pcb, "VIN")
    dru, _ = _export(pcb)
    assert "A.NetName == 'VIN'" not in _amp(dru)
    assert "A.NetName == 'VM'" in _amp(dru)


def test_malformed_waivers_keep_floors(tmp_path: Path) -> None:
    pcb = _stage(tmp_path)
    (tmp_path / ".kct_waivers.json").write_text("{nope")
    dru, result = _export(pcb)
    assert "A.NetName == 'VIN'" in _amp(dru)
    assert any("waivers sidecar" in w for w in result.warnings)


def test_no_ampacity_rules_flag(tmp_path: Path) -> None:
    dru, _ = _export(_stage(tmp_path), emit_ampacity_rules=False)
    assert "Ampacity Min Width" not in dru


def test_no_ampacity_rules_reaches_config_via_cli_builder(tmp_path: Path) -> None:
    from kicad_tools.cli.export_cmd import build_manufacturing_config, build_parser

    args = build_parser().parse_args(["board.kicad_pcb", "--no-ampacity-rules"])
    cfg = build_manufacturing_config(
        output_dir=tmp_path,
        emit_ampacity_rules=not getattr(args, "no_ampacity_rules", False),
    )
    assert cfg.emit_ampacity_rules is False
    assert build_manufacturing_config(output_dir=tmp_path).emit_ampacity_rules is True


def test_designer_clearance_rule_skips_ampacity(tmp_path: Path) -> None:
    pcb = _stage(tmp_path)
    pcb.with_suffix(".kicad_dru").write_text(
        "(version 1)\n"
        '(rule "Reviewed clearance - HV"\n'
        "  (condition \"A.NetName == 'VM'\")\n"
        "  (constraint clearance (min 0.5mm)))\n"
    )
    dru, result = _export(pcb)
    assert "Ampacity Min Width" not in dru
    assert "Reviewed clearance - HV" in dru
    assert any("designer's own clearance" in w for w in result.warnings)


def test_oversize_minimum_skipped_with_warning(tmp_path: Path) -> None:
    pcb = _stage(tmp_path)
    data = json.loads((tmp_path / "net_class_map.json").read_text())
    data["VM"]["target_ampacity"] = 2000.0
    (tmp_path / "net_class_map.json").write_text(json.dumps(data))
    dru, result = _export(pcb)
    assert "2000A" not in dru
    assert any("can never be met" in w and "2000A" in w for w in result.warnings)
    assert "Ampacity Min Width" in dru  # the 0.5 A nets are still floored
