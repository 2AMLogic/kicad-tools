"""Board 04's placement and routing must preserve its schematic pin identities."""

import json
import runpy
import shutil
import subprocess
from pathlib import Path

import pytest

from kicad_tools.cli.runner import find_kicad_cli
from kicad_tools.core.project_file import load_project
from kicad_tools.manufacturers.attach_zone_dru import ATTACH_ZONE_EXCLUDED_NETS_META_KEY
from kicad_tools.operations.netlist import export_netlist
from kicad_tools.schema.pcb import PCB

BOARD = Path(__file__).resolve().parents[1] / "boards/04-stm32-devboard"


@pytest.fixture(scope="module")
def design(tmp_path_factory):
    if find_kicad_cli() is None:
        pytest.skip("Board 04 schematic parity requires the native KiCad netlist exporter")
    work = tmp_path_factory.mktemp("stm32")
    recipe = runpy.run_path(str(BOARD / "generate_design.py"))
    recipe["create_project"](work, "stm32_devboard")
    for name in (
        "stm32_devboard.kicad_sch",
        "sym-lib-table",
        "board04_symbols.kicad_sym",
        "kicad_tools_pwr.kicad_sym",
    ):
        shutil.copyfile(BOARD / "output" / name, work / name)
    schematic = work / "stm32_devboard.kicad_sch"
    native = export_netlist(schematic, work / "expected.net", fallback=False)
    board = recipe["create_stm32_pcb"](work)
    recipe["annotate_pcb_file_pintypes"](board, schematic)
    return recipe, native, board


def test_placement_uses_the_real_schematic_netlist(design):
    _recipe, native, board = design
    pcb = PCB.load(board)
    for footprint in pcb.footprints:
        for pad in footprint.pads:
            expected = native.get_net_by_pin(footprint.reference, pad.number)
            assert expected is not None, (footprint.reference, pad.number)
            assert pad.net_name == expected.name, (footprint.reference, pad.number)
    regulator = pcb.get_footprint("U1")
    symbol = native.get_component("U1")
    for name in ("Manufacturer", "MPN", "LCSC", "Datasheet"):
        assert regulator.properties[name] == symbol.properties[name]
    assert (
        pcb.get_footprint("U2").properties["Datasheet"]
        == native.get_component("U2").properties["Datasheet"]
    )


def test_only_connected_nets_get_routed_and_unused_pads_keep_the_normal_clearance(
    design, monkeypatch
):
    recipe, native, board = design
    connected = {net.name for net in native.nets if len(net.nodes) > 1}
    unused = {net.name for net in native.nets if len(net.nodes) == 1}
    assert len(connected) == 12 and len(unused) == 31
    captured = []

    def route(args, **kwargs):
        captured.append(args)
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", route)
    routed = board.with_stem("stm32_devboard_routed")
    assert recipe["route_pcb"](board, routed)
    (args,) = captured
    assert set(args[args.index("--nets") + 1].split(",")) == connected
    project = load_project(board.with_suffix(".kicad_pro"))
    assert set(project["meta"][ATTACH_ZONE_EXCLUDED_NETS_META_KEY]) == unused
    assert set(project["net_settings"]["netclass_assignments"]) == unused
    assert set(project["net_settings"]["netclass_assignments"].values()) == {"Default"}
    shutil.copyfile(board, routed)
    sidecar = routed.with_suffix(".net_class_map.json")
    sidecar.write_text(
        json.dumps({net: {"name": "Digital"} for net in unused | {"LED_K", "/LED_K"}})
    )
    recipe["declare_ampacity_targets"](routed)
    published = json.loads(sidecar.read_text())
    assert set(published) == {"/LED_K", "+5V", "+3.3V"}
    assert published["/LED_K"] == {"name": "Digital"}


def test_user_led_d1_is_forward_biased_in_schematic_and_routed_pcb(design):
    _recipe, native, board = design
    assert native.get_net_by_pin("R1", "1").name == "+3.3V"
    assert native.get_net_by_pin("R1", "2").name == "/LED_K"
    assert native.get_net_by_pin("D1", "1").name == "/USER_LED"
    assert native.get_net_by_pin("D1", "2").name == "/LED_K"
    assert native.get_net_by_pin("U2", "25").name == "/USER_LED"

    for pcb_path in (board, BOARD / "output" / "stm32_devboard_routed.kicad_pcb"):
        pcb = PCB.load(pcb_path)
        d1 = pcb.get_footprint("D1")
        assert d1 is not None
        pads = {pad.number: pad for pad in d1.pads}
        assert pads["1"].pinfunction == "K"
        assert pads["1"].net_name == "/USER_LED"
        assert pads["2"].pinfunction == "A"
        assert pads["2"].net_name == "/LED_K"
