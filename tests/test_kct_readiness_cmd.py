"""``kct readiness`` must earn Ready, never assert it (issue #4977).

The runner orchestrates engines that need KiCad on the host, so these tests
inject a :class:`~kicad_tools.cli.readiness_cmd.Engines` bundle of fakes and
exercise the *orchestration*: gate ordering, verdict composition, the refusal
conditions from ``.claude/commands/kct/tapeout.md``, and the hash binding the
gallery validator re-checks.
"""

from __future__ import annotations

import csv
import hashlib
import json
import subprocess
import sys
import zipfile
from dataclasses import replace
from pathlib import Path

import pytest

from kicad_tools._shapely import has_shapely
from kicad_tools.cli import readiness_cmd
from kicad_tools.cli.board_readiness import read_readiness, readiness_input_hash
from kicad_tools.cli.readiness_cmd import EngineRun, Engines, ReadinessOptions
from tests.creepage.fixtures import board_close_hv_source, board_no_hv_source, board_source

PCB_NAME = "demo_routed.kicad_pcb"
SCH_NAME = "demo.kicad_sch"
PRO_NAME = "demo_routed.kicad_pro"


# ---------------------------------------------------------------------------
# Fixtures: a board tree plus a bundle of fake engines
# ---------------------------------------------------------------------------


def make_board(tmp_path: Path) -> Path:
    """Create a minimal board directory with the canonical sources present."""
    board = tmp_path / "99-demo"
    output = board / "output"
    output.mkdir(parents=True)
    (output / PCB_NAME).write_text("(kicad_pcb original)\n")
    (output / SCH_NAME).write_text("(kicad_sch demo)\n")
    (output / PRO_NAME).write_text('{"board": {}}\n')
    (output / "demo_routed.kicad_dru").write_text("(version 1)\n")
    (board / "project.kct").write_text(
        "kct_version: '1.0'\nproject:\n  name: t\n"
        "requirements:\n  manufacturing:\n    target_fab: jlcpcb\n"
    )
    return board


class FakeEngines:
    """Configurable stand-ins for kct check / kicad-cli / kct export."""

    def __init__(
        self,
        board: Path,
        *,
        check_errors: int = 0,
        meta_overall: str = "PASSED",
        drc_status: str = "PASSED",
        erc_status: str = "PASSED",
        manifest_status: str = "NOT RUN",
        warnings: dict[str, int] | None = None,
        native_ran: bool = True,
        native_errors: int = 0,
        lvs_status: str = "PASSED",
        lvs_bound_pads: int = 24,
        lvs_mismatches: int = 0,
        part_numbers: dict[str, str] | None = None,
        tht_refs: tuple[str, ...] = ("D1",),
        cpl_refs: tuple[str, ...] = ("R1", "U1"),
        refill_ok: bool = True,
        refill_changes_fill: bool = False,
        zip_pcb_stale: bool = False,
        drop_gerbers: bool = False,
        drawings_ok: bool = True,
        coverage: dict | None = None,
        stale_waivers: int = 0,
        lcsc_check: dict | None = None,
        omit_lcsc_check: bool = False,
        stock_check: dict | None = None,
    ) -> None:
        self.board = board
        self.stock_check = stock_check
        self.export_kwargs: dict = {}
        # The bundle preflight's ``bom_lcsc_values`` entry the bom gate reads
        # (issue #7166); ``omit_lcsc_check`` models a manifest without one.
        self.lcsc_check = (
            None
            if omit_lcsc_check
            else lcsc_check
            or {
                "name": "bom_lcsc_values",
                "status": "OK",
                "message": "3 of 3 assigned item(s) verified against parts cache",
            }
        )
        self.coverage = coverage
        self.stale_waivers = stale_waivers
        self.check_errors = check_errors
        self.meta_overall = meta_overall
        self.drc_status = drc_status
        self.erc_status = erc_status
        self.manifest_status = manifest_status
        self.warnings = warnings or {}
        self.native_ran = native_ran
        self.native_errors = native_errors
        self.lvs_status = lvs_status
        self.lvs_bound_pads = lvs_bound_pads
        self.lvs_mismatches = lvs_mismatches
        self.part_numbers = (
            part_numbers
            if part_numbers is not None
            else {"R1": "C17630", "U1": "C8734", "D1": "C87271"}
        )
        self.tht_refs = set(tht_refs)
        self.cpl_refs = cpl_refs
        self.refill_ok = refill_ok
        self.refill_changes_fill = refill_changes_fill
        self.zip_pcb_stale = zip_pcb_stale
        self.drop_gerbers = drop_gerbers
        self.drawings_ok = drawings_ok
        self.calls: list[str] = []
        self.pcb_bytes_at_export: bytes | None = None

    # -- engine implementations -------------------------------------------

    def refill(self, pcb: Path) -> EngineRun:
        self.calls.append("refill")
        if not self.refill_ok:
            return EngineRun(ok=False, detail="kicad-cli not found on PATH")
        pcb.write_text("(kicad_pcb refilled)\n")
        return EngineRun(ok=True)

    def fill_areas(self, pcb: Path) -> dict[str, float]:
        if self.refill_changes_fill and "refilled" not in pcb.read_text():
            return {"F.Cu": 100.0, "B.Cu": 100.0}
        if self.refill_changes_fill:
            # The staged refill measures one area; the saved board another.
            self.refill_changes_fill = False
            return {"F.Cu": 100.0, "B.Cu": 100.0}
        return {"F.Cu": 100.0, "B.Cu": 100.0}

    def kct_check(self, pcb: Path, mfr: str, report_path: Path, extra) -> EngineRun:
        self.calls.append("kct_check")
        violations = [
            {"rule_id": rule, "key": rule, "severity": "warning", "message": rule}
            for rule, count in self.warnings.items()
            for _ in range(count)
        ]
        violations.extend(
            {"rule_id": "clearance", "severity": "error", "message": "too close"}
            for _ in range(self.check_errors)
        )
        lvs: dict = {
            "status": self.lvs_status,
            "detail": "layout vs schematic",
            "clean": self.lvs_mismatches == 0 and self.lvs_status == "PASSED",
            "mismatches": [],
            "copper_mismatches": [{"ref": "R1"} for _ in range(self.lvs_mismatches)],
            "copper_bound_pad_count": self.lvs_bound_pads,
            "copper_vacuous": self.lvs_bound_pads == 0,
        }
        report_path.parent.mkdir(parents=True, exist_ok=True)
        extra_top: dict = {}
        if self.coverage is not None:
            extra_top["coverage"] = self.coverage
        report_path.write_text(
            json.dumps(
                {
                    **extra_top,
                    "file": str(pcb),
                    "manufacturer": mfr,
                    "summary": {
                        "errors": self.check_errors,
                        "warnings": sum(self.warnings.values()),
                        "passed": self.check_errors == 0,
                        "stale_waivers": self.stale_waivers,
                    },
                    "violations": violations,
                    "meta_checks": {
                        "drc": {"status": self.drc_status, "detail": "ok"},
                        "erc": {"status": self.erc_status, "detail": "ok"},
                        "lvs": lvs,
                        "manifest": {"status": self.manifest_status, "detail": "no bundle yet"},
                        "overall": self.meta_overall,
                        "schematic_missing": False,
                    },
                },
                indent=2,
            )
        )
        return EngineRun(ok=True)

    def native_drc(self, pcb: Path, report_path: Path) -> EngineRun:
        self.calls.append("native_drc")
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(
            json.dumps(
                {
                    "ran": self.native_ran,
                    "error_count": self.native_errors if self.native_ran else None,
                    "by_type": {"shorting_items": self.native_errors} if self.native_errors else {},
                    "all_by_type": {},
                    "reason": "ok" if self.native_ran else "kicad_cli_absent",
                    "note": None
                    if self.native_ran
                    else "kicad-cli not found; geometric DRC skipped",
                },
                indent=2,
            )
        )
        if not self.native_ran:
            return EngineRun(ok=False, detail="kicad-cli not found; geometric DRC skipped")
        return EngineRun(ok=True)

    def export(
        self,
        pcb: Path,
        mfr: str,
        output_dir: Path,
        assembly: bool,
        merge_lcsc_from: Path | None = None,
        quantity: int | None = None,
        inventory_covered: frozenset[str] | None = None,
        schematic: Path | None = None,
        project_root: Path | None = None,
        net_class_map: Path | None = None,
    ) -> EngineRun:
        self.calls.append("export")
        self.export_kwargs = {"quantity": quantity, "inventory_covered": inventory_covered}
        self.export_schematic = schematic
        self.merge_lcsc_from = merge_lcsc_from
        self.pcb_bytes_at_export = pcb.read_bytes()
        output_dir.mkdir(parents=True, exist_ok=True)
        (output_dir / "report.md").write_text("# report\n")
        if not self.drop_gerbers:
            gerbers = output_dir / "gerbers"
            gerbers.mkdir(exist_ok=True)
            with zipfile.ZipFile(gerbers / "gerbers.zip", "w") as zf:
                zf.writestr("demo-F_Cu.gbr", "G04*\n")
                zf.writestr("demo.drl", "M48\n")

        if assembly:
            with (output_dir / f"bom_{mfr}.csv").open("w", newline="") as handle:
                writer = csv.writer(handle)
                writer.writerow(["Comment", "Designator", "Footprint", "LCSC Part #"])
                seed: dict[str, str] = {}
                if merge_lcsc_from is not None:
                    with merge_lcsc_from.open(newline="") as seed_handle:
                        seed = {
                            r["Designator"]: r["LCSC Part #"] for r in csv.DictReader(seed_handle)
                        }
                for ref, part in self.part_numbers.items():
                    writer.writerow([ref, ref, "Package", part or seed.get(ref, "")])
            with (output_dir / f"cpl_{mfr}.csv").open("w", newline="") as handle:
                writer = csv.writer(handle)
                writer.writerow(
                    ["Designator", "Val", "Package", "Mid X", "Mid Y", "Rotation", "Layer"]
                )
                for ref in self.cpl_refs:
                    writer.writerow([ref, "1k", "Package", "1mm", "1mm", "0.0", "Top"])

        zip_pcb = b"(kicad_pcb stale)\n" if self.zip_pcb_stale else pcb.read_bytes()
        with zipfile.ZipFile(output_dir / "kicad_project.zip", "w") as zf:
            zf.writestr(pcb.name, zip_pcb)
            for source in readiness_cmd._project_dependencies(pcb, Path(pcb.anchor)):
                if not source.is_relative_to(pcb.parent):
                    continue
                zf.write(source, source.relative_to(pcb.parent).as_posix())
        manifest: dict = {"version": "1.0", "manufacturer": mfr, "files": {}}
        if self.lcsc_check is not None:
            manifest["preflight"] = [self.lcsc_check]
            if self.stock_check is not None:
                manifest["preflight"].append(self.stock_check)
        (output_dir / "manifest.json").write_text(json.dumps(manifest, indent=2))
        return EngineRun(ok=True)

    def schematic_pdf(self, schematic: Path, output: Path) -> EngineRun:
        self.calls.append("schematic_pdf")
        if not self.drawings_ok:
            return EngineRun(ok=False, detail="kicad-cli not found on PATH")
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(b"%PDF-1.4 schematic\n")
        return EngineRun(ok=True)

    def assembly_pdf(self, pcb: Path, layers, output: Path) -> EngineRun:
        self.calls.append(f"assembly_pdf:{output.name}")
        if not self.drawings_ok:
            return EngineRun(ok=False, detail="kicad-cli not found on PATH")
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(b"%PDF-1.4 assembly\n")
        return EngineRun(ok=True)

    def through_hole_refs(self, pcb: Path) -> set[str]:
        return set(self.tht_refs)

    def net_metrics(self, pcb: Path) -> dict:
        return {"nets_routed_pct": 100.0}

    def kicad_cli_version(self) -> str | None:
        return "kicad-cli 9.0.1"

    # -- adapter -----------------------------------------------------------

    def bundle(self) -> Engines:
        return Engines(
            kct_check=self.kct_check,
            native_drc=self.native_drc,
            export=self.export,
            refill=self.refill,
            schematic_pdf=self.schematic_pdf,
            assembly_pdf=self.assembly_pdf,
            fill_areas=self.fill_areas,
            through_hole_refs=self.through_hole_refs,
            net_metrics=self.net_metrics,
            kicad_cli_version=self.kicad_cli_version,
        )


def run(board: Path, fake: FakeEngines, *extra: str) -> tuple[int, dict]:
    """Invoke the command and return ``(exit_code, report)``."""
    code = readiness_cmd.main(
        [str(board), "--mfr", "jlcpcb", "--generate", *extra], engines=fake.bundle()
    )
    report_path = (
        board / "output" / ("readiness-attempt/readiness.json" if code else "readiness.json")
    )
    report = json.loads(report_path.read_text()) if report_path.is_file() else {}
    return code, report


@pytest.mark.parametrize("map_in_board", [True, False], ids=["board", "project-root"])
def test_generation_checks_the_staged_explicit_net_class_map(tmp_path, map_in_board):
    board = make_board(tmp_path)
    root = board if map_in_board else tmp_path
    relative = Path("rule-inputs/approved-current.json")
    selected = root / relative
    selected.parent.mkdir()
    selected.write_text('{"LED_ANODE": {"name": "Digital", "target_ampacity": 30}}')
    (board / "output/net_class_map.json").write_text("{}")
    checked_maps = []

    class MapEngines(FakeEngines):
        def kct_check(self, pcb, mfr, report_path, extra):
            if "--net-class-map" in extra:
                path = Path(extra[extra.index("--net-class-map") + 1])
                staged_sch = Path(extra[extra.index("--schematic") + 1])
                staged_board = staged_sch.parent.parent
                staged_root = staged_board if map_in_board else staged_board.parent
                checked_maps.append((path, staged_root / relative, path.read_bytes()))
            return super().kct_check(pcb, mfr, report_path, extra)

    code, report = run(
        board,
        MapEngines(board, drc_status="FAILED"),
        "--project-root",
        str(root),
        "--net-class-map",
        str(selected),
    )

    assert code == 1
    assert check_status(report, "kct_check") == "failed"
    # The candidate and both cleanup comparisons use the same staged rules.
    assert len(checked_maps) == 3
    for path, expected, content in checked_maps:
        assert path == expected
        assert path != selected
        assert content == selected.read_bytes()
    detail = next(check["detail"] for check in report["checks"] if check["name"] == "kct_check")
    assert "--net-class-map rule-inputs/approved-current.json" in detail
    assert str(checked_maps[0][0]) not in detail


@pytest.mark.parametrize("has_sibling", [True, False])
def test_generation_leaves_implicit_net_class_map_discovery_to_checker(tmp_path, has_sibling):
    from kicad_tools.cli.check_cmd import _discover_net_class_map_sidecar

    board = make_board(tmp_path)
    if has_sibling:
        (board / "output/net_class_map.json").write_text("{}")

    class MapEngines(FakeEngines):
        def kct_check(self, pcb, mfr, report_path, extra):
            assert "--net-class-map" not in extra
            expected = pcb.parent / "net_class_map.json" if has_sibling else None
            assert _discover_net_class_map_sidecar(pcb) == expected
            return super().kct_check(pcb, mfr, report_path, extra)

    code, report = run(board, MapEngines(board))
    assert code == 0, report
    assert check_status(report, "kct_check") == "passed"


@pytest.mark.parametrize("file_key", ["Sheetfile", "Sheet file"])
def test_child_sheet_is_hashed_and_its_edit_stales_the_receipt(tmp_path, file_key):
    """Issue #10107: a sub-sheet edit must not leave the release marked ready.

    The KiCad 6 spelling of the file property counts too (Issue #12162).
    """
    board = make_board(tmp_path)
    child = board / "output" / "child.kicad_sch"
    child.write_text("(kicad_sch child)\n")
    (board / "output" / SCH_NAME).write_text(
        f'(kicad_sch (sheet (property "{file_key}" "child.kicad_sch")))\n'
    )
    fake = FakeEngines(board)
    code, report = run(board, fake)
    assert code == 0
    assert "output/child.kicad_sch" in report["inputs"]
    assert fake.export_schematic is not None
    assert fake.export_schematic.name == SCH_NAME
    assert read_readiness(board)["status"] == "ready"

    child.write_text("(kicad_sch child edited)\n")
    assert read_readiness(board)["status"] == "unverified"

    # An older receipt that never listed the child is refused, not trusted.
    receipt = board / "output" / "readiness.json"
    data = json.loads(receipt.read_text())
    data["inputs"].pop("output/child.kicad_sch")
    receipt.write_text(json.dumps(data))
    result = read_readiness(board)
    assert result["status"] == "unverified"
    assert "output/child.kicad_sch" in result["blockers"][0]

    # Deleting the unrecorded child does not make that receipt complete.
    child.unlink()
    result = read_readiness(board)
    assert result["status"] == "unverified"
    assert "child.kicad_sch" in result["blockers"][0]


def test_receipt_with_an_out_of_project_sheet_is_not_ready(tmp_path):
    """Issue #12162: an older receipt never recorded the sheet it could not reach."""
    board = make_board(tmp_path)
    root = board / "output" / SCH_NAME
    code, _ = run(board, FakeEngines(board))
    assert code == 0
    assert read_readiness(board)["status"] == "ready"

    (tmp_path / "shared.kicad_sch").write_text("(kicad_sch shared)\n")
    root.write_text('(kicad_sch (sheet (property "Sheet file" "../../shared.kicad_sch")))\n')
    receipt = board / "output" / "readiness.json"
    data = json.loads(receipt.read_text())
    data["inputs"][f"output/{SCH_NAME}"] = hashlib.sha256(root.read_bytes()).hexdigest()
    receipt.write_text(json.dumps(data))
    result = read_readiness(board)
    assert result["status"] == "unverified"
    assert "shared.kicad_sch" in result["blockers"][0]


def check_status(report: dict, name: str) -> str | None:
    for check in report.get("checks", []):
        if check["name"] == name:
            return check["status"]
    return None


# ---------------------------------------------------------------------------
# Happy paths
# ---------------------------------------------------------------------------


def test_clean_assembly_board_is_ready_and_round_trips(tmp_path):
    board = make_board(tmp_path)
    fake = FakeEngines(board, tht_refs=("D1",), cpl_refs=("R1", "U1"))

    code, report = run(board, fake)

    assert code == 0
    assert report["status"] == "ready"
    assert report["blockers"] == []
    assert report["mode"] == "assembly"
    readme = (board / "output" / "manufacturing" / "README.txt").read_text()
    assert "JLCPCB placement preview" in readme
    # The four checks read_readiness() demands by name are all present + passed.
    for name in ("kct_check", "native_drc", "artifacts", "bom"):
        assert check_status(report, name) == "passed", name
    # The consumer-side validator accepts what the producer wrote.
    assert read_readiness(board)["status"] == "ready"


def test_pcb_only_mode_makes_no_assembly_claim(tmp_path):
    board = make_board(tmp_path)
    fake = FakeEngines(board)

    code, report = run(board, fake, "--pcb-only")

    assert code == 0
    assert report["mode"] == "pcb_only"
    assert report["status"] == "ready"
    bom = next(c for c in report["checks"] if c["name"] == "bom")
    assert "assembly not included" in bom["detail"]
    # No BOM/CPL were produced, and none were demanded.
    assert not list((board / "output" / "manufacturing").glob("bom*.csv"))
    readme = (board / "output" / "manufacturing" / "README.txt").read_text()
    assert "JLCPCB placement preview" not in readme
    assert read_readiness(board)["status"] == "ready"


def test_report_hashes_sources_rules_and_delivered_files(tmp_path):
    board = make_board(tmp_path)
    fake = FakeEngines(board)

    _, report = run(board, fake)

    inputs = report["inputs"]
    for required in (
        f"output/{PCB_NAME}",
        f"output/{SCH_NAME}",
        f"output/{PRO_NAME}",
        "output/demo_routed.kicad_dru",
        "output/manufacturing/manifest.json",
        "output/manufacturing/kicad_project.zip",
        "output/manufacturing/README.txt",
        "output/readiness/kct-check.json",
        "output/readiness/native-drc.json",
        "output/manufacturing.zip",
        "project.kct",
    ):
        assert required in inputs, required
        # The manufacturing manifest is hashed in canonical form (#8580).
        digest = readiness_input_hash(required, (board / required).read_bytes())
        assert inputs[required] == digest, required
    # The report never hashes itself.
    assert "output/readiness.json" not in inputs


def test_report_sources_never_stamps_a_leftover_native_report(tmp_path):
    """Issue #7277: a native-drc-raw.json from an earlier run is not 'produced'.

    ``report_sources`` vouches that each listed report was computed from the
    current PCB.  A raw report this run's engine did not write (here: left by
    a previous run, and the fake engine writes only native-drc.json) must be
    cleared, not stamped with the current PCB hash.
    """
    board = make_board(tmp_path)
    evidence = board / "output" / "readiness"
    evidence.mkdir(parents=True)
    (evidence / "native-drc-raw.json").write_text('{"violations": [], "stale": true}\n')
    fake = FakeEngines(board)

    code, report = run(board, fake)

    assert code == 0, report.get("blockers")
    pcb_sha = hashlib.sha256((board / "output" / PCB_NAME).read_bytes()).hexdigest()
    assert report["report_sources"] == {"output/readiness/native-drc.json": pcb_sha}
    assert "output/readiness/native-drc-raw.json" not in report["inputs"]
    assert not (evidence / "native-drc-raw.json").exists()


def test_full_archive_lives_outside_the_checksummed_directory(tmp_path):
    board = make_board(tmp_path)
    fake = FakeEngines(board)

    run(board, fake)

    archive = board / "output" / "manufacturing.zip"
    manifest = json.loads((board / "output" / "manufacturing" / "manifest.json").read_text())
    assert archive.is_file()
    # Placing it inside the bundle would make the manifest hash itself.
    assert "manufacturing.zip" not in manifest["files"]
    with zipfile.ZipFile(archive) as zf:
        assert "manufacturing/manifest.json" in zf.namelist()


def test_manifest_covers_every_bundle_file_including_late_drawings(tmp_path):
    board = make_board(tmp_path)
    fake = FakeEngines(board)

    run(board, fake)

    bundle = board / "output" / "manufacturing"
    manifest = json.loads((bundle / "manifest.json").read_text())
    on_disk = {
        p.relative_to(bundle).as_posix()
        for p in bundle.rglob("*")
        if p.is_file() and p.name != "manifest.json"
    }
    assert on_disk == set(manifest["files"])
    # The drawings and README written after `kct export` are checksummed too.
    assert "schematic.pdf" in manifest["files"]
    assert "assembly-front.pdf" in manifest["files"]
    assert "README.txt" in manifest["files"]
    assert manifest["warning_counts_by_rule"] == {}


@pytest.mark.parametrize(
    "flags",
    [(), ("--skip-fiducials",), ("--skip-board-info",), ("--skip-fiducials", "--skip-board-info")],
)
def test_manifest_and_archive_record_assembly_prep(tmp_path, flags):
    board = make_board(tmp_path)
    pcb = board_no_hv_source().replace(
        '(paper "A4")', '(paper "A4") (title_block (title "Demo") (rev "A") (date "2026-11-21"))'
    )
    (board / "output" / PCB_NAME).write_text(pcb)
    code, report = run(board, FakeEngines(board), "--pcb-only", *flags)

    assert code == 0, report.get("blockers")
    expected = {
        "fiducials": "skipped (--skip-fiducials)" if "--skip-fiducials" in flags else "applied",
        "board_info": "skipped (--skip-board-info)" if "--skip-board-info" in flags else "applied",
    }
    assert report["metrics"]["assembly_prep"] == expected
    bundle = board / "output" / "manufacturing"
    manifest = json.loads((bundle / "manifest.json").read_text())
    assert manifest["assembly_prep"] == expected
    readme = (bundle / "README.txt").read_bytes()
    assert hashlib.sha256(readme).hexdigest() == manifest["files"]["README.txt"]["sha256"]
    for operation, outcome in expected.items():
        assert f"  {operation}: {outcome}" in readme.decode().splitlines()
    with zipfile.ZipFile(board / "output" / "manufacturing.zip") as archive:
        assert json.loads(archive.read("manufacturing/manifest.json")) == manifest


def test_waivers_sidecar_is_hash_bound_in_report_inputs(tmp_path):
    board = make_board(tmp_path)
    sidecar = board / "output" / "demo_routed.kct-waivers.json"
    sidecar.write_text(json.dumps({"version": 1, "waivers": []}))

    code, report = run(board, FakeEngines(board))

    assert code == 0
    assert (
        report["inputs"]["output/demo_routed.kct-waivers.json"]
        == hashlib.sha256(sidecar.read_bytes()).hexdigest()
    )


def test_shared_waivers_sidecar_spelling_is_hash_bound_in_report_inputs(tmp_path):
    board = make_board(tmp_path)
    sidecar = board / "output" / ".kct_waivers.json"
    sidecar.write_text(json.dumps({"version": 1, "waivers": []}))

    code, report = run(board, FakeEngines(board))

    assert code == 0
    assert (
        report["inputs"]["output/.kct_waivers.json"]
        == hashlib.sha256(sidecar.read_bytes()).hexdigest()
    )


def test_waivers_sidecar_for_a_different_pcb_name_is_not_bound(tmp_path):
    board = make_board(tmp_path)
    (board / "output" / "demo.kct-waivers.json").write_text(
        json.dumps({"version": 1, "waivers": []})
    )

    code, report = run(board, FakeEngines(board))

    assert code == 0
    assert not any(k.endswith("kct-waivers.json") for k in report["inputs"])


# ---------------------------------------------------------------------------
# Ordering: refill+save happens before BOTH the native check and the export
# ---------------------------------------------------------------------------


def test_export_reads_the_refilled_and_saved_canonical_pcb(tmp_path):
    board = make_board(tmp_path)
    fake = FakeEngines(board)

    run(board, fake)

    # The refill was committed to the canonical source ...
    assert (board / "output" / PCB_NAME).read_text() == "(kicad_pcb refilled)\n"
    # ... before the native cross-gate and before the export read it.
    assert fake.calls.index("refill") < fake.calls.index("native_drc")
    assert fake.calls.index("refill") < fake.calls.index("export")
    assert fake.pcb_bytes_at_export == b"(kicad_pcb refilled)\n"


def test_saved_fill_divergence_blocks_sign_off(tmp_path):
    board = make_board(tmp_path)
    fake = FakeEngines(board)
    saved_areas = iter([{"F.Cu": 100.0}, {"F.Cu": 91.25}])
    fake.fill_areas = lambda pcb: next(saved_areas)  # type: ignore[method-assign]

    code, report = run(board, fake)

    assert code != 0
    assert report["status"] == "blocked"
    assert check_status(report, "zone_fill") == "failed"
    assert any("diverges" in blocker for blocker in report["blockers"])
    evidence = json.loads(
        (board / "output" / "readiness-attempt" / "fill-consistency.json").read_text()
    )
    assert evidence["deltas_mm2"]["F.Cu"] == pytest.approx(8.75)


def test_source_zip_provenance_is_verified_not_just_manifest_integrity(tmp_path):
    board = make_board(tmp_path)
    fake = FakeEngines(board, zip_pcb_stale=True)

    code, report = run(board, fake)

    assert code != 0
    assert report["status"] == "blocked"
    assert check_status(report, "artifacts") == "failed"
    assert any("kicad_project.zip differs" in blocker for blocker in report["blockers"])


# ---------------------------------------------------------------------------
# Refusal conditions
# ---------------------------------------------------------------------------


def test_missing_native_checker_is_unverified_not_a_pass(tmp_path):
    board = make_board(tmp_path)
    fake = FakeEngines(board, native_ran=False)

    code, report = run(board, fake)

    assert code != 0
    assert report["status"] == "unverified"
    assert check_status(report, "native_drc") == "not_run"
    assert any("hard blocker" in blocker for blocker in report["blockers"])
    # An unverified report must not claim current metrics.
    assert "metrics" not in report
    assert read_readiness(board)["status"] == "unverified"


def test_native_drc_findings_block_even_though_kicad_cli_exits_zero(tmp_path):
    board = make_board(tmp_path)
    fake = FakeEngines(board, native_errors=13)

    code, report = run(board, fake)

    assert code != 0
    assert report["status"] == "blocked"
    assert check_status(report, "native_drc") == "failed"
    assert any("13 error-level" in blocker for blocker in report["blockers"])
    # The DRC aggregate is the max of the two engines, never their sum.
    assert report["metrics"]["drc_violations"] == 13


def test_missing_refill_engine_blocks_and_leaves_sources_untouched(tmp_path):
    board = make_board(tmp_path)
    original = (board / "output" / PCB_NAME).read_bytes()
    fake = FakeEngines(board, refill_ok=False)

    code, report = run(board, fake)

    assert code != 0
    assert check_status(report, "zone_fill") == "not_run"
    # A failed refill must never half-write the canonical source.
    assert (board / "output" / PCB_NAME).read_bytes() == original


def test_vacuous_lvs_is_not_evidence(tmp_path):
    board = make_board(tmp_path)
    fake = FakeEngines(board, lvs_bound_pads=0)

    code, report = run(board, fake)

    assert code != 0
    assert check_status(report, "lvs") == "not_run"
    assert any("vacuous" in blocker for blocker in report["blockers"])


def test_lvs_mismatches_block(tmp_path):
    board = make_board(tmp_path)
    fake = FakeEngines(board, lvs_mismatches=2)

    code, report = run(board, fake)

    assert code != 0
    assert report["status"] == "blocked"
    assert check_status(report, "lvs") == "failed"
    assert report["metrics"]["lvs_mismatches"] == 2
    assert report["metrics"]["lvs_clean"] is False


def test_unacknowledged_assembly_affecting_warnings_refuse(tmp_path):
    board = make_board(tmp_path)
    fake = FakeEngines(board, warnings={"silk_over_copper": 31, "trace_width_advisory": 4})

    code, report = run(board, fake)

    assert code != 0
    assert check_status(report, "warning_review") == "failed"
    assert any("silk_over_copper=31" in blocker for blocker in report["blockers"])


def test_acknowledged_warnings_pass_and_become_accepted_risk_lines(tmp_path):
    board = make_board(tmp_path)
    fake = FakeEngines(board, warnings={"silk_over_copper": 31, "trace_width_advisory": 4})

    code, report = run(board, fake, "--ack-warnings", "silk_over_copper")

    assert code == 0
    assert check_status(report, "warning_review") == "passed"
    readme = (board / "output" / "manufacturing" / "README.txt").read_text()
    assert "ACCEPTED RISK: silk_over_copper (31 warning(s))" in readme
    # Per-rule counts, never an aggregate, are what a later re-verification diffs.
    manifest = json.loads((board / "output" / "manufacturing" / "manifest.json").read_text())
    assert manifest["warning_counts_by_rule"] == {
        "silk_over_copper": 31,
        "trace_width_advisory": 4,
    }


def test_tht_smd_spacing_warning_requires_ack_in_assembly_mode(tmp_path):
    """Issue #10172: warning-band tht_smd_spacing blocks assembly sign-off until acknowledged."""
    board = make_board(tmp_path)
    fake = FakeEngines(board, warnings={"tht_smd_spacing": 1})

    # No acknowledgement -> warning_review fails.
    code, report = run(board, fake, "--assembly")
    assert code != 0
    assert check_status(report, "warning_review") == "failed"
    assert any("tht_smd_spacing=1" in blocker for blocker in report["blockers"])

    # Unrelated acknowledgement -> warning_review still fails.
    fake_unrelated = FakeEngines(board, warnings={"tht_smd_spacing": 1})
    code, report = run(board, fake_unrelated, "--assembly", "--ack-warnings", "silk_over_copper")
    assert code != 0
    assert check_status(report, "warning_review") == "failed"
    assert any("tht_smd_spacing=1" in blocker for blocker in report["blockers"])

    # Matching acknowledgement -> warning_review passes and records accepted risk.
    fake_acked = FakeEngines(board, warnings={"tht_smd_spacing": 1})
    code, report = run(board, fake_acked, "--assembly", "--ack-warnings", "tht_smd_spacing")
    assert code == 0
    assert check_status(report, "warning_review") == "passed"
    readme = (board / "output" / "manufacturing" / "README.txt").read_text()
    assert "ACCEPTED RISK: tht_smd_spacing (1 warning(s))" in readme


def test_tht_smd_spacing_error_fails_gate_1_even_when_acknowledged(tmp_path):
    """Issue #10172: error-band tht_smd_spacing still fails Gate 1 with --ack-warnings."""
    board = make_board(tmp_path)
    fake = FakeEngines(board, check_errors=1)
    real_kct_check = fake.kct_check

    def kct_check_with_tht_error(pcb, mfr, report_path, extra):
        result = real_kct_check(pcb, mfr, report_path, extra)
        data = json.loads(report_path.read_text())
        data["violations"] = [
            {
                "rule_id": "tht_smd_spacing",
                "severity": "error",
                "message": "THT/via to SMD pad (J1.1 to R1.1) spacing 1.8500mm < 2.032mm",
            }
        ]
        report_path.write_text(json.dumps(data, indent=2))
        return result

    fake.kct_check = kct_check_with_tht_error

    code, report = run(board, fake, "--assembly", "--ack-warnings", "tht_smd_spacing")
    assert code != 0
    assert report["status"] == "blocked"
    assert check_status(report, "kct_check") == "failed"


# -- Baseline comparison (Issue #8664) ---------------------------------------


def _baseline_engines(board: Path, new: dict, old: dict):
    """FakeEngines whose kct check reports ``old`` warnings for the baseline board."""
    fake = FakeEngines(board, warnings=new)
    real = fake.kct_check

    def kct_check(pcb, mfr, report_path, extra):
        if pcb.name == "old.kicad_pcb":
            saved, fake.warnings = fake.warnings, old
            try:
                return real(pcb, mfr, report_path, extra)
            finally:
                fake.warnings = saved
        return real(pcb, mfr, report_path, extra)

    fake.kct_check = kct_check
    return fake


def _make_baseline(tmp_path: Path) -> Path:
    prev = tmp_path / "prev"
    prev.mkdir()
    (prev / "old.kicad_pcb").write_text("(kicad_pcb old)\n")
    return prev


def test_baseline_introduced_assembly_warnings_block_until_acked(tmp_path):
    board = make_board(tmp_path)
    prev = _make_baseline(tmp_path)
    # Rule is acked-by-count in neither run: 14 -> 40 is a regression.
    fake = _baseline_engines(board, {"silk_over_copper": 40}, {"silk_over_copper": 14})

    code, report = run(board, fake, "--baseline", str(prev), "--ack-warnings", "")
    # silk_over_copper was already unacknowledged in total, so it blocks either way;
    # the introduced-count message must be the one reported.
    assert code != 0
    assert any(
        "introduced since baseline" in b and "silk_over_copper +26" in b for b in report["blockers"]
    )

    fake = _baseline_engines(board, {"silk_over_copper": 40}, {"silk_over_copper": 14})
    code, report = run(board, fake, "--baseline", str(prev), "--ack-warnings", "silk_over_copper")
    assert code == 0
    readme = (board / "output" / "manufacturing" / "README.txt").read_text()
    assert "silk_over_copper: +26 (14 -> 40) [assembly-affecting]" in readme


def test_baseline_introduced_advisory_warnings_list_but_do_not_block(tmp_path):
    board = make_board(tmp_path)
    prev = _make_baseline(tmp_path)
    fake = _baseline_engines(board, {"trace_width_advisory": 9}, {"trace_width_advisory": 2})

    code, report = run(board, fake, "--baseline", str(prev))

    assert code == 0
    assert check_status(report, "warning_review") == "passed"
    readme = (board / "output" / "manufacturing" / "README.txt").read_text()
    assert "trace_width_advisory: +7 (2 -> 9) [advisory]" in readme


def test_baseline_identical_introduces_nothing(tmp_path):
    board = make_board(tmp_path)
    prev = _make_baseline(tmp_path)
    fake = _baseline_engines(board, {"trace_width_advisory": 4}, {"trace_width_advisory": 4})

    code, _ = run(board, fake, "--baseline", str(prev))

    assert code == 0
    readme = (board / "output" / "manufacturing" / "README.txt").read_text()
    assert "Warnings introduced since baseline" in readme
    assert "  none" in readme


def test_baseline_unreadable_fails_loudly(tmp_path):
    board = make_board(tmp_path)
    empty = tmp_path / "empty"
    empty.mkdir()
    fake = FakeEngines(board)

    code, report = run(board, fake, "--baseline", str(empty))

    assert code != 0
    assert any("Baseline comparison failed" in b for b in report["blockers"])


def test_missing_baseline_path_is_refused(tmp_path):
    board = make_board(tmp_path)
    code, _ = run(board, FakeEngines(board), "--baseline", str(tmp_path / "nope"))
    assert code != 0


def test_no_baseline_notice_names_sibling_board(tmp_path, capsys):
    board = make_board(tmp_path)
    (board / "output" / "old.kicad_pcb").write_text("(kicad_pcb old)\n")

    run(board, FakeEngines(board))

    assert "old.kicad_pcb" in capsys.readouterr().err


def test_no_baseline_no_candidate_prints_no_notice(tmp_path, capsys):
    board = make_board(tmp_path)

    run(board, FakeEngines(board))

    assert "--baseline" not in capsys.readouterr().err


def test_first_signoff_is_not_blocked_by_the_not_yet_existing_bundle(tmp_path):
    """``meta_checks.manifest`` is NOT RUN before the bundle this run creates.

    Rolling that up as INCOMPLETE would make a first sign-off structurally
    impossible.  The artifacts gate re-verifies the manifest *and* the archived
    source provenance, so deferring is strictly stronger, not weaker.
    """
    board = make_board(tmp_path)
    fake = FakeEngines(board, manifest_status="NOT RUN", meta_overall="INCOMPLETE")

    code, report = run(board, fake)

    assert code == 0
    assert check_status(report, "kct_check") == "passed"
    detail = next(c for c in report["checks"] if c["name"] == "kct_check")["detail"]
    assert "deferred to the artifacts gate" in detail
    assert check_status(report, "artifacts") == "passed"


def test_erc_sub_check_that_did_not_run_is_not_a_pass(tmp_path):
    board = make_board(tmp_path)
    fake = FakeEngines(board, erc_status="NOT RUN")

    code, report = run(board, fake)

    assert code != 0
    assert report["status"] == "unverified"
    assert check_status(report, "kct_check") == "not_run"
    assert any("erc" in blocker for blocker in report["blockers"])


def test_failed_drc_sub_check_blocks(tmp_path):
    board = make_board(tmp_path)
    fake = FakeEngines(board, drc_status="FAILED")

    code, report = run(board, fake)

    assert code != 0
    assert report["status"] == "blocked"
    assert check_status(report, "kct_check") == "failed"


def test_kct_check_errors_block(tmp_path):
    board = make_board(tmp_path)
    fake = FakeEngines(board, check_errors=4, meta_overall="FAILED")

    code, report = run(board, fake)

    assert code != 0
    assert check_status(report, "kct_check") == "failed"
    assert report["metrics"]["drc_violations"] == 4


def _coverage(state: str, reason: str | None, blocking: bool) -> dict:
    status = state if reason is None else f"{state}:{reason}"
    return {"status": status, "state": state, "reason": reason, "blocking": blocking}


def test_blocking_unknown_coverage_is_not_a_pass(tmp_path):
    """Issue #5946: unknown is not pass -- a blocking unknown refuses sign-off."""
    board = make_board(tmp_path)
    fake = FakeEngines(
        board,
        coverage={
            "clearance": _coverage("checked", None, True),
            "segment_zone": _coverage("unknown", "zone_fills_absent (2 unfilled zone(s))", True),
        },
    )

    code, report = run(board, fake)

    assert code != 0
    assert check_status(report, "kct_check") == "not_run"
    joined = " ".join(report["blockers"])
    assert "segment_zone" in joined and "zone_fills_absent" in joined


def test_courtyard_less_board_refuses_sign_off_even_with_ack_warnings(tmp_path):
    """Issue #7204: a board whose footprints lack courtyards cannot be signed off.

    ``courtyard_missing`` warnings can be acknowledged, but the blocking
    ``unknown:no_courtyard_geometry`` coverage behind them cannot.
    """
    board = make_board(tmp_path)
    fake = FakeEngines(
        board,
        coverage={
            "clearance": _coverage("checked", None, True),
            "courtyard_overlap": _coverage(
                "unknown", "no_courtyard_geometry (3 of 3 footprints)", True
            ),
        },
    )

    code, report = run(board, fake, "--ack-warnings", "courtyard_missing")

    assert code != 0
    assert report["status"] != "ready"
    assert check_status(report, "kct_check") == "not_run"
    joined = " ".join(report["blockers"])
    assert "courtyard_overlap" in joined and "no_courtyard_geometry" in joined


def test_advisory_unknown_and_skipped_coverage_still_pass(tmp_path):
    board = make_board(tmp_path)
    fake = FakeEngines(
        board,
        coverage={
            "clearance": _coverage("checked", None, True),
            "sch_fields": _coverage("unknown", "needs_input:schematic", False),
            "ampacity": _coverage("skipped", "no_declared_targets", True),
        },
    )

    code, report = run(board, fake)

    assert code == 0, report.get("blockers")
    assert check_status(report, "kct_check") == "passed"


def test_stale_waiver_blocks_sign_off(tmp_path):
    board = make_board(tmp_path)
    fake = FakeEngines(board, stale_waivers=1)

    code, report = run(board, fake)

    assert code != 0
    assert check_status(report, "kct_check") == "failed"
    assert any("stale waiver" in blocker for blocker in report["blockers"])


def test_missing_drawings_block_the_bundle(tmp_path):
    board = make_board(tmp_path)
    fake = FakeEngines(board, drawings_ok=False)

    code, report = run(board, fake)

    assert code != 0
    assert check_status(report, "artifacts") == "failed"
    joined = " ".join(report["blockers"])
    assert "schematic PDF not produced" in joined
    assert "assembly-front.pdf not produced" in joined


def test_partial_package_is_detected_by_the_manifest_gate(tmp_path):
    board = make_board(tmp_path)
    fake = FakeEngines(board)
    original_export = fake.export

    def export_then_delete(pcb, mfr, output_dir, assembly, **kw):
        result = original_export(pcb, mfr, output_dir, assembly, **kw)
        # A file listed by the export that vanishes before packaging.
        (output_dir / "report.md").unlink()
        return result

    fake.export = export_then_delete  # type: ignore[method-assign]
    code, report = run(board, fake)
    assert code == 0  # nothing is missing once the manifest is regenerated

    # But a file that appears AFTER the manifest is written breaks the contract.
    bundle = board / "output" / "manufacturing"
    (bundle / "stray.txt").write_text("late arrival\n")
    from kicad_tools.export.manufacturing import verify_manifest

    manifest = bundle / "manifest.json"
    assert verify_manifest(manifest) == []
    listed = set(json.loads(manifest.read_text())["files"])
    on_disk = {
        p.relative_to(bundle).as_posix()
        for p in bundle.rglob("*")
        if p.is_file() and p.name != "manifest.json"
    }
    assert on_disk - listed == {"stray.txt"}


# ---------------------------------------------------------------------------
# BOM / CPL procurement identity
# ---------------------------------------------------------------------------


def test_placeholder_bom_ids_are_rejected_in_assembly_mode(tmp_path):
    board = make_board(tmp_path)
    fake = FakeEngines(board, part_numbers={"R1": "C17630", "U1": "TBD", "D1": ""})

    code, report = run(board, fake)

    assert code != 0
    assert check_status(report, "bom") == "failed"
    blocker = " ".join(report["blockers"])
    assert "require human part selection" in blocker
    assert "U1" in blocker and "D1" in blocker


def _seed_bom(tmp_path, rows):
    seed = tmp_path / "seed_bom.csv"
    seed.write_text(
        "Designator,LCSC Part #\n" + "".join(f"{ref},{part}\n" for ref, part in rows.items())
    )
    return seed


def test_generate_without_merge_source_hints_at_missing_flag(tmp_path):
    board = make_board(tmp_path)
    fake = FakeEngines(board, part_numbers={"R1": "C17630", "U1": "", "D1": ""})

    code, report = run(board, fake)

    assert code != 0
    assert "No --merge-lcsc-from source was supplied" in " ".join(report["blockers"])
    assert report["metrics"]["lcsc_merge_source"] == "none"


def test_generate_with_merge_source_resolves_bom_and_records_source(tmp_path):
    board = make_board(tmp_path)
    seed = _seed_bom(tmp_path, {"U1": "C12345", "D1": "C67890"})
    fake = FakeEngines(board, part_numbers={"R1": "C17630", "U1": "", "D1": ""})

    code, report = run(board, fake, "--merge-lcsc-from", str(seed))

    assert check_status(report, "bom") == "passed"
    assert fake.merge_lcsc_from == seed.resolve()
    assert report["metrics"]["lcsc_merge_source"] == str(seed.resolve())


def test_merge_lcsc_from_missing_file_is_an_error(tmp_path, capsys):
    board = make_board(tmp_path)
    fake = FakeEngines(board)

    code = readiness_cmd.main(
        [
            str(board),
            "--mfr",
            "jlcpcb",
            "--generate",
            "--merge-lcsc-from",
            str(tmp_path / "no.csv"),
        ],
        engines=fake.bundle(),
    )

    assert code != 0
    assert "not found" in capsys.readouterr().err
    assert "export" not in fake.calls


def test_merge_lcsc_from_with_verify_is_rejected(tmp_path, capsys):
    board = make_board(tmp_path)
    seed = _seed_bom(tmp_path, {"U1": "C1"})
    fake = FakeEngines(board)

    code = readiness_cmd.main(
        [str(board), "--mfr", "jlcpcb", "--verify", "--merge-lcsc-from", str(seed)],
        engines=fake.bundle(),
    )

    assert code != 0
    assert "only applies to --generate" in capsys.readouterr().err


def test_entirely_empty_part_column_is_matcher_broken_not_exotic_parts(tmp_path):
    board = make_board(tmp_path)
    fake = FakeEngines(board, part_numbers={"R1": "", "U1": "", "D1": ""})

    code, report = run(board, fake)

    assert code != 0
    assert check_status(report, "bom") == "failed"
    assert any("matcher is broken" in check["detail"] for check in report["checks"])
    assert any("#4104" in blocker for blocker in report["blockers"])


def test_placeholder_ids_are_ignored_for_a_pcb_only_order(tmp_path):
    board = make_board(tmp_path)
    fake = FakeEngines(board, part_numbers={"R1": "TBD"})

    code, report = run(board, fake, "--pcb-only")

    assert code == 0
    assert check_status(report, "bom") == "passed"


@pytest.fixture
def smt_only_fab(monkeypatch):
    """Make ``jlcpcb`` behave as a still-SMT-only fab (JLCPCB itself offers THT, #7239)."""
    from kicad_tools.export.preflight import PreflightChecker

    monkeypatch.setattr(PreflightChecker, "_SMT_ONLY_MANUFACTURERS", {"jlcpcb"})


def test_jlcpcb_cpl_may_carry_through_hole_parts(tmp_path):
    board = make_board(tmp_path)
    fake = FakeEngines(board, tht_refs=("D1", "J1"), cpl_refs=("R1", "U1", "D1", "J1"))

    code, report = run(board, fake)

    assert code == 0
    assert check_status(report, "bom") == "passed"
    readme = (board / "output" / "manufacturing" / "README.txt").read_text()
    assert "INCLUDED in the CPL" in readme
    assert "hand-soldered" not in readme


def test_through_hole_parts_must_not_ride_in_the_smt_cpl(tmp_path, smt_only_fab):
    board = make_board(tmp_path)
    fake = FakeEngines(board, tht_refs=("D1", "J1"), cpl_refs=("R1", "U1", "D1"))

    code, report = run(board, fake)

    assert code != 0
    assert check_status(report, "bom") == "failed"
    assert any("hand-soldered" in blocker for blocker in report["blockers"])


def test_include_tht_opts_into_a_cpl_carrying_through_hole_parts(tmp_path, smt_only_fab):
    board = make_board(tmp_path)
    fake = FakeEngines(board, tht_refs=("D1",), cpl_refs=("R1", "U1", "D1"))

    code, report = run(board, fake, "--include-tht")

    assert code == 0
    assert check_status(report, "bom") == "passed"


def test_excluded_tht_parts_are_named_as_hand_solder_items(tmp_path, smt_only_fab):
    board = make_board(tmp_path)
    fake = FakeEngines(board, tht_refs=("D1", "J1"), cpl_refs=("R1", "U1"))

    code, report = run(board, fake)

    assert code == 0
    readme = (board / "output" / "manufacturing" / "README.txt").read_text()
    assert "hand-soldered" in readme
    assert "D1" in readme and "J1" in readme
    assert check_status(report, "bom") == "passed"


# ---------------------------------------------------------------------------
# HV / isolation gate
#
# Issue #5807: this gate used to treat ANY nonempty ``--hv-requirement`` free
# text as proof the isolation requirement was met -- no measurement, no audit,
# no binding to the checked PCB.  The flag is gone; the gate now runs the SAME
# creepage/clearance audit ``kct audit --hv-standard``/``--hv-min`` uses
# (``kicad_tools.audit.check_isolation``, extracted from
# ``ManufacturingAudit._check_isolation`` for exactly this reuse) against the
# checked PCB.  These tests exercise real KiCad geometry via the synthetic HV
# fixtures in ``tests/creepage/fixtures.py`` -- a physically failing pair and
# a compliant control -- rather than fakes, so the gate is proven to actually
# measure, not merely echo a description.
# ---------------------------------------------------------------------------


class _NoOpRefillEngines(FakeEngines):
    """``FakeEngines`` whose ``refill`` leaves the on-disk PCB bytes alone.

    The base ``FakeEngines.refill`` overwrites ``options.pcb`` with a dummy
    placeholder string during ``--generate`` preparation, which is harmless
    for gates that never parse the PCB. The HV gate now genuinely parses it
    (``PCB.load``), so these tests need the real synthetic KiCad
    S-expression content to survive that preparation step.
    """

    def refill(self, pcb: Path) -> EngineRun:
        self.calls.append("refill")
        if not self.refill_ok:
            return EngineRun(ok=False, detail="kicad-cli not found on PATH")
        return EngineRun(ok=True)


def _write_hv_pcb(board: Path, source: str) -> None:
    (board / "output" / PCB_NAME).write_text(source)


def _write_net_class_map(board: Path, mapping: dict[str, str]) -> None:
    (board / "output" / "net_class_map.json").write_text(
        json.dumps({net: {"name": cls} for net, cls in mapping.items()})
    )


def test_hv_board_without_an_isolation_requirement_is_not_signed_off(tmp_path):
    board = make_board(tmp_path)
    _write_hv_pcb(board, board_source(with_slot=False))
    _write_net_class_map(board, {"L_MAINS": "HV"})
    fake = _NoOpRefillEngines(board)

    code, report = run(board, fake)

    assert code != 0
    assert check_status(report, "hv_isolation") == "not_run"
    assert any("HV nets present" in blocker for blocker in report["blockers"])


@pytest.mark.skipif(not has_shapely(), reason="creepage requires shapely")
def test_hv_board_with_a_measured_compliant_pair_passes(tmp_path):
    """Compliant control: an 18mm gap clears the 250Vrms/PD2/IIIa bound (~2.5mm)."""
    board = make_board(tmp_path)
    _write_hv_pcb(board, board_source(with_slot=False))
    _write_net_class_map(board, {"L_MAINS": "HV"})
    fake = _NoOpRefillEngines(board)

    code, report = run(
        board,
        fake,
        "--hv-standard",
        "iec60664",
        "--hv-working-voltage",
        "250",
        "--hv-pollution-degree",
        "2",
    )

    assert code == 0
    assert check_status(report, "hv_isolation") == "passed"


@pytest.mark.skipif(not has_shapely(), reason="creepage requires shapely")
def test_hv_board_with_a_measured_failing_pair_is_blocked(tmp_path):
    """Physically failing HV fixture: a ~1mm gap is far below the derived bound.

    Same net-class-map and threshold as the compliant-control test above --
    only the PCB geometry changes -- so this also proves the verdict tracks
    the checked PCB, not a description of it.
    """
    board = make_board(tmp_path)
    _write_hv_pcb(board, board_close_hv_source())
    _write_net_class_map(board, {"L_MAINS": "HV"})
    fake = _NoOpRefillEngines(board)

    code, report = run(
        board,
        fake,
        "--hv-standard",
        "iec60664",
        "--hv-working-voltage",
        "250",
        "--hv-pollution-degree",
        "2",
    )

    assert code != 0
    assert check_status(report, "hv_isolation") == "failed"
    assert any("HV isolation audit failed" in blocker for blocker in report["blockers"])


@pytest.mark.skipif(not has_shapely(), reason="creepage requires shapely")
def test_hv_board_with_a_manual_hv_min_also_gates(tmp_path):
    """The phase-1 manual override (``--hv-min``) gates just like ``--hv-standard``."""
    board = make_board(tmp_path)
    _write_hv_pcb(board, board_close_hv_source())
    _write_net_class_map(board, {"L_MAINS": "HV"})
    fake = _NoOpRefillEngines(board)

    code, report = run(board, fake, "--hv-min", "5.0")

    assert code != 0
    assert check_status(report, "hv_isolation") == "failed"


@pytest.mark.skipif(not has_shapely(), reason="creepage requires shapely")
def test_a_net_class_map_that_does_not_match_the_pcb_blocks_the_gate(tmp_path):
    """Changed/stale net-class-map input: the sidecar names an HV net the
    checked PCB does not carry (and no net on the board looks mains-suspect
    by name). A wrong-board sidecar must block, never pass.
    """
    board = make_board(tmp_path)
    _write_hv_pcb(board, board_no_hv_source())
    _write_net_class_map(board, {"NOT_ON_THIS_BOARD": "HV"})
    fake = _NoOpRefillEngines(board)

    # No mains-level working voltage supplied -- otherwise the *stronger*
    # mains-vacuity guard (issue #4354) would fire instead, which is a
    # separate, already-covered failure mode.
    code, report = run(board, fake)

    assert code != 0
    assert check_status(report, "hv_isolation") == "not_run"
    assert any("mismatch" in blocker.lower() for blocker in report["blockers"])


def test_a_malformed_pcb_blocks_the_isolation_gate(tmp_path):
    """Changed PCB input that fails to parse must block, never silently skip."""
    board = make_board(tmp_path)
    _write_hv_pcb(board, "(kicad_pcb (not a real board\n")
    _write_net_class_map(board, {"L_MAINS": "HV"})
    fake = _NoOpRefillEngines(board)

    code, report = run(
        board,
        fake,
        "--hv-standard",
        "iec60664",
        "--hv-working-voltage",
        "250",
        "--hv-pollution-degree",
        "2",
    )

    assert code != 0
    assert check_status(report, "hv_isolation") == "not_run"
    assert any("could not" in blocker.lower() for blocker in report["blockers"])


def _write_voltage_map(board: Path, mapping: dict) -> Path:
    path = board / "output" / "vmap.json"
    path.write_text(json.dumps(mapping))
    return path


_VMAP_ARGS = ("--hv-standard", "iec60664", "--hv-pollution-degree", "2")


@pytest.mark.skipif(not has_shapely(), reason="creepage requires shapely")
def test_hv_voltage_map_same_potential_pair_passes_and_is_recorded(tmp_path):
    """Issue #8570: a ~1mm pair at the SAME potential passes under the census,
    while the flat 250 V path still fails on the identical board."""
    board = make_board(tmp_path)
    _write_hv_pcb(board, board_close_hv_source())
    _write_net_class_map(board, {"L_MAINS": "HV"})
    vmap = _write_voltage_map(board, {"L_MAINS": 0, "GND": 0})

    flat_code, flat = run(
        board,
        _NoOpRefillEngines(board),
        *_VMAP_ARGS,
        "--hv-working-voltage",
        "250",
    )
    assert flat_code != 0
    assert check_status(flat, "hv_isolation") == "failed"

    code, report = run(board, _NoOpRefillEngines(board), *_VMAP_ARGS, "--voltage-map", str(vmap))
    assert code == 0
    assert check_status(report, "hv_isolation") == "passed"
    evidence = json.loads((board / "output" / "readiness" / "hv-isolation.json").read_text())
    assert evidence["voltage_map_sha256"] == hashlib.sha256(vmap.read_bytes()).hexdigest()
    assert evidence["waive_same_footprint"] is False
    assert evidence["waived_count"] == 0
    assert evidence["gate_passed"] is True
    assert any(path.endswith("vmap.json") for path in report["inputs"])


@pytest.mark.skipif(not has_shapely(), reason="creepage requires shapely")
def test_hv_voltage_map_with_real_potential_difference_still_fails(tmp_path):
    board = make_board(tmp_path)
    _write_hv_pcb(board, board_close_hv_source())
    _write_net_class_map(board, {"L_MAINS": "HV"})
    vmap = _write_voltage_map(board, {"L_MAINS": 150, "GND": 0})

    code, report = run(board, _NoOpRefillEngines(board), *_VMAP_ARGS, "--voltage-map", str(vmap))

    assert code != 0
    assert check_status(report, "hv_isolation") == "failed"


@pytest.mark.skipif(not has_shapely(), reason="creepage requires shapely")
def test_hv_voltage_map_is_hash_bound_in_report_inputs(tmp_path):
    board = make_board(tmp_path)
    _write_hv_pcb(board, board_close_hv_source())
    _write_net_class_map(board, {"L_MAINS": "HV"})
    vmap = _write_voltage_map(board, {"L_MAINS": 0, "GND": 0})
    code, report = run(board, _NoOpRefillEngines(board), *_VMAP_ARGS, "--voltage-map", str(vmap))
    assert code == 0
    recorded = {k: v for k, v in report["inputs"].items() if k.endswith("vmap.json")}
    assert recorded == {next(iter(recorded)): hashlib.sha256(vmap.read_bytes()).hexdigest()}


def test_hv_waiver_flag_without_voltage_map_is_rejected(tmp_path, capsys):
    board = make_board(tmp_path)
    _write_hv_pcb(board, board_close_hv_source())
    _write_net_class_map(board, {"L_MAINS": "HV"})

    code, report = run(board, _NoOpRefillEngines(board), "--waive-same-footprint")

    assert code != 0
    assert report == {}
    assert "require --voltage-map" in capsys.readouterr().err


def test_board_without_hv_nets_omits_the_gate_entirely(tmp_path):
    board = make_board(tmp_path)
    (board / "output" / "net_class_map.json").write_text(json.dumps({"GND": {"name": "Power"}}))
    fake = FakeEngines(board)

    code, report = run(board, fake)

    assert code == 0
    assert check_status(report, "hv_isolation") is None


# ---------------------------------------------------------------------------
# Engine fingerprint (additive readiness-v1 field)
# ---------------------------------------------------------------------------


def test_report_records_a_reproducible_engine_fingerprint(tmp_path):
    board = make_board(tmp_path)
    fake = FakeEngines(board)

    _, report = run(board, fake)

    engine = report["engine"]
    assert engine["manufacturer"] == "jlcpcb"
    assert engine["kicad_cli_version"] == "kicad-cli 9.0.1"
    assert isinstance(engine["kicad_tools_version"], str)
    assert isinstance(engine["dirty"], bool)
    assert len(engine["source_digest"]) == 64
    # The resolved rule inputs are bound too: a rule change without a board
    # edit must be visible (#5012, #5016-#5018).
    assert len(engine["rules_digest"]) == 64
    first = engine["rules_digest"]

    (board / "output" / "demo_routed.kicad_dru").write_text("(version 1)\n(rule new)\n")
    _, second_report = run(board, fake)
    assert second_report["engine"]["rules_digest"] != first


def test_engine_fingerprint_survives_the_consumer_validator(tmp_path):
    board = make_board(tmp_path)
    fake = FakeEngines(board)

    run(board, fake)

    validated = read_readiness(board)
    assert validated["status"] == "ready"
    assert validated["engine"]["manufacturer"] == "jlcpcb"


# ---------------------------------------------------------------------------
# Engine provenance: whose commit is it, anyway? (issue #5812)
#
# ``commit``/``dirty`` describe the *engine*.  Git's upward ``.git`` search
# happily answers for whatever repository contains the venv kct was installed
# into, so a consumer repository's HEAD used to be recorded as the checker's
# own revision.  These tests pin the three installation shapes and the two
# states of an unrelated consumer repository.
# ---------------------------------------------------------------------------


GIT_IDENTITY = (
    "-c",
    "user.name=Test",
    "-c",
    "user.email=test@example.invalid",
    "-c",
    "commit.gpgsign=false",
)


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *GIT_IDENTITY, "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _make_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True)
    return path


def make_consumer_repo_with_venv(tmp_path: Path) -> tuple[Path, Path]:
    """An unrelated repo whose ``.venv`` holds a non-editable kct install.

    Returns ``(repo, package_root)``.  This is the issue's own scenario: kct
    lives under ``site-packages``, which the consumer repo does not track.
    """
    repo = _make_repo(tmp_path / "consumer")
    package_root = repo / ".venv" / "lib" / "python3.12" / "site-packages" / "kicad_tools"
    package_root.mkdir(parents=True)
    (package_root / "__init__.py").write_text("__version__ = '0.22.0'\n")
    (repo / ".gitignore").write_text(".venv/\n")
    (repo / "design.kicad_pcb").write_text("(kicad_pcb)\n")
    _git(repo, "add", ".gitignore", "design.kicad_pcb")
    _git(repo, "commit", "-qm", "consumer board")
    return repo, package_root


def make_editable_checkout(tmp_path: Path) -> tuple[Path, Path]:
    """A genuine kicad-tools clone with ``src/kicad_tools`` tracked."""
    repo = _make_repo(tmp_path / "kicad-tools")
    package_root = repo / "src" / "kicad_tools"
    package_root.mkdir(parents=True)
    (package_root / "__init__.py").write_text("__version__ = '0.22.0'\n")
    _git(repo, "add", "src/kicad_tools/__init__.py")
    _git(repo, "commit", "-qm", "engine source")
    return repo, package_root


@pytest.fixture(autouse=True)
def _clear_provenance_caches():
    """``_owning_checkout``/``_git_describe`` are ``lru_cache``d per path.

    Cleared on setup only: a test may have replaced ``_owning_checkout`` with a
    plain callable via ``monkeypatch``, and fixture teardown can run before the
    ``monkeypatch`` undo restores the cached original.
    """
    readiness_cmd._owning_checkout.cache_clear()
    readiness_cmd._git_describe.cache_clear()


def test_vcs_pin_provenance_wins_over_the_surrounding_consumer_repository(tmp_path):
    """The issue's reproduction: a VCS-pinned kct inside a consumer's venv."""
    repo, package_root = make_consumer_repo_with_venv(tmp_path)
    consumer_head = _git(repo, "rev-parse", "HEAD")
    pinned = "14d52b1e007bc652df15cba5b6dd3932ed104967"

    commit, dirty = readiness_cmd._engine_provenance_for(
        package_root,
        direct_url={
            "url": "https://github.com/2AMLogic/kicad-tools",
            "vcs_info": {"vcs": "git", "requested_revision": "main", "commit_id": pinned},
        },
    )

    assert commit == pinned
    assert commit != consumer_head
    assert dirty is False


def test_wheel_install_reports_unknown_rather_than_an_ancestor_repository(tmp_path):
    """No VCS provenance and no ownership: the commit is genuinely unknown."""
    repo, package_root = make_consumer_repo_with_venv(tmp_path)
    consumer_head = _git(repo, "rev-parse", "HEAD")

    commit, dirty = readiness_cmd._engine_provenance_for(package_root, direct_url=None)

    assert consumer_head  # the ambient walk *would* have found something
    assert commit is None
    assert dirty is False


@pytest.mark.parametrize("consumer_dirty", [False, True])
def test_consumer_repository_dirt_is_never_attributed_to_the_engine(tmp_path, consumer_dirty):
    repo, package_root = make_consumer_repo_with_venv(tmp_path)
    if consumer_dirty:
        (repo / "design.kicad_pcb").write_text("(kicad_pcb edited)\n")
        assert _git(repo, "status", "--porcelain")

    assert readiness_cmd._owning_checkout(package_root) is None
    assert readiness_cmd._engine_provenance_for(package_root, direct_url=None) == (None, False)


def test_editable_checkout_still_reports_its_own_head(tmp_path):
    """Regression guard: the case ``_git_describe`` was written for."""
    repo, package_root = make_editable_checkout(tmp_path)
    head = _git(repo, "rev-parse", "HEAD")

    assert readiness_cmd._owning_checkout(package_root) == repo
    assert readiness_cmd._engine_provenance_for(package_root, direct_url=None) == (head, False)

    # An editable install records a directory, not a VCS pin, so the checkout
    # remains the source of truth.
    editable = {"url": repo.as_uri(), "dir_info": {"editable": True}}
    assert readiness_cmd._engine_provenance_for(package_root, direct_url=editable) == (head, False)


def test_editable_checkout_reports_its_own_dirty_state(tmp_path):
    repo, package_root = make_editable_checkout(tmp_path)
    head = _git(repo, "rev-parse", "HEAD")
    (package_root / "__init__.py").write_text("__version__ = '0.22.0'  # local fix\n")

    assert readiness_cmd._engine_provenance_for(package_root, direct_url=None) == (head, True)


def test_build_fingerprint_prefers_the_installed_vcs_commit(tmp_path, monkeypatch):
    pinned = "0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f"
    monkeypatch.setattr(
        readiness_cmd,
        "_direct_url_metadata",
        lambda: {"url": "https://example.invalid/kicad-tools", "vcs_info": {"commit_id": pinned}},
    )

    fingerprint = readiness_cmd.build_fingerprint("jlcpcb", [], kicad_cli_version=None)

    assert fingerprint.commit == pinned
    assert fingerprint.dirty is False
    assert fingerprint.to_dict()["commit"] == pinned


def test_build_fingerprint_omits_commit_when_provenance_is_unknown(monkeypatch):
    monkeypatch.setattr(readiness_cmd, "_direct_url_metadata", lambda: None)
    monkeypatch.setattr(readiness_cmd, "_owning_checkout", lambda _root: None)

    fingerprint = readiness_cmd.build_fingerprint("jlcpcb", [], kicad_cli_version=None)

    assert fingerprint.commit is None
    assert fingerprint.dirty is False
    assert "commit" not in fingerprint.to_dict()
    # The digest is a separate concept and stays available regardless.
    assert len(fingerprint.source_digest or "") == 64


def test_source_digest_is_independent_of_the_provenance_source(monkeypatch):
    """Whose commit we record must not change *what source* we digested."""
    monkeypatch.setattr(readiness_cmd, "_direct_url_metadata", lambda: None)
    monkeypatch.setattr(readiness_cmd, "_owning_checkout", lambda _root: None)
    unknown = readiness_cmd.build_fingerprint("jlcpcb", [], kicad_cli_version=None)

    monkeypatch.setattr(
        readiness_cmd,
        "_direct_url_metadata",
        lambda: {"vcs_info": {"commit_id": "a" * 40}},
    )
    pinned = readiness_cmd.build_fingerprint("jlcpcb", [], kicad_cli_version=None)

    assert unknown.source_digest == pinned.source_digest
    assert unknown.commit != pinned.commit


# ---------------------------------------------------------------------------
# Resolution / refusals before any gate runs
# ---------------------------------------------------------------------------


def test_board_without_paired_project_rules_is_refused(tmp_path):
    board = make_board(tmp_path)
    (board / "output" / PRO_NAME).unlink()
    fake = FakeEngines(board)

    code = readiness_cmd.main([str(board), "--mfr", "jlcpcb"], engines=fake.bundle())

    assert code == 2
    assert not (board / "output" / "readiness.json").exists()


def test_unknown_fab_tier_is_refused_rather_than_defaulted(tmp_path):
    board = make_board(tmp_path)
    fake = FakeEngines(board)

    code = readiness_cmd.main([str(board), "--mfr", "not-a-fab"], engines=fake.bundle())

    assert code == 2


def test_tier_is_discovered_from_the_board_recipe_when_not_given(tmp_path):
    board = make_board(tmp_path)
    fake = FakeEngines(board)

    code = readiness_cmd.main([str(board), "--generate"], engines=fake.bundle())

    assert code == 0
    report = json.loads((board / "output" / "readiness.json").read_text())
    assert report["engine"]["manufacturer"] == "jlcpcb"


def test_json_output_emits_a_single_envelope(tmp_path, capsys):
    board = make_board(tmp_path)
    fake = FakeEngines(board)

    code = readiness_cmd.main(
        [str(board), "--mfr", "jlcpcb", "--generate", "--format", "json"], engines=fake.bundle()
    )

    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload["command"] == "readiness"
    assert payload["success"] is True
    assert payload["readiness"]["status"] == "ready"


def test_no_archive_skips_the_full_package_zip(tmp_path):
    board = make_board(tmp_path)
    fake = FakeEngines(board)

    code, report = run(board, fake, "--no-archive")

    assert code == 0
    assert not (board / "output" / "manufacturing.zip").exists()
    assert "output/manufacturing.zip" not in report["inputs"]


def test_ready_is_unreachable_when_a_required_check_is_absent():
    from kicad_tools.cli.readiness_cmd import (
        CheckOutcome,
        EngineFingerprint,
        build_report,
    )

    options = ReadinessOptions(
        board_dir=Path("/nonexistent"),
        pcb=Path("/nonexistent/board.kicad_pcb"),
        schematic=None,
        project=None,
        manufacturer="jlcpcb",
        mode="pcb_only",
        output_dir=Path("/nonexistent/manufacturing"),
        evidence_dir=Path("/nonexistent/readiness"),
    )
    checks = [CheckOutcome(name="kct_check", status="passed", detail="ok")]
    report = build_report(options, checks, {}, EngineFingerprint(kicad_tools_version="test"))

    assert report["status"] == "blocked"
    assert any("Required checks did not pass" in b for b in report["blockers"])


def test_unified_cli_forwards_voltage_map_and_waiver_flags(tmp_path, monkeypatch):
    board = make_board(tmp_path)
    seen: dict = {}

    def fake_main(argv, engines=None):
        seen["argv"] = argv
        return 0

    monkeypatch.setattr(readiness_cmd, "main", fake_main)
    from kicad_tools.cli import main as cli_main

    vmap = tmp_path / "vmap.json"
    rc = cli_main(
        [
            "readiness",
            str(board),
            "--voltage-map",
            str(vmap),
            "--waive-same-footprint",
            "--waive-attach-zone",
        ]
    )
    assert rc == 0
    assert seen["argv"] == [
        str(board),
        "--voltage-map",
        str(vmap),
        "--waive-same-footprint",
        "--waive-attach-zone",
    ]


def test_unified_cli_dispatches_the_readiness_subcommand(tmp_path, monkeypatch):
    board = make_board(tmp_path)
    seen: dict = {}

    def fake_main(argv, engines=None):
        seen["argv"] = argv
        return 0

    monkeypatch.setattr(readiness_cmd, "main", fake_main)
    from kicad_tools.cli import main as cli_main

    assert cli_main(["readiness", str(board), "--mfr", "jlcpcb", "--pcb-only"]) == 0
    assert seen["argv"] == [str(board), "--mfr", "jlcpcb", "--pcb-only"]


# ---------------------------------------------------------------------------
# Issue #7166: the bom gate reads the bundle's bom_lcsc_values preflight
# ---------------------------------------------------------------------------


def _bom_check(report: dict) -> dict:
    return next(c for c in report["checks"] if c["name"] == "bom")


def test_bom_gate_fails_when_bundle_lcsc_check_failed(tmp_path):
    board = make_board(tmp_path)
    fake = FakeEngines(
        board,
        lcsc_check={
            "name": "bom_lcsc_values",
            "status": "FAIL",
            "message": "1 BOM item(s) assigned an LCSC part whose value or package "
            "does not match the BOM row",
            "details": "R5 (10k) -> C25744: part package '0402' (MPN leading size code "
            "0402) does not match footprint package '0603' [parts cache]",
        },
    )

    code, report = run(board, fake)

    assert code != 0
    assert report["status"] != "ready"
    bom = _bom_check(report)
    assert bom["status"] == "failed"
    assert "LCSC part check FAIL" in bom["detail"]
    assert any(
        "does not match the BOM row's value/package" in b and "R5" in b and "C25744" in b
        for b in report["blockers"]
    )


def test_bom_gate_not_run_when_manifest_lacks_lcsc_check(tmp_path):
    board = make_board(tmp_path)
    fake = FakeEngines(board, omit_lcsc_check=True)

    code, report = run(board, fake)

    assert code != 0
    bom = _bom_check(report)
    assert bom["status"] == "not_run"
    assert any("LCSC part/package check did not run" in b for b in report["blockers"])


def test_bom_gate_passes_unverified_warn_without_claiming_verified(tmp_path):
    board = make_board(tmp_path)
    message = (
        "2 of 3 assigned item(s) verified (parts cache); 1 unverifiable "
        "(not in parts cache or offline catalog)"
    )
    fake = FakeEngines(
        board,
        lcsc_check={
            "name": "bom_lcsc_values",
            "status": "WARN",
            "message": message,
            "details": "unverified: U1 -> C8734",
        },
    )

    code, report = run(board, fake)

    assert code == 0
    bom = _bom_check(report)
    assert bom["status"] == "passed"
    assert "verified procurement identities" not in bom["detail"]
    assert "part check WARN" in bom["detail"]
    assert message in bom["detail"]
    # The refs behind the WARN are kept, not just its summary (issue #7446).
    assert "unverified: U1 -> C8734" in bom["detail"]


def test_bom_gate_keeps_header_unverified_refs_and_reason(tmp_path):
    board = make_board(tmp_path)
    fake = FakeEngines(
        board,
        lcsc_check={
            "name": "bom_lcsc_values",
            "status": "WARN",
            "message": (
                "2 of 3 assigned item(s) verified (parts cache); 1 unverifiable "
                "(header part(s) with pin count not verifiable)"
            ),
            "details": "unverified: J1 -> C999999 (pin count not stated by part)",
        },
    )

    code, report = run(board, fake)

    assert code == 0
    bom = _bom_check(report)
    assert "J1 -> C999999 (pin count not stated by part)" in bom["detail"]


def test_bom_gate_strict_header_fail_is_not_called_a_mismatch(tmp_path):
    board = make_board(tmp_path)
    fake = FakeEngines(
        board,
        lcsc_check={
            "name": "bom_lcsc_values",
            "status": "FAIL",
            "message": "1 pin header/socket part(s): pin count not verifiable (strict preflight)",
            "details": "pin count not verifiable: J1 -> C999999 (pin count not stated by part)",
        },
    )

    code, report = run(board, fake)

    assert code != 0
    assert _bom_check(report)["status"] == "failed"
    blockers = [b for b in report["blockers"] if "J1 -> C999999" in b]
    assert blockers and all("does not match" not in b for b in blockers)
    assert any("states no verifiable pin count" in b for b in blockers)


def test_verify_mode_reads_the_retained_manifest_lcsc_check(tmp_path):
    board = make_board(tmp_path)
    assert run(board, FakeEngines(board))[0] == 0

    manifest_path = board / "output" / "manufacturing" / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    assert [p["status"] for p in manifest["preflight"]] == ["OK"]
    manifest["preflight"][0].update(
        status="FAIL",
        message="1 BOM item(s) assigned an LCSC part whose value or package does not match",
        details="U2 (USBLC6) -> C51118: part package 'SOT-25-5' (pin count 5 vs 6 "
        "footprint pads) does not match footprint package 'SOT-23-6' [offline catalog]",
    )
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")

    fake = FakeEngines(board)
    code = readiness_cmd.main([str(board), "--mfr", "jlcpcb"], engines=fake.bundle())

    # (The hand-edited manifest also no longer matches the outer archive, so
    # the artifacts gate fails too; the point here is the named bom blocker.)
    assert code != 0
    assert "export" not in fake.calls
    report = json.loads(
        (board / "output" / "readiness-verification" / "readiness.json").read_text()
    )
    bom = _bom_check(report)
    assert bom["status"] == "failed"
    assert any("C51118" in b for b in report["blockers"])


def _verify_report(board: Path, fake: FakeEngines, *extra: str) -> tuple[int, dict]:
    code = readiness_cmd.main([str(board), "--mfr", "jlcpcb", *extra], engines=fake.bundle())
    out = board / "output"
    # Verify writes its receipt under readiness-verification/; the generate run
    # that built the fixture left a stale output/readiness.json beside it.
    candidates = [
        out / "readiness-attempt" / "readiness.json",
        out / "readiness-verification" / "readiness.json",
        out / "readiness.json",
    ]
    path = next(c for c in candidates if c.is_file())
    return code, json.loads(path.read_text())


def test_verify_missing_outer_archive_names_artifact_not_temp_path_8571(tmp_path):
    board = make_board(tmp_path)
    assert run(board, FakeEngines(board))[0] == 0
    (board / "output" / "manufacturing.zip").unlink()

    code, report = _verify_report(board, FakeEngines(board))

    assert code != 0
    assert check_status(report, "artifacts") == "failed"
    blockers = [b for b in report["blockers"] if "manufacturing.zip" in b]
    assert blockers
    assert all("kct-readiness-candidate-" not in b for b in blockers)
    assert any("--no-archive" in b for b in blockers)


def test_verify_corrupt_outer_archive_keeps_unreadable_message_8571(tmp_path):
    board = make_board(tmp_path)
    assert run(board, FakeEngines(board))[0] == 0
    (board / "output" / "manufacturing.zip").write_bytes(b"not a zip")

    code, report = _verify_report(board, FakeEngines(board))

    assert code != 0
    assert any("outer archive is unreadable" in b for b in report["blockers"])


def test_verify_tapeout_layout_without_archive_passes_with_no_archive_8571(tmp_path):
    """A bundle laid out per tapeout.md passes artifacts + bom when the archive is opted out."""
    board = make_board(tmp_path)
    assert run(board, FakeEngines(board))[0] == 0
    (board / "output" / "manufacturing.zip").unlink()
    manifest_path = board / "output" / "manufacturing" / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest.pop("producer", None)
    manifest_path.write_text(json.dumps(manifest, indent=2))

    code, report = _verify_report(board, FakeEngines(board), "--no-archive")

    assert check_status(report, "artifacts") == "passed"
    artifacts = next(c for c in report["checks"] if c["name"] == "artifacts")
    assert "skipped" in artifacts["detail"] and "--no-archive" in artifacts["detail"]
    assert _bom_check(report)["status"] == "passed"


class TestDiscoverTierFromSpec:
    """Issue #7250: _discover_tier reads target_fab through load_spec."""

    def _pcb(self, tmp_path):
        pcb = tmp_path / "output" / "b.kicad_pcb"
        pcb.parent.mkdir()
        pcb.write_text("")
        return pcb

    def test_yaml_spec_target_fab(self, tmp_path):
        from kicad_tools.cli.readiness_cmd import _discover_tier

        (tmp_path / "project.kct").write_text(
            "kct_version: '1.0'\n"
            "project:\n  name: t\n"
            "requirements:\n  manufacturing:\n    target_fab: jlcpcb-tier1\n"
        )
        assert _discover_tier(tmp_path, self._pcb(tmp_path)) == "jlcpcb-tier1"

    def test_spec_without_target_fab_is_none(self, tmp_path):
        from kicad_tools.cli.readiness_cmd import _discover_tier

        (tmp_path / "project.kct").write_text("kct_version: '1.0'\nproject:\n  name: t\n")
        assert _discover_tier(tmp_path, self._pcb(tmp_path)) is None

    def test_unloadable_spec_is_none(self, tmp_path):
        from kicad_tools.cli.readiness_cmd import _discover_tier

        (tmp_path / "project.kct").write_text(": : not yaml [")
        assert _discover_tier(tmp_path, self._pcb(tmp_path)) is None


# ---------------------------------------------------------------------------
# Issue #7356: one saved-vs-refilled rule shared by every producer
# ---------------------------------------------------------------------------

_FILL_CASES = [
    ("equal", {"F.Cu": 100.0}, {"F.Cu": 100.0}, False),
    ("within", {"F.Cu": 100.0}, {"F.Cu": 100.005}, False),
    ("exactly_at_tolerance", {"F.Cu": 100.0}, {"F.Cu": 100.01}, False),
    ("over", {"F.Cu": 100.0}, {"F.Cu": 100.5}, True),
    ("between_1x_and_2x_tolerance", {"F.Cu": 100.0}, {"F.Cu": 100.015}, True),
    ("one_sided_refilled", {"F.Cu": 100.0}, {"F.Cu": 100.0, "B.Cu": 2.0}, True),
    ("one_sided_saved", {"F.Cu": 100.0, "B.Cu": 2.0}, {"F.Cu": 100.0}, True),
    # A layer present on one side only diverges even when its delta is within
    # tolerance: the copper inventory changed, not just its area.
    ("one_sided_refilled_zero_area", {"F.Cu": 100.0}, {"F.Cu": 100.0, "B.Cu": 0.0}, True),
    ("one_sided_saved_zero_area", {"F.Cu": 100.0, "B.Cu": 0.0}, {"F.Cu": 100.0}, True),
]


@pytest.mark.parametrize(("name", "saved", "refilled", "diverges"), _FILL_CASES)
def test_saved_vs_refilled_gives_the_gate_verdict(tmp_path, name, saved, refilled, diverges):
    """The shared function and ``_gate_refill`` agree on every case."""
    from kicad_tools.cli.readiness_cmd import saved_vs_refilled

    board = make_board(tmp_path)
    pcb = board / "output" / PCB_NAME
    areas = iter([saved, refilled])
    fake = FakeEngines(board)
    fake.fill_areas = lambda _pcb: next(areas)  # type: ignore[method-assign]
    result = saved_vs_refilled(pcb, 0.01, engines=fake)
    assert result.diverges is diverges

    fake2 = FakeEngines(board)
    areas2 = iter([saved, refilled])
    fake2.fill_areas = lambda _pcb: next(areas2)  # type: ignore[method-assign]
    _code, report = run(board, fake2)
    assert (check_status(report, "zone_fill") == "failed") is diverges


def test_saved_vs_refilled_rejects_bad_tolerance_and_missing_refill(tmp_path):
    from kicad_tools.cli.readiness_cmd import (
        EngineRun,
        FillRefillUnavailable,
        saved_vs_refilled,
    )

    board = make_board(tmp_path)
    pcb = board / "output" / PCB_NAME
    fake = FakeEngines(board)
    for bad in (-1.0, float("nan"), float("inf")):
        with pytest.raises(ValueError):
            saved_vs_refilled(pcb, bad, engines=fake)
    fake.refill = lambda _pcb: EngineRun(ok=False, detail="no kicad-cli")  # type: ignore[method-assign]
    with pytest.raises(FillRefillUnavailable, match="no kicad-cli"):
        saved_vs_refilled(pcb, engines=fake)


def _fake_with_areas(board, saved, refilled):
    fake = FakeEngines(board)
    areas = iter([saved, refilled])
    fake.fill_areas = lambda _pcb: next(areas)  # type: ignore[method-assign]
    return fake


class TestRequireSavedFillMatchesRefill:
    """The refusal shared by the board producer scripts (Issue #7356)."""

    def test_divergent_areas_raise(self, tmp_path):
        from kicad_tools.cli.readiness_cmd import require_saved_fill_matches_refill

        board = make_board(tmp_path)
        pcb = board / "output" / PCB_NAME
        fake = _fake_with_areas(board, {"F.Cu": 100.0}, {"F.Cu": 100.5})
        with pytest.raises(RuntimeError, match="differs from an independent refill"):
            require_saved_fill_matches_refill(pcb, 0.01, engines=fake)

    def test_one_sided_layer_within_tolerance_raises(self, tmp_path):
        from kicad_tools.cli.readiness_cmd import require_saved_fill_matches_refill

        board = make_board(tmp_path)
        pcb = board / "output" / PCB_NAME
        fake = _fake_with_areas(board, {"F.Cu": 100.0}, {"F.Cu": 100.0, "B.Cu": 0.0})
        with pytest.raises(RuntimeError, match="changed layer inventory"):
            require_saved_fill_matches_refill(pcb, 0.01, engines=fake)

    def test_matching_areas_return_the_deltas_written_as_evidence(self, tmp_path):
        from kicad_tools.cli.readiness_cmd import require_saved_fill_matches_refill

        board = make_board(tmp_path)
        pcb = board / "output" / PCB_NAME
        saved = {"F.Cu": 100.0, "B.Cu": 50.0}
        refilled = {"F.Cu": 100.005, "B.Cu": 50.0}
        result = require_saved_fill_matches_refill(
            pcb, 0.01, engines=_fake_with_areas(board, saved, refilled)
        )
        assert not result.diverges
        assert result.deltas == pytest.approx({"F.Cu": 0.005, "B.Cu": 0.0})

        # The gate writes its fill-consistency.json deltas from the same rule.
        _code, report = run(board, _fake_with_areas(board, saved, refilled))
        evidence = json.loads(
            (board / "output" / "readiness" / "fill-consistency.json").read_text()
        )
        assert evidence["deltas_mm2"] == pytest.approx(result.deltas)
        assert check_status(report, "zone_fill") == "passed"

    def test_refill_unavailable_raises_a_runtime_error_subclass(self, tmp_path):
        from kicad_tools.cli.readiness_cmd import (
            EngineRun,
            FillRefillUnavailable,
            require_saved_fill_matches_refill,
        )

        board = make_board(tmp_path)
        pcb = board / "output" / PCB_NAME
        fake = FakeEngines(board)
        fake.refill = lambda _pcb: EngineRun(ok=False, detail="no kicad-cli")  # type: ignore[method-assign]
        # RuntimeError subclass: native_refill_board_04_7337 catches RuntimeError
        # and prints REFUSED, so an unavailable refill refuses the same way.
        assert issubclass(FillRefillUnavailable, RuntimeError)
        with pytest.raises(FillRefillUnavailable, match="no kicad-cli"):
            require_saved_fill_matches_refill(pcb, engines=fake)


def test_bundled_pcb_never_references_a_kiprjmod_model_missing_from_the_archive(tmp_path):
    """A ``${KIPRJMOD}`` 3D body travels in kicad_project.zip (Issue #7685)."""

    board = make_board(tmp_path)
    output = board / "output"
    pcb = output / PCB_NAME
    (output / "3dshapes").mkdir()
    body = output / "3dshapes" / "J2.wrl"
    body.write_text("#VRML V2.0 utf8\n")
    pcb.write_text(
        '(kicad_pcb (footprint "J2" (model "${KIPRJMOD}/3dshapes/J2.wrl")) '
        '(footprint "R1" (model "${KIPRJMOD}/3dshapes/absent.wrl")))\n'
    )
    manufacturing = output / "manufacturing"
    manufacturing.mkdir()
    with zipfile.ZipFile(manufacturing / "kicad_project.zip", "w") as zf:
        zf.writestr(pcb.name, pcb.read_bytes())
    options = ReadinessOptions(
        board_dir=board,
        pcb=pcb,
        schematic=None,
        project=None,
        manufacturer="jlcpcb",
        mode="pcb_only",
        output_dir=manufacturing,
        evidence_dir=output / "readiness",
    )

    assert any("3dshapes/J2.wrl" in p for p in readiness_cmd._verify_project_provenance(options))
    models = readiness_cmd._normalize_project_archive(options)
    # The manifest records the refs the packaging rewrote; verification needs that record.
    readiness_cmd._record_model_bundle(options, models)

    assert readiness_cmd._verify_project_provenance(options) == []
    with zipfile.ZipFile(manufacturing / "kicad_project.zip") as zf:
        assert zf.read("3dshapes/J2.wrl") == body.read_bytes()
        assert "3dshapes/absent.wrl" not in zf.namelist()


def _provenance_options(tmp_path, *, pcb_in_zip=True):

    board = make_board(tmp_path)
    output = board / "output"
    pcb = output / PCB_NAME
    pcb.write_text("(kicad_pcb)\n")
    (output / "fp-lib-table").write_text("(fp_lib_table)\n")
    (output / "local.pretty").mkdir()
    (output / "local.pretty" / "FP.kicad_mod").write_text("(footprint FP)\n")
    manufacturing = output / "manufacturing"
    manufacturing.mkdir()
    with zipfile.ZipFile(manufacturing / "kicad_project.zip", "w") as zf:
        if pcb_in_zip:
            zf.writestr(pcb.name, pcb.read_bytes())
    return ReadinessOptions(
        board_dir=board,
        pcb=pcb,
        schematic=None,
        project=None,
        manufacturer="jlcpcb",
        mode="pcb_only",
        output_dir=manufacturing,
        evidence_dir=output / "readiness",
    )


def test_provenance_hints_reexport_when_only_local_libraries_missing(tmp_path, monkeypatch):
    """Pre-#8727 bundles lack fp-lib-table / *.pretty; say to re-export (#8749)."""
    options = _provenance_options(tmp_path)
    lib = [
        options.pcb.parent / "fp-lib-table",
        options.pcb.parent / "local.pretty" / "FP.kicad_mod",
    ]
    monkeypatch.setattr(readiness_cmd, "_required_sources", lambda o: [o.pcb.resolve(), *lib])
    problems = readiness_cmd._verify_project_provenance(options)
    assert any("fp-lib-table is absent" in p for p in problems)
    assert any("local.pretty/FP.kicad_mod is absent" in p for p in problems)
    assert problems[-1] == readiness_cmd._PROJECT_LIB_REEXPORT_HINT
    assert "re-run kct export" in problems[-1]


def test_provenance_no_hint_when_board_file_missing(tmp_path, monkeypatch):
    options = _provenance_options(tmp_path, pcb_in_zip=False)
    lib = [options.pcb.parent / "fp-lib-table"]
    monkeypatch.setattr(readiness_cmd, "_required_sources", lambda o: [o.pcb.resolve(), *lib])
    problems = readiness_cmd._verify_project_provenance(options)
    assert any(f"{PCB_NAME} is absent" in p for p in problems)
    assert not any("re-run kct export" in p for p in problems)


def test_provenance_no_hint_when_library_bytes_differ(tmp_path, monkeypatch):
    options = _provenance_options(tmp_path)
    lib = options.pcb.parent / "fp-lib-table"
    with zipfile.ZipFile(options.output_dir / "kicad_project.zip", "a") as zf:
        zf.writestr("fp-lib-table", "(different)\n")
    monkeypatch.setattr(readiness_cmd, "_required_sources", lambda o: [o.pcb.resolve(), lib])
    problems = readiness_cmd._verify_project_provenance(options)
    assert any("differs from the checked source" in p for p in problems)
    assert not any("re-run kct export" in p for p in problems)


# ---------------------------------------------------------------------------
# Copper cleanup step (issue #8218)
# ---------------------------------------------------------------------------


def _cleanup_options(tmp_path, **kw):
    pcb = tmp_path / "b.kicad_pcb"
    pcb.write_text("not a pcb")
    return readiness_cmd.ReadinessOptions(
        board_dir=tmp_path,
        pcb=pcb,
        schematic=None,
        project=None,
        manufacturer="jlcpcb",
        mode="pcb_only",
        output_dir=tmp_path / "out",
        evidence_dir=tmp_path / "ev",
        **kw,
    )


def test_copper_cleanup_skip_is_recorded(tmp_path):
    record = readiness_cmd._copper_cleanup(_cleanup_options(tmp_path, skip_cleanup=True))
    assert record == {"copper_cleanup": "skipped"}


def test_copper_cleanup_runs_dedupe_and_records_counts(tmp_path, monkeypatch):
    from kicad_tools.schema import pcb as pcb_mod

    saved = []

    class _P:
        def dedupe_copper(self):
            return {"segments": 15, "vias": 1}

        def save(self, path):
            saved.append(path)

    monkeypatch.setattr(pcb_mod.PCB, "load", classmethod(lambda cls, p: _P()))
    monkeypatch.setattr(
        readiness_cmd, "_cleanup_prune_step", lambda o: {"status": "applied", "segments_removed": 4}
    )
    monkeypatch.setattr(
        readiness_cmd, "_cleanup_optimize_step", lambda o: {"status": "applied", "corners_after": 2}
    )
    monkeypatch.setattr(
        readiness_cmd, "_cleanup_redundant_step", lambda o: {"status": "not-needed", "findings": 0}
    )
    gen = readiness_cmd._copper_cleanup(_cleanup_options(tmp_path, operation="generate"))
    assert gen["removed"] == {"segments": 15, "vias": 1} and saved
    assert list(gen["steps"]) == ["dedupe", "redundant_copper", "prune", "optimize_traces"]
    assert gen["steps"]["prune"]["segments_removed"] == 4
    assert gen["steps"]["redundant_copper"]["status"] == "not-needed"
    saved.clear()
    ver = readiness_cmd._copper_cleanup(_cleanup_options(tmp_path))
    assert ver["copper_cleanup"] == "verify-count-only" and not saved


def test_copper_cleanup_step_failure_is_recorded(tmp_path, monkeypatch):
    from kicad_tools.schema import pcb as pcb_mod

    class _P:
        def dedupe_copper(self):
            return {"segments": 0, "vias": 0}

        def save(self, path):
            pass

    def boom(options):
        raise RuntimeError("no kicad-cli")

    monkeypatch.setattr(pcb_mod.PCB, "load", classmethod(lambda cls, p: _P()))
    monkeypatch.setattr(readiness_cmd, "_cleanup_prune_step", boom)
    monkeypatch.setattr(readiness_cmd, "_cleanup_optimize_step", lambda o: {"status": "applied"})
    rec = readiness_cmd._copper_cleanup(_cleanup_options(tmp_path, operation="generate"))
    assert rec["steps"]["prune"] == {"status": "failed", "detail": "no kicad-cli"}
    assert rec["removed"] == {"segments": 0, "vias": 0}  # 0 is a valid result


# --- issue #10667: the verified redundant-copper repair is a cleanup step --


def _rule_module():
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "kct_rule_tests_10667_readiness",
        Path(__file__).with_name("test_validate_redundant_copper.py"),
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _redundant_board(path: Path, segments) -> Path:
    """Write ``segments`` to ``path`` (the options' board, already built)."""
    body = "".join(
        f"  (segment (start {s.start[0]} {s.start[1]}) (end {s.end[0]} {s.end[1]}) "
        f'(width {s.width}) (layer "{s.layer}") (net {s.net_number}) '
        f'(uuid "s{index:04d}-0000-4000-8000-000000000000"))\n'
        for index, s in enumerate(segments)
    )
    path.write_text(
        '(kicad_pcb (version 20240108) (generator "test")\n'
        '  (net 0 "") (net 1 "PWR")\n' + body + ")\n"
    )
    return path


def _staircase(module) -> list:
    return [
        module._Seg(a, b, width=2.6, net_name="PWR")
        for a, b in zip(module._STAIR_PTS, module._STAIR_PTS[1:], strict=False)
    ]


def _tier1_options(tmp_path, segments) -> ReadinessOptions:
    """Tier-1 options whose board holds ``segments``.

    The tier-1 profile, as Board 03 runs: the plain ``jlcpcb`` profile adds
    the fab-view slit oracle, which fails closed on a board with no declared
    stackup and reports no staircase at all.
    """
    options = replace(_cleanup_options(tmp_path), manufacturer="jlcpcb-tier1")
    _redundant_board(options.pcb, segments)
    return options


def _staircase_board(path: Path) -> Path:
    return _redundant_board(path, _staircase(_rule_module()))


def _sharp_corner_board(path: Path) -> Path:
    """A 45-degree fold-back: a 0.3 mm track doubling back at 45 degrees."""
    module = _rule_module()
    return _redundant_board(
        path,
        [
            module._Seg((0, 0), (4, 0), width=0.3),
            module._Seg((4, 0), (3.4, 0.6), width=0.3),
        ],
    )


# --- a cleanup pass is kept only when it adds no finding (Issue #10667) -------


def test_avoidable_copper_counts_both_rules(tmp_path):
    clean = _redundant_board(tmp_path / "clean.kicad_pcb", [_rule_module()._Seg((0, 0), (5, 0))])
    assert readiness_cmd._avoidable_copper(clean, "jlcpcb-tier1") == (frozenset(), {})
    staircase = _staircase_board(tmp_path / "stair.kicad_pcb")
    sharp, redundant = readiness_cmd._avoidable_copper(staircase, "jlcpcb-tier1")
    assert not sharp and redundant.total() == 1
    # The plain JLCPCB profile requires a stackup for the slit check. This
    # board has none, so that profile cannot offer the staircase shortcut.
    assert readiness_cmd._avoidable_copper(staircase, "jlcpcb") == (frozenset(), {})
    sharp, redundant = readiness_cmd._avoidable_copper(
        _sharp_corner_board(tmp_path / "fold.kicad_pcb"), "jlcpcb-tier1"
    )
    assert len(sharp) == 1 and not redundant


def test_cleanup_pass_that_replaces_a_sharp_corner_at_a_new_site_is_put_back(tmp_path):
    """PR #10698 regression: removing one sharp corner while introducing a new
    one at another coordinate keeps the total unchanged, so site identity must
    reject the step."""
    module = _rule_module()
    options = _tier1_options(
        tmp_path,
        [
            module._Seg((0, 0), (4, 0), width=0.3),
            module._Seg((4, 0), (3.4, 0.6), width=0.3),
        ],
    )
    before = options.pcb.read_bytes()
    moved = _redundant_board(
        tmp_path / "moved.kicad_pcb",
        [
            module._Seg((0, 0), (6, 0), width=0.3),
            module._Seg((6, 0), (5.4, 0.6), width=0.3),
        ],
    ).read_bytes()

    def replaces_corner(options):
        options.pcb.write_bytes(moved)
        return {"status": "applied", "segments_removed": 1}

    record = readiness_cmd._guarded_cleanup_step(options, replaces_corner)
    assert record["status"] == "not-applied"
    assert record["detail"] == "would introduce 1 sharp_trace_corner finding(s)"
    assert options.pcb.read_bytes() == before


def test_cleanup_pass_that_adds_a_sharp_corner_is_put_back(tmp_path):
    """Prune/optimize verify with native DRC, which accepts an explicit acute
    junction; the board goes back and the step is recorded, not silently kept."""
    options = _tier1_options(tmp_path, [_rule_module()._Seg((0, 0), (5, 0))])
    before = options.pcb.read_bytes()
    worse = _sharp_corner_board(tmp_path / "worse.kicad_pcb").read_bytes()

    def dirty(options):
        options.pcb.write_bytes(worse)
        return {"status": "applied", "segments_removed": 3}

    record = readiness_cmd._guarded_cleanup_step(options, dirty)
    assert record["status"] == "not-applied"
    assert record["detail"] == "would introduce 1 sharp_trace_corner finding(s)"
    assert record["segments_removed"] == 3  # what it would have done
    assert options.pcb.read_bytes() == before


def test_cleanup_pass_that_removes_a_finding_is_kept(tmp_path):
    options = _tier1_options(tmp_path, _staircase(_rule_module()))

    def improves(options):
        options.pcb.write_bytes(
            _redundant_board(
                tmp_path / "clean.kicad_pcb", [_rule_module()._Seg((24, 10), (30, 10))]
            ).read_bytes()
        )
        return {"status": "applied", "segments_removed": 7}

    record = readiness_cmd._guarded_cleanup_step(options, improves)
    assert record == {"status": "applied", "segments_removed": 7}


def test_cleanup_rejects_a_staircase_that_replaces_a_covered_finding(tmp_path):
    module = _rule_module()
    options = _tier1_options(tmp_path, [module._Seg((0, 0), (10, 0)), module._Seg((2, 0), (5, 0))])
    before = options.pcb.read_bytes()

    def replace_covered_with_staircase(options):
        _staircase_board(options.pcb)
        return {"status": "applied"}

    record = readiness_cmd._guarded_cleanup_step(options, replace_covered_with_staircase)
    assert record["status"] == "not-applied"
    assert record["detail"] == "would introduce 1 redundant_copper finding(s)"
    assert options.pcb.read_bytes() == before


def test_cleanup_pass_that_only_trades_findings_is_put_back(tmp_path):
    options = _tier1_options(tmp_path, [_rule_module()._Seg((0, 0), (5, 0))])
    options.pcb.write_bytes(_sharp_corner_board(tmp_path / "fold.kicad_pcb").read_bytes())
    before = options.pcb.read_bytes()

    def trades(options):
        options.pcb.write_bytes(_staircase_board(tmp_path / "stair.kicad_pcb").read_bytes())
        return {"status": "applied"}

    record = readiness_cmd._guarded_cleanup_step(options, trades)
    assert record["status"] == "not-applied"
    assert "1 redundant_copper" in record["detail"]
    assert options.pcb.read_bytes() == before


def test_cleanup_guard_keeps_the_step_when_the_rules_cannot_run(tmp_path, monkeypatch):
    options = _tier1_options(tmp_path, [_rule_module()._Seg((0, 0), (5, 0))])
    monkeypatch.setattr(readiness_cmd, "_avoidable_copper", lambda path, manufacturer: None)
    record = readiness_cmd._guarded_cleanup_step(options, lambda o: {"status": "applied", "x": 1})
    assert record == {"status": "applied", "x": 1}


def test_cleanup_guard_leaves_a_step_that_did_not_apply_alone(tmp_path):
    options = _tier1_options(tmp_path, [_rule_module()._Seg((0, 0), (5, 0))])
    record = readiness_cmd._guarded_cleanup_step(
        options, lambda o: {"status": "not-applied", "detail": "unverified"}
    )
    assert record == {"status": "not-applied", "detail": "unverified"}


def test_copper_cleanup_guards_prune_and_optimize_but_not_the_verified_repair(
    tmp_path, monkeypatch
):
    """The verified repair sees the original covering tracks before either guarded pass."""
    from kicad_tools.schema import pcb as pcb_mod

    class _P:
        def dedupe_copper(self):
            return {"segments": 0, "vias": 0}

        def save(self, path):
            pass

    monkeypatch.setattr(pcb_mod.PCB, "load", classmethod(lambda cls, p: _P()))
    guarded: list[str] = []
    monkeypatch.setattr(
        readiness_cmd,
        "_guarded_cleanup_step",
        lambda o, step: guarded.append(step.__name__) or {"status": "applied"},
    )
    monkeypatch.setattr(
        readiness_cmd, "_cleanup_redundant_step", lambda o: {"status": "not-needed"}
    )
    record = readiness_cmd._copper_cleanup(_cleanup_options(tmp_path, operation="generate"))
    assert guarded == ["_cleanup_prune_step", "_cleanup_optimize_step"]
    assert list(record["steps"]) == ["dedupe", "redundant_copper", "prune", "optimize_traces"]


def test_cleanup_redundant_step_is_skipped_when_nothing_is_left_to_repair(tmp_path, monkeypatch):
    """The pre-check is one rule run; the repair is a mask assessment and a
    native DRC per round, so a clean board never pays for it."""
    options = _tier1_options(tmp_path, [_rule_module()._Seg((0, 0), (5, 0))])
    monkeypatch.setattr(
        "kicad_tools.cli.fix_drc_cmd.main", lambda argv: pytest.fail("fix-drc must not run")
    )
    record = readiness_cmd._cleanup_redundant_step(options)
    assert record == {"status": "not-needed", "findings": 0}


def _stub_fix_drc(monkeypatch, rc: int, doc):
    from kicad_tools.cli import fix_drc_cmd

    calls: list[list[str]] = []

    def fake(argv: list[str]) -> int:
        calls.append(list(argv))
        print(json.dumps(doc) if doc is not None else "fix-drc: unreadable")
        return rc

    monkeypatch.setattr(fix_drc_cmd, "main", fake)
    return calls


def test_cleanup_redundant_step_reads_the_json_not_the_exit_status(tmp_path, monkeypatch):
    """``fix-drc`` exits 2 on a board with any warning outside the category;
    the step is judged by the findings it left, not by that exit."""
    options = _tier1_options(tmp_path, _staircase(_rule_module()))
    calls = _stub_fix_drc(
        monkeypatch, 2, {"redundant_copper": {"violations": 1, "repaired": 1, "unrepaired": []}}
    )
    record = readiness_cmd._cleanup_redundant_step(options)
    assert record == {"status": "applied", "findings": 1, "repaired": 1, "unrepaired": 0}
    (argv,) = calls
    assert argv[:5] == [str(options.pcb), "--only", "redundant-copper", "--mfr", "jlcpcb-tier1"]
    assert "--format" in argv and "json" in argv and "--quiet" not in argv


def test_cleanup_redundant_step_records_what_could_not_be_cleared(tmp_path, monkeypatch):
    options = _tier1_options(tmp_path, _staircase(_rule_module()))
    _stub_fix_drc(
        monkeypatch,
        2,
        {
            "redundant_copper": {
                "violations": 1,
                "repaired": 0,
                "unrepaired": [
                    {"rule": "redundant_copper_staircase", "reason": "new_track_dangling"}
                ],
            }
        },
    )
    record = readiness_cmd._cleanup_redundant_step(options)
    assert record["status"] == "partial"
    assert record["detail"] == "new_track_dangling=1"
    assert record["unrepaired"] == 1


def test_cleanup_redundant_step_records_a_failed_run(tmp_path, monkeypatch):
    options = _tier1_options(tmp_path, _staircase(_rule_module()))
    _stub_fix_drc(monkeypatch, 4, None)
    record = readiness_cmd._cleanup_redundant_step(options)
    assert record["status"] == "failed"
    assert "unreadable" in record["detail"]


# --- issue #9747: cleanup prune uses the sidecar the check gate loads ------


def _doubled_bar_fixture(directory: Path, *, sidecar: float | None = 13.4) -> Path:
    from tests.test_prune_current_paths_sidecar_9747 import _doubled_bar_board

    return _doubled_bar_board(directory, sidecar=sidecar)


def _prune_step_options(board_dir: Path, **kw) -> readiness_cmd.ReadinessOptions:
    return readiness_cmd.ReadinessOptions(
        board_dir=board_dir,
        pcb=board_dir / "b.kicad_pcb",
        schematic=None,
        project=None,
        manufacturer="jlcpcb",
        mode="pcb_only",
        output_dir=board_dir / "out",
        evidence_dir=board_dir / "ev",
        operation="generate",
        **kw,
    )


def test_cleanup_prune_step_feeds_prune_the_check_gates_sidecar(tmp_path, monkeypatch):
    """The prune step keeps a doubled power bar: same declarations as Gate 1."""
    import kicad_tools.pcb_prune as pp

    pcb = _doubled_bar_fixture(tmp_path / "board")
    captured: dict = {}
    real = pp.prune_board

    def spy(pcb_path, **kwargs):
        captured.update(kwargs)
        return real(pcb_path, **kwargs)

    monkeypatch.setattr(pp, "prune_board", spy)

    record = readiness_cmd._cleanup_prune_step(_prune_step_options(pcb.parent))

    assert record == {"status": "applied", "segments_removed": 0, "ends_snapped": 0}
    assert captured["declared_nets"] == {"PWR"}
    assert captured["required_widths"]["PWR"]["F.Cu"] == pytest.approx(10.7719, rel=1e-3)
    assert captured["current_paths"] and captured["current_paths"][0].net_name == "PWR"
    assert captured["wide"] is None  # net-relative, like a plain `pcb prune`


def test_cleanup_prune_step_honours_check_args_resolution(tmp_path, monkeypatch):
    """An explicit --current-paths in check_args wins; --no-current-paths wins too."""
    import kicad_tools.pcb_prune as pp

    pcb = _doubled_bar_fixture(tmp_path / "board")
    low = tmp_path / "low.json"
    from tests.test_prune_current_paths_sidecar_9747 import _write_sidecar

    _write_sidecar(low, 1.0)
    captured: dict = {}
    real = pp.prune_board

    def spy(pcb_path, **kwargs):
        captured.update(kwargs)
        board, result = real(pcb_path, verify_drc=False, **kwargs)
        return board, readiness_cmd.replace(result, drc_verified=True, accepted=[])

    monkeypatch.setattr(pp, "prune_board", spy)

    readiness_cmd._cleanup_prune_step(
        _prune_step_options(pcb.parent, check_args=("--current-paths", str(low)))
    )
    assert captured["declared_nets"] == {"PWR"}
    assert captured["required_widths"]["PWR"]["F.Cu"] < 5.5  # the 1 A explicit file won

    readiness_cmd._cleanup_prune_step(
        _prune_step_options(pcb.parent, check_args=("--no-current-paths",))
    )
    assert captured["declared_nets"] is None  # suppressed: prune without declarations
    assert captured["current_paths"] == []


def test_cleanup_prune_step_records_malformed_sidecar_as_failure(tmp_path):
    """`kct check` only warns on a malformed sidecar; the cleanup step must
    record a prune failure instead of pruning blind and failing the gate."""
    pcb = _doubled_bar_fixture(tmp_path / "board")
    (pcb.parent / "current_paths.json").write_text("{not json")

    record = readiness_cmd._copper_cleanup(_prune_step_options(pcb.parent))

    assert record["steps"]["prune"]["status"] == "failed"
    assert "current_paths.json" in record["steps"]["prune"]["detail"]


# --- issue #9747: Gate 1 blames its own cleanup, not the board --------------


_AMP_ERROR = {
    "rule_id": "path_ampacity",
    "severity": "error",
    "location": [10.5, 3.2],
    "message": "trace on B.Cu too narrow: width 5.5mm, requires 10.8mm",
}


class _AttributionEngines(Engines):
    """``kct check`` stand-in dispatching on which board is being checked."""

    def __init__(self, *, gate=(), pre=(), post=(), snapshot_ok=True):
        self.reports = {"gate": list(gate), "pre": list(pre), "post": list(post)}
        self.snapshot_ok = snapshot_ok
        self.snapshot_extras: list[list[str]] = []

    def kct_check(self, pcb, mfr, report_path, extra):
        name = Path(pcb).name
        if name.startswith(".kct-pre-cleanup-"):
            which, errors = "pre", self.reports["pre"]
        elif name.startswith(".kct-post-cleanup-"):
            which, errors = "post", self.reports["post"]
            self.snapshot_extras.append(list(extra))
        else:
            which, errors = "gate", self.reports["gate"]
        if which != "gate" and not self.snapshot_ok:
            return EngineRun(ok=False, detail="snapshot check exploded")
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(
            json.dumps(
                {
                    "file": str(pcb),
                    "summary": {"errors": len(errors)},
                    "violations": [dict(v) for v in errors],
                    "meta_checks": {},
                }
            )
        )
        return EngineRun(ok=True, detail="kct check <pcb>", returncode=1 if errors else 0)


def _attribution_setup(tmp_path: Path, *, check_args: tuple[str, ...] = ()):
    board = tmp_path / "board"
    board.mkdir()
    pcb = board / "b.kicad_pcb"
    pcb.write_text("(kicad_pcb staged)\n")
    (board / "current_paths.json").write_text('{"paths": []}')
    pre = board.parent / ".kct-pre-cleanup-b.kicad_pcb"
    post = board.parent / ".kct-post-cleanup-b.kicad_pcb"
    pre.write_text(pcb.read_text())
    post.write_text(pcb.read_text())
    options = _prune_step_options(board, check_args=check_args)
    options = readiness_cmd.replace(options, operation="generate")
    return options, pre, post


def test_gate_kct_check_blames_cleanup_for_candidate_only_findings(tmp_path):
    options, pre, post = _attribution_setup(tmp_path)
    engines = _AttributionEngines(gate=[_AMP_ERROR], pre=[], post=[_AMP_ERROR])

    outcome, _ = readiness_cmd._gate_kct_check(options, engines, pre_cleanup=pre, post_cleanup=post)

    assert outcome.status == readiness_cmd.FAILED
    assert outcome.blockers
    assert any("copper_cleanup" in b and "--skip-cleanup" in b for b in outcome.blockers)
    assert any("path_ampacity at 10.50/3.20" in b for b in outcome.blockers)
    # The snapshot checks ran with the same sidecar resolution as Gate 1.
    assert engines.snapshot_extras == [
        ["--current-paths", str(options.board_dir / "current_paths.json")]
    ]


def test_gate_kct_check_leaves_pre_existing_findings_on_the_board(tmp_path):
    options, pre, post = _attribution_setup(tmp_path)
    engines = _AttributionEngines(gate=[_AMP_ERROR], pre=[_AMP_ERROR], post=[_AMP_ERROR])

    outcome, _ = readiness_cmd._gate_kct_check(options, engines, pre_cleanup=pre, post_cleanup=post)

    assert outcome.status == readiness_cmd.FAILED
    assert all("copper_cleanup" not in b for b in outcome.blockers)


def test_gate_kct_check_does_not_blame_cleanup_for_later_step_findings(tmp_path):
    """A finding that appears only after the cleanup steps (assembly prep,
    refill) belongs to those steps, not to copper_cleanup."""
    options, pre, post = _attribution_setup(tmp_path)
    engines = _AttributionEngines(gate=[_AMP_ERROR], pre=[], post=[])

    outcome, _ = readiness_cmd._gate_kct_check(options, engines, pre_cleanup=pre, post_cleanup=post)

    assert outcome.status == readiness_cmd.FAILED
    assert all("copper_cleanup" not in b for b in outcome.blockers)


def test_gate_kct_check_skips_attribution_when_comparison_cannot_run(tmp_path):
    options, pre, post = _attribution_setup(tmp_path)
    engines = _AttributionEngines(gate=[_AMP_ERROR], pre=[], post=[_AMP_ERROR])
    engines.snapshot_ok = False

    outcome, _ = readiness_cmd._gate_kct_check(options, engines, pre_cleanup=pre, post_cleanup=post)

    assert outcome.status == readiness_cmd.FAILED
    assert all("copper_cleanup" not in b for b in outcome.blockers)


def test_gate_kct_check_skips_attribution_without_snapshots(tmp_path):
    options, _, _ = _attribution_setup(tmp_path)
    engines = _AttributionEngines(gate=[_AMP_ERROR], pre=[], post=[_AMP_ERROR])

    outcome, _ = readiness_cmd._gate_kct_check(options, engines)

    assert outcome.status == readiness_cmd.FAILED
    assert all("copper_cleanup" not in b for b in outcome.blockers)


def test_trace_quality_rule_classifier():
    f = readiness_cmd.is_trace_quality_rule
    assert f("redundant_copper_detour") and f("via_dangling")
    assert not f("silk_overlap")


def _review(tmp_path, ack=None):
    report = {
        "violations": [
            {"severity": "warning", "rule_id": "redundant_copper_detour"},
            {"severity": "warning", "rule_id": "via_dangling"},
        ]
    }
    opts = _cleanup_options(tmp_path, ack_trace_quality=ack or {})
    return readiness_cmd._gate_warning_review(opts, report)[0]


def test_trace_quality_unacknowledged_refuses(tmp_path):
    outcome = _review(tmp_path)
    assert outcome.status == readiness_cmd.FAILED
    assert "redundant_copper_detour=1" in outcome.detail and "via_dangling=1" in outcome.detail


def test_trace_quality_acknowledged_with_reason_passes(tmp_path):
    outcome = _review(
        tmp_path, {"redundant_copper_detour": "intentional length match", "via_dangling": "stitch"}
    )
    assert outcome.status == readiness_cmd.PASSED


def test_optimize_stackup_defaults_from_board_and_project(tmp_path):
    from kicad_tools.cli.optimize_cmd import resolve_board_stackup

    pcb = tmp_path / "b.kicad_pcb"
    pcb.write_text("not a pcb")
    assert resolve_board_stackup(pcb) == (2, 1.0)  # unreadable: historical defaults
    (tmp_path / "b.kicad_pro").write_text('{"meta": {"copper_oz": 2.0}}')
    assert resolve_board_stackup(pcb) == (2, 2.0)


def test_optimize_stackup_reports_provenance(tmp_path):
    from kicad_tools.cli.optimize_cmd import resolve_board_stackup_with_source

    pcb = tmp_path / "b.kicad_pcb"
    pcb.write_text("not a pcb")
    layers, oz, src = resolve_board_stackup_with_source(pcb)
    assert (layers, oz) == (2, 1.0)
    assert src == {"layers": "default (undetermined)", "copper_oz": "default (undetermined)"}
    # Project metadata supplies weight only; layers stay undetermined.
    (tmp_path / "b.kicad_pro").write_text('{"meta": {"copper_oz": 2.0}}')
    _, oz, src = resolve_board_stackup_with_source(pcb)
    assert oz == 2.0
    assert src == {"layers": "default (undetermined)", "copper_oz": "board"}


def test_optimize_stackup_readable_board_reports_board(tmp_path):
    from kicad_tools.cli.optimize_cmd import resolve_board_stackup_with_source

    pcb = tmp_path / "b.kicad_pcb"
    pcb.write_text(
        '(kicad_pcb (version 20240108) (generator "t") '
        '(layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user)))'
    )
    layers, _, src = resolve_board_stackup_with_source(pcb)
    assert layers == 2
    assert src["layers"] == "board"


def test_baseline_counts_use_baseline_report_when_findings_resolved(tmp_path, capsys):
    """Issue #8673: previous count comes from the baseline, not current - introduced."""
    board = make_board(tmp_path)
    prev = _make_baseline(tmp_path)
    # Baseline: 14 silk_over_copper + 3 trace_width_advisory (resolved in new run).
    # Current: 16 silk_over_copper -> true transition is 14 -> 16.
    fake = _baseline_engines(
        board,
        {"silk_over_copper": 16},
        {"silk_over_copper": 14, "trace_width_advisory": 3},
    )

    run(board, fake, "--baseline", str(prev), "--ack-warnings", "silk_over_copper")

    readme = (board / "output" / "manufacturing" / "README.txt").read_text()
    assert "silk_over_copper: +2 (14 -> 16)" in readme
    assert "silk_over_copper: +2 (14 -> 16)" in capsys.readouterr().out


def test_output_outside_board_dir_is_refused_early(tmp_path, capsys):
    board = make_board(tmp_path)
    fake = FakeEngines(board)
    elsewhere = tmp_path / "elsewhere"

    code = readiness_cmd.main(
        [str(board), "--mfr", "jlcpcb", "--generate", "--output", str(elsewhere)],
        engines=fake.bundle(),
    )

    assert code == 2
    assert "--output must be inside the board directory" in capsys.readouterr().err
    assert not elsewhere.exists()
    assert fake.calls == []


def test_output_outside_board_dir_json_envelope(tmp_path, capsys):
    board = make_board(tmp_path)
    fake = FakeEngines(board)

    code = readiness_cmd.main(
        [
            str(board),
            "--mfr",
            "jlcpcb",
            "--generate",
            "--format",
            "json",
            "--output",
            str(tmp_path / "elsewhere"),
        ],
        engines=fake.bundle(),
    )

    payload = json.loads(capsys.readouterr().out)
    assert code == 2
    assert payload["success"] is False
    assert "--output must be inside the board directory" in payload["error"]


def test_output_inside_board_dir_still_runs(tmp_path, capsys):
    board = make_board(tmp_path)
    fake = FakeEngines(board)

    readiness_cmd.main(
        [
            str(board),
            "--mfr",
            "jlcpcb",
            "--generate",
            "--output",
            str(board / "output" / "manufacturing"),
        ],
        engines=fake.bundle(),
    )

    assert "--output must be inside" not in capsys.readouterr().err
    assert fake.calls  # gates ran


def test_output_not_named_manufacturing_is_refused_early(tmp_path, capsys):
    board = make_board(tmp_path)
    fake = FakeEngines(board)
    bad = board / "manufacturing_v32"

    code = readiness_cmd.main(
        [str(board), "--mfr", "jlcpcb", "--generate", "--output", str(bad)],
        engines=fake.bundle(),
    )

    assert code == 2
    assert "named 'manufacturing'" in capsys.readouterr().err
    assert not bad.exists()
    assert fake.calls == []


def test_output_not_named_manufacturing_json_error(tmp_path, capsys):
    board = make_board(tmp_path)
    fake = FakeEngines(board)

    code = readiness_cmd.main(
        [
            str(board),
            "--mfr",
            "jlcpcb",
            "--generate",
            "--format",
            "json",
            "--output",
            str(board / "manufacturing_v32") + "/",
        ],
        engines=fake.bundle(),
    )

    payload = json.loads(capsys.readouterr().out)
    assert code == 2
    assert payload["success"] is False
    assert "named 'manufacturing'" in payload["error"]
    assert fake.calls == []


def _run_output(board: Path, output: str, fake: FakeEngines, board_arg: Path | None = None) -> int:
    return readiness_cmd.main(
        [str(board_arg or board), "--mfr", "jlcpcb", "--generate", "--output", output],
        engines=fake.bundle(),
    )


def test_output_symlink_inside_board_pointing_outside_is_refused(tmp_path, capsys):
    board = make_board(tmp_path)
    fake = FakeEngines(board)
    outside = tmp_path / "outside"
    outside.mkdir()
    link = board / "escape"
    link.symlink_to(outside, target_is_directory=True)

    code = _run_output(board, str(link / "bundle"), fake)

    assert code == 2
    assert "--output must be inside the board directory" in capsys.readouterr().err
    assert not (outside / "bundle").exists()
    assert fake.calls == []


def test_output_real_path_accepted_when_board_given_via_symlink(tmp_path, capsys):
    board = make_board(tmp_path)
    fake = FakeEngines(board)
    board_link = tmp_path / "board-link"
    board_link.symlink_to(board, target_is_directory=True)

    _run_output(board, str(board / "output" / "manufacturing"), fake, board_arg=board_link)

    assert "--output must be inside" not in capsys.readouterr().err
    assert fake.calls  # gates ran


def test_output_relative_path_resolves_against_cwd(tmp_path, capsys, monkeypatch):
    board = make_board(tmp_path)
    fake = FakeEngines(board)
    monkeypatch.chdir(board)

    code = _run_output(board, "../escaped", fake)

    assert code == 2
    assert "--output must be inside the board directory" in capsys.readouterr().err
    assert fake.calls == []

    fake_ok = FakeEngines(board)
    _run_output(board, "output/manufacturing", fake_ok)
    assert "--output must be inside" not in capsys.readouterr().err
    assert fake_ok.calls


def test_output_sibling_with_board_name_prefix_is_refused(tmp_path, capsys):
    board = make_board(tmp_path)
    fake = FakeEngines(board)
    sibling = tmp_path / f"{board.name}-out"

    code = _run_output(board, str(sibling), fake)

    assert code == 2
    assert "--output must be inside the board directory" in capsys.readouterr().err
    assert not sibling.exists()
    assert fake.calls == []


# ---------------------------------------------------------------------------
# Issue #8727: declared BOM exemptions; sibling revisions are not dependencies
# ---------------------------------------------------------------------------

_EXEMPT_SPEC = (
    "kct_version: '1.0'\nproject:\n  name: t\n"
    "requirements:\n  manufacturing:\n    target_fab: jlcpcb\n"
    "bom_entries:\n- ref: D1\n  part: X\n  exempt: consigned\n  exempt_reason: owner supplies\n"
)


def test_declared_bom_exemption_is_honoured_and_listed(tmp_path):
    board = make_board(tmp_path)
    (board / "project.kct").write_text(_EXEMPT_SPEC)
    fake = FakeEngines(board, part_numbers={"R1": "C17630", "U1": "C8734", "D1": ""})

    code, report = run(board, fake)

    assert check_status(report, "bom") == "passed"
    detail = next(c["detail"] for c in report["checks"] if c["name"] == "bom")
    assert "1 declared exempt" in detail and "D1 (consigned: owner supplies)" in detail
    assert code == 0


def test_exemption_does_not_cover_other_blank_rows(tmp_path):
    board = make_board(tmp_path)
    (board / "project.kct").write_text(_EXEMPT_SPEC)
    fake = FakeEngines(board, part_numbers={"R1": "C17630", "U1": "TBD", "D1": ""})

    code, report = run(board, fake)

    assert code != 0
    assert check_status(report, "bom") == "failed"
    blocker = " ".join(report["blockers"])
    assert "U1" in blocker and "D1" not in blocker


def _spec_above_board(tmp_path: Path) -> Path:
    """The reporter's layout: ``project.kct`` one level above ``board_dir``."""
    board = make_board(tmp_path)
    (board / "project.kct").unlink()
    (tmp_path / "project.kct").write_text(_EXEMPT_SPEC)
    return board


def test_exemption_from_spec_above_board_dir_generate_8727(tmp_path):
    board = _spec_above_board(tmp_path)
    fake = FakeEngines(board, part_numbers={"R1": "C17630", "U1": "C8734", "D1": ""})

    code, report = run(board, fake)

    assert check_status(report, "bom") == "passed", report.get("blockers")
    detail = next(c["detail"] for c in report["checks"] if c["name"] == "bom")
    assert "D1 (consigned: owner supplies)" in detail
    assert str(tmp_path / "project.kct") in detail
    assert code == 0


def test_exemption_from_spec_above_board_dir_verify_8727(tmp_path):
    board = _spec_above_board(tmp_path)
    fake = FakeEngines(board, part_numbers={"R1": "C17630", "U1": "C8734", "D1": ""})
    assert run(board, fake)[0] == 0

    _code, report = _verify_report(board, FakeEngines(board, part_numbers=fake.part_numbers))

    assert check_status(report, "bom") == "passed", report.get("blockers")
    detail = next(c["detail"] for c in report["checks"] if c["name"] == "bom")
    assert "D1 (consigned: owner supplies)" in detail


def test_missing_spec_is_reported_not_silent_8727(tmp_path):
    board = make_board(tmp_path)
    (board / "project.kct").unlink()
    fake = FakeEngines(board, part_numbers={"R1": "C17630", "U1": "C8734", "D1": ""})

    code, report = run(board, fake)

    assert code != 0
    assert check_status(report, "bom") == "failed"
    detail = next(c["detail"] for c in report["checks"] if c["name"] == "bom")
    assert "D1" in detail and "no .kct spec found" in detail and "exemptions not applied" in detail
    # #8764: names the user's board directory, never the deleted staging dir.
    assert str(board) in detail and "kct-readiness-candidate" not in detail


def test_unloadable_spec_is_reported_not_silent_8727(tmp_path):
    board = make_board(tmp_path)
    (board / "project.kct").write_text("::: not a spec :::\n  - [\n")
    fake = FakeEngines(board, part_numbers={"R1": "C17630", "U1": "C8734", "D1": ""})

    code, report = run(board, fake)

    assert code != 0
    detail = next(c["detail"] for c in report["checks"] if c["name"] == "bom")
    assert "failed to load" in detail and "exemptions not applied" in detail


def test_real_project_zip_carries_local_footprint_library_and_skips_siblings_8727(tmp_path):
    """The real exporter zip (not the fake bundler) satisfies readiness provenance."""
    from kicad_tools.export.manufacturing import _create_project_zip

    board = make_board(tmp_path)
    output = board / "output"
    pcb = output / PCB_NAME
    (output / "mylib.pretty").mkdir()
    (output / "mylib.pretty" / "FP1.kicad_mod").write_text("(footprint FP1)\n")
    (output / "fp-lib-table").write_text(
        '(fp_lib_table (lib (name "mylib")(type "KiCad")'
        '(uri "${KIPRJMOD}/mylib.pretty")(options "")(descr "")))\n'
    )
    for name in ("demo_v25", "demo_v26"):
        (output / f"{name}.kicad_pro").write_text('{"board": {}}\n')
        (output / f"{name}.kicad_dru").write_text("(version 1)\n")
    (output / "demo_backup_2026-01-01.kicad_sch").write_text("(kicad_sch old)\n")

    manufacturing = output / "manufacturing"
    manufacturing.mkdir()
    _create_project_zip(pcb, manufacturing)
    with zipfile.ZipFile(manufacturing / "kicad_project.zip") as zf:
        names = set(zf.namelist())
    assert {"fp-lib-table", "mylib.pretty/FP1.kicad_mod"} <= names

    options = ReadinessOptions(
        board_dir=board,
        pcb=pcb,
        schematic=output / SCH_NAME,
        project=output / PRO_NAME,
        manufacturer="jlcpcb",
        mode="pcb_only",
        output_dir=manufacturing,
        evidence_dir=output / "readiness",
    )
    assert readiness_cmd._verify_project_provenance(options) == []
    required = {p.name for p in readiness_cmd._required_sources(options)}
    assert not required & {"demo_v25.kicad_pro", "demo_v26.kicad_dru"}
    assert "demo_backup_2026-01-01.kicad_sch" not in required


def test_project_zip_with_unresolved_project_path_8727(tmp_path, monkeypatch):
    """A relative or symlinked PCB path must not break table-derived members."""
    from kicad_tools.export.manufacturing import _create_project_zip

    real = tmp_path / "real"
    real.mkdir()
    (real / "mylib.pretty").mkdir()
    (real / "mylib.pretty" / "FP1.kicad_mod").write_text("(footprint FP1)\n")
    (real / "fp-lib-table").write_text(
        '(fp_lib_table (lib (name "mylib")(type "KiCad")'
        '(uri "${KIPRJMOD}/mylib.pretty")(options "")(descr "")))\n'
    )
    (real / "demo.kicad_pcb").write_text("(kicad_pcb)\n")
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    out = tmp_path / "out"
    out.mkdir()

    for pcb in (link / "demo.kicad_pcb", None):
        if pcb is None:
            monkeypatch.chdir(tmp_path)
            pcb = Path("real") / "demo.kicad_pcb"
        archive = _create_project_zip(pcb, out)
        with zipfile.ZipFile(archive) as zf:
            names = zf.namelist()
        assert len(names) == len(set(names))
        assert {"fp-lib-table", "mylib.pretty/FP1.kicad_mod", "demo.kicad_pcb"} <= set(names)


def test_outer_kct_readiness_forwards_merge_lcsc_from_8762(tmp_path):
    """``kct readiness --generate --merge-lcsc-from`` reaches the inner parser."""
    from unittest.mock import patch

    from kicad_tools.cli.commands.readiness import run_readiness_command
    from kicad_tools.cli.parser import create_parser

    seed = tmp_path / "bom_jlcpcb.csv"
    seed.write_text("Comment,Designator,Footprint,LCSC\n")
    args = create_parser().parse_args(
        ["readiness", str(tmp_path), "--generate", "--merge-lcsc-from", str(seed)]
    )
    with patch("kicad_tools.cli.readiness_cmd.main", return_value=0) as inner:
        assert run_readiness_command(args) == 0
    sub_argv = inner.call_args[0][0]
    assert sub_argv[sub_argv.index("--merge-lcsc-from") + 1] == str(seed)
