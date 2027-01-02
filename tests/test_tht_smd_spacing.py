"""THT / via to SMD-pad spacing (Issue #8843): error / warning / clean bands."""

import json
import math
import re
from pathlib import Path
from unittest.mock import patch

import pytest

from kicad_tools.schema.pcb import PCB
from kicad_tools.sexp import parse_string
from kicad_tools.validate.checker import DRCChecker
from kicad_tools.validate.copper_refs import via_ref
from kicad_tools.validate.rules.tht_smd_spacing import check_tht_smd_spacing

PARITY_BOARD = Path(__file__).parent / "fixtures" / "fab_dfm_parity" / "tht_to_smd.kicad_pcb"


def board(*items):
    return PCB(
        parse_string(
            """(kicad_pcb (version 20240108) (generator pcbnew)
      (general (thickness 1.6))
      (layers (0 "F.Cu" signal) (31 "B.Cu" signal))
      (net 0 "") (net 1 "A") (net 2 "B")
    """
            + "\n".join(items)
            + ")"
        )
    )


def board_4layer(*items):
    """Same fixture with two inner layers, for via layer-span coverage."""
    return PCB(
        parse_string(
            """(kicad_pcb (version 20240108) (generator pcbnew)
      (general (thickness 1.6))
      (layers (0 "F.Cu" signal) (1 "In1.Cu" signal) (2 "In2.Cu" signal) (31 "B.Cu" signal))
      (net 0 "") (net 1 "A") (net 2 "B")
    """
            + "\n".join(items)
            + ")"
        )
    )


# THT pad: 1.6 mm round at x=0 (copper edge at x=0.8).  SMD pad: 1 mm square
# centred at x = 0.8 + gap + 0.5, so the copper-edge gap is exactly ``gap``.
def tht(layer_side="F.Cu"):
    return """(footprint "T" (layer "F.Cu") (at 0 0) (property "Reference" "J1")
      (pad "1" thru_hole circle (at 0 0) (size 1.6 1.6) (drill 0.9)
        (layers "*.Cu" "*.Mask") (net 1 "A") (uuid "tht")))"""


def smd_at(edge, gap, layer="F.Cu"):
    """1 mm square SMD pad whose copper edge sits ``gap`` from copper edge ``edge``."""
    x = edge + gap + 0.5
    return f"""(footprint "S" (layer "{layer}") (at {x} 0) (property "Reference" "R1")
      (pad "1" smd rect (at 0 0) (size 1 1) (layers "{layer}") (net 2 "B") (uuid "smd")))"""


def smd(gap, layer="F.Cu"):
    return smd_at(0.8, gap, layer)


# Issue #8914: a via is judged by its drill, not by being a via.  ``size`` is the
# annulus diameter, so the copper edge sits at ``size / 2``.
def via(*, drill, size=1.9, layers='"F.Cu" "B.Cu"', kind=""):
    # ``kind`` ("buried"/"blind") is load-bearing for a partial span: PCB widens a
    # keyword-less partial ``(layers ...)`` pair to F.Cu-B.Cu, as KiCad does (#6493).
    token = f"{kind} " if kind else ""
    return (
        f'(via {token}(at 0 0) (size {size}) (drill {drill}) (layers {layers}) (net 1) (uuid "v"))'
    )


@pytest.mark.parametrize(
    ("gap", "severity"),
    [
        (1.5, "error"),
        # Issue #9421: the fab rated a 2.025 mm pair danger; the old 2.0 mm floor passed it.
        (2.025, "error"),
        # Band edges: error is strictly < 2.032, warning strictly < 3.05 (no tolerance).
        (2.031, "error"),
        (2.0319, "error"),
        (2.032, "warning"),
        (2.3, "warning"),
        (2.5, "warning"),
        (3.0, "warning"),
        (3.049, "warning"),
        (3.0499, "warning"),
        (3.05, None),
        (3.06, None),
    ],
)
def test_bands(gap, severity):
    found = check_tht_smd_spacing(board(tht(), smd(gap))).violations
    if severity is None:
        assert not found
    else:
        assert [v.severity for v in found] == [severity]
        assert found[0].actual_value == pytest.approx(gap, abs=0.002)
        assert set(found[0].items) == {"tht", "smd"}


@pytest.mark.parametrize(
    ("gap", "limit_text"),
    [(2.025, "< 2.032mm"), (1.5, "< 2.032mm"), (2.9, "< 3.050mm"), (3.0, "< 3.050mm")],
)
def test_message_states_the_exact_limit(gap, limit_text):
    """Issue #9421: the printed limit must be the threshold the code applies."""
    (v,) = check_tht_smd_spacing(board(tht(), smd(gap))).violations
    assert limit_text in v.message


@pytest.mark.parametrize(
    ("gap", "severity"),
    [(2.0315, "error"), (2.0319, "error"), (3.0495, "warning"), (3.0499, "warning")],
)
def test_message_distance_is_strictly_below_printed_limit_at_band_edge(gap, severity):
    """Issue #9483: a gap within 0.5 um of an edge must not print ``x < x``."""
    (v,) = check_tht_smd_spacing(board(tht(), smd(gap))).violations
    assert v.severity == severity
    match = re.search(r"spacing ([\d.]+)mm < ([\d.]+)mm", v.message)
    assert match is not None, v.message
    assert float(match.group(1)) < float(match.group(2)), v.message


def test_back_side_smd_pad_is_measured():
    found = check_tht_smd_spacing(board(tht(), smd(1.5, "B.Cu"))).violations
    assert [v.severity for v in found] == ["error"]
    assert found[0].layer == "B.Cu"


def test_anchor_sized_via_is_judged_like_a_tht_pad():
    """Issue #8914: JLCDFM's three missed top-side dangers were 1.3-1.42 mm anchor vias."""
    found = check_tht_smd_spacing(board(via(drill=1.4), smd_at(0.95, 1.5))).violations
    assert [v.severity for v in found] == ["error"]
    assert found[0].actual_value == pytest.approx(1.5, abs=0.002)
    # The via is identified by its copper_refs via reference, not a pad uuid.
    assert "smd" in found[0].items
    assert [item for item in found[0].items if item != "smd"] == [
        via_ref(board(via(drill=1.4)).vias[0], (0.0, 0.0))
    ]
    assert found[0].layer == "F.Cu"


def test_fanout_sized_via_is_not_judged():
    """The per-board finding flood the old vias-excluded default prevented."""
    assert not check_tht_smd_spacing(board(via(drill=0.4, size=0.8), smd_at(0.4, 1.5))).violations


def test_via_drill_threshold_is_configurable():
    fanout = board(via(drill=0.4, size=0.8), smd_at(0.4, 1.5))
    # 0 judges every via (the old ``include_vias=True`` behaviour)...
    assert [v.severity for v in check_tht_smd_spacing(fanout, via_drill_mm=0).violations] == [
        "error"
    ]
    # ...and inf judges none, without touching THT component pads.
    assert not check_tht_smd_spacing(fanout, via_drill_mm=math.inf).violations
    assert check_tht_smd_spacing(board(tht(), smd(1.5)), via_drill_mm=math.inf).violations


@pytest.mark.parametrize("bad", [-1.0, float("nan")])
def test_via_drill_threshold_must_be_a_non_negative_number(bad):
    with pytest.raises(ValueError):
        check_tht_smd_spacing(board(tht(), smd(1.5)), via_drill_mm=bad)


def test_inner_layer_only_via_is_not_compared_with_an_outer_smd_pad():
    """An anchor via that never reaches F.Cu cannot threaten an F.Cu pad."""
    inner = board_4layer(
        via(drill=1.4, layers='"In1.Cu" "In2.Cu"', kind="buried"),
        smd_at(0.95, 1.5),
    )
    assert not check_tht_smd_spacing(inner).violations
    spanning = board_4layer(via(drill=1.4, layers='"F.Cu" "B.Cu"'), smd_at(0.95, 1.5))
    assert [v.severity for v in check_tht_smd_spacing(spanning).violations] == ["error"]


def test_via_copper_touching_an_smd_pad_stays_via_in_pad_territory():
    assert not check_tht_smd_spacing(board(via(drill=1.4), smd_at(0.95, 0.0))).violations


def test_unmeasurable_pad_shape_is_reported_not_cleared():
    """Issue #8914: a shape the rule cannot measure must not look like a cleared pad."""
    # Issue #9498: a custom pad is measurable through the shared outline
    # builder, so the refused shape here is one carrying an unsupported
    # primitive (``gr_circle``) -- the builder names it in the finding.
    custom = """(footprint "T" (layer "F.Cu") (at 0 0) (property "Reference" "J2")
      (pad "1" thru_hole custom (at 0 0) (size 1.6 1.6) (drill 0.9)
        (layers "*.Cu" "*.Mask") (net 1 "A") (uuid "odd")
        (options (anchor circle))
        (primitives (gr_circle (center 0 0) (width 0.2) (fill yes)))))"""
    found = check_tht_smd_spacing(board(custom, smd(1.5))).violations
    assert [(v.rule_id, v.severity) for v in found] == [("tht_smd_spacing_incomplete", "info")]
    assert "custom" in found[0].message
    assert "gr_circle" in found[0].message
    assert "odd" in found[0].message
    # A measurable pad on the same board is still judged.
    both = check_tht_smd_spacing(board(custom, tht(), smd(1.5))).violations
    assert sorted(v.rule_id for v in both) == ["tht_smd_spacing", "tht_smd_spacing_incomplete"]


def test_checker_judges_anchor_vias_by_default():
    """The reachability regression: before #8914 no ``kct check`` run ever judged a via."""
    pcb = board(via(drill=1.4), smd_at(0.95, 1.5))
    assert not DRCChecker(pcb).check_tht_smd_spacing().violations
    found = DRCChecker(pcb, fab_view=True).check_tht_smd_spacing().violations
    assert [v.severity for v in found] == ["error"]
    # ...and the threshold is reachable from the checker, not pinned to a default.
    assert not DRCChecker(pcb, fab_view=True).check_tht_smd_spacing(via_drill_mm=2.0).violations


def test_reproduces_the_8914_jlcdfm_danger_items():
    """Issue #8914: the four top-side danger items the fab reported, as measured.

    From the reporter's own DFM table (absolute coordinates omitted): three
    1.916 mm / 1.416 mm-drill wire-anchor **vias** at 1.34, 1.79 and 1.95 mm from
    an SMD pad, which kct did not report at all, plus one 2.4 mm / 1.2 mm-drill
    through-hole **pad** at 1.98 mm, which it did.  All four are below the 2.0 mm
    danger band, so all four must be errors.
    """
    anchors = [
        via(drill=1.416, size=1.916, layers='"F.Cu" "B.Cu"').replace('"v"', f'"v{i}"')
        for i in range(3)
    ]
    # Each anchor via sits on its own x so the three pairs do not interact.
    boards = [
        board(a, smd_at(1.916 / 2, gap)) for a, gap in zip(anchors, (1.34, 1.79, 1.95), strict=True)
    ]
    for pcb, gap in zip(boards, (1.34, 1.79, 1.95), strict=True):
        found = check_tht_smd_spacing(pcb).violations
        assert [v.severity for v in found] == ["error"], f"anchor via at {gap} mm"
        assert found[0].actual_value == pytest.approx(gap, abs=0.002)

    pad = """(footprint "J" (layer "F.Cu") (at 0 0) (property "Reference" "J9")
      (pad "1" thru_hole circle (at 0 0) (size 2.4 2.4) (drill 1.2)
        (layers "*.Cu" "*.Mask") (net 1 "A") (uuid "tht24")))"""
    found = check_tht_smd_spacing(board(pad, smd_at(1.2, 1.98))).violations
    assert [v.severity for v in found] == ["error"]
    assert found[0].actual_value == pytest.approx(1.98, abs=0.002)


# Issue #8925: the fab's "SMD" side also counts an exposed via annulus.  A via
# without a ``(tenting ...)`` node resolves as tented (absent-token default), so
# the exposed fixtures carry an explicit override.
UNTENTED = "(tenting (front no) (back no))"
TENTED = "(tenting (front yes) (back yes))"


def ring(x, *, uuid, drill=0.4, size=0.8, tenting=UNTENTED, net=1):
    """A via at ``(x, 0)``; ``tenting=""`` omits the node (absent-token path)."""
    return (
        f'(via (at {x} 0) (size {size}) (drill {drill}) (layers "F.Cu" "B.Cu") '
        f'(net {net}) {tenting} (uuid "{uuid}"))'
    )


def item5_board(*, small_tenting=UNTENTED, setup=""):
    """JLCDFM #8914 item 5: 1.9/1.3 mm anchor via 1.5 mm (copper edge) from a 0.8/0.4 mm via."""
    anchor = ring(0, uuid="anchor", drill=1.3, size=1.9)
    small = ring(0.95 + 1.5 + 0.4, uuid="small", tenting=small_tenting)
    return board(*([setup] if setup else []), anchor, small)


def test_8914_item_5_anchor_via_against_exposed_via_annulus_is_reported():
    """Replaces the #8914 known-gap test: item 5 is now one error (AC1).

    The pair shares a net (as in the fab's report); the rule is net-agnostic.
    Both faces are exposed, so the pair meets on F.Cu and B.Cu, but it is one
    physical pair and is reported once, naming both layers.
    """
    found = check_tht_smd_spacing(item5_board()).violations
    assert [v.severity for v in found] == ["error"]
    v = found[0]
    assert v.actual_value == pytest.approx(1.5, abs=0.002)
    assert "exposed via annulus" in v.message
    assert "B.Cu, F.Cu" in v.message
    assert v.layer == "B.Cu"
    pcb = item5_board()
    assert set(v.items) == {via_ref(x, (0.0, 0.0)) for x in pcb.vias}


def test_8914_item_5_exposed_on_one_side_reports_that_side_only():
    found = check_tht_smd_spacing(
        item5_board(small_tenting="(tenting (front yes) (back no))")
    ).violations
    assert [(v.severity, v.layer) for v in found] == [("error", "B.Cu")]


def test_two_fanout_vias_at_the_same_gap_report_nothing():
    """AC2: fan-out vs fan-out is never judged, exposed or not."""
    a = ring(0, uuid="a")
    b = ring(0.4 + 1.5 + 0.4, uuid="b")
    assert not check_tht_smd_spacing(board(a, b)).violations


def test_tht_component_pad_is_never_paired_with_a_via_annulus():
    """AC6: the anchor gate is *vias only* -- an anchor-class THT pad is not.

    Fails under the "any hole past ANCHOR_DRILL_MM" reading, which measured
    20 errors + 4 warnings on board 05.
    """
    pad = """(footprint "J" (layer "F.Cu") (at 0 0) (property "Reference" "J1")
      (pad "1" thru_hole circle (at 0 0) (size 1.9 1.9) (drill 1.3)
        (layers "*.Cu" "*.Mask") (net 1 "A") (uuid "tht13")))"""
    exposed = ring(0.95 + 1.5 + 0.4, uuid="small")
    assert not check_tht_smd_spacing(board(pad, exposed)).violations


def test_two_exposed_anchor_vias_on_different_nets_report_the_pair_once():
    """Each anchor via is on both sides of the comparison; one finding, not two.

    The nets differ (Issue #9325): a same-net anchor↔anchor pair is exempt
    (the fab's DFM counted none), so the dedup guard needs different nets.
    """
    a = ring(0, uuid="a", drill=1.3, size=1.9, net=1)
    b = ring(0.95 + 1.5 + 0.95, uuid="b", drill=1.3, size=1.9, net=2)
    found = check_tht_smd_spacing(board(a, b)).violations
    assert [v.severity for v in found] == ["error"]
    # Front-only exposure: still one finding, never one per ordering.
    a = ring(0, uuid="a", drill=1.3, size=1.9, net=1, tenting="(tenting (front no) (back yes))")
    b = ring(3.4, uuid="b", drill=1.3, size=1.9, net=2, tenting="(tenting (front no) (back yes))")
    found = check_tht_smd_spacing(board(a, b)).violations
    assert [v.layer for v in found] == ["F.Cu"]


def test_same_net_exposed_anchor_vias_produce_no_finding():
    """Issue #9325: consecutive `kct pcb reinforce` wire legs are same-net by design.

    Both vias are anchor-sized and both annuli are exposed within the warning
    band; the fab's DFM counted none of these pairs, so the rule must not
    either. (One-board evidence only -- see the module docstring.)
    """
    a = ring(0, uuid="a", drill=1.3, size=1.9)
    b = ring(0.95 + 1.5 + 0.95, uuid="b", drill=1.3, size=1.9)
    assert not check_tht_smd_spacing(board(a, b)).violations
    # Same-net anchor pair exposed on the front face only: exempt all the same.
    a = ring(0, uuid="a", drill=1.3, size=1.9, tenting="(tenting (front no) (back yes))")
    b = ring(3.4, uuid="b", drill=1.3, size=1.9, tenting="(tenting (front no) (back yes))")
    assert not check_tht_smd_spacing(board(a, b)).violations


def test_two_netless_anchor_vias_still_reported():
    """Net 0 is the no-net sentinel, not a shared net (#4127): no exemption.

    Two *unconnected* anchor-sized mask-open holes 1.5 mm apart are exactly the
    bridging hazard the annulus pass models -- colliding on ``net 0`` is not
    same-net, so the exemption must not swallow the pair.
    """
    a = ring(0, uuid="a", drill=1.3, size=1.9, net=0)
    b = ring(0.95 + 1.5 + 0.95, uuid="b", drill=1.3, size=1.9, net=0)
    found = check_tht_smd_spacing(board(a, b)).violations
    assert [v.severity for v in found] == ["error"]
    assert [v.nets for v in found] == [("0",)]


def test_anchor_against_different_net_fanout_annulus_is_still_reported():
    """Issue #9325: the same-net anchor↔anchor exemption does not cross nets."""
    anchor = ring(0, uuid="anchor", drill=1.3, size=1.9, net=1)
    small = ring(0.95 + 1.5 + 0.4, uuid="small", net=2)
    found = check_tht_smd_spacing(board(anchor, small)).violations
    assert [v.severity for v in found] == ["error"]


@pytest.mark.parametrize(
    ("small_tenting", "setup", "reported"),
    [
        # Explicit per-via override, both directions.
        (TENTED, "", False),
        (UNTENTED, "", True),
        # Absent token, no board default: KiCad's measured default is tented.
        ("", "", False),
        # Absent token inheriting an untented / tented board default.
        ("", "(setup (tenting (front no) (back no)))", True),
        ("", "(setup (tenting (front yes) (back yes)))", False),
    ],
)
def test_annulus_side_is_gated_on_exposure(small_tenting, setup, reported):
    """AC8: a tented annulus takes no solder, so it is not the fab's SMD side."""
    found = check_tht_smd_spacing(item5_board(small_tenting=small_tenting, setup=setup)).violations
    assert bool(found) is reported


def test_anchor_hole_side_is_not_exposure_gated():
    """A tented anchor barrel is still a hole the fab floods."""
    anchor = ring(0, uuid="anchor", drill=1.3, size=1.9, tenting=TENTED)
    small = ring(0.95 + 1.5 + 0.4, uuid="small")
    assert len(check_tht_smd_spacing(board(anchor, small)).violations) == 1


@pytest.mark.parametrize("tenting", ["", UNTENTED], ids=["default-tented", "exposed"])
@pytest.mark.parametrize("drill", ["nan", "inf", "-inf"])
def test_non_finite_via_drill_is_rejected_regardless_of_tenting(drill, tenting):
    hole = ring(0, uuid="v", drill=drill, size=1.9, tenting=tenting)
    pcb = board(hole, smd_at(0.95, 1.5))
    with pytest.raises(ValueError, match="via drill must be finite"):
        check_tht_smd_spacing(pcb)


def test_only_anchor_and_exposed_vias_build_outlines_and_references():
    """A tented fan-out via participates in neither comparison (Issue #12233)."""
    from shapely.geometry import Point

    from kicad_tools.validate.rules import tht_smd_spacing

    pcb = board(
        ring(0, uuid="anchor", drill=1.3, size=1.9, tenting=TENTED),
        ring(2.85, uuid="exposed"),
        ring(-2.85, uuid="tented", tenting=TENTED),
    )
    with (
        patch.object(Point, "buffer", autospec=True, side_effect=Point.buffer) as buffer,
        patch.object(tht_smd_spacing, "via_ref", wraps=via_ref) as reference,
    ):
        (finding,) = check_tht_smd_spacing(pcb).violations

    assert buffer.call_count == reference.call_count == 2
    assert set(finding.items) == {via_ref(v) for v in pcb.vias[:2]}
    assert "B.Cu, F.Cu" in finding.message


def test_overlapping_annulus_stays_via_in_pad_territory():
    anchor = ring(0, uuid="anchor", drill=1.3, size=1.9)
    touching = ring(0.95 + 0.4, uuid="small")
    assert not check_tht_smd_spacing(board(anchor, touching)).violations


def test_inner_layer_only_via_annulus_is_never_a_candidate():
    """An inner-layer ring has no mask opening; only outer layers can be exposed."""
    anchor = ring(0, uuid="anchor", drill=1.3, size=1.9)
    buried = (
        '(via buried (at 2.85 0) (size 0.8) (drill 0.4) (layers "In1.Cu" "In2.Cu") '
        f'(net 1) {UNTENTED} (uuid "small"))'
    )
    assert not check_tht_smd_spacing(board_4layer(anchor, buried)).violations


def test_same_footprint_pads_are_not_compared():
    """A connector's own shield tab vs its SMD pin is footprint design, not placement."""
    one = """(footprint "C" (layer "F.Cu") (at 0 0) (property "Reference" "J1")
      (pad "S1" thru_hole circle (at 0 0) (size 1.6 1.6) (drill 0.9)
        (layers "*.Cu" "*.Mask") (net 1 "A") (uuid "tab"))
      (pad "1" smd rect (at 2.3 0) (size 1 1) (layers "F.Cu") (net 2 "B") (uuid "pin")))"""
    assert not check_tht_smd_spacing(board(one)).violations
    # The same geometry across two footprints is still reported.
    assert check_tht_smd_spacing(board(tht(), smd(1.5))).violations


def test_cli_reports_tht_to_smd_parity_gap(capsys):
    """Issue #12029: both footprints have a blank reference and no pad UUID."""
    from kicad_tools.cli.check_cmd import main

    main([str(PARITY_BOARD), "--mfr", "jlcpcb", "--format", "json"])
    report = json.loads(capsys.readouterr().out)
    # The fixture also has unrelated single_pad_net errors.
    (v,) = [v for v in report["violations"] if v["rule_id"] == "tht_smd_spacing"]
    assert v["severity"] == "error"
    assert v["layer"] == "F.Cu"
    assert v["actual_value"] == pytest.approx(0.200)
    assert v["required_value"] == 2.032
    assert len(set(v["items"])) == 2


@pytest.mark.parametrize(
    ("smd_ref", "tht_ref", "smd_uuid", "tht_uuid", "items"),
    [
        ("REF**", "REF**", "", "", ("REF**:1:pad:0:fp:0", "REF**:1:pad:0:fp:1")),
        ("", "", "", "tht", (":1:pad:0", "tht")),
        ("", "", "smd", "tht", ("smd", "tht")),
        ("R1", "J1", "", "", ("J1:1:pad:0", "R1:1:pad:0")),
    ],
)
def test_spacing_across_footprints_preserves_pad_keys(smd_ref, tht_ref, smd_uuid, tht_uuid, items):
    pcb = PCB.load(PARITY_BOARD)
    smd_fp, tht_fp = pcb.footprints
    smd_fp.reference, tht_fp.reference = smd_ref, tht_ref
    smd_fp.pads[0].uuid, tht_fp.pads[0].uuid = smd_uuid, tht_uuid

    (v,) = check_tht_smd_spacing(pcb).violations
    assert (v.rule_id, v.severity, v.layer) == ("tht_smd_spacing", "error", "F.Cu")
    assert v.actual_value == pytest.approx(0.200)
    assert v.required_value == 2.032
    assert v.items == items
    assert v.key == f"tht_smd_spacing|{','.join(items)}|1,2|F.Cu"


def test_colliding_pair_does_not_rekey_other_findings_for_the_same_pad():
    pcb = board(tht(), smd(0.2), smd(2.3))
    for fp in pcb.footprints:
        fp.pads[0].uuid = ""
    pcb.footprints[1].reference = "J1"

    assert {v.key for v in check_tht_smd_spacing(pcb).violations} == {
        "tht_smd_spacing|J1:1:pad:0:fp:0,J1:1:pad:0:fp:1|1,2|F.Cu",
        "tht_smd_spacing|J1:1:pad:0,R1:1:pad:0|1,2|F.Cu",
    }


@pytest.mark.parametrize("with_uuids", [False, True])
def test_parity_gap_inside_one_footprint_is_exempt(with_uuids):
    pcb = PCB.load(PARITY_BOARD)
    smd_fp, tht_fp = pcb.footprints
    pad = tht_fp.pads.pop()
    pad.position = (1.5, 0.0)  # Same copper gap in the SMD footprint's local coordinates.
    smd_fp.pads.append(pad)
    if with_uuids:
        smd_fp.pads[0].uuid, pad.uuid = "smd", "tht"
    assert not check_tht_smd_spacing(pcb).violations


def test_non_plated_hole_ignored():
    npth = """(footprint "N" (layer "F.Cu") (at 0 0) (property "Reference" "H1")
      (pad "" np_thru_hole circle (at 0 0) (size 1.6 1.6) (drill 1.6) (layers "*.Cu")))"""
    assert not check_tht_smd_spacing(board(npth, smd(1.5))).violations


def test_checker_only_under_fab_view():
    pcb = board(tht(), smd(1.5))
    assert not DRCChecker(pcb).check_tht_smd_spacing().violations
    assert DRCChecker(pcb, fab_view=True).check_tht_smd_spacing().violations


@pytest.mark.parametrize(
    ("gap", "layer", "severity"),
    [
        (1.85, "F.Cu", "error"),
        (2.06, "F.Cu", "warning"),
        (1.85, "B.Cu", "error"),
    ],
)
def test_message_names_both_component_pads_and_preserves_stable_items(gap, layer, severity):
    """Issue #10172: readable pad names in message, stable UUID items preserved."""
    (v,) = check_tht_smd_spacing(board(tht(), smd(gap, layer))).violations
    assert v.severity == severity
    assert v.layer == layer
    assert "J1.1" in v.message
    assert "R1.1" in v.message
    assert layer in v.message
    assert v.actual_value == pytest.approx(gap, abs=0.002)
    assert v.items == ("smd", "tht")


def test_anchor_via_message_names_via_and_smd_pad():
    """Issue #10172: anchor-via findings name the via reference and SMD pad."""
    pcb = board(via(drill=1.4), smd_at(0.95, 1.5))
    (v,) = check_tht_smd_spacing(pcb).violations
    expected_via = via_ref(pcb.vias[0], (0.0, 0.0))
    assert expected_via in v.message
    assert "R1.1" in v.message
    assert set(v.items) == {expected_via, "smd"}


@pytest.mark.parametrize(
    ("gap", "layer", "expected_severity"),
    [
        (1.85, "F.Cu", "error"),
        (2.06, "F.Cu", "warning"),
        (3.06, "F.Cu", None),
        (1.85, "B.Cu", "error"),
    ],
)
def test_cli_reports_named_pads_bands_and_stable_items(
    tmp_path, capsys, gap, layer, expected_severity
):
    """Issue #10172: CLI JSON output preserves stable UUID items and names both pads."""
    from kicad_tools.cli.check_cmd import main

    pcb_path = tmp_path / f"tht_smd_{gap}_{layer}.kicad_pcb"
    # THT pad at (5, 5), size 1.6 -> copper edge at x=5.8.
    # SMD pad 1x1 square centred at x = 5.8 + gap + 0.5 -> copper edge gap == gap.
    smd_x = 5.8 + gap + 0.5
    pcb_path.write_text(
        f"""(kicad_pcb (version 20240108) (generator pcbnew)
  (general (thickness 1.6))
  (layers
    (0 "F.Cu" signal)
    (31 "B.Cu" signal)
    (44 "Edge.Cuts" user)
  )
  (net 0 "") (net 1 "A") (net 2 "B")
  (gr_rect (start 0 0) (end 20 20) (stroke (width 0.05) (type solid)) (fill none) (layer "Edge.Cuts"))
  (footprint "T" (layer "F.Cu") (at 5 5) (property "Reference" "J1")
    (pad "1" thru_hole circle (at 0 0) (size 1.6 1.6) (drill 0.9)
      (layers "*.Cu" "*.Mask") (net 1 "A") (uuid "uuid-j1-1")))
  (footprint "S" (layer "{layer}") (at {smd_x} 5) (property "Reference" "R1")
    (pad "1" smd rect (at 0 0) (size 1 1) (layers "{layer}") (net 2 "B") (uuid "uuid-r1-1")))
)"""
    )

    main(
        [
            str(pcb_path),
            "--mfr",
            "jlcpcb",
            "--only",
            "tht_smd_spacing",
            "--format",
            "json",
        ]
    )
    out = capsys.readouterr().out
    report = json.loads(out[out.index("{") :])
    found = [v for v in report["violations"] if v["rule_id"] == "tht_smd_spacing"]
    if expected_severity is None:
        assert not found
    else:
        assert len(found) == 1
        v = found[0]
        assert v["severity"] == expected_severity
        assert v["layer"] == layer
        assert v["actual_value"] == pytest.approx(gap, abs=0.002)
        assert "J1.1" in v["message"]
        assert "R1.1" in v["message"]
        assert layer in v["message"]
        assert v["items"] == ["uuid-j1-1", "uuid-r1-1"]
