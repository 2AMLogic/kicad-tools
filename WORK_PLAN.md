# Work Plan

Prioritized roadmap generated from current GitHub label state. Maintained by the Guide triage agent.

*Last updated: 2026-11-28*

---

<!-- guide:plan-body:start -->
_Generated: 2026-12-21T17:03:22Z (snapshot; compare against live labels)_
## Operator Attention: Merge-Risk-Hold Pileup

Judge-approved PRs under a hold (`loom:blocked` or `loom:operator`) — a human merge decision, or the prerequisite shown, is missing.

- **#11771**: Bump astral-sh/setup-uv from 10.4.0 to 10.4.2 in the github-actions group across 1 directory *(held: champion critical-file hold)*

## Very Important

`loom:very-important` (one counts per workspace); every stage takes these first.

_None._

## Important

`loom:important`; taken before unlabelled work.

- **#7776**: [Epic #5952] Validate kicad-tools in non-Claude harnesses: pcba-bench Codex CLI run and opencode/GLM-5.3 judge session *(held)*
- **#11794**: Report an incomplete verdict from kct check --drc-only when the default mask check did not run

## Ready

Human-approved issues (`loom:issue`) ready for implementation — excluding held (`loom:blocked`/`loom:operator`/`loom:frozen`), `loom:building`, and issues with an open linked PR (native admission `OPEN_PR`; listed under Issues with Open PRs).

_None._

## Issues with Open PRs (Not Dispatchable)

`loom:issue` issues an open linked PR already holds — native admission would refuse them (`OPEN_PR`); listed with the PR and its stage, not counted above.

_None._

## In Progress

Issues currently being built (`loom:building`).

- **#11774**: Build the shared kct check JSON fields in one place
- **#11777**: Use current fab rule attribution in tapeout DFM attestations
- **#11778**: Register the wheel installation that invoked MCP setup
- **#11781**: Refuse a Codex stdio registration that would invalidate an existing HTTP entry
- **#11782**: Measure the annular ring at chamfered corners of plated pads
- **#11783**: Retire the temporary solder-mask opt-out in manufacturing sign-off Gate 1
- **#11788**: Reject scoped check reports when recording a whole-board fab DFM comparison
- **#11789**: Include the conditional isolation gate in the manual tapeout checklist
- **#11790**: Let user-installed kct skills find their sibling files from a clean project
- **#11791**: Remove the duplicate netlist model in cli/export_netlist.py: its unfixed node parser weakens the sch fix-annotation net-neutrality gate
- **#11793**: Run both checks for kct validate --sync --lvs, the agent guide sign-off command
- **#11794**: Report an incomplete verdict from kct check --drc-only when the default mask check did not run
- **#11795**: Qualify the Ubuntu-packaged KiCad 10.0.8 build for the native mask check

## PRs Awaiting Review

PRs waiting on Judge (`loom:review-requested`).

- **#11785**: fix(mcp): register the install that ran mcp setup, not PATH's kct
- **#11786**: fix: preserve Codex HTTP registrations during MCP setup
- **#11792**: fix(export): use parity-table attribution in fab-DFM sign-off
- **#11796**: fix: refuse scoped kct check reports in the fab DFM comparison
- **#11797**: fix: require the isolation gate in tapeout's by-hand pre-gate route
- **#11798**: fix: let user-installed kct skills find their sibling files from a clean project

## Approved (Awaiting Merge)

PRs that passed review (`loom:pr`); unmarked PRs are queued for Champion auto-merge, PRs marked `*(held …)*` are not (the hold decides).

- **#11771**: Bump astral-sh/setup-uv from 10.4.0 to 10.4.2 in the github-actions group across 1 directory *(held: champion critical-file hold)*
- **#11784**: refactor: build the kct check JSON report in one shared function — closes #11774

## Proposed

Issues carrying `loom:curated`.

- **#7487**: Re-rule or remove board 03 usb_geometry via-in-pad window exception by 2027-10-19 (#7457 / #7084 Q10) *(curated)* *(held)*
- **#7776**: [Epic #5952] Validate kicad-tools in non-Claude harnesses: pcba-bench Codex CLI run and opencode/GLM-5.3 judge session *(curated)* *(held)*
- **#8486**: Reduce repeated full-budget reroutes of six narrow nets on the 97-net board *(curated)* *(held)*
- **#8629**: submit-jlcpcb --website: SELECTORS are placeholders that match nothing on the live quote page; CDP attach fails on a Chrome with no open tabs *(curated)* *(held)*
- **#8943**: Record JLCDFM silkscreen line-width selection criterion and per-item rows (residue of #8844) *(curated)* *(held)*
- **#11450**: ci-image.yml cannot publish an image for a new KiCad pin before the bump PR merges (stage-2 base-digest check makes pin-bump PRs red until it exists) *(curated)* *(held)*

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
| Very important | 0 |
| Important | 2 |
| Ready (`loom:issue`, net of holds/building/open-linked-PRs) | 0 |
| In Progress (`loom:building`) | 13 |
| Held, no other bucket | 7 |
| PRs awaiting review | 6 |
| Approved PRs awaiting merge | 2 |
| Curated | 6 |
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
