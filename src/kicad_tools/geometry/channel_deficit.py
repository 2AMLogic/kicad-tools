"""Prove fixed pad-channel deficits from native clearance witnesses on the upper copper."""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from itertools import product
from typing import NamedTuple

from kicad_tools.core.geometry import rotate_pad_offset
from kicad_tools.core.layers import is_declared_copper_layer, pad_copper_layers
from kicad_tools.geometry.copper import pad_board_center
from kicad_tools.schema.pcb import PCB, Footprint, Pad, Segment

Point = tuple[float, float]
PadRef = tuple[Footprint, Pad]
# Native DRC gives the rule source before its numeric minimum, for instance
# "rule 'Escape clearance'" or "netclass 'Default'". An unidentified rule
# or a distance without a unit cannot establish one side of a channel.
_RULE = re.compile(r"\((.+) (?:clearance|min) (\d+(?:\.\d+)?) mm; actual (\d+(?:\.\d+)?) mm\)$")
_EPS = 1e-9  # mm, below one KiCad coordinate unit


class _Gap(NamedTuple):
    source: str
    required: float
    measured: float
    rule_precision: float
    distance_precision: float


def _half_unit(number: str) -> float:
    """Half the last displayed decimal place in the native millimetre report."""
    return 0.5 * math.pow(10, -len(number.partition(".")[2]))


def _native_gap(finding: dict) -> _Gap | None:
    match = _RULE.search(finding["description"])
    if not match or finding.get("severity") == "exclusion" or finding.get("excluded"):
        return None
    source, required, measured = match.groups()
    if (
        not source.strip()
        or float(required) != finding.get("required_clearance_mm")
        or float(measured) != finding.get("measured_gap_mm")
    ):
        return None
    return _Gap(
        source.strip(), float(required), float(measured), _half_unit(required), _half_unit(measured)
    )


def _dot(point: Point, axis: Point) -> float:
    return point[0] * axis[0] + point[1] * axis[1]


def _pad_bounds(
    footprint: Footprint,
    pad: Pad,
    along: Point,
    across: Point,
    layer: str,
) -> tuple[float, float, float, float] | None:
    """Project a rectangular land with an edge parallel to the traces."""
    w, h = pad.size
    if (
        pad.shape != "rect"
        or min(w, h) <= 0
        or pad.type not in {"smd", "thru_hole", "connect"}
        or layer not in pad_copper_layers(pad.layers, [layer])
        or pad.drill_offset != (0, 0)
    ):
        return None
    node = pad._sexp_node
    if node is not None and any(
        node.find_child(key) is not None for key in ("padstack", "remove_unused_layers")
    ):
        return None
    if pad.type == "thru_hole":
        drill_x, drill_y = pad.drill_size or (pad.drill, pad.drill)
        if drill_x >= w or drill_y >= h:
            return None
    pad_axis = rotate_pad_offset(1, 0, pad.rotation)
    if abs(_dot(pad_axis, across)) * max(w, h) <= _EPS:
        length, width = w, h
    elif abs(_dot(pad_axis, along)) * max(w, h) <= _EPS:
        length, width = h, w
    else:
        return None
    center = pad_board_center(pad, footprint.position, footprint.rotation)
    u, v = _dot(center, along), _dot(center, across)
    return u - length / 2, u + length / 2, v - width / 2, v + width / 2


def _channel_deficit(
    pads: tuple[PadRef, PadRef],
    tracks: tuple[Segment, Segment],
    gaps: list[_Gap],
    nominal_widths: dict[str, float],
    sheet_origin: Point,
) -> dict | None:
    """All four items must share a nonempty interval with constant, witnessed gaps."""
    a, b = tracks
    dx, dy = a.end[0] - a.start[0], a.end[1] - a.start[1]
    length = math.hypot(dx, dy)
    if length == 0 or a.layer != b.layer or any(t.uuid not in nominal_widths for t in tracks):
        return None
    along = (dx / length, dy / length)
    across = (-along[1], along[0])
    if abs(_dot(b.end, across) - _dot(b.start, across)) > _EPS:
        return None
    if _dot(b.start, across) < _dot(a.start, across):
        across = (-across[0], -across[1])

    first, second = (_pad_bounds(fp, pad, along, across, a.layer) for fp, pad in pads)
    if first is None or second is None:
        return None
    intervals = [sorted((_dot(t.start, along), _dot(t.end, along))) for t in tracks]
    start = max(first[0], second[0], *(interval[0] for interval in intervals))
    end = min(first[1], second[1], *(interval[1] for interval in intervals))
    if end - start <= _EPS:
        return None
    wall1, wall2 = first[3], second[2]
    v1, v2 = _dot(a.start, across), _dot(b.start, across)
    distances = (
        v1 - a.width / 2 - wall1,
        v2 - v1 - (a.width + b.width) / 2,
        wall2 - v2 - b.width / 2,
    )
    # Also establishes the ordering pad / trace / trace / pad and rules out
    # attributing an endpoint witness elsewhere to our limiting section.
    if any(
        d < 0 or abs(d - g.measured) > g.distance_precision + _EPS
        for d, g in zip(distances, gaps, strict=True)
    ):
        return None
    available = wall2 - wall1
    required_gaps = sum(g.required for g in gaps)
    required = a.width + b.width + required_gaps
    if required - available <= sum(g.rule_precision for g in gaps) + _EPS:
        return None

    mid = (start + end) / 2
    section = [
        [round(sheet_origin[i] + mid * along[i] + wall * across[i], 9) for i in (0, 1)]
        for wall in (wall1, wall2)
    ]
    ids = [pads[0][1].uuid, a.uuid, b.uuid, pads[1][1].uuid]
    return {
        "layer": a.layer,
        "pads": [{"pad": f"{fp.reference}.{pad.number}", "uuid": pad.uuid} for fp, pad in pads],
        "cross_section_mm": section,  # Sheet coordinates, like KiCad's finding positions.
        "overlap_length_mm": round(end - start, 9),
        "traces": [
            {
                "uuid": t.uuid,
                "net": t.net_name,
                "nominal_width_mm": nominal_widths[t.uuid],
                "corner_width_mm": t.width,
            }
            for t in tracks
        ],
        "gaps": [
            {
                "items": ids[i : i + 2],
                "source": g.source,
                "required_clearance_mm": g.required,
                "measured_gap_mm": g.measured,
            }
            for i, g in enumerate(gaps)
        ],
        "nominal_required_span_mm": round(
            sum(nominal_widths[t.uuid] for t in tracks) + required_gaps, 9
        ),
        "required_span_mm": round(required, 9),
        "available_span_mm": round(available, 9),
        "deficit_mm": round(required - available, 9),
    }


def _pair(a: str, b: str) -> tuple[str, str]:
    return (a, b) if a < b else (b, a)


def channel_deficit_groups(
    pcb: PCB, findings: list[dict], nominal_widths: dict[str, float]
) -> list[dict]:
    """Follow native pad–trace–trace–pad pairs; preserve indices into the original findings."""
    copper = {
        layer.name
        for layer in pcb.layers.values()
        if is_declared_copper_layer(layer.name, layer.type)
    }
    tracks = {t.uuid: t for t in pcb.segments if t.uuid and t.layer in copper}
    pads = {p.uuid: (fp, p) for fp in pcb.footprints for p in fp.pads if p.uuid}
    pad_neighbors: dict[str, set[str]] = defaultdict(set)
    pairs: dict[tuple[str, str], list[int]] = defaultdict(list)
    for index, finding in enumerate(findings):
        if finding["type"] != "clearance" or len(finding["items"]) != 2:
            continue
        left, right = (item.get("uuid", "") for item in finding["items"])
        if left in pads and right in tracks:
            left, right = right, left
        if left in tracks and right in pads:
            pad_neighbors[left].add(right)
        elif left not in tracks or right not in tracks or left == right:
            continue
        pairs[_pair(left, right)].append(index)

    # Every required gap needs one unambiguous rule and measurement. Keep the
    # original row indices even when KiCad reports the same pair more than once.
    rules = {}
    for pair, indices in pairs.items():
        values = {_native_gap(findings[i]) for i in indices}
        if len(values) == 1 and (gap := values.pop()) is not None:
            rules[pair] = gap
    candidates: list[dict] = []
    for a, b in pairs:
        if a not in pad_neighbors or b not in pad_neighbors:
            continue
        for p, q in product(sorted(pad_neighbors[a]), sorted(pad_neighbors[b])):
            if p == q:
                continue
            chain = (_pair(p, a), (a, b), _pair(b, q))
            if not all(pair in rules for pair in chain):
                continue
            proof = _channel_deficit(
                (pads[p], pads[q]),
                (tracks[a], tracks[b]),
                [rules[pair] for pair in chain],
                nominal_widths,
                pcb.board_origin,
            )
            if proof is not None:
                indices = sorted(i for pair in chain for i in pairs[pair])
                candidates.append(
                    {
                        "finding_indices": indices,
                        "member_count": len(indices),
                        "channel_deficit": proof,
                    }
                )
    # A shared native witness cannot identify which of two sections it measures.
    uses = Counter(i for group in candidates for i in group["finding_indices"])
    return [g for g in candidates if all(uses[i] == 1 for i in g["finding_indices"])]
