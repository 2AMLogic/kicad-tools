"""Finished track-width screening on private copies of the submitted copper."""

from __future__ import annotations

import hashlib
import json
import math
import re
import tempfile
from collections import Counter
from datetime import date
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from kicad_tools.creepage.engine import (
    board_net_key,
    compute_creepage_census,
    pair_bounds_from_dict,
    pair_bounds_unmapped_nets,
    voltage_map_from_dict,
)
from kicad_tools.creepage.standards import CreepageStandard, get_standard
from kicad_tools.geometry.copper import segment_centerline_distance
from kicad_tools.manufacturers import get_profile
from kicad_tools.manufacturers.base import load_trace_width_tolerance
from kicad_tools.schema.pcb import PCB
from kicad_tools.sexp import parse_string, source_span
from kicad_tools.sidecars import resolve_project_rules

_COPPER_CHECKS = {
    "shorting_items",
    "clearance",
    "tracks_crossing",
    "zones_intersect",
    "copper_edge_clearance",
    "hole_clearance",
    "creepage",
    "copper_sliver",
    "isolated_copper",
}
# Native types this screen deliberately does not gate on: they are not copper
# shorts or spacing, or are reported identically at both widths.  Any native
# type outside both sets is unmodelled and fails the verdict closed.
_NON_GATING = {
    "solder_mask_bridge",
    "unconnected_items",
    "track_dangling",
    "silk_over_copper",
    "silk_overlap",
    "silk_edge_clearance",
    "text_height",
    "text_thickness",
    "lib_footprint_issues",
    "lib_footprint_mismatch",
    "footprint_filters_mismatch",
    "missing_footprint",
    "extra_footprint",
    "duplicate_footprints",
    "footprint_type_mismatch",
    "footprint",
    "starved_thermal",
    "via_dangling",
    "padstack",
    "pth_inside_courtyard",
    "npth_inside_courtyard",
    "courtyards_overlap",
    "malformed_courtyard",
    "missing_courtyard",
    "invalid_outline",
    "mirrored_text_on_front_layer",
    "nonmirrored_text_on_back_layer",
    "unresolved_variable",
    "net_conflict",
    "assertion_failure",
    "connection_width",
    "drill_out_of_range",
    "hole_to_hole",
    "holes_co_located",
    "microvia_drill_out_of_range",
    "annular_width",
    "via_diameter",
    "track_width",
    "track_segment_length",
    "diff_pair_gap_out_of_range",
    "diff_pair_uncoupled_length_too_long",
    "length_out_of_range",
    "skew_out_of_range",
    "too_many_vias",
}
_CLEARANCE = re.compile(r"(?:clearance|creepage|min)\s+([\d.]+)\s*mm;\s*actual\s+([\d.]+)\s*mm")
# Order fields naming the two copper-gap thresholds (Issue #10917).  Neither is
# resolved from a profile: the profile's figures disagree per stackup, and an
# artwork limit is not a finished-gap contract.
_ORDER_GAP_FIELDS = ("min_artwork_gap_mm", "min_finished_gap_mm")
_GAP_RESULTS = ("artwork_gap", "finished_gap_observed", "finished_gap_requirement")


def _is_gap(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value) and value > 0
    except OverflowError:
        return False


def upper_bound(manufacturer: str, order: dict | None) -> dict:
    """A lower-only tolerance never supplies a finished-width upper bound."""
    profile = get_profile(manufacturer).id
    if order is None:
        tolerance = load_trace_width_tolerance(profile.replace("-", "_"))
        if tolerance is None or tolerance.upper_bound is None:
            raise ValueError(
                f"No verified upper trace-width tolerance for {profile}. Supply --order"
            )
        if tolerance.basis != "capability_page":
            raise ValueError("The profile upper bound requires basis='capability_page'")
        return {
            "manufacturer": profile,
            tolerance.upper_bound: getattr(tolerance, tolerance.upper_bound),
            "basis": tolerance.basis,
            "source": tolerance.source,
            "retrieved": tolerance.retrieved,
        }
    if not isinstance(order, dict) or order.get("manufacturer") != profile:
        raise ValueError(f"The order must name the selected manufacturer {profile!r}")
    unknown = order.keys() - {
        "manufacturer",
        "plus_pct",
        "basis",
        "source",
        "retrieved",
        *_ORDER_GAP_FIELDS,
    }
    if unknown:
        raise ValueError(f"Unsupported upper-bound order fields: {sorted(unknown)}")
    bound = dict(order)
    basis = "order_confirmed"
    if (
        bound.get("basis") != basis
        or not isinstance(bound.get("source"), str)
        or not bound["source"].strip()
    ):
        raise ValueError(f"The upper bound requires basis={basis!r} and a nonempty source")
    if not isinstance(bound.get("retrieved"), str):
        raise ValueError("The upper bound requires a retrieved ISO date")
    if date.fromisoformat(bound["retrieved"]).isoformat() != bound["retrieved"]:
        raise ValueError("retrieved must be a YYYY-MM-DD date")
    pct = bound.get("plus_pct")
    if (
        isinstance(pct, bool)
        or not isinstance(pct, (int, float))
        or (isinstance(pct, float) and not math.isfinite(pct))
        or pct < 0
    ):
        raise ValueError("plus_pct must be a finite, nonnegative percentage")
    for field in _ORDER_GAP_FIELDS:
        if field in bound and not _is_gap(bound[field]):
            raise ValueError(f"{field} must be a finite, positive gap in millimetres")
    return bound


def _width_mm(nominal: Decimal, percent: Decimal, extra_mm: Decimal) -> Decimal:
    try:
        upper = nominal * (1 + percent / 100) + extra_mm
        return upper.quantize(Decimal("0.000001"), rounding=ROUND_CEILING)
    except InvalidOperation as exc:
        raise ValueError(f"Unrepresentable finished track width for {nominal} mm") from exc


def widen_tracks(
    source: str, plus_pct: float | None = None, *, plus_mm: float | None = None
) -> str:
    """Replace only the width forms of top-level routed segments and copper arcs."""
    if (plus_pct is None) == (plus_mm is None):
        raise ValueError("Specify exactly one finished-width increase in percent or mm")
    percent = Decimal(str(plus_pct)) if plus_pct is not None else Decimal(0)
    extra_mm = Decimal(str(plus_mm)) if plus_mm is not None else Decimal(0)
    if any(not value.is_finite() or value < 0 for value in (percent, extra_mm)):
        raise ValueError("The finished-width increase must be finite and nonnegative")
    root = parse_string(source)
    if root.name != "kicad_pcb":
        raise ValueError("Expected a KiCad PCB")
    pieces: list[str] = []
    cursor = 0
    for node in root.iter_children():
        if node.name not in ("segment", "arc"):
            continue
        item_span = source_span(node)
        assert item_span is not None  # Direct child of a parsed document.
        start, end = item_span
        item = parse_string(source[start:end])
        for face in item.find_children("layers"):
            if any(
                (name := face.get_string(i)) and name.endswith(".Mask")
                for i in range(len(face.values))
            ):
                # KiCad derives the mask opening from the track width, so
                # widening would also move the authored opening.
                raise ValueError(
                    f"Unsupported model: {node.name} with an exposed mask opening "
                    "changes its authored mask aperture when widened"
                )
        widths = item.find_children("width")
        if len(widths) != 1 or widths[0].get_float() is None:
            raise ValueError(f"{node.name} needs exactly one numeric width")
        nominal = Decimal(str(widths[0].get_value()))
        if not nominal.is_finite() or nominal <= 0:
            raise ValueError(f"Invalid track width {nominal}")
        width_span = source_span(widths[0])
        assert width_span is not None
        left, right = width_span
        finished = format(_width_mm(nominal, percent, extra_mm), "f").rstrip("0").rstrip(".")
        pieces.extend((source[cursor : start + left], f"(width {finished})"))
        cursor = start + right
    if not pieces:
        raise ValueError("No routed segments or copper arcs to screen")
    pieces.append(source[cursor:])
    return "".join(pieces)


def _prepare_voltage_states(
    pcb: PCB | Path, states: dict, pairs: list[tuple[str, str]], standard: str
) -> tuple[CreepageStandard, dict]:
    """Validate all electrical inputs before measuring any state."""
    if bool(states) != bool(pairs):
        raise ValueError(
            "Electrical screening requires --state and a --pair or --pair-groups selection"
        )
    std = get_standard(standard)
    if not states:
        return std, {}
    key = board_net_key(PCB.load(pcb) if isinstance(pcb, Path) else pcb)
    prepared = {}
    for name, raw in states.items():
        mapping, edge = voltage_map_from_dict(raw)
        bounds = pair_bounds_from_dict(raw, net_key=key)
        unmapped = pair_bounds_unmapped_nets(bounds, mapping, net_key=key)
        if unmapped:
            raise ValueError(f"{name}: pair bounds refer to unmapped nets {sorted(unmapped)}")
        prepared[name] = mapping, edge, bounds
    return std, prepared


def voltage_states(
    pcb: PCB,
    project_board: Path,
    states: dict,
    pairs: list[tuple[str, str]],
    *,
    standard: str = "iec60664",
    pollution_degree: int = 2,
    material_group: str = "IIIa",
    insulation: str = "basic",
    overvoltage_category: str = "II",
    order_thickness_mm: float | None = None,
) -> dict:
    """Run the existing selected-pair census separately for each named state."""
    std, prepared = _prepare_voltage_states(pcb, states, pairs, standard)
    audited = {}
    for name, (mapping, edge, bounds) in prepared.items():
        report = compute_creepage_census(
            pcb,
            {},
            board=project_board.name,
            project_board=project_board,
            order_thickness_mm=order_thickness_mm,
            standard=standard,
            standard_edition=std.edition,
            standard_obj=std,
            pollution_degree=pollution_degree,
            material_group=material_group,
            insulation=insulation,
            overvoltage_category=overvoltage_category,
            voltage_map=mapping,
            edge_voltage=edge,
            pair_bounds=bounds,
            selected_pairs=pairs,
        )
        audited[name] = report.to_dict()
    return audited


def _copper_items(pcb: PCB) -> dict[str, dict]:
    items: dict[str, dict] = {}
    for item in (*pcb.segments, *pcb.arcs):
        items[item.uuid] = {"net": item.net_name, "layer": item.layer, "width_mm": item.width}
    for via in pcb.vias:
        items[via.uuid] = {"net": via.net_name, "layers": list(via.layers)}
    for fp in pcb.footprints:
        for pad in fp.pads:
            items[pad.uuid] = {
                "net": pad.net_name,
                "layers": list(pad.layers),
                "pad": f"{fp.reference}.{pad.number}",
            }
    for zone in pcb.zones:
        items[zone.uuid] = {"net": zone.net_name, "layers": list(zone.layers)}
    return items


def _physical(report: dict, pcb: PCB) -> dict:
    items = _copper_items(pcb)
    straight = {seg.uuid: seg for seg in pcb.segments if seg.uuid}
    findings = []
    unmodelled: dict[str, int] = {}
    for row in report["violations"]:
        kind = row["type"]
        if kind not in _COPPER_CHECKS:
            if kind not in _NON_GATING:
                unmodelled[kind] = unmodelled.get(kind, 0) + 1
            continue
        finding = dict(row)
        finding["items"] = [{**item, **items.get(item.get("uuid"), {})} for item in row["items"]]
        # KiCad reports native clearance with the governing rule and distance.
        # A physical short has zero edge separation even where copper overlaps.
        measurement = _CLEARANCE.search(row["description"])
        if measurement:
            finding["required_clearance_mm"], finding["measured_gap_mm"] = map(
                float, measurement.groups()
            )
        elif kind in {"shorting_items", "tracks_crossing", "zones_intersect"}:
            finding["measured_gap_mm"] = 0.0
        if len(row["items"]) == 2:
            a, b = (straight.get(item.get("uuid")) for item in row["items"])
            if a is not None and b is not None and a.layer == b.layer:
                distance = segment_centerline_distance(a.start, a.end, b.start, b.end)
                finding["signed_track_gap_mm"] = round(distance - (a.width + b.width) / 2, 9)
        findings.append(finding)
    ignored = sorted(
        r["key"] for r in report.get("ignored_checks", []) if r["key"] in _COPPER_CHECKS
    )
    return {
        "passed": not findings and not ignored and not unmodelled,
        "unmodelled_native_types": dict(sorted(unmodelled.items())),
        "findings": findings,
        "ignored_copper_checks": ignored,
        "unconnected_items": report["unconnected_items"],
        "mask_bridge_findings": [
            v for v in report["violations"] if v["type"] == "solder_mask_bridge"
        ],
    }


def _copper_gap(pcb: PCB, bound: dict, stage: str) -> dict:
    """Census the open slits on one staged copy against the order's gap thresholds.

    The scan is net-independent (``check_physical_copper_gap``): every gap below
    the larger supplied threshold is listed, same-net or not, zone fills
    included.  ``artwork_gap`` judges the nominal artwork against the fab's
    submitted-artwork minimum and gates the nominal case only;
    ``finished_gap_requirement`` judges the upper geometry against an
    independently confirmed finished-gap minimum and gates the upper case only.
    ``finished_gap_observed`` lists upper-case same-net gaps below the artwork
    minimum and never gates: an artwork minimum is not a finished-gap contract.
    """
    from kicad_tools.validate.rules.physical_gap import check_physical_copper_gap

    thresholds = {name: bound[name] for name in _ORDER_GAP_FIELDS if bound.get(name) is not None}
    if not thresholds:
        return {"status": "not_supplied"}
    scan = max(float(value) for value in thresholds.values())
    results = check_physical_copper_gap(pcb, scan)
    incomplete = sorted(
        v.message for v in results.violations if v.rule_id == "physical_copper_gap_incomplete"
    )
    # The scan measures in the board-relative frame; witnesses go out in the
    # sheet frame, like every other location in the receipt.
    ox, oy = getattr(pcb, "board_origin", (0.0, 0.0))

    def finding(v: Any) -> dict[str, Any]:
        return {
            "layer": v.layer,
            "nets": list(v.nets),
            "same_net": v.same_net,
            "distance_mm": round(float(v.actual_value or 0.0), 9),
            "items": list(v.items),
            "witnesses": list(v.witnesses),
            "closest_locations": [
                [round(x + ox, 6), round(y + oy, 6)] for x, y in v.closest_locations
            ],
        }

    findings: list[dict[str, Any]] = sorted(
        (finding(v) for v in results.violations if v.rule_id == "physical_copper_gap"),
        key=lambda f: (f["distance_mm"], str(f["layer"]), f["items"]),
    )

    def verdict(field: str, stage_name: str, *, gates: bool, same_net_only: bool) -> dict:
        if field not in thresholds:
            return {"status": "not_supplied", "gates": False}
        applicable = stage == stage_name
        result = {
            "gates": gates and applicable,
            "threshold_mm": thresholds[field],
            "order_field": field,
        }
        if not applicable:
            return {"status": "not_applicable", **result}
        hits = [f for f in findings if f["distance_mm"] < float(thresholds[field])]
        if same_net_only:
            hits = [f for f in hits if f["same_net"] is True]
            histogram = Counter(f"{f['distance_mm']:.4f}" for f in hits)
            result.update(count=len(hits), histogram=dict(sorted(histogram.items())))
        else:
            result.update(
                same_net_below=sum(f["same_net"] is True for f in hits),
                unlike_net_below=sum(f["same_net"] is not True for f in hits),
            )
        if incomplete:
            status = "incomplete"
        elif not gates:
            status = "observed" if hits else "none"
        else:
            status = "failed" if hits else "passed"
        return {"status": status, **result}

    return {
        "status": "supplied",
        "applied_width_tolerance": (
            {"plus_pct": 0, "plus_mm": 0}
            if stage == "nominal"
            else {name: bound.get(name) or 0 for name in ("plus_pct", "plus_mm")}
        ),
        "scan_threshold_mm": scan,
        "artwork_gap": verdict("min_artwork_gap_mm", "nominal", gates=True, same_net_only=False),
        "finished_gap_observed": verdict(
            "min_artwork_gap_mm", "upper", gates=False, same_net_only=True
        ),
        "finished_gap_requirement": verdict(
            "min_finished_gap_mm", "upper", gates=True, same_net_only=False
        ),
        "incomplete": incomplete,
        "findings": findings,
    }


def _gap_gate_failed(block: dict) -> bool:
    """True when a gating copper-gap result of *block* did not pass."""
    return any(
        block[name]["gates"] and block[name]["status"] != "passed"
        for name in _GAP_RESULTS
        if name in block
    )


def screen(
    pcb_path: Path,
    manufacturer: str,
    order: dict | None,
    states: dict,
    pairs: list[tuple[str, str]],
    *,
    project: Path | None = None,
    allow_default_rules: bool = False,
    **census_options: Any,
) -> dict:
    from kicad_tools.cli.kicad_toolchain import evidence_toolchain
    from kicad_tools.cli.runner import run_drc

    _prepare_voltage_states(pcb_path, states, pairs, census_options.get("standard", "iec60664"))
    bound = upper_bound(manufacturer, order)
    raw = pcb_path.read_bytes()
    rules = {
        path: path.read_bytes()
        for path in resolve_project_rules(pcb_path, project, allow_default=allow_default_rules)
    }
    source = raw.decode("utf-8")
    upper = widen_tracks(source, bound.get("plus_pct"), plus_mm=bound.get("plus_mm"))
    percent = Decimal(str(bound.get("plus_pct", 0)))
    extra_mm = Decimal(str(bound.get("plus_mm", 0)))
    audit = {}
    with tempfile.TemporaryDirectory(prefix="kct-finished-width-") as temp:
        base = Path(temp).resolve()
        with evidence_toolchain([base]) as tool:
            for name, artwork in (("nominal", source), ("upper", upper)):
                stage = base / name / pcb_path.name
                stage.parent.mkdir()
                stage.write_bytes(artwork.encode("utf-8"))
                for rule_path, data in rules.items():
                    stage.with_suffix(rule_path.suffix).write_bytes(data)
                native_path = stage.parent / "native-drc.json"
                result = run_drc(
                    stage,
                    native_path,
                    schematic_parity=False,
                    kicad_cli=Path(tool.kicad_cli),
                    all_track_errors=True,
                )
                if not result.success:
                    raise ValueError(
                        f"Native DRC could not check {name}: {result.stderr or result.stdout}"
                    )
                native = json.loads(native_path.read_bytes())
                pcb = PCB.load(stage)
                physical = _physical(native, pcb)
                voltages = voltage_states(pcb, pcb_path, states, pairs, **census_options)
                copper_gap = _copper_gap(pcb, bound, name)
                audit[name] = {
                    "sha256": hashlib.sha256(artwork.encode()).hexdigest(),
                    "physical": physical,
                    "states": voltages,
                    "copper_gap": copper_gap,
                    "passed": physical["passed"]
                    and all(r["gate_passed"] for r in voltages.values())
                    and not _gap_gate_failed(copper_gap),
                }
                if name == "nominal":
                    widths = [
                        {
                            "kind": kind,
                            "uuid": seg.uuid,
                            "net": seg.net_name,
                            "layer": seg.layer,
                            "nominal_mm": seg.width,
                            "upper_mm": float(
                                _width_mm(Decimal(str(seg.width)), percent, extra_mm)
                            ),
                        }
                        for kind, tracks in (("segment", pcb.segments), ("arc", pcb.arcs))
                        for seg in tracks
                    ]
    return {
        "board": str(pcb_path),
        "process": bound,
        "kicad_version": tool.version,
        "rule_context_sha256": {
            str(path): hashlib.sha256(data).hexdigest() for path, data in rules.items()
        },
        "model": {
            "varied": "Finished width of routed segments and arcs about their authored centerlines, rounded upward to 1 nm.",
            "fixed": "Pads, vias, copper graphics, saved zone fills and mask apertures retain their artwork geometry.",
            "physical_scope": "Copper shorts and spacing under KiCad project rules and exclusions. Opens and mask bridges are reported separately. Negative signed track gaps measure straight-track overlap. Each case's copper_gap block censuses the open slits on the unioned per-layer copper with check_physical_copper_gap, net-independent and including zone fills, scanned below scan_threshold_mm, the larger of the two order thresholds. artwork_gap measures the nominal artwork against min_artwork_gap_mm, the fabricator's submitted-artwork minimum, and gates the nominal case only. finished_gap_observed lists upper-case same-net gaps below that artwork minimum and never gates. finished_gap_requirement measures the upper geometry against min_finished_gap_mm, an independently confirmed minimum finished gap, and gates the upper case only. Both thresholds are order fields sharing the order's provenance; without them copper_gap is not_supplied.",
            "voltage_scope": "Selected conductor pairs in each declared state, using the creepage census surface and cross-face model.",
            "outside_scope": [
                "pad etch",
                "copper plating",
                "mask registration",
                "lower-width ampacity",
                "a finished-gap contract inferred from the submitted-artwork minimum",
            ],
        },
        "tracks": widths,
        "cases": audit,
        "passed": all(case["passed"] for case in audit.values()),
    }
