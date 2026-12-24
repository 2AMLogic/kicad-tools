"""MCP tools for routing operations.

Provides tools for querying unrouted nets and routing individual nets.
``route_net_auto``, shared with ``kct route-auto``, lives in
:mod:`kicad_tools.router.route_auto`.
"""

from __future__ import annotations

import math
from collections import defaultdict
from pathlib import Path
from typing import Literal

from kicad_tools.analysis.net_status import NetStatusAnalyzer
from kicad_tools.exceptions import FileNotFoundError as KiCadFileNotFoundError
from kicad_tools.exceptions import ParseError
from kicad_tools.mcp.types import (
    NetRoutingStatus,
    RouteNetResult,
    UnroutedNetsResult,
)
from kicad_tools.router.route_auto import _apply_declared_clearances
from kicad_tools.schema.pcb import PCB


def get_unrouted_nets(
    pcb_path: str,
    include_partial: bool = True,
) -> UnroutedNetsResult:
    """List nets that need routing.

    Analyzes a PCB file to identify nets that are unrouted or partially
    routed. Provides difficulty estimates and routing recommendations.

    Args:
        pcb_path: Absolute path to .kicad_pcb file
        include_partial: Include partially routed nets in the results.
                        If False, only completely unrouted nets are returned.

    Returns:
        UnroutedNetsResult with net details including routing status,
        difficulty estimates, and recommendations.

    Raises:
        FileNotFoundError: If the PCB file does not exist
        ParseError: If the PCB file cannot be parsed (invalid format)

    Example:
        >>> result = get_unrouted_nets("/path/to/board.kicad_pcb")
        >>> for net in result.nets:
        ...     print(f"{net.name}: {net.status} ({net.difficulty})")
    """
    path = Path(pcb_path)
    if not path.exists():
        raise KiCadFileNotFoundError(f"PCB file not found: {pcb_path}")

    if path.suffix != ".kicad_pcb":
        raise ParseError(f"Invalid file extension: {path.suffix} (expected .kicad_pcb)")

    try:
        pcb = PCB.load(pcb_path)
    except Exception as e:
        raise ParseError(f"Failed to parse PCB file: {e}") from e

    # Use NetStatusAnalyzer for accurate routing status
    analyzer = NetStatusAnalyzer(pcb)
    result = analyzer.analyze()

    # Build pad position map for distance calculations
    pad_positions = _build_pad_positions(pcb)

    # Collect nets needing routing
    nets: list[NetRoutingStatus] = []
    unrouted_count = 0
    partial_count = 0
    complete_count = 0

    for net_status in result.nets:
        if net_status.status == "complete":
            complete_count += 1
            continue

        if net_status.status == "unrouted":
            unrouted_count += 1
        elif net_status.status == "incomplete":
            partial_count += 1
            if not include_partial:
                continue

        # Calculate estimated length and difficulty
        net_pads = pad_positions.get(net_status.net_number, [])
        estimated_length = _estimate_routing_length(net_pads)
        difficulty, reason = _estimate_difficulty(net_status, net_pads, pcb)

        # Total connections needed = pins - 1 (minimum spanning tree)
        total_connections = max(0, net_status.total_pads - 1)
        routed_connections = net_status.connected_count - 1 if net_status.connected_count > 1 else 0

        nets.append(
            NetRoutingStatus(
                name=net_status.net_name,
                status=net_status.status,
                pins=net_status.total_pads,
                routed_connections=max(0, routed_connections),
                total_connections=total_connections,
                estimated_length_mm=estimated_length,
                difficulty=difficulty,
                reason=reason if difficulty != "easy" else None,
            )
        )

    # Sort by difficulty (hard first), then by name
    difficulty_order = {"hard": 0, "medium": 1, "easy": 2}
    nets.sort(key=lambda n: (difficulty_order.get(n.difficulty, 3), n.name))

    return UnroutedNetsResult(
        total_nets=result.total_nets,
        unrouted_count=unrouted_count,
        partial_count=partial_count,
        complete_count=complete_count,
        nets=nets,
    )


def _resolve_output_path(pcb_path: str, output_path: str | None) -> str:
    """Return where route_net saves: ``<stem>_routed.kicad_pcb`` by default."""
    if output_path:
        return output_path
    p = Path(pcb_path)
    return str(p.with_name(f"{p.stem}_routed{p.suffix}"))


def _merge_collinear_segments(router, net_number: int, routes: list) -> list:
    """Merge collinear grid-step segments, returning ``net_number``'s routes.

    Issue #7120: see :func:`merge_collinear_routes`.  Any failure falls back
    to ``routes``.
    """
    import copy

    from kicad_tools.router.optimizer.merge import merge_collinear_routes

    original_routes = copy.deepcopy(routes)
    if not merge_collinear_routes(router):
        return original_routes
    optimized = [r for r in router.routes if r.net == net_number]
    return optimized or routes


def route_net(
    pcb_path: str,
    net_name: str,
    output_path: str | None = None,
    strategy: Literal["auto", "shortest", "avoid_vias"] = "auto",
    layer_preference: str | None = None,
) -> RouteNetResult:
    """Route a specific net.

    Attempts to route all unconnected pads on the specified net using
    the autorouter. The result is saved to a new file by default; the
    original is overwritten only if ``output_path`` equals ``pcb_path``.

    Args:
        pcb_path: Absolute path to .kicad_pcb file
        net_name: Name of the net to route (e.g., "GND", "SPI_CLK")
        output_path: Path for output file. If None, writes
                     ``<stem>_routed.kicad_pcb`` next to the input and leaves
                     the input untouched. Pass ``output_path == pcb_path``
                     to overwrite the input explicitly.
        strategy: Routing strategy to use:
                  - "auto": Automatically choose best strategy
                  - "shortest": Minimize trace length
                  - "avoid_vias": Prefer single-layer routing
        layer_preference: Preferred layer for routing (e.g., "F.Cu", "B.Cu").
                         If None, router chooses optimal layer.

    Returns:
        RouteNetResult with routing details including success status,
        trace length, vias used, and any suggestions if routing failed.

    Raises:
        FileNotFoundError: If the PCB file does not exist
        ParseError: If the PCB file cannot be parsed
        ValueError: If the net name is not found in the design

    Example:
        >>> result = route_net("/path/to/board.kicad_pcb", "SPI_CLK")
        >>> if result.success:
        ...     print(f"Routed {result.trace_length_mm}mm of trace")
        ... else:
        ...     print(f"Failed: {result.error_message}")
    """
    path = Path(pcb_path)
    if not path.exists():
        raise KiCadFileNotFoundError(f"PCB file not found: {pcb_path}")

    if path.suffix != ".kicad_pcb":
        raise ParseError(f"Invalid file extension: {path.suffix} (expected .kicad_pcb)")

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

    # Get current net status
    analyzer = NetStatusAnalyzer(pcb)
    status_result = analyzer.analyze()
    net_status = status_result.get_net(net_name)

    if net_status is None:
        raise ValueError(f"Net '{net_name}' not found in design")

    # Check if already fully routed
    if net_status.status == "complete":
        return RouteNetResult(
            success=True,
            net_name=net_name,
            routed_connections=max(0, net_status.connected_count - 1),
            total_connections=max(0, net_status.total_pads - 1),
            trace_length_mm=_measure_existing_trace_length(pcb, net_number),
            vias_used=_count_vias_on_net(pcb, net_number),
            layers_used=_get_layers_used(pcb, net_number),
            output_path=None,  # nothing written on this early return
            suggestions=["Net is already fully routed"],
        )

    # Import router components
    try:
        from kicad_tools.router import Autorouter
        from kicad_tools.router.io import (
            merge_routes_into_pcb,
            parse_pcb_design_rules,
        )
    except ImportError as e:
        return RouteNetResult(
            success=False,
            net_name=net_name,
            error_message=f"Router module not available: {e}",
            suggestions=["Ensure kicad_tools router module is installed"],
        )

    # Extract design rules from PCB
    pcb_text = path.read_text()
    pcb_rules = parse_pcb_design_rules(pcb_text)
    design_rules = pcb_rules.to_design_rules()
    # Issue #6283: honour the board's .kicad_pro / .kicad_dru clearances.
    clearance_warnings = _apply_declared_clearances(path, pcb_rules, design_rules)

    # Get board dimensions
    outline = pcb.get_board_outline()
    if not outline:
        return RouteNetResult(
            warnings=clearance_warnings,
            success=False,
            net_name=net_name,
            error_message="Could not determine board outline",
            suggestions=["Add Edge.Cuts outline to the board"],
        )

    min_x = min(p[0] for p in outline)
    max_x = max(p[0] for p in outline)
    min_y = min(p[1] for p in outline)
    max_y = max(p[1] for p in outline)
    board_width = max_x - min_x
    board_height = max_y - min_y

    # Configure router based on strategy
    if strategy == "avoid_vias":
        design_rules.cost_via = 1000.0  # Heavy penalty for vias
    elif strategy == "shortest":
        design_rules.cost_via = 1.0  # Low via cost to prioritize shortest path

    # Create autorouter
    router = Autorouter(
        width=board_width,
        height=board_height,
        origin_x=min_x,
        origin_y=min_y,
        rules=design_rules,
    )
    # Issue #6875: the #972 adaptive cap may route a large board on a coarser
    # pitch than the board's rules ask for.  Report the grid actually used
    # (``grid``) and say so in ``warnings`` rather than only in a log line.
    grid_report = router.grid_report()
    if grid_report["coarsened"]:
        clearance_warnings.append(
            f"Routed on a {grid_report['used_mm']:.4g}mm grid, not the requested "
            f"{grid_report['requested_mm']:.4g}mm: {grid_report['coarsened_reason']} "
            "(Issue #6875)"
        )

    # Collect pads for the specific net, grouped by component
    from kicad_tools.router.layers import Layer

    component_pads: dict[str, list[dict]] = defaultdict(list)
    net_pads: list[dict] = []

    for fp in pcb.footprints:
        if not fp.reference or fp.reference.startswith("#"):
            continue

        fp_x, fp_y = fp.position
        rotation = fp.rotation
        # KiCad applies the footprint orientation as a NEGATED angle vs standard
        # CCW math (verified vs pcbnew 10.0.1, issue #3739); matches
        # PCB.get_pad_position / core.geometry.rotate_pad_offset.
        rot_rad = math.radians(-rotation)
        cos_r, sin_r = math.cos(rot_rad), math.sin(rot_rad)

        for pad in fp.pads:
            if pad.net_number == net_number:
                # Transform pad position to board coordinates
                px, py = pad.position
                rx = px * cos_r - py * sin_r
                ry = px * sin_r + py * cos_r

                # Determine layer from pad layers
                pad_layer = Layer.F_CU
                if (
                    layer_preference == "B.Cu"
                    or "B.Cu" in (pad.layers or [])
                    and "F.Cu" not in (pad.layers or [])
                ):
                    pad_layer = Layer.B_CU

                # Check if through-hole
                is_through_hole = "*.Cu" in (pad.layers or [])

                from kicad_tools.router.io import _schema_pad_shape_fields

                pad_info = {
                    "number": pad.number,
                    "x": fp_x + rx,
                    "y": fp_y + ry,
                    "width": pad.size[0] if pad.size else 0.5,
                    "height": pad.size[1] if pad.size else 0.5,
                    "net": net_number,
                    "net_name": net_name,
                    "layer": pad_layer,
                    "through_hole": is_through_hole,
                    # Issue #4910: ``schema.pcb.Pad.rotation`` is ABSOLUTE in
                    # the board frame (it already folds in the footprint
                    # rotation), and no width/height axis swap is applied
                    # here, so the full angle IS the residual the router's
                    # obstacle models need for a correct rotated-pad AABB.
                    "rotation": pad.rotation,
                    **_schema_pad_shape_fields(pad, fp.reference),
                }
                component_pads[fp.reference].append(pad_info)
                net_pads.append(pad_info)

    if len(net_pads) < 2:
        return RouteNetResult(
            warnings=clearance_warnings,
            grid=grid_report,
            success=True,
            net_name=net_name,
            routed_connections=0,
            total_connections=0,
            output_path=None,  # nothing written on this early return
            suggestions=["Net has fewer than 2 pads, no routing needed"],
        )

    # Add components to router
    for ref, pads in component_pads.items():
        router.add_component(ref, pads)

    # Attempt to route the net
    try:
        routes = router.route_net(net_number)
    except Exception as e:
        return RouteNetResult(
            warnings=clearance_warnings,
            grid=grid_report,
            success=False,
            net_name=net_name,
            error_message=f"Routing failed: {e}",
            suggestions=_generate_suggestions(net_status, net_pads, pcb),
        )

    routes = _merge_collinear_segments(router, net_number, routes)

    # Calculate results
    if routes:
        # Calculate trace length and count vias
        trace_length = 0.0
        vias_count = 0
        layers_used: set[str] = set()

        for route in routes:
            for seg in route.segments:
                trace_length += math.sqrt((seg.x2 - seg.x1) ** 2 + (seg.y2 - seg.y1) ** 2)

                layer_name = "F.Cu" if seg.layer == Layer.F_CU else "B.Cu"
                layers_used.add(layer_name)

            vias_count += len(route.vias)

        # Merge the routed traces into the PCB.
        #
        # Issue #7114: ``merge_routes_into_pcb`` is text-in/text-out -- it
        # takes the board file text and the routes as an S-expression string
        # (the same path ``project.py`` and ``placement_feedback`` use).  The
        # previous call passed a PCB object, Route objects and width/via
        # kwargs that never existed, so it always raised ``TypeError`` and
        # ``route_net`` could never save.  Each emitted segment/via already
        # carries the width / diameter / drill the router used (taken from
        # ``design_rules``), so nothing has to be passed separately.
        try:
            # Issue #4416 dialect parity: a KiCad-10 name-only board keeps its
            # ``(net "NAME")`` copper form.
            name_only = bool(getattr(pcb, "_net_name_only_dialect", False))
            route_sexp = "\n\t".join(route.to_sexp(name_only=name_only) for route in routes)
            merged_text = merge_routes_into_pcb(pcb_text, route_sexp)

            # Save the result
            save_path = _resolve_output_path(pcb_path, output_path)
            Path(save_path).write_text(merged_text)

            return RouteNetResult(
                warnings=clearance_warnings,
                grid=grid_report,
                success=True,
                net_name=net_name,
                routed_connections=len(routes),
                total_connections=max(0, len(net_pads) - 1),
                trace_length_mm=trace_length,
                vias_used=vias_count,
                layers_used=sorted(layers_used),
                output_path=save_path,
            )
        except Exception as e:
            return RouteNetResult(
                warnings=clearance_warnings,
                grid=grid_report,
                success=False,
                net_name=net_name,
                routed_connections=len(routes),
                total_connections=max(0, len(net_pads) - 1),
                error_message=f"Failed to save routed PCB: {e}",
                suggestions=["Check file permissions", "Try specifying a different output_path"],
            )
    else:
        # Routing failed
        return RouteNetResult(
            warnings=clearance_warnings,
            grid=grid_report,
            success=False,
            net_name=net_name,
            total_connections=max(0, len(net_pads) - 1),
            error_message="Autorouter could not find a valid path",
            suggestions=_generate_suggestions(net_status, net_pads, pcb),
        )


def _build_pad_positions(pcb: PCB) -> dict[int, list[tuple[float, float]]]:
    """Build a map of net numbers to pad positions.

    Args:
        pcb: Loaded PCB object

    Returns:
        Dict mapping net numbers to lists of (x, y) positions
    """
    positions: dict[int, list[tuple[float, float]]] = defaultdict(list)

    for fp in pcb.footprints:
        if not fp.reference or fp.reference.startswith("#"):
            continue

        fp_x, fp_y = fp.position
        rotation = fp.rotation
        # KiCad applies the footprint orientation as a NEGATED angle vs standard
        # CCW math (verified vs pcbnew 10.0.1, issue #3739); matches
        # PCB.get_pad_position / core.geometry.rotate_pad_offset.
        rot_rad = math.radians(-rotation)
        cos_r, sin_r = math.cos(rot_rad), math.sin(rot_rad)

        for pad in fp.pads:
            if pad.net_number > 0:
                px, py = pad.position
                rx = px * cos_r - py * sin_r
                ry = px * sin_r + py * cos_r
                positions[pad.net_number].append((fp_x + rx, fp_y + ry))

    return positions


def _estimate_routing_length(pad_positions: list[tuple[float, float]]) -> float:
    """Estimate minimum routing length using minimum spanning tree approximation.

    Args:
        pad_positions: List of (x, y) pad positions

    Returns:
        Estimated routing length in millimeters
    """
    if len(pad_positions) < 2:
        return 0.0

    # Simple approximation: sum of distances in a chain
    # This is an upper bound for MST
    total = 0.0
    remaining = list(pad_positions[1:])
    current = pad_positions[0]

    while remaining:
        # Find closest remaining pad
        min_dist = float("inf")
        min_idx = 0
        for i, pos in enumerate(remaining):
            dist = math.sqrt((pos[0] - current[0]) ** 2 + (pos[1] - current[1]) ** 2)
            if dist < min_dist:
                min_dist = dist
                min_idx = i

        total += min_dist
        current = remaining.pop(min_idx)

    return total


def _estimate_difficulty(
    net_status,
    pad_positions: list[tuple[float, float]],
    pcb: PCB,
) -> tuple[str, str | None]:
    """Estimate routing difficulty for a net.

    Args:
        net_status: NetStatus object from analyzer
        pad_positions: List of (x, y) pad positions
        pcb: Loaded PCB object

    Returns:
        Tuple of (difficulty, reason) where difficulty is "easy", "medium", or "hard"
    """
    if len(pad_positions) < 2:
        return "easy", None

    # Calculate bounding box and distances
    min_x = min(p[0] for p in pad_positions)
    max_x = max(p[0] for p in pad_positions)
    min_y = min(p[1] for p in pad_positions)
    max_y = max(p[1] for p in pad_positions)

    span_x = max_x - min_x
    span_y = max_y - min_y
    max_span = max(span_x, span_y)

    # Check for power nets (often need planes, not traces)
    power_patterns = ["GND", "VCC", "VDD", "VSS", "+", "-", "VBUS", "PWR"]
    is_power = any(p in net_status.net_name.upper() for p in power_patterns)
    if is_power and len(pad_positions) > 4:
        return "hard", "Power net with many connections - consider using copper pour"

    # Check for long distances
    if max_span > 50:
        return "hard", "Long routing distance"
    elif max_span > 25:
        return "medium", "Moderate routing distance"

    # Check for high fanout
    if len(pad_positions) > 8:
        return "hard", f"High fanout net ({len(pad_positions)} pins)"
    elif len(pad_positions) > 5:
        return "medium", f"Multiple connections ({len(pad_positions)} pins)"

    # Check for differential pair patterns
    diff_patterns = ["_P", "_N", "+", "-", "DP", "DM", "D+", "D-"]
    if any(net_status.net_name.endswith(p) for p in diff_patterns):
        return "medium", "Differential pair - length matching may be needed"

    # Check for clock/high-speed patterns
    clock_patterns = ["CLK", "CLOCK", "SCK", "SCLK"]
    if any(p in net_status.net_name.upper() for p in clock_patterns):
        return "medium", "Clock signal - routing length may be important"

    return "easy", None


def _generate_suggestions(net_status, net_pads: list[dict], pcb: PCB) -> list[str]:
    """Generate suggestions for failed routing.

    Args:
        net_status: NetStatus object from analyzer
        net_pads: List of pad info dicts
        pcb: Loaded PCB object

    Returns:
        List of actionable suggestions
    """
    suggestions = []

    # Check for obstacles
    if len(net_pads) > 2:
        suggestions.append("Consider routing in segments (partial routing)")

    # Check for congested areas
    suggestions.append("Check for component placement conflicts")

    # Power net suggestions
    power_patterns = ["GND", "VCC", "VDD", "VSS"]
    if any(p in net_status.net_name.upper() for p in power_patterns):
        suggestions.append("Consider using copper pour for this power net")
        suggestions.append("Use vias to connect to internal power plane")

    # General suggestions
    suggestions.append("Try adjusting layer_preference parameter")
    # Issue #6672: point at automation, never at hand-routing.
    suggestions.append(
        "Diagnose the blocker with `kct net-status --why`; if the router still "
        "cannot complete the net, file it as a router-gap issue"
    )

    return suggestions


def _measure_existing_trace_length(pcb: PCB, net_number: int) -> float:
    """Measure total trace length for a net.

    Args:
        pcb: Loaded PCB object
        net_number: Net number to measure

    Returns:
        Total trace length in millimeters
    """
    total = 0.0
    for seg in pcb.segments_in_net(net_number):
        dx = seg.end[0] - seg.start[0]
        dy = seg.end[1] - seg.start[1]
        total += math.sqrt(dx * dx + dy * dy)
    return total


def _count_vias_on_net(pcb: PCB, net_number: int) -> int:
    """Count vias on a net.

    Args:
        pcb: Loaded PCB object
        net_number: Net number to count

    Returns:
        Number of vias on the net
    """
    return len(list(pcb.vias_in_net(net_number)))


def _get_layers_used(pcb: PCB, net_number: int) -> list[str]:
    """Get list of layers used by a net.

    Args:
        pcb: Loaded PCB object
        net_number: Net number to check

    Returns:
        List of layer names with traces or vias
    """
    layers: set[str] = set()

    for seg in pcb.segments_in_net(net_number):
        layers.add(seg.layer)

    for via in pcb.vias_in_net(net_number):
        layers.update(via.layers)

    return sorted(layers)
