"""Bind declared open-element fault polarities to schematic pins and physical copper."""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from kicad_tools.creepage._json import unique_fields
from kicad_tools.creepage.engine import (
    BOARD_EDGE_LABEL,
    VoltageInterval,
    board_net_key,
    voltage_map_from_dict,
)
from kicad_tools.lvs.board_lvs import _schematic_pin_to_net, compare_pin_bindings
from kicad_tools.schema.pcb import PCB
from kicad_tools.validate.connectivity import ConnectivityValidator

Pin = tuple[str, str]


@dataclass
class FaultCase:
    reference: str
    polarity: str
    fault_voltage: VoltageInterval
    comparison_voltages: dict[str, VoltageInterval]
    terminals: list[dict[str, Any]] = field(default_factory=list)
    unresolved_comparisons: list[dict[str, Any]] = field(default_factory=list)
    pairs: list[tuple[str, str]] = field(default_factory=list)
    voltage_map: dict[str, VoltageInterval] = field(default_factory=dict)
    edge_voltage: float = 0.0


def _text(record: dict, key: str) -> str:
    value = record.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"open-shunt declaration requires a nonempty string for {key}")
    return value


def _voltage(value: object) -> VoltageInterval:
    potentials, _ = voltage_map_from_dict({"potential": value})
    return potentials["potential"]


class _TerminalBindings:
    """Schematic labels and the independent, label-free partition of routed pad copper."""

    def __init__(self, schematic: Path, board: PCB) -> None:
        self.schematic = _schematic_pin_to_net(schematic)
        self.net_key = board_net_key(board)
        self.footprints = Counter(fp.reference for fp in board.footprints)
        self.pad_nets: dict[Pin, set[str | None]] = defaultdict(set)
        for fp in board.footprints:
            for pad in fp.pads:
                net = board.nets.get(pad.net_number)
                self.pad_nets[fp.reference, pad.number].add(
                    pad.net_name or (net.name if net else None)
                )
        pcb_names = {
            pin: next(iter(names)) if len(names) == 1 else None
            for pin, names in self.pad_nets.items()
        }
        labels = compare_pin_bindings(self.schematic, pcb_names)
        self.mismatches = {(m.ref, m.pad) for m in labels.mismatches}

        groups, pins = ConnectivityValidator(board).extract_pad_occurrences()
        self.islands = [{pins[node] for node in group} for group in groups]
        self.membership: dict[Pin, list[int]] = defaultdict(list)
        for index, island in enumerate(self.islands):
            for pin in island:
                self.membership[pin].append(index)
        self.net_pads: dict[str, set[Pin]] = defaultdict(set)
        for pin, name in self.schematic.items():
            if name and pin in self.pad_nets:
                self.net_pads[name].add(pin)

    def resolve(
        self, pin: Pin, expected: str | None, reused: bool
    ) -> tuple[str | None, str | None]:
        name = self.schematic.get(pin)
        if reused:
            return None, "pin is declared in more than one force/sense position"
        if not name:
            return None, "schematic pin is missing or electrically unbound"
        if self.footprints[pin[0]] != 1:
            return None, "footprint reference is missing or ambiguous on the PCB"
        names = self.pad_nets.get(pin, set())
        if len(names) != 1 or not (actual := next(iter(names))):
            return None, "PCB pad is missing, unbound or has inconsistent net assignments"
        if pin in self.mismatches:
            return actual, "schematic pin and PCB pad disagree on their net"
        if expected is not None and self.net_key(expected) != actual and expected != name:
            return actual, "terminal does not match its declared expected net"
        memberships = self.membership.get(pin, [])
        if len(memberships) != 1:
            return actual, "terminal copper is absent or split across disconnected islands"
        island = self.islands[memberships[0]]
        peers = self.net_pads[name] - {pin}
        if not peers or not peers.issubset(island):
            return (
                actual,
                "terminal has no verified copper connection to all its schematic peers on the board",
            )
        if any(self.schematic.get(peer) not in (None, name) for peer in island):
            return actual, "terminal copper also connects a different schematic net"
        return actual, None


def _case(ref: str, row: dict, pin_counts: Counter[str], bindings: _TerminalBindings) -> FaultCase:
    name = _text(row, "name")
    raw_peers = row.get("compare_to_v")
    if not isinstance(raw_peers, dict) or not raw_peers:
        raise ValueError(
            f"{ref} {name}: compare_to_v must map comparison nets or {BOARD_EDGE_LABEL} to voltages"
        )
    case = FaultCase(ref, name, _voltage(row.get("fault_voltage_v")), {})
    for peer, value in raw_peers.items():
        if not peer.strip():
            raise ValueError(f"{ref} {name}: comparison net name is empty")
        key = bindings.net_key(peer)
        if key in case.comparison_voltages:
            raise ValueError(f"{ref} {name}: duplicate comparison net {key!r}")
        voltage = _voltage(value)
        if key == BOARD_EDGE_LABEL:
            if not voltage.is_degenerate:
                raise ValueError(f"{ref} {name}: the board edge requires a fixed reference voltage")
            case.edge_voltage = voltage.lo
        case.comparison_voltages[key] = voltage

    stressed = set()
    for role in ("force", "sense"):
        pin = _text(row, f"{role}_pin")
        expected = _text(row, f"{role}_net") if f"{role}_net" in row else None
        actual, reason = bindings.resolve((ref, pin), expected, pin_counts[pin] > 1)
        case.terminals.append(
            {
                "role": role,
                "pin": pin,
                "expected_net": expected,
                "schematic_net": bindings.schematic.get((ref, pin)),
                "board_net": actual,
                "reason": reason,
            }
        )
        if actual and reason is None:
            stressed.add(actual)

    case.voltage_map = dict.fromkeys(stressed, case.fault_voltage)
    for peer, voltage in case.comparison_voltages.items():
        if peer in stressed:
            case.unresolved_comparisons.append(
                {
                    "net": peer,
                    "reason": "net is declared as both a stressed terminal and a reference",
                }
            )
            continue
        if peer != BOARD_EDGE_LABEL:
            case.voltage_map[peer] = voltage
        for terminal in case.terminals:
            if terminal["reason"] is None:
                case.pairs.append((terminal["board_net"], peer))
    return case


def load_fault_cases(path: Path, pcb: PCB) -> tuple[Path, list[FaultCase]]:
    """Resolve both polarities of each declared four-terminal shunt on this board."""
    data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_fields)
    if not isinstance(data, dict) or not isinstance(data.get("shunts"), list) or not data["shunts"]:
        raise ValueError("open-shunt declaration requires a nonempty shunts list")
    schematic = path.parent / _text(data, "schematic")
    if not schematic.is_file():
        raise FileNotFoundError(f"schematic file does not exist: {schematic}")
    bindings = _TerminalBindings(schematic, pcb)
    seen_refs: set[str] = set()
    cases: list[FaultCase] = []
    for shunt in data["shunts"]:
        if not isinstance(shunt, dict):
            raise ValueError("each shunt must be an object")
        ref = _text(shunt, "ref")
        if ref in seen_refs:
            raise ValueError(f"duplicate shunt reference {ref!r}")
        seen_refs.add(ref)
        rows = shunt.get("polarities")
        if (
            not isinstance(rows, list)
            or len(rows) != 2
            or not all(isinstance(r, dict) for r in rows)
        ):
            raise ValueError(f"{ref} requires two declared open-shunt polarities")
        if _text(rows[0], "name") == _text(rows[1], "name"):
            raise ValueError(f"{ref} requires distinct polarity names")
        counts = Counter(_text(row, key) for row in rows for key in ("force_pin", "sense_pin"))
        cases.extend(_case(ref, row, counts, bindings) for row in rows)
    return schematic, cases
