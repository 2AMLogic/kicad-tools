"""A stepped numbered land and its independently drawn stencil windows."""

import pytest
import yaml
from pydantic import ValidationError

from kicad_tools.spec.schema import SmdLandPattern
from tests.test_preflight import _create_pcb_with_smd_footprints, _run_smd_land_pattern

SOURCE = "Nexperia SOT89 package information, Figure 2 (2024-11-12)"
# The aperture sizes are from the drawing. The local positions and copper
# rectangles are synthetic controls with two distinct stencil gaps.
WINDOWS = [(0, 1.4, 0.6, 1.0), (0, 0, 1.2, 1.2), (0, -1.3, 1.9, 0.85)]
COPPER = [(0, 1.3, 0.7, 1.4), (0, 0, 1.4, 1.4), (0, -1.3, 2.0, 1.4)]
# Two windows that share an edge (Issue #11315): one 1.0 x 2.0 opening on the
# stencil, dimensioned as a pair on the drawing.
ABUTTING = [(0, -0.5, 1.0, 1.0), (0, 0.5, 1.0, 1.0)]


def rect(x, y, width, height):
    return {"x_mm": x, "y_mm": y, "width_mm": width, "height_mm": height}


def pattern():
    return {
        "source": SOURCE,
        "pads": {
            "2": {
                "outline": {"source": SOURCE, "rectangles": [rect(*r) for r in COPPER]},
                "paste": [{**rect(*r), "source": SOURCE} for r in reversed(WINDOWS)],
            }
        },
    }


def board(
    directory,
    *,
    angle=0,
    side="F",
    windows=WINDOWS,
    copper=COPPER,
    paste_number="",
    unsupported=False,
    custom_rects=False,
    lands=(),
):
    pads = []
    for number, layer, shapes in (
        ("2", "Cu", copper),
        (paste_number, "Paste", windows),
        *((number, "Cu", [land]) for number, land in lands),
    ):
        for x, y, width, height in shapes:
            if side == "B":
                y = -y
            pads.append(
                f'(pad "{number}" smd rect (at {x} {y} {angle}) (size {width} {height}) '
                f'(layers "{side}.{layer}"))'
            )
    if custom_rects:
        primitives = []
        for x, y, width, height in copper:
            y = -y if side == "B" else y
            primitives.append(
                f"(gr_rect (start {x - width / 2} {y - height / 2}) (end {x + width / 2} {y + height / 2}) (width 0) (fill yes))"
            )
        pads[: len(copper)] = [
            f'(pad "2" smd custom (at 0 0 {angle}) (size 0.1 0.1) (layers "{side}.Cu") '
            "(options (clearance outline) (anchor rect)) (primitives " + " ".join(primitives) + "))"
        ]
    if unsupported:
        pads[0] = (
            f'(pad "2" smd custom (at 0 0 {angle}) (size 0.1 0.1) (layers "{side}.Cu") '
            "(options (clearance outline) (anchor rect)) "
            "(primitives (gr_arc (start 0 0) (mid 0.5 0.5) (end 1 0) (width 0.1))))"
        )
    return _create_pcb_with_smd_footprints(
        directory,
        [
            {
                "ref": "Q1",
                "value": "BCX53-16",
                "lib_id": "Test:Stepped",
                "layer": f"{side}.Cu",
                "rotation": angle,
                "pads": pads,
            }
        ],
        paste_layers=True,
    )


def run(directory, *, declaration=None, **board_options):
    pcb = board(directory, **board_options)
    spec = {
        "project": {"name": "Stencil"},
        "bom_entries": [
            {"ref": "Q1", "part": "BCX53-16,115", "land_pattern": declaration or pattern()}
        ],
    }
    (directory / "project.kct").write_text(yaml.safe_dump(spec))
    return _run_smd_land_pattern(pcb)


@pytest.mark.parametrize("angle", [0, 90, 180, 270])
@pytest.mark.parametrize("side", ["F", "B"])
def test_three_windows_follow_the_placed_land(tmp_path, angle, side):
    result = run(tmp_path, angle=angle, side=side)
    assert result.status == "OK", result.details
    record = result.data["components"][0]
    assert record["coverage"] == ["copper", "stencil"]
    measured = record["measured"]["paste"][0]
    assert measured["window_count"] == 3
    assert measured["area_mm2"] == pytest.approx(3.655)
    assert record["expected"]["pads"][0]["outline"]["source"] == SOURCE


@pytest.mark.parametrize("paste_number", ["", "2"])
def test_one_merged_window_with_the_same_bounds_fails(tmp_path, paste_number):
    merged = [(0, 0.0875, 1.9, 3.625)]
    result = run(tmp_path, windows=merged, paste_number=paste_number)
    assert result.status == "FAIL", result.details
    record = result.data["components"][0]
    assert record["checks"]["copper"]["status"] == "pass"
    assert record["measured"]["paste"][0]["window_count"] == 1
    assert "window count" in result.details
    assert "area" in result.details


def test_missing_gap_with_equal_count_and_total_area_fails(tmp_path):
    moved = [WINDOWS[0], (0, 0.3, 1.2, 1.2), WINDOWS[2]]
    result = run(tmp_path, windows=moved, paste_number="2")
    assert result.status == "FAIL", result.details
    assert result.data["components"][0]["checks"]["stencil"]["status"] == "fail"


def abutting_declaration():
    declaration = pattern()
    declaration["pads"]["2"]["outline"]["rectangles"] = [rect(0, 0, 1.2, 2.2)]
    declaration["pads"]["2"]["paste"] = [{**rect(*w), "source": SOURCE} for w in ABUTTING]
    return declaration


@pytest.mark.parametrize(("angle", "side"), [(0, "F"), (90, "B"), (37, "B")])
def test_two_abutting_declared_windows_plot_as_one_opening(tmp_path, angle, side):
    result = run(
        tmp_path,
        declaration=abutting_declaration(),
        angle=angle,
        side=side,
        copper=[(0, 0, 1.2, 2.2)],
        windows=ABUTTING,
    )
    assert result.status == "OK", result.details
    measured = result.data["components"][0]["measured"]["paste"][0]
    assert measured["window_count"] == measured["expected_window_count"] == 1
    assert measured["area_mm2"] == pytest.approx(2.0)
    assert measured["missing_area_mm2"] == measured["extra_area_mm2"] == 0


def test_abutting_declaration_fails_when_the_board_keeps_a_gap(tmp_path):
    separated = [(0, -0.55, 1.0, 1.0), (0, 0.55, 1.0, 1.0)]
    result = run(
        tmp_path,
        declaration=abutting_declaration(),
        copper=[(0, 0, 1.2, 2.2)],
        windows=separated,
    )
    assert result.status == "FAIL", result.details
    record = result.data["components"][0]
    assert record["checks"]["stencil"]["status"] == "fail"
    measured = record["measured"]["paste"][0]
    assert measured["window_count"] == 2
    assert measured["expected_window_count"] == 1
    assert "window count 2, expected 1" in result.details


def test_stepped_outline_is_compared_as_a_union(tmp_path):
    # Exactly the same occupied copper, split into a different set of rectangles.
    split = COPPER[:2] + [(-0.5, -1.3, 1, 1.4), (0.5, -1.3, 1, 1.4)]
    assert run(tmp_path, copper=split).status == "OK"
    result = run(tmp_path, copper=[(0, 0, 2, 4)])
    assert result.status == "FAIL"
    assert result.data["components"][0]["checks"]["copper"]["status"] == "fail"


def test_unknown_primitive_has_an_explicit_reason(tmp_path):
    result = run(tmp_path, unsupported=True)
    finding = result.data["components"][0]
    assert finding["checks"]["copper"]["status"] == "unassessed"
    assert "gr_arc" in finding["checks"]["copper"]["reason"]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("outline", {"source": SOURCE, "rectangles": []}),
        ("outline", {"source": " ", "rectangles": [rect(0, 0, 1, 1)]}),
        ("paste", []),
        ("paste", [rect(0, 0, 1, 1)]),
        ("paste", [{**rect(0, 0, 0, 1), "source": SOURCE}]),
    ],
)
def test_new_declarations_require_dimensions_and_sources(field, value):
    data = pattern()
    data["pads"]["2"][field] = value
    with pytest.raises(ValidationError):
        SmdLandPattern.model_validate(data)


@pytest.mark.parametrize(("angle", "side"), [(0, "F"), (90, "B"), (37, "B")])
def test_filled_rectangular_primitives_and_numbered_windows(tmp_path, angle, side):
    result = run(tmp_path, angle=angle, side=side, custom_rects=True, paste_number="2")
    assert result.status == "OK", result.details


def test_hole_in_the_copper_outline_survives_equal_outer_bounds(tmp_path):
    ring = [(0, -1.5, 4, 1), (0, 1.5, 4, 1), (-1.5, 0, 1, 2), (1.5, 0, 1, 2)]
    declaration = pattern()
    pad = declaration["pads"]["2"]
    del pad["paste"]
    pad["outline"]["rectangles"] = [rect(*part) for part in ring]
    correct = run(tmp_path, declaration=declaration, copper=ring, windows=[])
    assert correct.status == "OK"
    assert correct.data["components"][0]["measured"]["pads"][0]["holes"] == 1
    filled = run(tmp_path, declaration=declaration, copper=[(0, 0, 4, 4)], windows=[])
    measurement = filled.data["components"][0]["measured"]["pads"][0]
    assert filled.status == "FAIL"
    assert measurement["holes"] == 0
    assert measurement["extra_area_mm2"] == pytest.approx(4)


def test_explicit_paste_only_windows_keep_their_drawn_sizes(tmp_path):
    run(tmp_path)
    pcb = tmp_path / "board.kicad_pcb"
    pcb.write_text(
        pcb.read_text().replace(
            '(layers "F.Paste"))', '(layers "F.Paste") (solder_paste_margin 0.05))'
        )
    )
    result = _run_smd_land_pattern(pcb)
    assert result.status == "OK", result.details
    assert result.data["components"][0]["measured"]["paste"][0]["area_mm2"] == pytest.approx(3.655)


def test_simple_land_accepts_windows_and_detects_an_outside_or_wrong_shape(tmp_path):
    declaration = pattern()
    p = declaration["pads"]["2"]
    del p["outline"]
    p.update(shape="rect", **rect(0, 0, 3, 5))
    options = {"declaration": declaration, "copper": [(0, 0, 3, 5)], "paste_number": "2"}
    assert run(tmp_path, **options).status == "OK"
    pcb = tmp_path / "board.kicad_pcb"
    pcb.write_text(
        pcb.read_text().replace(
            "smd rect (at 0 0 0) (size 1.2 1.2)", "smd circle (at 0 0 0) (size 1.2 1.2)"
        )
    )
    wrong = _run_smd_land_pattern(pcb)
    assert wrong.status == "FAIL"
    assert "window geometry" in wrong.details
    outside = run(tmp_path, windows=[(3, 1.4, 0.6, 1), *WINDOWS[1:]], **options)
    assert outside.data["components"][0]["checks"]["stencil"]["status"] == "fail"


def test_one_plotted_window_cannot_satisfy_two_target_windows(tmp_path):
    small = 0.00004
    expected = [(x, 0, small, small) for x in (0, 0.0002, 0.01)]
    declaration = pattern()
    declaration["pads"]["2"]["paste"] = [{**rect(*part), "source": SOURCE} for part in expected]
    actual = [(x, 0, small, small) for x in (0, 0.01, 0.0102)]
    result = run(tmp_path, declaration=declaration, windows=actual, paste_number="2")
    measurement = result.data["components"][0]["measured"]["paste"][0]
    assert measurement["window_count"] == measurement["expected_window_count"] == 3
    assert measurement["status"] == "fail"


def test_reordered_windows_produce_the_same_report(tmp_path):
    declaration = pattern()
    original = run(tmp_path, declaration=declaration).to_dict()
    declaration["pads"]["2"]["paste"].reverse()
    assert (
        run(tmp_path, declaration=declaration, windows=list(reversed(WINDOWS))).to_dict()
        == original
    )


@pytest.mark.parametrize(
    ("shape", "width", "height", "margin", "ratio", "expected_shape", "radius"),
    [
        ("rect", 0.7, 1.4, 0.05, 0, "roundrect", 0.05),
        ("rect", 1.4, 0.7, -0.08, 0.1, "roundrect", 0.06),
        ("roundrect", 0.7, 1.4, 0.05, 0, "roundrect", 0.19),
        ("roundrect", 0.7, 1.4, -0.08, 0.1, "roundrect", 0.136),
        ("oval", 0.7, 1.4, 0.05, 0, "oval", None),
        ("circle", 1.0, 1.0, -0.08, 0.1, "circle", None),
    ],
)
def test_generated_stencil_window_matches_native_aperture(
    tmp_path, shape, width, height, margin, ratio, expected_shape, radius
):
    window = {
        **rect(0, 0, width + 2 * (margin + ratio * width), height + 2 * (margin + ratio * height)),
        "shape": expected_shape,
        "source": "Native plot control",
    }
    if radius is not None:
        window["corner_radius_mm"] = radius
    declaration = {
        "source": "Native plot control",
        "pads": {
            "2": {
                **rect(0, 0, width, height),
                "shape": shape,
                "paste": [window],
            }
        },
    }
    run(tmp_path, declaration=declaration, copper=[(0, 0, width, height)], windows=[])
    pcb = tmp_path / "board.kicad_pcb"
    extra = "(roundrect_rratio 0.2)" if shape == "roundrect" else ""
    pcb.write_text(
        pcb.read_text()
        .replace("smd rect", f"smd {shape}")
        .replace(
            '(layers "F.Cu"))',
            f'(layers "F.Cu" "F.Paste") {extra} (solder_paste_margin {margin}) (solder_paste_margin_ratio {ratio}))',
        )
    )
    result = _run_smd_land_pattern(pcb)
    assert result.status == "OK", result.details


@pytest.mark.parametrize("field", ["drawing_limits", "project_limits"])
def test_compound_land_is_checked_against_numbered_limits(field):
    """The compound land's bounding frame (2.0 x 4.0 mm) is what the limits see."""
    extra = {"project_limits_source": "Project note"} if field == "project_limits" else {}
    ok = pattern()
    ok.update(extra, **{field: {"land_width": {"max_mm": 2.1}, "land_length": {"max_mm": 4.1}}})
    SmdLandPattern.model_validate(ok)
    bad = pattern()
    bad.update(extra, **{field: {"land_length": {"max_mm": 3.0}}})
    with pytest.raises(ValidationError, match="land_length"):
        SmdLandPattern.model_validate(bad)


# The compound land's bounding frame is 2.0 x 4.0 mm; these limits contain it.
LIMITS = {"land_width": {"max_mm": 2.1}, "land_length": {"max_mm": 4.1}}


def limited(field="drawing_limits", limits=None):
    declaration = pattern()
    extra = {"project_limits_source": "Project note"} if field == "project_limits" else {}
    declaration.update(extra, **{field: limits or LIMITS})
    return declaration


@pytest.mark.parametrize(
    ("field", "origin"), [("drawing_limits", "drawing"), ("project_limits", "project")]
)
def test_compound_land_limits_are_measured_from_the_placed_artwork(tmp_path, field, origin):
    """Issue #11314: a placed compound land is measured, not reported as unplaced."""
    result = run(tmp_path, declaration=limited(field))
    assert result.status == "OK", result.details
    finding = result.data["components"][0]
    assert finding["status"] == "pass"
    assert finding["checks"]["copper"]["status"] == "pass"
    artwork = finding["checks"]["artwork"]
    assert artwork["status"] == "pass"
    assert [
        (r["feature"], r["origin"], r["value_mm"], r["status"]) for r in artwork["features"]
    ] == [
        ("pad 2 width", origin, 2.0, "pass"),
        ("pad 2 length", origin, 4.0, "pass"),
    ]


@pytest.mark.parametrize(("angle", "side"), [(0, "F"), (90, "B"), (37, "B"), (270, "F")])
def test_placed_compound_frame_is_invariant_to_rotation_and_back_flip(tmp_path, angle, side):
    custom = angle % 90 != 0
    result = run(tmp_path, declaration=limited(), angle=angle, side=side, custom_rects=custom)
    assert result.status == "OK", result.details
    artwork = result.data["components"][0]["checks"]["artwork"]
    assert [(r["feature"], r["value_mm"], r["status"]) for r in artwork["features"]] == [
        ("pad 2 width", 2.0, "pass"),
        ("pad 2 length", 4.0, "pass"),
    ]


def test_a_placed_compound_frame_outside_a_limit_fails_the_limit_check(tmp_path):
    """The limit sees the placed frame (2.4 mm), not the declared one (2.0 mm)."""
    result = run(tmp_path, declaration=limited(), copper=[(0, 0, 2.4, 4.0)])
    assert result.status == "FAIL"
    finding = result.data["components"][0]
    assert finding["checks"]["copper"]["status"] == "fail"
    artwork = finding["checks"]["artwork"]
    assert artwork["status"] == "fail"
    assert [(r["feature"], r["value_mm"], r["status"]) for r in artwork["features"]] == [
        ("pad 2 width", 2.4, "fail"),
        ("pad 2 length", 4.0, "pass"),
    ]
    assert artwork["mismatched_fields"] == ["pad 2 width (artwork, drawing)"]


def test_an_unmeasurable_compound_land_names_its_reason_in_the_limit_checks(tmp_path):
    result = run(tmp_path, declaration=limited(), unsupported=True)
    assert result.status == "WARN"
    finding = result.data["components"][0]
    assert finding["checks"]["copper"]["status"] == "unassessed"
    artwork = finding["checks"]["artwork"]
    assert artwork["status"] == "unassessed"
    assert artwork["reason"] == (
        "land limits cannot be fully measured: "
        "pad 2 custom artwork is unassessed: unsupported primitive 'gr_arc'"
    )
    assert (
        "artwork within declared limits unassessed: land limits cannot be fully measured: pad 2 custom artwork is unassessed"
        in result.details
    )


def test_a_missing_compound_land_is_still_reported_as_not_placed(tmp_path):
    result = run(tmp_path, declaration=limited(), copper=[])
    assert result.status == "FAIL"
    finding = result.data["components"][0]
    assert finding["checks"]["copper"]["missing_pads"] == ["2"]
    artwork = finding["checks"]["artwork"]
    assert artwork["status"] == "unassessed"
    assert artwork["reason"] == "land limits cannot be fully measured: pad 2 is not placed"


def test_a_compound_land_bounds_are_measured_against_its_neighbour(tmp_path):
    """The gap runs from the compound land's placed frame to the next land (0.7 mm)."""
    declaration = pattern()
    declaration["pads"]["1"] = {**rect(2.0, 0, 0.6, 1.0), "shape": "rect"}
    declaration["project_limits"] = {"adjacent_gap": {"min_mm": 0.5, "max_mm": 1.0}}
    declaration["project_limits_source"] = "Project note"
    result = run(tmp_path, declaration=declaration, lands=[("1", (2.0, 0, 0.6, 1.0))])
    assert result.status == "OK", result.details
    artwork = result.data["components"][0]["checks"]["artwork"]
    assert artwork["status"] == "pass"
    assert [
        (r["feature"], r["origin"], r["value_mm"], r["status"]) for r in artwork["features"]
    ] == [("gap 1-2", "project", 0.7, "pass")]
