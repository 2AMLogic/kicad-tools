"""Same-net pad copper covers a track's share of a pour-slot strip (Issue #10987).

On Board 03 the ``pour_slot`` advisory flagged a front-layer slot between VBUS
and UCAP whose UCAP track lay wholly inside capacitor pad C6.1: its copper,
rounded ends included, stayed at least 0.200 mm inside the land, so it added
no copper beyond the pad and could not carve a track-induced slot.  Native
KiCad 10.0.6 plotted identical copper with and without those segments.  The
detector now clips each track to the part of its run that leaves same-layer,
same-net pad copper, so only a genuinely exposed interval can report.

The five-row control matrix below is the issue's: a 50 x 40 mm board with a
front GND zone (0.20 mm clearance, 0.30 mm min thickness), two 0.40 mm
horizontal front tracks from x = 11 to 19 mm at y = 15.00 (NET1) and 15.95 mm
(NET2), a ground via, and the indicated rectangular NET2 pad centred on the
NET2 track at (15.00, 15.95).  The 0.550 mm rail-to-rail gap sits inside the
dropped-island band (0.400 < gap < 0.700 mm), so an exposed pair warns.

Issue #11060 adds the back-side control: the tracks on B.Cu, the NET2 one short
(13.23 to 14.50 mm), under a plated 4 x 4 mm roundrect NET2 land whose
back-side padstack layer carries the given ``(roundrect_rratio ...)`` token.
KiCad plots an omitted ratio as the square it writes on save, so that row must
match an explicit zero through both the pair iterator and the public check.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from kicad_tools.schema.pcb import PCB
from kicad_tools.sexp import parse_string
from kicad_tools.validate.rules.pour_slot import MIN_OVERLAP_MM, iter_pour_slot_pairs

CLEARANCE_MM = 0.200
MIN_THICKNESS_MM = 0.300

ZONE = """(zone
	(net "GND")
	(net_name "GND")
	(layer "F.Cu")
	(hatch edge 0.5)
	(connect_pads (clearance 0.2))
	(min_thickness 0.3)
	(fill yes (thermal_gap 0.3) (thermal_bridge_width 0.3) (island_removal_mode 0))
	(polygon (pts (xy 5 5) (xy 45 5) (xy 45 35) (xy 5 35)))
)
"""

#: ``(pad size, pad layer, NET2 track present, expected pour_slot warnings)``.
CONTROL_MATRIX = [
    ("absent", None, None, True, 1),
    ("front_full", "9.0 0.8", "F.Cu", True, 0),
    ("front_full_no_track", "9.0 0.8", "F.Cu", False, 0),
    ("front_short", "3.0 0.8", "F.Cu", True, 1),
    ("back_full", "9.0 0.8", "B.Cu", True, 1),
]

#: The witness point of every unclipped run: the rails' midpoint at x = 15.
WITNESS = (15.0, 15.475)


def _probe(
    tmp_path: Path,
    pad_size: str | None = None,
    pad_layer: str = "F.Cu",
    net2_track: bool = True,
    *,
    pad_center: tuple[float, float] = (15.0, 15.95),
    pad_net: str = "NET2",
    pad_shape: str = "rect",
    pad_rotation: float = 0.0,
    net2_run: tuple[float, float] = (11.0, 19.0),
    track_layer: str = "F.Cu",
    padstack: str = "",
    front_rratio: str | None = None,
) -> PCB:
    """The issue's probe board; ``pad_size`` absent places no pad."""
    pcb = PCB.create(width=50, height=40, layers=4 if padstack else 2, center=False)
    pcb.add_trace((11, 15), (19, 15), width=0.4, layer=track_layer, net="NET1")
    if net2_track:
        pcb.add_trace(
            (net2_run[0], 15.95), (net2_run[1], 15.95), width=0.4, layer=track_layer, net="NET2"
        )
    pcb.add_via(8, 20, size=0.6, drill=0.3, net="GND")
    if pad_size:
        number = pcb.add_net(pad_net).number
        # The footprint's rotation is folded into the pad's own angle token,
        # which is how KiCad serialises a rotated footprint.
        pad_at = f"(at 0 0 {pad_rotation})" if pad_rotation else "(at 0 0)"
        pad_type, drill = ("thru_hole", "(drill 0.3)") if padstack else ("smd", "")
        rounding = f" (roundrect_rratio {front_rratio})" if front_rratio is not None else ""
        pcb._sexp.append(
            parse_string(
                f'(footprint "Probe:Pad" (layer "F.Cu") (at {pad_center[0]} {pad_center[1]} '
                f'{pad_rotation}) (property "Reference" "C6" (at 0 0) (layer "F.Fab")) '
                f'(pad "1" {pad_type} {pad_shape} {pad_at} (size {pad_size}) {drill} '
                f'(layers "{pad_layer}"){rounding} (net {number} "{pad_net}") {padstack}))'
            )
        )
    pcb._sexp.append(parse_string(ZONE.replace('"F.Cu"', f'"{track_layer}"')))
    path = tmp_path / "probe.kicad_pcb"
    pcb.save(str(path))
    return PCB.load(str(path))


def _pairs(pcb: PCB) -> list:
    return sorted(iter_pour_slot_pairs(pcb), key=lambda p: p.location)


def _public_pour_slot_count(board: Path, capsys) -> int:
    from kicad_tools.cli import check_cmd

    check_cmd.main(
        [str(board), "--mfr", "jlcpcb", "--only", "pour_slot", "--drc-only", "--format", "json"]
    )
    report = json.loads(capsys.readouterr().out)
    assert report["coverage"]["pour_slot"]["state"] == "checked"
    return sum(f["rule_id"] == "pour_slot" for f in report["findings"])


@pytest.mark.parametrize(
    ("front", "back", "layer", "warnings"),
    [
        (9, 1, "F.Cu", 0),
        (9, 1, "B.Cu", 1),
        (1, 9, "F.Cu", 1),
        (1, 9, "B.Cu", 0),
        (9, 9, "In2.Cu", 1),
    ],
)
def test_plated_pad_covers_only_its_land_on_the_track_layer(
    tmp_path, capsys, front, back, layer, warnings
):
    stack = (
        '(padstack (mode front_inner_back) (layer "Inner" (shape rect) (size 1 0.8)) '
        f'(layer "B.Cu" (shape rect) (size {back} 0.8)))'
    )
    _probe(tmp_path, f"{front} 0.8", "*.Cu", track_layer=layer, padstack=stack)
    assert _public_pour_slot_count(tmp_path / "probe.kicad_pcb", capsys) == warnings


@pytest.mark.parametrize(("layer", "warnings"), [("In1.Cu", 0), ("In2.Cu", 1)])
def test_custom_padstack_resolves_named_inner_layers(tmp_path, capsys, layer, warnings):
    stack = (
        '(padstack (mode custom) (layer "In1.Cu" (shape rect) (size 9 0.8)) '
        '(layer "In2.Cu" (shape rect) (size 1 0.8)) (layer "B.Cu" (shape rect) (size 1 0.8)))'
    )
    _probe(tmp_path, "1 0.8", "*.Cu", track_layer=layer, padstack=stack)
    assert _public_pour_slot_count(tmp_path / "probe.kicad_pcb", capsys) == warnings


BACK_RATIO_MATRIX = [
    pytest.param("", True, 0, id="omitted"),
    pytest.param("(roundrect_rratio 0)", True, 0, id="zero"),
    pytest.param("(roundrect_rratio 0.25)", True, 1, id="quarter"),
    pytest.param("(roundrect_rratio 0.5)", True, 1, id="half"),
    pytest.param("", False, 0, id="omitted-no-track"),
    pytest.param("(roundrect_rratio 0)", False, 0, id="zero-no-track"),
    pytest.param("(roundrect_rratio 0.25)", False, 0, id="quarter-no-track"),
    pytest.param("(roundrect_rratio 0.5)", False, 0, id="half-no-track"),
]


def _roundrect_back_probe(
    tmp_path: Path, back_ratio: str, front_ratio: str, net2_track: bool
) -> PCB:
    """The issue's plated 4 x 4 mm land: rounded front, square inner layer and the back land.

    The NET2 pad sits at (15, 17.72) below a short NET2 track from x = 13.23 to
    14.50, so a square back land covers the track and a rounded one exposes its
    left end.  ``front_ratio`` is the front land's own ``(roundrect_rratio)``.
    """
    stack = (
        '(padstack (mode front_inner_back) (layer "Inner" (shape rect) (size 4 4)) '
        f'(layer "B.Cu" (shape roundrect) (size 4 4){back_ratio}))'
    )
    return _probe(
        tmp_path,
        "4 4",
        "*.Cu",
        net2_track,
        pad_shape="roundrect",
        pad_center=(15.0, 17.72),
        net2_run=(13.23, 14.50),
        track_layer="B.Cu",
        padstack=stack,
        front_rratio=front_ratio,
    )


@pytest.mark.parametrize("front_ratio", ["0.1", "0.5"])
@pytest.mark.parametrize(("back_ratio", "net2_track", "warnings"), BACK_RATIO_MATRIX)
def test_back_land_rounds_only_by_its_own_ratio_through_the_pair_iterator(
    tmp_path, back_ratio, net2_track, warnings, front_ratio
):
    """Issue #11060: an omitted back ratio is KiCad's square, whatever the front land's ratio.

    ``BACK_RATIO_MATRIX`` is the back land's ``(roundrect_rratio)`` token (empty
    omits it), the NET2 track's presence and the expected warnings.  Omitted and
    ``0`` are the same copper before and after KiCad saves the board (it writes
    an explicit zero), so neither warns; an authored 0.25 or 0.5 exposes the
    track's end and keeps its warning.
    """
    pairs = _pairs(_roundrect_back_probe(tmp_path, back_ratio, front_ratio, net2_track))
    assert len(pairs) == warnings, (back_ratio, front_ratio, net2_track)
    if pairs:
        assert pairs[0].gap == pytest.approx(0.55)


@pytest.mark.parametrize("front_ratio", ["0.1", "0.5"])
@pytest.mark.parametrize(("back_ratio", "net2_track", "warnings"), BACK_RATIO_MATRIX)
def test_back_land_rounds_only_by_its_own_ratio_through_the_public_check(
    tmp_path, capsys, back_ratio, net2_track, warnings, front_ratio
):
    _roundrect_back_probe(tmp_path, back_ratio, front_ratio, net2_track)
    assert _public_pour_slot_count(tmp_path / "probe.kicad_pcb", capsys) == warnings, (
        back_ratio,
        front_ratio,
        net2_track,
    )


@pytest.mark.parametrize(("name", "pad", "layer", "track", "warnings"), CONTROL_MATRIX)
def test_control_matrix_through_the_pair_iterator(tmp_path, name, pad, layer, track, warnings):
    pairs = _pairs(_probe(tmp_path, pad, layer, track))
    assert len(pairs) == warnings, (name, [(p.gap, p.overlap, p.location) for p in pairs])
    if pairs:
        assert pairs[0].gap == pytest.approx(0.55)


@pytest.mark.parametrize(("name", "pad", "layer", "track", "warnings"), CONTROL_MATRIX)
def test_control_matrix_through_the_public_check(
    tmp_path, capsys, name, pad, layer, track, warnings
):
    _probe(tmp_path, pad, layer, track)
    assert _public_pour_slot_count(tmp_path / "probe.kicad_pcb", capsys) == warnings, name


@pytest.mark.parametrize(("pad", "layer"), [(None, "F.Cu"), ("9.0 0.8", "B.Cu")], ids=["1", "5"])
def test_uncovered_runs_keep_the_witness_point(tmp_path, pad, layer):
    """No pad, or a pad on the other side: the whole 8 mm run reports as before."""
    (pair,) = _pairs(_probe(tmp_path, pad, layer))
    assert pair.gap == pytest.approx(0.55)
    assert pair.overlap == pytest.approx(8.0)
    assert pair.location == pytest.approx(WITNESS)


def test_covered_track_cannot_form_a_slot(tmp_path):
    """Row 2: the NET2 track stays well inside its F.Cu land, so nothing reports."""
    from shapely.geometry import LineString

    pcb = _probe(tmp_path, "9.0 0.8")
    track = next(s for s in pcb.segments if s.net_name == "NET2")
    copper = LineString([track.start, track.end]).buffer(track.width / 2)
    (pad,) = [p for fp in pcb.footprints for p in fp.pads]
    from kicad_tools.validate.rules.clearance import _pad_polygon

    land = _pad_polygon(pad, pcb.footprints[0])
    # The premise, in geometry: every part of the track copper is >= 0.2 mm
    # inside the land, rounded ends included.
    assert land.buffer(-CLEARANCE_MM).covers(copper)
    assert _pairs(pcb) == []


def test_short_pad_reports_the_exposed_runs_only(tmp_path):
    """Row 4: a 3 mm pad leaves both sides of the track exposed; one pair warns."""
    (pair,) = _pairs(_probe(tmp_path, "3.0 0.8"))
    assert pair.gap == pytest.approx(0.55)
    # Exposed run x = 11..13.5 or 16.5..19: 2.5 mm each, not the full 8 mm,
    # and the witness sits inside that run rather than under the pad.
    assert pair.overlap == pytest.approx(2.5, abs=0.01)
    assert pair.location[1] == pytest.approx(WITNESS[1])
    assert pair.location[0] == pytest.approx(12.25, abs=0.01) or pair.location[0] == pytest.approx(
        17.75, abs=0.01
    )


def test_track_extending_past_a_pad_reports_the_exposed_interval(tmp_path):
    """A pad ending at x = 17.5 covers the first 6.5 mm; the rest still reports."""
    (pair,) = _pairs(_probe(tmp_path, "9.0 0.8", pad_center=(13.0, 15.95)))
    assert pair.gap == pytest.approx(0.55)
    assert pair.overlap == pytest.approx(1.5, abs=0.01)
    assert pair.location == pytest.approx((18.25, 15.475), abs=0.01)


@pytest.mark.parametrize(
    ("pad_center", "warnings", "overlap"),
    [((14.7, 15.95), 1, 0.05), ((14.75, 15.95), 0, None)],
    ids=["sliver-exposed", "cap-covered"],
)
def test_remainder_under_min_overlap_is_dropped(tmp_path, pad_center, warnings, overlap):
    """An 8.5 mm pad whose right edge sits at 18.95 / 19.0 mm.

    The first leaves a 0.05 mm exposed interval, just over ``MIN_OVERLAP_MM``;
    the second leaves only the track's rounded end, inside the pad's span.
    """
    pcb = _probe(tmp_path, "8.5 0.8", pad_center=pad_center)
    pairs = _pairs(pcb)
    assert len(pairs) == warnings
    if pairs:
        assert overlap > MIN_OVERLAP_MM
        assert pairs[0].overlap == pytest.approx(overlap, abs=0.01)


@pytest.mark.parametrize("shape", ["roundrect", "oval"])
def test_rounded_pad_corners_still_cover(tmp_path, shape):
    """A 9 x 0.8 mm land covers the 0.4 mm track whatever its corner style."""
    assert _pairs(_probe(tmp_path, "9.0 0.8", pad_shape=shape)) == []


@pytest.mark.parametrize(
    ("rotation", "size"), [(90.0, "0.8 9.0"), (180.0, "9.0 0.8"), (270.0, "0.8 9.0")]
)
def test_rotated_pad_covers_the_track(tmp_path, rotation, size):
    """The same 9 x 0.8 mm land, rotated.  The pad's own ``(at x y ANGLE)``
    token carries its absolute orientation, as KiCad writes it."""
    assert _pairs(_probe(tmp_path, size, pad_rotation=rotation)) == []


@pytest.mark.parametrize("pad_net", ["NET1", "NET3"])
def test_other_net_pad_does_not_cover(tmp_path, pad_net):
    """Land copper on another net leaves the NET2 track exposed and reportable."""
    (pair,) = _pairs(_probe(tmp_path, "9.0 0.8", pad_net=pad_net))
    assert pair.gap == pytest.approx(0.55)
    assert pair.location == pytest.approx(WITNESS)


@pytest.mark.parametrize(("name", "pad", "layer", "track", "warnings"), CONTROL_MATRIX)
def test_cleanup_selects_the_same_pairs(
    tmp_path, capsys, monkeypatch, name, pad, layer, track, warnings
):
    """``optimize-traces --pour-slots`` reads the same iterator, so it agrees."""
    from kicad_tools.cli import main

    _probe(tmp_path, pad, layer, track)
    board = tmp_path / "probe.kicad_pcb"
    monkeypatch.setattr(
        "kicad_tools.cli.optimize_cmd._refill_written_board", lambda *a, **kw: (True, None)
    )
    monkeypatch.setattr("kicad_tools.cli.optimize_cmd._kicad_cli_drc_counts", lambda *a, **kw: {})
    monkeypatch.setattr(
        "kicad_tools.cli.optimize_cmd._make_pour_fill_referee", lambda *a, **kw: lambda p, g: {}
    )
    assert main(["optimize-traces", str(board), "--pour-slots", "--format", "json"]) == 0
    result = json.loads(capsys.readouterr().out)["pour_slots"]
    assert result["pairs_before"] == warnings, name
    if not warnings:
        assert result["spread"] == 0
