"""``scripts/boards/regenerate_boards_03_04_6076.py`` remap is pure and idempotent (Issue #6076),
and the Board 03 producer publishes current native reports (Issue #11030)."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "boards" / "regenerate_boards_03_04_6076.py"
BOARD04 = REPO / "boards" / "04-stm32-devboard" / "output"
BOARD03_OUT = REPO / "boards" / "03-usb-joystick" / "output"
UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


@pytest.fixture(scope="module")
def mod():
    spec = importlib.util.spec_from_file_location("regenerate_boards_03_04", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_committed_board04_remap_is_identity(mod, tmp_path):
    """Re-running on the regenerated board changes no byte (the map is the identity)."""
    unrouted = BOARD04 / "stm32_devboard.kicad_pcb"
    routed = tmp_path / "routed.kicad_pcb"
    shutil.copy2(BOARD04 / "stm32_devboard_routed.kicad_pcb", routed)
    stats = mod.remap_routed(unrouted, unrouted, routed)
    assert stats["changed"] == 0
    assert routed.read_bytes() == (BOARD04 / "stm32_devboard_routed.kicad_pcb").read_bytes()


def test_remap_changes_only_uuid_strings(mod, tmp_path):
    """Scrambling the generator UUIDs and remapping back touches nothing else."""
    unrouted = BOARD04 / "stm32_devboard.kicad_pcb"
    # A stand-in "old" generator build: same board, every UUID different.
    old = tmp_path / "old.kicad_pcb"
    old.write_text(
        UUID.sub(
            lambda m: ("e" if m.group(0)[0] != "e" else "f") + m.group(0)[1:], unrouted.read_text()
        )
    )
    routed = tmp_path / "routed.kicad_pcb"
    original = (BOARD04 / "stm32_devboard_routed.kicad_pcb").read_text()
    routed.write_text(original)
    mod.remap_routed(old, unrouted, routed)
    out = routed.read_text()
    assert UUID.sub("U", out) == UUID.sub("U", original)


def _args(mod, **kw):
    import argparse

    defaults = {
        "known_issue": [],
        "resolve_known_issue": [],
        "ack_warnings": [],
        "ack_trace_quality": [],
    }
    return argparse.Namespace(**{**defaults, **kw})


def test_receipt_argv_forwards_acks(mod):
    """Issue #9143: ack flags compose into the kct readiness argv."""
    argv = mod.receipt_argv(
        _args(
            mod,
            ack_warnings=["silk_hole_overlap"],
            ack_trace_quality=["redundant_copper_duplicate=reviewed"],
        )
    )
    assert argv == (
        "--ack-warnings",
        "silk_hole_overlap",
        "--ack-trace-quality",
        "redundant_copper_duplicate=reviewed",
    )


def test_receipt_argv_joins_multiple_ack_rules_into_one_flag(mod):
    """kct readiness splits ONE comma-separated --ack-warnings value; never a bare repeat."""
    argv = mod.receipt_argv(_args(mod, ack_warnings=["a", "b"]))
    assert argv == ("--ack-warnings", "a,b")


def test_receipt_argv_empty_and_known_issue_pairs(mod):
    argv = mod.receipt_argv(_args(mod))
    assert argv == ()
    argv = mod.receipt_argv(
        _args(mod, known_issue=["6269:J1 silk:advisory"], resolve_known_issue=["7"])
    )
    assert argv == (
        "--known-issue",
        "6269:J1 silk:advisory",
        "--resolve-known-issue",
        "7",
    )


# --------------------------------------------------------------------------- Issue #11030
#: The public native reports at the top of board 03's ``output/manufacturing/``.
PUBLIC_REPORTS = ("native-drc.json", "native-refilled-drc.json", "native-erc.json")
PINNED = "10.0.6"
CHECK_REPORT = {
    "summary": {"errors": 0, "warnings": 2},
    "meta_checks": {"manifest": {"status": "PASSED"}},
}


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _drc(
    source="usb_joystick_routed.kicad_pcb",
    version=PINNED,
    date="2026-11-30T09:00:00",
    violations=(),
    unconnected=(),
):
    return {
        "$schema": "https://schemas.kicad.org/drc.v1.json",
        "coordinate_units": "mm",
        "date": date,
        "ignored_checks": [],
        "included_severities": ["error", "warning", "exclusion"],
        "kicad_version": version,
        "schematic_parity": [],
        "source": source,
        "unconnected_items": list(unconnected),
        "violations": list(violations),
    }


def _erc(
    source="usb_joystick.kicad_sch", version=PINNED, date="2026-11-30T09:00:00", violations=()
):
    return {
        "$schema": "https://schemas.kicad.org/erc.v1.json",
        "coordinate_units": "mm",
        "date": date,
        "ignored_checks": [],
        "included_severities": ["error", "warning", "exclusion"],
        "kicad_version": version,
        "sheets": [
            {
                "path": "/",
                "uuid_path": "/5e99d4e6-1717-5ef3-9d21-4aa660fd2263",
                "violations": list(violations),
            }
        ],
        "source": source,
    }


def _bytes(report: dict) -> bytes:
    return json.dumps(report, indent=4, ensure_ascii=False).encode() + b"\n"


def _fresh_reports(date="2026-11-30T09:00:00") -> dict[str, bytes]:
    return {
        "native-drc.json": _bytes(_drc(date=date)),
        "native-refilled-drc.json": _bytes(_drc(date=date.replace("00:00", "00:03"))),
        "native-erc.json": _bytes(_erc(date=date)),
    }


#: What a previous producer left behind: KiCad 10.0.5 reports from September.
def _stale_reports() -> dict[str, bytes]:
    return {
        "native-drc.json": _bytes(_drc(version="10.0.5", date="2026-09-15T04:25:18")),
        "native-refilled-drc.json": _bytes(_drc(version="10.0.5", date="2026-09-15T04:25:21")),
        "native-erc.json": _bytes(_erc(version="10.0.5", date="2026-09-15T04:23:22")),
    }


def _populated_board(mod, root: Path, reports: dict[str, bytes]) -> Path:
    """Board 03 as a complete producer run leaves it, ``reports`` already published."""
    board = root / "03-usb-joystick"
    out, mfg = board / "output", board / "output/manufacturing"
    (mfg / "design-source").mkdir(parents=True)
    (out / "usb_joystick_routed.kicad_pcb").write_bytes(b"(kicad_pcb (run 2))\n")
    (out / "usb_joystick.kicad_sch").write_bytes(b"(kicad_sch (generator kct))\n")
    (mfg / "README.txt").write_text("fabrication and assembly package\n")
    (mfg / "kicad_project.zip").write_bytes(b"PK\x03\x04 editable project")
    (mfg / "check-report.json").write_text(json.dumps(CHECK_REPORT, indent=2) + "\n")
    (board / "README.md").write_text("Board 03.\n")
    (board / "generate_design.py").write_text("# recipe\n")
    # Issue #8900: the recipe imports this module, so the producer archives it.
    (board / "usb_project_rules.py").write_text("# USB project rules\n")
    for name in ("README.md", "generate_design.py", "usb_project_rules.py"):
        (mfg / "design-source" / name).write_bytes((board / name).read_bytes())
    for name, data in reports.items():
        (mfg / name).write_bytes(data)
    (mfg / "manifest.json").write_text(json.dumps({"version": "1.0", "files": {}}) + "\n")
    mod.refresh_tools.refresh_manifest_files(mfg)
    mod.refresh_tools.write_deterministic_zip(
        out / "manufacturing.zip",
        {
            p.relative_to(mfg).as_posix(): p.read_bytes()
            for p in sorted(mfg.rglob("*"))
            if p.is_file()
        },
    )
    return board


def _install_fake_kicad(mod, monkeypatch, reports: dict[str, bytes], *, drc_ok=True, erc_ok=True):
    """Drive ``board03`` end to end without KiCad.

    The recipe regenerates the routed PCB on each pass (so a report computed
    before the final pass is detectable) and re-hashes the manifest exactly as
    ``export_manufacturing_bundle`` does; ``check_manufacturing.py`` rewrites
    its report; the three native checks are recorded and answer ``reports``;
    the readiness receipt (``kct readiness --verify``) is skipped.
    """
    from kicad_tools.cli.readiness_cmd import EngineRun, Engines

    runs = {"recipe": 0, "drc": [], "refill": [], "erc": []}

    def recipe(cmd, **_):
        if Path(cmd[1]).name == "generate_design.py":
            runs["recipe"] += 1
            out = Path(cmd[2])
            (out / "usb_joystick_routed.kicad_pcb").write_bytes(
                f"(kicad_pcb (run {runs['recipe']}))\n".encode()
            )
            mod.refresh_tools.refresh_manifest_files(out / "manufacturing")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def check(cmd, **_):
        Path(cmd[2]).write_text(json.dumps(CHECK_REPORT, indent=2) + "\n")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(mod, "run", recipe)
    monkeypatch.setattr(
        mod, "subprocess", SimpleNamespace(run=check, CompletedProcess=subprocess.CompletedProcess)
    )
    monkeypatch.setattr(mod, "board03_receipt", lambda *a, **k: None)

    def native_drc(pcb: Path, report: Path):
        data = pcb.read_bytes()
        runs["drc"].append((pcb.name, _sha(data)))
        report.parent.mkdir(parents=True, exist_ok=True)
        raw = report.with_name("native-drc-raw.json")
        payload = {"ran": drc_ok, "pcb_sha256": _sha(data)}
        if drc_ok:
            raw.write_bytes(
                reports[
                    "native-refilled-drc.json"
                    if data.endswith(b"refilled\n")
                    else "native-drc.json"
                ]
            )
        else:
            payload["note"] = "kicad-cli produced no native-drc-raw.json"
        report.write_text(json.dumps(payload))
        return EngineRun(drc_ok, "" if drc_ok else payload["note"])

    def refill(pcb: Path):
        runs["refill"].append(pcb.name)
        pcb.write_bytes(pcb.read_bytes() + b"; refilled\n")
        return EngineRun(True)

    def native_erc(schematic: Path, report: Path):
        runs["erc"].append(schematic.name)
        if not erc_ok:
            raise mod.NativeReportUnavailable(
                f"native ERC of {schematic.name} did not run: no report"
            )
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_bytes(reports["native-erc.json"])
        return reports["native-erc.json"]

    monkeypatch.setattr(mod, "native_erc", native_erc)
    engines = Engines(native_drc=native_drc, refill=refill, fill_areas=lambda _pcb: {})
    return engines, runs


def _assert_bundle_binds_loose_files(mfg: Path, archive: Path) -> None:
    """Manifest and outer archive describe exactly the loose bundle files."""
    from kicad_tools.export.manufacturing import verify_manifest

    assert verify_manifest(mfg / "manifest.json") == []
    loose = {p.relative_to(mfg).as_posix(): p.read_bytes() for p in mfg.rglob("*") if p.is_file()}
    with zipfile.ZipFile(archive) as bundle:
        assert set(bundle.namelist()) == set(loose)
        for name, data in loose.items():
            assert bundle.read(name) == data, name


def _snapshot(mfg: Path, archive: Path) -> dict[str, bytes]:
    paths = [mfg / name for name in (*PUBLIC_REPORTS, "manifest.json", "kicad_project.zip")] + [
        archive
    ]
    return {str(p.relative_to(mfg.parent)): p.read_bytes() for p in paths}


def test_committed_board03_bundle_carries_the_public_report_names():
    """``rebuild_archive`` refreshes only archived members: the names must be there."""
    files = json.loads((BOARD03_OUT / "manufacturing" / "manifest.json").read_text())["files"]
    with zipfile.ZipFile(BOARD03_OUT / "manufacturing.zip") as bundle:
        archived = set(bundle.namelist())
    for name in PUBLIC_REPORTS:
        assert name in files, name
        assert name in archived, name


def test_producer_publishes_current_native_reports_over_stale_ones(mod, tmp_path, monkeypatch):
    board = _populated_board(mod, tmp_path, _stale_reports())
    out, mfg = board / "output", board / "output/manufacturing"
    editable = (mfg / "kicad_project.zip").read_bytes()
    monkeypatch.setattr(mod, "BOARDS", tmp_path)
    fresh = _fresh_reports()
    engines, runs = _install_fake_kicad(mod, monkeypatch, fresh)

    mod.board03("base", engines=engines)

    for name in PUBLIC_REPORTS:
        assert (mfg / name).read_bytes() == fresh[name], name
    # The saved DRC and the ERC ran on the files the LAST recipe pass shipped.
    assert runs["recipe"] == 2
    final_pcb = (out / "usb_joystick_routed.kicad_pcb").read_bytes()
    assert final_pcb == b"(kicad_pcb (run 2))\n"
    assert runs["drc"][0] == ("usb_joystick_routed.kicad_pcb", _sha(final_pcb))
    assert runs["erc"] == ["usb_joystick.kicad_sch"]
    # The refilled DRC ran on a copy that carries its own refill, never on the
    # shipped PCB, which the refresh left byte-identical.
    assert runs["refill"] == ["usb_joystick_routed.kicad_pcb"]
    assert runs["drc"][1][0] == "usb_joystick_routed.kicad_pcb"
    assert runs["drc"][1][1] != _sha(final_pcb)
    # Manufacturing findings, the editable project and the plotted bundle
    # travel unchanged, and manifest + archive bind exactly the loose files.
    assert json.loads((mfg / "check-report.json").read_text()) == CHECK_REPORT
    assert (mfg / "kicad_project.zip").read_bytes() == editable
    assert (mfg / "README.txt").read_text() == "fabrication and assembly package\n"
    _assert_bundle_binds_loose_files(mfg, out / "manufacturing.zip")
    for name in PUBLIC_REPORTS:
        assert json.loads((mfg / "manifest.json").read_text())["files"][name]["sha256"] == _sha(
            fresh[name]
        )


def test_producer_replaces_a_same_version_report_from_another_board(mod, tmp_path, monkeypatch):
    """The issue's control: a KiCad 10.0.6 ``probe.kicad_pcb`` report left in the
    package must not survive a complete producer run."""
    finding = {"type": "clearance", "severity": "error", "description": "x", "items": []}
    foreign = _drc(source="probe.kicad_pcb", violations=[finding] * 6, unconnected=[finding])
    board = _populated_board(
        mod, tmp_path, {**_stale_reports(), "native-drc.json": _bytes(foreign)}
    )
    mfg = board / "output" / "manufacturing"
    monkeypatch.setattr(mod, "BOARDS", tmp_path)
    fresh = _fresh_reports()
    engines, _ = _install_fake_kicad(mod, monkeypatch, fresh)

    mod.board03("base", engines=engines)

    published = json.loads((mfg / "native-drc.json").read_text())
    assert published["source"] == "usb_joystick_routed.kicad_pcb"
    assert published["violations"] == [] and published["unconnected_items"] == []
    assert (mfg / "native-drc.json").read_bytes() == fresh["native-drc.json"]
    _assert_bundle_binds_loose_files(mfg, board / "output" / "manufacturing.zip")


def test_repeated_run_on_a_refreshed_output_dir_rewrites_nothing(mod, tmp_path, monkeypatch):
    """A second run whose reports differ only by kicad-cli's run date is a fixed point."""
    board = _populated_board(mod, tmp_path, _stale_reports())
    out, mfg = board / "output", board / "output/manufacturing"
    monkeypatch.setattr(mod, "BOARDS", tmp_path)
    engines, _ = _install_fake_kicad(mod, monkeypatch, _fresh_reports("2026-11-30T09:00:00"))
    mod.board03("base", engines=engines)
    after_first = _snapshot(mfg, out / "manufacturing.zip")
    assert after_first["manufacturing/native-drc.json"] == _fresh_reports()["native-drc.json"]

    engines, _ = _install_fake_kicad(mod, monkeypatch, _fresh_reports("2026-12-01T18:30:00"))
    mod.board03("base", engines=engines)

    assert _snapshot(mfg, out / "manufacturing.zip") == after_first


@pytest.mark.parametrize("failure", ["drc", "erc"])
def test_failed_native_refresh_keeps_the_previous_package_recoverable(
    mod, tmp_path, monkeypatch, failure
):
    board = _populated_board(mod, tmp_path, _stale_reports())
    out, mfg = board / "output", board / "output/manufacturing"
    before = _snapshot(mfg, out / "manufacturing.zip")
    monkeypatch.setattr(mod, "BOARDS", tmp_path)
    engines, _ = _install_fake_kicad(mod, monkeypatch, _fresh_reports(), **{f"{failure}_ok": False})

    with pytest.raises(mod.NativeReportUnavailable, match=f"(?i)native {failure} of"):
        mod.board03("base", engines=engines)

    assert _snapshot(mfg, out / "manufacturing.zip") == before
    _assert_bundle_binds_loose_files(mfg, out / "manufacturing.zip")


@pytest.mark.parametrize(
    "report, match",
    [
        (_drc(source="probe.kicad_pcb"), "probe.kicad_pcb"),
        (_drc(version="10.0.5"), "10.0.5"),
        (
            _drc(
                violations=[
                    {
                        "type": "lib_footprint_issues",
                        "severity": "error",
                        "description": "The current configuration does not include the footprint library 'Joystick'",
                        "items": [],
                    }
                ]
            ),
            "environment",
        ),
        (_erc(source="probe.kicad_sch"), "probe.kicad_sch"),
        (
            _erc(
                violations=[
                    {
                        "type": "footprint_link_issues",
                        "severity": "warning",
                        "description": "The current configuration does not include the footprint library 'Joystick'",
                        "items": [],
                    }
                ]
            ),
            "environment",
        ),
    ],
)
def test_engine_report_that_is_not_a_current_check_of_the_board_is_refused(
    mod, tmp_path, monkeypatch, report, match
):
    name = "native-erc.json" if "sheets" in report else "native-drc.json"
    board = _populated_board(mod, tmp_path, _stale_reports())
    out, mfg = board / "output", board / "output/manufacturing"
    before = _snapshot(mfg, out / "manufacturing.zip")
    monkeypatch.setattr(mod, "BOARDS", tmp_path)
    engines, _ = _install_fake_kicad(mod, monkeypatch, {**_fresh_reports(), name: _bytes(report)})

    with pytest.raises(mod.NativeReportUnavailable, match=match):
        mod.board03("base", engines=engines)

    assert _snapshot(mfg, out / "manufacturing.zip") == before


def test_require_current_report_rejects_malformed_bytes(mod):
    with pytest.raises(mod.NativeReportUnavailable, match="not a kicad-cli JSON report"):
        mod.require_current_report(b"{not json", "usb_joystick.kicad_sch", "native-erc.json")
    with pytest.raises(mod.NativeReportUnavailable, match="not a kicad-cli JSON report"):
        mod.require_current_report(b"[]", "usb_joystick.kicad_sch", "native-erc.json")
    with pytest.raises(mod.NativeReportUnavailable, match="not a kicad-cli JSON report"):
        mod.require_current_report(
            _bytes({**_erc(), "sheets": [{"path": "/"}]}),
            "usb_joystick.kicad_sch",
            "native-erc.json",
        )
    mod.require_current_report(_bytes(_erc()), "usb_joystick.kicad_sch", "native-erc.json")
    mod.require_current_report(_bytes(_drc()), "usb_joystick_routed.kicad_pcb", "native-drc.json")


def test_publish_restores_the_previous_reports_when_a_write_fails(mod, tmp_path, monkeypatch):
    mfg = tmp_path / "manufacturing"
    mfg.mkdir()
    previous = _stale_reports()
    for name, data in previous.items():
        (mfg / name).write_bytes(data)
    real = mod.refresh_tools.settle_report
    writes: list[str] = []

    def flaky(target: Path, fresh: bytes) -> bytes:
        writes.append(target.name)
        if len(writes) == 2:
            raise OSError("disk full")
        return real(target, fresh)

    monkeypatch.setattr(mod.refresh_tools, "settle_report", flaky)
    with pytest.raises(OSError, match="disk full"):
        mod.publish_native_reports(mfg, _fresh_reports())
    assert writes == list(PUBLIC_REPORTS[:2])
    for name in PUBLIC_REPORTS:
        assert (mfg / name).read_bytes() == previous[name], name


def test_publish_reports_what_changed(mod, tmp_path):
    mfg = tmp_path / "manufacturing"
    mfg.mkdir()
    for name, data in _stale_reports().items():
        (mfg / name).write_bytes(data)
    fresh = _fresh_reports()
    assert mod.publish_native_reports(mfg, fresh) == list(PUBLIC_REPORTS)
    assert mod.publish_native_reports(mfg, fresh) == []
    later = _fresh_reports("2026-12-02T00:00:00")
    assert mod.publish_native_reports(mfg, later) == []
    assert (mfg / "native-erc.json").read_bytes() == fresh["native-erc.json"]
