/**
 * Repository paths (relative to the repo root) that build-time data modules
 * read outside `boards/` and `benchmarks/external/results/`. Kept side-effect
 * free so test fixtures (`tests/fixtureSite.ts`) that build the site in a
 * temporary tree copy exactly these files (issue #8101).
 */
export const PROJECT_FACT_SOURCES = [
  "pyproject.toml",
  "src/kicad_tools/agent_surfaces.py",
  "src/kicad_tools/mcp/tools/registry.py",
  "src/kicad_tools/agent_skills/kct",
  "benchmarks/external/fleet_routers/results.json",
] as const;
