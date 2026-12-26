"""``scripts/boards/refresh_readiness.py`` refuses to re-pin on a failed gate (Issue #6076)."""

from __future__ import annotations

import importlib.util
import json
import shutil
import sys
import zipfile
from dataclasses import replace
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "boards" / "refresh_readiness.py"


@pytest.fixture(scope="module")
def mod():
    spec = importlib.util.spec_from_file_location("refresh_readiness_script", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_deterministic_zip_is_order_independent(mod, tmp_path):
    a, b = tmp_path / "a.zip", tmp_path / "b.zip"
    mod.write_deterministic_zip(a, {"z.txt": b"z", "a/b.txt": b"ab"})
    mod.write_deterministic_zip(b, {"a/b.txt": b"ab", "z.txt": b"z"})
    assert a.read_bytes() == b.read_bytes()
    with zipfile.ZipFile(a) as z:
        assert z.namelist() == ["a/b.txt", "z.txt"]
        assert {i.date_time for i in z.infolist()} == {mod.ZIP_DATE_TIME}


def test_compare_metrics_flags_only_recorded_differences(mod):
    recorded = {"drc_violations": 0, "nets_routed_pct": 100.0, "lvs_clean": True}
    assert mod.compare_metrics(recorded, {**recorded, "lvs_mismatches": 3}) == []
    assert mod.compare_metrics(recorded, {**recorded, "nets_routed_pct": 97.3}) == [
        "nets_routed_pct"
    ]


def _fake_board(root: Path) -> Path:
    board = root / "99-fake"
    mfg = board / "output" / "manufacturing"
    mfg.mkdir(parents=True)
    (board / "output" / "board.kicad_sch").write_text("sch")
    (board / "output" / "board_routed.kicad_pcb").write_text("pcb")
    (board / "output" / "erc_report.json").write_text("{}")
    for name in ("kicad_project.zip", "design-source.zip"):
        with zipfile.ZipFile(mfg / name, "w") as z:
            z.writestr("output/board.kicad_sch", "old")
    (mfg / "manifest.json").write_text(json.dumps({"version": "1.0", "files": {}}) + "\n")
    with zipfile.ZipFile(board / "output" / "manufacturing.zip", "w") as z:
        z.writestr("manifest.json", "old")
    report = {
        "status": "ready",
        "blockers": [],
        "metrics": {"drc_violations": 0, "nets_routed_pct": 100.0, "lvs_clean": True},
        "inputs": {"output/board.kicad_sch": "0" * 64},
        "checked_at": "2026-01-01T00:00:00+00:00",
    }
    (board / "output" / "readiness.json").write_text(json.dumps(report, indent=2) + "\n")
    return board


def test_metric_regression_publishes_nothing(mod, tmp_path, monkeypatch):
    board = _fake_board(tmp_path)
    before = {p: p.read_bytes() for p in board.rglob("*") if p.is_file()}
    monkeypatch.setitem(
        mod.BOARDS,
        board.name,
        mod.BoardConfig(
            routed_pcb="output/board_routed.kicad_pcb",
            schematic="output/board.kicad_sch",
            tier="jlcpcb",
            erc=(mod.ErcJob("x.json", "output", "board.kicad_sch", ("output/erc_report.json",)),),
            archives=(
                ("output/manufacturing/kicad_project.zip", (".",)),
                ("output/manufacturing/design-source.zip", (".",)),
            ),
        ),
    )
    clean_erc = json.dumps({"sheets": [{"violations": []}], "date": "now"}).encode()
    monkeypatch.setattr(mod, "native_erc", lambda *a, **k: clean_erc)
    monkeypatch.setattr(mod, "gate_native_drc", lambda *a: (0, b"{}"))
    monkeypatch.setattr(mod, "gate_kct_check", lambda *a: (True, 0))
    monkeypatch.setattr(mod, "gate_net_status", lambda *a: 97.3)  # one net lost
    monkeypatch.setattr(mod, "gate_sync", lambda *a: None)

    with pytest.raises(mod.GateFailure, match="nets_routed_pct"):
        mod.refresh(board, "2026-10-09T00:00:00+00:00")
    after = {p: p.read_bytes() for p in board.rglob("*") if p.is_file()}
    assert after == before


def test_failed_gate_publishes_nothing(mod, tmp_path, monkeypatch):
    board = _fake_board(tmp_path)
    before = {p: p.read_bytes() for p in board.rglob("*") if p.is_file()}
    monkeypatch.setitem(
        mod.BOARDS,
        board.name,
        mod.BoardConfig(
            routed_pcb="output/board_routed.kicad_pcb",
            schematic="output/board.kicad_sch",
            tier="jlcpcb",
            erc=(),
            archives=(),
        ),
    )

    def drc_fails(*_):
        raise mod.GateFailure("native DRC has errors or unconnected items")

    monkeypatch.setattr(mod, "gate_native_drc", drc_fails)
    with pytest.raises(mod.GateFailure, match="native DRC"):
        mod.refresh(board, "2026-10-09T00:00:00+00:00")
    assert {p: p.read_bytes() for p in board.rglob("*") if p.is_file()} == before


# --------------------------------------------------------------------------- Issue #6269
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


def _hooked_board(mod, tmp_path, monkeypatch, warnings: int) -> Path:
    board = _fake_board(tmp_path)
    (board / "check_board.py").write_text(_CHECK_SCRIPT)
    (board / "warnings.txt").write_text(str(warnings))
    import kicad_tools.cli.board_readiness as board_readiness

    # read_readiness() itself is covered elsewhere; this fake report is minimal.
    monkeypatch.setattr(
        board_readiness, "read_readiness", lambda _b: {"status": "ready", "blockers": []}
    )
    monkeypatch.setitem(
        mod.BOARDS,
        board.name,
        mod.BoardConfig(
            routed_pcb="output/board_routed.kicad_pcb",
            schematic="output/board.kicad_sch",
            tier="jlcpcb-tier1",
            erc=(),
            check_script="check_board.py",
            archives=(),
        ),
    )

    def generic_check_must_not_run(*_):
        raise AssertionError("kct check ran although the board has a check hook")

    monkeypatch.setattr(mod, "gate_kct_check", generic_check_must_not_run)
    monkeypatch.setattr(mod, "gate_native_drc", lambda *a: (0, b"{}"))
    monkeypatch.setattr(mod, "gate_net_status", lambda *a: 100.0)
    monkeypatch.setattr(mod, "gate_sync", lambda *a: None)
    return board


def test_board_check_hook_replaces_kct_check(mod, tmp_path, monkeypatch):
    board = _hooked_board(mod, tmp_path, monkeypatch, warnings=0)
    published = mod.refresh(board, "2026-10-14T00:00:00+00:00", dry_run=True)
    assert "output/readiness.json" in published


def test_refusing_board_check_hook_publishes_nothing(mod, tmp_path, monkeypatch):
    board = _hooked_board(mod, tmp_path, monkeypatch, warnings=1)
    before = {p: p.read_bytes() for p in board.rglob("*") if p.is_file()}
    with pytest.raises(mod.GateFailure, match="check_board.py failed"):
        mod.refresh(board, "2026-10-14T00:00:00+00:00")
    assert {p: p.read_bytes() for p in board.rglob("*") if p.is_file()} == before


@pytest.mark.parametrize(
    ("data", "ok"),
    [
        ({"summary": {"errors": 0, "warnings": 0}}, True),
        ({"summary": {"errors": 1, "warnings": 0}}, False),
        ({"summary": {"errors": 0, "warnings": 2}}, False),
        ({"summary": {}}, False),  # a report without counts never passes
    ],
)
def test_check_report_verdict_requires_clean_summary(mod, data, ok):
    meta = {k: {"status": "PASSED"} for k in ("drc", "erc", "lvs", "manifest")}
    report = {**data, "meta_checks": meta}
    if ok:
        assert mod.check_report_verdict(report, "x") == (True, 0)
    else:
        with pytest.raises(mod.GateFailure):
            mod.check_report_verdict(report, "x")
    meta["manifest"] = {"status": "FAILED"}
    with pytest.raises(mod.GateFailure):
        mod.check_report_verdict(report, "x")


def test_board04_uses_its_own_manufacturing_check(mod):
    cfg = mod.BOARDS["04-stm32-devboard"]
    assert cfg.check_script == "check_manufacturing.py"
    board = mod.REPO_ROOT / "boards" / "04-stm32-devboard"
    assert (board / cfg.check_script).is_file()
    assert (board / cfg.routed_pcb).is_file() and (board / cfg.schematic).is_file()


# --------------------------------------------------------------------------- Issue #7261
def _warned_report(*pads: str, rule: str = "thermal_asymmetry") -> dict:
    meta = {k: {"status": "PASSED"} for k in ("drc", "erc", "lvs", "manifest")}
    violations = [
        {"rule_id": rule, "severity": "warning", "items": [pad.rpartition("-")[0], pad]}
        for pad in pads
    ]
    summary = {"errors": 0, "warnings": len(violations)}
    return {"summary": summary, "meta_checks": meta, "violations": violations}


_C10 = ("thermal_asymmetry", "C10", "C10-2")
_C11 = ("thermal_asymmetry", "C11", "C11-2")


def test_known_issue_allowance_tolerates_exactly_the_recorded_warnings(mod):
    allowance = {_C10: 7220, _C11: 7220}
    assert mod.check_report_verdict(_warned_report("C10-2", "C11-2"), "x", allowance)
    for report in (
        _warned_report("C10-2", "C11-2", "C12-2"),  # an extra, unlisted finding
        _warned_report("C10-2", "C12-2"),  # swapped identity, unchanged count
        _warned_report("C10-2"),  # C11-2 no longer fires: stale entry
        _warned_report("C10-2", "C11-2", "C11-2"),  # a listed identity repeated
        _warned_report("C10-2", "C11-2", rule="via_at_pad_edge"),  # same pads, other rule
    ):
        with pytest.raises(mod.GateFailure):
            mod.check_report_verdict(report, "x", allowance)
    mismatched = _warned_report("C10-2")
    mismatched["summary"]["warnings"] = 2  # summary disagrees with findings
    with pytest.raises(mod.GateFailure):
        mod.check_report_verdict(mismatched, "x", {_C10: 7220})


def test_allowance_comes_from_the_boards_recorded_known_issues(mod, tmp_path):
    board = tmp_path / "board"
    (board / "output").mkdir(parents=True)
    entry = {
        "issue": 7220,
        "kind": "advisory",
        "summary": "s",
        "recorded": "2026-10-18",
        "warnings": [{"rule": "thermal_asymmetry", "ref": "C10", "pad": "C10-2"}],
    }
    (board / "output" / "readiness.json").write_text(json.dumps({"known_issues": [entry]}))
    assert mod.known_issue_allowance(board) == {_C10: 7220}
    (board / "output" / "readiness.json").write_text(json.dumps({}))
    assert mod.known_issue_allowance(board) == {}


def test_located_rule_findings_are_tolerated_exactly_where_recorded(mod):
    """Issue #11373: a warning that names no ref/pad is tolerated only at its location."""
    allowance = {("tht_smd_spacing", "", "@141.81/118.95"): 11375}

    def located(rule, x, y):
        return {"rule_id": rule, "severity": "warning", "location": [x, y], "items": []}

    def report(*violations):
        meta = {k: {"status": "PASSED"} for k in ("drc", "erc", "lvs", "manifest")}
        return {
            "summary": {"errors": 0, "warnings": len(violations)},
            "meta_checks": meta,
            "violations": list(violations),
        }

    recorded = located("tht_smd_spacing", 141.813, 118.95)
    assert mod.check_report_verdict(report(recorded), "x", allowance)
    for unaccepted in (
        report(),  # the recorded gap no longer fires: stale
        report(located("tht_smd_spacing", 152.384, 119.025)),  # another gap, same rule
        report(located("mask_to_copper", 141.813, 118.95)),  # another rule, same spot
        report(recorded, recorded),  # the listed identity repeated
        report({"rule_id": "tht_smd_spacing", "severity": "warning"}),  # no location
    ):
        with pytest.raises(mod.GateFailure):
            mod.check_report_verdict(unaccepted, "x", allowance)


_NO_REFRESH_CONFIG = {"03-usb-joystick"}


def test_every_demo_board_has_a_refresh_config(mod):
    boards = sorted(p.name for p in (mod.REPO_ROOT / "boards").glob("0[0-7]-*") if p.is_dir())
    assert len(boards) == 8
    assert not _NO_REFRESH_CONFIG & set(mod.BOARDS)  # stale exemption
    boards = [b for b in boards if b not in _NO_REFRESH_CONFIG]
    for name in boards:
        cfg = mod.BOARDS[name]
        board = mod.REPO_ROOT / "boards" / name
        assert (board / cfg.routed_pcb).is_file(), name
        assert (board / cfg.schematic).is_file(), name
        for archive, _ in cfg.archives:
            assert (board / archive).is_file(), (name, archive)
        for job in cfg.erc:
            assert (board / job.directory / job.schematic).is_file(), (name, job.key)


def test_outer_archive_members_resolve_against_committed_tree(mod, tmp_path):
    """Rebuilding ``output/manufacturing.zip`` finds every member (needs no KiCad).

    Boards 00-02 prefix members with ``manufacturing/``; a search root that
    ignores that refused them all (Issue #7273 review).
    """

    for name, cfg in mod.BOARDS.items():
        board = mod.REPO_ROOT / "boards" / name
        if not (board / "output" / "manufacturing.zip").is_file():
            continue
        staged = tmp_path / name
        shutil.copytree(board / "output", staged / "output")
        mod.rebuild_archive(
            staged / "output" / "manufacturing.zip", [staged / s for s in cfg.bundle_search]
        )


def test_board05_recipe_zip_refreshes_to_the_published_layout(mod, tmp_path):
    from kicad_tools.cli.readiness_cmd import write_manufacturing_archive

    mfg = tmp_path / "manufacturing"
    (mfg / "gerbers").mkdir(parents=True)
    (mfg / "gerbers/gerbers.zip").write_bytes(b"plots")
    (mfg / "manifest.json").write_bytes(b"original manifest")
    archive = write_manufacturing_archive(mfg)
    names = {"gerbers/gerbers.zip", "manifest.json"}
    with zipfile.ZipFile(archive) as raw:
        assert set(raw.namelist()) == {f"manufacturing/{name}" for name in names}

    (mfg / "manifest.json").write_bytes(b"updated manifest")
    assert set(mod.rebuild_archive(archive, [mfg], flat_bundle_members=names)) == names
    with zipfile.ZipFile(archive) as published:
        assert set(published.namelist()) == names
        assert all(published.read(name) == (mfg / name).read_bytes() for name in names)
    final_bytes = archive.read_bytes()
    assert mod.rebuild_archive(archive, [mfg], flat_bundle_members=names) == []
    assert archive.read_bytes() == final_bytes


def test_board05_first_refresh_after_renders_join_the_bundle(mod, tmp_path):
    """Issue #11919: a fresh recipe bundle lacks the renders and design sources the
    committed inventory carries; rewriting the outer bundle once lets the refresh in."""
    from kicad_tools.cli.readiness_cmd import write_manufacturing_archive

    mfg = tmp_path / "manufacturing"
    (mfg / "gerbers").mkdir(parents=True)
    (mfg / "gerbers/gerbers.zip").write_bytes(b"plots")
    (mfg / "manifest.json").write_bytes(b"recipe manifest")
    archive = write_manufacturing_archive(mfg)

    # The recipe leaves a 31-member bundle; renders and design sources join it afterwards.
    (mfg / "renders").mkdir()
    (mfg / "renders/pcb-front.svg").write_bytes(b"<svg/>")
    (mfg / "design-source.zip").write_bytes(b"sources")
    inventory = {
        "gerbers/gerbers.zip",
        "renders/pcb-front.svg",
        "design-source.zip",
        "manifest.json",
    }
    with pytest.raises(mod.GateFailure, match="archive inventory differs from the manifest"):
        mod.rebuild_archive(archive, [mfg], flat_bundle_members=inventory)

    # The documented step: rewrite the outer bundle from the bundle directory.
    write_manufacturing_archive(mfg)
    assert set(mod.rebuild_archive(archive, [mfg], flat_bundle_members=inventory)) == inventory
    with zipfile.ZipFile(archive) as published:
        assert set(published.namelist()) == inventory


@pytest.mark.parametrize(
    "members",
    [
        ["manifest.json", "manufacturing/artwork.zip"],
        ["manufacturing/manifest.json"],
        ["manufacturing/manifest.json", "manufacturing/artwork.zip", "extra.pdf"],
    ],
)
def test_board05_rejects_an_incomplete_or_mixed_recipe_zip(mod, tmp_path, members):
    mfg = tmp_path / "manufacturing"
    mfg.mkdir()
    archive = tmp_path / "manufacturing.zip"
    mod.write_deterministic_zip(archive, dict.fromkeys(members, b"old"))
    raw = archive.read_bytes()
    with pytest.raises(mod.GateFailure, match="inventory"):
        mod.rebuild_archive(archive, [mfg], flat_bundle_members={"artwork.zip", "manifest.json"})
    assert archive.read_bytes() == raw


@pytest.mark.parametrize("selection", ["bare", "stem", "explicit"])
def test_refresh_uses_selected_map_for_delivered_board(mod, tmp_path, selection):
    out = tmp_path / "output"
    out.mkdir()
    pcb = out / "board_routed.kicad_pcb"
    schematic = out / "board.kicad_sch"
    pcb.touch()
    schematic.touch()
    bare = out / "net_class_map.json"
    bare.write_bytes(b"bare")
    if selection != "bare":
        (out / "board_routed.net_class_map.json").write_bytes(b"stem")
    if selection == "explicit":
        (tmp_path / "chosen.json").write_bytes(b"explicit")
        (out / "readiness.json").write_text('{"selected_net_class_map":"chosen.json"}')
    derived, replaces = mod.delivered_project_members(pcb, schematic)
    archive = out / "kicad_project.zip"
    member = "board.net_class_map.json"
    mod.write_deterministic_zip(archive, {member: b"old"})
    assert mod.rebuild_archive(archive, [out], derived=derived, replaces=replaces) == [member]
    with zipfile.ZipFile(archive) as z:
        assert z.read(member) == selection.encode()
    mod.write_deterministic_zip(archive, {schematic.name: b""})
    before = archive.read_bytes()
    assert mod.rebuild_archive(archive, [out], derived=derived, replaces=replaces) == []
    assert archive.read_bytes() == before


def _legacy_board(tmp_path, selection):
    """A board whose archive keeps the checked ``board_routed`` basename (Issue #10637)."""
    out = tmp_path / "output"
    out.mkdir()
    pcb = out / "board_routed.kicad_pcb"
    schematic = out / "board.kicad_sch"
    pcb.write_bytes(b"routed")
    schematic.write_bytes(b"sch")
    (out / "board_routed.kicad_pro").write_bytes(b"pro")
    (out / "net_class_map.json").write_bytes(b"bare")
    if selection != "bare":
        (out / "board_routed.net_class_map.json").write_bytes(b"stem")
    if selection == "explicit":
        (tmp_path / "chosen.json").write_bytes(b"explicit")
        (out / "readiness.json").write_text('{"selected_net_class_map":"chosen.json"}')
    return out, pcb, schematic


@pytest.mark.parametrize(
    ("selection", "member"),
    [
        ("bare", "net_class_map.json"),
        ("stem", "board_routed.net_class_map.json"),
        ("explicit", "net_class_map.json"),
    ],
)
def test_legacy_archive_map_member_follows_the_selected_source(mod, tmp_path, selection, member):
    out, pcb, schematic = _legacy_board(tmp_path, selection)
    archive = out / "kicad_project.zip"
    mod.write_deterministic_zip(
        archive, {"board_routed.kicad_pcb": b"routed", "board_routed.kicad_pro": b"pro"}
    )
    names = ["board_routed.kicad_pcb", "board_routed.kicad_pro"]
    # A plain refresh never grows a legacy member list ...
    assert mod.legacy_net_class_map_member(names, pcb, schematic) == {}
    before = archive.read_bytes()
    assert mod.rebuild_archive(archive, [out]) == []
    assert archive.read_bytes() == before
    # ... but the producer that owns the bundle can add the selected map.
    pinned = mod.legacy_net_class_map_member(names, pcb, schematic, add=True)
    assert pinned == {member: selection.encode()}
    assert mod.rebuild_archive(archive, [out], additional_members=tuple(pinned), pinned=pinned) == [
        member
    ]
    with zipfile.ZipFile(archive) as z:
        assert z.read(member) == selection.encode()
        assert z.read("board_routed.kicad_pcb") == b"routed"
        assert z.read("board_routed.kicad_pro") == b"pro"
    # An archived map is then refreshed from the selected source on a plain refresh.
    names = [*names, member]
    pinned = mod.legacy_net_class_map_member(names, pcb, schematic)
    assert pinned == {member: selection.encode()}
    selected = {
        "bare": out / "net_class_map.json",
        "stem": out / "board_routed.net_class_map.json",
        "explicit": tmp_path / "chosen.json",
    }[selection]
    selected.write_bytes(b"changed")
    pinned = mod.legacy_net_class_map_member(names, pcb, schematic)
    assert mod.rebuild_archive(archive, [out], pinned=pinned) == [member]
    with zipfile.ZipFile(archive) as z:
        assert z.read(member) == b"changed"


def test_delivered_layout_archive_takes_no_legacy_map_member(mod, tmp_path):
    out, pcb, schematic = _legacy_board(tmp_path, "bare")
    names = ["board.kicad_pcb", "board.kicad_pro", "board.kicad_sch"]
    assert mod.legacy_net_class_map_member(names, pcb, schematic, add=True) == {}


def test_rebuild_archive_refreshes_the_delivered_project_members(mod, tmp_path):
    """A package filed under the root sheet's basename refreshes from the routed board (#10108)."""
    out = tmp_path / "output"
    out.mkdir()
    (out / "board.kicad_sch").write_text("sch")
    (out / "board.kicad_pcb").write_bytes(b"unrouted placement")
    (out / "board.kicad_pro").write_bytes(b'{"unrouted": true}')
    (out / "board_routed.kicad_pcb").write_bytes(b"routed v2")
    (out / "board_routed.kicad_pro").write_bytes(
        b'{"meta": {"filename": "board_routed.kicad_pro"}}'
    )
    (out / "board_routed.kicad_dru").write_bytes(b"(version 1)")
    pcb = out / "board_routed.kicad_pcb"
    derived, replaces = mod.delivered_project_members(pcb, out / "board.kicad_sch")
    assert sorted(derived) == [
        "VERSION.md",
        "board.kicad_dru",
        "board.kicad_pcb",
        "board.kicad_pro",
    ]
    assert replaces == {
        "board_routed.kicad_dru",
        "board_routed.kicad_pcb",
        "board_routed.kicad_pro",
    }
    archive = tmp_path / "kicad_project.zip"
    mod.write_deterministic_zip(
        archive,
        {
            "VERSION.md": derived["VERSION.md"],
            "board.kicad_dru": derived["board.kicad_dru"],
            "board.kicad_pcb": b"routed v1",
            "board.kicad_pro": derived["board.kicad_pro"],
            "board.kicad_sch": b"sch",
        },
    )

    assert mod.rebuild_archive(archive, [out], derived=derived, replaces=replaces) == [
        "board.kicad_pcb"
    ]
    with zipfile.ZipFile(archive) as z:
        assert z.read("board.kicad_pcb") == b"routed v2"
        assert z.read("board.kicad_pro") == b'{"meta": {"filename": "board.kicad_pro"}}'
    assert mod.rebuild_archive(archive, [out], derived=derived, replaces=replaces) == []

    # A bundle written before the renaming -- boards 05-07 file the unrouted
    # original project beside the routed one -- refreshes member by member.
    legacy = tmp_path / "legacy.zip"
    mod.write_deterministic_zip(
        legacy,
        {
            "board.kicad_pro": b'{"unrouted": true}',
            "board.kicad_sch": b"sch",
            "board_routed.kicad_pcb": b"routed v1",
            "board_routed.kicad_pro": b'{"meta": {"filename": "older.kicad_pro"}}',
        },
    )
    assert mod.rebuild_archive(legacy, [out], derived=derived, replaces=replaces) == [
        "board_routed.kicad_pcb",
        "board_routed.kicad_pro",
    ]
    with zipfile.ZipFile(legacy) as z:
        assert z.read("board.kicad_pro") == b'{"unrouted": true}'
        assert z.read("board_routed.kicad_pcb") == b"routed v2"
        assert (
            z.read("board_routed.kicad_pro") == b'{"meta": {"filename": "board_routed.kicad_pro"}}'
        )

    (out / "board.kicad_pcb").rename(out / "placement.kicad_pcb")
    (out / "board_routed.kicad_pcb").rename(out / "board.kicad_pcb")
    (out / "board_routed.kicad_pro").rename(out / "board.kicad_pro")
    (out / "board_routed.kicad_dru").rename(out / "board.kicad_dru")
    assert mod.delivered_project_members(out / "board.kicad_pcb", out / "board.kicad_sch") == (
        {},
        frozenset(),
    )


# ---------------------------------------------------------------- known issues (#7323)
CHECKED_AT = "2026-10-18T00:00:00+00:00"
ADVISORY = "7220:one-sided thermal:advisory"


def _evidence(board: Path) -> Path:
    return board / "output" / "readiness" / "known-issues.json"


def test_known_issue_flag_binds_the_evidence_file_into_inputs(mod, tmp_path, monkeypatch):
    board = _hooked_board(mod, tmp_path, monkeypatch, warnings=0)
    published = mod.refresh(board, CHECKED_AT, known_issue=[ADVISORY])

    assert "output/readiness/known-issues.json" in published
    report = json.loads((board / "output" / "readiness.json").read_text())
    assert [e["issue"] for e in report["known_issues"]] == [7220]
    assert json.loads(_evidence(board).read_text()) == {"known_issues": report["known_issues"]}
    assert report["inputs"]["output/readiness/known-issues.json"] == mod.sha256(_evidence(board))


def test_known_issue_naming_an_identity_that_no_longer_fires_refuses_as_stale(
    mod, tmp_path, monkeypatch
):
    board = _hooked_board(mod, tmp_path, monkeypatch, warnings=0)
    with pytest.raises(mod.GateFailure):
        mod.refresh(
            board, CHECKED_AT, known_issue=["7220:thermal:advisory:thermal_asymmetry@C10-2"]
        )


def test_resolve_known_issue_flag_drops_entry_file_and_binding(mod, tmp_path, monkeypatch):
    board = _hooked_board(mod, tmp_path, monkeypatch, warnings=0)
    mod.refresh(board, CHECKED_AT, known_issue=["7220:thermal:advisory"])
    assert _evidence(board).is_file()

    published = mod.refresh(board, CHECKED_AT, resolve_known_issue=["#7220"])

    assert "output/readiness/known-issues.json (removed)" in published
    report = json.loads((board / "output" / "readiness.json").read_text())
    assert "known_issues" not in report
    assert "output/readiness/known-issues.json" not in report["inputs"]
    assert not _evidence(board).exists()


def test_resolving_an_unrecorded_issue_publishes_nothing(mod, tmp_path, monkeypatch):
    board = _hooked_board(mod, tmp_path, monkeypatch, warnings=0)
    before = {p: p.read_bytes() for p in board.rglob("*") if p.is_file()}
    with pytest.raises(mod.GateFailure, match="not recorded on this board"):
        mod.refresh(board, CHECKED_AT, resolve_known_issue=["7220"])
    assert {p: p.read_bytes() for p in board.rglob("*") if p.is_file()} == before


def test_dry_run_with_known_issue_leaves_the_board_untouched(mod, tmp_path, monkeypatch):
    board = _hooked_board(mod, tmp_path, monkeypatch, warnings=0)
    before = {p: p.read_bytes() for p in board.rglob("*") if p.is_file()}
    mod.refresh(board, CHECKED_AT, dry_run=True, known_issue=["7220:thermal:advisory"])
    assert {p: p.read_bytes() for p in board.rglob("*") if p.is_file()} == before


# ---------------------------------------------------------------------------
# Issue #7337: saved copper must equal an independent refill.
# ---------------------------------------------------------------------------


def _fill_board(tmp_path: Path):
    board = tmp_path / "board"
    (board / "output").mkdir(parents=True)
    (board / "output" / "x_routed.kicad_pcb").write_text("(kicad_pcb)")
    return board


@pytest.mark.parametrize("refilled_f", [1438.71334, 1457.428272])
def test_gate_fill_identity_refuses_a_divergent_saved_fill(mod, tmp_path, monkeypatch, refilled_f):
    from kicad_tools.cli import readiness_cmd

    board = _fill_board(tmp_path)
    cfg = mod.BoardConfig(
        routed_pcb="output/x_routed.kicad_pcb",
        schematic="output/x.kicad_sch",
        tier="jlcpcb",
        erc=(),
    )
    real_engines = readiness_cmd.Engines
    monkeypatch.setattr(
        readiness_cmd,
        "Engines",
        lambda: real_engines(
            refill=lambda pcb: readiness_cmd.EngineRun(ok=True),
            fill_areas=lambda pcb: (
                {"F.Cu": 1438.71334} if "fill-refilled" not in pcb.parts else {"F.Cu": refilled_f}
            ),
        ),
    )
    if refilled_f == 1438.71334:
        assert mod.gate_fill_identity(board, cfg) == {}
    else:
        with pytest.raises(mod.GateFailure, match=r"F\.Cu 18\.714932 mm\^2"):
            mod.gate_fill_identity(board, cfg)


def test_native_drc_gate_runs_the_fill_identity_gate(mod, tmp_path, monkeypatch):
    """A clean refilled DRC alone no longer certifies the saved fill."""
    board = _fill_board(tmp_path)
    cfg = mod.BoardConfig(
        routed_pcb="output/x_routed.kicad_pcb",
        schematic="output/x.kicad_sch",
        tier="jlcpcb",
        erc=(),
    )

    def fake_drc(cmd, **_):
        Path(cmd[cmd.index("--output") + 1]).write_text(
            json.dumps({"violations": [], "unconnected_items": []})
        )

    def divergent(*_):
        raise mod.GateFailure("saved copper differs from an independent refill: F.Cu 1 mm^2")

    monkeypatch.setattr(mod, "run", fake_drc)
    monkeypatch.setattr(mod, "gate_fill_identity", divergent)
    with pytest.raises(mod.GateFailure, match="independent refill"):
        mod.gate_native_drc(board, cfg)


@pytest.mark.parametrize(
    "bad_copy", ["output/readiness/native-drc.json", "output/manufacturing/native-drc.json"]
)
@pytest.mark.parametrize(
    ("change", "value", "exit_code"),
    [
        ("violations", [{"type": "lib_footprint_issues", "severity": "warning", "items": []}], 2),
        ("kicad_version", "0.0.0", 2),
        ("included_severities", ["warning"], 2),
        ("included_severities", ["error"], 2),
        ("ignored_checks", [{"key": "lib_footprint_issues"}], 2),
        ("ignored_checks", None, 2),
        ("violations", None, 2),
        ("violations", [{"type": "clearance", "severity": "error", "items": []}], 1),
        (
            "unconnected_items",
            [{"type": "unconnected_items", "severity": "warning", "items": []}],
            1,
        ),
        ("schematic_parity", [{"type": "missing_footprint", "severity": "error", "items": []}], 1),
        ("unconnected_items", None, 2),
        ("schematic_parity", {}, 2),
        ("violations", [{"type": "clearance", "severity": "unknown", "items": []}], 2),
    ],
)
def test_recipe_native_drc_refuses_before_any_publication(
    mod, tmp_path, monkeypatch, bad_copy, change, value, exit_code
):
    from contextlib import nullcontext

    from kicad_tools.cli.kicad_toolchain import PINNED_KICAD_VERSION

    board = _fake_board(tmp_path).rename(tmp_path / "05-bldc-motor-controller")
    config = mod.BOARDS[board.name]
    pcb = board / config.routed_pcb
    pcb.write_bytes(b"measured PCB")
    clean = {
        "pcb_sha256": mod.sha256(pcb),
        "kicad_version": PINNED_KICAD_VERSION,
        "included_severities": ["error", "warning"],
        "ignored_checks": [],
        "violations": [],
        "unconnected_items": [],
        "schematic_parity": [],
    }
    for name in config.recipe_drc_reports:
        target = board / name
        target.parent.mkdir(exist_ok=True)
        target.write_text(json.dumps(clean))
    invalid = clean.copy()
    if value is None:
        del invalid[change]
    else:
        invalid[change] = value
    (board / bad_copy).write_text(json.dumps(invalid))
    before = {p: p.read_bytes() for p in board.rglob("*") if p.is_file()}
    monkeypatch.setattr(mod, "evidence_toolchain", lambda **kwargs: nullcontext())
    monkeypatch.setattr(
        mod, "native_erc", lambda *args: pytest.fail("recipe DRC must be checked first")
    )
    saved_erc = tmp_path / "saved-erc"

    assert (
        mod.main([str(board), "--checked-at", "2026-12-02T23:39:00Z", "--save-erc", str(saved_erc)])
        == exit_code
    )
    assert {p: p.read_bytes() for p in board.rglob("*") if p.is_file()} == before
    assert not saved_erc.exists()


# --------------------------------------------------------------------------- Issue #7283
@pytest.mark.parametrize("recipe_binding", ["current", "previous", "missing", "malformed"])
def test_drc_report_copies_are_written_and_recorded_in_report_sources(
    mod, tmp_path, monkeypatch, recipe_binding
):
    board = _fake_board(tmp_path)
    recipe_rel = "output/manufacturing/recipe-drc.json"
    recipe_file = board / recipe_rel
    pcb_sha = mod.sha256(board / "output" / "board_routed.kicad_pcb")
    from kicad_tools.cli.kicad_toolchain import PINNED_KICAD_VERSION

    recipe_data = {
        "pcb_sha256": pcb_sha if recipe_binding == "current" else "0" * 64,
        "kicad_version": PINNED_KICAD_VERSION,
        "included_severities": ["error", "warning"],
        "ignored_checks": [{"key": "lib_footprint_mismatch"}],
        "violations": [{"type": "silk_over_copper", "severity": "warning", "items": []}],
        "unconnected_items": [],
        "schematic_parity": [],
    }
    if recipe_binding != "missing":
        recipe_file.write_text(
            "broken JSON" if recipe_binding == "malformed" else json.dumps(recipe_data)
        )
    (board / "output" / "drc_report.json").write_text("{}")
    (board / "output" / "manufacturing" / "native-drc.json").write_text("{}")
    import kicad_tools.cli.board_readiness as board_readiness

    monkeypatch.setattr(
        board_readiness, "read_readiness", lambda _b: {"status": "ready", "blockers": []}
    )
    targets = ("output/drc_report.json", "output/manufacturing/native-drc.json")
    monkeypatch.setitem(
        mod.BOARDS,
        board.name,
        mod.BoardConfig(
            routed_pcb="output/board_routed.kicad_pcb",
            schematic="output/board.kicad_sch",
            tier="jlcpcb",
            erc=(),
            archives=(),
            drc_targets=targets,
            recipe_drc_reports=(recipe_rel,),
        ),
    )
    staged_report = b'{"violations": [], "unconnected_items": []}'
    monkeypatch.setattr(mod, "gate_native_drc", lambda *a: (0, staged_report))
    monkeypatch.setattr(mod, "gate_kct_check", lambda *a: (True, 0))
    monkeypatch.setattr(mod, "gate_net_status", lambda *a: 100.0)
    monkeypatch.setattr(mod, "gate_sync", lambda *a: None)

    if recipe_binding != "current":
        original = {p: p.read_bytes() for p in board.rglob("*") if p.is_file()}
        with pytest.raises(mod.GateFailure, match="recipe-drc.json"):
            mod.refresh(board, "2026-10-18T00:00:00+00:00")
        assert {p: p.read_bytes() for p in board.rglob("*") if p.is_file()} == original
        return

    mod.refresh(board, "2026-10-18T00:00:00+00:00")
    assert recipe_file.read_text() == json.dumps(recipe_data)
    report = json.loads((board / "output" / "readiness.json").read_text())
    assert report["report_sources"] == dict.fromkeys((*targets, recipe_rel), pcb_sha)
    for target in targets:
        assert (board / target).read_bytes() == staged_report


def test_demo_boards_with_drc_provenance_target_the_report_binding_reads(mod):
    for name in ("05-bldc-motor-controller", "06-diffpair-test", "07-matchgroup-test"):
        assert "output/drc_report.json" in mod.BOARDS[name].drc_targets


def test_board04_drc_targets_cover_its_bound_native_drc_evidence(mod):
    """Board 04's native-drc.json copies have a producer (Issue #7435).

    The pintype annotator stopped writing them (#7409); without ``drc_targets``
    no refresh rewrites the copies that ``readiness.json`` hash-binds.
    """
    board = SCRIPT.parent.parent.parent / "boards" / "04-stm32-devboard"
    inputs = json.loads((board / "output" / "readiness.json").read_text())["inputs"]
    bound = {name for name in inputs if name.endswith("native-drc.json")}
    assert bound
    assert bound <= set(mod.BOARDS["04-stm32-devboard"].drc_targets)


# ------------------------------------------------------------ repin_staged (#7353)
def test_repin_staged_gates_and_publishes_a_staged_copy(mod, tmp_path, monkeypatch):
    """``repin_staged`` re-pins a caller-staged copy; ``after_manifest`` runs between re-hashes."""
    board = _hooked_board(mod, tmp_path, monkeypatch, warnings=0)
    cfg = mod.BOARDS[board.name]
    staged = tmp_path / "staged" / board.name
    shutil.copytree(board, staged)
    rehashes: list[str] = []
    monkeypatch.setattr(mod, "load_refresher", lambda *a: lambda mfg: rehashes.append("hash"))

    def after_manifest() -> None:
        rehashes.append("after")

    published = mod.repin_staged(
        board, staged, cfg, CHECKED_AT, dry_run=True, after_manifest=after_manifest
    )

    assert rehashes == ["hash", "after", "hash"]
    assert "output/readiness.json" in published
    assert (
        json.loads((staged / "output" / "readiness.json").read_text())["checked_at"] == CHECKED_AT
    )
    # dry_run: the committed board is untouched
    assert json.loads((board / "output" / "readiness.json").read_text())["checked_at"] != CHECKED_AT


def test_new_buyer_file_is_published_loose_and_archived(mod, tmp_path, monkeypatch):
    board = _hooked_board(mod, tmp_path, monkeypatch, warnings=0)
    source = board / "fixture.patch"
    source.write_bytes(b"patch payload\n")
    member = "engineering/fixture.patch"
    loose = board / "output/manufacturing" / member
    cfg = replace(mod.BOARDS[board.name], additional_bundle_files=((source.name, member),))
    monkeypatch.setitem(mod.BOARDS, board.name, cfg)

    assert loose.relative_to(board).as_posix() in mod.refresh(board, CHECKED_AT, dry_run=True)
    assert not loose.exists()
    mod.refresh(board, CHECKED_AT)
    with zipfile.ZipFile(board / "output/manufacturing.zip") as archive:
        assert archive.read(member) == loose.read_bytes() == source.read_bytes()
    report = json.loads((board / "output/readiness.json").read_bytes())
    assert report["inputs"][loose.relative_to(board).as_posix()] == mod.sha256(source)
    assert mod.refresh(board, CHECKED_AT, dry_run=True) == []


def test_waivers_sidecar_beside_the_routed_pcb_is_bound_into_inputs(mod, tmp_path, monkeypatch):
    """``repin_staged`` binds the auto-loaded waivers sidecar (Issue #9006, #9025)."""
    board = _hooked_board(mod, tmp_path, monkeypatch, warnings=0)
    sidecar = board / "output" / "board_routed.kct-waivers.json"
    sidecar.write_text(json.dumps({"version": 1, "waivers": []}))

    mod.refresh(board, CHECKED_AT)

    report = json.loads((board / "output" / "readiness.json").read_text())
    assert report["inputs"]["output/board_routed.kct-waivers.json"] == mod.sha256(sidecar)


def test_waivers_sidecar_named_for_a_different_pcb_is_not_bound(mod, tmp_path, monkeypatch):
    board = _hooked_board(mod, tmp_path, monkeypatch, warnings=0)
    (board / "output" / "board.kct-waivers.json").write_text(
        json.dumps({"version": 1, "waivers": []})
    )

    mod.refresh(board, CHECKED_AT)

    report = json.loads((board / "output" / "readiness.json").read_text())
    assert not any(k.endswith("kct-waivers.json") for k in report["inputs"])
