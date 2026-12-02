"""Physical, current-independent protective-bond checks (issue #11545)."""

import json

import pytest

from kicad_tools.cli import main
from tests.test_copper_contact_parity import _fp, _seg, _smd, _tht, _via, _zone

_HEADER = """(kicad_pcb (version 20240108) (generator test)
(layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
(gr_rect (start 45 90) (end 90 125) (stroke (width 0.05) (type default))
 (fill none) (layer "Edge.Cuts"))
(net 1 "/PE") (net 2 "SIG")
"""
_XY = (59.1085, 103.4373)


def _board(*, transfer=None, extra=""):
    pad = _tht("1", 2, 0.8, 1).replace("GND", "/PE")
    if transfer is None:
        transfer = _via(*_XY).replace("(size 0.6) (drill 0.3)", "(size 0.8) (drill 0.4)")
    return "".join(
        (
            _HEADER,
            _fp("J13", 50, 103, pad),
            _fp("J1", 80, 103, pad),
            _fp("TP29", 55, 103.2, _smd("1", "rect", (1, 1), 1).replace("GND", "/PE")),
            _seg((50, 103), _XY, width=2),
            _seg(_XY, (80, 103), layer="B.Cu", width=2),
            transfer,
            _via(85, 116, net=2),
            extra,
            ")",
        )
    )


def _check(tmp_path, capsys, board, sink="J1.1"):
    path = tmp_path / "bench.kicad_pcb"
    path.write_text(board)
    rc = main(
        [
            "pcb",
            "protective-bond",
            str(path),
            "--net",
            "/PE",
            "--source",
            "J13.1",
            "--sink",
            sink,
            "--format",
            "json",
        ]
    )
    report = json.loads(capsys.readouterr().out)
    assert (report["source"], report["sink"], report["net"]) == ("J13.1", sink, "/PE")
    assert report["fault_current_withstand"] == "unverified"
    assert rc == (0 if report["continuity"] == "connected" else 1)
    assert path.read_text() == board
    return report


def test_single_series_barrel_and_source_side_tap(tmp_path, capsys):
    report = _check(tmp_path, capsys, _board())
    assert report["topology"] == "series_barrel"
    assert report["coordinate_frame"] == "sheet-absolute"
    (via,) = report["series_barrels"]
    assert via["at_mm"] == pytest.approx(_XY)
    assert via["layers"] == ["F.Cu", "B.Cu"]
    assert via["kind"] == "via"
    assert via["land_size_mm"]["F.Cu"] == [0.8, 0.8]
    assert via["drill_size_mm"] == [0.4, 0.4]
    tap = _check(tmp_path, capsys, _board(transfer=""), "TP29.1")
    assert tap["single_layer_routes"] == ["F.Cu"]
    assert tap["series_barrels"] == []


@pytest.mark.parametrize(
    "detour",
    [
        _seg(_XY, (80, 103)),
        '(arc (start 59.1085 103.4373) (mid 70 108) (end 80 103) (width 0.5) (layer "F.Cu") (net 1))',
        _zone(1, "F.Cu", 59, 102.8, 80, 103.5, "fill").replace("GND", "/PE"),
    ],
)
def test_detour_uses_single_face(tmp_path, capsys, detour):
    report = _check(tmp_path, capsys, _board(extra=detour))
    assert report["topology"] == "single_layer"
    assert report["single_layer_routes"] == ["F.Cu"]
    assert report["series_barrels"] == []


def test_parallel_barrels_retain_same_layer_land_contacts(tmp_path, capsys):
    # The secondary via's spurs and the main traces land on opposite edges
    # of the primary via. Cutting its whole disk would destroy the bypass.
    primary = _via(60, 103).replace("(size 0.6)", "(size 2)")
    bypass = _via(60, 110)
    front = _seg((60.8, 103), (60, 110), width=0.1)
    back = _seg((59.2, 103), (60, 110), layer="B.Cu", width=0.1)
    board = _board(transfer=primary + bypass, extra=front + back)
    board = board.replace(_seg((50, 103), _XY, width=2), _seg((50, 103), (59.2, 103), width=0.1))
    board = board.replace(
        _seg(_XY, (80, 103), layer="B.Cu", width=2),
        _seg((60.8, 103), (80, 103), layer="B.Cu", width=0.1),
    )
    report = _check(tmp_path, capsys, board)
    assert report["topology"] == "parallel_transfers"
    assert report["series_barrels"] == []
    assert _check(tmp_path, capsys, board.replace(primary, ""))["continuity"] == "open"


def test_foreign_via_cannot_close_open_pair(tmp_path, capsys):
    report = _check(tmp_path, capsys, _board(transfer=_via(*_XY, net=2)))
    assert report["continuity"] == "open"
    assert report["series_barrels"] == []


def test_plated_pad_transfer_uses_layer_specific_land(tmp_path, capsys):
    pad = (
        _tht("7", 1.5, 0.5, 1)
        .replace("GND", "/PE")
        .replace("(net 1", '(padstack (mode custom) (layer "B.Cu" (shape rect) (size 2 1))) (net 1')
    )
    # Only the extended back land reaches this track; the nominal round
    # front outline would leave a real clearance here.
    back = _seg((60.05, _XY[1]), (80, 103), layer="B.Cu", width=0.1)
    board = _board(transfer=_fp("TP5", *_XY, pad)).replace(
        _seg(_XY, (80, 103), layer="B.Cu", width=2), back
    )
    report = _check(tmp_path, capsys, board)
    (barrel,) = report["series_barrels"]
    assert barrel["pad"] == "TP5.7"
    assert barrel["land_size_mm"] == {"F.Cu": [1.5, 1.5], "B.Cu": [2, 1]}
    assert barrel["drill_size_mm"] == [0.5, 0.5]
    assert (
        _check(tmp_path, capsys, board.replace("(size 2 1)", "(size 1 1)"))["continuity"] == "open"
    )


def test_two_series_transfers_on_a_return_to_the_front(tmp_path, capsys):
    board = _board(extra=_via(70, 103) + _seg((70, 103), (80, 103))).replace(
        _seg(_XY, (80, 103), layer="B.Cu", width=2),
        _seg(_XY, (70, 103), layer="B.Cu", width=2),
    )
    report = _check(tmp_path, capsys, board)
    assert report["topology"] == "series_barrel"
    first, second = report["series_barrels"]
    assert first["at_mm"] == pytest.approx(_XY)
    assert second["at_mm"] == pytest.approx((70, 103))


@pytest.mark.parametrize(
    ("board", "sink"),
    [
        (_board(), "missing.1"),
        (_board(), "J13.1"),
        (_board(extra=_fp("J1", 85, 110, _tht("1", 2, 0.8, 1).replace("GND", "/PE"))), "J1.1"),
        (
            _board(extra=_fp("U1", 85, 110, _smd("1", "rect", (1, 1), 2).replace("VCC", "SIG"))),
            "U1.1",
        ),
        (
            _board(
                extra='(zone (net 1) (net_name "/PE") (layer "F.Cu") (polygon (pts (xy 50 100) (xy 80 100) (xy 80 105))))'
            ),
            "J1.1",
        ),
        (
            _board(
                transfer=_via(*_XY).replace(
                    "(size 0.6)", '(padstack (mode custom) (layer "B.Cu" (size 1))) (size 0.6)'
                )
            ),
            "J1.1",
        ),
    ],
)
def test_unverified_if_endpoints_or_geometry_unknown(tmp_path, capsys, board, sink):
    report = _check(tmp_path, capsys, board, sink)
    assert report["continuity"] == "unverified"
    assert report["reason"]
    assert report["series_barrels"] == []
