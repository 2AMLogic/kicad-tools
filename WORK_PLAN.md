# Work Plan

Prioritized roadmap generated from current GitHub label state. Maintained by the Guide triage agent.

*Last updated: 2026-11-28*

---

<!-- guide:plan-body:start -->
_Generated: 2026-11-30T08:10:51Z (snapshot; compare against live labels)_
## Operator Attention: Merge-Risk-Hold Pileup

Judge-approved PRs under a hold (`loom:blocked` or `loom:operator`) — a human merge decision, or the prerequisite shown, is missing.

- **#10526**: chore(loom): resync installed Loom to v0.20.37 *(held: champion critical-file hold)*
- **#10670**: fix(boards): group Board 06 connector headers in the JLCPCB BOM *(held: The author kept the reviewed Board 06 BOM in draft for a maintainer decision on repository reissue. Five boards require 20 SN65LVDS1DR drivers. The uncached JL…)*
- **#10771**: fix(boards): preserve tapped tracks during Board 04 staircase repair *(held: The proposed updated Board 04 archive fails the current registered publisher on 52 schematic-parity findings. Re-evaluate the package against the repaired proj…)*
- **#10774**: fix(boards): match Board 04 pad identities and rules to its schematic *(held: champion merge-risk hold: submitted ZIP fails the registered parity gate with 52 findings. The corrected recipe and a matched editable package need a coordinat…)*
- **#10796**: fix(board04): preserve copper contacts when merging fragment runs *(held: The proposed updated Board 04 archive still fails the registered publisher on 52 schematic-parity findings. Recheck the fragment fix with the repaired project …)*
- **#10813**: feat(export): support no_lead_pads in assembly lead-fit preflight *(held: champion merge-risk hold)*
- **#10874**: chore(loom): resync installed Loom to v0.20.59 *(held: fleet daemon rollout: this resync raises requires-daemon to 0.20.58 and the maintainer records the fleet rollout as a separate open decision on #10712 (comment…)*
- **#10877**: fix: provision nested scratch directories for native mask checks *(held: champion merge-risk hold)*
- **#10895**: feat: name the Edge.Cuts contour in creepage edge witnesses *(held: champion merge-risk hold)*

## Very Important

`loom:very-important` (one counts per workspace); every stage takes these first.

- **#8900**: CI red on main: board 03 gates fail on default-on mask_to_copper (334 errors) *(held)*
- **#10854**: Board 03 pre-fill resets Power and Clock routing widths to the 0.1016 mm fabrication minimum *(held)*

## Important

`loom:important`; taken before unlabelled work.

- **#9424**: Board 05 unattended gate: repair route, then drop the last --skip mask_to_copper
- **#10611**: Board 03 exporter appends a second rules filename that makes the editable project fail readiness

## Ready

Human-approved issues (`loom:issue`) ready for implementation — excluding held (`loom:blocked`/`loom:operator`/`loom:frozen`), `loom:building`, and issues with an open linked PR (native admission `OPEN_PR`; listed under Issues with Open PRs).

_None._

## Issues with Open PRs (Not Dispatchable)

`loom:issue` issues an open linked PR already holds — native admission would refuse them (`OPEN_PR`); listed with the PR and its stage, not counted above.

- **#10876**: Create the configured mask-check scratch directory on a clean workspace — open PR #10877 (held)
- **#10955**: path_ampacity: identify reinforcement-wire endpoints at failing series layer transfers — open PR #10956 (in review)
- **#10973**: Check the JLCPCB minimum plated-slot length against its tool width — open PR #10974 (in review)
- **#10977**: Use authored trace endpoints when identifying an entry into its own mask opening — open PR #10978 (in review)
- **#10984**: Show outer-face copper witnesses when an internal layer binds a creepage pair — open PR #10986 (in review)
- **#10998**: Assembly preflight: allow diameter-only mounting-hole checks on multi-pin parts — open PR #11000 (in review)

## In Progress

Issues currently being built (`loom:building`).

- **#9381**: Committed demo-board BOMs still carry the pre-#9323 duplicate-LCSC lines
- **#9424**: Board 05 unattended gate: repair route, then drop the last --skip mask_to_copper
- **#10510**: create-pr.sh exits 126 on hosts with a config tier over 128 KiB: installed config resolver predates loom#15313
- **#10611**: Board 03 exporter appends a second rules filename that makes the editable project fail readiness
- **#10752**: board 04: committed artifact predates #10627's router change (0.5 mm pour welds, stock-size LQFP VSS stitch vias)
- **#10766**: Board 04 STM32 pads and project rules disagree with the schematic netlist
- **#10770**: Build/runtime failure on main: Board 04 staircase compression can disconnect a pad at a tapped track
- **#10781**: Board 04 fragment cleanup disconnects a tap when it shortens the neighbouring track
- **#10812**: Distinguish bare plated probe points from unverified component leads in assembly preflight
- **#10891**: Distinguish perimeter and internal cutout in creepage edge witnesses
- **#10903**: Promote identical edited footprint instances into a project-local library
- **#10925**: Collect heavy-inner DFM evidence and bind named order constructions to the measured table
- **#10927**: Check the hottest member of a mixed-layer parallel current path
- **#10939**: Editable ZIP's power sidecars are not bound to the inputs the check gate actually used
- **#10980**: optimize-traces staircase compression may ignore conditional .kicad_dru clearances
- **#10981**: Assert the unmodeled-attachment message in the multi-track terminal case
- **#10983**: Ordered-copper receipt stamps one hard-coded verification date for every JLCPCB build
- **#10987**: Pour-slot check flags a track wholly inside its own copper pad
- **#10989**: via-current-capacity.md: the ladder aside names the wrong barrel and the wrong cause
- **#10993**: Check availability against combined fitted demand for each order code
- **#10995**: Screen exposed copper spacing against a sourced conductor-space reduction
- **#11001**: Assembly preflight: check simultaneous fit of two straight round leads across component pitch tolerance
- **#11010**: Diagnose fixed pad channels that cannot fit their finished-width escape traces
- **#11014**: Use declared copper weights for current-path proofs in finished-width
- **#11019**: Copper repair voltage-map audit can accept a worsening through-air clearance across a slot
- **#11021**: Verify numbered multi-pad connector lands against the manufacturer drawing
- **#11025**: Reroute pad-ended pour slots to existing same-net copper

## PRs Awaiting Review

PRs waiting on Judge (`loom:review-requested`).

- **#9083**: fix(board03): clip silk off drilled holes in the recipe and gate silk_hole_overlap = 0 *(held)*
- **#10612**: fix(board03): stage editable project rules for the coordinated reissue
- **#10767**: fix(board04): restore the reviewed STM32 ground stitch vias *(held)*
- **#10919**: feat: add kct footprint promote for repeated edited footprint instances *(held)*
- **#10938**: feat: screen individual parallel tracks for temperature rise
- **#10940**: Keep verified footprint body centers in assembly placement files
- **#10948**: fix: bind editable PCB power records to their checked inputs
- **#10956**: fix(validate): identify wire anchors at failing layer transfers
- **#10967**: feat: identify the limiting contour in creepage edge witnesses
- **#10974**: Check plated slot length against JLCPCB's 2:1 minimum
- **#10976**: Measure copper backing beneath reinforcement strip openings
- **#10978**: Use source track endpoints in same-net mask diagnostics
- **#10982**: test: assert unmodeled-attachment message for the second-track terminal case
- **#10986**: Show outer-face copper gaps when a buried spacing witness binds
- **#10990**: fix: enforce conditional .kicad_dru clearances in optimize-traces
- **#10991**: fix: cite the matched copper entry's provenance on the ordered-copper receipt
- **#10994**: fix: check stock and pricing against combined order-code demand
- **#10996**: docs: pin case and port orientation in the via row-sharing comparative aside
- **#10997**: fix(router): keep via rings off own-pad mask openings and clear board 05's last warnings
- **#11000**: Check every specified terminal in diameter-only mounting patterns
- **#11002**: feat: bind recognised JLCPCB constructions to construction-keyed DFM entries
- **#11005**: feat: screen exposed copper spacing at a sourced conductor-space reduction
- **#11006**: Check simultaneous fit of two straight round leads in assembly preflight
- **#11009**: fix: clip the pour-slot strip to track runs outside same-net pad copper
- **#11012**: Identify source tracks in current-path loop diagnostics
- **#11015**: Use the native copper stack for finished-width path proofs
- **#11017**: feat: diagnose fixed pad channels at finished trace width
- **#11020**: Reject copper edits that worsen the air gap across a slot
- **#11024**: fix(preflight): retain placements with missing pads on inherited drawings
- **#11027**: feat(check): identify PCB tracks in path ampacity screenings

## Approved (Awaiting Merge)

PRs that passed review (`loom:pr`); unmarked PRs are queued for Champion auto-merge, PRs marked `*(held …)*` are not (the hold decides).

- **#10526**: chore(loom): resync installed Loom to v0.20.37 — closes #10510 *(held: champion critical-file hold)*
- **#10670**: fix(boards): group Board 06 connector headers in the JLCPCB BOM — closes #9381 *(held: The author kept the reviewed Board 06 BOM in draft for a maintainer decision on repository reissue. Five boards require 20 SN65LVDS1DR drivers. The uncached JL…)*
- **#10771**: fix(boards): preserve tapped tracks during Board 04 staircase repair — closes #10770 *(held: The proposed updated Board 04 archive fails the current registered publisher on 52 schematic-parity findings. Re-evaluate the package against the repaired proj…)*
- **#10774**: fix(boards): match Board 04 pad identities and rules to its schematic — closes #10766 *(held: champion merge-risk hold: submitted ZIP fails the registered parity gate with 52 findings. The corrected recipe and a matched editable package need a coordinat…)*
- **#10796**: fix(board04): preserve copper contacts when merging fragment runs — closes #10781 *(held: The proposed updated Board 04 archive still fails the registered publisher on 52 schematic-parity findings. Recheck the fragment fix with the repaired project …)*
- **#10813**: feat(export): support no_lead_pads in assembly lead-fit preflight — closes #10812 *(held: champion merge-risk hold)*
- **#10874**: chore(loom): resync installed Loom to v0.20.59 *(held: fleet daemon rollout: this resync raises requires-daemon to 0.20.58 and the maintainer records the fleet rollout as a separate open decision on #10712 (comment…)*
- **#10877**: fix: provision nested scratch directories for native mask checks — closes #10876 *(held: champion merge-risk hold)*
- **#10895**: feat: name the Edge.Cuts contour in creepage edge witnesses — closes #10891 *(held: champion merge-risk hold)*

## Proposed

Issues carrying `loom:curated`.

- **#7487**: Re-rule or remove board 03 usb_geometry via-in-pad window exception by 2027-10-19 (#7457 / #7084 Q10) *(curated)* *(held)*
- **#7856**: [Epic #6441] Phase 5 measurement: coupled-trunk retention >= 95% on boards 03, 06b, 06rf, 07 *(curated)* *(held)*
- **#8486**: Reduce repeated full-budget reroutes of six narrow nets on the 97-net board *(curated)* *(held)*
- **#8629**: submit-jlcpcb --website: SELECTORS are placeholders that match nothing on the live quote page; CDP attach fails on a Chrome with no open tabs *(curated)* *(held)*
- **#8900**: CI red on main: board 03 gates fail on default-on mask_to_copper (334 errors) *(curated)* *(held)*
- **#8943**: Record JLCDFM silkscreen line-width selection criterion and per-item rows (residue of #8844) *(curated)* *(held)*
- **#9065**: Wire the silk-vs-drill tools into board 03's recipe and gate silk_hole_overlap = 0 in CI *(curated)* *(held)*
- **#9093**: submit-jlcpcb: attended, exact-total-approved JLC parts purchase leg *(curated)* *(held)*
- **#9298**: Repository moved to the 2AMLogic organization: update hard-coded owner slug and the PyPI trusted publisher *(curated)* *(held)*
- **#9381**: Committed demo-board BOMs still carry the pre-#9323 duplicate-LCSC lines *(curated)*
- **#9424**: Board 05 unattended gate: repair route, then drop the last --skip mask_to_copper *(curated)*
- **#9454**: No migration path for evidence-bound waivers across the ev3 -> ev4 bump: every consumer waiver goes stale *(curated)* *(held)*
- **#9464**: Boards 03, 07 and 09 have parts off the 0.1 mm grid that pad_grid now reports (surfaced by #9434) *(curated)* *(held)*
- **#9748**: optimize-traces --drc-aware --mfr jlcpcb introduces mask_to_copper errors at pad entries that the un-optimised board does not have *(curated)* *(held)*
- **#9800**: Boards 02/03/05: drop per-board silk wiring and retire silk tolerances (#9795 phase 4) *(curated)* *(held)*
- **#9893**: docs: surface JLCPCB assembly and submission automation on kicad-tools.org and in the README *(curated)* *(held)*
- **#10105**: Support a repository layout with editable KiCad sources and a sibling generated-output directory *(curated)* *(held)*
- **#10510**: create-pr.sh exits 126 on hosts with a config tier over 128 KiB: installed config resolver predates loom#15313 *(curated)*
- **#10575**: Preserve Board 03’s connector and MCU USB widths in the routed KiCad project *(curated)* *(held)*
- **#10611**: Board 03 exporter appends a second rules filename that makes the editable project fail readiness *(curated)*
- **#10647**: config-resolver.sh passes config tiers as single jq arguments, so a >128 KiB defaults tier breaks create-issue.sh on Linux *(curated)* *(held)*
- **#10752**: board 04: committed artifact predates #10627's router change (0.5 mm pour welds, stock-size LQFP VSS stitch vias) *(curated)*
- **#10770**: Build/runtime failure on main: Board 04 staircase compression can disconnect a pad at a tapped track *(curated)*
- **#10781**: Board 04 fragment cleanup disconnects a tap when it shortens the neighbouring track *(curated)*
- **#10812**: Distinguish bare plated probe points from unverified component leads in assembly preflight *(curated)*
- **#10854**: Board 03 pre-fill resets Power and Clock routing widths to the 0.1016 mm fabrication minimum *(curated)* *(held)*
- **#10876**: Create the configured mask-check scratch directory on a clean workspace *(curated)*
- **#10891**: Distinguish perimeter and internal cutout in creepage edge witnesses *(curated)*
- **#10903**: Promote identical edited footprint instances into a project-local library *(curated)*
- **#10925**: Collect heavy-inner DFM evidence and bind named order constructions to the measured table *(curated)*
- **#10927**: Check the hottest member of a mixed-layer parallel current path *(curated)*
- **#10936**: CPL moves a through-hole component when only its land artwork changes *(curated)* *(held)*
- **#10939**: Editable ZIP's power sidecars are not bound to the inputs the check gate actually used *(curated)*
- **#10955**: path_ampacity: identify reinforcement-wire endpoints at failing series layer transfers *(curated)*
- **#10971**: Current-path audit drops the inner and back terminal entries of a proved four-layer link *(curated)* *(held)*
- **#10973**: Check the JLCPCB minimum plated-slot length against its tool width *(curated)*
- **#10975**: Measure same-net copper backing under a plotted reinforcement strip *(curated)*
- **#10977**: Use authored trace endpoints when identifying an entry into its own mask opening *(curated)*
- **#10980**: optimize-traces staircase compression may ignore conditional .kicad_dru clearances *(curated)*
- **#10981**: Assert the unmodeled-attachment message in the multi-track terminal case *(curated)*
- **#10983**: Ordered-copper receipt stamps one hard-coded verification date for every JLCPCB build *(curated)*
- **#10984**: Show outer-face copper witnesses when an internal layer binds a creepage pair *(curated)*
- **#10987**: Pour-slot check flags a track wholly inside its own copper pad *(curated)*
- **#10989**: via-current-capacity.md: the ladder aside names the wrong barrel and the wrong cause *(curated)*
- **#10993**: Check availability against combined fitted demand for each order code *(curated)*
- **#10995**: Screen exposed copper spacing against a sourced conductor-space reduction *(curated)*
- **#10998**: Assembly preflight: allow diameter-only mounting-hole checks on multi-pin parts *(curated)*
- **#11001**: Assembly preflight: check simultaneous fit of two straight round leads across component pitch tolerance *(curated)*
- **#11010**: Diagnose fixed pad channels that cannot fit their finished-width escape traces *(curated)*
- **#11011**: Identify the source tracks when current-path loop branches report the same junctions and layer *(curated)*
- **#11014**: Use declared copper weights for current-path proofs in finished-width *(curated)*
- **#11019**: Copper repair voltage-map audit can accept a worsening through-air clearance across a slot *(curated)*
- **#11021**: Verify numbered multi-pad connector lands against the manufacturer drawing *(curated)*
- **#11023**: Preflight omits a placement missing a pad when its MPN drawing is inherited *(curated)* *(held)*
- **#11026**: Identify original board tracks in finished-width current-path screening records *(curated)*

## Proposed (Architect / Hermit)

_None._

## Epics

- **#4431**: route: per-net scalar clearance cannot express HV isolation — need class-pair (net-class × net-class) clearance rules in the router; both workarounds proven inadequate on a mains board *(held)*
- **#5952**: Epic: Harness-neutral kicad-tools (Claude Code, Codex CLI, opencode)
- **#8838**: Epic: fab DFM parity - a board that passes kct check --mfr jlcpcb must pass JLCPCB's DFM tool
- **#10105**: Support a repository layout with editable KiCad sources and a sibling generated-output directory *(held)*

## Backlog Balance

| Bucket | Count |
|------|-------|
| Operator merge-risk holds | 9 |
| Very important | 2 |
| Important | 2 |
| Ready (`loom:issue`, net of holds/building/open-linked-PRs) | 0 |
| In Progress (`loom:building`) | 27 |
| Held, no other bucket | 24 |
| PRs awaiting review | 30 |
| Approved PRs awaiting merge | 9 |
| Curated | 55 |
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
