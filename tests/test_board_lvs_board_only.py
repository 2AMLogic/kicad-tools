"""Label LVS and explicitly PCB-only footprints (issue #11989).

A footprint declared ``(attr board_only)`` with no schematic symbol (a plated
mounting hole tied to GND) has no schematic counterpart by design, so
:func:`compare_netlists` must not report its pads as missing from the
schematic.  Everything else about the pad stays as it was, and nothing but
that declaration plus the absent symbol grants the exemption.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from kicad_tools.cli.check_cmd import _lvs_subcheck
from kicad_tools.lvs.board_lvs import LVSMismatch, _pcb_pin_to_net, compare_netlists
from kicad_tools.lvs.copper_lvs import compare_copper_netlist
from kicad_tools.schematic.models.schematic import Schematic

_PCB_ONLY_ATTR = "(attr board_only exclude_from_pos_files exclude_from_bom)"
_EXCLUSIONS_ATTR = "(attr exclude_from_pos_files exclude_from_bom)"


def _write_sch(tmp_path: Path, symbols: dict[str, tuple[str, dict[str, str]]]) -> Path:
    """Write ``{ref: (lib_id, {pin: global net})}`` as a root schematic."""
    sch = Schematic(title="board_only LVS", project_name="board_only")
    for i, (ref, (lib_id, pins)) in enumerate(symbols.items()):
        symbol = sch.add_symbol(lib_id, x=50.8 + 25.4 * i, y=50.8, ref=ref, value=ref)
        for pin, net in pins.items():
            px, py = symbol.pin_position(pin)
            sch.add_wire((px, py), (px + 5.08, py))
            sch.add_global_label(net, px + 5.08, py)
    path = tmp_path / "board_only.kicad_sch"
    sch.write(path)
    return path


def _pad(number: str, net: str | None, x: float = 0) -> str:
    binding = f' (net "{net}")' if net else ""
    return f'(pad "{number}" smd rect (at {x} 0) (size 1 1) (layers "F.Cu"){binding})'


def _footprint(
    ref: str, pads: str, *, x: float = 10, attr: str = "", name: str = "Test:Terminal"
) -> str:
    return f'(footprint "{name}" (layer "F.Cu") (at {x} 10) (property "Reference" "{ref}") {attr} {pads})'


def _mount(
    attr: str = _PCB_ONLY_ATTR, *, ref: str = "MH1", pad: str = "1", net: str = "GND"
) -> str:
    return _footprint(ref, _pad(pad, net), x=30, attr=attr, name="Mechanical:Mount")


def _write_pcb(tmp_path: Path, *body: str) -> Path:
    path = tmp_path / "board_only.kicad_pcb"
    path.write_text("(kicad_pcb (version 20241229)\n" + "\n".join(body) + "\n)\n")
    return path


@pytest.fixture
def sch(tmp_path: Path) -> Path:
    """J1 pin 1 on GND, and no MH1 symbol."""
    return _write_sch(tmp_path, {"J1": ("Device:R", {"1": "GND"})})


_J1 = _footprint("J1", _pad("1", "GND"))


def test_board_only_pad_without_symbol_is_clean(tmp_path: Path, sch: Path) -> None:
    pcb = _write_pcb(tmp_path, _J1, _mount())

    assert compare_netlists(sch, pcb).clean
    assert _lvs_subcheck(sch, pcb).status == "PASSED"
    # The exemption lives in the comparison: the pad keeps its net binding.
    assert _pcb_pin_to_net(pcb)[("MH1", "1")] == "GND"


@pytest.mark.parametrize("attr", ["", _EXCLUSIONS_ATTR])
def test_footprint_without_board_only_is_reported(tmp_path: Path, sch: Path, attr: str) -> None:
    """Neither exclusion flags nor a mechanical-looking name exempt a pad."""
    pcb = _write_pcb(tmp_path, _J1, _mount(attr))

    assert compare_netlists(sch, pcb).mismatches == (LVSMismatch("MH1", "1", None, "GND"),)
    assert _lvs_subcheck(sch, pcb).status == "FAILED"


def test_reference_shared_with_ordinary_footprint_is_reported(tmp_path: Path, sch: Path) -> None:
    pcb = _write_pcb(tmp_path, _J1, _mount(), _mount(_EXCLUSIONS_ATTR))

    assert {(m.ref, m.pad) for m in compare_netlists(sch, pcb).mismatches} == {("MH1", "1")}


@pytest.mark.parametrize(
    ("lib_id", "pins", "pad", "expected_sch_net"),
    [
        # Symbol pin on another net.
        ("Device:R", {"1": "VCC"}, "1", "VCC"),
        # Symbol exists but has no pin with the pad's number.
        ("Device:R", {}, "3", None),
        # Symbol with no pins at all, so it is absent from the pin map.
        ("Mechanical:MountingHole", {}, "1", None),
    ],
    ids=["wrong-net", "pin-number-absent", "pinless-symbol"],
)
def test_board_only_footprint_with_a_symbol_stays_strict(
    tmp_path: Path, lib_id: str, pins: dict[str, str], pad: str, expected_sch_net: str | None
) -> None:
    sch = _write_sch(tmp_path, {"J1": ("Device:R", {"1": "GND"}), "MH1": (lib_id, pins)})
    pcb = _write_pcb(tmp_path, _J1, _mount(pad=pad))

    assert compare_netlists(sch, pcb).mismatches == (
        LVSMismatch("MH1", pad, expected_sch_net, "GND"),
    )


@pytest.mark.parametrize("with_mount", [False, True], ids=["no-mount", "board-only-mount"])
def test_board_only_pad_is_not_evidence_against_vacuity(
    tmp_path: Path, sch: Path, with_mount: bool
) -> None:
    body = [_footprint("J1", _pad("1", None))]
    if with_mount:
        body.append(_mount())

    result = compare_netlists(sch, _write_pcb(tmp_path, *body))

    assert result.vacuous
    assert not result.clean


def test_board_only_pad_still_shorts_in_copper_lvs(tmp_path: Path) -> None:
    """Tracks from GND and VCC meet only through the mounting pad."""
    sch = _write_sch(tmp_path, {"J1": ("Device:R", {"1": "GND", "2": "VCC"})})
    pcb = _write_pcb(
        tmp_path,
        '(net 1 "GND") (net 2 "VCC")',
        _footprint("J1", _pad("1", "GND", x=-5) + _pad("2", "VCC", x=5), x=20),
        '(footprint "Mechanical:Mount" (layer "F.Cu") (at 20 20) (property "Reference" "MH1") '
        f'{_PCB_ONLY_ATTR} (pad "1" thru_hole circle (at 0 0) (size 5 5) (drill 3.2) '
        '(layers "*.Cu" "*.Mask") (net 1 "GND")))',
        '(segment (start 15 10) (end 18 20) (width 0.5) (layer "F.Cu") (net 1))',
        '(segment (start 25 10) (end 22 20) (width 0.5) (layer "F.Cu") (net 2))',
    )

    copper = compare_copper_netlist(sch, pcb)

    assert not copper.clean
    assert {(m.kind, m.net_a, m.net_b) for m in copper.mismatches} == {("short", "GND", "VCC")}
