/**
 * Build-time extractor for the 4-Tab "Tapeout Dossier" Hardware Console.
 *
 * Reads committed board artifacts directly from `boards/<slug>/output/` and
 * probes staged static assets under `site/public/boards/<slug>/` so every tab
 * displays verified engineering data without runtime network waterfalls or
 * fabricated placeholders.
 *
 * Tabs backed by this record:
 *   01 // COPPER ⇄ SCHEMATIC — live KiCanvas PCB/Schematic + copper/assembly/3D plates
 *   02 // STACKUP & TIMING   — dielectric cross-section, impedance & skew bars
 *   03 // BOM & CPL          — filterable JLCPCB BOM + centroid table + SHA-256 hashes
 *   04 // SIGN-OFF & REFEREE — readiness checks, LVS pad bindings, firmware & router referee
 */
import { createHash } from "node:crypto";
import { existsSync, readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { fleetRefereeForSlug, type FleetBoardVerdict } from "./fleetReferee.ts";

export interface DossierPlate {
  id: string;
  label: string;
  group: "copper" | "assembly" | "3d";
  src: string;
}

export interface StackupLayer {
  name: string;
  kind: "copper" | "prepreg" | "core";
  thicknessMm: number;
  material?: string;
  epsilonR?: number;
  role?: string;
}

export interface NetSkewBar {
  net: string;
  lengthMm: number;
  deltaFromMinMm: number;
  clockDeltaMm?: number;
  impedanceSummary?: string;
  barPct: number;
}

export interface MatchGroupSummary {
  name: string;
  budgetSkewMm: number | null;
  minMm: number;
  maxMm: number;
  spreadMm: number;
  withinBudget: boolean;
  nets: NetSkewBar[];
}

export interface DiffPairSummary {
  pairName: string;
  protocol: string;
  posNet: string;
  negNet: string;
  posLengthMm: number;
  negLengthMm: number;
  skewMm: number;
  widthMm: number;
  gapMm: number;
  targetDiffOhm: number | null;
  barPct: number;
}

export interface NetClassSummary {
  name: string;
  netCount: number;
  traceWidthMm: number | null;
  clearanceMm: number | null;
  viaSizeMm: number | null;
  coupled: boolean;
  targetDiffOhm: number | null;
}

export interface StackupTimingData {
  stackupCode: string | null;
  copperLayers: number;
  totalThicknessMm: number | null;
  copperFinish: string | null;
  targetImpedanceOhm: number | null;
  impedanceTolerancePct: number | null;
  traceWidthMm: number | null;
  outerImpedanceOhm: number | null;
  innerImpedanceOhm: number | null;
  clockReference: string | null;
  clockLengthMm: number | null;
  clockToleranceMm: number | null;
  layers: StackupLayer[];
  matchGroups: MatchGroupSummary[];
  diffPairs: DiffPairSummary[];
  netClasses: NetClassSummary[];
}

export interface PlacementRow {
  designator: string;
  value: string;
  footprint: string;
  shortPackage: string;
  lcsc: string | null;
  mountType: "SMT" | "THT";
  midX: string;
  midY: string;
  rotation: string;
  layer: string;
}

export interface BomCplData {
  placements: PlacementRow[];
  uniqueBomLines: number;
  totalPlacements: number;
  smtCount: number;
  thtCount: number;
  topCount: number;
  bottomCount: number;
  manufacturer: string | null;
  kicadToolsVersion: string | null;
  bundleHashes: Array<{ label: string; file: string; sha256: string; sizeBytes?: number }>;
}

export interface LvsSummary {
  clean: boolean;
  copperBoundPadCount: number | null;
  labelMismatches: number;
  copperMismatches: number;
}

export interface FirmwareArtifact {
  path: string;
  sha256: string;
  sizeBytes: number;
}

export interface PreflightItem {
  name: string;
  status: string;
  message: string;
}

export interface SignoffRefereeData {
  lvs: LvsSummary | null;
  firmwareNote: string | null;
  firmwareArtifacts: FirmwareArtifact[];
  preflight: PreflightItem[];
  referee: FleetBoardVerdict | null;
}

export interface BoardDossier {
  slug: string;
  hasPcb: boolean;
  pcbHref: string | null;
  hasSchematic: boolean;
  schematicHref: string | null;
  plates: DossierPlate[];
  stackupTiming: StackupTimingData;
  bomCpl: BomCplData;
  signoff: SignoffRefereeData;
}

/** Parse RFC-4180 CSV lines (supporting double-quoted fields with commas). */
export function parseCsv(text: string): string[][] {
  const rows: string[][] = [];
  let row: string[] = [];
  let field = "";
  let inQuotes = false;

  for (let i = 0; i < text.length; i += 1) {
    const ch = text[i];
    if (inQuotes) {
      if (ch === '"') {
        if (text[i + 1] === '"') {
          field += '"';
          i += 1;
        } else {
          inQuotes = false;
        }
      } else {
        field += ch;
      }
    } else if (ch === '"') {
      inQuotes = true;
    } else if (ch === ",") {
      row.push(field.trim());
      field = "";
    } else if (ch === "\n" || ch === "\r") {
      if (ch === "\r" && text[i + 1] === "\n") i += 1;
      row.push(field.trim());
      if (row.some((c) => c.length > 0)) rows.push(row);
      row = [];
      field = "";
    } else {
      field += ch;
    }
  }
  if (field.length > 0 || row.length > 0) {
    row.push(field.trim());
    if (row.some((c) => c.length > 0)) rows.push(row);
  }
  return rows;
}

function readJsonSafe<T>(path: string): T | null {
  if (!existsSync(path)) return null;
  try {
    return JSON.parse(readFileSync(path, "utf8")) as T;
  } catch {
    return null;
  }
}

interface ParsedPcbGeometry {
  title: string | null;
  generalThicknessMm: number | null;
  copperLayerNames: string[];
  layerRoles: Record<string, string>;
  stackupLayers: StackupLayer[];
  copperFinish: string | null;
  netLengthsMm: Map<string, number>;
}

/**
 * Lightweight, single-pass extractor for KiCad `.kicad_pcb` S-expressions:
 * pulls copper layer definitions, `(setup (stackup ...))` dielectric/copper
 * thicknesses, top-level `(net N "NAME")` declarations, and routed `(segment ...)`
 * Euclidean copper lengths per net.
 */
export function parsePcbGeometry(pcbText: string): ParsedPcbGeometry {
  const title = pcbText.match(/\(title\s+"([^"]+)"\)/)?.[1] ?? null;
  const generalThicknessRaw = pcbText.match(/\(general[\s\S]*?\(thickness\s+([\d.]+)\)/)?.[1];
  const generalThicknessMm = generalThicknessRaw ? Number(generalThicknessRaw) : null;

  const layersBlock = pcbText.match(/\t\(layers\n([\s\S]*?)\n\t\)/)?.[1] ?? "";
  const copperLayerNames: string[] = [];
  const layerRoles: Record<string, string> = {};
  for (const m of layersBlock.matchAll(/\(\d+\s+"([^"]+\.Cu)"\s+([a-z]+)/g)) {
    copperLayerNames.push(m[1]);
    layerRoles[m[1]] = m[2];
  }

  // Extract `(stackup ...)` block if present
  const stackupLayers: StackupLayer[] = [];
  let copperFinish: string | null = null;
  const stackupStart = pcbText.indexOf("(stackup");
  if (stackupStart !== -1) {
    let depth = 0;
    let end = stackupStart;
    for (let i = stackupStart; i < pcbText.length; i += 1) {
      if (pcbText[i] === "(") depth += 1;
      else if (pcbText[i] === ")") {
        depth -= 1;
        if (depth === 0) {
          end = i + 1;
          break;
        }
      }
    }
    const stackupBlock = pcbText.slice(stackupStart, end);
    copperFinish = stackupBlock.match(/\(copper_finish\s+"([^"]+)"\)/)?.[1] ?? null;
    if (copperFinish === "None") copperFinish = null;

    for (const lm of stackupBlock.matchAll(/\(layer\s+"([^"]+)"([\s\S]*?)\n\t\t\t\)/g)) {
      const layerName = lm[1];
      const body = lm[2];
      const typeStr = body.match(/\(type\s+"([^"]+)"\)/)?.[1]?.toLowerCase() ?? "";
      const kind: StackupLayer["kind"] | null =
        typeStr === "copper"
          ? "copper"
          : typeStr === "prepreg"
            ? "prepreg"
            : typeStr === "core"
              ? "core"
              : null;
      if (!kind) continue;

      // Sum sublayers when `addsublayer` appears (e.g. Board 07 central prepreg+core+prepreg)
      const thicknesses = [...body.matchAll(/\(thickness\s+([\d.]+)\)/g)].map((t) => Number(t[1]));
      const thicknessMm = thicknesses.reduce((acc, v) => acc + (Number.isFinite(v) ? v : 0), 0);
      const materials = [
        ...new Set([...body.matchAll(/\(material\s+"([^"]+)"\)/g)].map((t) => t[1])),
      ];
      const eps = [...body.matchAll(/\(epsilon_r\s+([\d.]+)\)/g)].map((t) => Number(t[1]));

      stackupLayers.push({
        name: layerName,
        kind,
        thicknessMm: Number(thicknessMm.toFixed(4)),
        material: materials.length > 0 ? materials.join(" + ") : undefined,
        epsilonR: eps[0],
        role: layerRoles[layerName],
      });
    }
  }

  // Top-level `(net N "name")` declarations
  const netById = new Map<number, string>();
  for (const nm of pcbText.matchAll(/^\t\(net\s+(\d+)\s+"([^"]*)"\)/gm)) {
    const id = Number(nm[1]);
    const name = nm[2];
    if (name) netById.set(id, name);
  }

  // Sum Euclidean length of every `(segment (start x1 y1) (end x2 y2) ... (net N))`
  const netLengthsMm = new Map<string, number>();
  const segRe =
    /\(segment\s+\(start\s+([-\d.]+)\s+([-\d.]+)\)\s+\(end\s+([-\d.]+)\s+([-\d.]+)\)[\s\S]*?\(net\s+(\d+)\)/g;
  for (const sm of pcbText.matchAll(segRe)) {
    const x1 = Number(sm[1]);
    const y1 = Number(sm[2]);
    const x2 = Number(sm[3]);
    const y2 = Number(sm[4]);
    const netId = Number(sm[5]);
    const netName = netById.get(netId);
    if (!netName) continue;
    const len = Math.hypot(x2 - x1, y2 - y1);
    if (Number.isFinite(len)) {
      netLengthsMm.set(netName, (netLengthsMm.get(netName) ?? 0) + len);
    }
  }

  return {
    title,
    generalThicknessMm,
    copperLayerNames,
    layerRoles,
    stackupLayers,
    copperFinish,
    netLengthsMm,
  };
}

function buildPlates(slug: string, stagedBoardDir: string | null): DossierPlate[] {
  if (!stagedBoardDir || !existsSync(stagedBoardDir)) return [];
  const candidates: Array<{
    id: string;
    label: string;
    group: DossierPlate["group"];
    rel: string;
  }> = [
    { id: "F.Cu", label: "F.Cu (Top)", group: "copper", rel: "plates/layer_F_Cu.png" },
    { id: "In1.Cu", label: "In1.Cu", group: "copper", rel: "plates/layer_In1_Cu.png" },
    { id: "In2.Cu", label: "In2.Cu", group: "copper", rel: "plates/layer_In2_Cu.png" },
    { id: "In3.Cu", label: "In3.Cu", group: "copper", rel: "plates/layer_In3_Cu.png" },
    { id: "In4.Cu", label: "In4.Cu", group: "copper", rel: "plates/layer_In4_Cu.png" },
    { id: "B.Cu", label: "B.Cu (Bottom)", group: "copper", rel: "plates/layer_B_Cu.png" },
    { id: "All.Cu", label: "Composite Cu", group: "copper", rel: "plates/pcb_copper.png" },
    { id: "Assembly", label: "Assembly Map", group: "assembly", rel: "plates/assembly.png" },
    { id: "2D.Front", label: "2D Front", group: "assembly", rel: "renders/pcb-front.svg" },
    { id: "2D.Back", label: "2D Back", group: "assembly", rel: "renders/pcb-back.svg" },
    { id: "3D.Front", label: "3D Raytraced Front", group: "3d", rel: "renders/3d-front.png" },
    { id: "3D.Back", label: "3D Raytraced Back", group: "3d", rel: "renders/3d-back.png" },
  ];

  // Fallback to PNG front/back plates if SVG renders were not generated
  const hasFrontSvg = existsSync(join(stagedBoardDir, "renders/pcb-front.svg"));
  const hasBackSvg = existsSync(join(stagedBoardDir, "renders/pcb-back.svg"));

  const out: DossierPlate[] = [];
  for (const c of candidates) {
    let rel = c.rel;
    if (c.id === "2D.Front" && !hasFrontSvg && existsSync(join(stagedBoardDir, "plates/pcb_front.png"))) {
      rel = "plates/pcb_front.png";
    }
    if (c.id === "2D.Back" && !hasBackSvg && existsSync(join(stagedBoardDir, "plates/pcb_back.png"))) {
      rel = "plates/pcb_back.png";
    }
    if (existsSync(join(stagedBoardDir, rel))) {
      out.push({
        id: c.id,
        label: c.label,
        group: c.group,
        src: `/boards/${slug}/${rel}`,
      });
    }
  }
  return out;
}

function shortPackageName(footprint: string): string {
  const afterColon = footprint.includes(":") ? footprint.split(":")[1] : footprint;
  return afterColon.replace(/_Metric$/, "").replace(/_\d{4}Metric$/, "");
}

function classifyMountType(footprint: string, thtRefs: Set<string>, designator: string): "SMT" | "THT" {
  if (thtRefs.has(designator)) return "THT";
  if (/PinHeader|PinSocket|THT|ThroughHole|TerminalBlock|BarrelJack|USB_A_Molex/i.test(footprint)) {
    return "THT";
  }
  return "SMT";
}

function sha256File(path: string): { sha256: string; sizeBytes: number } | null {
  if (!existsSync(path)) return null;
  try {
    const buf = readFileSync(path);
    return {
      sha256: createHash("sha256").update(buf).digest("hex"),
      sizeBytes: buf.byteLength,
    };
  } catch {
    return null;
  }
}

export function loadBoardDossier(
  slug: string,
  boardDir: string | undefined,
  stagedBoardsRoot: string,
  fallbackLayerCount?: number,
): BoardDossier {
  const stagedBoardDir = join(stagedBoardsRoot, slug);
  const hasPcb = existsSync(join(stagedBoardDir, "board.kicad_pcb"));
  const hasSchematic = existsSync(join(stagedBoardDir, "schematic.kicad_sch"));
  const plates = buildPlates(slug, stagedBoardDir);

  const outputDir = boardDir ? join(boardDir, "output") : null;
  const mfgDir = outputDir ? join(outputDir, "manufacturing") : null;

  // --- Parse PCB geometry & stackup ---
  let pcbGeo: ParsedPcbGeometry | null = null;
  if (outputDir && existsSync(outputDir)) {
    try {
      const pcbs = readdirSync(outputDir)
        .filter((f) => f.endsWith(".kicad_pcb"))
        .sort();
      const chosen = pcbs.find((f) => f.includes("_routed")) ?? pcbs[0];
      if (chosen) {
        pcbGeo = parsePcbGeometry(readFileSync(join(outputDir, chosen), "utf8"));
      }
    } catch {
      pcbGeo = null;
    }
  }

  // --- Parse SDRAM / match-group constraints & electrical validation (Board 07) ---
  interface SdramConstraints {
    groups?: Record<string, string[]>;
    group_skew_mm?: number;
    clock_reference?: string;
    clock_relative_tolerance_mm?: number;
    target_impedance_ohm?: number;
    impedance_tolerance_percent?: number;
    stackup?: string;
    trace_width_mm?: number;
  }
  interface ValidationJson {
    lengths_including_vias_mm?: Record<string, number>;
    impedance?: Record<string, Array<{ layer: string; width_mm: number; impedance_ohm: number }>>;
  }

  const sdram = outputDir
    ? readJsonSafe<SdramConstraints>(join(outputDir, "sdram_constraints.json"))
    : null;
  const validation = outputDir
    ? readJsonSafe<ValidationJson>(join(outputDir, "readiness", "validation.json"))
    : null;

  // --- Parse net_class_map.json ---
  type RawNetClassEntry = {
    name?: string;
    trace_width?: number;
    clearance?: number;
    via_size?: number;
    coupled_routing?: boolean;
    diffpair_partner?: string | null;
    intra_pair_clearance?: number | null;
    target_diff_impedance?: number | null;
    pair_protocol?: string | null;
    length_match_group?: string | null;
    length_match_tolerance_mm?: number | null;
  };
  let netClassMap: Record<string, RawNetClassEntry> | null = null;
  if (outputDir && existsSync(outputDir)) {
    const exact = join(outputDir, "net_class_map.json");
    if (existsSync(exact)) {
      netClassMap = readJsonSafe<Record<string, RawNetClassEntry>>(exact);
    } else {
      const alt = readdirSync(outputDir).find((f) => f.endsWith(".net_class_map.json"));
      if (alt) netClassMap = readJsonSafe<Record<string, RawNetClassEntry>>(join(outputDir, alt));
    }
  }

  // Summarize net classes & coupled differential pairs
  const classAgg = new Map<string, NetClassSummary>();
  const diffPairs: DiffPairSummary[] = [];
  const seenDiffNets = new Set<string>();

  if (netClassMap) {
    for (const [netName, cfg] of Object.entries(netClassMap)) {
      const clsName = cfg.name ?? "Default";
      const existing = classAgg.get(clsName);
      if (existing) {
        existing.netCount += 1;
      } else {
        classAgg.set(clsName, {
          name: clsName,
          netCount: 1,
          traceWidthMm: typeof cfg.trace_width === "number" ? cfg.trace_width : null,
          clearanceMm: typeof cfg.clearance === "number" ? cfg.clearance : null,
          viaSizeMm: typeof cfg.via_size === "number" ? cfg.via_size : null,
          coupled: Boolean(cfg.coupled_routing),
          targetDiffOhm:
            typeof cfg.target_diff_impedance === "number" ? cfg.target_diff_impedance : null,
        });
      }

      if (cfg.diffpair_partner && !seenDiffNets.has(netName)) {
        const partner = cfg.diffpair_partner;
        seenDiffNets.add(netName);
        seenDiffNets.add(partner);
        const posNet = netName.endsWith("_N") || netName.endsWith("-") ? partner : netName;
        const negNet = posNet === netName ? partner : netName;
        const posLen = pcbGeo?.netLengthsMm.get(posNet) ?? 0;
        const negLen = pcbGeo?.netLengthsMm.get(negNet) ?? 0;
        if (posLen > 0 || negLen > 0) {
          const pairName = posNet.replace(/[_+-]?(P|POS|\+)$/i, "");
          diffPairs.push({
            pairName,
            protocol: cfg.pair_protocol ?? clsName,
            posNet,
            negNet,
            posLengthMm: Number(posLen.toFixed(3)),
            negLengthMm: Number(negLen.toFixed(3)),
            skewMm: Number(Math.abs(posLen - negLen).toFixed(4)),
            widthMm: typeof cfg.trace_width === "number" ? cfg.trace_width : 0.2,
            gapMm:
              typeof cfg.intra_pair_clearance === "number"
                ? cfg.intra_pair_clearance
                : typeof cfg.clearance === "number"
                  ? cfg.clearance
                  : 0.15,
            targetDiffOhm:
              typeof cfg.target_diff_impedance === "number" ? cfg.target_diff_impedance : null,
            barPct: 100,
          });
        }
      }
    }
  }

  if (diffPairs.length > 0) {
    const maxPairLen = Math.max(...diffPairs.map((p) => Math.max(p.posLengthMm, p.negLengthMm)), 1);
    for (const p of diffPairs) {
      p.barPct = Number(((Math.max(p.posLengthMm, p.negLengthMm) / maxPairLen) * 100).toFixed(1));
    }
  }

  // Build match-group skew bars (from `sdram_constraints.json` + `validation.json` or PCB lengths)
  const matchGroups: MatchGroupSummary[] = [];
  const lengthsSource = validation?.lengths_including_vias_mm ?? null;
  const clockRef = sdram?.clock_reference ?? null;
  const clockLengthMm =
    clockRef && lengthsSource && typeof lengthsSource[clockRef] === "number"
      ? Number(lengthsSource[clockRef].toFixed(3))
      : clockRef && pcbGeo?.netLengthsMm.has(clockRef)
        ? Number((pcbGeo.netLengthsMm.get(clockRef) ?? 0).toFixed(3))
        : null;

  let outerImpedanceOhm: number | null = null;
  let innerImpedanceOhm: number | null = null;
  if (validation?.impedance) {
    for (const entries of Object.values(validation.impedance)) {
      for (const item of entries) {
        if ((item.layer === "F.Cu" || item.layer === "B.Cu") && outerImpedanceOhm === null) {
          outerImpedanceOhm = Number(item.impedance_ohm.toFixed(2));
        } else if (item.layer.startsWith("In") && innerImpedanceOhm === null) {
          innerImpedanceOhm = Number(item.impedance_ohm.toFixed(2));
        }
      }
    }
  }

  if (sdram?.groups) {
    let globalMax = 1;
    for (const netList of Object.values(sdram.groups)) {
      for (const n of netList) {
        const val = lengthsSource?.[n] ?? pcbGeo?.netLengthsMm.get(n) ?? 0;
        if (val > globalMax) globalMax = val;
      }
    }

    for (const [groupName, netList] of Object.entries(sdram.groups)) {
      const measured = netList
        .map((net) => ({
          net,
          len: lengthsSource?.[net] ?? pcbGeo?.netLengthsMm.get(net) ?? 0,
        }))
        .filter((x) => x.len > 0);
      if (measured.length === 0) continue;

      const minMm = Math.min(...measured.map((m) => m.len));
      const maxMm = Math.max(...measured.map((m) => m.len));
      const spreadMm = maxMm - minMm;
      const budget = typeof sdram.group_skew_mm === "number" ? sdram.group_skew_mm : null;

      const nets: NetSkewBar[] = measured.map(({ net, len }) => {
        const impEntries = validation?.impedance?.[net];
        const impSummary = impEntries
          ? [...new Set(impEntries.map((e) => `${e.layer}:${e.impedance_ohm.toFixed(1)}Ω`))].join(
              " · ",
            )
          : undefined;
        return {
          net,
          lengthMm: Number(len.toFixed(3)),
          deltaFromMinMm: Number((len - minMm).toFixed(3)),
          clockDeltaMm:
            clockLengthMm !== null ? Number((len - clockLengthMm).toFixed(3)) : undefined,
          impedanceSummary: impSummary,
          barPct: Number(((len / globalMax) * 100).toFixed(1)),
        };
      });

      matchGroups.push({
        name: groupName,
        budgetSkewMm: budget,
        minMm: Number(minMm.toFixed(3)),
        maxMm: Number(maxMm.toFixed(3)),
        spreadMm: Number(spreadMm.toFixed(4)),
        withinBudget: budget === null ? true : spreadMm <= budget,
        nets,
      });
    }
  }

  // Determine canonical stackup code
  const copperCount =
    pcbGeo && pcbGeo.copperLayerNames.length > 0
      ? pcbGeo.copperLayerNames.length
      : fallbackLayerCount ?? 2;
  let stackupCode: string | null = sdram?.stackup ?? null;
  if (!stackupCode && pcbGeo?.title) {
    const jlcMatch = pcbGeo.title.match(/JLC\d+[A-Z0-9-]*/);
    if (jlcMatch) stackupCode = jlcMatch[0];
  }
  if (!stackupCode && copperCount === 4 && pcbGeo?.stackupLayers.some((l) => l.material === "7628")) {
    stackupCode = "JLC04161H-7628";
  }

  const stackupSum =
    pcbGeo && pcbGeo.stackupLayers.length > 0
      ? Number(
          pcbGeo.stackupLayers
            .reduce((acc, l) => acc + l.thicknessMm, 0)
            .toFixed(3),
        )
      : null;

  const stackupTiming: StackupTimingData = {
    stackupCode,
    copperLayers: copperCount,
    totalThicknessMm: pcbGeo?.generalThicknessMm ?? stackupSum,
    copperFinish: pcbGeo?.copperFinish ?? null,
    targetImpedanceOhm:
      typeof sdram?.target_impedance_ohm === "number"
        ? sdram.target_impedance_ohm
        : diffPairs[0]?.targetDiffOhm ?? null,
    impedanceTolerancePct:
      typeof sdram?.impedance_tolerance_percent === "number"
        ? sdram.impedance_tolerance_percent
        : null,
    traceWidthMm:
      typeof sdram?.trace_width_mm === "number"
        ? sdram.trace_width_mm
        : diffPairs[0]?.widthMm ?? null,
    outerImpedanceOhm,
    innerImpedanceOhm,
    clockReference: clockRef,
    clockLengthMm,
    clockToleranceMm:
      typeof sdram?.clock_relative_tolerance_mm === "number"
        ? sdram.clock_relative_tolerance_mm
        : null,
    layers: pcbGeo?.stackupLayers ?? [],
    matchGroups,
    diffPairs,
    netClasses: [...classAgg.values()],
  };

  // --- Parse BOM, CPL, and Manifest (Tab 03 & Tab 04) ---
  interface RawManifest {
    kicad_tools_version?: string;
    manufacturer?: string;
    files?: Record<string, { sha256?: string; size?: number }>;
    preflight?: Array<{
      name?: string;
      status?: string;
      message?: string;
      data?: { pads?: Array<{ reference?: string }> };
    }>;
  }

  const manifest = mfgDir ? readJsonSafe<RawManifest>(join(mfgDir, "manifest.json")) : null;
  const thtRefs = new Set<string>();
  const preflight: PreflightItem[] = [];
  if (manifest?.preflight) {
    for (const item of manifest.preflight) {
      if (item.name && item.status && item.message) {
        preflight.push({
          name: item.name,
          status: item.status,
          message: item.message,
        });
      }
      if (item.name === "assembly_lead_fit" && Array.isArray(item.data?.pads)) {
        for (const p of item.data.pads) {
          if (p.reference) thtRefs.add(p.reference);
        }
      }
    }
  }

  // Map designator -> { comment, footprint, lcsc } from `bom_jlcpcb.csv`
  const bomByRef = new Map<string, { comment: string; footprint: string; lcsc: string | null }>();
  let uniqueBomLines = 0;
  if (mfgDir && existsSync(join(mfgDir, "bom_jlcpcb.csv"))) {
    const rows = parseCsv(readFileSync(join(mfgDir, "bom_jlcpcb.csv"), "utf8"));
    for (const r of rows.slice(1)) {
      if (r.length < 3) continue;
      uniqueBomLines += 1;
      const [comment, designatorsRaw, footprint, lcscRaw] = r;
      const lcsc = lcscRaw && /^C\d+$/i.test(lcscRaw) ? lcscRaw.toUpperCase() : lcscRaw || null;
      for (const ref of designatorsRaw.split(",").map((s) => s.trim()).filter(Boolean)) {
        bomByRef.set(ref, { comment, footprint, lcsc });
      }
    }
  }

  const placements: PlacementRow[] = [];
  if (mfgDir && existsSync(join(mfgDir, "cpl_jlcpcb.csv"))) {
    const rows = parseCsv(readFileSync(join(mfgDir, "cpl_jlcpcb.csv"), "utf8"));
    for (const r of rows.slice(1)) {
      if (r.length < 7) continue;
      const [designator, val, pkg, midX, midY, rotation, layer] = r;
      const bomInfo = bomByRef.get(designator);
      const footprint = pkg || bomInfo?.footprint || "";
      const mountType = classifyMountType(footprint, thtRefs, designator);
      placements.push({
        designator,
        value: val || bomInfo?.comment || "",
        footprint,
        shortPackage: shortPackageName(footprint),
        lcsc: bomInfo?.lcsc ?? null,
        mountType,
        midX,
        midY,
        rotation,
        layer,
      });
    }
  } else if (bomByRef.size > 0) {
    for (const [designator, info] of bomByRef.entries()) {
      placements.push({
        designator,
        value: info.comment,
        footprint: info.footprint,
        shortPackage: shortPackageName(info.footprint),
        lcsc: info.lcsc,
        mountType: classifyMountType(info.footprint, thtRefs, designator),
        midX: "—",
        midY: "—",
        rotation: "—",
        layer: "—",
      });
    }
  }

  // Natural sort by designator (C1, C2, ..., C10, ..., U1, U2)
  placements.sort((a, b) =>
    a.designator.localeCompare(b.designator, undefined, { numeric: true }),
  );

  const smtCount = placements.filter((p) => p.mountType === "SMT").length;
  const thtCount = placements.filter((p) => p.mountType === "THT").length;
  const topCount = placements.filter((p) => p.layer.toLowerCase() === "top").length;
  const bottomCount = placements.filter((p) => p.layer.toLowerCase() === "bottom").length;

  const bundleHashes: BomCplData["bundleHashes"] = [];
  if (outputDir) {
    const fullZip = sha256File(join(outputDir, "manufacturing.zip"));
    if (fullZip) {
      bundleHashes.push({
        label: "Full fab bundle",
        file: "manufacturing.zip",
        sha256: fullZip.sha256,
        sizeBytes: fullZip.sizeBytes,
      });
    }
  }
  const trackedManifestFiles: Array<[string, string]> = [
    ["Gerber + drill archive", "gerbers/gerbers.zip"],
    ["Editable KiCad project", "kicad_project.zip"],
    ["JLCPCB BOM", "bom_jlcpcb.csv"],
    ["JLCPCB CPL centroids", "cpl_jlcpcb.csv"],
  ];
  for (const [label, key] of trackedManifestFiles) {
    const entry = manifest?.files?.[key];
    if (entry?.sha256) {
      bundleHashes.push({
        label,
        file: key,
        sha256: entry.sha256,
        sizeBytes: entry.size,
      });
    }
  }

  const bomCpl: BomCplData = {
    placements,
    uniqueBomLines,
    totalPlacements: placements.length,
    smtCount,
    thtCount,
    topCount,
    bottomCount,
    manufacturer: manifest?.manufacturer ?? null,
    kicadToolsVersion: manifest?.kicad_tools_version ?? null,
    bundleHashes,
  };

  // --- Sign-off & Router Referee (Tab 04) ---
  interface RawLvs {
    clean?: boolean;
    mismatches?: unknown[];
    copper_mismatches?: unknown[];
    copper_bound_pad_count?: number;
  }
  const rawLvs = outputDir ? readJsonSafe<RawLvs>(join(outputDir, "lvs.json")) : null;
  const lvs: LvsSummary | null =
    rawLvs && typeof rawLvs.clean === "boolean"
      ? {
          clean: rawLvs.clean,
          copperBoundPadCount:
            typeof rawLvs.copper_bound_pad_count === "number"
              ? rawLvs.copper_bound_pad_count
              : null,
          labelMismatches: Array.isArray(rawLvs.mismatches) ? rawLvs.mismatches.length : 0,
          copperMismatches: Array.isArray(rawLvs.copper_mismatches)
            ? rawLvs.copper_mismatches.length
            : 0,
        }
      : null;

  let firmwareNote: string | null = null;
  if (outputDir && existsSync(join(outputDir, "readiness", "firmware.txt"))) {
    try {
      firmwareNote = readFileSync(join(outputDir, "readiness", "firmware.txt"), "utf8")
        .trim()
        .slice(0, 600);
    } catch {
      firmwareNote = null;
    }
  }

  const firmwareArtifacts: FirmwareArtifact[] = [];
  if (manifest?.files) {
    for (const [rel, meta] of Object.entries(manifest.files)) {
      if (
        rel.startsWith("firmware/") &&
        /\.(bin|elf|hex|map)$/i.test(rel) &&
        typeof meta.sha256 === "string" &&
        typeof meta.size === "number"
      ) {
        firmwareArtifacts.push({
          path: rel,
          sha256: meta.sha256,
          sizeBytes: meta.size,
        });
      }
    }
  }

  const signoff: SignoffRefereeData = {
    lvs,
    firmwareNote,
    firmwareArtifacts,
    preflight,
    referee: fleetRefereeForSlug(slug),
  };

  return {
    slug,
    hasPcb,
    pcbHref: hasPcb ? `/boards/${slug}/board.kicad_pcb` : null,
    hasSchematic,
    schematicHref: hasSchematic ? `/boards/${slug}/schematic.kicad_sch` : null,
    plates,
    stackupTiming,
    bomCpl,
    signoff,
  };
}
