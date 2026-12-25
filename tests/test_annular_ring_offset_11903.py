"""Annular ring of a plated pad whose drill is offset from its copper (Issue #11903).

A ``(drill ... (offset X Y))`` moves a pad's copper off its hole.  The ``annular_ring``
rule reported every such pad ``annular_ring_incomplete`` at info, although an offset
always thins the ring on one side, and the older ``pth_annular_ring`` number ignores
the offset.  The rule now measures the shortest distance from the drill to the pad's
true copper boundary, less the drill's radius, signed negative once the drill reaches
past the copper.

These tests pin the measurement on the issue's fixture and its negative control, its
independence of the offset's sign and of pad and footprint rotation, the rounded
corner, oval drill and chamfered cut cases against hand calculations, the negative
ring, its agreement with the centred closed forms at offset zero, what stays
unmeasured, and the public ``kct check``.

Every number a ``kicad-cli`` also reports was measured on the CI-pinned image
(``kicad/kicad@sha256:1869356...``, KiCad 10.0.6) with an explicit ``annular_width``
floor in a ``.kicad_dru``; the differences are recorded in the rule's module
docstring, and ``test_pinned_kicad_cli_reports_the_recorded_figures`` keeps
``kicad-cli`` on that fixture.
"""

from __future__ import annotations

import json
import math
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from shapely.geometry import LineString, Point

from kicad_tools.cli.check_cmd import main as check_main
from kicad_tools.geometry.copper import pad_board_center, pad_copper_outline
from kicad_tools.manufacturers import get_profile
from kicad_tools.schema.pcb import PCB
from kicad_tools.sexp import parse_string
from kicad_tools.validate.rules.annular_ring import (
    INCOMPLETE_RULE_ID,
    RULE_ID,
    check_annular_ring,
    pad_ring,
)
from kicad_tools.validate.rules.annular_ring import _offset_ring as general_ring

# The 1 oz two-layer floors: the resolved PTH floor is the issue's 0.18 mm.
entry_1oz = get_profile("jlcpcb").get_dfm_entry(2, 1.0, 0.0).thresholds
via_danger_1oz = entry_1oz["annular_ring_via"].danger_mm
pth_danger_1oz = entry_1oz["annular_ring_pth"].danger_mm

SQRT2 = math.sqrt(2)
AT_CHAMFER = ", at a chamfered corner"

_LAYERS_2 = '(layers (0 "F.Cu" signal) (31 "B.Cu" signal))'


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


def pad(
    number,
    x,
    *,
    shape="rect",
    size=(1.2, 2.0),
    drill=1.0,
    offset=(0.0, 0.0),
    angle=None,
    extra="",
    drill_text=None,
):
    """A plated pad whose copper sits ``offset`` off its hole, as KiCad stores it."""
    at = f"(at {x} 0{f' {angle}' if angle is not None else ''})"
    if drill_text is not None:
        hole = drill_text
    else:
        hole = (
            f"(drill oval {drill[0]} {drill[1]}" if isinstance(drill, tuple) else f"(drill {drill}"
        )
        if offset != (0.0, 0.0):
            hole += f" (offset {offset[0]} {offset[1]})"
        hole += ")"
    return (
        f'(pad "{number}" thru_hole {shape} {at} (size {size[0]} {size[1]}) '
        f'{hole} (layers "*.Cu" "*.Mask") (net 1 "A") (uuid "p{number}") {extra})'
    )


def issue_pad(number="1", x=0, **overrides):
    """The issue's pad: 1.2 x 2.0 mm ``rect``, 1.0 mm drill, copper 0.1 mm along +x."""
    options = {"shape": "rect", "size": (1.2, 2.0), "drill": 1.0, "offset": (0.1, 0.0)}
    return pad(number, x, **{**options, **overrides})


def run(pcb, *, pth_danger_mm=pth_danger_1oz):
    return check_annular_ring(pcb, via_danger_1oz, pth_danger_mm).violations


def graded(pcb, **kwargs):
    return [v for v in run(pcb, **kwargs) if v.rule_id == RULE_ID]


def unmeasured(pcb, **kwargs):
    return [v for v in run(pcb, **kwargs) if v.rule_id == INCOMPLETE_RULE_ID]


def single(shape, size, drill, tokens="", angle=None, rotation=0):
    """The parsed pad of one board, for measuring a shape directly."""
    return (
        board(
            footprint(
                "J1",
                pad("1", 0, shape=shape, size=size, drill=drill, angle=angle, extra=tokens),
                rotation=rotation,
            )
        )
        .footprints[0]
        .pads[0]
    )


def chamfer(ratio, *corners, rounding=0.1):
    """The tokens of a ``roundrect`` whose listed corners carry a ``ratio`` cut."""
    selected = " ".join(corners) if corners else ""
    return f"(roundrect_rratio {rounding}) (chamfer_ratio {ratio}) (chamfer {selected})"


# ---------------------------------------------------------------------------
# The issue's fixture and its negative control.
# ---------------------------------------------------------------------------


def test_pinned_floor_is_the_recorded_1oz_table_entry():
    assert pth_danger_1oz == pytest.approx(0.18)


def test_the_issue_pad_is_one_error_with_a_zero_ring():
    """1.2 mm wide, 1.0 mm drill, copper 0.1 mm to the right: 0.6 - 0.1 - 0.5 = 0 mm."""
    pcb = board(footprint("J1", issue_pad()))
    assert [v.rule_id for v in run(pcb)] == [RULE_ID]
    (v,) = graded(pcb)
    assert v.severity == "error"
    assert v.actual_value == 0.0
    assert v.required_value == pytest.approx(0.18)
    assert v.message == (
        "PTH pad J1.1 (net 'A'): annular ring 0.0000mm is below the 0.1800mm "
        "danger floor (pad 1.200mm, drill 1.000mm)"
    )
    assert v.items == ("J1.1",)
    assert v.location == pytest.approx((0.0, 20.0))


def test_negative_control_is_clean_on_the_2layer_1oz_entry():
    """The same pad at 1.8 x 2.0 mm leaves 0.9 - 0.1 - 0.5 = 0.3 mm on the near side."""
    pcb = board(footprint("J1", issue_pad(size=(1.8, 2.0))))
    assert not run(pcb)


# ---------------------------------------------------------------------------
# The offset's sign and every rotation read alike.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("offset", "ring"),
    [
        ((0.1, 0.0), 0.0),  # the issue's offset
        ((-0.1, 0.0), 0.0),  # the same, toward the other side
        ((0.05, 0.05), 0.05),  # a diagonal offset thins x by 0.05
        ((-0.05, -0.05), 0.05),
        ((0.05, -0.05), 0.05),
    ],
    ids=["+x", "-x", "+x+y", "-x-y", "+x-y"],
)
@pytest.mark.parametrize(
    ("pad_angle", "fp_rotation"), [(None, 0), (90, 0), (0, 90), (37, 205), (-30, 300)]
)
def test_ring_neither_follows_the_offset_sign_nor_any_rotation(
    offset, ring, pad_angle, fp_rotation
):
    """The copper sits on the offset in the pad's own frame, so no angle enters."""
    cut_pad = issue_pad(offset=offset, angle=pad_angle)
    (v,) = graded(board(footprint("J1", cut_pad, rotation=fp_rotation)))
    assert v.severity == "error"
    assert v.actual_value == pytest.approx(ring, abs=1e-12)


@pytest.mark.parametrize(
    ("pad_angle", "fp_rotation"), [(None, 0), (0, 90), (37, 0), (1.4, 270), (45, 225)]
)
def test_an_offset_circle_pad_reads_exactly_0_4_at_any_rotation(pad_angle, fp_rotation):
    """2 x 2 mm ``circle``, 1.0 mm drill, 0.1 mm offset: 1.0 - 0.1 - 0.5 mm, to 1e-9."""
    disc = pad(
        "1", 0, shape="circle", size=(2.0, 2.0), drill=1.0, offset=(0.1, 0.0), angle=pad_angle
    )
    (v,) = graded(board(footprint("J1", disc, rotation=fp_rotation)), pth_danger_mm=0.5)
    assert v.severity == "error"
    assert v.actual_value == pytest.approx(0.4, abs=1e-9)


def test_a_diagonal_offset_reads_the_distance_to_the_circle():
    """The same disc, offset (-0.05, 0.05): 0.5 - 0.05 * sqrt(2) mm."""
    disc = pad("1", 0, shape="circle", size=(2.0, 2.0), drill=1.0, offset=(-0.05, 0.05), angle=14.4)
    (v,) = graded(board(footprint("J1", disc, rotation=33)), pth_danger_mm=0.5)
    assert v.actual_value == pytest.approx(0.5 - 0.05 * SQRT2, abs=1e-12)


# ---------------------------------------------------------------------------
# The true copper: a rounded corner, an oval drill, a chamfered cut.
# ---------------------------------------------------------------------------


def test_a_rounded_corner_nearer_than_any_side_is_what_is_graded():
    """1.6 mm ``roundrect`` with 0.4 mm rounds, 0.4 mm drill pushed 0.5 mm along both axes.

    The drill's centre sits 0.1 * sqrt(2) mm outside the round's own centre, so the
    round leaves 0.4 - 0.1 * sqrt(2) - 0.2 = 0.0586 mm.  The bounding formula
    ``(1.6 - 0.4) / 2`` says 0.1 mm, and so does a side-by-side reading
    ``(0.8 - 0.5) - 0.2``: both miss the corner, by 0.04 mm.
    """
    cornered = pad(
        "1",
        0,
        shape="roundrect",
        size=(1.6, 1.6),
        drill=0.4,
        offset=(0.5, 0.5),
        extra="(roundrect_rratio 0.25)",
    )
    (v,) = graded(board(footprint("J1", cornered)))
    assert v.severity == "error"
    assert v.actual_value == pytest.approx(0.4 - 0.1 * SQRT2 - 0.2, abs=1e-12)
    assert v.actual_value == pytest.approx(0.0586, abs=5e-5)
    assert AT_CHAMFER not in v.message
    # The corner reaches 0.1 * sqrt(2) - 0.1 mm farther than either straight reading.
    assert v.actual_value == pytest.approx(0.1 - (0.1 * SQRT2 - 0.1), abs=1e-12)
    # Turned, the corner is the same distance away.
    turned = pad(
        "1",
        0,
        shape="roundrect",
        size=(1.6, 1.6),
        drill=0.4,
        offset=(0.5, 0.5),
        angle=45,
        extra="(roundrect_rratio 0.25)",
    )
    (v,) = graded(board(footprint("J1", turned, rotation=30)))
    assert v.actual_value == pytest.approx(0.4 - 0.1 * SQRT2 - 0.2, abs=1e-12)


def test_a_side_beside_a_rounded_corner_still_sets_the_ring():
    """The same pad, offset (0.3, 0): the 0.8 mm side is 0.5 mm away, nearer than the round."""
    beside = pad(
        "1",
        0,
        shape="roundrect",
        size=(1.6, 1.6),
        drill=1.0,
        offset=(0.3, 0.0),
        extra="(roundrect_rratio 0.25)",
    )
    (v,) = graded(board(footprint("J1", beside)))
    assert v.actual_value == pytest.approx(0.8 - 0.3 - 0.5, abs=1e-12)


@pytest.mark.parametrize(
    ("shape", "size", "drill", "offset", "ring"),
    [
        # The slot's end-cap centre sits 0.4 mm from the pad's own: 0.6 - 0.4 - 0.3.
        ("oval", (2.0, 1.2), (1.0, 0.6), (0.6, 0.0), -0.1),
        # The same, lifted 0.05 mm: 0.6 - hypot(0.4, 0.05) - 0.3.
        ("oval", (2.0, 1.2), (1.0, 0.6), (0.6, 0.05), 0.3 - math.hypot(0.4, 0.05)),
        # End-cap centres 0.1 and 0.2 mm apart: 0.6 - hypot(0.1, 0.2) - 0.3.
        ("oval", (2.0, 1.2), (1.0, 0.6), (0.3, 0.2), 0.3 - math.hypot(0.1, 0.2)),
        # The same slot turned with a tall oval: 0.6 - hypot(0.2, 0.1) - 0.3.
        ("oval", (1.2, 2.0), (0.6, 1.0), (0.2, 0.3), 0.3 - math.hypot(0.2, 0.1)),
        # A straight side of a rect pad is the nearest copper: 0.6 - 0.3.
        ("rect", (2.0, 1.2), (1.0, 0.6), (0.1, 0.0), 0.3),
    ],
    ids=["past-the-end", "diagonal", "end-cap", "tall-oval", "rect-side"],
)
def test_an_oval_drill_is_measured_from_the_segment_between_its_ends(
    shape, size, drill, offset, ring
):
    """A 1.0 x 0.6 mm slot is a 0.2 mm half-length segment and a 0.3 mm radius."""
    slotted = pad("1", 0, shape=shape, size=size, drill=drill, offset=offset)
    (v,) = graded(board(footprint("J1", slotted)), pth_danger_mm=0.5)
    assert v.severity == "error"
    assert v.actual_value == pytest.approx(ring, abs=1e-12)
    assert v.message.endswith(f"(pad {min(size):.3f}mm, drill {drill[0]:.3f} x {drill[1]:.3f}mm)")


def test_a_slot_turned_with_its_pad_reads_the_same_end():
    slotted = pad(
        "1", 0, shape="oval", size=(2.0, 1.2), drill=(1.0, 0.6), offset=(0.6, 0.05), angle=37
    )
    (v,) = graded(board(footprint("J1", slotted, rotation=90)))
    assert v.actual_value == pytest.approx(0.3 - math.hypot(0.4, 0.05), abs=1e-12)


@pytest.mark.parametrize(
    ("offset", "ring", "at_chamfer"),
    [
        # The drill moves 0.1 mm toward the cut along the diagonal: 0.071 mm nearer.
        ((0.1, 0.0), 0.7 / SQRT2 - 0.5, True),
        # Away from the cut the 0.9 mm reach is still nearer than the 0.7 mm side.
        ((-0.1, 0.0), 0.9 / SQRT2 - 0.5, True),
        # Farther from the cut, the right and bottom sides (0.8 - 0.15 - 0.5) win.
        ((-0.15, -0.15), 0.15, False),
    ],
    ids=["toward-the-cut", "away-from-the-cut", "sides-nearest"],
)
def test_a_chamfered_cut_is_measured_from_its_line(offset, ring, at_chamfer):
    """The #11782 pad: 1.6 mm square, 0.1 ratio rounds, an 0.8 mm cut top-left, 1.0 mm drill."""
    cut = pad(
        "1",
        0,
        shape="roundrect",
        size=(1.6, 1.6),
        drill=1.0,
        offset=offset,
        extra=chamfer(0.5, "top_left"),
    )
    (v,) = graded(board(footprint("J1", cut)))
    assert v.severity == "error"
    assert v.actual_value == pytest.approx(ring, abs=1e-12)
    assert v.message.endswith(f"(pad 1.600mm, drill 1.000mm{AT_CHAMFER if at_chamfer else ''})")


def test_a_cut_and_an_oval_drill_with_an_offset():
    """The slot's end toward the cut sits at (-0.5, -0.2) in the copper's frame,
    0.1 / sqrt(2) mm from the cut's line ``u + v = -0.8``: 0.1 / sqrt(2) - 0.3."""
    cut = pad(
        "1",
        0,
        shape="roundrect",
        size=(1.6, 1.6),
        drill=(1.2, 0.6),
        offset=(0.2, 0.2),
        extra=chamfer(0.5, "top_left"),
    )
    measured = pad_ring(board(footprint("J1", cut)).footprints[0].pads[0])
    assert measured.ring == pytest.approx(0.1 / SQRT2 - 0.3, abs=1e-12)
    assert measured.at_chamfer


# ---------------------------------------------------------------------------
# A drill that reaches past the copper.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("offset", "ring"),
    [
        ((0.2, 0.0), -0.1),  # 0.6 - 0.2 - 0.5: the drill pokes 0.1 mm past the left side
        ((0.25, 0.25), -0.15),  # the left side is still the nearer one
        ((0.6, 0.0), -0.5),  # the drill's centre lands on the side: 0 - 0.5
        ((1.0, 0.0), -0.9),  # the centre is 0.4 mm outside: -(0.4) - 0.5
        ((3.0, 0.0), -2.9),  # farther out still, and never clean again
    ],
    ids=["pokes-out", "diagonal", "centre-on-edge", "centre-outside", "far-outside"],
)
def test_a_drill_reaching_past_the_copper_is_a_negative_ring_and_an_error(offset, ring):
    (v,) = graded(board(footprint("J1", issue_pad(offset=offset))))
    assert v.severity == "error"
    assert v.actual_value == pytest.approx(ring, abs=1e-12)
    assert v.message.startswith(f"PTH pad J1.1 (net 'A'): annular ring {ring:.4f}mm is below")


# ---------------------------------------------------------------------------
# At offset zero the general path is the centred closed form.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("shape", "size", "drill", "tokens"),
    [
        ("circle", (1.3, 1.3), 1.0, ""),
        ("circle", (2.0, 2.0), (1.2, 0.6), ""),
        ("rect", (1.2, 2.0), 1.0, ""),
        ("rect", (1.6, 1.6), (1.8, 0.6), ""),
        ("rect", (2.0, 1.0), 0.4, ""),
        ("oval", (2.0, 1.2), 1.0, ""),
        ("oval", (2.0, 1.2), (1.0, 0.6), ""),
        ("oval", (2.0, 1.2), (0.6, 1.0), ""),
        ("oval", (1.2, 2.0), (0.6, 1.4), ""),
        ("oval", (1.6, 1.6), 1.0, ""),
        ("obround", (1.2, 2.0), (1.2, 0.4), ""),
        ("roundrect", (1.2, 1.2), 1.0, ""),
        ("roundrect", (1.6, 1.6), 1.0, "(roundrect_rratio 0)"),
        ("roundrect", (1.6, 1.6), 1.0, "(roundrect_rratio 0.5)"),
        ("roundrect", (2.0, 1.6), (1.6, 0.6), "(roundrect_rratio 0.1)"),
        ("roundrect", (1.6, 1.6), 1.0, chamfer(0.5, "top_left")),
        ("roundrect", (2.0, 1.6), 0.4, chamfer(0.5, "bottom_right")),
        ("roundrect", (2.0, 1.6), (1.8, 0.6), chamfer(0.3, "top_left")),
        ("roundrect", (2.0, 1.0), 0.4, chamfer(0.5, "top_left")),
        ("roundrect", (1.2, 1.2), 1.0, chamfer(0.5, "top_left")),
        ("roundrect", (1.6, 1.6), 1.0, chamfer(0.7, "top_left")),
        ("roundrect", (1.6, 1.6), (1.2, 0.6), chamfer(0.5, "top_left")),
    ],
)
@pytest.mark.parametrize(("pad_angle", "fp_rotation"), [(None, 0), (30, 15), (0, 90)])
def test_at_offset_zero_the_general_path_is_the_centred_closed_form(
    shape, size, drill, tokens, pad_angle, fp_rotation
):
    measured = single(shape, size, drill, tokens, pad_angle, fp_rotation)
    closed = pad_ring(measured)
    assert closed.reason is None
    drill_x, drill_y = (
        (float(v) for v in measured.drill_size)
        if isinstance(drill, tuple)
        else (float(drill), float(drill))
    )
    ring, at_chamfer = general_ring(
        measured, float(size[0]), float(size[1]), drill_x, drill_y, 0.0, 0.0
    )
    assert ring == pytest.approx(closed.ring, abs=1e-9, rel=0)
    assert at_chamfer is closed.at_chamfer


# ---------------------------------------------------------------------------
# The frame is the copper outline's: the offset moves the copper, never the hole.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("shape", "size", "drill", "offset", "tokens", "pad_angle", "fp_rotation"),
    [
        ("rect", (1.2, 2.0), 1.0, (0.1, 0.3), "", None, 90),
        ("circle", (2.0, 2.0), 1.0, (0.2, -0.1), "", 37, 0),
        ("oval", (2.0, 1.2), 1.0, (-0.3, 0.1), "", 0, 200),
        ("roundrect", (1.6, 1.6), 0.6, (0.4, 0.4), "(roundrect_rratio 0.25)", 45, 45),
        ("roundrect", (2.0, 1.6), (1.4, 0.4), (0.2, -0.2), chamfer(0.4, "bottom_right"), -20, 120),
    ],
    ids=["rect", "circle", "oval", "rounds", "slot-cut"],
)
def test_general_path_agrees_with_the_copper_outline_where_that_is_exact(
    shape, size, drill, offset, tokens, pad_angle, fp_rotation
):
    """``pad_copper_outline`` places the copper on the rotated offset and leaves the
    hole on the anchor.  It draws arcs as 128-sided polygons, so the two agree only
    to its tessellation (about 0.0005 mm); the straight-edged cases agree to 1e-9."""
    text = footprint(
        "J1",
        pad(
            "1",
            0,
            shape=shape,
            size=size,
            drill=drill,
            offset=offset,
            angle=pad_angle,
            extra=tokens,
        ),
        rotation=fp_rotation,
    )
    fp = board(text).footprints[0]
    measured = pad_ring(fp.pads[0])
    assert measured.reason is None
    outline = pad_copper_outline(fp.pads[0], fp.position, fp.rotation)
    cx, cy = pad_board_center(fp.pads[0], fp.position, fp.rotation)
    drill_x, drill_y = drill if isinstance(drill, tuple) else (drill, drill)
    if drill_x == drill_y:
        centre = Point(cx, cy)
    else:
        # The slot's axis is the pad's long local axis, turned as the outline turns the copper.
        half = abs(drill_x - drill_y) / 2
        lx, ly = (half, 0.0) if drill_x > drill_y else (0.0, half)
        angle = math.radians(-(fp.pads[0].rotation or 0.0))
        ux, uy = (
            lx * math.cos(angle) - ly * math.sin(angle),
            lx * math.sin(angle) + ly * math.cos(angle),
        )
        centre = LineString([(cx - ux, cy - uy), (cx + ux, cy + uy)])
    oracle = outline.exterior.distance(centre) - min(drill_x, drill_y) / 2
    assert measured.ring == pytest.approx(oracle, abs=5e-4)
    if shape == "rect":
        assert measured.ring == pytest.approx(oracle, abs=1e-9)


# ---------------------------------------------------------------------------
# What stays unmeasured, and a malformed size.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "hole",
    ["(drill 1.0 (offset 0.1))", "(drill oval 1.0 0.6 (offset))"],
    ids=["missing-y", "empty-offset"],
)
def test_an_unreadable_offset_is_still_reported_incomplete(hole):
    unreadable = pad("1", 0, drill_text=hole)
    pcb = board(footprint("J1", unreadable))
    assert math.isnan(pcb.footprints[0].pads[0].drill_offset[1])
    assert not graded(pcb)
    (v,) = unmeasured(pcb)
    assert "1 plated pad(s) with an unreadable drill offset were not measured" in v.message
    assert v.message.endswith("not cleared: J1.1")


def test_a_padstack_pad_with_an_offset_stays_unmeasured():
    stacked = issue_pad(extra='(padstack (layer "B.Cu" (size 1.2)))')
    pcb = board(footprint("J1", stacked))
    assert not graded(pcb)
    (v,) = unmeasured(pcb)
    assert "1 plated pad(s) carrying a padstack were not measured" in v.message


@pytest.mark.parametrize("shape", ["custom", "trapezoid"])
def test_an_unmeasured_shape_with_an_offset_stays_unmeasured(shape):
    pcb = board(footprint("J1", issue_pad(shape=shape, size=(1.0, 1.0), drill=0.9)))
    assert not graded(pcb)
    (v,) = unmeasured(pcb)
    assert f"1 plated pad(s) of shape {shape!r} were not measured" in v.message


def test_an_offset_pad_with_a_malformed_size_is_reported_never_clean():
    bad_pad = SimpleNamespace(
        type="thru_hole",
        shape="rect",
        number="1",
        size=(math.nan, 2.0),
        drill=1.0,
        drill_size=None,
        drill_offset=(0.1, 0.0),
        layers=["*.Cu", "*.Mask"],
        position=(0.0, 0.0),
        net_number=1,
        net_name="A",
    )
    fp = SimpleNamespace(
        reference="J1", name="J1", position=(0.0, 20.0), rotation=0.0, pads=[bad_pad]
    )
    pcb = SimpleNamespace(vias=[], footprints=[fp], copper_layers=[], get_net=lambda n: None)
    (v,) = check_annular_ring(pcb, via_danger_1oz, pth_danger_1oz).violations
    assert v.rule_id == RULE_ID and v.severity == "error"
    assert math.isnan(v.actual_value)


def test_a_router_pad_without_a_source_node_has_no_cut_to_measure():
    """A duck-typed ``roundrect`` with no node keeps KiCad's default rounding and no cut."""
    primitive = SimpleNamespace(
        type="thru_hole",
        shape="roundrect",
        number="1",
        size=(1.6, 1.6),
        drill=1.0,
        drill_size=None,
        drill_offset=(0.1, 0.0),
        layers=["*.Cu", "*.Mask"],
        position=(0.0, 0.0),
        net_number=1,
        net_name="A",
    )
    measured = pad_ring(primitive)
    assert measured.ring == pytest.approx(0.8 - 0.1 - 0.5) and not measured.at_chamfer


def test_a_chamfer_list_on_another_shape_is_not_a_cut():
    """A 1.6 mm ``rect`` with the #11782 tokens: the side 0.7 mm away stands, no cut."""
    listed = pad(
        "1",
        0,
        shape="rect",
        size=(1.6, 1.6),
        drill=1.0,
        offset=(0.1, 0.0),
        extra=chamfer(0.5, "top_left"),
    )
    (v,) = graded(board(footprint("J1", listed)), pth_danger_mm=0.5)
    assert v.actual_value == pytest.approx(0.2)
    assert AT_CHAMFER not in v.message


@pytest.mark.parametrize(
    "tokens",
    [chamfer(0, "top_left"), chamfer(0.5), chamfer(0.5, "")],
    ids=["zero-ratio", "no-selection", "empty-selection"],
)
def test_a_listed_corner_with_no_cut_keeps_its_round(tokens):
    """As the copper outline draws it: the 0.8 mm side stays 0.7 mm from the drill."""
    listed = pad(
        "1",
        0,
        shape="roundrect",
        size=(1.6, 1.6),
        drill=1.0,
        offset=(0.1, 0.0),
        extra=tokens,
    )
    (v,) = graded(board(footprint("J1", listed)), pth_danger_mm=0.5)
    assert v.actual_value == pytest.approx(0.2)
    assert AT_CHAMFER not in v.message


# ---------------------------------------------------------------------------
# ``kct check`` end to end on the issue's fixture.
# ---------------------------------------------------------------------------

STACKUP_1OZ = """(setup (stackup
    (layer "F.Cu" (type "copper") (thickness 0.035))
    (layer "B.Cu" (type "copper") (thickness 0.035))))"""


def _write_fixture(tmp_path, *pads):
    path = tmp_path / "offset.kicad_pcb"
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
    """``kct check offset.kicad_pcb --mfr jlcpcb --only annular_ring --format json``."""
    rc, report = _cli(
        capsys, _write_fixture(tmp_path, issue_pad(), issue_pad("2", 6, offset=(-0.1, 0.0)))
    )
    assert rc == 2
    assert report["copper_weights"]["dfm_table"]["entry"] == "2layer_1oz"
    assert report["coverage"]["annular_ring"]["status"] == "checked"
    assert [v["rule_id"] for v in report["violations"]] == [RULE_ID, RULE_ID]
    for violation, item in zip(report["violations"], ("J1.1", "J1.2"), strict=True):
        assert violation["severity"] == "error"
        assert violation["items"] == [item]
        assert violation["actual_value"] == pytest.approx(0.0, abs=1e-12)
        assert violation["required_value"] == pytest.approx(0.18)


def test_cli_passes_the_negative_control_with_the_category_checked(tmp_path, capsys):
    rc, report = _cli(capsys, _write_fixture(tmp_path, issue_pad(size=(1.8, 2.0))))
    assert rc == 0
    assert report["violations"] == []
    assert report["coverage"]["annular_ring"]["status"] == "checked"


# ---------------------------------------------------------------------------
# The pinned ``kicad-cli`` on the same fixture: the figures the rule's module
# docstring records.
# ---------------------------------------------------------------------------


#: ``kicad-cli``'s marker where it reads about 0.005 mm inside a round.
_ROUND_COPPER = "round"


def _pinned_kicad_cli() -> str:
    """The kicad-cli to probe with; a hard failure when it is not the pinned release.

    Under ``KCT_KICAD_DOCKER=1`` the session fixture routes ``find_kicad_cli`` to
    the pinned image; CI installs the same release natively.  The probe is only
    meaningful against the version the figures were measured on.
    """
    import shutil
    import subprocess

    from kicad_tools.cli.kicad_toolchain import PINNED_KICAD_VERSION
    from kicad_tools.cli.runner import find_kicad_cli

    binary = find_kicad_cli() or shutil.which("kicad-cli")
    if binary is None:
        pytest.fail(
            f"pinned kicad-cli {PINNED_KICAD_VERSION} not found; set KCT_KICAD_DOCKER=1 "
            "to route through the pinned image"
        )
    version = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=120)
    if version.returncode != 0 or PINNED_KICAD_VERSION not in version.stdout:
        pytest.fail(f"kicad-cli at {binary} is not the pinned {PINNED_KICAD_VERSION}")
    return str(binary)


def _cut():
    """The #11782 pad's tokens: a 0.8 mm cut on the top-left corner."""
    return chamfer(0.5, "top_left")


def _probe(shape, size, drill, offset, rotation, ring, kicad=None, *, angle=None, extra=""):
    """One probe: its pad, the footprint rotation, this rule's ring and ``kicad-cli``'s figure.

    ``kicad`` is ``None`` where the two agree to the fourth decimal,
    ``_ROUND_COPPER`` where ``kicad-cli`` reads about 0.005 mm inside a round,
    and the recorded number where this rule's ring is negative and it reports
    another.
    """
    options = {
        "shape": shape,
        "size": size,
        "drill": drill,
        "offset": offset,
        "angle": angle,
        "extra": extra,
    }
    return options, rotation, ring, kicad


_PROBES = {
    "R1": _probe("rect", (1.2, 2.0), 1.0, (0.1, 0.0), 0, 0.0),
    "R6": _probe("rect", (1.2, 2.0), 1.0, (0.05, 0.05), 120, 0.05, angle=30),
    "R4": _probe("rect", (1.8, 2.0), 1.0, (0.1, 0.0), 0, 0.3),
    "Q6": _probe("roundrect", (1.6, 1.6), 1.0, (0.1, 0.0), 0, 0.2, extra="(roundrect_rratio 0.1)"),
    "K2": _probe("roundrect", (1.6, 1.6), 1.0, (-0.1, 0.0), 0, 0.9 / SQRT2 - 0.5, extra=_cut()),
    "S9": _probe("oval", (2.0, 1.2), (1.0, 0.6), (0.1, 0.1), 0, 0.2),
    "C1": _probe("circle", (2.0, 2.0), 1.0, (0.1, 0.0), 0, 0.4, _ROUND_COPPER),
    "C2": _probe("circle", (2.0, 2.0), 1.0, (0.1, 0.0), 90, 0.4, _ROUND_COPPER, angle=37),
    "Q1": _probe(
        "roundrect",
        (1.6, 1.6),
        0.4,
        (0.5, 0.5),
        0,
        0.2 - 0.1 * SQRT2,
        _ROUND_COPPER,
        extra="(roundrect_rratio 0.25)",
    ),
    "S4": _probe(
        "oval", (2.0, 1.2), (1.0, 0.6), (0.3, 0.2), 0, 0.3 - math.hypot(0.1, 0.2), _ROUND_COPPER
    ),
    "R2": _probe("rect", (1.2, 2.0), 1.0, (0.2, 0.0), 0, -0.1, 0.1000),
    "K1": _probe(
        "roundrect", (1.6, 1.6), 1.0, (0.1, 0.0), 0, 0.7 / SQRT2 - 0.5, 0.0050, extra=_cut()
    ),
    "R9": _probe("rect", (1.2, 2.0), 1.0, (1.0, 0.0), 0, -0.9, 0.0000),
    "Q4": _probe(
        "roundrect",
        (1.6, 1.6),
        1.0,
        (0.35, 0.35),
        0,
        -0.05,
        0.0342,
        extra="(roundrect_rratio 0.25)",
    ),
    "S2": _probe("oval", (2.0, 1.2), (1.0, 0.6), (0.6, 0.0), 0, -0.1, 0.0233),
}


@pytest.mark.pr_required
def test_pinned_kicad_cli_reports_the_recorded_figures(tmp_path):
    """Black-box: ``kicad-cli pcb drc`` with an explicit 0.6 mm ``annular_width``
    floor reports, for every probe, the figure the rule's module docstring records.

    A future KiCad that measures an offset drill differently flips these rows
    while the rule's own do not move, so the disagreement goes red instead of
    silent."""
    cli = _pinned_kicad_cli()
    from kicad_tools.cli.runner import run_drc

    footprints = [
        footprint(ref, pad("1", 0, **options), at=(6 * index, 10), rotation=rotation)
        for index, (ref, (options, rotation, _ring, _kicad)) in enumerate(_PROBES.items())
    ]
    text = f"""(kicad_pcb (version 20240108) (generator pcbnew)
  (general (thickness 1.6))
  {_LAYERS_2}
  (setup (pad_to_mask_clearance 0))
  (net 0 "") (net 1 "A")
  (gr_rect (start -3 5) (end {6 * len(_PROBES)} 15) (stroke (width 0.1) (type default)) (fill none) (layer "Edge.Cuts"))
  {"".join(footprints)}
)
"""
    board = tmp_path / "offset.kicad_pcb"
    board.write_text(text)
    (tmp_path / "offset.kicad_pro").write_text(
        json.dumps({"rule_severities": {"annular_width": "error"}})
    )
    (tmp_path / "offset.kicad_dru").write_text(
        '(version 1)\n(rule "offset probe" (constraint annular_width (min 0.6mm)))\n'
    )
    report = tmp_path / "offset.rpt.json"
    result = run_drc(
        board, output_path=report, format="json", schematic_parity=False, kicad_cli=Path(cli)
    )
    assert result.success, f"kicad-cli run failed: {result.stderr}"
    kicad = {}
    for violation in json.loads(report.read_text())["violations"]:
        if violation["type"] == "annular_width":
            reference = violation["items"][0]["description"].rstrip().split(" of ")[-1]
            kicad[reference] = float(
                re.search(r"actual (-?[\d.]+) mm", violation["description"]).group(1)
            )
    kct = {fp.reference: pad_ring(fp.pads[0]).ring for fp in PCB(parse_string(text)).footprints}
    assert set(kicad) == set(_PROBES), kicad
    for reference, (_options, _rotation, ring, recorded) in _PROBES.items():
        assert kct[reference] == pytest.approx(ring, abs=1e-9), reference
        if recorded is None:
            assert kicad[reference] == pytest.approx(kct[reference], abs=5e-5), reference
        elif recorded is _ROUND_COPPER:
            assert kicad[reference] - kct[reference] == pytest.approx(-0.005, abs=0.0004), reference
        else:
            assert kct[reference] < 0.0 <= recorded
            assert kicad[reference] == pytest.approx(recorded, abs=5e-5), reference
