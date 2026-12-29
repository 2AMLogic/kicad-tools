"""Multi-unit no-connect sentinels in label LVS (issue #11987).

KiCad names the pad of an unconnected schematic pin
``unconnected-(<REF>-<PINNAME>-Pad<PAD>)``.  For a **multi-unit** symbol it
spells the reference with the owning unit's letter: pin 7 of unit B is
``unconnected-(U1B-TEST-Pad7)``, pin 2 of unit A is
``unconnected-(U1A-B-Pad2)``, and the netlist lists one such net per placed
unit's copy of a unit-0 (common) pin.  An unnamed pin (``~``) and every pin
of a single-unit symbol keep the unsuffixed form.

``compare_pin_bindings`` used to recognize only the unsuffixed form, so a
two-unit part reported a label-LVS mismatch on every no-connect pin while
its copper LVS was clean.  It now reads the units the schematic places on
each pin (:func:`kicad_tools.lvs.board_lvs._schematic_unit_suffixes`) and
honours a letter only for a unit that owns the pin.

Every net name in this module was confirmed with ``kicad-cli sch export
netlist`` (KiCad 10.0.9) on the fixture built by :func:`_write_design`::

    unconnected-(U1A-A1-Pad1)     U1 pin 1  (unit A, no-connect flag)
    unconnected-(U1A-B-Pad2)      U1 pin 2  (unit A, no-connect flag)
    unconnected-(U1B-TEST-Pad7)   U1 pin 7  (unit B, no-connect flag)
    unconnected-(U1-Pad8)         U1 pin 8  (unit B, unnamed, flagged)
    unconnected-(U1A-VCC-Pad9)    U1 pin 9  (common, unit A's copy)
    unconnected-(U1B-VCC-Pad9)    U1 pin 9  (common, unit B's copy)
    unconnected-(U2-EN-Pad1)      U2 pin 1  (single-unit, no-connect flag)
    /DOUT                         U1 pin 6, U2 pin 2

The same child sheet placed twice annotates its second placement ``U11``
and spells its units ``U11A``/``U11B`` (``unconnected-(U11B-TEST-Pad7)``).

The project's subpart-ID settings do not change these spellings (probed:
``subpart_first_id`` is ignored by the exporter).

A unit with a custom display name (``(unit_name "PortX")`` on its unit
sub-symbol) is spelled with that name **instead of** its letter
(``unconnected-(U1PortX-A1-Pad1)``; issue #12008), verbatim even when it
holds spaces or ``/``.  An unnamed unit of the same part keeps its letter.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from kicad_tools.lvs import board_lvs
from kicad_tools.lvs.board_lvs import (
    _is_nc_sentinel,
    _schematic_pin_to_net,
    _schematic_unit_suffixes,
    _unit_suffix,
    compare_netlists,
    compare_pin_bindings,
)

# --------------------------------------------------------------------------
# Fixture: a two-unit U1 and a single-unit U2 on one root sheet
# --------------------------------------------------------------------------


def _pin(num: str, name: str, x: float, y: float, angle: int, ptype: str = "input") -> str:
    return (
        f"(pin {ptype} line (at {x} {y} {angle}) (length 2.54) "
        f'(name "{name}" (effects (font (size 1.27 1.27)))) '
        f'(number "{num}" (effects (font (size 1.27 1.27)))))'
    )


# Two-unit symbol.  Unit 0 holds the common pin 9; unit A pins 1 and 2; unit
# B pins 6, 7 and 8.  Pin 8 is unnamed ("~").
_DUAL_LIB = (
    '(symbol "Test:DUAL" (in_bom yes) (on_board yes)'
    ' (property "Reference" "U" (at 0 10 0)) (property "Value" "DUAL" (at 0 -10 0))'
    f' (symbol "DUAL_0_1" {_pin("9", "VCC", 0, -7.62, 0, "power_in")})'
    f' (symbol "DUAL_1_1" {_pin("1", "A1", -7.62, 2.54, 0)} {_pin("2", "B", -7.62, 0, 0)})'
    f' (symbol "DUAL_2_1" {_pin("6", "OUT", 7.62, -2.54, 180, "output")}'
    f" {_pin('7', 'TEST', -7.62, 3.81, 0)} {_pin('8', '~', -7.62, 1.27, 0)}))"
)

# Single-unit symbol: every pin is tagged unit 0.  Pin 1 is no-connect, pin 2
# joins U1's OUT on /DOUT (a connected control on a part with an NC pad).
_SINGLE_LIB = (
    '(symbol "Test:SINGLE" (in_bom yes) (on_board yes)'
    ' (property "Reference" "U" (at 0 10 0)) (property "Value" "SINGLE" (at 0 -10 0))'
    f' (symbol "SINGLE_0_1" {_pin("1", "EN", -7.62, 0, 0)}'
    f" {_pin('2', 'IN', -7.62, 2.54, 0)}))"
)

_ROOT_UUID = "00000000-0000-4000-8000-000000000100"
_ROOT_PATH = f"/{_ROOT_UUID}"
_SHEET_A_PATH = "/58150012-0000-4000-8000-000000005815/58150013-0000-4000-8000-000000005815"
_SHEET_B_PATH = "/58150012-0000-4000-8000-000000005815/58150014-0000-4000-8000-000000005815"


def _placed(
    lib_id: str,
    unit: int,
    y: float,
    ref: str,
    uuid_suffix: str,
    placements: tuple[tuple[str, str | None], ...] = ((_ROOT_PATH, None),),
) -> str:
    """One placed symbol unit; ``placements`` are ``(instance path, renamed ref)``."""
    instances = " ".join(
        f'(path "{path}" (reference "{rename or ref}") (unit {unit}))'
        for path, rename in placements
    )
    return (
        f'(symbol (lib_id "{lib_id}") (at 100 {y} 0) (unit {unit}) (in_bom yes) (on_board yes)'
        f' (uuid "00000000-0000-4000-8000-0000000001{uuid_suffix}")'
        f' (property "Reference" "{ref}" (at 0 0 0)) (property "Value" "x" (at 0 0 0))'
        f' (instances (project "dual" {instances})))'
    )


def _nc(x: float, y: float) -> str:
    return f"(no_connect (at {x} {y}))"


def _wire(x1: float, y1: float, x2: float, y2: float) -> str:
    return f"(wire (pts (xy {x1} {y1}) (xy {x2} {y2})))"


def _label(text: str, x: float, y: float) -> str:
    return (
        f'(label "{text}" (at {x} {y} 0) (effects (font (size 1.27 1.27)) (justify left bottom)))'
    )


# Sheet positions of each pin's connection point (library Y is up, sheet Y
# is down): sheet = (100 + lib_x, symbol_y - lib_y).
#
#   U1 unit A at (100, 100): pin 1 (92.38, 97.46), pin 2 (92.38, 100),
#                             common pin 9 (100, 107.62)
#   U1 unit B at (100, 140): pin 7 (92.38, 136.19), pin 8 (92.38, 138.73),
#                             pin 6 (107.62, 142.54), common pin 9 (100, 147.62)
#   U2 at (100, 180):        pin 1 (92.38, 180), pin 2 (92.38, 177.46)
_UNIT_A = (
    "Test:DUAL",
    1,
    100,
    "U1",
    "01",
    [_nc(92.38, 97.46), _nc(92.38, 100), _nc(100, 107.62)],
    [],
)
_UNIT_B = (
    "Test:DUAL",
    2,
    140,
    "U1",
    "02",
    [_nc(92.38, 136.19), _nc(92.38, 138.73), _nc(100, 147.62)],
    [_wire(107.62, 142.54, 120, 142.54), _label("DOUT", 120, 142.54)],
)
_SINGLE = (
    "Test:SINGLE",
    1,
    180,
    "U2",
    "03",
    [_nc(92.38, 180)],
    [_wire(92.38, 177.46, 80, 177.46), _label("DOUT", 80, 177.46)],
)


def _dual_lib_named(unit_names: dict[str, str]) -> str:
    """``_DUAL_LIB`` with ``(unit_name ...)`` on each given unit sub-symbol."""
    lib = _DUAL_LIB
    for sub_symbol, name in unit_names.items():
        opening = f'(symbol "{sub_symbol}" '
        assert opening in lib
        lib = lib.replace(opening, f'{opening}(unit_name "{name}") ')
    return lib


def _write_schematic(
    path: Path,
    *,
    dual_lib: str = _DUAL_LIB,
    with_unit_b: bool = True,
    with_u2: bool = True,
    placements: tuple[tuple[str, str | None], ...] = ((_ROOT_PATH, None),),
    uuid: str = _ROOT_UUID,
) -> Path:
    """Write a sheet holding U1 unit A, optionally unit B and the single-unit U2.

    ``placements`` lists the ``(instance path, renamed reference)`` pairs each
    symbol's ``(instances ...)`` block records, so a sheet file placed twice
    can carry the second placement's designator (issue #5815).
    """
    parts = [_UNIT_A] + ([_UNIT_B] if with_unit_b else []) + ([_SINGLE] if with_u2 else [])
    symbols = [_placed(*part[:5], placements) for part in parts]
    flags = [flag for part in parts for flag in part[5]]
    wiring = [item for part in parts for item in part[6]]
    path.write_text(
        f'(kicad_sch (version 20250114) (generator "test") (uuid "{uuid}") (paper "A3")\n'
        f"(lib_symbols {dual_lib} {_SINGLE_LIB})\n" + "\n".join(symbols + flags + wiring) + "\n)\n"
    )
    return path


def _pad(num: str, net: str | None) -> str:
    binding = f' (net {num} "{net}")' if net is not None else ""
    return f'(pad "{num}" smd rect (at 0 0) (size 1 1) (layers "F.Cu"){binding})'


def _write_board(path: Path, footprints: dict[str, dict[str, str | None]]) -> Path:
    body = "\n".join(
        f'(footprint "Test:X" (layer "F.Cu") (property "Reference" "{ref}") '
        + " ".join(_pad(num, net) for num, net in pads.items())
        + ")"
        for ref, pads in footprints.items()
    )
    path.write_text(f'(kicad_pcb (version 20240108) (generator "test")\n{body}\n)\n')
    return path


# The board exactly as KiCad's "Update PCB from Schematic" writes it.
_KICAD_NCS = {
    "1": "unconnected-(U1A-A1-Pad1)",
    "2": "unconnected-(U1A-B-Pad2)",
    "6": "/DOUT",
    "7": "unconnected-(U1B-TEST-Pad7)",
    "8": "unconnected-(U1-Pad8)",
    "9": "unconnected-(U1A-VCC-Pad9)",
}
_KICAD_U2 = {"1": "unconnected-(U2-EN-Pad1)", "2": "/DOUT"}


def _write_kicad_board(path: Path, **overrides: str) -> Path:
    """The KiCad board, with pad nets replaced by ``REF_pad="NET"`` keys."""
    u1 = dict(_KICAD_NCS)
    u2 = dict(_KICAD_U2)
    for key, net in overrides.items():
        ref, pad = key.split("_")
        (u1 if ref == "U1" else u2)[pad] = net
    return _write_board(path, {"U1": u1, "U2": u2})


@pytest.fixture
def design(tmp_path: Path) -> tuple[Path, Path]:
    schematic = _write_schematic(tmp_path / "dual.kicad_sch")
    return schematic, _write_kicad_board(tmp_path / "dual.kicad_pcb")


# --------------------------------------------------------------------------
# The reported defect: KiCad's unit-suffixed sentinels on a two-unit part
# --------------------------------------------------------------------------


def test_schematic_side_sees_every_nc_pin_as_floating(design: tuple[Path, Path]) -> None:
    """The schematic contributes ``None`` for each NC pin and ``/DOUT`` for the rest."""
    sch_path, _ = design
    assert _schematic_pin_to_net(sch_path) == {
        ("U1", "1"): None,
        ("U1", "2"): None,
        ("U1", "6"): "/DOUT",
        ("U1", "7"): None,
        ("U1", "8"): None,
        ("U1", "9"): None,
        ("U2", "1"): None,
        ("U2", "2"): "/DOUT",
    }


def test_unit_suffixes_come_from_the_placed_units(design: tuple[Path, Path]) -> None:
    """Pin ownership: unit A's pins, unit B's pins, both copies of the common pin.

    The unnamed pin 8 is absent: KiCad spells its sentinel without a letter.
    """
    sch_path, _ = design
    assert _schematic_unit_suffixes(sch_path) == {
        ("U1", "1"): frozenset({"A"}),
        ("U1", "2"): frozenset({"A"}),
        ("U1", "6"): frozenset({"B"}),
        ("U1", "7"): frozenset({"B"}),
        ("U1", "9"): frozenset({"A", "B"}),
    }


def test_two_unit_part_passes_label_lvs_with_kicads_nc_names(design: tuple[Path, Path]) -> None:
    """The acceptance case: unit A, unit B, the unnamed pin and a single-unit part.

    Before issue #11987 every unit-suffixed sentinel mismatched; only the
    unnamed pin 8 compared clean.  The connected ``/DOUT`` net on unit B's
    pin 6 is the positive connectivity control on the same component.
    """
    sch_path, pcb_path = design
    result = compare_netlists(sch_path, pcb_path)
    assert result.clean is True
    assert result.mismatches == ()
    assert result.vacuous is False


def test_board_only_footprint_and_multi_unit_sentinels(design: tuple[Path, Path]) -> None:
    sch_path, pcb_path = design
    board = pcb_path.read_text().rstrip().removesuffix(")")
    pcb_path.write_text(
        board + '(footprint "Test:TP" (layer "F.Cu") (attr board_only) '
        '(property "Reference" "TP1") ' + _pad("1", "/DOUT") + "))"
    )
    assert compare_netlists(sch_path, pcb_path).clean


@pytest.mark.parametrize("letter", ["A", "B"])
def test_common_pin_accepts_either_placed_units_letter(tmp_path: Path, letter: str) -> None:
    """KiCad's netlist lists one NC net per placed unit's copy of a common pin.

    Both ``unconnected-(U1A-VCC-Pad9)`` and ``unconnected-(U1B-VCC-Pad9)``
    name U1 pad 9 alone, so whichever copy reaches the pad is that pad's own
    sentinel.
    """
    sch_path = _write_schematic(tmp_path / "dual.kicad_sch")
    pcb_path = _write_kicad_board(
        tmp_path / "dual.kicad_pcb", U1_9=f"unconnected-(U1{letter}-VCC-Pad9)"
    )
    assert compare_netlists(sch_path, pcb_path).clean is True


@pytest.mark.parametrize("letter", ["C", "AA"])
def test_common_pin_rejects_a_letter_no_unit_owns(tmp_path: Path, letter: str) -> None:
    sch_path = _write_schematic(tmp_path / "dual.kicad_sch")
    pcb_path = _write_kicad_board(
        tmp_path / "dual.kicad_pcb", U1_9=f"unconnected-(U1{letter}-VCC-Pad9)"
    )
    result = compare_netlists(sch_path, pcb_path)
    assert [(m.ref, m.pad) for m in result.mismatches] == [("U1", "9")]


def test_unnamed_pin_keeps_the_unsuffixed_sentinel(tmp_path: Path) -> None:
    """KiCad gives an unnamed pin no unit letter, even on a multi-unit part.

    Only ``unconnected-(U1-Pad8)`` is its sentinel; any letter is foreign,
    including one for the unit (B) that actually draws the pin.
    """
    sch_path = _write_schematic(tmp_path / "dual.kicad_sch")
    good = _write_kicad_board(tmp_path / "good.kicad_pcb")
    assert compare_netlists(sch_path, good).clean is True
    for bad_name in ("unconnected-(U1B--Pad8)", "unconnected-(U1B-TEST-Pad8)"):
        bad = _write_kicad_board(tmp_path / "bad.kicad_pcb", U1_8=bad_name)
        result = compare_netlists(sch_path, bad)
        assert [(m.ref, m.pad) for m in result.mismatches] == [("U1", "8")]
        assert result.mismatches[0].pcb_net == bad_name


# --------------------------------------------------------------------------
# Narrow matching: everything that is not this pad's own sentinel fails
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("ref", "pad", "override"),
    [
        ("U1", "7", "unconnected-(U1C-TEST-Pad7)"),  # nonexistent unit
        ("U1", "7", "unconnected-(U1A-TEST-Pad7)"),  # unit A does not own pin 7
        ("U1", "7", "unconnected-(U10B-TEST-Pad7)"),  # wrong reference, prefix collision
        ("U1", "7", "unconnected-(U2B-TEST-Pad7)"),  # wrong reference
        ("U1", "7", "unconnected-(U1B-TEST-Pad8)"),  # another pad
        ("U1", "7", "unconnected-(U1B-TEST-Pad17)"),  # Pad7 must not prefix-match Pad17
        ("U1", "7", "unconnected-(U1B-TEST-Pad7))"),  # trailing junk
        ("U1", "7", "unconnected-(U1B-TEST-Pad7"),  # unterminated
        ("U1", "7", "/DOUT"),  # a real net against an NC pin
        ("U2", "1", "unconnected-(U2A-EN-Pad1)"),  # letter on a single-unit part
    ],
    ids=[
        "unit-c",
        "unit-a-on-unit-b-pin",
        "ref-u10",
        "ref-u2",
        "other-pad",
        "pad17",
        "trailing",
        "unterminated",
        "real-net-on-nc",
        "single-unit-letter",
    ],
)
def test_foreign_sentinels_still_mismatch(
    tmp_path: Path, ref: str, pad: str, override: str
) -> None:
    """Each substitution is a genuine anomaly and must survive as its own record."""
    sch_path = _write_schematic(tmp_path / "dual.kicad_sch")
    pcb_path = _write_kicad_board(tmp_path / "dual.kicad_pcb", **{f"{ref}_{pad}": override})
    result = compare_netlists(sch_path, pcb_path)
    assert result.clean is False
    assert result.vacuous is False
    assert [(m.ref, m.pad) for m in result.mismatches] == [(ref, pad)]
    assert result.mismatches[0].pcb_net == override


def test_real_schematic_net_over_nc_still_mismatches(tmp_path: Path) -> None:
    """The collapse must not mask a genuine open (the nc_sentinel contract).

    A suffixed sentinel on a pin the schematic wires to ``/DOUT`` normalizes
    to ``None`` on the PCB side, and the non-``None`` schematic side keeps
    the mismatch.
    """
    sch_path = _write_schematic(tmp_path / "dual.kicad_sch")
    pcb_path = _write_kicad_board(tmp_path / "dual.kicad_pcb", U1_6="unconnected-(U1B-OUT-Pad6)")
    result = compare_netlists(sch_path, pcb_path)
    assert [(m.ref, m.pad) for m in result.mismatches] == [("U1", "6")]
    assert result.mismatches[0].schematic_net == "/DOUT"
    assert result.mismatches[0].pcb_net is None  # normalized: the pad is physically NC


def test_unit_b_letter_mismatches_when_only_unit_a_is_placed(tmp_path: Path) -> None:
    """A pin of an unplaced unit has no unit evidence, so ``U1B`` is foreign.

    Unit A's own pins (including its copy of the common pin 9) still pass.
    """
    sch_path = _write_schematic(tmp_path / "dual.kicad_sch", with_unit_b=False)
    assert _schematic_unit_suffixes(sch_path) == {
        ("U1", "1"): frozenset({"A"}),
        ("U1", "2"): frozenset({"A"}),
        ("U1", "9"): frozenset({"A"}),
    }
    u1 = {pad: net for pad, net in _KICAD_NCS.items() if pad in ("1", "2", "9")}
    good = _write_board(tmp_path / "good.kicad_pcb", {"U1": u1, "U2": dict(_KICAD_U2)})
    assert compare_netlists(sch_path, good).clean is True

    u1["7"] = "unconnected-(U1B-TEST-Pad7)"
    bad = _write_board(tmp_path / "bad.kicad_pcb", {"U1": u1, "U2": dict(_KICAD_U2)})
    result = compare_netlists(sch_path, bad)
    assert [(m.ref, m.pad) for m in result.mismatches] == [("U1", "7")]


def test_all_nc_two_unit_board_keeps_its_per_pad_diff(tmp_path: Path) -> None:
    """Unit-suffixed sentinels are raw evidence, so the vacuity guard stays off.

    A board whose only bound pads carry NC sentinels is compared pad by pad
    (``test_board_lvs_vacuous.py``); the suffixed spelling must not change
    that, and the genuine opens on U1.6 and U2.2 keep their own records.
    """
    sch_path = _write_schematic(tmp_path / "dual.kicad_sch")
    pcb_path = _write_kicad_board(
        tmp_path / "dual.kicad_pcb",
        U1_6="unconnected-(U1B-OUT-Pad6)",
        U2_2="unconnected-(U2-IN-Pad2)",
    )
    result = compare_netlists(sch_path, pcb_path)
    assert result.vacuous is False
    assert {(m.ref, m.pad) for m in result.mismatches} == {("U1", "6"), ("U2", "2")}


# --------------------------------------------------------------------------
# Repeated sheet placements: the unit map follows the per-placement reference
# --------------------------------------------------------------------------


def _sheet(name: str, uuid: str) -> str:
    return (
        f'(sheet (at 50 30) (size 30 20) (uuid "{uuid}")'
        f' (property "Sheetname" "{name}" (at 50 29 0))'
        ' (property "Sheetfile" "dual_child.kicad_sch" (at 50 51 0)))'
    )


def _write_repeated(tmp_path: Path) -> Path:
    """Place one two-unit child sheet twice; the second placement is ``U11``."""
    _write_schematic(
        tmp_path / "dual_child.kicad_sch",
        with_u2=False,
        uuid="58150000-0000-4000-8000-000000005815",
        placements=((_SHEET_A_PATH, None), (_SHEET_B_PATH, "U11")),
    )
    root = tmp_path / "dual_root.kicad_sch"
    root.write_text(
        f'(kicad_sch (version 20250114) (generator "test")'
        f' (uuid "58150012-0000-4000-8000-000000005815") (paper "A3")\n'
        "(lib_symbols)\n"
        f"{_sheet('MCU_A', '58150013-0000-4000-8000-000000005815')}\n"
        f"{_sheet('MCU_B', '58150014-0000-4000-8000-000000005815')}\n)\n"
    )
    return root


def test_repeated_sheet_placements_map_units_under_their_own_reference(tmp_path: Path) -> None:
    """``MCU_B``'s part is ``U11``, so its units are keyed ``("U11", pad)``.

    The unit map must use the per-placement designators
    ``_schematic_pin_to_net`` keys its pins by, or the second placement's
    pads would look up ``U1``'s units (issue #5815's failure mode again).
    """
    root = _write_repeated(tmp_path)
    units = _schematic_unit_suffixes(root)
    assert {ref for ref, _ in units} == {"U1", "U11"}
    assert units[("U11", "7")] == frozenset({"B"})
    assert units[("U11", "2")] == frozenset({"A"})
    assert units[("U11", "9")] == frozenset({"A", "B"})
    assert {ref for ref, _ in _schematic_pin_to_net(root)} == {"U1", "U11"}

    u1 = dict(_KICAD_NCS, **{"6": "/MCU_A/DOUT"})
    # KiCad annotates the second placement U11 and spells its units U11A/U11B
    # (kicad-cli 10.0.9 on this very fixture).
    u11 = {pad: net.replace("U1", "U11").replace("/MCU_A/", "/MCU_B/") for pad, net in u1.items()}
    board = _write_board(tmp_path / "dual.kicad_pcb", {"U1": u1, "U11": u11})
    assert compare_netlists(root, board).clean is True

    u11["7"] = "unconnected-(U1B-TEST-Pad7)"  # the other placement's sentinel
    board = _write_board(tmp_path / "swap.kicad_pcb", {"U1": u1, "U11": u11})
    result = compare_netlists(root, board)
    assert [(m.ref, m.pad) for m in result.mismatches] == [("U11", "7")]


# --------------------------------------------------------------------------
# Custom unit names replace the letter (issue #12008)
# --------------------------------------------------------------------------

# ``unit_name`` per sub-symbol -> the suffix KiCad 10.0.9 spells for unit A's
# and unit B's pins (``kicad-cli sch export netlist`` on these fixtures).
_NAMINGS = {
    "both": ({"DUAL_1_1": "PortX", "DUAL_2_1": "Aux"}, "PortX", "Aux"),
    "unit-a-only": ({"DUAL_1_1": "PortX"}, "PortX", "B"),
    "unit-b-only": ({"DUAL_2_1": "Aux"}, "A", "Aux"),
    "space-and-slash": ({"DUAL_1_1": "Port X", "DUAL_2_1": "A/B"}, "Port X", "A/B"),
    "empty-name": ({"DUAL_1_1": ""}, "A", "B"),
    "common-unit-named": ({"DUAL_0_1": "Com"}, "A", "B"),
    "swapped-letters": ({"DUAL_1_1": "B", "DUAL_2_1": "A"}, "B", "A"),
}


def _named_ncs(a: str, b: str, common: str) -> dict[str, str]:
    """U1's board pads with unit suffixes ``a``/``b``, and ``common`` on pad 9."""
    return {
        "1": f"unconnected-(U1{a}-A1-Pad1)",
        "2": f"unconnected-(U1{a}-B-Pad2)",
        "6": "/DOUT",
        "7": f"unconnected-(U1{b}-TEST-Pad7)",
        "8": "unconnected-(U1-Pad8)",
        "9": f"unconnected-(U1{common}-VCC-Pad9)",
    }


@pytest.mark.parametrize(("unit_names", "a", "b"), _NAMINGS.values(), ids=_NAMINGS.keys())
def test_custom_unit_names_replace_the_letter(
    tmp_path: Path, unit_names: dict[str, str], a: str, b: str
) -> None:
    sch_path = _write_schematic(tmp_path / "dual.kicad_sch", dual_lib=_dual_lib_named(unit_names))
    assert _schematic_unit_suffixes(sch_path) == {
        ("U1", "1"): frozenset({a}),
        ("U1", "2"): frozenset({a}),
        ("U1", "6"): frozenset({b}),
        ("U1", "7"): frozenset({b}),
        ("U1", "9"): frozenset({a, b}),
    }
    for common in (a, b):  # either placed unit's copy of the common pin
        u1 = _named_ncs(a, b, common)
        board = _write_board(tmp_path / "dual.kicad_pcb", {"U1": u1, "U2": dict(_KICAD_U2)})
        result = compare_netlists(sch_path, board)
        assert result.clean is True
        assert result.vacuous is False


@pytest.mark.parametrize(
    ("pad", "override"),
    [
        ("1", "unconnected-(U1A-A1-Pad1)"),  # the letter a named unit no longer has
        ("1", "unconnected-(U1Aux-A1-Pad1)"),  # unit B's name on unit A's pin
        ("7", "unconnected-(U1PortX-TEST-Pad7)"),  # unit A's name on unit B's pin
        ("7", "unconnected-(U1Other-TEST-Pad7)"),  # no unit has this name
        ("7", "unconnected-(U1Au-TEST-Pad7)"),  # prefix of the name
        ("9", "unconnected-(U1B-VCC-Pad9)"),  # letter on the common pin
        ("8", "unconnected-(U1Aux-Pad8)-Pad8)"),  # unnamed pin takes no name
    ],
)
def test_wrong_unit_names_still_mismatch(tmp_path: Path, pad: str, override: str) -> None:
    lib = _dual_lib_named({"DUAL_1_1": "PortX", "DUAL_2_1": "Aux"})
    sch_path = _write_schematic(tmp_path / "dual.kicad_sch", dual_lib=lib)
    u1 = _named_ncs("PortX", "Aux", "PortX") | {pad: override}
    board = _write_board(tmp_path / "dual.kicad_pcb", {"U1": u1, "U2": dict(_KICAD_U2)})
    result = compare_netlists(sch_path, board)
    assert [(m.ref, m.pad) for m in result.mismatches] == [("U1", pad)]
    assert result.mismatches[0].pcb_net == override


def test_unplaced_units_name_is_rejected(tmp_path: Path) -> None:
    lib = _dual_lib_named({"DUAL_1_1": "PortX", "DUAL_2_1": "Aux"})
    sch_path = _write_schematic(tmp_path / "dual.kicad_sch", with_unit_b=False, dual_lib=lib)
    u1 = {
        "1": "unconnected-(U1PortX-A1-Pad1)",
        "2": "unconnected-(U1PortX-B-Pad2)",
        "9": "unconnected-(U1Aux-VCC-Pad9)",
    }
    board = _write_board(tmp_path / "dual.kicad_pcb", {"U1": u1, "U2": dict(_KICAD_U2)})
    result = compare_netlists(sch_path, board)
    assert [(m.ref, m.pad) for m in result.mismatches] == [("U1", "9")]


@pytest.mark.parametrize(
    ("first", "second", "expected"),
    [("Std", "Alt", "Alt"), ("Std", "", "A"), ("", "Alt", "Alt"), ("Std", None, "Std")],
)
def test_last_body_style_name_in_file_order_wins(
    tmp_path: Path, first: str, second: str | None, expected: str
) -> None:
    """Unit A with two body styles, spelled as ``kicad-cli`` 10.0.9 spells it."""
    node = "" if second is None else f'(unit_name "{second}")'
    lib = _dual_lib_named({"DUAL_1_1": first})[:-1] + f' (symbol "DUAL_1_2" {node}))'
    sch_path = _write_schematic(tmp_path / "dual.kicad_sch", dual_lib=lib)
    assert _schematic_unit_suffixes(sch_path)[("U1", "1")] == frozenset({expected})


# --------------------------------------------------------------------------
# The comparator without schematic evidence: today's rule, unchanged
# --------------------------------------------------------------------------


def test_caller_without_unit_evidence_keeps_the_unsuffixed_rule() -> None:
    """``creepage.open_shunt`` passes bare pin maps; nothing may change for it.

    Only ``unconnected-(U1-TEST-Pad7)`` collapses there.  The letter form
    collapses exactly when the caller supplies that unit for the pin.
    """
    sch_map = {("U1", "7"): None}
    suffixed = {("U1", "7"): "unconnected-(U1B-TEST-Pad7)"}
    assert compare_pin_bindings(sch_map, suffixed).clean is False
    assert compare_pin_bindings(sch_map, suffixed, sch_unit_suffixes={}).clean is False
    assert (
        compare_pin_bindings(
            sch_map, suffixed, sch_unit_suffixes={("U1", "7"): frozenset({"B"})}
        ).clean
        is True
    )
    assert (
        compare_pin_bindings(
            sch_map, suffixed, sch_unit_suffixes={("U1", "7"): frozenset({"A"})}
        ).clean
        is False
    )
    # The unsuffixed form is accepted with or without unit evidence.
    plain = {("U1", "7"): "unconnected-(U1-TEST-Pad7)"}
    assert compare_pin_bindings(sch_map, plain).clean is True
    assert (
        compare_pin_bindings(
            sch_map, plain, sch_unit_suffixes={("U1", "7"): frozenset({"B"})}
        ).clean
        is True
    )


def test_missing_schematic_yields_no_units() -> None:
    """Hermetic callers monkeypatch the pin map and pass a path that does not exist."""
    assert _schematic_unit_suffixes("dummy.kicad_sch") == {}


@pytest.mark.parametrize(
    ("unit", "letter"), [(1, "A"), (2, "B"), (26, "Z"), (27, "AA"), (28, "AB"), (53, "BA")]
)
def test_unit_suffix_follows_kicads_letters(unit: int, letter: str) -> None:
    """KiCad 10.0.9 spells unit 27 ``AA``; the scheme is bijective base-26."""
    assert _unit_suffix(unit) == letter


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("unconnected-(U1-TEST-Pad7)", True),
        ("unconnected-(U1B-TEST-Pad7)", True),
        ("unconnected-(U1AB-TEST-Pad7)", False),
        ("unconnected-(U10B-TEST-Pad7)", False),
        ("unconnected-(U1B-TEST-Pad17)", False),
        ("unconnected-(U1B-TEST-Pad7))", False),
        ("Net-(U1B-TEST-Pad7)", False),
    ],
)
def test_is_nc_sentinel_matches_the_exact_pad_and_unit(name: str, expected: bool) -> None:
    assert _is_nc_sentinel(name, "U1", "7", ("B",)) is expected
    assert _is_nc_sentinel(name, "U1", "7") is (name == "unconnected-(U1-TEST-Pad7)")


def test_public_surface_is_untouched() -> None:
    """The comparator still accepts positional pin maps as before."""
    assert board_lvs.compare_pin_bindings({("R1", "1"): "VCC"}, {("R1", "1"): "VCC"}).clean
