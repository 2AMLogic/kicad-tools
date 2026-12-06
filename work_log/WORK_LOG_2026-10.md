# Work Log Archive — 2026-10

Sections moved byte-for-byte from [WORK_LOG.md](../WORK_LOG.md) by `loom-daemon work-docs archive`.

### 2026-10-06

- **Issue #5934** (closed): Pour-oracle completion (#5785) lands different stitches and pour copper on a byte-identical board
- **PR #6017**: fix(route): make the pour-oracle completion reproducible on identical boards
- **Issue #6012** (closed): test_zones_cmd::TestRunFillZones::test_no_kicad_cli_returns_failure fails on main: asserts old 'kicad-cli not found' text
- **PR #6018**: test(zones): expect 'kicad-cli not installed' after #5932 message change
- **Issue #5985** (closed): Generated boards carry no pad pintype, so detect-mistakes pin-type rail evidence never runs
- **PR #6000**: feat(pcb): write schematic pin types onto generated PCB pads
- **Issue #6010** (closed): route-auto --nets -o: later nets chain from a missing or stale output file when an earlier net wrote nothing
- **Issue #5945** (closed): router: best-so-far checkpointing, --resume, and regressing-pass rollback for kct route / route-auto
- **PR #6003**: feat(router): best-so-far --checkpoint, --resume and regressing-pass rollback for route / route-auto
- **Issue #5946** (closed): check: evidence-hash-bound waivers, check --diff, and explicit 'unknown' coverage states
- **PR #6007**: feat(check): evidence-bound waivers, check --diff, and explicit coverage states
- **Issue #5944** (closed): router: classify each unrouted connection as congested vs blocked in kct route JSON
- **PR #6002**: feat(router): classify each unrouted connection as congested or blocked in kct route JSON
- **Issue #5979** (closed): test(agent-guide): close extractor blind spots in test_agent_guide_commands (fenced blocks, uv run, '...')
- **PR #5996**: fix(agent-guide): close command-extractor blind spots; wire kct audit HV flags
- **Issue #5981** (closed): board03: test_board_03_regression fails locally on main with kicad-cli 10.0.1 (4 annular_width DRC errors), a possible regression of #5191
- **PR #5989**: test(board03): xfail known kicad-cli <10.0.6 J1 oval annular false positive
- **Issue #5980** (closed): validate --sync: warn when two nets' pads are swapped wholesale (names swapped, connectivity intact)
- **PR #5997**: fix(validate): flag wholesale net-name swaps in validate --sync
- **Issue #5970** (closed): fix(explain): BypassCapDistanceCheck treats caps, resistors, connectors and fuses as ICs (65 of 90 bypass findings on board 03)
- **PR #5988**: fix(explain): restrict BypassCapDistanceCheck to real ICs
- **Issue #5935** (closed): test_route_cmd_success_output: board 00 routes with 2 DRC violations and no SUCCESS headline (fails on main)
- **Issue #5932** (closed): fix(cli): find_kicad_cli memoises a transient probe timeout as 'kicad-cli not installed', silently skipping zone refill
- **PR #5990**: fix(cli): never cache a kicad-cli probe timeout as 'not installed'; warn loudly on skipped zone refill
- **PR #5987**: test(route): name the skipped zone fill when board 00 loses its SUCCESS headline
- **Issue #5905** (closed): test(router): board02 jlcpcb-tier1 baseline test_drc_clean_at_jlcpcb_tier1 fails on main (1 error vs ceiling 0)
- **PR #5933**: test(router): make board02 tier1 baseline robust to transient kicad-cli probe failure
- **Issue #5939** (closed): fix(explain): is_power_net substring matching classifies USB_D+, ISENSE_A+, PG_3V3 as power rails (false decoupling errors on board 03)
- **PR #5971**: fix(explain): classify power nets by pin type and whole-token names, not substrings
- **Issue #5982** (closed): fix(mcp): flush libc stdio before restoring fd 1 so unflushed native printf can't trail onto the JSON-RPC stream
- **PR #5983**: fix(mcp): flush libc stdio before restoring fd 1 so unflushed native printf can't trail onto the JSON-RPC stream
- **Issue #5941** (closed): Ecosystem registry: add TraceMaker, fastroute, PCBWorld, kicadmium and broader-search projects; refresh circuit-skills
- **PR #5978**: docs(ecosystem): register TraceMaker, fastroute, PCBWorld, kicadmium and broader-search projects
- **Issue #5964** (closed): [Epic #5952] AGENTS.md parity: single-source contributor guidance rendered into CLAUDE.md and AGENTS.md (+ drift test)
- **PR #5975**: docs: single-source contributor guidance into CLAUDE.md and AGENTS.md (#5964)
- **Issue #5937** (closed): fix(validate): validate --sync pad-net check is a placeholder — swapped pad nets report in_sync: true
- **PR #5974**: fix(validate): finish the validate --sync pad-net check
- **Issue #5940** (closed): fix(explain): detect-mistakes flags all 9 LEDs on board 02 as missing series resistor (shared line resistors not recognized)
- **PR #5972**: fix(explain): recognise shared LED series resistors via path rule
- **Issue #5966** (closed): fix(docs): agent-guide sync step fails as written (--apply needs --confirm) + parse-test every kct invocation in the guide
- **PR #5977**: fix(docs): agent-guide kct commands work as written; parse-test every invocation
- **Issue #5965** (closed): fix(mcp): redirect stdio at the file-descriptor level so native/child-process output can't corrupt JSON-RPC frames
- **PR #5968**: fix(mcp): redirect stdio at the fd level so native/child output can't corrupt frames
- **Issue #5973** (closed): fix(loom-hook): post-worktree timeout ignores leading-zero values; TERM to the hook orphans uv
- **PR #5976**: chore(loom): post-worktree hook follow-ups — decimal timeout, re-raise TERM/INT after killing the sync
- **Issue #5967** (closed): chore(loom): post-worktree hook (uv sync --frozen --extra dev) never exits for background builders; bound it and find the stall
- **PR #5969**: chore(loom): bound and instrument the post-worktree uv sync hook (#5967)
- **Issue #5960** (closed): [Epic #5952] kct agent-guide: harness-neutral agent primer + README harness setup section
- **PR #5963**: feat(agent-guide): harness-neutral agent primer as `kct agent-guide` + README harness section (#5960)
- **Issue #5961** (closed): [Epic #5952] MCP stdio smoke test per client: handshake, tools/list and a tool call from each kct mcp setup launch command
- **PR #5962**: fix(mcp): keep stdio stdout JSON-RPC-only; add per-client stdio smoke test
- **Issue #5951** (closed): feat(agents): make kicad-tools bilingual — Codex CLI and opencode support for MCP setup, skills and usage guide
- **PR #5959**: feat(skills): kct skills install --harness opencode (#5951)
- **Issue #5950** (closed): feat(skills): ship /kct:* skills in the wheel with 'kct skills install' (needed for pcba-bench sandboxed toolkit track)
- **PR #5958**: feat(skills): ship /kct:* skills in the wheel with `kct skills install`
- **Issue #5938** (closed): fix(cli): drc, erc and detect-mistakes print progress text to stdout under --format json, breaking JSON parsing
- **PR #5957**: fix(cli): keep --format json stdout a single JSON document (#5938)
- **Issue #5953** (closed): [Epic #5952] kct mcp setup --client codex|opencode
- **PR #5956**: feat(mcp): kct mcp setup --client codex|opencode (#5953)
- **Issue #5954** (closed): [Epic #5952] Audit /kct:* skills and agent-facing text for Claude-only assumptions (+ lint test)
- **PR #5955**: feat: make kct skills and MCP descriptions harness-neutral (#5954)
- **Issue #5870** (closed): test_board03_pour_fill_is_reproducible flakes under concurrent CPU load
- **PR #5936**: fix(route): add --deterministic-rescue so board-03 pour test is load-independent

### 2026-10-04

- **Issue #5607** (closed): boards: committed board06 output/ artifact is stale relative to the recipe (needs a KiCad-capable refresh)

### 2026-10-03

- **Issue #5903** (closed): find_kicad_cli() should probe before trusting a found binary, with a documented container fallback (split from #5877)
- **PR #5931**: feat: probe find_kicad_cli() before trusting binary; opt-in container fallback
- **Issue #5704** (closed): Manufacturing profiles: project min_silk_clearance is mapped from the solder-mask clearance, not the silkscreen floor
- **PR #5925**: refactor(manufacturers): source .kicad_pro min_silk_clearance from a named constant
- **PR #5930**: ci: cut board-job CI cost (diffpair to main/nightly, per-board filters, benchmark cadence)
- **Issue #5895** (closed): [Epic #5784] Flip the pose-centerline diff-pair search on by default: fix board 06 MIPI_RST corridor regression
- **PR #5929**: feat(router): pose-trunk corridor guard; pose-centerline diff-pair search on by default (#5895)
- **Issue #5801** (closed): Wire up or remove orphaned BayesianOptStrategy: --strategy bayesian is unreachable despite README/ROADMAP claiming it ships
- **PR #5928**: feat: wire --strategy bayesian into CLI and MCP (#5801)
- **Issue #5902** (closed): fix(router): keepout-intrusion guard matches pad.ref instead of the physical component key (#5890 follow-up)
- **PR #5927**: fix(router): match keepout-intrusion pads by physical component key
- **Issue #5901** (closed): flake: test_partial_placement_route_modes[evolutionary] exceeds its 30s deadline on a quiet machine (the #5579 class, reopened in practice)
- **PR #5926**: test: shrink evolutionary GA in partial-placement route modes test
- **Issue #5701** (closed): ci: stacked PRs (base = a feature branch) get no CI at all — 'CLEAN' means 'never ran', not 'passed'
- **PR #5924**: ci: distinguish absent checks from passing for stacked PRs
- **PR #5922**: fix(router): pose-centerline trunks yield sealed corridors; keep the search opt-in (#5895)
- **Issue #5712** (closed): champion-epic.md: 'Epic Passes Evaluation' comments reuse the rejection-only champion:epic-verdict marker, corrupting the unrevised-eval skip/escalate ladder
- **Issue #5673** (closed): Halo-shape switch (#5660/PR #5668) under-blocks via drill-to-drill spacing — board02/06 DRC regressions

### 2026-10-02

- **Issue #5894** (closed): [Parent #5787] Step 3: flag-gated KRT-style N+1 rip-up prototype
- **PR #5919**: feat(router): flag-gated KRT-style sequential N+1 rip-up prototype
- **Issue #5913** (closed): [Epic #5508] Phase 3a: access-loss rip-up targeting via the witness
- **PR #5920**: fix(router): target the copper that sealed a pad's last exit for rip-up
- **Issue #5882** (closed): Hoist a shared arc-bounding helper for core.board_outline and router.fixed_copper
- **PR #5915**: refactor(core): share one arc circumcircle/sweep helper
- **Issue #5787** (closed): [Epic #5784] Phase 3: attribute kct route runtime, then crossing-aware ordering + N+1 rip-up (measure first)
- **PR #5912**: docs(research): re-measure kct route phase profile -- kicad-cli subprocesses are 52%/41% of wall
- **Issue #5786** (closed): [Epic #5784] Phase 2: pose-based centerline search (Dubins heuristic) for coupled diff pairs
- **Issue #5893** (closed): [Parent #5787] Step 2: crossing-aware default net ordering experiment on boards 02/03
- **PR #5909**: feat(router): measure crossing-aware net ordering; add --order-method crossing
- **Issue #5891** (closed): [Epic #5508] Phase 2: commit-time pad-access invariant (default on for the grid engine)
- **PR #5907**: feat(router): commit-time pad-access invariant, default on for the grid engine
- **Issue #5511** (closed): Epic: netlist degrees of freedom — swappable-pin groups and acting placement feedback
- **Issue #5904** (closed): [Epic #5511] Phase 4: Recipe diff surface + docs
- **PR #5906**: docs(routing): document swap groups and recorded deltas (Epic #5511 Phase 4)
- **Issue #5785** (closed): [Epic #5784] Phase 1: KiCad-oracle completion loop for pour nets + one completion verdict
- **PR #5900**: feat(router): KiCad-oracle completion loop for pour nets + one stranded-pad verdict
- **Issue #5890** (closed): [Epic #5511] Phase 3: classifier-driven placement feedback on the default path when infeasible
- **PR #5898**: feat(router): act on classifier placement feedback by default when the plan is infeasible
- **PR #5896**: feat(router): opt-in pose-based centerline search for coupled diff pairs (Dubins heuristic)
- **Issue #5876** (closed): kct route --nets blames a 'loader bug' when the pour-net auto-skip removed the requested nets
- **PR #5897**: fix: distinguish pour-net auto-skip conflicts from loader bugs in --nets guard
- **PR #5892**: docs(research): per-phase kct route runtime profile for boards 02/03 (Part of #5787)

### 2026-10-01

- **Issue #5875** (closed): kct check --mfr does not validate .kicad_pro netclass defaults against the manufacturer floor
- **PR #5889**: feat: validate .kicad_pro netclass defaults against the manufacturer floor
- **PR #5887**: docs(ecosystem): register punkfab/circuit-skills as watch
- **Issue #5857** (closed): [Epic #5509] Phase 4d: switch kct check (and resolve drc/cpp exemption) to the clearance kernel
- **PR #5881**: fix(validate): switch kct check clearance family to the shared kernel
- **Issue #5856** (closed): [Epic #5509] Phase 4c: switch DRC-nudge repair to the clearance kernel
- **PR #5885**: fix(router): switch DRC-nudge repair to the shared clearance kernel
- **Issue #5873** (closed): kct route refuses dual_gmsl_serializer_adapter: duplicate pad number with distinct unconnected nets (J5.MP)
- **PR #5884**: fix(router): load same-numbered no-connect lands as independent terminals
- **Issue #5872** (closed): Router short gate: production code duplicates count_shorting_violations' predicate, and the escalation audit fails open
- **PR #5883**: refactor(router): share short predicate and make short-audit failure loud
- **Issue #5863** (closed): kct route refuses boards with custom-shaped pads (6 of 16 real dataset-srj18 source boards)
- **PR #5880**: fix(router): degrade unsupported pad geometry to obstacle copper instead of refusing the board
- **Issue #5854** (closed): [Epic #5509] Phase 4a: switch optimizer (collision.py + trace.py) to the clearance kernel
- **PR #5874**: fix(router): switch the trace optimizer's collision checkers to the clearance kernel
- **Issue #5847** (closed): Interop gate: run tscircuit-emitted KiCad projects through kct check / LVS / kicad-cli DRC
- **PR #5879**: feat: gate tscircuit's KiCad exports against kct check / LVS / kicad-cli DRC
- **Issue #5864** (closed): kct route aborts with ZonePartitionError under default --auto-pour on a board with authored AGND/GND zones
- **PR #5871**: fix: skip an unsatisfiable auto-pour net instead of aborting kct route
- **Issue #5861** (closed): test(board-04): _FLOOR_TOLERANCE_MM comment mis-cites DRC_TOLERANCE (1e-4, not 1e-6)
- **PR #5869**: test(board-04): fix _FLOOR_TOLERANCE_MM comment citation
- **Issue #5862** (closed): kct route output ships shorting_items while the router self-check reports clearance_viol=0 (Arduino Nano)
- **PR #5868**: fix: router self-check no longer excuses copper shorts as component-inherent
- **Issue #5855** (closed): [Epic #5509] Phase 4b: switch match-group tuning to the clearance kernel
- **PR #5867**: fix(router): match-group tuning measures clearance with the shared kernel (Epic #5509 Phase 4b)
- **Issue #5860** (closed): Board 04's reviewed paid-drill gate reports overall FAILED from 30 strict ERC warnings (DRC leg is clean)
- **PR #5866**: fix: distinguish uninitialized KiCad library tables from real ERC defects
- **Issue #5848** (closed): Benchmark tscircuit autorouter vs kct route on dataset-srj18 source boards
- **PR #5865**: bench(external): sweep all 16 srj18 boards with kct and tscircuit (#5848)
- **Issue #5852** (closed): Board 04 fresh regen is not jlcpcb-tier1 clean: 0.150mm-drill vias fail dimension_via_drill / dimension_annular_ring
- **PR #5859**: test(board-04): gate the fresh regen on its reviewed paid-drill process
- **Issue #5661** (closed): [Epic #5509] Phase 3b: switch search-time physical refinement (route_halo_geometry.py + C++ A*) to the clearance kernel
- **PR #5851**: fix(router): switch search-time halo refinement to the clearance kernel (Epic #5509 Phase 3b)
- **PR #5853**: docs(ecosystem): pin dataset-srj18 boards and benchmark tscircuit autorouter on Arduino Nano (part of #5848)
- **Issue #5700** (closed): Board 06 / diff-pair pours=BROKEN: exact-disc halo lets routing wall in plane-net pad J1.A4's stitch-via site
- **Issue #5660** (closed): [Epic #5509] Phase 3a: switch halo marking (grid.py + grid.cpp) to the clearance kernel
- **PR #5668**: feat(router): halo marking is the clearance kernel's exact dilation (#5660)

