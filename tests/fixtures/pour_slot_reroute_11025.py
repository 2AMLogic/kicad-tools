"""A committed reduction of Board 03's fixed-pad VCC pour slot (Issue #11025).

Shape (board-relative mm, F.Cu only):

* ``U1.2`` (VCC) is a fixed pad at ``(10, 10)``; its only track ``M`` runs
  straight up to ``(10, 8.7)`` -- parallel to ``USB_MCU_D-`` at ``x = 9.0``
  with the Board 03 edge gap of 0.625 mm (0.50 and 0.25 mm tracks on a
  1.000 mm pitch).
* ``M``'s far end continues right (``B``) and down into ``U1.44`` (VCC), so
  the net body is reachable from inside the package.
* ``U1.44`` also feeds a run ``C`` south of the pad row down to ``C1.1``.
* A GND pour with 0.250 mm clearance and 0.300 mm min thickness gives the
  Board 03 threshold of 0.800 mm, so ``M`` slots it.

Native DRC on this board (pinned image) reports no clearance or connectivity
finding, so the baseline for the reduction is clean apart from the
``lib_footprint_issues`` a hand-written footprint always carries.
"""

from __future__ import annotations

VCC, DMinus, GND = 1, 2, 3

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
	(footprint "Reduction:U1"
		(layer "F.Cu")
		(uuid "00000000-0000-0000-0000-000000000001")
		(at 0 0)
		(property "Reference" "U1" (at 0 0) (layer "F.SilkS") (uuid "00000000-0000-0000-0000-0000000000a1"))
		(property "Value" "MCU" (at 0 0) (layer "F.Fab") (uuid "00000000-0000-0000-0000-0000000000a2"))
		(pad "1" smd rect (at 13 10) (size 0.3 1.5) (layers "F.Cu" "F.Mask") (net 3 "GND") (uuid "00000000-0000-0000-0000-0000000000b1"))
		(pad "2" smd rect (at 10 10) (size 0.3 1.5) (layers "F.Cu" "F.Mask") (net 1 "VCC") (uuid "00000000-0000-0000-0000-0000000000b2"))
		(pad "3" smd rect (at 9 10) (size 0.3 1.5) (layers "F.Cu" "F.Mask") (net 2 "USB_MCU_D-") (uuid "00000000-0000-0000-0000-0000000000b3"))
		(pad "44" smd rect (at 11.8 10) (size 0.3 1.5) (layers "F.Cu" "F.Mask") (net 1 "VCC") (uuid "00000000-0000-0000-0000-0000000000b4"))
	)
	(footprint "Reduction:J1"
		(layer "F.Cu")
		(uuid "00000000-0000-0000-0000-000000000002")
		(at 0 0)
		(property "Reference" "J1" (at 0 0) (layer "F.SilkS") (uuid "00000000-0000-0000-0000-0000000000c1"))
		(property "Value" "USB" (at 0 0) (layer "F.Fab") (uuid "00000000-0000-0000-0000-0000000000c2"))
		(pad "A7" smd rect (at 9 7.6) (size 0.6 1.0) (layers "F.Cu" "F.Mask") (net 2 "USB_MCU_D-") (uuid "00000000-0000-0000-0000-0000000000d1"))
		(pad "A9" smd rect (at 13 7.6) (size 0.6 1.0) (layers "F.Cu" "F.Mask") (net 3 "GND") (uuid "00000000-0000-0000-0000-0000000000d2"))
	)
	(footprint "Reduction:C1"
		(layer "F.Cu")
		(uuid "00000000-0000-0000-0000-000000000003")
		(at 0 0)
		(property "Reference" "C1" (at 0 0) (layer "F.SilkS") (uuid "00000000-0000-0000-0000-0000000000c3"))
		(property "Value" "100nF" (at 0 0) (layer "F.Fab") (uuid "00000000-0000-0000-0000-0000000000c4"))
		(pad "1" smd rect (at 11.8 12.9) (size 0.6 0.8) (layers "F.Cu" "F.Mask") (net 1 "VCC") (uuid "00000000-0000-0000-0000-0000000000d3"))
		(pad "2" smd rect (at 13 12.9) (size 0.6 0.8) (layers "F.Cu" "F.Mask") (net 3 "GND") (uuid "00000000-0000-0000-0000-0000000000d4"))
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
		(polygon (pts (xy 4 4) (xy 18 4) (xy 18 16) (xy 4 16)))
	)
	(gr_rect (start 3 3) (end 19 17) (stroke (width 0.1) (type default)) (fill none) (layer "Edge.Cuts") (uuid "00000000-0000-0000-0000-0000000000f1"))
	(segment (start 9 8.1) (end 9 9.25) (width 0.25) (layer "F.Cu") (uuid "00000000-0000-0000-0000-000000000011") (net 2))
	(segment (start 10 8.7) (end 10 10) (width 0.5) (layer "F.Cu") (uuid "00000000-0000-0000-0000-000000000012") (net 1))
	(segment (start 10 8.7) (end 11.8 8.7) (width 0.5) (layer "F.Cu") (uuid "00000000-0000-0000-0000-000000000013") (net 1))
	(segment (start 11.8 8.7) (end 11.8 9.3) (width 0.5) (layer "F.Cu") (uuid "00000000-0000-0000-0000-000000000014") (net 1))
	(segment (start 11.8 10.75) (end 11.8 12.7) (width 0.5) (layer "F.Cu") (uuid "00000000-0000-0000-0000-000000000015") (net 1))
)
"""

#: The pad-ended run the stock cleanup leaves alone.
MOVER = ((10.0, 8.7), (10.0, 10.0))
