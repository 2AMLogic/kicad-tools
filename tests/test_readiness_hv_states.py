"""Every declared installation state earns its own HV verdict in one receipt (Issue #10782).

A board installed twice -- once with its negative terminal referenced, once with
its positive terminal referenced -- is reviewed under two voltage maps.  A
readiness run accepted only one ``--voltage-map`` and silently kept the last
one, so a clearance failure that existed under the other map never reached the
receipt.  The project now declares its named states in ``[[readiness.hv_state]]``:
the HV gate audits each one against the same checked PCB and settings, records
one entry per state in ``hv-isolation.json``, and passes only when every state
passes.  ``--verify`` compares every state's map hash with the generated
receipt.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from kicad_tools._shapely import has_shapely
from kicad_tools.cli import readiness_cmd
from kicad_tools.cli.board_readiness import read_readiness
from tests.creepage.fixtures import board_close_hv_source
from tests.test_kct_readiness_cmd import PCB_NAME, FakeEngines, check_status, make_board
from tests.test_readiness_project_output_root_10106 import layout_for, make_project
from tests.test_readiness_project_output_root_10106 import run as run_project

VMAP_ARGS = ("--hv-standard", "iec60664", "--hv-pollution-degree", "2")
#: The ~1 mm fixture pair across 150 V: far below the IEC 60664 PD2 / IIIa bound.
FAILING_PAIR = {"L_MAINS": 150, "GND": 0}
#: The same pair at the same potential: no requirement, the census passes.
SAME_POTENTIAL = {"L_MAINS": 0, "GND": 0}

#: ``hv-isolation.json`` as the single-map gate wrote it before declared states.
LEGACY_EVIDENCE_KEYS = {
    "gate_passed",
    "hv_material_group",
    "hv_min_mm",
    "hv_net_class",
    "hv_pollution_degree",
    "hv_standard",
    "hv_working_voltage",
    "isolation",
    "net_class_map_sha256",
    "pcb_sha256",
    "voltage_map",
    "voltage_map_sha256",
    "waive_attach_zone",
    "waive_same_footprint",
    "waived_count",
}
#: ``readiness.json`` top-level keys of that same single-map run.
LEGACY_RECEIPT_KEYS = {
    "blockers",
    "checked_at",
    "checks",
    "cpl_rotations",
    "engine",
    "evidence",
    "inputs",
    "manufacturer",
    "metrics",
    "mode",
    "report_sources",
    "schema_version",
    "source_pcb",
    "status",
}
#: One ``states[]`` entry: every key of the single-map document, plus its own
#: name and status.
STATE_KEYS = (LEGACY_EVIDENCE_KEYS - {"voltage_map", "voltage_map_sha256"}) | {
    "name",
    "status",
    "voltage_map",
    "voltage_map_sha256",
}


class _KeptBoardEngines(FakeEngines):
    """``FakeEngines`` whose refill keeps the synthetic HV board on disk."""

    def refill(self, pcb: Path):
        self.calls.append("refill")
        if not self.refill_ok:
            return readiness_cmd.EngineRun(ok=False, detail="kicad-cli not found on PATH")
        return readiness_cmd.EngineRun(ok=True)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def hv_board(tmp_path: Path) -> Path:
    """A board carrying one close HV pair and a net-class map declaring it."""
    board = make_board(tmp_path)
    (board / "output" / PCB_NAME).write_text(board_close_hv_source())
    (board / "output" / "net_class_map.json").write_text(json.dumps({"L_MAINS": {"name": "HV"}}))
    return board


def write_map(board: Path, state: str, voltages: dict) -> Path:
    path = board / "output" / f"vmap_{state}.json"
    path.write_text(json.dumps(voltages))
    return path


def declare_states(board: Path, *states: str) -> None:
    """Declare ``output/vmap_<state>.json`` states in the given order."""
    lines: list[str] = []
    for state in states:
        lines += [
            "[[readiness.hv_state]]",
            f'name = "{state}"',
            f'voltage_map = "output/vmap_{state}.json"',
            "",
        ]
    (board / ".kicad-tools.toml").write_text("\n".join(lines))


def hv_check(report: dict) -> dict:
    return next(check for check in report["checks"] if check["name"] == "hv_isolation")


def hv_evidence(board: Path, code: int) -> dict:
    """The HV evidence of a run: ``readiness/`` when ready, ``readiness-attempt/`` otherwise."""
    folder = "readiness" if code == 0 else "readiness-attempt"
    return json.loads((board / "output" / folder / "hv-isolation.json").read_text())


def run_generate(board: Path, *extra: str) -> tuple[int, dict]:
    fake = _KeptBoardEngines(board)
    code = readiness_cmd.main(
        [str(board), "--mfr", "jlcpcb", "--generate", *VMAP_ARGS, *extra], engines=fake.bundle()
    )
    # A blocked or unverified candidate is not published: its receipt is a diagnostic.
    # A resolution refusal (exit 2) writes no receipt at all.
    report_path = (
        board / "output" / ("readiness.json" if code == 0 else "readiness-attempt/readiness.json")
    )
    return code, json.loads(report_path.read_text()) if report_path.is_file() else {}


def run_verify(board: Path, *extra: str) -> tuple[int, dict]:
    fake = _KeptBoardEngines(board)
    code = readiness_cmd.main(
        [str(board), "--mfr", "jlcpcb", "--verify", *VMAP_ARGS, *extra], engines=fake.bundle()
    )
    report = json.loads(
        (board / "output" / "readiness-verification" / "readiness.json").read_text()
    )
    return code, report


needs_creepage = pytest.mark.skipif(not has_shapely(), reason="creepage requires shapely")


# ---------------------------------------------------------------------------
# The regression: a failure that lives in only one map fails whichever way the
# states are ordered
# ---------------------------------------------------------------------------


@needs_creepage
def test_a_failure_only_in_the_first_map_fails_and_names_the_state(tmp_path):
    board = hv_board(tmp_path)
    write_map(board, "negative_ref", FAILING_PAIR)
    write_map(board, "positive_ref", SAME_POTENTIAL)
    declare_states(board, "negative_ref", "positive_ref")

    code, report = run_generate(board)

    assert code != 0
    assert report["status"] == "blocked"
    assert check_status(report, "hv_isolation") == "failed"
    detail = hv_check(report)["detail"]
    assert "negative_ref: failed" in detail
    assert "positive_ref: passed" in detail
    assert any(
        blocker.startswith("HV state 'negative_ref': HV isolation audit failed")
        for blocker in report["blockers"]
    )
    assert not any("positive_ref" in blocker for blocker in report["blockers"])
    states = hv_evidence(board, code)["states"]
    assert [state["name"] for state in states] == ["negative_ref", "positive_ref"]
    assert [state["status"] for state in states] == ["failed", "passed"]


@needs_creepage
def test_swapping_the_declaration_order_fails_the_same_map(tmp_path):
    board = hv_board(tmp_path)
    write_map(board, "negative_ref", FAILING_PAIR)
    write_map(board, "positive_ref", SAME_POTENTIAL)
    declare_states(board, "positive_ref", "negative_ref")

    code, report = run_generate(board)

    assert code != 0
    assert check_status(report, "hv_isolation") == "failed"
    states = hv_evidence(board, code)["states"]
    assert [state["name"] for state in states] == ["positive_ref", "negative_ref"]
    assert [state["status"] for state in states] == ["passed", "failed"]
    assert any(
        blocker.startswith("HV state 'negative_ref': HV isolation audit failed")
        for blocker in report["blockers"]
    )
    assert not any("positive_ref" in blocker for blocker in report["blockers"])


@needs_creepage
@pytest.mark.parametrize("sidecar", [None, {"GND": {"name": "Signal"}}])
def test_declared_states_run_without_a_declared_hv_class(tmp_path, sidecar):
    board = hv_board(tmp_path)
    pcb = board / "output" / PCB_NAME
    pcb.write_text(board_close_hv_source().replace("L_MAINS", "RAIL_A"))
    classes = board / "output/net_class_map.json"
    if sidecar is None:
        classes.unlink()
    else:
        classes.write_text(json.dumps(sidecar))
    write_map(board, "energized", {"RAIL_A": 150, "GND": 0})
    write_map(board, "idle", {"RAIL_A": 0, "GND": 0})
    declare_states(board, "energized", "idle")

    code, report = run_generate(board)

    assert code != 0
    assert check_status(report, "hv_isolation") == "failed"
    energized, idle = hv_evidence(board, code)["states"]
    assert (energized["name"], energized["status"]) == ("energized", "failed")
    assert (idle["name"], idle["status"]) == ("idle", "not_run")
    assert "voltage map" in hv_check(report)["detail"]
    assert energized["net_class_map_sha256"] == (_sha256(classes) if sidecar else None)


@needs_creepage
def test_every_passing_state_is_bound_to_the_board_settings_and_its_own_map(tmp_path):
    board = hv_board(tmp_path)
    maps = {
        name: write_map(board, name, SAME_POTENTIAL) for name in ("negative_ref", "positive_ref")
    }
    declare_states(board, "negative_ref", "positive_ref")

    code, report = run_generate(board)

    assert code == 0
    assert check_status(report, "hv_isolation") == "passed"
    evidence = hv_evidence(board, code)
    assert "voltage_map" not in evidence
    assert "voltage_map_sha256" not in evidence
    assert evidence["gate_passed"] is True
    pcb_sha = _sha256(board / "output" / PCB_NAME)
    for state in evidence["states"]:
        assert set(state) == STATE_KEYS
        assert state["status"] == "passed"
        assert state["pcb_sha256"] == pcb_sha
        assert state["hv_standard"] == "iec60664"
        assert state["hv_pollution_degree"] == 2
        assert state["hv_material_group"] == "IIIa"
        assert state["waive_same_footprint"] is False
        assert state["waive_attach_zone"] is False
        assert state["gate_passed"] is True
        assert state["isolation"]["passed"] is True
        name = state["name"]
        assert state["voltage_map"] == f"output/vmap_{name}.json"
        assert state["voltage_map_sha256"] == _sha256(maps[name])
        assert report["inputs"][state["voltage_map"]] == state["voltage_map_sha256"]
    # The receipt itself gains no key: the states live in the hashed evidence.
    assert set(report) == LEGACY_RECEIPT_KEYS
    assert read_readiness(board)["status"] == "ready"


@needs_creepage
def test_a_single_map_keeps_the_legacy_evidence_and_receipt_keys(tmp_path):
    board = hv_board(tmp_path)
    vmap = write_map(board, "single", SAME_POTENTIAL)

    code, report = run_generate(board, "--voltage-map", str(vmap))

    assert code == 0
    evidence = hv_evidence(board, code)
    assert set(evidence) == LEGACY_EVIDENCE_KEYS
    assert "states" not in evidence
    assert set(report) == LEGACY_RECEIPT_KEYS
    assert set(hv_check(report)) == {"name", "status", "detail"}


@needs_creepage
def test_an_unreadable_state_map_is_not_run_and_names_the_state(tmp_path):
    board = hv_board(tmp_path)
    write_map(board, "negative_ref", SAME_POTENTIAL)
    (board / "output" / "vmap_positive_ref.json").write_text("{not json")
    declare_states(board, "negative_ref", "positive_ref")

    code, report = run_generate(board)

    assert code != 0
    assert report["status"] == "unverified"
    assert check_status(report, "hv_isolation") == "not_run"
    detail = hv_check(report)["detail"]
    assert "negative_ref: passed" in detail
    assert "positive_ref: not_run" in detail
    assert any(
        blocker.startswith(
            "HV state 'positive_ref': Isolation audit could not verify: voltage map could not be loaded"
        )
        for blocker in report["blockers"]
    )
    assert [state["status"] for state in hv_evidence(board, code)["states"]] == [
        "passed",
        "not_run",
    ]


@needs_creepage
def test_waiver_flags_apply_to_every_state_and_are_recorded_per_state(tmp_path):
    board = hv_board(tmp_path)
    write_map(board, "negative_ref", SAME_POTENTIAL)
    write_map(board, "positive_ref", SAME_POTENTIAL)
    declare_states(board, "negative_ref", "positive_ref")

    code, report = run_generate(board, "--waive-same-footprint")

    assert code == 0, report["blockers"]
    states = hv_evidence(board, code)["states"]
    assert [state["waive_same_footprint"] for state in states] == [True, True]
    assert [state["waive_attach_zone"] for state in states] == [False, False]


# ---------------------------------------------------------------------------
# --verify re-checks every state's map hash against the generated receipt
# ---------------------------------------------------------------------------


@needs_creepage
def test_verify_passes_while_every_state_map_is_unchanged(tmp_path):
    board = hv_board(tmp_path)
    write_map(board, "negative_ref", SAME_POTENTIAL)
    write_map(board, "positive_ref", SAME_POTENTIAL)
    declare_states(board, "negative_ref", "positive_ref")
    assert run_generate(board)[0] == 0

    code, report = run_verify(board)

    assert code == 0
    assert check_status(report, "hv_isolation") == "passed"
    verification = board / "output" / "readiness-verification" / "hv-isolation.json"
    states = json.loads(verification.read_text())["states"]
    assert [state["drift"] for state in states] == [None, None]


@needs_creepage
def test_verify_fails_when_any_state_map_drifts(tmp_path):
    board = hv_board(tmp_path)
    write_map(board, "negative_ref", SAME_POTENTIAL)
    drifted = write_map(board, "positive_ref", SAME_POTENTIAL)
    declare_states(board, "negative_ref", "positive_ref")
    assert run_generate(board)[0] == 0
    before = _sha256(drifted)
    # Still a valid, passing map: only the bytes differ from the generated receipt.
    drifted.write_text(json.dumps({**SAME_POTENTIAL, "UNUSED": 12}))
    # The consumer-side validator sees the same drift through the hashed inputs.
    stale = read_readiness(board)
    assert stale["status"] == "unverified"
    assert "Evidence is stale: output/vmap_positive_ref.json changed" in stale["blockers"][0]

    code, report = run_verify(board)

    assert code != 0
    assert check_status(report, "hv_isolation") == "failed"
    assert any(
        blocker.startswith(
            "HV state 'positive_ref': voltage map changed since the generated receipt"
        )
        for blocker in report["blockers"]
    )
    assert not any("negative_ref" in blocker for blocker in report["blockers"])
    verification = board / "output" / "readiness-verification" / "hv-isolation.json"
    negative, positive = json.loads(verification.read_text())["states"]
    assert negative["drift"] is None
    assert before in positive["drift"]
    assert positive["voltage_map_sha256"] == _sha256(drifted)
    assert positive["status"] == "failed"


@needs_creepage
def test_verify_fails_for_a_state_the_generated_receipt_never_covered(tmp_path):
    board = hv_board(tmp_path)
    write_map(board, "negative_ref", SAME_POTENTIAL)
    write_map(board, "positive_ref", SAME_POTENTIAL)
    declare_states(board, "negative_ref")
    assert run_generate(board)[0] == 0
    declare_states(board, "negative_ref", "positive_ref")

    code, report = run_verify(board)

    assert code != 0
    assert check_status(report, "hv_isolation") == "failed"
    assert any(
        blocker.startswith("HV state 'positive_ref': not recorded in the generated receipt")
        for blocker in report["blockers"]
    )


@needs_creepage
def test_verify_fails_for_a_recorded_state_the_project_no_longer_declares(tmp_path):
    board = hv_board(tmp_path)
    write_map(board, "negative_ref", SAME_POTENTIAL)
    write_map(board, "positive_ref", SAME_POTENTIAL)
    declare_states(board, "negative_ref", "positive_ref")
    assert run_generate(board)[0] == 0
    declare_states(board, "negative_ref")

    code, report = run_verify(board)

    assert code != 0
    assert check_status(report, "hv_isolation") == "failed"
    assert any(
        "generated receipt covered HV state 'positive_ref' that the project no longer declares"
        in blocker
        for blocker in report["blockers"]
    )


# ---------------------------------------------------------------------------
# Resolution refusals: nothing is signed off on an incomplete declaration
# ---------------------------------------------------------------------------


def test_a_missing_state_map_is_refused_and_names_the_state(tmp_path, capsys):
    board = hv_board(tmp_path)
    declare_states(board, "negative_ref")

    code, report = run_generate(board)

    assert code == 2
    assert report == {}
    assert "[readiness] hv_state 'negative_ref' voltage map not found" in capsys.readouterr().err


def test_duplicate_state_names_are_refused(tmp_path, capsys):
    board = hv_board(tmp_path)
    write_map(board, "negative_ref", SAME_POTENTIAL)
    declare_states(board, "negative_ref", "negative_ref")

    code, report = run_generate(board)

    assert code == 2
    assert report == {}
    assert "repeats the state name 'negative_ref'" in capsys.readouterr().err


def test_declared_states_cannot_be_combined_with_a_voltage_map_flag(tmp_path, capsys):
    board = hv_board(tmp_path)
    vmap = write_map(board, "single", SAME_POTENTIAL)
    declare_states(board, "single")

    code, report = run_generate(board, "--voltage-map", str(vmap))

    assert code == 2
    assert report == {}
    assert "--voltage-map cannot be combined with the [readiness] hv_state" in (
        capsys.readouterr().err
    )


def test_declared_states_require_the_standard_and_pollution_degree(tmp_path, capsys):
    board = hv_board(tmp_path)
    write_map(board, "negative_ref", SAME_POTENTIAL)
    declare_states(board, "negative_ref")

    code = readiness_cmd.main(
        [str(board), "--mfr", "jlcpcb", "--generate", "--hv-standard", "iec60664"],
        engines=_KeptBoardEngines(board).bundle(),
    )

    assert code == 2
    assert "[readiness] hv_state declarations require --hv-standard and --hv-pollution-degree" in (
        capsys.readouterr().err
    )


# ---------------------------------------------------------------------------
# States declared beside a sibling board (project TOML + declared output root)
# ---------------------------------------------------------------------------


@needs_creepage
@pytest.mark.parametrize("declared_output", [True, False])
def test_states_beside_a_sibling_board_are_staged_and_bound_to_the_project(
    tmp_path, declared_output
):
    project = make_project(
        tmp_path,
        declaration=(
            ('[readiness]\noutput_root = "output"\n\n' if declared_output else "")
            + '[[readiness.hv_state]]\nname = "negative_ref"\nvoltage_map = "hv/vmap_negative.json"\n'
        ),
    )
    (project / "kicad" / "board.kicad_pcb").write_text(board_close_hv_source())
    (project / "kicad" / "net_class_map.json").write_text(json.dumps({"L_MAINS": {"name": "HV"}}))
    (project / "hv").mkdir()
    vmap = project / "hv" / "vmap_negative.json"
    vmap.write_text(json.dumps(SAME_POTENTIAL))

    args = VMAP_ARGS if declared_output else (*VMAP_ARGS, "--project-root", str(project))
    code, _ = run_project(project, "--generate", *args, fake=_KeptBoardEngines(project / "kicad"))
    assert code == 0

    release = project / "output" if declared_output else project / "kicad/output"
    report = json.loads((release / "readiness.json").read_text())
    hashes = report["inputs"] if declared_output else report["external_inputs"]
    assert hashes["hv/vmap_negative.json"] == _sha256(vmap)
    evidence = json.loads((release / "readiness" / "hv-isolation.json").read_text())
    assert evidence["states"][0]["voltage_map"] == "hv/vmap_negative.json"
    layout = layout_for(project) if declared_output else None
    assert read_readiness(project / "kicad", layout=layout)["status"] == "ready"

    code, _ = run_project(project, "--verify", *args, fake=_KeptBoardEngines(project / "kicad"))
    assert code == 0

    vmap.write_text(json.dumps({**SAME_POTENTIAL, "UNUSED": 12}))
    assert read_readiness(project / "kicad", layout=layout)["status"] == "unverified"
    code, _ = run_project(project, "--verify", *args, fake=_KeptBoardEngines(project / "kicad"))
    assert code != 0
    diagnostic = json.loads((release / "readiness-verification/readiness.json").read_text())
    assert any(
        "negative_ref" in msg and "voltage map changed" in msg for msg in diagnostic["blockers"]
    )


@needs_creepage
@pytest.mark.parametrize("corrupt_receipt", [False, True])
def test_verify_requires_hash_bound_hv_evidence_from_a_readable_receipt(tmp_path, corrupt_receipt):
    board = hv_board(tmp_path)
    write_map(board, "negative_ref", SAME_POTENTIAL)
    voltage_map = write_map(board, "positive_ref", SAME_POTENTIAL)
    declare_states(board, "negative_ref", "positive_ref")
    assert run_generate(board)[0] == 0
    if corrupt_receipt:
        (board / "output/readiness.json").write_text("{")
    else:
        voltage_map.write_text(json.dumps({**SAME_POTENTIAL, "UNUSED": 99}))
        evidence_path = board / "output/readiness/hv-isolation.json"
        evidence = json.loads(evidence_path.read_text())
        evidence["states"][1]["voltage_map_sha256"] = _sha256(voltage_map)
        evidence_path.write_text(json.dumps(evidence))

    code, report = run_verify(board)

    assert code != 0
    assert check_status(report, "hv_isolation") == "failed"
    assert any(("receipt" if corrupt_receipt else "evidence") in msg for msg in report["blockers"])


@needs_creepage
def test_verify_detects_removal_of_every_signed_off_state(tmp_path):
    board = hv_board(tmp_path)
    write_map(board, "negative_ref", SAME_POTENTIAL)
    declare_states(board, "negative_ref")
    assert run_generate(board)[0] == 0
    (board / ".kicad-tools.toml").write_text("[readiness]\n")

    code, report = run_verify(board)

    assert code != 0
    assert check_status(report, "hv_isolation") == "failed"
    assert any("no longer declares" in msg and "negative_ref" in msg for msg in report["blockers"])


@needs_creepage
def test_verify_requires_the_map_binding_in_the_receipt(tmp_path):
    board = hv_board(tmp_path)
    write_map(board, "active", SAME_POTENTIAL)
    declare_states(board, "active")
    assert run_generate(board)[0] == 0
    path = board / "output/readiness.json"
    receipt = json.loads(path.read_text())
    del receipt["inputs"]["output/vmap_active.json"]
    path.write_text(json.dumps(receipt))

    code, report = run_verify(board)

    assert code != 0
    assert any("no matching input hash for HV state 'active'" in msg for msg in report["blockers"])


@needs_creepage
def test_verify_detects_a_different_map_path_with_the_same_bytes(tmp_path):
    board = hv_board(tmp_path)
    write_map(board, "active", SAME_POTENTIAL)
    declare_states(board, "active")
    assert run_generate(board)[0] == 0
    write_map(board, "alternate", SAME_POTENTIAL)
    config = board / ".kicad-tools.toml"
    config.write_text(config.read_text().replace("vmap_active.json", "vmap_alternate.json"))

    code, report = run_verify(board)

    assert code != 0
    assert any("voltage map path changed" in msg for msg in report["blockers"])
