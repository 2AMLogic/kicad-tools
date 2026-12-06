"""Text whose file authors no ``(thickness ...)`` reports no stroke (Issue #11618).

KiCad plots such a text at a default the board does not record, so
``font_thickness`` is ``None`` and the minimum-stroke rule skips it instead
of judging an invented number.
"""

from __future__ import annotations

import dataclasses

import pytest

pytest.importorskip("shapely")

from kicad_tools.manufacturers import get_profile  # noqa: E402
from kicad_tools.schema.pcb import PCB  # noqa: E402
from kicad_tools.sexp import parse_string  # noqa: E402
from kicad_tools.validate.rules.silkscreen import (  # noqa: E402
    _text_bbox_geometry,
    check_all_silkscreen,
    check_silkscreen_text_thickness,
)

_HEADER = """\
(kicad_pcb (version 20241229) (generator "pcbnew")
  (general (thickness 1.6))
  (paper "A4")
  (layers
    (0 "F.Cu" signal)
    (31 "B.Cu" signal)
    (36 "B.SilkS" user "B.Silkscreen")
    (37 "F.SilkS" user "F.Silkscreen")
    (44 "Edge.Cuts" user)
  )
  (setup (pad_to_mask_clearance 0))
  (net 0 "")
"""


def _gr_text(text: str, font: str, y: float = 5.0) -> str:
    return (
        f'  (gr_text "{text}" (at 5 {y:g}) (layer "F.SilkS")\n'
        f"    (effects (font {font}) (justify left bottom)))\n"
    )


_FOOTPRINTS = """\
  (footprint "Probe:Legacy" (layer "F.Cu") (uuid 11111111-1111-4111-8111-111111111111")
    (at 20 20)
    (attr smd)
    (fp_text reference "REF**" (at 0 -2) (layer "F.SilkS")
      (effects (font (size 1 1)) (justify left bottom)))
    (fp_text value "VALUE" (at 0 -4) (layer "F.SilkS")
      (effects (font (size 1 1) (thickness 0)) (justify left bottom)))
    (fp_text user "USER" (at 0 -6) (layer "F.SilkS")
      (effects (font (size 1 1) (thickness 0.15)) (justify left bottom)))
    (pad "1" smd circle (at 0 0) (size 1 1) (layers "F.Cu" "F.Mask"))
  )
  (footprint "Probe:Property" (layer "F.Cu") (uuid 22222222-2222-4222-8222-222222222222")
    (at 40 20)
    (property "Reference" "REF2**" (at 0 -2) (layer "F.SilkS")
      (effects (font (size 1 1)) (justify left bottom)))
    (property "Value" "VALUE2" (at 0 -4) (layer "F.SilkS")
      (effects (font (size 1 1) (thickness 0.2)) (justify left bottom)))
    (pad "1" smd circle (at 0 0) (size 1 1) (layers "F.Cu" "F.Mask"))
  )
"""


def _load(texts: str = "", footprints: bool = True) -> PCB:
    body = texts + (_FOOTPRINTS if footprints else "")
    return PCB(parse_string(_HEADER + body + ")\n"))


def _thicknesses(pcb: PCB) -> dict[str, float | None]:
    """``{text: font_thickness}`` for every board-level and footprint text."""
    found = {text.text: text.font_thickness for text in pcb.texts}
    for footprint in pcb.footprints:
        found.update({text.text: text.font_thickness for text in footprint.texts})
    return found


@pytest.fixture
def rules():
    return get_profile("jlcpcb").get_design_rules(layers=2)


def test_only_a_positive_thickness_token_is_reported():
    """Absent, ``(thickness 0)`` and a negative token all leave the stroke unknown."""
    texts = "".join(
        (
            _gr_text("NO-TOKEN", "(size 1 1)"),
            _gr_text("ZERO", "(size 1 1) (thickness 0)", 10),
            _gr_text("NEGATIVE", "(size 1 1) (thickness -0.1)", 15),
            _gr_text("THIN", "(size 1 1) (thickness 0.1)", 20),
            _gr_text("FLOOR", "(size 1 1) (thickness 0.15)", 25),
        )
    )
    assert _thicknesses(_load(texts)) == {
        "NO-TOKEN": None,
        "ZERO": None,
        "NEGATIVE": None,
        "THIN": 0.1,
        "FLOOR": 0.15,
        "REF**": None,
        "VALUE": None,
        "USER": 0.15,
        "REF2**": None,
        "VALUE2": 0.2,
    }


def test_thickness_rule_skips_text_without_an_authored_stroke(rules):
    """Token-less text is judged on no number, even where every default would fail."""
    texts = "".join(
        (
            _gr_text("NO-TOKEN", "(size 1 1)"),
            _gr_text("ZERO", "(size 1 1) (thickness 0)", 10),
        )
    )
    strict = dataclasses.replace(rules, min_silkscreen_width_mm=0.3)
    assert check_silkscreen_text_thickness(_load(texts, footprints=False), strict).violations == []
    assert check_all_silkscreen(_load(texts, footprints=False), strict).violations == []
    # Only the footprint texts with an authored stroke are judged.
    found = check_silkscreen_text_thickness(_load(texts), strict).violations
    assert [v.items for v in found] == [("REF** (user)",), ("REF2** (value)",)]


def test_thickness_rule_still_flags_an_authored_thin_stroke(rules):
    """Control: an explicit 0.10 mm stroke fails the 0.15 mm jlcpcb floor as before."""
    pcb = _load(_gr_text("THIN", "(size 1 1) (thickness 0.1)"), footprints=False)
    found = check_silkscreen_text_thickness(pcb, rules).violations
    assert [(v.rule_id, v.severity, v.actual_value, v.items) for v in found] == [
        ("silkscreen_text_thickness", "error", 0.1, ("THIN",))
    ]
    assert found[0].message == "Silkscreen text thickness 0.10mm < minimum 0.15mm"


def test_overlap_box_keeps_its_fitted_stroke_for_tokenless_text():
    """The overlap geometry treats an unknown stroke as the 0.15 mm it was fitted with."""
    unknown = _text_bbox_geometry("H", (1.0, 1.0), None, (0.0, 0.0))
    assert unknown is not None
    assert unknown.equals(_text_bbox_geometry("H", (1.0, 1.0), 0.15, (0.0, 0.0)))
    assert not unknown.equals(_text_bbox_geometry("H", (1.0, 1.0), 0.3, (0.0, 0.0)))
