"""Regression tests for repair_mask_copper gap checks on two-pad resolved lands.

Issue #10801: ``MaskCopperRepairer._pad_mask_openings`` carries the resolved
enclosing land in ``MaskOpening.copper`` (#10784), matching ``mask_to_copper``
for a terminal written as a copper-only outer land enclosing a same-number
masked inner pad (#10758).  Before this fix, three gap checks in
``drc/repair_mask_copper.py`` refused any disjoint leg closer than
``required + margin_mm`` outright without consulting ``clean_own_pad_entry``:

* ``_swapped_elbow_unclear``
* ``_slide_swapped_elbow_along_lead``
* ``_via_elbow_or_tail_plan``

And ``_other_opening_reason`` iterated over all pads in ``_openings()`` without
filtering for pads that actually open a mask on the judged layer, so the
maskless outer land pad itself triggered ``would_approach_other_opening`` and
``would_leave_own_pad`` while repairing its own terminal's aperture.

Every case uses the #10758 / #10784 two-pad fixture (1.30 x 4.30 mm copper-only
U1/29 land enclosing a 1.00 x 4.00 mm masked U1/29 pad, 0.15 mm GND track ending
on the land 0.0375 mm short of the opening), paired with an ordinary-pad control
(inner pad only) and non-clean / overlap controls.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from shapely.geometry import LineString

from kicad_tools.drc.repair_mask_copper import (
    MaskCopperRepairer,
    MaskRepairResult,
    _SwappedElbow,
)
from tests.test_mask_copper_own_pad_probe_10784 import (
    APERTURE,
    CAP_INTO_OPENING,
    CROSSING,
    FOOTPRINT,
    LAND,
    POLICY,
    SHORT_OF_OPENING,
    TWO_PAD_WIDTH,
)

REQUIRED = POLICY.clearance_mm  # 0.09 mm
MARGIN = 0.02

#: Disjoint from INNER_SHAPE by the same 0.0375 mm as SHORT_OF_OPENING,
#: passes across OUTER_SHAPE with both endpoints outside it (not an entry).
PARALLEL_PASS_THROUGH = ((100.6125, 97.0), (100.6125, 103.0))


def _pcb(
    tmp_path: Path,
    *,
    two_pad: bool,
    copper: str,
    extra_footprints: str = "",
    name: str = "board.kicad_pcb",
) -> Path:
    outer_pad = (
        f'    (pad "29" smd rect (at 0 0) (size 1.3 4.3) (layers "F.Cu") (zone_connect 2)\n'
        f'      (net 1 "GND") (uuid "{LAND}"))\n'
        if two_pad
        else ""
    )
    inner_pad = (
        f'    (pad "29" smd rect (at 0 0) (size 1.0 4.0) (layers "F.Cu" "F.Mask") '
        f'(net 1 "GND") (uuid "{APERTURE}"))'
    )
    text = f"""(kicad_pcb (version 20241229) (generator "probe") (generator_version "8.0")
  (general (thickness 1.6))
  (paper "A4")
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (38 "B.Mask" user) (39 "F.Mask" user)
    (44 "Edge.Cuts" user))
  (setup (pad_to_mask_clearance 0))
  (net 0 "")
  (net 1 "GND")
  (footprint "Package_SO:EP" (layer "F.Cu") (at 100 100) (uuid "{FOOTPRINT}")
    (property "Reference" "U1" (at 0 -6 0) (layer "F.SilkS")
      (effects (font (size 1 1) (thickness 0.15)))
      (uuid "10000000-0000-0000-0000-0000000000a1"))
{outer_pad}{inner_pad}
  )
{extra_footprints}
{copper}
  (gr_rect (start 90 85) (end 110 115) (stroke (width 0.1) (type default)) (fill none)
    (layer "Edge.Cuts") (uuid "10000000-0000-0000-0000-0000000000e1"))
)
"""
    path = tmp_path / name
    path.write_text(text)
    return path


def _seg(
    uid: str, start: tuple[float, float], end: tuple[float, float], width: float = TWO_PAD_WIDTH
) -> str:
    return (
        f"  (segment (start {start[0]} {start[1]}) (end {end[0]} {end[1]}) "
        f'(width {width}) (layer "F.Cu") (net 1) (uuid "{uid}"))'
    )


def _via(uid: str, at: tuple[float, float], size: float = 0.6, drill: float = 0.3) -> str:
    return (
        f"  (via (at {at[0]} {at[1]}) (size {size}) (drill {drill}) "
        f'(layers "F.Cu" "B.Cu") (net 1) (uuid "{uid}"))'
    )


def _elbow(
    first: tuple[tuple[float, float], tuple[float, float]],
    second: tuple[tuple[float, float], tuple[float, float]],
    width: float = TWO_PAD_WIDTH,
) -> _SwappedElbow:
    return _SwappedElbow(
        uuid="seg-1",
        tag="end",
        elbow=first[1],
        anchor=first[0],
        width=width,
        other_uuid="seg-2",
        other_tag="start",
        other_elbow=second[0],
        other_width=width,
        far=second[1],
        corner=first[1],
        other_corner=second[0],
    )


# --- Site 1: _swapped_elbow_unclear ------------------------------------------


def test_swapped_elbow_unclear_accepts_clean_short_land_entry_on_two_pad(tmp_path):
    """A 0.15 mm leg ending on the outer land 0.0375 mm short of the opening is clear."""
    first = ((101.8125, 103.0), (101.8125, 100.0))
    path = _pcb(
        tmp_path,
        two_pad=True,
        copper=_seg("seg-1", *first) + "\n" + _seg("seg-2", *SHORT_OF_OPENING),
    )
    repairer = MaskCopperRepairer(path)
    pads = repairer._openings()
    swap = _elbow(first, SHORT_OF_OPENING)
    assert repairer._swapped_elbow_unclear(swap, APERTURE, "F.Cu", pads, REQUIRED, MARGIN) is False


def test_swapped_elbow_unclear_still_refuses_short_gap_on_ordinary_pad(tmp_path, monkeypatch):
    """Without an enclosing land, the exact same 0.0375 mm gap stays refused."""
    from kicad_tools.validate import mask_copper

    called = []
    real = mask_copper.clean_own_pad_entry

    def spy(*args, **kwargs):
        called.append(True)
        return real(*args, **kwargs)

    monkeypatch.setattr(mask_copper, "clean_own_pad_entry", spy)
    first = ((101.8125, 103.0), (101.8125, 100.0))
    path = _pcb(
        tmp_path,
        two_pad=False,
        copper=_seg("seg-1", *first) + "\n" + _seg("seg-2", *SHORT_OF_OPENING),
    )
    repairer = MaskCopperRepairer(path)
    pads = repairer._openings()
    swap = _elbow(first, SHORT_OF_OPENING)
    assert repairer._swapped_elbow_unclear(swap, APERTURE, "F.Cu", pads, REQUIRED, MARGIN) is True
    assert called == []


def test_swapped_elbow_unclear_refuses_non_clean_short_gap_on_two_pad(tmp_path):
    """A disjoint pass-through at 0.0375 mm gap across the outer land is still refused."""
    first = ((102.0, 97.0), PARALLEL_PASS_THROUGH[0])
    path = _pcb(
        tmp_path,
        two_pad=True,
        copper=_seg("seg-1", *first) + "\n" + _seg("seg-2", *PARALLEL_PASS_THROUGH),
    )
    repairer = MaskCopperRepairer(path)
    pads = repairer._openings()
    swap = _elbow(first, PARALLEL_PASS_THROUGH)
    assert repairer._swapped_elbow_unclear(swap, APERTURE, "F.Cu", pads, REQUIRED, MARGIN) is True


@pytest.mark.parametrize(
    "second, expected_unclear",
    [
        (CAP_INTO_OPENING, False),
        (CROSSING, True),
    ],
)
def test_swapped_elbow_unclear_overlap_branch_unchanged_on_two_pad(
    tmp_path, second, expected_unclear
):
    """Legs overlapping the opening still go through the existing overlap branch."""
    first = ((second[0][0], 103.0), second[0])
    path = _pcb(
        tmp_path, two_pad=True, copper=_seg("seg-1", *first) + "\n" + _seg("seg-2", *second)
    )
    repairer = MaskCopperRepairer(path)
    pads = repairer._openings()
    swap = _elbow(first, second)
    assert (
        repairer._swapped_elbow_unclear(swap, APERTURE, "F.Cu", pads, REQUIRED, MARGIN)
        is expected_unclear
    )


# --- Site 2: _slide_swapped_elbow_along_lead ---------------------------------


def _slide_board_and_swap(tmp_path: Path, *, two_pad: bool):
    # First leg runs vertically at x=101.8125; second leg runs horizontally to
    # far=(100.5625, 100.0) (cap overlaps INNER_SHAPE right edge 100.50 by 0.0125 mm);
    # lead continues from (100.5625, 100.0) into pad centre (100.0, 100.0).
    # Sliding far out along the lead by 0.05 mm puts new_far at (100.6125, 100.0),
    # giving second_moved == SHORT_OF_OPENING (gap 0.0375 mm short of opening).
    # Clearing the opening by required + margin (0.11 mm) would require sliding
    # to x = 100.685 mm (displacement 0.1225 mm > max_displacement = 0.06 mm).
    anchor = (101.8125, 103.0)
    elbow = (101.8125, 100.0)
    far = (100.5625, 100.0)
    lead_end = (100.0, 100.0)
    copper = "\n".join(
        [
            _seg("seg-1", anchor, elbow),
            _seg("seg-2", elbow, far),
            _seg("seg-lead", far, lead_end),
        ]
    )
    path = _pcb(tmp_path, two_pad=two_pad, copper=copper)
    swap = _SwappedElbow(
        uuid="seg-1",
        tag="end",
        elbow=elbow,
        anchor=anchor,
        width=TWO_PAD_WIDTH,
        other_uuid="seg-2",
        other_tag="start",
        other_elbow=elbow,
        other_width=TWO_PAD_WIDTH,
        far=far,
        corner=elbow,
        other_corner=elbow,
    )
    return path, swap


@pytest.mark.parametrize("warning_clearance", [None, POLICY.warning_clearance_mm])
def test_slide_swapped_elbow_accepts_short_land_entry_on_two_pad(tmp_path, warning_clearance):
    """Sliding the elbow joint onto the outer land (0.0375 mm short of opening) succeeds."""
    path, swap = _slide_board_and_swap(tmp_path, two_pad=True)
    repairer = MaskCopperRepairer(path)
    pads = repairer._openings()
    result = MaskRepairResult()
    applied = repairer._slide_swapped_elbow_along_lead(
        swap,
        APERTURE,
        "F.Cu",
        "GND",
        pads,
        result,
        max_displacement=0.06,
        dry_run=True,
        clearance_mm=0.1,
        required=REQUIRED,
        margin_mm=MARGIN,
        warning_clearance_mm=warning_clearance,
        touched=set(),
    )
    assert applied is True
    assert result.repaired == 1


def test_slide_swapped_elbow_stops_at_exact_short_of_opening_gap_on_two_pad(tmp_path):
    """Starting one 0.005 mm step inside SHORT_OF_OPENING lands at the exact 0.0375 mm gap."""
    anchor = (101.8125, 103.0)
    elbow = (101.8125, 100.0)
    far = (100.6075, 100.0)
    lead_end = (100.0, 100.0)
    copper = "\n".join(
        [
            _seg("seg-1", anchor, elbow),
            _seg("seg-2", elbow, far),
            _seg("seg-lead", far, lead_end),
        ]
    )
    path = _pcb(tmp_path, two_pad=True, copper=copper)
    swap = _SwappedElbow(
        uuid="seg-1",
        tag="end",
        elbow=elbow,
        anchor=anchor,
        width=TWO_PAD_WIDTH,
        other_uuid="seg-2",
        other_tag="start",
        other_elbow=elbow,
        other_width=TWO_PAD_WIDTH,
        far=far,
        corner=elbow,
        other_corner=elbow,
    )
    repairer = MaskCopperRepairer(path)
    pads = repairer._openings()
    result = MaskRepairResult()
    applied = repairer._slide_swapped_elbow_along_lead(
        swap,
        APERTURE,
        "F.Cu",
        "GND",
        pads,
        result,
        max_displacement=0.006,
        dry_run=True,
        clearance_mm=0.1,
        required=REQUIRED,
        margin_mm=MARGIN,
        warning_clearance_mm=POLICY.warning_clearance_mm,
        touched=set(),
    )
    assert applied is True
    assert result.repaired == 1
    assert result.actions[0].displacement_mm == pytest.approx(0.005, abs=1e-6)


def test_slide_swapped_elbow_still_refuses_short_gap_on_ordinary_pad(tmp_path):
    """On an ordinary pad, the same 0.06 mm slide budget cannot clear the opening."""
    path, swap = _slide_board_and_swap(tmp_path, two_pad=False)
    repairer = MaskCopperRepairer(path)
    pads = repairer._openings()
    result = MaskRepairResult()
    applied = repairer._slide_swapped_elbow_along_lead(
        swap,
        APERTURE,
        "F.Cu",
        "GND",
        pads,
        result,
        max_displacement=0.06,
        dry_run=True,
        clearance_mm=0.1,
        required=REQUIRED,
        margin_mm=MARGIN,
        warning_clearance_mm=POLICY.warning_clearance_mm,
        touched=set(),
    )
    assert applied is False
    assert result.repaired == 0


# --- Site 3: _via_elbow_or_tail_plan -----------------------------------------


def _via_plan_case(
    tmp_path: Path,
    *,
    two_pad: bool,
    seg_start: tuple[float, float],
    via_at: tuple[float, float],
    via_centre: tuple[float, float],
):
    copper = "\n".join(
        [
            _seg("seg-entry", seg_start, via_at),
            _via("via-1", via_at),
        ]
    )
    path = _pcb(tmp_path, two_pad=two_pad, copper=copper)
    repairer = MaskCopperRepairer(path)
    pads = repairer._openings()
    joined = repairer._anchored_ends(via_at[0], via_at[1], "GND")
    assert joined is not None and len(joined) == 1
    return repairer._via_elbow_or_tail_plan(
        joined,
        via_at,
        via_centre,
        size=0.6,
        net_name="GND",
        openings=[APERTURE],
        pads=pads,
        required=REQUIRED,
        margin_mm=MARGIN,
        max_displacement=1.5,
        touched_by_action=set(),
    )


def test_via_elbow_or_tail_plan_accepts_short_land_entry_on_two_pad(tmp_path):
    """Collinear via slide leaving SHORT_OF_OPENING (0.0375 mm gap) on outer land is accepted."""
    plan = _via_plan_case(
        tmp_path,
        two_pad=True,
        seg_start=SHORT_OF_OPENING[1],  # (100.6125, 100.0) on outer land
        via_at=(101.5, 100.0),
        via_centre=SHORT_OF_OPENING[0],  # (101.8125, 100.0)
    )
    assert plan is not None


def test_via_elbow_or_tail_plan_still_refuses_short_gap_on_ordinary_pad(tmp_path):
    """Without an enclosing land, the exact same 0.0375 mm gap plan is refused."""
    plan = _via_plan_case(
        tmp_path,
        two_pad=False,
        seg_start=SHORT_OF_OPENING[1],
        via_at=(101.5, 100.0),
        via_centre=SHORT_OF_OPENING[0],
    )
    assert plan is None


def test_via_elbow_or_tail_plan_refuses_non_clean_short_gap_on_two_pad(tmp_path):
    """A collinear slide whose leg runs parallel 0.0375 mm beside the opening is still refused."""
    plan = _via_plan_case(
        tmp_path,
        two_pad=True,
        seg_start=PARALLEL_PASS_THROUGH[0],  # (100.6125, 97.0)
        via_at=(100.6125, 102.5),
        via_centre=PARALLEL_PASS_THROUGH[1],  # (100.6125, 103.0)
    )
    assert plan is None


def test_via_elbow_or_tail_plan_overlap_branch_unchanged_on_two_pad(tmp_path):
    """A leg whose cap overlaps the opening still passes through the overlap branch."""
    plan = _via_plan_case(
        tmp_path,
        two_pad=True,
        seg_start=CAP_INTO_OPENING[1],  # (100.55, 100.0), cap inside opening
        via_at=(101.5, 100.0),
        via_centre=CAP_INTO_OPENING[0],
    )
    assert plan is not None


# --- Pass-through guard: _other_opening_reason -------------------------------


def test_other_opening_reason_ignores_maskless_enclosing_land_on_approach_and_leave(tmp_path):
    """The maskless outer land pad must not block repairs to its own terminal's aperture."""
    other_fp = (
        '  (footprint "Package_SO:R" (layer "F.Cu") (at 105 100) '
        '(uuid "10000000-0000-0000-0000-000000000099")\n'
        '    (property "Reference" "R2" (at 0 -2 0) (layer "F.SilkS"))\n'
        '    (pad "1" smd rect (at 0 0) (size 1.0 1.0) (layers "F.Cu" "F.Mask") '
        '(net 1 "GND") (uuid "10000000-0000-0000-0000-000000000091"))\n'
        "  )"
    )
    path = _pcb(
        tmp_path,
        two_pad=True,
        copper=_seg("seg-1", *SHORT_OF_OPENING),
        extra_footprints=other_fp,
    )
    repairer = MaskCopperRepairer(path)
    pads = repairer._openings()

    # Approaching LAND (moving a leg onto OUTER_SHAPE, ending 0.0375 mm short of APERTURE)
    # while repairing APERTURE must NOT be refused as approaching "another opening".
    old_shape = LineString([(101.8125, 100.0), (100.80, 100.0)]).buffer(
        TWO_PAD_WIDTH / 2, quad_segs=16
    )
    new_shape = LineString(SHORT_OF_OPENING).buffer(TWO_PAD_WIDTH / 2, quad_segs=16)
    assert (
        repairer._other_opening_reason(
            [APERTURE],
            [(old_shape, new_shape, "F.Cu")],
            [((100.80, 100.0), (100.6125, 100.0), frozenset({"F.Cu"}))],
            pads,
            REQUIRED,
            0.2,
        )
        is None
    )

    # Moving a joint off OUTER_SHAPE while repairing APERTURE must NOT trigger would_leave_own_pad.
    assert (
        repairer._other_opening_reason(
            [APERTURE],
            [],
            [((100.6125, 100.0), (100.80, 100.0), frozenset({"F.Cu"}))],
            pads,
            REQUIRED,
            0.2,
        )
        is None
    )

    # Conversely, when repairing a DIFFERENT opening (R2/1), pulling an endpoint off U1/29's
    # outer land MUST still be refused as would_leave_own_pad.
    refusal = repairer._other_opening_reason(
        ["10000000-0000-0000-0000-000000000091"],
        [],
        [((100.6125, 100.0), (100.80, 100.0), frozenset({"F.Cu"}))],
        pads,
        REQUIRED,
        0.2,
    )
    assert refusal is not None and refusal[0] == "would_leave_own_pad"

    # And approaching R2/1's real mask opening while repairing APERTURE is still refused.
    r2_old = LineString([(103.5, 100.0), (104.2, 100.0)]).buffer(TWO_PAD_WIDTH / 2, quad_segs=16)
    r2_new = LineString([(103.5, 100.0), (104.4, 100.0)]).buffer(TWO_PAD_WIDTH / 2, quad_segs=16)
    r2_refusal = repairer._other_opening_reason(
        [APERTURE],
        [(r2_old, r2_new, "F.Cu")],
        [],
        pads,
        REQUIRED,
        0.2,
    )
    assert r2_refusal is not None and r2_refusal[0] == "would_approach_other_opening"


# --- Traced pass-through guard: _opening_model_refusal -----------------------


def test_opening_model_refusal_agrees_with_inner_aperture_gap_on_two_pad(tmp_path):
    """_opening_model_refusal compares against APERTURE's opening polygon and does not refuse."""
    path = _pcb(tmp_path, two_pad=True, copper=_seg("seg-1", *SHORT_OF_OPENING))
    repairer = MaskCopperRepairer(path)
    pads = repairer._openings()
    copper = LineString(SHORT_OF_OPENING).buffer(TWO_PAD_WIDTH / 2, quad_segs=16)
    assert (
        repairer._opening_model_refusal([(APERTURE, 0.0375)], copper, pads, touched=False) is None
    )
