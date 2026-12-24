/** A temporary copy of the real site that shares the installed dependencies but owns its Astro cache. */
import { cpSync, mkdirSync, mkdtempSync, symlinkSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { PROJECT_FACT_SOURCES } from "../src/data/projectFactSources.ts";

const realSite = resolve(dirname(fileURLToPath(import.meta.url)), "..");
export const CACHE_DIR = ".astro-cache";

export interface FixtureSite {
  root: string;
  site: string;
  boards: string;
  cacheDir: string;
}

export function createFixtureSite(prefix: string): FixtureSite {
  const root = mkdtempSync(join(tmpdir(), prefix));
  const site = join(root, "site");
  const boards = join(root, "boards");
  mkdirSync(site);
  mkdirSync(boards);
  for (const rel of PROJECT_FACT_SOURCES) cpSync(join(realSite, "..", rel), join(root, rel), { recursive: true });
  for (const entry of ["src", "scripts", "package.json", "tsconfig.json"]) {
    cpSync(join(realSite, entry), join(site, entry), { recursive: true });
  }
  // Astro's default cacheDir and Vite's deps cache live under node_modules, which this fixture
  // shares: concurrent builds would otherwise race on the same vite-sync/deps or .vite/deps (#11309).
  writeFileSync(
    join(site, "astro.config.mjs"),
    `import base from ${JSON.stringify(join(realSite, "astro.config.mjs"))};\nexport default { ...base, cacheDir: ${JSON.stringify(CACHE_DIR)}, vite: { ...base.vite, cacheDir: ${JSON.stringify(`${CACHE_DIR}/vite`)} } };\n`,
  );
  symlinkSync(join(realSite, "node_modules"), join(site, "node_modules"), "dir");
  return { root, site, boards, cacheDir: join(site, CACHE_DIR) };
}
