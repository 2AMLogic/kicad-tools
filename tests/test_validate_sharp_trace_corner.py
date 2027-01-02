"""Tests for the ``sharp_trace_corner`` rule (#8840)."""

from itertools import pairwise

import pytest

from kicad_tools.schema.pcb import PCB
from kicad_tools.validate.checker import DRCChecker
from kicad_tools.validate.rules.sharp_trace_corner import SharpTraceCornerRule

pytest.importorskip("shapely")


def _seg(a, b, layer="F.Cu", net=1):
    return (
        f"(segment (start {a[0]} {a[1]}) (end {b[0]} {b[1]}) (width 0.2) "
        f'(layer "{layer}") (net {net}))'
    )


_STACK = ("F.Cu", "In1.Cu", "In2.Cu", "B.Cu")
_INNER = ("In1.Cu", "In2.Cu")


def _board(*segs: str, four_layer: bool = False) -> str:
    inner = '(1 "In1.Cu" signal) (2 "In2.Cu" signal) ' if four_layer else ""
    return f"""(kicad_pcb (version 20240108) (generator "test")
  (layers (0 "F.Cu" signal) {inner}(31 "B.Cu" signal) (44 "Edge.Cuts" user))
  (net 0 "") (net 1 "SIG") (net 2 "OTHER")
  {"".join(segs)}
)
"""


def _check(tmp_path, *segs, four_layer: bool = False):
    p = tmp_path / "b.kicad_pcb"
    p.write_text(_board(*segs, four_layer=four_layer))
    return SharpTraceCornerRule().check(PCB.load(str(p)), None).violations


def test_acute_corner_flagged(tmp_path):
    v = _check(tmp_path, _seg((0, 0), (10, 0)), _seg((10, 0), (0, 3)))
    assert [(x.rule_id, x.severity) for x in v] == [("sharp_trace_corner", "warning")]
    assert v[0].actual_value < 90 and v[0].layer == "F.Cu"
    # Issue #9037: a two-segment bend is the fab-equivalent population.
    assert v[0].corner_class == "bend"
    assert "junction" not in v[0].message


def test_clean_corners_not_flagged(tmp_path):
    # 90 deg, 135 deg and collinear joints are fine.
    assert _check(tmp_path, _seg((0, 0), (10, 0)), _seg((10, 0), (10, 10))) == []
    assert _check(tmp_path, _seg((0, 0), (10, 0)), _seg((10, 0), (20, 10))) == []
    assert _check(tmp_path, _seg((0, 0), (10, 0)), _seg((10, 0), (20, 0))) == []


def test_different_net_or_layer_not_joined(tmp_path):
    assert _check(tmp_path, _seg((0, 0), (10, 0)), _seg((10, 0), (0, 3), net=2)) == []
    assert _check(tmp_path, _seg((0, 0), (10, 0)), _seg((10, 0), (0, 3), layer="B.Cu")) == []


def test_checker_method_registered(tmp_path):
    assert "check_sharp_trace_corner" in DRCChecker.CHECK_ALL_METHODS
    p = tmp_path / "b.kicad_pcb"
    p.write_text(_board(_seg((0, 0), (10, 0)), _seg((10, 0), (0, 3))))
    checker = DRCChecker(PCB.load(str(p)), manufacturer="jlcpcb", layers=2)
    assert checker.check_sharp_trace_corner().violations[0].rule_id == "sharp_trace_corner"


def test_zero_length_segment_artifact_not_flagged(tmp_path):
    # A 0.0004 mm stub makes start~start match first; the true bend is 135 deg.
    v = _check(
        tmp_path,
        _seg((17.775, 33.0), (17.775, 32.9996)),
        _seg((17.775, 32.9996), (17.139, 32.3636)),
    )
    assert v == []


def test_vertex_buried_under_same_net_pad_not_flagged(tmp_path):
    pad = (
        '(footprint "Test:FP" (layer "F.Cu") (uuid "fp") (at 10 0)\n'
        '  (property "Reference" "C1" (at 0 -2 0) (layer "F.SilkS"))\n'
        '  (pad "1" smd rect (at 0 0) (size 1.6 1.6) (layers "F.Cu") (net 1 "SIG")))\n'
    )
    p = tmp_path / "b.kicad_pcb"
    p.write_text(_board(_seg((0, 0), (10, 0)), _seg((10, 0), (0, 3)), pad))
    assert SharpTraceCornerRule().check(PCB.load(str(p)), None).violations == []


def _long_pad(rotation: int = 0) -> str:
    # A 1.475 x 0.3 mm LQFP-style land: its inscribed circle (r 0.15) is far
    # smaller than its copper.
    return (
        f'(footprint "Test:FP" (layer "F.Cu") (uuid "fp") (at 10 0 {rotation})\n'
        '  (property "Reference" "U1" (at 0 -2 0) (layer "F.SilkS"))\n'
        f'  (pad "1" smd rect (at 0 0 {rotation}) (size 1.475 0.3) (layers "F.Cu") '
        '(net 1 "SIG")))\n'
    )


@pytest.mark.parametrize("rotation", [0, 90])
def test_vertex_inside_elongated_pad_off_centre_not_flagged(tmp_path, rotation):
    # Issue #9037: a vertex 0.5 mm along an elongated pad lies under pad copper
    # but outside its inscribed circle; the pad fills the wedge.
    for offset in (0.5, -0.5):
        vx, vy = (10 + offset, 0) if rotation == 0 else (10, offset)
        p = tmp_path / f"b{rotation}{offset}.kicad_pcb"
        p.write_text(
            _board(_seg((0, vy), (vx, vy)), _seg((vx, vy), (0, vy + 3)), _long_pad(rotation))
        )
        assert SharpTraceCornerRule().check(PCB.load(str(p)), None).violations == [], offset


@pytest.mark.parametrize("rotation", [0, 90])
def test_vertex_just_outside_elongated_pad_still_flagged(tmp_path, rotation):
    # Beyond the pad's end (half-length 0.7375 mm) the wedge is open copper.
    vx, vy = (10.9, 0) if rotation == 0 else (10, 0.9)
    p = tmp_path / "b.kicad_pcb"
    p.write_text(_board(_seg((0, vy), (vx, vy)), _seg((vx, vy), (0, vy + 3)), _long_pad(rotation)))
    v = SharpTraceCornerRule().check(PCB.load(str(p)), None).violations
    assert [x.rule_id for x in v] == ["sharp_trace_corner"]


def test_vertex_inside_other_net_pad_still_flagged(tmp_path):
    pad = _long_pad().replace('(net 1 "SIG")', '(net 2 "OTHER")')
    p = tmp_path / "b.kicad_pcb"
    p.write_text(_board(_seg((0, 0), (10.5, 0)), _seg((10.5, 0), (0, 3)), pad))
    assert [x.rule_id for x in SharpTraceCornerRule().check(PCB.load(str(p)), None).violations] == [
        "sharp_trace_corner"
    ]


def _wseg(a, b, width, layer="F.Cu", net=1):
    return (
        f"(segment (start {a[0]} {a[1]}) (end {b[0]} {b[1]}) (width {width}) "
        f'(layer "{layer}") (net {net}))'
    )


@pytest.mark.parametrize("layer", _STACK)
def test_vertex_at_through_via_on_inner_layer_not_flagged(tmp_path, layer):
    # The pair names only the outer layers; the barrel is copper on all four.
    via = '(via (at 10 0) (size 0.65) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1))'
    segs = (_seg((0, 0), (10, 0), layer=layer), _seg((10, 0), (0, 3), layer=layer))
    assert _check(tmp_path, *segs, via, four_layer=True) == []


def test_width_filled_hairpin_not_flagged(tmp_path):
    # Out and back 0.08 mm apart with 0.18 mm traces: the copper is solid.
    v = _check(
        tmp_path,
        _wseg((0, 31.72), (10, 31.72), 0.18),
        _wseg((10, 31.72), (8, 31.80), 0.18),
    )
    assert v == []


def test_thin_trace_inside_wide_trace_not_flagged(tmp_path):
    v = _check(
        tmp_path,
        _wseg((0, 0), (10, 0), 2.0),
        _wseg((10, 0), (6, 0.9), 0.25),
    )
    assert v == []


def test_stacked_duplicate_segments_reported_once(tmp_path):
    v = _check(
        tmp_path,
        _seg((0, 0), (10, 0)),
        _seg((0, 0), (10, 0)),
        _seg((10, 0), (0, 3)),
        _seg((10, 0), (0, 3)),
    )
    assert len(v) == 1
    # Duplicated legs count once: the vertex is still a bend, not a junction.
    assert v[0].corner_class == "bend"


# Issue #9037: three same-net segments meeting at one vertex (headings 180,
# 163.3 and 90 deg from the vertex; both acute pairs have open wedges).
def _junction_segs(layer="F.Cu", net=1):
    return (
        _seg((0, 0), (10, 0), layer=layer, net=net),
        _seg((10, 0), (0, 3), layer=layer, net=net),
        _seg((10, 0), (10, 10), layer=layer, net=net),
    )


def test_open_air_junction_reported_with_junction_sub_type(tmp_path):
    # The table's "junction of 3 or more segments, in the open" class: still
    # reported (operator ruling on #8848) but separable from a bend.
    v = _check(tmp_path, *_junction_segs())
    assert len(v) == 1
    assert v[0].corner_class == "junction"
    assert v[0].actual_value < 90
    assert "3-way junction" in v[0].message


@pytest.mark.parametrize("split", [False, True])
@pytest.mark.parametrize("shape", ["acute", "orthogonal", "buried"])
def test_branch_at_track_interior_matches_explicit_split(tmp_path, split, shape):
    carrier = [_seg((5, 0), (10, 0)), _seg((10, 0), (15, 0))] if split else [_seg((5, 0), (15, 0))]
    branch = _seg((10, 0), (10, 4) if shape == "orthogonal" else (14, 4))
    pads = [_long_pad()] if shape == "buried" else []
    hits = _check(tmp_path, *carrier, branch, *pads)
    if shape != "acute":
        assert hits == []
        return
    assert len(hits) == 1
    hit = hits[0]
    assert (hit.nets, hit.layer, hit.location) == (("SIG",), "F.Cu", (10, 0))
    assert hit.actual_value == pytest.approx(45)
    assert hit.corner_class == "junction" and "3-way junction" in hit.message


def test_multiple_taps_on_reversed_and_stacked_carrier(tmp_path):
    taps = [_seg((5, 0), (3, 2)), _seg((15, 0), (17, 2))]
    hits = _check(tmp_path, _seg((20, 0), (0, 0)), *taps, _seg((0, 0), (20, 0)))
    assert sorted(hit.location for hit in hits) == [(5, 0), (15, 0)]
    assert all(
        hit.corner_class == "junction" and hit.actual_value == pytest.approx(45) for hit in hits
    )
    assert all("3-way junction" in hit.message for hit in hits)


@pytest.mark.parametrize("stops", [[-5, 5], [-5, 0, 5], [-5, -0.4, 0, 5]])
def test_nearby_tap_does_not_shorten_an_open_wedge(tmp_path, stops):
    # Board 03 VBUS: the 0.4 mm between taps is shorter than the distance
    # needed for the facing edges of these 0.5 mm legs to separate.
    carrier = [_wseg((a, 0), (b, 0), 0.5) for a, b in pairwise(stops)]
    hits = _check(
        tmp_path, *carrier, _wseg((0, 0), (-4, 4), 0.5), _wseg((-0.4, 0), (-0.4, -2), 0.5)
    )
    assert [(hit.location, hit.corner_class) for hit in hits] == [((0, 0), "junction")]
    assert hits[0].actual_value == pytest.approx(45)


def test_disconnected_collinear_track_does_not_extend_a_width_filled_wedge(tmp_path):
    hits = _check(
        tmp_path,
        _wseg((-5, 0), (-1.4, 0), 0.5),
        _wseg((-0.4, 0), (5, 0), 0.5),
        _wseg((0, 0), (-4, 4), 0.5),
    )
    assert hits == []


@pytest.mark.parametrize(
    ("offset", "net", "layer", "expected"),
    [(0.005, 1, "F.Cu", 1), (0.020, 1, "F.Cu", 0), (0, 2, "F.Cu", 0), (0, 1, "B.Cu", 0)],
)
def test_interior_contact_tolerance_and_net_layer_scope(tmp_path, offset, net, layer, expected):
    hits = _check(
        tmp_path, _seg((0, 0), (20, 0)), _seg((10, offset), (14, 4 + offset), net=net, layer=layer)
    )
    assert len(hits) == expected
    if hits:
        assert hits[0].corner_class == "junction"


@pytest.mark.parametrize("layer", _INNER)
def test_inner_layer_junction_still_reported(tmp_path, layer):
    # Issue #9037 decision: inner-layer acute corners are in scope (the fab
    # never observed one; the angle geometry is layer-independent and these
    # are warnings).  Through-via burial would still exempt the vertex.
    v = _check(tmp_path, *_junction_segs(layer=layer), four_layer=True)
    assert len(v) == 1
    assert v[0].layer == layer and v[0].corner_class == "junction"


def test_corner_class_survives_serialization(tmp_path):
    # Issue #9037 review: ``corner_class`` must reach ``kct check --json``
    # (``DRCViolation.to_dict()``) or no machine consumer can gate the
    # fab-equivalent bend subset -- the in-process attribute alone is not a
    # contract.
    bend = _check(tmp_path, _seg((0, 0), (10, 0)), _seg((10, 0), (0, 3)))[0]
    assert bend.to_dict()["corner_class"] == "bend"
    junction = _check(tmp_path, *_junction_segs())[0]
    assert junction.to_dict()["corner_class"] == "junction"
    # Attribution-only, in the serialized form too: waiver identity never
    # moves.
    assert "corner_class" not in bend.key


def test_junction_vertex_inside_pad_not_flagged(tmp_path):
    # The table's "junction of 3 or more segments, vertex inside a pad"
    # class: pad copper fills the wedge, no acid trap (#8848 containment,
    # pinned here for the junction case since #9037).
    p = tmp_path / "b.kicad_pcb"
    p.write_text(_board(*_junction_segs(), _long_pad()))
    assert SharpTraceCornerRule().check(PCB.load(str(p)), None).violations == []


# The three vertices JLC's DFM tool flagged as "Sharp trace corner" on the
# consumer board behind epic #8838, posted on issue #8840 relative to the
# vertex: (width1, length1, heading1, width2, length2, heading2, layer).
# Headings are degrees in KiCad axes, pointing away from the vertex.  These
# are known fab positives, so the rule must report every one of them.  The
# eight unflagged look-alikes on that board are deliberately NOT encoded as
# negatives: the issue records them as unknown, not as clean.
JLC_FLAGGED_VERTICES = [
    (0.20, 0.40, 90, 0.20, 0.57, 45, "F.Cu"),
    (0.20, 0.80, -90, 0.30, 1.41, -135, "F.Cu"),
    (0.30, 2.20, -90, 0.20, 1.70, -135, "B.Cu"),
]


@pytest.mark.parametrize("vertex", JLC_FLAGGED_VERTICES)
def test_jlc_flagged_fold_backs_are_reported(tmp_path, vertex):
    import math

    w1, l1, h1, w2, l2, h2, layer = vertex
    o = (20.0, 20.0)

    def far(length, heading):
        r = math.radians(heading)
        return (round(o[0] + length * math.cos(r), 4), round(o[1] + length * math.sin(r), 4))

    v = _check(
        tmp_path,
        _wseg(far(l1, h1), o, w1, layer=layer),
        _wseg(o, far(l2, h2), w2, layer=layer),
    )
    assert len(v) == 1
    assert v[0].layer == layer
    assert v[0].actual_value == pytest.approx(45.0, abs=0.5)


def test_sharp_vertex_sees_an_added_branch_inside_a_continuous_track(tmp_path):
    """A repair that taps a straight run at 45 deg opens a junction (PR #10698).

    ``sharp_vertex`` must judge it with the rule's continuous-track search, not
    only at shared endpoints, so the edit is declined before it is applied and
    a new finding cannot replace an old one.
    """
    from kicad_tools.schema.pcb import Segment
    from kicad_tools.validate.rules.sharp_trace_corner import sharp_vertex

    p = tmp_path / "b.kicad_pcb"
    p.write_text(_board(_seg((0, 0), (5, 0)), _seg((5, 0), (10, 0))))
    pcb = PCB.load(str(p))
    for s in pcb.segments:
        s.net_name = "SIG"
    assert sharp_vertex(pcb, "SIG", "F.Cu", (5, 2)) is None
    branch = Segment(start=(5, 0), end=(8, 3), width=0.2, layer="F.Cu", net_number=1)
    found = sharp_vertex(pcb, "SIG", "F.Cu", (5, 0), added=[branch])
    assert found is not None and found[0] == pytest.approx(45, abs=1) and found[1] == "junction"


# --------------------------------------------------------------------------
# Issue #12158: burial follows the layers the copper is really on
# --------------------------------------------------------------------------


def _via(layers: str, keyword: str = "") -> str:
    return f"(via {keyword} (at 10 0) (size 0.65) (drill 0.3) (layers {layers}) (net 1))"


def _pad_at_vertex(pad_type: str, layers: str) -> str:
    # 1 x 2 mm: the vertex at its centre is inside the copper on every shape.
    drill = " (drill 0.5)" if pad_type == "thru_hole" else ""
    return (
        '(footprint "Test:FP" (layer "F.Cu") (uuid "fp") (at 10 0)\n'
        '  (property "Reference" "J1" (at 0 -2 0) (layer "F.SilkS"))\n'
        f'  (pad "1" {pad_type} rect (at 0 0) (size 1 2){drill} (layers {layers}) '
        '(net 1 "SIG")))\n'
    )


# Same-net copper centred on the vertex, and the layers it has copper on.
_COPPER_AT_VERTEX = {
    "through_via": (_via('"F.Cu" "B.Cu"'), _STACK),
    "blind_via_front_to_in2": (_via('"F.Cu" "In2.Cu"', "blind"), ("F.Cu", "In1.Cu", "In2.Cu")),
    "blind_via_back_to_in1": (_via('"B.Cu" "In1.Cu"', "blind"), ("In1.Cu", "In2.Cu", "B.Cu")),
    "blind_via_back_to_in2": (_via('"B.Cu" "In2.Cu"', "blind"), ("In2.Cu", "B.Cu")),
    "buried_via": (_via('"In1.Cu" "In2.Cu"', "buried"), _INNER),
    "micro_via_front_to_in1": (_via('"F.Cu" "In1.Cu"', "micro"), ("F.Cu", "In1.Cu")),
    "outer_pad_layers_listed": (_pad_at_vertex("connect", '"F.Cu" "B.Cu"'), ("F.Cu", "B.Cu")),
    "outer_pad_f_and_b_token": (_pad_at_vertex("connect", '"F&B.Cu" "*.Mask"'), ("F.Cu", "B.Cu")),
    "through_pad": (_pad_at_vertex("thru_hole", '"*.Cu" "*.Mask"'), _STACK),
    "front_pad": (_pad_at_vertex("smd", '"F.Cu" "F.Mask"'), ("F.Cu",)),
    "back_pad": (_pad_at_vertex("smd", '"B.Cu" "B.Mask"'), ("B.Cu",)),
}

_SHAPES = {
    "bend": lambda layer: (_seg((0, 0), (10, 0), layer=layer), _seg((10, 0), (0, 3), layer=layer)),
    "junction": lambda layer: _junction_segs(layer=layer),
}


def _flagged_layers(tmp_path, copper: str, shape: str) -> set[str]:
    """Layers of the stack on which ``shape`` at the vertex is still reported."""
    flagged = set()
    for layer in _STACK:
        hits = _check(tmp_path, *_SHAPES[shape](layer), copper, four_layer=True)
        assert [(v.layer, v.corner_class) for v in hits] in ([], [(layer, shape)])
        if hits:
            flagged.add(layer)
    return flagged


@pytest.mark.parametrize("shape", _SHAPES)
@pytest.mark.parametrize("copper", _COPPER_AT_VERTEX)
def test_vertex_is_buried_only_on_layers_the_copper_reaches(tmp_path, copper, shape):
    # A via's pair is a span; a pad's tokens are selectors.  ``"F.Cu" "B.Cu"``
    # is therefore all four layers on a via and the two outer ones on a pad,
    # and a pad spelled ``F&B.Cu`` is the same pad as one listing both names.
    text, covered = _COPPER_AT_VERTEX[copper]
    assert _flagged_layers(tmp_path, text, shape) == set(_STACK) - set(covered)


@pytest.mark.parametrize("shape", _SHAPES)
@pytest.mark.parametrize("copper", _COPPER_AT_VERTEX)
def test_other_net_copper_buries_no_layer(tmp_path, copper, shape):
    text, _covered = _COPPER_AT_VERTEX[copper]
    other = text.replace("(net 1)", "(net 2)").replace('(net 1 "SIG")', '(net 2 "OTHER")')
    assert other != text
    assert _flagged_layers(tmp_path, other, shape) == set(_STACK)


@pytest.mark.parametrize("copper", ["blind_via_front_to_in2", "outer_pad_f_and_b_token"])
def test_sharp_vertex_uses_the_same_layers_with_precomputed_discs(tmp_path, copper):
    # ``kct fix-drc`` judges candidates through ``sharp_vertex`` with the
    # discs cached once per board; that path must resolve layers identically.
    from kicad_tools.validate.rules.sharp_trace_corner import _copper_discs, sharp_vertex

    text, covered = _COPPER_AT_VERTEX[copper]
    flagged = set()
    for layer in _STACK:
        p = tmp_path / f"{layer}.kicad_pcb"
        p.write_text(_board(*_SHAPES["bend"](layer), text, four_layer=True))
        pcb = PCB.load(str(p))
        found = sharp_vertex(pcb, "SIG", layer, (10, 0), copper_discs=_copper_discs(pcb))
        assert found == sharp_vertex(pcb, "SIG", layer, (10, 0))
        if found is not None:
            flagged.add(layer)
    assert flagged == set(_STACK) - set(covered)
