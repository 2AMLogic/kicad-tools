"""Per-member DC screening for parallel PCB tracks between two plated terminals."""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING

from kicad_tools.physics.ampacity import (
    DEFAULT_TRACE_RISE_C,
    IPC2221_AREA_EXPONENT,
    trace_section_thermal,
)
from kicad_tools.physics.constants import COPPER_CONDUCTIVITY

if TYPE_CHECKING:
    from kicad_tools.manufacturers import TraceWidthTolerance
    from kicad_tools.router.current_paths import ParallelGroup, PathResolution
    from kicad_tools.schema.pcb import PCB

_MODEL = (
    "DC current sharing with equipotential plated terminals, equal copper resistivity at 20 °C "
    "and the current declared for this path. Each independent worst case varies one layer's "
    "width scale with the other layers at their smallest permitted scales. IPC-2221 estimates the rise at the "
    "limiting section. Board-level validation requires separate evidence for thermal coupling, "
    "contact resistance and transient heating."
)


@dataclass(frozen=True)
class _Section:
    start: tuple[float, float]
    end: tuple[float, float]
    length_mm: float
    artwork_width_mm: float


@dataclass(frozen=True)
class _Conductor:
    resistance_ohm: float
    limiting_width_mm: float
    limiting_index: int

    @property
    def conductance(self) -> float:
        return 1.0 / self.resistance_ohm


@dataclass(frozen=True)
class MemberCase:
    resistance_ohm: float
    current_fraction: float
    current_a: float
    capacity_at_target_a: float
    estimated_rise_c: float
    limiting_width_mm: float
    limiting_section_index: int
    width_scale: float | None


@dataclass
class MemberEstimate:
    layer: str
    copper_thickness_mm: float
    sections: list[_Section]
    limiting_section: _Section
    nominal: MemberCase
    all_lower: MemberCase | None = None
    independent_worst: MemberCase | None = None
    width_scale_bounds: tuple[float, float] | None = None

    def _cases(self) -> dict[str, MemberCase]:
        """Every evaluated case by name, in the order the surfaces print them."""
        available = {"nominal": self.nominal}
        if self.all_lower is not None:
            available["all_lower"] = self.all_lower
        if self.independent_worst is not None:
            available["independent_worst"] = self.independent_worst
        return available

    def hottest_case(self) -> tuple[str, MemberCase]:
        return max(self._cases().items(), key=lambda pair: pair[1].estimated_rise_c)

    def largest_share_case(self) -> tuple[str, MemberCase]:
        """The evaluated case in which this member carries the most of the path current.

        A consumer judging a member at its share of the current for something
        other than steady rise -- a pulse, whose split over the pulse is not
        modelled here -- takes this case, so it never under-states the share.
        """
        return max(self._cases().items(), key=lambda pair: pair[1].current_fraction)


@dataclass
class ParallelEstimate:
    status: str
    limitation: str
    members: list[MemberEstimate]
    model: str = _MODEL
    target_rise_c: float = DEFAULT_TRACE_RISE_C

    def to_dict(self) -> dict:
        return asdict(self)


def _topology_limit(pcb: PCB, resolution: PathResolution, group: ParallelGroup) -> str:
    """Prove the two common terminals and each independent series chain on physical copper."""
    from shapely import MultiLineString, line_merge  # type: ignore[import-untyped]

    from kicad_tools.validate.connectivity import ConnectivityValidator
    from kicad_tools.validate.copper_contact import PAD, TRACK, build_copper_contact_graph

    if resolution.source is None or resolution.branch_proof is not None:
        return "The terminal current in these arms has not been established."
    if group.same_layer:
        return "Overlapping conductors on the same layer share copper."

    reference = None
    for branch in group.branches:
        line = line_merge(MultiLineString([(s.start, s.end) for s in branch]))
        if line.geom_type != "LineString" or not line.is_simple or line.is_ring:
            return "A member has overlapping, closed or discontinuous sections."
        if reference is not None and not reference.equals(line):
            return "The member centrelines are not coextensive."
        reference = line
    assert reference is not None
    endpoints = {reference.coords[0], reference.coords[-1]}
    graph = build_copper_contact_graph(
        ConnectivityValidator(pcb), resolution.source.net_number, with_bonds=True
    )
    track_ids = {id(s) for s in group.segments}
    tracks = {
        i
        for i, item in enumerate(graph.items)
        if item.kind == TRACK
        and item.key[0] == "segment"
        and id(pcb.segments[item.key[1]]) in track_ids
    }
    if len(tracks) != len(track_ids):
        return (
            "A via or partial track contact prevents a complete terminal-to-terminal measurement."
        )
    neighbours: dict[int, list[int]] = {i: [] for i in tracks}
    for left, right in graph.bonds:
        if left in tracks:
            neighbours[left].append(right)
        if right in tracks:
            neighbours[right].append(left)
    terminals: dict[int, list[int]] = {}
    for track, contacts in neighbours.items():
        for other in contacts:
            if other in tracks:
                continue
            item = graph.items[other]
            if item.kind != PAD:
                return f"An additional {item.kind} contact can redistribute the branch current."
            terminals.setdefault(other, []).append(track)

    # A verified series chain has two neighbours per section. A third bond
    # is a shortcut even if its centreline is mathematically simple.
    if any(len(contacts) != 2 for contacts in neighbours.values()):
        return "An intermediate contact can redistribute the branch current."

    # A rotated footprint and a track in the board frame can differ by a few
    # float steps at the same position on KiCad's 1 nm coordinate grid.
    def nm(point: tuple[float, float] | None) -> tuple[int, int] | None:
        if point is None:
            return None
        return round(point[0] * 1_000_000), round(point[1] * 1_000_000)

    if len(terminals) != 2 or {nm(graph.items[i].center) for i in terminals} != {
        nm(p) for p in endpoints
    }:
        return "The members need two common, centre-connected plated terminal pads."
    layers = {branch[0].layer for branch in group.branches}
    for index, touching in terminals.items():
        item = graph.items[index]
        fi, pi = item.key
        pad = pcb.footprints[fi].pads[pi]
        if (
            pad.type != "thru_hole"
            or not 0 < pad.drill < min(pad.size)
            or pad.drill_offset != (0, 0)
            or not item.exact
            or not layers.issubset(item.layers)
            or (pad._sexp_node is not None and pad._sexp_node.find("padstack") is not None)
        ):
            return "A terminal has layer-specific or unverified plated contacts."
        if (
            len(touching) != len(layers)
            or {layer for i in touching for layer in graph.items[i].layers} != layers
        ):
            return "The terminal contacts do not provide one connection per layer."
    return ""


def _conductor(sections: list[_Section], widths: list[float], thickness: float) -> _Conductor:
    resistance = (
        1000.0
        / COPPER_CONDUCTIVITY
        * math.fsum(s.length_mm / (w * thickness) for s, w in zip(sections, widths, strict=True))
    )
    pinch = min(range(len(widths)), key=widths.__getitem__)
    return _Conductor(resistance, widths[pinch], pinch)


def _case(
    conductor: _Conductor,
    others_g: float,
    total_a: float,
    layer: str,
    thickness: float,
    width_scale: float | None = None,
) -> MemberCase:
    fraction = conductor.conductance / (conductor.conductance + others_g)
    current = total_a * fraction
    capacity, rise = trace_section_thermal(
        current, conductor.limiting_width_mm * thickness, external=layer in ("F.Cu", "B.Cu")
    )
    return MemberCase(
        conductor.resistance_ohm,
        fraction,
        current,
        capacity,
        rise,
        conductor.limiting_width_mm,
        conductor.limiting_index,
        width_scale,
    )


def estimate_parallel_members(
    pcb: PCB,
    resolution: PathResolution,
    group: ParallelGroup,
    total_a: float,
    tolerance: TraceWidthTolerance | None,
    fallback: TraceWidthTolerance | None,
    upper: TraceWidthTolerance | None,
    *,
    wired: bool,
    nominal_only: bool,
) -> ParallelEstimate:
    """Screen known physical members. State which tolerance scenarios can be evaluated."""
    limit = _topology_limit(pcb, resolution, group)
    if wired:
        limit = "The reinforced net includes a wire with unmodelled contacts."
    if limit:
        return ParallelEstimate("indeterminate", limit, [])
    stackup = pcb.setup.stackup if pcb.setup is not None else ()
    thicknesses = {foil.name: foil.thickness for foil in stackup if foil.type == "copper"}
    sections_by_layer = {}
    nominal, lower, bounds = {}, {}, {}
    for branch in group.branches:
        layer = branch[0].layer
        thickness = thicknesses.get(layer, 0.0)
        if not math.isfinite(thickness) or thickness <= 0:
            return ParallelEstimate(
                "indeterminate", f"The stackup lacks physical copper thickness on {layer}.", []
            )
        sections = [_Section(s.start, s.end, math.dist(s.start, s.end), s.width) for s in branch]
        if any(
            not math.isfinite(s.artwork_width_mm)
            or s.artwork_width_mm <= 0
            or not math.isfinite(s.length_mm)
            or s.length_mm <= 0
            for s in sections
        ):
            return ParallelEstimate(
                "indeterminate", f"A section on {layer} lacks positive dimensions.", []
            )
        sections_by_layer[layer] = sections
        widths = [s.artwork_width_mm for s in sections]
        nominal[layer] = _conductor(sections, widths, thickness)
        if tolerance is None:
            continue
        lows = [tolerance.derated_width_mm(w, fallback=fallback) for w in widths]
        if min(lows) <= 0:
            limit = "The finished-width allowance can remove a section entirely."
            continue
        lower[layer] = _conductor(sections, lows, thickness)
        if upper is None or upper.upper_bound is None:
            continue
        low_factors = [low / w for low, w in zip(lows, widths, strict=True)]
        high_factors = [
            1 + (upper.plus_pct / 100 if upper.plus_pct is not None else (upper.plus_mm or 0.0) / w)
            for w in widths
        ]
        # A common scale must satisfy every section, including different
        # widths governed by an absolute millimetre allowance or a floor.
        bounds[layer] = (max(low_factors), min(high_factors))

    if not nominal_only and not limit:
        if tolerance is None:
            limit = "A lower finished-width tolerance is unavailable."
        elif len(bounds) < len(nominal):
            limit = "An upper finished-width tolerance is unavailable for independent variation."
    members = []
    for layer in sorted(nominal):
        base = nominal[layer]
        sections = sections_by_layer[layer]
        thickness = thicknesses[layer]
        others = math.fsum(c.conductance for name, c in nominal.items() if name != layer)
        member = MemberEstimate(
            layer,
            thickness,
            sections,
            sections[base.limiting_index],
            _case(base, others, total_a, layer, thickness, 1.0),
        )
        if len(lower) == len(nominal):
            others_min = math.fsum(c.conductance for name, c in lower.items() if name != layer)
            member.all_lower = _case(lower[layer], others_min, total_a, layer, thickness)
        if len(bounds) == len(nominal):
            # Other layers draw least at their minima. For this layer, the
            # IPC current/capacity ratio varies as f^(1-a)/(G*f + G_others).
            # Its stationary point can lie strictly inside the tolerance.
            others_min = math.fsum(
                c.conductance * bounds[name][0] for name, c in nominal.items() if name != layer
            )
            a = IPC2221_AREA_EXPONENT
            stationary = ((1 - a) / a) * others_min / base.conductance
            low, high = bounds[layer]
            factor = max(low, min(stationary, high))
            scaled = _Conductor(
                base.resistance_ohm / factor, base.limiting_width_mm * factor, base.limiting_index
            )
            member.width_scale_bounds = bounds[layer]
            member.independent_worst = _case(scaled, others_min, total_a, layer, thickness, factor)
        members.append(member)
    over = any(m.hottest_case()[1].estimated_rise_c > DEFAULT_TRACE_RISE_C for m in members)
    return ParallelEstimate(
        "over_target" if over else "partial" if limit else "pass", limit, members
    )
