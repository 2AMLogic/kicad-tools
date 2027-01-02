# Work Log Archive — 2026-11

Sections moved byte-for-byte from [WORK_LOG.md](../WORK_LOG.md) by `loom-daemon work-docs archive`.

### 2026-11-02

- **PR #8225**: fix: restore tracked renders and warn on dirty tree in deploy-site.sh
- **PR #8224**: docs: refresh deploy-site.sh auth docs and default verify URL to kicad-tools.org
- **PR #8212**: fix: report kept vs attempted nets and per-rule violations in optimize-traces --drc-aware
- **Issue #8220** (closed): deploy-site.sh leaves the working tree dirty: re-renders committed board images, untracked .wrangler/
- **Issue #8221** (closed): deploy-site.sh header and verify default are stale: custom domain is live, token auth undocumented
- **Issue #8207** (closed): optimize-traces --drc-aware: every net rolled back on a clean HV board (0 -> 151 errors), summary still claims 84 optimized, no per-net diagnostics
- **PR #8213**: fix: auto-match LCSC in parts availability and account for all BOM lines
- **PR #8205**: fix: resolve net-class-map sidecar in kct report generate
- **PR #8210**: fix(optimizer): match and emit name-only net refs in replace_segments
- **PR #8206**: fix: fail export when the report extra is missing
- **Issue #8208** (closed): parts availability: reports an export-auto-matched line as MISSING; '8/57 available' summary leaves most BOM lines unaccounted for
- **Issue #8209** (closed): optimize-traces: on KiCad-10 name-only boards, replace_segments keeps the originals and appends (net 0) copper
- **Issue #8204** (closed): report generate: does not resolve the net-class-map sidecar, so sidecar-gated DRC rules run inactive
- **Issue #8203** (closed): export: missing 'report' extra silently skips the design report and still exits 0
- **PR #8201**: chore(loom): resync installed Loom to v0.19.1254
- **PR #8105**: docs(site): refresh kicad-tools.org homepage for v0.25.0
- **PR #8197**: chore(deps-dev): Bump vitest from 5.0.4 to 5.0.5 in /site in the npm-minor-patch group across 1 directory
- **PR #8199**: chore(deps): Bump astro from 7.3.8 to 7.4.1 in /site
- **PR #8198**: chore(deps-dev): Bump @astrojs/check from 0.9.10 to 0.9.11 in /site
- **PR #8196**: chore(deps): Bump the uv-minor-patch group across 1 directory with 2 updates

### 2026-11-01

- **PR #8186**: docs: evaluate KiPI power-integrity analyzer and add ecosystem entry
- **Issue #8185** (closed): Evaluate KiPI (drewsum/KiPI) for power-integrity analysis: headless path, trial on a fleet board, integration shape
- **PR #8180**: chore(loom): resync installed Loom to v0.19.1245
- **PR #8178**: chore(loom): resync installed Loom to v0.19.1244
- **PR #8177**: chore(repo-skills): bump Repo Skills 0.24.7 -> 0.25.1

