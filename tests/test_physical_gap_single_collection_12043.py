"""One copper collection per fab-view gap check (Issue #12043).

The fab view of ``physical_copper_gap`` makes two judgments over the same
board copper -- the slit scan under the resolved bands, and the 2 oz pad
mask-bridge check -- and used to collect the copper for each. These tests
pin the shared collection, the standalone passes its results must match,
and that a board edit between two calls is still seen.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from unittest.mock import patch

import pytest

from kicad_tools.cli import main
from kicad_tools.schema.pcb import PCB
from kicad_tools.sexp import parse_string
from kicad_tools.validate.checker import DRCChecker
from kicad_tools.validate.rules import physical_gap
from kicad_tools.validate.rules.physical_gap import (
    FabGapPolicy,
    GapBand,
    check_pad_mask_bridge,
    check_physical_copper_gap,
    check_physical_copper_gap_fab_view,
)

FIX = Path(__file__).parent / "fixtures" / "fab_dfm_parity"
CASES = FIX / "pad_spacing_cases.kicad_pcb"
# The JLCPCB ``2layer_2oz`` bands: a 0.14 mm pad gap fails the 0.15 mm pad
# edge and the 0.20 mm mask-bridge edge alike.
POLICY = FabGapPolicy(trace=GapBand(0.1524, None), pad=GapBand(0.15, None))


def _check(pcb, policy=POLICY, copper_oz=2.0):
    return DRCChecker(
        pcb, fab_view=True, fab_view_gap_policy=policy, fab_view_copper_oz=copper_oz
    ).check_physical_copper_gap()


def _collected(run):
    """Run ``run()`` under a ``_collect`` counter: ``(results, collections)``."""
    with patch.object(physical_gap, "_collect", wraps=physical_gap._collect) as collect:
        results = run()
    return results, collect.call_count


def _messages(results):
    return [v.message for v in results.violations]


def test_cli_collects_the_copper_once_and_keeps_both_findings(capsys):
    """The issue's regression check: one collection, same findings, same exit."""
    results, collections = _collected(
        lambda: main(
            [
                "check",
                str(CASES),
                "--mfr",
                "jlcpcb",
                "--copper",
                "2",
                "--only",
                "physical_copper_gap",
                "--drc-only",
                "--format",
                "json",
            ]
        )
    )
    assert collections == 1
    assert results == 2
    report = json.loads(capsys.readouterr().out)
    assert report["summary"]["rules_checked"] == 2
    assert (report["summary"]["errors"], report["summary"]["infos"]) == (6, 1)
    slit = [
        v
        for v in report["violations"]
        if v["message"].startswith("Physical copper gap 0.1400mm < 0.1500mm")
    ]
    bridge = [
        v
        for v in report["violations"]
        if v["message"].startswith("Pad mask bridge 0.1400mm < 0.2000mm")
    ]
    # One 0.14 mm gap, two judgments: the slit scan's and the mask bridge's.
    # Both stay listed although they share a waiver key.
    assert len(slit) == len(bridge) == 1
    slit, bridge = slit[0], bridge[0]
    shared = {
        "rule_id": "physical_copper_gap",
        "severity": "error",
        "fab_band": "pad",
        "location": [35.57, 5.5],
        "layer": "F.Cu",
        "items": ["P5:pad:0", "P6:pad:0"],
        "nets": ["A", "B"],
        "closest_locations": [[35.5, 5.5], [35.64, 5.5]],
        "key": "physical_copper_gap|P5:pad:0,P6:pad:0|A,B|F.Cu",
    }
    for finding in (slit, bridge):
        assert {k: finding[k] for k in shared} == shared
    assert slit["required_value"] == pytest.approx(0.15)
    assert slit["witnesses"] == ["P5:pad:0", "P6:pad:0"]
    assert slit["evidence_hash"] == "ev4:504f567c8eb94b2f"
    assert bridge["required_value"] == pytest.approx(0.20)
    assert bridge["witnesses"] == []
    assert bridge["evidence_hash"] == "ev4:8e20422e25d9c0bc"
    # Slit findings first, then the bridges, each in its own pass's order.
    kinds = [v["message"].split(" ")[0] for v in report["violations"]]
    assert kinds == ["Physical", "Physical", "Physical", "Zone-fill", "Pad", "Pad", "Pad"]


def test_fab_view_matches_the_standalone_passes_in_order():
    """One collection, and exactly what the two standalone passes report."""
    pcb = PCB.load(str(CASES))
    results, collections = _collected(lambda: _check(pcb))
    assert collections == 1
    assert results.rules_checked == 2
    slits = check_physical_copper_gap_fab_view(pcb, POLICY).violations
    bridges = check_pad_mask_bridge(pcb, 2.0).violations
    assert slits and bridges
    assert results.violations == slits + bridges


@pytest.mark.parametrize(
    "policy,copper_oz,collections,rules_checked",
    [
        (POLICY, 2.0, 1, 2),
        (POLICY, 1.0, 1, 2),
        (POLICY, None, 1, 2),
        (None, 2.0, 1, 1),
        (None, 1.0, 0, 1),
        (None, None, 0, 1),
    ],
)
def test_collection_count_by_policy_and_weight(policy, copper_oz, collections, rules_checked):
    """Neither judgment collects for a weight it does not judge; both share one."""
    pcb = PCB.load(str(CASES))
    results, count = _collected(lambda: _check(pcb, policy, copper_oz))
    assert (count, results.rules_checked) == (collections, rules_checked)


def test_missing_policy_keeps_its_finding_and_still_checks_bridges():
    pcb = PCB.load(str(CASES))
    results, collections = _collected(lambda: _check(pcb, policy=None))
    assert collections == 1
    assert [v.rule_id for v in results.violations][:1] == ["physical_copper_gap_incomplete"]
    assert results.violations[0].severity == "info"
    assert "no DFM threshold entry" in results.violations[0].message
    assert results.violations[1:] == check_pad_mask_bridge(pcb, 2.0).violations
    assert results.violations[1:]


def test_unknown_weight_fails_closed_after_the_slits():
    pcb = PCB.load(str(CASES))
    results, collections = _collected(lambda: _check(pcb, copper_oz=None))
    assert collections == 1
    assert results.violations[:-1] == check_physical_copper_gap_fab_view(pcb, POLICY).violations
    assert results.violations[-1].severity == "info"
    assert "copper weight unknown" in results.violations[-1].message


def test_standalone_passes_and_explicit_threshold_collect_once_each():
    pcb = PCB.load(str(CASES))

    def explicit():
        return DRCChecker(pcb, physical_copper_gap_mm=0.2).check_physical_copper_gap()

    for run, collections in [
        (explicit, 1),
        (lambda: check_physical_copper_gap(pcb, 0.2), 1),
        (lambda: check_physical_copper_gap_fab_view(pcb, POLICY), 1),
        (lambda: check_pad_mask_bridge(pcb, 2.0), 1),
        (lambda: check_pad_mask_bridge(pcb, 1.0), 0),
        (lambda: check_pad_mask_bridge(pcb, None), 0),
        (lambda: DRCChecker(pcb).check_physical_copper_gap(), 0),
    ]:
        assert _collected(run)[1] == collections


def _board(*items):
    return PCB(
        parse_string(
            """(kicad_pcb (version 20240108) (generator pcbnew)
      (general (thickness 1.6))
      (layers (0 "F.Cu" signal) (31 "B.Cu" signal))
      (net 0 "") (net 1 "GND") (net 2 "VCC")
    """
            + "\n".join(items)
            + ")"
        )
    )


def _pad_footprint(ref, x, net):
    name = {1: "GND", 2: "VCC"}[net]
    return f'''(footprint "X" (layer "F.Cu") (at {x} 0)
      (property "Reference" "{ref}")
      (pad "1" smd circle (at 0 0) (size 1 1) (layers "F.Cu")
           (net {net} "{name}") (uuid "{ref}.1")))'''


def test_board_edit_between_calls_is_seen():
    """The shared copper is per call: nothing is kept past the returned results."""
    pcb = _board(_pad_footprint("U1", 0, 1), _pad_footprint("U2", 1.14, 2))
    checker = DRCChecker(pcb, fab_view=True, fab_view_gap_policy=POLICY, fab_view_copper_oz=2.0)
    with patch.object(physical_gap, "_collect", wraps=physical_gap._collect) as collect:
        first = checker.check_physical_copper_gap()
        assert collect.call_count == 1
        assert sorted(v.severity for v in first.violations) == ["error", "error"]
        pcb.footprints[1].position = (2.0, 0.0)
        second = checker.check_physical_copper_gap()
    assert collect.call_count == 2
    assert not second.violations


def test_unsupported_geometry_is_collected_once_and_reported_once():
    track = '(segment (start 0 0) (end 4 0) (width banana) (layer "F.Cu") (net 1) (uuid "t"))'
    pcb = _board(track, _pad_footprint("U1", 0, 1), _pad_footprint("U2", 1.14, 2))
    results, collections = _collected(lambda: _check(pcb))
    assert collections == 1
    incomplete = [v for v in results.violations if v.rule_id == "physical_copper_gap_incomplete"]
    assert len(incomplete) == 1
    assert incomplete[0].severity == "error"
    assert results.rules_checked == 2
    assert not [v for v in results.violations if v.message.startswith("Pad mask bridge")]


def test_slit_finding_fields_match_the_explicit_pass():
    """The shared finding builder carries every field the old callbacks did."""
    pcb = _board(_pad_footprint("U1", 0, 1), _pad_footprint("U2", 1.14, 2))
    (finding,) = [
        v for v in check_physical_copper_gap_fab_view(pcb, POLICY).violations if v.fab_band == "pad"
    ]
    (explicit,) = [
        v
        for v in check_physical_copper_gap(pcb, 0.2).violations
        if v.rule_id == "physical_copper_gap"
    ]
    assert finding.items == explicit.items == ("U1.1", "U2.1")
    assert finding.nets == explicit.nets == ("GND", "VCC")
    assert finding.layer == explicit.layer == "F.Cu"
    assert finding.location == explicit.location
    assert finding.closest_locations == explicit.closest_locations
    assert finding.actual_value == pytest.approx(0.14)
    assert finding.required_value == pytest.approx(0.15)
    assert explicit.required_value == pytest.approx(0.2)
    assert finding.same_net is False and explicit.same_net is False
    assert finding.witnesses == explicit.witnesses == ("U1.1", "U2.1")
    assert re.fullmatch(
        r"Physical copper gap 0\.1400mm < 0\.1500mm; closest boundaries \([\d.-]+, [\d.-]+\) "
        r"and \([\d.-]+, [\d.-]+\)",
        finding.message,
    )
