"""Back-side placement via ``PCB.add_footprint_from_file`` (Issue #8581).

Also pins the shared ``(justify mirror)`` toggle both footprint-flip paths
delegate to (Issue #10918): ``FOOTPRINT.Flip`` toggles ``mirror`` on a text
whose layer is ``F.*``/``B.*``/``In<N>.Cu`` and leaves every side-neutral
layer exactly as authored -- measured black-box against the CI-pinned
``pcbnew`` 10.0.6 image.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from kicad_tools.schema.pcb import (
    PCB,
    _flip_side_layer,
    _layer_toggles_text_mirror,
    flip_footprint_children_to_back,
    toggle_text_mirror_effects,
)
from kicad_tools.sexp import parse_string

FIXTURES = Path(__file__).parent / "fixtures"
SOT = FIXTURES / "Test_Library.pretty" / "SOT-23-5.kicad_mod"
RES = FIXTURES / "KiCad10_Library.pretty" / "R_0603_1608Metric.kicad_mod"


def _place(path: Path, layer: str, rotation: float = 0.0, ref: str = "U1"):
    pcb = PCB.create(width=100, height=100)
    pcb.add_footprint_from_file(path, ref, 50, 50, rotation=rotation, layer=layer)
    return pcb, pcb._footprints[-1]._sexp_node


def _layer_names(node) -> list[str]:
    names: list[str] = []

    def walk(n):
        for child in n.iter_children():
            if child.tag == "layer":
                names.append(child.get_string(0))
            elif child.tag == "layers":
                names.extend(a.value for a in child.children if a.is_atom)
            else:
                walk(child)

    walk(node)
    return names


def _is_mirrored(text) -> bool:
    justify = text.find_child("effects").find_child("justify")
    return justify is not None and any(a.is_atom and a.value == "mirror" for a in justify.children)


def test_back_pads_on_back_layers():
    _, node = _place(SOT, "B.Cu")
    for pad in node.find_all("pad"):
        layers = [a.value for a in pad.find_child("layers").children if a.is_atom]
        assert sorted(layers) == ["B.Cu", "B.Mask", "B.Paste"]


def test_back_graphics_and_text_on_back_layers():
    _, node = _place(RES, "B.Cu", ref="R1")
    names = _layer_names(node)
    assert not [n for n in names if n.startswith("F.")]
    assert {"B.SilkS", "B.Fab", "B.CrtYd"} <= set(names)


def test_back_text_is_mirrored():
    _, node = _place(RES, "B.Cu", ref="R1")
    texts = [c for c in node.iter_children() if c.tag in ("property", "fp_text")]
    assert texts
    assert all(_is_mirrored(t) for t in texts)


def test_back_local_y_mirrored_and_pad_angle_follows_pcbnew():
    _, front = _place(SOT, "F.Cu")
    _, back = _place(SOT, "B.Cu", rotation=90)
    for fpad, bpad in zip(front.find_all("pad"), back.find_all("pad"), strict=True):
        f_at, b_at = fpad.find_child("at"), bpad.find_child("at")
        assert b_at.get_float(0) == pytest.approx(f_at.get_float(0))
        assert b_at.get_float(1) == pytest.approx(-f_at.get_float(1))
        # absolute pad angle = rotation - local angle (pcbnew Flip + SetOrientation)
        assert (b_at.get_float(2) or 0.0) == pytest.approx(90.0)


def test_back_text_angle_follows_pcbnew():
    _, node = _place(RES, "B.Cu", rotation=90, ref="R1")
    ref = next(
        c for c in node.iter_children() if c.tag == "property" and c.get_string(0) == "Reference"
    )
    # 180 + rotation - local(0) = 270
    assert ref.find_child("at").get_float(2) == pytest.approx(270.0)


def test_side_neutral_layers_unchanged():
    names = ("*.Cu", "In1.Cu", "Edge.Cuts", "F&B.Cu")
    assert [_flip_side_layer(n) for n in names] == list(names)


def test_front_placement_has_no_back_layers_or_mirror():
    _, node = _place(RES, "F.Cu", ref="R1")
    assert not [n for n in _layer_names(node) if n.startswith("B.")]
    for text in (c for c in node.iter_children() if c.tag in ("property", "fp_text")):
        assert not _is_mirrored(text)


def test_back_round_trips_through_save(tmp_path):
    pcb, _ = _place(SOT, "B.Cu")
    out = tmp_path / "b.kicad_pcb"
    pcb.save(out)
    fp = PCB.load(out).footprints[0]
    assert fp.layer == "B.Cu"
    assert all("B.Cu" in pad.layers for pad in fp.pads)


# --------------------------------------------------------------------------- #
# Issue #10918: ``mirror`` toggles on side-specific layers only                 #
# --------------------------------------------------------------------------- #

_SIDE_NEUTRAL_LAYERS = (
    "Dwgs.User",
    "Cmts.User",
    "Eco1.User",
    "Eco2.User",
    "Edge.Cuts",
    "Margin",
    "Rescue",
    *(f"User.{n}" for n in range(1, 46)),
)
_SIDE_SPECIFIC_LAYERS = (
    "F.Cu",
    "F.SilkS",
    "F.Fab",
    "F.Mask",
    "F.CrtYd",
    "B.Cu",
    "B.SilkS",
    "B.Fab",
    "B.Paste",
    "B.Adhes",
    "In1.Cu",
    "In2.Cu",
    "In30.Cu",
)

# A front-authored library footprint carrying every layer/mirror combination
# the rule distinguishes.
_MIXED_TEXTS_FOOTPRINT = """(footprint "Test:Mixed"
	(layer "F.Cu")
	(attr smd)
	(fp_text reference "REF**" (at 0 -3) (layer "F.SilkS")
		(effects (font (size 1 1)) (justify left)))
	(fp_text value "VAL**" (at 0 3.5) (layer "F.Fab")
		(effects (font (size 1 1))))
	(fp_text user "CMTS_PLAIN" (at -3 0) (layer "Cmts.User")
		(effects (font (size 1 1))))
	(fp_text user "CMTS_MIRROR" (at -3 1) (layer "Cmts.User")
		(effects (font (size 1 1)) (justify mirror)))
	(fp_text user "DWGS_LEFT_MIRROR" (at -3 2) (layer "Dwgs.User")
		(effects (font (size 1 1)) (justify left mirror)))
	(fp_text user "EDGE" (at -3 3) (layer "Edge.Cuts")
		(effects (font (size 1 1))))
	(fp_text user "SILK_LEFT_MIRROR" (at 0 2) (layer "F.SilkS")
		(effects (font (size 1 1)) (justify left mirror)))
	(fp_text user "SILK_CENTER_MIRROR" (at 0 3) (layer "F.SilkS")
		(effects (font (size 1 1)) (justify mirror)))
	(fp_text user "SILK_LEFT" (at 0 4) (layer "F.SilkS")
		(effects (font (size 1 1)) (justify left)))
	(fp_text user "INNER" (at 0 5) (layer "In1.Cu")
		(effects (font (size 1 1))))
	(fp_text user "INNER_MIRROR" (at 0 6) (layer "In1.Cu")
		(effects (font (size 1 1)) (justify right mirror)))
	(fp_text_box "SILK_BOX" (pts (xy 2 0) (xy 5 1.5)) (layer "F.SilkS")
		(effects (font (size 1 1)) (justify left top)))
	(fp_text_box "CMTS_BOX" (pts (xy 2 2) (xy 5 3.5)) (layer "Cmts.User")
		(effects (font (size 1 1)) (justify right mirror)))
	(pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu" "F.Paste" "F.Mask"))
)
"""

# What the CI-pinned ``pcbnew`` 10.0.6 ``FOOTPRINT.Flip`` writes for the
# footprint above at rotation 0 on a two-layer board (``In1.Cu`` keeps its
# name): ``mirror`` toggles on ``F.*``/``B.*``/``In<N>.Cu`` and nothing else
# changes.  KiCad turns ``fp_text reference``/``value`` into ``property``
# nodes on load; the kicad-tools placement keeps the authored nodes (with the
# reference renamed by ``add_footprint_from_file``), so those keys stay
# ``fp_text``.
_MIXED_TEXTS_AUTHORED = {
    "fp_text:U1": ("F.SilkS", ("left",)),
    "fp_text:VAL**": ("F.Fab", ()),
    "fp_text:CMTS_PLAIN": ("Cmts.User", ()),
    "fp_text:CMTS_MIRROR": ("Cmts.User", ("mirror",)),
    "fp_text:DWGS_LEFT_MIRROR": ("Dwgs.User", ("left", "mirror")),
    "fp_text:EDGE": ("Edge.Cuts", ()),
    "fp_text:SILK_LEFT_MIRROR": ("F.SilkS", ("left", "mirror")),
    "fp_text:SILK_CENTER_MIRROR": ("F.SilkS", ("mirror",)),
    "fp_text:SILK_LEFT": ("F.SilkS", ("left",)),
    "fp_text:INNER": ("In1.Cu", ()),
    "fp_text:INNER_MIRROR": ("In1.Cu", ("right", "mirror")),
    "fp_text_box:SILK_BOX": ("F.SilkS", ("left", "top")),
    "fp_text_box:CMTS_BOX": ("Cmts.User", ("right", "mirror")),
}
_MIXED_TEXTS_FLIPPED = {
    "fp_text:U1": ("B.SilkS", ("left", "mirror")),
    "fp_text:VAL**": ("B.Fab", ("mirror",)),
    "fp_text:CMTS_PLAIN": ("Cmts.User", ()),
    "fp_text:CMTS_MIRROR": ("Cmts.User", ("mirror",)),
    "fp_text:DWGS_LEFT_MIRROR": ("Dwgs.User", ("left", "mirror")),
    "fp_text:EDGE": ("Edge.Cuts", ()),
    "fp_text:SILK_LEFT_MIRROR": ("B.SilkS", ("left",)),
    "fp_text:SILK_CENTER_MIRROR": ("B.SilkS", ()),
    "fp_text:SILK_LEFT": ("B.SilkS", ("left", "mirror")),
    "fp_text:INNER": ("In1.Cu", ("mirror",)),
    "fp_text:INNER_MIRROR": ("In1.Cu", ("right",)),
    "fp_text_box:SILK_BOX": ("B.SilkS", ("left", "top", "mirror")),
    "fp_text_box:CMTS_BOX": ("Cmts.User", ("right", "mirror")),
}


# On a four-layer board the same flip also moves the inner copper texts
# ``In1.Cu -> In2.Cu`` (pcbnew 10.0.6, same measurement).
_MIXED_TEXTS_FLIPPED_4L = {
    **_MIXED_TEXTS_FLIPPED,
    "fp_text:INNER": ("In2.Cu", ("mirror",)),
    "fp_text:INNER_MIRROR": ("In2.Cu", ("right",)),
}


def _justify(effects) -> tuple[str, ...] | None:
    """The ``(justify ...)`` tokens under ``effects`` (``None``: no node)."""
    node = effects.find_child("justify") if effects is not None else None
    return tuple(str(v) for v in node.get_atoms()) if node is not None else None


def _text_tokens(footprint_node) -> dict[str, tuple[str | None, tuple[str, ...]]]:
    """``{key: (layer, justify tokens)}`` of a footprint node's texts, file order kept."""
    out: dict[str, tuple[str | None, tuple[str, ...]]] = {}
    for child in footprint_node.iter_children():
        if child.tag == "property":
            key = f"property:{child.get_string(0)}"
        elif child.tag == "fp_text":
            key = f"fp_text:{child.get_string(1)}"
        elif child.tag == "fp_text_box":
            key = f"fp_text_box:{child.get_string(0)}"
        else:
            continue
        layer = child.find_child("layer")
        out[key] = (
            layer.get_string(0) if layer is not None else None,
            _justify(child.find_child("effects")) or (),
        )
    return out


def _place_mixed(tmp_path: Path, layer: str) -> PCB:
    path = tmp_path / "Mixed.kicad_mod"
    if not path.exists():
        path.write_text(_MIXED_TEXTS_FOOTPRINT)
    pcb = PCB.create(width=100, height=100)
    pcb.add_footprint_from_file(path, "U1", 50, 50, layer=layer, value="VAL**")
    return pcb


@pytest.mark.parametrize("layer", _SIDE_SPECIFIC_LAYERS)
def test_side_specific_layers_toggle_text_mirror(layer: str):
    assert _layer_toggles_text_mirror(layer) is True


@pytest.mark.parametrize("layer", _SIDE_NEUTRAL_LAYERS)
def test_side_neutral_layers_keep_text_mirror(layer: str):
    assert _layer_toggles_text_mirror(layer) is False


@pytest.mark.parametrize("layer", ("", "*.Cu", "F&B.Cu", "Inner", "In.Cu", "In1", "User.1.Cu"))
def test_layer_names_outside_the_rule_keep_text_mirror(layer: str):
    assert _layer_toggles_text_mirror(layer) is False


def test_toggle_adds_mirror_creating_effects_and_justify():
    bare = parse_string('(fp_text user "X" (at 0 0) (layer "F.SilkS"))')
    assert toggle_text_mirror_effects(bare) is True
    assert _justify(bare.find_child("effects")) == ("mirror",)

    centred = parse_string(
        '(fp_text user "X" (at 0 0) (layer "B.Fab") (effects (font (size 1 1))))'
    )
    assert toggle_text_mirror_effects(centred) is True
    assert _justify(centred.find_child("effects")) == ("mirror",)

    empty_justify = parse_string(
        '(fp_text user "X" (at 0 0) (layer "B.Fab") (effects (font (size 1 1)) (justify)))'
    )
    assert toggle_text_mirror_effects(empty_justify) is True
    assert _justify(empty_justify.find_child("effects")) == ("mirror",)

    left = parse_string(
        '(fp_text user "X" (at 0 0) (layer "B.Fab") (effects (font (size 1 1)) (justify left)))'
    )
    assert toggle_text_mirror_effects(left) is True
    assert _justify(left.find_child("effects")) == ("left", "mirror")
    assert "(justify left mirror)" in left.to_string()


def test_toggle_removes_mirror_keeping_other_tokens():
    node = parse_string(
        '(fp_text user "X" (at 0 0) (layer "F.SilkS") '
        "(effects (font (size 1 1)) (justify left mirror)))"
    )
    assert toggle_text_mirror_effects(node) is True
    effects = node.find_child("effects")
    assert _justify(effects) == ("left",)
    assert effects.find_child("font") is not None


def test_toggle_drops_emptied_justify_node():
    node = parse_string(
        '(fp_text user "X" (at 0 0) (layer "F.SilkS") (effects (font (size 1 1)) (justify mirror)))'
    )
    assert toggle_text_mirror_effects(node) is True
    assert node.find_child("effects").find_child("justify") is None
    assert "(justify)" not in node.to_string()


def test_toggle_leaves_side_neutral_text_byte_identical():
    for layer in ("Cmts.User", "Dwgs.User", "Edge.Cuts", "User.45"):
        for tokens in ("", "(justify left)", "(justify mirror)", "(justify left mirror)"):
            effects = "(effects (font (size 1 1)))"
            if tokens:
                effects = f"(effects (font (size 1 1)) {tokens})"
            node = parse_string(f'(fp_text user "X" (at 0 0) (layer "{layer}") {effects})')
            before = node.to_string()
            assert toggle_text_mirror_effects(node) is False, (layer, tokens)
            assert node.to_string() == before, (layer, tokens)


def test_toggle_creates_nothing_on_side_neutral_text_without_effects():
    node = parse_string('(fp_text user "X" (at 0 0) (layer "Cmts.User"))')
    assert toggle_text_mirror_effects(node) is False
    assert node.find_child("effects") is None


@pytest.mark.parametrize("layer", ("In1.Cu", "In2.Cu", "In30.Cu"))
def test_toggle_on_inner_copper_without_renaming_the_layer(layer: str):
    # pcbnew toggles ``mirror`` here even on a two-layer board, where the
    # layer name cannot change.
    node = parse_string(
        f'(fp_text user "X" (at 0 0) (layer "{layer}") (effects (font (size 1 1))))'
    )
    assert toggle_text_mirror_effects(node) is True
    assert node.find_child("layer").get_string(0) == layer
    assert _justify(node.find_child("effects")) == ("mirror",)
    assert toggle_text_mirror_effects(node) is True
    assert node.find_child("effects").find_child("justify") is None


def test_toggle_waits_for_a_layer_and_a_text_node():
    # The rule reads the node's own ``(layer ...)``: absent, nothing toggles.
    no_layer = parse_string('(fp_text user "X" (at 0 0) (effects (font (size 1 1))))')
    assert toggle_text_mirror_effects(no_layer) is False
    assert _justify(no_layer.find_child("effects")) is None


def test_back_placement_toggles_mirror_per_layer(tmp_path: Path):
    pcb = _place_mixed(tmp_path, "B.Cu")
    assert _text_tokens(pcb._footprints[-1]._sexp_node) == _MIXED_TEXTS_FLIPPED


def test_front_placement_leaves_every_text_as_authored(tmp_path: Path):
    pcb = _place_mixed(tmp_path, "F.Cu")
    assert _text_tokens(pcb._footprints[-1]._sexp_node) == _MIXED_TEXTS_AUTHORED


def test_back_placement_double_flip_restores_text_tokens(tmp_path: Path):
    pcb = _place_mixed(tmp_path, "B.Cu")
    node = pcb._footprints[-1]._sexp_node
    assert _text_tokens(node) == _MIXED_TEXTS_FLIPPED
    flip_footprint_children_to_back(node, 0.0)
    assert _text_tokens(node) == _MIXED_TEXTS_AUTHORED
    assert "(justify)" not in node.to_string()


def test_back_placement_on_four_layers_moves_and_toggles_inner_copper(tmp_path: Path):
    path = tmp_path / "Mixed.kicad_mod"
    path.write_text(_MIXED_TEXTS_FOOTPRINT)
    pcb = PCB.create(width=100, height=100, layers=4)
    pcb.add_footprint_from_file(path, "U1", 50, 50, layer="B.Cu", value="VAL**")
    assert _text_tokens(pcb._footprints[-1]._sexp_node) == _MIXED_TEXTS_FLIPPED_4L


def test_back_placement_text_tokens_survive_save(tmp_path: Path):
    pcb = _place_mixed(tmp_path, "B.Cu")
    out = tmp_path / "back.kicad_pcb"
    pcb.save(out)
    assert _text_tokens(PCB.load(out).footprints[0]._sexp_node) == _MIXED_TEXTS_FLIPPED
