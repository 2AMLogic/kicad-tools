"""Issue #6873: the shared "find a token outside quoted strings" helper.

Behavioural regressions for the call sites live in
``tests/test_quoted_token_scan_6873.py``.
"""

from __future__ import annotations

import pytest

from kicad_tools.sexp import (
    Document,
    find_unquoted,
    has_unquoted,
    iter_unquoted,
    parse_file,
    parse_string,
    source_span,
)


def test_find_unquoted_skips_plain_and_escaped_strings():
    text = '(a "x (pad 1)" "q \\" (pad 2)" (pad 3) "open (pad 4)'

    assert text[find_unquoted(text, "(pad ") :].startswith("(pad 3)")
    # Past the last real one, the unterminated string swallows the rest.
    assert find_unquoted(text, "(pad ", text.index("(pad 3)") + 1) == -1
    assert find_unquoted(text, "(absent ") == -1


def test_iter_unquoted_and_has_unquoted():
    text = '(zone a) (descr "(zone b)") (zone\tc)'

    assert [m.start() for m in iter_unquoted(text, r"\(zone\s")] == [0, text.rindex("(zone")]
    assert has_unquoted(text, r"\(zone\s")
    assert not has_unquoted('(descr "(zone b)")', r"\(zone\s")


@pytest.mark.parametrize(
    "prefix",
    [pytest.param("", id="fast-parser"), pytest.param('(descr "a \\" b") ', id="recursive-parser")],
)
def test_source_span_marks_exactly_the_root_children(prefix):
    text = f'(kicad_pcb {prefix}(footprint "A" (descr "(footprint B)") (at 1 2))\n  (module "C"))'

    root = parse_string(text)
    spans = [source_span(child) for child in root.children if child.children]

    assert [text[s:e] for s, e in spans if s is not None][-2:] == [
        '(footprint "A" (descr "(footprint B)") (at 1 2))',
        '(module "C")',
    ]
    assert source_span(root) is None
    assert source_span(root.children[-2].children[-1]) is None  # nested (at ...)


def test_tracked_nested_spans_slice_the_original_schematic():
    definition = '(symbol "µdriver" (property "p" "text (with parentheses)") ())'
    source = f"(kicad_sch\n  (lib_symbols {definition}))"
    root = parse_string(source, track_positions=True)
    library = root.find("lib_symbols")
    symbol = library.find("symbol")
    prop = symbol.find("property")
    empty = symbol.children[-1]

    for node, original in (
        (root, source),
        (library, f"(lib_symbols {definition})"),
        (symbol, definition),
        (prop, '(property "p" "text (with parentheses)")'),
        (empty, "()"),
    ):
        start, end = source_span(node)
        assert source[start:end] == original
    assert source_span(symbol.children[0]) is None


def test_tracked_file_spans_use_original_crlf_offsets(tmp_path):
    expression = '(kicad_sch\r\n  (symbol "µ(Ω)" (() name))\r\n)'
    text = f" \r\n{expression}\r\n "
    path = tmp_path / "spans.kicad_sch"
    path.write_bytes(text.encode("utf-8"))

    for root in (
        parse_file(path, track_positions=True),
        Document.load(path, track_positions=True).root,
    ):
        assert source_span(root) == (3, 3 + len(expression))
        symbol = root.find("symbol")
        nested = symbol.children[-1]
        for node, fragment in (
            (symbol, '(symbol "µ(Ω)" (() name))'),
            (nested, "(() name)"),
            (nested.children[0], "()"),
        ):
            start = text.index(fragment)
            assert source_span(node) == (start, start + len(fragment))
