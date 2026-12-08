/**
 * Build-time loader for the frozen fleet-router referee measurement
 * (`benchmarks/external/fleet_routers/results.json`, issue #6335; narrative in
 * `benchmarks/external/fleet_routers/verdict.md`).
 *
 * Exposes both the full fleet comparison table (for `/benchmarks`) and per-board
 * referee lookups (for `04 // SIGN-OFF & ROUTER REFEREE` on board detail pages).
 */
import { existsSync, readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const MODULE_DIR = dirname(fileURLToPath(import.meta.url));

export interface FleetRouterRow {
  tool: "input" | "kct" | "tracemaker" | "fastroute";
  board: string;
  outcome: string;
  wallS: number | null;
  timedOut: boolean;
  lostConstraintsCount: number;
  connectionsRouted: number | null;
  connectionsTotal: number | null;
  drcErrors: number | null;
  drcWarnings: number | null;
  unconnected: number | null;
  kctCheckErrors: number | null;
  kctErrorsByRule: Record<string, number>;
  viaInPadErrors: number;
  inSync: boolean | null;
  viaCount: number | null;
  wirelengthMm: number | null;
  cleanPass: boolean | null;
}

export interface FleetBoardVerdict {
  boardId: string;
  input?: FleetRouterRow;
  kct?: FleetRouterRow;
  tracemaker?: FleetRouterRow;
  fastroute?: FleetRouterRow;
}

export interface FleetRefereeData {
  kctRevision: string;
  kicadCliVersion: string;
  manifestSha256: string;
  wallCapS: number;
  seed: number;
  threads: number;
  tracemakerCommit: string;
  fastrouteCommit: string;
  startedUtc: string;
  boards: FleetBoardVerdict[];
}

function resultsJsonPath(): string {
  const fromCwd = resolve(
    process.cwd(),
    "..",
    "benchmarks",
    "external",
    "fleet_routers",
    "results.json",
  );
  if (existsSync(fromCwd)) return fromCwd;
  return resolve(
    MODULE_DIR,
    "..",
    "..",
    "..",
    "benchmarks",
    "external",
    "fleet_routers",
    "results.json",
  );
}

function normalizeRow(raw: Record<string, unknown>): FleetRouterRow {
  const score = (raw.score as Record<string, unknown> | null) ?? null;
  const completion = (score?.completion as Record<string, unknown> | null) ?? null;
  const drc = (score?.drc as Record<string, unknown> | null) ?? null;
  const kctCheck = (score?.kct_check as Record<string, unknown> | null) ?? null;
  const sync = (score?.sync as Record<string, unknown> | null) ?? null;
  const rulesRaw = (kctCheck?.errors_by_rule as Record<string, number> | null) ?? {};
  const rules: Record<string, number> = {};
  for (const [k, v] of Object.entries(rulesRaw)) {
    if (typeof v === "number") rules[k] = v;
  }
  const lost = Array.isArray(raw.lost_constraints) ? raw.lost_constraints.length : 0;

  return {
    tool: raw.tool as FleetRouterRow["tool"],
    board: String(raw.board ?? ""),
    outcome: String(raw.outcome ?? "unknown"),
    wallS: typeof raw.wall_s === "number" ? raw.wall_s : null,
    timedOut: Boolean(raw.timed_out),
    lostConstraintsCount: lost,
    connectionsRouted:
      typeof completion?.connections_routed === "number"
        ? completion.connections_routed
        : null,
    connectionsTotal:
      typeof completion?.connections_total === "number"
        ? completion.connections_total
        : null,
    drcErrors: typeof drc?.errors_total === "number" ? drc.errors_total : null,
    drcWarnings: typeof drc?.warnings === "number" ? drc.warnings : null,
    unconnected: typeof drc?.unconnected === "number" ? drc.unconnected : null,
    kctCheckErrors:
      typeof kctCheck?.error_count === "number" ? kctCheck.error_count : null,
    kctErrorsByRule: rules,
    viaInPadErrors: rules.via_in_pad ?? 0,
    inSync: typeof sync?.in_sync === "boolean" ? sync.in_sync : null,
    viaCount: typeof score?.via_count === "number" ? score.via_count : null,
    wirelengthMm:
      typeof score?.wirelength_mm === "number" ? score.wirelength_mm : null,
    cleanPass: typeof score?.clean_pass === "boolean" ? score.clean_pass : null,
  };
}

let cached: FleetRefereeData | null | undefined;

export function loadFleetReferee(): FleetRefereeData | null {
  if (cached !== undefined) return cached;
  const path = resultsJsonPath();
  if (!existsSync(path)) {
    cached = null;
    return null;
  }
  try {
    const parsed = JSON.parse(readFileSync(path, "utf8")) as Record<string, unknown>;
    const env = (parsed.environment as Record<string, unknown>) ?? {};
    const budgets = (env.budgets as Record<string, unknown>) ?? {};
    const pins = (env.pins as Record<string, Record<string, unknown>>) ?? {};
    const rawRows = Array.isArray(parsed.rows)
      ? (parsed.rows as Record<string, unknown>[])
      : [];

    const byBoard = new Map<string, FleetBoardVerdict>();
    for (const raw of rawRows) {
      const row = normalizeRow(raw);
      if (row.board === "08") continue; // unbuilt stub, excluded from gallery
      let entry = byBoard.get(row.board);
      if (!entry) {
        entry = { boardId: row.board };
        byBoard.set(row.board, entry);
      }
      if (row.tool === "input") entry.input = row;
      else if (row.tool === "kct") entry.kct = row;
      else if (row.tool === "tracemaker") entry.tracemaker = row;
      else if (row.tool === "fastroute") entry.fastroute = row;
    }

    cached = {
      kctRevision: String(env.kct_revision ?? "").slice(0, 12),
      kicadCliVersion: String(env.kicad_cli_version ?? "10.0.6"),
      manifestSha256: String(env.manifest_sha256 ?? "").slice(0, 12),
      wallCapS: typeof budgets.wall_cap_s === "number" ? budgets.wall_cap_s : 600,
      seed: typeof budgets.seed === "number" ? budgets.seed : 1,
      threads: typeof budgets.threads === "number" ? budgets.threads : 1,
      tracemakerCommit: String(pins.tracemaker?.commit ?? "").slice(0, 8),
      fastrouteCommit: String(pins.fastroute?.commit ?? "").slice(0, 8),
      startedUtc: String(env.started_utc ?? ""),
      boards: [...byBoard.values()].sort((a, b) => a.boardId.localeCompare(b.boardId)),
    };
    return cached;
  } catch {
    cached = null;
    return null;
  }
}

/** Look up a demo board's frozen referee row by slug (e.g. `06-diffpair-test` -> `06`). */
export function fleetRefereeForSlug(slug: string): FleetBoardVerdict | null {
  const match = /^(\d{2})-/.exec(slug);
  if (!match) return null;
  const data = loadFleetReferee();
  if (!data) return null;
  return data.boards.find((b) => b.boardId === match[1]) ?? null;
}
