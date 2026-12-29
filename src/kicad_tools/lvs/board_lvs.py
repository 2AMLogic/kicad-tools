"""Board-level LVS (Layout-vs-Schematic) comparator.

For each ``(ref, pad)`` pair present on either side, build a
``dict[(ref, pad), net_name | None]`` from the schematic and another from
the routed PCB, then diff them.  Named nets compare as plain strings -- no
rename heuristics, no power-net normalization.  Those belong in the
fleet-wide rollout (issue #3742).

The single exception is **auto-generated placeholder names** for unnamed
nets (``Net-(C11-2)`` / ``Net-(C11-Pad2)``): when both sides carry a
placeholder, the induced *pad partitions* are compared instead of the
strings, because the text is invented by whichever tool wrote the file and
carries no design intent (issue #4615).  See :func:`compare_netlists`.

KiCad's **explicit no-connect sentinel** is the other non-comparison: a
pad whose schematic pin is marked no-connect (or left floating) is written
with the single-pad net ``unconnected-(<REF>-<PINNAME>-Pad<PAD>)``, which
is normalized to ``None`` *only when it names that very pad*.  A
multi-unit symbol spells the reference with its unit letter
(``unconnected-(U1B-TEST-Pad7)``), or with the unit's custom display name
if it has one (``unconnected-(U1PortX-TEST-Pad7)``); that spelling is
honoured only for a unit the schematic really places on that pin (issues
#11987, #12008; see :func:`_schematic_unit_suffixes`).

Inputs:

* ``.kicad_sch`` — the full sheet hierarchy is walked (root sheet plus
  every ``(sheet ...)`` sub-sheet); each pin resolves to its label-bound
  net name (``VCC``, ``GND``, ``LED_ANODE``, ...) via
  :meth:`Schematic.get_net_for_pin` on its own sheet, rather than the
  post-merge ``PWR_FLAG`` blob.  A root sheet holding only ``(sheet ...)``
  symbols still binds every sub-sheet pin (issue #4099).
* ``.kicad_pcb`` — walked via :func:`kicad_tools.sexp.parse_file` and the
  ``(footprint ... (pad N ... (net K "NAME")))`` shape.  Pads with no
  ``(net ...)`` child are treated as unconnected (``None``).

A footprint declared ``(attr board_only)`` whose reference has no schematic
symbol (a plated mounting hole, say) is PCB-only by design: its pads are not
reported as missing from the schematic (issue #11989).

The comparator is pure: no logging, no side-effects, no exceptions for
mismatches.  The board recipe is the one that decides whether a dirty
result should fail the build (it raises
:class:`BoardNetlistMismatch`).
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, TypeGuard

from kicad_tools.schema.label import label_net_name
from kicad_tools.schema.pcb import _find_all_footprints
from kicad_tools.schematic.models.netlist_mixin import _component_root
from kicad_tools.sexp import SExp, parse_file

if TYPE_CHECKING:  # pragma: no cover - import cycle guard, types only
    from kicad_tools.schematic.models.schematic import Schematic
    from kicad_tools.schematic.models.symbol import SymbolDef, SymbolInstance

# An auto-generated ("placeholder") net name: the synthetic name a netlister
# invents for a connected component that carries no label or power symbol.
# Deliberately permissive about what sits inside the parentheses, because the
# spelling is tool- and version-dependent and is NOT something this comparator
# should adjudicate:
#
#   ``Net-(C11-2)``            one convention
#   ``Net-(C11-Pad2)``         the other convention
#   ``Net-(/pwr/C11-Pad2)``    sheet-qualified variants
#
# ``kicad_tools.audit.net_audit`` labels these two spellings "new style" and
# "old style" respectively; issue #4615's filed body asserted the opposite
# mapping.  That question is left unsettled *on purpose* — the comparison
# below never has to pick a winner, because it stops comparing the strings at
# all once both sides are recognized as placeholders.
_PLACEHOLDER_NET_RE = re.compile(r"^Net-\(.*\)$")

# --- Label-leg vacuity guard (issue #4681, mirroring copper's #4005 guard) ---
#
# Sentinel ``ref`` carried by the single synthetic mismatch emitted when the
# PCB side contributes **zero** net bindings (see :func:`compare_netlists`).
# Angle brackets keep it out of the legal KiCad reference-designator space,
# the same convention as :data:`kicad_tools.lvs.copper_lvs.VACUOUS_NET`.
NETLIST_VACUOUS_REF = "<vacuous>"

# Sentinel "net name" carried on the synthetic vacuity record's ``pcb_net``
# side: it states explicitly that the PCB supplied no evidence, instead of
# the ``null`` a real unconnected pad would carry.
NETLIST_VACUOUS_NET = "<no-pcb-evidence>"

# Upper bound on sheet *placements* walked by
# :func:`_walk_hierarchy_schematics`.  Since issue #5815 the walk visits one
# sheet per ``(sheet ...)`` symbol rather than one per file, so a hierarchy
# that nests repeated placements can expand exponentially.  Real designs sit
# in the tens; this cap exists only so a pathological (or maliciously
# constructed) file fails loudly instead of hanging.
_MAX_SHEET_VISITS = 10_000


def _is_placeholder_net(name: str | None) -> TypeGuard[str]:
    """True when ``name`` is an auto-generated (unnamed-net) placeholder.

    A placeholder carries no design intent: it names a node the designer
    never labelled, and its exact text is chosen by whichever tool wrote the
    file.  Explicitly named nets (``VCC``, ``DAC_CLK``, ...) are never
    placeholders and keep strict string equality.

    Typed as a :class:`~typing.TypeGuard` so a positive answer also narrows
    ``str | None`` to ``str`` for callers.
    """
    return name is not None and bool(_PLACEHOLDER_NET_RE.match(name))


def _is_sheet_path_variant(sch_net: str | None, pcb_net: str | None) -> bool:
    """True when ``pcb_net`` is a less-qualified spelling of ``sch_net``.

    KiCad scopes a plain ``(label "SENSE")`` to its sheet and names the
    resulting net ``/SENSE`` (root sheet) or ``/MCU/DBG_LED`` (one level
    down); :func:`_schematic_pin_to_net` reports the same identity.  A board
    may spell that one node differently depending on who wrote its nets:

    * ``/MCU/DBG_LED`` — KiCad's own netlist (identical: not a variant);
    * ``MCU/DBG_LED`` — the same path without the leading slash (#5815);
    * ``DBG_LED`` — kicad-tools' pure-Python netlist fallback, which does
      not qualify local labels at all (the committed
      ``boards/00-simple-led`` artifacts use this form; #5809).

    So the pair is nominated only when ``sch_net`` is sheet-qualified
    (starts with ``/``), ``pcb_net`` is **not** (a board name starting with
    ``/`` is itself a fully qualified identity and must match exactly), and
    ``pcb_net`` is either ``sch_net`` minus its leading slash or its leaf.

    That is deliberately narrower than suffix matching (issue #5826): a
    root-qualified ``/SENSE`` is never a variant of ``/ChildA/SENSE`` —
    they are two nets at different depths that merely share a leaf — and
    two different sheet paths (``/MCU/DBG_LED`` vs ``/AUX/DBG_LED``) are
    never variants either.  The direction is one-way: a *bare* schematic
    name facing a qualified board name is left alone.

    This predicate only *nominates* a pair; :func:`compare_netlists` still
    has to prove the spelling cannot mean a second net before accepting
    it.  Placeholder names are excluded — they have their own, stricter
    partition rule (issue #4615).
    """
    if sch_net is None or pcb_net is None or sch_net == pcb_net:
        return False
    if _is_placeholder_net(sch_net) or _is_placeholder_net(pcb_net):
        return False
    if not sch_net.startswith("/") or pcb_net.startswith("/") or not pcb_net:
        return False
    return pcb_net == sch_net[1:] or pcb_net == sch_net.rsplit("/", 1)[-1]


def _is_nc_sentinel(name: str, ref: str, pad: str, unit_suffixes: Collection[str] = ()) -> bool:
    """True when ``name`` is KiCad's no-connect sentinel for exactly ``(ref, pad)``.

    KiCad writes an explicitly no-connect (or floating) pin's pad with the
    single-pad net ``unconnected-(<REF>-<PINNAME>-Pad<PAD>)``.  The pin
    name is tool-chosen and not checked; what must match is the pad
    (``-Pad<PAD>)`` closes the name, so ``Pad1`` never matches ``Pad11``)
    and the reference, followed by a ``-`` so ``U1`` never matches
    ``U10``.

    A multi-unit symbol spells the reference with the owning unit's letter
    (``unconnected-(U1B-TEST-Pad7)``) or custom unit name
    (``unconnected-(U1PortX-TEST-Pad7)``; verified with ``kicad-cli``
    10.0.9, issues #11987 and #12008).  That form is accepted only for a suffix in
    ``unit_suffixes`` — the units the schematic places on *this* pin (see
    :func:`_schematic_unit_suffixes`).  An empty collection, which is what
    a single-unit part or a caller without unit evidence supplies, accepts
    the unsuffixed form only, exactly as before.
    """
    if not name.endswith(f"-Pad{pad})"):
        return False
    if name.startswith(f"unconnected-({ref}-"):
        return True
    return any(name.startswith(f"unconnected-({ref}{suffix}-") for suffix in unit_suffixes)


@dataclass(frozen=True)
class LVSMismatch:
    """A single per-pin schematic↔PCB disagreement.

    ``schematic_net`` is ``None`` when the pin is absent from the
    schematic netlist (e.g. a PCB-only pad), and ``pcb_net`` is ``None``
    when the pad is present on the board but has no ``(net ...)`` entry
    (an unconnected pad).
    """

    ref: str
    pad: str
    schematic_net: str | None
    pcb_net: str | None


@dataclass(frozen=True)
class LVSResult:
    """Outcome of comparing a schematic against a routed PCB.

    ``clean`` is ``True`` iff ``mismatches`` is empty.  Construct via
    :func:`compare_netlists`; callers should treat this as read-only.
    """

    clean: bool
    mismatches: tuple[LVSMismatch, ...]

    @property
    def vacuous(self) -> bool:
        """True when this result is the PCB-evidence vacuity verdict (#4681).

        A vacuous result means the PCB side supplied zero net bindings
        (see :func:`compare_netlists`), so the comparator observed
        nothing — ``clean`` is forced ``False`` and the sole mismatch
        carries ``ref=NETLIST_VACUOUS_REF``.  Derived from the mismatch
        list (not stored) so JSON round-trips and hand-built results
        preserve it, mirroring ``CopperLVSResult.vacuous``.
        """
        return any(m.ref == NETLIST_VACUOUS_REF for m in self.mismatches)


class BoardNetlistMismatch(Exception):
    """Raised by board recipes when LVS reports a mismatch.

    Carries the underlying :class:`LVSResult` on the ``.result``
    attribute so callers (tests, CLI wrappers) can inspect the full
    mismatch list without re-running the comparator.
    """

    def __init__(self, result: LVSResult) -> None:
        self.result = result
        super().__init__(self._format_message(result))

    @staticmethod
    def _format_message(result: LVSResult) -> str:
        if not result.mismatches:
            return "schematic/PCB netlist mismatch (no details)"
        lines = [f"schematic/PCB netlist mismatch ({len(result.mismatches)} pin(s)):"]
        for m in result.mismatches:
            lines.append(f"  {m.ref}.{m.pad}: schematic={m.schematic_net!r} pcb={m.pcb_net!r}")
        return "\n".join(lines)


def _ref_of(fp: SExp) -> str | None:
    """Resolve a footprint's reference designator across serializer dialects.

    The kicad-tools PCB generator emits ``(fp_text reference "R1" ...)``
    while a round-trip through ``kicad-cli`` rewrites the same field as
    ``(property "Reference" "R1" ...)``.  Either form may appear in a
    PCB this code reads, so probe both and return whichever is present.

    Returns ``None`` if neither form is found (which should not happen
    on a well-formed PCB; the caller decides whether to treat that as
    an error).
    """
    for ft in fp.find_all("fp_text"):
        if ft.get_string(0) == "reference":
            ref = ft.get_string(1)
            if ref:
                return ref
    for p in fp.find_all("property"):
        if p.get_string(0) == "Reference":
            ref = p.get_string(1)
            if ref:
                return ref
    return None


@dataclass(frozen=True, eq=False)
class _SheetVisit:
    """One sheet reached by :func:`_walk_hierarchy_schematics`.

    Attributes:
        sheet_path: KiCad **sheet-name path prefix** of this sheet, with no
            trailing slash: ``""`` for the root sheet, ``"/SubMcu"`` for a
            child placed under ``(property "Sheetname" "SubMcu")``,
            ``"/SubMcu/Inner"`` for a grandchild.  A local label ``NAME``
            on this sheet is the net ``f"{sheet_path}/{NAME}"`` — exactly
            the identity KiCad writes into its netlist and onto the PCB
            (``/SENSE`` at the root, ``/SubMcu/DBG_LED`` one level down;
            verified against ``kicad-cli`` 10.0.6, issues #5809 / #5815).
        schematic: The loaded :class:`~kicad_tools.schematic.models.schematic.Schematic`.
        parent: The visit of the sheet whose ``(sheet ...)`` symbol
            instantiated this one; ``None`` for the root sheet.
        parent_pins: Names and parent-sheet positions of the pins on this
            sheet symbol. Empty for the root sheet.
        uuid_path: KiCad **instance path** of this sheet — the root
            schematic's ``(uuid ...)`` followed by one sheet-symbol
            ``(uuid ...)`` per level, e.g.
            ``"/<root-uuid>/<sheet-a-uuid>"``.  Unlike :attr:`sheet_path`
            (which is built from human-readable ``Sheetname``s and can
            legitimately repeat) this is unique per *placement*, which is
            what a symbol's ``(instances ...)`` block is keyed by.  It is
            how the two placements of one shared ``Sheetfile`` get their
            own reference designators (issue #5815).
        source: Path of the ``.kicad_sch`` file this sheet was loaded from.
            Two placements of one sub-sheet share a ``source`` but differ
            in :attr:`sheet_path` and :attr:`uuid_path`.
    """

    sheet_path: str
    schematic: Schematic
    parent: _SheetVisit | None = None
    parent_pins: tuple[tuple[str, tuple[float, float]], ...] = ()
    uuid_path: str = ""
    source: Path = Path()


def _walk_hierarchy_schematics(
    sch_path: Path, *, skip_unloadable: bool = False
) -> Iterator[_SheetVisit]:
    """Yield every sheet of a hierarchy as a :class:`_SheetVisit`, root first.

    Follows ``(sheet ...)`` references the same way
    :func:`kicad_tools.operations.netlist._collect_hierarchy_components`
    does — resolving each ``Sheetfile`` relative to its parent's
    directory and guarding against circular references — so the set of
    ``(ref, pad)`` keys spans the full design, not just the root sheet.
    The walk is depth-first **pre-order**: a sheet is always yielded after
    its parent, which :func:`_schematic_pin_to_net` relies on to resolve a
    child's hierarchical labels against names its parent already resolved.

    Yielding the loaded ``Schematic`` objects (rather than only their
    net dict) lets the caller enumerate *every* pin declared on *every*
    symbol across the hierarchy, including pins that never connect to a
    net.  That preserves the "floating pins resolve to ``None``, not
    dropped" contract the single-sheet loader had.

    The sheet path is built from ``Sheetname``, not ``Sheetfile``: the
    filename is not part of a KiCad net name.  A sheet symbol that omits
    ``Sheetname`` falls back to its file stem, so an empty segment never
    collapses a child's labels onto its parent's qualification.

    **One sheet file placed twice is walked twice** (issue #5815).  KiCad
    treats every ``(sheet ...)`` symbol as its own sheet: placing
    ``mcu.kicad_sch`` as both ``MCU_A`` and ``MCU_B`` gives two independent
    sheets whose local labels are ``/MCU_A/DBG_LED`` and ``/MCU_B/DBG_LED``
    — different nets (verified against ``kicad-cli`` 10.0.6).  An earlier
    hierarchy-wide ``visited`` set walked the shared file only once, which
    dropped every pin of the second placement out of the schematic-side map
    entirely.  Cycle safety does not need that: a hierarchy is only
    *circular* when a sheet reaches one of its own **ancestors**, so the
    guard is the ancestor chain of the branch being walked, which leaves
    sibling re-placement (the legal, common case) free.

    ``_MAX_SHEET_VISITS`` bounds the walk.  Per-placement expansion is
    exponential in the worst case (N nested levels that each place the same
    sub-sheet twice yield 2**N sheets) — inherent to the format, and true of
    KiCad itself — so a pathological hierarchy raises :class:`ValueError`
    rather than hanging.  Real designs are orders of magnitude below the cap.

    With ``skip_unloadable=True`` a **child** sheet that fails to load is
    dropped together with its subtree and the walk carries on; the root sheet
    always raises.  The default keeps the strict behaviour LVS relies on.
    """
    from kicad_tools.operations.netlist import _get_sheet_entries
    from kicad_tools.schematic.models.schematic import Schematic

    visits = 0

    def _walk(
        path: Path,
        sheet_path: str,
        parent: _SheetVisit | None,
        parent_pins: tuple[tuple[str, tuple[float, float]], ...],
        uuid_path: str,
        ancestors: frozenset[Path],
    ) -> Iterator[_SheetVisit]:
        nonlocal visits
        resolved = path.resolve()
        # Ancestors only: a sheet that re-enters its own chain is circular,
        # but a sheet placed twice as a *sibling* is two legitimate sheets.
        if resolved in ancestors or not path.exists():
            return
        visits += 1
        if visits > _MAX_SHEET_VISITS:
            raise ValueError(
                f"sheet hierarchy under {sch_path} expands to more than "
                f"{_MAX_SHEET_VISITS} sheet placements; refusing to walk further"
            )
        try:
            schematic = Schematic.load(str(path))
        except Exception:
            if skip_unloadable and parent is not None:
                return
            raise
        if parent is None:
            uuid_path = f"/{getattr(schematic, 'sheet_uuid', '') or ''}"
        visit = _SheetVisit(
            sheet_path=sheet_path,
            schematic=schematic,
            parent=parent,
            parent_pins=parent_pins,
            uuid_path=uuid_path,
            source=path,
        )
        yield visit
        parent_dir = path.parent
        child_ancestors = ancestors | {resolved}
        for entry in _get_sheet_entries(path):
            segment = entry.sheetname or Path(entry.filename).stem
            yield from _walk(
                parent_dir / entry.filename,
                f"{sheet_path}/{segment}",
                visit,
                tuple(zip(entry.pin_names, entry.pin_positions, strict=True)),
                f"{uuid_path}/{entry.uuid}",
                child_ancestors,
            )

    yield from _walk(Path(sch_path), "", None, (), "", frozenset())


def _instance_reference_map(visit: _SheetVisit) -> dict[str, str]:
    """Map ``(property "Reference")`` -> this placement's reference designator.

    A ``.kicad_sch`` file stores one ``(property "Reference" ...)`` per
    symbol — a single value, however many times the sheet is placed — plus
    an ``(instances ...)`` block that records the *real* designator for each
    placement, keyed by that placement's instance path::

        (instances
          (project "chorus"
            (path "/<root-uuid>/<mcu-a-uuid>" (reference "R1")  (unit 1))
            (path "/<root-uuid>/<mcu-b-uuid>" (reference "R11") (unit 1))))

    :meth:`Schematic.get_all_pin_nets` keys its result by the *property*
    reference, so both placements of one file answer ``R1``/``R2`` and the
    second placement's pads would be attributed to the first's nets.  This
    returns the rename to apply for :attr:`_SheetVisit.uuid_path`, e.g.
    ``{"R1": "R11", "R2": "R12"}`` for the ``MCU_B`` placement above
    (issue #5815).

    Empty — meaning "use the property references as-is" — whenever the file
    has no ``(instances ...)`` data for this path.

    Callers are expected to invoke this only for a sheet file that really is
    placed more than once (see :func:`_schematic_pin_to_net`).  A singly
    placed sheet's property reference *is* its instance reference — KiCad
    keeps the two in step — so skipping it there costs nothing and spares
    the common design a second full parse of every sheet.
    """
    if not visit.uuid_path:
        return {}
    try:
        doc = parse_file(visit.source)
    except (OSError, ValueError):  # pragma: no cover - unreadable/odd sheet
        return {}

    renames: dict[str, str] = {}
    # Top-level ``(symbol ...)`` children only: ``find_all`` is recursive and
    # would also return the ``(lib_symbols ...)`` definitions and their nested
    # unit sub-symbols, none of which describe a placement.
    for sym in doc.children:
        if getattr(sym, "name", None) != "symbol" and getattr(sym, "tag", None) != "symbol":
            continue
        instances = sym.find("instances")
        if instances is None:
            continue
        prop_ref: str | None = None
        for prop in sym.find_all("property"):
            if prop.get_string(0) == "Reference":
                prop_ref = prop.get_string(1)
                break
        if not prop_ref:
            continue
        for project in instances.find_all("project"):
            for path_node in project.find_all("path"):
                if path_node.get_string(0) != visit.uuid_path:
                    continue
                ref_node = path_node.find("reference")
                inst_ref = ref_node.get_string(0) if ref_node is not None else None
                if inst_ref and inst_ref != prop_ref:
                    renames[prop_ref] = inst_ref
    return renames


def _iter_instance_symbols(sch_path: Path) -> Iterator[tuple[str, SymbolInstance, _SheetVisit]]:
    """Yield ``(reference, symbol, visit)`` for every placed symbol in a hierarchy.

    ``reference`` is the designator of *this placement* of the symbol: the
    ``(property "Reference")`` value, renamed through
    :func:`_instance_reference_map` when the symbol's sheet file is placed
    more than once (issue #5815).  A sheet placed twice therefore yields
    each of its symbols twice -- once as ``R1`` (``MCU_A``) and once as
    ``R11`` (``MCU_B``) -- so per-pin consumers (pin-type annotation,
    pin-to-pad mapping; issue #6004) see both footprints.

    Singly placed sheets -- every sheet in a non-reusing design -- are
    neither re-parsed nor renamed, so the common case is unchanged.
    """
    visits = list(_walk_hierarchy_schematics(Path(sch_path)))
    placements: dict[Path, int] = {}
    for visit in visits:
        key_path = visit.source.resolve()
        placements[key_path] = placements.get(key_path, 0) + 1
    for visit in visits:
        renames = _instance_reference_map(visit) if placements[visit.source.resolve()] > 1 else {}
        for sym in visit.schematic.symbols:
            ref = getattr(sym, "reference", "") or ""
            yield renames.get(ref, ref), sym, visit


def _unit_suffix(unit: int) -> str:
    """KiCad's subpart letter for schematic unit ``unit``: 1 -> ``A``, 27 -> ``AA``.

    This is the spelling ``kicad-cli sch export netlist`` puts in a
    multi-unit symbol's reference (``U1A``, ``U1B``; verified with KiCad
    10.0.9, which emits ``AA`` for unit 27) for a unit with no custom name
    (:meth:`SymbolDef.unit_names`).  The project's subpart-ID settings do
    not change the netlist spelling.
    """
    letters = ""
    while unit > 0:
        unit, index = divmod(unit - 1, 26)
        letters = chr(ord("A") + index) + letters
    return letters


def _schematic_unit_suffixes(sch_path: str | Path) -> dict[tuple[str, str], frozenset[str]]:
    """Map ``(ref, pad)`` to the unit suffixes KiCad may put in its NC sentinel.

    A unit's suffix is its custom display name (``(unit_name "PortX")``,
    issue #12008) if it has one, and its letter otherwise.

    KiCad names the unconnected pad of a **multi-unit** symbol
    ``unconnected-(<REF><UNIT>-<PINNAME>-Pad<PAD>)`` -- ``U1B`` for a pin
    of unit B, and the netlist lists one such net per *placed* unit's copy
    of a unit-0 (common) pin.  A single-unit symbol gets no letter, and
    neither does an unnamed pin (``~``).  So the PCB-side normalization
    needs to know which units own each pin, and that evidence lives only
    on the schematic side: :func:`compare_pin_bindings` accepts a suffixed
    sentinel only for a suffix recorded here.

    For each placed reference:

    * a single-unit part contributes nothing, so its pads accept the
      unsuffixed sentinel only -- a stray ``U1B`` on a one-unit ``U1``
      still mismatches;
    * a pin owned by unit N (``Pin.unit == N``) admits ``{suffix(N)}``
      when that unit is placed, and nothing when it is not (a pin of an
      unplaced unit never reaches the PCB);
    * a unit-0 common pin admits the suffixes of every placed unit, since
      each placed unit's copy is a netlist node for this very pad;
    * an unnamed pin (``~``) admits nothing: KiCad spells its sentinel
      ``unconnected-(<REF>-Pad<PAD>)`` whatever unit draws it.

    References are the per-placement designators of
    :func:`_iter_instance_symbols` -- the same ones
    :func:`_schematic_pin_to_net` keys its pins by -- so a sheet file
    placed twice maps each placement's own units.  A schematic path that
    does not exist yields an empty map (the walk finds no sheet), which
    leaves callers that monkeypatch the pin map with today's behaviour.
    """
    placed: dict[str, set[int]] = {}
    defs: dict[str, SymbolDef] = {}
    for ref, sym, _visit in _iter_instance_symbols(Path(sch_path)):
        if not ref or ref.startswith("#"):
            continue
        placed.setdefault(ref, set()).add(getattr(sym, "unit", 1) or 1)
        symbol_def = getattr(sym, "symbol_def", None)
        if symbol_def is not None:
            defs.setdefault(ref, symbol_def)

    out: dict[tuple[str, str], frozenset[str]] = {}
    for ref, units in placed.items():
        symbol_def = defs.get(ref)
        if symbol_def is None:
            continue
        if symbol_def.unit_count() < 2 and len(units) < 2:
            continue
        names = symbol_def.unit_names()
        for pin in symbol_def.pins:
            if not pin.number or pin.name in ("", "~"):
                continue
            pin_unit = getattr(pin, "unit", 0)
            if pin_unit == 0:
                owners = units
            elif pin_unit in units:
                owners = {pin_unit}
            else:
                continue
            key = (ref, pin.number)
            suffixes = frozenset(names.get(unit) or _unit_suffix(unit) for unit in owners)
            out[key] = out.get(key, frozenset()) | suffixes
    return out


def _sheet_net_identities(
    visit: _SheetVisit, priorities: dict[str, tuple[int, int, str]]
) -> dict[str, str]:
    """Scope authored names and record which name can drive a connected sheet port."""
    sch = visit.schematic
    sheet_path = visit.sheet_path
    depth = sheet_path.count("/")
    port_names = {name for name, _ in visit.parent_pins}
    identities: dict[str, str] = {}

    def record(text: str, path: str | None, kind: int) -> None:
        if text:
            name = label_net_name(text, path)
            identities[text] = name
            rank = (kind, depth, name)
            priorities[name] = min(priorities.get(name, rank), rank)

    # KiCad chooses a global/power name before a local label, then a
    # hierarchical port. Among labels of equal kind, the shallower sheet wins.
    for label in sch.labels:
        record(label.text, sheet_path, 1)
    for port in sch.hier_labels:
        record(port.text, sheet_path if port.text in port_names else None, 2)
    for gl in sch.global_labels:
        record(gl.text, None, 0)
    for pwr in sch.power_symbols:
        if pwr.net_name:
            record(pwr.net_name, None, 0)
    return identities


def _connect_sheet_ports(
    ports: list[tuple[tuple[float, float], str]],
    parent: dict,
    names: dict[tuple[float, float], list[str]],
    aliases: dict[str, str],
) -> None:
    """Link names only where the wire meets a matching sheet pin or hierarchical label."""
    port_wires = {}
    for point, port in ports:
        root = _component_root(parent, point)
        port_wires[root] = port
        names.setdefault(point, []).append(port)
    for point, group in names.items():
        connected_port = port_wires.get(_component_root(parent, point))
        if connected_port is not None:
            for name in group:
                aliases[_component_root(aliases, name)] = _component_root(aliases, connected_port)


def _schematic_pin_to_net(sch_path: Path) -> dict[tuple[str, str], str | None]:
    """Build ``{(ref, pad) -> net_name | None}`` for every pin in the schematic.

    Walks the full sheet hierarchy: the root ``.kicad_sch`` plus every
    sub-sheet referenced via ``(sheet ...)``.  On a root sheet that
    contains only ``(sheet ...)`` symbols (all components living in
    sub-sheets — the normal organization for a non-trivial board), the
    previous single-file loader saw zero symbols and bound zero pads,
    making LVS vacuous (issue #4099).  This version resolves every
    sub-sheet pin as well.

    Each sheet builds its connectivity graph once for all its pins and ports.
    Local labels, global labels and power symbols contribute names. A PWR_FLAG
    declares a driver and does not name or connect distinct power rails.

    The returned value is a net **identity**, not a per-pin display label:
    every pin on one connected component maps to the same string, including
    unnamed components (whose auto-generated ``Net-(...)`` name is derived
    from the component's canonical representative pin — see
    :func:`kicad_tools.schematic.models.netlist_mixin.auto_net_name`).  That
    property is load-bearing for :func:`copper_lvs.compare_partitions`,
    which treats two distinct strings inside one copper component as a
    short; before issue #4615 an unnamed node answered a different name to
    every pad and manufactured C(k, 2) false shorts.

    ``None`` indicates a floating pin (declared on the symbol but not
    connected to anything on its sheet), matching the convention used for
    unconnected PCB pads.

    **Local labels are sheet-qualified** (issues #5809 / #5815 / #5826).
    A plain ``(label "SENSE")`` is scoped to its sheet, and KiCad names the
    resulting net with that sheet's path — ``/SENSE`` on the root sheet,
    ``/SubMcu/DBG_LED`` inside a sheet named ``SubMcu``.  Two sibling
    sheets that reuse one label text are therefore two nets, not one.
    Global and power names span the hierarchy. A matching sheet pin joins
    the actual wires on its two sheets. The strongest label on that connection
    supplies the identity for both halves.

    **One sheet file placed twice is two sheets** (issue #5815), each with
    its own qualification (``/MCU_A/DBG_LED`` vs ``/MCU_B/DBG_LED``) and its
    own reference designators, taken from each symbol's ``(instances ...)``
    block via :func:`_instance_reference_map`. Sheet-pin connections are
    resolved at their positions on each parent placement, including wires
    without a parent label.
    """
    out: dict[tuple[str, str], str | None] = {}
    visits = list(_walk_hierarchy_schematics(Path(sch_path)))
    placements: dict[Path, int] = {}
    ports: dict[_SheetVisit, list[tuple[tuple[float, float], str]]] = {}
    for visit in visits:
        key_path = visit.source.resolve()
        placements[key_path] = placements.get(key_path, 0) + 1
        if visit.parent is None:
            continue
        # Sheet pins and child labels mate by name, but their connections to
        # the wiring on each side are determined by their actual positions.
        declared = {name for name, _ in visit.parent_pins}
        active = set()
        for label in visit.schematic.hier_labels:
            if label.text in declared:
                active.add(label.text)
                point = (round(label.x, 2), round(label.y, 2))
                ports.setdefault(visit, []).append(
                    (point, label_net_name(label.text, visit.sheet_path))
                )
        for name, point in visit.parent_pins:
            if name in active:
                ports.setdefault(visit.parent, []).append(
                    (point, label_net_name(name, visit.sheet_path))
                )

    aliases: dict[str, str] = {}
    priorities: dict[str, tuple[int, int, str]] = {}
    for visit in visits:
        sch = visit.schematic
        identities = _sheet_net_identities(visit, priorities)
        parent, labels, pins = sch._build_connectivity_graph()
        names = {pos: [identities.get(raw, raw) for raw in group] for pos, group in labels.items()}
        if visit in ports:
            _connect_sheet_ports(ports[visit], parent, names, aliases)
        # One sheet file placed twice answers the same property-based
        # reference designators on both placements; rename each placement's
        # pins to the designator its ``(instances ...)`` block records, so
        # ``MCU_B``'s pads land on ``R11``/``R12`` rather than overwriting
        # ``MCU_A``'s ``R1``/``R2`` (issue #5815).  Skipped outright for a
        # singly-placed sheet -- every sheet in a non-reusing design -- so
        # the usual case pays no extra parse and is bit-for-bit unchanged.
        renames = _instance_reference_map(visit) if placements[visit.source.resolve()] > 1 else {}
        for (ref, pad), net in sch._pin_nets_from_graph(parent, names, pins).items():
            out[(renames.get(ref, ref), pad)] = net
    # Port connections can cross several sheets in either direction. Choose
    # one name for each complete group after collecting all its drivers.
    groups: dict[str, list[str]] = {}
    for name in aliases:
        groups.setdefault(_component_root(aliases, name), []).append(name)
    resolved: dict[str, str] = {}
    for members in groups.values():
        # Unlisted names come from implicit global power-input pins.
        winner = min(members, key=lambda name: priorities.get(name, (0, 0, name)))
        resolved.update(dict.fromkeys(members, winner))
    return {pad: resolved.get(net, net) if net is not None else None for pad, net in out.items()}


class _PcbPinMap(dict[tuple[str, str], str | None]):
    """A PCB pin map that also carries the footprints' PCB-only declarations.

    ``board_only_refs`` holds the references whose footprints are *all*
    ``(attr board_only)``.  Their pads stay in the map: whether such a
    reference really has no symbol is for the schematic side to say.
    """

    board_only_refs: frozenset[str] = frozenset()


def _pcb_pin_to_net(pcb_path: Path) -> _PcbPinMap:
    """Build ``{(ref, pad) -> net_name | None}`` from a routed PCB.

    ``None`` means the pad exists on the board but has no ``(net ...)``
    binding (unconnected).  Pads without a numeric label and footprints
    without a resolvable reference are skipped silently — they cannot
    take part in an LVS comparison.
    """
    doc = parse_file(pcb_path)
    out = _PcbPinMap()
    board_only: set[str] = set()
    ordinary: set[str] = set()
    for fp in _find_all_footprints(doc):
        ref = _ref_of(fp)
        if ref is None:
            continue
        attr = fp.find_child("attr")
        is_board_only = attr is not None and "board_only" in attr.get_atoms()
        (board_only if is_board_only else ordinary).add(ref)
        for pad in fp.find_all("pad"):
            pad_num = pad.get_string(0)
            if pad_num is None:
                continue
            net = pad.find("net")
            net_name: str | None
            if net is None:
                net_name = None
            elif len(net.children) == 1 and isinstance(net.get_value(0), str):
                # KiCad 10: (net "NAME"). Check the atom type rather than
                # coercing it: (net 5) is not a name, but (net "5") is.
                net_name = net.get_string(0)
            else:
                # ``(net K "NAME")`` — index 0 is the net number, index 1
                # the human-readable name.
                net_name = net.get_string(1)
            out[(ref, pad_num)] = net_name
    out.board_only_refs = frozenset(board_only - ordinary)
    return out


def compare_netlists(sch_path: str | Path, pcb_path: str | Path) -> LVSResult:
    """Compare schematic and routed PCB netlists per-pin.

    The comparison is the simplest possible: for every ``(ref, pad)``
    key that appears in either dict, both sides must agree on the net
    name (string equality, no normalization).  Mismatches include:

    * Pin present in schematic, absent from PCB (``pcb_net=None``).
    * Pin present in PCB, absent from schematic (``schematic_net=None``).
    * Pin present on both sides but with different net names.

    The PCB's net-0 default ("no net") is treated as ``None`` on the PCB
    side -- it's the "no connection" sentinel, not a real net name.

    **Auto-generated placeholder names are compared by partition, not by
    string** (issue #4615).  An unnamed net's name (``Net-(C11-2)``,
    ``Net-(C11-Pad2)``) is invented by the netlister — the spelling
    convention and the representative pin both vary by tool and version —
    so when *both* sides carry a placeholder, the pads the schematic puts
    on that node must equal the pads the PCB puts on its node, and the
    strings themselves are not compared.  Nothing else is relaxed: a
    placeholder facing a real named net (or a floating/unconnected side)
    still mismatches, a pad bound to a *different* unnamed node still
    mismatches because the pad sets differ, and explicitly named nets keep
    exact string equality.

    **A local net's less-qualified spelling is accepted as an alias for
    its sheet-qualified identity where that is unambiguous** (issues #5809,
    #5815, #5826).  A local label is a sheet-scoped name: KiCad writes it
    ``/SENSE`` (root sheet) or ``/SubMcu/SENSE`` (child sheet), while a
    board may carry ``SubMcu/SENSE`` or, from kicad-tools' pure-Python
    netlist fallback, bare ``SENSE``.  Such a spelling matches only when it
    is a variant of exactly one schematic net, is not a net of its own, the
    board does not also use the qualified spelling, and the schematic net
    is spelled one consistent way across all of its pads on the board.
    Nothing broader is relaxed: a different leaf (``/SENSE`` vs
    ``RETURN``) is a swap and still mismatches; a board name starting with
    ``/`` must match exactly, so ``/SENSE`` vs ``/SubMcu/SENSE`` (different
    depths) and ``/MCU/X`` vs ``/AUX/X`` (different sheets) still mismatch;
    two sibling sheets that each carry a local ``SENSE`` grant no alias at
    all, so a board that collapses them onto one bare ``SENSE`` still fails
    on every affected pad.

    **KiCad's no-connect sentinel is collapsed for the pad it names**
    (issues #4003, #11987).  A pad whose schematic pin is no-connect or
    floating is written ``unconnected-(<REF>-<PINNAME>-Pad<PAD>)`` and
    compares equal to the schematic's ``None`` only when the sentinel
    names that very pad: another pad's or another reference's sentinel,
    and any sentinel under a schematic pin that expects a real net, still
    mismatches.  A multi-unit symbol spells the reference with its unit
    letter or custom unit name (``unconnected-(U1B-TEST-Pad7)``), so the
    schematic is walked for the units placed on each pin
    (:func:`_schematic_unit_suffixes`)
    and a suffix that does not own the pin -- another unit, a unit the
    part does not have, or any suffix on a single-unit part -- still
    mismatches.

    **PCB-only footprints** (issue #11989): when every footprint carrying a
    reference is ``(attr board_only)`` and no schematic symbol carries that
    reference, its pads are not reported as absent from the schematic.  The
    BOM and placement exclusion flags, the reference prefix and the footprint
    name grant nothing.  A symbol with that reference, even one without the
    pad's number, keeps the comparison strict.

    Args:
        sch_path: Path to a root ``.kicad_sch``.  The full sheet
            hierarchy is walked — every ``(sheet ...)`` sub-sheet is
            loaded and its pins are bound, not just the root sheet
            (issue #4099).
        pcb_path: Path to a ``.kicad_pcb`` (routed or unrouted; routing
            does not affect the netlist).

    Returns:
        :class:`LVSResult`.  Always returned -- mismatches are data, not
        exceptions.  Callers (recipes) raise
        :class:`BoardNetlistMismatch` themselves when they want to fail.

        **Vacuity guard (issue #4681):** when the PCB supplies zero net
        bindings while the board has pads and the schematic binds >=1
        pin, the result is a single synthetic mismatch with
        ``ref=NETLIST_VACUOUS_REF`` / ``pcb_net=NETLIST_VACUOUS_NET``
        (and ``LVSResult.vacuous`` is ``True``) instead of one
        pseudo-mismatch per bound schematic pin.  The result is still
        dirty: no evidence is not a pass (same rationale as the copper
        leg's #4005 guard).
    """
    sch_path = Path(sch_path)
    pcb_path = Path(pcb_path)

    sch_map = _schematic_pin_to_net(sch_path)
    pcb_map = _pcb_pin_to_net(pcb_path)
    unsymbolled: frozenset[str] = getattr(pcb_map, "board_only_refs", frozenset())
    if unsymbolled:
        # Ask the placed symbols, not ``sch_map``: a symbol with no pins
        # contributes no key there but still exists.
        unsymbolled -= {ref for ref, _sym, _visit in _iter_instance_symbols(sch_path)}
    pcb_only = frozenset(key for key in pcb_map if key[0] in unsymbolled)
    return compare_pin_bindings(
        sch_map, pcb_map, pcb_only=pcb_only, sch_unit_suffixes=_schematic_unit_suffixes(sch_path)
    )


def compare_pin_bindings(
    sch_map: dict[tuple[str, str], str | None],
    pcb_map: dict[tuple[str, str], str | None],
    *,
    pcb_only: frozenset[tuple[str, str]] = frozenset(),
    sch_unit_suffixes: Mapping[tuple[str, str], Collection[str]] | None = None,
) -> LVSResult:
    """Compare extracted per-pin net identities using the board LVS alias and partition rules.

    ``sch_unit_suffixes`` maps a schematic ``(ref, pad)`` to the unit
    suffixes KiCad may spell into that pin's no-connect sentinel
    (:func:`_schematic_unit_suffixes`).  Omit it -- as callers holding
    only pin maps do -- and only the unsuffixed ``unconnected-(<REF>-...)``
    sentinel is collapsed.

    ``pcb_only`` names PCB pads that have no schematic counterpart by design.
    They are never reported and are not PCB evidence for the vacuity guard,
    but their net names still count when judging whether a spelling is
    ambiguous.
    """

    # --- Vacuity guard (issue #4681, mirroring the copper leg's #4005
    #     guard): when the PCB side supplies **zero** net bindings — every
    #     pad lacks a ``(net ...)`` child or carries only the empty net-0
    #     name — while the board has pads and the schematic binds at least
    #     one pin, the comparator has no PCB evidence at all.  Diffing
    #     anyway would emit one pseudo-mismatch per bound schematic pin
    #     (264 all-``pcb_net=null`` records on the #4681 board), which
    #     reads as N real defects instead of one degraded input.  Refuse:
    #     return a single synthetic record so the result is still dirty
    #     (no evidence is not a pass) and consumers see an explicit
    #     vacuous verdict.
    #
    #     Raw (pre-normalization) bindings count as evidence on purpose:
    #     an explicit no-connect sentinel (``unconnected-(REF-PIN-PadN)``)
    #     is a deliberate per-pad binding even though it normalizes to
    #     ``None`` below, so a small board of NC pads still gets the real
    #     per-pad diff (test_board_lvs_nc_sentinel.py pins that).  Any
    #     board with >=1 net-bearing pad is likewise unchanged — genuine
    #     partial mismatches keep their per-pad records.
    sch_bound = sum(1 for v in sch_map.values() if v is not None)
    # non-None AND non-empty; a PCB-only pad says nothing about the schematic.
    pcb_bound = sum(1 for k, v in pcb_map.items() if v and k not in pcb_only)
    if pcb_map and sch_bound and not pcb_bound:
        vacuity = LVSMismatch(
            ref=NETLIST_VACUOUS_REF,
            pad=f"board_pads={len(pcb_map)}",
            schematic_net=f"sch_bound_pins={sch_bound}",
            pcb_net=NETLIST_VACUOUS_NET,
        )
        return LVSResult(clean=False, mismatches=(vacuity,))

    # The PCB's net 0 — encoded as an empty-string ``(net 0 "")`` net
    # name — is the "no connection" placeholder, not a real net.
    # Collapse it to ``None`` so unconnected pads compare equal to
    # schematic pins that genuinely lack a net (floating pin).
    #
    # KiCad's *explicit* no-connect encoding is normalized the same way:
    # a pad on a pin marked NC in the schematic is emitted with the
    # sentinel net ``unconnected-(<REF>-<PINNAME>-Pad<PAD>)`` (single-pad
    # by construction; kct's DRC ``single_pad_net`` rule already treats it
    # as "explicit no-connect, no action required").  It is only collapsed
    # when the sentinel names *this very pad* — a pad carrying some OTHER
    # pad's unconnected sentinel is a genuine anomaly and still mismatches.
    # A schematic pin that expects a real net over a PCB no-connect also
    # still mismatches (sch side is non-None).
    #
    # A multi-unit symbol spells the reference with the owning unit's
    # letter or custom name (``unconnected-(U1B-TEST-Pad7)``, issues
    # #11987 and #12008).  That suffix is honoured only when the schematic places that unit on this pin:
    # ``sch_unit_suffixes`` comes from the symbol definitions and placed
    # units, so ``U1C`` on a two-unit part, ``U1A`` on unit B's pin, or
    # any letter on a single-unit part is a foreign sentinel and keeps
    # its mismatch.  Callers that supply no units get the unsuffixed rule
    # alone.
    def _norm_pcb(name: str | None, ref: str, pad: str) -> str | None:
        if name is None or name == "":
            return None
        if _is_nc_sentinel(name, ref, pad, (sch_unit_suffixes or {}).get((ref, pad), ())):
            return None
        return name

    # Stable iteration order: union of keys, sorted by (ref, pad) so the
    # output is deterministic for golden-file tests.
    all_keys = sorted(set(sch_map) | set(pcb_map))
    norm_pcb_map = {key: _norm_pcb(pcb_map.get(key), key[0], key[1]) for key in all_keys}

    # --- Placeholder-vs-placeholder: compare partitions, not strings ---
    #
    # An unnamed net's name is invented, not designed: kct derives it from
    # the lexicographically smallest pin on the node, KiCad derives it from
    # its own representative, and the two spellings differ by convention
    # (``Net-(C11-2)`` vs ``Net-(C11-Pad2)``) as well as by representative.
    # Comparing those strings makes every pad on every unnamed net mismatch
    # even when both sides describe *exactly the same* connectivity — the
    # failure that would simply have taken over the ``LVS: FAILED`` line
    # once the copper-side splintering of issue #4615 was fixed.
    #
    # So when BOTH sides carry a placeholder, compare the induced pad
    # partitions instead: the set of pads the schematic puts on that node
    # must equal the set of pads the PCB puts on its node.  This is strictly
    # a *renaming* tolerance, not a relaxation:
    #
    #   * placeholder vs real named net (either direction) -> still compared
    #     as strings, still mismatches;
    #   * placeholder vs ``None`` (floating / unconnected) -> still mismatches;
    #   * a pad bound to a DIFFERENT unnamed node than the schematic says ->
    #     the two pad sets differ, so it still mismatches (as do the other
    #     pads on both affected nodes);
    #   * explicitly named nets are untouched — exact string equality.
    #
    # Groups are built only over keys where BOTH sides carry a placeholder.
    # A pad that is one-sided, floating, or bound to a real named net on
    # either side is already judged on its own key by the rules above, and
    # excluding it keeps its verdict from smearing across every other pad
    # that shares its net.  Detection is unaffected: any pad whose two sides
    # disagree about *which* unnamed node it belongs to is a both-placeholder
    # key by construction, so it is still inside the partitions being diffed.
    sch_groups: dict[str, set[tuple[str, str]]] = {}
    pcb_groups: dict[str, set[tuple[str, str]]] = {}
    for key in sorted(set(sch_map) & set(pcb_map)):
        sch_name = sch_map.get(key)
        pcb_name = norm_pcb_map.get(key)
        if _is_placeholder_net(sch_name) and _is_placeholder_net(pcb_name):
            sch_groups.setdefault(sch_name, set()).add(key)
            pcb_groups.setdefault(pcb_name, set()).add(key)

    # --- Less-qualified spellings of one local net (#5809 / #5815 / #5826) ---
    #
    # A local label's net identity is ``/SENSE`` (root) or ``/SubMcu/SENSE``
    # (child) in KiCad and in :func:`_schematic_pin_to_net`, but a board may
    # carry ``SubMcu/SENSE`` (no leading slash) or bare ``SENSE`` (kicad-tools'
    # pure-Python netlist fallback).  :func:`_is_sheet_path_variant`
    # nominates such a pair; it is accepted only **where the two documents
    # prove the spelling cannot mean a second net**.  Four conditions, all
    # required:
    #
    #   1. the board spelling is a variant of exactly one schematic identity.
    #      Two sibling sheets that each label a net ``SENSE`` give
    #      ``/A/SENSE`` and ``/B/SENSE``; a board that binds both sheets'
    #      pads to one bare ``SENSE`` has shorted two nets, so no alias is
    #      granted and every affected pad is reported (#5815's criterion);
    #   2. the board spelling is not itself a schematic net identity —
    #      otherwise a global label / power net named ``SENSE`` would be
    #      conflated with the local ``/A/SENSE``;
    #   3. the PCB does not *also* use the qualified spelling anywhere.  A
    #      board carrying both ``/A/SENSE`` and ``SENSE`` is distinguishing
    #      two nets; honouring its distinction keeps the mismatch;
    #   4. the schematic net is spelled **one way** across all of its own
    #      pads on the board (issue #5826).  A net whose pads carry both
    #      ``MCU/X`` and ``X`` is split in two on the board — a real open —
    #      and no pad of it is excused.  Only spellings of *this* net count:
    #      a pad the board binds to an unrelated net is judged on its own key
    #      and does not smear its verdict onto the net's other pads.
    #
    # This is narrower than "ignore slashes" in every direction that
    # matters.  A different leaf name is never an alias, so a swap
    # (``/SENSE`` vs ``RETURN``) is still reported.  A board name that starts
    # with ``/`` is a fully qualified identity and must match exactly, so
    # ``/SENSE`` (root) vs ``/SubMcu/SENSE`` (child) — genuinely different
    # nets in KiCad — and ``/MCU/X`` vs ``/AUX/X`` still mismatch.  And the
    # tolerance is one-directional: a *schematic* net that is bare while the
    # PCB is qualified is left alone, because that is the sheet-pin case whose
    # correct name depends on what the parent wires to the pin (issue #4099
    # Phase 2); inventing an alias there could paper over a real cross-sheet
    # binding error.
    sch_names = {name for name in sch_map.values() if name is not None}
    pcb_names = {name for name in norm_pcb_map.values() if name is not None}
    qualified_sch_names = {name for name in sch_names if name.startswith("/")}
    owners: dict[str, set[str]] = {}
    for pcb_name in pcb_names:
        for sch_name in qualified_sch_names:
            if _is_sheet_path_variant(sch_name, pcb_name):
                owners.setdefault(pcb_name, set()).add(sch_name)
    # Every spelling (exact or variant) the board gives each schematic net.
    spellings: dict[str, set[str]] = {}
    for key in set(sch_map) & set(pcb_map):
        sch_name = sch_map[key]
        pcb_name = norm_pcb_map.get(key)
        if sch_name is None or pcb_name is None:
            continue
        if pcb_name == sch_name or _is_sheet_path_variant(sch_name, pcb_name):
            spellings.setdefault(sch_name, set()).add(pcb_name)

    def _is_alias_of(qualified: str | None, variant: str | None) -> bool:
        """True when PCB-side ``variant`` unambiguously means ``qualified``."""
        if qualified is None or variant is None:
            return False
        if not _is_sheet_path_variant(qualified, variant):
            return False
        return (
            owners.get(variant) == {qualified}  # (1) unique owner
            and variant not in sch_names  # (2) not a net of its own
            and qualified not in pcb_names  # (3) board keeps the short form
            and spellings.get(qualified) == {variant}  # (4) one spelling per net
        )

    mismatches: list[LVSMismatch] = []
    for key in all_keys:
        ref, pad = key
        sch_net = sch_map.get(key)
        pcb_net = norm_pcb_map[key]
        if sch_net == pcb_net or key in pcb_only:
            continue
        if (
            _is_placeholder_net(sch_net)
            and _is_placeholder_net(pcb_net)
            and sch_groups.get(sch_net) == pcb_groups.get(pcb_net)
        ):
            # Same physical node, different invented spelling — not a defect.
            continue
        if _is_alias_of(sch_net, pcb_net):
            # One local net: sheet-qualified on the schematic side, spelled
            # with a shorter path on the board, and unambiguously the same
            # net (#5809 / #5815 / #5826).
            continue
        mismatches.append(
            LVSMismatch(
                ref=ref,
                pad=pad,
                schematic_net=sch_net,
                pcb_net=pcb_net,
            )
        )

    return LVSResult(clean=not mismatches, mismatches=tuple(mismatches))
