"""Export a routed series branch as 3D conductors and replay its loop inductance.

Issue #11479. A protection transient can depend on the copper between a clamp
and its port. This module takes a user-selected *series* branch -- an ordered
list of ``RefDes.pad:RefDes.pad`` copper sections separated by component gaps
(for example connector -> series resistor -> capacitor -> connector) -- and

* resolves each section with :func:`kicad_tools.router.current_paths
  .resolve_current_path` (failing closed on anything it cannot prove),
* emits the retained copper as an ordered 3D conductor list (trace bars at the
  stackup copper-centre heights plus plated-barrel bars for every layer
  transition),
* records every component gap as an *open* gap -- never a zero-length wire --
  and inventories the copper that was left out (pours, parallel routes, return
  paths),
* writes a FastHenry2-compatible ``.inp`` deck from the same document, and
* replays the document with a built-in partial-element (PEEC) evaluator, so a
  deterministic board-only partial inductance is available without FastHenry.

The inductance is a **board-only partial inductance** of the retained copper.
It is not component/device ESL and not an assembled-loop measurement; the
document says so in :data:`measurement_boundary`.
"""

from __future__ import annotations

import json
import math
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from kicad_tools.schema.pcb import PCB

__all__ = [
    "SCHEMA_VERSION",
    "BranchInductanceExport",
    "export_branch_inductance",
    "format_fasthenry_deck",
    "format_text_report",
    "parse_section",
    "replay_branch_inductance",
]

SCHEMA_VERSION = 1
DOCUMENT_KIND = "kicad_tools.loop_inductance"
MODEL_SCOPE = "board_only_partial_inductance"

#: Position tolerance (mm) for treating consecutive retained copper as joined.
_JOIN_TOL_MM = 0.02
#: Maxwell's GMD of a square of side ``a`` is ``0.44705 * a``.
_SQUARE_GMD = 0.44705
#: Geometric mean distance factor of a rectangle: ``0.2235 * (w + t)``.
_RECT_GMD = 0.2235
#: ``mu_0 / (4 pi)`` in nH per mm of ``(unit-vector product) * integral(dl dl' / r) [mm]``.
_NEUMANN_NH_PER_MM = 0.1

_DATUM = (
    "z = 0 at the outer (board-exterior) surface of the bottom copper layer; "
    "+z points up toward F.Cu; heights are copper-layer centres of the "
    "structural stackup (exterior solder mask and silkscreen excluded)"
)


# ---------------------------------------------------------------------------
# Public data container
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BranchInductanceExport:
    """A schema-versioned conductor-list document (see :func:`export_branch_inductance`)."""

    document: dict[str, Any]

    def to_json(self, *, indent: int | None = 2) -> str:
        return json.dumps(self.document, indent=indent, sort_keys=True, allow_nan=False)

    @classmethod
    def from_json(cls, text: str) -> BranchInductanceExport:
        return cls(_load_document(json.loads(text)))


# ---------------------------------------------------------------------------
# Section parsing and resolution
# ---------------------------------------------------------------------------


def _parse_pin(text: str) -> tuple[str, str]:
    ref, dot, pad = text.strip().rpartition(".")
    if not dot or not ref or not pad:
        raise ValueError(f"invalid pin {text!r}: expected RefDes.pad (e.g. R1.2)")
    return ref, pad


def parse_section(text: str) -> tuple[tuple[str, str], tuple[str, str]]:
    """Parse ``"SRC:DST"`` (each ``RefDes.pad``) into two ``(ref, pad)`` pairs."""
    src, colon, dst = text.partition(":")
    if not colon or not src or not dst or ":" in dst:
        raise ValueError(f"invalid section {text!r}: expected SRC:DST such as J1.1:R1.1")
    return _parse_pin(src), _parse_pin(dst)


def _find_pad(pcb: PCB, ref: str, pad: str):
    footprints = [fp for fp in pcb.footprints if fp.reference == ref]
    if not footprints:
        raise ValueError(f"component {ref!r} not found on board")
    if len(footprints) > 1:
        raise ValueError(f"component {ref!r} is ambiguous: multiple physical footprints")
    pads = [p for p in footprints[0].pads if p.number == pad]
    if not pads:
        raise ValueError(f"pad {ref}.{pad} not found on component {ref!r}")
    if len(pads) > 1:
        raise ValueError(f"pad {ref}.{pad} has multiple physical occurrences")
    return pads[0]


def _xy(p: tuple[float, float]) -> list[float]:
    return [float(p[0]), float(p[1])]


def _pin_record(pcb: PCB, ref: str, pad: str, attach: tuple[float, float, float], layer: str):
    p = _find_pad(pcb, ref, pad)
    centre = pcb.get_pad_position(ref, pad)
    if centre is None:
        raise ValueError(f"could not compute board position for pad {ref}.{pad}")
    return {
        "pin": f"{ref}.{pad}",
        "ref": ref,
        "pad": pad,
        "pad_type": p.type,
        "drill_mm": float(p.drill),
        "pad_center_xy_mm": _xy(centre),
        "attachment_xyz_mm": [float(attach[0]), float(attach[1]), float(attach[2])],
        "attachment_layer": layer,
    }


def _span_endpoints(span) -> tuple[tuple[float, float], tuple[float, float]]:
    seg = span.segment
    length = math.dist(seg.start, seg.end)
    ux = (seg.end[0] - seg.start[0]) / length
    uy = (seg.end[1] - seg.start[1]) / length
    a = (seg.start[0] + ux * span.lo, seg.start[1] + uy * span.lo)
    b = (seg.start[0] + ux * span.hi, seg.start[1] + uy * span.hi)
    return (a, b) if span.sign > 0 else (b, a)


def _barrel_side_mm(drill_mm: float, plating_mm: float) -> float:
    return ((drill_mm + plating_mm) / 2.0) / _SQUARE_GMD


def _match_layer_change(resolution, used: set[int], layer_a: str, layer_b: str, xy):
    for index, change in enumerate(resolution.layer_changes):
        if index in used or {change.from_layer, change.to_layer} != {layer_a, layer_b}:
            continue
        barrels = [*change.vias, *change.tie_vias]
        if any(math.dist(v[0], xy) <= _JOIN_TOL_MM for v in barrels):
            used.add(index)
            return change
    return None


def _section_conductors(
    pcb: PCB, resolution, heights, section_index: int, plating_mm: float, barrels_out: list
) -> tuple[list[dict[str, Any]], tuple[float, float, float], str, tuple[float, float, float], str]:
    """Ordered conductors of one resolved section plus its two attachment points."""
    if not resolution.traversal:
        raise ValueError(f"section {section_index + 1}: resolved path retains no routed copper")
    used: set[int] = set()
    conductors: list[dict[str, Any]] = []
    cur_xy: tuple[float, float] | None = None
    cur_layer = ""
    first: tuple[float, float, float] | None = None
    first_layer = ""

    def height(layer: str):
        if layer not in heights:
            raise ValueError(f"layer {layer!r} is not a copper layer of the board stackup")
        return heights[layer]

    for span in resolution.traversal:
        a, b = _span_endpoints(span)
        layer = span.segment.layer
        h = height(layer)
        if cur_xy is not None:
            if layer == cur_layer:
                if math.dist(cur_xy, a) > _JOIN_TOL_MM:
                    raise ValueError(
                        f"section {section_index + 1}: retained copper is discontinuous on "
                        f"{layer} near ({cur_xy[0]:.4f}, {cur_xy[1]:.4f}) mm"
                    )
                a = cur_xy
            else:
                if math.dist(cur_xy, a) > _JOIN_TOL_MM:
                    raise ValueError(
                        f"section {section_index + 1}: layer transition {cur_layer}->{layer} is "
                        f"not at a single point ({cur_xy} vs {a})"
                    )
                change = _match_layer_change(resolution, used, cur_layer, layer, cur_xy)
                if change is None:
                    raise ValueError(
                        f"section {section_index + 1}: no plated via or pad proves the "
                        f"{cur_layer}->{layer} transition at ({cur_xy[0]:.4f}, {cur_xy[1]:.4f}) mm"
                    )
                members = [*change.vias, *change.tie_vias]
                anchor = cur_xy
                members.sort(key=lambda v: math.dist(v[0], anchor))
                share = 1.0 / len(members)
                z_from = height(cur_layer).z_center_mm
                z_to = h.z_center_mm
                group = f"S{section_index + 1}.T{len(barrels_out) + 1}"
                for k, (pos, drill, pad_d) in enumerate(members):
                    side = _barrel_side_mm(drill, plating_mm)
                    bxy = cur_xy if k == 0 else (float(pos[0]), float(pos[1]))
                    dz = 1.0 if z_to > z_from else -1.0
                    conductors.append(
                        {
                            "kind": "via_barrel",
                            "section": section_index + 1,
                            "net": resolution.spec.net_name,
                            "from_layer": cur_layer,
                            "to_layer": layer,
                            "start_xyz_mm": [bxy[0], bxy[1], z_from],
                            "end_xyz_mm": [bxy[0], bxy[1], z_to],
                            "width_mm": side,
                            "thickness_mm": side,
                            "direction_unit": [0.0, 0.0, dz],
                            "current_share": share,
                            "parallel_group": group,
                            "primary": k == 0,
                        }
                    )
                    barrels_out.append(
                        {
                            "section": section_index + 1,
                            "parallel_group": group,
                            "position_xy_mm": _xy(bxy),
                            "drill_mm": float(drill),
                            "pad_diameter_mm": float(pad_d),
                            "plating_thickness_mm": plating_mm,
                            "annulus_area_mm2": math.pi * plating_mm * (drill + plating_mm),
                            "equivalent_width_mm": side,
                            "equivalent_thickness_mm": side,
                            "from_layer": cur_layer,
                            "to_layer": layer,
                            "z_from_mm": z_from,
                            "z_to_mm": z_to,
                            "current_share": share,
                            "plated_pad": change.plated_pad,
                        }
                    )
                a = cur_xy
        else:
            first = (a[0], a[1], h.z_center_mm)
            first_layer = layer
        dx, dy = b[0] - a[0], b[1] - a[1]
        length = math.hypot(dx, dy)
        if length <= 0.0:
            continue
        conductors.append(
            {
                "kind": "trace",
                "section": section_index + 1,
                "net": resolution.spec.net_name,
                "layer": layer,
                "start_xyz_mm": [a[0], a[1], h.z_center_mm],
                "end_xyz_mm": [b[0], b[1], h.z_center_mm],
                "width_mm": float(span.segment.width),
                "thickness_mm": h.thickness_mm,
                "direction_unit": [dx / length, dy / length, 0.0],
                "current_share": 1.0,
                "parallel_group": None,
                "primary": True,
            }
        )
        cur_xy, cur_layer = b, layer
    assert cur_xy is not None and first is not None
    last = (cur_xy[0], cur_xy[1], height(cur_layer).z_center_mm)
    return conductors, first, first_layer, last, cur_layer


# ---------------------------------------------------------------------------
# Omitted-copper inventory
# ---------------------------------------------------------------------------


def _segment_row(seg, reason: str, net: str) -> dict[str, Any]:
    return {
        "net": net,
        "layer": seg.layer,
        "start_xy_mm": _xy(seg.start),
        "end_xy_mm": _xy(seg.end),
        "width_mm": float(seg.width),
        "reason": reason,
    }


def _merge_intervals(spans: list[tuple[float, float]]) -> list[tuple[float, float]]:
    merged: list[list[float]] = []
    for lo, hi in sorted(spans):
        if merged and lo <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], hi)
        else:
            merged.append([lo, hi])
    return [(a, b) for a, b in merged]


def _omitted_inventory(pcb: PCB, resolutions) -> tuple[list, list, list]:
    selected = {r.spec.net_name for r in resolutions}
    emitted: set[int] = set()
    covered: dict[int, float] = {}
    intervals: dict[int, list[tuple[float, float]]] = {}
    reasons: dict[int, str] = {}
    for res in resolutions:
        for span in res.traversal:
            emitted.add(id(span.segment))
            intervals.setdefault(id(span.segment), []).append((span.lo, span.hi))
        for name, group in (
            ("sense_tap", res.sense_taps),
            ("off_path_loop", res.off_path_loops),
            ("overlaid_segment", res.overlaid_segments),
            ("buried_segment", res.buried_segments),
            ("parallel_group_arm", res.segments),
        ):
            for seg in group:
                reasons.setdefault(id(seg), name)
    for key, spans in intervals.items():
        covered[key] = sum(hi - lo for lo, hi in _merge_intervals(spans))
    routes: list[dict[str, Any]] = []
    seen: set[int] = set()
    for seg in pcb.segments:
        if seg.net_name not in selected:
            continue
        key = id(seg)
        if key in seen:
            continue
        seen.add(key)
        if key in emitted:
            if covered[key] < math.dist(seg.start, seg.end) - _JOIN_TOL_MM:
                routes.append(_segment_row(seg, "segment_remainder", seg.net_name))
            continue
        routes.append(_segment_row(seg, reasons.get(key, "off_path_branch"), seg.net_name))
    routes.sort(key=lambda r: (r["net"], r["layer"], r["start_xy_mm"], r["end_xy_mm"]))

    pours = []
    for zone in pcb.zones:
        if zone.keepout is not None:
            continue
        pours.append(
            {
                "net": zone.net_name,
                "layers": list(zone.layers) or [zone.layer],
                "location_xy_mm": _xy(zone.polygon[0]) if zone.polygon else None,
                "selected_net": zone.net_name in selected,
            }
        )

    returns: dict[str, dict[str, Any]] = {}

    def row(name: str) -> dict[str, Any]:
        return returns.setdefault(
            name or "(unassigned)",
            {"net": name or "(unassigned)", "segments": 0, "vias": 0, "zones": 0, "layers": set()},
        )

    for seg in pcb.segments:
        if seg.net_name not in selected:
            r = row(seg.net_name)
            r["segments"] += 1
            r["layers"].add(seg.layer)
    for via in pcb.vias:
        if via.net_name not in selected:
            r = row(via.net_name)
            r["vias"] += 1
            r["layers"].update(via.layers)
    for zone in pcb.zones:
        if zone.keepout is None and zone.net_name not in selected:
            r = row(zone.net_name)
            r["zones"] += 1
            r["layers"].update(zone.layers or [zone.layer])
    return_rows = []
    for name in sorted(returns):
        r = returns[name]
        return_rows.append({**r, "layers": sorted(r["layers"])})
    return pours, routes, return_rows


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------


def _measurement_boundary() -> dict[str, Any]:
    return {
        "model_scope": MODEL_SCOPE,
        "included": [
            "partial self and mutual inductance of the retained routed copper "
            "(trace bars at stackup copper-centre heights)",
            "plated via / plated-pad barrels as equivalent solid square bars",
        ],
        "excluded": [
            "component bodies, leads and package geometry (each component gap is open)",
            "copper pours and planes (see omitted_pours)",
            "parallel routes and sense taps (see omitted_parallel_routes)",
            "return currents in other nets (see omitted_return_paths)",
            "skin and proximity effect (single filament per bar)",
        ],
        "not_a_measurement_of": ["device_or_component_esl", "assembled_loop_inductance"],
        "note": (
            "Board-only partial inductance of the selected copper. It is not a device ESL "
            "and not an assembled-loop measurement: supply the missing package geometry "
            "across each component gap and re-run to estimate the assembled loop."
        ),
    }


def _via_model_doc(barrels: list[dict[str, Any]], plating_mm: float) -> dict[str, Any]:
    return {
        "plating_thickness_mm": plating_mm,
        "equivalent_cross_section": (
            "solid square bar; side = ((drill + plating) / 2) / 0.44705, i.e. the square "
            "whose geometric mean distance equals the mean radius of the plated wall"
        ),
        "approximations": [
            "hollow cylindrical barrel approximated as a solid square bar with equal GMD "
            "(preserves self-inductance; overstates copper area so DC resistance is understated)",
            "bar spans the active-layer centre heights only; no stubs beyond the connected layers",
            "annular-ring and pad crowding at the barrel ends are omitted",
            "parallel barrels are assumed to share current equally (1/N each) and are joined "
            "to the entry nodes with ideal contacts",
            "the equivalent bar models inductance; do not use it for DC resistance",
        ],
        "barrels": barrels,
    }


def _assign_nodes(conductors: list[dict[str, Any]]):
    nodes: list[dict[str, Any]] = []
    index: dict[tuple, str] = {}

    def node(section: int, xyz) -> str:
        key = (section, *(round(float(c), 6) for c in xyz))
        if key not in index:
            index[key] = f"N{len(index) + 1}"
            nodes.append({"id": index[key], "section": section, "xyz_mm": [float(c) for c in xyz]})
        return index[key]

    for i, c in enumerate(conductors):
        c["id"] = f"E{i + 1}"
        c["start_node"] = node(c["section"], c["start_xyz_mm"])
        c["end_node"] = node(c["section"], c["end_xyz_mm"])
    return nodes, node


def export_branch_inductance(
    pcb: PCB,
    sections: Sequence[str | tuple[tuple[str, str], tuple[str, str]]],
    *,
    pcb_name: str | None = None,
    plating_thickness_mm: float | None = None,
) -> BranchInductanceExport:
    """Resolve ``sections`` and export the retained copper as a conductor document.

    Args:
        pcb: A loaded board.
        sections: Ordered ``"SRC:DST"`` strings (``RefDes.pad:RefDes.pad``); each
            section is one same-net copper run. Consecutive sections meet at a
            component (or external) gap that is left open.
        pcb_name: Label recorded in the document (default: the PCB file name).
        plating_thickness_mm: Via-barrel plating thickness (default 0.020 mm).

    Raises:
        ValueError: A section is malformed, crosses nets, or cannot be resolved
            to a single proved path (the message names the reason).
    """
    from kicad_tools.physics.ampacity import VIA_PLATING_THICKNESS_MM
    from kicad_tools.physics.stackup import Stackup
    from kicad_tools.router.current_paths import (
        STATUS_RESOLVED,
        CurrentPathSpec,
        PathEndpoint,
        describe_witness,
        resolve_current_path,
    )

    if not sections:
        raise ValueError("at least one section is required")
    plating = VIA_PLATING_THICKNESS_MM if plating_thickness_mm is None else plating_thickness_mm
    if not plating > 0:
        raise ValueError("plating thickness must be positive")
    parsed = [parse_section(s) if isinstance(s, str) else s for s in sections]

    stackup = Stackup.from_pcb(pcb)
    heights = stackup.copper_layer_heights()
    if not heights:
        raise ValueError("board stackup has no copper layers")

    resolutions = []
    for i, ((sref, spad), (dref, dpad)) in enumerate(parsed):
        src_pad = _find_pad(pcb, sref, spad)
        dst_pad = _find_pad(pcb, dref, dpad)
        if not src_pad.net_name or src_pad.net_name != dst_pad.net_name:
            raise ValueError(
                f"section {i + 1} ({sref}.{spad}:{dref}.{dpad}): endpoints are on different "
                f"nets ({src_pad.net_name!r} vs {dst_pad.net_name!r})"
            )
        spec = CurrentPathSpec(
            name=f"section-{i + 1}",
            net_name=src_pad.net_name,
            source=PathEndpoint(sref, spad),
            sink=PathEndpoint(dref, dpad),
            continuous_a=1.0,
        )
        res = resolve_current_path(pcb, spec)
        if res.status != STATUS_RESOLVED:
            detail = res.reason
            if res.witness:
                detail = f"{detail} ({describe_witness(res.witness)})"
            raise ValueError(
                f"section {i + 1} ({sref}.{spad}:{dref}.{dpad}) is {res.status}: {detail}"
            )
        resolutions.append(res)

    conductors: list[dict[str, Any]] = []
    barrels: list[dict[str, Any]] = []
    section_rows: list[dict[str, Any]] = []
    attach: list[tuple[tuple, str, tuple, str]] = []
    for i, res in enumerate(resolutions):
        part, first, first_layer, last, last_layer = _section_conductors(
            pcb, res, heights, i, plating, barrels
        )
        conductors.extend(part)
        attach.append((first, first_layer, last, last_layer))
        (sref, spad), (dref, dpad) = parsed[i]
        section_rows.append(
            {
                "index": i + 1,
                "name": f"{sref}.{spad}:{dref}.{dpad}",
                "net": res.spec.net_name,
                "direction": "source -> sink",
                "source": _pin_record(pcb, sref, spad, first, first_layer),
                "sink": _pin_record(pcb, dref, dpad, last, last_layer),
            }
        )

    nodes, node = _assign_nodes(conductors)
    for sec, row in zip(section_rows, attach, strict=True):
        sec["port_nodes"] = [
            node(sec["index"], row[0]),
            node(sec["index"], row[2]),
        ]
        sec["conductors"] = [c["id"] for c in conductors if c["section"] == sec["index"]]

    # Parallel barrels are tied to their primary barrel's end nodes.
    equivalences: list[list[str]] = []
    primary: dict[str, dict[str, Any]] = {
        c["parallel_group"]: c for c in conductors if c["kind"] == "via_barrel" and c["primary"]
    }
    for c in conductors:
        if c["kind"] == "via_barrel" and not c["primary"]:
            p = primary[c["parallel_group"]]
            equivalences.append([p["start_node"], c["start_node"]])
            equivalences.append([p["end_node"], c["end_node"]])

    gaps = []
    node_xyz = {n["id"]: n["xyz_mm"] for n in nodes}
    for i in range(len(section_rows) - 1):
        sink = section_rows[i]["sink"]
        nxt = section_rows[i + 1]["source"]
        a_node = section_rows[i]["port_nodes"][1]
        b_node = section_rows[i + 1]["port_nodes"][0]
        a_xyz, b_xyz = node_xyz[a_node], node_xyz[b_node]
        same = sink["ref"] == nxt["ref"]
        gaps.append(
            {
                "name": sink["ref"] if same else f"{sink['pin']}->{nxt['pin']}",
                "kind": "component" if same else "external",
                "open": True,
                "from_pin": sink["pin"],
                "to_pin": nxt["pin"],
                "from_node": a_node,
                "to_node": b_node,
                "from_xyz_mm": list(a_xyz),
                "to_xyz_mm": list(b_xyz),
                "distance_mm": math.dist(a_xyz, b_xyz),
                "between_sections": [i + 1, i + 2],
            }
        )

    pours, routes, returns = _omitted_inventory(pcb, resolutions)
    first_src = section_rows[0]["source"]
    last_snk = section_rows[-1]["sink"]
    path = pcb.path
    document: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "kind": DOCUMENT_KIND,
        "pcb": pcb_name if pcb_name is not None else (path.name if path else ""),
        "units": {"length": "mm", "inductance": "nH"},
        "stackup": {
            "source": stackup.stackup_source,
            "datum": _DATUM,
            "copper_layers": {
                name: {
                    "z_min_mm": h.z_min_mm,
                    "z_center_mm": h.z_center_mm,
                    "z_max_mm": h.z_max_mm,
                    "thickness_mm": h.thickness_mm,
                }
                for name, h in heights.items()
            },
        },
        "measurement_boundary": _measurement_boundary(),
        "via_barrel_model": _via_model_doc(barrels, plating),
        "loop_port": {
            "positive": {"pin": first_src["pin"], "node": section_rows[0]["port_nodes"][0]},
            "negative": {"pin": last_snk["pin"], "node": section_rows[-1]["port_nodes"][1]},
            "note": "external loop port: first section source <-> last section sink",
        },
        "sections": section_rows,
        "component_gaps": gaps,
        "nodes": nodes,
        "equivalences": equivalences,
        "conductors": conductors,
        "omitted_pours": pours,
        "omitted_parallel_routes": routes,
        "omitted_return_paths": returns,
    }
    document["result"] = replay_branch_inductance(document)
    return BranchInductanceExport(document)


# ---------------------------------------------------------------------------
# Partial-inductance replay (pure Python PEEC)
# ---------------------------------------------------------------------------


def _gauss_legendre(n: int) -> tuple[tuple[float, float], ...]:
    """``n``-point Gauss-Legendre nodes/weights on ``[-1, 1]`` (Newton iteration)."""
    out = []
    for i in range(n):
        x = math.cos(math.pi * (i + 0.75) / (n + 0.5))
        for _ in range(100):
            p0, p1 = 1.0, x
            for k in range(2, n + 1):
                p0, p1 = p1, ((2 * k - 1) * x * p1 - (k - 1) * p0) / k
            dp = n * (x * p1 - p0) / (x * x - 1.0)
            dx = p1 / dp
            x -= dx
            if abs(dx) < 1e-15:
                break
        p0, p1 = 1.0, x
        for k in range(2, n + 1):
            p0, p1 = p1, ((2 * k - 1) * x * p1 - (k - 1) * p0) / k
        dp = n * (x * p1 - p0) / (x * x - 1.0)
        out.append((x, 2.0 / ((1.0 - x * x) * dp * dp)))
    return tuple(sorted(out))


_GL = _gauss_legendre(8)
_PANELS = 4


@dataclass(frozen=True)
class _Filament:
    p: tuple[float, float, float]
    u: tuple[float, float, float]
    length: float
    gmd: float
    weight: float
    section: int


def _self_nh(f: _Filament) -> float:
    r, ln = f.gmd, f.length
    return 2.0 * _NEUMANN_NH_PER_MM * (ln * math.asinh(ln / r) - math.hypot(ln, r) + r)


def _mutual_nh(fi: _Filament, fj: _Filament) -> float:
    dot = sum(a * b for a, b in zip(fi.u, fj.u, strict=True))
    if abs(dot) < 1e-12:
        return 0.0
    floor = max(fi.gmd, fj.gmd)
    total = 0.0
    panel = fi.length / _PANELS
    for k in range(_PANELS):
        lo = k * panel
        for x, w in _GL:
            s = lo + 0.5 * panel * (x + 1.0)
            r = (
                fi.p[0] + fi.u[0] * s - fj.p[0],
                fi.p[1] + fi.u[1] * s - fj.p[1],
                fi.p[2] + fi.u[2] * s - fj.p[2],
            )
            b = r[0] * fj.u[0] + r[1] * fj.u[1] + r[2] * fj.u[2]
            c = r[0] * r[0] + r[1] * r[1] + r[2] * r[2]
            d = math.sqrt(max(c - b * b, floor * floor))
            inner = math.asinh((fj.length - b) / d) - math.asinh(-b / d)
            total += 0.5 * panel * w * inner
    return _NEUMANN_NH_PER_MM * dot * total


def _filaments(doc: dict[str, Any]) -> list[_Filament]:
    out = []
    for c in doc["conductors"]:
        a, b = c["start_xyz_mm"], c["end_xyz_mm"]
        length = math.dist(a, b)
        w, t = float(c["width_mm"]), float(c["thickness_mm"])
        if not (length > 0 and w > 0 and t > 0):
            raise ValueError(f"conductor {c.get('id')!r} has non-positive geometry")
        u = ((b[0] - a[0]) / length, (b[1] - a[1]) / length, (b[2] - a[2]) / length)
        out.append(
            _Filament(
                (float(a[0]), float(a[1]), float(a[2])),
                u,
                length,
                _RECT_GMD * (w + t),
                float(c.get("current_share", 1.0)),
                int(c["section"]),
            )
        )
    return out


def _load_document(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ValueError("conductor document must be a JSON object")
    if data.get("schema_version") != SCHEMA_VERSION:
        raise ValueError(
            f"unsupported schema_version {data.get('schema_version')!r}; expected {SCHEMA_VERSION}"
        )
    if data.get("kind") != DOCUMENT_KIND:
        raise ValueError(f"not a loop-inductance export (kind={data.get('kind')!r})")
    conductors = data.get("conductors")
    if not isinstance(conductors, list) or not conductors:
        raise ValueError("conductor document has no conductors")
    required = ("start_xyz_mm", "end_xyz_mm", "width_mm", "thickness_mm", "section")
    for c in conductors:
        if not isinstance(c, dict) or any(k not in c for k in required):
            raise ValueError("malformed conductor entry (missing geometry)")
        vals = [*c["start_xyz_mm"], *c["end_xyz_mm"], c["width_mm"], c["thickness_mm"]]
        if len(c["start_xyz_mm"]) != 3 or len(c["end_xyz_mm"]) != 3:
            raise ValueError("malformed conductor entry (coordinates must be 3-vectors)")
        if not all(isinstance(v, (int, float)) and math.isfinite(v) for v in vals):
            raise ValueError("malformed conductor entry (non-finite geometry)")
    return data


def replay_branch_inductance(
    source: BranchInductanceExport | dict[str, Any] | str | Path,
) -> dict[str, Any]:
    """Evaluate the board-only partial loop inductance of an exported document.

    Reads only the document (never the ``.kicad_pcb``). Each conductor is one
    rectangular partial element carrying its ``current_share`` of the branch
    current; series elements share ``1.0`` and ``N`` parallel barrels ``1/N``.
    The series loop value is ``sum_ij w_i w_j L_ij`` over all elements.

    Returns a dict with ``total_inductance_nh``, ``self_inductance_nh`` (sum of
    weighted element self terms), ``mutual_inductance_nh`` (sum of weighted
    cross terms, both orderings) and ``section_matrix_nh`` (per-section partial
    inductance matrix), plus the ``measurement_boundary``.
    """
    if isinstance(source, BranchInductanceExport):
        doc = source.document
    elif isinstance(source, Path):
        doc = json.loads(source.read_text())
    elif isinstance(source, str):
        doc = json.loads(source)
    else:
        doc = source
    doc = _load_document(doc)
    fils = _filaments(doc)
    n_sections = max(f.section for f in fils)
    matrix = [[0.0] * n_sections for _ in range(n_sections)]
    self_total = 0.0
    mutual_total = 0.0
    for i, fi in enumerate(fils):
        ls = fi.weight * fi.weight * _self_nh(fi)
        self_total += ls
        matrix[fi.section - 1][fi.section - 1] += ls
        for j in range(i + 1, len(fils)):
            fj = fils[j]
            m = fi.weight * fj.weight * _mutual_nh(fi, fj)
            mutual_total += 2.0 * m
            matrix[fi.section - 1][fj.section - 1] += m
            matrix[fj.section - 1][fi.section - 1] += m
    return {
        "model_scope": MODEL_SCOPE,
        "units": "nH",
        "filament_count": len(fils),
        "section_matrix_nh": matrix,
        "self_inductance_nh": self_total,
        "mutual_inductance_nh": mutual_total,
        "total_inductance_nh": self_total + mutual_total,
        "measurement_boundary": doc.get("measurement_boundary", _measurement_boundary()),
        "method": (
            "rectangular-bar partial self inductance (Rosa/Grover GMD form) and Neumann "
            "mutual inductance (analytic inner asinh integral, 8-point Gauss-Legendre x "
            f"{_PANELS} panels outer); single filament per bar"
        ),
    }


# ---------------------------------------------------------------------------
# FastHenry deck
# ---------------------------------------------------------------------------


def _fnum(x: float) -> str:
    return "0" if x == 0 else f"{x:.9g}"


def format_fasthenry_deck(source: BranchInductanceExport | dict[str, Any]) -> str:
    """Render a FastHenry2 ``.inp`` deck from an exported document.

    One ``.external`` port is declared per copper section so FastHenry returns
    the full section-to-section inductance matrix without bridging any component
    gap; the series board-only loop value is the sum of all matrix entries.
    """
    doc = _load_document(source.document if isinstance(source, BranchInductanceExport) else source)
    bound = doc.get("measurement_boundary", {})
    lines = [
        "* FastHenry2 deck generated by kicad-tools (Issue #11479)",
        f"* PCB: {doc.get('pcb', '')}",
        f"* Model scope: {bound.get('model_scope', MODEL_SCOPE)}",
        "* This is a BOARD-ONLY partial inductance model. It is NOT device/component ESL",
        "* and NOT an assembled-loop measurement.",
    ]
    for item in bound.get("excluded", []):
        lines.append(f"*   excluded: {item}")
    stack = doc.get("stackup", {})
    lines.append(f"* Stackup source: {stack.get('source', '?')}; datum: {stack.get('datum', '')}")
    for name, h in stack.get("copper_layers", {}).items():
        lines.append(
            f"*   {name}: z_center={_fnum(h['z_center_mm'])} mm, thickness={_fnum(h['thickness_mm'])} mm"
        )
    via = doc.get("via_barrel_model", {})
    lines.append(f"* Via barrels: {via.get('equivalent_cross_section', '')}")
    for text in via.get("approximations", []):
        lines.append(f"*   approximation: {text}")
    for gap in doc.get("component_gaps", []):
        lines.append(
            f"* OPEN component gap {gap['name']}: {gap['from_node']} ({gap['from_pin']}) <-> "
            f"{gap['to_node']} ({gap['to_pin']}), distance {_fnum(gap['distance_mm'])} mm "
            "(no conductor emitted; supply package geometry here)"
        )
    for kind, key in (
        ("pours", "omitted_pours"),
        ("parallel routes", "omitted_parallel_routes"),
        ("return-path nets", "omitted_return_paths"),
    ):
        lines.append(f"* Omitted {kind}: {len(doc.get(key, []))}")
    port = doc.get("loop_port")
    if port:
        lines.append(
            f"* Loop port: {port['positive']['node']} ({port['positive']['pin']}) <-> "
            f"{port['negative']['node']} ({port['negative']['pin']})"
        )
        lines.append(
            "* After adding package geometry across each gap, replace the per-section "
            "externals by '.external <positive> <negative>'."
        )
    lines += [
        "",
        ".units mm",
        ".default sigma=5.8e4 nhinc=1 nwinc=1",
        "",
    ]
    for n in doc.get("nodes", []):
        x, y, z = n["xyz_mm"]
        lines.append(f"{n['id']} x={_fnum(x)} y={_fnum(y)} z={_fnum(z)}")
    lines.append("")
    for c in doc["conductors"]:
        ux, uy, uz = c["direction_unit"]
        if abs(uz) > 0.5:
            wx, wy, wz = 1.0, 0.0, 0.0
        else:
            wx, wy, wz = -uy, ux, 0.0
        lines.append(
            f"{c['id']} {c['start_node']} {c['end_node']} w={_fnum(c['width_mm'])} "
            f"h={_fnum(c['thickness_mm'])} wx={_fnum(wx)} wy={_fnum(wy)} wz={_fnum(wz)}"
        )
    equivs = doc.get("equivalences", [])
    if equivs:
        lines.append("")
        lines.append("* ideal contacts between parallel barrels and their entry nodes")
        for a, b in equivs:
            lines.append(f".equiv {a} {b}")
    lines.append("")
    for sec in doc.get("sections", []):
        a, b = sec["port_nodes"]
        lines.append(f".external {a} {b} section_{sec['index']}")
    lines += ["", ".freq fmin=1e6 fmax=1e6 ndec=1", "", ".end", ""]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Text report
# ---------------------------------------------------------------------------


def format_text_report(source: BranchInductanceExport | dict[str, Any]) -> str:
    doc = _load_document(source.document if isinstance(source, BranchInductanceExport) else source)
    res = replay_branch_inductance(doc)
    out = [
        f"Loop-inductance branch export ({doc.get('pcb', '')})",
        f"Model scope: {MODEL_SCOPE} -- not device ESL, not an assembled-loop measurement",
        f"Stackup: {doc.get('stackup', {}).get('source', '?')}",
    ]
    for sec in doc.get("sections", []):
        out.append(
            f"  Section {sec['index']}  {sec['name']}  net {sec['net']}  "
            f"{sec['source']['attachment_layer']} -> {sec['sink']['attachment_layer']}  "
            f"({sec['direction']})"
        )
    for gap in doc.get("component_gaps", []):
        out.append(
            f"  Open gap {gap['name']} ({gap['kind']}): {gap['from_pin']} <-> {gap['to_pin']}, "
            f"{gap['distance_mm']:.3f} mm"
        )
    out.append(
        f"Conductors: {res['filament_count']} "
        f"({sum(1 for c in doc['conductors'] if c.get('kind') == 'via_barrel')} via barrels)"
    )
    out.append(
        f"Omitted copper: {len(doc.get('omitted_pours', []))} pours, "
        f"{len(doc.get('omitted_parallel_routes', []))} parallel/off-path routes, "
        f"{len(doc.get('omitted_return_paths', []))} return-path nets"
    )
    out.append(f"Self partial inductance:   {res['self_inductance_nh']:.4f} nH")
    out.append(f"Mutual partial inductance: {res['mutual_inductance_nh']:.4f} nH")
    out.append(f"Board-only loop partial inductance: {res['total_inductance_nh']:.4f} nH")
    return "\n".join(out) + "\n"
