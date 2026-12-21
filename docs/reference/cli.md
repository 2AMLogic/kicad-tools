# CLI Reference

Complete reference for the `kct` (kicad-tools) command-line interface.

---

## Global Options

```bash
kct [--help] [--version] [--verbose] [-q] [--units {mm,mils}] <command> [options]
```

| Option | Description |
|--------|-------------|
| `--help`, `-h` | Show help message |
| `--version` | Show version number |
| `--verbose` | Show full stack traces on errors |
| `--quiet`, `-q` | Suppress progress output (for scripting) |
| `--units {mm,mils}` | Unit system for output; overrides config and env var |

---

## Commands Overview

| Category | Command | Description |
|----------|---------|-------------|
| **Analysis** | `symbols` | List and query schematic symbols |
| | `nets` | Trace and analyze nets |
| | `netlist` | Netlist analysis and comparison tools |
| | `sch` | Schematic analysis tools |
| | `pcb` | PCB query tools |
| **Validation** | `erc` | ERC validation and analysis |
| | `drc` | Parse DRC reports with manufacturer rules |
| | `check` | Pure Python DRC (no kicad-cli) |
| | `creepage` | HV creepage/clearance census (surface-path distance) |
| | `finished-width` | Screen nominal and maximum finished track widths for physical and voltage-dependent spacing, and re-resolve declared current paths across finished widths |
| | `creepage-export-rules` | Export voltage-domain netclasses + pairwise HV clearance rules so kicad-cli DRC enforces creepage |
| | `creepage-coverage` | Coverage preflight for a grouped creepage review of a board revision: changed-copper nets and the changed-net/peer pairs a `--pair-groups` selection never requests |
| | `converter-isolation` | Check a fitted converter’s input-to-output working-voltage evidence against its declared circuit stress |
| | `transient-pair-stress` | Time-aligned max \|dV\| per net pair from a CSV transient capture, with the witness row beside the independent range bound |
| | `transient-device-stress` | Simultaneous per-MOSFET Vds × Id peak, quadrant-separated terminal energy, power spans and optional single-pulse SOA witnesses from a CSV transient capture |
| | `creepage-compare` | Diff two saved `kct creepage --format json` reports of a board revision: resolved, newly failing and worsened pairs per metric, with before/after layers and witness items |
| | `transient-rearm-check` | Check a time-aligned transient capture for a fresh command edge on each channel after every fault re-arm (edge ordering, not level sampling) |
| | `validate` | Validation tools (schematic-to-PCB sync) |
| | `validate-footprints` | Validate footprints for pad spacing issues |
| | `net-status` | Report net connectivity status for a PCB |
| | `constraints` | Constraint conflict detection and management |
| | `detect-mistakes` | Detect common PCB design mistakes |
| **Repair** | `fix-drc` | Automated DRC violation repair (clearance + drill + mask-copper + copper-gap + redundant-copper + acute-branch) |
| | `fix-erc` | Automated ERC violation repair (PWR_FLAG + no-connect) |
| | `fix-vias` | Fix vias to meet manufacturer specifications |
| | `fix-silkscreen` | Repair silk widths and text heights. After routing, `--clip-to-pads` trims lines near pads and `--clip-to-holes` clips graphics off drilled holes. `--all` combines width, text, pad and drilled-pad repairs with reference placement. Its JSON `rules_covered` lists the repair scope. Use `kct check <board> --only silkscreen` for a full silk check. |
| | `place-silk-refs` | Move readable reference designators to clear silk/pad/drill/edge collisions; `--over-holes` moves only those over a drilled hole |
| | `fix-footprints` | Fix footprint pad spacing issues |
| | `repair-clearance` | Repair clearance violations by nudging traces |
| | `repair-plane-split` | Rejoin a pour that signal tracks cut into several pieces by moving a span to the other outer layer, re-anchoring a run on its through-hole pad, relocating a layer-change via, or sliding a pair member's launch along its own track |
| | `pipeline` | End-to-end repair pipeline for existing PCBs |
| | `sync` | Reconcile schematic and PCB references |
| **Manufacturing** | `bom` | Generate bill of materials |
| | `mfr` | Manufacturer tools and rules |
| | `audit` | Manufacturing readiness audit (ERC, DRC, connectivity) |
| | `export` | Generate a complete manufacturing package (BOM, CPL, Gerbers) |
| | `cpl-fit` | Check delivered CPL rotations against part-specific catalog terminals and identified X2 copper flashes (#11521) |
| | `cpl-compare` | Compare a board's CPL rotations with a previous assembly package: which retained placements changed, and whether the part or only its correction moved (#11163) |
| | `panel` | Create manufacturing panels from board PCBs |
| | `estimate` | Manufacturing cost estimation |
| | `impedance` | Transmission line impedance calculations |
| | `ipc` | Interact with a running KiCad instance via IPC API (KiCad 9.0+) |
| | `fleet` | Fleet-wide PCB status and operations |
| | `readiness` | Run the manufacturing-readiness gates and write hash-bound `output/readiness.json` |
| | `stitch` | Add via stitching to power planes |
| | `build` | Build from spec to manufacturable design |
| | `create-pcb` | Create a PCB from a KiCad schematic |
| | `init` | Initialize a project with manufacturer design rules |
| | `spec` | Project specification (`.kct`) management — incl. `spec decide`, the append-only **human** design-decision log |
| | `clean` | Clean up old/orphaned files from KiCad projects |
| **Libraries** | `lib` | Symbol and footprint library tools |
| | `footprint` | Footprint generation and tools |
| | `footprint check-fit` | Check through-hole leads, mounting holes, pitch and SMD lands against a selected fabrication order |
| | `footprint promote` | Promote repeated edited footprint instances into a project-local library and rebind schematic + PCB (#10903) |
| | `parts` | LCSC parts lookup and search |
| | `datasheet` | Datasheet search and PDF parsing |
| **PCB Operations** | `route` | Autoroute a PCB |
| | `route-auto` | Route a net with smart strategy selection |
| | `probe` | Check a batch of proposed tracks/vias/arcs against a board; write nothing (#9590) |
| | `apply` | Apply proposed copper `--checked`: probe first, write only if all pass (#9590) |
| | `retune-lengths` | Length-tune selected match groups / diff pairs on an already-routed PCB |
| | `zones` | Add copper pour zones |
| | `placement` | Detect and fix placement conflicts |
| | `optimize-placement` | CMA-ES placement optimizer (anchor-aware) |
| | `optimize-traces` | Optimize PCB traces |
| | `optim` | Placement / routing figure-of-merit tools |
| **AI Integration** | `reason` | LLM-driven PCB layout reasoning |
| | `mcp` | MCP server for AI agent integration |
| | `decisions` | Query **machine**-recorded placement/routing rationale (read-only; distinct from `spec decide`) |
| | `explain` | Explain design rules and DRC violations |
| | `suggest` | Part suggestions and recommendations |
| **Advanced Analysis** | `analyze` | PCB analysis (congestion, thermal, signal integrity) |
| | `board-metrics` | Emit a normalized `board.json` per board |
| | `benchmark` | Run routing benchmarks and regression tests |
| | `bench` | Run external DeepPCB-comparable board benchmarks (`bench external`; report schema in [benchmark-external-report-schema.md](../benchmark-external-report-schema.md)) |
| | `calibrate` | Calibrate routing performance settings |
| **Reporting** | `render` | Render per-board 2D SVGs + 3D PNGs |
| | `screenshot` | Capture a PNG of a KiCad board or schematic |
| | `board-view` | Board images for a routing question: net highlight, ratsnest, mm axes |
| | `report` | Generate a Markdown design report |
| **Utilities** | `config` | View/manage configuration |
| | `interactive` | Launch interactive REPL mode |
| | `run` | Run a Python script with the kicad-tools interpreter |
| | `build-native` | Build the C++ router backend (10-100x faster routing) |
| | `doctor` | Diagnose kicad-tools installation health (version-record drift + environment preflight) |
| | `ecosystem` | Where kicad-tools sits among related projects (verdicts, license reuse rights, our evaluation notes) |
| | `skills` | Install the packaged `kct` agent skills into a project or user skills directory |
| | `agent-guide` | Print the harness-neutral primer for agents using `kct` (workflow, JSON contract, sign-off, harness setup, pitfalls) |

---

## Analysis Commands

### `analyze stack-fit`

Measure the mechanical gap across one cavity between two populated boards.
Use one specification per facing pair in a three-board stack.

```bash
kct analyze stack-fit tests/fixtures/stack_fit/spec.json
kct analyze stack-fit assembly.json --format json --output gaps.json
```

The version 1 JSON spec takes a positive `face_to_face_mm`, `board_a` at
assembly Z = 0 and `board_b` at Z = `face_to_face_mm`. Each board needs a
`pcb` path and a `facing_surface`. Paths in the spec resolve relative to the
spec file. Portable STEP references resolve relative to their PCB.

| Board option | Meaning |
|---|---|
| `label` | Name used in the report. Defaults to `board_a` or `board_b`. |
| `transform.origin_mm` | Pivot in KiCad sheet coordinates. Subtract it and negate sheet Y to obtain right-handed XY in mm. |
| `transform.flip_axis` | `none`, or a physical half-turn about `x` or `y`. A must flip for B.Cu facing, B must flip for F.Cu facing. The other two face assignments require `none`. |
| `transform.rotate_deg`, `translate_mm` | After the flip, rotate counterclockwise about assembly +Z and then translate in assembly XY. All offsets and rotations default to zero. |
| `board_thickness_mm` | Overrides the PCB general thickness. With no general thickness, the check uses the stackup total, then 1.6 mm with a report note. |

**Components.** The check uses visible, project-relative STEP solids on
populated footprints. For an opposite-side through-hole part it measures only
the geometry extending past the laminate. Each supported solid contributes its
clipped convex XY envelope and its maximum protrusion. Circular and elliptical
edges are tessellated in XY. Concavities can give conservative overlaps.
Unreadable geometry, including unsupported curves or instanced STEP parts,
appears in the coverage report.

A board's `envelopes` array overrides the STEP measurement on the applicable
face. Set an entry's `mode` to `"supplement"` to measure its envelope alongside
the STEP solids. Select sites by `references` (an array) or `lib_id`. Give each entry a
`shape` of `circle` with `radius_mm`, `rect` with `size_mm: [width, height]`,
or `polygon` with ordered `points_mm` relative to the center. The default
center is the footprint origin. `center_mm` takes a footprint-local XY offset
in the PCB's pad coordinate frame or `"pad_center"` for the centroid of the
placed pads. Multiple applicable envelopes can describe different features.
`projection_mm` measures outward from the facing copper. Alternatively use
`body_height_mm` from the component seating plane or `tail_depth_mm` measured
from that plane through the board. Only tail depth exceeding board thickness
enters the opposite cavity.

**Formed wires.** Each board accepts a `wires` array. Give a wire a `name`,
ordered `samples: [[x,y,z], ...]` or a `csv` path, and one of `radius_mm`,
`diameter_mm` or `gauge_awg` (−3 for 4/0 through 40). `allowance_mm` adds solder and
forming clearance to the bare radius. Each consecutive pair of samples
contributes an XY capsule at its own maximum projection.

| Sample convention | Coordinate datum |
|---|---|
| `frame: "sheet_xy_z"` (default) | Absolute KiCad sheet XY, Z outward from the named facing surface. |
| `frame: "board_3d"` | XY relative to the board outline origin, +Y up. Z = 0 on F.Cu, positive toward the front, B.Cu at minus board thickness. |
| Rev E CSV header `board_x_mm,board_y_mm,depth_below_back_mm` | XY follows the selected frame. Depth always measures outward from physical B.Cu, before any assembly flip. The declared radius and allowance are applied separately. |

Generic CSVs accept case-insensitive `x,y,z` headers in any order with
additional columns, or headerless numeric triples.

**Reinforcement wires.** Set the board's `fitted_centerline_export` to JSON
from `kct pcb reinforce --fitted-centerline --format json`. When omitted,
the check recovers installed spans from the PCB, reinforcement sidecar and
current-path declarations. In `wires`, use an entry such as
`{"net":"VOUT","projection_mm":3.0,"allowance_mm":0.3}` to bound each
installed span on that net. Here `projection_mm` is the outer installed
height before the additional allowance. XY uses the exported bare diameter
unless a size is supplied. Proposed spans are excluded.

**Reading the result.** Version 1 JSON reports one row per overlapping
reference pair, taking the smallest gap over its solids or wire segments.
Each row names both boards, references and kinds, a witness `xy_mm`, each
face's projection and the remaining `gap_mm`. Rows are sorted smallest
gap first. Negative values indicate envelope interference. Check
`coverage.missing_models` and `coverage.unbounded_leads` when coverage is
`incomplete`. Valid analyses exit 0, including incomplete coverage or
interference. Invalid input exits 1.

The [worked fixture](../../tests/fixtures/stack_fit/spec.json) gives a
0.05 mm gap between the outlet and C33. Changing the bank's flip axis to
`y` gives 0.38 mm between R6 and C1.

### `symbols`

List and query schematic symbols.

```bash
kct symbols <schematic> [options]
```

| Option | Description |
|--------|-------------|
| `--format {table,json,csv}` | Output format (default: table) |
| `--filter PATTERN` | Filter by reference pattern (e.g., "R*") |
| `--lib LIB_ID` | Filter by library ID |
| `--verbose`, `-v` | Show additional details |

**Examples:**
```bash
kct symbols project.kicad_sch
kct symbols project.kicad_sch --format json
kct symbols project.kicad_sch --filter "C*"  # All capacitors
```

---

### `nets`

Trace and analyze nets in a schematic.

```bash
kct nets <schematic> [options]
```

| Option | Description |
|--------|-------------|
| `--format {table,json}` | Output format (default: table) |
| `--net NAME` | Show only specified net |
| `--stats` | Show net statistics |

**Examples:**
```bash
kct nets project.kicad_sch
kct nets project.kicad_sch --net VCC
kct nets project.kicad_sch --stats --format json
```

---

### `sch`

Schematic analysis subcommands.

```bash
kct sch <subcommand> <schematic> [options]
```

| Subcommand | Description |
|------------|-------------|
| `summary` | Show schematic summary |
| `info` | Show symbol details |
| `labels` | List all labels |
| `wires` | List wire segments |
| `hierarchy` | Show sheet hierarchy |
| `validate` | Validate schematic structure |
| `pins` | Show symbol pin positions |
| `decoupling` | Show the supply pin designated by each schematic bypass capacitor |
| `connections` | Check pin connections using library positions |
| `unconnected` | Find unconnected pins and issues |
| `tidy` | Autoplace Reference/Value fields (headless; `--refs`, `--threshold`, `--dry-run`, cosmetic-only) |

Run `kct sch decoupling project.kicad_sch --format json` on the root schematic
to inspect the capacitor, sheet, net, target pin, and the reason for each
association. A derived association looks for a supply pin within 25.4 mm on
the same sheet and electrical net. Pins on the same drawn wire group take
priority. Among equally connected candidates the closest drawn pin wins.
Equal distances and missing local targets appear as `unassociated`.

To designate a pin explicitly, set the custom symbol field `KCT_Decouples`
on the **capacitor instance** in its `.kicad_sch` file. Set its value to the
annotated target reference and **pin number**, for example `U2.14`. A valid
same-net designation can cross sheets or exceed the drawing distance and
appears as `overridden`. An unresolved or wrong-net designation appears as
`unassociated` with the original value in the reason.

The JSON output also names the IC **ground** pin each cap returns to
(`ground_net`, `return_pin`, `return_source`, `return_reason`; issue #11307).
Without an override it is `derived` from the designated IC's power-typed pins
on the cap's ground net, and only when exactly one remains; several candidates
appear as `ambiguous` rather than guessing the nearest ground pad. Set the
custom symbol field `KCT_Decouples_Return` on the capacitor instance to
`REF.PAD` (for example `U3.2`) to name it explicitly: it must be a pin of the
designated IC on the cap's ground net, otherwise the row is `unassociated`
with the value in `return_reason`. `kct check --bypass-max-return-length MM`
enforces a maximum length on the routed copper return to that pin.

**Examples:**
```bash
kct sch summary project.kicad_sch
kct sch hierarchy project.kicad_sch --format json
kct sch unconnected project.kicad_sch
```

#### `sch validate`

```bash
kct sch validate <schematic> [options]
```

| Option | Description |
|--------|-------------|
| `--format` | Output format (`text` or `json`) |
| `--lib-path` | Directory of `.kicad_sym` files used as a fallback for symbols missing from the schematic's embedded `lib_symbols` (embedded symbols stay authoritative); repeatable |
| `--strict` | Exit 1 on any warning (errors and checks not run already exit 1) |
| `--quiet`, `-q` | Only show errors |
| `--skip` | Skip a validation check category (e.g. `swd_routing`, `i2c_pullups`); repeatable |

Exit codes: `0` pass; `1` errors, a requested check that did not run, warnings
with `--strict`, or the tool could not run. `--format json` carries top-level
`verdict` (`pass`|`fail`|`incomplete`) and `exit_code` (#7230). See
[Sign-off exit codes](#sign-off-exit-codes).

---

### `pcb`

PCB query subcommands.

```bash
kct pcb <subcommand> <pcb_file> [options]
```

| Subcommand | Description |
|------------|-------------|
| `summary`, `footprints`, `nets`, `traces`, `stackup`, `zones` | Query the board (run `kct pcb --help` for the full subcommand list) |
| `move-footprint`, `remove-footprint` | Modify footprints by reference designator |
| `move-via` | Move one via (`--at X Y` / `--net` / `--uuid`, then `--to` / `--by`) and drag attached trace endpoints; `--check` refuses a move that adds a clearance violation |
| `add-zone` | Add a copper pour zone |
| `add-3d-models` | Patch missing `(model ...)` refs; `--refresh` rewrites existing refs through the current tier chain (see [LCSC 3D models guide](../guides/lcsc-3d-models.md)) |
| `model-audit` | Classify every footprint's 3D model coverage (`resolved`, `embedded`, `dangling`, `no_ref`, `unresolved_var`, `hidden_only`, `lcsc_cache_miss`, `lcsc_content_changed`, `placeholder`, `exempt`); `--env host\|pinned`, `--model-dir DIR`, `--format json`. A report: exits 0 regardless of coverage (see [3D model coverage](../guides/lcsc-3d-models.md#3d-model-coverage-audit)) |
| `diff` | Geometric diff of two boards: which tracks, vias, pads, zones and outline changed (see below) |
| `reinforce` | Place same-net PTH buttress-wire anchors on a routed net: by default two per single-layer wire leg, at its ends (see below) |
| `protective-bond` | Check a declared pad pair for copper continuity and dependence on individual plated barrels |
| `prune` | Remove redundant copper (branches, loops) and snap off-centre ends onto same-net via/pad centres; with a current-paths sidecar it also breaks declared loops so `reinforce` can anchor the run (see below) |

**`move-footprint --map` and the `side` key.** A batch entry takes `x`, `y`,
optional `rotation` and optional `"side": "front" | "back"`. A part not already
on the requested side is flipped first (the same transform as `pcb-modify flip`,
about the footprint anchor), then `x`/`y`/`rotation` are applied; the board is
loaded and saved once. A part already on that side is not touched, an entry
without `side` never flips, and any other value (or a footprint on a
non-`F.*`/`B.*` layer) is rejected before anything is changed. `--dry-run` and
`--format json` report `old_side` / `new_side` / `side_changed` per reference.
`--drag-endpoints` is skipped (with a warning) for a footprint whose side
changes, as for a rotation change.

`rotation` is the **stored KiCad footprint angle written after the flip**, which
is what KiCad's Properties dialog shows for the back-side part. It is not an
angle as seen from the front. The flip mirrors about the footprint anchor, not
the part's centre. With an explicit `rotation` the pads land at the same board
coordinates that stored angle gives on the front; with `rotation` omitted the
flip rewrites the stored angle `theta -> 180 - theta`, which mirrors the pads
about the anchor. For a two-pad through-hole part whose anchor is pad 1
(pad 2 at local `+7.62, 0`) moved to `(50, 40)`:

```bash
# D1: anchor = pad 1, pad 2 at local (7.62, 0); currently on F.Cu at angle 0.
# rotation omitted -> flip rewrites the angle to 180: pad 1 at (50, 40),
# pad 2 at (42.38, 40), mirrored about the anchor
kct pcb move-footprint board.kicad_pcb --map '{"D1": {"x": 50, "y": 40, "side": "back"}}'
# rotation 0 -> pad 1 at (50, 40), pad 2 at (57.62, 40), the same pad layout as on the front
kct pcb move-footprint board.kicad_pcb --map '{"D1": {"x": 50, "y": 40, "rotation": 0, "side": "back"}}'
```

Confirm a polarised part by reading pad positions back in Python:
`PCB.load("board.kicad_pcb").get_pad_position("D1", "2")` returns the pad's
board-relative coordinate (`kct pcb footprints --format json` reports the pad
count and the footprint anchor, not each pad position).

**`add-zone` output-path behavior:** `-o`/`--output` is optional and
**defaults to overwriting the input in place** — consistent with `zones add`,
`zones fill`, and `optimize-placement`. Because each in-place `add-zone` reads
its own prior output, chaining `pcb add-zone` calls against one file
accumulates zones instead of silently discarding earlier ones. Pass an
explicit `-o <path>` to write a side file and leave the input untouched.

| Option | Description |
|--------|-------------|
| `-o`, `--output PATH` | Output PCB (default: overwrite input) |

**Examples:**
```bash
kct pcb footprints board.kicad_pcb
kct pcb traces board.kicad_pcb --layer F.Cu
kct pcb add-zone board.kicad_pcb --net GND --layer B.Cu     # modifies board.kicad_pcb in place
kct pcb add-zone board.kicad_pcb --net +3.3V --layer In2.Cu # accumulates onto the GND zone
kct pcb add-zone board.kicad_pcb --net GND --layer B.Cu -o with_zones.kicad_pcb  # side file
```

#### `kct pcb protective-bond`

Declare the board, net and two physical pads on the command line. For example,
to check the protective-earth bond from the source connector to the controller,
run

```bash
kct pcb protective-bond bench.kicad_pcb --net /PE --source J13.1 --sink J1.1 --format json
```

Each `REF.PAD` must identify a unique physical pad on the named net. A plated
terminal can be contacted on any of its copper lands. The check follows
same-net tracks, arcs, pad lands and stored zone fills, and tests each barrel
by severing only its layer transfer. Same-layer contacts through its lands
survive the cut. Refill the board first if its stored fills are out of date.

| Report field | Meaning |
|---|---|
| `continuity` | `connected`, `open`, or `unverified` with a reason, for example an ambiguous pad, missing fill or unsupported land geometry. |
| `topology` | For a connected pair, `single_layer` lists the continuous faces in `single_layer_routes`. `series_barrel` identifies every barrel whose loss opens this bond. `parallel_transfers` means a transfer is required and the pair survives each individual barrel cut. |
| `series_barrels` | Via or plated pad, sheet-absolute hole centre in mm, spanned layers, nominal drill dimensions and land dimensions per layer. |
| `fault_current_withstand` | Always `unverified`. A continuity result supplies no fault waveform or protection data. |

The command defaults to text output. It exits 0 for a connected pair,
including one with a series barrel, and exits 1 for an open or unverified
pair. It reads the board without editing it and runs independently of default
DRC and current-path declarations.

#### `kct pcb diff OLD NEW`

Compares two boards item by item: segments, arcs, vias, footprints, pads
(keyed `<ref>/<pad>`), zone outlines, zone fills (one item per zone) and
board graphics. It answers "which nets and layers did this route change?".

```bash
kct pcb diff origin/main:boards/05-bldc-motor-controller/output/bldc_controller_routed.kicad_pcb \
    boards/05-bldc-motor-controller/output/bldc_controller_routed.kicad_pcb
kct pcb diff old.kicad_pcb new.kicad_pcb --net GND --layer B.Cu --format json
kct pcb diff old.kicad_pcb new.kicad_pcb --svg diff.svg
```

Footprints and pads pair **by reference** (`R1`, `R1/2`): a reference is
stable and meaningful, so same-reference items are `changed` when anything
about them differs, a vanished reference is `removed` and a new one `added`.
Two identical parts that trade places therefore report both as `changed`
rather than pairing with each other. A reference that repeats (shield pads
`J1/SH`, NPTH pads `J1/`, footprints sharing `REF**`) carries no more than
"one of these", so inside that group equal-content items pair first as
`unchanged`, the rest pair in file order as `changed`, and the surplus is
`removed`/`added`: reordering duplicates reports nothing, and deleting one
reports exactly that one. Copper, zones and graphics carry only
uuids, and those match in three passes:

1. **Content.** Items with identical normalised content are `unchanged`,
   whatever their uuids. Nets are compared by name, coordinates are
   rounded to 1 nm and zone outlines ignore their start vertex and winding
   direction, so regenerated uuids, re-indentation and float reformatting
   report nothing. Among identical duplicates, a same-uuid partner is
   preferred, so deleting one of two duplicate segments names the uuid that
   actually disappeared.
2. **Identity.** Leftovers with the same uuid, kind and net are `changed`.
   The net guard matters because seeded routes number uuids by position.
3. **Remainder.** The rest is `removed` or `added`. An item that both moved
   and got a new uuid reports as one removed plus one added.

A moved pad marks only that pad as changed, not its footprint.

| Option | Description |
|--------|-------------|
| `OLD`, `NEW` | A `.kicad_pcb` path, or `REV:path` (same loader as `kct check --diff`) |
| `--format text\|json` | Text summary (default) or key-sorted JSON on stdout |
| `--net NAME` | Report only this net (repeatable) |
| `--layer LAYER` | Report only items touching this layer (repeatable; a via matches every layer in its span) |
| `--svg OUT.svg` | Write an overlay: removed red (old geometry of a changed item dashed), added green, changed amber, everything else dimmed |

Filters apply after matching, so they never change how items pair; `--net`
and `--layer` combine with AND. The JSON document has `old`, `new`,
`filters`, `summary`, `by_kind`, `by_net`, `by_layer` (each a
`{removed, added, changed, unchanged}` count) and `items`: the non-unchanged
entries with `status`, `kind`, `key`, `net`, `layer`, `before` and `after`
(`before` is null for added items, `after` for removed ones).

Exit codes: `0` nothing differs (after filters), `2` something does, `1` a side
could not be resolved or loaded. A CI step can therefore assert "this PR must
not touch board X's copper".

#### `kct pcb reinforce BOARD --net NET`

Post-route buttress-wire reinforcement (#4218, #8741). The intended build: a
hand-bent solid-core wire (default 16 AWG) is laid along a high-current trace
and soldered to that trace along its whole length, held by **exactly two
anchor holes, one at each end of the wire**. One wire stays on one copper
layer, so a path that changes layer is two wires.

```bash
kct pcb reinforce board.kicad_pcb --net VBUS                        # ends mode (default)
kct pcb reinforce board.kicad_pcb --net VBUS --current-paths current_paths.json
kct pcb reinforce board.kicad_pcb --net VBUS --end-offset 2.0 --dry-run --format json
kct pcb reinforce board.kicad_pcb --net VBUS --anchor-mode spaced --spacing 15
kct pcb reinforce board.kicad_pcb --net VBUS --min-wire-length 0   # no 15 mm minimum
kct pcb reinforce board.kicad_pcb --net VBUS --strategy auto        # copy short legs, wire long ones
```

Two placement modes:

- **`--anchor-mode ends`** (default, #8742) splits the net's copper into
  *legs*: a run on one copper layer with no junction inside it, one wire each.
  Every anchored leg gets exactly two anchors, one near each end, none in
  between. Each anchor's pad edge sits at least `--end-offset` mm (default
  1.0) clear, in straight-line distance, of the same-net copper the leg ends
  on: a component pad (its real shape and rotation) or via that the end of
  its track overlaps, even when the track centreline stops just short of it,
  or, for a branch, the whole trunk (every trunk segment, not just the piece at
  the junction). If the leg bends soon after leaving that copper, the
  anchor moves further inward until the clearance holds. A free end measures
  from the track end. Both anchors are decided together: a leg with no room
  for two (too short, or folding back so the two would overlap) is reported
  `too_short` and gets none, never one or three. A Y
  junction becomes a `trunk` (the longest through-path, two end anchors) and
  a `branch` (one anchor at its free end, one beside the trunk); loops and
  higher-degree junctions are reported `unhandled`, not guessed.
  With `--current-paths`, every leg of every resolved, reinforcement-eligible
  path is anchored, on whichever copper layers the path uses (one leg per
  layer). Without it, one layer is processed per call (`--layer`, else the
  layer with the most routed length), only the longest leg unless
  `--all-runs`, and copper on other layers is reported as unhandled.
  A refused end anchor is nudged inward along the leg only, by at most
  2 mm, and never past the other anchor; otherwise it is listed under
  `refused` with the rule that refused it (including `hole_to_hole` /
  `anchor_spacing` against another leg's anchor, and `anchor_courtyard`
  when the end hole plus fillet clearance would sit in a courtyard on
  either side -- the `wire_run_courtyard_overlap` end-hole test, naming the
  footprint in `obstacle_footprint`) and the leg is
  `partial` (one anchor, the other rule-refused) or `unanchored`. One
  anchor can't hold a two-ended wire, so treat `partial` as a placement to
  fix.
- **`--anchor-mode spaced`** keeps the pre-#8742 row of anchors at both run
  ends and every `--spacing` mm (default 15) along the run. `--spacing` is
  ignored, with a warning, in `ends` mode.

**Minimum wire length (#8915).** `--min-wire-length MM` defaults to **15.0** in
`ends` mode: a wire needs a through-hole at each end, and each hole needs both
outer layers and the inner planes clear, so the two rarely fit on a shorter
link. A leg below the minimum is reported `unanchored`, with a reason naming
the minimum, and gets no anchors, no solder-mask opening and no wire-list
entry. `--min-wire-length 0` restores the pre-#8915 behaviour (every leg is a
candidate). `--min-run-length` is an accepted alias for the same value; when
both are given the larger wins. `--anchor-mode spaced` has **no** default
minimum, so its output is unchanged, but a value given on either flag still
applies to it. `--format json` reports `min_wire_length_mm` (what was asked
for, null when neither flag was given) and `min_wire_length_effective_mm`
(what was enforced for this mode).

Where a path declared `reinforcement_eligible` has only a leg below the
minimum, it now carries no wire, so `kct check`'s `reinforcement_incomplete`
rule reports that net's `a` (no anchor holes) and `b` (no continuous mask
opening) sub-checks as **warnings**. Drop the declaration for a link too short
to carry a wire, or pass `--min-wire-length 0`.

**Strategy (#8916).** `--strategy {wire,parallel,auto}` chooses how each leg
is reinforced; `wire` (the buttress wire above) is the default and unchanged.
`parallel` gives every selected leg a same-net, same-width copy of its
polyline, vertex for vertex, on the opposite outer layer (`F.Cu` <-> `B.Cu`),
with no anchors and no mask opening. The copy is tied to the leg at both ends
-- by the plated through-hole pad or through via the leg ends on, else by a
stitching via (at the vertex of a free end or junction, or just past an SMD
pad, never in it; the copy then starts at that via) -- and by stitching vias
at a nominal 5 mm pitch, never closer than `kct stitch`'s same-net via
spacing. The vias are the board's default via from the design rules (minimum
drill, larger of minimum diameter and drill plus two annular rings). Every
copy track is checked against other-net copper on the copy layer (class
floors, `.kicad_dru` rules, `--voltage-map` creepage) and against other nets'
holes (KiCad's 0.25 mm hole-to-copper clearance), and every via like an
anchor (hole-to-hole included). A copy that does not fit whole is refused --
the leg is `unanchored`, `refused_copies` names the obstacle net, the rule and
where -- and nothing is written for it. A leg on an inner layer is refused
(`copy_geometry`). The minimum wire length does not filter `parallel` legs.
`auto` gives `parallel` to a leg shorter than the minimum wire length (15 mm
by default; `--min-wire-length 0` makes every leg a wire) and `wire` to the
rest. `parallel` and `auto` need `--anchor-mode ends`: with `spaced` they exit
1 with an error, since spaced mode has no legs and no default minimum for
`auto` to compare against. Each leg reports its `strategy` (text and
`--format json`, which also adds `strategy`, `copies`, `copies_placed` and
`refused_copies`, and per leg `copy_status`, `copy_reason` and `copy`). A re-run
adds no copper: the copy is found as the leg's coincident twin (status
`copy`). `path_ampacity` credits the pair as a parallel group on its summed
cross-section; a stitching via that pins the two branches mid-run is not
judged as a layer change there (nor by `reinforcement_incomplete`'s `d`), while
a tie via where the copy starts still is -- it carries the copy's share of the
current.

**Wire list sidecar (#8744).** Each non-dry-run `ends` pass writes or updates
`<board>.reinforcement.json` (next to the `-o` output when given), `version: 1`,
one entry per leg: `net`, `layer`, `kind`, `path` (first declared current path,
else null; `paths` lists all), `leg_start`/`leg_end`, `anchors` (two `{x,y}`,
sheet-absolute), `length_mm` (along the leg), `straight_line_mm` (between the
anchors), `wire_gauge_awg`, `bare_diameter_mm`, `mask_opening` (null until
#8743) and `status` (legs that are `too_short`/`unhandled` are listed with no
anchors; a leg skipped by `--min-wire-length` is **omitted entirely** — the
owner wants no wire there, so it is not on the cut list, #8915). A leg
reinforced by `--strategy parallel` is recorded whatever its length, with
`strategy: "parallel"`, `copy_status`, `copy_layer`, `polyline`,
`copy_segments`, `stitch_vias` and the via size; a record without `strategy`
is a wire, so older sidecars read unchanged. An owner may add `lands` to a wire
record: its hand-soldered contact lands (`ref`, `pad`, a bounded `contact`
polygon and the physical `tail` polyline that terminates on it,
sheet-absolute), which `kct check`'s `mask_to_copper` verifies against the
native design and measures as their own contact (Issue #11294; see the
mask-to-copper guide). A top-level `surface_strips` list, beside `wires`, declares a
surface-soldered mask strip between two occupied lands (`layer`,
`graphic_uuid`, two `pads`); it is never a wire record and confers no anchor or
ampacity credit (Issue #11472; see the mask-to-copper guide). `--clear` / `--replace` remove
exactly the recorded copy tracks and stitching vias (under the same
connectivity guard as anchors) and the record, and `reinforcement_incomplete`
does not ask such a leg -- nor its copy -- for anchors or a mask opening, once
it finds every recorded copy segment on the board. Re-running replaces a wire with the same net + layer + leg ends,
keeps other nets' wires and never duplicates; output is sorted and has no
timestamps. `spaced` mode has no legs and writes no sidecar. `--format json`
embeds the list as `wires`; `kct pcb reinforce BOARD --list-wires [--net NET]
[--format json]` prints it read-only from the sidecar. An entry of `wires` that
is not a JSON object (a hand-edited `null`, number, string, array or boolean)
makes every pass that reads the list as records -- one that records wires,
`--clear`, `--replace`, `--adopt`, and `--list-wires` in text or with `--net`
-- exit 1 with `<sidecar>: wires[<i>] is <type>, not a JSON object` and write
nothing, the `-o` output board included; `--list-wires --format json` without
`--net` still prints the file as it stands (#10401). A record whose coordinate
data is malformed -- an anchor, leg end, `polyline` point, stitching via or
`copy_segments` endpoint that is not an object with numeric `x` and `y` (a
boolean is not a number here), or a point list that is not an array -- is
refused the same way by every pass that reads the coordinates: one that
records wires, `--clear`, `--replace`, `--adopt`, `--list-wires` in text, and
`kct pcb center-on-sheet` before a nonzero move. The
message is `<sidecar>: wires[<i>].<field> is <type>, expected <shape>`, naming
the entry's position in the file and the exact field or element, for example
`wires[1].anchors[0] is a string, expected an object with numeric 'x' and 'y'`
or `wires[0].leg_start has no 'y', expected a number` (#10559). Read-only
consumers and `--list-wires --format json`, with or without `--net`, still pass
such a record through unchanged.

`kct pcb reinforce BOARD --adopt [--net NET] [--dry-run]` records wires that are
already on the board (e.g. hand-adjusted after a Gerber review) without moving
copper or writing the board: each solder-mask strip chain running between two
same-net anchor holes of a wire gauge's drill becomes a sidecar record, which
`mask_to_copper` then uses to excuse the run's strip, anchors and end holes on
both mask sides. Wires the sidecar already records are kept, so a re-run changes
nothing; strips that cannot be resolved (branched, or an end with no anchor hole)
are reported, never guessed.

An installed wire that passes through the board and ends on surface solder
lands can declare `formed_tails` in its wire record. Each tail names the
opposite copper layer, its plated terminal and its paste-free surface land.
Its ordered polyline starts at the hole and ends at the physical wire tip.
Use sheet-absolute millimetres from the assembly drawing.

```json
{"layer":"F.Cu","terminal":{"ref":"WR1","pad":"1"},"land":{"ref":"WR1","pad":"3"},
 "polyline":[{"x":87.4,"y":121.7},{"x":98.0,"y":121.7}]}
```

Put each such object in the record's `formed_tails` array. The courtyard rule
verifies the net, plated hole, exposed solder contacts and supporting copper
before checking the wire width plus soldering clearance along this projection.
It also checks the terminal fillet on both faces. An invalid declaration is
an error. Mask strips and independently recorded wires on continuation copper
still receive their own checks. The declaration supplies courtyard geometry.
Wire current capacity and recovery of the main fitted span use their existing
board evidence.

`formed_tails` and `lands` describe two different ends of a wire, not one tail
declared twice. A `formed_tails` entry is the tail that emerges on the
opposite copper face from the recorded wire and ends on a land there; a
`lands` entry is a land on the recorded wire's own face. One pad is therefore
never named by both: the courtyard rule resolves a tail's terminal and land on
`tail.layer`, while `mask_to_copper` resolves a land on the record's `layer`
and rejects one whose `side` differs. Both are drawing-sourced, and a
`reinforce` re-scan that regenerates a record from board copper carries both
over from the record it replaces, unless the new record supplies its own
(Issue #11340).

`kct pcb reinforce BOARD --fitted-centerline [--net NET] [--format json]`
(Issue #11192) exports the as-installed centreline of every wire instead of
only the sidecar's leg ends and anchors: it recovers each wire from the board's
own solder-mask artwork exactly as `kct check`'s `wire_run_courtyard_overlap`
rule does, and prints the fitted span between the two anchor holes -- bends
included, hole-to-pad stubs excluded -- through the same `fitted_span()` the
component-bore check measures, so the two cannot disagree. The JSON document is
`{board, sidecar, current_paths, units: "mm", datum: "sheet-absolute",
board_origin_mm, wires: [...]}` (sheet-absolute, the sidecar's frame;
`board_origin_mm` shifts back to board-relative). Each wire carries `net`,
`layer`, `side`, `gauge`, `diameter_mm`, `length_mm`, `anchors` (the exact hole
centres), an ordered `centerline` of `{x, y}` points whose ends are the anchor
holes' centres projected onto the copper centreline, and a `status`: `verified`
(artwork recovered AND a full/adopted record matches both holes), `proposed`
(recovered, but no record matches), or `unknown` (a record with nothing
recovered), where `centerline`, `length_mm` and `anchors` are `null` rather
than a straight line guessed through the recorded anchors. Nothing is written;
`--current-paths` overrides the discovered `current_paths.json`, without a
reinforcement-eligible path nothing is recovered and every full/adopted record
is `unknown`.

**Export preflight measurement (#10422).** `kct export` reads the Gerber archive
it has just written back and, for a board with a wire list sidecar, adds a
`reinforcement_clearance` entry to the package's preflight report
(`manifest.json`, `--format json`, `README.txt`). For the joined mask strip on its
own face and for each anchor's opening on both faces it reports two edge-to-edge
minima in mm: one to any other net's plotted copper, covered or not, and one to
the part of that copper the same face's mask leaves exposed. Each minimum names
its own nearest net, the pad when the X2 attributes identify one, and the copper
and mask archive members with their SHA-256 digests. The distances are nominal
geometry for review and carry no verdict: they never fail the export and feed
neither `reinforcement_incomplete` nor the creepage rule. An opening the artwork
cannot vouch for -- a missing or mislabelled archive member, a missing X2 net
attribute, an anchor that stands neither on its net's plotted copper nor on a
plotted mask opening, two records claiming one strip -- is reported `incomplete`
with its reason, and the results on the other face stand.

For each registered span, the package README and preflight report also give the
nominal mask opening area and the area outside copper attributed to the wire's
net, in mm². Both exclude the terminal apertures. An opening can extend past a
trace by design, so a positive area is an observation for engineering review.

The manifest records these areas in `copper_backing.opening_area_mm2` and
`copper_backing.outside_own_net_mm2`. With complete attribution,
`uncovered_area_mm2` gives the area without own-net backing. If part of the
opening outside attributed copper overlies copper with no X2 net, backing
status is `incomplete` with reason `unattributed_copper`. The
`unattributed_within_outside_mm2` field gives the size of that part, and
`uncovered_area_mm2` is null because its net is unknown. A missing or
ambiguous strip has a null backing measurement and a reason on the opening.

**Flat links (#11078).** A hand-soldered flat link -- a copper part with two
eyes on existing plated bores, laid on one face -- is declared in a
`<board>.flat-links.json` sidecar next to the board, and `kct export` measures
it the same way, as one `flat_link_clearance` preflight entry. The sidecar is
`{"version": 1, "flat_links": [...]}`, one record per link, in sheet-absolute
millimetres like the wire sidecar:

```json
{"label": "C110-LINK1", "face": "B",
 "outline_mm": [[8.8, 9.0], [14.0, 9.0], [14.0, 8.0], [16.0, 8.0], [16.0, 11.0], [8.8, 11.0]],
 "eyes": [{"x": 10.0, "y": 10.0, "net": "PGND"}, {"x": 14.854, "y": 10.0, "net": "PGND"}],
 "allowances_mm": {"profile": 0.1, "registration": 0.05, "solder": 0.3, "board_edge": 1.0},
 "films": {"max_width": "films/max-width.zip"}}
```

`outline_mm` is the B.Fab flat pattern as installed (a closed polygon), `face`
the face it is soldered on, `eyes` the two eye centres with the net each must
land on, and `allowances_mm` the owner's profile, registration and solder
tolerances and the board-edge allowance; all four are required and a zero is
allowed. The installed hull is the true outline grown by the profile,
registration and solder allowances together -- an offset hull, never a radial
envelope around the eyes. The shipped archive is the `nominal` film; `films`
names further archives by a path relative to the sidecar (for example a
maximum-width plot). Each film is read by its X2 copper and mask member names
with SHA-256 digests, the eyes are placed on the Excellon members the archive
ships, and the board edge is the Edge.Cuts member's cut path. For each eye the
report records the bore it matched (member, digest, centre, diameter, plating)
and the mask opening on the installed face; on both faces of each film it gives
the hull's two edge-to-edge minima in mm (any other-net copper, and the part of
it that face's mask leaves exposed), the installed face marked and the other
described as the outline projected there for the other-side trial; and the
distance to the finished edge with the owner's allowance and the margin left.
An eye that lands on no plated bore, on a non-plated one, on copper of another
net than declared, or on no mask opening is `incomplete` with a reason that
names the eye, and no minimum is taken until the hull's position is proven; a
missing or mislabelled member, copper without an X2 net attribute near the
hull, a missing Edge.Cuts member and a record that lacks an allowance or a
closed outline are reported the same way, and the valid results are kept. The
films carry no flat pattern, so the hull's orientation about the eye axis is
the record's declaration -- a mirror that moves an eye off its bore is refused,
one that does not is stated as unproven. The measurements carry no verdict:
they never fail the export, apply no threshold, earn the outline no ampacity,
thermal or electrical credit, and leave `reinforcement_clearance`, the
path-ampacity results and the wire sidecar unchanged. An unreadable sidecar is
reported, never skipped.

**Formed leads (#11181).** A formed lead is a round conductor whose stripped end
enters a plated bore, is bent on the installed face and laid along the board's
own reinforcement copper, where it is lap-soldered over a contact span. It is
declared in a `<board>.formed-leads.json` sidecar next to the board and measured
the same way, as one `formed_lead_clearance` preflight entry. The sidecar is
`{"version": 1, "formed_leads": [...]}`, one record per lead, in sheet-absolute
millimetres like the wire and flat-link sidecars:

```json
{"label": "J1-LOAD", "face": "B", "net": "LOAD_OUT",
 "centerline_mm": [[10.0, 10.0, -2.6], [10.0, 10.0, 0.2], [11.0, 10.0, 1.2], [18.0, 10.0, 1.2]],
 "prepared_mm": {"diameter_mm": 2.40, "tolerance_mm": 0.05},
 "bore": {"x": 10.0, "y": 10.0, "finished_diameter_mm": 2.92, "depth_mm": 1.6},
 "envelope_mm": {"height_mm": 3.0},
 "min_bend_radius_mm": 5.0,
 "contact_span": {"from_index": 2, "to_index": 3},
 "bond": "closed",
 "protrusions": [{"label": "C110", "x": 14.0, "y": 13.2, "height_mm": 2.5, "diameter_mm": 2.0, "net": "PGND"}],
 "current": {"rms_load_a": 24.24, "foil_screen_a": 12.99},
 "allowances_mm": {"solder": 0.3, "placement": 0.1, "board_edge": 1.0},
 "films": {"max_width": "films/max-width.zip"}}
```

`centerline_mm` is the conductor's centreline as fitted, at least two
`[x, y, z]` points. `x` and `y` are sheet-absolute; `z` is the centreline's
height above the installed face's copper surface, positive away from the board:
a bundle of radius `r` lying on the face has `z = r`, and the portion that
passes through the bore is negative, so the centreline runs from beyond the far
face, up the bore, to the lap's end. `prepared_mm` is the stripped bundle's
gauge with its tolerance; `bore` is the plated hole it enters, with the owner's
finished diameter and usable depth (the board thickness); `envelope_mm.height_mm`
is the assembly envelope's height above the face, bounding the fitted lead and
its solder together; `min_bend_radius_mm` is the gauge's minimum;
`contact_span` names the two `centerline_mm` indices between which the lap is
intended; `bond` is `closed` (the default) or `open`; `protrusions` lists the
counter-conductor and any other body standing on the installed face near the
lead, each with its position, height, plan diameter and optional net (an empty
list declares none); `current` carries the unreinforced result beside the load;
and `allowances_mm` holds the solder reach, the placement tolerance and the
board-edge allowance, all required, a zero allowed. Optional
`contact_resistance` and `terminations` objects record a measured or explicitly
modelled contact resistance and conductor terminations; they are echoed as
declared and never evaluated.

The bore is placed exactly as a flat link's eye -- on a plated drill centre of
the shipped Excellon members, on its net's plotted copper and on a plotted mask
opening of the installed face -- and then measured for fit: the finished bore
against the prepared bundle at tolerance (`fit_margin_mm`, on the diameter), the
finished bore against the drill that made it (`drill_margin_mm`), the length of
lead inside the bore's usable depth, its greatest plan offset from the bore
centre and the radial room left (`bore_fit_margin_mm`), and whether it passes
through to the far face. Engagement is read from the bore's own bounds: only the
part of the centreline within the finished radius and the usable depth counts as
in the bore, and `bore_fit_margin_mm` is stated at the maximum prepared diameter
(`bore_fit_margin_nominal_mm` beside it). The lap keeps two lengths apart.
`exposed_length_mm` is the contact span's centreline that is seated (at or below
the seating height `r` plus the placement tolerance, and not past the far face)
and lies on exposed copper of the common net on the installed face, less the
finished hole. `wettable_length_mm` is the part of that within solder reach of a
declared protrusion on the same net (the counter-conductor), by the fitted
three-dimensional positions; with no such protrusion the lap is `incomplete`
(`counter_conductor_missing`, or `protrusions_undeclared`) and the exposed figures
are kept. A mask opening that stops short shortens the exposed length. The depth block sets the lead's rise (its greatest centreline
height plus the prepared radius, with the vertex that reaches it) against the
envelope height and reports what remains, negative when the lead rises beyond
it. The bend block reports the tightest circumscribed radius over the
centreline's interior vertices, the vertex that has it and any shortfall against
the declared minimum; a vertex where the path doubles back on itself or repeats
a point has no circle, and is reported `bend_not_measurable`, never straight.
Each declared protrusion is measured from the lead's footprint -- plan distance
and overlap -- and every centreline segment is tested against the protrusion's
volume: the segment that comes nearest (its vertices, the `gap_mm`, negative when
the lead enters the body, and the lead's height there) establishes the contact
or the clearance, and the nearest protrusion is named, foreign to the lead's net
or not. On both faces of each film the footprint (the plan projection of the
lead's portion on that face, grown by the prepared radius, the solder reach and
the placement tolerance) gets the flat link's two edge-to-edge minima. The far
face stands at the bore's usable depth (the board thickness): only the part of
the lead past it is on that face, and a lead that never reaches it has the
installed face's footprint projected there. The distance to the finished edge,
with the allowance's margin, is taken over the installed, in-board and far
portions and names the one that sets the minimum (`set_by`). A record whose bore
is not registered is `incomplete` with its reason and no face or edge minimum is
taken. A bore refused only for `bore_not_open`, `bore_exceeds_drill` or
`lead_not_in_bore` (no part of the centreline within the bore's finished radius
and usable depth) is `incomplete` too, but its drill, copper and mask stand on
the position, so its lap, faces and edge are still measured and kept. A record
with no `protrusions` list or no `current` figures is
`incomplete` with `protrusions_undeclared` or `current_undeclared`, never
assumed; and a record missing its prepared gauge, bore, envelope, bend radius,
allowances or a valid span is refused by name. The measurements carry no
verdict: they never fail the export, apply no threshold, and leave
`reinforcement_clearance`, `flat_link_clearance` and the path-ampacity results
unchanged. The declared `current` figures are carried as written;
`lead_minimum_a` is the declared load less the unreinforced foil screen, bounded
at zero, when the bond is `closed` and null when it is `open`
(`load_less_foil_screen_a` keeps the signed difference), and no current-sharing figure
is derived: `current.sharing` is `not_established` (`bond_declared_open`, or
`no_contact_model`) until a `contact_resistance` and a `terminations` object
are both declared, and then `declared`, not evaluated. An unreadable sidecar is
reported, never skipped.

Declared current paths that do not resolve (moved/removed pad, ambiguous
loop) are listed under `unresolved_paths` and warned about on stderr; they
get no anchors and the exit code stays 0. `--format json` adds `anchor_mode`,
`end_offset_mm`, `min_wire_length_mm`, `min_wire_length_effective_mm`,
`unresolved_paths` and `legs` (`net`, `layer`, `kind`,
`length_mm`, `width_mm`, `anchors`, `status` in
`full|partial|unanchored|too_short|unhandled` (`parallel|copy` under
`--strategy`, #8916), `reason`, `paths`,
`polyline`) to the existing keys; coordinates are sheet-absolute.

**Solder-mask opening (#8743).** In `ends` mode (default; `--no-mask-opening`
disables it, `--mask-opening` enables it in `spaced` mode) every fully
anchored leg gets a solder-mask opening along the run from anchor to anchor:
one board-level `gr_line` per straight piece on the leg's own side's mask
layer (`F.Cu` leg -> `F.Mask`, `B.Cu` leg -> `B.Mask`), as wide as the trace
or `--mask-width MM` (e.g. `1.3` for a 16 AWG wire). The anchors are written
with per-via tenting off (`tenting front/back no`), so both rings are mask-open
whatever the board-level via tenting is. Re-running does not duplicate
openings (deduped on layer + endpoints). Legs that are not fully anchored, or
on an inner layer, get no opening. With `--voltage-map` the exposed run is
modelled as copper of half-width `max(opening width, wire diameter)/2`; if it
would sit closer to other-net copper than `max(class floor, creepage @ |dV|)`
the opening is refused (rule `mask_opening_voltage_map_pairwise`, or
`mask_opening_clearance` when a class/DRU floor governs), reported, and no
graphic is written for that leg. `--dry-run` writes nothing. `--format json`
adds `mask_opening`, `mask_width_mm`, `openings` (`layer`, `start`, `end`,
`width_mm`, `existing`), `refused_openings` and per-leg `mask_status` /
`mask_reason`. Refill zone pours afterwards
(`kicad-cli pcb drc --refill-zones`).

#### `kct pcb prune BOARD`

Remove copper that adds no connectivity — redundant branches, same-layer
loops — and snap off-centre segment ends onto the same-net via/pad centre
(#8216). Connectivity follows KiCad (endpoint-anchored track joins, ends
inside a pad/via/zone): a segment is removed only if every pad and zone
terminal stays in the same component and no joint becomes overlap-only;
copper that touches other same-net copper away from a shared endpoint (a
spur beside a via) is removed only when connectivity also holds over those
body-touching neighbours. Prune merges straight end-to-end runs of same-width
segments and preserves locked tracks.

With DRC verification enabled, prune can remove a pad's track branch and its
terminal via, if present, when a native KiCad refill shows that the pour still
connects the same terminals. It tests each branch against the copper left by
the previous removal, so it keeps the last connection to a plane. A locked
terminal via protects the whole branch. Prune also keeps the branch when the
native refill is unavailable, when you use `--no-drc`, or when the trial adds
a DRC finding.

The default pass never removes a via, so it leaves two kinds of redundant
signal copper that only a cut *with* its vias can take (Issue #10819): a back
path that duplicates a front corridor between two vias, and a spur that ends
in a via. Cutting the tracks alone would leave KiCad's `via_dangling`, so the
generic pass either cuts the loop's other side or leaves it. Both are reported
under `uncut_loops` (text: `loop left in place`) with the segments, the vias a
selected-net run takes and the terminals the surviving copper still reaches.
Naming the net with `--nets` takes the cut: the vias the cut strands on one
layer go with it, but only when nothing else depends on them — every surviving
attachment is a same-layer track that stays anchored without the via, and no
pad, zone or lock attaches to it — so a stitching via in a pour and a locked
via are never taken. A via-free loop is still the generic pass's business, a
net the sidecar declares keeps the declared-current planner (`--wide`,
ampacity), and every cut still passes the per-net `pcb drc --refill-zones`
trial. Stubs added to centre an overlap-held end count as a change: a pass
that only adds stubs is written and re-planned.

When applying edits, prune repeats until a pass makes no changes or it reaches
the 10-pass limit (#8730). A dry run previews only the first pass, so it can undercount edits
when that pass exposes more redundant copper. With kicad-cli
available each net's edits are checked with `pcb drc --refill-zones` and
dropped if they add violations; without that check the file is only written
with `--unverified`. In-place by default; use `-o` to write elsewhere.

```bash
kct pcb prune board.kicad_pcb --dry-run
kct pcb prune board.kicad_pcb --nets VBUS,GND --region 10,10,90,60
kct pcb prune board.kicad_pcb --current-paths current_paths.json --wide 1.0
kct pcb prune board.kicad_pcb --voltage-map voltages.json --dry-run --format json
```

| Option | Description |
|--------|-------------|
| `BOARD` | Path to `.kicad_pcb` file |
| `-o`, `--output` `PATH` | Output file path (default: overwrite the board in place) |
| `--format` `{text,json}` | Output format (default: `text`) |
| `--dry-run` | Preview first-pass edits without writing the board |
| `--nets` `NET[,NET...]` | Only prune these nets (comma-separated names); other copper is untouched. A named net the current-paths sidecar does not declare is also simplified (Issue #10819): a loop closed through vias, or a dead branch ending in a via, is cut together with the vias it leaves stranded or orphaned. The default pass reports but leaves such copper, since cutting the tracks alone would leave a dangling via; without `--nets` those branches are listed under `uncut_loops` |
| `--region` `x1,y1,x2,y2` | Only apply a net's plan when every edit lies inside this box (board-relative mm); plans straddling it are skipped and reported as `region_skipped` |
| `--no-drc` | Skip kicad-cli DRC verification |
| `--project` `PATH.kicad_pro` | Project whose rules (`.kicad_pro` and sibling `.kicad_dru`) DRC verifies under (default: the files beside the board) |
| `--allow-default-rules` | Verify against KiCad default rules when no project rules are found (otherwise that is an error) |
| `--current-paths` `FILE` | Declared current-path sidecar. Auto-discovered next to the board exactly as `kct check` auto-loads it (#9747); on the nets it names, also break copper loops (including loops closed through vias) by removing each loop's narrowest segment below `--wide`, so `pcb reinforce` can anchor the run |
| `--no-current-paths` | Suppress sidecar auto-discovery: no sidecar is loaded (only an explicit `--current-paths` names one), so declared nets get no declared-current width test in planning and the post-plan current-path audit gate (#8687) is disabled. Cannot be combined with `--current-paths` |
| `--wide` `MM` | With a declared sidecar: width at/above which a segment is never cut. Default (unset): net-relative — cut each loop's narrowest segment whatever its width, provided the branch left behind still meets the declared current's IPC-2221 width on its own layer; refused cuts are reported |
| `--voltage-map` `FILE` | Enable the pairwise creepage check with a JSON map of net voltages in volts. Accepts the same voltages, ranges and `_pair_bounds` as `kct creepage`. The check is off by default. |
| `--creepage-standard` | IEC table used to calculate required creepage distances in millimetres. Accepts `iec60664` (default) or `iec62368`. |
| `--pollution-degree` | Pollution degree for the creepage table. Accepts `1`, `2` (default) or `3`. |
| `--material-group` | Insulation material group for the creepage table. Accepts `I`, `II`, `IIIa` (default) or `IIIb`. |
| `--hv-threshold` `VOLTS` | Minimum voltage difference for the list of required pairs (default 30 V). The audit selects mapped nets whose worst-case voltage differs from the board-edge potential by at least this amount. It also includes nets with recognized mains or HV names. |
| `--unverified` | Write the result even when it was not verified with kicad-cli DRC (`--no-drc`, or kicad-cli missing). Without this the file is left untouched |

With a voltage map, prune compares each net's proposed edits with the input
board. It rejects the net's entire plan if any pair develops a creepage
shortfall or an existing shortfall increases. JSON lists the rejected plans
in `rejected_by_creepage` and reports `creepage_pairs_checked` and
`creepage_pairs_unchecked` under `creepage`. The final board must pass the
same comparison before prune writes the output. An unavailable audit also
prevents the write.

The `--no-current-paths` row mirrors the parser help as corrected in #9777
(on `kct route` the same flag only keeps `path_ampacity` inactive — see
[Declared branch current paths](#declared-branch-current-paths---current-paths)).
A loop whose segments are all at or above `--wide` is reported, not cut, as
is any loop the current-path audit still sees afterwards (with its witness).
Prune exits with `0` on success, including a dry run or a board with nothing
to remove. Command-level validation errors, I/O failures and refused writes
return `1`. Argument parsing errors such as an invalid `--format` choice or
a nonnumeric `--wide` value return `2`.

---

## Validation Commands

### `erc`

Run ERC on a schematic (via kicad-cli) or parse an existing ERC report.

```bash
kct erc <schematic.kicad_sch | report.json | report.rpt> [options]
```

Every violation kicad-cli reports (minus KiCad exclusions) counts toward the
exit code; the only suppression is an explicit `--filter-config`, which is
disclosed as `Filtered:` / `summary.filtered` (Issue #7161).

| Option | Description |
|--------|-------------|
| `--format {table,json,summary}` | Output format (default: table) |
| `--errors-only` | Show only errors, not warnings (view only) |
| `--strict` | Exit 2 when only warnings are found |
| `--type`, `-t TYPE` | Filter by error type (view only) |
| `--sheet SHEET` | Filter by sheet name (view only) |
| `--by-sheet` | Group violations by sheet |
| `--verbose`, `-v` | Show detailed violation information |
| `--filter-config FILE` | TOML `[[erc.filters]]` rules to suppress or reclassify violations |
| `--output`, `-o FILE` | Save the kicad-cli ERC report to this path |
| `--keep-report` | Keep the temporary ERC report |
| `--list-types` | List known ERC violation types and exit |

Exit codes: `0` no errors, `1` errors (or failure), `2` warnings with `--strict`.
`--format json` carries top-level `verdict` (`pass`|`fail`) and `exit_code`
(the process exit code, #7230). See [Sign-off exit codes](#sign-off-exit-codes).

**Examples:**
```bash
kct erc project.erc
kct erc project.erc --errors-only --format json
kct erc project.erc --type "unconnected"
```

---

### `drc`

Run DRC on a PCB or parse a DRC report, with optional manufacturer rule comparison.

```bash
kct drc <report|board.kicad_pcb> [options]
```

| Option | Description |
|--------|-------------|
| `--format {table,json,summary}` | Output format (default: table) |
| `--errors-only` | Show only errors (view only; the exit code reflects all findings, #7230) |
| `--strict` | Exit 2 when warnings are present (exit-code contract, #6898) |
| `--allow-incomplete` | Exit 0 instead of 2 when schematic parity did NOT RUN (#7077); same meaning as `kct check --allow-incomplete` |
| `--type TYPE`, `-t` | Filter by violation type (partial match; view only, the exit code reflects all findings) |
| `--net NET` | Filter by net name (view only; the exit code reflects all findings) |
| `--category`, `-c {placement,routing,manufacturing,connectivity,cosmetic}` | Filter by root-cause category (view only; the exit code reflects all findings) |
| `--mfr`, `-m {jlcpcb,oshpark,pcbway,seeed}` | Apply manufacturer rules |
| `--layers N`, `-l` | Number of layers (default: 2) |
| `--verbose`, `-v` | Show detailed violation information |
| `--suggest`, `-s` | Show fix suggestions for each violation |
| `--filter-config PATH` | TOML file with `[[drc.filters]]` rules to suppress or reclassify violations |
| `--keep-report` | Keep the DRC report file after running a PCB |
| `--output PATH`, `-o` | Save the DRC report to this path |
| `--waivers PATH` | Path to a `.kct_waivers.json` sidecar (schema v2 — the same file `kct check --waivers` reads) waiving cross-gate findings by KiCad rule type + component-ref set (#4691). Auto-discovered next to the input when omitted. Not applied in `--mfr` mode |

The standalone `kicad-drc` also has `--rules` and `--compare`; they are
deprecated (a stderr pointer is printed) in favour of `kct mfr rules` and
`kct mfr compare`, and are intentionally not on `kct drc` (#6898).

**Schematic parity (#7077)**

`kct drc board.kicad_pcb` runs kicad-cli with `--schematic-parity` and prints
one status line, also in `summary`, `--mfr` and `kicad-drc-summary` output:

- `Schematic parity: PASSED` — parity ran and found nothing unwaived.
- `Schematic parity: FAILED (N issue(s))` — findings listed in a
  `SCHEMATIC PARITY` section, kept out of the geometric violation counts.
- `Schematic parity: NOT RUN (<reason>)` — kicad-cli could not fetch the
  schematic netlist (no schematic next to the board, or one that is not fully
  annotated), or a `.json`/`.rpt` report has no parity findings: an empty
  `schematic_parity` array cannot tell "clean" from "never ran".

Exit codes: error-severity parity findings exit 1; warning-severity ones exit
2 under `--strict`; NOT RUN exits 2 (the verdict reads `DRC INCOMPLETE`, never
`DRC PASSED`) unless `--allow-incomplete` is given. Errors take precedence.
`--mfr` uses the same exit gate (#7170, see below). `--format json` (plain
and `--mfr`) carries top-level `verdict` (`pass`|`fail`|`incomplete`) and
`exit_code` (the process exit code, #7230); under `--allow-incomplete` a NOT
RUN parity is `verdict: "incomplete"` with `exit_code: 0`. It also adds a
`schematic_parity` object (`status`, `checked`, `reason`, `error_count`,
`warning_count`, `issues`), a derived `schematic_parity_checked` alias, and
`parity_errors`/`parity_warnings` in `summary`. Waiver entries match parity
findings the same way they match DRC findings.

**Informational findings (#10650)**

An `info`-severity finding counts as neither an error nor a warning, so it
never changes the exit code: an info-only report exits 0 under `--strict` when
its other gates pass. It stays listed for inspection — an `INFO
(informational, non-gating)` section and an `Infos:` count in the table, an
`Infos` column in `--format summary`, and `summary.infos` in `--format json`
(present only when the count is nonzero, like `waived`). In `--mfr` output an
unchecked info finding adds `, N info` to the `NOT CHECKED` line and
`not_checked_infos` to the JSON summary.

**Manufacturer check (`--mfr`, #7170)**

`--mfr <fab>` gives every kicad-cli violation exactly one verdict:

- **compatible** — the fab's limit is met (e.g. a board rule stricter than the
  fab's); the kicad-cli finding is cleared.
- **incompatible** — the measured value breaches the fab's limit
  (`clearance`, `track_width`, `copper_edge_clearance`, `annular_width`,
  `via_diameter`, `hole_to_hole`, `drill_out_of_range` min *and* max,
  `solder_mask_bridge`; `shorting_items` always fails). Blocking whatever
  kicad-cli's severity was.
- **not checked** — kct has no fab-limit check for the type (`hole_clearance`,
  `via_dangling`, `courtyards_overlap`, `silk_*`, …). Listed in a
  `NOT CHECKED against <fab> limits: N (errors E, warnings W)` section with a
  per-type breakdown; kicad-cli's severity stands.

The summary line reads `Compatible: a, Incompatible: b, Not checked: c`
(`a + b + c` = every violation). Exit codes are the plain-mode ones: 1 when any
incompatible or not-checked error (or parity error) remains; 2 for warnings
under `--strict`, or when schematic parity did NOT RUN without
`--allow-incomplete` (so `kct drc report.json --mfr X` exits 2 unless
`--allow-incomplete`, like plain `kct drc report.json`); else 0.
`--mfr --format json` prints `{manufacturer, layers, source, summary: {total,
checked, compatible, incompatible, not_checked, not_checked_errors,
not_checked_warnings, not_checked_infos (nonzero only, #10650),
not_checked_by_type, parity_errors, parity_warnings},
checks: [{type_str, severity, result, rule_name, message, violation_message,
manufacturer_limit, actual_value}], schematic_parity, schematic_parity_checked,
verdict, exit_code}`; `checked + not_checked == total`. Other `--format` values print
the table.

**Waivers (`--waivers`, #4691)**

The `kicad-cli pcb drc` cross-gate reads the same schema-v2 sidecar as
`kct check`, so one file carries every documented exception for a board:

- `rule` matches KiCad's own violation type string verbatim
  (`courtyards_overlap`, `clearance`, …) — no translation table, so
  clearance-family entries keyed to kct rule ids (`clearance_pad_pad`) simply
  read as unused on this side.
- `items` matches the violation's **component-ref set**, normalized from the
  kicad-cli item descriptions (`"Footprint C52"` → `C52`,
  `"Pad 6 [<no net>] of U3 on F.Cu"` → `U3`). Matching is exact-set and
  order-insensitive: a 2-item entry never waives a 3-item finding. Findings
  with no refs at all (track/via-only) are waivable via `nets` instead.
- **Caveat — findings that are only *partly* ref-less (#4765).** The ref set is
  normalized from the item descriptions, and a track/via item contributes
  nothing to it (`"Track [GND] on F.Cu"` yields no ref). So a finding whose
  items are `["Pad 1 of U3", "Track [GND] on F.Cu"]` normalizes to `{U3}` and
  *is* matched exactly by a one-item `"items": ["U3"]` entry — the entry waives
  a whole class of `U3` findings, not just the one that was reviewed. This is
  intentional (narrowing it would retroactively un-waive existing sidecars);
  when any item in a finding carries no reference designator, additionally
  constrain the entry with `"nets": [...]` so it stays specific to the finding
  you actually reviewed.
- Auto-discovery is anchored at the input path: the board directory for
  `.kicad_pcb` input, and for `.json`/`.rpt` report input the report's own
  directory plus its `output/` siblings — falling back to the report
  directory's parent, so `kct drc boards/NN/output/drc.json` still finds
  `boards/NN/.kct_waivers.json` (#4765).
- Matched findings render in a dedicated `WAIVED` section with their own count
  bucket (never as warnings) and are excluded from the exit gate — exit is
  nonzero iff **unwaived** errors remain. `--format json` keeps the underlying
  `"severity": "error"` and adds `"status": "waived"`, so the severity-keyed
  `kct audit` manufacturing gate stays blocking by default.
- Entries matching nothing print as non-gating `UNUSED WAIVERS` advisories
  (and appear under `unused_waivers` in JSON), so stale waivers stay visible.
- Explicit path wins and a missing/malformed explicit file is a hard error; a
  malformed auto-discovered sidecar degrades to zero waivers with a warning.

**Examples:**
```bash
kct drc board.drc
kct drc board.kicad_pcb --mfr jlcpcb              # exit 1 on any fab breach or not-checked error
kct drc board-drc.json --mfr jlcpcb --format json --allow-incomplete
kct drc board-drc.json --waivers .kct_waivers.json --allow-incomplete   # 0 unwaived errors gate
kct mfr compare  # Show all manufacturer rules side by side
```

---

### `creepage`

Measure surface creepage and through-air clearance on the saved board. Use a manual minimum or select a standard and voltage inputs to derive the requirements. The default census starts from high-voltage nets. Use a pair selection to measure specific conductors.

```bash
kct creepage board.kicad_pcb --standard iec60664 --pollution-degree 2 \
  --voltage-map operating.json --pair-groups isolation.json --format json
```

In `isolation.json`, each group names board nets. Each comparison expands to all distinct pairs between its two groups. This example selects LINE–GND and NEUTRAL–GND.

```json
{"groups":{"supply":["LINE","NEUTRAL"],"control":["GND"]},"comparisons":[["supply","control"]]}
```

For an open four-terminal shunt, use `--open-shunt-faults FILE` with the routed PCB, `--standard` and `--pollution-degree`. Declare the two polarities independently. For each polarity, give the force pin and its Kelvin sense pin, their common fault potential, and the reference nets to measure. Include `<board edge>` to measure the edge at its stated reference voltage. A potential is a number in volts or an object with `min` and `max` in volts. The board edge takes a fixed potential.

This example uses **synthetic 307 V fault inputs** to exercise RSH1 on the public Board 09. Save the declaration beside its schematic, or set `schematic` to a path relative to the declaration.

```json
{
  "schematic": "usbc_pd_power.kicad_sch",
  "shunts": [{
    "ref": "RSH1",
    "polarities": [
      {"name": "input-side open", "force_pin": "1", "sense_pin": "2",
       "sense_net": "/KELVIN_P", "fault_voltage_v": {"min": 0, "max": 307},
       "compare_to_v": {"GND": 0, "<board edge>": 0}},
      {"name": "output-side open", "force_pin": "4", "sense_pin": "3",
       "sense_net": "/KELVIN_N", "fault_voltage_v": 307,
       "compare_to_v": {"GND": 0, "<board edge>": 0}}
    ]
  }]
}
```

```bash
kct creepage usbc_pd_power.kicad_pcb --standard iec60664 --pollution-degree 2 \
  --open-shunt-faults faults.json --format json
```

The report gives the schematic and PCB net for each pin. Optional `force_net` and `sense_net` check the caller's intended assignment. For each polarity, the checker verifies routed pad connectivity and reports gaps, governing voltages, requirements and copper or edge witnesses. An unresolved terminal or comparison makes that case return a failing gate. The other verified comparisons remain in the report. Ordinary current-path declarations supply no fault voltage.

To screen the exposed leads of the fitted component as well as the copper, pass `--assembly-clearance` with a package-lead declaration (`--package-leads FILE`, or `<board>.package-leads.json` beside the board, which activates the screen on its own). The declaration names, per package, the STEP solids that belong exclusively to each pin. Nothing is inferred from pad proximity. The model path must be project-relative.

```json
{
  "version": 1,
  "packages": [{
    "references": ["Q1"],
    "model": "${KIPRJMOD}/to247_leads.step",
    "geometry_basis": "nominal_step",
    "source": "ST STW70N60DM2 rev 4, figure 19 and table 8",
    "pin_solids": {"1": "pin1", "2": ["pin2_shoulder", "pin2_shank"], "3": "pin3"}
  }]
}
```

The report keeps the PCB copper verdict (`board_passed`) apart from `assembly_clearance`. Each component pin pair on an audited net pair is either assessed, with the through-air distance between its mapped solids, the closest points and the model provenance, or `unassessed` with a reason: no declaration, a single fused solid, a missing or non-portable model, or curved STEP geometry. `geometry_basis` distinguishes a `nominal_step` body from a `manufacturer_min` model built at the guaranteed worst-case dimensions. An assessed pin pair below the derived clearance, or below `--min` without a standard, fails the run even when every copper row clears and under `--waive-same-footprint`. An unassessed pin pair never counts as a pass. The screen measures through-air distance between mapped conductor solids only; molded-package surface creepage requires separate evidence.

| Option | Effect |
| --- | --- |
| `--pair`, `--pair-groups` | Repeat either option. Explicit pairs come first, followed by group files in command-line order. Each unordered pair is measured once. The receipt names unresolved pairs and the command exits nonzero. |
| `--open-shunt-faults` | Read the fault declaration from a JSON file. Evaluate each declared force/sense polarity against its comparison nets and optional board edge. The report includes both terminal bindings and a spacing census per polarity. |
| `--assembly-clearance`, `--package-leads` | Add the separate assembly lead screen: the through-air distance between the lead solids each pin is mapped to, per component pin pair on an audited net pair. `--package-leads` reads the declaration from JSON and implies the screen; `<board>.package-leads.json` beside the board is picked up automatically. A malformed declaration, or a selector naming a footprint, pad or STEP solid that does not exist, exits nonzero. |
| `--net-class`, `--net-class-map` | Set the high-voltage class for the census (default `HV`) and optionally supply net-to-class assignments. |
| `--min` | Set a creepage minimum in mm. When combined with a standard, the higher creepage requirement governs each pair. |
| `--standard`, `--pollution-degree` | Select `iec60664` or `iec62368` and pollution degree 1, 2 or 3 for table-derived requirements. |
| `--working-voltage`, `--voltage-map` | Supply RMS working voltage in volts or a JSON map of net potentials for per-pair requirements. |
| `--census-threshold` | Add nets to the voltage-map census when their potential differs from the board-edge reference by at least this many volts (default 30). |
| `--material-group`, `--insulation`, `--overvoltage-category` | Set the material group, insulation type and overvoltage category for the selected standard. |
| `--rated-supply-voltage`, `--recurring-peak-voltage` | Override the line-to-neutral rated supply voltage (V RMS, Table F.1 impulse) and/or recurring peak voltage (V peak, Table F.8 steady-state) used for derived clearance; creepage still keys on RMS working voltage or pair `|dV|`. |
| `--order-thickness-mm` | Use the purchased board thickness in mm for paths between board faces. |
| `--mfr` | Manufacturer profile whose published outline tolerances the `--outline-process` screen reads (for example `jlcpcb`, `jlcpcb-tier1`). Defaults to the project's `target_fab`, otherwise `jlcpcb`. |
| `--outline-process` | Screen every conductor-to-edge row against the external Edge.Cuts profile contracted inward by the fab's published tolerance for `cnc_regular`, `cnc_precision` or `vcut` (#10929). Each separate board, including one nested inside a panel window, is contracted on its own; slots and cutouts stay at artwork geometry and unclosed linework fails closed. Off by default; `project.kct` can also activate it. |
| `--waive-same-footprint`, `--waive-attach-zone` | Apply the selected waiver to eligible same-footprint pad pairs or rated-footprint attach zones. A separate board approach or a failing gap outside the zone still counts. |
| `--exceptions` | Read reviewed, metric-specific exceptions for named footprint and pad pairs from JSON. |
| `--format`, `--witness` | Select table or JSON output. Add the closest-point witness to the table. JSON includes the witness for measured pairs. When an inner layer binds a conductor pair, the table prints the direct copper gap on each outer face under that row without `--witness`. |

---

### `finished-width`

Compare the submitted copper with an upper finished trace-width model. KiCad checks shorts and clearance independently of voltage. Each named voltage map also runs the selected-pair creepage and air-clearance census. The JSON receipt goes to standard output.

```bash
kct finished-width board.kicad_pcb --mfr jlcpcb \
  --pair RAIL RETURN --state operating=operating.json --state idle=idle.json
```

For a Gerber cross-check, add `--upper-board` with a new path, e.g. `--upper-board inspection.kicad_pcb`, and plot the saved board with its existing zone fills. The command writes a new file even when the screen reports a spacing or branch failure. The SHA-256 of that file is recorded in `cases.upper.sha256`. The file is diagnostic artwork for inspection and comparison, not a fabrication artifact. Use the original project rules if you run additional native checks.

Each voltage map uses the `kct creepage --voltage-map` format. To use one checked-in selection across states, repeat `--state` and pass `--pair-groups isolation.json` using the `groups` and `comparisons` format above. You can repeat and combine `--pair` and `--pair-groups`. Explicit pairs come first, followed by the group files in command-line order. Omit the states and both pair selectors for a physical-only screen.

| Option | Effect |
| --- | --- |
| `--mfr`, `--order` | Choose the manufacturer profile (default `jlcpcb`) or supply its order-confirmed upper tolerance and source in JSON. |
| `--project`, `--allow-default-rules` | Select a KiCad project and its sibling rules, or explicitly use KiCad defaults on a board without rule sidecars. |
| `--state` | Supply one `NAME=VOLTAGE_MAP.json` per electrical state. |
| `--pair`, `--pair-groups` | Select two named nets or expand a group file. The same selection applies to every state at both widths. |
| `--pair SRC '<board edge>'` | Also screens the conductor-to-edge row against the external Edge.Cuts profile contracted inward by the fab's published outline tolerance (#10929). Without further input the process is `cnc_regular` (0.2 mm); there is no opt-out. The row passes only if both the artwork measurement and the contracted-perimeter measurement clear their bounds, so a board can pass at artwork and exit 1 at the contracted outline. Slots and cutouts stay at artwork geometry, and unclosed linework fails closed. |
| `--standard`, `--pollution-degree`, `--material-group` | Select the electrical spacing standard, pollution degree and material group. The defaults are `iec60664`, 2 and `IIIa`. |
| `--insulation`, `--overvoltage-category` | Select insulation type and overvoltage category. The defaults are basic and II. |
| `--order-thickness-mm` | Set the purchased board thickness in mm for cross-face electrical measurements. |
| `--mask-registration-mm` | Supply an optional finite, nonnegative radial mask-registration allowance in mm for reinforcement strip-backing envelopes (default: omitted; no registration assumption). |
| `--format` | Write the JSON receipt to standard output. |

JLCPCB's published +20% upper width applies to the standard and Capability Plus profiles. An order-confirmed upper tolerance can be supplied with `--order order.json`. For example, an order that guarantees a 5% upper bound can record this contract as follows. [JLCPCB capabilities](https://jlcpcb.com/capabilities/pcb-capabilities/)

```json
{"manufacturer":"jlcpcb","plus_pct":5,"basis":"order_confirmed","source":"Fabricator confirmation for order 123","retrieved":"2026-11-28"}
```

The order file may also carry two optional copper-gap thresholds in millimetres, each bound to the stage it describes: `min_artwork_gap_mm` is the fabricator's submitted-artwork minimum and gates the nominal case; `min_finished_gap_mm` is an independently confirmed minimum finished gap and gates the upper case. Both share the order's `basis`/`source`/`retrieved`.

```json
{"manufacturer":"jlcpcb","plus_pct":5,"basis":"order_confirmed","source":"Fabricator confirmation for order 123","retrieved":"2026-11-28","min_artwork_gap_mm":0.15,"min_finished_gap_mm":0.14}
```

The order file may also set the outline screen used for `<board edge>` pairs (#10929): `outline_process` (`cnc_regular`, `cnc_precision` or `vcut`, default `cnc_regular`) selects the profile's published tolerance; `outline_tolerance_mm` overrides that figure with an order-confirmed overall dimensional tolerance; `copper_to_profile_registration_mm` supplies a fab-guaranteed copper-to-profile registration and supersedes the published tolerance, and it requires a nonempty `copper_to_profile_registration_source` (the source field is rejected without the figure). `outline_tolerance_mm` and `copper_to_profile_registration_mm` are mutually exclusive, and both figures must be finite, nonnegative millimetre values. A registration guarantee is never a capability-page figure, so cite the fabricator's confirmation.

```json
{"manufacturer":"jlcpcb","plus_pct":5,"basis":"order_confirmed","source":"Fabricator confirmation for order 123","retrieved":"2026-11-28","outline_process":"cnc_precision","copper_to_profile_registration_mm":0.05,"copper_to_profile_registration_source":"Fabricator confirmation for order 123"}
```

Each case then carries a `copper_gap` block: a net-independent census of open slits on the unioned per-layer copper, same-net and unlike-net, zone fills included, with layer, nets, witnesses, closest boundaries and the applied width tolerance per finding. `artwork_gap` measures the nominal artwork against the submitted-artwork minimum. `finished_gap_observed` lists upper-case same-net gaps below that same minimum with a count and distance histogram and never gates: an artwork minimum is not a finished-gap contract. `finished_gap_requirement` measures the upper geometry against the confirmed finished-gap minimum and fails the case below it. Incomplete coverage (an unfilled zone, an unsupported pad shape) fails closed. Without both fields `copper_gap` is `{"status": "not_supplied"}`.

The screen widens straight and curved track copper equally on both sides of each centerline on its own layer. It copies the board and project rules to temporary directories. Pads, vias, copper artwork, saved zone fills and mask apertures retain their submitted sizes. Mask bridges and opens are reported separately. Pad etch, mask registration, plating and lower-width ampacity require separate checks.

Before any case is screened, a staged `.kicad_dru` is proven to load in KiCad's native rule engine (#11448). `kicad-cli` discards a rules file it cannot compile without a message and judges the `.kicad_pro` rules alone, so one malformed rule could otherwise pass a board whose independent custom clearances were never enforced. The screen stages a private copy of the file with an appended canary rule beside a one-track board on the same pinned `kicad-cli`; the file counts as loaded only when the canary fires. The receipt records the result in `custom_rules`: `status` is `compiled` with the file path and SHA-256, `not_supplied` when no `.kicad_dru` was staged (no probe runs), or `failed` with an `error` naming the static finding (a UTF-8 byte-order mark, a missing `(version N)` header, a `;` comment, a `=~ /regex/` condition, a parse error, an unknown constraint or severity) or the single `rule '...'` bisected out as the one KiCad rejects. A failed compilation sets `passed` to `false`, exits 1, and fails both cases even when the native report holds no findings; each case's `physical` block repeats the error in `custom_rules_error`.

With a `current_paths.json` sidecar, the screen stages one lower geometry for each distinct finished-width tolerance and fallback. It uses the same order as `path_ampacity`. A path's declared trace class takes precedence over the sidecar default, followed by the manufacturer profile, unless the board's declared stack is `unmatched` (see `current_paths.design_rules` below), in which case the profile tolerance is withheld and only a sidecar tolerance applies. Each lower geometry starts from the authored track widths and rounds down to KiCad's 1 nm grid. If a modeled track reaches zero on that grid, the command exits 2 before running native DRC. If the fabricator supplies no lower tolerance and the sidecar has none, the receipt identifies the paths for which only nominal and upper geometry were screened.

`current_paths.design_rules` records which profile entry the screen judged against. `layers` describes the board. `stack_resolution` is `declared` when the profile has an entry for the board's declared stack, `fallback` when the board declares no stackup and the 1 oz preset stands in, and `unmatched` when the board declares a stack the profile has no entry for. `copper_oz` is the outer weight of the selected preset. `stackup_outer_oz` and `stackup_inner_oz` are the weights derived from the board's own stackup, each `null` when that copper class is absent or declares no usable thickness: a two-layer board has no `stackup_inner_oz`, and a `fallback` board has neither. `min_clearance_mm` and `min_hole_to_hole_mm` are the selected preset's floors. On an `unmatched` stack the screen applies the preset the profile lookup selects for that layer count and weight, which may not share the board's layer count: JLCPCB has no 8-layer entry, so an 8-layer 1 oz board is judged against `2layer_1oz`. `current_paths.notes` carries a warning that names that preset by its profile key, with the clearance the receipt applied, so the note identifies the selection on every stack. That preset's `trace_width_tolerance` describes another stack's order, so the receipt inherits none of it: only a current-paths sidecar `trace_width_tolerance` can supply a lower bound for the declared stack, and without one its paths are screened at nominal and upper geometry only.

`current_paths.paths` records each path's status, reason, witness and implicated track UUIDs. Its `lower_case` field names the staged lower geometry for that path. Each geometry's record under `geometries` carries `witness`, the rendered `[witness: ...]` text at sheet positions, and `witness_detail`, the structured witness behind it (`{}` when none). A status of `ambiguous` means the screen could not prove a single branch. A status of `unresolved` means either a physical open (no routed copper reaches a terminal, or no continuous copper path joins the endpoints) or a terminal that is physically bonded to routed copper but has no modeled current attachment: an unmodeled bond, not an open circuit and not a measured thermal capacity. Such a terminal attachment carries a `barrel_overlap` witness naming the endpoint, the single track (UUID, layer, endpoints), the drill, the track width, the centre offset and the signed `barrel_overlap_margin_mm` that broke the proof. A proof change appears in `differing_proofs`, which names the `bounds` each differing geometry was judged at and the `witnesses` of every case that carries one, and fails the affected geometry. A witness that differs alone is not a proof change. Determining actual current sharing requires separate analysis. Native DRC and the voltage census run on the nominal and upper geometries. `kct check` evaluates connection and ampacity findings that persist at every width.

When the upper case reports native findings, `cases.upper.physical.finding_groups` groups the clearance rows that together prove one fixed pad-channel deficit: two parallel traces on one layer running between two rectangular pads whose facing edges are parallel to the traces, where the pad walls keep their submitted size while the traces widen, so the span between the pads can no longer hold both traces and their required clearances. The key appears on the upper case only, and only when the geometry and an unambiguous native rule and measurement for each of the three gaps prove such a channel; otherwise it is absent and the findings stand ungrouped. The grouped rows stay in `physical.findings`, and the verdict and exit code never depend on the key. Each group carries `finding_indices`, the positions in `physical.findings` of its pad-trace, trace-trace and trace-pad rows, and `member_count`, their number. Its `channel_deficit` record gives the `layer`; the two `pads`, each as a `pad` reference and number with its `uuid`; and the two `traces`, each by `uuid`, `net`, `nominal_width_mm` and the `corner_width_mm` of the upper geometry. `cross_section_mm` is the pair of sheet-coordinate points, one on each pad wall, where the span is measured, and `overlap_length_mm` is the length over which both pads and both traces overlap. `gaps` lists the three clearances in pad-trace, trace-trace, trace-pad order, each with its two `items` UUIDs, the rule `source` the native report names, `required_clearance_mm` and `measured_gap_mm`. `required_span_mm` is the two upper trace widths plus the required gaps, `nominal_required_span_mm` the same at the authored widths, `available_span_mm` the span between the facing pad edges, and `deficit_mm` the amount by which the required span exceeds it.

When a `<board>.reinforcement.json` sidecar sits beside the PCB, the receipt also carries `reinforcement_backing` (#11467). For each registered run, the screen plots the reviewed (`nominal`) copper and solder-mask films and each applicable minimum-width (`lower`) copper film before drilling—keeping the solder mask, terminal pads and other fixed artwork at their reviewed geometry—and measures the anchor-excluded drawn span against same-face X2 copper attributed to the run's net. A reinforcement sidecar and an applicable manufacturer-profile lower bound suffice without a `current_paths.json` sidecar; when `current_paths.json` is also present, matching runs reuse its staged lower film and cite the tolerance governing the backing tracks (`trace_class`, `order_default`, or `manufacturer_profile`). A width floor may yield to a fallback on those tracks. Conflicting path cases or governing bounds yield `ambiguous_lower_bound`, and a strip with no applicable lower bound yields `missing_lower_bound`. Each run and film record identifies the run, net, face, width case, tolerance and tolerance source, copper and mask member names and SHA-256 digests, `plot_origin_mm`, and any supplied `mask_registration_mm`, and preserves the distinction between `outside_own_net_mm2` (area outside known own-net copper), `unattributed_within_outside_mm2` (area occupied by copper lacking an X2 net attribute), and `uncovered_area_mm2` (confirmed missing backing, `null` when attribution is incomplete). Passing `--mask-registration-mm <MM>` (a finite, nonnegative radial allowance in millimetres) adds a `registration_envelope` measurement alongside `drawn` on both films using a disk buffer of that radius—the union of the drawn span translated by every offset within that radius, not the area exposed at any single offset. Zero reproduces the drawn measurement; omitting the flag leaves `registration_envelope` null and makes no registration assumption. Unavailable cases (missing lower bound, unreadable or unplotted film, unregistered span, or ambiguous strip ownership) report `status: "unavailable"` with `drawn: null` and `registration_envelope: null` rather than a measured zero. Partial backing is a measured observation for engineering review and never changes `passed` or the command exit code; drill subtraction, wire fitting, anchor-aperture backing, thermal performance, solder-joint quality and fabrication or release approval are outside scope.

The receipt includes the process and source, each track's widths and identity, the board and rule hashes, native witnesses, and distances and requirements for each state. A negative signed gap between two straight tracks records overlap in millimetres. Exit 0 means every case passed the selected screens, exit 1 means a case failed or a branch proof changed, and exit 2 means the screen could not run. The native receipt uses the pinned KiCad release. On a host with a different release, run with `KCT_KICAD_DOCKER=1`.

---

### `check`

Pure Python DRC (no kicad-cli required).

```bash
kct check <pcb_file> [options]
```

`kct check --format json` carries top-level `verdict` (`pass`|`fail`|`incomplete`)
and `exit_code` (the process exit code). `summary.passed` is DRC-only: it can be
`true` while `verdict` is `incomplete` (#7230). `meta_checks.incomplete_categories`
lists every category whose check did not complete on this run (`mask_to_copper`,
`dfm_table`, `fab_dfm_parity`), agreeing with `coverage.*.state` — it can be
non-empty while `verdict` is `fail` (#9062). `mask_to_copper` is keyed on
`assessment.coverage`, never `assessment.passed`: a mask check that completed and
found a real violation is a checked row and is not named. One deliberate exception
to full agreement (#8949): an *explicitly requested* mask check that cannot run is
FAILED, so `coverage.mask_to_copper` is `unknown` (and in
`summary.coverage_blocking_unknown`) while the list does not name it — the list is
exhaustive only for default-applied checks. `fab_dfm_parity.incomplete_categories`
names the danger-capable JLCDFM categories with no kct rule (static table data)
plus, since #9234, the categories whose kct check did not complete this run
(`solder_mask_opening_exposing_trace` whenever a default-applied
`mask_to_copper` assessment is incomplete). With `--fab-dfm-result`, a category
whose kct check did not complete is unmeasured in `fab_dfm_parity.comparison`:
`kct_errors` and `kct_warnings` are `null` and `fab_only_danger` is `false`, the
same form a category with no kct rule has, and its stanza row reads
`kct n/a (not measured)`. The recorded fab counts are still reported (#11803).

Exit codes: `0` pass (or `incomplete` with `--allow-incomplete`); `2` the check
ran and the board fails (DRC errors, warnings with `--strict`, an ERC/LVS/manifest
sub-check FAILED) or is incomplete (a sub-check NOT RUN); `1` the tool could not
run (file not found, parse error, usage error). `--drc-only` skips the
ERC/LVS/manifest sub-checks, so none of them can be NOT RUN. It does not gate on
a default-applied `mask_to_copper` check that did not complete either, but it
reports it: `verdict` is `incomplete` with `exit_code: 0`, and the table's
closing line reads `DRC INCOMPLETE` (#11794). See
[Sign-off exit codes](#sign-off-exit-codes).

| Option | Description |
|--------|-------------|
| `--format {table,json,summary}` | Output format |
| `--mfr {jlcpcb,oshpark,pcbway}` | Manufacturer rules |
| `--refill-zones` | Refill zone fills in-place via `kicad-cli pcb drc --refill-zones --save-board` before checking (mutates the board file; kills stale-fill clearance false positives, #4113) |
| `--waivers PATH` | Path to a general `.kct_waivers.json` sidecar (schema v2) waiving findings for any rule (#4417). Auto-discovered next to the board when omitted |
| `--courtyard-waivers PATH` | Path to a `.courtyard_waivers.json` sidecar waiving specific courtyard-overlap pairs (#4137). Auto-discovered next to the board when omitted |
| `--body-envelopes PATH` | Path to a `.body_envelopes.json` sidecar declaring each part's maximum body (circle: centre, diameter, courtyard allowance, drawing ref); the `body_envelope` check reports how far the authored courtyard falls short of containing it (#11232). Entries may also carry optional `legends` (silk text that must stay visible beside the body) and `play_mm` (hole play), which drive `silk_body_visibility` in the `silkscreen` category (#11237). Auto-discovered next to the board when omitted |
| `--require-routing-policy` | Opt-in gate for the `routing_policy` category (#6044): every sensitive net class in the net-class map (`length_critical`, `noise_sensitive`, `length_match_group` or `diffpair_partner` set; pour nets exempt) whose routed nets declare neither `max_vias_per_net` nor `length_constraint.max_length` is an error. Needs a net-class map; without one, or with `routing_policy` deselected, the command exits 1 with a usage error. See [Routing policies](../guides/drc-and-validation.md#cli-routing-policies-routing_policy) |
| `--max-fragment-fraction F` | Opt-in routing-quality gate (#4651): fail (exit 2) when the share of copper segments shorter than 0.25 mm exceeds `F` (0.0–1.0; equal passes). Default: unset (advisory metrics only) |
| `--max-staircase-fraction F` | Opt-in routing-quality gate (#4651): fail (exit 2) when the share of short H/V staircase steps exceeds `F` (0.0–1.0; equal passes). Default: unset (advisory metrics only) |

**Examples:**
```bash
kct check board.kicad_pcb
kct check board.kicad_pcb --mfr jlcpcb --format json
```

---

### `validate`

Validate schematic-to-PCB synchronization.

```bash
kct validate --sync <schematic> <pcb>
```

`--errors-only` is a view filter: the exit code (1 on errors, 2 on warnings
with `--strict`) reflects all findings, and the hidden counts are reported in
`summary.hidden_by_view_filter` (#7230).

Exit codes: `0` in sync (warnings allowed without `--strict`), `1` errors (or
the tool could not run), `2` warnings with `--strict`. `--format json` carries
top-level `verdict` (`pass`|`fail`) and `exit_code` (#7230). See
[Sign-off exit codes](#sign-off-exit-codes).

`kct validate --consistency` treats `--errors-only` the same way: the exit
code (`1` on errors, `2` on warnings with `--strict`) reflects all findings,
and `--format json` reports what the filter hid in
`summary.hidden_by_view_filter` (#11805).

Each footprint's `LCSC`, `MPN` and `Manufacturer` is compared with its
symbol's: a different value is an error and a missing one is a warning, both
reported as `property_mismatch`. `kct create-pcb` copies the fields onto new
footprints, and `kct sync --apply` fills or corrects them on an existing board
(#11596).

**Examples:**
```bash
kct validate --sync project.kicad_sch board.kicad_pcb
```

#### Several checks in one run

`--sync`, `--connectivity`, `--consistency`, `--lvs` and `--placement` may be
given together. Every selected check runs, each exactly as it does alone on
the same arguments, in that order whatever order the flags are written in
(#11793). Earlier releases ran only one of them and reported nothing about the
rest.

```bash
kct validate --sync --lvs --schematic board.kicad_sch --pcb board_routed.kicad_pcb
```

Pass `--schematic` and `--pcb` so every check compares the same pair. The
checks do not all read positional paths the same way (`--sync` takes a
schematic and a PCB, `--lvs` one project file), and inputs that cannot serve
every selected check are an error, never a skipped check.

Exit codes: `1` when any check found errors or could not run, otherwise `2`
when any check exited `2` (warnings with `--strict`), otherwise `0`. Text
output is each check's own report followed by a `VALIDATE: PASSED` or
`VALIDATE: FAILED` block with one line per check.

`--format json` writes one document: each check's own document, unchanged,
under `checks.<name>` (`sync`, `connectivity`, `consistency`, `lvs`,
`placement`), each check's exit code under `check_exit_codes`, and the
combined `verdict` (`pass`|`fail`) and `exit_code`. If a selected check cannot
run, stdout stays empty and the reason is on stderr. A run with one mode flag
writes that check's document alone, as before.

#### Repeated circuit channels

Use `--channel-intent` when a project specifies what each repeated circuit must contain.
It checks a native schematic or KiCad S-expression netlist and the PCB independently.
Schematic input requires `kicad-cli` to export the current design with resolved
project variables, placement annotations and net names. An existing exported
netlist can be checked without KiCad installed.
Run sync and copper LVS separately to check agreement and physical connectivity.

```bash
kct validate --channel-intent intent.json bank.kicad_sch bank.kicad_pcb
kct validate --channel-intent intent.json --netlist bank.net --pcb bank.kicad_pcb --format json
```

In the declaration, each role specifies a `value`, a `pins` map from pin numbers
to net aliases, and optional `fields` such as `{"LCSC": "C106248"}`. Each instance
binds every role to a unique component reference and every alias to a board net
name. List channel-local aliases in `private_nets` to require a distinct net for
each binding. Other aliases may share a board net, as adjacent series taps do.
Use exact KiCad strings, including units and sheet paths. See the
[two-channel declaration](../../tests/fixtures/channel_intent/intent.json).

Exit code 0 means all declared pins and fields matched, 1 means mismatches,
and 2 means an input or declaration error. Each finding identifies the source,
instance, reference, pin or field, and expected and observed values. A missing
component produces one `Reference` finding per affected source. JSON represents
a missing observation as `null`.

#### Firmware target pins

Use `--firmware-target NAME` when two layouts share a revision letter and a
KiCad basename but wire the same MCU pins differently, so the image built for
one must not be run on the other (#11159). It checks the pins a `.kct` spec
declares for the named target against the schematic netlist and the PCB
independently. The target is always named; nothing is inferred from the
project basename or the revision letter. Schematic input requires `kicad-cli`
to export the design; an existing exported netlist can be checked without it.

```bash
kct validate --firmware-target relay-free project.kct
kct validate --firmware-target k1-diagnostic project.kct other.kicad_sch other.kicad_pcb
kct validate --firmware-target relay-free project.kct --netlist board.net --pcb board.kicad_pcb --format json
```

Without explicit paths the spec's `project.artifacts` name the schematic and
the board (`pcb_routed` is preferred over `pcb`). In the spec, `firmware.targets`
each carry a `name` and `pins`; `firmware.shared_pins` apply to every target,
so both images can share identical ADC, fault and gate assignments:

```yaml
firmware:
  shared_pins:
    - {ref: U1, pin: 10, net: ADC_SENSE}
  targets:
    - name: relay-free
      pins:
        - {ref: U1, pin: 20, no_connect: true}
        - {ref: U1, pin: 1, no_connect: true}
    - name: k1-diagnostic
      pins:
        - {ref: U1, pin: 20, net: CHARGE_REQ}
        - {ref: U1, pin: 1, net: BUS_CONTACT_N}
```

Each pin declares a `net` or `no_connect: true`, never both. Net names are
exact KiCad strings, including a leading `/` for a root-sheet local label.
An intentional no-connect is established only by the native node's electrical
type carrying `no_connect`; a generated `unconnected-(...)` net name, or the
board pad's copied `pintype`, never establishes one. KiCad may assign the
isolated PCB pad the same generated no-connect net as the schematic. The
check accepts that representation when the net belongs to that pad alone
and has no assigned tracks, arcs, vias or copper pours. Exit code 0 means every
declared pin agreed on both artifacts, 1 means mismatches, and 2 means an
input or declaration error. Each finding reports the target, reference, pin,
native pin function, expected net or `no-connect`, the separately observed
schematic and board values, and one `reason`:

| `reason` | Meaning |
|----------|---------|
| `missing_symbol` | The schematic has no component with that reference |
| `missing_pin` | The symbol has no pin with that number |
| `missing_footprint` | The board has no footprint with that reference |
| `missing_pad` | The footprint has no pad with that number |
| `no_connect_marked` | A signal is required, but the schematic marks the pin no-connect |
| `net_mismatch` | A required net, or a required no-connect, is not what the design has on either artifact |
| `floating_unmarked` | The target expects no-connect, but the pin floats without an intentional marker |

---

### `audit`

Manufacturing readiness audit: ERC, DRC (internal engine plus kicad-cli
geometric DRC), schematic-PCB sync, connectivity, manufacturer compatibility,
HV isolation and a cost estimate, rolled up into one verdict.

```bash
kct audit <project.kicad_pro | board.kicad_pcb> [options]
```

| Option | Description |
|--------|-------------|
| `--format {table,json,summary}` | Output format (default: table) |
| `--mfr`, `-m MFR` | Target manufacturer (default: the board's `project.kct` `target_fab`, else `jlcpcb`) |
| `--layers N`, `-l` | Layer count (auto-detected by default) |
| `--copper OZ`, `-c` | Copper weight in oz (default: 1.0) |
| `--quantity N`, `-q` | Quantity for the cost estimate (default: 5) |
| `--skip-erc` | Skip ERC (PCB-only audits) |
| `--pcb PATH` | Override the auto-detected PCB path |
| `--strict` | Exit 2 on a `warning` verdict |
| `--net-class-map PATH` | Net-class sidecar (enables the diff-pair DRC rules) |
| `--hv-*` | HV isolation (creepage/clearance) audit; see `kct audit --help` |

The verdict is `ready`, `warning` (review recommended, including a gate that
could not verify) or `not_ready`. Exit codes: `0` `ready` (or `warning` without
`--strict`); `2` `not_ready`, or `warning` with `--strict`; `1` the tool could
not run (file not found, wrong file type, audit crash). `--format json` keeps
the top-level `verdict` (`ready`|`warning`|`not_ready`) and adds `gate_verdict`
(`pass`|`fail`) and `exit_code`, the process exit code (#7230). See
[Sign-off exit codes](#sign-off-exit-codes).

---

## Repair Commands

### `fix-drc`

Automated DRC violation repair. By default it repairs clearance violations by
nudging traces, drill-clearance violations by de-duplicating or sliding vias,
mask-to-copper findings when the report carries them, and same-net
`physical_copper_gap` slits when the report carries them. `--only` restricts
the run to a single repair pass:

| `--only` value | Repairs |
|----------------|---------|
| `clearance` | Copper-clearance violations between tracks, vias and pads (nudge traces) |
| `drill-clearance` | Hole-to-hole clearance violations (de-duplicate or slide vias) |
| `mask-copper` | Same-net copper inside the error band beside its own pad's mask opening: a track entering off-centre, a pass-through, a redundant edge fragment, a pad's own pour (see below) |
| `copper-gap` | Same-net `physical_copper_gap` slits: a via beside its own pad, a track tangent to its own via, or a short trace shelf at a routed branch (see below) |
| `redundant-copper` | The `redundant_copper` warnings `kct readiness` refuses: a track hidden under a longer collinear one, a staircase, a detour (see below) |
| `acute-branch` | The `sharp_trace_corner` junctions where a tap meets the side of a same-net carrier at an acute angle (see below) |

```bash
kct fix-drc board.kicad_pcb --only mask-copper --dry-run
kct fix-drc board.kicad_pcb --only copper-gap --dry-run
kct fix-drc board.kicad_pcb --only redundant-copper --mfr jlcpcb-tier1
kct fix-drc board.kicad_pcb --only acute-branch --mfr jlcpcb-tier1
```

Without `--drc-report`, the mask-copper, copper-gap, redundant-copper and
acute-branch passes detect their findings themselves by running the
pure-Python `kct check` on the board. For
the other `--only` values (and the default set), detection resolves in order:
`--drc-report` if given, else kicad-cli's DRC if it is installed, else the
pure-Python checker.

`mask-copper` addresses the same-net error classes of the `mask_to_copper`
check (see the [mask-to-copper guide](../guides/mask-to-copper.md)): a track
that enters its own pad off-centre is re-centred, a pass-through track or via
beside its own pad's opening is moved clear of it, a redundant same-net edge
fragment on its pad is removed, and a pad thermally joined to its own pour
with a relief gap narrower than the band the rule examines gets a wider
pad-level thermal gap (the fill changes on the zone refill that follows).
Detection uses `kct check`'s rules, not kicad-cli, and the pass also runs in
the default set when the report carries such findings. Because the repairer
cannot run the native mask assessment, a move is kept only when a post-save
`kct check` re-check confirms it; otherwise
it is reverted and reported as unrepaired with a reason:
`finding_not_cleared` (the finding is still present), `new_mask_finding` (the
move exposed a new finding on the moved segment or its pad) or
`recheck_unavailable` (the re-check could not run — an unverified move is
never kept). A jog slide that needs the end of a run an earlier move of the
same pass already edited is deferred to the next pass, so a board that mixes
an own-pad exit with a jog leaving it needs `--max-passes 2` or more.

`copper-gap` addresses the same-net classes of `physical_copper_gap` (the fab
cannot see nets, so a sub-spacing slit between two shapes of one net still
fails the board): a via beside its own pad is moved along the pad-centre ray
until the gap clears the finding's required value (or snapped to the pad
centre when the profile declares a via-in-pad process), and a track tangent
to its own via has the via snapped onto the track's centreline so the copper
fully merges. A track-track slit between a trunk segment and a short same-net
staircase leaving one of its ends (a "shelf" at a routed branch) is repaired by
replacing that branch chain with a straight or 45-degree-plus-H/V shortcut that
keeps the trunk node, the branch's far end and the chain's first and last
widths (at most one width step). The shelf is the shorter of the finding's two
segments; the chain is at most eight segments. A pad, via, tap, layer change
or reinforcement endpoint on an interior node protects the chain
(`protected_pad`, `protected_via`, `protected_tap`, `protected_layer_change`,
`protected_reinforcement`), a locked segment is never rewritten
(`locked_segment`). Group members and generator-owned tracks retain their IDs
(`group_member`, `generator_owned`). A shortcut must keep contact with same-net
copper anywhere along the removed chain. The new copper must clear all
foreign copper (`would_violate_clearance`) and the rewrite must introduce or expose no slit below the
finding's required value (`gap_not_cleared`) under the physical-gap rule's own
copper model; `--dry-run` lists the shelf and both end nodes. The shortcut
changes the branch's routed length, so length-constrained nets need the same
review as for a via move. Different-net gaps, zone fills, pad-pad pairs and
other track-track pairs
are never touched and are listed as unrepaired with a reason; a move that
would crowd foreign copper or drill too close to another hole is declined,
and same-net track ends anchored at the via move with it. A via move
therefore changes the length of the tracks attached to it, so a net under a
length or skew constraint (a differential pair or match group sitting at its
limit) can flip a timing check even though the slit itself is repaired — the
per-move validation checks clearance and hole-to-hole spacing only and cannot
see a pair-level property such as skew. Detection and the
post-repair re-check use `kct check`'s rules with the stackup's fab-view gap
bands resolved (kicad-cli has no such rule), and the pass also runs in the
default set when the report carries such findings.

`redundant-copper` (Issue #10667) clears the trace-quality warnings the
readiness gate refuses without a per-rule acknowledgement: a
`redundant_copper_covered` track is removed and the covering track is *not*
split, so no tap becomes an explicit acute junction (the new
`sharp_trace_corner` findings `kct pcb prune` leaves behind), and a
`redundant_copper_staircase` or `redundant_copper_detour` chain is replaced by
a path of axial and 45-degree legs at the chain's widest width. Near a
same-net junction, the repair can split a leg to follow existing copper.
It checks the resulting junctions for new sharp corners and reuses any
matching same-width leg. Before an edit is applied it
must pass the rule's own gates -- clearance at the net-class pair requirement,
mask-opening zones, terminal contact, the physical-gap slit oracle -- plus the
acute-corner test `sharp_trace_corner` applies, so a chain whose only shorter
paths open a 45-degree corner at a tap is never rewritten. A chain the rule cut
at a tap either replaces its cut segment whole, running on through the tap so
the tap stays mid-span, or is trimmed at the tap, whichever is corner-clean.
Locked, generator-owned and grouped copper is never touched
(`locked_segment`, `generator_owned`, `group_member`), and a differential-pair
member's rewrite may not widen the pair's length skew (`would_widen_pair_skew`).
What the gates cannot see is judged on the saved, refilled board: `kct check`'s
rule set with the mask assessment and native DRC must report nothing new next
to the edit's copper -- no error, and no new `sharp_trace_corner` /
`track_dangling` / `physical_copper_gap` warning; with `--no-new-warnings`, no
new warning of any rule. An edit that fails is put back copper-for-copper and
the chain's next legal path is planned in its place; a covered edit whose
removal left a stub dangling widens to take the stub off when the stub's copper
lies inside same-net copper that stays. Findings still on the final board are
reported with the last reason (`new_sharp_trace_corner`, `new_track_dangling`,
`new_mask_to_copper`, `new_drc_error`, `native_open`, `pad_connection_lost`,
`recheck_unavailable`) and make the exit 2. A new `mask_to_copper` *warning*
does not refuse an edit unless `--no-new-warnings` is given, as for
`mask-copper` itself. `kct readiness` runs the repair immediately after
`dedupe`, while covering tracks are still whole. It records `not-needed`
when there are no targeted findings, then runs `prune` and
`optimize-traces --drc-aware`. The `prune`
and `optimize-traces` steps are kept only when they add no `sharp_trace_corner`
or `redundant_copper` finding: both verify with native DRC, which accepts the
explicit acute junction a split covered track becomes, so a pass that would
add one is put back (`not-applied`, with what it would have introduced).

`--format json` reports each unresolved acute tap or junction in
`acute_branch.unrepaired`, with its net, layer, KiCad sheet coordinates in
millimetres, witness and repair refusal reason.

`acute-branch` (Issue #10732) rewrites the *tap* of a `sharp_trace_corner`
junction where a track meets the side of a same-net carrier at an acute angle
(a 45-degree entry into a straight run), so that it meets the carrier at a
right angle. The carrier, its other taps and the tap's anchor, width, net and
layer stay as they are. When the anchor lies over the carrier the tap becomes
one straight perpendicular leg; otherwise it keeps its own bearing for a first
leg and turns onto the perpendicular for the last one, landing as near the
anchor's perpendicular foot as the carrier allows: inside its extent by half
the tap's width, a tap width from every other track that meets it. The carrier
is read with the rule's own junction search at the reported vertex, so a
carrier split at an explicit vertex is followed through the split, and no
coordinate is hand-picked. A two-segment fold-back or two carriers crossing
have no tap to rewrite (`no_carrier`, `no_branch`); a locked tap is left alone
(`locked_segment`). Each candidate must clear foreign copper at the net-class
pair requirement (`would_violate_clearance`), keep new copper out of pad
mask-opening zones (`new_copper_in_mask_zone`), open no physical-gap slit
(`would_open_copper_slit`), pass `sharp_trace_corner`'s own test at every new
vertex, including a kept track that meets a new leg mid-span
(`sharp_corner_45deg`), name no `redundant_copper` finding
(`new_redundant_copper_staircase`, `new_redundant_copper_detour`,
`new_redundant_copper_duplicate`: a right-angle entry that turns the tap's own
feeding tracks into a staircase is refused, not traded), and not widen a
differential pair's length skew (`would_widen_pair_skew`). Two taps of one
vertex are planned in whichever order rewrites both. The transaction is the
redundant-copper one: `kct check`'s rule set with the mask assessment and
native DRC must report nothing new next to the edit on the saved, refilled
board -- no error, and no new `redundant_copper` / `track_dangling` /
`via_dangling` / `physical_copper_gap` warning (any new warning with
`--no-new-warnings`) -- and the edited nets' pads must stay in their groups. A
failed edit is put back copper-for-copper and the tap's next landing is planned
in its place; what remains is reported with its last reason and makes the exit
2.

---

### `repair-plane-split`

Repairs the `plane_split` advisory (Issue #11100): a copper pour that other
nets' tracks cut into several pad-bearing pieces is rejoined by moving the
shortest eligible span of a signal track to the other outer layer between two
vias placed exactly on the span's own endpoints -- the via-centre contact
`kct route-link` between hand-chosen vias used to miss by 0.25 mm. Nothing is
hand-picked: the pieces are counted with the check's own machinery at the
clearance the fill will keep (the zone's, or the project's rule for the pair
when it is larger, so a neck under the zone's `min_thickness` is never
planned), and the spans that cross between two pieces are tried shortest
first. A span is refused when its track is locked, generator-owned or in a
group, when the net is a differential pair, when a via would land on a pad or
in a rule area, or when the via, its hole or the replacement path would crowd
foreign copper, a hole or the board edge; the split pour must lose a piece and
no other pour may gain one. Every transfer the geometry allows is then scored
on a saved, refilled copy -- native DRC (violations and opens) and `kct
check`'s own rule set with `--mfr` -- and put back when any count rises.
If a transfer exposes a track staircase at one of its endpoints, the command
can repair that staircase and recheck both edits together. The action's
`staircase_cleanup` field lists the tracks removed, trimmed and added.

A chain that reaches the pour through a layer-change via with one track on
each outer layer can also start at that via (Issue #11283): the via is
relocated along its own track to where the span ends and its back track is
re-routed from the via, pad or branch it is anchored to, so no stub is left
where the via stood and no second via is needed. The via is never moved when
it is locked, generator-owned or in a group, nor when either side is a
junction. When the node it would land on is too tight, it slides on along
its own track to the first point where it fits and that segment is cut
there, its far part staying as the stub. Where the span ends at a node that
already carries a same-net through via, the move lands on that via and adds
none (Issue #11330). Such an action reports
`action: relocate_via` and the via it removed in `removed_vias`.

Two more moves come from the board itself when no span rejoins the pieces
(Issue #11306). A signal run that leaves a *through-hole* pad -- the pad is on
both outer layers -- can move whole, anchored on the pad: the new path leaves
the pad centre with a straight escape leg before its 45-degree leg, and the
one new via goes on the first node of the run where it fits, so the stubs to
the far pad stay. And a differential-pair member's *layer-change via* may
slide along its own track when the slide keeps the net's copper length
exactly (a monotone 45-degree staircase is as long as the shortest path that
replaces it), so the pair's skew is untouched; pair members are still never
transferred. If the slide alone rejoins the pieces, the referee scores it.
Otherwise the planner searches for a transfer on the staged board, and the
referee scores both edits together. The `slide_via` action
names the via's old and new position and `removed_vias` the vias it took off;
a dry run reports the same moves with the input untouched, and positions are
sheet coordinates as KiCad shows them.

```bash
kct repair-plane-split board.kicad_pcb --dry-run
kct repair-plane-split board.kicad_pcb -o board-repaired.kicad_pcb
kct repair-plane-split board.kicad_pcb --exclude-net VBUS --format json
```

| Option | Meaning |
|--------|---------|
| `-o`, `--output` | Output file (default: overwrite the input). The output is refilled under the input's project rules; copy its `.kicad_pro` / `.kicad_dru` beside it to keep them |
| `--dry-run` | Plan and report with the geometric gates only; nothing is written and no referee runs |
| `--format` | `text` (default) or `json` |
| `--mfr` | Manufacturer whose rules score `kct check`'s findings and size a via when the board shows none (default: `jlcpcb`) |
| `--layers` | Copper layers for the manufacturer rules (default: the board's) |
| `--max-transfers` | Transfers to keep at most (default: 8) |
| `--max-span-mm` | Longest span of track one transfer moves (default: 15) |
| `--net` | Only this signal net may be transferred (repeatable) |
| `--exclude-net` | Never transfer this signal net (repeatable) |
| `--no-rule-set` | Referee with native DRC only |
| `--quiet` | Suppress the text report |

The report lists every split, each transfer kept, each split left alone with
the binding reason, the contacts of every piece before and after, and -- when
kicad-cli ran -- the contacts of every plotted (refilled) region before and
after plus the referee's scores, so the remaining strict findings are read
off the same run. Without a working kicad-cli nothing is edited. Exit status
is 0 when every split is repaired (or there was none) and 2 when splits
remain or the board could not be refereed.

---

## Manufacturing Commands

### `bom`

Generate bill of materials.

```bash
kct bom <schematic> [options]
```

| Option | Description |
|--------|-------------|
| `--format {table,json,csv}` | Output format (default: table) |
| `--group` | Group identical components |
| `--exclude PATTERN` | Exclude by reference (can repeat) |
| `--include-dnp` | Include DNP (Do Not Place) parts |
| `--sort {reference,value,footprint}` | Sort order |
| `--output`, `-o` | Output file |
| `--check-availability` | Check stock availability from LCSC/JLCPCB |
| `--no-cache` | With `--check-availability`, bypass the parts cache and fetch live |
| `--validate` | Validate BOM against the JLCPCB/LCSC parts library for assembly |
| `--quantity N` | Number of boards (for availability check or validation; default: 1) |

**Examples:**
```bash
kct bom project.kicad_sch
kct bom project.kicad_sch --format csv --group -o bom.csv
kct bom project.kicad_sch --exclude "TP*" --exclude "H*"
kct bom project.kicad_sch --check-availability --quantity 5
kct bom project.kicad_sch --validate
```

---

### `mfr`

Manufacturer tools and design rules.

```bash
kct mfr <subcommand> [options]
```

| Subcommand | Description |
|------------|-------------|
| `list` | List available manufacturers |
| `info` | Show manufacturer details |
| `rules` | Show manufacturer design rules |
| `compare` | Compare all manufacturers side by side |
| `apply-rules` | Apply manufacturer design rules to project/PCB |
| `validate` | Validate PCB against manufacturer rules with the kct DRC engine (no kicad-cli; `kct drc --mfr` is the kicad-cli path) |
| `export-dru` | Export manufacturer rules as a KiCad DRU file |
| `import-dru` | Parse and display a KiCad design rules file |

**Examples:**
```bash
kct mfr rules jlcpcb
kct mfr compare --layers 4
kct mfr export-dru jlcpcb -o jlcpcb.dru
```

---

### `fleet status`

Survey routing and manufacturing readiness across every board in the repo.
Implemented in [`src/kicad_tools/cli/fleet_cmd.py`](../../src/kicad_tools/cli/fleet_cmd.py).

```text
usage: kicad-tools fleet status [-h] [--boards-dir FLEET_BOARDS_DIR]
                                [--format {table,json}] [--ship-only]
                                [--include-stale] [--pattern FLEET_PATTERN]
```

| Option | Description |
|--------|-------------|
| `--boards-dir DIR` | Root containing per-board subdirs (default: `boards`) |
| `--format {table,json}` | Output format (default: `table`) |
| `--ship-only` | Show only ship-ready boards in table output |
| `--include-stale` | (Reserved) treat stale artifacts as not shippable |
| `--pattern GLOB` | Glob to identify the routed PCB inside `output/` (default: `*_routed.kicad_pcb`) |

Each board is scored on net completion, DRC status, presence of the
required manufacturing artifacts (gerbers, BOM, CPL), and the verdict recorded
in `output/readiness.json`: a receipt its producer published as `blocked` is a
`readiness blocked: ...` blocker quoting the receipt's first one (Issue
#10662), an open known defect a `known defect #N` blocker, and ready boards
with only disclosed exceptions/advisories show `YES*` / `known: #N`. A board
is "ship-ready" when every gate is green; otherwise the row lists the first blocker. The
table view summarises one board per line; `--format json` emits the full
per-board breakdown for downstream tooling.

**Examples:**
```bash
# Quick "what's shippable?" overview across the fleet
kct fleet status

# CI-friendly machine output
kct fleet status --format json > fleet.json

# Restrict to a custom layout (boards live under hardware/v2/...)
kct fleet status --boards-dir hardware/v2 --pattern '*-final.kicad_pcb'

# Only show what is ready to ship
kct fleet status --ship-only
```

See also: [Manufacturing Export → ship-ready check](../guides/manufacturing-export.md#are-we-ship-ready-kct-fleet-status).

---

### `readiness`

Run the full manufacturing-readiness / tapeout sign-off for one board and write
the hash-bound `output/readiness.json` evidence the demo gallery validates.
Implemented in
[`src/kicad_tools/cli/readiness_cmd.py`](../../src/kicad_tools/cli/readiness_cmd.py).

`kct fleet status` *reads* stored readiness reports; `kct readiness` is the
command that *produces* one. It orchestrates the engines that already exist —
`kct check`, `kicad-cli pcb drc --refill-zones`, `kct export` and
`kicad-cli sch|pcb export pdf` — and is the scripted equivalent of the
`/kct:manufacturing-readiness` and `/kct:tapeout` skills.

```bash
kct readiness <board-dir|board.kicad_pcb> [options]
```

| Option | Description |
|--------|-------------|
| `--mfr TIER`, `-m TIER` | Fabrication tier (default: discovered from the board's recipe/manifest; never guessed) |
| `--verify` | Verify a finished package without changing shipped files (default) |
| `--generate` | (Re)generate a generic package transactionally; refuses to replace a recipe-finalized package |
| `--assembly` | Full assembly package incl. BOM/CPL procurement identities (default) |
| `--pcb-only` | Bare-board package; makes no component procurement or assembly claim |
| `--output DIR`, `-o DIR` | Manufacturing bundle directory (default: `<pcb-dir>/manufacturing/`) |
| `--sch PATH` | Path to the `.kicad_sch` (auto-detected by default) |
| `--project-root DIR` | Ancestor of the board directory that bounds where out-of-directory dependencies (a schematic hierarchy, sibling `symbols/` libraries referenced as `${KIPRJMOD}/../...`) may be collected from. Only referenced files are staged, hashed (`external_inputs` in `readiness.json`) and archived, root-relative, in `kicad_project.zip`; anything outside it, missing, symlink-escaping or a whole ancestor directory is refused. |
| `--net-class-map PATH` | Net-class map sidecar (auto-discovered by default) |
| `--ack-warnings RULES` | Comma-separated `rule_id`s whose assembly-affecting warnings are explicitly accepted |
| `--known-issue N:SUMMARY:KIND` | Record an open issue (repeatable; KIND `defect`, `exception` or `advisory`, optional `:rule@pad,...` warning-identity allowance, e.g. `:via_at_pad_edge@R3-2`; `!rule@x/y` names one `kct check` error (rule + location in mm, recorded as `{rule, at: [x, y]}` rounded to 0.01) an `exception` accounts for, and the report's errors must match the listed identities exactly, Issue #7355). An open defect makes the board `blocked`; recorded issues carry forward (Issue #7261) |
| `--resolve-known-issue N` | Drop a recorded known issue (repeatable) |
| `--include-tht` | Accept through-hole parts in the CPL (excluded by default only for SMT-only fabs; JLCPCB includes them) |
| `--no-archive` | Skip building `output/manufacturing.zip` |
| `--hv-net-class NAME` | Net-class name identifying high-voltage nets (default: `HV`) |
| `--hv-min MM` | Manual required creepage distance in mm (phase-1; stricter of this and `--hv-standard` governs) |
| `--hv-standard {iec60664,iec62368}` | Derive required creepage AND clearance from an IEC table; requires `--hv-working-voltage`/`--hv-pollution-degree` |
| `--hv-working-voltage V` | RMS working voltage in volts (required with `--hv-standard`) |
| `--hv-pollution-degree {1,2,3}` | IEC pollution degree (required with `--hv-standard`) |
| `--hv-material-group {I,II,IIIa,IIIb}` | Insulation material group by CTI (default: `IIIa`) |
| `--fill-tolerance MM2` | Per-layer filled-copper tolerance for the saved-vs-refilled equivalence check |
| `--format {text,json}` | Output format (default: `text`) |

**Reproducible `gerbers/gerbers.zip`** (Issue #10174): kicad-cli stamps the plot
time into every Gerber, drill and job file, so `--generate` pins that creation
date. With `SOURCE_DATE_EPOCH` unset it uses the fixed constant
`READINESS_GERBER_EPOCH` (1980-01-01T00:00:00Z); a valid `SOURCE_DATE_EPOCH`
overrides it. ZIP members are sorted with fixed metadata, so two generations of
an unchanged board produce byte-identical archives and the manifest SHA-256 of
`gerbers.zip` can be re-checked by regenerating. Only the Gerber plot is pinned:
sign-off timestamps and other bundle files keep their real times, and standalone
`kct export` Gerbers are unchanged.

Gate order is load-bearing: the copper pours are refilled and **saved to the
canonical PCB before both** the native cross-gate and the export, so the bytes
the checkers judged are the bytes the Gerbers come from. Every gate is judged
on the engine's actual findings, never on a subprocess exit code — `kicad-cli
pcb drc` exits 0 with error-severity violations, and a "ran" flag is not a pass.

`ready` is emitted only when every applicable gate passed; otherwise the report
is `blocked` (a gate failed) or `unverified` (a gate could not run), always with
named `blockers`. **The command exits non-zero for anything other than `ready`
and has no flag that produces `ready` on a partial run** — a gate that cannot
run is a blocker, not a waiver.

Exit codes: `0` `ready`; `1` `blocked` or `unverified`; `2` the command could
not run at all (bad arguments, or the KiCad environment was refused and no
evidence was written). See [Sign-off exit codes](#sign-off-exit-codes).

`--verify` and `--generate` are mutually exclusive; `--verify` is the default.
**A bare `kct readiness <board>` verifies an already-generated package — it
never writes gerbers, BOM/CPL or the manifest.** Pass `--generate` explicitly
the first time you produce a package for a board, or whenever the checked
sources have changed and the bundle needs to be rebuilt. `--generate` refuses
to replace a package that a manufacturing recipe has already finalized (use
`--verify` and regenerate through that recipe instead) — see
`_verify_finished_artifacts`/`_gate_artifacts` in
[`readiness_cmd.py`](../../src/kicad_tools/cli/readiness_cmd.py) for the exact
guard.

The conditional `hv_isolation` gate (when the `--net-class-map` sidecar
declares an `HV` net class) runs the same measured creepage/clearance audit
`kct audit --hv-standard`/`--hv-min` uses
(`kicad_tools.audit.check_isolation`) against the checked PCB — a description
of the requirement is recorded in the report but can never by itself produce
`passed`; only a thresholded census bound to that PCB and net-class-map can.

**Several installation states, one receipt (Issue #10782).** A board that is
installed more than once — once with its negative terminal referenced, once
with its positive terminal referenced — is reviewed under one voltage map per
state, and a receipt covering only one of them can sign off a board that fails
under the other. Declare the states in the project TOML (`.kicad-tools.toml` or
`kicad-tools.toml`, found the same way as `[readiness] output_root`):

```toml
[readiness]
output_root = "output"

[[readiness.hv_state]]
name = "negative_ref"
voltage_map = "hv/vmap_negative.json"

[[readiness.hv_state]]
name = "positive_ref"
voltage_map = "hv/vmap_positive.json"
```

`kct readiness <board> --hv-standard iec60664 --hv-pollution-degree 2` then
audits every state against the same checked PCB and settings and records one
entry per state (name, map path, map SHA-256 and that state's isolation result)
in `output/readiness/hv-isolation.json`. `hv_isolation` passes only when every
declared state passes; a failing or unreadable state fails the check (`not_run`
when its map cannot be read) and is named in the detail and blockers.
Declared states run even without an HV net-class sidecar. A state whose map
resolves no HV nets on the checked board cannot pass. Every state's map is
hash-bound in the receipt's `inputs`. A board-local receipt
with an explicit `--project-root` records sibling maps under `external_inputs`
using project-relative paths. `--verify` checks the saved HV evidence against
the generated receipt and compares each state's map path and hash. A map or
declaration that changed since sign-off fails even when the changed map would have passed
on its own. Declared states replace `--voltage-map`; the two cannot be
combined. A project that passes a single `--voltage-map` keeps its existing
receipt and evidence format.

**Cross-face creepage.** Use `kct creepage board.kicad_pcb --min 3.3
--order-thickness-mm 0.80` when ordering a board with a nominal finished
thickness of 0.80 mm. The census uses this value for paths through a bore or
around a slot or board edge. To record the selection for repeated creepage,
audit, repair and route-link checks, put the nominal purchase value in
`project.kct` alongside the board or one directory above it.

```yaml
requirements:
  manufacturing:
    order_thickness_mm: 0.80
```

In a project containing multiple revisions, set `project.artifacts.pcb` or
`project.artifacts.pcb_routed` to the board being ordered. The census uses the
declaration for that board and its routing stages. The explicit CLI value
overrides the project setting for one run. The JSON field
`board_thickness_source` identifies a project selection as `project.kct` and
an explicit selection as `order`. When the PCB header and stackup disagree,
the command reports both declarations and requires the purchase thickness to
resolve a cross-face measurement. Single-face geometry uses no board thickness.

**Derived clearance (IEC 60664-1, issue #7057).** With `--standard` /
`--hv-standard`, the required clearance is
`max(Table F.2[U_imp], Table F.8[V_rms x sqrt(2)], pollution-degree floor)`
for basic insulation, case A, altitude <= 2000 m. `U_imp` is the Table F.1
rated impulse withstand voltage for the working voltage (taken as the
line-to-neutral rated voltage, stepped up to the 50/100/150/300/600/1000 V
row) and the overvoltage category, set with
`kct creepage --overvoltage-category {I,II,III,IV}` or
`kct audit --hv-overvoltage-category {I,II,III,IV}` (default `II`, equipment
fed from the fixed mains installation). For example 230 V at OVC II gives
`U_imp` = 2500 V and 1.5 mm with basic insulation; OVC I 0.5 mm, III 3.0 mm,
IV 5.5 mm. The `kct readiness` HV gate always uses the default `II`. Creepage
is IEC 60664-1:2020 Table F.5 (Table F.4 in the 2007 edition).

**Insulation type (issue #7082).** `kct creepage --insulation
{basic,supplementary,reinforced}` / `kct audit --hv-insulation ...` select the
insulation the barrier must provide; the **default is `basic`** (unchanged
behaviour); reinforced is an explicit opt-in for the mains-to-SELV case.
Reinforced clearance steps `U_imp` up one value of the
Table F.1 preferred series (330, 500, 800, 1500, 2500, 4000, 6000, 8000,
12000 V) before the Table F.2 lookup (clause 5.2.5), so 230 V at OVC II needs
`U_imp` = 4000 V and **3.0 mm**; reinforced creepage is twice the basic
Table F.5 value (clause 6.2). Supplementary insulation uses the basic values.
A `U_imp` already at 12000 V has no next step and fails loud. Both CLIs print
the insulation type they assumed, and provenance records it with the rule
applied (the reinforced rules are marked UNVERIFIED against a controlled copy
of the standard). The `kct readiness` HV gate uses the default `basic`.

**Examples:**
```bash
# Generate the assembly package at the tier recorded in the board's own recipe
kct readiness boards/00-demo --generate

# Re-verify a package already on disk without touching shipped files (default)
kct readiness boards/00-demo

# Bare-board order — no BOM/CPL, no procurement claim
kct readiness boards/04-demo --generate --pcb-only --mfr jlcpcb

# CI use: machine output, non-zero exit unless the verdict is `ready`
kct readiness boards/01-demo --format json > readiness.json

# Accept reviewed silkscreen warnings as an explicit, recorded risk
kct readiness boards/05-demo --generate --ack-warnings silk_over_copper,silk_overlap
```

See also: [`docs/board-json-schema.md`](../board-json-schema.md) for the
`readiness.json` schema and the engine-fingerprint fields this command records.

---

### `stitch`

Add via stitching to power-plane nets. Implemented in
[`src/kicad_tools/cli/stitch_cmd.py`](../../src/kicad_tools/cli/stitch_cmd.py).

```bash
kct stitch <pcb_file> [options]
```

| Option | Description |
|--------|-------------|
| `--net NET`, `-n` | Net to stitch (repeatable). Default: auto-detect power-plane nets from zones |
| `--via-size MM` | Via pad diameter in mm (default: 0.45) |
| `--drill MM` | Via drill in mm (default: 0.2) |
| `--clearance MM` | Minimum clearance from existing copper (default: 0.2) |
| `--offset MM` | Max distance from pad center for via placement (default: 0.5) |
| `--target-layer LAYER`, `-t` | Target plane layer (e.g. `In1.Cu`). Default: auto |
| `--trace-width MM` | Width of pad-to-via trace segments (default: 0.2) |
| `--escape-distance MM` | Max escape trace length for dense IC pads (default: 3.0) |
| `--blanket`, `-b` | Place vias on a grid across zone polygons |
| `--spacing MM` | Grid spacing for blanket stitching (default: 3.0) |
| `--mfr NAME`, `--manufacturer NAME` | Manufacturer profile (e.g. `jlcpcb`, `jlcpcb-tier1`) — overrides `--via-size`/`--drill` |
| `--copper OZ` | Outer copper weight in oz (default: 1.0); selects the correct row from the manufacturer YAML |
| `--dry-run`, `-d` | Show changes without applying |
| `-o`, `--output PATH` | Output file (default: modify in place) |
| `--drc` | Run DRC after stitching (fills zones via `kicad-cli`) |

**Manufacturer-driven via dimensions.** When `--mfr` is set the stitch via
size and drill are resolved from the manufacturer YAML using the board's
actual copper layer count, **overriding** `--via-size` and `--drill`. This
keeps stitching dimensions consistent with the rules the router and DRC are
already enforcing. Use `--copper` to pick the right stackup row (1.0 oz vs.
2.0 oz).

**Examples:**
```bash
# Auto-detect power nets and stitch with default 0.45/0.2 vias
kct stitch board.kicad_pcb

# Use the JLCPCB tier-1 profile (smaller vias, fine-pitch friendly)
kct stitch board.kicad_pcb --mfr jlcpcb-tier1 --copper 1.0

# Blanket-stitch a specific net on a 3mm grid
kct stitch board.kicad_pcb --net GND --blanket --spacing 3.0
```

---

### `build`

One-shot pipeline that runs schematic generation, sync, PCB layout, routing,
stitching, manufacturing artefacts and verification in order. Implemented in
[`src/kicad_tools/cli/build_cmd.py`](../../src/kicad_tools/cli/build_cmd.py).

```bash
kct build [SPEC] [--step STEP] [options]
```

`SPEC` is a positional argument (`.kct` file or project directory). Defaults
to the current working directory if omitted.

| Step (`--step`) | Purpose |
|-----------------|---------|
| `schematic` | Generate `.kicad_sch` from the design spec |
| `erc` | Run ERC against the schematic |
| `pcb` | Generate a fresh `.kicad_pcb` skeleton |
| `sync` | Sync footprints/nets from schematic into the PCB |
| `outline` / `placement` / `zones` / `silkscreen` | Layout-stage passes |
| `route` | Autoroute |
| `stitch` | Add power-plane via stitching |
| `preflight-routing` | **Routing-completeness gate** before manufacturing |
| `verify` | Final connectivity + DRC validation |
| `export` | Emit gerbers / BOM / CPL |
| `all` (default) | Run the whole sequence |

The `preflight-routing` step runs between `stitch` and `verify` in the
default `all` sequence. It re-uses `kct net-status` semantics in-process and
**blocks the build** if any nets are incomplete. Override with
`--allow-incomplete` (advertised; CI-greppable) or the global `--force`. See
[Routing Completeness Preflight](../guides/manufacturing-export.md#routing-completeness-preflight)
for the full semantics.

The outer `kct build` parser is kept in lockstep with the authoritative
inner parser at
[`src/kicad_tools/cli/build_cmd.py`](../../src/kicad_tools/cli/build_cmd.py)
by [`tests/test_build_parser_parity.py`](../../tests/test_build_parser_parity.py),
which fails if a new flag or `--step` choice is added to the inner parser
without also being surfaced on the outer CLI.

**Examples:**
```bash
# Full pipeline driven by the project spec. `SPEC` is positional.
kct build boards/05-bldc-motor-controller/project.kct

# Skip the routing-completeness gate (WIP escape hatch).
kct build boards/05-bldc-motor-controller/project.kct --allow-incomplete

# Run a single stage.
kct build boards/05-bldc-motor-controller/project.kct \
    --step preflight-routing
```

---

### `spec`

Project specification (`.kct`) management — design intent, requirements,
progress, and the per-board **design-decision log**. Implemented in
[`src/kicad_tools/cli/commands/spec.py`](../../src/kicad_tools/cli/commands/spec.py).

```bash
kct spec <subcommand> [options]
```

| Subcommand | Description |
|------------|-------------|
| `init NAME [--template T] [-o FILE] [--force]` | Scaffold a new `.kct` (`minimal`, `power_supply`, `sensor_board`, `mcu_breakout`) |
| `validate FILE` | Validate a `.kct`; reports unrecognized keys as **warnings** |
| `status FILE` | Show phase, checklist completion, and progress |
| `decide FILE --topic T --choice C --rationale R [--alternatives A,B]` | **Append** a design decision to the log |
| `check FILE ITEM` | Mark a checklist item complete |

#### `kct spec decide` — the design-decision log

Records a durable design decision in the `decisions:` list of a `.kct` file:
the topic, the option chosen, the reasoning, and optionally the alternatives
considered. The current design phase and today's date are filled in
automatically.

```bash
kct spec decide boards/00-simple-led/project.kct \
    --topic "Resistor value" \
    --choice "330 ohm" \
    --rationale "Standard E24 value closest to (5V - 2V) / 10mA" \
    --alternatives "300 ohm,360 ohm"
```

**The write is append-only.** The new entry is spliced into the existing
`decisions:` sequence; every other byte of the file — comments, quoting style,
blank-line structure, and any key the `.kct` schema does not define — is left
exactly as it was, and decisions already recorded are never reordered or
rewritten. `.kct` files are therefore safe to hand-edit and safe for an agent to
write to unattended.

`kct spec validate` reports keys it does not recognize as warnings (exit code
still `0` when the spec is otherwise valid). Those keys are **preserved** on
every write — the warning exists so schema drift and typos stay visible, not
because anything is at risk:

```console
$ kct spec validate boards/00-simple-led/project.kct
Valid: boards/00-simple-led/project.kct
Warnings: 8 unrecognized key(s)
  - Unrecognized key (preserved on write): progress.checklist
  - Unrecognized key (preserved on write): requirements.components
  ...
```

> **Not the same as [`kct decisions`](#decisions).** `kct spec decide` **writes**
> the *human* design-decision log inside `project.kct`. `kct decisions` **reads**
> the *machine* placement/routing rationale the optimizer and autorouter record
> next to the board. Different authors, different storage, different lifetimes —
> there is deliberately no `kct decisions add`.

---

## Library Commands

### `lib`

Symbol library tools.

```bash
kct lib <subcommand> [options]
```

| Subcommand | Description |
|------------|-------------|
| `list` | List available KiCad libraries |
| `symbols` | List symbols in a `.kicad_sym` library |
| `footprints` | List footprints in a `.pretty` library directory |
| `footprint` | Show details of a footprint file (`.kicad_mod`) |
| `symbol-info` | Show details of a symbol by name |
| `footprint-info` | Show details of a footprint by name |
| `create-symbol-lib` | Create a new empty `.kicad_sym` library |
| `create-footprint-lib` | Create a new empty `.pretty` library directory |
| `generate-footprint` | Generate a parametric footprint into a `.pretty` library |
| `export` | Export library to JSON |
| `purge` | List unused symbols/footprints in project-local libraries |

**Examples:**
```bash
kct lib symbols Device.kicad_sym
kct lib symbol-info Device.kicad_sym R

kct lib create-symbol-lib MyParts.kicad_sym
kct lib create-footprint-lib MyParts.pretty
kct lib generate-footprint MyParts.pretty soic --pins 8
kct lib generate-footprint MyParts.pretty chip --size 0402 --prefix R --format json
```

**Authoring commands** (`create-symbol-lib`, `create-footprint-lib`,
`generate-footprint`) all accept `--format text|json` (JSON: one document with
`command`, `implemented`, `success` plus `path` and either `symbol_count`,
`footprint_count`, or `name`/`pad_count`/`parameters`). Exit codes: `0`
success, `1` runtime/validation failure (target exists without `--force`,
unwritable path, missing/invalid parameters), `2` usage error.

| Subcommand | Behaviour |
|------------|-----------|
| `create-symbol-lib <path> [--force]` | Appends `.kicad_sym` if no suffix; refuses an existing file without `--force`. |
| `create-footprint-lib <path> [--force]` | Appends `.pretty`; an empty existing directory is fine; a non-empty one is refused. `--force` only permits reusing a directory that already holds `.kicad_mod` files and never deletes anything. |
| `generate-footprint <lib> <type> [options] [--name N] [--force]` | `type` is `soic`, `qfp`, `qfn`, `chip` or `sot`; creates the `.pretty` directory if missing and writes `<lib>/<name>.kicad_mod`. Options: `--pins`, `--pitch`, `--body-width`, `--body-length`, `--body-size`, `--exposed-pad`, `--size`, `--variant`, `--prefix`. Uses the same generator function as `kct footprint generate`. Refuses to overwrite a footprint of the same name without `--force`. |

---

### `footprint`

Footprint generation tools.

```bash
kct footprint <subcommand> [options]
```

| Subcommand | Description |
|------------|-------------|
| `generate` | Generate parametric footprints |
| `promote` | Promote repeated, edited footprint instances into a project-local library (#10903) |
| `check-fit` | Check footprint dimensions against component drawings and fabrication-order tolerances |

Pad-spacing validation and repair live in the top-level
`kct validate-footprints` and `kct fix-footprints` commands.

**`footprint check-fit`** compares the board dimensions with the component drawings and the proposed order in the project spec. Supply the fabricator identifier on the quotation. A custom fabricator can supply order tolerances through the spec. Unassessed dimensions appear in the report. The command returns exit status 0 when the checks complete without a failure, 1 for a failed measurement or an unreadable board, and 2 for a missing or unreadable project spec. The command reads the board and spec without generating an export.

```sh
kct footprint check-fit board.kicad_pcb --mfr custom-shop --spec project.kct --format json
```

**`footprint promote`** -- when a finisher has edited every instance of a
footprint on the board, `kicad-cli pcb drc` reports one `lib_footprint_mismatch`
per instance. The report groups the board's footprints by normalized geometry
(pads, graphics, models; back-side instances de-flipped, every instance
un-rotated, pose / net / field data ignored) and lists each group with its
members, any instance that diverges from its group, and whether the group still
matches its library footprint. It is read-only until `--apply`:

```bash
kct footprint promote board.kicad_pcb                      # report
kct footprint promote board.kicad_pcb --format json
kct footprint promote board.kicad_pcb --apply --group <id> --name Project:CP_Radial_silk
```

`--apply` writes one `.kicad_mod` into `<project>/<Lib>.pretty`, registers the
library in the project `fp-lib-table`, and rebinds the PCB footprints and the
schematic `Footprint` properties together (`--schematic` overrides the
`<board>.kicad_sch` default). It is fail-closed: the library footprint is placed
back at every member's pose and compared layer by layer (copper, mask, paste,
silk, fab) against the board instance, and nothing is written if any layer
differs, a group has a single member, a name collides (without `--overwrite`) or
a schematic symbol is missing. Placement, reference and value text and symbol
links are left untouched; the promoted footprint keeps the lands, the 3D model
and the upstream `descr` / `tags`, and records the source library id in a
hidden field. `--dry-run` runs every check and writes nothing.

```bash
kct footprint generate <type> [options]
```

| Type | Description |
|------|-------------|
| `soic` | SOIC packages |
| `qfp` | QFP packages |
| `qfn` | QFN packages |
| `chip` | Chip resistors/capacitors |
| `sot` | SOT packages |
| `dip` | DIP packages |
| `pin-header` | Pin headers |
| `rpi-hat` | Raspberry Pi HAT: 2x20 header + four mounting holes |

**Examples:**
```bash
kct footprint generate soic --pins 8 --pitch 1.27
kct footprint generate qfn --pins 24 --body-size 4
kct footprint generate --list
```

---

### `parts`

LCSC parts database lookup.

```bash
kct parts <subcommand> [options]
```

| Subcommand | Description |
|------------|-------------|
| `search` | Search for parts |
| `lookup` | Get part details by LCSC number |
| `availability` | Check BOM part availability on LCSC for a schematic |
| `import` | Import a part's symbol/footprint from its datasheet into a library |
| `suggest` | Suggest LCSC part numbers for components without them |
| `alternatives` | Suggest in-stock Basic/Preferred JLCPCB substitutes for an LCSC part from the offline jlcparts catalog (`--limit N`, default 5) |
| `stock` | Query distributor stock and pricing for a manufacturer part number (`-q N` quantity, `--format json`); requires network access to the distributor APIs |
| `cache` | Cache management (`stats`, `clear`, `clear-expired`) |
| `sync-catalog` | Download the jlcparts dataset (~620 MB) into the cache dir for fully-offline lookups (#4117) |

**Examples:**
```bash
kct parts search "STM32F103"
kct parts lookup C8734
kct parts alternatives C123456 --limit 3
kct parts stock AP63203WU-7 -q 5 --format json
kct parts availability project.kicad_sch --quantity 100
kct parts import STM32F103C8T6 --library my.kicad_sym --dry-run
```

#### `parts import`

| Option | Description |
|--------|-------------|
| `--library`, `-l` | Output symbol library (`.kicad_sym`); required |
| `--symbol-lib` | Alias for `--library` |
| `--footprint-lib` | Project footprint library (`.pretty` directory) |
| `--package`, `-p` | Specific package variant (e.g. `LQFP48`) |
| `--layout` | Pin layout style: `functional` (default), `physical` or `simple` |
| `--dry-run` | Preview what would be imported without making changes |
| `--interactive`, `-i` | Deprecated: not implemented; ignored |
| `--overwrite` | Overwrite existing symbols |
| `--format` | Output format (`text` or `json`) |

---

### `datasheet`

Datasheet tools.

```bash
kct datasheet <subcommand> [options]
```

| Subcommand | Description |
|------------|-------------|
| `search` | Search for datasheets |
| `download` | Download a datasheet |
| `convert` | Convert PDF to markdown |
| `extract-images`, `extract-tables` | Extract images / tables from a PDF |

**Examples:**
```bash
kct datasheet search "ATmega328P"
kct datasheet download "ATmega328P" -o atmega328p.pdf
kct datasheet convert atmega328p.pdf -o atmega328p.md
```

---

## PCB Operation Commands

### `route`

Autoroute a PCB. See [Routing Guide](../guides/routing.md) for strategy
choices and worked examples. Implemented in
[`src/kicad_tools/cli/route_cmd.py`](../../src/kicad_tools/cli/route_cmd.py).

```bash
kct route <pcb_file> [options]
```

Common flags (the full surface lives in `kct route --help`):

| Option | Description |
|--------|-------------|
| `-o`, `--output PATH` | Output file (default: `<input>_routed.kicad_pcb`) |
| `--preserve-existing` / `--no-preserve-existing` | Keeps input tracks and vias by default on a board that already has them. Use `--no-preserve-existing` to replace that copper in a full reroute. |
| `--strategy {basic,negotiated,monte-carlo,evolutionary}` | Routing strategy (default: `negotiated`) |
| `--differential-pairs` | Route differential pairs coupled. **Deprecated on the grid engine (#6448)** — warns and is removed one release later; use `--route-engine lattice --strategy basic --differential-pairs` |
| `--trace-width MM` / `--clearance MM` | Trace + clearance overrides |
| `--via-diameter MM` / `--via-drill MM` | Via geometry |
| `--manufacturer NAME` (`--mfr`) | Manufacturer profile for DRC and adaptive rules |
| `--layers {auto,2,4,4-sig,4-all,6}` | Layer stack configuration (default: `auto`) |
| `--min-completion FLOAT` | Minimum completion ratio for success (default: 0.95) |
| `--timeout SEC` / `--per-net-timeout SEC` | Hard total invocation / per-net wall-clock caps. `--timeout` defaults to 90 s when `kct route` runs as a command; the run stops there, returns the best partial board, and prints the nets still open plus the `--resume` command that continues from it. Pass `--timeout 0` for no limit (Issue #11595). A run the budget stops mid-routing is not added to the routing cache: a later hit would publish different copper than the cut run did (Issue #11604) |
| `--search-timeout SEC` | Per-search-stage allocation inside `--timeout` (default: `--timeout`) |
| `--seed N` | Seed Python `random` for reproducible routing (#2589). No effect on `--route-engine lattice` copper, which is deterministic; only UUIDs change (#7580) |
| `--auto-fix` / `--auto-fix-passes N` | Run `kct fix-drc` after routing on DRC failure |
| `--skip-drc` | Skip post-route DRC validation |
| `--no-routing-plan` | Skip the report-only routing-plan stage (on by default; see [`routing-plan.md`](routing-plan.md)) |
| `--plan-gate` | Refuse to start detailed routing (exit 9) when the routing plan reports overflow, printing the per-edge overflow report and its computed relief first. Off by default. Overridden by `--force` |
| `--force` | Route even when the grid resolution exceeds clearance — **and** override `--plan-gate`. Also disables grid/DRC validation, so to simply not gate, omit `--plan-gate` rather than adding `--force` |
| `--diagnose-unrouted-budget SEC` | Time budget for classifying each unrouted connection as `congested` or `blocked` in `--format json` output (default: 20; `0` disables). Also on `route-auto` (Issue #6001). See [Why a connection is unrouted](#why-a-connection-is-unrouted) |

#### Post-route sidecars

Besides the routed `.kicad_pcb`, a successful `kct route` writes several
derived sidecars next to the output board. All of them degrade to a warning
(the route still exits 0) if the output directory is not writable.

| Sidecar | Contents |
|---------|----------|
| `<stem>.net_class_map.json` | The resolved per-net routing classes, for `kct check` auto-discovery |
| `current_paths.json` | The declared branch current-path intent this route validated against |
| `<stem>.routing_plan.json` | The report-only capacity plan — see [`routing-plan.md`](routing-plan.md) |
| `<stem>.access_witness.json` | The ordered commit journal — every copper commit and rip-up, in order, tagged with the pass and iteration that produced it ([`commit-journal.md`](commit-journal.md)) — plus, when the run stranded anything, the replayed per-pad access witness ([`../diagnostics/access-witness.md`](../diagnostics/access-witness.md)) |
| `<stem>.fab_profile.json`, `.kicad_pro`, `.kicad_dru` | The resolved manufacturer tier and its constraint exports |

Every sidecar is keyed to the `--output` stem, so several boards can share one
directory without colliding (Issue #8156). `kct route` no longer writes the bare
`fab_profile.json` / `net_class_map.json`; `kct check` still reads an existing
bare file, but a stem-keyed one wins.

Files `kct route` may create beside `--output`: the routed `.kicad_pcb`;
`<stem>.kicad_pro` / `.kicad_dru` / `.route.json`; the sidecars above
(`<stem>.net_class_map.json`, `<stem>.fab_profile.json`, `<stem>.routing_plan.json`,
`<stem>.access_witness.json`, `current_paths.json`); `<stem>_placement_delta.json`;
and `<stem>_{checkpoint,completed,timeout}_unverified_*` sets. The
`*_unverified_*` sets preserve copper a later checkpoint would overwrite, so they
are never deleted; when a route exits non-zero they are listed on stderr.

The commit journal has no flag: it is always written, because recording is one
list append plus one shallow geometry copy per grid mutation and changes no
copper. It is what lets a later `kct net-status --why` explain a stranded pad
from a *saved* board, where the live router (and with it the commit order) is
long gone.

The sidecar's `witness` block is written only when the run left something
unrouted — a board that routes cleanly gets the journal alone. The block is
produced by replaying the journal against the live grid at the end of the
route, because the clearance resolver that decided each access set is gone
once the router is. `kct route --format json` reports the same block under
`access_witness`.

#### Why a connection is unrouted

When `kct route --format json` leaves connections unrouted, the document adds an
`unrouted` array with one entry per unrouted pad-to-pad connection, plus an
`unrouted_diagnosis` summary (counts, `elapsed_s`, `budget_s`,
`budget_exhausted`). Each entry's `cause` tells you which kind of fix applies
(Issue #5944):

| `cause` | Meaning | Extra key |
|---------|---------|-----------|
| `congested` | The connection routes once every other signal trace is removed, so other nets' copper is in the way. Try rip-up, net reordering, more layers or re-placement. | `contenders`: the nets whose copper lies on that solo path, most-overlapping first. These are the rip-up candidates. |
| `blocked` | There is no path even with all other signal copper removed. Only a placement, keepout, rule or footprint change can fix it. | `blockers`: the objects that close off the endpoint the search could not leave, such as a `pad` (with `ref`/`pin`), a `keepout` (with `bbox`), the `board_edge`, a `pour`, or remaining fixed `copper`. `frontier` names that endpoint. |
| `unclassified` | The budget ran out before this connection, or its solo search hit its time cap. | `note` |

```json
{"net_name": "B", "source_pad": {"ref": "J3", "pin": "1"},
 "target_pad": {"ref": "J4", "pin": "1"}, "cause": "congested",
 "contenders": [{"net_id": 1, "net_name": "A", "cells": 3}],
 "solo_path": {"length_mm": 8.0, "vias": 0}, "search_s": 0.001}
```

The classifier lifts all committed routes off the routing grid and then runs
the router's own A* once per connection. Pads, keepouts, pours and the
board-edge keepout stay in place. Afterwards it re-adds the routes and copies
back the occupancy planes it snapshotted before the lift, so the routing grid
ends bit-identical and the routed board is unaffected. Only nets the JSON
report would list as unrouted are searched: with a placement disposition, just
its eligible nets, and copper retained by `--preserve-existing` counts as
connecting. The pass has a total time limit
(`--diagnose-unrouted-budget`) and a per-connection search cap of 5 s. It shows
up as its own `unrouted-diagnosis` stage in the route deadline supervisor and
in `scripts/research/route_phase_profile.py`. A one-line summary goes to
stderr. Both keys are absent when everything routed, when the output is text,
or when the budget is `0`.

`kct route-auto --format json` reports the same entries per net (Issue #6001):
a partial or failed `nets[]` entry carries its own `unrouted` array and
`unrouted_diagnosis` summary, with the same `--diagnose-unrouted-budget` flag.
The connections are the pad islands the strategy left apart (pads already
joined by the net's existing copper count as one island). route-auto's
strategies route on different grids, so the pass runs on the board loaded the
way `kct route` loads it — every pad, existing track and via, the board-edge
keepout and the keepout rule areas — at the design rules' fine grid
resolution, the one the `hierarchical` strategy searches. When no strategy that ran searched a fine grid (for
example `--strategy global`, whose copper comes from the coarse corridor
planner), each connection is `unclassified` with a `note` that says so.

route-auto never writes copper that shorts another net, violates the
clearance to it or crowds a drilled hole (Issues #6001, #6107, #6122, #6139):

- The `hierarchical` strategy routes on the board as `kct route --nets` loads
  it: every other net's pads (with their real shapes), tracks, vias and arcs
  are obstacles on its grid, so it routes around them. On a schema PCB with no
  board file (library use), it falls back to a grid holding only the net's own
  pads.
- The corridor strategies (`global`, `escape`, `subgrid`, `via_resolution`,
  `multi_resolution`, `full_pipeline`) cannot plan around copper. They warn
  once, like they do for keepout rule areas (#6059).
- Every strategy's output is checked against every other net's pads, tracks,
  arcs (true arc geometry) and vias, and against every drilled hole. Copper
  that touches one, or comes closer than the clearance KiCad requires for
  that pair, is refused and not written. The net fails, and
  the error names the nets and items in the way, for example
  `shorts net(s) '/A' already on the board (e.g. pad R5.1 at (115.000, 108.000) of '/A')`
  or `comes within 0.050 mm of net(s) '/A' (closest: track ...), below the
  board's 0.200 mm clearance`. The diagnosis reports the net in the way as a
  `congested` contender. Under `--strategy auto`, a refused corridor is retried
  with `hierarchical`.

The clearance is the one KiCad's DRC measures, resolved **per item pair**
the way KiCad resolves it (Issue #6122). The last matching `.kicad_dru` rule
wins, overriding the netclass and the board minimum in both directions. If no
rule matches, the requirement is the larger of the two nets' netclass
clearances (from `netclass_assignments` / `netclass_patterns` in the
`.kicad_pro`), floored by the board minimum. Without a project, it is KiCad's
default of 0.2 mm. A rule condition can test `NetName`, `NetClass`, `Type`, `Pad_Type`,
`hasNetclass()` and `isPlated()`, and it can carry a `(layer ...)` clause.
A condition the gate cannot evaluate, such as `insideArea()` or
`intersectsArea()`, is taken conservatively: the gate uses the larger of the
rule's value and the value it would get otherwise, so it can refuse copper
that KiCad would accept, but never the reverse. The `hierarchical` strategy
routes each net at the largest pair clearance it needs from any net on the
board.

Every drilled hole counts too (Issue #6139): NPTH holes and slots, plated pad
drills and via drills. New copper is kept at the board's `hole_clearance` from
each hole's real outline, round or oval. `.kicad_pro` `min_hole_clearance`
sets it (KiCad's default is 0.25 mm), and `.kicad_dru` `hole_clearance` rules
override it. A non-plated slot is board edge to KiCad, so new copper must also
keep `edge_clearance` from it: `min_copper_edge_clearance` (default 0.5 mm) or
`.kicad_dru` `edge_clearance` rules. A new via's own drill is checked against
other nets' copper at `hole_clearance`. Holes of the routed net's own pads and
vias are exempt. Unassigned (net-0) tracks, vias, arcs and zones are not
checked (floating copper is reassigned by connectivity, and a zone refill
clears around the new copper). Net-0 pads, such as no-connect pins and plated
mounting holes, are checked, and so are bare NPTH holes, as holes.

#### Routing around invalid placement

By default, routing excludes each whole net incident to a placement-invalid
footprint, including that net's on-board terminals and coupled partners. Other
requested nets are routed normally. Excluded footprints, pad/net identities and
existing copper remain fixed obstacles; the input file stays unchanged when
writing a separate output file.

A useful partial board is saved before a nonzero exit when requested nets remain
placement-blocked. `--min-completion` cannot turn that result into success.
`--nets` and `--skip-nets` control which invalid nets are requested; selecting
only valid nets can proceed while retaining the excluded-net diagnostics.
All-invalid requests stop before routing. Warning-only courtyard overhangs do
not exclude nets. `--allow-offboard` explicitly bypasses placement exclusions.

For boards with placement-invalid nets, `--format json` includes
`placement_disposition` in the final attempt summary.
`--complete-report PATH` also records this metadata for these boards,
including ordinary routing and early exits. `--export-failed-nets PATH` marks
blocked nets as `placement-invalid, not attempted`, separately from congestion.
See [fixed-copper preservation](../routing-fixed-copper.md) for native refill and
repair behavior.

#### Declared branch current paths (`--current-paths`)

A net's copper is not always electrically homogeneous. `/AC_NEUTRAL` can
carry a 15 A force trunk *and* a zero-cross / INA181 sense tap; a
four-terminal shunt's force and sense pads sit on the **same** net. A single
net-class `target_ampacity` / `trace_width` cannot represent both: sized for
the trunk it obstructs the sense-pad escape, sized for the tap it declares
the power path safe when it is not.

`--current-paths` accepts a JSON sidecar declaring each physical branch by
stable `RefDes.pad` endpoints, with its own continuous current and
reinforcement eligibility (issue #4980):

```json
{
  "paths": [
    {"name": "AC_NEUTRAL_TRUNK", "net": "/AC_NEUTRAL",
     "source": {"ref": "J1", "pad": "2"}, "sink": {"ref": "J2", "pad": "2"},
     "continuous_a": 15.0, "reinforcement_eligible": true},
    {"name": "AC_NEUTRAL_ZC_SENSE", "net": "/AC_NEUTRAL",
     "source": {"ref": "J1", "pad": "2"}, "sink": {"ref": "U3", "pad": "3"},
     "continuous_a": 0.01, "reinforcement_eligible": false}
  ]
}
```

##### Pulsed and duty-cycled branches

A branch that carries a repetitive pulse (switching ripple, capacitor
inrush, a strobed LED) can declare `pulsed_a` with an optional `duty_cycle`
and `pulse_duration_s`:

```json
{"name": "VOUT_INRUSH", "net": "/VOUT_PRE",
 "source": {"ref": "L1", "pad": "2"}, "sink": {"ref": "RSH1", "pad": "1"},
 "continuous_a": 3.0, "pulsed_a": 18.0, "duty_cycle": 0.08,
 "pulse_duration_s": 0.002, "reinforcement_eligible": true}
```

Two independent checks follow, because a pulse can destroy copper two ways:

| Field | What it buys |
|-------|--------------|
| `pulsed_a` alone | The peak is sized **as if continuous** (conservative). An `info` finding says so, so a pessimistic width requirement is never mistaken for a duty-cycle-aware one. |
| `+ duty_cycle` | The IPC-2221 width check runs at the waveform's **RMS** current (`sqrt(D*peak² + (1-D)*continuous²)`) — the correct equivalent for I² heating. 18 A at 8 % duty over 3 A heats like 5.85 A, not 18 A and not its 4.2 A average. |
| `+ pulse_duration_s` | Each segment is additionally checked against its **Onderdonk adiabatic fusing current**. A trace comfortable on RMS heating can still be melted by one inrush pulse; that is an `error`. Without this field the fusing mode is reported as explicitly **unchecked** (a `warning`), never silently passed. |

Declaring `duty_cycle` or `pulse_duration_s` without `pulsed_a`, or a
`pulsed_a` below `continuous_a`, is rejected when the sidecar loads — a
half-declared waveform reads like modeled intent while leaving the checker
to guess. Omitting all three leaves a purely continuous declaration whose
results are unchanged.

A fusing failure is also written to the path's screening record (issue
#11204): its `status` becomes `pulse_fusing_failure` instead of `pass`, and
its `pulse_fusing` entry lists each failed span with the layer, the current
assumed on it, the Onderdonk limit and the pulse duration. For a parallel
group each failed member is reported in two labelled cases:
`conservative_single_remaining_layer` (the whole peak on that member, the
figure the error uses) and, when the parallel member screen bounds the
split, `intact_division` (the member's largest modelled DC share of the
peak). The intact case is reported, never a verdict — pulse-duration heating
of the split is not modelled — and when the member screen is `partial` or
`indeterminate` the record names the missing evidence in
`intact_division_limitation` and the conservative finding stands alone.

##### Finished trace-width tolerance (`trace_class`, `trace_width_tolerance`)

The IPC-2221 check runs on the width drawn in the artwork, but the fab
etches to a tolerance. JLCPCB publishes a ±20 % track-width tolerance, so a
5.50 mm bar may arrive at 4.40 mm: a pair of matched front/back bars that
carries 13.47 A RMS passes on paper at 1 oz (2 × 5.50 = 11.0 mm against the
10.848 mm requirement) yet is 8.80 mm finished (issue #10803). Every width
judgement `path_ampacity` makes -- a parallel group (each layer on its
own), a single segment, a cap joint and an operating-case element -- is
therefore made twice: at the artwork width and at the finished-width lower
bound of the active tolerance, and the two ways of missing are reported
apart:

| Outcome | `margin_status` | Finding |
|---------|-----------------|---------|
| artwork width below the requirement | `nominal_shortfall` | `error`: "too narrow"; names the finished width and the tolerance when one is active |
| artwork width passes, finished-width lower bound does not | `finished_width_shortfall` | `error`: "passes nominal artwork width but fails at the finished-width lower bound" |
| both pass | — | nothing; the screening record below shows the six values |

Both are errors, so `kct check` fails either way; `margin_status` rides on
the finding in `--format json` and is never part of its waiver key, so an
existing waiver for the copper keeps matching whichever class it is. The
message of either finding states the artwork width, the tolerance that gave
the finished width and its provenance, the copper weight and layer class,
the derated width and the required width together. Only the PCB copper is
derated: a buttress wire's cross-section credit (`reinforcement_eligible`
with a placed wire) is added whole.

The tolerance in force for a path is resolved in this order:

1. the entry for the path's `trace_class` under `trace_width_tolerance.trace_classes`
   (a class the sidecar does not declare is an `error`, and the path is then
   screened at the next available data);
2. the sidecar's order-level `trace_width_tolerance.default`;
3. the `--mfr` profile's own figure (`jlcpcb` and `jlcpcb-tier1` record
   JLCPCB's published −20 %, citing the capability page);
4. nothing: `oshpark`, `pcbway`, `seeed` and `flashpcb` record no tolerance
   data, so under those profiles the check runs at nominal width only and
   adds a `warning` per resolved path saying so -- it never borrows another
   fab's number.

```json
{
  "paths": [
    {"name": "VBUS_BANK", "net": "/VBUS",
     "source": {"ref": "J1", "pad": "1"}, "sink": {"ref": "J2", "pad": "1"},
     "continuous_a": 1.32, "pulsed_a": 30.0, "duty_cycle": 0.2, "pulse_duration_s": 0.5,
     "reinforcement_eligible": true, "trace_class": "power_bar"}
  ],
  "trace_width_tolerance": {
    "default": {"minus_pct": 15.0, "basis": "capability_page",
                "source": "https://example-fab.example/capabilities", "retrieved": "2026-11-29"},
    "trace_classes": {
      "power_bar": {"min_finished_width_mm": 5.45, "basis": "order_confirmed",
                    "source": "JLCPCB order 12345 confirmation", "retrieved": "2026-11-29"}}
  }
}
```

- **A tolerance sets exactly one bound.** `minus_pct` (percent of the
  artwork width, in `[0, 100)`), `minus_mm` (an absolute reduction, never
  negative) or `min_finished_width_mm` (a confirmed finished-width floor,
  positive). A floor never inflates copper and never makes the screen
  stricter than the tolerance it falls back to (issue #10835): a segment at
  or above the floor is held to the looser of the floor and that fallback's
  bound -- the order default, else the profile's tolerance -- so a 20 mm
  trunk in a class confirmed at 5.45 mm is screened at 16 mm under JLCPCB's
  −20 %, not over-derated to 5.45 mm; a narrower one, a single-sided neck,
  takes the fallback bound outright, or its own artwork width when there is
  none. With no fallback at all the floor alone is the bound.
- **A finding cites the bound that gave the figure it reports** (issue
  #10839). A class floor governs only copper at or above it; a neck below it
  is derated by the fallback, so the finding and the record attribute that
  width to the fallback and its own provenance -- `order_default` or
  `manufacturer_profile` -- never to the `trace_class` entry it superseded.
  On a path whose pieces of copper are governed by different bounds, each
  reported width carries its own.
- **Provenance is mandatory.** Every entry carries `source`, `retrieved`
  (an ISO date) and `basis`, one of `capability_page` (the fab's published
  figure) or `order_confirmed` (a minimum the fab confirmed for this
  order). A `trace_classes` entry must be `order_confirmed`: it is a
  tighter, fabricator-confirmed minimum for that class, and that is the
  only basis that may relax the screen.
- **Malformed data fails at load time.** An out-of-range or non-finite
  bound, two bounds at once, a missing `source` / `retrieved` / `basis`, an
  unknown `basis` or key, or a `trace_classes` entry that is not
  `order_confirmed` is rejected when the sidecar loads, exactly like a
  malformed path: exit 1 for an explicit `--current-paths`, a stderr
  warning and no paths for an auto-discovered file.
- **Where it is judged.** `kct route`'s post-route DRC and `kct check`
  screen at the finished-width bound, and `kct route` re-emits the
  `trace_width_tolerance` section and each path's `trace_class` next to
  the paths. `kct pcb reinforce` and `kct pcb prune` read only `paths`.
  `kct route-link` sizes its links to the nominal requirement and its own
  commit gate judges nominal width only; the finished-width shortfall, if
  any, is the final `kct check`'s finding.
- **Passing paths are on the record too.** `kct check --format json` (and
  the `--output` file) carries a top-level `path_ampacity_screenings` list
  whenever a path was screened -- omitted otherwise -- with one record per
  resolved path (plus one per path of an operating-case element that fails):
  the path, its `trace_class`, the tolerance and its provenance, where the
  tolerance came from (`trace_class`, `order_default` or
  `manufacturer_profile`), the worst `status`, and one `elements` entry per
  piece of copper judged holding `artwork_width_mm`, `wire_credit_mm`,
  `derated_width_mm`, `required_width_mm`, `copper_weight_oz`,
  `layer_class` and `location` (a group's layers under `members`). In both
  path and operating-case reports, `segment_uuid` on a `track` entry identifies
  the original track in the editable `.kicad_pcb`. Clipped spans of one track
  share its UUID. Tracks without a UUID, synthetic `joint` entries and aggregate
  `group` entries omit the field. The record's `tolerance` and `tolerance_source`
  are those of the element that decides its `status`, and every `elements`
  entry (and a group's `members` entries) also carries the `tolerance` and
  `tolerance_source` of the bound
  behind its own `derated_width_mm` (issue #10839), so a path with a
  floor-governed bar and a fallback-governed neck reports each width with
  the data that produced it.
  `kct check --verbose` prints the same figures as a table.
- **Net-level findings name their copper too.** The net-level `ampacity`
  rule still applies the net class's `target_ampacity` to every segment of
  the net, so a narrow sense leg that only a low-current declared path
  traverses is still one `ampacity` error. Since issue #11194 each
  `ampacity` entry carries the track's `segment_uuid` (the join key of the
  `track` elements above), the resolved `current_paths` and
  `operating_cases` whose elements include it, and a `path_coverage` class:
  `branch_constrained` when only paths below the net current cover it (their
  `branch_verdicts` are attached: declared current and basis, endpoints,
  artwork / finished width, required width and status);
  `coverage_ambiguous` when a covering path carries the net's full current,
  an operating case judges the copper, several paths share it with no case
  saying how their currents combine, the track is a parallel-group member,
  or no resolved path covers it (`coverage_reasons` names each that
  applies); or `none_declared` when the net declares no path. Nothing is
  waived: the finding keeps its severity, and the report states both rules'
  assumptions once. `--format json` and the `--output` file add a top-level
  `ampacity_reconciliation` object (omitted when no declared path judged
  flagged copper) with `net_level_assumption`, `branch_level_assumption`
  and `groups` -- the findings grouped by net, layer, width and coverage,
  each with `count`, `segment_uuids`, `locations` and `branch_verdicts`, so
  a trunk split at a junction does not multiply what a reader sees. The
  default table prints the same as a `NET-LEVEL vs BRANCH AMPACITY` stanza
  and a `Coverage:` line on each such finding.

##### Plated-barrel hole-wall copper and bore tolerance (`barrel_plating`)

A path that changes layers carries its current through plated barrels -- a
via, a row of vias or a plated through-hole pad -- and a barrel's capacity
depends on two figures the drill file never states: the copper in the hole
wall and the bore the fab actually finishes. The barrel screen applies the
IPC-2221 external-layer formula to the copper annulus, `pi * t * (drill +
t)` for a plating `t`, so capacity falls with both. A fabricator's
published hole-wall figure is normally an **average** -- JLCPCB's
capability page gives 18 µm -- and an average does not bound the local
wall; only a minimum the fab confirmed for the order does. The same page
gives a −0.08 mm lower bore tolerance, so a 3.00 mm bore finishes as small
as 2.92 mm. Together they decide a verdict: at that minimum bore a barrel
carrying 7.35 A passes at the model's 20 µm default (7.99 A) and at the
published 18 µm average (7.40 A), but falls short at a confirmed 17 µm
minimum (7.10 A) (issue #11476). Every plated-barrel **series** layer change of a
resolved path -- the via(s) at which the path's current changes layer, each
barrel of a multi-via row, a plated pad -- is therefore screened at the nominal drill less the
lower bore tolerance and at the resolved wall copper. A capacity below the
path's thermal current is the layer-change finding of `path_ampacity`
(`error` for a `reinforcement_eligible` path, `warning` otherwise); its
message states the nominal and minimum finished bore, the wall, its basis
and its guarantee together.

The wall copper in force is resolved in this order:

1. the sidecar's top-level `barrel_plating` -- `min_wall_um` or
   `average_wall_um`;
2. the `--mfr` profile's own `barrel_plating` (`jlcpcb` and `jlcpcb-tier1`
   record JLCPCB's published 18 µm *average*, citing the capability page);
3. nothing: `oshpark`, `pcbway`, `seeed` and `flashpcb` record no hole-wall
   data, so the screen assumes the model's explicit 20 µm default -- it
   never borrows another fab's figure.

The lower bore tolerance is resolved apart: the sidecar's `bore_minus_mm`
when it states one, else the profile's, else none (the finished bore is
taken as the nominal drill). A sidecar that confirms a minimum wall
therefore keeps the profile's bore tolerance unless it sets `bore_minus_mm`
itself; `0` states "no tolerance" explicitly.

```json
{
  "paths": [
    {"name": "VBUS_BANK", "net": "/VBUS",
     "source": {"ref": "J1", "pad": "1"}, "sink": {"ref": "J2", "pad": "1"},
     "continuous_a": 7.35, "reinforcement_eligible": true}
  ],
  "barrel_plating": {
    "min_wall_um": 17.0, "bore_minus_mm": 0.08,
    "basis": "order_confirmed",
    "source": "JLCPCB order 12345 confirmation", "retrieved": "2026-12-02",
    "label": "JLCPCB order 12345"
  }
}
```

A published average is stated the other way round; this is the declaration
the `jlcpcb` and `jlcpcb-tier1` profiles record:

```json
{"average_wall_um": 18.0, "bore_minus_mm": 0.08,
 "basis": "capability_page",
 "source": "https://jlcpcb.com/capabilities/pcb-capabilities/",
 "retrieved": "2026-12-02"}
```

- **A declaration sets exactly one wall.** `min_wall_um` (a minimum the fab
  confirmed for this order, positive) or `average_wall_um` (a published
  average, positive). The screen runs at either figure; what differs is the
  *guarantee* -- `confirmed_minimum` for a minimum, `unknown` for an
  average -- and the warning below keys on it. `bore_minus_mm` is the lower
  finished-bore diameter tolerance in mm, optional and never negative; a
  declaration that omits it states no bore tolerance. `label` is an
  short, optional name for the fabricator or order. The JSON provenance
  objects include this label. Findings and verbose transfer lines identify
  the wall by its basis.
- **Provenance is mandatory.** Every declaration carries `source`,
  `retrieved` (an ISO date) and `basis`, one of `capability_page` (the fab's
  published figure -- an average unless the page says otherwise) or
  `order_confirmed` (a figure the fab confirmed for this order).
- **Malformed data fails at load time.** No wall or both, a non-positive or
  non-finite wall, a negative or non-finite `bore_minus_mm`, a missing
  `source` / `retrieved` / `basis`, a `retrieved` that is not a
  `YYYY-MM-DD` date, an unknown `basis`, a key the section does not define,
  or a section that is not an object (`null` is the exception: it reads as
  an omitted section) is rejected when the sidecar loads -- and, unlike a
  malformed path or tolerance entry, it blocks the check or route even when
  the sidecar was auto-discovered. That holds only once `paths` has parsed:
  `paths` is parsed first, so an auto-discovered sidecar whose `paths` are
  malformed is ignored with a warning (zero screenings) and its
  `barrel_plating` is never examined. A declaration that read
  like an order confirmation while a misspelled field silently dropped out
  would screen at a looser wall than the order confirmed.
- **A pass at an average or the model default is not a guarantee.** Under a
  named manufacturer profile, a resolved path with a plated-barrel layer
  change whose wall is an `average_wall_um` or the 20 µm model default gets
  one `warning` per path, however many layer changes it has: the minimum
  hole-wall copper is not guaranteed for that manufacturer. Only a *series*
  layer change counts: a via that merely stitches two continuous parallel
  traces mid-run carries no series current, produces no barrel transfer and
  no warning. The finding
  names the assumed wall with its basis and provenance and the bore, says a
  pass here does not establish the local wall, and points at
  `barrel_plating.min_wall_um` as the fix. A confirmed minimum produces no
  warning. The record carries the assumption either way (`wall_guarantee`),
  and a rule built without a manufacturer records it without a warning.
- **Where it is judged.** `kct route`'s post-route DRC and `kct check`
  screen at the resolved wall and bore, and `kct route` re-emits
  `barrel_plating` next to the paths. `kct pcb reinforce`, `kct pcb prune`,
  `kct pcb current-paths-audit` and `kct route-link` read only `paths`
  (`kct route-link` picks its via drills at the 20 µm model default and the
  nominal bore). `kct check --format json` carries the resolved figures on
  each screening record's `barrel_transfers` entries (`nominal_bore_mm`,
  `min_finished_bore_mm`, `wall_um`, `wall_kind`, `wall_basis`,
  `wall_guarantee`, `wall_source`, `wall_provenance`, `bore_minus_mm`,
  `bore_provenance`, `capacity_a`, `headroom_a`, `status`), and
  `kct check --verbose` prints the resolved wall (minimum, average or model
  default), its basis and its guarantee on each transfer line. The line also
  gives the nominal and minimum finished bores, capacity, current, headroom
  and status. For the declaration's label, source and retrieval date, see
  `wall_provenance` and `bore_provenance` in the JSON transfer record. A sidecar without
  `barrel_plating` is unchanged.

##### Operating cases: paths active at the same time (`cases`)

Each path above is checked against its **own** declared current. That is not
enough when two of them carry current at the same time and share copper: a
feed wide enough for either branch alone can be too narrow for both. The
sidecar's object form therefore takes an optional top-level `cases` list
(issue #10361). A case is a named operating state: the paths that are active
**together**, and the signed current each one carries.

```json
{
  "paths": [
    {"name": "VOUT_LOAD", "net": "/VOUT",
     "source": {"ref": "J1", "pad": "1"}, "sink": {"ref": "J2", "pad": "1"},
     "continuous_a": 2.0},
    {"name": "VOUT_HOLDUP", "net": "/VOUT",
     "source": {"ref": "J1", "pad": "1"}, "sink": {"ref": "U3", "pad": "1"},
     "continuous_a": 2.0}
  ],
  "cases": [
    {"name": "load+holdup", "notes": "input present, holdup branch charging",
     "contributions": [
       {"path": "VOUT_LOAD", "current_a": 2.0},
       {"path": "VOUT_HOLDUP", "current_a": 2.0}]},
    {"name": "holdup-only",
     "contributions": [{"path": "VOUT_HOLDUP", "current_a": 2.0}]},
    {"name": "holdup-discharge", "notes": "input lost, holdup branch powers the load",
     "contributions": [
       {"path": "VOUT_LOAD", "current_a": 2.0},
       {"path": "VOUT_HOLDUP", "current_a": -2.0}]}
  ]
}
```

Both paths start at `J1.1`, so the copper from `J1.1` up to the junction
where they separate is shared. `path_ampacity` judges each piece of shared
copper (a track interval, a doubled-copper group or a layer change's vias)
at the **signed sum** of the contributions that cross it:

| Case | Current on the shared feed | Why |
|------|----------------------------|-----|
| `load+holdup` | **4 A** | `+2.0` and `+2.0` add: both paths cross the feed toward the junction. |
| `holdup-only` | 2 A | `VOUT_LOAD` is omitted from the case, so it contributes zero. |
| `holdup-discharge` | 0 A | `+2.0` and `-2.0` cancel on the feed. From the junction to `J2.1` only `VOUT_LOAD` contributes, and its 2 A stands. |

A contribution is signed relative to its path's **declared** direction:
positive `current_a` flows from that path's `source` to its `sink`, negative
from `sink` to `source`. In `holdup-discharge` the holdup branch delivers
current from `U3.1` toward the junction, against the way `VOUT_HOLDUP` is
declared, so it is listed as `-2.0`. Which endpoint is the `source` is the
author's choice: swapping a path's endpoints and negating every `current_a`
that refers to it describes the same physical case.

- **The per-path checks still run.** Every path is still judged at its own
  declared `continuous_a` / `pulsed_a`, exactly as without `cases`. A case
  reports only copper whose combined current exceeds what those checks
  already judged it at, so `holdup-only` and `holdup-discharge` add nothing
  here. With 1.0 mm copper on 1 oz on an external layer (the checker's
  default 10 °C rise), 2 A needs 0.781 mm and 4 A needs 2.033 mm: each path
  passes alone, and only `load+holdup` fails. On an inner layer the same
  currents need 2.033 mm and 5.288 mm, so 1.0 mm would already fail the
  independent 2 A check.
- **Nothing is summed unless a case says so.** A path omitted from a case
  contributes zero to it; omit it rather than listing it with `0.0`: a zero
  contribution keeps the whole case from being evaluated. Currents from
  separate cases are never added together: mutually exclusive loads belong
  in separate cases, and each case is judged on its own. Two declared paths
  that overlap are never summed unless one case lists both.
- **A sidecar without `cases` is unchanged.** A bare list of paths, or an
  object with only `paths`, keeps every path checked independently.
- **A bad reference blocks a verdict.** A case that names an unknown path or
  one shared by several declarations, lists a path twice, or includes a path
  that is `unresolved` or `ambiguous` is an `error` (`Operating case ...
  cannot be evaluated`) and yields no finding from a partial total. A
  contribution whose `current_a` is zero or non-finite, and a case that
  lists no contributions, are that same `error`; neither is silently
  skipped. A malformed case (a contribution without a numeric `current_a`,
  a repeated case name, an unknown `pulse_overlap`) is rejected when the
  sidecar loads, like any other malformed path.
- **What a case reports.** Shared copper that cannot carry the combined
  current is an `error` naming the case, the contributing paths with their
  signed currents, the combined current and the location. A shared layer
  change is an `error` only when a contributing path is
  `reinforcement_eligible`, otherwise a `warning`. Where the resolver did
  not record which way a path crosses the copper, the total is a range: the
  `error` is kept when the copper fails at the lowest total of that range
  as well as the highest **and** that lowest total exceeds the current the
  per-path checks already judged the copper at. A `warning` reports the range
  otherwise, including when a per-path check already covered the lower bound
  (for example two paths rated 2 A with case contributions of +3 A and +1 A
  give per-path errors at 2 A and a case warning for 2 A to 4 A).
- **Where cases are judged.** `kct route` (post-route DRC) and `kct check`
  evaluate them, and `kct route` re-emits them next to the paths.
  `kct pcb reinforce` and `kct pcb prune` read only `paths`.

When the paths of a case include two or more **pulsed** ones (each declaring
`pulsed_a`, see "Pulsed and duty-cycled branches"), the case states how their
pulses relate in time, because the peaks may or may not coincide. With
`VOUT_LOAD` and `VOUT_HOLDUP` declared pulsed, a case that peaks them
together is:

```json
{"name": "burst", "pulse_overlap": "coincident",
 "notes": "one event peaks the load while it charges the holdup branch",
 "contributions": [{"path": "VOUT_LOAD", "current_a": 0.5},
                   {"path": "VOUT_HOLDUP", "current_a": 0.5}]}
```

For a pulsed path, a case's `current_a` is its **between-pulse** current;
during a pulse the path carries its declared `pulsed_a`, with the sign of
`current_a` (here each path goes from +0.5 A to +6 A or +4 A).
With `VOUT_LOAD` declaring `"pulsed_a": 6.0` and `VOUT_HOLDUP`
`"pulsed_a": 4.0`, both at `"duty_cycle": 0.1`, the `burst` case puts 1.0 A
on the shared feed between pulses and 10 A at the coincident peak, and
sizes the feed for their 3.30 A RMS (`sqrt(0.1*10² + 0.9*1²)`).
The example omits pulse durations, so the shared-feed fusing check also
reports the missing durations for both contributors.

`pulse_overlap` is read only where two or more pulsed members share copper.
A lone pulsed member needs none: that copper is judged at its RMS when the
path declares `duty_cycle`, and at its peak as if continuous otherwise.
With two or more pulsed members on shared copper:

| `pulse_overlap` | Meaning | Combined RMS requires |
|-----------------|---------|-----------------------|
| omitted | Not stated. The combined RMS **and** peak are undetermined: only the steady sum is checked, and a `warning` names the case and the paths. | — |
| `"coincident"` | The pulses overlap, so the peaks add. | The same `duty_cycle` on every pulsed path. |
| `"disjoint"` | At most one pulse is up at a time. | A `duty_cycle` on every pulsed path, summing to at most 1. |
| `"bounded"` | Relative phase is unknown; evaluates the phase-independent long-term RMS interval over feasible overlap fractions and screens the upper bound. | Exactly two pulsed paths, each with a declared `duty_cycle`. |

When the duty-cycle requirement is not met, only the steady sum is checked
and a `warning` reports what is missing. In `"bounded"` mode, a shortfall
across the whole RMS interval is an `error`, whereas a copper width that
only fails the upper endpoint is a `warning` stating that the shared
conductor can exceed capacity.

The Onderdonk check also evaluates shared traces at minimum finished
copper width, including reinforcement only along the bonded length.
A single pulse includes the other members' steady current. Coincident
pulses of equal duration add with their traversal signs. For disjoint
pulses the check uses the individual event with the greatest I²t.
In `"bounded"` mode, long-term duty fractions alone do not establish a
contiguous overlap duration, so shared pulse fusing remains indeterminate
for two or more pulsed contributors while per-path and lone-pulse checks
still run. A warning identifies missing durations, ambiguous traversal,
unequal coincident pulse edges, bounded overlap with unresolved relative
edges, or an unknown split between parallel conductors.
The per-path checks still run on every arm.

##### Operating loops: a return through off-board conductors (`loops`)

A load's neutral carries exactly what its line carries, but the return
often leaves the board: two PCB spans on different nets, joined by a harness
wire. No net matching can recover that topology, so a return declared at its
continuous rating passes while the loop's pulsed RMS goes unchecked
(issue #11176). The sidecar's object form takes an optional top-level
`loops` list: a named operating load loop states **one** waveform and the
chain of sections it flows through, and every PCB section is judged at that
waveform.

```json
{
  "paths": [
    {"name": "OUTLET_LINE", "net": "/OUTLET",
     "source": {"ref": "J1", "pad": "1"}, "sink": {"ref": "J2", "pad": "1"},
     "continuous_a": 15.1, "pulsed_a": 45.0, "duty_cycle": 0.2, "pulse_duration_s": 0.0005},
    {"name": "RET_OUT", "net": "/RETOUT",
     "source": {"ref": "J2", "pad": "2"}, "sink": {"ref": "J2", "pad": "4"},
     "continuous_a": 15.0},
    {"name": "RET_MAIN", "net": "/RETMAIN",
     "source": {"ref": "J1", "pad": "4"}, "sink": {"ref": "J1", "pad": "2"},
     "continuous_a": 15.0},
    {"name": "GEN_NEUTRAL", "net": "/RETMAIN",
     "source": {"ref": "J1", "pad": "2"}, "sink": {"ref": "J1", "pad": "3"},
     "continuous_a": 15.1},
    {"name": "STORE_NEUTRAL", "net": "/RETMAIN",
     "source": {"ref": "J1", "pad": "5"}, "sink": {"ref": "J1", "pad": "2"},
     "continuous_a": 0.01, "pulsed_a": 29.9, "duty_cycle": 0.2, "pulse_duration_s": 0.0005}
  ],
  "loops": [
    {
      "name": "OUTLET",
      "notes": "generator 15 A plus 30 A of stored-energy support at 20% duty",
      "continuous_a": 15.1, "pulsed_a": 45.0,
      "duty_cycle": 0.2, "pulse_duration_s": 0.0005,
      "forward": [{"path": "OUTLET_LINE", "direction": "forward"}],
      "return": [
        {"path": "RET_OUT", "direction": "forward"},
        {"conductor": "NEUTRAL_HARNESS"},
        {"path": "RET_MAIN", "direction": "forward"}
      ],
      "division": {"at": {"ref": "J1", "pad": "2"},
                   "branches": ["GEN_NEUTRAL", "STORE_NEUTRAL"]},
      "conductors": [
        {"name": "NEUTRAL_HARNESS",
         "from": {"ref": "J2", "pad": "4"}, "to": {"ref": "J1", "pad": "4"},
         "rating_a": 60.0,
         "notes": "insulated 10 AWG wire, off-board"}
      ]
    }
  ]
}
```

- **Sections.** `forward` and `return` list the loop's sections in travel
  order, from the source to the load and back. A `path` section names a
  declared path and the `direction` the loop current crosses it in:
  `"forward"` from that path's `source` to its `sink`, `"reverse"` the other
  way. A `conductor` section names one of the loop's `conductors`. Each
  section must begin where the previous one ended.
- **External conductors.** A `conductors` entry is a named conductor off
  the board -- a harness wire, bus bar or cable -- with the two pads it
  joins (`from` the pad the loop current enters at, `to` the pad it leaves
  at) and an optional continuous `rating_a`. The declaration is the only
  thing that can connect two board nets: the check never infers it.
- **What is judged.** Every PCB section of the loop is sized, under the
  same IPC-2221 and Onderdonk checks as a path, at the **loop's** waveform:
  `RET_OUT` and `RET_MAIN` above are each judged at the 24.24 A RMS of
  45 A at 20 % duty over 15.1 A, not at their own 15 A. Copper the per-path
  checks already judged at an equal or higher current is not reported twice.
  The waveform arithmetic is the same one a path uses, so assigning the
  waveform to every span by hand and declaring a loop give identical
  per-section measurements.
- **Distinct results.** A chain that does not connect is reported by cause:
  two PCB sections with nothing declared between them is a *missing span*
  (`nothing connects J2.4 ... to J1.4`); a section or conductor written the
  wrong way round is a *polarity* error naming the `direction` to change or
  the `from`/`to` to reverse; a conductor ending on the wrong pad is an
  *endpoint* error naming both pads. A path declared below the loop's
  thermal current is reported as *understated* (`carries 24.24A RMS ... but
  path 'RET_OUT' is declared for 15A continuous`), and a path declaring a
  different `duty_cycle` for the same pulse as a *conflict*. A path
  declaring **more** than the loop is left alone: another loop may share the
  section. The findings on sections that can be evaluated are kept when
  another part of the chain is broken.
- **Qualification.** A conductor with no `rating_a` is legal and reported
  as `unqualified` (a `warning`): it was not checked. One rated below the
  loop's thermal current is an `error`.
- **The division.** An optional `division` names the pad the return reaches
  before it splits (`at`) and the declared paths it splits into
  (`branches`). The return chain must end at `at`, every branch must attach
  there, and the branches' declared currents -- `continuous_a` between
  pulses, `pulsed_a` (else `continuous_a`) at the peak -- must sum to the
  loop's. A `division` that does not account for the loop is an `error`.
- **What a sound loop reports.** An `info` finding states the waveform, each
  section with the pads the current enters and leaves at, where the return
  divides and into which branches, and a screening record per PCB section
  carries the same figures (`loop_current_a`, `loop_basis`, `pulse_duration_s`,
  `entry`, `exit`) for `--format json`. Its `pulse_fusing` entry is the
  loop's own judgement of the section, in a path record's shape (issue
  #11204): a span the path's declared pulse already reported is listed
  with `duplicate_of_path: true` and adds no second error (issue #11329).
  A loop with a pulse but no `pulse_duration_s` adds a `warning` that
  fusing was not checked.
- **Strict records.** A loop record carrying a key it does not define, a
  section with both `path` and `conductor` (or neither), a `path` section
  without a valid `direction`, a conductor whose `from` and `to` are the same
  pad, a repeated loop or conductor name, or an incoherent waveform is
  rejected when the sidecar loads -- never ignored. A sidecar without
  `loops` is unchanged, and `kct route` re-emits `loops` next to the paths.

##### Shunt measurements: what a sense reading means (`measurements`)

A declared path says which copper a branch is; it cannot say what a shunt
*reads*. When two independently switched returns terminate on one force
pad, a control design that treats the shunt as "bank 3 current" is wrong
whenever bank 4 conducts, and no wiring report can infer the operating
state that would make the reading true. The sidecar's optional top-level
`measurements` list lets the project state the meaning (issue #11165).
Here `Q3B.2` and `Q4B.2` each terminate on `R9.1`, and `U3` senses the
shunt:

```json
{
  "paths": [
    {"name": "Q3B_to_R9", "net": "/BANK_RET",
     "source": {"ref": "Q3B", "pad": "2"}, "sink": {"ref": "R9", "pad": "1"},
     "continuous_a": 0.05},
    {"name": "Q4B_to_R9", "net": "/BANK_RET",
     "source": {"ref": "Q4B", "pad": "2"}, "sink": {"ref": "R9", "pad": "1"},
     "continuous_a": 0.05}
  ],
  "measurements": [
    {"name": "R9_BANK3", "shunt": {"ref": "R9", "pad": "1"},
     "sense": {"ref": "U3", "pads": ["3", "4"]},
     "quantity": "branch", "branch": "Q3B_to_R9"},
    {"name": "R9_TOTAL", "shunt": {"ref": "R9", "pad": "1"},
     "sense": {"ref": "U3", "pads": ["3", "4"]}, "quantity": "total"}
  ]
}
```

`shunt` is the force pad every measured branch terminates on; `sense` is
the sense amplifier and its two distinct input pads, recorded and resolved for
existence only. `quantity` is `total` (the sum of every branch through the
shunt) or `branch` (one named declared path alone). `path_ampacity` judges
each measurement on which declared paths name the force pad as an
endpoint on its net -- never on resolved copper, which is each branch's own verdict --
and labels every finding with a `measurement_kind`:

| `measurement_kind` | Severity | Finding |
|--------------------|----------|---------|
| `shared_shunt_ambiguity` | `error` | A `branch` claim on a pad another declared path also reaches, with no `exclusive_with` entry for it. The problem is topology: the message names every other branch and its endpoints, `Q4B_to_R9 (Q4B.2 -> R9.1)`. |
| `missing_operating_state_evidence` | `error` | An `exclusive_with` entry with no `justification`, or one naming a path that is not declared or does not reach the pad. The other branch was accounted for; the evidence is what is missing. |
| `measurement_unevaluable` | `error` | The declaration cannot be judged: an unknown or shared `branch` name, a `branch` that does not reach the pad, or a shunt or sense pad that does not resolve. |
| `total_current` | `info` | A `total` passes and lists every contributor as expected. A `total` no declared path reaches is a `warning`. |
| `exclusive_state_declared` | `info` | A `branch` claim was accepted because every other branch is covered by a justified `exclusive_with` entry, so it is never mistaken for a topologically unique one. |

A `branch` claim accounts for another branch by declaring the operating
state that keeps it off the pad, with the reason:

```json
{"name": "R9_BANK3", "shunt": {"ref": "R9", "pad": "1"},
 "sense": {"ref": "U3", "pads": ["3", "4"]},
 "quantity": "branch", "branch": "Q3B_to_R9",
 "exclusive_with": [{"path": "Q4B_to_R9",
                      "justification": "bank 4 bus switch is interlocked off while bank 3 conducts"}]}
```

- **Topology, evidence and ampacity are reported apart.** With no
  `exclusive_with` entry the `R9_BANK3` claim is `shared_shunt_ambiguity`.
  An entry with a justification clears it; the same entry with an empty or
  blank `justification` is `missing_operating_state_evidence` and nothing
  else. An entry aimed at a path that does not reach `R9.1` is reported
  that way, and the real other branch stays an ambiguity. `R9_TOTAL` lists
  `Q3B_to_R9` and `Q4B_to_R9` as its expected contributors. Every
  measurement finding is about which branch a reading belongs to: none is
  a width finding, none sets an `actual_value` or `required_value`, and no
  `path_ampacity_screenings` record changes. Sense gain and range, and the
  Kelvin-tap geometry, are not judged here.
- **Malformed data fails at load time.** An unknown `quantity`, a `branch`
  measurement naming no path, a `total` carrying a `branch` or an
  `exclusive_with`, an entry naming the measured branch itself or listed
  twice, a `sense` without exactly two `pads`, and a repeated measurement
  name are rejected when the sidecar loads. A malformed measurement blocks
  the check or route even when the sidecar was auto-discovered.
  A path *reference* that does not resolve is a finding of the check, never
  a silent skip, exactly like a case's contributions.
- **Where it is judged.** `kct route` (post-route DRC) and `kct check`
  evaluate them, and `kct route` re-emits the section next to the paths.
  `kct pcb reinforce`, `kct pcb prune` and `kct pcb current-paths-audit`
  read only `paths`. A sidecar without `measurements` is unchanged.

##### Low-current tap on a verified doubled rail (`branch_check`)

A voltage probe on a power rail that is doubled onto two layers is the one
loop a path may opt into (issue #10799). Terminals `J1.1` and `J2.1` are
joined by coincident 5.5 mm `F.Cu` and `B.Cu` rails, a 0.4 mm front-only
spur leaves the middle of the top rail for `U3.1`, and the declarations are
30 A from `J1.1` to `J2.1` and 1 mA from `J1.1` to `U3.1`. The 30 A path
resolves as one parallel group. The 1 mA path has no unique route -- it
reaches its takeoff by 40 mm of front copper or by 160 mm around the other
terminal on both layers -- so by default it is `ambiguous`, however little
current it carries. Declaring the probe `"branch_check": "conservative"` proves
it instead, arm by arm:

```json
{"name": "BANK_PROBE", "net": "/BANK_POS",
 "source": {"ref": "J1", "pad": "1"}, "sink": {"ref": "U3", "pad": "1"},
 "continuous_a": 0.001, "reinforcement_eligible": false,
 "branch_check": "conservative"}
```

The resolver finds the **takeoff** -- the junction where the unique spur leaves
the doubled trunk. Bends, trace splits and vias along the spur belong to it.
The trunk must still reduce to proved parallel groups once that spur is set
aside, which is the same verification the force path's own
resolution demands of the same copper. Each simple route from the source to
the takeoff is a **rail arm**, and every arm and the spur are each judged
**alone** at the path's full declared current: no current is divided among
the arms, and no widths are added. An undersized arm or spur is an `error`
naming which one (`rail arm 2 trace on B.Cu too narrow ...`, `spur trace on
F.Cu too narrow ...`); an `info` finding names the takeoff, so a path that
resolved only this way is never mistaken for a unique route. The force path
over the same copper keeps its own declaration's verdict and pulse rating --
the probe proof neither waives nor downgrades it.

The proof is not made, and the path stays `ambiguous` saying why, when the
spur is not unique (a second route reaches the sink from the takeoff) or when
the trunk does not reduce to a parallel group (a rear rail that detours, a
mesh). A net that carries an arc or a pour stays `ambiguous` for the reason it
always did, and a broken spur is `unresolved` as before. `kct pcb
current-paths-audit` reports the proof as a `branch_proof` block (takeoff in
sheet coordinates, each arm's and the spur's layers, minimum width, length
and segments) and as `branch check ... takeoff at (x, y)` / `rail arm N:` /
`spur:` lines in text output. A path that needs no proof (no loop) resolves
exactly as it would without the option. Any other `branch_check` value is
rejected when the sidecar loads.

| Option | Description |
|--------|-------------|
| `--current-paths PATH` | Declared branch current-path sidecar. Auto-discovered next to the board as `<board-stem>.current_paths.json` or `current_paths.json` (board dir, then `output/`, then `../output/`) when omitted. |
| `--no-current-paths` | Suppress auto-discovery; `path_ampacity` stays inactive. Cannot be combined with `--current-paths`. |

All four commands accept the same sidecar via `--current-paths`. Only
`kct route`, `kct check` and `kct pcb prune` accept `--no-current-paths`.

- **`kct route`** runs the `path_ampacity` rule in the post-route DRC against
  each declared branch's *own* current, then re-emits the declarations as
  `current_paths.json` next to the routed board — so a later bare `kct check`
  auto-discovers identical intent instead of silently passing.
- **`kct check`** is the independent final-copper audit: it re-derives each
  branch from the finished copper, so it is authoritative regardless of which
  edges the router chose.
- **`kct pcb reinforce --current-paths`** treats the declarations as an
  *allow-list*: only copper covered by a resolved, reinforcement-eligible path
  may be anchored, so a Kelvin sense tap is never bridged to its force path.
- **`kct pcb prune`** auto-discovers the sidecar exactly like `kct check`
  (#9747); on the declared nets it also breaks copper loops (each loop's
  narrowest segment below `--wide`) so `reinforce` can anchor the run. Its
  `--no-current-paths` means more than route's "keep `path_ampacity`
  inactive" — see [`pcb prune`](#kct-pcb-prune-board).

Resolution **fails closed**. A declared pad that was moved, removed, or no
longer resolves onto its declared net is reported as `unresolved`, and a net
whose copper contains a loop reachable from the endpoints is reported as
`ambiguous` — never as a silent fallback to whole-net ampacity. Copper on a
declared net that no path covers is reported as uncovered rather than waived.
Endpoints bind by the pad's real copper extent, not by an exact pad-center
hit, so a trace terminating anywhere inside the pad attaches (and several
stubs landing on one pad are shorted by it, as they are in reality).

A same-net routed **arc** or a non-keepout same-net **zone/pour** is real
copper the declared-path graph never builds from `Segment` tracks alone —
either can form a parallel return path around a declared branch (a plane is
the archetypal case), so a declared path on such a net resolves `ambiguous`
too, naming the unmodeled copper in the reason (endpoint-resolution failures
still take precedence and stay `unresolved`). `kct pcb current-paths-audit`
surfaces the same inventory as an `unmodeled` block (kind, layer,
representative location per object) in both JSON and text output, and
`path_ampacity` emits a `warning` per object found — separate from the
`ambiguous` status's own `error`. Keepout rule areas carry no copper and are
excluded.

A bounded endpoint via array is recognized only when parallel straight stubs
land on the actual pad, real outer-layer barrels join one straight receiving
trunk, and each exit leads through acyclic copper to real pad terminals.
Dangling branches, unmodeled local contacts, and other cycles remain ambiguous.
Stub length and via spread must fit within the endpoint pad diagonal. Every
original array segment remains in the evidence and is checked at the full
declared current; this does not assume equal current sharing or qualify the
array by summed widths. Unsupported same-net arcs and custom pad stacks prevent
array recognition.

#### `reinforcement_incomplete` (`kct check`, #8746)

Verifies that a buttress-wire-reinforced run (`kct pcb reinforce`) is
buildable. Category `reinforcement_incomplete` (`--only` / `--skip`); it is
**active only when the current-paths file declares a
`reinforcement_eligible` path** (otherwise reported `skipped`). The legs are
re-derived from the board's eligible copper and checked against board geometry
(vias, through-hole pads, `F.Mask`/`B.Mask` `gr_line`s), never against the
`<board>.reinforcement.json` sidecar's own anchor list; the sidecar only supplies
the wire gauge (`anchor_drill_for_awg`; 16 AWG when absent). Per single-layer leg:

| Sub-check | Fails when |
|---|---|
| `a` | the leg does not have exactly two anchors (holes of the anchor drill on the leg), one within the end window of each leg end (distance to the edge of the end copper + end offset 1.0 mm + 2.0 mm nudge + anchor radius) |
| `b` | the leg between the anchors is not covered by a continuous mask opening on its side (collinear pieces are unioned; 0.05 mm tolerance) |
| `c` | an anchor via is tented on either side, or a declared anchor pad's annulus is mask-covered on either side |
| `d` | the path changes layer through a via whose drill is smaller than the anchor drill (layer-change record of `current-paths-audit`) |
| `stray` | an anchor-sized via on the net is at no leg end |
| `hole` | a declared anchor does not resolve to exactly one plated hole of its path's net, is at no leg end, or fails a physical check of its declared finished interval (#11290) |

Inner-layer legs have no solder mask, so `b`/`c` are skipped for them. Each
finding names the net, layer, leg and sub-check, with sheet-absolute coordinates.

**Declared finished-hole anchors (#11290).** The anchor drill is the one
slip-fit value `kct pcb reinforce` generates, so a wire terminating on native
plated component pads -- whose finished diameter the fabricator controls by a
pad-hole tolerance instead -- reported no anchors. A path may declare those
holes as its anchors with `reinforcement_anchors`, each naming a component pad
(`ref`/`pad`) or a via (`at`, a sheet `[x, y]` as the sidecar's `anchors`
record it) and the `finished_hole_mm: [min, max]` interval the supplier holds
it to:

```json
{
  "paths": [
    {
      "name": "BATT_TRUNK",
      "net": "/BATT",
      "source": {"ref": "J1", "pad": "1"},
      "sink": {"ref": "J2", "pad": "1"},
      "continuous_a": 20.0,
      "reinforcement_eligible": true,
      "reinforcement_anchors": [
        {"ref": "J1", "pad": "1", "finished_hole_mm": [1.52, 1.73],
         "max_hole_gap_mm": 0.45},
        {"ref": "J2", "pad": "1", "finished_hole_mm": [1.52, 1.73],
         "max_hole_gap_mm": 0.45}
      ]
    }
  ]
}
```

The rule resolves each declaration against the board and, for one at a leg
end, judges that interval instead of the generated drill -- the hole is
matched by identity and position, never by drill, and never excluded for
being the copper the leg ends on:

* **gauge fit**: the interval's minimum must admit the bare wire;
* **maximum allowed clearance**: its maximum must not exceed the wire by more
  than `max_hole_gap_mm` (diametral); absent, the generated anchor's slip-fit
  gap (0.125 mm) stands, so an oversized hole does not pass unless the
  project allows it;
* **exposed annulus**: the copper left around the maximum finished hole must
  meet `min_annular_ring_mm`, and the pad must be mask-open on both faces
  (sub-check `c`);
* **remaining web**: the web to every other drill on the board, measured at
  the maximum finished hole (the neighbour at its nominal drill), must meet
  `min_hole_to_hole_mm`;
* the board's nominal drill must lie inside the interval (a declaration that
  describes another hole is stale), and no other drilled feature may share the
  anchor's centre: a component pad exports as `ComponentDrill` and a via as
  `ViaDrill`, and a fabricator that controls pad-hole diameter may resize the
  latter.

`hole_control` names what holds the diameter: `"component_pad"` (the default,
a fabricator's pad-hole tolerance) or `"supplier_agreement"` with the
`agreement` that names it -- the only control a via may be declared with, and
the parser rejects anything else. A declaration that names no pad, matches
more than one, sits on another net or at no leg end is a `hole` finding, never
a silent skip; a declared anchor at an end supersedes the generated-anchor
search there. Every `hole` finding records the control and the values each
comparison used. A sidecar without declarations is checked exactly as before.

**Severity / waiver rule.** A finding is an **error** when its net carries an
`ampacity` or `path_ampacity` waiver in `.kct_waivers.json` whose `reason`
matches the case-insensitive regex `reinforc|buttress|wire` (the waiver claims a
wire carries the current, so the wire must be buildable; for a keyed entry the
net is taken from the key); otherwise it is a **warning**. The rule's own findings are
waivable like any other (`rule: "reinforcement_incomplete"`); a waived finding keeps
its severity and does not clear the manufacturing gate by default.

**Locating the wire (#8886).** A path that resolves is checked from its
resolved segments. A declared-eligible path that is `ambiguous` (parallel or
loop return copper: a second-layer copy of the route, stitching vias, a tap
closing a loop) or `unresolved` with both endpoint pads present is still
checked: the wire is located from board geometry, not from the current split,
as the same-net segments a `F.Mask`/`B.Mask` strip lies along, plus the anchor
holes. With no mask strip and no anchor hole on the net there is no wire, and
the rule emits one `no_wire` finding (and `wire_run_courtyard_overlap` stays
silent). A path whose endpoint pad is missing, or whose wire cannot be located,
is still reported `[skipped]`, located at the path's source pad in sheet
coordinates (rounded to 3 dp).

**What `reinforcement_eligible` changes.** (1) `path_ampacity` reports an
undersized path as an error instead of a warning; (2) `kct pcb reinforce` may
only touch copper of paths with the flag; (3) `reinforcement_incomplete` and
`wire_run_courtyard_overlap` run only for flagged paths. To declare a path as
intentionally doubled copper rather than wire, leave `reinforcement_eligible`
`false`: no wire is then expected and these rules stay silent on it.

Route-time width selection itself stays governed by the net-class
`trace_width` (the same declarative/checked-post-route split
`NetClassRouting.target_ampacity` already uses); see the
`kicad_tools.router.current_paths` module docstring for that decision's
rationale. `kct pcb current-paths-audit` runs the audit standalone.

A positive `--timeout` supervises the whole route in a separate process, including
conflict processing, Python fallback, conversion, optimization, nudge, native
validation and output work. Its monotonic deadline is also passed to the existing
routing budget helpers. Zero or a negative value retains unbounded behavior.
Both `kct route` and `python -m kicad_tools.cli.route_cmd` use this supervision.

#### Staging search budgets inside the total deadline (`--search-timeout`, #5266)

Because `--timeout` is a **hard total**, it cannot also serve as the per-stage
budget: a recipe that wants "600 s for the initial search, then two 600 s
placement-delta probes, then postprocessing" used to have no way to say so —
raising `--timeout` just let the initial pass swallow the enlarged budget, and
leaving it at 600 s meant the supervisor terminated the run during the first
probe.

`--search-timeout SECONDS` is the separate, explicitly-configurable allocation
for an **individual** search stage: the initial routing pass, each layer/rule
escalation attempt, and each placement-feedback iteration are capped at this
value. `--timeout` keeps hard-capping the invocation as a whole, and every
stage is still clamped to whatever the total deadline has left — a
`--search-timeout` (or a `--placement-delta-feedback-timeout` probe allocation)
larger than the remaining total can never escape it. Size the total as
`search stage + probes x probe allocation + postprocessing reserve`; see
`boards/07-matchgroup-test/generate_design.py` (`_route_total_timeout_s`) for a
worked example.

When the deadline does fire, `<output>.timeout.json` names the stage that was
running. Best-so-far checkpoint writes restore the stage they interrupted, so a
mid-search timeout is reported as `routing` (or `placement-delta-feedback`)
rather than a stale `serialization` left behind by the last checkpoint.

On timeout, routing stops and up to **five additional seconds** are allowed to
serialize a raw `<output>_partial.kicad_pcb`. The process group is then terminated
and the worker reaped, even if native code ignores the graceful request. Exit
status is **124**, and `<output>.timeout.json` records `status: partial`, the last
stage, the interrupted Python function when available, and whether a snapshot
finished. A stalled native call or slow serialization may leave **no snapshot**;
this is reported explicitly. Partial snapshots are atomically published and have
not passed final cleanup/DRC, so they are not manufacturing-ready.

Timed runs reject aliases between the input (including its project/rule sidecars)
and every reserved derived output: canonical/partial PCB, temporary saves, timeout
report, project/rule sidecars and escalation/placement artifacts. Symlinks and
existing hardlinks are checked before launching. If a canonical output exists
when timeout occurs (including an older successful result), it is preserved under
an `_timeout_unverified_` name recorded in the report. It cannot be mistaken for
this run's canonical output. The input remains untouched. Sidecar generation and
validation still use the normal route pipeline; supervision does not bypass them.

#### Targeted completion mode (`--complete`)

`--complete` is a completion pass rather than a full route (epic #4465): it
auto-detects the currently-unconnected signal nets and routes **only** those
links, treating every other net's copper as a fixed obstacle. It implies
`--preserve-existing`, never deletes existing copper, and is a safe no-op on a
board with nothing left to connect. Unless you override `--route-engine`, it
selects the lattice engine with `--strategy basic` (a negotiated strategy is
coerced to `basic` with a printed notice). It is mutually exclusive with
`--nets` / `--skip-nets` — `--complete` chooses the net set itself.

| Option | Description |
|--------|-------------|
| `--complete` | Route only the unconnected links; all other copper is a fixed obstacle |
| `--complete-exclude-nets NAMES` | Comma-separated nets `--complete` must not route even when reported unconnected — for pour/plane-carried nets (`GND`, `+3V3`, phase nets) whose connectivity comes from a filled zone. Ignored without `--complete`. |
| `--complete-report PATH` | Write the structured unroutable-link report (net, link pad endpoints, whether the search reached each link in any negotiation pass (`attempted`; `deadline_hit` marks links whose reported reason is the deadline stamp, meaning the deadline kept them out of the best pass), blocking copper) as JSON. Link details are written when links remain unroutable. For boards with placement-invalid nets, also records attempt disposition during ordinary routing and early exits. |
| `--via-in-pad-last-resort` | On the lattice engine, stage a same-net via-in-pad attach as a last resort instead of an opportunistic one: the search first tries an in-layer route or an off-pad via layer change, and only retries with the pad-site via admitted when no such route exists (and only on a fab tier that supports via-in-pad). |

Each link gets a bounded per-link deadline, so a single pathological net cannot
consume the whole `--timeout`; links that exhaust it are reported as unroutable
with their blocking copper rather than silently dropped.

```bash
# Finish a partially routed board without touching existing copper
kct route board.kicad_pcb --complete \
  --complete-exclude-nets 'GND,+3V3' \
  --complete-report unroutable.json \
  -o board_complete.kicad_pcb
```

#### Placement-delta feedback

`--placement-delta-feedback` closes the loop between routing and placement.
After the initial routing pass, if any nets remain unrouted, it classifies the
routed board, translates each `PLACEMENT_BOUND` / `CONGESTION_SATURATED`
diagnosis into a concrete placement delta (a translate, a rotation, a `mirror`
layer flip, or a declared swap group's pin permutation), applies the top
applyable one, re-routes, and keeps the change **only** on a strict routed-net
increase **with no clearance, pairwise-creepage or keepout regression**.
Connectors (`J*`, `P*`) and locked footprints are auto-anchored, every move is
capped by `--placement-feedback-max-movement`, and the applied deltas are
written to `<output>_placement_delta.json`.

**Default: auto (Issue #5890, Epic #5511 Phase 3).** With neither flag given,
the loop runs only when the report-only routing plan (Epic #5510) says the board
is **infeasible** — `overflow_report.feasible: false` — *and* nets remain
unrouted. A feasible plan, or no plan verdict at all (`--no-routing-plan`, a
routing-cache hit), leaves the run exactly as it was before #5890. Pass
`--no-placement-delta-feedback` to opt out of the auto arm entirely, or
`--placement-delta-feedback` to force the loop on whatever the plan says.

Because the routing cache stores routes **without** placement, a run whose loop
actually moved a footprint is never cached (an entry would pair post-move copper
with the pre-move placement).

| Option | Description |
|--------|-------------|
| `--placement-delta-feedback` / `--no-placement-delta-feedback` | Force the loop on / off. Default (neither): **auto** — on only for an infeasible routing plan with unrouted nets. |
| `--placement-delta-feedback-budget N` | Maximum apply/keep-or-revert iterations (default: 3) |
| `--placement-delta-feedback-timeout SECONDS` | Per-iteration wall-clock budget for the loop's re-routes. Independent of the per-stage `--search-timeout` (an exhausted initial search stage no longer starves the probes), but clamped to — never an escape from — the hard total `--timeout`. Default: share whatever remains of `--timeout`. |

#### Feasibility / coupling flags (v0.15.0, all default off)

| Option | Description |
|--------|-------------|
| `--monotone-certificate-order` | Certify bundle escape feasibility (monotone-routability) and route bundle nets in the derived constructive order (#4089/#4103) |
| `--cross-package-pair-corridor` | Reserve a soft corridor between the two legs of a cross-package differential pair at escape time (#4090) |
| `--slack-corridor-widening` | Widen pair-continuation corridors by an estimated skew budget so length matching has room by construction (#4092) |

#### Strategy escalation flags

| Option | Description |
|--------|-------------|
| `--auto-layers` / `--no-auto-layers` | Escalate layer count on routing failure. **Default: enabled.** Tries 2 → 4 → 6 until success or `--max-layers` is reached. Pass `--no-auto-layers` to opt out. |
| `--max-layers {2,4,...,32}` | Upper bound for `--auto-layers` (default: 6). Above 6, the last rung is the board's own auto-detected stack (Issue #6099) |
| `--auto-mfr-tier` | Escalate to a tighter manufacturer tier when geometry blocks routing (e.g. `jlcpcb` → `jlcpcb-tier1` to gain via-in-pad). Default: disabled. |
| `--mfr-tier-ladder LIST` | Explicit comma-separated tier ladder, e.g. `'jlcpcb,jlcpcb-tier1'`. Overrides the default ladder registered for `--mfr`. |
| `--adaptive-rules` | Progressively relax trace width / clearance until routing succeeds or manufacturer limits are reached. |
| `--min-trace MM` / `--min-clearance-floor MM` | Floors for `--adaptive-rules` |

See [Routing Guide → Strategy Escalation](../guides/routing.md#strategy-escalation).

#### Long-running routes

| Option | Description |
|--------|-------------|
| `--checkpoint-interval SEC` | Interval between best-so-far checkpoint writes to `--output`. Default: 30. Pass `0` to disable. |
| `--checkpoint PATH` | Write the best result so far to `PATH` (`.kicad_pcb`) on **every** improvement (nets complete, then clearance/DRC count, overflow, wirelength, vias), plus `PATH`-stem `.checkpoint.json` with the score and pass number. A worse pass never overwrites it. Also on `route-auto` (Issue #5945). |
| `--resume PATH` | Seed routing with a checkpoint's copper: nets it already completed are kept verbatim and locked, only the rest are routed (implies `--preserve-existing`; with `--nets`, `--complete` or `--region` the lock does not apply and a warning is printed). Refused (exit 2) if the checkpoint's footprints/nets differ from the input. Also on `route-auto`, where completed nets are skipped and `-o` is seeded from the checkpoint (Issue #5945). |
| `--no-rollback` | `route-auto` only. Keep a net pass even when it lowers the number of complete nets. By default a multi-net `--nets ... -o` run (or any `--checkpoint`/`--resume` run) undoes such a pass, reports the net as failed (`success: false`, `rolled_back: true` in `--format json`; a `rollback:` line on stderr) and exits 1 (Issue #5945). |
| `--lint-gate` | Lint the input board before routing and the routed board after it (`kct check` + `kct detect-mistakes`, paired by stable finding key exactly as `kct check --diff` pairs them). If routing introduced a new **error** finding, `--output` is restored to its pre-run bytes (removed if it did not exist; for an in-place route the input is restored), the routed board is kept as `<output-stem>.lint-rejected.kicad_pcb`, the introduced keys and a ready-to-run `--waive` command are printed on stderr, and the command exits **3**. Waived findings never count. Findings already on the input board (including error-level ones, on which `kct check` exits 2 and `kct detect-mistakes` exits 1) are the baseline, not a blocker. **Copper waivers carry over when the routed geometry is the same**: copper finding keys are built from the quantised geometry of the offending copper rather than track/via UUIDs, so a waiver still applies on a re-run that routes the same copper, regardless of `--seed`; any change to the routed copper invalidates it (Issue #6088). Footprint- and `mistake.*`-keyed waivers are unaffected. A routed board that cannot be linted (the linter produced no parseable report) is rolled back too (exit 3); an input that cannot be linted aborts before routing (exit 1; under `--format json` a `lint_gate` document with status `error`). Routing writes a staging file in a hidden `.<output-name>.lint-gate-*` directory next to `--output`, and only a board that passed the gate is moved onto `--output` (atomically), so an unjudged board never sits at `--output`. If routing or the candidate lint is interrupted (Ctrl+C, SIGTERM from `timeout` or a CI job cancellation, deadline), the unjudged board is moved to `<output-stem>.lint-rejected.kicad_pcb`, `--output` keeps its pre-run bytes (or stays absent), and SIGTERM exits 143. After SIGKILL `--output` is likewise untouched; the unjudged work is left in the staging directory, which is safe to delete. `--checkpoint` must not name the `--output` path (checkpoints are written unjudged) (Issue #6090). Covers every `kct route` path (direct, escalation, `--auto-fix`, `--complete`, `--resume`) and `route-auto` (whole run, needs `-o`). `--checkpoint` files and `_partial` snapshots are not gated. Under `--format json` the document gains a `lint_gate` object (Issue #6054). |
| `--lint-gate-waivers PATH` | Waivers sidecar for both `--lint-gate` lint runs. Default: the one `kct check` discovers for the **input** board (`<board>.kct-waivers.json`, then `.kct_waivers.json`); the net-class-map / current-paths sidecars are likewise pinned from the input board so both sides are judged under the same rules. |
| `--lint-gate-strict` | With `--lint-gate`, new **warning** findings also roll back. `kct route --strict` implies it. |
| `--export-failed-nets PATH` | Write failed-net names (one per line) for follow-up. |
| `--strict` | Exit non-zero if the written PCB has any disconnected net. |

`--output` writes are atomic; combined with `--checkpoint-interval` this means
a long route can be safely interrupted (SIGINT) and the partial result on
disk remains valid for inspection or resume. See
[Routing Guide → Long-Running Routes](../guides/routing.md#long-running-routes-checkpointing).

#### Auto-fix and exit codes

`--auto-fix` runs the DRC repair pass after routing. If repair cannot be
applied cleanly the partial output is **rolled back** so the file on disk
matches what the router actually produced (issue #2852, #2853, #2861). The
rollback path is wired through all four routing code paths
(`Autorouter`, `RoutingOrchestrator`, MCP, reasoning agent) and surfaces as
exit code 3. See the [Exit Codes](#exit-codes) table.

**Examples:**
```bash
# Default escalation: 2L → 4L → 6L, atomic checkpoint every 30s
kct route board.kicad_pcb -o routed.kicad_pcb

# Stay at 2L (e.g. for cost) but allow manufacturer-tier escalation for fine-pitch QFP
kct route board.kicad_pcb --no-auto-layers --auto-mfr-tier --mfr jlcpcb

# Explicit ladder; long timeout; auto-fix DRC; reproducible
kct route board.kicad_pcb \
  --auto-mfr-tier --mfr-tier-ladder 'jlcpcb,jlcpcb-tier1' \
  --timeout 1500 --auto-fix --seed 42 -o routed.kicad_pcb

# CI-friendly checkpointing every 10s
kct route board.kicad_pcb --checkpoint-interval 10 -o routed.kicad_pcb

# Keep the best-so-far board on disk; pick up where a killed run stopped
kct route board.kicad_pcb --checkpoint best.kicad_pcb -o routed.kicad_pcb
kct route board.kicad_pcb --resume best.kicad_pcb --checkpoint best.kicad_pcb -o routed.kicad_pcb

# Refuse a route that introduces new kct check / detect-mistakes errors (exit 3).
# Copper waivers recorded against the rejected board still match on a re-run
# that routes the same copper (keys are geometry-based, not UUID-based).
kct route board.kicad_pcb --lint-gate --seed 7 -o routed.kicad_pcb
```

---

### `probe`

Check a batch of proposed tracks, arcs and vias against a board without
writing anything (Issue #9590). Implemented in
[`src/kicad_tools/cli/probe_cmd.py`](../../src/kicad_tools/cli/probe_cmd.py).

```bash
kct probe <pcb_file> <items.json> [options]
```

The items file is JSON in absolute board millimetres (the file's literal
sheet coordinates, as KiCad shows them):

```json
{"items": [
  {"type": "segment", "net": "GND", "layer": "F.Cu", "width": 0.2,
   "start": [10.0, 10.0], "end": [20.0, 10.0]},
  {"type": "arc", "net": "GND", "layer": "F.Cu", "width": 0.2,
   "start": [20.0, 10.0], "mid": [22.5, 12.5], "end": [25.0, 10.0]},
  {"type": "via", "net": "GND", "at": [25.0, 12.0], "size": 0.6,
   "drill": 0.3, "layers": ["F.Cu", "B.Cu"]}
]}
```

The items are appended to an in-memory copy of the board and checked with
the same rule set `kct check` runs (pairwise clearances and shorts, the
net-agnostic copper-gap and thin-copper-sliver fab passes, zone fills,
board edge, trace/via dimensions, authored net-class clearances, via
placement, THT-to-SMD pad spacing). The copper-gap pass is net-agnostic: a
same-net parallel track can fail a probe through it even when no pairwise
clearance rule objects. Only findings the batch **adds** are reported, so
pre-existing board problems never fail a probe. Arcs are checked through a
1 um-sagitta tessellation. Exit `1` on any added error finding or
items-file problem; warnings are reported but do not fail. `--format json`
emits the full report (`ok`, `problems`, `warnings`, per-item attribution).

| Option | Description |
|--------|-------------|
| `--mfr` `NAME` | Manufacturer rules (default: resolved like `kct check` — `fab_profile.json` > `project.kct` > `jlcpcb`) |
| `--format` `{text,json}` | Output format (default: `text`) |

---

### `apply`

Apply a batch of proposed copper **checked**: probe first (exactly `kct
probe`), then write the board only when every item passes (Issue #9590).
Implemented in
[`src/kicad_tools/cli/probe_cmd.py`](../../src/kicad_tools/cli/probe_cmd.py).

```bash
kct apply <pcb_file> <items.json> --checked [options]
```

The write is atomic (sibling temp file + rename, the `kct route` output
discipline) and the previous bytes are kept beside the board. Before the
rename the board's `st_mtime_ns` / `st_size` are re-checked against the
read; a board that changed underneath is refused with nothing written.
A failed probe never writes: the board stays byte-identical. Exit `0`
written; `1` probe problems; `2` refused (concurrent modification, or a
KiCad lock under the `error` policy) — nothing is written on `1` or `2`.

An item whose dedupe key is already on the board (net, layer, unordered
endpoints and width for a track; net, position and layers for a via) is
skipped by deduplication rather than written — for those items the copper
the batch asked for is there. The report distinguishes them:
`items_written` and `items_skipped_as_duplicate` in JSON, and a text line
that says how many were skipped, so an all-duplicate batch reports `wrote 0
item(s)` instead of claiming a write that did not happen (Issue #9674).

A via's size and drill are **outside** its dedupe key. A skipped via counts as a
duplicate if any via sharing its key has the requested size and drill.
Otherwise it is not written, is counted separately under
`items_skipped_conflicting`, and the text output names the existing and
requested size/drill, so an agent that (say) upsizes a via cannot read the
report as success. Arcs have no deduplication path: each successful apply
appends them again, and each copy counts as written.

| Option | Description |
|--------|-------------|
| `--checked` | Required. Probe first and write only if every item passes (the only mode) |
| `--backup` `PATH` | Backup path for the previous bytes (default: `<pcb>.kicad_pcb.bak`) |
| `--mfr` `NAME` | Manufacturer rules (default: resolved like `kct check` — `fab_profile.json` > `project.kct` > `jlcpcb`) |
| `--format` `{text,json}` | Output format (default: `text`) |

---

### `retune-lengths`

Apply the existing match-group and diff-pair skew tuners to **named** groups of
a board that is already routed, keeping the reviewed and hand-made copper
around them (Issue #6885). It is an adapter over `tune_match_group_v2` /
`tune_diff_pair_skew`, not a router: the board is never rerouted.

```bash
kct retune-lengths board.kicad_pcb -o board.retuned.kicad_pcb \
    --net-class-map output/net_class_map.json \
    --group ADDR_BUS --diffpair USB_D+ USB_D- [--timeout 300] [--provenance p.json]
```

| Flag | Meaning |
|------|---------|
| `-o, --output` | Required. Must differ from the input and must not exist (it is never overwritten) |
| `--net-class-map` | Required. The sidecar `kct check` reads; groups, pairs and tolerances come only from here |
| `--group NAME` | Declared `length_match_group` to tune; repeatable |
| `--diffpair POS NEG` | Detected diff pair, as its two net names; repeatable |
| `--timeout SEC` | Wall-clock budget for the tuning step (default 300) |
| `--provenance PATH` | Provenance JSON (default `<output>.retune.json`); must not exist |

At least one `--group` or `--diffpair` is required; there is no whole-board
fallback.

**Supported input.** A routed `.kicad_pcb` with copper layers, a
`(general (thickness ..))` or `(setup (stackup ..))`, straight `(segment ..)`
copper on the selected nets (a selected net carrying `(arc ..)` copper is
refused), and a net-class map that declares the selected groups or pairs.

**Limits.** Each target is tuned to exactly the limit `kct check` enforces
(`resolve_group_tolerance_mm` for groups, `resolve_pair_thresholds` for pairs);
nothing is inferred or loosened. A diff pair reports its gate (`tolerance_mm`)
and its tighter stretch target (`stretch_target_mm`) as two separate numbers.

**Guarantees.**

- The input is only read. The output is written atomically, and only after
  every selected target is **re-measured on the written board** with the
  checker's own functions and found within its limit; tuner success alone is
  never trusted.
- Only `(segment ..)`/`(via ..)` blocks of the selected nets change. Unchanged
  selected blocks keep their original text (uuid, `locked`). Unselected nets are
  fixed obstacles the meanders must clear. With the selected nets' copper
  removed, the output must equal the input byte for byte, otherwise the run
  fails with `scope_violation`.
- New copper uses seeded uuids, so the same input and settings give identical
  output bytes.
- A provenance record holds input/output SHA-256, selected groups, tool
  version, settings, per-net before/after lengths and the changed-net list.

**Failure modes** (exit 1, no output file, input unchanged; `--format json` adds
a `code`): `no_selection`, `unknown_group`, `unknown_diffpair`,
`ambiguous_group`, `missing_rules`, `missing_stackup`, `unsupported_pcb`,
`no_geometry`, `unmeasurable`, `output_is_input`, `output_exists`, `timeout`,
`unattainable` (a target stayed outside its limit), `scope_violation`. A
selection already within its limits succeeds as `already_satisfied` with an
output identical to the input.

A successful run is **not** a board sign-off: still run `kct check`,
`kicad-cli pcb drc --refill-zones` and the LVS/manufacturing gates on the output.

### `zones`

Add copper pour zones.

```bash
kct zones <subcommand> <pcb_file> [options]
```

| Subcommand | Description |
|------------|-------------|
| `add` | Add a copper zone |
| `list` | List existing zones |
| `batch` | Add multiple zones from a `NET:LAYER,...` spec |
| `fill` | Fill all zones in a PCB (via `kicad-cli`) |

**Output-path behavior:** for the mutating subcommands (`add`, `batch`,
`fill`), `-o`/`--output` is optional and **defaults to overwriting the input
in place** — consistent with `optimize-placement`. Because each in-place `add`
reads its own prior output, chaining `zones add` calls against one file
accumulates zones instead of silently discarding earlier ones. Pass an
explicit `-o <path>` to write a side file and leave the input untouched.

**`batch` auto-prioritization (issue #4167):** when two or more of the
`--power-nets` entries land on the **same layer**, `zones batch` no longer
emits full-board zones that all overlap at equal priority (which silently gave
the lower-priority zones zero copper). Instead, within each user-specified
layer group it (1) auto-assigns fill **priority by ascending pad-cluster bbox
area** — the smallest net gets the highest priority, the KiCad idiom where a
small/nested zone must fill on top of the larger zones it sits inside (equal
areas break deterministically, alphabetical by net name) — and (2) **carves the
per-net outlines** to each net's own pad cluster minus any higher-priority
sibling, so the zones are geometrically disjoint and every net receives real
copper. Nets that are **sole on their layer are unaffected**: they keep the
full board outline and their prior priority (1 for GND-named nets, else 0). If
carving genuinely cannot produce disjoint copper for some net (fully-coincident
pad clusters), the command exits non-zero with an actionable error rather than
writing zero-copper zones. The final summary reports how many zones still cede
copper via an overlap warning.

| Option | Description |
|--------|-------------|
| `-o`, `--output PATH` | Output PCB (default: overwrite input) |

**Examples:**
```bash
kct zones add board.kicad_pcb --net GND --layer B.Cu     # modifies board.kicad_pcb in place
kct zones add board.kicad_pcb --net +3.3V --layer In2.Cu # accumulates onto the GND zone
kct zones batch board.kicad_pcb --power-nets GND:B.Cu,+3.3V:F.Cu
kct zones fill board.kicad_pcb                           # fills all zones in place
kct zones add board.kicad_pcb --net GND --layer B.Cu -o with_zones.kicad_pcb  # side file
kct zones list board.kicad_pcb
```

---

### `placement`

Detect and fix placement conflicts.

```bash
kct placement <subcommand> <pcb_file> [options]
```

| Subcommand | Description |
|------------|-------------|
| `check` | Check for placement conflicts |
| `optimize` | Optimize component placement |
| `suggest` | Generate placement suggestions with rationale |

**Examples:**
```bash
kct placement check board.kicad_pcb
kct placement optimize board.kicad_pcb -o optimized.kicad_pcb
kct placement suggest board.kicad_pcb --format json
```

---

### `optimize-placement`

CMA-ES placement optimizer. Distinct from `kct placement optimize` (physics
/ evolutionary): this command runs a CMA-ES loop with explicit anchor and
feasibility semantics. Implemented in
[`src/kicad_tools/cli/optimize_placement_cmd.py`](../../src/kicad_tools/cli/optimize_placement_cmd.py).

```bash
kct optimize-placement <pcb_file> [options]
```

| Option | Description |
|--------|-------------|
| `--strategy {cmaes}` | Optimization strategy (default: `cmaes`) |
| `--max-iterations N` | Maximum optimizer iterations (default: 1000) |
| `-o`, `--output PATH` | Output PCB (default: overwrite input) |
| `--seed {force-directed,random,current}` | Seed placement method. `current` warm-starts from the board's own footprint positions; its slide-off passes only move parts that overlap or break the 0.2 mm clearance rule, on a 0.05 mm grid (Issue #6250) |
| `--weights JSON` | Custom cost weights: `overlap`, `drc`, `boundary`, `wirelength`, `area`, `creepage`, `cohesion`, `decoupling` (default 2.0; `{"decoupling": 0}` turns off the decoupling-cap affinity term and its snap pass), `group_cohesion` and `group_order` (default 1.0 each; keep same-sheet parts together and in schematic order on multi-sheet designs, `0` turns both off — see [placement-scoring.md](../placement-scoring.md)) |
| `--dry-run` | Evaluate current placement without optimizing |
| `--progress N` | Print score every N iterations (0 disables) |
| `--checkpoint DIR` | Directory for checkpoint save/resume |
| `--no-slide-off` | Disable slide-off overlap resolution (pre-pass on the seed and post-pass on the result) |
| `--anchor-weight FLOAT` | Per-net HPWL multiplier boost for nets that touch `(locked)` footprints. Scales each qualifying net's HPWL by `1 + anchor_weight * (anchored_pins / total_pins)`. **Default 0.0**. |
| `--pad-anchored-wirelength` | Measure the wirelength term between transformed **pad** coordinates instead of footprint centres (issue #4831 M1). **Default off** — the objective is unchanged unless you pass it. |
| `--time-budget SEC` | Wall-clock budget (bounds the feasibility-gated convergence loop) |
| `--allow-infeasible` | Exit 0 even when overlap/DRC/boundary violations remain |
| `--route-check` | Confirm the result with bounded real routes before writing it; keep the board as read if it routes worse (issue #6234). **Default off.** |
| `--route-check-budget N` | Per-net A* node-expansion cap of each `--route-check` route (default 100,000) |
| `-v` / `-q` | Verbose / quiet |

**Anchor-weight discrepancy to know about.** The `--help` text recommends
`2.0 .. 5.0` as a starting range. The validated recipe in
[Placement Optimization → Anchoring Perimeter Footprints](../guides/placement-optimization.md#anchoring-perimeter-footprints)
uses `--anchor-weight 1.0` — the help-text range is the conservative knob
designers would reach for; `1.0` is the value that actually lifted board-05
BLDC from 40% → 60% routing completion in practice. Treat help text as the
ceiling and the guide as the proven floor.

**Pad-anchored wirelength (`--pad-anchored-wirelength`, issue #4831 M1).**
By default every net's HPWL is measured between footprint *centres*, so the
term is blind to where a pad actually sits — and blind to rotation entirely,
since rotating a part leaves its centre unchanged. The flag measures each pin
at its own transformed pad instead (pads are already computed for every
candidate and thrown away today, so the added cost is one dict build per
evaluation). Per-pin fallback: a pin with no pad in the map is still measured
at its component centre, so partial pad data degrades rather than dropping the
net. On this repo's own placement fixtures the two estimators differ by 0.2 %
to 40 % on the *same* layout, so expect different — not merely rescaled —
optimizer trajectories. See
[`docs/placement-pad-anchoring-audit.md`](../placement-pad-anchoring-audit.md).

**Decoupling caps (issue #6020, #6253).** Each decoupling capacitor (one pad
on a supply rail, the other on ground) is pulled onto the IC supply pin it
serves by a `decoupling` affinity term (weight 2.0, on by default), and a snap
pass after the optimizer moves each cap to the nearest free spot beside its
pin. The MCP `optimize_placement` tool runs the same code (same weights keys,
same defaults, same snap), so the two produce the same placement for the same
board and seed; its result carries a `decoupling` list and the snap moves.

**Route check (`--route-check`, issue #6234).** No pre-route score reliably
predicts which of two placements routes better (#5948: HPWL agrees with the
routed outcome on 0.749 of pairs, RUDY is at chance). `--route-check` measures
instead. The board as read is the incumbent. The optimizer result (after
slide-off) and then the decoupling snap each replace it only if a bounded
`kct route` reaches at least the incumbent's completion (routed / requested
nets) with no more post-route DRC errors. Otherwise the incumbent is kept, and
a kept board is written unchanged. The checks run once, after optimization,
never inside the loop: **at most 3 routes per run** (incumbent, optimizer
result, snap). A stage that changes nothing is skipped. Each route is bounded
by `--route-check-budget` node expansions per net
(`--deterministic-budget --per-net-iterations N --deterministic-rescue
--seed`), so the verdict is the same on any machine. The router does not move
parts (`--no-placement-feedback`), and each candidate is routed from a private
temporary copy with its old traces stripped. The text report prints each
stage's incumbent and candidate numbers and its verdict; `--format json` adds
a `route_check` object. The MCP `optimize_placement` tool takes the same
`route_check` / `route_check_budget` options. Cost: a check route takes a few
seconds on board 01 (four parts) and several minutes on board 02, where
negotiated rip-up rounds, not the per-net cap, dominate.

**Feasibility gate.** By default the optimizer exits **1** with
`FATAL: optimizer exited with infeasible placement (...)` on stderr if the
final placement still has overlap/DRC/boundary violations (issue #2821). Use
`--allow-infeasible` to override (recommended only when the next step is a
router that can absorb residual boundary violations). Use `--time-budget` to
bound the "keep going past plateau while infeasible" loop.

**Examples:**
```bash
# Anchored optimization — perimeter parts already marked locked=true
kct optimize-placement board.kicad_pcb \
  --anchor-weight 1.0 --max-iterations 400 --time-budget 120 \
  --allow-infeasible -o optim.kicad_pcb

# Evaluate the seed placement without moving anything
kct optimize-placement board.kicad_pcb --dry-run -v

# Resume from a checkpoint dir
kct optimize-placement board.kicad_pcb --checkpoint .optim_state/
```

See [Placement Optimization Guide](../guides/placement-optimization.md).

---

### `optimize-traces`

Optimize PCB traces.

```bash
kct optimize-traces <pcb_file> [options]
```

| Option | Description |
|--------|-------------|
| `--output`, `-o` | Output file (default: modify in place) |
| `--net` | Only optimize the net with exactly this name (case-sensitive; `GND` does not match `PGND`). Use `--net-pattern` for globs |
| `--net-pattern` | Only optimize nets whose name matches this case-sensitive glob (fnmatch), e.g. `'*GND*'`. Mutually exclusive with `--net` |
| `--no-merge` | Disable collinear merging |
| `--no-zigzag` | Disable zigzag elimination |
| `--no-45` | Disable 45-degree corners |
| `--no-jogs` | Disable lateral jog removal (sliding short sideways steps to the next corner) |
| `--no-staircase` | Disable staircase compression |
| `--no-pull-tight` | Disable PullTight (shortening chains by sliding interior segments) |
| `--no-detour` | Disable detour shortening (replacing a chain with a shorter direct path) |
| `--chamfer-size` | 45-degree chamfer size in mm (default: 0.5) |
| `--verbose`, `-v` | Print a per-net table (segments and length before/after, `(rolled back)` marker) after the summary |
| `--dry-run` | Show results without writing |
| `--pour-slots` | Spread parallel tracks on different nets to clear `pour_slot` advisories. Requires `kicad-cli` and is skipped during a dry run. After each proposed edit, KiCad refills the zones and runs DRC. The optimizer rolls back the edit if any violation count or the number of unconnected items increases, or if the refilled pour is worse than the unedited board's: pour area lost (whole mm^2, rounded up) or a gap the edit opened that did not fill again, reported as `pour_fill` in the `left alone` reason. With `--drc-aware`, it also rolls back an edit that would expose copper through a mask opening (the manufacturer's `mask_to_copper` rule), and the `pour_slots` summary reports whether that screen ran (`mask_to_copper`: `screened`, `partial` with `mask_to_copper_gaps`, or `not_evaluated`). |
| `--pour-slots-pack` | With `--pour-slots`, try moving a pair closer together when spreading it fails. Packing closes the gap to the clearance limit and removes the intervening strip of ground copper, so no fillable strip (and no pour slot) remains. |
| `--quiet`, `-q` | Suppress progress output |
| `--drc-aware` | Roll back per-net optimizations that increase DRC violations (requires `--mfr`) |
| `--mfr` | Target manufacturer for DRC rules (e.g. `jlcpcb`, `oshpark`); required with `--drc-aware` |
| `--project` | Project (`.kicad_pro`, with its sibling `.kicad_dru`) whose rules DRC verification uses (default: the files beside the board) |
| `--allow-default-rules` | Verify against KiCad default rules when no project rules are found (otherwise that is an error) |
| `--layers` | Number of copper layers for DRC checks (default: 2) |
| `--copper` | Copper weight in oz for DRC checks (default: 1.0) |
| `--voltage-map` | Per-net voltage JSON (as for `kct route`); rejects individual edits that would bring a net pair below its pairwise creepage requirement. The summary lists skipped edits by net pair (`creepage_skipped` in JSON) |
| `--creepage-standard` | Creepage standard for `--voltage-map` (`iec60664` or `iec62368`, default `iec60664`) |
| `--pollution-degree` | IEC pollution degree for `--voltage-map` (1-3, default: 2) |
| `--material-group` | Insulation material group for `--voltage-map` (default: `IIIa`) |
| `--hv-threshold` | Minimum net-pair \|ΔV\| that triggers creepage widening (default: 30.0) |
| `--format` | Output format (`text` or `json`); JSON shape in [machine-output.md](machine-output.md) |

---

## AI Integration Commands

### `reason`

LLM-driven PCB layout reasoning.

```bash
kct reason <pcb_file> [options]
```

| Option | Description |
|--------|-------------|
| `--interactive` | Interactive mode |
| `--export-state` | Export state for external LLM |
| `--auto-route` | Auto-route priority nets |
| `--output`, `-o` | Output file |

**Examples:**
```bash
kct reason board.kicad_pcb --interactive
kct reason board.kicad_pcb --export-state > state.json
kct reason board.kicad_pcb --auto-route -o routed.kicad_pcb
```

---

### `mcp`

MCP server for AI agent integration.

```bash
kct mcp serve [options]
```

| Option | Description |
|--------|-------------|
| `--transport {stdio,http}`, `-t` | Transport mode (default: stdio) |
| `--host HOST` | Host address for HTTP mode (default: localhost) |
| `--port PORT`, `-p` | HTTP port (default: 8080) |

**Examples:**
```bash
# Start stdio server (for Claude Desktop)
kct mcp serve

# Start HTTP server
kct mcp serve --transport http --port 8080
```

See [MCP Documentation](../mcp/README.md) for configuration details.

---

### `decisions`

Query the **machine-recorded** placement/routing rationale that the placement
optimizer and autorouter write next to a board (`<board>.kicad_pcb.decisions.json`,
emitted when they run with `record_decisions=True`). Implemented in
[`src/kicad_tools/cli/decisions_cmd.py`](../../src/kicad_tools/cli/decisions_cmd.py).

```bash
kct decisions <subcommand> [options]
```

| Subcommand | Description |
|------------|-------------|
| `show` | Show decisions matching filters |
| `list` | List a summary of all recorded decisions |
| `explain-placement` | Explain why a component is placed where it is |
| `explain-route` | Explain why a net was routed the way it was |

**Examples:**
```bash
kct decisions list board.kicad_pcb
kct decisions explain-placement board.kicad_pcb U1
kct decisions explain-route board.kicad_pcb VBUS
```

> **Not the same as [`kct spec decide`](#spec).** This store is written by the
> *tools*, is regenerated whenever the board is re-placed or re-routed, and is
> read-only from the CLI. Durable *human* design decisions ("why this
> topology?", "why this fab tier?") belong in the `decisions:` list of
> `project.kct` and are written with `kct spec decide`. There is deliberately no
> `kct decisions add` — adding one would collide with this differently-scoped
> command.

---

## Advanced Analysis Commands

### `analyze congestion`

Detect routing congestion hotspots.

```bash
kct analyze congestion <pcb_file> [options]
```

| Option | Description |
|--------|-------------|
| `--format {table,json}` | Output format |
| `--threshold FLOAT` | Congestion threshold (0-1) |

---

### `analyze trace-lengths`

Analyze timing-critical trace lengths.

```bash
kct analyze trace-lengths <pcb_file> [options]
```

| Option | Description |
|--------|-------------|
| `--format {table,json}` | Output format |
| `--net NET` | Analyze specific net |
| `--diff-pairs` | Show differential pair skew |

---

### `analyze thermal`

Detect thermal hotspots and heat sources.

```bash
kct analyze thermal <pcb_file> [options]
```

| Option | Description |
|--------|-------------|
| `--format {table,json}` | Output format |

---

### `analyze signal-integrity`

Analyze crosstalk risk and impedance discontinuities.

```bash
kct analyze signal-integrity <pcb_file> [options]
```

| Option | Description |
|--------|-------------|
| `--format {table,json}` | Output format |

---

### `analyze adjacent-overlap`

Review a selected net's projected copper overlap and voltage stress across
adjacent dielectrics (Issue #11297). The finished, X2-attributed copper of
`--net` on a copper layer is intersected with foreign-net copper on each
adjacent copper layer of the Gerber plots; each connected overlap reports its
layer, net, area in mm², an interior point in mm and the potential difference
in every operating state of the manifest. The dielectric between neighbours is
read from the board stackup's explicit plies and reported as unknown when the
board declares none. Same-net crossings, copper on non-adjacent layers and
copper removed by a clear-polarity object contribute no overlap; missing
potentials, unreadable plots and unattributed copper are listed explicitly.
A design input for stackup review: it is not a same-face spacing check and not
an insulation verdict -- the CAD stack gives nominal dimensions only.

```bash
kct analyze adjacent-overlap <pcb_file> <gerbers> --net NET --states MANIFEST [options]
```

`<gerbers>` is a directory of Gerber files or a ZIP of them.

| Option | Description |
|--------|-------------|
| `--net NET` | Net whose finished copper is reviewed (required) |
| `--layer LAYER` | Copper layer of the net to review (default: every layer carrying it) |
| `--states MANIFEST` | Operating-state manifest declaring per-net node potentials (required) |
| `--format {text,json}` | Output format |

---

### `erc explain`

ERC root cause analysis with fix suggestions.

```bash
kct erc explain <schematic> [options]
```

| Option | Description |
|--------|-------------|
| `--format {table,json}` | Output format |

---

### `constraints check`

Detect constraint conflicts (keepout/grouping/region).

```bash
kct constraints check <pcb_file> [options]
```

| Option | Description |
|--------|-------------|
| `--format {table,json}` | Output format |

---

### `net-status`

Validate net connectivity (unrouted, islands, isolated pads). The
`preflight-routing` step of `kct build` and the readiness check inside
`kct fleet status` both delegate to this analyzer in-process.

```bash
kct net-status <pcb_file> [options]
```

| Option | Description |
|--------|-------------|
| `--format {table,json}` | Output format |
| `--net NET` | Check a specific net (scopes the summary/banner and `--why` diagnoses to it; the normal-path exit code stays board-wide) |
| `--incomplete` | Show only incomplete / unrouted nets |
| `--by-class` | Group output by net class |
| `--legacy-proximity` | Use the pre-v0.20 endpoint-proximity model (default is strict real-copper geometry; mutually exclusive with `--strict`) |
| `--why` | Explain each incomplete net (composes with the strict model and with `--net`) |
| `-v`, `--verbose` | Per-segment / per-pad detail |

Exit code semantics are reused by the `preflight-routing` step in
`kct build` and by `kct fleet status` to decide "ship-ready vs. not".
Note the normal status path exits 2 when **any** net on the board is
incomplete, even under `--net` with a complete selected net (kept for
script compatibility, #4682); `--net X --why` scopes its exit code to the
selected net (0 when X is not stuck, 2 when it is).

**Examples:**
```bash
kct net-status board.kicad_pcb --incomplete --format json
kct net-status board.kicad_pcb --by-class
kct net-status board.kicad_pcb --net DAC_CLK --why   # only DAC_CLK's diagnosis
```

#### `--net`: the per-piece listing

A net in several disconnected pieces gets a piece-by-piece listing under
`--net` (issue #9598): the largest pad island is `piece 1`, smaller islands
follow, and pad-less track/via fragments come last, marked `[no pads]`.

```
[!] GND (1 pads unconnected)
  R3.1     @ (9.50, 20.00) -- needs routing
  -> Fix: Route traces to connect 1 pads
  Pieces (3 disconnected):
    piece 1: R1.1, R2.1
    piece 2: R3.1, via @ 9.50,20.00
    piece 3: via @ 30.00,30.00 [no pads]
```

In `--format json` the same data appears as a `pieces` list on the net:
each entry carries `piece`, `pads[]` (`name` / `position`), `vias[]` as
`[x, y]`, and `stranded_items[]` (track/via labels) for a pad-less
fragment. The key is **absent** (not null) for a single-piece net and in
the board-wide view — per
[`machine-output.md`](machine-output.md) the field is additive, so
`schema_version` is unchanged.

`--net X --why` shows the same block for a `POUR_DISCONTINUOUS` diagnosis
(issue #9612) — the class where a split pour net is actionable — printed
after the `evidence` line, and the net's JSON payload carries the same
`pieces` key. Other classifications and `--why` without `--net` never
print it.

#### `--why`: the access witness

`--why` classifies each incomplete net into the `ESCAPE_BLOCKED` /
`CONGESTION_SATURATED` / `BUDGET_STARVED` / `PLACEMENT_BOUND` /
`POUR_DISCONTINUOUS` taxonomy, and reports the `blocking nets` its
line-of-sight scan finds near the stranded pads.

When a [`<stem>.access_witness.json`](#post-route-sidecars) sidecar sits next
to the board — `kct route` writes one — each diagnosis additionally carries an
**access witness**: the per-pad verdict replayed from the order copper actually
landed in, rather than inferred from the finished board. No flag enables it;
the sidecar is auto-discovered from the board's own directory, and output is
byte-identical to a run without one when it is absent.

| Field | Meaning |
|-------|---------|
| `access at escape end` | Whether the pad still had a legal first move when the escape pre-phase finished (`non-empty` / `empty` / `not-evaluated`). `empty` here means the pad was walled in by *placement*, before the search committed anything |
| `access now` | The same, evaluated after the last journal record |
| `first closed at` | `pass[iteration]` of the commit that emptied the access set, plus its journal record index and kind (`commit` / `rip` / `restore` / `rollback`). `never` when no commit closed it |
| `closing nets` | Net names of the copper that rejected every remaining candidate |
| `closing copper` | Those items as `ref.pin` labels |
| `closing copper class` | Phase 1a's classification of them — `foreign_pad`, `route_segment`, `route_via`, `fixed_fill`, `keepout`, `board_edge`, … |
| `resolver clearances` | The `trace_width` / `trace_clearance` / `via_clearance` / `min_hole_to_hole` values the verdict was decided with |

A pad reported as `access now: non-empty` with `first closed at: never` is the
important negative result: **nothing the router committed took this pad's way
out**. The pad was reachable and the search declined to reach it, which is a
different defect from a stranding and must not be reported as one.

In `--format json` the same data appears under each net's `access_witness`
key, with `pads[]` carrying `access_at_escape_end`, `final_access`,
`first_closed_at`, `first_closed_index`, `first_closed_kind`, `closing_nets`,
`closing_refs`, `closing_copper_class`, `closing_markings` and `reopened`. The
key is **absent** (not null) when no sidecar was found. Full format reference:
[`../diagnostics/access-witness.md`](../diagnostics/access-witness.md).

#### `--why`: the routing plan (issue #5521)

A [`<stem>.routing_plan.json`](#post-route-sidecars) sidecar beside the board
is auto-discovered the same way — again with no flag, and again with
byte-identical output when it is absent. For each stuck net that crosses an
**overflowed corridor** in the plan, `--why` prints the corridor and its
measured relief immediately before the `recommendation:` line:

```
  routing plan:     corridor U2 -> U3 (tiles 17-18, layer 0): demand 14.0 tracks, capacity 9, overflow 5
                    relief: move U3 +2.0/+0.0 mm -> total overflow 0
```

The access witness and the classification are *copper* evidence; the routing
plan is a *capacity measurement* taken before anything was routed. The plan
never reclassifies a net — the `[PLACEMENT_BOUND]` header and the counts are
unchanged — it is a second, independent witness printed alongside.

In `--format json` a sidecar adds exactly two keys: a top-level
`routing_plan` block (`path`, `schema_version`, `total_overflow`,
`overflowed_edges`, `feasible`) and an `overflow_edge` on each crossing
diagnosis. Both are **absent** (not null) without a sidecar. A sidecar built
for a different board, or older than the PCB, is reported on stderr and
ignored rather than guessed from. Full reference:
[`routing-plan.md`](routing-plan.md).

### `board-view`

Draw a routed or partly routed board to answer a routing question. Where
`kct screenshot` plots layers through `kicad-cli`, this reads the board model
and draws what that plot lacks: mm axes, reference designators, pad net
labels, one net outlined in white, and the connections still missing as
magenta dashed ratsnest lines. Needs matplotlib
(`pip install 'kicad-tools[visualization]'`), not `kicad-cli`.
Implemented in [`src/kicad_tools/boardview/`](../../src/kicad_tools/boardview/).

```bash
kct board-view overview <pcb_file>                    # whole board, every missing link
kct board-view net <pcb_file> <net>                   # crop round one net, net highlighted
kct board-view layers <pcb_file> <net>                # that crop, one panel per copper layer
kct board-view crop <pcb_file> x0 y0 x1 y1 [--net N]  # an explicit window, in mm
kct board-view list <pcb_file>                        # missing pad pairs as JSON, no image
```

| Option | Views | Meaning |
|---|---|---|
| `-o, --output PATH` | image views | PNG path (default `<pcb>-<view>[-<net>].png` beside the board) |
| `--absolute` | all | Sheet-absolute coordinates instead of board-relative |
| `--max-size PX` | image views | Longest image side (default 1568) |
| `--margin MM` | `net`, `layers` | Margin round the net (default 4) |
| `--format text\|json` | all | `list` defaults to `json`; the others to `text` |

**Coordinate frame.** Axes are board-relative by default: (0, 0) is the
`Edge.Cuts` minimum corner. That is the frame of `kct net-status` and
`kct pcb move-footprint --to`, so a position read off the image can be passed
straight to them. `kct check` reports violation locations sheet-absolute,
which is the axis value plus the board origin; `--absolute` draws in that
frame, so a `crop` window can be taken from a `kct check` location. The image
title and the JSON both name the frame and give the origin.

**Missing links.** They come from the connectivity model behind `kct check`
(`NetStatusAnalyzer`, which traces zone fill), one link per open connection,
drawn between the closest pads of two copper islands. A pour net that
`kct check` treats as advisory (it owns filled copper that misses a pad) gets
no link and is listed under `pour_advisory`. Zone pours themselves are not
drawn, so a pad with no track into it may still be connected.

**Reading the image.** Good for: why a net is stuck, where a via could go,
whether the placement is sensible, whether one layer carries everything. Not
for clearances, widths, connectivity or counts, which `kct check`,
`kct net-status` and `kicad-cli pcb drc` compute exactly. A reading is a
hypothesis; confirm it with those tools before acting on it.

Pad net labels appear only when the scale reaches 40 px/mm (a window of about
35 mm or less); the highlighted net's pads are labelled `pad:net`.

---

## Cost Commands

### `estimate cost`

Estimate manufacturing cost.

```bash
kct estimate cost <pcb_file> [options]
```

| Option | Description |
|--------|-------------|
| `--format {table,json}` | Output format |
| `--mfr {jlcpcb,pcbway,oshpark,seeed}` | Manufacturer |
| `--quantity N` | Board quantity |
| `--bom FILE` | Component BOM: a `.csv` (columns such as `Reference`/`Designator`, `Value`/`Comment`, `Footprint`/`Package`, `LCSC`, `MPN`) or a `.kicad_sch` schematic. An unreadable or empty CSV exits 1; notices go to stderr so `--format json` stdout stays one document. |

---

### `parts availability`

Check LCSC stock availability.

```bash
kct parts availability <schematic> [options]
```

| Option | Description |
|--------|-------------|
| `--format {table,json}` | Output format |
| `--quantity N` | Required quantity |

---

### `suggest alternatives`

Suggest alternative parts for unavailable components.

```bash
kct suggest alternatives <schematic> [options]
```

| Option | Description |
|--------|-------------|
| `--format {table,json}` | Output format |

---

## Utility Commands

### `config`

View and manage configuration.

```bash
kct config [options]
```

| Option | Description |
|--------|-------------|
| `--show` | Show current configuration |
| `--set KEY VALUE` | Set a configuration value |
| `--reset` | Reset to defaults |

---

### `interactive`

Launch interactive REPL mode.

```bash
kct interactive [pcb_file]
```

Provides an interactive shell for exploring and modifying PCB files.

---

### `voltage-map-merge`

Merge two or more per-scenario voltage maps into one **envelope map** for the
interval-aware `--voltage-map` consumers (`kct creepage`, `kct audit`,
`kct repair-creepage`, `kct route-link`). Author one map per operating
scenario of the board (e.g. mains forward vs. reverse) and merge, instead of
hand-writing an envelope of ranges plus one `_pair_bounds` entry per
varying-net pair:

```bash
kct voltage-map-merge forward.json reverse.json -o envelope.json
```

Each net becomes the span of its per-scenario potentials (`{"min": …, "max": …}`;
a plain scalar when every scenario agrees). For every net pair whose envelope
span overstates its real difference — nets that move together across scenarios
(a follower bank riding the line) but not in the envelope — a generated
`_pair_bounds` entry caps the pair back to its worst per-scenario |ΔV|
("always the same potential" is `max_dv: 0`). A net present in only one
scenario is treated as 0 V in the others (the consumers' own unmapped-net
default). The scenarios must agree on `_edge_voltage` and must not carry
their own `_pair_bounds` (issue #9582).

`--format json` (see [Machine output](machine-output.md)) emits one JSON
document on stdout — the input/output paths, the net and generated
`_pair_bounds` counts, and the `route_understated_pairs` array (below) — so
machine consumers need not scrape stderr; failure paths emit
`{"error": …}` with unchanged exit codes.

> **Route-time limitation (#4411):** `kct route` and `kct pcb` read the map
> through `load_signed_voltage_map`, which collapses each net's range to its
> largest-magnitude endpoint *with its sign*. On a merged envelope a
> sign-flipping net and its opposite bank can collapse to the same endpoint,
> scoring those pairs **below** the census value — down to 0 V, dropping them
> from the route widening matrix entirely. When the merged map contains such
> pairs the command warns on stderr, naming them, and the `--format json`
> document carries them in its `route_understated_pairs` array. For
> route-time spacing,
> drive `kct route` / `kct pcb` with a **per-scenario** map (correct within
> each scenario) and use the merged envelope for the `kct creepage` /
> `kct audit` gate. Teaching the route consumers to difference intervals is
> #4411 follow-up work.

### `converter-isolation`

`kct converter-isolation BOARD.kicad_pcb DECLARATION.json [--format json]` reports
the largest observed input-to-output voltage difference for each declared converter
and compares its declared working stress with sourced continuous ratings. The
command reads the MPN purchasing property from the placed footprint, using the
same aliases as the board BOM. Each physical reference can have its own pin
groups and operating conditions. Run `kct creepage` separately for copper distances.

For example, a declaration for one converter could read as follows. Replace
the illustrative part number, values and citations with the ordered part’s
data and the circuit’s working-waveform analysis.

```json
{
  "scenarios": {"positive crest": "positive.json", "negative crest": "negative.json"},
  "converters": [{
    "reference": "PS2",
    "primary_pins": ["1", "2"],
    "secondary_pins": ["5", "7"],
    "working_stress": {
      "value": 300, "basis": "dc", "unit": "VDC", "insulation_class": "functional",
      "source": "Circuit working-voltage analysis, section 2"
    }
  }],
  "parts": {
    "EXAMPLE-12": {
      "working_ratings": [{
        "value": 400, "basis": "dc", "unit": "VDC", "insulation_class": "functional",
        "source": "EXAMPLE-12 data sheet, isolation table"
      }],
      "withstand_tests": [{
        "value": 6000, "unit": "VDC", "duration_s": 60, "insulation_class": "functional",
        "source": "EXAMPLE-12 data sheet, production test"
      }]
    }
  }
}
```

Scenario paths are relative to the declaration. A voltage map such as
`{"V12": 12, "GND": 0, "BUS": -187, "OUT": -175}` gives simultaneous signed
terminal potentials in volts. For each scenario the report gives the primary
and secondary pin numbers, nets and signed potentials at the largest observed
absolute difference. Ties use declaration order. Missing potentials, ambiguous
pads and non-degenerate voltage intervals appear under `unresolved_terminals`.
In that case the reported peak covers only the resolved pairs. Pair caps and
same-footprint copper exceptions have no role in this measurement.

`working_stress`, `parts`, `working_ratings` and `withstand_tests` are optional.
A comparison needs a sourced nonnegative magnitude on both sides, matching
insulation classes (functional, basic, supplementary, double or reinforced),
and a common basis and unit (`dc`/`VDC`, `ac_rms`/`VAC`, or
`repetitive_peak`/`Vpk`). Put applicable waveform or operating limits in
`conditions` on both records. Conditions match as exact text and are required
for repetitive peaks. The circuit declaration supplies the working magnitude
across the entire boundary independently of the scenario peaks.

Exit 0 means every declared boundary is within its compatible working rating.
Exit 1 reports an exceeded rating or unqualified evidence. An isolated mapped
peak, a timed proof test, or incomplete terminal coverage cannot establish a
within-rating result. Exit 2 reports unreadable or invalid input.

### `transient-pair-stress`

Time-aligned pair voltage stress from a transient capture (Issue #11273). The
per-net `{min, max}` voltage maps that `--voltage-map` consumes bound every
net pair by independent interval differencing, which assumes each net hits its
extreme at the same instant; nets that move together (common mode) are
therefore overstated — a 120 V supercapacitor bank whose two connector pins'
ranges allow 578.71 V while the largest simultaneous differential is
120.03 V. This command reads a time-aligned CSV capture and reports, per net
pair, the largest **simultaneous** |V(a) − V(b)| with the actual witness row,
beside the range bound. It is descriptive only: no insulation rule is applied,
and the `voltage-map-merge` / `--voltage-map` workflow is unchanged.

```bash
kct transient-pair-stress capture.csv \
  --channel outer=BANK_OUTER --channel return=BANK_RETURN \
  --reference-note "neutral (floating bank)" \
  --class switching_transient --format json
```

| Option | Description |
|--------|-------------|
| `CAPTURE.csv` | One or more CSV captures: one row per sample, one column per channel, values in volts relative to the common reference. Several captures (channels split across files) must carry the same sample set; they are never resampled. |
| `--channel` `CHANNEL=NET` | Map a capture column to a KiCad net (repeatable; each net from exactly one channel). |
| `--reference` `NAME` | The common reference every value is measured against, as a capture column or a mapped net name. |
| `--reference-note` `TEXT` | The common reference as a free-form label, recorded verbatim (when it is neither a column nor a net). Exactly one of `--reference` / `--reference-note` is required. |
| `--class` `{fault,switching_transient,working_voltage}` | Required, caller-supplied capture class; recorded only. |
| `--time-column` `NAME` | The shared time column, in seconds, strictly increasing (default `time_s`). |
| `--case-column` `NAME` | The run/case id column: it must hold one value per capture and the captures must agree (default: the first column named `run` / `case` / `case_id` / `run_id` across all captures' headers, if any; every capture must then carry it, so one that lacks it is refused). |
| `--pair` `A,B` | Restrict to the named net pair (repeatable; default: every pair of mapped nets, in sorted net order). The first spec's order fixes the sign of `dv_signed`. |
| `-o`, `--output` `PATH` | Also write the JSON report to `PATH`. A refusal writes nothing. |
| `--format` `{text,json}` | `json` emits the report as one document on stdout; text prints a per-pair table. |

Per pair the report carries `max_abs_dv`, the `witness` (the first row
attaining it: `row_index`, `time_s`, `dv_signed`, `tie_count`, `case_id` and
the signed value, channel and source capture of each node), the `range_bound`
(`max_a_minus_min_b`, `max_b_minus_min_a` and their largest magnitude, plus
each net's min/max), and `range_bound_excess` (how far the range bound
overstates the simultaneous peak). The document also states the units, the
event coverage (first/last time, sample count, min/max step), the input
provenance (each capture's path and sha256, the mapping, the reference) and the
tie rule. Refused with exit 1 and nothing written: a mapped channel missing
from every capture or present in more than one, a net mapped from two channels,
mixed runs, differing sample sets between captures, non-numeric or non-finite
samples, non-monotonic or duplicate time, fewer than two samples, and a
missing or unknown reference.

### `creepage-coverage`

Coverage preflight for a grouped creepage review of a board revision (Issue #10909). `kct creepage --pair-groups` measures exactly the comparisons its group file lists, so a net whose copper changed but which the file lists only as somebody else's peer is measured against nobody, and the screen keeps passing while that net's own spacing against the other peers and the board outline was never requested. The command measures nothing: it lists the nets whose copper changed between two revisions and the changed-net/peer pairs the selection never asks for.

```bash
kct creepage-coverage origin/main:board.kicad_pcb board.kicad_pcb \
  --peers peers.json --pair-groups groups.json \
  --state charged=charged.json --state discharged=discharged.json \
  --fail-on-missing
```

Each side is a `.kicad_pcb` path or a git `REV:path` spec, as for `kct pcb diff`. `--peers` (required, repeatable) declares the required peer groups: a JSON object mapping a group name to a list of net names, with `<board edge>` as an ordinary member naming the outline.

```json
{"storage": ["/CHG", "/STORAGE_POS", "/SRC_NEG"], "line": ["/FUSED_LINE"], "reference": ["/REF_COND"], "edge": ["<board edge>"]}
```

Every changed-copper net must be compared with every declared peer (itself excepted). A `--pair-groups` file is accepted as the declaration too: its groups become the peers and its comparisons are ignored. `--pair-groups` and `--pair` describe the selection under review, in the `kct creepage` forms. Changed copper means any added, removed or changed track, via, pad, zone outline or zone fill in the `kct pcb diff` of the two boards; silk, mask and outline edits are not triggers, and a pad reassigned between two nets changes both.

Every required pair the selection leaves without a measurement is reported with one reason, never mixed:

| Reason | Meaning | Fix |
|---|---|---|
| `absent_conductor` | An endpoint other than `<board edge>` is not on the NEW board or carries no copper there; it outranks the other two | the board or the declaration |
| `not_requested` | No `--pair-groups` comparison and no `--pair` asks for the pair | add the comparison to the selection |
| `missing_voltage` | The pair is requested, but in a listed state an endpoint is absent from that state's voltage map (the census reports it as `no_potential`) | add the potential to that state's map |

Repeat `--state NAME=FILE` to name each operating state (`kct creepage --voltage-map` format); a `missing_voltage` pair lists the states it applies to, the other reasons apply to every selected state. Without `--state` no potential is checked.

Exit 0 means the check ran, also when pairs are missing, so an intentional partial screen keeps working; the text report says `COMPLETE` or `INCOMPLETE` either way. `--fail-on-missing` exits 2 instead when any pair is missing, for CI. Exit 1 means an input could not be read. `--format json` carries `changed_nets`, `required_pairs` and `missing_pairs` (see [Machine output](machine-output.md)).

### `creepage-compare`

Before/after comparison of two saved creepage reports (Issue #11268). `kct creepage --format json` is a per-run census, so a reviewer of a manual route edit who sees the same failing-pair count before and after has to diff the two documents pair by pair to learn that the edit resolved two failures and introduced two others. `kct creepage-compare BEFORE AFTER` is that diff: it reads the two reports of the same `kct creepage` invocation run on the two revisions and measures nothing. No board is read, no census is re-run (re-measuring would reintroduce the assumption drift the saved reports already pin), and nothing is written.

```bash
kct creepage board.kicad_pcb --voltage-map hv.json --standard iec60664 --pollution-degree 2 --format json > before.json
kct creepage board.kicad_pcb --voltage-map hv.json --standard iec60664 --pollution-degree 2 --format json > after.json
kct creepage-compare before.json after.json
```

Creepage and clearance are classified separately, because one pair can clear a slot-lengthened surface path and still fail its straight-line air gap. A pair is identified by its unordered net pair, its kind and its relationship; where several rows share that identity (per-pad-pair exception rows) the worst row per metric is compared. The binding copper layer is reported on each side rather than being part of the identity, because a revised pair often moves to another layer. `board` rows stay separate from `same_footprint` and `attach_zone` rows of the same nets: a component's own pin pitch is not a layout defect. Whole-row and per-metric waivers count exactly as the census exit code counts them, so a waived shortfall is never a failure.

| List | Meaning |
|---|---|
| `resolved` | failed before, passes (or is no longer measured) after |
| `newly_failing` | passed or was absent before, fails after |
| `worsened` | fails on both sides and the shortfall grew |
| `improved` | fails on both sides and the shortfall shrank; still failing |
| `unavailable` | no verdict is possible; see below |

Each entry names both sides' layer, measured and required distance, and witness items (the census `witness` `item_a` / `item_b`), so a new back-layer via or an internal sense trace can be located without re-reading the reports. Pairs that pass on both sides are not listed.

Comparability is read from the reports. A differing standard context (standard, edition, pollution degree, material group, insulation, manual minimum, dimension X or routed-edge tolerance) or voltage map turns every failing pair `unavailable` with reason `standard_differs` or `voltage_map_differs` and sets the top-level `comparable` flag false: the same measured distance can pass one requirement and fail the other, so no verdict is guessed. With matching contexts, a pair whose governing requirement still differs between the reports is `requirement_differs`, and a pair present on one side only because the other report's pair selection (a --pair / --pair-groups diagnostic) never asked for it, or asked and could not measure it, is `not_measured_before` or `not_measured_after`. A pair absent on one side of two same-scope censuses has no copper left to fail, which is a resolution or a new failure.

Exit 0 means no pair newly fails or worsened, also when comparisons are unavailable, so a partial comparison keeps working; `--fail-on-unavailable` exits 2 instead when any comparison is unavailable, for CI. Exit 2 on a regression lets a locally edited board use the same protection as an automated repair. Exit 1 means an input could not be read or is not a creepage report (a board file is refused: save its census first). `--format` with `json` carries `comparable`, `scope`, a `creepage` and a `clearance` block and `regression` (see [Machine output](machine-output.md)).

---

### `transient-device-stress`

Simultaneous MOSFET terminal voltage, current and SOA witnesses from a
transient capture (Issue #11485). A switching fault can stay inside a device's
absolute drain-voltage and drain-current ratings and still leave its forward
safe operating area, because the two only matter at the **same sample**.
`transient-pair-stress` reports simultaneous voltage differences; this command
is its per-device `Vds × Id` counterpart, so a simulation and a first-article
bench capture can be compared mechanically. It is descriptive: every unit,
sign convention and channel binding comes from the spec, nothing is resampled
and an SOA curve is never extrapolated.

```bash
kct transient-device-stress devices.json --format json
kct transient-device-stress devices.json --capture fault.csv -o stress.json
```

`devices.json` (unknown fields are refused):

```json
{
  "capture": "fault.csv",
  "devices": [
    {"id": "Q1",
     "drain_voltage_channel": "V(d)", "source_voltage_channel": "V(s)",
     "drain_current_channel": "I(d)",
     "time_column": "time", "time_unit": "us",
     "voltage_unit": "V", "current_unit": "A",
     "current_sign_convention": "into_drain_positive",
     "case_id": "fault-3",
     "power_threshold_w": 2000,
     "capture_case_temperature_c": 25,
     "model_assumptions": {"terminal_capacitance": "Coss 120 pF"},
     "soa": {"points": [{"vds_v": 10, "id_a": 100}, {"vds_v": 100, "id_a": 10}],
             "vds_max_v": 120, "case_temperature_c": 25, "pulse_duration_s": 1e-4}}
  ]
}
```

| Option / field | Description |
|--------|-------------|
| `SPEC.json` | The device spec. Relative `capture` paths resolve against the spec's directory. |
| `--capture` `CAPTURE.csv` | Default capture for devices that declare none; overrides the spec's top-level `capture`. A device's own `capture` still wins. |
| `-o`, `--output` `PATH` | Also write the JSON report to `PATH`. A refusal writes nothing. |
| `--format` `{text,json}` | `json` emits the report as one document on stdout. |
| `time_unit` / `voltage_unit` / `current_unit` | Required: `s\|ms\|us\|ns`, `V\|mV\|kV`, `A\|mA\|uA\|kA`. |
| `current_sign_convention` | Required: `into_drain_positive` or `out_of_drain_positive`. |
| `case_id` | The run id, declared and/or taken from a single-valued `run` / `case` / `case_id` / `run_id` (or `case_column`) column; a declared id must match the column. One of the two is required. |

A device's drain voltage, source voltage, drain current and time are read from
**one** capture and paired at the same row; another device or acquisition never
supplies a channel. Two devices on one capture may share a voltage node (a
half-bridge switch node) but not a `drain_current_channel`.

Per device the report carries `peak_forward_power` (the first row attaining the
largest forward-quadrant `Vds × Id`: `row_index`, `time_s`, `vds_v`, `id_a`,
`vd_v`, `vs_v`, `id_raw`, `power_w`, `tie_count`, `case_id`, `capture`),
`reverse_conduction` (kept out of the forward peak and the SOA comparison),
`terminal_energy` (trapezoidal forward, reverse-conduction, negative and net
energy — **terminal** energy, including reactive output-capacitance
displacement energy, never labelled channel dissipation), `coverage` (sample
count, span, min/max/median step), `power_threshold` spans, provenance (spec and
capture sha256, columns, units, sign convention), `model_assumptions` verbatim
(`null` when absent) and `information_gaps`. With an `soa`, forward samples inside
the polyline's voltage domain are compared by log-log interpolation
(`max_ratio_witness`, exceedance spans and witnesses, `vds_max_v` exceedances);
samples outside the domain are counted under `undefined_domain` and prevent an
unqualified `within_soa`. Missing SOA or capture temperature, a missing pulse
duration, a capture hotter than the curve, an excursion longer than the pulse,
several excursions against a single-pulse curve and sampling coarser than the
pulse each become an `information_gaps` entry with a stable `code`.

Exit 0 on a valid report (whether or not a device exceeds its SOA), 1 on a refused
spec or capture.

### `transient-rearm-check`

Check a time-aligned transient capture for a **fresh command edge on each
channel after every fault re-arm** (Issue #11278). Level checks at fixed
offsets pass a capture in which a gate command was already high *before* the
re-arm: the permit rises, both driver inputs reach 3.3 V, and nothing shows
that one channel never produced its own edge. This command applies a declared
rule to the order of transitions instead. It is read-only and applies no
electrical judgement: thresholds, polarity, propagation budget and timing
tolerance come only from the rule file, and the report records the sha256 of
both inputs.

```bash
kct transient-rearm-check capture.csv rearm.json
kct transient-rearm-check capture.csv rearm.json --format json
```

The capture is a CSV with a strictly increasing `time_s` column and one named
column per signal (unreferenced columns are ignored). The rule has no optional
fields:

```json
{
  "fault": {"signal": "TRIP", "threshold": 1.5, "polarity": "active_high"},
  "arm": {"signal": "PERMIT", "threshold": 1.5, "polarity": "active_high"},
  "channels": [
    {"name": "A",
     "command": {"signal": "CMD_A", "threshold": 1.6, "polarity": "active_high"},
     "output":  {"signal": "DRV_A", "threshold": 2.0, "polarity": "active_high"},
     "max_propagation_s": 2e-07}
  ],
  "timing_tolerance_s": 2e-08
}
```

Semantics:

- A **crossing** is the sample pair across which a signal moves from the
  inactive to the active side of its threshold (`>` for `active_high`, `<` for
  `active_low`; a sample exactly at the threshold is inactive). The crossing
  time is the **later** sample of the pair; nothing is interpolated. A signal
  already active at the first sample has no crossing and is reported as held
  from capture start.
- An **epoch** begins at each arm crossing that follows a fault assertion (or
  at the first arm crossing when the capture holds no fault). The next fault
  assertion closes it, so a command seen in one epoch never counts for a
  later one.
- A channel is **enabled** in an epoch when its output crosses at or after the
  arm inside the epoch. An output that never does is `not_enabled`, which is
  not a failure.
- An enabled channel needs a command crossing on its **own** command signal
  inside the epoch, and its output must follow that crossing within
  `max_propagation_s`.

Per epoch and channel the report gives `fault_time_s`, `arm_time_s`,
`command_time_s` and `output_time_s` (with row indices), a `verdict` in
`pass` | `fail` | `indeterminate` | `not_enabled`, a `reason`, and a
`witness`: the actual capture rows bracketing each crossing.

| Verdict | Reason | Meaning |
|---|---|---|
| `pass` | `fresh_command` | The channel's own command crossed after the arm, outside the tolerance, and the output followed within `max_propagation_s` |
| `fail` | `stale_command` | The command was already active at the arm (it crossed before the arm, or was high from capture start) and never rose again in the epoch; an edge on another channel does not clear it |
| `fail` | `output_before_command` | The output went active with no command transition in the epoch, or before the fresh command edge |
| `fail` | `output_late` | The output followed the command later than `max_propagation_s` |
| `indeterminate` | `within_tolerance` | The command crossing is within `timing_tolerance_s` of the arm crossing, so their order cannot be resolved |
| `indeterminate` | `sample_interval_exceeds_tolerance` | The median sample interval around the arm (`indeterminate_edge: "arm"`) or the command edge (`"command"`) is wider than `timing_tolerance_s`; capture finer or widen the tolerance |
| `not_enabled` | `output_never_active` | The output was inactive at the arm and never went active in the epoch; it does not count toward the exit code |
| `not_enabled` | `output_active_at_arm` | The output was already active at the arm and did not cross inactive-to-active in the epoch (e.g. a driver held on through the fault); it does not count toward the exit code |

`indeterminate` is never a pass. Because a declared tolerance is a demand on
resolution, a capture sampled coarser than the tolerance around either edge is
reported `indeterminate` even when the command is obviously late; a tolerance
of 0 therefore cannot be resolved by any sampled capture.

Refusals -- an unknown or duplicate signal name, a non-numeric or non-finite
value, a non-monotonic or duplicate `time_s`, fewer than two rows, any missing
rule field, a negative tolerance or propagation budget, or a duplicate channel
name -- exit 1 with `{"error": ..., "success": false}` and no report. Exit 0
only when every enabled channel in every epoch passes; 1 on any `fail`;
2 when nothing fails but a verdict is `indeterminate`. `--format json` emits
the whole report as one document (see
[Machine output](machine-output.md)).

---

## Output Formats

Most commands support multiple output formats:

| Format | Description |
|--------|-------------|
| `table` | Human-readable table (default) |
| `json` | Machine-readable JSON |
| `csv` | Comma-separated values |

Use `--format` to specify:
```bash
kct symbols project.kicad_sch --format json
```

### Machine output: `--format json` is canonical

**`--format json` is the canonical machine-output spelling for every `kct`
subcommand.** A few older commands (`placement refine`, `calibrate`, the
`footprint generate` shape subcommands) also carry a boolean `--json` flag;
it is a permanently supported **legacy alias** for `--format json` — the two
spellings are equivalent, and either one requesting JSON wins. New commands
must use `--format` with a `json` choice, never a new `--json` flag.

See [Machine output](machine-output.md) for the full design note: the audited
per-subcommand inventory, the exemption list, and the rules for adding
machine output to new commands.

---

## Exit Codes

### Default (non-sign-off commands)

| Code | Meaning |
|------|---------|
| 0 | Success |
| 1 | Error (invalid input, file not found, etc.) |
| 2 | Invalid arguments (argparse usage error; true for every command) |
| 130 | Interrupted (Ctrl+C) |

Sign-off commands also use `2` (and some `1`) for findings, so the default
table does not apply to them; see the next section.

### Sign-off exit codes

The commands that judge a board keep **two numbering ladders** (operator
decision on #7230, option 1): the `drc` family returns `1` for "board has
errors", while `check`/`audit` return `2` and keep `1` for "the tool could not
run". View and format flags (`--net`, `--type`, `--category`, `--sheet`,
`--errors-only`, `--format`) never change the exit code (#7230). Rather than
mapping numbers per command, pipelines should read the top-level JSON
`verdict` (`pass`|`fail`|`incomplete`; `gate_verdict` for `kct audit`, whose
`verdict` is its own `ready`|`warning`|`not_ready`) and `exit_code`, which
come from the same call that decides the process exit.

The ladders live in `EXIT_LADDERS` in
[`src/kicad_tools/cli/_gate.py`](../../src/kicad_tools/cli/_gate.py)
(`gate_exit_code`); `tests/test_gate_exit_code_7230.py` checks this table
against it.

| Command | Ladder | Errors | Warnings with `--strict` | Check not run | Tool could not run |
|---------|--------|--------|--------------------------|---------------|--------------------|
| `kct drc` (plain and `--mfr`) | `drc` | 1 | 2 | 2 (schematic parity NOT RUN; 0 with `--allow-incomplete`) | 1 |
| `kct erc` | `drc` | 1 | 2 | — | 1 |
| `kct validate --sync` | `drc` | 1 | 2 | — | 1 |
| `kct sch validate` | `sch` | 1 | 1 | 1 (a requested check did not run) | 1 |
| `kct check` (meta rollup and `--drc-only`) | `check` | 2 | 2 | 2 (a sub-check NOT RUN; 0 with `--allow-incomplete`; `--drc-only` runs no sub-checks, and exits 0 with `verdict: "incomplete"` when the default mask check did not complete) | 1 |
| `kct audit` | `check` | 2 | 2 | — (a could-not-verify gate reads as `warning`: 0, or 2 with `--strict`) | 1 |
| `kct readiness` | — | 1 (`blocked`) | — | 1 (`unverified`) | 2 |
| `kct fleet status` | — | 2 (any board not ship-ready, or no boards found) | — | — | — |

Errors take precedence over warnings, and warnings under `--strict` over a
check that did not run. Warnings without `--strict` always exit 0. `readiness`
and `fleet` are not on `gate_exit_code` and keep their own numbering.

### `kct route` ladder

The router reports routing completion and several post-route checks. Source of truth: the `exit codes:`
epilog in [`src/kicad_tools/cli/route_exit_codes_help.py`](../../src/kicad_tools/cli/route_exit_codes_help.py)
(the epilog of `route_cmd._route_parser`, the only `kct route` parser, so
`kct route --help` prints it), expanded by the
`# Exit codes:` comment block in `route_cmd.py`'s `_main_impl`
(`main` is a thin wrapper around it).

| Code | Meaning |
|------|---------|
| 0 | Routing met the completion threshold and no gated check failed. Fully connected copper with post-route DRC errors exits 3 on every path (issue #10057). For a DRC gate, run `kct check <routed.kicad_pcb> --drc-only` on the saved board. |
| 1 | Fatal failure — no nets routed |
| 2 | Partial routing — below `--min-completion`, or requested nets are placement-blocked |
| 3 | Post-route validation or processing failed. Causes include remaining DRC violations, a connectivity rollback under `--auto-fix` (issue #2852), a failed `--voltage-map` HV pairwise audit (issue #4588), failed selective zone filling, unavailable native fill capability, or a staged repair that could not verify fixed copper and net membership. On any finishing path — direct or escalated — fully connected copper that fails only post-route DRC sets `summary.failure_reason` to `"post_route_drc"` in JSON (issues #10049, #10057). Other causes omit this key. |
| 4 | Partial routing **and** clearance violations remain — segment-segment (issue #1666) or HV pairwise (issue #4588) |
| 5 | Interrupted by SIGINT with partial results saved (file on disk is valid) |
| 8 | `--complete`: one or more previously-unconnected links remain unroutable (issue #4477) |
| 9 | A pre-route gate fired — **detailed routing was not started**. Two opt-in gates share this code and the stderr prefix says which: `[crosstail-gate]` — `--census-advisory-gate`'s replayed crossing-tail census (`--census-advisory <report.json>`) predicts an inert crossover lattice, refused before any router or component loading, so nothing at all was spent (issue #4799; see [crosstail-census-report](crosstail-census-report.md#turning-the-prediction-into-a-gate)); `[plan-gate]` — `--plan-gate` found `overflow_report.feasible` false, refused after the report-only plan stage (board loaded, plan under 5 s) but before any detailed routing, and overridable with `--force` (issue #5510 Phase 1c; see [`routing-plan.md`](routing-plan.md)). For both, the fix layer is placement / escape planning / stackup, not the router. Neither is ever returned without its flag. |
| 10 | **UNVERIFIED** — the run would have exited 0 (completion threshold met, no failure found), but the post-route DRC and/or the stranded-pour check (issue #5785) did not complete: the hard `--timeout` could not cover it; kicad-cli crashed, was killed or hit its per-call DRC timeout (issue #6724); or the pour completion loop raised internally (issue #10710). The board is saved but **not verified**: run `kct check <board> --mfr <manufacturer>` before manufacturing. Only ever replaces exit 0 — a run with a known failure keeps its own code. A stranded-pour check skipped under `--allow-stranded-pour-pads` does not count. `--format json` reports `summary.verdict` as `"unverified"` (issue #6273). |
| 124 | The wall-clock budget ran out (the default 90 s, or `--timeout`) and the supervisor stopped the run before it could save normally. The output names the copper written so far and the `--resume` command that continues from it; `<output>.timeout.json` has the details. Nothing is promoted to `--output`. A run that stops at the budget and still saves normally keeps code 2 (or 10) instead (issue #11595). |

> **Consumer note (issues #4588 / #4607).** `kct build` and `kct pipeline`
> forward `--voltage-map` (plus `--creepage-standard`, `--pollution-degree`,
> `--material-group`, `--hv-threshold`) to their underlying `kct route`
> invocation. The exit-3/4 handling then splits on voltage-map presence,
> because the exit code alone cannot distinguish which of the shared meanings
> fired:
>
> - **Without a voltage map** (byte-identical to the historical behaviour):
>   exits 2-5 are non-fatal warnings and the build/pipeline continues to
>   verification, which surfaces any remaining DRC violations.
> - **With a voltage map**: exits 3 and 4 are **fatal** — the clearance-dirty
>   copper may be an HV pairwise-clearance (creepage) failure, and such a
>   board must not flow on to verification and manufacturing export as
>   "completed with warnings". Exits 2 and 5 keep their soft handling.
>
> Because the audit only runs inside the `kct route` subprocess, both
> consumers also **refuse loudly** (instead of silently dropping the audit)
> when a voltage map is set but the route step would not reach `kct route`:
> `kct build` fails fast when the board routes via a route recipe/script
> (Tier 1–3 — those build their own router invocation and cannot carry the HV
> flags), and `kct pipeline` fails fast instead of skipping the route step on
> an already-routed board. In both cases the message points at
> `kct creepage <board> --voltage-map …` for a non-destructive audit of the
> existing copper.

### `kct optimize-placement`

| Code | Meaning |
|------|---------|
| 0 | Optimizer converged to a feasible placement (or `--allow-infeasible` was set) |
| 1 | Final placement infeasible — overlap / DRC / boundary violations remain (issue #2821). Override with `--allow-infeasible`. |
| 2 | Invalid arguments |
| 130 | Interrupted (Ctrl+C) |

### `kct fleet status`

Source of truth: the `Exit Codes:` section of the module docstring in
[`src/kicad_tools/cli/fleet_cmd.py`](../../src/kicad_tools/cli/fleet_cmd.py).

| Code | Meaning |
|------|---------|
| 0 | All surveyed boards are ship-ready |
| 1 | Argparse / IO error |
| 2 | One or more boards are not ship-ready (also returned when no boards are found, since "no ship-ready boards" is treated as not-ship-ready). Matches `kct net-status` semantics. |

---

### `skills`

Install the `kct` agent skills that ship inside the kicad-tools wheel
(`kicad_tools/agent_skills/kct/*.md`), and find the installed copy.
`kct skills install` renders their harness-neutral placeholders for one agent
harness and writes them where that harness looks. Files outside the `kct`
namespace are never touched.

Implemented in
[`src/kicad_tools/cli/commands/skills.py`](../../src/kicad_tools/cli/commands/skills.py)
and [`src/kicad_tools/agent_skills/__init__.py`](../../src/kicad_tools/agent_skills/__init__.py).

```bash
kct skills install                         # .claude/commands/kct/*.md
kct skills install --user                  # ~/.claude/commands/kct/*.md
kct skills install --target /tmp/x         # /tmp/x/kct/*.md
kct skills install --harness codex         # .agents/skills/kct-<name>/SKILL.md
kct skills install --harness opencode      # .opencode/commands/kct/*.md (/kct/<name>)
kct skills install --harness opencode --user  # ~/.config/opencode/commands/kct/*.md
kct skills install --list --format json    # packaged skills + install state
kct skills install --check                 # exit 1 on missing/changed/stale files
kct skills install --prune --dry-run       # preview removal of retired skills
```

| Option | Description |
|--------|-------------|
| `--harness` | `claude-code` (default), `codex` or `opencode` |
| `--target DIR` | Skills root to write under (default: the harness's project dir) |
| `--user` | Use the user-level dir (`~/.claude/commands`, `~/.agents/skills`, or opencode's `commands/` under `$OPENCODE_CONFIG_DIR`, else `$XDG_CONFIG_HOME/opencode`, else `~/.config/opencode`) |
| `--list` | List packaged skills and their state at the target; writes nothing |
| `--check` | Compare the installed copy with the packaged one; exit 1 on drift |
| `--dry-run` | Show what would be written |
| `--prune` | Delete `kct` skill files the package no longer ships |
| `--format` | `text` (default) or `json` |

`kct skills locate` prints where the installed skill files are, for an agent
whose skill text names a project path that a user-level install does not have
(issue #11790). It reads one root: the project's own set whenever the project
holds any `kct` skill file (even a filtered one), otherwise the user-level
install that `kct skills install --user` writes. It writes nothing.

```bash
kct skills locate                          # every installed skill file, one per line
kct skills locate tapeout                  # that skill's file
kct skills locate README --harness codex   # the namespace README
kct skills locate --format json            # {"harness", "scope", "root", "searched", "files", "readme"}
```

| Argument / option | Description |
|-------------------|-------------|
| `NAME` | Skill to locate, or `README` for the namespace README; omit to list every installed skill file |
| `--harness` | `claude-code` (default), `codex` or `opencode` |
| `--format` | `text` (default) or `json`; `scope` is `project`, `user` or `null`, and `NAME` adds `name` and `path` |

| Exit | Meaning |
|------|---------|
| 0 | The path(s) were printed |
| 1 | No `kct` skills are installed for the harness, or the chosen root has no `NAME` |
| 2 | `NAME` cannot be a skill name (e.g. it contains a path separator) |

---

### `agent-guide`

Print the agent primer that ships inside the kicad-tools wheel
(`kicad_tools/agent_skills/AGENT_GUIDE.md`, issue #5960). It is a one-to-two
screen Markdown orientation for an agent in any harness: the core workflow
(schematic, ERC, PCB, place, route, zone fill, two DRC engines, LVS/sync,
export), the `--format json` stdout contract, the two-engine sign-off rule,
how to wire up a harness, and common pitfalls.

Implemented in
[`src/kicad_tools/cli/commands/agent_guide.py`](../../src/kicad_tools/cli/commands/agent_guide.py)
and [`src/kicad_tools/agent_skills/guide.py`](../../src/kicad_tools/agent_skills/guide.py).

```bash
kct agent-guide                            # the primer, examples for every harness
kct agent-guide --harness codex            # skill examples in Codex syntax only
kct agent-guide --format json              # {"version", "harness", "sections": [{"title", "body"}]}
```

| Option | Description |
|--------|-------------|
| `--harness` | `claude-code` or `codex`: show only that harness's skill invocation examples, rendered by `kicad_tools.agent_surfaces.render()`. opencode is added when its renderer lands (#5951) |
| `--format` | `text` (default, the Markdown) or `json` |

---

### `ecosystem`

Query the packaged ecosystem registry: which projects produce the files we
consume, which overlap our surface, whose license forbids code reuse, and what
we concluded when we evaluated them. Answers "have we already looked at X?"
without grepping `docs/`.

Implemented in
[`src/kicad_tools/cli/commands/ecosystem.py`](../../src/kicad_tools/cli/commands/ecosystem.py);
the data is the packaged
[`src/kicad_tools/ecosystem/data/projects.toml`](../../src/kicad_tools/ecosystem/data/projects.toml).
Narrative: [`docs/ecosystem.md`](../ecosystem.md).

```bash
# Everything we track, grouped by category
kct ecosystem list

# Narrow by any combination of the four controlled vocabularies
kct ecosystem list --relation upstream
kct ecosystem list --category autorouter --verdict benchmarked
kct ecosystem list --license-compat copyleft-ideas-only

# One project in full, with our verdict and the notes behind it
kct ecosystem show kicadroutingtools

# Our invariants, non-goals and the neighbour map
kct ecosystem where-we-sit

# Every sub-action supports machine output
kct ecosystem list --format json
```

| Filter | Values |
|--------|--------|
| `--category` | `autorouter`, `design-as-code`, `agent-interface`, `fabrication`, `bindings`, `benchmark` |
| `--relation` | `upstream` (produces files we consume), `peer` (overlaps our surface), `downstream` (consumes our output), `reference` (studied only) |
| `--verdict` | `complementary`, `benchmarked`, `ideas-adopted`, `evaluated-not-adopted`, `watch` |
| `--license-compat` | `mit-clean`, `permissive-ideas-only`, `copyleft-ideas-only`, `unlicensed`, `cloud-service` |

`--license-compat` is the load-bearing one: anything other than `mit-clean`
means upstream code must not be copied into this MIT repo, in either
direction. `kct ecosystem show` states that per project as
`code reuse: NOT permitted -- ideas only`.

Exit codes:

| Code | Meaning |
|------|---------|
| 0 | Query succeeded |
| 1 | No sub-action given, unknown project id, a filter value outside its vocabulary, or a registry that failed to load |

With `--format json`, an error is still a single valid JSON document
(`{"error": "..."}`) on stdout, per
[machine-output.md](machine-output.md).

Agents can reach the same data through the `ecosystem_list` and
`ecosystem_show` MCP tools.

---

## Environment Variables

| Variable | Description |
|----------|-------------|
| `KICAD_TOOLS_CONFIG` | Config file path |
| `KICAD_CLI_PATH` | Path to kicad-cli binary |
| `LCSC_API_KEY` | LCSC API key for parts lookup |
| `JLCPCB_ACCESS_KEY` / `JLCPCB_SECRET_KEY` | BYO-key official JLCPCB open-platform API — when both are set, becomes the preferred parts-lookup tier (#4119); see README "Using your own JLCPCB API key" |
| `JLCPCB_APP_ID` | Optional app id for the official JLCPCB API |

## Export / BOM Notes

`kct export` enriches the BOM with LCSC part numbers by default (`--auto-lcsc`,
on by default for JLCPCB exports). If the `parts` extra is missing, the export
**fails loudly** with an install hint instead of silently shipping an empty
LCSC column (#4116); pass `--no-auto-lcsc` to export without enrichment.
`kct mfr apply-rules` writes a sibling `.kicad_pro` (rules + Default netclass)
so `kicad-cli pcb drc` uses the applied constraints instead of factory
defaults (#4109).

See [KiCad lock-marker advisories](kicad-lock-policy.md) for the covered write
paths and `KCT_KICAD_LOCK_POLICY=warn|error|ignore` configuration.

### Catalog terminal fit (`kct cpl-fit`)

Use the delivered JLCPCB-style CPL and BOM, one or both outer copper Gerbers,
and a JSON file describing the catalog parts you want to check. The CPL and
Gerbers must use the same origin. Run the command on the files you plan to
submit. It writes a JSON report to stdout by default. You can select the same
output explicitly with `--format json`.

```bash
kct cpl-fit cpl_jlcpcb.csv --bom bom_jlcpcb.csv --frames frames.json \
  --front board-F_Cu.gtl --back board-B_Cu.gbl > placement-review.json
```

This illustrative frame maps physical terminals to the board pad numbers for
D1. Supply your part's catalog identifier, drawing revision or library record
in `source`. Measure each pad center in millimeters from the **catalog placement
origin**, viewed from above the package with X right and Y up.

```json
{
  "C123456": {
    "source": "Example diode catalog drawing, revision A, top view",
    "terminals": {
      "cathode": {"pad": "2", "xy_mm": [-1.2, 0]},
      "anode": {"pad": "1", "xy_mm": [1.2, 0]}
    },
    "board_pads": {"D1": {"cathode": "1", "anode": "2"}}
  }
}
```

Without an explicit mapping, the catalog pad number and physical terminal
name must both match the Gerber X2 pad number and function. Use `board_pads`
after verifying each terminal against the package drawing when numbering
differs, function names are missing, or names use different conventions.
`"requires_mapping": true` requires that verification for every placement of
the part. C2990386 and C47787 always require it because their numbering has
documented conflicts.

For each placement the report shows its center and exported angle, the frame
source, the predicted and plotted center of each matched terminal, and their
distance in millimeters. On the back the check reflects the catalog offsets
across the local X axis before applying the CPL rotation. It evaluates the
delivered angle and offsets of +90°, −90° and 180° about the delivered center.
A candidate requires at least two distinct identified pads and exactly one
angle whose maximum center discrepancy is within `--tolerance-mm` (default
0.2 mm). This threshold screens geometric fit. Confirm packaging zero and
feeder orientation in the supplier's placement preview.

Exit code 0 means a report was produced. It retains placements with missing
frames, missing artwork, ambiguous mappings, multiple fitting angles, or no
fit within tolerance. Exit code 2 indicates an input error.

### CPL rotation comparison (`kct cpl-compare`)

A CPL angle is `(KiCad angle + correction) % 360`, so between two revisions the
exported angle can move either because the part was rotated on the board or
because the correction that resolved for it changed -- a renamed footprint no
longer matching the shipped `SOT-23*` glob, a `cpl_rotations.yaml` override
added, a catalog calibration removed. `kct export` alone lists such placements
only as *unreviewed*; it cannot show that the angle moved against the package
that was ordered (Issue #11163).

```bash
kct cpl-compare board.kicad_pcb --previous output/manufacturing/
kct cpl-compare board.kicad_pcb --previous old/cpl_jlcpcb.csv --previous-pcb old.kicad_pcb
kct cpl-compare board.kicad_pcb --previous old/ --format json
```

The proposed side is re-derived from the board with its `cpl_rotations.yaml`
and the shipped tables, exactly as `kct export` writes it. The previous side is
read from the package and never modified; each file found beside its
`cpl_<mfr>.csv` adds a conclusion the comparison can draw:

| Previous input | What it establishes |
|----------------|---------------------|
| `cpl_<mfr>.csv` | angles, footprint names, sides, positions of the previous export |
| `bom_<mfr>.csv` | the catalog part per designator, so a part replacement is kept apart from the same device |
| `readiness.json` (`cpl_rotations` block) | the previous correction source and degrees |
| `--previous-pcb` | the previous numbered-pad frame, so an angle change is attributed to the part's orientation or to the correction |

Per retained designator with the same catalog part the report names both
angles, both footprints and both corrections, and one status: `unchanged`,
`orientation_changed` (the numbered pads turned on the board and the export
followed), `angle_drift` (the exported angle moved without the pads turning --
compare the corrections), `pin_frame_changed` (the pads moved relative to each
other), `angle_changed` (moved, but no previous PCB to attribute it) or
`side_changed`. Pad centres, not land sizes, define the frame, so narrower
lands that keep their centres stay comparable; a footprint whose pads are
redrawn rotated inside its library is reported as such, and a rigid rotation
or translation of the whole placement set is removed before any angle is
judged. Angles compare across `0` and `360`.

Options: `--mfr` (default `jlcpcb`), `--bom` (the proposed package's BOM, so
the proposed LCSC numbers come from the same source as the export),
`--rotation-overrides PATH` / `--no-rotation-overrides` for the proposed
sidecar, `--include-tht`. Exit status is `0` when nothing needs review, `1`
when an exported angle moved without an established orientation change, `2`
on an input error. An unavailable prior value stays unknown and is listed
under *Limitations*.

A change in pad pitch can prevent the comparison from establishing a rigid
rotation. If the exported angle moved, that placement requires review. When a
part crosses board faces, the report identifies the flip and flags a moved
angle if the recorded correction also changed in degrees. The JSON includes
`needs_review` on each reported placement.

This detects cross-revision drift in the exported numbers; the physical
assembly orientation of a part is still only established by the assembler's
own placement preview for that part (#10198, #9322).


### Reference placement safety

To reuse reviewed reference positions after regenerating a board, record the
visible labels and preview them against the new artwork.

```bash
kct place-silk-refs reviewed.kicad_pcb --record-positions refs.json
kct place-silk-refs rebuilt.kicad_pcb --restore-positions refs.json --dry-run
kct place-silk-refs rebuilt.kicad_pcb --restore-positions refs.json -o checked.kicad_pcb
```

The record stores the reference, footprint library ID, silk layer, footprint-local
offset and KiCad text angle. Restore checks matching labels at their reviewed
positions together, so labels can exchange places. A blocked label stays at its
current position and the report names the obstacle. Missing references and changed
footprints also return exit code 1. New references and possible renames appear
in the report. The planner can suggest positions for unresolved labels, and only
the validated reviewed placements are saved. Use `--format json` for a recipe
and `--verify-drc` for a native check of the written PCB.

`kct place-silk-refs board.kicad_pcb --dry-run --render review.svg` previews
reference moves without writing the board. Text envelopes must fit inside closed
polygonal board material, outside cutouts and component courtyards, with the
requested clearances. Line, rectangle, and polygon Edge.Cuts are supported;
missing, malformed, curved, or footprint-local outlines produce explicit
unplaceable results and leave those references unchanged. The SVG uses approximate
text envelopes; review it and use native DRC before relying on the placement.

Footprint references must be unique, including hidden references. Duplicate
references are rejected before planning; assign unique references first.

Coordinate frames: reported positions (`old/new_position_mm` in JSON, the
moved positions in the text report) are board-relative, while a `reason`
obstacle label quotes sheet-absolute coordinates — the frame the KiCad
editor shows — when it carries any, e.g. `pad aperture drill via at
(130.000, 80.000)` (#9364). The text report labels each frame
(`[board-relative]` / `[sheet coords]`), and the JSON output carries `frame`
plus `origin_mm`, so `origin_mm + position_mm` recovers the sheet point a
reason quotes.

Search spacing must be finite and positive, distances finite and nonnegative,
and the search is limited to 4096 rings. An explicit `--output` is written even
when no reference needs to move. `--verify-drc` prints the native result (also
included in JSON) and returns nonzero for remaining silk findings, unavailable
KiCad, or failed verification. It runs after applying the move plan.
