# Board 03 USB launch repair (Issue #11306)

Produced by `engineering/usb_launch_11306.py` (SHA-256 `a9adc4c16cdb80615ac394891588e5b486f339d6ed993c7b2e9ef245488d15c9`) on 2026-12-01T12:23:48Z in 294 s, on KiCad 10.0.6 (image `kicad/kicad@sha256:18693567392b80da435f9fa952ce3a3e534c66eb5a6033f5b9c80aa3b19dd3ec`), from tool revision `9f84c09ee407f48aa27bf7976f0c7c1d88731c56` with uncommitted changes. The full record is `usb-launch-11306.json`.

Input PCB `staged/usb_joystick_routed.kicad_pcb` has SHA-256 `f697147bfb440fdd728eb7929ef08b5db811ef7c8aa11c360276fafcfe4060f9`.
Routing plan `staged/rail-width-plan.json` has SHA-256 `e87ca6d1670fd6e0595f8f46e8cb312b7ea584f76aa59688881648d36b479ccc`.

## Derived repair

`kct repair-plane-split BOARD --max-span-mm 60 --mfr jlcpcb --layers 4` exited 0 and saved True; the input is byte-identical (True). The dry run exited 0 with the input unchanged (True) and named the same moves:

* slid [USB_D+] via from (146.100, 64.700) to (145.550, 65.250) along its own track, its F.Cu track onto B.Cu from (146.925, 63.300); net length unchanged; 3 segment(s) / 2.520 mm off, (145.550, 65.250) via(s) on, 2.520 mm on; zone [GND] on F.Cu: 2 -> 2 pad-bearing pieces; 48 length-neutral slide(s) offered, the split replanned on 1 staged board(s) before one let a transfer join
  * segment `19c95838-d977-5a38-89f2-e105d74ad40a` off
  * segment `cc23c866-7896-52a1-a287-c14b1d008ca8` off
  * segment `74fa85e4-7fa1-523e-878e-80785cbd53cf` off
  * via `b02c026e-7b00-56a6-8bd3-154b0f7e49ff` off
  * via on at (145.550, 65.250) mm
  * B.Cu (146.925, 63.300) -> (145.550, 64.675)
  * B.Cu (145.550, 64.675) -> (145.550, 65.250)
* transferred [USB_CC1] from F.Cu to B.Cu, anchored on through-hole pad J1.A5: 12 segment(s) / 8.689 mm off, the far part of the cut one back on, (140.288, 66.512) via(s) on, 9.291 mm on; zone [GND] on F.Cu: 2 -> 1 pad-bearing pieces
  * segment `b934327b-00ed-5c09-8fa8-cce804ff3fc9` off
  * segment `2832f710-ae06-59d4-acfd-53066d41ad47` off
  * segment `add68d9d-c51c-5bd5-b9ed-acf5e18d185f` off
  * segment `aa2b5573-e3fd-5737-a9ef-9991839d2d7c` off
  * segment `91bc1c9c-7ca2-5357-8b23-3b8da40a3aba` off
  * segment `8ba0ea9e-e929-5ea7-8897-18546a26af11` off
  * segment `7a41d931-f496-5b37-9051-d8fcde2ea88a` off
  * segment `6e95c1f8-69e3-5c94-9c30-b00799ec3a60` off
  * segment `6c7f8b57-c02a-516e-b20f-800efcd5a56d` off
  * segment `6bc12cb4-0e47-50d1-8818-fffff226096d` off
  * segment `6b81f0fb-17e1-5ebd-921f-6bb181c1f5c2` off
  * segment `47a9f297-bf21-5551-9c0b-fd49b3ace916` off
  * via on at (140.288, 66.512) mm
  * B.Cu (147.670, 63.600) -> (147.670, 64.800)
  * B.Cu (147.670, 64.800) -> (145.958, 66.512)
  * B.Cu (145.958, 66.512) -> (140.288, 66.512)
  * F.Cu (140.288, 66.512) -> (140.100, 66.700)

## Measurements

| Measurement | Input | Repaired |
| --- | --- | --- |
| Plotted F.Cu GND contacts by region (KiCad Gerber) | [47, 2] of 49 | [49] of 49 |
| Saved-fill GND/F.Cu contacts by region | [47, 2] | [49] |
| Native DRC, saved copper | 0 violations / 0 opens | 0 violations / 0 opens |
| Native DRC, independently refilled copy | 0 violations / 0 opens | 0 violations / 0 opens |
| KiCad physical pad groups | 27 groups / 142 pads | 27 groups / 142 pads, same as input |
| Copper and label LVS | label clean, copper clean, 129 bound pads, 0 mismatches | label clean, copper clean, 129 bound pads, 0 mismatches |
| USB D+ / D- copper, coupled run, skew | 15.917195 / 15.924847 mm, common 4.070927 mm, skew 0.007652 mm | 15.917195 / 15.924847 mm, common 4.070927 mm, skew 0.007652 mm |
| Strict manufacturing check errors / warnings / waivers | 0 / 26 / 0 | 0 / 25 / 0 |

## Controls

| Control | Result |
| --- | --- |
| USB_D+ launch via locked | exit 2, saved False, input unchanged True, output written False: zone [GND] on F.Cu: no foreign track span can carry a transfer; zone [GND] on F.Cu: 48 length-neutral pair-member via slide(s) tried, none kept (locked_via -- [USB_D+] via slide, 4 segment(s) / 4.120 mm, via (146.100, 64.700) to (145.550, 66.850), its F.Cu track onto B.Cu from (146.925, 63.300)) |
| slide_alone | F.Cu GND contacts by region [47, 2] of 49 (fill [47, 2]), native DRC on the refilled copy 0 violations / 0 opens |
| reroute_alone | F.Cu GND contacts by region [47, 2] of 49 (fill [47, 2]), native DRC on the refilled copy 0 violations / 0 opens |

The manufacturing archive and release checks belong to #8900.
