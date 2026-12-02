"""Read-only mechanical fit report for two facing PCB surfaces."""

import json
import sys
from pathlib import Path


def add_parser(subparsers):
    parser = subparsers.add_parser(
        "stack-fit", help="Measure mechanical gaps between facing boards"
    )
    parser.add_argument("spec", type=Path, help="Version 1 cavity specification (JSON)")
    parser.add_argument("--format", "-f", choices=("text", "json"), default="text")
    parser.add_argument("--output", "-o", type=Path, help="Write the report to this path")


def run(args) -> int:
    from kicad_tools.analysis.stack_fit import analyze_stack, format_text
    from kicad_tools.exceptions import KiCadToolsError

    try:
        report = analyze_stack(args.spec, output=args.output)
        rendered = (
            json.dumps(report, indent=2, allow_nan=False) + "\n"
            if args.format == "json"
            else format_text(report)
        )
        if args.output is None:
            sys.stdout.write(rendered)
        else:
            args.output.write_text(rendered, encoding="utf-8")
    except (KiCadToolsError, OSError, ValueError) as exc:
        if args.format == "json":
            print(json.dumps({"error": str(exc)}))
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0
