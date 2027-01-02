"""KiCad ``hide`` token expectations shared by the readers and writers of silk text.

The schema parses visibility (``tests/test_silk_text_pad_clearance_11617.py``)
and the text repairs and the reference generator act on it (Issue #12098), so
all three are held to one table: a writer that read the tokens its own way left
visible text unrepaired and erased a reference whose text is ``"hide"``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from kicad_tools.schema.pcb import FootprintText, GraphicText

if TYPE_CHECKING:
    from kicad_tools.sexp.parser import SExp

_FONT = "(font (size 1 1))"

#: ``(text item, hidden)``.  Every item is on ``F.SilkS`` with a 1 mm font and
#: no authored stroke; ``hidden`` is the schema's reading, a later token
#: overriding an earlier one.
HIDE_TOKEN_CASES = [
    # --- footprint fields ---------------------------------------------------
    (f'(property "Reference" "R1" (at 0 0) (layer "F.SilkS") hide (effects {_FONT}))', True),
    (f'(property "Reference" "R1" (at 0 0) (layer "F.SilkS") (hide yes) (effects {_FONT}))', True),
    (f'(property "Reference" "R1" (at 0 0) (layer "F.SilkS") (hide no) (effects {_FONT}))', False),
    (f'(property "Reference" "R1" (at 0 0) (layer "F.SilkS") (effects {_FONT} (hide no)))', False),
    (f'(property "Reference" "R1" (at 0 0) (layer "F.SilkS") (effects {_FONT} (hide yes)))', True),
    (f'(property "Reference" "R1" (at 0 0) (layer "F.SilkS") (effects {_FONT} (hide)))', True),
    (f'(property "Reference" "R1" (at 0 0) (layer "F.SilkS") (effects {_FONT} hide))', True),
    # Conflicting flags, both orders: the later one wins.
    (
        f'(property "Reference" "R1" (at 0 0) (layer "F.SilkS") (hide yes) (effects {_FONT} (hide no)))',
        False,
    ),
    (
        f'(property "Reference" "R1" (at 0 0) (layer "F.SilkS") (hide no) (effects {_FONT} (hide yes)))',
        True,
    ),
    (
        f'(property "Reference" "R1" (at 0 0) (layer "F.SilkS") (effects {_FONT} (hide yes)) (hide no))',
        False,
    ),
    (
        f'(property "Reference" "R1" (at 0 0) (layer "F.SilkS") (effects {_FONT} (hide no)) (hide yes))',
        True,
    ),
    # A text that reads "hide" is content, whether or not the item is hidden.
    (f'(property "Note" "hide" (at 0 0) (layer "F.SilkS") (effects {_FONT}))', False),
    (f'(property "Note" "hide" (at 0 0) (layer "F.SilkS") (effects {_FONT} (hide yes)))', True),
    (f'(property "Note" "hide" (at 0 0) (layer "F.SilkS") (hide yes) (effects {_FONT}))', True),
    # --- footprint text -----------------------------------------------------
    (f'(fp_text user "ABC" (at 0 0) (layer "F.SilkS") hide (effects {_FONT}))', True),
    (f'(fp_text user "ABC" (at 0 0) (layer "F.SilkS") (hide yes) (effects {_FONT}))', True),
    (f'(fp_text user "ABC" (at 0 0) (layer "F.SilkS") (effects {_FONT} (hide no)))', False),
    (f'(fp_text user "ABC" (at 0 0) (layer "F.SilkS") hide (effects {_FONT} (hide no)))', False),
    (f'(fp_text user "ABC" (at 0 0) (layer "F.SilkS") (effects {_FONT} (hide no)) hide)', True),
    (f'(fp_text user "hide" (at 0 0) (layer "F.SilkS") (effects {_FONT}))', False),
    (f'(fp_text user "hide" (at 0 0) (layer "F.SilkS") hide (effects {_FONT}))', True),
    # Legacy files quote nothing they need not: the flag is the later bare
    # atom, and the leading one is the text however it is spelled.
    (f"(fp_text user ABC (at 0 0) (layer F.SilkS) hide (effects {_FONT}))", True),
    (f"(fp_text user hide (at 0 0) (layer F.SilkS) (effects {_FONT}))", False),
    (f"(fp_text user hide (at 0 0) (layer F.SilkS) hide (effects {_FONT}))", True),
    # --- board text ---------------------------------------------------------
    (f'(gr_text "ABC" (at 10 10) (layer "F.SilkS") (effects {_FONT} (hide no)))', False),
    (f'(gr_text "ABC" (at 10 10) (layer "F.SilkS") (effects {_FONT} (hide yes)))', True),
    (f'(gr_text "ABC" (at 10 10) (layer "F.SilkS") (effects {_FONT} hide))', True),
    (f'(gr_text "hide" (at 10 10) (layer "F.SilkS") (effects {_FONT}))', False),
    (f'(gr_text "hide" (at 10 10) (layer "F.SilkS") (effects {_FONT} (hide yes)))', True),
]


def read_text_item(node: SExp) -> FootprintText | GraphicText:
    """The schema's reading of one ``property``, ``fp_text`` or ``gr_text`` node."""
    if node.name == "property":
        return FootprintText._from_property_sexp(node, node.get_string(0) or "field")
    if node.name == "fp_text":
        return FootprintText.from_sexp(node)
    return GraphicText.from_sexp(node)
