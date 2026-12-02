"""CLI for exporting a routed series branch and replaying its loop inductance."""

import json
import sys
from pathlib import Path


def add_parser(subparsers):
    parser = subparsers.add_parser(
        "loop-inductance",
        help="Export a routed series branch as 3D conductors / FastHenry deck and replay its "
        "board-only loop inductance",
        description=(
            "Resolve ordered RefDes.pad:RefDes.pad copper sections of a series branch "
            "(component gaps between them stay open), export the retained copper as a JSON "
            "conductor list or a FastHenry deck, and evaluate the board-only partial "
            "inductance. The result is neither device ESL nor an assembled-loop measurement."
        ),
    )
    parser.add_argument("pcb", type=Path, nargs="?", help="KiCad PCB (omit with --replay)")
    parser.add_argument(
        "--section",
        "-s",
        action="append",
        default=[],
        metavar="SRC:DST",
        help="Copper section, e.g. J1.1:R1.1 (repeatable, in series order)",
    )
    parser.add_argument(
        "--replay",
        type=Path,
        metavar="EXPORT.json",
        help="Replay a previously exported JSON document without the PCB",
    )
    parser.add_argument("--format", "-f", choices=("text", "json", "fasthenry"), default="text")
    parser.add_argument("--output", "-o", type=Path, help="Write the result here (not stdout)")


def _fail(args, message: str) -> int:
    if args.format == "json":
        print(json.dumps({"error": message}))
    else:
        print(f"Error: {message}", file=sys.stderr)
    return 1


def run(args) -> int:
    from kicad_tools.analysis.loop_inductance import (
        BranchInductanceExport,
        export_branch_inductance,
        format_fasthenry_deck,
        format_text_report,
        replay_branch_inductance,
    )
    from kicad_tools.exceptions import KiCadToolsError

    try:
        if args.replay is not None:
            if args.pcb is not None or args.section:
                return _fail(args, "--replay cannot be combined with a PCB or --section")
            export = BranchInductanceExport.from_json(args.replay.read_text())
        else:
            if args.pcb is None or not args.section:
                return _fail(args, "a PCB and at least one --section SRC:DST are required")
            from kicad_tools.schema.pcb import PCB

            export = export_branch_inductance(PCB.load(args.pcb), args.section)
        document = dict(export.document)
        document["result"] = replay_branch_inductance(export)
        if args.format == "json":
            text = json.dumps(document, indent=2, sort_keys=True, allow_nan=False) + "\n"
        elif args.format == "fasthenry":
            text = format_fasthenry_deck(document)
        else:
            text = format_text_report(document)
    except (KiCadToolsError, OSError, ValueError) as exc:
        return _fail(args, str(exc))
    if args.output is not None:
        try:
            args.output.write_text(text)
        except OSError as exc:
            return _fail(args, str(exc))
    else:
        sys.stdout.write(text)
    return 0
