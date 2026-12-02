"""Screen modeled finished trace widths without writing into a KiCad project."""

import json
import sys
from pathlib import Path


def add_parser(subparsers) -> None:
    parser = subparsers.add_parser(
        "finished-width",
        help="Screen maximum manufactured track widths against the submitted copper and "
        "re-resolve declared current paths across finished widths",
    )
    parser.add_argument("pcb", type=Path)
    parser.add_argument(
        "--format",
        choices=["json"],
        default="json",
        help="Output format; the receipt is machine output only (default: json)",
    )
    parser.add_argument(
        "--upper-board",
        type=Path,
        metavar="PATH",
        help="Save the screened upper-width PCB for inspection, including on a failing screen. "
        "Choose a new file. Plot it with its saved fills to reproduce the modeled geometry. "
        "Diagnostic artwork for inspection and comparison, not a fabrication artifact.",
    )
    parser.add_argument("--mfr", default="jlcpcb", help="Manufacturer profile (default: jlcpcb)")
    parser.add_argument(
        "--order",
        type=Path,
        help=(
            "JSON with the selected order's upper tolerance and source; optional "
            "min_artwork_gap_mm (submitted-artwork minimum, gates the nominal case) and "
            "min_finished_gap_mm (confirmed finished-gap minimum, gates the upper case)"
        ),
    )
    parser.add_argument("--project", type=Path, help="Use this project's native clearance rules")
    parser.add_argument(
        "--allow-default-rules",
        action="store_true",
        help="Use KiCad defaults if the board has no rule sidecars",
    )
    parser.add_argument(
        "--state",
        action="append",
        default=[],
        metavar="NAME=VOLTAGE_MAP.json",
        help="Named electrical state, repeatable",
    )
    parser.add_argument(
        "--pair",
        action="append",
        nargs=2,
        default=[],
        metavar=("NET_A", "NET_B"),
        help="Pair to measure in every state, repeatable. Use '<board edge>' for Edge.Cuts.",
    )
    parser.add_argument(
        "--pair-groups",
        type=Path,
        action="append",
        default=[],
        metavar="FILE",
        help="Creepage net-pair group selection, repeatable and combinable with --pair",
    )
    parser.add_argument("--standard", choices=("iec60664", "iec62368"), default="iec60664")
    parser.add_argument("--pollution-degree", type=int, choices=(1, 2, 3), default=2)
    parser.add_argument("--material-group", choices=("I", "II", "IIIa", "IIIb"), default="IIIa")
    parser.add_argument(
        "--insulation", choices=("basic", "supplementary", "reinforced"), default="basic"
    )
    parser.add_argument("--overvoltage-category", choices=("I", "II", "III", "IV"), default="II")
    parser.add_argument(
        "--order-thickness-mm", type=float, help="Purchased board thickness for cross-face paths"
    )
    parser.add_argument(
        "--mask-registration-mm",
        type=float,
        default=None,
        metavar="MM",
        help="Optional finite, nonnegative radial mask-registration allowance in mm for "
        "reinforcement strip-backing envelopes (default: omitted; no registration assumption)",
    )


def run(args) -> int:
    from kicad_tools.cli.kicad_toolchain import KiCadEnvironmentError
    from kicad_tools.creepage.engine import load_voltage_sidecar
    from kicad_tools.creepage.finished_width import screen
    from kicad_tools.creepage.pair_groups import load_group_pairs

    try:
        states = {}
        for arg in args.state:
            name, sep, file = arg.partition("=")
            if not sep or not name.strip() or not file or name in states:
                raise ValueError(
                    "Each --state requires a unique name and a voltage-map file, NAME=FILE"
                )
            states[name] = load_voltage_sidecar(file)
        pairs = [tuple(pair) for pair in args.pair]
        for group_file in args.pair_groups:
            try:
                pairs.extend(load_group_pairs(group_file))
            except (OSError, ValueError) as exc:
                raise ValueError(f"--pair-groups {group_file}: {exc}") from exc
        if bool(states) != bool(pairs):
            raise ValueError(
                "Electrical screening requires --state and a --pair or --pair-groups selection"
            )
        order = json.loads(args.order.read_bytes()) if args.order is not None else None
        if args.order is not None and not isinstance(order, dict):
            raise ValueError("--order requires a JSON object")
        receipt = screen(
            args.pcb,
            args.mfr,
            order,
            states,
            pairs,
            project=args.project,
            upper_board=args.upper_board,
            allow_default_rules=args.allow_default_rules,
            mask_registration_mm=args.mask_registration_mm,
            standard=args.standard,
            pollution_degree=args.pollution_degree,
            material_group=args.material_group,
            insulation=args.insulation,
            overvoltage_category=args.overvoltage_category,
            order_thickness_mm=args.order_thickness_mm,
        )
        output = json.dumps(receipt, indent=2, allow_nan=False)
    except (OSError, ValueError, KiCadEnvironmentError) as exc:
        print(f"finished-width: {exc}", file=sys.stderr)
        return 2
    print(output)
    return 0 if receipt["passed"] else 1
