"""``kct cpl-compare`` -- CPL rotation changes against a previous assembly package (Issue #11163).

Usage:
    kct cpl-compare board.kicad_pcb --previous output/manufacturing/
    kct cpl-compare board.kicad_pcb --previous old/cpl_jlcpcb.csv --previous-pcb old.kicad_pcb
    kct cpl-compare board.kicad_pcb --previous old/ --format json

The proposed side is re-derived from the board with its ``cpl_rotations.yaml``
and the shipped tables, exactly as ``kct export`` would write it; the previous
side is read from the package that was ordered and is never modified.

Exit status: 0 when no same-device angle moved without an established
orientation change, 1 when at least one did, 2 on an input error.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from ..export.cpl_compare import CplCompareError, compare_cpl_rotations
from ..export.pnp import PnPExportConfig
from ..export.rotation_overrides import RotationOverridesError
from ..manufacturers import get_all_manufacturer_names
from .format_options import add_format_flag, wants_json
from .manufacturer_options import normalize_manufacturer_name


def build_parser(parser: argparse.ArgumentParser | None = None) -> argparse.ArgumentParser:
    p = parser or argparse.ArgumentParser(prog="kct cpl-compare")
    p.add_argument("pcb", help="Path to the proposed .kicad_pcb file")
    p.add_argument(
        "--previous",
        required=True,
        metavar="PKG",
        help=(
            "Previous assembly package directory (cpl_<mfr>.csv, optionally bom_<mfr>.csv and "
            "readiness.json) or a CPL CSV; nothing in it is modified"
        ),
    )
    p.add_argument(
        "--previous-pcb",
        default=None,
        metavar="PCB",
        help=(
            "Previous revision's .kicad_pcb: supplies its numbered-pad frames so an angle "
            "change can be attributed to the part's orientation or to the correction"
        ),
    )
    p.add_argument(
        "--mfr",
        "-m",
        default="jlcpcb",
        type=normalize_manufacturer_name,
        choices=[*get_all_manufacturer_names(), "generic"],
        help="Manufacturer of both packages (default: jlcpcb)",
    )
    p.add_argument(
        "--bom",
        default=None,
        metavar="BOM_CSV",
        help="Proposed package's BOM CSV (reference -> LCSC); footprint properties otherwise",
    )
    p.add_argument(
        "--rotation-overrides",
        default=None,
        metavar="PATH",
        help="Explicit cpl_rotations.yaml for the proposed side (default: next to the PCB)",
    )
    p.add_argument(
        "--no-rotation-overrides",
        action="store_true",
        help="Ignore any cpl_rotations.yaml next to the proposed board",
    )
    p.add_argument(
        "--include-tht",
        action="store_true",
        help="Include through-hole placements (the current manufacturer formatters already do this)",
    )
    add_format_flag(p, help_text="Output format; json emits the full comparison document")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return run(args)


def run(args: argparse.Namespace) -> int:
    as_json = wants_json(args)
    pcb = Path(args.pcb)
    if not pcb.is_file():
        if as_json:
            _emit_error(f"PCB file not found: {pcb}")
        else:
            print(f"Error: PCB file not found: {pcb}", file=sys.stderr)
        return 2
    try:
        comparison = compare_cpl_rotations(
            pcb,
            args.previous,
            manufacturer=args.mfr,
            previous_pcb=args.previous_pcb,
            bom=args.bom,
            overrides_path=args.rotation_overrides,
            no_rotation_overrides=args.no_rotation_overrides,
            pnp_config=PnPExportConfig(exclude_tht=False) if args.include_tht else None,
        )
    except (CplCompareError, RotationOverridesError, OSError) as exc:
        if as_json:
            _emit_error(str(exc))
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 2
    if as_json:
        print(json.dumps({**comparison.to_dict(), "success": True}, indent=2, default=str))
    else:
        for line in comparison.summary_lines():
            print(line)
        if comparison.needs_review:
            print(
                "\nReview needed: an exported angle moved without an established orientation "
                "change. Check each part in the assembler's placement preview."
            )
    return 1 if comparison.needs_review else 0


def _emit_error(message: str) -> None:
    print(json.dumps({"error": message, "success": False}, indent=2))


if __name__ == "__main__":
    sys.exit(main())
