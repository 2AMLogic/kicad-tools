"""Finished trace-width screening of declared current paths (Issue #10803).

``path_ampacity`` checks IPC-2221 width against the width drawn in the
artwork, but a fab etches to a tolerance -- JLCPCB publishes +/-20 % on
track width. A 5.50 mm front/back series bar pair carrying 13.468 A RMS
(the issue's two-layer bank) passes nominally at 1 oz (11.0 mm against
10.848 mm) yet arrives at 8.80 mm, below the requirement. This module pins
the screen that tells those two outcomes apart:

* the :class:`~kicad_tools.manufacturers.base.TraceWidthTolerance` model,
  its mandatory provenance, and the JLCPCB profile figure;
* the sidecar's ``trace_class`` / ``trace_width_tolerance`` keys, parsed
  strictly so an unattributed or malformed tolerance cannot relax the gate;
* the rule: both outcomes are ``error`` findings classified by
  ``DRCViolation.margin_status``, every width judgement (parallel group,
  segment, cap joint, operating-case element) is screened at the
  finished-width lower bound as well, a buttress wire's credit is added
  un-derated, and a fab without recorded data warns instead of borrowing
  another fab's number;
* the structured screening record that lets a *passing* path show artwork
  width, tolerance + provenance, copper weight, derated width and required
  width together.
"""

from __future__ import annotations

import dataclasses
import json
import math
import re
from pathlib import Path

import pytest

from kicad_tools.manufacturers import (
    TRACE_WIDTH_TOLERANCE_BASES,
    DesignRules,
    TraceWidthTolerance,
    get_profile,
    load_design_rules_from_yaml,
)
from kicad_tools.physics.ampacity import rms_current_for_duty_cycle, width_for_current
from kicad_tools.router.current_paths import (
    CaseContribution,
    CurrentPathSpec,
    OperatingCase,
    PathEndpoint,
    TraceWidthToleranceOverrides,
    dump_current_path_specs,
    load_current_path_specs,
    parse_current_path_sidecar,
)
from kicad_tools.schema.pcb import PCB
from kicad_tools.validate.checker import DRCChecker
from kicad_tools.validate.rules.path_ampacity import (
    MARGIN_FINISHED_WIDTH_SHORTFALL,
    MARGIN_NOMINAL_SHORTFALL,
    PathAmpacityRule,
)
from kicad_tools.validate.rules.reinforcement_incomplete import ReinforcementIncompleteRule
from tests.test_current_paths_via_group_9725 import _spec as _row_spec
from tests.test_current_paths_via_group_9725 import tripled
from tests.test_path_ampacity_check import (
    _add_pad_footprint,
    _force_spec,
    _wired_legs,
    _wired_trunk,
)

JLCPCB_PAGE = "https://jlcpcb.com/capabilities/pcb-capabilities/"
RETRIEVED = "2026-11-29"

# The issue's bank: matched 5.50 mm bars, 1.32 A continuous with 30 A
# pulses for 500 ms at 20 % duty -> 13.468 A RMS, which needs 10.848 mm on
# 1 oz external copper and 5.424 mm on 2 oz.
BAR_WIDTH_MM = 5.5
CONTINUOUS_A = 1.32
PULSE_A = 30.0
DUTY = 0.20
PULSE_S = 0.5
RMS_A = rms_current_for_duty_cycle(PULSE_A, DUTY, baseline_a=CONTINUOUS_A)
REQUIRED_1OZ_MM = width_for_current(RMS_A, copper_weight_oz=1.0, layer="external")
REQUIRED_2OZ_MM = width_for_current(RMS_A, copper_weight_oz=2.0, layer="external")
NET = "VBUS"


def _jlcpcb(outer_oz: float = 1.0, layers: int = 2) -> DesignRules:
    return get_profile("jlcpcb").get_design_rules(layers, outer_oz)


def _bare(outer_oz: float = 1.0, inner_oz: float = 1.0) -> DesignRules:
    return DesignRules(
        min_trace_width_mm=0.127,
        min_clearance_mm=0.127,
        min_via_drill_mm=0.2,
        min_via_diameter_mm=0.45,
        min_annular_ring_mm=0.13,
        outer_copper_oz=outer_oz,
        inner_copper_oz=inner_oz,
    )


def _tolerance(**bound: float) -> TraceWidthTolerance:
    provenance = {"source": JLCPCB_PAGE, "basis": "capability_page", "retrieved": RETRIEVED}
    provenance.update(bound)
    return TraceWidthTolerance(**provenance)


def _order_confirmed(**bound: float) -> TraceWidthTolerance:
    provenance = {"source": "JLCPCB order 12345 confirmation", "retrieved": RETRIEVED}
    provenance.update(bound)
    return TraceWidthTolerance(basis="order_confirmed", **provenance)


def _bank_spec(name: str = "BANK", **overrides) -> CurrentPathSpec:
    kwargs = {
        "name": name,
        "net_name": NET,
        "source": PathEndpoint("J1", "1"),
        "sink": PathEndpoint("J2", "1"),
        "continuous_a": CONTINUOUS_A,
        "pulsed_a": PULSE_A,
        "duty_cycle": DUTY,
        "pulse_duration_s": PULSE_S,
    }
    kwargs.update(overrides)
    return CurrentPathSpec(**kwargs)


def _straight_pcb(width: float, *, layer: str = "F.Cu", layers: int = 2, net: str = NET) -> PCB:
    """One ``width`` mm track from J1.1 to J2.1 on ``layer``."""
    pcb = PCB.create(width=200, height=100, layers=layers, center=False)
    _add_pad_footprint(pcb, ref="J1", x=20, y=50, net=net)
    _add_pad_footprint(pcb, ref="J2", x=120, y=50, net=net)
    pcb.add_trace(("J1", "1"), ("J2", "1"), width=width, layer=layer, net=net)
    return pcb


def _matched_bars(
    width: float = BAR_WIDTH_MM, *, net: str = NET, back_width: float | None = None
) -> PCB:
    """The issue's two-layer bank: the same bar on F.Cu and B.Cu in series."""
    pcb = _straight_pcb(width, net=net)
    pcb.add_trace(("J1", "1"), ("J2", "1"), width=back_width or width, layer="B.Cu", net=net)
    return pcb


def _dc_spec(current_a: float, **overrides) -> CurrentPathSpec:
    """A path carrying ``current_a`` continuous, with no pulse."""
    return _bank_spec(
        continuous_a=current_a, pulsed_a=None, duty_cycle=None, pulse_duration_s=None, **overrides
    )


def _floor_class_rule(
    spec: CurrentPathSpec, *, default: TraceWidthTolerance | None = None
) -> PathAmpacityRule:
    """``spec`` screened under the JLCPCB profile with a 5.45 mm ``power_bar`` class floor."""
    return PathAmpacityRule(
        [spec],
        trace_width_tolerances=TraceWidthToleranceOverrides(
            trace_classes={"power_bar": _order_confirmed(min_finished_width_mm=5.45)},
            default=default,
        ),
        manufacturer_id="jlcpcb",
    )


def _neck_then_bar_pcb(neck: float, bar: float, *, net: str = NET) -> PCB:
    """``neck`` mm from J1.1 to a junction, then ``bar`` mm on to J2.1, in series."""
    pcb = PCB.create(width=200, height=100, layers=2, center=False)
    _add_pad_footprint(pcb, ref="J1", x=20, y=50, net=net)
    _add_pad_footprint(pcb, ref="J2", x=120, y=50, net=net)
    pcb.add_trace(("J1", "1"), (70, 50), width=neck, layer="F.Cu", net=net)
    pcb.add_trace((70, 50), ("J2", "1"), width=bar, layer="F.Cu", net=net)
    return pcb


def _screening(rule: PathAmpacityRule, path: str = "BANK", **match) -> dict:
    (record,) = [
        s
        for s in rule.screenings
        if s["path"] == path and all(s.get(k) == v for k, v in match.items())
    ]
    return record


def _width_errors(results) -> list:
    return [v for v in results.errors if v.margin_status is not None]


# --------------------------------------------------------------------------
# The tolerance model
# --------------------------------------------------------------------------


class TestTraceWidthTolerance:
    def test_minus_pct_is_the_published_lower_bound(self) -> None:
        tolerance = _tolerance(minus_pct=20.0)
        assert tolerance.derated_width_mm(5.5) == pytest.approx(4.4)
        assert tolerance.derated_width_mm(11.0) == pytest.approx(8.8)

    def test_minus_mm_subtracts_and_never_goes_negative(self) -> None:
        tolerance = _order_confirmed(minus_mm=0.05)
        assert tolerance.derated_width_mm(5.5) == pytest.approx(5.45)
        assert tolerance.derated_width_mm(0.02) == 0.0

    def test_min_finished_width_never_inflates_a_narrower_segment(self) -> None:
        floor = _order_confirmed(min_finished_width_mm=5.45)
        process = _tolerance(minus_pct=20.0)
        # A narrower neck is NOT inflated to the floor: it falls back to the
        # process tolerance, or keeps its artwork width when there is none.
        assert floor.derated_width_mm(5.0) == pytest.approx(5.0)
        assert floor.derated_width_mm(5.0, fallback=process) == pytest.approx(4.0)

    def test_the_bound_names_the_tolerance_that_gave_the_figure(self) -> None:
        floor = _order_confirmed(min_finished_width_mm=5.45)
        process = _tolerance(minus_pct=20.0)
        # At or above the floor the floor gives the figure and is named ...
        width, governing = floor.derated_width_bound(5.5, fallback=process)
        assert width == pytest.approx(5.45)
        assert governing is floor
        # ... a narrower neck takes the fallback's figure, so the fallback is
        # named, never the floor that was superseded (Issue #10839) ...
        width, governing = floor.derated_width_bound(5.0, fallback=process)
        assert width == pytest.approx(4.0)
        assert governing is process
        # ... and with no fallback -- or a fallback floor the neck is below
        # as well -- it keeps its artwork width, which no tolerance gave.
        assert floor.derated_width_bound(5.0) == (5.0, None)
        higher = _order_confirmed(min_finished_width_mm=6.0)
        assert floor.derated_width_bound(5.0, fallback=higher) == (5.0, None)
        # The reducing forms always give their own figure, and the numeric
        # API reports the same figure as the bound.
        assert process.derated_width_bound(5.0) == (pytest.approx(4.0), process)
        assert floor.derated_width_mm(5.0, fallback=process) == pytest.approx(4.0)

    def test_min_finished_width_never_derates_below_the_fallback(self) -> None:
        floor = _order_confirmed(min_finished_width_mm=5.45)
        process = _tolerance(minus_pct=20.0)
        # At or above the floor the confirmed figure is the bound while it is
        # the looser of the two ...
        assert floor.derated_width_mm(5.5, fallback=process) == pytest.approx(5.45)
        assert floor.derated_width_mm(6.0, fallback=process) == pytest.approx(5.45)
        # ... but a 20 mm trunk is held to the process bound (16 mm), not
        # over-derated to the floor (Issue #10835).
        assert floor.derated_width_mm(20.0, fallback=process) == pytest.approx(16.0)
        # Where the two bounds meet (5.45 mm = 80 % of 6.8125 mm) either governs.
        assert floor.derated_width_mm(6.8125, fallback=process) == pytest.approx(5.45)
        # A floor-form fallback whose own floor does not apply (6.0 mm < 8.0 mm)
        # guarantees nothing: it must not credit the raw artwork width.
        order_floor = _order_confirmed(min_finished_width_mm=8.0)
        assert floor.derated_width_mm(6.0, fallback=order_floor) == pytest.approx(5.45)
        assert floor.derated_width_mm(20.0, fallback=order_floor) == pytest.approx(8.0)
        # With no fallback the floor alone is the bound, however wide the artwork.
        assert floor.derated_width_mm(6.0) == pytest.approx(5.45)
        assert floor.derated_width_mm(20.0) == pytest.approx(5.45)

    @pytest.mark.parametrize(
        "bound",
        [
            {"minus_pct": 100.0},
            {"minus_pct": -0.1},
            {"minus_pct": math.nan},
            {"minus_pct": math.inf},
            {"minus_pct": 20.0, "minus_mm": 0.1},
            {"minus_pct": 20.0, "min_finished_width_mm": 5.0},
            {},
            {"minus_mm": -0.01},
            {"min_finished_width_mm": 0.0},
            {"min_finished_width_mm": -1.0},
        ],
    )
    def test_out_of_range_or_ambiguous_bounds_are_rejected(self, bound: dict) -> None:
        with pytest.raises(ValueError):
            _tolerance(**bound)

    @pytest.mark.parametrize("missing", ["source", "retrieved", "basis"])
    def test_provenance_is_mandatory(self, missing: str) -> None:
        kwargs = {"minus_pct": 20.0, "source": JLCPCB_PAGE, "basis": "capability_page"}
        kwargs["retrieved"] = RETRIEVED
        kwargs[missing] = "" if missing != "basis" else "guess"
        with pytest.raises(ValueError, match=missing):
            TraceWidthTolerance(**kwargs)

    def test_only_the_two_bases_are_accepted(self) -> None:
        assert TRACE_WIDTH_TOLERANCE_BASES == ("capability_page", "order_confirmed")
        with pytest.raises(ValueError, match="order_confirmed"):
            TraceWidthTolerance(minus_pct=20, source="s", basis="observed", retrieved="r")

    def test_describe_names_the_bound_and_its_provenance(self) -> None:
        text = _tolerance(minus_pct=20.0).describe()
        assert text == (
            f"-20% track-width tolerance (capability page: {JLCPCB_PAGE}, retrieved {RETRIEVED})"
        )
        assert "order confirmed" in _order_confirmed(minus_pct=1.0).describe()

    def test_to_dict_round_trips_the_set_bound_only(self) -> None:
        data = _order_confirmed(min_finished_width_mm=5.45).to_dict()
        assert data == {
            "min_finished_width_mm": 5.45,
            "source": "JLCPCB order 12345 confirmation",
            "basis": "order_confirmed",
            "retrieved": RETRIEVED,
        }
        assert TraceWidthTolerance.from_dict(data, where="x") == _order_confirmed(
            min_finished_width_mm=5.45
        )

    def test_from_dict_rejects_unknown_keys_and_non_objects(self) -> None:
        with pytest.raises(ValueError, match="unsupported key"):
            TraceWidthTolerance.from_dict(
                {"minus_percent": 20, "source": "s", "basis": "capability_page", "retrieved": "r"},
                where="sidecar",
            )
        with pytest.raises(ValueError, match="must be an object"):
            TraceWidthTolerance.from_dict([20], where="sidecar")


class TestManufacturerProfiles:
    def test_jlcpcb_profiles_record_the_published_tolerance(self) -> None:
        for manufacturer in ("jlcpcb", "jlcpcb_tier1"):
            rules = get_profile(manufacturer).get_design_rules(2, 1.0)
            tolerance = rules.trace_width_tolerance
            assert tolerance is not None, manufacturer
            assert tolerance.minus_pct == pytest.approx(20.0)
            assert tolerance.bound == "minus_pct"
            assert tolerance.basis == "capability_page"
            assert tolerance.source == JLCPCB_PAGE
            assert tolerance.retrieved == RETRIEVED

    def test_every_stackup_config_of_the_profile_carries_it(self) -> None:
        configs = load_design_rules_from_yaml("jlcpcb")
        assert configs
        assert all(r.trace_width_tolerance is not None for r in configs.values())

    @pytest.mark.parametrize("manufacturer", ["oshpark", "pcbway", "seeed", "flashpcb"])
    def test_other_fabs_stay_unset_and_never_inherit(self, manufacturer: str) -> None:
        rules = get_profile(manufacturer).get_design_rules(2, 1.0)
        assert rules.trace_width_tolerance is None
        assert all(
            r.trace_width_tolerance is None
            for r in load_design_rules_from_yaml(manufacturer).values()
        )

    def test_plated_slot_ratio_preserves_the_positional_trace_width_tolerance(self) -> None:
        fields = [f.name for f in dataclasses.fields(DesignRules)]
        # Before the slot ratio was added, tolerance was the 43rd positional argument.
        assert fields[42:44] == ["trace_width_tolerance", "min_plated_slot_length_width_ratio"]
        rules = DesignRules(0.127, 0.127, 0.2, 0.45, 0.13)
        assert rules.trace_width_tolerance is None
        assert rules.to_dict()["trace_width_tolerance"] is None

        tolerance = _jlcpcb().trace_width_tolerance
        assert tolerance is not None
        earlier_args = [getattr(rules, name) for name in fields[:42]]
        positional = DesignRules(*earlier_args, tolerance)
        assert positional.trace_width_tolerance is tolerance
        assert positional.min_plated_slot_length_width_ratio is None

    def test_to_dict_serializes_the_tolerance(self) -> None:
        data = _jlcpcb().to_dict()
        assert data["trace_width_tolerance"] == {
            "minus_pct": 20.0,
            "source": JLCPCB_PAGE,
            "basis": "capability_page",
            "retrieved": RETRIEVED,
        }
        # ``replace`` (what DRCChecker and the DFM table use) keeps it.
        assert dataclasses.replace(_jlcpcb(), outer_copper_oz=2.0).trace_width_tolerance is not None


# --------------------------------------------------------------------------
# Sidecar: ``trace_class`` and ``trace_width_tolerance``
# --------------------------------------------------------------------------


def _path_dict(**overrides) -> dict:
    data = {
        "name": "BANK",
        "net": NET,
        "source": {"ref": "J1", "pad": "1"},
        "sink": {"ref": "J2", "pad": "1"},
        "continuous_a": CONTINUOUS_A,
    }
    data.update(overrides)
    return data


def _order_block(**bound: float) -> dict:
    block = {"source": "JLCPCB order 12345 confirmation", "basis": "order_confirmed"}
    block.update(bound)
    block["retrieved"] = RETRIEVED
    return block


class TestSidecarTraceClass:
    def test_trace_class_round_trips_and_defaults_to_none(self) -> None:
        spec = CurrentPathSpec.from_dict(_path_dict(trace_class="power_bar"))
        assert spec.trace_class == "power_bar"
        assert spec.to_dict()["trace_class"] == "power_bar"
        assert _bank_spec().trace_class is None
        assert _bank_spec().to_dict()["trace_class"] is None

    @pytest.mark.parametrize("value", ["", "  ", 5, True])
    def test_a_blank_or_non_string_trace_class_is_rejected(self, value) -> None:
        with pytest.raises(ValueError, match="trace_class"):
            CurrentPathSpec.from_dict(_path_dict(trace_class=value))


class TestSidecarToleranceSection:
    def test_default_and_trace_classes_parse(self) -> None:
        sidecar = parse_current_path_sidecar(
            {
                "paths": [_path_dict(trace_class="power_bar")],
                "trace_width_tolerance": {
                    "default": {
                        "minus_pct": 15.0,
                        "source": "s",
                        "retrieved": "r",
                        "basis": "capability_page",
                    },
                    "trace_classes": {"power_bar": _order_block(minus_pct=1.0)},
                },
            }
        )
        assert sidecar.trace_width_tolerances.default == TraceWidthTolerance(
            minus_pct=15.0, source="s", basis="capability_page", retrieved="r"
        )
        assert sidecar.trace_width_tolerances.trace_classes == {
            "power_bar": TraceWidthTolerance(
                minus_pct=1.0,
                source="JLCPCB order 12345 confirmation",
                basis="order_confirmed",
                retrieved=RETRIEVED,
            )
        }

    def test_a_sidecar_without_the_section_is_empty(self) -> None:
        sidecar = parse_current_path_sidecar({"paths": [_path_dict()]})
        assert not sidecar.trace_width_tolerances
        assert sidecar.trace_width_tolerances.default is None
        assert sidecar.trace_width_tolerances.trace_classes == {}
        assert "trace_width_tolerance" not in dump_current_path_specs([_bank_spec()])

    def test_dump_re_emits_the_section_beside_paths_and_cases(self, tmp_path: Path) -> None:
        tolerances = TraceWidthToleranceOverrides(
            default=_tolerance(minus_pct=20.0),
            trace_classes={"power_bar": _order_confirmed(min_finished_width_mm=5.45)},
        )
        case = OperatingCase("surge", (CaseContribution("BANK", 1.0),))
        payload = dump_current_path_specs([_bank_spec(trace_class="power_bar")], [case], tolerances)
        assert set(payload) == {"paths", "cases", "trace_width_tolerance"}
        assert payload["trace_width_tolerance"] == {
            "default": _tolerance(minus_pct=20.0).to_dict(),
            "trace_classes": {"power_bar": _order_confirmed(min_finished_width_mm=5.45).to_dict()},
        }
        path = tmp_path / "current_paths.json"
        path.write_text(json.dumps(payload))
        sidecar = parse_current_path_sidecar(json.loads(path.read_text()))
        assert sidecar.trace_width_tolerances == tolerances
        assert sidecar.cases == [case]
        assert sidecar.specs[0].trace_class == "power_bar"
        # The spec-only loader (reinforce / prune / route-link) still works.
        assert [s.name for s in load_current_path_specs(path)] == ["BANK"]

    @pytest.mark.parametrize(
        "section",
        [
            [20],
            {"tolerance": {"minus_pct": 20}},
            {"default": [20]},
            {"default": {"minus_pct": 20}},
            {
                "default": {
                    "minus_pct": 100,
                    "source": "s",
                    "retrieved": "r",
                    "basis": "capability_page",
                }
            },
            {
                "default": {
                    "minus_pct": -1,
                    "source": "s",
                    "retrieved": "r",
                    "basis": "capability_page",
                }
            },
            {
                "default": {
                    "minus_pct": float("nan"),
                    "source": "s",
                    "retrieved": "r",
                    "basis": "capability_page",
                }
            },
            {
                "default": {
                    "minus_mm": -0.1,
                    "source": "s",
                    "retrieved": "r",
                    "basis": "capability_page",
                }
            },
            {
                "default": {
                    "min_finished_width_mm": 0,
                    "source": "s",
                    "retrieved": "r",
                    "basis": "order_confirmed",
                }
            },
            {
                "default": {
                    "minus_pct": 20,
                    "minus_mm": 0.1,
                    "source": "s",
                    "retrieved": "r",
                    "basis": "capability_page",
                }
            },
            {"default": {"minus_pct": 20, "retrieved": "r", "basis": "capability_page"}},
            {"default": {"minus_pct": 20, "source": "s", "basis": "capability_page"}},
            {"default": {"minus_pct": 20, "source": "s", "retrieved": "r"}},
            {"default": {"minus_pct": 20, "source": "s", "retrieved": "r", "basis": "guess"}},
            {
                "default": {
                    "minus_pct": 20,
                    "percent": 5,
                    "source": "s",
                    "retrieved": "r",
                    "basis": "capability_page",
                }
            },
            {
                "trace_classes": {
                    "power_bar": {
                        "minus_pct": 20,
                        "source": "s",
                        "retrieved": "r",
                        "basis": "capability_page",
                    }
                }
            },
            {"trace_classes": {"power_bar": _order_block()}},
            {"trace_classes": [_order_block(minus_pct=1.0)]},
        ],
    )
    def test_malformed_or_unattributed_entries_fail_at_parse_time(self, section) -> None:
        with pytest.raises(ValueError):
            parse_current_path_sidecar({"paths": [], "trace_width_tolerance": section})

    def test_a_trace_class_entry_must_be_order_confirmed(self) -> None:
        with pytest.raises(ValueError, match="order_confirmed"):
            parse_current_path_sidecar(
                {
                    "paths": [],
                    "trace_width_tolerance": {
                        "trace_classes": {
                            "power_bar": {
                                "minus_pct": 1.0,
                                "source": JLCPCB_PAGE,
                                "retrieved": RETRIEVED,
                                "basis": "capability_page",
                            }
                        }
                    },
                }
            )


# --------------------------------------------------------------------------
# The rule: the issue's bank
# --------------------------------------------------------------------------


class TestMatchedBarsAtOneOunce:
    def test_nominal_pass_is_a_finished_width_shortfall_error(self) -> None:
        # The issue's arithmetic: 13.468 A RMS needs 10.848 mm on 1 oz.
        assert (round(RMS_A, 3), round(REQUIRED_1OZ_MM, 3)) == (13.468, 10.848)
        rule = PathAmpacityRule([_bank_spec()], manufacturer_id="jlcpcb")
        results = rule.check(_matched_bars(), _jlcpcb(1.0))

        assert results.warnings == []
        (error,) = _width_errors(results)
        assert error.severity == "error"
        assert error.margin_status == MARGIN_FINISHED_WIDTH_SHORTFALL
        assert error.items == ("BANK", NET)
        assert "passes nominal artwork width but fails at the finished-width lower bound" in (
            error.message
        )
        # All six values, together.
        for token in (
            "11.000mm",  # artwork width
            "-20%",  # assumed tolerance
            JLCPCB_PAGE,  # ... and its provenance
            f"retrieved {RETRIEVED}",
            "1oz external",  # copper weight (and layer class)
            "8.800mm",  # derated width
            "10.848mm",  # required width
        ):
            assert token in error.message
        assert error.actual_value == pytest.approx(8.8 / REQUIRED_1OZ_MM)
        assert error.required_value == 1.0
        assert not any("too narrow" in v.message for v in results.violations)

    def test_the_shortfall_is_classified_in_the_dict_but_not_the_key(self) -> None:
        rule = PathAmpacityRule([_bank_spec()], manufacturer_id="jlcpcb")
        (error,) = _width_errors(rule.check(_matched_bars(), _jlcpcb(1.0)))
        assert error.to_dict()["margin_status"] == MARGIN_FINISHED_WIDTH_SHORTFALL
        # The same copper failing nominally instead keeps its waiver key.
        neck = PathAmpacityRule([_bank_spec()], manufacturer_id="jlcpcb")
        (nominal,) = _width_errors(neck.check(_straight_pcb(BAR_WIDTH_MM), _jlcpcb(1.0)))
        assert nominal.margin_status == MARGIN_NOMINAL_SHORTFALL
        assert nominal.to_dict()["margin_status"] == MARGIN_NOMINAL_SHORTFALL
        assert nominal.layer == error.layer and nominal.items == error.items
        assert nominal.key == error.key
        assert dataclasses.replace(error, margin_status=None).key == error.key

    def test_the_screening_record_carries_the_same_six_values(self) -> None:
        rule = PathAmpacityRule([_bank_spec()], manufacturer_id="jlcpcb")
        rule.check(_matched_bars(), _jlcpcb(1.0))
        record = _screening(rule)
        assert record["status"] == MARGIN_FINISHED_WIDTH_SHORTFALL
        assert record["net"] == NET
        assert record["trace_class"] is None
        assert record["tolerance"] == _tolerance(minus_pct=20.0).to_dict()
        assert record["tolerance_source"] == "manufacturer_profile"
        assert record["thermal_current_a"] == pytest.approx(RMS_A)
        (element,) = record["elements"]
        assert element["kind"] == "group"
        assert "segment_uuid" not in element
        assert element["layer"].split("+") == [m["layer"] for m in element["members"]]
        assert {m["layer"] for m in element["members"]} == {"F.Cu", "B.Cu"}
        assert element["copper_weight_oz"] == 1.0
        assert element["layer_class"] == "external"
        assert element["artwork_width_mm"] == pytest.approx(11.0)
        assert element["derated_width_mm"] == pytest.approx(8.8)
        assert element["required_width_mm"] == pytest.approx(REQUIRED_1OZ_MM)
        assert element["capacity"] == pytest.approx(11.0 / REQUIRED_1OZ_MM)
        assert element["derated_capacity"] == pytest.approx(8.8 / REQUIRED_1OZ_MM)
        assert element["status"] == MARGIN_FINISHED_WIDTH_SHORTFALL
        assert {m["layer"]: m["derated_width_mm"] for m in element["members"]} == {
            "B.Cu": pytest.approx(4.4),
            "F.Cu": pytest.approx(4.4),
        }


class TestMatchedBarsAtTwoOunces:
    def test_the_same_bars_pass_cleanly_and_leave_a_record(self) -> None:
        assert pytest.approx(5.424, abs=1e-3) == REQUIRED_2OZ_MM
        rule = PathAmpacityRule([_bank_spec()], manufacturer_id="jlcpcb")
        results = rule.check(_matched_bars(), _jlcpcb(2.0))

        assert results.errors == []
        assert results.warnings == []
        record = _screening(rule)
        assert record["status"] == "pass"
        (element,) = record["elements"]
        assert element["copper_weight_oz"] == 2.0
        assert element["artwork_width_mm"] == pytest.approx(11.0)
        assert element["derated_width_mm"] == pytest.approx(8.8)
        assert element["required_width_mm"] == pytest.approx(REQUIRED_2OZ_MM)
        assert element["status"] == "pass"


class TestSingleSidedNeck:
    @pytest.mark.parametrize("width", [5.5, 15.0])
    @pytest.mark.parametrize("item_uuid", ["", "54f48fd8-3682-4739-9287-10de9fbb4105"])
    def test_track_row_identifies_its_source_when_available(self, width, item_uuid) -> None:
        pcb = _straight_pcb(width)
        (track,) = pcb.segments
        track.uuid = item_uuid
        rule = PathAmpacityRule([_bank_spec()], manufacturer_id="jlcpcb")
        rule.check(pcb, _jlcpcb(1.0))
        (row,) = _screening(rule)["elements"]
        if item_uuid:
            assert row["segment_uuid"] == item_uuid
        else:
            assert "segment_uuid" not in row

    def test_neck_passing_nominally_fails_at_finished_width(self) -> None:
        rule = PathAmpacityRule([_bank_spec()], manufacturer_id="jlcpcb")
        results = rule.check(_straight_pcb(11.5), _jlcpcb(1.0))

        (error,) = _width_errors(results)
        assert error.margin_status == MARGIN_FINISHED_WIDTH_SHORTFALL
        assert error.layer == "F.Cu"
        assert "width 11.500mm" in error.message
        assert "derated to 9.200mm" in error.message
        assert "10.848mm" in error.message
        (element,) = _screening(rule)["elements"]
        assert element["kind"] == "track"

    def test_neck_failing_nominally_is_a_nominal_shortfall(self) -> None:
        rule = PathAmpacityRule([_bank_spec()], manufacturer_id="jlcpcb")
        results = rule.check(_straight_pcb(BAR_WIDTH_MM), _jlcpcb(1.0))

        (error,) = _width_errors(results)
        assert error.margin_status == MARGIN_NOMINAL_SHORTFALL
        assert "too narrow" in error.message
        assert "passes nominal artwork width" not in error.message
        # The nominal shortfall still names the finished width and provenance.
        assert "width 5.500mm" in error.message
        assert "finished width 4.400mm after -20% track-width tolerance" in error.message
        assert JLCPCB_PAGE in error.message
        assert _screening(rule)["status"] == MARGIN_NOMINAL_SHORTFALL

    def test_zero_margin_boundary_passes_at_equality(self) -> None:
        exactly = REQUIRED_1OZ_MM / 0.8
        rule = PathAmpacityRule([_bank_spec()], manufacturer_id="jlcpcb")
        results = rule.check(_straight_pcb(exactly + 1e-6), _jlcpcb(1.0))
        assert _width_errors(results) == []
        (error,) = _width_errors(rule.check(_straight_pcb(exactly - 1e-3), _jlcpcb(1.0)))
        assert error.margin_status == MARGIN_FINISHED_WIDTH_SHORTFALL


def test_pulse_fusing_uses_finished_copper_at_low_duty_cycle() -> None:
    pcb = _straight_pcb(2.30)
    rule = PathAmpacityRule([_bank_spec(continuous_a=0.1, duty_cycle=0.001)])
    assert rule.check(pcb, _bare()).errors == []

    results = rule.check(pcb, _jlcpcb())
    assert _width_errors(results) == []
    (error,) = results.errors
    assert "would fuse" in error.message
    assert "1.840mm" in error.message
    assert "finished" in error.message
    assert error.required_value == pytest.approx(26.30, abs=0.03)


def test_fusing_derates_only_the_copper_on_a_reinforced_span() -> None:
    pcb, wires = _wired_trunk(trace_width=6.0)
    spec = _force_spec(continuous_a=1.0, pulsed_a=600.0, duty_cycle=0.0005, pulse_duration_s=1.0)
    rule = PathAmpacityRule([spec], wired_legs=_wired_legs(pcb, wires, spec))
    errors = rule.check(pcb, _jlcpcb(2.0)).errors

    fused = [error for error in errors if "would fuse" in error.message]
    (wired,) = [error for error in fused if "16 AWG wire" in error.message]
    assert "23.500mm effective" in wired.message
    assert sum("4.800mm of 2.0oz" in error.message for error in fused) == 2


def test_reconciled_pulse_failure_stays_on_the_bare_wire_end_spans() -> None:
    pcb, wires = _wired_trunk(trace_width=6.0)
    spec = _force_spec(continuous_a=1.0, pulsed_a=180.0, duty_cycle=0.0005, pulse_duration_s=1.0)
    rule = PathAmpacityRule([spec], wired_legs=_wired_legs(pcb, wires, spec))
    errors = rule.check(pcb, _jlcpcb(2.0)).errors
    (membership,) = rule.segment_memberships.values()
    bare = [row for row in membership.verdicts if row.pulse_case]
    (backed,) = [row for row in membership.verdicts if not row.pulse_case]
    assert backed.status == "pass" and backed.derated_width_mm > 20
    assert len(bare) == 2 and all(row.status == "pulse_fusing_failure" for row in bare)
    assert {row.pulse_location for row in bare} == {
        error.location for error in errors if "would fuse" in error.message
    }


def test_pulse_fusing_reports_zero_limit_when_finished_width_reaches_zero() -> None:
    pcb = _straight_pcb(0.08)
    spec = _bank_spec(continuous_a=0.1, duty_cycle=0.001)
    tolerances = TraceWidthToleranceOverrides(default=_order_confirmed(minus_mm=0.1))
    rule = PathAmpacityRule([spec], trace_width_tolerances=tolerances, manufacturer_id="jlcpcb")

    results = rule.check(pcb, _jlcpcb())

    assert len(_width_errors(results)) == 1
    fused = [error for error in results.errors if "would fuse" in error.message]
    (error,) = fused
    assert error.required_value == 0.0
    assert error.actual_value == pytest.approx(PULSE_A)
    assert "0A adiabatic fusing current" in error.message
    assert "0.000mm of 1.0oz copper" in error.message
    assert "minimum finished width (0.080mm nominal effective)" in error.message


class TestTraceClassOverrides:
    @pytest.mark.parametrize(
        "bound",
        [
            {"minus_pct": 1.0},
            {"minus_mm": 0.05},
            {"min_finished_width_mm": 5.45},
        ],
        ids=["minus_pct", "minus_mm", "min_finished_width"],
    )
    def test_an_order_confirmed_minimum_passes_the_one_ounce_bars(self, bound: dict) -> None:
        tolerances = TraceWidthToleranceOverrides(
            trace_classes={"power_bar": _order_confirmed(**bound)}
        )
        rule = PathAmpacityRule(
            [_bank_spec(trace_class="power_bar")],
            trace_width_tolerances=tolerances,
            manufacturer_id="jlcpcb",
        )
        results = rule.check(_matched_bars(), _jlcpcb(1.0))

        assert results.errors == []
        assert results.warnings == []
        record = _screening(rule)
        assert record["trace_class"] == "power_bar"
        assert record["tolerance_source"] == "trace_class"
        assert record["tolerance"] == _order_confirmed(**bound).to_dict()
        assert record["status"] == "pass"
        (element,) = record["elements"]
        assert element["required_width_mm"] == pytest.approx(REQUIRED_1OZ_MM)
        assert element["derated_width_mm"] >= element["required_width_mm"]

    def test_the_order_confirmed_provenance_is_what_a_finding_cites(self) -> None:
        # A confirmed 5.45 mm floor carries the 5.50 mm bars (2 x 5.45 =
        # 10.90 mm >= 10.848 mm) where the profile's -20% would not ...
        floor = _order_confirmed(min_finished_width_mm=5.45)
        tolerances = TraceWidthToleranceOverrides(trace_classes={"power_bar": floor})
        rule = PathAmpacityRule(
            [_bank_spec(trace_class="power_bar")],
            trace_width_tolerances=tolerances,
            manufacturer_id="jlcpcb",
        )
        assert rule.check(_matched_bars(), _jlcpcb(1.0)).errors == []
        (element,) = _screening(rule)["elements"]
        assert element["derated_width_mm"] == pytest.approx(10.90)

        # ... and a finding on that class cites the order, not the page:
        # a 5.50 mm single neck at 13 A is short even before derating.
        spec = _bank_spec(
            trace_class="power_bar",
            continuous_a=13.0,
            pulsed_a=None,
            duty_cycle=None,
            pulse_duration_s=None,
        )
        (error,) = _width_errors(
            PathAmpacityRule(
                [spec], trace_width_tolerances=tolerances, manufacturer_id="jlcpcb"
            ).check(_straight_pcb(BAR_WIDTH_MM), _jlcpcb(1.0))
        )
        assert error.margin_status == MARGIN_NOMINAL_SHORTFALL
        assert (
            f"finished width 5.450mm after min 5.45mm track-width tolerance "
            f"(order confirmed: JLCPCB order 12345 confirmation, retrieved {RETRIEVED})"
        ) in error.message
        assert JLCPCB_PAGE not in error.message

    def test_a_floor_does_not_inflate_a_narrower_single_sided_neck(self) -> None:
        floor = _order_confirmed(min_finished_width_mm=5.45)
        rule = PathAmpacityRule(
            [
                _bank_spec(
                    trace_class="power_bar",
                    continuous_a=5.0,
                    pulsed_a=None,
                    duty_cycle=None,
                    pulse_duration_s=None,
                )
            ],
            trace_width_tolerances=TraceWidthToleranceOverrides(trace_classes={"power_bar": floor}),
            manufacturer_id="jlcpcb",
        )
        # 5.0 mm at 5 A (needs 2.765 mm) passes even at the process bound;
        # the 5.45 mm floor must not be reported as the neck's width.
        results = rule.check(_straight_pcb(5.0), _jlcpcb(1.0))
        assert _width_errors(results) == []
        (element,) = _screening(rule)["elements"]
        assert element["artwork_width_mm"] == 5.0
        assert element["derated_width_mm"] == pytest.approx(4.0)
        assert element["derated_width_mm"] < floor.min_finished_width_mm

    def test_a_floor_does_not_over_derate_a_trunk_wider_than_the_floor(self) -> None:
        floor = _order_confirmed(min_finished_width_mm=5.45)
        rule = PathAmpacityRule(
            [_bank_spec(trace_class="power_bar")],
            trace_width_tolerances=TraceWidthToleranceOverrides(trace_classes={"power_bar": floor}),
            manufacturer_id="jlcpcb",
        )
        # A 20 mm trunk in a class whose bars are 5.50 mm: at the profile's
        # -20% it finishes at 16 mm, clear of the 10.848 mm requirement. Held
        # to the 5.45 mm floor it would fail -- more strictly than the same
        # trunk with no order confirmation at all (Issue #10835).
        results = rule.check(_straight_pcb(20.0), _jlcpcb(1.0))
        assert _width_errors(results) == []
        assert results.warnings == []
        record = _screening(rule)
        assert record["tolerance_source"] == "manufacturer_profile"
        assert record["status"] == "pass"
        (element,) = record["elements"]
        assert element["artwork_width_mm"] == 20.0
        assert element["derated_width_mm"] == pytest.approx(16.0)

    def test_an_inapplicable_order_floor_does_not_credit_artwork_width(self) -> None:
        # 6.00 mm artwork: the class guarantees 5.45 mm; the 8.00 mm order
        # default floor does not apply to it and must not credit 6.00 mm.
        rule = PathAmpacityRule(
            [_bank_spec(trace_class="power_bar")],
            trace_width_tolerances=TraceWidthToleranceOverrides(
                trace_classes={"power_bar": _order_confirmed(min_finished_width_mm=5.45)},
                default=_order_confirmed(min_finished_width_mm=8.0),
            ),
            manufacturer_id="jlcpcb",
        )
        rule.check(_straight_pcb(6.0), _jlcpcb(1.0))
        (element,) = _screening(rule)["elements"]
        assert element["derated_width_mm"] == pytest.approx(5.45)

    def test_an_undeclared_trace_class_fails_closed(self) -> None:
        rule = PathAmpacityRule(
            [_bank_spec(trace_class="power_bar")],
            trace_width_tolerances=TraceWidthToleranceOverrides(
                trace_classes={"signal": _order_confirmed(minus_pct=1.0)}
            ),
            manufacturer_id="jlcpcb",
        )
        results = rule.check(_matched_bars(), _jlcpcb(1.0))

        unknown = [v for v in results.errors if "names trace class 'power_bar'" in v.message]
        assert len(unknown) == 1
        assert unknown[0].severity == "error"
        # Screened at the next available data: the profile's -20%.
        assert _screening(rule)["tolerance_source"] == "manufacturer_profile"
        assert _screening(rule)["status"] == MARGIN_FINISHED_WIDTH_SHORTFALL

    def test_an_order_level_default_overrides_the_profile(self) -> None:
        tolerances = TraceWidthToleranceOverrides(default=_order_confirmed(minus_pct=1.0))
        rule = PathAmpacityRule(
            [_bank_spec()], trace_width_tolerances=tolerances, manufacturer_id="jlcpcb"
        )
        results = rule.check(_matched_bars(), _jlcpcb(1.0))
        assert results.errors == []
        assert _screening(rule)["tolerance_source"] == "order_default"

    def test_a_floor_default_falls_back_to_the_profile_for_a_narrow_neck(self) -> None:
        tolerances = TraceWidthToleranceOverrides(
            default=_order_confirmed(min_finished_width_mm=5.45)
        )
        rule = PathAmpacityRule(
            [_bank_spec(continuous_a=13.0, pulsed_a=None, duty_cycle=None, pulse_duration_s=None)],
            trace_width_tolerances=tolerances,
            manufacturer_id="jlcpcb",
        )
        # A 5.40 mm single neck is below the floor: derated by the profile's
        # -20% to 4.32 mm, never inflated to 5.45 mm.
        rule.check(_straight_pcb(5.4), _jlcpcb(1.0))
        (element,) = _screening(rule)["elements"]
        assert element["derated_width_mm"] == pytest.approx(4.32)


PROFILE = _tolerance(minus_pct=20.0)
FLOOR = _order_confirmed(min_finished_width_mm=5.45)
PROFILE_CLAUSE = (
    f"-20% track-width tolerance (capability page: {JLCPCB_PAGE}, retrieved {RETRIEVED})"
)
FLOOR_CLAUSE = (
    f"min 5.45mm track-width tolerance "
    f"(order confirmed: JLCPCB order 12345 confirmation, retrieved {RETRIEVED})"
)


class TestGoverningBoundAttribution:
    """A finding and a record cite the bound that gave the figure (Issue #10839).

    A ``min_finished_width_mm`` class floor only governs copper at or above
    it. A narrower neck's finished width is the fallback's, so the fallback
    -- with its own provenance -- is what the finding and the record name,
    never the floor entry it superseded. 7.5 A needs 4.838 mm on 1 oz
    external copper.
    """

    def test_a_neck_narrower_than_the_floor_cites_the_profile_not_the_class(self) -> None:
        # 5.0 mm at 7.5 A passes on paper; the profile's -20% gives 4.000 mm,
        # a figure the 5.45 mm floor never produced.
        rule = _floor_class_rule(_dc_spec(7.5, trace_class="power_bar"))
        results = rule.check(_straight_pcb(5.0), _jlcpcb(1.0))

        (error,) = _width_errors(results)
        assert error.severity == "error"
        assert error.margin_status == MARGIN_FINISHED_WIDTH_SHORTFALL
        assert error.actual_value == pytest.approx(4.0)
        assert error.required_value == pytest.approx(4.838, abs=1e-3)
        assert "width 5.000mm" in error.message
        assert f"derated to 4.000mm by {PROFILE_CLAUSE}" in error.message
        assert "order 12345" not in error.message
        record = _screening(rule)
        assert record["trace_class"] == "power_bar"
        assert record["status"] == MARGIN_FINISHED_WIDTH_SHORTFALL
        assert record["tolerance"] == PROFILE.to_dict()
        assert record["tolerance_source"] == "manufacturer_profile"
        (element,) = record["elements"]
        assert element["derated_width_mm"] == pytest.approx(4.0)
        assert (element["tolerance"], element["tolerance_source"]) == (
            PROFILE.to_dict(),
            "manufacturer_profile",
        )

    def test_a_neck_cites_the_order_default_that_derated_it(self) -> None:
        default = _order_confirmed(minus_pct=12.0)
        rule = _floor_class_rule(_dc_spec(7.5, trace_class="power_bar"), default=default)
        results = rule.check(_straight_pcb(5.0), _jlcpcb(1.0))

        (error,) = _width_errors(results)
        assert error.margin_status == MARGIN_FINISHED_WIDTH_SHORTFALL
        assert (
            "derated to 4.400mm by -12% track-width tolerance "
            f"(order confirmed: JLCPCB order 12345 confirmation, retrieved {RETRIEVED})"
        ) in error.message
        assert JLCPCB_PAGE not in error.message
        record = _screening(rule)
        assert record["tolerance"] == default.to_dict()
        assert record["tolerance_source"] == "order_default"
        (element,) = record["elements"]
        assert (element["tolerance"], element["tolerance_source"]) == (
            default.to_dict(),
            "order_default",
        )

    def test_a_floor_order_default_neck_cites_the_profile_that_derated_it(self) -> None:
        # No trace class: the floor is the order default, and a neck below it
        # still takes the profile's figure.
        rule = PathAmpacityRule(
            [_dc_spec(7.5)],
            trace_width_tolerances=TraceWidthToleranceOverrides(default=FLOOR),
            manufacturer_id="jlcpcb",
        )
        results = rule.check(_straight_pcb(5.0), _jlcpcb(1.0))

        (error,) = _width_errors(results)
        assert f"derated to 4.000mm by {PROFILE_CLAUSE}" in error.message
        record = _screening(rule)
        assert (record["tolerance"], record["tolerance_source"]) == (
            PROFILE.to_dict(),
            "manufacturer_profile",
        )

    @pytest.mark.parametrize(
        ("overrides", "trace_class", "source", "governing"),
        [
            (TraceWidthToleranceOverrides(), None, "manufacturer_profile", PROFILE),
            (
                TraceWidthToleranceOverrides(default=_order_confirmed(minus_pct=12.0)),
                None,
                "order_default",
                _order_confirmed(minus_pct=12.0),
            ),
            (
                TraceWidthToleranceOverrides(trace_classes={"power_bar": FLOOR}),
                "power_bar",
                "trace_class",
                FLOOR,
            ),
        ],
        ids=["manufacturer_profile", "order_default", "trace_class"],
    )
    def test_a_single_bound_record_keeps_its_existing_source(
        self, overrides: TraceWidthToleranceOverrides, trace_class, source, governing
    ) -> None:
        # Each bound governing directly, at a width it governs: the record and
        # its one element agree on the bound and where it came from.
        rule = PathAmpacityRule(
            [_dc_spec(7.5, trace_class=trace_class)],
            trace_width_tolerances=overrides,
            manufacturer_id="jlcpcb",
        )
        rule.check(_straight_pcb(5.5), _jlcpcb(1.0))
        record = _screening(rule)
        assert (record["tolerance"], record["tolerance_source"]) == (governing.to_dict(), source)
        (element,) = record["elements"]
        assert (element["tolerance"], element["tolerance_source"]) == (
            governing.to_dict(),
            source,
        )

    def test_a_wide_trunk_cites_the_bound_behind_its_figure(self) -> None:
        # The issue's 20 mm trunk at 18 A (16.184 mm). Main's floor policy
        # holds it to 5.450 mm and the floor is named; under #10835's
        # looser-of-two policy the profile's 16.000 mm is, and the profile is.
        # Either way the figure, verdict and severity are the numeric
        # policy's, and the finding names the bound that gave the figure.
        expected, governing = FLOOR.derated_width_bound(20.0, fallback=PROFILE)
        assert expected == FLOOR.derated_width_mm(20.0, fallback=PROFILE)
        rule = _floor_class_rule(_dc_spec(18.0, trace_class="power_bar"))
        results = rule.check(_straight_pcb(20.0), _jlcpcb(1.0))

        (error,) = _width_errors(results)
        assert error.severity == "error"
        assert error.margin_status == MARGIN_FINISHED_WIDTH_SHORTFALL
        assert error.actual_value == pytest.approx(expected)
        assert error.required_value == pytest.approx(16.184, abs=1e-3)
        assert f"derated to {expected:.3f}mm by {governing.describe()}" in error.message
        source = "trace_class" if governing is FLOOR else "manufacturer_profile"
        record = _screening(rule)
        assert (record["tolerance"], record["tolerance_source"]) == (governing.to_dict(), source)
        (element,) = record["elements"]
        assert element["derated_width_mm"] == pytest.approx(expected)
        assert (element["tolerance"], element["tolerance_source"]) == (
            governing.to_dict(),
            source,
        )

    def test_a_mixed_width_path_names_the_bound_behind_each_figure(self) -> None:
        # 5.0 mm then 5.5 mm in series at 7.5 A: the neck's figure is the
        # profile's 4.000 mm and the bar's is the floor's 5.450 mm.
        rule = _floor_class_rule(_dc_spec(7.5, trace_class="power_bar"))
        results = rule.check(_neck_then_bar_pcb(5.0, 5.5), _jlcpcb(1.0))

        (error,) = _width_errors(results)
        assert error.severity == "error"
        assert error.margin_status == MARGIN_FINISHED_WIDTH_SHORTFALL
        assert "width 5.000mm" in error.message
        assert f"derated to 4.000mm by {PROFILE_CLAUSE}" in error.message
        record = _screening(rule)
        # The record's own tolerance is the one behind the element that
        # decides its status ...
        assert record["status"] == MARGIN_FINISHED_WIDTH_SHORTFALL
        assert (record["tolerance"], record["tolerance_source"]) == (
            PROFILE.to_dict(),
            "manufacturer_profile",
        )
        # ... and each element names the bound behind its own figure.
        neck, bar = record["elements"]
        assert (neck["artwork_width_mm"], bar["artwork_width_mm"]) == (5.0, 5.5)
        assert neck["derated_width_mm"] == pytest.approx(4.0)
        assert neck["status"] == MARGIN_FINISHED_WIDTH_SHORTFALL
        assert (neck["tolerance"], neck["tolerance_source"]) == (
            PROFILE.to_dict(),
            "manufacturer_profile",
        )
        assert bar["derated_width_mm"] == pytest.approx(5.45)
        assert bar["status"] == "pass"
        assert (bar["tolerance"], bar["tolerance_source"]) == (FLOOR.to_dict(), "trace_class")

    def test_a_group_whose_layers_differ_names_the_bound_behind_each_layer(self) -> None:
        # F.Cu 5.0 mm (the profile's 4.000 mm) in parallel with B.Cu 6.0 mm
        # (the floor's 5.450 mm, the width the bars are confirmed at): one
        # group element, two bounds behind its two figures.
        rule = _floor_class_rule(_bank_spec(trace_class="power_bar"))
        results = rule.check(_matched_bars(5.0, back_width=6.0), _jlcpcb(1.0))

        (error,) = _width_errors(results)
        assert error.margin_status == MARGIN_FINISHED_WIDTH_SHORTFALL
        assert "derated to F.Cu 4.000mm + B.Cu 5.450mm = 9.450mm" in error.message
        assert (
            f"derated by {PROFILE_CLAUSE} on F.Cu, {FLOOR_CLAUSE} on B.Cu, "
            "providing 87% of the requirement"
        ) in error.message
        (element,) = _screening(rule)["elements"]
        # The layer reduced the most (F.Cu, to 80 %) speaks for the element ...
        assert (element["tolerance"], element["tolerance_source"]) == (
            PROFILE.to_dict(),
            "manufacturer_profile",
        )
        # ... and each member names the bound behind its own figure.
        assert [
            (m["layer"], m["derated_width_mm"], m["tolerance_source"]) for m in element["members"]
        ] == [
            ("F.Cu", 4.0, "manufacturer_profile"),
            ("B.Cu", 5.45, "trace_class"),
        ]
        assert [m["tolerance"] for m in element["members"]] == [PROFILE.to_dict(), FLOOR.to_dict()]

    def test_a_group_whose_layers_share_a_bound_keeps_one_clause(self) -> None:
        # 6.0 mm bars at 14 A (11.443 mm): 12.0 mm passes on paper, 2 x 5.45
        # mm does not, and both figures are the floor's.
        rule = _floor_class_rule(_dc_spec(14.0, trace_class="power_bar"))
        results = rule.check(_matched_bars(6.0), _jlcpcb(1.0))

        (error,) = _width_errors(results)
        assert error.margin_status == MARGIN_FINISHED_WIDTH_SHORTFALL
        assert "derated to F.Cu 5.450mm + B.Cu 5.450mm = 10.900mm" in error.message
        assert f"derated by {FLOOR_CLAUSE}, providing 95% of the requirement" in error.message
        assert " on F.Cu" not in error.message
        (element,) = _screening(rule)["elements"]
        assert (element["tolerance"], element["tolerance_source"]) == (
            FLOOR.to_dict(),
            "trace_class",
        )
        assert all(m["tolerance_source"] == "trace_class" for m in element["members"])

    def test_an_operating_case_record_cites_the_bound_behind_its_figure(self) -> None:
        # The documented shared feed is 2.5 mm, below the class floor: for
        # the combined 4 A its finished width is the profile's 2.000 mm.
        pcb = PCB.create(width=200, height=120, center=False)
        for ref, x, y in (("J1", 20, 50), ("J2", 120, 50), ("U3", 60, 70)):
            _add_pad_footprint(pcb, ref=ref, x=x, y=y, net=NET)
        pcb.add_trace(("J1", "1"), (60, 50), width=2.5, layer="F.Cu", net=NET)
        pcb.add_trace((60, 50), ("J2", "1"), width=1.0, layer="F.Cu", net=NET)
        pcb.add_trace((60, 50), ("U3", "1"), width=1.0, layer="F.Cu", net=NET)
        load = _dc_spec(
            2.0, name="VOUT_LOAD", trace_class="power_bar", sink=PathEndpoint("J2", "1")
        )
        hold = _dc_spec(
            2.0, name="VOUT_HOLDUP", trace_class="power_bar", sink=PathEndpoint("U3", "1")
        )
        case = OperatingCase(
            "load+holdup",
            (CaseContribution("VOUT_LOAD", 2.0), CaseContribution("VOUT_HOLDUP", 2.0)),
        )
        rule = PathAmpacityRule(
            [load, hold],
            cases=[case],
            trace_width_tolerances=TraceWidthToleranceOverrides(trace_classes={"power_bar": FLOOR}),
            manufacturer_id="jlcpcb",
        )
        results = rule.check(pcb, _jlcpcb())

        (error,) = results.errors
        assert error.margin_status == MARGIN_FINISHED_WIDTH_SHORTFALL
        assert error.message.endswith(f"derated to 2.000mm by {PROFILE_CLAUSE}")
        records = [s for s in rule.screenings if s.get("case") == "load+holdup"]
        assert sorted(r["path"] for r in records) == ["VOUT_HOLDUP", "VOUT_LOAD"]
        for record in records:
            assert record["trace_class"] == "power_bar"
            assert (record["tolerance"], record["tolerance_source"]) == (
                PROFILE.to_dict(),
                "manufacturer_profile",
            )
            (element,) = record["elements"]
            assert (element["tolerance"], element["tolerance_source"]) == (
                PROFILE.to_dict(),
                "manufacturer_profile",
            )


class TestUnsupportedToleranceData:
    @pytest.mark.parametrize("manufacturer", ["oshpark", "pcbway", "seeed", "flashpcb"])
    def test_a_fab_without_data_warns_and_checks_nominal_only(self, manufacturer: str) -> None:
        rules = get_profile(manufacturer).get_design_rules(2, 1.0)
        rule = PathAmpacityRule([_bank_spec()], manufacturer_id=manufacturer)
        results = rule.check(_matched_bars(), rules)

        # 11.0 mm is a nominal pass; JLCPCB's -20% was not borrowed.
        assert _width_errors(results) == []
        (warning,) = results.warnings
        assert warning.severity == "warning"
        assert f"unsupported/unavailable for manufacturer {manufacturer!r}" in warning.message
        assert "nominal artwork width checked only" in warning.message
        assert warning.items == ("BANK", NET)
        record = _screening(rule)
        assert record["tolerance"] is None
        assert record["tolerance_source"] is None
        (element,) = record["elements"]
        assert element["derated_width_mm"] == pytest.approx(11.0)

    def test_a_fab_without_data_still_finds_a_nominal_shortfall(self) -> None:
        rules = get_profile("oshpark").get_design_rules(2, 1.0)
        rule = PathAmpacityRule([_bank_spec()], manufacturer_id="oshpark")
        results = rule.check(_straight_pcb(BAR_WIDTH_MM), rules)
        assert [v.margin_status for v in results.errors] == [MARGIN_NOMINAL_SHORTFALL]

    def test_a_sidecar_default_silences_the_warning(self) -> None:
        rules = get_profile("oshpark").get_design_rules(2, 1.0)
        rule = PathAmpacityRule(
            [_bank_spec()],
            trace_width_tolerances=TraceWidthToleranceOverrides(
                default=_order_confirmed(minus_pct=1.0)
            ),
            manufacturer_id="oshpark",
        )
        results = rule.check(_matched_bars(), rules)
        assert results.warnings == []
        assert _width_errors(results) == []

    def test_bare_design_rules_keep_nominal_only_behaviour_silently(self) -> None:
        rule = PathAmpacityRule([_bank_spec()])
        results = rule.check(_matched_bars(), _bare())
        assert results.errors == []
        assert results.warnings == []
        assert _screening(rule)["tolerance"] is None

    def test_the_warning_is_per_resolved_path(self) -> None:
        rules = get_profile("oshpark").get_design_rules(2, 1.0)
        specs = [
            _bank_spec("BANK"),
            _bank_spec(
                "BANK2", continuous_a=0.01, pulsed_a=None, duty_cycle=None, pulse_duration_s=None
            ),
        ]
        results = PathAmpacityRule(specs, manufacturer_id="oshpark").check(_matched_bars(), rules)
        assert sorted(w.items[0] for w in results.warnings) == ["BANK", "BANK2"]

    def test_apply_trace_width_tolerance_false_keeps_the_gate_nominal(self) -> None:
        # ``route-link`` sizes links to the nominal requirement; its commit
        # gate must not reject them at the finished bound, nor warn.
        rule = PathAmpacityRule(
            [_bank_spec()], manufacturer_id="jlcpcb", apply_trace_width_tolerance=False
        )
        results = rule.check(_matched_bars(), _jlcpcb(1.0))
        assert results.errors == []
        assert results.warnings == []
        assert _screening(rule)["tolerance"] is None
        (error,) = _width_errors(rule.check(_straight_pcb(BAR_WIDTH_MM), _jlcpcb(1.0)))
        assert error.margin_status == MARGIN_NOMINAL_SHORTFALL


# --------------------------------------------------------------------------
# Every geometry kind is screened the same way
# --------------------------------------------------------------------------


class TestMixedWeightParallelGroup:
    def test_each_layer_is_derated_against_its_own_requirement(self) -> None:
        pcb = _straight_pcb(8.0, layers=4)
        pcb.add_trace(("J1", "1"), ("J2", "1"), width=8.0, layer="In1.Cu", net=NET)
        rules = _jlcpcb(1.0, layers=4)
        spec = _bank_spec(continuous_a=11.0, pulsed_a=None, duty_cycle=None, pulse_duration_s=None)
        required_ext = width_for_current(11.0, copper_weight_oz=1.0, layer="external")
        required_int = width_for_current(11.0, copper_weight_oz=0.5, layer="internal")
        # 8 mm of 1 oz external plus 8 mm of 0.5 oz inner copper: the shares
        # sum past 1 nominally (1.162) and fall short derated (0.930).
        assert 1.0 < 8.0 / required_ext + 8.0 / required_int < 1.25
        rule = PathAmpacityRule([spec], manufacturer_id="jlcpcb")
        results = rule.check(pcb, rules)

        (error,) = _width_errors(results)
        assert error.margin_status == MARGIN_FINISHED_WIDTH_SHORTFALL
        assert (
            f"requires per layer (IPC-2221): F.Cu {required_ext:.3f}mm (1oz external); "
            f"In1.Cu {required_int:.3f}mm (0.5oz internal)"
        ) in error.message
        assert "mixed copper weights" in error.message
        (element,) = _screening(rule)["elements"]
        assert element["required_width_mm"] is None
        assert element["copper_weight_oz"] is None
        assert element["layer_class"] is None
        assert element["capacity"] == pytest.approx(8.0 / required_ext + 8.0 / required_int)
        assert element["derated_capacity"] == pytest.approx(
            0.8 * (8.0 / required_ext + 8.0 / required_int)
        )
        assert {m["layer"]: m["copper_weight_oz"] for m in element["members"]} == {
            "F.Cu": 1.0,
            "In1.Cu": 0.5,
        }
        assert all(m["derated_width_mm"] == pytest.approx(6.4) for m in element["members"])


class TestCapJoint:
    def test_the_pinch_is_screened_at_finished_width(self) -> None:
        # Reuse the via-group fixture: the F.Cu feeder is replaced by two
        # 0.4 mm tracks whose round caps meet across a 25 um gap, so the
        # narrowest copper is the joint's common chord.
        pcb = tripled()
        pcb.remove_segments([next(s for s in pcb.segments if s.layer == "F.Cu")])
        pinch_y = 41.2
        gap = 0.025
        pcb.add_trace((30, 10), (30, pinch_y - gap / 2), width=0.4, layer="F.Cu", net="P")
        pcb.add_trace((30, 44.8), (30, pinch_y + gap / 2), width=0.4, layer="F.Cu", net="P")
        # 1.8 A needs 0.338 mm on 2 oz external copper: 0.4 mm passes
        # nominally, 0.32 mm does not.
        spec = _row_spec(1.8)
        rules = _jlcpcb(2.0, layers=4)
        rule = PathAmpacityRule([spec], manufacturer_id="jlcpcb")
        results = rule.check(pcb, rules)

        at_pinch = [v for v in results.errors if v.location == (30, pinch_y)]
        assert at_pinch
        assert {v.margin_status for v in at_pinch} == {MARGIN_FINISHED_WIDTH_SHORTFALL}
        joints = [e for e in _screening(rule, "force")["elements"] if e["kind"] == "joint"]
        assert joints
        assert all("segment_uuid" not in e for e in joints)
        chord = (0.4**2 - gap**2) ** 0.5
        assert all(e["artwork_width_mm"] == pytest.approx(chord) for e in joints)
        assert all(e["derated_width_mm"] == pytest.approx(0.8 * chord) for e in joints)


class TestOperatingCaseElement:
    def test_shared_copper_is_screened_at_the_strictest_tolerance(self) -> None:
        # The documented shared feed: both paths cross J1.1 -> the junction.
        # 2.5 mm carries 4 A nominally (2.033 mm) but not at -20% (2.0 mm).
        pcb = PCB.create(width=200, height=120, center=False)
        for ref, x, y in (("J1", 20, 50), ("J2", 120, 50), ("U3", 60, 70)):
            _add_pad_footprint(pcb, ref=ref, x=x, y=y, net=NET)
        pcb.add_trace(("J1", "1"), (60, 50), width=2.5, layer="F.Cu", net=NET)
        pcb.add_trace((60, 50), ("J2", "1"), width=1.0, layer="F.Cu", net=NET)
        pcb.add_trace((60, 50), ("U3", "1"), width=1.0, layer="F.Cu", net=NET)
        load = _bank_spec(
            "VOUT_LOAD",
            continuous_a=2.0,
            pulsed_a=None,
            duty_cycle=None,
            pulse_duration_s=None,
            sink=PathEndpoint("J2", "1"),
        )
        hold = _bank_spec(
            "VOUT_HOLDUP",
            continuous_a=2.0,
            pulsed_a=None,
            duty_cycle=None,
            pulse_duration_s=None,
            sink=PathEndpoint("U3", "1"),
        )
        case = OperatingCase(
            "load+holdup",
            (CaseContribution("VOUT_LOAD", 2.0), CaseContribution("VOUT_HOLDUP", 2.0)),
        )

        nominal = PathAmpacityRule([load, hold], cases=[case]).check(pcb, _bare())
        assert nominal.errors == []

        rule = PathAmpacityRule([load, hold], cases=[case], manufacturer_id="jlcpcb")
        results = rule.check(pcb, _jlcpcb())
        (error,) = results.errors
        assert error.severity == "error"
        assert error.margin_status == MARGIN_FINISHED_WIDTH_SHORTFALL
        assert error.message.startswith(
            "Operating case 'load+holdup' (VOUT_LOAD +2A, VOUT_HOLDUP +2A): trace on F.Cu passes nominal artwork width but fails at the finished-width lower bound for combined 4A: "
        )
        assert "width 2.500mm, requires 2.033mm (IPC-2221, 1oz external); derated to 2.000mm" in (
            error.message
        )
        assert error.actual_value == pytest.approx(2.0)
        records = [s for s in rule.screenings if s.get("case") == "load+holdup"]
        assert sorted(r["path"] for r in records) == ["VOUT_HOLDUP", "VOUT_LOAD"]
        for record in records:
            assert record["case_current_a"] == pytest.approx(4.0)
            assert record["status"] == MARGIN_FINISHED_WIDTH_SHORTFALL
            (element,) = record["elements"]
            assert element["location"] == [40.0, 50.0]
            assert element["segment_uuid"] == next(s.uuid for s in pcb.segments if s.width == 2.5)
            assert element["required_width_mm"] == pytest.approx(2.033, abs=1e-3)

    def test_a_class_confirmed_minimum_clears_the_shared_feed(self) -> None:
        pcb = PCB.create(width=200, height=120, center=False)
        for ref, x, y in (("J1", 20, 50), ("J2", 120, 50), ("U3", 60, 70)):
            _add_pad_footprint(pcb, ref=ref, x=x, y=y, net=NET)
        pcb.add_trace(("J1", "1"), (60, 50), width=2.5, layer="F.Cu", net=NET)
        pcb.add_trace((60, 50), ("J2", "1"), width=1.0, layer="F.Cu", net=NET)
        pcb.add_trace((60, 50), ("U3", "1"), width=1.0, layer="F.Cu", net=NET)
        load = _bank_spec(
            "VOUT_LOAD",
            continuous_a=2.0,
            pulsed_a=None,
            duty_cycle=None,
            pulse_duration_s=None,
            trace_class="power_bar",
            sink=PathEndpoint("J2", "1"),
        )
        hold = _bank_spec(
            "VOUT_HOLDUP",
            continuous_a=2.0,
            pulsed_a=None,
            duty_cycle=None,
            pulse_duration_s=None,
            trace_class="power_bar",
            sink=PathEndpoint("U3", "1"),
        )
        case = OperatingCase(
            "load+holdup",
            (CaseContribution("VOUT_LOAD", 2.0), CaseContribution("VOUT_HOLDUP", 2.0)),
        )
        rule = PathAmpacityRule(
            [load, hold],
            cases=[case],
            trace_width_tolerances=TraceWidthToleranceOverrides(
                trace_classes={"power_bar": _order_confirmed(minus_pct=10.0)}
            ),
            manufacturer_id="jlcpcb",
        )
        # 2.25 mm >= 2.033 mm: the confirmed -10% carries the combined 4 A.
        results = rule.check(pcb, _jlcpcb())
        assert results.errors == []
        assert not any(s.get("case") for s in rule.screenings)


class TestButtressWireCredit:
    def test_only_the_pcb_copper_is_derated_the_wire_credit_is_not(self) -> None:
        # 13 mm of 1 oz copper plus a placed 16 AWG wire (37.4 mm of
        # equivalent width) on a 37 A trunk: the copper needs 43.722 mm, so
        # the wired stretch clears it only with the credit added whole --
        # derating the wire too would leave 40.3 mm.
        pcb, wires = _wired_trunk(trace_width=13.0)
        spec = _force_spec(37.0)
        rules = _jlcpcb(1.0, layers=4)
        legs = ReinforcementIncompleteRule(specs=[spec], wires=wires).fully_wired_legs(pcb, rules)
        credit = 37.4
        assert 0.8 * 13.0 + 0.8 * credit < 43.722 < 0.8 * 13.0 + credit

        rule = PathAmpacityRule([spec], wired_legs=legs, manufacturer_id="jlcpcb")
        results = rule.check(pcb, rules)

        # The bare hole-to-pad stubs fail nominally; the wired span does not.
        wired = [e for e in _screening(rule, "FORCE")["elements"] if e["wire_credit_mm"]]
        assert len(wired) == 1
        (track,) = pcb.segments
        assert track.uuid
        assert {e["segment_uuid"] for e in _screening(rule, "FORCE")["elements"]} == {track.uuid}
        (span,) = wired
        assert span["wire_credit_mm"] == pytest.approx(credit, abs=0.1)
        assert span["artwork_width_mm"] == 13.0
        assert span["derated_width_mm"] == pytest.approx(0.8 * 13.0 + span["wire_credit_mm"])
        assert span["required_width_mm"] == pytest.approx(43.722, abs=1e-2)
        assert span["status"] == "pass"
        assert all(
            v.margin_status == MARGIN_NOMINAL_SHORTFALL and "AWG wire" not in v.message
            for v in results.errors
        )
        assert {tuple(v.location) for v in results.errors} == {
            tuple(e["location"])
            for e in _screening(rule, "FORCE")["elements"]
            if not e["wire_credit_mm"]
        }


# --------------------------------------------------------------------------
# DRCChecker threading
# --------------------------------------------------------------------------


class TestThroughDRCChecker:
    def test_the_checker_names_the_manufacturer_and_records_screenings(self) -> None:
        checker = DRCChecker(_matched_bars(), layers=2, current_path_specs=[_bank_spec()])
        results = checker.check_path_ampacity()
        (error,) = results.errors
        assert error.margin_status == MARGIN_FINISHED_WIDTH_SHORTFALL
        assert "for manufacturer" not in error.message
        assert checker.path_ampacity_screenings[0]["status"] == MARGIN_FINISHED_WIDTH_SHORTFALL

    def test_the_checker_threads_sidecar_overrides(self) -> None:
        checker = DRCChecker(
            _matched_bars(),
            layers=2,
            current_path_specs=[_bank_spec(trace_class="power_bar")],
            trace_width_tolerances=TraceWidthToleranceOverrides(
                trace_classes={"power_bar": _order_confirmed(minus_pct=1.0)}
            ),
        )
        assert checker.check_path_ampacity().errors == []
        assert checker.path_ampacity_screenings[0]["tolerance_source"] == "trace_class"

    def test_screening_locations_follow_the_findings_frame(self, monkeypatch) -> None:
        # ``_absolutize`` shifts findings to sheet coordinates; the records
        # describing the same copper must shift with them.
        monkeypatch.setattr(PCB, "board_origin", property(lambda self: (100.0, 200.0)))
        checker = DRCChecker(_matched_bars(), layers=2, current_path_specs=[_bank_spec()])
        results = checker.check_path_ampacity()
        (error,) = results.errors
        (element,) = checker.path_ampacity_screenings[0]["elements"]
        assert element["location"] == list(error.location)
        assert error.location == (170.0, 250.0)

    def test_a_nominal_only_gate_is_available(self) -> None:
        checker = DRCChecker(
            _matched_bars(),
            layers=2,
            current_path_specs=[_bank_spec()],
            apply_trace_width_tolerance=False,
        )
        assert checker.check_path_ampacity().errors == []


# --------------------------------------------------------------------------
# Doc/code coupling: the published sidecar example
# --------------------------------------------------------------------------

CLI_MD = Path(__file__).resolve().parents[1] / "docs" / "reference" / "cli.md"
TOLERANCE_HEADING = "##### Finished trace-width tolerance"


def _tolerance_section() -> str:
    """The published finished-width subsection, to the next peer heading."""
    text = CLI_MD.read_text(encoding="utf-8")
    match = re.search(
        rf"^{re.escape(TOLERANCE_HEADING)}[^\n]*\n(.*?)(?=^#{{1,5}} |\Z)",
        text,
        re.MULTILINE | re.DOTALL,
    )
    assert match, "the finished trace-width tolerance subsection is missing"
    return match.group(1)


def test_published_sidecar_parses_and_its_claims_are_what_the_checker_reports() -> None:
    (block,) = re.findall(r"```json\n(.*?)\n```", _tolerance_section(), re.DOTALL)
    sidecar = parse_current_path_sidecar(json.loads(block))
    (spec,) = sidecar.specs
    assert spec.name == "VBUS_BANK" and spec.trace_class == "power_bar"
    assert spec.thermal_design_current().current_a == pytest.approx(RMS_A)
    assert sidecar.trace_width_tolerances.default == TraceWidthTolerance(
        minus_pct=15.0,
        source="https://example-fab.example/capabilities",
        basis="capability_page",
        retrieved=RETRIEVED,
    )
    assert sidecar.trace_width_tolerances.trace_classes == {
        "power_bar": TraceWidthTolerance(
            min_finished_width_mm=5.45,
            source="JLCPCB order 12345 confirmation",
            basis="order_confirmed",
            retrieved=RETRIEVED,
        )
    }

    # The documented numbers: at the profile's -20% the bars pass on paper
    # at 1 oz and fail finished ...
    bars = _matched_bars(net="/VBUS")
    rule = PathAmpacityRule(
        [_bank_spec("VBUS_BANK", trace_class="power_bar", net_name="/VBUS")],
        manufacturer_id="jlcpcb",
    )
    (error,) = _width_errors(rule.check(bars, _jlcpcb(1.0)))
    assert error.margin_status == MARGIN_FINISHED_WIDTH_SHORTFALL
    assert "11.000mm" in error.message and "8.800mm" in error.message
    # ... and the class's confirmed 5.45 mm floor (2 x 5.45 = 10.90 mm) carries them.
    confirmed = PathAmpacityRule(
        sidecar.specs,
        trace_width_tolerances=sidecar.trace_width_tolerances,
        manufacturer_id="jlcpcb",
    )
    assert confirmed.check(bars, _jlcpcb(1.0)).errors == []
    record = _screening(confirmed, "VBUS_BANK")
    assert record["tolerance_source"] == "trace_class"
    (element,) = record["elements"]
    assert element["derated_width_mm"] == pytest.approx(10.90)

    text = " ".join(_tolerance_section().split())
    for token in ("13.47 A RMS", "10.848 mm", "8.80 mm", "2 × 5.50 = 11.0 mm"):
        assert token in text, token
