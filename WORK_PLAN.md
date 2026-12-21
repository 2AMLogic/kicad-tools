# Work Plan

Prioritized roadmap generated from current GitHub label state. Maintained by the Guide triage agent.

*Last updated: 2026-11-28*

---

<!-- guide:plan-body:start -->
_Generated: 2026-12-21T19:32:09Z (snapshot; compare against live labels)_
## Operator Attention: Merge-Risk-Hold Pileup

Judge-approved PRs under a hold (`loom:blocked` or `loom:operator`) — a human merge decision, or the prerequisite shown, is missing.

- **#11771**: Bump astral-sh/setup-uv from 10.4.0 to 10.4.2 in the github-actions group across 1 directory *(held: champion critical-file hold)*

## Very Important

`loom:very-important` (one counts per workspace); every stage takes these first.

- **#11813**: Stop kct pipeline reporting a not-ready audit as passed and an unrepaired ERC error as fixed

## Important

`loom:important`; taken before unlabelled work.

- **#7776**: [Epic #5952] Validate kicad-tools in non-Claude harnesses: pcba-bench Codex CLI run and opencode/GLM-5.3 judge session *(held)*
- **#11807**: kct validate --lvs reports board_only fiducials as unmatched PCB components and exits 1
- **#11811**: Place kct fix-erc repairs at the ERC violation instead of the sheet origin on KiCad 10
- **#11816**: kct check --drc-only table output closes with DRC PASSED when the DFM table has no entry and the run exits 2

## Ready

Human-approved issues (`loom:issue`) ready for implementation — excluding held (`loom:blocked`/`loom:operator`/`loom:frozen`), `loom:building`, and issues with an open linked PR (native admission `OPEN_PR`; listed under Issues with Open PRs).

_None._

## Issues with Open PRs (Not Dispatchable)

`loom:issue` issues an open linked PR already holds — native admission would refuse them (`OPEN_PR`); listed with the PR and its stage, not counted above.

_None._

## In Progress

Issues currently being built (`loom:building`).

- **#11782**: Measure the annular ring at chamfered corners of plated pads
- **#11783**: Retire the temporary solder-mask opt-out in manufacturing sign-off Gate 1
- **#11788**: Reject scoped check reports when recording a whole-board fab DFM comparison
- **#11790**: Let user-installed kct skills find their sibling files from a clean project
- **#11791**: Remove the duplicate netlist model in cli/export_netlist.py: its unfixed node parser weakens the sch fix-annotation net-neutrality gate
- **#11795**: Qualify the Ubuntu-packaged KiCad 10.0.8 build for the native mask check
- **#11801**: Share the six design-rule summary rows printed by both manufacturer apply commands
- **#11804**: Make the native DRC step in the agent guide fail on board errors
- **#11807**: kct validate --lvs reports board_only fiducials as unmatched PCB components and exits 1
- **#11811**: Place kct fix-erc repairs at the ERC violation instead of the sheet origin on KiCad 10
- **#11813**: Stop kct pipeline reporting a not-ready audit as passed and an unrepaired ERC error as fixed
- **#11814**: Share the copper-weight defaults used by check and export to select a DFM table entry
- **#11817**: Credit native-permit waits in kct child processes to the launching test deadline
- **#11818**: Refresh ROADMAP.md: it lists 15 closed issues as open work and still describes v0.31.0
- **#11823**: Build the kct argument parser without loading check_cmd, numpy or shapely
- **#11824**: Parse each manufacturer profile YAML once per process instead of 22 times at import
- **#11826**: Make pytest coverage opt-in: every CI job already disables the default, so only local runs pay for it
- **#11828**: Register the xdist crash guard only when xdist is loaded, so pytest runs without pytest-xdist installed

## PRs Awaiting Review

PRs waiting on Judge (`loom:review-requested`).

- **#11796**: fix: refuse scoped kct check reports in the fab DFM comparison
- **#11798**: fix: let user-installed kct skills find their sibling files from a clean project
- **#11800**: fix: measure the annular ring at a chamfered pad corner
- **#11808**: fix: use the shared netlist model in the sch fix-annotation gate
- **#11821**: fix: give the agent guide a native DRC gate that fails on board errors
- **#11829**: chore: make pytest coverage opt-in for local runs
- **#11831**: fix: register the xdist crash guard only when xdist is loaded
- **#11832**: docs: refresh ROADMAP.md to v0.35.1 and rebuild Now and Next
- **#11833**: fix: keep board_only footprints out of kct validate orphan findings
- **#11834**: fix(pipeline): report audit and ERC verdicts instead of exit codes

## Approved (Awaiting Merge)

PRs that passed review (`loom:pr`); unmarked PRs are queued for Champion auto-merge, PRs marked `*(held …)*` are not (the hold decides).

- **#11771**: Bump astral-sh/setup-uv from 10.4.0 to 10.4.2 in the github-actions group across 1 directory *(held: champion critical-file hold)*
- **#11810**: refactor: share manufacturer apply rule summaries — closes #11801
- **#11812**: fix: run the mask check in manufacturing sign-off Gate 1 — closes #11783
- **#11827**: refactor: share DFM-table copper-weight defaults between check and export — closes #11814

## Proposed

Issues carrying `loom:curated`.

- **#7487**: Re-rule or remove board 03 usb_geometry via-in-pad window exception by 2027-10-19 (#7457 / #7084 Q10) *(curated)* *(held)*
- **#7776**: [Epic #5952] Validate kicad-tools in non-Claude harnesses: pcba-bench Codex CLI run and opencode/GLM-5.3 judge session *(curated)* *(held)*
- **#8486**: Reduce repeated full-budget reroutes of six narrow nets on the 97-net board *(curated)* *(held)*
- **#8629**: submit-jlcpcb --website: SELECTORS are placeholders that match nothing on the live quote page; CDP attach fails on a Chrome with no open tabs *(curated)* *(held)*
- **#8943**: Record JLCDFM silkscreen line-width selection criterion and per-item rows (residue of #8844) *(curated)* *(held)*
- **#11450**: ci-image.yml cannot publish an image for a new KiCad pin before the bump PR merges (stage-2 base-digest check makes pin-bump PRs red until it exists) *(curated)* *(held)*
- **#11807**: kct validate --lvs reports board_only fiducials as unmatched PCB components and exits 1 *(curated)*
- **#11816**: kct check --drc-only table output closes with DRC PASSED when the DFM table has no entry and the run exits 2 *(curated)*

## Proposed (Architect / Hermit)

- **#11775**: Retire the duplicate HierarchicalRouter engine: no CLI/MCP path reaches it, and route_all_hierarchical() skips _prepare_routing *(hermit)* *(held)*
- **#11776**: Remove caller-less SeeedFusion4Layer and AudioLayoutRules from pcb/editor.py (public-API removal, needs ruling) *(hermit)* *(held)*
- **#11779**: Remove the standalone Seeed Gerber script cli/export_gerbers.py: superseded by kct export --mfr seeed, drops inner layers on 6-layer boards *(hermit)* *(held)*
- **#11780**: Remove the never-wired scikit-build-core path (dependency, three dead if(SKBUILD) blocks) and the unused responses dev dependency *(hermit)* *(held)*
- **#11787**: Use the packaged installer to maintain the checked-in Claude commands *(hermit)* *(held)*

## Epics

- **#4431**: route: per-net scalar clearance cannot express HV isolation — need class-pair (net-class × net-class) clearance rules in the router; both workarounds proven inadequate on a mains board
- **#5952**: Epic: Harness-neutral kicad-tools (Claude Code, Codex CLI, opencode)
- **#8838**: Epic: fab DFM parity - a board that passes kct check --mfr jlcpcb must pass JLCPCB's DFM tool

## Backlog Balance

| Bucket | Count |
|------|-------|
| Operator merge-risk holds | 1 |
| Very important | 1 |
| Important | 4 |
| Ready (`loom:issue`, net of holds/building/open-linked-PRs) | 0 |
| In Progress (`loom:building`) | 18 |
| Held, no other bucket | 7 |
| PRs awaiting review | 10 |
| Approved PRs awaiting merge | 4 |
| Curated | 8 |
| Architect / Hermit proposals | 5 |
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
