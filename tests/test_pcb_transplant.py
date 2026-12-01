"""``kct pcb transplant SRC DST --nets ...`` (issue #8311)."""

from __future__ import annotations

import json
import math
import re
import shutil
from dataclasses import replace
from pathlib import Path

import pytest

from kicad_tools.cli import main as kct_main
from kicad_tools.cli.pcb_transplant import run_pcb_transplant
from kicad_tools.pcb.diff import diff_pcbs
from kicad_tools.pcb.transplant import (
    CircuitSelection,
    TransplantError,
    circuit_selections_from_spec,
    plan_circuit,
    transplant_circuit,
    transplant_nets,
)
from kicad_tools.schema.pcb import PCB

REPO = Path(__file__).resolve().parents[1]
BOARD = REPO / "boards/01-voltage-divider/output/voltage_divider_routed.kicad_pcb"


def _renumber(text: str) -> str:
    """Swap net numbers 1 (VIN) and 2 (VOUT) everywhere."""
    swap = {"1": "2", "2": "1"}
    return re.sub(r"\(net ([12])(?=[\s)])", lambda m: f"(net {swap[m.group(1)]}", text)


def _make(tmp_path: Path, *, src_edit=None) -> tuple[Path, Path]:
    dst = tmp_path / "dst.kicad_pcb"
    shutil.copyfile(BOARD, dst)
    text = _renumber(BOARD.read_text())  # SRC numbers nets differently
    if src_edit:
        text = src_edit(text)
    src = tmp_path / "src.kicad_pcb"
    src.write_text(text)
    return src, dst


def _widen_vin(text: str) -> str:
    """Widen the first VIN (after renumber: net 2) segment's width."""
    return re.sub(
        r"(\(segment\n(?:(?!\t\)).)*?)\(width 0\.5\)((?:(?!\t\)).)*?\(net 2\))",
        r"\1(width 0.75)\2",
        text,
        count=1,
        flags=re.S,
    )


def _changed_nets(a: PCB, b: PCB, kinds=("segment", "via", "arc")) -> set[str]:
    r = diff_pcbs(a, b)
    return {e.net for e in r.entries if e.status != "unchanged" and e.kind in kinds}


def test_transplant_swaps_only_named_net(tmp_path):
    src, dst = _make(tmp_path, src_edit=_widen_vin)
    assert src.read_text() != _renumber(BOARD.read_text())
    out = tmp_path / "out.kicad_pcb"
    before = dst.read_bytes()
    rc = run_pcb_transplant(str(src), str(dst), nets=["VIN"], output=str(out))
    assert rc == 0
    assert dst.read_bytes() == before  # DST untouched
    res, d = PCB.load(out), PCB.load(dst)
    assert _changed_nets(d, res) == {"VIN"}
    assert not [
        e
        for e in diff_pcbs(PCB.load(src), res).entries
        if e.net == "VIN" and e.kind in ("segment", "via") and e.status != "unchanged"
    ]
    # Net numbers were remapped to DST's numbering (VIN is net 1 there).
    nums = {s.net_number for s in res.segments if s.net_name == "VIN" or s.net_number == 1}
    assert nums == {1}


def test_other_content_byte_identical(tmp_path):
    src, dst = _make(tmp_path)
    out = tmp_path / "out.kicad_pcb"
    assert run_pcb_transplant(str(src), str(dst), nets=["VOUT"], output=str(out)) == 0
    # Same copper both sides => same board apart from ordering of the VOUT blocks.
    assert not _changed_nets(PCB.load(dst), PCB.load(out))


def test_missing_net_errors_and_writes_nothing(tmp_path, capsys):
    src, dst = _make(tmp_path)
    out = tmp_path / "out.kicad_pcb"
    assert run_pcb_transplant(str(src), str(dst), nets=["NOPE"], output=str(out)) == 1
    assert not out.exists()
    assert "NOPE" in capsys.readouterr().err


def test_moved_pad_refused(tmp_path, capsys):
    def move_pad(text: str) -> str:
        # Shift footprint R1 by 1 mm in SRC only.
        return re.sub(
            r'(\(footprint "[^"]*"\n(?:(?!\(at ).)*?\(at )(\S+) ',
            lambda m: f"{m.group(1)}{float(m.group(2)) + 1:g} ",
            text,
            count=1,
            flags=re.S,
        )

    src, dst = _make(tmp_path, src_edit=move_pad)
    out = tmp_path / "out.kicad_pcb"
    rc = run_pcb_transplant(str(src), str(dst), nets=["VIN", "VOUT", "GND"], output=str(out))
    assert rc == 1
    assert not out.exists()
    assert "pad positions differ" in capsys.readouterr().err


def test_dry_run_writes_nothing_and_reports_diff(tmp_path):
    src, dst = _make(tmp_path, src_edit=_widen_vin)
    out = tmp_path / "out.kicad_pcb"
    rc = run_pcb_transplant(str(src), str(dst), nets=["VIN"], output=str(out), dry_run=True)
    assert rc == 2
    assert not out.exists()


def test_dry_run_no_change_exit_0(tmp_path):
    src, dst = _make(tmp_path)
    assert run_pcb_transplant(str(src), str(dst), nets=["VIN"], output=None, dry_run=True) == 0


def test_output_required_and_not_dst(tmp_path):
    src, dst = _make(tmp_path)
    assert run_pcb_transplant(str(src), str(dst), nets=["VIN"], output=None) == 1
    assert run_pcb_transplant(str(src), str(dst), nets=["VIN"], output=str(dst)) == 1


def test_empty_src_copper_removes_dst_copper(tmp_path, capsys):
    src, dst = _make(tmp_path)
    s = PCB.load(src)
    s.remove_segments([x for x in s.segments if x.net_number == 2])  # VIN in SRC
    s.remove_vias([v for v in s.vias if v.net_number == 2])
    s.save(src)
    assert any(x.net_number == 1 for x in PCB.load(dst).segments)
    out = tmp_path / "out.kicad_pcb"
    assert run_pcb_transplant(str(src), str(dst), nets=["VIN"], output=str(out)) == 0
    res = PCB.load(out)
    assert not [x for x in res.segments if x.net_number == 1]
    assert "SRC has no copper" in capsys.readouterr().out


def test_library_rejects_unknown_net(tmp_path):
    src, dst = _make(tmp_path)
    with pytest.raises(TransplantError):
        transplant_nets(PCB.load(src), PCB.load(dst), ["NOPE"])


def test_drc_skipped_without_kicad_cli(tmp_path, monkeypatch, capsys):
    import kicad_tools.cli.runner as runner

    monkeypatch.setattr(runner, "find_kicad_cli", lambda: None)
    src, dst = _make(tmp_path)
    out = tmp_path / "out.kicad_pcb"
    assert run_pcb_transplant(str(src), str(dst), nets=["VIN"], output=str(out), drc=True) == 0
    assert "skipped" in capsys.readouterr().err


def test_cli_dispatch(tmp_path):
    src, dst = _make(tmp_path)
    out = tmp_path / "out.kicad_pcb"
    rc = kct_main(["pcb", "transplant", str(src), str(dst), "--nets", "VIN,VOUT", "-o", str(out)])
    assert rc == 0 and out.exists()


def test_format_json_single_document(tmp_path, capsys):
    import json

    src, dst = _make(tmp_path, src_edit=_widen_vin)
    out = tmp_path / "out.kicad_pcb"
    rc = run_pcb_transplant(str(src), str(dst), nets=["VIN"], output=str(out), fmt="json")
    assert rc == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["output"] == str(out)
    assert doc["nets"]["VIN"]["src_has_copper"] is True


def test_format_json_error_document(tmp_path, capsys):
    import json

    src, dst = _make(tmp_path)
    rc = run_pcb_transplant(str(src), str(dst), nets=["NOPE"], output=None, fmt="json")
    assert rc == 1
    assert "error" in json.loads(capsys.readouterr().out)


def test_format_json_dry_run(tmp_path, capsys):
    import json

    src, dst = _make(tmp_path, src_edit=_widen_vin)
    rc = run_pcb_transplant(str(src), str(dst), nets=["VIN"], output=None, dry_run=True, fmt="json")
    assert rc == 2
    doc = json.loads(capsys.readouterr().out)
    assert doc["dry_run"] is True and doc["diff"] is not None


# ---- circuit transplant (issue #11166) --------------------------------------
#
# SRC routes one shared net BIAS from R1/2 into two branches (Q1/1, Q2/1); DST
# is the next revision of the same placement with the net split into BIAS_A
# (Q1) and BIAS_B (Q2).  Net numbers differ between the boards (GND is 3 in
# SRC, 4 in DST) so a remap bug shows up.  Pad 1 of a part at (x, y) sits at
# (x - 0.51, y), pad 2 at (x + 0.51, y).

XY = tuple[float, float]
SRC_NETS = {0: "", 1: "VCC", 2: "BIAS", 3: "GND"}
DST_NETS = {0: "", 1: "VCC", 2: "BIAS_A", 3: "BIAS_B", 4: "GND"}
SELECTIONS = [
    CircuitSelection(["Q1"], {"BIAS": "BIAS_A"}, (98, 96, 112, 104), "A"),
    CircuitSelection(["Q2"], {"BIAS": "BIAS_B"}, (98, 116, 112, 124), "B"),
]


def _uid(n: int) -> str:
    return f"00000000-0000-0000-0000-{n:012d}"


def _seg(a: XY, b: XY, net: int, n: int, layer: str = "F.Cu") -> str:
    return (
        f"  (segment (start {a[0]} {a[1]}) (end {b[0]} {b[1]}) (width 0.25) "
        f'(layer "{layer}") (net {net}) (uuid "{_uid(n)}"))\n'
    )


def _via(at: XY, net: int, n: int) -> str:
    return (
        f'  (via (at {at[0]} {at[1]}) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") '
        f'(net {net}) (uuid "{_uid(n)}"))\n'
    )


def _arc(a: XY, m: XY, b: XY, net: int, n: int) -> str:
    return (
        f"  (arc (start {a[0]} {a[1]}) (mid {m[0]} {m[1]}) (end {b[0]} {b[1]}) "
        f'(width 0.25) (layer "F.Cu") (net {net}) (uuid "{_uid(n)}"))\n'
    )


def _smd(table: dict[int, str], ref: str, x: float, y: float, net1: int, net2: int, n: int) -> str:
    pad = (
        '    (pad "{num}" smd roundrect (at {dx} 0) (size 0.54 0.64)\n'
        "      "
        '(layers "F.Cu" "F.Paste" "F.Mask") (roundrect_rratio 0.25) (net {net} "{name}"))\n'
    )
    return (
        '  (footprint "Resistor_SMD:R_0402_1005Metric"\n'
        '    (layer "F.Cu")\n'
        f'    (uuid "{_uid(n)}")\n'
        f"    (at {x} {y})\n"
        f'    (property "Reference" "{ref}" (at 0 -1.5 0) (layer "F.SilkS")\n'
        "      (effects (font (size 1.0 1.0) (thickness 0.15)))\n"
        f'      (uuid "{_uid(n + 1)}"))\n'
        f'    (property "Value" "10k" (at 0 1.5 0) (layer "F.Fab") (uuid "{_uid(n + 2)}"))\n'
        + pad.format(num="1", dx=-0.51, net=net1, name=table[net1])
        + pad.format(num="2", dx=0.51, net=net2, name=table[net2])
        + "  )\n"
    )


def _board(table: dict[int, str], footprints: list[str], copper: list[str]) -> str:
    nets = "".join(f'  (net {n} "{name}")\n' for n, name in table.items())
    return (
        "(kicad_pcb\n"
        "  (version 20240108)\n"
        '  (generator "test")\n'
        '  (generator_version "8.0")\n'
        "  (general (thickness 1.6) (legacy_teardrops no))\n"
        '  (paper "A4")\n'
        "  (layers\n"
        '    (0 "F.Cu" signal)\n'
        '    (31 "B.Cu" signal)\n'
        '    (37 "F.SilkS" user "F.Silkscreen")\n'
        '    (44 "Edge.Cuts" user)\n'
        '    (47 "F.CrtYd" user "F.Courtyard")\n'
        '    (49 "F.Fab" user)\n'
        "  )\n"
        "  (setup (pad_to_mask_clearance 0))\n"
        f"{nets}"
        "  (gr_rect (start 85 85) (end 125 135)\n"
        "    (stroke (width 0.1) (type default))\n"
        "    (fill none)\n"
        '    (layer "Edge.Cuts")\n'
        "  )\n"
        f"{''.join(footprints)}{''.join(copper)})"
        "\n"
    )


def _src_board(
    copper: list[str] | None = None,
    *,
    r1: tuple[int, int] = (1, 2),
    q1: tuple[int, int] = (2, 3),
    q2: tuple[int, int] = (2, 3),
    q1_at: tuple[float, float] = (110, 100),
) -> str:
    copper = copper if copper is not None else SRC_COPPER
    footprints = [
        _smd(SRC_NETS, "R1", 95, 110, *r1, 100),
        _smd(SRC_NETS, "Q1", *q1_at, *q1, 110),
        _smd(SRC_NETS, "Q2", 110, 120, *q2, 120),
    ]
    return _board(SRC_NETS, footprints, copper)


def _dst_board(
    copper: list[str] | None = None,
    *,
    r1: tuple[int, int] = (1, 2),
    q1: tuple[int, int] = (2, 4),
    q2: tuple[int, int] = (3, 4),
    q1_at: tuple[float, float] = (110, 100),
    r1_at: tuple[float, float] = (95, 110),
    extra: list[str] | None = None,
) -> str:
    copper = copper if copper is not None else DST_COPPER
    footprints = [
        _smd(DST_NETS, "R1", *r1_at, *r1, 400),
        _smd(DST_NETS, "Q1", *q1_at, *q1, 410),
        _smd(DST_NETS, "Q2", 110, 120, *q2, 420),
        *(extra or []),
    ]
    return _board(DST_NETS, footprints, copper)


SRC_COPPER = [
    _seg((95.51, 110), (100, 110), 2, 200),  # trunk from R1/2: outside both boundaries
    _seg((100, 110), (100, 100), 2, 201),  # branch A, crosses y = 104
    _seg((100, 100), (109.49, 100), 2, 202),  # branch A, lands on Q1/1
    _seg((110.51, 100), (115, 100), 3, 203),  # Q1/2 GND: inside A, not mapped
    _seg((100, 110), (100, 120), 2, 204),  # branch B, crosses y = 116
    _via((100, 117), 2, 205),  # branch B via
    _seg((100, 120), (109.49, 120), 2, 206),  # branch B, lands on Q2/1
]
DST_COPPER = [
    _seg((94.49, 110), (90, 110), 1, 500),  # VCC
    _via((110.51, 100), 4, 501),  # GND via at Q1/2
    _seg((110.51, 120), (115, 120), 4, 502),  # GND from Q2/2
]


def _write(tmp_path: Path, name: str, text: str) -> Path:
    path = tmp_path / name
    path.write_text(text)
    return path


def _pair(tmp_path: Path, src_text: str | None = None, dst_text: str | None = None):
    tmp_path.mkdir(parents=True, exist_ok=True)
    src = _write(tmp_path, "src.kicad_pcb", src_text if src_text is not None else _src_board())
    dst = _write(tmp_path, "dst.kicad_pcb", dst_text if dst_text is not None else _dst_board())
    return PCB.load(src), PCB.load(dst), dst


def _saved(pcb: PCB, tmp_path: Path, name: str = "out.kicad_pcb") -> PCB:
    """Persist and reload: ``PCB`` caches its copper lists at load time."""
    pcb.save(tmp_path / name)
    return PCB.load(tmp_path / name)


def _sheet(pcb: PCB, p: tuple[float, float]) -> tuple[float, float]:
    """A board-relative coordinate back to file coordinates (the fixture's
    outline starts at (85, 85), so the two frames differ)."""
    return (round(p[0] + pcb.board_origin[0], 6), round(p[1] + pcb.board_origin[1], 6))


def _segs(pcb: PCB, net: int) -> set[tuple]:
    return {
        (_sheet(pcb, s.start), _sheet(pcb, s.end), s.layer, round(s.width, 6))
        for s in pcb.segments
        if s.net_number == net
    }


def _arcs(pcb: PCB, net: int) -> list[tuple]:
    return [
        (_sheet(pcb, a.start), _sheet(pcb, a.mid), _sheet(pcb, a.end))
        for a in pcb.arcs
        if a.net_number == net
    ]


def _vias(pcb: PCB, net: int) -> set[tuple]:
    return {(_sheet(pcb, v.position), round(v.size, 6)) for v in pcb.vias if v.net_number == net}


def _uuids(path: Path) -> list[str]:
    return re.findall(r'\(uuid "([^"]+)"\)', path.read_text())


def _non_copper_text(path: Path) -> list[str]:
    pcb = PCB.load(path)
    return [
        child.to_string()
        for child in pcb._sexp.children
        if child.is_atom or child.name not in ("segment", "arc", "via")
    ]


def test_circuit_two_branches_map_to_two_nets(tmp_path):
    src, dst, _ = _pair(tmp_path)
    result = transplant_circuit(src, dst, SELECTIONS)
    by_name = {s.name: s for s in result.selections}
    assert by_name["A"].added_tracks == 2 and by_name["A"].added_vias == 0
    assert by_name["B"].added_tracks == 2 and by_name["B"].added_vias == 1
    assert not result.conflicts and not result.mismatches
    out = _saved(dst, tmp_path)
    # Only each branch's own copper: the trunk and the unmapped GND track stay behind.
    assert _segs(out, 2) == {
        ((100, 104), (100, 100), "F.Cu", 0.25),
        ((100, 100), (109.49, 100), "F.Cu", 0.25),
    }
    assert _segs(out, 3) == {
        ((100, 116), (100, 120), "F.Cu", 0.25),
        ((100, 120), (109.49, 120), "F.Cu", 0.25),
    }
    assert _vias(out, 3) == {((100, 117), 0.6)}
    assert len(_segs(out, 4)) == 1 and len(_vias(out, 4)) == 1  # DST's own GND copper
    assert _segs(out, 1) == {((94.49, 110), (90, 110), "F.Cu", 0.25)}
    assert len(out.segments) == 2 + 2 + 2 and len(out.vias) == 1 + 1  # DST's own + inserted


@pytest.mark.parametrize(
    ("copper", "kind"),
    [
        ([_seg((100, 110), (100, 120), 2, 204)], "segment"),
        ([_arc((100, 110), (102, 115), (100, 120), 2, 204)], "arc"),
        ([_via((100, 114), 2, 205)], "via"),
    ],
)
def test_circuit_refuses_shared_copper_before_mutating_dst(tmp_path, copper, kind):
    src, dst, _ = _pair(tmp_path, _src_board(copper))
    selections = [
        replace(SELECTIONS[0], boundary=(98, 96, 112, 118)),
        replace(SELECTIONS[1], boundary=(98, 112, 112, 124)),
    ]
    before = dst._sexp.to_string()
    for order in (selections, selections[::-1]):
        with pytest.raises(TransplantError) as error:
            transplant_circuit(src, dst, order, force=True)
        message = str(error.value)
        assert all(word in message for word in ("BIAS_A", "BIAS_B", kind, "'A'", "'B'"))
        assert dst._sexp.to_string() == before


@pytest.mark.parametrize(
    ("gap", "touching"), [(0.10, True), (0.20, True), (0.200001, False), (0.50, False)]
)
def test_circuit_keeps_separate_cuts_of_one_legacy_track(tmp_path, gap, touching):
    # Older boards can omit the UUID. End caps of a 0.2 mm track touch
    # across a 0.2 mm centreline gap and separate one KiCad grid unit later.
    line = '(segment (start 100 110) (end 100 120) (width 0.2) (layer "F.Cu") (net 2))'
    src, dst, _ = _pair(tmp_path, _src_board([line]))
    selections = [
        replace(SELECTIONS[0], boundary=(98, 96, 112, 112)),
        replace(SELECTIONS[1], boundary=(98, 112 + gap, 112, 124)),
    ]
    if touching:
        with pytest.raises(TransplantError, match="overlap"):
            plan_circuit(src, dst, selections)
    else:
        plan = plan_circuit(src, dst, selections)
        assert [s.added_tracks for s in plan.report.selections] == [1, 1]


def test_circuit_allows_nested_selections_with_the_same_destination_net(tmp_path):
    src, dst, _ = _pair(tmp_path, dst_text=_dst_board(q2=(2, 4)))
    selections = [
        replace(SELECTIONS[0], boundary=(98, 96, 112, 124)),
        replace(SELECTIONS[1], net_map={"BIAS": "BIAS_A"}, boundary=(98, 112, 112, 124)),
    ]
    plan = plan_circuit(src, dst, selections)
    assert all(s.added_tracks for s in plan.report.selections)


def _adjacent_selections():
    return [
        replace(SELECTIONS[0], boundary=(98, 96, 112, 112)),
        replace(SELECTIONS[1], boundary=(98, 112, 112, 124)),
    ]


@pytest.mark.parametrize(
    "copper",
    [
        [_seg((109.49, 100), (100, 112), 2, 301), _seg((100, 112), (109.49, 120), 2, 302)],
        [
            _arc((109.49, 100), (104, 105), (100, 112), 2, 301),
            _seg((100, 112), (109.49, 120), 2, 302),
        ],
        [
            _seg((109.49, 100), (100, 111.9), 2, 300),
            _via((100, 111.9), 2, 301),
            _seg((100, 112.05), (105, 120), 2, 302, "B.Cu"),
            _via((105, 120), 2, 303),
            _seg((105, 120), (109.49, 120), 2, 304),
        ],
    ],
    ids=["joined-tracks", "arc-to-track", "through-via-to-back-track"],
)
def test_cli_refuses_contact_between_distinct_source_items(tmp_path, capsys, copper):
    _, _, dst = _pair(tmp_path, _src_board(copper), _dst_board(copper=[]))
    src = tmp_path / "src.kicad_pcb"
    spec = _spec(tmp_path, _adjacent_selections())
    output = tmp_path / "existing.kicad_pcb"
    output.write_bytes(b"previous output")
    before = [p.read_bytes() for p in (src, dst, output)]
    args = ["pcb", "transplant", str(src), str(dst), "--circuit", str(spec)]

    for mode in (["--dry-run"], ["-o", str(output)], ["--force", "-o", str(output)]):
        assert kct_main([*args, *mode, "--format", "json"]) == 1
        error = json.loads(capsys.readouterr().out)["error"]
        assert all(word in error for word in ("'A'", "'B'", "BIAS_A", "BIAS_B"))
        assert [p.read_bytes() for p in (src, dst, output)] == before


@pytest.mark.parametrize("gap", [0, 0.000001], ids=["tangent", "one-nm-gap"])
@pytest.mark.parametrize("second_arc", [False, True], ids=["arc-to-line", "arc-to-arc"])
def test_circuit_contact_at_the_swept_copper_edge(tmp_path, second_arc, gap):
    # The 0.25 mm copper touches at the apex, between vertices of the arc
    # polyline used elsewhere for clearance reporting.
    first = _arc((101.875, 110), (100, 111.875), (98.125, 110), 2, 301)
    if second_arc:
        second = _arc((98.125, 114 + gap), (100, 112.125 + gap), (101.875, 114 + gap), 2, 302)
    else:
        second = _seg((99, 112.125 + gap), (101, 112.125 + gap), 2, 302)
    src, dst, _ = _pair(tmp_path, _src_board([first, second]), _dst_board(copper=[]))
    selections = _adjacent_selections()
    for order in (selections, selections[::-1]):
        if gap == 0:
            with pytest.raises(TransplantError, match="overlap"):
                plan_circuit(src, dst, order)
        else:
            assert [s.added_tracks for s in plan_circuit(src, dst, order).report.selections] == [
                1,
                1,
            ]


@pytest.mark.parametrize(
    ("layer", "second_y", "target"),
    [("B.Cu", 112, "BIAS_B"), ("F.Cu", 112.250001, "BIAS_B"), ("F.Cu", 112, "BIAS_A")],
    ids=["isolated-layers", "copper-gap", "shared-net"],
)
def test_circuit_allows_distinct_source_items_without_cross_net_contact(
    tmp_path, layer, second_y, target
):
    copper = [
        _seg((100, 104), (100, 112), 2, 301),
        _seg((100, second_y), (100, 120), 2, 302, layer),
    ]
    src, dst, _ = _pair(
        tmp_path, _src_board(copper), _dst_board(copper=[], q2=(2 if target == "BIAS_A" else 3, 4))
    )
    a, b = _adjacent_selections()
    result = transplant_circuit(src, dst, [a, replace(b, net_map={"BIAS": target})])
    assert [selection.added_tracks for selection in result.selections] == [1, 1]
    assert not result.conflicts


def test_cli_refuses_overlapping_remaps_in_preview_and_before_writing(tmp_path, capsys):
    boards, dst, _ = _cli_pair(tmp_path)
    spec = _spec(
        tmp_path,
        [
            replace(SELECTIONS[0], boundary=(98, 96, 112, 118)),
            replace(SELECTIONS[1], boundary=(98, 112, 112, 124)),
        ],
    )
    original = dst.read_bytes()
    output = tmp_path / "existing.kicad_pcb"
    output.write_bytes(b"previous output")
    for options in (["--dry-run"], ["-o", str(output)], ["-o", str(output), "--force"]):
        assert (
            kct_main(
                ["pcb", "transplant", *boards, "--circuit", str(spec), "--format", "json", *options]
            )
            == 1
        )
        error = json.loads(capsys.readouterr().out)["error"]
        assert "'A'" in error and "'B'" in error and "overlap" in error
        assert dst.read_bytes() == original and output.read_bytes() == b"previous output"


def test_circuit_clipped_and_left_open_lists(tmp_path):
    src, dst, _ = _pair(tmp_path)
    result = transplant_circuit(src, dst, SELECTIONS)
    a, b = result.selections
    assert [(c.kind, c.src_net, c.dst_net, c.layer) for c in a.clipped] == [
        ("segment", "BIAS", "BIAS_A", "F.Cu")
    ]
    assert a.clipped[0].point == pytest.approx((100, 104))
    assert [(o.kind, o.dst_net, o.layer) for o in a.left_open] == [("segment", "BIAS_A", "F.Cu")]
    assert a.left_open[0].point == pytest.approx((100, 104))
    assert [(c.dst_net, c.uuid) for c in b.clipped] == [("BIAS_B", _uid(204))]
    assert b.clipped[0].point == pytest.approx((100, 116))
    assert [(o.dst_net, o.uuid) for o in b.left_open] == [("BIAS_B", _uid(204))]
    assert b.left_open[0].point == pytest.approx((100, 116))


def test_circuit_unselected_footprint_pads_cannot_refuse(tmp_path):
    # R1/2 moved from BIAS to GND and R1 itself moved 1.5 mm in DST.  R1 is in
    # no selection, so the pad check never looks at it...
    src, dst, _ = _pair(tmp_path, dst_text=_dst_board(r1=(1, 4), r1_at=(96.5, 110)))
    assert not transplant_circuit(src, dst, SELECTIONS).conflicts
    # ...while the same pad refuses once R1 is listed.
    src, dst, _ = _pair(tmp_path, dst_text=_dst_board(r1=(1, 4)))
    listed = [CircuitSelection(["Q1", "R1"], {"BIAS": "BIAS_A"}, (85, 85, 125, 135))]
    with pytest.raises(
        TransplantError, match=r"R1/2: SRC net BIAS maps to BIAS_A but the DST pad is on GND"
    ):
        transplant_circuit(src, dst, listed)


def test_circuit_pad_check_runs_under_net_map(tmp_path):
    # Q2/1 sits on the other channel's bias in DST: not what net_map leads to.
    src, dst, _ = _pair(tmp_path, dst_text=_dst_board(q2=(2, 4)))
    with pytest.raises(
        TransplantError, match=r"Q2/1: SRC net BIAS maps to BIAS_B but the DST pad is on BIAS_A"
    ):
        transplant_circuit(src, dst, SELECTIONS)
    # A listed footprint that moved between the revisions is refused too.
    src, dst, _ = _pair(tmp_path, dst_text=_dst_board(q1_at=(111, 100)))
    with pytest.raises(TransplantError, match=r"Q1/1 SRC \(109.49, 100\) vs DST \(110.49, 100\)"):
        transplant_circuit(src, dst, SELECTIONS)


def test_circuit_clips_boundary_straddling_arc(tmp_path):
    # Branch A enters its boundary along an arc: centre (100, 105), radius 5,
    # from (100, 110) through (95, 105) to (100, 100).  It meets x = 98 at
    # y = 105 - sqrt(21).
    copper = [c for c in SRC_COPPER if _uid(201) not in c]
    copper.insert(1, _arc((100, 110), (95, 105), (100, 100), 2, 201))
    entry = (98, 105 - math.sqrt(21))
    src, dst, _ = _pair(tmp_path, _src_board(copper))
    result = transplant_circuit(src, dst, SELECTIONS)
    (clipped,) = result.selections[0].clipped
    assert (clipped.kind, clipped.uuid) == ("arc", _uid(201))
    assert clipped.point == pytest.approx(entry, abs=1e-6)
    ((start, mid, end),) = _arcs(_saved(dst, tmp_path), 2)
    assert start == pytest.approx(entry, abs=1e-4)
    assert end == pytest.approx((100, 100), abs=1e-6)
    assert math.hypot(mid[0] - 100, mid[1] - 105) == pytest.approx(5, abs=1e-4)
    (open_end,) = result.selections[0].left_open
    assert (open_end.kind, open_end.point) == ("arc", pytest.approx(entry, abs=1e-6))
    assert result.selections[0].added_tracks == 2
    # A boundary the arc only passes through keeps that span alone, both ends cut.
    through = [CircuitSelection(["Q1"], {"BIAS": "BIAS_A"}, (96.5, 98, 99.5, 102), "A")]
    src, dst, _ = _pair(tmp_path / "through", _src_board(copper))
    report = plan_circuit(src, dst, through).report.selections[0]
    cut = {(round(c.point[0], 3), round(c.point[1], 3)) for c in report.clipped}
    assert cut == {
        (96.5, round(105 - math.sqrt(12.75), 3)),
        (99.5, round(105 - math.sqrt(24.75), 3)),
    }
    assert {(round(o.point[0], 3), round(o.point[1], 3)) for o in report.left_open} == cut
    assert report.added_tracks == 1 and not report.conflicts


def test_circuit_arc_tangent_to_boundary_is_not_cut(tmp_path):
    # Centre (100, 100), radius 5: the arc touches x = 95 at its midpoint
    # without leaving the boundary, so it is taken whole and nothing is cut.
    arc = _arc((100, 105), (95, 100), (100, 95), 2, 201)
    src, dst, _ = _pair(tmp_path, _src_board([arc]))
    sel = [CircuitSelection(["Q1"], {"BIAS": "BIAS_A"}, (95, 90, 112, 110))]
    report = transplant_circuit(src, dst, sel).selections[0]
    assert (report.added_tracks, report.clipped, report.left_open) == (1, [], [])
    ((start, mid, end),) = _arcs(_saved(dst, tmp_path), 2)
    assert (start, mid, end) == ((100, 105), (95, 100), (100, 95))


def test_circuit_via_on_boundary_kept_and_closes_cut_end(tmp_path):
    # The via sits exactly on selection B's edge: it is kept, and the track
    # cut there ends on it rather than in the open.
    copper = [c for c in SRC_COPPER if _uid(205) not in c]
    copper.insert(5, _via((100, 116), 2, 205))
    src, dst, _ = _pair(tmp_path, _src_board(copper))
    b = transplant_circuit(src, dst, SELECTIONS).selections[1]
    assert b.added_vias == 1 and _vias(_saved(dst, tmp_path), 3) == {((100, 116), 0.6)}
    assert [c.point for c in b.clipped] == [pytest.approx((100, 116))]
    assert b.left_open == []


def test_circuit_conflict_refuses_and_writes_nothing(tmp_path):
    # A GND track on F.Cu crosses branch A's landing track in DST.
    crossing = [*DST_COPPER, _seg((104, 97), (104, 103), 4, 503)]
    src, dst, _ = _pair(tmp_path, dst_text=_dst_board(crossing))
    before = dst._sexp.to_string()
    with pytest.raises(TransplantError) as info:
        transplant_circuit(src, dst, SELECTIONS)
    assert dst._sexp.to_string() == before
    (conflict,) = info.value.report.conflicts
    assert (conflict.incoming, conflict.incoming_net) == ("segment", "BIAS_A")
    assert (conflict.against, conflict.against_net, conflict.against_ref) == (
        "segment",
        "GND",
        _uid(503),
    )
    assert (conflict.layer, conflict.required) == ("F.Cu", 0.2)
    assert conflict.clearance < 0
    assert (
        "1 copper conflict(s) with DST on another net; refusing (re-run with force to write anyway):\n"
        "  A: F.Cu track on BIAS_A overlaps track on GND at (104, 97) (min 0.2 mm)"
    ) in str(info.value)
    # Planning alone never mutates; force writes, and the conflict stays reported.
    assert plan_circuit(src, dst, SELECTIONS).report.conflicts
    assert dst._sexp.to_string() == before
    result = transplant_circuit(src, dst, SELECTIONS, force=True)
    assert len(result.conflicts) == 1 and len(_segs(_saved(dst, tmp_path), 2)) == 2


def test_circuit_conflict_threshold_layers_and_same_net(tmp_path):
    # Edge to edge, 0.15 mm: under the 0.2 mm floor, over a 0.1 mm one.  Both
    # of branch A's pieces end 0.4 mm from where the GND track starts.
    near = [*DST_COPPER, _seg((100, 99.6), (109, 99.6), 4, 503)]
    src, dst, _ = _pair(tmp_path, dst_text=_dst_board(near))
    conflicts = plan_circuit(src, dst, SELECTIONS).report.conflicts
    assert len(conflicts) == 2
    assert {round(c.clearance, 6) for c in conflicts} == {0.15}
    assert not plan_circuit(src, dst, SELECTIONS, min_clearance=0.1).report.conflicts
    # The same track on B.Cu, or on the mapped net itself, is no conflict;
    # a GND via 0.175 mm from the route is, on the layer they share.
    quiet = [
        *DST_COPPER,
        _seg((100, 99.6), (109, 99.6), 4, 503, "B.Cu"),
        _seg((100, 100), (109.49, 100), 2, 504),
        _via((103, 100.6), 4, 505),
    ]
    src, dst, _ = _pair(tmp_path / "quiet", dst_text=_dst_board(quiet))
    (conflict,) = plan_circuit(src, dst, SELECTIONS).report.conflicts
    assert (conflict.incoming, conflict.against, conflict.against_net, conflict.against_ref) == (
        "segment",
        "via",
        "GND",
        _uid(505),
    )
    assert (conflict.layer, conflict.clearance) == ("F.Cu", pytest.approx(0.175, abs=1e-6))
    with pytest.raises(
        TransplantError, match="min_clearance must be a finite, non-negative number"
    ):
        plan_circuit(src, dst, SELECTIONS, min_clearance=-1)


def test_circuit_endpoint_mismatch_by_name(tmp_path):
    # Branch A has a vertex at (104, 100); DST added C9 there with GND pads,
    # so the incoming end lands on a pad whose net is not the mapped one.
    copper = [c for c in SRC_COPPER if _uid(202) not in c]
    copper[2:2] = [_seg((100, 100), (104, 100), 2, 202), _seg((104, 100), (109.49, 100), 2, 207)]
    c9 = _smd(DST_NETS, "C9", 104.51, 100, 4, 4, 430)
    src, dst, _ = _pair(tmp_path, _src_board(copper), _dst_board(extra=[c9]))
    report = plan_circuit(src, dst, SELECTIONS).report
    (mismatch,) = report.mismatches
    assert (mismatch.pad, mismatch.expected, mismatch.found) == ("C9/1", "BIAS_A", "GND")
    assert (mismatch.incoming, mismatch.point, mismatch.uuid) == ("segment", (104, 100), _uid(202))
    # The route also runs over both pads, which the conflict check reports by name.
    pads = {(c.against, c.against_ref, c.against_net) for c in report.conflicts}
    assert {("pad", "C9/1", "GND"), ("pad", "C9/2", "GND")} <= pads


def test_circuit_unknown_footprint_or_net_is_error_before_mutation(tmp_path):
    src, dst, _ = _pair(tmp_path)
    before = dst._sexp.to_string()
    box = (85, 85, 125, 135)
    bad = [
        ([CircuitSelection(["Q9"], {"BIAS": "BIAS_A"}, box)], "footprint(s) not found in SRC: Q9"),
        ([CircuitSelection(["Q1"], {"NOPE": "BIAS_A"}, box)], "net(s) not found in SRC: NOPE"),
        ([CircuitSelection(["Q1"], {"BIAS": "NOPE"}, box)], "net(s) not found in DST: NOPE"),
        ([], "no selections"),
    ]
    for selections, message in bad:
        with pytest.raises(TransplantError, match=re.escape(message)):
            transplant_circuit(src, dst, selections)
        assert dst._sexp.to_string() == before
    # A listed footprint the new revision dropped.
    parts = [_smd(DST_NETS, "Q1", 110, 100, 2, 4, 410), _smd(DST_NETS, "Q2", 110, 120, 3, 4, 420)]
    src, dst, _ = _pair(tmp_path / "dropped", dst_text=_board(DST_NETS, parts, DST_COPPER))
    with pytest.raises(TransplantError, match=r"footprint\(s\) not found in DST: R1"):
        transplant_circuit(src, dst, [CircuitSelection(["R1"], {"BIAS": "BIAS_A"}, box)])


def test_circuit_spec_parsing():
    good = [
        {
            "footprints": ["Q1"],
            "net_map": {"BIAS": "BIAS_A"},
            "boundary": [98, 96, 112, 104],
            "name": "A",
        },
        {
            "footprints": ["Q2"],
            "net_map": {"BIAS": "BIAS_B"},
            "boundary": {"x_min": 98, "y_min": 116, "x_max": 112, "y_max": 124},
        },
    ]
    parsed = circuit_selections_from_spec(good)
    assert parsed[0] == CircuitSelection(
        ["Q1"], {"BIAS": "BIAS_A"}, (98.0, 96.0, 112.0, 104.0), "A"
    )
    assert parsed[1].name == "selection 2"
    assert parsed[1].boundary == (98.0, 116.0, 112.0, 124.0)
    one = {"footprints": ["Q1"], "net_map": {"BIAS": "BIAS_A"}}
    bad = [
        (one, "must be a JSON list"),
        ([], "has no selections"),
        (["x"], "selection 1 must be an object"),
        ([{"net_map": {"BIAS": "BIAS_A"}}], "selection 1: 'footprints' must be a non-empty list"),
        (
            [{"footprints": ["Q1"], "net_map": {}}],
            "selection 1: 'net_map' must be a non-empty object",
        ),
        ([one], "selection 1: 'boundary' must be"),
        ([{**one, "boundary": [1, 2, 0, 4]}], "x_min <= x_max"),
        ([{**one, "boundary": [1, 2, 3, "x"]}], r"boundary\[3\] must be a finite number"),
        ([{**one, "boundary": {"x_min": 1}}], "needs x_min, y_min, x_max and y_max"),
    ]
    for doc, message in bad:
        with pytest.raises(TransplantError, match=message):
            circuit_selections_from_spec(doc)


def test_circuit_empty_boundary_takes_nothing(tmp_path):
    src, dst, _ = _pair(tmp_path)
    nowhere = [CircuitSelection(["Q1"], {"BIAS": "BIAS_A"}, (115, 130, 120, 135))]
    (report,) = transplant_circuit(src, dst, nowhere).selections
    assert (report.added_tracks, report.added_vias) == (0, 0)
    assert report.clipped == report.left_open == report.conflicts == report.mismatches == []


def test_circuit_preserves_dst_uuids_and_untouched_content(tmp_path):
    src, dst, dst_path = _pair(tmp_path)
    src_uuids = set(_uuids(dst_path.with_name("src.kicad_pcb")))
    transplant_circuit(src, dst, SELECTIONS)
    out = dst_path.with_name("out.kicad_pcb")
    dst.save(out)
    # Unrelated DST content is the input, item for item, once serialised.
    assert _non_copper_text(out) == _non_copper_text(dst_path)
    before, after = PCB.load(dst_path), PCB.load(out)
    assert {(s.uuid, s.start, s.end) for s in before.segments} <= {
        (s.uuid, s.start, s.end) for s in after.segments
    }
    assert {v.uuid for v in before.vias} <= {v.uuid for v in after.vias}
    # Every DST uuid survives; the inserted copper brings fresh, unique ones.
    out_uuids = _uuids(out)
    assert set(_uuids(dst_path)) <= set(out_uuids)
    assert len(out_uuids) == len(set(out_uuids))
    assert not (set(out_uuids) - set(_uuids(dst_path))) & src_uuids


def test_circuit_output_round_trips_through_kicad_tools(tmp_path):
    src, dst, _ = _pair(tmp_path)
    transplant_circuit(src, dst, SELECTIONS)
    first = _saved(dst, tmp_path)
    again = _saved(first, tmp_path, "again.kicad_pcb")
    assert _segs(again, 2) == _segs(first, 2) and _segs(again, 3) == _segs(first, 3)
    assert _vias(again, 3) == _vias(first, 3)
    assert _uuids(tmp_path / "again.kicad_pcb") == _uuids(tmp_path / "out.kicad_pcb")
    assert not [e for e in diff_pcbs(again, first).entries if e.status != "unchanged"]


# ---- circuit transplant: CLI ----------------------------------------------


def _spec(tmp_path: Path, selections=None) -> Path:
    doc = [
        {
            "name": s.name,
            "footprints": s.footprints,
            "net_map": s.net_map,
            "boundary": list(s.boundary),
        }
        for s in (selections if selections is not None else SELECTIONS)
    ]
    return _write(tmp_path, "circuit.json", json.dumps(doc))


def _cli_pair(tmp_path: Path, *, dst_text: str | None = None):
    _pair(tmp_path, dst_text=dst_text)
    boards = [str(tmp_path / "src.kicad_pcb"), str(tmp_path / "dst.kicad_pcb")]
    return boards, tmp_path / "dst.kicad_pcb", _spec(tmp_path)


def test_cli_circuit_writes_output_and_leaves_dst(tmp_path, capsys, monkeypatch):
    import kicad_tools.cli.runner as runner

    monkeypatch.setattr(runner, "find_kicad_cli", lambda: None)
    boards, dst_path, spec = _cli_pair(tmp_path)
    out = tmp_path / "out.kicad_pcb"
    before = dst_path.read_bytes()
    argv = ["pcb", "transplant", *boards, "--circuit", str(spec), "-o", str(out), "--drc"]
    assert kct_main(argv) == 0
    assert out.exists() and dst_path.read_bytes() == before
    captured = capsys.readouterr()
    assert "[A] Q1; BIAS -> BIAS_A: added 2 track(s)/0 via(s)" in captured.out
    assert "[B] Q2; BIAS -> BIAS_B: added 2 track(s)/1 via(s)" in captured.out
    assert "clipped: segment on F.Cu cut at (100, 104) (BIAS -> BIAS_A)" in captured.out
    assert (
        "left_open: segment end at (100, 116) on F.Cu lands on no selected pad or kept via"
        in captured.out
    )
    assert "conflict" not in captured.out
    assert "skipped" in captured.err  # the --drc skip behaviour is unchanged
    result = PCB.load(out)
    assert len(_segs(result, 2)) == 2 and len(_segs(result, 3)) == 2 and len(_vias(result, 3)) == 1


def test_cli_circuit_conflict_refuses_then_force(tmp_path, capsys):
    boards, dst_path, spec = _cli_pair(
        tmp_path, dst_text=_dst_board([*DST_COPPER, _seg((104, 97), (104, 103), 4, 503)])
    )
    out = tmp_path / "out.kicad_pcb"
    before = dst_path.read_bytes()
    argv = ["pcb", "transplant", *boards, "--circuit", str(spec), "-o", str(out)]
    assert kct_main(argv) == 1
    assert not out.exists() and dst_path.read_bytes() == before
    err = capsys.readouterr().err
    assert "Error: 1 copper conflict(s) with DST on another net" in err
    assert "A: F.Cu track on BIAS_A overlaps track on GND at (104, 97) (min 0.2 mm)" in err
    assert kct_main([*argv, "--force"]) == 0 and out.exists()
    assert "[force] wrote despite 1 conflict(s)" in capsys.readouterr().out


def test_cli_circuit_dry_run_lists_findings_writes_nothing(tmp_path, capsys):
    boards, dst_path, spec = _cli_pair(
        tmp_path, dst_text=_dst_board([*DST_COPPER, _seg((104, 97), (104, 103), 4, 503)])
    )
    out = tmp_path / "out.kicad_pcb"
    before = dst_path.read_bytes()
    rc = run_pcb_transplant(*boards, nets=[], output=str(out), dry_run=True, circuit=str(spec))
    assert rc == 2 and not out.exists() and dst_path.read_bytes() == before
    text = capsys.readouterr().out
    assert "clipped: segment on F.Cu cut at (100, 104) (BIAS -> BIAS_A)" in text
    assert "left_open:" in text and "mismatch" not in text
    assert "conflict: F.Cu track on BIAS_A overlaps track on GND at (104, 97) (min 0.2 mm)" in text
    assert "1 conflict(s): the write would be refused without --force" in text
    assert "[dry-run] nothing written; resulting change vs DST:" in text
    # A selection that takes nothing changes nothing: exit 0, still nothing written.
    nowhere = _spec(tmp_path, [CircuitSelection(["Q1"], {"BIAS": "BIAS_A"}, (115, 130, 120, 135))])
    rc = run_pcb_transplant(*boards, nets=[], output=None, dry_run=True, circuit=str(nowhere))
    assert rc == 0 and not out.exists()


def test_cli_circuit_json_documents(tmp_path, capsys):
    boards, dst_path, spec = _cli_pair(
        tmp_path, dst_text=_dst_board([*DST_COPPER, _seg((104, 97), (104, 103), 4, 503)])
    )
    out = tmp_path / "out.kicad_pcb"
    # A refusal is one document carrying the structured conflicts.
    rc = run_pcb_transplant(*boards, nets=[], output=str(out), circuit=str(spec), fmt="json")
    assert rc == 1 and not out.exists()
    doc = json.loads(capsys.readouterr().out)
    assert doc["error"].startswith("1 copper conflict(s) with DST on another net")
    assert doc["min_clearance"] == 0.2
    (conflict,) = doc["selections"][0]["conflicts"]
    assert (conflict["against"], conflict["against_net"], conflict["layer"]) == (
        "segment",
        "GND",
        "F.Cu",
    )
    assert (conflict["against_ref"], conflict["required"]) == (_uid(503), 0.2)
    assert conflict["clearance"] < 0
    # A dry run is one document with the same findings plus the diff.
    rc = run_pcb_transplant(
        *boards, nets=[], output=None, dry_run=True, circuit=str(spec), fmt="json"
    )
    assert rc == 2
    doc = json.loads(capsys.readouterr().out)
    assert doc["dry_run"] is True and doc["diff"] is not None and doc["output"] is None
    assert doc["force"] is False
    assert doc["selections"][1]["left_open"] == [
        {
            "kind": "segment",
            "dst_net": "BIAS_B",
            "layer": "F.Cu",
            "point": [100, 116],
            "uuid": _uid(204),
        }
    ]
    assert (doc["selections"][1]["added_tracks"], doc["selections"][1]["added_vias"]) == (2, 1)


def test_cli_circuit_mode_selection(tmp_path, capsys):
    boards, dst_path, spec = _cli_pair(tmp_path)
    out = tmp_path / "out.kicad_pcb"
    base = ["pcb", "transplant", *boards]
    assert kct_main([*base, "--nets", "BIAS", "--circuit", str(spec), "-o", str(out)]) == 1
    assert "mutually exclusive" in capsys.readouterr().err
    assert kct_main([*base, "-o", str(out)]) == 1
    assert "--nets requires at least one net name, or pass --circuit" in capsys.readouterr().err
    assert kct_main([*base, "--circuit", str(spec)]) == 1
    assert "-o/--output is required" in capsys.readouterr().err
    missing = [*base, "--circuit", str(tmp_path / "nope.json"), "-o", str(out)]
    assert kct_main(missing) == 1
    assert "cannot read --circuit" in capsys.readouterr().err
    broken = _write(tmp_path, "broken.json", "{not json")
    assert kct_main([*base, "--circuit", str(broken), "-o", str(out)]) == 1
    assert "is not valid JSON" in capsys.readouterr().err
    unknown = _write(
        tmp_path,
        "unknown.json",
        json.dumps(
            [{"footprints": ["Q9"], "net_map": {"BIAS": "BIAS_A"}, "boundary": [98, 96, 112, 104]}]
        ),
    )
    assert kct_main([*base, "--circuit", str(unknown), "-o", str(out)]) == 1
    assert "footprint(s) not found in SRC: Q9" in capsys.readouterr().err
    assert not out.exists()
