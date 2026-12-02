"""A through-hole pad's copper offset moves the copper, not the hole (Issue #11437).

KiCad nests a pad's copper displacement in its drill -- ``(drill 0.6 (offset
0.5 0))`` -- keeps the hole at the pad anchor and moves the copper outline by
that offset, expressed in the pad's own axes. ``_pad_polygon`` built the
outline at the anchor, so ``kct creepage`` (and every rule sharing the helper)
reported the drill-centre gap for both signs of the offset: an 8.00 mm reading
where the copper gap was 7.50 mm, a false pass on a safety check.

The fixture is the issue's repro board: one footprint holding two 2.0 mm
circular through-hole pads with 0.60 mm drills, 10 mm apart in the footprint
frame, on N1 and N2. With no offset the copper edges are 8.00 mm apart; pad
1's X offset moves that edge by the offset, so the gap is ``8.00 - ox``. A
pad-local offset toward pad 2 stays toward pad 2 whatever the footprint
rotation, which is what makes the rotated cases check the rotation: an
unrotated offset would move the copper sideways at 90 degrees and read
``8.01`` rather than ``7.50``.
"""

from __future__ import annotations

import json
import math

import pytest

from kicad_tools._shapely import has_shapely
from kicad_tools.cli.commands.creepage import run_creepage_command
from kicad_tools.cli.parser import create_parser
from kicad_tools.geometry.copper import standard_pad_polygon
from kicad_tools.schema.pcb import Footprint, Pad
from kicad_tools.validate.rules.clearance import _pad_polygon, _transform_pad_position

pytestmark = pytest.mark.skipif(not has_shapely(), reason="creepage requires shapely")

_N1, _N2 = "N1", "N2"


def board_source(pad1_offset: str, footprint_rotation: float = 0.0) -> str:
    """The repro board: pad 1 at local (10, 10), pad 2 at (20, 10), 2 mm circles.

    ``pad1_offset`` is the ``(offset ...)`` body of pad 1's drill, in pad-local
    millimetres. The footprint sits at (20, 25) turned by ``footprint_rotation``
    and, as KiCad writes it, each pad's ``(at x y ANGLE)`` carries that same
    absolute angle.
    """
    angle = f" {footprint_rotation:g}" if footprint_rotation else ""
    return f"""\
(kicad_pcb (version 20240108) (generator "test_creepage") (general (thickness 1.6))
  (paper "A4")
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
  (setup (pad_to_mask_clearance 0))
  (net 0 "") (net 1 "{_N1}") (net 2 "{_N2}")
  (gr_line (start 0 0) (end 50 0) (layer "Edge.Cuts") (width 0.1))
  (gr_line (start 50 0) (end 50 50) (layer "Edge.Cuts") (width 0.1))
  (gr_line (start 50 50) (end 0 50) (layer "Edge.Cuts") (width 0.1))
  (gr_line (start 0 50) (end 0 0) (layer "Edge.Cuts") (width 0.1))
  (footprint "test:offset" (layer "F.Cu") (at 20 25{angle})
    (property "Reference" "FP" (at 0 -3 0) (layer "F.SilkS"))
    (pad "1" thru_hole circle (at 10 10{angle}) (size 2 2)
      (drill 0.6 (offset {pad1_offset})) (layers "*.Cu") (net 1 "{_N1}"))
    (pad "2" thru_hole circle (at 20 10{angle}) (size 2 2)
      (drill 0.6) (layers "*.Cu") (net 2 "{_N2}")))
)
"""


def _run(capsys, tmp_path, source: str):
    path = tmp_path / "offset.kicad_pcb"
    path.write_text(source)
    args = create_parser().parse_args(
        ["creepage", str(path), "--pair", _N1, _N2, "--min", "8", "--format", "json"]
    )
    rc = run_creepage_command(args)
    return rc, json.loads(capsys.readouterr().out)


def _conductor_pair(payload: dict) -> dict:
    pairs = [p for p in payload["pairs"] if p["kind"] == "conductor"]
    assert len(pairs) == 1, payload
    return pairs[0]


#: A disc is a 32-gon, so a gap read along a non-cardinal direction carries
#: the chord error of both pads (under 10 um); along an axis a vertex lies on
#: the direction and the reading is exact.
def _tolerance(footprint_rotation: float) -> float:
    return 1e-6 if footprint_rotation % 90.0 == 0 else 0.01


@pytest.mark.parametrize("footprint_rotation", [0.0, 90.0, 37.0, -90.0])
def test_offset_toward_pad_2_shrinks_the_gap_and_fails_min(tmp_path, capsys, footprint_rotation):
    rc, payload = _run(capsys, tmp_path, board_source("0.5 0", footprint_rotation))
    pair = _conductor_pair(payload)
    tol = _tolerance(footprint_rotation)
    assert pair["clearance_mm"] == pytest.approx(7.50, abs=tol)
    assert pair["creepage_mm"] == pytest.approx(7.50, abs=tol)
    assert pair["margin_mm"] == pytest.approx(-0.50, abs=tol)
    assert pair["pass"] is False
    assert payload["passed"] is False
    assert payload["gate_passed"] is False
    assert rc == 1


@pytest.mark.parametrize("footprint_rotation", [0.0, 90.0, 37.0, -90.0])
def test_offset_away_from_pad_2_grows_the_gap_and_passes_min(tmp_path, capsys, footprint_rotation):
    rc, payload = _run(capsys, tmp_path, board_source("-0.5 0", footprint_rotation))
    pair = _conductor_pair(payload)
    tol = _tolerance(footprint_rotation)
    assert pair["clearance_mm"] == pytest.approx(8.50, abs=tol)
    assert pair["creepage_mm"] == pytest.approx(8.50, abs=tol)
    assert pair["margin_mm"] == pytest.approx(0.50, abs=tol)
    assert pair["pass"] is True
    assert payload["passed"] is True
    assert payload["gate_passed"] is True
    assert rc == 0


@pytest.mark.parametrize(
    ("pad1_offset", "expected"),
    [
        ("0 0", 8.0),
        ("0.5 -0.5", math.hypot(9.5, 0.5) - 2.0),
        ("-0.5 0.5", math.hypot(10.5, 0.5) - 2.0),
    ],
)
def test_drill_y_component_moves_the_copper_too(tmp_path, capsys, pad1_offset, expected):
    rc, payload = _run(capsys, tmp_path, board_source(pad1_offset))
    pair = _conductor_pair(payload)
    assert pair["clearance_mm"] == pytest.approx(expected, abs=0.01)
    assert rc == (0 if expected >= 8.0 else 1)


def test_issue_table_both_signs_of_the_x_offset(tmp_path, capsys):
    _, toward = _run(capsys, tmp_path, board_source("0.5 0"))
    _, away = _run(capsys, tmp_path, board_source("-0.5 0"))
    assert _conductor_pair(toward)["clearance_mm"] == pytest.approx(7.50, abs=1e-6)
    assert _conductor_pair(toward)["pass"] is False
    assert _conductor_pair(away)["clearance_mm"] == pytest.approx(8.50, abs=1e-6)
    assert _conductor_pair(away)["pass"] is True


# ---------------------------------------------------------------------------
# _pad_polygon itself
# ---------------------------------------------------------------------------


def _fp(position=(20.0, 25.0), rotation=0.0) -> Footprint:
    return Footprint(
        name="fp", reference="FP", value="", position=position, rotation=rotation, layer="F.Cu"
    )


def _pad(
    position=(10.0, 10.0), rotation=0.0, shape="circle", size=(2.0, 2.0), drill_offset=(0.0, 0.0)
) -> Pad:
    return Pad(
        number="1",
        type="thru_hole",
        shape=shape,
        position=position,
        size=size,
        layers=["*.Cu"],
        net_number=1,
        net_name=_N1,
        rotation=rotation,
        drill=0.6,
        drill_offset=drill_offset,
    )


def _board_center(pad: Pad, footprint: Footprint) -> tuple[float, float]:
    centroid = _pad_polygon(pad, footprint).centroid
    return (centroid.x, centroid.y)


@pytest.mark.parametrize("rotation", [0.0, 90.0, 37.0, -90.0, 180.0])
@pytest.mark.parametrize("offset", [(0.5, 0.0), (-0.5, 0.0), (0.3, -0.4)])
def test_pad_polygon_centre_is_anchor_plus_rotated_offset(offset, rotation):
    pad = _pad(rotation=rotation, drill_offset=offset)
    ox, oy = offset
    theta = math.radians(rotation)
    expected = (
        20.0 + 10.0 + ox * math.cos(theta) + oy * math.sin(theta),
        25.0 + 10.0 - ox * math.sin(theta) + oy * math.cos(theta),
    )
    assert _board_center(pad, _fp()) == pytest.approx(expected, abs=1e-9)


def test_pad_polygon_outline_is_translated_without_resizing():
    plain = _pad(drill_offset=(0.0, 0.0), shape="rect", size=(2.0, 3.0), rotation=30.0)
    moved = _pad(drill_offset=(0.6, -0.2), shape="rect", size=(2.0, 3.0), rotation=30.0)
    a = _pad_polygon(plain, _fp())
    b = _pad_polygon(moved, _fp())
    assert abs(a.area - b.area) < 1e-12
    ca, cb = a.centroid, b.centroid
    dx, dy = cb.x - ca.x, cb.y - ca.y
    theta = math.radians(30.0)
    assert (dx, dy) == pytest.approx(
        (
            0.6 * math.cos(theta) - 0.2 * math.sin(theta),
            -0.6 * math.sin(theta) - 0.2 * math.cos(theta),
        ),
        abs=1e-9,
    )


@pytest.mark.parametrize("shape", ["circle", "rect", "oval", "roundrect"])
@pytest.mark.parametrize("footprint_rotation", [0.0, 90.0, 37.0])
def test_zero_offset_polygon_is_byte_identical_to_the_pre_offset_outline(shape, footprint_rotation):
    size = (2.0, 2.0) if shape in ("circle", "roundrect") else (3.0, 1.0)
    pad = _pad(shape=shape, size=size, rotation=footprint_rotation, drill_offset=(0.0, 0.0))
    fp = _fp(rotation=footprint_rotation)
    cx, cy = _transform_pad_position(pad, fp)
    pre_fix = standard_pad_polygon(cx, cy, *pad.size, pad.shape, pad.rotation, pad.roundrect_rratio)
    assert _pad_polygon(pad, fp).wkb == pre_fix.wkb


@pytest.mark.parametrize(
    "drill_offset", [(float("nan"), 0.0), (0.5, float("nan")), (float("nan"), float("nan"))]
)
def test_non_finite_offset_component_is_no_offset(drill_offset):
    for shape in ("circle", "rect"):
        pad = _pad(shape=shape, rotation=90.0, drill_offset=drill_offset)
        plain = _pad(shape=shape, rotation=90.0)
        assert _pad_polygon(pad, _fp()).wkb == _pad_polygon(plain, _fp()).wkb
