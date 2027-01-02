# Work Plan

Prioritized roadmap generated from current GitHub label state. Maintained by the Guide triage agent.

*Last updated: 2026-11-28*

---

<!-- guide:plan-body:start -->
_Generated: 2027-01-02T06:14:00Z (snapshot; compare against live labels)_

## Very Important

- **#12203**: Remove two clearance filters that let kct pcb move-via --check short a buried via to a through via

## Important

- **#12101**: Remove three resistance parsers that misread shunt values: kct placement optimize --thermal ignores 5mR
- **#12104**: Remove two power-rail name matchers from kct sch validate: they miss a GND pin on +1V8 and flag VSS on -5V
- **#12108**: Replace 26 library-name checks for power symbols with the shared one: kct sch reconnect-pin can rename a whole net
- **#12111**: Remove the old via-sliding code from kct fix-drc: it skips hole-to-hole findings and moves unrelated vias
- **#12137**: Use one parser for voltages in net names: kct analyze electrical-rating fails capacitors on EN_12V, kct check skips LEDs on +3V3_A
- **#12150**: Share the fiducial site search so kct pcb add-fiducials stops placing marks inside board cutouts
- **#12151**: Remove the private PCB parser behind kct reason: it crashes on boards that store nets by name, including 26 of our 47
- **#12159**: Remove the private differential-pair matcher from kct detect-mistakes: it misses three USB3 length errors on board 06
- **#12162**: Remove the private sheet scan from kct export and readiness: KiCad 6 sub-sheets are left out of the project ZIP
- **#12164**: Remove the second connectivity graph from Schematic.validate_power_nets: it reports 100 false power problems on our boards
- **#12171**: Share rotated pad bounds so kct stitch --avoid-pad-overlap stops drilling into neighboring pads
- **#12194**: Use one via span in kct fix-drc so mask repairs respect inner-layer clearances
- **#12197**: Remove the duplicate exposure test that makes silkscreen_over_pad blame an unnamed stencil window
- **#12226**: Share placed-unit pin lookup in kct sch validate to fix a wrong wire-stub target and a missed orphan label
- **#12228**: Share native netlist export so kct netlist can recover from an empty KiCad output
- **#12238**: Share DFM table resolution so fix-drc uses the same via warning band as check
- **#12242**: fix(route-auto): a raised hole minimum can produce a via with no copper ring

## Ready

_None._

## In Progress

- **#12101**: Remove three resistance parsers that misread shunt values: kct placement optimize --thermal ignores 5mR
- **#12104**: Remove two power-rail name matchers from kct sch validate: they miss a GND pin on +1V8 and flag VSS on -5V
- **#12108**: Replace 26 library-name checks for power symbols with the shared one: kct sch reconnect-pin can rename a whole net
- **#12128**: Remove the private bypass-capacitor detector behind kct placement optimize --cluster: it gives one IC every capacitor on a rail
- **#12137**: Use one parser for voltages in net names: kct analyze electrical-rating fails capacitors on EN_12V, kct check skips LEDs on +3V3_A
- **#12150**: Share the fiducial site search so kct pcb add-fiducials stops placing marks inside board cutouts
- **#12151**: Remove the private PCB parser behind kct reason: it crashes on boards that store nets by name, including 26 of our 47
- **#12159**: Remove the private differential-pair matcher from kct detect-mistakes: it misses three USB3 length errors on board 06
- **#12162**: Remove the private sheet scan from kct export and readiness: KiCad 6 sub-sheets are left out of the project ZIP
- **#12164**: Remove the second connectivity graph from Schematic.validate_power_nets: it reports 100 false power problems on our boards
- **#12171**: Share rotated pad bounds so kct stitch --avoid-pad-overlap stops drilling into neighboring pads
- **#12194**: Use one via span in kct fix-drc so mask repairs respect inner-layer clearances
- **#12197**: Remove the duplicate exposure test that makes silkscreen_over_pad blame an unnamed stencil window
- **#12203**: Remove two clearance filters that let kct pcb move-via --check short a buried via to a through via
- **#12204**: Remove the superseded midpoint-only pad waiver helpers from lattice routing
- **#12209**: Remove unused export helpers _plan_lines and _token_text
- **#12214**: Remove the retired circular contour builder from the sparse router
- **#12220**: Share the footprint coordinate transform between silkscreen and courtyard checks
- **#12226**: Share placed-unit pin lookup in kct sch validate to fix a wrong wire-stub target and a missed orphan label
- **#12228**: Share native netlist export so kct netlist can recover from an empty KiCad output
- **#12229**: Remove the uncalled _offboard_preflight gate left behind in kct route by #5413
- **#12233**: Skip unused copper outlines for tented fan-out vias in THT/SMD spacing
- **#12235**: Remove the test-only reinforcement anchor sampler and assert placed coordinates
- **#12236**: test flake: test_python_single_call_honors_deadline fails on Test (bulk 4/4)
- **#12238**: Share DFM table resolution so fix-drc uses the same via warning band as check
- **#12242**: fix(route-auto): a raised hole minimum can produce a via with no copper ring

## Blocked

- **#5539**: Champion: Merge-Risk Hold Digest
- **#7487**: Re-rule or remove board 03 usb_geometry via-in-pad window exception by 2027-10-19 (#7457 / #7084 Q10)
- **#8033**: Verify oracle pairwise HV clearance on the current Softstart rev-D controller
- **#11450**: ci-image.yml cannot publish an image for a new KiCad pin before the bump PR merges (stage-2 base-digest check makes pin-bump PRs red until it exists)
- **#11637**: site: adopt TypeScript 7 once @astrojs/check accepts it (carries Dependabot PR #7453)

## Proposed

- **#12038**: Remove the unused C++ placement cost evaluator, which ignores part rotation
- **#12042**: Retire the test-only strict branch in NetStatusAnalyzer and test the shared copper graph
- **#12050**: Remove redundant per-pin graph searches from kct sch pin-map and connections
- **#12068**: Remove the uncalled PredictiveAnalyzer, which lost its only caller with the MCP server and misplaces pins
- **#12099**: Remove the two unused RoutingCache tiers, one of which can replay a route through another net
- **#12111**: Remove the old via-sliding code from kct fix-drc: it skips hole-to-hole findings and moves unrelated vias
- **#12122**: Remove the unused kicad_tools.design package: it reports success while stacking parts on top of each other
- **#12166**: Remove the unreachable interactive HTML report: it always says "No DRC violations found" and draws every pad in the wrong place
- **#12200**: Remove the unused multi-fidelity placement evaluator: its global-route level reports 0% routable for every placement
- **#12213**: Remove the uncalled kicad_tools.patterns package: PatternValidator.validate() reports PASSED after checking zero rules
- **#12215**: Retire the one-time footprint path remapper left over from the #6076 UUID migration
- **#12216**: Remove the uncalled placement priors module: schematic_proximity_prior stacks every connected part on one point
- **#12217**: Remove the block-aware routing path: no command reaches it, and BlockRouter routes straight through board obstacles
- **#12221**: Remove the uncalled recovery PatternMatcher: it calls connector CN1 a bypass capacitor with confidence 1.0
- **#12224**: Remove the never-wired placement visualization module, whose layout plot draws the board upside down
- **#12225**: Remove the test-only RNG-based zone UUID factory
- **#12227**: Remove PCBEditor.validate_placement(), a stub that passes every board, and the uncalled generate_routing_script()
- **#12231**: Remove the uncalled physics guidance in DiagnosisEngine: it recommends routing 50 ohm on an inner layer a 2-layer board lacks
- **#12232**: Remove the unread ProgressContext: the README example routes with it and the progress callback is never called
- **#12234**: Remove seven uncalled Schematic wiring helpers: wire_ldo raises on the AMS1117 regulator
- **#12237**: Remove the uncalled TimingAnalyzer: its length-matching check passes 162 ps of skew against a 100 ps budget
- **#12239**: Remove the uncalled pin-map module: it reports a 100% match for STEP to GND and SDA to RESET
- **#12240**: Remove the uncalled apply_manufacturer_rules() writer, which leaves Default netclass clearance at 0.15 mm under a 0.1016 mm profile
- **#12241**: Remove the uncalled Autorouter.route_with_adaptive_grid(), an older copy of the adaptive path kct route runs
- **#12244**: Remove three uncalled symbol helpers: create_replacement_symbol emits all units' pins for a unit-2 instance
- **#12245**: Remove the uncalled PCB collision-placement API: place_footprint_safe() reports success 450 mm off a 50 mm board
- **#12247**: Remove the unused ConstraintManager locking layer: a FULL-locked part moves 20 mm with no lock violation
- **#12248**: Remove the optimizer’s unused total-only DRC wrapper
- **#12251**: Remove the uncalled PlacementFixer.verify_fixes(): an empty fix list is reported as creating every existing conflict
- **#12253**: Share pad mask geometry so a closed opening cannot block a pour stitch
- **#12257**: Remove the unused part composition model: its parametric search misses inherited values and to_composed() gives a 48-pin MCU two pins
- **#12259**: Remove the uncalled footprint DSL parser: soic8_w7.5mm silently returns the 3.9 mm narrow-body footprint
- **#12260**: Remove unused crystal pin matcher from placement clustering
- **#12264**: Remove the two uncalled RoutingOptimizer searches: one single-pad net makes optimize_via_cost report every via cost as failed

## Epics

- **#4431**: route: per-net scalar clearance cannot express HV isolation — need class-pair (net-class × net-class) clearance rules in the router; both workarounds proven inadequate on a mains board
- **#5952**: Epic: Harness-neutral kicad-tools (Claude Code, Codex CLI, opencode)
- **#8838**: Epic: fab DFM parity - a board that passes kct check --mfr jlcpcb must pass JLCPCB's DFM tool

## Review Requested PRs

- **#12121**: fix(sch): read rail names in kct sch validate with the shared classifier
- **#12129**: fix(optim): read shunt values with the shared resistance parser
- **#12178**: fix(explain): check each differential pair independently in detect-mistakes
- **#12188**: fix(export): follow KiCad 6 sub-sheets in the export and readiness walker
- **#12198**: fix(schematic): validate power nets on the netlist's connectivity
- **#12199**: fix(reason): read and edit boards through the shared PCB model
- **#12201**: fix(pcb): keep kct pcb add-fiducials sites off board cutouts
- **#12246**: fix: read voltages in net names with one parser for analyze electrical-rating and the kct check LED rule
- **#12249**: refactor(router): remove the unused circular contour helper
- **#12250**: refactor(pcb): remove the test-only reinforcement anchor sampler
- **#12252**: fix(sch): check only the placed unit's pins in wire-stub and orphan-label rules
- **#12254**: fix(validate): require exposed copper before silkscreen_over_pad names a pad
- **#12255**: perf(validate): skip unused via outlines in THT/SMD spacing
- **#12256**: fix(fix-drc): check every layer a via crosses in mask repairs
- **#12258**: refactor(export): remove unused _plan_lines and _token_text helpers
- **#12261**: refactor: remove superseded midpoint-only pad waiver helpers from lattice routing
- **#12262**: refactor(route): remove the unused off-board preflight
- **#12263**: fix(netlist): recover from empty KiCad exports before parsing
- **#12265**: refactor: share the footprint transform between silkscreen and courtyard checks

## Changes Requested PRs

- **#12148**: fix(sch): recognise power symbols from any library in kct sch commands
- **#12185**: fix: cluster bypass capacitors with the IC the shared pairing gives them
- **#12211**: fix(stitch): size same-net pad boxes from the pad's own angle

## Approved PRs

- **#12022**: chore(loom): resync installed Loom to v0.20.217
- **#12243**: test: check Python A* deadline stop on a controlled clock

## Blocked PRs

- **#7453**: build(deps-dev): bump typescript from 6.0.3 to 7.0.2 in /site
- **#12022**: chore(loom): resync installed Loom to v0.20.217

## Backlog Balance

Priority and workflow counts overlap.

| Bucket | Count |
|---|---:|
| Very Important | 1 |
| Important | 17 |
| Ready | 0 |
| In Progress | 26 |
| Blocked | 5 |
| Proposed | 34 |
| Epics | 3 |
| Review Requested PRs | 19 |
| Changes Requested PRs | 3 |
| Approved PRs | 2 |
| Blocked PRs | 2 |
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
