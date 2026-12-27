#!/usr/bin/env python3
"""
Add 2-pin signal-and-ground headers to chosen nets.

For every net named on the command line this places one 1x02 pin header
(``Connector_Generic:Conn_01x02`` by default) with pin 1 on that net and
pin 2 on the ground net, for use as a scope or logic-analyzer clip point.
Each pin gets a short wire stub carrying the same kind of attachment the
net already uses -- a local label, a global label or a power symbol -- so
the header joins the net without being routed to it. A local or
hierarchical label is joined on the sheet that carries it; global and power
nets get their header on the root sheet.

Net kinds follow the netlister's priority order (``GLOBAL``, ``POWER``,
``LOCAL``, ``HIER``), so a lower number is the stronger name: a global label
or power symbol wins over local labels of the same text, which are separate
nets on each sheet. Headers are stacked below the sheet's content, one
``ROW_PITCH`` apart, wrapping into columns once the page runs out.

Usage:
    kct sch add-headers board.kicad_sch SCLK MISO MOSI
    kct sch add-headers board.kicad_sch --ground-net GNDD CLK DATA
    kct sch add-headers board.kicad_sch --dry-run /SubSheetA/DBG_LED

Options:
    nets                   One or more net names (sheet-qualified for local
                           nets in a hierarchical design, e.g. /Sub/FOO)
    --ground-net <NET>     Ground net name (default: GND)
    --footprint <FP>       Header footprint (default:
                           Connector_PinHeader_2.54mm:PinHeader_1x02_P2.54mm_Vertical)
    --value <VALUE>        Header value (default: Conn_01x02)
    --force                Add a header even when the net already has one
    --dry-run              List the planned headers without writing
    --backup               Create timestamped backups before writing
"""

from __future__ import annotations

import argparse
import math
import re
import shutil
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from kicad_tools.cli.sch_json import add_format_flag, record, run_with_json_summary
from kicad_tools.core.symbol_transform import symbol_to_sheet_offset
from kicad_tools.exceptions import FileNotFoundError as KiCadFileNotFoundError
from kicad_tools.operations.netlist import _get_sheet_entries, build_netlist_from_schematic
from kicad_tools.schema import Schematic
from kicad_tools.schema.instances import build_instance_path, find_project_name
from kicad_tools.schema.library import LibraryPin, LibrarySymbol, SymbolRectangle
from kicad_tools.schematic.grid import snap_to_grid
from kicad_tools.schematic.models import Schematic as SheetModel
from kicad_tools.schematic.models.paper import paper_dimensions
from kicad_tools.sexp import SExp, parse_string
from kicad_tools.sexp.power import has_power_flag

HEADER_LIB_ID = "Connector_Generic:Conn_01x02"
DEFAULT_FOOTPRINT = "Connector_PinHeader_2.54mm:PinHeader_1x02_P2.54mm_Vertical"
DEFAULT_VALUE = "Conn_01x02"
REFERENCE_PREFIX = "J"

GLOBAL = 0
POWER = 1
LOCAL = 2
HIER = 3
_KIND_NAMES = {
    GLOBAL: "global label",
    POWER: "power symbol",
    LOCAL: "local label",
    HIER: "hierarchical label",
}

STUB_LENGTH = 7.62
ROW_PITCH = 10.16
COLUMN_PITCH = 50.8
TOP_GAP = 12.7
PAGE_MARGIN = 12.7
FIRST_COLUMN_X = 50.8

_AUTO_NET = re.compile(r"^(Net-\(|unconnected-)")


class NetError(Exception):
    """A requested net cannot be used; *net* is the name the user gave."""

    def __init__(self, net: str, message: str):
        super().__init__(message)
        self.net = net


@dataclass(frozen=True)
class _Sheet:
    """One sheet instance in the design.

    ``scope`` qualifies net names ("/" for the root, "/SubSheetA/" below it),
    ``uuid_path`` is the symbol-instance path ("/<root uuid>[/<sheet uuid>...]")
    and ``instances`` counts the sheet instances sharing this file.
    """

    path: Path
    scope: str
    uuid_path: str
    instances: int
    is_root: bool = False


@dataclass
class _SheetNets:
    """Named electrical components of one sheet file."""

    ranked: dict[tuple, list[tuple[int, str]]] = field(default_factory=dict)
    pins: dict[tuple, set[tuple[str, str]]] = field(default_factory=dict)
    global_shapes: dict[str, str] = field(default_factory=dict)


@dataclass
class _Hit:
    """A sheet component that carries the requested name."""

    sheet: _Sheet
    kind: int
    text: str
    exported: str


@dataclass
class _Design:
    root: Path
    sheets: list[_Sheet]
    nets: dict[Path, _SheetNets]
    net_pins: dict[str, set[tuple[str, str]]]
    pin_owner: dict[tuple[str, str], str]
    component_libs: dict[str, str]
    lib_symbols: dict[str, SExp]
    references: set[str]
    multi_sheet: bool

    def find(self, name: str) -> list[_Hit]:
        """Every sheet component whose label text or exported name is *name*."""
        hits: list[_Hit] = []
        for sheet in self.sheets:
            info = self.nets[sheet.path]
            for root, candidates in info.ranked.items():
                prio, winner = candidates[0]
                owners = {self.pin_owner[pin] for pin in info.pins[root] if pin in self.pin_owner}
                if len(owners) == 1:
                    exported = owners.pop()
                elif self.multi_sheet and prio in (LOCAL, HIER):
                    exported = f"{sheet.scope}{winner}"
                else:
                    exported = winner
                for kind, text in candidates:
                    if text == name or exported == name:
                        hits.append(_Hit(sheet, kind, text, exported))
        return hits


@dataclass(frozen=True)
class _Net:
    """A resolved net: how and where a header can attach to it.

    ``sheet`` is where a header for this net is placed: the sheet carrying
    the local label, or the root for global and power nets.
    """

    requested: str
    exported: str
    kind: int
    text: str
    sheet: _Sheet
    shape: str = "bidirectional"

    @property
    def kind_name(self) -> str:
        return _KIND_NAMES[self.kind]


@dataclass
class PlannedHeader:
    reference: str
    net: _Net
    ground: _Net
    sheet: _Sheet
    position: tuple[float, float] = (0.0, 0.0)


def _builtin_header_symbol() -> LibrarySymbol:
    """A minimal ``Conn_01x02``: two left-facing pins on a 2.54 mm pitch."""
    return LibrarySymbol(
        name=HEADER_LIB_ID,
        properties={
            "Reference": REFERENCE_PREFIX,
            "Value": DEFAULT_VALUE,
            "Footprint": "",
            "Datasheet": "",
        },
        pins=[
            LibraryPin(
                number="1",
                name="Pin_1",
                type="passive",
                position=(-5.08, 0.0),
                rotation=0,
                length=3.81,
            ),
            LibraryPin(
                number="2",
                name="Pin_2",
                type="passive",
                position=(-5.08, -2.54),
                rotation=0,
                length=3.81,
            ),
        ],
        graphics=[
            SymbolRectangle(
                start=(-1.27, 1.27),
                end=(1.27, -3.81),
                stroke_width=0.254,
                stroke_type="default",
                fill_type="background",
            )
        ],
    )


def _builtin_power_symbol(name: str) -> SExp:
    """A ``(power)``-flagged power symbol definition for *name*.

    KiCad treats a symbol as a global power net only through that library
    flag; without it the header pin would sit on an unnamed net.
    """
    quoted = name.replace("\\", "\\\\").replace('"', '\\"')
    short = quoted.split(":")[-1]
    upper = name.upper()
    if "GND" in upper or upper in ("VSS", "0V", "EARTH"):
        glyph = (
            "(polyline (pts (xy 0 0) (xy 0 -1.27) (xy 1.27 -1.27) (xy 0 -2.54) "
            "(xy -1.27 -1.27) (xy 0 -1.27)) (stroke (width 0) (type default)) (fill (type none)))"
        )
        value_at = -3.81
    else:
        glyph = (
            "(polyline (pts (xy -0.762 1.27) (xy 0 2.54)) (stroke (width 0) (type default)) "
            "(fill (type none)))"
            "(polyline (pts (xy 0 2.54) (xy 0.762 1.27)) (stroke (width 0) (type default)) "
            "(fill (type none)))"
            "(polyline (pts (xy 0 0) (xy 0 2.54)) (stroke (width 0) (type default)) (fill (type none)))"
        )
        value_at = 3.556
    template = f"""
(symbol "power:{quoted}"
  (power)
  (pin_numbers hide)
  (pin_names (offset 0) hide)
  (in_bom yes)
  (on_board yes)
  (property "Reference" "#PWR" (at 0 {value_at - 2.54} 0) (effects (font (size 1.27 1.27)) (hide yes)))
  (property "Value" "{quoted}" (at 0 {value_at} 0) (effects (font (size 1.27 1.27))))
  (property "Footprint" "" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
  (property "Datasheet" "" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
  (property "Description" "Power symbol creates a global label with name \\"{quoted}\\"" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
  (property "ki_keywords" "global power" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
  (symbol "{short}_0_1"
    {glyph}
  )
  (symbol "{short}_1_1"
    (pin power_in line (at 0 0 270) (length 0) (name "{quoted}" (effects (font (size 1.27 1.27)))) (number "1" (effects (font (size 1.27 1.27)))))
  )
)
"""
    node = parse_string(template.strip())
    if node.name == "symbol":
        return node
    for child in node.children:
        if child.name == "symbol":
            return child
    raise ValueError(f"Failed to synthesize a power symbol for net {name!r}")


def _sheet_nets(model: SheetModel) -> _SheetNets:
    ranked: dict[tuple, list[tuple[int, str]]] = {}
    model._build_connectivity_graph(ranked_names_by_root=ranked)
    named = model.extract_netlist()
    return _SheetNets(
        ranked=ranked,
        pins={
            root: {(p.symbol_ref, p.pin) for p in named.get(candidates[0][1], [])}
            for root, candidates in ranked.items()
        },
        global_shapes={label.text: label.shape for label in model.global_labels},
    )


def _collect_references(path: Path) -> set[str]:
    """Every reference designator a sheet file records, per instance included."""
    refs: set[str] = set()
    doc = parse_string(path.read_text(encoding="utf-8"))
    for sym in doc.find_all("symbol"):
        if sym.find("lib_id") is None:
            continue
        for prop in sym.find_all("property"):
            if prop.get_string(0) == "Reference" and prop.get_string(1):
                refs.add(prop.get_string(1) or "")
        for ref in sym.find_all("reference"):
            if ref.get_string(0):
                refs.add(ref.get_string(0) or "")
    return refs


def _load_design(root: Path) -> _Design:
    """Walk the hierarchy and index every sheet's named components."""
    root = root.resolve()
    models: dict[Path, SheetModel] = {}
    entries: list[tuple[Path, str, str, bool]] = []

    def visit(
        path: Path, scope: str, uuid_path: str, is_root: bool, chain: frozenset[Path]
    ) -> None:
        resolved = path.resolve()
        if resolved in chain or not resolved.exists():
            return
        if resolved not in models:
            models[resolved] = SheetModel.load(str(resolved))
        if is_root:
            uuid_path = build_instance_path(root, models[resolved].sheet_uuid)
        entries.append((resolved, scope, uuid_path, is_root))
        for entry in _get_sheet_entries(resolved):
            visit(
                path.parent / entry.filename,
                f"{scope}{entry.sheetname or Path(entry.filename).stem}/",
                f"{uuid_path}/{entry.uuid}" if entry.uuid else uuid_path,
                False,
                chain | {resolved},
            )

    visit(root, "/", "", True, frozenset())

    counts: dict[Path, int] = {}
    for resolved, _scope, _uuid_path, _is_root in entries:
        counts[resolved] = counts.get(resolved, 0) + 1
    sheets = [
        _Sheet(
            path=resolved,
            scope=scope,
            uuid_path=uuid_path,
            instances=counts[resolved],
            is_root=is_root,
        )
        for resolved, scope, uuid_path, is_root in entries
    ]

    netlist = build_netlist_from_schematic(root)
    net_pins: dict[str, set[tuple[str, str]]] = {}
    pin_owner: dict[tuple[str, str], str] = {}
    for net in netlist.nets:
        members = net_pins.setdefault(net.name, set())
        for node in net.nodes:
            members.add((node.reference, node.pin))
            pin_owner[(node.reference, node.pin)] = net.name

    lib_symbols: dict[str, SExp] = {}
    references: set[str] = set()
    for path, model in models.items():
        lib_symbols.update(model._embedded_lib_symbols)
        references |= _collect_references(path)

    return _Design(
        root=root,
        sheets=sheets,
        nets={path: _sheet_nets(model) for path, model in models.items()},
        net_pins=net_pins,
        pin_owner=pin_owner,
        component_libs={c.reference: c.lib_id for c in netlist.components},
        lib_symbols=lib_symbols,
        references=references,
        multi_sheet=any(not sheet.is_root for sheet in sheets),
    )


def _resolve(design: _Design, requested: str) -> _Net:
    """Find the net *requested* names and how a header can join it.

    A global label or power symbol of that name wins over local labels with
    the same text, which are separate nets on each sheet; otherwise the name
    must belong to exactly one net. Local and hierarchical labels are joined
    by a local label of the same text on the sheet carrying them, which KiCad
    and the netlister both merge by name.
    """
    wanted = requested.strip()
    alternatives = [wanted, wanted[1:]] if wanted.startswith("/") else [wanted]
    hits: list[_Hit] = []
    for alternative in alternatives:
        hits = design.find(alternative)
        if hits:
            break
    if not hits:
        raise NetError(requested, _not_found_message(design, wanted))
    if global_hits := [hit for hit in hits if hit.kind <= POWER]:
        hits = global_hits
    exported = {hit.exported for hit in hits}
    if len(exported) > 1:
        names = ", ".join(f"'{name}'" for name in sorted(exported))
        raise NetError(
            requested,
            f"net '{requested}' is ambiguous: it names {len(exported)} different nets "
            f"({names}). Use the sheet-qualified name.",
        )
    best = min(hits, key=lambda hit: (hit.kind, hit.sheet.scope.count("/"), hit.sheet.scope))
    if best.kind >= LOCAL and best.sheet.instances > 1:
        raise NetError(
            requested,
            f"net '{requested}' is a local label in {best.sheet.path.name}, which is "
            f"instantiated {best.sheet.instances} times; a header there would land on "
            "every instance.",
        )
    return _Net(
        requested=requested,
        exported=best.exported,
        kind=best.kind,
        text=best.text,
        sheet=best.sheet if best.kind >= LOCAL else design.sheets[0],
        shape=design.nets[best.sheet.path].global_shapes.get(best.text, "bidirectional"),
    )


def _not_found_message(design: _Design, wanted: str) -> str:
    for name in (wanted, wanted.removeprefix("/")):
        if _AUTO_NET.match(name) and name in design.net_pins:
            return (
                f"net '{wanted}' is auto-generated from a pin and has no label to attach "
                "to. Add a label to it first."
            )
    named = sorted(name for name in design.net_pins if not _AUTO_NET.match(name))
    suffix = f". Named nets: {', '.join(named[:30])}" if named else ""
    return f"net '{wanted}' not found in {design.root.name}{suffix}"


def _existing_header(design: _Design, net: _Net, ground: _Net) -> str | None:
    """A header symbol already joining *net* to *ground*, if any."""
    on_net = design.net_pins.get(net.exported, set())
    on_ground = design.net_pins.get(ground.exported, set())
    for ref, lib_id in sorted(design.component_libs.items()):
        if lib_id == HEADER_LIB_ID and (ref, "1") in on_net and (ref, "2") in on_ground:
            return ref
    return None


def _max_reference(design: _Design) -> int:
    pattern = re.compile(rf"^{re.escape(REFERENCE_PREFIX)}(\d+)$")
    return max(
        (int(m.group(1)) for ref in design.references if (m := pattern.match(ref))), default=0
    )


def _next_reference(design: _Design, number: int) -> tuple[str, int]:
    while f"{REFERENCE_PREFIX}{number}" in design.references:
        number += 1
    return f"{REFERENCE_PREFIX}{number}", number + 1


def _attach_conflict(design: _Design, net: _Net, ground: _Net) -> str | None:
    """Why a header for *net* against *ground* would merge nets, if it would.

    Everything on one sheet that answers to a name is one net there, so a
    stub named like a different net on the same sheet would join the two.
    """
    for attach in (net, ground):
        for hit in design.find(attach.text):
            if hit.sheet == net.sheet and hit.exported != attach.exported:
                return (
                    f"a header on sheet '{net.sheet.scope}' would join '{hit.exported}' and "
                    f"'{attach.exported}', which both answer to '{attach.text}' there"
                )
    return None


def _plan_headers(design: _Design, args) -> tuple[list[PlannedHeader], list[tuple[_Net, str]]]:
    """Resolve every requested net, or raise :class:`NetError` naming the first that cannot be used."""
    ground = _resolve(design, args.ground_net)
    plans: list[PlannedHeader] = []
    skipped: list[tuple[_Net, str]] = []
    seen: dict[str, str] = {}
    number = _max_reference(design) + 1
    for requested in args.nets:
        net = _resolve(design, requested)
        if (other := seen.get(net.exported)) is not None:
            raise NetError(requested, f"net '{requested}' names the same net as '{other}'")
        seen[net.exported] = requested
        if ground.kind >= LOCAL and ground.sheet != net.sheet:
            raise NetError(
                requested,
                f"ground net '{args.ground_net}' is a local label on sheet "
                f"'{ground.sheet.scope}' and cannot be reached from sheet "
                f"'{net.sheet.scope}', where '{requested}' lives",
            )
        if conflict := _attach_conflict(design, net, ground):
            raise NetError(requested, f"cannot add a header for '{requested}': {conflict}")
        if not args.force and (ref := _existing_header(design, net, ground)) is not None:
            skipped.append((net, ref))
            continue
        reference, number = _next_reference(design, number)
        plans.append(PlannedHeader(reference, net, ground, net.sheet))
    return plans, skipped


def _paper_name(sch: Schematic) -> str | None:
    node = sch.sexp.find("paper")
    if node is None:
        return None
    return " ".join(str(atom) for atom in node.get_atoms())


def _content_bounds(model: SheetModel, sch: Schematic) -> tuple[float, float, float, float] | None:
    """Extent of everything drawn on the sheet, sub-sheets and field text included."""
    bounds = model.content_bounds()
    xs = [bounds[0], bounds[2]] if bounds else []
    ys = [bounds[1], bounds[3]] if bounds else []
    for sheet in sch.sheets:
        x, y = sheet.position
        w, h = sheet.size
        xs.extend((x, x + w))
        ys.extend((y, y + h))
    for sym in sch.symbols:
        for prop in sym.properties.values():
            if not prop.visible:
                continue
            x, y = prop.position
            xs.extend((x - 2.54, x + 1.27 * len(prop.value or "") + 2.54))
            ys.extend((y - 1.27, y + 1.27))
    if not xs:
        return None
    return (min(xs), min(ys), max(xs), max(ys))


def _layout(count: int, bounds: tuple[float, float, float, float] | None, paper: str | None):
    """Positions for *count* headers: below the content, wrapping into columns."""
    x0 = max(FIRST_COLUMN_X, (bounds[0] if bounds else 0.0) + 12.7)
    y0 = (bounds[3] if bounds else 20.32) + TOP_GAP
    dims = paper_dimensions(paper) if paper else None
    rows = count if dims is None else max(1, int((dims[1] - PAGE_MARGIN - y0) // ROW_PITCH))
    return [
        (snap_to_grid(x0 + (i // rows) * COLUMN_PITCH), snap_to_grid(y0 + (i % rows) * ROW_PITCH))
        for i in range(count)
    ]


def _position_plans(plans: list[PlannedHeader]) -> None:
    """Give every planned header a free spot on its sheet."""
    by_sheet: dict[Path, list[PlannedHeader]] = {}
    for plan in plans:
        by_sheet.setdefault(plan.sheet.path, []).append(plan)
    for path, sheet_plans in by_sheet.items():
        sch = Schematic.load(path)
        model = SheetModel.load(str(path))
        for plan, position in zip(
            sheet_plans,
            _layout(len(sheet_plans), _content_bounds(model, sch), _paper_name(sch)),
            strict=True,
        ):
            plan.position = position


def _embed_node(sch: Schematic, node: SExp) -> None:
    """Insert a library definition into ``lib_symbols`` unless it is there."""
    if (lib_syms := sch.lib_symbols) is None:
        lib_syms = SExp.list("lib_symbols")
        insert_idx = 0
        for i, child in enumerate(sch.sexp.children):
            if child.name in (
                "uuid",
                "paper",
                "title_block",
                "generator",
                "generator_version",
                "version",
            ):
                insert_idx = i + 1
        sch.sexp.insert(insert_idx, lib_syms)
    if all(sym.get_string(0) != node.get_string(0) for sym in lib_syms.find_all("symbol")):
        lib_syms.append(node)


def _ensure_lib_symbol(sch: Schematic, design: _Design, lib_id: str, fallback: SExp) -> None:
    """Embed *lib_id* in *sch*: the design's own copy when it has one, else *fallback*."""
    if sch.get_lib_symbol(lib_id) is not None:
        return
    node = design.lib_symbols.get(lib_id)
    _embed_node(sch, parse_string(node.to_string()) if node is not None else fallback)


def _ensure_power_symbol(sch: Schematic, design: _Design, name: str) -> None:
    """Embed ``power:<name>``, never without the ``(power)`` flag KiCad keys on."""
    lib_id = f"power:{name}"
    if existing := sch.get_lib_symbol(lib_id):
        if not has_power_flag(existing):
            print(
                f"Warning: {lib_id} in {(sch.path or design.root).name} has no (power) flag, so KiCad will "
                "not treat the new symbol as a global net",
                file=sys.stderr,
            )
        return
    node = design.lib_symbols.get(lib_id)
    if node is not None and has_power_flag(node):
        _embed_node(sch, parse_string(node.to_string()))
    else:
        _embed_node(sch, _builtin_power_symbol(name))


def _place_fields(sch: Schematic, reference: str, position: tuple[float, float]) -> None:
    """Put the header's Reference above and its Value below the body.

    ``add_symbol`` anchors both fields on the symbol origin, which for a
    connector puts its own text on top of the body.
    """
    for node in sch.sexp.find_children("symbol"):
        props = {prop.get_string(0): prop for prop in node.find_all("property")}
        ref = props.get("Reference")
        if ref is None or ref.get_string(1) != reference:
            continue
        for name, dy in (("Reference", -2.54), ("Value", 5.08)):
            if at := props[name].find("at"):
                at.set_value(0, position[0])
                at.set_value(1, position[1] + dy)
        return


def _place_header(
    sch: Schematic, plan: PlannedHeader, *, footprint: str, value: str, project_name: str
) -> None:
    sheet = plan.sheet
    lib_sym = sch.get_lib_symbol_resolved(HEADER_LIB_ID)
    if lib_sym is None:
        raise RuntimeError(f"{HEADER_LIB_ID} is not embedded in {sheet.path}")
    position = plan.position
    sch.add_symbol(
        lib_id=HEADER_LIB_ID,
        reference=plan.reference,
        value=value,
        footprint=footprint,
        position=position,
        project_name=project_name,
        instance_path=sheet.uuid_path,
    )
    _place_fields(sch, plan.reference, position)
    pins = {pin.number: pin for pin in lib_sym.pins}
    for number, net in (("1", plan.net), ("2", plan.ground)):
        pin = pins.get(number)
        if pin is None:
            raise RuntimeError(f"{HEADER_LIB_ID} has no pin {number}")
        pin_pos = pin.schematic_position(position, 0, "", True)
        rad = math.radians(pin.rotation + 180)
        dx, dy = symbol_to_sheet_offset(math.cos(rad), math.sin(rad), 0, "")
        scale = STUB_LENGTH / math.hypot(dx, dy)
        attach = (round(pin_pos[0] + dx * scale, 4), round(pin_pos[1] + dy * scale, 4))
        sch.add_wire(pin_pos, attach)
        if net.kind == POWER:
            sch.add_power(
                net.text, attach, project_name=project_name, instance_path=sheet.uuid_path
            )
        elif net.kind == GLOBAL:
            sch.add_global_label(net.text, attach, 180, net.shape)
        else:
            sch.add_label(net.text, attach, 0)


def _apply(
    design: _Design, plans: list[PlannedHeader], *, footprint: str, value: str, backup: bool
) -> None:
    """Write the planned headers into their sheets."""
    project_name = find_project_name(design.root)
    by_sheet: dict[Path, list[PlannedHeader]] = {}
    for plan in plans:
        by_sheet.setdefault(plan.sheet.path, []).append(plan)
    for path, sheet_plans in by_sheet.items():
        sch = Schematic.load(path)
        for net in {plan.net for plan in sheet_plans} | {plan.ground for plan in sheet_plans}:
            if net.kind == POWER:
                _ensure_power_symbol(sch, design, net.text)
        _ensure_lib_symbol(sch, design, HEADER_LIB_ID, _builtin_header_symbol().to_sexp_node())
        for plan in sheet_plans:
            _place_header(sch, plan, footprint=footprint, value=value, project_name=project_name)
        if backup:
            backup_path = f"{path}.backup-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
            shutil.copy2(path, backup_path)
            record(backup=backup_path)
            print(f"Backup created: {backup_path}")
        sch.save()


def _verify(before: _Design, plans: list[PlannedHeader], root: Path) -> list[str]:
    """Re-read the edited design and compare it with the intended netlist."""
    after = _load_design(root)
    old_pins = {pin: name for name, pins in before.net_pins.items() for pin in pins}
    new_pins = {pin: name for name, pins in after.net_pins.items() for pin in pins}
    problems = []
    for pin, name in sorted(old_pins.items()):
        if new_pins.get(pin) != name:
            problems.append(f"{'.'.join(pin)} moved from '{name}' to '{new_pins.get(pin)}'")
    for plan in plans:
        for number, net in (("1", plan.net), ("2", plan.ground)):
            actual = new_pins.get((plan.reference, number))
            if actual != net.exported:
                problems.append(
                    f"{plan.reference}.{number} is on '{actual}' instead of '{net.exported}'"
                )
    return problems


def _fmt_net(net: _Net) -> str:
    return f"'{net.text}' ({net.kind_name})"


def _restore(originals: dict[Path, bytes]) -> None:
    for path, data in originals.items():
        path.write_bytes(data)


def _report_skipped(skipped: list[tuple[_Net, str]]) -> None:
    if not skipped:
        return
    print(f"Already have a header ({len(skipped)}); use --force to add another:")
    for net, ref in skipped:
        print(f"  [skip] '{net.requested}': {ref}")


def run_add_headers(args) -> int:
    """Execute the add-headers command."""
    root = Path(args.schematic)
    try:
        design = _load_design(root)
    except (FileNotFoundError, KiCadFileNotFoundError):
        print(f"Error: Schematic not found: {root}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"Error: Cannot analyze {root}: {exc}", file=sys.stderr)
        return 1

    try:
        plans, skipped = _plan_headers(design, args)
        _position_plans(plans)
    except NetError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"Error: Cannot plan headers for {root}: {exc}", file=sys.stderr)
        return 1

    record(
        ground_net=args.ground_net,
        headers=[
            {
                "reference": plan.reference,
                "net": plan.net.text,
                "ground": plan.ground.text,
                "sheet": plan.sheet.scope,
                "position": [plan.position[0], plan.position[1]],
            }
            for plan in plans
        ],
        skipped=[{"net": net.requested, "reference": ref} for net, ref in skipped],
        placed=False,
    )

    if args.dry_run:
        print("DRY RUN - No changes will be made")
        print("=" * 60)
        print(f"Planned headers ({len(plans)}):")
        for plan in plans:
            print(
                f"  [header] {plan.reference}: pin 1 -> {_fmt_net(plan.net)}, "
                f"pin 2 -> {_fmt_net(plan.ground)} at ({plan.position[0]:.2f}, {plan.position[1]:.2f})"
                f" on sheet '{plan.sheet.scope}' ({plan.sheet.path.name})"
            )
        _report_skipped(skipped)
        return 0

    originals = {plan.sheet.path: plan.sheet.path.read_bytes() for plan in plans}
    try:
        _apply(design, plans, footprint=args.footprint, value=args.value, backup=args.backup)
        problems = _verify(design, plans, root)
    except Exception as exc:
        _restore(originals)
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    if problems:
        _restore(originals)
        print("Error: the headers did not land on their nets; files restored", file=sys.stderr)
        for problem in problems:
            print(f"  {problem}", file=sys.stderr)
        return 1

    record(placed=True, files=[str(path) for path in originals])
    print(f"Added {len(plans)} header(s):")
    for plan in plans:
        print(
            f"  [header] {plan.reference}: pin 1 -> {_fmt_net(plan.net)}, "
            f"pin 2 -> {_fmt_net(plan.ground)} on sheet '{plan.sheet.scope}'"
        )
    _report_skipped(skipped)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Add 2-pin signal and ground headers to chosen nets",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("schematic", help="Path to the root .kicad_sch file")
    parser.add_argument("nets", nargs="+", metavar="NET", help="Net to bring out to a header")
    parser.add_argument("--ground-net", default="GND", help="Ground net name (default: GND)")
    parser.add_argument(
        "--footprint",
        default=DEFAULT_FOOTPRINT,
        help=f"Header footprint (default: {DEFAULT_FOOTPRINT})",
    )
    parser.add_argument(
        "--value", default=DEFAULT_VALUE, help=f"Header value (default: {DEFAULT_VALUE})"
    )
    parser.add_argument(
        "--force", action="store_true", help="Add a header even if the net already has one"
    )
    parser.add_argument(
        "--dry-run", "-n", action="store_true", help="List the planned headers without writing"
    )
    parser.add_argument(
        "--backup", action="store_true", help="Create timestamped backups before writing"
    )
    add_format_flag(parser)

    args = parser.parse_args(argv)
    return run_with_json_summary(
        "add-headers",
        args.schematic,
        lambda: run_add_headers(args),
        output_format=args.format,
        dry_run=args.dry_run,
    )


if __name__ == "__main__":
    sys.exit(main())
