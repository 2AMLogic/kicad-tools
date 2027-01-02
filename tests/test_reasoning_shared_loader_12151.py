"""``kct reason`` reads and edits boards through the shared ``PCB`` model (issue #12151).

``PCBState`` used to carry its own PCB parser, which called ``int()`` on pad
nets that KiCad 10 writes by name and so could not open 26 of the 47 boards
under ``boards/``.  Saving had the matching fault: on a board with no net
table the interpreter resolved every net to 0, so a routed track lost its net
and deleting a net's routing removed nothing.
"""

from __future__ import annotations

import re
from io import StringIO
from itertools import combinations
from pathlib import Path
from types import SimpleNamespace

import pytest

from kicad_tools.cli.reason_cmd import main as reason_main
from kicad_tools.core.geometry import point_to_segment_distance
from kicad_tools.reasoning.commands import (
    AddViaCommand,
    DefineZoneCommand,
    DeleteTraceCommand,
    RouteNetCommand,
)
from kicad_tools.reasoning.interpreter import CommandInterpreter
from kicad_tools.reasoning.state import PCBState
from kicad_tools.schema.pcb import PCB

REPO_ROOT = Path(__file__).resolve().parent.parent

NET_TABLE = """  (net 0 "")
  (net 1 "GND")
  (net 2 "SIG")
  (net 3 "VCC")
"""

# Keep the outline unfilled so native DRC sees only its perimeter.
OUTLINE = """  (gr_rect (start 100 100) (end 130 120)
    (stroke (width 0.05) (type default)) (fill none) (layer "Edge.Cuts"))
"""

ZONE = """  (zone (net "GND") (layer "B.Cu") (uuid "z-gnd") (hatch edge 0.5)
    (polygon (pts (xy 101 101) (xy 129 101) (xy 129 119) (xy 101 119))))
"""

# SIG is routed between two extra pads so the boards carry copper to read and
# delete; R1.2 to R2.1 on SIG is left for the router.
COPPER = """  (segment (start 104 116) (end 126 116) (width 0.25) (layer "F.Cu") (net {sig}) (uuid "s-sig"))
  (segment (start 104 104) (end 126 104) (width 0.25) (layer "F.Cu") (net {gnd}) (uuid "s-gnd"))
  (via (at 115 116) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net {sig}) (uuid "v-sig"))
"""


def _board(*, net_table: bool, by_name: bool, outline: str = OUTLINE, copper: bool = True) -> str:
    """A two-resistor board: R1.2 and R2.1 share SIG, the other pads differ."""

    def net(number: int, name: str) -> str:
        return f'"{name}"' if by_name else f'{number} "{name}"'

    def copper_net(number: int, name: str) -> str:
        return f'"{name}"' if by_name else str(number)

    return f"""(kicad_pcb
  (version 20250901)
  (generator "test")
  (layers
    (0 "F.Cu" signal)
    (2 "B.Cu" signal)
    (25 "Edge.Cuts" user)
  )
{NET_TABLE if net_table else ""}{outline}  (footprint "Resistor_SMD:R_0603"
    (layer "F.Cu")
    (uuid "fp-r1")
    (at 108 110)
    (property "Reference" "R1" (at 0 -1.5) (layer "F.SilkS"))
    (property "Value" "10k" (at 0 1.5) (layer "F.Fab"))
    (pad "1" smd rect (at -0.8 0) (size 0.9 0.8) (layers "F.Cu") (net {net(1, "GND")}))
    (pad "2" smd rect (at 0.8 0) (size 0.9 0.8) (layers "F.Cu") (net {net(2, "SIG")}))
  )
  (footprint "Resistor_SMD:R_0603"
    (layer "F.Cu")
    (uuid "fp-r2")
    (at 122 110)
    (property "Reference" "R2" (at 0 -1.5) (layer "F.SilkS"))
    (property "Value" "4k7" (at 0 1.5) (layer "F.Fab"))
    (pad "1" smd rect (at -0.8 0) (size 0.9 0.8) (layers "F.Cu") (net {net(2, "SIG")}))
    (pad "2" smd rect (at 0.8 0) (size 0.9 0.8) (layers "F.Cu") (net {net(3, "VCC")}))
  )
{COPPER.format(sig=copper_net(2, "SIG"), gnd=copper_net(1, "GND")) if copper else ""})
"""


def _write(tmp_path: Path, text: str, name: str = "board") -> Path:
    path = tmp_path / f"{name}.kicad_pcb"
    path.write_text(text, encoding="utf-8")
    return path


# The three ways a board can refer to its nets: numbers and a net table
# (KiCad 9 and earlier), names beside a net table, and names with no table at
# all (what ``kicad-cli pcb drc --save-board`` leaves behind).
DIALECTS = {
    "numbered": {"net_table": True, "by_name": False},
    "named-with-table": {"net_table": True, "by_name": True},
    "named-no-table": {"net_table": False, "by_name": True},
}


@pytest.fixture(params=sorted(DIALECTS))
def dialect(request) -> str:
    return request.param


@pytest.fixture
def board(tmp_path: Path, dialect: str) -> Path:
    return _write(tmp_path, _board(**DIALECTS[dialect]))


@pytest.fixture
def unrouted_board(tmp_path: Path, dialect: str) -> Path:
    return _write(tmp_path, _board(**DIALECTS[dialect], copper=False), "unrouted")


class TestReading:
    def test_nets_pads_and_copper_load_in_every_dialect(self, board: Path):
        state = PCBState.from_pcb(board)

        assert {"GND", "SIG", "VCC"} <= set(state.nets)
        assert state.nets["SIG"].pads == [("R1", "2"), ("R2", "1")]
        assert state.get_pad("R1", "1").net == "GND"
        assert state.get_pad("R2", "2").net == "VCC"
        assert [t.net for t in state.traces] == ["SIG", "GND"]
        assert [v.net for v in state.vias] == ["SIG"]
        assert len(state.nets["SIG"].traces) == 1
        assert len(state.nets["SIG"].vias) == 1

    def test_each_net_has_its_own_nonzero_id(self, board: Path):
        """The router tells nets apart by id, so names alone are not enough."""
        state = PCBState.from_pcb(board)

        ids = {name: state.nets[name].net_id for name in ("GND", "SIG", "VCC")}
        assert 0 not in ids.values()
        assert len(set(ids.values())) == 3
        assert state.get_pad("R1", "2").net_id == ids["SIG"]
        assert state.get_pad("R2", "1").net_id == ids["SIG"]
        assert state.traces[0].net_id == ids["SIG"]
        assert state.vias[0].net_id == ids["SIG"]

    def test_net_priorities_are_kept(self, board: Path):
        nets = PCBState.from_pcb(board).nets

        assert nets["GND"].is_ground and nets["GND"].priority == 1
        assert nets["VCC"].is_power and nets["VCC"].priority == 2
        assert nets["SIG"].priority == 10

    def test_positions_are_sheet_coordinates(self, board: Path):
        """``PCB`` is relative to the outline corner at (100, 100); the state is not."""
        state = PCBState.from_pcb(board)

        assert PCB.load(board).board_origin == (100.0, 100.0)
        assert state.components["R1"].position == (108.0, 110.0)
        assert state.get_pad("R1", "2").position == pytest.approx((108.8, 110.0))
        assert state.get_pad("R2", "1").position == pytest.approx((121.2, 110.0))
        assert (state.traces[0].start, state.traces[0].end) == ((104.0, 116.0), (126.0, 116.0))
        assert state.vias[0].position == (115.0, 116.0)
        assert min(state.outline.points) == (100.0, 100.0)
        assert (state.outline.center_x, state.outline.center_y) == (115.0, 110.0)

    def test_pad_angle_is_already_in_board_coordinates(self, tmp_path: Path):
        text = _board(net_table=False, by_name=True, copper=False)
        text = text.replace("(at 108 110)", "(at 108 110 90)")
        text = text.replace("(at 0.8 0)", "(at 0.8 0 37)", 1)

        pad = PCBState.from_pcb(_write(tmp_path, text)).get_pad("R1", "2")
        assert pad.position == pytest.approx((108.0, 109.2))
        assert pad.rotation == 37

    def test_component_values_are_read_from_properties(self, board: Path):
        state = PCBState.from_pcb(board)

        assert state.components["R1"].value == "10k"
        assert state.components["R2"].value == "4k7"

    def test_pad_net_missing_from_the_net_table_is_still_a_net(self, tmp_path: Path):
        # Only the pad line ends "))"; the net table keeps its three entries.
        text = _board(net_table=True, by_name=False).replace('(net 3 "VCC"))', '(net 7 "AUX"))')
        assert text.count('(net 7 "AUX")') == 1

        state = PCBState.from_pcb(_write(tmp_path, text))

        assert state.get_pad("R2", "2").net == "AUX"
        assert state.nets["AUX"].net_id == 7
        assert state.nets["AUX"].pads == [("R2", "2")]

    def test_zone_bounds_are_sheet_coordinates(self, tmp_path: Path):
        zone = """  (zone (net "GND") (layer "B.Cu") (uuid "z1") (priority 2)
    (polygon (pts (xy 102 102) (xy 128 102) (xy 128 118) (xy 102 118))))
"""
        text = _board(net_table=False, by_name=True).rstrip().removesuffix(")") + zone + ")\n"
        state = PCBState.from_pcb(_write(tmp_path, text))

        (zone_state,) = state.zones
        assert zone_state.net == "GND"
        assert zone_state.net_id == state.nets["GND"].net_id
        assert zone_state.layer == "B.Cu"
        assert zone_state.priority == 2
        assert zone_state.bounds == (102.0, 102.0, 128.0, 118.0)

    @pytest.mark.parametrize(
        "pcb",
        [
            # Names beside a net table; the board the issue reproduces on.
            "boards/01-voltage-divider/output/voltage_divider_routed.kicad_pcb",
            # Names and no net table.
            "boards/05-bldc-motor-controller/output/bldc_controller_routed.kicad_pcb",
        ],
    )
    def test_example_boards_that_used_to_crash_load(self, pcb: str):
        state = PCBState.from_pcb(REPO_ROOT / pcb)

        assert state.components
        assert state.traces
        assert all(trace.net for trace in state.traces)
        assert all(state.nets[trace.net].net_id != 0 for trace in state.traces)

    def test_analyze_runs_on_a_name_only_board(self, capsys):
        pcb = REPO_ROOT / "boards/01-voltage-divider/output/voltage_divider_routed.kicad_pcb"

        assert reason_main([str(pcb), "--analyze", "--no-drc"]) == 0
        assert "# PCB Analysis" in capsys.readouterr().out


class TestOutline:
    def test_round_board_is_as_wide_as_its_diameter(self, tmp_path: Path):
        circle = '  (gr_circle (center 115 110) (end 135 110) (layer "Edge.Cuts"))\n'
        state = PCBState.from_pcb(
            _write(tmp_path, _board(net_table=False, by_name=True, outline=circle))
        )

        assert (state.outline.width, state.outline.height) == (40.0, 40.0)
        assert min(state.outline.points) == (95.0, 90.0)
        assert state.components["R1"].position == (108.0, 110.0)

    def test_no_outline_estimates_component_bounds_plus_5mm(self, tmp_path: Path):
        state = PCBState.from_pcb(
            _write(tmp_path, _board(net_table=True, by_name=False, outline="", copper=False))
        )

        # Pads span x 107.2..122.8 at y 110.
        xs = [x for x, _ in state.outline.points]
        ys = [y for _, y in state.outline.points]
        assert (min(xs), max(xs)) == pytest.approx((102.2, 127.8))
        assert (min(ys), max(ys)) == pytest.approx((105.0, 115.0))

    def test_unreadable_edge_cuts_shape_does_not_stop_the_load(self, tmp_path: Path):
        """The shared outline reader raises on this polygon; loading a board must not."""
        broken = '  (gr_poly (pts (xy 100 100) (xy 130 100)) (layer "Edge.Cuts"))\n'
        path = _write(tmp_path, _board(net_table=True, by_name=False, outline=broken, copper=False))
        assert PCB.load(path).outline_error

        state = PCBState.from_pcb(path)

        assert set(state.components) == {"R1", "R2"}
        assert state.components["R1"].position == (108.0, 110.0)
        assert state.outline.width == pytest.approx(25.6)
        assert state.outline.height == pytest.approx(10.0)


def _added(saved: Path, original: Path) -> tuple[list, list]:
    """The segments and vias ``saved`` holds beyond ``original``, by uuid."""
    before, after = PCB.load(original), PCB.load(saved)
    old_segments = {seg.uuid for seg in before.segments}
    old_vias = {via.uuid for via in before.vias}
    return (
        [seg for seg in after.segments if seg.uuid not in old_segments],
        [via for via in after.vias if via.uuid not in old_vias],
    )


class TestSaving:
    @pytest.mark.parametrize(
        "finish", ["save\nquit\nn\n", "quit\ny\n"], ids=["save", "save-on-quit"]
    )
    def test_interactive_last_route_can_be_saved(
        self, unrouted_board: Path, tmp_path: Path, monkeypatch, finish: str
    ):
        """Completing the last net must leave both save paths available."""
        report = tmp_path / "drc.json"
        report.write_text(
            '{"violations": [], "unconnected_items": [{"type": "unconnected_items"}]}'
        )
        out = tmp_path / "interactive.kicad_pcb"
        monkeypatch.setattr("sys.stdin", StringIO('{"type":"route_net","net":"SIG"}\n' + finish))

        args = [str(unrouted_board), "--interactive", "--drc", str(report), "-o", str(out)]
        assert reason_main(args) == 0
        assert out.is_file()
        assert PCBState.from_pcb(out).nets["SIG"].traces

    def test_interactive_dry_run_never_saves(
        self, unrouted_board: Path, tmp_path: Path, monkeypatch
    ):
        out = tmp_path / "dry.kicad_pcb"
        monkeypatch.setattr("sys.stdin", StringIO('{"type":"route_net","net":"SIG"}\nsave\nquit\n'))
        args = [str(unrouted_board), "--interactive", "--no-drc", "--dry-run", "-o", str(out)]
        assert reason_main(args) == 0
        assert not out.exists()

    def test_auto_route_saves_a_track_that_keeps_its_net(
        self, unrouted_board: Path, tmp_path: Path
    ):
        """The track is still on SIG after the saved file is loaded again."""
        out = tmp_path / "routed.kicad_pcb"
        assert [net.name for net in PCBState.from_pcb(unrouted_board).unrouted_nets] == ["SIG"]

        assert reason_main([str(unrouted_board), "--auto-route", "--no-drc", "-o", str(out)]) == 0

        segments, _ = _added(out, unrouted_board)
        assert segments, "auto-route reported success but saved no track"
        assert {seg.net_name for seg in segments} == {"SIG"}
        reloaded = PCBState.from_pcb(out)
        assert reloaded.unrouted_nets == []
        assert len(reloaded.nets["SIG"].traces) == len(segments)
        assert {t.net_id for t in reloaded.traces} == {reloaded.nets["SIG"].net_id}

    def test_saved_track_joins_the_pads_in_sheet_coordinates(self, board: Path, tmp_path: Path):
        """A track written relative to the outline corner would miss both pads."""
        out = tmp_path / "routed.kicad_pcb"
        interp = CommandInterpreter(str(board))

        assert interp.execute(RouteNetCommand(net="SIG")).success
        interp.save(str(out))

        reloaded = PCBState.from_pcb(out)
        added = [t for t in reloaded.traces if t.uuid not in {"s-sig", "s-gnd"}]
        ends = {end for t in added for end in (t.start, t.end)}
        for pad in (reloaded.get_pad("R1", "2"), reloaded.get_pad("R2", "1")):
            assert any(end == pytest.approx(pad.position) for end in ends), pad.name

    def test_saved_track_refers_to_its_net_as_the_board_does(
        self, board: Path, dialect: str, tmp_path: Path
    ):
        out = tmp_path / "routed.kicad_pcb"
        interp = CommandInterpreter(str(board))
        interp.execute(RouteNetCommand(net="SIG"))
        interp.save(str(out))

        text = out.read_text()
        assert "(net 0)" not in text
        if dialect == "numbered":
            assert '(net "SIG")' not in text
            assert text.count("(net 2)") > _board(**DIALECTS[dialect]).count("(net 2)")
        else:
            assert text.count('(net "SIG")') > _board(**DIALECTS[dialect]).count('(net "SIG")')

    def test_via_keeps_its_net(self, board: Path, tmp_path: Path):
        out = tmp_path / "via.kicad_pcb"
        interp = CommandInterpreter(str(board))

        result = interp.execute(AddViaCommand(net="VCC", position=(125.0, 112.0)))
        interp.save(str(out))

        assert result.success
        _, (via,) = _added(out, board)
        assert via.net_name == "VCC"
        (via_state,) = [v for v in PCBState.from_pcb(out).vias if v.net == "VCC"]
        assert via_state.position == pytest.approx((125.0, 112.0))

    def test_via_for_a_net_the_board_does_not_have_is_refused(self, board: Path, tmp_path: Path):
        out = tmp_path / "via.kicad_pcb"
        interp = CommandInterpreter(str(board))

        result = interp.execute(AddViaCommand(net="NO_SUCH_NET", position=(125.0, 112.0)))
        interp.save(str(out))

        assert not result.success
        assert "not found" in result.message
        assert _added(out, board) == ([], [])

    def test_zone_is_refused_rather_than_saved_on_no_net(self, tmp_path: Path):
        """Zones still go through the editor, which cannot name a net with no net table."""
        board = _write(tmp_path, _board(net_table=False, by_name=True))
        out = tmp_path / "zone.kicad_pcb"
        interp = CommandInterpreter(str(board))

        result = interp.execute(
            DefineZoneCommand(net="GND", layer="B.Cu", bounds=(102.0, 102.0, 128.0, 118.0))
        )
        interp.save(str(out))

        assert not result.success
        assert "Net 'GND' not found" in result.message
        assert PCB.load(out).zones == []

    def test_deleting_a_nets_routing_removes_only_that_net(self, board: Path, tmp_path: Path):
        out = tmp_path / "deleted.kicad_pcb"
        interp = CommandInterpreter(str(board))

        result = interp.execute(DeleteTraceCommand(net="SIG", delete_all_routing=True))
        interp.save(str(out))

        assert result.success
        assert "Deleted 2 traces/vias" in result.message
        reloaded = PCB.load(out)
        assert [seg.net_name for seg in reloaded.segments] == ["GND"]
        assert reloaded.vias == []

    def test_deleting_near_a_point_respects_the_net(self, board: Path, tmp_path: Path):
        """The point is in sheet coordinates and sits on the GND track."""
        out = tmp_path / "deleted.kicad_pcb"
        interp = CommandInterpreter(str(board))

        wrong_net = interp.execute(DeleteTraceCommand(net="SIG", near=(115.0, 104.2), radius=1.0))
        right_net = interp.execute(DeleteTraceCommand(net="GND", near=(115.0, 104.2), radius=1.0))
        interp.save(str(out))

        assert not wrong_net.success
        assert right_net.success
        assert [seg.net_name for seg in PCB.load(out).segments] == ["SIG"]

    def test_interpreter_needs_the_board_file(self, tmp_path: Path):
        with pytest.raises(FileNotFoundError):
            CommandInterpreter(str(tmp_path / "missing.kicad_pcb"))


# What is left when a net table survives but does not list every net in use.
PARTIAL_TABLE = """  (net 0 "")
  (net 1 "GND")
"""


def _partial_table_board(*, copper: bool = True) -> str:
    text = _board(net_table=True, by_name=True, copper=copper)
    assert NET_TABLE in text
    return text.replace(NET_TABLE, PARTIAL_TABLE)


class TestPartialNetTable:
    """Names the table omits used to share number 0, so the router saw one net."""

    def test_every_net_has_its_own_number(self, tmp_path: Path):
        path = _write(tmp_path, _partial_table_board())
        pcb, state = PCB.load(path), PCBState.from_pcb(path)

        assert pcb.nets[1].name == "GND"
        ids = {name: state.nets[name].net_id for name in ("GND", "SIG", "VCC")}
        assert ids["GND"] == 1
        assert 0 not in ids.values()
        assert len(set(ids.values())) == 3
        items = [p for c in state.components.values() for p in c.pads]
        for item in [*items, *state.traces, *state.vias]:
            assert item.net_id == ids[item.net]
        # The numbers are for this process only; the file keeps its two entries.
        out = tmp_path / "saved.kicad_pcb"
        pcb.save(out)
        assert re.findall(r'\(net \d+ "(\w*)"\)', out.read_text()) == ["", "GND"]

    def test_new_numbers_avoid_those_already_in_use(self, tmp_path: Path):
        """AUX is undeclared but numbered 2, the first number a new net would take."""
        text = _partial_table_board().replace('(net "VCC"))', '(net 2 "AUX"))')
        state = PCBState.from_pcb(_write(tmp_path, text))

        assert state.nets["AUX"].net_id == state.get_pad("R2", "2").net_id == 2
        assert state.nets["SIG"].net_id not in {0, 1, 2}

    @pytest.mark.parametrize("table", ["full", "partial", "none"])
    @pytest.mark.parametrize(
        "geometry, center_y, width, height",
        [
            ("(at -7 0) (size 0.9 0.8)", 110, 0.9, 0.8),
            # The centre is off the route. Only the rotated end obstructs SIG.
            ("(at -7 1.5 90) (size 4 0.8)", 111.5, 0.8, 4.0),
        ],
    )
    def test_route_avoids_a_pad_of_another_net(
        self,
        tmp_path: Path,
        table: str,
        geometry: str,
        center_y: float,
        width: float,
        height: float,
    ):
        """R2.2 (VCC) crosses the straight line between the two SIG pads."""
        text = (
            _partial_table_board(copper=False)
            if table == "partial"
            else _board(net_table=table == "full", by_name=True, copper=False)
        )
        original = '(at 0.8 0) (size 0.9 0.8) (layers "F.Cu") (net "VCC")'
        board = _write(tmp_path, text.replace(original, f'{geometry} (layers "F.Cu") (net "VCC")'))
        out = tmp_path / "routed.kicad_pcb"

        assert reason_main([str(board), "--auto-route", "--no-drc", "-o", str(out)]) == 0

        routed = PCBState.from_pcb(out)
        vcc = routed.get_pad("R2", "2")
        assert vcc.position == pytest.approx((115.0, center_y))
        assert routed.nets["SIG"].traces
        for trace in routed.nets["SIG"].traces:
            if trace.layer != "F.Cu":
                continue
            # Sampled every 0.05 mm or closer against the pad's copper.
            steps = max(1, int(trace.length / 0.05) + 1)
            for i in range(steps + 1):
                x = trace.x1 + (trace.x2 - trace.x1) * i / steps
                y = trace.y1 + (trace.y2 - trace.y1) * i / steps
                dx = max(abs(x - vcc.x) - width / 2, 0.0)
                dy = max(abs(y - vcc.y) - height / 2, 0.0)
                assert (dx * dx + dy * dy) ** 0.5 > trace.width / 2, (x, y)

    def test_route_is_refused_when_two_nets_share_a_number(self, tmp_path: Path):
        """The file itself gives VCC's pad SIG's number, so no router could tell them apart."""
        text = _board(net_table=True, by_name=False).replace('(net 3 "VCC"))', '(net 2 "VCC"))')
        interp = CommandInterpreter(str(_write(tmp_path, text)))
        before = len(interp.pcb.segments)

        result = interp.execute(RouteNetCommand(net="SIG"))

        assert not result.success
        assert "same net number as VCC" in result.message
        assert len(interp.pcb.segments) == before


@pytest.mark.parametrize("refs", [("",), ("", ""), ("P?", "P?")])
def test_route_preserves_obstacles_without_unique_references(tmp_path: Path, refs: tuple[str, ...]):
    """The first VCC pad blocks SIG even when another footprint has the same label."""
    text = _board(net_table=True, by_name=False, copper=False).rstrip().removesuffix(")")
    for i, ref in enumerate(refs):
        text += f"""  (footprint "Test:Pad" (layer "F.Cu") (at 115 {110 + 6 * i})
    (property "Reference" "{ref}" (at 0 0) (layer "F.SilkS"))
    (pad "1" smd circle (at 0 0) (size 1 1) (layers "F.Cu") (net 3 "VCC")))
"""
    interpreter = CommandInterpreter(str(_write(tmp_path, text + ")\n")))
    assert interpreter.execute(RouteNetCommand(net="SIG")).success
    saved = tmp_path / "routed.kicad_pcb"
    interpreter.save(str(saved))

    state = PCBState.from_pcb(saved)
    assert state.nets["SIG"].traces
    for trace in state.nets["SIG"].traces:
        if trace.layer == "F.Cu":
            distance = point_to_segment_distance(115, 110, *trace.start, *trace.end)
            assert distance > 0.5 + trace.width / 2
    pads = [state.get_pad(*key) for key in state.nets["VCC"].pads]
    assert len(pads) == 1 + len(refs)
    assert len({pad.position for pad in pads}) == len(pads)
    assert [fp.reference for fp in PCB.load(saved).footprints[2:]] == list(refs)


class TestExplicitZero:
    """A pad, track or via numbered 0 is on no net, whatever name follows (as in KiCad)."""

    @pytest.mark.parametrize("table", ["", '  (net 0 "")\n  (net 1 "GND")\n', NET_TABLE])
    def test_named_pad_numbered_zero_stays_unassigned(self, tmp_path: Path, table: str):
        text = _board(net_table=False, by_name=True, copper=False).replace(
            '(net "SIG"))', '(net 0 "SIG"))', 1
        )
        path = _write(tmp_path, text.replace(OUTLINE, table + OUTLINE))

        pcb = PCB.load(path)
        r1, r2 = (pcb.get_footprint(ref) for ref in ("R1", "R2"))
        assert r1.pads[1].net_number == 0
        assert r2.pads[0].net_number == pcb.get_net_by_name("SIG").number != 0

        state = PCBState.from_pcb(path)
        assert state.get_pad("R1", "2").net == ""
        assert state.nets["SIG"].pads == [("R2", "1")]

    def test_zone_numbered_zero_is_still_resolved_by_name(self, tmp_path: Path):
        """KiCad connects ``(net 0) (net_name "GND")`` to GND."""
        zone = ZONE.replace('(net "GND")', '(net 0) (net_name "GND")')
        text = _board(net_table=True, by_name=False).rstrip().removesuffix(")") + zone + ")\n"

        (loaded,) = PCB.load(_write(tmp_path, text)).zones
        assert (loaded.net_number, loaded.net_name) == (1, "GND")


def _crossing_board(**dialect: bool) -> str:
    """GND and SIG, whose straight routes on F.Cu cross at (115, 110)."""

    def net(number: int, name: str) -> str:
        return f'"{name}"' if dialect["by_name"] else f'{number} "{name}"'

    head = _board(**dialect, copper=False).split('  (footprint "')[0]
    pads = [(115, 104, 1, "GND"), (115, 116, 1, "GND"), (108, 110, 2, "SIG"), (122, 110, 2, "SIG")]
    return (
        head
        + "".join(
            f"""  (footprint "Test:Pad" (layer "F.Cu") (uuid "fp-{i}") (at {x} {y})
    (property "Reference" "P{i}" (at 0 -1.5) (layer "F.SilkS"))
    (pad "1" smd circle (at 0 0) (size 1 1) (layers "F.Cu") (net {net(number, name)})))
"""
            for i, (x, y, number, name) in enumerate(pads, 1)
        )
        + ")\n"
    )


def _crossings(pcb: PCB) -> list[tuple]:
    """Tracks of different nets that cross or touch on one layer."""

    def side(a, b, c) -> float:
        return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])

    return [
        (s, t)
        for s, t in combinations(pcb.segments, 2)
        if s.net_name != t.net_name
        and s.layer == t.layer
        and side(s.start, s.end, t.start) * side(s.start, s.end, t.end) <= 0
        and side(t.start, t.end, s.start) * side(t.start, t.end, s.end) <= 0
    ]


class TestLiveCopper:
    """Each command sees the copper earlier commands added or removed."""

    @pytest.fixture
    def crossing_board(self, tmp_path: Path, dialect: str) -> Path:
        return _write(tmp_path, _crossing_board(**DIALECTS[dialect]))

    def test_nets_auto_routed_in_one_run_do_not_cross(
        self, crossing_board: Path, tmp_path: Path, capsys
    ):
        saved = tmp_path / "routed.kicad_pcb"
        assert (
            reason_main([str(crossing_board), "--auto-route", "--no-drc", "-o", str(saved)]) == 0
        ), capsys.readouterr()

        pcb = PCB.load(saved)
        assert {seg.net_name for seg in pcb.segments} == {"GND", "SIG"}
        assert pcb.vias, "one of the two has to change layers"
        assert _crossings(pcb) == []

    def test_state_follows_each_command(self, crossing_board: Path):
        interpreter = CommandInterpreter(str(crossing_board))
        state = interpreter.state
        assert {net.name for net in state.unrouted_nets} == {"GND", "SIG"}

        assert interpreter.execute(RouteNetCommand(net="GND")).success
        assert {net.name for net in state.unrouted_nets} == {"SIG"}
        assert {trace.net for trace in state.traces} == {"GND"}

        assert interpreter.execute(AddViaCommand(net="SIG", position=(112, 112))).success
        assert [(via.net, via.position) for via in state.vias] == [("SIG", (112, 112))]

        delete = DeleteTraceCommand(net="GND", delete_all_routing=True)
        assert interpreter.execute(delete).success
        assert state.traces == []
        assert {net.name for net in state.unrouted_nets} == {"GND", "SIG"}

        # With GND gone the straight route is free again.
        result = interpreter.execute(RouteNetCommand(net="SIG"))
        assert result.success and result.vias_added == 0
        assert result.trace_length == pytest.approx(14.0, abs=0.3)

    def test_route_avoids_a_via_of_another_net(self, crossing_board: Path):
        interpreter = CommandInterpreter(str(crossing_board))
        assert interpreter.execute(AddViaCommand(net="GND", position=(112, 110))).success
        assert interpreter.execute(RouteNetCommand(net="SIG")).success

        x, y = interpreter._to_board(112, 110)
        for seg in interpreter.pcb.segments:
            # Via radius 0.3, half the track and the 0.1 mm the grid can round by.
            assert not interpreter._point_near_segment(
                x, y, *seg.start, *seg.end, 0.3 + seg.width / 2 + 0.1
            )


class TestNetNamedOnlyByAZone:
    """No pad or track names GND and no table declares it, so a number would be lost."""

    @pytest.mark.parametrize("table", ["", '  (net 0 "")\n  (net 1 "SIG")\n'])
    @pytest.mark.parametrize("net_ref", ['(net "GND")', '(net 0) (net_name "GND")'])
    def test_added_via_keeps_its_net_and_can_be_deleted(
        self, tmp_path: Path, table: str, net_ref: str
    ):
        head = _board(net_table=False, by_name=True).split('  (footprint "')[0]
        zone_text = ZONE.replace('(net "GND")', net_ref)
        zone_board = _write(tmp_path, head + table + zone_text + ")\n")
        interpreter = CommandInterpreter(str(zone_board))
        assert interpreter.state.nets["GND"].net_id != 0
        assert interpreter.execute(AddViaCommand(net="GND", position=(113, 112))).success
        saved = tmp_path / "saved.kicad_pcb"
        interpreter.save(str(saved))

        pcb = PCB.load(saved)
        (via,), (zone,) = pcb.vias, pcb.zones
        assert via.net_name_only
        assert via.net_name == zone.net_name == "GND"
        assert via.net_number == zone.net_number != 0

        again = CommandInterpreter(str(saved))
        assert again.execute(DeleteTraceCommand(net="GND", delete_all_routing=True)).success
        again.save(str(saved))
        assert PCB.load(saved).vias == []
        assert len(PCB.load(saved).zones) == 1

    def test_a_named_pour_leaves_a_numbered_board_numbered(self, tmp_path: Path):
        text = _board(net_table=True, by_name=False).rstrip().removesuffix(")") + ZONE + ")\n"
        pcb = PCB.load(_write(tmp_path, text))

        via = pcb.add_via(13, 12, net="GND")
        assert "(net 1)" in via.to_sexp().to_string()


class TestExactRemoval:
    """Removal takes the selected items, not whatever shares their geometry."""

    # GND copper with no uuid, exactly on top of the SIG pair (which has uuids).
    OVERLAP = """  (segment (start 104 116) (end 126 116) (width 0.25) (layer "F.Cu") (net {gnd}){gnd_id_s})
  (via (at 115 116) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net {gnd}){gnd_id_v})
"""

    def _overlap(self, dialect: str, *, sig_ids: bool = True, gnd_ids: bool = False) -> str:
        text = _board(**DIALECTS[dialect])
        text = text.replace(
            text[text.index("  (segment (start 104 104)") :].split("\n")[0] + "\n", ""
        )
        if not sig_ids:
            text = text.replace(' (uuid "s-sig")', "").replace(' (uuid "v-sig")', "")
        overlap = self.OVERLAP.format(
            gnd='"GND"' if DIALECTS[dialect]["by_name"] else "1",
            gnd_id_s=' (uuid "s-sig")' if gnd_ids else "",
            gnd_id_v=' (uuid "v-sig")' if gnd_ids else "",
        )
        return text.rstrip().removesuffix(")") + overlap + ")\n"

    @pytest.mark.parametrize(
        "ids",
        [
            pytest.param({}, id="other-has-uuid"),
            pytest.param({"sig_ids": False}, id="neither-has-uuid"),
            pytest.param({"gnd_ids": True}, id="same-uuid"),
        ],
    )
    @pytest.mark.parametrize("net, other", [("GND", "SIG"), ("SIG", "GND")])
    def test_deleting_a_net_leaves_coincident_copper_of_another(
        self, tmp_path: Path, dialect: str, ids: dict, net: str, other: str
    ):
        out = tmp_path / "deleted.kicad_pcb"
        interp = CommandInterpreter(str(_write(tmp_path, self._overlap(dialect, **ids))))

        result = interp.execute(DeleteTraceCommand(net=net, delete_all_routing=True))
        interp.save(str(out))

        assert "Deleted 2 traces/vias" in result.message
        for pcb in (interp.pcb, PCB.load(out)):
            assert [seg.net_name for seg in pcb.segments] == [other]
            assert [via.net_name for via in pcb.vias] == [other]

    @pytest.mark.parametrize("sig_ids", [True, False])
    def test_items_from_another_load_are_matched_by_net(
        self, tmp_path: Path, dialect: str, sig_ids: bool
    ):
        path = _write(tmp_path, self._overlap(dialect, sig_ids=sig_ids))
        out = tmp_path / "deleted.kicad_pcb"
        source, pcb = PCB.load(path), PCB.load(path)

        removed = pcb.remove_segments([s for s in source.segments if s.net_name == "GND"])
        removed += pcb.remove_vias([v for v in source.vias if v.net_name == "GND"])
        pcb.save(out)

        assert removed == 2
        for board in (pcb, PCB.load(out)):
            assert [seg.net_name for seg in board.segments] == ["SIG"]
            assert [via.net_name for via in board.vias] == ["SIG"]

    @pytest.mark.parametrize("same_load", [True, False])
    def test_exposed_track_without_a_uuid_leaves_the_file(self, tmp_path: Path, same_load: bool):
        text = _board(net_table=True, by_name=False).replace(
            '(layer "F.Cu") (net 2) (uuid "s-sig")', '(layers "F.Cu" "F.Mask") (net 2)'
        )
        assert '"F.Mask"' in text
        path = _write(tmp_path, text)
        out = tmp_path / "deleted.kicad_pcb"
        pcb = PCB.load(path)
        source = pcb if same_load else PCB.load(path)

        removed = pcb.remove_segments([s for s in source.segments if s.net_name == "SIG"])
        pcb.save(out)

        assert removed == 1
        for board in (pcb, PCB.load(out)):
            assert [seg.net_name for seg in board.segments] == ["GND"]

    def test_added_copper_can_be_removed_again(self, board: Path, tmp_path: Path):
        out = tmp_path / "out.kicad_pcb"
        pcb = PCB.load(board)
        segments = pcb.add_trace((5, 5), (9, 5), net="GND")
        via = pcb.add_via(9, 5, net="GND")

        assert pcb.remove_segments(segments) == 1
        assert pcb.remove_vias([via]) == 1
        pcb.save(out)

        assert _added(out, board) == ([], [])


class TestExistingVia:
    """``board`` has a SIG via of 0.6/0.3 mm at (115, 116)."""

    def test_a_different_via_in_the_same_place_is_refused(self, board: Path, tmp_path: Path):
        out = tmp_path / "via.kicad_pcb"
        interp = CommandInterpreter(str(board))

        result = interp.execute(
            AddViaCommand(net="SIG", position=(115.0, 116.0), size=1.0, drill=0.5)
        )
        interp.save(str(out))

        assert not result.success
        assert result.vias_added == 0
        assert "already has a via" in result.message
        assert "0.6" in result.message and "0.3" in result.message
        assert interp.modifications == []
        assert [(v.size, v.drill) for v in PCB.load(out).vias] == [(0.6, 0.3)]

    def test_the_same_via_again_adds_nothing(self, board: Path):
        interp = CommandInterpreter(str(board))

        result = interp.execute(AddViaCommand(net="SIG", position=(115.0, 116.0)))

        assert result.success
        assert result.vias_added == 0
        assert "nothing added" in result.message
        assert len(interp.pcb.vias) == 1

    @pytest.mark.parametrize("size, kept", [(0.6, 0), (1.0, 1)])
    def test_route_counts_only_the_vias_it_adds(
        self, unrouted_board: Path, monkeypatch, size: float, kept: int
    ):
        """One of the route's two vias lands where SIG already has one."""
        interp = CommandInterpreter(str(unrouted_board))
        ox, oy = interp.pcb.board_origin
        interp.pcb.add_via(111 - ox, 110 - oy, size=size, drill=0.3, net="SIG")
        vias = [SimpleNamespace(x=x, y=110.0) for x in (111.0, 119.0)]
        segment = SimpleNamespace(
            x1=111.0, y1=110.0, x2=119.0, y2=110.0, layer=SimpleNamespace(kicad_name="B.Cu")
        )
        route = SimpleNamespace(segments=[segment], vias=vias)
        router = SimpleNamespace(route=lambda *args, **kwargs: route)
        monkeypatch.setattr(interp, "_get_router", lambda: router)
        monkeypatch.setattr(interp._get_routing_grid(), "mark_route", lambda route: None)

        result = interp.execute(RouteNetCommand(net="SIG"))

        assert result.success
        assert result.vias_added == 1
        assert len(interp.pcb.vias) == 2
        assert len(result.details.get("reused_vias", [])) == kept
        assert ("another size or drill" in result.message) == bool(kept)


class TestLegacyTimestampIds:
    """Pre-KiCad-7 boards identify copper with ``(tstamp ...)`` instead of ``(uuid ...)``."""

    BOARD = """(kicad_pcb (version 20211014) (generator pcbnew)
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
  (net 0 "")
  (net 1 "GND")
  (net 2 "SIG")
  (gr_rect (start 50 50) (end 80 70) (layer "Edge.Cuts") (width 0.05))
  (segment (start 54 55) (end 62 55) (width 0.25) (layer "F.Cu") (net 1) (tstamp aaaaaaaa-0000-0000-0000-000000000001))
  (segment (start 54 60) (end 62 60) (width 0.25) (layer "F.Cu") (net 2) (tstamp aaaaaaaa-0000-0000-0000-000000000002))
  (via (at 60 60) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 2) (tstamp aaaaaaaa-0000-0000-0000-000000000003))
)
"""

    def test_removed_copper_leaves_the_saved_file(self, tmp_path: Path):
        pcb = PCB.load(_write(tmp_path, self.BOARD))
        out = tmp_path / "out.kicad_pcb"

        removed = pcb.remove_segments([seg for seg in pcb.segments if seg.net_name == "SIG"])
        removed += pcb.remove_vias(list(pcb.vias))
        pcb.save(out)

        assert removed == 2
        reloaded = PCB.load(out)
        assert [seg.net_name for seg in reloaded.segments] == ["GND"]
        assert reloaded.vias == []

    def test_interpreter_deletes_a_nets_routing(self, tmp_path: Path):
        out = tmp_path / "out.kicad_pcb"
        interp = CommandInterpreter(str(_write(tmp_path, self.BOARD)))

        result = interp.execute(DeleteTraceCommand(net="SIG", delete_all_routing=True))
        interp.save(str(out))

        assert "Deleted 2 traces/vias" in result.message
        assert [seg.net_name for seg in PCB.load(out).segments] == ["GND"]
