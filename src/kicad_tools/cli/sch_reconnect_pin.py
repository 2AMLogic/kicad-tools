#!/usr/bin/env python3
"""
Reconnect a component pin from one net to another.

Moves one pin and nothing else. If the pin is alone on its wires, the old
power symbol or label is replaced. If the net is shared, the pin's own wire is
removed and the rest of the net is kept. If the pin cannot be separated from
the rest of the net, the schematic is left unchanged.

Usage:
    kct sch reconnect-pin board.kicad_sch --ref C41 --pin 2 --to-net GNDD
    kct sch reconnect-pin board.kicad_sch --ref C41 --pin 2 --to-net SIG_GND --dry-run
    kct sch reconnect-pin board.kicad_sch --ref C41 --pin 2 --to-net GNDD --backup

Options:
    --ref <reference>      Symbol reference (e.g., C41)
    --pin <pin>            Pin number to reconnect
    --to-net <net>         Target net name (e.g., GNDD, SIG_GND)
    --lib-path <path>      Path to search for symbol libraries (can be repeated)
    --lib <file>           Specific library file to load (can be repeated)
    --dry-run              Show what would change without modifying
    --backup               Create backup before modifying
"""

from __future__ import annotations

import argparse
import shutil
import sys
from dataclasses import dataclass, field
from datetime import datetime
from math import copysign, dist
from pathlib import Path

from kicad_tools.cli.sch_json import add_format_flag, record, run_with_json_summary
from kicad_tools.core.geometry import point_to_segment_distance
from kicad_tools.exceptions import FileNotFoundError as KiCadFileNotFoundError
from kicad_tools.schema import LibraryManager, Schematic, SymbolInstance
from kicad_tools.schema.instances import build_instance_path, find_project_name
from kicad_tools.schema.label import PowerSymbol
from kicad_tools.schema.library import LibrarySymbol
from kicad_tools.sexp import SExp
from kicad_tools.sexp.power import (
    POWER_LIB_PREFIXES,
    is_power_flag,
    is_power_lib_symbol,
    lib_symbol_key,
)

from .sch_wire_common import _wire_start_end, resolve_placed_pin, resolve_symbol_pins

Point = tuple[float, float]
UNITS_PER_MM = 10_000


def _schematic_units(mm: float) -> int:
    """Round to the nearest 0.0001 mm, with ties away from zero."""
    return int(mm * UNITS_PER_MM + copysign(0.5, mm))


def _connection_point(point: Point) -> Point:
    """Round to KiCad schematic precision, including off-grid endpoints.

    In KiCad 10.0.9's netlist, 40.64001 mm connects to 40.64 mm but
    40.6401 mm does not. The micron buckets for proximity searches would
    merge all three.
    """

    x, y = point
    return _schematic_units(x) / UNITS_PER_MM, _schematic_units(y) / UNITS_PER_MM


@dataclass
class PlannedAction:
    """An action the command will take, for reporting."""

    kind: str  # "remove_wire", "trim_wire", "remove_symbol", "remove_label", "add_power", "add_label", "embed", "no_op"
    description: str


@dataclass(eq=False)
class WireEnds:
    """A wire and its endpoints at schematic precision."""

    node: SExp
    start: Point
    end: Point

    def other(self, point: Point) -> Point:
        return self.end if point == self.start else self.start

    def distance(self, point: Point) -> int:
        """Distance from *point* in schematic units."""
        return _schematic_units(point_to_segment_distance(*point, *self.start, *self.end))

    def nearest(self, point: Point) -> Point:
        """The point on this wire closest to *point*."""
        dx, dy = self.end[0] - self.start[0], self.end[1] - self.start[1]
        along = (point[0] - self.start[0]) * dx + (point[1] - self.start[1]) * dy
        t = min(1.0, max(0.0, along / (dx * dx + dy * dy)))
        return _connection_point((self.start[0] + t * dx, self.start[1] + t * dy))


@dataclass(eq=False)
class Anchor:
    """A point that can connect to the interior of a wire.

    A junction dot must be on the wire. A wire label can be one schematic
    unit away. Labels attached only to a symbol pin are not wire anchors.
    """

    point: Point
    reach: int

    def touches(self, wire: WireEnds) -> bool:
        return wire.distance(self.point) <= self.reach


@dataclass
class Edit:
    """The change that moves only the requested pin."""

    place: Point
    remove_wires: list[WireEnds] = field(default_factory=list)
    trim: tuple[WireEnds, Point, Point] | None = None  # wire, its old end, its new end


@dataclass
class StubTrace:
    """Everything joined to a pin on its sheet."""

    pin_pos: Point
    wires: list[WireEnds] = field(default_factory=list)
    other_wires: list[WireEnds] = field(default_factory=list)  # not joined to the pin
    other_points: set[Point] = field(default_factory=set)  # unrelated pins and wire ends
    required_ends: set[Point] = field(default_factory=set)  # keep at least one wire end here
    anchors: list[Anchor] = field(default_factory=list)
    power_symbols: dict[SExp, PowerSymbol] = field(default_factory=dict)
    labels: list[SExp] = field(default_factory=list)
    global_labels: list[SExp] = field(default_factory=list)
    others: list[str] = field(default_factory=list)  # pins etc. that must keep their net
    occupied: dict[Point, str] = field(default_factory=dict)  # attachments by position

    @property
    def names(self) -> list[tuple[str, str]]:
        """Distinct (scope, name) pairs on the net, rails first. Skip driver flags."""
        found = [("global", power.net_name) for power in self.power_symbols.values()]
        found += [("global", label.get_string(0)) for label in self.global_labels]
        found += [("local", label.get_string(0)) for label in self.labels]
        return list(dict.fromkeys((scope, name) for scope, name in found if name))

    @property
    def is_stub(self) -> bool:
        """True when only the pin would lose its net if the names were removed.

        Two different names mean the stub joins two nets elsewhere, so it has
        to stay even when no other pin is attached here.
        """
        return not self.others and len(self.names) <= 1

    def wires_at(self, point: Point) -> list[WireEnds]:
        return [wire for wire in self.wires if point in (wire.start, wire.end)]

    def edit(self, is_power: bool) -> Edit:
        """Plan the wire changes, or raise ValueError if no safe edit exists."""
        # Without a wire ending on the pin (including after isolation), a
        # replacement label belongs to the pin alone. A crossing wire is safe.
        if not self.is_stub:
            return self._isolate()
        if not self.wires_at(self.pin_pos):
            return Edit(self.pin_pos)

        # A label at a retained wire end can also join a passing wire.
        for candidate in (self._far_end(), self.pin_pos):
            if is_power or all(wire.distance(candidate) > 1 for wire in self.other_wires):
                return Edit(candidate)
        raise ValueError("No safe endpoint for the label. It would connect another wire.")

    def _far_end(self) -> Point:
        """Follow the wires from the pin to their end or first branch."""
        point, onward = self.pin_pos, self.wires_at(self.pin_pos)[:1]
        seen = {point}
        while len(onward) == 1:
            wire = onward[0]
            if wire.other(point) in seen:
                break
            point = wire.other(point)
            seen.add(point)
            onward = [w for w in self.wires_at(point) if w is not wire]
        return point

    def _isolate(self) -> Edit:
        """Remove the pin's own wire up to the first thing the net still needs."""
        edit = Edit(self.pin_pos)
        point, onward = self.pin_pos, self.wires_at(self.pin_pos)
        blocker = self.occupied.get(point)
        if blocker is None and len(onward) != 1:
            blocker = "other wires"
        # A dot matters only where it joins something. A label always does.
        anchors = [
            anchor
            for anchor in self.anchors
            if anchor.reach
            or anchor.point in self.occupied
            or sum(anchor.touches(wire) for wire in self.wires) > 1
        ]
        while blocker is None:
            wire = onward[0]
            end = wire.other(point)
            stops = [wire.nearest(anchor.point) for anchor in anchors if anchor.touches(wire)]
            stop = min(stops, key=lambda p: dist(point, p), default=end)
            if stop == self.pin_pos:
                blocker = "a label or another wire"
                break
            if stop != end:
                # Projecting a nearby label onto the wire can put the new
                # endpoint exactly on a previously unrelated pin or wire.
                if stop in self.other_points:
                    raise ValueError(
                        f"Cannot trim the wire to {stop}. It would join another pin or wire."
                    )
                edit.trim = (wire, point, stop)
                return edit
            onward = [w for w in self.wires_at(end) if w is not wire]
            if not onward and end in self.required_ends:
                raise ValueError(
                    f"Removing the last wire end at {end} would disconnect a labelled pin "
                    "from a crossing wire. Connect the pin to that wire explicitly first."
                )
            edit.remove_wires.append(wire)
            if stops or end in self.occupied or len(onward) != 1:
                return edit
            point = end
        kept = ", ".join(self.others) or " and ".join(name for _, name in self.names)
        raise ValueError(
            f"The pin shares its connection point with {blocker}, so it cannot leave "
            f"the net without disconnecting {kept}. Separate them in the schematic first."
        )


def _symbol_pins(
    schematic: Schematic, lib_manager: LibraryManager, symbol: SymbolInstance
) -> list[tuple[str, Point]]:
    """Every pin's number and exact position, including repeated numbers.

    A symbol edited on the sheet has its own definition, named by ``lib_name``.
    """
    key = lib_symbol_key(symbol._sexp, symbol.lib_id)
    if key != symbol.lib_id and (node := schematic.lib_symbol_lookup(key)) is not None:
        definition = LibrarySymbol.from_sexp(node)
    elif (pins := resolve_symbol_pins(symbol, lib_manager)) is not None:
        definition = pins.library
    else:
        return []
    return [
        (pin.number, pin.schematic_position(symbol.position, symbol.rotation, symbol.mirror, False))
        for pin in definition.get_pins_for_unit(symbol.unit)
    ]


def _at(node: SExp) -> Point | None:
    at = node.find_child("at")
    if at is None:
        return None
    x, y = at.get_float(0), at.get_float(1)
    return None if x is None or y is None else _connection_point((x, y))


def _trace_wires(
    schematic: Schematic, trace: StubTrace, pin_points: set[Point], label_points: set[Point]
) -> set[Point]:
    """Follow wires and anchors from the pin, returning the points reached."""
    pin_pos = trace.pin_pos
    untraced: list[WireEnds] = []
    for node in schematic.sexp.find_children("wire"):
        start, end = map(_connection_point, _wire_start_end(node))
        if start != end:
            untraced.append(WireEnds(node, start, end))
    endpoints = {p for wire in untraced for p in (wire.start, wire.end)}
    dots = {p for node in schematic.sexp.find_children("junction") if (p := _at(node)) is not None}

    # A label on a pin with no wire end cannot lead us onto a passing
    # wire, or vice versa. A dot still joins wires at that exact point.
    wire_labels = label_points - (pin_points - endpoints)
    loose = [Anchor(point, 1) for point in wire_labels]
    loose.extend(Anchor(point, 0) for point in dots)

    points = {pin_pos}
    pending: list[WireEnds] = []

    def reach(joined: list[WireEnds]) -> None:
        for wire in joined:
            untraced.remove(wire)
            trace.wires.append(wire)
            pending.append(wire)
            points.update((wire.start, wire.end))

    def attach(anchors: list[Anchor]) -> None:
        for anchor in anchors:
            loose.remove(anchor)
            trace.anchors.append(anchor)
            points.add(anchor.point)
            reach([wire for wire in untraced if anchor.touches(wire)])

    attach([anchor for anchor in loose if anchor.point == pin_pos])
    reach([wire for wire in untraced if pin_pos in (wire.start, wire.end)])
    while pending:
        wire = pending.pop()
        attach([anchor for anchor in loose if anchor.touches(wire)])
        ends = {wire.start, wire.end}
        reach([other for other in untraced if ends & {other.start, other.end}])
    trace.other_wires = untraced
    trace.other_points = endpoints - points

    # Removing the last wire end from a labelled pin reverses the rule
    # above. Only a dot can then keep the pin on a passing wire.
    for point in wire_labels & pin_points & points:
        for wire in trace.wires:
            if point in (wire.start, wire.end):
                continue
            gap = wire.distance(point)
            if gap == 1 or (gap == 0 and point not in dots):
                trace.required_ends.add(point)
                break
    return points


def trace_stub(
    schematic: Schematic,
    lib_manager: LibraryManager,
    target: SymbolInstance,
    pin_pos: Point,
) -> StubTrace:
    """Collect everything KiCad joins to the pin at *pin_pos* of *target*.

    Wires join at common ends, junctions and wire labels. A label directly
    on a symbol pin with no wire ending there names only that pin. A junction
    at the same point can still connect the pin to a passing wire.
    """
    pin_pos = _connection_point(pin_pos)
    trace = StubTrace(pin_pos)

    pin_points = {pin_pos}
    other_pins: list[tuple[Point, str]] = []
    power_pins: list[tuple[Point, SExp, PowerSymbol]] = []
    for symbol in schematic.symbols:
        placed = symbol._sexp
        if placed is None:
            continue
        pins = _symbol_pins(schematic, lib_manager, symbol)
        power = PowerSymbol.from_symbol_sexp(placed, schematic.lib_symbol_lookup)
        if power is not None:
            pins = pins or [("1", symbol.position)]
        for number, position in pins:
            point = _connection_point(position)
            pin_points.add(point)
            if power is not None:
                power_pins.append((point, placed, power))
            elif placed is not target._sexp or point != pin_pos:
                # Stacked pins of the same symbol always move together.
                other_pins.append((point, f"{symbol.reference} pin {number}"))

    labels = [
        (label_pos, node)
        for tag in ("label", "global_label", "hierarchical_label", "netclass_flag")
        for node in schematic.sexp.find_children(tag)
        if (label_pos := _at(node)) is not None
    ]
    points = _trace_wires(schematic, trace, pin_points, {p for p, _ in labels})

    def occupy(point: Point, item: str, *, keep: bool) -> None:
        if point not in points:
            trace.other_points.add(point)
            return
        trace.occupied.setdefault(point, item)
        if keep:
            trace.others.append(item)

    for point, node in labels:
        if point not in points:
            continue
        kind = (node.name or "").replace("_", " ")
        text = node.get_string(0)
        if kind == "label":
            trace.labels.append(node)
        elif kind == "global label":
            trace.global_labels.append(node)
        occupy(point, f"{kind} {text}", keep=kind not in ("label", "global label"))

    for point, placed, power in power_pins:
        if point in points:
            trace.power_symbols[placed] = power
        occupy(point, f"power symbol {power.net_name or power.lib_id}", keep=False)
    for point, item in other_pins:
        occupy(point, item, keep=True)

    for sheet in schematic.sexp.find_children("sheet"):
        for pin in sheet.find_children("pin"):
            at = _at(pin)
            if at is not None:
                occupy(at, f"sheet pin {pin.get_string(0)}", keep=True)
    for entry in schematic.sexp.find_children("bus_entry"):
        at, size = _at(entry), entry.find_child("size")
        if at is None or size is None:
            continue
        far = (at[0] + (size.get_float(0) or 0), at[1] + (size.get_float(1) or 0))
        for point in (at, _connection_point(far)):
            occupy(point, "bus entry", keep=True)
    return trace


def _is_power_net(name: str, schematic: Schematic) -> bool:
    """Return True if *name* corresponds to a power net.

    A net is considered a power net when the schematic embeds a ``power:`` or
    ``kicad_tools_pwr:`` symbol of that name, or the name matches common
    power-symbol naming conventions.
    """
    if is_power_flag(name):
        # A literal --to-net PWR_FLAG needs a label to name the net.
        return False
    if any(schematic.get_lib_symbol(f"{prefix}{name}") for prefix in POWER_LIB_PREFIXES):
        return True
    # Heuristic: names like GND, GNDA, GNDD, VCC, +3V3, +5V, etc.
    return name.upper().startswith(("GND", "+", "VCC", "VDD"))


def _rail_lib_id(name: str, schematic: Schematic) -> tuple[str, bool]:
    """Choose the library symbol for a rail, and whether it must be embedded.

    KiCad ignores a power symbol whose embedded definition has no ``(power)``
    flag. Such a definition is left alone, because flagging it would change
    the net of every symbol that already uses it.
    """
    lib_ids = [f"{prefix}{name}" for prefix in POWER_LIB_PREFIXES]
    for lib_id in lib_ids:
        if is_power_lib_symbol(schematic.lib_symbol_lookup, lib_id):
            return lib_id, False
    for lib_id in lib_ids:
        if schematic.get_lib_symbol(lib_id) is None:
            return lib_id, True
    raise ValueError(f"The embedded definitions of {' and '.join(lib_ids)} lack the (power) flag.")


def _make_power_lib_sym(name: str, lib_id: str | None = None) -> LibrarySymbol:
    """Create a minimal power symbol library definition for embedding."""
    from kicad_tools.schema.library import LibraryPin

    return LibrarySymbol(
        name=lib_id or f"power:{name}",
        properties={
            "Reference": "#PWR",
            "Value": name,
        },
        pins=[
            LibraryPin(
                number="1",
                name=name,
                type="power_in",
                position=(0, 0),
                rotation=0,
                length=0,
            ),
        ],
        power="",
    )


def plan_reconnect(
    schematic: Schematic,
    lib_manager: LibraryManager,
    reference: str,
    pin_number: str,
    to_net: str,
) -> tuple[list[PlannedAction], Point | None, StubTrace | None]:
    """Plan the reconnection without modifying the schematic.

    Returns (planned_actions, pin_position, stub_trace).
    """
    planned: list[PlannedAction] = []

    # 1. Resolve pin position
    # Snapping an off-grid library pin can move it onto a different net.
    placed = resolve_placed_pin(schematic, lib_manager, reference, pin_number, snap_to_grid=False)
    if placed is None:
        return planned, None, None
    symbol, pos = placed

    # 2. Trace existing connection
    stub = trace_stub(schematic, lib_manager, symbol, pos)

    if to_net in (name for _, name in stub.names):
        also = [name for _, name in stub.names if name != to_net]
        note = f" (the net is also named {', '.join(also)})" if also else ""
        planned.append(PlannedAction("no_op", f"Pin already connected to {to_net}{note}"))
        return planned, pos, stub

    # 3. Plan removal of old connection
    is_power = _is_power_net(to_net, schematic)
    edit = stub.edit(is_power)
    if stub.is_stub:
        for ps in stub.power_symbols.values():
            item = f"power symbol {ps.net_name or ps.lib_id}"
            planned.append(PlannedAction("remove_symbol", f"Remove orphaned {item}"))
        for label in stub.global_labels:
            item = f"global label {label.get_string(0)}"
            planned.append(PlannedAction("remove_label", f"Remove orphaned {item}"))
        for label in stub.labels:
            item = f"label {label.get_string(0)}"
            planned.append(PlannedAction("remove_label", f"Remove orphaned {item}"))
    for _ in edit.remove_wires:
        planned.append(
            PlannedAction("remove_wire", "Remove the pin's own wire (rest of the net preserved)")
        )
    if edit.trim is not None:
        x, y = edit.trim[2]
        planned.append(
            PlannedAction("trim_wire", f"Trim the pin's wire back to ({x:.2f}, {y:.2f})")
        )

    # 4. Plan placement of new connection
    coords = f"({edit.place[0]:.2f}, {edit.place[1]:.2f})"
    if is_power:
        lib_id, embed = _rail_lib_id(to_net, schematic)
        if embed:
            planned.append(PlannedAction("embed", f"Embed library definition for {lib_id}"))
        planned.append(PlannedAction("add_power", f"Place power symbol {to_net} at {coords}"))
    else:
        planned.append(PlannedAction("add_label", f"Place global label {to_net} at {coords}"))

    return planned, pos, stub


def execute_reconnect(
    schematic: Schematic,
    pin_pos: Point,
    stub: StubTrace,
    to_net: str,
    project_name: str = "",
    instance_path: str = "",
) -> None:
    """Execute the reconnection, modifying the schematic in place."""

    if to_net in (name for _, name in stub.names):
        return  # no-op

    # Settle everything that can refuse the edit before changing the sheet.
    is_power = _is_power_net(to_net, schematic)
    edit = stub.edit(is_power)
    lib_id, embed = _rail_lib_id(to_net, schematic) if is_power else ("", False)

    # Remove old connection elements
    if stub.is_stub:
        for node in [*stub.power_symbols, *stub.global_labels, *stub.labels]:
            schematic.sexp.remove(node)
    for wire in edit.remove_wires:
        schematic.sexp.remove(wire.node)
    if edit.trim is not None:
        wire, old_end, new_end = edit.trim
        xy = wire.node["pts"].find_children("xy")[0 if old_end == wire.start else 1]
        xy.set_atom(0, new_end[0])
        xy.set_atom(1, new_end[1])

    # Place new connection
    if is_power:
        if embed:
            schematic.embed_lib_symbol(_make_power_lib_sym(to_net, lib_id))
        schematic.add_power(
            to_net,
            edit.place,
            project_name=project_name,
            instance_path=instance_path,
            lib_id=lib_id,
        )
    else:
        schematic.add_global_label(to_net, edit.place)

    schematic.invalidate_cache()


def run_reconnect_pin(args) -> int:
    """Execute the reconnect-pin command."""
    schematic_path = Path(args.schematic)

    if not args.ref or not args.pin or not args.to_net:
        print("Error: --ref, --pin, and --to-net are required", file=sys.stderr)
        return 1

    try:
        sch = Schematic.load(schematic_path)
    except (FileNotFoundError, KiCadFileNotFoundError):
        print(f"Error: Schematic not found: {schematic_path}", file=sys.stderr)
        return 1

    # Set up library manager
    lib_manager = LibraryManager()
    if args.lib_paths:
        for lp in args.lib_paths:
            lib_manager.add_search_path(lp)
    if args.libs:
        for lib_file in args.libs:
            lib_manager.load_library(lib_file)
    lib_manager.load_embedded(sch)

    # Plan
    try:
        planned, pos, stub = plan_reconnect(sch, lib_manager, args.ref, args.pin, args.to_net)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if pos is None:
        print(
            f"Error: Could not resolve position for {args.ref} pin {args.pin}",
            file=sys.stderr,
        )
        return 1

    record(
        pin={"reference": args.ref, "pin": args.pin, "position": [pos[0], pos[1]]},
        to_net=args.to_net,
        planned=[{"kind": a.kind, "description": a.description} for a in planned],
        reconnected=False,
    )

    # Report
    if args.dry_run:
        print("DRY RUN - No changes will be made")
    print("=" * 60)
    print(f"Pin: {args.ref} pin {args.pin} at ({pos[0]:.2f}, {pos[1]:.2f})")
    print(f"Target net: {args.to_net}")
    print(f"Planned actions ({len(planned)}):")
    for action in planned:
        print(f"  [{action.kind}] {action.description}")

    if args.dry_run:
        return 0

    # Check for no-op
    if len(planned) == 1 and planned[0].kind == "no_op":
        print(planned[0].description)
        return 0

    # Create backup if requested
    if args.backup:
        backup_path = f"{schematic_path}.backup-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
        shutil.copy2(schematic_path, backup_path)
        record(backup=backup_path)
        print(f"Backup created: {backup_path}")

    # Derive project info for instances block
    project_name = find_project_name(schematic_path)
    sch_uuid = sch.uuid or ""
    instance_path = build_instance_path(schematic_path, sch_uuid) if sch_uuid else ""

    # Execute
    assert stub is not None
    execute_reconnect(sch, pos, stub, args.to_net, project_name, instance_path)

    sch.save()

    record(reconnected=True)

    print(f"\nReconnected {args.ref} pin {args.pin} to {args.to_net}")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Reconnect a component pin from one net to another",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("schematic", help="Path to .kicad_sch file")
    parser.add_argument("--ref", required=True, help="Symbol reference (e.g., C41)")
    parser.add_argument("--pin", required=True, help="Pin number to reconnect")
    parser.add_argument("--to-net", required=True, help="Target net name (e.g., GNDD)")
    parser.add_argument("--lib-path", action="append", dest="lib_paths", help="Library search path")
    parser.add_argument("--lib", action="append", dest="libs", help="Specific library file")
    parser.add_argument("--dry-run", "-n", action="store_true", help="Preview without modifying")
    parser.add_argument("--backup", action="store_true", help="Create backup before modifying")

    add_format_flag(parser)

    args = parser.parse_args(argv)
    return run_with_json_summary(
        "reconnect-pin",
        args.schematic,
        lambda: run_reconnect_pin(args),
        output_format=args.format,
        dry_run=args.dry_run,
    )


if __name__ == "__main__":
    sys.exit(main())
