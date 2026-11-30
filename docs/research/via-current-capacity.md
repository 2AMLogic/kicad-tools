# Via current capacity model (Issue #8745)

Screening model behind `kicad_tools.physics.ampacity.via_barrel_current_capacity`
and the layer-change check in `path_ampacity`. It is a **screening rule, not a
thermal simulation**: its failure mode of concern is a false pass, so every
assumption below is chosen on the conservative side or stated.

## Formula

The barrel is a hollow copper cylinder. Its conducting cross-section is the
plating annulus, `A = pi * t * (drill + t)` (t = plating thickness, annulus of
inner diameter `drill` and outer diameter `drill + 2t`, area taken at the
mean diameter). That area is fed to the IPC-2221 current/area relation used
by `width_for_current`:

    I = k * dT^0.44 * A_mil2^0.725

**Source and caveat.** IPC-2221 (Fig. 6-4 / Eq. 6-1 family) is specified for
*planar traces*, with `k = 0.048` external and `0.024` internal. Applying it
to a barrel annulus is a common calculator convention; IPC-2221 does not
specify it for vias. IPC-2152 treats vias and thermal paths separately and
generally gives more capacity than IPC-2221 for conductors with good heat
spreading, but it has no closed-form via equation either. Treat results at
moderate currents (2-6 A) as approximate; the 15 A vs one 0.3 mm via case is
flagged by roughly an 8x margin and is insensitive to every choice here.

## Choices

| Choice | Value | Why |
|---|---|---|
| Plating thickness | 20 um | IPC-6012 Class 2 **average** barrel plating (most fabs' default). Class 3 is 25 um average; Class 2 thin-area minimum is 18 um. Barrel plating is unrelated to foil weight (1 oz = 35 um). |
| `k` | 0.048 (external) | A barrel is in contact with the outer layer pads and the board's thermal mass, and the internal constant halves capacity (0.3 mm drill: 1.60 A -> 0.80 A), which would flag vias that fabs routinely use. External is the less pessimistic of the two; the plating-thickness choice carries the conservatism. |
| Temperature rise | 10 C | Matches `width_for_current`'s default so a via and the trace it feeds are judged to the same rise. |

## Resulting capacities (10 C rise, k = 0.048)

| Drill | 20 um | 18 um (thin-area min) |
|---|---|---|
| 0.2 mm | 1.22 A | - |
| 0.3 mm | 1.60 A | 1.48 A |
| 0.6 mm | 2.58 A | - |

Hand check, 0.3 mm drill: `A = pi * 0.020 * 0.320 = 0.02011 mm^2 = 31.2 mil^2`;
`I = 0.048 * 10^0.44 * 31.2^0.725 = 1.60 A`.

## Series vs. parallel

Only vias *proved parallel* share a layer change and have their capacities
summed: the members of a `_ViaArray` established by `resolve_current_path`.
Every other layer-change via is its own change, in path order, because each
carries the full path current. Distance is not a proxy for topology.

## Current sharing along a straight row (Issue #10958)

The sum above presumes the parallel barrels share the current equally. The
copper **between** them does not: the rails on both joined layers have
resistance of their own, so the barrel nearest the entry or the exit
carries more than its share and a row can meet the aggregate rating while
one barrel exceeds its own. When the barrels of a change are collinear and
each joined layer has exactly one place where the path's current enters or
leaves its rail, `path_ampacity` solves the row as a 1-D resistive ladder
(`kicad_tools.physics.ampacity.via_row_current_sharing`) and judges every
barrel against its own `via_barrel_current_capacity`.

| Element | Resistance |
|---|---|
| Barrel | `rho * L / (pi * t * (drill + t))` over the plated length `L` (the stackup span between the joined layers, normally the board thickness) at the same 20 um plating as the capacity screen |
| Rail span | `rho * length / (width * foil_thickness)` from the path's own copper on the row axis, at the layer class's `DesignRules` copper weight; the narrowest covering width where pieces overlap |
| Bonded wire | A fully wired buttress leg (`WiredLeg`, Issue #9648) is soldered to its rail between its two anchors, so over that stretch its bare copper cross-section is added to the rail's; outside it the rail is bare copper (Issue #9654) |
| Ports | The current enters one rail and leaves the other where the path's copper meets the rail: a feeder landing on the axis, or a pad the rail runs into |

`rho = 1.72e-5 ohm·mm` (`COPPER_RESISTIVITY_OHM_MM`, the inverse of
`COPPER_CONDUCTIVITY`). The nodal solve is a small dense Gaussian
elimination; a rail with no copper between two stations is an open circuit.

The projected rise of a barrel carrying `I` is the inverse of the capacity
screen, `dT = (I / (k * A^0.725))^(1/0.44)` (`via_barrel_temperature_rise`);
the "hottest" barrel is the one with the highest rise, which with unequal
drills is not necessarily the one with the most current.

**Comparative check** (model results, not measurements): 13.47 A RMS through
three 1.7 mm holes at 2.7 mm pitch between an 8 mm collector and a 2.4 mm
back trace carrying a 16 AWG wire, fed at one end, 2 oz copper, 1.6 mm board.

| Case | Hottest barrel | Projected rise |
|---|---|---|
| 25 um plating | 7.27 A | +13.5 C |
| 1.62 mm finished hole, 20 um plating | 6.79 A | +18.1 C |
| same, 12 mm collector | 6.36 A | +15.6 C |

The aggregate rating passes all three (16.2 A to 19.2 A against 13.47 A),
so only the per-barrel estimate flags them. Here both ports sit at one end
of the row and a wider collector evens the sharing out, so the hottest
barrel cools. The ports decide which rail helps. Take the 1.62 mm finished
hole, 20 um plating case and put its ports at opposite ends of the row, the
current entering the collector at the first barrel and leaving through a
*bare* 2.4 mm back trace (no wire) at the last, so that the exit-side
barrel is the one at the back-trace port. Widening the collector from 8 mm
to 12 mm then raises that exit-side barrel from 7.27 A to 7.63 A instead,
because more current then reaches the far end. Swapping entry and exit
mirrors the currents (the ladder is reciprocal), so the path's direction
does not matter -- only where its copper meets the row.

**Out of the model.** The estimate is made only for a straight row with one
entry and one exit station. Non-collinear barrels (a hand-placed tie
cluster), a fanout off one pad, a rail through a pad or another via, or
both rails running on to a second pad each get an explicit
`sharing not estimated` note and the aggregate verdict alone. A wire over a
rail whose anchored stretch is not documented is never placed by guess: the
finding says the estimate is not supported by the inputs. Heat is not
coupled between barrels and AC effects are ignored. An operating case
(Issue #10361) judges the barrels at the paths' combined current the same
way; a row the ladder cannot place is skipped there, since the independent
pass has already noted it.
