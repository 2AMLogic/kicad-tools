# Work Plan

Prioritized roadmap generated from current GitHub label state. Maintained by the Guide triage agent.

*Last updated: 2026-11-28*

---

<!-- guide:plan-body:start -->
_Generated: 2026-12-02T22:01:01Z (snapshot; compare against live labels)_
## Operator Attention: Merge-Risk-Hold Pileup

Judge-approved PRs under a hold (`loom:blocked` or `loom:operator`) — a human merge decision, or the prerequisite shown, is missing.

_None._

## Very Important

`loom:very-important` (one counts per workspace); every stage takes these first.

- **#8900**: CI red on main: board 03 gates fail on default-on mask_to_copper (334 errors)

## Important

`loom:important`; taken before unlabelled work.

- **#11381**: Boards 01 and 02 ship with reviewed kct check warnings (mask_to_copper, sharp_trace_corner, tht_smd_spacing): clear at the source and drop the known_issues advisories

## Ready

Human-approved issues (`loom:issue`) ready for implementation — excluding held (`loom:blocked`/`loom:operator`/`loom:frozen`), `loom:building`, and issues with an open linked PR (native admission `OPEN_PR`; listed under Issues with Open PRs).

- **#8900**: CI red on main: board 03 gates fail on default-on mask_to_copper (334 errors)
- **#11538**: Screen declared available fault current against the fitted fuse interrupting rating
- **#11539**: Report isolated converter working-voltage evidence separately from dielectric withstand

## Issues with Open PRs (Not Dispatchable)

`loom:issue` issues an open linked PR already holds — native admission would refuse them (`OPEN_PR`); listed with the PR and its stage, not counted above.

_None._

## In Progress

Issues currently being built (`loom:building`).

- **#8486**: Reduce repeated full-budget reroutes of six narrow nets on the 97-net board
- **#10827**: Board 04: drop the transitional legacy net-name fallbacks once #10752 reissues the board
- **#11381**: Boards 01 and 02 ship with reviewed kct check warnings (mask_to_copper, sharp_trace_corner, tht_smd_spacing): clear at the source and drop the known_issues advisories
- **#11517**: Check routed copper against project.kct manufacturing.min_space even when the local clearance rule is lower
- **#11518**: Export a matched SMT BOM and CPL with a separate loose-parts list for mixed first articles
- **#11521**: Check delivered CPL rotations against part-specific terminal geometry on the plotted copper
- **#11523**: Give the end-to-end unsatisfiable auto-pour regression headroom under the existing CI deadline
- **#11525**: Locate individual plated slots from shipped Excellon geometry for first-article inspection
- **#11534**: Repair Board 05 released copper to the declared 0.127 mm spacing and reissue its manufacturing package
- **#11535**: Screen mandatory load-side trace widths when a terminal rail split is ambiguous
- **#11540**: Update the firmware floating-pin control for the reissued Board 04 native pad net

## PRs Awaiting Review

PRs waiting on Judge (`loom:review-requested`).

- **#11452**: perf(router): replay a drained native search's verdict instead of re-searching the identical request
- **#11515**: fix(board02): seat R5/C1/C2 and FID2 clear of THT pads and re-issue the warning-free package *(held)*
- **#11526**: test: give the real unsatisfiable auto-pour route its own footprint library *(held)*
- **#11528**: feat: check routed copper against the project spacing minimum *(held)*
- **#11529**: feat: check delivered CPL angles against catalog terminals and X2 flashes
- **#11531**: feat: split SMT quote exports into factory and customer-fit parts
- **#11536**: fix(board04): require the reissued PCB fingerprint and net names
- **#11537**: fix: screen mandatory load-side traces at ambiguous rail junctions
- **#11541**: test(firmware): require the reissued Board 04 isolated pad net

## Approved (Awaiting Merge)

PRs that passed review (`loom:pr`); unmarked PRs are queued for Champion auto-merge, PRs marked `*(held …)*` are not (the hold decides).

_None._

## Proposed

Issues carrying `loom:curated`.

- **#7487**: Re-rule or remove board 03 usb_geometry via-in-pad window exception by 2027-10-19 (#7457 / #7084 Q10) *(curated)* *(held)*
- **#7856**: [Epic #6441] Phase 5 measurement: coupled-trunk retention >= 95% on boards 03, 06b, 06rf, 07 *(curated)* *(held)*
- **#8486**: Reduce repeated full-budget reroutes of six narrow nets on the 97-net board *(curated)*
- **#8629**: submit-jlcpcb --website: SELECTORS are placeholders that match nothing on the live quote page; CDP attach fails on a Chrome with no open tabs *(curated)* *(held)*
- **#8900**: CI red on main: board 03 gates fail on default-on mask_to_copper (334 errors) *(curated)*
- **#8943**: Record JLCDFM silkscreen line-width selection criterion and per-item rows (residue of #8844) *(curated)* *(held)*
- **#9093**: submit-jlcpcb: attended, exact-total-approved JLC parts purchase leg *(curated)* *(held)*
- **#9298**: Repository moved to the 2AMLogic organization: update hard-coded owner slug and the PyPI trusted publisher *(curated)* *(held)*
- **#9454**: No migration path for evidence-bound waivers across the ev3 -> ev4 bump: every consumer waiver goes stale *(curated)* *(held)*
- **#9748**: optimize-traces --drc-aware --mfr jlcpcb introduces mask_to_copper errors at pad entries that the un-optimised board does not have *(curated)* *(held)*
- **#9800**: Boards 02/03/05: drop per-board silk wiring and retire silk tolerances (#9795 phase 4) *(curated)* *(held)*
- **#9893**: docs: surface JLCPCB assembly and submission automation on kicad-tools.org and in the README *(curated)* *(held)*
- **#10827**: Board 04: drop the transitional legacy net-name fallbacks once #10752 reissues the board *(curated)*
- **#11008**: Evaluate Gerber spacing against net classes with an absolute opposing-edge etch allowance *(curated)* *(held)*
- **#11041**: Board 04 bundle refresh refused by the schematic-parity gate (52 findings; nightly bundle drift red) *(curated)*
- **#11352**: Slow Tests has not passed since 2026-10-27 and its push trigger starves the scheduled runs *(curated)* *(held)*
- **#11353**: Move the slowest non-required PR tests into the existing ci_extended lane (after main is green) *(curated)* *(held)*
- **#11357**: CodeQL default setup scans every push to main: move main to a daily scheduled scan *(curated)* *(held)*
- **#11363**: Confirm the nightly failure-issue jobs fire once and dedupe on a real post-merge run *(curated)* *(held)*
- **#11381**: Boards 01 and 02 ship with reviewed kct check warnings (mask_to_copper, sharp_trace_corner, tht_smd_spacing): clear at the source and drop the known_issues advisories *(curated)*
- **#11450**: ci-image.yml cannot publish an image for a new KiCad pin before the bump PR merges (stage-2 base-digest check makes pin-bump PRs red until it exists) *(curated)* *(held)*
- **#11517**: Check routed copper against project.kct manufacturing.min_space even when the local clearance rule is lower *(curated)*
- **#11518**: Export a matched SMT BOM and CPL with a separate loose-parts list for mixed first articles *(curated)*
- **#11521**: Check delivered CPL rotations against part-specific terminal geometry on the plotted copper *(curated)*
- **#11523**: Give the end-to-end unsatisfiable auto-pour regression headroom under the existing CI deadline *(curated)*
- **#11525**: Locate individual plated slots from shipped Excellon geometry for first-article inspection *(curated)*
- **#11535**: Screen mandatory load-side trace widths when a terminal rail split is ambiguous *(curated)*
- **#11538**: Screen declared available fault current against the fitted fuse interrupting rating *(curated)*
- **#11539**: Report isolated converter working-voltage evidence separately from dielectric withstand *(curated)*
- **#11540**: Update the firmware floating-pin control for the reissued Board 04 native pad net *(curated)*

## Proposed (Architect / Hermit)

_None._

## Epics

- **#4431**: route: per-net scalar clearance cannot express HV isolation — need class-pair (net-class × net-class) clearance rules in the router; both workarounds proven inadequate on a mains board *(held)*
- **#5952**: Epic: Harness-neutral kicad-tools (Claude Code, Codex CLI, opencode)
- **#8838**: Epic: fab DFM parity - a board that passes kct check --mfr jlcpcb must pass JLCPCB's DFM tool

## Backlog Balance

| Bucket | Count |
|------|-------|
| Operator merge-risk holds | 0 |
| Very important | 1 |
| Important | 1 |
| Ready (`loom:issue`, net of holds/building/open-linked-PRs) | 3 |
| In Progress (`loom:building`) | 11 |
| Held, no other bucket | 19 |
| PRs awaiting review | 9 |
| Approved PRs awaiting merge | 0 |
| Curated | 30 |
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
