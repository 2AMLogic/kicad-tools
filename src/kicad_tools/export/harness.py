"""Resolve and check the project's point-to-point harness wire list (Issue #11188).

A purchasing row's terminal map lands a terminal on the board or leaves it
unused (Issue #10514).  A wire between two purchased parts -- a thermal
cutout's tab to a chassis resistor's lug -- has two populated off-board ends,
so it is declared in the project's ``harness`` section instead.  This module
resolves every end of every wire against the purchasing rows and the declared
chassis points, checks each ordered series path against the resolved wires,
and freezes the result as the wire list ``kct export`` writes beside
``purchasing.json``.

Nothing here reads the board: each wire end on the board is handed back for
:mod:`kicad_tools.export.manufacturing` to check against the PCB, exactly as it
checks a terminal map's landing.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..spec.schema import HarnessEndpoint, HarnessNode, HarnessSpec, PurchasingEntry

#: The three kinds of harness point, as the frozen wire list spells them.
PCB = "pcb"
PURCHASED = "purchased"
CHASSIS = "chassis"


@dataclass(frozen=True)
class _Point:
    """A harness point a wire end or a series path point resolved to.

    The schema guarantees a point is exactly one kind; the accessors below
    read the fields that kind carries and raise on any other, which only a
    programming error could reach.
    """

    kind: str
    label: str
    ref: str | None = None
    pad: str | None = None
    row: int | None = None
    item: str | None = None
    name: str | None = None
    net: str | None = None
    terminal: str | None = None

    def landing(self) -> tuple[str, str]:
        """``(ref, pad)`` of a point on the board."""
        if self.ref is None or self.pad is None:
            raise TypeError(f"{self.label} is not a point on the board")
        return self.ref, self.pad

    def on_board(self) -> tuple[str, str, str]:
        """``(ref, pad, net)`` of a wire end on the board; a series path point names no net."""
        ref, pad = self.landing()
        if self.net is None:
            raise TypeError(f"{self.label} is not a wire end on the board")
        return ref, pad, self.net

    def purchased(self) -> tuple[int, str, str | None]:
        """``(row, item, terminal)`` of a purchased part; a series path point names no terminal."""
        if self.row is None or self.item is None:
            raise TypeError(f"{self.label} is not a purchased part")
        return self.row, self.item, self.terminal

    def is_on(self, place: _Point) -> bool:
        """True when this point is the place *place* names, whatever terminal it lands on."""
        if self.kind != place.kind:
            return False
        if self.kind == PCB:
            return (self.ref, self.pad) == (place.ref, place.pad)
        if self.kind == PURCHASED:
            return self.row == place.row
        return self.name == place.name


@dataclass(frozen=True)
class HarnessResolution:
    """What resolving a harness declaration produced."""

    #: Every fault, each located by wire, series path or purchasing row.
    faults: tuple[str, ...]
    #: The frozen wire list (``harness.json`` without its checksum); ``None`` on any fault.
    document: dict[str, Any] | None
    #: ``(where, ref, pad, net)`` for every wire end on the board, to check against the PCB.
    board_ends: tuple[tuple[str, str, str, str], ...]

    @property
    def resolved(self) -> bool:
        return not self.faults


def resolve_harness(rows: list[PurchasingEntry], harness: HarnessSpec | None) -> HarnessResolution:
    """Resolve every wire end and series path point, and check the paths.

    Each fault names the wire or path it concerns.  Resolution stops at the
    first stage that fails, so a wire that names an unknown terminal is
    reported on its own rather than together with the path breaks it would
    cause.  *harness* may be ``None``: a terminal a row declares for the
    harness is then unwired by definition, and is the only thing that can
    be at fault.
    """
    faults: list[str] = []
    by_id: dict[str, list[int]] = {}
    for index, row in enumerate(rows, 1):
        if row.id is not None:
            by_id.setdefault(row.id, []).append(index)
    chassis = {point.name for point in harness.chassis or ()} if harness else set()

    wires: list[tuple[_Point, _Point]] = []
    board_ends: list[tuple[str, str, str, str]] = []
    for number, wire in enumerate(harness.wires if harness else (), 1):
        where = f"harness wire {number}"
        ends = [
            point
            for point in (_resolve(end, rows, by_id, chassis, where, faults) for end in wire.ends)
            if point is not None
        ]
        if len(ends) == 2:
            wires.append((ends[0], ends[1]))
            board_ends.extend((where, *point.on_board()) for point in ends if point.kind == PCB)
    if faults:
        return _refused(faults, board_ends)

    for number, (first, second) in enumerate(wires, 1):
        # A purchased part may bridge two of its own terminals; a terminal, a
        # pad or a chassis point wired to itself is no wire at all.
        if first.is_on(second) and (first.kind != PURCHASED or first.terminal == second.terminal):
            faults.append(
                f"harness wire {number} ({first.label} to {second.label}) joins a point to itself"
            )
    if faults:
        return _refused(faults, board_ends)

    paths: list[tuple[str, list[_Point]]] = []
    for path in (harness.series if harness is not None else None) or ():
        label = f"series path '{path.name}'"
        points = [
            point
            for point in (_resolve(node, rows, by_id, chassis, label, faults) for node in path.path)
            if point is not None
        ]
        if len(points) == len(path.path):
            paths.append((path.name, points))
    if faults:
        return _refused(faults, board_ends)

    for name, points in paths:
        faults.extend(_series_faults(name, points, wires))
    wired: set[tuple[int, str]] = {
        (point.purchased()[0], point.terminal)
        for wire in wires
        for point in wire
        if point.kind == PURCHASED and point.terminal is not None
    }
    for index, row in enumerate(rows, 1):
        for assignment in row.terminals or ():
            if assignment.harness and (index, assignment.terminal) not in wired:
                faults.append(
                    f"purchasing row {index} ({row.description}) terminal "
                    f"'{assignment.terminal}' is declared for the harness but no wire ends there"
                )
    if faults:
        return _refused(faults, board_ends)

    document = _document(rows, harness, wires, paths) if harness is not None else None
    return HarnessResolution((), document, tuple(board_ends))


def _refused(faults: list[str], board_ends: list[tuple[str, str, str, str]]) -> HarnessResolution:
    return HarnessResolution(tuple(faults), None, tuple(board_ends))


def _resolve(
    node: HarnessEndpoint | HarnessNode,
    rows: list[PurchasingEntry],
    by_id: dict[str, list[int]],
    chassis: set[str],
    where: str,
    faults: list[str],
) -> _Point | None:
    """Resolve one wire end or series path point, or record why it cannot be."""
    end = node if isinstance(node, HarnessEndpoint) else None
    verb = "ends at" if end is not None else "names"
    if node.ref is not None:
        assert node.pad is not None  # guarded by HarnessNode._one_kind
        if end is None:
            return _Point(PCB, f"{node.ref} pad {node.pad}", ref=node.ref, pad=node.pad)
        assert end.net is not None  # guarded by HarnessEndpoint._detail_matches_point
        return _Point(
            PCB,
            f"{node.ref} pad {node.pad} ({end.net})",
            ref=node.ref,
            pad=node.pad,
            net=end.net,
        )
    if node.chassis is not None:
        if node.chassis not in chassis:
            faults.append(
                f"{where} {verb} chassis point '{node.chassis}', which harness.chassis does not declare"
            )
            return None
        return _Point(CHASSIS, f"chassis point '{node.chassis}'", name=node.chassis)
    assert node.item is not None  # guarded by HarnessNode._one_kind

    index = _lookup_item(node.item, rows, by_id, where, verb, faults)
    if index is None:
        return None
    row = rows[index - 1]
    if end is None:
        return _Point(PURCHASED, f"{node.item}", row=index, item=node.item)
    assert end.terminal is not None  # guarded by HarnessEndpoint._detail_matches_point
    assignment = {other.terminal: other for other in row.terminals or ()}.get(end.terminal)
    if assignment is None:
        faults.append(
            f"{where} {verb} terminal '{end.terminal}' of item '{node.item}' "
            f"(purchasing row {index}, {row.description}), which declares no such terminal"
        )
        return None
    if not assignment.harness:
        disposition = (
            "unused" if assignment.unused else f"mapped to {assignment.ref} pad {assignment.pad}"
        )
        faults.append(
            f"{where} {verb} terminal '{end.terminal}' of item '{node.item}' "
            f"(purchasing row {index}), which is {disposition}, not harness: true"
        )
        return None
    return _Point(
        PURCHASED,
        f"{node.item} terminal '{end.terminal}'",
        row=index,
        item=node.item,
        terminal=end.terminal,
    )


def _lookup_item(
    item: str,
    rows: list[PurchasingEntry],
    by_id: dict[str, list[int]],
    where: str,
    verb: str,
    faults: list[str],
) -> int | None:
    """The one purchasing row whose ``id`` is *item*, or a fault naming the rows."""
    matches = by_id.get(item, [])
    if not matches:
        faults.append(f"{where} {verb} item '{item}', which no purchasing row declares as its id")
        return None
    if len(matches) > 1:
        named = [f"purchasing row {index} ({rows[index - 1].description})" for index in matches]
        faults.append(
            f"{where} {verb} item '{item}', declared by "
            + ", ".join(named[:-1])
            + f" and {named[-1]}; the id is ambiguous"
        )
        return None
    return matches[0]


def _series_faults(
    name: str, points: list[_Point], wires: list[tuple[_Point, _Point]]
) -> list[str]:
    """Check one ordered series path against the resolved wires."""
    label = f"series path '{name}'"
    faults: list[str] = []

    def joining(before: int, after: int) -> list[tuple[_Point, _Point]]:
        """The wires that join points[*before*] and points[*after*], in either direction."""
        return [
            (first, second)
            for first, second in wires
            if (first.is_on(points[before]) and second.is_on(points[after]))
            or (first.is_on(points[after]) and second.is_on(points[before]))
        ]

    # The terminals each purchased part is entered and left by.
    entering: dict[int, set[str]] = {}
    leaving: dict[int, set[str]] = {}
    for position in range(len(points) - 1):
        joins = joining(position, position + 1)
        if not joins:
            faults.append(
                f"{label} is broken between {points[position].label} and "
                f"{points[position + 1].label}: no harness wire joins them"
            )
        if points[position].kind == PURCHASED:
            leaving[position] = {
                point.terminal
                for pair in joins
                for point in pair
                if point.is_on(points[position]) and point.terminal is not None
            }
        if points[position + 1].kind == PURCHASED:
            entering[position + 1] = {
                point.terminal
                for pair in joins
                for point in pair
                if point.is_on(points[position + 1]) and point.terminal is not None
            }
    for position in range(1, len(points) - 1):
        both = sorted(entering.get(position, set()) & leaving.get(position, set()))
        if both:
            terminals = ", ".join(f"terminal '{terminal}'" for terminal in both)
            faults.append(
                f"{label} does not pass through {points[position].label}: the wires from "
                f"{points[position - 1].label} and to {points[position + 1].label} "
                f"both end at {terminals}"
            )
    for number, (first, second) in enumerate(wires, 1):
        for before in (i for i, place in enumerate(points) if first.is_on(place)):
            for after in (i for i, place in enumerate(points) if second.is_on(place)):
                if before == after:
                    faults.append(
                        f"harness wire {number} ({first.label} to {second.label}) "
                        f"shorts {points[before].label} in {label}"
                    )
                    continue
                if abs(before - after) == 1:
                    continue
                low, high = min(before, after), max(before, after)
                ends = {before: first, after: second}
                bypassed = points[low + 1 : high]
                # The wire also skips a part it leaves by the terminal the
                # path entered it by, or enters by the terminal it leaves by.
                if ends[low].terminal in entering.get(low, set()):
                    bypassed.insert(0, points[low])
                if ends[high].terminal in leaving.get(high, set()):
                    bypassed.append(points[high])
                between = ", ".join(point.label for point in bypassed)
                faults.append(
                    f"harness wire {number} ({first.label} to {second.label}) "
                    f"bypasses {between} in {label}"
                )
    return faults


def _freeze(point: _Point) -> dict[str, Any]:
    """One harness point as the wire list carries it."""
    if point.kind == PCB:
        ref, pad = point.landing()
        frozen: dict[str, Any] = {"kind": PCB, "ref": ref, "pad": pad}
        if point.net is not None:
            frozen["net"] = point.net
        return frozen
    if point.kind == PURCHASED:
        _, item, terminal = point.purchased()
        frozen = {"kind": PURCHASED, "item": item}
        if terminal is not None:
            frozen["terminal"] = terminal
        return frozen
    return {"kind": CHASSIS, "name": point.name}


def _document(
    rows: list[PurchasingEntry],
    harness: HarnessSpec,
    wires: list[tuple[_Point, _Point]],
    paths: list[tuple[str, list[_Point]]],
) -> dict[str, Any]:
    """Freeze the resolved wire list for the assembler (Issue #11188).

    Every purchased part a wire ends at is spelled out once, with what to buy
    and the terminals the harness wires, so the list reads on its own.
    """
    used = sorted(
        {point.purchased()[0] for wire in wires for point in wire if point.kind == PURCHASED}
    )
    parts: list[dict[str, Any]] = []
    for index in used:
        row = rows[index - 1]
        part: dict[str, Any] = {
            "item": row.id,
            "description": row.description,
            "per_board": row.quantity,
            "refs": list(row.refs or []),
            "status": "pending" if row.pending is not None else "selected",
        }
        if row.pending is not None:
            part["pending"] = row.pending
        else:
            part["manufacturer"] = row.manufacturer
            part["mpn"] = row.mpn
        part["terminals"] = [
            assignment.terminal for assignment in row.terminals or () if assignment.harness
        ]
        parts.append(part)
    document: dict[str, Any] = {"schema_version": 1, "parts": parts}
    if harness.chassis:
        document["chassis"] = [
            {
                key: value
                for key, value in (("name", p.name), ("description", p.description))
                if value is not None
            }
            for p in harness.chassis
        ]
    document["wires"] = [{"ends": [_freeze(point) for point in wire]} for wire in wires]
    if paths:
        document["series"] = [
            {"name": name, "path": [_freeze(point) for point in points]} for name, points in paths
        ]
    return document
