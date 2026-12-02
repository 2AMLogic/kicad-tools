"""Tests for ``kct transient-device-stress`` (Issue #11485)."""

from __future__ import annotations

import copy
import json
import math
from pathlib import Path

import pytest

from kicad_tools.analysis.transient_device_stress import (
    DeviceStressError,
    SoaCurve,
    build_device_stress_report,
)
from kicad_tools.cli import main

HEADER = "time,vd,vs,id,run"


def device(**over):
    spec = {
        "id": "Q1",
        "drain_voltage_channel": "vd",
        "source_voltage_channel": "vs",
        "drain_current_channel": "id",
        "time_column": "time",
        "time_unit": "s",
        "voltage_unit": "V",
        "current_unit": "A",
        "current_sign_convention": "into_drain_positive",
    }
    spec.update(over)
    return spec


def write(tmp_path: Path, rows, spec=None, *, header=HEADER, devices=None, name="c.csv"):
    """Write a capture and spec; returns the spec path."""
    (tmp_path / name).write_text(header + "\n" + "\n".join(rows) + "\n")
    doc = spec if spec is not None else {"capture": name, "devices": devices or [device()]}
    path = tmp_path / "spec.json"
    path.write_text(json.dumps(doc))
    return path


def report(tmp_path, rows, **kw):
    return build_device_stress_report(write(tmp_path, rows, **kw))["devices"][0]


REGRESSION = ["0,500,0,1,r1", "1,100,0,50,r1"]


def test_minimal_regression_peak_is_second_row(tmp_path):
    dev = report(tmp_path, REGRESSION)
    peak = dev["peak_forward_power"]
    assert peak["power_w"] == 5000.0
    assert (peak["row_index"], peak["vds_v"], peak["id_a"]) == (1, 100.0, 50.0)
    assert peak["tie_count"] == 1 and peak["case_id"] == "r1"
    assert dev["coverage"]["min_step_s"] == 1.0
    assert len(dev["capture"]["sha256"]) == 64


def test_tie_breaks_on_first_row(tmp_path):
    dev = report(tmp_path, ["0,10,0,1,r", "1,5,0,2,r", "2,1,0,1,r"])
    assert dev["peak_forward_power"]["row_index"] == 0
    assert dev["peak_forward_power"]["tie_count"] == 2


def test_units_and_sign_convention(tmp_path):
    over = {
        "time_unit": "us",
        "voltage_unit": "kV",
        "current_unit": "mA",
        "current_sign_convention": "out_of_drain_positive",
    }
    dev = report(tmp_path, ["0,0.1,0,-1000,r", "2,0.2,0,-500,r"], devices=[device(**over)])
    peak = dev["peak_forward_power"]
    assert peak["row_index"] == 0
    assert peak["vds_v"] == pytest.approx(100.0)
    assert peak["id_a"] == pytest.approx(1.0)
    assert peak["id_raw"] == -1000.0
    assert dev["coverage"]["duration_s"] == pytest.approx(2e-6)


def test_floating_source_and_extra_columns_and_bom(tmp_path):
    (tmp_path / "c.csv").write_bytes(
        "﻿time,vd,vs,id,note,run\n0,60,10,2,hello,r\n1,70,10,3,world,r\n".encode()
    )
    spec = tmp_path / "spec.json"
    spec.write_text(json.dumps({"capture": "c.csv", "devices": [device()]}))
    dev = build_device_stress_report(spec)["devices"][0]
    assert dev["peak_forward_power"]["vds_v"] == 60.0
    assert dev["peak_forward_power"]["vs_v"] == 10.0
    assert dev["peak_forward_power"]["power_w"] == 180.0


def test_reverse_conduction_and_negative_energy_are_separated(tmp_path):
    rows = ["0,10,0,1,r", "1,-2,0,-3,r", "2,5,0,-1,r", "3,0,0,0,r"]
    dev = report(tmp_path, rows)
    assert dev["forward_quadrant_sample_count"] == 1
    assert dev["peak_forward_power"]["row_index"] == 0
    rev = dev["reverse_conduction"]
    assert rev["sample_count"] == 1 and rev["peak_power"]["row_index"] == 1
    assert rev["peak_power"]["power_w"] == 6.0
    e = dev["terminal_energy"]
    # power series: 10, 6, -5, 0 at t = 0..3 -> split by quadrant, trapezoid each
    assert e["forward_terminal_energy_j"] == pytest.approx(5.0)
    assert e["reverse_conduction_energy_j"] == pytest.approx(6.0 / 2 + 6.0 / 2)
    assert e["negative_terminal_energy_j"] == pytest.approx(-5.0)
    assert e["net_terminal_energy_j"] == pytest.approx(5.0 + 6.0 - 5.0)
    assert rev["energy_j"] == e["reverse_conduction_energy_j"]
    text = json.dumps(dev).lower()
    assert "dissipation" not in text.replace("channel dissipation", "")


def test_conventions_say_terminal_energy_is_not_channel_dissipation(tmp_path):
    doc = build_device_stress_report(write(tmp_path, REGRESSION))
    assert "not resistive channel dissipation" in doc["conventions"]["terminal_energy"]


def test_all_reverse_capture_has_no_forward_peak(tmp_path):
    dev = report(tmp_path, ["0,-5,0,-1,r", "1,-6,0,-2,r"])
    assert dev["peak_forward_power"] is None
    assert dev["forward_quadrant_sample_count"] == 0
    assert dev["reverse_conduction"]["sample_count"] == 2


def test_power_threshold_spans(tmp_path):
    rows = [
        "0,10,0,1,r",  # 10
        "1,10,0,5,r",  # 50 span A
        "2,10,0,6,r",  # 60 span A
        "3,10,0,1,r",  # 10
        "4,10,0,8,r",  # 80 span B (single sample)
        "5,10,0,1,r",
    ]
    thr = report(tmp_path, rows, devices=[device(power_threshold_w=50)])["power_threshold"]
    assert thr["above_threshold_sample_count"] == 3
    a, b = thr["spans"]
    assert (a["start_row"], a["end_row"], a["sample_count"]) == (1, 2, 2)
    assert a["duration_s"] == 1.0 and a["peak_power_w"] == 60.0 and a["peak_row"] == 2
    assert (a["prev_time_s"], a["next_time_s"]) == (0.0, 3.0)
    assert b["duration_s"] == 0.0 and (b["prev_time_s"], b["next_time_s"]) == (3.0, 5.0)
    assert thr["total_span_duration_s"] == 1.0


def test_threshold_span_at_capture_edges_has_null_brackets(tmp_path):
    thr = report(tmp_path, ["0,10,0,9,r", "1,10,0,9,r"], devices=[device(power_threshold_w=1)])[
        "power_threshold"
    ]
    (span,) = thr["spans"]
    assert span["prev_time_s"] is None and span["next_time_s"] is None


def test_model_assumptions_preserved_or_null(tmp_path):
    assumptions = {"terminal_capacitance": "Coss 120 pF", "gate_charge": {"qg_nc": 40}}
    dev = report(tmp_path, REGRESSION, devices=[device(model_assumptions=assumptions)])
    assert dev["model_assumptions"] == assumptions
    assert report(tmp_path, REGRESSION)["model_assumptions"] is None


# ---- SOA -------------------------------------------------------------------

# Constant 1 kW between 10 V and 100 V: I = 1000 / V.
SOA = {
    "points": [{"vds_v": 10, "id_a": 100}, {"vds_v": 100, "id_a": 10}],
    "vds_max_v": 120,
    "case_temperature_c": 25,
    "pulse_duration_s": 10,
}


def soa_device(**over):
    return device(capture_case_temperature_c=25, soa=copy.deepcopy(SOA), **over)


def test_soa_log_log_interpolation_constant_power(tmp_path):
    dev = report(tmp_path, ["0,50,0,10,r", "1,50,0,25,r"], devices=[soa_device()])
    soa = dev["soa"]
    w = soa["max_ratio_witness"]
    assert w["row_index"] == 1
    assert w["soa_id_limit_a"] == pytest.approx(20.0)
    assert w["ratio"] == pytest.approx(1.25)
    assert soa["exceeded_sample_count"] == 1
    assert soa["worst_exceedance_witness"]["row_index"] == 1
    assert soa["peak_power_exceedance_witness"]["row_index"] == 1
    assert soa["status"] == "exceeds_soa"


def test_soa_power_law_segment(tmp_path):
    # I = 100 * (V/10) ** -0.5 between (10, 100) and (1000, 10): I(100) = 100 / sqrt(10)
    curve = {
        "points": [{"vds_v": 10, "id_a": 100}, {"vds_v": 1000, "id_a": 10}],
        "vds_max_v": 1200,
        "case_temperature_c": 25,
        "pulse_duration_s": 10,
    }
    dev = report(
        tmp_path,
        ["0,100,0,1,r", "1,10,0,1,r", "2,1000,0,1,r"],
        devices=[device(capture_case_temperature_c=25, soa=curve)],
    )
    limits = {dev["soa"]["max_ratio_witness"]["row_index"]: dev["soa"]["max_ratio_witness"]}
    assert limits[2]["soa_id_limit_a"] == pytest.approx(10.0)  # exactly at a vertex
    assert dev["soa"]["in_domain_sample_count"] == 3
    row0 = report(
        tmp_path,
        ["0,100,0,1,r", "1,100,0,1,r"],
        devices=[device(capture_case_temperature_c=25, soa=curve)],
    )["soa"]["max_ratio_witness"]
    assert row0["soa_id_limit_a"] == pytest.approx(100 / math.sqrt(10))


def test_soa_within_curve_status_and_margin_witness(tmp_path):
    dev = report(tmp_path, ["0,50,0,10,r", "1,20,0,5,r"], devices=[soa_device()])
    soa = dev["soa"]
    assert soa["status"] == "within_soa" and dev["information_gaps"] == []
    assert soa["exceeded_sample_count"] == 0
    assert soa["worst_exceedance_witness"] is None
    assert soa["max_ratio_witness"]["row_index"] == 0
    assert soa["max_ratio_witness"]["ratio"] == pytest.approx(0.5)


def test_soa_exceedance_spans(tmp_path):
    rows = ["0,50,0,10,r", "1,50,0,30,r", "2,50,0,40,r", "3,50,0,10,r", "4,50,0,25,r"]
    soa = report(tmp_path, rows, devices=[soa_device()])["soa"]
    first, second = soa["exceedance_spans"]
    assert (first["start_row"], first["end_row"]) == (1, 2)
    assert first["peak_row"] == 2 and first["peak_ratio"] == pytest.approx(2.0)
    assert first["peak_power_w"] == 2000.0
    assert first["prev_time_s"] == 0.0 and first["next_time_s"] == 3.0
    assert (second["start_row"], second["end_row"]) == (4, 4)
    assert soa["worst_exceedance_witness"]["row_index"] == 2


def test_soa_vds_rating_exceedance(tmp_path):
    dev = report(tmp_path, ["0,50,0,1,r", "1,130,0,0.01,r"], devices=[soa_device()])
    rating = dev["soa"]["vds_max_exceedance"]
    assert rating["exceeded_sample_count"] == 1 and rating["witness"]["row_index"] == 1
    assert dev["soa"]["status"] == "exceeds_soa"
    assert dev["soa"]["undefined_domain"]["above_max_count"] == 1


def test_soa_undefined_domain_is_never_extrapolated(tmp_path):
    rows = ["0,5,0,1000,r", "1,50,0,1,r", "2,110,0,1,r"]
    dev = report(tmp_path, rows, devices=[soa_device()])
    soa = dev["soa"]
    und = soa["undefined_domain"]
    assert (und["below_min_count"], und["above_max_count"]) == (1, 1)
    assert und["below_min_witness"]["row_index"] == 0
    assert und["above_max_witness"]["row_index"] == 2
    assert soa["in_domain_sample_count"] == 1
    assert soa["exceeded_sample_count"] == 0
    assert soa["status"] == "undefined_domain"


def test_soa_ignores_reverse_conduction(tmp_path):
    dev = report(tmp_path, ["0,-50,0,-500,r", "1,50,0,1,r"], devices=[soa_device()])
    assert dev["soa"]["in_domain_sample_count"] == 1
    assert dev["soa"]["exceeded_sample_count"] == 0


def test_soa_curve_limit_a_enforces_domain_bounds():
    curve = SoaCurve(
        points=tuple((float(p["vds_v"]), float(p["id_a"])) for p in SOA["points"]),
        vds_max_v=float(SOA["vds_max_v"]),
        case_temperature_c=float(SOA["case_temperature_c"]),
        pulse_duration_s=float(SOA["pulse_duration_s"]),
    )
    assert curve.limit_a(10.0) == pytest.approx(100.0)
    assert curve.limit_a(50.0) == pytest.approx(20.0)
    assert curve.limit_a(100.0) == pytest.approx(10.0)
    for out_of_bounds in (5.0, 110.0, 150.0, float("nan")):
        with pytest.raises(ValueError, match="outside SOA curve domain"):
            curve.limit_a(out_of_bounds)


def gap_codes(dev):
    return {g["code"] for g in dev["information_gaps"]}


def test_information_gaps_missing_conditions(tmp_path):
    soa = copy.deepcopy(SOA)
    del soa["case_temperature_c"], soa["pulse_duration_s"]
    dev = report(tmp_path, REGRESSION, devices=[device(soa=soa)])
    assert gap_codes(dev) == {
        "soa_case_temperature_missing",
        "capture_case_temperature_missing",
        "soa_pulse_duration_missing",
    }
    for gap in dev["information_gaps"]:
        assert gap["message"]


def test_information_gap_unqualified_within_soa(tmp_path):
    dev = report(tmp_path, ["0,50,0,1,r", "1,50,0,2,r"], devices=[device(soa=copy.deepcopy(SOA))])
    assert dev["soa"]["status"] == "within_soa_unqualified"


def test_information_gap_capture_hotter_than_soa(tmp_path):
    dev = report(
        tmp_path,
        ["0,50,0,1,r", "1,50,0,2,r"],
        devices=[device(capture_case_temperature_c=100, soa=copy.deepcopy(SOA))],
    )
    assert gap_codes(dev) == {"capture_temperature_exceeds_soa_temperature"}


def test_information_gap_excursion_longer_than_pulse(tmp_path):
    soa = copy.deepcopy(SOA)
    soa["pulse_duration_s"] = 1.5
    rows = ["0,50,0,30,r", "1,50,0,30,r", "2,50,0,30,r", "3,50,0,1,r"]
    dev = report(tmp_path, rows, devices=[device(capture_case_temperature_c=25, soa=soa)])
    assert "excursion_exceeds_soa_pulse_duration" in gap_codes(dev)


def test_information_gap_multiple_excursions(tmp_path):
    rows = ["0,50,0,30,r", "1,50,0,1,r", "2,50,0,30,r"]
    dev = report(tmp_path, rows, devices=[soa_device()])
    assert gap_codes(dev) == {"multiple_excursions_vs_single_pulse_curve"}


def test_information_gap_multiple_threshold_spans(tmp_path):
    rows = ["0,50,0,30,r", "1,50,0,1,r", "2,50,0,30,r"]
    dev = report(tmp_path, rows, devices=[soa_device(power_threshold_w=1000)])
    assert "multiple_excursions_vs_single_pulse_curve" in gap_codes(dev)


def test_information_gap_coarse_sampling(tmp_path):
    soa = copy.deepcopy(SOA)
    soa["pulse_duration_s"] = 0.5
    dev = report(
        tmp_path,
        ["0,50,0,1,r", "1,50,0,2,r"],
        devices=[device(capture_case_temperature_c=25, soa=soa)],
    )
    assert gap_codes(dev) == {"sample_spacing_exceeds_soa_pulse_duration"}


def test_no_soa_means_no_gaps(tmp_path):
    dev = report(tmp_path, REGRESSION)
    assert dev["soa"] is None and dev["information_gaps"] == []


# ---- isolation -------------------------------------------------------------


def two_device_spec(**second):
    low = {
        "id": "LS",
        "drain_voltage_channel": "vsw",
        "source_voltage_channel": "gnd",
        "drain_current_channel": "ils",
        **second,
    }
    return {
        "capture": "c.csv",
        "devices": [
            device(
                id="HS",
                drain_voltage_channel="vbus",
                source_voltage_channel="vsw",
                drain_current_channel="ihs",
            ),
            device(**low),
        ],
    }


def test_half_bridge_devices_share_a_voltage_node(tmp_path):
    header = "time,vbus,vsw,gnd,ihs,ils,run"
    rows = ["0,400,0,0,1,-1,r", "1,400,400,0,0,50,r"]
    doc = build_device_stress_report(write(tmp_path, rows, spec=two_device_spec(), header=header))
    hs, ls = doc["devices"]
    assert hs["peak_forward_power"]["power_w"] == 400.0  # row 0: Vds 400 V x 1 A
    assert ls["peak_forward_power"]["power_w"] == 400 * 50.0  # row 1: Vds 400 V x 50 A
    assert ls["peak_forward_power"]["vs_v"] == 0.0
    assert doc["summary"]["devices"] == 2


def test_shared_drain_current_channel_is_refused(tmp_path):
    header = "time,vbus,vsw,gnd,ihs,ils,run"
    spec = two_device_spec(drain_current_channel="ihs")
    with pytest.raises(DeviceStressError, match="share drain_current_channel"):
        build_device_stress_report(
            write(tmp_path, ["0,1,1,1,1,1,r", "1,1,1,1,1,1,r"], spec=spec, header=header)
        )


def test_devices_from_separate_acquisitions_stay_isolated(tmp_path):
    (tmp_path / "a.csv").write_text("time,vd,vs,id,run\n0,10,0,1,a\n1,20,0,2,a\n")
    (tmp_path / "b.csv").write_text("time,vd,vs,id,run\n0,100,0,5,b\n1,50,0,1,b\n")
    spec = {
        "devices": [device(id="A", capture="a.csv"), device(id="B", capture="b.csv")],
    }
    path = tmp_path / "spec.json"
    path.write_text(json.dumps(spec))
    a, b = build_device_stress_report(path)["devices"]
    assert (a["case_id"], b["case_id"]) == ("a", "b")
    assert a["peak_forward_power"]["power_w"] == 40.0
    assert b["peak_forward_power"]["power_w"] == 500.0
    assert a["capture"]["path"].endswith("a.csv") and b["capture"]["path"].endswith("b.csv")


def test_channel_missing_in_own_capture_is_refused_even_if_another_has_it(tmp_path):
    (tmp_path / "a.csv").write_text("time,vd,vs,id,run\n0,10,0,1,a\n1,20,0,2,a\n")
    (tmp_path / "b.csv").write_text("time,vd,vs,ix,run\n0,10,0,1,b\n1,20,0,2,b\n")
    spec = {"devices": [device(id="A", capture="a.csv"), device(id="B", capture="b.csv")]}
    path = tmp_path / "spec.json"
    path.write_text(json.dumps(spec))
    with pytest.raises(DeviceStressError, match="column 'id' not found"):
        build_device_stress_report(path)


def test_capture_override_replaces_spec_default_but_not_device_capture(tmp_path):
    (tmp_path / "default.csv").write_text("time,vd,vs,id,run\n0,1,0,1,d\n1,1,0,1,d\n")
    (tmp_path / "own.csv").write_text("time,vd,vs,id,run\n0,2,0,1,o\n1,2,0,1,o\n")
    (tmp_path / "over.csv").write_text("time,vd,vs,id,run\n0,3,0,1,v\n1,3,0,1,v\n")
    spec = {
        "capture": "default.csv",
        "devices": [device(id="A"), device(id="B", capture="own.csv")],
    }
    path = tmp_path / "spec.json"
    path.write_text(json.dumps(spec))
    a, b = build_device_stress_report(path)["devices"]
    assert (a["case_id"], b["case_id"]) == ("d", "o")
    a, b = build_device_stress_report(path, tmp_path / "over.csv")["devices"]
    assert (a["case_id"], b["case_id"]) == ("v", "o")


# ---- refusals --------------------------------------------------------------


def refused(tmp_path, rows=None, *, match, **kw):
    rows = REGRESSION if rows is None else rows
    with pytest.raises(DeviceStressError, match=match):
        build_device_stress_report(write(tmp_path, rows, **kw))


@pytest.mark.parametrize(
    ("over", "match"),
    [
        ({"drain_voltage_channel": ""}, "drain_voltage_channel must be a non-empty"),
        ({"time_column": None}, "time_column must be a non-empty"),
        ({"time_unit": "min"}, "time_unit must be one of"),
        ({"time_unit": None}, "time_unit must be one of"),
        ({"voltage_unit": "v"}, "voltage_unit must be one of"),
        ({"current_unit": "mA2"}, "current_unit must be one of"),
        ({"current_sign_convention": "sink"}, "current_sign_convention must be one of"),
        ({"current_sign_convention": None}, "current_sign_convention must be one of"),
        ({"drain_current_channel": "vd"}, "must all be different"),
        ({"power_threshold_w": 0}, "power_threshold_w: must be positive"),
        ({"power_threshold_w": -3}, "power_threshold_w: must be positive"),
        ({"bogus": 1}, "unknown field 'bogus'"),
        ({"model_assumptions": [1]}, "model_assumptions must be an object"),
        ({"case_id": ""}, "case_id must be a non-empty"),
    ],
)
def test_device_field_refusals(tmp_path, over, match):
    bad = device(**over)
    if over.get("time_column", 1) is None or over.get("time_unit", 1) is None:
        bad = {k: v for k, v in bad.items() if v is not None}
    if over.get("current_sign_convention", 1) is None:
        bad = {k: v for k, v in bad.items() if v is not None}
    refused(tmp_path, match=match, devices=[bad])


def test_missing_required_fields_are_refused(tmp_path):
    bad = device()
    del bad["current_sign_convention"], bad["time_unit"]
    refused(tmp_path, match="current_sign_convention must be one of", devices=[bad])


@pytest.mark.parametrize(
    ("spec", "match"),
    [
        ({"capture": "c.csv", "devices": []}, "devices must be a non-empty array"),
        ({"capture": "c.csv"}, "devices must be a non-empty array"),
        ({"capture": "c.csv", "devices": [device(), device()]}, "duplicate device id"),
        ({"devices": [device()]}, "no capture"),
        ({"capture": "c.csv", "devices": [device()], "extra": 1}, "unknown field 'extra'"),
        ([], "object required"),
    ],
)
def test_spec_refusals(tmp_path, spec, match):
    refused(tmp_path, match=match, spec=spec)


@pytest.mark.parametrize(
    "field",
    ["time_unit", "voltage_unit", "current_unit", "current_sign_convention"],
)
@pytest.mark.parametrize("bad_value", [["s"], {"unit": "s"}])
def test_device_enum_unhashable_values_raise_device_stress_error(tmp_path, field, bad_value):
    refused(tmp_path, match=f"{field} must be one of", devices=[device(**{field: bad_value})])


def test_padded_device_id_accepted_and_stored_trimmed(tmp_path):
    dev = report(tmp_path, REGRESSION, devices=[device(id=" Q1 ")])
    assert dev["id"] == "Q1"


@pytest.mark.parametrize("ids", [("Q1", " Q1 "), (" Q1 ", "Q1")])
def test_padded_duplicate_device_ids_refused_in_either_order(tmp_path, ids):
    first, second = ids
    spec = {
        "capture": "c.csv",
        "devices": [
            device(id=first),
            device(id=second, drain_current_channel="id2"),
        ],
    }
    refused(
        tmp_path,
        rows=["0,500,0,1,1,r1", "1,100,0,50,50,r1"],
        header="time,vd,vs,id,id2,run",
        match="duplicate device id 'Q1'",
        spec=spec,
    )


def test_missing_spec_and_capture_and_bad_json(tmp_path):
    with pytest.raises(DeviceStressError, match="cannot read spec"):
        build_device_stress_report(tmp_path / "nope.json")
    spec = write(tmp_path, REGRESSION, spec={"capture": "gone.csv", "devices": [device()]})
    with pytest.raises(DeviceStressError, match="cannot read capture"):
        build_device_stress_report(spec)
    spec.write_text("{not json")
    with pytest.raises(DeviceStressError, match="not valid JSON"):
        build_device_stress_report(spec)
    spec.write_text('{"capture": "c.csv", "capture": "d.csv", "devices": []}')
    with pytest.raises(DeviceStressError, match="duplicate object key"):
        build_device_stress_report(spec)


def test_missing_channel_in_capture(tmp_path):
    refused(tmp_path, match="column 'id' not found", header="time,vd,vs,ix,run")


def test_duplicate_csv_header(tmp_path):
    refused(tmp_path, match="duplicate column name 'vd'", header="time,vd,vs,id,vd,run")


@pytest.mark.parametrize(
    ("rows", "match"),
    [
        (["0,1,0,1,r", "0,2,0,1,r"], "not strictly increasing"),
        (["1,1,0,1,r", "0,2,0,1,r"], "not strictly increasing"),
        (["0,1,0,1,r"], "at least 2 samples"),
        (["0,1,0,x,r", "1,2,0,1,r"], "non-numeric value 'x'"),
        (["0,1,0,nan,r", "1,2,0,1,r"], "non-finite value"),
        (["0,inf,0,1,r", "1,2,0,1,r"], "non-finite value"),
        (["0,1,0,1,r", "1,2,0,1"], "row 1 has 4 values"),
    ],
)
def test_sample_refusals(tmp_path, rows, match):
    refused(tmp_path, rows, match=match)


def test_case_id_refusals(tmp_path):
    no_case = "time,vd,vs,id"
    rows = ["0,1,0,1", "1,2,0,1"]
    refused(tmp_path, rows, match="no case_id", header=no_case)
    # a declared id is enough without a case column
    assert report(tmp_path, rows, header=no_case, devices=[device(case_id="x")])["case_id"] == "x"
    refused(tmp_path, ["0,1,0,1,a", "1,2,0,1,b"], match="mixed runs")
    refused(tmp_path, REGRESSION, match="does not match", devices=[device(case_id="other")])
    refused(
        tmp_path,
        REGRESSION,
        match="case column 'nope' not found",
        devices=[device(case_column="nope")],
    )


def test_declared_case_id_matching_column_is_accepted(tmp_path):
    dev = report(tmp_path, REGRESSION, devices=[device(case_id="r1")])
    assert dev["case_id"] == "r1" and dev["case_column"] == "run"


@pytest.mark.parametrize(
    ("mutate", "match"),
    [
        (lambda s: s.update(points=[{"vds_v": 10, "id_a": 100}]), "at least 2 vertices"),
        (lambda s: s.update(points="x"), "at least 2 vertices"),
        (
            lambda s: s.update(points=[{"vds_v": 10, "id_a": 100}, {"vds_v": 10, "id_a": 50}]),
            "strictly increasing",
        ),
        (
            lambda s: s.update(points=[{"vds_v": 100, "id_a": 10}, {"vds_v": 10, "id_a": 100}]),
            "strictly increasing",
        ),
        (
            lambda s: s.update(points=[{"vds_v": 10, "id_a": 0}, {"vds_v": 100, "id_a": 10}]),
            "id_a: must be positive",
        ),
        (
            lambda s: s.update(points=[{"vds_v": -1, "id_a": 5}, {"vds_v": 100, "id_a": 10}]),
            "vds_v: must be positive",
        ),
        (
            lambda s: s.update(points=[{"vds_v": 10, "id_a": 1e999}, {"vds_v": 100, "id_a": 10}]),
            "id_a: finite number required",
        ),
        (lambda s: s.update(vds_max_v=0), "vds_max_v: must be positive"),
        (lambda s: s.pop("vds_max_v"), "vds_max_v: finite number required"),
        (lambda s: s.update(vds_max_v=50), "exceeds vds_max_v"),
        (lambda s: s.update(pulse_duration_s=0), "pulse_duration_s: must be positive"),
        (lambda s: s.update(case_temperature_c="hot"), "case_temperature_c: finite number"),
        (lambda s: s.update(extra=1), "unknown field 'extra'"),
    ],
)
def test_soa_polyline_refusals(tmp_path, mutate, match):
    soa = copy.deepcopy(SOA)
    mutate(soa)
    refused(tmp_path, match=match, devices=[device(soa=soa)])


# ---- CLI -------------------------------------------------------------------


def run_cli(tmp_path, capsys, *extra, rows=None, devices=None):
    spec = write(tmp_path, REGRESSION if rows is None else rows, devices=devices)
    code = main(["transient-device-stress", str(spec), *extra])
    return code, capsys.readouterr()


def test_cli_json_report_and_output_file(tmp_path, capsys):
    out = tmp_path / "report.json"
    code, cap = run_cli(tmp_path, capsys, "--format", "json", "-o", str(out))
    assert code == 0
    doc = json.loads(cap.out)
    assert doc["success"] is True and doc["command"] == "transient-device-stress"
    assert doc["devices"][0]["peak_forward_power"]["power_w"] == 5000.0
    assert json.loads(out.read_text()) == doc


def test_cli_text_report(tmp_path, capsys):
    code, cap = run_cli(tmp_path, capsys)
    assert code == 0
    assert "peak forward Vds x Id 5000 W at row 1" in cap.out
    assert "not channel dissipation" in cap.out


def test_cli_text_report_with_soa_and_gaps(tmp_path, capsys):
    soa = copy.deepcopy(SOA)
    del soa["pulse_duration_s"]
    code, cap = run_cli(
        tmp_path,
        capsys,
        rows=["0,50,0,10,r", "1,50,0,30,r"],
        devices=[device(power_threshold_w=1000, soa=soa)],
    )
    assert code == 0
    assert "SOA: exceeds_soa (1 samples over" in cap.out
    assert "information gap [soa_pulse_duration_missing]" in cap.out
    assert ">= 1000 W: 1 samples in 1 spans" in cap.out


def test_cli_refusal_json_and_nothing_written(tmp_path, capsys):
    out = tmp_path / "report.json"
    bad = device(time_unit="bogus")
    code, cap = run_cli(tmp_path, capsys, "--format", "json", "-o", str(out), devices=[bad])
    assert code == 1
    doc = json.loads(cap.out)
    assert doc["success"] is False and doc["command"] == "transient-device-stress"
    assert "time_unit" in doc["error"]
    assert not out.exists()


def test_cli_refusal_text_goes_to_stderr(tmp_path, capsys):
    code, cap = run_cli(tmp_path, capsys, devices=[device(time_unit="bogus")])
    assert code == 1 and cap.out == "" and cap.err.startswith("Error: ")


def test_cli_missing_spec(tmp_path, capsys):
    code = main(["transient-device-stress", str(tmp_path / "none.json"), "--format", "json"])
    doc = json.loads(capsys.readouterr().out)
    assert code == 1 and doc["success"] is False


def test_cli_capture_flag_overrides_default(tmp_path, capsys):
    spec = write(tmp_path, REGRESSION)
    (tmp_path / "other.csv").write_text("time,vd,vs,id,run\n0,3,0,2,z\n1,4,0,2,z\n")
    code = main(
        [
            "transient-device-stress",
            str(spec),
            "--capture",
            str(tmp_path / "other.csv"),
            "--format",
            "json",
        ]
    )
    doc = json.loads(capsys.readouterr().out)
    assert code == 0
    assert doc["devices"][0]["case_id"] == "z"
    assert doc["inputs"]["capture_override"] == str(tmp_path / "other.csv")


def test_cli_unwritable_output_refused(tmp_path, capsys):
    code, cap = run_cli(
        tmp_path, capsys, "--format", "json", "-o", str(tmp_path / "no" / "such" / "r.json")
    )
    assert code == 1 and json.loads(cap.out)["success"] is False
