"""Declared four-terminal open-shunt states on the routed public Board 09."""

import json
from pathlib import Path

import pytest

from kicad_tools.cli.commands.creepage import run_creepage_command
from kicad_tools.cli.parser import create_parser

BOARD = (
    Path(__file__).resolve().parents[2] / "boards/09-usbc-pd-power/output/usbc_pd_power.kicad_pcb"
)
EDGE = "<board edge>"


def declaration(schematic):
    return {
        "schematic": str(schematic),
        "shunts": [
            {
                "ref": "RSH1",
                "polarities": [
                    {
                        "name": name,
                        "force_pin": force,
                        "sense_pin": sense,
                        "fault_voltage_v": voltage,
                        "compare_to_v": {"GND": 0, EDGE: 0},
                    }
                    for name, force, sense, voltage in (
                        ("input", "1", "2", {"min": -307, "max": 0}),
                        ("output", "4", "3", 307),
                    )
                ],
            }
        ],
    }


def run(capsys, board, *args):
    parser = create_parser()
    rc = run_creepage_command(
        parser.parse_args(
            [
                "creepage",
                str(board),
                "--standard",
                "iec60664",
                "--pollution-degree",
                "2",
                "--format",
                "json",
                *args,
            ]
        )
    )
    return rc, json.loads(capsys.readouterr().out)


def test_both_open_shunt_polarities_match_manual_census(tmp_path, capsys):
    decl = declaration(BOARD.with_suffix(".kicad_sch"))
    file = tmp_path / "faults.json"
    file.write_text(json.dumps(decl))
    rc, report = run(capsys, BOARD, "--open-shunt-faults", str(file))
    assert rc == 1 and report["gate_passed"] is False
    cases = report["fault_cases"]
    assert [(c["ref"], c["polarity"]) for c in cases] == [("RSH1", "input"), ("RSH1", "output")]
    for idx, (case, nets) in enumerate(
        zip(cases, [("VOUT_PRE", "KELVIN_P"), ("+5V_OUT", "KELVIN_N")], strict=True)
    ):
        assert case["unresolved_terminals"] == []
        assert {item["board_net"] for item in case["terminals"]} == set(nets)
        voltage = decl["shunts"][0]["polarities"][idx]["fault_voltage_v"]
        manual = tmp_path / "manual.json"
        manual.write_text(
            json.dumps({nets[0]: voltage, nets[1]: voltage, "GND": 0, "_edge_voltage": 0})
        )
        pairs = [arg for net in nets for peer in ("GND", EDGE) for arg in ("--pair", net, peer)]
        _, expected = run(capsys, BOARD, "--voltage-map", str(manual), *pairs)
        assert case["census"]["pairs"] == expected["pairs"]
        assert case["census"]["unresolved_pairs"] == []
        assert all(
            pair["governing_voltage_v"] == 307 and pair["witness"] for pair in expected["pairs"]
        )


@pytest.mark.parametrize(
    "defect", ["schematic_net", "physical_open", "missing_pin", "reused_pin", "wrong_expected_net"]
)
def test_one_bad_kelvin_binding_keeps_the_force_measurements(tmp_path, capsys, defect):
    board = BOARD
    schematic = BOARD.with_suffix(".kicad_sch")
    decl = declaration(schematic)
    polarity = decl["shunts"][0]["polarities"][0]
    if defect == "schematic_net":
        changed = tmp_path / schematic.name
        changed.write_text(
            schematic.read_text().replace('(label "KELVIN_P"', '(label "OTHER_SENSE"')
        )
        decl["schematic"] = changed.name
    elif defect == "physical_open":
        from kicad_tools.schema.pcb import PCB

        pcb = PCB.load(board)
        segments = [s for s in pcb.segments if pcb.nets[s.net_number].name == "KELVIN_P"]
        assert segments
        assert pcb.remove_segments(segments) == len(segments)
        board = tmp_path / board.name
        pcb.save(board)
    elif defect == "missing_pin":
        polarity["sense_pin"] = "99"
    elif defect == "reused_pin":
        polarity["sense_pin"] = "3"
    else:
        polarity["sense_net"] = "OTHER_SENSE"
    file = tmp_path / "faults.json"
    file.write_text(json.dumps(decl))
    rc, report = run(capsys, board, "--open-shunt-faults", str(file))
    first = report["fault_cases"][0]
    assert rc and not first["gate_passed"]
    assert [(row["role"], row["pin"]) for row in first["unresolved_terminals"]] == [
        ("sense", polarity["sense_pin"])
    ]
    assert {(row["net_a"], row["net_b"]) for row in first["census"]["pairs"]} == {
        ("VOUT_PRE", "GND"),
        ("VOUT_PRE", EDGE),
    }


def test_current_paths_alone_do_not_declare_a_fault_state(tmp_path, capsys):
    file = tmp_path / "faults.json"
    file.write_text(json.dumps({"paths": [{"name": "load", "continuous_a": 10}]}))
    rc, report = run(capsys, BOARD, "--open-shunt-faults", str(file))
    assert rc and not report["gate_passed"] and "error" in report


def test_edge_is_opt_in_and_missing_reference_keeps_measured_peers(tmp_path, capsys):
    decl = declaration(BOARD.with_suffix(".kicad_sch"))
    for row in decl["shunts"][0]["polarities"]:
        row.update(fault_voltage_v=0, compare_to_v={"GND": 0})
    file = tmp_path / "faults.json"
    file.write_text(json.dumps(decl))
    rc, complete = run(capsys, BOARD, "--open-shunt-faults", str(file))
    assert rc == 0 and complete["passed"]
    assert all(c["coverage"] == "complete" for c in complete["fault_cases"])
    assert all(
        row["net_b"] == "GND" for c in complete["fault_cases"] for row in c["census"]["pairs"]
    )

    decl["shunts"][0]["polarities"][0]["compare_to_v"]["missing"] = 0
    file.write_text(json.dumps(decl))
    rc, incomplete = run(capsys, BOARD, "--open-shunt-faults", str(file))
    first, second = incomplete["fault_cases"]
    assert rc == 1 and first["coverage"] == "incomplete" and second["gate_passed"]
    assert {r["reason"] for r in first["unresolved_comparisons"]} == {"unknown_net"}
    assert first["census"]["pairs"] == complete["fault_cases"][0]["census"]["pairs"]


def test_out_of_table_peer_preserves_a_supported_comparison(tmp_path, capsys):
    decl = declaration(BOARD.with_suffix(".kicad_sch"))
    decl["shunts"][0]["polarities"][0]["compare_to_v"]["GND"] = 1e6
    file = tmp_path / "faults.json"
    file.write_text(json.dumps(decl))
    rc, result = run(capsys, BOARD, "--open-shunt-faults", str(file))
    first, second = result["fault_cases"]
    assert rc == 1
    assert first["coverage"] == "incomplete" and second["coverage"] == "complete"
    assert {row["net_b"] for row in first["census"]["pairs"]} == {EDGE}
    assert {tuple(row["nets"]) for row in first["unresolved_comparisons"]} == {
        ("KELVIN_P", "GND"),
        ("VOUT_PRE", "GND"),
    }
