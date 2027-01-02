# Work Plan

Prioritized roadmap generated from current GitHub label state. Maintained by the Guide triage agent.

*Last updated: 2026-11-28*

---

<!-- guide:plan-body:start -->
_Generated: 2027-01-02T04:36:59Z (snapshot; compare against live labels)_
## Operator Attention: Merge-Risk-Hold Pileup

Judge-approved PRs under a hold (`loom:blocked` or `loom:operator`) — a human merge decision, or the prerequisite shown, is missing.

- **#12022**: chore(loom): resync installed Loom to v0.20.217 *(held: champion merge-risk hold)*

## Very Important

`loom:very-important` (one counts per workspace); every stage takes these first.

- **#12153**: Share pad_copper_layers for F&B.Cu pads so checked via moves cannot short VCC to GND

## Important

`loom:important`; taken before unlabelled work.

- **#12101**: Remove three resistance parsers that misread shunt values: kct placement optimize --thermal ignores 5mR
- **#12104**: Remove two power-rail name matchers from kct sch validate: they miss a GND pin on +1V8 and flag VSS on -5V
- **#12108**: Replace 26 library-name checks for power symbols with the shared one: kct sch reconnect-pin can rename a whole net
- **#12111**: Remove the old via-sliding code from kct fix-drc: it skips hole-to-hole findings and moves unrelated vias *(held)*
- **#12115**: Remove the placement optimizer's own pad rotation code: it scores wires to the wrong pads on boards with rotated parts
- **#12133**: Reuse pad_mask_margin so solder_mask_clearance honors footprint overrides under --strict
- **#12135**: Remove the duplicate LCSC lookup that makes kct cpl-compare report a replacement on an unchanged board
- **#12137**: Use one parser for voltages in net names: kct analyze electrical-rating fails capacitors on EN_12V, kct check skips LEDs on +3V3_A
- **#12138**: Remove two via ring calculations that miss thin inner layers in kct check and kct audit
- **#12144**: Share placement center lookup between export and readiness when the BOM adds a library prefix
- **#12149**: Remove five DNP checks that make kct bom --validate and cost estimates depend on symbol order
- **#12150**: Share the fiducial site search so kct pcb add-fiducials stops placing marks inside board cutouts
- **#12151**: Remove the private PCB parser behind kct reason: it crashes on boards that store nets by name, including 26 of our 47
- **#12154**: Remove the private power-net regex from kct pcb strip: --layers deletes VM, VIN and AGND traces it promises to keep
- **#12155**: Remove six copper layer-type lists that make kct check miss shorts on mixed and jumper layers
- **#12157**: Remove two regex zone scans from kct route: a ground plane drawn as one zone on two layers can get signal traces
- **#12158**: Remove the layer shortcuts that let router cleanup disconnect a trace from a blind via
- **#12159**: Remove the private differential-pair matcher from kct detect-mistakes: it misses three USB3 length errors on board 06
- **#12161**: Remove the single-layer zone check that lets kct fix-vias disconnect GND on multilayer pours
- **#12162**: Remove the private sheet scan from kct export and readiness: KiCad 6 sub-sheets are left out of the project ZIP
- **#12164**: Remove the second connectivity graph from Schematic.validate_power_nets: it reports 100 false power problems on our boards
- **#12165**: Use the shared outline bounds in kct route --placement-feedback: it refuses valid part moves on polygon and round boards
- **#12170**: Share mask expansion between via_at_pad_edge and via relocation to catch a 0.05 mm drill overlap
- **#12171**: Share rotated pad bounds so kct stitch --avoid-pad-overlap stops drilling into neighboring pads
- **#12172**: Remove the board-file rule scan behind kct route-auto: it misses the project minimums, so tracks and vias fail KiCad DRC
- **#12183**: Router cleanup opens a net whose track bends on the second face of a two-sided surface pad
- **#12194**: Use one via span in kct fix-drc so mask repairs respect inner-layer clearances
- **#12197**: Remove the duplicate exposure test that makes silkscreen_over_pad blame an unnamed stencil window
- **#12203**: Remove two clearance filters that let kct pcb move-via --check short a buried via to a through via

## Ready

Human-approved issues (`loom:issue`) ready for implementation — excluding held (`loom:blocked`/`loom:operator`/`loom:frozen`), `loom:building`, and issues with an open linked PR (native admission `OPEN_PR`; listed under Issues with Open PRs).

- **#12144**: Share placement center lookup between export and readiness when the BOM adds a library prefix

## Issues with Open PRs (Not Dispatchable)

`loom:issue` issues an open linked PR already holds — native admission would refuse them (`OPEN_PR`); listed with the PR and its stage, not counted above.

_None._

## In Progress

Issues currently being built (`loom:building`).

- **#12101**: Remove three resistance parsers that misread shunt values: kct placement optimize --thermal ignores 5mR
- **#12104**: Remove two power-rail name matchers from kct sch validate: they miss a GND pin on +1V8 and flag VSS on -5V
- **#12108**: Replace 26 library-name checks for power symbols with the shared one: kct sch reconnect-pin can rename a whole net
- **#12115**: Remove the placement optimizer's own pad rotation code: it scores wires to the wrong pads on boards with rotated parts
- **#12128**: Remove the private bypass-capacitor detector behind kct placement optimize --cluster: it gives one IC every capacitor on a rail
- **#12133**: Reuse pad_mask_margin so solder_mask_clearance honors footprint overrides under --strict
- **#12135**: Remove the duplicate LCSC lookup that makes kct cpl-compare report a replacement on an unchanged board
- **#12137**: Use one parser for voltages in net names: kct analyze electrical-rating fails capacitors on EN_12V, kct check skips LEDs on +3V3_A
- **#12138**: Remove two via ring calculations that miss thin inner layers in kct check and kct audit
- **#12149**: Remove five DNP checks that make kct bom --validate and cost estimates depend on symbol order
- **#12150**: Share the fiducial site search so kct pcb add-fiducials stops placing marks inside board cutouts
- **#12151**: Remove the private PCB parser behind kct reason: it crashes on boards that store nets by name, including 26 of our 47
- **#12153**: Share pad_copper_layers for F&B.Cu pads so checked via moves cannot short VCC to GND
- **#12154**: Remove the private power-net regex from kct pcb strip: --layers deletes VM, VIN and AGND traces it promises to keep
- **#12155**: Remove six copper layer-type lists that make kct check miss shorts on mixed and jumper layers
- **#12156**: Remove the private outline scan from kct pcb center-on-sheet: it measures a 50 mm round board as 25 x 0 mm
- **#12157**: Remove two regex zone scans from kct route: a ground plane drawn as one zone on two layers can get signal traces
- **#12158**: Remove the layer shortcuts that let router cleanup disconnect a trace from a blind via
- **#12159**: Remove the private differential-pair matcher from kct detect-mistakes: it misses three USB3 length errors on board 06
- **#12161**: Remove the single-layer zone check that lets kct fix-vias disconnect GND on multilayer pours
- **#12162**: Remove the private sheet scan from kct export and readiness: KiCad 6 sub-sheets are left out of the project ZIP
- **#12164**: Remove the second connectivity graph from Schematic.validate_power_nets: it reports 100 false power problems on our boards
- **#12165**: Use the shared outline bounds in kct route --placement-feedback: it refuses valid part moves on polygon and round boards
- **#12170**: Share mask expansion between via_at_pad_edge and via relocation to catch a 0.05 mm drill overlap
- **#12171**: Share rotated pad bounds so kct stitch --avoid-pad-overlap stops drilling into neighboring pads
- **#12172**: Remove the board-file rule scan behind kct route-auto: it misses the project minimums, so tracks and vias fail KiCad DRC
- **#12173**: Remove repeated graph searches from the redundant copper rule in kct check
- **#12183**: Router cleanup opens a net whose track bends on the second face of a two-sided surface pad
- **#12190**: kct pcb center-on-sheet moves a board 0.05 mm on every run when its centre is half a grid step off
- **#12195**: validate_power_nets reports undriven power pins on units that do not carry them
- **#12196**: extract_netlist leaves a wire off the net when a label sits where two wires cross

## PRs Awaiting Review

PRs waiting on Judge (`loom:review-requested`).

- **#12121**: fix(sch): read rail names in kct sch validate with the shared classifier
- **#12129**: fix(optim): read shunt values with the shared resistance parser
- **#12148**: fix(sch): recognise power symbols from any library in kct sch commands
- **#12167**: fix: score placement wires at the pads KiCad gives rotated parts
- **#12174**: fix(validate): honor footprint solder mask margins in manufacturer checks
- **#12178**: fix(explain): check each differential pair independently in detect-mistakes
- **#12191**: fix: measure round boards and footprint outlines at full size in kct pcb center-on-sheet
- **#12192**: fix(export): resolve the CPL's footprint LCSC fallback with the BOM's alias rule
- **#12198**: fix(schematic): validate power nets on the netlist's connectivity
- **#12199**: fix(reason): read and edit boards through the shared PCB model
- **#12202**: perf(drc): label redundant-copper runs once instead of searching per node
- **#12205**: fix(schematic): check power pins only on the unit that carries them
- **#12206**: fix(router): keep a track on the second face of a two-sided surface pad
- **#12207**: fix: measure polygon, round and arc outlines correctly in kct route --placement-feedback
- **#12208**: fix(pcb): keep center-on-sheet stable at half-grid offsets
- **#12210**: fix(check): count mixed and jumper layers as copper in every layer reader
- **#12211**: fix(stitch): size same-net pad boxes from the pad's own angle
- **#12212**: fix(schematic): join every wire under a label in the netlist graph

## Approved (Awaiting Merge)

PRs that passed review (`loom:pr`); unmarked PRs are queued for Champion auto-merge, PRs marked `*(held …)*` are not (the hold decides), and PRs marked `*(draft: not queued)*` are drafts the Champion queue skips.

- **#12022**: chore(loom): resync installed Loom to v0.20.217 *(held: champion merge-risk hold)*
- **#12184**: fix(router,check): stop fold-back cleanup disconnecting a track from a blind via — closes #12158
- **#12186**: fix(drc): measure via rings on every layer the barrel crosses — closes #12138
- **#12187**: fix(pcb): keep supply rails in kct pcb strip --layers with the shared rail-name rules — closes #12154
- **#12189**: fix(bom): drop DNP parts one by one in validation, cost estimates and suggestions — closes #12149

## Proposed

Issues carrying `loom:curated`.

- **#7487**: Re-rule or remove board 03 usb_geometry via-in-pad window exception by 2027-10-19 (#7457 / #7084 Q10) *(curated)* *(held)*
- **#8486**: Reduce repeated full-budget reroutes of six narrow nets on the 97-net board *(curated)* *(held)*
- **#8943**: Record JLCDFM silkscreen line-width selection criterion and per-item rows (residue of #8844) *(curated)* *(held)*
- **#11450**: ci-image.yml cannot publish an image for a new KiCad pin before the bump PR merges (stage-2 base-digest check makes pin-bump PRs red until it exists) *(curated)* *(held)*
- **#12183**: Router cleanup opens a net whose track bends on the second face of a two-sided surface pad *(curated)*
- **#12190**: kct pcb center-on-sheet moves a board 0.05 mm on every run when its centre is half a grid step off *(curated)*
- **#12195**: validate_power_nets reports undriven power pins on units that do not carry them *(curated)*
- **#12196**: extract_netlist leaves a wire off the net when a label sits where two wires cross *(curated)*

## Proposed (Architect / Hermit)

- **#12038**: Remove the unused C++ placement cost evaluator, which ignores part rotation *(hermit)* *(held)*
- **#12042**: Retire the test-only strict branch in NetStatusAnalyzer and test the shared copper graph *(hermit)* *(held)*
- **#12050**: Remove redundant per-pin graph searches from kct sch pin-map and connections *(hermit)* *(held)*
- **#12068**: Remove the uncalled PredictiveAnalyzer, which lost its only caller with the MCP server and misplaces pins *(hermit)* *(held)*
- **#12099**: Remove the two unused RoutingCache tiers, one of which can replay a route through another net *(hermit)* *(held)*
- **#12111**: Remove the old via-sliding code from kct fix-drc: it skips hole-to-hole findings and moves unrelated vias *(hermit)* *(held)*
- **#12122**: Remove the unused kicad_tools.design package: it reports success while stacking parts on top of each other *(hermit)* *(held)*
- **#12166**: Remove the unreachable interactive HTML report: it always says "No DRC violations found" and draws every pad in the wrong place *(hermit)* *(held)*
- **#12194**: Use one via span in kct fix-drc so mask repairs respect inner-layer clearances *(hermit)*
- **#12197**: Remove the duplicate exposure test that makes silkscreen_over_pad blame an unnamed stencil window *(hermit)*
- **#12200**: Remove the unused multi-fidelity placement evaluator: its global-route level reports 0% routable for every placement *(hermit)*
- **#12203**: Remove two clearance filters that let kct pcb move-via --check short a buried via to a through via *(hermit)*
- **#12204**: Remove the superseded midpoint-only pad waiver helpers from lattice routing *(hermit)*
- **#12209**: Remove unused export helpers _plan_lines and _token_text *(hermit)*
- **#12213**: Remove the uncalled kicad_tools.patterns package: PatternValidator.validate() reports PASSED after checking zero rules *(hermit)*
- **#12214**: Remove the retired circular contour builder from the sparse router *(hermit)*
- **#12215**: Retire the one-time footprint path remapper left over from the #6076 UUID migration *(hermit)*
- **#12216**: Remove the uncalled placement priors module: schematic_proximity_prior stacks every connected part on one point *(hermit)*

## Epics

- **#4431**: route: per-net scalar clearance cannot express HV isolation — need class-pair (net-class × net-class) clearance rules in the router; both workarounds proven inadequate on a mains board
- **#5952**: Epic: Harness-neutral kicad-tools (Claude Code, Codex CLI, opencode)
- **#8838**: Epic: fab DFM parity - a board that passes kct check --mfr jlcpcb must pass JLCPCB's DFM tool

## Backlog Balance

| Bucket | Count |
|------|-------|
| Operator merge-risk holds | 1 |
| Very important | 1 |
| Important | 29 |
| Ready (`loom:issue`, net of holds/building/open-linked-PRs) | 1 |
| In Progress (`loom:building`) | 31 |
| Held, no other bucket | 8 |
| PRs awaiting review | 18 |
| Approved PRs awaiting merge | 5 |
| Curated | 8 |
| Architect / Hermit proposals | 18 |
| Active epics | 3 |
<!-- guide:plan-body:end -->

## Release History (static archive)

_Historical release notes below this point are a static archive, not regenerated by Guide — see WORK_LOG.md for the current chronological record of merged PRs and closed issues._

| Release | Highlights |
|---------|-----------|
| **v0.20.0** (2026-08-06) | `kct route --complete` completion pass, route-time HV-isolation enforcement in every engine, `.kct_waivers.json` waiver mechanism, `net-status` strict-by-default, KiCad-10 net-dialect / export-manifest / LVS-identity correctness sweep; shipped as a 13-PR train through a GitHub Actions outage |
| **v0.19.0** (2026-07-20) | HV-isolation design loop (`kct creepage --voltage-map`, `zones hv-keepout`, HV-aware placement, `/kct:hv-isolation-loop` skill) + via-in-pad manufacturability (`kct fix-vias` off-pad relocation), `analyze electrical-rating`, `--emit-dru`/`--emit-drc-constraints` rule-identity sidecars |
| **v0.18.0** (2026-07-20) | HV / analog manufacturing gates — `kct creepage` (surface-path creepage audit vs IEC 60664-1/62368-1) and `kct analyze current-sense` (analog layout lint). Plus real `--nets` route filter, `pcb reinforce` multi-branch anchoring, `route --layers auto` inner-layer advisory |
| **v0.17.0** (2026-07-17) | Experimental alternative routing substrate — adaptive octilinear **lattice** engine + constrained-Delaunay **navmesh/mesh** engine, both default-OFF; routes large mixed-pitch boards the grid can't fit in memory |
| **v0.16.0** (2026-07-15) | Region-bounded routing, ampacity-aware net-class min-width + DRC (IPC-2221), copper dedupe, `pcb reinforce` anchor-PTH rows, `net-status --strict` real-geometry connectivity, off-board preflight |
| **v0.15.0** (2026-07-13) | Router feasibility certificates + constructive escape ordering, coupled diff-pair corridor attractors + C++ joint-state A\* port, copper-LVS gates across boards 01–07, LCSC/EasyEDA + cross-library 3D model resolver tiers |
| **v0.14.0** (2026-06-16) | Demo gallery website (kicad-tools.org), zone-fill foreign-pad clearance fix, PCB `page_fit`, oblique 3D + 2D-SVG renders, gallery LVS status, ERC/LVS/Manifest meta sub-checks for `kct check` |

**LVS Soundness Epic — COMPLETE (2026-06-17).** Independent copper-LVS soundness epic (motivated by #3742), shipped via a `/loom:sweep` run processing 16 PRs: gate + extractor hardening (independent copper-extracted LVS gate, label-free pour extraction, per-zone pour-pad bonding, foreign-net track-segment carve, layer-aware segment chaining), fleet rollout across boards 00–07, and real defects the gate surfaced and fixed on boards 02/03/04 that DRC had missed.
