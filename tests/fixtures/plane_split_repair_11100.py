"""Two-layer controls for the plane-split repair (Issue #11100).

Shape (mm, F.Cu): a 22 x 12 GND pour over ``(4, 4) - (26, 16)`` on a 30 x 24
board, with a through-hole GND pad ``J1.1`` at ``(8, 10)`` in its left half
and ``J2.1`` at ``(22, 10)`` in its right half.  A ``SIG`` track runs down
``x = 15`` from the SMD pad ``R1.1`` above the pour to ``R2.1`` below it, so
the pour's left and right halves are two pad-bearing pieces.  A GND track on
B.Cu (``J1.1 -> (8, 20) -> (22, 20) -> J2.1``) keeps the net connected around
the split, as Board 03's inner planes do, so native DRC opens nothing.

* :data:`SPLIT` -- the split as routed; the middle SIG segment
  ``(15, 4.5) -> (15, 15.5)`` is the span a transfer moves to B.Cu between
  vias on its two end nodes.
* :data:`KEEPOUT` -- :data:`SPLIT` plus a B.Cu rule area over
  ``(12, 3) - (18, 17)`` that forbids tracks and vias, so every transfer of
  that span lands its path or its vias inside it.
* :data:`CONTINUOUS` -- :data:`SPLIT` with the span already on B.Cu between
  the two vias: the pour is one piece and there is nothing to repair.
* :data:`VIA_SPLIT` -- the cut reaches the pour through a layer-change via
  with one track on each outer layer (Issue #11283), so the repair relocates
  the via instead of adding a pair; :data:`VIA_SPLIT_STEPPED` adds a node
  halfway down its chain.  :data:`VIA_SPLIT_END_VIA` puts a ``SIG`` through
  via at the chain's end node already, taking a branch on to a B.Cu pad
  (Issue #11330), so the relocation lands on it and adds none.

Native DRC on each (pinned image) reports no clearance or connectivity
finding, so the baseline is clean apart from the ``lib_footprint_issues`` a
hand-written footprint always carries.
"""

from __future__ import annotations

GND, SIG = 1, 2

_HEAD = """(kicad_pcb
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
	(net 1 "GND")
	(net 2 "SIG")
	(footprint "Reduction:J1"
		(layer "F.Cu")
		(uuid "00000000-0000-0000-0000-000000000001")
		(at 8 10)
		(property "Reference" "J1" (at 0 -2) (layer "F.SilkS") (uuid "00000000-0000-0000-0000-0000000000a1"))
		(property "Value" "GND_A" (at 0 0) (layer "F.Fab") (uuid "00000000-0000-0000-0000-0000000000a2"))
		(attr through_hole)
		(pad "1" thru_hole circle (at 0 0) (size 1.6 1.6) (drill 0.8) (layers "*.Cu" "*.Mask") (net 1 "GND") (uuid "00000000-0000-0000-0000-0000000000b1"))
	)
	(footprint "Reduction:J2"
		(layer "F.Cu")
		(uuid "00000000-0000-0000-0000-000000000002")
		(at 22 10)
		(property "Reference" "J2" (at 0 -2) (layer "F.SilkS") (uuid "00000000-0000-0000-0000-0000000000a3"))
		(property "Value" "GND_B" (at 0 0) (layer "F.Fab") (uuid "00000000-0000-0000-0000-0000000000a4"))
		(attr through_hole)
		(pad "1" thru_hole circle (at 0 0) (size 1.6 1.6) (drill 0.8) (layers "*.Cu" "*.Mask") (net 1 "GND") (uuid "00000000-0000-0000-0000-0000000000b2"))
	)
	(footprint "Reduction:R1"
		(layer "F.Cu")
		(uuid "00000000-0000-0000-0000-000000000003")
		(at 15 2.5)
		(property "Reference" "R1" (at 2 0) (layer "F.SilkS") (uuid "00000000-0000-0000-0000-0000000000a5"))
		(property "Value" "SIG_A" (at 0 0) (layer "F.Fab") (uuid "00000000-0000-0000-0000-0000000000a6"))
		(attr smd)
		(pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu" "F.Paste" "F.Mask") (net 2 "SIG") (uuid "00000000-0000-0000-0000-0000000000b3"))
	)
	(footprint "Reduction:R2"
		(layer "F.Cu")
		(uuid "00000000-0000-0000-0000-000000000004")
		(at 15 17.5)
		(property "Reference" "R2" (at 2 0) (layer "F.SilkS") (uuid "00000000-0000-0000-0000-0000000000a7"))
		(property "Value" "SIG_B" (at 0 0) (layer "F.Fab") (uuid "00000000-0000-0000-0000-0000000000a8"))
		(attr smd)
		(pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu" "F.Paste" "F.Mask") (net 2 "SIG") (uuid "00000000-0000-0000-0000-0000000000b4"))
	)
	(gr_rect (start 0 0) (end 30 24) (stroke (width 0.1) (type default)) (fill none) (layer "Edge.Cuts") (uuid "00000000-0000-0000-0000-0000000000f1"))
	(segment (start 8 10) (end 8 20) (width 0.3) (layer "B.Cu") (uuid "00000000-0000-0000-0000-000000000011") (net 1))
	(segment (start 8 20) (end 22 20) (width 0.3) (layer "B.Cu") (uuid "00000000-0000-0000-0000-000000000012") (net 1))
	(segment (start 22 20) (end 22 10) (width 0.3) (layer "B.Cu") (uuid "00000000-0000-0000-0000-000000000013") (net 1))
	(segment (start 15 2.5) (end 15 4.5) (width 0.2) (layer "F.Cu") (uuid "00000000-0000-0000-0000-000000000014") (net 2))
	(segment (start 15 15.5) (end 15 17.5) (width 0.2) (layer "F.Cu") (uuid "00000000-0000-0000-0000-000000000015") (net 2))
"""

_POUR = """	(zone
		(net 1)
		(net_name "GND")
		(layer "F.Cu")
		(uuid "00000000-0000-0000-0000-0000000000e1")
		(hatch edge 0.5)
		(connect_pads (clearance 0.2))
		(min_thickness 0.25)
		(fill yes (thermal_gap 0.3) (thermal_bridge_width 0.3))
		(polygon (pts (xy 4 4) (xy 26 4) (xy 26 16) (xy 4 16)))
	)
)

"""

#: The split as routed: the span is the one SIG segment inside the pour.
SPAN = ((15.0, 4.5), (15.0, 15.5))

SPLIT = (
    _HEAD
    + (
        '\t(segment (start 15 4.5) (end 15 15.5) (width 0.2) (layer "F.Cu")'
        ' (uuid "00000000-0000-0000-0000-000000000016") (net 2))\n'
    )
    + _POUR
)

#: A B.Cu rule area over the span blocks every transfer of it.
KEEPOUT = SPLIT.replace(
    "\t(zone\n\t\t(net 1)",
    "\t(zone\n"
    "\t\t(net 0)\n"
    '\t\t(layers "B.Cu")\n'
    '\t\t(uuid "00000000-0000-0000-0000-0000000000e2")\n'
    "\t\t(hatch edge 0.5)\n"
    "\t\t(connect_pads (clearance 0))\n"
    "\t\t(min_thickness 0.25)\n"
    "\t\t(keepout (tracks not_allowed) (vias not_allowed))\n"
    "\t\t(fill (thermal_gap 0.5) (thermal_bridge_width 0.5))\n"
    "\t\t(polygon (pts (xy 12 3) (xy 18 3) (xy 18 17) (xy 12 17)))\n"
    "\t)\n"
    "\t(zone\n\t\t(net 1)",
)

#: The pour is already one piece: the span sits on B.Cu between two vias.
CONTINUOUS = (
    _HEAD
    + (
        '\t(via (at 15 4.5) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 2)'
        ' (uuid "00000000-0000-0000-0000-000000000016"))\n'
        '\t(via (at 15 15.5) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 2)'
        ' (uuid "00000000-0000-0000-0000-000000000017"))\n'
        '\t(segment (start 15 4.5) (end 15 15.5) (width 0.2) (layer "B.Cu")'
        ' (uuid "00000000-0000-0000-0000-000000000018") (net 2))\n'
    )
    + _POUR
)

#: A layer-change via with one track on each outer layer, relocated with them
#: (Issue #11283).  ``SIG`` reaches the pour through via ``A`` above it and a
#: B.Cu back track down to via ``V`` on the pour's top edge; from ``V`` the
#: F.Cu chain cuts the pour as in :data:`SPLIT`.  ``V`` has a single track on
#: F.Cu, so the plain-chain walk cannot start there; the repair moves it to
#: ``(15, 15.5)`` with its F.Cu chain and re-routes the back track from ``A``,
#: where it is anchored, so no colinear stub is left behind.
BACK_VIA = (15.0, 3.0)
VIA = (15.0, 4.4)
VIA_UUID = "00000000-0000-0000-0000-000000000018"
VIA_LINE = f'(uuid "{VIA_UUID}"))'
BACK_UUID = "00000000-0000-0000-0000-000000000017"
BACK_LINE = f'(uuid "{BACK_UUID}") (net 2))'
CHAIN_UUID = "00000000-0000-0000-0000-000000000019"
_CHAIN = (
    '\t(segment (start 15 4.4) (end 15 15.5) (width 0.2) (layer "F.Cu")'
    f' (uuid "{CHAIN_UUID}") (net 2))\n'
)

VIA_SPLIT = (
    _HEAD.replace("(at 15 2.5)", "(at 15 1.5)").replace(
        '\t(segment (start 15 2.5) (end 15 4.5) (width 0.2) (layer "F.Cu")'
        ' (uuid "00000000-0000-0000-0000-000000000014") (net 2))\n',
        '\t(segment (start 15 1.5) (end 15 3) (width 0.2) (layer "F.Cu")'
        ' (uuid "00000000-0000-0000-0000-000000000014") (net 2))\n'
        '\t(via (at 15 3) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 2)'
        ' (uuid "00000000-0000-0000-0000-000000000016"))\n'
        '\t(segment (start 15 3) (end 15 4.4) (width 0.2) (layer "B.Cu")'
        f' (uuid "{BACK_UUID}") (net 2))\n'
        '\t(via (at 15 4.4) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 2)'
        f' (uuid "{VIA_UUID}"))\n',
    )
    + _CHAIN
    + _POUR
)

#: :data:`VIA_SPLIT` with a node halfway down the chain: a relocation to that
#: node leaves the lower half still cutting the pour, so the via must go on to
#: ``(15, 15.5)``.
VIA_SPLIT_STEPPED = VIA_SPLIT.replace(
    _CHAIN,
    '\t(segment (start 15 4.4) (end 15 10) (width 0.2) (layer "F.Cu")'
    f' (uuid "{CHAIN_UUID}") (net 2))\n'
    '\t(segment (start 15 10) (end 15 15.5) (width 0.2) (layer "F.Cu")'
    ' (uuid "00000000-0000-0000-0000-00000000001a") (net 2))\n',
)

#: :data:`VIA_SPLIT` with a ``SIG`` through via already at the chain's end
#: node, taking a branch on to a B.Cu pad (Issue #11330): the relocation
#: lands on that via and adds none.
END_VIA = (15.0, 15.5)
BRANCH_END = (19.5, 15.5)
END_VIA_UUID = "00000000-0000-0000-0000-00000000001f"
END_VIA_LINE = f'(net 2) (uuid "{END_VIA_UUID}"))'
_R3 = """	(footprint "Reduction:R3"
		(layer "B.Cu")
		(uuid "00000000-0000-0000-0000-000000000005")
		(at 20 15.5)
		(property "Reference" "R3" (at 2 0) (layer "B.SilkS") (uuid "00000000-0000-0000-0000-0000000000a9") (effects (font (size 1 1) (thickness 0.15)) (justify mirror)))
		(property "Value" "SIG_C" (at 0 0) (layer "B.Fab") (uuid "00000000-0000-0000-0000-0000000000aa") (effects (font (size 1 1) (thickness 0.15)) (justify mirror)))
		(attr smd)
		(pad "1" smd rect (at 0 0) (size 1 1) (layers "B.Cu" "B.Paste" "B.Mask") (net 2 "SIG") (uuid "00000000-0000-0000-0000-0000000000b5"))
	)
"""
_END_VIA = (
    '\t(via (at 15 15.5) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 2)'
    f' (uuid "{END_VIA_UUID}"))\n'
    '\t(segment (start 15 15.5) (end 19.5 15.5) (width 0.2) (layer "B.Cu")'
    ' (uuid "00000000-0000-0000-0000-000000000020") (net 2))\n'
)


def _with_end_via(text: str) -> str:
    """``text`` with the branch via at the chain's end node and its B.Cu branch."""
    return text.replace("\t(gr_rect", _R3 + "\t(gr_rect").replace(
        "\t(zone\n", _END_VIA + "\t(zone\n"
    )


VIA_SPLIT_END_VIA = _with_end_via(VIA_SPLIT)

#: :data:`VIA_SPLIT_STEPPED` with the same end via: the move onto it needs no
#: via, so it ranks ahead of the one-via move to the halfway node.
VIA_SPLIT_STEPPED_END_VIA = _with_end_via(VIA_SPLIT_STEPPED)
