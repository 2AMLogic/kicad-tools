"""Regression tests for via-barrel clearance on every spanned copper layer.

Issue #3487: ``clearance_segment_via`` only compared vias against
segments on layers explicitly listed in the via's ``(layers ...)``
node.  KiCad declares only the endpoint pair (a through-via on a
4-layer board reads ``(layers "F.Cu" "B.Cu")``), so barrel-vs-segment
conflicts on inner layers were silently skipped -- the softstart rev B
board shipped 3 real cross-net barrel shorts that ``kct check`` could
not see (found by PR #3481's step-10d geometric sweep).

These tests verify:

1.  **Through-via vs inner-layer segment**: violations now fire on
    In1.Cu / In2.Cu (the primary bug case).
2.  **Endpoint layers unchanged**: F.Cu / B.Cu behavior is identical
    to before (regression guard).
3.  **Blind/micro vias**: the barrel only spans its declared range --
    a segment on a layer OUTSIDE the range must not be flagged.
4.  **Same-net and far-away segments**: no over-reporting.
5.  **Non-segment pairs**: uniform vias keep their report counts. Varying
    padstacks are measured on each shared layer.
6.  **Co-location skip (#2706)**: still applies on inner layers.
7.  **No common endpoint (#12203)**: via pairs whose spans overlap but
    share no endpoint layer are judged at the ends of the overlap.
8.  **`via_spans_layer` helper**: unit coverage of the shared
    predicate in ``kicad_tools.core.layers``.
"""

from __future__ import annotations

from itertools import product
from pathlib import Path

import pytest

from kicad_tools.core.layers import COPPER_LAYER_ORDER, via_spans_layer
from tests._via_pair_board import (
    BLIND,
    BURIED,
    HV_TRACK,
    KEEP_ENDS,
    REMOVE,
    REMOVED_PAD,
    THROUGH,
    WIDE_BACK_PAD,
    pad_stack,
    plated_pad,
    via_pair_board,
)

# ---------------------------------------------------------------------------
# Synthetic 4-layer PCB fixtures
# ---------------------------------------------------------------------------

_HEADER_4L = """\
(kicad_pcb
  (version 20240108)
  (generator "test")
  (generator_version "8.0")
  (general (thickness 1.6) (legacy_teardrops no))
  (paper "A4")
  (layers
    (0 "F.Cu" signal)
    (4 "In1.Cu" signal)
    (6 "In2.Cu" signal)
    (2 "B.Cu" signal)
    (44 "Edge.Cuts" user)
  )
  (setup (pad_to_mask_clearance 0))
  (net 0 "")
  (net 1 "SIG1")
  (net 2 "SIG2")
"""


def _pcb_via_vs_segment(layer: str, seg_x: float, via_sexp: str | None = None) -> str:
    """4-layer board: one net-1 via at (100, 100), one net-2 vertical segment.

    The segment runs x=``seg_x``, y=99..101 on ``layer``.  With via size
    0.6 (radius 0.3) and trace width 0.2 (half-width 0.1), the
    edge-to-edge clearance is ``|seg_x - 100| - 0.4`` -- e.g. seg_x =
    100.3 gives -0.1 mm (hard overlap), seg_x = 101 gives +0.6 mm (clean).
    """
    via = via_sexp or (
        "(via (at 100 100) (size 0.6) (drill 0.3)"
        ' (layers "F.Cu" "B.Cu") (net 1 "SIG1") (uuid "via-1"))'
    )
    return (
        _HEADER_4L
        + f"  {via}\n"
        + f"  (segment (start {seg_x} 99) (end {seg_x} 101) (width 0.2)"
        + f' (layer "{layer}") (net 2 "SIG2") (uuid "seg-1"))\n'
        + ")\n"
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _check_clearances(pcb_content: str, tmp_path: Path):
    """Write a PCB fixture and return the clearance check results."""
    from kicad_tools.schema.pcb import PCB
    from kicad_tools.validate import DRCChecker

    pcb_path = tmp_path / "test.kicad_pcb"
    pcb_path.write_text(pcb_content)
    pcb = PCB.load(pcb_path)

    checker = DRCChecker(pcb, manufacturer="jlcpcb", layers=4, copper_oz=1.0)
    return checker.check_clearances()


def _segment_via_violations(results) -> list:
    return [v for v in results.violations if v.rule_id == "clearance_segment_via"]


def _via_via_violations(results) -> list:
    return [v for v in results.violations if v.rule_id == "clearance_via_via"]


# ---------------------------------------------------------------------------
# Tests: the shared via_spans_layer predicate
# ---------------------------------------------------------------------------


class TestViaSpansLayerHelper:
    """Unit coverage for kicad_tools.core.layers.via_spans_layer."""

    def test_through_via_spans_inner_layers(self):
        layers = ["F.Cu", "B.Cu"]
        assert via_spans_layer(layers, "F.Cu")
        assert via_spans_layer(layers, "In1.Cu")
        assert via_spans_layer(layers, "In2.Cu")
        assert via_spans_layer(layers, "In30.Cu")
        assert via_spans_layer(layers, "B.Cu")

    def test_blind_via_spans_only_declared_range(self):
        layers = ["F.Cu", "In1.Cu"]
        assert via_spans_layer(layers, "F.Cu")
        assert via_spans_layer(layers, "In1.Cu")
        assert not via_spans_layer(layers, "In2.Cu")
        assert not via_spans_layer(layers, "B.Cu")

    def test_buried_via_spans_inner_range(self):
        layers = ["In1.Cu", "In3.Cu"]
        assert not via_spans_layer(layers, "F.Cu")
        assert via_spans_layer(layers, "In1.Cu")
        assert via_spans_layer(layers, "In2.Cu")
        assert via_spans_layer(layers, "In3.Cu")
        assert not via_spans_layer(layers, "In4.Cu")
        assert not via_spans_layer(layers, "B.Cu")

    def test_layer_order_is_reversal_agnostic(self):
        """Span is min..max regardless of declaration order."""
        assert via_spans_layer(["B.Cu", "F.Cu"], "In2.Cu")

    def test_unknown_layers_are_rejected(self):
        assert not via_spans_layer(["F.Cu", "B.Cu"], "Edge.Cuts")
        assert not via_spans_layer(["Edge.Cuts"], "In1.Cu")
        assert not via_spans_layer([], "F.Cu")

    def test_explicit_listing_always_matches(self):
        # Single-entry layer lists still match the listed layer.
        assert via_spans_layer(["In1.Cu"], "In1.Cu")
        assert not via_spans_layer(["In1.Cu"], "In2.Cu")

    def test_canonical_order_shape(self):
        assert COPPER_LAYER_ORDER[0] == "F.Cu"
        assert COPPER_LAYER_ORDER[-1] == "B.Cu"
        assert len(COPPER_LAYER_ORDER) == 32  # F.Cu + In1..In30 + B.Cu

    def test_net_status_delegates_to_shared_helper(self):
        """The NetStatusAnalyzer class attribute mirrors the shared order."""
        from kicad_tools.analysis.net_status import NetStatusAnalyzer

        assert list(COPPER_LAYER_ORDER) == NetStatusAnalyzer._COPPER_LAYER_ORDER


# ---------------------------------------------------------------------------
# Tests: through-via barrel vs inner-layer segments (the #3487 bug)
# ---------------------------------------------------------------------------


class TestThroughViaInnerLayerSegments:
    """Through-via barrels must be checked against inner-layer segments."""

    def test_in1_overlap_fires(self, tmp_path: Path):
        """Barrel-on-trace on In1.Cu (the softstart hard-short case)."""
        results = _check_clearances(_pcb_via_vs_segment("In1.Cu", 100.3), tmp_path)
        viols = _segment_via_violations(results)
        assert len(viols) == 1, (
            "Through-via barrel overlapping a cross-net In1.Cu segment "
            "must produce a clearance_segment_via violation (Issue #3487 "
            "blind spot)."
        )
        assert viols[0].actual_value < 0  # hard overlap
        assert viols[0].layer == "In1.Cu"

    def test_in2_near_miss_fires(self, tmp_path: Path):
        """Sub-minimum (but positive) clearance on In2.Cu fires too."""
        # seg_x = 100.45 -> edge clearance 0.05 mm < 0.127 mm minimum.
        results = _check_clearances(_pcb_via_vs_segment("In2.Cu", 100.45), tmp_path)
        viols = _segment_via_violations(results)
        assert len(viols) == 1
        assert 0 < viols[0].actual_value < 0.127
        assert viols[0].layer == "In2.Cu"

    def test_bottom_layer_still_fires(self, tmp_path: Path):
        """Regression: B.Cu (explicitly listed) behavior unchanged."""
        results = _check_clearances(_pcb_via_vs_segment("B.Cu", 100.3), tmp_path)
        assert len(_segment_via_violations(results)) == 1

    def test_front_layer_still_fires(self, tmp_path: Path):
        """Regression: F.Cu (explicitly listed) behavior unchanged."""
        results = _check_clearances(_pcb_via_vs_segment("F.Cu", 100.3), tmp_path)
        assert len(_segment_via_violations(results)) == 1

    def test_inner_segment_with_clean_clearance_passes(self, tmp_path: Path):
        """An inner-layer segment well clear of the barrel is not flagged."""
        results = _check_clearances(_pcb_via_vs_segment("In1.Cu", 101.0), tmp_path)
        assert len(_segment_via_violations(results)) == 0

    def test_same_net_inner_segment_not_flagged(self, tmp_path: Path):
        """Same-net copper may touch -- including on inner layers."""
        pcb = (
            _HEADER_4L + "  (via (at 100 100) (size 0.6) (drill 0.3)"
            ' (layers "F.Cu" "B.Cu") (net 1 "SIG1") (uuid "via-1"))\n'
            "  (segment (start 100.3 99) (end 100.3 101) (width 0.2)"
            ' (layer "In1.Cu") (net 1 "SIG1") (uuid "seg-1"))\n'
            ")\n"
        )
        results = _check_clearances(pcb, tmp_path)
        assert len(_segment_via_violations(results)) == 0

    def test_colocation_skip_applies_on_inner_layers(self, tmp_path: Path):
        """The #2706 endpoint-at-via-center skip also applies on In1.Cu.

        The router's in-pad escape invariant places inner-layer stub
        endpoints exactly at via centers; the cross-net co-location
        suppression must keep working now that inner layers are scanned.
        """
        pcb = (
            _HEADER_4L + "  (via (at 100 100) (size 0.6) (drill 0.3)"
            ' (layers "F.Cu" "B.Cu") (net 1 "SIG1") (uuid "via-1"))\n'
            "  (segment (start 100 100) (end 101 100) (width 0.2)"
            ' (layer "In1.Cu") (net 2 "SIG2") (uuid "seg-1"))\n'
            ")\n"
        )
        results = _check_clearances(pcb, tmp_path)
        assert len(_segment_via_violations(results)) == 0


# ---------------------------------------------------------------------------
# Tests: blind / micro vias only span their declared range
# ---------------------------------------------------------------------------


class TestPartialSpanVias:
    """Blind/micro vias must NOT be flagged against layers outside the span."""

    def test_micro_via_does_not_reach_in2(self, tmp_path: Path):
        via = (
            "(via micro (at 100 100) (size 0.6) (drill 0.3)"
            ' (layers "F.Cu" "In1.Cu") (net 1 "SIG1") (uuid "via-1"))'
        )
        results = _check_clearances(_pcb_via_vs_segment("In2.Cu", 100.3, via_sexp=via), tmp_path)
        assert len(_segment_via_violations(results)) == 0, (
            "A micro via F.Cu->In1.Cu has no barrel copper on In2.Cu; "
            "flagging it would be a false positive."
        )

    def test_micro_via_does_not_reach_bottom(self, tmp_path: Path):
        via = (
            "(via micro (at 100 100) (size 0.6) (drill 0.3)"
            ' (layers "F.Cu" "In1.Cu") (net 1 "SIG1") (uuid "via-1"))'
        )
        results = _check_clearances(_pcb_via_vs_segment("B.Cu", 100.3, via_sexp=via), tmp_path)
        assert len(_segment_via_violations(results)) == 0

    def test_micro_via_fires_inside_span(self, tmp_path: Path):
        via = (
            "(via micro (at 100 100) (size 0.6) (drill 0.3)"
            ' (layers "F.Cu" "In1.Cu") (net 1 "SIG1") (uuid "via-1"))'
        )
        results = _check_clearances(_pcb_via_vs_segment("In1.Cu", 100.3, via_sexp=via), tmp_path)
        assert len(_segment_via_violations(results)) == 1

    def test_buried_via_fires_on_intermediate_layer(self, tmp_path: Path):
        """A buried In1->B.Cu via spans In2.Cu even though not listed."""
        via = (
            "(via buried (at 100 100) (size 0.6) (drill 0.3)"
            ' (layers "In1.Cu" "B.Cu") (net 1 "SIG1") (uuid "via-1"))'
        )
        results = _check_clearances(_pcb_via_vs_segment("In2.Cu", 100.3, via_sexp=via), tmp_path)
        assert len(_segment_via_violations(results)) == 1

    def test_buried_via_does_not_reach_front(self, tmp_path: Path):
        via = (
            "(via buried (at 100 100) (size 0.6) (drill 0.3)"
            ' (layers "In1.Cu" "B.Cu") (net 1 "SIG1") (uuid "via-1"))'
        )
        results = _check_clearances(_pcb_via_vs_segment("F.Cu", 100.3, via_sexp=via), tmp_path)
        assert len(_segment_via_violations(results)) == 0


# ---------------------------------------------------------------------------
# Tests: non-segment pair counts are unchanged
# ---------------------------------------------------------------------------


class TestNonSegmentPairCountsUnchanged:
    """Uniform via-via and pad-via pairs must not be duplicated on inner layers.

    Two overlapping cross-net through-vias on a 4-layer board were
    historically reported once per explicitly-declared layer (F.Cu +
    B.Cu = 2 reports).  Collecting barrels on spanned inner layers must
    NOT inflate that to 4 -- the pair's geometry is layer-independent
    and the endpoint-layer scans already cover it.
    """

    def test_via_via_overlap_reported_twice_not_four_times(self, tmp_path: Path):
        pcb = (
            _HEADER_4L + "  (via (at 100 100) (size 0.6) (drill 0.3)"
            ' (layers "F.Cu" "B.Cu") (net 1 "SIG1") (uuid "via-1"))\n'
            "  (via (at 100.5 100) (size 0.6) (drill 0.3)"
            ' (layers "F.Cu" "B.Cu") (net 2 "SIG2") (uuid "via-2"))\n'
            ")\n"
        )
        results = _check_clearances(pcb, tmp_path)
        viols = _via_via_violations(results)
        assert len(viols) == 2, (
            f"Expected the pre-#3487 count of 2 via_via reports (one per "
            f"declared endpoint layer), got {len(viols)}: "
            f"{[v.layer for v in viols]}"
        )
        assert sorted(v.layer for v in viols) == ["B.Cu", "F.Cu"]

    def test_uniform_padstack_keeps_endpoint_reports(self, tmp_path: Path):
        board = via_pair_board(11.15, THROUGH, outer=1.2, inner=1.2)
        viols = _via_via_violations(_check_clearances(board, tmp_path))
        assert sorted(v.layer for v in viols) == ["B.Cu", "F.Cu"]

    def test_blind_via_with_both_rings_kept_still_has_uniform_copper(self, tmp_path: Path):
        board = via_pair_board(11.1, BLIND + " " + KEEP_ENDS)
        viols = _via_via_violations(_check_clearances(board, tmp_path))
        assert [v.layer for v in viols] == ["F.Cu"]

    def test_size_outside_blind_span_does_not_duplicate_reports(self, tmp_path: Path):
        """The blind via is uniform on F.Cu and In1.Cu even though B.Cu differs."""
        blind = (
            BLIND + ' (padstack (mode front_inner_back) (layer "Inner" (size 1.2))'
            ' (layer "B.Cu" (size 0.6)))'
        )
        board = via_pair_board(11.15, blind)
        viols = _via_via_violations(_check_clearances(board, tmp_path))
        assert [v.layer for v in viols] == ["F.Cu"]


def test_custom_via_padstack_only_shorts_on_one_inner_layer(tmp_path: Path):
    """Two through vias clear at both endpoints. Only In2.Cu has wider copper."""
    board = (
        _HEADER_4L + '  (via (at 100 100) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu")'
        ' (padstack (mode custom) (layer "In2.Cu" (size 1.2)) (layer "B.Cu" (size 0.6)))'
        ' (net 1 "SIG1") (uuid "via-1"))\n'
        '  (via (at 101.15 100) (size 1.2) (drill 0.3) (layers "F.Cu" "B.Cu")'
        ' (net 2 "SIG2") (uuid "via-2"))\n'
        ")\n"
    )
    (violation,) = _via_via_violations(_check_clearances(board, tmp_path))
    assert violation.layer == "In2.Cu"
    assert violation.actual_value == pytest.approx(-0.05)


def test_omitted_inner_size_keeps_nominal_diameter(tmp_path: Path):
    """A custom stack shrinks In1.Cu only. In2.Cu still shorts."""
    # The inner override appears before the via's own (size 1.2).
    buried = BURIED + ' (padstack (mode custom) (layer "In1.Cu" (size 0.6)))'
    board = via_pair_board(11.15, buried)
    (violation,) = _via_via_violations(_check_clearances(board, tmp_path))
    assert violation.layer == "In2.Cu"
    assert violation.actual_value == pytest.approx(-0.05)


@pytest.mark.parametrize(
    ("extra", "layers"),
    [
        ("", []),
        (HV_TRACK, ["In1.Cu"]),
        (
            '(arc (start 6 10) (mid 8 9) (end 10 10) (width 0.2) (layer "In2.Cu") (net 1))',
            ["In2.Cu"],
        ),
        # A track ending on the nominal ring alone misses the bare barrel.
        (HV_TRACK.replace("start 10", "start 9.5"), []),
        # A neighbouring same-net plated pad overlaps the via land.
        (
            '(footprint "test:TH" (layer "F.Cu") (at 9.3 10)'
            ' (pad "1" thru_hole circle (at 0 0) (size 0.6 0.6) (drill 0.3)'
            ' (layers "*.Cu") (net 1 "HV")))',
            ["In1.Cu", "In2.Cu"],
        ),
    ],
    ids=["removed", "track", "arc", "track-misses-barrel", "plated-pad"],
)
def test_unused_via_rings_follow_layer_connections(tmp_path: Path, extra, layers):
    board = via_pair_board(11.1, hv_options=KEEP_ENDS, extra=extra)
    viols = _via_via_violations(_check_clearances(board, tmp_path))
    assert sorted(v.layer for v in viols) == layers
    assert all(v.actual_value == pytest.approx(-0.1) for v in viols)


BOTH = ["In1.Cu", "In2.Cu"]
PAD_TRACK = '(segment (start 9.2 10) (end 6 10) (width 0.2) (layer "In1.Cu") (net 1))'


@pytest.mark.parametrize(
    ("hv_options", "extra", "layers"),
    [
        (KEEP_ENDS, WIDE_BACK_PAD, BOTH),
        (KEEP_ENDS, plated_pad(8.95, KEEP_ENDS + pad_stack(0.6, 1.2)), BOTH),
        (KEEP_ENDS, plated_pad(8.95, REMOVE + pad_stack(0.6, 1.2)), []),
        # The wide inner land reaches the bare via barrel, unless it is removed.
        (KEEP_ENDS, plated_pad(8.5, pad_stack(2.8, 0.6)), BOTH),
        (KEEP_ENDS, plated_pad(8.5, KEEP_ENDS + pad_stack(2.8, 0.6)), []),
        (KEEP_ENDS, REMOVED_PAD, []),
        (KEEP_ENDS, plated_pad(9.2, KEEP_ENDS), BOTH),
        # The last flag decides.
        (KEEP_ENDS, plated_pad(9.2, "(keep_end_layers yes) (remove_unused_layers no)"), BOTH),
        (KEEP_ENDS, plated_pad(9.2, "(remove_unused_layers no) (keep_end_layers no)"), []),
        # A barrel or slot can reach the via land without the pad's own land.
        (KEEP_ENDS, plated_pad(9.3, REMOVE), BOTH),
        (KEEP_ENDS, plated_pad(9, REMOVE, size="1 0.6", drill="oval 0.9 0.3"), BOTH),
        (KEEP_ENDS, plated_pad(9, REMOVE, size="1 0.6", drill="oval 0.3 0.5"), []),
        # A land kept only for its own track or zone does not hold the via's ring.
        (REMOVE, plated_pad(9.2, REMOVE, size="1.6 1.6") + PAD_TRACK, []),
        (
            REMOVE,
            f"({THROUGH} (at 9.2 10) (size 1.6) (drill 0.3) {REMOVE}"
            ' (zone_layer_connections "In1.Cu") (net 1))',
            [],
        ),
        # The barrel conducts on layers the pad does not list. NPTH never does.
        (KEEP_ENDS, plated_pad(8.95, size="1.2 1.2", layers="F.Cu"), BOTH),
        (
            KEEP_ENDS,
            plated_pad(8.95, size="1.2 1.2").replace("thru_hole", "np_thru_hole"),
            [],
        ),
        # An unmodelled land may not silently drop the ring.
        (
            KEEP_ENDS,
            plated_pad(8.95, pad_stack(0.6, 1.2, "(chamfer_ratio 0.2) (chamfer top_left)")),
            BOTH,
        ),
    ],
    ids=[
        "wide-back",
        "wide-back-keeps-ends",
        "wide-back-removed",
        "wide-inner",
        "wide-inner-removed",
        "removed",
        "ends-kept",
        "last-flag-keeps",
        "last-flag-removes",
        "barrel",
        "slot-reaches",
        "slot-misses",
        "pad-land-kept-by-track",
        "via-land-kept-by-zone",
        "front-only-layers",
        "npth",
        "unmodelled-land",
    ],
)
def test_ring_follows_each_neighbours_copper_on_the_contact_layer(
    tmp_path: Path, hv_options, extra, layers
):
    """Expected layers are the HV lands KiCad 10.0.6 plots for these boards."""
    board = via_pair_board(11.1, hv_options=hv_options, extra=extra)
    viols = _via_via_violations(_check_clearances(board, tmp_path))
    assert sorted(v.layer for v in viols) == layers
    assert all(v.actual_value == pytest.approx(-0.1) for v in viols)


def test_custom_pad_primitives_cannot_silently_drop_a_ring(tmp_path: Path):
    """A padstack entry with primitives is bounded, not measured by its anchor."""
    stack = pad_stack(
        0.6,
        0.6,
        "(primitives (gr_circle (center 0.3 0) (end 0.6 0) (width 0) (fill yes)))",
    )
    board = via_pair_board(11.1, hv_options=KEEP_ENDS, extra=plated_pad(8.95, stack))
    viols = _via_via_violations(_check_clearances(board, tmp_path))
    assert sorted(v.layer for v in viols) == BOTH


def test_removed_ring_leaves_the_barrel_on_both_inner_layers(tmp_path: Path):
    board = via_pair_board(10.7, hv_options=KEEP_ENDS)
    viols = _via_via_violations(_check_clearances(board, tmp_path))
    assert sorted(v.layer for v in viols) == ["In1.Cu", "In2.Cu"]
    # 0.70 mm centre distance minus the 0.15 mm barrel and 0.60 mm land radii.
    assert all(v.actual_value == pytest.approx(-0.05) for v in viols)


@pytest.mark.parametrize(
    ("neighbor", "layers"),
    [(THROUGH, ["In1.Cu", "In2.Cu"]), (BLIND, ["In1.Cu"]), (BURIED, [])],
)
def test_plated_contact_requires_overlap_on_a_shared_layer(tmp_path: Path, neighbor, layers):
    # Only the kept outer lands reach the same-net via at x=9.3. A
    # contact there retains inner rings on the layers both vias span.
    extra = f"({neighbor} (at 9.3 10) (size 0.6) (drill 0.3) (net 1))"
    board = via_pair_board(10.9, inner=0.7, hv_options=KEEP_ENDS, extra=extra)
    viols = _via_via_violations(_check_clearances(board, tmp_path))
    assert sorted(v.layer for v in viols) == layers
    assert all(v.actual_value == pytest.approx(-0.05) for v in viols)


@pytest.mark.parametrize(
    ("options", "layers"),
    [
        (KEEP_ENDS, ["B.Cu", "F.Cu"]),
        ("(remove_unused_layers yes) (keep_end_layers no)", []),
        ('(remove_unused_layers yes) (zone_layer_connections "In2.Cu")', ["In2.Cu"]),
        ("(remove_unused_layers no)", ["B.Cu", "F.Cu"]),
    ],
)
def test_unused_rings_respect_end_and_zone_settings(tmp_path: Path, options, layers):
    board = via_pair_board(11.1, THROUGH, hv_options=options)
    viols = _via_via_violations(_check_clearances(board, tmp_path))
    assert sorted(v.layer for v in viols) == layers


# ---------------------------------------------------------------------------
# Tests: via pairs whose spans overlap without a common endpoint (#12203)
# ---------------------------------------------------------------------------


def _pcb_through_vs_partial_via(span: tuple[str, str], net: int = 2) -> str:
    """A net-1 through via with an overlapping ``net`` buried via on ``span``."""
    return (
        _HEADER_4L + "  (via (at 100 100) (size 0.6) (drill 0.3)"
        ' (layers "F.Cu" "B.Cu") (net 1 "SIG1") (uuid "via-1"))\n'
        "  (via buried (at 100.5 100) (size 0.6) (drill 0.3)"
        f' (layers "{span[0]}" "{span[1]}") (net {net} "SIG{net}") (uuid "via-2"))\n'
        ")\n"
    )


class TestViaPairsWithoutCommonEndpoint:
    """Overlapping spans are judged even when no endpoint layer is shared."""

    def test_through_vs_buried_fires_at_both_ends_of_the_overlap(self, tmp_path: Path):
        results = _check_clearances(_pcb_through_vs_partial_via(("In1.Cu", "In2.Cu")), tmp_path)
        viols = _via_via_violations(results)
        assert sorted(v.layer for v in viols) == ["In1.Cu", "In2.Cu"]
        assert all(v.actual_value < 0 for v in viols)

    def test_same_net_pair_not_flagged(self, tmp_path: Path):
        pcb = _pcb_through_vs_partial_via(("In1.Cu", "In2.Cu"), net=1)
        assert _via_via_violations(_check_clearances(pcb, tmp_path)) == []

    def test_every_pair_of_spans_on_six_layers(self, tmp_path: Path):
        """Flagged exactly when copper is shared, at the documented layers."""
        from kicad_tools.schema.pcb import PCB
        from kicad_tools.validate.rules.clearance import ClearanceRule

        order = ["F.Cu", "In1.Cu", "In2.Cu", "In3.Cu", "In4.Cu", "B.Cu"]
        path = tmp_path / "test.kicad_pcb"
        path.write_text(_pcb_through_vs_partial_via(("In1.Cu", "In2.Cu")))
        pcb = PCB.load(path)
        first, second = pcb.vias
        rule = ClearanceRule()

        spans = [(a, b) for a, b in product(order, repeat=2) if a != b]
        for span1, span2 in product(spans, repeat=2):
            first.layers, second.layers = list(span1), list(span2)
            reported = {name for name in order if rule._check_layer(pcb, name, 0.1)}

            common = set(span1) & set(span2)
            lo1, hi1 = sorted(map(order.index, span1))
            lo2, hi2 = sorted(map(order.index, span2))
            lo, hi = max(lo1, lo2), min(hi1, hi2)
            if common:
                expected = common  # unchanged from before #12203
            elif lo <= hi:
                expected = {order[lo], order[hi]}
            else:
                expected = set()
            assert reported == expected, (span1, span2)

    def test_pad_via_pair_still_reported_on_via_endpoints_only(self, tmp_path: Path):
        pcb = (
            _HEADER_4L + '  (footprint "test:TH" (layer "F.Cu") (at 100 100)\n'
            '    (property "Reference" "J1" (at 0 0 0) (layer "F.SilkS"))\n'
            '    (pad "1" thru_hole circle (at 0 0) (size 0.6 0.6) (drill 0.3)'
            ' (layers "*.Cu") (net 1 "SIG1")))\n'
            "  (via buried (at 100.5 100) (size 0.6) (drill 0.3)"
            ' (layers "In1.Cu" "B.Cu") (net 2 "SIG2") (uuid "via-2"))\n'
            ")\n"
        )
        results = _check_clearances(pcb, tmp_path)
        viols = [v for v in results.violations if v.rule_id == "clearance_pad_via"]
        assert sorted(v.layer for v in viols) == ["B.Cu", "In1.Cu"]


# ---------------------------------------------------------------------------
# Tests: sub-DRC_TOLERANCE marginal clearance class (#3913)
# ---------------------------------------------------------------------------


class TestMarginalClearanceEpsilon:
    """The guard band catches the marginal clearance class (floor − 1.6 um).

    Issue #3913: ``DRC_TOLERANCE`` was 0.005 mm (5 um), creating a dead
    band that silently PASSED any clearance shortfall within 5 um of the
    floor.  The entire marginal class this masked is ~1.6 um wide (an
    actual clearance of 0.0999 mm against the 4-layer JLCPCB floor of
    0.1016 mm).  The clearance band has been sub-marginal ever since:
    1e-4 mm (0.1 um) after #3913, and 5e-4 mm (0.5 um) since #9619
    (KiCad's probed acceptance band, ``KICAD_CLEARANCE_BAND_MM`` applied
    by ``drc_clear``) -- still half the ~1.6 um class, so it fails
    while genuine float rounding (~1e-9 mm) stays suppressed.

    Geometry: net-1 through-via (radius 0.3) at (100, 100) vs a net-2
    vertical segment (half-width 0.1) on In1.Cu.  Edge-to-edge clearance
    is ``|seg_x - 100| - 0.4``.  The 4-layer JLCPCB floor is 0.1016 mm.
    """

    def test_marginal_shortfall_below_old_dead_band_now_fires(self, tmp_path: Path):
        # clearance = 0.4999 - 0.4 = 0.0999 mm -> 1.7 um below the 0.1016
        # floor.  The old 5 um dead band passed this; the sub-marginal
        # band (0.5 um since #9619) must flag it.
        pcb = _pcb_via_vs_segment("In1.Cu", seg_x=100.4999)
        results = _check_clearances(pcb, tmp_path)
        viols = _segment_via_violations(results)
        assert len(viols) >= 1, (
            "A 0.0999 mm clearance vs a 0.1016 mm floor (1.7 um short) must "
            "be flagged while DRC_TOLERANCE stays below the ~1.6 um marginal "
            "class; the old 0.005 mm dead band silently passed it (issue "
            "#3913)."
        )
        v = viols[0]
        assert v.actual_value is not None and v.actual_value < 0.1016

    def test_dead_band_would_have_masked_this(self, tmp_path: Path):
        """Document that the OLD 0.005 mm band would have passed this case.

        Guards against a future regression that widens the clearance band
        back toward the manufacturing-scale value: the fixture's 0.0999 mm
        clearance is inside the retired 5 um dead band (0.0999 + 0.005 =
        0.1049 >= 0.1016) but outside the current 0.5 um clearance band
        (0.0999 + 0.0005 = 0.1004 < 0.1016), so the assertion below only
        holds while the band stays well under the ~1.6 um marginal class.
        """
        from kicad_tools.validate.rules.base import KICAD_CLEARANCE_BAND_MM

        actual = 0.0999
        floor = 0.1016
        # New band flags it; the retired 5 um band would not have.
        assert actual + KICAD_CLEARANCE_BAND_MM < floor, (
            f"KICAD_CLEARANCE_BAND_MM={KICAD_CLEARANCE_BAND_MM} mm no longer "
            f"catches the 0.0999-vs-0.1016 marginal class; it must stay well "
            f"below the ~1.6 um marginal-violation width (issue #3913)."
        )
        assert actual + 0.005 >= floor  # the old dead band's masking behavior

    def test_clean_clearance_above_floor_still_passes(self, tmp_path: Path):
        # clearance = 0.6 - 0.4 = 0.2 mm, comfortably above 0.1016: no
        # violation (guards against the tightened band over-reporting).
        pcb = _pcb_via_vs_segment("In1.Cu", seg_x=100.6)
        results = _check_clearances(pcb, tmp_path)
        viols = _segment_via_violations(results)
        assert len(viols) == 0, (
            f"A 0.2 mm clearance is well above the 0.1016 mm floor and must "
            f"NOT be flagged, got {len(viols)} violation(s)."
        )
