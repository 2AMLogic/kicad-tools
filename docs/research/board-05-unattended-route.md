# Board 05 routed from scratch, unattended (Issue #7834)

Measured 2026-10-22 on `origin/main` @ `2de924703` (after #7835 turned
`--reserve-pour-only-passives` on by default and #7838 chained the
`--complete` lattice pass into `kct route`). Part of epic #4410.

## Why this note exists

Board 05's shipping recipe (`design.py` -> `redesign/build.py`) replays
reviewed copper from `redesign/routing.json`. The `board-05-routing-regression`
job in `ci.yml` runs that recipe, so its "0 blocking" says nothing about the
router. `scripts/ci/board_05_unattended.py` is the from-scratch proof. It
writes the unrouted board with `redesign/hardware.generate` (the step before
`build.py` applies `routing.json`), routes it with `kct route`, and gates the
result. `.github/workflows/nightly-board-05-unattended.yml` runs it daily and
on dispatch, one matrix job per seed (42, 7, 1337).

Route flags (the #6508 protocol from the #7831 evidence; `--reserve-pour-only-passives`
is the default now, so it is not passed):

```
kct route <unrouted> -o <routed> --timeout 4500 --no-cache \
  --no-auto-layers --deterministic-budget --per-net-iterations 1000000 \
  --no-placement-delta-feedback --deterministic-rescue \
  --no-fallback-bidirectional --seed <S>
```

Gates, all required and none allowlisted: route exit 0 and a final (not
deadline) artifact; the stranded-pour oracle answered (#7836); every net
complete; kicad-cli `pcb drc --refill-zones --all-track-errors` 0
error-severity violations and 0 unconnected items; kicad-cli `sch erc` 0
violations; `kct check --mfr jlcpcb` 0 errors; copper and label LVS clean.

## Results

Host: macOS arm64, C++ backend built. kicad-cli was the pinned 10.0.6 image
(`KCT_KICAD_DOCKER=1`), with the board's `fp-lib-table` and `board05_revB.pretty`
beside the routed board. The seeds ran one after another.

| Seed | Nets | kicad-cli DRC err | Unconnected | ERC | kct check err | LVS (copper / label) | Vias | Wall s | Load avg (start) | Verdict |
|---|---|---|---|---|---|---|---|---|---|---|
| 42 | 37/37 | 0 | 0 | 0 | 0 | clean / clean | 124 | 242.2 | 2.56 | PASS |
| 7 | 37/37 | 0 | 0 | 0 | 0 | clean / clean | 124 | 244.1 | 4.28 | PASS |
| 1337 | 37/37 | 0 | 0 | 0 | 0 | clean / clean | 124 | 242.1 | 6.00 | PASS |

**The outcome does not depend on the seed.** All three routed boards are
byte-identical (sha1 `b80c221d49d6d5d9274e603db66c731ef786a0ef`). They are also
identical to the #7838 Judge's harness run at seed 42, whose input went through
`expand_route_experiment.py`'s re-serialisation. The main pass reaches 32/33
signal nets and leaves VCP open; the chained `--complete` pass closes it.

Linux (the pinned `kicad/kicad` image, amd64): see "CI / Linux" below.

### Re-measured 2026-11-20 (Issue #9424)

Same flags and host, pinned kicad-cli 10.0.6 (`KCT_KICAD_DOCKER=1`), the
gate's #8532 fiducial + board-ID prep, three seeds run in parallel (load
average 10-20). No `[deterministic-budget] per-net wall clock bound` or
`stage deadline fired` line appeared in any route log. All three seeds were
byte-identical again in both columns, so the figures below hold for each of
42, 7 and 1337.

| | `origin/main` @ `e56ea23dd` | + #9424 via union depth |
|---|---|---|
| `kct route` exit / nets | 0 / 37 of 37 | 0 / 37 of 37 |
| copper / label LVS | clean / clean | clean / clean |
| kicad-cli DRC err / warn / unconnected, ERC | 0 / 0 / 0, 0 | 0 / 0 / 0, 0 |
| `kct check` errors (`--skip mask_to_copper`) | 8 `physical_copper_gap` | 1 `physical_copper_gap` |
| `kct check` warnings | 74 (48 `pour_slot`, 13 `silk_hole_overlap`, 13 `redundant_copper_*`) | 85 (62 `pour_slot`, 9 `silk_hole_overlap`, 14 `redundant_copper_*`) |
| `mask_to_copper` err / warn / info (pass on) | 33 / 18 / 224 | 22 / 19 / 218 |
| `kct check` wall time, pass off / on | 5.2 s / 24.4 s | 5.2 s / 24.0 s |
| vias / route wall time | 117 / 315 s | 115 / 283 s |

The route itself is green: VCP, the net #9517 and #9734 left open, connects. Five of
the eight errors were vias the C++ A* seated beside their own SMD pad as a
"union": three overlapped only the bounding box's square corner of a
`roundrect` pad (air beside the rounded copper), and one overlapped a flat face
by 5 um, too shallow for the checker's shoulder exemption. #9424 requires the
union to reach `same_net_pad_union_depth_mm` into the box's inscribed stadium
(0.0218 mm for the 0.6 mm via at the 0.15 mm edge). The one remaining error is
a different class: a trace that leaves its own via in a 0.46 mm stub and then
turns 90 degrees back past the via (RESET, B.Cu). The warning count rose
because the moved vias re-shaped neighbouring routes (`pour_slot` 48 -> 62). The gate's
0-error / 0-warning bar is still not met, and `--skip mask_to_copper` stays.

#### Re-measured after the rect-corner fix (Doctor, PR #9845)

The first #9424 rule measured every pad's union against the stadium inscribed
in its box. That also refused real overlap with a `rect` pad's square corner,
and on board 06 it re-routed USB3_TX1- around U2.C2 and broke the +3V3 pour
(the CI post-legalize gate failed). The union now uses the pad's true corner
radius when the shape is known. Same flags, pinned kicad-cli 10.0.6, seeds run
one at a time (an earlier parallel attempt had kicad-cli SIGKILLed, exit 137,
and is discarded). The routed boards of seeds 42, 7 and 1337 are
byte-identical:

| | + #9424, stadium only | + #9424, true corner radius |
|---|---|---|
| `kct route` exit / nets | 0 / 37 of 37 | 0 / 37 of 37 |
| copper / label LVS | clean / clean | clean / clean |
| kicad-cli DRC err / warn / unconnected, ERC | 0 / 0 / 0, 0 | 0 / 0 / 0, 0 |
| `kct check` errors (`--skip mask_to_copper`) | 1 `physical_copper_gap` (RESET, B.Cu) | 1 `physical_copper_gap` (nTRIP, F.Cu) |
| `kct check` warnings | 85 | 80 (61 `pour_slot`, 9 `_covered`, 4 `_detour`, 4 `_staircase`, 2 `silk_hole_overlap`) |
| vias / route wall time | 115 / 283 s | 115 / 213-228 s |

The remaining error moved. It is now a same-net trace-to-trace slit: two
parallel nTRIP traces 0.15 mm wide with a 0.021 mm gap at (146.05, 101.71),
graded on the 0.1016 mm trace edge. It is not a via seat. The #9844 RESET
stub-turnback does not occur on this route. `mask_to_copper` was not
re-measured.

### Re-measured 2026-11-22 (Issue #9424: errors 0, mask face re-measured)

`origin/main` @ `dc59d8c78` (the morning's merges include the #9846 stitcher
stub band fix #9857 and the #9799 silk legalisation #9865), pinned kicad-cli
10.0.6 via `KCT_KICAD_DOCKER=1`, AWS x86_64 host (load average 12-40 during
the runs), C++ backend built. All three seeds ran through the gate script one
at a time.

The boards of seeds 42, 7 and 1337 are byte-identical again
(sha1 `64411406e1732fd285f38034c9cdc0fb8c183d36`), so the cross-seed property
survived the #9875/#9854/#9857 routing changes. No
`[deterministic-budget] per-net wall clock bound` or `stage deadline fired`
line appeared in any route log; `hit_timeout` and `rescue_wall_clock` are
false everywhere.

| | seed 42 | seed 7 | seed 1337 |
|---|---|---|---|
| `kct route` exit / nets | 0 / 37 of 37 | 0 / 37 of 37 | 0 / 37 of 37 |
| kicad-cli DRC err / warn / unconnected, ERC | 0 / 0 / 0, 0 | 0 / 0 / 0, 0 | 0 / 0 / 0, 0 |
| copper / label LVS | clean / clean | clean / clean | clean / clean |
| `kct check --skip mask_to_copper` | **0 err** / 77 warn | 0 err / 77 warn | 0 err / 77 warn |
| route wall s / vias | 630.3 / 124 | 577.0 / 124 | 401.0 / 124 |

**Non-mask errors reached 0.** Two changes moved since the 2026-11-22
curation pass measured 1 error:

* The curated `nTRIP` F.Cu trace-to-trace slit no longer occurs on this
  route (the #9875 via-turnback retry reshaped it).
* At `8564ae74c` (pre-#9857) the board carried 3 same-net
  `physical_copper_gap` errors instead: the oracle-completion stitch cascade
  seated U2's GND pin 14 with a 0.2 mm two-leg stub down the 0.375 mm
  corridor between the EP (0.06 mm slit) and pin 14 (0.115 mm slit) -- no
  0.2 mm trace crosses that corridor legally. The #9846 leg-band refusal
  (`stitch_cmd.py`, PR #9857) seats the weld legally; the errors are gone.

The 77 warnings: 51 `pour_slot` (the structural congestion population,
unchanged), 15 `redundant_copper_*`, 9 `silk_hole_overlap` (was 14 at
`8564ae74c`, before the 2026-11-22 merges that include the #9799 silk
legalisation), 1 `sharp_trace_corner` (the unrepairable acute fold-back),
1 `plane_split`. The 0-warning bar still fails; the pour-slot question went
to the operator with the mask question below.

**`mask_to_copper` re-measured on the pinned toolchain** (pass enabled on the
graded board, outside the gate): **25 errors / 20 warnings / 221 info** --
the same population class as the PR #9845-era 22/19/218 face. 14 of the 25
errors are the U2 EP mask opening (`aaf9bcde`, the 3.1 x 5.18 `F.Mask` pad)
exposing GND copper (thermal vias and stitch copper beside it) in the
#9420 `within_own_footprint` shape whose owner does not resolve to a
footprint ref; the rest are `same-net pass-through` (#8914), via-ring and
`different-net` openings. The classes the issue scopes out (#9260/#9261 rule
changes, #8839 threshold tables) own this population; repair to ~0 is not
achievable inside this issue. Per the Decision flag the policy question was
filed as an operator decision on #9424 (allowances vs keep-skip), and
`--skip mask_to_copper` stays at `scripts/ci/board_05_unattended.py` until
that ruling lands.

**Grading trap (measured, now guarded).** Grading the mask pass on a host
whose kicad-cli is not 10.0.5/10.0.6 (this host has 10.0.8) silently
degrades: zero findings plus one info `mask_to_copper_incomplete` marker
(#8914), which the error/warning counters read as a clean board -- a
standalone `kct check` on this host scored the byte-identical board 0/77
where the pinned toolchain scores 25/97. The gate now fails a report
carrying that marker ("not checked" is not "clean"), so a future skip-drop
cannot turn an unqualified toolchain into a false green. The mask pass costs
+29.3 s on the pinned toolchain (37.6 s vs 8.3 s for the skipped run), the
AC4 number to accept or reduce when the skip drops.

### Negative run

The gate was checked against a known-bad board. The seed-42 board had all 20
SPEED segments and vias deleted, and `--grade-only` was run on it. The script
exited 1 with `nets 36/37 complete; kicad-cli unconnected items: 2; kct check
--mfr jlcpcb errors: 1 (connectivity); copper LVS dirty`. Run against the
host's Homebrew kicad-cli 10.0.7 without the Docker toolchain, it exits 2
(`REFUSED (KiCad environment, Issue #6962)`) and grades nothing.

## Which outcomes depend on load

`--deterministic-budget` and `--deterministic-rescue` make the A* loop and the
relief-rescue sub-searches iteration-bounded. Two wall clocks are still live in
this route, and the route log reports both:

* **Post-negotiation sweep**: `60.0s whole-sweep / 10.0s per-net wall clock`
  (`sweep_wall_clock: true`, #4159 / #6329).
* **Chained `--complete` lattice pass**: `per-link budget 60s` (netset deadline
  = 60 s x link count). It closes VCP, the one net the main pass leaves open.

Neither bound was reached at a load average of 2.6-6.0 on this host, so the
boards came out byte-identical. A much slower runner could hit either one. If
it hit the completion budget, VCP would stay open and the gate would fail. It
would fail loudly as `nets 36/37`, with kicad-cli unconnected > 0, never as a
pass. So a red nightly with VCP open and no router change is a load signal
first. Read the uploaded `route.log` before assuming a regression.

## Gated: warnings

The nightly gates warnings too (#8073, finishing #7848 AC 2), matching the
no-warning gate in the shipping `build.py` (#7298): `kct check` warnings and
kicad-cli DRC warnings must both be 0, and a count that did not run fails like
the error counters.

This was not always so. The unrouted board from `hardware.generate` used to
carry 136 `silkscreen_line_width` and 1 `silk_overlap` (`kct check`) plus 4
`silk_over_copper` and 1 `silk_overlap` (kicad-cli), because the DFM silk
corrections (0.15 mm strokes, the R4/R11/RV1 `REFERENCE_OFFSETS`) lived only in
`redesign/routing.py:apply_routing`. #7848 moved them into
`hardware.generate`, and the nightly of 2026-10-28 (run 40705286766) reported
0 warnings in both engines on seeds 42, 7 and 1337.

## CI / Linux

Host and CI diverge on board 05 (#3822), so seed 42 was also run on Linux.
The job's steps were replayed inside the pinned `kicad/kicad@sha256:186935...`
image (amd64, emulated on the arm64 host, `--memory 7g`): `uv sync --frozen`,
`kct build-native` (`router_cpp.cpython-312-x86_64-linux-gnu.so`), then
`board_05_unattended.py --seeds 42`, with kicad-cli native to the image.

| Seed | Nets | kicad-cli DRC err | Unconnected | ERC | kct check err | LVS | Vias | Wall s | Verdict |
|---|---|---|---|---|---|---|---|---|---|
| 42 | 37/37 | 0 | 0 | 0 | 0 | clean / clean | 124 | 431.1 | PASS |

The Linux board passes every gate, with the same main-pass 32/33 and the same
chained completion of VCP. It is not byte-identical to the macOS board (sha1
`50fa6559...` vs `b80c221d...`), which is the #3822 host-vs-Linux divergence,
but every graded number matches. Emulation made this run about 1.8x slower than
the host, and it still did not reach either live wall clock.

This was a local container, not a GitHub-hosted runner. A new workflow cannot
be dispatched until it is on the default branch, so the first hosted-runner
numbers come from the first `workflow_dispatch` (or the 07:30 UTC schedule)
after merge. Add them here when they exist.

## Board 05 copper gaps on Linux and macOS, 2026-11-22

The original RESET via-to-trace gap cleared on both hosts. The complete
board had zero fabrication errors on Linux x86_64 and three on macOS arm64.
Both used router build 78 at `7416c1c24`, which includes #9873's stored-via
check and #9875's within-route guard. The macOS replay used `9c26521df`,
whose only change from that revision was this research note.
Both ran the #6508 protocol sequentially for seeds 42, 7 and 1337 with
`KCT_KICAD_DOCKER=1` and pinned kicad-cli 10.0.6. [Linux run](https://github.com/2AMLogic/kicad-tools/blob/9c26521dff072cad992adb2cf9a40d0233402fcd/docs/research/board-05-unattended-route.md#re-measured-2026-11-22-zero-copper-gap-errors-9844-acceptance) · [macOS run and measured geometry](https://github.com/2AMLogic/kicad-tools/issues/9424#issuecomment-7074550273)

| Host | Seed | Vias | Physical gap errors | All kct warnings | Route time (s) |
|---|---:|---:|---:|---:|---:|
| Linux x86_64 | 42 | 124 | 0 | 77 | 369.6 |
| Linux x86_64 | 7 | 124 | 0 | 77 | 375.6 |
| Linux x86_64 | 1337 | 124 | 0 | 77 | 351.1 |
| macOS arm64 | 42 | 118 | 3 | 73 | 231.6 |
| macOS arm64 | 7 | 118 | 3 | 73 | 313.1 |
| macOS arm64 | 1337 | 118 | 3 | 73 | 299.1 |

All six routes exited 0 with 37/37 nets and 142/142 connections. Pinned KiCad
reported zero DRC errors, unconnected items or ERC findings. Copper and label
LVS passed. The three seeds produced byte-identical boards on each host.
The Linux board's SHA-1 starts with `64411406e173`. The macOS board's SHA-1
is `0f1f7745e4b2c3dd4aab42309e762daec526a960`. The logs recorded no
stage or per-net wall-clock cutoff. Linux load fell from 40.5 to 17.8 during
seed 42. The cause of the cross-host geometry difference remains open.

On macOS the SPEED trace passes C14.1 on F.Cu at 0.046747 mm against the
0.150000 mm pad clearance. Two IREF trace-to-trace gaps on F.Cu measure
0.019203 mm against 0.101600 mm. #9424 tracks these three findings. #9844's
board-wide zero-gap criterion remains open. [Gap identities and closest points](https://github.com/2AMLogic/kicad-tools/issues/9424#issuecomment-7074550273) · [Board-wide acceptance criteria](https://github.com/2AMLogic/kicad-tools/issues/9844)

The unattended harness exited 1 on both hosts. Linux tripped the #8073
no-warning gate with 51 `pour_slot`, 9 `silk_hole_overlap`, 8
`redundant_copper_covered`, 4 `redundant_copper_detour`, 2
`redundant_copper_staircase`, 1 `redundant_copper_fragments`, 1 `plane_split`
and 1 `sharp_trace_corner` warning. Its two zone-fill clearance findings were
informational under #8938. On macOS the harness recorded the three physical
gap errors and 73 warnings per seed.

## Re-measured 2026-11-23 on `be9eb6a12`: the gap errors are back (Issue #9424)

One seed (42) through the gate script on the pinned toolchain
(`KCT_KICAD_DOCKER=1`, pinned kicad-cli 10.0.6; the gate refuses any other
kicad-cli release), Linux x86_64, load average 12 to 14 while it ran. The
revision is `be9eb6a12`, which requires C++ router build 79
(`_REQUIRED_CPP_BUILD_VERSION` in `router/cpp_backend.py`; the 2026-11-22 runs
above used build 78). The extension was built in the worktree; the
`kct build-native --check` output itself was not captured, so build 79 is the
build the revision requires rather than a recorded check line. Seeds 7 and
1337 were **not** run in this pass, so the three-seed criterion is still open.
The seed-42 route log carries no `[deterministic-budget] per-net wall clock
bound` or `stage deadline fired` line.

| | seed 42 |
|---|---|
| `kct route` exit / nets | 0 / 37 of 37 (142 of 142 connections) |
| kicad-cli DRC err / warn / unconnected, ERC | 0 / 0 / 0, 0 |
| copper / label LVS | clean / clean |
| `kct check --skip mask_to_copper` | **5 err** / 65 warn |
| vias / route wall s | 128 / 545.7 |
| board sha1 | `59865268d8fc...` |

The board is not the one the 2026-11-22 Linux runs produced (124 vias, sha1
`64411406e173...`, 0 errors, 77 warnings). The revision window is `7416c1c24`
(router build 78) to `be9eb6a12` (build 79), including the 78 to 79 build bump.
It was not bisected, so no individual merge is identified as the cause. The
route now carries the same family of same-net via/trace slits the macOS
replays found:

| Net | Layer | Gap (mm) | Required (mm) | Items |
|---|---|---:|---:|---|
| DRIVER_SLEEP | B.Cu | 0.0387 | 0.1016 | trace `144.945,104.425 -> 149.625,109.105` beside via `146.83,106.895` |
| RESET | B.Cu | 0.0772 | 0.1016 | trace `170.49,75.305 -> 174.325,79.14` beside via `170.165,75.63` |
| SPEED | F.Cu | 0.0467 | 0.1500 | trace `169.96,126.59 -> 169.96,131` against a pad (`fab_band: pad`) |
| RUN | F.Cu | 0.0858 | 0.1016 | trace `163.99,105.465 -> 164.9,106.375` beside via `164.25,105.205` |
| RESET | F.Cu | 0.0700 | 0.1016 | traces `159.83,94.415 -> 159.83,95.568` and `160.1,90.313 -> 160.1,95.838` |

Against the macOS build-79 replay at `06b494587`
([#9844 comment](https://github.com/2AMLogic/kicad-tools/issues/9844#issuecomment-7086213789),
witnesses SPEED, RUN, VM and RESET), SPEED (0.0467 mm) and RUN (0.0858 mm)
reproduce the same gap widths. RESET (F.Cu) is the same net, layer and region
and the same trace-to-trace class, but a different gap: 0.0700 mm here against
0.02981 mm at (159.943, 94.690) there. DRIVER_SLEEP is not among those
witnesses, and VM did not recur in this run. Against the earlier build-78
macOS replay above (SPEED and two IREF gaps) only SPEED recurs. All five are
`same_net`, so none is a short. The 65 warnings are 49 `pour_slot`, 6
`redundant_copper_covered`, 4 `redundant_copper_detour` and 6
`silk_hole_overlap`. The 0-error, 0-warning bar fails, and
`--skip mask_to_copper` is still in the gate.

This pass changed no router source. The gap errors are the new work. Whether
they follow the revision window above or the host load (12 to 14 here, 17.8 to
40.5 on the 2026-11-22 runs) was not tested: no bisect or repeated low-load run
was done. The 49 structural
`pour_slot` warnings are the larger remainder under the operator ruling of
2026-11-23 (keep the strict bar, stay red until source repair lands).

## Recipe copper cleanup does not clear the gate (2026-11-23, issue #9424)

Seed 42 only, pinned kicad-cli via `KCT_KICAD_DOCKER=1`, Linux x86_64, router
build 79, worktree on `b0222a8d5` (loadavg 6.5 to 8.6 at start and end of the
route).

**Rerun reproduces.** A second seed-42 run of `board_05_unattended.py` gave
the same 5 `physical_copper_gap` errors and 65 warnings as the run above
(route exit 0, 37/37 nets, 128 vias, DRC 0/0/0, ERC 0, LVS clean; route wall
433.5 s against 545.7 s). The error and warning counts did not move between
the two runs, and the board sha1 was not compared.

**Experiment: add the recipe's cleanup to the gate.** `redesign/build.py`
runs `cleanup_copper` (`kct pcb dedupe` plus the DRC-verified `kct pcb prune`,
issue #8278) after the copper is placed; the unattended gate does not. The
hypothesis was that the six `redundant_copper_covered` warnings are a missing
gate step, not a router defect. The same loop was applied to the saved seed-42
board and the board was regraded with `--grade-only`. It was a throwaway
experiment; the gate script is unchanged.

| `kct check --skip mask_to_copper` | Before cleanup | After cleanup |
|---|---:|---:|
| `physical_copper_gap` errors | 5 | 5 |
| `pour_slot` | 49 | 50 |
| `redundant_copper_covered` | 6 | 2 |
| `redundant_copper_detour` | 4 | 6 |
| `redundant_copper_staircase` | 0 | 1 |
| `silk_hole_overlap` | 6 | 6 |
| total warnings | 65 | 65 |

- The cleanup does **not** reach a fixed point: it raised "did not converge in
  10 passes" with 12 segments removed and 12 ends snapped in total. After the
  first passes only net VM is still planned. Each pass adds the stub
  `(21.0, 8.0) -> (21.755, 7.245)` and the next pass removes the segment it
  added as a "redundant branch", so the loop churns on a net it has already
  cleaned. Whether that is a defect in `pcb_prune` or a property of this
  route was not isolated.
- Pruning moved warnings between classes (covered down by 4, detour up by 2,
  staircase up by 1, `pour_slot` up by 1) and left the 5 same-net gaps
  untouched, so it is not a repair path for the gate.

Not done this pass: seeds 7 and 1337, the full-mask `mask_to_copper` run, and
any source repair of the five gaps or the pour-slot warnings. The skip and the
0-error, 0-warning bar stay as they are, per the 2026-11-23 operator ruling.

## VM trace clearance beside a branch via, 2026-11-24 (issue #9424)

On `ca3e73781`, the ordinary trace optimizer replaced five VM legs on F.Cu
with a two-leg shortcut. Its 0.20 mm trace passed within 0.017193 mm of a
0.60 mm via on another branch of VM. The applied fabrication rule requires
0.1016 mm. On `55af96912`, the optimizer keeps the original path in this
case. Moving the same via 0.40 mm farther away still gives the two-leg
shortcut in the normal optimizer regression. [Original route and geometry controls](https://github.com/2AMLogic/kicad-tools/issues/9424#issuecomment-7128595990)

The public unattended recipe ran on macOS 27.2.1 arm64 with C++ router build 79 and
pinned KiCad 10.0.6. Each unskipped check used the saved board's own project,
footprint libraries, fabrication profile and net-class map. An independent
refill used `kicad-cli pcb drc --refill-zones --save-board` on a copy, then
repeated full-mask fabrication checks, native DRC and copper LVS on that copy.

| Seed | Route time (s) | Nightly errors | Nightly warnings | Saved full-mask errors | Saved full-mask warnings |
|---:|---:|---:|---:|---:|---:|
| 42 | 324.9 | 2 | 77 | 15 | 100 |
| 7 | 413.0 | 2 | 77 | 15 | 100 |
| 1337 | 488.7 | 2 | 77 | 15 | 100 |

All three saved PCBs have SHA-256
`6da1a3cb6d1d7dab22717546dd139b88a39ef914e595551b31c2c1e4115f61f2`.
Each route completed 37/37 nets and 143/143 connections with 121 vias. Native
DRC reported zero violations or unconnected items, ERC reported zero violations,
and copper and label LVS passed. Every saved board and refilled copy had 149
matched pads and 398 horizontal, vertical or 45-degree tracks. The route logs
showed the configured 60 s whole-sweep and 10 s per-net wall-clock limits and
contained zero per-net or stage deadline markers. The public gate exited 1 on
the fabrication findings.

| Seed 42 comparison | Full-mask errors | Full-mask warnings | Waived |
|---|---:|---:|---:|
| Original saved board | 16 | 100 | 0 |
| Repaired saved board | 15 | 100 | 0 |
| Original after independent refill | 15 | 104 | 0 |
| Repaired after independent refill | 14 | 104 | 0 |

The independent refills for seeds 7 and 1337 also had 14 errors and 104 warnings.
Comparing each form against its own original removed exactly the VM error and
preserved every warning identity, including repeated findings. On the repaired
saved board the remaining errors were two physical copper gaps (RUN and RESET)
and 13 mask-to-copper findings.

Two full-mask checks of the saved seed-42 board took 41.5 and 45.0 seconds.
Two checks with the nightly `--skip mask_to_copper` took 12.8 and 17.4 seconds
on the same host. A second from-scratch seed-42 route reproduced the saved
PCB byte for byte. Running the public `--grade-only` control on the original
seed-42 board exited 1 with three errors and 77 warnings.

## RUN trace clearance at its own via, 2026-11-24 (issue #9424)

On `2de8d8e2e`, the seed-42 RUN shortcut left a 0.085833 mm gap beside
its own F.Cu via. The fabrication profile requires 0.1016 mm. On
`c75ceefd2` the optimizer extends the trace leaving the via and reconnects
it to the same straight run. The saved board replaces two 0.15 mm RUN
segments with three. All 396 other tracks, 121 vias and 200 pad records
retain their geometry.

| Unattended run | Route time | Nightly errors | Nightly warnings |
|---|---:|---:|---:|
| Original, seed 42 | 332.1 s | 2 | 77 |
| Revised, seed 42 | 371.7 s | 1 | 77 |
| Revised, seed 7 | 351.6 s | 1 | 77 |
| Revised, seed 1337 | 323.7 s | 1 | 77 |
| Revised, seed 42 repeated from scratch | 363.5 s | 1 | 77 |

The original seed-42 PCB has the same SHA-256 as the three boards in the VM
comparison above. All four revised boards have SHA-256
`c5e6401c916c3ffcae56bb68014a3fad11b4797df6f0adc9770843d964808aa5`.
Every route completed 37/37 nets and 143/143 connections. Pinned KiCad
10.0.6 reported zero DRC violations, unconnected items or ERC violations.

| Full fabrication check including mask | Original errors / warnings | Revised errors / warnings |
|---|---:|---:|
| Saved board | 15 / 100 | 14 / 100 |
| After independent KiCad refill | 14 / 104 | 13 / 104 |

For each seed and each board form, the RUN gap was the only error removed.
The complete warning records matched the corresponding original, with zero
waivers. Native DRC remained clean after refill and copper LVS matched 149
pads on both forms. All 399 revised tracks are horizontal, vertical or 45
degrees. The stored board still has 13 mask-to-copper errors, and the
refilled board has 12. RESET and the 77 nightly warnings keep the unattended
gate at exit 1.

## RESET branch entering a via beside its trunk, 2026-11-24 (issue #9424)

On the public recipe at `b66f14f47`, the optimizer introduced a 0.029810 mm
F.Cu gap between two RESET tracks. The fabrication limit was 0.1016 mm.
The shorter branch already ran down a longer RESET trace. Continuing along
that trace to the level of the via and then entering its barrel removes the
diagonal facing the neighbouring branch. Both new legs lie within the existing
trunk and barrel. The optimizer retains a connected path between the original
endpoints and checks for other copper that depended on the removed diagonal.

| Pinned KiCad 10.0.6, C++ router build 79 | Before | After |
| --- | ---: | ---: |
| Nightly manufacturer check, errors / warnings | 1 / 77 | 0 / 77 |
| Full manufacturer check on the saved board | 14 / 100 | 13 / 100 |
| Full manufacturer check after independent refill | 13 / 104 | 12 / 104 |

Seeds 42, 7 and 1337 each routed 37 of 37 nets and 143 of 143 connections
with 121 vias. Native DRC and ERC were clean. Copper LVS matched 149 pads on
both the saved and refilled boards. The three saved boards and a second fresh
seed-42 run produced the same PCB bytes.

The RESET slit was the sole manufacturer error removed. One existing
mask-to-copper warning on U1/29 names a different generated UUID for the
same neighbouring track. Its location, measurement (0.130009 mm) and limit
(0.090 mm) are unchanged. The remaining warning records match in full. All
checks used zero waivers. The 77 nightly warnings and the full-check
mask findings keep Board 05 below the unattended acceptance target.

## C3 and R11 silkscreen over routed vias, 2026-11-25 (issue #9424)

On a fresh seed-42 board, KiCad's front silkscreen Gerber had ink inside
three 0.30 mm via drills. C3 crossed one and R11 crossed two. The unattended
recipe now runs `place-silk-refs --mfr jlcpcb --layers 4 --over-holes` after
adding the fiducials and board ID. The placer uses the drills present in
each routed board. Running `--grade-only` on the original board preserved its
SHA-256 and reported all three overlaps.

| Via centre in KiCad coordinates (mm) | Reference | Original ink inside drill (mm²) | Final ink-to-drill edge (mm) |
| --- | --- | ---: | ---: |
| 131.360, 102.475 | C3 | 0.02657 | 0.565 |
| 172.245, 95.455 | R11 | 0.00849 | 1.965 |
| 174.130, 95.715 | R11 | 0.03947 | 2.598 |

KiCad 10.0.6 plotted both seed-42 boards. All four copper layers, both mask
and paste layers, back silkscreen, board outline and all 170 Excellon drills
matched. Only the two front reference markings moved.

| Seed-42 check | Before | After |
| --- | ---: | ---: |
| Nightly manufacturer errors / warnings | 0 / 80 | 0 / 77 |
| Full manufacturer errors / warnings on the saved board | 14 / 84 | 14 / 81 |
| `silk_hole_overlap` warnings | 3 | 0 |

Every other manufacturer error and warning kept its original identity and
message. The full check used zero waivers. The 14 mask-to-copper errors and
77 nightly warnings keep the unattended gate at exit 1.

With the recipe based on `59d5121b5` and C++ router build 79, seeds 42, 7
and 1337 produced identical saved PCBs (SHA-256
`f6fbdbcb81a6e80e5732af89e6dec8584cfca182850c56018a266e33c35b8f27`).
Each completed 37/37 nets and 143/143 connections with 120 vias. Native
DRC and ERC returned zero findings, and both copper and label LVS passed.

## Optimizer bends beside their own pad's mask opening, 2026-11-27 (issue #9424)

Measured on Linux x86_64 with C++ router build 79 and pinned kicad-cli
10.0.6 (`KCT_KICAD_DOCKER=1`). Other work shared the host throughout
(1-minute load 11 to 28 during the first routes, up to 53 on the re-run).

On `origin/main` @ `73575b4dd`, and again at `0a3c4eb6c` with the same board
bytes (SHA-256 `b5d0e180347327366495b3fb7955e0860066ac48b7fb5e156d7a63d179610716`),
seed 42 passed the route and every native check and carried **18
`mask_to_copper` errors, 101 warnings and 252 infos** in the full JLCPCB
check, and 0 errors / 97 warnings in the nightly rule set. Fourteen of the 18
errors are track
segments against openings of their own net. Five are a leg whose rounded end
comes within the 0.09 mm mask clearance of an opening it does not touch
(HALL_A at J3/3 0.0575 mm, nFAULT at U1/14 0.020 mm, GND_SENSE at U2/7
0.015 mm, VM at U3/5 0.045 mm, SPEED at RV1/2 0.014 mm); nine are copper
over an opening that is not one clean entry. The rest are three vias beside
same-net pads (C2/1, R6/2, R4/1) and the V3P3 pour at U2/15.

The commit journal (`access_witness.json`) dates each segment's first
commit. Nine of the fourteen first appear in the optimizer's post-route pass
(GND_SENSE, SENSE_IN, HALL_A, EN_C, SPEED, nFAULT, RESET twice and
DRIVER_SLEEP). Four come from the router's own path (VM at U3/5 and C1/1
twice, PG_DELAY at U3/7), and the GND segment at C3/2 is not in the journal.

`kct route` now gives the trace optimizer the manufacturer's
mask-to-copper clearance (the cited policy `kct check --mfr` judges
`mask_to_copper` with) and the board's solder-mask expansion. Each rewrite
counts, per track segment against the openings of its own net, the defects
the mask rule reports: copper nearer than the clearance without touching,
or copper over an opening that fails the rule's one-clean-entry test. The
rewrite is declined when the count grows and kept when the unoptimised
chain carries as many (the SPEED exit at RV1/2), so no shortcut is traded
for a worse path. A board whose mask margin is not uniform, or a route
without a cited mask policy, keeps the previous behaviour.

### Historical Linux measurements through `9b3d17c`

| Seed | Route wall (s) | Vias | Nightly errors / warnings | Full-mask errors / warnings / infos |
| --- | ---: | ---: | ---: | ---: |
| 42 | 287.6 | 124 | 0 / 98 | 14 / 103 / 255 |
| 7 | 281.8 | 124 | 0 / 98 | 14 / 103 / 255 |
| 1337 | 339.6 | 124 | 0 / 98 | 14 / 103 / 255 |

All three seeds exited 0 with 37/37 nets and 143/143 connections, kicad-cli
DRC 0 errors / 0 warnings / 0 unconnected, ERC 0 and both LVS checks clean.
The saved boards are byte-identical (SHA-256
`6c50088c0656a808c019fee1f9bb13c4831eacef40a858d75ad16d4374875357`), and no
route log carries a `per-net wall clock bound` or `stage deadline fired`
line. `kct check` took 12.6 s with the mask pass skipped and 43.2 to 48.3 s
with it. The three seeds were routed again at `9b3d17c` (base `0a3c4eb6c`): the same board bytes and counts, walls 384.7, 293.3 and
270.8 s.

Those runs predate the review fix that keys the guard's openings off each
pad's authored mask layers (59 of 229 modelled openings, all on the GND
thermal pads U2/29 and U3/9, left the model). Seed 42 was routed again
through `board_05_unattended.py` at `65db53069` (the head with that fix):
wall 265.4 s, 37/37 nets, 143/143 connections, 124 vias, kicad-cli DRC
0 / 0 / 0, ERC 0, both LVS checks clean, 0 errors / 98 warnings in the
`kct check` pass, and the same SHA-256 (`6c50088c...`) for the saved board.
Only seed 42 was re-run at `65db53069`.

Against the seed-42 baseline four errors are gone: HALL_A at J3/3, nFAULT
at U1/14, EN_C at U1/12 (an off-centre exit hugging the pad's side) and
DRIVER_SLEEP at R8/1. Two warnings are new: nFAULT at U1/14 now measures
0.135 mm, advisory and the shape the router's own path has, and one
`pour_slot` pair (EN_C and DRIVER_SLEEP; `pour_slot` 64 to 65). Every other
finding kept its identity. The 98 nightly warnings are 65 `pour_slot`, 9
`redundant_copper_covered`, 6 `redundant_copper_staircase`, 4
`redundant_copper_detour`, 2 `redundant_copper_fragments`, 11
`netclass_agreement` findings (Issue #10139, not examined here) and 1
`plane_split`.

Seeds 7 and 1337 were not run on the baseline revision. The ten remaining
segment errors and the three vias are the router's own geometry, which a
rewrite-relative guard cannot reach: the pathfinder has to keep its bends
and vias clear of the openings of the pads they connect, or a repair has to
move them. `--skip mask_to_copper` stays in the gate.

### Board 05 manufacturing measurements at `5f92e7fe8`

The reviewer ran the unattended script with native router build 79 and pinned KiCad 10.0.6. Each row grades the prepared `seed-<seed>/bldc_controller_routed.kicad_pcb` with the `bldc_controller_routed.kicad_pro` sibling written by that revision in the same seed directory. The PCB column gives the SHA-256 prefix.

| Revision | Host | Seed | PCB | Route (s) | Vias | Nightly errors / warnings | Full JLCPCB errors / warnings / infos |
| --- | --- | ---: | --- | ---: | ---: | --- | --- |
| `5f92e7fe8` | Linux x86_64, emulated | 42 | `75b33310` | 378.8 | 124 | 0 / 90 | 14 / 95 / 255 |
| `5f92e7fe8` | macOS arm64 | 42 | `bc26856c` | 528.2 | 120 | 0 / 80 | 10 / 85 / 261 |
| `5f92e7fe8` | macOS arm64 | 7 | `bc26856c` | 463.3 | 120 | 0 / 80 | 10 / 85 / 261 |
| `5f92e7fe8` | macOS arm64 | 1337 | `bc26856c` | 279.4 | 120 | 0 / 80 | 10 / 85 / 261 |
| `8351670c5` (base) | macOS arm64 | 42 | `0de87784` | 454.9 | 120 | 0 / 79 | 14 / 83 / 258 |

All rows completed 37/37 nets and 143/143 connections with clean native DRC, ERC and LVS. On macOS the same-host seed-42 comparison confirmed the four mask error removals. The strict nightly gate still failed on warnings. On the same Linux PCB, changing just the Differential width in the sibling project from 0.15 mm to the historical 0.20 mm raised netclass warnings from 3 to 11, accounting for the eight-warning difference from the historical Linux counts. Full PCB hashes and native verification details are in the [reviewer's measurement record](https://github.com/2AMLogic/kicad-tools/pull/10563#issuecomment-7214132170).

## Pour completion at the class width opened +5V and GND, 2026-11-28 (issue #9424)

The Linux measurements below include the early PR commit `de2808bbe`,
which allowed a board-width escape without a declared neck. The width audit
identified four undersized segments. The corrected implementation requires a
narrower width to be declared by the net class. Its measurements follow
the original comparison.

Measured on Linux x86_64 (`loom-crew-2`, Intel Xeon Platinum 8488C, 16 vCPU
shared with other work; 1-minute load 8 to 27) with C++ router build 79 and
pinned kicad-cli 10.0.6 (`KCT_KICAD_DOCKER=1`).

PR #10631 (#10627) made `PourLinkCloser` weld every pour pad at its class
`trace_width`. The unattended route takes the router's default classes, which
put `+5V` and `GND` in `Power` (0.50 mm, no `neck_trace_width`), and a 0.50 mm
stub cannot leave a 0.40 mm pin on 0.65 mm pitch with 0.20 mm clearance. On
`origin/main` @ `2d894a267` the weld for `+5V` U2.16 and `GND` U2.20 found no
placement, the oracle stage stopped at 43 -> 2 unconnected pour links
(`no_closer`), and the route exited 3. Seeds 7 and 1337 were not run on the
base.

| Revision | Seed | Route exit | Nets | Connections | Native DRC err / warn / open | ERC | Nightly errors / warnings | Copper and label LVS | Vias | Wall (s) |
| --- | ---: | ---: | ---: | ---: | --- | ---: | --- | --- | ---: | ---: |
| `2d894a267` (base) | 42 | 3 | 44/46 | 141/143 | 0 / 0 / 2 | 0 | 0 / 12 | copper dirty | 120 | 397.6 |
| `de2808bbe` | 42 | 0 | 46/46 | 143/143 | 0 / 0 / 0 | 0 | 0 / 15 | clean | 122 | 700.1 |
| `de2808bbe` | 7 | 0 | 46/46 | 143/143 | 0 / 0 / 0 | 0 | 0 / 15 | clean | 122 | 700.1 |
| `de2808bbe` | 1337 | 0 | 46/46 | 143/143 | 0 / 0 / 0 | 0 | 0 / 15 | clean | 122 | 699.9 |

The three seeds of `de2808bbe` were routed in parallel on the same host,
with a test run beside them, and saved byte-identical boards (SHA-256
`34d639febe39d79e2ba856627b230f47807f627cd032da4e5dc73eaacb5fa967`). Each
oracle stage converged in round 1 (43 -> 0). No route log carries a `per-net wall clock bound` or `stage
deadline fired` line.

On that commit, a weld that did not fit at class width used the declared
`neck_trace_width` or the board width. The stitcher accepted a straight leg
or one 45-degree dogleg within the pad-escape reach. For `GND` U2.20, the
link router used one straight leg across the 0.5 mm gap to thermal pad U2.29.

On the graded seed-42 board four of the 45 new pour segments are below the
0.50 mm class width, each one 0.20 mm pad escape: `+5V` U2.16 to its via at
(142.60, 103.58), `GND` U2.20 to U2.29, `GND` U3.4 to a via at (159.30, 77.17)
and `+5V` U3.1 to a via at (158.10, 74.03). The other 41 are 0.50 mm. The nightly rule set reports those four
as 2 `netclass_track_width_mismatch` warnings (`+5V`, `GND`) -- the two
findings the board carried before #10627, back because the default `Power`
class declares no `neck_trace_width` for the agreement rule to excuse. The
reviewed map (`redesign/net_class_map.json`) declares 0.15 mm for both nets;
the unattended route does not read it. Twelve of the other warnings are the
base's (8 `redundant_copper_covered`, 4 `redundant_copper_detour`). The last
is one `sharp_trace_corner` on `RESET` at (160.10, 95.06): the same board
bytes measured 14 warnings before this branch was synced with `origin/main`
@ `0bb1e449b`, whose `3e453299a` made that rule detect acute branches.
`--skip mask_to_copper` stays, and the full-mask counts were not re-measured
here.

### Requiring a declared escape width

The corrected router attempts every stub at class width first. It tries a short
pad escape only when the class declares a positive, smaller `neck_trace_width`.
On a three-net board with a stock TSSOP-20 and a pin header, `kct route` left
one ground pad open (exit 3) with a 0.75 mm class and a 0.75 mm neck. Omitting
the neck gave the same result. Declaring 0.20 mm produced one 0.20 mm ground
segment, zero native opens and exit 0. The public JLCPCB check found zero
width mismatches in all three outputs.

I ran seed 42 twice on macOS with pinned KiCad 10.0.6, router build 79 and
the correction applied to `de2808bbe`. The control passed the released
`redesign/net_class_map.json` to the same unattended harness using
`--net-class-map`. Both runs used a 1,800-second limit.

| Seed 42 routing input | Route exit | Nets | Connections | Native DRC errors / warnings / opens | ERC | JLCPCB errors / warnings | Width mismatches |
| --- | ---: | ---: | ---: | --- | ---: | --- | ---: |
| Nightly defaults | 3 | 43/46 | 140/143 | 0 / 0 / 3 | 0 | 1 / 19 | 0 |
| Reviewed Board 05 class map | 2 | 45/46 | 141/143 | 0 / 0 / 2 | 0 | 1 / 20 | 0 |

With the default Power class, U2.16 on +5V and U2.20 on GND stayed open.
VM also had one open. The reviewed class map permits a 0.15 mm escape for
both pour nets. On that run the pour stage closed all 43 links, and the two
remaining native opens were on GND_SENSE. The full map also changes other
nets' routing settings. Both runs hit a wall-clock routing limit within the
sweep, so these counts describe the saved boards for this seed. Both passed
label LVS and failed copper LVS. The unattended gate and its full-mask
acceptance criteria remain open in #9424.

To isolate the pad escapes, I reran only the route command's pour-completion
stage on two copies of the default seed's saved board (`a2e1506dd57d`).
The original class map left both pour links open and added no copper.
Setting only the two neck widths to the reviewed 0.15 mm added one F.Cu
segment and one 0.60 mm via on each of GND and +5V. Native DRC reported zero violations and the
single existing VM open. The public JLCPCB audit found zero width mismatches.

## The unattended route declares the pour neck, 2026-11-28 (issue #9424)

Measured on Linux x86_64 (`loom-crew-2`, Intel Xeon Platinum 8488C, 16 vCPU
shared with other work; 1-minute load 6 to 33) with C++ router build 79 and
pinned kicad-cli 10.0.6 (`KCT_KICAD_DOCKER=1`).

The nightly route passes no net-class map, so `+5V` and `GND` take the
router's default `Power` class, which declares no `neck_trace_width`. With
the correction above that leaves U2.16 on `+5V` and U2.20 on `GND` open.
`scripts/ci/board_05_unattended.py` now writes a `--net-class-map` for each
seed: the router's `Power` class with the 0.15 mm `neck_trace_width` the
reviewed `redesign/net_class_map.json` declares for those two nets, and no
other net. A missing or unusable neck refuses the route. The rest of the
reviewed account is not adopted.

| Revision | Seed | Route exit | Nets | Connections | Native DRC err / warn / open | ERC | Nightly errors / warnings | Width mismatches | Copper and label LVS | Vias | Wall (s) |
| --- | ---: | ---: | --- | --- | --- | ---: | ---: | ---: | --- | --- | ---: |
| `2c088ca39` (base) | 42 | 3 | 44/46 | 141/143 | 0 / 0 / 2 | 0 | 0 / 13 | 0 | copper dirty | 120 | 480.5 |
| `94b50a71e` | 42 | 0 | 46/46 | 143/143 | 0 / 0 / 0 | 0 | 0 / 13 | 0 | clean | 122 | 536.4 |
| `94b50a71e` | 7 | 0 | 46/46 | 143/143 | 0 / 0 / 0 | 0 | 0 / 13 | 0 | clean | 122 | 536.5 |
| `94b50a71e` | 1337 | 0 | 46/46 | 143/143 | 0 / 0 / 0 | 0 | 0 / 13 | 0 | clean | 122 | 536.6 |

`94b50a71e` is the base with the gate change, merged with `origin/main` @
`16b1e324f` (#10713, which only changes how the oracle stage reports an
internal failure). Seeds 7 and 1337 were not run on the base. On the base the
oracle stage stopped at 43 -> 2 (`no_closer`): `+5V` U2.16 and `GND` U2.20 to
its thermal pad U2.29. The three seeds of the change ran in parallel. The
three saved boards are byte-identical (SHA-256
`d3ea9cfffa955ea5fd7504e821a084209506eff265ea7ca212022383e1862721`), each
oracle stage converged in round 1 (43 -> 0), and no route log carries a
`per-net wall clock bound` or `stage deadline fired` line. Seed 42 alone on
`cd67091bf` (the gate change on the base, before that merge) saved the same
bytes in 421.0 s.

Against the base's seed-42 board the signal copper is unchanged. Four new
0.15 mm F.Cu pad escapes carry the two pour nets: `+5V` U2.16 east 1.24 mm to
a via at (142.60, 103.58), `GND` U2.20 west 1.20 mm into U2.29, `+5V` U3.1
west 1.20 mm to a via at (158.10, 74.03) and `GND` U3.4 south 1.20 mm to a
via at (159.30, 77.17). The base had closed U3.1 and U3.4 with 0.50 mm copper
(`+5V` (158.65, 73.85) to (158.65, 73.35) and its via; `GND` (159.95, 76.05)
to (160.75, 75.90)): the weld tries the declared neck on every pad its
0.50 mm stub skipped, before the link router. The 42 pour segments the two
boards share (16 `+5V`, 26 `GND`) are 0.50 mm.

The 13 nightly warnings are the base's, identity for identity: 8
`redundant_copper_covered`, 4 `redundant_copper_detour` and 1
`sharp_trace_corner` on `RESET` at (160.10, 95.06). The journal dates all
three RESET chains that meet there (records 777, 779 and 781) to the
optimizer's post pass: each rewrite starts at (160.10, 95.84) and runs up
the same vertical line, to 95.14, 90.31 and 95.06, and the last turns 45
degrees to its via beside the one that continues straight.

The full JLCPCB check on the graded seed-42 board (91 rules, zero waivers)
reports 12 errors (9 `mask_to_copper` overlaps and 3 disjoint openings), 16
warnings (3 `mask_to_copper` and the 13 nightly) and 265 infos, and exits 2.
Two findings sit on the new escapes: `GND` U2.20 in the opening of U2.29
(same-net pass-through, an error) and the `+5V` U2.16 via in the opening of
U2.16 (same-net pass-through, a warning). `--skip mask_to_copper` stays in
the gate (operator ruling, 2026-11-23).

`--grade-only` on the graded seed-42 board exits 1 with that one failure,
`kct check --mfr jlcpcb warnings: 13`; every native gate passes and the mask
coverage is complete.

## Same-net legs kept once, 2026-11-28 (issue #9424)

Measured on Linux x86_64 (`loom-crew-1`, 16 vCPU shared with other work;
1-minute load 15 to 66 while the three routes ran, with a board 03 baseline
test beside them) with C++ router build 79 and pinned kicad-cli 10.0.6
(`KCT_KICAD_DOCKER=1`).

On `origin/main` @ `c9ef1c3ed` the nightly rule set reports 0 errors and 9
warnings on the seed-42 board of `94b50a71e` (routed in 535.0 s at
`32d2fd4d0`, SHA-256 `d3ea9cfffa955ea5fd7504e821a084209506eff265ea7ca212022383e1862721`,
then regraded at `c9ef1c3ed`, whose #10698 checker no longer reports the
four detours): 8 `redundant_copper_covered` (RESET 3, VM 3, GND_SENSE 1,
DRIVER_SLEEP 1) and 1 `sharp_trace_corner` (RESET, a 45-degree 3-way
junction at (160.10, 95.06)). The commit journal places the alignment in the
optimizer's post-route pass (records 717 to 783), over copper that several
connections of one net share: each route draws the escape leg its pad needs,
and the passes move the copies onto one line. RESET's three connections
leave U1.29 together; pad-entry straightening lays their copies on the
pad's axis, `x = 160.10`, so two lie under the third, and the branch to its
via at (160.87, 94.285) turns 45 degrees off that line 0.045 mm beyond the
pad's copper. VM's connections leave C1.1 the same way, as D1.1's, R4.1's
and U2.17's. On B.Cu at (170.49, 75.305) via minimisation ran one RESET leg
on through a via to a sibling leg's free end, covering it.

`kct route` now reconciles a net's routes after the optimize pass
(`reconcile_same_net_routes`, applied through the same grid transaction):

* a leg that lies wholly on a longer, no-narrower same-net leg of the same
  layer is dropped -- the copper union is unchanged, and whatever touched
  the dropped leg touches the longer one there;
* an acute branch that ends in its own via enters it perpendicular to the
  trunk instead, when the foreign-copper check and the fabrication gap gates
  accept the new leg;
* a dead tip a drop exposes is cut back to the via it passes.

| Revision | Seed | Route exit | Nets | Connections | Native DRC err / warn / open | ERC | Nightly errors / warnings | Copper and label LVS | Vias | Wall (s) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- | ---: | ---: |
| `94b50a71e` (base, regraded at `c9ef1c3ed`) | 42 | 0 | 46/46 | 143/143 | 0 / 0 / 0 | 0 | 0 / 9 | clean | 122 | 535.0 |
| `2852f1a05` | 42 | 0 | 46/46 | 143/143 | 0 / 0 / 0 | 0 | **0 / 0** | clean | 122 | 754.6 |
| `2852f1a05` | 7 | 0 | 46/46 | 143/143 | 0 / 0 / 0 | 0 | **0 / 0** | clean | 122 | 754.6 |
| `2852f1a05` | 1337 | 0 | 46/46 | 143/143 | 0 / 0 / 0 | 0 | **0 / 0** | clean | 122 | 754.6 |

Seeds 7 and 1337 were not run on the base. The three saved boards are
byte-identical (SHA-256
`f0f55e7c6c3fb37892f308994723b6068675956ded76b52e38f8eea9beb1e174`). An
earlier run of the three seeds and one run of seed 42 alone saved the same
bytes (walls 613.3 / 618.7 / 618.6 s and 535.9 s at load 12 to 68). Each
oracle stage converged in round 1 (43 -> 0), and no route log carries a
`per-net wall clock bound` or `stage deadline fired` line.

Against the base board ten segments go and two arrive, the vias are
unchanged (122) and segments go 367 -> 359. The eight covered legs go
(DRIVER_SLEEP 1, GND_SENSE 1, RESET 3, VM 3). The 9.360 mm RESET leg on
B.Cu at (170.49, 75.305) stops at its via at 7.995 mm. RESET's 1.089 mm
diagonal to the via at (160.87, 94.285) becomes a 0.770 mm entry
perpendicular to the trunk at (160.10, 94.285). Every other segment is
identical.

The full JLCPCB check on the graded seed-42 board (91 rules, zero waivers)
reports 11 errors, 3 warnings and 258 infos; the base board reports 12, 12
and 265. The nine warnings above are gone and no finding is new. The mask
face loses one error, the RESET overlap at U1/29 (exposed area 0.0071 mm^2)
the covered escape legs made: 8 `mask_to_copper` overlaps and 3 disjoint
openings remain as errors, with the same 3 disjoint warnings.

`--grade-only` exits 0 on the graded seed-42 board and leaves its bytes
unchanged; on the base board it exits 1 with `kct check --mfr jlcpcb
warnings: 9`. The nightly rule set is at 0 errors and 0 warnings on all
three seeds. `--skip mask_to_copper` stays in the gate (operator ruling,
2026-11-23) until the 11 mask errors are repaired at their source. On this
branch merged with `origin/main` @ `762306338` (`70d262df2`, the #10729
sharp-corner window guard), seed 42 saves the same bytes in 535.3 s and
passes. `kct check --mfr jlcpcb` takes 19.7 s with the mask pass skipped and
69.7 s with it (load 12 to 26): the pass costs 49.9 s, the number for when
the skip goes.

## The necked pour escape lands in the opened land, 2026-11-28 (issue #9424)

The initial `a0a5748e1` measurements used Linux x86_64 (`loom-crew-7`,
8 vCPU shared with other work), C++ router build 79 and pinned kicad-cli
10.0.6 (`KCT_KICAD_DOCKER=1`).

On `origin/main` @ `1f35900c5` the seed-42 route saves the bytes PR #10746
recorded (SHA-256 `f0f55e7c…`): exit 0, 46/46 nets, 143/143 connections,
native DRC 0 / 0 / 0, ERC 0, both LVS checks clean, 122 vias, nightly rule set
0 errors / 0 warnings (wall 343.9 s with two routes in parallel, 1-minute load
10 to 19). The full JLCPCB check (91 rules, zero waivers) reports 11 errors,
3 warnings and 258 infos, every error and warning a `mask_to_copper` finding.
The route ran without `--mfr`, but `kct route` resolves the manufacturer to
`jlcpcb` by default: on the parent's route parser, manufacturer resolver and
mask-guard resolver, omitting the flag gives `default, jlcpcb, (0.09, 0.0)` and
passing it gives `cli, jlcpcb, (0.09, 0.0)`. The explicit flag pins the grading
profile; it does not change the guards. Routing the same seed with
`--mfr jlcpcb --skip-drc` saved the same bytes (`f0f55e7c…`). `--skip-drc` also skips the
post-route DRC that writes the net-class-map sidecar, and `kct check` then
skips 14 rules instead of 9, so the gate does not use it.

The change is in the link router. `route_link` keeps a same-net track
endpoint off the ring around the pad's copper unless it lands inside the pad
(Issue #9424's `pad_entry_gap`), but it read every shape of a pad as that
land. Board 05's U2.29 is a stack: a 3.1 x 5.18 mm rect on F.Cu and F.Mask
inside a 3.4 x 9.7 mm rect on F.Cu alone. The `GND` escape from U2.20 stopped
at (140.16, 100.97), the first lattice point the copper-only rect covers: 0.11
mm inside the pad's copper, 0.035 mm from the opening its mask rect makes, a
disjoint pass-through. `_build_model` now names, per pad shape, the copper
layers on which that shape opens the mask (`_Item.mask_layers`); a numbered
pad that opens the mask somewhere is judged by the shapes that open it, and
any other pad keeps its copper as before. Without a mask policy the keepout
is off and nothing changes.

`scripts/ci/board_05_unattended.py` passes `--mfr jlcpcb` to `kct route`
(`MANUFACTURER_FLAGS`) to pin the profile the board is graded with (the pad
geometry change, not the flag, fixes the landing), and keeps the
route's post-route DRC: on this board it passes and its sidecars stay.

| Revision | Seed | Route exit | Nets | Connections | Native DRC err / warn / open | ERC | Nightly errors / warnings | Copper and label LVS | Vias | Wall (s) |
| --- | ---: | ---: | --- | --- | --- | ---: | --- | --- | ---: | ---: |
| `1f35900c5` (base) | 42 | 0 | 46/46 | 143/143 | 0 / 0 / 0 | 0 | 0 / 0 | clean | 122 | 343.9 |
| `a0a5748e1` | 42 | 0 | 46/46 | 143/143 | 0 / 0 / 0 | 0 | 0 / 0 | clean | 122 | 381.7 |
| `a0a5748e1` | 7 | 0 | 46/46 | 143/143 | 0 / 0 / 0 | 0 | 0 / 0 | clean | 122 | 381.7 |
| `a0a5748e1` | 1337 | 0 | 46/46 | 143/143 | 0 / 0 / 0 | 0 | 0 / 0 | clean | 122 | 384.9 |

Only seed 42 ran on the base. On `a0a5748e1` the three saved boards are
byte-identical (SHA-256
`cabc77c728f4587e56a2de9b1c279a29750ef39afc02a44625a80c72b95f2449`). Each
oracle stage converged in round 1 (43 -> 0), and no route log carries a
`per-net wall clock bound` or `stage deadline fired` line. A separate run of `a0a5748e1`
saves the same bytes for seed 42 alone, in 391.3 s at load 11 to 15.

Against the base board one segment changes: the 0.15 mm F.Cu `GND` escape
from U2.20, (141.36, 100.97) to (140.16, 100.97), now ends at (140.01,
100.97), 1.35 mm long and 0.04 mm inside the land U2.29's mask opens (its
edge is at x = 140.05). The checker grades that leg `within_own_pad` (info).
Every other segment and all 122 vias are identical.

The full JLCPCB check on the `a0a5748e1` seed-42 board reports 10 errors, 3
warnings and 259 infos (base 11, 3, 258): the U2/29 error is gone and no
finding is new. `--grade-only` exits 0 on the new board with the mask pass
skipped; with `--skip mask_to_copper` removed from the gate it exits 1 with
`kct check --mfr jlcpcb errors: 10; warnings: 3`, the control for the day the
skip goes. On this host `kct check --mfr jlcpcb` takes 27.6 s with the mask
pass skipped and 49.3 s with it (load 7 to 11): the pass costs 21.7 s.

The ten errors and three warnings that remain, by the copper that makes them
(grade of the new seed-42 board):

| Shape | Findings | Geometry |
| --- | --- | --- |
| Pathfinder via seated on its own pad as a copper union | 4 | `VM` vias at C2/1 (129.80, 98.575; ring overlaps the pad by 0.05 mm), U3/5 (163.275, 76.475; 0.025 mm) and C1/1 twice (121.025, 82.52) and (121.87, 82.52; 0.03 mm). `overlap`, beside-owner excess 0.036 to 0.038 mm^2. |
| Approach along the pad's side, then 45 degrees to its centre | 2 | `nFAULT` at U2/18 arrives at y = 102.085, 0.19 mm off the pad's axis (102.275); `SENSE_IN` at R4/2 runs down x = 132.92, the pad's right edge, 0.5075 mm off its axis. `overlap`, excess 0.0681 and 0.0308 mm^2. |
| Bend at or past the pad's end | 2 | `SENSE_IN` at U2/13 turns 45 degrees at (134.81, 103.575), 0.04 mm past the pad's end (x = 134.85); `PG_DELAY` at U3/7 bends at (164.40, 74.675). `overlap`, excess 0.0220 and 0.0245 mm^2. |
| Leg ending within the mask clearance of its own pad | 2 | `HALL_A` at J3/3: the diagonal ends at (177.4925, 95.08), its cap 0.0575 mm from the 1.7 mm pad; `SPEED` at RV1/2 ends at (170.55, 130.41), 0.0144 mm from the 1.44 mm pad. `disjoint`. |
| Warning: `+5V` via 0.150 mm from U2/16 | 1 | the necked weld's via at (142.60, 103.58); the policy's advisory tier is 0.15 mm. |
| Warning: `nFAULT` approach 0.16 mm from U2/19 (`nTRIP`) | 2 | the same off-axis approach as the U2/18 error, at y = 102.085. |

The previous pass read the commit journal of the base board, whose signal
copper this change leaves untouched: the four via seats are the
pathfinder's (`initial` 26; `iteration` 178, 179, 182) and the segment shapes
first appear in the optimizer's post pass (records 685, 687, 759, 773, 787).
The link router produces none of them; each class needs its own source
change.

### Public gate on the split-aperture revision, 2026-11-29 UTC

The public `scripts/ci/board_05_unattended.py` ran once per seed on
`3e030f396ed3`. Each invocation generated a fresh board using
`--seeds <seed> --work-dir <dir> --json <dir>/results.json`. The runs
used Linux x86-64, the pinned KiCad 10.0.6 image and native router build
79, verified after compiling in the measured checkout. Seed 1337 ran first,
followed by 42 and 7. All three route logs show uncached runs with no
wall-clock cutoff.

| Router commit | Seed | Route exit | Gate exit | Nets | Connections | Native DRC errors / warnings / opens | ERC violations | Nightly errors / warnings | Copper and label LVS | Route wall (s) |
| --- | ---: | ---: | ---: | --- | --- | --- | ---: | --- | --- | ---: |
| `3e030f396ed3` | 1337 | 0 | 1 | 46/46 | 143/143 | 0 / 0 / 0 | 0 | 0 / 1 | clean | 327.7 |
| `3e030f396ed3` | 42 | 0 | 1 | 46/46 | 143/143 | 0 / 0 / 0 | 0 | 0 / 1 | clean | 311.0 |
| `3e030f396ed3` | 7 | 0 | 1 | 46/46 | 143/143 | 0 / 0 / 0 | 0 | 0 / 1 | clean | 308.4 |

All three graded PCBs have SHA-256
`403d7e0ea580c5229bd7fc91ad31a1ac7ca70b4209db0feffb8bf6f48bf11567`,
361 routed segments, 122 vias and 149 bound pads. On each saved board,
`kct check --mfr jlcpcb --skip mask_to_copper` reports one
`redundant_copper_staircase` warning on F.Cu `GND`. Against the
`078231fc10c6` stock seed-7 board, one 0.50 mm segment from (136.35,
104.27) to (136.85, 104.27) is replaced by a three-segment path from
(136.35, 104.37) through (136.50, 104.52) and (136.70, 104.52) to
(136.85, 104.67). All other track and via geometry and net assignments
match. The warning fails the nightly zero-warning criterion on each seed.
Running the public `--grade-only` on the seed-42 PCB reproduced the
warning and exited 1. Its SHA-256 was unchanged after grading.

The full JLCPCB check of the saved copper reports 12 errors, 4 warnings
and 259 informational findings across 91 rules, with complete mask
coverage and zero waivers. All ten mask errors and three mask warnings
in the earlier stock inventory remain. Two segments of the new path
add mask errors at U2/14. One overlaps the opening by 0.012436 mm², and
the other comes within 0.072671 mm. The staircase accounts for the
fourth warning. The U2/29 landing repair is present. The current full-check count
exceeds the base seed-42 result of 11 errors and
3 warnings on `1f35900c5`. The mask skip and the zero-error,
zero-warning bar remain in place.

Native DRC on the stored fill and the independently refilled seed-1337
copy both reported zero errors, warnings and opens. Copper and label
LVS passed on the refilled copy with 149 bound pads. Its SHA-256 is
`f3cc71a4958495d99d965b6738d9b1956744ff265cdf75279e579e06e52f5d9e`.
The full check of that copy reported 12 errors and 7 warnings, with zero
waivers.

The operator’s earlier stock route at `078231fc10c6` used the public
gate’s `run_seed`, its 4,500 s timeout, `--no-cache`, all six protocol
options, `--mfr jlcpcb`, `--seed 1337` and the generated
`unattended.net_class_map.json`. Only the experimental process loaded
the VM via-placement filter. The two processes ran concurrently. The
archived stock input PCB (`e972c9666ce7`) and net-class map
(`4a8482937777`) match the freshly generated inputs byte for byte,
as do the schematic, project and local libraries.

That stock seed-1337 route exited 3. Its saved PCB (`92e15adf578c`)
had one track-to-zone clearance error and 42 via-to-zone clearance
errors, plus the ten mask errors and three warnings seen on seeds 42
and 7. Copper LVS found shorts on all three pairs among `+5V`, `GND`
and `V3P3`. The archived stock boards for seeds 7 and 1337 have the
same 359 segments and 122 vias, including net assignments. Their saved
zone fills differ. An independent refill of the seed-1337 board kept
those segments and vias, cleared the three shorts and left 10 full-check
errors and 7 warnings (`e3745909750d`). The gate’s native DRC uses
`--refill-zones`, which explains how it could report zero on a board
whose saved fills failed copper LVS. The cause of the different saved fill
remains undetermined. [Operator’s three-seed
comparison](https://github.com/2AMLogic/kicad-tools/issues/9424#issuecomment-7247023176)

The later three-seed exports at 0 errors and 0 warnings used experimental
VM via placement, additional copper changes and five pad-specific pour
clearances. #9424 still requires the unattended route to produce a passing
board on every seed. [Scratch export verification](https://github.com/2AMLogic/kicad-tools/issues/9424#issuecomment-7247735385)

### Endpoint guards on each physical mask side, 2026-11-29 UTC

The `3e030f396ed3` measurements above show that scoping the endpoint guard
to a pad exposed by a separate mask aperture (`_stack_mask_layers`) moves
Board 05 away from the zero-error, zero-warning bar: the full JLCPCB check
goes from 10 errors / 3 warnings to 12 / 4, and the nightly check from 0 / 0
to 0 / 1 on every seed. The cause is the U2/14 detour recorded above (a
three-segment path replaces one straight 0.50 mm F.Cu `GND` segment).

PR #10757 replaced whole-pad scoping with a separate endpoint guard on each
physical side and retained the U2.29 landing repair. Copper shapes with the
same pad number form a stack where their areas overlap. Within a stack that
opens the mask, each shape keeps its guard on a side where it opens the mask
itself or where a separate mask-only aperture overlaps the copper land on that
layer. The aperture's pad number has no bearing on the overlap. An edge touch
has zero area. On U2.29, the central land is exposed, while the surrounding
spreader and the via annulus under the tented margin stay covered.

#### Pinned three-seed re-grade at the per-side revision

Tree `9379ebd88` (`2fe96bec5` plus a merge of `origin/main`; `link_router.py`
unchanged from `2fe96bec5`). Host `loom-crew-7` (host kicad-cli 10.0.8), run
with `KCT_KICAD_DOCKER=1` so grading used the pinned image
(`kicad/kicad@sha256:18693567...`, kicad-cli 10.0.6). C++ router backend 1.0.0.
Command: `scripts/ci/board_05_unattended.py --seeds 1337,42,7`; exit 0.

| Seed | Nets | Links | Native DRC err / warn / unconnected | ERC | `kct check` (mask skipped) err / warn | LVS | Vias | Wall s |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1337 | 46/46 | 143/143 | 0 / 0 / 0 | 0 | 0 / 0 | clean | 122 | 386.4 |
| 42 | 46/46 | 143/143 | 0 / 0 / 0 | 0 | 0 / 0 | clean | 122 | 400.8 |
| 7 | 46/46 | 143/143 | 0 / 0 / 0 | 0 | 0 / 0 | clean | 122 | 358.5 |

All three `9379ebd88` boards have the same PCB SHA-256 as the `a0a5748e1`
seed-42 board (`cabc77c728f4587e56a2de9b1c279a29750ef39afc02a44625a80c72b95f2449`).
The full JLCPCB check on those bytes recorded 10 errors and 3 warnings at
`a0a5748e1`. That byte match establishes that the extra U2/14 mask errors
from `3e030f396ed3` were absent. The three nightly checks also recorded zero
`redundant_copper_staircase` warnings.

A follow-up `kct check --mfr jlcpcb` recorded 0 errors, 0 warnings and 30
infos on each board. It reported `passed: false` and listed `mask_to_copper`
under `coverage_blocking_unknown`. The endpoint guard for a separate aperture
is in the router. Removing the nightly mask skip still requires a passing
full-mask check under the November 23 decision on #9424.

### Via rings across their own pads' mask openings, 2026-11-29 UTC

Host `loom-crew-1` (16 vCPU shared with other work, 1-minute load 16 to 36),
pinned kicad-cli 10.0.6 through `KCT_KICAD_DOCKER=1`, C++ router build 80
built in the measured checkout. Seed 42 only; seeds 7 and 1337 were not run.

On `origin/main` @ `c651c5f54` the public gate saves the per-side board
(SHA-256 `cabc77c7…`), exits 0 with the mask pass skipped (0 errors / 0
warnings, 122 vias, wall 560.3 s) and grades 10 errors, 3 warnings and 259
infos under the full JLCPCB check. Four of the ten errors are `VM` via
annuli seated across their own pads C2/1, U3/5 and C1/1 (twice): the slit
band accepts each seat as one copper union, and no guard held the ring off the
pad's opening.

The change is the mask twin of that slit-band block, in the A* via check of
both engines (`cpp/include/types.hpp` `same_net_pad_mask_ring_exposed`,
`router.via_clearance.same_net_pad_mask_ring_clear`). A ring must sit wholly
inside its own SMD pad's copper or keep `DesignRules.same_net_pad_mask_
clearance_mm` from the opening, the pad copper grown by `solder_mask_margin_
mm`. `kct route` resolves both beside the optimizer's mask guard: the cited
policy's advisory tier (0.15 mm on jlcpcb, the distance `fix-drc` prefers)
and `_uniform_board_mask_margin`; without a manufacturer, a cited policy or
one board margin the guard is off and nothing changes. On this board the
mask margin is 0.

Held against the base board's 122 vias at their saved seats, the guard
refuses exactly the four `VM` seats on both engines and accepts every other,
including the clean pad-escape seats 0.15 to 0.42 mm from their openings. A
via-only rule area around each opening was measured first and set aside: the
engines add their ordinary via clearance (0.155 mm here) to an area's edge,
so an opening grown by the advisory clearance refuses 37 of the 122 vias.

| Revision | Seed | Route exit | Nets | Connections | Native DRC err / warn / open | ERC | Nightly errors / warnings | Vias | Gate exit | Wall (s) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `c651c5f54` (base) | 42 | 0 | 46/46 | 143/143 | 0 / 0 / 0 | 0 | 0 / 0 | 122 | 0 | 560.3 |
| guard, native build 80 | 42 | 0 | 46/46 | 143/143 | 0 / 0 / 0 | 0 | 0 / 2 | 120 | 1 | 588.7 |

The guarded board (SHA-256 `36c52817…`) keeps clean copper and label LVS,
and no route log carries a wall-clock bound. Its full JLCPCB check reports
5 errors, 3 warnings and 257 infos. Five mask errors are gone (the four
`VM` vias and the `nFAULT` approach at U2/18) and so are the two `nFAULT`
mask warnings at U2/19; the five that remain are track entries at U2/13,
J3/3, U3/7, RV1/2 and R4/2, and the `+5V` weld-via warning at U2/16 stays.

The reroutes leave two warnings under the nightly rule set, so the mask-skipped
gate goes from 0 / 0 to 0 / 2 and the change is not landable on its own:

* `sharp_trace_corner`: `VM` on F.Cu at (120.245, 82.555). With both C1/1
  seats refused, the `VM` trunk from (121.8, 81.0) runs 45 degrees to
  (119.725, 83.075) and a branch leaves it there straight down to (120.245,
  93.635): a three-way junction whose wedge is 45 degrees. The #10746
  reconcile turns only an acute branch that ends in its own via.
* `redundant_copper_staircase`: `nFAULT` on B.Cu from (144.69, 102.34) to
  (151.31, 108.52), two parallel diagonals joined by a 0.26 mm jog. The
  simplifier's one-bend replacement is (144.69, 102.34) to (150.86, 108.52);
  the optimizer declined it.

Each is its own source repair, to land with the guard or before it.

### The acute straight tap squared, 2026-11-30 UTC

Host `loom-crew-1` (16 vCPU shared with other work, 1-minute load 12 to 19),
pinned kicad-cli 10.0.6 through `KCT_KICAD_DOCKER=1`, C++ router build 80.
Seed 42 only; seeds 7 and 1337 were not run.

`origin/main` @ `4cdab8175` merged into the guard branch (102 commits, none
under `boards/05-bldc-motor-controller/`). The public gate on that merge
saves the 2026-11-29 board byte for byte (SHA-256 `36c52817…`), exits 1 with
the mask pass skipped (0 errors / 2 warnings, 120 vias, wall 639.5 s) and
grades the same two warnings, so the base for this increment did not move.

Where the `VM` junction comes from (commit journal of that board): two
connections leave pad (121.8, 81.0) south-west along one diagonal, and the
trace optimizer slides each connection's jog into the corner (records 745,
747), so both diagonals lie on one line and the second connection's vertical
leg starts at (120.245, 82.555), on the first connection's longer trunk. The
reconcile then drops the covered diagonal (record 907), which leaves the
vertical leg tapping the trunk at 45 degrees. The via entry the reconcile
already squares does not apply: the vertical leg ends in its own via 11 mm
away, whose perpendicular foot lies far past the 2.9 mm trunk.

The change is in `_square_acute_entries` (`router/optimizer/sibling.py`).
When the via entry yields nothing, or the branch ends in no via, a route that
shared a covered escape leg may square a straight tap on a kept trunk of
another route: the tap moves along the trunk toward the open wedge and the
branch leaves through a perpendicular stub as long as the wider leg, then
rejoins its own line. The stub foot keeps half the trunk width from both
trunk ends; a tap under pad or via copper is left alone, as the rule does not
report it. The stub and the remainder pass the same gates as the via entry:
the optimizer's clearance, fab pad gap, mask-opening and pad-escape checks,
the via gap check, the covered-copper test, and the stationary and contact
tests over the piece the rewrite removes. On this board the vertical leg
(120.245, 82.555) to (120.245, 93.635) becomes the stub (120.104, 82.696) to
(120.245, 82.838) and the remainder (120.245, 82.838) to (120.245, 93.635);
no other segment or via differs from the guard board.

| Revision | Seed | Route exit | Nets | Connections | Native DRC err / warn / open | ERC | Nightly errors / warnings | Vias | Gate exit |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| guard on `4cdab8175` | 42 | 0 | 46/46 | 143/143 | 0 / 0 / 0 | 0 | 0 / 2 | 120 | 1 |
| guard + squared tap | 42 | 0 | 46/46 | 143/143 | 0 / 0 / 0 | 0 | 0 / 1 | 120 | 1 |

The second row was routed with the harness's exact `kct route` command
(`--no-cache`, the protocol flags, `--mfr jlcpcb`, `--seed 42`, the
unattended net-class map), then prepared and graded with the gate's own
`prepare_for_grading` and `--grade-only` on the pinned toolchain; it is not a
whole-gate run, so it has no harness wall time (the route log's own total is
406.7 s and no wall-clock bound fired). Copper and label LVS are clean. Its
full JLCPCB check reports 5 errors, 2 warnings and 257 infos with complete
coverage: the five mask errors are unchanged (track entries at U2/13, J3/3,
U3/7, RV1/2 and R4/2), the `+5V` weld-via warning at U2/16 stays, and the
`sharp_trace_corner` is gone.

The `nFAULT` B.Cu staircase remains, and the guard with this repair is still
not landable alone (0 / 1 against main's 0 / 0). Its geometry, measured on
the same board: the one-bend diagonal lies on the first leg's own line and
passes 0.1515 mm from the `DRIVER_SLEEP` via at (144.945, 103.385) and
0.2137 mm from `EN_C`'s parallel diagonal, both at or above the route's
0.15 mm trace clearance, which is why `kct check` accepts the shortcut. The
standalone `kct optimize-traces --net nFAULT` leaves the staircase: its grid
resolves a 0.2 mm trace clearance on a 0.1 mm raster and its exact
routed-copper check refuses that leg. Which gate refuses it inside the route
was not isolated here; that needs the live route grid.

### The seam staircase compressed, 2026-11-30 UTC

Host `loom-crew-1` (16 vCPU shared with other work, 1-minute load 11 to 30),
pinned kicad-cli 10.0.6 through `KCT_KICAD_DOCKER=1`, C++ router build 80.
The revision is `feature/issue-9424` at `fe02da7e0` plus the change below.

Which gate refuses the `nFAULT` one-bend diagonal inside the route: none.
The live pass was read with a logging wrapper around every staircase
candidate (`compress_staircase`, `TraceOptimizer.optimize_segments` and the
collision checker's four sub-gates), run on the harness's exact `kct route`
command; the wrapper reproduces the `fe02da7e0` board byte for byte
(SHA-256 `d6aaabe6…`). The chain enters the optimizer as the A* path,
`diag, step, diag, step, diag, step, diag` from (144.49, 102.34), and
`compress_staircase` makes one pass over it:

| Run offered | Candidate | Refused by |
| --- | --- | --- |
| 7 legs, diagonal first | (144.49, 102.34) to (150.665, 108.52) | `_routed_copper_clear`: 0.0137 mm from the `DRIVER_SLEEP` via at (144.945, 103.385) |
| 7 legs, step first | step (144.49, 102.34) to (145.14, 102.34) | `_routed_copper_clear`: 0.108 mm into `EN_C`'s diagonal |
| 3 legs, diagonal first | (144.49, 102.34) to (146.05, 103.905) | the via, as above |
| 3 legs, step first | step (144.49, 102.34) to (144.685, 102.34), diagonal to (146.245, 103.905) | accepted |

The scan then resumes at the step and never looks at the diagonal it just
emitted, so `diag, step, diag` is never offered: the strict prefix was
replaced while the longer monotone run was refused, and the new staircase
opens on the replacement's own last leg. The tail `diag, step, diag` is
compressed on its own, and the later passes (`convert_corners_45`,
`pull_tight`, `remove_jogs`, `shorten_detours`) leave the five-leg chain
unchanged. The standalone `kct optimize-traces` reading in the previous
section was the default 0.2 mm clearance, not the route's 0.15 mm.

The change is in `compress_staircase` (`router/optimizer/algorithms.py`).
When the strict run is what got replaced and a monotone tail remains, the
emitted leg is read as the first leg of a run with the legs that follow
(`_compress_seam_staircase`), and the run is replaced through the same gates
as any other staircase: the monotone run first, then the strict one; no leg
on kept copper; every leg clear; the fabrication checks with the emitted leg
counted as copper the rewrite removes. The look continues only while the scan
still resumes inside a monotone tail, so a turn back after a replaced run is
left to the ordinary scan. On this board the one-bend diagonal
(144.685, 102.345) to (150.86, 108.52) is accepted (`VectorCollisionChecker`,
0.15 mm: 0.1515 mm from the via, 0.2138 mm from `EN_C`) and the chain becomes
step, diagonal, step: the path `kct check` proposes. Board 02's routed
summary is unchanged by it (22, 80, 16, 317.94 with and without).

| Revision | Seed | Route exit | Nets | Connections | Native DRC err / warn / open | ERC | Nightly errors / warnings | Vias | Gate exit | Wall (s) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| guard + squared tap, `fe02da7e0` | 42 | 0 | 46/46 | 143/143 | 0 / 0 / 0 | 0 | 0 / 1 | 120 | 1 | 639.5 |
| + seam staircase | 42 | 0 | 46/46 | 143/143 | 0 / 0 / 0 | 0 | 0 / 0 | 120 | 0 | 596.9 |
| + seam staircase | 7 | 0 | 46/46 | 143/143 | 0 / 0 / 0 | 0 | 0 / 0 | 120 | 0 | 547.5 |
| + seam staircase | 1337 | 0 | 46/46 | 143/143 | 0 / 0 / 0 | 0 | 0 / 0 | 120 | 0 | 597.2 |

The three rows are whole public-gate runs
(`scripts/ci/board_05_unattended.py --seeds 42,7,1337`): generation, the
harness's `kct route`, its own preparation (fiducials, board ID, silkscreen
references) and every gate on the pinned toolchain. The three prepared boards
are byte-identical (SHA-256 `1906ff52…`), the prepared seed-42 board equals an
independent route plus `--grade-only` of the same tree, copper and label LVS
are clean, and no route log carries a wall-clock bound. **On that revision (`fe02da7e0` + the seam change, build 80, Linux
`loom-crew-1`) the mask-skipped nightly gate read 0 errors / 0 warnings on
every seed and exited 0. That result was not reproduced at the head of this
branch; see "Re-run at the branch head" below.**

On that same Linux revision, the full JLCPCB check (mask pass on, complete
coverage) on the seed-42 board reported 5 errors, 1 warning and 257 infos; against the `fe02da7e0` board the
only difference is the `nFAULT` staircase warning, which is gone. The five
mask errors (track entries at U2/13, J3/3, U3/7, RV1/2 and R4/2) and the `+5V`
weld-via warning at U2/16 are unchanged. The skip stays and no allowance was
added (operator ruling, option a).

Board 02 (`tests/router/test_board02_manufacturable_baseline.py`) moves under
the via guard, not under the seam: routing its gate command with only
`_resolve_route_mask_via_clearance` returning `None` measures the old pin
(22, 90, 20, 318.87) exactly, and the guard on at this tree measures
(22, 80, 16, 317.94) on seeds 42, 43 and 44. Five of the eight signal nets
re-route around refused via seats (`NODE_A` 8 to 4 vias, `NODE_B` 2 to 4,
`NODE_D` 2 to 0, `NODE_C` +2.061 mm, `LINE_A`'s seat moves; `LINE_B`, `LINE_C`
and `LINE_D` identical). Native DRC on the pinned image is 0 violations and
0 unconnected on both boards, 10/10 nets and 24/24 connections, and
`kct check --mfr jlcpcb-tier1` reports `mask_to_copper` errors 9 to 1 and
warnings 4 to 0 (31 to 26 warnings overall, none added). The pin follows the
guard; the note under `EXPECTED_LENGTH` carries the measurements.

The other from-scratch regression gates on the same tree, each run as its CI
job script (`scripts/ci/jobs/*.sh`, `KCT_KICAD_DOCKER=1`, seed 42):

| Gate | Result | Reading |
| --- | --- | --- |
| Board 06, `diffpair-routing-regression.sh` | exit 0 | DRC error count 0 (allowed 0), reach 21/21, the three diff-pair rules exercised, 0 identity-allowed, 0 unallowed; re-route 674.6 s |
| Board 07, `matchgroup-routing-regression.sh` | exit 0 | DRC error count 0 (allowed 0), reach 31/31, the match-group rule exercised, 0 identity-allowed, 0 unallowed |
| Board 03, `board-03-end-to-end.sh` | exit 1 | the recipe's preflight DRC fails on `mask_to_copper` 71 errors / 79 warnings / 314 infos (`Overall: FAIL`) |

Board 03's failure is main's, not this tree's: the `Board 03 End-to-End
(LVS-only)` job of main's CI run 46313082171 (head `bffc2e42f`) fails with the
same line, `mask_to_copper: 71 errors, 79 warnings, 314 infos`. The same run
also fails `Routed PCB DRC Check` and `Test (extended)`; both diff-pair and
match-group regression jobs pass there, as they do here.

#### Re-run at the branch head, 2026-11-30 UTC (maintainer measurement)

The maintainer re-ran `scripts/ci/board_05_unattended.py --seeds 42,7,1337`
on exactly `5a5c5a25c516d04d669bec6aa039f282902edc33` (the rotated-pad
correction merged with main), native router build 81, pinned KiCad 10.0.6, on
Apple silicon ([PR comment](https://github.com/2AMLogic/kicad-tools/pull/10997#issuecomment-7284725765),
[issue note](https://github.com/2AMLogic/kicad-tools/issues/9424#issuecomment-7284843475)).
Every seed produced the same 341 tracks and 106 vias, completed 46/46 nets and
143/143 connections, and passed native DRC, ERC and copper/label LVS, but
**the gate failed on every seed**: two 0.0899 mm physical copper gaps against
the 0.1016 mm minimum plus three sharp-corner warnings. The separate full-mask
check found seven errors and two warnings on all three outputs. A seed-42
control on the same host with only the rotated-pad change reversed (build 80)
produced identical geometry and identical findings, so the rotated-pad
correction is not the cause. The Linux 120-via, 0 / 0 result above did not
reproduce there; the source of the difference (host or platform, or the 100+
main commits between the two revisions) is not isolated. Issue #9424's
zero-error, zero-warning criterion remains open and needs a reproducing run
at the revision under review. The two 0.0899 mm `physical_copper_gap` errors
are a finding class this branch does not address.

### Entry joints inside their own pad's mask clearance, 2026-11-30 UTC (issue #9424)

Host `loom-crew-8` (shared, 1-minute load 9 to 13 across the three routes),
pinned kicad-cli 10.0.6 through `KCT_KICAD_DOCKER=1`, C++ router build 81
built in the measured checkout, `origin/main` @ `0bc1e923f` plus the change
below. The baseline is the same host and toolchain on `0bc1e923f` itself.

The baseline reproduces the Linux face the maintainer recorded at the branch
head: the mask-skipped gate exits 0 on seed 42 with 0 errors / 0 warnings
(46/46 nets, 143/143 connections, native DRC 0 / 0 / 0, ERC 0, copper and
label LVS clean, 120 vias, wall 291.7 s), the prepared board is byte for byte
the `1906ff52…` board of the seam-staircase section, no wall-clock bound fired,
and the full JLCPCB check reports **5 errors, 1 warning and 257 infos** with
complete coverage. All five errors are F.Cu track segments against openings of
their own net, and the commit journal dates every one of them to the trace
optimizer's `post` rewrite of a chain whose router path already carried one:
SENSE_IN (records 15 to 683; U2/13 and R4/2), PG_DELAY (16 to 685; U3/7),
HALL_A (41 to 757; J3/3) and SPEED (50 to 771; RV1/2).

Why the optimizer's mask-opening veto let them through. The veto declines a
rewrite only when the chain's `(segment, opening)` defect count *grows*
(`mask_opening_check`: `defects(candidate) <= defects(original)`), and each
router path already carried one at the pad it enters. HALL_A's router path
ended its horizontal leg 0.046 mm from the J3/3 opening and the shortcut moved
the defect to the long diagonal's end (0.0575 mm); SPEED's, SENSE_IN's and
PG_DELAY's paths parked the joint between the straight leg and the 45 degree
entry leg on or just outside the pad edge, and the optimizer kept the count.
The A* search has no mask term, so the shape is its own.

The five split by the two legs that close the chain:

* **`straight, 45 degrees, pad centre`** -- SPEED at RV1/2 (the vertical leg
  ends 0.834 mm from the wiper's centre, 0.0144 mm from the opening) and
  SENSE_IN at R4/2 (the vertical leg ends inside the roundrect's rounded
  corner, outside the true opening). The 45 degree leg is the entry; the
  straight leg's rounded end is copper beside the opening it does not enter.
* **`45 degrees, axis stub out of the pad`** -- PG_DELAY at U3/7 (the stub runs
  the pin's axis to its end face and the diagonal starts on the boundary, an
  own-pad entry that is not strictly inside), SENSE_IN at U2/13 (the same
  shape, the diagonal starting 0.04 mm past the end face) and HALL_A at J3/3
  (the diagonal ends 0.1575 mm short of the circle, a disjoint pass-through).

The change repairs the first arrangement only. For the closing legs the
optimizer backs the joint off along the straight leg by whole grid steps until
the 45 degree leg's end keeps the cited policy's warning tier (0.15 mm, plus
the construction budget) from the opening, translates the 45 degree leg with
it, and lays an axis-aligned stub of that length into the pad: a straight
entry at 90 degrees with an authored end strictly inside, which the rule
reports as `within_own_pad` info. Every turn stays 45 degrees and the chain is
no longer (the 45 degree leg is translated, not resized). The rewrite goes
through the same gates as any pass -- the chain's anchors, the net's own
copper, the clearance model and the mask veto -- and is kept only when the
chain carries strictly fewer defects than it does now. The veto's defect model
is now a `MaskOpeningGuard` the repair reads, so the two cannot disagree about
what a defect is. On this board the SPEED chain becomes (170.55, 126.0) to
(170.55, 129.37), (170.55, 129.37) to (169.96, 129.96) and (169.96, 129.96) to
(169.96, 131.0): a 1.04 mm stub (16 grid steps), the diagonal ending 0.22 mm
from the opening. The SENSE_IN chain becomes (132.92, 105.465) to (132.92,
112.5175), (132.92, 112.5175) to (132.4125, 113.025) and (132.4125, 113.025) to
(132.4125, 114.0): a 0.975 mm stub (15 steps), the diagonal ending 0.175 mm
from the opening. No other segment differs from the baseline board (361 to 363
segments).

| Revision | Seed | Route exit | Nets | Connections | Native DRC err / warn / open | ERC | Nightly errors / warnings | Vias | Gate exit | Wall (s) | Full JLCPCB err / warn / info |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `0bc1e923f` (base) | 42 | 0 | 46/46 | 143/143 | 0 / 0 / 0 | 0 | 0 / 0 | 120 | 0 | 291.7 | 5 / 1 / 257 |
| + entry stub | 42 | 0 | 46/46 | 143/143 | 0 / 0 / 0 | 0 | 0 / 0 | 120 | 0 | 299.0 | 3 / 1 / 257 |
| + entry stub | 7 | 0 | 46/46 | 143/143 | 0 / 0 / 0 | 0 | 0 / 0 | 120 | 0 | 283.3 | 3 / 1 / 257 |
| + entry stub | 1337 | 0 | 46/46 | 143/143 | 0 / 0 / 0 | 0 | 0 / 0 | 120 | 0 | 302.0 | 3 / 1 / 257 |

Whole public-gate runs (`scripts/ci/board_05_unattended.py --seeds 42`, then
`--seeds 7,1337`); the full JLCPCB column is `kct check --mfr jlcpcb` with the
mask pass on, run on each prepared seed-42 and seed-7 board (the three prepared
boards are byte-identical, SHA-256 `61f7670d…`, so seed 1337's is the same
bytes). No route log carries a wall-clock bound. Copper and label LVS are
clean on every seed. The SPEED at RV1/2 and SENSE_IN at R4/2 errors are gone;
no finding was added. The three that remain are the other arrangement -- the
track entries at U2/13, J3/3 and U3/7 -- with their measurements unchanged,
and the `+5V` weld-via warning at U2/16 stays. The skip stays and no allowance
was added (operator ruling, option a).

The other arrangement is not addressed here, and the obvious repair for it
does not fit the 45 degree discipline: lengthening the axis stub out of a
roundrect's end face moves the 45 degree leg's start with it, and reconnecting
that leg to its far end leaves a leg shorter than the track width (U2/13 needs
0.16 mm, HALL_A's connector would be 0.09 to 0.1 mm). That repair has to move
the leg's far end too, which is the router's own path.

Board 02 (`tests/router/test_board02_manufacturable_baseline.py`) is unchanged
by it: seeds 42, 43 and 44 still pin (22, 16, 317.94) with the repair on.

### A 45 degree leg beside its own pad's mask opening, 2026-12-01 UTC (issue #9424)

Host `loom-crew-2` (shared, 1-minute load 6 to 12 across the three routes),
pinned kicad-cli 10.0.6 through `KCT_KICAD_DOCKER=1`, C++ router build 81
built in the measured checkout, `origin/main` @ `076ba182a` plus the change
below (the two later commits on main, through `6a93a9df2`, touch only
`cpl_compare_cmd.py`). The baseline is the entry-stub section's rows, not
re-routed here.

This is the other arrangement that section left: `45 degrees, axis stub out
of the pad`. The chain's last leg is an axis-aligned stub whose authored end
lies strictly inside its own pad's opening, and the 45 degree leg before it
bends at the stub's end within the rule's reach of that opening -- copper
beside the opening the stub enters, which the rule reports as an error
(SENSE_IN at U2/13, PG_DELAY at U3/7, HALL_A at J3/3).

Why the entry stub does not fit it. Backing the joint off lengthens the
stub and moves the diagonal's start with it; reconnecting that diagonal to
its far end either leaves it, or the leg it meets, shorter than the track
width. So the repair moves the far end too. `pad_exit_slides`
(`optimizer/mask_entry.py`) reads the two legs at each end of a chain and,
for an end of that shape, offers the first of two rewrites that fits:

* a **slide** -- the joint backs off along the stub by whole grid steps
  until the diagonal's end keeps the cited policy's warning tier (0.15 mm,
  plus the construction budget) from the opening, and the diagonal moves
  onto the parallel line through the new joint. The axis leg beyond the
  diagonal keeps its line and changes length, or, when that would leave the
  diagonal shorter than its width, translates with it and the diagonal
  beyond it meets its translated line.
* a **swap** -- with no leg beyond the diagonal to slide against (a two-leg
  chain), the two legs change places: the stub leaves the diagonal's far
  end and the diagonal, translated, enters the pad at 45 degrees.

Every turn stays a multiple of 45 degrees, the chain's two ends stay where
they are and no leg ends up shorter than the track width. As with the entry
stub, only the copper a proposal adds goes through the clearance check, and
the rewrite is kept only through the optimizer's ordinary gates and only
when the chain carries strictly fewer defects than it does now.
`_seat_mask_entries` now chains the two generators and, after a proposal is
kept, offers the chain once more: SENSE_IN carries one defect at each end
(the R4/2 entry joint and the U2/13 leaving leg), and one pass now re-seats
both.

On the seed-42 board the three chains become (363 segments and 120 vias,
the counts the `61f7670d…` board carried; that board was not re-routed
here, so the per-segment diff against it is not measured):

* SENSE_IN at U2/13, a slide: (135.6375, 103.575) to (134.55, 103.575),
  (134.55, 103.575) to (132.92, 105.205), then the vertical leg at x = 132.92
  from y = 105.205 -- the joint backed off 4 grid steps (0.26 mm), the
  diagonal translated and the vertical leg grew by the same length.
* PG_DELAY at U3/7, a slide with the staircase translated: (163.7, 74.675)
  to (164.725, 74.675), (164.725, 74.675) to (165.03, 74.98), (165.03,
  74.98) to (165.03, 76.54), then (160.57, 81.0) -- the joint backed off 5
  steps (0.325 mm), the 0.305 mm diagonal and the vertical leg moved 0.325
  mm with it and the diagonal beyond grew.
* HALL_A at J3/3, a swap: (173.4125, 91.0) to (174.42, 91.0), (174.42, 91.0)
  to (178.5, 95.08) -- the diagonal now enters the circle at 45 degrees
  instead of ending 0.1575 mm short of it.

| Revision | Seed | Route exit | Nets | Connections | Native DRC err / warn / open | ERC | Nightly errors / warnings | Vias | Gate exit | Wall (s) | Full JLCPCB err / warn / info |
| --- | ---: | ---: | ---: | ---: | --- | --- | --- | ---: | ---: | ---: | --- |
| `0bc1e923f` + entry stub (PR #11151) | 42 | 0 | 46/46 | 143/143 | 0 / 0 / 0 | 0 | 0 / 0 | 120 | 0 | 299.0 | 3 / 1 / 257 |
| + leaving-leg slide | 42 | 0 | 46/46 | 143/143 | 0 / 0 / 0 | 0 | 0 / 0 | 120 | 0 | 506.0 | 0 / 1 / 257 |
| + leaving-leg slide | 7 | 0 | 46/46 | 143/143 | 0 / 0 / 0 | 0 | 0 / 0 | 120 | 0 | 465.9 | 0 / 1 / 257 |
| + leaving-leg slide | 1337 | 0 | 46/46 | 143/143 | 0 / 0 / 0 | 0 | 0 / 0 | 120 | 0 | 485.8 | 0 / 1 / 257 |

Whole public-gate runs (`scripts/ci/board_05_unattended.py --seeds 42`, then
`--seeds 7,1337`); the full JLCPCB column is `kct check --mfr jlcpcb` with the
mask pass on, run on each of the three prepared boards, which are byte
for byte the same file (SHA-256 `7dd2c58e…`). No route log carries a
wall-clock bound. Copper and label LVS are clean on every seed, and the full
checks all report complete mask coverage and zero waivers. The three track
errors are gone and none was added; the full check's one remaining finding,
and the only one on this Linux face, is the `+5V` weld via's `mask_to_copper`
warning at U2/16 (`same-net pass-through`; the via at (142.6, 103.58), size
0.6 mm, against the U2/16 opening, `actual_value` 0.150001 against the
0.09 mm clearance) -- a pour-weld via seat, not trace copper, and not
addressed here. The skip stays and no allowance was added (operator ruling,
option a).

Board 02 (`tests/router/test_board02_manufacturable_baseline.py`) moves
under the swap and is re-pinned: (22, 16, 317.94) to (22, 16, 319.01),
attributed by routing the test's command at the parent with only
`mask_entry.py` and `trace.py` reverted (317.94 exactly) and at the final
tree (319.01), with the one re-seat logged in the route's worker process.
It is NODE_B's two-leg chain from the (143.1, 86.9) junction to D7 pad 2:
the 0.9 mm diagonal to (142.2, 86.0) and the 0.7 mm stub into the pad
become the 0.7 mm leg to (142.4, 86.9) and a 0.9 mm diagonal into the pad.
That diagonal used to end on the same-net trunk (141.5, 86.0) to
(147.5, 86.0), whose reconcile squared the acute T-entry into a vertical;
it now ends in the pad itself, so the copper is 1.073 mm longer (81 to 82
segments). The 16 via positions and the other 21 routes are identical;
seeds 42, 43 and 44 agree. On the pinned image, native DRC reports 0
violations and 0 unconnected items on both boards, and `kct check --mfr
jlcpcb-tier1` reports `mask_to_copper` 0 errors / 0 warnings before and
after (one more own-pad-entry info, 52 to 53; 27 warnings overall either
way). The test's note under `EXPECTED_LENGTH` carries the measurements.

### The reserved site's ring, 2026-12-01 UTC (issue #9424)

Host `loom-crew-7` (shared, 1-minute load 4 to 20 across the runs), pinned
kicad-cli 10.0.6 through `KCT_KICAD_DOCKER=1`, C++ router build 81 built in
the measured checkout, `origin/main` @ `2738dc243` plus the changes below.

The one finding the Linux face carried after the leaving-leg slide is the
`+5V` via at (142.60, 103.58), 0.150001 mm from U2/16's opening. It is not
the A*'s own seat: a logging wrapper around the route child (the supervised
process `kct route --timeout` launches; patches in the parent never reach
it) shows the via is the **plane-via site reserved before signal routing**
(issue #6401). `reserve_router_plane_via_sites` planned U2.16's site at
(142.605, 103.58), the pad's clearance-halo edge, and the writer rounded it
to 142.60. The planner's same-net rule asked only that the via not sit on the
pad, and the A* via guard that accepted the site measured the cited policy's
advisory tier alone (0.15 mm): `kct check --mfr` examines every conductor
within that tier plus the plot's construction budget (0.010004 mm on this
board) of an opening, so the ring sat 1 um inside the reach.

Two source changes were unit-tested and measured here, and are not kept
(they re-negotiate the board; the ring is held at the weld instead, "The
weld's least step" below):

* the ring distance carries the construction budget and the writer's rounding
  guard (`router.via_clearance.same_net_pad_mask_ring_clearance`, 0.1751 mm
  on jlcpcb), read by both A* via guards; the trace optimizer's entry
  re-seat keeps the bare advisory tier (`_resolve_route_mask_advisory`);
* the reservation planner holds the same ring distance from the opening of
  every same-net outer-layer SMD pad (`PlaneViaSiteRules.own_pad_mask_clearance`),
  so the planned site and the A* guard agree.

Board 02 (`tests/router/test_board02_manufacturable_baseline.py`) keeps its
pin (22, 16, 319.01) under both changes; its seats are not in the moved band
(VM C1/1, 0.165 mm, is the only other ring inside 0.2 mm of an own-pad
opening on the base board).

| Revision | Seed | Route exit | Nets | Connections | Native DRC err / warn / open | ERC | Nightly errors / warnings | Vias | Gate exit | Wall (s) | Full JLCPCB err / warn / info |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `2738dc243` (base) | 42 | 0 | 46/46 | 143/143 | 0 / 0 / 0 | 0 | 0 / 0 | 120 | 0 | 347.8 | 0 / 1 / 257 |
| A* ring distance only | 42 | 0 | 46/46 | 143/143 | 0 / 0 / 0 | 0 | 1 / 5 | 114 | 1 | 720.2 | 5 / 9 / 263 |
| ring distance + planner | 42 | 0 | 46/46 | 143/143 | 0 / 0 / 0 | 0 | 0 / 1 | 114 | 1 | 1131.5 | 5 / 1 / 258 |

The base row is byte-identical to the leaving-leg slide's (`7dd2c58e…`). The
base board's one warning is the `+5V` U2/16 via; the other two rows are the
boards the **plane-site retry** wrote, and neither is a measurement of the
change alone: on both, the first attempt routed 46/46 nets and then the
oracle could not weld `GND` C2.2 (`no valid via location`; nearest obstacle
the `GND_SENSE` track on B.Cu), the route exited 3 and the retry -- a
wall-clock-bound chained completion pass, `sweep wall clock: live` --
produced a different board.

* A* ring distance only (0.1751 mm, and identically 0.1701 mm): the A*
  refused the site the planner had reserved, so the `+5V` escape and the
  reserved keep-out disagreed. The first attempt left `V3P3` to the oracle
  (44 links), and its own DRC carried a `RESET` detour, three `V3P3`
  fragments and 44-degree four-way junctions on `nFAULT` and `nTRIP` at
  U2.18 and U2.19. The retry board (`61810b53…`) keeps the `+5V` via at
  142.60 -- the weld placed it on the planner's reserved site, which the
  stitcher does not check against the opening -- so the U2/16 warning
  survives beside four new mask errors (U2/7, U2/13, U2/18, R4/1) and a
  0.094 mm `RESET` `physical_copper_gap`.
* Ring distance + planner: U2.16's site moves to (142.67, 103.58), ring
  0.22 mm from the opening, and the U2/16 warning is gone. The first
  attempt's oracle counts the base's 43 links, but its DRC strands `VM` U2.11
  and detours `RESET`; C2.2 fails the same way. The retry board
  (`19daa8bc…`) reads 0 / 1 nightly (the `RESET` detour) and five mask
  errors of its own (U3/7, U3/9, C11/2, C3/2, R8/1).

So the `+5V` U2.16 site cannot move the 0.02 mm the checker's reach needs
without the negotiation landing on a trajectory whose first attempt cannot
weld `GND` C2.2; that weld is the next increment's first target (the base
trajectory seats its via at (133.45, 99.07)), then the first attempt's own
findings. The skip stays and no allowance was added (operator ruling,
option a).

### The ring's least move, 2026-12-01 UTC (issue #9424)

Host `loom-crew-7` (shared, 1-minute load 4 to 13 across the runs), pinned
kicad-cli 10.0.6 through `KCT_KICAD_DOCKER=1`, C++ router build 81 built in
the measured checkout, `feature/issue-9424` at the commits named below.

**The coarse-move first attempt is deterministic, not a load artifact.**
`d6b946651` re-run twice with the post-negotiation sweep's per-net wall clock
raised to 180 s (a `sitecustomize` patch in the route child): the sweep ran
to its iteration cap, no `[deterministic-budget]` bound fired, and the
partial board was byte-identical to the 10 s run (SHA-256 `1d37c816…`,
284 segments, 69 vias). `VM` U2.11 stays stranded and `RESET` keeps its
26.47 mm detour, so both are that trajectory's own findings.

**`GND` C2.2 has no clean seat on that board.** The stitch's three ladders
refuse all 24 straight candidates, every dog-leg and extended escape and the
polar sampler (replayed from the exact `run_stitch` arguments captured in the
route child); the link router fails at the 0.5 mm class width and its
0.15 mm neck probe masks every landing within 0.35 mm of the pad (its via
mask buffers every pad, the served one included). An exhaustive 0.05 mm scan
of via seats east of the pad, judged by the stitch's own checks at 0.5 mm and
0.15 mm stub widths, leaves two populations:

* annulus-overlap seats at sheet (133.00 to 133.20, 98.95 to 99.25) -- the
  ring touching or overlapping the pad, the drill 0.1 mm outside it. The
  checker reads the written via (19.70, 39.00) as a `mask_to_copper`
  **overlap error** (exposed 0.0113 mm², opening `pad:C2/2`), so no
  via-search improvement can weld this pad cleanly;
* one 0.15 mm-ring seat at (133.40, 99.05), which the checker reads as the
  same `disjoint` warning the `+5V` via carried.

The `GND_SENSE` via (134.35, 99.61) and its track end (133.70, 99.61), with
`PHASE_A`'s corner at (133.63, 98.38), close the window; on the base
trajectory `GND_SENSE` approached from the other side and the link router
welded the pad at (133.45, 99.07). `C2` is a mixed two-terminal part whose
pour pad the reservation does not serve (#7573), so nothing keeps that
window for the weld: by design that is the plane-site retry's job.

The round-2 board of that attempt (42 welds and link routes kept) grades
**5 errors / 4 warnings** on the full check before the gate's prep:
`VM` connectivity 1, `mask_to_copper` errors at U3/7, U3/9, C11/2 and R8/1,
and `RESET` detour, `AREF` staircase, `board_id_missing`, `fiducials_missing`
warnings -- the first attempt's own findings on that trajectory.

**The least move.** `PlaneViaSiteRules.own_pad_mask_clearance` moved the
`+5V` U2.16 site a whole grid cell (0.065 mm) where the ring was short by
0.025 mm. `_SitePlanner._refine_own_pad_ring` now steps a candidate whose
every rule but the own-pad ring holds outward at the writer's 0.01 mm until
the ring holds (a neighbouring same-net pad keeps the whole-cell walk); the
refined seat must pass every rule and the escape-corridor guard at its own
position (`_seat`, `_place_seated`). One test in
`tests/router/test_plane_via_sites_mask_ring_9424.py`.

| Revision | Seed | Route exit | Nets | Connections | Native DRC err / warn / open | `kct check` err / warn | Vias | Wall (s) | First attempt |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| `2738dc243` (base) | 42 | 0 | 46/46 | 143/143 | 0 / 0 / 0 | 0 / 0 | 120 | 347.8 | full JLCPCB 0 / 1 / 257 (the `+5V` U2/16 warning) |
| `d6b946651` (whole-cell move) | 42 | 3 | 45/46 | 142/143 | 0 / 0 / 1 | -- | -- | ~600 | `VM` U2.11 stranded, `GND` C2.2 open, `RESET` detour, 4 mask errors |
| least move (this section) | 42 | 3 | 45/46 | 142/143 | 0 / 0 / 1 | 0 / 5 | 134 | 361 to 366 | `+5V` R6.1 open; 0 mask errors |

The whole-cell row is the run above (the gate was not re-run; its board
never reached the grading step). The least-move row is two whole-gate runs
(`scripts/ci/board_05_unattended.py --seeds 42`), byte-identical in face:
`VM` connects, `GND` C2.2 welds and no `mask_to_copper` finding remains,
but the oracle leaves `+5V` R6.1 open (`no legal 0.5 mm stub`, and the
necked stub would land beyond its 3.05 mm reach) and the route's own DRC
carries eight warnings before the gate's prep: a 55.79 mm `RESET` detour on
B.Cu (ratio 3.5), `GND`, `DRIVER_SLEEP` and `V3P3` staircases and a `V3P3`
`plane_split`. On that board `nFAULT` loops around R6.1 on three sides
(F.Cu at y 49.95 above, x 37.945 west, y 52.55 below) where the base went
diagonally from its via to R6.2; the base's seat (39.09, 52.20) now sits
0.05 mm from that loop. Board 02 keeps its pin (22, 16, 319.01) under the
least move (`tests/router/test_board02_manufacturable_baseline.py`).

**Not the repair:** serving the pour pad of every mixed two-terminal part in
the first reservation (the retry's rule, applied by a hook before the
route) reserves 47 sites instead of 25 and the negotiation leaves
`PHASE_A` 0/2 pads; gate exit 1. A union keep-out (the planned cell's disc
as well as the refined seat's, so no cell the #6401 seat closed opens) was
measured identical to the least move alone and is not kept.

So the `+5V` U2.16 ring cannot be cleared by moving the keep-out without
re-negotiating the board: two moves, two different pour pads of mixed
two-terminal parts left open (`GND` C2.2, then `+5V` R6.1), each boxed in
by legally routed signal copper. The least move was measured and is not
kept: the gate reads 0 errors / 5 warnings and 45/46 nets. The A* via
guard's and the planner's ring distances stay at the stock rule; the ring
is held at the weld instead ("The weld's least step" below). The skip
stays and no allowance was added (operator ruling, option a).

### The weld's least step, 2026-12-01 UTC (issue #9424)

Host `loom-crew-2` (shared, 1-minute load 10 to 42 across the runs), pinned
kicad-cli 10.0.6 through `KCT_KICAD_DOCKER=1`, C++ router build 81 built in
each measured checkout. The base row is `origin/main` @ `df0c9146f`; since
`2738dc243` its only router-area change is `current_paths.py`, and its
seed-42 board is byte-identical to the earlier base (SHA-256 `7dd2c58e…`).
The weld row is `feature/issue-9424` at the two commits below (`62707dcad`,
`95b20d1a1`).

**The finding's author is the weld.** `calculate_via_stub` tries the
reserved site first, as written, against every copper rule and never
against the served pad's own opening. On the base board the `+5V` U2.16
weld is the via at (142.60, 103.58) with one 0.15 mm neck stub from the pad
centre (141.36, 103.58); the opening (margin 0 on this board) ends at
x = 142.15, so the ring is 0.150 mm against a reach of 0.1601 mm. The only
copper within 1.3 mm of the stepped seat is the `DRIVER_SLEEP` via at
(143.58, 103.06), 0.48 mm edge to edge.

**The change.** The weld steps a reserved site whose ring is short outward
along the pad-to-site ray at the writer's 0.01 mm until the ring holds
`router.via_clearance.same_net_pad_mask_ring_clearance` of the cited
policy (0.1751 mm on jlcpcb: the advisory tier, the plot's construction
budget and the write guard), bounded at 0.1 mm of travel, and runs every
copper check on that seat; the historical offsets are held to the ring too,
and a step that blocked copper never falls back to the short seat. The
served pads' openings come through the checker's own resolver
(`_weld_pad_openings`) on their own channel, so the wide-entry guard's
sibling pools are not switched on. Nothing before the weld changes: the
keep-out the negotiation ran against is the base's.

| Revision | Seed | Route exit | Nets | Connections | Native DRC err / warn / open | ERC | `kct check` err / warn | Vias | Wall (s) | Gate exit | Full JLCPCB err / warn / info |
| --- | ---: | ---: | --- | --- | --- | ---: | --- | ---: | ---: | ---: | ---: |
| `df0c9146f` (base, mask skipped) | 42 | 0 | 46/46 | 143/143 | 0 / 0 / 0 | 0 | 0 / 0 | 120 | 696.7 | 0 | 0 / 1 / 257 (the `+5V` U2/16 warning) |
| weld's least step (mask skipped) | 42 | 0 | 46/46 | 143/143 | 0 / 0 / 0 | 0 | 0 / 0 | 120 | 598.1 | 0 | **0 / 0 / 257** |
| weld's least step, skip removed | 42 | 0 | 46/46 | 143/143 | 0 / 0 / 0 | 0 | **0 / 0** | 120 | 533.0 | 0 | the gate's own full check (0 / 0 / 257) |
| weld's least step, skip removed | 7 | 0 | 46/46 | 143/143 | 0 / 0 / 0 | 0 | **0 / 0** | 120 | 522.2 | 0 | the gate's own full check |
| weld's least step, skip removed | 1337 | 0 | 46/46 | 143/143 | 0 / 0 / 0 | 0 | **0 / 0** | 120 | 509.6 | 0 | the gate's own full check |

Both seed-42 boards carry 120 vias and 363 segments, identical as sets
except the `+5V` via (142.60 → 142.63, 103.58) and the end of its stub; the
footprints are unchanged, and the two pours that retreat around that via
are the only fills that differ. The oracle converged 43 → 0 links on both,
and every board on the weld rows -- seed 42 twice, then seeds 42, 7 and 1337
under the skip-free gate -- is byte-identical (SHA-256 `1ba388b3…`), as the
base's three were. Each route log carries the same four
`[deterministic-budget]` notice lines as the base's; no bound fired
otherwise. The mask pass's wall-time cost on this board, measured twice in
one process at 1-minute load 10 to 16: `kct check --mfr jlcpcb --skip
mask_to_copper` 16.3 s (0 / 0 / 27), the full check 55.8 s (0 / 0 / 257) --
+39.5 s; at load ~29 the full check took 87 to 91 s.

**The controls.** With the skip removed (`95b20d1a1`), `--grade-only` on
the base seed-42 board (`7dd2c58e…`) exits 1 -- `kct check --mfr jlcpcb
warnings: 1`, its report the same `mask_to_copper` disjoint warning at
`pad:U2/16` (0 / 1 / 257) -- and on the welded board exits 0 (0 / 0 / 257).
Board 02 keeps its pin (22, 16, 319.01)
(`tests/router/test_board02_manufacturable_baseline.py`, 7 passed).

### The Apple silicon board is the backend under fused multiply-add, 2026-12-02 UTC (issue #9424)

Host `loom-crew-2` (shared, 1-minute load 7 to 20 across the runs), pinned
kicad-cli 10.0.6 through `KCT_KICAD_DOCKER=1`. The contracted row is
`origin/main` @ `d60b5801b` (`#11405` merged) with only its `router_cpp`
rebuilt; the contract-off rows are the same tree with the change below.

**The two hosts route different boards because their C++ backends round
differently.** Apple clang on arm64 contracts multiply-adds by default
(`-ffp-contract=on`; FMA is baseline on arm64); gcc on baseline x86-64 has no
FMA to fuse. The backend's costs, guards and tie-breaks are `float`
(`std::sqrt(dx * dx + dy * dy)`, `c * local_x - s * local_y`), and one
rounding fewer per fused expression is enough to turn a tie or a threshold in
the A*. Rebuilding the same source on this host with `clang++-18 -O2 -mfma
-mavx2` (284 FMA instructions in the module; the gcc build has none) and
running the public gate gives the Apple silicon board **byte for byte**:
SHA-256 `63079811…`, the board recorded in #11405's hold comment, 106 vias,
`kct check` 2 / 3. Everything else the route runs on both hosts -- Python,
shapely, numpy and the three libm calls the backend makes -- therefore agrees
on this board; contraction is the whole of the difference (#3822, board 05).

| Build | Seed | Route exit | Nets | Connections | Native DRC err / warn / open | ERC | `kct check` err / warn | Vias | Wall (s) | Gate exit | Prepared board |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| gcc 13 `-O2`, x86-64 (the `#11405` row above) | 42 | 0 | 46/46 | 143/143 | 0 / 0 / 0 | 0 | 0 / 0 | 120 | 533.0 | 0 | `1ba388b3…` |
| clang 18 `-O2 -mfma -mavx2`, contraction on | 42 | 0 | 46/46 | 143/143 | 0 / 0 / 0 | 0 | **2 / 3** | 106 | 291.5 | 1 | **`63079811…`** |
| clang 18 `-O2 -mfma -mavx2 -ffp-contract=off` | 42 | 0 | 46/46 | 143/143 | 0 / 0 / 0 | 0 | 0 / 0 | 120 | 486.7 | 0 | `1ba388b3…` |
| same | 7 | 0 | 46/46 | 143/143 | 0 / 0 / 0 | 0 | 0 / 0 | 120 | 422.3 | 0 | `1ba388b3…` |
| same | 1337 | 0 | 46/46 | 143/143 | 0 / 0 / 0 | 0 | 0 / 0 | 120 | 402.8 | 0 | `1ba388b3…` |

The contracted board carries exactly the Apple silicon findings:
`mask_to_copper` errors at `pad:U3/9` and `pad:C3/2` (a `GND` segment
passing through its own pad's opening, 0.0080 and 0.2169 mm² exposed) and
`sharp_trace_corner` warnings on `DRIVER_SLEEP` (F.Cu, 45.6 degrees, 4-way
junction at (142.675, 102.93)), `nFAULT` (F.Cu, 45.0 degrees, 3-way, (153.98,
104.555)) and `RESET` (F.Cu, 45.0 degrees, 3-way, (160.1, 94.815)). That one
run had the post-negotiation sweep's wall clock live (the `Post-negotiation
sweep bound` line of its log); its board still came out byte-identical to the
Apple silicon one, so no bound moved it. No contract-off row reached a bound,
and each carries the same four `[deterministic-budget]` notice lines as the
gcc row.

**The change.** `src/kicad_tools/router/cpp/CMakeLists.txt` compiles the
module with `-O2 -ffp-contract=off`, and the backend is build 82
(`types.hpp` and `_REQUIRED_CPP_BUILD_VERSION`): a contraction-built v81
`.so` is refused as stale and rebuilt, and a route cache keyed on the build
version does not serve the contracted board. On x86-64 gcc the flag changes
no instruction -- the v81 and v82 modules disassemble identically but for the
two immediates that encode the build number -- so the CI and Linux rows above
stand. On this host's clang, which can fuse, the module drops from 284 FMA
instructions to none and routes the gcc board byte for byte on all three
seeds.

**Left as found.** The five findings on the contracted trajectory are rule
gaps on that board, and `clang++ -mfma -mavx2` without the flag reproduces it
on x86-64; no supported build produces it now. `--grade-only` on that
contracted seed-42 board, under the contract-off backend, still exits 1 --
`kct check --mfr jlcpcb errors: 2`, `warnings: 3` -- so the gate reads the
board as failing whichever backend grades it. `placement_cpp` and `drc_cpp`
still compile with their compiler's default contraction.

**Not run.** Apple silicon itself: that the three seeds pass there rests on
the contracted build reproducing that host's board byte for byte and the flag
removing every fused instruction from that build, not on a run on the host.

### Reroutable signal pads retain their clearance, 2026-12-02 UTC (issue #11461)

The last green nightly run routed 46/46 nets on all three seeds. The next
run left U2.16 open on +5V. On the first parent of #11425, the planner
reserved U2.16 at (142.605, 103.580) mm. The merge moved it to
(142.475, 103.580) mm by treating a neighbouring signal pad's clearance
as reroutable copper. The generated input had 42 routable nets and no
existing tracks. A second site at U2.20 moved inward by the same 0.130 mm.
[Green hosted run](https://github.com/2AMLogic/kicad-tools/actions/runs/46506427403) · [Failing hosted run](https://github.com/2AMLogic/kicad-tools/actions/runs/46813207639)

I ran the unchanged unattended harness on Apple silicon with the pinned
KiCad 10.0.6 container. Columns show native DRC errors, warnings and
unconnected items, followed by strict manufacturing errors and warnings.

| Router revision | Seed | Nets | Connections | DRC | Strict check | Copper LVS | Vias | Route seconds |
| --- | ---: | --- | --- | --- | --- | --- | ---: | ---: |
| First parent `3dcfd849f2f4`, native 82 | 42 | 46/46 | 143/143 | 0/0/0 | 0/0 | clean | 120 | 181.8 |
| First bad merge `e1f616d3436c`, native 82 | 42 | 45/46 | 142/143 | 0/0/1 | 3/3 | open | 127 | 284.5 |
| Fixed static blockage mask, native 83 | 42 | 46/46 | 143/143 | 0/0/0 | 0/0 | clean | 120 | 198.2 |
| Same fix | 7 | 46/46 | 143/143 | 0/0/0 | 0/0 | clean | 120 | 175.3 |
| Same fix | 1337 | 46/46 | 143/143 | 0/0/0 | 0/0 | clean | 120 | 176.9 |

The fix uses the grid's snapshot of fixed obstacles taken before its first
route mark. All three fixed boards had zero ERC findings, clean label LVS
and the same SHA-256 as the first parent's seed 42,
`1ba388b3db1b2c09a80bd80445c0b8a06eee4c9339ddd4f5b3c0b692e2725625`.
The original Board 03 ARMC route also passed its parity, gap, LVS and
geometry gates with the fix. [Measurements](https://github.com/2AMLogic/kicad-tools/issues/11461#issuecomment-7355984683)
