"""Reviewed silkscreen placement survives regenerating the footprint defaults."""

import json

import pytest

from kicad_tools.cli import main
from kicad_tools.schema.pcb import PCB
from kicad_tools.sexp.parser import parse_file


def _part(ref="R1", lib="Fixture:R", *, center=(115, 65), pose=(0, 3, 0), side="F", silk=None):
    x, y, angle = pose
    return f'''(footprint "{lib}" (layer "{side}.Cu") (at {center[0]} {center[1]} 90)
      (property "Reference" "{ref}" (at {x} {y} {angle}) (layer "{silk or side}.SilkS")
        (effects (font (size 1 1) (thickness 0.15))))
      (property "Value" "control" (at 0 2) (layer "{side}.Fab")
        (effects (font (size 1 1) (thickness 0.15))))
      (pad "1" smd rect (at 0 0 90) (size 1 1.2) (layers "{side}.Cu" "{side}.Mask")
        (net 1 "SIG")))'''


def _board(path, *footprints):
    path.write_text(
        """(kicad_pcb (version 20240108) (generator "test")
      (general (thickness 1.6))
      (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (36 "B.SilkS" user "b.silkscreen")
        (37 "F.SilkS" user "f.silkscreen") (38 "B.Mask" user) (39 "F.Mask" user)
        (44 "Edge.Cuts" user))
      (setup (pad_to_mask_clearance 0)) (net 0 "") (net 1 "SIG")
      (gr_rect (start 100 55) (end 140 85) (stroke (width 0.05) (type default))
        (fill none) (layer "Edge.Cuts"))
      (segment (start 115 65) (end 118 65) (width 0.25) (layer "F.Cu") (net 1 "SIG"))
      """
        + "\n".join(footprints)
        + ")\n"
    )
    return path


def _run(capsys, board, *flags, code=0):
    assert main(["place-silk-refs", str(board), *map(str, flags), "--format", "json"]) == code
    return json.loads(capsys.readouterr().out)


def _pose(path, ref="R1"):
    footprint = PCB.load(path).get_footprint(ref)
    text = next(text for text in footprint.texts if text.text_type == "reference")
    return text.position, text.rotation, text.layer


@pytest.mark.parametrize("side", ["F", "B"])
def test_record_restore_round_trip_through_public_cli(tmp_path, capsys, side):
    reviewed = _board(tmp_path / "reviewed.kicad_pcb", _part(side=side, pose=(0, -3, 30)))
    rebuilt = _board(
        tmp_path / "rebuilt.kicad_pcb", _part(side=side, silk="B" if side == "F" else "F")
    )
    record, copy = tmp_path / "refs.json", tmp_path / "out.kicad_pcb"
    before = rebuilt.read_bytes()
    _run(capsys, reviewed, "--record-positions", record)
    first = record.read_bytes()
    _run(capsys, reviewed, "--record-positions", record)
    assert record.read_bytes() == first
    assert json.loads(first)["positions"] == [
        {
            "ref": "R1",
            "footprint": "Fixture:R",
            "layer": f"{side}.SilkS",
            "position_mm": [0, -3],
            "angle_deg": 30,
        }
    ]
    preview = _run(capsys, rebuilt, "--restore-positions", record, "--dry-run", "-o", copy)
    assert not copy.exists() and rebuilt.read_bytes() == before
    report = _run(capsys, rebuilt, "--restore-positions", record, "-o", copy)
    assert preview["restore"] == report["restore"]
    assert [(r["ref"], r["status"]) for r in report["restore"]] == [("R1", "restored")]
    assert _pose(copy) == _pose(reviewed) and rebuilt.read_bytes() == before
    # The two complete trees agree, including all copper, pad, text style and value nodes.
    assert parse_file(copy).to_string() == parse_file(reviewed).to_string()


def test_blocked_target_preserves_reference_and_reports_obstacle(tmp_path, capsys):
    board = _board(tmp_path / "board.kicad_pcb", _part(pose=(0, -3, 30)))
    record = tmp_path / "refs.json"
    _run(capsys, board, "--record-positions", record)
    # At 90 degrees the reviewed local (0, -3) is drawn at sheet (112, 65).
    _board(board, _part(), _part("J1", "Fixture:J", center=(112, 65), pose=(0, -4, 0)))
    before = board.read_bytes()
    report = _run(capsys, board, "--restore-positions", record, code=1)
    by_ref = {r["ref"]: r for r in report["restore"]}
    assert by_ref["R1"]["status"] == "blocked" and "J1" in by_ref["R1"]["reason"]
    assert by_ref["J1"]["status"] == "new"
    assert board.read_bytes() == before


def test_identity_changes_and_rename_hint_are_report_only(tmp_path, capsys):
    board = _board(
        tmp_path / "board.kicad_pcb", _part(), _part("C1", "Fixture:C", center=(125, 65))
    )
    record = tmp_path / "refs.json"
    _run(capsys, board, "--record-positions", record)
    _board(board, _part("R7"), _part("C1", "Fixture:large", center=(125, 65), pose=(0, -3, 90)))
    before = board.read_bytes()
    report = _run(capsys, board, "--restore-positions", record, code=1)
    by_ref = {r["ref"]: r for r in report["restore"]}
    assert {k: r["status"] for k, r in by_ref.items()} == {
        "R1": "missing",
        "R7": "new",
        "C1": "footprint_changed",
    }
    assert by_ref["R1"]["possible_renames"] == ["R7"]
    assert board.read_bytes() == before


def test_swap_checked_against_final_placements(tmp_path, capsys):
    board = _board(
        tmp_path / "swap.kicad_pcb",
        _part(pose=(0, -5, 0)),
        _part("R2", center=(115, 70), pose=(5, 5, 0)),
    )
    record = tmp_path / "refs.json"
    _run(capsys, board, "--record-positions", record)
    # Each destination is occupied in the input by the other reference.
    _board(board, _part(pose=(0, 5, 0)), _part("R2", center=(115, 70), pose=(5, -5, 0)))
    report = _run(capsys, board, "--restore-positions", record)
    assert [r["status"] for r in report["restore"]] == ["restored", "restored"]
    assert _pose(board)[0] == (0, -5) and _pose(board, "R2")[0] == (5, 5)


def test_bad_record_is_read_only(tmp_path, capsys):
    board = _board(tmp_path / "board.kicad_pcb", _part())
    record = tmp_path / "bad.json"
    record.write_text('{"version":1,"positions":[{"ref":"R1","layer":"F.Cu"}]}')
    before = board.read_bytes()
    assert main(["place-silk-refs", str(board), "--restore-positions", str(record)]) != 0
    assert capsys.readouterr().err
    assert board.read_bytes() == before


def test_recheck_after_blocked_label_returns_to_its_original_site(tmp_path, capsys):
    board = _board(
        tmp_path / "fallback.kicad_pcb",
        _part(pose=(0, -3, 30)),
        _part("R2", center=(115, 70), pose=(5, 5, 0)),
    )
    record = tmp_path / "refs.json"
    _run(capsys, board, "--record-positions", record)
    _board(
        board,
        _part(pose=(0, 5, 0)),
        _part("R2", center=(115, 70), pose=(0, 5, 0)),
        _part("J1", "Fixture:jack", center=(112, 65), pose=(0, -4, 0)),
    )
    before = board.read_bytes()
    report = _run(capsys, board, "--restore-positions", record, code=1)
    by_ref = {entry["ref"]: entry for entry in report["restore"]}
    assert by_ref["R1"]["status"] == by_ref["R2"]["status"] == "blocked"
    assert "J1" in by_ref["R1"]["reason"] and "R1" in by_ref["R2"]["reason"]
    assert board.read_bytes() == before


def test_record_must_not_replace_input_or_output_pcb(tmp_path, capsys):
    board = _board(tmp_path / "board.kicad_pcb", _part())
    alias = tmp_path / "positions.json"
    alias.symlink_to(board)
    before = board.read_bytes()
    assert main(["place-silk-refs", str(board), "--record-positions", str(alias)]) == 1
    assert board.read_bytes() == before
    record = tmp_path / "actual.json"
    _run(capsys, board, "--record-positions", record)
    saved = record.read_bytes()
    assert (
        main(["place-silk-refs", str(board), "--restore-positions", str(record), "-o", str(record)])
        == 1
    )
    assert record.read_bytes() == saved


def test_partial_restore_writes_the_clear_reference_only(tmp_path, capsys):
    board = _board(
        tmp_path / "board.kicad_pcb",
        _part(pose=(0, -3, 30)),
        _part("C1", "Fixture:C", center=(125, 65), pose=(0, -3, 30)),
    )
    record = tmp_path / "refs.json"
    _run(capsys, board, "--record-positions", record)
    _board(
        board,
        _part(),
        _part("C1", "Fixture:C", center=(125, 65)),
        _part("J1", "Fixture:J", center=(112, 65), pose=(0, -4, 0)),
    )
    report = _run(capsys, board, "--restore-positions", record, code=1)
    assert {r["ref"]: r["status"] for r in report["restore"]} == {
        "C1": "restored",
        "J1": "new",
        "R1": "blocked",
    }
    assert _pose(board)[0] == (0, 3) and _pose(board, "C1")[0] == (0, -3)
    assert {r["footprint_ref"] for r in report["suggested_placements"]} == {"R1", "J1"}


def test_restore_reviewed_layer_from_visible_fab_text_but_preserve_hidden_text(tmp_path, capsys):
    board = _board(tmp_path / "board.kicad_pcb", _part(pose=(0, -3, 30)))
    record = tmp_path / "refs.json"
    _run(capsys, board, "--record-positions", record)
    on_fab = _part().replace('(layer "F.SilkS")', '(layer "F.Fab")')
    _board(board, on_fab)
    assert main(["place-silk-refs", str(board), "--restore-positions", str(record)]) == 0
    assert "R1  restored" in capsys.readouterr().out
    assert _pose(board) == ((0, -3), 30, "F.SilkS")
    _board(board, on_fab.replace("(at 0 3 0)", "(hide yes) (at 0 3 0)"))
    before = board.read_bytes()
    assert main(["place-silk-refs", str(board), "--restore-positions", str(record)]) == 1
    output = capsys.readouterr().out
    assert "R1  blocked" in output and "no visible text" in output
    assert board.read_bytes() == before
