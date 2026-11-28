# Board 03 acute-branch measurement (Issue #10732)

Produced by `engineering/acute_branch_10732.py` (SHA-256 `ecb3ac3bc762e3b985c30e078513d52e785d577ae2b352c3043455f5ecf471be`) on 2026-11-28T20:41:54Z in 384 s, on KiCad 10.0.6 (native kicad-cli), from tool revision `317ad183b5861b95dee42fcb86a130e0cc338da7`. The full record is `acute-branch-10732.json`.

Input PCB `/coordinated/usb_joystick_routed.kicad_pcb` has SHA-256 `28abe0206cc0f39302c0338056bc112d4878abbc9650cec2a80444153fe06bbf`.
Reviewed routing plan `/reviewed/routing-plan.json` has SHA-256 `1a061a05d8adb37f54e85bad5d63c8d8ce79ce06a6cbdf0d6a3f8709fc14679b`.

The run measured a scratch copy after each step of the readiness copper cleanup.

## Stages

| Stage | `sharp_trace_corner` sites | PCB SHA-256 | `kct check` errors / warnings |
| --- | ---: | --- | --- |
| `input` | 19 | `28abe0206cc0f393` | 0 / 133 |
| `dedupe` | 19 | `28abe0206cc0f393` | not measured |
| `redundant-copper` | 19 | `28abe0206cc0f393` | 0 / 133 |
| `acute-branch` | 2 | `790cc42d4c3457d5` | 0 / 116 |

## Acute-branch pass

`kct fix-drc --only acute-branch --mfr jlcpcb-tier1` planned 19 tap findings and kept 17 edits, each re-checked on the saved, refilled board with `kct check`'s rule set and native DRC. The command exited 2.

| Residual site (sheet coordinates in mm) | Tap or junction | Reason |
| --- | --- | --- |
| `BTN3` B.Cu (141.700000, 92.300000), 45° | `0c779142-4bf7-5089-850e-3f4e82c4685b` | `new_redundant_copper_staircase` |
| `JOY_X` F.Cu (145.300000, 84.700000), 45° | `c5087b5c-a1d6-5124-9a05-a03e5c694a7e` | `new_redundant_copper_staircase` |

## Saved and refilled copper

| Measurement | Input | After the cleanup |
| --- | --- | --- |
| Native DRC, saved copper (pinned KiCad 10.0.6) | 0 violations / 0 opens | 0 violations / 0 opens |
| Native DRC, independently refilled copy | 0 violations / 0 opens | 0 violations / 0 opens |
| KiCad physical pad groups | 27 groups / 142 pads | 27 groups / 142 pads |
| Copper and label LVS | label clean, copper clean, 129 bound pads | label clean, copper clean, 129 bound pads |
| USB D+ / D- copper length (mm) | 15.917195 / 15.924847 | 15.917195 / 15.924847 |
| USB common coupled run (mm) | 4.070927 | 4.070927 |
| USB D+ / D- skew (mm) | 0.007652 | 0.007652 |
| `kct check` (jlcpcb-tier1) errors / warnings | 0 / 133 | 0 / 116 |
| Mask assessment | complete, 359 `mask_to_copper*` findings | complete, 359 `mask_to_copper*` findings |
| Strict manufacturing check (`check_manufacturing.py`) | 0 errors / 33 warnings | 0 errors / 16 warnings |

The strict check recorded ERC `PASSED` (0 error(s), 0 warning(s)) on the input and `PASSED` (0 error(s), 0 warning(s)) after cleanup. Its final manifest check was `NOT RUN`. The manufacturing reissue is tracked in #8900.

## Rule-set census

| Rule | Input | After redundant-copper | After acute-branch |
| --- | ---: | ---: | ---: |
| `bypass_distance_unassociated` | 7 | 7 | 7 |
| `diffpair_routing_continuity` | 1 | 1 | 1 |
| `mask_to_copper` | 358 | 358 | 358 |
| `mask_to_copper_openings` | 1 | 1 | 1 |
| `netclass_sidecar_mismatch` | 5 | 5 | 5 |
| `plane_split` | 2 | 2 | 2 |
| `pour_slot` | 7 | 7 | 7 |
| `sharp_trace_corner` | 19 | 19 | 2 |

Rule counts changed by the acute-branch pass include `sharp_trace_corner` 19 -> 2.
