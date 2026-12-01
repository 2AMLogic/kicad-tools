"""A prior assembly-gap review covers only the measured findings in its release."""

import hashlib
import json
import shutil
from dataclasses import replace

import pytest

from kicad_tools.cli import readiness_cmd
from kicad_tools.cli.board_readiness import readiness_input_hash
from tests.test_kct_readiness_cmd import PCB_NAME, FakeEngines, make_board

RULE = "tht_smd_spacing"


@pytest.fixture
def reviewed(tmp_path):
    board = make_board(tmp_path)
    output = board / "output"
    (output / "fab_profile.json").write_text('{"mfr":"jlcpcb"}')
    engines = FakeEngines(board, warnings={RULE: 1}).bundle()

    def measured_check(pcb, manufacturer, path, args):
        result = engines.kct_check(pcb, manufacturer, path, args)
        report = json.loads(path.read_bytes())
        report["pcb_sha256"] = hashlib.sha256(pcb.read_bytes()).hexdigest()
        report["layers"] = 2
        report["copper_weights"] = {"outer": {"oz": 1.0, "source": "stackup"}}
        report["violations"][0].update(
            key="J2.5-FID2",
            evidence_hash="ev4:reviewed",
            actual_value=2.651207,
            required_value=3.05,
            status="warning",
            waived=False,
        )
        path.write_text(json.dumps(report))
        return result

    def package_report(options):
        shutil.copyfile(
            options.evidence_dir / "kct-check.json", options.output_dir / "kct-check.json"
        )
        return []

    assert (
        readiness_cmd.main(
            [str(board), "--mfr", "jlcpcb", "--generate", "--ack-warnings", RULE],
            engines=replace(engines, kct_check=measured_check, package_extras=package_report),
        )
        == 0
    )
    options = readiness_cmd.ReadinessOptions(
        board_dir=board,
        pcb=output / PCB_NAME,
        schematic=None,
        project=None,
        manufacturer="jlcpcb",
        mode="assembly",
        output_dir=output / "manufacturing",
        evidence_dir=output / "readiness-verification",
    )
    return options, json.loads((options.output_dir / "kct-check.json").read_bytes())


def _gate(options, report):
    outcome, _ = readiness_cmd._gate_warning_review(options, report)
    return outcome.status


def test_exact_review_is_reused_only_during_verification(reviewed):
    options, report = reviewed
    assert _gate(options, report) == "passed"
    assert _gate(replace(options, operation="generate"), report) == "failed"
    assert _gate(replace(options, manufacturer="jlcpcb-tier1"), report) == "failed"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("actual_value", 2.551255),
        ("required_value", 3.2),
        ("evidence_hash", "ev4:moved"),
        ("key", "J2.5-FID3"),
        ("status", "error"),
        ("waived", True),
    ],
)
def test_changed_finding_requires_review(reviewed, field, value):
    options, report = reviewed
    report["violations"][0][field] = value
    assert _gate(options, report) == "failed"


def test_added_finding_requires_review(reviewed):
    options, report = reviewed
    report["violations"].append({**report["violations"][0], "key": "J2.5-FID3"})
    assert _gate(options, report) == "failed"


def test_review_does_not_acknowledge_other_assembly_warnings(reviewed):
    options, report = reviewed
    report["violations"].append({"rule_id": "silk_over_copper", "severity": "warning"})
    assert _gate(options, report) == "failed"


def test_changed_fab_profile_requires_review(reviewed):
    options, report = reviewed
    (options.pcb.parent / "fab_profile.json").write_text('{"mfr":"jlcpcb-tier1"}')
    assert _gate(options, report) == "failed"


@pytest.mark.parametrize(
    ("field", "value"), [("layers", 4), ("copper_weights", {"outer": {"oz": 2.0}})]
)
def test_changed_effective_check_profile_requires_review(reviewed, field, value):
    options, report = reviewed
    report[field] = value
    assert _gate(options, report) == "failed"


def _rebind_packaged_report(options, saved: dict) -> None:
    """Make ``saved`` the packaged report, bound into the manifest and the receipt."""
    packaged = options.output_dir / "kct-check.json"
    packaged.write_text(json.dumps(saved))
    manifest_path = options.output_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_bytes())
    raw = packaged.read_bytes()
    manifest["files"]["kct-check.json"] = {
        "sha256": hashlib.sha256(raw).hexdigest(),
        "size": len(raw),
    }
    manifest_path.write_text(json.dumps(manifest))
    receipt_path = options.board_dir / "output" / "readiness.json"
    receipt = json.loads(receipt_path.read_bytes())
    for path in (packaged, manifest_path):
        rel = path.relative_to(options.board_dir).as_posix()
        receipt["inputs"][rel] = readiness_input_hash(rel, path.read_bytes())
    receipt_path.write_text(json.dumps(receipt))


#: The ``dfm_table`` receipt of a check report, as two table versions serialize
#: it (v4 before Issue #10925, v5 after) over the same thresholds.
_DFM_TABLE_V4 = {
    "version": 4,
    "stackup": "2-layer, 1oz outer / 0oz inner (assumed: no stackup/--copper weight declared)",
    "entry": "2layer_1oz",
    "thresholds": {"tht_smd_spacing": {"danger_mm": 2.032, "warning_mm": 3.05}},
}
_DFM_TABLE_V5 = {
    **_DFM_TABLE_V4,
    "version": 5,
    "construction": None,
    "resolved_by": "weight",
    "unsourced": [],
    "thresholds": {
        "tht_smd_spacing": {
            **_DFM_TABLE_V4["thresholds"]["tht_smd_spacing"],
            "scope": {"layers": "outer", "nets": "unlike_net"},
        }
    },
    "same_net_distinction": "unsourced",
}


def test_dfm_table_receipt_drift_does_not_invalidate_the_review(reviewed):
    """Issue #11373: the receipt's shape follows the DFM table schema, not the board.

    A package issued under one table version keeps its reviewed spacing findings
    when the verifier's receipt serializes the same thresholds under a newer
    one; the thresholds themselves are bound into each measured row.
    """
    options, report = reviewed
    saved = json.loads((options.output_dir / "kct-check.json").read_bytes())
    saved["copper_weights"]["dfm_table"] = _DFM_TABLE_V4
    _rebind_packaged_report(options, saved)
    report["copper_weights"]["dfm_table"] = _DFM_TABLE_V5
    assert _gate(options, report) == "passed"
    # The weights that select the entry still have to agree.
    saved["copper_weights"]["outer"] = {"oz": 2.0, "source": "stackup"}
    _rebind_packaged_report(options, saved)
    assert _gate(options, report) == "failed"


def test_missing_generated_receipt_requires_review(reviewed):
    options, report = reviewed
    (options.pcb.parent / "readiness.json").unlink()
    assert _gate(options, report) == "failed"


@pytest.mark.parametrize("damage", ["missing", "changed"])
def test_missing_or_changed_packaged_report_requires_review(reviewed, damage):
    options, report = reviewed
    packaged = options.output_dir / "kct-check.json"
    if damage == "missing":
        packaged.unlink()
    else:
        packaged.write_text(packaged.read_text() + "\n")
    assert _gate(options, report) == "failed"


@pytest.mark.parametrize(
    "damage", ["acknowledgment", "reviewed-count", "report-hash", "report-size"]
)
def test_manifest_must_record_the_review_and_bind_the_report(reviewed, damage):
    options, report = reviewed
    path = options.output_dir / "manifest.json"
    manifest = json.loads(path.read_bytes())
    if damage == "acknowledgment":
        manifest["acknowledged_warning_rules"] = []
    elif damage == "reviewed-count":
        manifest["warning_counts_by_rule"][RULE] = 0
    elif damage == "report-hash":
        manifest["files"]["kct-check.json"]["sha256"] = "0" * 64
    else:
        manifest["files"]["kct-check.json"]["size"] += 1
    path.write_text(json.dumps(manifest))
    # Even a receipt that binds this manifest cannot supply the missing review.
    receipt_path = options.board_dir / "output" / "readiness.json"
    receipt = json.loads(receipt_path.read_bytes())
    rel = path.relative_to(options.board_dir).as_posix()
    receipt["inputs"][rel] = readiness_input_hash(rel, path.read_bytes())
    receipt_path.write_text(json.dumps(receipt))
    assert _gate(options, report) == "failed"
