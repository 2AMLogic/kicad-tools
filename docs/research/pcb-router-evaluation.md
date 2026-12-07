# pcb-router vs kicad-tools: comparison and benchmark (#11649)

[embeddedci-com/pcb-router](https://github.com/embeddedci-com/pcb-router)
("pcb-router") is an Apache-2.0 Python package, first published on 2026-12-07
as alpha `0.1.0a1`, that routes a KiCad 10 board from one JSON intent file
(`route.json`). It overlaps us in three places: the router, the MCP server and
the agent loop. This note compares its techniques with ours, runs both tools on
its own BGA example and on one of our demo boards under one `kicad-cli`
referee, and records one outcome per finding.

This is research only. pcb-router is not vendored, not a dependency and not
wired into CI, and no router, MCP or placement code changes with this document.

**Date**: 2026-12-07. **Method**: pcb-router's source was read in a clone of
its repository at the commit below and run from that clone in a throwaway venv;
kicad-tools code was read in a worktree at `c255b6883`. Every number is from
the two boards named under "Head to head", run on this host. pcb-router's own
figures are quoted as theirs and were not reproduced: its example took 80
minutes here at two workers, where its README reports about 15 on 14 cores.

## Pinned versions

| Item | Value |
|---|---|
| pcb-router | `32920a4c600458a4b2d858a7d3d7abead222e152` (2026-12-07, `pyproject` version 0.1.0a1, four commits after tag `v0.1.0a1`), installed from that commit into a throwaway venv |
| Search kernels | numba (`pcb-router --version`: `0.1.0a1 (search kernels: numba)`); the optional Rust kernels were not installed |
| pcb-router Python env | CPython 3.12.3, numpy 2.5.5, scipy 1.18.1, shapely 2.2.0, numba 0.68.1, mcp 1.30.0 |
| Board I/O | KiCad's own Python: `/usr/bin/python3` importing `pcbnew` 10.0.8 |
| kicad-tools | `c255b6883` (`kct` 0.32.0) |
| C++ backend | built (router 1.0.0, build 84) |
| Referee | `kicad-cli pcb drc --format json --severity-all --refill-zones`, kicad-cli 10.0.8, on every board including the unrouted input |
| Copper figures | `pcbnew` from KiCad's own Python: summed `PCB_TRACK` lengths, via count |
| Host | Intel Xeon Platinum 8488C, shared AWS dispatch worker, load average 17 to 23 on 16 hardware threads throughout (other sweeps) |

Two consequences for reading the table below:

- **Wall time is weak evidence on this host.** Both tools ran while the load
  average was above the hardware thread count, and pcb-router ran with
  `--jobs 2` where its README figures come from 14 cores. Read every wall time
  below as an order of magnitude.
- **The referee is not CI's pinned image.** 10.0.8 is the host's kicad-cli,
  not the 10.0.6 image committed native evidence must use. Nothing here is
  committed evidence; both tools were judged by the same binary.

Citations use `path:function` at these commits. pcb-router paths are relative
to its repository root; ours are relative to this repository.

## What pcb-router is

One command, `pcb-router run route.json`, compiles the intent config into a
fixed chain of stages (`pcbroute/config.py:compile_config`):

1. **planes**: the BGA power balls go to their planes, with the fan-out kept
   free for the signal balls.
2. **local**: short nets (an LED and its resistor, a pull-up beside its part)
   before the buses and fan-outs take every way out.
3. **one stage per bus**, on the preferred layers, inside a soft corridor.
4. **fanout_<ref>** for every BGA that needs it.
5. **finish rounds**: what KiCad still reports unconnected, up to
   `finish.rounds` (default 3), each round kept only if KiCad's own DRC
   accepts it.

Each stage is a negotiated-congestion grid search
(`pcbroute/router.py:Router.run`, a PathFinder loop like our default
strategy), run as several scenarios in parallel worker processes that differ
in seed and in how the flexible pins were first assigned. The best scenario by
`pcbroute/stage.py:score` (failed nets, then later-stage nets this result
walls in, then overlaps, vias, length) is committed as copper for the next
stage. Nothing is written to the input board; the result is a new board in the
output folder, `report.md`, `assign.json` (the pin map) and a PNG per open net.

It uses KiCad's own Python (`pcbnew`) to read and write boards and `kicad-cli`
to check them, so it requires KiCad 10. We read and write `.kicad_pcb` with our
own parser.

## Capability gap

### 1. FPGA pin swaps to untangle a bus: a gap with no open tracker

**pcb-router.** A `parts.<ref>.flexible` group names the pins of one part that
may trade nets: a regex over the pins' *function names* (a bundled pin-name
library for AMD Xilinx, Lattice iCE40 and ECP5, Intel MAX 10, Efinix Trion and
Cologne Chip GateMate), the nets that may move, pins that stay `fixed`, and an
`allow` map that limits a net to pins whose function matches (clock nets only on
MRCC or SRCC pins in the example).

- `pcbroute/pins.py:SwapGroup.init` makes the first assignment with
  `scipy.optimize.linear_sum_assignment` on the distance from each net's
  target to each slot's escape point (so the straight lines to the far BGA
  start out crossing-free), or randomly.
- During the search, `pcbroute/stage.py:run_scenario` swaps the pins of two
  conflicting nets of one group and moves a hot net to one of the four nearest
  free slots, with a probability that anneals to zero. A slot's pad leaves the
  model and reopens for the net assigned to it.
- `assign.json` is the new pin map. `pcb-router sync` carries it into the
  schematic and the XDC, with the routed board and rules, after a DRC /
  schematic-parity / ERC check against the project as it was, backing up first
  and refusing while KiCad has the project open.

**Ours.** Nothing implements it. `src/kicad_tools/router/routing_plan_relief.py`
emits a `swap_pins` relief entry that is "a deferred stub, never evaluated
(#5511)", and `src/kicad_tools/router/bundle_crossings.py` already reports
`min_pin_swaps`, the inversion count a bus needs at the minimum. The Specctra
export skips it (`src/kicad_tools/export/ses.py`: "pin swap ... is not
supported").

**What matters.** On the example pcb-router moved all 20 bus nets to other
balls of bank 34 (`assign.json` against the input board). Without swaps the
same bus has to cross itself on the way out of the BGA. The head-to-head below
is kct's first BGA data point, but what the lack of swaps costs on its own is
not measured there: #11656 confounds it.

### 2. A two-BGA bus as straight, parallel, crossing-free inner-layer lines: a gap in one respect

**pcb-router.** The bus stage (`pcbroute/config.py:compile_config`, "one stage
per bus") gets the bus layers at cost 1.0 and every other signal layer at 1.2
(inner) or 1.5 (outer), `vias: none` by default (the escape vias at the BGAs do
not count), a soft corridor (the convex hull of both parts' pads plus 2 mm)
with a cost outside it, and two seeds at 300 passes. "Parallel and
crossing-free" is not a separate planner: it is the pin assignment above, no
vias in the bus, the corridor cost and the negotiated search.

**Ours.** `kct route` has `--bus-routing`, `--bus-mode {parallel,stacked,bundled}`
and `--bus-spacing`, and the crossing model already exists
(`src/kicad_tools/router/bundle_river.py:compute_facing_row_inversions`,
`--monotone-certificate-order`), both opt-in. What we lack is the other half:
a way to change the pin order when the bus cannot be crossing-free as wired.
That is finding 1.

### 3. Finish rounds gated on KiCad's own DRC: a gap in scope

**pcb-router.** After the stages, each finish round routes "what KiCad still
reports unconnected", applies the copper to the working board and runs
`kicad-cli pcb drc --severity-all --refill-zones` on it.

- **Attribution.** `pcbroute/drc.py:attribute` matches every violation's items
  to the copper the tool wrote (a geometric match against the apply record) and
  splits the report into `ours` (by stage) and `pre-existing`. A dangling end
  of our copper on a net that is still open is counted as an `open_end`, not as
  a violation: it is a partial route the next round continues.
- **Never worse.** `pcbroute/__main__.py:round_better` keeps a round only when
  the real unconnected count drops (or stays and a zone-to-zone piece joins, or
  the violations drop). Otherwise the board before the round stays the result
  and the rounds stop. `plain_pass` then routes alone the nets that route
  alone, and `cleanup` drops duplicates and dangling ends, each kept only when
  nothing got worse.
- **Checkpoint** (`finish_state.json`) after every round, keyed by a
  fingerprint of board, project, compiled config and code, with `--resume`.

**Ours.** The same oracle exists for pour nets only:
`src/kicad_tools/router/oracle_completion.py:run_oracle_completion` routes the
links `kicad-cli` reports unconnected on GND and VCC pours, up to
`--oracle-rounds`. For signal nets, `--complete` routes the links our own
connectivity checker reports open and writes a `--complete-report`, and
`--lint-gate` lints the board before and after with `kct check` and
`detect-mistakes` and fails the route on new error findings. No step applies a
round's copper, asks `kicad-cli`, and reverts the round when the answer is
worse.

**What matters.** Their gate is the one we already trust for pours, applied to
everything, with a revert. We have the oracle and the report; the missing piece
is the round loop with a never-worse revert for signal nets.

### 4. Per-net "why is this still open": a gap in method

**pcb-router.** `pcbroute/diagnose.py:diagnose` tries each open net again, in
order of what it removes: alone on the final board (`congestion`), with loose
copper ignored (`copper`, naming the nets in the way), with small parts ignored
(`parts`, naming the references). If none works the net is `enclosed`. Power
pads get the first step that fails on the way to the plane: `no plane`,
`plane too far`, `blocked` (by what), `no route`, `congestion`. Each net gets a
PNG (`explain_net`, `stage_image`) and the troubleshooting resource maps each
reason to the config keys to try.

**Ours.** `src/kicad_tools/router/stuck_classifier.py` labels a stuck net
`ESCAPE_BLOCKED`, `CONGESTION_SATURATED`, `PLACEMENT_BOUND` or `BUDGET_STARVED`
"by geometry alone -- no route is attempted", and
`src/kicad_tools/router/failure_analysis.py:RootCauseAnalyzer` names blockers.
The MCP server has `get_unrouted_nets` with difficulty estimates and
recommendations.

**What matters.** Their diagnosis is a search under relaxation, so the blocker
it names is one that a route actually hit; ours is a geometric neighbourhood
test. Ours is cheaper and theirs is more specific.

### 5. `decap_check`: no gap, a different pairing

pcb-router's `pcbroute/decap.py:check` finds the decoupling caps by reference
and pad nets, takes the IC power pins' types from the schematic, and pairs each
cap with the nearest power pin of its supply on its own schematic sheet. It
reports the straight distance and the copper path, flags small caps past 3 mm
and bulk caps past 8 mm, a cap sitting at another net's pin of the same part,
and, per power pin, the nearest cap of its net. It is a read-only MCP tool and
a section of every run's report.

Our `src/kicad_tools/validate/rules/bypass_distance.py` measures the distance
from each cap to the supply pin *its schematic designates*, through `kct
check`, `kct detect-mistakes` and the `detect_mistakes` MCP tool. Its
docstring records why nearest-pin pairing reported a swapped placement as fine
on a shared rail; pcb-router's same-sheet preference and its mirror check
address the same case from the other side. Ours is the stricter association;
theirs is the better packaging for an agent that moved parts (the skill says
to run it after every placement change).

### 6. `straighten`: no gap

pcb-router's `pcbroute/straighten.py:plan` turns each run of track between
pads, vias and branches into the fewest 0/45/90 degree pieces that pass its
exact clearance check, and KiCad's DRC puts back every net that got worse. Our
`src/kicad_tools/router/optimizer/algorithms.py` has `merge_collinear`,
`eliminate_zigzags`, `compress_staircase`, `pull_tight_pass` and
`straighten_pad_entry_pass`, run inside `kct route` and standalone as
`kct optimize-traces` (with `--drc-aware`). Same idea, both places.

### 7. Board edits on a copy, logged: a gap

**pcb-router.** The MCP tools `rip_drc`, `move_part`, `swap_footprint`,
`swap_pin`, `add_via` and `add_track` each write a **new** board file.
`pcbroute/boardedit.py:check_paths` refuses an output equal to the input and a
board KiCad has open (its `~board.kicad_pcb.lck`), and `pcbroute/boardedit.py:_record`
appends one JSON line per edit to `board-changes.jsonl` next to the board
written: time, command, input, output, arguments, result. `viaspot` (free via
spots for a net in a box, with neck-down and rule-area clearances) and `near`
(what is in a box on every layer) are the read-only helpers the skill uses
before an edit.

**Ours.** `probe_items` checks a batch of proposed copper without writing and
`apply_items_checked` writes it atomically after a `.bak` backup, refusing a
board that changed on disk since it was read. The write is in place. Placement
sessions (`start_session`, `apply_move`, `create_checkpoint`, `rollback_session`)
are query-before-commit and in memory. `src/kicad_tools/mcp/observability.py`
keeps a bounded in-process ring buffer of tool calls and says so: "no
file/JSONL persistence". There is no durable record of which tool wrote what
to which board.

### 8. Background runs with status: a gap

**pcb-router.** `run` returns at once and starts `pcb-router run` as a child
process with a new session; `run_status` reports the state, the current stage,
KiCad's unconnected count after each round (parsed from the log), elapsed time
and the last log lines; `cancel_run` signals the process group; `list_runs`
lists them. One run per config at a time.

**Ours.** The MCP server routes one net per call (`route_net`,
`route_net_auto`); a whole-board route exists only as the `kct route` CLI. An
agent using `kct mcp` cannot start a route that takes minutes and come back for
it.

### 9. Reproducibility and per-stage caching: a gap in one respect

**pcb-router.** `pcbroute/__main__.py:reproducible` restarts the run once with
`PYTHONHASHSEED=0`, so set iteration order and every tie it breaks are the same
on every machine. A stage's result is reused only when a chained fingerprint
(board, project file, compiled config minus stages, code hash, and every
earlier stage) is unchanged, so editing the finish rounds does not redo the
bus. `--stages` reruns named stages. Their README still says "runs differ a
little"; we did not test that.

**Ours.** `kct route` has `--seed`, `--deterministic-budget`,
`--deterministic-rescue`, and copper checkpoints (`--checkpoint`,
`--checkpoint-interval`, `--resume`). Nothing caches a finished stage against
its inputs.

### 10. BGA escape: no gap in kind, a measured defect in ours

Both tools escape BGAs: theirs with `pcbroute/pins.py:Escapes` (via-in-pad or
diagonal dog-bone, per part, with a free escape spot kept for the signal balls
while the power balls go to their planes), ours with
`src/kicad_tools/router/escape.py:EscapeRouter` (ring-based, outer ring first)
plus `fine_pitch_escape.py` and the opt-in `escape_flow.py`. What differs is
everything around it: pin order (finding 1) and the round gate (finding 3).
On their 0.8 mm BGA our escape copper shorts neighbouring balls (#11656,
below).

## Head to head

Two boards, each routed by both tools from the same unrouted input and judged
by the same `kicad-cli` with zones refilled. "New" counts findings the unrouted
input did not have; anything already on the input is left out.

### Their example: an FPGA and a converter

`examples/fpga-adc/board.kicad_pcb` (commit above): 8 copper layers, U1 a
324-ball 0.8 mm Artix-7 BGA, U2 a 144-ball BGA, a 20-net bus between them, 31
routable nets, 158 unconnected items and nothing routed. The unrouted input
already has 303 findings that no router caused: 199 `silk_over_copper`, 63
`silk_overlap`, 23 `isolated_copper`, 18 `starved_thermal`.

- **pcb-router** ran with the shipped `route.json`: the bus on In2 and In5,
  bank 34 of U1 free to swap with clock nets held to clock-capable pins,
  via-in-pad on U1, three finish rounds. `pcb-router run route.json --jobs 2`.
- **kct** ran with default flags on the project with the `+*` pattern replaced
  (#11655): `kct route board.kicad_pcb -o routed.kicad_pcb --timeout 1800`.

| fpga-adc | unrouted | pcb-router | `kct route` |
|---|---:|---:|---:|
| exit code | | 0 | 4 |
| wall time | | 4799 s | 1725 s |
| unconnected items | 158 | 1 | 130 |
| new errors | 0 | no copper error; `starved_thermal` 18 to 22 | 13 `shorting_items`, 13 `solder_mask_bridge`, 5 `hole_clearance` |
| new warnings | 0 | 0 | 7 `track_dangling`, 8 `via_dangling` |
| nets complete (own count) | | | 6 of 31 (16 partial) |
| track length | 0 | 1293.9 mm | 245.2 mm |
| segments / vias | 0 | 1069 / 241 | 88 / 17 |
| pins swapped | | 20 | not supported |

pcb-router's unconnected count went 158, 37 after its stages, 28 after
finish round 1, 7 after round 2, 5 after round 3, 1 after its cleanup. The
longest single stage was `fanout_U1` (1775 s); the two long finish rounds took
999 s and 905 s. Its own report calls every violation left "already on the
board"; by the before-and-after count here, four `starved_thermal` are new
(they were 36 and 37 on the boards after the stages and after round 1).

**Reading it.** The example is a poor test of `kct route` as a router and a
good test of where it breaks:

- **The shorts are ours**, all 31 at U1 between an escape stub or via and the
  ball beside it, in a board `kct route` then saved with exit code 4. Its own
  post-route short check said so (`ERROR: 11 short(s)`). Filed as #11656.
- **28 nets left the C++ pathfinder for the pure-Python A\*** at least once
  (35 times `no path (C++ A* open set exhausted)`, 13 times `all via candidates
  blocked by stored-via geometry`), the path the log calls "typically 10-100x
  slower". `Stall relief rescue resolved 2/25 net(s) (837.0s)`.
- **The default layer ladder stops at 6 layers on an 8-layer board**
  (`--max-layers=6 is below the PCB's declared copper count (8)`, issue
  #2916); copper landed on F.Cu, B.Cu and In2.Cu.
- **kct does not swap pins.** pcb-router moved all 20 bus nets to other balls
  of bank 34 and ran the bus on In2 and In5 (390 and 463 mm of its 1294 mm).
  What our completion would be with a fixed escape and the same freedom is
  not measured.
- **pcb-router's 80 minutes here are not its figure.** Its README says about
  15 minutes on 14 cores for 2 unconnected; this run had two workers on a
  host at load 17 to 23, and reached 1.

### Our board 04: STM32 dev board

`boards/04-stm32-devboard/output/stm32_devboard.kicad_pcb`: 2 layers, 17
footprints (the densest an LQFP-48), 9 routable signal nets, 43 unconnected
items, and no zones in the input (the route step creates the pours).

- **pcb-router** ran with the config `pcb-router plan` wrote, unedited: no
  buses, `fanout: auto`, `via: [0.35, 0.2]`, three finish rounds. `detect`
  printed nothing, there being no BGA.
- **kct** ran with default flags.

| board 04 | unrouted | pcb-router | `kct route` |
|---|---:|---:|---:|
| exit code | | 0 | 0 |
| wall time | | 847 s | 46 s |
| unconnected items | 43 | 19 | 0 |
| new errors | 0 | 27: 9 vias each `via_diameter`, `drill_out_of_range`, `annular_width` | 0 |
| new warnings | 0 | 0 | 15 `track_dangling` |
| track length | 0 | 252.6 mm | 266.9 mm |
| segments / vias | 0 | 126 / 9 | 150 / 48 |

**Reading it.** Board 04 is outside pcb-router's design centre, in two ways a
user would hit on a two-layer board with pours:

- **Power nets are never routed as signals.** "Power nets are never routed as
  signals: they get plane vias" (`pcbroute/docs/config.md`). The input has no
  zones, so the 19 items left are 12 GND pads and 7 +3.3V pads, diagnosed
  `plane: no plane` ("add the plane in KiCad, or a zone with `zones`"). `kct
  route` created three pours and closed the pour links with its own KiCad
  oracle (`18 -> 0 unconnected pour link(s)`).
- **The starter config pins the wrong via.** `plan` wrote `via: [0.35, 0.2]`
  where the project's Default netclass via is 0.6 / 0.3 mm, and all nine vias
  fail KiCad's via rules in every round. Its own exact check reported
  `0 violations` at every step, and its report does count the 27 as the
  router's own. A config without the `via` key takes the project's via.

Its copper is leaner, 9 vias and 252.6 mm against our 48 and 266.9 mm, but it
also left 19 items open, so that is not a like-for-like saving. What it does
better here is the per-round report, a readable account of each net it closed.
The 15 dangling-stub warnings on our side are escape stubs kct left on
`unconnected-(U2-...)` pads; the committed reference board for 04 measures
214.4 mm, 97 segments, 32 vias and no dangling warning, so the stubs are a
property of the bare run.

**Still not measured:** the dense boards (05, 07); pcb-router's `straighten`,
`sync`, its Rust kernels, and `diagnose` on a hand-edited board; whether "runs
are reproducible" holds.

## Agent-loop design: what would make our loop better

pcb-router's `route-board` skill and MCP surface are built around one loop:
facts (`detect`, `plan`), intent (`write_config`, refused while it has
errors), run in the background, read why each net is open, change the config
*or a copy of the board*, run again. The router underneath is the same family
as ours; the loop is where it is ahead. In the order of what each would buy
`kct mcp`:

1. **A whole-board route as a background job.** `run` returns at once;
   `run_status` says which stage, KiCad's unconnected count after each round
   and how long; `cancel_run` stops it. Our MCP server routes one net per
   call, so an agent on `kct mcp` cannot use the strong path, `kct route`,
   at all. The largest gap, and the one the others depend on.
2. **A never-worse gate on every applied round.** They apply a round's copper,
   ask `kicad-cli`, and keep it only when the unconnected count drops with no
   copper violation rising; a checkpoint after each round makes the loop cheap
   to resume. We have the oracle for pours (`--oracle-rounds`) and a
   post-route short check that reports, but nothing that refuses to save a
   board worse than the one before. #11656 is a route that did.
3. **A per-net reason from a search, with a picture.** Their diagnosis
   re-routes each open net alone, then without loose copper, then without
   small parts, and names what had to go for it to pass. Our
   `stuck_classifier` decides by geometry and says no route is attempted. A
   reason that names the nets to rip is what an agent can act on.
4. **Board edits that cannot lose the original.** Every edit writes a new
   file, refuses a board KiCad has open, and appends to `board-changes.jsonl`.
   Our `apply_items_checked` is atomic and backed up, but in place, and the
   MCP call history is an in-memory ring buffer.
5. **Intent as a checked file next to the board.** `plan` drafts `route.json`
   from what it recognises, `write_config` refuses it while `check` reports an
   error, and the fingerprint chain reuses a stage until its inputs change.
   Our route intent is CLI flags, so a stage is never reused between an
   agent's runs (only copper, through `--resume`) and there is nowhere to say
   which pins may move.

## Outcomes

One per finding, as the issue asked. A follow-up is filed at `loom:triage`
only for a gap reproduced or measured here (the Curator's scope rule); the
rest say why not.

| Finding | Outcome |
|---|---|
| BGA escape stubs and vias short neighbouring balls; 6 of 31 nets; 28 nets on the Python fallback | **Filed: #11656.** Reproduced on their example: 13 `shorting_items` in a saved board. |
| A project netclass pattern `+*` aborts the whole route | **Filed: #11655.** Reproduced on their example. |
| 1. FPGA pin swaps | No issue now. The gap is real and untracked (#5511, the epic that owned it, is closed and `swap_pins` is still a deferred stub), but the only board that would measure it is confounded by #11656. Re-measure on their example once that lands; if kct then completes the bus without swaps only at a cost pcb-router avoids, file. |
| 2. A two-BGA bus without crossings | No action. Same measurement as 1; our bus flags (`--bus-routing`, `--bundle-river-planner`) are unmeasured on a BGA. |
| 3. DRC-gated rounds with a never-worse revert | No separate issue. The reproduced harm is #11656; whether the fix is escape placement, a gate that refuses to save a worse board, or both belongs to it. |
| 4. Per-net explanation by re-routing under relaxation | No action. Established by reading only. Take the three-relaxation order from this note when the explanation tool is next worked on. |
| 5. `decap_check` | No action. `bypass_distance` keeps the schematic's own cap-to-pin association, the stricter pairing; their same-sheet nearest-pin rule is a fallback worth remembering for a board without it. |
| 6. `straighten` | No action. `kct optimize-traces` is the same tool. |
| 7. Board edits on a copy, logged | No action. Established by reading only; the `.bak` and the on-disk-change refusal cover the data-loss half. |
| 8. Background runs with status | No action here. The largest gap for the agent loop, but established by reading only; the first thing to build when whole-board routing comes to `kct mcp`. |
| 9. Reproducibility and per-stage caching | No action. `PYTHONHASHSEED=0` is worth a look the next time a nondeterminism is reported; a stage cache only pays once item 8 exists. |
| pcb-router as an external step | No action. Licence and process shape allow it (Apache-2.0, an external process exchanging files), but it is a one-day alpha that needs KiCad 10 with its Python, and on our board it left both pour nets open and wrote vias that fail the project's rules. Registry verdict `benchmarked`; re-evaluate on a release past alpha or when a BGA board joins the fleet. |

## Licence decision

pcb-router is Apache-2.0. The registry's standing decision is
`permissive-ideas-only` ([`../ecosystem.md`](../ecosystem.md)): one-way
compatible in principle, but this tree stays uniformly MIT. No code, board
file or asset was copied into this repository. pcb-router was read (its licence
permits that) and run as an external process from a throwaway venv, deleted
after the measurements. Its example board is not committed here (registry rule
1: never vendor a board file).
