"""A weld via's ring keeps the checker's reach off its served pad's opening (Issue #9424).

``kct check --mfr`` examines every conductor within the cited mask policy's
advisory tier (0.15 mm on jlcpcb) *plus the plot's construction budget* of a
pad's mask opening. Board 05's ``+5V`` U2.16 weld was seated at the site the
plane-via reservation planned -- the pad's clearance-halo edge, its ring
0.150 mm from the opening -- and read as a ``mask_to_copper`` warning. The
weld now steps such a site outward by the least written move, after signal
routing, so the keep-out the route negotiated against does not move.
"""

from __future__ import annotations

import math

import pytest
from shapely.geometry import Point, box

from kicad_tools.cli.stitch_cmd import PadInfo, StitchResult, TrackSegment, calculate_via_stub
from kicad_tools.router.via_clearance import (
    own_pad_ring_holds,
    own_pad_ring_seats,
    same_net_pad_mask_ring_clearance,
)

VIA_SIZE = 0.6
CLEARANCE = 0.2
TRACK_HALF = 0.1
RING = same_net_pad_mask_ring_clearance(0.15)

#: Board 05's U2.16: a 1.5 x 0.45 mm pad whose opening (0.05 mm margin) ends
#: at x = 142.15, and the reserved site 0.45 mm further east -- the via's
#: ring 0.15 mm from the opening, the advisory tier to the micrometre.
PAD_X, PAD_Y = 141.35, 103.58
SITE = (142.60, 103.58)
OPENING = box(140.55, 103.305, 142.15, 103.855)


def _pad() -> PadInfo:
    return PadInfo(
        reference="U2",
        pad_number="16",
        net_number=1,
        net_name="+5V",
        x=PAD_X,
        y=PAD_Y,
        layer="F.Cu",
        width=1.5,
        height=0.45,
    )


def _ring(seat: tuple[float, float]) -> float:
    return OPENING.distance(Point(*seat)) - VIA_SIZE / 2


def _track(x: float) -> TrackSegment:
    return TrackSegment(
        start_x=x,
        start_y=102.0,
        end_x=x,
        end_y=105.0,
        width=2 * TRACK_HALF,
        layer="F.Cu",
        net_number=2,
    )


# -- the seat rule --------------------------------------------------------------


def test_precondition_the_site_sits_at_the_bare_advisory_tier():
    assert math.isclose(_ring(SITE), 0.15, abs_tol=1e-9)
    assert pytest.approx(0.1751) == RING


def test_rule_off_returns_the_site():
    assert own_pad_ring_seats(SITE, (PAD_X, PAD_Y), VIA_SIZE, None, RING) == [SITE]
    assert own_pad_ring_seats(SITE, (PAD_X, PAD_Y), VIA_SIZE, OPENING, 0.0) == [SITE]


def test_a_site_whose_ring_holds_is_returned_unchanged():
    clear = (142.80, 103.58)
    assert own_pad_ring_holds(clear, VIA_SIZE, OPENING, RING)
    assert own_pad_ring_seats(clear, (PAD_X, PAD_Y), VIA_SIZE, OPENING, RING) == [clear]


def test_a_short_site_takes_the_least_written_step_outward():
    # 0.01 and 0.02 mm leave the ring inside the reach; 0.03 mm clears it.
    assert not own_pad_ring_holds((142.61, 103.58), VIA_SIZE, OPENING, RING)
    assert not own_pad_ring_holds((142.62, 103.58), VIA_SIZE, OPENING, RING)
    assert own_pad_ring_seats(SITE, (PAD_X, PAD_Y), VIA_SIZE, OPENING, RING) == [(142.63, 103.58)]


def test_the_step_follows_the_pad_to_site_ray():
    # Off the pad's axis: 0.125 mm from the opening, 0.05 mm short of the ring.
    diagonal = (142.41, 104.19)
    assert math.isclose(_ring(diagonal), 0.1245, abs_tol=1e-3)
    assert not own_pad_ring_holds(diagonal, VIA_SIZE, OPENING, RING)
    (seat,) = own_pad_ring_seats(diagonal, (PAD_X, PAD_Y), VIA_SIZE, OPENING, RING)
    assert seat != diagonal
    assert own_pad_ring_holds(seat, VIA_SIZE, OPENING, RING)
    assert seat == (round(seat[0], 2), round(seat[1], 2))
    # Further from the pad centre, along the same ray (to within the writer's
    # rounding of the stepped seat).
    ux, uy = diagonal[0] - PAD_X, diagonal[1] - PAD_Y
    sx, sy = seat[0] - PAD_X, seat[1] - PAD_Y
    assert math.hypot(sx, sy) > math.hypot(ux, uy)
    assert abs(sx * uy - sy * ux) / math.hypot(ux, uy) < 0.01


def test_a_site_that_cannot_clear_within_the_travel_is_dropped():
    # The via copper overlaps the opening by 0.15 mm: 0.33 mm of travel.
    deep = (142.30, 103.58)
    assert not own_pad_ring_holds(deep, VIA_SIZE, OPENING, RING)
    assert own_pad_ring_seats(deep, (PAD_X, PAD_Y), VIA_SIZE, OPENING, RING) == []
    (seat,) = own_pad_ring_seats(deep, (PAD_X, PAD_Y), VIA_SIZE, OPENING, RING, max_travel_mm=0.4)
    assert seat == (142.63, 103.58)
    assert own_pad_ring_holds(seat, VIA_SIZE, OPENING, RING)


# -- the stitcher ---------------------------------------------------------------


def test_a_short_reserved_site_is_seated_at_its_least_step():
    placed = calculate_via_stub(
        _pad(),
        0.5,
        VIA_SIZE,
        [],
        CLEARANCE,
        trace_width=0.2,
        preferred_positions=[(142.605, 103.58)],
        own_pad_opening=OPENING,
        own_pad_mask_clearance=RING,
    )
    assert placed is not None
    via_x, via_y, corner = placed
    assert (via_x, via_y) == (142.63, 103.58)
    assert corner is None  # still one straight leg from the pad
    assert _ring((via_x, via_y)) >= RING


def test_without_an_opening_the_reserved_site_is_seated_as_planned():
    placed = calculate_via_stub(
        _pad(),
        0.5,
        VIA_SIZE,
        [],
        CLEARANCE,
        trace_width=0.2,
        preferred_positions=[(142.605, 103.58)],
    )
    assert placed is not None
    assert placed[:2] == SITE


def test_a_site_whose_step_is_blocked_never_falls_back_to_the_short_seat():
    # The raw site clears the foreign track by 0.02 mm; its step does not.
    track_x = 142.63 + VIA_SIZE / 2 + TRACK_HALF + CLEARANCE - 0.01
    unrefined = calculate_via_stub(
        _pad(),
        0.5,
        VIA_SIZE,
        [],
        CLEARANCE,
        trace_width=0.2,
        other_net_tracks=[_track(track_x)],
        preferred_positions=[(142.605, 103.58)],
    )
    assert unrefined is not None and unrefined[:2] == SITE

    placed = calculate_via_stub(
        _pad(),
        0.5,
        VIA_SIZE,
        [],
        CLEARANCE,
        trace_width=0.2,
        other_net_tracks=[_track(track_x)],
        preferred_positions=[(142.605, 103.58)],
        own_pad_opening=OPENING,
        own_pad_mask_clearance=RING,
    )
    assert placed is not None
    assert placed[:2] != SITE
    assert placed[:2] != (142.63, 103.58)
    assert _ring(placed[:2]) >= RING
    assert abs(placed[0] - track_x) - VIA_SIZE / 2 - TRACK_HALF >= CLEARANCE - 1e-9


def test_an_offset_candidate_with_a_short_ring_is_skipped():
    # A wide opening (0.4 mm margin) reaches the first historical east
    # offset, 0.5 mm past the pad's bounding dimension: ring 0.1 mm. The
    # next direction at that offset clears the opening and is taken instead.
    wide = box(PAD_X - 0.75 - 0.4, PAD_Y - 0.225 - 0.4, PAD_X + 0.75 + 0.4, PAD_Y + 0.225 + 0.4)
    east = round(PAD_X + 0.75 + 0.5, 2)
    assert not own_pad_ring_holds((east, PAD_Y), VIA_SIZE, wide, RING)

    stock = calculate_via_stub(_pad(), 0.5, VIA_SIZE, [], CLEARANCE)
    assert stock is not None and stock[:2] == (east, PAD_Y)

    placed = calculate_via_stub(
        _pad(),
        0.5,
        VIA_SIZE,
        [],
        CLEARANCE,
        own_pad_opening=wide,
        own_pad_mask_clearance=RING,
    )
    assert placed is not None
    assert placed[:2] == (PAD_X, round(PAD_Y + 0.75 + 0.5, 2))
    assert own_pad_ring_holds(placed[:2], VIA_SIZE, wide, RING)


# -- the closer -----------------------------------------------------------------


def _weld(monkeypatch, tmp_path, closer, width, lands):
    from kicad_tools.cli import stitch_cmd
    from kicad_tools.router import oracle_completion as oc

    calls: list[dict] = []

    def fake_run_stitch(pcb_path, net_names, **kwargs):
        calls.append(kwargs)
        return StitchResult(pcb_name=pcb_path.name, target_nets=list(net_names))

    monkeypatch.setattr(stitch_cmd, "run_stitch", fake_run_stitch)
    monkeypatch.setattr(oc, "_weld_pad_openings", lambda path, only: lands)
    monkeypatch.setattr(closer, "weld_clearance", lambda path, pads: closer.clearance)
    attempt = oc.ClosureAttempt()
    welded = closer._weld_group(
        tmp_path / "b.kicad_pcb", ["+5V"], {"+5V": {"U2.16"}}, width, attempt, None, set()
    )
    assert welded == set()
    return calls


def test_the_weld_hands_the_stitch_its_ring_and_the_served_openings(monkeypatch, tmp_path):
    from kicad_tools.router.oracle_completion import PourLinkCloser

    closer = PourLinkCloser(
        via_size=VIA_SIZE,
        via_drill=0.3,
        clearance=CLEARANCE,
        trace_width=0.2,
        own_pad_mask_clearance=RING,
    )
    lands = {("U2.16", "F.Cu"): object()}
    (call,) = _weld(monkeypatch, tmp_path, closer, 0.2, lands)
    assert call["own_pad_mask_clearance"] == RING
    assert call["own_pad_openings"] is lands
    # The ring alone does not switch on the wide-entry guard's sibling pools.
    assert call["entry_lands"] is None
    assert call["mask_entry_clearance"] == 0.0


def test_a_weld_without_a_ring_resolves_no_openings(monkeypatch, tmp_path):
    from kicad_tools.router import oracle_completion as oc

    closer = oc.PourLinkCloser(
        via_size=VIA_SIZE, via_drill=0.3, clearance=CLEARANCE, trace_width=0.2
    )
    monkeypatch.setattr(
        oc, "_weld_pad_openings", lambda path, only: pytest.fail("openings resolved without a ring")
    )
    from kicad_tools.cli import stitch_cmd

    calls: list[dict] = []

    def fake_run_stitch(pcb_path, net_names, **kwargs):
        calls.append(kwargs)
        return StitchResult(pcb_name=pcb_path.name, target_nets=list(net_names))

    monkeypatch.setattr(stitch_cmd, "run_stitch", fake_run_stitch)
    monkeypatch.setattr(closer, "weld_clearance", lambda path, pads: closer.clearance)
    closer._weld_group(
        tmp_path / "b.kicad_pcb", ["+5V"], {"+5V": {"U2.16"}}, 0.2, oc.ClosureAttempt(), None, set()
    )
    (call,) = calls
    assert call["own_pad_mask_clearance"] == 0.0
    assert call["own_pad_openings"] is None
    assert call["entry_lands"] is None


def test_the_wide_entry_guard_still_reads_the_same_openings(monkeypatch, tmp_path):
    from kicad_tools.router.oracle_completion import PourLinkCloser

    closer = PourLinkCloser(
        via_size=VIA_SIZE,
        via_drill=0.3,
        clearance=CLEARANCE,
        trace_width=0.2,
        mask_entry_clearance=0.15,
    )
    lands = {("U2.16", "F.Cu"): object()}
    (call,) = _weld(monkeypatch, tmp_path, closer, 0.5, lands)
    assert call["entry_lands"] is lands
    assert call["own_pad_openings"] is None
