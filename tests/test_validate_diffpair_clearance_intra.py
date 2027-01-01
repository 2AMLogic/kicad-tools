"""Tests for the differential-pair within-pair clearance DRC rule.

Mirrors the stub-PCB pattern from tests/test_validate_single_pad_net.py.
Covers:

- The structural-correctness no-fire case (within-pair separation tighter
  than the manufacturer's inter-pair clearance but >= intra threshold).
- The fire case (within-pair separation < intra threshold).
- Cross-rule no-fire: ClearanceRule must NOT fire on the same edge that
  DiffPairClearanceIntraRule is OK with (the double-violation guard).
- Single-ended exclusion (USB_CC1/USB_CC2): not detected as a pair, so
  the new rule does NOT fire.
- Pads-out-of-scope: a segment-vs-pad gap below intra threshold does not
  fire (the new rule is segment-segment only).
- The to_dict() round-trip trap test that catches the fuzzy-fallback
  miscategorization (Issue #2521 / #2560 critical risk).
- Per-pair threshold lookup (different pairs may carry different
  intra_pair_clearance values).
- Empty-PCB / no-segment edge cases.
- Only the segments of a detected pair are compared, with the findings, their
  order and the measured segment pairs of the all-pairs scan (Issue #12064).
"""

from __future__ import annotations

import itertools
from collections.abc import Sequence
from dataclasses import dataclass, field
from types import SimpleNamespace

import pytest

import kicad_tools.validate.rules.diffpair_clearance_intra as rule_module
from kicad_tools.manufacturers import DesignRules
from kicad_tools.validate.rules.base import drc_clear
from kicad_tools.validate.rules.clearance import (
    ClearanceRule,
    CopperElement,
    _segment_segment_clearance,
)
from kicad_tools.validate.rules.diffpair_clearance_intra import (
    DiffPairClearanceIntraRule,
)

# ---------------------------------------------------------------------------
# Stubs
# ---------------------------------------------------------------------------


@dataclass
class _StubLayer:
    name: str
    type: str = "signal"


@dataclass
class _StubNet:
    number: int
    name: str


@dataclass
class _StubSegment:
    start: tuple[float, float]
    end: tuple[float, float]
    width: float = 0.2
    layer: str = "F.Cu"
    net_number: int = 0
    net_name: str = ""
    uuid: str = ""


@dataclass
class _StubPad:
    number: str
    net_number: int = 0
    net_name: str = ""
    position: tuple[float, float] = (0.0, 0.0)
    size: tuple[float, float] = (1.0, 1.0)
    layers: list[str] = field(default_factory=lambda: ["F.Cu"])
    type: str = "smd"
    shape: str = "rect"
    drill: float = 0.0


@dataclass
class _StubFootprint:
    reference: str = "U1"
    name: str = ""
    position: tuple[float, float] = (0.0, 0.0)
    rotation: float = 0.0
    pads: list[_StubPad] = field(default_factory=list)


@dataclass
class _StubPCB:
    """Minimal PCB stub implementing the subset used by the rule."""

    _nets: dict[int, _StubNet] = field(default_factory=dict)
    _segments: list[_StubSegment] = field(default_factory=list)
    _vias: list[object] = field(default_factory=list)
    _footprints: list[_StubFootprint] = field(default_factory=list)
    _layers: list[_StubLayer] = field(default_factory=lambda: [_StubLayer("F.Cu")])

    @property
    def nets(self) -> dict[int, _StubNet]:
        return self._nets

    @property
    def copper_layers(self) -> list[_StubLayer]:
        return self._layers

    @property
    def vias(self) -> list[object]:
        return self._vias

    @property
    def footprints(self) -> list[_StubFootprint]:
        return self._footprints

    def segments_on_layer(self, layer: str):
        for seg in self._segments:
            if seg.layer == layer:
                yield seg

    def arcs_on_layer(self, layer: str):
        return iter([])


def _design_rules(min_clearance_mm: float = 0.127) -> DesignRules:
    """Build a real DesignRules with a configurable inter-pair clearance.

    Default 0.127 mm matches the JLCPCB 4-layer min for the regression
    scenarios in the issue's test plan.
    """
    return DesignRules(
        min_trace_width_mm=0.1,
        min_clearance_mm=min_clearance_mm,
        min_via_drill_mm=0.3,
        min_via_diameter_mm=0.6,
        min_annular_ring_mm=0.075,
    )


def _parallel_segments(
    *,
    net_a: int,
    name_a: str,
    net_b: int,
    name_b: str,
    gap_mm: float,
    width_mm: float = 0.2,
) -> list[_StubSegment]:
    """Build two parallel horizontal segments with the requested edge gap.

    Both segments are 2 mm long along the X axis, centered at y=0 and
    y=(width_mm + gap_mm), so the edge-to-edge separation is exactly
    ``gap_mm``.
    """
    y_b = (width_mm / 2) + gap_mm + (width_mm / 2)
    return [
        _StubSegment(
            start=(0.0, 0.0),
            end=(2.0, 0.0),
            width=width_mm,
            net_number=net_a,
            net_name=name_a,
            uuid=f"seg-{name_a}",
        ),
        _StubSegment(
            start=(0.0, y_b),
            end=(2.0, y_b),
            width=width_mm,
            net_number=net_b,
            net_name=name_b,
            uuid=f"seg-{name_b}",
        ),
    ]


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestDiffPairClearanceIntraRule:
    """Tests for DiffPairClearanceIntraRule.check()."""

    def test_no_diffpair_no_violation(self):
        """Two unrelated signal nets -- diff-pair detection returns empty."""
        pcb = _StubPCB(
            _nets={
                0: _StubNet(0, ""),
                1: _StubNet(1, "DATA"),
                2: _StubNet(2, "CLK"),
            },
            _segments=_parallel_segments(
                net_a=1, name_a="DATA", net_b=2, name_b="CLK", gap_mm=0.05
            ),
        )
        rule = DiffPairClearanceIntraRule(intra_pair_clearance_map={(1, 2): 0.075})
        results = rule.check(pcb, _design_rules())
        # Even though the explicit map names them, suffix detection does
        # not see them as a pair, so the rule must not fire.
        assert len(results.violations) == 0

    def test_diffpair_within_intra_threshold(self):
        """Within-pair gap >= intra_pair_clearance: NO violation.

        This is the structural correctness case: the gap is tighter than
        the manufacturer's ``min_clearance_mm`` (0.127 mm), but >= the
        diff-pair's ``intra_pair_clearance`` (0.075 mm).  Allowed.
        """
        pcb = _StubPCB(
            _nets={
                0: _StubNet(0, ""),
                3: _StubNet(3, "USB_D+"),
                4: _StubNet(4, "USB_D-"),
            },
            _segments=_parallel_segments(
                net_a=3, name_a="USB_D+", net_b=4, name_b="USB_D-", gap_mm=0.090
            ),
        )
        rule = DiffPairClearanceIntraRule(intra_pair_clearance_map={(3, 4): 0.075})
        results = rule.check(pcb, _design_rules(min_clearance_mm=0.127))
        assert len(results.violations) == 0

    def test_diffpair_below_intra_threshold(self):
        """Within-pair gap < intra_pair_clearance: ONE violation."""
        pcb = _StubPCB(
            _nets={
                0: _StubNet(0, ""),
                3: _StubNet(3, "USB_D+"),
                4: _StubNet(4, "USB_D-"),
            },
            _segments=_parallel_segments(
                net_a=3, name_a="USB_D+", net_b=4, name_b="USB_D-", gap_mm=0.060
            ),
        )
        rule = DiffPairClearanceIntraRule(intra_pair_clearance_map={(3, 4): 0.075})
        results = rule.check(pcb, _design_rules())
        assert len(results.violations) == 1

        v = results.violations[0]
        assert v.rule_id == "diffpair_clearance_intra"
        assert v.severity == "error"
        # Both nets in the violation.
        assert "USB_D+" in v.nets
        assert "USB_D-" in v.nets
        # Both nets in the message.
        assert "USB_D+" in v.message
        assert "USB_D-" in v.message
        # Gap and threshold present in the message.
        assert "0.060" in v.message or "0.06" in v.message
        assert "0.075" in v.message
        # Numeric fields populated.
        assert v.required_value == 0.075
        assert v.actual_value is not None
        assert abs(v.actual_value - 0.060) < 1e-3

    def test_clearance_rule_skips_same_pair(self):
        """Cross-rule: ClearanceRule must NOT fire on a same-pair edge.

        Without the same-pair skip in ClearanceRule._check_layer the user
        would see a clearance_segment_segment violation AND the new rule
        either fires or stays silent depending on the threshold -- which
        defeats the whole point of the diff-pair rule.

        Setup: gap = 0.090, inter-pair clearance = 0.127 -> would normally
        fire ClearanceRule.  But the two segments are USB_D+/USB_D-, a
        suffix-detected diff pair, so the skip kicks in.
        """
        pcb = _StubPCB(
            _nets={
                0: _StubNet(0, ""),
                3: _StubNet(3, "USB_D+"),
                4: _StubNet(4, "USB_D-"),
            },
            _segments=_parallel_segments(
                net_a=3, name_a="USB_D+", net_b=4, name_b="USB_D-", gap_mm=0.090
            ),
        )
        # Both rules see a 0.090 mm gap with min_clearance_mm = 0.127.
        rules = _design_rules(min_clearance_mm=0.127)

        # New rule: gap 0.090 >= intra threshold 0.075 -> no violation.
        diff_rule = DiffPairClearanceIntraRule(intra_pair_clearance_map={(3, 4): 0.075})
        diff_results = diff_rule.check(pcb, rules)
        assert len(diff_results.violations) == 0

        # Existing clearance rule: would normally fire (0.090 < 0.127),
        # but the same-pair skip suppresses it.
        clearance_rule = ClearanceRule()
        clearance_results = clearance_rule.check(pcb, rules)
        assert len(clearance_results.violations) == 0, (
            "ClearanceRule should skip same-pair segment edges when both "
            "segments are halves of a detected diff pair."
        )

    def test_single_ended_pair_excluded(self):
        """USB_CC1 / USB_CC2 are NOT a diff pair (per #2558 refusal list)."""
        pcb = _StubPCB(
            _nets={
                0: _StubNet(0, ""),
                5: _StubNet(5, "USB_CC1"),
                6: _StubNet(6, "USB_CC2"),
            },
            _segments=_parallel_segments(
                net_a=5, name_a="USB_CC1", net_b=6, name_b="USB_CC2", gap_mm=0.060
            ),
        )
        # Even with an explicit intra map entry, suffix detection refuses
        # CC1/CC2 -- they're not in the diff-pair set.
        rule = DiffPairClearanceIntraRule(intra_pair_clearance_map={(5, 6): 0.075})
        results = rule.check(pcb, _design_rules())
        assert len(results.violations) == 0

    def test_segment_vs_pad_out_of_scope(self):
        """Segment-vs-pad edges are out of scope -- the new rule is segments-only."""
        pcb = _StubPCB(
            _nets={
                0: _StubNet(0, ""),
                3: _StubNet(3, "USB_D+"),
                4: _StubNet(4, "USB_D-"),
            },
            _segments=[
                _StubSegment(
                    start=(0.0, 0.0),
                    end=(2.0, 0.0),
                    width=0.2,
                    net_number=3,
                    net_name="USB_D+",
                    uuid="seg-usbdp",
                ),
            ],
            _footprints=[
                _StubFootprint(
                    reference="J1",
                    pads=[
                        _StubPad(
                            number="1",
                            net_number=4,
                            net_name="USB_D-",
                            position=(1.0, 0.16),
                            size=(0.8, 0.2),
                            layers=["F.Cu"],
                        ),
                    ],
                ),
            ],
        )
        rule = DiffPairClearanceIntraRule(
            intra_pair_clearance_map={(3, 4): 0.5}  # Aggressive, would fire if scoped wide.
        )
        results = rule.check(pcb, _design_rules())
        # No violation -- pads are intentionally not iterated.
        assert len(results.violations) == 0

    def test_to_dict_resolves_violation_type(self):
        """The fuzzy-fallback miscategorization trap (Issue #2521 / #2560).

        ``"diffpair_clearance_intra"`` contains the substring
        ``"clearance"``.  Without the alias entry in
        ``drc/violation.py::ViolationType._ALIASES`` the keyword fuzzy
        fallback would silently match generic ``CLEARANCE`` -- not
        ``UNKNOWN`` like the single-pad-net case.  This test asserts the
        EXACT type string round-trips, which is the only defense.
        """
        pcb = _StubPCB(
            _nets={
                0: _StubNet(0, ""),
                3: _StubNet(3, "USB_D+"),
                4: _StubNet(4, "USB_D-"),
            },
            _segments=_parallel_segments(
                net_a=3, name_a="USB_D+", net_b=4, name_b="USB_D-", gap_mm=0.060
            ),
        )
        rule = DiffPairClearanceIntraRule(intra_pair_clearance_map={(3, 4): 0.075})
        results = rule.check(pcb, _design_rules())
        assert len(results.violations) == 1

        d = results.violations[0].to_dict()
        assert d["rule_id"] == "diffpair_clearance_intra"
        # The trap: substring "clearance" would match the fuzzy fallback
        # and resolve to "clearance" without the alias entry.  The test
        # asserts the EXACT new type string.
        assert d["type"] == "diffpair_clearance_intra", (
            "type field must round-trip to 'diffpair_clearance_intra' "
            "(alias entry in drc/violation.py is missing or wrong)"
        )
        assert d["severity"] == "error"

    def test_per_pair_threshold(self):
        """Two diff pairs on the same board, each with its own threshold.

        Pair A (USB_D+/USB_D-) at 0.090 mm with intra=0.075 -> NO fire.
        Pair B (HDMI_TX0_P/HDMI_TX0_N) at 0.090 mm with intra=0.100 -> FIRE.
        """
        pcb = _StubPCB(
            _nets={
                0: _StubNet(0, ""),
                10: _StubNet(10, "USB_D+"),
                11: _StubNet(11, "USB_D-"),
                12: _StubNet(12, "HDMI_TX0_P"),
                13: _StubNet(13, "HDMI_TX0_N"),
            },
            _segments=[
                # Pair A at y=0 / y=0.290 (gap 0.090, width 0.2 each)
                *_parallel_segments(
                    net_a=10, name_a="USB_D+", net_b=11, name_b="USB_D-", gap_mm=0.090
                ),
                # Pair B at y=10 / y=10.290 (offset by +10 in Y to keep
                # the two pairs spatially separate)
                _StubSegment(
                    start=(0.0, 10.0),
                    end=(2.0, 10.0),
                    width=0.2,
                    net_number=12,
                    net_name="HDMI_TX0_P",
                    uuid="seg-hdmip",
                ),
                _StubSegment(
                    start=(0.0, 10.290),
                    end=(2.0, 10.290),
                    width=0.2,
                    net_number=13,
                    net_name="HDMI_TX0_N",
                    uuid="seg-hdmin",
                ),
            ],
        )
        rule = DiffPairClearanceIntraRule(
            intra_pair_clearance_map={
                (10, 11): 0.075,  # USB: pair A passes
                (12, 13): 0.100,  # HDMI: pair B fails
            }
        )
        results = rule.check(pcb, _design_rules())
        assert len(results.violations) == 1
        v = results.violations[0]
        # Only the HDMI pair fires.
        assert "HDMI_TX0_P" in v.nets
        assert "HDMI_TX0_N" in v.nets
        assert "USB_D+" not in v.nets
        assert "USB_D-" not in v.nets

    def test_rules_checked_count(self):
        """rules_checked increments per layer (matches ClearanceRule)."""
        pcb = _StubPCB(
            _nets={
                0: _StubNet(0, ""),
                3: _StubNet(3, "USB_D+"),
                4: _StubNet(4, "USB_D-"),
            },
            _segments=[],
            _layers=[_StubLayer("F.Cu"), _StubLayer("B.Cu")],
        )
        rule = DiffPairClearanceIntraRule()
        results = rule.check(pcb, _design_rules())
        assert results.rules_checked == 2

    def test_passes_with_no_segments(self):
        """Empty PCB -> zero violations and no crashes."""
        pcb = _StubPCB(_nets={0: _StubNet(0, "")})
        rule = DiffPairClearanceIntraRule()
        results = rule.check(pcb, _design_rules())
        assert len(results.violations) == 0
        assert results.rules_checked == 1


# ---------------------------------------------------------------------------
# Issue #4178: diff-pair clearance-skip false-exemption regression.
#
# ClearanceRule._build_diff_pair_set() previously exempted ANY suffix-inferred
# +/- pair from same-layer segment-segment clearance checking.  That silently
# skipped genuine short detection between current-sense Kelvin pairs
# (ISENSE_A+/ISENSE_A-) -- +/- named but NOT differential signals -- while
# kicad-cli, which has no such heuristic, would flag them.  The fix requires
# CORROBORATING evidence (geometric coupling or an explicit declaration)
# before exempting a pair, so a Kelvin pair with a real same-layer short is
# now flagged while a genuinely coupled diff pair stays exempt.
# ---------------------------------------------------------------------------


def _crossing_segments(
    *,
    net_a: int,
    name_a: str,
    net_b: int,
    name_b: str,
    width_mm: float = 0.2,
) -> list[_StubSegment]:
    """Two DIFFERENT-net segments that physically cross (a genuine short).

    The two segments intersect near (1, 1) at ~90 degrees, so they are NOT
    parallel and NOT coupled -- the pattern of a real ``tracks_crossing``
    short between two nets that route to separate destinations (a Kelvin
    sense pair), the opposite of an intentionally-coupled diff pair.
    """
    return [
        _StubSegment(
            start=(0.0, 0.0),
            end=(2.0, 2.0),
            width=width_mm,
            net_number=net_a,
            net_name=name_a,
            uuid=f"seg-{name_a}",
        ),
        _StubSegment(
            start=(0.0, 2.0),
            end=(2.0, 0.0),
            width=width_mm,
            net_number=net_b,
            net_name=name_b,
            uuid=f"seg-{name_b}",
        ),
    ]


class TestClearanceRuleDiffPairFalseExemption:
    """ClearanceRule must NOT exempt suffix-only +/- pairs (Issue #4178)."""

    def test_kelvin_sense_pair_short_is_flagged(self):
        """A crossing ISENSE_A+/ISENSE_A- short is a real short, not exempt.

        The two segments cross (clearance 0) and are NOT geometrically
        coupled, so the suffix-only diff-pair inference must not exempt
        them from ClearanceRule -- the short is flagged.
        """
        pcb = _StubPCB(
            _nets={
                0: _StubNet(0, ""),
                19: _StubNet(19, "/ISENSE_A+"),
                20: _StubNet(20, "/ISENSE_A-"),
            },
            _segments=_crossing_segments(
                net_a=19, name_a="/ISENSE_A+", net_b=20, name_b="/ISENSE_A-"
            ),
        )
        clearance_rule = ClearanceRule()
        results = clearance_rule.check(pcb, _design_rules(min_clearance_mm=0.127))
        assert len(results.violations) >= 1, (
            "A crossing Kelvin-sense (ISENSE_A+/ISENSE_A-) short must be "
            "flagged -- suffix-only +/- naming is not sufficient to exempt "
            "it from the generic clearance rule (Issue #4178)."
        )
        v = results.violations[0]
        assert v.rule_id.startswith("clearance")
        assert "/ISENSE_A+" in v.nets
        assert "/ISENSE_A-" in v.nets

    def test_kelvin_sense_pair_close_parallel_short_is_flagged(self):
        """A short parallel Kelvin run below the coupling-length floor fires.

        Two ISENSE segments that briefly parallel at a tight gap (0.05 mm)
        but only for 0.5 mm -- below the 1.0 mm coupling-length floor -- are
        NOT a coupled diff pair, so the sub-clearance gap is flagged.
        """
        pcb = _StubPCB(
            _nets={
                0: _StubNet(0, ""),
                21: _StubNet(21, "/ISENSE_B+"),
                22: _StubNet(22, "/ISENSE_B-"),
            },
            _segments=[
                _StubSegment(
                    start=(0.0, 0.0),
                    end=(0.5, 0.0),  # only 0.5 mm long -> below 1.0 mm floor
                    width=0.2,
                    net_number=21,
                    net_name="/ISENSE_B+",
                    uuid="seg-isb-p",
                ),
                _StubSegment(
                    start=(0.0, 0.25),  # gap = 0.05 mm (< 0.127 inter-clearance)
                    end=(0.5, 0.25),
                    width=0.2,
                    net_number=22,
                    net_name="/ISENSE_B-",
                    uuid="seg-isb-n",
                ),
            ],
        )
        clearance_rule = ClearanceRule()
        results = clearance_rule.check(pcb, _design_rules(min_clearance_mm=0.127))
        assert len(results.violations) >= 1, (
            "A short (below coupling-length floor) parallel Kelvin run at a "
            "sub-clearance gap must be flagged -- it is not a coupled diff "
            "pair (Issue #4178)."
        )

    def test_real_coupled_diffpair_stays_exempt(self):
        """A genuinely coupled USB_D+/USB_D- run remains exempt (no regression).

        The two segments run parallel and closely spaced for 2 mm (well
        above the coupling-length floor), so ClearanceRule still skips the
        same-pair edge and delegates to DiffPairClearanceIntraRule -- no
        false positive introduced for real differential pairs.
        """
        pcb = _StubPCB(
            _nets={
                0: _StubNet(0, ""),
                3: _StubNet(3, "USB_D+"),
                4: _StubNet(4, "USB_D-"),
            },
            _segments=_parallel_segments(
                net_a=3, name_a="USB_D+", net_b=4, name_b="USB_D-", gap_mm=0.090
            ),
        )
        clearance_rule = ClearanceRule()
        results = clearance_rule.check(pcb, _design_rules(min_clearance_mm=0.127))
        assert len(results.violations) == 0, (
            "A genuinely coupled diff pair (USB_D+/USB_D- parallel, tightly "
            "coupled) must stay exempt from the generic clearance rule "
            "(delegated to DiffPairClearanceIntraRule) -- Issue #4178 must "
            "not introduce a false positive for real diff pairs."
        )

    def test_declared_pair_stays_exempt_even_without_coupling(self):
        """An explicitly-declared pair is exempt even if not coupled geometry.

        When a pair is corroborated by an explicit declaration (net-class /
        router diffpair engagement, passed as ``declared_pairs``), it is
        exempt regardless of geometric coupling -- the declaration is
        itself the corroborating evidence.
        """
        from kicad_tools.validate.rules.clearance import _build_diff_pair_set

        pcb = _StubPCB(
            _nets={
                0: _StubNet(0, ""),
                7: _StubNet(7, "CLK_POS"),
                8: _StubNet(8, "CLK_NEG"),
            },
            # Crossing (uncoupled) geometry -- would NOT be corroborated by
            # coupling alone.
            _segments=_crossing_segments(net_a=7, name_a="CLK_POS", net_b=8, name_b="CLK_NEG"),
        )
        # Without a declaration and without coupling: NOT exempt.
        auto = _build_diff_pair_set(pcb)
        assert (7, 8) not in auto

        # With an explicit declaration: exempt.
        declared = _build_diff_pair_set(pcb, declared_pairs={(7, 8)})
        assert (7, 8) in declared


# ---------------------------------------------------------------------------
# DRCChecker wiring: floored pair gap (Issue #6575)
# ---------------------------------------------------------------------------


def _x_pair_pcb(gap_mm: float) -> _StubPCB:
    return _StubPCB(
        _nets={0: _StubNet(0, ""), 1: _StubNet(1, "X_POS"), 2: _StubNet(2, "X_NEG")},
        _segments=_parallel_segments(
            net_a=1, name_a="X_POS", net_b=2, name_b="X_NEG", gap_mm=gap_mm
        ),
    )


def _checker(gap_mm: float, **kwargs):
    from kicad_tools.validate import DRCChecker

    pcb = _x_pair_pcb(gap_mm)
    checker = DRCChecker(pcb, manufacturer="jlcpcb", **kwargs)
    checker.design_rules = _design_rules(0.127)
    return checker


def _class_map():
    from kicad_tools.router.rules import NetClassRouting

    nc = NetClassRouting(name="X", intra_pair_clearance=0.075)
    return {"X_POS": nc, "X_NEG": nc}


class TestCheckerFlooredPairGap:
    def test_authored_minimum_floors_class_gap(self):
        results = _checker(
            0.10, net_class_map=_class_map(), authored_min_clearance_mm=0.15
        ).check_diffpair_clearance_intra()
        assert len(results.violations) == 1
        assert results.violations[0].required_value == 0.15

    def test_gap_at_floor_passes(self):
        results = _checker(
            0.15, net_class_map=_class_map(), authored_min_clearance_mm=0.15
        ).check_diffpair_clearance_intra()
        assert len(results.violations) == 0

    def test_unclassed_pair_uses_authored_minimum(self):
        results = _checker(0.14, authored_min_clearance_mm=0.15).check_diffpair_clearance_intra()
        assert len(results.violations) == 1
        assert results.violations[0].required_value == 0.15

    def test_no_class_no_authored_uses_manufacturer_minimum(self):
        checker = _checker(0.10)
        assert len(checker.check_diffpair_clearance_intra().violations) == 1
        assert len(_checker(0.13).check_diffpair_clearance_intra().violations) == 0


def test_independent_channels_skip_pair_specific_clearance():
    from kicad_tools.router.rules import NetClassRouting

    control = NetClassRouting(name="Control", infer_diffpair=False)
    checker = _checker(0.10, net_class_map={"X_POS": control}, authored_min_clearance_mm=0.15)
    assert not checker.check_diffpair_clearance_intra().violations
    findings = checker.check_clearances().violations
    assert [(v.rule_id, v.actual_value) for v in findings] == [
        ("clearance_segment_segment", pytest.approx(0.10))
    ]
    checker.net_class_map["X_NEG"] = NetClassRouting(name="Control", diffpair_partner="X_POS")
    assert len(checker.check_diffpair_clearance_intra().violations) == 1
    assert not checker.check_clearances().violations


@pytest.mark.parametrize("group", [False, True], ids=["explicit-partner", "kicad-group"])
def test_explicit_pair_without_suffix_has_one_clearance_finding(group):
    from kicad_tools.router.rules import NetClassRouting
    from kicad_tools.validate import DRCChecker

    pcb = _StubPCB(
        _nets={1: _StubNet(1, "OUT_A"), 2: _StubNet(2, "OUT_B")},
        _segments=_parallel_segments(net_a=1, name_a="OUT_A", net_b=2, name_b="OUT_B", gap_mm=0.10),
    )
    if group:
        pcb.kicad_diff_pair_groups = [("OUT_A", "OUT_B")]
    routing = NetClassRouting(
        name="Pair",
        infer_diffpair=False,
        diffpair_partner=None if group else "OUT_B",
        intra_pair_clearance=0.20,
    )
    checker = DRCChecker(pcb, manufacturer="jlcpcb", net_class_map={"OUT_A": routing})
    checker.design_rules = _design_rules(0.127)
    assert not checker.check_clearances().violations
    assert [v.required_value for v in checker.check_diffpair_clearance_intra().violations] == [0.2]


# ---------------------------------------------------------------------------
# Issue #12064: only the segments of a detected pair are compared.
#
# The rule used to visit every segment against every later one on its layer,
# and only then ask whether the two nets were a detected pair: 36.8 M visits
# for 1,430 measurements on one repository board.  ``_all_pairs_scan`` below is
# that loop, kept as the oracle -- the rule must report its findings in its
# order, and measure its segment pairs in its argument order, without visiting
# the rest.
# ---------------------------------------------------------------------------

# LINK_N is half of two pairs: LINK_P/LINK_N (which the suffixes also infer)
# and LINK_N/AUX (which only a declaration gives).  CLK is in no pair and net 0
# is unconnected copper.
_SCAN_NETS = {0: "", 1: "LINK_P", 2: "LINK_N", 3: "AUX", 4: "CLK"}
_SCAN_PAIRS = {(1, 2), (2, 3)}
_SCAN_THRESHOLDS = {(1, 2): 0.075, (2, 3): 0.15}

# ``(net, centreline y)`` of the six 0.2 mm tracks on each layer.  Each layer
# measures four segment pairs and reports two of them, one per threshold:
#
# - F.Cu: LINK_P to the LINK_N above it is 0.06 mm (under 0.075) and to the
#   one below it 0.10 mm (clear); AUX to the nearer LINK_N is 0.10 mm (under
#   its own 0.15, though it would clear 0.075).
# - B.Cu: LINK_P to the LINK_N above it is 0.08 mm (clear) and to the one
#   below it 0.06 mm (under 0.075); AUX to the nearer LINK_N is 0.05 mm.
#
# The net-0 and CLK tracks lie on top of pair copper and are never measured.
_SCAN_TRACKS = {
    "F.Cu": [(1, 0.0), (2, 0.26), (3, 0.56), (2, -0.30), (0, 0.10), (4, 0.40)],
    "B.Cu": [(1, 0.0), (2, 0.28), (3, 0.53), (2, -0.26), (0, 0.10), (4, 0.40)],
}


def _track(layer: str, net: int, name: str, y: float) -> _StubSegment:
    """A 2 mm horizontal track, 0.2 mm wide, centred on ``y``."""
    return _StubSegment(
        start=(0.0, y), end=(2.0, y), width=0.2, layer=layer, net_number=net, net_name=name
    )


def _scan_board(order: Sequence[int], names: dict[int, str] = _SCAN_NETS) -> _StubPCB:
    """The two-layer board with F.Cu's tracks in ``order`` and B.Cu's in reverse.

    The two layers' tracks alternate in the board's own segment list.
    """
    front = [(net, y) for net, y in (_SCAN_TRACKS["F.Cu"][i] for i in order)]
    back = [(net, y) for net, y in (_SCAN_TRACKS["B.Cu"][i] for i in reversed(order))]
    segments: list[_StubSegment] = []
    for (front_net, front_y), (back_net, back_y) in zip(front, back, strict=True):
        segments.append(_track("F.Cu", front_net, names[front_net], front_y))
        segments.append(_track("B.Cu", back_net, names[back_net], back_y))
    return _StubPCB(
        _nets={number: _StubNet(number, name) for number, name in names.items()},
        _segments=segments,
        _layers=[_StubLayer("F.Cu"), _StubLayer("B.Cu")],
    )


def _reported(violation) -> tuple:
    """A finding's layer, ordered items and nets, threshold, gap and location."""
    return (
        violation.layer,
        violation.items,
        violation.nets,
        violation.required_value,
        violation.actual_value,
        violation.location,
    )


def _all_pairs_scan(
    pcb: _StubPCB,
    pairs: set[tuple[int, int]],
    thresholds: dict[tuple[int, int], float],
    fallback: float,
) -> tuple[list[tuple], list[tuple[str, str, str]]]:
    """The scan the rule replaced: every segment against every later one on its layer.

    Returns its findings, as :func:`_reported` gives them, and the segment
    pairs it measured, each ``(layer, first reference, second reference)``.
    """
    findings: list[tuple] = []
    measured: list[tuple[str, str, str]] = []
    for layer in pcb.copper_layers:
        segments = [CopperElement.from_segment(seg) for seg in pcb.segments_on_layer(layer.name)]
        for index, first in enumerate(segments):
            for second in segments[index + 1 :]:
                nets = (first.net_number, second.net_number)
                if nets[0] == nets[1] or 0 in nets:
                    continue
                key = (min(nets), max(nets))
                if key not in pairs:
                    continue
                threshold = thresholds.get(key, fallback)
                measured.append((layer.name, first.reference, second.reference))
                clearance, x, y = _segment_segment_clearance(first, second)
                if not drc_clear(clearance, threshold):
                    findings.append(
                        (
                            layer.name,
                            (first.reference, second.reference),
                            (first.net_name, second.net_name),
                            threshold,
                            round(clearance, 4),
                            (round(x, 3), round(y, 3)),
                        )
                    )
    return findings, measured


@pytest.fixture
def scan_spy(monkeypatch):
    """What a ``check`` did: the segment pairs it measured and the net IDs it read.

    ``measured`` holds ``(layer, first reference, second reference)`` per
    distance call.  ``net_reads`` counts reads of a segment's net ID, which is
    how a scan decides whether two segments are worth measuring: the all-pairs
    scan read both IDs of every segment pair on the layer, so the count sees
    the visits that never reach the distance call.
    """
    spy = SimpleNamespace(measured=[], net_reads=0)

    class CountedElement:
        """Stands in for the rule's ``CopperElement``, counting net-ID reads."""

        def __init__(self, element: CopperElement) -> None:
            self._element = element

        @classmethod
        def from_segment(cls, seg, origin=(0.0, 0.0)):
            return cls(CopperElement.from_segment(seg, origin))

        @property
        def net_number(self) -> int:
            spy.net_reads += 1
            return self._element.net_number

        def __getattr__(self, name: str):
            return getattr(self._element, name)

    def measure(first, second):
        spy.measured.append((first.layer, first.reference, second.reference))
        return _segment_segment_clearance(first, second)

    monkeypatch.setattr(rule_module, "CopperElement", CountedElement)
    monkeypatch.setattr(rule_module, "_segment_segment_clearance", measure)
    return spy


@pytest.mark.parametrize(
    "rule_kwargs",
    [
        pytest.param({"detected_pairs": set(_SCAN_PAIRS)}, id="resolved-pairs"),
        pytest.param({"diff_pair_overrides": [("LINK_N", "AUX")]}, id="inferred-and-declared"),
    ],
)
def test_every_segment_order_matches_the_all_pairs_scan(rule_kwargs, scan_spy):
    """All 720 orders of a layer's tracks: same findings, same order, same pairs.

    The orders interleave the two pairs' segments every possible way, so each
    finding's ``items`` and ``nets`` must follow the segment order and not the
    pair's net order, and findings of the two pairs must come out merged.
    """
    rule = DiffPairClearanceIntraRule(_SCAN_THRESHOLDS, **rule_kwargs)
    rules = _design_rules()

    for order in itertools.permutations(range(6)):
        pcb = _scan_board(order)
        findings, measured = _all_pairs_scan(
            pcb, _SCAN_PAIRS, _SCAN_THRESHOLDS, rules.min_clearance_mm
        )
        assert (len(findings), len(measured)) == (4, 8)
        assert {finding[3] for finding in findings} == {0.075, 0.15}

        scan_spy.measured.clear()
        results = rule.check(pcb, rules)

        assert [_reported(v) for v in results.violations] == findings, order
        assert sorted(scan_spy.measured) == sorted(measured), order
        assert results.rules_checked == 2
        assert results.rules_checked_by_rule == {"diffpair_clearance_intra": 2}


def test_unpaired_copper_is_never_a_candidate(scan_spy):
    """Three layers of 60 tracks, 15 of them pair copper: 225 candidates, not 5,310.

    Counting distance calls cannot tell the two scans apart -- the all-pairs
    scan made the same 225, after reading the net IDs of all 5,310 segment
    pairs to discard the rest.  So the net-ID reads are bounded as well.
    """
    layers = ["F.Cu", "In1.Cu", "B.Cu"]
    tracks_per_layer, net_count = 60, 12
    # Five tracks of each net per layer.  A pair's tracks sit 5 tracks apart
    # (0.10 mm gap) and 7 apart (0.22 mm): the first gap is under all three
    # thresholds, the second under LINK_N/AUX's 0.30 mm only.
    segments = []
    for shift, layer in enumerate(layers):
        for k in range(tracks_per_layer):
            net = (5 * k + shift) % net_count
            segments.append(_track(layer, net, f"N{net}", k * 0.06))
    pcb = _StubPCB(
        _nets={n: _StubNet(n, f"N{n}") for n in range(net_count)},
        _segments=segments,
        _layers=[_StubLayer(layer) for layer in layers],
    )
    pairs = {(1, 2), (2, 3), (5, 6)}
    thresholds = {(1, 2): 0.15, (2, 3): 0.30}  # (5, 6) falls back to the fab minimum
    rules = _design_rules(min_clearance_mm=0.127)
    findings, measured = _all_pairs_scan(pcb, pairs, thresholds, rules.min_clearance_mm)
    all_pairs = len(layers) * tracks_per_layer * (tracks_per_layer - 1) // 2
    assert (all_pairs, len(measured)) == (5310, 225)
    assert {finding[3] for finding in findings} == {0.15, 0.30, 0.127}

    rule = DiffPairClearanceIntraRule(thresholds, detected_pairs=pairs)
    results = rule.check(pcb, rules)

    assert [_reported(v) for v in results.violations] == findings
    assert sorted(scan_spy.measured) == sorted(measured)
    # One read per segment groups a layer by net.  Visiting every segment
    # pair takes at least two reads each: 10,620 here.
    assert scan_spy.net_reads <= 2 * len(segments)
    assert results.rules_checked_by_rule == {"diffpair_clearance_intra": 3}


@pytest.mark.parametrize(
    ("names", "rule_kwargs"),
    [
        # Inference would pair LINK_P/LINK_N; an explicitly empty set wins.
        pytest.param(_SCAN_NETS, {"detected_pairs": set()}, id="explicitly-empty"),
        pytest.param({0: "", 1: "SDA", 2: "SCL", 3: "AUX", 4: "CLK"}, {}, id="none-inferred"),
    ],
)
def test_board_without_pairs_measures_nothing(names, rule_kwargs, scan_spy):
    """No detected pair: no candidates, no findings, and no per-rule counter."""
    pcb = _scan_board(range(6), names)

    results = DiffPairClearanceIntraRule(_SCAN_THRESHOLDS, **rule_kwargs).check(
        pcb, _design_rules()
    )

    assert results.violations == []
    assert scan_spy.measured == []
    assert scan_spy.net_reads <= 2 * len(pcb._segments)
    assert results.rules_checked == 2
    assert results.rules_checked_by_rule == {}


def test_keys_the_all_pairs_scan_never_matched_measure_nothing(scan_spy):
    """Net 0, a net paired with itself, and a (higher, lower) key stay inert.

    The all-pairs scan skipped unconnected and same-net segments before it
    looked a pair up, and looked it up as (lower net, higher net) only.
    """
    pcb = _scan_board(range(6))
    pairs = {(0, 1), (0, 4), (2, 2), (2, 1), (3, 2)}
    rules = _design_rules()
    assert _all_pairs_scan(pcb, pairs, {}, rules.min_clearance_mm) == ([], [])

    results = DiffPairClearanceIntraRule(detected_pairs=pairs).check(pcb, rules)

    assert results.violations == []
    assert scan_spy.measured == []
    assert results.rules_checked_by_rule == {"diffpair_clearance_intra": 5}
