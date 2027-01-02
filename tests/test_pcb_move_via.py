"""Tests for pcb move-via command (pcb_move_via module)."""

import json
import shutil

import pytest

from kicad_tools.cli.pcb_move_via import run_move_via
from kicad_tools.schema.pcb import PCB
from tests._via_pair_board import (
    BURIED,
    HV_TRACK,
    KEEP_ENDS,
    REMOVED_PAD,
    THROUGH,
    WIDE_BACK_PAD,
    via_pair_board,
)


def _board(ox: float = 0.0, oy: float = 0.0, extra: str = "") -> str:
    def p(x, y):
        return f"{x + ox} {y + oy}"

    return f"""(kicad_pcb
  (version 20240108)
  (generator "test")
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
  (net 0 "")
  (net 1 "SIG")
  (net 2 "OTHER")
  (gr_rect (start {p(0, 0)}) (end {p(50, 50)}) (layer "Edge.Cuts") (stroke (width 0.1) (type default)))
  (segment (start {p(10, 10)}) (end {p(20, 10)}) (width 0.25) (layer "F.Cu") (net 1) (uuid "s1"))
  (segment (start {p(20, 10)}) (end {p(20, 20)}) (width 0.25) (layer "B.Cu") (net 1) (uuid "s2"))
  (segment (start {p(20, 10)}) (end {p(30, 10)}) (width 0.25) (layer "F.Cu") (net 2) (uuid "s3"))
  (via (at {p(20, 10)}) (size 0.8) (drill 0.4) (layers "F.Cu" "B.Cu") (net 1) (uuid "v1"))
  (via blind (at {p(40, 40)}) (size 0.8) (drill 0.4) (layers "F.Cu" "In1.Cu") (net 1) (uuid "v2"))
  (via (at {p(40.02, 40)}) (size 0.8) (drill 0.4) (layers "F.Cu" "B.Cu") (net 2) (uuid "v3"))
{extra})
"""


@pytest.fixture
def pcb_file(tmp_path):
    f = tmp_path / "b.kicad_pcb"
    f.write_text(_board())
    return f


def _seg(pcb, uuid):
    return next(s for s in pcb.segments if s.uuid == uuid)


def test_move_by_coordinate_drags_same_net_only(pcb_file):
    assert run_move_via(pcb_file, at=(20, 10), to=(22, 12), net="SIG") == 0
    pcb = PCB.load(pcb_file)
    via = next(v for v in pcb.vias if v.uuid == "v1")
    assert via.position == pytest.approx((22, 12))
    assert (via.size, via.drill, via.layers, via.net_number) == (0.8, 0.4, ["F.Cu", "B.Cu"], 1)
    assert _seg(pcb, "s1").end == pytest.approx((22, 12))
    assert _seg(pcb, "s2").start == pytest.approx((22, 12))
    # Other-net track sharing the point must not move.
    assert _seg(pcb, "s3").start == pytest.approx((20, 10))
    # Far end untouched.
    assert _seg(pcb, "s1").start == pytest.approx((10, 10))


def test_select_by_uuid_and_by_offset(pcb_file):
    assert run_move_via(pcb_file, uuid="v1", by=(1, -1)) == 0
    via = next(v for v in PCB.load(pcb_file).vias if v.uuid == "v1")
    assert via.position == pytest.approx((21, 9))


def test_via_type_preserved(pcb_file):
    assert run_move_via(pcb_file, uuid="v2", by=(1, 0)) == 0
    via = next(v for v in PCB.load(pcb_file).vias if v.uuid == "v2")
    assert via.via_type == "blind"


def test_ambiguous_and_missing_do_not_write(pcb_file, capsys):
    before = pcb_file.read_text()
    assert run_move_via(pcb_file, at=(40, 40), tolerance=0.1, to=(1, 1)) == 1
    assert "Ambiguous" in capsys.readouterr().err
    assert run_move_via(pcb_file, at=(5, 5), to=(1, 1)) == 1
    assert run_move_via(pcb_file, at=(40, 40), tolerance=0.1, net="SIG", to=(41, 40)) == 0
    assert pcb_file.read_text() != before


def test_ambiguous_leaves_file_untouched(pcb_file):
    before = pcb_file.read_text()
    run_move_via(pcb_file, at=(40, 40), tolerance=0.1, to=(1, 1))
    assert pcb_file.read_text() == before


def test_dry_run_json(pcb_file, capsys):
    before = pcb_file.read_text()
    assert run_move_via(pcb_file, uuid="v1", to=(22, 12), dry_run=True, output_format="json") == 0
    out = json.loads(capsys.readouterr().out)
    assert out["via"]["old_position"] == [20, 10]
    assert out["via"]["new_position"] == [22, 12]
    assert out["endpoints_dragged"] == 2
    assert out["moved"] is False
    assert pcb_file.read_text() == before


def test_nonzero_origin_round_trip(tmp_path):
    f = tmp_path / "o.kicad_pcb"
    f.write_text(_board(116, 77))
    assert run_move_via(f, at=(20, 10), net="SIG", to=(22, 12)) == 0
    pcb = PCB.load(f)
    assert pcb.board_origin == pytest.approx((116, 77))
    via = next(v for v in pcb.vias if v.uuid == "v1")
    assert via.position == pytest.approx((22, 12))
    assert _seg(pcb, "s1").end == pytest.approx((22, 12))
    # Absolute coordinates address the same via.
    assert run_move_via(f, at=(138, 89), to=(139, 89), absolute=True) == 0
    via = next(v for v in PCB.load(f).vias if v.uuid == "v1")
    assert via.position == pytest.approx((23, 12))


def test_check_refuses_new_violation_and_allows_clean(tmp_path):
    # Foreign-net via parked near the destination so moving v1 onto it clashes.
    extra = '  (via (at 30 30) (size 0.8) (drill 0.4) (layers "F.Cu" "B.Cu") (net 2) (uuid "v4"))\n'
    f = tmp_path / "c.kicad_pcb"
    f.write_text(_board(extra=extra))
    before = f.read_text()
    assert run_move_via(f, uuid="v1", to=(30.3, 30), check=True) == 1
    assert f.read_text() == before
    assert run_move_via(f, uuid="v1", to=(22, 12), check=True) == 0
    assert f.read_text() != before


@pytest.mark.parametrize("via", [BURIED, THROUGH], ids=["buried", "through"])
def test_check_refuses_short_to_through_via(tmp_path, via):
    """A via short is refused whether or not the spans share an endpoint (#12203)."""
    f = tmp_path / "free.kicad_pcb"
    f.write_text(via_pair_board(15, via))
    out = tmp_path / "moved.kicad_pcb"
    args = {"at": (15, 10), "check": True, "manufacturer": "pcbway", "output_path": out}
    assert run_move_via(f, to=(11.1, 10), **args) == 1
    assert not out.exists()
    # Clear of the through via, the same move is written.
    assert run_move_via(f, to=(12, 10), **args) == 0
    assert out.exists()


@pytest.mark.parametrize(
    ("board", "target", "layers"),
    [
        (via_pair_board(15, inner=0.6), 11.15, []),
        (via_pair_board(15, outer=0.6, inner=1.2), 11.15, ["In1.Cu", "In2.Cu"]),
        (via_pair_board(15, hv_options=KEEP_ENDS), 11.1, []),
        (via_pair_board(15, hv_options=KEEP_ENDS, extra=HV_TRACK), 11.1, ["In1.Cu"]),
        (
            via_pair_board(15, hv_options=KEEP_ENDS, extra=WIDE_BACK_PAD),
            11.1,
            ["In1.Cu", "In2.Cu"],
        ),
        (via_pair_board(15, hv_options=KEEP_ENDS, extra=REMOVED_PAD), 11.1, []),
    ],
    ids=[
        "inner-gap-0.25",
        "inner-overlap-0.05",
        "removed-rings",
        "one-connected-ring",
        "rings-held-by-pad-back-land",
        "removed-pad-land",
    ],
)
def test_checked_move_uses_inner_via_diameter(tmp_path, capsys, board, target, layers):
    """The buried via only sees the through via's inner copper (#12203)."""
    source = tmp_path / "free.kicad_pcb"
    source.write_text(board)
    out = tmp_path / "moved.kicad_pcb"
    code = run_move_via(
        source,
        at=(15, 10),
        to=(target, 10),
        check=True,
        manufacturer="pcbway",
        output_path=out,
        output_format="json",
    )
    assert code == (1 if layers else 0)
    check = json.loads(capsys.readouterr().out)["check"]
    if layers:
        assert not out.exists()
        assert sorted((d["rule_id"], d["layer"]) for d in check["details"]) == [
            ("clearance_via_via", layer) for layer in layers
        ]
    else:
        assert check["new_violations"] == 0
        assert PCB.load(out).vias[1].position == pytest.approx((target, 10))


def test_check_refuses_ring_move_onto_tracks_when_a_pad_holds_it(tmp_path, capsys):
    """Moving the HV via itself beside the pad restores its inner rings (#12203)."""
    hv = '(via (at 10 10) (size 1.2) (drill 0.3) (layers "F.Cu" "B.Cu")'
    tracks = "".join(
        f'(segment (start 8 10.6) (end 15 10.6) (width 0.2) (layer "{layer}") (net 2))'
        for layer in ("In1.Cu", "In2.Cu")
    )
    board = via_pair_board(15, hv_options=KEEP_ENDS, extra=WIDE_BACK_PAD + tracks)
    # The SIG via carries the tracks, clear of both HV positions.
    board = board.replace(hv, hv.replace("10 10", "16.5 10")).replace(
        "(at 15 10) (size 1.2)", "(at 15 10.6) (size 0.6)"
    )
    source = tmp_path / "free.kicad_pcb"
    source.write_text(board)
    out = tmp_path / "moved.kicad_pcb"
    args = {"at": (16.5, 10), "to": (10, 10), "check": True, "manufacturer": "pcbway"}
    assert run_move_via(source, output_path=out, output_format="json", **args) == 1
    assert not out.exists()
    details = json.loads(capsys.readouterr().out)["check"]["details"]
    assert sorted((d["rule_id"], d["layer"]) for d in details) == [
        ("clearance_segment_via", "In1.Cu"),
        ("clearance_segment_via", "In2.Cu"),
    ]


def _hole_board(tmp_path, extra="", project=None):
    """4-layer board with one free SIG via ``h1`` at (20, 10) plus ``extra``."""
    f = tmp_path / "h.kicad_pcb"
    f.write_text(
        """(kicad_pcb
  (version 20240108)
  (generator "test")
  (layers (0 "F.Cu" signal) (1 "In1.Cu" signal) (2 "In2.Cu" signal)
    (31 "B.Cu" signal) (44 "Edge.Cuts" user))
  (net 0 "")
  (net 1 "SIG")
  (net 2 "OTHER")
  (gr_rect (start 0 0) (end 50 50) (layer "Edge.Cuts") (stroke (width 0.1) (type default)))
  (via (at 20 10) (size 0.8) (drill 0.4) (layers "F.Cu" "B.Cu") (net 1) (uuid "h1"))
"""
        + extra
        + ")\n"
    )
    if project is not None:
        f.with_suffix(".kicad_pro").write_text(json.dumps(project))
    return f


def _hole_project(**rules):
    return {"board": {"design_settings": {"rules": rules}}}


def _details(capsys):
    out = json.loads(capsys.readouterr().out)
    return {d["rule_id"] for d in out["check"].get("details", [])}


def test_check_preserves_hole_limits_with_unused_rings_removed(tmp_path, capsys):
    """Bare barrels 0.20 mm apart clear the fab floor but breach both drill limits."""
    source = tmp_path / "free.kicad_pcb"
    source.write_text(
        via_pair_board(15, BURIED + " (remove_unused_layers yes)", hv_options=KEEP_ENDS)
    )
    project = _hole_project(min_hole_clearance=0.3, min_hole_to_hole=0.3)
    source.with_suffix(".kicad_pro").write_text(json.dumps(project))
    out = tmp_path / "moved.kicad_pcb"
    assert (
        run_move_via(
            source,
            at=(15, 10),
            to=(10.5, 10),
            check=True,
            manufacturer="pcbway",
            output_path=out,
            output_format="json",
        )
        == 1
    )
    assert _details(capsys) == {"hole_clearance", "hole_to_hole"}
    assert not out.exists()


def test_check_refuses_hole_clearance_to_inner_foreign_trace(tmp_path, capsys):
    # Foreign In2.Cu trace; the via has no connection there.  0.6 mm off the
    # centre the copper clearance is fine (0.15 mm) but the drill edge is
    # 0.35 mm away, short of the 0.5 mm hole_clearance the project declares.
    trace = '(segment (start 10 15) (end 40 15) (width 0.1) (layer "In2.Cu") (net 2) (uuid "t"))'
    f = _hole_board(tmp_path, trace, _hole_project(min_hole_clearance=0.5))
    before = f.read_bytes()
    assert run_move_via(f, uuid="h1", to=(20, 14.4), check=True, output_format="json") == 1
    assert "hole_clearance" in _details(capsys)
    assert f.read_bytes() == before
    # Clear of the drill band: accepted.
    assert run_move_via(f, uuid="h1", to=(20, 13.8), check=True) == 0


def test_check_refuses_hole_to_hole_breach(tmp_path, capsys):
    other = '(via (at 30 30) (size 0.8) (drill 0.4) (layers "F.Cu" "B.Cu") (net 2) (uuid "h2"))'
    f = _hole_board(tmp_path, other, _hole_project(min_hole_to_hole=0.6))
    before = f.read_bytes()
    # 0.95 mm centres: pads clear (0.15 mm) but drill edges are 0.55 mm < 0.6.
    assert run_move_via(f, uuid="h1", to=(30.95, 30), check=True, output_format="json") == 1
    assert "hole_to_hole" in _details(capsys)
    assert f.read_bytes() == before
    assert run_move_via(f, uuid="h1", to=(35, 30), check=True) == 0


def test_check_ignores_preexisting_hole_violation(tmp_path, capsys):
    trace = (
        '(segment (start 10 10.6) (end 40 10.6) (width 0.1) (layer "In2.Cu") (net 2) (uuid "t"))'
    )
    f = _hole_board(tmp_path, trace, _hole_project(min_hole_clearance=0.5))
    # Already 0.35 mm from the trace; sliding along it adds nothing new.
    assert run_move_via(f, uuid="h1", by=(3, 0), check=True, output_format="json") == 0
    out = json.loads(capsys.readouterr().out)
    assert out["check"]["new_violations"] == 0
    assert out["check"]["rules_checked"] == ["clearance", "hole_clearance", "hole_to_hole"]


_PLANE_VIA = "3a94a0a4-58a5-4030-be36-8b784aa61c60"


def _plane_board(tmp_path):
    zone = """
    (zone (net 2) (net_name "OTHER") (layer "In2.Cu")
      (uuid "155d0719-9852-4bbf-ad39-46b6df8a2450") (hatch edge 0.5)
      (connect_pads (clearance 0.4)) (min_thickness 0.25)
      (fill yes (thermal_gap 0.5) (thermal_bridge_width 0.5) (island_removal_mode 1))
      (polygon (pts (xy 4 4) (xy 45 4) (xy 45 45) (xy 4 45))))
    (segment (start 5 21) (end 45 21) (width 0.25) (layer "F.Cu") (net 2)
      (uuid "1fd8b6ec-2cf9-48a3-9ef3-81d850aaeeff"))
    """
    f = _hole_board(tmp_path, zone, _hole_project(min_hole_clearance=0.3))
    f.write_text(f.read_text().replace('"h1"', f'"{_PLANE_VIA}"'))
    f.with_suffix(".kicad_dru").write_text(
        '(version 1)\n(rule "signal to foreign trace" '
        "(condition \"A.Type == 'Via' && B.Type == 'Track'\") "
        "(constraint clearance (min 2mm)))\n"
    )
    return f


@pytest.mark.skipif(shutil.which("kicad-cli") is None, reason="native zone refill requires KiCad")
def test_checked_move_refills_plane_and_publishes_verified_pocket(tmp_path):
    from shapely.geometry import Point

    from kicad_tools.cli.route_link_cmd import _native_refill
    from kicad_tools.validate.rules.clearance import _collect_zone_fills

    f = _plane_board(tmp_path)
    before = _native_refill(f)

    def plane_at(board, xy):
        return any(fill.polygon.covers(Point(xy)) for fill in _collect_zone_fills(board)["In2.Cu"])

    assert plane_at(before, (25, 15)) and not plane_at(before, (20, 10))
    data = f.read_bytes()
    dest = tmp_path / "out.kicad_pcb"
    dest.write_text("retain existing output")
    assert (
        run_move_via(f, uuid=_PLANE_VIA, to=(25, 15), check=True, dry_run=True, output_path=dest)
        == 0
    )
    assert dest.read_text() == "retain existing output"
    # The project requires 2 mm to the foreign front trace at Y=21.
    assert run_move_via(f, uuid=_PLANE_VIA, to=(25, 20), check=True, output_path=dest) == 1
    assert dest.read_text() == "retain existing output"
    assert run_move_via(f, uuid=_PLANE_VIA, to=(25, 15), check=True, output_path=dest) == 0
    after = PCB.load(dest)
    assert plane_at(after, (20, 10)) and not plane_at(after, (25, 15))
    assert f.read_bytes() == data


def test_failed_plane_refill_preserves_input_and_existing_output(tmp_path, monkeypatch):
    f = _plane_board(tmp_path)
    before = f.read_bytes()
    dest = tmp_path / "out.kicad_pcb"
    dest.write_text("earlier output")

    def fail(path):
        raise RuntimeError("injected refill failure")

    monkeypatch.setattr("kicad_tools.cli.route_link_cmd._native_refill", fail)
    assert run_move_via(f, uuid=_PLANE_VIA, to=(25, 15), check=True, output_path=dest) == 1
    assert f.read_bytes() == before and dest.read_text() == "earlier output"
