"""Opt-in fuse interrupting-capacity screening: controls, missing evidence, and CLI."""

from __future__ import annotations

import copy
import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from kicad_tools.analysis.fuse_rating import FuseDeclaration, evaluate_declaration, main
from kicad_tools.cli import check_cmd
from kicad_tools.schema.pcb import PCB
from kicad_tools.validate import DRCChecker


@pytest.fixture
def declaration(tmp_path: Path):
    def evidence(name: str, data: str) -> dict[str, str]:
        (tmp_path / name).write_text(data, encoding="utf-8")
        return {"path": name, "sha256": hashlib.sha256(data.encode()).hexdigest()}

    sch = evidence(
        "controller.kicad_sch",
        (
            '(kicad_sch (version 20250114) (generator "test") '
            '(symbol (lib_id "Device:Fuse") (at 0 0 0) (uuid "f1") '
            '(property "Reference" "F1") (property "Value" "15A") '
            '(property "MPN" "SYNTH-15A-INLET")) '
            '(symbol (lib_id "Device:Fuse") (at 10 0 0) (uuid "f2") '
            '(property "Reference" "F2") (property "Value" "1A T") '
            '(property "MPN" "SYNTH-1A-TD-35A")))'
        ),
    )
    provenance = {
        "source": "Synthetic example datasheet, section 8 (35 A @ 250 VAC)",
        "reviewed_by": "engineer",
        "reviewed_on": "2026-12-02",
    }
    data = {
        "schema_version": 1,
        "schematic": sch,
        "fuses": [
            {
                "reference": "F2",
                "mpn": "SYNTH-1A-TD-35A",
                "description": "1 A time-delay fuse on AC control power supply branch",
                "topology_notes": [
                    "Control-supply AC branch remains connected with all MCU commands cleared."
                ],
                "rating": {
                    "mpn": "SYNTH-1A-TD-35A",
                    "breaking_capacity_a": 35,
                    "current_type": "ac",
                    "current_basis": "symmetrical_rms",
                    "voltage_v": 250,
                    "rated_frequencies_hz": [50, 60],
                    "provenance": provenance,
                },
                "cases": [
                    {
                        "case_id": "ac_source_low",
                        "description": "Modeled AC source A alone (25-28 A symmetrical RMS)",
                        "available_fault_current_a": 28,
                        "current_type": "ac",
                        "current_basis": "symmetrical_rms",
                        "voltage_v": 250,
                        "frequency_hz": 60,
                        "source_scope": "source_only",
                        "assumptions": [
                            "25-28 A symmetrical RMS from modeled AC source A alone; evaluated at 28 A"
                        ],
                    },
                    {
                        "case_id": "ac_source_high",
                        "description": "Modeled AC source B alone (50-55 A symmetrical RMS)",
                        "available_fault_current_a": 55,
                        "current_type": "ac",
                        "current_basis": "symmetrical_rms",
                        "voltage_v": 250,
                        "frequency_hz": 60,
                        "source_scope": "source_only",
                        "assumptions": [
                            "50-55 A symmetrical RMS from modeled AC source B alone; evaluated at 55 A"
                        ],
                    },
                ],
            }
        ],
    }
    path = tmp_path / "fuse-declaration.json"

    def run(value=None):
        path.write_text(json.dumps(data if value is None else value), encoding="utf-8")
        return evaluate_declaration(path)

    return data, run, path, evidence


def test_two_source_cases_preserve_identity_values_conditions_and_source_only_flag(declaration):
    _, run, _, _ = declaration
    report = run()
    assert report["status"] == "fail"
    assert len(report["rows"]) == 2

    low, high = report["rows"]
    assert low["reference"] == "F2"
    assert low["mpn"] == "SYNTH-1A-TD-35A"
    assert low["case"] == "ac_source_low"
    assert low["available_fault_current_a"] == 28
    assert low["breaking_capacity_a"] == 35
    assert low["margin_a"] == 7
    assert low["source_only_estimate"] is True
    assert low["service_conditions"]["current_type"] == "ac"
    assert low["service_conditions"]["current_basis"] == "symmetrical_rms"
    assert low["service_conditions"]["voltage_v"] == 250
    assert low["service_conditions"]["frequency_hz"] == 60
    assert low["rating_conditions"]["voltage_v"] == 250
    assert low["rating_conditions"]["rated_frequencies_hz"] == [50, 60]
    assert low["rating_evidence"]["mpn"] == "SYNTH-1A-TD-35A"
    assert low["rating_evidence"]["provenance"]["source"].startswith("Synthetic example")
    assert low["status"] == "pass"
    assert low["outcome"] == "within_rating"
    assert any("source-only" in q.lower() for q in low["qualifications"])

    assert high["reference"] == "F2"
    assert high["mpn"] == "SYNTH-1A-TD-35A"
    assert high["case"] == "ac_source_high"
    assert high["available_fault_current_a"] == 55
    assert high["breaking_capacity_a"] == 35
    assert high["margin_a"] == -20
    assert high["source_only_estimate"] is True
    assert high["status"] == "fail"
    assert high["outcome"] == "insufficient_capacity"
    assert "55 A" in high["reason"] and "35 A" in high["reason"]
    assert any("55 A" in f and "35 A" in f for f in high["failures"])


@pytest.mark.parametrize(
    ("available_a", "expected_status", "expected_outcome", "expected_margin"),
    [
        (28, "pass", "within_rating", 7),
        (35, "pass", "meets_rating", 0),
        (55, "fail", "insufficient_capacity", -20),
    ],
)
def test_below_equal_and_above_rating_with_identical_conditions(
    declaration, available_a, expected_status, expected_outcome, expected_margin
):
    data, run, _, _ = declaration
    case = copy.deepcopy(data["fuses"][0]["cases"][0])
    case["case_id"] = "single_case"
    case["available_fault_current_a"] = available_a
    case["source_scope"] = "complete"
    data["fuses"][0]["cases"] = [case]

    report = run()
    row = report["rows"][0]
    assert report["status"] == expected_status
    assert row["status"] == expected_status
    assert row["outcome"] == expected_outcome
    assert row["margin_a"] == expected_margin
    assert row["source_only_estimate"] is False
    assert row["comparable"] is True


def test_fifty_hz_only_rating_against_sixty_hz_service_with_and_without_evidence(declaration):
    data, run, path, evidence = declaration
    fuse = data["fuses"][0]
    fuse["rating"]["breaking_capacity_a"] = 100
    fuse["rating"]["rated_frequencies_hz"] = [50]
    case = copy.deepcopy(fuse["cases"][1])
    case["available_fault_current_a"] = 55
    case["frequency_hz"] = 60
    case["source_scope"] = "complete"
    fuse["cases"] = [case]

    # Without cited 60 Hz evidence: retains 50 Hz qualification and precludes pass
    unqualified = run()
    row = unqualified["rows"][0]
    assert unqualified["status"] == "incomplete"
    assert row["status"] == "incomplete"
    assert row["comparable"] is False
    assert row["margin_a"] is None
    assert row["service_conditions"]["frequency_hz"] == 60
    assert row["rating_conditions"]["rated_frequencies_hz"] == [50]
    assert any("50 Hz" in q and "60 Hz" in q for q in row["qualifications"])
    assert any("60 Hz" in m for m in row["missing"])

    # With cited 60 Hz applicability evidence: passes while preserving both 50 Hz base and citation
    supp = evidence("ul-60hz-supplement.txt", "Manufacturer 60 Hz applicability record.")
    fuse["rating"]["frequency_applicability"] = [
        {
            "applies_to_frequencies_hz": [60],
            "basis": "Manufacturer 60 Hz supplemental rating letter",
            "provenance": {
                "source": "Synthetic replacement datasheet supplement, p. 2",
                "reviewed_by": "engineer",
                "reviewed_on": "2026-12-02",
            },
            "evidence": supp,
        }
    ]
    qualified = run()
    qrow = qualified["rows"][0]
    assert qualified["status"] == "pass"
    assert qrow["status"] == "pass"
    assert qrow["comparable"] is True
    assert qrow["margin_a"] == 45
    assert qrow["rating_conditions"]["rated_frequencies_hz"] == [50]
    assert len(qrow["rating_evidence"]["frequency_applicability"]) == 1

    # Stale 60 Hz evidence file reverts to incomplete
    (path.parent / supp["path"]).write_text("modified after review", encoding="utf-8")
    assert run()["status"] == "incomplete"


def test_ac_dc_mismatch_unsupported_voltage_and_basis_mismatch_preclude_pass(declaration):
    data, run, _, _ = declaration
    fuse = data["fuses"][0]
    base_case = copy.deepcopy(fuse["cases"][0])
    base_case["source_scope"] = "complete"
    base_case["available_fault_current_a"] = 20
    fuse["cases"] = [base_case]
    assert run()["status"] == "pass"

    # AC/DC mismatch: DC service against AC rating
    dc_case = copy.deepcopy(base_case)
    dc_case.update(
        current_type="dc",
        current_basis="dc_prospective",
        frequency_hz=None,
    )
    fuse["cases"] = [dc_case]
    report = run()
    assert report["status"] == "incomplete"
    assert report["rows"][0]["comparable"] is False
    assert any("AC/DC" in m for m in report["rows"][0]["missing"])

    # Unsupported voltage: 250 VAC service against 125 VAC rating
    fuse["cases"] = [copy.deepcopy(base_case)]
    fuse["rating"]["voltage_v"] = 125
    report = run()
    assert report["status"] == "incomplete"
    assert report["rows"][0]["comparable"] is False
    assert any("voltage" in m.lower() for m in report["rows"][0]["missing"])

    # Lower service voltage against higher rating voltage is supported
    fuse["cases"][0]["voltage_v"] = 120
    assert run()["status"] == "pass"

    # Current basis mismatch (peak vs symmetrical_rms)
    fuse["cases"][0]["current_basis"] = "peak"
    report = run()
    assert report["status"] == "incomplete"
    assert any("basis" in m.lower() for m in report["rows"][0]["missing"])


@pytest.mark.parametrize(
    "field",
    [
        "breaking_capacity_a",
        "current_type",
        "current_basis",
        "voltage_v",
        "rated_frequencies_hz",
        "provenance",
    ],
)
def test_missing_rating_conditions_preclude_pass(declaration, field):
    data, run, _, _ = declaration
    fuse = data["fuses"][0]
    case = copy.deepcopy(fuse["cases"][0])
    case["source_scope"] = "complete"
    fuse["cases"] = [case]
    assert run()["status"] == "pass"

    fuse["rating"][field] = None
    report = run()
    assert report["status"] == "incomplete"
    assert report["rows"][0]["comparable"] is False
    assert report["rows"][0]["margin_a"] is None
    assert report["rows"][0]["missing"]


def test_different_ordered_part_in_rating_or_schematic_precludes_pass(declaration):
    data, run, _, _ = declaration
    fuse = data["fuses"][0]
    case = copy.deepcopy(fuse["cases"][0])
    case["source_scope"] = "complete"
    fuse["cases"] = [case]
    assert run()["status"] == "pass"

    # Rating cites a different ordered part than the fuse
    fuse["rating"]["mpn"] = "DIFFERENT-PART-100A"
    report = run()
    assert report["status"] == "incomplete"
    assert report["rows"][0]["comparable"] is False
    assert any("different ordered part" in m for m in report["rows"][0]["missing"])

    # Fuse MPN mismatches schematic symbol MPN
    fuse["rating"]["mpn"] = "OTHER-PART"
    fuse["mpn"] = "OTHER-PART"
    report = run()
    assert report["status"] == "incomplete"
    assert any("schematic MPN" in m for m in report["rows"][0]["missing"])


def test_only_ambiguous_declared_references_affect_a_fuse(declaration):
    data, run, path, evidence = declaration
    data["fuses"][0]["cases"] = data["fuses"][0]["cases"][:1]
    name = data["schematic"]["path"]
    schematic = (path.parent / name).read_text().rstrip()
    units = "".join(
        f'(symbol (lib_id "Amplifier_Operational:LM358") (at {x} 30 0) (unit {unit}) '
        f'(uuid "{uuid}") (property "Reference" "U9") (property "Value" "LM358"))'
        for unit, x, uuid in [
            (1, 30, "f74c3422-61fd-49e8-a91a-1eb47a83d79a"),
            (2, 60, "77e26002-b8e8-42b1-a327-77b09f1d928b"),
        ]
    )
    data["schematic"] = evidence(name, schematic[:-1] + units + ")")
    assert run()["rows"][0]["status"] == "pass"

    data["schematic"] = evidence(name, schematic[:-1] + units.replace('"U9"', '"F2"') + ")")
    row = run()["rows"][0]
    assert row["status"] == "incomplete"
    assert "ambiguous schematic reference: F2" in row["missing"]


def test_unaccounted_source_contribution_visible_below_and_alongside_exceedance(declaration):
    data, run, _, _ = declaration
    for case in data["fuses"][0]["cases"]:
        case["unaccounted_contributions"] = [
            "Parallel capacitor bank / secondary branch contribution not modeled"
        ]

    report = run()
    low, high = report["rows"]

    # Known 28 A is below 35 A, but unaccounted contribution precludes pass and stays visible
    assert low["available_fault_current_a"] == 28
    assert low["status"] == "incomplete"
    assert low["unaccounted_contributions"] == [
        "Parallel capacitor bank / secondary branch contribution not modeled"
    ]
    assert any("unaccounted source contribution" in m for m in low["missing"])

    # Known 55 A already exceeds 35 A: fail is reported alongside missing contribution
    assert high["available_fault_current_a"] == 55
    assert high["status"] == "fail"
    assert high["outcome"] == "insufficient_capacity"
    assert any("55 A" in f and "35 A" in f for f in high["failures"])
    assert high["unaccounted_contributions"] == [
        "Parallel capacitor bank / secondary branch contribution not modeled"
    ]
    assert any("unaccounted source contribution" in m for m in high["missing"])
    assert report["status"] == "fail"


def test_upstream_15a_nameplate_without_coordination_supplies_no_fault_limit(declaration):
    data, run, _, _ = declaration
    data["fuses"][0]["upstream_protection"] = {
        "reference": "F1",
        "mpn": "SYNTH-15A-INLET",
        "rated_current_a": 15,
        "relies_on_upstream": True,
        "series_coordination": None,
        "notes": "15 A inlet fuse upstream of control power supply branch",
    }

    report = run()
    low, high = report["rows"]

    # 15 A inlet fuse nameplate does not cap 28 A or 55 A and reports missing series coordination
    assert low["available_fault_current_a"] == 28
    assert low["upstream_protection"]["fault_current_limit_supplied"] is None
    assert low["status"] == "incomplete"
    assert any("series-coordination" in m for m in low["missing"])
    assert any("15 A" in m for m in low["missing"])

    # Known 55 A still exceeds 35 A (not capped to 15 A) and retains missing coordination evidence
    assert high["available_fault_current_a"] == 55
    assert high["status"] == "fail"
    assert high["outcome"] == "insufficient_capacity"
    assert any("55 A" in f and "35 A" in f for f in high["failures"])
    assert any("series-coordination" in m for m in high["missing"])
    assert report["status"] == "fail"


@pytest.mark.parametrize(
    "mutation",
    [
        lambda d: d.update(fuses=[]),
        lambda d: d["fuses"][0].update(cases=[]),
        lambda d: d["fuses"][0]["cases"][0].update(available_fault_current_a=float("nan")),
        lambda d: d["fuses"][0]["cases"][0].update(available_fault_current_a=0),
        lambda d: d["fuses"][0]["cases"][0].update(available_fault_current_a=1e308),
        lambda d: d["fuses"][0]["cases"][0].update(
            current_type="dc", current_basis="symmetrical_rms", frequency_hz=None
        ),
        lambda d: d["fuses"][0]["cases"][0].update(
            current_type="dc", current_basis="dc_prospective", frequency_hz=60
        ),
        lambda d: d["fuses"][0].update(
            cases=[d["fuses"][0]["cases"][0], copy.deepcopy(d["fuses"][0]["cases"][0])]
        ),
        lambda d: d.update(unknown_field=True),
    ],
)
def test_malformed_declarations_are_rejected(declaration, mutation):
    data, _, _, _ = declaration
    mutation(data)
    with pytest.raises(ValueError):
        FuseDeclaration.model_validate(data)


def test_cli_exit_codes_and_invalid_json(declaration, capsys):
    data, run, path, _ = declaration
    # 2 cases (28 A pass, 55 A fail) -> exit 1
    run()
    assert main([str(path)]) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "fail"
    assert len(out["rows"]) == 2

    # Only 28 A case -> exit 0
    data["fuses"][0]["cases"] = [data["fuses"][0]["cases"][0]]
    run()
    assert main([str(path)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "pass"

    # Incomplete (stale schematic) -> exit 2
    (path.parent / "controller.kicad_sch").write_text("modified", encoding="utf-8")
    assert main([str(path)]) == 2
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "incomplete"

    # Malformed JSON -> exit 2
    path.write_text("{bad json", encoding="utf-8")
    assert main([str(path)]) == 2
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "incomplete"
    assert "error" in out


def test_duplicate_key_cannot_turn_fail_into_pass(declaration, capsys):
    data, run, path, _ = declaration
    data["fuses"][0]["cases"][0]["available_fault_current_a"] = 55
    run()
    assert main([str(path)]) == 1
    capsys.readouterr()

    # The later value would pass (28 A vs 35 A); the earlier one fails.
    text = path.read_text(encoding="utf-8")
    key = '"available_fault_current_a": 55'
    assert text.count(key) == 2
    path.write_text(text.replace(key, f'{key}, "available_fault_current_a": 28'), encoding="utf-8")
    assert main([str(path)]) == 2
    assert json.loads(capsys.readouterr().out) == {
        "status": "incomplete",
        "error": "duplicate object key 'available_fault_current_a'",
    }


def test_malformed_json_keeps_the_validation_error_text(declaration):
    _, _, path, _ = declaration
    path.write_text("{bad json", encoding="utf-8")
    with pytest.raises(ValidationError) as expected:
        FuseDeclaration.model_validate_json(path.read_bytes())
    with pytest.raises(ValidationError) as actual:
        evaluate_declaration(path)
    assert str(actual.value) == str(expected.value)


def test_dc_rating_power_factor_time_constant_and_partial_scope(declaration):
    data, run, _, _ = declaration
    fuse = data["fuses"][0]

    # DC service with matching DC rating: below passes, above fails, excess L/R is incomplete
    fuse["rating"].update(
        breaking_capacity_a=50,
        current_type="dc",
        current_basis="dc_prospective",
        voltage_v=125,
        rated_frequencies_hz=None,
        time_constant_ms=10,
    )
    fuse["cases"] = [
        {
            "case_id": "dc_fault",
            "description": "DC battery bus fault",
            "available_fault_current_a": 40,
            "current_type": "dc",
            "current_basis": "dc_prospective",
            "voltage_v": 48,
            "time_constant_ms": 5,
            "source_scope": "complete",
        }
    ]
    assert run()["status"] == "pass"

    fuse["cases"][0]["time_constant_ms"] = 15
    report = run()
    assert report["status"] == "incomplete"
    assert any("time constant" in m.lower() for m in report["rows"][0]["missing"])

    del fuse["cases"][0]["time_constant_ms"]
    row = run()["rows"][0]
    assert row["status"] == "incomplete"
    assert "service DC time constant missing for rated limit" in row["missing"]

    fuse["cases"][0]["time_constant_ms"] = 5
    fuse["cases"][0]["available_fault_current_a"] = 60
    assert run()["status"] == "fail"

    # Partial source scope without explicit list still reports missing contributions
    fuse["cases"][0]["available_fault_current_a"] = 20
    fuse["cases"][0]["source_scope"] = "partial"
    report = run()
    assert report["status"] == "incomplete"
    assert any("partial" in m.lower() for m in report["rows"][0]["missing"])


def test_ac_power_factor_conditions_missing_and_document_binding(declaration):
    data, run, path, evidence = declaration
    fuse = data["fuses"][0]
    case = copy.deepcopy(fuse["cases"][0])
    case["source_scope"] = "complete"
    fuse["cases"] = [case]

    doc = evidence("datasheet-extract.txt", "35 A @ 250 VAC 50/60 Hz resistive (pf=1.0)")
    fuse["rating"]["document"] = doc
    fuse["rating"]["power_factor"] = 1.0
    row = run()["rows"][0]
    assert row["status"] == "incomplete"
    assert "service AC power factor missing for rated limit" in row["missing"]
    case["power_factor"] = 1.0
    assert run()["status"] == "pass"

    # More inductive service power factor than tested rating -> incomplete
    case["power_factor"] = 0.7
    report = run()
    assert report["status"] == "incomplete"
    assert any("power factor" in m.lower() for m in report["rows"][0]["missing"])
    case["power_factor"] = 1.0

    # Explicit conditions_missing precludes pass
    fuse["rating"]["conditions_missing"] = ["test ambient temperature not stated"]
    assert run()["status"] == "incomplete"
    fuse["rating"]["conditions_missing"] = []

    # Path escape on document evidence -> incomplete
    fuse["rating"]["document"] = {"path": "../escape.txt", "sha256": doc["sha256"]}
    assert run()["status"] == "incomplete"

    # Stale document hash -> incomplete
    fuse["rating"]["document"] = doc
    (path.parent / doc["path"]).write_text("tampered", encoding="utf-8")
    assert run()["status"] == "incomplete"


def test_upstream_context_only_and_cited_coordination_never_cap_fault_current(declaration):
    data, run, _, evidence = declaration
    fuse = data["fuses"][0]
    case = copy.deepcopy(fuse["cases"][0])
    case["source_scope"] = "complete"
    case["available_fault_current_a"] = 28
    fuse["cases"] = [case]

    # Upstream noted for context only (not relied upon) -> does not block pass
    fuse["upstream_protection"] = {
        "reference": "F1",
        "mpn": "SYNTH-15A-INLET",
        "rated_current_a": 15,
        "relies_on_upstream": False,
        "series_coordination": None,
    }
    report = run()
    assert report["status"] == "pass"
    assert report["rows"][0]["upstream_protection"]["fault_current_limit_supplied"] is None

    # Cited series coordination on a 55 A case still does not reduce 55 A below 35 A
    coord_doc = evidence("coord-note.txt", "Vendor coordination note (synthetic).")
    fuse["upstream_protection"]["relies_on_upstream"] = True
    fuse["upstream_protection"]["series_coordination"] = {
        "basis": "Manufacturer series-interruption note",
        "provenance": {
            "source": "Synthetic coordination record",
            "reviewed_by": "engineer",
            "reviewed_on": "2026-12-02",
        },
        "evidence": coord_doc,
    }
    case["available_fault_current_a"] = 55
    report = run()
    assert report["status"] == "fail"
    assert report["rows"][0]["available_fault_current_a"] == 55
    assert report["rows"][0]["upstream_protection"]["fault_current_limit_supplied"] is None


def test_module_entrypoint_end_to_end(declaration):
    _, run, path, _ = declaration
    run()
    proc = subprocess.run(
        [sys.executable, "-m", "kicad_tools.analysis.fuse_rating", str(path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 1
    payload = json.loads(proc.stdout)
    assert payload["status"] == "fail"
    assert len(payload["rows"]) == 2
    assert payload["rows"][0]["reference"] == "F2"
    assert payload["rows"][1]["outcome"] == "insufficient_capacity"


def test_ordinary_drc_without_fuse_declaration_retains_existing_behavior(tmp_path: Path, capsys):
    pcb_content = """(kicad_pcb
  (version 20240108)
  (generator "pcbnew")
  (general (thickness 1.6))
  (layers
    (0 "F.Cu" signal)
    (31 "B.Cu" signal)
    (44 "Edge.Cuts" user)
  )
  (setup (pad_to_mask_clearance 0))
  (net 0 "")
  (gr_rect (start 0 0) (end 50 50) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
)
"""
    pcb_path = tmp_path / "plain_board.kicad_pcb"
    pcb_path.write_text(pcb_content, encoding="utf-8")

    # Direct DRCChecker run has no fuse-rating findings
    results = DRCChecker(PCB.load(pcb_path)).check_all()
    assert results.error_count == 0
    assert all("fuse" not in v.rule_id.lower() for v in results.violations)

    # CLI check without any fuse declaration preserves existing DRC pass & no fuse rule
    exit_code = check_cmd.main([str(pcb_path), "--format", "json"])
    output = json.loads(capsys.readouterr().out)
    assert exit_code == 2  # existing incomplete verdict due to missing companion schematic
    assert output["summary"]["passed"] is True
    assert output["summary"]["errors"] == 0
    assert output["meta_checks"]["drc"]["status"] == "PASSED"
    assert all("fuse" not in k.lower() for k in output["coverage"])
    assert all("fuse" not in v.get("rule_id", "").lower() for v in output.get("violations", []))
