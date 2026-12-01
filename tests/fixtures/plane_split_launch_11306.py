"""Board 03's USB launch, reduced to the copper that encloses U2.2 (Issue #11306).

A four-layer 16 x 14 mm board holding the USB-C launch of Board 03 (``J1``, a
GCT USB4085 through-hole receptacle), the ESD array ``U2``, the ``CC1`` pull-down
``R1`` and the GND / VBUS / USB_D / USB_CC1 copper between them, at the sheet
coordinates of the staged Board 03 plan (#8900).  The GND pour over the whole
front carries ``U2.2`` and its stitching via in a pocket of its own: the
USB_D+ and USB_D- front tracks bound it left and right, their launch vias
close it above, and the VBUS pad and track below.  Nothing a single transfer
can move bounds a second pad-bearing piece, so the public repair found no
eligible signal; the connection needs the USB_D+ via slid along its own
staircase and the USB_CC1 run re-anchored on its through-hole pad together.

* :data:`LAUNCH` -- the split as staged: two front GND pieces, ``[8, 2]``.
* :data:`LOCKED_VIA` -- :data:`LAUNCH` with the USB_D+ launch via locked.
* :data:`DETOURED_BACK` -- :data:`LAUNCH` whose USB_D+ back track is longer
  than the staircase it replaces, so no slide keeps the net's length.
* :data:`DANGLING_BACK` -- :data:`LAUNCH` whose USB_D+ back track ends in
  mid-air instead of on the connector pad.
* :data:`RULES` -- the project rules beside the board: a 0.3 mm clearance
  around the GND pours (the zone says 0.2), as Board 03's ``.kicad_dru`` has.
"""

from __future__ import annotations

GND, VBUS, DPLUS, DMINUS, CC1 = 1, 2, 3, 4, 5

_J1_PADS = (
    ("A1", GND, 149.475, 63.3),
    ("A4", VBUS, 148.625, 63.3),
    ("A5", CC1, 147.775, 63.3),
    ("A6", DPLUS, 146.925, 63.3),
    ("A7", DMINUS, 146.075, 63.3),
    ("A8", 0, 145.225, 63.3),
    ("A9", VBUS, 144.375, 63.3),
    ("A12", GND, 143.525, 63.3),
    ("B1", GND, 143.525, 61.95),
    ("B4", VBUS, 144.375, 61.95),
    ("B5", 0, 145.225, 61.95),
    ("B6", DPLUS, 146.075, 61.95),
    ("B7", DMINUS, 146.925, 61.95),
    ("B8", 0, 147.775, 61.95),
    ("B9", VBUS, 148.625, 61.95),
    ("B12", GND, 149.475, 61.95),
)

#: The receptacle's shield tabs (GND), which close the pour at both ends of
#: the pin rows; the two at y = 58.94 lie outside this reduction.
_J1_SHIELDS = (("SH", GND, 142.175, 62.32, 2.4), ("SH", GND, 150.825, 62.32, 2.4))

_U2_PADS = (
    ("1", DMINUS, 147.45, 66.8625),
    ("2", GND, 146.5, 66.8625),
    ("3", DPLUS, 145.55, 66.8625),
    ("4", DPLUS, 145.55, 69.1375),
    ("5", VBUS, 146.5, 69.1375),
    ("6", DMINUS, 147.45, 69.1375),
)

_R1_PADS = (("1", CC1, 138.5, 67.325), ("2", GND, 138.5, 65.675))

_COPPER: tuple = (
    ("GND", "F.Cu", (146.47, 66.89), (146.47, 67.9369), 0.5),
    ("GND", "F.Cu", (146.47, 67.9369), (146.4933, 67.9369), 0.5),
    ("GND", "F.Cu", (146.5, 66.86), (146.47, 66.89), 0.5),
    ("USB_CC1", "F.Cu", (144.1, 65.1), (143.7, 65.5), 0.2),
    ("USB_CC1", "F.Cu", (144.5, 65.1), (144.1, 65.1), 0.2),
    ("USB_CC1", "F.Cu", (144.9, 64.7), (144.5, 65.1), 0.2),
    ("USB_CC1", "F.Cu", (145.3, 64.7), (144.9, 64.7), 0.2),
    ("USB_CC1", "F.Cu", (146.1, 63.9), (145.3, 64.7), 0.2),
    ("USB_CC1", "F.Cu", (146.9, 63.9), (146.1, 63.9), 0.2),
    ("USB_CC1", "F.Cu", (147.32, 63.95), (146.82, 63.95), 0.2),
    ("USB_CC1", "F.Cu", (147.67, 63.6), (147.32, 63.95), 0.2),
    ("USB_CC1", "F.Cu", (138.525, 67.3), (138.5, 67.325), 0.2),
    ("USB_CC1", "F.Cu", (138.7, 67.3), (138.525, 67.3), 0.2),
    ("USB_CC1", "F.Cu", (138.9, 67.1), (138.7, 67.3), 0.2),
    ("USB_CC1", "F.Cu", (139.3, 67.1), (138.9, 67.1), 0.2),
    ("USB_CC1", "F.Cu", (139.7, 66.7), (139.3, 67.1), 0.2),
    ("USB_CC1", "F.Cu", (140.1, 66.7), (139.7, 66.7), 0.2),
    ("USB_CC1", "F.Cu", (140.5, 66.3), (140.1, 66.7), 0.2),
    ("USB_CC1", "F.Cu", (141.3, 66.3), (140.5, 66.3), 0.2),
    ("USB_CC1", "F.Cu", (142.1, 65.5), (141.3, 66.3), 0.2),
    ("USB_CC1", "F.Cu", (143.7, 65.5), (142.1, 65.5), 0.2),
    ("USB_D+", "B.Cu", (146.1, 64.125), (146.1, 64.7), 0.2),
    ("USB_D+", "B.Cu", (146.925, 63.3), (146.1, 64.125), 0.2),
    ("USB_D+", "F.Cu", (145.55, 65.25), (145.55, 66.8625), 0.2),
    ("USB_D+", "F.Cu", (145.55, 66.8625), (145.55, 69.1375), 0.2),
    ("USB_D+", "F.Cu", (145.55, 69.1375), (145.55, 70.2154), 0.2),
    ("USB_D+", "F.Cu", (145.55, 70.2154), (145.505, 70.2154), 0.2),
    ("USB_D+", "F.Cu", (146.075, 61.95), (146.075, 62.2), 0.2),
    ("USB_D+", "F.Cu", (146.075, 62.2), (146.925, 63.05), 0.2),
    ("USB_D+", "F.Cu", (146.1, 64.7), (145.55, 65.25), 0.2),
    ("USB_D+", "F.Cu", (146.925, 63.05), (146.925, 63.3), 0.2),
    ("USB_D+", "In2.Cu", (145.56645, 70.15395), (145.505, 70.2154), 0.2),
    ("USB_D+", "In2.Cu", (145.56645, 70.15395), (145.7125, 70.3), 0.2),
    ("USB_D+", "In2.Cu", (145.7125, 70.3), (146.325, 70.3), 0.2),
    ("USB_D+", "In2.Cu", (146.325, 70.3), (146.325, 70.7725), 0.2),
    ("USB_D-", "F.Cu", (146.9, 64.7), (147.45, 65.25), 0.2),
    ("USB_D-", "F.Cu", (147.3, 67.0125), (147.3, 68.7), 0.2),
    ("USB_D-", "F.Cu", (147.3, 68.7), (147.5, 68.9), 0.2),
    ("USB_D-", "F.Cu", (147.45, 65.25), (147.45, 66.8625), 0.2),
    ("USB_D-", "F.Cu", (147.45, 66.8625), (147.3, 67.0125), 0.2),
    ("USB_D-", "F.Cu", (147.45, 69.1375), (147.45, 70.2462), 0.2),
    ("USB_D-", "F.Cu", (147.5, 68.9), (147.5, 69.0875), 0.2),
    ("USB_D-", "F.Cu", (147.5, 69.0875), (147.45, 69.1375), 0.2),
    ("USB_D-", "In2.Cu", (146.075, 62.8), (146.075, 63.3), 0.2),
    ("USB_D-", "In2.Cu", (146.075, 63.3), (146.9, 64.125), 0.2),
    ("USB_D-", "In2.Cu", (146.675, 70.3), (146.675, 70.6275), 0.2),
    ("USB_D-", "In2.Cu", (146.9, 64.125), (146.9, 64.7), 0.2),
    ("USB_D-", "In2.Cu", (146.925, 61.95), (146.075, 62.8), 0.2),
    ("USB_D-", "In2.Cu", (147.2875, 70.3), (146.675, 70.3), 0.2),
    ("USB_D-", "In2.Cu", (147.3413, 70.2462), (147.2875, 70.3), 0.2),
    ("USB_D-", "In2.Cu", (147.45, 70.2462), (147.3413, 70.2462), 0.2),
    ("VBUS", "B.Cu", (144.37, 62.25), (144.37, 63), 0.5),
    ("VBUS", "B.Cu", (144.375, 63.3), (144.375, 65.775), 0.5),
    ("VBUS", "B.Cu", (144.375, 65.775), (144.5, 65.9), 0.5),
    ("VBUS", "F.Cu", (143.7, 66.7), (144.5, 65.9), 0.5),
    ("VBUS", "F.Cu", (143.7, 73.5), (143.7, 66.7), 0.5),
    ("VBUS", "F.Cu", (148.3577, 70.4423), (145.3, 73.5), 0.5),
    ("VBUS", "F.Cu", (146.5, 71.9), (144.9, 73.5), 0.5),
    ("VBUS", "F.Cu", (151.5, 70.3), (148.6117, 70.3), 0.5),
    ("VBUS", "F.Cu", (146.5, 69.1375), (146.5, 71.9), 0.5),
    ("VBUS", "F.Cu", (148.3577, 69.8673), (149.725, 68.5), 0.5),
    ("VBUS", "F.Cu", (148.3577, 70.4423), (148.3577, 69.8673), 0.5),
    ("VBUS", "F.Cu", (148.3577, 70.4423), (148.655, 70.4423), 0.5),
    ("VBUS", "F.Cu", (148.5, 63.425), (148.625, 63.3), 0.2),
    ("VBUS", "F.Cu", (148.625, 63.3), (148.625, 61.95), 0.2),
    ("VBUS", "F.Cu", (148.625, 63.8867), (148.625, 63.3), 0.2),
    ("VBUS", "F.Cu", (148.655, 63.58), (148.5, 63.425), 0.2),
    ("VBUS", "F.Cu", (148.655, 63.9167), (148.625, 63.8867), 0.2),
    ("VBUS", "F.Cu", (148.655, 65.1), (148.655, 63.58), 0.2),
    ("VBUS", "F.Cu", (148.655, 70.3433), (148.6117, 70.3), 0.5),
    ("VBUS", "F.Cu", (148.655, 70.4423), (148.655, 64.0423), 0.5),
)

#: The USB_D+ back track's two segments (on B.Cu from the connector pad).
_BACK = tuple(index for index, row in enumerate(_COPPER) if row[0] == "USB_D+" and row[1] == "B.Cu")
_BACK_START, _BACK_END = _COPPER[_BACK[0]][2], _COPPER[_BACK[-1]][3]

_VIAS: tuple = (
    ("GND", (146.4933, 67.9369)),
    ("USB_D+", (145.505, 70.2154)),
    ("USB_D+", (146.1, 64.7)),
    ("USB_D-", (146.9, 64.7)),
    ("USB_D-", (147.45, 70.2462)),
    ("VBUS", (144.5, 65.9)),
)

#: Net table: number by name, in file order.
NETS = {"GND": GND, "VBUS": VBUS, "USB_D+": DPLUS, "USB_D-": DMINUS, "USB_CC1": CC1}

_HEAD = """(kicad_pcb
\t(version 20241229)
\t(generator "kct")
\t(general (thickness 1.6))
\t(paper "A4")
\t(layers
\t\t(0 "F.Cu" signal)
\t\t(1 "In1.Cu" signal)
\t\t(2 "In2.Cu" signal)
\t\t(31 "B.Cu" signal)
\t\t(44 "Edge.Cuts" user)
\t)
\t(setup
\t\t(pad_to_mask_clearance 0)
\t)
"""

_POUR = """\t(zone
\t\t(net 1)
\t\t(net_name "GND")
\t\t(layer "{layer}")
\t\t(uuid "00000000-0000-0000-0000-0000000000e{suffix}")
\t\t(hatch edge 0.5)
\t\t(connect_pads (clearance 0.2))
\t\t(min_thickness 0.2)
\t\t(fill yes (thermal_gap 0.3) (thermal_bridge_width 0.3))
\t\t(polygon (pts (xy 136.5 60.5) (xy 151.5 60.5) (xy 151.5 73.5) (xy 136.5 73.5)))
\t)
"""


def _num(value: float) -> str:
    text = f"{value:.6f}".rstrip("0").rstrip(".")
    return text or "0"


def _board(copper: tuple = _COPPER, vias: tuple = _VIAS, lock_via: int = -1) -> str:
    out = [_HEAD]
    out.append('\t(net 0 "")\n')
    for name, number in NETS.items():
        out.append(f'\t(net {number} "{name}")\n')
    out.append(
        '\t(footprint "Reduction:J1"\n\t\t(layer "F.Cu")\n'
        '\t\t(uuid "00000000-0000-0000-0000-000000000001")\n\t\t(at 0 0)\n'
        '\t\t(property "Reference" "J1" (at 0 -2) (layer "F.SilkS") (uuid "00000000-0000-0000-0000-0000000000a1"))\n'
        "\t\t(attr through_hole)\n"
    )
    pads = [(number, net, x, y, "circle", 0.7, 0.7) for number, net, x, y in _J1_PADS]
    pads += [(number, net, x, y, "oval", 0.9, length) for number, net, x, y, length in _J1_SHIELDS]
    for index, (number, net, x, y, shape, wide, tall) in enumerate(pads):
        out.append(
            f'\t\t(pad "{number}" thru_hole {shape} (at {_num(x)} {_num(y)}) (size {wide} {tall})'
            f' (drill 0.4) (layers "*.Cu" "*.Mask") (net {net})'
            f' (uuid "00000000-0000-0000-0000-0000000001{index:02x}"))\n'
        )
    out.append("\t)\n")
    out.append(
        '\t(footprint "Reduction:U2"\n\t\t(layer "F.Cu")\n'
        '\t\t(uuid "00000000-0000-0000-0000-000000000002")\n\t\t(at 0 0)\n'
        '\t\t(property "Reference" "U2" (at 0 -2) (layer "F.SilkS") (uuid "00000000-0000-0000-0000-0000000000a2"))\n'
        "\t\t(attr smd)\n"
    )
    for index, (number, net, x, y) in enumerate(_U2_PADS):
        out.append(
            f'\t\t(pad "{number}" smd roundrect (at {_num(x)} {_num(y)} 270) (size 1.325 0.6)'
            f' (layers "F.Cu" "F.Paste" "F.Mask") (roundrect_rratio 0.25) (net {net})'
            f' (uuid "00000000-0000-0000-0000-0000000002{index:02x}"))\n'
        )
    out.append("\t)\n")
    out.append(
        '\t(footprint "Reduction:R1"\n\t\t(layer "F.Cu")\n'
        '\t\t(uuid "00000000-0000-0000-0000-000000000003")\n\t\t(at 0 0)\n'
        '\t\t(property "Reference" "R1" (at 0 -2) (layer "F.SilkS") (uuid "00000000-0000-0000-0000-0000000000a3"))\n'
        "\t\t(attr smd)\n"
    )
    for index, (number, net, x, y) in enumerate(_R1_PADS):
        out.append(
            f'\t\t(pad "{number}" smd roundrect (at {_num(x)} {_num(y)} 90) (size 0.8 0.95)'
            f' (layers "F.Cu" "F.Paste" "F.Mask") (roundrect_rratio 0.25) (net {net})'
            f' (uuid "00000000-0000-0000-0000-0000000003{index:02x}"))\n'
        )
    out.append("\t)\n")
    out.append(
        "\t(gr_rect (start 136 60) (end 152 74) (stroke (width 0.1) (type default))"
        ' (fill none) (layer "Edge.Cuts") (uuid "00000000-0000-0000-0000-0000000000f1"))\n'
    )
    for index, (net, layer, start, end, width) in enumerate(copper):
        out.append(
            f"\t(segment (start {_num(start[0])} {_num(start[1])}) (end {_num(end[0])} {_num(end[1])})"
            f' (width {_num(width)}) (layer "{layer}") (net {NETS[net]})'
            f' (uuid "00000000-0000-0000-0000-0000000001{index:02x}"))\n'
        )
    for index, (net, (x, y)) in enumerate(vias):
        locked = " (locked yes)" if index == lock_via else ""
        out.append(
            f'\t(via (at {_num(x)} {_num(y)}) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu")'
            f'{locked} (net {NETS[net]}) (uuid "00000000-0000-0000-0000-0000000002{index:02x}"))\n'
        )
    out.append(_POUR.format(layer="F.Cu", suffix="1"))
    out.append(_POUR.format(layer="B.Cu", suffix="2"))
    out.append(")\n")
    return "".join(out)


#: The split as staged on Board 03: the pocket holds U2.2 and its via.
LAUNCH = _board()

#: The USB_D+ launch via locked: a slide would have to take it off.
LOCKED_VIA = _board(lock_via=2)

#: The USB_D+ back track detoured: longer than any staircase that could
#: replace it, so a slide would change the net's length (and the pair's skew).
DETOURED_BACK = _board(
    copper=(
        *_COPPER[: _BACK[0]],
        ("USB_D+", "B.Cu", (146.925, 63.3), (146.925, 64.0), 0.2),
        ("USB_D+", "B.Cu", (146.925, 64.0), (146.1, 64.0), 0.2),
        ("USB_D+", "B.Cu", (146.1, 64.0), _BACK_END, 0.2),
        *_COPPER[_BACK[1] + 1 :],
    )
)

#: The USB_D+ back track cut short of the connector pad: the via's back
#: track is anchored on nothing, so the via is left alone.
DANGLING_BACK = _board(copper=(*_COPPER[: _BACK[1]], *_COPPER[_BACK[1] + 1 :]))

#: The project rules beside the board: Board 03 keeps 0.3 mm around its GND
#: pours while the zone says 0.2, and 0.15 mm between the USB nets' copper.
RULES = """(version 1)

(rule "Zone clearance - GND"
  (condition "(A.Type == 'Zone' && A.NetName == 'GND') || (B.Type == 'Zone' && B.NetName == 'GND')")
  (constraint clearance (min 0.3mm)))
(rule "Reviewed clearance - Differential"
  (condition "!(A.Type == 'Pad' && B.Type == 'Pad' && A.Reference == B.Reference)")
  (constraint clearance (min 0.15mm)))
"""
