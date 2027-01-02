"""One shared power-symbol predicate across BOM, footprint gate, parser, annotation (#7637).

Variants are built from ``tests/fixtures/sheet_qualified_lvs/root_sq.kicad_sch``
with the same ``_variant`` builder as ``test_bom_virtual_parts`` (#7615).
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from kicad_tools.cli import (
    sch_add_no_connect,
    sch_check_connections,
    sch_find_unconnected,
    sch_list_labels,
    sch_pin_map,
    sch_preflight,
    sch_reconnect_pin,
    sch_validate,
)
from kicad_tools.cli.runner import find_kicad_cli
from kicad_tools.cli.sch_fix_annotation import _extract_all_symbols, _is_power_symbol
from kicad_tools.cli.sch_footprint_common import iter_missing_footprint_symbols
from kicad_tools.operations.netlist import export_netlist
from kicad_tools.schema import LibraryManager, LibrarySymbol
from kicad_tools.schema import Schematic as SchemaSchematic
from kicad_tools.schema.bom import extract_bom
from kicad_tools.schema.label import PowerSymbol as LabelPowerSymbol
from kicad_tools.schema.library import make_power_symbol
from kicad_tools.schematic.models.elements import PowerSymbol
from kicad_tools.schematic.models.schematic import Schematic as ParserSchematic
from kicad_tools.sexp import parse_string
from kicad_tools.sexp.power import is_power_lib_symbol, is_power_symbol, lookup_from_nodes
from tests.test_bom_virtual_parts import REAL_REFS, _variant

PROJECT_VARIANTS = {
    "projlib-power": {"lib_id": "myproj:GND", "ref_prefix": "#PWR"},
    "projlib-flag": {"lib_id": "myproj:PWR_FLAG", "ref_prefix": "#FLG"},
}


def _missing_footprint_refs(path) -> set[str]:
    return {
        sym.reference
        for _node, sym, _sch in iter_missing_footprint_symbols(path, include_assigned=True)
    }


@pytest.mark.parametrize("variant", sorted(PROJECT_VARIANTS))
def test_project_library_power_not_flagged_missing_footprint(tmp_path, variant):
    path = _variant(tmp_path, **PROJECT_VARIANTS[variant])
    refs = _missing_footprint_refs(path)
    assert not {r for r in refs if r.startswith("#")}
    assert set(REAL_REFS) <= refs


def test_flag_without_hash_reference_uses_library_flag(tmp_path):
    """Only the ``(power)`` flag identifies it: no stock prefix, no ``#`` ref."""
    path = _variant(tmp_path, lib_id="myproj:PWR_FLAG", ref_prefix="FLG")
    assert not {r for r in _missing_footprint_refs(path) if r.startswith("FLG")}


def test_non_power_project_symbol_still_reported(tmp_path):
    path = _variant(tmp_path, lib_id="myproj:Thing", ref_prefix="X", power_token=None)
    assert {"X01", "X02"} <= _missing_footprint_refs(path)


@pytest.mark.parametrize("variant", sorted(PROJECT_VARIANTS))
def test_parser_routes_project_library_power_to_power_symbols(tmp_path, variant):
    path = _variant(tmp_path, **PROJECT_VARIANTS[variant])
    sch = ParserSchematic.load(path)
    assert len(sch.power_symbols) == 2
    assert {s.reference for s in sch.symbols} == set(REAL_REFS)


def test_parser_flag_with_plain_reference_routes_by_library_flag(tmp_path):
    """No ``#`` reference and no stock prefix: only the ``(power)`` flag decides."""
    path = _variant(tmp_path, lib_id="myproj:PWR_FLAG", ref_prefix="FLG")
    sch = ParserSchematic.load(path)
    assert len(sch.power_symbols) == 2


def test_parser_without_library_flag_or_prefix_is_not_power(tmp_path):
    path = _variant(tmp_path, lib_id="myproj:PWR_FLAG", ref_prefix="FLG")
    doc = parse_string(path.read_text())
    lookup = lookup_from_nodes(doc.get("lib_symbols").find_all("symbol"))
    placed = [c for c in doc.children if c.name == "symbol" and c.get("lib_id")]
    flagged = [c for c in placed if "myproj:PWR_FLAG" in str(c.get("lib_id").get_first_atom())]
    assert flagged
    assert not any(PowerSymbol.is_power_symbol(c) for c in flagged)
    assert all(
        PowerSymbol.is_power_symbol(c, {"myproj:PWR_FLAG": lookup("myproj:PWR_FLAG")})
        for c in flagged
    )


@pytest.mark.parametrize("variant", sorted(PROJECT_VARIANTS))
def test_fix_annotation_recognises_project_library_power(tmp_path, variant):
    path = _variant(tmp_path, **PROJECT_VARIANTS[variant])
    syms = _extract_all_symbols(path.read_text(), "root_sq")
    power = [s for s in syms if _is_power_symbol(s)]
    assert {s["reference"][:4] for s in power} == {PROJECT_VARIANTS[variant]["ref_prefix"]}
    assert len(power) == 2
    assert not [s for s in syms if s["reference"] in REAL_REFS and _is_power_symbol(s)]


def test_fix_annotation_stock_power_unchanged(tmp_path):
    syms = _extract_all_symbols(_variant(tmp_path).read_text(), "root_sq")
    assert sum(_is_power_symbol(s) for s in syms) == 2
    assert _is_power_symbol({"lib_id": "power:GND"})
    assert not _is_power_symbol({"lib_id": "Device:R"})


def test_bom_agrees_with_shared_predicate(tmp_path):
    path = _variant(tmp_path, **PROJECT_VARIANTS["projlib-flag"])
    items = extract_bom(path).items
    assert {i.reference for i in items if not i.is_virtual} == set(REAL_REFS)


def test_extends_chain_and_missing_entry():
    doc = parse_string(
        '(lib_symbols (symbol "p:Base" (power)) (symbol "p:Derived" (extends "Base")) '
        '(symbol "p:Plain"))'
    )
    lookup = lookup_from_nodes(doc.find_all("symbol"))
    assert is_power_lib_symbol(lookup, "p:Derived")
    assert not is_power_lib_symbol(lookup, "p:Plain")
    assert not is_power_lib_symbol(lookup, "p:Missing")
    # Missing entry: ``#`` reference fallback; ordinary refs stay real parts.
    assert is_power_symbol("p:Missing", "#FLG01", lookup=lookup)
    assert not is_power_symbol("p:Missing", "R1", lookup=lookup)
    assert is_power_symbol("power:GND", "")


# --- PWR_FLAG from a project library keeps its rails distinct (#7637) ------

FLAG_LIB_IDS = ("power:PWR_FLAG", "myproj:PWR_FLAG")


def _flag_variant(tmp_path, lib_id: str):
    """Both placed power symbols become ``lib_id`` flags whose Value is
    ``PWR_FLAG``, exactly as KiCad writes a placed flag. One sits on R10.2,
    the other on R12.2: two different rails."""
    path = _variant(tmp_path, lib_id=lib_id, ref_prefix="#FLG")
    text = path.read_text()
    assert text.count('(property "Value" "GND"') == 2
    path.write_text(text.replace('(property "Value" "GND"', '(property "Value" "PWR_FLAG"'))
    return path


@pytest.mark.parametrize("lib_id", FLAG_LIB_IDS)
def test_power_flag_any_library_has_no_net_name(tmp_path, lib_id):
    sch = ParserSchematic.load(_flag_variant(tmp_path, lib_id))
    assert len(sch.power_symbols) == 2
    for pwr in sch.power_symbols:
        assert pwr.value_text == "PWR_FLAG"
        assert pwr.is_power_flag
        assert pwr.net_name is None


@pytest.mark.parametrize("lib_id", FLAG_LIB_IDS)
def test_power_flag_any_library_does_not_merge_rails(tmp_path, lib_id):
    """A project-library flag must not become a global ``PWR_FLAG`` net that
    merges every flagged rail (the regression the shared predicate exposed)."""
    nets = ParserSchematic.load(_flag_variant(tmp_path, lib_id)).extract_netlist()
    assert "PWR_FLAG" not in nets
    owner = {str(pin): name for name, pins in nets.items() for pin in pins}
    assert owner.get("R10.2") is not None
    assert owner.get("R12.2") is not None
    assert owner["R10.2"] != owner["R12.2"]


def test_is_power_flag_matches_symbol_name_only():
    def flag(lib_id: str) -> bool:
        return PowerSymbol(lib_id=lib_id, x=0, y=0).is_power_flag

    assert flag("power:PWR_FLAG")
    assert flag("PWR_FLAG")
    assert flag("myproj:PWR_FLAG")
    assert not flag("power:GND")
    assert not flag("myproj:PWR_FLAG_ALT")


def test_label_power_symbol_uses_identity_to_distinguish_flags_from_rails():
    assert LabelPowerSymbol("myproj:PWR_FLAG", (0, 0), value="NEWNET").net_name is None
    assert LabelPowerSymbol("myproj:VCC", (0, 0), value="PWR_FLAG").net_name == "PWR_FLAG"
    assert LabelPowerSymbol("myproj:VCC", (0, 0)).net_name == "VCC"


# --- ``#`` reference only decides when no library entry exists -------------


def test_hash_reference_with_non_power_library_entry_is_not_power(tmp_path):
    """A ``#``-referenced graphic symbol (``#LOGO1``) whose embedded entry
    has no ``(power)`` flag stays an ordinary symbol in the parser."""
    path = _variant(tmp_path, lib_id="Graphic:Logo", ref_prefix="#LOGO", power_token=None)
    sch = ParserSchematic.load(path)
    assert sch.power_symbols == []
    assert {"#LOGO01", "#LOGO02"} <= {s.reference for s in sch.symbols}


def test_hash_reference_without_library_entry_is_power(tmp_path):
    path = _variant(tmp_path, lib_id="myproj:GND", ref_prefix="#PWR", lib_entry="drop")
    assert len(ParserSchematic.load(path).power_symbols) == 2


def test_hash_rule_needs_missing_entry():
    doc = parse_string('(lib_symbols (symbol "Graphic:Logo"))')
    lookup = lookup_from_nodes(doc.find_all("symbol"))
    assert not is_power_symbol("Graphic:Logo", "#LOGO1", lookup=lookup)
    assert is_power_symbol("Graphic:Missing", "#LOGO1", lookup=lookup)
    # No lookup: presence is unknown, the ``#`` convention still applies.
    assert is_power_symbol("Graphic:Logo", "#LOGO1")


# --- ``kct sch`` commands use the shared predicate too (#12108) ------------
#
# KiCad's netlist does not depend on which library a power symbol comes from,
# so neither may the schematic commands. Each schematic below is copied with
# nothing changed but that library name: stock ``power:``, the
# ``kicad_tools_pwr:`` that ``Schematic.add_pwr_symbol`` writes, and a project
# library.

REPO = Path(__file__).resolve().parents[1]
POWER_SHEET = REPO / "tests/fixtures/project_archive_10108/power.kicad_sch"
POWER_LIBS = ("power", "kicad_tools_pwr", "mylib")
RENAMED_LIBS = POWER_LIBS[1:]
RENAMED_SCHEMATICS = (
    "tests/fixtures/project_archive_10108/power.kicad_sch",
    "tests/fixtures/sheet_qualified_lvs/root_sq.kicad_sch",
    "boards/01-voltage-divider/output/voltage_divider.kicad_sch",
    # Power symbols on labelled stubs: where ``connections``, ``validate`` and
    # ``add-no-connect`` used to take them for floating parts.
    "examples/08-label-based-schematic/label_based_mcu.kicad_sch",
)
SCH_COMMANDS = {
    "labels": (sch_list_labels.main, ["--type", "power"]),
    "pin-map": (sch_pin_map.main, []),
    "connections": (sch_check_connections.main, ["-v"]),  # the symbol and pin counts
    "unconnected": (sch_find_unconnected.main, []),
    "add-no-connect": (sch_add_no_connect.main, ["--auto", "--dry-run"]),
    "preflight": (sch_preflight.main, []),
    # ERC is KiCad's own report and names the library; ``project_instances``
    # still reads raw text (out of scope for #12108).
    "validate": (sch_validate.main, ["--skip", "erc", "--skip", "project_instances"]),
}


def _renamed(tmp_path: Path, schematic: Path, lib: str) -> Path:
    """Copy *schematic*'s sheets into ``tmp_path/<lib>``, renaming only the
    power symbols' library from ``power:`` to ``<lib>:``."""
    dest = tmp_path / lib
    dest.mkdir()
    for sheet in schematic.parent.glob("*.kicad_sch"):
        (dest / sheet.name).write_text(sheet.read_text().replace('"power:', f'"{lib}:'))
    return dest / schematic.name


def _sch_output(capsys, command: str, path: Path) -> str:
    """What ``kct sch <command>`` prints for *path*, library name aside."""
    main, extra = SCH_COMMANDS[command]
    try:
        code = main([str(path), *extra])
    except SystemExit as exc:  # ``validate`` and ``preflight`` exit on findings
        code = exc.code
    text = f"exit {code}\n{capsys.readouterr().out}".replace(str(path.parent), "DIR")
    # Board 01 already mixes ``kicad_tools_pwr:`` in with ``power:``.
    text = re.sub(rf"\b({'|'.join(RENAMED_LIBS)}):", "power:", text)
    # Table columns and rules are sized to the longest ``lib_id``.
    return re.sub(r"-{3,}", "---", re.sub(r" +", " ", text))


@pytest.mark.parametrize("schematic", RENAMED_SCHEMATICS)
@pytest.mark.parametrize("command", sorted(SCH_COMMANDS))
def test_sch_command_output_independent_of_power_library(tmp_path, capsys, command, schematic):
    stock, *renamed = (
        _sch_output(capsys, command, _renamed(tmp_path, REPO / schematic, lib))
        for lib in POWER_LIBS
    )
    for lib, output in zip(RENAMED_LIBS, renamed, strict=True):
        assert output == stock, f"{lib}: differs from power:"


@pytest.mark.parametrize(
    ("schematic", "net"),
    [
        ("boards/01-voltage-divider/output/voltage_divider.kicad_sch", "VIN"),
        ("boards/04-stm32-devboard/output/stm32_devboard.kicad_sch", "+3.3V"),
    ],
)
def test_labels_lists_generated_power_symbols_on_committed_boards(capsys, schematic, net):
    """Both boards carry a ``kicad_tools_pwr:`` symbol ``labels`` used to omit."""
    sch_list_labels.main([str(REPO / schematic), "--type", "power", "--format", "json"])
    labels = json.loads(capsys.readouterr().out)
    assert f"kicad_tools_pwr:{net}" in {label["lib_id"] for label in labels}
    assert net in {label["text"] for label in labels}


def _reconnect_r1(tmp_path: Path, lib: str) -> Path:
    path = _renamed(tmp_path, POWER_SHEET, lib)
    argv = [str(path), "--ref", "R1", "--pin", "1", "--to-net", "NEWNET"]
    assert sch_reconnect_pin.main(argv) == 0
    return path


@pytest.mark.parametrize("lib", POWER_LIBS)
def test_reconnect_pin_removes_the_old_power_symbol_of_any_library(tmp_path, capsys, lib):
    """R1.1 moves to NEWNET; R2.1, which the request never named, stays on VCC.

    The ``power:`` prefix test left another library's VCC symbol on the stub,
    put the NEWNET label on top of it, and so renamed the whole VCC net.
    """
    path = _reconnect_r1(tmp_path, lib)
    assert "Remove orphaned power symbol VCC" in capsys.readouterr().out

    sch = SchemaSchematic.load(path)
    power = [(s.value, s.position) for s in sch.symbols if sch.is_power_symbol(s)]
    assert sorted(value for value, _ in power) == ["GND", "GND", "VCC"]
    assert [pos for value, pos in power if value == "VCC"] == [(127.0, 40.64)]
    assert [(lbl.text, lbl.position) for lbl in sch.global_labels] == [("NEWNET", (101.6, 40.64))]

    pin_map = sch_pin_map.resolve_pin_map(sch)
    assert pin_map["R1"]["pins"]["1"]["net"] == "NEWNET"
    assert pin_map["R2"]["pins"]["1"]["net"] == "VCC"


@pytest.mark.skipif(find_kicad_cli() is None, reason="kicad-cli not installed")
@pytest.mark.parametrize("lib", POWER_LIBS)
def test_reconnect_pin_keeps_other_pins_on_their_net_in_kicad_netlist(tmp_path, lib):
    path = _reconnect_r1(tmp_path, lib)
    netlist = export_netlist(path, tmp_path / "out.net", fallback=False)
    nets = {
        (ref, pin): netlist.get_net_by_pin(ref, pin).name
        for ref in ("R1", "R2")
        for pin in ("1", "2")
    }
    assert nets == {
        ("R1", "1"): "NEWNET",
        ("R1", "2"): "GND",
        ("R2", "1"): "VCC",
        ("R2", "2"): "GND",
    }


def _move_symbol(sch, ref, x, y):
    at = sch.get_symbol(ref)._sexp.find_child("at")
    at.set_atom(0, x)
    at.set_atom(1, y)


@pytest.mark.skipif(find_kicad_cli() is None, reason="kicad-cli not installed")
@pytest.mark.parametrize(
    ("x", "direct"),
    [(100.33, True), (100.33, False), (101.5999, False)],
    ids=["adjacent-symbol", "adjacent-wire", "label-would-bridge-wire"],
)
def test_reconnect_pin_preserves_adjacent_ground_in_kicad_netlist(tmp_path, x, direct):
    """R2.2 is left of R1's VCC endpoint, on a separate net."""
    path = tmp_path / POWER_SHEET.name
    text = POWER_SHEET.read_text().replace('"power:GND"', '"kicad_tools_pwr:GND"')
    sch = SchemaSchematic(parse_string(text))
    for wire in sch.sexp.find_children("wire"):
        if wire.find("xy").get_float(0) == 127.0:  # R2's original wires
            sch.sexp.remove(wire)
    _move_symbol(sch, "R2", x, 36.83)
    _move_symbol(sch, "#PWR03", x, 26.67)
    _move_symbol(sch, "#PWR04", x, 40.64 if direct else 45.72)
    sch.add_wire((x, 33.02), (x, 26.67))
    if not direct:
        sch.add_wire((x, 40.64), (x, 45.72))
    sch.save(path)

    argv = [str(path), "--ref", "R1", "--pin", "1", "--to-net", "NEWNET"]
    assert sch_reconnect_pin.main(argv) == 0
    netlist = export_netlist(path, tmp_path / "out.net", fallback=False)
    assert netlist.get_net_by_pin("R1", "1").name == "NEWNET"
    assert netlist.get_net_by_pin("R1", "2").name == "GND"
    assert netlist.get_net_by_pin("R2", "1").name == "VCC"
    assert netlist.get_net_by_pin("R2", "2").name == "GND"


# ``reconnect-pin`` may move only the pin it was given. Each layout below puts
# something else on R1.1's VCC wire; KiCad's netlist decides for all four pins.


def _power_sheet(lib="power"):
    return SchemaSchematic(parse_string(POWER_SHEET.read_text().replace('"power:', f'"{lib}:')))


def _label_inside_wire(scope):
    """A VCC label part-way along R1's wire, short of the power symbol."""
    sch = _power_sheet()
    (sch.add_global_label if scope == "global" else sch.add_label)("VCC", (101.6, 45.72))
    return sch


def _shared_rail(*, dot_on_wire=False, label=False, named=True):
    """R2.1 loses its own VCC symbol and is fed from R1's wire."""
    sch = _power_sheet("kicad_tools_pwr")
    sch.sexp.remove(sch.get_symbol("#PWR03")._sexp)
    sch.invalidate_cache()
    if dot_on_wire:  # joined by a dot on the middle of R1's wire
        sch.add_wire((101.6, 43.18), (127, 43.18))
        sch.add_wire((127, 43.18), (127, 40.64))
        sch.add_junction((101.6, 43.18))
    else:
        _move_symbol(sch, "#PWR01", 101.6, 38.1)
        sch.add_wire((101.6, 40.64), (101.6, 38.1))
        sch.add_wire((101.6, 40.64), (127, 40.64))
        sch.add_junction((101.6, 40.64))
    if label:
        sch.add_label("SENSE", (101.6, 45.72))
    if not named:
        sch.sexp.remove(sch.get_symbol("#PWR01")._sexp)
        sch.invalidate_cache()
    return sch


def _shared_rail_crossing_power_pin():
    """An unrelated GND pin and label lie on the branch to be removed."""
    sch = _shared_rail()
    _move_symbol(sch, "#PWR04", 101.6, 43.18)
    sch.add_label("GND", (101.6, 43.18))
    return sch


def _unflagged_gnd():
    """An embedded ``power:GND`` KiCad ignores, as older releases wrote it."""
    sch = _power_sheet("mylib")
    definition = sch.get_lib_symbol("mylib:GND").to_string()
    definition = definition.replace("mylib:GND", "power:GND").replace("(power)", "")
    sch.lib_symbols.append(parse_string(definition))
    sch.invalidate_cache()
    return sch


def _four_nets(path):
    netlist = export_netlist(path, path.with_suffix(".net"), fallback=False)
    return [netlist.get_net_by_pin(ref, pin).name for ref in ("R1", "R2") for pin in ("1", "2")]


def _reconnect_nets(tmp_path, sch, target):
    """Read all four pins through KiCad before and after moving R1.1."""
    path = tmp_path / POWER_SHEET.name
    sch.save(path)
    before = _four_nets(path)
    argv = [str(path), "--ref", "R1", "--pin", "1", "--to-net", target]
    assert sch_reconnect_pin.main(argv) == 0
    return before, _four_nets(path)


def _crossing_pin():
    """R2.2 lies on the interior of R1.1's VCC wire, without a junction."""
    sch = _power_sheet()
    _move_symbol(sch, "R2", 97.79, 43.18)
    sch.get_symbol("R2")._sexp.find_child("at").set_atom(2, 90)
    return sch


@pytest.mark.skipif(find_kicad_cli() is None, reason="kicad-cli not installed")
@pytest.mark.parametrize("target", ["NEWNET", "GND", "SENSE"])
def test_reconnect_pin_keeps_label_on_crossing_pin_in_kicad_netlist(tmp_path, target):
    sch = _crossing_pin()
    sch.add_label("SENSE", (101.6, 43.18))
    before, after = _reconnect_nets(tmp_path, sch, target)
    assert before == ["VCC", "GND", "unconnected-(R2-Pad1)", "/SENSE"]
    # A new global SENSE label also makes the local /SENSE net global.
    assert after == [target, *before[1:3], "SENSE" if target == "SENSE" else "/SENSE"]


@pytest.mark.skipif(find_kicad_cli() is None, reason="kicad-cli not installed")
def test_reconnect_pin_keeps_crossing_rails_separate_in_kicad_netlist(tmp_path):
    sch = _crossing_pin()
    _move_symbol(sch, "#PWR01", 101.6, 43.18)  # VCC on R2.2
    _move_symbol(sch, "#PWR04", 101.6, 40.64)  # GND on R1.1's wire
    sch.add_label("SENSE", (101.6, 43.18))
    before, after = _reconnect_nets(tmp_path, sch, "NEWNET")
    assert before == ["GND", "GND", "unconnected-(R2-Pad1)", "VCC"]
    assert after == ["NEWNET", *before[1:]]


@pytest.mark.skipif(find_kicad_cli() is None, reason="kicad-cli not installed")
@pytest.mark.parametrize("target", ["NEWNET", "GND"])
def test_reconnect_pin_replaces_label_under_crossing_wire_in_kicad_netlist(tmp_path, target):
    sch = _power_sheet()
    sch.sexp.remove(sch.sexp.find_child("wire"))
    sch.sexp.remove(sch.get_symbol("#PWR01")._sexp)
    sch.add_label("SENSE", (101.6, 46.99))  # directly on R1.1
    sch.add_wire((95, 46.99), (127, 46.99))  # R2.1's VCC wire crosses R1.1
    before, after = _reconnect_nets(tmp_path, sch, target)
    assert before == ["/SENSE", "GND", "VCC", "GND"]
    assert after == [target, *before[1:]]


@pytest.mark.skipif(find_kicad_cli() is None, reason="kicad-cli not installed")
@pytest.mark.parametrize("connection", ["junction", "wire-end"])
def test_reconnect_pin_keeps_joined_crossing_in_kicad_netlist(tmp_path, connection):
    sch = _crossing_pin()
    point = (101.6, 43.18)
    sch.add_label("SENSE", point)
    if connection == "junction":
        sch.add_junction(point)
    else:
        sch.add_wire(point, (110, 43.18))
    before, after = _reconnect_nets(tmp_path, sch, "NEWNET")
    assert before == ["VCC", "GND", "unconnected-(R2-Pad1)", "VCC"]
    assert after == ["NEWNET", *before[1:]]


@pytest.mark.skipif(find_kicad_cli() is None, reason="kicad-cli not installed")
def test_reconnect_pin_follows_a_labelled_pin_crossed_by_two_wires(tmp_path):
    """KiCad joins the labelled pin once a second wire passes through it."""
    sch = _crossing_pin()
    sch.add_label("SENSE", (101.6, 43.18))
    sch.add_wire((100.33, 43.18), (102.87, 43.18))
    before, after = _reconnect_nets(tmp_path, sch, "NEWNET")
    assert before == ["VCC", "GND", "unconnected-(R2-Pad1)", "VCC"]
    assert after == ["NEWNET", *before[1:]]


@pytest.mark.skipif(find_kicad_cli() is None, reason="kicad-cli not installed")
@pytest.mark.parametrize("extra", ["none", "junction", "second-end"])
def test_reconnect_pin_preserves_last_connection_of_labelled_pin(tmp_path, extra):
    """R1's branch ends on R2.2, whose label joins a passing VCC wire."""
    sch = _crossing_pin()
    point = (101.6, 43.18)
    sch.add_label("SENSE", point)
    _move_symbol(sch, "#PWR01", 127, 43.18)
    sch.sexp.remove(sch.sexp.find_child("wire"))
    sch.add_wire((101.6, 46.99), point)
    sch.add_wire((99.06, 43.18), (127, 43.18))
    if extra == "junction":
        sch.add_junction(point)
    elif extra == "second-end":
        sch.add_wire(point, (101.6, 41.91))
    path = tmp_path / POWER_SHEET.name
    sch.save(path)
    before = _four_nets(path)
    assert before == ["VCC", "GND", "unconnected-(R2-Pad1)", "VCC"]
    original = path.read_bytes()
    argv = [str(path), "--ref", "R1", "--pin", "1", "--to-net", "NEWNET"]
    if extra == "none":
        assert sch_reconnect_pin.main(argv) == 1
        assert path.read_bytes() == original
    else:
        assert sch_reconnect_pin.main(argv) == 0
        assert _four_nets(path) == ["NEWNET", *before[1:]]


def _crossed_pin(start, wires="AB", shift=0.0):
    """Wires on nets AAA (R2.1) and BBB (R2.2) pass through R1.1 without a dot.

    R1.1 starts unconnected, under its own VCC symbol, or on a branch of a VCC
    net shared with R1.2. *shift* moves the AAA wire off the pin.
    """
    sch = _power_sheet()
    for wire in list(sch.sexp.find_children("wire")):
        if wire.find("xy").get_float(0) == 127.0 or (
            start != "shared" and wire.find("xy").get_float(1) == 46.99
        ):
            sch.sexp.remove(wire)
    unused = {"unconnected": "#PWR01", "shared": "#PWR02"}
    for ref in ("#PWR03", "#PWR04", unused.get(start)):
        if ref is not None:
            sch.sexp.remove(sch.get_symbol(ref)._sexp)
    sch.invalidate_cache()
    if start == "symbol":
        _move_symbol(sch, "#PWR01", 101.6, 46.99)
    elif start == "shared":
        route = [(101.6, 40.64), (80, 40.64), (80, 60.96), (101.6, 60.96)]
        for ends in zip(route, route[1:], strict=False):
            sch.add_wire(*ends)
    if "A" in wires:
        y = 46.99 + shift
        sch.add_wire((95, y), (120, y))
        sch.add_wire((120, y), (127, 46.99))
        sch.add_global_label("AAA", (95, y))
    if "B" in wires:
        sch.add_wire((90.17, 35.56), (109.22, 54.61))
        sch.add_wire((109.22, 54.61), (127, 54.61))
        sch.add_global_label("BBB", (90.17, 35.56))
    return sch


CROSSED_STARTS = {
    "unconnected": ["unconnected-(R1-Pad1)", "GND"],
    "symbol": ["VCC", "GND"],
    "shared": ["VCC", "VCC"],
}


@pytest.mark.parametrize("shift", [0.0, 0.0001], ids=["on-pin", "within-label-reach"])
@pytest.mark.parametrize("start", CROSSED_STARTS)
def test_reconnect_pin_refuses_a_label_that_joins_two_crossing_wires(
    tmp_path, capsys, start, shift
):
    path = tmp_path / POWER_SHEET.name
    _crossed_pin(start, shift=shift).save(path)
    original = path.read_bytes()
    argv = [str(path), "--ref", "R1", "--pin", "1", "--to-net", "NEWNET", "--backup"]
    for extra in (["--dry-run"], []):
        assert sch_reconnect_pin.main([*argv, *extra]) == 1
        assert "would connect those wires to each other" in capsys.readouterr().err
        assert path.read_bytes() == original
    assert [child.name for child in tmp_path.iterdir()] == [path.name]


@pytest.mark.skipif(find_kicad_cli() is None, reason="kicad-cli not installed")
@pytest.mark.parametrize("shift", [0.0, 0.0001], ids=["on-pin", "within-label-reach"])
@pytest.mark.parametrize("start", CROSSED_STARTS)
def test_reconnect_pin_moves_a_pin_crossed_by_two_wires_to_a_rail(tmp_path, start, shift):
    """A power symbol joins neither wire, and both start on separate nets."""
    before, after = _reconnect_nets(tmp_path, _crossed_pin(start, shift=shift), "GND")
    assert before == [*CROSSED_STARTS[start], "AAA", "BBB"]
    assert after == ["GND", *before[1:]]


@pytest.mark.skipif(find_kicad_cli() is None, reason="kicad-cli not installed")
@pytest.mark.parametrize("wires", ["A", "B"])
@pytest.mark.parametrize("start", CROSSED_STARTS)
def test_reconnect_pin_labels_a_pin_crossed_by_one_wire(tmp_path, start, wires):
    before, after = _reconnect_nets(tmp_path, _crossed_pin(start, wires), "NEWNET")
    assert before == [
        *CROSSED_STARTS[start],
        "AAA" if wires == "A" else "unconnected-(R2-Pad1)",
        "BBB" if wires == "B" else "unconnected-(R2-Pad2)",
    ]
    assert after == ["NEWNET", *before[1:]]


@pytest.mark.skipif(find_kicad_cli() is None, reason="kicad-cli not installed")
@pytest.mark.parametrize("joint", ["label", "junction"])
def test_reconnect_pin_renames_crossing_wires_already_joined_at_the_pin(tmp_path, joint):
    """Both wires already belong to R1.1 alone, so a new label joins nothing."""
    sch = _power_sheet()
    sch.sexp.remove(sch.sexp.find_child("wire"))
    _move_symbol(sch, "#PWR01", 101.6, 46.99)
    sch.add_wire((95, 46.99), (110, 46.99))
    sch.add_wire((95, 40.39), (108.2, 53.59))
    if joint == "label":
        sch.sexp.remove(sch.get_symbol("#PWR01")._sexp)
        sch.invalidate_cache()
        sch.add_global_label("VCC", (101.6, 46.99))
    else:
        sch.add_junction((101.6, 46.99))
    before, after = _reconnect_nets(tmp_path, sch, "NEWNET")
    assert before == ["VCC", "GND"] * 2
    assert after == ["NEWNET", *before[1:]]


def test_reconnect_pin_refuses_to_trim_onto_an_unconnected_pin(tmp_path, capsys):
    sch = _crossing_pin()
    # One schematic unit off the wire, the label names the wire, but its
    # projection onto the wire would make a new endpoint exactly on R2.2.
    sch.add_label("SENSE", (101.6001, 43.18))
    path = tmp_path / POWER_SHEET.name
    sch.save(path)
    before = path.read_bytes()
    argv = [str(path), "--ref", "R1", "--pin", "1", "--to-net", "NEWNET"]
    assert sch_reconnect_pin.main(argv) == 1
    assert "trim" in capsys.readouterr().err
    assert path.read_bytes() == before


@pytest.mark.skipif(find_kicad_cli() is None, reason="kicad-cli not installed")
@pytest.mark.parametrize("target", ["GND", "NEWNET", "+5V"])
@pytest.mark.parametrize(
    "build",
    [
        pytest.param(lambda: _label_inside_wire("global"), id="global-label-inside-wire"),
        pytest.param(lambda: _label_inside_wire("local"), id="local-label-inside-wire"),
        pytest.param(_shared_rail, id="shared-rail"),
        pytest.param(_shared_rail_crossing_power_pin, id="shared-rail-crossing-power-pin"),
        pytest.param(lambda: _shared_rail(dot_on_wire=True), id="shared-by-dot-inside-wire"),
        pytest.param(lambda: _shared_rail(label=True), id="shared-rail-and-label"),
        pytest.param(lambda: _power_sheet("kicad_tools_pwr"), id="kicad-tools-library"),
        pytest.param(lambda: _power_sheet("mylib"), id="project-library"),
        pytest.param(_unflagged_gnd, id="unflagged-definition"),
    ],
)
def test_reconnect_pin_moves_only_the_requested_pin_in_kicad_netlist(tmp_path, build, target):
    before, after = _reconnect_nets(tmp_path, build(), target)
    assert [name.rsplit("/", 1)[-1] in ("VCC", "SENSE") for name in before] == [True, False] * 2
    assert after == [target, *before[1:]]


@pytest.mark.skipif(find_kicad_cli() is None, reason="kicad-cli not installed")
def test_reconnect_pin_leaves_the_other_pin_of_an_unnamed_net_behind(tmp_path):
    path = tmp_path / POWER_SHEET.name
    _shared_rail(named=False).save(path)
    assert _four_nets(path)[2] == "Net-(R1-Pad1)"
    argv = [str(path), "--ref", "R1", "--pin", "1", "--to-net", "NEWNET"]
    assert sch_reconnect_pin.main(argv) == 0
    assert _four_nets(path) == ["NEWNET", "GND", "unconnected-(R2-Pad1)", "GND"]


@pytest.mark.parametrize("at_pin", ["wire", "rail", "pin"])
def test_reconnect_pin_refuses_when_the_pin_cannot_be_separated(tmp_path, capsys, at_pin):
    """R1.1 itself holds the shared net together, so no edit moves it alone."""
    sch = _shared_rail()
    if at_pin == "wire":
        sch.add_wire((101.6, 46.99), (127, 46.99))
    elif at_pin == "rail":
        _move_symbol(sch, "#PWR01", 101.6, 46.99)
    else:
        _move_symbol(sch, "R2", 101.6, 43.18)  # R2.2 touches R1.1
    path = tmp_path / POWER_SHEET.name
    sch.save(path)
    before = path.read_bytes()
    argv = [str(path), "--ref", "R1", "--pin", "1", "--to-net", "NEWNET", "--backup"]
    assert sch_reconnect_pin.main(argv) == 1
    assert "The pin shares its connection point with" in capsys.readouterr().err
    assert path.read_bytes() == before
    assert [child.name for child in tmp_path.iterdir()] == [path.name]


@pytest.mark.parametrize(
    "item",
    [
        '(hierarchical_label "SUB" (shape input) (at 101.6 40.64 0))',
        '(sheet (at 101.6 30.48) (size 10 20) (pin "SUB" input (at 101.6 40.64 180)))',
        "(bus_entry (at 99.06 38.1) (size 2.54 2.54))",
    ],
    ids=["hierarchical-label", "sheet-pin", "bus-entry"],
)
def test_reconnect_pin_keeps_connections_that_leave_the_sheet(tmp_path, item):
    sch = _power_sheet()
    sch.sexp.append(parse_string(item))
    path = tmp_path / POWER_SHEET.name
    sch.save(path)
    argv = [str(path), "--ref", "R1", "--pin", "1", "--to-net", "NEWNET"]
    assert sch_reconnect_pin.main(argv) == 0
    sch = SchemaSchematic.load(path)
    assert sch.get_symbol("#PWR01").position == (101.6, 40.64)
    assert (101.6, 46.99) not in {wire.start for wire in sch.wires}
    assert [(lbl.text, lbl.position) for lbl in sch.global_labels] == [("NEWNET", (101.6, 46.99))]


def test_reconnect_pin_sees_pins_of_symbols_edited_on_the_sheet(tmp_path):
    """R2 uses a sheet-local definition (``lib_name``) whose pin 1 is moved."""
    sch = _shared_rail()
    local = sch.get_lib_symbol("local:R").to_string().replace("local:R", "R_1")
    sch.lib_symbols.append(parse_string(local.replace("(at 0 3.81 270)", "(at 0 10.16 270)")))
    sch.get_symbol("R2")._sexp.insert(0, parse_string('(lib_name "R_1")'))
    for wire in sch.sexp.find_children("wire"):
        if wire.find("xy").get_float(1) == 46.99 and wire.find("xy").get_float(0) == 127:
            sch.sexp.remove(wire)  # R2.1 now meets the rail directly
    path = tmp_path / POWER_SHEET.name
    sch.save(path)
    sch = SchemaSchematic.load(path)
    libs = LibraryManager()
    libs.load_embedded(sch)
    _, _, stub = sch_reconnect_pin.plan_reconnect(sch, libs, "R1", "1", "NEWNET")
    assert stub is not None and stub.others == ["R2 pin 1"]


@pytest.mark.skipif(find_kicad_cli() is None, reason="kicad-cli not installed")
@pytest.mark.parametrize("target", ["NEWNET", "GND"])
@pytest.mark.parametrize("library_file", [False, True], ids=["embedded", "with-library-file"])
def test_reconnect_pin_places_a_pin_edited_on_the_sheet(tmp_path, target, library_file):
    """R1 has its own definition. Pin 1 differs in the one R2 uses."""
    sch = _power_sheet()
    shared = sch.get_lib_symbol("local:R")
    own = shared.to_string().replace("local:R", "R_1")
    for unit in ("0_1", "1_1"):
        own = own.replace(f'"R_{unit}"', f'"R_1_{unit}"')
    moved = shared.to_string().replace("(at 0 3.81 270)", "(at 0 3.85 270)")
    assert moved != shared.to_string()
    sch.lib_symbols.remove(shared)
    sch.lib_symbols.append(parse_string(moved))
    sch.lib_symbols.append(parse_string(own))
    sch.get_symbol("R1")._sexp.insert(0, parse_string('(lib_name "R_1")'))
    for wire in sch.sexp.find_children("wire"):
        xy = wire.find("xy")
        if (xy.get_float(0), xy.get_float(1)) == (127, 46.99):
            xy.set_atom(1, 46.95)
    path = tmp_path / POWER_SHEET.name
    sch.save(path)
    before = _four_nets(path)
    assert before == ["VCC", "GND", "VCC", "GND"]
    argv = [str(path), "--ref", "R1", "--pin", "1", "--to-net", target]
    if library_file:  # a library file must not override the sheet's definition
        library = tmp_path / "local.kicad_sym"
        unqualified = moved.replace('"local:R"', '"R"')
        library.write_text(f"(kicad_symbol_lib (version 20231120) {unqualified})")
        argv += ["--lib", str(library)]
    assert sch_reconnect_pin.main(argv) == 0
    assert _four_nets(path) == [target, *before[1:]]


def _offset_rail(lib, rail="VBUS"):
    """GND becomes *rail*, whose pin is 2.54 mm off the symbol's origin. R2's
    VCC wire ends where that offset would put a new symbol's pin."""
    text = POWER_SHEET.read_text().replace('"power:GND"', f'"{lib}:{rail}"')
    text = text.replace('"GND', f'"{rail}')
    pin = "(pin power_in line (at 0 0 270)"
    assert text.count(pin) == 1
    sch = SchemaSchematic(parse_string(text.replace(pin, "(pin power_in line (at 0 2.54 270)")))
    _move_symbol(sch, "#PWR02", 101.6, 63.5)
    _move_symbol(sch, "#PWR04", 127, 63.5)
    sch.add_wire((127, 40.64), (127, 38.1))
    sch.add_wire((127, 38.1), (101.6, 38.1))
    return sch


@pytest.mark.skipif(find_kicad_cli() is None, reason="kicad-cli not installed")
@pytest.mark.parametrize("lib", ["power", "kicad_tools_pwr"])
def test_reconnect_pin_does_not_reuse_a_rail_with_an_offset_pin(tmp_path, lib):
    before, after = _reconnect_nets(tmp_path, _offset_rail(lib), "VBUS")
    assert before == ["VCC", "VBUS", "VCC", "VBUS"]
    assert after == ["VBUS", *before[1:]]


@pytest.mark.skipif(find_kicad_cli() is None, reason="kicad-cli not installed")
@pytest.mark.parametrize(
    "change", [("(power)", "(power local)"), ("pin power_in", "pin passive")], ids=["local", "type"]
)
def test_reconnect_pin_does_not_reuse_a_definition_that_names_no_global_net(tmp_path, change):
    sch = _power_sheet()
    definition = sch.get_lib_symbol("power:GND").to_string().replace("GND", "VBUS")
    assert change[0] in definition
    sch.lib_symbols.append(parse_string(definition.replace(*change)))
    sch.invalidate_cache()
    before, after = _reconnect_nets(tmp_path, sch, "VBUS")
    assert after == ["VBUS", *before[1:]]


def test_reconnect_pin_refuses_when_no_rail_definition_is_usable(tmp_path, capsys):
    sch = _offset_rail("power")
    offset = sch.get_lib_symbol("power:VBUS").to_string()
    sch.lib_symbols.append(parse_string(offset.replace("power:VBUS", "kicad_tools_pwr:VBUS")))
    path = tmp_path / POWER_SHEET.name
    sch.save(path)
    before = path.read_bytes()
    argv = [str(path), "--ref", "R1", "--pin", "1", "--to-net", "VBUS"]
    assert sch_reconnect_pin.main(argv) == 1
    assert "power_in pin at its origin" in capsys.readouterr().err
    assert path.read_bytes() == before


@pytest.mark.skipif(find_kicad_cli() is None, reason="kicad-cli not installed")
def test_reconnect_pin_replaces_a_rail_that_kicad_ignores(tmp_path):
    """Older versions embedded rails without the flag. The pin is not on GND yet."""
    sch = _unflagged_gnd()
    rail = sch.get_symbol("#PWR01")._sexp
    rail.find_child("lib_id").set_atom(0, "power:GND")
    for prop in rail.find_children("property"):
        if prop.get_string(0) == "Value":
            prop.set_atom(1, "GND")
    before, after = _reconnect_nets(tmp_path, sch, "GND")
    assert before == ["Net-(R1-Pad1)", "GND", "VCC", "GND"]
    assert after == ["GND", *before[1:]]


TWO_SHEETS = REPO / "tests/fixtures/erc_two_sheet/power_driver_on_subsheet"


@pytest.mark.skipif(find_kicad_cli() is None, reason="kicad-cli not installed")
@pytest.mark.parametrize(
    ("scope", "r1_global", "r2_label"),
    [("local", True, False), ("global", True, False), ("local", False, False), (None, False, True)],
    ids=["local-and-label", "global-and-label", "local-elsewhere", "label-elsewhere"],
)
def test_reconnect_pin_keeps_the_link_between_local_and_global_names(
    tmp_path, scope, r1_global, r2_label
):
    """R1's stub has the only global VCC on the sheet. It links R2.1, which has
    a local VCC, to the parent sheet."""
    root = tmp_path / "h.kicad_sch"
    for name in ("h.kicad_sch", "h.kicad_pro"):
        (tmp_path / name).write_text((TWO_SHEETS / name).read_text())
    instance = re.search(r'\(path "(/[^"]+/[^"]+)"', (TWO_SHEETS / "sub.kicad_sch").read_text())
    assert instance is not None
    text = POWER_SHEET.read_text().replace('(project "board"', '(project "h"')
    text = re.sub(r'\(path "[^"]+"', f'(path "{instance[1]}"', text)
    if scope:
        text = text.replace('"power:VCC" (power)', f'"power:VCC" (power {scope})')
    sch = SchemaSchematic(parse_string(text.replace("power:VCC", "mylib:VCC")))
    if r1_global or not r2_label:
        sch.add_global_label("VCC", (101.6, 40.64))
    if not r1_global and not r2_label:  # R1 has the global name only
        sch.sexp.remove(sch.get_symbol("#PWR01")._sexp)
    if r2_label:
        sch.sexp.remove(sch.get_symbol("#PWR03")._sexp)
        sch.add_label("VCC", (127, 40.64))
    sub = tmp_path / "sub.kicad_sch"
    sch.save(sub)

    def nets():
        netlist = export_netlist(root, tmp_path / "h.net", fallback=False)
        pins = [("U1", "1"), ("R1", "1"), ("R1", "2"), ("R2", "1"), ("R2", "2")]
        return [netlist.get_net_by_pin(ref, pin).name for ref, pin in pins]

    assert nets() == ["VCC", "VCC", "GND", "VCC", "GND"]
    argv = [str(sub), "--ref", "R1", "--pin", "1", "--to-net", "NEWNET"]
    assert sch_reconnect_pin.main(argv) == 0
    assert nets() == ["VCC", "NEWNET", "GND", "VCC", "GND"]


@pytest.mark.skipif(find_kicad_cli() is None, reason="kicad-cli not installed")
@pytest.mark.parametrize("at_pin", [False, True], ids=["branch", "on-pin"])
@pytest.mark.parametrize(
    ("pin_type", "rail", "net"),
    [("power_out", True, "VCC"), ("power_out", False, None), ("power_in", False, "NEWNET")],
    ids=["driver-on-rail", "driver-alone", "rail-only"],
)
def test_pin_type_decides_whether_a_power_symbol_names_the_net(
    tmp_path, pin_type, rail, net, at_pin
):
    """A renamed driver whose Value is NEWNET does not put its pin on NEWNET."""
    text = (TWO_SHEETS / "sub.kicad_sch").read_text()
    text = text.replace("power:PWR_FLAG", "mine:DRIVER").replace("PWR_FLAG_0_0", "DRIVER_0_0")
    text = text.replace('"PWR_FLAG"', '"NEWNET"').replace("pin power_out", f"pin {pin_type}")
    sch = SchemaSchematic(parse_string(text))
    if at_pin:
        _move_symbol(sch, "#FLG01", 101.6, 46.99)
    if not rail:
        sch.sexp.remove(sch.get_symbol("#PWR02")._sexp)
    path = tmp_path / "sub.kicad_sch"
    sch.save(path)

    def kicad_net():
        netlist = export_netlist(path, tmp_path / "sub.net", fallback=False)
        return netlist.get_net_by_pin("R2", "1").name

    reported = sch_pin_map.resolve_pin_map(SchemaSchematic.load(path))["R2"]["pins"]["1"]["net"]
    if net is None:
        # Each tool makes up its own name for an unnamed net.
        assert kicad_net() == "Net-(R2-Pad1)"
        assert reported.startswith("_local_")
    else:
        assert kicad_net() == reported == net
    argv = [str(path), "--ref", "R2", "--pin", "1", "--to-net", "NEWNET"]
    assert sch_reconnect_pin.main(argv) == 0
    assert kicad_net() == "NEWNET"


def test_library_symbol_round_trip_keeps_the_power_flag():
    for flag, power in (("", None), ("(power)", ""), ("(power local)", "local")):
        symbol = LibrarySymbol.from_sexp(parse_string(f'(symbol "p:X" {flag})'))
        assert symbol.power == power
        assert LibrarySymbol.from_sexp(symbol.to_sexp_node()).power == power


@pytest.mark.parametrize(("lib_id", "warns"), [("PWR_FLAG_lib:VCC", True), ("x:PWR_FLAG", False)])
def test_preflight_identifies_the_driver_flag_by_symbol_name(tmp_path, lib_id, warns):
    path = tmp_path / POWER_SHEET.name
    path.write_text(POWER_SHEET.read_text().replace("power:VCC", lib_id))
    issues = sch_preflight.check_power_flags(str(path))
    assert [issue.category for issue in issues] == (["power_flag"] if warns else [])


def _flag_on_pin(tmp_path, value, *, label=False, lib="mylib"):
    """Place a driver flag directly on R2.1, ahead of VCC in both trace and file order."""
    source = REPO / "tests/fixtures/erc_two_sheet/power_driver_on_subsheet/sub.kicad_sch"
    sch = SchemaSchematic(
        parse_string(source.read_text().replace("power:PWR_FLAG", f"{lib}:PWR_FLAG"))
    )
    sch.sexp.remove(sch.sexp.find_children("wire")[1])  # old flag branch
    sch.sexp.remove(sch.sexp.find_child("junction"))
    _move_symbol(sch, "#FLG01", 101.6, 46.99)
    for prop in sch.get_symbol("#FLG01")._sexp.find_children("property"):
        if prop.get_string(0) == "Value":
            prop.set_atom(1, value)
    rail = sch.get_symbol("#PWR02")._sexp
    sch.sexp.remove(rail)
    if label:
        sch.add_label("VCC", (101.6, 40.64))
    else:
        sch.sexp.append(rail)
    path = tmp_path / source.name
    sch.save(path)
    return path


@pytest.mark.parametrize("value", ["PWR_FLAG", "NEWNET"])
@pytest.mark.parametrize("label", [False, True], ids=["rail", "label"])
def test_reconnect_pin_ignores_flag_on_existing_net(tmp_path, capsys, value, label):
    path = _flag_on_pin(tmp_path, value, label=label)
    before = path.read_bytes()
    argv = [str(path), "--ref", "R2", "--pin", "1", "--to-net", "VCC"]
    assert sch_reconnect_pin.main(argv) == 0
    assert "Pin already connected to VCC" in capsys.readouterr().out
    assert path.read_bytes() == before
    pin_map = sch_pin_map.resolve_pin_map(SchemaSchematic.load(path))
    assert pin_map["R2"]["pins"]["1"]["net"] == "VCC"


@pytest.mark.skipif(find_kicad_cli() is None, reason="kicad-cli not installed")
@pytest.mark.parametrize(("lib", "target"), [("mylib", "NEWNET"), ("power", "PWR_FLAG")])
def test_reconnect_pin_to_flag_value_still_changes_the_net(tmp_path, lib, target):
    path = _flag_on_pin(tmp_path, target, lib=lib)
    before = export_netlist(path, tmp_path / "before.net", fallback=False)
    assert before.get_net_by_pin("R2", "1").name == "VCC"
    argv = [str(path), "--ref", "R2", "--pin", "1", "--to-net", target]
    assert sch_reconnect_pin.main(argv) == 0
    after = export_netlist(path, tmp_path / "after.net", fallback=False)
    assert after.get_net_by_pin("R2", "1").name == target


def test_reconnect_pin_reads_the_net_from_the_symbol_value(tmp_path, capsys):
    """A power symbol drives the net named by its Value, not by its library
    symbol: reconnecting to that net is a no-op."""
    path = _renamed(tmp_path, POWER_SHEET, "power")
    text = path.read_text()
    assert text.count('(property "Value" "VCC"') == 3  # definition + two placements
    path.write_text(text.replace('(property "Value" "VCC"', '(property "Value" "VBUS"'))
    before = path.read_text()
    argv = [str(path), "--ref", "R1", "--pin", "1", "--to-net", "VBUS"]
    assert sch_reconnect_pin.main(argv) == 0
    assert "Pin already connected to VBUS" in capsys.readouterr().out
    assert path.read_text() == before


def test_schematic_is_power_symbol_reads_the_library_flag(tmp_path):
    sch = SchemaSchematic.load(_renamed(tmp_path, POWER_SHEET, "mylib"))
    by_ref = {s.reference: s for s in sch.symbols}
    assert {ref for ref, s in by_ref.items() if sch.is_power_symbol(s)} == {
        "#PWR01",
        "#PWR02",
        "#PWR03",
        "#PWR04",
    }
    # The embedded definition decides, not the ``#`` reference or the library.
    flagless = tmp_path / "flagless.kicad_sch"
    flagless.write_text(sch.path.read_text().replace('"mylib:VCC" (power)', '"mylib:VCC"'))
    sch = SchemaSchematic.load(flagless)
    assert {s.reference for s in sch.symbols if sch.is_power_symbol(s)} == {"#PWR02", "#PWR04"}


def test_lib_symbol_lookup_matches_get_lib_symbol_and_follows_edits(tmp_path):
    sch = SchemaSchematic.load(_renamed(tmp_path, POWER_SHEET, "power"))
    lookup = sch.lib_symbol_lookup
    for name in ("power:VCC", "power:GND", "local:R", "R_1_1", "power:+5V"):
        assert lookup(name) is sch.get_lib_symbol(name)
    assert lookup("power:+5V") is None

    sch.embed_lib_symbol(make_power_symbol("+5V"))
    assert sch.lib_symbol_lookup("power:+5V") is sch.get_lib_symbol("power:+5V") is not None

    sch.lib_symbols.remove(sch.get_lib_symbol("power:+5V"))
    sch.invalidate_cache()
    assert sch.lib_symbol_lookup("power:+5V") is None


def test_label_power_symbol_takes_a_lookup():
    doc = parse_string(
        '(kicad_sch (lib_symbols (symbol "mylib:VCC" (power)) (symbol "mylib:Logo"))'
        ' (symbol (lib_id "mylib:VCC") (at 10 20 0) (property "Reference" "PWR7")'
        ' (property "Value" "VBUS"))'
        ' (symbol (lib_id "mylib:Logo") (at 0 0 0) (property "Reference" "#LOGO1")))'
    )
    lookup = lookup_from_nodes(doc.find("lib_symbols").find_all("symbol"))
    flagged, logo = doc.find_children("symbol")
    parsed = LabelPowerSymbol.from_symbol_sexp(flagged, lookup)
    assert parsed is not None
    assert (parsed.lib_id, parsed.value, parsed.position) == ("mylib:VCC", "VBUS", (10.0, 20.0))
    assert LabelPowerSymbol.from_symbol_sexp(logo, lookup) is None
    # Without a lookup only the stock prefixes and a ``#`` reference identify one.
    assert LabelPowerSymbol.from_symbol_sexp(flagged) is None
