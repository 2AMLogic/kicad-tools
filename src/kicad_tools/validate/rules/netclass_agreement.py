"""Net-class agreement: sidecar vs project vs routed copper (Issue #10139).

``kct route`` writes the classes it routed with to two places that can drift
apart once a human touches either: the ``<stem>.net_class_map.json`` sidecar
(the router's view) and the sibling ``.kicad_pro`` ``net_settings`` (KiCad's
view, #10133).  A third fact -- the width of the copper actually on the board
-- can also disagree with the class a net resolves to.  Nothing reported any
of it.  This module audits all three with two rule ids, both ``warning``:

* ``netclass_sidecar_mismatch`` -- a routed net's class in the sidecar differs
  from the class the project's ``net_settings`` resolves for that net, or the
  sidecar's ``trace_width`` differs from that class's project ``track_width``.
* ``netclass_track_width_mismatch`` -- copper segments (arcs included) of a net
  are narrower than the net's resolved project class ``track_width``.

Why a new rule and not an extension of ``width_consistency``: that rule is a
geometric width-step audit over the board alone; this one needs the PCB *path*
(for the project), the sidecar map and the project's class resolution.

Resolution is :func:`kicad_tools.core.project_clearance.authored_netclass_widths`
-- native priority/inheritance semantics, exact assignments and patterns, and
non-``Default`` classes only.  ``Default``'s width is the board-wide base owned
by the fab tier / ``--trace-width``, so it is excluded from width comparisons.
An explicit named sidecar class that resolves only to ``Default`` in KiCad is
a class assignment mismatch (#10894).

Severity is ``warning`` (and the ids are advisory in
``DRCChecker.RULE_CATEGORY``): a hand-edited class is legitimate until the
user reroutes, so this is a consistency audit, waivable through
``.kct_waivers.json`` like ``width_consistency``.  It never blocks fab.

Pad-escape neck-downs: the router may legally narrow a pad-escape leg to the
class's ``neck_trace_width`` (Issue #4293).  When the sidecar declares one for
a net, it applies to short copper leaving a same-net pad on the track's layer.
The rest of the net is audited against the project width.

Carve-outs, all silent passes (never a crash): no ``pcb_path``, no sidecar map,
no ``.kicad_pro`` (or unreadable / non-object JSON), no non-``Default`` class
with a ``track_width``, a project the resolver cannot model, a net the sidecar
does not cover (sidecar comparison only), and non-numeric fields.  Findings are
sorted by (rule id, net) so repeated runs are byte-identical for CI.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..violations import DRCResults, DRCViolation
from .base import DRC_TOLERANCE

if TYPE_CHECKING:
    from kicad_tools.schema.pcb import PCB, Segment

RULE_SIDECAR_MISMATCH = "netclass_sidecar_mismatch"
RULE_TRACK_WIDTH_MISMATCH = "netclass_track_width_mismatch"

#: Every rule id this module can emit, in declaration order.
NETCLASS_AGREEMENT_RULE_IDS: tuple[str, ...] = (
    RULE_SIDECAR_MISMATCH,
    RULE_TRACK_WIDTH_MISMATCH,
)


def _number(value: Any) -> float | None:
    """``value`` as a float, or ``None`` for anything that is not a real number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


Pt = tuple[float, float]


def pad_escape_reach(pad_size: tuple[float, ...], class_width: float, clearance: float) -> float:
    """Landing radius of a class pad-escape neck, measured from the pad attachment.

    The radius :func:`_pad_necks` exempts a necked leg to. A writer that
    emits a leg narrower than its class must land it inside this radius, or
    the audit reports it (Issue #9424: the pour-completion weld).
    """
    from kicad_tools.router.lattice.geometry import DEFAULT_FINE_PITCH_MM, pad_stub_radius

    return pad_stub_radius(DEFAULT_FINE_PITCH_MM, *pad_size) + class_width / 2 + clearance


def _dogleg_lands(start: Pt, finish: Pt, path_length: float, reach: float) -> bool:
    """Whether a two-leg neck from ``start`` to ``finish`` is one 45-degree pad dogleg.

    Its landing is within ``reach`` of the attachment and its path length is
    exactly that of a monotone 45-degree dogleg: ``max(dx, dy) + (sqrt(2) -
    1) * min(dx, dy)``.  ``reach`` already carries ``DRC_TOLERANCE``.
    """
    dx, dy = abs(finish[0] - start[0]), abs(finish[1] - start[1])
    dogleg = max(dx, dy) + (math.sqrt(2) - 1) * min(dx, dy)
    return math.hypot(dx, dy) <= reach and abs(path_length - dogleg) <= DRC_TOLERANCE


def pad_escape_lands(points: Sequence[Pt], reach: float) -> bool:
    """Whether the equal-width stub ``points`` is one pad-escape neck.

    ``points`` is a written stub polyline whose first point lies on its own
    pad; ``reach`` is :func:`pad_escape_reach` for that pad.  True exactly
    when :func:`_pad_necks` would exempt every leg against the class width:
    a straight leg landing inside ``reach``, or one 45-degree dogleg
    (:func:`_dogleg_lands`).  Anything longer, or that bends more than once,
    is copper below class and is reported.
    """
    if len(points) not in (2, 3):
        return False
    limit = reach + DRC_TOLERANCE
    first = math.dist(points[0], points[1])
    if first > limit:
        return False
    if len(points) == 2:
        return True
    return _dogleg_lands(points[0], points[2], first + math.dist(points[1], points[2]), limit)


def _pad_necks(pcb: PCB, tracks: list[Segment], class_width: float, clearance: float) -> set[int]:
    """Identify a pad entry and its optional second leg in saved copper."""
    from shapely import Point, STRtree  # type: ignore[import-untyped]

    from kicad_tools.core.layers import via_spans_layer
    from kicad_tools.schema.pcb import Arc, iter_copper_pads

    from .clearance import _pad_on_layer, _pad_polygon

    incident: dict[tuple[str, tuple[float, float]], list[int]] = defaultdict(list)
    lengths: dict[int, float] = {}
    for i, track in enumerate(tracks):
        for point in (track.start, track.end):
            incident[track.layer, point].append(i)
        if track.width + DRC_TOLERANCE >= class_width:
            continue
        try:
            length = track.length if isinstance(track, Arc) else math.dist(track.start, track.end)
        except ValueError:  # An invalid arc cannot establish a pad escape.
            continue
        if length > 0:
            lengths[i] = length
    if not lengths:
        return set()

    nodes = list({(tracks[i].layer, p) for i in lengths for p in (tracks[i].start, tracks[i].end)})
    index = STRtree([Point(point) for _, point in nodes])
    starts: dict[tuple[str, tuple[float, float]], float] = {}
    for footprint, pad in iter_copper_pads(pcb):
        if pad.net_number != tracks[0].net_number:
            continue
        copper = _pad_polygon(pad, footprint)
        if copper is None:
            continue
        # kct route refines at or below its fine pitch, and subtracts the
        # base agent radius from the class's width/clearance expansion.
        # The saved board lacks that lattice. Use its conservative reach.
        reach = pad_escape_reach(tuple(pad.size), class_width, clearance)
        for k in index.query(copper, predicate="covers"):
            node = nodes[k]
            if _pad_on_layer(pad, node[0]):
                starts[node] = max(starts.get(node, 0.0), reach + DRC_TOLERANCE)

    # A lattice escape is a pad-to-node dogleg with at most one bend. Stop at
    # a branch, via or width change. The landing radius is measured from
    # the actual pad attachment, which can lie off-centre on a crowded pad.
    layers = {layer for layer, _ in nodes}
    via_nodes = {
        (layer, via.position)
        for via in pcb.vias
        if via.net_number == tracks[0].net_number
        for layer in layers
        if via_spans_layer(via.layers, layer)
    }
    necks = set()
    for (layer, start), reach in starts.items():
        for i in incident[layer, start]:
            if i not in lengths or lengths[i] > reach:
                continue
            necks.add(i)
            track = tracks[i]
            tip = track.end if track.start == start else track.start
            adjacent = incident[layer, tip]
            if len(adjacent) != 2 or (layer, tip) in via_nodes:
                continue
            other = adjacent[0] if adjacent[1] == i else adjacent[1]
            next_track = tracks[other]
            if other not in lengths or abs(next_track.width - track.width) > DRC_TOLERANCE:
                continue
            finish = next_track.end if next_track.start == tip else next_track.start
            # A 45-degree pad dogleg moves monotonically towards the landing.
            if _dogleg_lands(start, finish, lengths[i] + lengths[other], reach):
                necks.add(other)
    return necks


def check_netclass_agreement(
    pcb_path: Path | None,
    pcb: PCB,
    net_class_map: Mapping[str, Any] | None,
) -> DRCResults:
    """Audit sidecar / project / copper agreement on net classes.

    Args:
        pcb_path: Path of the ``.kicad_pcb`` under check (the sibling
            ``.kicad_pro`` is derived from it).  ``None`` is a silent no-op.
        pcb: The parsed board.
        net_class_map: The loaded sidecar, ``{board_net_name: NetClassRouting}``
            (the map ``kct check`` already discovered and resolved onto board
            net names).  ``None`` or empty is a silent no-op, like the other
            sidecar-gated rules.

    Returns:
        DRCResults with ``warning`` findings only.
    """
    results = DRCResults()
    for rule_id in NETCLASS_AGREEMENT_RULE_IDS:
        results.rules_checked_by_rule[rule_id] = 1
    results.rules_checked = len(NETCLASS_AGREEMENT_RULE_IDS)

    if pcb_path is None or not net_class_map:
        return results

    from kicad_tools.core.project_clearance import (
        authored_netclass_clearances,
        authored_netclass_widths,
        resolved_netclass_names,
    )

    from .netclass_clearance_copper import load_project

    project = load_project(pcb_path)
    if project is None:
        return results

    net_names = {num: net.name for num, net in pcb.nets.items() if net.name}
    try:
        authored = authored_netclass_widths(project, net_names.values())
        resolved_names = resolved_netclass_names(project, net_names.values())
        clearances = authored_netclass_clearances(project, net_names.values())
    except Exception:  # noqa: BLE001 - a project the resolver can't model is a silent pass
        return results
    if not authored and not resolved_names:
        return results

    findings: list[tuple[tuple[str, str], DRCViolation]] = []

    # --- sidecar vs project -------------------------------------------------
    for net, resolved_class in resolved_names.items():
        entry = net_class_map.get(net)
        if entry is None:
            continue
        resolved = authored.get(net)
        side_class = getattr(entry, "name", None)
        side_width = _number(getattr(entry, "trace_width", None))
        problems: list[str] = []
        if isinstance(side_class, str) and side_class and side_class != resolved_class:
            problems.append(
                f"sidecar class {side_class!r} but project resolves {resolved_class!r}"
            )
        # Width comparison only for a non-Default class that supplies a width.
        if (
            resolved is not None
            and side_width is not None
            and abs(side_width - resolved.width) > DRC_TOLERANCE
        ):
            problems.append(
                f"sidecar trace_width {side_width:.3f}mm but project class "
                f"{resolved.source_class!r} track_width {resolved.width:.3f}mm"
            )
        if not problems:
            continue
        width_problem = resolved is not None and side_width is not None
        findings.append(
            (
                (RULE_SIDECAR_MISMATCH, net),
                DRCViolation(
                    rule_id=RULE_SIDECAR_MISMATCH,
                    severity="warning",
                    message=f"Net {net!r}: " + "; ".join(problems),
                    actual_value=side_width if width_problem else None,
                    required_value=resolved.width if width_problem and resolved else None,
                    items=(f"net:{net}", f"netclass:{resolved_class}"),
                    nets=(net,),
                ),
            )
        )

    # --- copper vs project class width -------------------------------------
    by_net: dict[str, list[Segment]] = {}
    for seg in (*pcb.segments, *pcb.arcs):
        name = net_names.get(seg.net_number)
        if name is not None and name in authored:
            by_net.setdefault(name, []).append(seg)

    for net, segs in by_net.items():
        resolved = authored[net]
        entry = net_class_map.get(net)
        neck = _number(getattr(entry, "neck_trace_width", None)) if entry is not None else None
        necks = set()
        if neck is not None and 0 < neck < resolved.width:
            electrical = clearances.get(net)
            clearance = max(
                _number(getattr(entry, "clearance", None)) or 0.0,
                electrical.clearance if electrical else 0.0,
            )
            necks = _pad_necks(pcb, segs, resolved.width, clearance)
        narrow = []
        for i, segment in enumerate(segs):
            floor = neck if i in necks and neck is not None else resolved.width
            if segment.width + DRC_TOLERANCE < floor:
                narrow.append((segment, floor))
        if not narrow:
            continue
        worst, required = min(narrow, key=lambda hit: (hit[0].width, hit[0].layer, hit[0].start))
        neck_note = (
            f" (sidecar neck-down floor {required:.3f}mm)" if required != resolved.width else ""
        )
        findings.append(
            (
                (RULE_TRACK_WIDTH_MISMATCH, net),
                DRCViolation(
                    rule_id=RULE_TRACK_WIDTH_MISMATCH,
                    severity="warning",
                    message=(
                        f"Net {net!r}: {len(narrow)} copper segment(s) narrower than class "
                        f"{resolved.source_class!r} track_width {resolved.width:.3f}mm"
                        f"{neck_note}; narrowest {worst.width:.3f}mm"
                    ),
                    location=worst.start,
                    layer=worst.layer,
                    actual_value=worst.width,
                    required_value=required,
                    items=(f"net:{net}", f"netclass:{resolved.source_class}"),
                    nets=(net,),
                ),
            )
        )

    for _key, violation in sorted(findings, key=lambda entry: entry[0]):
        results.add(violation)
    return results
