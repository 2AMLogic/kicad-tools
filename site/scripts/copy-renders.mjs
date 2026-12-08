/**
 * Prebuild step: stage board renders (2D `.svg` layer plots + 3D `.png`),
 * per-layer copper/assembly plates, manufacturing downloads, and live KiCanvas
 * sources (`board.kicad_pcb` + `schematic.kicad_sch`) into `site/public/` so
 * the static Astro build can serve them.
 *
 * Staged layout under `site/public/boards/<slug>/`:
 *   - `renders/<file>`        ← `boards/<id>/output/renders/*.{svg,png}`
 *   - `plates/<file>`         ← allow-listed PNG plates from `output/manufacturing/images/`
 *   - `manufacturing/<file>`  ← allow-listed download files from `output/manufacturing/`
 *   - `manufacturing.zip`     ← complete archive from `output/manufacturing.zip`
 *   - `board.kicad_pcb`       ← routed `.kicad_pcb` (preferred) or fallback `.kicad_pcb`
 *   - `schematic.kicad_sch`   ← root `.kicad_sch` from `output/`
 *
 * Resilience: this script NEVER fails the build. Missing files or directories
 * are skipped silently, and `site/public/boards/` is git-ignored and wiped at
 * the start of each run so deleted artifacts never linger.
 */

import {
  readdirSync,
  existsSync,
  statSync,
  mkdirSync,
  copyFileSync,
  rmSync,
} from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { EXCLUDED_SLUGS } from "../src/data/galleryConfig.mjs";

const SCRIPT_DIR = dirname(fileURLToPath(import.meta.url));
const SITE_DIR = resolve(SCRIPT_DIR, "..");

/**
 * Allow-list of manufacturing download files staged for the detail page.
 *
 * Kept strictly scoped so non-public intermediate files under `manufacturing/`
 * are never staged (enforced by `tests/manufacturing-downloads.test.ts`).
 */
const MANUFACTURING_FILES = [
  "kicad_project.zip",
  "report.pdf",
  "bom_jlcpcb.csv",
  "manual-assembly-bom.csv",
  "cpl_jlcpcb.csv",
  "gerbers/gerbers.zip",
  "schematic.pdf",
  "assembly-front.pdf",
  "assembly-back.pdf",
  "README.txt",
  "manifest.json",
  "check-report.json",
  "native-drc.json",
  "procurement-review.md",
];

/**
 * Allow-list of per-layer copper & assembly plates staged for the Tapeout
 * Dossier console (`01 // COPPER ⇄ SCHEMATIC` layer switcher + card fallback).
 */
const PLATE_FILES = [
  "layer_F_Cu.png",
  "layer_In1_Cu.png",
  "layer_In2_Cu.png",
  "layer_In3_Cu.png",
  "layer_In4_Cu.png",
  "layer_B_Cu.png",
  "assembly.png",
  "pcb_front.png",
  "pcb_back.png",
  "pcb_copper.png",
];

function isDir(path) {
  try {
    return statSync(path).isDirectory();
  } catch {
    return false;
  }
}

function isFile(path) {
  try {
    return statSync(path).isFile();
  } catch {
    return false;
  }
}

function boardsDir() {
  const override = process.env.KCT_BOARDS_DIR;
  if (override) return resolve(override);
  return resolve(SITE_DIR, "..", "boards");
}

function discoverBoards(root) {
  if (!isDir(root)) return [];

  const boards = [];
  for (const entry of readdirSync(root).sort()) {
    if (entry.startsWith(".") || entry.startsWith("_")) continue;
    if (EXCLUDED_SLUGS.has(entry)) continue;
    const full = join(root, entry);
    if (!isDir(full)) continue;

    if (entry === "external") {
      for (const sub of readdirSync(full).sort()) {
        if (sub.startsWith(".")) continue;
        if (EXCLUDED_SLUGS.has(sub)) continue;
        const subFull = join(full, sub);
        if (isDir(subFull)) boards.push({ slug: sub, dir: subFull });
      }
      continue;
    }
    boards.push({ slug: entry, dir: full });
  }
  return boards;
}

function main() {
  const root = boardsDir();
  const destRoot = join(SITE_DIR, "public", "boards");

  if (existsSync(destRoot)) {
    rmSync(destRoot, { recursive: true, force: true });
  }

  if (!isDir(root)) {
    console.log(
      `[copy-renders] boards directory not found at ${root}; nothing to stage`,
    );
    return;
  }

  let copied = 0;
  let boardsWithRenders = 0;
  let platesCopied = 0;
  let mfgCopied = 0;
  let boardsWithMfg = 0;
  let pcbCopied = 0;
  let schCopied = 0;

  for (const { slug, dir } of discoverBoards(root)) {
    // --- Renders ---
    const srcRenders = join(dir, "output", "renders");
    if (isDir(srcRenders)) {
      const renders = readdirSync(srcRenders).filter((f) => {
        const lower = f.toLowerCase();
        return lower.endsWith(".png") || lower.endsWith(".svg");
      });
      if (renders.length > 0) {
        const destRenders = join(destRoot, slug, "renders");
        mkdirSync(destRenders, { recursive: true });
        for (const file of renders) {
          copyFileSync(join(srcRenders, file), join(destRenders, file));
          copied += 1;
        }
        boardsWithRenders += 1;
      }
    }

    // --- Per-layer copper & assembly plates ---
    const srcImages = join(dir, "output", "manufacturing", "images");
    if (isDir(srcImages)) {
      const presentPlates = PLATE_FILES.filter((f) => isFile(join(srcImages, f)));
      const schPng = readdirSync(srcImages)
        .filter((f) => f.startsWith("schematic_") && f.endsWith(".png"))
        .sort()[0];
      if (presentPlates.length > 0 || schPng) {
        const destPlates = join(destRoot, slug, "plates");
        mkdirSync(destPlates, { recursive: true });
        for (const file of presentPlates) {
          copyFileSync(join(srcImages, file), join(destPlates, file));
          platesCopied += 1;
        }
        if (schPng && isFile(join(srcImages, schPng))) {
          copyFileSync(join(srcImages, schPng), join(destPlates, "schematic.png"));
          platesCopied += 1;
        }
      }
    }

    // --- Manufacturing downloads (allow-listed files only) ---
    const srcMfg = join(dir, "output", "manufacturing");
    if (isDir(srcMfg)) {
      const present = MANUFACTURING_FILES.filter((f) => isFile(join(srcMfg, f)));
      if (present.length > 0) {
        const destMfg = join(destRoot, slug, "manufacturing");
        mkdirSync(destMfg, { recursive: true });
        for (const file of present) {
          mkdirSync(dirname(join(destMfg, file)), { recursive: true });
          copyFileSync(join(srcMfg, file), join(destMfg, file));
          mfgCopied += 1;
        }
        boardsWithMfg += 1;
      }
    }

    const fullPackage = join(dir, "output", "manufacturing.zip");
    if (isFile(fullPackage)) {
      const destBoard = join(destRoot, slug);
      mkdirSync(destBoard, { recursive: true });
      copyFileSync(fullPackage, join(destBoard, "manufacturing.zip"));
      mfgCopied += 1;
    }

    // --- Live KiCanvas PCB + Schematic sources ---
    const srcOutput = join(dir, "output");
    if (isDir(srcOutput)) {
      const entries = readdirSync(srcOutput).sort();

      const pcbs = entries.filter((f) => f.endsWith(".kicad_pcb"));
      const chosenPcb = pcbs.find((f) => f.includes("_routed")) ?? pcbs[0];
      if (chosenPcb) {
        const destBoard = join(destRoot, slug);
        mkdirSync(destBoard, { recursive: true });
        copyFileSync(join(srcOutput, chosenPcb), join(destBoard, "board.kicad_pcb"));
        pcbCopied += 1;
      }

      const schematics = entries.filter((f) => f.endsWith(".kicad_sch"));
      const chosenSch = schematics[0];
      if (chosenSch) {
        const destBoard = join(destRoot, slug);
        mkdirSync(destBoard, { recursive: true });
        copyFileSync(
          join(srcOutput, chosenSch),
          join(destBoard, "schematic.kicad_sch"),
        );
        schCopied += 1;
      }
    }
  }

  console.log(
    `[copy-renders] staged ${copied} render(s) from ${boardsWithRenders} board(s), ` +
      `${platesCopied} copper/assembly plate(s), ` +
      `${mfgCopied} manufacturing file(s) from ${boardsWithMfg} board(s), ` +
      `${pcbCopied} PCB file(s), and ${schCopied} schematic file(s) ` +
      `into ${destRoot}`,
  );
}

main();
