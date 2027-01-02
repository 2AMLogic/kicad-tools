"""Tests for the ``missing_plated_hole`` rule (#8840)."""

import math

import pytest

from kicad_tools.schema.pcb import PCB
from kicad_tools.validate.checker import DRCChecker
from kicad_tools.validate.rules.missing_plated_hole import MissingPlatedHoleRule

pytest.importorskip("shapely")


def _fp(ref, x, y, pad):
    return (
        f'(footprint "Test:FP" (layer "F.Cu") (uuid "fp-{ref}") (at {x} {y})\n'
        f'  (property "Reference" "{ref}" (at 0 -2 0) (layer "F.SilkS"))\n'
        f"  {pad})\n"
    )


def _smd(layer):
    return f'(pad "1" smd rect (at 0 0) (size 1 1) (layers "{layer}") (net 0 ""))'


THRU = '(pad "1" thru_hole circle (at 0 0) (size 1.6 1.6) (drill 0.8) (layers "*.Cu") (net 0 ""))'


def _smd_net(layer, net, name):
    return f'(pad "1" smd rect (at 0 0) (size 1 1) (layers "{layer}") (net {net} "{name}"))'


def _violations(tmp_path, *fps):
    p = tmp_path / "b.kicad_pcb"
    p.write_text(
        '(kicad_pcb (version 20240108) (generator "test")\n'
        '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
        '  (net 0 "") (net 1 "A") (net 2 "B")\n' + "".join(fps) + ")\n"
    )
    pcb = PCB.load(str(p))
    return p, pcb, MissingPlatedHoleRule().check(pcb, None).violations


def test_colocated_top_bottom_pads_flagged(tmp_path):
    _, _, v = _violations(
        tmp_path, _fp("TP1", 10, 10, _smd("F.Cu")), _fp("TP2", 10, 10, _smd("B.Cu"))
    )
    assert [(x.rule_id, x.severity) for x in v] == [("missing_plated_hole", "warning")]
    assert v[0].items == ("TP1.1", "TP2.1")


def test_through_hole_pad_between_not_flagged(tmp_path):
    _, _, v = _violations(
        tmp_path,
        _fp("TP1", 10, 10, _smd("F.Cu")),
        _fp("TP2", 10, 10, _smd("B.Cu")),
        _fp("J1", 10, 10, THRU),
    )
    assert v == []


def test_via_between_not_flagged(tmp_path):
    via = '(via (at 10 10) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 0))'
    _, _, v = _violations(
        tmp_path, _fp("TP1", 10, 10, _smd("F.Cu")), _fp("TP2", 10, 10, _smd("B.Cu")), via
    )
    assert v == []


def test_offset_pads_and_lone_through_hole_not_flagged(tmp_path):
    _, _, v = _violations(
        tmp_path, _fp("TP1", 10, 10, _smd("F.Cu")), _fp("TP2", 14, 10, _smd("B.Cu"))
    )
    assert v == []
    _, _, v = _violations(tmp_path, _fp("J1", 10, 10, THRU))
    assert v == []


def test_checker_method_registered(tmp_path):
    assert "check_missing_plated_hole" in DRCChecker.CHECK_ALL_METHODS
    _, pcb, _ = _violations(
        tmp_path, _fp("TP1", 10, 10, _smd("F.Cu")), _fp("TP2", 10, 10, _smd("B.Cu"))
    )
    checker = DRCChecker(pcb, manufacturer="jlcpcb", layers=2)
    assert checker.check_missing_plated_hole().violations[0].rule_id == "missing_plated_hole"


def test_different_net_pads_not_flagged(tmp_path):
    _, _, v = _violations(
        tmp_path,
        _fp("J1", 10, 10, _smd_net("F.Cu", 1, "A")),
        _fp("J2", 10, 10, _smd_net("B.Cu", 2, "B")),
    )
    assert v == []
    _, _, v = _violations(
        tmp_path,
        _fp("J1", 10, 10, _smd_net("F.Cu", 1, "A")),
        _fp("J2", 10, 10, _smd_net("B.Cu", 1, "A")),
    )
    assert len(v) == 1


def test_thermal_pad_with_offset_via_array_not_flagged(tmp_path):
    # Board 05's U2/U3 shape: top and bottom exposed pads on one net joined by
    # thermal vias inside the pad, none of them at its centre.
    pads = (
        '(pad "29" smd rect (at 0 0) (size 3.4 9.7) (layers "F.Cu") (net 1 "A"))\n'
        '  (pad "29" smd rect (at 0 0) (size 2.9 8.9) (layers "B.Cu") (net 1 "A"))\n'
        '  (pad "29" thru_hole circle (at 1.2 -4.2) (size 0.5 0.5) (drill 0.2) '
        '(layers "*.Cu") (net 1 "A"))'
    )
    _, _, v = _violations(tmp_path, _fp("U2", 25, 40, pads))
    assert v == []


def test_hole_outside_the_pads_or_on_another_net_does_not_join_them(tmp_path):
    outside = '(via (at 12 10) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1))'
    other_net = '(via (at 10.2 10) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 2))'
    for hole in (outside, other_net):
        _, _, v = _violations(
            tmp_path,
            _fp("TP1", 10, 10, _smd_net("F.Cu", 1, "A")),
            _fp("TP2", 10, 10, _smd_net("B.Cu", 1, "A")),
            hole,
        )
        assert len(v) == 1, hole


def test_non_plated_hole_does_not_join_the_pads(tmp_path):
    npth = '(pad "" np_thru_hole circle (at 0 0) (size 0.5 0.5) (drill 0.5) (layers "*.Cu"))'
    _, _, v = _violations(
        tmp_path,
        _fp("TP1", 10, 10, _smd("F.Cu")),
        _fp("TP2", 10, 10, _smd("B.Cu")),
        _fp("H1", 10, 10, npth),
    )
    assert len(v) == 1


def test_only_same_net_pads_are_measured_and_warnings_keep_board_order(tmp_path, monkeypatch):
    # Nets 1, 0, 1 in that order on each face, all on one centre, with a via
    # on net 2 that joins none of them.  A front pad is measured against its
    # own net's back pads only -- 2 + 1 + 2 distances, not 3 x 3 -- and the
    # warnings keep board order with the nets interleaved (#12066).
    nets = ((1, "A"), (0, ""), (1, "A"))
    fps = [
        _fp(f"{side}{i}", 10, 10, _smd_net(layer, net, name))
        for side, layer in (("T", "F.Cu"), ("B", "B.Cu"))
        for i, (net, name) in enumerate(nets, start=1)
    ]
    via = '(via (at 10 10) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 2))'
    _, pcb, _ = _violations(tmp_path, *fps, via)

    measured = []
    real_dist = math.dist

    def counting_dist(p, q):
        measured.append((p, q))
        return real_dist(p, q)

    with monkeypatch.context() as patch:
        patch.setattr(math, "dist", counting_dist)
        results = MissingPlatedHoleRule().check(pcb, None)

    assert [v.items for v in results.violations] == [
        ("T1.1", "B1.1"),
        ("T1.1", "B3.1"),
        ("T2.1", "B2.1"),
        ("T3.1", "B1.1"),
        ("T3.1", "B3.1"),
    ]
    assert {(v.rule_id, v.severity) for v in results.violations} == {
        ("missing_plated_hole", "warning")
    }
    assert results.rules_checked == 1
    assert len(measured) == 5


# --- The hole must be on each pad's copper, not in its size box (#12118) ---


def _via(x, y, net=1):
    return f'(via (at {x} {y}) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net {net}))'


def _pair_warnings(tmp_path, top, bottom, *holes):
    """Warnings for a front and a back pad on net A, both anchored at (10, 10).

    ``top`` / ``bottom`` are the pad's shape keyword and geometry, e.g.
    ``circle (at 0 0) (size 4 4)``.
    """
    fps = [
        _fp(ref, 10, 10, f'(pad "1" smd {shape} (layers "{layer}") (net 1 "A"))')
        for ref, layer, shape in (("TP1", "F.Cu", top), ("TP2", "B.Cu", bottom))
    ]
    return len(_violations(tmp_path, *fps, *holes)[2])


ROUND = "circle (at 0 0) (size 4 4)"
# The stock SOT-89-3 tab pad of ``tests/test_check_custom_pad_copper_rules.py``:
# a 1.5 x 0.9 mm anchor plus a filled tab reaching +3.8625 mm along local x.
TABBED = (
    "custom (at 0 0) (size 1.5 0.9) (options (clearance outline) (anchor rect)) "
    "(primitives (gr_poly (pts (xy 0.5 -0.45) (xy 3.8625 -0.45) (xy 3.8625 0.45) "
    "(xy 0.5 0.45)) (width 0) (fill yes)))"
)


@pytest.mark.parametrize(
    ("holes", "warnings"),
    [
        pytest.param((), 1, id="no-via"),
        # In the corner of both 4 x 4 mm size boxes, yet even the via's ring
        # clears both discs by hypot(1.9, 1.9) - 2 - 0.3 = 0.387 mm.
        pytest.param((_via(11.9, 11.9),), 1, id="via-in-box-corner"),
        pytest.param((_via(10.2, 10.2),), 0, id="via-in-both-discs"),
    ],
)
def test_round_pads_need_the_hole_on_their_copper(tmp_path, holes, warnings):
    assert _pair_warnings(tmp_path, ROUND, ROUND, *holes) == warnings


def test_strict_check_fails_when_a_via_touches_neither_round_pad(tmp_path, capsys):
    from kicad_tools.cli.check_cmd import main

    def strict_exit(*holes):
        _pair_warnings(tmp_path, ROUND, ROUND, *holes)
        code = main(
            [
                str(tmp_path / "b.kicad_pcb"),
                *("--only", "missing_plated_hole", "--mfr", "jlcpcb"),
                *("--allow-incomplete", "--strict", "--format", "json"),
            ]
        )
        capsys.readouterr()
        return code

    assert strict_exit(_via(11.9, 11.9)) == 2
    assert strict_exit(_via(10.2, 10.2)) == 0


@pytest.mark.parametrize(
    ("hole", "warnings"),
    [
        # A 4 x 1 mm oval turned 30 degrees: KiCad lays its long axis along
        # board (cos 30, -sin 30).  1.5 mm along that axis is on the copper.
        pytest.param((11.299, 9.25), 0, id="on-long-axis"),
        # The same distance along the axis of the opposite turn is not.
        pytest.param((11.299, 10.75), 1, id="mirrored-axis"),
        # Pad-local (1.9, 0.4): inside the turned 4 x 1 box, but 0.066 mm
        # outside the end cap (hypot(0.4, 0.4) against its 0.5 mm radius).
        pytest.param((11.8454, 9.3964), 1, id="box-corner-past-end-cap"),
    ],
)
def test_rotated_oval_is_measured_as_an_oval(tmp_path, hole, warnings):
    oval = "oval (at 0 0 30) (size 4 1)"
    assert _pair_warnings(tmp_path, oval, oval, _via(*hole)) == warnings


def test_hole_inside_only_one_pad_does_not_join_them(tmp_path):
    wide, tall = "oval (at 0 0) (size 4 1)", "oval (at 0 0) (size 1 4)"
    on_wide_only, on_tall_only = _via(11.5, 10), _via(10, 11.5)
    assert _pair_warnings(tmp_path, wide, tall, on_wide_only) == 1
    assert _pair_warnings(tmp_path, wide, tall, on_tall_only) == 1
    # One hole per pad is still no hole through both.
    assert _pair_warnings(tmp_path, wide, tall, on_wide_only, on_tall_only) == 1
    assert _pair_warnings(tmp_path, wide, tall, on_wide_only, _via(10.2, 10.2)) == 0


def test_via_on_a_custom_pads_tab_joins_the_pads(tmp_path):
    # 2 mm along the tab: on both pads' copper, 1.25 mm outside their anchors.
    assert _pair_warnings(tmp_path, TABBED, TABBED, _via(12, 10)) == 0
    # Past the tab's far end (3.8625 mm), and beside it.
    assert _pair_warnings(tmp_path, TABBED, TABBED, _via(14, 10)) == 1
    assert _pair_warnings(tmp_path, TABBED, TABBED, _via(12, 10.6)) == 1


@pytest.mark.parametrize("shape", ["rect", "trapezoid"])
def test_sharp_box_keeps_its_per_axis_tolerance(tmp_path, shape):
    # 0.8 um past both edges of a 4 mm square is within the 1 um tolerance on
    # each axis, though 1.13 um from the corner; 1.2 um past is outside.  A
    # shape the kernel models by its size box (trapezoid) reads the same.
    box = f"{shape} (at 0 0) (size 4 4)"
    assert _pair_warnings(tmp_path, box, box, _via(12.0000008, 12.0000008)) == 0
    assert _pair_warnings(tmp_path, box, box, _via(12.0000012, 12.0000012)) == 1


def test_copper_moved_by_a_pad_offset_is_where_the_hole_must_be(tmp_path):
    # ``(drill (offset 2 0))`` on an SMD pad moves its copper, not its anchor.
    shifted = "rect (at 0 0) (size 1 1) (drill (offset 2 0))"
    assert _pair_warnings(tmp_path, shifted, shifted, _via(12, 10)) == 0
    assert _pair_warnings(tmp_path, shifted, shifted, _via(10, 10)) == 1


def test_copper_is_built_once_per_pad_and_only_when_a_hole_could_join(tmp_path, monkeypatch):
    from kicad_tools.validate.rules.clearance import CopperElement

    # The #12066 board (nets 1, 0, 1 on each face, one centre) with its via
    # moved to net 1, far from the pads: four net-1 pairs share four pads, and
    # the net-0 pair has no net-0 hole to try.
    nets = ((1, "A"), (0, ""), (1, "A"))
    fps = [
        _fp(f"{side}{i}", 10, 10, _smd_net(layer, net, name))
        for side, layer in (("T", "F.Cu"), ("B", "B.Cu"))
        for i, (net, name) in enumerate(nets, start=1)
    ]
    _, pcb, _ = _violations(tmp_path, *fps, _via(30, 30))

    built = []
    real_from_pad = CopperElement.from_pad

    def counting_from_pad(pad, footprint):
        built.append(f"{footprint.reference}.{pad.number}")
        return real_from_pad(pad, footprint)

    monkeypatch.setattr(CopperElement, "from_pad", staticmethod(counting_from_pad))
    results = MissingPlatedHoleRule().check(pcb, None)

    assert len(results.violations) == 5
    assert built == ["T1.1", "B1.1", "B3.1", "T3.1"]
