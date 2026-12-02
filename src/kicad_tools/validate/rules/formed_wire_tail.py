"""Verify a hand-formed wire's declared surface projection against its native solder contacts."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from kicad_tools.geometry.copper import pad_board_center, segment_copper_polygon
from kicad_tools.pcb.reinforcement_sidecar import INSTALLED_WIRE_STATUSES
from kicad_tools.physics.wire_gauge import bare_copper_diameter_mm
from kicad_tools.schema.pcb import PCB, Footprint, Pad
from kicad_tools.validate.mask_geometry import (
    ADVANCED_PAD_FEATURES,
    board_mask_margin,
    pad_mask_margin,
    pad_mask_shapes,
)

# Coordinates saved by the exporter have six decimal places in mm.
COORD_TOL = 0.000002


@dataclass(frozen=True)
class FormedWireTail:
    net: str
    layer: str
    points: tuple[tuple[float, float], ...]
    radius: float
    terminal: Footprint
    anchor_pad: Pad
    net_number: int


def _contact(
    pcb: PCB, identity: Any, layer: str, net: str, kind: str
) -> tuple[Footprint, Pad, Any]:
    if not isinstance(identity, dict) or not all(
        isinstance(identity.get(field), str) and identity[field] for field in ("ref", "pad")
    ):
        raise ValueError(f"{kind} requires a footprint ref and numbered pad")
    matches = [
        (fp, pad)
        for fp in pcb.footprints
        if fp.reference == identity["ref"]
        for pad in fp.pads
        if pad.number == identity["pad"]
    ]
    if len(matches) != 1:
        raise ValueError(f"expected one {kind} at {identity['ref']}.{identity['pad']}")
    fp, pad = matches[0]
    if pad.net_name != net or pad.type != ("thru_hole" if kind == "terminal" else "smd"):
        raise ValueError(f"{kind} has the wrong pad type or net")
    side = layer[0]
    if not all(
        {f"{side}.{material}", f"*.{material}"}.intersection(pad.layers)
        for material in ("Cu", "Mask")
    ):
        raise ValueError(f"{kind} needs copper and a solder-mask opening on {layer}")
    if kind == "terminal" and any(
        not {f"{face}.{material}", f"*.{material}"}.intersection(pad.layers)
        for face in ("F", "B")
        for material in ("Cu", "Mask")
    ):
        raise ValueError("the plated terminal must be exposed on both faces")
    if kind == "land" and {f"{side}.Paste", "*.Paste"}.intersection(pad.layers):
        raise ValueError("the hand solder land has a paste aperture")
    node = pad._sexp_node
    if node is not None and any(node.find_child(k) is not None for k in ADVANCED_PAD_FEATURES):
        raise ValueError(f"unsupported {kind} pad geometry")
    drill = node.find_child("drill") if node is not None else None
    if drill is not None and drill.find_child("offset") is not None:
        raise ValueError("offset terminal lands are unsupported")
    version = pcb._sexp.find_child("version") if pcb._sexp is not None else None
    board_margin, declared = board_mask_margin(pcb)
    if board_margin is None:
        raise ValueError("invalid board mask margin")
    margin, _ = pad_mask_margin(
        pad, fp, board_margin, declared, board_version=(version.get_int(0) or 0) if version else 0
    )
    if margin is None or not math.isfinite(margin):
        raise ValueError(f"invalid {kind} mask margin")
    copper, opening = pad_mask_shapes(pad, fp, margin)
    if not opening.buffer(COORD_TOL).covers(copper):
        raise ValueError(f"{kind} copper contact is partly masked")
    return fp, pad, copper


def verify_tail(pcb: PCB, record: dict, tail: dict) -> FormedWireTail:
    from shapely.geometry import LineString, Point  # type: ignore[import-untyped]
    from shapely.ops import unary_union  # type: ignore[import-untyped]

    net, layer = record.get("net"), tail.get("layer")
    if (
        record.get("strategy", "wire") != "wire"
        or not isinstance(record.get("status"), str)
        or record["status"] not in INSTALLED_WIRE_STATUSES
    ):
        raise ValueError("a formed tail requires an installed wire record")
    if (
        layer not in ("F.Cu", "B.Cu")
        or record.get("layer") != {"F.Cu": "B.Cu", "B.Cu": "F.Cu"}[layer]
    ):
        raise ValueError("the tail must emerge on the opposite face of the recorded wire")
    gauge = record.get("wire_gauge_awg")
    if type(gauge) is not int:
        raise ValueError("the wire requires an integer AWG gauge")
    radius = bare_copper_diameter_mm(gauge) / 2
    if not isinstance(net, str) or not net:
        raise ValueError("the wire requires a named net")
    fp, anchor, ring = _contact(pcb, tail.get("terminal"), layer, net, "terminal")
    if anchor.drill_size is not None or anchor.drill is None or anchor.drill < 2 * radius:
        raise ValueError("the terminal needs a round plated hole sized for the wire")
    _, _, land = _contact(pcb, tail.get("land"), layer, net, "land")
    ox, oy = pcb.board_origin or (0.0, 0.0)
    points = tuple((p["x"] - ox, p["y"] - oy) for p in tail["polyline"])
    line = LineString(points)
    if (
        line.is_closed
        or not line.is_simple
        or any(a == b for a, b in zip(points, points[1:], strict=False))
    ):
        raise ValueError(
            "the tail polyline must have distinct consecutive points and no self-crossings"
        )
    center = pad_board_center(anchor, fp.position, fp.rotation)
    anchors = record.get("anchors")
    if (
        not isinstance(anchors, list)
        or len(anchors) != 2
        or not all(
            isinstance(p, dict)
            and all(type(p.get(axis)) in (int, float) and math.isfinite(p[axis]) for axis in "xy")
            for p in anchors
        )
    ):
        raise ValueError("a formed wire requires two recorded anchor coordinates")
    if anchors[0] == anchors[1]:
        raise ValueError("the wire requires distinct anchor positions")
    if math.dist(points[0], center) > COORD_TOL or not any(
        math.dist((p["x"] - ox, p["y"] - oy), center) <= COORD_TOL for p in anchors
    ):
        raise ValueError("the tail must start at its recorded plated terminal")
    # A short toe can extend past the edge of the lap. It still needs to cross
    # the solder land, reach its centre and end within one wire radius of it.
    if (
        land.distance(Point(points[-1])) > radius
        or line.distance(land.centroid) > COORD_TOL
        or line.intersection(land).length < 2 * radius
    ):
        raise ValueError("the tail does not terminate across its exposed solder land")
    copper = [ring, land]
    for segment in pcb.segments_on_layer(layer):
        if segment.net_name == net:
            copper.append(segment_copper_polygon(segment.start, segment.end, segment.width))
    if not unary_union(copper).buffer(COORD_TOL).covers(line.buffer(radius)):
        raise ValueError("native same-net surface copper does not cover the declared wire width")
    return FormedWireTail(net, layer, points, radius, fp, anchor, anchor.net_number)
