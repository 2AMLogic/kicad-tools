"""Keep Board 04's staircase repair connected on the copper it saves (Issue #10770)."""

from __future__ import annotations

import runpy
from pathlib import Path
from uuid import UUID

import pytest

from kicad_tools.analysis.net_status import NetStatusAnalyzer
from kicad_tools.cli.runner import find_kicad_cli
from kicad_tools.drc.geometric import run_geometric_drc
from kicad_tools.schema.pcb import PCB

RECIPE = Path(__file__).resolve().parents[1] / "boards/04-stm32-devboard/generate_design.py"


@pytest.fixture(scope="module")
def compress():
    return runpy.run_path(str(RECIPE))["compress_staircases"]


def _board(path: Path, *, tap: bool, locked: bool = False, second_staircase: bool = False) -> None:
    trunk = [(100, 100), (106, 100), (106.8, 99.2), (109.66, 99.2)]
    pads = [(trunk[0], 1), (trunk[-1], 1)]
    tracks = [(a, b, 1) for a, b in zip(trunk, trunk[1:], strict=False)]
    if tap:
        tap_pad = (101.5, 101.5)
        pads.append((tap_pad, 1))
        tracks.append(((103, 100), tap_pad, 1))
    if second_staircase:
        aux = [(x, y + 4) for x, y in trunk]
        pads.extend([(aux[0], 2), (aux[-1], 2)])
        tracks.extend((a, b, 2) for a, b in zip(aux, aux[1:], strict=False))
    else:
        # A covered trace on this net must survive the staircase pass.
        pads.extend([((99, 104), 2), ((112, 104), 2)])
        tracks.extend([((99, 104), (112, 104), 2), ((102, 104), (105, 104), 2)])
    items = []
    for index, ((x, y), net) in enumerate(pads, 1):
        name = "SIG" if net == 1 else "AUX"
        items.append(
            f'(footprint "TestPoint" (layer "F.Cu") (at {x} {y}) '
            f'(property "Reference" "TP{index}" (at 0 -2) (layer "F.SilkS")) '
            f'(pad "1" smd circle (at 0 0) (size 1 1) (layers "F.Cu" "F.Mask") (net {net} "{name}")))'
        )
    for index, (a, b, net) in enumerate(tracks, 1):
        lock = "(locked yes)" if locked and index == 2 else ""
        items.append(
            f"(segment (start {a[0]} {a[1]}) (end {b[0]} {b[1]}) "
            f'(width 0.2) (layer "F.Cu") (net {net}) {lock} (uuid "{UUID(int=index)}"))'
        )
    path.write_text(
        '(kicad_pcb (version 20241229) (generator "pcbnew")\n'
        '(general (thickness 1.6)) (layers (0 "F.Cu" signal) (31 "B.Cu" signal) '
        '(36 "B.SilkS" user) (37 "F.SilkS" user) (38 "B.Mask" user) (39 "F.Mask" user) '
        '(44 "Edge.Cuts" user))\n'
        '(setup (pad_to_mask_clearance 0)) (net 0 "") (net 1 "SIG") (net 2 "AUX")\n'
        "(gr_rect (start 96 96) (end 114 106) (stroke (width 0.05) (type default)) "
        '(fill none) (layer "Edge.Cuts"))\n' + "\n".join(items) + "\n)\n"
    )


def _aux_tracks(pcb: PCB) -> set[tuple]:
    return {(s.uuid, s.start, s.end, s.width, s.layer) for s in pcb.segments if s.net_number == 2}


@pytest.mark.parametrize("tap", [True, False], ids=["midspan-tap", "two-pads"])
def test_written_staircase_keeps_all_pads_connected(compress, tmp_path, tap):
    path = tmp_path / "stairs.kicad_pcb"
    _board(path, tap=tap)
    before = PCB.load(path)
    (status,) = NetStatusAnalyzer(before).analyze_nets({"SIG"}).nets
    assert status.open_connections == 0
    assert compress(path)

    after = PCB.load(path)
    (status,) = NetStatusAnalyzer(after).analyze_nets({"SIG"}).nets
    assert status.open_connections == 0
    assert status.connected_count == (3 if tap else 2)
    assert len(after.segments) == len(before.segments) - 1
    assert _aux_tracks(after) == _aux_tracks(before)
    saved = path.read_bytes()
    assert compress(path)
    assert path.read_bytes() == saved


def test_locked_staircase_reports_refusal_and_preserves_source(compress, tmp_path, capsys):
    path = tmp_path / "locked.kicad_pcb"
    _board(path, tap=True, second_staircase=True)
    assert compress(path)
    assert "2 chain(s) collapsed" in capsys.readouterr().out

    _board(path, tap=True, locked=True, second_staircase=True)
    before = path.read_bytes()
    assert compress(path) is False
    assert path.read_bytes() == before
    assert "locked_segment" in capsys.readouterr().out


@pytest.mark.parametrize("tap", [True, False], ids=["midspan-tap", "two-pads"])
def test_native_drc_on_saved_staircase(compress, tmp_path, tap):
    cli = find_kicad_cli()
    if cli is None:
        pytest.skip("KiCad CLI required for saved-board DRC")
    path = tmp_path / "stairs.kicad_pcb"
    _board(path, tap=tap)
    assert compress(path)
    native = run_geometric_drc(path, kicad_cli=cli, refill_zones=False, all_track_errors=True)
    assert native.ran, native.note
    assert native.unconnected_items == []
