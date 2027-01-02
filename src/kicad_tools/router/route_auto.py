"""``route-auto`` for one net of a board file (Issue #11885).

:func:`route_net_auto` is the engine behind ``kct route-auto``: it loads a
``.kicad_pcb``, routes one net through
:class:`~kicad_tools.router.orchestrator.RoutingOrchestrator`, checks that
every pad of the net is really connected by copper, and persists the produced
segments and vias back onto the board.
"""

from __future__ import annotations

import logging
import math
from pathlib import Path
from typing import TYPE_CHECKING

from kicad_tools.exceptions import FileNotFoundError as KiCadFileNotFoundError
from kicad_tools.exceptions import ParseError
from kicad_tools.schema.pcb import PCB

if TYPE_CHECKING:
    from kicad_tools.router.clearance_resolver import ProjectSizeMinimums
    from kicad_tools.router.io import PCBDesignRules

logger = logging.getLogger(__name__)


def _apply_declared_clearances(path: Path, pcb_rules, design_rules) -> list[str]:
    """Resolve trace/via clearance from the board's own rule files (Issue #6283).

    ``ParsedDesignRules.to_design_rules()`` reads the ``.kicad_pcb`` alone, so
    a ``.kicad_pro`` board minimum / netclass or a ``.kicad_dru`` (via-scoped)
    clearance that the board's DRC enforces was invisible to ``route_net`` and
    ``route_net_auto``.  Both now share
    :func:`~kicad_tools.router.clearance_resolver.resolve_routing_clearances`:
    the ``.kicad_pcb`` ``min_clearance`` stays the target, declared rules can
    only raise it, and the board's discovered ``target_fab`` supplies the
    floor.  A board that declares nothing and names no fab keeps exactly the
    values it had before.

    Mutates ``design_rules`` in place and returns the resolver's warnings.
    """
    from kicad_tools.router.clearance_resolver import resolve_routing_clearances

    resolved = resolve_routing_clearances(path, target_mm=pcb_rules.min_clearance)
    design_rules.trace_clearance = resolved.trace_mm
    design_rules.via_clearance = resolved.via_mm
    # Issue #6443: the authored board minimum floors the coupled pair gap.
    design_rules.authored_min_clearance = resolved.authored_min_clearance_mm
    # Issue #6561: the pair gap uses the same stackup-aware fab floor.
    design_rules.mfr_clearance_floor = resolved.fab_floor_mm
    return resolved.warnings


def board_size_rules(
    pcb_path: str | Path, pcb_text: str | None = None
) -> tuple[PCBDesignRules, ProjectSizeMinimums]:
    """The track and via sizes route-auto derives from a board (Issue #12172).

    :func:`~kicad_tools.router.io.parse_pcb_design_rules` returns what the
    ``.kicad_pcb`` declares, which for a KiCad 6+ board is nothing: its
    minimums are in the ``.kicad_pro``.  Following #6283's rule for
    clearances, the project's ``min_track_width``, ``min_via_diameter`` and
    ``min_through_hole_diameter`` raise the board-file values and never lower
    them, so a project that declares nothing above the built-in defaults
    keeps the sizes it had.

    The hole and the diameter are then coupled through the project's
    ``min_via_annular_width`` (Issue #12242): the diameter is raised to leave
    that much copper per side around the drill, so a raised hole minimum can
    no longer produce a via with a ring too thin to pass DRC, or none at all.

    Returns ``(pcb_rules, project_minimums)``.  ``kct route-auto --dry-run``
    reads the same pair, so its preview is the via a real run writes.
    """
    from kicad_tools.router.clearance_resolver import read_project_size_minimums
    from kicad_tools.router.io import parse_pcb_design_rules

    path = Path(pcb_path)
    pcb_rules = parse_pcb_design_rules(path.read_text() if pcb_text is None else pcb_text)
    minimums = read_project_size_minimums(path)
    pcb_rules.min_track_width = max(pcb_rules.min_track_width, minimums.track_width or 0.0)
    pcb_rules.min_via_diameter = max(pcb_rules.min_via_diameter, minimums.via_diameter or 0.0)
    pcb_rules.min_via_drill = max(pcb_rules.min_via_drill, minimums.via_drill or 0.0)
    pcb_rules.min_via_diameter = max(
        pcb_rules.min_via_diameter, minimums.via_diameter_floor(pcb_rules.min_via_drill)
    )
    return pcb_rules, minimums


def _resolve_route_auto_grid(
    path: Path,
    pcb: PCB,
    pcb_rules,
    grid: float | str | None,
) -> tuple[float | None, list[str]]:
    """Resolve route-auto's routing grid pitch (Issue #9620).

    ``grid`` is ``None`` / ``"auto"`` (the default) or an explicit mm value.
    Auto reuses ``auto_select_grid_resolution`` -- pad-position aware and
    memory-capped, the same selector ``kct route --grid auto`` uses -- over the
    board's WHOLE pad set (the lattice is global), with the #6283
    declared-aware clearance (``resolve_routing_clearances``, the same resolver
    ``_apply_declared_clearances`` uses) as the DRC basis.  An explicit value
    is honoured as given (#6741 semantics: the orchestrator's routers are built
    by ``load_pcb_for_routing``, which disables the #972 adaptive coarsening).

    Returns ``(resolution, warnings)``.  ``None`` means "fall back to
    ``to_design_rules``'s legacy ``clearance / 2``" -- only when selection
    cannot run at all (no pads extractable, or the selector raised); a
    successful selection is never coarsened further and there is no retry
    loop, only selection.
    """
    warnings: list[str] = []
    if grid is not None and not (isinstance(grid, str) and grid.strip().lower() == "auto"):
        try:
            value = float(grid)
        except (TypeError, ValueError):
            raise ValueError(f"--grid must be 'auto' or a number in mm, got {grid!r}") from None
        # Issue #9620 review: NaN compares false against everything and
        # infinity against zero, so a plain ``<= 0`` accepted both -- require
        # a finite positive pitch.
        if not math.isfinite(value) or value <= 0:
            raise ValueError(f"--grid must be a finite positive pitch in mm, got {value}")
        return value, warnings
    try:
        from kicad_tools.router.clearance_resolver import resolve_routing_clearances
        from kicad_tools.router.io import auto_select_grid_resolution, extract_pad_positions

        clearance = resolve_routing_clearances(path, target_mm=pcb_rules.min_clearance).trace_mm
        pads = extract_pad_positions(path)
        if not pads:
            return None, warnings
        board_width: float | None = None
        board_height: float | None = None
        outline = pcb.get_board_outline()
        if outline:
            xs = [p[0] for p in outline]
            ys = [p[1] for p in outline]
            board_width = max(xs) - min(xs)
            board_height = max(ys) - min(ys)
        selection = auto_select_grid_resolution(
            pads=pads,
            clearance=clearance,
            board_width=board_width,
            board_height=board_height,
        )
        if selection.memory_forced_unsafe_grid:
            warnings.append(
                f"Auto-selected a {selection.resolution:.4g}mm grid, coarser than "
                f"clearance/2 ({clearance / 2:.4g}mm), because the memory cap "
                "forced it; copper may violate clearance (Issue #9620)"
            )
        return float(selection.resolution), warnings
    except Exception as exc:
        logger.warning(
            "route-auto auto grid selection failed (%s); falling back to clearance/2", exc
        )
        return None, warnings


def _detect_stub_terminals_for_pcb(pcb: PCB, region_box: tuple[float, float, float, float]) -> dict:
    """Detect boundary stub terminals for every straddling net on ``pcb``.

    Thin adapter over the shared #4172 producer
    :func:`kicad_tools.router.stub_terminals.detect_boundary_stub_terminals`:
    it reduces the PCB's loaded segments/pads into the detector's pure
    board-relative :class:`StubSegment` / :class:`PadLocation` inputs and
    returns its ``{net_id: [StubTerminal, ...]}`` mapping.  Stub geometry is
    NEVER re-derived here -- this is the single reuse point on the route-auto
    path (shared by both the reachability gate's has-stub check and the
    ``_build_pads_for_net`` target injection), mirroring the Autorouter side's
    single call from ``io.py::load_pcb_for_routing``.

    ``region_box`` is board-relative ``(x1, y1, x2, y2)`` mm (same convention as
    ``pcb strip --region``).  Returns an empty dict on any adaptation failure so
    callers can treat "no detectable stub" uniformly.

    Note: :class:`StubTerminal` objects are route-scoped and ephemeral -- they
    are never persisted as a ``Pad`` on the PCB.
    """
    try:
        from kicad_tools.core.types import CopperLayer
        from kicad_tools.router.stub_terminals import (
            PadLocation,
            RegionBox,
            StubSegment,
            detect_boundary_stub_terminals,
        )
    except Exception:  # pragma: no cover - defensive import guard
        return {}

    rx1, ry1, rx2, ry2 = region_box
    region = RegionBox(rx1, ry1, rx2, ry2)

    segments: list = []
    for seg in pcb._segments:
        try:
            layer = CopperLayer.from_kicad_name(seg.layer)
        except ValueError:
            continue
        segments.append(
            StubSegment(
                net_id=seg.net_number,
                net_name=seg.net_name,
                x1=seg.start[0],
                y1=seg.start[1],
                x2=seg.end[0],
                y2=seg.end[1],
                layer=layer,
                uuid=getattr(seg, "uuid", "") or None,
            )
        )

    pad_locs: list = []
    for fp in pcb.footprints:
        for pad in fp.pads:
            pos = pcb.get_pad_position(fp.reference, pad.number)
            if pos is not None:
                pad_locs.append(PadLocation(net_id=pad.net_number, x=pos[0], y=pos[1]))

    try:
        return detect_boundary_stub_terminals(segments, pad_locs, region)
    except Exception:  # pragma: no cover - defensive
        return {}


def _stat_signature(path: Path) -> tuple[int, int, int] | None:
    """File identity for the #9599 row-4 stale-write guard.

    ``(ino, size, mtime_ns)`` of *path*, or ``None`` when it does not exist.
    A changed signature between a run's load and its save means another
    writer touched the board in between.
    """
    try:
        stat = path.stat()
    except OSError:
        return None
    return stat.st_ino, stat.st_size, stat.st_mtime_ns


def route_net_auto(
    pcb_path: str,
    net_name: str,
    output_path: str | None = None,
    strategy: str = "auto",
    enable_repair: bool = True,
    enable_via_resolution: bool = True,
    region: str | tuple[float, float, float, float] | None = None,
    allow_partial: bool = False,
    via_drill: float | None = None,
    via_diameter: float | None = None,
    diagnose_unrouted_budget: float | None = None,
    grid: float | str | None = None,
) -> dict:
    """Route a specific net using the RoutingOrchestrator.

    Uses smart strategy selection via RoutingOrchestrator rather than the
    simple Autorouter used by route_net(). The orchestrator analyzes net
    characteristics (pin pitch, differential pairs, density, via conflicts)
    and automatically selects the optimal routing strategy.

    Per-strategy completion semantics (Issue #4165)
    -----------------------------------------------
    The ``global``, ``escape``, and ``subgrid`` strategies route a **single
    two-terminal corridor** between the two most distant pads of a net.  For a
    multi-pad net this can leave intermediate pads unconnected even though the
    strategy's own internal status is "success".  ``route_net_auto`` now runs a
    real per-pad copper-reachability check after routing (independent of the
    strategy's self-reported success) and, when a net is only partially
    connected, reports ``success=False`` with ``partial=True`` and
    ``pads_connected``/``pads_total`` populated.  With ``strategy="auto"`` the
    orchestrator automatically **attempts** the ``hierarchical`` (iterative
    negotiated) router as a fallback on a partial.  The hierarchical fallback
    improves completion where it can, but it does **not** guarantee completion
    on every net — congested or geometrically hard nets may remain partial even
    after the fallback, in which case ``route_net_auto`` still reports the honest
    ``success=False``/``partial=True`` result and exits non-zero.  When a partial
    route cannot be completed, no copper is saved unless ``allow_partial=True``.

    Args:
        pcb_path: Absolute path to .kicad_pcb file
        net_name: Name of the net to route (e.g., "GND", "SPI_CLK")
        output_path: Path for output file. If None, result is not saved.
        strategy: Strategy override ("auto", "global", "escape", "hierarchical",
                  "subgrid", "via_resolution", or "multi_resolution").
                  Use "auto" for smart selection.  Note: "global"/"escape"/
                  "subgrid" route a single two-terminal corridor and may leave
                  a multi-pad net partially connected; "hierarchical" iterates
                  to full net completion (Issue #4165).
        enable_repair: Whether to enable automatic clearance repair after routing
        enable_via_resolution: Whether to enable via conflict resolution
        allow_partial: When True, a partially-routed multi-pad net (some pads
                  still unconnected) is still saved to ``output_path`` instead
                  of refusing to write incomplete copper.  ``success`` remains
                  False and ``partial`` True either way; this only controls
                  whether the partial copper is persisted (Issue #4165).
        region: Optional spatial routing bound (Issue #4148, Phase 2a).  Either
                a ``"x1,y1,x2,y2"`` string or a ``(x1, y1, x2, y2)`` tuple in
                BOARD-RELATIVE mm (same convention as ``pcb strip --region``
                and ``route --region``).  When given, the net is only routed if
                ALL of its pads lie inside the box; a net with an endpoint
                outside fails with a clear message (bare-stub reconnection is
                deferred to Phase 2b).  Any produced segment/via that escapes
                the box fails the route rather than writing out-of-region copper.
        via_drill: Optional via drill override in mm (Issue #4247).  When given,
                overrides the via drill derived from the board's net-class via
                constraints.  When None, the board-derived value is used,
                raised to the project's ``min_through_hole_diameter``
                (Issue #12172, :func:`board_size_rules`).
        via_diameter: Optional via pad diameter override in mm (Issue #4247).
                When given, overrides the via diameter derived from the board's
                net-class via constraints.  When None, the board-derived value
                is used, raised to the project's ``min_via_diameter`` and to
                the drill plus twice its ``min_via_annular_width`` (Issue
                #12242), so the via keeps its copper ring.  An override below
                a project minimum, ring included, is honoured with a warning.
        diagnose_unrouted_budget: Issue #6001.  When a positive number of
                seconds and the net ends partial or failed, classify each
                connection it left unrouted as ``congested`` / ``blocked`` /
                ``unclassified`` (the ``kct route`` #5944 classifier, on the
                board at route-auto's fine grid resolution) and add the
                ``unrouted`` list and ``unrouted_diagnosis`` summary to the
                result.  ``None`` / ``0`` (the default) skips it.
        grid: Issue #9620.  The routing grid pitch in mm, or ``None`` /
                ``"auto"`` (the default) to auto-select: the same
                pad-position-aware, memory-capped selector ``kct route --grid
                auto`` uses (``auto_select_grid_resolution``), replacing the
                legacy fixed ``clearance / 2`` lattice that had no memory cap
                and could burn a long net's whole budget on a fine pitch over
                a big board.  An explicit numeric value is honoured as given
                (no adaptive coarsening, no retry loop -- selection only).

    Returns:
        Dictionary with routing result including:
        - success: Whether routing succeeded
        - net_name: Name of the net routed
        - strategy_used: Name of the strategy that was applied
        - metrics: Quantitative metrics (length, vias, layer changes, repairs)
        - repair_actions: List of repairs applied
        - warnings: Non-fatal warnings
        - performance: Timing breakdown
        - error_message: Error description if success is False
        - alternative_strategies: Suggestions if routing failed

    Raises:
        FileNotFoundError: If the PCB file does not exist
        ParseError: If the PCB file cannot be parsed
        ValueError: If the net name is not found in the design

    Example:
        >>> result = route_net_auto("/path/to/board.kicad_pcb", "SPI_CLK")
        >>> if result["success"]:
        ...     print(f"Routed with strategy: {result['strategy_used']}")
        ...     print(f"Total length: {result['metrics']['total_length_mm']:.2f}mm")
        ... else:
        ...     print(f"Failed: {result['error_message']}")
    """
    path = Path(pcb_path)
    if not path.exists():
        raise KiCadFileNotFoundError(f"PCB file not found: {pcb_path}")

    if path.suffix != ".kicad_pcb":
        raise ParseError(f"Invalid file extension: {path.suffix} (expected .kicad_pcb)")

    # Issue #9599 row 4 / #9663 (stale-write guard): snapshot the output
    # file's identity BEFORE the board file is read, so the save below can
    # refuse to overwrite content this run never read.  ``route_net_auto``
    # rewrites the board wholesale from its in-memory copy, so an external
    # edit landing between this load and the save would otherwise be silently
    # clobbered ("a killed router process finished later and rewrote the
    # board").  Stat-before-read, not after the load (#9663): a write that
    # preceded the stat is in both the signature and the content this run
    # reads (no false reject); a write between the stat and the read only
    # false-rejects -- the safe direction -- whereas a stat taken after the
    # read misses a write that landed in the read-to-stat window and lets
    # the save clobber it.
    _output_sig_at_load = _stat_signature(Path(output_path)) if output_path else None

    try:
        pcb = PCB.load(pcb_path)
    except Exception as e:
        raise ParseError(f"Failed to parse PCB file: {e}") from e

    # Find the net
    net_number = None
    for num, net in pcb.nets.items():
        if net.name == net_name:
            net_number = num
            break

    if net_number is None:
        raise ValueError(f"Net '{net_name}' not found in design")

    # Issue #4148: parse + validate the spatial region bound (board-relative).
    region_box: tuple[float, float, float, float] | None = None
    if region is not None:
        if isinstance(region, str):
            parts = [p.strip() for p in region.split(",")]
            if len(parts) != 4:
                raise ValueError(
                    f"--region expects 'x1,y1,x2,y2' (four comma-separated numbers), got {region!r}"
                )
            try:
                rx1, ry1, rx2, ry2 = (float(p) for p in parts)
            except ValueError as _e:
                raise ValueError(f"--region values must be numeric, got {region!r}") from _e
        else:
            rx1, ry1, rx2, ry2 = (float(v) for v in region)
        if rx1 >= rx2 or ry1 >= ry2:
            raise ValueError(
                "--region must satisfy x1 < x2 and y1 < y2 "
                f"(got x1={rx1}, y1={ry1}, x2={rx2}, y2={ry2})"
            )
        region_box = (rx1, ry1, rx2, ry2)

        # Reachability gate: every pad of the routed net must lie inside the box
        # (board-relative).  A pad outside needs outside access.
        outside_pads = []
        for fp_ in pcb.footprints:
            for pad in fp_.pads:
                if (getattr(pad, "net_name", "") or "") != net_name:
                    continue
                pos = pcb.get_pad_position(fp_.reference, pad.number)
                if pos is None:
                    continue
                if not (rx1 <= pos[0] <= rx2 and ry1 <= pos[1] <= ry2):
                    outside_pads.append((fp_.reference, pad.number))
        if outside_pads:
            # Issue #4173 (Phase 2c): a net with pad(s) outside the box is only
            # reachable if it owns a same-net BOUNDARY STUB -- a bare clipped
            # copper endpoint on the region edge left by ``pcb strip --region``.
            # If such a stub exists, the outside pad is already electrically
            # connected via the preserved stub copper, so we reconnect the
            # in-region island to the boundary tip instead of failing (the
            # actual injection happens later, in ``_build_pads_for_net``, via
            # ``region_stub_terminals``).  A net with an outside pad and NO
            # reconnectable stub is genuinely unreachable and still fails fast.
            detected = _detect_stub_terminals_for_pcb(pcb, region_box)
            has_stub = any(t.net_name == net_name for terms in detected.values() for t in terms)
            if not has_stub:
                preview = ", ".join(f"{r}.{p}" for r, p in outside_pads[:6])
                msg = (
                    f"--region cannot route net '{net_name}': pad(s) {preview} "
                    "lie outside the region with no same-net boundary stub to "
                    "reconnect to."
                )
                return {
                    "success": False,
                    "net_name": net_name,
                    "strategy_used": "region-bounded",
                    "metrics": {},
                    "repair_actions": [],
                    "warnings": [],
                    "performance": {},
                    "error_message": msg,
                    "alternative_strategies": [],
                }

    # Import router components
    try:
        from kicad_tools.router.orchestrator import RoutingOrchestrator
        from kicad_tools.router.rules import raise_library_net_classes
        from kicad_tools.router.strategies import RoutingStrategy
    except ImportError as e:
        return {
            "success": False,
            "net_name": net_name,
            "error_message": f"Router module not available: {e}",
            "strategy_used": "unknown",
            "metrics": {},
            "repair_actions": [],
            "warnings": ["Ensure kicad_tools router module is installed"],
            "performance": {},
            "alternative_strategies": [],
        }

    # Extract design rules from the board and its project.  Issue #12172: the
    # project's minimum track width, via diameter and drill raise the
    # board-file values here, before the explicit via flags below.
    pcb_text = path.read_text()
    pcb_rules, project_minimums = board_size_rules(path, pcb_text)
    # Issue #9620: the routing grid -- auto-selected (pad-aware, memory-
    # capped, the ``kct route --grid auto`` selector) or an explicit --grid
    # value honoured as given.  ``None`` only when selection could not run;
    # ``to_design_rules`` then keeps its legacy clearance/2 fallback.
    grid_resolution, grid_warnings = _resolve_route_auto_grid(path, pcb, pcb_rules, grid)
    design_rules = pcb_rules.to_design_rules(grid_resolution=grid_resolution)
    # Issue #6283: honour the board's .kicad_pro / .kicad_dru clearances.
    clearance_warnings = _apply_declared_clearances(path, pcb_rules, design_rules)
    clearance_warnings.extend(grid_warnings)

    # Apply explicit via-geometry overrides (Issue #4247).  Only the fields the
    # caller explicitly passes are overridden; the rest still derive from the
    # board's net-class via constraints and its project's minimums.
    if via_drill is not None:
        design_rules.via_drill = via_drill
    if via_diameter is not None:
        design_rules.via_diameter = via_diameter
    # An explicit flag wins, as ``--clearance`` does (#6283).  Say so when it
    # goes below what the project allows: KiCad will reject those vias.
    for flag, value, minimum, rule in (
        ("--via-drill", via_drill, project_minimums.via_drill, "min_through_hole_diameter"),
        ("--via-diameter", via_diameter, project_minimums.via_diameter, "min_via_diameter"),
    ):
        if value is not None and minimum is not None and value < minimum - 1e-9:
            clearance_warnings.append(
                f"{flag} {value:g}mm is below the project's {rule} ({minimum:g}mm); "
                "KiCad DRC rejects vias below it (Issue #12172)"
            )

    # Issue #12242: the drill and the diameter are one via, so the ring
    # minimum couples them.  The diameter is a floor like the drill, so the
    # derived one rises to ``drill + 2 * ring``; an explicit ``--via-diameter``
    # still wins, as it does against the project's other minimums, and says so.
    ring = project_minimums.via_ring_floor()
    ring_diameter = project_minimums.via_diameter_floor(design_rules.via_drill)
    if design_rules.via_diameter < ring_diameter - 1e-9:
        drill = design_rules.via_drill
        if via_diameter is None:
            clearance_warnings.append(
                f"via diameter raised from {design_rules.via_diameter:g}mm to "
                f"{ring_diameter:g}mm: the {drill:g}mm drill leaves less than the "
                f"{ring:g}mm ring minimum per side (min_via_annular_width, Issue #12242)"
            )
            design_rules.via_diameter = ring_diameter
        else:
            clearance_warnings.append(
                f"--via-diameter {via_diameter:g}mm leaves "
                f"{max((via_diameter - drill) / 2, 0.0):g}mm of copper per side around the "
                f"{drill:g}mm drill, below the {ring:g}mm min_via_annular_width; "
                "KiCad DRC rejects it (Issue #12242)"
            )

    # Issue #12172: the router's name-inferred net classes carry library sizes
    # (0.15-0.5mm wide, 0.6mm or 0.8mm via) and the search reads a net's class
    # before these rules, so without floors the sizes resolved above were
    # never written.  ``load_pcb_for_routing`` applies the same two floors to
    # the classes it infers for the board-grid strategies.
    design_rules.min_trace_width_floor = project_minimums.track_width
    design_rules.min_via_diameter_floor = design_rules.via_diameter

    # Build a lightweight PCB-like object for the orchestrator
    # The orchestrator needs pcb.width, pcb.height, and optionally pcb.grid
    outline = pcb.get_board_outline()
    if outline:
        min_x = min(p[0] for p in outline)
        max_x = max(p[0] for p in outline)
        min_y = min(p[1] for p in outline)
        max_y = max(p[1] for p in outline)
        board_width = max_x - min_x
        board_height = max_y - min_y
    else:
        board_width = 100.0
        board_height = 100.0

    # Attach dimensions to the pcb object for orchestrator use.
    # (width/height are not @property on PCB, so dynamic assignment is safe;
    # the orchestrator reads them via getattr with fallback defaults.)
    pcb.width = board_width  # type: ignore[attr-defined]
    pcb.height = board_height  # type: ignore[attr-defined]
    # Note: pcb.path is a read-only @property already set by PCB.load(),
    # so we must NOT assign to it here.

    # Resolve strategy override
    strategy_map = {
        "global": RoutingStrategy.GLOBAL_WITH_REPAIR,
        "escape": RoutingStrategy.ESCAPE_THEN_GLOBAL,
        "hierarchical": RoutingStrategy.HIERARCHICAL_DIFF_PAIR,
        "subgrid": RoutingStrategy.SUBGRID_ADAPTIVE,
        "via_resolution": RoutingStrategy.VIA_CONFLICT_RESOLUTION,
        "multi_resolution": RoutingStrategy.MULTI_RESOLUTION,
    }

    # Build net class map for pour-net detection
    net_class_map = None
    try:
        from kicad_tools.router.net_class import classify_and_apply_rules

        net_names = {num: net.name for num, net in pcb.nets.items()}
        net_class_map = raise_library_net_classes(
            classify_and_apply_rules(net_names),
            min_trace_width=design_rules.min_trace_width_floor,
            min_via_diameter=design_rules.min_via_diameter_floor,
        )
    except Exception:
        logger.debug("Net classification unavailable, skipping pour-net detection")

    # Create orchestrator
    # Issue #6059: the orchestrator reads the board's keepout rule areas from
    # ``pcb.rule_areas`` (the shared ``rule_area_resolve`` parse ``kct route``
    # uses) and resolves their layer specs against the board's real stack.
    from kicad_tools.router.io import detect_layer_stack

    orchestrator = RoutingOrchestrator(
        pcb=pcb,
        rules=design_rules,
        enable_repair=enable_repair,
        enable_via_conflict_resolution=enable_via_resolution,
        net_class_map=net_class_map,
        layer_stack=detect_layer_stack(pcb_text),
    )

    # If a strategy override is requested, patch the strategy selection
    if strategy != "auto" and strategy in strategy_map:
        forced_strategy = strategy_map[strategy]

        def _forced_select(net, intent, pads):
            return forced_strategy

        orchestrator._select_strategy = _forced_select  # type: ignore[method-assign]

        # Issue #4165: honor the user's explicit strategy choice.  When a
        # strategy is forced we DO NOT silently fall back to hierarchical on a
        # partial route -- the caller asked for exactly this strategy, so a
        # multi-pad net stranded by a single two-terminal corridor is reported
        # honestly as ``partial`` (k/n) and exits non-zero.  Disabling the
        # retry loop is what preserves that honest partial; the automatic
        # hierarchical fallback is reserved for ``strategy="auto"``.
        orchestrator.max_strategy_retries = 0

    # Build pad list from PCB footprints so the orchestrator can
    # perform strategy selection and routing (without pads every
    # strategy returns "Insufficient pads").
    #
    # Issue #4173 (Phase 2c): when a region box is set, augment the pad list
    # with boundary stub terminals so a straddling net reconnects its in-region
    # island to the preserved outside stub, at parity with ``kct route
    # --region``.  ``_build_pads_for_net`` is the SINGLE producer of the ``pads``
    # list read by every orchestrator strategy (``_route_global``,
    # ``_route_escape_then_global``, ...), so augmenting it here confines the
    # fix to one upstream site (mirroring the Autorouter's single ``self.nets``
    # prune at ``io.py::load_pcb_for_routing``).
    pads = _build_pads_for_net(pcb, net_number, net_name, region_box=region_box)

    # Route the net
    result = orchestrator.route_net(net=net_name, pads=pads)

    # Issue #4148 / #4173: confine the produced geometry to the region box.  The
    # orchestrator has no per-cell obstacle grid, so we enforce the bound on its
    # OUTPUT: any routed segment/via endpoint that escapes the box fails the
    # route rather than writing out-of-region copper.  This post-route
    # output-escape filter is the ONLY confinement guarantee on the route-auto
    # path (the coarse GlobalRouter/RegionGraph corridor planner is not
    # region-confined), so it does real work on #4173's stub-reconnection
    # geometry -- e.g. a coarse corridor that bulges through an out-of-box tile
    # center fails here honestly instead of emitting out-of-region copper.
    #
    # Frame: the orchestrator routes in the SAME frame as its input pads, and
    # ``_build_pads_for_net`` builds pads in the BOARD-RELATIVE frame (footprint
    # positions are stored origin-shifted; ``pcb.save`` re-adds the origin on
    # serialization).  ``region_box`` is board-relative too, so the box and the
    # ``result.segments`` are compared directly with no origin shift.
    if region_box is not None and result.success:
        bx1, by1, bx2, by2 = region_box
        rlo_x, rhi_x = min(bx1, bx2), max(bx1, bx2)
        rlo_y, rhi_y = min(by1, by2), max(by1, by2)
        tol = 1e-3

        def _in_box(px: float, py: float) -> bool:
            return rlo_x - tol <= px <= rhi_x + tol and rlo_y - tol <= py <= rhi_y + tol

        escaped = False
        for seg in getattr(result, "segments", []) or []:
            if not (_in_box(seg.x1, seg.y1) and _in_box(seg.x2, seg.y2)):
                escaped = True
                break
        if not escaped:
            for via in getattr(result, "vias", []) or []:
                if not _in_box(via.x, via.y):
                    escaped = True
                    break
        if escaped:
            return {
                "success": False,
                "net_name": net_name,
                "strategy_used": getattr(result.strategy_used, "name", str(result.strategy_used)),
                "metrics": {},
                "repair_actions": [],
                "warnings": list(clearance_warnings),
                "performance": {},
                "error_message": (
                    f"--region: routing net '{net_name}' produced geometry "
                    "outside the region box; refusing to write out-of-region "
                    "copper (Phase 2a confines route-auto output to the region)."
                ),
                "alternative_strategies": [],
            }

    # Issue #4165: decide whether the produced copper is persistable.  A fully
    # successful route always persists; a PARTIAL route (multi-pad net with
    # stranded pads) persists only when the caller opts in via ``allow_partial``
    # so incomplete copper is not written silently.
    should_persist = result.success or (getattr(result, "partial", False) and allow_partial)

    # Issue #12242: whatever strategy sized them, vias with less ring than the
    # project allows are not written.  ``design_rules`` carries the ring-
    # consistent diameter, so this only catches a strategy that took its via
    # size from elsewhere (the hierarchical fallback's default class map).
    # An explicit ``--via-diameter`` is the designer's call, warned about above.
    if should_persist and via_diameter is None:
        emitted = [
            (float(getattr(via, "diameter", 0.6)), float(getattr(via, "drill", 0.3)))
            for via in getattr(result, "vias", []) or []
        ]
        thin = [
            pair
            for pair in emitted
            if pair[0] + 1e-9 < project_minimums.via_diameter_floor(pair[1])
        ]
        if thin:
            diameter, drill = thin[0]
            return {
                "success": False,
                "net_name": net_name,
                "strategy_used": getattr(result.strategy_used, "name", str(result.strategy_used)),
                "metrics": {},
                "repair_actions": [],
                "warnings": list(clearance_warnings),
                "performance": {},
                "error_message": (
                    f"routing net '{net_name}' produced {len(thin)} via(s) at "
                    f"{diameter:g}mm around a {drill:g}mm drill, which leaves "
                    f"{max((diameter - drill) / 2, 0.0):g}mm of copper per side where the "
                    f"project requires {ring:g}mm (min_via_annular_width); refusing to "
                    "write them (Issue #12242). Pass an explicit --via-diameter to override."
                ),
                "alternative_strategies": [],
            }

    # Convert to dict with net_name included
    result_dict = result.to_dict()
    result_dict["net_name"] = net_name
    if clearance_warnings:
        result_dict["warnings"] = list(clearance_warnings) + list(result_dict.get("warnings", []))

    # Issue #9600 (audit row 3): never silent about necked copper on the
    # route-auto path either.  The orchestrator's strategies can emit
    # sub-class-width copper (e.g. the global corridor at the board default
    # width for a HIGH_CURRENT-class net); measure the produced segments
    # against the net's class width -- same census, same class-width rule
    # as ``kct route`` -- and attach the structured entries so both the
    # JSON document and the CLI text report (which renders them) carry it.
    # Absent (not empty) when the copper is entirely at class width.
    from kicad_tools.router.neck_report import (
        class_width_lookup,
        collect_necked_copper,
        necked_net_to_dict,
    )
    from kicad_tools.router.primitives import Route

    if result.segments:
        produced = Route(net=net_number, net_name=net_name)
        produced.segments.extend(result.segments)
        produced.vias.extend(getattr(result, "vias", []) or [])
        # #9600 row 3 review: an authored ``.kicad_pro`` netclass assignment
        # (or pattern) is the designer's explicit width for this net and wins
        # over the name-classification map above.
        from kicad_tools.router.io import authored_net_widths

        authored = authored_net_widths(pcb_path, [net_name])
        necked = collect_necked_copper(
            [produced],
            class_width_lookup(net_class_map, design_rules.trace_width, authored),
        )
        if necked:
            result_dict["necked_copper"] = [
                necked_net_to_dict(
                    info,
                    long_threshold_mm=(
                        design_rules.neck_down_distance + design_rules.grid_resolution
                    ),
                )
                for _, info in sorted(necked.items())
            ]

    # Issue #6001: why is the net (still) unrouted -- congested or blocked?
    if diagnose_unrouted_budget and diagnose_unrouted_budget > 0 and not result.success:
        _attach_unrouted_diagnosis(
            result_dict,
            pcb_path=pcb_path,
            net_id=net_number,
            net_name=net_name,
            pads=pads,
            result=result,
            orchestrator=orchestrator,
            rules=design_rules,
            layer_stack=detect_layer_stack(pcb_text),
            budget_s=float(diagnose_unrouted_budget),
        )

    # Save output if requested and routing succeeded.
    #
    # Issue #2913: the orchestrator's RoutingResult carries the produced
    # segments + vias in ``result.segments`` / ``result.vias`` but the
    # PCB object is *not* mutated by the orchestrator.  Prior to this
    # fix we called ``pcb.save(output_path)`` directly on the un-mutated
    # PCB which silently produced a board with zero new tracks for the
    # net while reporting ``success=True``.  We now persist the segments
    # and vias via the PCB schema's ``add_trace`` / ``add_via`` helpers
    # before saving, and surface a clear failure when the orchestrator
    # reports success but produced no physical segments.
    if output_path and should_persist:
        # Issue #9599 row 4 (stale-write guard): refuse the wholesale rewrite
        # when the output file changed since the load this run's copy came
        # from.  ``pcb.save`` replaces the whole board with the in-memory
        # state, so saving now would silently undo the other writer's edit.
        _stale_error: str | None = None
        _sig_now = _stat_signature(Path(output_path))
        if _sig_now != _output_sig_at_load:
            _stale_error = (
                "Output file changed since this run loaded the board "
                f"({output_path}); refusing to save over it with this run's "
                "in-memory copy (stale-write guard, issue #9599 row 4). "
                "Re-run the command against the current file."
            )
        if _stale_error is not None:
            result_dict["success"] = False
            result_dict["error_message"] = _stale_error
            result_dict["warnings"] = result_dict.get("warnings", []) + [_stale_error]
            return result_dict
        (
            segments_written,
            vias_written,
            segments_deduplicated,
            vias_deduplicated,
        ) = _persist_routing_result_to_pcb(pcb, result, net_name)
        result_dict["segments_written"] = segments_written
        result_dict["vias_written"] = vias_written
        # Issue #4175: report how much copper was skipped as an exact duplicate
        # already present on the board, so a fully-duplicate retry prints an
        # honest "0 written / N deduplicated" instead of implying new copper.
        result_dict["segments_deduplicated"] = segments_deduplicated
        result_dict["vias_deduplicated"] = vias_deduplicated

        # A retry that reproduces geometry already fully present on the board
        # writes nothing new but is NOT a failure -- the net is already routed.
        produced_or_deduped = (
            segments_written + vias_written + segments_deduplicated + vias_deduplicated
        )
        if segments_written == 0 and vias_written == 0 and produced_or_deduped == 0:
            # Orchestrator claimed success but produced nothing physical.
            # Refuse to silently save an empty PCB -- mark the call as a
            # failure with a clear error message instead.
            result_dict["success"] = False
            result_dict["error_message"] = (
                "Routing reported success but no physical segments or "
                "vias were produced; refusing to save un-modified PCB "
                "(issue #2913)."
            )
            return result_dict

        try:
            pcb.save(output_path)
            result_dict["output_path"] = output_path
        except Exception as e:
            result_dict["warnings"] = result_dict.get("warnings", []) + [
                f"Routing succeeded but save failed: {e}"
            ]

    return result_dict


def _attach_unrouted_diagnosis(result_dict: dict, *, orchestrator, pads, **kwargs) -> None:
    """Add ``unrouted`` / ``unrouted_diagnosis`` to a route-auto result (#6001).

    Never raises a regular exception -- a diagnostic must not fail the route
    it explains -- and writes only to stderr: ``route-auto --format json`` owns stdout (#5938).
    """
    import sys

    from kicad_tools.router.route_auto_diagnosis import diagnose_route_auto_net

    try:
        existing_segments, existing_vias = orchestrator._existing_net_copper(pads or [])
        diagnosis = diagnose_route_auto_net(
            pads=pads or [],
            strategies_attempted=list(getattr(orchestrator, "strategies_attempted", [])),
            existing_segments=existing_segments,
            existing_vias=existing_vias,
            **kwargs,
        )
    except Exception as exc:  # pragma: no cover - defensive
        print(f"Warning: unrouted diagnosis failed: {exc}", file=sys.stderr)
        return
    if diagnosis is None:
        return
    result_dict["unrouted"] = [conn.to_dict() for conn in diagnosis.connections]
    result_dict["unrouted_diagnosis"] = diagnosis.summary_dict()
    print(diagnosis.summary_line(), file=sys.stderr)


def _persist_routing_result_to_pcb(pcb: PCB, result, net_name: str) -> tuple[int, int, int, int]:
    """Persist orchestrator result segments + vias into the PCB object.

    Issue #2913: the orchestrator returns segments/vias on the
    :class:`RoutingResult` but does not mutate the PCB.  This helper
    materialises them via ``pcb.add_trace`` / ``pcb.add_via`` so a
    subsequent ``pcb.save`` writes the physical traces to disk.

    Issue #4175: ``add_trace``/``add_via`` now deduplicate against copper
    already on the board, so a completion-loop retry that re-solves the same
    corridor appends nothing new.  This helper distinguishes genuinely-written
    copper from skipped duplicates and returns both counts.

    Args:
        pcb: Loaded PCB object (will be mutated).
        result: Orchestrator ``RoutingResult`` (carries ``segments``/``vias``).
        net_name: Net name to associate with the new traces.

    Returns:
        Tuple of ``(segments_written, vias_written, segments_deduplicated,
        vias_deduplicated)``.
    """
    segments_written = 0
    vias_written = 0
    segments_deduplicated = 0
    vias_deduplicated = 0

    # Persist segments.  The orchestrator's Segment uses router.layers.Layer
    # (KiCad name accessor: ``layer.kicad_name``).  ``add_trace`` accepts
    # the layer as a KiCad string (e.g. "F.Cu").
    for seg in getattr(result, "segments", []) or []:
        try:
            layer_name = (
                seg.layer.kicad_name if hasattr(seg.layer, "kicad_name") else str(seg.layer)
            )
            added = pcb.add_trace(
                start=(float(seg.x1), float(seg.y1)),
                end=(float(seg.x2), float(seg.y2)),
                width=float(getattr(seg, "width", 0.2)),
                layer=layer_name,
                net=net_name,
            )
            if added:
                segments_written += 1
            else:
                # add_trace returned an empty list -> exact-duplicate skipped.
                segments_deduplicated += 1
        except Exception as e:  # pragma: no cover - defensive
            logger.warning("Failed to persist segment for net %s: %s", net_name, e)

    # Persist vias.
    for via in getattr(result, "vias", []) or []:
        try:
            layers = getattr(via, "layers", None)
            if layers and len(layers) >= 2:
                layer_pair = (
                    layers[0].kicad_name if hasattr(layers[0], "kicad_name") else str(layers[0]),
                    layers[1].kicad_name if hasattr(layers[1], "kicad_name") else str(layers[1]),
                )
            else:
                layer_pair = ("F.Cu", "B.Cu")
            # Issue #6485: the router has two via kinds.  A micro via keeps
            # its span and its ``micro`` keyword (previously dropped here, so
            # it was written -- and drilled -- as a through via).  Every
            # other router via is drilled through the whole stack, whatever
            # logical layer pair it carries in memory.
            #
            # Issue #6678: an imported KiCad ``blind`` / ``buried`` via
            # (``Via.span_type``, #6662) is drilled only through its declared
            # span.  Pass its declared keyword explicitly so it is preserved
            # instead of widened to a through via.  ``via_type=None`` would
            # also write the right keyword, but through ``add_via``'s
            # derivation path, which logs a WARNING (meant for writers that
            # *invent* a partial span) advising ``via_type='through'`` -- the
            # very bug this fixes.
            is_micro = bool(getattr(via, "is_micro", False))
            span_type = getattr(via, "span_type", None)
            via_type = "micro" if is_micro else (span_type or "through")
            added_via = pcb.add_via(
                x=float(via.x),
                y=float(via.y),
                size=float(getattr(via, "diameter", 0.6)),
                drill=float(getattr(via, "drill", 0.3)),
                layers=layer_pair,
                net=net_name,
                via_type=via_type,
            )
            if added_via is not None:
                vias_written += 1
            else:
                # add_via returned None -> exact-duplicate skipped.
                vias_deduplicated += 1
        except Exception as e:  # pragma: no cover - defensive
            logger.warning("Failed to persist via for net %s: %s", net_name, e)

    return segments_written, vias_written, segments_deduplicated, vias_deduplicated


def _build_pads_for_net(
    pcb: PCB,
    net_number: int,
    net_name: str,
    region_box: tuple[float, float, float, float] | None = None,
) -> list:
    """Build a list of router Pad objects for a specific net.

    Extracts pad positions from the loaded PCB footprints and converts
    them to the router's Pad primitive type, which the RoutingOrchestrator
    needs for strategy selection and routing execution.

    Region-bounded reconnection (Issue #4173, Phase 2c)
    ---------------------------------------------------
    When ``region_box`` is given (board-relative ``(x1, y1, x2, y2)`` mm) and the
    net owns a same-net boundary stub, this augments the pad list with the
    "prune the outside pad, substitute the boundary stub tip" shape that ``kct
    route --region`` applies to ``Autorouter.nets`` (io.py:3889-3928):

    * Pads whose world position lies OUTSIDE the box are dropped.  Such a pad is
      the far end of a clipped boundary stub -- it is already electrically
      connected through the preserved stub copper and sits outside the routable
      region, so routing to it would both duplicate the connection and emit
      out-of-region copper.
    * Each detected :class:`StubTerminal` tip is added as a synthetic,
      route-scoped ``Pad`` at the tip's WORLD position (board-relative tip +
      ``pcb._board_origin``), giving the orchestrator an in-region reconnection
      target.  These synthetic pads are ephemeral: they are never persisted onto
      the PCB (matching the ``StubTerminal`` "never a Pad" contract).

    Confinement note (Issue #4173): unlike the Autorouter path, the
    orchestrator has NO per-cell obstacle grid -- its ``GlobalRouter`` /
    ``RegionGraph`` corridor planner routes through coarse board-tile centers
    that are not region-confined.  Region confinement on the route-auto path is
    therefore provided ENTIRELY by the post-route output-escape filter in
    ``route_net_auto`` (which fails any route whose geometry leaves the box),
    NOT by a pre-route cell-level bound.  A consequence: a coarse corridor
    between two in-region endpoints can bulge through an out-of-box tile center;
    that route then fails honestly via the output filter rather than writing
    out-of-region copper.  This is expected behavior, not a bug -- it never
    violates the zero-copper-outside-the-region contract.

    Args:
        pcb: Loaded PCB object
        net_number: Numeric net ID to filter pads
        net_name: Name of the net (stored on each Pad)
        region_box: Optional board-relative ``(x1, y1, x2, y2)`` routing box.
            When set, enables stub-terminal injection + outside-pad pruning.

    Returns:
        List of router Pad objects for the given net
    """
    from kicad_tools.router.layers import Layer
    from kicad_tools.router.primitives import Pad as RouterPad

    # The pad coordinates computed below (``fp.position`` + rotated offset) are
    # BOARD-RELATIVE -- ``PCB`` stores footprint positions already shifted by the
    # board origin (verified: ``pcb.get_pad_position`` == ``fp.position`` for a
    # centered pad).  ``region_box`` and the detected ``StubTerminal`` tips are
    # ALSO board-relative, so pruning + injection stay in the board-relative
    # frame with no origin shift here.  (The board-origin shift lives in
    # ``route_net_auto``'s output-escape filter, which operates on the
    # orchestrator's world-frame result geometry.)
    stub_terminals: list = []
    if region_box is not None:
        detected = _detect_stub_terminals_for_pcb(pcb, region_box)
        stub_terminals = [t for terms in detected.values() for t in terms if t.net_name == net_name]

    def _in_region(px: float, py: float) -> bool:
        assert region_box is not None
        lo_x, hi_x = min(region_box[0], region_box[2]), max(region_box[0], region_box[2])
        lo_y, hi_y = min(region_box[1], region_box[3]), max(region_box[1], region_box[3])
        return lo_x <= px <= hi_x and lo_y <= py <= hi_y

    pads: list[RouterPad] = []
    for fp in pcb.footprints:
        if not fp.reference or fp.reference.startswith("#"):
            continue

        fp_x, fp_y = fp.position
        # KiCad applies the footprint orientation as a NEGATED angle vs standard
        # CCW math (verified vs pcbnew 10.0.1, issue #3739).
        rot_rad = math.radians(-fp.rotation)
        cos_r, sin_r = math.cos(rot_rad), math.sin(rot_rad)

        for pad in fp.pads:
            if pad.net_number != net_number:
                continue

            px, py = pad.position
            abs_x = fp_x + px * cos_r - py * sin_r
            abs_y = fp_y + px * sin_r + py * cos_r

            # Issue #4173: prune outside-region pads when reconnecting via a
            # boundary stub (only when a stub actually exists -- otherwise the
            # net's normal pad set is untouched and the reachability gate has
            # already handled genuinely-unreachable nets).
            if region_box is not None and stub_terminals and not _in_region(abs_x, abs_y):
                continue

            # Determine layer
            pad_layer = Layer.F_CU
            pad_layers = pad.layers or []
            if "B.Cu" in pad_layers and "F.Cu" not in pad_layers:
                pad_layer = Layer.B_CU

            is_through_hole = "*.Cu" in pad_layers

            from kicad_tools.router.io import _schema_pad_shape_fields

            pads.append(
                RouterPad(
                    x=abs_x,
                    y=abs_y,
                    width=pad.size[0] if pad.size else 1.0,
                    height=pad.size[1] if pad.size else 1.0,
                    net=net_number,
                    net_name=net_name,
                    layer=pad_layer,
                    ref=fp.reference,
                    pin=pad.number,
                    through_hole=is_through_hole,
                    drill=pad.drill,
                    # Absolute board-frame pad angle; see the identical note
                    # in ``_build_router_pads``-style dict above (#4910).
                    rotation=pad.rotation,
                    **_schema_pad_shape_fields(pad, fp.reference),
                )
            )

    # Issue #4173: append synthetic in-region stub-tip targets.  ``StubTerminal``
    # coords are board-relative (same frame as the pads above), so no origin
    # shift is applied.  Route-scoped only -- never persisted onto the PCB.
    if stub_terminals:
        for term in stub_terminals:
            pads.append(
                RouterPad(
                    x=term.x,
                    y=term.y,
                    width=0.2,
                    height=0.2,
                    net=net_number,
                    net_name=net_name,
                    layer=term.layer,
                    ref="",
                    pin="stub",
                )
            )

    return pads
