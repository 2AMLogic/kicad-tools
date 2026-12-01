"""Synthetic PCB fixtures for the creepage engine/CLI tests (Issue #4327).

Each fixture is a minimal-but-real KiCad S-expression board so the tests
double as end-to-end ``PCB.load`` smoke tests.  The boards deliberately use
large millimetre gaps so the straight clearance and the slot-detour creepage
are numerically obvious and deterministic.
"""

from __future__ import annotations

_HEADER = """\
(kicad_pcb
  (version 20240108)
  (generator "test_creepage")
  (general (thickness 1.6))
  (paper "A4")
  (layers
    (0 "F.Cu" signal)
    (31 "B.Cu" signal)
    (36 "B.SilkS" user)
    (37 "F.SilkS" user)
    (38 "B.Mask" user)
    (39 "F.Mask" user)
    (44 "Edge.Cuts" user)
  )
  (setup (pad_to_mask_clearance 0))
  (net 0 "")
  (net 1 "L_MAINS")
  (net 2 "GND")
"""

# Outer board outline: rectangle (100,100) -> (140,120).
_OUTLINE = """\
  (gr_line (start 100 100) (end 140 100) (layer "Edge.Cuts") (width 0.1))
  (gr_line (start 140 100) (end 140 120) (layer "Edge.Cuts") (width 0.1))
  (gr_line (start 140 120) (end 100 120) (layer "Edge.Cuts") (width 0.1))
  (gr_line (start 100 120) (end 100 100) (layer "Edge.Cuts") (width 0.1))
"""

# Interior milled slot: a tall rectangle at x in [119.0, 121.0] (2 mm wide --
# wider than IEC 60664-1 dimension X so it is a detour, not a bridged groove),
# y in [103, 117], lying directly between the two pads (which sit at y=110).
_SLOT = """\
  (gr_line (start 119.0 103) (end 121.0 103) (layer "Edge.Cuts") (width 0.1))
  (gr_line (start 121.0 103) (end 121.0 117) (layer "Edge.Cuts") (width 0.1))
  (gr_line (start 121.0 117) (end 119.0 117) (layer "Edge.Cuts") (width 0.1))
  (gr_line (start 119.0 117) (end 119.0 103) (layer "Edge.Cuts") (width 0.1))
"""


def _footprint(ref: str, x: float, y: float, net_number: int, net_name: str) -> str:
    """A single-pad SMD footprint: 2x2 mm rect pad centered at (x, y)."""
    return f"""\
  (footprint "test:pad" (layer "F.Cu") (at {x} {y})
    (pad "1" smd rect (at 0 0) (size 2 2) (layers "F.Cu")
      (net {net_number} "{net_name}"))
  )
"""


def board_source(with_slot: bool) -> str:
    """Two 2x2 pads (L_MAINS at x=110, GND at x=130) inside a 40x20 board.

    Pad copper edges sit at x=111 (L_MAINS) and x=129 (GND), so the
    straight-line clearance is 18 mm.  When ``with_slot`` is True a milled
    slot lies on the straight path between them, so the creepage surface path
    must detour around it (creepage > clearance); otherwise creepage == 18.
    """
    parts = [_HEADER, _OUTLINE]
    if with_slot:
        parts.append(_SLOT)
    parts.append(_footprint("U1", 110, 110, 1, "L_MAINS"))
    parts.append(_footprint("U2", 130, 110, 2, "GND"))
    parts.append(")\n")
    return "".join(parts)


def board_selected_pairs_source() -> str:
    """Four pad nets plus a declared copperless net, for selected-pair tests (#10342).

    L_MAINS (x=110), SIG (x=120), AUX (x=125) and GND (x=130) are 2x2 mm F.Cu
    pads on one row; there is no slot, so each creepage equals its clearance
    (L_MAINS-GND 18 mm, SIG-GND 8 mm, AUX-GND 3 mm).  ``NOCU`` is declared but
    has no copper.
    """
    header = _HEADER.replace(
        '(net 2 "GND")', '(net 2 "GND")\n  (net 3 "SIG")\n  (net 4 "AUX")\n  (net 5 "NOCU")'
    )
    parts = [header, _OUTLINE]
    parts.append(_footprint("U1", 110, 110, 1, "L_MAINS"))
    parts.append(_footprint("U2", 130, 110, 2, "GND"))
    parts.append(_footprint("U3", 120, 110, 3, "SIG"))
    parts.append(_footprint("U4", 125, 110, 4, "AUX"))
    parts.append(")\n")
    return "".join(parts)


def board_close_hv_source() -> str:
    """Two 2x2 pads (L_MAINS at x=110, GND at x=113) -- a ~1 mm HV gap.

    Pad copper edges sit at x=111 (L_MAINS) and x=112 (GND), so the
    straight-line clearance (and, with no slot, the creepage) is ~1 mm -- far
    below any realistic IEC-derived mains requirement.  Used for the
    below-standard gate-FAIL path.
    """
    parts = [_HEADER, _OUTLINE]
    parts.append(_footprint("U1", 110, 110, 1, "L_MAINS"))
    parts.append(_footprint("U2", 113, 110, 2, "GND"))
    parts.append(")\n")
    return "".join(parts)


def board_two_pad_gap_source(
    gap_mm: float, hv_name: str = "HV_LINE", other_name: str = "SELV"
) -> str:
    """Two 2x2 mm pads ``gap_mm`` apart edge-to-edge (issue #7057 repro).

    ``hv_name`` sits at x=110 (copper edge x=111); ``other_name`` is placed so
    its copper edge sits at x=111+gap_mm.  No slot, so creepage == clearance
    == ``gap_mm`` for the pad pair.  Both pads are >= 9 mm from the board edge.
    """
    header = _HEADER.replace('(net 1 "L_MAINS")', f'(net 1 "{hv_name}")').replace(
        '(net 2 "GND")', f'(net 2 "{other_name}")'
    )
    parts = [header, _OUTLINE]
    parts.append(_footprint("J1", 110, 110, 1, hv_name))
    parts.append(_footprint("J2", round(112 + gap_mm, 6), 110, 2, other_name))
    parts.append(")\n")
    return "".join(parts)


def board_no_hv_source() -> str:
    """Board whose only assigned nets are GND / SIG -- no HV net exists."""
    header = _HEADER.replace('(net 1 "L_MAINS")', '(net 1 "SIG")')
    parts = [header, _OUTLINE]
    parts.append(_footprint("U1", 110, 110, 1, "SIG"))
    parts.append(_footprint("U2", 130, 110, 2, "GND"))
    parts.append(")\n")
    return "".join(parts)


# Header for the benign-suspect fixture (issue #4365): net names that *look*
# mains-ish to a naive scanner (LINE / HOT / PRIMARY tokens) but are ordinary
# signals -- SPI_LINE, HOT_SWAP, PRIMARY_CLK.  The tightened MAINS_NAME_RE must
# NOT flag any of these, so a board carrying only these nets (and no mains-level
# working voltage) exits 0 rather than tripping the #4354 vacuity guard.
_BENIGN_HEADER = """\
(kicad_pcb
  (version 20240108)
  (generator "test_creepage")
  (general (thickness 1.6))
  (paper "A4")
  (layers
    (0 "F.Cu" signal)
    (31 "B.Cu" signal)
    (44 "Edge.Cuts" user)
  )
  (setup (pad_to_mask_clearance 0))
  (net 0 "")
  (net 1 "SPI_LINE")
  (net 2 "GND")
  (net 3 "HOT_SWAP")
  (net 4 "PRIMARY_CLK")
"""


def board_benign_suspect_names_source() -> str:
    """Board whose only suspect-shaped nets are benign (issue #4365).

    ``SPI_LINE`` / ``HOT_SWAP`` / ``PRIMARY_CLK`` carry the LINE / HOT / PRIMARY
    tokens that the *old* broad regex over-matched.  With the tightened
    :data:`kicad_tools.creepage.engine.MAINS_NAME_RE`, none are mains-suspect, so
    a low-voltage audit of this board must exit 0 (no vacuity guard trip).
    """
    parts = [_BENIGN_HEADER, _OUTLINE]
    parts.append(_footprint("U1", 110, 110, 1, "SPI_LINE"))
    parts.append(_footprint("U2", 130, 110, 2, "GND"))
    parts.append(_footprint("U3", 135, 110, 3, "HOT_SWAP"))
    parts.append(_footprint("U4", 105, 110, 4, "PRIMARY_CLK"))
    parts.append(")\n")
    return "".join(parts)


# ---------------------------------------------------------------------------
# Cross-face bore-path fixtures (Issue #9704)
# ---------------------------------------------------------------------------


# The Evidence geometry from issue #9704, shifted into the standard outline
# (100,100) -> (140,120): a 2.0 mm HV run on B.Cu centred on y=106, a 3.2 mm
# NPTH mounting hole, and another net's 0.3 mm F.Cu track crossing the run in
# plan at x=107.5.  The two nets share NO copper layer, so the only surface
# path between them crosses a face boundary: B.Cu run -> NPTH bore rim
# (1.4 mm) + board thickness (1.6 mm) + rim -> F.Cu track (0.75 mm) = 3.75 mm.
def board_cross_face_bore_source(
    hole_x: float = 105.0,
    hole_y: float = 110.0,
    *,
    with_hv_fcu_stub: bool = False,
) -> str:
    """Two nets on opposite faces with a non-plated bore between them (#9704).

    ``L_MAINS`` lives only on B.Cu (a 2.0 mm run, copper y in [105, 107]);
    ``GND`` lives only on F.Cu (a 0.3 mm track at x=107.5, copper x in
    [107.35, 107.65]).  A bare ``np_thru_hole`` pad (3.2 mm drill) at
    ``(hole_x, hole_y)`` -- default (105, 110), rim bottom at y=108.4 -- is the
    bore joining the two faces.  Cross-face surface path through the bore rim:
    1.4 + 1.6 + 0.75 = 3.75 mm (well under a 6.3 mm HV requirement).  Move the
    hole far from both conductors with ``hole_x``/``hole_y`` for the negative
    case (no short bore path -> no cross-face row at all).

    With ``with_hv_fcu_stub`` a far-away F.Cu stub of ``L_MAINS`` makes the pair
    share F.Cu (a ~25 mm same-face gap), so the bore path must bind by taking
    the minimum with the existing same-face row.
    """
    parts = [_HEADER, _OUTLINE]
    parts.append(
        '  (footprint "test:mhole" (layer "F.Cu") '
        f"(at {hole_x} {hole_y})\n"
        '    (property "Reference" "MH1" (at 0 0 0) (layer "F.SilkS"))\n'
        '    (pad "1" np_thru_hole circle (at 0 0) (size 3.2 3.2) (drill 3.2)\n'
        '      (layers "*.Cu" "*.Mask"))\n'
        "  )\n"
    )
    parts.append(
        '  (segment (start 102 106) (end 118 106) (width 2.0) (layer "B.Cu") (net 1 "L_MAINS"))\n'
    )
    parts.append(
        '  (segment (start 107.5 101) (end 107.5 111) (width 0.3) (layer "F.Cu") (net 2 "GND"))\n'
    )
    if with_hv_fcu_stub:
        parts.append(
            '  (segment (start 133 104) (end 137 104) (width 0.5) (layer "F.Cu") '
            '(net 1 "L_MAINS"))\n'
        )
    parts.append(")\n")
    return "".join(parts)


def board_cross_face_edge_wrap_source() -> str:
    """Two nets on opposite faces near the same board edge (#9704).

    ``L_MAINS`` on F.Cu and ``GND`` on B.Cu both start 1.5 mm from the left
    board wall (x=100) at the same y, overlapping in plan.  The board-edge
    wrap path is 1.5 + 1.6 (thickness) + 1.5 = 4.6 mm.
    """
    header = _HEADER
    parts = [header, _OUTLINE]
    parts.append(
        '  (segment (start 102 110) (end 112 110) (width 1.0) (layer "F.Cu") (net 1 "L_MAINS"))\n'
    )
    parts.append(
        '  (segment (start 102 110) (end 112 110) (width 1.0) (layer "B.Cu") (net 2 "GND"))\n'
    )
    parts.append(")\n")
    return "".join(parts)


def board_cross_face_slot_source() -> str:
    """Two nets on opposite faces with an interior milled slot between (#9704).

    ``L_MAINS`` (F.Cu) and ``GND`` (B.Cu) sit either side of the standard
    interior slot (x in [119, 121]): pad copper edges at x=118 and x=122.  The
    slot wall is crossed at a single rim point, so the path is
    min over p on the rim of d(F.Cu, p) + d(p, B.Cu) + 1.6 -- here
    1.0 + 1.6 + 3.0 = 5.6 mm (p on the near wall x=119).
    """
    parts = [_HEADER, _OUTLINE, _SLOT]
    parts.append(_footprint("U1", 117, 110, 1, "L_MAINS"))
    parts.append(
        '  (footprint "test:pad" (layer "B.Cu") (at 123 110)\n'
        '    (pad "1" smd rect (at 0 0) (size 2 2) (layers "B.Cu")\n'
        '      (net 2 "GND"))\n'
        "  )\n"
    )
    parts.append(")\n")
    return "".join(parts)


def board_cross_face_two_bore_both_faces_source(*, short_first: bool = True) -> str:
    """Both nets on BOTH outer faces, two bores of different path length (#9704).

    ``MHA`` (110,110) has copper 0.5 mm from its rim on each face
    (0.5 + 1.6 + 0.5 = 2.6 mm); ``MHB`` (130,110) has copper 1.7 mm from its
    rim (1.7 + 1.6 + 1.7 = 5.0 mm).  Which face ordering finds the short path
    depends on ``short_first``: True puts L_MAINS on F.Cu at ``MHA``
    (ordering (F.Cu, B.Cu)); False puts L_MAINS on B.Cu there, so the short
    path is found by the other ordering.  Same-face gaps are >12 mm, so both
    candidates beat the existing row and the orderings must minimise.
    """
    hv_a, gnd_a = ("F.Cu", "B.Cu") if short_first else ("B.Cu", "F.Cu")
    hv_b, gnd_b = gnd_a, hv_a  # the long bore uses the opposite faces

    def pad(x: float, layer: str, num: int, name: str) -> str:
        return (
            f'  (footprint "test:pad" (layer "{layer}") (at {x} 110)\n'
            f'    (pad "1" smd rect (at 0 0) (size 1 1) (layers "{layer}")\n'
            f'      (net {num} "{name}"))\n'
            "  )\n"
        )

    parts = [_HEADER, _OUTLINE]
    for ref, x in (("MHA", 110), ("MHB", 130)):
        parts.append(
            f'  (footprint "test:mhole" (layer "F.Cu") (at {x} 110)\n'
            f'    (property "Reference" "{ref}" (at 0 0 0) (layer "F.SilkS"))\n'
            '    (pad "1" np_thru_hole circle (at 0 0) (size 3.2 3.2) (drill 3.2)\n'
            '      (layers "*.Cu" "*.Mask"))\n'
            "  )\n"
        )
    # Rim at x=108.4 / 111.6 (A) and 128.4 / 131.6 (B); pad half-width 0.5.
    parts.append(pad(107.4, hv_a, 1, "L_MAINS"))
    parts.append(pad(112.6, gnd_a, 2, "GND"))
    parts.append(pad(126.2, hv_b, 1, "L_MAINS"))
    parts.append(pad(133.8, gnd_b, 2, "GND"))
    parts.append(")\n")
    return "".join(parts)


def board_same_face_with_bore_source() -> str:
    """The classic same-face pair plus an off-path NPTH bore (#9704, AC3).

    Same geometry as ``board_source(with_slot=False)`` (two F.Cu pads, 18 mm
    apart) with a bare NPTH hole added far from the straight path.  The
    same-face row must be unchanged by the bore's presence.
    """
    parts = [_HEADER, _OUTLINE]
    parts.append(
        '  (footprint "test:mhole" (layer "F.Cu") (at 135 105)\n'
        '    (pad "1" np_thru_hole circle (at 0 0) (size 3.2 3.2) (drill 3.2)\n'
        '      (layers "*.Cu" "*.Mask"))\n'
        "  )\n"
    )
    parts.append(_footprint("U1", 110, 110, 1, "L_MAINS"))
    parts.append(_footprint("U2", 130, 110, 2, "GND"))
    parts.append(")\n")
    return "".join(parts)


# Header for the mains-named fixture: unmistakable mains net names (AC_LINE /
# AC_NEUTRAL / FUSED_LINE) that the broadened HV name-pattern fallback (#4354)
# must classify as HV without any net-class-map.
_MAINS_HEADER = """\
(kicad_pcb
  (version 20240108)
  (generator "test_creepage")
  (general (thickness 1.6))
  (paper "A4")
  (layers
    (0 "F.Cu" signal)
    (31 "B.Cu" signal)
    (44 "Edge.Cuts" user)
  )
  (setup (pad_to_mask_clearance 0))
  (net 0 "")
  (net 1 "AC_LINE")
  (net 2 "GND")
  (net 3 "AC_NEUTRAL")
  (net 4 "FUSED_LINE")
"""


def board_mains_named_source() -> str:
    """Board with mains net names (``AC_LINE`` / ``AC_NEUTRAL`` / ``FUSED_LINE``).

    Deliberately ships **no** net-class-map so the broadened HV name-pattern
    fallback (issue #4354) is the only thing that can classify the mains nets.
    ``AC_LINE`` (x=110) and ``GND`` (x=113) sit ~1 mm apart -- far below any
    realistic mains creepage requirement -- so once the fallback classifies the
    mains nets the resulting census FAILS (rather than silently exiting 0).
    """
    parts = [_MAINS_HEADER, _OUTLINE]
    parts.append(_footprint("U1", 110, 110, 1, "AC_LINE"))
    parts.append(_footprint("U2", 113, 110, 2, "GND"))
    parts.append(_footprint("U3", 135, 110, 3, "AC_NEUTRAL"))
    parts.append(_footprint("U4", 105, 110, 4, "FUSED_LINE"))
    parts.append(")\n")
    return "".join(parts)


# ---------------------------------------------------------------------------
# Same-footprint classification fixtures (Issue #4403)
# ---------------------------------------------------------------------------

# Header for the same-footprint fixtures.  Nets: L_MAINS (HV via the standard
# net-class map), plus GND / SRC_NEG / DIV_MID as ordinary conductors.
_SAMEFP_HEADER = """\
(kicad_pcb
  (version 20240108)
  (generator "test_creepage")
  (general (thickness 1.6))
  (paper "A4")
  (layers
    (0 "F.Cu" signal)
    (31 "B.Cu" signal)
    (44 "Edge.Cuts" user)
  )
  (setup (pad_to_mask_clearance 0))
  (net 0 "")
  (net 1 "L_MAINS")
  (net 2 "GND")
  (net 3 "SRC_NEG")
  (net 4 "DIV_MID")
"""


def _footprint2(ref: str, x: float, y: float, pads: list[tuple]) -> str:
    """A multi-pad SMD footprint at (x, y).

    ``pads`` is a list of ``(number, net_number, net_name, local_x, local_y)``;
    each pad is a 0.6 x 0.6 mm rect so a 1.0 mm pad-centre pitch leaves a 0.4 mm
    copper-edge gap (below any realistic mains creepage requirement).
    """
    pad_lines = "\n".join(
        f'    (pad "{num}" smd rect (at {lx} {ly}) (size 0.6 0.6) (layers "F.Cu")\n'
        f'      (net {nn} "{name}"))'
        for num, nn, name, lx, ly in pads
    )
    # A Reference property is required so ``fp.reference`` is populated -- the
    # same-footprint classification (#4403) keys the binding measurement on it.
    ref_prop = f'    (property "Reference" "{ref}" (at 0 0 0) (layer "F.SilkS"))\n'
    return f'  (footprint "test:pad2" (layer "F.Cu") (at {x} {y})\n{ref_prop}{pad_lines}\n  )\n'


def board_same_footprint_fail_source() -> str:
    """Board exercising all three binding relationships (#4403).

    * **same_footprint** -- ``FET1`` carries an ``L_MAINS`` pad and an
      ``SRC_NEG`` pad 1.0 mm apart (0.4 mm copper gap).  ``SRC_NEG`` exists on
      no other footprint, so the only ``L_MAINS <-> SRC_NEG`` approach is this
      component-internal gap.
    * **board** -- ``P1`` (``L_MAINS``) and ``P2`` (``GND``) sit 1.0 mm apart
      on distinct footprints, so the binding ``L_MAINS <-> GND`` gap is
      board-fixable.
    * **shared-footprint but board-binds** -- ``FET2`` holds ``L_MAINS`` and
      ``DIV_MID`` pads 2.0 mm apart (1.7 mm gap), but ``P3`` (``L_MAINS``) and
      ``P4`` (``DIV_MID``) approach to 0.4 mm elsewhere.  Because the binding
      minimum (0.4 mm) is NOT the intra-footprint gap (1.7 mm), the pair is
      correctly ``board`` -- this is the equality-check guard.

    All three binding gaps are 0.4 mm, so every conductor pair FAILs a
    >=1 mm requirement -- used for the "board fail remains after waiver" path.
    """
    parts = [_SAMEFP_HEADER, _OUTLINE]
    # same_footprint: L_MAINS + SRC_NEG in one package, 0.4 mm gap.
    parts.append(
        _footprint2("FET1", 110, 110, [("1", 1, "L_MAINS", 0, 0), ("2", 3, "SRC_NEG", 0, 1.0)])
    )
    # board: L_MAINS + GND on distinct footprints, 0.4 mm gap.
    parts.append(_footprint2("P1", 120, 110, [("1", 1, "L_MAINS", 0, 0)]))
    parts.append(_footprint2("P2", 120, 111, [("1", 2, "GND", 0, 0)]))
    # shared-footprint but board-binds: FET2 holds both nets 1.7 mm apart, but
    # P3/P4 approach to 0.4 mm, so DIV_MID binds board-level, not intra-FET2.
    parts.append(
        _footprint2("FET2", 110, 115, [("1", 1, "L_MAINS", 0, 0), ("2", 4, "DIV_MID", 0, 2.0)])
    )
    parts.append(_footprint2("P3", 130, 110, [("1", 1, "L_MAINS", 0, 0)]))
    parts.append(_footprint2("P4", 130, 111, [("1", 4, "DIV_MID", 0, 0)]))
    parts.append(")\n")
    return "".join(parts)


def board_same_footprint_only_source() -> str:
    """Board whose ONLY sub-requirement gap is a same-footprint pair (#4403).

    ``FET1`` carries an ``L_MAINS`` pad and an ``SRC_NEG`` pad 0.4 mm apart (the
    same_footprint fail).  ``P1`` (``L_MAINS``) and ``P2`` (``GND``) sit ~7 mm
    apart, so the board-level ``L_MAINS <-> GND`` pair and the board-edge pairs
    all clear a ~1 mm requirement.  With ``--waive-same-footprint`` the gate then
    passes (exit 0); without it, the same-footprint fail exits 1.
    """
    parts = [_SAMEFP_HEADER, _OUTLINE]
    parts.append(
        _footprint2("FET1", 110, 110, [("1", 1, "L_MAINS", 0, 0), ("2", 3, "SRC_NEG", 0, 1.0)])
    )
    # Board-level L_MAINS <-> GND ~7 mm apart -> clears a ~1 mm requirement.
    parts.append(_footprint2("P1", 118, 110, [("1", 1, "L_MAINS", 0, 0)]))
    parts.append(_footprint2("P2", 118, 118, [("1", 2, "GND", 0, 0)]))
    parts.append(")\n")
    return "".join(parts)


def board_same_footprint_hides_board_source(*, board_gap_mm: float) -> str:
    """Same-footprint minimum hiding a larger board-level approach (#8232).

    ``R1`` holds an ``L_MAINS`` pad and a ``DIV_MID`` pad 0.4 mm apart (the
    ``same_footprint`` global minimum).  A separate ``D1`` ``DIV_MID`` pad sits
    ``board_gap_mm`` from ``R1``'s ``L_MAINS`` pad -- a board-level approach on
    the SAME net pair that is larger than the minimum, so a one-row-per-pair
    report never emitted it.
    """
    parts = [_SAMEFP_HEADER, _OUTLINE]
    parts.append(
        _footprint2("R1", 110, 110, [("1", 1, "L_MAINS", 0, 0), ("2", 4, "DIV_MID", 0, 1.0)])
    )
    parts.append(_footprint2("D1", 110, 110 - 0.6 - board_gap_mm, [("1", 4, "DIV_MID", 0, 0)]))
    parts.append(")\n")
    return "".join(parts)


def board_two_sharing_footprints_source() -> str:
    """Two footprints sharing the pair; the cross-footprint approach is the board gap (#8232).

    ``R1`` and ``R2`` each hold ``L_MAINS`` and ``DIV_MID`` pads 0.4 mm apart;
    ``R2`` is ``R1`` mirrored and offset 1.4 mm so both cross-footprint gaps
    (R1.L_MAINS -> R2.DIV_MID, R1.DIV_MID -> R2.L_MAINS) are 0.8 mm.
    """
    parts = [_SAMEFP_HEADER, _OUTLINE]
    parts.append(
        _footprint2("R1", 110, 110, [("1", 1, "L_MAINS", 0, 0), ("2", 4, "DIV_MID", 0, 1.0)])
    )
    parts.append(
        _footprint2("R2", 111.4, 110, [("1", 4, "DIV_MID", 0, 0), ("2", 1, "L_MAINS", 0, 1.0)])
    )
    parts.append(")\n")
    return "".join(parts)


def board_other_layer_board_gap_source() -> str:
    """Same-footprint minimum on F.Cu, board-level gap on B.Cu only (#8232).

    ``R1`` (F.Cu) holds ``L_MAINS``/``DIV_MID`` pads 0.4 mm apart.  ``D1``
    (``L_MAINS``) and ``D2`` (``DIV_MID``) are B.Cu pads 0.8 mm apart -- no
    footprint shares the pair on B.Cu, so that plain gap is a board-level one.
    """
    parts = [_SAMEFP_HEADER, _OUTLINE]
    parts.append(
        _footprint2("R1", 110, 110, [("1", 1, "L_MAINS", 0, 0), ("2", 4, "DIV_MID", 0, 1.0)])
    )
    for ref, y, nn, name in (("D1", 130, 1, "L_MAINS"), ("D2", 130.0 + 1.4, 4, "DIV_MID")):
        parts.append(
            f'  (footprint "test:padb" (layer "F.Cu") (at 120 {y})\n'
            f'    (property "Reference" "{ref}" (at 0 0 0) (layer "F.SilkS"))\n'
            f'    (pad "1" smd rect (at 0 0) (size 0.6 0.6) (layers "B.Cu")\n'
            f'      (net {nn} "{name}"))\n  )\n'
        )
    parts.append(")\n")
    return "".join(parts)


def board_attach_zone_source(
    *,
    outside_shortfall: bool,
    edge_via: bool = False,
    tail: bool = False,
    split_x: float | None = None,
) -> str:
    """TO-220-style attach-zone board (#8028).

    ``Q1`` carries an ``L_MAINS`` pad and a ``GND`` pad 5 mm apart (4.4 mm
    copper gap).  A ``GND`` trace leaves the GND pad and runs alongside the
    L_MAINS pad, 0.175 mm from it -- router-legal attach copper wholly inside
    Q1's #4506 pad-bbox zone, but a ``board``-level fail on the census.

    With ``outside_shortfall`` a separate ``P3``/``P4`` pair
    (``L_MAINS``/``GND``, 0.8 mm gap) sits far from Q1: a REAL shortfall outside
    the zone that the in-zone witness (the pair's binding minimum, ~0.64 mm) must not mask.

    With ``edge_via`` a ``GND`` via sits just outside Q1's zone (0.7 mm from the
    ``L_MAINS`` pad, below the 1.0 mm requirement) -- the out-of-zone copper vs
    in-zone pad approach the zone-clipped residual alone never measures (#8292).

    With ``tail`` the ``GND`` trace continues from (110.6, 111)'s corner as a
    straight horizontal run along y=110 from x=113 to x=110.6, ending 0.175 mm
    from the ``L_MAINS`` pad and leaving the attach zone to the right.  With
    ``split_x`` that run is written as two collinear same-width segments
    meeting at ``x=split_x`` -- the same copper, chopped differently (#8303);
    the verdict must not depend on it.
    """
    parts = [_SAMEFP_HEADER, _OUTLINE]
    parts.append(_footprint2("Q1", 110, 110, [("1", 1, "L_MAINS", 0, 0), ("2", 2, "GND", 0, 5)]))
    parts.append(
        '  (segment (start 110 115) (end 110.6 115) (width 0.25) (layer "F.Cu") (net 2))\n'
        '  (segment (start 110.6 115) (end 110.6 111) (width 0.25) (layer "F.Cu") (net 2))\n'
    )
    if tail:
        xs = [113.0, 110.6] if split_x is None else [113.0, split_x, 110.6]
        for x0, x1 in zip(xs, xs[1:], strict=False):
            parts.append(
                f'  (segment (start {x0} 110) (end {x1} 110) (width 0.25) (layer "F.Cu") (net 2))\n'
            )
    if edge_via:
        parts.append(
            '  (via (at 111.3 110) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 2))\n'
        )
    if outside_shortfall:
        parts.append(_footprint2("P3", 130, 110, [("1", 1, "L_MAINS", 0, 0)]))
        parts.append(_footprint2("P4", 130, 111.4, [("1", 2, "GND", 0, 0)]))
    parts.append(")\n")
    return "".join(parts)


def board_same_footprint_attach_residual_source(*, jog: bool) -> str:
    """Same-footprint pair whose #8232 residual witness lies in an attach zone (#8332).

    ``R1`` holds an ``L_MAINS`` pad and a ``GND`` pad 0.4 mm apart (the
    ``same_footprint`` minimum).  A ``GND`` trace leaves the GND pad.  With the
    GND pad masked, the nearest remaining GND copper is that trace where it
    leaves the pad -- wholly inside R1's #4506 zone.  ``jog`` moves the trace
    onto a different exit path (mimicking ``optimize-traces`` straightening a
    jog); the witness stays in the zone either way.
    """
    parts = [_SAMEFP_HEADER, _OUTLINE]
    parts.append(_footprint2("R1", 110, 110, [("1", 1, "L_MAINS", 0, 0), ("2", 2, "GND", 0, 1.0)]))
    if jog:
        parts.append(
            '  (segment (start 110 111) (end 110.6 111) (width 0.25) (layer "F.Cu") (net 2))\n'
            '  (segment (start 110.6 111) (end 110.6 112.5) (width 0.25) (layer "F.Cu") (net 2))\n'
        )
    else:
        parts.append(
            '  (segment (start 110 111) (end 110 112.5) (width 0.25) (layer "F.Cu") (net 2))\n'
        )
    parts.append(")\n")
    return "".join(parts)


def board_net0_island_source(islands: list[tuple[float, float]]) -> str:
    """HV pad and GND pad 6 mm apart (edge-to-edge) plus net-0 floating pads (#8548).

    ``L_MAINS`` pad centred at x=110 (copper edge x=111), ``GND`` pad centred at
    x=118 (edge x=117), both at y=110.  Each ``(x, y)`` in ``islands`` is a
    2x2 mm pad on net 0 (no net) centred there.
    """
    parts = [_HEADER, _OUTLINE]
    parts.append(_footprint("U1", 110, 110, 1, "L_MAINS"))
    parts.append(_footprint("U2", 118, 110, 2, "GND"))
    for i, (x, y) in enumerate(islands, start=1):
        parts.append(_footprint(f"FID{i}", x, y, 0, ""))
    parts.append(")\n")
    return "".join(parts)


def board_samefp_with_island_source() -> str:
    """Same-footprint pair plus a board path bridged by a net-0 island (#8548).

    ``FET1`` holds an ``L_MAINS`` pad and a ``GND`` pad 0.4 mm apart (the
    waivable same_footprint minimum).  Separately ``U1`` (``L_MAINS``, edge
    x=110.3) and ``U2`` (``GND``, edge x=117.7) are 7.4 mm apart with a 2x2 mm
    net-0 pad centred between them (2.7 mm to each side, 5.4 mm via the island).
    """
    parts = [_SAMEFP_HEADER, _OUTLINE]
    parts.append(
        _footprint2("FET1", 135, 102, [("1", 1, "L_MAINS", 0, 0), ("2", 2, "GND", 0, 1.0)])
    )
    parts.append(_footprint2("U1", 110, 110, [("1", 1, "L_MAINS", 0, 0)]))
    parts.append(_footprint2("U2", 118, 110, [("1", 2, "GND", 0, 0)]))
    parts.append(_footprint("FID1", 114, 110, 0, ""))
    parts.append(")\n")
    return "".join(parts)


def board_net0_npth_source(*, copper_ring: bool) -> str:
    """HV and GND pads 6 mm apart (edge-to-edge) with a 3.2 mm NPTH hole between (#8548).

    With ``copper_ring`` False the hole is bare (``size == drill``): no copper,
    so it must not act as a floating conductor.  With True it has an annular
    ring (``size`` 4.4 > drill 3.2) on net 0, which IS copper.
    """
    size = 4.4 if copper_ring else 3.2
    parts = [_HEADER, _OUTLINE]
    parts.append(_footprint("U1", 110, 110, 1, "L_MAINS"))
    parts.append(_footprint("U2", 118, 110, 2, "GND"))
    parts.append(
        '  (footprint "test:mount" (layer "F.Cu") (at 114 110)\n'
        f'    (pad "" np_thru_hole circle (at 0 0) (size {size} {size}) (drill 3.2)'
        ' (layers "*.Cu" "*.Mask"))\n  )\n'
    )
    parts.append(")\n")
    return "".join(parts)


# ---------------------------------------------------------------------------
# Scoped per-pad-pair exception fixtures (Issue #10317)
# ---------------------------------------------------------------------------


def board_scoped_exception_source(
    *,
    r1_gap_mm: float = 1.6,
    r2_gap_mm: float = 2.5,
    r1_second_pair_gap_mm: float | None = None,
    track_gap_mm: float | None = None,
) -> str:
    """Two footprints (R1/R2) sharing the ``L_MAINS``/``DIV_MID`` pair (#10317).

    ``R1`` and ``R2`` each hold an ``L_MAINS`` pad and a ``DIV_MID`` pad whose
    edge-to-edge copper gap is ``r1_gap_mm`` / ``r2_gap_mm`` (0.6 mm pads, so
    the pad-centre pitch is ``gap + 0.6``).  Both packages sit far apart
    (cross approaches >= 17 mm) so the two intra-package gaps are the only
    package-level candidates.  With ``r1_second_pair_gap_mm`` R1 grows a
    second ``L_MAINS``/``DIV_MID`` pad pair (pads 3/4, 4 mm to the right) at
    that gap -- a *different pair on the reviewed footprint*.  With
    ``track_gap_mm`` a ``DIV_MID`` track runs under R1's L_MAINS pad at that
    gap -- a board-level approach on the SAME nets.

    Against the phase-2 defaults of ``--standard iec60664 --working-voltage
    170 --pollution-degree 2`` (required creepage 2.0 mm, clearance 1.5 mm):
    a 1.6 mm gap fails creepage only; a gap below 1.5 mm fails both metrics;
    a 2.5 mm gap clears both.
    """
    parts = [_SAMEFP_HEADER, _OUTLINE]
    r1_pads = [
        ("1", 1, "L_MAINS", 0, 0),
        ("2", 4, "DIV_MID", 0, round(r1_gap_mm + 0.6, 6)),
    ]
    if r1_second_pair_gap_mm is not None:
        r1_pads.append(("3", 1, "L_MAINS", 4.0, 0))
        r1_pads.append(("4", 4, "DIV_MID", 4.0, round(r1_second_pair_gap_mm + 0.6, 6)))
    parts.append(_footprint2("R1", 110, 110, r1_pads))
    parts.append(
        _footprint2(
            "R2",
            130,
            110,
            [
                ("1", 1, "L_MAINS", 0, 0),
                ("2", 4, "DIV_MID", 0, round(r2_gap_mm + 0.6, 6)),
            ],
        )
    )
    if track_gap_mm is not None:
        # 0.2 mm-wide horizontal track whose top copper edge sits track_gap_mm
        # below R1's pad 1 (pad copper bottom edge y=110.3).
        y = round(110.4 + track_gap_mm, 6)
        parts.append(
            f'  (segment (start 108 {y}) (end 112 {y}) (width 0.2) (layer "F.Cu") (net 4))\n'
        )
    parts.append(")\n")
    return "".join(parts)


def board_scoped_exception_unaudited_source() -> str:
    """A footprint whose two nets are never a census pair (#10317).

    ``X1`` holds a ``GND`` pad and a ``DIV_MID`` pad 0.4 mm apart -- neither
    net is in the HV group, so no census row exists for the pair and an
    exception on ``X1`` pads 1/2 can never waive a finding.  ``P1``
    (``L_MAINS``) sits far away so the board itself passes a ~2 mm
    requirement.
    """
    parts = [
        _SAMEFP_HEADER,
        _OUTLINE,
        _footprint2("X1", 110, 110, [("1", 2, "GND", 0, 0), ("2", 4, "DIV_MID", 0, 1.0)]),
        _footprint2("P1", 130, 110, [("1", 1, "L_MAINS", 0, 0)]),
        ")\n",
    ]
    return "".join(parts)


def scoped_bore_source() -> str:
    source = (
        board_cross_face_bore_source()
        .replace("100 100", "90 90")
        .replace("140 100", "150 90")
        .replace("140 120", "150 130")
        .replace("100 120", "90 130")
    )
    package = _footprint2("R1", 130, 110, [("1", 1, "L_MAINS", 0, 0), ("2", 2, "GND", 0, 1.6)])
    return source.rstrip()[:-1] + package + ")\n"


def scoped_dual_face_source(*, repeated_pads: bool) -> str:
    """F.Cu has the shorter surface path, B.Cu the shorter air gap across a slot."""
    source = board_scoped_exception_source(track_gap_mm=2.6)
    slot = _SLOT.replace("119.0", "119.5").replace("121.0", "120.5")
    if repeated_pads:
        lands = (
            '    (pad "1" smd rect (at 9.1 0) (size 0.6 0.6) (layers "B.Cu") (net 1 "L_MAINS"))\n'
            '    (pad "2" smd rect (at 10.9 0) (size 0.6 0.6) (layers "B.Cu") (net 4 "DIV_MID"))\n'
        )
        source = source.replace('    (pad "1"', lands + '    (pad "1"', 1)
    else:
        source = source.rstrip()[:-1] + (
            '  (segment (start 118 110) (end 119.3 110) (width 0.2) (layer "B.Cu") (net 1))\n'
            '  (segment (start 120.7 110) (end 122 110) (width 0.2) (layer "B.Cu") (net 4))\n)\n'
        )
    return source.rstrip()[:-1] + slot + ")\n"


# ---------------------------------------------------------------------------
# Coverage-preflight revisions (Issue #10909)
# ---------------------------------------------------------------------------

_COVERAGE_HEADER = """\
(kicad_pcb
  (version 20240108)
  (generator "test_creepage")
  (general (thickness 1.6))
  (paper "A4")
  (layers
    (0 "F.Cu" signal)
    (31 "B.Cu" signal)
    (44 "Edge.Cuts" user)
  )
  (setup (pad_to_mask_clearance 0))
  (net 0 "")
  (net 1 "/CHG")
  (net 2 "/STORAGE_POS")
  (net 3 "/SRC_NEG")
  (net 4 "/FUSED_LINE")
  (net 5 "/REF_COND")
  (net 6 "NOCU")
"""

# (pad reference, net number, net name, x) of the five power pads; NOCU is
# declared (net 6) and carries no copper.
_COVERAGE_PADS = (
    ("U1", 1, "/CHG", 104),
    ("U2", 2, "/STORAGE_POS", 110),
    ("U3", 3, "/SRC_NEG", 116),
    ("U4", 4, "/FUSED_LINE", 122),
    ("U5", 5, "/REF_COND", 128),
)


def _coverage_track(x: float, y: float, net_number: int, net_name: str, width: float, uid: str):
    return (
        f'  (segment (start {x} {y}) (end {x + 4} {y}) (width {width}) (layer "F.Cu") '
        f'(uuid "{uid}") (net {net_number} "{net_name}"))\n'
    )


def board_coverage_revisions_source(*, new_drops: str = "") -> tuple[str, str]:
    """Two revisions of a five-net power board for the coverage preflight (#10909).

    OLD: ``/CHG``, ``/STORAGE_POS``, ``/SRC_NEG``, ``/FUSED_LINE`` and
    ``/REF_COND`` each carry one 2x2 mm F.Cu pad and a 0.5 mm track above it;
    ``NOCU`` is declared and has no copper.  NEW: the ``/CHG`` track is widened
    to 1.0 mm and ``/SRC_NEG`` gains a second track, so exactly those two nets
    changed copper.  ``new_drops`` names a net whose pad and tracks the NEW
    revision loses entirely (the net stays declared but carries no copper).
    """
    revisions = []
    for revised in (False, True):
        parts = [_COVERAGE_HEADER, _OUTLINE]
        for ref, net_number, net_name, x in _COVERAGE_PADS:
            if revised and net_name == new_drops:
                continue
            parts.append(_footprint(ref, x, 110, net_number, net_name))
            width = "1.0" if revised and net_name == "/CHG" else "0.5"
            parts.append(_coverage_track(x, 105, net_number, net_name, width, f"{ref}-track"))
            if revised and net_name == "/SRC_NEG":
                parts.append(_coverage_track(x, 107, net_number, net_name, "0.5", f"{ref}-added"))
        parts.append(")\n")
        revisions.append("".join(parts))
    return revisions[0], revisions[1]


# ---------------------------------------------------------------------------
# Routed-edge tolerance fixtures (Issue #10929)
# ---------------------------------------------------------------------------

_OUTLINE_HEADER = """\
(kicad_pcb
  (version 20240108)
  (generator "test_creepage")
  (general (thickness 1.6))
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
  (net 1 "SRC")
"""


def _rect_lines(x0: float, y0: float, x1: float, y1: float) -> str:
    """Four closed ``gr_line`` edges of a rectangle on Edge.Cuts."""
    pts = [(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)]
    return "\n".join(
        f'  (gr_line (start {x} {y}) (end {u} {v}) (layer "Edge.Cuts") (width 0.1))'
        for (x, y), (u, v) in zip(pts, pts[1:], strict=False)
    )


def board_routed_edge_source(*, track_x: float, slot_left_x: float | None = None) -> str:
    """A 0.500 mm F.Cu ``SRC`` track inside a square (100,100)-(160,160) board.

    The track runs vertically from y=117 to y=123 at ``track_x`` on a
    four-layer 1.6 mm board.  Its copper edge sits ``track_x - 100 - 0.25`` mm
    from the outer profile at the artwork width (``0.05`` more at a finished
    0.600 mm).  With ``slot_left_x`` a 3 mm wide milled slot spans
    x in [slot_left_x, slot_left_x + 3], y in [113, 127]: an interior contour
    that must stay at artwork geometry while only the outer profile contracts.
    """
    parts = [_OUTLINE_HEADER, _rect_lines(100, 100, 160, 160)]
    if slot_left_x is not None:
        parts.append(_rect_lines(slot_left_x, 113, slot_left_x + 3, 127))
    # A top-level F.Cu segment in the exact syntax kicad-cli parses (``net`` by
    # number only), so the finished-width screen can stage it through native DRC.
    parts.append(
        f'  (segment (start {track_x} 117) (end {track_x} 123) (width 0.5) (layer "F.Cu") '
        '(net 1) (uuid "00000000-0000-0000-0000-0000000011a1"))\n'
    )
    parts.append(")\n")
    return "".join(parts)


def board_open_outline_source(*, missing_edge: bool = False) -> str:
    """``board_routed_edge_source`` whose Edge.Cuts does not close into simple rings.

    ``missing_edge`` drops one perimeter segment; otherwise three open strokes
    are added inside the closed square, so ``_classified_rings`` returns
    ``None`` either way and a contracted perimeter cannot be derived.
    """
    square = _rect_lines(100, 100, 160, 160)
    if missing_edge:
        square = square.rsplit("\n", 1)[0]
    extra = ""
    if not missing_edge:
        extra = "\n".join(
            f'  (gr_line (start {x} 105) (end {x + 2} 105) (layer "Edge.Cuts") (width 0.1))'
            for x in (130, 135, 140)
        )
    parts = [_OUTLINE_HEADER, square, extra]
    parts.append(
        '  (segment (start 102.311 117) (end 102.311 123) (width 0.5) (layer "F.Cu") '
        '(net 1) (uuid "00000000-0000-0000-0000-0000000011a1"))\n'
    )
    parts.append(")\n")
    return "".join(parts)
