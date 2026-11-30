#!/usr/bin/env python3
"""
Footprint validation and repair commands.

Usage:
    kicad-tools validate-footprints board.kicad_pcb [options]
    kicad-tools fix-footprints board.kicad_pcb [options]
    kicad-tools footprint promote board.kicad_pcb [options]

Examples:
    # Validate footprints with default clearance (0.15mm)
    kicad-tools validate-footprints board.kicad_pcb

    # Validate with custom clearance
    kicad-tools validate-footprints board.kicad_pcb --min-pad-gap 0.2

    # Compare footprints against KiCad standard library
    kicad-tools validate-footprints board.kicad_pcb --compare-standard

    # Compare with custom tolerance
    kicad-tools validate-footprints board.kicad_pcb --compare-standard --tolerance 0.1

    # Fix pad spacing to meet clearance
    kicad-tools fix-footprints board.kicad_pcb --min-pad-gap 0.2

    # Preview fixes without applying
    kicad-tools fix-footprints board.kicad_pcb --dry-run

    # Report groups of identical (edited) footprint instances
    kicad-tools footprint promote board.kicad_pcb

    # Promote one group into a project-local library and rebind board + schematic
    kicad-tools footprint promote board.kicad_pcb --apply --group 3f9a2c1b7e0d --name Project:CP_Radial_silk
"""

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path

from kicad_tools.footprints.fixer import FootprintFix, FootprintFixer
from kicad_tools.footprints.validator import FootprintIssue, FootprintValidator
from kicad_tools.schema import PCB


def validate_footprints(
    pcb: PCB,
    min_pad_gap: float = 0.15,
    output_format: str = "text",
    errors_only: bool = False,
) -> list[FootprintIssue]:
    """Validate footprints in a PCB and return issues.

    Args:
        pcb: The PCB to validate
        min_pad_gap: Minimum required gap between pads in mm
        output_format: Output format ("text", "json", "summary")
        errors_only: Only show errors, not warnings

    Returns:
        List of detected issues
    """
    validator = FootprintValidator(min_pad_gap=min_pad_gap)
    issues = validator.validate_pcb(pcb)

    if errors_only:
        from kicad_tools.footprints.validator import IssueSeverity

        issues = [i for i in issues if i.severity == IssueSeverity.ERROR]

    return issues


def print_validation_results(
    issues: list[FootprintIssue],
    output_format: str = "text",
    validator: FootprintValidator | None = None,
) -> None:
    """Print validation results.

    Args:
        issues: List of issues to print
        output_format: Output format ("text", "json", "summary")
        validator: Optional validator for summary generation
    """
    if output_format == "json":
        data = [
            {
                "reference": i.footprint_ref,
                "footprint": i.footprint_name,
                "type": i.issue_type.value,
                "severity": i.severity.value,
                "message": i.message,
                "details": i.details,
            }
            for i in issues
        ]
        print(json.dumps(data, indent=2))
        return

    if output_format == "summary":
        if validator:
            summary = validator.summarize(issues)
            print(f"Total issues: {summary['total']}")
            print(f"Footprints with issues: {summary['footprints_with_issues']}")
            print("\nBy severity:")
            for severity, count in sorted(summary["by_severity"].items()):
                print(f"  {severity}: {count}")
            print("\nBy type:")
            for issue_type, count in sorted(summary["by_type"].items()):
                print(f"  {issue_type}: {count}")
            print("\nBy footprint type:")
            for name, count in sorted(summary["by_footprint_name"].items(), key=lambda x: -x[1]):
                print(f"  {name}: {count} instances")
        return

    # Text output
    if not issues:
        print("No footprint issues found.")
        return

    for issue in issues:
        print(issue)

    print(f"\nFound {len(issues)} footprint issue(s)")


def fix_footprints(
    pcb: PCB,
    min_pad_gap: float = 0.2,
    dry_run: bool = False,
) -> list[FootprintFix]:
    """Fix footprint pad spacing issues.

    Args:
        pcb: The PCB to fix
        min_pad_gap: Target gap between pads in mm
        dry_run: If True, calculate but don't apply changes

    Returns:
        List of fixes applied (or would be applied)
    """
    fixer = FootprintFixer(min_pad_gap=min_pad_gap)
    fixes = fixer.fix_pcb(pcb, dry_run=dry_run)
    return fixes


def print_fix_results(
    fixes: list[FootprintFix],
    output_format: str = "text",
    dry_run: bool = False,
    fixer: FootprintFixer | None = None,
) -> None:
    """Print fix results.

    Args:
        fixes: List of fixes to print
        output_format: Output format ("text", "json", "summary")
        dry_run: Whether this was a dry run
        fixer: Optional fixer for summary generation
    """
    if output_format == "json":
        data = [
            {
                "reference": f.footprint_ref,
                "footprint": f.footprint_name,
                "old_spacing_mm": f.old_pad_spacing,
                "new_spacing_mm": f.new_pad_spacing,
                "adjustments": [
                    {
                        "pad": a.pad_number,
                        "old_position": a.old_position,
                        "new_position": a.new_position,
                    }
                    for a in f.adjustments
                ],
            }
            for f in fixes
        ]
        print(json.dumps(data, indent=2))
        return

    if output_format == "summary":
        if fixer:
            summary = fixer.summarize(fixes)
            action = "would be fixed" if dry_run else "fixed"
            print(f"Total footprints {action}: {summary['total_footprints_fixed']}")
            print(f"Total pads adjusted: {summary['total_pads_adjusted']}")
            print("\nBy footprint type:")
            for name, count in sorted(summary["by_footprint_name"].items(), key=lambda x: -x[1]):
                print(f"  {name}: {count} instances")
        return

    # Text output
    if not fixes:
        print("No footprints needed fixing.")
        return

    action = "Would fix" if dry_run else "Fixed"
    for fix in fixes:
        print(
            f"{action} {fix.footprint_name}: "
            f"moved pads from {fix.old_pad_spacing:.3f}mm to {fix.new_pad_spacing:.3f}mm spacing "
            f"({len([f for f in fixes if f.footprint_name == fix.footprint_name])} instances)"
        )

    # Group by footprint name for summary
    by_name: dict[str, int] = {}
    for fix in fixes:
        by_name[fix.footprint_name] = by_name.get(fix.footprint_name, 0) + 1

    print(f"\n{action} {len(fixes)} footprint(s)")


def main_validate(argv: list[str] | None = None) -> int:
    """Main entry point for validate-footprints command."""
    parser = argparse.ArgumentParser(
        description="Validate footprints in a KiCad PCB file",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("pcb", help="Path to .kicad_pcb file")
    parser.add_argument(
        "--min-pad-gap",
        type=float,
        default=0.15,
        help="Minimum required gap between pads in mm (default: 0.15)",
    )
    parser.add_argument(
        "--format",
        choices=["text", "json", "summary"],
        default="text",
        help="Output format (default: text)",
    )
    parser.add_argument(
        "--errors-only",
        action="store_true",
        help="Only show errors, not warnings",
    )
    parser.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        help="Suppress progress output (for scripting)",
    )
    # Standard library comparison options
    parser.add_argument(
        "--compare-standard",
        action="store_true",
        help="Compare footprints against KiCad standard library",
    )
    parser.add_argument(
        "--tolerance",
        type=float,
        default=0.05,
        help="Tolerance for standard comparison in mm (default: 0.05)",
    )
    parser.add_argument(
        "--kicad-library-path",
        type=str,
        default=None,
        help="Override path to KiCad footprint libraries",
    )

    args = parser.parse_args(argv)

    from kicad_tools.cli.progress import spinner

    pcb_path = Path(args.pcb)
    if not pcb_path.exists():
        print(f"Error: File not found: {pcb_path}", file=sys.stderr)
        return 1

    try:
        with spinner("Loading PCB...", quiet=args.quiet):
            pcb = PCB.load(str(pcb_path))
    except Exception as e:
        print(f"Error loading PCB: {e}", file=sys.stderr)
        return 1

    # Handle standard library comparison mode
    if args.compare_standard:
        return _run_standard_comparison(
            pcb,
            tolerance=args.tolerance,
            library_path=args.kicad_library_path,
            output_format=args.format,
            errors_only=args.errors_only,
            quiet=args.quiet,
        )

    # Normal validation mode
    validator = FootprintValidator(min_pad_gap=args.min_pad_gap)

    with spinner("Validating footprints...", quiet=args.quiet):
        issues = validate_footprints(
            pcb,
            min_pad_gap=args.min_pad_gap,
            output_format=args.format,
            errors_only=args.errors_only,
        )

    print_validation_results(issues, output_format=args.format, validator=validator)

    # Return non-zero if there are errors
    from kicad_tools.footprints.validator import IssueSeverity

    has_errors = any(i.severity == IssueSeverity.ERROR for i in issues)
    return 1 if has_errors else 0


def _run_standard_comparison(
    pcb: PCB,
    tolerance: float,
    library_path: str | None,
    output_format: str,
    errors_only: bool,
    quiet: bool,
) -> int:
    """Run standard library comparison mode."""
    from kicad_tools.cli.progress import spinner
    from kicad_tools.footprints.standard_comparison import (
        StandardFootprintComparator,
    )

    comparator = StandardFootprintComparator(
        tolerance_mm=tolerance,
        library_path=library_path,
    )

    if not comparator.library_found:
        print(
            "Warning: KiCad standard footprint library not found.",
            file=sys.stderr,
        )
        print(
            "Use --kicad-library-path to specify the location, or set KICAD_FOOTPRINT_DIR",
            file=sys.stderr,
        )
        return 1

    if not quiet:
        print(f"Using KiCad library: {comparator.library_path}")

    with spinner("Comparing footprints against standard library...", quiet=quiet):
        comparisons = comparator.compare_pcb(pcb)

    # Filter if errors only
    if errors_only:
        comparisons = [c for c in comparisons if c.error_count > 0]

    # Output results
    if output_format == "json":
        _print_comparison_json(comparisons)
    elif output_format == "summary":
        _print_comparison_summary(comparator.summarize(comparisons))
    else:
        _print_comparison_text(comparisons, errors_only)

    # Return non-zero if there are errors
    total_errors = sum(c.error_count for c in comparisons)
    return 1 if total_errors > 0 else 0


def _print_comparison_text(comparisons, errors_only: bool) -> None:
    """Print comparison results in text format."""
    from kicad_tools.footprints.standard_comparison import ComparisonSeverity

    print("\nComparing footprints against KiCad standard library...\n")

    matching_count = 0
    not_found_count = 0

    for comp in comparisons:
        if not comp.found_standard:
            not_found_count += 1
            continue

        if comp.matches_standard:
            matching_count += 1
            continue

        # Has issues - print details
        print(f"{comp.footprint_ref} ({comp.footprint_name}):")

        for pad_comp in comp.pad_comparisons:
            if errors_only and pad_comp.severity != ComparisonSeverity.ERROR:
                continue

            severity = pad_comp.severity.value.upper()
            print(f"  {severity}: {pad_comp.message}")

            if pad_comp.our_value is not None and pad_comp.standard_value is not None:
                if isinstance(pad_comp.our_value, tuple):
                    print(f"    Ours: ({pad_comp.our_value[0]:.3f}, {pad_comp.our_value[1]:.3f})")
                    print(
                        f"    Standard: "
                        f"({pad_comp.standard_value[0]:.3f}, {pad_comp.standard_value[1]:.3f})"
                    )
                else:
                    print(f"    Ours: {pad_comp.our_value}")
                    print(f"    Standard: {pad_comp.standard_value}")

            if pad_comp.delta is not None:
                if isinstance(pad_comp.delta, tuple):
                    print(f"    Delta: ({pad_comp.delta[0]:.3f}, {pad_comp.delta[1]:.3f})mm")
                else:
                    print(f"    Delta: {pad_comp.delta:.3f}mm")

            if pad_comp.delta_percent is not None:
                print(f"    Delta: {pad_comp.delta_percent:.1f}%")

        print()

    # Summary
    total_checked = len(comparisons)
    with_issues = sum(1 for c in comparisons if c.has_issues and c.found_standard)

    print(f"Summary: {total_checked} footprints checked")
    print(f"  - {matching_count} matching standard")
    print(f"  - {with_issues} with warnings/errors")
    print(f"  - {not_found_count} not found in standard library")


def _print_comparison_json(comparisons) -> None:
    """Print comparison results in JSON format."""
    data = []
    for comp in comparisons:
        item = {
            "reference": comp.footprint_ref,
            "footprint": comp.footprint_name,
            "standard_library": comp.standard_library,
            "standard_footprint": comp.standard_footprint,
            "found_standard": comp.found_standard,
            "matches_standard": comp.matches_standard,
            "error_count": comp.error_count,
            "warning_count": comp.warning_count,
            "issues": [
                {
                    "pad": p.pad_number,
                    "type": p.comparison_type.value,
                    "severity": p.severity.value,
                    "message": p.message,
                    "our_value": p.our_value,
                    "standard_value": p.standard_value,
                    "delta": p.delta,
                    "delta_percent": p.delta_percent,
                }
                for p in comp.pad_comparisons
            ],
        }
        data.append(item)

    print(json.dumps(data, indent=2))


def _print_comparison_summary(summary: dict) -> None:
    """Print comparison summary."""
    print("Footprint Standard Library Comparison Summary")
    print("=" * 50)
    print(f"Total footprints checked: {summary['total_checked']}")
    print(f"Found in standard library: {summary['found_standard']}")
    print(f"Not found: {summary['not_found']}")
    print(f"Matching standard: {summary['matching_standard']}")
    print(f"With issues: {summary['with_issues']}")
    print()
    print(f"Total errors: {summary['total_errors']}")
    print(f"Total warnings: {summary['total_warnings']}")

    if summary["by_footprint_name"]:
        print("\nIssues by footprint type:")
        for name, count in sorted(summary["by_footprint_name"].items(), key=lambda x: -x[1]):
            print(f"  {name}: {count}")


def main_fix(argv: list[str] | None = None) -> int:
    """Main entry point for fix-footprints command."""
    parser = argparse.ArgumentParser(
        description="Fix footprint pad spacing issues in a KiCad PCB file",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("pcb", help="Path to .kicad_pcb file")
    parser.add_argument(
        "-o",
        "--output",
        help="Output file path (default: modify in place)",
    )
    parser.add_argument(
        "--min-pad-gap",
        type=float,
        default=0.2,
        help="Target gap between pads in mm (default: 0.2)",
    )
    parser.add_argument(
        "--format",
        choices=["text", "json", "summary"],
        default="text",
        help="Output format (default: text)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be changed without applying",
    )
    parser.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        help="Suppress progress output (for scripting)",
    )

    args = parser.parse_args(argv)

    from kicad_tools.cli.progress import spinner

    pcb_path = Path(args.pcb)
    if not pcb_path.exists():
        print(f"Error: File not found: {pcb_path}", file=sys.stderr)
        return 1

    try:
        with spinner("Loading PCB...", quiet=args.quiet):
            pcb = PCB.load(str(pcb_path))
    except Exception as e:
        print(f"Error loading PCB: {e}", file=sys.stderr)
        return 1

    fixer = FootprintFixer(min_pad_gap=args.min_pad_gap)

    with spinner("Analyzing footprints...", quiet=args.quiet):
        fixes = fix_footprints(
            pcb,
            min_pad_gap=args.min_pad_gap,
            dry_run=args.dry_run,
        )

    print_fix_results(fixes, output_format=args.format, dry_run=args.dry_run, fixer=fixer)

    # Save changes if not dry run and there are fixes
    if fixes and not args.dry_run:
        output_path = args.output or str(pcb_path)
        try:
            with spinner("Saving PCB...", quiet=args.quiet):
                pcb.save(output_path)
            if args.format == "text":
                print(f"\nSaved to: {output_path}")
        except Exception as e:
            print(f"Error saving PCB: {e}", file=sys.stderr)
            return 1

    return 0


# ---------------------------------------------------------------------------
# kct footprint promote (issue #10903)
# ---------------------------------------------------------------------------

_PROMOTE_EPILOG = """\
examples:
  # report (read-only): groups of identical instances, divergence, library mismatch
  kct footprint promote board.kicad_pcb
  kct footprint promote board.kicad_pcb --format json

  # promote one group into a project library; rebinds PCB and schematic together
  kct footprint promote board.kicad_pcb --apply --group 3f9a2c1b7e0d \\
      --name Project:CP_Radial_D5.0mm_P2.50mm_silk
"""

_MAX_SHOWN_DIFFERENCES = 8

_LIBRARY_STATUS_TEXT = {
    "match": "matches library",
    "mismatch": "differs from library",
    "error": "library unreadable",
    "not_found": "library not found",
}


def _natural(text: str) -> list[object]:
    return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", text)]


def _degrees(rotation: float) -> str:
    return f"{rotation:g}\N{DEGREE SIGN}"


def _print_differences(title: str, differences, label_before: str, label_after: str) -> None:
    from kicad_tools.library.promote import format_difference

    print(f"    {title} ({label_before} vs {label_after}):")
    for diff in differences[:_MAX_SHOWN_DIFFERENCES]:
        print(f"      - {format_difference(diff, label_before, label_after)}")
    if len(differences) > _MAX_SHOWN_DIFFERENCES:
        print(f"      ... and {len(differences) - _MAX_SHOWN_DIFFERENCES} more")


def print_promote_report(report) -> None:
    """Text rendering of a :class:`kicad_tools.library.promote.PromoteReport`."""
    from kicad_tools.library.promote import report_to_dict

    print(f"Footprint promote report: {report.pcb_path}")
    print(f"Project root: {report.project_root}")
    table = report.fp_lib_table if report.fp_lib_table.is_file() else "(no fp-lib-table yet)"
    print(f"fp-lib-table: {table}")
    print()
    if not report.groups:
        print("No footprints on this board.")
        return
    by_lib: dict[str, list] = {}
    for group in report.groups:
        by_lib.setdefault(group.lib_id, []).append(group)
    for lib_id, groups in by_lib.items():
        total = sum(group.count for group in groups)
        origin = "project-local" if groups[0].project_local else "library"
        print(
            f"{lib_id or '(no library id)'}  ({total} instance{'s' if total != 1 else ''}, {origin})"
        )
        for group in groups:
            flags = ["singleton"] if group.count < 2 else []
            flags.append(_LIBRARY_STATUS_TEXT[group.library_status])
            if group.divergent_from:
                flags.append(f"diverges from group {group.divergent_from}")
            if group.promotable:
                flags.append("PROMOTABLE")
            count = group.count
            print(
                f"  group {group.id}  {count} instance{'s' if count != 1 else ''}  [{', '.join(flags)}]"
            )
            print(f"    members: {', '.join(sorted(group.references, key=_natural))}")
            if group.promotable:
                print(f"    promote from: {group.source} (least placement noise)")
            sides = Counter(member.side for member in group.members)
            poses = ", ".join(
                f"{side_count} {'back' if side == 'B' else 'front'}"
                for side, side_count in sorted(sides.items())
            )
            rotations = ", ".join(_degrees(r) for r in sorted({m.rotation for m in group.members}))
            print(f"    poses: {poses}; rotations {rotations}")
            if group.library_status == "mismatch":
                _print_differences(
                    "differs from library", group.library_differences, "instance", "library"
                )
            if group.divergence:
                _print_differences(
                    f"differs from group {group.divergent_from}",
                    group.divergence,
                    "that group",
                    "this",
                )
        print()
    summary = report_to_dict(report)["summary"]
    print(
        f"Summary: {summary['footprints']} footprints in {summary['library_ids']} library id(s), "
        f"{summary['groups']} group(s); {summary['promotable']} promotable, {summary['divergent']} divergent, "
        f"{summary['singletons']} singleton, {summary['library_mismatches']} differing from their library."
    )
    if report.promotable:
        print("Promote with: kct footprint promote <pcb> --apply --group <id> --name <Lib:Name>")
    else:
        print("Nothing to promote: no group of two or more instances differs from its library.")


def _print_layer_comparison(result, *, only_differences: bool) -> int:
    """Print one line per compared instance; returns the number that differ."""
    differing_count = 0
    for reference, layers in result.comparisons:
        differing = [layer for layer in layers if not layer.identical]
        if differing:
            differing_count += 1
        if only_differences and not differing:
            continue
        member = next(m for m in result.group.members if m.reference == reference)
        pose = f"{'back' if member.side == 'B' else 'front'} {_degrees(member.rotation)}"
        counts = ", ".join(
            f"{layer.layer} {layer.before_count}"
            + (f"->{layer.after_count}" if layer.after_count != layer.before_count else "")
            for layer in layers
        )
        print(f"  {reference:<8} {pose:<14} {'DIFFERS' if differing else 'identical':<9} {counts}")
        for layer in differing:
            for item in layer.only_before[:3]:
                print(f"      only on board ({layer.layer}): {item[:120]}")
            for item in layer.only_after[:3]:
                print(f"      only from library ({layer.layer}): {item[:120]}")
    return differing_count


def print_apply_result(result, *, dry_run: bool) -> None:
    """Text rendering of a :class:`kicad_tools.library.promote.ApplyResult`."""
    if result.group is None or (result.error and not result.comparisons):
        print(f"Error: {result.error}", file=sys.stderr)
        return
    group = result.group
    print(
        f"{'Would promote' if dry_run else 'Promoting'} group {group.id} "
        f"({group.lib_id or '(no library id)'}, {group.count} instances) -> {result.new_lib_id}"
    )
    target = result.library_footprint
    state = "new" if result.library_footprint_created else "overwrite"
    print(f"Library footprint: {target} ({state}, from {result.source})")
    if result.fp_lib_table_registered:
        nickname = result.new_lib_id.split(":", 1)[0]
        print(
            f"fp-lib-table: register '{nickname}' -> ${{KIPRJMOD}}/{nickname}.pretty in {result.fp_lib_table}"
        )
    print(
        "Manufacturing-layer comparison (board instance vs library footprint at the instance's pose):"
    )
    differing = _print_layer_comparison(result, only_differences=bool(result.differences))
    print(
        f"  {len(result.comparisons) - differing} of {len(result.comparisons)} instances identical on every layer"
    )
    if result.error:
        print(f"Error: {result.error}", file=sys.stderr)
        return
    if dry_run:
        print("Dry run: nothing written.")
        return
    for line in result.log:
        if line:
            print(line)


def run_check_fit(args: argparse.Namespace) -> int:
    """Report the assembly preflight measurements for a single fabrication order."""
    from kicad_tools.export.bom_spec_overlay import find_spec_file
    from kicad_tools.export.preflight import PreflightChecker

    pcb = Path(args.pcb)
    spec = Path(args.spec) if args.spec else find_spec_file(pcb.parent)
    checker = PreflightChecker(pcb, manufacturer=args.mfr, spec_path=spec)
    results = checker.run_assembly_fit()
    if args.format == "json":
        print(
            json.dumps(
                {
                    "manufacturer": checker.manufacturer,
                    "spec": str(spec) if spec else None,
                    "checks": [r.to_dict() for r in results],
                },
                indent=2,
            )
        )
    else:
        print(f"Assembly fit for {checker.manufacturer}")
        print(f"Spec: {spec if spec else '(none found)'}")
        for r in results:
            print(f"[{r.status}] {r.name}: {r.message}")
            if r.details:
                print(r.details)
    # Exit 2: the quotation could not be read (absent/unreadable spec), so the
    # comparison never ran; exit 1: a measurement failed.
    if any(r.name == "project_spec" and r.status == "FAIL" for r in results):
        return 2
    return int(checker.has_failures(results))


def run_promote(args: argparse.Namespace) -> int:
    """``kct footprint promote``: report groups of identical instances, or apply one."""
    from kicad_tools.cli.format_options import emit_json, stdout_to_stderr_when
    from kicad_tools.library.promote import (
        apply_promotion,
        build_report,
        report_to_dict,
        result_to_dict,
    )

    as_json = getattr(args, "format", "text") == "json"
    pcb_path = Path(args.pcb)
    if not pcb_path.exists():
        print(f"Error: File not found: {pcb_path}", file=sys.stderr)
        return 1
    try:
        with stdout_to_stderr_when(as_json):
            report = build_report(pcb_path)
    except Exception as e:
        print(f"Error loading PCB: {e}", file=sys.stderr)
        return 1

    if not args.apply:
        if as_json:
            emit_json(report_to_dict(report))
        else:
            print_promote_report(report)
        return 0

    if not args.group or not args.name:
        print(
            "Error: --apply needs --group <id> and --name <Lib:Name>; run the report first",
            file=sys.stderr,
        )
        return 1
    try:
        with stdout_to_stderr_when(as_json):
            result = apply_promotion(
                report,
                args.group,
                args.name,
                schematic=args.schematic,
                overwrite=args.overwrite,
                backup=not args.no_backup,
                write=not args.dry_run,
            )
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    if as_json:
        emit_json(result_to_dict(result))
    else:
        print_apply_result(result, dry_run=args.dry_run)
    return 0 if result.ok else 1


def add_promote_parser(subparsers) -> None:
    """Register ``footprint promote`` under the ``footprint`` subparsers."""
    from kicad_tools.cli.format_options import add_format_flag

    parser = subparsers.add_parser(
        "promote",
        help="Promote repeated edited footprint instances into a project-local library",
        description=(
            "Group the board's footprints by normalized geometry (pads, graphics, models; "
            "back-side instances de-flipped, every instance un-rotated) and list each group "
            "with its members, any instance that diverges from its group, and whether the "
            "group still matches its library footprint. Read-only unless --apply is given."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=_PROMOTE_EPILOG,
    )
    parser.add_argument("pcb", help="Path to .kicad_pcb file")
    parser.add_argument(
        "--schematic",
        help="Root .kicad_sch whose Footprint properties are rebound with --apply "
        "(default: <project root>/<board>.kicad_sch)",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Write the library footprint, register the library and rebind PCB + schematic",
    )
    parser.add_argument("--group", help="Group id from the report to promote (with --apply)")
    parser.add_argument(
        "--name",
        help="New footprint as 'Lib:Name', written to <project>/<Lib>.pretty (with --apply)",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Replace an existing Lib:Name in the target library",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="With --apply: run every check and the layer comparison, write nothing",
    )
    parser.add_argument(
        "--no-backup",
        action="store_true",
        help="Do not copy each schematic sheet to <sheet>_backup_<stamp>.kicad_sch before the rebind",
    )
    add_format_flag(parser)


if __name__ == "__main__":
    sys.exit(main_validate())
