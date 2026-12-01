"""Silk that must stay visible beside a declared maximum body (Issue #11237).

A radial cap whose ``+`` reaches 8.35 mm from the lead midpoint passes
``silk_under_body`` against its authored 16.50 mm courtyard, yet a 17.00 mm
maximum sleeve hides it.  ``check_silk_body_visibility`` measures the ink an
assembler must read -- reference text, the radial ``+`` and any declared
legend -- against the body the ``.body_envelopes.json`` sidecar declares
(Issue #11232), reusing that loader and its board-frame resolver.

Expected depths are derived from the geometry (the parsed stroke, or the
projected ink), never written as literals.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest
from shapely.geometry import Point

from kicad_tools.cli import check_cmd
from kicad_tools.manufacturers import get_profile
from kicad_tools.schema.pcb import PCB
from kicad_tools.validate.checker import DRCChecker
from kicad_tools.validate.rules import check_silk_body_visibility as LazyCheck
from kicad_tools.validate.rules.body_envelope import (
    SIDECAR_FILENAME,
    BodyEnvelopeRule,
    body_envelopes_from_dict,
)
from kicad_tools.validate.rules.silkscreen import (
    SILK_BODY_VISIBILITY_RULE_ID,
    SILK_BODY_VISIBILITY_SUMMARY_RULE_ID,
    SILK_BODY_VISIBILITY_UNVERIFIABLE_RULE_ID,
    _fp_transform,
    _iter_silk_elements,
    _pad_margin_for,
    _radial_polarity_strokes,
    _stroke_geometry,
    check_all_silkscreen,
    check_silk_body_visibility,
)

# The issue's part: a 17.00 mm maximum sleeve over a 16.50 mm authored circle.
BODY_DIAMETER = 17.0
COURTYARD_DIAMETER = 16.5
OUTLINE_RADIUS = 8.0
# Outline, + and hatch share one stroke width, as the radial detector requires.
STROKE = 0.12
ARM = 2.0  # half-length of each stroke of the +
LEAD_PITCH = 7.5
# Six rim-to-rim chords on a 0.04 mm pitch: below the stroke width and four or
# more on pitch, so the detector reads the outline as a painted sector.
HATCH_OFFSETS = (1.20, 1.24, 1.28, 1.32, 1.36, 1.40)
ANCHOR = (10.0, 10.0)
DRAWING = "Nichicon LGU2E471MELB p.1"


# ---------------------------------------------------------------------------
# Fixture helpers
# ---------------------------------------------------------------------------


def _line(start: tuple[float, float], end: tuple[float, float], layer: str) -> str:
    return (
        f"(fp_line (start {start[0]} {start[1]}) (end {end[0]} {end[1]}) "
        f'(stroke (width {STROKE}) (type solid)) (layer "{layer}"))'
    )


def _cap(
    *,
    plus_edge: float = 8.35,
    hatch: bool = False,
    side: str = "F",
    rotation: float = 0.0,
    body_centre: tuple[float, float] = (0.0, 0.0),
    anchor: tuple[float, float] = ANCHOR,
    ref_layer: str | None = None,
    ref_offset: tuple[float, float] = (0.0, 0.0),
    ref_angle: float = 0.0,
    ref: str = "C1",
    fp_extra: str = "",
) -> str:
    """One radial cap whose ``+`` ink reaches ``plus_edge`` mm from the body centre.

    ``body_centre`` and ``ref_offset`` are in the authored (front-side) frame,
    like the sidecar's ``center_mm``.  A back-side footprint is stored with its
    local geometry mirrored across the x axis (#8581), which ``local`` applies
    so the file reads as KiCad writes it.  The reference sits on the side's
    Fab layer -- not silk -- unless ``ref_layer`` says otherwise; ``ref_angle``
    is the text's absolute angle as KiCad writes it (pass the footprint's
    rotation for text that was upright in the library).
    """
    cx, cy = body_centre
    mirror = -1.0 if side == "B" else 1.0
    copper = "B.Cu" if side == "B" else "F.Cu"
    silk, crtyd = f"{side}.SilkS", f"{side}.CrtYd"
    rl = ref_layer if ref_layer is not None else f"{side}.Fab"

    def local(x: float, y: float) -> tuple[float, float]:
        return (cx + x, mirror * (cy + y))

    # Inner edge of the + ink = midpoint distance - ARM - half the stroke.
    reach = plus_edge + ARM + STROKE / 2
    hatch_silk = ""
    if hatch:
        hatch_silk = " ".join(
            _line(local(offset, -half), local(offset, half), silk)
            for offset in HATCH_OFFSETS
            for half in (math.sqrt(OUTLINE_RADIUS**2 - offset**2),)
        )
    rx, ry = local(*ref_offset)
    ox, oy = local(0.0, 0.0)
    cex, cey = local(COURTYARD_DIAMETER / 2, 0.0)
    sex, sey = local(OUTLINE_RADIUS, 0.0)
    p1 = local(-LEAD_PITCH / 2, 0.0)
    p2 = local(LEAD_PITCH / 2, 0.0)
    return f"""(footprint "Cap:Radial" (layer "{copper}") (at {anchor[0]} {anchor[1]} {rotation})
    (property "Reference" "{ref}" (at {rx} {ry} {ref_angle}) (layer "{rl}")
      (effects (font (size 1 1) (thickness 0.15))))
    (fp_circle (center {ox} {oy}) (end {cex} {cey})
      (stroke (width 0.05) (type solid)) (fill none) (layer "{crtyd}"))
    (fp_circle (center {ox} {oy}) (end {sex} {sey})
      (stroke (width {STROKE}) (type solid)) (fill no) (layer "{silk}"))
    {_line(local(-reach - ARM, 0.0), local(-reach + ARM, 0.0), silk)}
    {_line(local(-reach, -ARM), local(-reach, ARM), silk)}
    {_line(local(reach - ARM, 0.0), local(reach + ARM, 0.0), silk)}
    {hatch_silk}
    (pad "1" thru_hole rect (at {p1[0]} {p1[1]}) (size 1.6 1.6) (drill 0.8)
      (layers "*.Cu" "*.Mask"))
    (pad "2" thru_hole circle (at {p2[0]} {p2[1]}) (size 1.6 1.6) (drill 0.8)
      (layers "*.Cu" "*.Mask"))
    {fp_extra}
  )"""


def _board(path: Path, *caps: str, extra: str = "") -> Path:
    content = f"""(kicad_pcb (version 20240108) (generator "test")
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))
  {" ".join(caps)}
  {extra}
)
"""
    path.write_text(content)
    return path


def _entry(ref: str = "C1", **overrides) -> dict:
    entry = {
        "ref": ref,
        "shape": "circle",
        "center_mm": [0.0, 0.0],
        "diameter_mm": BODY_DIAMETER,
        "allowance_mm": 0.25,
        "drawing": DRAWING,
    }
    entry.update(overrides)
    return entry


def _envelopes(*entries: dict):
    return body_envelopes_from_dict({"version": 1, "envelopes": list(entries)})


def _hidden(results):
    return results.filter_by_rule(SILK_BODY_VISIBILITY_RULE_ID)


def _unverifiable(results):
    return results.filter_by_rule(SILK_BODY_VISIBILITY_UNVERIFIABLE_RULE_ID)


def _summary(results):
    summaries = results.filter_by_rule(SILK_BODY_VISIBILITY_SUMMARY_RULE_ID)
    assert len(summaries) == 1, "exactly one summary finding per run with declarations"
    return summaries[0]


def _plus_stroke(pcb: PCB):
    """The parsed ``+`` stroke beside pad 1: horizontal, on the pad axis, at -x."""
    strokes = [
        g
        for g in pcb.footprints[0].graphics
        if g.graphic_type == "line" and g.start[1] == g.end[1] and max(g.start[0], g.end[0]) < 0
    ]
    assert len(strokes) == 1, "exactly one horizontal stroke beside pad 1"
    return strokes[0]


def _plus_inner_edge(pcb: PCB) -> float:
    """Distance from the body centre to the ``+`` ink, from the authored stroke.

    Its pad-facing end (the larger x, both negative) inflated by half the
    stroke toward the centre is the ink nearest the centre of the centred,
    front-side, unrotated cap.
    """
    stroke = _plus_stroke(pcb)
    return -max(stroke.start[0], stroke.end[0]) - stroke.stroke_width / 2


def _projected_ink(pcb: PCB, label: str):
    """``geom`` of the one silk text labelled ``label``, via the shared projection."""
    hits = [geom for _s, geom, lab, *_rest in _iter_silk_elements(pcb) if lab == label]
    assert len(hits) == 1, (label, hits)
    return hits[0]


@pytest.fixture
def rules():
    """A profile that grades hidden silk as a warning (the jlcpcb ones: error)."""
    return get_profile("pcbway").get_design_rules(layers=2, copper_oz=1)


# ---------------------------------------------------------------------------
# No declarations: a no-op
# ---------------------------------------------------------------------------


class TestNoDeclarations:
    def test_rule_evaluates_nothing(self, tmp_path: Path, rules):
        pcb = PCB.load(_board(tmp_path / "b.kicad_pcb", _cap()))
        for envelopes in (None, _envelopes()):
            results = check_silk_body_visibility(pcb, rules, envelopes=envelopes)
            assert results.violations == []
            assert results.rules_checked == 0
            assert results.rules_checked_by_rule == {}

    def test_check_all_silkscreen_output_is_unchanged(self, tmp_path: Path, rules):
        # A board with a hidden + but no declaration: nothing new is reported.
        pcb = PCB.load(_board(tmp_path / "b.kicad_pcb", _cap()))
        without = check_all_silkscreen(pcb, rules)
        empty = check_all_silkscreen(pcb, rules, envelopes=_envelopes())
        assert [(v.rule_id, v.items, v.message) for v in empty.violations] == [
            (v.rule_id, v.items, v.message) for v in without.violations
        ]
        assert empty.rules_checked == without.rules_checked
        for results in (without, empty):
            assert not [
                v for v in results.violations if v.rule_id.startswith("silk_body_visibility")
            ]
            assert SILK_BODY_VISIBILITY_RULE_ID not in results.rules_checked_by_rule


# ---------------------------------------------------------------------------
# The + under a maximum body
# ---------------------------------------------------------------------------


class TestPlus:
    def test_plus_under_maximum_body_reports_covered_depth(self, tmp_path: Path, rules):
        pcb = PCB.load(_board(tmp_path / "b.kicad_pcb", _cap(plus_edge=8.35)))
        (finding,) = _hidden(check_silk_body_visibility(pcb, rules, envelopes=_envelopes(_entry())))

        inner_edge = _plus_inner_edge(pcb)
        assert inner_edge == pytest.approx(8.35, abs=1e-6)  # the fixture is the issue's part
        expected = BODY_DIAMETER / 2 - inner_edge
        # Second oracle: the projected, stroke-inflated ink geometry itself.
        projected = _stroke_geometry(_plus_stroke(pcb), _fp_transform(pcb.footprints[0]))
        assert Point(ANCHOR).distance(projected) == pytest.approx(inner_edge, abs=1e-6)

        assert finding.actual_value == pytest.approx(expected, abs=1e-6)
        assert finding.actual_value > 0  # positive: covered by that many mm
        assert finding.value_unit == "mm"
        assert finding.severity == "warning"
        assert finding.layer == "F.SilkS"
        # Names the limiting ink and the body.
        assert finding.items[0].startswith("C1 (fp_line")
        assert finding.items[1] == "C1 (body)"
        assert "polarity mark" in finding.message
        assert "C1" in finding.message and DRAWING in finding.message
        # The witness is the ink's nearest point to the body centre.
        (witness,) = finding.closest_locations
        assert math.dist(ANCHOR, witness) == pytest.approx(inner_edge, abs=1e-6)

    def test_plus_moved_clear_has_a_positive_margin_and_no_finding(self, tmp_path: Path, rules):
        pcb = PCB.load(_board(tmp_path / "b.kicad_pcb", _cap(plus_edge=9.75)))
        results = check_silk_body_visibility(pcb, rules, envelopes=_envelopes(_entry()))
        assert _hidden(results) == []
        assert _plus_inner_edge(pcb) - BODY_DIAMETER / 2 > 0  # the margin, from the geometry
        assert "1 visible" in _summary(results).message

    @pytest.mark.parametrize(
        "edge, reported",
        [(BODY_DIAMETER / 2, False), (BODY_DIAMETER / 2 - 1e-3, True)],
        ids=["tangent", "one-micron-inside"],
    )
    def test_tangent_passes_but_a_micron_inside_is_reported(
        self, tmp_path: Path, rules, edge, reported
    ):
        pcb = PCB.load(_board(tmp_path / "b.kicad_pcb", _cap(plus_edge=edge)))
        results = check_silk_body_visibility(pcb, rules, envelopes=_envelopes(_entry()))
        assert bool(_hidden(results)) is reported


# ---------------------------------------------------------------------------
# Which ink is required
# ---------------------------------------------------------------------------


class TestRequiredInks:
    def test_reference_text_is_checked_the_same_way(self, tmp_path: Path, rules):
        pcb = PCB.load(
            _board(
                tmp_path / "b.kicad_pcb",
                _cap(plus_edge=9.75, ref_layer="F.SilkS", ref_offset=(0.4, 8.3)),
            )
        )
        (finding,) = _hidden(check_silk_body_visibility(pcb, rules, envelopes=_envelopes(_entry())))
        expected = BODY_DIAMETER / 2 - Point(ANCHOR).distance(_projected_ink(pcb, "C1 (reference)"))
        assert expected > 0
        assert finding.actual_value == pytest.approx(expected, abs=1e-6)
        assert finding.items[0].startswith("C1 (reference)")
        assert finding.items[1] == "C1 (body)"
        assert "reference text" in finding.message

    def test_reference_text_clear_of_the_body_is_clean(self, tmp_path: Path, rules):
        pcb = PCB.load(
            _board(
                tmp_path / "b.kicad_pcb",
                _cap(plus_edge=9.75, ref_layer="F.SilkS", ref_offset=(0.4, 10.0)),
            )
        )
        results = check_silk_body_visibility(pcb, rules, envelopes=_envelopes(_entry()))
        assert _hidden(results) == []
        assert Point(ANCHOR).distance(_projected_ink(pcb, "C1 (reference)")) > BODY_DIAMETER / 2
        assert "3 required inks checked" in _summary(results).message  # the +'s two strokes + it

    def test_another_footprints_reference_is_checked_too(self, tmp_path: Path, rules):
        neighbour = """(footprint "Resistor:0805" (layer "F.Cu") (at 10 10)
    (property "Reference" "R1" (at 0 0) (layer "F.SilkS")
      (effects (font (size 1 1) (thickness 0.15))))
    (pad "1" smd rect (at -0.9 0) (size 0.8 1) (layers "F.Cu" "F.Mask"))
    (pad "2" smd rect (at 0.9 0) (size 0.8 1) (layers "F.Cu" "F.Mask")))"""
        pcb = PCB.load(_board(tmp_path / "b.kicad_pcb", _cap(plus_edge=9.75), neighbour))
        # Only C1 declares a body; R1's designator is still required ink.
        (finding,) = _hidden(check_silk_body_visibility(pcb, rules, envelopes=_envelopes(_entry())))
        assert finding.items[0].startswith("R1 (reference)")
        assert finding.items[1] == "C1 (body)"
        expected = BODY_DIAMETER / 2 - Point(ANCHOR).distance(_projected_ink(pcb, "R1 (reference)"))
        assert finding.actual_value == pytest.approx(expected, abs=1e-6)

    def test_declared_legend_is_checked(self, tmp_path: Path, rules):
        label = (
            '(gr_text "TP1" (at 10 18.3) (layer "F.SilkS") '
            "(effects (font (size 1 1) (thickness 0.15))))"
        )
        pcb = PCB.load(_board(tmp_path / "b.kicad_pcb", _cap(plus_edge=9.75), extra=label))
        (finding,) = _hidden(
            check_silk_body_visibility(pcb, rules, envelopes=_envelopes(_entry(legends=["TP1"])))
        )
        expected = BODY_DIAMETER / 2 - Point(ANCHOR).distance(_projected_ink(pcb, "TP1"))
        assert expected > 0
        assert finding.actual_value == pytest.approx(expected, abs=1e-6)
        assert finding.items == ("TP1", "C1 (body)")
        assert "declared legend" in finding.message

    def test_footprint_user_text_legend_is_checked(self, tmp_path: Path, rules):
        user = (
            '(fp_text user "V+" (at 0 8.3) (layer "F.SilkS") '
            "(effects (font (size 1 1) (thickness 0.15))))"
        )
        pcb = PCB.load(_board(tmp_path / "b.kicad_pcb", _cap(plus_edge=9.75, fp_extra=user)))
        (finding,) = _hidden(
            check_silk_body_visibility(pcb, rules, envelopes=_envelopes(_entry(legends=["V+"])))
        )
        assert finding.items[0].startswith("V+")
        assert finding.items[1] == "C1 (body)"

    def test_undeclared_label_is_not_checked(self, tmp_path: Path, rules):
        label = (
            '(gr_text "TP1" (at 10 18.3) (layer "F.SilkS") '
            "(effects (font (size 1 1) (thickness 0.15))))"
        )
        pcb = PCB.load(_board(tmp_path / "b.kicad_pcb", _cap(plus_edge=9.75), extra=label))
        results = check_silk_body_visibility(pcb, rules, envelopes=_envelopes(_entry()))
        assert _hidden(results) == []
        assert "2 required inks checked" in _summary(results).message  # not TP1

    def test_value_text_is_not_checked(self, tmp_path: Path, rules):
        value = (
            '(property "Value" "470u" (at 0 8.3) (layer "F.SilkS") '
            "(effects (font (size 1 1) (thickness 0.15))))"
        )
        pcb = PCB.load(_board(tmp_path / "b.kicad_pcb", _cap(plus_edge=9.75, fp_extra=value)))
        results = check_silk_body_visibility(pcb, rules, envelopes=_envelopes(_entry()))
        assert _hidden(results) == []

    def test_outline_and_hatch_are_not_checked(self, tmp_path: Path, rules):
        # The r = 8.0 outline and its chords all lie under the 8.5 mm body.
        clean = PCB.load(_board(tmp_path / "clean.kicad_pcb", _cap(plus_edge=9.75, hatch=True)))
        marked = _radial_polarity_strokes(
            clean.footprints[0], _pad_margin_for(clean, clean.footprints[0])
        )
        # The detector really does read this as a painted sector (so the
        # outline and every chord are marked ink the rule has to skip).
        assert len(marked) == 2 + len(HATCH_OFFSETS) + 1
        results = check_silk_body_visibility(clean, rules, envelopes=_envelopes(_entry()))
        assert _hidden(results) == []

        # With the + inside, the finding is the +, not the far deeper chords.
        pcb = PCB.load(_board(tmp_path / "hidden.kicad_pcb", _cap(plus_edge=8.35, hatch=True)))
        (finding,) = _hidden(check_silk_body_visibility(pcb, rules, envelopes=_envelopes(_entry())))
        assert finding.actual_value == pytest.approx(
            BODY_DIAMETER / 2 - _plus_inner_edge(pcb), abs=1e-6
        )
        assert "polarity mark" in finding.message


# ---------------------------------------------------------------------------
# Invariance under placement
# ---------------------------------------------------------------------------


_PLACEMENTS = [
    ({"rotation": 180.0}, "180deg"),
    ({"rotation": 90.0}, "90deg"),
    ({"rotation": 37.0}, "37deg"),
    ({"body_centre": (3.0, 5.0)}, "off-origin-centre"),
    ({"side": "B"}, "bottom-side"),
    ({"side": "B", "rotation": 180.0, "body_centre": (3.0, 5.0)}, "bottom-180-off-origin"),
    ({"side": "B", "rotation": 90.0}, "bottom-90deg"),
]


class TestInvariance:
    @staticmethod
    def _run(tmp_path: Path, rules, name: str, *, declared_centre=None, **placement):
        # Reference on silk and asymmetric about the pad axis, with the
        # absolute text angle KiCad writes, so a wrong mirror axis or a
        # forgotten rotation moves the declared centre relative to real ink.
        side = placement.get("side", "F")
        options = {
            "plus_edge": 8.35,
            "ref_layer": f"{side}.SilkS",
            "ref_offset": (0.4, 8.3),
            "ref_angle": placement.get("rotation", 0.0),
            **placement,
        }
        pcb = PCB.load(_board(tmp_path / f"{name}.kicad_pcb", _cap(**options)))
        entry = _entry(center_mm=list(declared_centre or placement.get("body_centre", (0.0, 0.0))))
        return _hidden(check_silk_body_visibility(pcb, rules, envelopes=_envelopes(entry)))

    @pytest.mark.parametrize("placement, name", _PLACEMENTS)
    def test_same_mm_however_the_part_is_placed(self, tmp_path: Path, rules, placement, name):
        (baseline,) = self._run(tmp_path, rules, "baseline")
        assert baseline.items[0] == "C1 (reference)"  # the reference is the limiting ink
        (variant,) = self._run(tmp_path, rules, name, **placement)
        assert variant.actual_value == pytest.approx(baseline.actual_value, abs=1e-6)
        assert variant.items == baseline.items
        assert variant.layer == f"{placement.get('side', 'F')}.SilkS"

    def test_declaration_is_in_the_authored_frame_not_the_stored_one(self, tmp_path: Path, rules):
        # A bottom part stores its centre y-mirrored (#8581).  Declaring that
        # stored point instead of the authored one moves the body off its ink.
        (correct,) = self._run(tmp_path, rules, "correct", side="B", body_centre=(3.0, 5.0))
        assert correct.actual_value == pytest.approx(
            self._run(tmp_path, rules, "front", body_centre=(3.0, 5.0))[0].actual_value, abs=1e-6
        )
        assert (
            self._run(
                tmp_path,
                rules,
                "stored-frame",
                side="B",
                body_centre=(3.0, 5.0),
                declared_centre=(3.0, -5.0),
            )
            == []
        )


# ---------------------------------------------------------------------------
# Summary, names and counting
# ---------------------------------------------------------------------------


class TestSummary:
    def test_summary_counts_declared_evaluated_and_checked(self, tmp_path: Path, rules):
        pcb = PCB.load(
            _board(
                tmp_path / "b.kicad_pcb",
                _cap(ref="C1", plus_edge=8.35),
                _cap(ref="C2", plus_edge=9.75, anchor=(40.0, 10.0)),
            )
        )
        envelopes = _envelopes(_entry("C1"), _entry("C2"), _entry("C9"))
        results = check_silk_body_visibility(pcb, rules, envelopes=envelopes)
        summary = _summary(results)
        assert summary.severity == "info"
        assert summary.message == (
            "Silk body visibility: 3 declared / 2 evaluated "
            "(1 visible, 1 hidden, 1 unverifiable); 4 required inks checked"
        )
        assert results.rules_checked == 1
        assert results.rules_checked_by_rule == {SILK_BODY_VISIBILITY_RULE_ID: 1}

        (hidden,) = _hidden(results)
        assert hidden.items[0].startswith("C1 (fp_line")
        assert hidden.items[1] == "C1 (body)"
        (absent,) = _unverifiable(results)
        assert absent.items == ("C9",)

    def test_limiting_ink_is_reported_once_per_body(self, tmp_path: Path, rules):
        # Both the + (8.35) and the reference (nearer still) are covered; the
        # one finding names the nearer ink.
        pcb = PCB.load(
            _board(
                tmp_path / "b.kicad_pcb",
                _cap(plus_edge=8.35, ref_layer="F.SilkS", ref_offset=(0.4, 8.3)),
            )
        )
        (finding,) = _hidden(check_silk_body_visibility(pcb, rules, envelopes=_envelopes(_entry())))
        assert finding.items[0].startswith("C1 (reference)")
        expected = BODY_DIAMETER / 2 - Point(ANCHOR).distance(_projected_ink(pcb, "C1 (reference)"))
        assert finding.actual_value == pytest.approx(expected, abs=1e-6)
        assert finding.actual_value > BODY_DIAMETER / 2 - _plus_inner_edge(pcb)


# ---------------------------------------------------------------------------
# Hole play
# ---------------------------------------------------------------------------


class TestPlay:
    def test_play_shifts_the_covered_depth_by_exactly_play(self, tmp_path: Path, rules):
        pcb = PCB.load(_board(tmp_path / "b.kicad_pcb", _cap(plus_edge=8.35)))
        plain = _hidden(check_silk_body_visibility(pcb, rules, envelopes=_envelopes(_entry())))
        played = _hidden(
            check_silk_body_visibility(pcb, rules, envelopes=_envelopes(_entry(play_mm=0.25)))
        )
        assert played[0].actual_value == pytest.approx(plain[0].actual_value + 0.25, abs=1e-6)
        assert played[0].actual_value == pytest.approx(
            BODY_DIAMETER / 2 + 0.25 - _plus_inner_edge(pcb), abs=1e-6
        )
        assert "hole play" in played[0].message
        assert "hole play" not in plain[0].message

    def test_play_turns_a_clear_plus_into_a_finding(self, tmp_path: Path, rules):
        pcb = PCB.load(_board(tmp_path / "b.kicad_pcb", _cap(plus_edge=8.6)))  # 0.10 mm clear
        assert _hidden(check_silk_body_visibility(pcb, rules, envelopes=_envelopes(_entry()))) == []
        (finding,) = _hidden(
            check_silk_body_visibility(pcb, rules, envelopes=_envelopes(_entry(play_mm=0.25)))
        )
        assert finding.actual_value == pytest.approx(
            BODY_DIAMETER / 2 + 0.25 - _plus_inner_edge(pcb), abs=1e-6
        )

    def test_play_cannot_move_the_centre_past_the_ink(self, tmp_path: Path, rules):
        # ``max(distance - play, 0)``: the body stops on the ink, at the full radius.
        pcb = PCB.load(_board(tmp_path / "b.kicad_pcb", _cap(plus_edge=8.35)))
        (finding,) = _hidden(
            check_silk_body_visibility(pcb, rules, envelopes=_envelopes(_entry(play_mm=20.0)))
        )
        assert finding.actual_value == pytest.approx(BODY_DIAMETER / 2, abs=1e-6)


# ---------------------------------------------------------------------------
# Unverifiable is never a pass
# ---------------------------------------------------------------------------


class TestUnverifiable:
    def test_ref_absent_from_the_board(self, tmp_path: Path, rules):
        pcb = PCB.load(_board(tmp_path / "b.kicad_pcb", _cap()))
        results = check_silk_body_visibility(pcb, rules, envelopes=_envelopes(_entry("C9")))
        (warning,) = _unverifiable(results)
        assert warning.severity == "warning"
        assert warning.items == ("C9",)
        assert warning.location is None
        assert "no footprint" in warning.message and DRAWING in warning.message
        assert _hidden(results) == []
        assert "1 declared / 0 evaluated (0 visible, 0 hidden, 1 unverifiable)" in (
            _summary(results).message
        )
        assert results.rules_checked == 0

    def test_non_circular_shape(self, tmp_path: Path, rules):
        pcb = PCB.load(_board(tmp_path / "b.kicad_pcb", _cap()))
        results = check_silk_body_visibility(pcb, rules, envelopes=_envelopes(_entry(shape="rect")))
        (warning,) = _unverifiable(results)
        assert "'rect'" in warning.message and "not supported" in warning.message
        assert warning.items == ("C1",)
        assert warning.location == ANCHOR
        assert _hidden(results) == []

    def test_body_with_no_required_ink_on_its_side(self, tmp_path: Path, rules):
        # Reference on Fab (not silk), a body outline only: nothing to read.
        box = """(footprint "Misc:Box" (layer "F.Cu") (at 10 10)
    (property "Reference" "J1" (at 0 0) (layer "F.Fab")
      (effects (font (size 1 1) (thickness 0.15))))
    (fp_rect (start -5 -5) (end 5 5) (stroke (width 0.1) (type solid)) (fill none)
      (layer "F.SilkS")))"""
        pcb = PCB.load(_board(tmp_path / "b.kicad_pcb", box))
        results = check_silk_body_visibility(pcb, rules, envelopes=_envelopes(_entry("J1")))
        (warning,) = _unverifiable(results)
        assert warning.items == ("J1",)
        assert "no required silk" in warning.message
        assert _hidden(results) == []
        assert "0 evaluated" in _summary(results).message

    def test_ink_on_the_other_side_is_not_required_ink(self, tmp_path: Path, rules):
        front = """(footprint "Misc:Box" (layer "F.Cu") (at 40 40)
    (property "Reference" "U1" (at 0 0) (layer "F.Fab")
      (effects (font (size 1 1) (thickness 0.15)))))"""
        pcb = PCB.load(_board(tmp_path / "b.kicad_pcb", _cap(side="B"), front))
        results = check_silk_body_visibility(pcb, rules, envelopes=_envelopes(_entry("U1")))
        (warning,) = _unverifiable(results)
        assert warning.items == ("U1",)
        assert "F.Silkscreen side" in warning.message
        assert _hidden(results) == []


# ---------------------------------------------------------------------------
# Severity
# ---------------------------------------------------------------------------


class TestSeverity:
    @pytest.mark.parametrize("profile, severity", [("jlcpcb", "error"), ("pcbway", "warning")])
    def test_profile_flag_grades_the_finding(self, tmp_path: Path, profile, severity):
        pcb = PCB.load(_board(tmp_path / "b.kicad_pcb", _cap()))
        rules = get_profile(profile).get_design_rules(layers=2, copper_oz=1)
        (finding,) = _hidden(check_silk_body_visibility(pcb, rules, envelopes=_envelopes(_entry())))
        assert finding.severity == severity

    def test_none_design_rules_grade_as_warning(self, tmp_path: Path):
        pcb = PCB.load(_board(tmp_path / "b.kicad_pcb", _cap()))
        (finding,) = _hidden(check_silk_body_visibility(pcb, None, envelopes=_envelopes(_entry())))
        assert finding.severity == "warning"


# ---------------------------------------------------------------------------
# The two optional declaration keys
# ---------------------------------------------------------------------------


class TestDeclarationKeys:
    def test_keys_are_optional(self):
        (entry,) = _envelopes(_entry()).entries
        assert entry.legends == ()
        assert entry.play_mm == 0.0

    def test_keys_are_read(self):
        (entry,) = _envelopes(_entry(legends=["TP1", " V+ "], play_mm=0.25)).entries
        assert entry.legends == ("TP1", "V+")
        assert entry.play_mm == 0.25

    @pytest.mark.parametrize(
        "overrides, key",
        [
            ({"legends": "TP1"}, "legends"),
            ({"legends": ["TP1", ""]}, "legends"),
            ({"legends": [1]}, "legends"),
            ({"play_mm": -0.1}, "play_mm"),
            ({"play_mm": "0.2"}, "play_mm"),
            ({"play_mm": True}, "play_mm"),
        ],
    )
    def test_malformed_key_names_the_key(self, overrides, key):
        with pytest.raises(ValueError, match=key):
            _envelopes(_entry(**overrides))

    def test_courtyard_rule_is_unaffected_by_the_keys(self, tmp_path: Path):
        pcb = PCB.load(_board(tmp_path / "b.kicad_pcb", _cap()))
        plain = BodyEnvelopeRule(envelopes=_envelopes(_entry())).check(pcb, None)
        keyed = BodyEnvelopeRule(envelopes=_envelopes(_entry(legends=["TP1"], play_mm=0.25))).check(
            pcb, None
        )
        assert [(v.rule_id, v.message, v.actual_value) for v in keyed.violations] == [
            (v.rule_id, v.message, v.actual_value) for v in plain.violations
        ]


# ---------------------------------------------------------------------------
# Checker integration
# ---------------------------------------------------------------------------


def _checker(pcb: PCB, envelopes=None) -> DRCChecker:
    return DRCChecker(pcb, manufacturer="pcbway", layers=2, body_envelopes=envelopes)


class TestCheckerIntegration:
    def test_lazy_export_is_same_function(self):
        assert LazyCheck is check_silk_body_visibility

    def test_runs_inside_the_silkscreen_category(self, tmp_path: Path):
        pcb = PCB.load(_board(tmp_path / "b.kicad_pcb", _cap()))
        with_sidecar = _checker(pcb, _envelopes(_entry())).check_silkscreen()
        ids = [v.rule_id for v in with_sidecar.violations]
        assert SILK_BODY_VISIBILITY_RULE_ID in ids
        assert SILK_BODY_VISIBILITY_SUMMARY_RULE_ID in ids

        bare = _checker(pcb).check_silkscreen()
        assert not [v for v in bare.violations if v.rule_id.startswith("silk_body_visibility")]

    def test_targeted_accessor(self, tmp_path: Path):
        pcb = PCB.load(_board(tmp_path / "b.kicad_pcb", _cap()))
        (finding,) = _hidden(_checker(pcb, _envelopes(_entry())).check_silk_body_visibility())
        assert finding.items[1] == "C1 (body)"
        assert _hidden(_checker(pcb).check_silk_body_visibility()) == []

    def test_check_all_runs_it_exactly_once(self, tmp_path: Path):
        pcb = PCB.load(_board(tmp_path / "b.kicad_pcb", _cap()))
        results = _checker(pcb, _envelopes(_entry())).check_all()
        assert len(_hidden(results)) == 1
        assert results.rules_checked_by_rule[SILK_BODY_VISIBILITY_RULE_ID] == 1

    def test_accessor_is_not_a_check_all_entry_of_its_own(self):
        assert "check_silk_body_visibility" not in DRCChecker.CHECK_ALL_METHODS

    @pytest.mark.parametrize(
        "rule_id",
        [
            SILK_BODY_VISIBILITY_RULE_ID,
            SILK_BODY_VISIBILITY_UNVERIFIABLE_RULE_ID,
            SILK_BODY_VISIBILITY_SUMMARY_RULE_ID,
        ],
    )
    def test_graded_advisory(self, rule_id):
        assert DRCChecker.category_for_rule(rule_id) == "advisory-quality"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _write_sidecar(path: Path, *entries: dict) -> Path:
    path.write_text(json.dumps({"version": 1, "envelopes": list(entries)}))
    return path


def _run_cli(*argv: str) -> tuple[int, dict, str]:
    """Drive ``kct check --only silkscreen --format json``; ``(rc, report, stderr)``."""
    import io
    from contextlib import redirect_stderr, redirect_stdout

    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = check_cmd.main(
            [*argv, "--only", "silkscreen", "--format", "json", "--drc-only", "--mfr", "pcbway"]
        )
    return rc, json.loads(out.getvalue() or "{}"), err.getvalue()


class TestCli:
    def test_sidecar_next_to_the_board_drives_the_silkscreen_category(self, tmp_path: Path):
        board = _board(tmp_path / "board.kicad_pcb", _cap())
        _write_sidecar(tmp_path / SIDECAR_FILENAME, _entry())
        rc, data, err = _run_cli(str(board))
        assert "auto-loaded body-envelopes sidecar" in err
        findings = [v for v in data["violations"] if v["rule_id"] == SILK_BODY_VISIBILITY_RULE_ID]
        assert len(findings) == 1
        assert findings[0]["items"][1] == "C1 (body)"
        assert findings[0]["severity"] == "warning"
        assert findings[0]["actual_value"] == pytest.approx(
            BODY_DIAMETER / 2 - _plus_inner_edge(PCB.load(board)), abs=1e-3
        )
        assert any(v["rule_id"] == SILK_BODY_VISIBILITY_SUMMARY_RULE_ID for v in data["violations"])

    def test_without_a_sidecar_the_report_has_no_visibility_findings(self, tmp_path: Path):
        board = _board(tmp_path / "board.kicad_pcb", _cap())
        rc, data, err = _run_cli(str(board))
        assert not [
            v for v in data["violations"] if v["rule_id"].startswith("silk_body_visibility")
        ]
        assert "body-envelopes" not in err
