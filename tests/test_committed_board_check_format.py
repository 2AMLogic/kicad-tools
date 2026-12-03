"""Committed manufacturer checks carry current rule definitions and digested layer geometry."""

import json
import re
import subprocess
from pathlib import Path

import pytest

from kicad_tools.validate.fab_dfm_parity import TABLE_VERSION

ROOT = Path(__file__).resolve().parents[1]


def _check_report(report, name="report"):
    if "fab_dfm_parity" in report:
        assert report["fab_dfm_parity"]["table_version"] == TABLE_VERSION, (
            f"{name}: stale fab DFM table"
        )
    for assessment in report.get("mask_copper_assessments", []):
        provenance = assessment.get("geometry_provenance") or {}
        export = provenance.get("export") or {}
        entries = [
            export,
            *(export.get("source_geometries") or {}).values(),
            *(provenance.get("source_objects") or {}).values(),
        ]
        for entry in entries:
            for layer, digest in entry.get("layers_wkt", {}).items():
                assert isinstance(digest, dict), f"{name}: {layer} has raw geometry"
                assert re.fullmatch(r"[0-9a-f]{64}", digest["sha256"]), f"{name}: {layer} SHA-256"
                assert type(digest["bytes"]) is int and digest["bytes"] >= 0, (
                    f"{name}: {layer} bytes"
                )


def test_committed_board_report_formats():
    paths = subprocess.check_output(["git", "ls-files", "-z", "--", "boards/*.json"], cwd=ROOT)
    sections = {"fab_dfm_parity", "mask_copper_assessments"}
    inspected = set()
    for name in paths.decode().split("\0"):
        if not name:
            continue
        report = json.loads((ROOT / name).read_text())
        if isinstance(report, dict):
            _check_report(report, name)
            inspected.update(sections.intersection(report))
    assert inspected == sections, f"no committed reports found for {sections - inspected}"


def test_stale_fab_table_is_rejected():
    with pytest.raises(AssertionError, match="stale fab DFM table"):
        _check_report({"fab_dfm_parity": {"table_version": "old"}})


@pytest.mark.parametrize("location", ["export", "source_geometries", "source_objects"])
@pytest.mark.parametrize("has_parity", [True, False], ids=["with-parity", "without-parity"])
def test_raw_nested_layer_geometry_is_rejected(location, has_parity):
    entry = {"layers_wkt": {"F.Cu": "POLYGON EMPTY"}}
    if location == "export":
        provenance = {"export": entry}
    elif location == "source_geometries":
        provenance = {"export": {"source_geometries": {"source": entry}}}
    else:
        provenance = {"source_objects": {"pad": entry}}
    report = {"mask_copper_assessments": [{"geometry_provenance": provenance}]}
    if has_parity:
        report["fab_dfm_parity"] = {"table_version": TABLE_VERSION}
    with pytest.raises(AssertionError, match="raw geometry"):
        _check_report(report)
