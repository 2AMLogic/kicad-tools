# kicad-tools agent guide

kicad-tools (`kct`) builds, checks and exports KiCad designs headlessly. This
primer is the same for every agent harness. Run `kct agent-guide --harness
<harness>` for skill invocation examples in your harness's syntax, and
`kct <command> --help` for any command's details.

## 1. Core workflow

Work board by board, and keep each step's output as a file you can re-check:

1. **Schematic**: write or generate the `.kicad_sch`, then run ERC: `kct erc <sch>`.
2. **PCB**: `kct create-pcb <sch>`. For an existing board, run
   `kct sync <pro> --analyze`, preview with `kct sync <pro> --apply --dry-run`,
   then apply with `kct sync <pro> --apply --confirm`.
3. **Place**: `kct placement check <pcb>`, then `kct optimize-placement <pcb>`.
4. **Route**: `kct route <pcb>` stops after 90 s and prints the open nets and
   a `--resume` command (`--timeout 0` = no limit); `kct net-status <pcb>`
   lists what is left. For your own copper (fingers, fan-outs, buses) write an
   items file (`kct probe --help`), check it with `kct probe <pcb> <items>`, then
   `kct apply <pcb> <items> --checked` writes it only if every item passes,
   keeps a backup, and refuses if the board changed underneath; a later
   `kct route <pcb>` keeps that copper fixed and routes the open connections.
   `route-link --probe` remains the single-link form.
5. **Fill zones**: `kct zones fill <pcb>`.
6. **Check, engine 1**: `kct check <pcb> --mfr <fab>`.
7. **Check, engine 2**: the native DRC gate, run as the block in section 3.
8. **LVS / sync**: `kct validate --sync --lvs --schematic <sch> --pcb <pcb>`.
9. **Export**: `kct export <pcb> --mfr <fab>` writes Gerbers, BOM, CPL and a report.

## 2. The JSON contract

Every command that takes `--format json` writes exactly one JSON document to
stdout. Progress and warnings go to stderr. Parse stdout with a strict JSON
parser. Never scrape the text output, which is for humans and can change. An
empty stdout with a non-zero exit code means the command failed; the reason
is on stderr.

## 3. Sign-off: two engines, no partial credit

A board is manufacturable only when all of these hold:

- `kct check <pcb> --mfr <fab>` reports **0 errors**;
- the native DRC gate exits **0**, run whole from the board's directory:

      rm -f drc_report.json
      kicad-cli pcb drc --refill-zones --severity-error --exit-code-violations \
        --format json --output drc_report.json <pcb> &&
      jq -e '((.violations | map(select(.severity == "error")) | length) == 0)
        and ((.unconnected_items | length) == 0)' drc_report.json

- **100%** of nets are routed (`kct net-status <pcb>`);
- **0 sync drift**: `kct validate --sync --lvs --schematic <sch> --pcb <pcb>`.

Keep every flag: without `--exit-code-violations` kicad-cli exits 0 on a board
with errors. Exit 5 means the board failed; any other non-zero exit refuses it
too, usually because the DRC did not run. The two DRC engines catch different
mistakes, so one clean run is not enough. Never report 90% routed as done. If a
gate cannot run, say which one and why. Do not report the board as clean.

## 4. Wiring up a harness

Register the MCP server (`kct mcp serve`) with your harness. The command finds
the absolute `kct` path and merges into the existing config:

    kct mcp setup --client {claude-code,claude-desktop,codex,opencode}

Install the packaged `kct` skills, rendered for your harness
(`kct skills install --help` lists the supported harnesses):

    kct skills install --harness <harness>

<!-- per-harness -->
- `kct mcp setup --client <harness>` then `kct skills install --harness <harness>`
- skills land in `{{skills-dir}}`; invoke one as `{{skill:tapeout}} <board-path>`
- `{{skill:help}}` lists every skill; `{{skills-readme}}` explains the namespace
<!-- /per-harness -->

## 5. Pitfalls

- **Slow routing?** Run `kct build-native --check`. Look for
  `C++ backend: available` and exit code 0. Build a missing router with
  `kct build-native` for 10–100× faster routing. Placement and DRC can use
  Python fallbacks. Building their optional extensions requires a kicad-tools
  source checkout.
- **A stale `kct` on `PATH`.** `which -a kct` and `kct --version` show which
  install answers. Inside a project, prefer `uv run kct ...`.
- **`kicad-cli` hangs on macOS** (#5877). KiCad 10 scans `~/Documents` at
  startup and blocks forever when the host denies access. Wrap calls in a
  timeout. A hang means the second engine did not run, so the board is not
  signed off. Grant the terminal Documents access, or run `kicad-cli` from the
  `kicad/kicad:10.0` container.

## 6. When to look at the board

`kct board-view net <pcb> <net>` draws one net with mm axes, pad net labels
and its missing connections as dashed lines. `kct board-view overview <pcb>`
shows the whole board; `layers` and `crop` narrow it down. Axes are
board-relative, like `kct net-status <pcb>` positions; `kct check <pcb>`
locations are sheet-absolute, which `--absolute` selects.

- **Ask an image**: why is this net stuck, where could a via go, is the
  placement sensible, is one layer carrying everything.
- **Ask the exact tools**: clearances, widths, connectivity and counts.
  `kct check <pcb>`, `kct net-status <pcb>` and `kct board-view list <pcb>`
  compute them; a picture only suggests them.

What you read off an image is a hypothesis. Confirm it with those tools
before acting on it. Zone pours are not drawn unless you pass `--zones`;
`--drc-report`, `--net-classes` and `--compare <after.kicad_pcb>` add DRC
markers, net-class colours and a before/after pair.
