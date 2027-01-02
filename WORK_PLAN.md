# Work Plan

Prioritized roadmap generated from current GitHub label state. Maintained by the Guide triage agent.

*Last updated: 2026-11-28*

---

<!-- guide:plan-body:start -->
_Generated: 2027-01-02T17:35:34Z (snapshot; compare against live labels)_
## Operator Attention: Merge-Risk-Hold Pileup

Judge-approved PRs under a hold (`loom:blocked` or `loom:operator`) — a human merge decision, or the prerequisite shown, is missing.

- **#12022**: chore(loom): resync installed Loom to v0.20.217 *(held: champion merge-risk hold)*

## Very Important

`loom:very-important` (one counts per workspace); every stage takes these first.

_None._

## Important

`loom:important`; taken before unlabelled work.

- **#12111**: Remove the old via-sliding code from kct fix-drc: it skips hole-to-hole findings and moves unrelated vias *(held)*
- **#12432**: Main verification CI is red

## Ready

Human-approved issues (`loom:issue`) ready for implementation — excluding held (`loom:blocked`/`loom:operator`/`loom:frozen`), `loom:building`, and issues with an open linked PR (native admission `OPEN_PR`; listed under Issues with Open PRs).

_None._

## Issues with Open PRs (Not Dispatchable)

`loom:issue` issues an open linked PR already holds — native admission would refuse them (`OPEN_PR`); listed with the PR and its stage, not counted above.

_None._

## In Progress

Issues currently being built (`loom:building`).

- **#12429**: Share the PCB track and via net-reference builder across schema and S-expression writes
- **#12430**: Remove the uncalled escape_endpoint_copper_extent(): it still reports copper for a stub that is on another net or never touches the pad
- **#12432**: Main verification CI is red
- **#12434**: Remove the uncalled classify_from_pin_type(): it returns POWER for the ground and switch-node cases classify_net() handles

## PRs Awaiting Review

PRs waiting on Judge (`loom:review-requested`).

- **#12435**: refactor: remove the uncalled classify_from_pin_type()
- **#12436**: refactor: share the PCB net-reference builder across schema and S-expression writes
- **#12437**: refactor(router): remove uncalled escape_endpoint_copper_extent()

## Approved (Awaiting Merge)

PRs that passed review (`loom:pr`); unmarked PRs are queued for Champion auto-merge, PRs marked `*(held …)*` are not (the hold decides), and PRs marked `*(draft: not queued)*` are drafts the Champion queue skips.

- **#12022**: chore(loom): resync installed Loom to v0.20.217 *(held: champion merge-risk hold)*
- **#12433**: test: give three extended-tier tests time limits that fit a slow runner — closes #12432

## Proposed

Issues carrying `loom:curated`.

- **#7487**: Re-rule or remove board 03 usb_geometry via-in-pad window exception by 2027-10-19 (#7457 / #7084 Q10) *(curated)* *(held)*
- **#8486**: Reduce repeated full-budget reroutes of six narrow nets on the 97-net board *(curated)* *(held)*
- **#8943**: Record JLCDFM silkscreen line-width selection criterion and per-item rows (residue of #8844) *(curated)* *(held)*
- **#11450**: ci-image.yml cannot publish an image for a new KiCad pin before the bump PR merges (stage-2 base-digest check makes pin-bump PRs red until it exists) *(curated)* *(held)*
- **#12432**: Main verification CI is red *(curated)*

## Proposed (Architect / Hermit)

- **#12038**: Remove the unused C++ placement cost evaluator, which ignores part rotation *(hermit)* *(held)*
- **#12042**: Retire the test-only strict branch in NetStatusAnalyzer and test the shared copper graph *(hermit)* *(held)*
- **#12050**: Remove redundant per-pin graph searches from kct sch pin-map and connections *(hermit)* *(held)*
- **#12068**: Remove the uncalled PredictiveAnalyzer, which lost its only caller with the MCP server and misplaces pins *(hermit)* *(held)*
- **#12099**: Remove the two unused RoutingCache tiers, one of which can replay a route through another net *(hermit)* *(held)*
- **#12111**: Remove the old via-sliding code from kct fix-drc: it skips hole-to-hole findings and moves unrelated vias *(hermit)* *(held)*
- **#12122**: Remove the unused kicad_tools.design package: it reports success while stacking parts on top of each other *(hermit)* *(held)*
- **#12166**: Remove the unreachable interactive HTML report: it always says "No DRC violations found" and draws every pad in the wrong place *(hermit)* *(held)*
- **#12200**: Remove the unused multi-fidelity placement evaluator: its global-route level reports 0% routable for every placement *(hermit)* *(held)*
- **#12213**: Remove the uncalled kicad_tools.patterns package: PatternValidator.validate() reports PASSED after checking zero rules *(hermit)* *(held)*
- **#12215**: Retire the one-time footprint path remapper left over from the #6076 UUID migration *(hermit)* *(held)*
- **#12216**: Remove the uncalled placement priors module: schematic_proximity_prior stacks every connected part on one point *(hermit)* *(held)*
- **#12217**: Remove the block-aware routing path: no command reaches it, and BlockRouter routes straight through board obstacles *(hermit)* *(held)*
- **#12221**: Remove the uncalled recovery PatternMatcher: it calls connector CN1 a bypass capacitor with confidence 1.0 *(hermit)* *(held)*
- **#12224**: Remove the never-wired placement visualization module, whose layout plot draws the board upside down *(hermit)* *(held)*
- **#12225**: Remove the test-only RNG-based zone UUID factory *(hermit)* *(held)*
- **#12227**: Remove PCBEditor.validate_placement(), a stub that passes every board, and the uncalled generate_routing_script() *(hermit)* *(held)*
- **#12231**: Remove the uncalled physics guidance in DiagnosisEngine: it recommends routing 50 ohm on an inner layer a 2-layer board lacks *(hermit)* *(held)*
- **#12232**: Remove the unread ProgressContext: the README example routes with it and the progress callback is never called *(hermit)* *(held)*
- **#12234**: Remove seven uncalled Schematic wiring helpers: wire_ldo raises on the AMS1117 regulator *(hermit)* *(held)*
- **#12237**: Remove the uncalled TimingAnalyzer: its length-matching check passes 162 ps of skew against a 100 ps budget *(hermit)* *(held)*
- **#12239**: Remove the uncalled pin-map module: it reports a 100% match for STEP to GND and SDA to RESET *(hermit)* *(held)*
- **#12240**: Remove the uncalled apply_manufacturer_rules() writer, which leaves Default netclass clearance at 0.15 mm under a 0.1016 mm profile *(hermit)* *(held)*
- **#12241**: Remove the uncalled Autorouter.route_with_adaptive_grid(), an older copy of the adaptive path kct route runs *(hermit)* *(held)*
- **#12244**: Remove three uncalled symbol helpers: create_replacement_symbol emits all units' pins for a unit-2 instance *(hermit)* *(held)*
- **#12245**: Remove the uncalled PCB collision-placement API: place_footprint_safe() reports success 450 mm off a 50 mm board *(hermit)* *(held)*
- **#12247**: Remove the unused ConstraintManager locking layer: a FULL-locked part moves 20 mm with no lock violation *(hermit)* *(held)*
- **#12248**: Remove the optimizer’s unused total-only DRC wrapper *(hermit)* *(held)*
- **#12257**: Remove the unused part composition model: its parametric search misses inherited values and to_composed() gives a 48-pin MCU two pins *(hermit)* *(held)*
- **#12259**: Remove the uncalled footprint DSL parser: soic8_w7.5mm silently returns the 3.9 mm narrow-body footprint *(hermit)* *(held)*
- **#12260**: Remove unused crystal pin matcher from placement clustering *(hermit)* *(held)*
- **#12264**: Remove the two uncalled RoutingOptimizer searches: one single-pad net makes optimize_via_cost report every via cost as failed *(hermit)* *(held)*
- **#12268**: Remove test-only boolean clearance wrappers from match-group tuning *(hermit)* *(held)*
- **#12269**: Remove the uncalled alignment-constraint layer: a GRID constraint naming R1 also moves U1 *(hermit)* *(held)*
- **#12270**: Remove the uncalled benchmark board generators: the default BGA breakout has 63 pairs of shorted pads *(hermit)* *(held)*
- **#12274**: Remove the copper LVS fallback that masks a GND open and a GND–SIG short *(hermit)* *(held)*
- **#12275**: Remove the never-run router zone-fill layer: Autorouter.get_zone_statistics() always reports zero zones *(hermit)* *(held)*
- **#12276**: Drop the unused workflow argument from the placement optimization summary *(hermit)* *(held)*
- **#12287**: Remove the uncalled legacy sort_chain_segments() left behind by the #2389 junction fix *(hermit)* *(held)*
- **#12288**: Remove the never-called Shapely boundary-violation check: placement scoring never sees a non-rectangular outline through it *(hermit)* *(held)*
- **#12289**: Share the allowlist loader, routed-PCB lookup and pour audit copied across the DRC gate scripts *(hermit)* *(held)*
- **#12290**: Remove the Octopart datasheet source: its search URL returns 404, and the failure is reported as no results *(hermit)* *(held)*
- **#12293**: Remove the placement GPU force kernel: from the 50th component its repulsion is 100x the Python result *(hermit)* *(held)*
- **#12295**: Remove the uncalled SymbolRegistry.search_by_keyword(): searching "passive" returns logic gates and analog switches *(hermit)* *(held)*
- **#12298**: Remove the unread ZoneRules settings: DesignRules accepts thermal, island and zone-cost values that change nothing *(hermit)* *(held)*
- **#12308**: Remove the uncalled find_differential_partner(): it names STEN as the differential partner of STEP *(hermit)* *(held)*
- **#12316**: Remove the uncalled compute_per_footprint_ratsnest(): it misses a 99 mm airwire between two pin pairs *(hermit)* *(held)*
- **#12319**: Remove the uncalled ImpedanceRule.get_layer_impedances(): on a 2-layer board it reports impedances for In1.Cu and In2.Cu *(hermit)* *(held)*
- **#12320**: Remove the uncalled broadside_coupled_stripline(): it returns a differential impedance for F.Cu and B.Cu with two copper layers between them *(hermit)* *(held)*
- **#12321**: Remove the uncalled DatasheetParser.parse_all() and extract_pins_dataframe() convenience wrappers *(hermit)* *(held)*
- **#12322**: Call find_schematic directly in the pipeline and retire the unused project argument *(hermit)* *(held)*
- **#12323**: Remove the uncalled generate_netclass_setup(): KiCad 10 cannot load a board containing its output *(hermit)* *(held)*
- **#12326**: Remove kct ipc: it sends JSON to KiCad's Protobuf-only API, so no request can be decoded *(hermit)* *(held)*
- **#12329**: Remove the uncalled LCSCAvailabilityChecker.check_items(), a second copy of the check_bom() availability loop *(hermit)* *(held)*
- **#12331**: Remove the uncalled route_all_tuned() and router/tuning.py: trials keep earlier trials' copper, so tuning adds vias *(hermit)* *(held)*
- **#12332**: Remove the route-auto via_resolution strategy: the orchestrator never has a routing grid, so it only falls back to global *(hermit)* *(held)*
- **#12335**: Remove three uncalled C++ placement cost wrappers (compute_*_cpp) left beside BatchCostEvaluatorWrapper *(hermit)* *(held)*
- **#12336**: Remove the uncalled Schematic.snap_all_to_grid(): it leaves labels behind, disconnecting nets *(hermit)* *(held)*
- **#12337**: Remove the never-fed KiCad-group diff-pair source: KiCad rejects the diff_pair_template block its parser reads *(hermit)* *(held)*
- **#12338**: Share the five identical geometry primitives in lattice routing and pair planning *(hermit)* *(held)*
- **#12341**: Remove the uncalled ManufacturingCostEstimator.estimate_pcb(): the audit command it was written for now calls estimate() *(hermit)* *(held)*
- **#12342**: Remove the uncalled PCBReasoningAgent.run_drc_check(): it drops the project rules and reports 867 violations on a board with none *(hermit)* *(held)*
- **#12343**: Remove the coupled-router import from match-group tuning by sharing the segment prefilter *(hermit)* *(held)*
- **#12344**: Remove the unwired block-aware placement vector: at 90 degrees it turns block members opposite to their pads *(hermit)* *(held)*
- **#12346**: Remove the uncalled cpwg_geometry_for_impedance(): asked for 90 ohm at 0.2 mm width, it returns 72.7 ohm geometry *(hermit)* *(held)*
- **#12355**: Pass one strict board analysis through the CI net-status gate *(hermit)* *(held)*
- **#12367**: Remove the never-raised GridSafetyError: catching it does nothing, because kct route prints its own refusal instead *(hermit)* *(held)*
- **#12370**: Remove the uncalled PlacementSIAnalyzer.get_impedance_for_net() and get_width_for_impedance(): the first ignores the net and answers 136 ohm for a net that does not exist *(hermit)* *(held)*
- **#12372**: Remove the uncalled TransmissionLine.differential_microstrip(): on an inner layer it reports 122 ohm where the stripline model gives 94 ohm *(hermit)* *(held)*
- **#12378**: Remove the uncalled PlacementFeedbackLoop.analyze_placement_impact(): it only copies strategy fields, yet refuses without a board it never reads *(hermit)* *(held)*
- **#12380**: Remove the test-only schematic wire overlap wrapper and assert the bounds used by junction gating *(hermit)* *(held)*
- **#12381**: Remove kct route --bus-mode and --bus-spacing: all three modes and every spacing produce identical copper *(hermit)* *(held)*
- **#12384**: Remove the never-enabled detect_via_conflicts pass in merge_routes_into_pcb(): it deletes a via and leaves its net open *(hermit)* *(held)*
- **#12395**: Remove the uncalled suggest_improvement(): it returns None but leaves other components moved *(hermit)* *(held)*
- **#12399**: Remove the uncalled recommend_grid_for_board_size(): for a 200x120 mm board it recommends a grid coarser than the router's clearance / 2 rule *(hermit)* *(held)*
- **#12402**: Remove the uncalled get_clusters() and validate_cluster_distances(): the latter flags a correctly placed bypass cap *(hermit)* *(held)*
- **#12415**: Remove the never-wired find_nets_in_foreign_budgets() spike helper: the softstart 10/10 target it was kept for was reached without it *(hermit)* *(held)*
- **#12416**: Remove the uncalled PCBReasoningAgent.fix_shorts(): it deletes good GND traces, leaves the short and reports success *(hermit)* *(held)*
- **#12421**: Remove the uncalled Autorouter.get_escape_statistics(): it reports 64 pins escaped when only 28 were *(hermit)* *(held)*
- **#12429**: Share the PCB track and via net-reference builder across schema and S-expression writes *(hermit)*
- **#12430**: Remove the uncalled escape_endpoint_copper_extent(): it still reports copper for a stub that is on another net or never touches the pad *(hermit)*
- **#12431**: Remove the test-only PCBBlock.route_to_port(): on LDOBlock its GND stub runs straight through the EN pad *(hermit)* *(held)*
- **#12434**: Remove the uncalled classify_from_pin_type(): it returns POWER for the ground and switch-node cases classify_net() handles *(hermit)*

## Epics

- **#4431**: route: per-net scalar clearance cannot express HV isolation — need class-pair (net-class × net-class) clearance rules in the router; both workarounds proven inadequate on a mains board
- **#5952**: Epic: Harness-neutral kicad-tools (Claude Code, Codex CLI, opencode)
- **#8838**: Epic: fab DFM parity - a board that passes kct check --mfr jlcpcb must pass JLCPCB's DFM tool

## Backlog Balance

| Bucket | Count |
|------|-------|
| Operator merge-risk holds | 1 |
| Very important | 0 |
| Important | 2 |
| Ready (`loom:issue`, net of holds/building/open-linked-PRs) | 0 |
| In Progress (`loom:building`) | 4 |
| Held, no other bucket | 8 |
| PRs awaiting review | 3 |
| Approved PRs awaiting merge | 2 |
| Curated | 5 |
| Architect / Hermit proposals | 83 |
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
