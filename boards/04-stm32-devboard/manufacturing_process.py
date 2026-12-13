"""Reviewed two-layer fabrication: ordinary through vias, outside SMT lands.

JLC publishes 0.15 mm mechanical drills on two-layer boards as a paid option.
The seven fine-pitch escapes retain .30/.15 mm diameter/drill but must never
be described as laser microvias or use an unselected via-in-pad process.
"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import json
import math
import uuid
from dataclasses import replace
from pathlib import Path

from kicad_tools.schema.pcb import PCB
from kicad_tools.sexp import parse_file, parse_string, serialize_sexp
from kicad_tools.validate import DRCChecker
from kicad_tools.validate.rules.via_pad_geometry import is_smd_pad, pad_absolute_bbox

SOURCE = "https://jlcpcb.com/capabilities/pcb-capabilities/"
OPTIONS = {
    "layers": 2,
    "via_type": "through",
    "minimum_via_drill_mm": 0.15,
    "minimum_via_diameter_mm": 0.30,
    "minimum_via_annular_ring_mm": 0.075,
    "via_covering": "Tented",
    "paid_factory_option": "0.15 mm minimum via hole size",
    "via_in_pad": False,
    "source": SOURCE,
}
# Exact pad/net/placement contract; copper and UUIDs are checked separately.
# Re-pinned for Issue #7204: Y1 moved 1 mm east (x=+22 -> +23) so its stock
# HC49-4H courtyard clears C2's; no other pad, net or footprint changed.
# Re-pinned for Issue #10194: C15/C16 moved beside U2 pin 1 (rotated 180 deg)
# and C11 moved 0.9 mm north; no other pad, net or footprint changed.
# The reissued board uses the schematic-qualified names on every signal pad.
# Re-pinned for Issue #11694: D1 pads swapped to forward-bias the active-low
# user LED (pad 1 K = /USER_LED, pad 2 A = /LED_K); no other pad, net or
# footprint changed.
PHYSICAL_SHA256 = "f2b8ff2e78e290a58cfe708589760fd7dfd22f23f4d4f7a234a799ad16260ea5"
# ref.pad, net, reviewed original via center, reviewed off-pad center (board relative).
MOVES = [
    ("U1.2", "GND", (10.24, 11.61), (10.24, 12.55)),
    ("U2.35", "GND", (35.163, 19.75), (36.55, 19.75)),
    ("U2.23", "GND", (33.25, 25.838), (33.25, 24.95)),
    ("U2.47", "GND", (28.75, 17.838), (28.75, 19.0)),
    ("U2.8", "GND", (26.837, 22.75), (25.8, 22.75)),
    ("U2.6", "/OSC_OUT", (26.8375, 21.75), (27.95, 21.75)),
    ("U2.39", "/SWO", (32.75, 17.8375), (32.75, 19.0)),
    ("U2.7", "/NRST", (27.3375, 22.25), (28.65, 22.25)),
]
INSET_ROUTE_MOVES = [
    # The inset pad seeds (#5004) route OSC_OUT beside C11.1: move its
    # ordinary 0.30 mm drill another 0.10 mm east to clear the SMT land.
    ("C11.1", "/OSC_OUT", (24.7, 15.75), (24.8, 15.75)),
    # The ordinary through-via OSC_IN escape needs 0.10 mm drill-to-land
    # clearance at C10.1; the original 0.075 mm gap is insufficient.
    ("C10.1", "/OSC_IN", (17.95, 15.20), (17.95, 15.15)),
]
# Issue #6425: the reserved route (``kct route`` with its plane-via
# reservation on, the recipe default since #6425) welds every stranded GND pad
# into the B.Cu pour with a 0.30/0.15 mm through via at the pad edge.  The
# stitch cascade only keeps the DRILL off a same-net land, but this process
# needs 0.10 mm from drill edge to any SMT land (``validate_process``), and
# these welds sit 0.07-0.15 mm (centre to land) from their own land.  Each
# moves straight away from the nearest land point until the drill clears it
# by 0.105 mm, screened by ``select_offpad_position`` like every other bond.
# On the reserved route the ``MOVES`` above are all absent -- the signal
# escapes (U2.6 / U2.39 / U2.7) are already outside-pad router vias, U1.2 and
# the four LQFP VSS pads are bonded by these welds instead of the historical
# stitch / ``tie_power_pads`` in-pad vias -- and each is accepted by the
# complete-physical-net check.  Like ``INSET_ROUTE_MOVES``, a missing weld is
# allowed: the committed (pre-#6425) route has none of them.
WELD_MOVES = [
    ("C1.2", "GND", (4.58, 18.72), (4.58, 18.83)),
    ("C2.2", "GND", (15.58, 10.72), (15.58, 10.83)),
    ("C3.2", "GND", (15.58, 16.72), (15.58, 16.83)),
    ("C10.2", "GND", (19.58, 15.28), (19.58, 15.17)),
    ("C11.2", "GND", (25.58, 16.72), (25.58, 16.83)),
    # Issue #7602 gave the oracle pour welds the router's mask-dam floor, which
    # seats the C10.2 / C11.2 welds on the pad corner (0.160 mm from the land,
    # drill edge 0.085 mm) instead of at the edge midpoint; move each 0.02 mm
    # north so the drill clears the land by the 0.10 mm this process needs.
    ("C10.2", "GND", (19.49, 15.19), (19.49, 15.17)),
    ("C11.2", "GND", (25.49, 15.19), (25.49, 15.17)),
    ("C12.2", "GND", (26.58, 32.72), (26.58, 32.83)),
    ("C13.2", "GND", (31.58, 32.72), (31.58, 32.83)),
    ("C14.2", "GND", (36.58, 32.72), (36.58, 32.83)),
    ("C15.2", "GND", (26.58, 36.72), (26.58, 36.83)),
    ("C16.2", "GND", (31.58, 36.72), (31.58, 36.83)),
    # U1 has two pad-2 lands (pin and tab); one weld each.
    ("U1.2", "GND", (3.95, 10.90), (3.95, 10.93)),
    ("U1.2", "GND", (12.30, 10.00), (12.33, 10.00)),
    ("U2.23", "GND", (33.25, 27.05), (33.25, 27.08)),
    ("U2.47", "GND", (28.75, 16.95), (28.75, 16.92)),
]
# Issue #6425: pour welds whose through via bonds copper on ONE layer only.
# The +3.3V pour is F.Cu-only, so the oracle's U2.36 weld (pad -> F.Cu track
# -> 0.30/0.15 via inside the F.Cu pour) drills a hole that joins nothing:
# the track already ends inside the pour, which the recipe refills after this
# repair.  ``trim_single_layer_welds`` removes exactly these vias (absence is
# allowed, the committed route has none); the post-refill copper LVS and the
# kicad-cli unconnected gate prove the pad still reaches its pour.
SINGLE_LAYER_WELDS = [
    ("U2.36", "+3.3V", (36.40, 19.25)),
]


# Reviewed front-copper paths in board-relative millimetres. The bypass placement
# changes the autorouter's escapes at two MCU pads and its C15 ground-plane bond.
# Match the original tracks, independent of UUID, so other routing variants keep
# their own copper. Before export, validate_bypass_mask_escapes checks the
# resulting openings on the refilled board, including routes that match no path.
_MASK_ESCAPE_PATHS = {
    # End the C15 ground tail at its own tented via, before it passes C16.2.
    "GND": (
        [(23.3, 17.1), (23.3, 18.25), (21.7, 18.25)],
        [(23.3, 17.1), (23.3, 18.15)],
    ),
    # Leave U2.25 along its long axis, follow the reviewed diagonal, and enter
    # D1.1 straight along its vertical centerline (clearing D1/1's F.Mask edge).
    "/USER_LED": (
        [
            (35.1625, 24.75),
            (35.1625, 25.45),
            (35.2, 25.4125),
            (35.2, 25.4),
            (35.95, 24.65),
            (36.05, 24.65),
            (45.45, 15.25),
            (45.45, 12.55),
            (45.95, 12.05),
            (45.95, 12.0),
        ],
        [
            (35.1625, 24.75),
            (36.25, 24.75),
            (36.55, 24.45),
            (36.55, 24.15),
            (45.95, 14.75),
            (45.95, 12.0),
        ],
    ),
    # A straight exit 0.05 mm north of U2.5's centre clears the neighbouring
    # OSC_OUT via and keeps the trace inside the 0.30 mm wide SMT land.
    "/OSC_IN": (
        [
            (26.8375, 21.25),
            (26.1375, 21.25),
            (26.1, 21.2125),
            (26.1, 21.2),
            (25.9, 21.2),
            (24.75, 20.05),
            (21.25, 20.05),
        ],
        [(26.8375, 21.2), (25.89, 21.2), (24.74, 20.05), (21.25, 20.05)],
    ),
}


def repair_bypass_mask_escapes(pcb_path):
    """Replace the three reviewed paths and retain the widths and UUIDs of the surviving tracks."""
    doc = parse_file(pcb_path)
    pcb = PCB(doc)
    ox, oy = pcb.board_origin

    def point(xy):
        return round(xy[0], 6), round(xy[1], 6)

    def update(node, field, xy):
        at = node.find_child(field)
        at.set_atom(0, round(ox + xy[0], 6))
        at.set_atom(1, round(oy + xy[1], 6))

    nodes = {
        node.find_child("uuid").get_string(0): node
        for kind in ("segment", "via")
        for node in doc.find_children(kind)
    }
    changed = False
    for net, (old, new) in _MASK_ESCAPE_PATHS.items():
        _require_net(pcb, net)
        local = [seg for seg in pcb.segments if seg.net_name == net]
        edges = {
            frozenset((point(s.start), point(s.end))): s
            for s in local
            if s.layer == "F.Cu" and s.width == 0.2 and not s.locked
        }
        keys = [frozenset(pair) for pair in zip(old, old[1:], strict=False)]
        if not all(key in edges for key in keys):
            continue
        tracks = [edges[k] for k in keys]
        interior = set(old[1:-1])
        if net == "GND":
            interior.add(old[-1])
        other_tracks = [s for s in local if s not in tracks]
        other_tracks.extend(arc for arc in pcb.arcs if arc.net_name == net)
        if any(
            (s.layer == "F.Cu" and p in interior) or (net == "GND" and p == old[-1])
            for s in other_tracks
            for p in (point(s.start), point(s.end))
        ):
            raise ValueError(f"Board04 {net} mask repair would disconnect a track branch")
        vias = [v for v in pcb.vias if v.net_name == net and point(v.position) in interior]
        if net == "GND":
            if len(vias) != 1 or point(vias[0].position) != old[-1]:
                raise ValueError("Board04 C15 mask repair requires its unbranched ground via")
            update(nodes[vias[0].uuid], "at", new[-1])
        elif vias:
            raise ValueError(f"Board04 {net} mask repair would disconnect a via")
        for seg, a, b in zip(tracks, new, new[1:], strict=False):
            update(nodes[seg.uuid], "start", a)
            update(nodes[seg.uuid], "end", b)
        for seg in tracks[len(new) - 1 :]:
            doc.remove(nodes[seg.uuid])
        changed = True
    if changed:
        Path(pcb_path).write_text(serialize_sexp(doc))


# Board-relative paths on the qualified two-layer layout (#10752). Each entry
# pairs one complete run of the mask-aware seed-42 route with its reviewed
# replacement. Adjacent runs meet at a through via. The other ends stay on the
# same pad or join the existing copper. Widths are the actual finished widths.
_REVIEWED_SIGNAL_RUNS = {
    # Exit U2.44 to the north so BOOT0 does not pass back through its mask opening.
    "/BOOT0": (
        (
            "F.Cu",
            0.2,
            [(30.25, 17.8375), (30.25, 17.1375), (30.3, 17.1875), (30.3, 18.65), (33.65, 22)],
            [(30.25, 17.838), (30.25, 16.83), (31.23, 15.85), (39.85, 15.85), (41.95, 17.95)],
        ),
        ("B.Cu", 0.2, [(33.65, 22), (39.5, 22)], [(41.95, 17.95), (42.8, 18.8)]),
        ("F.Cu", 0.2, [(39.5, 22), (46, 22)], [(42.8, 18.8), (46, 22)]),
    ),
    # These two debug paths and BOOT0 leave the 3.3 V front pour continuous.
    "/SWCLK": (
        (
            "F.Cu",
            0.2,
            [
                (33.75, 17.8375),
                (33.75, 17.1375),
                (33.8, 17.1875),
                (33.8, 17.2),
                (35.1, 18.5),
                (41.4, 18.5),
            ],
            [(33.75, 17.8375), (34.5875, 17), (40.2, 17)],
        ),
        (
            "B.Cu",
            0.2,
            [(41.4, 18.5), (52.7, 18.5), (54.1, 19.9)],
            [(40.2, 17), (51.2, 17), (54.1, 19.9)],
        ),
    ),
    "/SWDIO": (
        ("B.Cu", 0.2, [(39.7, 20.2), (41.3, 20.2)], [(39.7, 20.2), (45, 20.2)]),
        ("F.Cu", 0.2, [(41.3, 20.2), (52.99, 20.2)], [(45, 20.2), (52.99, 20.2)]),
    ),
    # Land the finished through via west of C11.1, clear of its F.Mask opening.
    "/OSC_OUT": (
        (
            "F.Cu",
            0.2,
            [(24, 15.1), (23.65, 15.45), (23.035, 15.45)],
            [(24, 15.1), (23.635, 15.1), (23.035, 15.7)],
        ),
        (
            "B.Cu",
            0.5,
            [(23.035, 15.45), (25.6375, 18.0525), (25.6375, 21.75)],
            [(23.035, 15.7), (25.6375, 18.3025), (25.6375, 21.75)],
        ),
    ),
}

# This B.Cu bridge stitches the two 3.3 V front islands of the input layout.
# Only the simultaneous signal repair makes it redundant. The authoritative
# refill and clean copper LVS run before manufacturing export.
_POWER_BRIDGE = [(30.67, 19.85), (31.47, 19.05), (31.52, 19.05)]


# Keep the same tented, paid-drill ground bonds when the stitcher finds a
# different off-pad position. Each tail starts at the named ground pad. Its
# final point is the through via onto the back ground plane.
_REVIEWED_GROUND_BONDS = (
    ("U2", "8", 0.2, [(28.08, 22.75)], [(28.08, 22.75), (28.08, 23.25)]),
    ("U2", "23", 0.2, [(33.25, 27.4)], [(33.25, 27.4), (33.75, 27.4)]),
    ("U2", "35", 0.2, [(36.4, 19.75)], [(36.4, 19.75), (36.4, 19.25)]),
    ("U2", "47", 0.2, [(28.75, 19.08)], [(28.75, 19.08), (29.25, 19.08)]),
    (
        "J1",
        "6",
        0.5,
        [(55.5, 28.85), (56.55, 28.85)],
        [(56.35, 28.35), (56.35, 28.85), (56.2, 28.85)],
    ),
)


def repair_reviewed_routes(pcb_path):
    """Restore the reviewed signal paths, ground bonds and continuous front power plane."""
    from collections import defaultdict
    from itertools import pairwise

    doc = parse_file(pcb_path)
    pcb = PCB(doc)
    ox, oy = pcb.board_origin

    def point(xy):
        return round(xy[0], 6), round(xy[1], 6)

    def edge(net, layer, width, a, b):
        return net, layer, width, *sorted((point(a), point(b)))

    def hole(net, size, at):
        return net, size, 0.15, ("F.Cu", "B.Cu"), point(at)

    def ground_bond_keys(path, width):
        return [
            hole("GND", 0.3, path[-1]),
            *(edge("GND", "F.Cu", width, a, b) for a, b in pairwise(path)),
        ]

    nodes = {
        n.find_child("uuid").get_string(0): n
        for kind in ("segment", "via")
        for n in doc.find_children(kind)
    }
    by_geometry = defaultdict(list)
    for s in pcb.segments:
        key = edge(s.net_name, s.layer, s.width, s.start, s.end)
        by_geometry[key].append(s.uuid)
    for v in pcb.vias:
        key = (v.net_name, v.size, v.drill, tuple(v.layers), point(v.position))
        by_geometry[key].append(v.uuid)

    edits = {}
    reviewed = set()
    affected = set()
    additions = []

    def plan_run(net, layer, width, old, new):
        for i, (a, b) in enumerate(pairwise(old)):
            fields = {"start": new[i], "end": new[i + 1]} if i + 1 < len(new) else None
            edits[edge(net, layer, width, a, b)] = fields
        for a, b in pairwise(new[len(old) - 1 :]):
            additions.append((net, layer, width, a, b))
        affected.update((net, p) for p in set(old) - set(new))

    for net, runs in _REVIEWED_SIGNAL_RUNS.items():
        _require_net(pcb, net)
        for index, (layer, width, old, new) in enumerate(runs):
            if index:
                edits[hole(net, 0.6, old[0])] = {"at": new[0]}
                reviewed.add(hole(net, 0.6, new[0]))
            plan_run(net, layer, width, old, new)
            reviewed.update(edge(net, layer, width, a, b) for a, b in pairwise(new))

    rail = "+3.3V"
    for a, b in pairwise(_POWER_BRIDGE):
        edits[edge(rail, "B.Cu", 0.5, a, b)] = None
    for at in (_POWER_BRIDGE[0], _POWER_BRIDGE[-1]):
        edits[hole(rail, 0.3, at)] = None
    affected.update((rail, p) for p in _POWER_BRIDGE)
    rail_items = [item for item in (*pcb.segments, *pcb.arcs, *pcb.vias) if item.net_name == rail]
    if not rail_items and all(len(by_geometry[k]) == 1 for k in reviewed):
        edits.clear()
        affected.clear()
        additions.clear()
    elif len(rail_items) != 4 or any(len(by_geometry[k]) != 1 for k in edits):
        raise ValueError("Board04 signal repair requires the four known routes and 3.3 V bridge")

    for ref, pin, width, old_tail, new_tail in _REVIEWED_GROUND_BONDS:
        pad = pcb.get_pad_position(ref, pin)
        if pad is None:
            raise ValueError(f"Board04 ground bond requires pad {ref}.{pin}")
        old, new = [point(pad), *old_tail], [point(pad), *new_tail]

        if all(len(by_geometry[k]) == 1 for k in ground_bond_keys(new, width)):
            continue
        if any(len(by_geometry[k]) != 1 for k in ground_bond_keys(old, width)):
            raise ValueError(f"Board04 ground repair requires the known bond on {ref}.{pin}")
        plan_run("GND", "F.Cu", width, old, new)
        edits[hole("GND", 0.3, old[-1])] = {"at": new[-1]}
        affected.add(("GND", old[-1]))

    if not edits:
        return
    if any(by_geometry[edge(net, layer, width, a, b)] for net, layer, width, a, b in additions):
        raise ValueError("Board04 route repair found a partially installed ground tail")
    owned = {by_geometry[k][0] for k in edits}
    for item in (*pcb.segments, *pcb.arcs):
        if item.uuid in owned:
            if item.locked:
                raise ValueError(f"Board04 route repair would move locked track {item.uuid}")
        elif any((item.net_name, point(p)) in affected for p in (item.start, item.end)):
            raise ValueError(f"Board04 route repair would disconnect track {item.uuid}")
    for via in pcb.vias:
        if via.uuid in owned:
            if via.locked or via.via_type not in (None, "through") or via.padstack_sizes:
                raise ValueError(
                    f"Board04 route repair requires an unlocked through via {via.uuid}"
                )
        elif (via.net_name, point(via.position)) in affected:
            raise ValueError(f"Board04 route repair would disconnect via {via.uuid}")

    for key, fields in edits.items():
        node = nodes[by_geometry[key][0]]
        if fields is None:
            doc.remove(node)
            continue
        for name, (x, y) in fields.items():
            child = node.find_child(name)
            child.set_atom(0, round(ox + x, 6))
            child.set_atom(1, round(oy + y, 6))
    for net, layer, width, a, b in additions:
        pcb.add_trace(a, b, net=net, layer=layer, width=width)
    Path(pcb_path).write_text(serialize_sexp(doc))


def validate_bypass_mask_escapes(pcb_path):
    """Check the reviewed front mask openings on the board being packaged."""
    from kicad_tools.validate.mask_copper import (
        assess_attributed_geometry,
        default_request_for_manufacturer,
    )
    from kicad_tools.validate.mask_copper_geometry import inspect_attributed_mask_geometry

    policy = default_request_for_manufacturer("jlcpcb-tier1").policy
    geometry = inspect_attributed_mask_geometry(pcb_path)
    assessment = assess_attributed_geometry(geometry, policy)
    if assessment.coverage != "complete":
        raise ValueError("Board04 front mask check incomplete: " + ", ".join(assessment.reasons))

    reviewed = {"C16/2", "C11/1", "U2/25", "U2/5", "U2/44"}
    film = geometry.exported.layers.get("F.Mask")
    openings = {}
    for uid, item in geometry.objects.items():
        ref = item.get("pad_ref")
        aperture = item["layers_geometry"].get("F.Mask")
        if (
            ref in reviewed
            and aperture is not None
            and film is not None
            and film.intersection(aperture).area > 0
        ):
            openings[uid] = ref
    missing = reviewed.difference(openings.values())
    if missing:
        raise ValueError("Board04 missing front mask opening: " + ", ".join(sorted(missing)))

    for measurement in assessment.measurements:
        if measurement.mask_side != "F.Mask" or measurement.disposition not in (
            "violation",
            "uncertain",
        ):
            continue
        refs = sorted(openings[uid] for uid in measurement.opening_uuids if uid in openings)
        if refs:
            raise ValueError(
                f"Board04 front mask {', '.join(refs)} to {measurement.conductor_net} "
                f"{measurement.conductor_kind} {measurement.conductor_uuid}: "
                f"{measurement.clearance_mm:.4f} mm ({measurement.disposition}, "
                f"required {policy.clearance_mm:.3f} mm)"
            )


def _require_net(pcb, net):
    if pcb.get_net_by_name(net) is None:
        raise ValueError(f"Board04 missing reviewed net {net}")


def physical_fingerprint(path):
    pcb = PCB.load(path)

    def rounded(x):
        if isinstance(x, float):
            return round(x, 6)
        if isinstance(x, (list, tuple)):
            return [rounded(v) for v in x]
        return x

    data = [
        pcb.board_origin,
        pcb.board_size,
        sorted(pcb.get_board_outline_segments()),
        parse_file(path).find_child("general").find_child("thickness").get_float(0),
        sorted(l.name for l in pcb.copper_layers),
        [
            (
                f.reference,
                f.name,
                f.value,
                f.layer,
                f.position,
                f.rotation,
                [
                    (
                        p.number,
                        p.position,
                        p.rotation,
                        p.size,
                        p.drill,
                        p.net_name,
                        p.type,
                        p.shape,
                        sorted(p.layers),
                    )
                    for p in sorted(f.pads, key=lambda p: (p.number, p.position))
                ],
            )
            for f in sorted(pcb.footprints, key=lambda f: f.reference)
            # Issue #8532: assembly-prep fiducials are added after review and
            # carry no pads on a net; they are not part of the reviewed design.
            if not f.name.startswith("Fiducial:")
        ],
    ]
    return hashlib.sha256(json.dumps(rounded(data), sort_keys=True).encode()).hexdigest()


def select_offpad_position(pcb, via, ref, preferred, layers):
    """Screen the complete bond; reuse the generic off-pad candidate ladder."""
    from shapely.geometry import LineString, Point, Polygon

    from kicad_tools.cli import relocate_in_pad_vias as relocation

    rules = process_rules()
    pads = relocation._collect_smd_pads_by_net(pcb)
    holes = relocation._collect_tht_pads(pcb)
    region = relocation._alternative_board_region(pcb)

    def safe(target):
        if not relocation._alternative_contained(region, via, target, 0.15):
            return False
        path, center = LineString([via.position, target]), Point(target)
        if region is None:
            return False  # This board's pinned design always has a closed outline.
        if path.distance(region.boundary) < 0.075 + rules.min_copper_to_edge_mm or center.distance(
            region.boundary
        ) < max(
            via.size / 2 + rules.min_copper_to_edge_mm, via.drill / 2 + rules.min_hole_to_edge_mm
        ):
            return False
        for zone in pcb.zones:
            if zone.keepout is None:
                continue
            area = Polygon(zone.polygon)
            if not area.is_valid or area.is_empty:
                return False
            zone_layers = set(zone.layers or [zone.layer])
            through_layers = {layer.name for layer in pcb.copper_layers}
            if zone_layers & {"*.Cu", "F&B.Cu"}:
                zone_layers |= through_layers
            if (
                not zone.keepout.vias_allowed
                and zone_layers & through_layers
                and center.distance(area) <= via.size / 2
            ):
                return False
            if (
                not zone.keepout.tracks_allowed
                and zone_layers & set(layers)
                and path.distance(area) <= 0.075
            ):
                return False
        if any(
            relocation._dist_point_to_aabb(*target, pad_absolute_bbox(pad, fp))
            < via.drill / 2 + 0.10 - 1e-6
            for fp in pcb.footprints
            for pad in fp.pads
            if is_smd_pad(pad)
        ):
            return False
        return (
            relocation._check_clearance(
                pcb,
                via,
                *target,
                pads,
                holes,
                rules.min_clearance_mm,
                rules.min_hole_to_hole_mm,
                0.10,
            )
            is None
            and relocation._check_stub_clearance(
                pcb,
                via,
                target,
                layers,
                0.15,
                rules.min_clearance_mm,
                0.10,
            )
            is None
        )

    if safe(preferred):
        return preferred
    reference, number = ref.rsplit(".", 1)
    footprint = next(fp for fp in pcb.footprints if fp.reference == reference)
    pad = next(pad for pad in footprint.pads if pad.number == number)
    target = relocation._first_offpad_signal_candidate(
        pcb,
        via,
        pad_absolute_bbox(pad, footprint),
        pads,
        holes,
        rules.min_clearance_mm,
        rules.min_hole_to_hole_mm,
        layers,
        0.15,
        0.10,
        search_alternatives=True,
        candidate_predicate=safe,
    )
    if target is None or not safe(target):
        raise ValueError(f"No clearance-safe off-pad bond for {ref}")
    return target


def has_verified_offpad_bond(pcb, ref, net, old):
    """Recognize this repair's complete, still-clear bond before zone refill."""
    for via in pcb.vias:
        if pcb.nets[via.net_number].name != net:
            continue
        target = tuple(round(value, 6) for value in via.position)
        required_layers = {"F.Cu"}
        bonded_layers = set()
        for segment in pcb.segments:
            if segment.net_number != via.net_number:
                continue
            if any(math.dist(endpoint, old) < 0.001 for endpoint in (segment.start, segment.end)):
                required_layers.add(segment.layer)
            expected_id = str(
                uuid.uuid5(uuid.NAMESPACE_URL, f"board04-offpad:{ref}:{target}:{segment.layer}")
            )
            if (
                segment.uuid == expected_id
                and math.dist(segment.start, old) < 0.001
                and math.dist(segment.end, target) < 0.001
                and segment.width == 0.15
            ):
                bonded_layers.add(segment.layer)
        if not required_layers <= bonded_layers:
            continue
        position = via.position
        try:
            via.position = old
            checked = select_offpad_position(pcb, via, ref, target, sorted(required_layers))
            if math.dist(checked, target) < 1e-6:
                return True
        except ValueError:
            continue
        finally:
            via.position = position
    return False


def repair(pcb_path):
    """Validate all staged repairs before publishing the board and options."""
    import os
    import shutil
    import tempfile

    pcb_path = Path(pcb_path)
    with tempfile.TemporaryDirectory(prefix=".board04-repair-", dir=pcb_path.parent) as tmp:
        staged = Path(tmp) / pcb_path.name
        shutil.copy2(pcb_path, staged)
        changed = _repair_staged(staged)
        # Both artifacts have passed process validation before either write.
        os.replace(staged, pcb_path)
        os.replace(
            Path(tmp) / "manufacturing-requirements.json",
            pcb_path.parent / "manufacturing-requirements.json",
        )
    return changed


@contextlib.contextmanager
def _zone_fills_detached(doc):
    """Hold every zone's ``filled_polygon`` children out of ``doc`` meanwhile.

    The repair loop screens each move on a fresh model of ``doc`` with the
    obsolete fill removed.  Deep-copying the full board per move and then
    discarding the fill cost most of a repair run (issue #7374), so the fill
    is detached once instead and each move copies only the rest.  No move
    edits a zone, so restoring the saved child lists is exact.
    """
    saved = [(zone, zone.children) for zone in doc.find_children("zone")]
    for zone, children in saved:
        zone.children = [c for c in children if c.is_atom or c.name != "filled_polygon"]
    try:
        yield
    finally:
        for zone, children in saved:
            zone.children = children


def _repair_staged(pcb_path):
    """Move reviewed escapes/route vias and add a tail on every used layer."""
    pcb_path = Path(pcb_path)
    if physical_fingerprint(pcb_path) != PHYSICAL_SHA256:
        raise ValueError("Board04 physical design changed: review new via escapes")
    pcb, doc = PCB.load(pcb_path), parse_file(pcb_path)
    ox, oy = pcb.board_origin
    with _zone_fills_detached(doc):
        changed = _apply_moves(pcb_path, doc, ox, oy)
    for via in doc.find_children("via"):
        via.remove_child("tenting")
        via.add(parse_string("(tenting (front yes) (back yes))"))
    pcb_path.write_text(serialize_sexp(doc))
    trim_obsolete_nrst_tail(pcb_path)
    trim_redundant_gnd_stitch(pcb_path)
    trim_single_layer_welds(pcb_path)
    (pcb_path.parent / "manufacturing-requirements.json").write_text(
        json.dumps(OPTIONS, indent=2) + "\n"
    )
    validate_process(pcb_path, check_native=False)
    return changed


def _apply_moves(pcb_path, doc, ox, oy):
    """Apply every reviewed move to ``doc``; return how many moved."""
    changed = 0
    for move in MOVES + INSET_ROUTE_MOVES + WELD_MOVES:
        # The recipe refills after repair. Screen fixed copper against the
        # current staged moves, without treating obsolete fill as an obstacle.
        # Keep zone boundaries and keepouts in the geometry model.
        pcb = PCB(copy.deepcopy(doc))
        for zone in pcb.zones:
            zone.filled_polygons.clear()
        ref, net, old, new = move
        _require_net(pcb, net)
        choices = [
            (i, v)
            for i, v in enumerate(pcb.vias)
            if pcb.nets[v.net_number].name == net and math.dist(v.position, old) < 0.001
        ]
        if not choices:
            if has_verified_offpad_bond(pcb, ref, net, old):
                continue
            if any(
                pcb.nets[v.net_number].name == net and math.dist(v.position, new) < 0.001
                for v in pcb.vias
            ):
                continue
            # The pinned historical route has no C11 transition at this
            # location. Its absence is allowed; validate_process below still
            # checks every drill against every SMT land on either variant.
            if move in INSET_ROUTE_MOVES or move in WELD_MOVES:
                continue
            # A fresh route may connect this circuit through a different
            # outside-pad via (or entirely on the surface). The fingerprint
            # above pins every pad/net identity. Accept that alternative only
            # when physical copper joins exactly the complete expected net;
            # missing pads, opens, and foreign-terminal shorts still fail.
            # validate_process below checks every resulting drill/SMT gap.
            from kicad_tools.validate.connectivity import ConnectivityValidator

            expected = frozenset(
                f"{fp.reference}.{pad.number}"
                for fp in pcb.footprints
                for pad in fp.pads
                if pad.net_name == net
            )
            if (
                ref in expected
                and len(expected) >= 2
                and ConnectivityValidator(pcb_path).extract_pad_partition().count(expected) == 1
            ):
                continue
            raise ValueError(f"Missing reviewed escape {ref}: cannot apply fixed repair")
        if len(choices) != 1:
            raise ValueError(f"Ambiguous escape {ref}")
        i, v = choices[0]
        layers = {"F.Cu"}
        for segment in pcb.segments:
            if segment.net_number == v.net_number and any(
                math.dist(p, v.position) < 0.001 for p in [segment.start, segment.end]
            ):
                layers.add(segment.layer)
        new = tuple(
            round(value, 6) for value in select_offpad_position(pcb, v, ref, new, sorted(layers))
        )
        node = doc.find_children("via")[i]
        at = node.find_child("at")
        at.set_atom(0, new[0] + ox)
        at.set_atom(1, new[1] + oy)
        node.children = [c for c in node.children if not (c.is_atom and c.value == "micro")]
        node.remove_child("tenting")
        node.add(parse_string("(tenting (front yes) (back yes))"))
        for layer in sorted(layers):
            net_expr = serialize_sexp(node.find_child("net"))
            uid = uuid.uuid5(uuid.NAMESPACE_URL, f"board04-offpad:{ref}:{new}:{layer}")
            doc.add(
                parse_string(
                    f"(segment (start {v.position[0] + ox} {v.position[1] + oy}) "
                    f'(end {new[0] + ox} {new[1] + oy}) (width 0.15) (layer "{layer}") '
                    f'{net_expr} (uuid "{uid}"))'
                )
            )
        changed += 1
    return changed


def trim_redundant_gnd_stitch(pcb_path):
    """Remove the reviewed redundant stitch crossing U2's unused bottom pads.

    U2.23 has its own off-pad ground bond after repair. The additional
    0.60/0.30 mm stitch at (32.01, 26.16) cuts U2.20/U2.21 solder lands;
    its surface tail also joins unused pins. Remove only this exact pair,
    and only when all net-assigned pad connectivity survives unchanged.
    """
    import tempfile

    from kicad_tools.validate.connectivity import ConnectivityValidator

    pcb_path = Path(pcb_path)
    pcb = PCB.load(pcb_path)
    origin, end = (33.25, 26.16), (32.01, 26.16)
    vias = [
        v
        for v in pcb.vias
        if v.net_name == "GND"
        and math.dist(v.position, end) < 0.001
        and abs(v.size - 0.6) < 1e-6
        and abs(v.drill - 0.3) < 1e-6
    ]
    if not vias:
        return 0
    tails = [
        s
        for s in pcb.segments
        if s.net_name == "GND"
        and s.layer == "F.Cu"
        and abs(s.width - 0.2) < 1e-6
        and any(
            math.dist(a, origin) < 0.001 and math.dist(b, end) < 0.001
            for a, b in ((s.start, s.end), (s.end, s.start))
        )
    ]
    if len(vias) != 1 or len(tails) != 1:
        raise ValueError("Ambiguous redundant Board04 ground stitch")
    bound = {
        f"{fp.reference}.{pad.number}" for fp in pcb.footprints for pad in fp.pads if pad.net_name
    }

    def partition(path):
        return {
            frozenset(component & bound)
            for component in ConnectivityValidator(path).extract_pad_partition()
            if component & bound
        }

    before = partition(pcb_path)
    remove = {vias[0].uuid, tails[0].uuid}
    doc = parse_file(pcb_path)
    doc.children = [
        node
        for node in doc.children
        if not (
            node.name in ("via", "segment")
            and node.find_child("uuid")
            and node.find_child("uuid").get_string(0) in remove
        )
    ]
    candidate_text = serialize_sexp(doc)
    with tempfile.TemporaryDirectory(prefix="board04-stitch-check-") as directory:
        candidate = Path(directory) / pcb_path.name
        candidate.write_text(candidate_text)
        if partition(candidate) != before:
            raise ValueError("Board04 ground stitch is required for pad connectivity")
    pcb_path.write_text(candidate_text)
    return 1


def trim_single_layer_welds(pcb_path):
    """Remove the reviewed pour-weld vias that bond copper on one layer only.

    Only a via listed in ``SINGLE_LAYER_WELDS`` is touched, and only when the
    shared topology checker reports it ``via_dangling`` and every layer it
    bonds carries a zone of its own net whose outline holds the via, so the
    weld track's end lies inside that pour once it is refilled.
    """
    from shapely.geometry import Point, Polygon

    from kicad_tools.validate.rules.dangling_copper import DanglingCopperRule

    pcb_path = Path(pcb_path)
    pcb = PCB.load(pcb_path)
    findings = DanglingCopperRule().check(pcb, process_rules()).violations
    remove = set()
    for ref, net, at in SINGLE_LAYER_WELDS:
        vias = [
            v
            for v in pcb.vias
            if pcb.nets[v.net_number].name == net and math.dist(v.position, at) < 0.001
        ]
        if not vias:
            continue
        if len(vias) != 1:
            raise ValueError(f"Ambiguous single-layer weld {ref}")
        via = vias[0]
        if not any(
            finding.rule_id == "via_dangling"
            and net in finding.nets
            and math.dist(finding.location, at) < 0.001
            for finding in findings
        ):
            continue
        bonded = {
            s.layer
            for s in pcb.segments
            if s.net_number == via.net_number
            and any(math.dist(p, via.position) < 0.001 for p in (s.start, s.end))
        }
        pours = {
            zone.layer
            for zone in pcb.zones
            if zone.keepout is None
            and zone.net_name == net
            and Polygon(zone.polygon).contains(Point(at).buffer(via.size / 2))
        }
        if len(bonded) != 1 or not bonded <= pours:
            raise ValueError(f"Single-layer weld {ref} does not end inside its own pour")
        remove.add(at)
    if not remove:
        return 0
    ox, oy = pcb.board_origin
    net_names = {num: net.name for num, net in pcb.nets.items()}

    def listed(node) -> bool:
        if node.name != "via":
            return False
        at = node.find_child("at")
        net = node.find_child("net")
        name = net.get_string(0) if net is not None else None
        if net is not None and name is not None and name.lstrip("-").isdigit():
            name = net_names.get(int(name), name)
        return any(
            math.dist((at.get_float(0) - ox, at.get_float(1) - oy), pos) < 0.001 and name == wnet
            for _, wnet, pos in SINGLE_LAYER_WELDS
            if pos in remove
        )

    doc = parse_file(pcb_path)
    doc.children = [node for node in doc.children if not listed(node)]
    pcb_path.write_text(serialize_sexp(doc))
    return len(remove)


def trim_obsolete_nrst_tail(pcb_path):
    """Remove the unbonded back-layer remnant of U2.7's relocated escape.

    Some router builds leave the pad-to-old-via hop on both copper layers.
    The front hop still connects the SMT pad; its back-layer duplicate may
    terminate in empty space after the via moves. Only remove that exact hop
    when the shared topology checker confirms the old pad end is unbonded.
    """
    from kicad_tools.validate.rules.dangling_copper import DanglingCopperRule

    pcb_path = Path(pcb_path)
    pcb = PCB.load(pcb_path)
    _, net, old, _ = next(move for move in MOVES if move[0] == "U2.7")
    _require_net(pcb, net)
    pad_end = (old[0] - 0.5, old[1])
    candidates = [
        segment
        for segment in pcb.segments
        if segment.layer == "B.Cu"
        and pcb.nets[segment.net_number].name == net
        and any(
            math.dist(a, pad_end) < 0.001 and math.dist(b, old) < 0.001
            for a, b in [(segment.start, segment.end), (segment.end, segment.start)]
        )
    ]
    if not candidates:
        return 0
    findings = DanglingCopperRule().check(pcb, process_rules()).violations
    if not any(
        finding.rule_id == "track_dangling"
        and finding.layer == "B.Cu"
        and net in finding.nets
        and math.dist(finding.location, pad_end) < 0.001
        for finding in findings
    ):
        return 0
    remove = {segment.uuid for segment in candidates}
    doc = parse_file(pcb_path)
    doc.children = [
        node
        for node in doc.children
        if not (
            node.name == "segment"
            and node.find_child("uuid")
            and node.find_child("uuid").get_string(0) in remove
        )
    ]
    pcb_path.write_text(serialize_sexp(doc))
    return len(remove)


def process_rules():
    from kicad_tools.manufacturers import get_profile

    return replace(
        get_profile("jlcpcb-tier1").get_design_rules(2),
        min_via_drill_mm=0.15,
        min_via_diameter_mm=0.30,
        min_annular_ring_mm=0.075,
        via_in_pad_supported=False,
    )


def apply_native_floors(pcb_path):
    """Emit the exact same reviewed DesignRules used by the Python checker.

    The reviewed paid-drill floors are deliberately looser than the stock
    tier1 floors ``kct route`` already wrote, so this pass overwrites instead
    of keeping the stricter earlier values (the #6191 default).
    """
    from kicad_tools.manufacturers import write_drc_constraints

    write_drc_constraints(
        Path(pcb_path),
        process_rules(),
        manufacturer_id="jlcpcb-tier1",
        layers=2,
        copper_oz=1.0,
        write_dru=True,
        preserve_board_rules="0",
    )

    project = Path(pcb_path).with_suffix(".kicad_pro")
    data = json.loads(project.read_text())
    data["board"]["design_settings"]["rules"]["min_via_annular_width"] = 0.075
    project.write_text(json.dumps(data, indent=2) + "\n")


def validate_process(pcb_path, *, check_native=True):
    pcb_path = Path(pcb_path)
    if physical_fingerprint(pcb_path) != PHYSICAL_SHA256:
        raise ValueError("Board04 physical design changed")
    if json.loads((pcb_path.parent / "manufacturing-requirements.json").read_text()) != OPTIONS:
        raise ValueError("Select the reviewed paid 0.15 mm drilling option")
    pcb = PCB.load(pcb_path)
    for via in pcb.vias:
        if via.tenting_front != "yes" or via.tenting_back != "yes":
            raise ValueError("All through vias must have front/back tenting selected")
    pads = [
        pad_absolute_bbox(p, f)
        for f in pcb.footprints
        for p in sorted(f.pads, key=lambda p: (p.number, p.position))
        if is_smd_pad(p)
    ]
    for v in pcb.vias:
        if v.via_type not in (None, "through"):
            raise ValueError("Only mechanical through vias are supported")
        if v.drill < 0.15 - 1e-6 or v.size < 0.30 - 1e-6 or (v.size - v.drill) / 2 < 0.075 - 1e-6:
            raise ValueError("Via violates reviewed drilling dimensions")
        x, y = v.position
        for left, top, right, bottom in pads:
            distance = math.hypot(max(left - x, 0, x - right), max(top - y, 0, y - bottom))
            if distance < v.drill / 2 + 0.10 - 1e-6:
                raise ValueError("Via drill too close to an SMT soldering land")
    if check_native:
        rules = json.loads(pcb_path.with_suffix(".kicad_pro").read_text())["board"][
            "design_settings"
        ]["rules"]
        if any(
            abs(rules[k] - v) > 1e-9
            for k, v in {
                "min_via_hole": 0.15,
                "min_via_diameter": 0.30,
                "min_via_annular_width": 0.075,
            }.items()
        ):
            raise ValueError("Native via floors differ from reviewed drilling option")
    return pcb


def make_checker(pcb_path):
    pcb = validate_process(pcb_path)
    checker = DRCChecker(pcb, "jlcpcb-tier1", layers=2, warn_on_inactive_skew_rules=False)
    checker.design_rules = process_rules()
    return checker
