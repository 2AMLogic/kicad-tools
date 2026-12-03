"""Continuity of a declared protective bond on the board's stored copper."""

from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass, field

from kicad_tools.geometry.copper import padstack_is_modeled, padstack_layer_pads
from kicad_tools.router.connectivity import _UnionFind
from kicad_tools.schema.pcb import PCB
from kicad_tools.sexp import SExp
from kicad_tools.validate.connectivity import ConnectivityValidator
from kicad_tools.validate.copper_contact import (
    FILL,
    PAD,
    TRACK,
    VIA,
    CopperContactGraph,
    CopperItem,
    bonded_layers,
    build_copper_contact_graph,
)


@dataclass
class Barrel:
    kind: str
    at_mm: tuple[float, float]
    layers: list[str]
    land_size_mm: dict[str, tuple[float, float]]
    drill_size_mm: tuple[float, float]
    pad: str | None = None


@dataclass
class BondReport:
    board: str
    net: str
    source: str
    sink: str
    coordinate_frame: str = "sheet-absolute"
    fault_current_withstand: str = "unverified"
    continuity: str = "unverified"
    topology: str | None = None
    endpoint_layers: dict[str, list[str]] = field(default_factory=dict)
    single_layer_routes: list[str] = field(default_factory=list)
    series_barrels: list[Barrel] = field(default_factory=list)
    reason: str | None = None


def _barrel(pcb: PCB, item: CopperItem, layers: list[str]) -> Barrel:
    assert item.center is not None
    x, y = item.center
    ox, oy = pcb.board_origin
    at = (x + ox, y + oy)
    if item.kind == VIA:
        via = pcb.vias[item.key]
        sizes = dict.fromkeys(layers, (via.size, via.size))
        return Barrel(VIA, at, layers, sizes, (via.drill, via.drill))
    fi, pi = item.key
    fp = pcb.footprints[fi]
    pad = fp.pads[pi]
    lands = padstack_layer_pads(pad, layers) or {}
    sizes = {layer: lands.get(layer, pad).size for layer in layers}
    drill = pad.drill_size or (pad.drill, pad.drill)
    return Barrel(PAD, at, layers, sizes, drill, f"{fp.reference}.{pad.number}")


def _removed_lands(node: SExp | None) -> bool:
    if node is None:
        return False
    remove = node.find_child("remove_unused_layers")
    return remove is not None and remove.get_string(0) != "no"


def _geometry_gap(pcb: PCB, graph: CopperContactGraph, net: int, layers: set[str]) -> str | None:
    """Refuse missing items or approximations that could hide or invent a route."""
    present = {(i.kind, i.key): i for i in graph.items}
    for fi, fp in enumerate(pcb.footprints):
        if any(
            zone.keepout is None and (zone.net_number == net or zone.net_name == pcb.nets[net].name)
            for zone in fp._zones
        ):
            return f"Unsupported footprint copper zone on {fp.reference}"
        for pi, pad in enumerate(fp.pads):
            if pad.net_number != net:
                continue
            item = present.get((PAD, (fi, pi)))
            if (
                item is None
                or not item.exact
                or min(pad.size) <= 0
                or _removed_lands(pad._sexp_node)
                or not padstack_is_modeled(pad, item.layers)
                or pad.type not in {"smd", "connect", "thru_hole"}
                or (pad.type == "thru_hole" and min(pad.drill_size or (pad.drill,)) <= 0)
            ):
                return f"Missing or unsupported pad geometry at {fp.reference}.{pad.number}"
    for i, via in enumerate(pcb.vias):
        if via.net_number == net and (
            via.padstack_sizes
            or _removed_lands(pcb.via_source_node(via))
            or not 0 < via.drill < via.size
            or len(set(via.layers)) != 2
            or not set(via.layers) <= layers
        ):
            return f"Missing or unsupported geometry on via {i}"
    for i, seg in enumerate(pcb.segments):
        if seg.net_number == net and (seg.width <= 0 or (TRACK, ("segment", i)) not in present):
            return f"Missing track copper on segment {i}"
    for i, zone in enumerate(pcb.zones):
        if (
            zone.net_number == net
            and zone.keepout is None
            and (
                not zone.filled_polygons
                or any((FILL, (i, j)) not in present for j in range(len(zone.filled_polygons)))
            )
        ):
            return f"Missing filled copper for zone {i}"
    if any(not item.layers or not item.layers <= layers for item in graph.items):
        return "Copper layer missing from board stackup"
    return None


def _route(
    adjacency: dict[int, set[int]], starts: set[int], ends: set[int], cut: int | None = None
) -> list[int]:
    """One route between terminal lands, optionally with one barrel severed."""
    parent: dict[int, int | None] = dict.fromkeys(starts)
    queue = deque(starts)
    while queue:
        node = queue.popleft()
        if node in ends:
            path = [node]
            while (previous := parent[path[-1]]) is not None:
                path.append(previous)
            return path[::-1]
        for other in adjacency[node]:
            if other != cut and other not in parent:
                parent[other] = node
                queue.append(other)
    return []


def check_protective_bond(pcb: PCB, net_name: str, source: str, sink: str) -> BondReport:
    """Check one physical pad pair. A plated terminal can be contacted on any land."""
    report = BondReport(str(pcb.path), net_name, source, sink)
    net = pcb.get_net_by_name(net_name)
    if not net_name or net is None or not net.number:
        report.reason = f"Unknown net {net_name!r}"
        return report
    if source == sink:
        report.reason = "The two physical endpoints must be distinct"
        return report
    ends = []
    for label in (source, sink):
        matches = [
            (fi, pi)
            for fi, fp in enumerate(pcb.footprints)
            for pi, pad in enumerate(fp.pads)
            if f"{fp.reference}.{pad.number}" == label
        ]
        if len(matches) != 1:
            report.reason = f"Expected one physical pad for {label!r}, found {len(matches)}"
            return report
        fi, pi = matches[0]
        if pcb.footprints[fi].pads[pi].net_number != net.number:
            report.reason = f"Pad {label} does not belong to {net_name}"
            return report
        ends.append((fi, pi))

    cv = ConnectivityValidator(pcb)
    graph = build_copper_contact_graph(cv, net.number, with_bonds=True)
    report.reason = _geometry_gap(
        pcb, graph, net.number, {layer.name for layer in pcb.copper_layers}
    )
    if report.reason:
        return report

    _classify(report, pcb, graph, ends, cv._copper_layer_order())
    return report


def _classify(
    report: BondReport,
    pcb: PCB,
    graph: CopperContactGraph,
    ends: list[tuple[int, int]],
    order: list[str],
) -> None:
    # Collapse only same-layer contacts. These foil components survive every
    # barrel cut, including contacts made through the land of the severed via.
    foil = _UnionFind()
    lands: dict[tuple[int, str], int] = {}
    pads = {}
    for i, item in enumerate(graph.items):
        if item.kind == PAD:
            pads[item.key] = i
        for layer in item.layers:
            lands[i, layer] = len(lands)
    for a, b in graph.bonds:
        for layer in bonded_layers(graph.items[a], graph.items[b]):
            foil.union(lands[a, layer], lands[b, layer])
    terminal_foils = []
    for end in ends:
        i = pads[end]
        terminal_foils.append(
            {layer: foil.find(lands[i, layer]) for layer in graph.items[i].layers}
        )
    first, last = terminal_foils
    report.endpoint_layers = {
        label: [layer for layer in order if layer in foils]
        for label, foils in zip((report.source, report.sink), terminal_foils, strict=True)
    }
    report.single_layer_routes = [
        layer for layer in order if layer in first and first[layer] == last.get(layer)
    ]
    if report.single_layer_routes:
        report.continuity = "connected"
        report.topology = "single_layer"
        return

    adjacency: dict[int, set[int]] = defaultdict(set)
    barrels = {}
    for i, item in enumerate(graph.items):
        if len(item.layers) < 2 or item.kind not in {VIA, PAD}:
            continue
        if item.kind == PAD:
            fi, pi = item.key
            if pcb.footprints[fi].pads[pi].type != "thru_hole":
                continue
        barrel = len(lands) + i
        barrels[barrel] = item
        for layer in item.layers:
            component = foil.find(lands[i, layer])
            adjacency[barrel].add(component)
            adjacency[component].add(barrel)

    starts, sinks = set(first.values()), set(last.values())
    route = _route(adjacency, starts, sinks)
    if not route:
        report.continuity = "open"
        return
    report.continuity = "connected"
    # Every mandatory barrel lies on this intact route. Re-test those alone.
    for node in route:
        if node in barrels and not _route(adjacency, starts, sinks, cut=node):
            item = barrels[node]
            report.series_barrels.append(
                _barrel(pcb, item, [layer for layer in order if layer in item.layers])
            )
    report.topology = "series_barrel" if report.series_barrels else "parallel_transfers"
