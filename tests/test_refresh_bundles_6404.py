"""``scripts/boards/refresh_bundles_6404.py``: refill, re-plot and re-pin stages (Issue #6404)."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import zipfile
from contextlib import nullcontext
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "boards" / "refresh_bundles_6404.py"

ZONE = """\t(zone
\t\t(net 1)
\t\t(net_name "GND")
\t\t(uuid "11111111-1111-1111-1111-111111111111")
\t\t(filled_polygon
\t\t\t(layer "In1.Cu")
\t\t\t(pts
\t\t\t\t(xy 0 0) (xy 1 0) (xy 1 1)
\t\t\t)
\t\t)
\t)
"""
PCB = "(kicad_pcb\n\t(version 20250114)\n\t(via (at 1 2) (net 1))\n" + ZONE + ")\n"


@pytest.fixture(scope="module")
def mod():
    spec = importlib.util.spec_from_file_location("refresh_bundles_6404_script", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_bundle_boards_agree_with_sibling_scripts(mod):
    for board in mod.BUNDLES:
        assert board in mod.rr.BOARDS
        assert board in mod.netclasses.BOARDS
        assert Path(mod.rr.BOARDS[board].routed_pcb).name == mod.netclasses.BOARDS[board][0]


def test_without_zones_cuts_only_zone_blocks(mod):
    stripped = mod.without_zones(PCB)
    assert "(zone" not in stripped
    assert "(via (at 1 2) (net 1))" in stripped
    assert mod.zone_blocks(PCB) == [ZONE.strip()]


def test_tokens_ignore_formatting_only(mod):
    reformatted = ZONE.replace("\n\t\t\t\t", " ").replace("\t", "  ")
    assert mod._tokens(ZONE) == mod._tokens(reformatted)
    assert mod._tokens(ZONE) != mod._tokens(ZONE.replace("(xy 1 1)", "(xy 1 2)"))


def _staged(tmp_path: Path) -> tuple[Path, object]:
    board = tmp_path / "99-fake"
    (board / "output").mkdir(parents=True)
    (board / "output" / "board_routed.kicad_pcb").write_text(PCB)
    return board, type("Cfg", (), {"routed_pcb": "output/board_routed.kicad_pcb"})()


def _fake_refill(mod, monkeypatch, transform):
    def refill(pcb: Path) -> None:
        pcb.write_text(transform(pcb.read_text()))

    monkeypatch.setattr(mod.netclasses, "refill_zones_in_place", refill)
    monkeypatch.setattr(mod, "fill_areas", lambda pcb: {"In1.Cu": 0.5})


def test_refill_keeps_pcb_bytes_when_fills_are_current(mod, tmp_path, monkeypatch):
    board, cfg = _staged(tmp_path)
    # kicad-cli re-serializes the zone; the fill itself is unchanged.
    _fake_refill(mod, monkeypatch, lambda t: t.replace("\n\t\t\t\t(xy", " (xy"))
    record = mod.stage_refill(board, cfg)
    assert (board / cfg.routed_pcb).read_text() == PCB
    assert record["changed"] is False and record["fill_identical"] is True
    assert record["before_sha256"] == record["after_sha256"]
    assert record["deltas_mm2"] == {"In1.Cu": 0.0}


def test_refill_replaces_stale_fills(mod, tmp_path, monkeypatch):
    board, cfg = _staged(tmp_path)
    _fake_refill(mod, monkeypatch, lambda t: t.replace("(xy 1 1)", "(xy 0.9 0.9)"))
    record = mod.stage_refill(board, cfg)
    assert "(xy 0.9 0.9)" in (board / cfg.routed_pcb).read_text()
    assert record["changed"] is True
    assert record["before_sha256"] != record["after_sha256"]


def test_refill_refuses_edits_outside_zone_blocks(mod, tmp_path, monkeypatch):
    board, cfg = _staged(tmp_path)
    _fake_refill(mod, monkeypatch, lambda t: t.replace("(at 1 2)", "(at 1 3)"))
    with pytest.raises(mod.GateFailure, match="outside its \\(zone"):
        mod.stage_refill(board, cfg)
    assert (board / cfg.routed_pcb).read_text() == PCB


def _zone_clearance() -> dict:
    return {
        "type": "clearance",
        "severity": "error",
        "items": [
            {"description": "Via [+3V3_A] on F.Cu - B.Cu"},
            {"description": "Zone [GND] on In1.Cu, priority 0"},
        ],
    }


def test_saved_fill_findings_count_zone_clearance(mod):
    report = {
        "violations": [
            _zone_clearance(),
            {"type": "silk_overlap", "severity": "warning", "items": []},
        ],
        "unconnected_items": [{}],
    }
    assert mod.saved_fill_findings(report) == {
        "errors": 1,
        "zone_clearance": 1,
        "unconnected": 1,
    }
    assert mod.saved_fill_findings({"violations": [], "unconnected_items": []}) == {
        "errors": 0,
        "zone_clearance": 0,
        "unconnected": 0,
    }


def _fake_drc(mod, monkeypatch, violations: list[dict]) -> None:
    def run(cmd, **_):
        out = Path(cmd[cmd.index("--output") + 1])
        out.write_text(json.dumps({"violations": violations, "unconnected_items": []}))
        # The gate omits --exit-code-violations, so real kicad-cli exits 0 on findings.
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(mod, "run", run)


def _fake_board(root: Path) -> Path:
    board = root / "99-fake"
    mfg = board / "output" / "manufacturing"
    mfg.mkdir(parents=True)
    (board / "output" / "board.kicad_sch").write_text("sch")
    (board / "output" / "board_routed.kicad_pcb").write_text(PCB)
    with zipfile.ZipFile(mfg / "kicad_project.zip", "w") as z:
        z.writestr("board_routed.kicad_pcb", "old pcb")
    (mfg / "manifest.json").write_text(json.dumps({"version": "1.0", "files": {}}) + "\n")
    (board / "output" / "readiness.json").write_text(
        json.dumps({"status": "ready", "blockers": [], "metrics": {}, "inputs": {}}) + "\n"
    )
    return board


def test_stale_saved_fills_publish_nothing(mod, tmp_path, monkeypatch):
    """The no-refill DRC gate refuses a board whose saved fills fail native DRC."""
    board = _fake_board(tmp_path)
    before = {p: p.read_bytes() for p in board.rglob("*") if p.is_file()}
    monkeypatch.setitem(
        mod.rr.BOARDS,
        board.name,
        mod.rr.BoardConfig(
            routed_pcb="output/board_routed.kicad_pcb",
            schematic="output/board.kicad_sch",
            tier="jlcpcb",
            erc=(),
            archives=(("output/manufacturing/kicad_project.zip", ("output",)),),
        ),
    )
    monkeypatch.setitem(mod.BUNDLES, board.name, mod.BundleConfig(manufacturer="jlcpcb"))
    monkeypatch.setattr(
        mod,
        "stage_refill",
        lambda staged, cfg: {"changed": False, "fill_identical": True},
    )
    _fake_drc(mod, monkeypatch, [_zone_clearance()])

    def must_not_replot(*_):
        raise AssertionError("re-plotted from stale fills")

    monkeypatch.setattr(mod, "stage_replot", must_not_replot)
    with pytest.raises(mod.GateFailure, match="saved zone fills fail native DRC"):
        mod.refresh_bundle(board, "2026-10-13T00:00:00+00:00")
    assert {p: p.read_bytes() for p in board.rglob("*") if p.is_file()} == before


def test_clean_saved_fills_pass_the_gate(mod, tmp_path, monkeypatch):
    board, cfg = _staged(tmp_path)
    _fake_drc(mod, monkeypatch, [])
    report = json.loads(mod.gate_saved_fill_drc(board, cfg))
    assert report["violations"] == []


def test_archive_is_current(mod, tmp_path):
    (tmp_path / "a.txt").write_text("a")
    archive = tmp_path / "x.zip"
    mod.rr.write_deterministic_zip(archive, {"a.txt": b"a"})
    assert mod.archive_is_current(archive, [tmp_path])
    (tmp_path / "a.txt").write_text("changed")
    assert not mod.archive_is_current(archive, [tmp_path])
    mod.rr.write_deterministic_zip(archive, {"missing.txt": b"m"})
    assert not mod.archive_is_current(archive, [tmp_path])


def test_archive_is_current_requires_pinned_members_with_their_bytes(mod, tmp_path):
    (tmp_path / "a.txt").write_text("a")
    archive = tmp_path / "x.zip"
    mod.rr.write_deterministic_zip(archive, {"a.txt": b"a"})
    assert not mod.archive_is_current(archive, [tmp_path], pinned={"map.json": b"m"})
    mod.rr.write_deterministic_zip(archive, {"a.txt": b"a", "map.json": b"old"})
    assert not mod.archive_is_current(archive, [tmp_path], pinned={"map.json": b"m"})
    mod.rr.write_deterministic_zip(archive, {"a.txt": b"a", "map.json": b"m"})
    # A pinned member is never looked up under the search roots.
    assert mod.archive_is_current(archive, [tmp_path], pinned={"map.json": b"m"})


def _legacy_project(tmp_path, mod):
    """Board 06's shape: checked-basename project archive, no map member (Issue #10637)."""
    board = tmp_path / "06-diffpair-test"
    out = board / "output"
    out.mkdir(parents=True)
    for name, data in {
        "board.kicad_sch": b"sch",
        "board_routed.kicad_pcb": b"routed",
        "board_routed.kicad_pro": b"pro",
        "board_routed.kicad_dru": b"dru",
        "net_class_map.json": b'{"selected": true}',
    }.items():
        (out / name).write_bytes(data)
    cfg = mod.rr.BoardConfig(
        routed_pcb="output/board_routed.kicad_pcb",
        schematic="output/board.kicad_sch",
        tier="jlcpcb",
        erc=(),
        archives=(("output/kicad_project.zip", ("output",)),),
    )
    return board, out, cfg


def test_legacy_project_archive_gains_the_selected_map(mod, tmp_path):
    board, out, cfg = _legacy_project(tmp_path, mod)
    members = {
        "board_routed.kicad_pcb": b"routed",
        "board_routed.kicad_pro": b"pro",
        "board_routed.kicad_dru": b"dru",
    }
    archive = out / "kicad_project.zip"
    mod.rr.write_deterministic_zip(archive, members)
    assert mod.bundle_is_stale(board, cfg)
    assert mod.stage_project_map(board, cfg) == ["net_class_map.json"]
    assert not mod.bundle_is_stale(board, cfg)
    with zipfile.ZipFile(archive) as z:
        assert z.read("net_class_map.json") == b'{"selected": true}'
        assert {n: z.read(n) for n in members} == members
        names = z.namelist()
    # The extracted board resolves exactly the map the verifier compares.
    from kicad_tools.sidecars import net_class_map_sidecar_candidates

    assert [
        p.as_posix()
        for p in net_class_map_sidecar_candidates("board_routed.kicad_pcb")
        if p.as_posix() in names
    ] == ["net_class_map.json"]
    assert mod.stage_project_map(board, cfg) == []
    # A changed selected map makes the archive stale again.
    (out / "net_class_map.json").write_bytes(b"changed")
    assert mod.bundle_is_stale(board, cfg)


def test_write_targets_never_adds_files(mod, tmp_path):
    (tmp_path / "kept.json").write_text("{}")
    mod._write_targets(tmp_path, ("kept.json",), b"new")
    assert (tmp_path / "kept.json").read_bytes() == b"new"
    with pytest.raises(mod.GateFailure, match="not part of the committed board"):
        mod._write_targets(tmp_path, ("new.json",), b"x")


# --------------------------------------------------------------------------- Issue #9955
#: ``real_design/build.py``'s routing-stage summary, verbatim: both staging
#: copies (``build.json`` and ``status.json``) carry these bytes.
BOARD07_STAGE_SUMMARY = {
    "status": "validated routing",
    "parts": 43,
    "bound_pads": 216,
    "pcb": "sdram_demo_routed.kicad_pcb",
    "evidence": "validation/validation.json",
    "routing_method": "reviewed artifact; independently regenerated circuit and fresh gates",
    "hardware_tested": False,
    "routed": True,
    "manufacturing_complete": False,
    "manufacturing_export_required": True,
}


def _routing_stage_summaries(directory: Path) -> None:
    """Write the staging builder's two identical summary copies (read-only input)."""
    data = (json.dumps(BOARD07_STAGE_SUMMARY, indent=2) + "\n").encode()
    (directory / "build.json").write_bytes(data)
    (directory / "status.json").write_bytes(data)


def _fake_build(root: Path, dru: str) -> Path:
    build = root / "build"
    validation = build / "validation"
    validation.mkdir(parents=True)
    _routing_stage_summaries(build)
    (validation / "validation.json").write_text(json.dumps({"status": "pass", "errors": []}))
    for directory, stem in ((build, "sdram_demo_routed"), (validation, "checked")):
        (directory / f"{stem}.kicad_pcb").write_text(PCB)
        (directory / f"{stem}.kicad_pro").write_text("{}")
        (directory / f"{stem}.kicad_dru").write_text(dru)
    return build


def test_board07_package_follows_the_checked_board(mod):
    board = REPO / "boards/07-matchgroup-test"
    cfg = mod.rr.BOARDS[board.name]
    routed = board / cfg.routed_pcb
    mfg = board / "output/manufacturing"
    manifest = json.loads((mfg / "manifest.json").read_bytes())
    preflight = {entry["name"]: entry for entry in manifest["preflight"]}
    assert preflight["pcb_file"]["details"] == "Footprints: 49"
    assert [preflight[key]["status"] for key in ("drc", "erc")] == ["OK", "OK"]
    patch = "engineering/assembly-fiducials.patch"
    source_patch = (board / "real_design" / patch).read_bytes()
    with zipfile.ZipFile(mfg.parent / "manufacturing.zip") as outer:
        assert outer.read(patch) == (mfg / patch).read_bytes() == source_patch
        for name in ("kicad_project.zip", "design-source.zip", "bom_jlcpcb.csv", "cpl_jlcpcb.csv"):
            assert outer.read(name) == (mfg / name).read_bytes()
        positions = mod.cpl_frame.read_cpl(outer.read("cpl_jlcpcb.csv"))
        assert len({row["Designator"] for row in positions}) == 43
        assert mod.cpl_frame.coordinate_mismatches(positions, routed) == []
    with zipfile.ZipFile(mfg / "kicad_project.zip") as project:
        for suffix in (".kicad_pcb", ".kicad_pro", ".kicad_dru"):
            member = routed.with_suffix(suffix)
            assert project.read(member.name) == member.read_bytes()
    receipt = json.loads((mfg.parent / "readiness.json").read_bytes())
    patch_sha = mod.sha256(mfg / patch)
    assert receipt["inputs"][f"output/manufacturing/{patch}"] == patch_sha
    assert manifest["files"][patch]["sha256"] == patch_sha
    with zipfile.ZipFile(mfg / "design-source.zip") as source:
        for name in cfg.additional_design_sources:
            assert name in receipt["inputs"]
            assert source.read(name) == (board / name).read_bytes()


def test_board07_checked_files_match_the_published_routed_board(mod):
    """Issue #12017: a sidecar-only rules change must refresh the checked copies too."""
    board = REPO / "boards/07-matchgroup-test"
    routed = board / mod.rr.BOARDS[board.name].routed_pcb
    for suffix in (".kicad_pcb", ".kicad_pro", ".kicad_dru"):
        checked = board / "output/readiness" / f"checked{suffix}"
        # Compare digests so a mismatch never renders a huge sequence diff.
        assert mod.sha256(checked) == mod.sha256(routed.with_suffix(suffix)), (
            f"{checked.relative_to(REPO)} is stale: re-run "
            "scripts/boards/refresh_bundles_6404.py on the pinned KiCad toolchain"
        )


def test_board07_evidence_refuses_evidence_under_other_rules(mod, tmp_path):
    board, cfg = _staged(tmp_path)
    routed = board / cfg.routed_pcb
    routed.with_suffix(".kicad_pro").write_text("{}")
    routed.with_suffix(".kicad_dru").write_text("(rule class)")
    build = _fake_build(tmp_path, "(rule default-only)")
    with pytest.raises(mod.GateFailure, match="different .kicad_dru"):
        mod.stage_board07_evidence(board, cfg, build)
    assert routed.read_text() == PCB


def test_board07_evidence_kept_when_current(mod, tmp_path):
    board, cfg = _staged(tmp_path)
    routed = board / cfg.routed_pcb
    routed.with_suffix(".kicad_pro").write_text("{}")
    routed.with_suffix(".kicad_dru").write_text("(rule class)")
    build = _fake_build(tmp_path, "(rule class)")
    readiness = board / "output" / "readiness"
    readiness.mkdir()
    for suffix in (".kicad_pcb", ".kicad_pro", ".kicad_dru"):
        shutil.copyfile(build / "validation" / f"checked{suffix}", readiness / f"checked{suffix}")
    (readiness / "checked.kicad_sch").write_text("sch")
    (build / "validation" / "checked.kicad_sch").write_text("sch")
    # Issue #9955: an otherwise-current bundle may still carry the routing-stage
    # summaries; the evidence stage repairs them in the staged copy.
    _routing_stage_summaries(board / "output")
    assert mod.stage_board07_evidence(board, cfg, build) == []
    derived = mod._published_board07_summary(BOARD07_STAGE_SUMMARY, cfg)
    assert (board / "output" / "build.json").read_bytes() == derived
    assert (board / "output" / "status.json").read_bytes() == derived
    # The staging build's own summaries are only ever read.
    assert (build / "build.json").read_bytes() != derived
    assert json.loads((build / "build.json").read_text()) == BOARD07_STAGE_SUMMARY


def test_board07_published_summary_describes_the_gated_release(mod):
    """The derived summary keeps the routing facts and points at the release.

    Every reference must resolve from ``output/`` in the committed board, and
    the completion flags must describe the verified package (Issue #9955).
    """
    cfg = mod.rr.BOARDS["07-matchgroup-test"]
    out = REPO / "boards/07-matchgroup-test/output"

    summary = json.loads(mod._published_board07_summary(dict(BOARD07_STAGE_SUMMARY), cfg))

    for fact in ("parts", "bound_pads", "routing_method", "hardware_tested", "routed"):
        assert summary[fact] == BOARD07_STAGE_SUMMARY[fact]
    assert summary["pcb"] == "matchgroup_test_routed.kicad_pcb"
    assert summary["evidence"] == "readiness/validation.json"
    assert summary["readiness"] == "readiness.json"
    assert summary["manufacturing_package"] == "manufacturing.zip"
    assert summary["manufacturing_complete"] is True
    assert summary["manufacturing_export_required"] is False
    assert summary["status"] == "released"
    for reference in (
        summary["pcb"],
        summary["evidence"],
        summary["readiness"],
        summary["manufacturing_package"],
    ):
        assert (out / reference).is_file(), reference


def test_board07_published_summary_is_pure_and_deterministic(mod):
    cfg = mod.rr.BOARDS["07-matchgroup-test"]
    stage = dict(BOARD07_STAGE_SUMMARY)
    first = mod._published_board07_summary(stage, cfg)
    assert stage == BOARD07_STAGE_SUMMARY  # the staging summary is not mutated
    assert first == mod._published_board07_summary(dict(BOARD07_STAGE_SUMMARY), cfg)
    assert first == mod._published_board07_summary(BOARD07_STAGE_SUMMARY, cfg)


def test_board07_fresh_publication_includes_the_gated_summaries(mod, tmp_path):
    """A changed-evidence publish rewrites the summaries with the evidence."""
    board, cfg = _staged(tmp_path)
    routed = board / cfg.routed_pcb
    routed.with_suffix(".kicad_pro").write_text("{}")
    routed.with_suffix(".kicad_dru").write_text("(rule class)")
    build = _fake_build(tmp_path, "(rule class)")
    validation = build / "validation"
    for name, targets in mod.BOARD07_EVIDENCE.items():
        # ``validation.json`` and ``checked.kicad_pcb`` keep the bytes the
        # gates compare; every other evidence file is a fresh placeholder.
        if name not in ("validation.json", "checked.kicad_pcb"):
            (validation / name).write_text(f"fresh {name}")
        for target in targets:
            path = board / target
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("old evidence")
    # No committed evidence: everything, including the summaries, is rewritten.
    _routing_stage_summaries(board / "output")
    written = mod.stage_board07_evidence(board, cfg, build)
    assert set(mod.BOARD07_SUMMARY_TARGETS) <= set(written)
    derived = mod._published_board07_summary(BOARD07_STAGE_SUMMARY, cfg)
    assert (board / "output" / "build.json").read_bytes() == derived
    assert (board / "output" / "status.json").read_bytes() == derived
    assert json.loads((build / "build.json").read_text()) == BOARD07_STAGE_SUMMARY


# The full staged transaction: repin_staged's gates stubbed, board 07's
# evidence stage real, replaying a validated staging build through --build-dir.
BOARD07_BUNDLE_CHECKED_AT = "2026-11-23T00:00:00+00:00"


def _snapshot(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def _board07_release_board(
    mod, tmp_path: Path, monkeypatch, *, readiness: dict | None = None
) -> tuple[Path, Path]:
    """A current Board 07 bundle with stale public summaries; gates stubbed.

    The committed evidence already describes the staging build, so only the
    two public summaries are out of date -- exactly the repaired-release case
    of Issue #9955.  The staging build replays through ``--build-dir``.
    """
    board = tmp_path / "07-fake-release"
    out = board / "output"
    out.mkdir(parents=True)
    routed = out / "board_routed.kicad_pcb"
    routed.write_text(PCB)
    routed.with_suffix(".kicad_pro").write_text("{}")
    routed.with_suffix(".kicad_dru").write_text("(rule class)")
    (out / "board.kicad_sch").write_text("sch")
    build = _fake_build(tmp_path, "(rule class)")
    (build / "validation" / "checked.kicad_sch").write_text("sch")
    readiness_dir = out / "readiness"
    readiness_dir.mkdir()
    for suffix in (".kicad_pcb", ".kicad_pro", ".kicad_dru", ".kicad_sch"):
        shutil.copyfile(
            build / "validation" / f"checked{suffix}", readiness_dir / f"checked{suffix}"
        )
    # The shipped design preflight keeps describing its own scope.
    (readiness_dir / "validation.json").write_text(
        json.dumps(
            {
                "validation_scope": "design preflight; manufacturing is a separate gate",
                "manufacturing_complete": False,
            }
        )
        + "\n"
    )
    _routing_stage_summaries(out)  # the stale public copies under repair
    (out / "manufacturing").mkdir()
    (out / "manufacturing" / "manifest.json").write_text(
        json.dumps({"version": "1.0", "files": {}}) + "\n"
    )
    report = (
        readiness
        if readiness is not None
        else {
            "status": "ready",
            "blockers": [],
            "metrics": {},
            "inputs": {
                p.relative_to(board).as_posix(): mod.sha256(p)
                for p in (routed.with_suffix(".kicad_pro"), routed.with_suffix(".kicad_dru"))
            },
            "checked_at": BOARD07_BUNDLE_CHECKED_AT,
        }
    )
    (out / "readiness.json").write_text(json.dumps(report, indent=2) + "\n")

    cfg = mod.rr.BoardConfig(
        routed_pcb="output/board_routed.kicad_pcb",
        schematic="output/board.kicad_sch",
        tier="jlcpcb",
        erc=(),
        archives=(),
    )
    monkeypatch.setitem(mod.rr.BOARDS, board.name, cfg)
    monkeypatch.setitem(
        mod.BUNDLES,
        board.name,
        mod.BundleConfig(
            manufacturer="jlcpcb",
            evidence="board07",
            export_members=(),
            assembly_pdfs=(),
            schematic_pdfs=(),
            renders=None,
            fill_consistency=(),
            check_reports=(),
        ),
    )
    monkeypatch.setattr(
        mod, "stage_refill", lambda s, c: {"changed": False, "fill_identical": True}
    )
    monkeypatch.setattr(mod, "gate_saved_fill_drc", lambda s, c: b"{}")
    monkeypatch.setattr(mod, "bundle_is_stale", lambda s, c: False)
    monkeypatch.setattr(mod.rr, "load_refresher", lambda *a: lambda mfg: None)
    monkeypatch.setattr(mod.rr, "rebuild_archive", lambda archive, search, **kwargs: [])
    monkeypatch.setattr(mod.rr, "gate_native_drc", lambda *a: (0, b'{"refilled": true}'))
    monkeypatch.setattr(mod.rr, "gate_kct_check", lambda *a: (True, 0))
    monkeypatch.setattr(mod.rr, "gate_net_status", lambda *a: 100.0)
    monkeypatch.setattr(mod.rr, "gate_sync", lambda *a: None)
    import kicad_tools.cli.board_readiness as br

    monkeypatch.setattr(br, "read_readiness", lambda p: {"status": "ready", "metrics": {}})
    return board, build


def test_board07_stale_summaries_repaired_on_a_current_bundle(mod, tmp_path, monkeypatch):
    """Dry run names the two files; publish repairs exactly them; repeat is clean."""
    board, build = _board07_release_board(mod, tmp_path, monkeypatch)
    cfg = mod.rr.BOARDS[board.name]
    stale = (json.dumps(BOARD07_STAGE_SUMMARY, indent=2) + "\n").encode()
    before = _snapshot(board)

    would = mod.refresh_bundle(board, BOARD07_BUNDLE_CHECKED_AT, build_dir=build, dry_run=True)
    assert would == ["output/build.json", "output/status.json"]
    assert _snapshot(board) == before  # a dry run writes nothing

    published = mod.refresh_bundle(board, BOARD07_BUNDLE_CHECKED_AT, build_dir=build)
    assert published == ["output/build.json", "output/status.json"]
    after = _snapshot(board)
    assert sorted(name for name in after if after[name] != before[name]) == [
        "output/build.json",
        "output/status.json",
    ]
    derived = mod._published_board07_summary(BOARD07_STAGE_SUMMARY, cfg)
    assert (board / "output" / "build.json").read_bytes() == derived
    assert (board / "output" / "status.json").read_bytes() == derived
    # The staging build's own summaries and the design preflight stay as they were.
    assert (build / "build.json").read_bytes() == stale
    assert (
        json.loads((board / "output" / "readiness" / "validation.json").read_text())[
            "manufacturing_complete"
        ]
        is False
    )

    assert mod.refresh_bundle(board, BOARD07_BUNDLE_CHECKED_AT, build_dir=build) == []


def test_board07_refresh_binds_a_new_native_rules_file(mod, tmp_path, monkeypatch):
    board, build = _board07_release_board(mod, tmp_path, monkeypatch)
    rules = board / "output/board.kicad_dru"
    rules.write_text('(version 1)\n(rule "signal width" (constraint track_width (min 0.18mm)))\n')

    mod.refresh_bundle(board, BOARD07_BUNDLE_CHECKED_AT, build_dir=build)

    receipt = json.loads((board / "output/readiness.json").read_bytes())
    assert receipt["inputs"]["output/board.kicad_dru"] == mod.sha256(rules)


def test_board07_rules_refusal_preserves_the_release_byte_for_byte(mod, tmp_path, monkeypatch):
    board, build = _board07_release_board(mod, tmp_path, monkeypatch)
    # The replayed build validated other rules than the published sidecar.
    (build / "sdram_demo_routed.kicad_dru").write_text("(rule drifted)")
    before = _snapshot(board)
    with pytest.raises(mod.GateFailure, match="different \\.kicad_dru"):
        mod.refresh_bundle(board, BOARD07_BUNDLE_CHECKED_AT, build_dir=build)
    assert _snapshot(board) == before
    assert json.loads((board / "output" / "build.json").read_text()) == BOARD07_STAGE_SUMMARY


def test_board07_readiness_refusal_preserves_the_release_byte_for_byte(mod, tmp_path, monkeypatch):
    board, build = _board07_release_board(
        mod,
        tmp_path,
        monkeypatch,
        readiness={"status": "unverified", "blockers": ["stale"], "metrics": {}, "inputs": {}},
    )
    before = _snapshot(board)
    with pytest.raises(mod.GateFailure, match="not a ready report"):
        mod.refresh_bundle(board, BOARD07_BUNDLE_CHECKED_AT, build_dir=build)
    assert _snapshot(board) == before
    assert json.loads((board / "output" / "status.json").read_text()) == BOARD07_STAGE_SUMMARY


def test_board07_validate_fills_under_the_published_router_classes(mod, tmp_path):
    """``validate.py`` declares the same router classes as the #6390 sidecar script.

    ``validate.check`` reads the class map ``build_source.py`` publishes: the
    authored fixture's copy with route-time length matching turned on (Issue
    #7423), so the expected map is derived through that same recipe step.
    """
    real_design = REPO / "boards/07-matchgroup-test/real_design"
    spec = importlib.util.spec_from_file_location(
        "board07_validate_6404", real_design / "validate.py"
    )
    validate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(validate)
    spec = importlib.util.spec_from_file_location(
        "board07_build_source_6404", real_design / "build_source.py"
    )
    build_source = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(build_source)
    published = tmp_path / "net_class_map.json"
    shutil.copyfile(real_design / "authored-source/net_class_map.json", published)
    build_source.enable_length_matching(published)
    pcb = REPO / "boards/07-matchgroup-test/output/matchgroup_test_routed.kicad_pcb"
    ours = validate.router_net_classes(pcb, published)
    theirs = mod.netclasses.router_net_class_map(pcb)
    assert {k: v.name for k, v in ours.items()} == {k: v.name for k, v in theirs.items()}
    assert ours == theirs


CPL_HEADER = "Designator,Val,Package,Mid X,Mid Y,Rotation,Layer\n"


def _cpl(x, y, rotation="0.0", ref="R1"):
    return f"{CPL_HEADER}{ref},10k,R_0805,{x}mm,{y}mm,{rotation},Top\n".encode()


def _pcb(tmp_path):
    pcb = tmp_path / "b.kicad_pcb"
    pcb.write_text('(kicad_pcb (footprint "R" (at 110 60) (property "Reference" "R1")))')
    return pcb


def test_cpl_gate_accepts_frame_only_refresh(mod, tmp_path):
    mod.check_fresh_cpl(_cpl(15, 8), _cpl("110.0000", "-60.0000"), _pcb(tmp_path))
    mod.check_fresh_cpl(_cpl(110, -60), _cpl(110, -60), _pcb(tmp_path))


def test_cpl_gate_still_refuses_other_changes(mod, tmp_path):
    pcb = _pcb(tmp_path)
    for fresh in (
        _cpl(110, -60, rotation="180.0"),  # not coordinates only
        _cpl(110, -60, ref="R2"),  # designator changed
        _cpl(16, 9),  # coordinates move but do not match the PCB frame
    ):
        with pytest.raises(mod.GateFailure, match="placement changed"):
            mod.check_fresh_cpl(_cpl(15, 8, ref="R1"), fresh, pcb)


def test_bundle_unpacks_gate_native_drc_tuple(mod, tmp_path, monkeypatch):
    """Issue #7348: gate_native_drc returns (errors, raw); the metric must stay an int."""
    board = _fake_board(tmp_path)
    out = board / "output"
    for name in ("drc_report.json", "native-drc.json"):
        (out / name).write_text("old")
    metrics = {"drc_violations": 0, "nets_routed_pct": 100.0, "lvs_clean": True}
    (out / "readiness.json").write_text(
        json.dumps({"status": "ready", "blockers": [], "metrics": metrics, "inputs": {}}) + "\n"
    )
    cfg = mod.rr.BoardConfig(
        routed_pcb="output/board_routed.kicad_pcb",
        schematic="output/board.kicad_sch",
        tier="jlcpcb",
        drc_targets=("output/drc_report.json", "output/native-drc.json"),
        erc=(),
        archives=(),
    )
    monkeypatch.setitem(mod.rr.BOARDS, board.name, cfg)
    monkeypatch.setitem(mod.BUNDLES, board.name, mod.BundleConfig(manufacturer="jlcpcb"))
    monkeypatch.setattr(mod, "stage_refill", lambda s, c: {"changed": False})
    monkeypatch.setattr(mod, "gate_saved_fill_drc", lambda s, c: b"{}")
    monkeypatch.setattr(mod, "bundle_is_stale", lambda s, c: False)
    monkeypatch.setattr(mod.rr, "load_refresher", lambda *a: lambda mfg: None)
    monkeypatch.setattr(mod.rr, "rebuild_archive", lambda archive, search, **kwargs: [])
    monkeypatch.setattr(mod.rr, "gate_native_drc", lambda *a: (0, b'{"native": true}'))
    monkeypatch.setattr(mod.rr, "gate_kct_check", lambda *a: (True, 0))
    monkeypatch.setattr(mod.rr, "gate_net_status", lambda *a: 100.0)
    monkeypatch.setattr(mod.rr, "gate_sync", lambda *a: None)
    import kicad_tools.cli.board_readiness as br

    monkeypatch.setattr(br, "read_readiness", lambda p: {"status": "ready", "metrics": {}})

    published = mod.refresh_bundle(board, "2026-10-18T00:00:00+00:00")

    assert "output/drc_report.json" in published
    assert (out / "drc_report.json").read_bytes() == b'{"native": true}'
    sources = json.loads((out / "readiness.json").read_text())["report_sources"]
    assert set(sources) == {"output/drc_report.json", "output/native-drc.json"}


# --------------------------------------------------------------------------- Issue #7353
_CHECK_SCRIPT = """\
import json, sys
from pathlib import Path

warnings = int(Path(__file__).with_name("warnings.txt").read_text())
meta = {k: {"status": "PASSED"} for k in ("drc", "erc", "manifest")}
meta["lvs"] = {"status": "PASSED", "mismatches": [], "copper_mismatches": []}
report = {"summary": {"errors": 0, "warnings": warnings}, "meta_checks": meta}
Path(sys.argv[2]).write_text(json.dumps(report))
sys.exit(2 if warnings else 0)
"""


def _repin_board(mod, tmp_path, monkeypatch, *, warnings: int | None = None) -> Path:
    """A fake bundle board whose every external gate is stubbed, so only wiring is under test."""
    board = _fake_board(tmp_path)
    out = board / "output"
    for name in ("drc_report.json", "native-drc.json"):
        (out / name).write_text("old")
    check_script = None
    if warnings is not None:
        (board / "check_board.py").write_text(_CHECK_SCRIPT)
        (board / "warnings.txt").write_text(str(warnings))
        check_script = "check_board.py"
    cfg = mod.rr.BoardConfig(
        routed_pcb="output/board_routed.kicad_pcb",
        schematic="output/board.kicad_sch",
        tier="jlcpcb",
        drc_targets=("output/drc_report.json", "output/native-drc.json"),
        erc=(),
        archives=(),
        check_script=check_script,
    )
    monkeypatch.setitem(mod.rr.BOARDS, board.name, cfg)
    monkeypatch.setitem(mod.BUNDLES, board.name, mod.BundleConfig(manufacturer="jlcpcb"))
    monkeypatch.setattr(mod, "stage_refill", lambda s, c: {"changed": False})
    monkeypatch.setattr(mod, "gate_saved_fill_drc", lambda s, c: b"{}")
    monkeypatch.setattr(mod, "bundle_is_stale", lambda s, c: False)
    monkeypatch.setattr(mod.rr, "load_refresher", lambda *a: lambda mfg: None)
    monkeypatch.setattr(mod.rr, "rebuild_archive", lambda archive, search, **kwargs: [])
    monkeypatch.setattr(mod.rr, "gate_native_drc", lambda *a: (0, b'{"refilled": true}'))
    monkeypatch.setattr(mod.rr, "gate_kct_check", lambda *a: (True, 0))
    monkeypatch.setattr(mod.rr, "gate_net_status", lambda *a: 100.0)
    monkeypatch.setattr(mod.rr, "gate_sync", lambda *a: None)
    import kicad_tools.cli.board_readiness as br

    monkeypatch.setattr(br, "read_readiness", lambda p: {"status": "ready", "metrics": {}})
    return board


def test_refresh_bundle_delegates_the_post_staging_tail(mod):
    """The re-pin tail has one copy: ``refresh_bundle`` calls ``repin_staged``."""
    import inspect

    source = inspect.getsource(mod.refresh_bundle)
    assert "rr.repin_staged(" in source
    for gate in (
        "gate_native_drc",
        "gate_kct_check",
        "gate_net_status",
        "gate_sync",
        "compare_metrics",
        "read_readiness",
    ):
        assert gate not in source, f"refresh_bundle calls {gate} instead of repin_staged"


def test_bundle_refuses_when_the_board_local_check_fails(mod, tmp_path, monkeypatch):
    """``check_script`` is honoured by the bundle driver; the generic check must not run."""
    board = _repin_board(mod, tmp_path, monkeypatch, warnings=1)

    def generic_check_must_not_run(*_):
        raise AssertionError("kct check ran although the board has a check hook")

    monkeypatch.setattr(mod.rr, "gate_kct_check", generic_check_must_not_run)
    before = {p: p.read_bytes() for p in board.rglob("*") if p.is_file()}
    with pytest.raises(mod.GateFailure, match="check_board.py"):
        mod.refresh_bundle(board, "2026-10-18T00:00:00+00:00")
    assert {p: p.read_bytes() for p in board.rglob("*") if p.is_file()} == before


def test_drc_targets_hold_the_refilled_report_and_have_one_writer(mod, tmp_path, monkeypatch):
    """Every ``drc_targets`` file is the refilled raw report, recorded in ``report_sources``."""
    for name, bundle in mod.BUNDLES.items():
        assert not set(bundle.saved_drc_reports) & set(mod.rr.BOARDS[name].drc_targets), name

    board = _repin_board(mod, tmp_path, monkeypatch)
    mod.refresh_bundle(board, "2026-10-18T00:00:00+00:00")

    cfg = mod.rr.BOARDS[board.name]
    for target in cfg.drc_targets:
        assert (board / target).read_bytes() == b'{"refilled": true}'
    sources = json.loads((board / "output" / "readiness.json").read_text())["report_sources"]
    pcb_sha = mod.sha256(board / cfg.routed_pcb)
    assert sources == dict.fromkeys(cfg.drc_targets, pcb_sha)


def test_known_issue_in_the_bundle_matches_the_readiness_refresh(mod, tmp_path, monkeypatch):
    """``refresh_bundle(known_issue=...)`` stages the same evidence file ``refresh`` does."""
    advisory = "7220:one-sided thermal:advisory"
    evidence = "output/readiness/known-issues.json"
    checked_at = "2026-10-18T00:00:00+00:00"

    bundle_board = _repin_board(mod, tmp_path / "bundle", monkeypatch)
    published = mod.refresh_bundle(bundle_board, checked_at, known_issue=[advisory])

    refresh_board = _repin_board(mod, tmp_path / "refresh", monkeypatch)
    mod.rr.refresh(refresh_board, checked_at, known_issue=[advisory])

    assert evidence in published
    assert (bundle_board / evidence).read_bytes() == (refresh_board / evidence).read_bytes()
    assert (bundle_board / "output" / "readiness.json").read_bytes() == (
        refresh_board / "output" / "readiness.json"
    ).read_bytes()


# --------------------------------------------------------------------------- PDFs (#7675)
def test_normalize_pdf_timestamps_anchors_creation_date(mod, tmp_path, monkeypatch):
    """Two plots differing only in wall-clock stamps normalize identical (#9536)."""
    base = b"BT /F1 12 Tf (x) Tj ET\n/CreationDate (D:2026:11:19:21:01:32)\ntrailer"
    later = b"BT /F1 12 Tf (x) Tj ET\n/CreationDate (D:2026:11:20:00:12:07)\ntrailer"
    one, two = tmp_path / "one.pdf", tmp_path / "two.pdf"
    one.write_bytes(base)
    two.write_bytes(later)

    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1760000000")
    mod._normalize_pdf_timestamps(one)
    mod._normalize_pdf_timestamps(two)
    assert one.read_bytes() == two.read_bytes()
    assert b"D:2025:10:09:08:53:20" in one.read_bytes()

    # Without the anchor the plotted bytes are untouched.
    three = tmp_path / "three.pdf"
    three.write_bytes(later)
    monkeypatch.delenv("SOURCE_DATE_EPOCH")
    mod._normalize_pdf_timestamps(three)
    assert three.read_bytes() == later


def test_replot_covers_every_committed_pdf(mod):
    """A whole-bundle re-plot rewrites every committed PDF (Issue #7675).

    Board 07's title-block edit re-plotted the assembly PDFs but not
    ``schematic.pdf``, so the bundle shipped the old title as ready.
    """
    for board, bundle in mod.BUNDLES.items():
        mfg = REPO / "boards" / board / "output" / "manufacturing"
        committed = {p.relative_to(mfg).as_posix() for p in mfg.rglob("*.pdf")}
        if bundle.gerber_members:
            # Board 04 re-plots its Gerber members and assembly drawings from
            # the published routed PCB; report.pdf comes from the recipe's
            # bundle regeneration, and it ships no schematic PDF.
            assert "schematic.pdf" not in committed and bundle.schematic_pdfs == ()
            assert committed == {"report.pdf", *(name for name, _ in bundle.assembly_pdfs)}
            continue
        replotted = {
            *(m for m in bundle.export_members if m.endswith(".pdf")),
            *(name for name, _ in bundle.assembly_pdfs),
            *bundle.schematic_pdfs,
        }
        assert committed == replotted, board


def test_replot_plots_schematic_pdf_from_the_published_schematic(mod, tmp_path, monkeypatch):
    import kicad_tools.cli.readiness_cmd as readiness_cmd

    staged = tmp_path / "07-matchgroup-test"
    mfg = staged / "output" / "manufacturing"
    mfg.mkdir(parents=True)
    (mfg / "schematic.pdf").write_bytes(b"old")
    cfg = mod.rr.BOARDS["07-matchgroup-test"]
    bundle = mod.BundleConfig(
        manufacturer="jlcpcb", export_members=(), assembly_pdfs=(), renders=None
    )
    calls = []

    def fake_export(schematic, output):
        calls.append(schematic)
        output.write_bytes(b"new")
        return readiness_cmd.EngineRun(ok=True)

    monkeypatch.setattr(readiness_cmd, "_export_schematic_pdf", fake_export)
    monkeypatch.setattr(
        mod, "run", lambda cmd, **kw: mod.subprocess.CompletedProcess(cmd, 0, "", "")
    )
    (staged / cfg.routed_pcb).write_text(PCB)
    written = mod.stage_replot(staged, cfg, bundle)
    assert calls == [staged / cfg.schematic]
    assert (mfg / "schematic.pdf").read_bytes() == b"new"
    assert written == ["output/manufacturing/schematic.pdf"]


# --------------------------------------------------------------------------- board 04 (#7357)
def test_board04_published_drc_preflight_matches_the_final_report(mod):
    from kicad_tools.export.preflight import PreflightChecker

    board = REPO / "boards/04-stm32-devboard"
    cfg = mod.rr.BOARDS[board.name]
    routed = board / cfg.routed_pcb
    report = json.loads((routed.parent / "drc_report.json").read_bytes())
    assert report["pcb_sha256"] == mod.sha256(routed)
    expected = PreflightChecker(routed, manufacturer=cfg.tier)._check_drc().to_dict()
    manifest = routed.parent / "manufacturing/manifest.json"
    with zipfile.ZipFile(routed.parent / "manufacturing.zip") as archive:
        for raw in (manifest.read_bytes(), archive.read("manifest.json")):
            entries = json.loads(raw)["preflight"]
            assert [entry for entry in entries if entry["name"] == "drc"] == [expected]


def test_board04_bundle_recognizes_the_delivered_project_names(mod, tmp_path):
    from kicad_tools.export.manufacturing import ManufacturingPackage, ManufacturingResult

    board = tmp_path / "04-stm32-devboard"
    shutil.copytree(REPO / "boards" / board.name, board)
    cfg = mod.rr.BOARDS[board.name]
    routed = board / cfg.routed_pcb
    package = ManufacturingPackage(routed, board / cfg.schematic, manufacturer=cfg.tier)
    output = routed.parent / "manufacturing"
    result = ManufacturingResult(output_dir=output)
    package._generate_project_zip(output, result)
    assert result.project_zip_path == output / "kicad_project.zip", result.errors
    assert not mod.bundle_is_stale(board, cfg)
    routed.write_bytes(routed.read_bytes() + b"\n")
    assert mod.bundle_is_stale(board, cfg)


@pytest.mark.parametrize("change", ["metadata", "copper", "added", "removed", "first", "corrupt"])
def test_board04_recipe_keeps_only_member_identical_project_zips(
    mod, tmp_path, monkeypatch, change
):
    board = tmp_path / "04-stm32-devboard"
    cfg = mod.rr.BOARDS[board.name]
    bundle = mod.BUNDLES[board.name]
    project = board / "output/manufacturing/kicad_project.zip"
    project.parent.mkdir(parents=True)
    routed = board / cfg.routed_pcb
    routed.write_text(PCB.replace("(at 1 2)", "(at 2 2)") if change == "copper" else PCB)
    original = {"board.kicad_pcb": PCB.encode(), "fp-lib-table": b"(fp_lib_table)"}
    if change == "removed":
        original["obsolete.kicad_dru"] = b"(version 1)"
    if change != "first":
        mod.rr.write_deterministic_zip(project, original)
    if change == "corrupt":
        project.write_bytes(b"incomplete zip")
    previous = project.read_bytes() if project.is_file() else None

    exported = {"fp-lib-table": b"(fp_lib_table)", "board.kicad_pcb": routed.read_bytes()}
    if change == "added":
        exported["board.kicad_dru"] = b"(version 1)"

    def export(cmd, **kwargs):
        with zipfile.ZipFile(project, "w", compression=zipfile.ZIP_STORED) as archive:
            for name, data in exported.items():
                archive.writestr(name, data)
        assert project.read_bytes() != previous
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.delenv("SOURCE_DATE_EPOCH", raising=False)
    monkeypatch.setattr(mod, "run", export)
    mod.stage_recipe_manufacturing(board, cfg, bundle)
    assert (project.read_bytes() == previous) == (change == "metadata")
    with zipfile.ZipFile(project) as archive:
        assert {name: archive.read(name) for name in archive.namelist()} == exported


def test_board04_stale_report_cannot_validate_its_own_preflight(mod, tmp_path):
    from kicad_tools.export.preflight import PreflightChecker

    board = REPO / "boards/04-stm32-devboard"
    cfg = mod.rr.BOARDS[board.name]
    routed = tmp_path / cfg.routed_pcb
    routed.parent.mkdir()
    shutil.copyfile(board / cfg.routed_pcb, routed)
    current_report = (board / "output/drc_report.json").read_bytes()
    (routed.parent / "drc_report.json").write_bytes(current_report)
    checked_pcb = routed.read_bytes()
    routed.write_bytes(checked_pcb + b"\n")
    manifest = routed.parent / "manufacturing/manifest.json"
    manifest.parent.mkdir()
    stale = PreflightChecker(routed, manufacturer=cfg.tier)._check_drc().to_dict()
    assert "stale" in stale["message"]
    erc = {"name": "erc", "status": "OK", "message": "ERC passed"}
    manifest.write_text(json.dumps({"preflight": [erc, stale]}))
    assert not mod.check_recipe_drc_preflight(tmp_path, cfg, refresh=True)
    assert json.loads(manifest.read_bytes())["preflight"] == [erc, stale]

    routed.write_bytes(checked_pcb)
    assert not mod.check_recipe_drc_preflight(tmp_path, cfg)
    assert mod.check_recipe_drc_preflight(tmp_path, cfg, refresh=True)
    expected = PreflightChecker(routed, manufacturer=cfg.tier)._check_drc().to_dict()
    assert json.loads(manifest.read_bytes())["preflight"] == [erc, expected]
    before = manifest.read_bytes()
    assert mod.check_recipe_drc_preflight(tmp_path, cfg, refresh=True)
    assert manifest.read_bytes() == before


def test_board04_refresh_finalizes_silk_before_export_preflight(mod, tmp_path, monkeypatch):
    from kicad_tools.cli.silk_default_pass import run_default_silk_pass
    from kicad_tools.export.manufacturing import ManufacturingConfig, ManufacturingPackage
    from kicad_tools.export.preflight import PreflightChecker

    board = tmp_path / "04-stm32-devboard"
    shutil.copytree(REPO / "boards" / board.name, board)
    cfg = mod.rr.BOARDS[board.name]
    routed = board / cfg.routed_pcb
    # Reintroduce the original C11 collision. The legal position moves when
    # nearby ground vias change, so measure it with the ordinary silk pass.
    reference = re.compile(r'\(property "Reference" "C11"\s+\(at [^)]+\)')
    old = '(property "Reference" "C11"\n\t\t\t(at -5.5 4.73 0)'
    artwork, count = reference.subn(old, routed.read_text())
    assert count == 1
    routed.write_text(artwork)
    repair = run_default_silk_pass(routed, mfr=cfg.tier)
    assert repair and repair["total_fixed"] == 1
    (new,) = reference.findall(routed.read_text())
    assert new != old
    routed.write_text(artwork)
    report = json.loads((routed.parent / "drc_report.json").read_bytes())

    def refill(staged, cfg):
        assert new in (staged / cfg.routed_pcb).read_text()
        return {}

    def measure(command, **kwargs):
        pcb = Path(command[-1])
        report["pcb_sha256"] = mod.sha256(pcb)
        report["meta_checks"]["manifest"]["status"] = "FAILED"  # pre-export
        (pcb.parent / "drc_report.json").write_text(json.dumps(report))
        return subprocess.CompletedProcess(command, 0, stdout="run_drc: False", stderr="")

    class PreflightReached(Exception):
        pass

    def preflight(package):
        pcb = package.pcb_path
        entry = PreflightChecker(pcb, manufacturer=package.manufacturer)._check_drc().to_dict()
        assert report["pcb_sha256"] == mod.sha256(pcb), entry
        assert new in pcb.read_text()
        assert "DRC passed" in entry["message"]
        assert run_default_silk_pass(pcb, mfr=cfg.tier)["total_fixed"] == 0
        raise PreflightReached

    def export(staged, cfg, bundle):
        package = ManufacturingPackage(
            pcb_path=staged / cfg.routed_pcb,
            manufacturer=cfg.tier,
            config=ManufacturingConfig(emit_drc_constraints=False),
        )
        package.export(staged / "output/manufacturing")

    monkeypatch.setattr(mod, "stage_refill", refill)
    monkeypatch.setattr(mod, "gate_saved_fill_drc", lambda *a: b"{}")
    monkeypatch.setattr(mod, "gate_parity_drc", lambda *a: None)
    monkeypatch.setattr(mod, "run", measure)
    monkeypatch.setattr(mod, "stage_recipe_manufacturing", export)
    monkeypatch.setattr(ManufacturingPackage, "_run_preflight", preflight)
    with pytest.raises(PreflightReached):
        mod.refresh_bundle(board, "2026-11-25T13:37:00+00:00", force_replot=True)


def test_board04_config_reuses_the_shared_pipeline(mod):
    bundle, cfg = mod.BUNDLES["04-stm32-devboard"], mod.rr.BOARDS["04-stm32-devboard"]
    # The board-local check hook is what repin_staged's gate runs, not bare kct check.
    assert cfg.check_script == "check_manufacturing.py"
    # Only the copper and front-silk members follow the saved fills, and the
    # assembly drawings are re-plotted from the published routed PCB with
    # them (Issue #9536: skipping them re-pinned the previous copper's
    # drawings under the new manifest hashes).
    assert bundle.export_members == () and bundle.renders is None
    assert [name for name, _ in bundle.assembly_pdfs] == [
        "assembly-front.pdf",
        "assembly-back.pdf",
    ]
    assert [p.search("b-F_Cu.gbr") is not None for p in bundle.gerber_members] == [True, False]
    assert [p.search("b-F_Silkscreen.gbr") is not None for p in bundle.gerber_members] == [
        False,
        True,
    ]
    assert bundle.recipe_drc == "generate_design.py"
    for target in (*bundle.parity_drc_reports, *bundle.fill_consistency, *bundle.check_reports):
        assert (REPO / "boards/04-stm32-devboard" / target).is_file()


def test_board04_legacy_writers_are_gone():
    boards = REPO / "scripts" / "boards"
    assert not (boards / "regenerate_board_04_6269.py").exists()
    assert not (boards / "regenerate_board_04_6404.py").exists()
    assert "NOT re-pinned" not in (boards / "regenerate_boards_03_04_6076.py").read_text()


# --------------------------------------------------------------------------- parity gate (#10764)
PARITY_SKIPPED_STDERR = (
    "Failed to fetch schematic netlist for parity tests.\n"
    "Schematic parity tests require a fully annotated schematic."
)
CLEAN_PARITY_REPORT = {
    "date": "new",
    "violations": [],
    "unconnected_items": [],
    "schematic_parity": [],
}
ROOT_SHEET = '(kicad_sch (title "root sheet"))\n'


def _parity_project(mod, tmp_path):
    """A staged board whose routed PCB is paired with a root sheet and local libraries.

    Returns ``(board, cfg, bundle, committed)``; ``committed`` is the parity report
    copy the gate rewrites only when its findings change.
    """
    board, cfg = _staged(tmp_path)
    out = board / "output"
    cfg.schematic = "output/board.kicad_sch"
    (out / "board.kicad_sch").write_text(ROOT_SHEET)
    (out / "sym-lib-table").write_text("(sym_lib_table)\n")
    (out / "board.kicad_sym").write_text("(kicad_symbol_lib)\n")
    for suffix in (".kicad_pro", ".kicad_dru"):
        (out / "board_routed.kicad_pcb").with_suffix(suffix).write_text(suffix)
    committed = out / "native-drc.json"
    committed.write_text(
        json.dumps(
            {"date": "old", "violations": [], "unconnected_items": [], "schematic_parity": []}
        )
    )
    bundle = mod.BundleConfig(manufacturer="jlcpcb", parity_drc_reports=("output/native-drc.json",))
    return board, cfg, bundle, committed


def _fake_run(
    mod, monkeypatch, reply=CLEAN_PARITY_REPORT, *, raw=None, stderr="", rc=0, write=True
):
    """Stand in for a gated tool run: kicad-cli, ``kct check`` or a board's check script.

    Writes *raw* (or the JSON of *reply*, clean for both DRC gates by default) to the
    command's ``--output`` path, or its last argument, unless ``write`` is false.
    Returns the commands it was asked to run.
    """
    calls: list[list[str]] = []

    def run(cmd, **_):
        calls.append(cmd)
        if write:
            report = Path(cmd[cmd.index("--output") + 1] if "--output" in cmd else cmd[-1])
            if isinstance(raw, bytes):
                report.write_bytes(raw)
            else:
                report.write_text(raw if raw is not None else json.dumps(reply))
        return subprocess.CompletedProcess(cmd, rc, stdout="", stderr=stderr)

    monkeypatch.setattr(mod, "run", run)
    return calls


def test_parity_drc_compares_against_the_root_schematic_and_its_libraries(
    mod, tmp_path, monkeypatch
):
    """kicad-cli reads ``<pcb-stem>.kicad_sch`` next to the board and nothing else (#7147)."""
    board, cfg, bundle, committed = _parity_project(mod, tmp_path)
    seen: dict[str, object] = {}

    def run(cmd, **_):
        pcb = Path(cmd[-1])
        seen["pcb"] = pcb.read_text()
        seen["sheet"] = pcb.with_suffix(".kicad_sch").read_text()
        seen["siblings"] = sorted(p.name for p in pcb.parent.iterdir())
        Path(cmd[cmd.index("--output") + 1]).write_text(json.dumps(CLEAN_PARITY_REPORT))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(mod, "run", run)
    before = committed.read_bytes()
    mod.gate_parity_drc(board, cfg, bundle)
    assert seen["pcb"] == PCB
    assert seen["sheet"] == ROOT_SHEET
    assert {
        "sym-lib-table",
        "board.kicad_sym",
        "board_routed.kicad_pro",
        "board_routed.kicad_dru",
    } <= set(seen["siblings"])
    assert not any(name.endswith(".kicad_prl") for name in seen["siblings"])
    assert committed.read_bytes() == before


def test_parity_drc_refuses_a_skipped_comparison(mod, tmp_path, monkeypatch):
    """The gate used to stage no root sheet and read kicad-cli's skip as a clean board.

    Unable to fetch the schematic netlist, kicad-cli says so on stderr, exits 0 and
    still writes ``"schematic_parity": []`` (Issue #7077).
    """
    board, cfg, bundle, committed = _parity_project(mod, tmp_path)
    calls = _fake_run(mod, monkeypatch, stderr=PARITY_SKIPPED_STDERR)
    before = committed.read_bytes()
    with pytest.raises(mod.GateFailure, match="skipped the schematic parity"):
        mod.gate_parity_drc(board, cfg, bundle)
    assert committed.read_bytes() == before
    assert len(calls) == 1


PARITY_RUN_FAULTS = [
    pytest.param({"rc": 3}, "complete report", id="load-failure"),
    pytest.param({"rc": 5}, "status 5", id="unexpected-exit-5"),
    pytest.param({"raw": '{"violations": ['}, "complete report", id="truncated-json"),
    pytest.param({"stderr": PARITY_SKIPPED_STDERR}, "skipped the schematic parity", id="skipped"),
    pytest.param(
        {"reply": {"violations": [], "unconnected_items": []}},
        "schematic_parity",
        id="missing-parity",
    ),
    pytest.param(
        {"reply": {"violations": [], "schematic_parity": []}},
        "unconnected_items",
        id="missing-opens",
    ),
    pytest.param(
        {"reply": {"unconnected_items": [], "schematic_parity": []}},
        "violations",
        id="missing-violations",
    ),
    pytest.param(
        {"reply": {**CLEAN_PARITY_REPORT, "unconnected_items": {}}},
        "unconnected_items",
        id="object-opens",
    ),
    pytest.param(
        {"reply": {**CLEAN_PARITY_REPORT, "unconnected_items": None}},
        "unconnected_items",
        id="null-opens",
    ),
    pytest.param(
        {"reply": {**CLEAN_PARITY_REPORT, "schematic_parity": [None]}},
        "schematic_parity",
        id="null-finding",
    ),
    pytest.param(
        {"reply": {**CLEAN_PARITY_REPORT, "schematic_parity": [{}]}},
        "schematic_parity",
        id="untyped-finding",
    ),
]


@pytest.mark.parametrize(("fault", "reason"), PARITY_RUN_FAULTS)
def test_parity_drc_refuses_invalid_runs_before_writing_staged_evidence(
    mod, tmp_path, monkeypatch, fault, reason
):
    board, cfg, bundle, committed = _parity_project(mod, tmp_path)
    _fake_run(mod, monkeypatch, **fault)
    before = committed.read_bytes()
    with pytest.raises(mod.GateFailure, match=reason):
        mod.gate_parity_drc(board, cfg, bundle)
    assert committed.read_bytes() == before


def test_parity_drc_refuses_a_board_without_its_root_schematic(mod, tmp_path, monkeypatch):
    board, cfg, bundle, committed = _parity_project(mod, tmp_path)
    (board / cfg.schematic).unlink()
    calls = _fake_run(mod, monkeypatch)
    before = committed.read_bytes()
    with pytest.raises(mod.GateFailure, match="root schematic"):
        mod.gate_parity_drc(board, cfg, bundle)
    assert calls == []
    assert committed.read_bytes() == before


def test_parity_drc_refusal_records_the_actual_findings(mod, tmp_path, monkeypatch):
    """Board 04's real parity result: 51 net assignments and one missing U1 field."""
    board, cfg, bundle, committed = _parity_project(mod, tmp_path)
    parity = [{"type": "net_conflict", "severity": "warning"}] * 51 + [
        {"type": "footprint_symbol_field_mismatch", "severity": "warning"}
    ]
    _fake_run(mod, monkeypatch, {**CLEAN_PARITY_REPORT, "schematic_parity": parity})
    with pytest.raises(mod.GateFailure) as refused:
        mod.gate_parity_drc(board, cfg, bundle)
    assert "'parity': 52" in str(refused.value)
    assert "footprint_symbol_field_mismatch=1, net_conflict=51" in str(refused.value)


def test_parity_drc_refuses_a_finding_and_writes_nothing(mod, tmp_path, monkeypatch):
    board, cfg, bundle, committed = _parity_project(mod, tmp_path)
    violation = {"type": "clearance", "severity": "error"}
    _fake_run(mod, monkeypatch, {**CLEAN_PARITY_REPORT, "violations": [violation]})
    before = committed.read_bytes()
    with pytest.raises(mod.GateFailure, match="schematic parity"):
        mod.gate_parity_drc(board, cfg, bundle)
    assert committed.read_bytes() == before


@pytest.mark.parametrize(("fault", "reason"), PARITY_RUN_FAULTS)
def test_parity_refusal_preserves_the_published_package(
    mod, tmp_path, monkeypatch, capsys, unanchored_clock, fault, reason
):
    """A refused comparison publishes nothing: the last package stays as committed."""
    board = _fake_board(tmp_path)
    committed = board / "output" / "native-drc.json"
    committed.write_text(json.dumps(CLEAN_PARITY_REPORT))
    before = {p: p.read_bytes() for p in board.rglob("*") if p.is_file()}
    monkeypatch.setitem(
        mod.rr.BOARDS,
        board.name,
        mod.rr.BoardConfig(
            routed_pcb="output/board_routed.kicad_pcb",
            schematic="output/board.kicad_sch",
            tier="jlcpcb",
            erc=(),
            archives=(("output/manufacturing/kicad_project.zip", ("output",)),),
        ),
    )
    monkeypatch.setitem(
        mod.BUNDLES,
        board.name,
        mod.BundleConfig(manufacturer="jlcpcb", parity_drc_reports=("output/native-drc.json",)),
    )
    monkeypatch.setattr(
        mod, "stage_refill", lambda staged, cfg: {"changed": False, "fill_identical": True}
    )
    monkeypatch.setattr(mod, "gate_saved_fill_drc", lambda staged, cfg: b"")
    _fake_run(mod, monkeypatch, **fault)

    def must_not_replot(*_, **_kwargs):
        raise AssertionError("went past the parity gate")

    monkeypatch.setattr(mod, "stage_replot", must_not_replot)
    assert mod.main([str(board), "--checked-at", "2026-11-28T00:00:00+00:00"]) == 1
    output = capsys.readouterr().out
    assert "REFUSED:" in output and reason in output
    assert f"nothing published for {board.name}" in output
    assert {p: p.read_bytes() for p in board.rglob("*") if p.is_file()} == before


# --------------------------------------------------------------------------- Board 04 on the pinned toolchain
BOARD04 = REPO / "boards" / "04-stm32-devboard"


def _toolchain_refusal() -> str | None:
    """Why the pinned evidence toolchain is unavailable, or ``None`` if it is."""
    from kicad_tools.cli.kicad_toolchain import KiCadEnvironmentError, evidence_toolchain

    try:
        with evidence_toolchain():
            return None
    except KiCadEnvironmentError as exc:
        return str(exc)


@pytest.mark.parametrize(
    "scenario", ["complete_project", "j1_value_changed", "swd_net_changed", "missing_sheet"]
)
def test_board04_parity_gate_sees_the_real_root_sheet(mod, monkeypatch, tmp_path, scenario):
    """The reissued board passes the registered publisher with its matching root sheet.

    A changed component value, a renamed PCB net and a missing schematic each
    exercise a separate reason the original parity gate must refuse publication.
    """
    from kicad_tools.cli.kicad_toolchain import evidence_toolchain

    refusal = _toolchain_refusal()
    if refusal is not None:
        pytest.skip(f"pinned evidence toolchain unavailable: {refusal}")
    real_run = mod.run
    board = tmp_path / "variant" / BOARD04.name
    shutil.copytree(BOARD04, board)
    sheet = board / "output" / "stm32_devboard.kicad_sch"
    if scenario == "j1_value_changed":
        text = sheet.read_text()
        start = text.index('(property "Reference" "J1"')
        end = text.index("(pin", start)
        window = text[start:end]
        assert window.count('(property "Value" "SWD-6"') == 1
        sheet.write_text(
            text[:start]
            + window.replace('(property "Value" "SWD-6"', '(property "Value" "SWD-6-J1"')
            + text[end:]
        )
    elif scenario == "swd_net_changed":
        pcb = board / mod.rr.BOARDS[board.name].routed_pcb
        text = pcb.read_text()
        assert text.count('"/SWDIO"') >= 2
        pcb.write_text(text.replace('"/SWDIO"', '"/WRONG_SWDIO"'))
    elif scenario == "missing_sheet":
        sheet.unlink()

    before = _tree(board)
    reports = []

    def capture(cmd, **kwargs):
        proc = real_run(cmd, **kwargs)
        reports.append(json.loads(Path(cmd[cmd.index("--output") + 1]).read_text()))
        return proc

    monkeypatch.setattr(mod, "run", capture)
    expected = nullcontext() if scenario == "complete_project" else pytest.raises(mod.GateFailure)
    with evidence_toolchain(mounts=[tmp_path]), expected as refused:
        mod.gate_parity_drc(board, mod.rr.BOARDS[board.name], mod.BUNDLES[board.name])
    assert _tree(board) == before
    if scenario == "missing_sheet":
        assert reports == []
        assert "root schematic" in str(refused.value)
        return

    (report,) = reports
    assert report["unconnected_items"] == []
    parity = report["schematic_parity"]
    if scenario == "complete_project":
        assert parity == []
        assert report["violations"] == []
    elif scenario == "j1_value_changed":
        assert report["violations"] == []
        (finding,) = parity
        assert finding["type"] == "footprint_symbol_mismatch"
        assert [item["description"] for item in finding["items"]] == ["Footprint J1"]
        assert "'parity': 1" in str(refused.value)
    else:
        # Renaming the PCB net also removes it from the board's local clearance rules.
        clearance = report["violations"]
        assert len(clearance) == 5
        for violation in clearance:
            assert violation["type"] == "clearance"
            assert any("/WRONG_SWDIO" in item["description"] for item in violation["items"])
        assert [finding["type"] for finding in parity] == ["net_conflict", "net_conflict"]
        assert all("/WRONG_SWDIO" in finding["description"] for finding in parity)
        assert {item["description"] for finding in parity for item in finding["items"]} == {
            "PTH pad 2 [/WRONG_SWDIO] of J1",
            "Pad 34 [/WRONG_SWDIO] of U2 on F.Cu",
        }
        assert "'parity': 2" in str(refused.value)


# --------------------------------------------------------------------------- --check (#10692)
def _tree(root: Path) -> dict[str, str]:
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in root.rglob("*")
        if p.is_file() and "__pycache__" not in p.parts
    }


@pytest.fixture
def unanchored_clock(monkeypatch):
    """``SOURCE_DATE_EPOCH`` absent, as on a fresh runner; whatever ``main`` writes is undone."""
    saved = os.environ.get("SOURCE_DATE_EPOCH")
    monkeypatch.delenv("SOURCE_DATE_EPOCH", raising=False)
    yield
    if saved is None:
        os.environ.pop("SOURCE_DATE_EPOCH", None)
    else:
        os.environ["SOURCE_DATE_EPOCH"] = saved


def test_drift_exit_status_names_the_board_and_its_files(mod, capsys):
    assert mod.drift_exit_status({}) == 0
    assert "DRIFT" not in capsys.readouterr().out

    drift = {"04-stm32-devboard": ["output/readiness/kct-check.json", "readiness.json"]}
    assert mod.drift_exit_status(drift) == 1
    out = capsys.readouterr().out
    assert "04-stm32-devboard" in out
    for name in drift["04-stm32-devboard"]:
        assert name in out


def test_source_date_epoch_accepts_the_committed_z_suffix(mod):
    assert mod._source_date_epoch("2026-11-27T01:36:26Z") == "1795743386"
    assert mod._source_date_epoch("2026-10-13T00:00:00+00:00") == "1791849600"
    with pytest.raises(ValueError):
        mod._source_date_epoch("yesterday")


def test_check_exits_one_on_drift_and_publishes_nothing(
    mod, tmp_path, monkeypatch, unanchored_clock
):
    board = _repin_board(mod, tmp_path, monkeypatch)
    checked_at = "2026-10-18T00:00:00+00:00"
    before = _tree(board)

    assert mod.main([str(board), "--checked-at", checked_at, "--check"]) == 1
    assert _tree(board) == before
    assert os.environ["SOURCE_DATE_EPOCH"] == "1792281600"

    # A real publish reaches the fixed point, after which the same check is clean.
    assert mod.main([str(board), "--checked-at", checked_at]) == 0
    after = _tree(board)
    assert after != before
    assert mod.main([str(board), "--checked-at", checked_at, "--check"]) == 0
    assert _tree(board) == after


def test_check_exits_one_when_a_committed_report_is_edited(
    mod, tmp_path, monkeypatch, unanchored_clock, capsys
):
    board = _repin_board(mod, tmp_path, monkeypatch)
    assert mod.main([str(board), "--checked-at", "2026-10-18T00:00:00+00:00"]) == 0
    report = board / "output" / "drc_report.json"
    edited = b'{"refilled": true, "summary": {"warnings": 5}}'
    report.write_bytes(edited)

    # No --checked-at: the check anchors itself to the value the publish committed.
    assert mod.main([str(board), "--check"]) == 1
    assert report.read_bytes() == edited
    out = capsys.readouterr().out
    assert board.name in out and "output/drc_report.json" in out


def _check_report(rules: dict[str, int], *, noise: str = "") -> bytes:
    violations = [
        {"rule_id": r, "severity": "warning", "message": noise}
        for r, n in rules.items()
        for _ in range(n)
    ]
    return json.dumps(
        {"summary": {"warnings": sum(rules.values())}, "violations": violations}
    ).encode()


def test_check_names_a_stale_check_report_on_a_current_bundle(
    mod, tmp_path, monkeypatch, unanchored_clock, capsys
):
    """A self-consistent bundle whose committed per-rule counts disagree with the checker.

    Issue #10692: Board 04's ``pour_slot`` read 5 against a fresh 4 while the
    archive was current, so the refresh never re-ran the checker.  The stale
    report itself must be named, not just ``readiness.json``.
    """
    board = _repin_board(mod, tmp_path, monkeypatch)
    assert mod.main([str(board), "--checked-at", "2026-10-18T00:00:00+00:00"]) == 0
    report = board / "output" / "manufacturing" / "check-report.json"
    report.write_bytes(_check_report({"pour_slot": 5}))
    monkeypatch.setattr(
        mod, "run_check_report", lambda staged, cfg: _check_report({"pour_slot": 4})
    )
    before = report.read_bytes()

    assert mod.main([str(board), "--check"]) == 1
    assert report.read_bytes() == before
    out = capsys.readouterr().out
    assert "--check DRIFT" in out and "output/manufacturing/check-report.json" in out
    assert "nothing to publish" not in out


def test_check_detects_severity_drift_with_the_same_rule_counts(
    mod, tmp_path, monkeypatch, unanchored_clock, capsys
):
    board = _repin_board(mod, tmp_path, monkeypatch)
    assert mod.main([str(board), "--checked-at", "2026-10-18T00:00:00+00:00"]) == 0
    target = board / "output" / "manufacturing" / "check-report.json"
    old_rows = [
        {"rule_id": "connector_edge_distance", "severity": "warning"},
        {"rule_id": "pad_grid", "severity": "info"},
    ]
    new_rows = [
        {"rule_id": "connector_edge_distance", "severity": "info"},
        {"rule_id": "pad_grid", "severity": "warning"},
    ]
    target.write_text(json.dumps({"violations": old_rows}))
    monkeypatch.setattr(
        mod, "run_check_report", lambda staged, cfg: json.dumps({"violations": new_rows}).encode()
    )
    before = _tree(board)
    assert mod.main([str(board), "--check"]) == 1
    assert _tree(board) == before
    output = capsys.readouterr().out
    assert "--check DRIFT" in output and "output/manufacturing/check-report.json" in output


def test_check_ignores_report_noise_that_is_not_a_rule_count(
    mod, tmp_path, monkeypatch, unanchored_clock
):
    board = _repin_board(mod, tmp_path, monkeypatch)
    assert mod.main([str(board), "--checked-at", "2026-10-18T00:00:00+00:00"]) == 0
    report = board / "output" / "manufacturing" / "check-report.json"
    report.write_bytes(_check_report({"pour_slot": 4}, noise="old wording"))
    monkeypatch.setattr(
        mod, "run_check_report", lambda staged, cfg: _check_report({"pour_slot": 4}, noise="new")
    )
    assert mod.main([str(board), "--check"]) == 0


def test_rule_counts_reads_violations_and_rejects_non_reports(mod):
    assert mod.rule_counts(_check_report({"pour_slot": 2, "x": 1})) == {
        ("pour_slot", "warning"): 2,
        ("x", "warning"): 1,
    }
    assert mod.rule_counts(b"not json") is None
    assert mod.rule_counts(b'{"violations": [{"no_rule": 1}]}') is None
    assert mod.rule_counts(b'{"violations": [{"rule_id": "pour_slot"}]}') is None
    assert mod.rule_counts(b"{}") is None
    assert mod.rule_counts(b'{"violations": "invalid"}') is None
    assert mod.rule_counts(b'{"violations": []}') == {}


def test_check_anchors_each_board_to_its_committed_checked_at(
    mod, tmp_path, monkeypatch, unanchored_clock
):
    seen = []

    def record(board, checked_at, **kwargs):
        seen.append((board.name, checked_at, os.environ["SOURCE_DATE_EPOCH"], kwargs["dry_run"]))
        return []

    monkeypatch.setattr(mod, "refresh_bundle", record)
    anchors = {
        "04-stm32-devboard": "2026-11-27T01:36:26Z",
        "07-matchgroup-test": "2026-10-13T00:00:00+00:00",
    }
    for name, checked_at in anchors.items():
        (tmp_path / name / "output").mkdir(parents=True)
        (tmp_path / name / "output" / "readiness.json").write_text(
            json.dumps({"checked_at": checked_at})
        )

    argv = [*(str(tmp_path / name) for name in anchors), "--check"]
    assert mod.main(argv) == 0
    assert seen == [
        ("04-stm32-devboard", "2026-11-27T01:36:26Z", "1795743386", True),
        ("07-matchgroup-test", "2026-10-13T00:00:00+00:00", "1791849600", True),
    ]

    # A caller's own SOURCE_DATE_EPOCH wins over every board's anchor.
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "caller")
    assert mod.main(argv) == 0
    assert {entry[2] for entry in seen[2:]} == {"caller"}


def test_checked_at_is_required_unless_check_reads_the_committed_one(
    mod, tmp_path, monkeypatch, capsys
):
    board = _repin_board(mod, tmp_path, monkeypatch)
    with pytest.raises(SystemExit) as exc:
        mod.main([str(board)])
    assert exc.value.code == 2
    assert "--checked-at is required unless --check" in capsys.readouterr().err

    # The fake board's readiness.json carries no checked_at.
    with pytest.raises(SystemExit) as exc:
        mod.main([str(board), "--check"])
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "unrecognized arguments" not in err
    assert "unreadable in output/readiness.json" in err

    (board / "output" / "readiness.json").write_text(json.dumps({"checked_at": "soon"}))
    with pytest.raises(SystemExit) as exc:
        mod.main([str(board), "--check"])
    assert exc.value.code == 2
    assert "is not an ISO timestamp" in capsys.readouterr().err


def test_drift_exit_status_never_prints_clean_on_refused_or_blocked(mod, capsys):
    assert mod.drift_exit_status({}, refused=["04-stm32-devboard"]) == 1
    out = capsys.readouterr().out
    assert "nothing to publish" not in out and "REFUSED 04-stm32-devboard" in out
    assert mod.drift_exit_status({}, blocked=["04-stm32-devboard"]) == 1
    out = capsys.readouterr().out
    assert "nothing to publish" not in out and "BLOCKED 04-stm32-devboard" in out


# --------------------------------------------------------------------------- --check remediation (#10727)
DRIVER = "uv run python " + SCRIPT.relative_to(REPO).as_posix()
CHECK_REPORT = "output/manufacturing/check-report.json"
ANCHOR = "2026-10-18T00:00:00+00:00"


def _stale_count_drift(mod, tmp_path, monkeypatch, unanchored_clock, capsys) -> tuple[Path, str]:
    """A current bundle whose committed check report counts differ from a fresh run (5 vs 4).

    Returns the board and the first ``--check``'s output.
    """
    board = _repin_board(mod, tmp_path, monkeypatch)
    # The re-plot branch hashes the routed PCB's rule sidecars; the fake board has none.
    for suffix in (".kicad_pro", ".kicad_dru"):
        (board / "output" / f"board_routed{suffix}").write_text("rules")
    assert mod.main([str(board), "--checked-at", ANCHOR]) == 0
    (board / CHECK_REPORT).write_bytes(_check_report({"pour_slot": 5}))
    (board / "output" / "manufacturing" / "fill-consistency.json").write_text("{}")
    monkeypatch.setattr(
        mod, "run_check_report", lambda staged, cfg: _check_report({"pour_slot": 4})
    )
    assert mod.main([str(board), "--check"]) == 1
    return board, capsys.readouterr().out


def _printed_remediation(out: str) -> list[str]:
    """The driver arguments of the remediation line ``--check`` printed."""
    (line,) = [line.strip() for line in out.splitlines() if line.strip().startswith(DRIVER + " ")]
    return shlex.split(line)[len(DRIVER.split()) :]


def _count_and_list(out: str, claimed: str) -> tuple[int, list[str]]:
    """The count a log line claims, and the indented file lines printed under it."""
    lines = out.splitlines()
    start = next(i for i, line in enumerate(lines) if re.search(claimed, line))
    files = []
    for line in lines[start + 1 :]:
        if not line.startswith("    "):
            break
        files.append(line.strip())
    return int(re.search(claimed, lines[start]).group(1)), files


def _stub_replot(mod, monkeypatch):
    """The forced re-plot path's externals (the plot itself needs kicad-cli); wiring stays real."""
    monkeypatch.setattr(mod, "stage_replot", lambda *a, **k: [])
    monkeypatch.setattr(mod, "stage_project_map", lambda *a, **k: [])
    monkeypatch.setattr(
        mod, "gate_saved_fill_drc", lambda *a: b'{"violations": [], "unconnected_items": []}'
    )
    monkeypatch.setattr(
        mod,
        "stage_refill",
        lambda s, c: {
            "changed": False,
            "before_sha256": "a",
            "after_sha256": "a",
            "fill_identical": True,
            "deltas_mm2": {},
        },
    )


def test_check_remediation_repairs_a_stale_check_report_on_a_current_bundle(
    mod, tmp_path, monkeypatch, unanchored_clock, capsys
):
    """The command ``--check`` names, run as printed, makes the next ``--check`` exit 0.

    Issue #10727: on a current archive a plain refresh never re-runs the checker, so
    "refresh it with this driver (without --check)" published 0 files and left the
    report at ``pour_slot=5``.  The re-plot path is what re-runs the checker.
    """
    board, out = _stale_count_drift(mod, tmp_path, monkeypatch, unanchored_clock, capsys)

    argv = _printed_remediation(out)
    assert "--check" not in argv and "--force-replot" in argv
    assert argv[-2:] == ["--checked-at", ANCHOR]
    assert "re-plotted" in out
    # The job summary prints from "^== --check" onward, so the repair must follow it.
    assert out.index(DRIVER) > out.index("== --check")

    _stub_replot(mod, monkeypatch)
    assert mod.main(argv) == 0
    report = board / CHECK_REPORT
    assert mod.rule_counts(report.read_bytes()) == {("pour_slot", "warning"): 4}
    capsys.readouterr()
    assert mod.main([str(board), "--check"]) == 0


def test_check_remediation_for_a_stale_bundle_is_the_plain_refresh(
    mod, tmp_path, monkeypatch, unanchored_clock, capsys
):
    """The other drift class: a bundle a plain refresh republishes keeps the plain repair."""
    board = _repin_board(mod, tmp_path, monkeypatch)
    assert mod.main([str(board), "--checked-at", ANCHOR, "--check"]) == 1
    out = capsys.readouterr().out

    argv = _printed_remediation(out)
    assert "--force-replot" not in argv and "--check" not in argv
    assert Path(argv[0]).resolve() == board.resolve()
    assert argv[-2:] == ["--checked-at", ANCHOR]
    assert out.index(DRIVER) > out.index("== --check")

    assert mod.main(argv) == 0
    capsys.readouterr()
    assert mod.main([str(board), "--checked-at", ANCHOR, "--check"]) == 0


def test_check_lists_the_targets_the_comparison_added_on_their_own_line(
    mod, tmp_path, monkeypatch, unanchored_clock, capsys
):
    """Issue #10727: ``would publish 0 file(s)`` was followed by the file ``--check`` appended."""
    _, out = _stale_count_drift(mod, tmp_path, monkeypatch, unanchored_clock, capsys)

    assert _count_and_list(out, r"would publish (\d+) file") == (0, [])
    assert _count_and_list(out, r"--check: (\d+) committed check report") == (1, [CHECK_REPORT])
    assert _count_and_list(out, r"DRIFT .*: a fresh run would publish (\d+) file") == (
        1,
        [CHECK_REPORT],
    )


def test_check_remediation_names_each_directory_when_basenames_collide(mod, tmp_path, capsys):
    """Issue #10727: two inputs sharing a basename each get their own repair, in their own class.

    Keyed by basename, the second board overwrote the first's path, anchor and
    check-only class, so the printed line re-plotted the wrong (clean) directory.
    """
    a, b = tmp_path / "A" / "06-diffpair-test", tmp_path / "B" / "06-diffpair-test"
    drift = {str(a): ["output/readiness/kct-check.json"], str(b): ["output/manifest.json"]}
    check_only = {str(a): ["output/readiness/kct-check.json"]}
    boards = {str(a): a, str(b): b}
    anchors = {str(a): ANCHOR, str(b): ANCHOR}

    assert mod.drift_exit_status(drift, check_only=check_only, boards=boards, anchors=anchors) == 1
    repairs = [
        shlex.split(line.strip())[len(DRIVER.split()) :]
        for line in capsys.readouterr().out.splitlines()
        if line.strip().startswith(DRIVER + " ")
    ]
    assert repairs == [
        [str(a), "--force-replot", "--checked-at", ANCHOR],
        [str(b), "--checked-at", ANCHOR],
    ]


def test_check_remediation_keys_two_same_basename_boards_through_main(
    mod, tmp_path, monkeypatch, capsys
):
    """Issue #10727: the collision, end to end through ``main()`` (not just ``drift_exit_status``).

    ``_repin_board`` names every board ``99-fake``, so two calls under different
    parents collide by basename.  Reverting ``key = str(board)`` in ``main()`` to
    ``board.name`` makes A's drift print B's directory as the repair.
    """
    a = _repin_board(mod, tmp_path / "A", monkeypatch)
    b = _repin_board(mod, tmp_path / "B", monkeypatch)
    assert a.name == b.name
    assert mod.main([str(a), str(b), "--checked-at", ANCHOR, "--check"]) == 1
    repairs = [
        shlex.split(line.strip())[len(DRIVER.split()) :]
        for line in capsys.readouterr().out.splitlines()
        if line.strip().startswith(DRIVER + " ")
    ]
    assert [r[0] for r in repairs] == [str(a), str(b)], repairs


def test_check_remediation_quotes_a_checked_at_with_a_space(mod, tmp_path):
    """Issue #10727: ``--checked-at`` accepts ``2026-11-27 01:36:26Z``; the line must stay one argv."""
    spaced = "2026-11-27 01:36:26Z"
    mod._source_date_epoch(spaced)  # the parser accepts it
    line = mod.repair_command(tmp_path / "06-diffpair-test", spaced, force_replot=True)
    assert shlex.split(line)[-2:] == ["--checked-at", spaced]


def test_forced_preview_prints_a_replot_that_repairs_the_report(
    mod, tmp_path, monkeypatch, unanchored_clock, capsys
):
    board, _ = _stale_count_drift(mod, tmp_path, monkeypatch, unanchored_clock, capsys)
    _stub_replot(mod, monkeypatch)
    assert mod.main([str(board), "--force-replot", "--check"]) == 1
    preview = capsys.readouterr().out
    assert CHECK_REPORT in preview

    assert mod.main(_printed_remediation(preview)) == 0
    assert mod.rule_counts((board / CHECK_REPORT).read_bytes()) == {("pour_slot", "warning"): 4}
    assert mod.main([str(board), "--check"]) == 0


def test_printed_repair_applies_each_requested_advisory_and_resolution(
    mod, tmp_path, monkeypatch, capsys
):
    board = _repin_board(mod, tmp_path, monkeypatch)
    assert (
        mod.main(
            [
                str(board),
                "--checked-at",
                ANCHOR,
                "--known-issue",
                "7220:first old advisory:advisory",
                "--known-issue",
                "7221:second old advisory:advisory",
            ]
        )
        == 0
    )
    capsys.readouterr()
    erc_dir, build_dir = tmp_path / "saved ERC", tmp_path / "board build"
    assert (
        mod.main(
            [
                str(board),
                "--check",
                "--reuse-erc",
                str(erc_dir),
                "--build-dir",
                str(build_dir),
                "--resolve-known-issue",
                "7220",
                "--resolve-known-issue",
                "7221",
                "--known-issue",
                "7301:operator's note:advisory",
                "--known-issue",
                "7302:second new advisory:advisory",
            ]
        )
        == 1
    )
    repair = _printed_remediation(capsys.readouterr().out)
    assert mod.main(repair) == 0

    rel = "output/readiness/known-issues.json"
    entries = json.loads((board / rel).read_bytes())["known_issues"]
    assert {row["issue"]: row["summary"] for row in entries} == {
        7301: "operator's note",
        7302: "second new advisory",
    }
    receipt = json.loads((board / "output/readiness.json").read_bytes())
    assert receipt["known_issues"] == entries
    assert receipt["inputs"][rel] == mod.sha256(board / rel)
    assert repair[repair.index("--reuse-erc") + 1] == str(erc_dir)
    assert repair[repair.index("--build-dir") + 1] == str(build_dir)
    assert mod.main([str(board), "--check"]) == 0


def test_drift_workflow_checks_every_bundle_and_never_runs_per_pr(mod):
    workflow = yaml.safe_load((REPO / ".github/workflows/nightly-bundle-drift.yml").read_text())
    triggers = workflow[True] if True in workflow else workflow["on"]
    assert set(triggers) == {"schedule", "workflow_dispatch"}

    job = workflow["jobs"]["bundle-drift"]
    assert job["container"]["image"] == "${{ needs.kicad_pin.outputs.image }}"
    run = next(
        step["run"] for step in job["steps"] if "refresh_bundles_6404.py" in step.get("run", "")
    )
    assert "--check" in run.split()
    assert {Path(word).name for word in run.split() if word.startswith("boards/")} == set(
        mod.BUNDLES
    )


# --------------------------------------------------------------------------- saved-fill and check gates (#10823)
CLEAN_SAVED_FILL_REPORT = {"violations": [], "unconnected_items": []}
SAVED_FILL_RUN_FAULTS = [
    pytest.param({"rc": 1}, "status 1", id="exit-1"),
    pytest.param({"rc": 3}, "could not load the board", id="exit-3-load-failure"),
    pytest.param({"rc": 5}, "status 5", id="exit-5"),
    pytest.param({"rc": -9}, "SIGKILL", id="killed"),
    pytest.param({"raw": ""}, "empty", id="empty-report"),
    pytest.param({"raw": '{"violations": ['}, "not valid JSON", id="truncated-json"),
    pytest.param({"raw": b'{"violations": "\xff"}'}, "not valid UTF-8", id="not-utf8"),
    pytest.param({"reply": {"unconnected_items": []}}, "violations", id="missing-violations"),
    pytest.param({"reply": {"violations": []}}, "unconnected_items", id="missing-opens"),
    pytest.param(
        {"reply": {**CLEAN_SAVED_FILL_REPORT, "unconnected_items": None}},
        "unconnected_items",
        id="null-opens",
    ),
    pytest.param(
        {"reply": {**CLEAN_SAVED_FILL_REPORT, "unconnected_items": {}}},
        "unconnected_items",
        id="object-opens",
    ),
    pytest.param(
        {"reply": {**CLEAN_SAVED_FILL_REPORT, "violations": {}}},
        "violations",
        id="object-violations",
    ),
    pytest.param(
        {"reply": {**CLEAN_SAVED_FILL_REPORT, "violations": [None]}},
        r"violations\[0\]",
        id="null-violation",
    ),
    pytest.param(
        {"reply": {**CLEAN_SAVED_FILL_REPORT, "violations": ["clearance"]}},
        r"violations\[0\]",
        id="string-violation",
    ),
]


@pytest.mark.parametrize(("fault", "reason"), SAVED_FILL_RUN_FAULTS)
def test_saved_fill_drc_refuses_invalid_runs(mod, tmp_path, monkeypatch, fault, reason):
    """A non-zero exit or an incomplete report is a refusal, never a clean board.

    The gate read the exit status not at all, let a truncated report raise
    ``JSONDecodeError`` past the driver's handler and counted a report without
    its ``unconnected_items`` array as zero unconnected (Issue #10823).
    """
    board, cfg = _staged(tmp_path)
    _fake_run(mod, monkeypatch, **fault)
    with pytest.raises(mod.GateFailure, match=reason):
        mod.gate_saved_fill_drc(board, cfg)


def test_saved_fill_findings_refuses_malformed_entries(mod):
    """Every violation must be an object; ``items`` is only inspected for the zone match."""
    for entry in (None, "clearance", ["clearance"], 3):
        with pytest.raises(mod.GateFailure, match=r"violations\[0\] is not an object"):
            mod.saved_fill_findings({"violations": [entry], "unconnected_items": []})
    violation = {"type": "clearance", "severity": "error", "items": None}
    findings = mod.saved_fill_findings({"violations": [violation], "unconnected_items": []})
    assert findings == {"errors": 1, "zone_clearance": 0, "unconnected": 0}
    violation["items"] = ["Zone [GND]", {"description": None}, {"description": "Zone [GND] on In1"}]
    assert (
        mod.saved_fill_findings({"violations": [violation], "unconnected_items": []})[
            "zone_clearance"
        ]
        == 1
    )


@pytest.mark.parametrize(("fault", "reason"), SAVED_FILL_RUN_FAULTS)
def test_saved_fill_refusal_preserves_the_published_package(
    mod, tmp_path, monkeypatch, capsys, unanchored_clock, fault, reason
):
    """A refused saved-fill DRC publishes nothing: the last package stays as committed."""
    board = _fake_board(tmp_path)
    before = _tree(board)
    monkeypatch.setitem(
        mod.rr.BOARDS,
        board.name,
        mod.rr.BoardConfig(
            routed_pcb="output/board_routed.kicad_pcb",
            schematic="output/board.kicad_sch",
            tier="jlcpcb",
            erc=(),
            archives=(("output/manufacturing/kicad_project.zip", ("output",)),),
        ),
    )
    monkeypatch.setitem(mod.BUNDLES, board.name, mod.BundleConfig(manufacturer="jlcpcb"))
    monkeypatch.setattr(
        mod, "stage_refill", lambda staged, cfg: {"changed": False, "fill_identical": True}
    )
    _fake_run(mod, monkeypatch, **fault)

    def must_not_replot(*_, **_kwargs):
        raise AssertionError("went past the saved-fill gate")

    monkeypatch.setattr(mod, "stage_replot", must_not_replot)
    assert mod.main([str(board), "--checked-at", "2026-11-28T00:00:00+00:00"]) == 1
    output = capsys.readouterr().out
    assert "REFUSED:" in output and re.search(reason, output)
    assert f"nothing published for {board.name}" in output
    assert _tree(board) == before


#: A passing report as ``kct check --output`` writes it, verdict and all.
CHECK_PASSING = {
    "summary": {"errors": 0, "warnings": 0, "infos": 0, "passed": True},
    "violations": [],
    "meta_checks": {"overall": "PASSED"},
    "verdict": "pass",
    "exit_code": 0,
}
#: Board 04's check script records no ``verdict``; its accepted warnings ride
#: under a PASSED rollup and it exits 0 (``check_manufacturing.py``).
CHECK_WITH_WARNINGS = {
    "summary": {"errors": 0, "warnings": 4, "infos": 0, "passed": True},
    "violations": [{"rule_id": "pour_slot", "severity": "warning"}] * 4,
    "meta_checks": {"overall": "PASSED"},
}
CHECK_ENCODING_FAULTS = [
    pytest.param(
        {"raw": json.dumps(CHECK_PASSING).encode("utf-16")}, "not valid UTF-8", id="utf-16"
    ),
    pytest.param(
        {"rc": 2, "raw": json.dumps(CHECK_WITH_WARNINGS).encode("utf-32")},
        "not valid UTF-8",
        id="utf-32",
    ),
]
CHECK_RUN_FAULTS = [
    pytest.param({"rc": 1}, "exited with status 1", id="exit-1"),
    pytest.param({"rc": 3}, "exited with status 3", id="exit-3"),
    pytest.param({"rc": -9}, "killed by signal 9", id="killed"),
    pytest.param({"write": False}, "did not produce a report", id="no-report"),
    pytest.param({"raw": ""}, "empty", id="empty-report"),
    pytest.param({"raw": '{"summary": {'}, "not valid JSON", id="truncated-json"),
    pytest.param({"raw": b'{"summary": "\xff"}'}, "not valid UTF-8", id="not-utf8"),
    *CHECK_ENCODING_FAULTS,
    pytest.param({"raw": "[]"}, "summary", id="array-report"),
    pytest.param({"reply": {"violations": []}}, "summary", id="missing-summary"),
    pytest.param({"reply": {"summary": [], "violations": []}}, "summary", id="list-summary"),
    pytest.param({"reply": {"summary": {}}}, "violations", id="missing-violations"),
    pytest.param(
        {"reply": {"summary": {}, "violations": {}}}, "violations", id="object-violations"
    ),
    pytest.param({"rc": 2}, "claims a pass", id="exit-2-verdict-pass"),
    pytest.param(
        {
            "rc": 2,
            "reply": {
                "summary": {"errors": 0, "warnings": 0},
                "violations": [],
                "meta_checks": {"overall": "PASSED"},
            },
        },
        "claims a pass",
        id="exit-2-script-pass",
    ),
]


def _check_cfg(mod, check_script: str | None = None):
    return mod.rr.BoardConfig(
        routed_pcb="output/board_routed.kicad_pcb",
        schematic="output/board.kicad_sch",
        tier="jlcpcb",
        erc=(),
        archives=(),
        check_script=check_script,
    )


def _fake_check(mod, monkeypatch, **fault):
    """``_fake_run`` for the check gate: a fault without a ``reply`` starts from a pass."""
    _fake_run(mod, monkeypatch, fault.pop("reply", CHECK_PASSING), **fault)


@pytest.mark.parametrize("check_script", [None, "check_board.py"], ids=["kct", "script"])
@pytest.mark.parametrize(("fault", "reason"), CHECK_RUN_FAULTS)
def test_run_check_report_refuses_invalid_runs(
    mod, tmp_path, monkeypatch, check_script, fault, reason
):
    """A crashed checker, or a report that is unreadable or contradicts its exit, is refused.

    The run status used to be discarded and only the report's existence checked,
    so a checker that died after a partial write read as having run (Issue #10823).
    """
    board, _ = _staged(tmp_path)
    _fake_check(mod, monkeypatch, **fault)
    with pytest.raises(mod.GateFailure, match=reason):
        mod.run_check_report(board, _check_cfg(mod, check_script))


@pytest.mark.parametrize(
    ("rc", "reply"),
    [
        pytest.param(0, CHECK_PASSING, id="kct-pass"),
        pytest.param(0, CHECK_WITH_WARNINGS, id="script-pass-with-accepted-warnings"),
        pytest.param(
            2, {**CHECK_PASSING, "verdict": "fail", "summary": {"errors": 1}}, id="kct-fail"
        ),
        pytest.param(2, {**CHECK_PASSING, "verdict": "incomplete"}, id="kct-incomplete"),
        pytest.param(
            2, {**CHECK_WITH_WARNINGS, "meta_checks": {"overall": "FAILED"}}, id="script-findings"
        ),
        pytest.param(
            2,
            {
                "summary": {"errors": 0, "warnings": 0},
                "violations": [],
                "meta_checks": {"overall": "FAILED"},
            },
            id="script-meta-failure-without-findings",
        ),
    ],
)
def test_run_check_report_returns_the_report_of_a_completed_check(
    mod, tmp_path, monkeypatch, rc, reply
):
    """Exit 2 with measured findings is a completed check: its report is returned so
    ``publish_blocked`` (Issue #10662) and the ``--check`` comparison (Issue #10692) read it."""
    board, _ = _staged(tmp_path)
    _fake_run(mod, monkeypatch, reply, rc=rc)
    assert mod.run_check_report(board, _check_cfg(mod)) == json.dumps(reply).encode()


@pytest.mark.parametrize(("rc", "refused"), [(0, False), (2, False), (1, True)])
def test_run_check_report_judges_a_real_check_script(mod, tmp_path, rc, refused):
    """End to end through ``subprocess``: the script's own exit status and bytes are judged."""
    board, _ = _staged(tmp_path)
    reply = CHECK_WITH_WARNINGS if rc == 2 else CHECK_PASSING
    # A checker that dies leaves whatever it had written so far.
    written = json.dumps(reply) if rc != 1 else '{"summary": {'
    (board / "check_board.py").write_text(
        "import json, sys\n"
        "from pathlib import Path\n"
        f"Path(sys.argv[2]).write_text({written!r})\n"
        f"sys.exit({rc})\n"
    )
    cfg = _check_cfg(mod, "check_board.py")
    if refused:
        with pytest.raises(mod.GateFailure, match="exited with status 1"):
            mod.run_check_report(board, cfg)
        return
    assert json.loads(mod.run_check_report(board, cfg)) == reply


@pytest.mark.parametrize(("fault", "reason"), CHECK_RUN_FAULTS)
def test_check_refuses_a_check_run_that_did_not_complete(
    mod, tmp_path, monkeypatch, unanchored_clock, capsys, fault, reason
):
    """``--check`` reports REFUSED, never DRIFT, when the fresh check run cannot be read.

    ``stale_check_reports`` read an unreadable fresh report as ``None`` and
    listed every committed report as drifted, naming a re-plot as the repair
    (Issue #10823).
    """
    board = _repin_board(mod, tmp_path, monkeypatch)
    assert mod.main([str(board), "--checked-at", ANCHOR]) == 0
    (board / CHECK_REPORT).write_bytes(_check_report({"pour_slot": 5}))
    before = _tree(board)
    _fake_check(mod, monkeypatch, **fault)

    assert mod.main([str(board), "--check"]) == 1
    output = capsys.readouterr().out
    assert f"== --check REFUSED {board.name}" in output and re.search(reason, output)
    assert "DRIFT" not in output and "nothing to publish" not in output
    assert DRIVER not in output
    assert _tree(board) == before


@pytest.mark.parametrize(
    ("fault", "reason"),
    [pytest.param({"rc": 1}, "exited with status 1", id="exit-1"), *CHECK_ENCODING_FAULTS],
)
def test_replot_refuses_a_check_run_that_did_not_complete(
    mod, tmp_path, monkeypatch, unanchored_clock, capsys, fault, reason
):
    """A re-plot stages its check report through the same gate: a refused run publishes nothing,
    and one that measured findings still publishes it."""
    board = _repin_board(mod, tmp_path, monkeypatch)
    assert mod.main([str(board), "--checked-at", ANCHOR]) == 0
    # The re-plot branch rewrites these; the fake board has neither.
    for name in (CHECK_REPORT, "output/manufacturing/fill-consistency.json"):
        (board / name).write_text("committed")
    for suffix in (".kicad_pro", ".kicad_dru"):
        (board / "output" / f"board_routed{suffix}").write_text("rules")
    _stub_replot(mod, monkeypatch)
    before = _tree(board)

    _fake_check(mod, monkeypatch, **fault)
    assert mod.main([str(board), "--force-replot", "--checked-at", ANCHOR]) == 1
    output = capsys.readouterr().out
    assert "REFUSED:" in output and reason in output
    assert f"nothing published for {board.name}" in output
    assert _tree(board) == before

    findings = {**CHECK_WITH_WARNINGS, "meta_checks": {"overall": "FAILED"}}
    original = json.dumps(findings, indent=2).encode("utf-8-sig")
    _fake_check(mod, monkeypatch, raw=original, rc=2)
    assert mod.main([str(board), "--force-replot", "--checked-at", ANCHOR]) == 0
    assert (board / CHECK_REPORT).read_bytes() == original
