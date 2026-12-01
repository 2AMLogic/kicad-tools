"""A committed reduction of Board 03's fixed-pad VCC pour slots for the pour-clearance search (Issue #11071).

Board 03's ``U1.2`` run is 0.50 mm wide beside a 0.25 mm ``USB_MCU_D-`` run, over a 0.800 mm fill
threshold.  The link search at the 0.2 mm netclass clearance offered only approaches that re-created
the slot, and a junction snapped to a track end carrying the board origin's float noise was never
reached at all.  This reduction keeps that shape (board-relative mm, F.Cu only) with a pad wide
enough to hold a floor-legal departure, so the outcome separates the two searches:

* ``BOARD``: ``U1.2`` (VCC) is 0.90 mm wide at ``(10.2, 10)``; its only track ``M`` (0.50 mm) runs
  straight up to ``(10.2, 7.0)`` beside ``USB_MCU_D-`` at ``x = 9.1`` (0.725 mm edge gap over the
  0.800 mm threshold; the slot track runs from ``U1.3`` down into ``J1.A7``).  ``M``'s far end is the
  only support of the VCC track ``H`` to ``C1.1``, so an approach must reach it.  The plain search
  offers ``M``'s own line and re-creates the slot; the search that floors ``USB_MCU_D-`` at the
  threshold departs ``U1.2`` to the right and still reaches ``H``.
* :func:`wedge`: ``U1.2`` at the Board 03 pitch -- 0.55 mm wide between ``U1.3`` and an unconnected
  ``U1.1``, 0.625 mm from the slot track -- so no departure from the pad clears it.
* :func:`sealed`: GND tracks wall ``U1.2`` off from ``H`` (the board edge closes the box); no
  approach routes at all.
* :func:`second_run`: an ``ISP_MOSI`` track beside the only corridor that clears the slot track.  An
  approach there clears the parallel-track detector -- none of its segments need be parallel to it
  -- and still excludes the pour beside it.
* :func:`via_held`: Board 03's far end again -- a same-net via beside ``H``'s end, not on it, so
  KiCad joins the two by copper overlap -- with a nearer VCC junction an approach reaches without
  touching ``H``.  :func:`bare_end` is the same without the via.
* :func:`short_run`: an ``ISP_MOSI`` stub beside the corridor that is too short for the alongside
  check to refuse; the parallel-track detector refuses the approach instead.

Native DRC on ``BOARD`` and ``via_held`` (pinned image) reports no clearance or connectivity
finding; the baseline is clean apart from the ``lib_footprint_issues`` a hand-written footprint
always carries.  ``wedge``, ``sealed``, ``second_run`` and ``short_run`` add tracks that end in
mid-air and are meant for the stub referee only.
"""

from __future__ import annotations

VCC, D_MINUS, GND, MOSI = 1, 2, 3, 4

BOARD = """(kicad_pcb
	(version 20241229)
	(generator "kct")
	(general (thickness 1.6))
	(paper "A4")
	(layers
		(0 "F.Cu" signal)
		(31 "B.Cu" signal)
		(36 "B.SilkS" user "B.Silkscreen")
		(37 "F.SilkS" user "F.Silkscreen")
		(38 "B.Mask" user)
		(39 "F.Mask" user)
		(44 "Edge.Cuts" user)
	)
	(setup
		(pad_to_mask_clearance 0)
		(allow_soldermask_bridges_in_footprints no)
	)
	(net 0 "")
	(net 1 "VCC")
	(net 2 "USB_MCU_D-")
	(net 3 "GND")
	(net 4 "ISP_MOSI")
	(footprint "Reduction:U1"
		(layer "F.Cu")
		(uuid "00000000-0000-0000-0000-000000000001")
		(at 0 0)
		(property "Reference" "U1" (at 3 3) (layer "F.SilkS") (uuid "00000000-0000-0000-0000-0000000000a1"))
		(property "Value" "MCU" (at 3 3) (layer "F.Fab") (uuid "00000000-0000-0000-0000-0000000000a2"))
		(pad "2" smd rect (at 10.2 10) (size 0.9 1.4) (layers "F.Cu" "F.Mask") (net 1 "VCC") (uuid "00000000-0000-0000-0000-0000000000b2"))
		(pad "3" smd rect (at 9.1 10) (size 0.55 1.475) (layers "F.Cu" "F.Mask") (net 2 "USB_MCU_D-") (uuid "00000000-0000-0000-0000-0000000000b3"))
	)
	(footprint "Reduction:J1"
		(layer "F.Cu")
		(uuid "00000000-0000-0000-0000-000000000003")
		(at 0 0)
		(property "Reference" "J1" (at 6.5 3) (layer "F.SilkS") (uuid "00000000-0000-0000-0000-0000000000c5"))
		(property "Value" "USB" (at 6.5 3) (layer "F.Fab") (uuid "00000000-0000-0000-0000-0000000000c6"))
		(pad "A7" smd rect (at 9.1 7.3) (size 0.6 1.2) (layers "F.Cu" "F.Mask") (net 2 "USB_MCU_D-") (uuid "00000000-0000-0000-0000-0000000000d1"))
	)
	(footprint "Reduction:C1"
		(layer "F.Cu")
		(uuid "00000000-0000-0000-0000-000000000002")
		(at 0 0)
		(property "Reference" "C1" (at 13 9) (layer "F.SilkS") (uuid "00000000-0000-0000-0000-0000000000c1"))
		(property "Value" "100nF" (at 13 9) (layer "F.Fab") (uuid "00000000-0000-0000-0000-0000000000c2"))
		(pad "1" smd rect (at 12.0 7.0) (size 0.9 0.95) (layers "F.Cu" "F.Mask") (net 1 "VCC") (uuid "00000000-0000-0000-0000-0000000000d3"))
		(pad "2" smd rect (at 13.3 7.0) (size 0.9 0.95) (layers "F.Cu" "F.Mask") (net 3 "GND") (uuid "00000000-0000-0000-0000-0000000000d4"))
	)
	(zone
		(net 3)
		(net_name "GND")
		(layer "F.Cu")
		(uuid "00000000-0000-0000-0000-0000000000e1")
		(hatch edge 0.5)
		(connect_pads (clearance 0.25))
		(min_thickness 0.3)
		(fill yes (thermal_gap 0.3) (thermal_bridge_width 0.3))
		(polygon (pts (xy 0.5 0.5) (xy 15.5 0.5) (xy 15.5 11.1) (xy 0.5 11.1)))
	)
	(gr_rect (start 0 0) (end 16 11.6) (stroke (width 0.1) (type default)) (fill none) (layer "Edge.Cuts") (uuid "00000000-0000-0000-0000-0000000000f1"))
	(segment (start 9.1 9.3) (end 9.1 7.8) (width 0.25) (layer "F.Cu") (uuid "00000000-0000-0000-0000-000000000011") (net 2))
	(segment (start 10.2 10) (end 10.2 7.0) (width 0.5) (layer "F.Cu") (uuid "00000000-0000-0000-0000-000000000012") (net 1))
	(segment (start 10.2 7.0) (end 12.0 7.0) (width 0.5) (layer "F.Cu") (uuid "00000000-0000-0000-0000-000000000013") (net 1))
)
"""

#: The pad-ended run the plain search offers again.
MOVER = ((10.2, 10.0), (10.2, 7.0))
#: The run it slots a pour with, as the detector reports it (the part outside U1.3).
SLOT_TRACK = ((9.1, 9.3), (9.1, 7.8))


def _swap(text: str, old: str, new: str) -> str:
    assert old in text, old
    return text.replace(old, new)


def wedge(text: str = BOARD) -> str:
    """The pad row at Board 03's pitch: no departure from ``U1.2`` clears the slot track."""
    text = _swap(
        text,
        '(pad "2" smd rect (at 10.2 10) (size 0.9 1.4)',
        '(pad "2" smd rect (at 10.2 10) (size 0.55 1.475)',
    )
    text = _swap(
        text,
        '(pad "3" smd rect (at 9.1 10)',
        '(pad "1" smd rect (at 11.0 10) (size 0.55 1.475) (layers "F.Cu" "F.Mask") (uuid "00000000-0000-0000-0000-0000000000b1"))\n\t\t(pad "3" smd rect (at 9.2 10)',
    )
    text = _swap(text, '(pad "A7" smd rect (at 9.1 7.3)', '(pad "A7" smd rect (at 9.2 7.3)')
    return _swap(text, "(start 9.1 9.3) (end 9.1 7.8)", "(start 9.2 9.3) (end 9.2 7.8)")


def sealed(text: str = BOARD) -> str:
    """GND tracks walling ``U1.2`` off from ``H``: no approach routes."""
    walls = (
        '\n\t(segment (start 9.6 8.4) (end 15.1 8.4) (width 0.3) (layer "F.Cu") (net 3)'
        ' (uuid "00000000-0000-0000-0000-000000000021"))'
        '\n\t(segment (start 8.0 0.9) (end 8.0 11.1) (width 0.3) (layer "F.Cu") (net 3)'
        ' (uuid "00000000-0000-0000-0000-000000000023"))'
    )
    return _swap(text, "\n)\n", walls + "\n)\n")


def second_run(text: str = BOARD) -> str:
    """An ``ISP_MOSI`` track beside the only corridor that clears the slot track."""
    mosi = (
        '\n\t(segment (start 11.0 9.6) (end 11.0 7.6) (width 0.2) (layer "F.Cu") (net 4)'
        ' (uuid "00000000-0000-0000-0000-000000000022"))'
    )
    return _swap(text, "\n)\n", mosi + "\n)\n")


#: ``via_held``: the VCC stub rising from ``C1.1``, whose end is the junction offered first.
NEARER = (12.0, 8.5)
#: The via beside ``H``'s end and the B.Cu leg that lands it on the stub's vias.
_HELD = (
    '\n\t(segment (start 10.25 6.95) (end 12.0 7.0) (width 0.5) (layer "B.Cu") (net 1)'
    ' (uuid "00000000-0000-0000-0000-000000000034"))'
    '\n\t(via (at 10.25 6.95) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1)'
    ' (uuid "00000000-0000-0000-0000-000000000032"))'
)


def via_held(text: str = BOARD) -> str:
    """A same-net via beside ``M``'s far end, and a nearer VCC junction to its right.

    Board 03's far end ``(41.20, 21.04)`` is held by the ``VCC`` via at ``(41.25, 21.0)``: not on
    the end, but its copper meets the end's cap, which is how KiCad joins the two.  Here the via
    sits 0.07 mm from ``H``'s end and a VCC stub rises from ``C1.1`` to a via of its own, so the
    nearest junction is one an approach reaches without touching ``H`` at all.  The stub's vias
    are joined on B.Cu so kicad-cli reports neither of them dangling.
    """
    extra = (
        '\n\t(segment (start 12.0 7.0) (end 12.0 8.5) (width 0.5) (layer "F.Cu") (net 1)'
        ' (uuid "00000000-0000-0000-0000-000000000031"))'
        '\n\t(via (at 12.0 7.0) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1)'
        ' (uuid "00000000-0000-0000-0000-000000000035"))'
        '\n\t(via (at 12.0 8.5) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1)'
        ' (uuid "00000000-0000-0000-0000-000000000033"))'
        '\n\t(segment (start 12.0 7.0) (end 12.0 8.5) (width 0.5) (layer "B.Cu") (net 1)'
        ' (uuid "00000000-0000-0000-0000-000000000036"))' + _HELD
    )
    return _swap(text, "\n)\n", extra + "\n)\n")


def via_held_at(x: float, y: float, text: str = BOARD) -> str:
    """``via_held`` with the far-end via centred at ``(x, y)`` (its radius is 0.30 mm)."""
    return _swap(via_held(text), "10.25 6.95", f"{x} {y}")


def on_inner(text: str = BOARD) -> str:
    """``via_held`` on a four-layer board with every copper object moved to ``In1.Cu``.

    Pads become through-hole, so the same run is cut and the same departure approached, and the
    far-end via is an ordinary ``F.Cu``/``B.Cu`` through via: its barrel is copper on ``In1.Cu``
    though that layer is not among the two it names.
    """
    text = via_held(text)
    text = _swap(
        text,
        '\t\t(31 "B.Cu" signal)',
        '\t\t(4 "In1.Cu" signal)\n\t\t(6 "In2.Cu" signal)\n\t\t(2 "B.Cu" signal)',
    )
    text = text.replace('(31 "B.Cu" signal)', '(2 "B.Cu" signal)')
    text = text.replace(" smd rect ", " thru_hole rect ").replace(
        '(layers "F.Cu" "F.Mask")', '(drill 0.3) (layers "*.Cu" "F.Mask")'
    )
    for tail in ("(width 0.5) (layer", "(width 0.25) (layer", "(width 0.2) (layer"):
        text = text.replace(tail + ' "F.Cu")', tail + ' "In1.Cu")')
    text = _swap(
        text,
        '(zone\n\t\t(net 3)\n\t\t(net_name "GND")\n\t\t(layer "F.Cu")',
        '(zone\n\t\t(net 3)\n\t\t(net_name "GND")\n\t\t(layer "In1.Cu")',
    )
    return text.replace('(layer "B.Cu") (net 1)', '(layer "In2.Cu") (net 1)')


def bare_end(text: str = BOARD) -> str:
    """``via_held`` without the far-end via: ``H``'s end is the approach's alone to hold."""
    return _swap(via_held(text), _HELD, "")


def short_run(text: str = BOARD) -> str:
    """An ``ISP_MOSI`` stub beside the corridor, too short for the alongside check to refuse.

    The approach to the junction runs 0.75 mm from the stub for its 0.6 mm: under the fill
    threshold, over the packed gap, and less than a threshold long, so :func:`_alongside_runs`
    passes it and the parallel-track detector refuses it, as on Board 03.
    """
    mosi = (
        '\n\t(segment (start 11.4 8.3) (end 11.4 7.7) (width 0.2) (layer "F.Cu") (net 4)'
        ' (uuid "00000000-0000-0000-0000-000000000024"))'
    )
    return _swap(text, "\n)\n", mosi + "\n)\n")
