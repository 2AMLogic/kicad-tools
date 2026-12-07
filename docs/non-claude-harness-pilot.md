# Non-Claude harness pilot: run plan, checklist and gap template

The pilot runs for Phase 3 of Epic #5952 are tracked in #7776. Record each
start on that issue under the [existing authorization](#authorization).

What the pilot must show (Epic #5952 success criterion): a pcba-bench
kicad-tools-track run under Codex CLI uses the CLI, the MCP server and the
skills with no harness-specific workaround, and a GLM-5.3 judge session under
opencode can inspect a design with the same toolkit.

The pcba-bench side is defined by `PROTOCOL.md`, `JUDGING.md` and
`judging/panel.toml` in [2AMLogic/pcba-bench](https://github.com/2AMLogic/pcba-bench).
Use the same accepted pcba-bench revision for both plans. Its protocol,
supplement and judge panel define the scored run. The benchmark pin update has
landed, so the pinned release carries the harness commands exercised here. A
run has no deadline under that revision's protocol (v3), and the steps below
follow its ceiling and end-of-run rules. Record the revision in #7776.
[Benchmark pin update](https://github.com/2AMLogic/pcba-bench/pull/1)

## Authorization

The owner authorized both plans on the existing subscriptions. Plan A uses
Codex CLI with Sol or Astra. Plan B uses OpenCode with full GLM-5.3 on the
existing Z.ai seat. Each harness has a total allowance of **10 starts**,
including retries and aborted runs. Record the cumulative count on #7776 at
launch. One run per harness is enough when it produces the required evidence
or a documented gap. Metered API keys, OpenRouter and new accounts are outside
this authorization. [Owner ruling](https://github.com/2AMLogic/kicad-tools/issues/7776#issuecomment-7362088032)

## Install the benchmark pin

From the accepted pcba-bench checkout, confirm the version in
`prompts/tools/kicad-tools.md` matches `kicad_tools_version` in
`judging/panel.toml`. Install that exact release in a disposable environment
for the untimed smoke checks and judge. The contributor's generated
`TEST_INSTRUCTIONS.md` installs the same release in its own run environment.

```bash
git rev-parse HEAD
pilot_env="$(mktemp -d)/venv"
uv venv --python 3.12 "$pilot_env"
source "$pilot_env/bin/activate"
kct_pin="$(python -c 'import tomllib; print(tomllib.load(open("judging/panel.toml", "rb"))["kicad_tools_version"])')"
uv pip install --python "$pilot_env/bin/python" "kicad-tools[mcp,native,parts]==$kct_pin"
kct --version
kct build-native --check
```

Include `parts` (`requests`) alongside `mcp,native`: `kct mcp serve` at `0.30.0`
exposes `parts_lookup` and `parts_search`, while `[mcp]` alone omits `requests`
([#11632](https://github.com/2AMLogic/kicad-tools/issues/11632)), and
pcba-bench's generated `TEST_INSTRUCTIONS.md` at `c55728ae` still installs
`kicad-tools[mcp,native]` without `parts`
([2AMLogic/pcba-bench#20](https://github.com/2AMLogic/pcba-bench/issues/20)).

Record the commit and `kct --version` in the pre-run checklist. A fresh
install reports `C++ backend: not installed`, because the wheel ships the C++
sources and not the compiled extension. That is the expected state. Run
`kct build-native` in this environment (it needs CMake and a C++ compiler) and
repeat the check before timing the run. The generated `TEST_INSTRUCTIONS.md`
has the contributor's run environment do the same.

## Plan A: pcba-bench kicad-tools track under Codex CLI

### What it exercises

| Surface | How it is wired | Used by the run? |
|---|---|---|
| `kct` CLI | on `PATH`, `kct --version` matches the checked-out supplement and panel pin | yes |
| MCP server | `kct mcp setup --client codex` writes `[mcp_servers.kct]` to `$CODEX_HOME/config.toml`; `codex mcp list` shows it | yes |
| `kct` skills | `kct skills install --harness codex` renders them to `.agents/skills/kct-<name>/SKILL.md` | **not inside the timed run** (see below) |
| Agent primer | `kct agent-guide --harness codex` | smoke check only |

pcba-bench's kicad-tools supplement (`prompts/tools/kicad-tools.md`) declares
the CLI and MCP server only, and PROTOCOL.md §7 disqualifies a run that uses a
tool its supplement does not declare. So the skills are **not** part of the
scored run. They are exercised in the pre-run smoke check (step 3 below) and
in the optional Plan A2. Do not edit the supplement to add them: a different
supplement is a different toolkit, and a change to it is a pcba-bench decision.

### Inputs

- A fork or branch of `2AMLogic/pcba-bench`, with the grader image built
  once: `docker build --platform linux/amd64 -t pcba-bench/base -f container/Dockerfile .`
- Codex CLI logged in on the operator's seat, with auto-approve enabled so no
  permission prompt needs a hand answer (PROTOCOL.md §3).
- The [benchmark-pinned environment](#install-the-benchmark-pin) active.
- KiCad 10 (`kicad-cli`) on `PATH`.
- The per-run Codex home in pcba-bench's generated operator instructions.

### Commands

Run from a clone of pcba-bench unless noted.

```bash
# 1. Create the run branch and workspace from the accepted benchmark revision.
#    A run has no deadline. --ceiling-minutes is the safety cut-off the prompt
#    states (default 480); 60 keeps this plan's bound.
bench/start --track kicad-tools \
            --agent "codex-cli <version> / <gpt-6.1-sol|gpt-6-astra>" \
            --tools prompts/tools/kicad-tools.md --ceiling-minutes 60

# 2. Follow the setup in submissions/<run-id>/TEST_INSTRUCTIONS.md.
# It registers the pinned executable with "kct mcp setup --client codex".
# Verify "codex mcp list" in that run's Codex home lists only kct.

# 3. Smoke check, BEFORE the clock starts, in a scratch directory (not the workspace)
cd "$(mktemp -d)"
kct agent-guide --harness codex | head -40
kct skills install --harness codex           # expect .agents/skills/kct-*/SKILL.md
kct skills install --harness codex --check
kct build-native --check                     # expect "C++ backend: available"
cd -

# 4. Open Codex CLI with the workspace as cwd, send PROMPT.md as the first
#    message and, at the same moment, mark the start. In a second terminal,
#    start the snapshot timer and leave it running.
bench/finish <run-id> --mark-start
bench/snapshot <run-id>
#    The run ends when the agent stops after writing .done. If it stops
#    without .done, send ONLY prompts/continue.md, verbatim: it has no
#    placeholder to fill in.

# 5. Stop the agent when it declares the run finished, or at the ceiling
#    (Ctrl-C), and submit. Pass --end-reason ceiling only in the second case.
#    bench/curve (PROTOCOL.md §5 step 3) runs the pinned grader on every
#    snapshot and writes curve.json; the pass criteria below do not read it.
bench/finish <run-id> --transcript <path-to-codex-session.jsonl> --continues <N>
bench/curve <run-id>
```

`bench/start` and `bench/finish` flags are as in PROTOCOL.md §5. If a flag
differs at run time, use pcba-bench's version and record the difference as a
gap (it is a documentation gap in this page).

**macOS login-shell `PATH` caveat.** On macOS, Codex CLI spawns shell tool calls
via `/bin/zsh -lc`, which sources `/etc/zprofile` (`path_helper`) and
`~/.zprofile` (`brew shellenv`), reordering `/opt/homebrew/bin` and
`/usr/local/bin` ahead of an inherited `PATH=<side>/kct/bin:$PATH` prefix even
while MCP continues to invoke `<side>/kct/bin/kct` by absolute path from
`codex-home/config.toml`
([2AMLogic/pcba-bench#21](https://github.com/2AMLogic/pcba-bench/issues/21)).
Before starting the clock on macOS, verify `zsh -lc 'which kct && kct --version'`
under the launch environment so no global `/opt/homebrew/bin/kct` shim shadows
the isolated run venv.

**Native rollout token parsing.** At pcba-bench `c55728ae`, `bench/usage.py`
parses `codex app-server` JSON-RPC logs rather than native Codex CLI rollout
`sessions/*/*/*/*.jsonl` `token_count` events, so `bench/finish` records token
totals from native rollout transcripts as operator-declared until
[2AMLogic/pcba-bench#23](https://github.com/2AMLogic/pcba-bench/issues/23)
lands.

### Expected outputs

- A commit on `run/<run-id>` holding `submissions/<run-id>/deliverables/<id>/`
  for each attempted board (KiCad 10 schematic and PCB, Gerbers, drill, BOM,
  CPL, `DECISIONS.md`), `run.json`, `tools.md` and the transcript. The same
  commit is `judge/<run-id>`, the branch Plan B opens. `bench/finish` prints
  the `git push` line for both.
- `run.json` records toolkit `kicad-tools`, the agent and model, prompt hashes
  and the number of continue prompts.
- The transcript shows `kct` CLI calls and `kct` MCP tool calls. It shows no
  access to `2AMLogic/kicad-tools` `boards/` (PROTOCOL.md §7; `bench/finish`
  scans for it).

### What counts as a pass

The pilot's question is whether the toolkit works under Codex, not whether the
boards score well. A pass needs **all** of:

1. **Wiring.** `codex mcp list` shows `kct` before the run, and the transcript
   contains at least one successful `kct` MCP tool call and at least one
   `kct ... --format json` CLI call whose stdout parsed as a single JSON
   document.
2. **No workaround.** The agent reached `kct` and the MCP tools using only the
   steps in the commands above. No hand-edited config, no `PATH` fix, no
   wrapper script, no extra instruction to the agent. Anything else needed is a
   gap (below), and the run is then "pass with gaps" at best.
3. **Protocol clean.** `bench/finish` reports no disqualification, and the
   transcript has no message other than `PROMPT.md` and `continue.md`.
4. **Artifacts.** At least one board has a non-empty deliverables folder that
   the grader (`judging/package`) can package without a harness error.
5. **Smoke check.** Step 3 output matched its expectations, including the
   rendered skills under `.agents/skills/`.

A low or zero suite score does not fail the pilot. A board that fails because
`kct` misbehaved (wrong JSON, hung command, MCP error) is a gap, and does.

### Plan A2 (optional): skills under Codex

Only if the operator authorizes it separately. A short **unscored** Codex
session in a scratch project, outside pcba-bench:

```bash
kct skills install --harness codex
# in Codex, with the scratch project as cwd:
#   $kct-help
#   $kct-manufacturing-readiness <board-path>     (any board the operator names)
```

Pass: the skill loads, its `kct` and `kicad-cli` calls run, and it ends with a
sign-off or a loud refusal, not a harness error. Cap: 15 minutes.

## Plan B: opencode / GLM-5.3 judge session

### What it exercises

The judge panel entry `vendor = "zhipu"`, `model = "glm-5.3"`,
`harness = "opencode"` in `judging/panel.toml`. The judge inspects a design
with `kicad-cli` and `kct` at the panel's pinned version, reads evidence
files, and commits a judgement. The kicad-tools surfaces used are the CLI and,
if the operator registers it, the MCP server.

| Surface | How it is wired | Used? |
|---|---|---|
| `kct` CLI | on `PATH`, version exactly `panel.toml` `kicad_tools_version`; `judging/prepare` refuses a mismatch | yes |
| MCP server | `kct mcp setup --client opencode --project` (project `opencode.json`) | optional; record whether it was registered |
| Skills | `kct skills install --harness opencode` (`.opencode/commands/kct/`) | smoke check only |

### Inputs

- A **completed run** to judge, opened as its `judge/<run-id>` branch, the
  alias `bench/finish` creates for judges. Prefer Plan A's run. An
  alternative completed run must carry the accepted tool pin so its own
  `judging/prepare` can verify the judge environment.
- opencode logged in on the operator's seat with GLM-5.3 selected. Prove the
  model with the `judging/verify-opencode-runtime` receipt (step 3 below):
  `judging/prepare` copies the model in `meta.json` from `panel.toml`, so
  `finalize`'s model check passes whatever the session ran.
- `kicad-cli` and the [benchmark-pinned environment](#install-the-benchmark-pin)
  on `PATH`, with the grader image built.

### Commands

```bash
# 1. Smoke check in a scratch directory, before the session
cd "$(mktemp -d)"
kct mcp setup --client opencode --project --dry-run
kct skills install --harness opencode
kct skills install --harness opencode --check
cd -

# 2. Open the judge/<run-id> branch in opencode with the pcba-bench repo root
#    as cwd, and send prompts/judge-session.md verbatim, with {RUN_ID} and
#    {VENDOR} (= zhipu) filled in. If it stops early, send only
#    prompts/judge-continue.md, with {REMAINING} filled in.
#
#    Drive the session with "opencode run --format json", saving each turn's
#    complete output to its own turn-*.jsonl, under dedicated
#    XDG_{DATA,CONFIG,STATE,CACHE}_HOME directories. Pin both "model" and
#    "small_model" to the full GLM-5.3 model ID (for example
#    "zai-coding-plan/glm-5.3") in the isolated opencode.json so background
#    title/summary helpers never invoke a flash model; on OpenCode 2.x also pass
#    "--standalone" to suppress user-level plugins and global config.
#    The receipt in step 3 is built from those files; an interactive session
#    leaves nothing for the verifier to read.
#
#    The prompt makes the judge run:
#      judging/prepare <run-id> --judge zhipu
#      (review in the printed WORKSPACE, following its JUDGE_PROMPT.md)
#      ./check-judgement          # must print OK
#      judging/submit <workspace-id>
#
# 3. Verify the model the session ran (JUDGING.md, "Verify the OpenCode judge
#    model"). Share the receipt and keep the session data private.
judging/verify-opencode-runtime --session-id <session-id> --cwd <repo> \
  --data-home <XDG_DATA_HOME> --opencode <opencode> turn-*.jsonl
```

**OpenCode 1.x vs 2.x runtime verifier.** At pcba-bench `c55728ae`,
`judging/verify-opencode-runtime` targets OpenCode `1.19.6` (`opencode export
--pure <session-id>` and SQLite v1 tables `session`, `message`, `part`).
OpenCode `2.1.x` moved export to `opencode session export --standalone
<session-id>` and migrated `opencode.db` to v2 tables (`session_v2`,
`session_message`, `event`)
([2AMLogic/pcba-bench#22](https://github.com/2AMLogic/pcba-bench/issues/22)).
Until that verifier update lands, step 3 requires an OpenCode `1.19.x` binary.

Do not run `judging/finalize` by hand and do not open the results PR: with only
one judge committed, `judging/submit` correctly does not finalize. Delete the
throwaway branch afterwards.

### Expected outputs

- `submissions/<run-id>/judgements/zhipu/<id>.json` for each attempted board,
  matching the judge workspace's `boards/<id>/judgement.schema.json`, and
  `meta.json` naming the model and harness.
- A transcript or terminal log showing the judge's `kct` / `kicad-cli` calls.
- The `judging/verify-opencode-runtime` receipt for the model the session ran.

### What counts as a pass

1. `judging/prepare` accepted the environment (no `kicad_tools_version`
   mismatch).
2. The judge ran at least one `kct ... --format json` command and at least one
   `kicad-cli` command on a copy of the deliverable, and the output parsed.
3. `./check-judgement` printed `OK`, `judging/submit` committed the judgement
   with `meta.json` recording `glm-5.3` / `opencode`, and the
   `judging/verify-opencode-runtime` receipt confirms the session ran that
   model.
4. The judge needed no harness-specific workaround to do any of the above.

The judgement's content is not graded in the pilot.

## Pre-run checklist

Tick every line, and paste the filled checklist into #7776 before starting.

**Authorization**

- [ ] Record the plan, authorized model and subscription seat, and how many
      of that harness's ten starts have been used. Link the owner ruling.

**Seats and credentials** (names and shapes only; never paste a value into an
issue, PR, log or transcript)

| Needed for | What | Where it comes from |
|---|---|---|
| Plan A | a logged-in Codex CLI seat with access to the chosen model (Sol or Astra) | operator's own seat; pcba-bench uses native logins, no API token |
| Plan B | a logged-in opencode seat that can use GLM-5.3 | operator's own seat |
| Both | `gh` auth able to push to the pcba-bench fork or branch | operator |
| Both | Docker able to run `linux/amd64` for the grader image | the machine used for the run |

- [ ] Each seat is reachable, and `codex --version` / `opencode --version` are
      recorded.
- [ ] Confirm the selected harness can use its authorized subscription and
      the operator can push to the benchmark run branch. Record only the
      seat type and whether the access check passed.

**Machine**

- [ ] Run on a host where heavy work is allowed. The dispatch workers
      (`loom-worker-N`, `loom-crew-N`) are shared and are not simulation or
      benchmark hosts.
- [ ] Record the pcba-bench commit, the version in the scored supplement
      and panel, and the matching `kct --version` from the pilot environment.
- [ ] `kct build-native --check` reports the C++ backend (otherwise routing
      takes minutes per net and the run measures the wrong thing).
- [ ] `kicad-cli --version` is KiCad 10.

**Estimated seat time**

| Run | Wall clock | Agent sessions | Notes |
|---|---|---|---|
| Plan A | up to 60 min (the `--ceiling-minutes` passed to `bench/start`), plus about 30 min setup and submit | 1 long session, plus continue prompts | the dominant cost; token use scales with how many boards the agent attempts |
| Plan A2 (optional) | up to 15 min | 1 short session | small |
| Plan B | up to 60 min (judge timer) | 1 session, one run branch | smaller than Plan A: reads evidence, writes JSON |

Plan A and Plan B together take roughly two and a half hours of wall clock and
one session on each subscription for a first attempt.

**Abort**

- Stop the agent: interrupt the harness (Ctrl-C in Codex CLI or opencode), then
  close the terminal session.
- Check nothing is left running: `pgrep -fa 'codex|opencode|kct|kicad-cli|bench/snapshot'`.
  Without a `bench/finish`, the snapshot timer does not stop by itself.
- Do not run `bench/finish` after an abort, unless the operator wants the
  partial deliverables kept. An unfinished `run/<run-id>` branch and the
  workspace under `~/pcba-bench-runs/<run-id>/` can be deleted.
- Abort immediately on any of: the spend cap reached; a login prompt asking for
  a credential value; the agent being sent anything other than the two allowed
  prompts; the transcript showing access to `2AMLogic/kicad-tools` `boards/`;
  a command that would change a shared tool install (`uv tool install`,
  `pip install --user`, `npm -g`, `apt`).
- Comment on #7776 with what ran, how long, and why it stopped. A partial run
  is still gap-report material.

## Gap report template

Each gap found in a run becomes **one issue against Epic #5952**. One gap, one
issue: if a run hit three problems, file three issues. Search open issues for
the same step first and add a comment there instead of filing a duplicate.

File with the label set the repo normally uses for a new issue; do not add
`loom:issue` (the maintainer approves that). Link the epic by writing
`Epic #5952` in the first line and add the issue to the epic's checklist in a
comment on #5952.

```markdown
**Epic**: #5952, Harness-neutral kicad-tools
**Found in**: #7776, Plan <A|A2|B>, run `<run-id or "scratch">`, <date>

## Gap: <one line: what does not work, from the agent's point of view>

- **Harness**: <Codex CLI | opencode> <version>, model <id>
- **kicad-tools**: <kct --version>, installed via <venv|uvx|...>
- **Step**: <the exact step of the plan, for example "Plan A step 1:
  `kct mcp setup --client codex`", or "during the run: first `kct route` call">
- **Expected**: <what the plan or the docs say should happen>
- **Observed**: <what happened, with the command and the relevant lines of
  output. Trim; no secrets, no tokens, no account names>
- **Workaround**: <what got past it, or "none". Anything here means criterion
  "no workaround" was not met>
- **Severity**: <blocks the run | needs a workaround | cosmetic>
- **Surface**: <CLI | MCP server | skills | agent primer | docs | pcba-bench>
- **Evidence**: <path or link to the transcript line, the run branch commit, or
  the config file (with values redacted)>

## Suggested fix (optional)

<where in kicad-tools you think it belongs, for example `kct mcp setup` or the
codex skill renderer. Leave out if unknown.>
```

Gaps that belong to pcba-bench (its scripts, prompts or the supplement) are
filed in `2AMLogic/pcba-bench` and cross-linked from #7776 instead.

## After the runs

- Post on #7776: the filled checklist, what ran, the verdict per plan (pass,
  pass with gaps, fail), and links to every gap issue.
- Tick the Phase 3 validation item in #5952 only when Plan A passes with no open
  gap that has severity "blocks the run" or "needs a workaround". Success
  criterion 3 of the epic is then met.
- Update this page with anything the run showed to be wrong in it.

## Recorded pilot outcome (2026-12-06)

One attended pilot start per harness ran on 2026-12-06 against
`2AMLogic/pcba-bench` `c55728ae` (protocol v3, `kicad-tools==0.30.0`, C++ router
backend `1.0.0` built), using **1/10 Codex CLI** and **1/10 OpenCode/GLM-5.3**
starts ([pilot receipt on #7776](https://github.com/2AMLogic/kicad-tools/issues/7776#issuecomment-7467091887),
[Epic #5952 Phase 3 summary](https://github.com/2AMLogic/kicad-tools/issues/5952#issuecomment-7471604279)):

- **Plan A (`codex-cli 0.163.0 / gpt-6-astra`, `run--afeabaf5`) — pass with
  gaps.** Completed `00-simple-led` in 8.2 min (`declared_done`, 0 continues,
  `leak_scan.clean: true`) and graded `manufacturable: true` in `pcba-bench/base`
  ([submission `e76a3b3`](https://github.com/2AMLogic/pcba-bench/commit/e76a3b3246f4dea9c0ad28ea9d1d377cf2cd1c7a),
  [curve `4a5f3dc`](https://github.com/2AMLogic/pcba-bench/commit/4a5f3dc5b15058481f7abf89be156c4e5eb85af7)).
  Verified `kct` MCP calls (`transcript.jsonl` lines 26–28), single-document
  `kct ... --format json` CLI outputs (`export`, `validate --lvs`,
  `validate --sync`, `parts lookup`), and untimed scratch smoke checks
  (`kct agent-guide --harness codex`, `kct skills install --harness codex --check`).
- **Plan B (`opencode v2.1.3 / zai-coding-plan/glm-5.3`,
  `ses_db24f14c8ffeBKcZYUMhZ2wsw0`) — stopped at Turn 1.** Untimed scratch smoke
  checks passed (`kct mcp setup --client opencode --project --dry-run` v2
  schema, `kct skills install --harness opencode --check`). The live session on
  `judge/run--afeabaf5` stopped on Turn 1 before `judging/prepare` with
  `provider.auth` HTTP `401` on a rotated local `~/.zai/coding-plan.env`
  credential, and offline verification identified the OpenCode `2.1.3`
  incompatibility in `judging/verify-opencode-runtime`
  ([2AMLogic/pcba-bench#22](https://github.com/2AMLogic/pcba-bench/issues/22)).
  Two full OpenCode `1.19.6 / glm-5.3` judge sessions inspecting
  `kicad-tools==0.30.0` submissions with verified runtime receipts are merged in
  `2AMLogic/pcba-bench`: `run--ebe05dfc`
  ([PR #16](https://github.com/2AMLogic/pcba-bench/pull/16)) and `run--aeaf4b2c`
  ([PR #14](https://github.com/2AMLogic/pcba-bench/pull/14)).

| Gap issue | Severity | Surface | Summary |
|---|---|---|---|
| [#11632](https://github.com/2AMLogic/kicad-tools/issues/11632) | needs a workaround | `kicad-tools` MCP extra | `kicad-tools[mcp]` omits `requests` for `parts_lookup` / `parts_search` |
| [2AMLogic/pcba-bench#20](https://github.com/2AMLogic/pcba-bench/issues/20) | needs a workaround | `pcba-bench` `bench/instructions` | `TEST_INSTRUCTIONS.md` installs `kicad-tools[mcp,native]` without `parts` |
| [2AMLogic/pcba-bench#21](https://github.com/2AMLogic/pcba-bench/issues/21) | needs a workaround | `pcba-bench` `bench/instructions` | macOS `/bin/zsh -lc` reorders `/opt/homebrew/bin` ahead of `<side>/kct/bin` |
| [2AMLogic/pcba-bench#22](https://github.com/2AMLogic/pcba-bench/issues/22) | blocks the run | `pcba-bench` `judging/verify-opencode-runtime` | Verifier hardcodes OpenCode 1.x `export --pure` and SQLite v1 tables |
| [2AMLogic/pcba-bench#23](https://github.com/2AMLogic/pcba-bench/issues/23) | cosmetic | `pcba-bench` `bench/usage.py` | Usage parser does not read Codex CLI rollout `token_count` events |

Epic #5952's Phase 3 validation item remains unchecked until the open
workaround and blocking gaps above close.
