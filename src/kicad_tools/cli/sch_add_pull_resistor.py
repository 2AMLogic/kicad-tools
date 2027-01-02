#!/usr/bin/env python3
"""
Add a pull-up or pull-down resistor to a schematic pin.

Composite command that places a resistor, a power/ground symbol, and wires
connecting the resistor between the target IC pin and the power rail.

Usage:
    kct sch add-pull-resistor board.kicad_sch \\
        --ref U5 --pin 25 --direction up --value 10k --power-net +3.3VA
    kct sch add-pull-resistor board.kicad_sch \\
        --ref U1 --pin 3 --direction down --value 10k --power-net GNDD
    kct sch add-pull-resistor board.kicad_sch \\
        --ref U5 --pin 25 --direction up --value 10k --dry-run

Options:
    --ref <reference>      Symbol reference of target IC (e.g., U5)
    --pin <pin>            Pin number on target IC (e.g., 25)
    --direction <up|down>  Pull-up (power) or pull-down (ground)
    --value <value>        Resistor value (e.g., 10k)
    --power-net <net>      Power/ground net name (default: +3.3V for up, GND for down)
    --reference <ref>      Explicit reference for the new resistor (default: R?)
    --footprint <fp>       Resistor footprint (default: Resistor_SMD:R_0402_1005Metric)
    --offset <mm>          Distance from IC pin to resistor center (default: 5.08)
    --lib-path <path>      Library search path (repeatable)
    --lib <file>           Specific library file (repeatable)
    --dry-run              Preview without modifying
    --backup               Create backup before writing
    --force                Place even if collision detected
"""

from __future__ import annotations

import argparse
import math
import shutil
import sys
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from kicad_tools.cli.sch_json import add_format_flag, record, run_with_json_summary
from kicad_tools.cli.sch_wire_common import resolve_placed_pin, resolve_symbol_pins
from kicad_tools.exceptions import FileNotFoundError as KiCadFileNotFoundError
from kicad_tools.schema import LibraryManager, LibrarySymbol, Schematic, SheetPin
from kicad_tools.schema.instances import build_instance_path, find_project_name
from kicad_tools.schema.wire import Wire
from kicad_tools.schematic.grid import snap_to_grid

Point = tuple[float, float]


@dataclass
class PlannedAction:
    """An action the command will take, for reporting."""

    kind: str  # "symbol", "power", "wire", "junction", "embed"
    description: str


@dataclass(frozen=True)
class _Placement:
    """Positions and wires for one candidate column, checked and saved as is."""

    resistor: Point
    power: Point
    wires: list[tuple[Point, Point]]


def _cross(o: tuple[float, float], a: tuple[float, float], b: tuple[float, float]) -> float:
    """Return cross product of vectors (a - o) and (b - o)."""
    return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])


def _on_segment(
    p: tuple[float, float],
    q: tuple[float, float],
    r: tuple[float, float],
) -> bool:
    """Check if point q lies on segment pr (assuming collinear)."""
    return (
        min(p[0], r[0]) <= q[0] + 1e-9
        and q[0] <= max(p[0], r[0]) + 1e-9
        and min(p[1], r[1]) <= q[1] + 1e-9
        and q[1] <= max(p[1], r[1]) + 1e-9
    )


def _segments_intersect(
    p1: tuple[float, float],
    p2: tuple[float, float],
    p3: tuple[float, float],
    p4: tuple[float, float],
    *,
    exclude_endpoints: bool = True,
) -> bool:
    """Test whether two line segments (p1-p2) and (p3-p4) intersect.

    Uses the standard cross-product orientation test.  When
    *exclude_endpoints* is True (default), touching only at shared
    endpoints is **not** considered an intersection. Electrical contact
    checks must include shared endpoints.
    """
    d1 = _cross(p3, p4, p1)
    d2 = _cross(p3, p4, p2)
    d3 = _cross(p1, p2, p3)
    d4 = _cross(p1, p2, p4)

    if ((d1 > 0 and d2 < 0) or (d1 < 0 and d2 > 0)) and (
        (d3 > 0 and d4 < 0) or (d3 < 0 and d4 > 0)
    ):
        return True  # proper crossing -- segments straddle each other

    # Collinear / endpoint-on-segment cases
    eps = 1e-9
    if abs(d1) < eps and _on_segment(p3, p1, p4):
        if exclude_endpoints and (_pt_eq(p1, p3) or _pt_eq(p1, p4)):
            return False
        return True
    if abs(d2) < eps and _on_segment(p3, p2, p4):
        if exclude_endpoints and (_pt_eq(p2, p3) or _pt_eq(p2, p4)):
            return False
        return True
    if abs(d3) < eps and _on_segment(p1, p3, p2):
        if exclude_endpoints and (_pt_eq(p3, p1) or _pt_eq(p3, p2)):
            return False
        return True
    if abs(d4) < eps and _on_segment(p1, p4, p2):
        if exclude_endpoints and (_pt_eq(p4, p1) or _pt_eq(p4, p2)):
            return False
        return True

    return False


def _pt_eq(a: tuple[float, float], b: tuple[float, float], tol: float = 0.01) -> bool:
    """Check approximate point equality."""
    return abs(a[0] - b[0]) < tol and abs(a[1] - b[1]) < tol


def _other_pin_positions(
    sch: Schematic, lib_manager: LibraryManager, target_pin: Point
) -> list[tuple[Point, str]]:
    """Resolve symbol and sheet pins once, excluding any stacked on the target."""
    found: list[tuple[Point, str]] = []
    for symbol in sch.symbols:
        pins = resolve_symbol_pins(symbol, lib_manager)
        if pins is None:
            continue
        for number, pos in pins.positions.items():
            found.append((pos, f"pin {symbol.reference}.{number}"))
    # A sheet pin carries a net from its child sheet. Schematic.sheets omits them.
    for sheet in sch.sexp.find_all("sheet"):
        for node in sheet.find_all("pin"):
            sheet_pin = SheetPin.from_sexp(node)
            found.append((sheet_pin.position, f"sheet pin '{sheet_pin.name}'"))
    return [(pos, name) for pos, name in found if not _pt_eq(pos, target_pin, tol=1e-6)]


def _check_wire_path_crossings(
    sch: Schematic,
    wire_start: Point,
    wire_end: Point,
    *,
    target_pin: Point | None = None,
    other_pins: Sequence[tuple[Point, str]] = (),
) -> list[str]:
    """Report contacts with wires, labels and pins, including both ends.

    An existing wire endpoint or label at the target pin is already on
    the intended net. A bend is a new connection point.
    """
    warnings: list[str] = []
    path_wire = Wire(start=wire_start, end=wire_end)
    allow_start = target_pin is not None and _pt_eq(wire_start, target_pin, tol=1e-6)

    for existing in sch.wires:
        if allow_start and wire_start in (existing.start, existing.end):
            continue
        if _segments_intersect(
            wire_start, wire_end, existing.start, existing.end, exclude_endpoints=False
        ):
            warnings.append(
                f"Wire path ({wire_start[0]:.2f},{wire_start[1]:.2f})->"
                f"({wire_end[0]:.2f},{wire_end[1]:.2f}) crosses existing wire "
                f"({existing.start[0]:.2f},{existing.start[1]:.2f})->"
                f"({existing.end[0]:.2f},{existing.end[1]:.2f})"
            )

    for kind, labels in (
        ("label", sch.labels),
        ("global label", sch.global_labels),
        ("hierarchical label", sch.hierarchical_labels),
    ):
        for label in labels:
            if allow_start and label.position == wire_start:
                continue
            if path_wire.contains_point(label.position):
                warnings.append(
                    f"Wire path crosses {kind} '{label.text}' at "
                    f"({label.position[0]:.2f},{label.position[1]:.2f})"
                )

    for pos, name in other_pins:
        if path_wire.contains_point(pos):
            warnings.append(f"Wire path touches {name} at ({pos[0]:.2f},{pos[1]:.2f})")

    return warnings


def _plan_placement(resistor: LibrarySymbol, position: Point, pin_pos: Point) -> _Placement:
    """Plan the resistor at *position*, using the pins its symbol really has.

    The pin nearest the target takes the signal and the other takes the
    power symbol. The signal wire bends level with the target when the
    resistor pin is in another column.
    """
    pins = resistor.get_all_pin_positions(position, snap_to_grid=False)
    signal, power = sorted(
        # KiCad stores schematic coordinates to 0.0001 mm.
        ((round(pins[n][0], 4), round(pins[n][1], 4)) for n in ("1", "2")),
        key=lambda pos: math.dist(pos, pin_pos),
    )
    corner = (signal[0], pin_pos[1])
    wires = [(corner, signal)]
    if corner != pin_pos:
        wires.insert(0, (pin_pos, corner))
    # The power symbol sits on the resistor pin. The zero-length segment
    # puts that contact through the same check as the signal wires.
    wires.append((power, power))
    return _Placement(position, power, wires)


def _detour_columns(
    pin_x: float, ic_center_x: float, grid: float = 1.27, max_steps: int = 4
) -> Iterator[float]:
    """Yield nearby columns, trying the side away from *ic_center_x* first."""
    primary_dir = 1.0 if pin_x >= ic_center_x else -1.0
    for step in range(1, max_steps + 1):
        for direction in (primary_dir, -primary_dir):
            yield snap_to_grid(pin_x + direction * step * grid)


def _setup_lib_manager(
    sch: Schematic,
    lib_paths: list[str] | None,
    libs: list[str] | None,
) -> LibraryManager:
    """Create and configure a LibraryManager with embedded + external sources."""
    lib_manager = LibraryManager()

    if lib_paths:
        for lp in lib_paths:
            lib_manager.add_search_path(lp)

    if libs:
        for lib_file in libs:
            lib_manager.load_library(lib_file)

    # Load symbols already embedded in the schematic
    lib_manager.load_embedded(sch)

    return lib_manager


def _auto_reference(sch: Schematic) -> str:
    """Return next available R reference by scanning existing resistors.

    Scans all symbols in the schematic for references matching 'R<number>',
    then returns 'R<max+1>'. Falls back to 'R1' if no numbered resistors exist.
    """
    max_n = 0
    for sym in sch.symbols:
        ref = sym.reference or ""
        if ref.startswith("R") and len(ref) > 1 and ref[1:].isdigit():
            n = int(ref[1:])
            if n > max_n:
                max_n = n
    return f"R{max_n + 1}"


def _check_collisions(
    sch: Schematic,
    positions: list[tuple[float, float]],
    tolerance: float = 2.54,
) -> list[str]:
    """Check if any existing symbol is within tolerance of the planned positions.

    Returns a list of warning messages for each collision found.
    """
    warnings = []
    for sym in sch.symbols:
        sx, sy = sym.position
        for px, py in positions:
            dist = ((sx - px) ** 2 + (sy - py) ** 2) ** 0.5
            if dist < tolerance:
                warnings.append(
                    f"Nearby component {sym.reference} at ({sx:.2f}, {sy:.2f}) "
                    f"is {dist:.2f}mm from planned position ({px:.2f}, {py:.2f})"
                )
    return warnings


def run_add_pull_resistor(args) -> int:
    """Execute the add-pull-resistor command.

    1. Load schematic
    2. Resolve IC pin position (--ref, --pin)
    3. Compute resistor and power-symbol positions
    4. Auto-assign reference if --reference not given
    5. Embed library symbols if needed (Device:R, power:<net>)
    6. Plan: symbol, power, wire x2, junctions
    7. Dry-run report or apply + save
    """
    schematic_path = Path(args.schematic)

    try:
        sch = Schematic.load(schematic_path)
    except (FileNotFoundError, KiCadFileNotFoundError):
        print(f"Error: Schematic not found: {schematic_path}", file=sys.stderr)
        return 1

    # Set up library manager
    lib_manager = _setup_lib_manager(
        sch,
        getattr(args, "lib_paths", None),
        getattr(args, "libs", None),
    )

    # --- Resolve target pin position ---
    placed_pin = resolve_placed_pin(sch, lib_manager, args.ref, args.pin)
    if placed_pin is None:
        # Determine whether the ref or pin is invalid for a better error
        symbol = sch.get_symbol(args.ref)
        if symbol is None:
            print(
                f"Error: Symbol reference '{args.ref}' not found in schematic",
                file=sys.stderr,
            )
        else:
            print(
                f"Error: Pin '{args.pin}' not found on {args.ref}",
                file=sys.stderr,
            )
        return 1

    ic_symbol, pin_pos = placed_pin
    pin_x, pin_y = pin_pos

    # --- Compute geometry ---
    offset = getattr(args, "offset", 5.08) or 5.08
    direction = args.direction

    # Determine power net name
    power_net = getattr(args, "power_net", None)
    if power_net is None:
        power_net = "+3.3V" if direction == "up" else "GND"

    # Resistor lib_id
    resistor_lib_id = "Device:R"

    # The resistor goes above the pin for a pull-up and below it for a
    # pull-down, with the power symbol on its far pin. KiCad screen
    # coordinates increase downward.
    ic_pin_snapped = (snap_to_grid(pin_x), snap_to_grid(pin_y))
    res_y = snap_to_grid(pin_y - offset if direction == "up" else pin_y + offset)
    res_rotation = 0.0
    power_rotation = 0.0 if direction == "up" else 180.0

    # --- Resolve the resistor symbol ---
    # We need the Device:R library symbol to compute pin positions
    resistor_lib_sym = lib_manager.get_symbol(resistor_lib_id)
    need_embed_resistor = sch.get_lib_symbol(resistor_lib_id) is None

    if resistor_lib_sym is None:
        print(
            f"Error: Library symbol '{resistor_lib_id}' not found. "
            "Use --lib-path or --lib to specify library sources, "
            "or ensure it is embedded in the schematic.",
            file=sys.stderr,
        )
        return 1

    if not {"1", "2"} <= {pin.number for pin in resistor_lib_sym.pins}:
        print(
            "Error: Device:R does not have expected pins 1 and 2",
            file=sys.stderr,
        )
        return 1

    # --- Auto-assign reference ---
    reference = getattr(args, "reference", None)
    if not reference:
        reference = _auto_reference(sch)

    # --- Footprint ---
    footprint = getattr(args, "footprint", None) or "Resistor_SMD:R_0402_1005Metric"

    # --- Value ---
    value = args.value

    # --- Choose a column whose wires and power contact touch no other net ---
    force = getattr(args, "force", False)
    placement = _plan_placement(resistor_lib_sym, (ic_pin_snapped[0], res_y), ic_pin_snapped)
    rerouted = False

    if not force:
        other_pins = _other_pin_positions(sch, lib_manager, pin_pos)

        def contacts(candidate: _Placement) -> list[str]:
            return [
                warning
                for start, end in candidate.wires
                for warning in _check_wire_path_crossings(
                    sch, start, end, target_pin=pin_pos, other_pins=other_pins
                )
            ]

        if obstructions := contacts(placement):
            detours = (
                _plan_placement(resistor_lib_sym, (x, res_y), ic_pin_snapped)
                for x in _detour_columns(ic_pin_snapped[0], ic_symbol.position[0])
            )
            clear = next((detour for detour in detours if not contacts(detour)), None)
            if clear is None:
                for warning in obstructions:
                    print(f"Error: {warning}", file=sys.stderr)
                print(
                    "Error: Cannot find a clear wire path. "
                    "Use --force to place anyway (may create net shorts).",
                    file=sys.stderr,
                )
                return 1

            placement = clear
            rerouted = True
            print(
                f"Note: Rerouted wire via L-shape at x={placement.resistor[0]:.2f} "
                f"to avoid existing wires, labels or pins",
                file=sys.stderr,
            )

        for warning in _check_collisions(sch, [placement.resistor, placement.power]):
            print(f"Warning: {warning}", file=sys.stderr)

    res_x, res_y = placement.resistor
    power_x, power_y = placement.power

    # --- Plan actions ---
    planned: list[PlannedAction] = []

    # Embed resistor symbol if needed
    if need_embed_resistor:
        planned.append(PlannedAction("embed", f"Embed library definition for {resistor_lib_id}"))

    # Embed power symbol if needed
    power_lib_id = f"power:{power_net}"
    need_embed_power = sch.get_lib_symbol(power_lib_id) is None
    power_lib_sym = lib_manager.get_symbol(power_lib_id)

    if need_embed_power:
        if power_lib_sym is None:
            print(
                f"Error: Library symbol '{power_lib_id}' not found. "
                "Use --lib-path or --lib to specify library sources.",
                file=sys.stderr,
            )
            return 1
        planned.append(PlannedAction("embed", f"Embed library definition for {power_lib_id}"))

    # Place resistor
    planned.append(
        PlannedAction(
            "symbol",
            f"Place {resistor_lib_id} as {reference} (value={value!r},"
            f" footprint={footprint!r}) at ({res_x:.2f}, {res_y:.2f})",
        )
    )

    # Place power/ground symbol
    planned.append(
        PlannedAction(
            "power",
            f"Place power symbol {power_net} at ({power_x:.2f}, {power_y:.2f})",
        )
    )

    # Wire segments
    for seg_start, seg_end in placement.wires:
        planned.append(
            PlannedAction(
                "wire",
                f"Wire from ({seg_start[0]:.2f}, {seg_start[1]:.2f})"
                f" to ({seg_end[0]:.2f}, {seg_end[1]:.2f})",
            )
        )

    record(
        target={"reference": args.ref, "pin": args.pin, "position": [pin_pos[0], pin_pos[1]]},
        resistor={
            "reference": reference,
            "value": value,
            "direction": direction,
            "position": [res_x, res_y],
        },
        power_net=power_net,
        rerouted=rerouted,
        planned=[{"kind": a.kind, "description": a.description} for a in planned],
        placed=False,
    )

    # --- Report planned actions ---
    if args.dry_run:
        print("DRY RUN - No changes will be made")
        print("=" * 60)

    print(f"Planned actions ({len(planned)}):")
    for action in planned:
        print(f"  [{action.kind}] {action.description}")

    if args.dry_run:
        return 0

    # --- Create backup if requested ---
    if args.backup:
        backup_path = f"{schematic_path}.backup-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
        shutil.copy2(schematic_path, backup_path)
        record(backup=backup_path)
        print(f"Backup created: {backup_path}")

    # --- Apply changes ---

    # 1. Embed library symbols if needed
    if need_embed_resistor and resistor_lib_sym is not None:
        if resistor_lib_sym.name != resistor_lib_id:
            resistor_lib_sym.name = resistor_lib_id
        sch.embed_lib_symbol(resistor_lib_sym)

    if need_embed_power and power_lib_sym is not None:
        if power_lib_sym.name != power_lib_id:
            power_lib_sym.name = power_lib_id
        sch.embed_lib_symbol(power_lib_sym)

    # 1b. Derive project name and instance path for the instances block
    project_name = find_project_name(schematic_path)
    sch_uuid = sch.uuid or ""
    instance_path = build_instance_path(schematic_path, sch_uuid) if sch_uuid else ""

    # 2. Place the resistor
    sch.add_symbol(
        lib_id=resistor_lib_id,
        reference=reference,
        value=value,
        footprint=footprint,
        position=placement.resistor,
        rotation=res_rotation,
        project_name=project_name,
        instance_path=instance_path,
    )

    # 3. Place the power/ground symbol
    sch.add_power(
        power_net,
        placement.power,
        power_rotation,
        project_name=project_name,
        instance_path=instance_path,
    )

    # 4. Add wires
    for seg_start, seg_end in placement.wires:
        if abs(seg_start[0] - seg_end[0]) > 0.01 or abs(seg_start[1] - seg_end[1]) > 0.01:
            sch.add_wire(seg_start, seg_end)

    # 5. Save
    sch.save()

    record(placed=True)

    print(f"\nPull-{direction} resistor placed successfully")
    print(f"  Reference: {reference}")
    print(f"  Value: {value}")
    print(f"  Position: ({res_x:.2f}, {res_y:.2f})")
    print(f"  Power net: {power_net}")
    if rerouted:
        print("  Route: L-shaped (rerouted to avoid existing wires, labels or pins)")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Add a pull-up or pull-down resistor to a schematic pin",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("schematic", help="Path to .kicad_sch file")
    parser.add_argument("--ref", required=True, help="Symbol reference of target IC (e.g., U5)")
    parser.add_argument("--pin", required=True, help="Pin number on target IC (e.g., 25)")
    parser.add_argument(
        "--direction",
        required=True,
        choices=["up", "down"],
        help="Pull-up (power) or pull-down (ground)",
    )
    parser.add_argument("--value", required=True, help="Resistor value (e.g., 10k)")
    parser.add_argument(
        "--power-net",
        dest="power_net",
        help="Power/ground net name (default: +3.3V for up, GND for down)",
    )
    parser.add_argument(
        "--reference",
        help="Reference designator for new resistor (default: R? auto-assign)",
    )
    parser.add_argument(
        "--footprint",
        default="Resistor_SMD:R_0402_1005Metric",
        help="Resistor footprint (default: Resistor_SMD:R_0402_1005Metric)",
    )
    parser.add_argument(
        "--offset",
        type=float,
        default=5.08,
        help="Grid distance from IC pin to resistor center in mm (default: 5.08)",
    )
    parser.add_argument("--lib-path", action="append", dest="lib_paths", help="Library search path")
    parser.add_argument("--lib", action="append", dest="libs", help="Specific library file")
    parser.add_argument("--dry-run", "-n", action="store_true", help="Preview without modifying")
    parser.add_argument("--backup", action="store_true", help="Create backup before modifying")
    parser.add_argument("--force", action="store_true", help="Place even if collision detected")

    add_format_flag(parser)

    args = parser.parse_args(argv)
    return run_with_json_summary(
        "add-pull-resistor",
        args.schematic,
        lambda: run_add_pull_resistor(args),
        output_format=args.format,
        dry_run=args.dry_run,
    )


if __name__ == "__main__":
    sys.exit(main())
