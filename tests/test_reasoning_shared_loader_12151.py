"""``kct reason`` reads and edits boards through the shared ``PCB`` model (issue #12151).

``PCBState`` used to carry its own PCB parser, which called ``int()`` on pad
nets that KiCad 10 writes by name and so could not open 26 of the 47 boards
under ``boards/``.  Saving had the matching fault: on a board with no net
table the interpreter resolved every net to 0, so a routed track lost its net
and deleting a net's routing removed nothing.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from kicad_tools.cli.reason_cmd import main as reason_main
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

OUTLINE = '  (gr_rect (start 100 100) (end 130 120) (layer "Edge.Cuts"))\n'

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
