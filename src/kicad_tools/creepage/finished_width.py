"""Finished track-width screening on private copies of the submitted copper."""

from __future__ import annotations

import hashlib
import json
import math
import re
import subprocess
import tempfile
from collections import Counter
from collections.abc import Callable
from datetime import date
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, InvalidOperation
from pathlib import Path
from typing import TYPE_CHECKING, Any

from kicad_tools.creepage.engine import (
    BOARD_EDGE_LABEL,
    OutlineUncertainty,
    board_net_key,
    compute_creepage_census,
    pair_bounds_from_dict,
    pair_bounds_unmapped_nets,
    resolve_outline_uncertainty,
    voltage_map_from_dict,
)
from kicad_tools.creepage.standards import CreepageStandard, get_standard
from kicad_tools.geometry.channel_deficit import channel_deficit_groups
from kicad_tools.geometry.copper import segment_centerline_distance
from kicad_tools.manufacturers import get_profile
from kicad_tools.manufacturers.base import (
    TraceWidthTolerance,
    load_trace_width_tolerance,
    preset_copper_oz,
)
from kicad_tools.physics.stackup import stackup_copper_oz
from kicad_tools.schema.pcb import PCB
from kicad_tools.sexp import parse_string, source_span
from kicad_tools.sidecars import resolve_project_rules

if TYPE_CHECKING:
    from kicad_tools.router.current_paths import (
        BranchProof,
        CurrentPathSpec,
        PathResolution,
        TraceWidthToleranceOverrides,
    )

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
# Order fields naming the routed-edge screen (Issue #10929): the ordered
# outline process, an order-confirmed outline tolerance, or an order-confirmed
# copper-to-profile registration guarantee with its own citation.
_ORDER_OUTLINE_FIELDS = (
    "outline_process",
    "outline_tolerance_mm",
    "copper_to_profile_registration_mm",
    "copper_to_profile_registration_source",
)
_CANARY_NET = "__kct_dru_compile_canary_net__"
_CANARY_RULE = "__kct_dru_compile_canary__"
_CANARY_RULE_BYTES = (
    f'(rule "{_CANARY_RULE}" (condition "A.NetName == \'{_CANARY_NET}\'") '
    '(constraint assertion "false"))\n'
).encode()
_CANARY_BOARD_BYTES = (
    '(kicad_pcb (version 20240108) (generator "pcbnew") (general (thickness 1.6)) '
    '(paper "A4") (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user)) '
    '(setup (pad_to_mask_clearance 0)) (net 0 "") '
    f'(net 1 "{_CANARY_NET}") '
    "(gr_rect (start 0 0) (end 20 20) (stroke (width 0.05) (type default)) "
    '(fill none) (layer "Edge.Cuts"))\n'
    '(segment (start 5 10) (end 15 10) (width 0.25) (layer "F.Cu") (net 1) '
    '(uuid "00000000-0000-0000-0000-000000000001")))\n'
).encode()
_UTF8_BOM = b"\xef\xbb\xbf"
_DRU_VERSION = re.compile(r"\(version\s+\d+\s*\)")
_DRU_ROOT = "(rules "
_ISOLATION_PROBE_CAP = 12


def _is_gap(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value) and value > 0
    except OverflowError:
        return False


def _is_displacement(value: Any) -> bool:
    """A finite, nonnegative edge displacement in millimetres (zero allowed)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value) and value >= 0
    except OverflowError:
        return False


def _check_order_outline(order: dict) -> None:
    """Validate the optional outline fields of an order, failing closed (Issue #10929)."""
    from kicad_tools.manufacturers.base import OUTLINE_PROCESSES

    process = order.get("outline_process")
    if process is not None and process not in OUTLINE_PROCESSES:
        raise ValueError(f"outline_process must be one of {', '.join(OUTLINE_PROCESSES)}")
    for name in ("outline_tolerance_mm", "copper_to_profile_registration_mm"):
        if name in order and not _is_displacement(order[name]):
            raise ValueError(f"{name} must be a finite, nonnegative displacement in millimetres")
    registered = "copper_to_profile_registration_mm" in order
    if registered and "outline_tolerance_mm" in order:
        raise ValueError(
            "The order sets only one of outline_tolerance_mm and copper_to_profile_registration_mm"
        )
    source = order.get("copper_to_profile_registration_source")
    if registered and (not isinstance(source, str) or not source.strip()):
        raise ValueError(
            "copper_to_profile_registration_mm requires a nonempty "
            "copper_to_profile_registration_source"
        )
    if not registered and source is not None:
        raise ValueError(
            "copper_to_profile_registration_source requires copper_to_profile_registration_mm"
        )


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
        *_ORDER_OUTLINE_FIELDS,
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
    _check_order_outline(bound)
    return bound


def _width_mm(nominal: Decimal, percent: Decimal, extra_mm: Decimal) -> Decimal:
    try:
        upper = nominal * (1 + percent / 100) + extra_mm
        return upper.quantize(Decimal("0.000001"), rounding=ROUND_CEILING)
    except InvalidOperation as exc:
        raise ValueError(f"Unrepresentable finished track width for {nominal} mm") from exc


def _rewrite_widths(
    source: str,
    finished_width: Callable[[Decimal], Decimal],
    action: str,
    bound: str,
) -> str:
    """Replace only the width forms of top-level routed segments and copper arcs.

    ``finished_width`` maps an authored width to the modeled finished width of
    that same track, so every geometry is derived from the authored artwork
    and never from another geometry.
    """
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
                # varying the width would also move the authored opening.
                raise ValueError(
                    f"Unsupported model: {node.name} with an exposed mask opening "
                    f"changes its authored mask aperture when {action}"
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
        try:
            modeled = finished_width(nominal)
        except InvalidOperation as exc:
            raise ValueError(
                f"Unrepresentable finished track width for {nominal} mm and {bound}"
            ) from exc
        if not modeled.is_finite() or modeled <= 0:
            raise ValueError(
                f"The finished-width bound {bound} leaves no positive track width "
                f"on the 1 nm grid for a {nominal} mm {node.name}"
            )
        finished = format(modeled, "f").rstrip("0").rstrip(".")
        pieces.extend((source[cursor : start + left], f"(width {finished})"))
        cursor = start + right
    if not pieces:
        raise ValueError("No routed segments or copper arcs to screen")
    pieces.append(source[cursor:])
    return "".join(pieces)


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
    bound = f"+{percent}%" if plus_pct is not None else f"+{extra_mm} mm"
    return _rewrite_widths(
        source, lambda nominal: _width_mm(nominal, percent, extra_mm), "widened", bound
    )


def _lower_width_mm(
    nominal: Decimal, tolerance: TraceWidthTolerance, fallback: TraceWidthTolerance | None
) -> Decimal:
    """The finished-width lower bound of ``nominal``, rounded down to 1 nm.

    The bound is ``TraceWidthTolerance.derated_width_mm`` -- the derating
    ``path_ampacity`` applies -- applied once to the authored width.
    """
    derated = Decimal(str(tolerance.derated_width_mm(float(nominal), fallback=fallback)))
    return derated.quantize(Decimal("0.000001"), rounding=ROUND_FLOOR)


def narrow_tracks(
    source: str, tolerance: TraceWidthTolerance, fallback: TraceWidthTolerance | None = None
) -> str:
    """Replace only the width forms of top-level routed segments and copper arcs.

    Every track takes the finished-width lower bound of its authored width.
    """
    return _rewrite_widths(
        source,
        lambda nominal: _lower_width_mm(nominal, tolerance, fallback),
        "narrowed",
        tolerance.describe(),
    )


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
    outline_uncertainty: OutlineUncertainty | None = None,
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
            outline_uncertainty=outline_uncertainty,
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


def _physical(
    report: dict,
    pcb: PCB,
    *,
    nominal_widths: dict[str, float] | None = None,
    custom_rules_error: str | None = None,
) -> dict:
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
    physical = {
        "passed": not findings and not ignored and not unmodelled and custom_rules_error is None,
        "unmodelled_native_types": dict(sorted(unmodelled.items())),
        "findings": findings,
        "ignored_copper_checks": ignored,
        "unconnected_items": report["unconnected_items"],
        "dangling_vias": {
            "ignored": any(
                row["key"] == "via_dangling" for row in report.get("ignored_checks", [])
            ),
            "included_severities": report.get("included_severities"),
            "findings": [
                {
                    **row,
                    "items": [{**item, **items.get(item.get("uuid"), {})} for item in row["items"]],
                }
                for row in report["violations"]
                if row["type"] == "via_dangling"
            ],
        },
        "mask_bridge_findings": [
            v for v in report["violations"] if v["type"] == "solder_mask_bridge"
        ],
    }
    if custom_rules_error is not None:
        physical["custom_rules_error"] = custom_rules_error
    if nominal_widths is not None and findings:
        if groups := channel_deficit_groups(pcb, findings, nominal_widths):
            physical["finding_groups"] = groups
    return physical


_PROOF_ASPECTS = ("status", "reason", "tracks", "branch_proof", "sense_taps")
_PROOF_NOTE = (
    "A branch proof that changes between geometries is a review finding, not a "
    "current-sharing result: the presence or absence of a proof alone cannot "
    "establish actual current sharing."
)


def _lower_binding(
    spec: CurrentPathSpec,
    overrides: TraceWidthToleranceOverrides | None,
    process: TraceWidthTolerance | None,
    manufacturer: str,
) -> tuple[TraceWidthTolerance | None, TraceWidthTolerance | None, str | None, dict | None]:
    """The tolerance judging ``spec``, its floor fallback, their origin and any declaration problem.

    The resolution order of ``path_ampacity`` (Issue #10803), so the two
    receipts cannot disagree: the spec's ``trace_class`` entry in the sidecar,
    else the sidecar's order-level ``default``, else the manufacturer profile's
    own figure. A finished-width review always applies the tolerance, so
    ``path_ampacity``'s ``apply_trace_width_tolerance`` switch has no counterpart.
    """
    from kicad_tools.validate.rules.path_ampacity import (
        TOLERANCE_SOURCE_MANUFACTURER,
        TOLERANCE_SOURCE_ORDER_DEFAULT,
        TOLERANCE_SOURCE_TRACE_CLASS,
    )

    problem = None
    if spec.trace_class is not None:
        entry = overrides.trace_classes.get(spec.trace_class) if overrides is not None else None
        if entry is not None:
            fallback = overrides.default if overrides is not None else None
            return entry, fallback or process, TOLERANCE_SOURCE_TRACE_CLASS, None
        problem = {
            "path": spec.name,
            "net": spec.net_name,
            "severity": "error",
            "message": (
                f"Current path {spec.name!r} on net {spec.net_name!r} names trace class "
                f"{spec.trace_class!r}, but the current-paths sidecar declares no "
                "'trace_width_tolerance.trace_classes' entry for it; its finished-width "
                "tolerance is unknown and its lower geometry uses the next available data"
            ),
        }
    if overrides is not None and overrides.default is not None:
        return overrides.default, process, TOLERANCE_SOURCE_ORDER_DEFAULT, problem
    if process is None:
        return (
            None,
            None,
            None,
            problem
            or {
                "path": spec.name,
                "net": spec.net_name,
                "severity": "warning",
                "message": (
                    f"Current path {spec.name!r} on net {spec.net_name!r}: finished-width "
                    f"tolerance data is unavailable for manufacturer {manufacturer!r} (no profile "
                    "'trace_width_tolerance' and no sidecar 'trace_width_tolerance'); no lower "
                    "geometry was screened for it"
                ),
            },
        )
    return process, None, TOLERANCE_SOURCE_MANUFACTURER, problem


def _resolve_stack_profile(
    pcb_path: Path, manufacturer: str, *, unmatched_context: str = "current-paths"
) -> dict[str, Any]:
    """Resolve the board's stackup against ``manufacturer``'s design rules and lower tolerance."""
    pcb = PCB.load(pcb_path)
    layers = len(pcb.copper_layers)
    outer_oz, inner_oz = stackup_copper_oz(pcb)
    profile = get_profile(manufacturer)
    notes: list[dict[str, Any]] = []
    weight = 1.0 if outer_oz is None else outer_oz
    exact = profile.design_rules.get(f"{layers}layer_{preset_copper_oz(weight)}oz")
    if exact is not None and abs(float(exact.outer_copper_oz) - weight) < 1e-6:
        stack_resolution = "fallback" if outer_oz is None else "declared"
        design_rules = profile.get_design_rules(layers, weight, inner_copper_oz=inner_oz)
        profile_tolerance = design_rules.trace_width_tolerance
    else:
        # No profile entry for this stack: screen against the profile's fallback
        # preset, but never let another stack's order-specific tolerance stand in
        # for this one's.
        stack_resolution = "unmatched"
        design_rules = profile.get_design_rules(
            layers, weight, strict=False, inner_copper_oz=inner_oz
        )
        profile_tolerance = None
        notes.append(
            {
                "severity": "warning",
                "message": (
                    f"The board's stack ({layers} layers, {weight:g} oz outer "
                    f"copper) has no matching {manufacturer!r} profile entry; its clearance "
                    f"floors come from the fallback "
                    f"{profile.design_rules_key(layers, weight)!r} preset "
                    f"({design_rules.min_clearance_mm:.4f} mm min clearance) and it "
                    "inherits no profile 'trace_width_tolerance'. Only a current-paths "
                    "sidecar 'trace_width_tolerance' applies"
                ),
            }
        )
    return {
        "layers": layers,
        "design_rules": design_rules,
        "stack_resolution": stack_resolution,
        "stackup_outer_oz": outer_oz,
        "stackup_inner_oz": inner_oz,
        "profile_tolerance": profile_tolerance,
        "notes": notes,
    }


def _declared_paths(pcb_path: Path, source: str, manufacturer: str) -> dict | None:
    """The board's current-paths sidecar: its paths, notes and staged lower geometries.

    ``None`` when the board declares no current paths, which leaves the receipt
    as it was. A malformed sidecar is a declaration error: the screen cannot
    claim to re-resolve paths it cannot read. Every distinct lower tolerance
    gets its own staged geometry, so a path is judged on the very copper
    ``path_ampacity`` derates it to.
    """
    from kicad_tools.router.current_paths import (
        discover_current_paths_sidecar,
        load_current_path_sidecar,
    )

    sidecar = discover_current_paths_sidecar(pcb_path)
    if sidecar is None:
        return None
    try:
        loaded = load_current_path_sidecar(sidecar)
    except ValueError as exc:
        raise ValueError(f"current-paths sidecar {sidecar}: {exc}") from exc
    stack = _resolve_stack_profile(pcb_path, manufacturer)
    notes = list(stack["notes"])
    profile_tolerance = stack["profile_tolerance"]
    cases: dict[tuple[TraceWidthTolerance, TraceWidthTolerance | None], str] = {}
    specs = []
    for spec in loaded.specs:
        tolerance, fallback, origin, problem = _lower_binding(
            spec, loaded.trace_width_tolerances, profile_tolerance, manufacturer
        )
        if problem is not None:
            notes.append(problem)
        case = None
        if tolerance is not None:
            case = cases.get((tolerance, fallback))
            if case is None:
                case = "lower" if not cases else f"lower_{len(cases) + 1}"
                cases[(tolerance, fallback)] = case
        specs.append(
            {
                "spec": spec,
                "case": case,
                "tolerance": tolerance,
                "fallback": fallback,
                "source": origin,
            }
        )
    lower = [
        (name, narrow_tracks(source, tolerance, fallback), tolerance, fallback)
        for (tolerance, fallback), name in cases.items()
    ]
    return {
        "sidecar": sidecar,
        "layers": stack["layers"],
        "design_rules": stack["design_rules"],
        "stack_resolution": stack["stack_resolution"],
        "stackup_outer_oz": stack["stackup_outer_oz"],
        "stackup_inner_oz": stack["stackup_inner_oz"],
        "profile_tolerance": profile_tolerance,
        "overrides": loaded.trace_width_tolerances,
        "cases": cases,
        "specs": specs,
        "notes": notes,
        "lower": lower,
    }


def _wire_path_names(record: dict[str, Any]) -> list[str]:
    names: list[str] = []
    path = record.get("path")
    if isinstance(path, str) and path.strip():
        names.append(path.strip())
    paths = record.get("paths")
    if isinstance(paths, list):
        for entry in paths:
            if isinstance(entry, str) and entry.strip() and entry.strip() not in names:
                names.append(entry.strip())
    return names


def _reinforcement_plan(
    pcb_path: Path,
    source: str,
    manufacturer: str,
    declared: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Resolve the board's reinforcement sidecar and its applicable minimum-width films (#11467)."""
    from kicad_tools.pcb.reinforcement_sidecar import load_wires, sidecar_path
    from kicad_tools.validate.mask_copper import reinforcement_run_records
    from kicad_tools.validate.rules.path_ampacity import (
        TOLERANCE_SOURCE_MANUFACTURER,
        TOLERANCE_SOURCE_ORDER_DEFAULT,
    )

    sidecar = sidecar_path(pcb_path)
    if not sidecar.is_file():
        return None
    raw_sidecar = sidecar.read_bytes()
    try:
        raw_wires = load_wires(sidecar)
    except (OSError, ValueError) as exc:
        raise ValueError(f"reinforcement sidecar {sidecar}: {exc}") from exc
    wires = []
    for index, wire in enumerate(raw_wires):
        if not isinstance(wire, dict):
            continue
        if "anchors" in wire and not isinstance(wire["anchors"], list):
            raise ValueError(
                f"reinforcement sidecar {sidecar}: wires[{index}].anchors must be a list"
            )
        wires.append(wire)
    if declared is not None:
        stack = {
            "layers": declared["layers"],
            "design_rules": declared["design_rules"],
            "stack_resolution": declared["stack_resolution"],
            "stackup_outer_oz": declared["stackup_outer_oz"],
            "stackup_inner_oz": declared["stackup_inner_oz"],
            "profile_tolerance": declared["profile_tolerance"],
            "notes": list(declared["notes"]),
        }
        cases: dict[tuple[TraceWidthTolerance, TraceWidthTolerance | None], str] = dict(
            declared["cases"]
        )
        overrides = declared["overrides"]
        specs_by_key = {
            (entry["spec"].name, entry["spec"].net_name): entry for entry in declared["specs"]
        }
    else:
        stack = _resolve_stack_profile(pcb_path, manufacturer, unmatched_context="reinforcement")
        cases = {}
        overrides = None
        specs_by_key = {}

    profile_tolerance: TraceWidthTolerance | None = stack["profile_tolerance"]
    notes = list(stack["notes"])
    existing_cases = set(cases.values())
    extra_lower: list[tuple[str, str, TraceWidthTolerance, TraceWidthTolerance | None]] = []
    runs: list[dict[str, Any]] = []
    for record in wires:
        parsed_runs = reinforcement_run_records([record])
        if not parsed_runs:
            continue
        run = parsed_runs[0]
        tolerance: TraceWidthTolerance | None = None
        fallback: TraceWidthTolerance | None = None
        origin: str | None = None
        case: str | None = None
        missing_detail: str | None = None

        missing_reason = "missing_lower_bound"
        matching = {
            (spec["case"], spec["tolerance"], spec["fallback"], spec["source"])
            for name in _wire_path_names(record)
            if (spec := specs_by_key.get((name, run.net))) is not None
        }
        if len(matching) > 1:
            missing_reason = "ambiguous_lower_bound"
            missing_detail = f"Paths sharing run {run.label!r} select different lower width cases or tolerance sources."
        elif matching:
            case, tolerance, fallback, origin = matching.pop()
        elif overrides is not None and overrides.default is not None:
            tolerance = overrides.default
            fallback = profile_tolerance
            origin = TOLERANCE_SOURCE_ORDER_DEFAULT
        elif profile_tolerance is not None:
            tolerance = profile_tolerance
            fallback = None
            origin = TOLERANCE_SOURCE_MANUFACTURER

        if tolerance is not None and case is None:
            key = (tolerance, fallback)
            case = cases.get(key)
            if case is None:
                case = "lower" if not cases else f"lower_{len(cases) + 1}"
                cases[key] = case
            if case not in existing_cases:
                extra_lower.append(
                    (case, narrow_tracks(source, tolerance, fallback), tolerance, fallback)
                )
                existing_cases.add(case)
        elif tolerance is None:
            missing_detail = missing_detail or (
                f"Reinforcement run {run.label!r} on net {run.net!r}: finished-width lower "
                f"tolerance is unavailable for manufacturer {manufacturer!r} (no applicable "
                "profile 'trace_width_tolerance' and no sidecar 'trace_width_tolerance'); "
                "no minimum-width copper film was staged"
            )
            notes.append(
                {
                    "run": run.label,
                    "net": run.net,
                    "severity": "warning",
                    "message": missing_detail,
                }
            )
        runs.append(
            {
                "run": run,
                "case": case,
                "tolerance": tolerance,
                "source": origin,
                "fallback": fallback,
                "fallback_source": TOLERANCE_SOURCE_ORDER_DEFAULT
                if overrides is not None and fallback is not None and fallback is overrides.default
                else TOLERANCE_SOURCE_MANUFACTURER,
                "missing_reason": missing_reason,
                "missing_detail": missing_detail,
            }
        )
    return {
        "sidecar": sidecar,
        "sidecar_sha256": hashlib.sha256(raw_sidecar).hexdigest(),
        "wires": wires,
        "runs": runs,
        "needed_lower_cases": sorted(
            {entry["case"] for entry in runs if entry["case"] is not None}
        ),
        "extra_lower": extra_lower,
        "layers": stack["layers"],
        "design_rules": stack["design_rules"],
        "stack_resolution": stack["stack_resolution"],
        "stackup_outer_oz": stack["stackup_outer_oz"],
        "stackup_inner_oz": stack["stackup_inner_oz"],
        "notes": notes,
    }


def _plot_gerbers(
    pcb_path: Path,
    output_dir: Path,
    layers: tuple[str, ...],
    kicad_cli: Path,
) -> str | None:
    """Plot ``layers`` of ``pcb_path`` into ``output_dir`` with ``kicad_cli``; return error or ``None``."""
    output_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        str(kicad_cli),
        "pcb",
        "export",
        "gerbers",
        "--layers",
        ",".join(layers),
        "--disable-aperture-macros",
        "--no-protel-ext",
        "--precision",
        "6",
        "-o",
        str(output_dir),
        str(pcb_path),
    ]
    try:
        completed = subprocess.run(cmd, capture_output=True, text=True, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return f"kicad-cli pcb export gerbers could not run: {exc}"
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip()
        return f"kicad-cli pcb export gerbers failed (exit {completed.returncode}): {detail}"
    return None


def _backing_floor_bound(
    pcb: PCB, measured: Any, tolerance: TraceWidthTolerance, fallback: TraceWidthTolerance | None
) -> tuple[TraceWidthTolerance | None, str | None]:
    """Find the governing bound of own-net routed copper in the reviewed measurement region."""
    from shapely.affinity import translate  # type: ignore[import-untyped]
    from shapely.geometry import LineString, Point  # type: ignore[import-untyped]

    from kicad_tools.schema.pcb import Arc

    ox, oy = getattr(pcb, "board_origin", None) or (0.0, 0.0)
    px, py = measured.plot_origin_mm
    region = measured._measured_region
    if (px, py) != (0.0, 0.0):
        region = translate(region, xoff=px, yoff=py)
    governing = set()
    for track in (*pcb.segments_on_layer(measured.layer), *pcb.arcs_on_layer(measured.layer)):
        if track.net_name != measured.net:
            continue
        raw_points = (
            track.centerline_points() if isinstance(track, Arc) else [track.start, track.end]
        )
        points = [(x + ox, y + oy) for x, y in raw_points]
        centerline = (
            Point(points[0])
            if points[0] == points[-1] and len(set(points)) == 1
            else LineString(points)
        )
        if region.distance(centerline) <= track.width / 2:
            governing.add(tolerance.derated_width_bound(track.width, fallback=fallback)[1])
    if len(governing) > 1:
        return None, "ambiguous_lower_bound"
    return governing.pop() if governing else None, None


def _reinforcement_backing_receipt(
    reinforcement: dict[str, Any],
    nominal_pcb: PCB,
    plotted_films: dict[str, tuple[Path | None, str | None]],
    radius_mm: float | None,
) -> dict[str, Any]:
    """Measure registered strip backing across reviewed and minimum-width copper films (#11467)."""
    from kicad_tools.export.reinforcement_clearance import measure_reinforcement_span_backing

    wires = reinforcement["wires"]
    plot_origin = (0.0, 0.0)
    nom_dir, nom_err = plotted_films.get("nominal", (None, "reviewed film was not plotted"))

    reviewed_report = (
        measure_reinforcement_span_backing(
            nom_dir,
            wires,
            plot_origin_mm=plot_origin,
            mask_registration_mm=radius_mm,
            copper_problem=nom_err,
            mask_problem=nom_err,
        )
        if reinforcement["runs"]
        else None
    )
    lower_reports: dict[str, Any] = {}
    for case_name in reinforcement["needed_lower_cases"]:
        low_dir, low_err = plotted_films.get(
            case_name, (None, f"minimum-width film {case_name!r} was not plotted")
        )
        lower_reports[case_name] = measure_reinforcement_span_backing(
            low_dir,
            wires,
            mask_archive=nom_dir,
            plot_origin_mm=plot_origin,
            mask_registration_mm=radius_mm,
            copper_problem=low_err,
            mask_problem=nom_err,
        )

    def _film_entry(
        measured_run: Any,
        *,
        width_case: str,
        tolerance: dict[str, Any] | None,
        tolerance_source: str,
    ) -> dict[str, Any]:
        return {
            "width_case": width_case,
            "tolerance": tolerance,
            "tolerance_source": tolerance_source,
            "plot_origin_mm": list(measured_run.plot_origin_mm),
            "mask_registration_mm": measured_run.mask_registration_mm,
            "status": measured_run.status,
            "reason": measured_run.reason,
            "detail": measured_run.detail,
            "members": measured_run.members,
            "drawn": measured_run.drawn,
            "registration_envelope": measured_run.registration_envelope,
        }

    run_records: list[dict[str, Any]] = []
    for index, entry in enumerate(reinforcement["runs"]):
        assert reviewed_report is not None
        reviewed_run = reviewed_report.runs[index]
        case_name = entry["case"]
        tolerance = entry["tolerance"]
        origin = entry["source"]
        reason, detail = entry["missing_reason"], entry["missing_detail"]
        if tolerance is not None and tolerance.min_finished_width_mm is not None:
            if reviewed_run._measured_region is None:
                tolerance = None
                reason, detail = reviewed_run.reason, reviewed_run.detail
            else:
                tolerance, ambiguity = _backing_floor_bound(
                    nominal_pcb, reviewed_run, tolerance, entry["fallback"]
                )
                if tolerance is None:
                    reason = ambiguity or "missing_lower_bound"
                    detail = "No single applicable tolerance governs the routed copper backing this strip."
                elif tolerance is entry["fallback"]:
                    origin = entry["fallback_source"]
            if tolerance is None:
                case_name = origin = None
        tol_dict = tolerance.to_dict() if tolerance is not None else None
        reviewed_film = _film_entry(
            reviewed_run,
            width_case="nominal",
            tolerance=None,
            tolerance_source="reviewed_artwork",
        )
        if case_name is not None:
            lower_run = lower_reports[case_name].runs[index]
            minimum_width_film = _film_entry(
                lower_run,
                width_case=case_name,
                tolerance=tol_dict,
                tolerance_source=origin,
            )
        else:
            minimum_width_film = {
                "width_case": None,
                "tolerance": None,
                "tolerance_source": None,
                "plot_origin_mm": list(plot_origin),
                "mask_registration_mm": radius_mm,
                "status": "unavailable",
                "reason": reason,
                "detail": detail,
                "members": {
                    "copper": {
                        "layer": reviewed_run.layer,
                        "member": None,
                        "sha256": None,
                    },
                    "mask": reviewed_run.members["mask"],
                },
                "drawn": None,
                "registration_envelope": None,
            }
        run_records.append(
            {
                "run": reviewed_run.run,
                "net": reviewed_run.net,
                "layer": reviewed_run.layer,
                "face": reviewed_run.face,
                "anchors_mm": list(reviewed_run.anchors_mm),
                "lower_case": case_name,
                "tolerance": tol_dict,
                "tolerance_source": origin,
                "films": {
                    "reviewed": reviewed_film,
                    "minimum_width": minimum_width_film,
                },
            }
        )

    rules_used = reinforcement["design_rules"]
    return {
        "sidecar": str(reinforcement["sidecar"]),
        "sidecar_sha256": reinforcement["sidecar_sha256"],
        "plot_origin_mm": list(plot_origin),
        "coordinate_frame": "sheet-absolute (sidecar frame), y down, mm",
        "mask_registration_mm": radius_mm,
        "registration_assumption": "disk_buffer_envelope" if radius_mm is not None else "none",
        "scope": (
            "Measured registered strip backing before drilling on the reviewed (nominal) and "
            "applicable minimum-width (lower) copper films, keeping the solder mask, terminal "
            "pads and other fixed artwork at reviewed geometry. When mask_registration_mm is "
            "supplied, each film also reports a registration_envelope: the union of the drawn "
            "span translated by every offset within that radius (a disk buffer), not the area "
            "exposed at any single offset. Partial backing is an observation for engineering "
            "review and does not change the finished-width verdict or establish thermal, "
            "solder-joint or fabrication/release approval."
        ),
        "design_rules": {
            "layers": reinforcement["layers"],
            "stack_resolution": reinforcement["stack_resolution"],
            "copper_oz": rules_used.outer_copper_oz,
            "stackup_outer_oz": reinforcement["stackup_outer_oz"],
            "stackup_inner_oz": reinforcement["stackup_inner_oz"],
        },
        "notes": reinforcement["notes"],
        "runs": run_records,
    }


def _implicated(resolution: PathResolution) -> tuple[list, list]:
    """The tracks a proof names, and the sense taps it set aside."""
    from kicad_tools.router.current_paths import STATUS_AMBIGUOUS, STATUS_RESOLVED

    if resolution.status == STATUS_RESOLVED:
        return (
            [
                *resolution.segments,
                *resolution.overlaid_segments,
                *resolution.buried_segments,
            ],
            list(resolution.sense_taps),
        )
    if resolution.status == STATUS_AMBIGUOUS:
        return (
            [
                *resolution.loop_free_segments,
                *(span for spans in resolution.loop_free_spans.values() for span in spans),
                *resolution.off_path_loops,
            ],
            [],
        )
    return [], []


def _branch_proof(proof: BranchProof | None) -> dict | None:
    if proof is None:
        return None
    return {
        "takeoff": list(proof.takeoff),
        "takeoff_layer": proof.takeoff_layer,
        "arms": [sorted(seg.uuid for seg in arm) for arm in proof.arms],
        "spur": sorted(seg.uuid for seg in proof.spur),
    }


def _proof_record(resolution: PathResolution, origin: tuple[float, float] = (0.0, 0.0)) -> dict:
    """One path's proof on one geometry: status, reason, witness and tracks.

    ``witness`` is the rendered string and ``witness_detail`` the structured
    witness behind it, both in the sheet frame ``origin`` (``PCB.board_origin``).
    The detail is ``{}`` when empty; for an unmodeled terminal bond it names
    the track, drill and signed barrel margin that broke the proof (Issue
    #11457). Neither is a compared proof aspect: a path whose status, reason
    and tracks agree on every geometry differs only in these.
    """
    from kicad_tools.router.current_paths import describe_witness, shift_witness

    tracks, taps = _implicated(resolution)
    return {
        "status": resolution.status,
        "reason": resolution.reason,
        "witness": describe_witness(resolution.witness, origin),
        "witness_detail": shift_witness(resolution.witness, origin),
        "tracks": sorted({seg.uuid for seg in tracks if seg.uuid}),
        "sense_taps": sorted({seg.uuid for seg in taps if seg.uuid}),
        "branch_proof": _branch_proof(resolution.branch_proof),
    }


def _changed_aspects(records: dict[str, dict]) -> list[str]:
    """The aspects of one path's proof that differ between the geometries."""
    nominal = records["nominal"]
    return [
        aspect
        for aspect in _PROOF_ASPECTS
        if any(record[aspect] != nominal[aspect] for record in records.values())
    ]


def _differs_from_nominal(records: dict[str, dict | None], geometry: str) -> bool:
    """Whether one geometry's proof differs from nominal's; ``False`` when it was not screened."""
    record = records.get(geometry)
    nominal = records["nominal"]
    if record is None or nominal is None:
        return False
    return any(record[aspect] != nominal[aspect] for aspect in _PROOF_ASPECTS)


def _differing_bound(
    geometry: str, entry_spec: dict, lower_bound: dict | None, upper: dict
) -> dict[str, Any]:
    """The finished-width bound one differing geometry was judged at (Issue #11457).

    A lower case names its active tolerance, where that tolerance was taken
    from (trace class, sidecar default or manufacturer profile) and its floor
    fallback; the upper case names the order's or profile's upper allowance.
    """
    if geometry == "lower":
        tolerance = entry_spec["tolerance"]
        return {
            "tolerance": tolerance.to_dict() if tolerance is not None else None,
            "fallback": (lower_bound or {}).get("fallback"),
            "source": entry_spec["source"],
        }
    return {key: upper[key] for key in ("plus_pct", "plus_mm", "basis", "source") if key in upper}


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


class _RuleCompileProbe:
    """Whether the evidence toolchain's native rule engine loads a ``.kicad_dru``.

    ``kicad-cli pcb drc`` discards a rules file it cannot compile without a
    message and screens the ``.kicad_pro`` rules alone (Issue #11448).  The
    probe appends a canary rule to a private copy of the file, stages it beside
    a one-track board under a default project, and reports the file loaded only
    when that rule's assertion failure appears in the native report.
    """

    def __init__(self, directory: Path, kicad_cli: Path) -> None:
        self.directory = directory
        self.kicad_cli = kicad_cli
        self.board = directory / "probe.kicad_pcb"
        self.rules = directory / "probe.kicad_dru"
        self.report = directory / "probe-drc.json"
        self.runs = 0
        self.failure: str | None = None
        directory.mkdir()
        self.board.write_bytes(_CANARY_BOARD_BYTES)
        (directory / "probe.kicad_pro").write_text("{}")

    def loads(self, dru_bytes: bytes) -> bool | None:
        """Whether KiCad loaded ``dru_bytes``; ``None`` when the probe itself failed."""
        from kicad_tools.cli.runner import run_drc

        self.failure = None
        self.rules.write_bytes(dru_bytes + b"\n" + _CANARY_RULE_BYTES)
        self.runs += 1
        result = run_drc(
            self.board,
            self.report,
            schematic_parity=False,
            kicad_cli=self.kicad_cli,
            all_track_errors=True,
        )
        if not result.success:
            self.failure = f"the compile probe could not run: {result.stderr or result.stdout}"
            return None
        try:
            report = json.loads(self.report.read_bytes())
        except (OSError, ValueError) as exc:
            self.failure = f"the compile probe report is unreadable ({type(exc).__name__}: {exc})"
            return None
        rows = report.get("violations") if isinstance(report, dict) else None
        return any(
            isinstance(row, dict)
            and row.get("type") == "assertion_failure"
            and f"rule '{_CANARY_RULE}'" in str(row.get("description") or "")
            for row in rows or []
        )


def _static_dru_findings(staged: Path, data: bytes) -> list[str]:
    """What the static ``.kicad_dru`` checks can name in a file KiCad did not load."""
    from kicad_tools.manufacturers.dru_generator import lint_dru_for_kicad_loadability
    from kicad_tools.router.board_clearance_rules import parse_dru

    findings = []
    if data.startswith(_UTF8_BOM):
        findings.append("it starts with a UTF-8 byte-order mark")
    text = data.decode("utf-8", errors="replace")
    if not _DRU_VERSION.search(text):
        findings.append("it has no (version N) header")
    findings.extend(lint_dru_for_kicad_loadability(text))
    if (error := parse_dru(staged)[1]) is not None:
        findings.append(error)
    return findings


def _isolate_rejected_rule(probe: _RuleCompileProbe, data: bytes) -> str | None:
    """The name of the one top-level rule that stops KiCad loading ``data``, if bisected out.

    Static checks have already passed, so the text parses.  The header alone
    must load, every half is probed under a fresh ``(version 1)`` header, and
    the survivor is confirmed alone; anything inconsistent gives ``None``.
    """
    from kicad_tools.sexp import parse_string, source_span

    text = data.decode("utf-8", errors="replace")
    tree = parse_string(_DRU_ROOT + text + ")")
    offset = len(_DRU_ROOT)
    rules: list[tuple[str, str]] = []
    for node in tree.find_all("rule"):
        span = source_span(node)
        if span is not None:
            atoms = node.get_atoms()
            rules.append(
                (str(atoms[0]) if atoms else "", text[span[0] - offset : span[1] - offset])
            )
    if not rules or probe.runs >= _ISOLATION_PROBE_CAP:
        return None

    def loads(subset: list[tuple[str, str]]) -> bool | None:
        return probe.loads(b"(version 1)\n" + "".join(form for _, form in subset).encode())

    if loads([]) is not True:
        return None
    low, high = 0, len(rules)
    while high - low > 1 and probe.runs < _ISOLATION_PROBE_CAP:
        middle = (low + high) // 2
        verdict = loads(rules[low:middle])
        if verdict is None:
            return None
        if verdict:
            low = middle
        else:
            high = middle
    if high - low != 1 or probe.runs >= _ISOLATION_PROBE_CAP:
        return None
    return rules[low][0] if loads(rules[low:high]) is False else None


def _explain_rejected_dru(probe: _RuleCompileProbe, path: Path, data: bytes) -> str:
    """Why KiCad loaded none of the ``.kicad_dru`` at *path*."""
    staged = probe.directory / "staged.kicad_dru"
    staged.write_bytes(data)
    findings = _static_dru_findings(staged, data)
    if not findings:
        rule = _isolate_rejected_rule(probe, data)
        findings = [
            f"rule {rule!r} does not compile"
            if rule
            else "no single rule could be isolated as the cause"
        ]
    return (
        f"KiCad discarded {path.name} without loading any of its custom rules "
        f"({'; '.join(findings)}), so only the .kicad_pro rules applied"
    )


def _verify_custom_rules(
    directory: Path, path: Path, data: bytes, kicad_cli: Path
) -> dict[str, Any]:
    """Receipt block proving the native rule engine loaded the ``.kicad_dru`` at *path*."""
    probe = _RuleCompileProbe(directory, kicad_cli)
    record: dict[str, Any] = {
        "status": "compiled",
        "file": str(path),
        "sha256": hashlib.sha256(data).hexdigest(),
    }
    if probe.loads(data) is not True:
        record["status"] = "failed"
        record["error"] = probe.failure or _explain_rejected_dru(probe, path, data)
    return record


def screen(
    pcb_path: Path,
    manufacturer: str,
    order: dict | None,
    states: dict,
    pairs: list[tuple[str, str]],
    *,
    project: Path | None = None,
    upper_board: Path | None = None,
    allow_default_rules: bool = False,
    mask_registration_mm: float | None = None,
    **census_options: Any,
) -> dict:
    from kicad_tools.cli.kicad_toolchain import evidence_toolchain
    from kicad_tools.cli.runner import run_drc
    from kicad_tools.export.reinforcement_clearance import validate_mask_registration_mm
    from kicad_tools.router.current_paths import resolve_current_path

    if upper_board is not None and (upper_board.exists() or upper_board.is_symlink()):
        raise ValueError(f"--upper-board {upper_board} already exists; choose a new file")
    if upper_board is not None and not upper_board.parent.is_dir():
        raise ValueError(
            f"--upper-board {upper_board}: directory {upper_board.parent} does not exist"
        )
    radius_mm = validate_mask_registration_mm(mask_registration_mm)
    _prepare_voltage_states(pcb_path, states, pairs, census_options.get("standard", "iec60664"))
    bound = upper_bound(manufacturer, order)
    # Routed-edge tolerance (Issue #10929): every `<board edge>` pair is also
    # screened against the contracted external profile, defaulting to the
    # regular CNC process unless the order or project.kct names another; an
    # order or project declaration alone is resolved and recorded too.  A
    # conductor-only screen with no declaration never consults the outline.
    edge_screened = any(BOARD_EDGE_LABEL in pair for pair in pairs)
    outline = None
    if edge_screened or any(name in bound for name in _ORDER_OUTLINE_FIELDS):
        outline = resolve_outline_uncertainty(
            bound["manufacturer"],
            order=bound,
            pcb_path=pcb_path,
            default_process="cnc_regular" if edge_screened else None,
        )
    if outline is not None:
        bound["outline"] = outline.to_dict()
    raw = pcb_path.read_bytes()
    rules = {
        path: path.read_bytes()
        for path in resolve_project_rules(pcb_path, project, allow_default=allow_default_rules)
    }
    source = raw.decode("utf-8")
    upper = widen_tracks(source, bound.get("plus_pct"), plus_mm=bound.get("plus_mm"))
    percent = Decimal(str(bound.get("plus_pct", 0)))
    extra_mm = Decimal(str(bound.get("plus_mm", 0)))
    declared = _declared_paths(pcb_path, source, bound["manufacturer"])
    reinforcement = _reinforcement_plan(pcb_path, source, bound["manufacturer"], declared)
    lower_stages = list(declared["lower"] if declared else [])
    if reinforcement is not None:
        lower_stages.extend(reinforcement["extra_lower"])
    declared_cases = (
        {name for name, *_ in declared["lower"]} | {"nominal", "upper"}
        if declared is not None
        else set()
    )
    reinforcement_lower_cases = (
        set(reinforcement["needed_lower_cases"]) if reinforcement is not None else set()
    )
    audit: dict[str, dict] = {}
    nominal_widths: dict[str, float] = {}
    proofs: dict[str, list[dict]] = {}
    plotted_films: dict[str, tuple[Path | None, str | None]] = {}
    reinforcement_backing: dict[str, Any] | None = None
    with tempfile.TemporaryDirectory(prefix="kct-finished-width-") as temp:
        base = Path(temp).resolve()
        with evidence_toolchain([base]) as tool:
            dru = next((path for path in rules if path.suffix == ".kicad_dru"), None)
            custom_rules: dict[str, Any] = {"status": "not_supplied"}
            if dru is not None:
                custom_rules = _verify_custom_rules(
                    base / "kct-dru-probe", dru, rules[dru], Path(tool.kicad_cli)
                )
            rejected = custom_rules.get("error")
            staged: list[tuple[str, str, dict[str, Any] | None, bool]] = [
                (name, artwork, {"tolerance": tolerance, "fallback": fallback}, False)
                for name, artwork, tolerance, fallback in lower_stages
            ]
            staged += [("nominal", source, None, True), ("upper", upper, None, True)]
            for name, artwork, lower_bound, native_drc in staged:
                stage = base / name / pcb_path.name
                stage.parent.mkdir()
                stage.write_bytes(artwork.encode("utf-8"))
                for rule_path, data in rules.items():
                    stage.with_suffix(rule_path.suffix).write_bytes(data)
                pcb = PCB.load(stage)
                entry: dict[str, Any] = {
                    "sha256": hashlib.sha256(artwork.encode()).hexdigest(),
                    "passed": True,
                }
                if native_drc:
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
                    if name == "nominal":
                        nominal_widths = {t.uuid: t.width for t in pcb.segments}
                    physical = _physical(
                        json.loads(native_path.read_bytes()),
                        pcb,
                        nominal_widths=nominal_widths if name == "upper" else None,
                        custom_rules_error=rejected,
                    )
                    voltages = voltage_states(
                        pcb,
                        pcb_path,
                        states,
                        pairs,
                        outline_uncertainty=outline,
                        **census_options,
                    )
                    copper_gap = _copper_gap(pcb, bound, name)
                    entry.update(
                        physical=physical,
                        states=voltages,
                        copper_gap=copper_gap,
                        passed=physical["passed"]
                        and all(r["gate_passed"] for r in voltages.values())
                        and not _gap_gate_failed(copper_gap),
                    )
                elif lower_bound is not None:
                    # Narrower copper opens no short or spacing that nominal
                    # or upper does not already report, so the lower geometry
                    # carries no native DRC or voltage census of its own.
                    entry["lower_bound"] = {
                        "tolerance": lower_bound["tolerance"].to_dict(),
                        "fallback": lower_bound["fallback"].to_dict()
                        if lower_bound["fallback"] is not None
                        else None,
                    }
                if declared is not None and name in declared_cases:
                    origin = tuple(getattr(pcb, "board_origin", None) or (0.0, 0.0))
                    proofs[name] = [
                        _proof_record(
                            resolve_current_path(
                                pcb, entry_spec["spec"], design_rules=declared["design_rules"]
                            ),
                            origin,
                        )
                        for entry_spec in declared["specs"]
                    ]
                if reinforcement is not None and reinforcement["runs"]:
                    if name == "nominal":
                        gerber_dir = stage.parent / "gerbers"
                        plot_err = _plot_gerbers(
                            stage,
                            gerber_dir,
                            ("F.Cu", "B.Cu", "F.Mask", "B.Mask"),
                            Path(tool.kicad_cli),
                        )
                        plotted_films[name] = (None if plot_err else gerber_dir, plot_err)
                    elif name in reinforcement_lower_cases:
                        gerber_dir = stage.parent / "gerbers"
                        plot_err = _plot_gerbers(
                            stage,
                            gerber_dir,
                            ("F.Cu", "B.Cu"),
                            Path(tool.kicad_cli),
                        )
                        plotted_films[name] = (None if plot_err else gerber_dir, plot_err)
                audit[name] = entry
                if name == "nominal":
                    nominal_pcb = pcb
                    widths = []
                    for kind, tracks in (("segment", pcb.segments), ("arc", pcb.arcs)):
                        for seg in tracks:
                            nominal = Decimal(str(seg.width))
                            row = {
                                "kind": kind,
                                "uuid": seg.uuid,
                                "net": seg.net_name,
                                "layer": seg.layer,
                                "nominal_mm": seg.width,
                                "upper_mm": float(_width_mm(nominal, percent, extra_mm)),
                            }
                            if lower_stages:
                                row["lower_mm"] = {
                                    case: float(_lower_width_mm(nominal, tolerance, fallback))
                                    for case, _, tolerance, fallback in lower_stages
                                }
                            widths.append(row)
            if reinforcement is not None:
                reinforcement_backing = _reinforcement_backing_receipt(
                    reinforcement, nominal_pcb, plotted_films, radius_mm
                )
    model: dict[str, Any] = {
        "varied": "Finished width of routed segments and arcs about their authored centerlines, rounded upward to 1 nm.",
        "fixed": "Pads, vias, copper graphics, saved zone fills and mask apertures retain their artwork geometry.",
        "physical_scope": "Copper shorts and spacing under KiCad project rules and exclusions. A staged .kicad_dru is screened only after KiCad's native rule engine is verified to load it; one KiCad discards fails the screen (custom_rules) instead of leaving the .kicad_pro rules to screen alone. Opens, mask bridges and native dangling-via observations are reported separately. The absence of a via warning alone does not establish a layer connection. Negative signed track gaps measure straight-track overlap. Each case's copper_gap block censuses the open slits on the unioned per-layer copper with check_physical_copper_gap, net-independent and including zone fills, scanned below scan_threshold_mm, the larger of the two order thresholds. artwork_gap measures the nominal artwork against min_artwork_gap_mm, the fabricator's submitted-artwork minimum, and gates the nominal case only. finished_gap_observed lists upper-case same-net gaps below that artwork minimum and never gates. finished_gap_requirement measures the upper geometry against min_finished_gap_mm, an independently confirmed minimum finished gap, and gates the upper case only. Both thresholds are order fields sharing the order's provenance; without them copper_gap is not_supplied.",
        "voltage_scope": "Selected conductor pairs in each declared state, using the creepage census surface and cross-face model.",
        "outside_scope": [
            "pad etch",
            "copper plating",
            "mask registration",
            "lower-width ampacity",
            "a finished-gap contract inferred from the submitted-artwork minimum",
        ],
    }
    if outline is not None:
        model["outline_scope"] = (
            "Each conductor-to-<board edge> row is measured twice: against the artwork "
            "Edge.Cuts (clearance_mm, creepage_mm, artwork_margin_mm, artwork_pass, witness) "
            "and, in contracted_perimeter, against the external Edge.Cuts profiles contracted "
            "inward by process.outline.inward_displacement_mm. That displacement is a recorded "
            "screening assumption (process.outline.displacement_assumption): the supplier's "
            "published overall-dimension tolerance taken wholly inward, or a documented "
            "copper-to-profile registration guarantee that supersedes it; the published figure "
            "itself is not a registration specification. Interior slots and cutouts stay at "
            "artwork geometry: they are neither contracted nor allowed to mask the contracted "
            "outer-perimeter spacing. Copper reaching past the contracted profile reports "
            "0.0 mm and unclosed linework fails closed. The row's pass and margin_mm require "
            "both measurements to clear their bounds."
        )
    receipt: dict[str, Any] = {
        "board": str(pcb_path),
        "process": bound,
        "kicad_version": tool.version,
        "rule_context_sha256": {
            str(path): hashlib.sha256(data).hexdigest() for path, data in rules.items()
        },
        "custom_rules": custom_rules,
        "model": model,
        "tracks": widths,
    }
    if declared is not None:
        paths = []
        differing = []
        for index, entry_spec in enumerate(declared["specs"]):
            spec = entry_spec["spec"]
            case = entry_spec["case"]
            geometries = {
                "lower": proofs[case][index] if case is not None else None,
                "nominal": proofs["nominal"][index],
                "upper": proofs["upper"][index],
            }
            present = {name: record for name, record in geometries.items() if record is not None}
            changed = _changed_aspects(present)
            paths.append(
                {
                    "name": spec.name,
                    "net": spec.net_name,
                    "source": spec.source.label(),
                    "sink": spec.sink.label(),
                    "trace_class": spec.trace_class,
                    "lower_case": case,
                    "tolerance": entry_spec["tolerance"].to_dict()
                    if entry_spec["tolerance"] is not None
                    else None,
                    "tolerance_source": entry_spec["source"],
                    "geometries": geometries,
                    "changed": changed,
                }
            )
            if changed:
                case_statuses = {}
                bounds: dict[str, dict[str, Any]] = {}
                for name, record in geometries.items():
                    case_name = case if name == "lower" and case is not None else name
                    case_statuses[case_name] = record["status"] if record is not None else None
                    if _differs_from_nominal(geometries, name):
                        audit[case_name]["passed"] = False
                        bounds[case_name] = _differing_bound(
                            name, entry_spec, audit[case_name].get("lower_bound"), bound
                        )
                statuses = ", ".join(
                    f"{name}: {status or 'not screened'}" for name, status in case_statuses.items()
                )
                differing.append(
                    {
                        "severity": "warning",
                        "path": spec.name,
                        "net": spec.net_name,
                        "changed": changed,
                        "geometries": case_statuses,
                        # Which bound each differing geometry was judged at, and
                        # the structured witness of every case that carries one,
                        # so a reader sees what broke the proof without opening
                        # the per-path records (Issue #11457).
                        "bounds": bounds,
                        "witnesses": {
                            (case if name == "lower" and case is not None else name): record[
                                "witness_detail"
                            ]
                            for name, record in geometries.items()
                            if record is not None and record["witness_detail"]
                        },
                        "message": (
                            f"Current path {spec.name!r} on net {spec.net_name!r}: its branch "
                            f"proof differs between finished-width geometries ({statuses}); "
                            "review the differing proofs -- " + _PROOF_NOTE
                        ),
                    }
                )
        rules_used = declared["design_rules"]
        receipt["current_paths"] = {
            "sidecar": str(declared["sidecar"]),
            "sidecar_sha256": hashlib.sha256(declared["sidecar"].read_bytes()).hexdigest(),
            "design_rules": {
                "layers": declared["layers"],
                "stack_resolution": declared["stack_resolution"],
                "copper_oz": rules_used.outer_copper_oz,
                "stackup_outer_oz": declared["stackup_outer_oz"],
                "stackup_inner_oz": declared["stackup_inner_oz"],
                "min_clearance_mm": rules_used.min_clearance_mm,
                "min_hole_to_hole_mm": rules_used.min_hole_to_hole_mm,
            },
            "scope": (
                "Each declared current path is re-resolved on the lower, nominal and upper "
                "geometries. Its proof is the status, reason, implicated tracks and branch "
                "proof; the witness locates an ambiguity but is not compared. 'ambiguous' "
                "means a single branch cannot be proved. 'unresolved' means either a physical "
                "open (no routed copper reaches a terminal, or no continuous copper path "
                "joins the endpoints) or a terminal that is physically bonded to routed "
                "copper but has no modeled current attachment: an unmodeled bond, not an open "
                "circuit and not a measured thermal capacity. Such a terminal attachment "
                "carries a structured witness (witness_detail, and witnesses in "
                "differing_proofs) naming the track, drill and signed barrel margin that "
                "broke the proof. "
                + _PROOF_NOTE
                + " A status that is the same on every geometry is reported here and gated "
                "by kct check; declaration problems are notes here and errors there."
            ),
            "notes": declared["notes"],
            "summary": {
                name: {
                    status: sum(record["status"] == status for record in records)
                    for status in ("resolved", "ambiguous", "unresolved")
                }
                for name, records in proofs.items()
            },
            "paths": paths,
        }
        receipt["differing_proofs"] = differing
        model["varied"] = (
            "Finished width of routed segments and arcs about their authored centerlines, "
            "rounded upward to 1 nm for the upper geometry and downward to 1 nm for the "
            "lower geometry, which is staged only to re-resolve declared current paths."
        )
        model["current_paths_scope"] = (
            "Declared current paths re-resolved on each geometry against the manufacturer "
            "profile's default design rules; native DRC and the voltage census run on nominal "
            "and upper only."
        )
        model["outside_scope"] = [
            "pad etch",
            "copper plating",
            "mask registration",
            "lower-width ampacity; the lower geometry re-resolves declared current paths only",
        ]
    if reinforcement_backing is not None:
        receipt["reinforcement_backing"] = reinforcement_backing
        model["reinforcement_backing_scope"] = reinforcement_backing["scope"]
        if declared is None and lower_stages:
            model["varied"] = (
                "Finished width of routed segments and arcs about their authored centerlines, "
                "rounded upward to 1 nm for the upper geometry and downward to 1 nm for the "
                "lower geometry staged to measure reinforcement strip backing."
            )
        elif declared is not None and lower_stages:
            model["varied"] = (
                "Finished width of routed segments and arcs about their authored centerlines, "
                "rounded upward to 1 nm for the upper geometry and downward to 1 nm for the "
                "lower geometry staged for declared current paths and reinforcement strip backing."
            )
        if radius_mm is not None:
            model["outside_scope"] = [
                (
                    "mask registration outside the supplied reinforcement strip-backing envelope"
                    if item == "mask registration"
                    else item
                )
                for item in model["outside_scope"]
            ]
    receipt["cases"] = audit
    receipt["passed"] = rejected is None and all(case["passed"] for case in audit.values())
    if upper_board is not None:
        # Publish complete bytes in one operation, preserving a racing writer or input alias.
        with tempfile.TemporaryDirectory(dir=upper_board.parent) as output_stage:
            artifact = Path(output_stage) / "upper.kicad_pcb"
            artifact.write_bytes(upper.encode("utf-8"))
            upper_board.hardlink_to(artifact)
    return receipt
