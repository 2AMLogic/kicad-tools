/** Cold, concurrent fixture builds each resolve to their own physical Astro cache (issue #11309). */
import { afterAll, beforeAll, expect, it } from "vitest";
import { execFile } from "node:child_process";
import { existsSync, realpathSync, rmSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";
import { CACHE_DIR, createFixtureSite, type FixtureSite } from "./fixtureSite.ts";

const site = resolve(dirname(fileURLToPath(import.meta.url)), "..");
let fixtures: FixtureSite[] = [];

beforeAll(async () => {
  fixtures = ["first", "second", "third"].map((name) => createFixtureSite(`kct-gallery-cache-${name}-`));
  for (const { cacheDir } of fixtures) expect(existsSync(cacheDir)).toBe(false);
  const build = ({ site: cwd, boards }: FixtureSite) => promisify(execFile)(process.execPath, [join(site, "node_modules/astro/bin/astro.mjs"), "build"], {
    cwd,
    env: { ...process.env, KCT_BOARDS_DIR: boards, ASTRO_TELEMETRY_DISABLED: "1" },
    timeout: 60_000,
  });
  await Promise.all(fixtures.map(build));
}, 120_000);

afterAll(() => { for (const { root } of fixtures) rmSync(root, { recursive: true, force: true }); });

it("keeps each build's cache physically inside its own fixture root", () => {
  for (const { root, cacheDir } of fixtures) {
    expect(realpathSync(cacheDir)).toBe(join(realpathSync(root), "site", CACHE_DIR));
  }
});

it("resolves the concurrent builds to distinct physical cache directories", () => {
  expect(new Set(fixtures.map(({ cacheDir }) => realpathSync(cacheDir))).size).toBe(fixtures.length);
});
