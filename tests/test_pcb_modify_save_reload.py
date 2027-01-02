"""``kicad-pcb-modify`` edits must survive a save and a reload (#12106).

``rename``, ``update-value`` and ``delete-traces`` used to carry their own
S-expression editing, which only understood ``fp_text`` fields and numbered
net references.  On a KiCad 8+ board ``rename`` printed "Renaming", saved and
exited 0 without changing anything.  Every test here reads the saved board
back instead of trusting the exit code.
"""

from argparse import Namespace
from pathlib import Path

import pytest

from kicad_tools.cli.pcb_modify import cmd_delete_traces, cmd_rename, cmd_update_value, main
from kicad_tools.schema.pcb import PCB
from kicad_tools.sexp import parse_string, serialize_sexp

# (container tag, field format): KiCad 8+, KiCad 7 and pre-KiCad-6 boards.
FIELD_FORMATS = [("footprint", "property"), ("footprint", "fp_text"), ("module", "fp_text")]

# How copper refers to its net: by number, by name beside a numbered net
# table, and by name alone (KiCad 10's ``--save-board`` drops the table).
NET_DIALECTS = ["numbered", "named-with-table", "name-only"]


def _fields(fields: str, ref: str, value: str | None) -> str:
    if fields == "property":
        lines = [f'(property "Reference" "{ref}" (at 0 -1.5) (layer "F.SilkS"))']
        if value is not None:
            lines.append(f'(property "Value" "{value}" (at 0 1.5) (layer "F.Fab"))')
    else:
        lines = [f'(fp_text reference "{ref}" (at 0 -1.5) (layer "F.SilkS"))']
        if value is not None:
            lines.append(f'(fp_text value "{value}" (at 0 1.5) (layer "F.Fab"))')
    return "\n    ".join(lines)


def _board(
    tag: str = "footprint",
    fields: str = "property",
    nets: str = "numbered",
    r1_value: str | None = "10k",
    gnd_copper: bool = True,
    vcc_copper: bool = True,
) -> str:
    """Two resistors, with two GND tracks and a GND via beside one VCC track."""
    table = "" if nets == "name-only" else '(net 0 "")\n  (net 1 "GND")\n  (net 2 "VCC")'
    gnd = "(net 1)" if nets == "numbered" else '(net "GND")'
    vcc = "(net 2)" if nets == "numbered" else '(net "VCC")'
    pad_gnd = '(net "GND")' if nets == "name-only" else '(net 1 "GND")'
    pad_vcc = '(net "VCC")' if nets == "name-only" else '(net 2 "VCC")'
    pad = 'smd roundrect (at {x} 0) (size 0.54 0.64) (layers "F.Cu" "F.Paste" "F.Mask")'
    gnd_tracks = f"""(segment (start 99.49 100) (end 105 100) (width 0.2) (layer "F.Cu") {gnd})
  (segment (start 105 100) (end 109.49 100) (width 0.2) (layer "F.Cu") {gnd})
  (via (at 105 100) (size 0.8) (drill 0.4) (layers "F.Cu" "B.Cu") {gnd})"""
    vcc_track = f'(segment (start 100.51 100) (end 100.51 105) (width 0.2) (layer "F.Cu") {vcc})'
    return f"""(kicad_pcb
  (version 20240108)
  (generator "test")
  (general (thickness 1.6))
  (paper "A4")
  (layers
    (0 "F.Cu" signal)
    (31 "B.Cu" signal)
  )
  {table}
  ({tag} "Resistor_SMD:R_0402_1005Metric"
    (layer "F.Cu")
    (at 100 100)
    {_fields(fields, "R1", r1_value)}
    (pad "1" {pad.format(x=-0.51)} {pad_gnd})
    (pad "2" {pad.format(x=0.51)} {pad_vcc})
  )
  ({tag} "Resistor_SMD:R_0402_1005Metric"
    (layer "F.Cu")
    (at 110 100)
    {_fields(fields, "R2", "22k")}
    (pad "1" {pad.format(x=-0.51)} {pad_gnd})
    (pad "2" {pad.format(x=0.51)} {pad_vcc})
  )
  {gnd_tracks if gnd_copper else ""}
  {vcc_track if vcc_copper else ""}
)
"""


def _write(tmp_path: Path, content: str) -> Path:
    board = tmp_path / "board.kicad_pcb"
    board.write_text(content)
    return board


def _run(monkeypatch, capsys, *argv) -> tuple[int, str, str]:
    """Run the CLI; return (exit code, stdout, stderr)."""
    monkeypatch.setattr("sys.argv", ["kicad-pcb-modify", *map(str, argv)])
    code = 0
    try:
        main()
    except SystemExit as exc:
        code = exc.code
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _canonical(board: str) -> str:
    """The board as the serializer lays it out, whatever its source layout."""
    return serialize_sexp(parse_string(board))


@pytest.mark.parametrize(("tag", "fields"), FIELD_FORMATS)
def test_rename_is_saved(tag, fields, tmp_path, monkeypatch, capsys):
    board = _write(tmp_path, _board(tag=tag, fields=fields))
    out = tmp_path / "renamed.kicad_pcb"

    code, stdout, stderr = _run(monkeypatch, capsys, board, "rename", "R1", "R77", "-o", out)

    assert (code, stderr) == (0, "")
    assert "Renaming:\n  From: R1\n  To:   R77\n" in stdout
    pcb = PCB.load(out)
    assert sorted(fp.reference for fp in pcb.footprints) == ["R2", "R77"]
    assert pcb.get_footprint("R77").value == "10k"
    # Nothing but the reference field moved.
    expected = _board(tag=tag, fields=fields).replace('"R1"', '"R77"')
    assert _canonical(out.read_text()) == _canonical(expected)


@pytest.mark.parametrize(("tag", "fields"), FIELD_FORMATS)
def test_update_value_is_saved(tag, fields, tmp_path, monkeypatch, capsys):
    board = _write(tmp_path, _board(tag=tag, fields=fields))
    out = tmp_path / "revalued.kicad_pcb"

    code, stdout, stderr = _run(monkeypatch, capsys, board, "update-value", "R1", "47k", "-o", out)

    assert (code, stderr) == (0, "")
    assert "Updating R1 value:\n  From: 10k\n  To:   47k\n" in stdout
    pcb = PCB.load(out)
    assert {fp.reference: fp.value for fp in pcb.footprints} == {"R1": "47k", "R2": "22k"}
    expected = _board(tag=tag, fields=fields).replace('"10k"', '"47k"')
    assert _canonical(out.read_text()) == _canonical(expected)


@pytest.mark.parametrize("text", ["330", "-5", "3.3"])
@pytest.mark.parametrize(
    ("command", "old"), [("rename", "R1"), ("update-value", "10k")], ids=["rename", "update-value"]
)
@pytest.mark.parametrize(("tag", "fields"), FIELD_FORMATS)
def test_numeric_text_is_saved_quoted(
    tag, fields, command, old, text, tmp_path, monkeypatch, capsys
):
    """KiCad cannot open a board holding ``(property "Value" 330 ...)``."""
    board = _write(tmp_path, _board(tag=tag, fields=fields))

    # ``--`` keeps argparse from reading -5 as an option.
    code, _, stderr = _run(monkeypatch, capsys, board, command, "--", "R1", text)

    assert (code, stderr) == (0, "")
    field = {
        ("property", "rename"): 'property "Reference"',
        ("property", "update-value"): 'property "Value"',
        ("fp_text", "rename"): "fp_text reference",
        ("fp_text", "update-value"): "fp_text value",
    }[fields, command]
    saved = board.read_text()
    assert f'({field} "{text}"' in saved
    expected = _board(tag=tag, fields=fields).replace(f'"{old}"', f'"{text}"')
    assert _canonical(saved) == _canonical(expected)


@pytest.mark.parametrize("dry_run", [[], ["--dry-run"]], ids=["real", "dry-run"])
@pytest.mark.parametrize(("tag", "fields"), FIELD_FORMATS)
def test_update_value_without_a_value_field_is_an_error(
    tag, fields, dry_run, tmp_path, monkeypatch, capsys
):
    """The shared method reports success here; the command must not."""
    board = _write(tmp_path, _board(tag=tag, fields=fields, r1_value=None))
    before = board.read_text()

    code, stdout, stderr = _run(monkeypatch, capsys, board, "update-value", "R1", "47k", *dry_run)

    assert code == 1
    assert stderr == "Error: Footprint has no value text\n"
    assert stdout == ""
    assert board.read_text() == before


@pytest.mark.parametrize(
    ("args", "error"),
    [
        (("rename", "R1", "R2"), "Error: Reference 'R2' already exists\n"),
        (("rename", "R1", "R1"), "Error: Reference 'R1' already exists\n"),
        (("rename", "R9", "R77"), "Error: Footprint 'R9' not found\n"),
        (("update-value", "R9", "47k"), "Error: Footprint 'R9' not found\n"),
    ],
    ids=["rename-onto-another", "rename-onto-itself", "rename-missing", "update-value-missing"],
)
def test_reference_errors_leave_the_board_alone(args, error, tmp_path, monkeypatch, capsys):
    board = _write(tmp_path, _board())
    before = board.read_text()

    code, stdout, stderr = _run(monkeypatch, capsys, board, *args)

    assert (code, stdout, stderr) == (1, "", error)
    assert board.read_text() == before


@pytest.mark.parametrize("dry_run", [[], ["--dry-run"]], ids=["real", "dry-run"])
@pytest.mark.parametrize("args", [("rename", "", "R77"), ("update-value", "", "33k")], ids=" ".join)
@pytest.mark.parametrize(("tag", "fields"), FIELD_FORMATS)
def test_an_empty_reference_does_not_match_a_missing_field(
    tag, fields, args, dry_run, tmp_path, monkeypatch, capsys
):
    """A footprint with no reference field parses as ``""`` but is not named that."""
    reference = _fields(fields, "R1", None)
    nameless = _board(tag=tag, fields=fields).replace(reference, "")
    assert '"R1"' not in nameless
    board = _write(tmp_path, nameless)

    code, stdout, stderr = _run(monkeypatch, capsys, board, *args, *dry_run)

    assert (code, stdout, stderr) == (1, "", "Error: Footprint '' not found\n")
    assert board.read_text() == nameless


@pytest.mark.parametrize(("tag", "fields"), FIELD_FORMATS)
def test_an_authored_empty_reference_is_edited(tag, fields, tmp_path, monkeypatch, capsys):
    """The field that is empty is edited, not the earlier footprint without one."""
    nameless = _board(tag=tag, fields=fields).replace(_fields(fields, "R1", None), "")
    original = nameless.replace('"R2"', '""')
    board = _write(tmp_path, original)

    code, _, stderr = _run(monkeypatch, capsys, board, "update-value", "", "33k")
    assert (code, stderr) == (0, "")
    assert _canonical(board.read_text()) == _canonical(original.replace('"22k"', '"33k"'))

    code, _, stderr = _run(monkeypatch, capsys, board, "rename", "", "R77")
    assert (code, stderr) == (0, "")
    expected = nameless.replace('"R2"', '"R77"').replace('"22k"', '"33k"')
    assert _canonical(board.read_text()) == _canonical(expected)


@pytest.mark.parametrize(
    ("args", "error"),
    [
        (("rename", "R1", "R77"), "Error: Could not rename 'R1' to 'R77'\n"),
        (("update-value", "R1", "47k"), "Error: Could not update the value of 'R1'\n"),
    ],
    ids=["rename", "update-value"],
)
def test_an_edit_the_board_refuses_is_an_error(args, error, tmp_path, monkeypatch, capsys):
    """A footprint naming itself twice is found as R1 but cannot be edited as R1."""
    two_names = _board().replace(
        '(property "Reference" "R1"',
        '(fp_text reference "R0" (at 0 0) (layer "F.SilkS"))\n    (property "Reference" "R1"',
    )
    board = _write(tmp_path, two_names)

    code, _, stderr = _run(monkeypatch, capsys, board, *args)

    assert (code, stderr) == (1, error)
    assert board.read_text() == two_names


@pytest.mark.parametrize("nets", NET_DIALECTS)
def test_delete_traces_is_saved(nets, tmp_path, monkeypatch, capsys):
    board = _write(tmp_path, _board(nets=nets))
    out = tmp_path / "stripped.kicad_pcb"

    code, stdout, stderr = _run(monkeypatch, capsys, board, "delete-traces", "GND", "-o", out)

    assert (code, stderr) == (0, "")
    assert "Deleting traces on net 'GND' (#1):\n  Segments: 2\n  Vias:     1\n" in stdout
    pcb = PCB.load(out)
    assert [seg.net_name for seg in pcb.segments] == ["VCC"]
    assert pcb.vias == []
    # Pads keep their net, and the rest of the file is untouched: a
    # name-only board does not acquire a numbered net table.
    assert [pad.net_name for pad in pcb.get_footprint("R1").pads] == ["GND", "VCC"]
    expected = _board(nets=nets, gnd_copper=False)
    assert _canonical(out.read_text()) == _canonical(expected)


@pytest.mark.parametrize("target", ["GND", "VCC"])
@pytest.mark.parametrize(("renamed", "digit"), [("VCC", "1"), ("GND", "2")])
@pytest.mark.parametrize("nets", NET_DIALECTS)
def test_a_net_named_with_a_digit_is_not_that_net_number(
    nets, renamed, digit, target, tmp_path, monkeypatch, capsys
):
    """GND is net 1 and VCC is net 2; each is in turn named after the other's number."""

    def named(content: str) -> str:
        return content.replace(f'"{renamed}"', f'"{digit}"')

    board = _write(tmp_path, named(_board(nets=nets)))
    name = digit if target == renamed else target
    counts = (2, 1) if target == "GND" else (1, 0)
    report = "  Segments: {}\n  Vias:     {}\n".format(*counts)

    code, preview, stderr = _run(monkeypatch, capsys, board, "delete-traces", name, "--dry-run")
    assert (code, stderr) == (0, "")
    assert report in preview

    code, stdout, stderr = _run(monkeypatch, capsys, board, "delete-traces", name)
    assert (code, stderr) == (0, "")
    assert report in stdout
    # The other net's copper is all still in the file.
    survivors = _board(nets=nets, gnd_copper=target != "GND", vcc_copper=target != "VCC")
    assert _canonical(board.read_text()) == _canonical(named(survivors))


@pytest.mark.parametrize("dry_run", [[], ["--dry-run"]], ids=["real", "dry-run"])
@pytest.mark.parametrize("nets", NET_DIALECTS)
def test_delete_traces_on_an_unknown_net_is_an_error(nets, dry_run, tmp_path, monkeypatch, capsys):
    """``strip_traces`` removes nothing and says nothing; the command must."""
    board = _write(tmp_path, _board(nets=nets))
    before = board.read_text()

    code, stdout, stderr = _run(monkeypatch, capsys, board, "delete-traces", "NOPE", *dry_run)

    assert (code, stdout, stderr) == (1, "", "Error: Net 'NOPE' not found\n")
    assert board.read_text() == before


@pytest.mark.parametrize(
    ("args", "nets"),
    [
        (("rename", "R1", "R77"), "numbered"),
        (("update-value", "R1", "47k"), "numbered"),
        *((("delete-traces", "GND"), nets) for nets in NET_DIALECTS),
    ],
    ids=["rename", "update-value", *(f"delete-traces-{nets}" for nets in NET_DIALECTS)],
)
def test_dry_run_reports_what_the_real_run_does(args, nets, tmp_path, monkeypatch, capsys):
    board = _write(tmp_path, _board(nets=nets))
    before = board.read_text()

    code, preview, stderr = _run(monkeypatch, capsys, board, *args, "--dry-run")

    assert (code, stderr) == (0, "")
    assert preview.endswith("\n(dry run - no changes made)\n")
    assert board.read_text() == before

    code, applied, stderr = _run(monkeypatch, capsys, board, *args)

    assert (code, stderr) == (0, "")
    assert applied.endswith(f"\nSaved to: {board}\n")
    assert preview.removesuffix("\n(dry run - no changes made)\n") == applied.removesuffix(
        f"\nSaved to: {board}\n"
    )
    assert _canonical(board.read_text()) != _canonical(before)


@pytest.mark.parametrize(
    ("command", "args"),
    [
        (cmd_rename, {"old_reference": "R1", "new_reference": "R77"}),
        (cmd_update_value, {"reference": "R1", "value": "47k"}),
        (cmd_delete_traces, {"net": "GND"}),
    ],
    ids=["rename", "update-value", "delete-traces"],
)
def test_dry_run_leaves_the_tree_alone(command, args, capsys):
    """Building the shared ``PCB`` on the caller's tree must not edit it."""
    tree = parse_string(_board())
    original = serialize_sexp(tree)

    assert command(tree, Namespace(**args, dry_run=True))
    assert serialize_sexp(tree) == original

    assert command(tree, Namespace(**args, dry_run=False))
    assert serialize_sexp(tree) != original
