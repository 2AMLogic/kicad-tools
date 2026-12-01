"""Diagnostic discrimination of healthy and fault corner observations (#11228)."""

import copy
import hashlib
import json
from pathlib import Path

import pytest

from kicad_tools.analysis.diagnostic_discrimination import (
    analyze_diagnostics,
    evaluate_diagnostics,
    main,
)

FIXTURE = Path(__file__).parent / "fixtures/diagnostic_discrimination/bank_return_self_test.json"
POINT = {"line_crest_v": 187.0, "store_v": 60.0}
HEALTHY_ON = [0.878372, 0.834848, 0.795435]
Q2_OPEN_ON = [0.874773, 0.831431, 0.792183]


def fixture_policy() -> dict:
    return json.loads(FIXTURE.read_text())


def decision_by_id(report: dict, decision_id: str) -> dict:
    matches = [d for d in report["decisions"] if d["id"] == decision_id]
    assert len(matches) == 1, decision_id
    return matches[0]


def step_by_id(decision: dict, step_id: str) -> dict:
    matches = [s for s in decision["steps"] if s["id"] == step_id]
    assert len(matches) == 1, step_id
    return matches[0]


def observation(values, command_state="on", polarity="positive", unit="A", point=None):
    point = POINT if point is None else point
    corners = [
        value if isinstance(value, dict) else {"corner": f"corner_{index}", "value": value}
        for index, value in enumerate(values)
    ]
    return {
        "command_state": command_state,
        "polarity": polarity,
        "operating_point": dict(point),
        "unit": unit,
        "corners": corners,
    }


def step(
    step_id,
    window,
    healthy,
    faults,
    command_state="on",
    uncertainty=0.0,
    polarity="positive",
    point=None,
):
    return {
        "id": step_id,
        "command_state": command_state,
        "polarity": polarity,
        "operating_point": dict(POINT if point is None else point),
        "acceptance_window": {"lower": window[0], "upper": window[1]},
        "uncertainty": uncertainty,
        "healthy": healthy,
        "faults": faults,
    }


def decision(decision_id="d", steps=None, faults=("f",), polarity="positive", unit="A"):
    return {
        "id": decision_id,
        "unit": unit,
        "polarity": polarity,
        "operating_point": dict(POINT),
        "faults": list(faults),
        "steps": steps,
    }


def policy(*decisions) -> dict:
    return {"schema_version": 1, "decisions": list(decisions)}


def one_step_policy(healthy, fault, window, uncertainty=0.0, **kwargs) -> dict:
    return policy(
        decision(
            steps=[
                step(
                    "on",
                    window,
                    observation(healthy),
                    {"f": observation(fault)},
                    uncertainty=uncertainty,
                    **kwargs,
                )
            ]
        )
    )


# --- committed regression fixture ------------------------------------------------


def test_fixture_body_diode_ambiguity_is_not_distinguished():
    report = evaluate_diagnostics(fixture_policy())
    assert report["status"] == "failed"
    bank_a = decision_by_id(report, "bank_a_return_self_test")
    assert bank_a["status"] == "failed"
    assert bank_a["polarity"] == "positive"
    assert bank_a["unit"] == "A"
    assert bank_a["operating_point"]["line_crest_v"] == 187.0
    assert bank_a["operating_point"]["store_v"] == 60.0
    assert bank_a["scope"].startswith("Decision 'bank_a_return_self_test' applies only to")
    assert "'off', 'on'" in bank_a["scope"]

    off = step_by_id(bank_a, "off")
    assert off["command_state"] == "off"
    assert off["polarity"] == "positive"
    assert off["operating_point"] == bank_a["operating_point"]
    assert off["uncertainty"] == 0.0
    assert off["healthy"]["raw_min"] == off["healthy"]["raw_max"] == pytest.approx(0.0002)
    fault_off = off["faults"]["q2_open_channel"]
    assert fault_off["raw_min"] == fault_off["raw_max"] == pytest.approx(0.0002)
    assert fault_off["overlaps"] is True
    assert fault_off["overlap_width"] == 0.0
    assert fault_off["rejected_by_window"] is False

    on = step_by_id(bank_a, "on")
    assert on["command_state"] == "on"
    assert on["acceptance_window"] == {"lower": 0.79, "upper": 0.88}
    healthy = on["healthy"]
    assert healthy["within_window"] is True
    assert (healthy["raw_min"], healthy["raw_max"]) == (0.795435, 0.878372)
    assert (healthy["min_corner"], healthy["max_corner"]) == (
        "charge_resistor_+5%",
        "charge_resistor_-5%",
    )
    fault = on["faults"]["q2_open_channel"]
    assert (fault["raw_min"], fault["raw_max"]) == (0.792183, 0.874773)
    assert fault["overlaps"] is True
    assert fault["overlap_interval"] == [0.795435, 0.874773]
    assert fault["overlap_width"] == pytest.approx(0.079338)
    assert fault["lower_bound"] == {
        "set": "healthy",
        "corner": "charge_resistor_+5%",
        "value": 0.795435,
    }
    assert fault["upper_bound"] == {
        "set": "fault",
        "corner": "charge_resistor_-5%",
        "value": 0.874773,
    }
    assert fault["rejected_by_window"] is False

    summary = bank_a["faults"][0]
    assert summary["fault"] == "q2_open_channel"
    assert summary["outcome"] == "undistinguished"
    assert summary["distinguishing_steps"] == []
    assert summary["rejected_by_steps"] == []


def test_fixture_opposite_bank_fails_under_its_corresponding_polarity():
    report = evaluate_diagnostics(fixture_policy())
    bank_b = decision_by_id(report, "bank_b_return_self_test")
    assert bank_b["status"] == "failed"
    assert bank_b["polarity"] == "negative"
    on = step_by_id(bank_b, "on")
    assert on["polarity"] == "negative"
    healthy = on["healthy"]
    assert (healthy["raw_min"], healthy["raw_max"]) == (-0.878372, -0.795435)
    assert (healthy["min_corner"], healthy["max_corner"]) == (
        "charge_resistor_-5%",
        "charge_resistor_+5%",
    )
    fault = on["faults"]["q1_open_channel"]
    assert fault["overlaps"] is True
    assert fault["overlap_interval"] == [-0.874773, -0.795435]
    assert fault["overlap_width"] == pytest.approx(0.079338)
    assert fault["lower_bound"]["set"] == "fault"
    assert fault["lower_bound"]["corner"] == "charge_resistor_-5%"
    assert fault["upper_bound"]["set"] == "healthy"
    assert fault["upper_bound"]["corner"] == "charge_resistor_+5%"
    assert bank_b["faults"][0]["fault"] == "q1_open_channel"
    assert bank_b["faults"][0]["outcome"] == "undistinguished"


def test_fixture_open_return_lead_is_distinguished():
    report = evaluate_diagnostics(fixture_policy())
    lead = decision_by_id(report, "bank_a_open_return_lead")
    assert lead["status"] == "passed"
    assert lead["scope"].startswith("Decision 'bank_a_open_return_lead' applies only to")
    assert "['on']" in lead["scope"]
    on = step_by_id(lead, "on")
    healthy = on["healthy"]
    assert (healthy["raw_min"], healthy["raw_max"]) == (0.795435, 0.878372)
    assert healthy["within_window"] is True
    fault = on["faults"]["open_return_lead"]
    assert fault["raw_min"] == fault["raw_max"] == 0.000101
    assert fault["overlaps"] is False
    assert "overlap_interval" not in fault
    assert "overlap_width" not in fault
    assert fault["separation_margin"] == pytest.approx(0.795334)
    assert fault["lower_bound"] == {
        "set": "healthy",
        "corner": "charge_resistor_+5%",
        "value": 0.795435,
    }
    assert fault["upper_bound"] == {"set": "fault", "corner": "nominal", "value": 0.000101}
    assert fault["rejected_by_window"] is True
    summary = lead["faults"][0]
    assert summary["outcome"] == "distinguished"
    assert summary["distinguishing_steps"] == ["on"]
    assert summary["rejected_by_steps"] == ["on"]


def test_fixture_cli_exits_one_with_scope_and_digest(capsys):
    raw = FIXTURE.read_bytes()
    assert main([str(FIXTURE)]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "failed"
    assert report["release_eligible"] is False
    assert report["policy_sha256"] == hashlib.sha256(raw).hexdigest()
    assert report["issues"] == []
    assert FIXTURE.read_bytes() == raw
    assert [d["status"] for d in report["decisions"]] == ["failed", "failed", "passed"]


def test_open_lead_policy_alone_exits_zero(tmp_path, capsys):
    data = fixture_policy()
    data["decisions"] = [d for d in data["decisions"] if d["id"] == "bank_a_open_return_lead"]
    path = tmp_path / "open-lead.json"
    path.write_text(json.dumps(data))
    assert main([str(path)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "passed"
    assert report["release_eligible"] is False
    assert report["decisions"][0]["faults"][0]["outcome"] == "distinguished"


# --- uncertainty, window boundaries, overlap -------------------------------------


def test_uncertainty_expands_both_intervals_before_overlap_and_window_checks():
    raw_disjoint = one_step_policy([1.0, 1.1], [1.2, 1.3], (0.9, 1.4), uncertainty=0.06)
    report = evaluate_diagnostics(raw_disjoint)
    fault = report["decisions"][0]["steps"][0]["faults"]["f"]
    healthy = report["decisions"][0]["steps"][0]["healthy"]
    assert (healthy["raw_min"], healthy["raw_max"]) == (1.0, 1.1)
    assert (healthy["meas_min"], healthy["meas_max"]) == pytest.approx((0.94, 1.16))
    assert (fault["raw_min"], fault["raw_max"]) == (1.2, 1.3)
    assert (fault["meas_min"], fault["meas_max"]) == pytest.approx((1.14, 1.36))
    assert fault["overlaps"] is True
    assert fault["overlap_interval"] == pytest.approx([1.14, 1.16])
    assert fault["overlap_width"] == pytest.approx(0.02)
    assert fault["lower_bound"]["set"] == "fault"
    assert fault["upper_bound"]["set"] == "healthy"
    assert report["status"] == "failed"
    assert report["decisions"][0]["faults"][0]["outcome"] == "undistinguished"

    # The same raw corners are disjoint with zero uncertainty but still share the window.
    zero = evaluate_diagnostics(one_step_policy([1.0, 1.1], [1.2, 1.3], (0.9, 1.4)))
    zero_fault = zero["decisions"][0]["steps"][0]["faults"]["f"]
    assert zero_fault["overlaps"] is False
    assert zero_fault["separation_margin"] == pytest.approx(0.1)
    assert zero_fault["lower_bound"] == {"set": "fault", "corner": "corner_0", "value": 1.2}
    assert zero_fault["upper_bound"] == {"set": "healthy", "corner": "corner_1", "value": 1.1}
    assert zero["status"] == "failed"


def test_uncertainty_touching_a_healthy_window_bound_passes_and_exceeding_fails():
    touching = one_step_policy([1.0, 2.0], [5.0], (0.9, 2.1), uncertainty=0.1)
    report = evaluate_diagnostics(touching)
    healthy = report["decisions"][0]["steps"][0]["healthy"]
    assert healthy["within_window"] is True
    assert healthy["window_violations"] == []
    assert report["decisions"][0]["faults"][0]["outcome"] == "distinguished"
    assert report["status"] == "passed"

    lower_only = evaluate_diagnostics(
        one_step_policy([1.0, 2.0], [5.0], (0.9, 2.2), uncertainty=0.100001)
    )
    healthy = lower_only["decisions"][0]["steps"][0]["healthy"]
    assert healthy["within_window"] is False
    assert [v["side"] for v in healthy["window_violations"]] == ["lower"]
    assert healthy["window_violations"][0]["corner"] == "corner_0"
    assert lower_only["status"] == "failed"

    upper_only = evaluate_diagnostics(
        one_step_policy([1.0, 2.0], [5.0], (0.8, 2.1), uncertainty=0.100001)
    )
    healthy = upper_only["decisions"][0]["steps"][0]["healthy"]
    assert healthy["within_window"] is False
    assert [v["side"] for v in healthy["window_violations"]] == ["upper"]
    assert healthy["window_violations"][0]["corner"] == "corner_1"
    assert upper_only["status"] == "failed"


def test_healthy_corner_clipped_by_narrow_window_fails_naming_the_witness():
    data = one_step_policy(
        [
            {"corner": "low", "value": 1.0},
            {"corner": "mid", "value": 1.5},
            {"corner": "high", "value": 2.0},
        ],
        [1.4],
        (1.2, 2.5),
    )
    report = evaluate_diagnostics(data)
    row = report["decisions"][0]
    healthy = row["steps"][0]["healthy"]
    assert healthy["within_window"] is False
    assert healthy["window_violations"] == [
        {
            "side": "lower",
            "limit": 1.2,
            "measured": 1.0,
            "corner": "low",
            "raw_value": 1.0,
            "excursion": pytest.approx(0.2),
        }
    ]
    assert row["status"] == "failed"
    assert row["faults"][0]["outcome"] == "undistinguished"
    assert "healthy observations violate the acceptance window" in row["faults"][0]["reasons"][0]
    assert report["status"] == "failed"


def test_fault_outside_healthy_range_but_inside_wide_window_is_undistinguished():
    data = one_step_policy([1.0, 1.1], [1.5, 1.6], (0.9, 1.7))
    report = evaluate_diagnostics(data)
    row = report["decisions"][0]
    fault = row["steps"][0]["faults"]["f"]
    assert fault["overlaps"] is False
    assert fault["separation_margin"] == pytest.approx(0.4)
    assert fault["rejected_by_window"] is False
    assert row["faults"][0]["outcome"] == "undistinguished"
    assert row["status"] == "failed"


@pytest.mark.parametrize(
    "healthy,fault,window,rejected",
    [
        ([1.0, 2.0], [0.5, 0.9], (1.0, 2.0), True),
        ([1.0, 2.0], [0.5, 1.0], (1.0, 2.0), False),
        ([1.0, 2.0], [2.0, 2.5], (1.0, 2.0), False),
        ([1.0, 2.0], [2.1, 2.5], (1.0, 2.0), True),
    ],
)
def test_boundary_equality_passes_healthy_and_is_not_rejected_for_fault(
    healthy, fault, window, rejected
):
    report = evaluate_diagnostics(one_step_policy(healthy, fault, window))
    row = report["decisions"][0]
    assert row["steps"][0]["healthy"]["within_window"] is True
    assert row["steps"][0]["faults"]["f"]["rejected_by_window"] is rejected
    assert row["faults"][0]["outcome"] == ("distinguished" if rejected else "undistinguished")
    assert row["status"] == ("passed" if rejected else "failed")


def test_multi_step_decision_is_distinguished_by_the_rejecting_step():
    data = policy(
        decision(
            steps=[
                step(
                    "off",
                    (0.0, 0.001),
                    observation([0.0002], "off"),
                    {"f": observation([0.0002], "off")},
                    command_state="off",
                ),
                step("on", (0.9, 1.1), observation([1.0]), {"f": observation([0.0001])}),
            ]
        )
    )
    report = evaluate_diagnostics(data)
    row = report["decisions"][0]
    assert [s["command_state"] for s in row["steps"]] == ["off", "on"]
    assert row["faults"][0]["outcome"] == "distinguished"
    assert row["faults"][0]["distinguishing_steps"] == ["on"]
    assert row["status"] == "passed"
    assert report["status"] == "passed"


# --- unassessed: missing polarity, missing fault evidence -----------------------


@pytest.mark.parametrize("where", ["decision", "step", "healthy", "fault"])
@pytest.mark.parametrize("blank", [None, "", "   "])
def test_missing_polarity_is_unassessed_never_passed(where, blank):
    data = one_step_policy([1.0, 1.1], [5.0], (0.9, 1.2))
    row = data["decisions"][0]
    target = {
        "decision": row,
        "step": row["steps"][0],
        "healthy": row["steps"][0]["healthy"],
        "fault": row["steps"][0]["faults"]["f"],
    }[where]
    if blank is None:
        del target["polarity"]
    else:
        target["polarity"] = blank
    report = evaluate_diagnostics(data)
    assert report["status"] == "unassessed"
    assert report["decisions"][0]["status"] == "unassessed"
    assert report["decisions"][0]["faults"][0]["outcome"] == "unassessed"
    assert any("polarity" in reason for reason in _step_reasons(report))


@pytest.mark.parametrize("where", ["decision", "step", "healthy", "fault"])
def test_missing_operating_point_is_unassessed(where):
    data = one_step_policy([1.0, 1.1], [5.0], (0.9, 1.2))
    row = data["decisions"][0]
    target = {
        "decision": row,
        "step": row["steps"][0],
        "healthy": row["steps"][0]["healthy"],
        "fault": row["steps"][0]["faults"]["f"],
    }[where]
    target["operating_point"] = {}
    report = evaluate_diagnostics(data)
    assert report["status"] == "unassessed"
    assert report["decisions"][0]["faults"][0]["outcome"] == "unassessed"


def _step_reasons(report: dict) -> list[str]:
    reasons: list[str] = []
    for row in report["decisions"]:
        reasons.extend(row["reasons"])
        for item in row["steps"]:
            reasons.extend(item["reasons"])
            if item["healthy"]:
                reasons.extend(item["healthy"].get("reasons", []))
            for fault in item["faults"].values():
                reasons.extend(fault["reasons"])
    return reasons


def test_no_declared_faults_is_unassessed():
    data = one_step_policy([1.0], [5.0], (0.9, 1.1))
    data["decisions"][0]["faults"] = []
    report = evaluate_diagnostics(data)
    assert report["status"] == "unassessed"
    assert report["decisions"][0]["faults"] == []
    assert any("without declared fault evidence" in r for r in report["decisions"][0]["reasons"])


def test_declared_fault_missing_from_one_step_is_unassessed():
    data = policy(
        decision(
            steps=[
                step(
                    "off",
                    (0.0, 1.0),
                    observation([0.0], "off"),
                    {"f": observation([0.0], "off")},
                    command_state="off",
                ),
                step("on", (0.9, 1.1), observation([1.0]), {"f": observation([5.0])}),
            ]
        )
    )
    report = evaluate_diagnostics(data)
    assert report["status"] == "passed"
    del data["decisions"][0]["steps"][0]["faults"]["f"]
    report = evaluate_diagnostics(data)
    assert report["status"] == "unassessed"
    assert report["decisions"][0]["faults"][0]["outcome"] == "unassessed"
    assert "no evidence in this step" in report["decisions"][0]["faults"][0]["reasons"][0]


@pytest.mark.parametrize("empty", [[], {"corners": []}, {"corners": [{"corner": "x"}]}])
def test_empty_or_incomplete_corners_are_unassessed(empty):
    data = one_step_policy([1.0], [5.0], (0.9, 1.1))
    if isinstance(empty, dict):
        data["decisions"][0]["steps"][0]["faults"]["f"].update(empty)
    else:
        data["decisions"][0]["steps"][0]["faults"]["f"]["corners"] = empty
    report = evaluate_diagnostics(data)
    assert report["status"] == "unassessed"
    assert report["decisions"][0]["faults"][0]["outcome"] == "unassessed"


def test_undeclared_fault_in_a_step_is_unassessed():
    data = one_step_policy([1.0], [5.0], (0.9, 1.1))
    data["decisions"][0]["steps"][0]["faults"]["extra"] = observation([9.0])
    report = evaluate_diagnostics(data)
    assert report["status"] == "unassessed"
    assert any("not a declared target fault" in r for r in _step_reasons(report))


def test_failed_decision_takes_precedence_over_unassessed_in_exit_code(tmp_path, capsys):
    data = fixture_policy()
    ambiguous = copy.deepcopy(data["decisions"][0])
    unassessed = copy.deepcopy(data["decisions"][2])
    del unassessed["polarity"]
    data["decisions"] = [unassessed, ambiguous]
    path = tmp_path / "mixed.json"
    path.write_text(json.dumps(data))
    assert main([str(path)]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "failed"
    assert [d["status"] for d in report["decisions"]] == ["unassessed", "failed"]

    data["decisions"] = [unassessed]
    path.write_text(json.dumps(data))
    assert main([str(path)]) == 2


# --- multi-step scope guard ------------------------------------------------------


def _spurious_pass_policy(mismatch: str) -> dict:
    """Step 'on' accepts healthy and the fault; step 'idle' rejects it from another scope."""
    incompatible_point = {"line_crest_v": 150.0, "store_v": 60.0}
    idle_point = incompatible_point if mismatch == "step.operating_point" else POINT
    idle_polarity = "negative" if mismatch == "step.polarity" else "positive"
    idle = step(
        "idle",
        (-1.1, -0.9) if mismatch == "step.polarity" else (0.9, 1.1),
        observation([1.0], "idle", polarity=idle_polarity, point=idle_point),
        {"f": observation([5.0], "idle", polarity=idle_polarity, point=idle_point)},
        command_state="idle",
        polarity=idle_polarity,
        point=idle_point,
    )
    if mismatch == "healthy.operating_point":
        idle["healthy"]["operating_point"] = dict(incompatible_point)
    elif mismatch == "healthy.command_state":
        idle["healthy"]["command_state"] = "on"
    elif mismatch == "healthy.polarity":
        idle["healthy"]["polarity"] = "negative"
    elif mismatch == "healthy.unit":
        idle["healthy"]["unit"] = "mA"
    elif mismatch == "fault.operating_point":
        idle["faults"]["f"]["operating_point"] = dict(incompatible_point)
    elif mismatch == "fault.command_state":
        idle["faults"]["f"]["command_state"] = "on"
    elif mismatch == "fault.polarity":
        idle["faults"]["f"]["polarity"] = "negative"
    elif mismatch == "fault.unit":
        idle["faults"]["f"]["unit"] = "mA"
    return policy(
        decision(
            steps=[
                step("on", (0.9, 1.1), observation([1.0]), {"f": observation([1.05])}),
                idle,
            ]
        )
    )


@pytest.mark.parametrize(
    "mismatch",
    [
        "step.operating_point",
        "step.polarity",
        "healthy.operating_point",
        "healthy.command_state",
        "healthy.polarity",
        "healthy.unit",
        "fault.operating_point",
        "fault.command_state",
        "fault.polarity",
        "fault.unit",
    ],
)
def test_incompatible_steps_or_observations_cannot_fabricate_a_pass(mismatch):
    report = evaluate_diagnostics(_spurious_pass_policy(mismatch))
    row = report["decisions"][0]
    assert row["status"] == "unassessed"
    assert row["faults"][0]["outcome"] == "unassessed"
    assert row["faults"][0]["distinguishing_steps"] == []
    assert report["status"] == "unassessed"


def test_a_compatible_second_step_that_rejects_the_fault_is_a_real_pass():
    data = _spurious_pass_policy("none")
    report = evaluate_diagnostics(data)
    assert report["status"] == "passed"
    assert report["decisions"][0]["faults"][0]["distinguishing_steps"] == ["idle"]


# --- strict schema ---------------------------------------------------------------


def _raw(text: str, tmp_path, capsys) -> tuple[int, dict]:
    path = tmp_path / "policy.json"
    path.write_text(text)
    code = main([str(path)])
    return code, json.loads(capsys.readouterr().out)


def test_duplicate_json_keys_are_rejected(tmp_path, capsys):
    text = json.dumps(one_step_policy([1.0], [5.0], (0.9, 1.1)))
    code, report = _raw(
        text.replace('"uncertainty": 0.0', '"uncertainty": 0.0, "uncertainty": 0.0'),
        tmp_path,
        capsys,
    )
    assert code == 2
    assert report["status"] == "unassessed"
    assert any("ambiguous" in issue and "uncertainty" in issue for issue in report["issues"])
    assert len(report["policy_sha256"]) == 64


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity"])
def test_non_finite_literals_are_rejected(literal, tmp_path, capsys):
    text = json.dumps(one_step_policy([1.0], [5.0], (0.9, 1.1)))
    code, report = _raw(text.replace('"value": 5.0', f'"value": {literal}'), tmp_path, capsys)
    assert code == 2
    assert report["status"] == "unassessed"
    assert any(literal in issue for issue in report["issues"])


@pytest.mark.parametrize(
    "bad", [float("nan"), float("inf"), float("-inf"), True, "1.0", None, [1.0]]
)
def test_non_numeric_corner_values_are_rejected(bad):
    data = one_step_policy([1.0], [5.0], (0.9, 1.1))
    data["decisions"][0]["steps"][0]["faults"]["f"]["corners"][0]["value"] = bad
    report = evaluate_diagnostics(data)
    assert report["status"] == "unassessed"
    assert report["decisions"][0]["faults"][0]["outcome"] == "unassessed"


@pytest.mark.parametrize("bad", [True, "1", float("nan")])
def test_boolean_or_non_finite_uncertainty_and_window_are_rejected(bad):
    data = one_step_policy([1.0], [5.0], (0.9, 1.1))
    data["decisions"][0]["steps"][0]["uncertainty"] = bad
    assert evaluate_diagnostics(data)["status"] == "unassessed"
    data = one_step_policy([1.0], [5.0], (0.9, 1.1))
    data["decisions"][0]["steps"][0]["acceptance_window"]["upper"] = bad
    assert evaluate_diagnostics(data)["status"] == "unassessed"


@pytest.mark.parametrize(
    "where", ["policy", "decision", "step", "healthy", "fault", "window", "corner"]
)
def test_unknown_fields_are_rejected(where):
    data = one_step_policy([1.0], [5.0], (0.9, 1.1))
    row = data["decisions"][0]
    target = {
        "policy": data,
        "decision": row,
        "step": row["steps"][0],
        "healthy": row["steps"][0]["healthy"],
        "fault": row["steps"][0]["faults"]["f"],
        "window": row["steps"][0]["acceptance_window"],
        "corner": row["steps"][0]["healthy"]["corners"][0],
    }[where]
    target["misspelled"] = 1
    report = evaluate_diagnostics(data)
    assert report["status"] == "unassessed"
    assert any("unknown field" in issue for issue in report["issues"] + _step_reasons(report))


def test_schema_errors_are_unassessed():
    assert evaluate_diagnostics({})["status"] == "unassessed"
    assert evaluate_diagnostics([])["status"] == "unassessed"
    bad_version = one_step_policy([1.0], [5.0], (0.9, 1.1))
    bad_version["schema_version"] = True
    assert evaluate_diagnostics(bad_version)["status"] == "unassessed"
    bad_version["schema_version"] = 2
    assert evaluate_diagnostics(bad_version)["status"] == "unassessed"
    assert evaluate_diagnostics({"schema_version": 1, "decisions": []})["status"] == "unassessed"
    assert evaluate_diagnostics({"schema_version": 1, "decisions": [1]})["status"] == "unassessed"


@pytest.mark.parametrize(
    "mutate",
    [
        lambda row: row["steps"][0]["acceptance_window"].update(lower=2.0, upper=1.0),
        lambda row: row["steps"][0].update(uncertainty=-0.1),
        lambda row: row["steps"][0].update(faults=[]),
        lambda row: row.update(faults=["f", "f"]),
        lambda row: row["steps"][0]["healthy"]["corners"].append(
            {"corner": "corner_0", "value": 9.0}
        ),
        lambda row: row["steps"][0]["healthy"].pop("unit"),
        lambda row: row["steps"][0]["healthy"].pop("operating_point"),
    ],
)
def test_structurally_invalid_declarations_are_unassessed(mutate):
    data = one_step_policy([1.0], [5.0], (0.9, 1.1))
    mutate(data["decisions"][0])
    report = evaluate_diagnostics(data)
    assert report["status"] == "unassessed"
    assert report["decisions"][0]["status"] == "unassessed"


def test_duplicate_decision_ids_are_unassessed():
    data = one_step_policy([1.0], [5.0], (0.9, 1.1))
    data["decisions"].append(copy.deepcopy(data["decisions"][0]))
    report = evaluate_diagnostics(data)
    assert report["status"] == "unassessed"
    assert any("Duplicate decision id" in issue for issue in report["issues"])


def test_arithmetic_overflow_is_unassessed_not_a_crash():
    data = one_step_policy([1e308], [5.0], (0.9, 1.1), uncertainty=1e308)
    report = evaluate_diagnostics(data)
    assert report["status"] == "unassessed"
    assert any("finite" in r for r in _step_reasons(report))


# --- library surface -------------------------------------------------------------


def test_evaluate_diagnostics_leaves_the_policy_untouched_and_has_no_digest():
    data = one_step_policy([1.0], [5.0], (0.9, 1.1))
    snapshot = copy.deepcopy(data)
    report = evaluate_diagnostics(data)
    assert data == snapshot
    assert report["policy_sha256"] is None
    assert report["release_eligible"] is False
    assert "release approval" in report["scope"]


def test_analyze_diagnostics_binds_the_report_to_the_file_digest(tmp_path):
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(one_step_policy([1.0], [5.0], (0.9, 1.1))))
    report = analyze_diagnostics(path)
    assert report["policy_sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert report["status"] == "passed"
    path.write_text("{not json")
    report = analyze_diagnostics(path)
    assert report["status"] == "unassessed"
    assert any("not valid JSON" in issue for issue in report["issues"])


def test_missing_policy_file_is_unassessed(tmp_path, capsys):
    assert main([str(tmp_path / "absent.json")]) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "unassessed"
    assert report["release_eligible"] is False
    assert report["issues"]


# --- healthy scope defects never reach the window check (PR #11240 review) ----------


@pytest.mark.parametrize(
    "mutate",
    [
        lambda h: h.update(unit="mA"),
        lambda h: h.update(operating_point={**POINT, "store_v": 48.0}),
        lambda h: h.update(polarity="negative"),
        lambda h: h.update(command_state="off"),
        lambda h: h.update(polarity="   "),
        lambda h: h.update(operating_point={}),
    ],
    ids=["unit", "operating_point", "polarity", "command_state", "blank_polarity", "empty_point"],
)
def test_healthy_scope_defect_outside_window_is_unassessed_not_failed(mutate):
    data = one_step_policy([5.0], [0.5], (0.0, 1.0))
    mutate(data["decisions"][0]["steps"][0]["healthy"])
    report = evaluate_diagnostics(data)
    assert report["status"] == "unassessed"
    assert report["decisions"][0]["status"] == "unassessed"
    healthy = report["decisions"][0]["steps"][0]["healthy"]
    assert healthy["within_window"] is None
