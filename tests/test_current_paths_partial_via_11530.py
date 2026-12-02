"""A barrel in series with a two-rail junction carries the declared contribution."""

import json
from dataclasses import replace

import pytest

from kicad_tools.cli.check_cmd import main as check
from kicad_tools.router.current_paths import CurrentPathSpec, PathEndpoint, dump_current_path_specs
from kicad_tools.schema.pcb import PCB
from kicad_tools.validate.rules.path_ampacity import PathAmpacityRule
from tests.test_cli_current_paths_tap_10799 import _run_audit
from tests.test_path_ampacity_barrel_plating_11476 import _jlcpcb_profile, _rules
from tests.test_path_ampacity_check import _case


def _board(*, bypass=False, reorder=False, split=True):
    pads = [
        f'(footprint "TP" (layer "F.Cu") (at {x} 20) '
        f'(property "Reference" "{ref}") '
        '(pad "1" thru_hole circle (at 0 0) (size 1 1) (drill 0.5) '
        '(layers "*.Cu") (net 1 "P")))'
        for ref, x in (("J1", 10), ("TP1", 40), ("J2", 70))
    ]
    tracks = [
        ((10, 20), (25, 20), "F.Cu"),
        ((25, 20), (40, 20), "B.Cu"),
        ((40, 20), (70, 20), "B.Cu"),
    ]
    if split:
        tracks.append(((40, 20), (70, 20), "F.Cu"))
    vias = [(25, 20)]
    if bypass:
        # These stubs reach the original via lands, but neither stub touches
        # the source/sink tracks. Removing the lands would falsely cut the path.
        vias.append((25, 24))
        tracks.extend(((25, 20.38), (25, 24), layer) for layer in ("F.Cu", "B.Cu"))
    records = [
        *pads,
        *(
            f'(via (at {x} {y}) (size 1) (drill 0.35) (layers "F.Cu" "B.Cu") (net 1))'
            for x, y in vias
        ),
        *(
            f'(segment (start {x} {y}) (end {u} {v}) (width 0.2) (layer "{layer}") (net 1))'
            for (x, y), (u, v), layer in tracks
        ),
    ]
    if reorder:
        records.reverse()
    return (
        '(kicad_pcb (version 20240108) (generator "test") '
        '(layers (0 "F.Cu" signal) (31 "B.Cu" signal)) (net 1 "P")\n' + "\n".join(records) + ")"
    )


def _spec(reverse=False):
    j1, j2 = PathEndpoint("J1", "1"), PathEndpoint("J2", "1")
    return CurrentPathSpec(
        name="load",
        net_name="P",
        source=j2 if reverse else j1,
        sink=j1 if reverse else j2,
        continuous_a=1.32,
    )


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("reorder", [False, True])
@pytest.mark.parametrize("bypass", [False, True])
def test_ambiguous_junction_reports_only_mandatory_via(tmp_path, reverse, reorder, bypass):
    pcb = tmp_path / "board.kicad_pcb"
    pcb.write_text(_board(bypass=bypass, reorder=reorder))
    spec = _spec(reverse)
    sidecar = tmp_path / "current_paths.json"
    sidecar.write_text(json.dumps(dump_current_path_specs([spec])))
    (audit,) = _run_audit(pcb, sidecar)["resolutions"]
    assert audit["status"] == "ambiguous"
    assert "TP1.1" in audit["reason"]
    report = tmp_path / "report.json"
    check(
        [
            str(pcb),
            "--drc-only",
            "--mfr",
            "jlcpcb",
            "--current-paths",
            str(sidecar),
            "--format",
            "json",
            "--output",
            str(report),
        ]
    )
    factory = json.loads(report.read_text())
    assert any("TP1.1" in v["message"] for v in factory["violations"])
    if bypass:
        assert audit["layer_changes"] == []
        assert not factory.get("path_ampacity_screenings")
        return
    (change,) = audit["layer_changes"]
    assert change["position"] == [25, 20]
    assert change["from_layer"] == ("B.Cu" if reverse else "F.Cu")
    assert change["evidence_scope"] == "declared_path_contribution"
    (screening,) = factory["path_ampacity_screenings"]
    assert screening["status"] == "ambiguous"
    assert screening["elements"] == []
    (transfer,) = screening["barrel_transfers"]
    assert transfer["evidence_scope"] == change["evidence_scope"]
    assert transfer["location"] == change["position"]
    assert transfer["current_a"] == pytest.approx(1.32)
    assert transfer["capacity_a"] == pytest.approx(1.3734034)
    assert transfer["min_finished_bore_mm"] == pytest.approx(0.27)
    assert transfer["wall_um"] == 18
    assert transfer["wall_guarantee"] == "unknown"


def test_shared_barrel_is_screened_once_per_declared_contribution(tmp_path):
    pcb = tmp_path / "board.kicad_pcb"
    pcb.write_text(_board())
    partial = _spec()
    feeder = replace(partial, name="feeder", sink=PathEndpoint("TP1", "1"), continuous_a=0.2)
    rule = PathAmpacityRule(
        specs=[partial, feeder],
        cases=[_case("both", ("load", 1.32), ("feeder", 0.2))],
        manufacturer_id="jlcpcb",
    )
    results = rule.check(PCB.load(pcb), _rules(_jlcpcb_profile()))
    assert any("combined current" in v.message and "not established" in v.message for v in results)
    assert [r["path"] for r in rule.screenings] == ["load", "feeder"]
    for record, spec in zip(rule.screenings, (partial, feeder), strict=True):
        (transfer,) = record["barrel_transfers"]
        assert transfer["current_a"] == spec.continuous_a
        assert transfer["capacity_a"] == pytest.approx(1.3734034)


def test_resolved_control_and_partial_use_the_same_fabrication_screen(tmp_path):
    pcb = tmp_path / "board.kicad_pcb"
    spec = replace(_spec(), continuous_a=2.0)
    rule = PathAmpacityRule([spec], manufacturer_id="jlcpcb")
    transfers = []
    for split in (False, True):
        pcb.write_text(_board(split=split))
        findings = rule.check(PCB.load(pcb), _rules(_jlcpcb_profile()))
        (screening,) = rule.screenings
        (transfer,) = screening["barrel_transfers"]
        transfers.append(transfer)
        assert sum("combined capacity" in v.message for v in findings) == 1
        assert any("is not guaranteed" in v.message for v in findings)
        assert (screening["status"] == "ambiguous") == split
    assert transfers[1] == {**transfers[0], "evidence_scope": "declared_path_contribution"}


@pytest.mark.parametrize("unknown", ["unmodeled_arc", "missing_terminal", "via_padstack"])
def test_incomplete_topology_withholds_barrel_evidence(tmp_path, unknown):
    pcb = tmp_path / "board.kicad_pcb"
    board = _board()
    spec = _spec()
    if unknown == "unmodeled_arc":
        board = (
            board[:-1]
            + '(arc (start 10 20) (mid 25 35) (end 40 20) (width 0.2) (layer "F.Cu") (net 1)))'
        )
    elif unknown == "via_padstack":
        board = board.replace(
            "(size 1) (drill 0.35)",
            '(padstack (mode custom) (layer "B.Cu" (size 2))) (size 1) (drill 0.35)',
        )
    else:
        spec = replace(spec, source=PathEndpoint("missing", "1"))
    pcb.write_text(board)
    sidecar = tmp_path / "current_paths.json"
    sidecar.write_text(json.dumps(dump_current_path_specs([spec])))
    report = _run_audit(pcb, sidecar)
    (resolution,) = report["resolutions"]
    assert resolution["status"] == ("unresolved" if unknown == "missing_terminal" else "ambiguous")
    assert resolution["layer_changes"] == []
    if unknown == "unmodeled_arc":
        assert report["unmodeled"]["P"][0]["kind"] == "arc"
