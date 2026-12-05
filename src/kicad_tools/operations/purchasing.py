"""Copy schematic purchasing fields onto PCB footprints, preserving the file's text (issue #11598).

``LCSC``, ``MPN`` and ``Manufacturer`` travel with the part: a BOM or CPL built
from the PCB alone orders from the footprint's copy of them (issue #11596).
:func:`kicad_tools.schema.bom.set_purchasing_fields` writes them onto a loaded
:class:`~kicad_tools.schema.pcb.PCB`, which is what a generator calls as it
places each footprint.

A board whose placement or routing is a reviewed, hash-bound artifact (board
07's ``authored-source`` and ``reviewed-routing`` fixtures) is published as a
*copy* of that artifact, and a load/save round trip would re-serialize every
line of it. :func:`annotate_pcb_file_purchasing_fields` is for those copies: it
rewrites the ``.kicad_pcb`` file **in place, preserving its existing text
byte-for-byte** apart from the properties it adds or the values it replaces,
the way :func:`kicad_tools.operations.pintype.annotate_pcb_file_pintypes`
carries pad pin types and ``boards/07-matchgroup-test/real_design/build_source.py``
carries library IDs.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from kicad_tools.core.schematic_uuids import UuidMinter, uuids_in_text

from .pintype import (
    _child_separator,
    _footprint_reference,
    _iter_footprint_spans,
    _quote,
    _scan_spans,
)

__all__ = ["PurchasingAnnotation", "annotate_pcb_file_purchasing_fields"]

_PROPERTY_RE = re.compile(r'(\(\s*property\s+)("(?:[^"\\]|\\.)*")(\s+)("(?:[^"\\]|\\.)*")')
_LAYER_RE = re.compile(r'\(\s*layer\s+"([^"]*)"')
_IDENTITY_RE = re.compile(r'\(\s*(?:uuid|tstamp)\s+"?([0-9A-Fa-f-]{36})"?')
_BOARD_ONLY_RE = re.compile(r"\bboard_only\b")
_ESCAPES = {"n": "\n", "t": "\t", "r": "\r"}


@dataclass
class PurchasingAnnotation:
    """Result of one pass over a board."""

    #: ``REF.Field`` hidden properties created, e.g. ``["R1.LCSC", "R1.MPN"]``.
    written: list[str] = field(default_factory=list)
    #: ``REF.key`` existing properties whose stale value was rewritten.
    replaced: list[str] = field(default_factory=list)
    #: Footprints that already carried every field their symbol has.
    unchanged: int = 0


def _unquote(token: str) -> str:
    return re.sub(r"\\(.)", lambda m: _ESCAPES.get(m.group(1), m.group(1)), token[1:-1])


def _indent_unit(text: str, anchor) -> str:
    """Indentation from a node to its children, as the line after *anchor* writes it."""
    if anchor.children:
        unit = text[text.rfind("\n", 0, anchor.children[0].start) + 1 : anchor.children[0].start]
        own = text[text.rfind("\n", 0, anchor.start) + 1 : anchor.start]
        if unit and not unit.strip() and unit.startswith(own):
            return unit[len(own) :]
    return "\t"


def _hidden_property(key: str, value: str, uuid: str, layer: str, layout: tuple) -> str:
    """A hidden ``property`` node, laid out like the sibling it follows."""
    sep, unit, multiline = layout
    head = f"(property {_quote(key)} {_quote(value)}"
    single = f'(at 0 0 0) (layer "{layer}") (hide yes) (uuid "{uuid}") (effects (font (size 1 1))))'
    if not multiline:
        return f"{sep}{head} {single}"
    indent = sep.strip("\n")
    inner = "\n" + indent + unit
    return (
        f"{sep}{head}"
        f"{inner}(at 0 0 0)"
        f'{inner}(layer "{layer}")'
        f"{inner}(hide yes)"
        f'{inner}(uuid "{uuid}")'
        f"{inner}(effects"
        f"{inner}{unit}(font"
        f"{inner}{unit}{unit}(size 1 1)"
        f"{inner}{unit})"
        f"{inner})"
        f"\n{indent})"
    )


def _fab_layer(text: str, fp) -> str:
    node = next((c for c in fp.children if c.name == "layer"), None)
    found = _LAYER_RE.match(text, node.start) if node else None
    copper = found.group(1) if found else "F.Cu"
    return f"{copper.rsplit('.', 1)[0]}.Fab"


def _identity(text: str, fp, fallback: str) -> str:
    node = next((c for c in fp.children if c.name in ("uuid", "tstamp")), None)
    found = _IDENTITY_RE.match(text, node.start) if node else None
    return found.group(1) if found else fallback


def _is_board_only(text: str, fp) -> bool:
    attr = next((c for c in fp.children if c.name == "attr"), None)
    return attr is not None and _BOARD_ONLY_RE.search(text[attr.start : attr.end]) is not None


def _insertion_layout(text: str, fp) -> tuple[int, tuple]:
    """Where a footprint's next property goes, and how it is laid out."""
    properties = [c for c in fp.children if c.name == "property"]
    anchor = properties[-1] if properties else (fp.children[-1] if fp.children else None)
    if anchor is None:
        return fp.end - 1, (" ", "\t", False)
    multiline = "\n" in text[anchor.start : anchor.end]
    return anchor.end, (_child_separator(text, anchor.start), _indent_unit(text, anchor), multiline)


def annotate_pcb_file_purchasing_fields(
    pcb_path: str | Path,
    sch_path: str | Path,
    *,
    dry_run: bool = False,
) -> PurchasingAnnotation:
    """Write each symbol's purchasing fields onto its footprint in *pcb_path*.

    Only the ``(property ...)`` children carrying ``LCSC``, ``MPN`` or
    ``Manufacturer`` change; every other byte of the file is kept. A field is
    stored under its canonical name and under every alias the footprint already
    spells it as, so a library default cannot survive as a stale second
    opinion. A new property is hidden; an existing one keeps its display
    settings. Footprints are never asked for a field their symbol lacks, and a
    board-only footprint has no symbol to copy from.

    Args:
        pcb_path: ``.kicad_pcb`` file to rewrite.
        sch_path: Root ``.kicad_sch`` of the design.
        dry_run: Compute the result without writing the file.
    """
    from kicad_tools.schema.bom import PURCHASING_FIELDS, extract_bom, purchasing_fields

    pcb_path = Path(pcb_path)
    text = pcb_path.read_text(encoding="utf-8")
    minter = UuidMinter(uuids_in_text(text))
    wanted = {
        item.reference: purchasing_fields(
            {"Manufacturer": item.manufacturer, "MPN": item.mpn, "LCSC": item.lcsc}
        )
        for item in extract_bom(str(sch_path), hierarchical=True).items
        if item.on_board and not item.is_power_symbol and not item.reference.startswith("#")
    }

    result = PurchasingAnnotation()
    # (start, end, replacement) edits; insertions are zero-width.
    edits: list[tuple[int, int, str]] = []
    for fp in _iter_footprint_spans(_scan_spans(text)):
        reference = _footprint_reference(text, fp)
        if reference not in wanted or _is_board_only(text, fp):
            continue
        fields = wanted[reference]
        carried = {}
        for node in (c for c in fp.children if c.name == "property"):
            m = _PROPERTY_RE.match(text, node.start)
            if m:
                carried[_unquote(m.group(2))] = m
        identity = _identity(text, fp, reference)
        layer = _fab_layer(text, fp)
        at, layout = _insertion_layout(text, fp)
        additions: list[str] = []
        replaced = len(result.replaced)
        for name, value in fields.items():
            aliases = PURCHASING_FIELDS[name]
            for key in dict.fromkeys([name, *(k for k in carried if k.lower() in aliases)]):
                if key in carried:
                    m = carried[key]
                    if _unquote(m.group(4)).strip() in ("", "~", value):
                        continue
                    edits.append((m.start(4), m.end(4), _quote(value)))
                    result.replaced.append(f"{reference}.{key}")
                    continue
                uuid = minter.mint("pcb", "property", identity, key)
                additions.append(_hidden_property(key, value, uuid, layer, layout))
                result.written.append(f"{reference}.{key}")
        if additions:
            edits.append((at, at, "".join(additions)))
        elif len(result.replaced) == replaced:
            result.unchanged += 1

    if edits and not dry_run:
        # Edits never overlap; an insertion and a replacement may share a
        # start offset, so order by (start, end): the zero-width insertion first.
        edits.sort(key=lambda e: (e[0], e[1]))
        pieces: list[str] = []
        cursor = 0
        for start, end, replacement in edits:
            pieces.append(text[cursor:start])
            pieces.append(replacement)
            cursor = max(cursor, end)
        pieces.append(text[cursor:])
        pcb_path.write_text("".join(pieces), encoding="utf-8")
    return result
