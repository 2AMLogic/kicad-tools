# Work Plan

Prioritized roadmap generated from current GitHub label state. Maintained by the Guide triage agent.

*Last updated: 2026-11-28*

---

<!-- guide:plan-body:start -->
## Operator Attention: Merge-Risk-Hold Pileup

Judge-approved PRs under a hold (`loom:blocked` or `loom:operator`) — only a human merge decision is missing.

- **#10427**: Reject incompatible automatic parts in assembly BOM exports
- **#10474**: feat(export): report revision-bound simulation limits and fault-case evidence
- **#10520**: fix(route-link): resolve the non-plated hole clearance through the board's rules
- **#10526**: chore(loom): resync installed Loom to v0.20.37
- **#10670**: fix(boards): group Board 06 connector headers in the JLCPCB BOM
- **#10712**: chore: resync installed Loom surfaces
- **#10771**: fix(boards): preserve tapped tracks during Board 04 staircase repair
- **#10774**: fix(boards): match Board 04 pad identities and rules to its schematic
- **#10796**: fix(board04): preserve copper contacts when merging fragment runs
- **#10813**: feat(export): support no_lead_pads in assembly lead-fit preflight
- **#10841**: fix: stop a min_finished_width floor over-derating wide trunks

## Very Important

`loom:very-important` (one counts per workspace); every stage takes these first.

- **#8900**: CI red on main: board 03 gates fail on default-on mask_to_copper (334 errors)
- **#10854**: Board 03 pre-fill resets Power and Clock routing widths to the 0.1016 mm fabrication minimum

## Important

`loom:important`; taken before unlabelled work.

- **#9424**: Board 05 unattended gate: repair route, then drop the last --skip mask_to_copper
- **#10611**: Board 03 exporter appends a second rules filename that makes the editable project fail readiness

## Ready

Human-approved issues ready for implementation (`loom:issue`).

_None._

## In Progress

Issues currently being built (`loom:building`).

- **#8486**: Reduce repeated full-budget reroutes of six narrow nets on the 97-net board
- **#9381**: Committed demo-board BOMs still carry the pre-#9323 duplicate-LCSC lines
- **#9424**: Board 05 unattended gate: repair route, then drop the last --skip mask_to_copper
- **#10424**: BOM enrichment assigns incompatible packages, tolerance and wattage despite explicit schematic intent
- **#10468**: Manufacturing review: include revision-bound simulation limits and fault-case evidence
- **#10504**: route-link: non-plated-hole clearance ignores the board's hole_clearance rule
- **#10510**: create-pr.sh exits 126 on hosts with a config tier over 128 KiB: installed config resolver predates loom#15313
- **#10611**: Board 03 exporter appends a second rules filename that makes the editable project fail readiness
- **#10752**: board 04: committed artifact predates #10627's router change (0.5 mm pour welds, stock-size LQFP VSS stitch vias)
- **#10766**: Board 04 STM32 pads and project rules disagree with the schematic netlist
- **#10770**: Build/runtime failure on main: Board 04 staircase compression can disconnect a pad at a tapped track
- **#10781**: Board 04 fragment cleanup disconnects a tap when it shortens the neighbouring track
- **#10799**: Current-path audit needs an explicit low-current tap on a verified doubled power rail
- **#10801**: repair_mask_copper gap checks still refuse a leg ending on a two-pad land short of its opening
- **#10802**: pad_slits mask_opening_check does not model a separate mask-only aperture, so the optimizer never declines copper across one
- **#10809**: Check upper finished trace widths for shorts, clearance and creepage
- **#10811**: Curved Edge.Cuts outlines lose the 0.01mm stitching tolerance board-wide
- **#10812**: Distinguish bare plated probe points from unverified component leads in assembly preflight
- **#10819**: PCB prune misses a redundant back-layer route and three vias on an explicitly selected signal net
- **#10822**: fix-drc: straighten a two-segment pad escape by relocating its plane via
- **#10823**: Board publisher's saved-fill DRC and check-report gates still read a failed kicad-cli run as clean
- **#10835**: path_ampacity: a min_finished_width_mm trace class over-derates artwork wider than the floor
- **#10839**: path_ampacity: a finding cites the floor entry when the fallback bound actually governed
- **#10843**: Board 07 coupled route exceeds its TMDS_D2 skew limit after retuning
- **#10844**: Readiness verification drops the recorded Board 02 assembly gap review
- **#10847**: Clear a Board 03 acute tap together with its newly exposed JOY_X staircase
- **#10849**: TMDS_D2 leaves the lattice tuner 4.5 µm under its mm-form skew rule; both tuners judge the warning-severity .kicad_dru rule in ps only
- **#10854**: Board 03 pre-fill resets Power and Clock routing widths to the 0.1016 mm fabrication minimum

## PRs Awaiting Review

PRs waiting on Judge (`loom:review-requested`).

- **#9083**: fix(board03): clip silk off drilled holes in the recipe and gate silk_hole_overlap = 0
- **#10518**: Reject simulation results with undeclared measured inputs
- **#10757**: fix(router): pour links land inside the land a pad's mask opens
- **#10767**: fix(board04): restore the reviewed STM32 ground stitch vias
- **#10817**: feat: prove a low-current tap on a doubled rail arm by arm (`branch_check`)
- **#10836**: fix(prune): report via-bound redundant branches and cut them with their vias on --nets nets
- **#10842**: fix: key the optimizer mask gate's separate aperture by its resolved land
- **#10845**: fix: cite the bound that gave a finished width in path_ampacity findings and records
- **#10848**: fix: recognize package-bound assembly spacing reviews during verification
- **#10850**: fix(board07): mirror the TMDS_D2_N in-via stub onto TMDS_D2_P
- **#10851**: fix(drc): keep an acute tap with the staircase rewrite its entry uncovers
- **#10855**: fix(board07): hold TMDS_D2 to its native mm skew rule in the final retune

## Approved (Awaiting Merge)

PRs that passed review and are queued for Champion auto-merge (`loom:pr`).

- **#10427**: Reject incompatible automatic parts in assembly BOM exports
- **#10474**: feat(export): report revision-bound simulation limits and fault-case evidence
- **#10520**: fix(route-link): resolve the non-plated hole clearance through the board's rules
- **#10526**: chore(loom): resync installed Loom to v0.20.37
- **#10544**: perf(router): prove a timed-out connection from its goal side before repeating its search
- **#10670**: fix(boards): group Board 06 connector headers in the JLCPCB BOM
- **#10712**: chore: resync installed Loom surfaces
- **#10771**: fix(boards): preserve tapped tracks during Board 04 staircase repair
- **#10774**: fix(boards): match Board 04 pad identities and rules to its schematic
- **#10796**: fix(board04): preserve copper contacts when merging fragment runs
- **#10813**: feat(export): support no_lead_pads in assembly lead-fit preflight
- **#10816**: fix: name sub-0.01 mm endpoint gaps when curved board outlines refuse placement
- **#10837**: feat(fix-drc): straighten two-segment pad escapes by relocating their plane via
- **#10840**: fix: allow clean resolved-land entries in mask-copper gap checks
- **#10841**: fix: stop a min_finished_width floor over-derating wide trunks

## Proposed

Issues carrying `loom:curated`.

- **#7487**: Re-rule or remove board 03 usb_geometry via-in-pad window exception by 2027-10-19 (#7457 / #7084 Q10) *(curated)*
- **#7856**: [Epic #6441] Phase 5 measurement: coupled-trunk retention >= 95% on boards 03, 06b, 06rf, 07 *(curated)*
- **#8486**: Reduce repeated full-budget reroutes of six narrow nets on the 97-net board *(curated)*
- **#8629**: submit-jlcpcb --website: SELECTORS are placeholders that match nothing on the live quote page; CDP attach fails on a Chrome with no open tabs *(curated)*
- **#8900**: CI red on main: board 03 gates fail on default-on mask_to_copper (334 errors) *(curated)*
- **#8943**: Record JLCDFM silkscreen line-width selection criterion and per-item rows (residue of #8844) *(curated)*
- **#9065**: Wire the silk-vs-drill tools into board 03's recipe and gate silk_hole_overlap = 0 in CI *(curated)*
- **#9093**: submit-jlcpcb: attended, exact-total-approved JLC parts purchase leg *(curated)*
- **#9298**: Repository moved to the 2AMLogic organization: update hard-coded owner slug and the PyPI trusted publisher *(curated)*
- **#9381**: Committed demo-board BOMs still carry the pre-#9323 duplicate-LCSC lines *(curated)*
- **#9424**: Board 05 unattended gate: repair route, then drop the last --skip mask_to_copper *(curated)*
- **#9454**: No migration path for evidence-bound waivers across the ev3 -> ev4 bump: every consumer waiver goes stale *(curated)*
- **#9464**: Boards 03, 07 and 09 have parts off the 0.1 mm grid that pad_grid now reports (surfaced by #9434) *(curated)*
- **#9748**: optimize-traces --drc-aware --mfr jlcpcb introduces mask_to_copper errors at pad entries that the un-optimised board does not have *(curated)*
- **#9800**: Boards 02/03/05: drop per-board silk wiring and retire silk tolerances (#9795 phase 4) *(curated)*
- **#9893**: docs: surface JLCPCB assembly and submission automation on kicad-tools.org and in the README *(curated)*
- **#10105**: Support a repository layout with editable KiCad sources and a sibling generated-output directory *(curated)*
- **#10424**: BOM enrichment assigns incompatible packages, tolerance and wattage despite explicit schematic intent *(curated)*
- **#10468**: Manufacturing review: include revision-bound simulation limits and fault-case evidence *(curated)*
- **#10504**: route-link: non-plated-hole clearance ignores the board's hole_clearance rule *(curated)*
- **#10510**: create-pr.sh exits 126 on hosts with a config tier over 128 KiB: installed config resolver predates loom#15313 *(curated)*
- **#10575**: Preserve Board 03’s connector and MCU USB widths in the routed KiCad project *(curated)*
- **#10611**: Board 03 exporter appends a second rules filename that makes the editable project fail readiness *(curated)*
- **#10647**: config-resolver.sh passes config tiers as single jq arguments, so a >128 KiB defaults tier breaks create-issue.sh on Linux *(curated)*
- **#10752**: board 04: committed artifact predates #10627's router change (0.5 mm pour welds, stock-size LQFP VSS stitch vias) *(curated)*
- **#10770**: Build/runtime failure on main: Board 04 staircase compression can disconnect a pad at a tapped track *(curated)*
- **#10781**: Board 04 fragment cleanup disconnects a tap when it shortens the neighbouring track *(curated)*
- **#10799**: Current-path audit needs an explicit low-current tap on a verified doubled power rail *(curated)*
- **#10801**: repair_mask_copper gap checks still refuse a leg ending on a two-pad land short of its opening *(curated)*
- **#10802**: pad_slits mask_opening_check does not model a separate mask-only aperture, so the optimizer never declines copper across one *(curated)*
- **#10809**: Check upper finished trace widths for shorts, clearance and creepage *(curated)*
- **#10811**: Curved Edge.Cuts outlines lose the 0.01mm stitching tolerance board-wide *(curated)*
- **#10812**: Distinguish bare plated probe points from unverified component leads in assembly preflight *(curated)*
- **#10819**: PCB prune misses a redundant back-layer route and three vias on an explicitly selected signal net *(curated)*
- **#10822**: fix-drc: straighten a two-segment pad escape by relocating its plane via *(curated)*
- **#10823**: Board publisher's saved-fill DRC and check-report gates still read a failed kicad-cli run as clean *(curated)*
- **#10835**: path_ampacity: a min_finished_width_mm trace class over-derates artwork wider than the floor *(curated)*
- **#10839**: path_ampacity: a finding cites the floor entry when the fallback bound actually governed *(curated)*
- **#10843**: Board 07 coupled route exceeds its TMDS_D2 skew limit after retuning *(curated)*
- **#10844**: Readiness verification drops the recorded Board 02 assembly gap review *(curated)*
- **#10847**: Clear a Board 03 acute tap together with its newly exposed JOY_X staircase *(curated)*
- **#10849**: TMDS_D2 leaves the lattice tuner 4.5 µm under its mm-form skew rule; both tuners judge the warning-severity .kicad_dru rule in ps only *(curated)*

## Proposed (Architect / Hermit)

_None._

## Epics

- **#4431**: route: per-net scalar clearance cannot express HV isolation — need class-pair (net-class × net-class) clearance rules in the router; both workarounds proven inadequate on a mains board
- **#5952**: Epic: Harness-neutral kicad-tools (Claude Code, Codex CLI, opencode)
- **#8838**: Epic: fab DFM parity - a board that passes kct check --mfr jlcpcb must pass JLCPCB's DFM tool
- **#10105**: Support a repository layout with editable KiCad sources and a sibling generated-output directory

## Backlog Balance

| Bucket | Count |
|------|-------|
| Operator merge-risk holds | 11 |
| Very important | 2 |
| Important | 2 |
| Ready (`loom:issue`) | 0 |
| In Progress (`loom:building`) | 28 |
| PRs awaiting review | 12 |
| Approved PRs awaiting merge | 15 |
| Curated | 42 |
| Architect / Hermit proposals | 0 |
| Active epics | 4 |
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
