"""Issue #12171: one rotated-rectangle calculation, and stitch turns each
same-net pad box by the pad's own angle.

``kct stitch --avoid-pad-overlap`` sized every same-net SMD pad box from the
FOOTPRINT angle.  KiCad stores a pad's ``(at x y ANGLE)`` board-absolute
(issue #3902), so a 0.4 x 1.6 mm pad written at 90 degrees in a 0-degree
footprint was modelled lying the wrong way: the filter missed a 0.2 mm drill
sitting entirely inside it, stitch exited 0, and ``kct check --mfr jlcpcb``
then reported ``via_in_pad`` on the saved board.

The calculation existed in three copies (clearance checker, zone fill,
stitch).  It now lives in :func:`kicad_tools.core.geometry.rotated_rect_bbox_dims`.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from types import SimpleNamespace

import pytest

from kicad_tools.cli.stitch_cmd import (
    _rotated_rect_half_extents,
    find_all_pad_bboxes,
    find_smd_pad_bboxes_on_nets,
    find_smd_pad_bboxes_with_layer_on_nets,
    main,
    run_stitch,
)
from kicad_tools.core.geometry import CARDINAL_ROTATION_TOLERANCE_DEG, rotated_rect_bbox_dims
from kicad_tools.core.sexp_file import load_pcb
from kicad_tools.schema.pcb import PCB
from kicad_tools.stitching import _snapshot
from kicad_tools.validate import DRCChecker
from kicad_tools.validate.rules.clearance import _transform_pad_dimensions
from kicad_tools.validate.rules.via_pad_geometry import pad_absolute_bbox
from kicad_tools.zones import fill_clearance

from .test_stitch_cmd import PAD_OVERLAP_TEST_PCB

SIZES = [(0.4, 1.6), (1.6, 0.4), (0.25, 0.25), (1.27, 0.61)]


# ---------------------------------------------------------------------------
# The shared calculation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("angle", [0, 180, 360, -180, 720, 0.0005, 180 - 0.0005, 1e-9])
def test_flat_cardinal_angles_keep_the_dimensions_exactly(angle: float) -> None:
    assert rotated_rect_bbox_dims(0.4, 1.6, angle) == (0.4, 1.6)


@pytest.mark.parametrize("angle", [90, 270, -90, -270, 450, 90.0005, 270 - 0.0005])
def test_upright_cardinal_angles_swap_the_dimensions_exactly(angle: float) -> None:
    assert rotated_rect_bbox_dims(0.4, 1.6, angle) == (1.6, 0.4)


def test_cardinal_tolerance_is_a_thousandth_of_a_degree() -> None:
    assert CARDINAL_ROTATION_TOLERANCE_DEG == 0.001
    # Just outside the tolerance the box is computed, and is strictly larger
    # than the rectangle on its short side.
    rad = math.radians(0.002)
    box_w, box_h = rotated_rect_bbox_dims(0.4, 1.6, 0.002)
    assert box_w > 0.4
    assert box_w == pytest.approx(0.4 * math.cos(rad) + 1.6 * math.sin(rad), abs=1e-12)
    assert box_h == pytest.approx(0.4 * math.sin(rad) + 1.6 * math.cos(rad), abs=1e-12)


def test_non_cardinal_angle_gives_the_enclosing_box() -> None:
    box_w, box_h = rotated_rect_bbox_dims(0.4, 1.6, 45)
    assert box_w == pytest.approx(2.0 / math.sqrt(2))
    assert box_h == pytest.approx(2.0 / math.sqrt(2))
    box_w, box_h = rotated_rect_bbox_dims(2.0, 1.0, 30)
    assert box_w == pytest.approx(2.0 * math.cos(math.radians(30)) + 0.5)
    assert box_h == pytest.approx(1.0 + 1.0 * math.cos(math.radians(30)))


@pytest.mark.parametrize("angle", [-301.25, -45, 12.5, 33.3, 123.456, 200.5, 359.9995, 700.1])
@pytest.mark.parametrize(("width", "height"), SIZES)
def test_box_is_the_tight_bound_of_the_turned_corners(
    angle: float, width: float, height: float
) -> None:
    rad = math.radians(angle)
    corners = [
        (sx * width / 2 * math.cos(rad) - sy * height / 2 * math.sin(rad),
         sx * width / 2 * math.sin(rad) + sy * height / 2 * math.cos(rad))
        for sx in (-1, 1)
        for sy in (-1, 1)
    ]  # fmt: skip
    box_w, box_h = rotated_rect_bbox_dims(width, height, angle)
    assert box_w == pytest.approx(2 * max(x for x, _ in corners), abs=1e-12)
    assert box_h == pytest.approx(2 * max(y for _, y in corners), abs=1e-12)


def _previous_dims(
    width: float, height: float, angle: float, *, reduce_first: bool
) -> tuple[float, float]:
    """The calculation as each caller carried it before it was shared.

    The three copies agreed except for the angle handed to the trigonometry:
    the checker and the zone fill reduced it to [0, 360) first, stitch did
    not.  That changes the last bits of a negative angle's result, so each
    caller keeps its own reduction.
    """
    rot = angle % 360
    if abs(rot - 90) < 0.001 or abs(rot - 270) < 0.001:
        return height, width
    if abs(rot) < 0.001 or abs(rot - 180) < 0.001:
        return width, height
    rad = math.radians(rot if reduce_first else angle)
    cos_a = abs(math.cos(rad))
    sin_a = abs(math.sin(rad))
    return width * cos_a + height * sin_a, width * sin_a + height * cos_a


def _sweep() -> list[float]:
    angles = [step / 2 for step in range(-1440, 1441)]  # two turns each way
    for cardinal in (-360, -270, -180, -90, 0, 90, 180, 270, 360):
        for delta in (0.0005, 0.000999, 0.001, 0.001001, 0.002):
            angles += [cardinal + delta, cardinal - delta]
    return angles + [-123.456, -33.3, 33.3, 123.456, 401.7, 1e-9, -1e-9]


SWEEP = _sweep()


def test_checker_dimensions_are_bitwise_unchanged() -> None:
    footprint = SimpleNamespace(rotation=17.0)  # must be ignored: pad angle is absolute
    for angle in SWEEP:
        for width, height in SIZES:
            pad = SimpleNamespace(size=(width, height), rotation=angle)
            assert _transform_pad_dimensions(pad, footprint) == _previous_dims(
                width, height, angle, reduce_first=True
            ), angle


def test_checker_keeps_the_footprint_fallback_for_legacy_pad_objects() -> None:
    legacy = SimpleNamespace(size=(0.4, 1.6))  # no ``rotation`` attribute
    assert _transform_pad_dimensions(legacy, SimpleNamespace(rotation=90.0)) == (1.6, 0.4)
    assert _transform_pad_dimensions(legacy, SimpleNamespace(rotation=0.0)) == (0.4, 1.6)
    for angle in SWEEP[::37]:
        assert _transform_pad_dimensions(legacy, SimpleNamespace(rotation=angle)) == _previous_dims(
            0.4, 1.6, angle, reduce_first=True
        )


def test_stitch_half_extents_are_bitwise_unchanged() -> None:
    for angle in SWEEP:
        for width, height in SIZES:
            full_w, full_h = _previous_dims(width, height, angle, reduce_first=False)
            assert _rotated_rect_half_extents(width, height, angle) == (full_w / 2, full_h / 2), (
                angle
            )


ANGLE_BOARD_HEAD = """(kicad_pcb
  (version 20240108)
  (generator "test")
  (generator_version "8.0")
  (general (thickness 1.6))
  (paper "A4")
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
  (net 0 "")
  (net 1 "GND")
"""


def _angle_board(fp_at: str, pads: list[str]) -> str:
    rows = "\n".join(
        f'    (pad "{index + 1}" smd {pad} (net 1 "GND"))' for index, pad in enumerate(pads)
    )
    return (
        f'{ANGLE_BOARD_HEAD}  (footprint "T:T" (layer "F.Cu") (uuid "fp") {fp_at}\n{rows}\n  )\n)\n'
    )


def _load(tmp_path: Path, text: str, name: str = "board.kicad_pcb") -> Path:
    path = tmp_path / name
    path.write_text(text)
    return path


def test_zone_fill_pad_boxes_are_bitwise_unchanged(tmp_path: Path) -> None:
    import shapely

    angles = SWEEP[::23]
    pads = [
        f'rect (at {index} 0 {angle!r}) (size 0.4 1.6) (layers "F.Cu")'
        for index, angle in enumerate(angles)
    ]
    doc = load_pcb(_load(tmp_path, _angle_board("(at 100 100)", pads)))
    obstacles = fill_clearance._collect_obstacles(
        doc, shapely, fill_clearance._build_net_name_map(doc)
    )
    assert len(obstacles) == len(angles)
    for index, (angle, obstacle) in enumerate(zip(angles, obstacles, strict=True)):
        box_w, box_h = _previous_dims(0.4, 1.6, angle % 360.0, reduce_first=True)
        x, y = 100.0 + index, 100.0
        assert obstacle.shape.bounds == (
            x - box_w / 2.0,
            y - box_h / 2.0,
            x + box_w / 2.0,
            y + box_h / 2.0,
        ), angle


def test_checker_and_zone_fill_agree_when_the_angle_reduces_to_a_full_turn() -> None:
    """``-1e-15 % 360`` is exactly 360.0.

    The zone fill already read that as 0 degrees; the checker's copy sent it
    through ``sin(2 pi)`` and grew the box by a few units in the last place.
    Sharing the calculation gives both the exact rectangle -- the one input
    where the checker's dimensions are not bitwise what they were.
    """
    pad = SimpleNamespace(size=(0.4, 1.6), rotation=-1e-15)
    assert -1e-15 % 360 == 360.0
    assert _transform_pad_dimensions(pad, SimpleNamespace(rotation=0.0)) == (0.4, 1.6)
    assert rotated_rect_bbox_dims(0.4, 1.6, -1e-15 % 360.0) == (0.4, 1.6)


# ---------------------------------------------------------------------------
# The same-net scan: the pad's own angle turns the box
# ---------------------------------------------------------------------------

_FP_AT = "(at 110 110)\n"
_PAD2 = "(at 1.0 0) (size 0.6 0.6)"
#: U1.2's copper on the issue board: 1.6 mm along X, 0.4 mm along Y.
_ISSUE_BOX = (110.6, 109.8, 112.2, 110.2)


def _board(pad2: str, fp_at: str = "(at 110 110)") -> str:
    assert PAD_OVERLAP_TEST_PCB.count(_FP_AT) == 1
    assert PAD_OVERLAP_TEST_PCB.count(_PAD2) == 1
    return PAD_OVERLAP_TEST_PCB.replace(_FP_AT, fp_at + "\n").replace(_PAD2, pad2)


#: Three ways to write the same copper, then the size swapped.
ISSUE_PAD = "(at 1.4 0 90) (size 0.4 1.6)"
SAME_COPPER_AT_ZERO = "(at 1.4 0) (size 1.6 0.4)"
OMITTED_ANGLE = ("(at 0 1.4) (size 1.6 0.4)", "(at 110 110 90)")
SWAPPED_SIZE = "(at 1.4 0 90) (size 1.6 0.4)"


def _pad2_box(tmp_path: Path, pad2: str, fp_at: str = "(at 110 110)") -> tuple[float, ...]:
    sexp = load_pcb(_load(tmp_path, _board(pad2, fp_at)))
    boxes = [box[1:] for box in find_smd_pad_bboxes_on_nets(sexp, {1})]
    assert boxes[0] == pytest.approx((109.7, 109.7, 110.3, 110.3))  # U1.1, untouched
    return boxes[1]


def test_pad_written_at_90_degrees_lies_along_x(tmp_path: Path) -> None:
    assert _pad2_box(tmp_path, ISSUE_PAD) == pytest.approx(_ISSUE_BOX)


def test_same_copper_written_at_zero_degrees_gives_the_same_box(tmp_path: Path) -> None:
    assert _pad2_box(tmp_path, SAME_COPPER_AT_ZERO) == pytest.approx(_ISSUE_BOX)


def test_swapped_size_at_90_degrees_stands_along_y(tmp_path: Path) -> None:
    assert _pad2_box(tmp_path, SWAPPED_SIZE) == pytest.approx((111.2, 109.2, 111.6, 110.8))


def test_omitted_pad_angle_is_zero_even_in_a_rotated_footprint(tmp_path: Path) -> None:
    """The footprint's 90 degrees moves the pad centre, not its copper."""
    pad2, fp_at = OMITTED_ANGLE
    assert _pad2_box(tmp_path, pad2, fp_at) == pytest.approx(_ISSUE_BOX)


FP_ANGLES = [0, 90, 180, 270, -90, 45, 33.3, -200.5]
PAD_ANGLES = [None, 0, 90, 180, 270, -90, 45, -45, 30, 123.456]


@pytest.mark.parametrize("fp_angle", FP_ANGLES)
def test_scan_boxes_match_the_checker_for_every_angle_pairing(
    tmp_path: Path, fp_angle: float
) -> None:
    """Stitch and ``kct check`` must read the same copper (the root cause)."""
    shapes = ["rect", "roundrect", "oval"]
    pads = []
    for index, angle in enumerate(PAD_ANGLES):
        at = f"(at {index} {index % 3}" + ("" if angle is None else f" {angle}") + ")"
        width, height = SIZES[index % len(SIZES)]
        pads.append(f'{shapes[index % 3]} {at} (size {width} {height}) (layers "F.Cu")')
    path = _load(tmp_path, _angle_board(f"(at 100 100 {fp_angle})", pads))

    scanned = [box[1:] for box in find_smd_pad_bboxes_on_nets(load_pcb(path), {1})]
    footprint = PCB.load(str(path)).footprints[0]
    checked = [pad_absolute_bbox(pad, footprint) for pad in footprint.pads]
    assert len(scanned) == len(checked) == len(PAD_ANGLES)
    # The schema loader may shift a board to its page origin; align on pad 1.
    dx = scanned[0][0] + scanned[0][2] - checked[0][0] - checked[0][2]
    dy = scanned[0][1] + scanned[0][3] - checked[0][1] - checked[0][3]
    for angle, got, want in zip(PAD_ANGLES, scanned, checked, strict=True):
        moved = (want[0] + dx / 2, want[1] + dy / 2, want[2] + dx / 2, want[3] + dy / 2)
        assert got == pytest.approx(moved, abs=1e-9), (fp_angle, angle)


def test_corner_radii_are_preserved(tmp_path: Path) -> None:
    """Known only while both the pad angle and the footprint are cardinal."""

    def radii(fp_at: str) -> list[float | None]:
        pads = [
            'rect (at 0 0 90) (size 0.4 1.6) (layers "F.Cu")',
            'roundrect (at 3 0 90) (size 0.4 1.6) (layers "F.Cu") (roundrect_rratio 0.25)',
            'oval (at 6 0) (size 0.4 1.6) (layers "F.Cu")',
            'rect (at 9 0 45) (size 0.4 1.6) (layers "F.Cu")',
        ]
        sexp = load_pcb(_load(tmp_path, _angle_board(fp_at, pads)))
        return [box[5] for box in find_smd_pad_bboxes_on_nets(sexp, {1}, with_corner_radius=True)]

    assert radii("(at 100 100)") == [0.0, pytest.approx(0.1), pytest.approx(0.2), None]
    assert radii("(at 100 100 90)") == [0.0, pytest.approx(0.1), pytest.approx(0.2), None]
    assert radii("(at 100 100 45)") == [None, None, None, None]


def test_multilayer_pad_keeps_one_via_box_and_one_stub_box_per_layer(tmp_path: Path) -> None:
    sexp = load_pcb(
        _load(
            tmp_path,
            _angle_board("(at 110 110)", ['rect (at 1.4 0 90) (size 0.4 1.6) (layers "*.Cu")']),
        )
    )
    assert [box[1:] for box in find_smd_pad_bboxes_on_nets(sexp, {1})] == [
        pytest.approx(_ISSUE_BOX)
    ]
    per_layer = find_smd_pad_bboxes_with_layer_on_nets(sexp, {1})
    assert [record[5] for record in per_layer] == ["F.Cu", "B.Cu"]
    assert all(record[1:5] == pytest.approx(_ISSUE_BOX) for record in per_layer)


def test_foreign_obstacle_box_stays_the_union_of_both_orientations(tmp_path: Path) -> None:
    """Obstacles stay conservative: the larger of the footprint's and the pad's box."""
    sexp = load_pcb(_load(tmp_path, _board(ISSUE_PAD)))
    box = find_all_pad_bboxes(sexp)[1]
    assert box[:4] == pytest.approx((110.6, 109.2, 112.2, 110.8))


# ---------------------------------------------------------------------------
# End to end: the filter, its two overlap policies, and the checker
# ---------------------------------------------------------------------------

#: Where the default strategy seats U1.1's via: 0.8 mm along +X.
_U1_1_SITE = ("U1", "1", 110.8, 110.0)


def _stitch(tmp_path: Path, pad2: str, fp_at: str = "(at 110 110)", **options):
    path = _load(tmp_path, _board(pad2, fp_at), f"stitch_{len(list(tmp_path.iterdir()))}.kicad_pcb")
    result = run_stitch(path, net_names=["GND"], via_size=0.45, drill=0.2, **options)
    vias = [
        (via.pad.reference, via.pad.pad_number, round(via.via_x, 6), round(via.via_y, 6))
        for via in result.vias_added
    ]
    skipped = [
        (pad.reference, pad.pad_number, reason.split(":")[0]) for pad, reason in result.pads_skipped
    ]
    return path, result, vias, skipped


def _via_in_pad_errors(path: Path) -> list[str]:
    """What ``kct check --mfr jlcpcb --only via_in_pad`` fails the board on."""
    results = DRCChecker(PCB.load(str(path)), manufacturer="jlcpcb", layers=4).check_via_in_pad()
    return [violation.message for violation in results.errors]


@pytest.mark.parametrize(
    ("pad2", "fp_at"),
    [
        pytest.param(ISSUE_PAD, "(at 110 110)", id="0.4x1.6-at-90"),
        pytest.param(SAME_COPPER_AT_ZERO, "(at 110 110)", id="1.6x0.4-at-0"),
        pytest.param(*OMITTED_ANGLE, id="omitted-angle-in-90-degree-footprint"),
    ],
)
def test_drill_inside_the_neighbouring_pad_is_filtered(
    tmp_path: Path, pad2: str, fp_at: str
) -> None:
    """The issue: the drill at (110.8, 110) is wholly inside U1.2."""
    path, result, vias, skipped = _stitch(tmp_path, pad2, fp_at, avoid_pad_overlap=True)

    assert result.via_in_pad_filtered == 1
    # U1.1 is reported, not silently dropped: its connection is the caller's
    # to verify.  U1.2 escapes off its own far end.
    assert skipped == [("U1", "1", "via_in_pad")]
    assert vias == [("U1", "2", 112.7, 110.0)]
    assert _via_in_pad_errors(path) == []


def test_swapped_size_no_longer_rejects_a_clear_site(tmp_path: Path) -> None:
    """1.6 x 0.4 at 90 degrees stands along Y, 0.3 mm clear of the drill."""
    path, result, vias, skipped = _stitch(tmp_path, SWAPPED_SIZE, avoid_pad_overlap=True)

    assert result.via_in_pad_filtered == 0
    assert skipped == []
    # The via ends at x=111.025, 0.175 mm short of the neighbour's copper.
    assert result.already_connected == 0
    assert vias == [_U1_1_SITE, ("U1", "2", 112.7, 110.0)]
    assert _via_in_pad_errors(path) == []


def _stitch_jlcpcb(tmp_path: Path, text: str, capsys) -> tuple[Path, dict]:
    source = _load(tmp_path, text, "in.kicad_pcb")
    saved = tmp_path / "out.kicad_pcb"
    args = [str(source), "--net", "GND", "--mfr", "jlcpcb", "--avoid-pad-overlap"]
    assert main([*args, "--format", "json", "-o", str(saved)]) == 0
    return saved, json.loads(capsys.readouterr().out)


@pytest.mark.parametrize("filled", [False, True], ids=["no-plane", "filled-plane"])
def test_rotated_pad_leaves_no_slit_on_saved_board(tmp_path: Path, capsys, filled: bool) -> None:
    # At the +X site the annulus overlaps the rounded bounding box, but
    # the real gap is 0.55 cos(20°) - 0.2 - 0.225 = 0.0918 mm.
    text = _board("(at 1.35 0 20) (size 0.4 1.6)")
    if filled:
        text = text.replace(
            "    (polygon",
            '    (filled_polygon (layer "In1.Cu") '
            "(pts (xy 90 90) (xy 130 90) (xy 130 130) (xy 90 130)))\n    (polygon",
        )
    else:
        # The physical checker cannot grade a board with an unfilled zone.
        text = text.split("  (zone")[0] + ")\n"
    saved, report = _stitch_jlcpcb(tmp_path, text, capsys)

    checker = DRCChecker(
        PCB.load(str(saved)), manufacturer="jlcpcb", layers=4, physical_copper_gap_mm=0.15
    )
    assert not checker.check_physical_copper_gap().violations
    assert not checker.check_via_in_pad().errors
    assert report["pads_skipped"] == []
    assert [v["pad"] for v in report["vias_added"]] == ["1", "2"]
    if filled:
        assert _snapshot(saved)["components"] == [["U1.1", "U1.2"]]


#: Pads whose copper the clearance kernel has no outline for: shape, then the
#: nodes that follow ``(net ...)``.
UNKNOWN_OUTLINES = [
    pytest.param("trapezoid", "(rect_delta 0 0.1)", id="trapezoid"),
    pytest.param(
        "custom",
        "(options (clearance outline) (anchor rect)) (primitives (gr_poly "
        "(pts (xy -0.3 -0.3) (xy 0.3 -0.3) (xy 0.3 0.3) (xy -0.3 0.3)) (width 0) (fill yes)))",
        id="custom",
    ),
    pytest.param(
        "roundrect",
        "(roundrect_rratio 0) (chamfer_ratio 0.2) (chamfer top_left)",
        id="chamfered",
    ),
]


def _unknown_outline_board(at: str, shape: str, extra: str) -> str:
    """The fixture with U1.2 moved to ``at`` and redrawn as ``shape``."""
    old = f'smd rect {_PAD2} (layers "F.Cu" "F.Paste" "F.Mask") (net 1 "GND")'
    assert PAD_OVERLAP_TEST_PCB.count(old) == 1
    new = f'smd {shape} {at} (size 0.6 0.6) (layers "F.Cu" "F.Paste" "F.Mask") (net 1 "GND")'
    return PAD_OVERLAP_TEST_PCB.replace(old, f"{new} {extra}")


@pytest.mark.parametrize("angle", [0, 20, 90])
@pytest.mark.parametrize(("shape", "extra"), UNKNOWN_OUTLINES)
def test_stub_can_leave_its_own_pad_of_unknown_outline(
    tmp_path: Path, capsys, shape: str, extra: str, angle: int
) -> None:
    """An isolated pad is stitched where the same-size ``rect`` pad would be."""
    text = _unknown_outline_board(f"(at 5.0 0 {angle})", shape, extra)
    saved, report = _stitch_jlcpcb(tmp_path, text, capsys)

    assert report["pads_skipped"] == []
    assert [(v["pad"], v["via_x"], v["via_y"]) for v in report["vias_added"]] == [
        ("1", 110.8, 110.0),
        ("2", 115.8, 110.0),
    ]
    assert _via_in_pad_errors(saved) == []


@pytest.mark.parametrize(("shape", "extra"), UNKNOWN_OUTLINES)
def test_stub_still_cannot_claim_a_neighbour_of_unknown_outline(
    tmp_path: Path, shape: str, extra: str
) -> None:
    """Only the stub's own pad is exempt: U1.1's may not cross U1.2's box."""
    path = _load(tmp_path, _unknown_outline_board("(at 1.0 0)", shape, extra))
    result = run_stitch(
        path,
        ["GND"],
        preferred_sites={"U1.1": [(112, 110)]},
        avoid_pad_overlap=True,
        same_net_pad_gap_mm=0.15,
    )
    assert result.pads_skipped == []
    # U1.2 spans x = 110.7 .. 111.3. U1.1 has to escape the other way, and
    # U1.2 is not credited through it.
    assert result.already_connected == 0
    sites = {via.pad.pad_number: (via.via_x, via.via_y) for via in result.vias_added}
    assert set(sites) == {"1", "2"}
    assert sites["1"][0] < 110.3


def test_stub_cannot_claim_a_union_with_only_the_rotated_box(tmp_path: Path) -> None:
    # The preferred diagonal stub runs parallel to U1.2. It crosses the
    # box, but leaves a 0.6/sqrt(2) - 0.2 - 0.1 = 0.1243 mm slit.
    text = _board("(at 1.3 0.7 45) (size 0.4 1.6)").split("  (zone")[0] + ")\n"
    path = _load(tmp_path, text)
    result = run_stitch(
        path,
        ["GND"],
        preferred_sites={"U1.1": [(112, 112)]},
        avoid_pad_overlap=True,
        same_net_pad_gap_mm=0.15,
    )
    assert result.pads_skipped == []
    assert result.already_connected == 1
    assert _snapshot(path)["components"] == [["U1.1", "U1.2"]]
    checker = DRCChecker(
        PCB.load(str(path)), manufacturer="jlcpcb", layers=4, physical_copper_gap_mm=0.15
    )
    assert not checker.check_physical_copper_gap().violations


@pytest.mark.parametrize("layer", ["F.Cu", "B.Cu"])
def test_contact_along_the_stub_requires_a_shared_layer(tmp_path: Path, layer: str) -> None:
    # U2.1 sits midway along the F.Cu stub, well away from either end.
    text = (
        PAD_OVERLAP_TEST_PCB.split('    (pad "2"')[0]
        + f"""
  )
  (footprint "T:T" (layer "{layer}") (at 111 110)
    (property "Reference" "U2" (at 0 -2 0) (layer "F.SilkS"))
    (pad "1" smd rect (at 0 0) (size 0.3 0.3) (layers "{layer}") (net 1 "GND"))
  )
)
"""
    )
    path = _load(tmp_path, text)
    result = run_stitch(path, ["GND"], preferred_sites={"U1.1": [(112, 110)]})
    assert result.pads_skipped == []
    assert result.already_connected == (1 if layer == "F.Cu" else 0)
    assert [v.pad.reference for v in result.vias_added] == (
        ["U1"] if layer == "F.Cu" else ["U1", "U2"]
    )


def test_swapped_size_joins_both_pads_on_saved_board(tmp_path: Path, capsys) -> None:
    # This track passes through U1.1 and the far via site, but not U1.2.
    # The second stub must actually bridge the gap to the track.
    corners = [(110, 108), (112.7, 108), (112.7, 112), (110, 112), (110, 108)]
    tracks = "".join(
        f'  (segment (start {x} {y}) (end {u} {v}) (width 0.2) (layer "F.Cu") (net 1))\n'
        for (x, y), (u, v) in zip(corners, corners[1:], strict=False)
    )
    text = _board(SWAPPED_SIZE).replace("  (zone", tracks + "  (zone")
    saved, report = _stitch_jlcpcb(tmp_path, text, capsys)

    assert _snapshot(saved)["components"] == [["U1.1", "U1.2"]]
    assert report["already_connected"] == 0
    assert report["pads_skipped"] == []
    assert [(v["pad"], v["via_x"], v["via_y"]) for v in report["vias_added"]] == [
        ("1", 110.8, 110.0),
        ("2", 112.7, 110.0),
    ]


def test_unreached_neighbour_reports_its_own_blocked_site(tmp_path: Path) -> None:
    # U1.3 covers the second site even though it is outside the work list.
    third = '    (pad "3" smd rect (at 2.7 0) (size 0.6 0.6) (layers "F.Cu") (net 1 "GND"))\n'
    text = _board(SWAPPED_SIZE).replace("  )\n  (zone", third + "  )\n  (zone")
    result = run_stitch(
        _load(tmp_path, text),
        ["GND"],
        avoid_pad_overlap=True,
        only_pads=frozenset({"U1.1", "U1.2"}),
    )
    assert result.already_connected == 0
    assert [v.pad.pad_number for v in result.vias_added] == ["1"]
    assert [(p.pad_number, why.split(":")[0]) for p, why in result.pads_skipped] == [
        ("2", "via_in_pad")
    ]


def test_flag_off_still_places_the_via_the_checker_rejects(tmp_path: Path) -> None:
    """The filter is opt-in; without it the fixture is a real via-in-pad."""
    path, result, vias, skipped = _stitch(tmp_path, ISSUE_PAD)

    assert result.via_in_pad_filtered == 0
    assert skipped == []
    assert vias == [_U1_1_SITE]
    errors = _via_in_pad_errors(path)
    assert len(errors) == 1 and "U1" in errors[0]


#: U1.2's left edge relative to the 0.2 mm drill spanning X = 110.7 .. 110.9.
PARTIAL_OVERLAP = "(at 1.65 0 90) (size 0.4 1.6)"  # edge at 110.85: half the drill
OUTSIDE_TANGENT = "(at 1.7 0 90) (size 0.4 1.6)"  # edge at 110.9: touching from outside
INSIDE_TANGENT = "(at 1.5 0 90) (size 0.4 1.6)"  # edge at 110.7: touching from inside


@pytest.mark.parametrize(
    ("pad2", "strict", "filtered"),
    [
        # The CLI drops only a drill fully inside the pad ...
        pytest.param(PARTIAL_OVERLAP, False, 0, id="partial-overlap-cli-keeps"),
        # ... the router's weld also drops a partial overlap.
        pytest.param(PARTIAL_OVERLAP, True, 1, id="partial-overlap-strict-drops"),
        pytest.param(OUTSIDE_TANGENT, False, 0, id="outside-tangent-cli-keeps"),
        pytest.param(OUTSIDE_TANGENT, True, 0, id="outside-tangent-strict-keeps"),
        pytest.param(INSIDE_TANGENT, False, 1, id="inside-tangent-cli-drops"),
        pytest.param(INSIDE_TANGENT, True, 1, id="inside-tangent-strict-drops"),
    ],
)
def test_overlap_policies_are_applied_to_the_turned_box(
    tmp_path: Path, pad2: str, strict: bool, filtered: int
) -> None:
    _path, result, vias, skipped = _stitch(
        tmp_path, pad2, avoid_pad_overlap=True, strict_drill_overlap=strict
    )

    assert result.via_in_pad_filtered == filtered
    if filtered:
        assert skipped == [("U1", "1", "via_in_pad")]
        assert _U1_1_SITE not in vias
    else:
        assert skipped == []
        assert vias == [_U1_1_SITE]


def test_cli_with_manufacturer_profile_saves_a_board_the_checker_accepts(
    tmp_path: Path,
) -> None:
    """``kct stitch --mfr jlcpcb --avoid-pad-overlap`` as the issue ran it."""
    source = _load(tmp_path, _board(ISSUE_PAD), "in.kicad_pcb")
    saved = tmp_path / "out.kicad_pcb"

    exit_code = main(
        [str(source), "--net", "GND", "--mfr", "jlcpcb", "--avoid-pad-overlap", "-o", str(saved)]
    )

    assert exit_code == 0
    assert _via_in_pad_errors(saved) == []
