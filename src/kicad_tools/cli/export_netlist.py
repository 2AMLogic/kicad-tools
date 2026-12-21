#!/usr/bin/env python3
"""
Export and analyze schematic netlist.

Extracts connectivity information from KiCad schematics including
components, nets, and pin connections.

Usage:
    python3 scripts/kicad/export-netlist.py design.kicad_sch
    python3 scripts/kicad/export-netlist.py design.kicad_sch --format json
    python3 scripts/kicad/export-netlist.py design.kicad_sch --components
    python3 scripts/kicad/export-netlist.py design.kicad_sch --nets
    python3 scripts/kicad/export-netlist.py design.kicad_sch --component U1
    python3 scripts/kicad/export-netlist.py design.kicad_sch --net GND
"""

import argparse
import json
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

from kicad_tools.cli.runner import find_kicad_cli
from kicad_tools.operations.netlist import (
    ComponentPin,
    Netlist,
    NetlistComponent,
    NetlistNet,
    NetNode,
    SheetInfo,
)
from kicad_tools.sexp import parse_string

# The netlist model lives in ``kicad_tools.operations.netlist``.  This module
# used to carry its own copy, which kept an unfixed ``NetNode`` parser
# (Issue #11791); the names below stay importable from here for callers.
Component = NetlistComponent
Net = NetlistNet

__all__ = [
    "Component",
    "ComponentPin",
    "Net",
    "NetNode",
    "Netlist",
    "SheetInfo",
    "export_netlist",
    "load_netlist",
    "main",
    "print_components",
    "print_json",
    "print_nets",
    "print_summary",
]


def export_netlist(
    sch_path: Path,
    output_path: Path,
    kicad_cli: Path,
    format: str = "kicadsexpr",
) -> tuple[bool, str]:
    """
    Export netlist from schematic.

    Returns:
        Tuple of (success, error_message)
    """
    cmd = [
        str(kicad_cli),
        "sch",
        "export",
        "netlist",
        "--format",
        format,
        "--output",
        str(output_path),
        str(sch_path),
    ]

    try:
        # Issue #6724: a netlist left over from an earlier run must not pass
        # for this one's output when kicad-cli fails or is killed.
        output_path.unlink(missing_ok=True)
        result = subprocess.run(cmd, capture_output=True, text=True)

        if result.returncode != 0:
            from kicad_tools.drc.geometric import describe_returncode

            detail = (result.stderr or "").strip()
            return False, describe_returncode(result.returncode) + (f": {detail}" if detail else "")
        if not output_path.exists() or output_path.stat().st_size == 0:
            return False, result.stderr or "Netlist export produced no output"

        return True, ""

    except subprocess.CalledProcessError as e:
        return False, str(e)
    except FileNotFoundError as e:
        return False, f"kicad-cli not found: {e}"


def load_netlist(path: Path) -> Netlist:
    """Load and parse a netlist file."""
    text = path.read_text(encoding="utf-8")
    sexp = parse_string(text)
    return Netlist.from_sexp(sexp)


def print_summary(netlist: Netlist):
    """Print netlist summary."""
    print(f"\n{'=' * 60}")
    print("NETLIST SUMMARY")
    print(f"{'=' * 60}")

    if netlist.source_file:
        print(f"Source: {Path(netlist.source_file).name}")
    if netlist.tool:
        print(f"Tool: {netlist.tool}")
    if netlist.date:
        print(f"Date: {netlist.date}")

    print(f"\nSheets: {len(netlist.sheets)}")
    for sheet in netlist.sheets:
        title = f" - {sheet.title}" if sheet.title else ""
        print(f"  {sheet.number}. {sheet.name}{title}")

    print(f"\nComponents: {len(netlist.components)}")
    if netlist.components:
        # Group by prefix
        by_prefix = defaultdict(list)
        for comp in netlist.components:
            prefix = "".join(c for c in comp.reference if c.isalpha())
            by_prefix[prefix].append(comp)

        for prefix in sorted(by_prefix.keys()):
            comps = by_prefix[prefix]
            print(f"  {prefix}: {len(comps)}")

    print(f"\nNets: {len(netlist.nets)}")
    if netlist.nets:
        # Find key nets
        power_nets = [
            n for n in netlist.nets if n.name.startswith("+") or n.name in ("GND", "PGND", "AGND")
        ]
        signal_nets = [n for n in netlist.nets if n not in power_nets]

        if power_nets:
            print(f"  Power: {len(power_nets)}")
            for net in sorted(power_nets, key=lambda n: n.name)[:10]:
                print(f"    {net.name} ({net.connection_count} connections)")

        if signal_nets:
            print(f"  Signal: {len(signal_nets)}")
            # Show nets with most connections
            top_nets = sorted(signal_nets, key=lambda n: -n.connection_count)[:5]
            for net in top_nets:
                print(f"    {net.name} ({net.connection_count} connections)")

    if not netlist.components and not netlist.nets:
        print("\n  (No components or nets - schematic may be incomplete)")

    print(f"\n{'=' * 60}")


def print_components(netlist: Netlist, filter_ref: str | None = None):
    """Print component list."""
    components = netlist.components

    if filter_ref:
        components = [c for c in components if filter_ref.upper() in c.reference.upper()]

    if not components:
        print("No components found")
        return

    print(f"\n{'=' * 60}")
    print(f"COMPONENTS ({len(components)})")
    print(f"{'=' * 60}")

    for comp in sorted(components, key=lambda c: c.reference):
        print(f"\n{comp.reference}: {comp.value}")
        if comp.footprint:
            print(f"  Footprint: {comp.footprint}")
        if comp.lib_id:
            print(f"  Library: {comp.lib_id}")
        if comp.sheet_path:
            print(f"  Sheet: {comp.sheet_path}")

        # Show connected nets
        nets = netlist.get_component_nets(comp.reference)
        if nets:
            print(f"  Nets ({len(nets)}):")
            for net in nets[:10]:
                pins = [n.pin for n in net.nodes if n.reference == comp.reference]
                print(f"    {net.name}: pins {', '.join(pins)}")
            if len(nets) > 10:
                print(f"    ... and {len(nets) - 10} more")


def print_nets(netlist: Netlist, filter_name: str | None = None):
    """Print net list."""
    nets = netlist.nets

    if filter_name:
        nets = [n for n in nets if filter_name.upper() in n.name.upper()]

    if not nets:
        print("No nets found")
        return

    print(f"\n{'=' * 60}")
    print(f"NETS ({len(nets)})")
    print(f"{'=' * 60}")

    for net in sorted(nets, key=lambda n: n.name):
        print(f"\n{net.name} (code {net.code})")
        print(f"  Connections: {net.connection_count}")
        for node in net.nodes:
            func = f" ({node.pin_function})" if node.pin_function else ""
            ptype = f" [{node.pin_type}]" if node.pin_type else ""
            print(f"    {node.reference}.{node.pin}{func}{ptype}")


def print_json(netlist: Netlist):
    """Print netlist as JSON."""
    output = {
        "source": netlist.source_file,
        "tool": netlist.tool,
        "date": netlist.date,
        "sheets": [
            {
                "number": s.number,
                "name": s.name,
                "path": s.path,
                "title": s.title,
                "source": s.source,
            }
            for s in netlist.sheets
        ],
        "components": [
            {
                "reference": c.reference,
                "value": c.value,
                "footprint": c.footprint,
                "lib_id": c.lib_id,
                "sheet_path": c.sheet_path,
                "properties": c.properties,
            }
            for c in netlist.components
        ],
        "nets": [
            {
                "code": n.code,
                "name": n.name,
                "connections": n.connection_count,
                "nodes": [
                    {
                        "reference": node.reference,
                        "pin": node.pin,
                        "pin_function": node.pin_function,
                        "pin_type": node.pin_type,
                    }
                    for node in n.nodes
                ],
            }
            for n in netlist.nets
        ],
    }

    print(json.dumps(output, indent=2))


def main():
    parser = argparse.ArgumentParser(
        description="Export and analyze schematic netlist",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument(
        "schematic", nargs="?", type=Path, help="Path to KiCad schematic file (.kicad_sch)"
    )
    parser.add_argument(
        "--format",
        "-f",
        choices=["summary", "json", "components", "nets"],
        default="summary",
        help="Output format (default: summary)",
    )
    parser.add_argument(
        "--component",
        "-c",
        type=str,
        metavar="REF",
        help="Filter/show specific component by reference",
    )
    parser.add_argument(
        "--net", "-n", type=str, metavar="NAME", help="Filter/show specific net by name"
    )
    parser.add_argument("--output", "-o", type=Path, help="Save netlist to file (instead of temp)")
    parser.add_argument(
        "--keep-netlist", action="store_true", help="Keep the exported netlist file"
    )

    # Shortcut flags
    parser.add_argument(
        "--components",
        action="store_true",
        help="Show component list (same as --format components)",
    )
    parser.add_argument("--nets", action="store_true", help="Show net list (same as --format nets)")
    parser.add_argument("--json", action="store_true", help="Output JSON (same as --format json)")

    args = parser.parse_args()

    # Handle shortcut flags
    if args.components:
        args.format = "components"
    elif args.nets:
        args.format = "nets"
    elif args.json:
        args.format = "json"

    # If component or net filter specified, switch to appropriate format
    if args.component and args.format == "summary":
        args.format = "components"
    if args.net and args.format == "summary":
        args.format = "nets"

    # Validate schematic path
    if not args.schematic:
        parser.print_help()
        print("\nError: No schematic file specified")
        return 1

    if not args.schematic.exists():
        print(f"Error: Schematic not found: {args.schematic}")
        return 1

    # Find kicad-cli
    kicad_cli = find_kicad_cli()
    if not kicad_cli:
        print("Error: kicad-cli not found")
        print("Install KiCad 8 from: https://www.kicad.org/download/")
        return 1

    # Export netlist
    output_path = args.output or (
        args.schematic.parent / f"{args.schematic.stem}-netlist.kicad_net"
    )

    print(f"Exporting netlist from: {args.schematic.name}")
    success, error = export_netlist(args.schematic, output_path, kicad_cli)

    if not success:
        print(f"Error exporting netlist: {error}")
        return 1

    # Parse netlist
    try:
        netlist = load_netlist(output_path)
    except Exception as e:
        print(f"Error parsing netlist: {e}")
        return 1

    # Output
    if args.format == "json":
        print_json(netlist)
    elif args.format == "components":
        print_components(netlist, args.component)
    elif args.format == "nets":
        print_nets(netlist, args.net)
    else:
        print_summary(netlist)

    # Cleanup
    if not args.keep_netlist and not args.output and output_path.exists():
        output_path.unlink()

    return 0


if __name__ == "__main__":
    sys.exit(main())
