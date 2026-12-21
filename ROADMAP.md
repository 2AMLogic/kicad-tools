# kicad-tools Roadmap

**Mission**: enable AI agents to design PCBs programmatically, as the layer
between agent reasoning and KiCad files. We complement KiCad; we do not replace it.

Status as of 2026-12-21, `main` @ `896ffeafd` (`v0.35.1` tagged 2026-12-20).
The generated queue is [WORK_PLAN.md](WORK_PLAN.md), merged work is in
[WORK_LOG.md](WORK_LOG.md), shipped behaviour in [CHANGELOG.md](CHANGELOG.md).
Issue states below were read from the tracker on 2026-12-21, as of the base
commit.

**What changed in this revision.** The previous text described v0.31.0
(2026-12-05). Fifteen issues it listed as open work have closed: the Now row
(#11608), the Next row (#11597), the CI issues (#11350, #11559, #11353,
#11357, #11363, #11369) and the blocked items #7856, #7688, #11008, #7727,
#9687, #11201 and #11609. Both tables are rebuilt from the tracker: two
approved items are startable today, twenty-one are claimed and being built,
and most of what remains waits on a maintainer-run check, a routing
measurement, a ruling or an upstream release. Where it stands records what
shipped from v0.32.0 to v0.35.1, and Health notes that nothing after v0.30.0
has been published.

## Design philosophy

Agent-first API with structured I/O; validation that returns actionable
findings; round-trip fidelity on every edit; kicad-cli as the referee that
`kct check` must agree with; circuit blocks rather than only primitives.

## Where it stands

The v0.14.0 workflow (parse, schematic, place, route, validate, export, MCP)
is unchanged in outline. Since then the releases from v0.15.0 to v0.35.1
moved the work from "can produce a board" to "can prove a board is buildable":

- **Routing.** Feasibility certificates, lattice and mesh engines (default
  off), region-bounded routing and `kct route --complete` shipped in v0.15 to
  v0.20 (release table in WORK_PLAN.md). The diff-pair redesign epic #6441 is
  closed. Its last measurement (#7856) ran on 2026-12-07 and filed two fixes,
  both shipped: when skew tuning would leave less than 95% of a diff pair's
  coupled trunk, `kct route` now tries other bump shapes to reach that target
  and keeps the original bumps if none qualifies, so a successful tune does not
  guarantee 95% (#11635, v0.35.1); and it rolls back a failed partial skew
  bump (#11636, v0.33.0). Board 07's evidence refresh
  chain landed in v0.30.0 (#8603, #8604, #8399, #8385). `kct route` has a
  90 s default wall-clock budget and returns its best partial board when it
  fires (#11595, v0.32.0). `kct init` marks the fab floors it writes to
  `.kicad_dru`, and `kct route` checks before routing that it can preserve a
  sidecar's DRC constraints instead of failing after it (#11597, v0.33.0).
  `kct route --format json` names the router backend that ran (#11609,
  v0.33.0). v0.35.0 repaired the lattice engine's negotiation passes and
  added a trace summarizer for them.
- **HV isolation.** `kct creepage`, HV-aware placement and keepouts (v0.18,
  v0.19); pairwise clearance in the router (PR #4454; #4506, #4507, #4508
  closed). Epic #4431 remains open as a tracking epic: all three phases have
  closed, and it waits on the current-main rev-D whole-board evidence (#8033)
  to record 100% routing, zero pairwise creepage census failures and a pass
  from both DRC engines on one saved board.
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
  The opt-in, attended JLCPCB checkout (#8935) landed across three releases:
  the `--checkout` leg in v0.30.0 (PR #9101), `--buy-parts` (#9093),
  pre-order supplement settlement (#9094) and exact board-and-quantity matching
  (#11580) in v0.31.0, then shared card files (#11590) in v0.32.0. No checkout
  selector has been verified against the live site (#9240). Since v0.33.0,
  `kct export` and `kct readiness` bundle the board's resolved KiCad library 3D
  models in `kicad_project.zip` and point the packaged board at them
  (#7688); EasyEDA/LCSC models are never bundled.
- **Fab DFM parity (#8838).** Opened 2026-11-12; all seven children are
  closed (#8839, #8841, #8842, #8843, #8845, #8840, #8844): a versioned
  threshold table, default-on `mask_to_copper` under `--mfr jlcpcb`, the
  net-agnostic fab-view pass, mask-expansion rules, the parity section in
  `kct check`, the sharp-corner and missing-plated-hole rules, and the
  silk-to-pad, silk-to-hole and line-width rules. The `annular_ring` rule
  shipped in v0.33.0 (#11608) and moved that row from `not_covered` to
  `partial`; the parity table now has no `not_covered` row. Three of the
  epic's four acceptance boxes are checked.
- **Parts and boards.** `kct parts stock` for DigiKey and Mouser merged
  2026-11-13 (#8892), with `kct bom --check-distributor-stock` (#8893) the
  same day; the stock query has not been run against the live APIs (#8896).
  The attended live check of the EasyEDA pad-parser layout and its
  registration against stock KiCad passed on 2026-12-06 (#7727). Demo boards
  are `boards/00` to `boards/09`; board 08's README says schematic,
  procurement and PCB are pending.

**Health.** Main's scheduled CI recovered on 2026-12-03 (#11350, closed
2026-12-10), and the red-main signal has worked since: five red-main trackers
were filed from 2026-12-05 to 2026-12-21 (#11604, #11674, #11698, #11745,
#11765), and each closed the same day it was filed. The scheduled Slow Tests
run has passed 16 times in a row since 2026-12-14 (#11559 and #11704 closed).
#11353 moved the 500 slowest eligible PR tests to the extended lane that
verifies main, cutting the median slowest PR test shard from 35m 30s to 26m
25s. CodeQL now scans main daily instead of on every push (#11357), failed
nightly runs file one deduplicated issue (#11363), and scheduled Slow Tests
runs have their own queue and a failure signal (#11369). Of the CI issues the
previous revision listed, only #11450 is open; it waits on the next real KiCad
pin bump. Three test-suite items are open: #11826 and #11828 are claimed, and
#11817 is in Now. The last published release is v0.30.0 (2026-12-03). v0.31.0
to v0.35.1 are tagged and in the changelog, but no GitHub Release or PyPI
upload has followed.

## Now (startable today, one PR each)

Two approved items are open, not held and have no PR. Both are approved but
not yet curated; #11811 is `loom:important`. Twenty-one approved items are
claimed (`loom:building`) and not startable: #11777, #11782, #11783, #11788,
#11789, #11790, #11791, #11795, #11801, #11802, #11803, #11804, #11807,
#11813, #11814, #11815, #11818, #11823, #11824, #11826 and #11828. Among
them #11813 is `loom:very-important`, and #11803 and #11807 are
`loom:important`. #11816 is in triage, so it is not startable either.

| What | Done when | Issue | Blocked by |
|---|---|---|---|
| `kct fix-erc` places each repair at the ERC violation's own position on KiCad 10, not at the sheet origin | A violation's position comes from its items and is reported as absent, not (0, 0), when unusable; `fix-erc` repairs only when the schematic holds the target object there and otherwise leaves it untouched and exits non-zero; the reproduction passes on the pinned 10.0.6 image | #11811 | nothing |
| A pytest worker credits the native-permit waits of its child processes to its own test deadline | With both permits held longer than the test's timeout, a test whose child makes one gated launch passes and the permit records show the wait credited; once the cap is spent the test still times out; with the bound unset no permit records are written | #11817 | nothing |

## Next

| What | Done when | Issue | Unblocked by |
|---|---|---|---|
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

- **Open PRs**: 16, all for items claimed under Now (#11792, #11796 to
  #11798, #11800, #11806, #11808, #11810, #11812, #11821, #11822, #11825,
  #11827, #11829 to #11831).
- **Maintainer-run checks (`loom:operator`)**: live verifications that need a
  real distributor, fab site or pinned kicad-cli host: #8896, #8629, #8478,
  #9240, #7440. Operator-only follow-up: #8943 (JLCDFM's per-item
  silkscreen rows).
- **CI**: #11450 (waits on the next real KiCad pin bump).
- **Routing measurements**: #8033 (a current-main rev-D fleet run; epic #4431
  stays open for the evidence it records), #8486 (the owner's matched
  measurement on the retained rev-D inputs).
- **Rulings awaited (`loom:hermit` and `loom:operator`)**: five simplification
  proposals: #11775, #11776, #11779, #11780, #11787.
- **#7776** (non-Claude harness pilot): authorized 2026-12-02 on the fleet's
  existing seats; no run is recorded on the issue.
- **#7487**: board 03 via-in-pad exception, extended to 2027-10-19 by PR
  #8025; re-rule or remove before then.
- **PR #7453** (site dependency bump): held. #11637 carries it and waits on an
  `@astrojs/check` release that accepts TypeScript 7.

## Not planned

A schematic capture GUI (use KiCad); a full SPICE engine (ngspice or LTspice;
only orchestration helpers are in scope); our own Gerber generator (kicad-cli
produces fabrication output); placing orders (`kct submit-jlcpcb` prepares a
submission and never orders); replacing KiCad.
