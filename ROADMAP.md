# kicad-tools Roadmap

**Mission**: enable AI agents to design PCBs programmatically, as the layer
between agent reasoning and KiCad files. We complement KiCad; we do not replace it.

Status as of 2026-12-05, `main` @ `f330a5571` (v0.31.0 released 2026-12-04).
The generated queue is [WORK_PLAN.md](WORK_PLAN.md), merged work is in
[WORK_LOG.md](WORK_LOG.md), shipped behaviour in [CHANGELOG.md](CHANGELOG.md).
Issue states below were read from the tracker on 2026-12-05.

**What changed in this revision.** The previous text described v0.29.0
(2026-11-13). Every issue it listed under Now has closed, and so has the
clearance kernel epic (#5509); of its Next table only the fab DFM parity epic
(#8838) is still open, and the annular-ring row now has an issue (#11608).
Both tables are rebuilt from the tracker: nothing unclaimed is startable
today, and most of what remains waits on a maintainer-run check, a routing
measurement or a CI observation. The attended JLCPCB checkout legs, which did
not exist then, are recorded under Manufacturing sign-off, and Health points
at the open CI issues instead of quoting a run.

## Design philosophy

Agent-first API with structured I/O; validation that returns actionable
findings; round-trip fidelity on every edit; kicad-cli as the referee that
`kct check` must agree with; circuit blocks rather than only primitives.

## Where it stands

The v0.14.0 workflow (parse, schematic, place, route, validate, export, MCP)
is unchanged in outline. Since then the releases from v0.15.0 to v0.31.0
moved the work from "can produce a board" to "can prove a board is buildable":

- **Routing.** Feasibility certificates, lattice and mesh engines (default
  off), region-bounded routing and `kct route --complete` shipped in v0.15 to
  v0.20 (release table in WORK_PLAN.md). The diff-pair redesign epic #6441 is
  closed; its last measurement (#7856) is parked. Board 07's evidence refresh
  chain landed in v0.30.0 (#8603, #8604, #8399, #8385). `kct route` now has a
  90 s default wall-clock budget and returns its best partial board when it
  fires (PR #11601 for #11595; merged 2026-12-05, after v0.31.0).
- **HV isolation.** `kct creepage`, HV-aware placement and keepouts (v0.18,
  v0.19); pairwise clearance in the router (PR #4454; #4506, #4507, #4508
  closed). Epic #4431 stays open under `loom:operator`: it waits on the
  current-main rev-D whole-board evidence (#8033), and its one unchecked box
  is to be reworded (maintainer note, 2026-12-02).
- **One clearance kernel (#5509).** Closed 2026-11-24. On a 200-board corpus
  the shared kernel matched pinned KiCad 10.0.6 with no disagreement in 1,336
  comparisons, and the six checks outside the merge gate are classified with
  their measured differences (#9922). 13 of 19 consumer groups are gated
  against kicad-cli (`MIGRATED_GROUPS` in `tests/conformance/report.py`);
  groups 3, 11, 12, 13, 14 and 19 are advisory, with the table in
  `docs/clearance-conformance.md`.
- **Harness neutrality (#5952).** Phases 1 and 2 and the AGENTS.md parity item
  are checked off: `kct mcp setup --client codex|opencode`,
  `kct skills install --harness ...`, `kct agent-guide`. Three boxes remain:
  the skills-install parity check and the two validation runs (#7776). The
  pilot was authorized on 2026-12-02 for the fleet's existing Codex and Z.ai
  seats, ten starts per harness; no start is recorded on the issue.
- **Manufacturing sign-off.** `kct readiness`, tapeout sign-off, waivers,
  `pcb reinforce`, and `kct submit-jlcpcb` exist under `src/kicad_tools/cli/`.
  The opt-in, attended JLCPCB checkout (#8935) landed across two releases:
  the `--checkout` leg in v0.30.0 (PR #9101), then `--buy-parts` (#9093),
  pre-order supplement settlement (#9094) and exact board-and-quantity matching
  (#11580) in v0.31.0. No checkout selector has been verified against the live
  site (#9240).
- **Fab DFM parity (#8838).** Opened 2026-11-12; all seven children are
  closed (#8839, #8841, #8842, #8843, #8845, #8840, #8844): a versioned
  threshold table, default-on `mask_to_copper` under `--mfr jlcpcb`, the
  net-agnostic fab-view pass, mask-expansion rules, the parity section in
  `kct check`, the sharp-corner and missing-plated-hole rules, and the
  silk-to-pad, silk-to-hole and line-width rules. Three of the epic's four
  acceptance boxes are checked; `annular_ring` is the one row still
  `not_covered`.
- **Parts and boards.** `kct parts stock` for DigiKey and Mouser merged
  2026-11-13 (#8892), with `kct bom --check-distributor-stock` (#8893) the
  same day; the stock query has not been run against the live APIs (#8896).
  Demo boards are `boards/00` to `boards/09`; board 08's README says
  schematic, procurement and PCB are pending.

**Health.** Main's scheduled CI is green at the base commit, after being red
from 2026-11-09 to 2026-12-03; #11350 stays open to observe an hourly CI run
that skips the suites on a SHA already verified on main. The scheduled Slow
Tests run is not reliably green (#11559, kept open as the failure tracker).
The automated release has shipped v0.30.0 and v0.31.0. The tracker's three
`loom:issue` items (#11350, #11450, #11559) are all `loom:blocked`.

## Now (startable today, one PR each)

No unclaimed, approved item is startable today: the tracker's three
`loom:issue` items (#11350, #11450, #11559) are all `loom:blocked`, #11597 is
still in triage, and the open epics are under Next or Blocked and waiting.
One curated issue is claimed and being built:

| What | Done when | Issue | Blocked by |
|---|---|---|---|
| `kct check`: an `annular_ring` rule that grades via and plated-through rings against the resolved DFM floors | `--only annular_ring` reports an error below the `annular_ring_via` danger floor and a warning inside the band; a plated THT pad below `annular_ring_pth` is reported; the parity row names the rule and is no longer `not_covered` | #11608 | nothing; claimed (`loom:building`), no PR yet |

## Next

| What | Done when | Issue | Unblocked by |
|---|---|---|---|
| `kct route` fails late with "cannot preserve source DRC constraints" against a `.kicad_dru` that kct itself wrote | Reproduced with a second route at different `--clearance` / `--trace-width`; the behaviour for a kct-written rules file is decided; the check runs before the expensive work and names the loosened rules and the resolving option | #11597 | triage (it carries `loom:triage`, not `loom:issue`) |
| Close the fab DFM parity epic | The fourth acceptance box is checked: the recorded 2 oz multilayer case produces a kct finding in every category where JLCDFM reported danger | #8838 | #8943 (JLCDFM's per-item silkscreen rows, maintainer run) |
| Close the harness-neutrality epic | Three boxes: the skills-install parity check, and a Codex CLI run and an OpenCode judge session that use the CLI, the MCP server and the skills with no harness-specific workaround | #5952 | #7776 (maintainer-run pilot); a check of the skills-install box |

## Later

- **Class-pair clearance as a general router input (#4431).** A second,
  low-voltage use case was recorded on 2026-11-10. Question: does the router
  read class-pair rules from `.kicad_dru`, or keep the voltage map as the only
  source?
- **Dense mains-board routing (#8486).** Question: is the remaining gap
  search budget or placement? #8486's re-benchmark found no time saving.
- **Board 08 to a manufacturing release.** Question: which step is next,
  schematic or procurement? No issue exists.
- **Typed interfaces and constraint-based part selection** (the old v0.12.0
  plan). `src/kicad_tools/intent/interfaces/` exists; question: is type-checked
  connection at schematic time still wanted, and on which block API?
- **v1.0.0: API stability.** Question: which modules are public API? Nothing
  in the repo states it.
- **Package registry, LSP server, SPICE orchestration helpers.** Carried from
  the previous roadmap, unstarted. Each needs a user before a design.

## Blocked and waiting

- **In review**: #11609 (`kct route --format json` reports the backend that
  ran): PR #11611.
- **Maintainer-run checks (`loom:operator`)**: live verifications that need a
  real distributor, fab site or pinned kicad-cli host: #8896, #8629, #8478,
  #9240, #7440, #7727. Operator-only follow-ups: #8943 (JLCDFM's per-item
  silkscreen rows), #9687 (checklist from the 2AMLogic move) and #11201
  (rotated-pad roundoff in the per-layer thermal check).
- **CI**: #11350 (six boxes unchecked; the remaining observation is an
  hourly CI run that skips the suites on an already-verified SHA), #11559
  (kept open as the Slow Tests failure tracker), #11450 (waits on the next
  real KiCad pin), #11353 (not before #11350), #11369 (a second naturally
  failing Slow Tests run), #11357 (switch CodeQL to advanced setup, then
  confirm on a scheduled run), #11363 (observe the nightly failure-issue jobs
  on a real post-merge run).
- **Routing measurements**: #7856 (waits on the shared fleet KiCad image
  repair, 2AMLogic/2am#8377), #8033 (a current-main rev-D fleet run), #8486
  (the owner's matched measurement on the retained rev-D inputs).
- **Decisions and evidence a maintainer asked to keep open**: #7688 (embedded
  3D models: whether to file the KiCad upstream request), #4431 (stays open
  for the rev-D whole-board evidence under #8033), #11008 (a 76-net
  before-and-after verification).
- **#7776** (non-Claude harness pilot): authorized 2026-12-02 on the fleet's
  existing seats; no run is recorded on the issue.
- **#7487**: board 03 via-in-pad exception, extended to 2027-10-19 by PR
  #8025; re-rule or remove before then.
- **PR #7453** (site dependency bump): held.

## Not planned

A schematic capture GUI (use KiCad); a full SPICE engine (ngspice or LTspice;
only orchestration helpers are in scope); our own Gerber generator (kicad-cli
produces fabrication output); placing orders (`kct submit-jlcpcb` prepares a
submission and never orders); replacing KiCad.
