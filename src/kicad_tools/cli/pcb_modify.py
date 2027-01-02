#!/usr/bin/env python3
"""
Modify KiCad PCB files.

Provides commands to move components, update footprints, and make other changes.

Usage:
    python3 pcb-modify.py <pcb.kicad_pcb> <command> [options]

Commands:
    move <ref> <x> <y>      Move component to new position
    rotate <ref> <angle>    Rotate component by angle (degrees)
    flip <ref>              Flip component to opposite layer
    update-value <ref> <value>  Update component value
    rename <old> <new>      Rename component reference
    delete-traces <net>     Delete all traces on a net

Options:
    --dry-run               Show changes without applying
    -o, --output <file>     Write to new file instead of modifying in place

Examples:
    python3 pcb-modify.py board.kicad_pcb move U1 100 50
    python3 pcb-modify.py board.kicad_pcb rotate U1 90
    python3 pcb-modify.py board.kicad_pcb flip U1
    python3 pcb-modify.py board.kicad_pcb update-value R1 "10k"
    python3 pcb-modify.py board.kicad_pcb rename U1 U10 --dry-run
"""

import argparse
import sys
from pathlib import Path

from kicad_tools.core.sexp_file import load_pcb, save_pcb
from kicad_tools.schema.pcb import (
    PCB,
    _is_footprint_tag,
    footprint_node_frame,
    keep_footprint_texts_upright,
    transform_footprint_text_nodes,
    transform_footprint_zone_nodes,
)
from kicad_tools.sexp import SExp


def find_footprint_sexp(sexp: SExp, reference: str) -> SExp | None:
    """Find footprint S-expression by reference."""
    for child in sexp.iter_children():
        if _is_footprint_tag(child.tag):
            for prop in child.find_children("property"):
                if prop.get_string(0) == "Reference" and prop.get_string(1) == reference:
                    return child
            # Look for fp_text with reference
            for fp_text in child.find_children("fp_text"):
                if fp_text.get_string(0) == "reference":
                    if fp_text.get_string(1) == reference:
                        return child
    return None


def cmd_move(sexp: SExp, args) -> bool:
    """Move component to new position."""
    fp = find_footprint_sexp(sexp, args.reference)
    if not fp:
        print(f"Error: Footprint '{args.reference}' not found", file=sys.stderr)
        return False

    at = fp.find_child("at")
    if not at:
        print("Error: Footprint has no position", file=sys.stderr)
        return False

    old_x = at.get_float(0) or 0.0
    old_y = at.get_float(1) or 0.0
    _rotation = at.get_float(2) or 0.0  # noqa: F841

    print(f"Moving {args.reference}:")
    print(f"  From: ({old_x:.4f}, {old_y:.4f})")
    print(f"  To:   ({args.x:.4f}, {args.y:.4f})")

    if not args.dry_run:
        old_frame = footprint_node_frame(fp)
        at.set_value(0, args.x)
        at.set_value(1, args.y)
        # Footprint-embedded zones (antenna keepouts) are stored in board
        # coordinates and must move with the footprint (Issue #6119).
        transform_footprint_zone_nodes(fp, old_frame, footprint_node_frame(fp))

    return True


def cmd_rotate(sexp: SExp, args) -> bool:
    """Rotate component by angle."""
    fp = find_footprint_sexp(sexp, args.reference)
    if not fp:
        print(f"Error: Footprint '{args.reference}' not found", file=sys.stderr)
        return False

    at = fp.find_child("at")
    if not at:
        print("Error: Footprint has no position", file=sys.stderr)
        return False

    _x = at.get_float(0) or 0.0  # noqa: F841
    _y = at.get_float(1) or 0.0  # noqa: F841
    old_rotation = at.get_float(2) or 0.0

    new_rotation = (old_rotation + args.angle) % 360

    print(f"Rotating {args.reference}:")
    print(f"  From: {old_rotation}°")
    print(f"  To:   {new_rotation}°")

    if not args.dry_run:
        old_frame = footprint_node_frame(fp)
        _set_at_angle(at, new_rotation)
        # Pad angles are board-absolute (they include the footprint
        # rotation), so they turn with the footprint; pad positions are
        # footprint-local and stay put.
        for pad in fp.find_children("pad"):
            pad_at = pad.find_child("at")
            if pad_at is not None:
                _set_at_angle(pad_at, ((pad_at.get_float(2) or 0.0) + args.angle) % 360)
        # Footprint-embedded zones (antenna keepouts) are stored in board
        # coordinates and must rotate with the footprint (Issue #6119).
        new_frame = footprint_node_frame(fp)
        transform_footprint_zone_nodes(fp, old_frame, new_frame)
        # Property/fp_text angles are board-absolute too.  A relative rotate
        # is KiCad's ``FOOTPRINT::Rotate``, which also re-uprights "keep
        # upright" texts (Issue #6126).
        transform_footprint_text_nodes(fp, old_frame, new_frame)
        keep_footprint_texts_upright(fp)

    return True


def _set_at_angle(at: SExp, angle: float) -> None:
    """Write the third ``(at x y ANGLE)`` token, adding it when absent."""
    if len(at.children) >= 3:
        at.set_value(2, angle)
    elif angle != 0:
        # ``at.values`` is a computed copy -- appending to it is a no-op.
        at.add(angle)


def cmd_flip(sexp: SExp, args) -> bool:
    """Flip component to opposite layer."""
    fp = find_footprint_sexp(sexp, args.reference)
    if not fp:
        print(f"Error: Footprint '{args.reference}' not found", file=sys.stderr)
        return False

    layer = fp.find_child("layer")
    if not layer:
        print("Error: Footprint has no layer", file=sys.stderr)
        return False

    old_layer = layer.get_string(0) or ""

    # Flip between F.Cu and B.Cu
    if old_layer == "F.Cu":
        new_layer = "B.Cu"
    elif old_layer == "B.Cu":
        new_layer = "F.Cu"
    else:
        print(f"Error: Unexpected layer '{old_layer}'", file=sys.stderr)
        return False

    print(f"Flipping {args.reference}:")
    print(f"  From: {old_layer}")
    print(f"  To:   {new_layer}")

    if not args.dry_run:
        from kicad_tools.recovery.applicator import StrategyApplicator
        from kicad_tools.recovery.types import Action, Difficulty, ResolutionStrategy, StrategyType

        # Reuse the complete KiCad-verified transform (#4560), including
        # geometric mirroring, absolute pad angles, mask/paste and cosmetics.
        # PCB retains this same tree, so all mutations reach the CLI save.
        result = StrategyApplicator().apply_strategy(
            PCB(sexp),
            ResolutionStrategy(
                type=StrategyType.MIRROR_COMPONENT,
                difficulty=Difficulty.EASY,
                confidence=1.0,
                actions=[Action(type="mirror", target=args.reference)],
            ),
        )
        if not result.success:
            print(f"Error: {result.message}", file=sys.stderr)
            return False

    return True


def cmd_update_value(sexp: SExp, args) -> bool:
    """Update component value."""
    pcb = PCB(sexp)
    fp = pcb._find_by_reference_field(args.reference)
    if fp is None:
        print(f"Error: Footprint '{args.reference}' not found", file=sys.stderr)
        return False

    # ``update_footprint_value`` reports success even when the footprint has
    # no value field to write, so that case is refused here.
    if not any(text.text_type == "value" for text in fp.texts):
        print("Error: Footprint has no value text", file=sys.stderr)
        return False

    print(f"Updating {args.reference} value:")
    print(f"  From: {fp.value}")
    print(f"  To:   {args.value}")

    if not args.dry_run and not pcb.update_footprint_value(args.reference, args.value):
        print(f"Error: Could not update the value of '{args.reference}'", file=sys.stderr)
        return False

    return True


def cmd_rename(sexp: SExp, args) -> bool:
    """Rename component reference."""
    pcb = PCB(sexp)

    # Check if new reference already exists
    if pcb._find_by_reference_field(args.new_reference) is not None:
        print(f"Error: Reference '{args.new_reference}' already exists", file=sys.stderr)
        return False

    if pcb._find_by_reference_field(args.old_reference) is None:
        print(f"Error: Footprint '{args.old_reference}' not found", file=sys.stderr)
        return False

    print("Renaming:")
    print(f"  From: {args.old_reference}")
    print(f"  To:   {args.new_reference}")

    if not args.dry_run and not pcb.update_footprint_reference(
        args.old_reference, args.new_reference
    ):
        print(
            f"Error: Could not rename '{args.old_reference}' to '{args.new_reference}'",
            file=sys.stderr,
        )
        return False

    return True


def cmd_delete_traces(sexp: SExp, args) -> bool:
    """Delete all traces on a net."""
    pcb = PCB(sexp)

    # ``strip_traces`` removes nothing for an unknown net and does not
    # complain, so that case is refused here.
    net = pcb.get_net_by_name(args.net)
    if net is None:
        print(f"Error: Net '{args.net}' not found", file=sys.stderr)
        return False

    if args.dry_run:
        # ``strip_traces`` has no preview mode; the parsed board holds the
        # per-net membership it filters on.
        segments = sum(1 for _ in pcb.segments_in_net(net.number))
        vias = sum(1 for _ in pcb.vias_in_net(net.number))
    else:
        removed = pcb.strip_traces(nets=[args.net])
        segments, vias = removed["segments"], removed["vias"]

    print(f"Deleting traces on net '{args.net}' (#{net.number}):")
    print(f"  Segments: {segments}")
    print(f"  Vias:     {vias}")

    return True


def main():
    parser = argparse.ArgumentParser(
        description="Modify KiCad PCB files",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("pcb", help="Path to .kicad_pcb file")
    parser.add_argument(
        "command",
        choices=["move", "rotate", "flip", "update-value", "rename", "delete-traces"],
        help="Command to run",
    )
    parser.add_argument("args", nargs="*", help="Command arguments")
    parser.add_argument("--dry-run", action="store_true", help="Show changes without applying")
    parser.add_argument("-o", "--output", help="Output file (default: modify in place)")

    args = parser.parse_args()

    if not Path(args.pcb).exists():
        print(f"Error: File not found: {args.pcb}", file=sys.stderr)
        sys.exit(1)

    try:
        sexp = load_pcb(args.pcb)
    except Exception as e:
        print(f"Error loading PCB: {e}", file=sys.stderr)
        sys.exit(1)

    # Parse command-specific arguments
    success = False

    if args.command == "move":
        if len(args.args) != 3:
            print("Usage: move <reference> <x> <y>", file=sys.stderr)
            sys.exit(1)
        args.reference = args.args[0]
        args.x = float(args.args[1])
        args.y = float(args.args[2])
        success = cmd_move(sexp, args)

    elif args.command == "rotate":
        if len(args.args) != 2:
            print("Usage: rotate <reference> <angle>", file=sys.stderr)
            sys.exit(1)
        args.reference = args.args[0]
        args.angle = float(args.args[1])
        success = cmd_rotate(sexp, args)

    elif args.command == "flip":
        if len(args.args) != 1:
            print("Usage: flip <reference>", file=sys.stderr)
            sys.exit(1)
        args.reference = args.args[0]
        success = cmd_flip(sexp, args)

    elif args.command == "update-value":
        if len(args.args) != 2:
            print("Usage: update-value <reference> <value>", file=sys.stderr)
            sys.exit(1)
        args.reference = args.args[0]
        args.value = args.args[1]
        success = cmd_update_value(sexp, args)

    elif args.command == "rename":
        if len(args.args) != 2:
            print("Usage: rename <old_reference> <new_reference>", file=sys.stderr)
            sys.exit(1)
        args.old_reference = args.args[0]
        args.new_reference = args.args[1]
        success = cmd_rename(sexp, args)

    elif args.command == "delete-traces":
        if len(args.args) != 1:
            print("Usage: delete-traces <net_name>", file=sys.stderr)
            sys.exit(1)
        args.net = args.args[0]
        success = cmd_delete_traces(sexp, args)

    if not success:
        sys.exit(1)

    # Save changes
    if not args.dry_run:
        output_path = args.output or args.pcb
        try:
            save_pcb(sexp, output_path)
            print(f"\nSaved to: {output_path}")
        except Exception as e:
            print(f"Error saving PCB: {e}", file=sys.stderr)
            sys.exit(1)
    else:
        print("\n(dry run - no changes made)")


if __name__ == "__main__":
    main()
