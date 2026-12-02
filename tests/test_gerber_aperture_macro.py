"""Aperture-macro expansion for KiCad 10's %AMRoundRect and %AMRotRect profiles.

KiCad 10 emits ``%AMRoundRect`` on every board's top copper and on most solder
mask layers (issue #8959), and ``%AMRotRect`` -- Gerber primitive 21, centre
line -- for every rectangular pad with a non-zero rotation (issue #11454); the
reader used to reject the complete layer. These tests pin the narrow expander:
the committed archives parse where they should, the flashed pad geometry
matches the independent gerbonara oracle, and any macro construct outside the
supported subset still rejects the layer.
"""

from __future__ import annotations

import math
import re
import zipfile
from pathlib import Path

import pytest

from kicad_tools.validate.gerber_geometry import GerberGeometryError, parse_gerber_geometry

BOARDS = Path(__file__).resolve().parent.parent / "boards"

HEADER = "%FSLAX46Y46*%\n%MOMM*%\n%LPD*%\n"

# KiCad 10's %AMRoundRect body, byte-identical on every layer in the committed
# archives (issue #8959's verified census): comment, outline, 4 circles,
# 4 vector lines, with $1+$1 the only arithmetic form present.
KICAD_ROUNDRECT = """%AMRoundRect*
0 Rectangle with rounded corners*
0 $1 Rounding radius*
0 $2 $3 $4 $5 $6 $7 $8 $9 X,Y pos of 4 corners*
0 Add a 4 corners polygon primitive as box body*
4,1,4,$2,$3,$4,$5,$6,$7,$8,$9,$2,$3,0*
0 Add four circle primitives for the rounded corners*
1,1,$1+$1,$2,$3*
1,1,$1+$1,$4,$5*
1,1,$1+$1,$6,$7*
1,1,$1+$1,$8,$9*
0 Add four rect primitives between the rounded corners*
20,1,$1+$1,$2,$3,$4,$5,0*
20,1,$1+$1,$4,$5,$6,$7,0*
20,1,$1+$1,$6,$7,$8,$9,0*
20,1,$1+$1,$8,$9,$2,$3,0*%
"""

# The 02-charlieplex-led F_Cu instantiation: an inner 0.5 x 0.95 mm rectangle
# ($2..$9) grown by $1 = 0.25 mm into the flashed rounded pad, plus the
# unreferenced trailing rotation parameter KiCad always passes.
PAD_ADD = "%ADD10RoundRect,0.250000X-0.250000X-0.475000X0.250000X-0.475000X0.250000X0.475000X-0.250000X0.475000X0*%"


def _committed_layer(board: str, suffix: str) -> str:
    archive = BOARDS / board / "output" / "manufacturing" / "gerbers" / "gerbers.zip"
    with zipfile.ZipFile(archive) as zf:
        name = next(n for n in zf.namelist() if n.endswith(suffix))
        return zf.read(name).decode()


def _flash_projection(text: str) -> str:
    """Reduce a layer to its header, the macro, and only the macro flashes.

    Both the production reader and the gerbonara oracle then consume the same
    real KiCad-emitted commands, so the comparison isolates macro expansion
    from the pre-existing flash/pad disagreements measured at layer level.
    """
    macro = re.search(r"%AM\S+\*.*?\*%", text, re.DOTALL).group(0)
    adds = re.findall(r"%ADD\d+RoundRect,[^*]+\*%", text)
    macro_codes = {int(m.group(1)) for a in adds if (m := re.match(r"ADD(\d+)", a[1:]))}
    header = "".join(re.findall(r"%FSLAX[^%]*%|%MOMM\*%|%LPD\*%", text))
    lines = [header, macro, *adds]
    selected = None
    for line in text.splitlines():
        line = line.strip()
        if match := re.fullmatch(r"D(\d+)\*", line):
            selected = int(match[1])
        elif match := re.fullmatch(r"X-?\d+Y-?\d+D03\*", line):
            if selected in macro_codes:
                lines.extend((f"D{selected}*", match[0]))
    lines.append("M02*")
    return "\n".join(lines) + "\n"


def test_kicad_roundrect_flash_reproduces_the_rounded_pad():
    source = HEADER + KICAD_ROUNDRECT + PAD_ADD + "D10*X0Y0D03*X3000000Y0D03*M02*"
    image = parse_gerber_geometry(source).geometry
    # The flash is the 0.5 x 0.95 inner rectangle grown by r = 0.25 on all
    # sides: a 1.0 x 1.45 rounded rectangle with (4 - pi) r^2 corner loss.
    pad = (0.5 + 0.5) * (0.95 + 0.5) - (4 - math.pi) * 0.25**2
    assert image.area == pytest.approx(2 * pad, abs=1e-4)
    assert image.bounds == pytest.approx((-0.5, -0.725, 3.5, 0.725), abs=1e-4)


def test_macro_defined_but_never_flashed_contributes_nothing():
    plain = HEADER + "%ADD10C,1*%D10*X0Y0D03*M02*"
    with_macro = HEADER + KICAD_ROUNDRECT + PAD_ADD + "%ADD11C,1*%D11*X0Y0D03*M02*"
    assert parse_gerber_geometry(with_macro).geometry.equals(parse_gerber_geometry(plain).geometry)


def test_macro_exposure_zero_primitive_erases():
    source = (
        HEADER + "%AMBox*4,1,4,0,0,1,0,1,1,0,1,0,0*1,0,0.2,0.5,0.5*%%ADD10Box*%D10*X0Y0D03*M02*"
    )
    image = parse_gerber_geometry(source).geometry
    assert image.area == pytest.approx(1 - math.pi * 0.01, abs=1e-4)
    assert not image.contains(_point(0.5, 0.5))


def test_macro_aperture_scales_with_inch_units():
    # Under %MOIN the macro circle must land in millimetres exactly like the
    # standard-aperture path three lines below it in the %ADD handler.
    inch = "%FSLAX46Y46*%\n%MOIN*%\n%LPD*%\n"
    standard = inch + "%ADD10C,0.1*%D10*X0Y0D03*M02*"
    macro = inch + "%AMCirc*1,1,0.1,0,0*%%ADD10Circ*%D10*X0Y0D03*M02*"
    expected = math.pi * (0.1 * 25.4 / 2) ** 2
    standard_image = parse_gerber_geometry(standard).geometry
    macro_image = parse_gerber_geometry(macro).geometry
    assert standard_image.area == pytest.approx(expected, rel=1e-5)
    assert macro_image.area == standard_image.area


def test_leading_clear_macro_primitive_erases_nothing():
    # The macro image starts empty, so a clear-first primitive adds no copper
    # (the dark-then-clear order is pinned by test_macro_exposure_zero_primitive_erases).
    source = (
        HEADER
        + "%AMLC2*1,0,0.4,3,3*4,1,4,-0.5,-0.5,0.5,-0.5,0.5,0.5,-0.5,0.5,-0.5,-0.5,0*%"
        + "%ADD10LC2*%D10*X0Y0D03*M02*"
    )
    image = parse_gerber_geometry(source).geometry
    assert image.area == pytest.approx(1.0, abs=1e-4)
    assert image.bounds == pytest.approx((-0.5, -0.5, 0.5, 0.5), abs=1e-4)


def test_draw_with_macro_aperture_rejects():
    # Macro apertures are flashed only: the D01 sweep's convex hull is exact
    # for the convex C/R/O/P templates but over-reports non-convex macro shapes.
    source = (
        HEADER
        + "%AMLC2*4,1,4,-0.5,-0.5,0.5,-0.5,0.5,0.5,-0.5,0.5,-0.5,-0.5,0*%"
        + "%ADD10LC2*%D10*X0Y0D02*X2000000Y0D01*M02*"
    )
    with pytest.raises(GerberGeometryError, match="Draw with macro aperture: LC2"):
        parse_gerber_geometry(source)


def _point(x: float, y: float):
    from shapely.geometry import Point

    return Point(x, y)


@pytest.mark.parametrize(
    "body",
    [
        "%AMBad*5,1,1,0,0,0*%",
        "%AMBad*22,1,1,1,0,0,0*%",
        "%AMBad*6,1,1,0,0,0.5,0.5,0.1*%",
        "%AMBad*7,1,1,0,0,0.5,0.5,0.1*%",
    ],
)
def test_unsupported_macro_primitive_rejects_naming_macro_and_code(body):
    with pytest.raises(
        GerberGeometryError, match=r"Unsupported macro primitive (5|22|6|7) in macro Bad"
    ):
        parse_gerber_geometry(HEADER + body + "%ADD10C,1*%D10*X0Y0D03*M02*")


@pytest.mark.parametrize(
    "field",
    ["$1-$1", "$1x$1", "2x$1", "$1+$1+$1", "($1)", "$1.5"],
)
def test_macro_arithmetic_outside_a_single_add_rejects(field):
    body = f"%AMBad*1,1,{field},0,0*%"
    with pytest.raises(GerberGeometryError, match="Unsupported arithmetic in macro Bad"):
        parse_gerber_geometry(HEADER + body + "%ADD10Bad,1*%D10*X0Y0D03*M02*")


def test_unbound_macro_parameter_rejects():
    body = "%AMBad*1,1,$10,0,0*%"
    with pytest.raises(GerberGeometryError, match="Unbound macro parameter in macro Bad: \\$10"):
        parse_gerber_geometry(HEADER + body + "%ADD10Bad,1*%D10*X0Y0D03*M02*")


def test_macro_defined_after_use_rejects():
    source = HEADER + "%ADD10RoundRect,1X1X1X1X1X1X1X1X1*%" + KICAD_ROUNDRECT + "D10*X0Y0D03*M02*"
    with pytest.raises(GerberGeometryError, match="Unknown aperture template: RoundRect"):
        parse_gerber_geometry(source)


@pytest.mark.parametrize("name", ["C", "R", "O", "P"])
def test_macro_named_reserved_template_rejects_at_definition(name):
    body = f"%AM{name}*\n1,1,5,0,0*%"
    with pytest.raises(GerberGeometryError, match=f"reserved template name: {name}"):
        parse_gerber_geometry(HEADER + body + f"%ADD10{name},0.5*%D10*X0Y0D03*M02*")


@pytest.mark.parametrize("name", ["C", "R", "O", "P"])
def test_reserved_name_macro_rejects_even_never_instantiated(name):
    with pytest.raises(GerberGeometryError, match=f"reserved template name: {name}"):
        parse_gerber_geometry(HEADER + f"%AM{name}*1,1,5,0,0*%" + "M02*")


def test_lowercase_macro_name_is_not_reserved():
    source = HEADER + "%AMc*1,1,5,0,0*%" + "%ADD10c,0.5*%D10*X0Y0D03*M02*"
    image = parse_gerber_geometry(source)
    assert image.geometry.area == pytest.approx(math.pi * 2.5**2)


REGION_FREE_MACRO_COPPER = [
    ("02-charlieplex-led", "-F_Cu.gtl"),
    ("02-charlieplex-led", "-B_Cu.gbl"),
    ("06-diffpair-test", "-F_Cu.gtl"),
    ("07-matchgroup-test", "-F_Cu.gtl"),
    ("07-matchgroup-test", "-B_Cu.gbl"),
]

REGION_CARRYING_MACRO_COPPER = [
    ("00-simple-led", "-F_Cu.gtl"),
    ("01-voltage-divider", "-F_Cu.gtl"),
    ("03-usb-joystick", "-F_Cu.gtl"),
    ("04-stm32-devboard", "-F_Cu.gtl"),
    ("05-bldc-motor-controller", "-F_Cu.gtl"),
]


@pytest.mark.parametrize(("board", "suffix"), REGION_FREE_MACRO_COPPER)
def test_region_free_macro_copper_layers_parse(board, suffix):
    image = parse_gerber_geometry(_committed_layer(board, suffix)).geometry
    assert image.area > 0


@pytest.mark.parametrize(("board", "suffix"), REGION_FREE_MACRO_COPPER)
def test_committed_macro_flashes_match_independent_gerbonara(board, suffix, tmp_path):
    pytest.importorskip("gerbonara", minversion="1.6.3")
    from tests._mask_gerbonara_oracle import read_native_gerber

    projection = tmp_path / f"{board}{suffix}.gbr"
    projection.write_text(_flash_projection(_committed_layer(board, suffix)))
    ours = parse_gerber_geometry(projection.read_text()).geometry
    reference = read_native_gerber(projection)
    assert ours.area > 0 and reference.area > 0
    assert ours.difference(reference.buffer(0.000005)).is_empty
    assert reference.difference(ours.buffer(0.000005)).is_empty
    assert ours.symmetric_difference(reference).area <= 0.000005 * reference.length


def test_all_committed_solder_mask_layers_parse():
    layers = []
    for archive in sorted(BOARDS.glob("*/output/manufacturing/gerbers/gerbers.zip")):
        with zipfile.ZipFile(archive) as zf:
            for name in zf.namelist():
                if name.endswith(("-F_Mask.gts", "-B_Mask.gbs")):
                    layers.append(zf.read(name).decode())
    assert len(layers) == 16
    for data in layers:
        assert parse_gerber_geometry(data).geometry is not None


@pytest.mark.parametrize(("board", "suffix"), REGION_CARRYING_MACRO_COPPER)
def test_region_carrying_macro_copper_layers_parse_after_region_repair(board, suffix):
    # These layers carry self-touching region contours alongside macro flashes.
    # The macro subset here parses past the aperture stage and main's #8947
    # region repair resolves the contours, so the full layer now parses.
    image = parse_gerber_geometry(_committed_layer(board, suffix)).geometry
    assert image.area > 0


def test_macro_primitive_rotation_matches_gerbonara(tmp_path):
    pytest.importorskip("gerbonara", minversion="1.6.3")
    from tests._mask_gerbonara_oracle import read_native_gerber

    rotated = (
        KICAD_ROUNDRECT.replace("$8,$9,$2,$3,0*", "$8,$9,$2,$3,30*")
        .replace("1,1,$1+$1,$2,$3*", "1,1,$1+$1,$2,$3,30*")
        .replace("1,1,$1+$1,$4,$5*", "1,1,$1+$1,$4,$5,30*")
        .replace("1,1,$1+$1,$6,$7*", "1,1,$1+$1,$6,$7,30*")
        .replace("1,1,$1+$1,$8,$9*", "1,1,$1+$1,$8,$9,30*")
        .replace(",$4,$5,0*", ",$4,$5,30*")
        .replace(",$6,$7,0*", ",$6,$7,30*")
        .replace(",$8,$9,0*", ",$8,$9,30*")
        .replace(",$2,$3,0*", ",$2,$3,30*")
    )
    assert rotated != KICAD_ROUNDRECT
    source = HEADER + rotated + PAD_ADD + "D10*X5000000Y5000000D03*M02*"
    projection = tmp_path / "rotated.gbr"
    projection.write_text(source)
    ours = parse_gerber_geometry(source).geometry
    reference = read_native_gerber(projection)
    assert ours.difference(reference.buffer(0.000005)).is_empty
    assert reference.difference(ours.buffer(0.000005)).is_empty
    assert ours.symmetric_difference(reference).area <= 0.000005 * reference.length


PAD_ADD_SQUARE = (
    "%ADD10RoundRect,0.000000X-2.000000X-2.000000X2.000000X-2.000000X"
    "2.000000X2.000000X-2.000000X2.000000X0*%"
)
PAD_ADD_ROUNDED = (
    "%ADD10RoundRect,1.000000X-1.000000X-1.000000X1.000000X-1.000000X"
    "1.000000X1.000000X-1.000000X1.000000X0*%"
)
PAD_ADD_DISK = (
    "%ADD10RoundRect,2.000000X-0.000010X-0.000010X0.000010X-0.000010X"
    "0.000010X0.000010X-0.000010X0.000010X0*%"
)


def test_zero_radius_roundrect_flash_is_the_exact_square():
    """Issue #11060: ``$1 = 0`` leaves the square outline; the circles and lines add nothing.

    ``PAD_ADD_SQUARE`` is how KiCad 10 flashes a 4 x 4 mm roundrect land with no
    corner radius (an explicit ratio 0, or a padstack layer whose ratio was left
    out): the outline is already the whole square and every circle and line is
    zero-sized.
    """
    from shapely.geometry import box

    source = HEADER + KICAD_ROUNDRECT + PAD_ADD_SQUARE + "D10*X0Y0D03*M02*"
    image = parse_gerber_geometry(source).geometry
    assert image.area == pytest.approx(16.0, abs=1e-9)
    assert image.bounds == pytest.approx((-2.0, -2.0, 2.0, 2.0), abs=1e-9)
    assert image.symmetric_difference(box(-2, -2, 2, 2)).area == pytest.approx(0.0, abs=1e-9)


def test_zero_radius_roundrect_flash_matches_independent_gerbonara(tmp_path):
    pytest.importorskip("gerbonara", minversion="1.6.3")
    from tests._mask_gerbonara_oracle import read_native_gerber

    projection = tmp_path / "square.gbr"
    projection.write_text(HEADER + KICAD_ROUNDRECT + PAD_ADD_SQUARE + "D10*X0Y0D03*M02*")
    ours = parse_gerber_geometry(projection.read_text()).geometry
    reference = read_native_gerber(projection)
    assert reference.area == pytest.approx(16.0, abs=1e-6)
    assert ours.difference(reference.buffer(0.000005)).is_empty
    assert reference.difference(ours.buffer(0.000005)).is_empty
    assert ours.symmetric_difference(reference).area <= 0.000005 * reference.length


@pytest.mark.parametrize(
    ("add", "radius"),
    [
        pytest.param(PAD_ADD_ROUNDED, 1.0, id="ratio-0.25"),
        pytest.param(PAD_ADD_DISK, 2.0, id="ratio-0.5"),
    ],
)
def test_authored_roundrect_ratio_keeps_its_curved_outline(add, radius):
    """An explicit ratio still rounds the 4 x 4 mm land: ``(4 - pi) r^2`` is cut from its corners.

    ``PAD_ADD_ROUNDED`` (ratio 0.25) is a 2 x 2 mm outline grown by r = 1 mm;
    ``PAD_ADD_DISK`` (ratio 0.5) a 20 nm square inside four r = 2 mm circles.
    """
    image = parse_gerber_geometry(HEADER + KICAD_ROUNDRECT + add + "D10*X0Y0D03*M02*").geometry
    assert image.area == pytest.approx(16.0 - (4 - math.pi) * radius**2, abs=1e-3)
    assert image.bounds == pytest.approx((-2.0, -2.0, 2.0, 2.0), abs=2e-5)
    assert image.covers(_point(0.0, 0.0)) and image.covers(_point(1.9, 0.0))
    assert not image.covers(_point(1.9, 1.9))


@pytest.mark.parametrize(
    ("add", "message"),
    [
        pytest.param(
            KICAD_ROUNDRECT + "%ADD10RoundRect,-1X-2X-2X2X-2X2X2X-2X2X0*%",
            "Nonpositive macro circle in macro RoundRect",
            id="kicad-negative-radius",
        ),
        pytest.param(
            "%AMBad*1,1,-1,0,0*%%ADD10Bad*%", "Nonpositive macro circle in macro Bad", id="circle"
        ),
        pytest.param(
            "%AMBad*1,1,$1+$1,0,0*%%ADD10Bad,-0.5*%",
            "Nonpositive macro circle in macro Bad",
            id="circle-negative-parameter",
        ),
        pytest.param(
            "%AMBad*20,1,-1,0,0,1,0,0*%%ADD10Bad*%",
            "Nonpositive macro line in macro Bad",
            id="line",
        ),
    ],
)
def test_negative_macro_size_still_rejects(add, message):
    """Only a zero size is a no-op; a negative circle diameter or line width stays invalid."""
    with pytest.raises(GerberGeometryError, match=message):
        parse_gerber_geometry(HEADER + add + "D10*X0Y0D03*M02*")


@pytest.mark.parametrize(
    "source",
    [
        pytest.param("%AMEmpty*1,1,0,0,0*%%ADD10Empty*%", id="circle"),
        pytest.param("%AMEmpty*1,1,$1,0,0*%%ADD10Empty,0*%", id="circle-parameter"),
        pytest.param("%AMEmpty*20,1,0,0,0,1,0,0*%%ADD10Empty*%", id="line"),
        pytest.param("%AMEmpty*1,0,0,0,0*1,1,0,0,0*%%ADD10Empty*%", id="clear-then-dark-circle"),
        pytest.param("%AMEmpty*1,1,0,0,0*20,1,0,0,0,1,0,0*%%ADD10Empty*%", id="circle-and-line"),
    ],
)
def test_macro_of_only_zero_size_primitives_produces_no_geometry(source):
    """Zero-area primitives are skipped, so a macro built from nothing else is still empty."""
    with pytest.raises(GerberGeometryError, match="Macro Empty produced no geometry"):
        parse_gerber_geometry(HEADER + source + "D10*X0Y0D03*M02*")


@pytest.mark.parametrize(
    ("body", "message"),
    [
        pytest.param(
            "%AMBad*1,1,0,0,0,$9*%", r"Unbound macro parameter in macro Bad: \$9", id="rotation"
        ),
        pytest.param(
            "%AMBad*20,1,0,0,0,1,0,$9*%",
            r"Unbound macro parameter in macro Bad: \$9",
            id="line-rotation",
        ),
        pytest.param(
            "%AMBad*1,1,0,0,0,1+2+3*%",
            "Unsupported arithmetic in macro Bad",
            id="rotation-arithmetic",
        ),
        pytest.param(
            "%AMBad*1,1,0x0,0,0*%", "Unsupported arithmetic in macro Bad", id="size-arithmetic"
        ),
    ],
)
def test_zero_size_primitive_still_validates_its_fields(body, message):
    """A skipped primitive is not an unchecked one: malformed or unbound fields still reject."""
    with pytest.raises(GerberGeometryError, match=message):
        parse_gerber_geometry(HEADER + body + "%ADD10Bad*%D10*X0Y0D03*M02*")


@pytest.mark.parametrize("kind", ["C,0", "R,0X0", "O,0X0", "P,0X3X0"])
@pytest.mark.parametrize("use", ["X0Y0D03*", "X0Y0D02*X1000000Y0D01*"], ids=["flash", "stroke"])
def test_zero_size_standard_aperture_still_rejects_at_use(kind, use):
    """The macro allowance does not reach standard templates: a zero-size flash or stroke is invalid."""
    source = HEADER + f"%ADD10{kind}*%" + f"D10*{use}M02*"
    with pytest.raises(GerberGeometryError, match="Nonpositive aperture"):
        parse_gerber_geometry(source)


# KiCad 10's %AMRotRect body, byte-identical on every layer of a plot with a
# rotated rectangular pad (kicad-cli 10.0.8, issue #11454): five comments and
# one centre-line primitive, $1 the pad's x size, $2 its y size and $3 the pad
# rotation in degrees counterclockwise.
KICAD_ROTRECT = """%AMRotRect*
0 Rectangle, with rotation*
0 The origin of the aperture is its center*
0 $1 length*
0 $2 width*
0 $3 Rotation angle, in degrees counterclockwise*
0 Add horizontal line*
21,1,$1,$2,0,0,$3*%
"""

# The issue's reproduction: a 1.8 mm square rotated 225 degrees about its
# centre and flashed at Gerber (10, 10), which is board (10, -10).
ISSUE_REPRO = (
    "%FSLAX46Y46*%\n%MOMM*%\n"
    + KICAD_ROTRECT
    + "%ADD10RotRect,1.800000X1.800000X225.000000*%\nD10*\nX10000000Y10000000D03*\nM02*\n"
)


def _vertex_coords(image) -> list[float]:
    """A single-polygon image's distinct exterior vertices, sorted, as a flat ``[x, y, ...]``."""
    assert image.geom_type == "Polygon", image.geom_type
    return [coordinate for vertex in sorted(set(image.exterior.coords)) for coordinate in vertex]


def test_rotrect_issue_repro_flash_is_the_rotated_square():
    """Issue #11454: the 1.8 mm square at 225 degrees parses as a 3.24 mm² diamond.

    The macro's counterclockwise rotation happens in the Gerber y-up frame,
    which is flipped into the board's y-down frame afterwards, so the flash at
    Gerber (10, 10) is centred on board (10, -10) with its vertices on the
    axes through that point.
    """
    image = parse_gerber_geometry(ISSUE_REPRO).geometry
    diagonal = 0.9 * math.sqrt(2)
    assert image.area == pytest.approx(3.24, abs=1e-9)
    assert image.bounds == pytest.approx(
        (10 - diagonal, -10 - diagonal, 10 + diagonal, -10 + diagonal), abs=1e-9
    )
    assert _vertex_coords(image) == pytest.approx(
        [10 - diagonal, -10.0, 10.0, -10 - diagonal, 10.0, -10 + diagonal, 10 + diagonal, -10.0],
        abs=1e-9,
    )


def test_rotrect_nonsquare_flash_rotates_counterclockwise_in_the_gerber_frame():
    """A 2.4 x 1.0 mm land at 45 degrees, the flash kicad-cli 10.0.8 plots on F.Cu.

    The long side leaves the x axis towards +y in the Gerber (y-up) frame,
    which is up and to the right on the y-down board: 45 degrees
    counterclockwise, the angle the pad carries in the board file.
    """
    source = (
        HEADER
        + KICAD_ROTRECT
        + "%ADD10RotRect,2.400000X1.000000X45.000000*%\nD10*\nX5000000Y-5000000D03*\nM02*\n"
    )
    image = parse_gerber_geometry(source).geometry
    k = math.sqrt(2) / 2
    long, short = 1.7 * k, 0.7 * k  # (1.2 + 0.5) and (1.2 - 0.5) rotated onto the axes
    assert image.area == pytest.approx(2.4, abs=1e-9)
    assert _vertex_coords(image) == pytest.approx(
        [
            5 - long,
            5 + short,
            5 - short,
            5 + long,
            5 + short,
            5 - long,
            5 + long,
            5 - short,
        ],
        abs=1e-9,
    )
    assert image.bounds == pytest.approx((5 - long, 5 - long, 5 + long, 5 + long), abs=1e-9)
    # Along the long axis the land reaches 1.2 mm; along the short one only 0.5.
    assert image.covers(_point(5 + 0.8, 5 - 0.8)) and not image.covers(_point(5 + 0.8, 5 + 0.8))


def test_rotrect_30_degree_flash_matches_the_analytic_corner_and_gerbonara(tmp_path):
    """``21,1,4,1,0,0,30``: a 4 x 1 mm land at 30 degrees against a closed-form corner
    and against the independent gerbonara oracle on the same file."""
    pytest.importorskip("gerbonara", minversion="1.6.3")
    from tests._mask_gerbonara_oracle import read_native_gerber

    projection = tmp_path / "rotrect.gbr"
    projection.write_text(HEADER + "%AMROT*21,1,4,1,0,0,30*%\n%ADD10ROT*%\nD10*\nX0Y0D03*\nM02*\n")
    ours = parse_gerber_geometry(projection.read_text()).geometry
    # (2, 0.5) turned 30 degrees counterclockwise lands on (sqrt(3) - 0.25,
    # 1 + sqrt(3) / 4) in Gerber y-up; the board frame mirrors that y.
    assert ours.area == pytest.approx(4, abs=1e-9)
    assert ours.distance(_point(math.sqrt(3) - 0.25, -(1 + math.sqrt(3) / 4))) < 1e-9
    assert not ours.covers(_point(1.9, 1.2))
    reference = read_native_gerber(projection)
    assert ours.difference(reference.buffer(0.000005)).is_empty
    assert reference.difference(ours.buffer(0.000005)).is_empty
    assert ours.symmetric_difference(reference).area <= 0.000005 * reference.length


def test_rotrect_kicad_layer_flashes_match_independent_gerbonara(tmp_path):
    pytest.importorskip("gerbonara", minversion="1.6.3")
    from tests._mask_gerbonara_oracle import read_native_gerber

    # Both flashes of a kicad-cli 10.0.8 F.Cu plot: an SMD 2.4 x 1.0 mm land
    # at 45 degrees and a THT 1.8 mm square at 30 degrees, at board (5, 5) and
    # (12, 12).
    source = (
        HEADER
        + KICAD_ROTRECT
        + "%ADD10RotRect,2.400000X1.000000X45.000000*%\n"
        + "%ADD11RotRect,1.800000X1.800000X30.000000*%\n"
        + "D10*X5000000Y-5000000D03*D11*X12000000Y-12000000D03*M02*\n"
    )
    projection = tmp_path / "rotrect.gbr"
    projection.write_text(source)
    ours = parse_gerber_geometry(source).geometry
    reference = read_native_gerber(projection)
    assert sorted(part.area for part in ours.geoms) == pytest.approx([2.4, 3.24], abs=1e-9)
    assert ours.difference(reference.buffer(0.000005)).is_empty
    assert reference.difference(ours.buffer(0.000005)).is_empty
    assert ours.symmetric_difference(reference).area <= 0.000005 * reference.length


def test_rotrect_rotation_is_about_the_macro_origin_not_the_centre():
    """The rotation turns the whole primitive about the macro origin (0, 0).

    ``21,1,2,1,3,0,90``: a 2 x 1 mm rectangle centred at (3, 0) ends up as a
    1 x 2 mm rectangle centred at Gerber (0, 3), board (0, -3). Turning it
    about its own centre instead would leave it at board (3, 0).
    """
    source = HEADER + "%AMOff*21,1,2,1,3,0,90*%%ADD10Off*%D10*X0Y0D03*M02*"
    image = parse_gerber_geometry(source).geometry
    assert image.area == pytest.approx(2.0, abs=1e-9)
    assert image.bounds == pytest.approx((-0.5, -4.0, 0.5, -2.0), abs=1e-9)
    assert image.covers(_point(0.0, -3.0))


def test_rotrect_without_a_rotation_field_is_axis_aligned():
    # Six fields: the rotation is optional and defaults to zero.
    source = HEADER + "%AMRect*21,1,2,1,0.5,0.25*%%ADD10Rect*%D10*X0Y0D03*M02*"
    image = parse_gerber_geometry(source).geometry
    assert image.area == pytest.approx(2.0, abs=1e-9)
    assert image.bounds == pytest.approx((-0.5, -0.75, 1.5, 0.25), abs=1e-9)


def test_rotrect_clear_exposure_erases_and_a_leading_clear_erases_nothing():
    erased = parse_gerber_geometry(
        HEADER + "%AMBox*21,1,2,2,0,0*21,0,1,1,0,0*%%ADD10Box*%D10*X0Y0D03*M02*"
    ).geometry
    assert erased.area == pytest.approx(3.0, abs=1e-9)
    assert not erased.covers(_point(0, 0)) and erased.covers(_point(0.75, 0))
    leading = parse_gerber_geometry(
        HEADER + "%AMLC*21,0,1,1,0,0*21,1,2,2,0,0*%%ADD10LC*%D10*X0Y0D03*M02*"
    ).geometry
    assert leading.area == pytest.approx(4.0, abs=1e-9)


def test_rotrect_scales_with_inch_units():
    # Under %MOIN the macro lengths must land in millimetres exactly like the
    # standard R aperture on the same sizes.
    inch = "%FSLAX46Y46*%\n%MOIN*%\n%LPD*%\n"
    macro = inch + "%AMRect*21,1,0.1,0.2,0,0*%%ADD10Rect*%D10*X0Y0D03*M02*"
    standard = inch + "%ADD10R,0.1X0.2*%D10*X0Y0D03*M02*"
    image = parse_gerber_geometry(macro).geometry
    assert image.area == pytest.approx(0.1 * 0.2 * 25.4**2, rel=1e-9)
    assert image.area == pytest.approx(parse_gerber_geometry(standard).geometry.area, abs=1e-9)


@pytest.mark.parametrize(
    ("add", "message"),
    [
        pytest.param(
            "%AMBad*21,1,-1,1,0,0*%%ADD10Bad*%",
            "Nonpositive macro rectangle in macro Bad",
            id="negative-width",
        ),
        pytest.param(
            "%AMBad*21,1,1,-1,0,0*%%ADD10Bad*%",
            "Nonpositive macro rectangle in macro Bad",
            id="negative-height",
        ),
        pytest.param(
            "%AMBad*21,1,$1,1,0,0*%%ADD10Bad,-0.5*%",
            "Nonpositive macro rectangle in macro Bad",
            id="negative-parameter",
        ),
        pytest.param(
            KICAD_ROTRECT + "%ADD10RotRect,1.8X-1.8X45*%",
            "Nonpositive macro rectangle in macro RotRect",
            id="kicad-negative-size",
        ),
    ],
)
def test_negative_rotrect_size_still_rejects(add, message):
    with pytest.raises(GerberGeometryError, match=message):
        parse_gerber_geometry(HEADER + add + "D10*X0Y0D03*M02*")


@pytest.mark.parametrize(
    "zero",
    ["21,1,0,1,0,0*", "21,1,1,0,0,0*", "21,1,$1,$2,0,0*"],
    ids=["zero-width", "zero-height", "zero-parameters"],
)
def test_zero_size_rotrect_primitive_contributes_nothing(zero):
    source = HEADER + "%AMMix*" + zero + "21,1,2,2,0,0*%%ADD10Mix,0X0*%D10*X0Y0D03*M02*"
    image = parse_gerber_geometry(source).geometry
    assert image.area == pytest.approx(4.0, abs=1e-9)
    assert image.bounds == pytest.approx((-1.0, -1.0, 1.0, 1.0), abs=1e-9)


@pytest.mark.parametrize(
    "source",
    [
        pytest.param("%AMEmpty*21,1,0,1,0,0*%%ADD10Empty*%", id="zero-width"),
        pytest.param("%AMEmpty*21,1,1,0,0,0*%%ADD10Empty*%", id="zero-height"),
        pytest.param("%AMEmpty*21,1,$1,$2,0,0*%%ADD10Empty,0X1.8*%", id="zero-parameter"),
        pytest.param("%AMEmpty*21,0,1,1,0,0*21,1,0,0,0,0*%%ADD10Empty*%", id="clear-then-zero"),
        pytest.param("%AMEmpty*1,1,0,0,0*21,1,1,0,0,0*%%ADD10Empty*%", id="circle-and-rotrect"),
    ],
)
def test_macro_of_only_zero_size_rotrect_produces_no_geometry(source):
    with pytest.raises(GerberGeometryError, match="Macro Empty produced no geometry"):
        parse_gerber_geometry(HEADER + source + "D10*X0Y0D03*M02*")


@pytest.mark.parametrize(
    ("body", "message"),
    [
        pytest.param(
            "%AMBad*21,1,0,0,0,0,$9*%",
            r"Unbound macro parameter in macro Bad: \$9",
            id="rotation",
        ),
        pytest.param(
            "%AMBad*21,1,0,0,$9,0*%",
            r"Unbound macro parameter in macro Bad: \$9",
            id="centre",
        ),
        pytest.param(
            "%AMBad*21,1,0,0,0,0,1+2+3*%",
            "Unsupported arithmetic in macro Bad",
            id="rotation-arithmetic",
        ),
        pytest.param(
            "%AMBad*21,1,0x0,0,0,0*%",
            "Unsupported arithmetic in macro Bad",
            id="size-arithmetic",
        ),
    ],
)
def test_zero_size_rotrect_still_validates_its_fields(body, message):
    with pytest.raises(GerberGeometryError, match=message):
        parse_gerber_geometry(HEADER + body + "%ADD10Bad*%D10*X0Y0D03*M02*")


@pytest.mark.parametrize(
    "primitive",
    ["21,1,1,1,0", "21,1,1", "21,1,1,1,0,0,0,0"],
    ids=["five-fields", "three-fields", "eight-fields"],
)
def test_rotrect_rejects_any_other_field_count(primitive):
    # 21 takes <width>, <height>, <cx>, <cy> and an optional rotation: 6 or 7 fields.
    with pytest.raises(GerberGeometryError, match="parameter count in macro Bad"):
        parse_gerber_geometry(HEADER + f"%AMBad*{primitive}*%%ADD10Bad*%D10*X0Y0D03*M02*")


def test_draw_with_rotrect_aperture_rejects():
    source = HEADER + KICAD_ROTRECT + "%ADD10RotRect,1.8X1.8X45*%D10*X0Y0D02*X2000000Y0D01*M02*"
    with pytest.raises(GerberGeometryError, match="Draw with macro aperture: RotRect"):
        parse_gerber_geometry(source)
