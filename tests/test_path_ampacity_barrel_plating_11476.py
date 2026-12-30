"""Order-confirmed minimum hole-wall copper for plated-barrel screening (Issue #11476).

A fabricator's published *average* hole-wall copper is not a guaranteed local
minimum, and its lower finished-bore tolerance shrinks the barrel
independently of the plating. These tests pin the three sensitivity cases of
the report -- a 3.00 mm nominal bore finishing at 2.92 mm carrying
7.348469 A RMS at 20, 18 and 17 um -- and everything that must distinguish
them: the model and its fail-closed validation, the JLCPCB profile and the
fabricators without wall data, the sidecar override and its precedence, the
rule's findings and structured records, and the CLI output.
"""

from __future__ import annotations

import dataclasses
import inspect
import json
from pathlib import Path

import pytest

from kicad_tools.manufacturers import (
    BARREL_PLATING_BASES,
    BarrelPlatingSpec,
    load_barrel_plating,
    load_design_rules_from_yaml,
)
from kicad_tools.physics.ampacity import (
    VIA_PLATING_THICKNESS_MM,
    RailSpan,
    via_barrel_current_capacity,
    via_row_current_sharing,
)
from kicad_tools.router.current_paths import (
    BarrelPlatingDeclarationError,
    CaseContribution,
    ExternalConductor,
    LayerChange,
    LoopSection,
    OperatingCase,
    OperatingLoop,
    PathEndpoint,
    dump_current_path_specs,
    parse_current_path_sidecar,
)
from kicad_tools.schema.pcb import PCB
from kicad_tools.validate.rules.path_ampacity import PathAmpacityRule
from tests.test_path_ampacity_check import (
    _add_pad_footprint,
    _design_rules_2oz,
    _tie_bar_pcb,
    _trunk_spec,
)
from tests.test_path_ampacity_row_sharing import (
    _ROW_PCB_SHEET,
    CURRENT,
    FIRST,
    ROW_PITCH,
    _row_pcb,
)

#: The report's isolated branch (A RMS) and the capacities it quotes (A).
CURRENT_A = 7.348469
NOMINAL_BORE_MM = 3.00
BORE_MINUS_MM = 0.08
CAPACITY_20UM = 7.988488
CAPACITY_18UM = 7.397349
CAPACITY_17UM = 7.095318
JLCPCB_SOURCE = "https://jlcpcb.com/capabilities/pcb-capabilities/"


def _min_wall(wall_um: float, **kwargs) -> BarrelPlatingSpec:
    """An order-confirmed minimum local hole-wall copper."""
    return BarrelPlatingSpec(
        min_wall_um=wall_um,
        basis="order_confirmed",
        source="order 2026-1202 confirmation",
        retrieved="2026-12-02",
        **kwargs,
    )


def _rules(barrel_plating: BarrelPlatingSpec | None = None):
    return dataclasses.replace(_design_rules_2oz(), barrel_plating=barrel_plating)


def _pth_pcb(drill: float = NOMINAL_BORE_MM) -> PCB:
    """J1 -F.Cu-> one plated barrel -B.Cu-> J2: a single layer transfer."""
    pcb = PCB.create(width=200, height=120, center=False)
    _add_pad_footprint(pcb, ref="J1", x=20, y=50, net="NET1")
    _add_pad_footprint(pcb, ref="J2", x=120, y=50, net="NET1")
    pcb.add_trace(("J1", "1"), (60, 50), width=8.0, layer="F.Cu", net="NET1")
    pcb.add_trace((60, 50), ("J2", "1"), width=8.0, layer="B.Cu", net="NET1")
    pcb.add_via(60, 50, size=drill + 0.4, drill=drill, net="NET1")
    return pcb


def _run(
    *,
    drill: float = NOMINAL_BORE_MM,
    profile: BarrelPlatingSpec | None = None,
    sidecar: BarrelPlatingSpec | None = None,
    manufacturer_id: str | None = "jlcpcb",
    current_a: float = CURRENT_A,
):
    spec = dataclasses.replace(_trunk_spec(current_a), continuous_a=current_a)
    rule = PathAmpacityRule(specs=[spec], manufacturer_id=manufacturer_id, barrel_plating=sidecar)
    results = rule.check(_pth_pcb(drill), _rules(profile))
    return rule, results


def _jlcpcb_profile() -> BarrelPlatingSpec:
    profile = load_barrel_plating("jlcpcb")
    assert profile is not None
    return profile


def _capacity_findings(results):
    return [v for v in results.violations if "combined capacity" in v.message]


def _guarantee_warnings(results):
    return [v for v in results.violations if "is not guaranteed" in v.message]


def _transfer(rule: PathAmpacityRule) -> dict:
    (record,) = rule.screenings
    (transfer,) = record["barrel_transfers"]
    return transfer


# --------------------------------------------------------------------------
# The model
# --------------------------------------------------------------------------


class TestBarrelPlatingSpec:
    def test_minimum_wall_is_a_confirmed_minimum(self):
        spec = _min_wall(18.0, bore_minus_mm=0.08)
        assert spec.wall_kind == "minimum"
        assert spec.guarantee == "confirmed_minimum"
        assert spec.wall_um == 18.0
        assert spec.plating_mm == pytest.approx(0.018)
        assert spec.bore_minus_mm == 0.08

    def test_average_wall_leaves_the_guarantee_unknown(self):
        spec = BarrelPlatingSpec(
            average_wall_um=18.0,
            basis="capability_page",
            source=JLCPCB_SOURCE,
            retrieved="2026-12-02",
        )
        assert spec.wall_kind == "average"
        assert spec.guarantee == "unknown"
        assert spec.bore_minus_mm is None

    @pytest.mark.parametrize(
        "kwargs, message",
        [
            ({"source": ""}, "source"),
            ({"retrieved": ""}, "retrieved"),
            ({"retrieved": "02/12/2026"}, "YYYY-MM-DD"),
            ({"basis": "guess"}, "basis"),
            ({"min_wall_um": None}, "exactly one"),
            ({"average_wall_um": 18.0}, "exactly one"),
            ({"min_wall_um": 0.0}, "positive"),
            ({"min_wall_um": -1.0}, "positive"),
            ({"min_wall_um": float("nan")}, "finite"),
            ({"min_wall_um": float("inf")}, "finite"),
            ({"min_wall_um": True}, "finite"),
            ({"bore_minus_mm": -0.01}, "negative"),
            ({"bore_minus_mm": float("nan")}, "finite"),
        ],
    )
    def test_fails_closed(self, kwargs, message):
        base = {
            "min_wall_um": 18.0,
            "basis": "order_confirmed",
            "source": "order confirmation",
            "retrieved": "2026-12-02",
        }
        with pytest.raises(ValueError, match=message):
            BarrelPlatingSpec(**{**base, **kwargs})

    def test_from_dict_rejects_unknown_keys_and_non_objects(self):
        good = {
            "min_wall_um": 18.0,
            "basis": "order_confirmed",
            "source": "order",
            "retrieved": "2026-12-02",
        }
        assert BarrelPlatingSpec.from_dict(good, where="x").min_wall_um == 18.0
        with pytest.raises(ValueError, match="unsupported key.*min_wall"):
            BarrelPlatingSpec.from_dict({**good, "min_wall": 1}, where="sidecar")
        with pytest.raises(ValueError, match="must be an object"):
            BarrelPlatingSpec.from_dict([1], where="sidecar")
        with pytest.raises(ValueError, match="sidecar: .*source"):
            BarrelPlatingSpec.from_dict(
                {k: v for k, v in good.items() if k != "source"}, where="sidecar"
            )

    def test_round_trips_through_a_dict(self):
        spec = _min_wall(17.0, bore_minus_mm=0.0, label="order 7")
        assert BarrelPlatingSpec.from_dict(spec.to_dict(), where="x") == spec
        assert BARREL_PLATING_BASES == ("capability_page", "order_confirmed")


class TestProfiles:
    @pytest.mark.parametrize("manufacturer", ["jlcpcb", "jlcpcb_tier1"])
    def test_jlcpcb_publishes_an_average_and_a_bore_tolerance(self, manufacturer):
        spec = load_barrel_plating(manufacturer)
        assert spec is not None
        assert (spec.average_wall_um, spec.min_wall_um) == (18.0, None)
        assert spec.bore_minus_mm == 0.08
        assert spec.basis == "capability_page"
        assert spec.source == JLCPCB_SOURCE
        assert spec.guarantee == "unknown"
        for rules in load_design_rules_from_yaml(manufacturer).values():
            assert rules.barrel_plating == spec

    @pytest.mark.parametrize("manufacturer", ["oshpark", "pcbway", "seeed", "flashpcb"])
    def test_other_fabricators_never_borrow_jlcpcb_numbers(self, manufacturer):
        assert load_barrel_plating(manufacturer) is None
        for rules in load_design_rules_from_yaml(manufacturer).values():
            assert rules.barrel_plating is None

    def test_unknown_manufacturer_has_no_data(self):
        assert load_barrel_plating("no-such-fab") is None

    def test_design_rules_keeps_barrel_plating_position_and_serializes_it(self):
        # Keep the original positional index when new fields are added. Read the
        # constructor: ``dataclasses.fields`` also counts keyword-only fields.
        positional = [
            p.name
            for p in inspect.signature(type(_design_rules_2oz())).parameters.values()
            if p.kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
        ]
        assert positional[44] == "barrel_plating"
        assert _design_rules_2oz().to_dict()["barrel_plating"] is None
        spec = _jlcpcb_profile()
        assert _rules(spec).to_dict()["barrel_plating"] == spec.to_dict()


class TestSidecar:
    def test_parse_and_dump_round_trip(self):
        spec = _min_wall(18.0, bore_minus_mm=0.0)
        payload = dump_current_path_specs([_trunk_spec()], barrel_plating=spec)
        assert payload["barrel_plating"] == spec.to_dict()
        assert parse_current_path_sidecar(json.loads(json.dumps(payload))).barrel_plating == spec

    def test_section_is_omitted_when_absent(self):
        payload = dump_current_path_specs([_trunk_spec()])
        assert "barrel_plating" not in payload
        assert parse_current_path_sidecar(payload).barrel_plating is None

    def test_malformed_section_is_a_declaration_error(self):
        payload = dump_current_path_specs([_trunk_spec()])
        payload["barrel_plating"] = {"min_wall_um": 18.0, "basis": "order_confirmed"}
        with pytest.raises(ValueError, match="current-paths sidecar 'barrel_plating'"):
            parse_current_path_sidecar(payload)

    def test_layer_change_defaults_keep_the_zero_argument_figure(self):
        change = LayerChange(
            position=(0.0, 0.0),
            from_layer="F.Cu",
            to_layer="B.Cu",
            vias=(((0.0, 0.0), NOMINAL_BORE_MM, 3.4),),
        )
        assert change.current_capacity_a() == pytest.approx(
            via_barrel_current_capacity(NOMINAL_BORE_MM)
        )
        assert change.current_capacity_a(
            plating_mm=0.018, bore_minus_mm=BORE_MINUS_MM
        ) == pytest.approx(CAPACITY_18UM, abs=1e-6)
        assert change.current_capacity_a(bore_minus_mm=10.0) == 0.0


# --------------------------------------------------------------------------
# The three sensitivity cases of the report
# --------------------------------------------------------------------------


class TestSensitivityCases:
    def test_issue_numbers_reproduce(self):
        for wall_um, capacity in ((20, CAPACITY_20UM), (18, CAPACITY_18UM), (17, CAPACITY_17UM)):
            got = via_barrel_current_capacity(2.92, delta_t_c=10, plating_mm=wall_um / 1000)
            assert got == pytest.approx(capacity, abs=1e-6)

    def test_model_default_without_wall_data_is_explicit(self):
        """No profile or sidecar wall data: 20 um, nominal bore, guarantee unknown."""
        rule, results = _run(drill=2.92, profile=None, manufacturer_id="pcbway")
        transfer = _transfer(rule)
        assert transfer["capacity_a"] == pytest.approx(CAPACITY_20UM, abs=1e-6)
        assert transfer["headroom_a"] == pytest.approx(0.640019, abs=1e-6)
        assert transfer["status"] == "pass"
        assert transfer["wall_um"] == 20.0
        assert transfer["plating_mm"] == VIA_PLATING_THICKNESS_MM
        assert transfer["wall_kind"] == transfer["wall_basis"] == "model_default"
        assert transfer["wall_guarantee"] == "unknown"
        assert transfer["wall_provenance"] is None
        assert transfer["bore_minus_mm"] == 0.0
        assert transfer["nominal_bore_mm"] == transfer["min_finished_bore_mm"] == 2.92
        assert _capacity_findings(results) == []

    def test_published_average_passes_but_the_guarantee_is_unknown(self):
        rule, results = _run(profile=_jlcpcb_profile())
        transfer = _transfer(rule)
        assert transfer["capacity_a"] == pytest.approx(CAPACITY_18UM, abs=1e-6)
        assert transfer["headroom_a"] == pytest.approx(0.048880, abs=1e-6)
        assert transfer["status"] == "pass"
        assert transfer["nominal_bore_mm"] == NOMINAL_BORE_MM
        assert transfer["min_finished_bore_mm"] == pytest.approx(2.92)
        assert transfer["bore_minus_mm"] == BORE_MINUS_MM
        assert (transfer["wall_kind"], transfer["wall_basis"]) == ("average", "capability_page")
        assert transfer["wall_guarantee"] == "unknown"
        assert transfer["wall_source"] == "manufacturer_profile"
        assert transfer["wall_provenance"]["source"] == JLCPCB_SOURCE
        assert transfer["bore_provenance"]["source"] == JLCPCB_SOURCE
        assert _capacity_findings(results) == []
        (warning,) = _guarantee_warnings(results)
        assert warning.severity == "warning"
        assert "18um" in warning.message and "average" in warning.message
        assert "2.920mm minimum finished bore" in warning.message
        assert warning.items == ("TRUNK", "NET1")

    def test_order_confirmed_minimum_of_18um_passes_without_a_warning(self):
        rule, results = _run(profile=_jlcpcb_profile(), sidecar=_min_wall(18.0))
        transfer = _transfer(rule)
        assert transfer["capacity_a"] == pytest.approx(CAPACITY_18UM, abs=1e-6)
        assert transfer["status"] == "pass"
        assert transfer["wall_guarantee"] == "confirmed_minimum"
        assert (transfer["wall_kind"], transfer["wall_basis"]) == ("minimum", "order_confirmed")
        assert transfer["wall_source"] == "sidecar"
        # The sidecar states no bore tolerance, so JLCPCB's -0.08 mm is inherited.
        assert transfer["min_finished_bore_mm"] == pytest.approx(2.92)
        assert transfer["bore_provenance"]["source"] == JLCPCB_SOURCE
        assert _capacity_findings(results) == [] and _guarantee_warnings(results) == []

    def test_order_confirmed_minimum_of_17um_fails(self):
        rule, results = _run(profile=_jlcpcb_profile(), sidecar=_min_wall(17.0))
        transfer = _transfer(rule)
        assert transfer["capacity_a"] == pytest.approx(CAPACITY_17UM, abs=1e-6)
        assert transfer["headroom_a"] == pytest.approx(-0.253151, abs=1e-6)
        assert transfer["status"] == "capacity_shortfall"
        assert transfer["wall_guarantee"] == "confirmed_minimum"
        (finding,) = _capacity_findings(results)
        assert finding.severity == "error"
        assert finding.actual_value == pytest.approx(CAPACITY_17UM, abs=1e-6)
        assert finding.required_value == pytest.approx(CURRENT_A)
        for text in (
            "3.000mm nominal bore",
            "2.920mm minimum finished bore",
            "17um wall",
            "minimum hole-wall copper, order confirmed",
            "confirmed minimum",
        ):
            assert text in finding.message
        assert "20um plating" not in finding.message
        assert _guarantee_warnings(results) == []

    def test_sidecar_zero_bore_tolerance_overrides_the_profile(self):
        rule, _ = _run(profile=_jlcpcb_profile(), sidecar=_min_wall(18.0, bore_minus_mm=0.0))
        transfer = _transfer(rule)
        assert transfer["bore_minus_mm"] == 0.0
        assert transfer["min_finished_bore_mm"] == NOMINAL_BORE_MM
        assert transfer["capacity_a"] == pytest.approx(
            via_barrel_current_capacity(NOMINAL_BORE_MM, plating_mm=0.018)
        )

    def test_sidecar_bore_tolerance_overrides_the_profile(self):
        rule, _ = _run(profile=_jlcpcb_profile(), sidecar=_min_wall(18.0, bore_minus_mm=0.1))
        assert _transfer(rule)["min_finished_bore_mm"] == pytest.approx(2.9)

    def test_sidecar_applies_without_any_profile_data(self):
        rule, results = _run(profile=None, sidecar=_min_wall(17.0), manufacturer_id="pcbway")
        transfer = _transfer(rule)
        assert transfer["bore_minus_mm"] == 0.0
        assert transfer["capacity_a"] == pytest.approx(
            via_barrel_current_capacity(NOMINAL_BORE_MM, plating_mm=0.017)
        )
        assert _guarantee_warnings(results) == []


class TestUnknownGuarantee:
    @pytest.mark.parametrize("manufacturer", ["pcbway", "oshpark"])
    def test_fab_without_wall_data_warns_and_keeps_the_explicit_assumption(self, manufacturer):
        rule, results = _run(profile=None, manufacturer_id=manufacturer)
        transfer = _transfer(rule)
        assert transfer["wall_basis"] == "model_default"
        assert transfer["wall_guarantee"] == "unknown"
        assert transfer["capacity_a"] == pytest.approx(via_barrel_current_capacity(3.0))
        (warning,) = _guarantee_warnings(results)
        assert warning.severity == "warning"
        assert "20um wall" in warning.message and "model default" in warning.message
        assert manufacturer in warning.message

    def test_hand_built_rules_record_the_assumption_without_a_warning(self):
        rule, results = _run(profile=None, manufacturer_id=None)
        assert _transfer(rule)["wall_guarantee"] == "unknown"
        assert _transfer(rule)["wall_basis"] == "model_default"
        assert _guarantee_warnings(results) == []

    def test_a_path_without_a_layer_change_has_nothing_to_warn_about(self):
        pcb = PCB.create(width=200, height=120, center=False)
        _add_pad_footprint(pcb, ref="J1", x=20, y=50, net="NET1")
        _add_pad_footprint(pcb, ref="J2", x=120, y=50, net="NET1")
        pcb.add_trace(("J1", "1"), ("J2", "1"), width=8.0, layer="F.Cu", net="NET1")
        rule = PathAmpacityRule(specs=[_trunk_spec(CURRENT_A)], manufacturer_id="jlcpcb")
        results = rule.check(pcb, _rules(_jlcpcb_profile()))
        assert _guarantee_warnings(results) == []
        assert rule.screenings[0]["barrel_transfers"] == []

    def test_bore_tolerance_larger_than_the_hole_clamps_to_zero_capacity(self):
        rule, results = _run(
            drill=0.05, profile=None, sidecar=_min_wall(18.0, bore_minus_mm=0.2), current_a=0.5
        )
        transfer = _transfer(rule)
        assert transfer["min_finished_bore_mm"] == 0.0
        assert transfer["capacity_a"] == 0.0
        assert transfer["status"] == "capacity_shortfall"
        assert len(_capacity_findings(results)) == 1


# --------------------------------------------------------------------------
# Rows, operating cases, preserved statuses
# --------------------------------------------------------------------------


class TestMultiBarrelRow:
    def _run_row(self, sidecar: BarrelPlatingSpec | None, **row_kwargs):
        pcb, spec = _row_pcb(**row_kwargs)
        rule = PathAmpacityRule(specs=[spec], manufacturer_id="jlcpcb", barrel_plating=sidecar)
        return rule, rule.check(pcb, _rules(_jlcpcb_profile()))

    def test_ladder_runs_at_the_minimum_bore_and_the_confirmed_wall(self):
        rule, results = self._run_row(_min_wall(17.0))
        (record,) = rule.screenings[0]["via_rows"]
        assert record["nominal_bore_mm"] == 1.7
        assert record["min_finished_bore_mm"] == pytest.approx(1.62)
        assert record["wall_um"] == 17.0
        assert record["wall_guarantee"] == "confirmed_minimum"
        assert record["status"] == "hottest_barrel_over_limit"
        assert record["hottest_barrel_limit_a"] == pytest.approx(
            via_barrel_current_capacity(1.62, plating_mm=0.017)
        )
        assert [b["nominal_bore_mm"] for b in record["barrels"]] == [1.7, 1.7, 1.7]
        assert [b["drill_mm"] for b in record["barrels"]] == [1.7, 1.7, 1.7]
        assert all(b["min_finished_bore_mm"] == pytest.approx(1.62) for b in record["barrels"])
        assert all(
            b["capacity_a"] == pytest.approx(via_barrel_current_capacity(1.62, plating_mm=0.017))
            for b in record["barrels"]
        )
        (transfer,) = rule.screenings[0]["barrel_transfers"]
        assert transfer["via_count"] == 3 and transfer["status"] == "hottest_barrel_over_limit"
        (finding,) = [v for v in results.violations if "hottest barrel" in v.message]
        assert "1.700mm drill, 1.620mm minimum finished bore" in finding.message
        assert "17um wall" in finding.message and "confirmed minimum" in finding.message
        assert finding.required_value == pytest.approx(record["hottest_barrel_limit_a"])

    def test_wall_and_bore_change_the_per_barrel_figures(self):
        pcb, spec = _row_pcb()
        baseline = PathAmpacityRule(specs=[spec])
        baseline.check(pcb, _design_rules_2oz())
        (base_record,) = baseline.screenings[0]["via_rows"]
        rule, _ = self._run_row(_min_wall(17.0))
        (record,) = rule.screenings[0]["via_rows"]
        assert base_record["wall_guarantee"] == "unknown"
        assert base_record["wall_basis"] == "model_default"
        assert base_record["plating_mm"] == VIA_PLATING_THICKNESS_MM
        assert record["hottest_barrel_limit_a"] < base_record["hottest_barrel_limit_a"]
        assert record["hottest_barrel_rise_c"] > base_record["hottest_barrel_rise_c"]

    def test_the_ladder_takes_the_derated_bore_and_wall(self):
        rail = RailSpan(ROW_PITCH, 5.0, 0.07)
        sharing = via_row_current_sharing(
            barrels=[(0, 1.62), (1, 1.62)],
            rail_a=[rail],
            rail_b=[rail],
            entry=0,
            exit=1,
            current_a=5.0,
            barrel_length_mm=1.6,
            plating_mm=0.017,
        )
        assert sharing.barrels[0].drill_mm == 1.62
        assert sharing.barrels[0].capacity_a == pytest.approx(
            via_barrel_current_capacity(1.62, plating_mm=0.017)
        )

    def test_operating_case_judges_the_barrels_at_the_resolved_wall_and_bore(self):
        pcb, spec = _row_pcb(current_a=6.0)
        twin = dataclasses.replace(spec, name="TWIN")
        case = OperatingCase(
            name="both",
            contributions=(CaseContribution("TRUNK", 6.0), CaseContribution("TWIN", 6.0)),
        )
        rule = PathAmpacityRule(
            specs=[spec, twin],
            cases=[case],
            manufacturer_id="jlcpcb",
            barrel_plating=_min_wall(17.0),
        )
        results = rule.check(pcb, _rules(_jlcpcb_profile()))
        (error,) = [v for v in results.violations if v.message.startswith("Operating case")]
        assert "hottest barrel" in error.message
        assert "1.700mm drill, 1.620mm minimum finished bore" in error.message
        assert "1.620mm drill" not in error.message
        assert "17um wall" in error.message and "confirmed minimum" in error.message
        expected_limit = via_barrel_current_capacity(1.62, plating_mm=0.017)
        assert error.required_value == pytest.approx(expected_limit)
        independent = [s for s in rule.screenings if "case" not in s]
        assert len(independent) == 2 and all(s["status"] == "pass" for s in independent)
        case_records = [s for s in rule.screenings if s.get("case") == "both"]
        assert {s["path"] for s in case_records} == {"TRUNK", "TWIN"}
        for record in case_records:
            assert record["case_current_a"] == pytest.approx(12.0)
            assert record["status"] == "hottest_barrel_over_limit"
            (transfer,) = record["barrel_transfers"]
            assert transfer["current_a"] == pytest.approx(12.0)
            assert transfer["capacity_a"] == pytest.approx(3 * expected_limit)
            assert transfer["nominal_bore_mm"] == 1.7
            assert transfer["min_finished_bore_mm"] == pytest.approx(1.62)
            assert transfer["wall_um"] == 17.0
            assert transfer["wall_guarantee"] == "confirmed_minimum"
            assert transfer["wall_provenance"]["basis"] == "order_confirmed"
            assert transfer["bore_provenance"]["source"] == JLCPCB_SOURCE
            assert transfer["status"] == "hottest_barrel_over_limit"
            (row,) = record["via_rows"]
            assert row["current_a"] == pytest.approx(12.0)
            assert row["status"] == "hottest_barrel_over_limit"
            assert row["hottest_barrel_limit_a"] == pytest.approx(expected_limit)
            assert row["nominal_bore_mm"] == 1.7
            assert row["min_finished_bore_mm"] == pytest.approx(1.62)
            assert row["wall_um"] == 17.0

    def test_phase_bounded_case_crosses_finished_barrel_capacity(self):
        first = dataclasses.replace(_trunk_spec(0.001), pulsed_a=30.0, duty_cycle=0.06)
        twin = dataclasses.replace(_trunk_spec(0.2), name="TWIN", pulsed_a=10.0, duty_cycle=0.01)
        case = OperatingCase(
            name="both",
            contributions=(CaseContribution("TRUNK", 0.001), CaseContribution("TWIN", 0.2)),
            pulse_overlap="bounded",
        )
        rule = PathAmpacityRule(
            specs=[first, twin],
            cases=[case],
            barrel_plating=_min_wall(19.0, bore_minus_mm=BORE_MINUS_MM),
        )
        results = rule.check(_pth_pcb(), _rules())
        (finding,) = [
            v
            for v in results.violations
            if v.message.startswith("Operating case") and "layer change" in v.message
        ]
        assert "can exceed capacity" in finding.message
        assert "2.920mm minimum finished bore" in finding.message
        records = [s for s in rule.screenings if s.get("case") == "both" and s["barrel_transfers"]]
        assert {s["path"] for s in records} == {"TRUNK", "TWIN"}
        for record in records:
            assert record["case_current_range_a"] == pytest.approx([7.467273, 7.851113], abs=1e-5)
            assert record["case_overload_certain"] is False
            (transfer,) = record["barrel_transfers"]
            assert transfer["wall_um"] == 19.0
            assert 7.467273 < transfer["capacity_a"] < 7.851113

    def test_operating_case_transfer_capacity_uses_the_resolved_wall_and_bore(self):
        pcb = _pth_pcb()
        spec = dataclasses.replace(_trunk_spec(4.0), continuous_a=4.0)
        twin = dataclasses.replace(spec, name="TWIN")
        case = OperatingCase(
            name="both",
            contributions=(CaseContribution("TRUNK", 3.8), CaseContribution("TWIN", 3.8)),
        )
        # 7.6 A against 7.397 A at 18 um / 2.92 mm, but under 7.988 A nominal.
        nominal = PathAmpacityRule(specs=[spec, twin], cases=[case]).check(pcb, _rules())
        assert not [v for v in nominal.violations if v.message.startswith("Operating case")]
        rule = PathAmpacityRule(
            specs=[spec, twin],
            cases=[case],
            manufacturer_id="jlcpcb",
            barrel_plating=_min_wall(18.0, bore_minus_mm=BORE_MINUS_MM),
        )
        results = rule.check(pcb, _rules())
        (error,) = [v for v in results.violations if v.message.startswith("Operating case")]
        assert error.actual_value == pytest.approx(CAPACITY_18UM, abs=1e-6)
        assert "2.920mm minimum finished bore" in error.message
        assert "18um wall" in error.message
        case_records = [s for s in rule.screenings if s.get("case") == "both"]
        assert {s["path"] for s in case_records} == {"TRUNK", "TWIN"}
        for record in case_records:
            assert record["case_current_a"] == pytest.approx(7.6)
            assert record["status"] == "capacity_shortfall"
            (transfer,) = record["barrel_transfers"]
            assert transfer["current_a"] == pytest.approx(7.6)
            assert transfer["capacity_a"] == pytest.approx(CAPACITY_18UM, abs=1e-6)
            assert transfer["headroom_a"] == pytest.approx(CAPACITY_18UM - 7.6, abs=1e-6)
            assert transfer["nominal_bore_mm"] == NOMINAL_BORE_MM
            assert transfer["min_finished_bore_mm"] == pytest.approx(2.92)
            assert transfer["wall_um"] == 18.0
            assert transfer["wall_guarantee"] == "confirmed_minimum"
            assert transfer["wall_provenance"]["basis"] == "order_confirmed"
            assert transfer["bore_provenance"]["bore_minus_mm"] == BORE_MINUS_MM
            assert transfer["status"] == "capacity_shortfall"

    def test_operating_loop_transfer_shortfall_is_recorded_in_loop_screening(self):
        pcb = _pth_pcb()
        spec = _trunk_spec(6.0)
        loop = OperatingLoop(
            name="load",
            forward=(LoopSection(path="TRUNK", direction="forward"),),
            return_sections=(LoopSection(conductor="HARNESS"),),
            conductors=(
                ExternalConductor(
                    name="HARNESS",
                    source=PathEndpoint("J2", "1"),
                    sink=PathEndpoint("J1", "1"),
                    rating_a=20.0,
                ),
            ),
            continuous_a=CURRENT_A,
        )
        rule = PathAmpacityRule(
            specs=[spec],
            loops=[loop],
            manufacturer_id="jlcpcb",
            barrel_plating=_min_wall(17.0),
        )
        results = rule.check(pcb, _rules(_jlcpcb_profile()))
        (finding,) = [
            v
            for v in results.violations
            if v.message.startswith("Operating loop") and "has capacity" in v.message
        ]
        assert finding.actual_value == pytest.approx(CAPACITY_17UM, abs=1e-6)
        assert finding.required_value == pytest.approx(CURRENT_A)
        (independent,) = [s for s in rule.screenings if "loop" not in s]
        assert independent["status"] == "pass"
        assert independent["barrel_transfers"][0]["current_a"] == pytest.approx(6.0)
        (loop_record,) = [s for s in rule.screenings if s.get("loop") == "load"]
        assert loop_record["status"] == "capacity_shortfall"
        assert loop_record["loop_current_a"] == pytest.approx(CURRENT_A)
        (transfer,) = loop_record["barrel_transfers"]
        assert transfer["current_a"] == pytest.approx(CURRENT_A)
        assert transfer["capacity_a"] == pytest.approx(CAPACITY_17UM, abs=1e-6)
        assert transfer["headroom_a"] == pytest.approx(CAPACITY_17UM - CURRENT_A, abs=1e-6)
        assert transfer["nominal_bore_mm"] == NOMINAL_BORE_MM
        assert transfer["min_finished_bore_mm"] == pytest.approx(2.92)
        assert transfer["wall_um"] == 17.0
        assert transfer["wall_guarantee"] == "confirmed_minimum"
        assert transfer["wall_provenance"]["basis"] == "order_confirmed"
        assert transfer["bore_provenance"]["source"] == JLCPCB_SOURCE
        assert transfer["status"] == "capacity_shortfall"

    def test_operating_loop_hottest_barrel_overload_reports_drill_and_records_screening(self):
        pcb, spec = _row_pcb(current_a=6.0)
        loop = OperatingLoop(
            name="row_load",
            forward=(LoopSection(path="TRUNK", direction="forward"),),
            return_sections=(LoopSection(conductor="HARNESS"),),
            conductors=(
                ExternalConductor(
                    name="HARNESS",
                    source=PathEndpoint("J2", "1"),
                    sink=PathEndpoint("J1", "1"),
                    rating_a=25.0,
                ),
            ),
            continuous_a=12.0,
        )
        rule = PathAmpacityRule(
            specs=[spec],
            loops=[loop],
            manufacturer_id="jlcpcb",
            barrel_plating=_min_wall(17.0),
        )
        results = rule.check(pcb, _rules(_jlcpcb_profile()))
        (finding,) = [
            v
            for v in results.violations
            if v.message.startswith("Operating loop") and "hottest barrel" in v.message
        ]
        assert "1.700mm drill, 1.620mm minimum finished bore" in finding.message
        assert "1.620mm drill" not in finding.message
        expected_limit = via_barrel_current_capacity(1.62, plating_mm=0.017)
        (loop_record,) = [s for s in rule.screenings if s.get("loop") == "row_load"]
        assert loop_record["status"] == "hottest_barrel_over_limit"
        (transfer,) = loop_record["barrel_transfers"]
        assert transfer["current_a"] == pytest.approx(12.0)
        assert transfer["capacity_a"] == pytest.approx(3 * expected_limit)
        assert transfer["status"] == "hottest_barrel_over_limit"
        assert transfer["wall_um"] == 17.0
        assert transfer["min_finished_bore_mm"] == pytest.approx(1.62)
        (row,) = loop_record["via_rows"]
        assert row["current_a"] == pytest.approx(12.0)
        assert row["status"] == "hottest_barrel_over_limit"
        assert row["hottest_barrel_limit_a"] == pytest.approx(expected_limit)


class TestPreservedStatuses:
    def test_non_collinear_row_stays_not_estimated(self):
        pcb = _tie_bar_pcb(ties=7)
        rule = PathAmpacityRule(
            specs=[_trunk_spec(3.0)], manufacturer_id="jlcpcb", barrel_plating=_min_wall(18.0)
        )
        results = rule.check(pcb, _rules(_jlcpcb_profile()))
        (record,) = rule.screenings[0]["via_rows"]
        assert record["status"] == "not_estimated"
        assert [v for v in results.violations if "sharing not estimated" in v.message]
        (transfer,) = rule.screenings[0]["barrel_transfers"]
        assert transfer["status"] == "not_estimated"
        assert transfer["wall_guarantee"] == "confirmed_minimum"
        assert transfer["via_count"] == 8

    def test_ambiguous_current_sharing_is_still_ambiguous(self):
        from tests.test_current_paths_plated_pad_11289 import fixture

        pcb = PCB.create(layers=2)
        for ref, x in (("J1", 10), ("TP1", 40), ("J2", 70)):
            _add_pad_footprint(pcb, ref=ref, x=x, y=20, net="P")
        in_widths = {"F.Cu": 6.0, "B.Cu": 2.0}
        out_widths = {"F.Cu": 2.0, "B.Cu": 6.0}
        for layer in ("F.Cu", "B.Cu"):
            pcb.add_trace((10, 20), (40, 20), width=in_widths[layer], layer=layer, net="P")
            pcb.add_trace((40, 20), (70, 20), width=out_widths[layer], layer=layer, net="P")
        _, spec = fixture()

        def run(sidecar):
            rule = PathAmpacityRule(specs=[spec], manufacturer_id="jlcpcb", barrel_plating=sidecar)
            results = rule.check(pcb, _rules(_jlcpcb_profile()))
            return rule, [v.message for v in results.violations]

        without = run(None)
        with_wall = run(_min_wall(25.0, bore_minus_mm=0.0))
        assert without[1] == with_wall[1]
        assert any("ambiguous" in message.lower() for message in with_wall[1])
        assert with_wall[0].screenings == [] and without[0].screenings == []

    def test_plated_pad_transfer_is_recorded_with_its_carrier(self):
        from tests.test_current_paths_plated_pad_11289 import fixture

        pcb, spec = fixture()
        rule = PathAmpacityRule(
            specs=[spec], manufacturer_id="jlcpcb", barrel_plating=_min_wall(18.0)
        )
        results = rule.check(pcb, _rules(_jlcpcb_profile()))
        transfer = _transfer(rule)
        assert transfer["carrier"] == "plated_pad" and transfer["plated_pad"] == "TP1.1"
        assert transfer["nominal_bore_mm"] == 0.5
        assert transfer["min_finished_bore_mm"] == pytest.approx(0.42)
        (finding,) = _capacity_findings(results)
        assert "plated pad TP1.1" in finding.message
        assert finding.actual_value == pytest.approx(
            via_barrel_current_capacity(0.42, plating_mm=0.018)
        )


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def _write_sidecar(path: Path, barrel_plating: BarrelPlatingSpec | None) -> Path:
    payload = dump_current_path_specs([_trunk_spec(CURRENT)], barrel_plating=barrel_plating)
    path.write_text(json.dumps(payload))
    return path


def _check(tmp_path: Path, barrel_plating: BarrelPlatingSpec | None, *extra: str, mfr="jlcpcb"):
    from kicad_tools.cli.check_cmd import main

    pcb = tmp_path / "board.kicad_pcb"
    pcb.write_text(_ROW_PCB_SHEET)
    sidecar = _write_sidecar(tmp_path / "cp.json", barrel_plating)
    report = tmp_path / "report.json"
    argv = [
        str(pcb),
        "--mfr",
        mfr,
        "--only",
        "path_ampacity",
        "--current-paths",
        str(sidecar),
        "--allow-incomplete",
        "--output",
        str(report),
        "--format",
        "json",
        *extra,
    ]
    status = main(argv)
    return status, json.loads(report.read_text())


class TestCli:
    def test_json_carries_the_transfer_in_sheet_coordinates(self, tmp_path):
        _, data = _check(tmp_path, _min_wall(17.0))
        (screening,) = data["path_ampacity_screenings"]
        (transfer,) = screening["barrel_transfers"]
        assert transfer["location"] == [FIRST + ROW_PITCH + 100.0, 150.0]
        assert transfer["nominal_bore_mm"] == 1.7
        assert transfer["min_finished_bore_mm"] == pytest.approx(1.62)
        assert transfer["wall_um"] == 17.0
        assert transfer["wall_guarantee"] == "confirmed_minimum"
        assert transfer["wall_provenance"]["basis"] == "order_confirmed"
        assert transfer["capacity_a"] > CURRENT
        (row,) = screening["via_rows"]
        assert row["min_finished_bore_mm"] == pytest.approx(1.62)
        assert row["wall_um"] == 17.0

    def test_sidecar_is_validated_strictly(self, tmp_path, capsys):
        from kicad_tools.cli.check_cmd import main

        pcb = tmp_path / "board.kicad_pcb"
        pcb.write_text(_ROW_PCB_SHEET)
        sidecar = _write_sidecar(tmp_path / "cp.json", _min_wall(17.0))
        payload = json.loads(sidecar.read_text())
        payload["barrel_plating"]["min_wall_um"] = -1
        sidecar.write_text(json.dumps(payload))
        status = main(
            [
                str(pcb),
                "--mfr",
                "jlcpcb",
                "--only",
                "path_ampacity",
                "--current-paths",
                str(sidecar),
            ]
        )
        assert status == 1
        assert "barrel_plating" in capsys.readouterr().err

    def test_malformed_discovered_sidecar_fails_closed(self, tmp_path, capsys):
        import argparse

        from kicad_tools.cli import check_cmd, route_cmd

        pcb = tmp_path / "board.kicad_pcb"
        pcb.write_text(_ROW_PCB_SHEET)
        sidecar = _write_sidecar(tmp_path / "board.current_paths.json", _min_wall(17.0))
        argv = [
            str(pcb),
            "--mfr",
            "jlcpcb",
            "--only",
            "path_ampacity",
            "--allow-incomplete",
            "--format",
            "json",
        ]
        assert check_cmd.main(argv) == 2
        report = json.loads(capsys.readouterr().out)
        assert len(report["path_ampacity_screenings"]) == 1
        assert any(v["rule_id"] == "path_ampacity" for v in report["violations"])

        payload = json.loads(sidecar.read_text())
        payload["barrel_plating"]["min_wall_um"] = -1
        sidecar.write_text(json.dumps(payload))
        assert check_cmd.main(argv) == 1
        assert "barrel_plating" in capsys.readouterr().err
        with pytest.raises(BarrelPlatingDeclarationError, match="barrel_plating"):
            check_cmd.build_check_rule_set(pcb)
        route_args = argparse.Namespace(current_paths=None, no_current_paths=False, quiet=True)
        assert route_cmd._preload_current_paths(route_args, pcb) == 1
        assert "barrel_plating" in capsys.readouterr().err

    def test_profile_without_data_keeps_the_explicit_assumption(self, tmp_path):
        _, data = _check(tmp_path, None, mfr="pcbway")
        (screening,) = data["path_ampacity_screenings"]
        (transfer,) = screening["barrel_transfers"]
        assert transfer["wall_basis"] == "model_default"
        assert transfer["wall_guarantee"] == "unknown"
        assert transfer["min_finished_bore_mm"] == transfer["nominal_bore_mm"]

    def test_verbose_text_prints_bore_wall_basis_and_capacity(self, tmp_path, capsys):
        from kicad_tools.cli.check_cmd import main

        pcb = tmp_path / "board.kicad_pcb"
        pcb.write_text(_ROW_PCB_SHEET)
        sidecar = _write_sidecar(tmp_path / "cp.json", None)
        main(
            [
                str(pcb),
                "--mfr",
                "jlcpcb",
                "--only",
                "path_ampacity",
                "--current-paths",
                str(sidecar),
                "--allow-incomplete",
                "--verbose",
            ]
        )
        out = capsys.readouterr().out
        (line,) = [ln for ln in out.splitlines() if "barrel transfer F.Cu->B.Cu" in ln]
        assert "3 via(s)" in line
        assert "nominal bore 1.700mm, minimum finished bore 1.620mm" in line
        assert "18um average wall (capability page)" in line
        assert "minimum guarantee unknown" in line
        assert "capacity" in line and "headroom" in line
        (row_line,) = [ln for ln in out.splitlines() if "via row F.Cu->B.Cu" in ln]
        assert "minimum finished bore 1.620mm" in row_line
        assert "not guaranteed" in out
