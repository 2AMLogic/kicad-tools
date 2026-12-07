Manufacturing package for simple_led_routed.kicad_pcb

Fabrication tier : jlcpcb
Mode             : assembly
Generated        : 2026-11-30T09:25:00Z

Assembly package: BOM and CPL are included.
CPL rotations combine the KiCad angle with a catalog-part or footprint table offset.
Project overrides in cpl_rotations.yaml take precedence. Before ordering, open the JLCPCB placement preview.
Check each part's leads against its pads and verify pin 1 or polarity against the board markings.

Contents
--------
  assembly-back.pdf
  assembly-front.pdf
  bom_jlcpcb.csv
  check-report.json
  cpl_jlcpcb.csv
  gerbers/gerbers.zip
  images/assembly.png
  images/layer_B_Cu.png
  images/layer_F_Cu.png
  images/pcb_back.png
  images/pcb_copper.png
  images/pcb_front.png
  images/schematic_simple_led.png
  kicad_project.zip
  manifest.json
  native-drc.json
  procurement-review.md
  report.md
  report.pdf
  schematic.pdf

Hand-solder / through-hole items
--------------------------------
  The following through-hole parts are INCLUDED in the CPL and BOM for fab assembly (flag for procurement review):
  D1, J1

Warning review (per rule)
-------------------------
  no warnings reported
  All assembly-affecting warning counts are zero.

Copper cleanup
--------------
  copper_cleanup: applied; exact-duplicate copper removed: 0 segment(s), 0 via(s)
  step dedupe: applied (segments=0, vias=0)
  step redundant_copper: not-needed (findings=0)
  step prune: applied (segments_removed=0, ends_snapped=0)
  step optimize_traces: applied (segments_before=2, segments_after=2, corners_before=1, corners_after=1, layers=2, copper_oz=1.0)

LCSC stock order
----------------
  order size: 5 board(s)
  no parts declared as held in operator inventory
  parts data sources: parts cache searched, no matching row; offline catalog searched, match found
  stock check WARN: Stock not verified: 2 assigned LCSC number(s) found in neither the parts cache nor the offline catalog; 1 other part(s) have recorded stock; parts cache searched, no matching row; offline catalog searched, match found

Assembly prep
-------------
  fiducials: applied
  board_info: applied

Accepted-risk waivers
---------------------
  no accepted-risk waivers

Sign-off
--------
  Fresh kct check and native KiCad DRC (saved and refilled copper): zero errors.
  Procurement identities reviewed against supplier listings; see procurement-review.md and source project.kct.
