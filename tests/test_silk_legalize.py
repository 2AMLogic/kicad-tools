"""One shared silk-legalisation entry point: ``legalize_silk`` (Issue #9797).

Phase 1 of #9795 (operator ruling: silk is legal by default).  The pass
composes the existing repairs and the reference placer, excludes vias from
what it clips / moves / reports, never waives anything it cannot fix, and is
idempotent.  Every fixture puts the board at a non-zero origin so frame
mix-ups between the raw-tree tools and the board-relative checks show up.
"""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
from unittest.mock import patch

import pytest

pytest.importorskip("shapely")

from kicad_tools.cli.fix_silkscreen_cmd import main as fix_silkscreen_main  # noqa: E402
from kicad_tools.drc.repair_silkscreen import legalize_silk  # noqa: E402
from kicad_tools.manufacturers.base import (  # noqa: E402
    DesignRules,
    load_design_rules_from_yaml,
)
from kicad_tools.schema.pcb import PCB  # noqa: E402
from kicad_tools.silkscreen.place_refs import SilkRefPlacer  # noqa: E402
from kicad_tools.validate.rules.silkscreen import check_all_silkscreen  # noqa: E402

pytestmark = pytest.mark.usefixtures("unmeasured_silk_text_off")

_HEAD = """(kicad_pcb (version 20240108) (generator "test") (generator_version "9.0")
  (general (thickness 1.6))
  (paper "A4")
  (layers (0 "F.Cu" signal) (1 "In1.Cu" signal) (2 "In2.Cu" signal) (31 "B.Cu" signal)
          (34 "B.Paste" user) (35 "F.Paste" user) (36 "B.SilkS" user) (37 "F.SilkS" user)
          (38 "B.Mask" user) (39 "F.Mask" user) (44 "Edge.Cuts" user))
  (setup (pad_to_mask_clearance 0) (tenting front back))
  (net 0 "")
  (net 1 "N1")
  (gr_rect (start 100 100) (end 160 160) (stroke (width 0.1) (type solid)) (fill no)
    (layer "Edge.Cuts"))
"""


def _ref(ref: str, at: str = "0 0") -> str:
    return (
        f'(fp_text reference "{ref}" (at {at}) (layer "F.SilkS")'
        " (effects (font (size 1 1) (thickness 0.15))))"
    )


def _crtyd(half: float, uid: str) -> str:
    return (
        f"(fp_rect (start {-half} {-half}) (end {half} {half})"
        f' (stroke (width 0.1) (type solid)) (fill no) (layer "F.CrtYd") (uuid "{uid}"))'
    )


def _line(x1, y1, x2, y2, *, width: float = 0.15, uid: str) -> str:
    return (
        f"(fp_line (start {x1} {y1}) (end {x2} {y2})"
        f" (stroke (width {width}) (type solid))"
        f' (layer "F.SilkS") (uuid "{uid}"))'
    )


def _fp(at: str, body: str) -> str:
    return f'  (footprint "Test:FP" (layer "F.Cu") (at {at})\n    {body}\n  )\n'


def _via(x: float, y: float) -> str:
    return (
        f'  (via (at {x} {y}) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu")'
        f'(net 1) (uuid "via-{x}-{y}"))\n'
    )


def _jlcpcb_rules() -> DesignRules:
    return load_design_rules_from_yaml("jlcpcb")["2layer_1oz"]


def _write(tmp_path: Path, body: str, name: str = "board.kicad_pcb") -> Path:
    """Write the board, normalised through one no-op save (canonical bytes)."""
    from kicad_tools.drc.repair_silkscreen import SilkscreenRepairer

    path = tmp_path / name
    path.write_text(_HEAD + body + ")\n")
    SilkscreenRepairer(path).save()
    return path


def _silk_findings(path: Path) -> list[tuple[str, str]]:
    """(rule_id, severity) of every silk finding, via the checker's own rules."""
    results = check_all_silkscreen(PCB.load(path), _jlcpcb_rules())
    return sorted((v.rule_id, v.severity) for v in results.violations)


def _check_cli_silk_findings(path: Path, capsys) -> list[dict]:
    """Silk findings from the public ``kct check`` command (JSON)."""
    from kicad_tools.cli import main as kct_main

    capsys.readouterr()  # flush anything an earlier in-process command printed
    kct_main(["check", str(path), "--mfr", "jlcpcb", "--only", "silkscreen", "--format", "json"])
    data = json.loads(capsys.readouterr().out)
    return [v for v in data["violations"] if v["rule_id"].startswith(("silk", "silkscreen"))]


#: The synthetic fixture of the acceptance criteria: silk over a pad, silk
#: over a hole, an obscured reference, a sub-minimum line width, a
#: sub-minimum text height and a legal-height thin text stroke -- plus a
#: rotated footprint and references that are already clear.
MAIN_BODY = (
    _fp(
        "112 115",
        _ref("U1")  # reference sits inside its own courtyard: obscured
        + _crtyd(2.5, "u1-crtyd")
        + _line(-3, 1.5, 3, 1.5, uid="u1-overpad")  # crosses the SMD pad below
        + ' (pad "1" smd rect (at 0 1.5) (size 1 0.5) (layers "F.Cu" "F.Mask")'
        ' (net 1 "N1") (uuid "u1-pad1"))',
    )
    + _fp(
        "130 115 90",  # rotated footprint: NPTH hole clip + thin line
        _ref("U2", "0 3.5")
        + _crtyd(2, "u2-crtyd")
        + _line(-3, 0, 3, 0, uid="u2-overhole")  # crosses the NPTH drill
        + _line(-1, -3, 1, -3, width=0.1, uid="u2-thin")  # sub-minimum width
        + ' (pad "" np_thru_hole circle (at 0 0) (size 1 1) (drill 1)'
        ' (layers "*.Cu") (uuid "u2-npth"))',
    )
    + _fp("148 115", _ref("U3", "0 3.5") + _crtyd(2, "u3-crtyd"))
    + '  (gr_text "REV A" (at 148 110.5) (layer "F.SilkS")'
    " (effects (font (size 1 1) (thickness 0.1))))\n"  # legal height, thin stroke
    + _fp(
        "112 140",
        _ref("U4", "0 3.5")
        + _crtyd(2, "u4-crtyd")
        + ' (fp_text user "1V8" (at 0 0) (layer "F.SilkS")'
        " (effects (font (size 0.8 0.8) (thickness 0.15))))",  # sub-minimum height
    )
)


def test_fixture_finds_all_targeted_rules_before(tmp_path: Path):
    path = _write(tmp_path, MAIN_BODY)
    rules = {rule for rule, _sev in _silk_findings(path)}
    assert {
        "silk_pad_clearance",
        "silk_hole_overlap",
        "silk_ref_obscured",
        "silkscreen_line_width",
        "silkscreen_text_height",
        "silkscreen_text_thickness",
    } <= rules


def test_public_cli_all_legalizes_fixture(tmp_path: Path, capsys):
    from kicad_tools.cli import main as kct_main

    path = _write(tmp_path, MAIN_BODY)
    assert _check_cli_silk_findings(path, capsys)

    assert kct_main(["fix-silkscreen", str(path), "--all", "--mfr", "jlcpcb"]) == 0

    findings = _check_cli_silk_findings(path, capsys)
    assert [f for f in findings if f["severity"] in ("error", "warning")] == []


@pytest.mark.parametrize(
    ("tip_x", "grade", "gap", "limit"),
    [(1.250, "warning", 0.175, 0.18), (1.165, "error", 0.090, 0.12), (1.350, None, None, None)],
)
def test_final_pad_clearance_reports_the_preserved_orientation_mark(
    tmp_path, capsys, tip_x, grade, gap, limit
):
    from kicad_tools.cli import main as kct_main

    triangle = (
        f"(fp_poly (pts (xy {tip_x} 0) (xy {tip_x + 0.5} -0.4) (xy {tip_x + 0.5} 0.4)) "
        '(stroke (width 0.15) (type solid)) (fill yes) (layer "F.SilkS") (uuid "mark"))'
    )
    pad = '(pad "1" smd rect (at 0 0) (size 2 1) (layers "F.Cu" "F.Mask") (net 1 "N1") (uuid "pad-1"))'
    board = _write(
        tmp_path, _fp("120 120", _ref("U1", "0 -5") + _crtyd(3, "u-crtyd") + triangle + pad)
    )
    source = board.read_bytes()
    separate = tmp_path / "repaired.kicad_pcb"
    profile = ["--mfr", "jlcpcb", "--layers", "4", "--copper", "2"]

    for target, mode in ((board, ["--dry-run"]), (board, ["-o", str(separate)]), (separate, [])):
        assert (
            kct_main(["fix-silkscreen", str(target), "--all", *profile, "--format", "json", *mode])
            == 0
        )
        report = json.loads(capsys.readouterr().out)
        if grade:
            (item,) = report["unresolved"]
            assert item["kind"] == "pad_clearance"
            assert "U1 poly {mark}" in item["item"] and "U1-1" in item["item"]
            assert item["severity"] == grade
            assert item["actual_mm"] == pytest.approx(gap)
            assert item["required_mm"] == pytest.approx(limit)
        else:
            assert report["unresolved"] == []
        assert board.read_bytes() == source
    assert separate.read_bytes() == source

    assert kct_main(["fix-silkscreen", str(separate), "--all", *profile]) == 0
    output = capsys.readouterr().out
    if grade:
        assert grade in output and f"{gap:.4f}mm" in output and f"{limit}mm" in output
        assert "U1 poly {mark}" in output and "U1-1" in output
    else:
        assert "No unresolved items" in output


@pytest.mark.parametrize("profile", ["jlcpcb-tier1", "jlcpcb_tier1"])
def test_all_resolves_order_profile_and_alias(tmp_path, profile, capsys):
    from kicad_tools.cli import main as kct_main
    from kicad_tools.manufacturers import get_profile

    path = _write(tmp_path, MAIN_BODY)
    before = path.read_bytes()
    args = [
        "fix-silkscreen",
        str(path),
        "--all",
        "--dry-run",
        "--format",
        "json",
        "--mfr",
        profile,
        "--layers",
        "4",
        "--copper",
        "2",
    ]
    with patch("kicad_tools.drc.repair_silkscreen.legalize_silk", wraps=legalize_silk) as legalize:
        assert kct_main(args) == 0

    expected = get_profile("jlcpcb-tier1").get_design_rules(layers=4, copper_oz=2)
    legalize.assert_called_once_with(path, expected, output=None, dry_run=True)
    assert json.loads(capsys.readouterr().out)["total_fixed"] > 0
    assert path.read_bytes() == before


def test_legalize_silk_report_names_every_edit(tmp_path: Path):
    path = _write(tmp_path, MAIN_BODY)
    report = legalize_silk(path, _jlcpcb_rules())

    assert report.width.total_fixed >= 1  # u2-thin widened
    assert report.heights.total_fixed >= 1  # U4 user text rescaled
    assert report.strokes.total_fixed >= 1  # gr_text stroke thickened
    assert {(fix.footprint_ref, fix.pieces) for fix in report.pads.fixes} == {("U1", 2), ("U2", 2)}
    assert report.holes.total_fixed == 0  # The NPTH's pad-stage gap already clears its bore.
    moved = [p.footprint_ref for p in (report.refs.moved if report.refs else [])]
    assert moved == ["U1"]  # only the obscured reference relocates
    assert report.unresolved == []
    assert report.output_path == str(path)
    # The report names the exact bytes it wrote (#9990).
    assert report.output_sha256 == hashlib.sha256(path.read_bytes()).hexdigest()

    # Widths, heights and thicknesses now meet the profile.
    pcb = PCB.load(path)
    u2 = next(fp for fp in pcb.footprints if fp.reference == "U2")
    thin = next(g for g in u2.graphics if g.uuid == "u2-thin")
    assert thin.stroke_width == pytest.approx(0.15)
    (gr_text,) = pcb.texts
    assert gr_text.font_thickness == pytest.approx(0.15)
    assert gr_text.font_size[1] == pytest.approx(1.0)  # height was already legal
    u4 = next(fp for fp in pcb.footprints if fp.reference == "U4")
    user = next(t for t in u4.texts if t.text_type == "user")
    assert user.font_size[1] == pytest.approx(1.0)

    # The obscured reference moved out of its own courtyard, clear of the pad.
    u1 = next(fp for fp in pcb.footprints if fp.reference == "U1")
    u1_ref = next(t for t in u1.texts if t.text_type == "reference")
    assert u1_ref.position != (0.0, 0.0)
    assert _silk_findings(path) == []


@pytest.mark.parametrize(
    ("layers", "tip", "grade", "gap", "limit"),
    [
        ('"*.Cu"', 1.25, "warning", 0.175, 0.18),
        ('"*.Cu"', 1.165, "error", 0.09, 0.12),
        ('"F.Paste"', 1.215, "warning", 0.14, 0.15),
    ],
)
def test_protected_mark_beside_npth_retains_ink_and_measured_residual(
    tmp_path, layers, tip, grade, gap, limit
):
    from kicad_tools.validate.rules.pin1_marker import Pin1MarkerRule

    source = f"""
    (footprint "Test:LED_Probe" (layer "F.Cu") (at 120 120)
      (property "Reference" "D1" (at 0 -3) (layer "F.Fab"))
      (fp_poly (pts (xy {tip} 0) (xy {tip + 0.5} -0.4) (xy {tip + 0.5} 0.4))
        (stroke (width 0.15) (type solid)) (fill yes) (layer "F.SilkS") (uuid "polarity"))
      (pad "1" smd rect (at 2.8 0) (size 0.6 0.6) (layers "F.Cu" "F.Mask"))
      (pad "2" smd rect (at 4.8 0) (size 0.6 0.6) (layers "F.Cu" "F.Mask")))
    (footprint "Test:Mount" (layer "F.Cu") (at 120 120)
      (property "Reference" "H1" (at 0 -3) (layer "F.Fab"))
      (pad "" np_thru_hole circle (at 0 0) (size 2 2) (drill 2) (layers {layers})))
    """
    board = _write(tmp_path, source)
    diode = next(fp for fp in PCB.load(board).footprints if fp.reference == "D1")
    assert Pin1MarkerRule().marker_graphic_indices(diode, diode.graphics) == {0}
    ink = board.read_bytes()
    report = legalize_silk(board, _jlcpcb_rules())
    assert board.read_bytes() == ink
    assert report.total_fixed == 0
    (residual,) = report.unresolved
    assert (residual.kind, residual.item, residual.severity) == (
        "pad_clearance",
        "D1 poly {polarity} / H1 (NPTH)",
        grade,
    )
    assert residual.actual_mm == pytest.approx(gap, abs=0.0001)
    assert residual.required_mm == pytest.approx(limit)


@pytest.mark.parametrize(
    ("pad_layers", "ink_side", "gap", "required"),
    [
        ('"F.Paste"', "F", 0.001, 0.15),
        ('"B.Paste"', "B", 0.001, 0.15),
        ('"*.Paste"', "B", 0.145, 0.15),
        ('"F.Paste"', "F", 0.149999, 0.15),
        ('"F.Paste"', "F", 0.150, None),
        ('"B.Paste"', "B", 0.151, None),
        ('"F.Paste"', "B", 0.001, None),
        ('"B.Paste"', "F", 0.001, None),
        ('"F.Paste" "F.Mask"', "F", 0.151, 0.18),
        ('"F.Paste" "B.Cu"', "F", 0.145, 0.15),
        ('"F.Paste" "B.Cu"', "B", 0.151, 0.18),
    ],
)
def test_npth_stencil_face_uses_issued_floor(tmp_path, pad_layers, ink_side, gap, required):
    from kicad_tools.validate.rules.factory_clearance import check_silk_pad_clearance

    tip = 0.5 + 0.075 + gap
    lines = _line(-3, 0, -tip, 0, uid="left") + _line(tip, 0, 3, 0, uid="right")
    board = _write(
        tmp_path,
        _fp(
            "120 120",
            '(property "Reference" "H1" (at 0 -3) (layer "F.Fab"))'
            + lines.replace("F.SilkS", f"{ink_side}.SilkS")
            + f' (pad "" np_thru_hole circle (at 0 0) (size 1 1) (drill 0.6) (layers {pad_layers}))',
        ),
    )
    rules = _jlcpcb_rules()
    original = board.read_bytes()
    findings = check_silk_pad_clearance(PCB.load(board), rules).violations
    assert len(findings) == (2 if required else 0)
    for finding in findings:
        assert finding.severity == "warning"
        assert finding.actual_value == pytest.approx(gap, abs=0.0001)
        assert finding.required_value == required
    first = legalize_silk(board, rules)
    assert first.total_fixed == (2 if required else 0)
    assert not first.unresolved
    repaired = board.read_bytes()
    if required:
        for stroke in PCB.load(board).footprints[0].graphics:
            new_gap = min(abs(stroke.start[0]), abs(stroke.end[0])) - 0.5 - 0.075
            assert required <= new_gap <= required + 0.002
    else:
        assert repaired == original
    assert not check_silk_pad_clearance(PCB.load(board), rules).violations
    assert legalize_silk(board, rules).total_fixed == 0
    assert board.read_bytes() == repaired


def test_stencil_conflict_preserves_whole_joined_pin_one_mark(tmp_path):
    from kicad_tools.validate.rules.pin1_marker import Pin1MarkerRule

    # The rectangular copper pad alone would allow a small rigid translation
    # of this recognized two-line corner. Its stencil conflict needs reporting.
    board = _write(
        tmp_path,
        _fp(
            "120 120",
            '(property "Reference" "U1" (at 0 -3) (layer "F.Fab"))'
            + _line(-0.86, -0.3, -0.86, 0.3, uid="marker-vertical")
            + _line(-0.86, 0.3, -1.2, 0.3, uid="marker-horizontal")
            + ' (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu" "F.Mask")'
            " (solder_mask_margin 0.22))"
            ' (pad "2" smd rect (at 5 0) (size 1 1) (layers "F.Cu" "F.Mask"))'
            ' (pad "3" smd rect (at 10 0) (size 1 1) (layers "F.Cu" "F.Mask"))',
        )
        + _fp(
            "120 120",
            '(property "Reference" "H1" (at 0 -3) (layer "F.Fab"))'
            ' (pad "" np_thru_hole circle (at -0.21 0) (size 1 1) (drill 0.25) (layers "F.Paste"))',
        ),
    )
    u1 = PCB.load(board).footprints[0]
    assert Pin1MarkerRule().marker_graphic_indices(u1, u1.graphics) == {0, 1}
    ink = board.read_bytes()
    for _ in range(2):
        result = legalize_silk(board, _jlcpcb_rules())
        assert result.total_fixed == 0
        assert board.read_bytes() == ink
        stencil = [r for r in result.unresolved if "H1 (NPTH)" in r.item]
        assert len(stencil) == 2
        assert all(r.required_mm == 0.15 and r.severity == "warning" for r in stencil)


def test_one_line_can_cross_pads_with_different_floors(tmp_path):
    from dataclasses import replace

    from kicad_tools.validate.rules.factory_clearance import check_silk_pad_clearance

    board = _write(
        tmp_path,
        _fp(
            "120 120",
            '(property "Reference" "H1" (at 0 -3) (layer "F.Fab"))'
            + _line(-5, 0, 5, 0, uid="across")
            + ' (pad "" np_thru_hole circle (at -2 0) (size 1 1) (drill 0.25) (layers "F.Cu"))'
            ' (pad "" np_thru_hole circle (at 2 0) (size 1 1) (drill 0.25) (layers "F.Paste"))',
        ),
    )
    rules = replace(_jlcpcb_rules(), min_silk_to_pad_clearance_mm=0.24)
    report = legalize_silk(board, rules)
    assert report.total_fixed == 1
    assert not report.unresolved
    pieces = PCB.load(board).footprints[0].graphics
    assert len(pieces) == 3
    for center, required in [(-2, 0.18), (2, 0.24)]:
        gap = min(abs(p[0] - center) for g in pieces for p in (g.start, g.end)) - 0.5 - 0.075
        assert required <= gap <= required + 0.002
    assert not check_silk_pad_clearance(PCB.load(board), rules).violations
    ink = board.read_bytes()
    assert legalize_silk(board, rules).total_fixed == 0
    assert board.read_bytes() == ink


@pytest.mark.parametrize(("tip_x", "violates"), [(3.420873, True), (3.420875, False)])
@pytest.mark.parametrize("protected", [False, True])
def test_off_axis_stencil_tip_resolves_the_native_floor(tmp_path, tip_x, violates, protected):
    from kicad_tools.validate.rules.factory_clearance import check_silk_pad_clearance

    # The true gaps are 0.149998575 and 0.150000572 mm. This point lies
    # between vertices of the rounded land's spatial-index polygon.
    tip_y = 0.168057
    if protected:
        ink = (
            f"(fp_poly (pts (xy {tip_x} {tip_y}) (xy 4 -0.18) (xy 4 0.65))"
            ' (stroke (width 0.15) (type solid)) (fill yes) (layer "F.SilkS") (uuid "oblique"))'
        )
    else:
        ink = _line(tip_x, tip_y, 5, 0.245635, uid="oblique")
    board = _write(
        tmp_path,
        _fp(
            "120 120",
            '(property "Reference" "H1" (at 0 -3) (layer "F.Fab"))'
            + ink
            + ' (pad "" np_thru_hole circle (at 0 0) (size 6.4 6.4) (drill 1)'
            ' (layers "F.Paste") (solder_paste_margin 0.2))',
        ),
    )
    rules = _jlcpcb_rules()
    original = board.read_bytes()
    findings = check_silk_pad_clearance(PCB.load(board), rules).violations
    assert bool(findings) == violates
    if violates:
        assert findings[0].actual_value == pytest.approx(math.hypot(tip_x, tip_y) - 3.275, abs=1e-9)
    first = legalize_silk(board, rules)
    assert first.total_fixed == int(violates and not protected)
    assert bool(first.unresolved) == (violates and protected)
    if protected or not violates:
        assert board.read_bytes() == original


@pytest.mark.parametrize(
    "mark",
    [
        "(fp_circle (center 3.674708 0.045098) (end 3.924708 0.045098) (fill yes)",
        "(fp_circle (center 3.674708 0.045098) (end 3.924708 0.045098) (fill no)",
        "(fp_arc (start 3.674708 0.295098) (mid 3.424708 0.045098) (end 3.674708 -0.204902)",
    ],
    ids=["filled-dot", "ring", "arc"],
)
def test_recognized_curved_mark_reports_subfloor_stencil_gap(tmp_path, mark):
    from kicad_tools.validate.rules.pin1_marker import Pin1MarkerRule

    board = _write(
        tmp_path,
        _fp(
            "120 120",
            '(property "Reference" "D9" (at 0 -3) (layer "F.Fab"))'
            + mark
            + ' (stroke (width 0.15) (type solid)) (layer "F.SilkS") (uuid "mark"))'
            ' (pad "1" smd rect (at 4.97461 0.061051) (size 0.6 0.6) (layers "F.Cu" "F.Mask"))'
            ' (pad "2" smd rect (at 6.97446 0.085594) (size 0.6 0.6) (layers "F.Cu" "F.Mask"))',
        ).replace('"Test:FP"', '"Test:LED_Probe"')
        + _fp(
            "120 120",
            '(property "Reference" "H1" (at 0 -3) (layer "F.Fab"))'
            ' (pad "" np_thru_hole circle (at 0 0) (size 6.4 6.4) (drill 1) (layers "F.Paste"))',
        ),
    )
    diode = PCB.load(board).footprints[0]
    assert Pin1MarkerRule().marker_graphic_indices(diode, diode.graphics) == {0}
    gap = math.hypot(3.674708, 0.045098) - 0.25 - 0.075 - 3.2
    original = board.read_bytes()
    for _ in range(2):
        result = legalize_silk(board, _jlcpcb_rules())
        assert result.total_fixed == 0 and board.read_bytes() == original
        (residual,) = result.unresolved
        assert "D9" in residual.item and "H1 (NPTH)" in residual.item
        assert residual.actual_mm == pytest.approx(gap, abs=0.000001)
        assert residual.required_mm == 0.15 and residual.severity == "warning"


@pytest.mark.parametrize(
    ("pad", "outer_radius"),
    [("circle", 0.5), ("oval", 0.7), ("rect", math.hypot(0.7, 0.5))],
)
@pytest.mark.parametrize("gap", [0.149, 0.151])
def test_stencil_pad_inside_unfilled_silk_ring(tmp_path, pad, outer_radius, gap):
    from kicad_tools.validate.rules.factory_clearance import check_silk_pad_clearance

    width = 1 if pad == "circle" else 1.4
    radius = outer_radius + gap + 0.075
    board = _write(
        tmp_path,
        _fp(
            "120 120",
            '(property "Reference" "H1" (at 0 -3) (layer "F.Fab"))'
            + f" (fp_circle (center 0 0) (end {radius} 0) (fill no)"
            ' (stroke (width 0.15) (type solid)) (layer "F.SilkS") (uuid "ring"))'
            + f' (pad "" np_thru_hole {pad} (at 0 0 13) (size {width} 1) (drill 0.3) (layers "F.Paste"))',
        ),
    )
    findings = check_silk_pad_clearance(PCB.load(board), _jlcpcb_rules()).violations
    if gap < 0.15:
        (finding,) = findings
        assert finding.actual_value == pytest.approx(gap, abs=0.000001)
        assert finding.required_value == 0.15
    else:
        assert not findings


@pytest.mark.parametrize(
    ("pad", "tip", "outer", "radius"),
    [
        pytest.param(
            'oval (at 0 0) (size 1.6 0.8) (drill oval 1.6 0.8 (offset 0.2 0)) (layers "*.Cu")',
            (0.876, 0),
            (3, 0),
            0.8,
            id="offset-slot",
        ),
        pytest.param(
            'circle (at 0 0 30) (size 0.8 0.8) (drill oval 2 0.8 (offset 0.25 0)) (layers "*.Cu")',
            (1.01758, -0.5875),
            (2.598076, -1.5),
            1.0,
            id="rotated-slot-larger-than-land",
        ),
        pytest.param(
            'circle (at 0 0) (size 1 1) (drill 1) (layers "*.Cu" "F.Mask") (solder_mask_margin 0.2)',
            (0.726, 0),
            (3, 0),
            0.7,
            id="expanded-front-mask",
        ),
    ],
)
def test_npth_repair_clears_both_tips_and_repeats_without_edits(tmp_path, pad, tip, outer, radius):
    # Both strokes point along the drill's major axis. For the masked pad the
    # larger mask opening sets the radius against which the ink must clear.
    board = _write(
        tmp_path,
        _fp(
            "130 115",
            '(property "Reference" "H1" (at 0 -3) (layer "F.Fab"))'
            + _line(-outer[0], -outer[1], -tip[0], -tip[1], uid="left")
            + _line(*tip, *outer, uid="right")
            + f' (pad "" np_thru_hole {pad})',
        ),
    )
    rules = _jlcpcb_rules()
    assert sum(rule == "silk_pad_clearance" for rule, _ in _silk_findings(board)) == 2
    first = legalize_silk(board, rules)
    assert first.pads.total_fixed == 2
    assert not first.unresolved
    assert _silk_findings(board) == []
    for line in PCB.load(board).footprints[0].graphics:
        tip_distance = min(math.hypot(*point) for point in (line.start, line.end))
        assert tip_distance - radius - line.stroke_width / 2 >= 0.18

    repaired = board.read_bytes()
    for dry_run in (True, False):
        repeat = legalize_silk(board, rules, dry_run=dry_run)
        assert repeat.total_fixed == 0
        assert not repeat.unresolved
        assert not repeat.output_sha256
        assert board.read_bytes() == repaired


@pytest.mark.parametrize(
    ("size", "drill", "layers", "margin", "tip", "radius"),
    [
        (6.4, 3.2, '"F.Cu"', 0, (3.389812, 0.166531), 3.2),
        (3.2, 3.2, '"F.Cu" "F.Mask"', 0.2, (1.991498, 0.097836), 1.8),
    ],
    ids=["nominal-copper", "expanded-mask"],
)
def test_off_axis_npth_grades_and_repairs_the_physical_gap(
    tmp_path, size, drill, layers, margin, tip, radius
):
    from kicad_tools.validate.rules.factory_clearance import check_silk_pad_clearance

    # At 2.8125 degrees the tip points halfway between two of a 64-gon's
    # vertices. The physical copper or mask is a circle at every angle.
    end = (6.991568, 0.343474)
    board = _write(
        tmp_path,
        _fp(
            "130 115",
            '(property "Reference" "H1" (at 0 -5) (layer "F.Fab"))'
            + _line(*tip, *end, uid="radial")
            + f' (pad "" np_thru_hole circle (at 0 0) (size {size} {size})'
            + f" (drill {drill}) (layers {layers}) (solder_mask_margin {margin}))",
        ),
    )
    rules = _jlcpcb_rules()
    (finding,) = check_silk_pad_clearance(PCB.load(board), rules).violations
    assert finding.severity == "error"
    assert finding.actual_value == pytest.approx(math.hypot(*tip) - radius - 0.075, abs=0.0001)

    report = legalize_silk(board, rules)
    assert report.pads.total_fixed == 1
    assert not report.unresolved
    (line,) = PCB.load(board).footprints[0].graphics
    assert math.hypot(*line.start) - radius - line.stroke_width / 2 >= 0.18
    saved = board.read_bytes()
    for dry_run in (True, False):
        assert legalize_silk(board, rules, dry_run=dry_run).total_fixed == 0
        assert board.read_bytes() == saved


@pytest.mark.parametrize("gap", [0.1797, 0.1803])
@pytest.mark.parametrize(
    ("pad_size", "drill", "layers"),
    [(6.4, 3.2, '"F.Cu"'), (3.2, 6.4, '"F.Cu"'), (6.4, 3.2, '"F.Mask"')],
    ids=["land", "larger-drill", "mask-only"],
)
def test_tangent_npth_cuts_only_a_failing_line_once(tmp_path, gap, pad_size, drill, layers):
    from shapely.geometry import LineString, Point

    from kicad_tools.validate.rules.factory_clearance import check_silk_pad_clearance

    # A 0.72 mm stroke crosses the true circular limit at a shallow angle.
    # Its closest point is inside the segment, away from either round cap.
    radius, pen = max(pad_size, drill) / 2, 0.075
    angle = math.radians(2.8125)
    nx, ny = math.cos(angle), math.sin(angle)
    reach = radius + pen + gap
    start = (round(reach * nx + 0.36 * ny, 6), round(reach * ny - 0.36 * nx, 6))
    end = (round(reach * nx - 0.36 * ny, 6), round(reach * ny + 0.36 * nx, 6))
    board = _write(
        tmp_path,
        _fp(
            "130 115",
            '(property "Reference" "H1" (at 0 -5) (layer "F.Fab"))'
            + _line(*start, *end, uid="tangent")
            + f' (pad "" np_thru_hole circle (at 0 0) (size {pad_size} {pad_size})'
            + f" (drill {drill}) (layers {layers}) (solder_mask_margin 0.2))",
        ),
    )
    original = board.read_bytes()
    rules = _jlcpcb_rules()
    findings = check_silk_pad_clearance(PCB.load(board), rules).violations
    fixed = legalize_silk(board, rules)
    if gap < 0.18:
        (finding,) = findings
        assert finding.severity == "warning"
        assert finding.actual_value == pytest.approx(gap, abs=0.0001)
        assert fixed.pads.total_fixed == 1
        lines = PCB.load(board).footprints[0].graphics
        assert len(lines) == 2
        for line in lines:
            center_distance = LineString([line.start, line.end]).distance(Point(0, 0))
            assert center_distance - radius - pen >= 0.18
    else:
        assert not findings
        assert fixed.total_fixed == 0
        assert board.read_bytes() == original
    assert not fixed.unresolved
    saved = board.read_bytes()
    for dry_run in (True, False):
        assert legalize_silk(board, rules, dry_run=dry_run).total_fixed == 0
        assert board.read_bytes() == saved


def test_idempotent_second_run_changes_nothing(tmp_path: Path):
    path = _write(tmp_path, MAIN_BODY)
    legalize_silk(path, _jlcpcb_rules())
    once = path.read_bytes()

    report = legalize_silk(path, _jlcpcb_rules())

    assert report.total_fixed == 0
    assert report.unresolved == []
    assert path.read_bytes() == once
    assert report.output_sha256 == ""  # wrote nothing, bound nothing (#9990)


def test_dry_run_reports_staged_result_and_preserves_bytes(tmp_path: Path, capsys):
    path = _write(tmp_path, MAIN_BODY)
    before = path.read_bytes()

    assert (
        fix_silkscreen_main(
            [str(path), "--all", "--mfr", "jlcpcb", "--dry-run", "--format", "json"]
        )
        == 0
    )
    data = json.loads(capsys.readouterr().out)

    assert data["dry_run"] is True
    assert data["total_fixed"] > 0
    assert data["total_refs_moved"] == 1
    assert data["unresolved"] == []
    assert path.read_bytes() == before


def test_separate_output_preserves_original(tmp_path: Path):
    path = _write(tmp_path, MAIN_BODY)
    out = tmp_path / "legalized.kicad_pcb"
    before = path.read_bytes()

    report = legalize_silk(path, _jlcpcb_rules(), output=out)

    assert out.exists()
    assert path.read_bytes() == before
    assert _silk_findings(out) == []
    assert report.output_path == str(out)
    assert report.output_sha256 == hashlib.sha256(out.read_bytes()).hexdigest()


def test_already_legal_board_is_noop(tmp_path: Path):
    body = _fp("130 130", _ref("U1", "0 3.5") + _crtyd(2, "c") + _line(-2, -3, 2, -3, uid="ok"))
    path = _write(tmp_path, body)
    before = path.read_bytes()

    report = legalize_silk(path, _jlcpcb_rules())

    assert report.total_fixed == 0
    assert report.unresolved == []
    assert path.read_bytes() == before
    assert _silk_findings(path) == []


def test_report_distinguishes_repair_scope_from_a_clean_silk_check(tmp_path: Path, capsys):
    from kicad_tools.cli import main as kct_main

    line_across_edge = (
        "  (gr_line (start 99 125) (end 101 125) (stroke (width 0.15) (type solid))"
        ' (layer "F.SilkS") (uuid "edge-line"))'
    )
    path = _write(tmp_path, line_across_edge)
    report = legalize_silk(path, _jlcpcb_rules())
    assert report.unresolved == []
    assert set(report.rules_covered) == {
        "silkscreen_line_width",
        "silkscreen_text_height",
        "silkscreen_text_thickness",
        "silk_pad_clearance",
        "silk_hole_overlap",
        "silk_ref_obscured",
        "silk_edge_clearance",  # Footprint line ends; this board-level graphic remains.
    }
    assert _silk_findings(path) == [("silk_edge_clearance", "warning")]

    args = ["fix-silkscreen", str(path), "--all", "--mfr", "jlcpcb"]
    assert kct_main([*args, "--dry-run", "--format", "json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["rules_covered"] == report.rules_covered
    assert data["unresolved"] == []

    assert kct_main(args) == 0
    output = capsys.readouterr().out
    assert "No unresolved items from this repair pass." in output
    assert "kct check <board> --only silkscreen --mfr jlcpcb" in output


def test_report_omits_pad_clearance_when_profile_skips_clipping(tmp_path: Path):
    from dataclasses import replace

    path = _write(tmp_path, MAIN_BODY)
    rules = replace(_jlcpcb_rules(), min_silk_to_pad_clearance_mm=None)
    report = legalize_silk(path, rules, dry_run=True)
    assert "silk_pad_clearance" not in report.rules_covered
    assert all(item.kind != "pad_clearance" for item in report.unresolved)


# ---------------------------------------------------------------------------
# The #9795 via exception: silk over a via is never clipped, moved or reported
# ---------------------------------------------------------------------------


def test_via_only_overlap_is_untouched_for_graphics_and_references(tmp_path: Path):
    body = (
        _fp(
            "148 140",
            _ref("U5", "0 3.5")  # directly over via B (board 148, 143.5)
            + _crtyd(2, "u5-crtyd")
            + _line(3, 0, 5.5, 0, uid="u5-line"),  # crosses via A (board 152, 140)
        )
        + _via(152, 140)
        + _via(148, 143.5)
    )
    path = _write(tmp_path, body)
    before = path.read_bytes()
    (line_finding, ref_finding) = sorted(
        f for f in _silk_findings(path) if f[0] == "silk_hole_overlap"
    )
    assert line_finding[0] == ref_finding[0] == "silk_hole_overlap"  # both still flagged

    report = legalize_silk(path, _jlcpcb_rules())

    # Nothing to fix anywhere: the only overlaps are via overlaps.
    assert report.total_fixed == 0
    assert report.unresolved == []
    assert path.read_bytes() == before
    # ...and the checker still reports both (grading belongs to #9798).
    assert sorted(f for f in _silk_findings(path) if f[0] == "silk_hole_overlap") == [
        line_finding,
        ref_finding,
    ]


def test_placer_keeps_reference_over_via(tmp_path: Path):
    body = _fp("148 140", _ref("U5", "0 3.5") + _crtyd(2, "u5-crtyd")) + _via(148, 143.5)
    path = _write(tmp_path, body)

    placer = SilkRefPlacer(path)
    result = placer.plan(include_via_obstacles=False)
    (placement,) = result.placements
    assert placement.status == "unchanged", placement.reason


# ---------------------------------------------------------------------------
# No allowance: what the pass cannot fix is named and stays a check finding
# ---------------------------------------------------------------------------


def test_unrepairable_arc_is_named_and_still_flagged(tmp_path: Path, capsys):
    arc = (
        "(fp_arc (start -1 0) (mid 0 -1) (end 1 0) (stroke (width 0.15) (type solid))"
        ' (layer "F.SilkS") (uuid "u6-arc"))'
    )
    body = _fp(
        "112 140",
        _ref("U6", "0 3.5")
        + _crtyd(2, "u6-crtyd")
        + arc  # passes over the PTH drill at (0, -1): arcs are not clipped
        + ' (pad "1" thru_hole circle (at 0 -1) (size 1.2 1.2) (drill 0.8)'
        ' (layers "*.Cu") (net 1 "N1") (uuid "u6-pth"))',
    )
    path = _write(tmp_path, body)
    before = [f for f in _silk_findings(path) if f[0] == "silk_hole_overlap"]
    assert before

    assert fix_silkscreen_main([str(path), "--all", "--mfr", "jlcpcb", "--format", "json"]) == 1
    data = json.loads(capsys.readouterr().out)

    hole, clearance = data["unresolved"]
    assert hole["kind"] == "silk_over_hole"
    assert "fp_arc" in hole["item"]
    assert clearance["kind"] == "pad_clearance"
    assert clearance["item"] == "U6 arc {u6-arc} / U6-1"
    assert clearance["severity"] == "error"
    assert clearance["actual_mm"] == 0
    # The item stays a checker finding; no waiver was created for it.
    assert [f for f in _silk_findings(path) if f[0] == "silk_hole_overlap"] == before
    assert not list(path.parent.glob("*.kct-waivers.json"))


# ---------------------------------------------------------------------------
# Profile-supplied hole clearance (both paths)
# ---------------------------------------------------------------------------


def test_default_rules_leave_hole_clearance_unset():
    assert (
        DesignRules(
            min_trace_width_mm=0.1,
            min_clearance_mm=0.1,
            min_via_drill_mm=0.2,
            min_via_diameter_mm=0.4,
            min_annular_ring_mm=0.1,
        ).min_silk_to_hole_clearance_mm
        is None
    )
    for ruleset in load_design_rules_from_yaml("jlcpcb").values():
        assert ruleset.min_silk_to_hole_clearance_mm is None


def test_profile_supplied_hole_clearance_is_honoured(tmp_path: Path):
    from dataclasses import replace

    from shapely.geometry import Point

    from kicad_tools.validate.rules.silkscreen import _fp_transform, _stroke_geometry

    body = _fp(
        "130 130",
        _ref("U2", "0 3.5")
        + _crtyd(2, "u2-crtyd")
        + _line(-3, 0, 3, 0, uid="u2-overhole")
        + ' (pad "" np_thru_hole circle (at 0 0) (size 1 1) (drill 1)'
        ' (layers "*.Cu") (uuid "u2-npth"))',
    )
    path = _write(tmp_path, body)
    rules = _jlcpcb_rules()
    assert rules.min_silk_to_hole_clearance_mm is None  # omitted in the YAML ...
    hole_only = legalize_silk(path, replace(rules, min_silk_to_pad_clearance_mm=None), dry_run=True)
    (fix,) = hole_only.holes.fixes  # The physical-hole stage handles this crossing on its own.
    assert (fix.footprint_ref, fix.element_type, fix.action) == ("U2", "fp_line", "trimmed")

    report = legalize_silk(path, rules)
    assert report.min_hole_clearance_mm == pytest.approx(0.0)  # ... falls back to the rule's

    (tmp_path / "again").mkdir()
    path = _write(tmp_path / "again", body, name="board.kicad_pcb")
    report = legalize_silk(path, replace(rules, min_silk_to_hole_clearance_mm=0.2))
    assert report.min_hole_clearance_mm == pytest.approx(0.2)

    pcb = PCB.load(path)
    (fp,) = pcb.footprints
    hole = Point(130, 130).buffer(0.5)
    xf = _fp_transform(fp)
    for g in fp.graphics:
        assert _stroke_geometry(g, xf).distance(hole) >= 0.2 - 1e-6


# ---------------------------------------------------------------------------
# The public command reaches the entry point through the kct dispatch
# ---------------------------------------------------------------------------


def test_kct_dispatch_forwards_all(tmp_path: Path, capsys):
    from kicad_tools.cli import main as kct_main

    path = _write(tmp_path, MAIN_BODY)
    assert (
        kct_main(["fix-silkscreen", str(path), "--all", "--mfr", "jlcpcb", "--format", "summary"])
        == 0
    )
    out = capsys.readouterr().out
    assert "1 reference(s) moved" in out
    assert _silk_findings(path) == []


def test_existing_flags_keep_behaviour(tmp_path: Path, capsys):
    """Without --all the command still runs the per-flag passes only."""
    path = _write(tmp_path, MAIN_BODY)

    assert fix_silkscreen_main([str(path), "--mfr", "jlcpcb", "--format", "json"]) == 0
    data = json.loads(capsys.readouterr().out)

    assert data["total_line_width_fixed"] >= 1
    assert data["total_text_height_fixed"] >= 1
    assert "hole_clearance_fixes" not in data  # --clip-to-holes not given
    assert "reference_placements" not in data  # --all not given
    # No clipping happened: the pad/hole/ref findings survive.
    assert any(rule == "silk_hole_overlap" for rule, _ in _silk_findings(path))


@pytest.mark.parametrize(("tap_layer", "edits"), [("F.SilkS", 0), ("B.SilkS", 1)])
@pytest.mark.parametrize("kind", ["line", "text_box"])
def test_edge_trim_preserves_a_tap_on_the_removed_length(tmp_path, tap_layer, edits, kind):
    # A shallow diagonal can spend millimetres in the edge band. The other
    # stroke joins that part of the diagonal, away from its original tip.
    line = _fp("100 125", _line(0.1, 0, 0.8, 8, uid="4a4dbf83-72c0-4ebe-b574-b828df7030b9"))
    if kind == "line":
        tap = "(gr_line (start 100.1875 126) (end 102 126)"
    else:
        tap = (
            '(gr_text_box "T" (start 100.1875 124.3) (end 102 126) '
            "(effects (font (size 0.5 0.5) (thickness 0.1))) (border yes)"
        )
    tap += f' (stroke (width 0.15) (type solid)) (layer "{tap_layer}") (uuid "73180039-92de-4283-b14f-cb7ecf362dd7"))'
    path = _write(tmp_path, line + tap)
    report = legalize_silk(path, _jlcpcb_rules())
    assert sum(e.action == "trimmed_edge" for e in report.footprint_line_edits) == edits


# ---------------------------------------------------------------------------
# A capped settle loop surfaces its unsettled references (Issue #9971)
# ---------------------------------------------------------------------------


def _lattice_fp(ref: str, x: float, y: float, dx: float, dy: float) -> str:
    return _fp(
        f"{x} {y}",
        _ref(ref, f"{dx:.4f} {dy:.4f}") + "(fp_rect (start -0.5 -0.3) (end 0.5 0.3)"
        ' (stroke (width 0.05) (type solid)) (fill no) (layer "F.CrtYd")'
        f' (uuid "{ref}-crtyd"))',
    )


def _settle_lattice_body(*, with_unplaceable: bool = False) -> str:
    """A 4x4 lattice whose labels compete for the same gaps.

    One pass is not enough: a reference only sees the better candidate once
    its neighbour has moved, so capping the settle loop after the first
    round leaves references on the retry list (Issue #9957).  With
    *with_unplaceable*, also add a Q1/K1 pair -- a reference boxed in by a
    giant neighbour's courtyard on every side, which no round can place.
    """
    footprints = []
    for row in range(4):
        for col in range(4):
            angle = math.degrees(math.atan2(2 - row, 2 - col))
            dx = 0.6 * math.cos(math.radians(angle))
            dy = -0.6 * math.sin(math.radians(angle))
            footprints.append(
                _lattice_fp(f"G{row}{col}", 108.0 + col * 2.0, 108.0 + row * 2.0, dx, dy)
            )
    if with_unplaceable:
        footprints.append(
            _fp(
                "148 148",
                _ref("Q1", "3 3") + "(fp_rect (start -1 -1) (end 1 1)"
                ' (stroke (width 0.05) (type solid)) (fill no) (layer "F.CrtYd")'
                ' (uuid "q1-crtyd"))',
            )
        )
        footprints.append(
            _fp(
                "150 150",
                '(fp_text reference "K1" (at 0 0) (layer "F.SilkS") (hide yes)'
                " (effects (font (size 1 1) (thickness 0.15))))"
                + "(fp_rect (start -20 -25) (end 20 25)"
                ' (stroke (width 0.05) (type solid)) (fill no) (layer "F.CrtYd")'
                ' (uuid "k1-crtyd"))',
            )
        )
    return "".join(footprints)


def test_converged_settle_leaves_no_unresolved_entries(tmp_path: Path):
    path = _write(tmp_path, _settle_lattice_body())
    report = legalize_silk(path, _jlcpcb_rules())

    assert report.refs is not None
    assert report.refs.unsettled_refs == []
    assert report.unresolved == []


def test_settle_cap_lifts_unsettled_refs_into_unresolved(tmp_path: Path, monkeypatch):
    from kicad_tools.silkscreen import place_refs

    path = _write(tmp_path, _settle_lattice_body(), name="capped.kicad_pcb")
    monkeypatch.setattr(place_refs, "_SETTLE_MAX_ROUNDS", 1)

    report = legalize_silk(path, _jlcpcb_rules())

    assert report.refs is not None
    assert report.refs.unsettled_refs, "one round is not enough for the lattice"
    entries = [u for u in report.unresolved if u.kind == "reference_unsettled"]
    assert sorted(u.item for u in entries) == sorted(
        f"{ref} (reference)" for ref in report.refs.unsettled_refs
    )
    assert len(entries) == len({u.item for u in entries})  # one entry per reference
    assert all("round cap" in u.detail for u in entries)
    assert {u.kind for u in report.unresolved} == {"reference_unsettled"}


def test_unsettled_refs_coexist_with_unplaceable_entries(tmp_path: Path, monkeypatch):
    from kicad_tools.silkscreen import place_refs

    path = _write(tmp_path, _settle_lattice_body(with_unplaceable=True))
    monkeypatch.setattr(place_refs, "_SETTLE_MAX_ROUNDS", 1)

    report = legalize_silk(path, _jlcpcb_rules())

    assert report.refs is not None
    assert "Q1" in report.refs.unsettled_refs
    kinds = {u.kind for u in report.unresolved}
    assert "reference" in kinds  # Q1 stays unplaceable, whatever the cap
    assert "reference_unsettled" in kinds
    assert any(u.kind == "reference" and u.item == "Q1 (reference)" for u in report.unresolved)


def test_settle_cap_unsettled_refs_reach_fix_silkscreen_output(tmp_path: Path, capsys, monkeypatch):
    from kicad_tools.silkscreen import place_refs

    monkeypatch.setattr(place_refs, "_SETTLE_MAX_ROUNDS", 1)

    json_path = _write(tmp_path, _settle_lattice_body(), name="json.kicad_pcb")
    assert (
        fix_silkscreen_main([str(json_path), "--all", "--mfr", "jlcpcb", "--format", "json"]) == 0
    )
    data = json.loads(capsys.readouterr().out)
    entries = [u for u in data["unresolved"] if u["kind"] == "reference_unsettled"]
    assert entries
    assert all(u["item"].endswith("(reference)") and u["detail"] for u in entries)

    text_path = _write(tmp_path, _settle_lattice_body(), name="text.kicad_pcb")
    assert fix_silkscreen_main([str(text_path), "--all", "--mfr", "jlcpcb"]) == 0
    out = capsys.readouterr().out
    assert "[reference_unsettled] " in out
