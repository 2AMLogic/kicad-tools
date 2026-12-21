"""The two ``kct check`` JSON writers build their shared fields in one place (Issue #11774).

``kct check --format json`` (:func:`kicad_tools.cli.check_cmd.output_json`) and
``kct check --output`` (:func:`kicad_tools.cli.check_cmd.write_json_report`)
serialize the same report.  They used to assemble it separately, so a field
added to one was missed in the other (#8262).  Both now build the payload
through one private builder; ``project_rules`` stays stdout-only (Issue
#8643).  These tests pin both output contracts: the saved report is the
stdout report without ``project_rules``, key for key and in the same order.
"""

from __future__ import annotations

import contextlib
import inspect
import io
import json
from pathlib import Path

import pytest

from kicad_tools.cli import check_cmd
from kicad_tools.cli.check_cmd import output_json, write_json_report
from kicad_tools.validate import DRCResults, DRCViolation
from kicad_tools.validate.rules.waivers import WAIVER_UNUSED_RULE_ID

_OUTPUT_JSON_PARAMS = [
    "violations",
    "results",
    "pcb_path",
    "mfr",
    "layers",
    "meta",
    "routing_quality",
    "fabrication_process",
    "coverage",
    "verdict",
    "exit_code",
    "scope",
    "project_rules",
    "declared_deviations",
    "copper_weights",
    "fab_dfm_parity",
    "path_ampacity_screenings",
    "ampacity_reconciliation",
    "bypass_returns",
    "led_evaluations",
]

_WRITE_JSON_REPORT_PARAMS = [
    "violations",
    "results",
    "pcb_path",
    "mfr",
    "layers",
    "output_path",
    "meta",
    "routing_quality",
    "fabrication_process",
    "coverage",
    "verdict",
    "exit_code",
    "scope",
    "copper_weights",
    "fab_dfm_parity",
    "declared_deviations",
    "path_ampacity_screenings",
    "ampacity_reconciliation",
    "bypass_returns",
    "led_evaluations",
]

_ALWAYS_EMITTED = [
    "file",
    "manufacturer",
    "pcb_sha256",
    "layers",
    "summary",
    "violations",
    "mask_copper_assessments",
    "schema_version",
    "findings",
]

_OPTIONAL_SECTIONS_IN_ORDER = [
    "copper_weights",
    "declared_deviations",
    "meta_checks",
    "routing_quality",
    "fabrication_process",
    "coverage",
    "fab_dfm_parity",
    "verdict",
    "exit_code",
    "scope",
]

_TRAILING_SECTIONS_IN_ORDER = [
    "path_ampacity_screenings",
    "ampacity_reconciliation",
    "bypass_returns",
    "led_evaluations",
]

_NOT_ENVELOPE_KEYS = {"violations", "results", "pcb_path", "mfr", "layers", "meta"}

_PCB = """(kicad_pcb (version 20240108) (generator "test_fixture")
  (general (thickness 1.6))
  (paper "A4")
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
)
"""


def _meta() -> check_cmd.MetaCheckResult:
    sub = check_cmd.SubCheckResult
    return check_cmd.MetaCheckResult(
        drc=sub(status="FAILED", detail="1 error"),
        erc=sub(status="PASSED", detail="clean"),
        lvs=sub(status="NOT RUN", detail="no schematic", data={"nets": 3}),
        manifest=sub(status="PASSED", detail="ok"),
        overall="FAILED",
        schematic_missing=True,
    )


def _error() -> DRCViolation:
    return DRCViolation(
        rule_id="clearance_trace_trace",
        severity="error",
        message="too close",
        location=(10.0, 20.0),
        layer="F.Cu",
        items=("U1-2", "C5"),
        nets=("GND",),
    )


def _stale_ampacity() -> DRCViolation:
    return DRCViolation(
        rule_id="ampacity",
        severity="warning",
        message="stale",
        location=(7.0, 8.0),
        layer="F.Cu",
        stale_waiver_hash="abc123",
        stale_waiver_reason="old",
    )


def _results() -> DRCResults:
    orphan = DRCViolation(rule_id=WAIVER_UNUSED_RULE_ID, severity="info", message="unused waiver")
    return DRCResults(
        violations=[_error(), _stale_ampacity(), orphan],
        rules_checked=40,
        rules_checked_by_rule={"clearance_trace_trace": 10, "ampacity": 2},
        suppressed_count=2,
        attach_zone_exemption="suppressed",
        attach_zone_exemption_reason="designer_clearance_rule",
        attach_zone_unexempted=3,
    )


def _every_section(flag_overrides_stackup: bool = False) -> dict:
    return {
        "meta": _meta(),
        "routing_quality": {"score": 0.5, "vias": 3},
        "fabrication_process": {"process_id": "via_in_pad"},
        "coverage": {
            "mask_to_copper": {"state": "checked", "blocking": True, "reason": None},
            "dfm_table": {"state": "skipped", "blocking": False, "reason": "no mfr"},
            "fab_dfm_parity": {"state": "unknown", "blocking": True, "reason": "probe failed"},
        },
        "verdict": "FAILED",
        "exit_code": 1,
        "scope": {"refs": ["U1"], "mode": "scoped"},
        "copper_weights": {
            "outer_oz": 1.0,
            "inner_oz": 0.5,
            "flag_overrides_stackup": flag_overrides_stackup,
        },
        "fab_dfm_parity": {"parity": "mismatch"},
        "declared_deviations": [{"rule": "clearance", "value": 0.1}],
        "path_ampacity_screenings": [{"path": "VCC", "elements": []}],
        "ampacity_reconciliation": {"groups": [{"net": "VCC"}]},
        "bypass_returns": [{"cap": "C1", "return_mm": 2.0}],
        "led_evaluations": [
            {"reference": "D1", "current_ma": 2.0, "vf_v": 2.1, "vf_source": "datasheet"}
        ],
    }


def _both(
    pcb: Path,
    violations: list[DRCViolation],
    results: DRCResults,
    sections: dict,
    tmp_path: Path,
) -> tuple[dict, dict, str, str]:
    """Both writers fed the same sections; stdout also gets ``project_rules``."""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        output_json(violations, results, pcb, "jlcpcb", 4, **sections)
    stdout_text = buf.getvalue()

    path = tmp_path / "report.json"
    file_sections = {key: value for key, value in sections.items() if key != "project_rules"}
    write_json_report(violations, results, pcb, "jlcpcb", 4, path, **file_sections)
    file_text = path.read_bytes().decode("utf-8")

    return json.loads(stdout_text), json.loads(file_text), stdout_text, file_text


def _positional(params: list[str], tmp_path: Path, name: str, **extra) -> list:
    """One distinct value per parameter, in the writer's own positional order."""
    by_name = {
        "violations": [],
        "results": DRCResults(),
        "pcb_path": tmp_path / name,
        "mfr": "jlcpcb",
        "layers": 4,
        "meta": _meta(),
        "routing_quality": {"score": 0.5},
        "fabrication_process": {"process_id": "via_in_pad"},
        "coverage": {"mask_to_copper": {"state": "checked", "blocking": True}},
        "verdict": "FAILED",
        "exit_code": 3,
        "scope": {"refs": ["U1"]},
        "project_rules": [{"code": "project_default", "severity": "warning"}],
        "declared_deviations": [{"rule": "clearance", "value": 0.1}],
        "copper_weights": {"outer_oz": 1.0},
        "fab_dfm_parity": {"parity": "mismatch"},
        "path_ampacity_screenings": [{"path": "VCC"}],
        "ampacity_reconciliation": {"groups": [{"net": "VCC"}]},
        "bypass_returns": [{"cap": "C1"}],
        "led_evaluations": [{"reference": "D1"}],
        **extra,
    }
    return [by_name[param] for param in params]


@pytest.fixture
def pcb(tmp_path: Path) -> Path:
    path = tmp_path / "b.kicad_pcb"
    path.write_text(_PCB)
    return path


@pytest.mark.parametrize(
    ("writer", "expected"),
    [
        (output_json, _OUTPUT_JSON_PARAMS),
        (write_json_report, _WRITE_JSON_REPORT_PARAMS),
    ],
)
def test_writer_signature_is_unchanged(writer, expected):
    assert list(inspect.signature(writer).parameters) == expected


def test_writers_keep_their_positional_argument_order(tmp_path, capsys):
    """Each positional slot still lands under the key it had before the extraction."""
    path = tmp_path / "r.json"
    args = _positional(_OUTPUT_JSON_PARAMS, tmp_path, "a.kicad_pcb")
    output_json(*args)
    write_json_report(
        *_positional(_WRITE_JSON_REPORT_PARAMS, tmp_path, "b.kicad_pcb", output_path=path)
    )
    stdout = json.loads(capsys.readouterr().out)
    saved = json.loads(path.read_text())

    by_name = dict(zip(_OUTPUT_JSON_PARAMS, args, strict=True))
    expected = {key: value for key, value in by_name.items() if key not in _NOT_ENVELOPE_KEYS}
    expected["meta_checks"] = by_name["meta"].to_dict()
    assert {key: stdout[key] for key in expected} == expected
    del expected["project_rules"]
    assert {key: saved[key] for key in expected} == expected
    assert "project_rules" not in saved


def test_both_writers_build_their_payload_in_one_place(monkeypatch, tmp_path):
    seen: list[dict] = []
    build = check_cmd._build_report_data

    def spy(*args, **kwargs):
        seen.append(kwargs)
        return build(*args, **kwargs)

    monkeypatch.setattr(check_cmd, "_build_report_data", spy)
    output_json([], DRCResults(), tmp_path / "a.kicad_pcb", "jlcpcb", 2)
    write_json_report([], DRCResults(), tmp_path / "b.kicad_pcb", "jlcpcb", 2, tmp_path / "r.json")
    assert len(seen) == 2
    assert "project_rules" in seen[0]
    assert "project_rules" not in seen[1]


@pytest.mark.parametrize(
    "sections",
    [
        {},
        {"coverage": {"mask_to_copper": {"state": "checked", "blocking": True}}},
        _every_section(),
        _every_section(flag_overrides_stackup=True),
    ],
    ids=["bare", "coverage", "every-section", "every-section-stale-cause"],
)
def test_saved_report_is_stdout_without_project_rules(pcb, tmp_path, sections):
    """Both writers agree on every shared field, key for key, in one order."""
    stdout, saved, _, _ = _both(pcb, [_error(), _stale_ampacity()], _results(), sections, tmp_path)

    stdout_keys = list(stdout)
    assert "project_rules" in stdout_keys
    assert "project_rules" not in saved
    assert [key for key in stdout_keys if key != "project_rules"] == list(saved)
    assert all(stdout[key] == saved[key] for key in saved)

    position = stdout_keys.index("project_rules")
    assert stdout_keys[:position] == _ALWAYS_EMITTED + [
        key for key in _OPTIONAL_SECTIONS_IN_ORDER if key in stdout_keys
    ]
    assert stdout_keys[position + 1 :] == [
        key for key in _TRAILING_SECTIONS_IN_ORDER if key in stdout_keys
    ]


def test_project_rules_follows_scope_on_stdout(pcb, tmp_path):
    rules = [{"code": "project_default", "severity": "warning", "message": "stock"}]
    stdout, saved, _, _ = _both(
        pcb, [], DRCResults(), {**_every_section(), "project_rules": rules}, tmp_path
    )
    keys = list(stdout)
    assert keys[keys.index("scope") + 1] == "project_rules"
    assert keys[keys.index("project_rules") + 1] == "path_ampacity_screenings"
    assert stdout["project_rules"] == rules
    assert "project_rules" not in saved


@pytest.mark.parametrize("rules", [None, []], ids=["none", "empty"])
def test_project_rules_is_always_a_list_on_stdout(pcb, tmp_path, rules):
    stdout, saved, _, _ = _both(pcb, [], DRCResults(), {"project_rules": rules}, tmp_path)
    assert stdout["project_rules"] == []
    assert list(stdout) == _ALWAYS_EMITTED + ["project_rules"]
    assert list(saved) == _ALWAYS_EMITTED


def test_every_section_is_emitted_in_its_recorded_order(pcb, tmp_path):
    """The full envelope, in the order each writer serialized before the extraction."""
    expected = (
        _ALWAYS_EMITTED
        + _OPTIONAL_SECTIONS_IN_ORDER
        + ["project_rules"]
        + _TRAILING_SECTIONS_IN_ORDER
    )
    stdout, saved, _, _ = _both(
        pcb,
        [_error(), _stale_ampacity()],
        _results(),
        {**_every_section(), "project_rules": []},
        tmp_path,
    )
    assert list(stdout) == expected
    assert list(saved) == [key for key in expected if key != "project_rules"]


@pytest.mark.parametrize(
    "empty",
    [
        {"copper_weights": None, "fab_dfm_parity": None, "declared_deviations": []},
        {
            "meta": None,
            "routing_quality": None,
            "fabrication_process": None,
            "coverage": None,
            "verdict": None,
            "exit_code": None,
            "scope": None,
            "path_ampacity_screenings": [],
            "ampacity_reconciliation": None,
            "bypass_returns": [],
            "led_evaluations": [],
        },
    ],
    ids=["falsy-sections", "absent-sections"],
)
def test_absent_sections_are_omitted_from_both_writers(pcb, tmp_path, empty):
    stdout, saved, _, _ = _both(pcb, [], DRCResults(), {**empty, "project_rules": []}, tmp_path)
    assert list(stdout) == _ALWAYS_EMITTED + ["project_rules"]
    assert list(saved) == _ALWAYS_EMITTED


def test_summary_rolls_up_the_same_way_in_both_writers(pcb, tmp_path):
    stdout, saved, _, _ = _both(
        pcb, [_error(), _stale_ampacity()], _results(), _every_section(True), tmp_path
    )
    expected = {
        "errors": 1,
        "warnings": 1,
        "infos": 0,
        "waived": 0,
        "rules_checked": 40,
        "rules_checked_by_rule": {"clearance_trace_trace": 10, "ampacity": 2},
        "passed": False,
        "suppressed": 2,
        "stale_waivers": 1,
        "orphan_waivers": 1,
        "coverage_checked": 1,
        "coverage_skipped": 1,
        "coverage_unknown": ["fab_dfm_parity"],
        "coverage_blocking_unknown": ["fab_dfm_parity"],
        "attach_zone_exemption": "suppressed",
        "attach_zone_exemption_reason": "designer_clearance_rule",
        "attach_zone_unexempted": 3,
    }
    assert stdout["summary"] == expected
    assert saved["summary"] == expected
    assert stdout["violations"][1]["stale_waiver_cause"] == "copper_flag_overrides_stackup"


def test_each_writer_serializes_indent_two_with_one_trailing_newline(pcb, tmp_path):
    stdout, saved, stdout_text, file_text = _both(pcb, [], DRCResults(), {}, tmp_path)
    assert stdout_text == json.dumps(stdout, indent=2) + "\n"
    assert file_text == json.dumps(saved, indent=2) + "\n"
    assert stdout_text.endswith('  "project_rules": []\n}\n')
    assert file_text.endswith('  "findings": []\n}\n')


def test_cli_writers_agree_when_both_flags_are_given(tmp_path, capsys):
    """``--format json --output`` runs both writers off one check run."""
    board = tmp_path / "b.kicad_pcb"
    board.write_text(_PCB)
    out = tmp_path / "report.json"
    check_cmd.main(
        [
            str(board),
            "--mfr",
            "jlcpcb",
            "--only",
            "single_pad_net",
            "--format",
            "json",
            "--output",
            str(out),
        ]
    )
    stdout = json.loads(capsys.readouterr().out)
    saved = json.loads(out.read_text())
    assert [key for key in stdout if key != "project_rules"] == list(saved)
    assert all(stdout[key] == saved[key] for key in saved)
