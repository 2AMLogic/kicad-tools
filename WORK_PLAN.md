# Work Plan

Prioritized roadmap generated from current GitHub label state. Maintained by the Guide triage agent.

*Last updated: 2026-11-28*

---

<!-- guide:plan-body:start -->
_Generated: 2026-12-02T10:23:17Z (snapshot; compare against live labels)_
## Operator Attention: Merge-Risk-Hold Pileup

Judge-approved PRs under a hold (`loom:blocked` or `loom:operator`) — a human merge decision, or the prerequisite shown, is missing.

- **#10771**: fix(boards): preserve tapped tracks during Board 04 staircase repair *(held: Champion merge-risk hold: the archived editable project carries 52 schematic-parity findings (51 net-conflict, 1 footprint-symbol-field-mismatch). Verified byt…)*
- **#10796**: fix(board04): preserve copper contacts when merging fragment runs *(held: Champion merge-risk hold 7250112280: the editable project inside output/manufacturing.zip carries 52 schematic-parity findings (51 net-conflict, 1 footprint-sy…)*
- **#11179**: feat: validate firmware-target pin assignments against schematic and board *(held: Operator sequencing for the named firmware validator. The current head rejects a matching Softstart Rev D target. The independently reviewed single-pad fix is …)*
- **#11370**: ci: give slow-tests scheduled runs their own queue and a failure signal *(held: champion critical-file hold)*
- **#11394**: ci: run the pinned Champion title-prefix suites in CI *(held: champion merge-risk hold)*
- **#11449**: ci: run the container jobs on the derived KiCad image and verify its base digest *(held: champion critical-file hold)*
- **#11469**: chore(loom): resync installed Loom to v0.20.70 *(held: champion merge-risk hold)*
- **#11475**: ci: move the CodeQL daily scan off the top of the hour *(held: champion critical-file hold)*
- **#11486**: chore(loom): resync installed Loom to v0.20.69 *(held: champion merge-risk hold)*

## Very Important

`loom:very-important` (one counts per workspace); every stage takes these first.

- **#8900**: CI red on main: board 03 gates fail on default-on mask_to_copper (334 errors) *(held)*

## Important

`loom:important`; taken before unlabelled work.

_None._

## Ready

Human-approved issues (`loom:issue`) ready for implementation — excluding held (`loom:blocked`/`loom:operator`/`loom:frozen`), `loom:building`, and issues with an open linked PR (native admission `OPEN_PR`; listed under Issues with Open PRs).

- **#11381**: Boards 01 and 02 ship with reviewed kct check warnings (mask_to_copper, sharp_trace_corner, tht_smd_spacing): clear at the source and drop the known_issues advisories

## Issues with Open PRs (Not Dispatchable)

`loom:issue` issues an open linked PR already holds — native admission would refuse them (`OPEN_PR`); listed with the PR and its stage, not counted above.

_None._

## In Progress

Issues currently being built (`loom:building`).

- **#8486**: Reduce repeated full-budget reroutes of six narrow nets on the 97-net board
- **#10752**: board 04: committed artifact predates #10627's router change (0.5 mm pour welds, stock-size LQFP VSS stitch vias)
- **#10766**: Board 04 STM32 pads and project rules disagree with the schematic netlist
- **#10770**: Build/runtime failure on main: Board 04 staircase compression can disconnect a pad at a tapped track
- **#10781**: Board 04 fragment cleanup disconnects a tap when it shortens the neighbouring track
- **#11159**: Check target-specific firmware pin assignments and intentional no-connects against the board and schematic
- **#11352**: Slow Tests has not passed since 2026-10-27 and its push trigger starves the scheduled runs
- **#11357**: CodeQL default setup scans every push to main: move main to a daily scheduled scan
- **#11384**: CI: adopt derived CI image in container jobs and measure (stage 2 of #11377)
- **#11386**: Pinned repo-owned Champion regression suites are never run by CI
- **#11441**: kct check clearance still measures an offset through-hole pad's copper at its anchor (clearance kernel KPad has no hole/copper split)
- **#11465**: Current-path audit misses a trace on the enlarged back land of a standard PTH padstack
- **#11467**: Measure reinforcement solder-strip backing at minimum finished copper width and mask registration
- **#11472**: Declare a surface-soldered mask strip between occupied component lands without wire-anchor or ampacity credit
- **#11476**: Use order-confirmed minimum hole-wall copper for plated-barrel current screening
- **#11477**: Surface manufacturer and datasheet conflicts for an assigned LCSC part with a shared model number
- **#11479**: Export routed clamp branches with component ports for loop-inductance analysis
- **#11485**: Report simultaneous MOSFET terminal voltage, current and SOA witnesses from transient captures
- **#11488**: Assess air clearance between bent STEP leads when the nominal solids contain cylindrical faces

## PRs Awaiting Review

PRs waiting on Judge (`loom:review-requested`).

- **#10767**: fix(board04): restore the reviewed STM32 ground stitch vias *(held)*
- **#11471**: fix: resolve current-path pad contacts against the land on the track's layer
- **#11478**: feat: measure reinforcement strip backing across finished widths
- **#11482**: feat: export routed series branches as 3D conductors with partial-inductance replay
- **#11483**: feat(export): warn on LCSC manufacturer and datasheet conflicts
- **#11484**: feat: verify surface-soldered mask strips declared in the reinforcement sidecar
- **#11487**: feat: screen plated barrels at minimum finished bore and stated hole-wall copper
- **#11490**: feat: add transient-device-stress report of simultaneous MOSFET Vds x Id witnesses

## Approved (Awaiting Merge)

PRs that passed review (`loom:pr`); unmarked PRs are queued for Champion auto-merge, PRs marked `*(held …)*` are not (the hold decides).

- **#10771**: fix(boards): preserve tapped tracks during Board 04 staircase repair — closes #10770 *(held: Champion merge-risk hold: the archived editable project carries 52 schematic-parity findings (51 net-conflict, 1 footprint-symbol-field-mismatch). Verified byt…)*
- **#10796**: fix(board04): preserve copper contacts when merging fragment runs — closes #10781 *(held: Champion merge-risk hold 7250112280: the editable project inside output/manufacturing.zip carries 52 schematic-parity findings (51 net-conflict, 1 footprint-sy…)*
- **#11179**: feat: validate firmware-target pin assignments against schematic and board — closes #11159 *(held: Operator sequencing for the named firmware validator. The current head rejects a matching Softstart Rev D target. The independently reviewed single-pad fix is …)*
- **#11249**: Recognize isolated KiCad no-connect nets in firmware target validation
- **#11370**: ci: give slow-tests scheduled runs their own queue and a failure signal — closes #11352 *(held: champion critical-file hold)*
- **#11394**: ci: run the pinned Champion title-prefix suites in CI — closes #11386 *(held: champion merge-risk hold)*
- **#11449**: ci: run the container jobs on the derived KiCad image and verify its base digest — closes #11384 *(held: champion critical-file hold)*
- **#11460**: fix(validate): measure a drill-offset pad's clearance at its displaced copper, not its hole — closes #11441
- **#11469**: chore(loom): resync installed Loom to v0.20.70 *(held: champion merge-risk hold)*
- **#11475**: ci: move the CodeQL daily scan off the top of the hour — closes #11357 *(held: champion critical-file hold)*
- **#11486**: chore(loom): resync installed Loom to v0.20.69 *(held: champion merge-risk hold)*

## Proposed

Issues carrying `loom:curated`.

- **#7487**: Re-rule or remove board 03 usb_geometry via-in-pad window exception by 2027-10-19 (#7457 / #7084 Q10) *(curated)* *(held)*
- **#7856**: [Epic #6441] Phase 5 measurement: coupled-trunk retention >= 95% on boards 03, 06b, 06rf, 07 *(curated)* *(held)*
- **#8486**: Reduce repeated full-budget reroutes of six narrow nets on the 97-net board *(curated)*
- **#8629**: submit-jlcpcb --website: SELECTORS are placeholders that match nothing on the live quote page; CDP attach fails on a Chrome with no open tabs *(curated)* *(held)*
- **#8900**: CI red on main: board 03 gates fail on default-on mask_to_copper (334 errors) *(curated)* *(held)*
- **#8943**: Record JLCDFM silkscreen line-width selection criterion and per-item rows (residue of #8844) *(curated)* *(held)*
- **#9093**: submit-jlcpcb: attended, exact-total-approved JLC parts purchase leg *(curated)* *(held)*
- **#9298**: Repository moved to the 2AMLogic organization: update hard-coded owner slug and the PyPI trusted publisher *(curated)* *(held)*
- **#9454**: No migration path for evidence-bound waivers across the ev3 -> ev4 bump: every consumer waiver goes stale *(curated)* *(held)*
- **#9748**: optimize-traces --drc-aware --mfr jlcpcb introduces mask_to_copper errors at pad entries that the un-optimised board does not have *(curated)* *(held)*
- **#9800**: Boards 02/03/05: drop per-board silk wiring and retire silk tolerances (#9795 phase 4) *(curated)* *(held)*
- **#9893**: docs: surface JLCPCB assembly and submission automation on kicad-tools.org and in the README *(curated)* *(held)*
- **#10575**: Preserve Board 03’s connector and MCU USB widths in the routed KiCad project *(curated)* *(held)*
- **#10752**: board 04: committed artifact predates #10627's router change (0.5 mm pour welds, stock-size LQFP VSS stitch vias) *(curated)*
- **#10770**: Build/runtime failure on main: Board 04 staircase compression can disconnect a pad at a tapped track *(curated)*
- **#10781**: Board 04 fragment cleanup disconnects a tap when it shortens the neighbouring track *(curated)*
- **#11008**: Evaluate Gerber spacing against net classes with an absolute opposing-edge etch allowance *(curated)* *(held)*
- **#11041**: Board 04 bundle refresh refused by the schematic-parity gate (52 findings; nightly bundle drift red) *(curated)* *(held)*
- **#11159**: Check target-specific firmware pin assignments and intentional no-connects against the board and schematic *(curated)*
- **#11352**: Slow Tests has not passed since 2026-10-27 and its push trigger starves the scheduled runs *(curated)*
- **#11353**: Move the slowest non-required PR tests into the existing ci_extended lane (after main is green) *(curated)* *(held)*
- **#11357**: CodeQL default setup scans every push to main: move main to a daily scheduled scan *(curated)*
- **#11363**: Confirm the nightly failure-issue jobs fire once and dedupe on a real post-merge run *(curated)* *(held)*
- **#11381**: Boards 01 and 02 ship with reviewed kct check warnings (mask_to_copper, sharp_trace_corner, tht_smd_spacing): clear at the source and drop the known_issues advisories *(curated)*
- **#11384**: CI: adopt derived CI image in container jobs and measure (stage 2 of #11377) *(curated)*
- **#11386**: Pinned repo-owned Champion regression suites are never run by CI *(curated)*
- **#11441**: kct check clearance still measures an offset through-hole pad's copper at its anchor (clearance kernel KPad has no hole/copper split) *(curated)*
- **#11461**: Nightly Board 05 unattended route failed *(curated)*
- **#11465**: Current-path audit misses a trace on the enlarged back land of a standard PTH padstack *(curated)*
- **#11467**: Measure reinforcement solder-strip backing at minimum finished copper width and mask registration *(curated)*
- **#11472**: Declare a surface-soldered mask strip between occupied component lands without wire-anchor or ampacity credit *(curated)*
- **#11476**: Use order-confirmed minimum hole-wall copper for plated-barrel current screening *(curated)*
- **#11477**: Surface manufacturer and datasheet conflicts for an assigned LCSC part with a shared model number *(curated)*
- **#11479**: Export routed clamp branches with component ports for loop-inductance analysis *(curated)*
- **#11485**: Report simultaneous MOSFET terminal voltage, current and SOA witnesses from transient captures *(curated)*
- **#11488**: Assess air clearance between bent STEP leads when the nominal solids contain cylindrical faces *(curated)*

## Proposed (Architect / Hermit)

_None._

## Epics

- **#4431**: route: per-net scalar clearance cannot express HV isolation — need class-pair (net-class × net-class) clearance rules in the router; both workarounds proven inadequate on a mains board *(held)*
- **#5952**: Epic: Harness-neutral kicad-tools (Claude Code, Codex CLI, opencode)
- **#8838**: Epic: fab DFM parity - a board that passes kct check --mfr jlcpcb must pass JLCPCB's DFM tool

## Backlog Balance

| Bucket | Count |
|------|-------|
| Operator merge-risk holds | 9 |
| Very important | 1 |
| Important | 0 |
| Ready (`loom:issue`, net of holds/building/open-linked-PRs) | 1 |
| In Progress (`loom:building`) | 19 |
| Held, no other bucket | 26 |
| PRs awaiting review | 8 |
| Approved PRs awaiting merge | 11 |
| Curated | 36 |
| Architect / Hermit proposals | 0 |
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
