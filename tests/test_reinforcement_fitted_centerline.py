"""``kct pcb reinforce --fitted-centerline``: the fitted wire centreline export (Issue #11192)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest

from kicad_tools.cli import main
from kicad_tools.cli.commands.pcb import run_pcb_command
from kicad_tools.cli.parser import create_parser
from kicad_tools.pcb.reinforce import reinforce_net
from kicad_tools.pcb.reinforcement_sidecar import (
    FITTED_CENTERLINE_DATUM,
    build_wire_records,
    fitted_centerline_export,
    format_fitted_centerlines,
    sidecar_path,
    write_sidecar,
)
from kicad_tools.physics.wire_gauge import bare_copper_diameter_mm
from kicad_tools.router.current_paths import dump_current_path_specs
from kicad_tools.schema.pcb import PCB
from tests.test_pcb_reinforce import _add_th_pad_footprint, _straight_run_pcb
from tests.test_reinforcement_courtyard import _spec

NET = "FUSED_LINE"


def _dogleg_board() -> PCB:
    """A B.Cu wire that bends at (100, 20), anchored at both ends, on a centred sheet."""
    pcb = PCB.create(width=130, height=80, center=True)
    assert pcb.board_origin != (0, 0)
    for ref, x, y in [("J1", 20, 20), ("J2", 100, 60)]:
        _add_th_pad_footprint(pcb, ref=ref, x=x, y=y, net=NET, drill=1, size=2)
    pcb.add_trace((20, 20), (100, 20), width=2, layer="B.Cu", net=NET)
    pcb.add_trace((100, 20), (100, 60), width=2, layer="B.Cu", net=NET)
    plan = reinforce_net(pcb, NET, current_paths=[_spec()])
    return pcb, plan


def _records(pcb: PCB, plan) -> list[dict]:
    return build_wire_records(plan, *pcb.board_origin)


def test_verified_wire_carries_units_side_datum_and_gauge():
    pcb, plan = _dogleg_board()
    doc = fitted_centerline_export(pcb, [_spec()], _records(pcb, plan))
    assert doc["units"] == "mm" and doc["datum"] == FITTED_CENTERLINE_DATUM == "sheet-absolute"
    ox, oy = pcb.board_origin
    assert doc["board_origin_mm"] == {"x": ox, "y": oy}
    (wire,) = doc["wires"]
    assert set(wire) == {
        "units",
        "datum",
        "net",
        "layer",
        "side",
        "gauge",
        "diameter_mm",
        "status",
        "reason",
        "centerline",
        "length_mm",
        "anchors",
    }
    assert wire["units"] == "mm" and wire["datum"] == "sheet-absolute"
    assert wire["net"] == NET and wire["layer"] == "B.Cu" and wire["side"] == "back"
    assert wire["gauge"] == 16 and wire["diameter_mm"] == round(bare_copper_diameter_mm(16), 4)
    assert wire["status"] == "verified" and wire["reason"] == ""
    # Sheet-absolute: the board-relative bend at (100, 20) shifts by the origin.
    assert (wire["centerline"][1]["x"], wire["centerline"][1]["y"]) == (100.0 + ox, 20.0 + oy)
    assert wire["length_mm"] == 114.084
    # The ends are the anchor holes (their projection onto the copper centreline:
    # equal to the hole centres to floating-point precision when drilled on it).
    for end, anchor in (
        (wire["centerline"][0], wire["anchors"][0]),
        (wire["centerline"][-1], wire["anchors"][-1]),
    ):
        assert abs(end["x"] - anchor["x"]) < 1e-9 and abs(end["y"] - anchor["y"]) < 1e-9
    ox, oy = pcb.board_origin
    actual = sorted((v.position[0] + ox, v.position[1] + oy) for v in pcb.vias)
    exported = sorted((a["x"], a["y"]) for a in wire["anchors"])
    assert all(
        abs(p[0] - q[0]) < 1e-9 and abs(p[1] - q[1]) < 1e-9
        for p, q in zip(exported, actual, strict=True)
    )


def test_unrecorded_wire_is_proposed_not_verified():
    pcb, _ = _dogleg_board()
    (wire,) = fitted_centerline_export(pcb, [_spec()], [])["wires"]
    assert wire["status"] == "proposed"
    assert wire["reason"] == "no sidecar record matches both anchor holes"
    # The recovered bends are still reported; only the corroboration is missing.
    assert len(wire["centerline"]) == 3 and wire["length_mm"] == 114.084


def test_stale_record_leaves_the_wire_proposed_and_the_record_unknown():
    pcb, plan = _dogleg_board()
    records = _records(pcb, plan)
    for anchor in records[0]["anchors"]:
        anchor["y"] += 0.5
    by_status = {w["status"]: w for w in fitted_centerline_export(pcb, [_spec()], records)["wires"]}
    assert by_status["proposed"]["centerline"] is not None
    assert by_status["unknown"]["status"] == "unknown"
    assert by_status["unknown"]["centerline"] is None
    assert by_status["unknown"]["anchors"] is None and by_status["unknown"]["length_mm"] is None
    assert by_status["unknown"]["reason"] == (
        "no fully wired leg recovered from the board artwork matches this record's anchors"
    )
    assert by_status["unknown"]["net"] == NET and by_status["unknown"]["gauge"] == 16


def test_no_artwork_is_unknown_with_a_null_centerline():
    """No reinforcement-eligible declaration: nothing can be recovered, so nothing is guessed."""
    pcb, plan = _dogleg_board()
    records = _records(pcb, plan)
    for specs in ([], [_spec(eligible=False)]):
        (wire,) = fitted_centerline_export(pcb, specs, records)["wires"]
        assert wire["status"] == "unknown" and wire["centerline"] is None
        assert wire["anchors"] is None and wire["length_mm"] is None
        assert wire["reason"] == (
            "no reinforcement-eligible current path is declared, so no wire was recovered "
            "from the board artwork"
        )
    # A board with no sidecar either: nothing to report at all.
    assert fitted_centerline_export(pcb, [], [])["wires"] == []


def test_record_whose_mask_opening_is_broken_is_unknown():
    pcb, plan = _dogleg_board()
    records = _records(pcb, plan)
    strip = next(g for g in pcb.graphic_lines if g.layer == "B.Mask")
    strip.end = (strip.end[0] - 1, strip.end[1])
    (wire,) = fitted_centerline_export(pcb, [_spec()], records)["wires"]
    assert wire["status"] == "unknown" and wire["centerline"] is None
    assert "no fully wired leg recovered" in wire["reason"]


def test_straight_wire_and_parallel_records():
    pcb = _straight_run_pcb(length=100.0)
    _add_th_pad_footprint(pcb, ref="J1", x=20.0, y=50.0, net=NET, drill=1.0, size=2.0)
    _add_th_pad_footprint(pcb, ref="J2", x=120.0, y=50.0, net=NET, drill=1.0, size=2.0)
    plan = reinforce_net(pcb, NET, current_paths=[_spec()], strategy="wire")
    records = build_wire_records(plan, *pcb.board_origin)
    # A parallel-copy record is copper, not a wire: never listed.
    records.append(
        {
            "net": NET,
            "layer": "B.Cu",
            "status": "full",
            "strategy": "parallel",
            "wire_gauge_awg": 16,
            "anchors": [],
        }
    )
    wires = fitted_centerline_export(pcb, [_spec()], records)["wires"]
    assert [(w["status"], w["layer"], w["side"]) for w in wires] == [("verified", "F.Cu", "front")]
    # The run's own vertices, stub-free: every point on the wire's y, between the holes.
    y = wires[0]["centerline"][0]["y"]
    assert all(p["y"] == y for p in wires[0]["centerline"])
    xs = [p["x"] for p in wires[0]["centerline"]]
    assert xs == sorted(xs) and xs[0] > 20.0 and xs[-1] < 120.0
    assert [p["x"] for p in wires[0]["anchors"]] == [xs[0], xs[-1]]


def test_net_filter_applies_to_recovered_and_recorded_wires():
    pcb = PCB.create(width=200, height=100, center=False)
    for net, y in (("NET_A", 30.0), ("NET_B", 70.0)):
        pcb.add_trace((20.0, y), (120.0, y), width=2.0, layer="F.Cu", net=net)
    records = [
        {"net": net, "layer": "F.Cu", "status": "full", "wire_gauge_awg": 16, "anchors": []}
        for net in ("NET_A", "NET_B")
    ]
    assert [w["net"] for w in fitted_centerline_export(pcb, [], records)["wires"]] == [
        "NET_A",
        "NET_B",
    ]
    assert [w["net"] for w in fitted_centerline_export(pcb, [], records, "NET_B")["wires"]] == [
        "NET_B"
    ]


@pytest.mark.parametrize(
    ("status", "installed"),
    [("full", True), ("adopted", True), ("partial", False), ("unanchored", False)],
)
def test_courtyard_match_and_unmatched_export_accept_the_same_statuses(status, installed):
    pcb, plan = _dogleg_board()
    (record,) = _records(pcb, plan)
    record["status"] = status
    (matched,) = fitted_centerline_export(pcb, [_spec()], [record])["wires"]
    assert matched["status"] == ("verified" if installed else "proposed")
    unmatched = fitted_centerline_export(pcb, [], [record])["wires"]
    assert [wire["status"] for wire in unmatched] == (["unknown"] if installed else [])


def test_records_that_are_not_wires_are_not_listed():
    pcb, plan = _dogleg_board()
    others = [
        {"net": NET, "layer": "F.Cu", "status": "partial", "wire_gauge_awg": 16, "anchors": []},
        {"net": NET, "layer": "F.Cu", "status": "unanchored", "wire_gauge_awg": 16, "anchors": []},
        {
            "net": NET,
            "layer": "F.Cu",
            "status": "full",
            "strategy": "parallel",
            "wire_gauge_awg": 16,
            "anchors": [],
        },
    ]
    assert [w["status"] for w in fitted_centerline_export(pcb, [], others)["wires"]] == []


def test_text_listing_names_status_and_bends():
    pcb, plan = _dogleg_board()
    doc = fitted_centerline_export(pcb, [_spec()], _records(pcb, plan))
    text = format_fitted_centerlines(doc)
    assert "1 wire(s), fitted centreline (sheet-absolute, mm):" in text
    assert f"{NET} B.Cu (back) 16 AWG [verified] 114.084 mm between anchors:" in text
    assert text.count(" -> ") == 2
    assert format_fitted_centerlines({"wires": [], "units": "mm", "datum": "mm"}) == (
        "No wires recorded."
    )
    records = _records(pcb, plan)
    for anchor in records[0]["anchors"]:
        anchor["y"] += 0.5
    doc = fitted_centerline_export(pcb, [_spec()], records)
    unknown = next(w for w in doc["wires"] if w["status"] == "unknown")
    assert f"{NET} B.Cu (back) 16 AWG [unknown]: {unknown['reason']}" in format_fitted_centerlines(
        doc
    )


def test_help_documents_units_side_datum_and_gauge():
    parser = create_parser()
    for name in ("pcb", "reinforce"):
        parser = next(
            a for a in parser._actions if isinstance(a, argparse._SubParsersAction)
        ).choices[name]
    help_text = next(a for a in parser._actions if "--fitted-centerline" in a.option_strings).help
    for word in (
        "units",
        "datum",
        "sheet-absolute",
        "side",
        "gauge",
        "verified",
        "proposed",
        "unknown",
    ):
        assert word in help_text
    assert "Read-only" in help_text


# --- CLI -----------------------------------------------------------------------


def _args(pcb_path: Path, **kw) -> argparse.Namespace:
    base = {
        "pcb_command": "reinforce",
        "pcb": str(pcb_path),
        "net": None,
        "wire_gauge": 16,
        "layer": None,
        "output": None,
        "format": "json",
        "dry_run": False,
        "current_paths": None,
    }
    base.update(kw)
    return argparse.Namespace(**base)


@pytest.fixture
def board_dir(tmp_path, monkeypatch):
    """A planned dogleg on disk: board file, sidecar and current_paths.json beside it."""
    pcb, plan = _dogleg_board()
    path = tmp_path / "dog.kicad_pcb"
    pcb.save(path)
    write_sidecar(path, build_wire_records(plan, *pcb.board_origin))
    (tmp_path / "dog.current_paths.json").write_text(json.dumps(dump_current_path_specs([_spec()])))
    # In-memory test footprints do not serialize: hand the CLI the board itself.
    monkeypatch.setattr(PCB, "load", classmethod(lambda cls, *a, **k: pcb))
    monkeypatch.setattr(PCB, "save", lambda *a, **k: pytest.fail("the export saved the board"))
    return path


def _bytes(*paths: Path) -> list[bytes]:
    return [p.read_bytes() for p in paths]


def test_cli_json_is_read_only(board_dir, capsys):
    files = (board_dir, sidecar_path(board_dir), board_dir.with_name("dog.current_paths.json"))
    before = _bytes(*files)
    assert run_pcb_command(_args(board_dir, fitted_centerline=True)) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["board"] == str(board_dir)
    assert doc["sidecar"] == str(sidecar_path(board_dir))
    assert doc["current_paths"].endswith("dog.current_paths.json")
    assert doc["units"] == "mm" and doc["datum"] == "sheet-absolute"
    (wire,) = doc["wires"]
    assert wire["status"] == "verified" and len(wire["centerline"]) == 3
    assert _bytes(*files) == before


def test_cli_text_and_net_filter(board_dir, capsys):
    assert run_pcb_command(_args(board_dir, fitted_centerline=True, format="text")) == 0
    assert "[verified] 114.084 mm between anchors" in capsys.readouterr().out
    assert run_pcb_command(_args(board_dir, fitted_centerline=True, net=NET)) == 0
    assert [w["net"] for w in json.loads(capsys.readouterr().out)["wires"]] == [NET]
    assert run_pcb_command(_args(board_dir, fitted_centerline=True, net="NOPE")) == 1
    assert "not found" in capsys.readouterr().err


def test_cli_without_sidecar_reports_the_wire_as_proposed(board_dir, capsys):
    sidecar_path(board_dir).unlink()
    assert run_pcb_command(_args(board_dir, fitted_centerline=True)) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["sidecar"] is None
    assert [(w["status"], w["centerline"] is not None) for w in doc["wires"]] == [
        ("proposed", True)
    ]


def test_cli_without_current_paths_reports_unknown(board_dir, capsys):
    board_dir.with_name("dog.current_paths.json").unlink()
    assert run_pcb_command(_args(board_dir, fitted_centerline=True)) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["current_paths"] is None
    assert [(w["status"], w["centerline"]) for w in doc["wires"]] == [("unknown", None)]


def test_cli_explicit_current_paths(board_dir, tmp_path, capsys):
    explicit = tmp_path / "elsewhere.json"
    explicit.write_text(json.dumps(dump_current_path_specs([_spec(eligible=False)])))
    assert run_pcb_command(_args(board_dir, fitted_centerline=True, current_paths=explicit)) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["current_paths"] == str(explicit)
    assert [w["status"] for w in doc["wires"]] == ["unknown"]
    missing = run_pcb_command(
        _args(board_dir, fitted_centerline=True, current_paths=tmp_path / "x")
    )
    assert missing == 1 and "not found" in capsys.readouterr().err
    bad = tmp_path / "bad.json"
    bad.write_text("{")
    assert run_pcb_command(_args(board_dir, fitted_centerline=True, current_paths=bad)) == 1
    assert "parsing current-paths" in capsys.readouterr().err


def test_cli_warns_on_an_unreadable_sidecar(board_dir, capsys):
    sidecar_path(board_dir).write_text("{")
    assert run_pcb_command(_args(board_dir, fitted_centerline=True)) == 0
    out, err = capsys.readouterr()
    assert "Warning: ignoring unreadable reinforcement sidecar" in err
    assert [w["status"] for w in json.loads(out)["wires"]] == ["proposed"]


def test_cli_flag_is_wired_through_the_main_parser(board_dir, capsys):
    assert (
        main(["pcb", "reinforce", str(board_dir), "--fitted-centerline", "--format", "json"]) == 0
    )
    (wire,) = json.loads(capsys.readouterr().out)["wires"]
    assert wire["status"] == "verified"
    assert main(["pcb", "reinforce", str(board_dir), "--fitted-centerline"]) == 0
    assert "[verified]" in capsys.readouterr().out


def test_export_leaves_the_board_object_untouched(board_dir):
    pcb = PCB.load(str(board_dir))
    vias = [v.position for v in pcb.vias]
    segments = len(pcb.segments)
    run_pcb_command(_args(board_dir, fitted_centerline=True))
    assert [v.position for v in pcb.vias] == vias and len(pcb.segments) == segments


def test_missing_board_file_in_json_mode(tmp_path, capsys):
    missing = tmp_path / "none.kicad_pcb"
    assert run_pcb_command(_args(missing, fitted_centerline=True)) == 1
    assert json.loads(capsys.readouterr().out)["success"] is False
