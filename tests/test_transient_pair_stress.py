"""Time-aligned pair voltage stress from a transient capture (``kct transient-pair-stress``, #11273).

The per-net ``{min, max}`` voltage maps of #4411 bound every net pair by
independent interval differencing, which assumes each net hits its extreme at
the same instant.  Nets that move together (common mode) are therefore
overstated: in the issue's 120 V supercapacitor bank the two connector pins'
independent ranges allow 578.71 V while the largest simultaneous differential
is 120.03 V.

The command reads a time-aligned CSV capture, maps channels to KiCad nets and
reports -- per pair -- the largest *simultaneous* |V(a) - V(b)| with the actual
witness row, beside the range bound.  It records the caller's capture class
and applies no insulation rule.
"""

from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

import pytest

from kicad_tools.cli.commands.transient_pair_stress import (
    parse_channel_specs,
    run_transient_pair_stress_command,
)
from kicad_tools.cli.parser import create_parser
from kicad_tools.creepage.transient_stress import (
    CAPTURE_CLASSES,
    TransientStressError,
    build_pair_stress_report,
)

# The issue's minimal example: both time-aligned differences are -120 V while
# the independent per-net ranges allow 320 V.
ISSUE_CSV = "time_s,outer,return\n0,-120,0\n0.000001,80,200\n"
ISSUE_MAP = {"outer": "BANK_OUTER", "return": "BANK_RETURN"}


def _sha(path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write(tmp_path, text: str = ISSUE_CSV, name: str = "cap.csv"):
    path = tmp_path / name
    path.write_text(text)
    return path


def _report(tmp_path, text: str = ISSUE_CSV, mapping=ISSUE_MAP, **overrides):
    kwargs = {
        "reference_note": "neutral (floating bank)",
        "capture_class": "switching_transient",
    }
    kwargs.update(overrides)
    return build_pair_stress_report([_write(tmp_path, text)], mapping, **kwargs)


def _cli_args(captures, format="json", mapping=ISSUE_MAP, **overrides):
    kwargs = {
        "captures": [str(c) for c in captures],
        "channels": [f"{ch}={net}" for ch, net in mapping.items()],
        "reference": None,
        "reference_note": "neutral (floating bank)",
        "capture_class": "switching_transient",
        "time_column": "time_s",
        "case_column": None,
        "pair": None,
        "output": None,
        "format": format,
    }
    kwargs.update(overrides)
    return SimpleNamespace(**kwargs)


# ---------------------------------------------------------------------------
# The issue's example
# ---------------------------------------------------------------------------


def test_issue_example_witness_and_range_bound(tmp_path):
    doc = _report(tmp_path)

    assert doc["command"] == "transient-pair-stress"
    assert doc["success"] is True
    assert doc["capture_class"] == "switching_transient"
    assert doc["insulation_rule_applied"] is False
    assert doc["units"] == {"voltage": "V", "time": "s"}

    assert len(doc["pairs"]) == 1
    pair = doc["pairs"][0]
    assert pair["nets"] == ["BANK_OUTER", "BANK_RETURN"]
    assert pair["channels"] == ["outer", "return"]
    assert pair["max_abs_dv"] == pytest.approx(120.0)

    witness = pair["witness"]
    assert witness["row_index"] == 0
    assert witness["time_s"] == 0.0
    assert witness["dv_signed"] == pytest.approx(-120.0)
    assert witness["tie_count"] == 2
    nodes = witness["nodes"]
    assert nodes["BANK_OUTER"] == {
        "channel": "outer",
        "value": -120.0,
        "capture": str(tmp_path / "cap.csv"),
    }
    assert nodes["BANK_RETURN"]["value"] == 0.0
    assert nodes["BANK_RETURN"]["channel"] == "return"

    bound = pair["range_bound"]
    assert bound["max_a_minus_min_b"] == pytest.approx(80.0)  # 80 - 0
    assert bound["max_b_minus_min_a"] == pytest.approx(320.0)  # 200 - (-120)
    assert bound["max_abs_dv"] == pytest.approx(320.0)
    assert bound["a_min"] == -120.0 and bound["a_max"] == 80.0
    assert bound["b_min"] == 0.0 and bound["b_max"] == 200.0
    assert pair["range_bound_excess"] == pytest.approx(200.0)


def test_tie_rule_reports_the_first_row(tmp_path):
    # Rows 1 and 3 both reach |dV| = 100; row 0 and 2 are smaller.  The witness
    # is the first attaining row, and the report states the rule.
    text = "t,a,b\n0,0,90\n1,100,0\n2,50,0\n3,0,-100\n"
    doc = _report(tmp_path, text, {"a": "A", "b": "B"}, time_column="t")

    pair = doc["pairs"][0]
    assert pair["max_abs_dv"] == pytest.approx(100.0)
    assert pair["witness"]["row_index"] == 1
    assert pair["witness"]["dv_signed"] == pytest.approx(100.0)
    assert pair["witness"]["tie_count"] == 2
    assert "first row" in doc["conventions"]["tie_rule"]
    assert doc["conventions"]["tie_rule"] == (
        "the witness is the first row (lowest row_index) attaining max_abs_dv; "
        "later rows with an equal |dV| are not reported (tie_count counts them)"
    )


def test_common_mode_movement_is_not_a_differential_excursion(tmp_path):
    # Both pins ride a +/-229.34 V common-mode swing with a constant 120.03 V
    # differential: the range bound says 578.71 V, the simultaneous peak is
    # 120.03 V at row 0 (every row ties).
    rows = [("time_s", "outer", "return")]
    for t, cm in ((0.0, -229.34), (1e-6, 229.34), (2e-6, -229.34)):
        rows.append((repr(t), repr(cm + 60.015), repr(cm - 60.015)))
    text = "\n".join(",".join(r) for r in rows) + "\n"
    doc = _report(tmp_path, text, capture_class="working_voltage")

    pair = doc["pairs"][0]
    assert pair["range_bound"]["max_abs_dv"] == pytest.approx(578.71)
    assert pair["range_bound"]["max_a_minus_min_b"] == pytest.approx(578.71)
    assert pair["range_bound"]["max_b_minus_min_a"] == pytest.approx(338.65)
    assert pair["max_abs_dv"] == pytest.approx(120.03)
    assert pair["witness"]["row_index"] == 0
    assert pair["witness"]["dv_signed"] == pytest.approx(120.03)
    assert pair["witness"]["tie_count"] == 3
    assert pair["range_bound_excess"] == pytest.approx(578.71 - 120.03)
    assert doc["capture_class"] == "working_voltage"


# ---------------------------------------------------------------------------
# Report envelope: coverage, provenance, conventions
# ---------------------------------------------------------------------------


def test_report_carries_coverage_and_provenance(tmp_path):
    path = _write(
        tmp_path, "time_s,outer,return,probe_temp\n0,-120,0,25\n0.5,80,200,25\n1.5,0,0,26\n"
    )
    doc = build_pair_stress_report(
        [path],
        ISSUE_MAP,
        reference="BANK_OUTER",
        capture_class="fault",
        case_column=None,
    )

    cov = doc["coverage"]
    assert cov["sample_count"] == 3
    assert cov["first_time_s"] == 0.0 and cov["last_time_s"] == 1.5
    assert cov["duration_s"] == pytest.approx(1.5)
    assert cov["min_step_s"] == 0.5 and cov["max_step_s"] == 1.0

    inputs = doc["inputs"]
    assert inputs["mapping"] == ISSUE_MAP
    assert inputs["time_column"] == "time_s"
    assert inputs["case_column"] is None
    assert inputs["reference"] == {"kind": "net", "name": "BANK_OUTER", "note": None}
    (cap,) = inputs["captures"]
    assert cap["path"] == str(path)
    assert cap["sha256"] == _sha(path)
    assert cap["rows"] == 3
    assert cap["channels_used"] == ["outer", "return"]
    assert cap["columns"] == ["time_s", "outer", "return", "probe_temp"]
    assert cap["case_id"] is None

    assert doc["conventions"]["row_index"] == (
        "0-based index of the sample in the capture; the header row is excluded"
    )
    assert "nets[0]" in doc["conventions"]["dv_sign"]
    assert doc["schema_version"] == 1


def test_reference_note_is_recorded_verbatim(tmp_path):
    doc = _report(tmp_path)
    assert doc["inputs"]["reference"] == {
        "kind": "note",
        "name": None,
        "note": "neutral (floating bank)",
    }


def test_reference_may_name_a_capture_column(tmp_path):
    text = "time_s,neutral,outer,return\n0,0,-120,0\n0.000001,0,80,200\n"
    doc = _report(tmp_path, text, reference="neutral", reference_note=None)
    assert doc["inputs"]["reference"] == {"kind": "channel", "name": "neutral", "note": None}


def test_case_id_is_recorded_in_provenance_and_witness(tmp_path):
    text = "run,time_s,outer,return\nfault_a,0,-120,0\nfault_a,1e-6,80,200\n"
    doc = _report(tmp_path, text, capture_class="fault")

    assert doc["inputs"]["case_column"] == "run"
    assert doc["inputs"]["captures"][0]["case_id"] == "fault_a"
    assert doc["pairs"][0]["witness"]["case_id"] == "fault_a"


def test_unmapped_columns_are_ignored(tmp_path):
    text = "time_s,outer,return,comment,vprobe\n0,-120,0,hello,1e3\n1e-6,80,200,world,2e3\n"
    doc = _report(tmp_path, text)
    assert doc["pairs"][0]["max_abs_dv"] == pytest.approx(120.0)
    assert doc["inputs"]["captures"][0]["channels_used"] == ["outer", "return"]


def test_default_pairs_are_every_mapped_pair_in_sorted_net_order(tmp_path):
    text = "time_s,a,b,c\n0,0,10,20\n1,1,11,21\n"
    mapping = {"c": "NET_C", "a": "NET_A", "b": "NET_B"}
    doc = _report(tmp_path, text, mapping)
    assert [p["nets"] for p in doc["pairs"]] == [
        ["NET_A", "NET_B"],
        ["NET_A", "NET_C"],
        ["NET_B", "NET_C"],
    ]
    assert doc["pairs"][0]["max_abs_dv"] == pytest.approx(10.0)
    assert doc["pairs"][1]["max_abs_dv"] == pytest.approx(20.0)
    assert doc["pairs"][0]["witness"]["dv_signed"] == pytest.approx(-10.0)


def test_pair_flag_restricts_and_deduplicates(tmp_path):
    text = "time_s,a,b,c\n0,0,10,20\n1,1,11,21\n"
    mapping = {"c": "NET_C", "a": "NET_A", "b": "NET_B"}
    doc = _report(tmp_path, text, mapping, pairs=["NET_C,NET_A", "NET_A,NET_C"])
    # The first spec's order is kept (it fixes the dv sign); the reversed repeat
    # is the same pair and is dropped.
    assert [p["nets"] for p in doc["pairs"]] == [["NET_C", "NET_A"]]
    assert doc["pairs"][0]["channels"] == ["c", "a"]
    assert doc["pairs"][0]["max_abs_dv"] == pytest.approx(20.0)


def test_pair_flag_accepts_leading_slash_net_names(tmp_path):
    text = "time_s,a,b\n0,0,10\n1,1,11\n"
    doc = _report(tmp_path, text, {"a": "/NET_A", "b": "NET_B"}, pairs=["NET_A,NET_B"])
    assert doc["pairs"][0]["nets"] == ["/NET_A", "NET_B"]


def test_dv_sign_follows_the_requested_pair_order(tmp_path):
    text = "time_s,outer,return\n0,-120,0\n1e-6,80,200\n"
    doc = _report(tmp_path, text, ISSUE_MAP, pairs=["BANK_RETURN,BANK_OUTER"])
    assert doc["pairs"][0]["nets"] == ["BANK_RETURN", "BANK_OUTER"]
    assert doc["pairs"][0]["witness"]["dv_signed"] == pytest.approx(120.0)
    assert doc["pairs"][0]["range_bound"]["max_a_minus_min_b"] == pytest.approx(320.0)


# ---------------------------------------------------------------------------
# Multiple captures sharing one time column
# ---------------------------------------------------------------------------


def test_channels_may_be_split_across_captures_with_identical_time_columns(tmp_path):
    a = _write(tmp_path, "time_s,outer\n0,-120\n1e-6,80\n", "a.csv")
    b = _write(tmp_path, "time_s,return\n0,0\n0.000001,200\n", "b.csv")
    doc = build_pair_stress_report(
        [a, b],
        ISSUE_MAP,
        reference_note="neutral",
        capture_class="switching_transient",
    )
    pair = doc["pairs"][0]
    assert pair["max_abs_dv"] == pytest.approx(120.0)
    assert pair["witness"]["nodes"]["BANK_OUTER"]["capture"] == str(a)
    assert pair["witness"]["nodes"]["BANK_RETURN"]["capture"] == str(b)
    assert [c["path"] for c in doc["inputs"]["captures"]] == [str(a), str(b)]
    assert doc["inputs"]["captures"][0]["channels_used"] == ["outer"]
    assert doc["inputs"]["captures"][1]["channels_used"] == ["return"]


def test_case_id_must_agree_across_captures(tmp_path):
    a = _write(tmp_path, "run,time_s,outer\nr1,0,-120\nr1,1,80\n", "a.csv")
    b = _write(tmp_path, "run,time_s,return\nr2,0,0\nr2,1,200\n", "b.csv")
    with pytest.raises(TransientStressError, match="mix runs"):
        build_pair_stress_report([a, b], ISSUE_MAP, reference_note="n", capture_class="fault")


# ---------------------------------------------------------------------------
# Refusals (each one named in the acceptance criteria)
# ---------------------------------------------------------------------------


def test_refuses_missing_mapped_channel(tmp_path):
    with pytest.raises(TransientStressError, match="'return'.*missing from every capture"):
        _report(tmp_path, "time_s,outer\n0,-120\n1,80\n")


def test_refuses_net_mapped_from_two_channels(tmp_path):
    with pytest.raises(TransientStressError, match="two channels"):
        _report(tmp_path, ISSUE_CSV, {"outer": "BANK", "return": "BANK"})


def test_refuses_net_mapped_from_two_channels_with_different_spelling(tmp_path):
    with pytest.raises(TransientStressError, match="two channels"):
        _report(tmp_path, ISSUE_CSV, {"outer": "/BANK", "return": "BANK"})


def test_refuses_mixed_runs_within_a_capture(tmp_path):
    text = "run,time_s,outer,return\na,0,-120,0\nb,1e-6,80,200\n"
    with pytest.raises(TransientStressError, match="mixes runs.*'run'"):
        _report(tmp_path, text)


def test_refuses_mixed_runs_with_an_explicit_case_column(tmp_path):
    text = "case_id,time_s,outer,return\na,0,-120,0\nb,1e-6,80,200\n"
    with pytest.raises(TransientStressError, match="mixes runs.*'case_id'"):
        _report(tmp_path, text, case_column="case_id")


def test_refuses_when_only_a_later_capture_carries_the_case_column(tmp_path):
    a = _write(tmp_path, "time_s,outer\n0,-120\n1e-6,80\n", "a.csv")
    b = _write(tmp_path, "time_s,return,run\n0,0,r1\n1e-6,200,r2\n", "b.csv")
    with pytest.raises(TransientStressError, match="missing column.*'run'") as excinfo:
        build_pair_stress_report([a, b], ISSUE_MAP, reference_note="n", capture_class="fault")
    assert str(a) in str(excinfo.value)


def test_first_capture_with_the_case_column_still_refuses_mixed_runs(tmp_path):
    a = _write(tmp_path, "time_s,outer\n0,-120\n1e-6,80\n", "a.csv")
    b = _write(tmp_path, "time_s,return,run\n0,0,r1\n1e-6,200,r2\n", "b.csv")
    with pytest.raises(TransientStressError, match="mixes runs.*'run'"):
        build_pair_stress_report([b, a], ISSUE_MAP, reference_note="n", capture_class="fault")


def test_case_column_in_the_first_capture_only_is_refused_as_missing(tmp_path):
    a = _write(tmp_path, "time_s,outer,run\n0,-120,r1\n1e-6,80,r1\n", "a.csv")
    b = _write(tmp_path, "time_s,return\n0,0\n1e-6,200\n", "b.csv")
    with pytest.raises(TransientStressError, match="missing column.*'run'") as excinfo:
        build_pair_stress_report([a, b], ISSUE_MAP, reference_note="n", capture_class="fault")
    assert str(b) in str(excinfo.value)


def test_case_column_in_every_capture_is_detected_and_the_report_succeeds(tmp_path):
    a = _write(tmp_path, "time_s,outer,run\n0,-120,r1\n1e-6,80,r1\n", "a.csv")
    b = _write(tmp_path, "time_s,return,run\n0,0,r1\n1e-6,200,r1\n", "b.csv")
    doc = build_pair_stress_report([a, b], ISSUE_MAP, reference_note="n", capture_class="fault")
    assert doc["success"] is True
    assert doc["inputs"]["case_column"] == "run"
    assert [cap["case_id"] for cap in doc["inputs"]["captures"]] == ["r1", "r1"]


def test_no_case_column_in_any_capture_succeeds_with_a_null_case_column(tmp_path):
    a = _write(tmp_path, "time_s,outer\n0,-120\n1e-6,80\n", "a.csv")
    b = _write(tmp_path, "time_s,return\n0,0\n1e-6,200\n", "b.csv")
    doc = build_pair_stress_report([a, b], ISSUE_MAP, reference_note="n", capture_class="fault")
    assert doc["success"] is True
    assert doc["inputs"]["case_column"] is None
    assert [cap["case_id"] for cap in doc["inputs"]["captures"]] == [None, None]


def test_refuses_differing_sample_sets_between_captures(tmp_path):
    a = _write(tmp_path, "time_s,outer\n0,-120\n1e-6,80\n", "a.csv")
    b = _write(tmp_path, "time_s,return\n0,0\n2e-6,200\n", "b.csv")
    with pytest.raises(TransientStressError, match="differing sample sets.*row 1"):
        build_pair_stress_report([a, b], ISSUE_MAP, reference_note="n", capture_class="fault")


def test_refuses_a_single_sample_capture_even_alongside_a_longer_one(tmp_path):
    a = _write(tmp_path, "time_s,outer\n0,-120\n1e-6,80\n", "a.csv")
    b = _write(tmp_path, "time_s,return\n0,0\n", "b.csv")
    with pytest.raises(TransientStressError, match="fewer than 2 samples"):
        build_pair_stress_report([a, b], ISSUE_MAP, reference_note="n", capture_class="fault")


def test_refuses_differing_time_values_between_captures(tmp_path):
    a = _write(tmp_path, "time_s,outer\n0,-120\n1e-6,80\n", "a.csv")
    b = _write(tmp_path, "time_s,return\n0,0\n2e-6,200\n", "b.csv")
    with pytest.raises(TransientStressError, match="differing sample sets.*row 1"):
        build_pair_stress_report([a, b], ISSUE_MAP, reference_note="n", capture_class="fault")


def test_refuses_a_channel_present_in_two_captures(tmp_path):
    a = _write(tmp_path, "time_s,outer\n0,-120\n1e-6,80\n", "a.csv")
    b = _write(tmp_path, "time_s,outer\n0,-120\n1e-6,80\n", "b.csv")
    with pytest.raises(TransientStressError, match="more than one capture"):
        build_pair_stress_report([a, b], {"outer": "O"}, reference_note="n", capture_class="fault")


def test_refuses_differing_sample_counts_between_captures(tmp_path):
    a = _write(tmp_path, "time_s,outer\n0,-120\n1e-6,80\n2e-6,0\n", "a.csv")
    b = _write(tmp_path, "time_s,return\n0,0\n1e-6,200\n", "b.csv")
    with pytest.raises(TransientStressError, match="differing sample sets.*3 samples.*2 samples"):
        build_pair_stress_report([a, b], ISSUE_MAP, reference_note="n", capture_class="fault")


@pytest.mark.parametrize("bad", ["nan", "NaN", "inf", "-inf", "1e999", "abc", "", " "])
def test_refuses_non_finite_or_non_numeric_values(tmp_path, bad):
    text = f"time_s,outer,return\n0,-120,0\n1e-6,{bad},200\n"
    with pytest.raises(TransientStressError, match="row 1.*'outer'"):
        _report(tmp_path, text)


@pytest.mark.parametrize("bad", ["nan", "inf", "abc"])
def test_refuses_bad_time_values(tmp_path, bad):
    text = f"time_s,outer,return\n0,-120,0\n{bad},80,200\n"
    with pytest.raises(TransientStressError, match="row 1.*'time_s'"):
        _report(tmp_path, text)


def test_refuses_non_monotonic_time(tmp_path):
    text = "time_s,outer,return\n0,-120,0\n2e-6,80,200\n1e-6,0,0\n"
    with pytest.raises(TransientStressError, match="non-monotonic"):
        _report(tmp_path, text)


def test_refuses_duplicate_time(tmp_path):
    text = "time_s,outer,return\n0,-120,0\n1e-6,80,200\n1e-6,0,0\n"
    with pytest.raises(TransientStressError, match="duplicate"):
        _report(tmp_path, text)


def test_refuses_time_that_does_not_increase_from_the_first_row(tmp_path):
    text = "time_s,outer,return\n1,-120,0\n0,80,200\n"
    with pytest.raises(TransientStressError, match="non-monotonic"):
        _report(tmp_path, text)


@pytest.mark.parametrize("text", ["time_s,outer,return\n", "time_s,outer,return\n0,-120,0\n"])
def test_refuses_fewer_than_two_rows(tmp_path, text):
    with pytest.raises(TransientStressError, match="fewer than 2 samples"):
        _report(tmp_path, text)


def test_refuses_missing_reference(tmp_path):
    with pytest.raises(TransientStressError, match="exactly one reference"):
        _report(tmp_path, reference_note=None)


def test_refuses_both_reference_spellings(tmp_path):
    with pytest.raises(TransientStressError, match="exactly one reference"):
        _report(tmp_path, reference="outer", reference_note="neutral")


def test_refuses_unknown_reference(tmp_path):
    with pytest.raises(TransientStressError, match="unknown reference 'chassis'"):
        _report(tmp_path, reference="chassis", reference_note=None)


def test_refuses_unknown_capture_class(tmp_path):
    with pytest.raises(TransientStressError, match="unknown capture class"):
        _report(tmp_path, capture_class="ringing")


def test_refuses_empty_mapping_and_empty_names(tmp_path):
    with pytest.raises(TransientStressError, match="no channel"):
        _report(tmp_path, mapping={})
    with pytest.raises(TransientStressError, match="empty channel"):
        _report(tmp_path, mapping={"": "NET"})
    with pytest.raises(TransientStressError, match="empty net"):
        _report(tmp_path, mapping={"outer": "  "})


def test_refuses_missing_time_column_and_missing_capture(tmp_path):
    with pytest.raises(TransientStressError, match="missing column.*'time_s'"):
        _report(tmp_path, "t,outer,return\n0,-120,0\n1e-6,80,200\n")
    with pytest.raises(TransientStressError, match="not found"):
        build_pair_stress_report(
            [tmp_path / "gone.csv"],
            ISSUE_MAP,
            reference_note="n",
            capture_class="fault",
        )


def test_refuses_time_or_case_column_used_as_a_channel(tmp_path):
    with pytest.raises(TransientStressError, match="time column"):
        _report(tmp_path, ISSUE_CSV, {"time_s": "T", "return": "R"})
    with pytest.raises(TransientStressError, match="case column 'run'"):
        _report(
            tmp_path,
            "run,time_s,a\nr,0,0\nr,1,1\n",
            {"run": "R", "a": "A"},
            case_column="run",
        )


def test_refuses_malformed_rows_and_headers(tmp_path):
    with pytest.raises(TransientStressError, match="row 1 has 2 field"):
        _report(tmp_path, "time_s,outer,return\n0,-120,0\n1e-6,80\n")
    with pytest.raises(TransientStressError, match="duplicate column"):
        _report(tmp_path, "time_s,outer,outer\n0,-120,0\n1e-6,80,200\n")
    with pytest.raises(TransientStressError, match="no header"):
        _report(tmp_path, "")


def test_refuses_bad_pair_specs(tmp_path):
    text = "time_s,a,b,c\n0,0,10,20\n1,1,11,21\n"
    mapping = {"c": "NET_C", "a": "NET_A", "b": "NET_B"}
    with pytest.raises(TransientStressError, match="unmapped net 'NOPE'"):
        _report(tmp_path, text, mapping, pairs=["NET_A,NOPE"])
    with pytest.raises(TransientStressError, match="same net twice"):
        _report(tmp_path, text, mapping, pairs=["NET_A,NET_A"])
    with pytest.raises(TransientStressError, match="expects NET_A,NET_B"):
        _report(tmp_path, text, mapping, pairs=["NET_A"])


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def test_cli_json_emits_the_report(capsys, tmp_path):
    path = _write(tmp_path)
    rc = run_transient_pair_stress_command(_cli_args([path]))
    assert rc == 0
    out = capsys.readouterr()
    assert out.err == ""
    doc = json.loads(out.out)  # exactly one document
    assert doc["command"] == "transient-pair-stress"
    assert doc["success"] is True
    assert doc["inputs"]["captures"][0]["sha256"] == _sha(path)
    assert doc["pairs"][0]["max_abs_dv"] == 120.0


def test_cli_text_mode_prints_a_table(capsys, tmp_path):
    path = _write(tmp_path)
    rc = run_transient_pair_stress_command(_cli_args([path], format="text"))
    assert rc == 0
    out = capsys.readouterr()
    assert out.err == ""
    assert "BANK_OUTER <-> BANK_RETURN" in out.out
    assert "max |dV|" in out.out and "120 V" in out.out
    assert "range bound" in out.out and "320 V" in out.out
    assert "switching_transient" in out.out
    with pytest.raises(json.JSONDecodeError):
        json.loads(out.out)  # text mode is prose, not a document


def test_cli_output_writes_the_same_document(capsys, tmp_path):
    path = _write(tmp_path)
    out = tmp_path / "report.json"
    rc = run_transient_pair_stress_command(_cli_args([path], format="text", output=str(out)))
    assert rc == 0
    doc = json.loads(out.read_text())
    assert doc["command"] == "transient-pair-stress"
    assert doc["pairs"][0]["range_bound"]["max_abs_dv"] == 320.0


def test_cli_refusals_are_json_documents_with_exit_1(capsys, tmp_path):
    path = _write(tmp_path, "time_s,outer,return\n0,-120,0\n1e-6,80,nan\n")
    out = tmp_path / "report.json"
    rc = run_transient_pair_stress_command(_cli_args([path], output=str(out)))
    assert rc == 1
    doc = json.loads(capsys.readouterr().out)
    assert doc == {
        "command": "transient-pair-stress",
        "error": doc["error"],
        "success": False,
    }
    assert "not finite" in doc["error"]
    assert not out.exists()  # nothing written on a refusal


def test_cli_text_mode_refusal_goes_to_stderr(capsys, tmp_path):
    path = _write(tmp_path, "time_s,outer,return\n0,-120,0\n1e-6,80,nan\n")
    rc = run_transient_pair_stress_command(_cli_args([path], format="text"))
    assert rc == 1
    out = capsys.readouterr()
    assert out.out == ""
    assert out.err.startswith("Error: ")


def test_cli_bad_channel_spec_is_a_refusal(capsys, tmp_path):
    path = _write(tmp_path)
    rc = run_transient_pair_stress_command(_cli_args([path], channels=["outer"]))
    assert rc == 1
    doc = json.loads(capsys.readouterr().out)
    assert "CHANNEL=NET" in doc["error"]


def test_cli_cannot_write_output(capsys, tmp_path):
    path = _write(tmp_path)
    rc = run_transient_pair_stress_command(
        _cli_args([path], output=str(tmp_path / "nope" / "r.json"))
    )
    assert rc == 1
    doc = json.loads(capsys.readouterr().out)
    assert "cannot write" in doc["error"]


def test_parse_channel_specs():
    assert parse_channel_specs([" outer = BANK_OUTER ", "return=BANK_RETURN"]) == ISSUE_MAP
    assert parse_channel_specs(["a=N", "a=N"]) == {"a": "N"}
    with pytest.raises(ValueError, match="mapped twice"):
        parse_channel_specs(["a=N", "a=M"])
    with pytest.raises(ValueError, match="CHANNEL=NET"):
        parse_channel_specs(["a"])
    with pytest.raises(ValueError, match="CHANNEL=NET"):
        parse_channel_specs(["=N"])
    with pytest.raises(ValueError, match="CHANNEL=NET"):
        parse_channel_specs(["a="])
    with pytest.raises(ValueError, match="at least one"):
        parse_channel_specs([])


# ---------------------------------------------------------------------------
# Parser wiring
# ---------------------------------------------------------------------------


def test_parser_requires_class_channel_and_a_reference():
    parser = create_parser()
    base = ["transient-pair-stress", "cap.csv", "--channel", "outer=BANK_OUTER"]
    with pytest.raises(SystemExit) as e:
        parser.parse_args(base)
    assert e.value.code == 2
    with pytest.raises(SystemExit) as e:
        parser.parse_args([*base, "--reference", "neutral"])
    assert e.value.code == 2
    with pytest.raises(SystemExit) as e:
        parser.parse_args([*base, "--class", "switching_transient"])
    assert e.value.code == 2
    with pytest.raises(SystemExit) as e:
        parser.parse_args([*base, "--class", "bogus", "--reference-note", "n"])
    assert e.value.code == 2


def test_parser_defaults_and_dispatch(capsys, tmp_path):
    path = _write(tmp_path)
    parser = create_parser()
    args = parser.parse_args(
        [
            "transient-pair-stress",
            str(path),
            "--channel",
            "outer=BANK_OUTER",
            "--channel",
            "return=BANK_RETURN",
            "--reference-note",
            "neutral",
            "--class",
            "switching_transient",
        ]
    )
    assert args.command == "transient-pair-stress"
    assert args.time_column == "time_s"
    assert args.case_column is None
    assert args.pair is None
    assert args.output is None
    assert args.format == "text"
    assert set(CAPTURE_CLASSES) == {"fault", "switching_transient", "working_voltage"}

    from kicad_tools.cli import main

    rc = main(
        [
            "transient-pair-stress",
            str(path),
            "--format",
            "json",
            "--channel",
            "outer=BANK_OUTER",
            "--channel",
            "return=BANK_RETURN",
            "--reference-note",
            "neutral",
            "--class",
            "switching_transient",
        ]
    )
    assert rc == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["success"] is True


def test_parser_help_lists_every_option(capsys):
    parser = create_parser()
    with pytest.raises(SystemExit) as e:
        parser.parse_args(["transient-pair-stress", "--help"])
    assert e.value.code == 0
    help_text = capsys.readouterr().out
    for flag in (
        "--channel",
        "--reference",
        "--reference-note",
        "--class",
        "--time-column",
        "--case-column",
        "--pair",
        "-o",
        "--output",
        "--format",
    ):
        assert flag in help_text
