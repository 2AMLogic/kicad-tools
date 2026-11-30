"""Regression tests for ``kct optimize-traces`` vs conditional ``.kicad_dru`` clearances (Issue #10980)."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from kicad_tools.cli.optimize_cmd import _build_collision_checker, main
from kicad_tools.router.optimizer.pcb import parse_segments

_PROJECT_JSON = json.dumps(
    {
        "board": {"design_settings": {"rules": {"min_clearance": 0.15}}},
        "net_settings": {
            "classes": [{"name": "Default", "clearance": 0.20}],
            "meta": {"version": 3},
        },
    }
)


def _staircase_pcb(*, block_alt_elbow: bool = True, include_unrelated_pair: bool = False) -> str:
    """Build the #10963 / #10980 back-layer staircase fixture.

    ``/SCAP_POS`` runs (144.60, 75.40) -> (144.60, 76.80) -> (135.80, 85.60)
    -> (135.80, 97.20) on ``B.Cu`` (width 0.25 mm).  Compressing through the
    diagonal-first vertex (135.80, 84.20) brings the trace to 1.2599 mm from
    ``/V_BANK_POS_SENSE`` at (139.50, 78.10)-(139.50, 78.40) (width 0.20 mm),
    which clears the 0.20 mm ``Default`` class but violates a 2.05 mm
    conditional ``.kicad_dru`` rule.
    """
    guard_copper = ""
    if block_alt_elbow:
        # Blocks the orthogonal-first (144.60, 88.40) elbow at 0.095 mm (< 0.20 mm
        # Default) while sitting > 5 mm clear of the (135.80, 84.20) shortcut.
        guard_copper = """
  (footprint "R_0603" (layer "B.Cu") (uuid "fp-guard-1") (at 144.28 84.50)
    (property "Reference" "R9" (at 0 -1.5) (layer "B.SilkS") (uuid "r9"))
    (property "Value" "1k" (at 0 1.5) (layer "B.Fab") (uuid "v9"))
    (pad "1" smd rect (at 0 0) (size 0.2 0.2) (layers "B.Cu" "B.Mask") (net 5 "/GUARD")))
  (footprint "R_0603" (layer "B.Cu") (uuid "fp-guard-2") (at 144.28 85.50)
    (property "Reference" "R10" (at 0 -1.5) (layer "B.SilkS") (uuid "r10"))
    (property "Value" "1k" (at 0 1.5) (layer "B.Fab") (uuid "v10"))
    (pad "1" smd rect (at 0 0) (size 0.2 0.2) (layers "B.Cu" "B.Mask") (net 5 "/GUARD")))
  (segment (start 144.28 84.50) (end 144.28 85.50) (width 0.20) (layer "B.Cu") (net 5) (uuid "sg1"))
"""

    unrelated_copper = ""
    if include_unrelated_pair:
        # Mirror staircase on F.Cu for /UNREL_A next to /UNREL_B (~1.13 mm gap
        # on the diagonal-first (150.00, 80.40) shortcut, with the opposite
        # (155.00, 85.00) elbow blocked by /GUARD at 0.095 mm).
        unrelated_copper = """
  (footprint "R_0603" (layer "F.Cu") (uuid "fp-u1") (at 155.00 75.40)
    (property "Reference" "R5" (at 0 -1.5) (layer "F.SilkS") (uuid "r5"))
    (property "Value" "1k" (at 0 1.5) (layer "F.Fab") (uuid "v5"))
    (pad "1" smd rect (at 0 0) (size 0.6 0.6) (layers "F.Cu" "F.Mask") (net 3 "/UNREL_A")))
  (footprint "R_0603" (layer "F.Cu") (uuid "fp-u2") (at 150.00 90.00)
    (property "Reference" "R6" (at 0 -1.5) (layer "F.SilkS") (uuid "r6"))
    (property "Value" "1k" (at 0 1.5) (layer "F.Fab") (uuid "v6"))
    (pad "1" smd rect (at 0 0) (size 0.6 0.6) (layers "F.Cu" "F.Mask") (net 3 "/UNREL_A")))
  (footprint "R_0603" (layer "F.Cu") (uuid "fp-u3") (at 151.00 78.10)
    (property "Reference" "R7" (at 0 -1.5) (layer "F.SilkS") (uuid "r7"))
    (property "Value" "1k" (at 0 1.5) (layer "F.Fab") (uuid "v7"))
    (pad "1" smd rect (at 0 0) (size 0.3 0.3) (layers "F.Cu" "F.Mask") (net 4 "/UNREL_B")))
  (footprint "R_0603" (layer "F.Cu") (uuid "fp-u4") (at 151.00 78.40)
    (property "Reference" "R8" (at 0 -1.5) (layer "F.SilkS") (uuid "r8"))
    (property "Value" "1k" (at 0 1.5) (layer "F.Fab") (uuid "v8"))
    (pad "1" smd rect (at 0 0) (size 0.3 0.3) (layers "F.Cu" "F.Mask") (net 4 "/UNREL_B")))
  (footprint "R_0603" (layer "F.Cu") (uuid "fp-ug1") (at 154.68 83.00)
    (property "Reference" "R11" (at 0 -1.5) (layer "F.SilkS") (uuid "r11"))
    (property "Value" "1k" (at 0 1.5) (layer "F.Fab") (uuid "v11"))
    (pad "1" smd rect (at 0 0) (size 0.2 0.2) (layers "F.Cu" "F.Mask") (net 5 "/GUARD")))
  (footprint "R_0603" (layer "F.Cu") (uuid "fp-ug2") (at 154.68 84.00)
    (property "Reference" "R12" (at 0 -1.5) (layer "F.SilkS") (uuid "r12"))
    (property "Value" "1k" (at 0 1.5) (layer "F.Fab") (uuid "v12"))
    (pad "1" smd rect (at 0 0) (size 0.2 0.2) (layers "F.Cu" "F.Mask") (net 5 "/GUARD")))
  (segment (start 155.00 75.40) (end 155.00 76.80) (width 0.25) (layer "F.Cu") (net 3) (uuid "u1"))
  (segment (start 155.00 76.80) (end 150.00 81.80) (width 0.25) (layer "F.Cu") (net 3) (uuid "u2"))
  (segment (start 150.00 81.80) (end 150.00 90.00) (width 0.25) (layer "F.Cu") (net 3) (uuid "u3"))
  (segment (start 151.00 78.10) (end 151.00 78.40) (width 0.20) (layer "F.Cu") (net 4) (uuid "u4"))
  (segment (start 154.68 83.00) (end 154.68 84.00) (width 0.20) (layer "F.Cu") (net 5) (uuid "ug"))
"""

    return f"""\
(kicad_pcb
  (version 20240108)
  (generator "test")
  (generator_version "8.0")
  (general (thickness 1.6) (legacy_teardrops no))
  (paper "A4")
  (layers
    (0 "F.Cu" signal)
    (31 "B.Cu" signal)
    (44 "Edge.Cuts" user)
  )
  (setup (pad_to_mask_clearance 0))
  (net 0 "")
  (net 1 "/SCAP_POS")
  (net 2 "/V_BANK_POS_SENSE")
  (net 3 "/UNREL_A")
  (net 4 "/UNREL_B")
  (net 5 "/GUARD")
  (gr_rect (start 120 65) (end 170 105)
    (stroke (width 0.1) (type default)) (fill none) (layer "Edge.Cuts") (uuid "edge-1"))
  (footprint "R_0603" (layer "B.Cu") (uuid "fp-1") (at 144.60 75.40)
    (property "Reference" "R1" (at 0 -1.5) (layer "B.SilkS") (uuid "r1"))
    (property "Value" "1k" (at 0 1.5) (layer "B.Fab") (uuid "v1"))
    (pad "1" smd rect (at 0 0) (size 0.6 0.6) (layers "B.Cu" "B.Mask") (net 1 "/SCAP_POS")))
  (footprint "R_0603" (layer "B.Cu") (uuid "fp-2") (at 135.80 97.20)
    (property "Reference" "R2" (at 0 -1.5) (layer "B.SilkS") (uuid "r2"))
    (property "Value" "1k" (at 0 1.5) (layer "B.Fab") (uuid "v2"))
    (pad "1" smd rect (at 0 0) (size 0.6 0.6) (layers "B.Cu" "B.Mask") (net 1 "/SCAP_POS")))
  (footprint "R_0603" (layer "B.Cu") (uuid "fp-3") (at 139.50 78.10)
    (property "Reference" "R3" (at 0 -1.5) (layer "B.SilkS") (uuid "r3"))
    (property "Value" "1k" (at 0 1.5) (layer "B.Fab") (uuid "v3"))
    (pad "1" smd rect (at 0 0) (size 0.3 0.3) (layers "B.Cu" "B.Mask") (net 2 "/V_BANK_POS_SENSE")))
  (footprint "R_0603" (layer "B.Cu") (uuid "fp-4") (at 139.50 78.40)
    (property "Reference" "R4" (at 0 -1.5) (layer "B.SilkS") (uuid "r4"))
    (property "Value" "1k" (at 0 1.5) (layer "B.Fab") (uuid "v4"))
    (pad "1" smd rect (at 0 0) (size 0.3 0.3) (layers "B.Cu" "B.Mask") (net 2 "/V_BANK_POS_SENSE")))
  (segment (start 144.60 75.40) (end 144.60 76.80) (width 0.25) (layer "B.Cu") (net 1) (uuid "s1"))
  (segment (start 144.60 76.80) (end 135.80 85.60) (width 0.25) (layer "B.Cu") (net 1) (uuid "s2"))
  (segment (start 135.80 85.60) (end 135.80 97.20) (width 0.25) (layer "B.Cu") (net 1) (uuid "s3"))
  (segment (start 139.50 78.10) (end 139.50 78.40) (width 0.20) (layer "B.Cu") (net 2) (uuid "s4"))
  {guard_copper}
  {unrelated_copper}
)
"""


_JOG_PCB = """\
(kicad_pcb
  (version 20240108)
  (generator "test")
  (generator_version "8.0")
  (general (thickness 1.6) (legacy_teardrops no))
  (paper "A4")
  (layers
    (0 "F.Cu" signal)
    (31 "B.Cu" signal)
    (44 "Edge.Cuts" user)
  )
  (setup (pad_to_mask_clearance 0))
  (net 0 "")
  (net 1 "SIG")
  (net 2 "OTHER")
  (gr_rect (start 90 40) (end 130 65)
    (stroke (width 0.1) (type default)) (fill none) (layer "Edge.Cuts") (uuid "edge-j"))
  (footprint "R_0603" (layer "F.Cu") (uuid "fp-j1") (at 100.0 50.0)
    (property "Reference" "R1" (at 0 -1.5) (layer "F.SilkS") (uuid "rj1"))
    (property "Value" "1k" (at 0 1.5) (layer "F.Fab") (uuid "vj1"))
    (pad "1" smd rect (at 0 0) (size 0.6 0.6) (layers "F.Cu" "F.Mask") (net 1 "SIG")))
  (footprint "R_0603" (layer "F.Cu") (uuid "fp-j2") (at 114.0 54.0)
    (property "Reference" "R2" (at 0 -1.5) (layer "F.SilkS") (uuid "rj2"))
    (property "Value" "1k" (at 0 1.5) (layer "F.Fab") (uuid "vj2"))
    (pad "1" smd rect (at 0 0) (size 0.6 0.6) (layers "F.Cu" "F.Mask") (net 1 "SIG")))
  (footprint "R_0603" (layer "F.Cu") (uuid "fp-j3") (at 108.0 49.3)
    (property "Reference" "R3" (at 0 -1.5) (layer "F.SilkS") (uuid "rj3"))
    (property "Value" "1k" (at 0 1.5) (layer "F.Fab") (uuid "vj3"))
    (pad "1" smd rect (at 0 0) (size 0.3 0.3) (layers "F.Cu" "F.Mask") (net 2 "OTHER")))
  (footprint "R_0603" (layer "F.Cu") (uuid "fp-j4") (at 110.0 49.3)
    (property "Reference" "R4" (at 0 -1.5) (layer "F.SilkS") (uuid "rj4"))
    (property "Value" "1k" (at 0 1.5) (layer "F.Fab") (uuid "vj4"))
    (pad "1" smd rect (at 0 0) (size 0.3 0.3) (layers "F.Cu" "F.Mask") (net 2 "OTHER")))
  (segment (start 100.0 50.0) (end 105.0 50.0) (width 0.25) (layer "F.Cu") (net 1) (uuid "j1"))
  (segment (start 105.0 50.0) (end 105.0 50.4) (width 0.25) (layer "F.Cu") (net 1) (uuid "j2"))
  (segment (start 105.0 50.4) (end 114.0 50.4) (width 0.25) (layer "F.Cu") (net 1) (uuid "j3"))
  (segment (start 114.0 50.4) (end 114.0 54.0) (width 0.25) (layer "F.Cu") (net 1) (uuid "j4"))
  (segment (start 108.0 49.3) (end 110.0 49.3) (width 0.25) (layer "F.Cu") (net 2) (uuid "jo1"))
)
"""


def _coords(pcb_path: Path, net_name: str) -> list[tuple[float, float, float, float]]:
    segs = parse_segments(pcb_path.read_text(encoding="utf-8")).get(net_name, [])
    return [(round(s.x1, 2), round(s.y1, 2), round(s.x2, 2), round(s.y2, 2)) for s in segs]


def test_no_dru_compresses_staircase_and_leaves_checker_unwrapped(tmp_path: Path):
    """Control: with no .kicad_dru, behaviour is unchanged and the staircase compresses."""
    pcb = tmp_path / "b.kicad_pcb"
    pcb.write_text(_staircase_pcb())
    (tmp_path / "b.kicad_pro").write_text(_PROJECT_JSON)

    _router, checker = _build_collision_checker(pcb)
    from kicad_tools.router.optimizer.trace import BoardRulesCollisionChecker

    assert not isinstance(checker, BoardRulesCollisionChecker)

    out = tmp_path / "out.kicad_pcb"
    assert main([str(pcb), "-o", str(out), "--quiet"]) == 0
    assert len(_coords(out, "/SCAP_POS")) == 2
    assert any(
        135.80 in (x1, x2) and 84.20 in (y1, y2) for x1, y1, x2, y2 in _coords(out, "/SCAP_POS")
    )


@pytest.mark.parametrize(
    ("layer_clause", "condition", "constraint", "should_compress"),
    [
        (
            "",
            "A.NetName == '/SCAP_POS' && B.NetName == '/V_BANK_POS_SENSE'",
            "clearance",
            False,
        ),
        (
            "",
            "A.NetName == '/V_BANK_POS_SENSE' && B.NetName == '/SCAP_POS'",
            "clearance",
            False,
        ),
        (
            "",
            "A.NetName == '/SCAP_POS' && B.NetName == '/V_BANK_POS_SENSE'",
            "physical_clearance",
            False,
        ),
        (
            "",
            "A.Type == 'Via' || (A.NetName == '/SCAP_POS' && B.NetName == '/V_BANK_POS_SENSE')",
            "clearance",
            False,
        ),
        (
            '(layer "B.Cu")',
            "A.NetName == '/SCAP_POS' && B.NetName == '/V_BANK_POS_SENSE'",
            "clearance",
            False,
        ),
        (
            '(layer "F.Cu")',
            "A.NetName == '/SCAP_POS' && B.NetName == '/V_BANK_POS_SENSE'",
            "clearance",
            True,
        ),
        (
            "",
            "A.NetName == '/SCAP_POS' && B.NetName == '/UNREL_A'",
            "clearance",
            True,
        ),
    ],
)
def test_staircase_compression_respects_conditional_dru_rules(
    tmp_path: Path,
    layer_clause: str,
    condition: str,
    constraint: str,
    should_compress: bool,
):
    pcb = tmp_path / "b.kicad_pcb"
    pcb.write_text(_staircase_pcb())
    (tmp_path / "b.kicad_pro").write_text(_PROJECT_JSON)
    (tmp_path / "b.kicad_dru").write_text(
        f"""(version 1)
(rule "bank feedback" {layer_clause}
  (condition "{condition}")
  (constraint {constraint} (min 2.05mm)))
"""
    )

    out = tmp_path / "out.kicad_pcb"
    assert main([str(pcb), "-o", str(out), "--quiet"]) == 0
    scap = _coords(out, "/SCAP_POS")
    if should_compress:
        assert len(scap) == 2
    else:
        assert len(scap) == 3
        assert not any(135.80 in (x1, x2) and 84.20 in (y1, y2) for x1, y1, x2, y2 in scap)


def test_conditional_dru_rule_keeps_unaffected_pair_and_legal_alternative(tmp_path: Path):
    """Per-pair evaluation: an unaffected net pair on the same board still compresses,
    and a legal alternative bend on the constrained net is still accepted."""
    pcb = tmp_path / "b.kicad_pcb"
    pcb.write_text(_staircase_pcb(block_alt_elbow=False, include_unrelated_pair=True))
    (tmp_path / "b.kicad_pro").write_text(_PROJECT_JSON)
    (tmp_path / "b.kicad_dru").write_text(
        """(version 1)
(rule "bank feedback"
  (condition "A.NetName == '/SCAP_POS' && B.NetName == '/V_BANK_POS_SENSE'")
  (constraint clearance (min 2.05mm)))
"""
    )

    out = tmp_path / "out.kicad_pcb"
    assert main([str(pcb), "-o", str(out), "--quiet"]) == 0

    scap = _coords(out, "/SCAP_POS")
    # Unsafe (135.80, 84.20) shortcut is rejected; legal (144.60, 88.40) elbow is kept.
    assert len(scap) == 2
    assert not any(135.80 in (x1, x2) and 84.20 in (y1, y2) for x1, y1, x2, y2 in scap)
    assert any(144.60 in (x1, x2) and 88.40 in (y1, y2) for x1, y1, x2, y2 in scap)

    # Unaffected pair /UNREL_A vs /UNREL_B (~1.13 mm gap, Default 0.20 mm) still compresses.
    unrel = _coords(out, "/UNREL_A")
    assert len(unrel) == 2
    assert any(150.00 in (x1, x2) and 80.40 in (y1, y2) for x1, y1, x2, y2 in unrel)


@pytest.mark.parametrize(
    ("constraint", "net_b", "should_remove_jog"),
    [
        ("clearance", "OTHER", False),
        ("physical_clearance", "OTHER", False),
        ("clearance", "UNRELATED", True),
    ],
)
def test_remove_jogs_respects_conditional_dru_rules(
    tmp_path: Path,
    constraint: str,
    net_b: str,
    should_remove_jog: bool,
):
    pcb = tmp_path / "jog.kicad_pcb"
    pcb.write_text(_JOG_PCB)
    (tmp_path / "jog.kicad_pro").write_text(_PROJECT_JSON)
    (tmp_path / "jog.kicad_dru").write_text(
        f"""(version 1)
(rule "jog clearance"
  (condition "A.NetName == 'SIG' && B.NetName == '{net_b}'")
  (constraint {constraint} (min 0.80mm)))
"""
    )

    out = tmp_path / "out.kicad_pcb"
    rc = main(
        [
            str(pcb),
            "--no-staircase",
            "--no-detour",
            "--no-45",
            "--no-pull-tight",
            "--no-zigzag",
            "-o",
            str(out),
            "--quiet",
        ]
    )
    assert rc == 0
    sig = _coords(out, "SIG")
    if should_remove_jog:
        assert len(sig) == 2
    else:
        assert len(sig) == 4


def test_undecided_condition_is_conservative(tmp_path: Path):
    """An undecided DRU condition (e.g. area membership) conservatively rejects the shortcut."""
    pcb = tmp_path / "b.kicad_pcb"
    pcb.write_text(_staircase_pcb())
    (tmp_path / "b.kicad_pro").write_text(_PROJECT_JSON)
    (tmp_path / "b.kicad_dru").write_text(
        """(version 1)
(rule "hv zone"
  (condition "A.intersectsArea('HV_REGION')")
  (constraint clearance (min 2.05mm)))
"""
    )

    out = tmp_path / "out.kicad_pcb"
    assert main([str(pcb), "-o", str(out), "--quiet"]) == 0
    assert len(_coords(out, "/SCAP_POS")) == 3


_MALFORMED_DRU = '(version 1)\n(rule "broken" (condition "A.NetName ==\n'


def _forbid_zone_refill(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail the test if optimize-traces reaches the post-write kicad-cli refill."""
    from kicad_tools.cli import optimize_cmd

    def _unexpected(*_args, **_kwargs):
        raise AssertionError("kicad-cli zone refill must not run when .kicad_dru is refused")

    monkeypatch.setattr(optimize_cmd, "_refill_written_board", _unexpected)


def _write_board_with_dru(tmp_path: Path, dru_text: str) -> tuple[Path, Path, str]:
    pcb = tmp_path / "b.kicad_pcb"
    original = _staircase_pcb()
    pcb.write_text(original)
    (tmp_path / "b.kicad_pro").write_text(_PROJECT_JSON)
    dru = tmp_path / "b.kicad_dru"
    dru.write_text(dru_text)
    return pcb, dru, original


@pytest.mark.parametrize("verbosity", [[], ["--verbose"], ["--quiet"]])
def test_malformed_dru_fails_closed(tmp_path: Path, capsys, monkeypatch, verbosity: list[str]):
    """When .kicad_dru fails to parse, optimize-traces refuses with a diagnostic
    naming the file and the reason, writes nothing, and exits 1 (Issue #11053)."""
    _forbid_zone_refill(monkeypatch)
    pcb, dru, original = _write_board_with_dru(tmp_path, _MALFORMED_DRU)

    out = tmp_path / "out.kicad_pcb"
    assert main([str(pcb), "-o", str(out), *verbosity]) == 1
    assert not out.exists()
    assert not (tmp_path / "out.kicad_dru").exists()
    assert not (tmp_path / "out.kicad_pro").exists()
    assert pcb.read_text(encoding="utf-8") == original

    err = capsys.readouterr().err
    error_lines = [ln for ln in err.splitlines() if ln.startswith("Error: ")]
    assert len(error_lines) == 1, err
    assert str(dru) in error_lines[0]
    assert "does not parse" in error_lines[0]
    # The route-auto netclass fallback does not apply: optimize-traces refused to run.
    assert "route-auto" not in err
    assert "falls back" not in err


def test_malformed_dru_json_mode_emits_error_document(tmp_path: Path, capsys, monkeypatch):
    """--format json prints exactly one error document on stdout and exits 1."""
    _forbid_zone_refill(monkeypatch)
    pcb, dru, _original = _write_board_with_dru(tmp_path, _MALFORMED_DRU)

    out = tmp_path / "out.kicad_pcb"
    assert main([str(pcb), "-o", str(out), "--format", "json"]) == 1
    assert not out.exists()

    captured = capsys.readouterr()
    doc = json.loads(captured.out)
    assert doc["command"] == "optimize-traces"
    assert doc["pcb"] == str(pcb)
    assert doc["saved"] is False
    assert doc["success"] is False
    assert str(dru) in doc["error"]
    assert "does not parse" in doc["error"]
    assert "route-auto" not in doc["error"]


def test_malformed_dru_via_project_flag_names_that_dru(tmp_path: Path, capsys, monkeypatch):
    """--project pointing at another directory reports that directory's .kicad_dru path."""
    _forbid_zone_refill(monkeypatch)
    board_dir = tmp_path / "board"
    board_dir.mkdir()
    pcb = board_dir / "b.kicad_pcb"
    pcb.write_text(_staircase_pcb())

    proj_dir = tmp_path / "project"
    proj_dir.mkdir()
    pro = proj_dir / "custom.kicad_pro"
    pro.write_text(_PROJECT_JSON)
    (proj_dir / "custom.kicad_dru").write_text(_MALFORMED_DRU)

    out = board_dir / "out.kicad_pcb"
    assert main([str(pcb), "--project", str(pro), "-o", str(out), "--quiet"]) == 1
    assert not out.exists()

    err = capsys.readouterr().err
    assert str(proj_dir / "custom.kicad_dru") in err
    assert "does not parse" in err


@pytest.mark.parametrize(
    ("dru_text", "reason_fragment"),
    [
        (
            '(version 1)\n(rule "odd" (condition "A.NetName == \'X\'")\n'
            "  (constraint teleport_distance (min 1mm)))\n",
            "rule 'odd' has an unknown constraint 'teleport_distance'",
        ),
        (
            '(version 1)\n(rule "odd" (condition "A.NetName == \'X\'")\n'
            "  (constraint clearance (min 1mm)) (severity zappy))\n",
            "rule 'odd' has an unknown severity 'zappy'",
        ),
    ],
)
def test_unknown_dru_constraint_or_severity_refuses(
    tmp_path: Path, capsys, monkeypatch, dru_text: str, reason_fragment: str
):
    """A .kicad_dru kicad-cli would discard whole is refused, naming the offending rule."""
    _forbid_zone_refill(monkeypatch)
    pcb, dru, _original = _write_board_with_dru(tmp_path, dru_text)

    out = tmp_path / "out.kicad_pcb"
    assert main([str(pcb), "-o", str(out), "--quiet"]) == 1
    assert not out.exists()

    err = capsys.readouterr().err
    assert str(dru) in err
    assert reason_fragment in err


def test_malformed_dru_dry_run_refuses(tmp_path: Path, capsys, monkeypatch):
    """--dry-run does not bypass the refusal: exit 1 with the same diagnostic."""
    _forbid_zone_refill(monkeypatch)
    pcb, dru, _original = _write_board_with_dru(tmp_path, _MALFORMED_DRU)

    assert main([str(pcb), "--dry-run", "--quiet"]) == 1
    err = capsys.readouterr().err
    assert str(dru) in err
    assert "does not parse" in err


def test_malformed_dru_in_place_leaves_input_unchanged(tmp_path: Path, capsys, monkeypatch):
    """An in-place invocation (no -o) leaves the input board byte-for-byte unchanged."""
    _forbid_zone_refill(monkeypatch)
    pcb, dru, original = _write_board_with_dru(tmp_path, _MALFORMED_DRU)

    assert main([str(pcb), "--quiet"]) == 1
    assert pcb.read_text(encoding="utf-8") == original
    assert str(dru) in capsys.readouterr().err


def test_project_flag_honours_non_sibling_dru(tmp_path: Path):
    """--project pointing at another directory loads its sibling .kicad_dru."""
    board_dir = tmp_path / "board"
    board_dir.mkdir()
    pcb = board_dir / "b.kicad_pcb"
    pcb.write_text(_staircase_pcb())

    proj_dir = tmp_path / "project"
    proj_dir.mkdir()
    pro = proj_dir / "custom.kicad_pro"
    pro.write_text(_PROJECT_JSON)
    (proj_dir / "custom.kicad_dru").write_text(
        """(version 1)
(rule "bank feedback"
  (condition "A.NetName == '/SCAP_POS' && B.NetName == '/V_BANK_POS_SENSE'")
  (constraint clearance (min 2.05mm)))
"""
    )

    out = board_dir / "out.kicad_pcb"
    assert main([str(pcb), "--project", str(pro), "-o", str(out), "--quiet"]) == 0
    assert len(_coords(out, "/SCAP_POS")) == 3


def test_foreign_via_and_footprint_pad_conditional_rules(tmp_path: Path):
    """Conditional .kicad_dru rules also gate rewrites against foreign vias and pads."""
    via_pcb = tmp_path / "via_board.kicad_pcb"
    via_pcb.write_text(
        _staircase_pcb().replace(
            '(segment (start 139.50 78.10) (end 139.50 78.40) (width 0.20) (layer "B.Cu") (net 2) (uuid "s4"))',
            '(via (at 139.50 78.40) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 2) (uuid "v-sense"))',
        )
    )
    (tmp_path / "via_board.kicad_pro").write_text(_PROJECT_JSON)
    (tmp_path / "via_board.kicad_dru").write_text(
        """(version 1)
(rule "via sense clearance"
  (condition "A.NetName == '/SCAP_POS' && B.NetName == '/V_BANK_POS_SENSE'")
  (constraint physical_clearance (min 2.05mm)))
"""
    )
    via_out = tmp_path / "via_out.kicad_pcb"
    assert main([str(via_pcb), "-o", str(via_out), "--quiet"]) == 0
    assert len(_coords(via_out, "/SCAP_POS")) == 3

    pad_pcb = tmp_path / "pad_board.kicad_pcb"
    pad_pcb.write_text(_staircase_pcb())
    (tmp_path / "pad_board.kicad_pro").write_text(_PROJECT_JSON)
    (tmp_path / "pad_board.kicad_dru").write_text(
        """(version 1)
(rule "footprint clearance"
  (condition "A.memberOfFootprint('R4') || B.memberOfFootprint('R4')")
  (constraint clearance (min 2.05mm)))
"""
    )
    pad_out = tmp_path / "pad_out.kicad_pcb"
    assert main([str(pad_pcb), "-o", str(pad_out), "--quiet"]) == 0
    assert len(_coords(pad_out, "/SCAP_POS")) == 3


def test_trace_optimizer_direct_board_rules_integration(tmp_path: Path):
    """TraceOptimizer(..., board_rules=...) composes BoardClearanceRules and fails closed on dru_error."""
    from kicad_tools.router.board_clearance_rules import BoardClearanceRules
    from kicad_tools.router.io import load_pcb_for_routing
    from kicad_tools.router.layers import Layer
    from kicad_tools.router.optimizer import (
        OptimizationConfig,
        TraceOptimizer,
        make_collision_checker,
    )
    from kicad_tools.router.primitives import Segment

    pcb = tmp_path / "direct.kicad_pcb"
    pcb.write_text(_staircase_pcb())
    (tmp_path / "direct.kicad_pro").write_text(_PROJECT_JSON)
    (tmp_path / "direct.kicad_dru").write_text(
        """(version 1)
(rule "bank feedback"
  (condition "A.NetName == '/SCAP_POS' && B.NetName == '/V_BANK_POS_SENSE'")
  (constraint physical_clearance (min 2.05mm)))
"""
    )

    router, _ = load_pcb_for_routing(
        str(pcb),
        router_class_floors=False,
        validate_drc=False,
        load_existing_routes=True,
        mark_plane_zones=False,
    )
    base_checker = make_collision_checker(router.grid)
    staircase = [
        Segment(144.60, 75.40, 144.60, 76.80, 0.25, Layer.B_CU, 1, "/SCAP_POS"),
        Segment(144.60, 76.80, 135.80, 85.60, 0.25, Layer.B_CU, 1, "/SCAP_POS"),
        Segment(135.80, 85.60, 135.80, 97.20, 0.25, Layer.B_CU, 1, "/SCAP_POS"),
    ]

    rules = BoardClearanceRules.from_board(pcb)
    opt = TraceOptimizer(OptimizationConfig(), collision_checker=base_checker, board_rules=rules)
    assert len(opt.compress_staircase(staircase)) == 3

    broken = BoardClearanceRules(dru_error="broken.kicad_dru: syntax error")
    opt_broken = TraceOptimizer(
        OptimizationConfig(), collision_checker=base_checker, board_rules=broken
    )
    assert len(opt_broken.compress_staircase(staircase)) == 3


@pytest.mark.skipif(shutil.which("kicad-cli") is None, reason="kicad-cli not installed")
@pytest.mark.parametrize("constraint", ["clearance", "physical_clearance"])
def test_optimized_output_passes_native_kicad_cli_drc(tmp_path: Path, constraint: str):
    """End-to-end check: output of optimize-traces (no --drc-aware) introduces 0 DRC errors."""
    pcb = tmp_path / "b.kicad_pcb"
    pcb.write_text(_staircase_pcb(block_alt_elbow=False))
    (tmp_path / "b.kicad_pro").write_text(_PROJECT_JSON)
    dru_text = f"""(version 1)
(rule "bank feedback"
  (condition "A.NetName == '/SCAP_POS' && B.NetName == '/V_BANK_POS_SENSE'")
  (constraint {constraint} (min 2.05mm)))
"""
    (tmp_path / "b.kicad_dru").write_text(dru_text)

    out = tmp_path / "out.kicad_pcb"
    assert main([str(pcb), "-o", str(out), "--quiet"]) == 0
    (tmp_path / "out.kicad_pro").write_text(_PROJECT_JSON)
    (tmp_path / "out.kicad_dru").write_text(dru_text)

    report = tmp_path / "drc.json"
    res = subprocess.run(
        ["kicad-cli", "pcb", "drc", "--format", "json", "-o", str(report), str(out)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    data = json.loads(report.read_text(encoding="utf-8"))
    clearance_errors = [
        v
        for v in data.get("violations", [])
        if v.get("type") in ("clearance", "physical_clearance") and v.get("severity") == "error"
    ]
    assert clearance_errors == []
