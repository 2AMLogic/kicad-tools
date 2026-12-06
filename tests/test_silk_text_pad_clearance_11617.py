"""Rendered silk text is measured against pads like any other printed stroke (Issue #11617)."""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("shapely")

from kicad_tools.manufacturers import get_profile  # noqa: E402
from kicad_tools.schema.pcb import PCB  # noqa: E402
from kicad_tools.validate.mask_copper_geometry import (  # noqa: E402
    _resolve_native_python_command,
)
from kicad_tools.validate.rules.factory_clearance import check_silk_pad_clearance  # noqa: E402
from kicad_tools.validate.rules.silkscreen import check_all_silkscreen  # noqa: E402

_HEAD = """(kicad_pcb (version 20240108) (generator "test") (generator_version "9.0")
  (general (thickness 1.6))
  (paper "A4")
  (layers (0 "F.Cu" signal) (1 "In1.Cu" signal) (2 "In2.Cu" signal)
          (31 "B.Cu" signal) (36 "B.SilkS" user) (37 "F.SilkS" user)
          (44 "Edge.Cuts" user))
  (net 0 "")
"""
_SMD = '(pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu" "F.Mask" "F.Paste"))'
_THROUGH = '(pad "1" thru_hole circle (at 0 0) (size 1 1) (drill 0.4) (layers "*.Cu" "*.Mask"))'
_FAB_REFERENCE = """    (property "Reference" "R1" (at 0 -3) (layer "F.Fab")
      (effects (font (size 1 1) (thickness 0.15))))
"""
_FOOTPRINT_KINDS = ("reference", "value", "field", "fp_text", "fp_text_box")
_FONT = "(font (size 1 1) (thickness 0.15))"
_UNMEASURED = "silk_pad_clearance_geometry_unverified"


def _text(
    kind: str,
    x: float,
    y: float,
    *,
    layer: str = "F.SilkS",
    hidden: bool = False,
    item_hide: str = "",
    effects_hide: str = "",
    content: str = "ABC",
    index: int = 0,
) -> str:
    """One silk text item of ``kind`` whose anchor is board (x, y)."""
    uuid = f'(uuid "fb5658fe-0010-4050-9000-{index:012d}")'
    # Footprint text is placed in the footprint's frame; the footprint sits at (10, 10).
    ax, ay = (x - 10, y - 10) if kind in _FOOTPRINT_KINDS else (x, y)
    field = kind in ("reference", "value", "field")
    if hidden and not item_hide and not effects_hide:
        if field:
            item_hide = "(hide yes)"
        else:
            effects_hide = "(hide yes)"
    hide = f" {item_hide}" if item_hide else ""
    effects = f"(effects {_FONT}{f' {effects_hide}' if effects_hide else ''})"
    box = " (border no) (stroke (width 0.15) (type solid))" if kind.endswith("_box") else ""
    if field:
        name, value = {
            "reference": ("Reference", "R1"),
            "value": ("Value", "10k"),
            "field": ("Note", content),
        }[kind]
        head = f'(property "{name}" "{value}" (at {ax:g} {ay:g}) (layer "{layer}")'
    elif box:
        corner = f"{ax - 1:g} {ay - 1:g}"
        head = f'({kind} "{content}" (start {corner}) (end {ax + 1:g} {ay + 1:g}) (layer "{layer}")'
    elif kind == "fp_text":
        head = f'(fp_text user "{content}" (at {ax:g} {ay:g}) (layer "{layer}")'
    else:
        head = f'(gr_text "{content}" (at {ax:g} {ay:g}) (layer "{layer}")'
    indent = "    " if kind in _FOOTPRINT_KINDS else "  "
    return f"{indent}{head}{hide} {uuid}\n{indent}  {effects}{box})\n"


def _board(
    tmp_path: Path,
    items: list[tuple[str, str]],
    *,
    pad: str = _SMD,
    footprint_at: tuple[float, float] = (10, 10),
    outline: str = "",
) -> PCB:
    inside = "".join(text for kind, text in items if kind in _FOOTPRINT_KINDS)
    reference = "" if any(kind == "reference" for kind, _ in items) else _FAB_REFERENCE
    body = (
        f'{outline}  (footprint "X:Y" (layer "F.Cu") (at {footprint_at[0]:g} {footprint_at[1]:g})\n'
        f"{reference}    {pad}\n{inside})\n"
        + "".join(text for kind, text in items if kind not in _FOOTPRINT_KINDS)
    )
    path = tmp_path / "b.kicad_pcb"
    path.write_text(_HEAD + body + ")\n")
    return PCB.load(path)


def _rules():
    return get_profile("jlcpcb").get_design_rules(layers=2, copper_oz=1)


def _findings(board: PCB):
    return check_silk_pad_clearance(board, _rules()).violations


def _kicad(tmp_path: Path) -> None:
    if _resolve_native_python_command(None, tmp_path)[0] is None:
        pytest.skip("Rendered glyph geometry needs KiCad Python")


def _label(kind: str, index: int = 0) -> str:
    name = {
        "gr_text": "ABC",
        "reference": "R1 (reference)",
        "value": "R1 (value)",
        "field": "R1 (Note)",
        "fp_text": "R1 (user)",
        "gr_text_box": "gr_text_box",
        "fp_text_box": "R1 (fp_text_box)",
    }[kind]
    return f"{name} {{fb5658fe-0010-4050-9000-{index:012d}}}"


@pytest.mark.parametrize(
    "kind",
    ["gr_text", "reference", "value", "field", "fp_text", "gr_text_box", "fp_text_box"],
)
def test_text_over_pad_is_reported_and_moved_clear_is_not(tmp_path, kind):
    _kicad(tmp_path)
    (finding,) = _findings(_board(tmp_path, [(kind, _text(kind, 10, 10))]))
    assert (finding.rule_id, finding.severity, finding.layer) == (
        "silk_pad_clearance",
        "error",
        "F.SilkS",
    )
    assert finding.actual_value == pytest.approx(0.0, abs=1e-6)
    assert finding.required_value == pytest.approx(0.12)
    assert finding.items == (_label(kind), "R1-1")
    assert not _findings(_board(tmp_path, [(kind, _text(kind, 10, 14))]))


@pytest.mark.parametrize("kind", ["reference", "value", "field", "fp_text"])
@pytest.mark.parametrize(
    "hide_kw",
    [
        pytest.param({"item_hide": "(hide yes)"}, id="item-hide-yes"),
        pytest.param({"item_hide": "hide"}, id="item-bare-hide"),
        pytest.param({"effects_hide": "(hide yes)"}, id="effects-hide-yes"),
        pytest.param({"effects_hide": "hide"}, id="effects-bare-hide"),
    ],
)
def test_hidden_text_is_not_measured(tmp_path, kind, hide_kw):
    assert not _findings(_board(tmp_path, [(kind, _text(kind, 10, 10, **hide_kw))]))


def test_hidden_references_in_tracked_fixture_produce_no_false_positives():
    # Regression: u3_wide_copper_contact.kicad_pcb hides U3 and J1 references with
    # bare ``hide`` atoms; KiCad plots no silkscreen ink for them.
    fixture = Path(__file__).parent / "fixtures" / "u3_wide_copper_contact.kicad_pcb"
    assert not _findings(PCB.load(fixture))


@pytest.mark.parametrize(
    "kind,hide_kw",
    [
        pytest.param("reference", {"effects_hide": "(hide no)"}, id="reference-effects-hide-no"),
        pytest.param("value", {"effects_hide": "(hide no)"}, id="value-effects-hide-no"),
        pytest.param("field", {"effects_hide": "(hide no)"}, id="field-effects-hide-no"),
        pytest.param("fp_text", {"effects_hide": "(hide no)"}, id="fp_text-effects-hide-no"),
        pytest.param("gr_text", {"effects_hide": "(hide no)"}, id="gr_text-effects-hide-no"),
        pytest.param("reference", {"item_hide": "(hide no)"}, id="reference-item-hide-no"),
        pytest.param("fp_text", {"item_hide": "(hide no)"}, id="fp_text-item-hide-no"),
    ],
)
def test_explicit_hide_no_is_measured(tmp_path, kind, hide_kw):
    _kicad(tmp_path)
    (finding,) = _findings(_board(tmp_path, [(kind, _text(kind, 10, 10, **hide_kw))]))
    assert (finding.rule_id, finding.severity, finding.layer) == (
        "silk_pad_clearance",
        "error",
        "F.SilkS",
    )
    assert finding.items == (_label(kind), "R1-1")


@pytest.mark.parametrize("effects_hide", ["(hide yes)", "hide"])
def test_gr_text_with_effects_hide_is_still_measured(tmp_path, effects_hide):
    # KiCad always plots board-level gr_text on the silkscreen gerber even when
    # ``(effects ... (hide yes))`` or bare ``hide`` is present.
    _kicad(tmp_path)
    (finding,) = _findings(
        _board(tmp_path, [("gr_text", _text("gr_text", 10, 10, effects_hide=effects_hide))])
    )
    assert (finding.rule_id, finding.severity, finding.layer) == (
        "silk_pad_clearance",
        "error",
        "F.SilkS",
    )
    assert finding.items == (_label("gr_text"), "R1-1")


@pytest.mark.parametrize("kind", ["field", "fp_text", "gr_text"])
def test_quoted_hide_text_content_is_not_treated_as_hidden(tmp_path, kind):
    _kicad(tmp_path)
    (finding,) = _findings(_board(tmp_path, [(kind, _text(kind, 10, 10, content="hide"))]))
    assert finding.rule_id == "silk_pad_clearance"
    assert finding.severity == "error"


@pytest.mark.parametrize(
    "sexp_str,expected",
    [
        (
            '(property "Reference" "R1" (at 0 0) (layer "F.SilkS") hide (effects (font (size 1 1))))',
            True,
        ),
        (
            '(property "Reference" "R1" (at 0 0) (layer "F.SilkS") (hide yes) (effects (font (size 1 1))))',
            True,
        ),
        (
            '(property "Reference" "R1" (at 0 0) (layer "F.SilkS") (hide no) (effects (font (size 1 1))))',
            False,
        ),
        (
            '(property "Reference" "R1" (at 0 0) (layer "F.SilkS") (effects (font (size 1 1)) (hide no)))',
            False,
        ),
        (
            '(property "Reference" "R1" (at 0 0) (layer "F.SilkS") (hide yes) (effects (font (size 1 1)) (hide no)))',
            False,
        ),
        (
            '(property "Reference" "R1" (at 0 0) (layer "F.SilkS") (hide no) (effects (font (size 1 1)) (hide yes)))',
            True,
        ),
        ('(property "Note" "hide" (at 0 0) (layer "F.SilkS") (effects (font (size 1 1))))', False),
        ('(fp_text user "ABC" (at 0 0) (layer "F.SilkS") hide (effects (font (size 1 1))))', True),
        (
            '(fp_text user "ABC" (at 0 0) (layer "F.SilkS") (hide yes) (effects (font (size 1 1))))',
            True,
        ),
        (
            '(fp_text user "ABC" (at 0 0) (layer "F.SilkS") (effects (font (size 1 1)) (hide no)))',
            False,
        ),
        (
            '(fp_text user "ABC" (at 0 0) (layer "F.SilkS") hide (effects (font (size 1 1)) (hide no)))',
            False,
        ),
        ('(fp_text user "hide" (at 0 0) (layer "F.SilkS") (effects (font (size 1 1))))', False),
        (
            '(gr_text "ABC" (at 10 10) (layer "F.SilkS") (effects (font (size 1 1)) (hide no)))',
            False,
        ),
        ('(gr_text "hide" (at 10 10) (layer "F.SilkS") (effects (font (size 1 1))))', False),
    ],
)
def test_schema_text_hide_parsing_matches_kicad_tokens(sexp_str, expected):
    from kicad_tools.schema.pcb import FootprintText, GraphicText
    from kicad_tools.sexp.parser import parse_string

    node = parse_string(sexp_str)
    if node.name == "property":
        parsed = FootprintText._from_property_sexp(node, node.get_string(0) or "field")
    elif node.name == "fp_text":
        parsed = FootprintText.from_sexp(node)
    else:
        parsed = GraphicText.from_sexp(node)
    assert parsed.hidden is expected


def test_text_is_measured_against_the_pads_of_its_own_side(tmp_path):
    _kicad(tmp_path)
    back = [("gr_text", _text("gr_text", 10, 10, layer="B.SilkS"))]
    # A back legend over a front-only SMD pad has nothing to hit...
    assert not _findings(_board(tmp_path, back))
    # ...but over a through-hole pad, which is exposed on both sides, it does.
    (finding,) = _findings(_board(tmp_path, back, pad=_THROUGH))
    assert (finding.severity, finding.layer) == ("error", "B.SilkS")


def test_text_follows_the_board_origin_frame(tmp_path):
    _kicad(tmp_path)
    # The outline moves the board origin to (100, 100). The footprint, and so
    # its pad, is shifted into the board frame at load; gr_text keeps file
    # coordinates (Issue #9642).
    outline = (
        "(gr_rect (start 100 100) (end 160 140) (stroke (width 0.1) (type default))"
        ' (fill none) (layer "Edge.Cuts"))\n'
    )
    placed = {"footprint_at": (110, 110), "outline": outline}
    board = _board(tmp_path, [("gr_text", _text("gr_text", 110, 110))], **placed)
    assert board._board_origin == (100.0, 100.0)
    (finding,) = _findings(board)
    assert finding.actual_value == pytest.approx(0.0, abs=1e-6)
    assert finding.location == pytest.approx((10.0, 10.0))
    clear = _board(tmp_path, [("gr_text", _text("gr_text", 110, 114))], **placed)
    assert not _findings(clear)


@pytest.mark.parametrize(
    "gap,expected",
    [(0.06, ("error",)), (0.15, ("warning",)), (0.30, ())],
)
def test_text_uses_the_two_tier_bands(tmp_path, gap, expected):
    _kicad(tmp_path)
    from kicad_tools.validate.native_silk_text import printed_text_shapes

    # Park a free "H" to learn where its lower edge sits below the anchor...
    probe = _board(tmp_path, [("gr_text", _text("gr_text", 40, 40, content="H"))])
    ((*_, shape, _location, failure),) = printed_text_shapes(probe, {"F"}, probe.path)
    assert not failure
    lower = shape.bounds[3] - 40
    # ...then set that edge ``gap`` above the pad, whose top is at y = 9.5.
    board = _board(tmp_path, [("gr_text", _text("gr_text", 10, 9.5 - gap - lower, content="H"))])
    findings = _findings(board)
    assert tuple(v.severity for v in findings) == expected
    if findings:
        assert findings[0].actual_value == pytest.approx(gap, abs=0.001)
        assert findings[0].items == ("H {fb5658fe-0010-4050-9000-000000000000}", "R1-1")


def test_legacy_fp_text_without_uuid_is_measured(tmp_path):
    _kicad(tmp_path)
    body = f"""  (footprint "X:Y" (layer "F.Cu") (at 10 10)
    (fp_text reference "R1" (at 0 0) (layer "F.SilkS")
      (effects {_FONT}))
    (fp_text user "ABC" (at 0 4) (layer "F.SilkS")
      (effects {_FONT}))
    {_SMD})
"""
    path = tmp_path / "legacy.kicad_pcb"
    path.write_text(_HEAD + body + ")\n")
    (finding,) = _findings(PCB.load(path))
    assert finding.items == ("R1 (reference)", "R1-1")
    assert finding.actual_value == pytest.approx(0.0, abs=1e-6)


@pytest.mark.parametrize("identity", ["repeated", "symbolic", "upper-case"])
def test_field_uuids_kicad_rewrites_on_load_are_still_measured(tmp_path, identity):
    # One library UUID copied into two fields, or an identity that is not a
    # UUID at all, is the usual hand-written fixture.
    _kicad(tmp_path)
    written = {
        "repeated": "fb5658fe-0010-4050-9000-000000000001",
        "symbolic": "ref-r{index}",
        "upper-case": "FB5658FE-0010-4050-9000-000000000001",
    }[identity]
    body = ""
    for index, reference in enumerate(["R1", "R2"]):
        body += f"""  (footprint "X:Y" (layer "F.Cu") (at {10 + 10 * index} 10)
    (property "Reference" "{reference}" (at 0 0) (layer "F.SilkS") (uuid "{written.format(index=index + 1)}")
      (effects {_FONT}))
    {_SMD})
"""
    path = tmp_path / "shared.kicad_pcb"
    path.write_text(_HEAD + body + ")\n")
    findings = _findings(PCB.load(path))
    assert {v.items for v in findings} == {
        (f"R{index} (reference) {{{written.format(index=index)}}}", f"R{index}-1")
        for index in (1, 2)
    }


def test_unavailable_glyph_geometry_is_reported_as_unmeasured(tmp_path, monkeypatch):
    def unavailable(*args):
        raise RuntimeError("KiCad is unavailable")

    monkeypatch.setattr("kicad_tools.validate.native_silk_text._native_shapes", unavailable)
    board = _board(
        tmp_path,
        [
            ("gr_text", _text("gr_text", 10, 10, index=1)),
            ("gr_text", _text("gr_text", 10, 14, layer="F.Fab", index=2)),
            ("value", _text("value", 10, 10, hidden=True, index=3)),
            ("fp_text", _text("fp_text", 10, 10, item_hide="hide", index=6)),
            ("gr_text", _text("gr_text", 10, 10, layer="B.SilkS", index=4)),
            ("reference", _text("reference", 10, 10, index=5)),
        ],
    )
    findings = _findings(board)
    assert {v.rule_id for v in findings} == {_UNMEASURED}
    assert len(findings) == 2
    for finding in findings:
        assert (finding.severity, finding.layer) == ("error", "F.SilkS")
        assert finding.actual_value is None and finding.required_value is None
        assert "KiCad is unavailable" in finding.message
    assert {v.items[0] for v in findings} == {_label("gr_text", 1), _label("reference", 5)}


def test_check_all_silkscreen_reports_text_over_a_pad(tmp_path):
    _kicad(tmp_path)
    board = _board(tmp_path, [("gr_text", _text("gr_text", 10, 10))])
    results = check_all_silkscreen(board, _rules())
    silk_pads = [v for v in results.violations if v.rule_id == "silk_pad_clearance"]
    assert [v.items[0] for v in silk_pads] == [_label("gr_text")]
    assert not [v for v in results.violations if v.rule_id == _UNMEASURED]
