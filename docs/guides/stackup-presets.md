# Named JLCPCB stackups and legacy migration

Select the physical factory construction explicitly when calculating controlled
impedance or preparing an order. The 1.6 mm stackups below use the supplier's
finished copper and dielectric dimensions, read from the
[JLCPCB stackup selector](https://jlcpcb.com/impedance). The two 1 / 0.5 oz
constructions were checked against JLCPCB's primary impedance table on
2026-09-10; the two 2 oz outer constructions (`JLC041621-3313`,
`JLC041622-3313`) were read from the selector on 2026-11-29. The 2 / 1 oz and
2 / 2 oz four-layer orders are enabled at 1.6 mm board thickness only (declared
thickness within 3 %); other thicknesses fail the `stackup_copper` preflight
until they are verified and documented.

| Identifier | Ordered outer / inner | Outer copper | Outer prepreg, each | Prepreg εr | Inner copper, each | Core | Core εr |
|---|---|---:|---:|---:|---:|---:|---:|
| JLC04161H-3313 | 1 / 0.5 oz | 0.035 mm | 0.0994 mm | 4.1 | 0.0152 mm | 1.265 mm | 4.6 |
| JLC04161H-7628 | 1 / 0.5 oz | 0.035 mm | 0.2104 mm | 4.4 | 0.0152 mm | 1.065 mm | 4.6 |
| JLC041621-3313 | 2 / 1 oz | 0.070 mm | 0.0920 mm | 4.1 | 0.0300 mm | 1.230 mm | 4.6 |
| JLC041622-3313 | 2 / 2 oz | 0.070 mm | 0.1835 mm | 4.1 | 0.0610 mm | 0.960 mm | 4.6 |

Nominal 1.6 mm ordering thickness is not the sum
of these layer entries. Surface finish is not prescribed. The retained loss
tangent 0.02 is a calculation assumption, not a factory specification.

```python
from kicad_tools.physics import Stackup

stack = Stackup.jlcpcb_named("JLC04161H-3313")
```

```sh
kct impedance stackup --preset jlcpcb-3313 --format json
kct impedance width --preset jlcpcb-7628 --target 50 --layer F.Cu --format json
```

JSON summaries/calculations identify construction and provenance. An explicit
PCB input remains authoritative over a preset argument; parsing a board never
replaces its authored layers or infers a factory order identifier.

## Compatibility

`Stackup.jlcpcb_4layer()` and CLI `jlcpcb-4` / `generic-4` retain their historical
numbers: 0.2104 mm prepreg, εr 4.05, 0.0175 mm inner copper and 1.065 mm core.
The explicit compatibility entry points are `Stackup.jlcpcb_4layer_legacy()` and
`--preset jlcpcb-4-legacy`. This model has no factory ordering identifier; earlier
3313/7075 labels were incorrect. Default router/validator fallback and impedance
activation/dormancy remain unchanged. Migration is opt-in: select a named model,
review widths/spacing against the intended construction, and update the board
explicitly through the normal design review process. No boards are regenerated.

## Manufacturing ordering record

```sh
kct export board.kicad_pcb --mfr jlcpcb --stackup-id JLC04161H-3313
```

The exporter validates the selected construction against the actual PCB's
explicit ordered copper/dielectric layers and nominal thickness before writing
output. Missing explicit data, wrong layer/thickness/permittivity or a different
manufacturer fails even if normal preflight is skipped. It does not synthesize
or replace board geometry. Comparison uses 1e-6 absolute numerical tolerance.

Successful selected exports include `stackup-ordering.json` in the manifest,
with the source PCB SHA-256, actual layers, matching factory identifier and dated
source provenance. It is checked again after generation. Soldermask, surface
finish, loss tangent and manufacturing tolerances require separate review; this
record proves the modeled construction match, not factory acceptance or hardware
qualification. Exports without an explicit selection make no new factory claim.
