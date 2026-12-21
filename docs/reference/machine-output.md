# Machine output: the canonical `--format json` idiom

> Design note for issue #4543 (copperhead workflow survey #4520, idea 6).
> Inventory measured against `fa98ac8b` (2026-08-07) with
> `scripts/audit_machine_output.py`; re-run that script to refresh the counts.

## Decision

**The canonical machine-output spelling for every `kct` subcommand is
`--format json`** — a `--format` choice flag whose choices include `json`
(commonly `{text,json}`; richer commands add `table`, `summary`, `csv`,
`markdown`, …).

The boolean `--json` flag is a **legacy alias**. Where it already shipped it
is kept working forever (backward compatibility: no flag is ever removed or
repurposed), documented with help text `"... (same as --format json)"`. New
commands must NOT add `--json`; they add `--format` with a `json` choice.

Rationale (from the audit below): `--format` already dominated the user-facing
surface 124 : 2 (plus 8 passthrough `--json` subparsers), every recent
machine-output addition chose it (`sch tidy` #4654, `check` families #4656,
`pcb add-3d-models` #4660, `net-status` #4557), and a choice flag is strictly
more extensible than a boolean — `table`/`summary`/`csv`/`markdown` variants
already exist across the tree and a boolean `--json` cannot grow.

### Precedence rule

When a command carries both spellings, **either flag requesting JSON wins**.
The two flags cannot conflict, because `--json` only ever means
`--format json`. `kct <cmd> --json --format json` is valid and equivalent to
either flag alone.

### Shared machinery

`src/kicad_tools/cli/format_options.py` provides the helpers commands should
use:

- `add_format_flag(parser)` — declare the canonical `--format` choice flag.
- `add_legacy_json_flag(parser)` — declare the `--json` alias (only for
  commands that already shipped it).
- `normalize_format_alias(args)` — call once after `parse_args`; reconciles
  the two spellings so downstream code can keep checking a single attribute
  (`args.json` or `args.format`, whichever it historically used).
- `wants_json(args)` — one-shot predicate that checks both spellings without
  mutating the namespace.
- `stdout_to_stderr_when(active)` — context manager that captures stdout
  written inside it and replays it on stderr while *active*. Wrap any region
  that calls code the command does not own (third-party libraries, the
  negotiated router, subprocess drivers, progress ledgers) so their chatter
  cannot corrupt the single-document contract. Introduced per-module in batch
  5, copied twice in batch 6, promoted here in batch 7 rather than making a
  fourth copy.

The mechanical sweep that adds `--format json` to the prose-only backlog
below is issue **#4674** and should build on these helpers.

## Inventory (as of `fa98ac8b`, 199 leaf subcommands)

Measured by programmatic introspection of the real argparse tree
(`create_parser()`, recursive walk of `_SubParsersAction` leaves) — not grep:

| Idiom (outer `kct` parser) | Before #4543 | After #4543 | After #4674 b1 | b2 | b3 | b4 | b5 | b6 | b7 |
|---|---|---|---|---|---|---|---|---|---|
| `--format` with a `json` choice | 124 | 124 | 148 | 164 | 174 | 179 | 184 | 189 | **192** |
| Both `--format json` and legacy `--json` alias | 0 | 2 (`placement refine`, `calibrate`) | 2 | 2 | 2 | 2 | 2 | 2 | 2 |
| `--json` boolean only | 2 | **0** | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| `--format` without a `json` choice | 1 (`benchmark report`, `text,markdown`) | 1 | **0** | 0 | 0 | 0 | 0 | 0 | 0 |
| Neither (prose-only) | 72 | 72 (backlog for #4674, below) | 49 | 33 | 23 | 18 | 13 | 8 | **5 (all exempt / deferred)** |

The first #4674 batch swept the grouped-subcommand families -- `mfr` (7),
`spec` (5), `placement fix/nudge/snap/align/distribute` (5), `zones
add/batch/fill/hv-keepout` (4), `benchmark run/compare` (2) -- and added the
`json` choice to `benchmark report`, closing the `format-nojson` bucket.

The second batch swept the 16 mutating `sch` leaves.

The third batch finished the four families that already spoke JSON on most
of their leaves but still had prose-only holdouts -- `datasheet` (3), `lib`
(3), `parts` (2), `pcb` (2).

The fourth batch swept the environment/integration singles -- `config`,
`ipc status/connect/push-routes`, `mcp setup` (5) -- finishing the `ipc`
family outright and finishing `mcp` (`mcp serve` is exempt).

The fifth batch swept the board-artifact producers -- `board-metrics`,
`create-pcb`, `panel`, `report generate`, `screenshot` (5).

The sixth batch swept the board-improvement / rule-derivation drivers --
`optimize-placement`, `optimize-traces`, `route-auto`, `reason`,
`creepage-export-rules` (5).

The seventh and final batch swept the multi-stage orchestrators -- `build`,
`pipeline`, `stitch` (3). **The #4674 backlog is now empty**: the 4 leaves
still in the audit's `prose-only` bucket are the 4 documented exemptions.
The route workstream has since exposed its existing `--format` through `kct
route` (which, since #7017, hands its argv straight to `route_cmd`'s parser);
its staged output still has the qualification described below.
`tests/test_format_json_sweep_orchestrators.py` pins that bucket against
exactly that list, so a new prose-only leaf fails a test rather than silently
re-opening the backlog.

Issue #4543 closed the `--json`-only bucket by adding `--format {text,json}`
alongside the existing `--json` on both commands (outer parser, forwarding
shim, and inner parser), and did the same for the 7 `footprint generate`
shape subparsers (`soic/qfp/qfn/chip/sot/dip/pin-header`) plus the
passthrough's top-level `--list --json` — the de-facto `--json` surfaces that
bypass `parser.py` entirely (`cli/__init__.py` hands raw argv to
`footprint_generate.main`).

Note on `kct placement refine`: its `--json` is a **JSON API mode** flag
(read commands from stdin, write JSON responses to stdout), not a plain
output format. `--format json` selects the same machine interface for the
session; the alias is still exact — the two spellings are equivalent — but
the help text says "JSON API mode" rather than "output format".

### Inner-only / dead surfaces (documented, not user-facing)

The CLI has a two-layer architecture: `parser.py` defines the user-facing
tree, and `commands/*.py` shims re-serialize parsed args into standalone
inner-module parsers. Some inner `--json`/`--format` flags are therefore not
reachable through `kct`:

- `sch_symbol_info.py` `--json` — inner only; the user-facing `kct sch info`
  contract is `--format {text,json}`, translated by `commands/schematic.py`.
- `mfr.py` `mfr rules --json` — **retired** (first #4674 batch): the flag was
  a dead surface, unreachable through `kct` because the shim rebuilds
  `sub_argv` from outer args and the outer `kct mfr rules` had no
  machine-output flag. `kct mfr rules --format json` is now wired end-to-end
  (outer parser → shim → inner parser) and the inner `--json` boolean was
  removed rather than aliased — it never shipped on any reachable surface.
- `route_cmd.py` `--format` — reachable through `kct route` since #5348. Since
  #7017 `kct route` is a passthrough (`cli/__init__.py` hands its raw argv to
  `route_cmd.main`, like `footprint generate`), so every `route_cmd` flag is
  user-facing; the audit resolves the `route` stub to `route_cmd._route_parser`
  (`parser.resolve_passthrough`). See "Routing output" below for the scope of
  its structured diagnostics.

## Classification of the 72 prose-only subcommands

This issue owns the exemption classification; implementing the machine paths
is the separate mechanical sweep **#4674**.

### Exempt — no machine-output flag warranted (4)

| Command | Why exempt |
|---|---|
| `interactive` | Interactive REPL session; no single machine payload to emit. |
| `mcp serve` | Long-running server; the machine contract *is* the MCP protocol. |
| `run` | Executes a user-supplied Python script with kct's interpreter; stdout belongs to the script — the wrapper must not impose a format. |
| `footprint generate` (outer stub) | Argv passthrough; the real machine surface lives on the passthrough shape subparsers, which have `--format json` as of #4543. |

### Routing output — structured diagnostics with staged progress

`kct route --format json` now reaches the existing routing-diagnostics formatter.
For boards with placement-invalid nets, the final attempt summary also contains
`placement_disposition`, including early outcomes. When all requested nets complete
and verified DRC alone fails, the same JSON object carries `exit_code: 3`,
`output_written`, and `summary.failure_reason: "post_route_drc"` on both layer
paths. This flag controls diagnostic payloads; routing progress and all strategy paths are not yet normalized to the
general single-document stdout contract. Callers must not treat parser flag
coverage alone as proof that the entire stream is one JSON document. See the
[route reference](cli.md#routing-around-invalid-placement) for disposition scope.

The detailed `kct route --format json` document includes `summary` (with
`nets_requested`, `nets_routed` and `verdict`), `successful_routes`,
`failed_routes`, `suggestions` and `placement_disposition` (Issue #6277).
Direct routing and default layer escalation emit this form. Consumers should
also accept a document with only `exit_code` and `verdict`. Dry runs, early
validation exits and some completed escalation runs emit this shorter form.
For example, `--no-auto-layers --adaptive-rules` can finish routing and emit
only `{"exit_code":0,"verdict":"success"}`. When verified post-route DRC is the
sole failure, adaptive routing with either layer setting keeps the top-level
`exit_code` and `verdict` and adds the routing summary with
`failure_reason: "post_route_drc"`. A run killed by `--timeout` prints no document.

The detailed document also carries a `grid` object -- the routing grid the run
actually built (Issue #6875):

| Key | Meaning |
|-----|---------|
| `requested_mm` | Pitch asked for: the explicit `--grid` value, or the `--grid auto` selection |
| `used_mm` | Pitch actually routed on |
| `cols`, `rows`, `layers`, `cells` | Grid dimensions; `cells = cols * rows * layers` |
| `selection` | `"explicit"` (`--grid 0.1`) or `"auto"` (`--grid auto`) |
| `coarsened` | `true` only when the adaptive cell cap replaced the requested pitch (never for `kct route` since #6741) |
| `coarsened_reason` | Why it was coarsened, else `null` |

The text output's `Grid:` line names the same pitch and selection
(`Grid: 0.1mm pitch (explicit), 501x401x2 = 401,802 cells`). An explicit grid
whose cell count would pass the backend's ceiling (20,000,000 cells on Python,
100,000,000 on C++, counted at the largest layer count the run would try) stops
with an error before routing; `--force` routes at the requested pitch anyway.

The detailed document also carries a `backend` object -- which router backend
actually ran and why (Issue #11609):

| Key | Meaning |
|-----|---------|
| `active` | Backend that ran: `"cpp"` or `"python"` |
| `available` | Whether the native C++ extension was loadable in this process |
| `version` | Backend version string from `router.backend_info` (e.g. `"1.0.0"` or `"pure-python"`) |
| `unavailable_reason` | Present when `active == "python"` and `available` is `false`; explains why the C++ extension could not be loaded |
| `forced` | `true` when `active == "python"` because `--backend python` was explicitly requested (omitted otherwise) |

`summary.verdict` is `"success"` (exit 0), `"unverified"` (exit 10) or
`"failed"` (any other non-zero exit). `"unverified"` means the post-route DRC
and/or the stranded-pour check did not complete: `--timeout` ran out;
kicad-cli crashed, was killed or hit its per-call DRC timeout (Issue #6724);
or the pour completion loop raised internally (Issue #10710).
The board is saved but not verified, so run `kct check` on it before
manufacturing. It only ever replaces a would-be exit 0 (Issue #6273; see the
[`kct route` exit-code ladder](cli.md#kct-route-ladder)).

On any finishing path — a direct attempt with all escalation disabled (for
example `--layers 2` alone) or the default layer escalation —
`summary.failure_reason` is `"post_route_drc"` when all requested nets routed,
the saved board passed the connectivity check, and post-route DRC is the sole
failure. The command exits 3 and `summary.verdict` is `"failed"`. Other
exit-3 causes omit the key (Issue #10049). Before Issue #10057 the default
`--auto-layers` path alone returned exit 0 with `summary.verdict` set to
`"success"` and no `failure_reason` for this case; scripts that accepted
exit 0 there now see exit 3. Treat both `summary` and the reason as
optional. When a clean board is required, run
`kct check <routed.kicad_pcb> --drc-only` on the saved board after any final copper edits.

Every default route also builds a report-only `RoutingPlan` (tile-level
demand/capacity/overflow from the tile-based global-routing pass) written
as a `<output_stem>.routing_plan.json` sidecar and surfaced under the
`routing_plan` key in `--format json` output when built -- dense-package
boards via the two-phase global pass, every other board via the plan
stage `route_all_negotiated` runs up front (Issue #5520). Pass
`--no-routing-plan` to suppress both the stage and the key. See
[`routing-plan.md`](routing-plan.md) for the schema (Epic #5510 Phase 1).

### Sweep backlog for #4674 — should gain `--format {text,json}`

Read-only/reporting commands should emit their report as JSON; mutating
commands should emit a JSON change-summary (precedent: `kct sch tidy`,
`kct sch cleanup-wires`, `kct pcb sync-netlist` all do).

**Done (first #4674 batch, 24 surfaces):** `mfr list/info/rules/compare/`
`export-dru/apply-rules/validate`, `spec init/validate/status/decide/check`,
`placement fix/nudge/snap/align/distribute`, `zones add/batch/fill/`
`hv-keepout`, `benchmark run/compare`, plus the `json` choice on
`benchmark report` (the former `format-nojson` holdout).
`tests/test_format_json_sweep.py` guards these surfaces.

**Done (second #4674 batch, 16 surfaces):** the mutating `sch` family --
`add-bypass-cap`, `add-component`, `add-junction`, `add-label`,
`add-no-connect`, `add-pull-resistor`, `add-wire`, `disconnect`,
`insert-inline`, `reconnect-pin`, `replace`, `set-footprint`,
`set-label-direction`, `set-reference`, `set-symbol-property`, `set-value`.

Unlike the grouped families, each of these lives in its own inner module, so
they share one wrapper -- `src/kicad_tools/cli/sch_json.py` -- rather than 16
hand-written JSON writers. It brackets the existing prose implementation:
in JSON mode the prose is captured and discarded, the inner module's
`record(...)` / `append(...)` calls accumulate the per-command change
summary, and exactly one document is printed. Captured stderr is replayed
after the document (and becomes the `error` value when the exit code is
non-zero), so the exit codes and the diagnostics both survive unchanged.
The shared envelope is:

```json
{
  "command": "add-junction",
  "schematic": "board.kicad_sch",
  "dry_run": true,
  "success": true
}
```

plus the command's own keys (e.g. `changed` / `not_found` / `files_modified`
for the `set-*` batch commands, `planned` / `placed` for the `add-*`
placement commands). `commands/schematic.py`'s own "file not found" guard
runs before any inner module, so it emits the same `{"error": ...}` document
itself. `tests/test_format_json_sweep_sch.py` guards these 16 surfaces
(outer flag, both shim shapes, emission, determinism, error documents, and
that `--dry-run` still writes nothing).

**Done (third #4674 batch, 10 surfaces):** the prose-only holdouts inside
four families whose other leaves already spoke JSON --
`datasheet cache/convert/download`, `lib create-symbol-lib/`
`create-footprint-lib/generate-footprint`, `parts cache/sync-catalog`,
`pcb export-dsn/import-ses`. Each emits one document keyed by `command`
plus that command's own summary (`cleared` / `action` for the two cache
commands, `layers`/`nets`/`components`/`omissions` for `export-dsn`,
`wires`/`vias` for `import-ses`, `path`/`file_size_bytes`/`source` for
`download`). Three details worth reusing:

- The three `lib` commands are **unimplemented placeholders** that exit 2.
  Under JSON the non-implementation *is* the payload
  (`{"implemented": false, "error": ..., "tracking_issue": ...}`) so a
  caller can tell "not implemented" from a crash without scraping stderr;
  the exit code is unchanged.
- `datasheet convert` writes markdown to stdout when no `-o` is given, so
  in JSON mode it carries the conversion under a `markdown` key; with
  `-o` it reports `output` and omits `markdown`.
- `parts cache` is the one swept surface whose *inner* parser has its own
  subparsers. Its per-action subparsers declare `--format` with
  `argparse.SUPPRESS` as the default, so an unspecified flag on the
  action cannot clobber the value parsed by the `cache` parser
  (`kct parts cache --format json stats` and
  `kct parts cache stats --format json` both resolve to json).

`commands/pcb.py`'s shared "file not found" guard runs before every `pcb`
handler, so — like the `sch` shim in batch 2 — it now emits the same
`{"error": ...}` document; that closes the hole for the ~20 `pcb` leaves
that already had `--format json`. `tests/test_format_json_sweep_families.py`
guards these 10 surfaces.

**Done (fourth #4674 batch, 5 surfaces):** the environment/integration
singles — the leaves that report on or configure `kct`'s *surroundings*
rather than a board file: `config`, `ipc status/connect/push-routes`,
`mcp setup`. This finishes the `ipc` family outright and finishes `mcp`
(`mcp serve` is exempt, above). Shapes:

| Command | Document |
|---|---|
| `config` | `{"command": "config", "action": "show"\|"paths"\|"init"\|"get"\|"set", …}` — `show` carries `sections` (`{section: {key: {value, source}}}`) plus `native_backends` (`{backend: {available, version}}`); `paths` carries `project_config`/`user_config` (`{path, exists}`, project also `search_filenames`); `init` carries `path`/`scope`/`created`; `get` carries `key`/`section`/`option`/`value`/`source`; `set` carries the same plus `applied: false` and the `toml` snippet to paste |
| `ipc status` | `{"command": "status", "socket", "connected", "kicad_version", "instances", "open_documents", "success"}` |
| `ipc connect` | `{"command": "connect", "socket", "connected", "kicad_version", "success"}` |
| `ipc push-routes` | `{"command": "push-routes", "pcb", "net_filter", "tracks", "vias", "dry_run", "pushed", "success"}` (`socket` once resolved) |
| `mcp setup` | `{"command": "setup", "client", "config_path", "dry_run", "written", "replaced", "server", "success"}`; `--client codex\|opencode` (#5953) also carry `unchanged` (re-run was a no-op, so `written` is false), `server_name` (`"kct"`) and, for opencode, `opencode_schema` (`"v2"`\|`"v1"`); `--client claude-code` (#6418) carries `scope` (`"user"`\|`"project"`), `method` (`"claude-cli"`\|`"json-merge"`), `unchanged`, `server_name` (`"kicad-tools"`), `legacy_config` (path of a stale `~/.claude/mcp.json` entry, else null) and `cli_error` (why the `claude` CLI route fell back, else null); an unparseable existing config yields `success: false` plus `error`, exit 1 |

Two conventions this batch establishes for the remaining long tail:

- **`set`-style commands that only *advise*** (`kct config set` prints the
  TOML to paste rather than writing it) must say so structurally —
  `"applied": false` — so a machine caller cannot mistake exit 0 for a
  persisted change.
- **Text-mode prose is preserved verbatim**, including the several `ipc`
  failure paths that print *without* an `Error:` prefix. The shared
  `_fail(...)` helper in `commands/ipc.py` takes a `text_lines` override
  for exactly that reason; copy it rather than normalizing prose in a
  formatting-only batch.

`kct ipc push-routes` reaches its "PCB parser not available." branch for
every existing board, because it imports `kicad_tools.pcb.parser` — a
module that has never existed (dead since #2363). The JSON path turns that
into a visible `{"error": …, "success": false}` document; the underlying
wiring bug is tracked separately in #4788 and is out of scope for this
sweep. `tests/test_format_json_sweep_env.py` guards these 5 surfaces and is
written to pass both before and after #4788 is fixed.

**Done (fifth #4674 batch, 5 surfaces):** the board-artifact producers — the
singles that turn a board or schematic into a *file on disk*:
`board-metrics`, `create-pcb`, `panel`, `report generate`, `screenshot`.
Shapes:

| Command | Document |
|---|---|
| `board-metrics` | `{"command": "board-metrics", "mode": "single"\|"all", "dry_run", "boards": [{"slug", "status", "output_path", "metrics"}], "success"}` — `metrics` is the board's full `board.json`; `output_path` is `null` under `--dry-run` |
| `create-pcb` | `{"command": "create-pcb", "schematic", "output", "board": {width_mm, height_mm, layers}, "components_found", "placement": {skipped, placed, failed[], warnings[]}, "nets": {assigned, missing_footprints[]}, "summary", "dry_run", "saved", "success"}` |
| `panel` | `{"command": "panel", "input", "output", "grid": {rows, cols, spacing_mm, spacing_x_mm, spacing_y_mm}, "board_count", "tabs", "cut_method", "vcut_layer", "tab_width_mm", "tab_count", "frame", "frame_space_mm", "vscore_clearance_mm", "vscore_clearance_source", "mfr", "vscore_supported", "warnings", "tooling_holes", "fiducials", "success"}` (`vcut_layer`, `vscore_clearance_mm`, `vscore_clearance_source` and `mfr` are `null` unless `--cut vcut`; `vscore_clearance_source` is `"cli"` for `--vscore-clearance`, `"fab"` for the resolved fab profile's published figure, or `"unsourced_default"` when that fab publishes none; `mfr` is the resolved fab profile (`null` with an explicit `--vscore-clearance` and no `--mfr`); `spacing_mm` is the resolved gap -- 0 for a butted V-cut panel -- or `null` when the two axes differ; `frame_space_mm` is `null` without `--frame`; `vscore_supported` is `false` when the resolved fab's docs say it offers no V-scoring (e.g. `oshpark`; `warnings` then also carries a message suggesting `--cut mousebite`), otherwise `null`; `warnings` lists gapped V-cut seams, copper too close to a score line and that unsupported-fab notice) |
| `report generate` | `{"command": "generate", "input", "manufacturer", "output_dir", "project_name", "report_path", "pdf_path", "data_source": "auto-collect"\|"data-dir"\|"skeleton", "figures": {generated, skipped_reason}, "success"}` |
| `screenshot` | `{"command": "screenshot", "input", "output", "width_px", "height_px", "layers_rendered", "success"}` -- `--baseline-save DIR` replaces the render keys with `baseline: {saved, sidecar, renderer: {kicad_cli, cairosvg}, options, width_px, height_px}`; `--baseline-compare DIR` (issue #6912) emits `{"command", "input", "baseline", "status": "identical"\|"changed", "drift_fraction", "changed_pixels", "total_pixels", "success"}`, or `status: "renderer_mismatch"` with `differences: [{field, baseline, current}]`, no drift keys, `success: false` and a non-zero exit when the baseline's renderer versions, render options or dimensions differ; a missing/corrupt baseline is the usual `{"error", "success": false}` |
| `board-view overview\|net\|layers\|crop` (issue #6316) | `{"command": "board-view", "view", "input", "output", "net", "units": "mm", "frame": "board-relative"\|"sheet-absolute", "board_origin_mm": [x, y], "frame_note", "window_mm": [x0, y0, x1, y1], "width_px", "height_px", "px_per_mm", "pad_labels_drawn", "title", "color_key", "pours_drawn": false, "unfinished_net_count", "missing_link_count", "missing_links": {net: [{"from", "to", "from_mm", "to_mm", "length_mm"}]}, "pour_advisory": [{"net", "open_connections", "islands", "zone_layers"}], "caveat", "success"}` — every coordinate is in `frame`; `board_origin_mm` is the sheet position of the board-relative (0, 0), so sheet-absolute = board-relative + origin; `missing_links` holds exactly the nets `kct check`'s connectivity rule reports, one entry per open connection; `pour_advisory` holds the pour nets that rule treats as advisory (no link); `outline_error` appears only when the board outline could not be read |
| `board-view list` | the same document without the image keys (`output`, `window_mm`, `width_px`, `height_px`, `px_per_mm`, `pad_labels_drawn`, `title`, `color_key`, `pours_drawn`); JSON is this view's default format |

Three conventions this batch adds:

- **The envelope is not the artifact.** `board-metrics` already printed a
  JSON *artifact* (`board.json`) under `--dry-run`; `--format json` wraps a
  distinct run envelope around it (`boards[].metrics`) rather than
  overloading the artifact's schema, and text mode still prints the bare
  artifact. A command whose normal output is already JSON should do the
  same — the document describes the *run*, the artifact keeps its own
  contract. `metrics.generated_at` is the one deliberately volatile field
  (it belongs to the board.json contract), so determinism is asserted
  modulo that key.
- **`boards[].metrics.layout_quality` (issue #9594).** The board.json
  artifact gained an additive optional `layout_quality` block (track/ground
  via split, corner counts, track length, outline area, diff-pair skew),
  bound to the selected PCB's `sha256`. It flows through the envelope's
  `boards[].metrics` unchanged; boards whose PCB is not selectable omit it.
  Field reference: `docs/board-json-schema.md` → `layout_quality`.
- **Producers say whether they produced.** Anything that can run without
  writing (`--dry-run`) reports it structurally: `saved`/`output_path`
  rather than exit 0 alone.
- **Third-party stdout chatter must be diverted, not trusted.**
  `report generate` calls into a data collector, a figure generator, and
  WeasyPrint — the last of which prints a multi-line "install my native
  libraries" banner *on stdout* when they are missing, which would corrupt
  the single-document contract on any machine without them. A
  `stdout_to_stderr_when(as_json)` context manager captures those regions
  and replays them on stderr; reach for it in any leaf that calls
  third-party code it does not own. It started as a per-module private
  helper here and was promoted in the seventh batch — import the shared
  `format_options.stdout_to_stderr_when` rather than making a new copy.

`tests/test_format_json_sweep_artifacts.py` guards these 5 surfaces.

**Done (sixth #4674 batch, 5 surfaces):** the board-improvement /
rule-derivation drivers — the singles that take an existing board and derive
an improvement or an enforceable rule set from it: `optimize-placement`,
`optimize-traces`, `route-auto`, `reason`, `creepage-export-rules`. Shapes:

| Command | Document |
|---|---|
| `optimize-placement` | `{"command": "optimize-placement", "pcb", "output", "strategy", "seed_method", "max_iterations", "board": {width_mm, height_mm, components, nets}, "mode": "evaluate"\|"optimize", "scores": {…}, "feasible", "infeasible_detail", "iterations", "wall_time_s", "interrupted", "overlaps_remaining", "allow_infeasible", "dry_run", "saved", "written_to", "success"}` — `scores` is `{"current": …}` under `--dry-run` and `{"initial", "final"}` otherwise; each score is `{total, feasible, breakdown}` with the breakdown taken straight off the cost dataclass. The `--dry-run` document additionally carries `"wirelength_estimators": {centre_anchored_mm, pad_anchored_mm, delta_mm, delta_pct, scored, pads_available, pad_count}` — the same layout measured both ways (issue #4831 M5); `scored` names the one the objective used (`--pad-anchored-wirelength` switches it), the other is report-only and `delta_pct` is `null` when the centre-anchored estimate is 0. Both documents carry `"decoupling": [{net, cap, pin, distance_mm}, …]` — each decoupling cap's assigned IC supply pin and its distance in the scored (`--dry-run`) or written placement, empty when the board has no cap/supply-pin structure or the `decoupling` weight is 0 (issue #6020). Under `--route-check` the optimize document also carries `"route_check": {enabled, budget, stages: [{stage, skipped, accepted, incumbent, candidate, note}], routes_run, route_wall_time_s, accepted_stage, warnings}`; each `incumbent`/`candidate` is `{nets_routed, nets_requested, completion, drc_errors, exit_code, wall_time_s, reproducible, error}`, and `route_wall_time_s` / `wall_time_s` are volatile. The key is absent without the flag (issue #6234). The optimize document also carries `"snap_silk_repair"`: `null` when the decoupling snap moved nothing, else `{affected, moved, unresolved: [{reference, status, reason}], error}` — the references whose silkscreen text was re-anchored after the snap, and any it had to leave in place (issue #6256). It also carries `"silk_fix"`: the default silk-legalisation pass's `{applied, manufacturer, total_fixed, total_moved, unresolved: [{kind, item, detail}], board}` summary (Issue #9799), or an `{applied: false, error}` document when the pass could not run; `null` under `--no-silk-fix` or when no manufacturer profile resolved |
| `optimize-traces` | `{"command": "optimize-traces", "pcb", "output", "net_filter", "net_pattern", "optimizations": {merge_collinear, eliminate_zigzags, convert_45_corners, remove_jogs, compress_staircase, pull_tight, shorten_detours, chamfer_size_mm}, "drc_aware", "manufacturer", "layers", "copper_oz", "stats": {nets_optimized, nets_rolled_back, segments_before, segments_after, segment_reduction_pct, corners_before, corners_after, length_before_mm, length_after_mm, length_reduction_pct, drc_errors_before, drc_errors_after, nets_touched: [net], per_net: [{net, segments_before, segments_after, length_before_mm, length_after_mm, rolled_back, changed}]}, "dry_run", "saved", "written_to", "success"}` — with `--voltage-map` the document also carries `voltage_map` and `creepage_skipped: [{net_a, net_b, count}]` (issue #8300); `stats.per_net` has one entry per optimized net; `stats.nets_touched` lists the nets whose geometry actually changed (`changed` per net; issue #8299); `-v/--verbose` prints the same data as a per-net table in text mode (issue #7065) |
| `route-auto` | `{"command": "route-auto", "pcb", "output", "strategy", "dry_run", "nets": [...], "nets_requested", "nets_routed", "success"}` — one `nets[]` entry per requested net in request order: routed entries carry `success`/`partial`/`strategy_used`/`metrics`/`segments_written`/`warnings`/`pads_connected`/`pads_total`/`error`/`alternative_strategies` (plus `rolled_back`/`rolled_back_to_pass` when a regressing pass was undone -- such an entry reports `success: false`, and `resumed: true` for a net skipped because the `--resume` checkpoint already completed it, Issue #5945; a partial or failed entry also carries `unrouted` + `unrouted_diagnosis`, the `kct route` congested/blocked/unclassified schema, unless `--diagnose-unrouted-budget 0`, Issue #6001), `--dry-run` entries carry the preview (`would_route`, `via_drill_mm` + `via_drill_source`, …). Under `--lint-gate` the document also carries `lint_gate` (below) and, on a rollback, every routed entry reports `success: false` with `lint_gate_rolled_back: true`. When the default silk-legalisation pass ran on the published output the document also carries `"silk_fix"`: `{applied, manufacturer, total_fixed, total_moved, unresolved: [{kind, item, detail}], board}` (Issue #9799); the key is absent when the run publishes no new copper, the lint gate rolls back the board, no manufacturer profile resolves, or `--no-silk-fix` is set |
| `reason` | `{"command": "reason", "pcb", "output", "dry_run", "warnings", "drc": {ran, source, …}, "board": {…}, "mode": "prompt"\|"analyze"\|"export-state"\|"auto-route", …, "success"}` — plus the mode's own payload: `prompt`, `analysis`, `state` + `state_output`, or `auto_route` (`attempted`/`routed`/`nets[]`) with `saved`/`written_to` |
| `creepage-export-rules` | `{"command": "creepage-export-rules", "project", "pcb", "dru", "voltage_map", "standard", "pollution_degree", "material_group", "hv_threshold_v", "dru_floor_mm", "domains", "net_domains", "nets_assigned", "rules": [{name, condition, min_mm}], "bridging_exemptions", "dru_block", "dry_run", "written", "skipped_reason", "success"}` — `dru_block` is carried only on the `--dry-run` path (mirroring the prose that prints it instead of writing it) |

### `kct creepage` pair rows: the `witness` object

Every conductor and board-edge row of `kct creepage --format json` carries a
`witness` key (Issue #8301), always on (no flag). It names where the row's
measured distance was taken:

```json
"witness": {
  "point_a_mm": [x, y],
  "point_b_mm": [x, y],
  "item_a": "R1.1",
  "item_b": "segment:949b22c8-…"
}
```

Board-edge rows (`kind == "edge"`) add boundary attribution keys (Issue #10966):

```json
"witness": {
  "point_a_mm": [x, y],
  "point_b_mm": [x, y],
  "item_a": "U1.1",
  "item_b": "Edge.Cuts",
  "edge_boundary": "interior_contour",
  "edge_contour_id": "cutout@(118.5,110.0)",
  "external_perimeter_clearance_mm": 9.0,
  "external_perimeter_point_a_mm": [x, y],
  "external_perimeter_point_b_mm": [x, y]
}
```

- **Coordinates** are board millimetres rounded to 4 decimals. The points are
  straight-line closest points (`nearest_points`), so
  `|point_a_mm - point_b_mm|` equals the row's `clearance_mm` to within
  rounding. On a slot-detour row (`creepage_mm` > `clearance_mm`) they mark
  the clearance gap, **not** the detour path.
- **Item labels** name the copper item nearest each point on the row's layer:
  a pad is `REF.pin`; otherwise `segment:<uuid>`, `via:<uuid>` or
  `zone:<uuid>`. When the uuid is missing the label is the bare kind
  (`segment`, `via`, `zone`). A board-edge row's `item_b` is `Edge.Cuts`.
- **Board-edge attribution (`kind == "edge"` only, Issue #10966):**
  - `edge_boundary` is `"external_perimeter"`, `"interior_contour"`, or
    `"unclassified"`.
  - `external_perimeter_clearance_mm` is the straight-line distance (mm,
    rounded to 4 decimals) from the net's copper union to the external
    perimeter ring(s). It is present when `edge_boundary` is
    `"external_perimeter"` or `"interior_contour"`, and omitted when
    `"unclassified"`. It is informational only: `clearance_mm`,
    `creepage_mm`, and `pass` still gate on the full `Edge.Cuts` geometry,
    and no electrical/floating status is inferred for interior contours.
  - `edge_contour_id` names the single closed Edge.Cuts ring the witness
    point lies on (Issues #10891, #11086). A lone exterior ring is
    `"perimeter"`. Multiple exterior rings use `"exterior@(x,y)"` and
    interior rings use `"cutout@(x,y)"`, where `(x,y)` is the centre of
    the ring's bounding box in mm, rounded to one decimal place. When
    rings share the same ID, each gets a one-based suffix, for example
    `"cutout@(30.0,30.0)#1"` and `"cutout@(30.0,30.0)#2"`. The ordinal
    follows bounding-box order, with normalized ring geometry breaking ties.
    Reordering or reversing Edge.Cuts segments preserves the IDs. Unique
    IDs keep their original spelling. The field is present exactly when
    `edge_boundary` is `"external_perimeter"` or `"interior_contour"`.
    A witness point that lies on more than one ring (a shared vertex) is
    `"unclassified"` and carries no ID.
  - `external_perimeter_point_a_mm` / `external_perimeter_point_b_mm` are the
    closest points (mm, 4 decimals) between the net's copper union and the
    external perimeter: the copper side and the perimeter side. Present
    exactly when `external_perimeter_clearance_mm` is, and
    `|point_a - point_b|` equals it to within rounding.
  - `edge_boundary_note` is a short reason string present only when
    `edge_boundary` is `"unclassified"` (for example, non-closing or branched
    `Edge.Cuts` linework, or a witness point shared by an external perimeter
    and an interior contour, or by several contours).

A conductor row whose binding layer is an inner copper layer adds three
top-level keys (Issue #10984). They are emitted together or not at all:

```json
"witness_layer_location": "internal_copper_layer",
"net_pair_outer_face_copper_gaps": {
  "F.Cu": {
    "direct_gap_mm": 1.0,
    "point_a_mm": [x, y],
    "point_b_mm": [x, y],
    "item_a": "segment:949b22c8-…",
    "item_b": "zone:0f3a51d2-…"
  },
  "B.Cu": {"status": "no common pair"}
},
"net_pair_outer_face_copper_gaps_basis": "net-wide geometric, direct same-face copper distances; not a surface path around a slot, not a through-air path around a sidewall, and not a solid-insulation qualification"
```

- **Outer-face copper gaps (`kind == "conductor"` with an inner `layer` only,
  Issue #10984):** present exactly when the row's binding layer is a copper
  layer other than `F.Cu` / `B.Cu`. Board-edge rows, conductor rows bound on
  an outer face, and a pair whose net number the board's net table does not
  declare omit all three keys.
  - `witness_layer_location` is the constant `"internal_copper_layer"`: the
    row's `witness` points into the laminate, so the outer faces are
    reported separately.
  - `net_pair_outer_face_copper_gaps` has exactly two entries, keyed
    `"F.Cu"` and `"B.Cu"`; a face is never omitted. Each face is either
    `{direct_gap_mm, point_a_mm, point_b_mm, item_a, item_b}` — the
    straight-line closest approach between the two nets' whole copper on
    that face (net-wide, not only the binding pair's items), with the
    4-decimal rounding and item-label convention of the bullets above, so
    `|point_a_mm - point_b_mm|` equals `direct_gap_mm` to within rounding —
    or `{"status": "no common pair"}` when either net has no copper there.
  - `net_pair_outer_face_copper_gaps_basis` is the constant string naming
    what the numbers are: net-wide geometric, direct same-face copper
    distances — not a surface path around a slot, not a through-air path
    around a sidewall, and not a solid-insulation qualification.
  - The block is informational only and never gates (Issue #10984): `pass`,
    `margin_mm`, `creepage_mm`, `gate_pass` and the exit code stay those of
    the binding (inner-layer) measurement, whatever a face's
    `direct_gap_mm` is. Rows that share a net pair carry the same block.
- **Which pair each row reports:**
  - main rows: the binding layer's pair;
  - the extra `board` row added for a waived minimum (Issue #8232): the
    winning masked variant, so it does not name the waived pair (a
    `same_footprint` row `D6.1->D6.2` and its extra `board` row can name
    different items);
  - `attach_zone` rows: the gating pair behind the row's own
    `clearance_mm` / `creepage_mm`; `residual_witness_mm` is unchanged and is
    still the residual midpoint.
- An item can sit a few µm from its point (the masked-variant boundary of the
  #8232 difference geometry), so the label is the right item to inspect, not a
  containment guarantee.

The default table adds one block of its own (Issue #10984): under a conductor
row that carries the outer-face keys, all three table renderers print

```
    outer-face direct copper gaps (net-wide, same-face):
      F.Cu: 1.0000 mm segment -> segment
      B.Cu: 2.5000 mm segment -> segment
      (geometric direct distances; not a surface path around a slot, not a through-air path around a sidewall, not a solid-insulation qualification)
```

with no flag. There is one line per entry of `net_pair_outer_face_copper_gaps` —
`<face>: <direct_gap_mm> mm <item_a> -> <item_b>` to 4 decimals, or
`<face>: no common pair` — then the fixed basis note. The block reports; it
never changes the row's `Result`.

`--witness` adds a `Witness` column to all table renderers (standard, manual
`--min`, and selected-pair). Conductor rows render `x,y item_a -> item_b`, and
a conductor row with an inner binding layer ends its cell with
`(internal witness)`. Board-edge rows append a boundary label and
`[edge point bx,by]`, the nearest point on the governing Edge.Cuts linework.
On classified rows, the label includes the contour ID and the cell ends with
the distance and closest points to the external perimeter. An unclassified
row gives the reason in the label and ends at the governing edge point. These
two cells show both forms.

```text
11.000,9.000 pad -> Edge.Cuts (interior contour cutout@(20.0,10.0)) [edge point 19.000,9.000], external perimeter 9.000 mm [11.000,9.000 -> 11.000,0.000]
11.000,9.000 pad -> Edge.Cuts (unclassified: Edge.Cuts linework does not close into simple rings) [edge point 15.000,9.000]
```

With `witness` removed, the JSON is identical to the pre-#8301 shape, except
that a conductor row with an inner binding layer keeps the three outer-face
keys above (Issue #10984).

### `kct creepage`: the `assembly_clearance` block

With `--assembly-clearance`, `--package-leads FILE`, or a
`<board>.package-leads.json` beside the board (Issue #11438), the document
gains two top-level keys and nothing else changes: `pairs` keeps the PCB
copper measurement, `passed` and `gate_passed` now also require that no
assessed package pin pair fell below its clearance, and `board_passed` is the
copper verdict on its own (the raw, waiver-blind result `passed` reported
before the lead screen existed).

```json
"board_passed": true,
"assembly_clearance": {
  "status": "fail",
  "basis": "assembly_clearance evaluates through-air distance between mapped conductor solids only; molded-package surface creepage requires separate evidence.",
  "point_frame": "board mm in the pairs[].witness frame; z above the footprint's copper face",
  "pin_pair_count": 2,
  "assessed_count": 2,
  "failing_count": 2,
  "unassessed_count": 0,
  "pin_pairs": [
    {
      "footprint": "Q1",
      "pin_pair": ["1", "2"],
      "nets": ["OUTER1", "HV_MID"],
      "status": "fail",
      "applicable_clearance_mm": 3.0,
      "clearance_source": "derived",
      "air_clearance_mm": 2.75,
      "margin_mm": -0.25,
      "point_a_mm": [15.65, 11.0, 1.0],
      "point_b_mm": [18.4, 11.0, 1.0],
      "solid_a": "pin1_shoulder",
      "solid_b": "pin2_shoulder",
      "pass": false,
      "model": {
        "path": "${KIPRJMOD}/to247_leads.step",
        "sha256": "…64 hex digits…",
        "geometry_basis": "nominal_step",
        "description": "STEP FILE_DESCRIPTION text",
        "source": "the declaration's source citation"
      }
    }
  ]
}
```

- **One row per component pin pair** whose pads bridge an audited net pair
  (a `conductor` row of `pairs`), in both the full census and a `--pair` /
  `--pair-groups` selection. `pin_pair` and `nets` follow the pin order;
  `nets` is the pair's two distinct net names.
- **`applicable_clearance_mm`** is the pair's derived
  `required_clearance_mm` (`clearance_source: "derived"`), or `min_mm` when
  no `--standard` was given (`"manual (--min)"`). The creepage requirement
  never screens the leads: the measurement is through air.
- **An assessed row** carries `air_clearance_mm` (the exact minimum distance
  between the two pins' mapped solids, 4 decimals), `margin_mm`,
  `point_a_mm` / `point_b_mm` (the closest points on `solid_a` / `solid_b`),
  and `pass`. `status` is `"pass"` or `"fail"`; a failing row sets
  `status`, `passed`, `gate_passed` and the exit code, whatever the copper
  rows say and whatever `--waive-same-footprint` waived.
- **An unassessed row** has `status: "unassessed"`, `pass`, `air_clearance_mm`
  and `margin_mm` null, no points or solids, and a `reason` with a `detail`:
  `missing_pin_assignments`, `single_fused_solid`, `no_model`,
  `non_portable_model`, `model_missing`, `model_unreadable`, or
  `non_planar_step_geometry`. When mapped conductor solids contain curved
  STEP geometry (such as bent-lead `CIRCLE` or `CYLINDRICAL_SURFACE` faces)
  and the optional `models` extra (Open CASCADE) is installed, the pair is
  assessed via exact B-rep minimum distance and witness points rather than
  left unassessed. If the `models` extra is not installed or Open CASCADE
  cannot establish a minimum for the complete conductors, the row retains
  `reason: "non_planar_step_geometry"` and `detail` distinguishes a missing
  `models` extra from a solver failure. An unassessed row never fails the
  exit code and never counts as a pass: with no failing row and at least one
  unassessed, the block's `status` is `"unassessed"` while `board_passed`
  stays `true`.
- **`model`** is present whenever the declared model was read (assessed or
  not): a project-relative `path`, the file's SHA-256, the declared
  `geometry_basis` (`nominal_step` for a nominal body, `manufacturer_min` for
  one built at the guaranteed worst-case dimensions), the STEP header
  `description` when present, and the declaration's `source` when given.
- **`point_frame`** states where the points live: the same board millimetres
  as `pairs[].witness`, with `z` measured from the footprint's copper face
  (positive in front of `F.Cu`, negative behind `B.Cu`).

Without the flag and the sidecar the document carries neither key, and a run
is byte-identical to before Issue #11438.

### `--lint-gate` verdict (`kct route`, `kct route-auto`)

With `--lint-gate` (Issue #6054) the command's single document gains
`lint_gate: {status, reason, strict, summary, introduced, rejected_board,
output_restored, waivers}`. `status` is `pass`, `rolled_back` (routing
introduced blocking findings), `error` (the routed board could not be linted;
also rolled back) or `skipped` (no routed board was written). `summary` and
`introduced` are the `kct check --diff` shapes, over the merged `kct check` +
`kct detect-mistakes` findings. On a rollback `exit_code` (when present) is 3
and `success` (when present) is `false`. The two lint runs write nothing to
stdout.

### Physical power completion

`kct stitch board.kicad_pcb --net GND --complete --via-size 0.6 --drill 0.3 --format json` uses the shared
`kicad_tools.stitching.complete_power_connections` transaction. Omit `--net` to
select the board's plane nets. It requires Shapely and native KiCad 10; choose the
CLI with `--kicad-cli` and a new evidence directory with `--evidence-dir`.

Success has `success_scope: "physical_power_connections"`, `success: true`,
`exit_code: 0`, `target_nets`, integer `vias_added`, `output_sha256`, and
`evidence_dir`. Every target pad must belong to one physical component after
native refill, with no native target-net opens. Existing pad bonds and routed
copper survive, different-net pad components are rejected, and final native
violation/open identities may not exceed the saved input's no-refill baseline.
Existing unrelated findings remain visible; `--drc-strict` requires zero findings.
This is not complete manufacturing or circuit signoff.

Failure returns nonzero with `success: false` and an error naming the retained
evidence directory. The input PCB remains unchanged. Evidence includes full
`saved`, `before` (native refill), `proposed`, and `candidate` (native refill)
boards, authored constraints, native commands/reports, pad components, hashes,
and proposal diagnostics. A refill-only success promotes the measured filled
bytes even if it adds no via. Reusing an evidence directory is refused. Acceptance evidence is persisted before
PCB promotion. If only the final status update fails after promotion, success
includes `evidence_finalization_error`; the retained `accepted` record still
identifies the validated candidate and output hash. Unique staging and a sibling
commit lock serialize cooperating stitch publishers. Source bytes and context
are checked again after evidence persistence, immediately before promotion;
a detected concurrent edit is preserved and causes rejection. KiCad lock
checks are advisory, so this is not an atomic comparison against arbitrary
noncooperating editors. A retained `.stitch.lock` requires inspection before
manual removal; lock-cleanup failures after a successful commit are reported
as `publisher_lock_cleanup_error`.

Run completion in the original project directory: `--output`, dry runs, blanket,
thermal and micro-via modes are not supported by this transaction. Native
project/rules and project-local footprint libraries are preserved; unresolved
or escaping relative library paths are refused with evidence. Installed library
availability findings remain part of the native report. Ordinary stitching keeps
its documented `geometry` scope and does not claim physical power completion.

Three conventions this batch adds or reinforces:

- **A mode with no single-document form is refused, not half-emitted.**
  `kct reason --interactive` is a stdin/stdout dialogue; combining it with
  `--format json` emits `{"error": …}` and exits 2 rather than pretending
  to have a payload. Prefer this over silently ignoring the flag when only
  *part* of a command is interactive (a whole-command exemption belongs in
  the table above instead).
- **Volatile fields are named, not hidden.** `optimize-placement` reports
  `wall_time_s`; like `board-metrics`'s `generated_at` it is the one field
  determinism is asserted modulo.
- **The `stdout_to_stderr_when` diversion is now the standard treatment**
  (third use, after `report generate`): `route-auto` and `reason --auto-route`
  drive the negotiated router, whose per-iteration progress log goes to
  **stdout**. It is captured and replayed on stderr so the JSON stream stays
  parseable. Any leaf that calls the router, a collector or third-party code
  needs it.

`tests/test_format_json_sweep_drivers.py` guards these 5 surfaces.

**Done (seventh #4674 batch, 3 surfaces — the last):** the multi-stage
orchestrators — the leaves that drive many other commands to completion:
`build`, `pipeline`, `stitch`. Shapes:

| Command | Document |
|---|---|
| `build` | `{"command": "build", "spec", "project_dir", "output_dir", "mfr", "step", "dry_run", "force", "schematic", "pcb", "routed_pcb", "manufacturing_output", "steps": [{step, success, message, output_file, elapsed_s}], "counts": {total, succeeded, failed}, "wall_time_s", "exit_code", "success"}` |
| `pipeline` | `{"command": "pipeline", "input", "pcb", "project", "schematic", "mfr", "layers", "layer_count", "step", "dry_run", "force", "best_effort", "steps": [{step, success, skipped, warning, message}], "counts": {total, succeeded, skipped, warnings}, "commit": {requested, created}, "audit": {gate, verdict, reasons} \| `null`, "exit_code", "success"}` |
| `stitch` | `{"command": "stitch", "pcb", "output", "mode": "stitch"\|"blanket"\|"thermal", "target_nets", "nets_auto_detected", "manufacturer", "via_size_mm", "drill_mm", "detected_layers", "stackup_inferred_nets", "fallback_nets", "strict_model_error", "pads_found", "already_connected", "vias_added": [...], "vias_added_count", "micro_vias_placed", "traces_added": {total, straight, dogleg, extended_escape}, "via_in_pad_filtered", "hole_to_hole_rejected", "connectivity_fallback": [...], "needs_routed_fanout": [...], "pads_skipped": [...], "obstacle_breakdown", "dry_run", "saved", "drc": {requested, strict, ran, status, passed, error_count, warning_count, unconnected_item_count, reason}, "success_scope": "geometry", "exit_code", "success"}` |

Three conventions this batch adds or reinforces:

- **Stitch geometry and native DRC have separate verdicts.** `success` retains
  its geometry meaning (vias placed or pads already connected), explicitly
  identified by `success_scope: "geometry"`. `--drc` remains diagnostic and
  does not change the geometry exit code. `--drc-strict` implies `--drc` and
  exits nonzero unless native DRC has zero errors, warnings and unconnected
  items. Both flags check unchanged boards. Dry runs skip DRC and cannot pass
  the strict gate. The JSON `exit_code` always matches the process exit code.
  `drc.ran` means execution and report parsing succeeded; `status` is `passed`,
  `failed` (findings), or `not_run`. `passed` and all three counts are null when
  no report was parsed, with `reason` explaining absence, execution/parsing
  failure or dry-run skipping. A passed DRC is not full manufacturing signoff.
- **The document is the complete ledger, not the prose's excerpt.** `stitch`'s
  text summary caps via lists at 10 entries and skipped-pad lists at 5 (`...
  (N more)`); the JSON document carries every entry, because a machine caller
  must not have to re-run with different flags to see the pads a run could not
  place. `len(vias_added) == vias_added_count` is asserted in the tests.
  Each via's `layers` describes its physical barrel span; standard vias use
  `["F.Cu", "B.Cu"]`. The separate `target_layer` records the requested or
  inferred plane contact (for example `"In2.Cu"`). An inner-plane target does
  not request a blind via. Explicit micro-vias retain their adjacent-layer span.
- **A multi-step run reports the ledger, not just the verdict.** All three
  emit one entry per executed step with that step's own classification —
  including `pipeline`'s `skipped` / `warning` axes, which its exit code
  cannot express (exit 2 means "best-effort partial", not "which step").
  `build` names `elapsed_s` / `wall_time_s` as volatile (the `board-metrics`
  `generated_at` treatment) so determinism is asserted modulo them. All three
  also carry `exit_code` alongside `success`, so a caller reading a captured
  document never has to correlate it with a separately recorded `$?`.
- **The `stdout_to_stderr_when` diversion is now shared machinery.** It was
  copied into three CLI modules across batches 5-6; rather than making a
  fourth copy, this batch promoted it to
  `format_options.py::stdout_to_stderr_when` and repointed the three existing
  call sites. All three orchestrators need it — the rich `Console` /
  `Progress` ledger, every generator script's streamed stdout, and the
  kicad-cli DRC pass all write to stdout.

One drive-by fix this batch had to make: `kct build`'s success/failure verdict
was computed *inside* the `if not args.quiet:` summary block, so
`kct build --quiet` exited 0 even when a step failed. That could not ship
alongside a document whose `"success": false` would then contradict its own
exit code, so the verdict is hoisted out of the guard (prose unchanged).

`tests/test_format_json_sweep_orchestrators.py` guards these 3 surfaces, the
promoted helper, and the now-closed backlog.

**`pipeline`'s `audit` key carries the audit gate's own verdict** (Issue
#11813). The audit step is classified from the `verdict` in the JSON document
`kct audit` (or `kct check` for a PCB-only input) prints, never from its exit
code: both commands exit 2 for every failing verdict, which the pipeline used
to read as "completed with warnings" and report a not-ready board as passed.
`audit.verdict` is `ready`, `warning` or `not_ready` (`kct check`'s `pass` /
`fail` / `incomplete` are mapped onto those), `audit.gate` names the command
that produced it and `audit.reasons` lists why it is not `ready`, in the
gate's terms (`["1 ERC error(s)"]`). A not-ready audit is still soft: the
audit step's `success` stays `true`, report and export still run, and neither
`exit_code` nor `success` changes (#1403). An agent that needs the audit's
conclusion therefore reads `audit.verdict`, or the `audit` step's `message`,
never `success`. `audit` is `null` when the step did not run, ran as a dry
run, or failed as a tool (exit code 1): then the step's `success` is the only
signal, exactly as before.

The ERC step is likewise settled by a gate rather than an exit code: after
`fix-erc` exits 0 the pipeline runs ERC a second time, and only a run with no
blocking error leaves the step reading `fixed by fix-erc`. Its `steps` entry
carries the outcome of that second run in `message` and `success`.


### Exact-grid wire-stub repair

`kct sch fix-wire-stubs design.kicad_sch [--dry-run] [--format text|json]`
repairs the root schematic and its child sheets. The default applies repairs;
`--dry-run` previews them without writing. JSON uses the envelope above and
adds `planned`, `applied`, and `skipped` arrays. Each action identifies the
sheet, wire UUID, endpoint index (0=start, 1=end), original endpoints, target
pin, target position, axis, and grid-step count. Skipped actions include a
`reason`; a preview always has an empty `applied` array.

Only existing exact-grid detector findings qualify. Repairs must extend a
straight wire outward toward a uniquely nearest pin with no intervening
connections or competing extensions. Ambiguous findings remain unchanged.
Missing sheets, unresolved library definitions, and unsupported multi-unit or
alternate-body pin geometry fail before any file is written. Repeated references
to one child file are processed once, using that
file's embedded library definitions. Unchanged files are never rewritten.


### `voltage-map-merge` envelope document

`kct voltage-map-merge forward.json reverse.json -o envelope.json
[--format text|json]` (#9582) merges per-scenario voltage maps into one
envelope map written to the output path (an ordinary `--voltage-map`
sidecar); `--format json` additionally emits the run summary on stdout.
Shapes:

| Command | Document |
|---|---|
| `voltage-map-merge` | Success: `{"command": "voltage-map-merge", "inputs": [path, …], "output", "nets", "pair_bounds", "route_understated_pairs": [{nets, census_dv, route_dv}], "success": true}` — `nets` / `pair_bounds` count the written envelope's non-reserved net keys and generated `_pair_bounds` entries; `route_understated_pairs` carries the pairs the stderr warning names (the #4411 signed-collapse route-consumer gap), so machine consumers need not scrape stderr. Failure: `{"command": "voltage-map-merge", "error", "success": false}` with unchanged exit codes — including a scenario that spells one net two ways normalising together (`/VCC` and `VCC`), which is refused naming both spellings instead of silently dropping one potential (issue #9665) |
| `converter-isolation` | `converters[]` records the ordered MPN, pin groups, per-scenario and overall instantaneous peaks, unresolved terminals, declared working stress, continuous ratings, withstand tests, per-rating comparisons and status. Exit 0 for all within rating, 1 for exceeded or unqualified boundaries, 2 with an `error` document for invalid input. |
| `transient-pair-stress` | Success (#11273): the report itself — `{"command": "transient-pair-stress", "schema_version": 1, "capture_class", "insulation_rule_applied": false, "units": {"voltage": "V", "time": "s"}, "coverage": {sample_count, first_time_s, last_time_s, duration_s, min_step_s, max_step_s}, "conventions": {row_index, tie_rule, dv_sign}, "inputs": {captures: [{path, sha256, columns, channels_used, rows, case_id}], mapping, time_column, case_column, reference: {kind, name, note}}, "pairs": [{nets, channels, max_abs_dv, witness: {row_index, time_s, dv_signed, tie_count, case_id, nodes: {net: {channel, value, capture}}}, range_bound: {a_min, a_max, b_min, b_max, max_a_minus_min_b, max_b_minus_min_a, max_abs_dv}, range_bound_excess, ranges}], "success": true}`. Failure: `{"command": "transient-pair-stress", "error", "success": false}`, exit 1, nothing written (an `-o` target included) — a mapped channel missing from every capture or present in more than one, a net mapped from two channels, mixed runs, differing sample sets between captures, non-numeric or non-finite samples, non-monotonic or duplicate time, fewer than two samples, a missing or unknown reference |
| `transient-device-stress` | Success (#11485): the report itself — `{"command": "transient-device-stress", "schema_version": 1, "units", "conventions", "inputs": {spec: {path, sha256}, capture_override}, "devices": [{id, case_id, case_column, capture: {path, sha256, rows, columns}, channels, declared_units, current_sign_convention, capture_case_temperature_c, coverage: {sample_count, first_time_s, last_time_s, duration_s, min_step_s, max_step_s, median_step_s}, forward_quadrant_sample_count, peak_forward_power: {row_index, time_s, vds_v, id_a, vd_v, vs_v, id_raw, power_w, tie_count, case_id, capture} \| null, reverse_conduction: {sample_count, peak_power, energy_j}, terminal_energy: {forward_terminal_energy_j, reverse_conduction_energy_j, negative_terminal_energy_j, net_terminal_energy_j}, power_threshold: {power_threshold_w, above_threshold_sample_count, total_span_duration_s, spans: [{start_row, end_row, start_time_s, end_time_s, duration_s, sample_count, peak_power_w, peak_row, prev_time_s, next_time_s}]} \| null, soa: {status, points, vds_max_v, case_temperature_c, pulse_duration_s, domain_v, in_domain_sample_count, max_ratio_witness, exceeded_sample_count, exceedance_spans, worst_exceedance_witness, peak_power_exceedance_witness, vds_max_exceedance: {exceeded_sample_count, witness}, undefined_domain: {below_min_count, above_max_count, below_min_witness, above_max_witness}} \| null, model_assumptions, information_gaps: [{code, message}]}], "summary": {devices, devices_with_information_gaps, devices_exceeding_soa}, "success": true}`. `soa.status` is `exceeds_soa` \| `undefined_domain` \| `within_soa_unqualified` \| `within_soa`. Failure: `{"command": "transient-device-stress", "error", "success": false}`, exit 1, nothing written (an `-o` target included) — a missing or unreadable spec or capture, a duplicate CSV header, no devices or a duplicate device id, a missing channel, a channel collision within a device or a `drain_current_channel` shared by two devices on one capture, a missing or unknown sign convention or unit, a missing, mixed or mismatched `case_id`, non-numeric or non-finite samples, non-monotonic or duplicate time, fewer than two samples, a non-positive `power_threshold_w`, a malformed SOA polyline |

### `kct transient-rearm-check` document

`kct transient-rearm-check CAPTURE.csv RULE.json [--format text|json]`
(Issue #11278) checks a time-aligned CSV capture for a fresh command edge on
each channel's own command signal after every fault re-arm, against a rule
file that declares the fault, arm, channels and timing tolerance. Shapes:

| Command | Document |
|---|---|
| `transient-rearm-check` | Success: `{"command": "transient-rearm-check", "capture": {path, sha256, rows, signals}, "rule": {path, sha256, fault, arm, channels, timing_tolerance_s}, "conventions": {crossing_time, rows}, "epochs": [{epoch, fault_time_s, fault_row, arm_time_s, arm_row, end_time_s, end_row, channels: [{channel, verdict, reason, detail, fault_time_s, arm_time_s, command_time_s, command_row, output_time_s, output_row, command_in_epoch, command_held_from_capture_start, indeterminate_edge, sample_interval_s: {arm, command}, crossing_rows: {fault, arm, command, output}, witness: [{row, time_s, fault, arm, command, output}]}]}], "summary": {epochs, channels, pass, fail, indeterminate, not_enabled}, "verdict", "exit_code", "success": true}` — `verdict` is `fail` | `indeterminate` | `pass` (a fail outranks an indeterminate) and `exit_code` equals the process exit code: 0 when every enabled channel passes, 1 on any `fail`, 2 when nothing fails but a channel is `indeterminate`. Row indices are 0-based data rows; crossing times are the later sample of the inactive→active pair. Failure: `{"command": "transient-rearm-check", "error", "success": false}` with exit 1 — a refused rule or capture produces no report |

### `kct creepage-coverage` document

`kct creepage-coverage OLD NEW --peers peers.json [--pair-groups G]
[--pair A B] [--state NAME=MAP] [--fail-on-missing] [--format text|json]`
(Issue #10909) is the read-only coverage preflight for a grouped creepage
review: it lists the nets whose copper changed between the two boards and the
changed-net/peer pairs the selection leaves without a measurement. Shapes:

| Command | Document |
|---|---|
| `creepage-coverage` | Success: `{"command": "creepage-coverage", "old", "new", "fail_on_missing", "states": [name, …], "peer_groups": {group: [net, …]}, "changed_nets": [net, …], "required_pairs": [[changed net, peer], …], "required_pair_count", "requested_pair_count", "missing_pairs": [{nets: [changed net, peer], reason, states: [name, …], detail}], "missing_pair_count", "complete", "success": true}` — `reason` is exactly one of `not_requested`, `missing_voltage`, `absent_conductor`; `states` lists the selected states the reason applies to (every state for the first and last, the states lacking a potential for `missing_voltage`; `[]` when no `--state` was given). `success` reports that the check ran; the verdict is `complete`, and the exit code follows `fail_on_missing` (0 unless a pair is missing **and** the flag was given, then 2). Failure: `{"command": "creepage-coverage", "error", "success": false}` with exit 1 |

### `kct creepage-compare` document

`kct creepage-compare BEFORE AFTER [--fail-on-unavailable] [--format text|json]`
(Issue #11268) diffs two saved `kct creepage --format json` reports of a board
revision -- the pairs it resolved, made fail or pushed further under their
requirement -- and measures nothing: no board is read, no census is re-run.
Shapes:

| Command | Document |
|---|---|
| `creepage-compare` | Success: `{"command": "creepage-compare", "before", "after", "fail_on_unavailable", "comparable", "comparable_reasons": [token, …], "assumption_diffs": [{key, reason, before, after}], "scope": {before: {mode, requested_pair_count}, after: {mode, requested_pair_count}, "differs"}, "before_summary": {pair_count, failing_net_pair_count}, "after_summary": {pair_count, failing_net_pair_count}, "creepage": block, "clearance": block, "regression", "unavailable_count", "success": true}` — a block is `{metric, scored, failing_before, failing_after, resolved: [entry, …], newly_failing: [entry, …], worsened: [entry, …], improved: [entry, …], unavailable: [entry, …], unchanged_failing}`, and `scored` is false when neither report carries that metric's requirement (a manual `--min` census never thresholds clearance). An entry is `{metric, net_a, net_b, kind, relationship, before: side, after: side}` with `side` = `{layer, measured_mm, required_mm, margin_mm, item_a, item_b, waived, [footprint, pads]}` or `null` on a side that did not measure the pair; an `unavailable` entry adds `reason` (exactly one of `requirement_differs`, `not_measured_before`, `not_measured_after`, `standard_differs`, `voltage_map_differs`) and `detail`. `scope.mode` is `full_census` or `selected_pairs`. `success` reports that the comparison ran; the verdict is `regression`, and the exit code is 2 when it is true, or when a comparison is unavailable **and** the flag was given, else 0. Failure: `{"command": "creepage-compare", "error", "success": false}` with exit 1 |


## Findings: the shared, versioned locator shape

`kct check`, `kct drc`, `kct detect-mistakes` and `kct net-status`
(`--format json`) carry a top-level `schema_version` (int, currently `1`) and a
`findings` array; the MCP `measure_clearance` result carries the same two keys
(Issue #8015). Each entry follows
`src/kicad_tools/data/schemas/finding.schema.json`:

| field | meaning |
|---|---|
| `rule_id`, `severity`, `message` | what was found |
| `refs` | reference designators involved (`["U1", "C5"]`) |
| `pads` | `REF.PAD` strings (`["U1.3"]`); the owning refs are also in `refs` |
| `nets` | net names |
| `point` | `[x, y]` mm or `null` |
| `bbox` | `[x0, y0, x1, y1]` mm or `null` (set when a finding has two or more locations) |
| `layer` | layer name or `null` |
| `waived` | acknowledged by a waiver |

**Coordinate frame.** `point`/`bbox` are millimetres in the KiCad *file*
frame (y grows downward), the frame KiCad displays. Verified per emitter:
`kct check` and `kct drc` already report file-frame coordinates;
`detect-mistakes` measures on the loaded board (board-relative, Edge.Cuts
origin subtracted), so its adapter adds the board origin back. The legacy
`mistakes[].location` key is left unchanged (board-relative); use `findings`.
`kct net-status` (`PadInfo.position`) and `measure_clearance` (`location`) are
also board-relative -- both read the loaded `PCB` -- so their adapters add
`PCB.board_origin` back too; the legacy `unconnected_pads[].position` and
`location` keys stay board-relative. Checked on a board whose Edge.Cuts starts
at (100, 100) with `U1` at `(at 115 115)`: `kct detect-mistakes --format json`
reports `mistakes[].location == [15.0, 15.0]` and `findings[].point ==
[115.0, 115.0]`. `PCB.board_origin` is the Edge.Cuts minimum corner;
`setup.aux_axis_origin` plays no part in the loader's frame, so it does not
shift any finding.

`kct net-status` emits one finding per incomplete / unrouted net
(`net_status.incomplete`, `net_status.unrouted`; `point` is the first
unconnected pad, `bbox` spans two or more, `severity` is `info` for
plane/pour-advisory nets and `error` otherwise) and one `net_status.stranded`
finding per net with copper reaching no pad (`point` is `null`). Complete nets
emit nothing. `measure_clearance` emits one `measure_clearance.clearance`
finding when `passes_rules` is false (`point`/`layer` at the closest approach,
`refs`/`pads` from the two closest elements) and an empty `findings` array
otherwise.

**Compatibility policy.** Additive fields keep the same `schema_version`.
A renamed, removed or retyped field, or a changed meaning, bumps
`schema_version`; the previous version is documented here for one minor
release. Existing per-command keys (`violations`, `mistakes`, ...) are
unaffected by this model. `kct net-status` and the MCP `measure_clearance`
adapters are not yet part of the model.

## Interop note (survey idea 7)

A stable machine-output contract is the enabling precondition for external
agents (e.g. copperhead) delegating routing/DRC/LVS/tapeout to `kct`: with
`--format json` canonical, an orchestrator can invoke any covered subcommand
and parse a predictable payload instead of scraping prose. As of #4674's
seventh batch the prose-only backlog is closed, so the contract now holds:
**covered commands emit a single JSON document on stdout**, with the four
exemptions and the staged `route` diagnostics qualification above. `route` now
accepts the flag through both entry points, but its parser coverage does not
establish that stronger whole-stream contract. No separate issue tracks idea 7; it rode
on this note plus #4674.

## Rules for new commands

1. Machine output = `--format` with a `json` choice. Never a new `--json`.
2. Reuse `format_options.py` helpers; call `normalize_format_alias` right
   after `parse_args` if the command carries the legacy alias.
3. If the command goes through a `commands/*.py` shim, forward `--format`
   explicitly and keep the outer/inner parsers in sync (see
   `tests/test_cli_parser_drift.py` for the bug class this prevents).
4. JSON goes to stdout as a single document; human/progress chatter goes to
   stderr or is suppressed in JSON mode.
