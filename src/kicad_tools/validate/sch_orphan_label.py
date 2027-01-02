"""Orphan-label ERC rule (schematic-level).

Detects named labels that connect to exactly one pin in the schematic.
A label with a meaningful name (e.g., ``UART_TX``) syntactically asserts
that the named signal exists and has at least two endpoints (one source,
one sink).  When the label only attaches to a single pin in the entire
design, the implied counterpart connection is missing -- a real design
defect that KiCad's built-in ERC does NOT catch because the label itself
syntactically resolves (it just has only one endpoint).

This is one of the four tooling improvements requested by issue #2613.
The chorus-test-revA schematic exhibits this defect: ``UART_TX``,
``UART_RX``, ``I2S_BCLK``, ``DBG_LED2`` etc. all have global labels
attached to a single MCU pin with no counterpart on the connector or
the rest of the design.

Algorithm
---------

Given a list of schematics (typically the root + every child sheet),
the rule:

1. Groups label positions by name: global labels are pooled across
   every sheet, and a name that is global anywhere in the design is
   judged only there.  Local and hierarchical labels form one group
   per name per sheet placement.
2. Walks each group's labels in order, following any wire that
   touches a label to the pin endpoints (a simple flood-fill via
   `_collect_label_pin_endpoints`), and stops the group at the second
   distinct ``(reference, pin number)`` -- the label is then not an
   orphan, whatever the remaining labels reach.
3. Reports any group whose name does not match a benign pattern
   (e.g., looks like a power net or a generic ``Net-...`` net), is
   attached to only one pin, and is not silenced by an explicit
   ``no_connect`` flag where that pin was first reached.

The rule is conservative by design -- it only fires on **named** labels
(``UART_TX`` etc.).  Default-named nets (``Net-(...)``) are categorized
by the separate single_pad_net DRC rule on the PCB side.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

# Names that look like power/ground rails should not be considered
# "intended-signal" labels.  KiCad treats these specially (a single
# pad connected to GND or +3V3 is a legitimate test point or pour
# tap).  This list is intentionally short and conservative; the
# single_pad_net DRC rule uses a richer classifier on the PCB side.
_POWER_LIKE_PATTERN = re.compile(
    r"^(?:GND|VCC|VDD|VSS|VBAT|VBUS|VPLUS|VMINUS|"
    r"\+?[\d.]+V[\d.A-Z]*|-?[\d.]+V[\d.A-Z]*|"
    r"\+[\d.A-Z]+|-[\d.A-Z]+)$",
    re.IGNORECASE,
)

# Default-named nets (``Net-(...)``) are not "intended signal" labels.
_DEFAULT_NET_PATTERN = re.compile(r"^Net-\(.+\)$")

# Coordinates close enough to be considered identical.  Schematic
# coordinates are stored in mm with 4-5 decimal places; pin positions
# are rounded to the schematic grid (1.27 mm typically).
_COORD_EPS = 0.01  # 10 micrometers -- well below any schematic grid.


@dataclass(frozen=True)
class OrphanLabelFinding:
    """A single orphan-label finding.

    Attributes:
        label_name: The label's text (e.g., ``"UART_TX"``).
        sheet: Path to the schematic sheet containing the lone pin.
        pin_ref: Component reference + pin number (e.g., ``"U8.10"``).
        position_mm: (x, y) coordinates of the lone pin in mm.
        kind: Severity hint -- always ``"error"`` because an orphan
            label is a real schematic defect.
    """

    label_name: str
    sheet: str
    pin_ref: str
    position_mm: tuple[float, float]
    kind: str = "error"


def _approx_eq(a: float, b: float, eps: float = _COORD_EPS) -> bool:
    """True when two floats are within ``eps``."""
    return abs(a - b) <= eps


def _is_intended_signal_name(label_name: str) -> bool:
    """Filter labels that look like power/ground or default-named nets.

    Args:
        label_name: The label text.

    Returns:
        True when this looks like a real named signal (e.g.,
        ``UART_TX``).  False for power rails (``+3V3``, ``GND``) and
        default-named nets (``Net-(U1-Pad3)``).
    """
    name = label_name.strip()
    if not name:
        return False
    if _POWER_LIKE_PATTERN.match(name):
        return False
    if _DEFAULT_NET_PATTERN.match(name):
        return False
    return True


def _collect_label_positions(
    schematic,
    sheet_path: str,
    global_positions: dict[str, list[tuple[float, float, str]]],
) -> dict[str, list[tuple[float, float, str]]]:
    """Collect the named label positions of one sheet placement.

    Each label kind is read once.  Global labels are cross-sheet, so
    they are appended to ``global_positions``, which the caller pools
    across the whole design.

    Args:
        schematic: A :class:`kicad_tools.schema.Schematic` instance.
        sheet_path: Path string identifying the sheet (recorded with
            every occurrence).
        global_positions: Design-wide mapping ``label_name ->
            [(x_mm, y_mm, sheet_path)]`` of global labels, extended in
            place.

    Returns:
        Mapping ``label_name -> [(x_mm, y_mm, sheet_path)]`` for this
        placement's local and hierarchical labels, pooled into one
        group per name (local labels first).
    """
    local_positions: dict[str, list[tuple[float, float, str]]] = {}
    for positions, labels in (
        # Local labels (single-sheet scope).
        (local_positions, schematic.labels),
        # Hierarchical labels -- always paired with a sheet-pin on the
        # parent sheet.  Listed here for completeness; a single
        # hierarchical label with a single pin counterpart is unusual
        # but still a valid orphan signal.
        (local_positions, schematic.hierarchical_labels),
        # Global labels (cross-sheet scope).
        (global_positions, schematic.global_labels),
    ):
        for lbl in labels:
            text = getattr(lbl, "text", "") or ""
            pos = getattr(lbl, "position", (0.0, 0.0))
            if text:
                positions.setdefault(text, []).append((pos[0], pos[1], sheet_path))
    return local_positions


def _resolve_pin_positions(
    schematic, lib_symbols: dict[str, object]
) -> list[tuple[str, str, float, float]]:
    """Resolve every pin position on every placed symbol in a sheet.

    Args:
        schematic: A :class:`kicad_tools.schema.Schematic`.
        lib_symbols: Mapping ``lib_id -> LibrarySymbol`` (resolved).
            Provided externally so the caller can prebuild it once for
            a multi-sheet design.

    Returns:
        List of tuples ``(reference, pin_number, x_mm, y_mm)`` for
        every pin on every placed (non-DNP) symbol in the sheet.
    """
    results: list[tuple[str, str, float, float]] = []
    for sym in schematic.symbols:
        if sym.dnp:
            continue
        lib_sym = lib_symbols.get(sym.lib_id)
        if lib_sym is None:
            # No library definition resolved -- skip pin position
            # extraction for this symbol.  Tests must seed the
            # library map.
            continue
        ref = sym.reference or ""
        if not ref:
            continue
        try:
            pin_positions = lib_sym.get_all_pin_positions(
                instance_pos=sym.position,
                instance_rot=sym.rotation,
                mirror=sym.mirror,
            )
        except Exception:
            # Library symbol shape unknown -- safest to skip than to
            # blow up the whole validation pass.
            continue
        for pin_num, (x, y) in pin_positions.items():
            results.append((ref, pin_num, x, y))
    return results


def _wires_at_point(wires: Iterable, point: tuple[float, float]) -> list[object]:
    """Return the wires that have an endpoint at ``point``."""
    hits = []
    px, py = point
    for w in wires:
        if (_approx_eq(w.start[0], px) and _approx_eq(w.start[1], py)) or (
            _approx_eq(w.end[0], px) and _approx_eq(w.end[1], py)
        ):
            hits.append(w)
    return hits


def _collect_label_pin_endpoints(
    label_pos: tuple[float, float],
    wires: list,
    pin_positions: list[tuple[str, str, float, float]],
) -> list[tuple[str, str, float, float]]:
    """Walk wires from a label position, collecting reached pins.

    Performs a simple flood-fill: start at the label position, walk
    every wire that has an endpoint there, hop to the opposite
    endpoint, and continue until no new endpoints are reached.  Pins
    coincident with any visited endpoint are returned.

    Args:
        label_pos: (x, y) of the label.
        wires: All wires in the relevant sheet(s).
        pin_positions: All pin positions in the relevant sheet(s).

    Returns:
        List of (ref, pin_num, x, y) pins reached from the label.
    """
    visited_points: set[tuple[float, float]] = set()
    frontier: list[tuple[float, float]] = [label_pos]

    def _round(p: tuple[float, float]) -> tuple[float, float]:
        """Snap a point to micrometer precision for set hashing."""
        return (round(p[0], 4), round(p[1], 4))

    while frontier:
        pt = frontier.pop()
        key = _round(pt)
        if key in visited_points:
            continue
        visited_points.add(key)
        for w in _wires_at_point(wires, pt):
            # Walk to opposite endpoint.
            if _approx_eq(w.start[0], pt[0]) and _approx_eq(w.start[1], pt[1]):
                other = w.end
            else:
                other = w.start
            if _round(other) not in visited_points:
                frontier.append(other)

    reached: list[tuple[str, str, float, float]] = []
    for ref, pin_num, x, y in pin_positions:
        if _round((x, y)) in visited_points:
            reached.append((ref, pin_num, x, y))
    return reached


def _lone_pin(
    occurrences: list[tuple[float, float, str]],
    per_sheet_wires: dict[str, list],
    per_sheet_pins: dict[str, list[tuple[str, str, float, float]]],
) -> tuple[str, str, float, float, str] | None:
    """Return the only distinct pin a group of same-named labels reaches.

    Two pins are the same when their ``(reference, pin number)`` match.
    The search stops at the second distinct pin: the group is then not
    an orphan, so its remaining labels are not walked.

    Args:
        occurrences: ``(x_mm, y_mm, sheet_path)`` of every label in the
            group, in the order they are walked.
        per_sheet_wires: Wires of each sheet, keyed by sheet path.
        per_sheet_pins: Pin positions of each sheet, keyed by sheet path.

    Returns:
        ``(reference, pin_number, x_mm, y_mm, sheet_path)`` where the
        pin was first reached, or ``None`` when the group reaches no
        pin or more than one.
    """
    lone: tuple[str, str, float, float, str] | None = None
    for x, y, sheet_path in occurrences:
        for ref, pin_num, px, py in _collect_label_pin_endpoints(
            (x, y), per_sheet_wires[sheet_path], per_sheet_pins[sheet_path]
        ):
            if lone is None:
                lone = (ref, pin_num, px, py, sheet_path)
            elif (ref, pin_num) != lone[:2]:
                return None
    return lone


def find_orphan_labels(
    sheets: list[tuple[str, object]],
    lib_symbols: dict[str, object],
) -> list[OrphanLabelFinding]:
    """Find orphan labels across a multi-sheet schematic design.

    Args:
        sheets: List of ``(sheet_path, Schematic)`` tuples for every
            sheet in the design (root + children).
        lib_symbols: Mapping ``lib_id -> LibrarySymbol`` resolved for
            every symbol used in the design.  The caller typically
            builds this by walking each sheet's ``lib_symbols``
            section and resolving extends chains.

    Returns:
        List of :class:`OrphanLabelFinding`.  Empty when no orphan
        labels are detected.
    """
    # Pool global-label positions across all sheets; local and
    # hierarchical labels stay per sheet placement (single-sheet scope).
    global_positions: dict[str, list[tuple[float, float, str]]] = {}
    local_positions: list[dict[str, list[tuple[float, float, str]]]] = []
    per_sheet_pins: dict[str, list[tuple[str, str, float, float]]] = {}
    per_sheet_wires: dict[str, list] = {}
    per_sheet_no_connects: dict[str, list[tuple[float, float]]] = {}

    for sheet_path, sch in sheets:
        local_positions.append(_collect_label_positions(sch, sheet_path, global_positions))
        per_sheet_pins[sheet_path] = _resolve_pin_positions(sch, lib_symbols)
        per_sheet_wires[sheet_path] = list(sch.wires)
        per_sheet_no_connects[sheet_path] = [
            (nc.position[0], nc.position[1]) for nc in sch.no_connects
        ]

    # Globals first, then each placement's local groups in sheet order.
    # A name that is global on any sheet -- even a later one -- is
    # judged once by its design-wide group, so its local groups are
    # dropped.
    groups = list(global_positions.items())
    for placement in local_positions:
        groups.extend(item for item in placement.items() if item[0] not in global_positions)

    findings: list[OrphanLabelFinding] = []
    for label_name, occurrences in groups:
        if not _is_intended_signal_name(label_name):
            continue
        lone = _lone_pin(occurrences, per_sheet_wires, per_sheet_pins)
        if lone is None:
            continue
        ref, pin_num, px, py, sheet_path = lone
        # Skip if this pin has an explicit no_connect flag.
        if any(
            _approx_eq(nx, px) and _approx_eq(ny, py)
            for nx, ny in per_sheet_no_connects[sheet_path]
        ):
            continue
        findings.append(
            OrphanLabelFinding(
                label_name=label_name,
                sheet=sheet_path,
                pin_ref=f"{ref}.{pin_num}",
                position_mm=(px, py),
            )
        )

    return findings
