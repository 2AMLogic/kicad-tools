"""``validate_schematic`` resolves each sheet file's pin map once (issue #12060).

Ten rules read a sheet's pin map. Run together they share one resolution per
sheet *file*, while each still walks every *placement* and reports its own
findings and its own skipped sheets. A rule called on its own keeps resolving
per placement.

Fixture ``tests/fixtures/sheet_qualified_lvs/nested_repeat_root.kicad_sch``
has five placements of three files::

    root -> MID_A (nested_repeat_mid) -> LEAF (nested_repeat_leaf)
         -> MID_B (nested_repeat_mid) -> LEAF (nested_repeat_leaf)
"""

from __future__ import annotations

import copy
import shutil
from pathlib import Path

import pytest

from kicad_tools.cli import sch_pin_map
from kicad_tools.cli.sch_validate import (
    ValidationIssue,
    ValidationResult,
    check_boot0_pulldown,
    check_connector_pinout,
    check_fully_unconnected_components,
    check_i2c_pullups,
    check_matched_channel_symmetry,
    check_nrst_filter_cap,
    check_pin_net_semantic_mismatch,
    check_power_net_shorts,
    check_power_pin_polarity,
    check_swd_pin_routing,
    validate_schematic,
)
from tests._sch_sexp_builders import make_lib_symbol, make_symbol_instance

_SQ = Path(__file__).parent / "fixtures" / "sheet_qualified_lvs"
_NESTED = (
    "nested_repeat_root.kicad_sch",
    "nested_repeat_mid.kicad_sch",
    "nested_repeat_leaf.kicad_sch",
)
_NESTED_ROOT = str(_SQ / _NESTED[0])
_NESTED_FILES = 3
_NESTED_PLACEMENTS = 5

# The rules that read a pin map, in the order ``validate_schematic`` runs them.
_PIN_MAP_RULES = [
    ("connector_pinout", check_connector_pinout),
    ("pin_assignment", check_pin_net_semantic_mismatch),
    ("swd_routing", check_swd_pin_routing),
    ("power_short", check_power_net_shorts),
    ("power_polarity", check_power_pin_polarity),
    ("i2c_pullups", check_i2c_pullups),
    ("boot0_pulldown", check_boot0_pulldown),
    ("unconnected_component", check_fully_unconnected_components),
    ("nrst_filter", check_nrst_filter_cap),
    ("matched_channel_symmetry", check_matched_channel_symmetry),
]
_CATEGORIES = [category for category, _ in _PIN_MAP_RULES]

_FLOATING_R1 = "Fully unconnected component: R1 (10k) -- all pins are floating"


class _Resolver:
    """Stands in for ``resolve_pin_map``: counts calls and keeps what it returned."""

    def __init__(self, fail_calls: tuple[int, ...] = ()) -> None:
        self._real = sch_pin_map.resolve_pin_map
        self._fail_calls = fail_calls  # 1-based call numbers that raise
        self.calls = 0
        # (the map handed to the rules, a deep copy taken as it was returned)
        self.returned: list[tuple[dict, dict]] = []

    def __call__(self, schematic, ref_filter=None):
        self.calls += 1
        if self.calls in self._fail_calls:
            raise RuntimeError("resolver hiccup")
        pin_map = self._real(schematic, ref_filter)
        self.returned.append((pin_map, copy.deepcopy(pin_map)))
        return pin_map


@pytest.fixture
def resolver(monkeypatch):
    def install(fail_calls: tuple[int, ...] = ()) -> _Resolver:
        spy = _Resolver(fail_calls)
        monkeypatch.setattr(sch_pin_map, "resolve_pin_map", spy)
        return spy

    return install


def _pin_map_issues(result: ValidationResult) -> list[ValidationIssue]:
    return [issue for issue in result.issues if issue.category in _CATEGORIES]


def _independent_issues(root: str) -> list[ValidationIssue]:
    """What the ten rules report when each is called on its own, sharing nothing."""
    return [issue for _, rule in _PIN_MAP_RULES for issue in rule(root)]


# --- synthetic sheets --------------------------------------------------------

_PASSIVE_PINS = [("1", "~", "passive"), ("2", "~", "passive")]
_DAC_PINS = [("1", "OUTL", "output"), ("2", "OUTR", "output")]


def _part(ref: str, lib_id: str, pins: list, nets: tuple[str, ...], x: float) -> dict:
    return {"ref": ref, "lib_id": lib_id, "pins": pins, "nets": nets, "x": x}


def _shunt(ref: str, lib_id: str, net: str, x: float = 100.0) -> dict:
    """A two-pin passive from ``net`` to GND."""
    return _part(ref, lib_id, _PASSIVE_PINS, (net, "GND"), x)


def _sheet_text(parts: list[dict], sheets: tuple[tuple[str, str], ...] = ()) -> str:
    """A schematic with each part's pins wired to a label, plus sheet symbols."""
    lib_symbols: dict[str, str] = {}
    body: list[str] = []
    for part in parts:
        lib_symbols.setdefault(part["lib_id"], make_lib_symbol(part["lib_id"], part["pins"]))
        body.append(
            make_symbol_instance(part["ref"], part["lib_id"], part["pins"], part["x"], 50.0)
        )
        for index, net in enumerate(part["nets"]):
            y = 50.0 - index * 2.54
            tag = f"{part['ref'].lower()}-{index + 1}"
            body.append(
                f"(wire (pts (xy {part['x']:.2f} {y:.2f}) (xy {part['x'] + 10:.2f} {y:.2f}))"
                f' (stroke (width 0) (type default)) (uuid "wire-{tag}"))'
            )
            body.append(
                f'(label "{net}" (at {part["x"] + 10:.2f} {y:.2f} 0)'
                f' (effects (font (size 1.27 1.27)) (justify left bottom)) (uuid "lbl-{tag}"))'
            )
    for index, (name, filename) in enumerate(sheets):
        body.append(
            f"(sheet (at {50 + index * 40} 120) (size 30 20)"
            f' (uuid "12060000-0000-4000-8000-00000000000{index}")'
            f' (property "Sheetname" "{name}" (at 0 0 0))'
            f' (property "Sheetfile" "{filename}" (at 0 0 0)))'
        )
    return (
        '(kicad_sch (version 20231120) (generator "kicadtools_test")'
        ' (uuid "12060000-0000-4000-8000-0000000000ff") (paper "A4")\n'
        f"(lib_symbols {' '.join(lib_symbols.values())})\n" + "\n".join(body) + "\n)\n"
    )


# --- one resolution per file, one finding per placement ------------------------


def test_repeated_sheets_resolve_once_per_file(resolver):
    spy = resolver()

    result = validate_schematic(_NESTED_ROOT, skip_checks={"erc"})

    assert spy.calls == _NESTED_FILES
    assert [(i.category, i.message, i.location) for i in result.issues] == [
        ("unconnected_component", _FLOATING_R1, "/MID_A/LEAF"),
        ("unconnected_component", _FLOATING_R1, "/MID_B/LEAF"),
    ]
    assert set(_CATEGORIES) <= set(result.checks_run)


@pytest.fixture(scope="module")
def every_check() -> set[str]:
    return {"erc", *validate_schematic(_NESTED_ROOT, skip_checks={"erc"}).checks_run}


@pytest.mark.parametrize("category", _CATEGORIES)
def test_each_pin_map_rule_reads_through_the_shared_resolution(category, every_check, resolver):
    spy = resolver()

    result = validate_schematic(_NESTED_ROOT, skip_checks=every_check - {category})

    assert result.checks_run == [category]
    assert spy.calls == _NESTED_FILES


def test_skipping_every_pin_map_rule_resolves_nothing(resolver):
    spy = resolver()

    result = validate_schematic(_NESTED_ROOT, skip_checks={"erc", *_CATEGORIES})

    assert spy.calls == 0
    assert not set(_CATEGORIES) & set(result.checks_run)
    assert result.issues == []


def test_rule_called_on_its_own_resolves_every_placement(resolver):
    spy = resolver()

    issues = check_fully_unconnected_components(_NESTED_ROOT)

    assert spy.calls == _NESTED_PLACEMENTS
    assert [(i.message, i.location) for i in issues] == [
        (_FLOATING_R1, "/MID_A/LEAF"),
        (_FLOATING_R1, "/MID_B/LEAF"),
    ]


# --- failures are reported per rule and per placement, never cached ------------


def test_missing_child_is_skipped_by_every_rule_at_every_placement(tmp_path, resolver):
    for name in _NESTED:
        shutil.copy(_SQ / name, tmp_path / name)
    (tmp_path / _NESTED[2]).unlink()
    root = str(tmp_path / _NESTED[0])
    spy = resolver()

    result = validate_schematic(root, skip_checks={"erc"})

    assert spy.calls == 2  # root and mid; the missing leaf never reaches the resolver
    found = _pin_map_issues(result)
    assert [(i.severity, i.category, i.location) for i in found] == [
        ("info", category, location)
        for category in _CATEGORIES
        for location in ("/MID_A/LEAF", "/MID_B/LEAF")
    ]
    assert all(i.message.startswith(f"Skipped sheet {i.location}: ") for i in found)
    assert found == _independent_issues(root)


def test_resolver_failure_is_not_remembered(resolver):
    spy = resolver(fail_calls=(1,))

    result = validate_schematic(_NESTED_ROOT, skip_checks={"erc"})

    # The first rule's root resolution fails; the next rule resolves it again.
    assert spy.calls == 1 + _NESTED_FILES
    assert [(i.severity, i.category, i.message, i.location) for i in result.issues] == [
        ("info", "connector_pinout", "Skipped sheet /: resolver hiccup", "/"),
        ("error", "unconnected_component", _FLOATING_R1, "/MID_A/LEAF"),
        ("error", "unconnected_component", _FLOATING_R1, "/MID_B/LEAF"),
    ]


# --- nothing outlives a run, and nothing writes into a shared map --------------


def test_second_run_reads_the_edited_sheet(tmp_path, resolver):
    dac = _part("U1", "IC:DAC", _DAC_PINS, ("AUDIO_L", "AUDIO_R"), 100.0)
    right_cap = _shunt("C1", "Device:C", "AUDIO_R", 200.0)
    left_cap = _shunt("C2", "Device:C", "AUDIO_L", 300.0)
    sch = tmp_path / "board.kicad_sch"
    spy = resolver()

    sch.write_text(_sheet_text([dac, right_cap]))
    first = validate_schematic(str(sch), skip_checks={"erc"})
    sch.write_text(_sheet_text([dac, right_cap, left_cap]))
    second = validate_schematic(str(sch), skip_checks={"erc"})

    assert spy.calls == 2  # one per run
    assert [i.message for i in first.issues if i.category == "matched_channel_symmetry"] == [
        "Asymmetric filtering on matched pair AUDIO_L/AUDIO_R: shunt caps: 0 vs 1"
    ]
    assert [i for i in second.issues if i.category == "matched_channel_symmetry"] == []


def test_a_b_a_placements_do_not_write_into_the_shared_pin_map(tmp_path, resolver):
    """R3 is on AUDIO_L in child A and AUDIO_R in child B; the root shunts AUDIO_R.

    The symmetry rule merges pin maps by reference. Placed A, B, A, the last
    placement must put R3 back on AUDIO_L (one shunt resistor per channel):
    a merge that wrote B's pins into A's shared map would leave AUDIO_L with
    none and AUDIO_R with two.
    """
    (tmp_path / "child_a.kicad_sch").write_text(_sheet_text([_shunt("R3", "Device:R", "AUDIO_L")]))
    (tmp_path / "child_b.kicad_sch").write_text(_sheet_text([_shunt("R3", "Device:R", "AUDIO_R")]))
    root = tmp_path / "root.kicad_sch"
    root.write_text(
        _sheet_text(
            [_shunt("R1", "Device:R", "AUDIO_R")],
            sheets=(
                ("A1", "child_a.kicad_sch"),
                ("B", "child_b.kicad_sch"),
                ("A2", "child_a.kicad_sch"),
            ),
        )
    )
    spy = resolver()

    result = validate_schematic(str(root), skip_checks={"erc"})

    assert spy.calls == 3
    assert [i for i in result.issues if i.category == "matched_channel_symmetry"] == []
    assert all(live == as_returned for live, as_returned in spy.returned)
    assert _pin_map_issues(result) == _independent_issues(str(root))
