# Work Plan

Prioritized roadmap generated from current GitHub label state. Maintained by the Guide triage agent.

*Last updated: 2026-11-28*

---

<!-- guide:plan-body:start -->
_Generated: 2026-12-21T20:58:35Z (snapshot; compare against live labels)_
## Operator Attention: Merge-Risk-Hold Pileup

Judge-approved PRs under a hold (`loom:blocked` or `loom:operator`) — a human merge decision, or the prerequisite shown, is missing.

- **#11771**: Bump astral-sh/setup-uv from 10.4.0 to 10.4.2 in the github-actions group across 1 directory *(held: champion critical-file hold)*

## Very Important

`loom:very-important` (one counts per workspace); every stage takes these first.

_None._

## Important

`loom:important`; taken before unlabelled work.

- **#7776**: [Epic #5952] Validate kicad-tools in non-Claude harnesses: pcba-bench Codex CLI run and opencode/GLM-5.3 judge session *(held)*
- **#11807**: kct validate --lvs reports board_only fiducials as unmatched PCB components and exits 1

## Ready

Human-approved issues (`loom:issue`) ready for implementation — excluding held (`loom:blocked`/`loom:operator`/`loom:frozen`), `loom:building`, and issues with an open linked PR (native admission `OPEN_PR`; listed under Issues with Open PRs).

_None._

## Issues with Open PRs (Not Dispatchable)

`loom:issue` issues an open linked PR already holds — native admission would refuse them (`OPEN_PR`); listed with the PR and its stage, not counted above.

_None._

## In Progress

Issues currently being built (`loom:building`).

- **#11807**: kct validate --lvs reports board_only fiducials as unmatched PCB components and exits 1
- **#11817**: Credit native-permit waits in kct child processes to the launching test deadline
- **#11823**: Build the kct argument parser without loading check_cmd, numpy or shapely
- **#11826**: Make pytest coverage opt-in: every CI job already disables the default, so only local runs pay for it
- **#11828**: Register the xdist crash guard only when xdist is loaded, so pytest runs without pytest-xdist installed
- **#11835**: fix: kct drc re-parses a rebuilt argv, so it rejects arguments kicad-drc accepts
- **#11839**: kct pipeline runs the audit gate two or three times per run
- **#11840**: kct fix-erc places PWR_FLAGs off any wire, so power_pin_not_driven stays and pin_not_connected is added

## PRs Awaiting Review

PRs waiting on Judge (`loom:review-requested`).

- **#11829**: chore: make pytest coverage opt-in for local runs
- **#11831**: fix: register the xdist crash guard only when xdist is loaded
- **#11833**: fix: keep board_only footprints out of kct validate orphan findings
- **#11837**: perf(cli): build the kct parser without loading numpy or shapely
- **#11845**: fix(erc): place fix-erc PWR_FLAGs on the undriven power pin
- **#11846**: fix: parse DRC arguments once so kct drc accepts what kicad-drc does

## Approved (Awaiting Merge)

PRs that passed review (`loom:pr`); unmarked PRs are queued for Champion auto-merge, PRs marked `*(held …)*` are not (the hold decides).

- **#11771**: Bump astral-sh/setup-uv from 10.4.0 to 10.4.2 in the github-actions group across 1 directory *(held: champion critical-file hold)*

## Proposed

Issues carrying `loom:curated`.

- **#7487**: Re-rule or remove board 03 usb_geometry via-in-pad window exception by 2027-10-19 (#7457 / #7084 Q10) *(curated)* *(held)*
- **#7776**: [Epic #5952] Validate kicad-tools in non-Claude harnesses: pcba-bench Codex CLI run and opencode/GLM-5.3 judge session *(curated)* *(held)*
- **#8486**: Reduce repeated full-budget reroutes of six narrow nets on the 97-net board *(curated)* *(held)*
- **#8629**: submit-jlcpcb --website: SELECTORS are placeholders that match nothing on the live quote page; CDP attach fails on a Chrome with no open tabs *(curated)* *(held)*
- **#8943**: Record JLCDFM silkscreen line-width selection criterion and per-item rows (residue of #8844) *(curated)* *(held)*
- **#11450**: ci-image.yml cannot publish an image for a new KiCad pin before the bump PR merges (stage-2 base-digest check makes pin-bump PRs red until it exists) *(curated)* *(held)*
- **#11807**: kct validate --lvs reports board_only fiducials as unmatched PCB components and exits 1 *(curated)*
- **#11835**: fix: kct drc re-parses a rebuilt argv, so it rejects arguments kicad-drc accepts *(curated)*
- **#11839**: kct pipeline runs the audit gate two or three times per run *(curated)*
- **#11840**: kct fix-erc places PWR_FLAGs off any wire, so power_pin_not_driven stays and pin_not_connected is added *(curated)*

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
| In Progress (`loom:building`) | 8 |
| Held, no other bucket | 7 |
| PRs awaiting review | 6 |
| Approved PRs awaiting merge | 1 |
| Curated | 10 |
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
