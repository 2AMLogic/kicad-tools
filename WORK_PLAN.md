# Work Plan

Prioritized roadmap generated from current GitHub label state. Maintained by the Guide triage agent.

*Last updated: 2026-11-28*

---

<!-- guide:plan-body:start -->
_Generated: 2027-01-02T01:35:32Z (snapshot; compare against live labels)_
## Operator Attention: Merge-Risk-Hold Pileup

Judge-approved PRs under a hold (`loom:blocked` or `loom:operator`) — a human merge decision, or the prerequisite shown, is missing.

- **#12022**: chore(loom): resync installed Loom to v0.20.217 *(held: champion merge-risk hold)*

## Very Important

`loom:very-important` (one counts per workspace); every stage takes these first.

_None._

## Important

`loom:important`; taken before unlabelled work.

- **#12080**: sch add-pull-resistor joins another net when an existing wire ends at the bend of its reroute
- **#12094**: Remove two capacitance parsers from kct sch validate: they disagree, so 10u and 10uF give different results
- **#12098**: Remove two silkscreen visibility checks that skip visible text and can erase a reference
- **#12101**: Remove three resistance parsers that misread shunt values: kct placement optimize --thermal ignores 5mR
- **#12104**: Remove two power-rail name matchers from kct sch validate: they miss a GND pin on +1V8 and flag VSS on -5V
- **#12106**: Remove three outdated board editors from kicad-pcb-modify: rename reports success but changes nothing on KiCad 8+ boards
- **#12108**: Replace 26 library-name checks for power symbols with the shared one: kct sch reconnect-pin can rename a whole net
- **#12109**: Remove the duplicate pad bounds calculation that makes kct check miss vias on custom SMD tabs
- **#12110**: Remove duplicate BOM grouping and fix blank MPNs in Seeed, PCBWay and generic exports
- **#12111**: Remove the old via-sliding code from kct fix-drc: it skips hole-to-hole findings and moves unrelated vias *(held)*
- **#12113**: Remove the duplicate pad transform that makes pcb lock-footprints select the wrong perimeter anchors
- **#12114**: Remove three board-size calculations that let kct audit approve an oversized polygon
- **#12115**: Remove the placement optimizer's own pad rotation code: it scores wires to the wrong pads on boards with rotated parts

## Ready

Human-approved issues (`loom:issue`) ready for implementation — excluding held (`loom:blocked`/`loom:operator`/`loom:frozen`), `loom:building`, and issues with an open linked PR (native admission `OPEN_PR`; listed under Issues with Open PRs).

- **#12092**: Share the orphan-label check across scopes and stop at the second distinct pin
- **#12095**: Remove the duplicate text traversal from check_silk_edge_clearance
- **#12096**: Skip fill geometry for nets without filled zones in legacy net-status
- **#12100**: Share symbol body boxes and parsed sheets between field overlap and wire crossing checks
- **#12105**: Use drill bounds to prune hole-to-hole comparisons in DimensionRules
- **#12107**: Skip disjoint footprint courtyards in kct check and drop the unreachable reference guard
- **#12112**: Measure pad-to-pour contacts once for both thermal_asymmetry warnings on passives
- **#12113**: Remove the duplicate pad transform that makes pcb lock-footprints select the wrong perimeter anchors
- **#12114**: Remove three board-size calculations that let kct audit approve an oversized polygon
- **#12115**: Remove the placement optimizer's own pad rotation code: it scores wires to the wrong pads on boards with rotated parts

## Issues with Open PRs (Not Dispatchable)

`loom:issue` issues an open linked PR already holds — native admission would refuse them (`OPEN_PR`); listed with the PR and its stage, not counted above.

_None._

## In Progress

Issues currently being built (`loom:building`).

- **#12055**: Prepare mask, stencil and land geometry once per face for kct export --via-land-overlap
- **#12057**: Remove per-wire endpoint lists from schematic wire-stub detection
- **#12064**: Remove the all-pairs segment scan from diffpair_clearance_intra
- **#12080**: sch add-pull-resistor joins another net when an existing wire ends at the bend of its reroute
- **#12091**: Remove the redundant all-pairs pad graph from strict net-status and PCB queries
- **#12094**: Remove two capacitance parsers from kct sch validate: they disagree, so 10u and 10uF give different results
- **#12098**: Remove two silkscreen visibility checks that skip visible text and can erase a reference
- **#12101**: Remove three resistance parsers that misread shunt values: kct placement optimize --thermal ignores 5mR
- **#12102**: Reuse the layer clearance search for net-0 bridges and drop the second copper scan
- **#12103**: Reduce memory use in the kct audit analog-ground bridge check
- **#12104**: Remove two power-rail name matchers from kct sch validate: they miss a GND pin on +1V8 and flag VSS on -5V
- **#12106**: Remove three outdated board editors from kicad-pcb-modify: rename reports success but changes nothing on KiCad 8+ boards
- **#12108**: Replace 26 library-name checks for power symbols with the shared one: kct sch reconnect-pin can rename a whole net
- **#12109**: Remove the duplicate pad bounds calculation that makes kct check miss vias on custom SMD tabs
- **#12110**: Remove duplicate BOM grouping and fix blank MPNs in Seeed, PCBWay and generic exports

## PRs Awaiting Review

PRs waiting on Judge (`loom:review-requested`).

- **#12076**: perf(sch): index wire-stub connection points once per sheet
- **#12085**: perf: prepare mask, stencil and land geometry once per face for --via-land-overlap
- **#12097**: fix(sch): keep pull resistor signal wires off unrelated nets

## Approved (Awaiting Merge)

PRs that passed review (`loom:pr`); unmarked PRs are queued for Champion auto-merge, PRs marked `*(held …)*` are not (the hold decides), and PRs marked `*(draft: not queued)*` are drafts the Champion queue skips.

- **#12022**: chore(loom): resync installed Loom to v0.20.217 *(held: champion merge-risk hold)*
- **#12088**: perf(check): compare only detected pairs' segments in diffpair_clearance_intra — closes #12064

## Proposed

Issues carrying `loom:curated`.

- **#7487**: Re-rule or remove board 03 usb_geometry via-in-pad window exception by 2027-10-19 (#7457 / #7084 Q10) *(curated)* *(held)*
- **#8486**: Reduce repeated full-budget reroutes of six narrow nets on the 97-net board *(curated)* *(held)*
- **#8943**: Record JLCDFM silkscreen line-width selection criterion and per-item rows (residue of #8844) *(curated)* *(held)*
- **#11450**: ci-image.yml cannot publish an image for a new KiCad pin before the bump PR merges (stage-2 base-digest check makes pin-bump PRs red until it exists) *(curated)* *(held)*
- **#12080**: sch add-pull-resistor joins another net when an existing wire ends at the bend of its reroute *(curated)*

## Proposed (Architect / Hermit)

- **#12038**: Remove the unused C++ placement cost evaluator, which ignores part rotation *(hermit)* *(held)*
- **#12042**: Retire the test-only strict branch in NetStatusAnalyzer and test the shared copper graph *(hermit)* *(held)*
- **#12050**: Remove redundant per-pin graph searches from kct sch pin-map and connections *(hermit)* *(held)*
- **#12068**: Remove the uncalled PredictiveAnalyzer, which lost its only caller with the MCP server and misplaces pins *(hermit)* *(held)*
- **#12099**: Remove the two unused RoutingCache tiers, one of which can replay a route through another net *(hermit)* *(held)*
- **#12111**: Remove the old via-sliding code from kct fix-drc: it skips hole-to-hole findings and moves unrelated vias *(hermit)* *(held)*

## Epics

- **#4431**: route: per-net scalar clearance cannot express HV isolation — need class-pair (net-class × net-class) clearance rules in the router; both workarounds proven inadequate on a mains board
- **#5952**: Epic: Harness-neutral kicad-tools (Claude Code, Codex CLI, opencode)
- **#8838**: Epic: fab DFM parity - a board that passes kct check --mfr jlcpcb must pass JLCPCB's DFM tool

## Backlog Balance

| Bucket | Count |
|------|-------|
| Operator merge-risk holds | 1 |
| Very important | 0 |
| Important | 13 |
| Ready (`loom:issue`, net of holds/building/open-linked-PRs) | 10 |
| In Progress (`loom:building`) | 15 |
| Held, no other bucket | 8 |
| PRs awaiting review | 3 |
| Approved PRs awaiting merge | 2 |
| Curated | 5 |
| Architect / Hermit proposals | 6 |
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
