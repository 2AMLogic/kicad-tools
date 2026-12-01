"""Tests for the body-envelope vs. authored-courtyard DRC rule (Issue #11232).

The Nichicon LGU2E471MELB snap-in capacitor on the softstart bench has a
31.5 mm maximum sleeve, a body centre 5 mm from its pin-1 footprint origin,
and an authored circular ``F.CrtYd`` of only 30.50 mm that native DRC
passed.  An optional ``.body_envelopes.json`` sidecar declares the real
body per ref; ``BodyEnvelopeRule`` reports how far the authored courtyard
falls short of containing it (plus a placement allowance).

Expected numbers are derived from the local-frame geometry in
:func:`_circle_shortfall` / :func:`_rect_shortfall`, never copied from the
issue prose.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from kicad_tools.cli import check_cmd
from kicad_tools.schema.pcb import PCB, Footprint, FootprintGraphic
from kicad_tools.sexp import SExp
from kicad_tools.validate.checker import DRCChecker
from kicad_tools.validate.coverage import precheck
from kicad_tools.validate.rules import BodyEnvelopeRule as LazyBodyEnvelopeRule
from kicad_tools.validate.rules.body_envelope import (
    BODY_ENVELOPE_SHORTFALL_RULE_ID,
    BODY_ENVELOPE_SUMMARY_RULE_ID,
    BODY_ENVELOPE_UNVERIFIABLE_RULE_ID,
    SIDECAR_FILENAME,
    BodyEnvelopeRule,
    BodyEnvelopes,
    body_envelopes_from_dict,
    discover_body_envelopes_sidecar,
    load_body_envelopes,
)

pytest.importorskip("shapely")

# Issue #11232 numbers: max sleeve Ø31.5, body centre 5 mm from the footprint
# origin (pin 1), 0.25 mm courtyard allowance outside the sleeve.
BODY_DIAMETER = 31.5
BODY_CENTRE = (0.0, 5.0)
ALLOWANCE = 0.25
DRAWING = "Nichicon e-LGU p.1"

AUTHORED_COURTYARD_DIAMETER = 30.50
ENOUGH_COURTYARD_DIAMETER = 32.0


# ---------------------------------------------------------------------------
# Geometry oracles (local frame; rigid transforms preserve them)
# ---------------------------------------------------------------------------


def _circle_shortfall(
    courtyard_centre: tuple[float, float],
    courtyard_radius: float,
    *,
    body_centre: tuple[float, float] = BODY_CENTRE,
    diameter: float = BODY_DIAMETER,
    allowance: float = ALLOWANCE,
) -> float:
    """Largest-disk shortfall of a circular courtyard around the body circle.

    The largest disk centred on the body that fits in the courtyard has
    radius ``R - |offset|``; the shortfall is the required radius minus that.
    """
    offset = math.dist(courtyard_centre, body_centre)
    return (diameter / 2 + allowance) - (courtyard_radius - offset)


def _rect_shortfall(
    rect: tuple[tuple[float, float], tuple[float, float]],
    *,
    body_centre: tuple[float, float] = BODY_CENTRE,
    diameter: float = BODY_DIAMETER,
    allowance: float = ALLOWANCE,
) -> float:
    """Largest-disk shortfall of an axis-aligned rect courtyard (local frame)."""
    (x0, y0), (x1, y1) = rect
    bx, by = body_centre
    available = min(bx - x0, x1 - bx, by - y0, y1 - by)
    return (diameter / 2 + allowance) - available


# ---------------------------------------------------------------------------
# Fixture helpers (in-memory, mirroring tests/test_validate_courtyard_overlap.py)
# ---------------------------------------------------------------------------


def _circle_graphic(
    centre: tuple[float, float], radius: float, *, layer: str = "F.CrtYd"
) -> FootprintGraphic:
    return FootprintGraphic(
        graphic_type="circle", layer=layer, stroke_width=0.05, center=centre, radius=radius
    )


def _rect_graphic(
    start: tuple[float, float], end: tuple[float, float], *, layer: str = "F.CrtYd"
) -> FootprintGraphic:
    return FootprintGraphic(
        graphic_type="rect", layer=layer, stroke_width=0.05, start=start, end=end
    )


def _footprint(
    ref: str,
    *,
    position: tuple[float, float] = (100.0, 100.0),
    rotation: float = 0.0,
    layer: str = "F.Cu",
    graphics: list[FootprintGraphic] | None = None,
) -> Footprint:
    return Footprint(
        name="TestFP",
        layer=layer,
        position=position,
        rotation=rotation,
        reference=ref,
        value="TEST",
        pads=[],
        texts=[],
        graphics=list(graphics or []),
    )


def _pcb(*footprints: Footprint) -> PCB:
    pcb = PCB(SExp(name="kicad_pcb"))
    for fp in footprints:
        pcb._footprints.append(fp)
    return pcb


def _entry(ref: str = "C1", **overrides) -> dict:
    entry = {
        "ref": ref,
        "shape": "circle",
        "center_mm": list(BODY_CENTRE),
        "diameter_mm": BODY_DIAMETER,
        "allowance_mm": ALLOWANCE,
        "drawing": DRAWING,
    }
    entry.update(overrides)
    return entry


def _envelopes(*entries: dict) -> BodyEnvelopes:
    return body_envelopes_from_dict({"version": 1, "envelopes": list(entries)})


def _run(pcb: PCB, envelopes: BodyEnvelopes | None):
    return BodyEnvelopeRule(envelopes=envelopes).check(pcb, None)


def _shortfalls(results):
    return results.filter_by_rule(BODY_ENVELOPE_SHORTFALL_RULE_ID)


def _unverifiable(results):
    return results.filter_by_rule(BODY_ENVELOPE_UNVERIFIABLE_RULE_ID)


def _summary(results):
    summaries = results.filter_by_rule(BODY_ENVELOPE_SUMMARY_RULE_ID)
    assert len(summaries) == 1, "exactly one summary finding per run with declarations"
    return summaries[0]


def _authored_part(ref: str = "C1", **kwargs) -> Footprint:
    """Footprint with the issue's authored Ø30.50 courtyard centred on the body."""
    kwargs.setdefault("graphics", [_circle_graphic(BODY_CENTRE, AUTHORED_COURTYARD_DIAMETER / 2)])
    return _footprint(ref, **kwargs)


# ---------------------------------------------------------------------------
# Sidecar loader
# ---------------------------------------------------------------------------


class TestLoader:
    def test_valid_sidecar(self):
        envs = body_envelopes_from_dict(
            {"version": 1, "envelopes": [_entry(), _entry("C2", center_mm=[1.0, -2.0])]}
        )
        assert len(envs) == 2
        assert envs.entries[0].ref == "C1"
        assert envs.entries[0].shape == "circle"
        assert envs.entries[0].center == (0.0, 5.0)
        assert envs.entries[0].diameter_mm == pytest.approx(31.5)
        assert envs.entries[0].allowance_mm == pytest.approx(0.25)
        assert envs.entries[0].drawing == DRAWING
        assert envs.by_ref()["C2"].center == (1.0, -2.0)

    def test_envelopes_key_optional(self):
        assert len(body_envelopes_from_dict({"version": 1})) == 0

    def test_missing_version_rejected(self):
        with pytest.raises(ValueError, match="version"):
            body_envelopes_from_dict({"envelopes": []})

    def test_unknown_version_rejected(self):
        with pytest.raises(ValueError, match="version 99"):
            body_envelopes_from_dict({"version": 99, "envelopes": []})

    def test_non_object_rejected(self):
        with pytest.raises(ValueError, match="JSON object"):
            body_envelopes_from_dict([])

    @pytest.mark.parametrize(
        ("overrides", "fragment"),
        [
            ({"ref": ""}, "'ref'"),
            ({"ref": 7}, "'ref'"),
            ({"shape": ""}, "'shape'"),
            ({"center_mm": [0.0]}, "'center_mm'"),
            ({"center_mm": [0.0, "x"]}, "'center_mm'"),
            ({"center_mm": "0,5"}, "'center_mm'"),
            ({"diameter_mm": 0}, "'diameter_mm'"),
            ({"diameter_mm": -31.5}, "'diameter_mm'"),
            ({"diameter_mm": "31.5"}, "'diameter_mm'"),
            ({"allowance_mm": -0.25}, "'allowance_mm'"),
            ({"drawing": ""}, "'drawing'"),
            ({"drawing": "   "}, "'drawing'"),
        ],
    )
    def test_malformed_entry_rejected(self, overrides, fragment):
        with pytest.raises(ValueError) as excinfo:
            body_envelopes_from_dict({"version": 1, "envelopes": [_entry(**overrides)]})
        assert fragment in str(excinfo.value)
        assert "envelope #0" in str(excinfo.value)

    def test_entry_must_be_object(self):
        with pytest.raises(ValueError, match="must be an object"):
            body_envelopes_from_dict({"version": 1, "envelopes": ["C1"]})

    def test_duplicate_ref_rejected(self):
        with pytest.raises(ValueError, match="duplicate"):
            body_envelopes_from_dict({"version": 1, "envelopes": [_entry("C1"), _entry("C1")]})

    def test_unsupported_shape_loads_and_is_flagged_unsupported(self):
        # A non-circle shape is a declared-but-unsupported envelope the rule
        # reports as unverifiable -- not a loader error.
        envs = body_envelopes_from_dict({"version": 1, "envelopes": [_entry(shape="rect")]})
        assert envs.entries[0].shape == "rect"
        assert envs.entries[0].supported is False

    def test_load_from_file(self, tmp_path: Path):
        path = tmp_path / SIDECAR_FILENAME
        path.write_text(json.dumps({"version": 1, "envelopes": [_entry()]}))
        envs = load_body_envelopes(path)
        assert len(envs) == 1
        assert envs.entries[0].ref == "C1"

    def test_load_malformed_json_raises(self, tmp_path: Path):
        path = tmp_path / SIDECAR_FILENAME
        path.write_text("{not json")
        with pytest.raises(ValueError, match="parsing body-envelopes JSON"):
            load_body_envelopes(path)

    def test_load_schema_error_raises(self, tmp_path: Path):
        path = tmp_path / SIDECAR_FILENAME
        path.write_text(json.dumps({"version": 1, "envelopes": [{"ref": "C1"}]}))
        with pytest.raises(ValueError, match="'shape'"):
            load_body_envelopes(path)

    @pytest.mark.parametrize("relative", ["", "output/", "../output/"])
    def test_discovery_probes_sidecar(self, tmp_path: Path, relative: str):
        pcb_path = tmp_path / "project" / "board.kicad_pcb"
        pcb_path.parent.mkdir(parents=True)
        sidecar = tmp_path / "project" / relative / SIDECAR_FILENAME
        sidecar.parent.mkdir(parents=True, exist_ok=True)
        sidecar.write_text("{}")
        found = discover_body_envelopes_sidecar(pcb_path)
        assert found is not None and found.resolve() == sidecar.resolve()

    def test_discovery_returns_none_when_absent(self, tmp_path: Path):
        assert discover_body_envelopes_sidecar(tmp_path / "board.kicad_pcb") is None


# ---------------------------------------------------------------------------
# Rule: shortfall
# ---------------------------------------------------------------------------


class TestShortfall:
    def test_issue_case_reports_shortfall_naming_ref(self):
        results = _run(_pcb(_authored_part("C1")), _envelopes(_entry("C1")))
        findings = _shortfalls(results)
        assert len(findings) == 1
        v = findings[0]
        assert v.items == ("C1",)
        assert v.severity == "error"
        assert v.layer == "F.CrtYd"
        assert v.location == (100.0, 100.0)
        expected = _circle_shortfall(BODY_CENTRE, AUTHORED_COURTYARD_DIAMETER / 2)
        assert v.actual_value == pytest.approx(expected, abs=1e-6)
        assert v.value_unit == "mm"
        assert "C1" in v.message
        assert DRAWING in v.message
        assert f"{expected:.3f} mm short" in v.message
        assert _unverifiable(results) == []
        assert results.error_count == 1
        assert results.rules_checked == 1
        assert _summary(results).message.startswith("Body envelopes: 1 declared / 1 evaluated")

    def test_limiting_side_is_opposite_the_body_offset(self):
        # Courtyard centred on the footprint origin while the body sits 5 mm
        # above it: the limiting side is the one away from the offset, and the
        # shortfall is larger than for a courtyard centred on the body.
        fp = _footprint(
            "C1", graphics=[_circle_graphic((0.0, 0.0), AUTHORED_COURTYARD_DIAMETER / 2)]
        )
        v = _shortfalls(_run(_pcb(fp), _envelopes(_entry())))[0]
        expected = _circle_shortfall((0.0, 0.0), AUTHORED_COURTYARD_DIAMETER / 2)
        assert v.actual_value == pytest.approx(expected, abs=1e-6)
        centred = _circle_shortfall(BODY_CENTRE, AUTHORED_COURTYARD_DIAMETER / 2)
        assert expected > centred
        # The witness point is on the far (top) side of the courtyard circle.
        witness = v.closest_locations[0]
        assert witness[0] == pytest.approx(100.0, abs=1e-6)
        assert witness[1] == pytest.approx(100.0 + AUTHORED_COURTYARD_DIAMETER / 2, abs=1e-6)

    def test_passes_when_courtyard_contains_envelope(self):
        # Ø32.0 centred on the body = 0.25 mm outside the max sleeve: no finding.
        fp = _footprint(
            "C1", graphics=[_circle_graphic(BODY_CENTRE, ENOUGH_COURTYARD_DIAMETER / 2)]
        )
        results = _run(_pcb(fp), _envelopes(_entry()))
        assert _shortfalls(results) == []
        assert _unverifiable(results) == []
        assert results.passed
        assert "1 declared / 1 evaluated" in _summary(results).message
        assert "1 pass" in _summary(results).message

    @pytest.mark.parametrize(
        ("diameter", "short"),
        [
            (32.0, False),  # margin exactly 0 passes
            (31.9999, False),  # within the 0.1 um float guard
            (31.99, True),  # 0.005 mm short is a real finding
        ],
    )
    def test_margin_zero_passes_and_tiny_deficit_fails(self, diameter: float, short: bool):
        # The lone fp_circle is judged analytically.  Shapely's 32-gon buffer
        # of the same circle has an inradius ~0.08 mm under the true radius,
        # so a polygon path would wrongly report the exactly-equal case.
        fp = _footprint("C1", graphics=[_circle_graphic(BODY_CENTRE, diameter / 2)])
        findings = _shortfalls(_run(_pcb(fp), _envelopes(_entry())))
        assert bool(findings) is short, findings
        if short:
            assert findings[0].actual_value == pytest.approx(
                _circle_shortfall(BODY_CENTRE, diameter / 2), abs=1e-6
            )

    def test_rect_courtyard_judged_on_polygon_path(self):
        # 30.5 square centred on the body: every edge is 15.25 away, the same
        # shortfall as the authored circle.
        half = AUTHORED_COURTYARD_DIAMETER / 2
        bx, by = BODY_CENTRE
        fp = _footprint(
            "C1", graphics=[_rect_graphic((bx - half, by - half), (bx + half, by + half))]
        )
        v = _shortfalls(_run(_pcb(fp), _envelopes(_entry())))[0]
        assert v.actual_value == pytest.approx(
            _rect_shortfall(((bx - half, by - half), (bx + half, by + half))), abs=1e-6
        )

    def test_rect_courtyard_limiting_edge(self):
        # Square centred on the origin, body 5 mm up: the top edge is nearest.
        rect = ((-16.0, -16.0), (16.0, 16.0))
        fp = _footprint("C1", graphics=[_rect_graphic(*rect)])
        v = _shortfalls(_run(_pcb(fp), _envelopes(_entry())))[0]
        assert v.actual_value == pytest.approx(_rect_shortfall(rect), abs=1e-6)
        assert _rect_shortfall(rect) == pytest.approx(5.0)
        assert v.closest_locations[0] == (pytest.approx(100.0), pytest.approx(116.0))

    def test_rect_courtyard_pass(self):
        rect = ((-16.0, -11.0), (16.0, 21.0))  # 32 x 32 centred on the body
        fp = _footprint("C1", graphics=[_rect_graphic(*rect)])
        assert _shortfalls(_run(_pcb(fp), _envelopes(_entry()))) == []
        assert _rect_shortfall(rect) == pytest.approx(0.0)

    @pytest.mark.parametrize("rotation", [0.0, 90.0, 180.0, 270.0, 37.0])
    def test_shortfall_invariant_under_rotation(self, rotation: float):
        # Both the courtyard and the declared body go through the same
        # negated-rotation transform (#3739), so the shortfall is rigid.
        fp = _authored_part("C1", position=(100.0, 73.5), rotation=rotation)
        v = _shortfalls(_run(_pcb(fp), _envelopes(_entry())))[0]
        assert v.actual_value == pytest.approx(
            _circle_shortfall(BODY_CENTRE, AUTHORED_COURTYARD_DIAMETER / 2), abs=1e-6
        )

    @pytest.mark.parametrize("rotation", [90.0, 37.0])
    def test_rect_shortfall_invariant_under_rotation(self, rotation: float):
        rect = ((-16.0, -16.0), (16.0, 16.0))
        fp = _footprint(
            "C1", position=(50.0, 120.0), rotation=rotation, graphics=[_rect_graphic(*rect)]
        )
        v = _shortfalls(_run(_pcb(fp), _envelopes(_entry())))[0]
        assert v.actual_value == pytest.approx(_rect_shortfall(rect), abs=1e-6)

    @pytest.mark.parametrize("rotation", [0.0, 90.0, 37.0])
    def test_shortfall_invariant_under_back_side(self, rotation: float):
        # KiCad stores a flipped footprint with its local geometry mirrored
        # across the x axis (schema/pcb.py::flip_footprint_children_to_back,
        # black-box verified against pcbnew 10.0.6 in #8581), so the B.CrtYd
        # circle sits at (3, -5) while the sidecar keeps the library-frame
        # centre (3, 5).  A non-symmetric offset catches a wrong mirror axis.
        body = (3.0, 5.0)
        radius = AUTHORED_COURTYARD_DIAMETER / 2
        front = _footprint("C1", rotation=rotation, graphics=[_circle_graphic(body, radius)])
        back = _footprint(
            "C1",
            rotation=rotation,
            layer="B.Cu",
            graphics=[_circle_graphic((3.0, -5.0), radius, layer="B.CrtYd")],
        )
        envs = _envelopes(_entry(center_mm=list(body)))
        f = _shortfalls(_run(_pcb(front), envs))[0]
        b = _shortfalls(_run(_pcb(back), envs))[0]
        expected = _circle_shortfall(body, radius, body_centre=body)
        assert f.actual_value == pytest.approx(expected, abs=1e-6)
        assert b.actual_value == pytest.approx(f.actual_value, abs=1e-6)
        assert b.layer == "B.CrtYd"
        # Negative control: an un-mirrored body centre lands 10 mm from the
        # stored courtyard centre and reads a very different shortfall.
        unmirrored = _circle_shortfall((3.0, -5.0), radius, body_centre=body)
        assert unmirrored > expected + 5.0
        assert not math.isclose(b.actual_value, unmirrored, abs_tol=1e-3)

    def test_back_side_pass(self):
        fp = _footprint(
            "C1",
            layer="B.Cu",
            graphics=[_circle_graphic((3.0, -5.0), ENOUGH_COURTYARD_DIAMETER / 2, layer="B.CrtYd")],
        )
        results = _run(_pcb(fp), _envelopes(_entry(center_mm=[3.0, 5.0])))
        assert _shortfalls(results) == []
        assert _unverifiable(results) == []

    def test_back_side_own_courtyard_side_preferred(self):
        # A part carrying both F.CrtYd and B.CrtYd is judged on its own side.
        fp = _footprint(
            "C1",
            layer="B.Cu",
            graphics=[
                _circle_graphic(BODY_CENTRE, 40.0),  # generous front courtyard
                _circle_graphic((0.0, -5.0), AUTHORED_COURTYARD_DIAMETER / 2, layer="B.CrtYd"),
            ],
        )
        v = _shortfalls(_run(_pcb(fp), _envelopes(_entry())))[0]
        assert v.layer == "B.CrtYd"
        # In the stored (flipped) frame both the body and the B.CrtYd circle sit
        # at (0, -5): the same 0.75 mm shortfall as the front-side case.  The
        # generous F.CrtYd circle would have passed (16.0 - (40 - 10) < 0), so
        # the finding proves the part's own side was judged.
        assert v.actual_value == pytest.approx(
            _circle_shortfall(
                (0.0, -5.0), AUTHORED_COURTYARD_DIAMETER / 2, body_centre=(0.0, -5.0)
            ),
            abs=1e-6,
        )
        assert _circle_shortfall((0.0, 5.0), 40.0, body_centre=(0.0, -5.0)) < 0


# ---------------------------------------------------------------------------
# Rule: unverifiable (never conflated with pass)
# ---------------------------------------------------------------------------


class TestUnverifiable:
    def test_unsupported_shape(self):
        fp = _authored_part("C1")
        results = _run(_pcb(fp), _envelopes(_entry(shape="rect")))
        assert _shortfalls(results) == []
        findings = _unverifiable(results)
        assert len(findings) == 1
        v = findings[0]
        assert v.severity == "warning"
        assert v.items == ("C1",)
        assert "rect" in v.message and "circle" in v.message
        assert results.warning_count == 1
        assert results.passed  # a warning alone does not fail the gate
        assert "1 declared / 0 evaluated" in _summary(results).message
        assert "1 unverifiable" in _summary(results).message

    def test_missing_ref(self):
        results = _run(_pcb(_authored_part("C1")), _envelopes(_entry("C9")))
        assert _shortfalls(results) == []
        findings = _unverifiable(results)
        assert len(findings) == 1
        assert findings[0].items == ("C9",)
        assert findings[0].location is None
        assert "C9" in findings[0].message
        assert "no footprint" in findings[0].message

    def test_no_courtyard(self):
        results = _run(_pcb(_footprint("C1")), _envelopes(_entry()))
        findings = _unverifiable(results)
        assert len(findings) == 1
        assert "courtyard" in findings[0].message
        assert _shortfalls(results) == []

    def test_unresolvable_courtyard(self):
        # A zero-radius fp_circle resolves to no polygon (geometry/courtyard.py).
        results = _run(
            _pcb(_footprint("C1", graphics=[_circle_graphic(BODY_CENTRE, 0.0)])),
            _envelopes(_entry()),
        )
        assert len(_unverifiable(results)) == 1
        assert _shortfalls(results) == []

    def test_mixed_board_counts_each_outcome(self):
        pcb = _pcb(
            _authored_part("C1"),
            _footprint(
                "C2", graphics=[_circle_graphic(BODY_CENTRE, ENOUGH_COURTYARD_DIAMETER / 2)]
            ),
            _footprint("C3"),
            _authored_part("C4"),
        )
        results = _run(
            pcb,
            _envelopes(_entry("C1"), _entry("C2"), _entry("C3"), _entry("C4", shape="polygon")),
        )
        assert {v.items for v in _shortfalls(results)} == {("C1",)}
        assert {v.items for v in _unverifiable(results)} == {("C3",), ("C4",)}
        message = _summary(results).message
        assert "4 declared / 2 evaluated" in message
        assert "1 pass" in message and "1 shortfall" in message and "2 unverifiable" in message
        assert results.rules_checked == 1


# ---------------------------------------------------------------------------
# Rule: no declarations is zero-evaluated, not a pass
# ---------------------------------------------------------------------------


class TestNoDeclarations:
    @pytest.mark.parametrize("envelopes", [None, BodyEnvelopes(entries=[])])
    def test_zero_evaluated_not_a_pass(self, envelopes):
        # A board whose part is genuinely short is silent only because nothing
        # was declared: no findings, no summary, and the rule did not run.
        results = _run(_pcb(_authored_part("C1")), envelopes)
        assert results.violations == []
        assert results.rules_checked == 0
        assert BODY_ENVELOPE_SHORTFALL_RULE_ID not in results.rules_checked_by_rule
        assert BODY_ENVELOPE_SUMMARY_RULE_ID not in [v.rule_id for v in results.violations]

    def test_declarations_mark_the_rule_as_run(self):
        results = _run(_pcb(_authored_part("C1")), _envelopes(_entry()))
        assert results.rules_checked == 1
        assert results.rules_checked_by_rule[BODY_ENVELOPE_SHORTFALL_RULE_ID] == 1


# ---------------------------------------------------------------------------
# DRCChecker + coverage wiring
# ---------------------------------------------------------------------------


class TestCheckerIntegration:
    def test_check_all_methods_lists_rule(self):
        assert "check_body_envelope" in DRCChecker.CHECK_ALL_METHODS

    def test_lazy_export_is_same_class(self):
        assert LazyBodyEnvelopeRule is BodyEnvelopeRule

    def test_checker_method_reports_shortfall(self):
        checker = DRCChecker(
            _pcb(_authored_part("C1")),
            manufacturer="jlcpcb",
            layers=2,
            body_envelopes=_envelopes(_entry()),
        )
        results = checker.check_body_envelope()
        assert results.error_count == 1
        assert _shortfalls(results)[0].items == ("C1",)
        # Board origin is (0, 0) here, so _absolutize leaves the location alone.
        assert _shortfalls(results)[0].location == (100.0, 100.0)

    def test_checker_without_sidecar_is_silent(self):
        checker = DRCChecker(_pcb(_authored_part("C1")), manufacturer="jlcpcb", layers=2)
        results = checker.check_body_envelope()
        assert results.violations == []
        assert results.rules_checked == 0

    def test_check_all_runs_rule(self):
        pcb = _pcb(_authored_part("C1"))
        checker = DRCChecker(
            pcb, manufacturer="jlcpcb", layers=2, body_envelopes=_envelopes(_entry())
        )
        results = checker.check_all()
        assert {v.items for v in _shortfalls(results)} == {("C1",)}

    @pytest.mark.parametrize("envelopes", [None, BodyEnvelopes(entries=[])])
    def test_coverage_skipped_without_declarations(self, envelopes):
        checker = DRCChecker(_pcb(_authored_part("C1")), manufacturer="jlcpcb", layers=2)
        checker.body_envelopes = envelopes
        cov = precheck("body_envelope", checker)
        assert cov is not None
        assert cov.status == "skipped:no_body_envelopes_declared"

    def test_coverage_checked_with_declarations(self):
        checker = DRCChecker(
            _pcb(_authored_part("C1")),
            manufacturer="jlcpcb",
            layers=2,
            body_envelopes=_envelopes(_entry()),
        )
        assert precheck("body_envelope", checker) is None

    def test_category_is_blocking(self):
        from kicad_tools.validate.coverage import BLOCKING_CATEGORIES

        assert "body_envelope" in BLOCKING_CATEGORIES

    def test_cli_category_and_dispatcher_list_rule(self):
        assert "body_envelope" in check_cmd.CHECK_CATEGORIES


# ---------------------------------------------------------------------------
# ``kct check`` CLI
# ---------------------------------------------------------------------------


def _board_file(
    tmp_path: Path,
    *,
    ref: str = "C1",
    layer: str = "F.Cu",
    crtyd_layer: str = "F.CrtYd",
    centre: tuple[float, float] = BODY_CENTRE,
    radius: float = AUTHORED_COURTYARD_DIAMETER / 2,
    rotation: float = 0.0,
) -> Path:
    """Minimal board with one footprint carrying a lone circular courtyard."""
    cx, cy = centre
    ex, ey = cx + radius, cy
    content = f"""(kicad_pcb (version 20240108) (generator "test")
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))
  (footprint "TestFP" (layer "{layer}") (at 100 100 {rotation})
    (property "Reference" "{ref}" (at 0 0) (layer "F.SilkS"))
    (fp_circle (center {cx} {cy}) (end {ex} {ey})
      (stroke (width 0.05) (type solid)) (fill none) (layer "{crtyd_layer}"))
  )
)
"""
    path = tmp_path / "board.kicad_pcb"
    path.write_text(content)
    return path


def _write_sidecar(path: Path, *entries: dict) -> Path:
    path.write_text(json.dumps({"version": 1, "envelopes": list(entries)}))
    return path


def _run_cli(*argv: str) -> tuple[int, dict, str]:
    """Drive ``kct check --only body_envelope --format json``; ``(rc, report, stderr)``.

    A hard error (rc 1) prints nothing to stdout, so ``report`` is ``{}``.
    """
    import io
    from contextlib import redirect_stderr, redirect_stdout

    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = check_cmd.main([*argv, "--only", "body_envelope", "--format", "json", "--drc-only"])
    return rc, json.loads(out.getvalue() or "{}"), err.getvalue()


class TestCli:
    def test_auto_discovered_sidecar_reports_shortfall(self, tmp_path: Path):
        board = _board_file(tmp_path)
        _write_sidecar(tmp_path / SIDECAR_FILENAME, _entry())
        rc, data, err = _run_cli(str(board))
        assert "auto-loaded body-envelopes sidecar" in err
        findings = [
            v for v in data["violations"] if v["rule_id"] == BODY_ENVELOPE_SHORTFALL_RULE_ID
        ]
        assert len(findings) == 1
        assert findings[0]["items"] == ["C1"]
        assert findings[0]["severity"] == "error"
        assert findings[0]["actual_value"] == pytest.approx(
            _circle_shortfall(BODY_CENTRE, AUTHORED_COURTYARD_DIAMETER / 2), abs=1e-3
        )
        assert DRAWING in findings[0]["message"]
        assert data["summary"]["errors"] == 1
        assert data["summary"]["passed"] is False
        assert rc == 2
        assert data["coverage"]["body_envelope"]["status"] == "checked"
        assert data["coverage"]["body_envelope"]["blocking"] is True

    def test_explicit_path_wins(self, tmp_path: Path):
        board = _board_file(tmp_path)
        _write_sidecar(
            tmp_path / SIDECAR_FILENAME, _entry("C1", shape="rect")
        )  # would be unverifiable
        explicit = _write_sidecar(tmp_path / "explicit.json", _entry())
        rc, data, _ = _run_cli(str(board), "--body-envelopes", str(explicit))
        assert rc == 2
        assert (
            len([v for v in data["violations"] if v["rule_id"] == BODY_ENVELOPE_SHORTFALL_RULE_ID])
            == 1
        )

    def test_enlarged_courtyard_passes_with_summary(self, tmp_path: Path):
        board = _board_file(tmp_path, radius=ENOUGH_COURTYARD_DIAMETER / 2)
        _write_sidecar(tmp_path / SIDECAR_FILENAME, _entry())
        rc, data, _ = _run_cli(str(board))
        assert rc == 0
        assert data["summary"]["passed"] is True
        assert data["summary"]["errors"] == 0
        assert data["coverage"]["body_envelope"]["status"] == "checked"
        summaries = [v for v in data["violations"] if v["rule_id"] == BODY_ENVELOPE_SUMMARY_RULE_ID]
        assert len(summaries) == 1
        assert "1 declared / 1 evaluated" in summaries[0]["message"]

    def test_no_sidecar_is_skipped_not_checked(self, tmp_path: Path):
        board = _board_file(tmp_path)
        rc, data, _ = _run_cli(str(board))
        assert rc == 0
        assert data["violations"] == []
        assert data["coverage"]["body_envelope"]["status"] == "skipped:no_body_envelopes_declared"

    def test_explicit_malformed_sidecar_is_hard_error(self, tmp_path: Path):
        board = _board_file(tmp_path)
        bad = tmp_path / "bad.json"
        bad.write_text("{not json")
        rc, _, err = _run_cli(str(board), "--body-envelopes", str(bad))
        assert rc == 1
        assert "Error" in err

    def test_explicit_missing_sidecar_is_hard_error(self, tmp_path: Path):
        board = _board_file(tmp_path)
        rc, _, err = _run_cli(str(board), "--body-envelopes", str(tmp_path / "nope.json"))
        assert rc == 1
        assert "not found" in err

    def test_auto_discovered_malformed_sidecar_degrades(self, tmp_path: Path):
        board = _board_file(tmp_path)
        (tmp_path / SIDECAR_FILENAME).write_text("{not json")
        rc, data, err = _run_cli(str(board))
        assert "WARNING: ignoring malformed body-envelopes sidecar" in err
        assert rc == 0
        assert data["violations"] == []
        assert data["coverage"]["body_envelope"]["status"] == "skipped:no_body_envelopes_declared"

    def test_unsupported_shape_is_unknown_coverage(self, tmp_path: Path):
        board = _board_file(tmp_path)
        _write_sidecar(tmp_path / SIDECAR_FILENAME, _entry(shape="rect"))
        rc, data, _ = _run_cli(str(board))
        assert rc == 0
        assert data["summary"]["warnings"] == 1
        cov = data["coverage"]["body_envelope"]
        assert cov["status"].startswith("unknown:body_envelope_unverifiable")
        assert cov["blocking"] is True

    def test_back_side_board_matches_front(self, tmp_path: Path):
        (tmp_path / "front").mkdir()
        front = _board_file(tmp_path / "front", centre=(3.0, 5.0))
        # Flipped storage: B.CrtYd circle at the y-mirrored centre (#8581).
        (tmp_path / "back").mkdir()
        back = _board_file(
            tmp_path / "back",
            layer="B.Cu",
            crtyd_layer="B.CrtYd",
            centre=(3.0, -5.0),
            rotation=90.0,
        )
        _write_sidecar(tmp_path / "front" / SIDECAR_FILENAME, _entry(center_mm=[3.0, 5.0]))
        _write_sidecar(tmp_path / "back" / SIDECAR_FILENAME, _entry(center_mm=[3.0, 5.0]))
        _, front_data, _ = _run_cli(str(front))
        _, back_data, _ = _run_cli(str(back))
        expected = _circle_shortfall(
            (3.0, 5.0), AUTHORED_COURTYARD_DIAMETER / 2, body_centre=(3.0, 5.0)
        )
        for data in (front_data, back_data):
            findings = [
                v for v in data["violations"] if v["rule_id"] == BODY_ENVELOPE_SHORTFALL_RULE_ID
            ]
            assert len(findings) == 1
            assert findings[0]["actual_value"] == pytest.approx(expected, abs=1e-3)
