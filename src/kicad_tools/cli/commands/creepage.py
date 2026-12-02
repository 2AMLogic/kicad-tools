"""``kct creepage`` command handler (Issue #4327 phase 1, #4332 phase 2).

Measures per-pair surface-path (creepage) distance between an HV net group
and every other conductor / board edge, honoring milled Edge.Cuts slots, and
reports a **census** (all pairs + margin, not just violations) with clearance
(through-air) and creepage (over-surface) reported as distinct values.

The required threshold comes from one of two sources:

* ``--min`` -- the operator supplies the required creepage directly (phase 1).
* ``--standard`` -- the required creepage AND clearance are *derived* from an
  IEC 60664-1 / 62368-1 table for a ``(working voltage, pollution degree,
  material group)`` triple (phase 2, #4332).

When both are supplied the stricter (larger) creepage bound governs per pair.
Exit is non-zero iff any pair fails its governing creepage bound or (in
standard mode) its derived clearance bound.

.. warning::
   The derived values are an engineering aid, NOT a certification.  The
   governing standard and a qualified engineer are authoritative.
"""

from __future__ import annotations

import json
import sys
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover - typing only
    from collections.abc import Callable

    from kicad_tools.creepage.engine import CreepagePair, CreepageReport
    from kicad_tools.creepage.open_shunt import FaultCase
    from kicad_tools.creepage.package_leads import (
        AssemblyClearanceReport,
        PackageLeadDeclaration,
        PinPairClearance,
    )

# Distinct exit code for "could not classify any HV net on a board that looks
# like mains" (issue #4354).  Kept separate from 1 ("a measured pair failed its
# bound") so CI / agent gates can tell an unclassifiable-HV vacuity from a real
# creepage failure.
EXIT_HV_UNCLASSIFIED = 2


def run_creepage_command(args) -> int:
    """Handle the ``creepage`` command.  Returns the process exit code."""
    from kicad_tools._shapely import has_shapely
    from kicad_tools.creepage._json import unique_fields
    from kicad_tools.creepage.engine import (
        SELV_WORKING_VOLTAGE_V,
        BoardThicknessError,
        CreepageExceptionError,
        _project_outline_uncertainty,
        apply_census_waivers,
        board_net_key,
        compute_creepage_census,
        creepage_exceptions_from_dict,
        mains_suspect_nets,
        pair_bounds_from_dict,
        pair_bounds_unmapped_nets,
        resolve_hv_nets,
        resolve_outline_uncertainty,
        voltage_map_from_dict,
    )
    from kicad_tools.creepage.standards import (
        DEFAULT_INSULATION,
        DEFAULT_OVERVOLTAGE_CATEGORY,
        StandardLookupError,
        get_standard,
    )
    from kicad_tools.schema.pcb import PCB

    fmt = getattr(args, "format", "table") or "table"

    if not has_shapely():
        # Consistent with segment_copper_polygon returning None: fail loud.
        print(
            "Error: creepage analysis requires shapely (a core dependency); "
            "it is not importable in this environment.",
            file=sys.stderr,
        )
        return 1

    pcb_path = Path(args.pcb)
    if not pcb_path.exists():
        print(f"Error: PCB file not found: {pcb_path}", file=sys.stderr)
        return 1

    # --- Threshold-source resolution (phase 1 --min vs phase 2 --standard) ---
    min_arg = getattr(args, "min", None)
    min_mm = float(min_arg) if min_arg is not None else None
    standard_id = getattr(args, "standard", None)
    fault_file = getattr(args, "open_shunt_faults", None)
    if fault_file:
        if not standard_id or getattr(args, "pollution_degree", None) is None:
            return _fault_input_error(
                fmt, "--open-shunt-faults requires --standard and --pollution-degree"
            )
        if any(getattr(args, key, None) for key in ("voltage_map", "pairs", "pair_groups")):
            return _fault_input_error(
                fmt, "open-shunt polarities already declare their voltages and comparison nets"
            )

    if standard_id is None and min_mm is None:
        print(
            "Error: provide either --standard (with --working-voltage and "
            "--pollution-degree) or --min.",
            file=sys.stderr,
        )
        return 1

    pcb = PCB.load(pcb_path)
    net_class = getattr(args, "net_class", "HV") or "HV"
    from kicad_tools.creepage.pair_groups import load_group_pairs

    pairs = [(a, b) for a, b in (getattr(args, "pairs", None) or [])]
    for group_file in getattr(args, "pair_groups", None) or []:
        try:
            pairs.extend(load_group_pairs(Path(group_file)))
        except (OSError, ValueError) as exc:
            print(f"Error reading --pair-groups {group_file}: {exc}", file=sys.stderr)
            return 1
    selected_pairs = pairs or None

    # --- Optional per-net voltage map (#4371) --------------------------------
    # When supplied, the required creepage/clearance is derived PER PAIR from
    # |V_a - V_b| instead of a single global --working-voltage.  It requires a
    # --standard (the table is the only source of a derived requirement) but
    # makes --working-voltage optional (unmapped nets default to 0 V).
    voltage_map: dict | None = None
    pair_bounds: dict = {}
    edge_voltage = 0.0
    vmap_arg = getattr(args, "voltage_map", None)
    if vmap_arg:
        if standard_id is None:
            print(
                "Error: --voltage-map requires --standard (and --pollution-degree); "
                "the per-pair requirement is derived from an IEC table.",
                file=sys.stderr,
            )
            return 1
        vmap_path = Path(vmap_arg)
        if not vmap_path.exists():
            print(f"Error: voltage-map file not found: {vmap_path}", file=sys.stderr)
            return 1
        try:
            _vm_raw = json.loads(vmap_path.read_text())
            voltage_map, edge_voltage = voltage_map_from_dict(_vm_raw)
            if selected_pairs:
                key = board_net_key(pcb)
                pair_bounds = pair_bounds_from_dict(_vm_raw, net_key=key)
                unmapped = pair_bounds_unmapped_nets(pair_bounds, voltage_map, net_key=key)
            else:
                pair_bounds = pair_bounds_from_dict(_vm_raw)
                unmapped = pair_bounds_unmapped_nets(pair_bounds, voltage_map)
            for _n in unmapped:
                print(
                    f"Warning: _pair_bounds names net {_n!r} absent from the voltage map",
                    file=sys.stderr,
                )
        except json.JSONDecodeError as e:
            print(f"Error: parsing voltage-map JSON: {e}", file=sys.stderr)
            return 1
        except (TypeError, ValueError) as e:
            print(f"Error: invalid voltage-map structure: {e}", file=sys.stderr)
            return 1

    # Phase-2 derived requirements (None in phase-1 mode).
    required_creepage_mm: float | None = None
    required_clearance_mm: float | None = None
    creepage_prov: dict | None = None
    clearance_prov: dict | None = None
    standard_edition: str | None = None
    std = None
    working_voltage = getattr(args, "working_voltage", None)
    pollution_degree = getattr(args, "pollution_degree", None)
    material_group = getattr(args, "material_group", "IIIa")
    overvoltage_category = (
        getattr(args, "overvoltage_category", None) or DEFAULT_OVERVOLTAGE_CATEGORY
    )
    insulation = getattr(args, "insulation", None) or DEFAULT_INSULATION
    raw_rated_supply = getattr(args, "rated_supply_voltage", None)
    rated_supply_voltage = float(raw_rated_supply) if raw_rated_supply is not None else None
    raw_recurring_peak = getattr(args, "recurring_peak_voltage", None)
    recurring_peak_voltage = float(raw_recurring_peak) if raw_recurring_peak is not None else None
    if (
        rated_supply_voltage is not None or recurring_peak_voltage is not None
    ) and standard_id is None:
        print(
            "Error: --rated-supply-voltage and --recurring-peak-voltage require --standard.",
            file=sys.stderr,
        )
        return 1

    per_pair_voltage = voltage_map is not None or bool(fault_file)
    if standard_id is not None:
        if not per_pair_voltage:
            # Single-voltage mode: preserve the exact phase-2 requirement/message.
            if working_voltage is None or pollution_degree is None:
                print(
                    "Error: --standard requires both --working-voltage and --pollution-degree.",
                    file=sys.stderr,
                )
                return 1
        else:
            # Per-net voltage mode (#4371): --working-voltage is optional (each
            # pair keys on its own |ΔV|), but --pollution-degree is still needed.
            if pollution_degree is None:
                print(
                    "Error: --standard (with --voltage-map) requires --pollution-degree.",
                    file=sys.stderr,
                )
                return 1
        try:
            std = get_standard(standard_id)
            standard_edition = std.edition
            if not per_pair_voltage:
                # Single-voltage mode: derive the one global requirement up front.
                # (working_voltage / pollution_degree were validated non-None above.)
                assert working_voltage is not None and pollution_degree is not None
                required_creepage_mm, creepage_prov = std.required_creepage(
                    float(working_voltage), int(pollution_degree), material_group, insulation
                )
                # Clearance = max(F.2 at the F.1 rated impulse voltage, F.8 at
                # the steady-state peak, PD floor) -- issue #7057.
                required_clearance_mm, clearance_prov = std.required_clearance(
                    float(working_voltage),
                    int(pollution_degree),
                    overvoltage_category,
                    insulation,
                    rated_supply_rms=rated_supply_voltage,
                    peak_voltage=recurring_peak_voltage,
                )
        except StandardLookupError as e:
            # Safety-critical: fail LOUD, never emit a guessed number.
            print(f"Error: standard-table lookup failed: {e}", file=sys.stderr)
            return 1

    # Load the optional net-class map sidecar via the canonical loader
    # (issue #4683): passing the board path resolves layer-name tokens like
    # "B.Cu" against the board's ACTUAL copper count, exactly as `kct route`
    # does -- one sidecar must be valid for every consumer.
    net_class_map = None
    # Mains-NAMED nets the map declares not mains/HV (issue #8278), exactly as
    # ``kct audit`` reads them: they exempt only the name-based vacuity guard
    # below, are always disclosed, and a malformed block is an error.
    declared_non_hv: dict[str, str] = {}
    ncm_arg = getattr(args, "net_class_map", None)
    if ncm_arg:
        from kicad_tools.creepage.engine import non_hv_nets_from_path
        from kicad_tools.router.rules import net_class_map_from_path

        ncm_path = Path(ncm_arg)
        if not ncm_path.exists():
            print(f"Error: net-class-map file not found: {ncm_path}", file=sys.stderr)
            return 1
        try:
            net_class_map = net_class_map_from_path(ncm_path, pcb_path=pcb_path)
            declared_non_hv = non_hv_nets_from_path(ncm_path)
        except json.JSONDecodeError as e:
            print(f"Error: parsing net-class-map JSON: {e}", file=sys.stderr)
            return 1
        except (TypeError, ValueError) as e:
            print(f"Error: invalid net-class-map structure: {e}", file=sys.stderr)
            return 1

    # --- Scoped per-pad-pair exceptions (#10317) -----------------------------
    # An explicitly supplied JSON file of reviewed, component-bound waivers.
    # Structural validation happens here; board validation (the selector
    # resolves, the two pads sit on two different nets) happens inside the
    # census and fails the run loudly -- an invalid or ambiguous selector can
    # never waive a finding.
    exceptions = None
    exc_arg = getattr(args, "exceptions", None)
    if exc_arg:
        exc_path = Path(exc_arg)
        if not exc_path.exists():
            print(f"Error: creepage-exceptions file not found: {exc_path}", file=sys.stderr)
            return 1
        try:
            data = json.loads(exc_path.read_text(), object_pairs_hook=unique_fields)
            exceptions = creepage_exceptions_from_dict(data)
        except json.JSONDecodeError as e:
            print(f"Error: parsing creepage-exceptions JSON: {e}", file=sys.stderr)
            return 1
        except (TypeError, ValueError) as e:
            print(f"Error: invalid creepage-exceptions structure: {e}", file=sys.stderr)
            return 1

    # --- Assembly package-lead air clearance (Issue #11438) -------------------
    # Opt-in: --assembly-clearance, --package-leads PATH, or the board's own
    # <board>.package-leads.json sidecar (which activates it on its own).  The
    # declaration is validated structurally here; its selectors (footprint,
    # pad, STEP solid) are checked against the board and the model below, and
    # a declaration that cannot be honoured exactly as written fails the run.
    declarations: list[PackageLeadDeclaration] | None = None
    assembly_active = bool(getattr(args, "assembly_clearance", False))
    leads_arg = getattr(args, "package_leads", None)
    if fault_file and (assembly_active or leads_arg):
        return _fault_input_error(
            fmt,
            "--open-shunt-faults measures copper per fault case and does not evaluate "
            "--assembly-clearance / --package-leads",
        )
    if leads_arg:
        from kicad_tools.creepage.package_leads import package_leads_from_dict

        leads_path = Path(leads_arg)
        if not leads_path.exists():
            print(f"Error: package-leads file not found: {leads_path}", file=sys.stderr)
            return 1
        try:
            _pl_raw = json.loads(leads_path.read_text(), object_pairs_hook=unique_fields)
            declarations = package_leads_from_dict(_pl_raw, source=leads_path.name)
        except json.JSONDecodeError as e:
            print(f"Error: parsing package-leads JSON: {e}", file=sys.stderr)
            return 1
        except (TypeError, ValueError) as e:
            print(f"Error: invalid package-lead declaration: {e}", file=sys.stderr)
            return 1
        assembly_active = True
    else:
        from kicad_tools.creepage.package_leads import (
            PackageLeadDeclarationError,
            read_package_leads_sidecar,
        )

        try:
            declarations = read_package_leads_sidecar(pcb_path)
        except PackageLeadDeclarationError as e:
            print(f"Error: invalid package-lead declaration: {e}", file=sys.stderr)
            return 1
        if declarations is not None:
            if fault_file:
                print(
                    "Warning: package-lead sidecar present, but --open-shunt-faults does "
                    "not evaluate assembly clearance; the leads were not screened.",
                    file=sys.stderr,
                )
            else:
                assembly_active = True

    # Voltage-derived census membership (issue #4401): when a voltage map is
    # supplied, a high-|V| net whose routing class is not HV must still enter
    # the census.  Gate the union on the map's presence so the no-map path is
    # byte-identical to before.
    # Selected-pair diagnostic (#10342): the requested pairs replace HV
    # classification entirely, so no class/threshold selection is made.
    hv_nets = (
        {}
        if selected_pairs is not None or fault_file
        else resolve_hv_nets(
            pcb,
            net_class,
            net_class_map,
            voltage_map=voltage_map,
            edge_voltage=edge_voltage,
            census_threshold=(
                getattr(args, "census_threshold", 30.0) if voltage_map is not None else None
            ),
        )
    )
    # Attach-zone waiver (#8028): zones come from the SAME builder the router's
    # #4506 exemption uses, so search, route gate and census agree on geometry.
    attach_zones = None
    if getattr(args, "waive_attach_zone", False):
        from kicad_tools.router.pairwise_clearance import build_attach_zones

        attach_zones = build_attach_zones(pcb.footprints)
    # --- Routed-edge tolerance (Issue #10929) -------------------------------
    # The contracted-perimeter screen is active only when --outline-process is
    # passed or project.kct declares an outline process or a registration
    # guarantee; an artwork-only census is unchanged, and target_fab alone
    # never activates it.  The fab profile is the explicit --mfr, else the
    # project's target_fab, else jlcpcb.
    outline = None
    process_arg = getattr(args, "outline_process", None)
    try:
        project = _project_outline_uncertainty(pcb_path) or {}
        project_declares_outline = any(
            project.get(key) is not None
            for key in ("outline_process", "copper_to_profile_registration_mm")
        )
        if process_arg or project_declares_outline:
            manufacturer = getattr(args, "mfr", None) or project.get("target_fab") or "jlcpcb"
            outline = resolve_outline_uncertainty(
                manufacturer, process=process_arg, project=project, default_process="cnc_regular"
            )
    except ValueError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    try:
        census = partial(
            compute_creepage_census,
            pcb,
            hv_nets,
            min_mm,
            net_class=net_class,
            board=str(pcb_path),
            order_thickness_mm=getattr(args, "order_thickness_mm", None),
            project_board=getattr(args, "project_board", None) or pcb_path,
            # In map mode the requirement varies per pair, so the report-level
            # scalar requirement / working voltage are null (per-pair).
            required_creepage_mm=required_creepage_mm,
            required_clearance_mm=required_clearance_mm,
            standard=standard_id,
            standard_edition=standard_edition,
            working_voltage=None if per_pair_voltage else working_voltage,
            pollution_degree=pollution_degree,
            material_group=material_group if standard_id is not None else None,
            creepage_provenance=creepage_prov,
            clearance_provenance=clearance_prov,
            voltage_map=voltage_map,
            standard_obj=std if per_pair_voltage else None,
            edge_voltage=edge_voltage,
            overvoltage_category=overvoltage_category,
            insulation=insulation,
            rated_supply_voltage=rated_supply_voltage,
            recurring_peak_voltage=recurring_peak_voltage,
            attach_zones=attach_zones,
            pair_bounds=pair_bounds or None,
            exceptions=exceptions,
            selected_pairs=selected_pairs,
            outline_uncertainty=outline,
        )
        if fault_file:
            return _run_open_shunt_faults(Path(fault_file), pcb, args, fmt, census)
        report = census()
    except BoardThicknessError as e:
        if fmt == "json":
            error = {"error": str(e), "passed": False, "gate_passed": False}
            if e.declarations_mm:
                error["board_thickness_source"] = "unresolved"
                error["board_thickness_declarations_mm"] = e.declarations_mm
            print(json.dumps(error, indent=2))
        else:
            print(f"Error: {e}", file=sys.stderr)
        return 1
    except CreepageExceptionError as e:
        # A scoped exception whose selector does not resolve on the board
        # (#10317): fail loud, waive nothing.
        print(f"Error: invalid creepage exception: {e}", file=sys.stderr)
        return 1
    except StandardLookupError as e:
        # A per-pair |ΔV| out of the table's range (map mode): fail LOUD, never
        # silently pass a safety-critical audit.
        print(f"Error: standard-table lookup failed: {e}", file=sys.stderr)
        return 1

    # Same-footprint (#4403) / attach-zone (#8028) waivers: shared with
    # ``kct readiness`` so both gates mark waivers identically.  Standalone-CLI
    # opt-in only -- never touches report.passed, so the ``kct audit`` gate
    # (which keys off the raw, un-waived result) is unaffected.
    apply_census_waivers(
        report, waive_same_footprint=bool(getattr(args, "waive_same_footprint", False))
    )

    # Assembly package-lead screen (Issue #11438): a separate result keyed off
    # the audited net pairs.  It never edits ``pairs``; an assessed pin pair
    # below its clearance fails ``passed`` and ``gate_passed`` through the
    # report, while ``board_passed`` keeps the copper verdict on its own.
    if assembly_active:
        from kicad_tools.creepage.package_leads import (
            PackageLeadDeclarationError,
            evaluate_assembly_clearance,
        )

        try:
            report.assembly_clearance = evaluate_assembly_clearance(
                pcb, pcb_path, report, declarations or []
            )
        except PackageLeadDeclarationError as e:
            # A selector that names no footprint, pad or STEP solid can never
            # be honoured: fail loud, screen nothing.
            print(f"Error: invalid package-lead declaration: {e}", file=sys.stderr)
            return 1

    # Scoped exceptions that matched no census row (#10317): their net pair was
    # not audited, so they waived nothing -- surface that loudly so a typo in
    # the exception file (or a changed net-class selection) cannot silently
    # pass a board the operator believes is waived.
    for desc in report.exceptions_unused or []:
        print(f"Warning: creepage exception matched no census row: {desc}", file=sys.stderr)

    # Vacuity guard (issue #4354): a census that resolves ZERO HV nets is only
    # legitimately "nothing to audit" on a genuinely low-voltage board.  When
    # the board carries mains-named copper OR a mains-level working voltage was
    # supplied, an empty HV group means the HV path was never evaluated -- a
    # safety-gate FALSE PASS.  Fire loud and exit non-zero (distinct code) so
    # this is never mistaken for a clean board.
    mains_suspects: list[str] = []
    guard_triggered = False
    if not report.has_hv_nets and not report.is_selected_diagnostic:
        from kicad_tools.creepage.engine import _norm_net_key

        declared = {_norm_net_key(k): v for k, v in declared_non_hv.items()}
        exempt = {}
        for name in mains_suspect_nets(pcb):
            if _norm_net_key(name) in declared:
                exempt[name] = declared[_norm_net_key(name)]
            else:
                mains_suspects.append(name)
        if exempt:
            print(
                "Note: mains-named net(s) declared non-HV by the net-class map: "
                + "; ".join(f"{k} ({v})" for k, v in sorted(exempt.items())),
                file=sys.stderr,
            )
        high_working_voltage = (
            working_voltage is not None and float(working_voltage) >= SELV_WORKING_VOLTAGE_V
        )
        guard_triggered = bool(mains_suspects) or high_working_voltage

    show_witness = bool(getattr(args, "witness", False))
    if fmt == "json":
        print(json.dumps(report.to_dict(), indent=2))
    elif report.is_selected_diagnostic:
        _render_table_selected(report, show_witness=show_witness)
    elif report.uses_standard:
        _render_table_standard(report, guard_triggered=guard_triggered, show_witness=show_witness)
    else:
        _render_table(report, guard_triggered=guard_triggered, show_witness=show_witness)

    if fmt != "json" and report.board_thickness_mm is not None:
        print(
            f"Cross-face board thickness: {report.board_thickness_mm:g} mm ({report.board_thickness_source})"
        )
        if report.board_thickness_declarations_mm:
            cad = report.board_thickness_declarations_mm
            print(f"PCB declarations: header {cad['general']:g} mm, stackup {cad['stackup']:g} mm.")

    if fmt != "json" and report.assembly_clearance is not None:
        _print_assembly_clearance(report, show_witness=show_witness)

    if guard_triggered:
        _warn_hv_unclassified(report, mains_suspects, working_voltage)
        return EXIT_HV_UNCLASSIFIED

    # Non-zero exit iff any NON-waived pair fails its governing bound(s) (#4403).
    # ``gate_passed`` == ``passed`` unless --waive-same-footprint was supplied, so
    # the default exit behavior is unchanged.  An empty census on a genuinely
    # low-voltage board (no mains names, no HV working voltage) is a clean exit 0.
    return 0 if report.gate_passed else 1


def _fault_input_error(fmt: str, message: str) -> int:
    if fmt == "json":
        print(json.dumps({"error": message, "passed": False, "gate_passed": False}, indent=2))
    else:
        print(f"Error: {message}", file=sys.stderr)
    return 1


def _measure_fault_case(
    case: FaultCase, census: Callable[..., CreepageReport]
) -> CreepageReport | None:
    from kicad_tools.creepage.standards import StandardLookupError

    if not case.pairs:
        return None
    measure = partial(census, voltage_map=case.voltage_map, edge_voltage=case.edge_voltage)
    try:
        return measure(selected_pairs=case.pairs)
    except StandardLookupError:
        # An out-of-table voltage for one peer must not erase the other requested measurements.
        valid = []
        for pair in dict.fromkeys(case.pairs):
            try:
                measure(selected_pairs=[pair])
            except StandardLookupError as exc:
                case.unresolved_comparisons.append({"nets": list(pair), "reason": str(exc)})
            else:
                valid.append(pair)
        return measure(selected_pairs=valid) if valid else None


def _run_open_shunt_faults(path, pcb, args, fmt, census) -> int:
    from kicad_tools.creepage.engine import apply_census_waivers
    from kicad_tools.creepage.open_shunt import load_fault_cases

    try:
        schematic, cases = load_fault_cases(path, pcb)
    except (OSError, TypeError, ValueError) as exc:
        return _fault_input_error(fmt, f"Reading open-shunt declaration {path}: {exc}")

    results = []
    for case in cases:
        report = _measure_fault_case(case, census)
        if report is not None:
            apply_census_waivers(
                report, waive_same_footprint=bool(getattr(args, "waive_same_footprint", False))
            )
        unresolved = [term for term in case.terminals if term["reason"] is not None]
        complete = (
            not unresolved
            and not case.unresolved_comparisons
            and report is not None
            and not report.unresolved_pairs
        )
        results.append(
            {
                "ref": case.reference,
                "polarity": case.polarity,
                "coverage": "complete" if complete else "incomplete",
                "fault_voltage_v": {"min": case.fault_voltage.lo, "max": case.fault_voltage.hi},
                "comparison_voltages_v": {
                    net: {"min": voltage.lo, "max": voltage.hi}
                    for net, voltage in case.comparison_voltages.items()
                },
                "terminals": case.terminals,
                "unresolved_terminals": unresolved,
                "unresolved_comparisons": case.unresolved_comparisons
                + (report.unresolved_pairs if report else []),
                "census": report.to_dict() if report is not None else None,
                "passed": bool(complete and report and report.passed),
                "gate_passed": bool(complete and report and report.gate_passed),
            }
        )
        if fmt != "json":
            print(
                f"{case.reference} open element — {case.polarity} ({case.fault_voltage.lo:g} to {case.fault_voltage.hi:g} V)"
            )
            for term in case.terminals:
                print(f"  {term['role']} pin {term['pin']}: {term['reason'] or term['board_net']}")
            for missing in case.unresolved_comparisons:
                print(f"  {missing.get('nets', missing.get('net'))}: {missing['reason']}")
            if report is not None:
                _render_table_selected(report, show_witness=True)
            row = results[-1]
            print(
                f"Fault case {case.polarity} coverage {row['coverage']}, gate {'PASS' if row['gate_passed'] else 'FAIL'}"
            )

    passed = all(row["gate_passed"] for row in results)
    if fmt == "json":
        print(
            json.dumps(
                {
                    "board": str(args.pcb),
                    "schematic": str(schematic),
                    "fault_cases": results,
                    "passed": all(row["passed"] for row in results),
                    "gate_passed": passed,
                },
                indent=2,
            )
        )
    return 0 if passed else 1


def _warn_hv_unclassified(
    report: CreepageReport,
    mains_suspects: list[str],
    working_voltage: float | None,
) -> None:
    """Loud stderr warning when the HV group is empty on a mains-looking board."""
    from kicad_tools.creepage.engine import SELV_WORKING_VOLTAGE_V

    print(
        "WARNING: creepage resolved 0 HV nets, but this board looks like a "
        "mains/HV design -- the HV insulation path was NOT evaluated.",
        file=sys.stderr,
    )
    if mains_suspects:
        shown = ", ".join(mains_suspects[:12])
        more = "" if len(mains_suspects) <= 12 else f" (+{len(mains_suspects) - 12} more)"
        print(f"  Mains/HV-suspect nets on the board: {shown}{more}", file=sys.stderr)
    if working_voltage is not None and float(working_voltage) >= SELV_WORKING_VOLTAGE_V:
        print(
            f"  Working voltage {float(working_voltage):g} V is at/above the "
            f"{SELV_WORKING_VOLTAGE_V:g} V SELV boundary -- an HV path is implied.",
            file=sys.stderr,
        )
    print(
        f"  None of these nets were classified as '{report.net_class}'.  Supply "
        "--net-class-map (mapping the mains nets to the HV class) or --net-class "
        "so the census can actually audit them.",
        file=sys.stderr,
    )
    print(
        f"  Exiting {EXIT_HV_UNCLASSIFIED} (HV-unclassified) rather than 0 to "
        "avoid a safety-gate false pass.",
        file=sys.stderr,
    )


def _result_token(p: CreepagePair) -> str:
    """Per-row result token: FAIL whenever the row still gates, else PASS/WAIVED.

    A row fails the gate when any un-waived metric fails (#10317) -- including
    a partially waived pad pair (creepage waived, air clearance failing).  A
    row whose every failure is covered (broad waiver, attach-zone residual or
    a scoped exception) shows WAIVED; the raw failure stays visible in JSON.
    """
    if not p.gate_row_passed:
        return "FAIL"
    return "PASS" if p.passed else "WAIVED"


def _rel_token(p: CreepagePair) -> str:
    """Compact footprint-relationship token for the census tables (#4403).

    A #10317 per-pad-pair row carries the reviewed identity instead of the
    bare marker: ``R1.1-2`` names the component and its pad pair.
    """
    if p.relationship == "attach_zone":
        return "attach-zn"
    if p.relationship == "same_footprint" and p.pad_numbers is not None:
        return f"{p.footprint_ref}.{p.pad_numbers[0]}-{p.pad_numbers[1]}"
    return "same-ftpt" if p.relationship == "same_footprint" else "board"


def _print_reviewed_exceptions(report: CreepageReport) -> None:
    for p in report.pairs:
        for metric, reason in sorted(p.exception_waivers.items()):
            print(
                f"Reviewed exception: {p.footprint_ref} pads "
                f"{(p.pad_numbers or ('?', '?'))[0]}-{(p.pad_numbers or ('?', '?'))[1]} "
                f"({p.net_a} vs {p.net_b}) {metric} waived -- {reason}"
            )


def _print_gate_summary(report: CreepageReport, unit_desc: str) -> None:
    """Print the pass/fail summary, honoring same-footprint waivers (#4403).

    Silence is a false-pass, so the waived list is always surfaced.  When a
    waiver is active the GATE result (``report.gate_passed``) is reported; the
    raw ``report.passed`` still counts every pair (and still drives ``kct
    audit``).
    """
    total = len(report.pairs)
    gate_failures = [p for p in report.pairs if not p.gate_row_passed]
    same_fp = [p for p in report.pairs if p.relationship == "same_footprint"]
    scoped = any(p.exception_waivers for p in report.pairs)

    # Issue #8277: an ``attach-zn`` row is waived only when the copper OUTSIDE
    # the zone still clears; say why one that is not waived still gates.
    for p in report.pairs:
        if p.relationship == "attach_zone" and not p.residual_passed:
            where = ""
            if p.residual_witness_mm is not None:
                where = f" at ({p.residual_witness_mm[0]:.3f}, {p.residual_witness_mm[1]:.3f})"
            print(
                f"NOTE: {p.net_a} vs {p.net_b} is attach-zn but NOT waived: copper outside "
                f"the attach zone is only {p.residual_creepage_mm:.3f} mm apart{where} "
                f"(layer {p.residual_layer})."
            )

    # Reviewed per-pad-pair exceptions (#10317): name the component, the pads,
    # the waived metric and the reason right above the verdict so the waiver is
    # auditable from the table alone.
    _print_reviewed_exceptions(report)

    if scoped or any(p.waived for p in report.pairs):
        waived_count = report.gate_waived_count
        waived_note = (
            "(same-footprint / attach-zone -- qualify at the component, not the layout)"
            if not scoped
            else "(same-footprint / attach-zone / reviewed exceptions -- see above)"
        )
        if gate_failures:
            print(
                f"FAIL (gate): {len(gate_failures)}/{total} board pair(s) fail "
                f"{unit_desc}; {waived_count} pair(s) WAIVED {waived_note}."
            )
        else:
            print(
                f"PASS (gate): {total - waived_count}/{total} pair(s) clear "
                f"{unit_desc}; {waived_count} pair(s) WAIVED {waived_note}."
            )
        return

    failures = [p for p in report.pairs if not p.passed]
    if failures:
        line = f"FAIL: {len(failures)}/{total} pair(s) fail {unit_desc}."
    else:
        line = f"PASS: all {total} pair(s) clear {unit_desc}."
    if same_fp:
        line += (
            f"  ({len(same_fp)} same-footprint pair(s) present -- re-run with "
            "--waive-same-footprint to exclude component-internal spacing from the gate.)"
        )
    print(line)


def _witness_cell(p: CreepagePair) -> str:
    """``x,y item_a -> item_b`` (plus edge boundary attribution) for ``--witness`` (#8301, #10966)."""
    w = p.witness
    if not w:
        return "-"
    x, y = w["point_a_mm"]
    cell = f"{x:.3f},{y:.3f} {w['item_a']} -> {w['item_b']}"
    if "edge_boundary" in w:
        label = w["edge_boundary"].replace("_", " ")
        if "edge_contour_id" in w:
            label += f" {w['edge_contour_id']}"
        if "edge_boundary_note" in w:
            cell += f" ({label}: {w['edge_boundary_note']})"
        else:
            cell += f" ({label})"
        bx, by = w["point_b_mm"]
        cell += f" [edge point {bx:.3f},{by:.3f}]"
    if "external_perimeter_clearance_mm" in w:
        cell += f", external perimeter {w['external_perimeter_clearance_mm']:.3f} mm"
        if "external_perimeter_point_a_mm" in w and "external_perimeter_point_b_mm" in w:
            ax, ay = w["external_perimeter_point_a_mm"]
            bx, by = w["external_perimeter_point_b_mm"]
            cell += f" [{ax:.3f},{ay:.3f} -> {bx:.3f},{by:.3f}]"
    if p.outer_face_copper_gaps is not None:
        cell += " (internal witness)"
    return cell


def _outline_banner(report: CreepageReport) -> str:
    """The resolved edge-position uncertainty, named by its three concepts (#10929)."""
    if report.outline_uncertainty is None:
        return ""
    return f"Edge-position uncertainty: {report.outline_uncertainty.describe()}"


def _print_outline_banner(report: CreepageReport) -> None:
    if report.outline_uncertainty is not None:
        print(_outline_banner(report))


def _print_clearance_overrides(report: CreepageReport) -> None:
    parts: list[str] = []
    if report.rated_supply_voltage is not None:
        parts.append(f"rated supply = {report.rated_supply_voltage:g} V RMS")
    if report.recurring_peak_voltage is not None:
        parts.append(f"recurring peak = {report.recurring_peak_voltage:g} V peak")
    if parts:
        print(f"Clearance voltage basis: {', '.join(parts)}")


def _contracted_line(p: CreepagePair) -> str:
    """The contracted-perimeter verdict printed under a screened edge row (#10929)."""
    block = p.contracted_perimeter
    assert block is not None
    line = (
        f"    contracted perimeter: {block['creepage_mm']:.3f} mm creepage, "
        f"{block['clearance_mm']:.3f} mm clearance, margin {block['margin_mm']:+.3f} mm, "
        f"{'PASS' if block['pass'] else 'FAIL'}; "
        f"artwork {p.creepage_mm:.3f} mm {'PASS' if p.artwork_passed else 'FAIL'}"
    )
    witness = block.get("witness")
    if witness:
        ax, ay = witness["point_a_mm"]
        bx, by = witness["point_b_mm"]
        line += (
            f"; witness ({ax:.3f},{ay:.3f}) {witness['item_a']} -> "
            f"({bx:.3f},{by:.3f}) {witness['item_b']}"
        )
    if block.get("note"):
        line += f" ({block['note']})"
    return line


def _print_contracted_line(p: CreepagePair) -> None:
    if p.contracted_perimeter is not None:
        print(_contracted_line(p))


def _outer_face_lines(p: CreepagePair) -> list[str]:
    """Indented lines printed under an inner-layer binding row (#10984 AC2/AC3/AC6)."""
    gaps = p.outer_face_copper_gaps
    if gaps is None:
        return []
    lines = ["    outer-face direct copper gaps (net-wide, same-face):"]
    for face, gap in gaps.items():
        if "direct_gap_mm" in gap:
            lines.append(
                f"      {face}: {gap['direct_gap_mm']:.4f} mm {gap['item_a']} -> {gap['item_b']}"
            )
        else:
            lines.append(f"      {face}: {gap.get('status', 'no common pair')}")
    lines.append(
        "      (geometric direct distances; not a surface path around a slot, not a "
        "through-air path around a sidewall, not a solid-insulation qualification)"
    )
    return lines


def _assembly_detail(row: PinPairClearance, show_witness: bool) -> str:
    """The per-row tail: the witness solids, or why a termination is unassessed."""
    if row.status == "unassessed":
        return f"{row.reason}: {row.detail}" if row.detail else str(row.reason)
    detail = f"{row.solid_a} -> {row.solid_b}"
    if show_witness and row.point_a_mm is not None and row.point_b_mm is not None:
        detail += (
            f"  [{row.point_a_mm[0]:.3f},{row.point_a_mm[1]:.3f},{row.point_a_mm[2]:.3f}"
            f" -> {row.point_b_mm[0]:.3f},{row.point_b_mm[1]:.3f},{row.point_b_mm[2]:.3f}]"
        )
    return detail


def _print_assembly_clearance(report: CreepageReport, *, show_witness: bool = False) -> None:
    """Print the separate assembly lead-clearance result (Issue #11438).

    The PCB verdict above is the board's; this block is the component
    terminations'.  An unassessed row is printed as such -- never as a pass.
    """
    from kicad_tools.creepage.package_leads import ASSEMBLY_CLEARANCE_NOTICE

    assembly: AssemblyClearanceReport | None = report.assembly_clearance
    assert assembly is not None
    print()
    print("Assembly clearance  (exposed package leads, through-air)")
    print(f"NOTE: {ASSEMBLY_CLEARANCE_NOTICE}")
    print(
        f"Board copper: {'PASS' if report.board_passed else 'FAIL'}  |  "
        f"Assembly: {assembly.status.upper()}  "
        f"({assembly.failing_count} failing, {assembly.assessed_count} assessed, "
        f"{assembly.unassessed_count} unassessed of {len(assembly.pin_pairs)} pin pair(s))"
    )
    if not assembly.pin_pairs:
        print("No component pin pair bridges an audited net pair.")
        return
    print()
    header = (
        f"{'Footprint':<10} {'Pins':<9} {'Net A':<14} {'Net B':<14} "
        f"{'ReqClr':>7} {'Air':>7} {'Margin':>8} {'Basis':>10} {'Result':>10}"
    )
    header += "  Detail"
    print(header)
    print("-" * len(header))
    for row in assembly.pin_pairs:
        model = row.model or {}
        air = f"{row.air_clearance_mm:7.3f}" if row.air_clearance_mm is not None else f"{'-':>7}"
        margin = f"{row.margin_mm:8.3f}" if row.margin_mm is not None else f"{'-':>8}"
        print(
            f"{row.footprint:<10} {'-'.join(row.pin_pair):<9} {row.nets[0]:<14} {row.nets[1]:<14} "
            f"{row.applicable_clearance_mm:7.3f} {air} {margin} "
            f"{(model.get('geometry_basis') or '-'):>10} {row.status.upper():>10}"
            f"  {_assembly_detail(row, show_witness)}"
        )
    print()
    _print_assembly_models(assembly)
    if assembly.failing_count:
        print(
            f"FAIL: {assembly.failing_count} assessed package pin pair(s) fall below their "
            "clearance (ReqClr); the board copper verdict above stands on its own."
        )
    elif assembly.unassessed_count:
        print(
            f"UNASSESSED: {assembly.unassessed_count} package pin pair(s) could not be measured "
            "(see the reason on each row); none failed, but an unassessed termination is not a pass."
        )
    else:
        print(
            f"PASS: all {assembly.assessed_count} assessed package pin pair(s) clear their clearance."
        )


def _print_assembly_models(assembly: AssemblyClearanceReport) -> None:
    """One line per distinct model the rows were measured on."""
    seen: list[tuple[str, str]] = []
    for row in assembly.pin_pairs:
        model = row.model or {}
        key = (str(model.get("path", "")), str(model.get("sha256", "")))
        if model and key not in seen:
            seen.append(key)
            print(
                f"Model: {model.get('path')}  sha256 {str(model.get('sha256'))[:16]}  "
                f"{model.get('geometry_basis')}"
                + (f"  ({model.get('description')})" if model.get("description") else "")
                + (f"  [{model.get('source')}]" if model.get("source") else "")
            )


def _render_table_selected(report: CreepageReport, *, show_witness: bool = False) -> None:
    """Print the limited selected-pair diagnostic table (#10342)."""
    from kicad_tools.creepage.engine import SELECTED_PAIR_NOTICE
    from kicad_tools.creepage.standards import DISCLAIMER

    print("*** LIMITED DIAGNOSTIC -- SELECTED NET PAIRS ONLY ***")
    print(SELECTED_PAIR_NOTICE)
    print(f"Board: {report.board}")
    if report.uses_standard:
        print(
            f"Standard: {report.standard} {report.standard_edition}  |  "
            f"Pollution degree: {report.pollution_degree}  |  "
            f"Material group: {report.material_group}  |  Insulation: {report.insulation}"
        )
        if report.uses_voltage_map:
            print("Voltage source: per-pair |dV| (voltage-map, selected endpoints only)")
        elif report.working_voltage is not None:
            print(f"Working voltage: {report.working_voltage:g} V")
        _print_clearance_overrides(report)
        print(f"NOTE: {DISCLAIMER}")
    if report.min_mm is not None:
        print(f"Manual minimum creepage (--min): {report.min_mm:.3f} mm")
    requested = ", ".join(f"{a}--{b}" for a, b in (report.selected_pairs or []))
    print(f"Requested pairs ({len(report.selected_pairs or [])}): {requested}")
    _print_outline_banner(report)
    print()

    if report.pairs:
        header = (
            f"{'Net A':<14} {'Net B':<14} {'Layer':<11} {'Clnce':>8} {'ReqCl':>8} "
            f"{'Creep':>8} {'ReqCr':>8} {'Margin':>8} {'dV':>8} {'Govern':>8} {'Rel':>10} {'Result':>7}"
        )
        if show_witness:
            header += "  Witness (A point, A item -> B item)"
        print(header)
        print("-" * len(header))
        for p in report.pairs:
            req_cl = (
                f"{p.required_clearance_mm:.3f}" if p.required_clearance_mm is not None else "-"
            )
            req_cr = f"{p.required_creepage_mm:.3f}" if p.required_creepage_mm is not None else "-"
            dv = f"{p.governing_voltage_v:.1f}" if p.governing_voltage_v is not None else "-"
            print(
                f"{p.net_a:<14} {p.net_b:<14} {p.layer:<11} {p.clearance_mm:>8.3f} {req_cl:>8} "
                f"{p.creepage_mm:>8.3f} {req_cr:>8} {p.margin_mm:>8.3f} {dv:>8} "
                f"{p.governing_bound:>8} {_rel_token(p):>10} {_result_token(p):>7}"
                + (f"  {_witness_cell(p)}" if show_witness else "")
            )
            _print_contracted_line(p)

            for _line in _outer_face_lines(p):
                print(_line)
            rules = [
                f"{k}: {v.get('table_id', '?')}"
                for k, v in (p.provenance or {}).items()
                if k in ("creepage", "clearance") and isinstance(v, dict)
            ]
            if rules:
                print(f"    rule -> {'; '.join(rules)}")
        print()

    for u in report.unresolved_pairs:
        print(f"UNMEASURED: {u['nets'][0]} -- {u['nets'][1]}: {u['reason']} ({u['detail']})")
    if report.unresolved_pairs:
        print()

    _print_reviewed_exceptions(report)
    passed = sum(p.passed for p in report.pairs)
    waived = report.gate_waived_count
    failures = len(report.pairs) - passed - waived
    verdict = "PASS" if report.gate_passed else "FAIL"
    print(
        f"{verdict} (limited diagnostic): {passed} measured row(s) clear their bound, "
        f"{waived} failing row(s) waived, {failures} unwaived failure(s), "
        f"{len(report.unresolved_pairs)} unmeasured pair(s). This is NOT a full-board result."
    )


def _render_table(
    report: CreepageReport, *, guard_triggered: bool = False, show_witness: bool = False
) -> None:
    """Print the human-readable census table (phase-1 / manual --min mode)."""
    if not report.has_hv_nets:
        print(
            f"No '{report.net_class}' nets found "
            "(supply --net-class-map to classify HV nets, or check --net-class)."
        )
        print(f"Board: {report.board}")
        if guard_triggered:
            # #4354: mains-looking board with an empty HV group -- do NOT claim
            # a clean exit; the loud WARNING + non-zero exit follow.
            print(
                "Census: 0 pairs, but the board looks like mains/HV -- "
                "HV classification FAILED (see WARNING below)."
            )
        else:
            print("Census: 0 pairs.  Nothing to audit -- exit 0.")
        return

    print(f"HV creepage/clearance census  (net-class '{report.net_class}')")
    print(f"Board: {report.board}")
    print(f"Required minimum creepage (--min): {report.min_mm:.3f} mm")
    print(f"HV nets ({len(report.hv_nets)}): {', '.join(report.hv_nets)}")
    _print_outline_banner(report)
    print()

    if not report.pairs:
        print("Census: 0 pairs (HV nets present but no other conductors / edge found).")
        return

    header = (
        f"{'HV net':<16} {'Against':<16} {'Layer':<7} "
        f"{'Clearance':>10} {'Creepage':>10} {'Margin':>10} {'Rel':>10} {'Result':>7}"
    )
    if show_witness:
        header += "  Witness (A point, A item -> B item)"
    print(header)
    print("-" * len(header))
    for p in report.pairs:
        result = _result_token(p)
        print(
            f"{p.net_a:<16} {p.net_b:<16} {p.layer:<7} "
            f"{p.clearance_mm:>9.3f}  {p.creepage_mm:>9.3f}  "
            f"{p.margin_mm:>9.3f}  {_rel_token(p):>10}  {result:>7}"
            + (f"  {_witness_cell(p)}" if show_witness else "")
        )
        _print_contracted_line(p)

        for _line in _outer_face_lines(p):
            print(_line)

    print()
    _print_gate_summary(report, f"{report.min_mm:.3f} mm creepage")


def _render_table_standard(
    report: CreepageReport, *, guard_triggered: bool = False, show_witness: bool = False
) -> None:
    """Print the census table with IEC-derived requirements (phase-2 mode)."""
    from kicad_tools.creepage.standards import DISCLAIMER

    if not report.has_hv_nets:
        print(
            f"No '{report.net_class}' nets found "
            "(supply --net-class-map to classify HV nets, or check --net-class)."
        )
        print(f"Board: {report.board}")
        if guard_triggered:
            # #4354: mains-looking board with an empty HV group -- do NOT claim
            # a clean exit; the loud WARNING + non-zero exit follow.
            print(
                "Census: 0 pairs, but the board looks like mains/HV -- "
                "HV classification FAILED (see WARNING below)."
            )
        else:
            print("Census: 0 pairs.  Nothing to audit -- exit 0.")
        return

    cp = report.creepage_provenance or {}
    clp = report.clearance_provenance or {}
    std_name = cp.get("standard", report.standard)
    print(f"HV creepage/clearance census  (net-class '{report.net_class}')")
    print(f"Board: {report.board}")
    print(f"Standard: {std_name} {report.standard_edition}  (--standard {report.standard})")
    print(f"Insulation: {report.insulation}  (--insulation; assumed for the derived requirement)")
    if report.uses_voltage_map:
        # Per-net voltage mode (#4371): the requirement is derived per pair from
        # |ΔV|, so there is no single working voltage / derived requirement.
        n_mapped = len(report.voltage_map or {})
        print(
            f"Voltage source: per-pair |dV| (voltage-map, {n_mapped} net(s) mapped, "
            f"edge/earth = {report.edge_voltage:g} V)  |  "
            f"Pollution degree: {report.pollution_degree}  |  "
            f"Material group: {report.material_group}"
        )
        print(
            "Derived requirement: per pair (see the ReqCr / ReqCl columns; nets at "
            "equal potential require ~0)."
        )
        _print_clearance_overrides(report)
    else:
        print(
            f"Working voltage: {report.working_voltage:g} V RMS  "
            f"(peak ~ {clp.get('peak_voltage_v', 0.0):.0f} V)  |  "
            f"Pollution degree: {report.pollution_degree}  |  "
            f"Material group: {report.material_group}"
        )
        _print_clearance_overrides(report)
        if report.required_creepage_mm is not None:
            creep_factor = cp.get("insulation_factor", 1.0)
            creep_note = (
                f", x{creep_factor:g} {cp.get('insulation')}" if creep_factor != 1.0 else ""
            )
            print(
                f"Derived required creepage: {report.required_creepage_mm:.3f} mm  "
                f"[{cp.get('table_id', '?')}, {cp.get('voltage_row_used_v', '?')} V row, "
                f"step-up{creep_note}]"
            )
        if report.required_clearance_mm is not None:
            print(
                f"Derived required clearance: {report.required_clearance_mm:.3f} mm  "
                f"[{clp.get('table_id', '?')}, {clp.get('governing_component', '?')}, "
                f"altitude {clp.get('altitude_assumption', '?')}]"
            )
            if "impulse_withstand_voltage_v" in clp:
                u_imp = clp["impulse_withstand_voltage_v"]
                u_req = clp.get("required_impulse_voltage_v", u_imp)
                # Reinforced insulation (issue #7082) keys Table F.2 on the next
                # preferred-series impulse voltage; show the step explicitly.
                step_note = f"; reinforced step-up -> {u_req:.0f} V" if u_req != u_imp else ""
                peak_v = clp.get("peak_voltage_v", 0.0)
                steady_factor = clp.get("steady_state_factor", 1.0)
                steady_v = clp.get("steady_state_voltage_v", peak_v)
                steady_desc = (
                    f"{steady_factor:g} x {peak_v:.0f} = {steady_v:.0f} V peak"
                    if steady_factor != 1.0
                    else f"{peak_v:.0f} V peak"
                )
                print(
                    f"  Overvoltage category {clp.get('overvoltage_category', '?')}: "
                    f"rated impulse {u_imp:.0f} V "
                    f"({clp.get('impulse_table_id', '?')}{step_note}) -> "
                    f"{clp.get('impulse_clearance_mm', 0.0):.3f} mm; steady-state "
                    f"{steady_desc} "
                    f"({clp.get('steady_state_table_id', '?')}) -> "
                    f"{clp.get('steady_state_clearance_mm', 0.0):.3f} mm; "
                    f"PD floor {clp.get('pd_floor_mm', 0.0):.3f} mm; "
                    f"{clp.get('insulation', 'basic')} insulation"
                )
    if report.min_mm is not None:
        print(f"Manual override (--min): {report.min_mm:.3f} mm  (stricter governs)")
    print(f"HV nets ({len(report.hv_nets)}): {', '.join(report.hv_nets)}")
    _print_outline_banner(report)
    print(f"NOTE: {DISCLAIMER}")
    print()

    if not report.pairs:
        print("Census: 0 pairs (HV nets present but no other conductors / edge found).")
        return

    header = (
        f"{'HV net':<14} {'Against':<14} {'Layer':<6} "
        f"{'Clnce':>8} {'ReqCl':>8} {'Creep':>8} {'ReqCr':>8} "
        f"{'Margin':>8} {'Govern':>8} {'Rel':>10} {'Result':>7}"
    )
    if show_witness:
        header += "  Witness (A point, A item -> B item)"
    print(header)
    print("-" * len(header))
    for p in report.pairs:
        result = _result_token(p)
        req_cl = p.required_clearance_mm if p.required_clearance_mm is not None else 0.0
        req_cr = p.required_creepage_mm if p.required_creepage_mm is not None else 0.0
        print(
            f"{p.net_a:<14} {p.net_b:<14} {p.layer:<6} "
            f"{p.clearance_mm:>8.3f} {req_cl:>8.3f} "
            f"{p.creepage_mm:>8.3f} {req_cr:>8.3f} "
            f"{p.margin_mm:>8.3f} {p.governing_bound:>8} {_rel_token(p):>10} {result:>7}"
            + (f"  {_witness_cell(p)}" if show_witness else "")
        )
        _print_contracted_line(p)

        for _line in _outer_face_lines(p):
            print(_line)

    print()
    _print_gate_summary(report, "the derived creepage/clearance requirement")
