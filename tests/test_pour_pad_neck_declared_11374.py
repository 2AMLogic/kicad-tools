"""Pour pads narrower than their class get the neck the lattice already gives them (Issue #11374).

Board 04's 2-layer lattice guard regressed to exit 3 with 9/9 signal nets routed and
``kicad-cli`` reporting 5 unconnected items, all GND pour links
(``stuck_nets: {"GND": "pour_discontinuous"}``, 38/43 connections).  Two mechanisms:

1. ``load_pcb_for_routing`` built the router's *inferred* classes with
   ``neck_trace_width=None``.  The lattice engine reads ``None`` as the design-rule
   floor (``pathfinder._neck_width``), but the pour closer (#9424) and the net-class
   audit read ``None`` as "no narrower escape is permitted" -- and since #10627 the
   closer welds at the full class width.  A 0.50 mm ``Power`` stub could not leave the
   0.30 mm LQFP GND pins, so U2.8 / .23 / .35 / .47 stayed open.  The inferred classes
   now declare the neck the engine already uses; a project-authored width keeps the
   designer's own declaration.
2. ``PourLinkCloser._necked_escape`` probed the eight rays from the pad *centre* only.
   C11.2 (1.0 x 1.3 mm land) has no centre exit: the same-net C15.2 crowds every via
   seat on that line beyond the escape reach, and only the line 0.30 mm off centre
   reaches the back-side plane.  Once the centre rays are dead the probe runs from
   origins sampled across the pad's width, nearest the centre first.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

pytest.importorskip("shapely")

from kicad_tools.router.io import load_pcb_for_routing  # noqa: E402
from kicad_tools.router.oracle_completion import (  # noqa: E402
    ClosureAttempt,
    OracleEndpoint,
    OracleLink,
    PourLinkCloser,
)
from kicad_tools.router.rules import DesignRules, NetClassRouting  # noqa: E402
from kicad_tools.schema.pcb import PCB  # noqa: E402
from kicad_tools.validate.rules.netclass_agreement import (  # noqa: E402
    check_netclass_agreement,
)

# -- mechanism 1: the inferred classes declare the neck ------------------------


def _two_pad_board(tmp_path: Path, nets: list[str]) -> Path:
    """A clean 2-layer PCB with one horizontal two-pad net per row (no copper)."""
    decls = "\n  ".join(['(net 0 "")', *(f'(net {i} "{n}")' for i, n in enumerate(nets, 1))])
    rows = []
    for i, (name, y) in enumerate(zip(nets, (10.0, 15.0, 20.0), strict=False), 1):
        for side, x in (("1", 5.0), ("2", 20.0)):
            rows.append(
                f'  (footprint "Test:Pad" (layer "F.Cu") (at {x:g} {y:g})\n'
                f'    (property "Reference" "R{2 * i - (side == "2")}" (at 0 0) (layer "F.SilkS"))\n'
                f'    (pad "{side}" smd rect (at 0 0) (size 1.5 1.5) (layers "F.Cu") '
                f'(net {i} "{name}"))\n'
                "  )"
            )
    pcb = tmp_path / "board.kicad_pcb"
    pcb.write_text(
        '(kicad_pcb (version 20240108) (generator "test")\n'
        '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
        f"  {decls}\n"
        "  (gr_rect (start 0 0) (end 25 25) (stroke (width 0.1) (type default)) (fill none)"
        ' (layer "Edge.Cuts"))\n' + "\n".join(rows) + "\n)\n",
        encoding="utf-8",
    )
    return pcb


def _load(pcb: Path, **rule_kw):
    router, _net_map = load_pcb_for_routing(
        str(pcb),
        rules=DesignRules(grid_resolution=0.1, **rule_kw),
        force_python=True,
        validate_drc=False,
    )
    return router


def _closer(classes) -> PourLinkCloser:
    return PourLinkCloser(
        via_size=0.6, via_drill=0.3, clearance=0.2, trace_width=0.2, net_class_map=classes
    )


class TestInferredClassDeclaresTheEngineNeck:
    def test_power_class_declares_the_design_rule_floor(self, tmp_path):
        router = _load(
            _two_pad_board(tmp_path, ["GND", "SIG"]), trace_width=0.2, min_trace_width=0.2
        )
        gnd = router.net_class_map["GND"]
        assert gnd.trace_width == pytest.approx(0.5)  # the inferred ``Power`` width
        assert gnd.neck_trace_width == pytest.approx(0.2)  # ...and the floor the lattice necks to
        # The value is exactly ``pathfinder._neck_width``'s: ``min_trace_width or trace_width``.
        assert gnd.neck_trace_width == pytest.approx(
            router.rules.min_trace_width or router.rules.trace_width
        )
        # Which is what the pour closer (#9424) needs to retry a stub at the neck.
        assert _closer(router.net_class_map).neck_width("GND") == pytest.approx(0.2)

    def test_class_at_the_floor_declares_nothing(self, tmp_path):
        """``Digital`` (0.20 mm) has nothing to neck down to: its declaration is unchanged."""
        router = _load(
            _two_pad_board(tmp_path, ["GND", "SWDIO"]), trace_width=0.2, min_trace_width=0.2
        )
        assert router.net_class_map["SWDIO"].trace_width == pytest.approx(0.2)
        assert router.net_class_map["SWDIO"].neck_trace_width is None

    def test_floor_falls_back_to_the_board_width_like_the_engine(self, tmp_path):
        """``min_trace_width`` unset: the engine necks to ``trace_width``, and so does the class."""
        router = _load(_two_pad_board(tmp_path, ["GND", "SIG"]), trace_width=0.25)
        assert router.rules.min_trace_width is None
        assert router.net_class_map["GND"].neck_trace_width == pytest.approx(0.25)

    def test_authored_width_keeps_the_designers_declaration(self, tmp_path):
        """A project netclass width is the designer's: no neck is invented for it (#10189)."""
        pcb = _two_pad_board(tmp_path, ["GND", "SIG"])
        default_cls = {
            "name": "Default",
            "clearance": 0.15,
            "track_width": 0.25,
            "via_diameter": 0.6,
            "via_drill": 0.3,
        }
        pcb.with_suffix(".kicad_pro").write_text(
            json.dumps(
                {
                    "board": {"design_settings": {}},
                    "meta": {"version": 1},
                    "net_settings": {
                        "meta": {"version": 3},
                        "classes": [
                            default_cls,
                            {"name": "Heavy", "track_width": 0.8, "clearance": 0.15},
                        ],
                        "net_colors": None,
                        "netclass_assignments": {"GND": "Heavy"},
                        "netclass_patterns": [],
                    },
                }
            ),
            encoding="utf-8",
        )
        router = _load(pcb, trace_width=0.2, min_trace_width=0.2)
        gnd = router.net_class_map["GND"]
        assert gnd.trace_width == pytest.approx(0.8)
        assert gnd.neck_trace_width is None
        assert _closer(router.net_class_map).neck_width("GND") is None


# -- mechanism 2: the off-centre probe -----------------------------------------

#: U1.2 (GND, 0.40 mm tall on 0.65 mm pitch) can only be left along its axis; a
#: 0.50 mm stub cannot leave it at all (the geometry of ``_fine_pitch_board``).
GND = {"name": "Ground plane", "trace_width": 0.5, "neck_trace_width": 0.15, "clearance": 0.2}

#: The back-side SIG track that crowds the pad's centre line: its 0.50 mm via
#: keep-out (0.20 clearance + 0.30 via radius) reaches y = 110.08, so a via on
#: the centre line (y = 110.00) has no seat within the escape reach, while the
#: line 0.10 mm below it (y = 110.10) clears the track by 0.52 mm.
OSC_CROWD_Y = 109.515
OSC_CROWD_W = 0.13


def _crowded_centre_board(tmp_path: Path, *, crowd_width: float = OSC_CROWD_W) -> Path:
    def pad(num: str, net: int, name: str, y: float, w: float = 1.575, h: float = 0.5) -> str:
        return (
            f'    (pad "{num}" smd rect (at 0 {y:g}) (size {w:g} {h:g}) '
            f'(layers "F.Cu") (net {net} "{name}"))\n'
        )

    text = (
        '(kicad_pcb (version 20240108) (generator "pcbnew")\n'
        '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
        '  (net 0 "")\n  (net 1 "GND")\n  (net 2 "V3P3")\n  (net 3 "SIG")\n'
        '  (footprint "Test:FinePitch" (layer "F.Cu") (at 120 110)\n'
        '    (property "Reference" "U1" (at 0 0) (layer "F.SilkS"))\n'
        + pad("1", 2, "V3P3", -0.65)
        + pad("2", 1, "GND", 0.0, h=0.4)
        + pad("3", 3, "SIG", 0.65)
        + pad("4", 3, "SIG", 0.0, w=1.2, h=4.0).replace("(at 0 0)", "(at -1.6 0)")
        + "  )\n"
        # The back-side SIG run U2.1 -> the crowd track, below the pad's centre line.
        '  (footprint "Test:Back" (layer "B.Cu") (at 124.0 109.4)\n'
        '    (property "Reference" "U2" (at 0 0) (layer "B.SilkS"))\n'
        '    (pad "1" smd rect (at 0 0) (size 0.6 0.6) (layers "B.Cu") (net 3 "SIG"))\n'
        "  )\n"
        f"  (segment (start 120.7 {OSC_CROWD_Y:g}) (end 123.7 {OSC_CROWD_Y:g}) "
        f'(width {crowd_width:g}) (layer "B.Cu") (net 3 "SIG"))\n'
        # The GND plane starts at the centre line: only a via below it lands on GND copper.
        '  (zone (net 1) (net_name "GND") (layer "B.Cu")\n'
        "    (polygon (pts (xy 110 110) (xy 130 110) (xy 130 120) (xy 110 120)))\n"
        '    (filled_polygon (layer "B.Cu")\n'
        "      (pts (xy 110 110) (xy 130 110) (xy 130 120) (xy 110 120))))\n"
        '  (gr_rect (start 100 90) (end 140 130) (layer "Edge.Cuts") (width 0.1))\n)\n'
    )
    path = tmp_path / "crowded.kicad_pcb"
    path.write_text(text, encoding="utf-8")
    return path


def _gnd_zone_link() -> OracleLink:
    return OracleLink(
        net="GND",
        a=OracleEndpoint(
            description="Pad 2 [GND] of U1",
            kind="pad",
            net="GND",
            x=120.0,
            y=110.0,
            layer="F.Cu",
            ref="U1",
            pad="2",
        ),
        b=OracleEndpoint(description="Zone [GND]", kind="zone", net="GND", x=120.0, y=110.0),
    )


def _route(tmp_path: Path, **board_kw):
    board = _crowded_centre_board(tmp_path, **board_kw)
    before = board.read_bytes()
    classes = {"GND": NetClassRouting(**GND)}
    closer = PourLinkCloser(
        via_size=0.6,
        via_drill=0.3,
        clearance=0.2,
        trace_width=0.2,
        net_class_map=classes,
    )
    attempt = ClosureAttempt()
    closer._route_links(board, [_gnd_zone_link()], attempt)
    return board, before, closer, attempt, classes


class TestOffCentrePadEscape:
    def test_link_closes_from_an_off_centre_exit_line(self, tmp_path):
        board, _, closer, attempt, classes = _route(tmp_path)
        assert attempt.applied == 1, attempt.notes
        assert any(
            "welded at the class pad-escape neck 0.15 mm by the link router" in n
            for n in attempt.notes
        ), attempt.notes

        saved = PCB.load(str(board))
        # The fixture's own back-side SIG run is the only other copper on the board.
        gnd_segments = [s for s in saved.segments if saved.nets[s.net_number].name == "GND"]
        (segment,) = gnd_segments
        (via,) = saved.vias
        ox, oy = saved.board_origin  # the loader reports board-relative coordinates
        assert segment.width == pytest.approx(0.15)
        # One straight leg along an off-centre exit line of the 0.40 mm tall pad ...
        assert segment.start[0] + ox == pytest.approx(120.0)  # ... from the pad's own column
        assert segment.start[1] + oy == pytest.approx(110.1)
        assert segment.end[1] == pytest.approx(segment.start[1])
        assert segment.end[0] + ox > 120.7875  # ... past the pad's right edge
        assert abs(110.1 - 110.0) >= 0.05, "the stub left along a line off the pad centre"
        # ... to a via seated on the back-side plane, clear of the crowd track.
        assert (via.position[0], via.position[1]) == pytest.approx(segment.end)
        assert via.position[1] + oy - (OSC_CROWD_Y + OSC_CROWD_W / 2) >= 0.5
        assert check_netclass_agreement(board, saved, classes).violations == []

    def test_control_a_crowded_off_centre_line_leaves_the_link_open(self, tmp_path):
        """Not vacuous: widen the crowd track so its via keep-out covers the off-centre
        line too, and the centre-only geometry has no exit left."""
        board, before, _, attempt, _ = _route(tmp_path, crowd_width=0.5)
        assert attempt.applied == 0
        assert any("no clearance-legal route" in n for n in attempt.notes), attempt.notes
        assert board.read_bytes() == before  # no undersized copper
