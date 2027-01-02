"""Lock or unlock footprints in a PCB by reference designator.

Sets KiCad's ``(locked yes)`` attribute on footprints so the anchor-weight
recipe (``kct optimize-placement --anchor-weight 1.0 --allow-infeasible``)
can identify perimeter anchors.  Without a CLI knob, agents previously had
to hand-edit the .kicad_pcb s-expression.

Two selection modes are supported:

* ``--refs J1,J2,...`` — explicit comma-separated reference designators.
* ``--all-perimeter`` — every footprint whose bounding box touches the
  Edge.Cuts board outline (within a small tolerance).

Mirror command ``unlock-footprints`` clears the attribute using the same
selection semantics.

Locking an already-locked footprint (or unlocking an unlocked one) is a
no-op; the command remains idempotent.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

# Default tolerance (mm) used when checking whether a footprint bbox
# touches the board outline rectangle.  Real PCBs typically place
# mounting holes and edge connectors 1-3 mm inboard for clearance, so a
# generous default makes ``--all-perimeter`` useful for the anchor-weight
# recipe.  Override with ``--perimeter-margin``.
_PERIMETER_TOUCH_TOLERANCE_MM = 2.0

# Absorbs floating-point roundoff so the margin stays inclusive.  Far below
# KiCad's 1 nm (1e-6 mm) coordinate unit, so it never admits a pad that is
# really outside the margin.
_ROUNDOFF_MM = 1e-9


def run_lock_footprints(
    pcb_path: Path,
    refs: list[str] | None = None,
    all_perimeter: bool = False,
    perimeter_margin: float | None = None,
    unlock: bool = False,
    dry_run: bool = False,
    output_path: Path | None = None,
    output_format: str = "text",
) -> int:
    """Lock (or unlock) footprints in a PCB file.

    Args:
        pcb_path: Path to .kicad_pcb file.
        refs: Reference designators to lock/unlock (e.g. ["J1", "J2"]).
        all_perimeter: If True, target all footprints whose bbox touches
            the board edge.  Mutually exclusive with ``refs``.
        perimeter_margin: Tolerance in mm for the "touches the board
            edge" test.  Defaults to ``_PERIMETER_TOUCH_TOLERANCE_MM``
            when None.  Only meaningful with ``all_perimeter=True``.
        unlock: If True, clear the locked flag instead of setting it.
        dry_run: Preview changes without writing.
        output_path: Alternative output path for the modified PCB.
        output_format: "text" or "json".

    Returns:
        Exit code (0 success, 1 error).
    """
    from kicad_tools.schema.pcb import PCB

    op = "unlock" if unlock else "lock"

    if not refs and not all_perimeter:
        _print_error(
            "Either --refs or --all-perimeter is required",
            output_format,
        )
        return 1

    if refs and all_perimeter:
        _print_error(
            "--refs and --all-perimeter are mutually exclusive",
            output_format,
        )
        return 1

    try:
        pcb = PCB.load(pcb_path)
    except Exception as e:
        _print_error(f"Failed to load PCB: {e}", output_format)
        return 1

    # Resolve target reference list
    target_refs: list[str]
    if all_perimeter:
        tol = perimeter_margin if perimeter_margin is not None else _PERIMETER_TOUCH_TOLERANCE_MM
        target_refs = _find_perimeter_footprints(pcb, tolerance_mm=tol)
        if not target_refs:
            _print_error(
                "No footprints found touching the board edge (is there an Edge.Cuts outline?)",
                output_format,
            )
            return 1
    else:
        assert refs is not None
        target_refs = list(refs)

    # Validate all references exist before any modification
    missing: list[str] = []
    for ref in target_refs:
        if pcb.get_footprint(ref) is None:
            missing.append(ref)
    if missing:
        _print_error(
            f"Footprint(s) not found in PCB: {', '.join(missing)}",
            output_format,
        )
        return 1

    changes: list[dict] = []
    new_state = not unlock  # True if locking, False if unlocking
    for ref in target_refs:
        fp = pcb.get_footprint(ref)
        assert fp is not None  # validated above
        old_state = bool(getattr(fp, "locked", False))
        changes.append(
            {
                "reference": ref,
                "footprint": fp.name,
                "was_locked": old_state,
                "now_locked": new_state,
                "changed": old_state != new_state,
            }
        )

    n_changed = sum(1 for c in changes if c["changed"])

    result = {
        "pcb": str(pcb_path),
        "operation": op,
        "dry_run": dry_run,
        "selection": "all-perimeter" if all_perimeter else "refs",
        "targets": target_refs,
        "changes": changes,
        "n_changed": n_changed,
        "written": False,
    }

    if not dry_run and n_changed > 0:
        for ref in target_refs:
            fp = pcb.get_footprint(ref)
            assert fp is not None
            # Idempotent: only assign when actually changing state.  This
            # avoids invoking __setattr__ rebuild work on no-ops.
            if bool(getattr(fp, "locked", False)) != new_state:
                fp.locked = new_state

        save_path = output_path or pcb_path
        result["output"] = str(save_path)
        try:
            pcb.save(save_path)
        except Exception as e:
            _print_error(f"Failed to save PCB: {e}", output_format)
            return 1
        result["written"] = True

    if output_format == "json":
        print(json.dumps(result, indent=2))
    else:
        label = f"PCB {'Unlock' if unlock else 'Lock'} Footprints{' (dry run)' if dry_run else ''}"
        print(label)
        print(f"  PCB: {pcb_path}")
        print(f"  Selection: {result['selection']}")
        print(f"  Targets: {len(target_refs)} footprint(s)")
        print()
        for c in changes:
            mark = "*" if c["changed"] else " "
            print(
                f"  {mark} {c['reference']} ({c['footprint']}): "
                f"locked {c['was_locked']} -> {c['now_locked']}"
            )
        print()
        if dry_run:
            print(f"  Would change {n_changed} footprint(s)")
        elif n_changed == 0:
            print("  No changes needed (already in desired state)")
        else:
            print(f"  Changed {n_changed} footprint(s)")
            print(f"  Saved to: {result.get('output', pcb_path)}")

    return 0


def _find_perimeter_footprints(
    pcb,
    tolerance_mm: float = _PERIMETER_TOUCH_TOLERANCE_MM,
) -> list[str]:
    """Return refs of footprints whose bbox touches the board outline.

    A footprint's bounding box reaches the margin of the axis-aligned
    Edge.Cuts box as soon as any one pad reaches it.
    """
    from kicad_tools.validate.clearance_shapes import pad_shape, shape_extent_bounds

    outline = pcb.get_board_outline()
    if not outline:
        return []

    xs = [p[0] for p in outline]
    ys = [p[1] for p in outline]
    margin = tolerance_mm + _ROUNDOFF_MM
    left, right = min(xs) + margin, max(xs) - margin
    top, bottom = min(ys) + margin, max(ys) - margin

    perimeter_refs: list[str] = []
    for fp in pcb.footprints:
        for pad in fp.pads:
            shape = pad_shape(pad, fp)
            bounds = shape_extent_bounds(shape)
            if bounds is None:
                # Degenerate pads have no copper extent. Keep their nominal size.
                hw, hh = pad.size[0] / 2, pad.size[1] / 2
                bounds = (shape.cx - hw, shape.cy - hh, shape.cx + hw, shape.cy + hh)
            min_x, min_y, max_x, max_y = bounds
            if min_x <= left or max_x >= right or min_y <= top or max_y >= bottom:
                perimeter_refs.append(fp.reference)
                break

    return perimeter_refs


def _print_error(message: str, output_format: str) -> None:
    """Print an error in the appropriate format."""
    if output_format == "json":
        print(json.dumps({"error": message}, indent=2))
    else:
        print(f"Error: {message}", file=sys.stderr)
