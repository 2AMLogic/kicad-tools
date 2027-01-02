"""
PCB State Extraction - Structured representation of board state for LLM reasoning.

This module extracts and represents PCB state in a form that:
1. Is human-readable (for LLM consumption)
2. Captures spatial relationships qualitatively
3. Tracks routing progress and violations
4. Enables comparison between states
"""

from dataclasses import dataclass, field
from pathlib import Path

from ..core.geometry import rotate_pad_offset
from ..drc.report import DRCReport
from ..schema.pcb import PCB, Pad, Segment, Via, Zone
from ..schema.physical_identity import footprint_keys


@dataclass
class PadState:
    """State of a single pad."""

    ref: str  # Component reference (e.g., "U1")
    number: str  # Pad number (e.g., "1", "A1")
    x: float  # Position in mm
    y: float  # Position in mm
    net: str  # Net name
    net_id: int  # Net number
    layer: str  # Layer (F.Cu, B.Cu, or through-hole)
    width: float  # Pad width
    height: float  # Pad height
    through_hole: bool = False
    rotation: float = 0.0  # Absolute board angle in degrees, unlike the local pad offset

    @property
    def name(self) -> str:
        """Human-readable pad identifier (e.g., 'U1:1')."""
        return f"{self.ref}:{self.number}"

    @property
    def position(self) -> tuple[float, float]:
        return (self.x, self.y)

    def distance_to(self, other: "PadState") -> float:
        """Manhattan distance to another pad."""
        return abs(self.x - other.x) + abs(self.y - other.y)


@dataclass
class ComponentState:
    """State of a placed component."""

    ref: str  # Reference designator
    footprint: str  # Footprint library:name
    x: float  # Center X in mm
    y: float  # Center Y in mm
    rotation: float  # Rotation in degrees
    layer: str  # F.Cu or B.Cu (component side)
    pads: list[PadState] = field(default_factory=list)
    value: str = ""
    fixed: bool = False  # True if component cannot be moved

    @property
    def position(self) -> tuple[float, float]:
        return (self.x, self.y)

    @property
    def bounds(self) -> tuple[float, float, float, float]:
        """Approximate bounding box (x1, y1, x2, y2)."""
        if not self.pads:
            return (self.x - 1, self.y - 1, self.x + 1, self.y + 1)
        xs = [p.x for p in self.pads]
        ys = [p.y for p in self.pads]
        margin = 0.5
        return (min(xs) - margin, min(ys) - margin, max(xs) + margin, max(ys) + margin)


@dataclass
class TraceState:
    """State of a trace segment."""

    net: str
    net_id: int
    x1: float
    y1: float
    x2: float
    y2: float
    width: float
    layer: str
    uuid: str = ""

    @property
    def length(self) -> float:
        """Euclidean length in mm."""
        return ((self.x2 - self.x1) ** 2 + (self.y2 - self.y1) ** 2) ** 0.5

    @property
    def start(self) -> tuple[float, float]:
        return (self.x1, self.y1)

    @property
    def end(self) -> tuple[float, float]:
        return (self.x2, self.y2)


@dataclass
class ViaState:
    """State of a via."""

    net: str
    net_id: int
    x: float
    y: float
    size: float
    drill: float
    layers: tuple[str, str] = ("F.Cu", "B.Cu")
    uuid: str = ""

    @property
    def position(self) -> tuple[float, float]:
        return (self.x, self.y)


@dataclass
class ZoneState:
    """State of a copper zone/pour."""

    net: str
    net_id: int
    layer: str
    priority: int
    bounds: tuple[float, float, float, float]  # Bounding box
    filled: bool = True


@dataclass
class ViolationState:
    """State of a DRC violation."""

    type: str  # ViolationType string
    severity: str  # "error" or "warning"
    message: str
    x: float
    y: float
    layer: str = ""
    nets: list[str] = field(default_factory=list)
    items: list[str] = field(default_factory=list)

    @property
    def is_error(self) -> bool:
        return self.severity == "error"

    @property
    def position(self) -> tuple[float, float]:
        return (self.x, self.y)


@dataclass
class NetState:
    """State of a net (electrical connection)."""

    name: str
    net_id: int
    pads: list[tuple[str, str]] = field(default_factory=list)  # (ref, pad_number)
    traces: list[TraceState] = field(default_factory=list)
    vias: list[ViaState] = field(default_factory=list)
    is_power: bool = False
    is_ground: bool = False
    is_clock: bool = False
    priority: int = 10  # Lower = higher priority

    @property
    def pad_count(self) -> int:
        return len(self.pads)

    @property
    def is_routed(self) -> bool:
        """True if net has any traces."""
        return len(self.traces) > 0

    @property
    def total_trace_length(self) -> float:
        """Total length of all traces in mm."""
        return sum(t.length for t in self.traces)


@dataclass
class BoardOutline:
    """Board outline polygon."""

    points: list[tuple[float, float]]
    width: float = 0.0
    height: float = 0.0
    center_x: float = 0.0
    center_y: float = 0.0

    @classmethod
    def from_points(cls, points: list[tuple[float, float]]) -> "BoardOutline":
        """Create from list of points, computing dimensions."""
        if not points:
            return cls(points=[])
        xs = [p[0] for p in points]
        ys = [p[1] for p in points]
        min_x, max_x = min(xs), max(xs)
        min_y, max_y = min(ys), max(ys)
        return cls(
            points=points,
            width=max_x - min_x,
            height=max_y - min_y,
            center_x=(min_x + max_x) / 2,
            center_y=(min_y + max_y) / 2,
        )


def _net_state(number: int, name: str) -> NetState:
    """Classify a net by its name and give it a routing priority."""
    name_lower = name.lower()
    is_power = any(p in name_lower for p in ["+", "vcc", "vdd", "3v3", "5v", "12v"])
    is_ground = any(g in name_lower for g in ["gnd", "vss", "ground"])
    is_clock = any(c in name_lower for c in ["clk", "clock", "mclk", "bclk", "lrclk"])

    if is_ground:
        priority = 1  # Ground first
    elif is_power:
        priority = 2  # Then power
    elif is_clock:
        priority = 3  # Then clocks
    else:
        priority = 10  # Everything else

    return NetState(
        name=name,
        net_id=number,
        is_power=is_power,
        is_ground=is_ground,
        is_clock=is_clock,
        priority=priority,
    )


def _outline(pcb: PCB, components: dict[str, ComponentState]) -> BoardOutline:
    """The bounding box of the board outline, in sheet coordinates.

    A board with no Edge.Cuts geometry, or with Edge.Cuts geometry the shared
    outline reader cannot read, gets the box around its components and pads
    plus a 5 mm margin.
    """
    width, height = (0.0, 0.0) if pcb.outline_error else pcb.board_size
    if width or height:
        x, y = pcb.board_origin
        return BoardOutline(
            points=[(x, y), (x + width, y), (x + width, y + height), (x, y + height)],
            width=width,
            height=height,
            center_x=x + width / 2,
            center_y=y + height / 2,
        )

    points = [comp.position for comp in components.values()]
    points += [pad.position for comp in components.values() for pad in comp.pads]
    if not points:
        return BoardOutline.from_points([])
    xs, ys = zip(*points, strict=True)
    margin = 5.0
    return BoardOutline.from_points(
        [
            (min(xs) - margin, min(ys) - margin),
            (max(xs) + margin, min(ys) - margin),
            (max(xs) + margin, max(ys) + margin),
            (min(xs) - margin, max(ys) + margin),
        ]
    )


def _net_name(nets: dict[str, NetState], item: Pad | Segment | Via | Zone) -> str:
    """The name of ``item``'s net, adding to ``nets`` one the board's table omits.

    A pad, track or via numbered 0 is on no net even if the file names one.
    """
    if item.net_number == 0 and not isinstance(item, Zone):
        return ""
    if item.net_name and item.net_name not in nets:
        nets[item.net_name] = _net_state(item.net_number, item.net_name)
    return item.net_name


@dataclass
class PCBState:
    """Complete state of a PCB for reasoning.

    This is the primary interface between the LLM and the PCB.
    It provides a structured, human-readable representation of:
    - Board geometry
    - Component placement
    - Net connections
    - Routing progress
    - DRC violations
    """

    # Board geometry
    outline: BoardOutline
    layers: list[str]

    # Components
    components: dict[str, ComponentState]

    # Nets
    nets: dict[str, NetState]

    # Routing
    traces: list[TraceState]
    vias: list[ViaState]
    zones: list[ZoneState]

    # Violations
    violations: list[ViolationState]

    # Metadata
    source_file: str = ""
    design_rules: dict = field(default_factory=dict)

    # =========================================================================
    # Factory Methods
    # =========================================================================

    @classmethod
    def from_pcb(cls, pcb_path: str | Path, drc_report: DRCReport | None = None) -> "PCBState":
        """Load state from a KiCad PCB file.

        The file is read by :meth:`PCB.load`, the loader the rest of the package
        uses, so a board that stores its nets by name (KiCad 10), with or
        without a net table, loads here as it does everywhere else.

        ``PCB`` reports positions relative to the board origin. This state, and
        the editor that writes commands back, work in sheet coordinates, so the
        origin is added back to every position.
        """
        path = Path(pcb_path)
        pcb = PCB.load(path)
        ox, oy = pcb.board_origin

        nets = {net.name: _net_state(net.number, net.name) for net in pcb.nets.values()}

        # Copper layers end with ".Cu" (F.Cu, B.Cu, In1.Cu), which Edge.Cuts does not.
        layers = [layer.name for layer in pcb.layers.values() if layer.name.endswith(".Cu")]

        components: dict[str, ComponentState] = {}
        # A blank or repeated reference must not drop a footprint's pads from
        # the routing grid. Use the same physical keys as the routing loader.
        footprints = pcb.footprints
        for ref, fp in zip(footprint_keys(footprints), footprints, strict=True):
            x, y = fp.position[0] + ox, fp.position[1] + oy
            pads: list[PadState] = []
            for pad in fp.pads:
                dx, dy = rotate_pad_offset(pad.position[0], pad.position[1], fp.rotation)
                name = _net_name(nets, pad)
                if name:
                    nets[name].pads.append((ref, pad.number))
                pads.append(
                    PadState(
                        ref=ref,
                        number=pad.number,
                        x=x + dx,
                        y=y + dy,
                        net=name,
                        net_id=pad.net_number,
                        layer=pad.layers[0] if pad.layers else "F.Cu",
                        width=pad.size[0],
                        height=pad.size[1],
                        rotation=pad.rotation,
                        through_hole=pad.type == "thru_hole"
                        or any("*.Cu" in layer for layer in pad.layers),
                    )
                )
            components[ref] = ComponentState(
                ref=ref,
                footprint=fp.name,
                x=x,
                y=y,
                rotation=fp.rotation,
                layer=fp.layer,
                pads=pads,
                value=fp.value,
            )

        zones: list[ZoneState] = []
        for zone in pcb.zones:
            bounds = (0.0, 0.0, 0.0, 0.0)
            if zone.polygon:
                xs, ys = zip(*zone.polygon, strict=True)
                bounds = (
                    min(xs) + ox,
                    min(ys) + oy,
                    max(xs) + ox,
                    max(ys) + oy,
                )
            zones.append(
                ZoneState(
                    net=_net_name(nets, zone),
                    net_id=zone.net_number,
                    layer=zone.layer or "F.Cu",
                    priority=zone.priority,
                    bounds=bounds,
                )
            )

        violations: list[ViolationState] = []
        if drc_report:
            for v in drc_report.violations:
                loc = v.primary_location
                violations.append(
                    ViolationState(
                        type=v.type.value,
                        severity="error" if v.is_error else "warning",
                        message=v.message,
                        x=loc.x_mm if loc else 0,
                        y=loc.y_mm if loc else 0,
                        layer=loc.layer if loc else "",
                        nets=v.nets.copy(),
                        items=v.items.copy(),
                    )
                )

        state = cls(
            outline=_outline(pcb, components),
            layers=layers or ["F.Cu", "B.Cu"],
            components=components,
            nets=nets,
            traces=[],
            vias=[],
            zones=zones,
            violations=violations,
            source_file=str(path),
        )
        state.sync_copper(pcb)
        return state

    def sync_copper(self, pcb: PCB) -> None:
        """Make the tracks and vias here those ``pcb`` has now.

        Whoever edits ``pcb`` calls this, so that the next route sees copper
        added since the state was loaded and not copper that is gone.
        """
        ox, oy = pcb.board_origin
        self.traces = []
        self.vias = []
        for net in self.nets.values():
            net.traces = []
            net.vias = []

        for seg in pcb.segments:
            trace = TraceState(
                net=_net_name(self.nets, seg),
                net_id=seg.net_number,
                x1=seg.start[0] + ox,
                y1=seg.start[1] + oy,
                x2=seg.end[0] + ox,
                y2=seg.end[1] + oy,
                width=seg.width,
                layer=seg.layer,
                uuid=seg.uuid,
            )
            self.traces.append(trace)
            if trace.net in self.nets:
                self.nets[trace.net].traces.append(trace)

        for pcb_via in pcb.vias:
            # ``PCB`` has already widened a via with no blind/buried/micro
            # keyword to the through span KiCad reads (issue #6614).
            span = pcb_via.layers if len(pcb_via.layers) >= 2 else ["F.Cu", "B.Cu"]
            via = ViaState(
                net=_net_name(self.nets, pcb_via),
                net_id=pcb_via.net_number,
                x=pcb_via.position[0] + ox,
                y=pcb_via.position[1] + oy,
                size=pcb_via.size,
                drill=pcb_via.drill,
                layers=(span[0], span[-1]),
                uuid=pcb_via.uuid,
            )
            self.vias.append(via)
            if via.net in self.nets:
                self.nets[via.net].vias.append(via)

    # =========================================================================
    # Query Methods
    # =========================================================================

    def get_component(self, ref: str) -> ComponentState | None:
        """Get component by reference."""
        return self.components.get(ref)

    def get_net(self, name: str) -> NetState | None:
        """Get net by name."""
        return self.nets.get(name)

    def get_pad(self, ref: str, pad_num: str) -> PadState | None:
        """Get a specific pad."""
        comp = self.components.get(ref)
        if comp:
            for pad in comp.pads:
                if pad.number == pad_num:
                    return pad
        return None

    def components_near(self, x: float, y: float, radius: float = 10.0) -> list[ComponentState]:
        """Find components within radius of a point."""
        result = []
        for comp in self.components.values():
            dist = abs(comp.x - x) + abs(comp.y - y)
            if dist <= radius:
                result.append(comp)
        return result

    def violations_near(self, x: float, y: float, radius: float = 5.0) -> list[ViolationState]:
        """Find violations within radius of a point."""
        result = []
        for v in self.violations:
            dist = ((v.x - x) ** 2 + (v.y - y) ** 2) ** 0.5
            if dist <= radius:
                result.append(v)
        return result

    # =========================================================================
    # Statistics
    # =========================================================================

    @property
    def unrouted_nets(self) -> list[NetState]:
        """Get nets that have no traces."""
        return [n for n in self.nets.values() if not n.is_routed and n.pad_count >= 2]

    @property
    def routed_nets(self) -> list[NetState]:
        """Get nets that have traces."""
        return [n for n in self.nets.values() if n.is_routed]

    @property
    def shorts(self) -> list[ViolationState]:
        """Get short-circuit violations."""
        return [v for v in self.violations if v.type == "shorting_items"]

    @property
    def clearance_violations(self) -> list[ViolationState]:
        """Get clearance violations."""
        return [v for v in self.violations if v.type == "clearance"]

    @property
    def unconnected_violations(self) -> list[ViolationState]:
        """Get unconnected item violations."""
        return [v for v in self.violations if v.type == "unconnected_items"]

    def summary(self) -> dict:
        """Generate summary statistics."""
        return {
            "board_size": f"{self.outline.width:.1f} x {self.outline.height:.1f} mm",
            "layers": len(self.layers),
            "components": len(self.components),
            "nets_total": len(self.nets),
            "nets_routed": len(self.routed_nets),
            "nets_unrouted": len(self.unrouted_nets),
            "traces": len(self.traces),
            "vias": len(self.vias),
            "zones": len(self.zones),
            "violations_total": len(self.violations),
            "shorts": len(self.shorts),
            "clearance_violations": len(self.clearance_violations),
            "unconnected": len(self.unconnected_violations),
        }

    # =========================================================================
    # LLM Interface
    # =========================================================================

    def to_prompt(self, include_violations: bool = True, max_items: int = 50) -> str:
        """Generate a prompt-friendly representation of the state.

        This is the primary interface for LLM consumption.
        """
        lines = []

        # Board overview
        lines.append("## PCB State")
        lines.append("")
        lines.append(f"Board: {self.outline.width:.1f} x {self.outline.height:.1f} mm")
        lines.append(f"Layers: {', '.join(self.layers)}")
        lines.append(f"Components: {len(self.components)}")
        lines.append("")

        # Routing progress
        lines.append("## Routing Progress")
        lines.append("")
        routed = len(self.routed_nets)
        unrouted = len(self.unrouted_nets)
        total = routed + unrouted
        lines.append(f"Nets routed: {routed}/{total}")
        lines.append(f"Traces: {len(self.traces)}")
        lines.append(f"Vias: {len(self.vias)}")
        lines.append("")

        # Unrouted nets (most important for routing)
        if self.unrouted_nets:
            lines.append("## Unrouted Nets (by priority)")
            lines.append("")
            sorted_unrouted = sorted(self.unrouted_nets, key=lambda n: n.priority)
            for net in sorted_unrouted[:max_items]:
                net_type = ""
                if net.is_power:
                    net_type = " [POWER]"
                elif net.is_ground:
                    net_type = " [GND]"
                elif net.is_clock:
                    net_type = " [CLOCK]"
                lines.append(f"- {net.name}{net_type}: {net.pad_count} pads")
            if len(sorted_unrouted) > max_items:
                lines.append(f"  ... and {len(sorted_unrouted) - max_items} more")
            lines.append("")

        # Violations
        if include_violations and self.violations:
            lines.append("## DRC Violations")
            lines.append("")

            # Group by type
            by_type: dict[str, list[ViolationState]] = {}
            for v in self.violations:
                if v.type not in by_type:
                    by_type[v.type] = []
                by_type[v.type].append(v)

            for vtype, violations in sorted(by_type.items(), key=lambda x: len(x[1]), reverse=True):
                lines.append(f"### {vtype}: {len(violations)}")
                for v in violations[:5]:
                    nets_str = f" [{', '.join(v.nets)}]" if v.nets else ""
                    lines.append(f"  - @({v.x:.1f}, {v.y:.1f}){nets_str}")
                if len(violations) > 5:
                    lines.append(f"  ... and {len(violations) - 5} more")
                lines.append("")

        return "\n".join(lines)
