"""Straighten a two-segment pad escape by relocating its plane via (issue #10822).

Fixtures are synthetic four-layer boards: R2/2 is a 1.025 x 1.4 mm roundrect
GND pad (net 1) centred at (100, 100) spanning x 99.4875..100.5125,
y 99.3..100.7.  Its 0.20 mm F.Cu escape starts at (99.9995, 100), turns at
(99.9995, 100.702) -- 2 um outside the pad edge -- and ends at the 0.60 mm
through via at (100.4975, 101.2), which touches the GND plane on In1.Cu.  The
mask findings are built directly (the native assessment needs kicad-cli);
``fix-drc`` runs stub the re-check, the refill and the native state so the
kept and reverted paths are exercised without them.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest
from shapely.geometry import LineString, Point  # type: ignore[import-untyped]

from kicad_tools.cli import fix_drc_cmd
from kicad_tools.drc.repair_mask_copper import (
    MaskCopperRepairer,
    MaskEscapeAction,
    MaskRepairAction,
)
from kicad_tools.drc.report import DRCReport
from kicad_tools.drc.violation import DRCViolation, Location, Severity, ViolationType
from kicad_tools.manufacturers import get_profile
from kicad_tools.router.quantize import is_45_aligned
from kicad_tools.sexp import SExp, parse_file
from kicad_tools.validate.mask_copper import MaskCopperAssessment, clean_own_pad_entry

PAD = "pad-r2-2"
ZONE = "zone-gnd"
VIA = "via-1"
ELBOW = (99.9995, 100.702)
VIA_AT = (100.4975, 101.2)
AXIAL = (100.0, 101.2)
# The via's projection on the 45-degree ray from the pad centre.
# The via's projection on the 45-degree ray from the pad centre (1.6975 mm
# along it, so 0.84875 mm per axis; the saved figure sits on the 0.1 um grid).
DIAGONAL = (100.84875, 100.84875)

BOARD = """\
(kicad_pcb
  (version 20240108)
  (generator "test")
  (generator_version "8.0")
  (general (thickness 1.6) (legacy_teardrops no))
  (paper "A4")
  (layers
    (0 "F.Cu" signal)
    (1 "In1.Cu" signal)
    (2 "In2.Cu" signal)
    (31 "B.Cu" signal)
    (44 "Edge.Cuts" user)
  )
  (setup (pad_to_mask_clearance 0))
  (net 0 "")
  (net 1 "GND")
  (net 2 "SIG")
  (footprint "test:R2" (layer "F.Cu") (at 100 100)
    (property "Reference" "R2" (at 0 -1.5 0) (layer "F.SilkS")
      (effects (font (size 1 1) (thickness 0.15))))
    (property "Value" "R" (at 0 1.5 0) (layer "F.Fab")
      (effects (font (size 1 1) (thickness 0.15))))
    (pad "2" smd roundrect (at 0 0) (size 1.025 1.4) (layers "F.Cu" "F.Paste" "F.Mask")
      (roundrect_rratio 0.25) (net 1 "GND") (uuid "pad-r2-2"))
  )
  %s
  %s
  %s
  (gr_line (start 90 90) (end 115 90) (layer "Edge.Cuts") (width 0.1))
  (gr_line (start 115 90) (end 115 115) (layer "Edge.Cuts") (width 0.1))
  (gr_line (start 115 115) (end 90 115) (layer "Edge.Cuts") (width 0.1))
  (gr_line (start 90 115) (end 90 90) (layer "Edge.Cuts") (width 0.1))
)
"""

PLANE = (
    '  (zone (net 1) (net_name "GND") (layer "In1.Cu") (uuid "zone-gnd") '
    "(connect_pads (clearance 0.2)) (min_thickness 0.25) "
    "(fill yes (thermal_gap 0.3) (thermal_bridge_width 0.4)) "
    "(polygon (pts (xy 95 95) (xy 110 95) (xy 110 110) (xy 95 110))) "
    '(filled_polygon (layer "In1.Cu") (pts (xy 95 95) (xy 110 95) (xy 110 110) (xy 95 110))))'
)

OWN_ENTRY = "same-net own-pad entry"
PASS_THROUGH = "same-net pass-through"
DISJOINT = "Mask-to-copper disjoint: uncertain"
OVERLAP = "Mask-to-copper overlap: violation"

OPTS = {"max_displacement": 1.0, "clearance_mm": 0.127}


def _seg(uuid: str, a, b, net: int = 1, width: float = 0.2, layer: str = "F.Cu") -> str:
    return (
        f"  (segment (start {a[0]} {a[1]}) (end {b[0]} {b[1]}) (width {width}) "
        f'(layer "{layer}") (net {net}) (uuid "{uuid}"))'
    )


def _via(
    uuid: str,
    at,
    size: float = 0.6,
    drill: float = 0.3,
    net: int = 1,
    layer: str = "B.Cu",
    locked: bool = False,
) -> str:
    return (
        f"  (via (at {at[0]} {at[1]}) (size {size}) (drill {drill}) "
        f'{"(locked yes) " if locked else ""}(layers "F.Cu" "{layer}") (net {net}) (uuid "{uuid}"))'
    )


ESCAPE = "\n".join(
    [
        _seg("seg-in", (99.9995, 100.0), ELBOW),
        _seg("seg-out", ELBOW, VIA_AT),
        _via(VIA, VIA_AT),
    ]
)

# Obstacles that crowd the axial site but clear the original via (so the move
# is what newly crowds them): a 0.20 mm back-layer signal running up to the
# site, the same on In2.Cu, a B.Mask opening beside it, and an NPTH drill.
BACK_SIGNAL = _seg("back-signal", (98.4, 101.2), (99.82, 101.2), net=2, layer="B.Cu")
INNER_SIGNAL = _seg("inner-signal", (98.4, 101.2), (99.82, 101.2), net=2, layer="In2.Cu")
BACK_MASK_PAD = (
    '  (footprint "test:C1" (layer "B.Cu") (at 99.85 101.2)\n'
    '    (property "Reference" "C1" (at 0 -1 0) (layer "B.SilkS")\n'
    "      (effects (font (size 1 1) (thickness 0.15))))\n"
    '    (property "Value" "C" (at 0 1 0) (layer "B.Fab")\n'
    "      (effects (font (size 1 1) (thickness 0.15))))\n"
    '    (pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "B.Cu" "B.Paste" "B.Mask") '
    '(net 2 "SIG") (uuid "pad-c1-1"))\n'
    "  )"
)
NPTH = (
    '  (footprint "test:H1" (layer "B.Cu") (at 99.75 101.2)\n'
    '    (property "Reference" "H1" (at 0 -1 0) (layer "B.SilkS")\n'
    "      (effects (font (size 1 1) (thickness 0.15))))\n"
    '    (property "Value" "H" (at 0 1 0) (layer "B.Fab")\n'
    "      (effects (font (size 1 1) (thickness 0.15))))\n"
    '    (pad "" np_thru_hole circle (at 0 0) (size 0.6) (drill 0.3) '
    '(layers "*.Mask") (uuid "pad-h1"))\n'
    "  )"
)
VIA_KEEPOUT = (
    '  (zone (net 0) (net_name "") (layer "F.Cu") (uuid "area-vias") '
    "(keepout (vias not_allowed)) (priority 3) "
    "(polygon (pts (xy 99.6 100.9) (xy 100.1 100.9) (xy 100.1 101.5) (xy 99.6 101.5))))"
)
# A SIG stub the straight axial trace would reach but the elbowed legs clear.
SIG_BESIDE_THE_EXIT = _seg("sig-under", (99.5, 100.95), (99.85, 100.95), net=2)


def _board(tmp_path: Path, copper: str = ESCAPE, *, zone: str = PLANE, extra: str = "") -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    path = tmp_path / "b.kicad_pcb"
    path.write_text(BOARD % (extra, copper, zone))
    return path


def _finding(
    conductor: str,
    marker: str = OWN_ENTRY,
    *,
    relation: str = OVERLAP,
    pad: str = PAD,
    required: float = 0.09,
    measured: float = 0.02468,
) -> DRCViolation:
    return DRCViolation(
        type=ViolationType.MASK_TO_COPPER,
        type_str="mask_to_copper",
        severity=Severity.ERROR,
        message=f"{relation}; opening R2/2; {marker}",
        locations=[Location(x_mm=100.1, y_mm=100.75, layer="F.Cu")],
        items=[pad, conductor],
        required_value_mm=required,
        actual_value_mm=measured,
    )


def _report(*violations: DRCViolation) -> DRCReport:
    return DRCReport(
        source_file="b.kicad_pcb",
        created_at=None,
        pcb_name="b.kicad_pcb",
        violations=list(violations),
        mask_copper_assessments=[MaskCopperAssessment(coverage="complete")],
    )


def _run(monkeypatch, board: Path, reports: list[DRCReport], extra=()):
    """Run fix-drc --only mask-copper; ``reports`` feed successive kct-check runs."""
    feed = iter(reports)
    last = [reports[-1]]

    def fake_python_drc(*args, **kwargs):
        last[0] = next(feed, last[0])
        return last[0]

    monkeypatch.setattr(fix_drc_cmd, "_run_python_drc", fake_python_drc)
    monkeypatch.setattr(
        fix_drc_cmd, "_mask_native_state", lambda path: fix_drc_cmd._MaskNativeState()
    )
    monkeypatch.setattr(fix_drc_cmd, "_mask_native_pad_groups", lambda candidate: [])
    return fix_drc_cmd.main(
        [
            str(board),
            "--only",
            "mask-copper",
            "--no-connectivity-check",
            "--max-displacement",
            "1.0",
            *extra,
        ]
    )


def _refill(monkeypatch, rewrite=None) -> list[Path]:
    """Stub the zone refill; ``rewrite(candidate)`` may edit the saved fills."""
    from kicad_tools.cli import runner

    seen: list[Path] = []

    def refill(candidate, *, require_save):
        seen.append(Path(candidate))
        if rewrite is not None:
            rewrite(Path(candidate))
        return runner.KiCadCLIResult(success=True)

    monkeypatch.setattr(runner, "run_refill_zones", refill)
    return seen


def _node(path: Path, kind: str, uuid: str):
    doc = parse_file(path)
    for node in doc.find_all(kind):
        if str(node.find("uuid").get_first_atom()).strip('"') == uuid:
            return node
    return None


def _end(path: Path, uuid: str) -> list[tuple[float, float]]:
    node = _node(path, "segment", uuid)
    assert node is not None, uuid
    s = [float(a) for a in node.find("start").get_atoms()]
    e = [float(a) for a in node.find("end").get_atoms()]
    return [(s[0], s[1]), (e[0], e[1])]


def _via_at(path: Path, uuid: str) -> tuple[float, float]:
    node = _node(path, "via", uuid)
    assert node is not None, uuid
    at = [float(a) for a in node.find("at").get_atoms()]
    return (at[0], at[1])


def _segments(path: Path) -> set[str]:
    doc = parse_file(path)
    return {str(n.find("uuid").get_first_atom()).strip('"') for n in doc.find_all("segment")}


def _straight_is_clean(path: Path) -> bool:
    repairer = MaskCopperRepairer(path)
    poly, _centre, *_ = repairer._openings()[PAD]
    aperture = repairer._pad_mask_openings[(PAD, "F.Cu")]
    start, end = _end(path, "seg-in")
    copper = LineString([start, end]).buffer(0.1, quad_segs=16)
    return clean_own_pad_entry(
        aperture.geometry,
        copper,
        poly,
        "pad:roundrect",
        0.2,
        (start, end),
        clearance_mm=0.09,
        uncertainty_mm=0.0101,
        margin_mm=aperture.margin_mm,
    )


# ---------------------------------------------------------------------------
# The reproduction geometry
# ---------------------------------------------------------------------------


def test_reproduction_geometry_takes_the_axial_escape_in_a_dry_run(tmp_path):
    board = _board(tmp_path)
    original = board.read_bytes()
    repairer = MaskCopperRepairer(board)
    result = repairer.repair([_finding("seg-out")], dry_run=True, **OPTS)
    assert result.repaired == 1 and not result.unrepaired
    assert not repairer.modified and board.read_bytes() == original
    (action,) = result.actions
    assert isinstance(action, MaskEscapeAction)
    assert action.action == "straighten_escape" and action.kind == "via"
    assert (action.uuid, action.pad_ref, action.net_name, action.layer) == (
        VIA,
        "R2/2",
        "GND",
        "F.Cu",
    )
    assert (action.old_x, action.old_y) == VIA_AT and (action.new_x, action.new_y) == AXIAL
    assert action.displacement_mm == pytest.approx(0.4975, abs=1e-6)
    assert action.segments == ["seg-in", "seg-out"]
    assert action.removed_uuids == ["seg-out"] and action.plane_zones == [ZONE]
    assert "seg-in" in action.detail and "seg-out" in action.detail
    assert str(action).startswith(
        "straighten_escape: via [GND] (100.4975, 101.2000) -> (100.0000, 101.2000)"
    )


def test_reproduction_geometry_is_straightened_applied_and_undone(tmp_path):
    board = _board(tmp_path)
    repairer = MaskCopperRepairer(board)
    result = repairer.repair([_finding("seg-out")], **OPTS)
    (action,) = result.actions
    repairer.save(board)
    # One axial trace from the pad centre to the relocated via; the via leg is gone.
    assert _segments(board) == {"seg-in"}
    assert _end(board, "seg-in") == [(100.0, 100.0), AXIAL]
    assert _via_at(board, VIA) == AXIAL
    assert not repairer.off_angle_tracks()
    assert _straight_is_clean(board)
    saved = MaskCopperRepairer(board)
    assert saved.plane_contact_zones(VIA) == {ZONE}
    assert saved.moved_geometry(action).contains(Point(*AXIAL))
    assert saved.moved_geometry(action).contains(Point(100.0, 100.6))
    # The collapsed leg is accounted for, so nothing reads as a lost track.
    before = MaskCopperRepairer(_board(tmp_path / "orig"))
    assert saved.disconnected_copper_nets(before, {"GND"}, removed={"seg-out"}) == set()
    assert saved.disconnected_copper_nets(before, {"GND"}) == {"GND"}
    # Undo restores both legs and the via exactly.
    undo = MaskCopperRepairer(board)
    assert undo.undo_action(action)
    undo.save(board)
    assert _segments(board) == {"seg-in", "seg-out"}
    assert _end(board, "seg-in") == [(99.9995, 100.0), ELBOW]
    assert _end(board, "seg-out") == [ELBOW, VIA_AT]
    assert _via_at(board, VIA) == VIA_AT


def test_finding_on_the_pad_leg_takes_the_same_escape(tmp_path):
    # Reported on the inner leg as an overlapping pass-through instead.
    board = _board(tmp_path)
    repairer = MaskCopperRepairer(board)
    result = repairer.repair([_finding("seg-in", PASS_THROUGH)], **OPTS)
    assert result.repaired == 1 and not result.unrepaired
    assert isinstance(result.actions[0], MaskEscapeAction)
    repairer.save(board)
    assert _end(board, "seg-in") == [(100.0, 100.0), AXIAL]
    assert _segments(board) == {"seg-in"}


def test_via_without_a_plane_keeps_the_ordinary_repairs(tmp_path):
    # A signal via is not this repair's topology: the recentre path still runs.
    board = _board(tmp_path, zone="")
    result = MaskCopperRepairer(board).repair([_finding("seg-out")], **OPTS)
    assert result.repaired == 1
    assert isinstance(result.actions[0], MaskRepairAction)
    assert result.actions[0].action == "recentre"


# ---------------------------------------------------------------------------
# Destination choice
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "obstacle",
    [BACK_SIGNAL, INNER_SIGNAL, BACK_MASK_PAD, NPTH],
    ids=["b.cu-track", "in2.cu-track", "b.mask-opening", "npth-hole"],
)
def test_obstructed_axial_site_takes_the_diagonal_exit(tmp_path, obstacle):
    board = _board(tmp_path, ESCAPE + "\n" + obstacle)
    repairer = MaskCopperRepairer(board)
    result = repairer.repair([_finding("seg-out")], **OPTS)
    assert result.repaired == 1 and not result.unrepaired, obstacle
    repairer.save(board)
    start, end = _end(board, "seg-in")
    assert start == (100.0, 100.0)
    assert _via_at(board, VIA) == end
    assert end == pytest.approx(DIAGONAL, abs=6e-5)
    # Exactly 45 degrees, and the diagonal is the nearer diagonal destination.
    assert is_45_aligned(end[0] - start[0], end[1] - start[1])
    assert end[0] == end[1]
    assert math.dist(end, VIA_AT) == pytest.approx(0.4967, abs=1e-3)
    assert _straight_is_clean(board)
    assert MaskCopperRepairer(board).plane_contact_zones(VIA) == {ZONE}


def test_every_destination_beyond_the_displacement_limit_declines(tmp_path):
    board = _board(tmp_path)
    original = board.read_bytes()
    result = MaskCopperRepairer(board).repair(
        [_finding("seg-out")], max_displacement=0.4, clearance_mm=0.127
    )
    assert result.repaired == 0
    assert [(u.uuid, u.reason) for u in result.unrepaired] == [
        ("seg-out", "exceeds_max_displacement")
    ]
    assert board.read_bytes() == original


def test_pad_slit_floor_refuses_a_destination_that_would_open_a_slit(tmp_path):
    # The axial site leaves the via 0.200 mm from its pad and the diagonal
    # 0.162 mm; a 0.25 mm same-net slit floor refuses both, the fab's 0.15 mm
    # (1 oz JLCPCB) admits the axial one first.
    rules = get_profile("jlcpcb").get_design_rules(4)
    assert rules.min_smd_pad_clearance_mm == pytest.approx(0.15)
    board = _board(tmp_path)
    result = MaskCopperRepairer(board).repair([_finding("seg-out")], design_rules=rules, **OPTS)
    assert result.repaired == 1
    assert (result.actions[0].new_x, result.actions[0].new_y) == AXIAL

    strict = rules.__class__(**{**rules.__dict__, "min_smd_pad_clearance_mm": 0.25})
    board = _board(tmp_path / "strict")
    original = board.read_bytes()
    result = MaskCopperRepairer(board).repair([_finding("seg-out")], design_rules=strict, **OPTS)
    assert result.repaired == 0
    assert [(u.uuid, u.reason) for u in result.unrepaired] == [("seg-out", "would_open_slit")]
    assert "0.200mm slit" in result.unrepaired[0].detail
    assert board.read_bytes() == original


def test_holes_of_every_net_crowd_the_relocated_drill(tmp_path):
    # An NPTH hole beside each destination: ``_via_project_obstacles`` skips
    # NPTH pads, the authored hole spacing still refuses both sites.
    second = (
        NPTH.replace("H1", "H2")
        .replace("(at 99.75 101.2)", f"(at {DIAGONAL[0] + 0.5:.4f} {DIAGONAL[1]:.4f})")
        .replace("pad-h1", "pad-h2")
    )
    board = _board(tmp_path, ESCAPE, extra=NPTH + "\n" + second)
    original = board.read_bytes()
    result = MaskCopperRepairer(board).repair([_finding("seg-out")], **OPTS)
    assert result.repaired == 0
    assert [(u.uuid, u.reason) for u in result.unrepaired] == [
        ("seg-out", "would_violate_clearance")
    ]
    assert "hole spacing" in result.unrepaired[0].detail and "H1" in result.unrepaired[0].detail
    assert board.read_bytes() == original


def test_same_net_via_drill_beside_the_axial_site_moves_the_exit_diagonal(tmp_path):
    # A same-net GND via 0.45 mm from the axial site: its drill would sit
    # 0.15 mm from the relocated one (below the 0.25 mm authored spacing), so
    # the axial site is refused and the diagonal taken.
    board = _board(tmp_path, ESCAPE + "\n" + _via("gnd-2", (99.75, 101.2)))
    repairer = MaskCopperRepairer(board)
    result = repairer.repair([_finding("seg-out")], **OPTS)
    assert result.repaired == 1
    repairer.save(board)
    assert _via_at(board, VIA) == pytest.approx(DIAGONAL, abs=6e-5)
    assert _via_at(board, "gnd-2") == (99.75, 101.2)


def test_a_rule_area_forbidding_vias_at_the_axial_site_moves_the_exit_diagonal(tmp_path):
    # The area covers the axial site alone; the original via sits clear of it.
    board = _board(tmp_path, ESCAPE, zone=PLANE + "\n" + VIA_KEEPOUT)
    repairer = MaskCopperRepairer(board)
    result = repairer.repair([_finding("seg-out")], **OPTS)
    assert result.repaired == 1, result.unrepaired
    repairer.save(board)
    assert _via_at(board, VIA) == pytest.approx(DIAGONAL, abs=6e-5)


def test_a_rule_area_both_destinations_would_enter_declines(tmp_path):
    # A second area covers the lower part of the diagonal site; neither area
    # touches the original via, so each move would newly enter one.
    second = (
        '  (zone (net 0) (net_name "") (layer "F.Cu") (uuid "area-vias-2") '
        "(keepout (vias not_allowed)) (priority 3) "
        "(polygon (pts (xy 100.5 100.5) (xy 101.2 100.5) (xy 101.2 100.85) (xy 100.5 100.85))))"
    )
    board = _board(tmp_path, ESCAPE, zone=PLANE + "\n" + VIA_KEEPOUT + "\n" + second)
    original = board.read_bytes()
    result = MaskCopperRepairer(board).repair([_finding("seg-out")], **OPTS)
    assert result.repaired == 0
    assert [(u.uuid, u.reason) for u in result.unrepaired] == [("seg-out", "would_violate_keepout")]
    assert board.read_bytes() == original


# ---------------------------------------------------------------------------
# Declines that preserve the joint
# ---------------------------------------------------------------------------


def test_second_layer_track_on_the_via_declines_and_preserves_the_joint(tmp_path):
    back = _seg("back-leg", VIA_AT, (103.0, 101.2), layer="B.Cu")
    board = _board(tmp_path, ESCAPE + "\n" + back)
    original = board.read_bytes()
    repairer = MaskCopperRepairer(board)
    result = repairer.repair([_finding("seg-out")], **OPTS)
    assert result.repaired == 0 and not result.actions
    assert [(u.uuid, u.reason) for u in result.unrepaired] == [
        ("seg-out", "via_has_other_connection")
    ]
    assert "back-leg" in result.unrepaired[0].detail and "B.Cu" in result.unrepaired[0].detail
    assert not repairer.modified and board.read_bytes() == original


def test_track_merely_touching_the_annulus_counts_as_a_connection(tmp_path):
    # A back-layer track with no endpoint at the via whose copper meets the
    # annulus mid-run is a joint the straightening must not break.
    back = _seg("back-tap", (100.3, 101.9), (100.3, 101.5), layer="B.Cu")
    board = _board(tmp_path, ESCAPE + "\n" + back)
    original = board.read_bytes()
    result = MaskCopperRepairer(board).repair([_finding("seg-out")], **OPTS)
    assert result.repaired == 0
    assert result.unrepaired[0].reason == "via_has_other_connection"
    assert "back-tap" in result.unrepaired[0].detail
    assert board.read_bytes() == original


def test_branch_at_the_elbow_declines(tmp_path):
    branch = _seg("branch", ELBOW, (99.3, 100.4))
    board = _board(tmp_path, ESCAPE + "\n" + branch)
    original = board.read_bytes()
    result = MaskCopperRepairer(board).repair([_finding("seg-out")], **OPTS)
    assert result.repaired == 0
    assert [(u.uuid, u.reason) for u in result.unrepaired] == [("seg-out", "elbow_has_branch")]
    assert "branch" in result.unrepaired[0].detail
    assert board.read_bytes() == original


@pytest.mark.parametrize("target", ["via", "leg"])
def test_locked_via_or_leg_declines_without_moving_anything(tmp_path, target):
    copper = ESCAPE
    if target == "via":
        copper = ESCAPE.replace(_via(VIA, VIA_AT), _via(VIA, VIA_AT, locked=True))
    else:
        copper = ESCAPE.replace(
            "(segment (start 99.9995 100.702)", "(segment locked (start 99.9995 100.702)"
        )
    board = _board(tmp_path, copper)
    original = board.read_bytes()
    result = MaskCopperRepairer(board).repair([_finding("seg-out")], **OPTS)
    assert result.repaired == 0
    assert result.unrepaired[0].reason == ("locked_via" if target == "via" else "locked_segment")
    assert board.read_bytes() == original


def test_generator_owned_leg_declines(tmp_path):
    generated = '\n  (generated (uuid gen-1) (type tuning_pattern) (members "seg-out"))'
    board = _board(tmp_path, ESCAPE, extra=generated)
    original = board.read_bytes()
    result = MaskCopperRepairer(board).repair([_finding("seg-out")], **OPTS)
    assert result.repaired == 0
    assert result.unrepaired[0].reason == "locked_segment"
    assert board.read_bytes() == original


# ---------------------------------------------------------------------------
# fix-drc: refill verification, rollback and reporting
# ---------------------------------------------------------------------------


def test_fix_drc_keeps_the_straightened_escape_and_reports_its_parts(tmp_path, monkeypatch, capsys):
    board = _board(tmp_path)
    before = _report(_finding("seg-out"))
    clean = _report()
    refilled = _refill(monkeypatch)
    code = _run(monkeypatch, board, [before, clean, clean], extra=("--format", "json"))
    assert code == 0
    outcome = json.loads(capsys.readouterr().out)["mask_copper"]
    assert outcome["repaired"] == 1
    (entry,) = outcome["actions"]
    assert entry["action"] == "straighten_escape" and not entry["reverted"]
    assert entry["segment_uuid"] == entry["via_uuid"] == VIA
    assert entry["segments"] == ["seg-in", "seg-out"] and entry["plane_zones"] == [ZONE]
    assert entry["from"] == [100.4975, 101.2] and entry["to"] == [100.0, 101.2]
    assert entry["pad"] == "R2/2" and entry["net_name"] == "GND"
    assert refilled, "the plane was refilled before the escape was graded"
    assert _segments(board) == {"seg-in"} and _via_at(board, VIA) == AXIAL


def test_fix_drc_text_report_names_the_via_and_both_segments(tmp_path, monkeypatch, capsys):
    board = _board(tmp_path)
    _refill(monkeypatch)
    code = _run(monkeypatch, board, [_report(_finding("seg-out")), _report(), _report()])
    assert code == 0
    out = capsys.readouterr().out
    assert "MASK-TO-COPPER: 1/1" in out
    assert "[STRAIGHTEN_ESCAPE] GND pad R2/2" in out
    assert "via via-1; segments seg-in, seg-out -> one straight escape" in out


def test_fix_drc_dry_run_proposes_the_escape_rather_than_an_elbow_recentre(
    tmp_path, monkeypatch, capsys
):
    board = _board(tmp_path)
    original = board.read_bytes()
    _refill(monkeypatch)
    code = _run(
        monkeypatch,
        board,
        [_report(_finding("seg-out"))],
        extra=("--dry-run", "--format", "json"),
    )
    assert code == 0
    outcome = json.loads(capsys.readouterr().out)["mask_copper"]
    assert [a["action"] for a in outcome["actions"]] == ["straighten_escape"]
    assert outcome["actions"][0]["segments"] == ["seg-in", "seg-out"]
    assert board.read_bytes() == original


def test_fix_drc_reverts_the_escape_when_the_refilled_plane_no_longer_reaches_the_via(
    tmp_path, monkeypatch, capsys
):
    board = _board(tmp_path)
    original = board.read_bytes()

    def shrink(candidate: Path) -> None:
        # The refill leaves the plane clear of the relocated via.
        repairer = MaskCopperRepairer(candidate)
        pts = repairer._zone_by_uuid(ZONE).find("filled_polygon").find("pts")
        pts.children[:] = [SExp.list("xy", *xy) for xy in ((95, 95), (96, 95), (96, 96), (95, 96))]
        repairer.save()

    _refill(monkeypatch, shrink)
    code = _run(
        monkeypatch,
        board,
        [_report(_finding("seg-out")), _report(), _report()],
        extra=("--format", "json"),
    )
    assert code != 0
    outcome = json.loads(capsys.readouterr().out)["mask_copper"]
    assert outcome["repaired"] == 0
    assert [(u["uuid"], u["reason"]) for u in outcome["unrepaired"]] == [
        (VIA, "plane_contact_lost")
    ]
    assert board.read_bytes() == original


def test_fix_drc_reverts_the_escape_when_its_finding_persists_on_the_straight_trace(
    tmp_path, monkeypatch
):
    board = _board(tmp_path)
    original = board.read_bytes()
    _refill(monkeypatch)
    before = _report(_finding("seg-out"))
    # After the move the error names the reused leg: the same opening, so the
    # straight trace did not read as a clean entry.
    still = _report(_finding("seg-in"))
    code = _run(monkeypatch, board, [before, still, still])
    assert code != 0
    assert board.read_bytes() == original


def test_foreign_copper_the_axial_trace_would_reach_moves_the_exit_diagonal(tmp_path):
    # The SIG stub clears the via leg; the straight axial trace would run into
    # it, so that site is refused with the rule it breaks and the diagonal taken.
    board = _board(tmp_path, ESCAPE + "\n" + SIG_BESIDE_THE_EXIT)
    result = MaskCopperRepairer(board).repair([_finding("seg-out")], **OPTS)
    assert result.repaired == 1 and not result.unrepaired
    assert (result.actions[0].new_x, result.actions[0].new_y) == pytest.approx(DIAGONAL, abs=6e-5)

    # With the diagonal site crowded as well, the axial refusal is reported.
    diagonal_side = _seg("sig-diag", (101.35, 100.5488), (101.35, 100.7), net=2)
    board = _board(tmp_path / "both", ESCAPE + "\n" + SIG_BESIDE_THE_EXIT + "\n" + diagonal_side)
    original = board.read_bytes()
    result = MaskCopperRepairer(board).repair([_finding("seg-out")], **OPTS)
    assert result.repaired == 0
    assert [(u.uuid, u.reason) for u in result.unrepaired] == [
        ("seg-out", "would_violate_clearance")
    ]
    assert "SIG" in result.unrepaired[0].detail
    assert board.read_bytes() == original


def test_fix_drc_reports_the_escape_with_pad_connectivity_checked(tmp_path, monkeypatch, capsys):
    board = _board(tmp_path)
    feed = iter([_report(_finding("seg-out")), _report(), _report()])
    last = [_report()]

    def fake_python_drc(*args, **kwargs):
        last[0] = next(feed, last[0])
        return last[0]

    monkeypatch.setattr(fix_drc_cmd, "_run_python_drc", fake_python_drc)
    monkeypatch.setattr(
        fix_drc_cmd, "_mask_native_state", lambda path: fix_drc_cmd._MaskNativeState()
    )
    monkeypatch.setattr(fix_drc_cmd, "_mask_native_pad_groups", lambda candidate: [])
    _refill(monkeypatch)
    code = fix_drc_cmd.main(
        [str(board), "--only", "mask-copper", "--max-displacement", "1.0", "--format", "json"]
    )
    assert code == 0
    outcome = json.loads(capsys.readouterr().out)["mask_copper"]
    assert outcome["repaired"] == 1 and not outcome["actions"][0]["reverted"]
    assert _via_at(board, VIA) == AXIAL
