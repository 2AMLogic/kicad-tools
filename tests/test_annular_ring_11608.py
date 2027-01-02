"""Annular ring rule: via and PTH pad rings against the resolved fab floors (Issue #11608).

JLCDFM's ``annular_ring`` category was the one fab DFM parity row with no
``kct check`` rule.  These tests pin the rule's bands on synthetic boards, its
exclusions, its unmeasured accounting, the floor-merge path that feeds it and
its registration as a ``kct check`` category.
"""

from __future__ import annotations

import inspect
import json
import math
from dataclasses import replace
from types import SimpleNamespace

import pytest

from kicad_tools.cli.check_categories import CHECK_CATEGORIES
from kicad_tools.cli.check_cmd import _apply_dfm_table
from kicad_tools.cli.check_cmd import main as check_main
from kicad_tools.drc.violation import _TYPE_CATEGORY_MAP, ViolationCategory, ViolationType
from kicad_tools.manufacturers import get_profile
from kicad_tools.manufacturers.base import DesignRules, DfmEntry, DfmThresholdTable
from kicad_tools.schema.pcb import PCB
from kicad_tools.sexp import parse_string
from kicad_tools.validate.checker import DRCChecker
from kicad_tools.validate.copper_refs import via_ref
from kicad_tools.validate.fab_dfm_parity import evaluate_parity
from kicad_tools.validate.rules.annular_ring import (
    INCOMPLETE_RULE_ID,
    RULE_ID,
    _grade,
    check_annular_ring,
)

entry_2oz = get_profile("jlcpcb").get_dfm_entry(4, 2.0, 0.5).thresholds
via_danger_2oz = entry_2oz["annular_ring_via"].danger_mm
via_warning_2oz = entry_2oz["annular_ring_via"].warning_mm
pth_danger_2oz = entry_2oz["annular_ring_pth"].danger_mm

_LAYERS_2 = '(layers (0 "F.Cu" signal) (31 "B.Cu" signal))'
_LAYERS_4 = '(layers (0 "F.Cu" signal) (1 "In1.Cu" signal) (2 "In2.Cu" signal) (31 "B.Cu" signal))'


def board(*items, layers=_LAYERS_4):
    return PCB(
        parse_string(
            """(kicad_pcb (version 20240108) (generator pcbnew)
      (general (thickness 1.6))
    """
            + layers
            + ' (net 0 "") (net 1 "A") (net 2 "B")\n'
            + "\n".join(items)
            + ")"
        )
    )


def via(x, *, drill, size, y=0, net=1, kind="", layers='"F.Cu" "B.Cu"', extra=""):
    token = f"{kind} " if kind else ""
    return (
        f"(via {token}(at {x} {y}) (size {size}) (drill {drill}) "
        f'(layers {layers}) {extra}(net {net}) (uuid "v{x}"))'
    )


def footprint(ref, *pads, at=(0, 20), rotation=0):
    angle = f" {rotation}" if rotation else ""
    return (
        f'(footprint "T" (layer "F.Cu") (at {at[0]} {at[1]}{angle}) '
        f'(property "Reference" "{ref}")\n' + "\n".join(pads) + ")"
    )


def pad(
    number, x, *, shape="circle", size=(1.6, 1.6), drill=1.0, ptype="thru_hole", net=1, extra=""
):
    uid = f"p{number}-{shape}-{size[0]}x{size[1]}"
    return (
        f'(pad "{number}" {ptype} {shape} (at {x} 0) (size {size[0]} {size[1]}) '
        f'(drill {drill}) (layers "*.Cu" "*.Mask") (net {net} "A") (uuid "{uid}")'
        f"{extra})"
    )


def router_via(**overrides):
    """A router primitive via: duck-typed, the way in-memory router vias reach rules."""
    via = SimpleNamespace(
        position=(0.0, 0.0),
        size=0.6,
        drill=0.3,
        layers=["F.Cu", "B.Cu"],
        net_number=1,
        net_name="A",
        via_type=None,
        is_micro=False,
    )
    for name, value in overrides.items():
        setattr(via, name, value)
    return via


def duck_board(*vias, footprints=()):
    """The smallest object the rule reads: no origin, no padstack layers, no net table."""
    return SimpleNamespace(
        vias=list(vias), footprints=list(footprints), copper_layers=[], get_net=lambda n: None
    )


def run(
    pcb,
    *,
    via_warning_mm=via_warning_2oz,
    pth_danger_mm=pth_danger_2oz,
    via_danger_mm=via_danger_2oz,
):
    return check_annular_ring(
        pcb, via_danger_mm, pth_danger_mm, via_warning_mm=via_warning_mm
    ).violations


def graded(pcb, **kwargs):
    return [v for v in run(pcb, **kwargs) if v.rule_id == RULE_ID]


# ---------------------------------------------------------------------------
# The recorded floors the bands are pinned against (jlcpcb.yaml dfm_thresholds).
# ---------------------------------------------------------------------------


def test_pinned_floors_are_the_recorded_2oz_table_entry():
    """The numbers below are 4layer_2oz's; a table change must be a conscious one."""
    assert (via_danger_2oz, via_warning_2oz) == (pytest.approx(0.10), pytest.approx(0.15))
    assert pth_danger_2oz == pytest.approx(0.254)
    assert entry_2oz["annular_ring_via"].warning_basis == "observed_jlcdfm"


# ---------------------------------------------------------------------------
# Via bands.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("size", "drill", "severity", "threshold"),
    [
        (0.5, 0.4, "error", via_danger_2oz),
        # Just below the danger floor.
        (0.598, 0.4, "error", via_danger_2oz),
        # A 0.6 / 0.4 via is a nominal 0.100 mm ring although float arithmetic
        # makes it 0.09999999999999998: not an error, and inside the warning band.
        (0.6, 0.4, "warning", via_warning_2oz),
        # Just above the danger floor.
        (0.602, 0.4, "warning", via_warning_2oz),
        (0.65, 0.4, "warning", via_warning_2oz),
        # Just below the warning edge.
        (0.698, 0.4, "warning", via_warning_2oz),
        # Exactly at the warning edge is clean (the edge is inclusive).
        (0.7, 0.4, None, None),
        (0.9, 0.4, None, None),
    ],
)
def test_via_bands(size, drill, severity, threshold):
    found = graded(board(via(10, drill=drill, size=size)))
    if severity is None:
        assert not found
        return
    (v,) = found
    assert v.severity == severity
    assert v.actual_value == pytest.approx((size - drill) / 2)
    assert v.required_value == pytest.approx(threshold)
    assert v.rule_id == RULE_ID


def test_below_floor_via_is_one_error_never_also_a_warning():
    found = graded(board(via(10, drill=0.4, size=0.5)))
    assert [v.severity for v in found] == ["error"]


def test_via_warning_needs_a_recorded_band():
    """A stackup entry without ``annular_ring_via.warning_mm`` has no warning band."""
    pcb = board(via(10, drill=0.4, size=0.6), via(20, drill=0.4, size=0.65))
    assert not graded(pcb, via_warning_mm=None)
    # The danger floor still applies without a band.
    (v,) = graded(board(via(10, drill=0.4, size=0.5)), via_warning_mm=None)
    assert v.severity == "error"


def test_via_finding_names_the_via_its_net_the_ring_and_the_threshold():
    pcb = board(via(10, drill=0.3, size=0.55))
    (v,) = graded(pcb)
    assert v.message == (
        f"{via_ref(pcb.vias[0])} (net 'A'): annular ring 0.1250mm "
        "is below the 0.1500mm warning band edge"
    )
    assert via_ref(pcb.vias[0]) == "Via@10/0:F.Cu-B.Cu:d0.3/s0.55"
    assert v.items == (via_ref(pcb.vias[0]),)
    assert v.nets == ("A",)
    assert v.location == pytest.approx((10.0, 0.0))


def test_netless_via_is_named_as_such():
    pcb = board(via(10, drill=0.4, size=0.5, net=0))
    (v,) = graded(pcb)
    assert "(no net)" in v.message
    assert v.nets == ()


def test_microvias_carry_their_own_floor_and_are_skipped():
    micro = via(10, drill=0.1, size=0.2, kind="micro", layers='"F.Cu" "In1.Cu"')
    assert not graded(board(micro))
    # A router primitive via carries ``is_micro`` instead of the file's type token.
    assert not graded(duck_board(router_via(is_micro=True, size=0.2, drill=0.1)))


@pytest.mark.parametrize("kind", ["blind", "buried"])
def test_blind_and_buried_vias_are_judged(kind):
    found = graded(board(via(10, drill=0.4, size=0.5, kind=kind, layers='"F.Cu" "In1.Cu"')))
    assert [v.severity for v in found] == ["error"]
    assert found[0].items == ("Via@10/0:F.Cu-In1.Cu:d0.4/s0.5",)


# ---------------------------------------------------------------------------
# Plated through-hole pads.
# ---------------------------------------------------------------------------


def test_pth_pad_below_the_2oz_floor_is_an_error_and_at_the_floor_is_clean():
    thin = footprint("J1", pad("1", 0, size=(1.4, 1.4)))  # ring 0.200
    at_floor = footprint("J2", pad("1", 0, size=(1.508, 1.508)))  # ring 0.254
    wide = footprint("J3", pad("1", 0, size=(1.6, 1.6)))  # ring 0.300
    (v,) = graded(board(thin, at_floor, wide))
    assert v.severity == "error"
    assert v.actual_value == pytest.approx(0.2)
    assert v.required_value == pytest.approx(0.254)
    assert v.message == (
        "PTH pad J1.1 (net 'A'): annular ring 0.2000mm is below the 0.2540mm "
        "danger floor (pad 1.400mm, drill 1.000mm)"
    )
    assert v.items == ("J1.1",)
    assert v.location == pytest.approx((0.0, 20.0))


def test_pth_ring_follows_the_stackup_copper_weight():
    """The same 0.200 mm pad ring: an error on 2 oz (0.254), clean on 1 oz (0.18)."""
    one_oz = get_profile("jlcpcb").get_dfm_entry(2, 1.0, 0.0).thresholds["annular_ring_pth"]
    assert one_oz.danger_mm == pytest.approx(0.18)
    thin = board(footprint("J1", pad("1", 0, size=(1.4, 1.4))))
    assert not graded(thin, pth_danger_mm=one_oz.danger_mm)
    (v,) = graded(thin, pth_danger_mm=pth_danger_2oz)
    assert v.severity == "error"


def test_the_same_via_ring_grades_differently_per_stackup():
    """The guide's worked example: a 0.55 / 0.3 mm via (0.125 mm ring)."""
    pcb = board(via(10, drill=0.3, size=0.55))
    expected = {
        (2, 1.0): ("error", 0.15),
        (2, 2.0): ("error", 0.15),
        (4, 1.0): None,
        (4, 2.0): ("warning", 0.15),
        (6, 1.0): None,  # 0.05 mm via floor (#11982)
    }
    for stackup, verdict in expected.items():
        rules = get_profile("jlcpcb").get_design_rules(*stackup)
        found = check_annular_ring(
            pcb,
            rules.min_annular_ring_mm,
            rules.min_pth_annular_ring_mm,
            via_warning_mm=rules.annular_ring_via_warning_mm,
        ).violations
        if verdict is None:
            assert not found, stackup
            continue
        assert [(v.severity, v.required_value) for v in found] == [verdict], stackup


def test_pth_pads_get_no_warning_even_where_a_via_band_exists():
    """No PTH warning edge was ever observed, so the via band never reaches pads."""
    pads = board(footprint("J1", pad("1", 0, size=(1.608, 1.608))))  # ring 0.304
    assert not graded(pads, via_warning_mm=0.5)


@pytest.mark.parametrize(
    ("shape", "size", "ring"),
    [
        ("circle", (1.3, 1.3), 0.15),
        ("rect", (1.2, 2.0), 0.1),
        ("oval", (2.0, 1.2), 0.1),
        ("obround", (1.2, 2.0), 0.1),
        ("roundrect", (1.2, 1.2), 0.1),
    ],
)
def test_every_measurable_shape_is_judged_by_its_narrowest_extent(shape, size, ring):
    (v,) = graded(board(footprint("J1", pad("1", 0, shape=shape, size=size))))
    assert v.severity == "error"
    assert v.actual_value == pytest.approx(ring)


@pytest.mark.parametrize("rotation", [0, 90, 270])
def test_pad_ring_does_not_depend_on_footprint_rotation(rotation):
    """The drill shares the pad's rotation, so the narrowest extent is unchanged."""
    found = graded(
        board(footprint("J1", pad("1", 0, shape="rect", size=(1.2, 2.0)), rotation=rotation))
    )
    assert [v.severity for v in found] == ["error"]
    assert found[0].actual_value == pytest.approx(0.1)


def test_oval_drill_is_judged_on_both_axes():
    slot_ok = footprint(
        "J1",
        '(pad "1" thru_hole oval (at 0 0) (size 1.6 1.0) (drill oval 1.0 0.4) (layers "*.Cu" "*.Mask") (net 1 "A") (uuid "s1"))',
    )
    slot_thin = footprint(
        "J2",
        '(pad "1" thru_hole oval (at 0 0) (size 1.4 0.8) (drill oval 1.0 0.4) (layers "*.Cu" "*.Mask") (net 1 "A") (uuid "s2"))',
    )
    (v,) = graded(board(slot_ok, slot_thin))
    assert v.items == ("J2.1",)
    assert v.actual_value == pytest.approx(0.2)
    assert v.message.endswith("(pad 0.800mm, drill 1.000 x 0.400mm)")


def test_non_plated_holes_are_skipped():
    """An NPTH has no plating and so no ring, however little copper it leaves."""
    npth = (
        '(pad "2" np_thru_hole circle (at 0 0) (size 0.6 0.6) (drill 0.5) '
        '(layers "F&B.Cu" "*.Mask") (uuid "n1"))'
    )
    assert not run(board(footprint("H1", npth)))


def test_smd_and_copper_less_pads_are_skipped():
    smd = '(pad "1" smd rect (at 0 0) (size 0.2 0.2) (drill 0.15) (layers "F.Cu") (net 1 "A") (uuid "s"))'
    paste_only = (
        '(pad "1" thru_hole circle (at 0 0) (size 1.6 1.6) (drill 1.5) '
        '(layers "F.Paste") (net 1 "A") (uuid "p"))'
    )
    assert not run(board(footprint("U1", smd, paste_only)))


# ---------------------------------------------------------------------------
# Unmeasured items are reported, never silently cleared.
# ---------------------------------------------------------------------------


def _incomplete(pcb, **kwargs):
    return [v for v in run(pcb, **kwargs) if v.rule_id == INCOMPLETE_RULE_ID]


def test_unmeasurable_shapes_are_reported_at_info_not_guessed():
    custom = (
        '(pad "1" thru_hole custom (at 0 0) (size 1.0 1.0) (drill 0.9) (layers "*.Cu" "*.Mask") '
        '(net 1 "A") (uuid "c") (primitives (gr_poly (pts (xy 0 0) (xy 1 0) (xy 1 1) (xy 0 1)) (width 0))))'
    )
    trapezoid = pad("2", 5, shape="trapezoid", size=(1.0, 1.0), drill=0.9)
    pcb = board(footprint("J1", custom, trapezoid))
    # The bounding box would say 0.05 mm, an error, for both; neither is guessed.
    assert not graded(pcb)
    found = _incomplete(pcb)
    by_shape = {v.message.split("shape ")[1].split(" were")[0]: v for v in found}
    assert set(by_shape) == {"'custom'", "'trapezoid'"}
    for v in found:
        assert v.rule_id == INCOMPLETE_RULE_ID
        assert v.severity == "info"
        assert v.is_info and not v.is_error and not v.is_warning
        assert "unjudged, not cleared" in v.message
    assert by_shape["'custom'"].message.endswith("not cleared: J1.1")
    assert by_shape["'trapezoid'"].message.endswith("not cleared: J1.2")


def test_offset_drill_is_measured_from_the_true_copper():
    """Issue #11903: the offset thins the near side to 0 mm, an error, no longer unmeasured."""
    offset = (
        '(pad "1" thru_hole rect (at 0 0) (size 1.2 2.0) (drill 1.0 (offset 0.1 0)) '
        '(layers "*.Cu" "*.Mask") (net 1 "A") (uuid "o"))'
    )
    found = run(board(footprint("J1", offset)))
    assert [v.rule_id for v in found] == [RULE_ID]
    (v,) = found
    assert v.severity == "error"
    assert v.actual_value == 0.0
    assert v.required_value == pytest.approx(pth_danger_2oz)
    assert v.message == (
        "PTH pad J1.1 (net 'A'): annular ring 0.0000mm is below the 0.2540mm "
        "danger floor (pad 1.200mm, drill 1.000mm)"
    )


def test_padstack_pad_is_unmeasured():
    stacked = pad("1", 0, extra='(padstack (layer "B.Cu" (size 1.2)))')
    pcb = board(footprint("J1", stacked))
    assert not graded(pcb)
    (v,) = _incomplete(pcb)
    assert "1 plated pad(s) carrying a padstack were not measured" in v.message


def test_unnumbered_pad_gets_an_index_label():
    stacked = pad("", 0, extra='(padstack (layer "B.Cu" (size 1.2)))')
    (v,) = _incomplete(board(footprint("J1", stacked)))
    assert v.message.endswith("not cleared: J1.#0")


def test_incomplete_message_caps_the_listed_identities():
    pads = [pad(str(i), 3 * i, shape="trapezoid", size=(1.0, 1.0), drill=0.9) for i in range(12)]
    (v,) = _incomplete(board(footprint("J1", *pads)))
    assert "12 plated pad(s) of shape 'trapezoid' were not measured" in v.message
    listed = sorted(f"J1.{i}" for i in range(12))[:10]
    assert v.message.endswith("not cleared: " + ", ".join(listed) + ", +2 more")


def test_padstack_via_is_measured_by_its_smallest_layer():
    """The top-level size is the front layer only; an inner layer may be smaller."""
    inner_thin = via(
        10,
        drill=0.3,
        size=0.6,
        extra='(padstack (layer "F.Cu" (size 0.6)) (layer "In1.Cu" (size 0.5)) (layer "In2.Cu" (size 0.5)) (layer "B.Cu" (size 0.6))) ',
    )
    # Nominal size alone would read a clean 0.150 mm; the inner layers say 0.100.
    (v,) = graded(board(inner_thin))
    assert v.severity == "warning"
    assert v.actual_value == pytest.approx(0.1)

    front_only = via(
        20,
        drill=0.3,
        size=0.6,
        extra='(padstack (mode "custom") (layer "F.Cu" (size 0.6)) (layer "B.Cu" (size 0.45))) ',
    )
    (v,) = graded(board(front_only))
    assert v.severity == "error"
    assert v.actual_value == pytest.approx(0.075)

    shared_inner = via(
        30,
        drill=0.3,
        size=0.6,
        extra='(padstack (mode "front_inner_back") (layer "Inner" (size 0.55)) (layer "B.Cu" (size 0.6))) ',
    )
    (v,) = graded(board(shared_inner))
    assert v.actual_value == pytest.approx(0.125)


def test_unreadable_padstack_via_is_unmeasured():
    unreadable = via(10, drill=0.3, size=0.6, extra="(padstack) ")
    pcb = board(unreadable)
    assert not graded(pcb)
    (v,) = _incomplete(pcb)
    assert "1 via(s) with an unreadable padstack were not measured" in v.message
    assert v.message.endswith(f"not cleared: {via_ref(pcb.vias[0])}")


def test_non_finite_ring_is_reported_never_clean():
    """``_grade`` compares with ``not (ring >= edge)`` so NaN cannot read as clean."""
    assert _grade(math.nan, 0.1, 0.15) == ("error", 0.1)
    bad_pad = SimpleNamespace(
        type="thru_hole",
        shape="circle",
        number="1",
        size=(math.nan, 1.6),
        drill=1.0,
        drill_size=None,
        drill_offset=(0.0, 0.0),
        layers=["*.Cu", "*.Mask"],
        position=(0.0, 0.0),
        net_number=1,
        net_name="A",
    )
    fp = SimpleNamespace(
        reference="J1", name="J1", position=(0.0, 0.0), rotation=0.0, pads=[bad_pad]
    )
    (v,) = graded(duck_board(footprints=[fp]))
    assert v.severity == "error"
    assert math.isnan(v.actual_value)


# ---------------------------------------------------------------------------
# Threshold validation.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad", [None, 0, -0.1, math.nan, math.inf])
def test_floors_must_be_finite_positive_numbers(bad):
    with pytest.raises(ValueError, match="via floor"):
        check_annular_ring(board(), bad, pth_danger_2oz)
    with pytest.raises(ValueError, match="PTH floor"):
        check_annular_ring(board(), via_danger_2oz, bad)


@pytest.mark.parametrize("bad", [0, -0.1, math.nan, math.inf])
def test_warning_edge_when_set_must_be_finite_positive(bad):
    with pytest.raises(ValueError, match="warning edge"):
        check_annular_ring(board(), via_danger_2oz, pth_danger_2oz, via_warning_mm=bad)


# ---------------------------------------------------------------------------
# DRCChecker integration.
# ---------------------------------------------------------------------------


def test_checker_method_is_fab_view_gated():
    pcb = board(via(10, drill=0.4, size=0.5))
    quiet = DRCChecker(pcb, manufacturer="jlcpcb", layers=4, copper_oz=2.0)
    assert quiet.check_annular_ring().violations == []
    fab_view = DRCChecker(pcb, manufacturer="jlcpcb", layers=4, copper_oz=2.0, fab_view=True)
    assert [v.severity for v in fab_view.check_annular_ring().violations] == ["error"]
    assert fab_view.design_rules.annular_ring_via_warning_mm == pytest.approx(0.15)


def test_checker_method_reports_sheet_absolute_locations():
    pcb = board(
        '(gr_rect (start 100 50) (end 140 90) (stroke (width 0.1) (type default)) (fill none) (layer "Edge.Cuts"))',
        via(110, drill=0.4, size=0.5, y=60),
        footprint("J1", pad("1", 0, size=(1.4, 1.4)), at=(130, 70)),
    )
    assert pcb.board_origin != (0.0, 0.0)
    checker = DRCChecker(pcb, manufacturer="jlcpcb", layers=4, copper_oz=2.0, fab_view=True)
    found = checker.check_annular_ring().violations
    assert sorted(v.location for v in found) == [(110.0, 60.0), (130.0, 70.0)]


def test_pth_floor_falls_back_to_the_via_floor_when_the_profile_sets_none():
    pcb = board(footprint("J1", pad("1", 0, size=(1.4, 1.4))))
    checker = DRCChecker(pcb, manufacturer="jlcpcb", layers=4, copper_oz=2.0, fab_view=True)
    checker.design_rules = replace(
        checker.design_rules, min_pth_annular_ring_mm=None, min_annular_ring_mm=0.25
    )
    assert [v.severity for v in checker.check_annular_ring().violations] == ["error"]
    checker.design_rules = replace(checker.design_rules, min_annular_ring_mm=0.15)
    assert checker.check_annular_ring().violations == []


def test_checker_verdict_follows_the_loaded_profile_threshold(monkeypatch):
    """Varying the loaded JLCDFM band moves the verdict (same seam as #10172)."""
    pcb = board(via(10, drill=0.3, size=0.55))  # ring 0.125
    profile = get_profile("jlcpcb")
    base_table = profile.dfm_thresholds
    assert base_table is not None

    def with_via_band(danger_mm, warning_mm):
        entries = []
        for e in base_table.entries:
            if "annular_ring_via" not in e.thresholds:
                entries.append(e)  # a construction entry leaves the via ring unsourced
                continue
            new_th = replace(
                e.thresholds["annular_ring_via"], danger_mm=danger_mm, warning_mm=warning_mm
            )
            entries.append(
                DfmEntry(
                    key=e.key,
                    layers=e.layers,
                    outer_oz=e.outer_oz,
                    inner_oz=e.inner_oz,
                    thresholds={**e.thresholds, "annular_ring_via": new_th},
                )
            )
        return DfmThresholdTable(version=base_table.version, entries=tuple(entries))

    def severities():
        return [
            v.severity
            for v in DRCChecker(pcb, manufacturer="jlcpcb", layers=4, copper_oz=2.0, fab_view=True)
            .check_annular_ring()
            .violations
        ]

    assert severities() == ["warning"]

    monkeypatch.setattr(profile, "dfm_thresholds", with_via_band(0.13, None))
    assert severities() == ["error"]

    monkeypatch.setattr(profile, "dfm_thresholds", with_via_band(0.05, 0.12))
    assert severities() == []


def test_rule_categories_are_registered():
    assert DRCChecker.category_for_rule(RULE_ID) == DRCChecker.CATEGORY_MANUFACTURING
    assert DRCChecker.category_for_rule(INCOMPLETE_RULE_ID) == DRCChecker.CATEGORY_ADVISORY
    assert "check_annular_ring" in DRCChecker.CHECK_ALL_METHODS


# ---------------------------------------------------------------------------
# The floor-merge path that feeds the rule (DesignRules / apply_dfm_floors).
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("stackup", [(4, 1.0), (2, 1.0), (2, 2.0), (6, 1.0)])
def test_stackups_without_a_recorded_via_warning_band_have_none(stackup):
    assert get_profile("jlcpcb").get_design_rules(*stackup).annular_ring_via_warning_mm is None


def test_2oz_stackup_carries_the_recorded_via_warning_band():
    assert get_profile("jlcpcb").get_design_rules(4, 2.0).annular_ring_via_warning_mm == (
        pytest.approx(0.15)
    )


def test_construction_entry_without_a_via_band_clears_it():
    """``4layer_2oz_inner1oz`` leaves ``annular_ring_via`` unsourced."""
    profile = get_profile("jlcpcb")
    construction = profile.get_dfm_entry(4, 2.0, 1.0, construction="JLC041621-3313")
    assert construction is not None and "annular_ring_via" in construction.unsourced_thresholds
    rules = profile.get_design_rules(4, 2.0, inner_copper_oz=1.0, construction="JLC041621-3313")
    assert rules.annular_ring_via_warning_mm is None
    # The weight-keyed band does not survive the re-apply on a construction board.
    seeded = replace(rules, annular_ring_via_warning_mm=0.15)
    assert profile.apply_dfm_floors(seeded, construction).annular_ring_via_warning_mm is None


def test_cli_dfm_table_path_carries_and_clears_the_via_warning():
    """``kct check``'s ``_apply_dfm_table`` resolves the entry the rule reads."""
    profile = get_profile("jlcpcb")

    def checker():
        c = SimpleNamespace()
        c.pcb = SimpleNamespace(copper_layers=["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"])
        # Drop the band to prove _apply_dfm_table (not get_design_rules) re-sets it.
        c.design_rules = replace(profile.get_design_rules(4, 2.0), annular_ring_via_warning_mm=None)
        return c

    two_oz = checker()
    cw: dict = {}
    assert _apply_dfm_table(two_oz, "jlcpcb", 4, 2.0, 0.5, 2.0, cw) is False
    assert two_oz.design_rules.annular_ring_via_warning_mm == pytest.approx(0.15)
    assert cw["dfm_table"]["thresholds"]["annular_ring_via"]["warning_mm"] == pytest.approx(0.15)

    # A stackup with no entry (the ``incomplete`` verdict) carries no band.
    missing = checker()
    missing.design_rules = replace(missing.design_rules, annular_ring_via_warning_mm=0.15)
    assert _apply_dfm_table(missing, "jlcpcb", 4, 3.0, 0.5, 1.0, {}) is True
    assert missing.design_rules.annular_ring_via_warning_mm is None

    # An entry that exists but records no via band clears a previously bound one.
    one_oz = checker()
    one_oz.design_rules = replace(one_oz.design_rules, annular_ring_via_warning_mm=0.15)
    assert _apply_dfm_table(one_oz, "jlcpcb", 4, 1.0, 0.5, 1.0, {}) is False
    assert one_oz.design_rules.annular_ring_via_warning_mm is None


def test_other_manufacturers_have_no_via_warning_band():
    assert get_profile("pcbway").get_design_rules(4, 1.0).annular_ring_via_warning_mm is None


def test_field_is_serialized_and_keeps_positional_constructor_order():
    rules = get_profile("jlcpcb").get_design_rules(4, 2.0)
    assert rules.to_dict()["annular_ring_via_warning_mm"] == pytest.approx(0.15)
    # Keep the original positional index when new fields are added. Read the
    # constructor: ``dataclasses.fields`` also counts keyword-only fields.
    positional = [
        p.name
        for p in inspect.signature(DesignRules).parameters.values()
        if p.kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
    ]
    assert positional[45] == "annular_ring_via_warning_mm"


# ---------------------------------------------------------------------------
# Registration as a ``kct check`` category and a ``ViolationType``.
# ---------------------------------------------------------------------------


def test_category_and_violation_types_are_registered():
    assert "annular_ring" in CHECK_CATEGORIES
    assert ViolationType.from_string(RULE_ID) is ViolationType.ANNULAR_RING
    assert ViolationType.from_string(INCOMPLETE_RULE_ID) is ViolationType.ANNULAR_RING_INCOMPLETE
    assert ViolationType.ANNULAR_RING.value == RULE_ID
    assert _TYPE_CATEGORY_MAP[ViolationType.ANNULAR_RING] is ViolationCategory.MANUFACTURING


def test_lazy_package_export():
    import kicad_tools.validate.rules as rules_pkg

    assert rules_pkg.check_annular_ring is check_annular_ring
    assert "check_annular_ring" in rules_pkg.__all__


# ---------------------------------------------------------------------------
# ``kct check`` end to end.
# ---------------------------------------------------------------------------

STACKUP_2OZ = """(setup (stackup
    (layer "F.Cu" (type "copper") (thickness 0.07))
    (layer "In1.Cu" (type "copper") (thickness 0.0175))
    (layer "In2.Cu" (type "copper") (thickness 0.0175))
    (layer "B.Cu" (type "copper") (thickness 0.07))))"""
STACKUP_1OZ = STACKUP_2OZ.replace("0.07)", "0.035)")
# No DFM table entry and no recognised factory construction.
STACKUP_2OZ_INNER_1OZ = STACKUP_2OZ.replace("0.0175)", "0.035)")

_DANGER_VIA = via(30, drill=0.4, size=0.5, net=2)  # ring 0.050
_BAND_VIA = via(10, drill=0.3, size=0.55)  # ring 0.125
_CLEAN_VIA = via(20, drill=0.3, size=0.6)  # ring 0.150
_THIN_PAD = footprint("J1", pad("1", 0, size=(1.4, 1.4)))  # ring 0.200
_WIDE_PAD = footprint("J2", pad("1", 0, size=(1.7, 1.7)))  # ring 0.350


def _write_board(tmp_path, stackup, *items):
    path = tmp_path / "board.kicad_pcb"
    path.write_text(
        f"""(kicad_pcb (version 20240108) (generator pcbnew)
  (general (thickness 1.6))
  {_LAYERS_4}
  {stackup}
  (net 0 "") (net 1 "A") (net 2 "B")
  {"".join(items)}
)
"""
    )
    return path


def _write_mixed_board(tmp_path, stackup):
    """One via per band plus a thin plated pad."""
    return _write_board(tmp_path, stackup, _BAND_VIA, _CLEAN_VIA, _DANGER_VIA, _THIN_PAD)


def _cli(capsys, path, *, mfr="jlcpcb", only="annular_ring"):
    rc = check_main([str(path), "--mfr", mfr, "--only", only, "--drc-only", "--format", "json"])
    out = capsys.readouterr().out
    return rc, json.loads(out[out.index("{") :])


def test_cli_only_annular_ring_on_a_2oz_board(tmp_path, capsys):
    """AC 1 and AC 2: error below the floor, warning in the band, nothing for a clean via."""
    rc, report = _cli(capsys, _write_mixed_board(tmp_path, STACKUP_2OZ))
    assert rc == 2
    assert report["copper_weights"]["dfm_table"]["entry"] == "4layer_2oz"
    assert report["coverage"]["annular_ring"]["status"] == "checked"
    assert {(v["severity"], v["items"][0]) for v in report["violations"]} == {
        ("error", "Via@30/0:F.Cu-B.Cu:d0.4/s0.5"),
        ("error", "J1.1"),
        ("warning", "Via@10/0:F.Cu-B.Cu:d0.3/s0.55"),
    }
    assert {v["rule_id"] for v in report["violations"]} == {RULE_ID}


def test_cli_compliant_board_passes_with_the_category_checked(tmp_path, capsys):
    path = _write_board(tmp_path, STACKUP_2OZ, _CLEAN_VIA, _WIDE_PAD)
    rc, report = _cli(capsys, path)
    assert rc == 0
    assert report["violations"] == []
    assert report["coverage"]["annular_ring"]["status"] == "checked"


def test_cli_1oz_stackup_has_no_via_warning_band(tmp_path, capsys):
    rc, report = _cli(capsys, _write_mixed_board(tmp_path, STACKUP_1OZ))
    # 0.050 mm is below 1 oz's 0.10 mm via floor; the band via and the pad are clean.
    assert rc == 2
    assert [v["items"] for v in report["violations"]] == [["Via@30/0:F.Cu-B.Cu:d0.4/s0.5"]]


@pytest.mark.parametrize("mfr", ["jlcpcb", "jlc"])
@pytest.mark.parametrize(
    ("stackup", "entry", "verdict", "warnings"),
    [
        (STACKUP_2OZ, "4layer_2oz", "pass", [(0.125, 0.15)]),
        (STACKUP_2OZ_INNER_1OZ, None, "incomplete", []),
    ],
    ids=["covered", "uncovered"],
)
def test_cli_and_fix_drc_use_the_same_via_warning_band(
    tmp_path, capsys, mfr, stackup, entry, verdict, warnings
):
    """Issue #12238: fix-drc must not borrow the 0.5 oz inner entry's warning edge."""
    from kicad_tools.cli.fix_drc_cmd import _run_python_drc

    path = _write_board(tmp_path, stackup, _BAND_VIA)
    _rc, report = _cli(capsys, path, mfr=mfr)
    assert report["copper_weights"]["dfm_table"]["entry"] == entry
    assert report["verdict"] == verdict
    assert {v["severity"] for v in report["violations"]} <= {"warning"}
    assert [
        (pytest.approx(v["actual_value"]), pytest.approx(v["required_value"]))
        for v in report["violations"]
    ] == warnings

    repair = _run_python_drc(path, manufacturer=mfr)
    rings = [v for v in repair.violations if v.type_str == RULE_ID]
    assert [
        (pytest.approx(v.actual_value_mm), pytest.approx(v.required_value_mm)) for v in rings
    ] == warnings
    assert not any(v.is_error for v in rings)


def test_cli_other_manufacturer_skips_the_category(tmp_path, capsys):
    # PCBWay publishes no 2 oz 4-layer entry at all (#8836 fails closed), so use 1 oz.
    rc, report = _cli(capsys, _write_mixed_board(tmp_path, STACKUP_1OZ), mfr="pcbway")
    assert rc == 0
    assert report["violations"] == []
    assert report["coverage"]["annular_ring"]["status"] == "skipped:opt_in:--mfr jlcpcb"


def test_cli_plated_slot_has_same_ring_under_both_rule_ids(tmp_path, capsys):
    slot = footprint("J1", pad("1", 0, shape="oval", size=(1.0, 1.6), drill="oval 0.9 1.4"))
    path = _write_board(tmp_path, STACKUP_1OZ, slot)
    rc, report = _cli(capsys, path, only="annular_ring,solder_mask")
    assert rc == 2
    assert sorted(v["rule_id"] for v in report["violations"]) == [RULE_ID, "pth_annular_ring"]
    for v in report["violations"]:
        assert v["actual_value"] == pytest.approx(0.05)


def test_cli_below_floor_ring_is_listed_under_both_rule_ids(tmp_path, capsys):
    """The fab-view rule shares its error floor with the two older ids (by design)."""
    path = _write_mixed_board(tmp_path, STACKUP_2OZ)
    rc, report = _cli(capsys, path, only="annular_ring,dimensions,solder_mask")
    assert rc == 2
    by_rule = {}
    for v in report["violations"]:
        by_rule.setdefault(v["rule_id"], []).append(v)
    # The 0.5 mm danger via still meets the 0.45 mm via-diameter floor, so the
    # older ids contribute exactly one finding each for the shared error floor.
    assert set(by_rule) == {RULE_ID, "dimension_annular_ring", "pth_annular_ring"}
    assert len(by_rule[RULE_ID]) == 3
    assert len(by_rule["dimension_annular_ring"]) == 1  # the 0.050 mm via
    assert len(by_rule["pth_annular_ring"]) == 1  # J1.1


def test_parity_row_counts_the_rules_findings(tmp_path):
    """AC 3: the row names the rule and its kct-vs-fab count is the rule's findings."""
    from kicad_tools.cli.check_cmd import build_check_rule_set, run_check_rule_set

    path = _write_mixed_board(tmp_path, STACKUP_2OZ)
    results = run_check_rule_set(build_check_rule_set(path))
    # The older id reports the same via, but only the rule's own findings count.
    assert any(v.rule_id == "dimension_annular_ring" for v in results.violations)
    report = evaluate_parity(
        "jlcpcb",
        findings=results.violations,
        recorded_counts={"annular_ring": {"danger": 0, "warning": 100}},
    )
    (row,) = [c for c in report.comparisons if c.category == "annular_ring"]
    assert (row.kct_errors, row.kct_warnings) == (2, 1)
    assert (row.fab_danger, row.fab_warning) == (0, 100)
    assert row.fab_only_danger is False
    (parity_row,) = [r for r in report.rows if r.category == "annular_ring"]
    assert parity_row.status == "partial"
    assert parity_row.kct_rules == (RULE_ID,)
    assert parity_row.count_rule_ids == (RULE_ID,)
    assert parity_row.danger_capable is False
