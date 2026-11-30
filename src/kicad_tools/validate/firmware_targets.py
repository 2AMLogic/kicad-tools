"""Check a named firmware target's pin declarations against the schematic and the board.

Two layouts can share a revision letter and a KiCad basename yet wire the same
MCU pin differently, so the image selected for one must not be run on the other
(Issue #11159).  Each declared ``(ref, pin)`` is compared with the native
netlist and the PCB independently: a generated ``unconnected-(...)`` net name
says nothing about intent, so an intentional no-connect is established only by
the native node's electrical type carrying ``no_connect``, never by the board,
whose pad ``pintype`` is a stale copy of the schematic's.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from kicad_tools.operations.netlist import Netlist, export_netlist
from kicad_tools.schema.pcb import PCB
from kicad_tools.spec.schema import FirmwarePin, ProjectSpec

MISSING_SYMBOL = "missing_symbol"
MISSING_PIN = "missing_pin"
MISSING_FOOTPRINT = "missing_footprint"
MISSING_PAD = "missing_pad"
NO_CONNECT_MARKED = "no_connect_marked"
NET_MISMATCH = "net_mismatch"
FLOATING_UNMARKED = "floating_unmarked"


@dataclass(frozen=True)
class PinFinding:
    """One declared pin whose schematic or board state disagrees with its target."""

    target: str
    ref: str
    pin: str
    pin_function: str
    expected: str
    schematic: str | None
    schematic_no_connect: bool
    pcb: str | None
    reason: str


@dataclass(frozen=True)
class _SchematicPin:
    net: str
    pin_function: str
    no_connect: bool
    floating: bool


@dataclass(frozen=True)
class _BoardPad:
    # Stacked pads share a number; each distinct net they carry is kept.
    nets: tuple[str, ...]


def _index_netlist(netlist: Netlist) -> dict[str, dict[str, _SchematicPin]]:
    pins: dict[str, dict[str, _SchematicPin]] = {part.reference: {} for part in netlist.components}
    for net in netlist.nets:
        for node in net.nodes:
            pins.setdefault(node.reference, {})[node.pin] = _SchematicPin(
                net=net.name,
                pin_function=node.pin_function,
                no_connect="no_connect" in node.pin_type.split("+"),
                floating=len(net.nodes) == 1,
            )
    return pins


def _index_board(pcb: PCB) -> dict[str, dict[str, _BoardPad]]:
    by_ref: dict[str, dict[str, list[str]]] = {}
    for fp in pcb.footprints:
        by_number = by_ref.setdefault(fp.reference, {})
        for pad in fp.pads:
            by_number.setdefault(pad.number, [])
            if pad.net_name:
                by_number[pad.number].append(pad.net_name)
    return {
        ref: {number: _BoardPad(tuple(sorted(set(names)))) for number, names in numbers.items()}
        for ref, numbers in by_ref.items()
    }


def _diagnose(
    target: str,
    decl: FirmwarePin,
    symbol: dict[str, _SchematicPin] | None,
    footprint: dict[str, _BoardPad] | None,
) -> PinFinding | None:
    pin = None if symbol is None else symbol.get(decl.pin)
    pad = None if footprint is None else footprint.get(decl.pin)

    def finding(reason: str, pcb: str | None = None, no_connect: bool = False) -> PinFinding:
        return PinFinding(
            target=target,
            ref=decl.ref,
            pin=decl.pin,
            pin_function="" if pin is None else pin.pin_function,
            expected=decl.expected,
            schematic=None if pin is None else pin.net,
            schematic_no_connect=no_connect,
            pcb=pcb,
            reason=reason,
        )

    if symbol is None:
        return finding(MISSING_SYMBOL)
    if pin is None:
        return finding(MISSING_PIN)
    if footprint is None:
        return finding(MISSING_FOOTPRINT)
    if pad is None:
        return finding(MISSING_PAD, no_connect=pin.no_connect)
    board_net = " | ".join(pad.nets) if pad.nets else None
    if decl.net is not None:
        if pin.no_connect:
            return finding(NO_CONNECT_MARKED, board_net, no_connect=True)
        if pin.net != decl.net or pad.nets != (decl.net,):
            return finding(NET_MISMATCH, board_net)
        return None
    if pin.no_connect:
        # A marked pin that still reaches other pins, or that the board wires, is not unused.
        if not pin.floating or board_net is not None:
            return finding(NET_MISMATCH, board_net, no_connect=True)
        return None
    if pin.floating and board_net is None:
        return finding(FLOATING_UNMARKED)
    return finding(NET_MISMATCH, board_net)


def check_firmware_target(
    pins: Sequence[FirmwarePin], target: str, design: Path, pcb: Path
) -> list[PinFinding]:
    """Compare each declared pin with the schematic netlist and the board, independently.

    ``design`` is a ``.kicad_sch`` exported natively with ``kicad-cli`` (the
    pure-Python fallback cannot establish an intentional no-connect) or an
    already exported KiCad S-expression netlist.  Returns one finding per
    declared pin that disagrees, in declaration order.
    """
    if design.suffix == ".kicad_sch":
        with TemporaryDirectory() as tmp:
            netlist = export_netlist(design, Path(tmp) / "firmware.net", fallback=False)
    else:
        netlist = Netlist.load(design)
    schematic = _index_netlist(netlist)
    board = _index_board(PCB.load(pcb))
    findings: list[PinFinding] = []
    for decl in pins:
        found = _diagnose(
            target,
            decl,
            schematic.get(decl.ref),
            board.get(decl.ref),
        )
        if found is not None:
            findings.append(found)
    return findings


def spec_artifacts(spec: ProjectSpec, spec_path: Path) -> tuple[Path | None, Path | None]:
    """The schematic and board a spec names, resolved next to the spec file.

    The routed board is preferred over the unrouted one because it is the
    artifact that carries the finished pad nets.  Either is ``None`` when the
    spec does not name it.
    """
    artifacts = spec.project.artifacts if spec.project is not None else None
    if artifacts is None:
        return None, None
    base = spec_path.parent
    schematic = base / artifacts.schematic if artifacts.schematic else None
    board = artifacts.pcb_routed or artifacts.pcb
    pcb = base / board if board else None
    return schematic, pcb
