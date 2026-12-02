"""Public CLI for component input-to-output working-voltage evidence."""

from __future__ import annotations

import sys
from pathlib import Path

from kicad_tools.cli.format_options import FORMAT_JSON, emit_json
from kicad_tools.creepage.converter_isolation import Record, converter_isolation_report
from kicad_tools.schema.pcb import PCB


def _evidence(row: Record) -> str:
    return " ".join(
        str(row[key])
        for key in ("value", "unit", "basis", "insulation_class", "conditions", "source")
        if key in row
    )


def _print_converter(row: Record) -> None:
    print(f"{row['reference']}  {row['ordered_mpn'] or '(unknown MPN)'}  {row['status']}")
    print(
        f"  Primary pins {', '.join(row['primary_pins'])}  Secondary pins {', '.join(row['secondary_pins'])}"
    )
    for scenario in row["scenarios"]:
        if peak := scenario["instantaneous_peak"]:
            a, b = peak["primary"], peak["secondary"]
            marker = " (worst observed)" if peak == row["instantaneous_peak"] else ""
            print(
                f"  {scenario['name']} peak {peak['abs_dv']:g} V{marker}: "
                f"pin {a['pin']} {a['net']} ({a['volts']:+g} V) to "
                f"pin {b['pin']} {b['net']} ({b['volts']:+g} V)"
            )
        for gap in scenario["unresolved_terminals"]:
            print(
                f"  {scenario['name']} {gap['side']} pin {gap['pin']} {gap['net'] or ''}: {gap['reason']}"
            )
    if row["working_stress"] is not None:
        print(f"  Declared working stress: {_evidence(row['working_stress'])}")
    for rating, comparison in zip(row["working_ratings"], row["rating_comparisons"], strict=True):
        print(
            f"  Working rating: {_evidence(rating)} ({comparison['reason'] or comparison['status']})"
        )
    for test in row["withstand_tests"]:
        print(
            f"  Withstand test: {_evidence(test)}, duration {test.get('duration_s', 'unknown')} s"
        )
    for reason in row["reasons"]:
        print(f"  {reason}")


def run_converter_isolation_command(args) -> int:
    try:
        report = converter_isolation_report(PCB.load(args.pcb), Path(args.declaration))
    except (ValueError, TypeError, OSError, OverflowError) as exc:
        if args.format == FORMAT_JSON:
            emit_json({"command": "converter-isolation", "error": str(exc), "success": False})
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 2
    if args.format == FORMAT_JSON:
        emit_json(report)
    else:
        for row in report["converters"]:
            _print_converter(row)
    return int(any(row["status"] != "within_rating" for row in report["converters"]))
