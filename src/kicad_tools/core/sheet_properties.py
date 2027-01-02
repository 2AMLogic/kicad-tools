"""Spelling-tolerant access to ``(sheet ...)`` file/name properties.

KiCad 6 writes ``(property "Sheet file" ...)`` / ``(property "Sheet name" ...)``;
KiCad 7+ writes ``Sheetfile`` / ``Sheetname`` and still reads both.  Every
walker that follows or labels sub-sheets must accept both spellings, or the
sub-sheets of a KiCad 6 project are silently dropped (issue #7617).
"""

from __future__ import annotations

import re

from kicad_tools.sexp import SExp
from kicad_tools.sexp.scan import iter_parentheses

SHEET_FILE_KEYS: tuple[str, ...] = ("Sheetfile", "Sheet file")
SHEET_NAME_KEYS: tuple[str, ...] = ("Sheetname", "Sheet name")

# Regex alternations for text-level scanners, derived from the tuples above.
SHEET_FILE_KEY_RE = "(?:Sheetfile|Sheet file)"
SHEET_NAME_KEY_RE = "(?:Sheetname|Sheet name)"

_SHEET_NODE = re.compile(r'\(\s*sheet(?=[\s()"])')
_SHEET_FILE_PROPERTY = re.compile(rf'\(property\s+"{SHEET_FILE_KEY_RE}"\s+"([^"\n]+)"')


def sheet_property(sheet: SExp, keys: tuple[str, ...]) -> str | None:
    """Value of the first ``(property <key> ...)`` of ``sheet`` whose key is in ``keys``."""
    for prop in sheet.find_all("property"):
        if prop.get_string(0) in keys:
            return prop.get_string(1)
    return None


def sheet_file(sheet: SExp) -> str | None:
    """Sub-sheet filename of a ``(sheet ...)`` node, either spelling."""
    return sheet_property(sheet, SHEET_FILE_KEYS)


def sheet_name(sheet: SExp) -> str | None:
    """Display name of a ``(sheet ...)`` node, either spelling."""
    return sheet_property(sheet, SHEET_NAME_KEYS)


def subsheet_file_names(text: str) -> list[str]:
    """Sub-sheet file names referenced by raw schematic ``text``, in file order.

    The one text-level scan for walkers that follow sub-sheets without parsing
    the document (issue #12162).  Only a file property directly inside a
    ``(sheet ...)`` node is a reference.  A sheet's display name never is,
    whatever it ends in, and neither is a symbol field that happens to be
    called ``Sheet file``: that is ordinary BOM metadata.
    """
    if _SHEET_FILE_PROPERTY.search(text) is None:
        return []
    names: list[str] = []
    inside_sheet: list[bool] = []  # one entry per open list: is it a sheet node?
    for start, paren in iter_parentheses(text):
        if paren == ")":
            if inside_sheet:
                inside_sheet.pop()
            continue
        if inside_sheet and inside_sheet[-1]:
            match = _SHEET_FILE_PROPERTY.match(text, start)
            if match is not None:
                names.append(match.group(1))
        inside_sheet.append(_SHEET_NODE.match(text, start) is not None)
    return names
