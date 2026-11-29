"""A footprint property pins a through-hole part's CPL centroid (#10936).

The #7433 pad-bbox centre moves whenever a land is reshaped, though the body,
the holes and the origin stayed put.  A footprint may therefore declare its
placement centre with two properties::

    (property "CPL Centroid" "0.4, 2.9")             ; footprint-local mm, front view
    (property "CPL Centroid Footprint" "Lib:Name")   ; the footprint it was written for

Expected board-frame offsets follow the #3739/#7433 convention:
``rotate_pad_offset(lx, ly, rotation)``, with the local Y negated first on the
bottom side -- the mirror KiCad's ``Flip`` writes into a back-side footprint's
pads, which is why the bottom cases below store their pads with local Y
negated (``sign=-1``) while the declaration stays in the front frame.
"""

from __future__ import annotations

import csv
import io
import logging
from pathlib import Path

import pytest

from kicad_tools.exceptions import ConfigurationError
from kicad_tools.export import assembly as assembly_module
from kicad_tools.export.pnp import (
    PnPExportConfig,
    _tht_centroid_offset,
    export_pnp,
    extract_tht_exclusions,
)
from kicad_tools.schema.pcb import PCB

_NAME = "Package_TO_SOT_THT:TO-220F-3_Vertical"

# A TO-220-like part: gate, source (tab) and drain lands, not symmetric about
# the origin.  ``_AFTER`` is the reported change -- gate land reshaped,
# source land shortened -- with the holes and the origin untouched.
_SITES = ((-2.54, 0.0), (0.0, 0.4), (2.54, 0.0))
_BEFORE = ((1.5, 2.5), (3.5, 3.3), (1.5, 2.5))
_AFTER = ((2.2, 1.8), (3.5, 1.8), (1.5, 2.5))
# Their #7433 pad-bbox centres (board frame, Y down), hand-computed at 0 deg.
_BBOX_BEFORE = (0.0, 0.4)
_BBOX_AFTER = (-0.175, 0.025)

# The declared body centre: both components non-zero so a swapped or dropped
# axis cannot pass.
_LX, _LY = 0.4, 2.9

# (layer, angle, dx, dy): board-frame (Y down) offset of the declared centre,
# spelled out so a sign error in the implementation cannot hide in a helper.
_CASES = [
    ("F.Cu", 0, _LX, _LY),
    ("F.Cu", 90, _LY, -_LX),
    ("F.Cu", 180, -_LX, -_LY),
    ("F.Cu", 270, -_LY, _LX),
    ("B.Cu", 0, _LX, -_LY),
    ("B.Cu", 90, -_LY, -_LX),
    ("B.Cu", 180, -_LX, _LY),
    ("B.Cu", 270, _LY, _LX),
]
_IDS = [f"{layer}-{angle}" for layer, angle, *_ in _CASES]


def _pads(lands, angle: int, sign: int) -> str:
    # KiCad writes pad rotation as absolute (footprint rotation included).
    return "".join(
        f'(pad "{i + 1}" thru_hole rect (at {x} {sign * y:.2f} {angle})'
        f' (size {w} {h}) (drill 1.0) (layers "*.Cu" "*.Mask"))'
        for i, ((x, y), (w, h)) in enumerate(zip(_SITES, lands, strict=True))
    )


def _declared(centre: str = "0.4, 2.9", name: str | None = _NAME) -> str:
    props = f'(property "CPL Centroid" "{centre}")'
    if name is not None:
        props += f' (property "CPL Centroid Footprint" "{name}")'
    return props + " "


def _pcb(
    *,
    layer: str = "F.Cu",
    angle: int = 0,
    sign: int = 1,
    lands=_BEFORE,
    props: str = "",
    aux: tuple[float, float] = (0.0, 0.0),
    attr: str = "through_hole",
    name: str = _NAME,
    pads: str | None = None,
) -> str:
    return f"""(kicad_pcb (version 20240108) (generator "test")
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))
  (setup (aux_axis_origin {aux[0]} {aux[1]}))
  (footprint "{name}" (layer "{layer}") (at 100 50 {angle}) (attr {attr})
    (property "Reference" "Q1") (property "Value" "FET") {props}{pads if pads is not None else _pads(lands, angle, sign)})
)
"""


def _load(root: Path, text: str, stem: str = "b") -> tuple[PCB, Path]:
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"{stem}.kicad_pcb"
    path.write_text(text)
    return PCB.load(path), path


def _footprint(root: Path, text: str, stem: str = "b"):
    (pcb, _) = _load(root, text, stem)
    (fp,) = pcb.footprints
    return fp


def _cpl(pcb: PCB, path: Path, **kwargs) -> str:
    return export_pnp(pcb.footprints, "jlcpcb", pcb_path=path, **kwargs)


def _row(cpl: str) -> dict[str, str]:
    (row,) = list(csv.DictReader(io.StringIO(cpl)))
    return row


def _xy(row: dict[str, str]) -> tuple[float, float]:
    return float(row["Mid X"].removesuffix("mm")), float(row["Mid Y"].removesuffix("mm"))


def _side_pcb(**kwargs) -> str:
    layer = kwargs.get("layer", "F.Cu")
    kwargs.setdefault("sign", -1 if layer == "B.Cu" else 1)
    return _pcb(**kwargs)


# --- declared centre: rotation, side, aux origin -------------------------------


@pytest.mark.parametrize(("layer", "angle", "dx", "dy"), _CASES, ids=_IDS)
def test_declared_centroid_offset_numeric(tmp_path, layer, angle, dx, dy):
    """The declared centre lands where a pad at that local offset would."""
    for lands in (_BEFORE, _AFTER):
        fp = _footprint(
            tmp_path, _side_pcb(layer=layer, angle=angle, lands=lands, props=_declared())
        )
        assert _tht_centroid_offset(fp) == pytest.approx((dx, dy), abs=1e-9)


@pytest.mark.parametrize("aux", [(0.0, 0.0), (10.0, 20.0)], ids=["aux-origin-0", "aux-origin-set"])
@pytest.mark.parametrize(("layer", "angle", "dx", "dy"), _CASES, ids=_IDS)
def test_declared_centre_exports_in_the_cpl_frame(tmp_path, aux, layer, angle, dx, dy):
    """Mid X/Y: declared centre, rotated, mirrored on the bottom, less the aux origin."""
    pcb, path = _load(tmp_path, _side_pcb(layer=layer, angle=angle, props=_declared(), aux=aux))
    x, y = _xy(_row(_cpl(pcb, path)))
    ax, ay = aux
    assert x == pytest.approx(100 + dx - ax, abs=1e-3)
    assert y == pytest.approx(ay - (50 + dy), abs=1e-3)


@pytest.mark.parametrize(("layer", "angle", "dx", "dy"), _CASES, ids=_IDS)
def test_declared_centroid_replaces_the_pad_bbox(tmp_path, layer, angle, dx, dy):
    """With the declaration the lands no longer have a say; without it they do."""
    declared = _tht_centroid_offset(
        _footprint(tmp_path, _side_pcb(layer=layer, angle=angle, props=_declared()))
    )
    plain = _tht_centroid_offset(_footprint(tmp_path, _side_pcb(layer=layer, angle=angle), "plain"))
    assert declared == pytest.approx((dx, dy), abs=1e-9)
    assert declared != pytest.approx(plain)


# --- the reported case: only the land artwork changed --------------------------


@pytest.mark.parametrize(
    ("layer", "angle"), [("F.Cu", 0), ("F.Cu", 90), ("B.Cu", 0), ("B.Cu", 270)]
)
def test_land_artwork_change_leaves_the_row_byte_identical(tmp_path, layer, angle):
    """Reshaping lands moved the #7433 CPL; a declared centre pins it."""
    plain = [
        _cpl(*_load(tmp_path / "plain", _side_pcb(layer=layer, angle=angle, lands=lands), stem))
        for lands, stem in ((_BEFORE, "before"), (_AFTER, "after"))
    ]
    assert plain[0] != plain[1]

    pinned = [
        _cpl(
            *_load(
                tmp_path / "pinned",
                _side_pcb(layer=layer, angle=angle, lands=lands, props=_declared()),
                stem,
            )
        )
        for lands, stem in ((_BEFORE, "before"), (_AFTER, "after"))
    ]
    assert pinned[0] == pinned[1]
    assert pinned[0] != plain[0]


def test_pad_bbox_fallback_is_unchanged(tmp_path):
    """No properties: the #7433 pad-bbox centre, exactly as before."""
    for lands, expected, stem in (
        (_BEFORE, _BBOX_BEFORE, "before"),
        (_AFTER, _BBOX_AFTER, "after"),
    ):
        fp = _footprint(tmp_path, _pcb(lands=lands), stem)
        assert _tht_centroid_offset(fp) == pytest.approx(expected, abs=1e-9)


# --- malformed declarations -----------------------------------------------------


@pytest.mark.parametrize(
    "value",
    [
        "gate",  # non-numeric
        "1",  # wrong arity: one number
        "1,2,3",  # wrong arity: three
        "1,",  # wrong arity: trailing separator
        "1.0-0.5",  # no separator between the numbers
        "",  # present but empty
        "   ",
        "nan, 0",
        "0, inf",
        "-Infinity, 0",
        "1e999, 0",  # parses, but overflows to inf
    ],
)
def test_malformed_centroid_is_an_error_naming_the_reference(tmp_path, value):
    pcb, path = _load(tmp_path, _pcb(props=_declared(centre=value)))
    (fp,) = pcb.footprints

    with pytest.raises(ConfigurationError, match="Q1") as excinfo:
        _tht_centroid_offset(fp)
    assert "CPL Centroid" in str(excinfo.value)
    # The export must fail too, never silently fall back to the pad bbox.
    with pytest.raises(ConfigurationError, match="Q1"):
        _cpl(pcb, path)


def test_malformed_centroid_on_an_smd_footprint_is_still_an_error(tmp_path):
    pads = '(pad "1" smd rect (at -0.9 0) (size 0.8 1) (layers "F.Cu" "F.Paste" "F.Mask"))'
    fp = _footprint(tmp_path, _pcb(attr="smd", pads=pads, props=_declared(centre="1")))
    with pytest.raises(ConfigurationError, match="Q1"):
        _tht_centroid_offset(fp)


# --- the footprint-name guard ---------------------------------------------------


@pytest.mark.parametrize(
    ("props", "named_in_warning"),
    [
        (_declared(name="Package_TO_SOT_THT:TO-247-3_Vertical"), "TO-247-3_Vertical"),
        (_declared(name="TO-220F-3_Vertical"), "TO-220F-3_Vertical"),  # bare name is not the lib id
        (_declared(name=""), ""),
        (_declared(name=None), ""),
    ],
    ids=["other-footprint", "bare-name", "empty-name", "no-name-property"],
)
def test_centroid_not_authored_for_this_footprint_is_ignored(
    tmp_path, caplog, props, named_in_warning
):
    """A stale centre is never applied: warn, then use the #7433 pad bbox."""
    pcb, path = _load(tmp_path, _pcb(lands=_AFTER, props=props))
    plain, plain_path = _load(tmp_path / "plain", _pcb(lands=_AFTER), "plain")

    with caplog.at_level(logging.WARNING, logger="kicad_tools.export.pnp"):
        cpl = _cpl(pcb, path)

    assert "Q1" in caplog.text
    assert "CPL Centroid Footprint" in caplog.text
    assert named_in_warning in caplog.text
    assert cpl == _cpl(plain, plain_path)
    (fp,) = pcb.footprints
    assert _tht_centroid_offset(fp) == pytest.approx(_BBOX_AFTER, abs=1e-9)


# --- scope of the declaration ---------------------------------------------------


def test_centroid_on_an_smd_footprint_is_ignored_with_a_warning(tmp_path, caplog):
    pads = (
        '(pad "1" smd rect (at -0.9 0) (size 0.8 1) (layers "F.Cu" "F.Paste" "F.Mask"))'
        '(pad "2" smd rect (at 0.9 0) (size 0.8 1) (layers "F.Cu" "F.Paste" "F.Mask"))'
    )
    declared, declared_path = _load(
        tmp_path / "declared", _pcb(attr="smd", pads=pads, props=_declared())
    )
    plain, plain_path = _load(tmp_path / "plain", _pcb(attr="smd", pads=pads))

    with caplog.at_level(logging.WARNING, logger="kicad_tools.export.pnp"):
        cpl = _cpl(declared, declared_path)

    assert "Q1" in caplog.text
    assert cpl == _cpl(plain, plain_path)


def test_footprint_without_numbered_pads_uses_the_declared_centre(tmp_path):
    """A THT attribute with only an unnumbered peg: the bbox fallback is the origin."""
    pads = '(pad "" np_thrd circle (at 0 0) (size 3.2 3.2) (drill 3.2) (layers "*.Cu" "*.Mask"))'
    assert _tht_centroid_offset(_footprint(tmp_path, _pcb(pads=pads))) == (0.0, 0.0)
    fp = _footprint(
        tmp_path, _pcb(pads=pads, angle=90, props=_declared(), aux=(10.0, 20.0)), "declared"
    )
    assert _tht_centroid_offset(fp) == pytest.approx((_LY, -_LX), abs=1e-9)


@pytest.mark.parametrize(
    ("centre", "expected"),
    [
        ("0.4 2.9", (_LX, _LY)),  # whitespace separator
        ("(0.4, 2.9)", (_LX, _LY)),  # parenthesised
        (" 0.4,-2.9 ", (_LX, -_LY)),  # sign and padding
        ("4e-1,2.9", (_LX, _LY)),  # exponent
        ("+.4,2.90", (_LX, _LY)),  # no leading digit
    ],
)
def test_centroid_value_forms(tmp_path, centre, expected):
    fp = _footprint(tmp_path, _pcb(props=_declared(centre=centre)))
    assert _tht_centroid_offset(fp) == pytest.approx(expected, abs=1e-9)


@pytest.mark.parametrize(
    "props",
    [
        '(property "cpl centroid" "0.4, 2.9") (property "CPL CENTROID FOOTPRINT" "' + _NAME + '") ',
        '(property "CPL Centroid" "0.4, 2.9") (property "Cpl Centroid Footprint" "' + _NAME + '") ',
    ],
    ids=["lower", "mixed-case"],
)
def test_property_names_match_case_insensitively(tmp_path, props):
    fp = _footprint(tmp_path, _pcb(props=props))
    assert _tht_centroid_offset(fp) == pytest.approx((_LX, _LY), abs=1e-9)


# --- one change point serves export and verification ---------------------------


def test_tht_exclusion_list_uses_the_declared_centre(tmp_path):
    pcb, _ = _load(
        tmp_path, _side_pcb(layer="B.Cu", angle=270, props=_declared(), aux=(10.0, 20.0))
    )
    (excluded,) = extract_tht_exclusions(
        pcb.footprints, PnPExportConfig(exclude_tht=True), (10.0, 20.0)
    )
    assert (excluded.x, excluded.y) == pytest.approx((100 + _LY - 10, 20 - (50 + _LX)), abs=1e-9)


def test_rotation_review_feeds_the_same_coordinates_as_the_cpl(tmp_path, monkeypatch):
    """``review_cpl_rotations`` re-derives the shipped rows through the same path."""
    pcb, path = _load(tmp_path, _side_pcb(layer="B.Cu", angle=90, lands=_AFTER, props=_declared()))
    seen: dict[str, tuple[float, float]] = {}
    real = assembly_module.review_rotations

    def spy(placements, *args, **kwargs):
        seen.update({p.reference: (p.x, p.y) for p in placements})
        return real(placements, *args, **kwargs)

    monkeypatch.setattr(assembly_module, "review_rotations", spy)
    assembly_module.review_cpl_rotations(path, "jlcpcb")

    assert seen["Q1"] == pytest.approx(_xy(_row(_cpl(pcb, path))), abs=1e-9)
