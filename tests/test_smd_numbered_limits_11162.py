"""Numbered multi-pad SMD lands against drawing limits, project limits and an etch allowance (Issue #11162).

Extends the two-terminal machinery of Issue #11122 to the numbered ``pads``
form: each placed land's shorter and longer extent and the edge-to-edge gap of
every adjacent pair are checked against the manufacturer's ``drawing_limits``
and the project's own ``project_limits`` as separate records, and with a
``fab_edge_allowance_mm`` against the conditional finished copper.  The
reproducible case is the MCP6001T-I/OT (SOT-23-5) control from the issue.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests import test_preflight as base
from tests.test_spec import (
    SOT23_5_ALLOWANCE_SOURCE,
    SOT23_5_DRAWING_LIMITS,
    SOT23_5_PROJECT_LIMITS,
    SOT23_5_PROJECT_SOURCE,
    SOT23_5_SOURCE,
    _sot23_5_pads,
)

MPN = "MCP6001T-I/OT"
# Pin 2 at (-1.40, 0) and pin 3 at (-1.40, 0.95), both 1.10 x 0.53 mm: pitch 0.95, gap 0.42.
LANDS = {number: (target["x_mm"], target["y_mm"]) for number, target in _sot23_5_pads().items()}


def _limits_yaml(limits: dict, indent: str) -> str:
    lines = []
    for name, window in limits.items():
        bounds = ", ".join(f"{bound}: {value}" for bound, value in window.items())
        lines.append(f"{indent}{name}: {{{bounds}}}\n")
    return "".join(lines)


def _yaml(
    *,
    drawing: dict | None = SOT23_5_DRAWING_LIMITS,
    drawing_source: str = SOT23_5_SOURCE,
    project: dict | None = SOT23_5_PROJECT_LIMITS,
    project_source: str = SOT23_5_PROJECT_SOURCE,
    allowance: float | None = None,
    ref: str = "U3",
    pads: dict | None = None,
) -> str:
    """One ``bom_entries`` row declaring the SOT-23-5 lands with optional numbered-form limits."""
    pads = pads if pads is not None else _sot23_5_pads()
    lines = [f"  - ref: {ref}\n", f'    part: "{MPN}"\n', "    land_pattern:\n"]
    lines.append(f'      source: "{drawing_source}"\n')
    lines.append("      pads:\n")
    for number, target in pads.items():
        lines.append(
            f"        {number}:\n"
            f"          shape: {target['shape']}\n"
            f"          x_mm: {target['x_mm']}\n"
            f"          y_mm: {target['y_mm']}\n"
            f"          width_mm: {target['width_mm']}\n"
            f"          height_mm: {target['height_mm']}\n"
        )
    if drawing:
        lines.append("      drawing_limits:\n" + _limits_yaml(drawing, "        "))
    if project:
        lines.append("      project_limits:\n" + _limits_yaml(project, "        "))
        lines.append(f'      project_limits_source: "{project_source}"\n')
    if allowance is not None:
        lines.append(f"      fab_edge_allowance_mm: {allowance}\n")
        lines.append(f'      fab_edge_allowance_source: "{SOT23_5_ALLOWANCE_SOURCE}"\n')
    return "".join(lines)


def _pads(*, rotation: float = 0.0, side: str = "F", **sizes) -> list[str]:
    """The SOT-23-5 copper lands as KiCad stores them for the given placement.

    *sizes* overrides a pin's ``(width, height)``.  On ``B.Cu`` KiCad mirrors
    the local Y; the stored pad angle is board-absolute.
    """
    pads = []
    for number, (x, y) in LANDS.items():
        w, h = sizes.get(number, (1.10, 0.53))
        pads.append(
            base._smd_chip_pad(
                number, x, -y if side == "B" else y, w, h, rotation=rotation, side=side
            )
        )
    return pads


def _run(tmp_path: Path, yaml: str, footprints: list[dict] | None = None):
    pcb = base._create_pcb_with_smd_footprints(
        tmp_path, footprints if footprints is not None else [{"ref": "U3", "pads": _pads()}]
    )
    base._write_lead_spec(tmp_path, yaml)
    return base._run_smd_land_pattern(pcb)


def _feature(check: dict, feature: str, origin: str = "project") -> dict:
    (record,) = [r for r in check["features"] if r["feature"] == feature and r["origin"] == origin]
    return record


def _failing(check: dict) -> list[tuple[str, str, float, str, float, float]]:
    """``(feature, origin, value, bound, limit, margin)`` of every failing record of a check."""
    return [
        (r["feature"], r["origin"], r["value_mm"], r["bound"], r["limit_mm"], r["margin_mm"])
        for r in check["features"]
        if r["status"] == "fail"
    ]


def _one(result) -> dict:
    (finding,) = result.data["components"]
    return finding


class TestNumberedLandPatternLimits:
    """The MCP6001T-I/OT case from Issue #11162, at 0.02 and 0.01 mm per edge and with no allowance."""

    def test_allowance_002_fails_finished_gap_and_width_against_the_project_limits(self, tmp_path):
        """+/-0.02 mm per edge finishes the 0.42 mm gap at 0.38 and the 0.53 mm width at 0.49."""
        result = _run(tmp_path, _yaml(allowance=0.02))

        assert result.status == "FAIL"
        assert result.message == "SMD land pattern mismatch on 1 component(s): U3"
        finding = _one(result)
        assert finding["mode"] == "pads"
        assert finding["status"] == "fail"
        assert {name: check["status"] for name, check in finding["checks"].items()} == {
            "copper": "pass",
            "artwork": "pass",
            "finished": "fail",
        }
        # The nominal pin-by-pin comparison is untouched: the lands match their drawing.
        assert finding["checks"]["copper"]["mismatched_fields"] == []
        # Only the project limits fail; the drawing's 0.35 mm gap and 0.60 mm width still clear.
        assert _failing(finding["checks"]["artwork"]) == []
        assert _failing(finding["checks"]["finished"]) == [
            ("pad 1 width", "project", 0.53, "min", 0.51, -0.02),
            ("pad 2 width", "project", 0.53, "min", 0.51, -0.02),
            ("pad 3 width", "project", 0.53, "min", 0.51, -0.02),
            ("pad 4 width", "project", 0.53, "min", 0.51, -0.02),
            ("pad 5 width", "project", 0.53, "min", 0.51, -0.02),
            ("gap 1-2", "project", 0.42, "min", 0.40, -0.02),
            ("gap 2-3", "project", 0.42, "min", 0.40, -0.02),
        ]
        assert finding["mismatched_fields"] == [
            "pad 1 width (finished, project)",
            "pad 2 width (finished, project)",
            "pad 3 width (finished, project)",
            "pad 4 width (finished, project)",
            "pad 5 width (finished, project)",
            "gap 1-2 (finished, project)",
            "gap 2-3 (finished, project)",
        ]
        assert _feature(finding["checks"]["finished"], "gap 2-3") == {
            "feature": "gap 2-3",
            "status": "fail",
            "value_mm": 0.42,
            "min_mm": 0.38,
            "max_mm": 0.46,
            "bound": "min",
            "limit_mm": 0.40,
            "margin_mm": -0.02,
            "dimension": "adjacent_gap",
            "origin": "project",
            "source": SOT23_5_PROJECT_SOURCE,
        }
        width = _feature(finding["checks"]["finished"], "pad 2 width")
        assert (width["min_mm"], width["margin_mm"], width["limit_mm"]) == (0.49, -0.02, 0.51)
        # The same finished copper is inside the manufacturer's windows.
        drawing_gap = _feature(finding["checks"]["finished"], "gap 2-3", "drawing")
        assert drawing_gap["status"] == "pass"
        assert (drawing_gap["min_mm"], drawing_gap["margin_mm"], drawing_gap["source"]) == (
            0.38,
            0.03,
            SOT23_5_SOURCE,
        )
        finished = finding["checks"]["finished"]
        assert finished["conditional"] is True
        assert finished["edge_allowance_mm"] == 0.02
        assert finished["edge_allowance_source"] == SOT23_5_ALLOWANCE_SOURCE
        assert finding["expected"]["fab_edge_allowance_mm"] == 0.02

        (line,) = result.details.splitlines()[:1]
        assert line.startswith(f"U3 [{MPN}]: fail per '{SOT23_5_SOURCE}'; coverage: copper; ")
        assert "copper pass" in line
        assert (
            "artwork within drawing limits: pass "
            "(worst pad 1 width 0.5300 mm vs <= 0.6000 mm, margin +0.0700 mm)"
        ) in line
        assert (
            "artwork within project limits "
            f"(per '{SOT23_5_PROJECT_SOURCE}'): pass "
            "(worst pad 1 width 0.5300 mm vs >= 0.5100 mm, margin +0.0200 mm)"
        ) in line
        assert (
            f"finished copper (conditional on +/-0.0200 mm per edge per '{SOT23_5_ALLOWANCE_SOURCE}') "
            "within drawing limits: pass"
        ) in line
        assert (
            f"finished copper (conditional on +/-0.0200 mm per edge per '{SOT23_5_ALLOWANCE_SOURCE}') "
            f"within project limits (per '{SOT23_5_PROJECT_SOURCE}'): fail "
            "(pad 1 width 0.4900-0.5700 mm vs >= 0.5100 mm, margin -0.0200 mm; "
            "pad 2 width 0.4900-0.5700 mm vs >= 0.5100 mm, margin -0.0200 mm; "
            "pad 3 width 0.4900-0.5700 mm vs >= 0.5100 mm, margin -0.0200 mm; "
            "pad 4 width 0.4900-0.5700 mm vs >= 0.5100 mm, margin -0.0200 mm; "
            "pad 5 width 0.4900-0.5700 mm vs >= 0.5100 mm, margin -0.0200 mm; "
            "gap 1-2 0.3800-0.4600 mm vs >= 0.4000 mm, margin -0.0200 mm; "
            "gap 2-3 0.3800-0.4600 mm vs >= 0.4000 mm, margin -0.0200 mm)"
        ) in line

    def test_allowance_001_passes_exactly_on_the_project_boundary(self, tmp_path):
        """+/-0.01 mm per edge finishes the gap at 0.40 and the width at 0.51: both limits are inclusive."""
        result = _run(tmp_path, _yaml(allowance=0.01))

        assert result.status == "OK"
        assert (
            result.message
            == "SMD land pattern verified: all 1 SMD component(s) match declared drawings"
        )
        finding = _one(result)
        assert finding["status"] == "pass"
        assert finding["mismatched_fields"] == [] and finding["reason"] is None
        assert {name: check["status"] for name, check in finding["checks"].items()} == {
            "copper": "pass",
            "artwork": "pass",
            "finished": "pass",
        }
        gap = _feature(finding["checks"]["finished"], "gap 2-3")
        assert (gap["min_mm"], gap["limit_mm"], gap["margin_mm"]) == (0.40, 0.40, 0.0)
        width = _feature(finding["checks"]["finished"], "pad 2 width")
        assert (width["min_mm"], width["limit_mm"], width["margin_mm"]) == (0.51, 0.51, 0.0)
        # The same finished copper clears the drawing's 0.35 mm gap by 0.05 mm.
        assert _feature(finding["checks"]["finished"], "gap 2-3", "drawing")["margin_mm"] == 0.05

        (line,) = result.details.splitlines()[:1]
        assert line.startswith(
            f"U3 [{MPN}]: pass per '{SOT23_5_SOURCE}'; coverage: copper; copper pass; "
        )
        assert line.endswith("5 numbered pad(s) match")
        assert "finished copper (conditional on +/-0.0100 mm per edge" in line

    def test_no_allowance_means_no_finished_result(self, tmp_path):
        """Without an allowance there is no finished-copper result to misread as an etch qualification."""
        result = _run(tmp_path, _yaml())

        assert result.status == "OK"
        finding = _one(result)
        assert finding["status"] == "pass"
        assert list(finding["checks"]) == ["copper", "artwork"]
        # Nominal artwork: gap 0.42, width 0.53.
        artwork = finding["checks"]["artwork"]
        assert _feature(artwork, "gap 2-3", "drawing") == {
            "feature": "gap 2-3",
            "status": "pass",
            "value_mm": 0.42,
            "min_mm": 0.42,
            "max_mm": 0.42,
            "bound": "min",
            "limit_mm": 0.35,
            "margin_mm": 0.07,
            "dimension": "adjacent_gap",
            "origin": "drawing",
            "source": SOT23_5_SOURCE,
        }
        assert _feature(artwork, "pad 2 width", "project")["value_mm"] == 0.53
        assert _feature(artwork, "pad 2 width", "project")["margin_mm"] == 0.02
        assert "finished copper" not in result.details
        assert finding["expected"] == {
            "pads": [
                {
                    "pad": number,
                    "shape": "rect",
                    "x_mm": target["x_mm"],
                    "y_mm": target["y_mm"],
                    "width_mm": 1.10,
                    "height_mm": 0.53,
                    "paste": None,
                }
                for number, target in _sot23_5_pads().items()
            ],
            "source": SOT23_5_SOURCE,
            "drawing_limits": SOT23_5_DRAWING_LIMITS,
            "project_limits": SOT23_5_PROJECT_LIMITS,
            "project_limits_source": SOT23_5_PROJECT_SOURCE,
        }


class TestNumberedLandPatternLimitRecords:
    """Origins stay apart, gaps come from the placed copper, and legacy declarations are untouched."""

    def test_a_design_inside_the_drawing_but_outside_the_project_limit_says_which(self, tmp_path):
        """0.60 mm tall lands give a 0.35 mm gap: the drawing's floor, 0.05 mm under the project's."""
        result = _run(
            tmp_path,
            _yaml(),
            footprints=[{"ref": "U3", "pads": _pads(**dict.fromkeys(LANDS, (1.10, 0.60)))}],
        )

        assert result.status == "FAIL"
        finding = _one(result)
        artwork = finding["checks"]["artwork"]
        assert _failing(artwork) == [
            ("gap 1-2", "project", 0.35, "min", 0.40, -0.05),
            ("gap 2-3", "project", 0.35, "min", 0.40, -0.05),
        ]
        # Every drawing-origin record passes; the widths (0.60) sit on the drawing's ceiling.
        assert all(r["status"] == "pass" for r in artwork["features"] if r["origin"] == "drawing")
        assert _feature(artwork, "pad 1 width", "drawing")["margin_mm"] == 0.0
        (line,) = result.details.splitlines()[:1]
        assert (
            "artwork within drawing limits: pass "
            "(worst pad 1 width 0.6000 mm vs <= 0.6000 mm, margin +0.0000 mm)"
        ) in line
        assert (
            f"artwork within project limits (per '{SOT23_5_PROJECT_SOURCE}'): fail "
            "(gap 1-2 0.3500 mm vs >= 0.4000 mm, margin -0.0500 mm; "
            "gap 2-3 0.3500 mm vs >= 0.4000 mm, margin -0.0500 mm)"
        ) in line
        assert "mismatches: " in line
        assert "gap 2-3 (artwork, project)" in finding["mismatched_fields"]

    def test_a_drawing_violation_is_reported_against_the_drawing_not_the_project(self, tmp_path):
        """0.31 mm placed lands sit inside the project window but under the drawing's 0.32 mm floor."""
        result = _run(
            tmp_path,
            _yaml(
                drawing={"land_width": {"min_mm": 0.32, "max_mm": 0.60}},
                project={"land_width": {"min_mm": 0.30, "max_mm": 0.60}},
            ),
            footprints=[{"ref": "U3", "pads": _pads(**dict.fromkeys(LANDS, (1.10, 0.31)))}],
        )

        assert result.status == "FAIL"
        finding = _one(result)
        assert _failing(finding["checks"]["artwork"]) == [
            ("pad 1 width", "drawing", 0.31, "min", 0.32, -0.01),
            ("pad 2 width", "drawing", 0.31, "min", 0.32, -0.01),
            ("pad 3 width", "drawing", 0.31, "min", 0.32, -0.01),
            ("pad 4 width", "drawing", 0.31, "min", 0.32, -0.01),
            ("pad 5 width", "drawing", 0.31, "min", 0.32, -0.01),
        ]
        # The copper nominal mismatches come first; the limit failure names feature, stage and origin.
        assert finding["mismatched_fields"][:1] == ["pad 1 height_mm"]
        assert "pad 1 width (artwork, drawing)" in finding["mismatched_fields"]
        (line,) = result.details.splitlines()[:1]
        assert (
            "artwork within drawing limits: fail "
            "(pad 1 width 0.3100 mm vs >= 0.3200 mm, margin -0.0100 mm; "
        ) in line
        assert (
            f"artwork within project limits (per '{SOT23_5_PROJECT_SOURCE}'): pass "
            "(worst pad 1 width 0.3100 mm vs >= 0.3000 mm, margin +0.0100 mm)"
        ) in line

    def test_only_facing_pairs_are_measured_and_named_by_pad_number(self, tmp_path):
        """Pins 2 and 4 are corner-diagonal: no record; collinear and across-package facing pairs count."""
        finding = _one(_run(tmp_path, _yaml(allowance=0.01)))

        artwork = finding["checks"]["artwork"]
        gaps = [r for r in artwork["features"] if r["dimension"] == "adjacent_gap"]
        assert [(r["feature"], r["value_mm"]) for r in gaps if r["origin"] == "drawing"] == [
            ("gap 1-2", 0.42),
            ("gap 1-5", 1.70),
            ("gap 2-3", 0.42),
            ("gap 3-4", 1.70),
            ("gap 4-5", 1.37),
        ]
        assert all(
            r["feature"] not in {"gap 1-3", "gap 1-4", "gap 2-4", "gap 2-5", "gap 3-5"}
            for r in artwork["features"]
        )
        widths = [r for r in artwork["features"] if r["dimension"] == "land_width"]
        assert [r["feature"] for r in widths if r["origin"] == "project"] == [
            "pad 1 width",
            "pad 2 width",
            "pad 3 width",
            "pad 4 width",
            "pad 5 width",
        ]
        assert all(r["value_mm"] == 0.53 for r in widths)

    @pytest.mark.parametrize(
        ("layer", "rotation"),
        [("F.Cu", 0), ("F.Cu", 90), ("F.Cu", 180), ("F.Cu", 270), ("B.Cu", 0), ("B.Cu", 90)],
    )
    def test_results_are_invariant_to_rotation_and_back_flip(self, tmp_path, layer, rotation):
        """The same lands give identical artwork and finished results on either side at 0-270 deg."""
        side = layer[0]
        result = _run(
            tmp_path,
            _yaml(allowance=0.02, ref="U3") + _yaml(allowance=0.02, ref="U4"),
            footprints=[
                {
                    "ref": "U3",
                    "layer": layer,
                    "rotation": rotation,
                    "pads": _pads(rotation=rotation, side=side),
                },
                {"ref": "U4", "pads": _pads()},
            ],
        )

        by_ref = base._by_reference(result)
        assert by_ref["U3"]["status"] == by_ref["U4"]["status"] == "fail"
        assert by_ref["U3"]["checks"]["copper"]["status"] == "pass"
        assert by_ref["U3"]["checks"]["artwork"] == by_ref["U4"]["checks"]["artwork"]
        assert by_ref["U3"]["checks"]["finished"] == by_ref["U4"]["checks"]["finished"]

    def test_unequal_placed_artwork_is_caught_land_by_land(self, tmp_path):
        """A 0.45 mm pin 2 fails its own width; its wider gaps and the other lands keep their verdicts."""
        result = _run(
            tmp_path,
            _yaml(allowance=0.01),
            footprints=[{"ref": "U3", "pads": _pads(**{"2": (1.10, 0.45)})}],
        )

        assert result.status == "FAIL"
        finding = _one(result)
        assert _failing(finding["checks"]["artwork"]) == [
            ("pad 2 width", "project", 0.45, "min", 0.51, -0.06)
        ]
        # Finished: pin 2 spans 0.43-0.47 mm; both of its gaps open to 0.46 mm and clear 0.40.
        assert _failing(finding["checks"]["finished"]) == [
            ("pad 2 width", "project", 0.45, "min", 0.51, -0.08)
        ]
        assert _feature(finding["checks"]["finished"], "gap 1-2")["margin_mm"] == 0.04
        assert _feature(finding["checks"]["finished"], "gap 2-3")["margin_mm"] == 0.04
        assert _feature(finding["checks"]["finished"], "pad 1 width")["margin_mm"] == 0.0
        (line,) = result.details.splitlines()[:1]
        assert "pad 2: height_mm 0.4500 (dheight_mm -0.0800 mm)" in line
        assert "pad 2 width 0.4300-0.4700 mm vs >= 0.5100 mm, margin -0.0800 mm" in line

    def test_allowance_larger_than_half_the_land_floors_the_finished_span_at_zero(self, tmp_path):
        """+/-0.30 mm per edge erases a 0.53 mm land: it finishes at zero width, never below."""
        finding = _one(_run(tmp_path, _yaml(allowance=0.30)))

        finished = finding["checks"]["finished"]
        width = _feature(finished, "pad 2 width")
        # The span is 0.00-1.13 mm: the drawing's 0.60 mm ceiling is now the worse violation.
        assert (width["min_mm"], width["max_mm"], width["bound"], width["margin_mm"]) == (
            0.0,
            1.13,
            "max",
            -0.53,
        )
        gap = _feature(finished, "gap 2-3")
        assert (gap["min_mm"], gap["max_mm"]) == (0.0, 1.02)

    def test_circle_and_oval_lands_use_bounding_box_extents(self, tmp_path):
        """A 1.0 mm circle and a 1.4 x 0.8 mm oval 3.0 mm apart on centres: widths 1.0/0.8, gap 1.8."""
        pads = {
            "1": {"shape": "circle", "x_mm": -1.5, "y_mm": 0.0, "width_mm": 1.0, "height_mm": 1.0},
            "2": {"shape": "oval", "x_mm": 1.5, "y_mm": 0.0, "width_mm": 1.4, "height_mm": 0.8},
        }
        board_pads = [
            base._smd_chip_pad("1", -1.5, 0.0, 1.0, 1.0, shape="circle"),
            base._smd_chip_pad("2", 1.5, 0.0, 1.4, 0.8, shape="oval"),
        ]
        result = _run(
            tmp_path,
            _yaml(
                drawing={"land_width": {"min_mm": 0.70, "max_mm": 1.10}},
                project={"adjacent_gap": {"min_mm": 1.00, "max_mm": 2.00}},
                pads=pads,
            ),
            footprints=[{"ref": "U3", "pads": board_pads}],
        )

        assert result.status == "OK"
        artwork = _one(result)["checks"]["artwork"]
        assert [(r["feature"], r["origin"], r["value_mm"]) for r in artwork["features"]] == [
            ("pad 1 width", "drawing", 1.0),
            ("pad 2 width", "drawing", 0.8),
            ("gap 1-2", "project", 1.8),
        ]


class TestNumberedLandPatternLimitCoverage:
    """Legacy declarations, lands that cannot be measured, and declarations that conflict."""

    def test_a_numbered_declaration_without_the_new_fields_is_unchanged(self, tmp_path):
        """No limits: the finding carries only the copper check, exactly as before Issue #11162."""
        result = _run(tmp_path, _yaml(drawing=None, project=None))

        assert result.status == "OK"
        finding = _one(result)
        assert finding["status"] == "pass"
        assert finding["coverage"] == ["copper"]
        assert finding["checks"] == {
            "copper": {
                "status": "pass",
                "reason": None,
                "missing_pads": [],
                "extra_pads": [],
                "unassessed_pads": [],
                "mismatched_fields": [],
            }
        }
        assert finding["mismatched_fields"] == [] and finding["reason"] is None
        assert set(finding["expected"]) == {"pads", "source"}
        assert all(base._deviations(p) == (0.0, 0.0, 0.0, 0.0) for p in finding["measured"]["pads"])
        (line,) = result.details.splitlines()[:1]
        assert line == (
            f"U3 [{MPN}]: pass per '{SOT23_5_SOURCE}'; coverage: copper; copper pass; "
            "5 numbered pad(s) match"
        )

    def test_a_missing_land_leaves_the_limit_checks_unassessed(self, tmp_path):
        """Pin 3 not placed: the copper check fails and no gap through it can be measured."""
        pads = [p for p in _pads() if not p.startswith('(pad "3"')]
        footprints = [{"ref": "U3", "pads": pads}]
        result = _run(tmp_path, _yaml(), footprints=footprints)

        assert result.status == "FAIL"
        finding = _one(result)
        assert finding["checks"]["copper"]["status"] == "fail"
        assert finding["checks"]["copper"]["missing_pads"] == ["3"]
        artwork = finding["checks"]["artwork"]
        assert artwork["status"] == "unassessed"
        assert artwork["reason"] == "land limits cannot be fully measured: pad 3 is not placed"
        assert artwork["mismatched_fields"] == []
        # The lands that were measured are still reported.
        assert _feature(artwork, "gap 1-2", "drawing")["status"] == "pass"
        (line,) = result.details.splitlines()[:1]
        assert (
            "artwork within declared limits unassessed: "
            "land limits cannot be fully measured: pad 3 is not placed"
        ) in line

        # A failing evaluated feature is still a failure, whatever could not be measured.
        finding = _one(_run(tmp_path, _yaml(allowance=0.02), footprints=footprints))
        assert finding["checks"]["artwork"]["status"] == "unassessed"
        assert finding["checks"]["finished"]["status"] == "fail"
        assert _failing(finding["checks"]["finished"]) == [
            ("pad 1 width", "project", 0.53, "min", 0.51, -0.02),
            ("pad 2 width", "project", 0.53, "min", 0.51, -0.02),
            ("pad 4 width", "project", 0.53, "min", 0.51, -0.02),
            ("pad 5 width", "project", 0.53, "min", 0.51, -0.02),
            ("gap 1-2", "project", 0.42, "min", 0.40, -0.02),
        ]

    def test_an_unmeasurable_land_leaves_the_limit_checks_unassessed(self, tmp_path):
        """A 45-degree pin 4 has no axis-aligned box; its gaps cannot be measured."""
        pads = [
            p.replace("(at 1.4 0.95)", "(at 1.4 0.95 45)") if p.startswith('(pad "4"') else p
            for p in _pads()
        ]
        assert any(p.startswith('(pad "4" smd rect (at 1.4 0.95 45)') for p in pads)
        result = _run(tmp_path, _yaml(), footprints=[{"ref": "U3", "pads": pads}])

        assert result.status == "WARN"
        finding = _one(result)
        assert finding["status"] == "unassessed"
        assert finding["checks"]["copper"]["status"] == "unassessed"
        artwork = finding["checks"]["artwork"]
        assert artwork["status"] == "unassessed"
        assert artwork["reason"] == (
            "land limits cannot be fully measured: pad 4 is rotated 45.00 deg in the "
            "footprint frame; only 90-degree multiples are assessed"
        )
        assert "copper: pad 4 is rotated" in finding["reason"]
        assert (
            "artwork within declared limits unassessed: land limits cannot be fully measured: "
            "pad 4 is rotated 45.00 deg"
        ) in result.details

    def test_duplicated_pad_numbers_leave_the_limit_checks_unassessed(self, tmp_path):
        result = _run(
            tmp_path,
            _yaml(allowance=0.02),
            footprints=[
                {"ref": "U3", "pads": _pads() + [base._smd_chip_pad("2", 5.0, 5.0, 1.10, 0.53)]}
            ],
        )

        assert result.status == "WARN"
        finding = _one(result)
        assert finding["status"] == "unassessed"
        assert list(finding["checks"]) == ["copper", "artwork", "finished"]
        assert finding["checks"]["artwork"]["status"] == "unassessed"
        assert finding["checks"]["artwork"]["reason"].startswith(
            "land limits cannot be measured: copper SMD pad number(s) 2 occur"
        )

    def test_a_single_land_reports_no_gap_and_says_so(self, tmp_path):
        """One land with an ``adjacent_gap`` limit has no pair to measure: unassessed, not a silent pass."""
        x, y = LANDS["1"]
        single = [base._smd_chip_pad("1", x, y, 1.10, 0.53)]
        pads = {"1": _sot23_5_pads()["1"]}
        result = _run(
            tmp_path,
            _yaml(
                drawing={"land_width": {"min_mm": 0.30, "max_mm": 0.60}},
                project={"adjacent_gap": {"min_mm": 0.35, "max_mm": 2.0}},
                pads=pads,
            ),
            footprints=[{"ref": "U3", "pads": single}],
        )

        assert result.status == "WARN"
        finding = _one(result)
        assert finding["checks"]["copper"]["status"] == "pass"
        artwork = finding["checks"]["artwork"]
        assert artwork["status"] == "unassessed"
        assert artwork["reason"] == (
            "land limits cannot be fully measured: adjacent_gap is declared but no two lands "
            "face each other"
        )
        # The land's own width was still evaluated.
        assert [r["feature"] for r in artwork["features"]] == ["pad 1 width"]
        assert artwork["features"][0]["status"] == "pass"

        # With only the width limited there is nothing left unmeasured.
        result = _run(
            tmp_path,
            _yaml(
                drawing={"land_width": {"min_mm": 0.30, "max_mm": 0.60}}, project=None, pads=pads
            ),
            footprints=[{"ref": "U3", "pads": single}],
        )
        finding = _one(result)
        assert finding["status"] == "pass"
        assert finding["checks"]["artwork"]["status"] == "pass"
        assert "finished" not in finding["checks"]

    @pytest.mark.parametrize("which", ["project", "drawing"])
    def test_a_different_limit_block_for_the_same_mpn_is_a_conflicting_declaration(
        self, tmp_path, which
    ):
        """Two rows that differ only in one limit block do not describe one pattern for their MPN."""
        other = dict(SOT23_5_PROJECT_LIMITS if which == "project" else SOT23_5_DRAWING_LIMITS)
        other["adjacent_gap"] = {"min_mm": 0.36, "max_mm": 2.0}
        result = _run(
            tmp_path,
            _yaml(ref="U3")
            + _yaml(ref="U4", **{which: other})
            + f'  - ref: U5\n    part: "{MPN}"\n',
            footprints=[
                {"ref": "U3", "pads": _pads()},
                {"ref": "U4", "pads": _pads()},
                {"ref": "U5", "pads": _pads()},
            ],
        )

        assert result.status == "WARN"
        by_ref = base._by_reference(result)
        assert by_ref["U3"]["status"] == "pass" and by_ref["U4"]["status"] == "pass"
        assert by_ref["U5"]["status"] == "unassessed"
        assert by_ref["U5"]["reason"].startswith(
            f"conflicting SMD land-pattern declarations for MPN {MPN}"
        )


class TestNumberedLandPatternEdgeBudget:
    """The derived per-edge budget on numbered lands: origins, unmeasured lands and the board aggregate (Issue #11274)."""

    # The SOT-23-5 control's tightest margins are all 0.020 mm on the project block:
    # widths 0.53 vs >= 0.51 and the 0.42 mm gaps vs >= 0.40, i.e. 0.010 mm per edge.
    _CONTROL_BUDGET = {
        "basis": "derived_design_budget",
        "status": "pass",
        "max_edge_allowance_mm": 0.01,
        "limiting": [
            {"feature": f"pad {n} width", "bound": "min", "limit_mm": 0.51, "origin": "project"}
            for n in "12345"
        ]
        + [
            {"feature": "gap 1-2", "bound": "min", "limit_mm": 0.40, "origin": "project"},
            {"feature": "gap 2-3", "bound": "min", "limit_mm": 0.40, "origin": "project"},
        ],
        "failed": [],
        "reason": None,
    }

    def test_limiting_entries_carry_their_origin_when_a_drawing_max_and_a_project_min_tie(
        self, tmp_path
    ):
        """A 0.55 mm drawing ceiling and the 0.51 mm project floor both leave 0.020 mm on the 0.53 mm lands."""
        result = _run(
            tmp_path,
            _yaml(
                drawing={
                    "land_width": {"max_mm": 0.55},
                    "adjacent_gap": {"min_mm": 0.35},
                },
                project={
                    "land_width": {"min_mm": 0.51},
                    "adjacent_gap": {"min_mm": 0.40},
                },
            ),
        )

        assert result.status == "OK"
        finding = _one(result)
        assert finding["edge_budget"] == {
            "basis": "derived_design_budget",
            "status": "pass",
            "max_edge_allowance_mm": 0.01,
            "limiting": [
                {"feature": f"pad {n} width", "bound": "max", "limit_mm": 0.55, "origin": "drawing"}
                for n in "12345"
            ]
            + self._CONTROL_BUDGET["limiting"],
            "failed": [],
            "reason": None,
        }
        assert result.data["edge_budget"] == {
            "basis": "derived_design_budget",
            "max_edge_allowance_mm": 0.01,
            "limiting_references": ["U3"],
            "failed_references": [],
            "unassessed_references": [],
        }
        (line,) = result.details.splitlines()[:1]
        assert (
            "; edge budget: <= 0.010000 mm per edge (derived design budget, not a fabricator "
            "capability) limited by pad 1 width <= 0.5500 mm (drawing), pad 2 width <= 0.5500 mm "
            "(drawing), pad 3 width <= 0.5500 mm (drawing), pad 4 width <= 0.5500 mm (drawing), "
            "pad 5 width <= 0.5500 mm (drawing), pad 1 width >= 0.5100 mm (project), "
            "pad 2 width >= 0.5100 mm (project), pad 3 width >= 0.5100 mm (project), "
            "pad 4 width >= 0.5100 mm (project), pad 5 width >= 0.5100 mm (project), "
            "gap 1-2 >= 0.4000 mm (project), gap 2-3 >= 0.4000 mm (project); "
            "artwork within drawing limits: pass "
            "(worst pad 1 width 0.5300 mm vs <= 0.5500 mm, margin +0.0200 mm); "
        ) in line
        assert line.endswith("5 numbered pad(s) match")

    @pytest.mark.parametrize("allowance", [None, 0.01, 0.02])
    def test_edge_budget_is_independent_of_a_declared_allowance(self, tmp_path, allowance):
        """0.01 mm per edge finishes exactly on the project minima and 0.02 mm breaches them; the budget is fixed."""
        result = _run(tmp_path, _yaml(allowance=allowance))

        finding = _one(result)
        assert finding["edge_budget"] == self._CONTROL_BUDGET
        if allowance is None:
            assert "finished" not in finding["checks"]
        else:
            assert finding["checks"]["finished"]["status"] == (
                "pass" if allowance == 0.01 else "fail"
            )
        # The proposed tolerance exceeding the budget fails the finding, never the budget itself.
        assert result.data["edge_budget"]["max_edge_allowance_mm"] == 0.01
        assert result.data["edge_budget"]["limiting_references"] == ["U3"]

    def test_an_unmeasurable_land_leaves_the_budget_unassessed_with_the_artwork_reason(
        self, tmp_path
    ):
        """A 45-degree pin 4 has no box: the budget is never derived from the four lands that were measured."""
        pads = [
            p.replace("(at 1.4 0.95)", "(at 1.4 0.95 45)") if p.startswith('(pad "4"') else p
            for p in _pads()
        ]
        result = _run(tmp_path, _yaml(), footprints=[{"ref": "U3", "pads": pads}])

        assert result.status == "WARN"
        finding = _one(result)
        artwork = finding["checks"]["artwork"]
        assert artwork["status"] == "unassessed"
        assert finding["edge_budget"] == {
            "basis": "derived_design_budget",
            "status": "unassessed",
            "max_edge_allowance_mm": None,
            "limiting": [],
            "failed": [],
            "reason": artwork["reason"],
        }
        assert finding["edge_budget"]["reason"] == (
            "land limits cannot be fully measured: pad 4 is rotated 45.00 deg in the "
            "footprint frame; only 90-degree multiples are assessed"
        )
        assert result.data["edge_budget"] == {
            "basis": "derived_design_budget",
            "max_edge_allowance_mm": None,
            "limiting_references": [],
            "failed_references": [],
            "unassessed_references": ["U3"],
        }
        assert (
            "edge budget unassessed: land limits cannot be fully measured: "
            "pad 4 is rotated 45.00 deg"
        ) in result.details

    def test_a_declared_gap_with_no_facing_lands_leaves_the_budget_unassessed(self, tmp_path):
        """One land under an ``adjacent_gap`` limit has nothing to measure; with only a width limit it has."""
        x, y = LANDS["1"]
        single = [base._smd_chip_pad("1", x, y, 1.10, 0.53)]
        pads = {"1": _sot23_5_pads()["1"]}
        result = _run(
            tmp_path,
            _yaml(
                drawing={"land_width": {"min_mm": 0.30, "max_mm": 0.60}},
                project={"adjacent_gap": {"min_mm": 0.35, "max_mm": 2.0}},
                pads=pads,
            ),
            footprints=[{"ref": "U3", "pads": single}],
        )

        finding = _one(result)
        assert finding["edge_budget"]["status"] == "unassessed"
        assert finding["edge_budget"]["max_edge_allowance_mm"] is None
        assert finding["edge_budget"]["reason"] == (
            "land limits cannot be fully measured: adjacent_gap is declared but no two lands "
            "face each other"
        )
        assert result.data["edge_budget"] == {
            "basis": "derived_design_budget",
            "max_edge_allowance_mm": None,
            "limiting_references": [],
            "failed_references": [],
            "unassessed_references": ["U3"],
        }

        # 0.53 mm under the 0.60 mm drawing ceiling: 0.070 mm, i.e. 0.035 mm per edge.
        result = _run(
            tmp_path,
            _yaml(
                drawing={"land_width": {"min_mm": 0.30, "max_mm": 0.60}}, project=None, pads=pads
            ),
            footprints=[{"ref": "U3", "pads": single}],
        )
        finding = _one(result)
        assert finding["status"] == "pass"
        assert finding["edge_budget"] == {
            "basis": "derived_design_budget",
            "status": "pass",
            "max_edge_allowance_mm": 0.035,
            "limiting": [
                {"feature": "pad 1 width", "bound": "max", "limit_mm": 0.60, "origin": "drawing"}
            ],
            "failed": [],
            "reason": None,
        }
        assert result.data["edge_budget"]["max_edge_allowance_mm"] == 0.035

    def test_an_out_of_window_land_fails_the_budget_and_names_each_feature_with_its_origin(
        self, tmp_path
    ):
        """0.31 mm lands miss the drawing's 0.32 mm floor while clearing the project's 0.30 mm one."""
        result = _run(
            tmp_path,
            _yaml(
                drawing={"land_width": {"min_mm": 0.32, "max_mm": 0.60}},
                project={"land_width": {"min_mm": 0.30, "max_mm": 0.60}},
            ),
            footprints=[{"ref": "U3", "pads": _pads(**dict.fromkeys(LANDS, (1.10, 0.31)))}],
        )

        assert result.status == "FAIL"
        finding = _one(result)
        assert finding["edge_budget"] == {
            "basis": "derived_design_budget",
            "status": "fail",
            "max_edge_allowance_mm": None,
            "limiting": [],
            "failed": [
                {"feature": f"pad {n} width", "bound": "min", "limit_mm": 0.32, "origin": "drawing"}
                for n in "12345"
            ],
            "reason": (
                "nominal artwork lies outside its declared limits: pad 1 width, pad 2 width, "
                "pad 3 width, pad 4 width, pad 5 width"
            ),
        }
        assert result.data["edge_budget"] == {
            "basis": "derived_design_budget",
            "max_edge_allowance_mm": None,
            "limiting_references": [],
            "failed_references": ["U3"],
            "unassessed_references": [],
        }
        assert (
            "edge budget: none (nominal artwork outside its declared limits: "
            "pad 1 width >= 0.3200 mm (drawing), pad 2 width >= 0.3200 mm (drawing), "
            "pad 3 width >= 0.3200 mm (drawing), pad 4 width >= 0.3200 mm (drawing), "
            "pad 5 width >= 0.3200 mm (drawing))"
        ) in result.details

    def test_board_budget_takes_the_tightest_placement_and_names_it(self, tmp_path):
        """U5's 0.52 mm lands clear the project floor by 0.010 mm: half the budget of U3 and U4."""
        result = _run(
            tmp_path,
            _yaml(ref="U3") + _yaml(ref="U4") + _yaml(ref="U5"),
            footprints=[
                {"ref": "U3", "pads": _pads()},
                {"ref": "U4", "pads": _pads()},
                {"ref": "U5", "pads": _pads(**dict.fromkeys(LANDS, (1.10, 0.52)))},
            ],
        )

        by_ref = base._by_reference(result)
        assert by_ref["U3"]["edge_budget"] == self._CONTROL_BUDGET
        assert by_ref["U4"]["edge_budget"] == self._CONTROL_BUDGET
        assert by_ref["U5"]["edge_budget"]["max_edge_allowance_mm"] == 0.005
        assert by_ref["U5"]["edge_budget"]["limiting"] == [
            {"feature": f"pad {n} width", "bound": "min", "limit_mm": 0.51, "origin": "project"}
            for n in "12345"
        ]
        assert result.data["edge_budget"] == {
            "basis": "derived_design_budget",
            "max_edge_allowance_mm": 0.005,
            "limiting_references": ["U5"],
            "failed_references": [],
            "unassessed_references": [],
        }

    def test_a_published_numbered_budget_passes_the_finished_check_when_supplied_back(
        self, tmp_path
    ):
        """A 0.540155 mm ceiling on 0.53 mm lands is 0.0050775 mm per edge: published as 0.005077, never 0.005078."""
        drawing = {"land_width": {"max_mm": 0.540155}}
        (tmp_path / "derive").mkdir()
        result = _run(tmp_path / "derive", _yaml(drawing=drawing, project=None))

        assert result.status == "OK"
        site = _one(result)["edge_budget"]["max_edge_allowance_mm"]
        board = result.data["edge_budget"]["max_edge_allowance_mm"]
        assert site == board == 0.005077
        assert "edge budget: <= 0.005077 mm per edge" in result.details.splitlines()[0]

        for name, allowance, status in (("copied", site, "pass"), ("beyond", 0.005078, "fail")):
            (tmp_path / name).mkdir()
            supplied = _run(
                tmp_path / name, _yaml(drawing=drawing, project=None, allowance=allowance)
            )
            assert _one(supplied)["checks"]["finished"]["status"] == status, name
            assert _one(supplied)["edge_budget"] == _one(result)["edge_budget"]

    def test_a_declaration_without_limits_emits_no_edge_budget(self, tmp_path):
        result = _run(tmp_path, _yaml(drawing=None, project=None))

        finding = _one(result)
        assert "edge_budget" not in finding
        assert "edge_budget" not in result.data
        assert "edge budget" not in result.details


@pytest.mark.parametrize("allowance,project_margin", [(0.01, 0.0), (0.02, -0.02)])
def test_numbered_lands_use_only_the_sourced_bounds(tmp_path, allowance, project_margin):
    drawing = {
        "land_width": {"max_mm": 0.60},
        "land_length": {"max_mm": 1.10},
        "adjacent_gap": {"min_mm": 0.35},
    }
    project = {"land_width": {"min_mm": 0.51}, "adjacent_gap": {"min_mm": 0.40}}
    source = "Microchip drawing C04-2091-OT Rev F, page 26"
    spec = _yaml(drawing=drawing, drawing_source=source, project=project, allowance=allowance)
    finding = _one(_run(tmp_path, spec))
    assert finding["expected"]["drawing_limits"] == drawing
    assert finding["expected"]["project_limits"] == project
    assert finding["checks"]["artwork"]["status"] == "pass"
    finished = finding["checks"]["finished"]
    width = _feature(finished, "pad 2 width", "drawing")
    assert (width["bound"], width["limit_mm"], width["source"]) == ("max", 0.60, source)
    assert _feature(finished, "pad 2 length", "drawing")["margin_mm"] == -2 * allowance
    for name in ("pad 2 width", "gap 2-3"):
        bound = _feature(finished, name, "project")
        assert (bound["bound"], bound["margin_mm"], bound["source"]) == (
            "min",
            project_margin,
            SOT23_5_PROJECT_SOURCE,
        )


def test_only_exposed_facing_edges_are_adjacent(tmp_path):
    pads = {number: pad for number, pad in _sot23_5_pads().items() if number in ("1", "2", "3")}
    limits = {"adjacent_gap": {"min_mm": 0.40, "max_mm": 0.45}}
    spec = _yaml(pads=pads, drawing=None, project=limits)
    finding = _one(_run(tmp_path, spec, [{"ref": "U3", "pads": _pads()[:3]}]))
    assert [(r["feature"], r["value_mm"]) for r in finding["checks"]["artwork"]["features"]] == [
        ("gap 1-2", 0.42),
        ("gap 2-3", 0.42),
    ]
    # Removing the middle land from both the spec and the copper exposes the outer pair.
    pads.pop("2")
    widened = _yaml(pads=pads, drawing=None, project={"adjacent_gap": {"min_mm": 0.40}})
    finding = _one(_run(tmp_path, widened, [{"ref": "U3", "pads": [_pads()[0], _pads()[2]]}]))
    assert _feature(finding["checks"]["artwork"], "gap 1-3")["value_mm"] == 1.37
