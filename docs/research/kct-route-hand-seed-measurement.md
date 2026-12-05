# Does a hand seed make `kct route` fast and convergent? Measured on board 04: no — each seed was slower and less complete than no seed

Issue #11594 asked to make an agent-provided seed the default starting point
for routing, and to measure first: compare zero-seed `kct route` with
`kct route` after a hand seed of power and critical nets on the
`04-stm32-devboard` placement, and let the result decide. This note is that
measurement.

**Verdict: on the committed board 04, with the default C++ router backend, a
hand seed does not make `kct route` faster or more convergent.** The zero-seed
route finished in 25.9–28.3 s (three runs) with every net connected on 2
layers. Two different hand seeds each made the run slower (33.3–36.3 s and
136.0 s) and left a signal net unrouted. So `kct route` stays the first step
of the agent guide's Route step, there is no "seed first" note, and the change
that shipped (PR for #11594) only makes the items-file format findable.

**What the measurement also found: the slow passes the issue reports were not
reproduced with the C++ backend, and were reproduced without it.** Forced onto
the pure-Python backend (`--backend python`), the same zero-seed command had
not finished after 900 s, with 4 of 9 signal nets routed in each of its first
three attempts (2 layers, 4 layers, 4 layers with via-in-pad fallback).

## Why it was measured

The first pcba-bench matrix (kicad-tools 0.30.0, 60-minute cap) scored every
agent lower with the toolkit than without it. In one toolkit run about 21 of
60 minutes went to `kct route` on `04-stm32-devboard`: single passes of 486 s,
315 s, 263 s and 206 s that still left 16 of 63 nets incomplete. The issue
proposed that agents lay power, critical and short local nets themselves
(items file, `kct probe`, `kct apply --checked`) and let `kct route` complete
the rest, and made that proposal conditional on the measurement.

## Setup

Measured 2026-12-04 on `main` at `a5bf8e859` (v0.31.0).

- **Toolchain.** C++ router backend built (`kct build-native --check`:
  available, 1.0.0); kicad-cli 10.0.8; Linux; a shared 16-logical-CPU host
  with a load average of 5–6 from other work during the runs. Arms ran one
  at a time, never concurrently with each other.
- **Board.** `boards/04-stm32-devboard/output/stm32_devboard.kicad_pcb` as
  committed: no segments, no vias, 17 footprints, 86 pads, 60 mm × 40 mm. The
  file declares 43 nets, 12 of them with two or more pads (+5V, +3.3V, GND and
  nine signals); the other 31 are single-pad `unconnected-(U2-…)` nets. The
  project is a 2-layer design.
- **Command, identical in every arm.** `uv run kct route
  stm32_devboard.kicad_pcb --format json` with no other flags: the `negotiated`
  strategy, `--auto-layers`, `--backend auto`. Wall time wraps the whole
  command, interpreter start-up included.
- **Seeded arms.** The board was copied into an empty scratch directory with
  its `.kicad_pro`, `.kicad_sch`, `net_class_map.json`,
  `manufacturing-requirements.json` and the board's `project.kct`; the seed was
  checked with `kct probe` (clean, 1.8 s) and written with `kct apply
  --checked` (2.1 s), then the same route command ran there. With copper on
  the board `--preserve-existing` turns on by itself, so the seed is fixed and
  only open connections are routed.
- **Completion** is the command's exit code, its headline and the per-net
  lines in its log; the JSON summary's `nets_routed` counts the 31 single-pad
  nets as connected, so it is not quoted.

## The two seeds

Both were written the way the issue describes an agent working: pad positions
read from `kct net-status`, straight and L-shaped tracks at 0.2–0.4 mm,
through vias at 0.6/0.3 mm, then probe, fix, apply. The first draft failed its
probe once (the two crystal tracks crossed on B.Cu; the probe reported the
short and nothing was written); the second was clean.

| Seed | Items | What it lays |
|---|---|---|
| **B, full** | 36 (34 segments, 2 vias) | +5V from the LDO to its input cap; a +3.3V trunk from the LDO through two caps and along the bottom edge to the decoupling row and U2 pin 24, with a branch to two more caps and U2 pins 48 and 1; both crystal nets from the crystal to its load caps and from U2 pins 5 and 6 (escape left, via, B.Cu to the crystal's through-hole pads); the LED resistor-to-LED link |
| **C, power and local** | 30 (30 segments) | B without the six MCU-side crystal items: the crystal nets join the crystal to its load caps only |

After seed B, 8 nets were incomplete with 27 open connections (from 12 nets and
43); after seed C, 10 nets were incomplete. The exact items are in the
appendix.

## Results

| Arm | Runs | Exit code | Wall time (s) | Result |
|---|---|---|---|---|
| A, no seed | 3 | 0, 0, 0 | 28.3, 26.8, 25.9 | `SUCCESS`: 9/9 signal nets on 2 layers, all nets verified connected in the written output; the pour completion closed 18 open links on +3.3V and GND |
| B, full seed | 2 | 2, 2 | 36.3, 33.3 | `PARTIAL`: 5/6 signal nets on 2 layers (83 %); `/NRST` unrouted, "Path blocked by component or trace" |
| C, power and local seed | 1 | 6 | 136.0 | 7/8 signal nets on 2 layers, then 8/8 on 4 layers, but `ROUTING FAILED`: `/BOOT0` open in the written output (R2 pad 1) and 46 DRC errors. Exit 6 is the post-save connectivity failure of Issue #6371 |

The seeded runs list four (B) or two (C) nets as "already fully connected --
left untouched", so the seed was preserved as designed; what it saved the
router was 3 (B) and 1 (C) of the 9 signal nets, and neither saving paid for
what the seed took away.

## Why each seed cost more than it saved

**B blocked `/NRST`.** U2 pins 5 and 6 (the crystal inputs) sit directly
above pin 7 (`/NRST`) on the left side of the LQFP-48. The seed's two escape
stubs and their vias stand exactly where pin 7 leaves the package, and the
router gave the net up in its first pass ("Initial pass: 5/6 nets … 1 net(s)
unrouted"). The rescue pass then found no corridor at all: "/NRST has NO
relief path (round 1; needs a 0.500 mm corridor …)".

The router's own DRC also flagged the kept stubs: "/OSC_IN trace vs
unconnected-(U2-PC15-Pad4) pad U2.4 … gap 0.151 < required 0.200 mm (rule(s):
Reviewed clearance - Clock)" and the same for `/OSC_OUT` against the `/NRST`
pad at 0.130 mm. `kct probe` had passed the same copper (see "Not
measured").

**C blocked `/BOOT0`.** Without the crystal escapes the first pass still
stalled at 7/8, this time on `/BOOT0` (U2 pin 44, on the top side, to R2 pad
1). Its detailed route was rejected six times by the post-route clearance
check (segment to segment at (153.58, 91.90) and (151.43, 93.48), both beside
the seeded stub below U2 pin 24); a rip-up pass did not converge after 31.7 s
and a relief rescue rolled back. The layer escalation then tried 4 layers,
where all 8 signal nets routed, and the saved board still failed the
post-save connectivity check with `/BOOT0` open.

## What this does and does not show

**It shows** that on this board, with the default backend, there is no routing
time for a seed to win back: 25.9–28.3 s from zero, fully connected. A seed is
not free copper. It occupies the escape channels and corridors the router
would otherwise choose, it is fixed once written, and every rescue pass then
works around it.

**It does not reproduce the benchmark's passes.** With the C++ backend the
board routes in under half a minute, not 206–486 s, and it converges. Four
differences are candidates and none is established here: kicad-tools 0.30.0
against 0.31.0; the benchmark host; whether the C++ router extension was
usable in the benchmark environment, since with the default `--backend auto` a
missing extension triggers a first-use build and the route only runs on Python
when that build is off (`--no-auto-build-native`) or fails; and the board
itself, since the issue's "16 of 63 nets" does not match the 43 nets (12 with
two or more pads) this board declares. The Python-backend run speaks to the
third: with `--backend python` the same command was still running at 900 s
with 4 of 9 signal nets per attempt, the shape the issue reports. It is one
run, on a loaded shared host with a test suite competing for part of it,
stopped at a 900 s cap of my own, so it is a lower bound on the time, not a
measurement of how long the run would take.

**It does not show that an expert seed cannot help.** One board, two seeds,
one author. A dense board, a differential pair or a switching loop laid by
someone who knows the design may well beat the router. The measurement only
rules out "seed first" as unconditional default advice on the evidence of the
board the issue named.

**Not measured.** Whether `kct probe` should resolve the project's net-class
clearances. The probe passed copper that the route then reported as violating
the 0.2 mm Clock and Debug clearances, counting the pairs as unknown rather
than as defects (Issue #9578). The route applies net classes it names in its log
(`router net class 'Digital' (0.15 mm)`, "Net classes written to project …
(Clock, Debug, Digital, Power)"); why the probe's rule set did not hold the
stubs to the same 0.2 mm is a separate question, left as an observation on the
PR.

## Consequence

- The agent guide's Route step keeps `kct route <pcb>` first. Items files stay
  what they were: the way to write copper an agent computes itself (fingers,
  fan-outs, buses), which the router then keeps fixed.
- No "you are routing from zero" note is printed. On this board the note would
  point agents at the slower path.
- `kct probe --help` and `kct apply --help` now print the items-file format
  with a worked example, `kct route --help` points at it, and the guide names
  it. Before this the `items` argument of both commands said "see kct probe
  --help" while that help never showed the format.
- An agent whose `kct route` takes minutes owes itself `kct build-native
  --check` before a seed. The guide's first pitfall already says so.

## Appendix: the seed items

Sheet-absolute millimetres, as the items file takes them. `seg(net, start,
end, width, layer)` is a segment and `via(net, at)` a through via at 0.6 mm
with a 0.3 mm drill. Seed C is seed B without the block marked MCU.

```python
seg("+5V", (123.35, 79.8), (121.5, 79.8), 0.4)
seg("+5V", (121.5, 79.8), (121.5, 85.5), 0.4)

seg("+3.3V", (123.35, 74.9), (131.3, 74.9), 0.3)
seg("+3.3V", (131.3, 74.9), (131.3, 76.3), 0.3)
seg("+3.3V", (131.3, 76.3), (132.5, 77.5), 0.3)
seg("+3.3V", (132.5, 77.5), (132.5, 83.5), 0.3)
seg("+3.3V", (132.5, 83.5), (132.5, 97.6), 0.4)
seg("+3.3V", (132.5, 97.6), (143.5, 97.6), 0.4)
seg("+3.3V", (143.5, 97.6), (143.5, 99.5), 0.4)
seg("+3.3V", (143.5, 99.5), (143.5, 98.3), 0.3)
seg("+3.3V", (143.5, 98.3), (153.5, 98.3), 0.3)
seg("+3.3V", (148.5, 98.3), (148.5, 99.5), 0.3)
seg("+3.3V", (153.5, 98.3), (153.5, 99.5), 0.3)
seg("+3.3V", (152.25, 98.3), (152.25, 93.662), 0.3)
seg("+3.3V", (142.2, 97.6), (142.2, 87.0), 0.3)
seg("+3.3V", (142.2, 87.0), (142.5, 86.6), 0.3)
seg("+3.3V", (142.5, 86.6), (143.3, 86.6), 0.25)
seg("+3.3V", (143.3, 86.6), (143.8, 84.6), 0.25)
seg("+3.3V", (143.8, 84.6), (143.8, 84.2), 0.25)
seg("+3.3V", (143.8, 84.2), (146.75, 84.2), 0.25)
seg("+3.3V", (146.75, 84.2), (146.75, 85.338), 0.25)
seg("+3.3V", (146.75, 85.338), (146.75, 86.75), 0.25)
seg("+3.3V", (146.75, 86.75), (145.338, 86.75), 0.25)

seg("/OSC_IN", (139.06, 77.5), (139.06, 81.0), 0.2)
seg("/OSC_IN", (139.06, 81.0), (136.5, 81.0), 0.2)
seg("/OSC_IN", (136.5, 81.0), (136.5, 83.5), 0.2)
seg("/OSC_OUT", (143.94, 77.5), (143.94, 80.0), 0.2)
seg("/OSC_OUT", (143.94, 80.0), (142.5, 80.0), 0.2)
seg("/OSC_OUT", (142.5, 80.0), (142.5, 82.6), 0.2)

# MCU side, seed B only
seg("/OSC_IN", (145.338, 88.75), (142.9, 88.4), 0.2)
via("/OSC_IN", (142.9, 88.4))
seg("/OSC_IN", (142.9, 88.4), (139.06, 77.5), 0.2, "B.Cu")
seg("/OSC_OUT", (145.338, 89.25), (143.9, 89.5), 0.2)
via("/OSC_OUT", (143.9, 89.5))
seg("/OSC_OUT", (143.9, 89.5), (143.94, 77.5), 0.2, "B.Cu")

seg("/LED_K", (166.5, 75.5), (164.45, 79.5), 0.25)
```
