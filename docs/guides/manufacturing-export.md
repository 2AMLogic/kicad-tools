# Tutorial: Exporting for Manufacturing (JLCPCB Workflow)

This tutorial walks through exporting your KiCad design for PCB fabrication and assembly at JLCPCB, one of the most popular low-cost PCB manufacturers.

## Overview

To order assembled PCBs from JLCPCB, you need:

1. **Gerber files** - PCB fabrication data (copper layers, soldermask, silkscreen)
2. **Drill files** - Hole locations and sizes
3. **BOM (Bill of Materials)** - List of components with LCSC part numbers
4. **CPL (Component Placement List)** - Pick-and-place coordinates

kicad-tools can generate all of these in JLCPCB's required format.

The manufacturing package's `kicad_project.zip` includes the selected PCB,
adjacent schematic/project files, and the project-local `sym-lib-table` with
its referenced KiCad symbol libraries. Relative paths and `${KIPRJMOD}/`
paths retain their subdirectories after extraction. Repeated references
to the same file produce one archive member.

Project ZIP creation reports an export error for a malformed table, missing
library, or nonportable table entry (absolute paths, parent traversal,
host environment variables, non-KiCad libraries, or symlinks outside the
project). Move those dependencies under the project and use project-relative
URIs before exporting. Libraries supplied by KiCad's global installation
are not copied as libraries, and neither are footprint libraries. The 3D
bodies the board references are copied one file at a time instead: see
[3D models beside the packaged board](#3d-models-beside-the-packaged-board).

For a board under `kicad/`, select the assembly directory as the root when
the export needs project-relative inputs elsewhere in that assembly.

```sh
kct export kicad/board.kicad_pcb --project-root . -o manufacturing/
```

The named directory must contain the selected board. Omitting the option uses
the board directory. An explicitly supplied `--spec` selects BOM information
independently of that choice.

## Finished pitch of snap-in mounting holes

For relays and connectors whose drawing specifies the same finished diameter on several terminals, list every applicable pad in `bom_entries[].mounting_holes.pads` and omit `pitch`. For example, a TE SR2M uses `[A1, A2, "13", "14", "21", "22"]` with `hole_diameter: {min_mm: 1.30, max_mm: 1.40}`. Cite the drawing in `source`. Preflight reports one diameter result per terminal. A pitch declaration requires exactly two pad numbers. [TE PCB layout, page 2](https://docs.rs-online.com/b4c1/0900766b80eaef72.pdf#page=2)

For a part with a `bom_entries[].mounting_holes.pitch` drawing limit, preflight reports the nominal distance and the range the fabrication process can deliver. Specify the relative tolerance between two holes drilled in the same pass. Use the value published or quoted for the order's fabricator. An individual hole's position tolerance does not establish that value.

```yaml
requirements:
  manufacturing:
    target_fab: jlcpcb
    hole_to_hole_pitch_tolerance_mm: 0.05
    hole_to_hole_pitch_tolerance_source: "<fabricator document, version, page and table row for PTH-to-PTH distance in one pass>"
```

`target_fab` must be one of the registered `--mfr` profiles (for example `jlcpcb`, `pcbway`, `oshpark`), and the finished pitch is assessed only when the export runs at that same fab. An unregistered name is dropped with a `ignoring project.kct target_fab` warning, the export falls back to the default profile, and the pitch stays unassessed. A fabricator without a manufacturer profile therefore needs one added before its published tolerance can be used here. The tolerance and its source must be the figure published or quoted by the fab you name; the 0.05 mm above is illustrative.

This example covers the mounting pattern. For a 10.08 mm pitch with a 10.10 mm drawing maximum, preflight reports a finished upper limit of 10.13 mm and a 0.03 mm overrun. The export manifest records both ends and the source under `assembly_mounting_hole_fit.data.pitch[].fabricated`. An absent or inapplicable tolerance leaves the finished pitch unassessed and keeps the nominal result visible. Verify finished pitch on the physical boards according to the order's inspection requirements.

For radial parts whose drawing specifies the pitch of the component leads, add a
`lead_pitch` to the BOM assignment. Both named pads need verified round lead
diameters through `lead` or `pad_leads`.

```yaml
bom_entries:
  - ref: C1-C40
    part: ADCR-S03R0SA256MB
    lead: {shape: round, diameter_mm: 0.85, source: "Abracon ADCR-S03R0S rev E, p. 2"}
    lead_pitch:
      pads: ["1", "2"]
      pitch: {min_mm: 7.0, max_mm: 8.0}
      source: "Abracon ADCR-S03R0S rev E, p. 2"
```

Each round hole allows a straight lead to move by half its diametral clearance.
The sum of those two distances must cover the worst difference between component
and hole pitch. Each lead must also fit its own hole. The `assembly_lead_pitch`
result records nominal fit and the applicable order limits. Supply a sourced
hole-to-hole pitch tolerance for the selected fabrication process to assess the
finished pair. An individual hole's position tolerance needs a separate
engineering interpretation. Check insertion and solder fill on the physical assembly.

For a radial part with a declared straight-lead pitch, an order can instead
supply a sourced positional bound for each hole under
`requirements.manufacturing.hole_position_tolerance`:

```yaml
hole_position_tolerance:
  geometry: per_axis
  maximum_mm: 0.075
  source: "Selected fabricator's drilling-position specification, page and revision"
```

Use `per_axis` for an independent ± bound on each board axis, or `radial` for
maximum displacement in any direction. When only that bound and the minimum
finished diameter are available, the manifest reports the calculated interval and
straight-lead fit in `position_model`. A passing model leaves the order's
verified pair-pitch status unassessed. The export flags a modeled corner that
cannot fit. A sourced relative-pitch tolerance takes precedence.

## SMD Land Pattern Drawing Limits and Etch Allowance

A two-terminal `bom_entries[].land_pattern` compares the placed copper with the drawing's nominal land depth, width, pitch and outer span within `+/-0.001 mm`. When the drawing instead gives a permitted interval, declare it in `drawing_limits` and cite the drawing in `source`. Each declared nominal must sit inside its own limit. Preflight then checks both placed lands, the inner gap between them and the outer copper span against the limits, and keeps the nominal comparison for every dimension without one.

```yaml
bom_entries:
  - ref: R23
    part: 201007F6802T4E
    land_pattern:
      pad_shape: rect
      pad_depth_mm: 1.30
      pad_width_mm: 2.60
      pitch_mm: 4.90
      source: "UNI-ROYAL 2010 land pattern, section 8"
      drawing_limits:
        pad_depth: {min_mm: 1.20, max_mm: 1.40}
        pad_width: {min_mm: 2.50, max_mm: 2.70}
        inner_gap: {min_mm: 3.50, max_mm: 3.70}
        outer_span: {min_mm: 6.10, max_mm: 6.30}
      fab_edge_allowance_mm: 0.0254
      fab_edge_allowance_source: "<the quotation, fabricator capability or engineer's assumption>"
```

The `assembly_smd_land_pattern` result then reports three distinct things per component: the nominal drawing fit (the manufacturer's recommended CAD geometry), the artwork against the drawing limits, and, when `fab_edge_allowance_mm` is set, the finished copper. A limit is compared exactly and inclusively, and each failure names the limiting feature, which bound applies, that drawing limit and the signed margin. For the 1.30 x 2.55 mm lands of the R23 control on 4.90 mm centres the artwork clears the 2.50 mm lower bound by 0.0500 mm while the nominal fit still reports the 0.05 mm width deviation.

`fab_edge_allowance_mm` is the most each copper edge may move, inward or outward, during fabrication. It is the engineer's board-order assumption until the supplier accepts it, so the finished-copper result is labelled conditional and never replaces the artwork result. With 0.0254 mm per edge the R23 width finishes between 2.4992 and 2.6008 mm and misses the 2.50 mm limit by 0.0008 mm; corrected 2.60 mm artwork finishes between 2.5492 and 2.6508 mm with 0.0492 mm to spare. Verify finished copper on the physical boards according to the order's inspection requirements. [UNI-ROYAL 2010 land pattern, section 8](https://datasheet.lcsc.com/datasheet/pdf/0a975aaa49b7c97f38a963127be4a823.pdf#page=5)

### The derived per-edge budget

Before any tolerance is quoted, the artwork's own margins already say how far each copper edge can move. Every finding that declares limits carries an `edge_budget` record, computed from the artwork result alone: the smallest margin over every limited feature, halved, because a symmetric per-edge allowance moves a measured dimension by twice itself. The record names every feature tied at that minimum with its bound and limit, and is labelled `derived_design_budget`.

Take two 0.625 x 0.800 mm lands on 1.500 mm centres against a 0.85-0.95 mm inner gap, 0.60-0.70 mm land depths, 0.75-0.85 mm widths and a 2.05-2.15 mm outer span. The plotted gap is 0.875 mm and the span 2.125 mm, so each depth minimum, the gap minimum and the span maximum all leave 0.025 mm: the budget is 0.0125 mm per edge, limited jointly by all four, and the width never limits. Declaring `fab_edge_allowance_mm: 0.0125` passes the conditional finished-copper check exactly; `0.025` fails it. The `details` line states the same thing: `edge budget: <= 0.012500 mm per edge (derived design budget, not a fabricator capability) limited by pad 1 depth_mm >= 0.6000 mm, pad 2 depth_mm >= 0.6000 mm, inner_gap_mm >= 0.8500 mm, outer_span_mm <= 2.1500 mm`.

The published figure is an upper limit you can copy straight into `fab_edge_allowance_mm`: it is computed from the exact margins and rounded **down** to six decimals, in the JSON records and in the text alike, so the value you read always passes the inclusive finished-copper check. The exception is a displayed `0.000000`: `fab_edge_allowance_mm` stays positive-only, so a zero cannot be copied back (it is rejected with `Input should be greater than 0` and the finished check is omitted). A zero means the artwork has no room for any per-edge movement (a feature sits exactly on its limit), or that the exact budget is positive but below 0.000001 mm and rounds down to zero at six decimals. Either way, no positive allowance can be quoted until the artwork moves. A 0.800 mm land against a 0.825155 mm width maximum has an exact budget of 0.0125775 mm and is reported as 0.012577 mm, never 0.012578 mm.

`kct export --format text` prints a check's `details` only when it is not `OK`, so a board that passes prints the budget on its own lines under the check: the board budget first, then one line per site that declares limits.

```text
  [OK]   assembly_smd_land_pattern: SMD land pattern verified: all 1 two-terminal SMD component(s) match declared drawings
         board edge budget: <= 0.012577 mm per edge (derived design budget, not a fabricator capability) limited by R1
         R1 [<mpn>]: edge budget: <= 0.012577 mm per edge (derived design budget, not a fabricator capability) limited by pad 1 width_mm <= 0.8252 mm, pad 2 width_mm <= 0.8252 mm
```

When the check is not `OK` the board line follows the `details`, which already carry each site's budget; an unassessed site says `edge budget unassessed` there too. A board with no declared limits prints nothing extra.

Three concepts stay apart:

- **Derived budget** (`edge_budget`): what the plotted artwork tolerates, from the declared limits. An engineer's figure; it exists whether or not an allowance is declared and never changes when one is.
- **Proposed order tolerance** (`fab_edge_allowance_mm` and the conditional `finished` result): the allowance you intend to put on the order, checked against the limits until the supplier accepts it.
- **Supplier-accepted process**: what the fabricator commits to. Nothing in this check models or establishes it, and the budget text says so on every line.

A site whose nominal artwork already lies outside a window has no budget: `edge_budget.status` is `fail`, `max_edge_allowance_mm` is `null` and `failed` names the features. A site whose limits cannot be fully measured, because a declared land is missing or unmeasurable or an `adjacent_gap` has no facing pair, is `unassessed` with the reason; a budget is never reported from the features that were measured. Numbered declarations report the `origin` (`drawing` or `project`) of every limiting or failed feature. At board level `data.edge_budget` gives the smallest budget over every passing site with `limiting_references`, and is `null` whenever any site fails or is unassessed, with `failed_references` and `unassessed_references` saying which. A declaration without limits emits no `edge_budget` at all.

### Numbered lands and finished copper

A numbered `pads` declaration can set a minimum, a maximum, or both for each dimension. `land_width` and `land_length` measure the shorter and longer extents of each land’s bounding box. `adjacent_gap` measures the distance between facing edges with an unobstructed stretch longer than 0.001 mm. A land can screen off all or part of an edge. The same rule applies to the nominal declaration and the placed copper.

Use `drawing_limits` for the manufacturer’s dimensions and `project_limits` with `project_limits_source` for the design’s own requirements. In this MCP6001T-I/OT example the 0.53 mm lands at pins 1, 2 and 3 have a 0.95 mm pitch and two 0.42 mm gaps. Pin 2 occupies the space between pins 1 and 3. The drawing supplies the maximum land width and length and the minimum GX gap. The project supplies its own minimum finished width and gap. [Microchip drawing C04-2091-OT Rev F, page 26](https://ww1.microchip.com/downloads/en/DeviceDoc/MCP6001-1R-1U-2-4-1-MHz-Low-Power-Op-Amp-DS20001733L.pdf#page=26)

```yaml
bom_entries:
  - ref: U3
    part: MCP6001T-I/OT
    land_pattern:
      source: "Microchip drawing C04-2091-OT Rev F, page 26"
      pads:
        1: {shape: rect, x_mm: -1.40, y_mm: -0.95, width_mm: 1.10, height_mm: 0.53}
        2: {shape: rect, x_mm: -1.40, y_mm: 0.00, width_mm: 1.10, height_mm: 0.53}
        3: {shape: rect, x_mm: -1.40, y_mm: 0.95, width_mm: 1.10, height_mm: 0.53}
        4: {shape: rect, x_mm: 1.40, y_mm: 0.95, width_mm: 1.10, height_mm: 0.53}
        5: {shape: rect, x_mm: 1.40, y_mm: -0.95, width_mm: 1.10, height_mm: 0.53}
      drawing_limits:
        land_width: {max_mm: 0.60}
        land_length: {max_mm: 1.10}
        adjacent_gap: {min_mm: 0.35}
      project_limits:
        land_width: {min_mm: 0.51}
        adjacent_gap: {min_mm: 0.40}
      project_limits_source: "Design review: 0.51 mm finished width and 0.40 mm gap"
      fab_edge_allowance_mm: 0.02
      fab_edge_allowance_source: "<the quotation, fabricator capability or engineer's assumption>"
```

The `assembly_smd_land_pattern` finding reports the pin-by-pin `copper` comparison and the `artwork` results. Adding `fab_edge_allowance_mm` produces a conditional `finished` range for each measurement. Each row names its source, limiting bound and signed margin. The nominal artwork above meets all five bounds. With 0.01 mm per edge the projected width and gap reach the project minima of 0.51 mm and 0.40 mm. At 0.02 mm per edge they fall to 0.49 mm and 0.38 mm. The nominal 1.10 mm length is already at the drawing maximum, so expansion by either allowance also exceeds that separate limit. The allowance remains an assumption until the fabricator confirms it.


### Stepped copper lands and separate stencil windows

In a numbered land pattern, use `outline.rectangles` for a stepped copper
land and a `paste` list for its separate stencil openings. Give the copper
outline and each window a drawing reference. Coordinates are centres in
millimetres in the unflipped footprint frame, with positive Y pointing down.
This example describes a two-step land on pad 2 of an illustrative footprint.

```yaml
bom_entries:
  - ref: Q1
    part: DEMO-3
    land_pattern:
      source: "Example assembly drawing, detail B"
      pads:
        "2":
          outline:
            source: "Example assembly drawing, detail B, copper"
            rectangles:
              - {x_mm: 0, y_mm: 0, width_mm: 1.0, height_mm: 1.2}
              - {x_mm: 0, y_mm: 1, width_mm: 1.8, height_mm: 1.0}
          paste:
            - {x_mm: 0, y_mm: 0, width_mm: 0.8, height_mm: 0.9, source: "Detail B, stencil"}
            - {x_mm: 0, y_mm: 1, width_mm: 1.5, height_mm: 0.7, source: "Detail B, stencil"}
```

Preflight compares the union of the placed copper with the declared outline,
including interior holes. It compares the occupied stencil regions on the
placed side with the windows in any order. A window list accepts rectangles
by default, circles, ovals and rounded rectangles. A rounded rectangle also
requires `corner_radius_mm`. The manufacturing manifest records the expected
and measured window counts, their bounds and the missing and excess area.
Windows that share an edge are one opening and count as one on both sides. A
single opening covering several separated declared windows fails. When
preflight cannot measure a primitive or attribute a window to one pad, the
record names the reason its geometry is unassessed.

## The Editable Project: One Basename, One Working Revision

KiCad opens a project through one basename: `board.kicad_pro` pairs with
`board.kicad_sch` and `board.kicad_pcb` in the same directory. Keep that
layout for the working revision, and let an adjacent `VERSION.md` say which
revision it holds:

```
board/
├── board.kicad_pro     # net classes, design rules and library tables
├── board.kicad_sch     # root sheet; its sub-sheets stay beside it
├── board.kicad_pcb     # the working revision's board
├── board.kicad_dru     # custom rules, when the board has them
├── VERSION.md          # the working revision and where the retired ones are
└── history/            # retired snapshots, suffixed with the revision they froze
    └── board_v07.{kicad_pro,kicad_sch,kicad_pcb,kicad_dru}
```

The working revision always keeps the same file names. When a revision is
finished, copy the trio into `history/` with the `_vNN` suffix of the revision
it freezes, then continue editing the same `board.*` files as the next
revision:

| Step | Files in `board/` | `VERSION.md` |
| --- | --- | --- |
| Working on v07 | `board.kicad_pro`, `board.kicad_sch`, `board.kicad_pcb` | `Working revision: v07` |
| v07 retired | add `history/board_v07.kicad_pro`, `history/board_v07.kicad_sch`, `history/board_v07.kicad_pcb` | v07 is frozen under `history/` |
| Working on v08 | the same `board.kicad_pro`, `board.kicad_sch`, `board.kicad_pcb` | `Working revision: v08` |

```markdown
# board revisions

Working revision: v08

| Revision | Status | Where |
| --- | --- | --- |
| v07 | retired | `history/board_v07.kicad_pcb` |
| v08 | working | `board.kicad_pcb` |
```

### What the package delivers

`kct export` and `kct readiness --generate` put one openable project in
`kicad_project.zip`: the board, its `.kicad_dru`, the project file and the
root sheet share the root sheet's basename, and the `VERSION.md` kept beside
the board travels with them.

The checked files do not have to be laid out that way yet. A revisioned board
(`board_v07.kicad_pcb` with `board_v07.kicad_pro`) or `kct route`'s
`board_routed.kicad_pcb`, checked against `board.kicad_sch`, is packaged as
one `board` project:

| In `kicad_project.zip` | Checked source |
| --- | --- |
| `board.kicad_pcb` | `board_v07.kicad_pcb` |
| `board.kicad_dru` | `board_v07.kicad_dru` |
| `board.kicad_pro` | `board_v07.kicad_pro` |
| `board.kicad_sch` | `board.kicad_sch` |
| `VERSION.md` | written while packaging |

The renaming happens in the archive only. The checked files are not modified,
the packaged `board.kicad_pro` names itself correctly in `meta.filename`, and
`VERSION.md` records the working revision and the table above, so the revision
stays recoverable after extraction. With `--project-root` the archive keeps
the project tree, so `${KIPRJMOD}/../` references still resolve, and the same
renaming applies inside it.

`kct readiness --verify` binds every member to its checked source: a changed
source or an edited member fails verification. A bundle written before this
layout, which keeps the checked file names, still verifies; regenerate it to
receive the paired project. When the archive already holds another file under
the project's name — the unrouted original's `board.kicad_pro` beside a
`board_routed.kicad_pro`, for instance — readiness refuses before advertising
the archive and names both files: keep only the selected board's project
beside it, or rename one of them.

If the checked root sheet lives in a different directory, the archive puts it
beside the delivered board and moves its child sheets with it. Their relative
paths stay intact. The project's library tables and libraries keep their paths
relative to the delivered project. For a schematic tree outside the PCB
directory, pass its root with `kct readiness --sch` and select their common
directory with `--project-root`. If a child cannot travel with the root sheet,
put the root beside the checked board and update its sheet references before
exporting.

### 3D models beside the packaged board

The packaged board opens with its 3D bodies on a KiCad that has no 3D model
library. Both packagers copy every body the board's `(model …)` refs resolve
to on the exporting host into a `3dmodels/` folder beside the `.kicad_pcb`,
and rewrite the packaged refs to `${KIPRJMOD}/3dmodels/…`. The checked board
keeps its own refs. A KiCad library body keeps its library-relative name
(`3dmodels/Resistor_SMD.3dshapes/R_0805_2012Metric.step`), so bodies from
different libraries never share a file, and two footprints that use one body
ship one copy; a body that a project ref and a KiCad library ref both supply
keeps the attribution.

| Where the body comes from | What the package does |
| --- | --- |
| A KiCad library (`${KICADn_3DMODEL_DIR}/…`) | Bundled (a host with no `KICADn_3DMODEL_DIR` set resolves against the synced subset). `3dmodels/ATTRIBUTION.md` travels with it: the CC-BY-SA 4.0 licence, the KiCad Libraries exception and a sha256 per file. |
| The exporting project (`${KIPRJMOD}/…` or a relative path) | Bundled, with the `LICENSE` or `ATTRIBUTION` notice kept beside the body in the project. A ref that leaves the project through a symlink is not followed. |
| An absolute path or another variable | Bundled, and listed as `other` in the manifest, since who may ship it is yours to know. |
| An EasyEDA/LCSC body (`${KCT_LCSC_3D_DIR}/C….step`, a `C<digits>` file name, an `lcsc`/`easyeda` folder, a sibling `.meta.json` recording `source=lcsc`, or bytes equal to the LCSC cache) | Never bundled and never shipped by any route: the exclusion applies to the finished ZIP, so a body that a project library folder or a `${KIPRJMOD}` dependency would carry is dropped too. Reported as excluded. |
| A file that is not a STEP or VRML body, or a `${KICADn_3DMODEL_DIR}` ref that leaves the library | Not copied; reported as excluded. |
| A file that exists nowhere | Left as written and reported as dangling. |

`manifest.json` lists all of it under `models`: each bundled file with the
refs that use it, its source and its sha256; every dangling and excluded ref;
and how much the bodies add to the package (`size_bytes` as written,
`growth_bytes` as compressed in the ZIP). The README summarises the same
counts.

Bodies are taken from whatever the exporting host resolves, so a host without
a model library bundles none and says so: run `kct models sync` first to
resolve against the pinned subset. `kct readiness --verify` and `kct check`
do not need a model library: they compare the packaged board with the checked
one with the bundled refs put back from the export's own record
(`models.bindings` in `manifest.json`: the original ref of each rewritten
node), so a checked board whose model ref was edited after packaging fails.
They also fail a package whose board references a `3dmodels/` file the archive
does not carry.

## Prerequisites

```bash
pip install kicad-tools
```

You'll also need KiCad 8+ installed for Gerber generation via `kicad-cli`.

## Separate editable KiCad files from generated output

Keep the PCB, schematic, project, rules and local libraries under version control.
For example, place them in `kicad/`, alongside a project-root `.kicad-tools.toml`
that declares a sibling output directory. Both the output path and receipt
input names are relative to the directory containing the TOML file. You can
pass an enclosing checkout to `--project-root` and move the declared project
on its own. A narrower `--project-root` must contain the board, its dependencies
and the output directory.

```toml
[readiness]
output_root = "output"
```

From the project root, generate the package and its readiness receipt. Rendering
the selected board puts the views and their provenance in `output/renders/`.
The verification command writes a second receipt in `output/readiness-verification/`.

```bash
kct readiness kicad/controller.kicad_pcb --sch kicad/controller.kicad_sch --mfr jlcpcb --generate
kct render kicad/controller.kicad_pcb
kct readiness kicad/controller.kicad_pcb --sch kicad/controller.kicad_sch --mfr jlcpcb --verify
```

After reviewing the package, use your reviewer name to sign it. The generated
receipt at `output/readiness.json` and the verification receipt shown here
both bind the release to the selected PCB and bundle. Keep the receipt used
at sign-off with the package. Submission checks the PCB and schematic paths
and hashes against that receipt, including a schematic in a sibling source
directory. A dry run prepares a local order preview and checks stock. Give it
a new directory outside the source and manufacturing directories.

```bash
kct tapeout-sign-off output/manufacturing --board kicad/controller.kicad_pcb \
  --readiness output/readiness-verification/readiness.json --reviewer "Your name"
kct submit-jlcpcb output/manufacturing --board kicad/controller.kicad_pcb \
  --schematic kicad/controller.kicad_sch --quantity 5 --dry-run -o ../controller-submission-preview
```

These root-anchored `.gitignore` entries cover disposable output and local
editor state.

```gitignore
/output/
/kicad/*.kicad_prl
/kicad/~*.lck
```

Keep historical source revisions in `history/`. Copy the exact released
package, signed manifest, readiness receipt and human fabrication review
records you intend to retain into a versioned directory such as
`releases/rev-d/`. These paths stay trackable alongside the editable design.

## Several Installation States, One Receipt

A board installed more than once, for example once with its negative terminal
referenced and once with its positive terminal referenced, is reviewed under one
voltage map per state. A readiness receipt covering a single map can sign off a
board that fails under the other one. Declare every required state in the
project TOML. The map paths are relative to that file. In this example
the editable PCB is in `kicad/` and the receipt is written under `output/`.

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

Pass the shared settings on the command line, once. `hv_isolation` passes only
when every state passes, and each state's own result, map and SHA-256 are
recorded in `output/readiness/hv-isolation.json`.

```bash
kct readiness kicad/controller.kicad_pcb --sch kicad/controller.kicad_sch --mfr jlcpcb \
  --generate --hv-standard iec60664 --hv-pollution-degree 2
kct readiness kicad/controller.kicad_pcb --sch kicad/controller.kicad_sch --mfr jlcpcb \
  --verify --hv-standard iec60664 --hv-pollution-degree 2
```

To keep a board-local receipt with the same sibling `hv/` directory, omit
`output_root` and pass `--project-root .` to both commands. The receipt
records the sibling maps in `external_inputs`, relative to that root.

`--verify` re-checks every state's map hash against the generated receipt and
fails when any map, or the declaration itself, changed since sign-off.
Declared states replace `--voltage-map`. Details in the
[`readiness` reference](../reference/cli.md#readiness).

## Are We Ship-Ready? (`kct fleet status`)

Before generating manufacturing artefacts, ask the repo whether every board
is actually ready to ship. `kct fleet status` walks every per-board
subdirectory under `boards/`, inspects the routed PCB, DRC report, and
manufacturing outputs, and surfaces a one-line verdict per board.

```bash
# Plain summary (default: --boards-dir boards, table output)
kct fleet status

# CI-friendly JSON for downstream tooling
kct fleet status --format json > fleet.json

# Only show what is actually ready to ship right now
kct fleet status --ship-only
```

A board is "ship-ready" when **all** gates are green:

1. Routed PCB exists at the expected glob (`*_routed.kicad_pcb` by default).
2. Net status (the same check `kct net-status` runs) is clean — no
   incomplete or unrouted nets.
3. DRC report exists and has zero errors.
4. Manufacturing artefacts (gerbers, BOM, CPL) are present and not stale
   relative to the routed PCB.
5. No open known defect is recorded in `output/readiness.json` (Issue #7261).
   An open defect adds a `known defect #N` blocker. Boards that are ready but
   carry disclosed exceptions or advisories show `YES*` / `known: #N` instead
   of a plain `YES`. A receipt its producer published as `blocked` is itself a
   blocker, `readiness blocked: <first recorded blocker>` (Issue #10662).

If any gate fails, the table view lists the first blocker; `--format json`
emits the full per-board breakdown. Treat `kct fleet status --ship-only`
returning a non-empty list as "go" for the export pipeline below.

See also: [CLI Reference → fleet status](../reference/cli.md#fleet-status).

---

## Plated-slot lead fit

For a rectangular through-hole lead, declare the angle between its width and the plated slot's long axis. Zero degrees means the two axes are parallel. A per-pad declaration allows the other leads on the part to keep their existing round-hole checks. Specify the lower finished-slot size deviation on the manufacturing order. It applies to both overall slot dimensions.

```yaml
requirements:
  manufacturing:
    target_fab: jlcpcb
    finished_slot_tolerance:
      lower_mm: -0.13
      source: "JLCPCB capabilities, plated slot size tolerance"
bom_entries:
  - ref: Q1A
    part: STW70N60DM2
    pad_leads:
      "1":
        shape: rectangular
        width_mm: 1.40
        thickness_mm: 0.80
        slot_angle_deg: 0
        source: "Package drawing, Table 8 and assembly orientation"
```

For a 2.50 × 1.65 mm slot, this example gives a minimum finished size of 2.37 × 1.52 mm and 0.275 mm from the centred lead to the nearest wall. Preflight measures the corners of a rectangular lead against the rounded ends of the slot. Round leads and prepared wires use their maximum outside diameter. An unspecified slot tolerance leaves the minimum-finish result unassessed. The calculation assumes the declared orientation and a centred lead. [JLCPCB slot tolerances](https://jlcpcb.com/capabilities/pcb-capabilities/)

### Formed through-hole lead reach and bore entry

Transverse shank clearance alone cannot detect a formed lead that ends inside the PCB or whose curved bend intersects the bore entrance. To screen axial reach and swept-bore clearance alongside transverse hole fit in `assembly_lead_fit`, declare the lead's minimum free length below the body (`min_free_length_mm`), the body standoff above front copper (`standoff_mm`), and a `form` profile (`kind: straight` or `kind: two_bend_offset`), plus the fabricator's upper finished board-thickness tolerance (`finished_thickness_tolerance`) when checking maximum finished thickness:

```yaml
requirements:
  manufacturing:
    target_fab: jlcpcb
    order_thickness_mm: 1.60
    finished_slot_tolerance:
      lower_mm: -0.13
      source: "JLCPCB capabilities, plated slot size tolerance"
    finished_thickness_tolerance:
      upper_mm: 0.16
      source: "JLCPCB capabilities, board thickness tolerance (+10%)"
bom_entries:
  - ref: Q1A
    part: STW70N60DM2
    pad_leads:
      "1":
        shape: rectangular
        width_mm: 1.40
        thickness_mm: 0.80
        slot_angle_deg: 0
        min_free_length_mm: 14.20
        standoff_mm: 7.30
        form:
          kind: two_bend_offset
          bend_angle_deg: 90
          bend_radius_mm: 1.30
          transverse_offset_mm: 6.51
          upper_straight_mm: 0.0
          bend_plane: thickness
          source: "Controller forming drawing, Rev E"
        source: "STW70N60DM2 datasheet Table 8 and Figure 19"
```

- **Reach (`reach`)**: computes extra developed length consumed by the bends, vertical reach below front copper, and solder-side projection against nominal board thickness (`order_thickness_mm`, or unambiguous PCB `setup.stackup`/`general_thickness` — never a default) and against `board_thickness_mm + finished_thickness_tolerance.upper_mm`. No arbitrary positive fillet floor is assumed: projection `< 0` (before display rounding) fails reach, while `>= 0` passes and reports the numeric projection.
- **Swept bore entry (`bore_sweep`)**: evaluates the metal swept through the finished bore (`z` from front copper to the shallower of the lead tip and board thickness) against both nominal and minimum finished holes/slots. For rectangular leads, `form.bend_plane` (`thickness` or `width`) fixes the bend orientation relative to `slot_angle_deg`; for formed round leads in a plated slot, declare `form.bend_slot_angle_deg`.
- **Missing or partial evidence**: cross-section-only declarations keep existing straight-lead `OK`/`FAIL` behavior while reporting `reach` and `bore_sweep` as `unassessed` (`evidence_declared: false`). Declaring partial axial/form evidence, omitting or conflicting board thickness, or omitting/mismatching `finished_thickness_tolerance` flags the missing piece as `unassessed` and elevates `assembly_lead_fit` to `WARN` when no failure is present.

## Routing Completeness Preflight

The default `kct build` sequence runs a routing-completeness preflight
between `stitch` and `verify` that blocks the build if any nets are
incomplete or unrouted. This closes the gap where `kct build` would emit
gerbers, BOM, and CPL even when nets were unconnected.

On failure the build prints, for example:

```text
preflight-routing: 3/214 nets incomplete
  /SDA: incomplete (2 segments missing)
  /SCL: incomplete (1 segment missing)
  /HALL_B: unrouted
```

…and halts before any manufacturing artefact is written.

Two escape hatches are recognised:

- `--allow-incomplete` — the advertised, CI-greppable opt-out. Use this for
  intentional WIP builds (e.g. preview gerbers for a board still in
  routing). Failure becomes a warning, the build continues.
- `--force` — global build override; parity with `--step sync --force`.
  Also converts the failure into a warning.

```bash
# Default end-to-end build (preflight runs automatically between stitch
# and verify; refuses to ship gerbers for a board with unrouted nets).
# `spec` is positional, not a flag.
kct build boards/05-bldc-motor-controller/project.kct

# Run only the preflight check (read-only, no side-effects).
kct build boards/05-bldc-motor-controller/project.kct \
    --step preflight-routing

# Bypass for an intentional WIP preview.
kct build boards/05-bldc-motor-controller/project.kct --allow-incomplete
```

The check is read-only and uses `NetStatusAnalyzer` in-process (no subprocess
overhead). See [CLI Reference → build](../reference/cli.md#build).

---

## Quick Start: One-Command Export

The fastest way to export everything:

```python
from kicad_tools.export import AssemblyPackage

# Create complete manufacturing package
pkg = AssemblyPackage.create(
    pcb="board.kicad_pcb",
    schematic="board.kicad_sch",
    manufacturer="jlcpcb",
)

# Export to output directory
result = pkg.export("output/jlcpcb/")

print(f"Exported to: {result.output_dir}")
print(f"  Gerbers: {result.gerber_zip}")
print(f"  BOM: {result.bom_file}")
print(f"  CPL: {result.cpl_file}")
```

This creates:
```
output/jlcpcb/
├── gerbers.zip          # Upload to JLCPCB for PCB fab
├── bom_jlcpcb.csv       # Upload for assembly BOM
└── cpl_jlcpcb.csv       # Upload for assembly placement
```

## Step-by-Step Export

### Step 1: Generate Gerber Files

```python
from kicad_tools.export import GerberExporter

# Create exporter
exporter = GerberExporter("board.kicad_pcb")

# Export with the JLCPCB preset (layer set, origin, drill options)
result = exporter.export_for_manufacturer("jlcpcb", "output/gerbers/")

print(f"Generated {len(result.files)} Gerber files")
for f in result.files:
    print(f"  {f}")
```

The zip holds kicad-cli's own file names, with Protel extensions and X2
`%TF.FileFunction` attributes, plus a `.gbrjob` job file:
```
output/gerbers/
├── board-F_Cu.gtl           # Front copper
├── board-B_Cu.gbl           # Back copper
├── board-In1_Cu.g1          # Inner copper (4-layer boards: In1/In2)
├── board-F_Mask.gts         # Front soldermask
├── board-B_Mask.gbs         # Back soldermask
├── board-F_Silkscreen.gto   # Front silkscreen
├── board-B_Silkscreen.gbo   # Back silkscreen
├── board-Edge_Cuts.gm1      # Board outline
├── board-job.gbrjob         # Gerber job file (references every layer)
├── board-PTH.drl            # Plated holes (Excellon)
└── board-NPTH.drl           # Non-plated holes (Excellon)
```

Drill files follow the preset's `merge_pth_npth` choice (Issue #6167).
`jlcpcb`, `pcbway` and `seeed` ship KiCad's default separate
`board-PTH.drl` + `board-NPTH.drl` (the NPTH file is written even when the
board has no non-plated holes). `oshpark` ships one merged `board.drl`,
which OSH Park's KiCad guide asks for. Set `GerberConfig(merge_pth_npth=...)`
to override; `drill_units` (`mm`/`in`), `drill_zeros_format` and
`minimal_header` map onto kicad-cli's `--excellon-*` flags. A drill export
that kicad-cli rejects, or that writes no drill file, raises `ExportError`.

Every manufacturer preset (`jlcpcb`, `pcbway`, `seeed`, `oshpark`) keeps
these names. A preset chooses the layer set, origin and drill options. It
never renames files (Issue #6163). The fab KiCad guides for JLCPCB, PCBWay
and OSH Park take this output as-is, and Seeed's own KiCad tooling exports
the same kicad-cli names. Fab-specific renames such as `.GKO` for the outline
are unnecessary, and they would break the kicad-tools consumers that read
layers from these names.

#### V-score layers (panels)

A V-cut panel's score lines live on a user drawing layer (`Cmts.User`,
`Dwgs.User`, `Eco1.User`, `Eco2.User` or `User.N`), and the exporter adds
that layer to the Gerber set when it finds score lines there (Issues #6156,
#6193). It accepts the following:

- **Lines drawn by `kct panel`.** These are tagged, so they always count.
- **Untagged straight lines that cross the whole outline**, as KiKit draws
  them.
- **Untagged partial and jump scores that complete a separation.** Walk
  the line across the outline. Every stretch of board material on it must
  be covered by score pieces, and every gap must lie off the board: in a
  slot or cutout, or between board outlines. A score that hands off to a
  routed slot running on to the far edge qualifies. So does a seam that
  jumps the space between boards.

Section dividers, fold lines, title-block rules and dashed lines on a single
board do not count. Nor do lines that end on a mounting hole, a cutout or a
connector slot with solid board beyond it, the usual result of snapping a
drafting line to a hole. Two drawings do count: a line broken only around a
hole, and a divider ending on the notch wall of an L-shaped board. Each
crosses all the material on its line, so it carries the same risk as a
solid edge-to-edge line. The exporter measures the full sweep of outline
arcs. It uses only top-level Edge.Cuts shapes for the board bounds, slots
and cutouts, so a slot drawn inside a footprint does not count.

If the exporter cannot measure the outline, it warns and skips automatic
detection of untagged lines. Tagged scores still count.

To include a score layer regardless of detection, name it explicitly.

```bash
kct export panel.kicad_pcb --vscore-layer User.2      # repeatable
```

The Python equivalent is `GerberConfig(vscore_layers=["User.2"])`, or
`export_for_manufacturer(..., vscore_layers=[...])` when you use a preset.
`GerberConfig(include_vscore=False)` turns detection off, but it does not
drop layers you named explicitly. If you name a layer the board's layer
table does not define, kicad-cli plots nothing for it, so the export warns
on stderr.

### Step 2: Generate BOM

JLCPCB's BOM format requires LCSC part numbers:

```python
from kicad_tools import Schematic
from kicad_tools.export import export_bom

sch = Schematic.load("board.kicad_sch")

# Export in JLCPCB format
export_bom(
    schematic=sch,
    output_path="output/bom_jlcpcb.csv",
    manufacturer="jlcpcb",
)
```

Output format:
```csv
Comment,Designator,Footprint,LCSC Part Number
100nF,C1,Capacitor_SMD:C_0402,C1525
100nF,C2,Capacitor_SMD:C_0402,C1525
10k,R1,Resistor_SMD:R_0402,C25744
ATmega328P,U1,Package_QFP:TQFP-32,C14877
```

#### Adding LCSC Part Numbers

LCSC part numbers come from your schematic's component properties. In KiCad:

1. Open Symbol Properties
2. Add a field named `LCSC` (or `JLCPCB Part #`)
3. Enter the LCSC part number (e.g., `C1525`)

Or use kicad-tools to lookup parts:

```python
from kicad_tools.parts import lookup_lcsc_part

# Find LCSC part for a component
results = lookup_lcsc_part(
    value="100nF",
    footprint="0402",
    category="capacitor",
)

for part in results[:5]:
    print(f"{part.number}: {part.description} (${part.price})")
```

### Step 3: Generate CPL (Pick-and-Place)

```python
from kicad_tools import PCB
from kicad_tools.export import export_pnp

pcb = PCB.load("board.kicad_pcb")

# Export in JLCPCB format
export_pnp(
    pcb=pcb,
    output_path="output/cpl_jlcpcb.csv",
    manufacturer="jlcpcb",
)
```

Output format:
```csv
Designator,Val,Package,Mid X,Mid Y,Rotation,Layer
C1,100nF,0402,23.45,15.67,90,top
C2,100nF,0402,25.12,15.67,90,top
R1,10k,0402,30.00,20.00,0,top
U1,ATmega328P,TQFP-32,50.00,40.00,0,top
```

## Accessories and Off-Board Parts: the Purchasing List

The BOM and CPL describe what the factory places. A complete assembly often
needs more: a cover for each fuse holder, a cartridge bought separately,
chassis resistors wired to land footprints on the board. None of those has a
placement, so none can appear in the BOM or CPL, and a prose list kept beside
the project goes stale as soon as the board quantity or the revision changes.

Declare them in the project `.kct` instead. Each `purchasing` row has a
description, a whole-number `quantity` **per board**, optional `refs` naming the
board designators the item belongs to (wire lands included), and either a
`manufacturer` and `mpn` or a `pending` note saying what is still undecided:

```yaml
purchasing:
  - description: Snap-on cover for the 5 x 20 mm fuse holder
    quantity: 3            # one for each holder: F1, F2 and F3
    refs: [F1, F2, F3]
    manufacturer: Example Fuse Co
    mpn: "SYN-COVER-1"     # quote a part number that begins with a digit
  - description: 5 x 20 mm cartridge, AC
    quantity: 1
    refs: [F1]
    manufacturer: Example Fuse Co
    mpn: "SYN-CART-AC"
  - description: 5 x 20 mm cartridge, DC
    quantity: 2
    refs: [F2, F3]
    pending: DC rating and breaking capacity still to be chosen
  - description: Mains cord set
    quantity: 1            # nothing on the board to link it to
    manufacturer: Example Cable Co
    mpn: "SYN-CORD-1"
```

A row's `quantity` already covers all of its `refs`, and several rows may name
the same designator (the holder's cover and its cartridge both link to `F1`).
The holder itself stays in the BOM through `bom_entries`, exactly as before.

`kct export` reads the declaration and writes `purchasing.json` into the
manufacturing bundle, with its SHA-256 and size in `manifest.json`. The
fabricator BOM and CPL are byte-for-byte what they would be without the
declaration. The console names the file and every selection still pending:

```text
  [ok] Purchasing list: purchasing.json
  1 purchasing selection(s) still pending:
    - 5 x 20 mm cartridge, DC
```

An invalid row (a zero quantity, a selected part without a part number, a
pending row that also names one) fails the export and names the row, so a list
that cannot be trusted never ships. Removing the declaration or setting it to
an empty list withdraws the earlier export. An unreadable spec on a rerun
preserves the last exported list and reports an error. Each generated list carries a checksum of its original rows, so the exporter
can recognize it after the manifest is renamed or removed. For an older list
without that checksum, the exporter checks the configured manifest. If neither
identifies a valid purchasing list, export asks you to move it aside.

A buyer can keep an independently created `purchasing.json` in the output
directory when the project declares no purchasing rows. If a declared list
would overwrite that file, or if another enabled output uses the same path,
export reports the collision before writing the package.

### Wire landings: mapping pads to a purchased part's terminals

A purchased part can wire to a landing on the board whose pad numbers differ
from the part's own terminal numbers. A panel switch has lugs numbered in
another order than its two-pad landing, with a third lug left insulated:
following the numbers one-to-one would wire the wrong throw, and the list above
can only carry the correspondence as free text.

A **selected** row declares it as a `terminals` map:

```yaml
purchasing:
  - description: Panel toggle switch for the arm position
    quantity: 1
    refs: [SW1]
    manufacturer: Example Switch Co
    mpn: "SYN-TOGGLE-1"
    terminals:
      - terminal: 3          # the part's own numbering, from its datasheet
        ref: SW1
        pad: 1
        net: VDD_CTRL
      - terminal: 2
        ref: SW1
        pad: 2
        net: ARMED_3V3
      - terminal: 1          # deliberately left unconnected
        unused: true
```

Four identifiers stay distinct, and nothing is inferred from the part number:

- `terminal` is an external terminal of the part the row's `mpn` names,
  numbered as its datasheet numbers it. **This is your declaration**, read from
  the datasheet by hand; the tools never derive it.
- `ref` and `pad` name a landing on the board.
- `net` is the net that landing is expected to carry.

Each terminal appears once. An `unused` terminal names no landing.

When the row lists `refs`, every mapped `ref` must be one of them. A part that
bridges two footprints, such as one wired across two wire lands, lists both
designators on the same row with `quantity: 1`; it needs no extra row, and a
listed reference with no terminal on it is fine. A `ref` that is not in the
row's `refs` is a spec error, even when the board has that footprint and its pad
carries the declared net, because the landing would be frozen under the wrong
part. An omitted or empty `refs` declares nothing to compare against, so only the
PCB check below applies.

The map belongs to a selected row: a `pending` row has no part to number the terminals
of, and must not declare one.

`kct export` checks the board side of every mapped assignment against the PCB
it is exporting, and refuses the export before anything is written when:

- `ref` is not a footprint on the board;
- `pad` is not a copper pad of that footprint;
- any matching copper pad carries a net other than `net` (including when repeated pads of that number carry conflicting nets).

The terminal numbers are not checked; they stay the project's declaration. A
map that contradicts itself is refused the same way, whether one terminal is
assigned to two landings or a terminal is both mapped and `unused`. Each fault
names the purchasing row, the terminal and the landing:

```text
Invalid project spec; the purchasing list cannot be read from project.kct: purchasing row 1 (Panel toggle switch for the arm position) terminal '3': SW1 pad 1 carries ARMED_3V3 on the board, not VDD_CTRL
```

The part stays out of the fabricator BOM and CPL, and adding or changing a map
leaves both byte-identical to the export without it.

### Harness wires: between two purchased parts

A terminal map can only land a terminal on the board or leave it unused. A
chassis harness also wires purchased parts to each other: a controller's
`R6.1` goes to a normally closed manual-reset thermal cutout, the cutout's
other tab to a chassis resistor's lug, the resistor's other lug back to `R6.2`,
and the heatsink is bonded separately to protective earth. The cutout-to-
resistor wire has two populated off-board ends, so neither terminal is unused
and neither lands on a pad; calling it either would give assembly the wrong
instructions.

Declare such wires in an opt-in `harness` section. Give each purchased part
the harness wires a stable `id` on its `purchasing` row, mark the terminals the
harness reaches with `harness: true`, and name the chassis points a wire may
end at:

```yaml
purchasing:
  - id: cutout
    description: Normally closed manual-reset thermal cutout
    quantity: 1
    manufacturer: Example Thermal Co
    mpn: "SYN-THERMO-1"
    terminals:
      - {terminal: "1", harness: true}
      - {terminal: "2", harness: true}
  - id: resistor
    description: Chassis resistor, wire wound
    quantity: 1
    manufacturer: Example Resistor Co
    mpn: "SYN-CHASSIS-R-1"
    terminals:
      - {terminal: "1", harness: true}
      - {terminal: "2", harness: true}
  - id: heatsink
    description: Heatsink for the controller
    quantity: 1
    manufacturer: Example Thermal Co
    mpn: "SYN-HS-1"
    terminals:
      - {terminal: earth, harness: true}

harness:
  chassis:
    - name: protective-earth
      description: M4 earth stud on the chassis
  wires:
    - ends:
        - {ref: R6, pad: "1", net: FUSED_LINE}
        - {item: cutout, terminal: "1"}
    - ends:
        - {item: cutout, terminal: "2"}
        - {item: resistor, terminal: "1"}
    - ends:
        - {item: resistor, terminal: "2"}
        - {ref: R6, pad: "2", net: CHG}
    - ends:
        - {item: heatsink, terminal: earth}
        - {chassis: protective-earth}
  series:
    - name: Fused line through the cutout and the resistor
      path:
        - {ref: R6, pad: "1"}
        - {item: cutout}
        - {item: resistor}
        - {ref: R6, pad: "2"}
```

Each wire has exactly two `ends`, and each end names one of three things:

- a copper pad on the board being exported, by `ref`, `pad` and the `net` it is
  expected to carry -- checked against the PCB exactly as a terminal map's
  landing is;
- a purchased part, by the `item` id of its purchasing row and the `terminal`
  that row declares with `harness: true`;
- a `chassis` point the section declares by name.

A `harness: true` terminal is a third disposition beside a landed and an
unused one; a terminal cannot be more than one of the three, and every harness
terminal must have a wire ending at it. A part may land one terminal on the
board and wire another by the harness: the landed one keeps its board check
and stays in `purchasing.json`, the harness one travels in the wire list.

`kct export` resolves every end before anything is written and refuses the
export, naming the wire, when an end names an `item` no purchasing row
declares, an `id` two rows share, a terminal the row does not declare as
`harness: true`, or a chassis point the section does not declare:

```text
Invalid project spec; the harness wire list cannot be read from project.kct: harness wire 2 ends at terminal '3' of item 'cutout' (purchasing row 1, Normally closed manual-reset thermal cutout), which declares no such terminal
```

A `series` path is a requirement the wires must establish, named so its
diagnostic can cite it. Consecutive points must be joined by a wire, a
purchased part in the middle of the path must be entered and left at different
terminals, and no wire may join two of the path's points that are not
consecutive. Removing the middle wire, or adding a wire that jumps across the
cutout, each identifies the broken requirement:

```text
Invalid project spec; the harness wire list cannot be read from project.kct: series path 'Fused line through the cutout and the resistor' is broken between cutout and resistor: no harness wire joins them; purchasing row 1 (Normally closed manual-reset thermal cutout) terminal '2' is declared for the harness but no wire ends there; …
Invalid project spec; the harness wire list cannot be read from project.kct: harness wire 5 (R6 pad 1 (FUSED_LINE) to R6 pad 2 (CHG)) bypasses cutout, resistor in series path 'Fused line through the cutout and the resistor'
```

The protective-earth bond is a separate connection: it is neither part of the
series path nor a bypass of it, and it may have a two-point path of its own.

The resolved list is written as `harness.json` beside `purchasing.json`, with
its SHA-256 and size in `manifest.json`. It reads on its own: every purchased
part a wire ends at is spelled out once with what to buy and the terminals the
harness wires, and each wire names both of its ends.

```text
  [ok] Purchasing list: purchasing.json
  [ok] Harness wire list: harness.json
  4 wire(s) to assemble by hand
```

The fabricator BOM and CPL are byte-for-byte what they would be without the
declaration. As with the purchasing list, removing the `harness` section
withdraws `harness.json` on the next export, and a hand-edited list is refused
rather than overwritten. A `harness.json` the exporter did not write is never
touched: a declared harness that would overwrite it is reported as a conflict
before anything is written.

### For the buyer

`kct submit-jlcpcb` reads the frozen list, multiplies each row by the ordered
board quantity and publishes it as `purchasing.json` in the review page, listed
in `review-page-manifest.json`. The page's "Purchasing list" section shows the
per-board and build quantities, and "Outstanding selections" names every
pending row by description and linked designators. For two boards the example
above asks for 6 covers, 2 AC cartridges and 4 DC cartridges, the last still
marked pending and carrying no part number. Resolve the row in the `.kct`,
then export and submit again: the revised page lists nothing outstanding.

A row with a `terminals` map adds a "Terminal map" table beneath the list: the
part, every declared terminal, the board landing and net that `kct export`
checked, and whether the terminal is mapped or unused. An unused terminal shows
no landing. The column headings separate the project's terminal declarations
from the board lookups, and the board quantity scales the purchase only: the
same assignments apply to every board.

The list is for purchasing only. Nothing in it is placed, matched or
stock-checked by the factory, and it never reaches the JLCPCB stock gate.

## Working, Comparison and Archived Assemblies: the Variant Designation

Two controllers can share one revision letter and one KiCad basename: the
Rev D relay-free board you are taking forward and the Rev D relay board kept
for comparison. The manifest's `board` entry records only the PCB file name,
so once the bundles have left their project directories nothing in them says
which assembly is which. Which one is the working assembly is also a separate
fact from its release status: both candidates can be on hold at the same time.

Declare it under `project` in the `.kct` spec. `role` is one of `working`,
`comparison` or `archived`, and `label` is an optional display name:

```yaml
project:
  name: Controller
  revision: D
  variant:
    role: working          # working, comparison or archived
    label: Relay-free      # optional display name
```

`kct spec validate` names `project.variant.role` when the role is missing or
is anything else. `kct spec status` shows the designation in its project
panel and leaves the revision letter, the phase and the blockers as they
were:

```text
╭───────────────────────────────────── Project Specification ──────────────────────────────────────╮
│ Controller vD                                                                                    │
│ No description                                                                                   │
│ Assembly variant: working (Relay-free)                                                           │
╰──────────────────────────────────────────────────────────────────────────────────────────────────╯
```

Its JSON form (`--format json`) carries it as `project.variant` beside the
name and revision:

```json
"project": {
  "name": "Controller",
  "revision": "D",
  "variant": {
    "label": "Relay-free",
    "role": "working"
  }
},
```

`kct export` reads the designation from the same spec as the BOM enrichment
and the purchasing list: the `.kct` found upward from the PCB directory, the
one named by `--spec`, or none under `--no-spec`. It records the role and
label together with the project name and revision under a top-level
`assembly_variant` key in `manifest.json`:

```json
"assembly_variant": {
  "name": "Controller",
  "revision": "D",
  "role": "working",
  "label": "Relay-free"
},
```

The record is self-contained: it carries the name, revision and designation
rather than a path back to the project, so a bundle copied out of its
project directory, the project since deleted, still verifies by checksum and
still names its assembly. `label` is left out when none is declared, and a
spec with no `variant` omits the key altogether, so bundles exported without
the designation are unchanged.

The designation never gates an export. A board selected by explicit path
exports under every role exactly as it would without the designation, with
the same preflight verdicts, and nothing in the bundle changes besides the
manifest. The role states which assembly you are taking forward, not whether
it is released: an `archived` board still exports, and a `working` one still
has to pass the preflight. A role outside the three values fails
`kct spec validate` and the export, naming the spec, before the previous
package's manifest is replaced:

```text
1 error(s) during export:
  - Invalid assembly variant in project.kct: 1 validation error for ProjectMetadata
variant.role
  Input should be 'working', 'comparison' or 'archived' [type=literal_error, input_value='released', input_type=str]
```

## CLI Commands

### Export Gerbers

```bash
# Export with the JLCPCB preset
kct export gerbers board.kicad_pcb --mfr jlcpcb -o output/

# Generic export
kct export gerbers board.kicad_pcb -o output/
```

### Export BOM

```bash
# JLCPCB format
kct bom board.kicad_sch --format jlcpcb -o bom_jlcpcb.csv

# Generic CSV
kct bom board.kicad_sch --format csv --group -o bom.csv
```

### Via Stitching for Power Planes

`kct stitch` adds via stitching to power-plane nets between layers. When you
pass `--mfr`, the via diameter and drill are resolved from the manufacturer
YAML using the board's actual copper layer count — so stitching stays
consistent with the rules the router and DRC are enforcing. See
[CLI Reference → stitch](../reference/cli.md#stitch) for the full flag list.

```bash
# Auto-detect power nets, JLCPCB tier-1 via geometry
kct stitch board.kicad_pcb --mfr jlcpcb-tier1 --copper 1.0

# Blanket-stitch GND on a 3mm grid
kct stitch board.kicad_pcb --net GND --blanket --spacing 3.0
```

---

## Complete JLCPCB Workflow

Here's a complete script for preparing a JLCPCB order:

```python
#!/usr/bin/env python3
"""
Generate complete JLCPCB manufacturing package.

Usage:
    python export_jlcpcb.py board.kicad_pcb board.kicad_sch output/
"""

import sys
from pathlib import Path
from kicad_tools import Schematic, PCB
from kicad_tools.export import (
    AssemblyPackage,
    GerberExporter,
    export_bom,
    export_pnp,
)
from kicad_tools.drc import check_manufacturer_rules


def export_for_jlcpcb(pcb_path: str, sch_path: str, output_dir: str):
    """Generate all files needed for JLCPCB order."""

    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)

    print("JLCPCB Manufacturing Export")
    print("=" * 50)

    # Load files
    print("\n1. Loading design files...")
    pcb = PCB.load(pcb_path)
    sch = Schematic.load(sch_path)
    print(f"   PCB: {len(pcb.footprints)} footprints")
    print(f"   Schematic: {len(sch.symbols)} symbols")

    # Validate against JLCPCB rules
    print("\n2. Checking against JLCPCB design rules...")
    result = check_manufacturer_rules(pcb, "jlcpcb")
    if result.passed:
        print("   ✓ Design passes all JLCPCB rules")
    else:
        print("   ✗ Warnings:")
        for v in result.violations:
            print(f"     - {v}")

    # Generate Gerbers
    print("\n3. Generating Gerber files...")
    gerber_dir = output / "gerbers"
    exporter = GerberExporter(pcb_path)
    gerber_result = exporter.export_for_manufacturer("jlcpcb", str(gerber_dir))
    print(f"   Generated {len(gerber_result.files)} files")

    # Create ZIP for upload
    import shutil

    gerber_zip = output / "gerbers.zip"
    shutil.make_archive(str(output / "gerbers"), "zip", gerber_dir)
    print(f"   Created: {gerber_zip}")

    # Generate BOM
    print("\n4. Generating BOM...")
    bom_path = output / "bom_jlcpcb.csv"
    export_bom(sch, str(bom_path), manufacturer="jlcpcb")
    print(f"   Created: {bom_path}")

    # Check for missing LCSC numbers
    missing_lcsc = []
    for symbol in sch.symbols:
        if not symbol.get_property("LCSC"):
            missing_lcsc.append(symbol.reference)
    if missing_lcsc:
        print(f"   ⚠ Missing LCSC numbers: {', '.join(missing_lcsc[:5])}")
        if len(missing_lcsc) > 5:
            print(f"     ...and {len(missing_lcsc) - 5} more")

    # Generate CPL
    print("\n5. Generating pick-and-place file...")
    cpl_path = output / "cpl_jlcpcb.csv"
    export_pnp(pcb, str(cpl_path), manufacturer="jlcpcb")
    print(f"   Created: {cpl_path}")

    # Summary
    print("\n" + "=" * 50)
    print("Export Complete!")
    print(f"\nFiles ready for JLCPCB upload:")
    print(f"  1. Gerbers:  {gerber_zip}")
    print(f"  2. BOM:      {bom_path}")
    print(f"  3. CPL:      {cpl_path}")
    print("\nNext steps:")
    print("  1. Go to jlcpcb.com and start a new order")
    print("  2. Upload gerbers.zip for PCB fabrication")
    print("  3. Enable 'SMT Assembly' and upload BOM + CPL")
    print("  4. Review and place order")


if __name__ == "__main__":
    if len(sys.argv) < 4:
        print("Usage: python export_jlcpcb.py <pcb> <schematic> <output_dir>")
        sys.exit(1)
    export_for_jlcpcb(sys.argv[1], sys.argv[2], sys.argv[3])
```

## Via Drills Against the Mask, Stencil and Land (`--via-land-overlap`)

Under an ordinary via process every routed via should stay tented and off the
stencil. `--via-land-overlap` measures the archive the export has just written,
so it reports what the assembler receives rather than what the source board
says (Issue #10357):

```bash
kct export board.kicad_pcb --mfr jlcpcb --via-land-overlap --format json
```

The opt-in appends a `via_land_overlap` entry to the preflight list of the JSON
output and of `manifest.json`. A drill counts when the exported drill disk of a
via matched to a plated Excellon hit shares area with the solder-mask opening,
the stencil opening and one SMD land on the same face. A drill whose center
lies outside the opening still counts when its edge reaches it.

```json
{
  "name": "via_land_overlap",
  "status": "WARN",
  "data": {
    "expected_vias": 499, "matched_vias": 499, "distinct_holes": 22,
    "dispositions": {"undeclared": 22, "filled_capped": 0, "exposed_thermal": 0},
    "coverage": {"status": "complete", "reasons": []},
    "observations": [
      {"face": "F", "reference": "U1", "pad": "3", "drill_file": "board-PTH.drl",
       "drill_center_mm": [12.7, -3.4], "drill_diameter_mm": 0.3,
       "overlap_area_mm2": 0.0075, "edge_overlap": true,
       "process_disposition": "undeclared", "declarations": []}
    ]
  }
}
```

- `drill_center_mm` is the coordinate as printed in `drill_file`, in millimetres.
  A physical hole is counted once in `distinct_holes` however many faces
  observe it.
- `process_disposition` names the declaration that applies to an intersection:
  `filled_capped` under the bundle's declared via-in-pad process (the
  manifest's `fabrication_process`), `exposed_thermal` on a pad carrying
  KiCad's `pad_prop_heatsink` property, or `undeclared`. A manufacturer's
  via-in-pad capability or a pad name alone is not a declaration.
- `coverage.status` is `complete` only when every routed via matched a drill
  hit and the mask and paste plots of every reached face were read and line up
  with the board. Otherwise `reasons` names what is missing, unsupported,
  unregistered or ambiguous, the findings of the measured faces are kept, and
  a zero is not a complete one.

The result is `OK` when coverage is complete and every intersection is
declared, and `WARN` otherwise; it never blocks the export. A standard export
does not run the measurement.

### Footprint Holes Against the Mask, Stencil and Land

The same opt-in appends a second result, `footprint_hole_land_overlap`, for
the footprints' own plated holes (Issue #11271). `via_land_overlap` only
observes drills matched to routed vias, so a plated hole the footprint itself
drills inside an exposed land -- the five thermal holes numbered like pad 19
on an ESP32-C3-WROOM-02 -- could sit wholly inside a shipped stencil window and
never be reported. Each hole is paired with its `thru_hole` pad by drill
position, never by proximity to a land, so the stencil windows may be separate
unnumbered apertures and the mask opening may be the land's own:

```json
{
  "name": "footprint_hole_land_overlap",
  "status": "OK",
  "data": {
    "expected_holes": 12, "matched_holes": 12,
    "distinct_holes": 5, "overlapping_holes": 5,
    "dispositions": {"undeclared": 0, "filled_capped": 0, "exposed_thermal": 5, "pin_in_paste": 0},
    "coverage": {"status": "complete", "reasons": []},
    "faces": {"F": {"measured": true, "distinct_holes": 5, "overlapping_holes": 5,
                    "observations": 5, "reasons": []}},
    "observations": [
      {"face": "F", "reference": "U1", "pad": "19", "hole_reference": "U1",
       "hole_pad": "19", "drill_file": "board-PTH.drl",
       "drill_center_mm": [12.7, -3.4], "drill_diameter_mm": 0.3,
       "overlap_area_mm2": 0.070014, "stencil_clearance_mm": 0.0,
       "process_disposition": "exposed_thermal",
       "declarations": [{"source": "pad_property", "name": "pad_prop_heatsink"}]}
    ]
  }
}
```

- `reference` and `pad` name the SMD land the hole sits in; `hole_reference`
  and `hole_pad` the drilled pad. `drill_center_mm` is the coordinate as
  printed in `drill_file`.
- Every hole in a same-face SMD land is one observation per face and land, with
  zero area included. `overlap_area_mm2` is what the drill shares with the
  mask opening, the stencil opening and the land together;
  `stencil_clearance_mm` is the distance from the drill edge to the nearest
  stencil window: `0` once the drill meets one, `null` when the face has no
  window at all. A hole centred in one aperture reads its full disk area and a
  zero clearance; the same hole between four windows reads `0.0` and the gap to
  the nearest corner.
- `process_disposition` follows `via_land_overlap` (`filled_capped`,
  `exposed_thermal` on a land or hole pad carrying `pad_prop_heatsink`,
  `undeclared`) and adds `pin_in_paste` for a hole the project spec lists for
  pin-in-paste reflow (Issue #11275, below). The explicit pad selection
  outranks the other declarations for the reported disposition; they stay
  listed beside it in `declarations`, whose first entry is the one reported.
- `expected_holes` counts the board's plated round `thru_hole` pads and
  `matched_holes` those paired with exactly one plated drill hit. Routed vias,
  non-plated holes and holes with no same-face SMD land around them are never
  in this population, and the `via_land_overlap` counts are unchanged.
- `coverage.status` is `complete` only when every hole matched and no declared
  component hit was left over, every tool of a plated drill member is
  classified, and the mask and paste plots of every reached face were read and
  line up with the board. Otherwise `reasons` names `registration_unknown`,
  `classification_unknown`, `unmatched_hole`, `unmatched_hit`, `ambiguous_hit`,
  a plot's `<Layer>:missing` / `:unsupported` / `:duplicate` / `:unregistered`,
  or `ambiguous_land`; the observations of measured faces are kept, and a zero
  is not a complete one.

#### Declaring a Pin-in-Paste Pad

A hole the assembler fills with paste from the stencil window it sits in and
solders during reflow is an intended overlap. Listing its pad in the project's
`.kct` spec turns the `undeclared` reading into a declared one (Issue #11275).
Each entry names the drilled pad by its footprint's exact reference and pad
number -- the row's `hole_reference` and `hole_pad` -- and says where the
intent is documented:

```yaml
requirements:
  manufacturing:
    pin_in_paste_pads:
      - ref: J1
        pad: "1"
        source: assembly drawing note 4, pin-in-paste reflow
```

The row's `declarations` then lead with a `project_spec` entry carrying the
matched `ref` and `pad` and the `declaration_source` you wrote, so the bundle
explains the disposition by itself.

The spec is the one the export already selects for the BOM overlay: `--spec`
names it, `--no-spec` disables it, and otherwise the `.kct` beside the board is
discovered. The declaration records intent only -- no hole size, paste volume
or manufacturer limit is checked against it. A listed pad that matches no
observed hole changes nothing, and a malformed entry is dropped alone, so its
pad keeps reading `undeclared`.

## Exposed Copper Spacing at a Sourced Conductor Tolerance (`--exposed-space-*`)

Native DRC measures the nominal artwork, so a gap that a fabrication
tolerance takes below the project's finished-spacing target passes it and is
never reported. The opt-in screen measures the Gerber copper the export has
just written -- traces, pad and via flashes, and regions -- and reports every
different-net pair on an exposed face whose finished bound falls below its
target (Issues #10995, #11008). Two models of the finished gap exist and
exactly one is given per screen; both together is an error.

### Percentage reduction (`--exposed-space-reduction`)

A fabricator that publishes a percentage reduction in *conductor space*
states a different model from a track-width tolerance. The finished gap is
`nominal_gap × (1 − reduction)`, and it applies to every different-net pair,
pad-to-trace and pad-to-pad included. A 2.53702 mm front gap that a 30 %
reduction takes to 1.77591 mm passes native DRC and misses a 2.50 mm target:

```bash
kct export board.kicad_pcb --mfr jlcpcb --format json \
  --exposed-space-reduction 30 \
  --exposed-space-target 2.5 \
  --exposed-space-reduction-source "https://www.multi-circuit-boards.eu/en/quality/manufacturing-tolerances.html" \
  --exposed-space-target-source "project routing class"
```

### Absolute edge allowance (`--exposed-space-edge-allowance`)

A fabricator's capabilities matrix that labels an *etch tolerance* is read
the way you say it is; the screen never infers it from the label. State the
figure, what it displaces, and where it comes from:

```bash
kct export board.kicad_pcb --mfr jlcpcb --format json \
  --exposed-space-edge-allowance 0.0254 \
  --exposed-space-edge-interpretation per_edge \
  --exposed-space-edge-source "AdvancedPCB capabilities, 1 oz copper without via fill: etch tolerance, taken per edge"
```

- `--exposed-space-edge-allowance MM` is positive and finite. Zero is no
  tolerance and is refused, as a zero percentage is.
- `--exposed-space-edge-interpretation` is required and has no default:
  `per_edge` moves each of the two opposing copper edges inward by `MM`, so
  `bound = nominal_gap − 2 × MM`; `whole_gap` takes `MM` off the gap as a
  whole, so `bound = nominal_gap − MM`. A per-edge input of 0.0254 mm is a
  total gap reduction of 0.0508 mm, and the two readings give different
  bounds for the same gap.
- `--exposed-space-edge-source TEXT` cites the supplier's matrix, document or
  URL, and how it labels the tolerance.

On a two-layer fixture a 2.536152 mm pad-to-track gap with a 0.0254 mm
per-edge allowance finishes at 2.485352 mm: 0.014648 mm below a 2.50 mm
project target that nominal DRC reports as met.

### Targets (`--exposed-space-target`)

A board can have several finished-spacing targets. Each named net pair is
held to the larger of its two nets' resolved net-class clearances, read from
the board's own `.kicad_pro` with KiCad's priority and inheritance rules, and
each finding names the class and net that supplied its target. An explicit
`--exposed-space-target MM --exposed-space-target-source TEXT` is a floor
every pair is held to: a class with a larger clearance raises the target for
its pairs, and the explicit target supplies it on a tie. The explicit target
is required with the percentage model and optional with the absolute one; an
absolute allowance with no explicit target is judged against net classes
alone, so `kct export` refuses it before any output when the board has no
`.kicad_pro`.

A net that resolves to no class while classes are in use -- a project whose
classes cannot be read, or use a schema this tool does not model -- makes
coverage `incomplete`; no clearance is substituted for it.

### Inputs

Every `--exposed-space-*` input of the chosen model is required together and
none has a default: the screen has no built-in per-fabricator figure or
interpretation. A missing option, a reduction outside `0 < PCT < 100`, an
allowance at or below `0` mm, a non-positive or non-finite target, an empty
source, or both models at once is refused with an error before any output is
written. Without the options the export does not run the screen and its
output is unchanged.

```json
{
  "name": "exposed_space_screen",
  "status": "WARN",
  "data": {
    "schema_version": 2,
    "model": {
      "space_reduction_pct": null,
      "edge_allowance_mm": 0.0254, "edge_allowance_interpretation": "per_edge",
      "opposing_edges": 2, "gap_reduction_mm": 0.0508,
      "target_mm": null, "target_source": null, "reach_mm": null,
      "tolerance": "a 0.0254 mm per-edge allowance"
    },
    "targets": {
      "net_classes": {"GND": {"clearance_mm": 0.25, "source_class": "Default"},
                      "VCC": {"clearance_mm": 2.5, "source_class": "HV"}},
      "problem": null
    },
    "faces": {
      "F": {"layer": "F.Cu", "status": "complete", "features": 12,
            "reach_mm": 2.5508, "candidate_pairs": 3, "findings": 1}
    },
    "findings": [
      {"face": "F", "layer": "F.Cu", "net_a": "GND", "net_b": "VCC",
       "a": {"kind": "pad", "component": "U1", "pad": "3"},
       "b": {"kind": "trace"},
       "nominal_gap_mm": 2.536152, "allowance_mm": 0.0508,
       "allowance_interpretation": "per_edge",
       "bound_mm": 2.485352,
       "target_mm": 2.5, "target_source": "net class HV (net VCC)",
       "target_class": "HV", "target_net": "VCC",
       "margin_mm": -0.014648,
       "overlap_mm2": 0.0, "closest_points_mm": [[110.0, 60.5], [110.0, 63.036152]]}
    ],
    "summary": {"findings": 1, "by_face": {"F": 1, "B": 0}},
    "coverage": {"status": "complete", "reasons": []}
  }
}
```

- Each finding names the nominal edge-to-edge gap, the allowance taken off
  it (`allowance_mm`: `proportional` for a percentage, `per_edge` or
  `whole_gap` for an absolute one), the finished bound, the target and what
  supplied it, and the signed `margin_mm` (`bound_mm − target_mm`; negative
  is below), with the face and layer, the net pair, the object kinds
  (`trace`, `pad`, `via` or `region`) and the closest points of the two
  boundaries in the board's sheet frame. A zero gap is a tangent
  (`overlap_mm2` zero) or an overlap (`overlap_mm2` positive).
- Same-net pairs are excluded: copper of one named net is not spaced against
  itself. Copper plotted with no net is measured against every neighbour.
- `coverage.status` is `complete` only when both faces' copper members were
  read, no copper without an X2 net attribute lies within the reach, and no
  named net of a measured pair resolves to no class while classes are in use.
  A face that plots a named net but too few objects for a pair is held to the
  same rule: with no target to judge against, it is `incomplete` too (Issue
  #11064). Otherwise `reasons` names `<Layer>:missing_artwork`,
  `<Layer>:unattributed_copper` or `<Layer>:unresolved_class`, and the
  findings of the measured faces are kept; a zero is only a measured zero
  under complete coverage.
- **The bound is a project routing target: not creepage, insulation
  certification or order acceptance.** It is a layout target, not an
  insulation verdict, and no voltage-based threshold is applied. The
  supplier's submitted-artwork minimum (`min_artwork_gap_mm` of `kct
  finished-width`) and track-width tolerances are separate inputs: neither is
  read here, and no tolerance is stacked on geometry another model already
  widened. Edge-to-board, mask-to-copper, cross-layer and slot or drill
  checks have their own models.

The result is `OK` only with complete coverage and no finding, and `WARN`
otherwise; it never blocks the export. A standard export does not run the
screen.

## Named Pad Pair Gaps on the Shipped Gerbers (`--pad-pair`)

The board-wide `tht_smd_spacing` rule reports only the pairs *below* the
profile's warning band, and it measures the board file. Once a layout clears
the band those pairs disappear from the report, and there is no way to confirm
the copper the package will actually ship without writing a Gerber parser.
The opt-in `pad_pair_gap` result measures *named* physical lands on the
exported Gerbers and reports them whether they pass or fail (Issue #11280):

```bash
kct export board.kicad_pcb --mfr jlcpcb --format json \
  --pad-pair J2.1:R53.2 --pad-pair J2.1:R64.2:3.2
```

- `--pad-pair REF.PIN:REF.PIN[:MIN_MM]` is repeatable. Each land is selected
  strictly by its X2 `%TO.P` reference and pin -- never by net -- so two
  earth pins of one connector on the same net are measured independently and
  the nearer one is never substituted for the one you named.
- `MIN_MM` is the limit that pair is held to. Without it the limit is the
  manufacturer profile's `tht_smd_warning_mm` (the band `kct check` grades
  `tht_smd_spacing` against; JLCPCB's is 3.05 mm), or the rule's calibrated
  3.05 mm where the profile sets none. Every pair records its limit and what
  supplied it.
- A land is measured on each copper face that plots both lands: a
  through-hole land is on every face, an SMD land on one. A face that plots
  only one of them is where the pair does not meet, not a finding.
- A land that is missing from every face, or that matches more than one
  plotted object on a face, is never guessed at: that pair is `unmeasured`
  with a reason naming the requested pair and the side (`J9.1 not_found`,
  `R53.2 ambiguous:2`), and `coverage.status` is `incomplete`. An unmeasured
  pair is never reported as a pass.
- A malformed pair, or a limit that is not positive and finite, is a usage
  error (exit 2) before any output is written, never a silent default.

```json
{
  "name": "pad_pair_gap",
  "status": "WARN",
  "data": {
    "schema_version": 1,
    "archive": "gerbers/gerbers.zip", "archive_sha256": "...",
    "plot_origin_mm": [0.0, 0.0],
    "default_limit_mm": 3.05, "default_limit_source": "jlcpcb profile tht_smd_warning_mm",
    "pairs": [
      {"request": "J2.1:R53.2",
       "a": {"component": "J2", "pad": "1"}, "b": {"component": "R53", "pad": "2"},
       "limit_mm": 3.05, "limit_source": "jlcpcb profile tht_smd_warning_mm",
       "status": "pass", "reason": null,
       "measurements": [
         {"face": "F", "layer": "F.Cu", "member": "board-F_Cu.gtl", "sha256": "...",
          "status": "pass", "reason": null,
          "distance_mm": 3.275, "margin_mm": 0.225,
          "closest_points_mm": [[110.0, 60.85], [110.0, 64.125]]}
       ]}
    ],
    "summary": {"requested": 1, "pass": 1, "fail": 0, "unmeasured": 0},
    "coverage": {"status": "complete", "reasons": []}
  }
}
```

- Each measurement records the face, the layer, the archive member and its
  SHA-256, the edge-to-edge `distance_mm`, the signed `margin_mm`
  (`distance_mm − limit_mm`; negative is below) and the closest points of
  the two copper boundaries in the board's sheet frame. A margin within a
  nanometre of zero is at the limit, the reading `tht_smd_spacing` gives
  exactly 3.05 mm.
- A pair's `status` is `fail` when any face fails, `unmeasured` when a face
  could not be measured or none plots both lands, else `pass`. A failing pair
  is measured, not incomplete.
- The limit is a fabrication spacing band: not creepage, insulation
  certification or order acceptance, and no voltage-based threshold is
  applied.

The result is `OK` only with complete coverage and no failing pair, and
`WARN` otherwise; it never blocks the export. A standard export does not run
it, and its output is unchanged. Pair files and config keys are deliberately
out of scope: the flag is the whole interface.

## Plated-Hole Inspection Sheet (`--plated-hole-inspection`)

A first-article inspector measures each checked hole pair on the exact
artwork that was submitted for quotation. Neither the CPL nor a sheet copied
from the previous revision can locate those holes: the CPL omits
hand-installed parts and reports footprint centroids rather than individual
bores, and a copied sheet keeps the right nominal pitch while pointing at
where the holes *were*. On a board translated by 5 mm between revisions, a
Rev A sheet sends the inspector 5 mm away from every hole.

`--plated-hole-inspection` writes `plated_hole_inspection.csv` beside the
BOM and CPL, with every through-hole pair the project spec already declares
(Issue #11453):

```bash
kct export board.kicad_pcb --mfr jlcpcb --plated-hole-inspection
```

- **What is declared is what is listed.** A pair is a
  `bom_entries[].mounting_holes` entry *with* a `pitch` (its two pads), or a
  `bom_entries[].lead_pitch`. Hand-soldered (`exempt: hand_solder`) and
  consigned parts are included even though the CPL omits them; a footprint
  marked DNP on the board is skipped. A `mounting_holes` pattern without a
  `pitch` is a per-hole diameter declaration, not a pair. A malformed
  declaration the spec loader dropped is kept as a `review` row rather than
  silently lost.
- **Coordinates come from the submitted files, never the board file.** Each
  pad is the flash plotted on `F.Cu` / `B.Cu` with exactly its X2 `%TO.P`
  reference and pad number -- never matched by net or by component centre --
  and both faces must agree where both plot it. That position is joined to
  the round hits of the Excellon drill files within their own coordinate
  step, and only a plated `ComponentDrill` / `MechanicalDrill` satisfies the
  match: an unplated `-NPTH.drl` hit or a `NonPlated` tool never does. The
  reported XY and diameter are the drill file's values, so an artwork or
  drill shift, a missing X2 attribute or a stale archive shows up instead of
  being papered over by `.kicad_pcb` positions.
- **Frame.** `units` is always `mm`, `view` is `front_y_up` (the front of the
  board, Y up, exactly as the Gerber and drill files are plotted), and
  `origin` is `aux_axis_origin` or `absolute` as the export's plot options
  resolved them (`--use-drill-file-origin` moves the artwork origin to the
  board's aux origin).
- **Hash binding.** Every row carries the SHA-256 of the Gerber archive, of
  the drill member and of both outer copper members it was read from, and the
  `plated_hole_inspection.csv` is itself hashed into `manifest.json`. A sheet
  whose hashes do not match the files being quoted describes a stale
  drawing; do not measure from it.
- **Inspector fields.** `actual_pad_1_diameter_mm`, `actual_pad_2_diameter_mm`,
  `actual_pitch_mm` and `inspector_notes` are written blank for the inspector
  to fill in. Finished-hole and finished-pitch pass/fail is reported
  separately by `assembly_mounting_hole_fit` and `assembly_lead_pitch`; this
  sheet locates sites and does not judge them.

```csv
board_revision,designator,declaration,pad_1,pad_2,units,view,origin,pad_1_x_mm,pad_1_y_mm,pad_1_drill_diameter_mm,pad_2_x_mm,pad_2_y_mm,pad_2_drill_diameter_mm,nominal_pitch_mm,status,review_reason,gerber_archive_sha256,drill_file,drill_sha256,f_cu_sha256,b_cu_sha256,actual_pad_1_diameter_mm,actual_pad_2_diameter_mm,actual_pitch_mm,inspector_notes
B,C1,mounting_holes,1,2,mm,front_y_up,aux_axis_origin,80.7500,-35.5000,1.6500,73.2500,-35.5000,1.6500,7.5000,ok,,9d3f…,board-PTH.drl,41ab…,c07e…,5e21…,,,,
B,C2,lead_pitch,1,2,mm,front_y_up,aux_axis_origin,42.1000,18.3000,0.9000,39.6000,18.3000,0.9000,,review,unplated_hit_only,9d3f…,board-PTH.drl,41ab…,c07e…,5e21…,,,,
```

- A row is `ok` only when both pads are uniquely matched and the whole
  archive was read; its `nominal_pitch_mm` is the centre distance of the two
  matched drill hits. Anything else is `review`, with a specific
  `review_reason` and the unresolved fields left blank so that nothing from
  the board file or an unplated hole is silently substituted:

  | `review_reason` | Why the site could not be located |
  |---|---|
  | `copper_flash_not_found` | No outer copper layer plots a flash with that `%TO.P` |
  | `F.Cu:ambiguous_copper_flash:2` | More than one flash on a face carries the pad's attribute |
  | `copper_face_mismatch` | `F.Cu` and `B.Cu` plot the pad at different places |
  | `unplated_hit_only` | Only an unplated (NPTH) hit sits at the flash |
  | `via_drill_only` | Only a plated `ViaDrill` sits at the flash |
  | `classification_unknown` | A plated tool the drill writer never labelled |
  | `no_plated_hit` | No plated hit within the join window (shifted or offset drill file, a routed slot) |
  | `ambiguous_drill_hit:2` | More than one plated component hit at the flash |
  | `shared_drill_hit` | Two distinct declared pads resolve to the one bore |
  | `F.Cu:missing_artwork`, `board-NPTH.drl:format_unknown` | An outer copper layer or drill member could not be read; every site is then held for review |
  | `invalid_declaration:…` | The spec loader dropped this declaration as malformed |

- The `plated_hole_inspection` preflight result is `OK` only when every
  declared pair is `ok` and the archive was read completely, `WARN`
  otherwise, and never `FAIL`: an inspection sheet does not block an export.
  With no declared pair the sheet is header-only and the result `OK`.
- A sheet this exporter wrote is replaced by the next opt-in export and
  withdrawn by the next export without the flag, so no stale sheet travels
  with a package. A `plated_hole_inspection.csv` the previous manifest did
  not record is the inspector's and is never touched; one the manifest
  records but no longer matches was filled in by hand, and the export refuses
  to overwrite it (move it aside first).
- The flag is refused with `--no-gerbers`, before anything is written: there
  is no artwork to locate the holes on. Through the Python API, a missing or
  unreadable archive records an unmeasured `WARN` and writes no sheet.

```json
{
  "name": "plated_hole_inspection",
  "status": "WARN",
  "message": "Plated-hole inspection sheet: 2 declared pairs, 1 ok, 1 review",
  "data": {
    "schema_version": 1,
    "archive": "gerbers/gerbers.zip", "archive_sha256": "…",
    "board_revision": "B",
    "frame": {"units": "mm", "view": "front_y_up", "origin": "aux_axis_origin"},
    "columns": ["…"],
    "rows": [{"designator": "C1", "declaration": "mounting_holes", "pad_1": "1", "pad_2": "2",
              "pad_1_x_mm": "80.7500", "pad_1_y_mm": "-35.5000",
              "pad_1_drill_diameter_mm": "1.6500", "pad_2_x_mm": "73.2500",
              "pad_2_y_mm": "-35.5000", "pad_2_drill_diameter_mm": "1.6500",
              "nominal_pitch_mm": "7.5000", "status": "ok", "review_reason": ""}],
    "summary": {"declared": 2, "ok": 1, "review": 1},
    "coverage": {"status": "complete", "reasons": []}
  }
}
```

Gerber-format drill files (`-drl.gbr`), routed or canned slots, and
slotted holes are not located: the row says so and the site is reviewed by
hand. Without the flag a standard export writes no sheet and its output is
unchanged.

## Publish Only Reviewed Copper (`--verify-reviewed-copper`)

`kct export` regenerates the manufacturer `.kicad_dru` and refills the zones,
so the Gerbers obey the rules that ship (#9987). A refill can also plot copper
nobody reviewed: an inner plane that shrinks under a new clearance, or an
outlined zone with no saved fill that gains copper during export. A team that
signed off the saved copper can ask for the package to be published only when
the final copper equals what was reviewed (Issue #10492):

```bash
kct export board.kicad_pcb --mfr jlcpcb --verify-reviewed-copper
```

The opt-in works in three steps:

1. It plots the saved board natively, before any rule is written or any zone
   refilled. That plot is the reference.
2. It runs the ordinary export (manufacturer rules, refill, silk pass,
   preflight, BOM, CPL, Gerbers, project ZIP) on a private working copy. The
   checked-out `.kicad_pcb`, `.kicad_pro` and `.kicad_dru` are never written,
   whether the package is published or withheld.
3. Before anything is published, it compares every copper layer of the staged
   Gerber archive with the reference as geometry. Added area is candidate
   minus reference; removed area is reference minus candidate, both in mm².

Timestamps, X2 metadata and a polygon's starting vertex never read as a
change. Copper that moved while keeping its area does, because each direction
is measured on its own. Each direction is compared against a tolerance of
0.000001 mm², which the result records. Inner layers are matched by their X2
file function, so renamed copper layers are verified too.

- **Identical on every layer**: the normal package is published, and
  `manifest.json` and `README.txt` name the reviewed PCB by file name and
  SHA-256 with each layer's reference and candidate plot digests.
- **Changed, or a layer that is missing, ambiguous or unreadable**: exit code
  1, nothing published, and an earlier package in the output directory is left
  as it was. The error lists each affected layer with its added and removed
  area, and the proposed board, its rules and the candidate Gerbers are copied
  to `<output>-reviewed-copper/<attempt>/` beside the output directory, with
  `reviewed-copper.json` and `reviewed-copper.txt`. That directory is outside
  the package.

```json
{
  "reviewed_copper": {
    "schema": "kct.reviewed-copper.v1",
    "status": "identical",
    "reviewed_pcb": {"name": "board.kicad_pcb", "sha256": "927e4621…"},
    "tolerance_mm2": 1e-06,
    "layers": [
      {
        "layer": "In1.Cu",
        "status": "identical",
        "added_mm2": 0.0,
        "removed_mm2": 0.0,
        "reference": {"member": "board-In1_Cu.g1", "sha256": "…"},
        "candidate": {"member": "board-In1_Cu.g1", "sha256": "…"}
      }
    ],
    "changed_layers": [],
    "unreadable_layers": []
  }
}
```

To adopt a proposed refill, review `proposed/<board>.kicad_pcb` with its
`.kicad_pro` and `.kicad_dru`, copy them over the checked-out files, and
export again: the copper is then identical and the package publishes.

The comparison needs Gerber artwork, so `--no-gerbers --verify-reviewed-copper`
is refused before anything is written. A standard export does not run the
comparison and keeps its in-place refill.

## Simulation Limits and Fault-Case Evidence (optional)

Copper DRC cannot see circuit operating limits, such as an optotriac driven past its
datasheet RMS current. A board can attach **externally produced** simulation results to
the export. `kct export` only reads the declared files: it never runs a simulator or a
project command, parses no waveforms and converts no units. Boards without a
declaration export exactly as before.

Declare the cases beside the board, in `<board stem>.simulations.json`. Both the
declaration itself and every path it names must stay inside the project root (symlinks
that leave it are rejected). `inputs` lists extra files beyond `deck` and must not
repeat the deck or duplicate a path. Bounds are inclusive; give `upper`, `lower` or
both.

```json
{"cases": [
  {"name": "fault-installed-ballast", "deck": "sim/installed.cir",
   "result": "sim/installed.result.json",
   "quantity": "optotriac_irms", "unit": "mA", "upper": 100,
   "inputs": ["sim/models/opto.lib"]}
]}
```

The producer writes one result record per case. It names the case, quantity and unit
(compared exactly) and carries a finite `value` plus the SHA-256 of the bytes it tested:
`deck_sha256`, and an `inputs` map for each extra declared input.

```json
{"case": "fault-installed-ballast", "quantity": "optotriac_irms", "unit": "mA",
 "value": 85.6, "deck_sha256": "<sha256 of sim/installed.cir>",
 "inputs": {"sim/models/opto.lib": "<sha256>"}}
```

The recorded digests are compared with the current files **before** the limit is
checked, so an obsolete measurement cannot pass. Each case gets one verdict:

| Verdict | Meaning |
|---|---|
| `pass` | measured value within the bound and the tested inputs are current |
| `out_of_range` | measured value violates the bound |
| `stale` | a deck or input changed after the result was produced |
| `missing` | a declared deck, result or input file does not exist |
| `invalid` | malformed declaration or record, mismatched case/quantity/unit, non-finite value |

A case may not be named `declaration.json`: that is the packaged declaration's own path,
so such a case is `invalid`.

Verdicts appear as one row per case in the bundle `README.txt` (next to a separate
`Native DRC:` line reserved for `kicad-cli` reports) and in `manifest.json` under
`simulation`, with the tested and current digests. They are reported as export warnings
and never change the export outcome, and native DRC and preflight results are untouched.
The declaration, decks, results and inputs are copied under `simulation/<case>/` and
hashed in `files`, so `verify_manifest` works after the bundle leaves the source tree;
an evidence file that cannot be written (a path too long, a full disk) is named in a
warning and left out of the manifest. Stale cleanup removes only files owned by the
prior export manifest and leaves unrelated files under `simulation/` untouched. If a
required evidence path already contains an authored file or an edited copy of earlier
evidence, the export stops and names the conflicting path. The existing file is preserved.

## Other Manufacturers

kicad-tools supports multiple manufacturers:

### PCBWay

```python
pkg = AssemblyPackage.create(
    pcb="board.kicad_pcb",
    schematic="board.kicad_sch",
    manufacturer="pcbway",
)
result = pkg.export("output/pcbway/")
```

### Seeed Fusion

```python
pkg = AssemblyPackage.create(
    pcb="board.kicad_pcb",
    schematic="board.kicad_sch",
    manufacturer="seeed",
)
result = pkg.export("output/seeed/")
```

### OSHPark (PCB only, no assembly)

```python
from kicad_tools.export import GerberExporter

exporter = GerberExporter("board.kicad_pcb")
exporter.export_for_manufacturer("oshpark", "output/oshpark/")
```

## Troubleshooting

### "kicad-cli not found"

Install KiCad 8+ and ensure `kicad-cli` is in your PATH:

```bash
# macOS
export PATH="/Applications/KiCad/KiCad.app/Contents/MacOS:$PATH"

# Linux
export PATH="/usr/bin:$PATH"

# Windows
# Add KiCad bin folder to PATH in System Settings
```

### "Missing LCSC part numbers"

Add LCSC numbers to your schematic symbols:
1. Open KiCad Schematic Editor
2. Select component → Edit Properties
3. Add field: `LCSC` = `C1525` (or appropriate part number)

Find LCSC part numbers at: https://www.lcsc.com

### "CPL rotation is wrong"

JLCPCB's library models do not always share KiCad's 0° orientation, so a part
can land a quarter turn off in the fab's placement preview. Two sources of
correction feed the CPL, and corrections are always **added** to the KiCad
rotation (`(kicad + correction) % 360`):

1. The shipped manufacturer table in `manufacturers/data/jlcpcb_rotations.yaml`
   contains footprint defaults and corrections verified for individual catalog
   parts on their KiCad footprints.
2. A **per-project sidecar**, `cpl_rotations.yaml`, committed next to your
   `.kicad_pcb`. `kct export` and `kct readiness --generate` discover it
   automatically:

```yaml
# cpl_rotations.yaml -- degrees added to the KiCad rotation in the CPL
by_reference:        # one specific placement
  J2: 90
by_lcsc:             # every placement of that LCSC part
  C5156614: 90       # 1x05 pin header
  C5116483: 90       # 1x04 pin header
  C4991872: 270      # SJ-3523-SMT audio jack
```

For each placement, the exporter first checks the project's `by_reference`
and then `by_lcsc`. It next checks the manufacturer's catalog entry for the
part and footprint, then the footprint default. It uses the first matching
offset. The selected BOM part supplies the LCSC number when available. The PCB
footprint's `LCSC` property is the fallback. With `--no-bom`, a JLCPCB export
still reads part assignments from the design, project spec and any existing
BOM selected for merging. To reuse catalog selections from an earlier export
in another directory, pass `--merge-lcsc-from path/to/bom_jlcpcb.csv`.

| JLCPCB part | KiCad footprint | Total offset |
| --- | --- | ---: |
| C51118 (AP2112K-3.3TRG1) and C19829593 (74LVC1G17GV) | SOT-23-5 | 270° |
| C2286 (KT-0603R) and C12624 (KT-0603G) | LED_0603 | 0° |
| C408389 (BAT54S) | SOT-23, three pins | 180° from the footprint default |

Remove any post-export script adjustment for these parts before regenerating
the CPL. For example, a C19829593 placed at 0° in KiCad exports at 270°.
Before ordering, check lead alignment and pin 1 or polarity in JLCPCB's
placement preview. [JLCPCB orientation guidance](https://jlcpcb.com/help/article/pcb-assembly-faqs-part-2)

An invalid sidecar (unknown key, non-numeric degrees, a `by_lcsc` key that is not
`Cnnnn`) fails the CPL step instead of silently shipping an uncorrected file.

`kct readiness` records the result in `output/readiness.json`:

- the sidecar is hashed as a readiness input, so editing, adding or deleting it
  makes the evidence stale and `--verify` fails;
- `cpl_rotations.applied` records the reference, matched key and offset for
  shifted placements and explicit catalog or project matches, including 0°.
  `cpl_rotations.sidecar_sha256` pins the project sidecar;
- `cpl_rotations.unreviewed` lists connectors, ICs, diodes, transistors, LEDs,
  switches, crystals/oscillators and jumpers (reference prefix
  `J`/`U`/`D`/`Q`/`LED`/`SW`/`Y`/`JP`/`X`) that **no** correction matched.
  This is a review list, not a blocker: check each one in the fab's placement
  preview before ordering. `kct export` prints the same list when it writes
  the CPL, and an empty-but-present sidecar is still recorded (path + hash);
- `--verify` re-derives every sidecar-corrected rotation from the board and the
  current sidecar and fails if the retained CPL disagrees. If the re-derivation
  itself cannot run (an unreadable or malformed bundle file, an unexpected
  error), `--verify` reports the skip instead of passing silently, and
  `readiness.json` records the reason under `cpl_rotations.rederivation_skipped`.

The hand-edited-CSV route is not an option: it breaks the manifest checksums.

## Retained recovery copies beside the board

Export sometimes rewrites the source board itself under a verified-bytes
check: refreshing the saved zone fills to match the generated DRC rules,
and the default silk legalisation pass. Each successful checked rewrite
keeps the displaced previous file as a recoverable copy in a sibling
directory named
`.<board>.kicad_pcb.recovery-<UTC timestamp>-<random>/original` (issue
#10056). If KiCad or another editor still had the previous file open and
saves into it after the export published, that save stays recoverable in
the retained copy rather than being lost.

If the exporter rolls back after the repaired board appeared at the live
filename, the recovery directory also contains `provisional`, the file an
editor could have opened during that interval. `withdrawn`, when present,
is the file found at the live name during rollback. It can be another hard
link to `provisional` or a separate file saved by an editor. Compare these
files with the live PCB before discarding a recovery. Close any editors
still writing those versions before cleanup.

Inspect the retained versions with any diff tool:

```bash
diff boards/04-stm32-devboard/04-stm32-devboard.kicad_pcb \
     boards/04-stm32-devboard/.04-stm32-devboard.kicad_pcb.recovery-*/original
```

One copy is kept per rewrite, so the directories accumulate until you
remove them:

```bash
kct clean boards/04-stm32-devboard/04-stm32-devboard.kicad_pro --force
```

`kct clean` lists completed recovery copies in its default dry run and
deletes them with `--force` while the board exists. If the project's PCB
is a symlink, export retains the previous version beside the source board.
Cleanup from the project finds that source's copies when the source is
inside the project directory tree. For a source outside the project,
run cleanup on the source project. The recovery API and cleanup preview
order copies by their marker timestamps, with names breaking ties.

The writer reserves
the `complete` marker before moving the board. The copy becomes eligible
for cleanup once the writer verifies the new board and removes its working
link, `repaired`. A completed rollback renames that link to `provisional`
after restoring the live name. Interrupted writes remain available for manual recovery.

## Next Steps

- **[Query API](query-api.md)** - Advanced filtering for design analysis
- **[Schematic Analysis](schematic-analysis.md)** - Deep dive into schematic parsing

## Offline submission preparation

For exact-byte, locally verified Gerber/BOM/CPL handoffs, see
[Offline assembly submission preparation](submission-preparation.md). This Python
API produces a deterministic plan and expected reference matching list without
supplier access, uploads, approval, or orders. A narrow `refresh_inventory`
increment can observe exact-ID stock through a caller-supplied official adapter,
preserving unknown-vs-zero evidence; the full milestone B provenance/freshness
contract remains blocked on #5033/#5034 (PRs #5115/#5090), so #5142 stays open.

## Inventory provenance for parts and BOMs

A catalog match establishes part identity; it does not prove current orderable
stock. Lookup/search JSON, BOM availability, suggestions and enrichment records
carry `inventory` metadata with `source` (`live`, `offline_catalog`, or
`unknown`), the original `observed_at`, snapshot revision/time when known,
local `read_at`, and `from_cache`. Cache reads and reinsertion preserve the
original observation time. Older cache rows without provenance remain unknown.

`stock_verified` requires a live observation no more than 24 hours old. This
is a screening freshness limit, not a supplier reservation or order guarantee;
refresh inventory before ordering. Offline snapshots never qualify as verified
stock, even when their recorded count exceeds the requested quantity.
Availability reports mark such matches unverified/unknown, while suggestions
and BOM enrichment can still use them to identify parts. Export enrichment
reports retain this provenance and warn when stock remains unverified.

The offline dataset does not guarantee a stock-observation timestamp. Missing
ages remain null; file modification time and download time are not substitutes.
Callers with trusted snapshot metadata can provide `snapshot_revision`,
`snapshot_at`, and `observed_at` to `JlcpartsCatalog` explicitly.
