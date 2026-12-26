"""Annular ring at a chamfered corner of a plated pad (Issue #11782).

A chamfer can be the closest copper edge to a centred drill.  The ``annular_ring``
rule graded a ``roundrect`` from its full width and height alone, so a corner cut
nearer than either side went unmeasured.  These tests pin the measurement on the
issue's fixture, its rotations and centred oval drills, the controls that must not
change, the unmeasured items that stay unmeasured, and the public ``kct check``.

Every number a ``kicad-cli`` also reports was measured on the CI-pinned image
(``kicad/kicad@sha256:1869356...``, KiCad 10.0.6) with the same explicit floor in a
``board.kicad_pro``; the two agree to the fourth decimal.
"""

from __future__ import annotations

import json
import math
from types import SimpleNamespace

import pytest
from shapely.geometry import LineString, Point

from kicad_tools.cli.check_cmd import main as check_main
from kicad_tools.geometry.copper import pad_board_center, pad_chamfer_cut, pad_copper_outline
from kicad_tools.manufacturers import get_profile
from kicad_tools.schema.pcb import PCB
from kicad_tools.sexp import parse_string
from kicad_tools.validate.rules.annular_ring import (
    INCOMPLETE_RULE_ID,
    RULE_ID,
    PadRing,
    check_annular_ring,
    pad_ring,
)

# The 1 oz two-layer floors: the resolved PTH floor is the issue's 0.18 mm.
entry_1oz = get_profile("jlcpcb").get_dfm_entry(2, 1.0, 0.0).thresholds
via_danger_1oz = entry_1oz["annular_ring_via"].danger_mm
pth_danger_1oz = entry_1oz["annular_ring_pth"].danger_mm

_LAYERS_2 = '(layers (0 "F.Cu" signal) (31 "B.Cu" signal))'

#: The issue's pad: 1.6 mm square, 0.8 mm cut on one corner.
CHAMFERED = "(roundrect_rratio 0.1) (chamfer_ratio 0.5) (chamfer top_left)"
PLAIN = "(roundrect_rratio 0.1)"
CUT_RING = 0.8 / math.sqrt(2) - 0.5  # 0.0657
AT_CHAMFER = ", at a chamfered corner"


def board(*items):
    return PCB(
        parse_string(
            """(kicad_pcb (version 20240108) (generator pcbnew)
      (general (thickness 1.6))
    """
            + _LAYERS_2
            + ' (net 0 "") (net 1 "A")\n'
            + "\n".join(items)
            + ")"
        )
    )


def footprint(ref, *pads, at=(0, 20), rotation=0):
    angle = f" {rotation}" if rotation else ""
    return (
        f'(footprint "T" (layer "F.Cu") (at {at[0]} {at[1]}{angle}) '
        f'(property "Reference" "{ref}")\n' + "\n".join(pads) + ")"
    )


def pad(number, x, *, shape="roundrect", size=(1.6, 1.6), drill=1.0, angle=None, extra=""):
    at = f"(at {x} 0{f' {angle}' if angle is not None else ''})"
    if isinstance(drill, tuple):
        drill_text = f"(drill oval {drill[0]} {drill[1]})"
    else:
        drill_text = f"(drill {drill})"
    return (
        f'(pad "{number}" thru_hole {shape} {at} (size {size[0]} {size[1]}) '
        f'{drill_text} (layers "*.Cu" "*.Mask") (net 1 "A") '
        f'(uuid "p{number}-{x}") {extra})'
    )


def chamfer(ratio, *corners, rounding=0.1):
    """The tokens of a ``roundrect`` whose listed corners carry a ``ratio`` cut."""
    selected = " ".join(corners) if corners else ""
    return f"(roundrect_rratio {rounding}) (chamfer_ratio {ratio}) (chamfer {selected})"


def run(pcb, *, pth_danger_mm=pth_danger_1oz):
    return check_annular_ring(pcb, via_danger_1oz, pth_danger_mm).violations


def graded(pcb, **kwargs):
    return [v for v in run(pcb, **kwargs) if v.rule_id == RULE_ID]


def unmeasured(pcb, **kwargs):
    return [v for v in run(pcb, **kwargs) if v.rule_id == INCOMPLETE_RULE_ID]


# ---------------------------------------------------------------------------
# The issue's pair, through the rule and through the public check.
# ---------------------------------------------------------------------------


def test_pinned_floors_are_the_recorded_1oz_table_entry():
    assert via_danger_1oz == pytest.approx(0.15)
    assert pth_danger_1oz == pytest.approx(0.18)


def test_the_cut_corner_is_graded_and_the_unchamfered_control_is_clean():
    """J1.1 reads 0.0657 mm where the bounding formula alone said 0.3000 mm."""
    pcb = board(footprint("J1", pad("1", 0, extra=CHAMFERED), pad("2", 6, extra=PLAIN)))
    (v,) = run(pcb)
    assert v.rule_id == RULE_ID
    assert v.severity == "error"
    assert v.items == ("J1.1",)
    assert v.actual_value == pytest.approx(CUT_RING)
    assert f"{v.actual_value:.4f}" == "0.0657"
    assert v.required_value == pytest.approx(0.18)
    assert f"{v.required_value:.4f}" == "0.1800"
    assert v.message == (
        "PTH pad J1.1 (net 'A'): annular ring 0.0657mm is below the 0.1800mm danger floor "
        "(pad 1.600mm, drill 1.000mm, at a chamfered corner)"
    )
    assert v.location == pytest.approx((0.0, 20.0))


def test_unchamfered_pad_alone_reports_nothing():
    assert not run(board(footprint("J1", pad("2", 0, extra=PLAIN))))


@pytest.mark.parametrize(
    ("pad_angle", "fp_rotation"), [(37, 0), (0, 90), (-30, 210), (45, 300)], ids=str
)
def test_pad_and_footprint_rotation_do_not_change_the_cut_corner_ring(pad_angle, fp_rotation):
    """The drill turns with the pad, so the cut is the same distance at any angle."""
    cut = pad("1", 0, angle=pad_angle, extra=CHAMFERED)
    (v,) = graded(board(footprint("J1", cut, rotation=fp_rotation)))
    assert v.severity == "error"
    assert v.actual_value == pytest.approx(CUT_RING)
    assert v.message.endswith("(pad 1.600mm, drill 1.000mm, at a chamfered corner)")


# ---------------------------------------------------------------------------
# Centred oval (slot) drills.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("drill", "reported"),
    [
        ((1.2, 0.6), "0.0536"),  # slot along x: the cut reaches the slot's end first
        ((0.6, 1.2), "0.0536"),  # the same slot along y
        ((1.3, 0.5), "0.0328"),
    ],
    ids=["x-slot", "y-slot", "long-x-slot"],
)
def test_centred_oval_drill_is_graded_to_the_cut_corner(drill, reported):
    (v,) = graded(board(footprint("J1", pad("1", 0, drill=drill, extra=CHAMFERED))))
    assert v.severity == "error"
    assert f"{v.actual_value:.4f}" == reported
    assert v.message.endswith(
        f"(pad 1.600mm, drill {drill[0]:.3f} x {drill[1]:.3f}mm, at a chamfered corner)"
    )


def test_rotated_slot_drill_reads_the_same_cut_corner():
    slot = pad("1", 0, drill=(1.2, 0.6), angle=45, extra=CHAMFERED)
    (v,) = graded(board(footprint("J1", slot, rotation=30)))
    assert f"{v.actual_value:.4f}" == "0.0536"


def test_slot_drill_whose_nearest_copper_is_a_straight_edge_keeps_the_bounding_ring():
    """2.0 x 1.6 pad, 1.8 x 0.6 slot, 0.48 mm cut: the 0.1 mm long-side ring wins."""
    shallow = chamfer(0.3, "top_left")
    wide = pad("1", 0, size=(2.0, 1.6), drill=(1.8, 0.6), extra=shallow)
    (v,) = graded(board(footprint("J1", wide)))
    assert v.actual_value == pytest.approx(0.1)
    assert AT_CHAMFER not in v.message


# ---------------------------------------------------------------------------
# The bounding formula stands wherever the cut is not the nearest copper.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "tokens",
    [
        chamfer(0.1, "top_left"),  # cut 0.16 mm: 0.5184 mm away, past the 0.3 mm edges
        "(roundrect_rratio 0.1) (chamfer top_left)",  # omitted ratio: 0.2, 0.4046 mm
        chamfer(0.5),  # a ratio without a selected corner
        chamfer(0.5, ""),  # an empty selection
        chamfer(0, "top_left"),  # a zero ratio: a square corner, no cut
    ],
    ids=["shallow", "default-ratio", "no-selection", "empty-selection", "zero-ratio"],
)
def test_without_a_cut_the_ring_is_the_bounding_ring(tokens):
    (v,) = graded(board(footprint("J1", pad("1", 0, extra=tokens))), pth_danger_mm=0.32)
    assert v.actual_value == pytest.approx(0.3)
    assert v.message.endswith("(pad 1.600mm, drill 1.000mm)")


@pytest.mark.parametrize("shape", ["rect", "oval", "circle"])
def test_only_roundrect_corners_are_cut(shape):
    """A ``(chamfer ...)`` list on another shape is not a cut, as in ``pad_copper_outline``."""
    (v,) = graded(
        board(footprint("J1", pad("1", 0, shape=shape, extra=CHAMFERED))), pth_danger_mm=0.32
    )
    assert v.actual_value == pytest.approx(0.3)
    assert AT_CHAMFER not in v.message


def test_shallow_cut_on_a_long_pad_leaves_the_straight_edge_nearest():
    """2.0 x 1.0 pad, 0.4 mm drill, 0.5 mm cut: the cut's line is 0.3071 mm away, past its own end."""
    long_pad = pad("1", 0, size=(2.0, 1.0), drill=0.4, extra=CHAMFERED)
    (v,) = graded(board(footprint("J1", long_pad)), pth_danger_mm=0.32)
    assert v.actual_value == pytest.approx(0.3)
    assert AT_CHAMFER not in v.message


def test_cut_corner_on_a_non_square_pad():
    """2.0 x 1.6 pad, 0.4 mm drill, 0.8 mm cut: the cut (0.5071) is nearer than the 0.6 mm short side."""
    wide = pad("1", 0, size=(2.0, 1.6), drill=0.4, extra=CHAMFERED)
    (v,) = graded(board(footprint("J1", wide)), pth_danger_mm=0.55)
    assert v.actual_value == pytest.approx(0.5071, abs=5e-5)
    assert v.message.endswith("(pad 1.600mm, drill 0.400mm, at a chamfered corner)")


@pytest.mark.parametrize(
    ("corners", "ratio", "reported"),
    [
        (("top_left", "bottom_right"), 0.4, "0.1788"),
        (("top_left", "top_right", "bottom_right", "bottom_left"), 0.5, "0.0657"),
    ],
    ids=["two-opposite", "all-four"],
)
def test_every_selected_corner_is_the_same_cut(corners, ratio, reported):
    (v,) = graded(board(footprint("J1", pad("1", 0, extra=chamfer(ratio, *corners)))))
    assert f"{v.actual_value:.4f}" == reported


def test_a_cut_reaching_into_the_drill_is_a_negative_ring():
    """1.2 mm pad, 1.0 mm drill, 0.6 mm cut: the drill pokes 0.0757 mm past the cut."""
    small = pad("1", 0, size=(1.2, 1.2), extra=CHAMFERED)
    (v,) = graded(board(footprint("J1", small)))
    assert v.severity == "error"
    assert v.actual_value == pytest.approx(0.6 / math.sqrt(2) - 0.5)
    assert v.message.startswith("PTH pad J1.1 (net 'A'): annular ring -0.0757mm is below")


# ---------------------------------------------------------------------------
# The closed form is the copper outline's own distance.
# ---------------------------------------------------------------------------


def _outline_ring(pad_obj, fp, drill):
    """The ring measured on the pad's copper outline: its nearest boundary point to the drill's centre shape, less the drill's radius."""
    outline = pad_copper_outline(pad_obj, fp.position, fp.rotation)
    cx, cy = pad_board_center(pad_obj, fp.position, fp.rotation)
    dx, dy = drill if isinstance(drill, tuple) else (drill, drill)
    if dx == dy:
        centre = Point(cx, cy)
        return outline.exterior.distance(centre) - dx / 2
    # A slot's axis is its long local axis, turned by the pad's absolute angle
    # the way ``pad_copper_outline`` turns the copper.
    half = abs(dx - dy) / 2
    lx, ly = (half, 0.0) if dx > dy else (0.0, half)
    angle = math.radians(-(pad_obj.rotation or 0.0))
    ux, uy = (
        lx * math.cos(angle) - ly * math.sin(angle),
        lx * math.sin(angle) + ly * math.cos(angle),
    )
    axis = LineString([(cx - ux, cy - uy), (cx + ux, cy + uy)])
    return outline.exterior.distance(axis) - min(dx, dy) / 2


@pytest.mark.parametrize(
    ("size", "drill", "ratio", "corner", "pad_angle", "fp_rotation"),
    [
        ((1.6, 1.6), 1.0, 0.5, "top_left", 0, 0),
        ((1.6, 1.6), 1.0, 0.4, "bottom_right", 30, 15),
        ((2.0, 1.6), (1.6, 0.6), 0.5, "top_left", 0, 0),
        ((1.6, 2.0), (0.6, 1.2), 0.5, "top_right", -20, 200),
        ((2.4, 1.2), 0.6, 0.5, "bottom_right", 0, 0),
        ((2.0, 1.6), (1.8, 0.6), 0.3, "top_left", 0, 0),
    ],
)
def test_closed_form_agrees_with_the_copper_outline(
    size, drill, ratio, corner, pad_angle, fp_rotation
):
    cut = pad("1", 0, size=size, drill=drill, angle=pad_angle, extra=chamfer(ratio, corner))
    fp = board(footprint("J1", cut, rotation=fp_rotation)).footprints[0]
    measured = pad_ring(fp.pads[0])
    assert measured.reason is None
    assert measured.ring == pytest.approx(_outline_ring(fp.pads[0], fp, drill), abs=1e-9)


# ---------------------------------------------------------------------------
# What stays unmeasured, and the cut source.
# ---------------------------------------------------------------------------


def test_offset_drill_on_a_cut_pad_is_measured_at_the_cut():
    """Issue #11903: the drill moves 0.1 mm toward the cut, which is 0.1/sqrt(2) nearer."""
    offset = (
        '(pad "1" thru_hole roundrect (at 0 0) (size 1.6 1.6) (drill 1.0 (offset 0.1 0)) '
        f'(layers "*.Cu" "*.Mask") (net 1 "A") (uuid "o") {CHAMFERED})'
    )
    pcb = board(footprint("J1", offset))
    measured = pad_ring(pcb.footprints[0].pads[0])
    assert measured.reason is None and measured.at_chamfer
    assert measured.ring == pytest.approx(CUT_RING - 0.1 / math.sqrt(2))
    assert measured.ring == pytest.approx(0.7 / math.sqrt(2) - 0.5)
    (v,) = graded(pcb)
    assert v.severity == "error"
    assert not unmeasured(pcb)


def test_unreadable_offset_on_a_cut_pad_stays_unmeasured():
    offset = (
        '(pad "1" thru_hole roundrect (at 0 0) (size 1.6 1.6) (drill 1.0 (offset 0.1)) '
        f'(layers "*.Cu" "*.Mask") (net 1 "A") (uuid "o") {CHAMFERED})'
    )
    pcb = board(footprint("J1", offset))
    assert pad_ring(pcb.footprints[0].pads[0]) == PadRing(
        None, "plated pad(s) with an unreadable drill offset", False
    )
    found = run(pcb)
    assert [v.rule_id for v in found] == [INCOMPLETE_RULE_ID]
    assert "1 plated pad(s) with an unreadable drill offset were not measured" in found[0].message


def test_padstack_pad_with_a_cut_stays_unmeasured():
    stacked = pad("1", 0, extra=CHAMFERED + ' (padstack (layer "B.Cu" (size 1.2)))')
    found = run(board(footprint("J1", stacked)))
    assert [v.rule_id for v in found] == [INCOMPLETE_RULE_ID]
    assert "1 plated pad(s) carrying a padstack were not measured" in found[0].message


def test_pad_without_a_source_node_has_no_cut_to_measure():
    """A router primitive pad carries no ``(chamfer ...)`` node: the bounding ring stands."""
    primitive = SimpleNamespace(
        type="thru_hole",
        shape="roundrect",
        number="1",
        size=(1.6, 1.6),
        drill=1.0,
        drill_size=None,
        drill_offset=(0.0, 0.0),
        layers=["*.Cu", "*.Mask"],
        position=(0.0, 0.0),
        net_number=1,
        net_name="A",
    )
    measured = pad_ring(primitive)
    assert measured.reason is None and not measured.at_chamfer
    assert measured.ring == pytest.approx(0.3)
    assert pad_chamfer_cut(None) == 0.0


@pytest.mark.parametrize(
    ("size", "tokens", "cut"),
    [
        ((1.6, 1.6), chamfer(0.5, "top_left"), 0.8),
        ((2.0, 1.0), chamfer(0.5, "top_left"), 0.5),  # a ratio of the short side
        ((1.6, 1.6), "(roundrect_rratio 0.1) (chamfer bottom_right)", 0.32),  # KiCad's default 0.2
        ((1.6, 1.6), chamfer(0.7, "top_left"), 1.12),
        ((1.6, 1.6), chamfer(0.5), 0.0),  # no selected corner
        ((1.6, 1.6), chamfer(0.5, ""), 0.0),  # an empty selection
        ((1.6, 1.6), chamfer(0, "top_left"), 0.0),
        ((1.6, 1.6), chamfer(-0.2, "top_left"), 0.0),
        ((1.6, 1.6), "", 0.0),
    ],
    ids=str,
)
def test_pad_chamfer_cut_reads_the_stored_cut(size, tokens, cut):
    node = parse_string(
        f'(pad "1" thru_hole roundrect (at 0 0) (size {size[0]} {size[1]}) (drill 1) {tokens})'
    )
    assert pad_chamfer_cut(node) == pytest.approx(cut)


def test_pad_chamfer_cut_needs_a_size():
    node = parse_string(
        f'(pad "1" thru_hole roundrect (at 0 0) (drill 1) {chamfer(0.5, "top_left")})'
    )
    assert pad_chamfer_cut(node) == 0.0


# ---------------------------------------------------------------------------
# ``kct check`` end to end on the issue's fixture.
# ---------------------------------------------------------------------------

STACKUP_1OZ = """(setup (stackup
    (layer "F.Cu" (type "copper") (thickness 0.035))
    (layer "B.Cu" (type "copper") (thickness 0.035))))"""


def _write_fixture(tmp_path, *pads):
    path = tmp_path / "chamfer.kicad_pcb"
    path.write_text(
        f"""(kicad_pcb (version 20240108) (generator pcbnew)
  (general (thickness 1.6))
  {_LAYERS_2}
  {STACKUP_1OZ}
  (net 0 "") (net 1 "A")
  {footprint("J1", *pads)}
)
"""
    )
    return path


def _cli(capsys, path):
    rc = check_main(
        [str(path), "--mfr", "jlcpcb", "--only", "annular_ring", "--drc-only", "--format", "json"]
    )
    out = capsys.readouterr().out
    return rc, json.loads(out[out.index("{") :])


def test_cli_grades_the_issue_fixture_under_the_resolved_1oz_floor(tmp_path, capsys):
    """``kct check chamfer.kicad_pcb --mfr jlcpcb --only annular_ring --format json``."""
    rc, report = _cli(
        capsys, _write_fixture(tmp_path, pad("1", 0, extra=CHAMFERED), pad("2", 6, extra=PLAIN))
    )
    assert rc == 2
    assert report["copper_weights"]["dfm_table"]["entry"] == "2layer_1oz"
    assert report["coverage"]["annular_ring"]["status"] == "checked"
    assert [v["rule_id"] for v in report["violations"]] == [RULE_ID]
    (v,) = report["violations"]
    assert v["severity"] == "error"
    assert v["items"] == ["J1.1"]
    assert v["actual_value"] == pytest.approx(CUT_RING)
    assert v["required_value"] == pytest.approx(0.18)
    assert "annular ring 0.0657mm" in v["message"]
    assert "0.1800mm danger floor" in v["message"]
    assert v["message"].endswith(AT_CHAMFER + ")")


def test_cli_passes_the_unchamfered_control(tmp_path, capsys):
    rc, report = _cli(capsys, _write_fixture(tmp_path, pad("2", 0, extra=PLAIN)))
    assert rc == 0
    assert report["violations"] == []
    assert report["coverage"]["annular_ring"]["status"] == "checked"


def test_cli_grades_the_full_chamfer_ratio(tmp_path, capsys):
    deep = pad("1", 0, drill=0.6, extra=chamfer(0.65, "top_left"))
    control = pad("2", 6, drill=0.6, extra=chamfer(0.5, "top_left"))
    rc, report = _cli(capsys, _write_fixture(tmp_path, deep, control))
    assert rc == 2
    assert report["coverage"]["annular_ring"]["status"] == "checked"
    (violation,) = report["violations"]
    assert violation["rule_id"] == RULE_ID
    assert violation["severity"] == "error"
    assert violation["items"] == ["J1.1"]
    assert violation["actual_value"] == pytest.approx(0.0960, abs=0.00005)
    assert violation["required_value"] == pytest.approx(0.18)
