"""Tests for the schematic-association-driven ``bypass_distance`` rule (issue #10141).

Fixture: two ICs on ONE rail (``+3V3``).  The schematic draws C1 beside U1 and
C2 beside U2 (``tests/test_decoupling_association.make_sheet``).  The PCB places
the parts either correctly (each cap next to its own IC) or swapped (each cap
next to the *other* IC) -- the case nearest-pad pairing could not see.

PCB layout (mm): U1 pin 1 at (20, 10), U2 pin 1 at (60, 10); a cap placed at
``x`` has its supply pad (pad 1) at ``x - 0.5``.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from kicad_tools.cli import check_cmd
from kicad_tools.explain.checks.bypass import BypassCapDistanceCheck
from kicad_tools.explain.mistakes import CheckIncomplete
from kicad_tools.schema.pcb import PCB
from kicad_tools.validate.checker import DRCChecker
from kicad_tools.validate.rules.bypass_distance import (
    BYPASS_DISTANCE_RULE_ID,
    BYPASS_RETURN_DISCONNECTED_RULE_ID,
    BYPASS_RETURN_LENGTH_RULE_ID,
    BYPASS_RETURN_UNMEASURED_RULE_ID,
    BYPASS_UNASSOCIATED_RULE_ID,
    BypassDistanceRule,
    measure_bypass_pairs,
    measure_bypass_returns,
)
from kicad_tools.validate.rules.waivers import apply_waivers, waivers_from_dict

from .test_decoupling_association import make_sheet, make_soic_sheet

_HEADER = """(kicad_pcb
  (version 20240108)
  (generator "test")
  (general (thickness 1.6))
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
  (net 0 "")
  (net 1 "+3V3")
  (net 2 "GND")
"""


def _ic(ref: str, x: float) -> str:
    return f"""
  (footprint "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm" (layer "F.Cu") (at {x} 10)
    (property "Reference" "{ref}") (property "Value" "IC")
    (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "+3V3"))
    (pad "2" smd rect (at 1.27 0) (size 1 1) (layers "F.Cu") (net 2 "GND")))
"""


def _cap(ref: str, x: float, layer: str = "F.Cu") -> str:
    return f"""
  (footprint "Capacitor_SMD:C_0402" (layer "{layer}") (at {x} 10)
    (property "Reference" "{ref}") (property "Value" "100nF")
    (pad "1" smd rect (at -0.5 0) (size 0.5 0.5) (layers "{layer}") (net 1 "+3V3"))
    (pad "2" smd rect (at 0.5 0) (size 0.5 0.5) (layers "{layer}") (net 2 "GND")))
"""


def _board(
    tmp_path: Path,
    *,
    c1: float = 21.5,
    c2: float = 61.5,
    c1_layer: str = "F.Cu",
    override: str | None = None,
    with_schematic: bool = True,
) -> Path:
    pcb_path = tmp_path / "board.kicad_pcb"
    pcb_path.write_text(
        _HEADER + _ic("U1", 20) + _ic("U2", 60) + _cap("C1", c1, c1_layer) + _cap("C2", c2) + ")\n"
    )
    if with_schematic:
        make_sheet(
            tmp_path / "board.kicad_sch",
            [
                ("U1", 50.8, 50.8, "+3V3", None),
                ("U2", 101.6, 50.8, "+3V3", None),
                ("C1", 55.88, 50.8, "+3V3", override),
                ("C2", 106.68, 50.8, "+3V3", None),
            ],
            [(50.8, 50.8, 55.88, 50.8), (101.6, 50.8, 106.68, 50.8)],
        )
    return pcb_path


def _run(pcb_path: Path, **kwargs):
    pcb = PCB.load(str(pcb_path))
    checker = DRCChecker(pcb, manufacturer="jlcpcb", layers=2)
    return checker.check_bypass_distance(
        schematic_path=pcb_path.with_suffix(".kicad_sch"), **kwargs
    )


def _by_rule(results, rule_id):
    return [v for v in results.violations if v.rule_id == rule_id]


class TestRule:
    def test_correct_caps_are_clean(self, tmp_path):
        results = _run(_board(tmp_path))
        assert results.violations == []

    def test_swapped_caps_are_reported_against_their_designated_ic(self, tmp_path):
        # C1 sits beside U2 and C2 beside U1: nearest-pad pairing calls this clean.
        results = _run(_board(tmp_path, c1=61.5, c2=21.5))
        found = _by_rule(results, BYPASS_DISTANCE_RULE_ID)
        assert sorted(v.items for v in found) == [("C1", "U1"), ("C2", "U2")]
        assert all(v.severity == "warning" for v in found)
        assert sorted(v.actual_value for v in found) == [pytest.approx(39.0), pytest.approx(41.0)]
        assert all(v.required_value == 3.0 for v in found)
        assert all(v.nets == ("+3V3",) for v in found)

    def test_distance_is_pad_to_pad_not_origin_to_origin(self, tmp_path):
        pcb = PCB.load(str(_board(tmp_path)))
        rows = {r.cap: r for r in measure_bypass_pairs(pcb, tmp_path / "board.kicad_sch")}
        assert rows["C1"].distance_mm == pytest.approx(1.0)
        assert rows["C2"].distance_mm == pytest.approx(1.0)

    @pytest.mark.parametrize("near_first", [False, True])
    def test_repeated_supply_lands_use_nearest_copper_pair(self, tmp_path, near_first):
        board = _board(tmp_path, c1=30.5)
        text = board.read_text()
        # U1 at x=20 and C1 at x=30.5. Their closest lands are at x=26 and 28.
        lead = '(pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "+3V3"))'
        tab = lead.replace("(at 0 0)", "(at 6 0)")
        mask = lead.replace("(at 0 0)", "(at 8 0)").replace("F.Cu", "F.Mask")
        cap = '(pad "1" smd rect (at -0.5 0) (size 0.5 0.5) (layers "F.Cu") (net 1 "+3V3"))'
        other = cap.replace("(at -0.5 0)", "(at -2.5 0)")
        text = text.replace(lead, mask + (tab + lead if near_first else lead + tab), 1)
        board.write_text(text.replace(cap, other + cap if near_first else cap + other, 1))
        rows = measure_bypass_pairs(PCB.load(str(board)), board.with_suffix(".kicad_sch"))
        row = next(r for r in rows if r.cap == "C1")
        assert row.distance_mm == pytest.approx(2)
        assert row.cap_position == pytest.approx((28, 10))
        assert not _run(board).violations

    @pytest.mark.parametrize(("ref", "hole_x"), [("U1", 8), ("C1", -8.5)])
    def test_numbered_non_plated_hole_cannot_clear_distance_warning(self, tmp_path, ref, hole_x):
        board = _board(tmp_path, c1=30.5)
        # Copper centres are 10 mm apart. The hole is 2 mm from the opposite land.
        reference = f'(property "Reference" "{ref}")'
        hole = (
            f'(pad "1" np_thru_hole circle (at {hole_x} 0) (size 1 1) '
            '(drill 1) (layers "*.Cu" "*.Mask"))'
        )
        board.write_text(board.read_text().replace(reference, f"{reference} {hole}"))
        found = _by_rule(_run(board), BYPASS_DISTANCE_RULE_ID)
        assert [v.items for v in found] == [("C1", "U1")]
        assert found[0].actual_value == pytest.approx(10)

    def test_max_distance_is_configurable(self, tmp_path):
        board = _board(tmp_path, c1=24.5)  # C1 supply pad at 24.0 -> 4.0mm from U1 pin 1
        assert _by_rule(_run(board), BYPASS_DISTANCE_RULE_ID)  # default 3.0
        assert not _by_rule(_run(board, max_distance_mm=4.5), BYPASS_DISTANCE_RULE_ID)
        assert [
            v.items for v in _by_rule(_run(board, max_distance_mm=0.5), BYPASS_DISTANCE_RULE_ID)
        ]

    @pytest.mark.parametrize("bad", [0, -1.0])
    def test_non_positive_max_distance_is_rejected(self, bad):
        with pytest.raises(ValueError):
            BypassDistanceRule(None, max_distance_mm=bad)

    def test_unassociated_cap_is_a_distinct_info_finding(self, tmp_path):
        results = _run(_board(tmp_path, override="U9.1"))
        assert not _by_rule(results, BYPASS_DISTANCE_RULE_ID)
        found = _by_rule(results, BYPASS_UNASSOCIATED_RULE_ID)
        assert [v.items for v in found] == [("C1",)]
        assert found[0].severity == "info"
        assert "NOT checked" in found[0].message
        assert "U9.1" in found[0].message

    def test_cap_on_opposite_side_from_pin_is_measured_and_labelled(self, tmp_path):
        # Directly under U1 pin 1 on the back side is in range: no finding.
        assert not _run(_board(tmp_path, c1=20.5, c1_layer="B.Cu")).violations
        found = _by_rule(_run(_board(tmp_path, c1=30.5, c1_layer="B.Cu")), BYPASS_DISTANCE_RULE_ID)
        assert [v.items for v in found] == [("C1", "U1")]
        assert "opposite board side" in found[0].message

    def test_cap_missing_from_pcb_is_not_a_silent_pass(self, tmp_path):
        board = _board(tmp_path)
        board.write_text(board.read_text().replace('"Reference" "C1"', '"Reference" "C1X"'))
        found = _by_rule(_run(board), BYPASS_UNASSOCIATED_RULE_ID)
        assert [v.items for v in found] == [("C1",)]
        assert "could not be measured" in found[0].message

    def test_no_schematic_means_not_run(self, tmp_path):
        pcb = PCB.load(str(_board(tmp_path, with_schematic=False)))
        results = DRCChecker(pcb, manufacturer="jlcpcb", layers=2).check_bypass_distance()
        assert results.violations == []
        assert results.rules_checked == 0

    def test_unreadable_schematic_is_visible(self, tmp_path):
        board = _board(tmp_path)
        board.with_suffix(".kicad_sch").write_text("(not a schematic")
        found = _by_rule(_run(board), BYPASS_UNASSOCIATED_RULE_ID)
        assert len(found) == 1 and "NOT checked" in found[0].message


# ---------------------------------------------------------------------------
# Routed ground return (issue #11307)
# ---------------------------------------------------------------------------
#
# SOIC-8 ``U3`` at (20, 10): the +3V3 pin 6 is on the lower row, and pins 2
# (``GND``), 3 (``REF``) and 4 (``RSV``) on the upper row all carry GND.  C49
# sits beside pin 6, so its ground pad (23.0, 11.95) is *nearer* to the wrong
# ground lands 3 and 4 than to the real return pin U3.2 (19.365, 8.05).

_SOIC_HEADER = """(kicad_pcb (version 20240108) (generator "test") (general (thickness 1.6))
  (layers (0 "F.Cu" signal) (1 "In1.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
  (net 0 "") (net 1 "+3V3") (net 2 "GND") (net 3 "EN") (net 4 "GND2")
"""

_NET_NAMES = {1: "+3V3", 2: "GND", 3: "EN", 4: "GND2"}
_SOIC_ROW = [(-1.905, -1.95), (-0.635, -1.95), (0.635, -1.95), (1.905, -1.95)]
_SOIC_PADS = [
    (x, y, net)
    for (x, y), net in zip(
        _SOIC_ROW + [(x, -y) for x, y in reversed(_SOIC_ROW)],
        [3, 2, 2, 2, 3, 1, 3, 3],
        strict=True,
    )
]


def _soic(ref: str, x: float, y: float, extra: str = "", nets=None) -> str:
    nets = nets or [pad[2] for pad in _SOIC_PADS]
    pads = " ".join(
        f'(pad "{n}" smd rect (at {px} {py}) (size 0.6 1.5) (layers "F.Cu") (net {net} "{_NET_NAMES[net]}"))'
        for n, ((px, py, _), net) in enumerate(zip(_SOIC_PADS, nets, strict=True), start=1)
    )
    return f"""
  (footprint "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm" (layer "F.Cu") (at {x} {y})
    (property "Reference" "{ref}") (property "Value" "IC") {pads} {extra})
"""


def _soic_cap(ref: str, x: float, y: float, extra: str = "") -> str:
    return f"""
  (footprint "Capacitor_SMD:C_0402" (layer "F.Cu") (at {x} {y})
    (property "Reference" "{ref}") (property "Value" "100nF")
    (pad "1" smd rect (at -0.5 0) (size 0.5 0.6) (layers "F.Cu") (net 1 "+3V3"))
    (pad "2" smd rect (at 0.5 0) (size 0.5 0.6) (layers "F.Cu") (net 2 "GND")) {extra})
"""


def _seg(x1: float, y1: float, x2: float, y2: float, layer: str = "F.Cu") -> str:
    return f'(segment (start {x1} {y1}) (end {x2} {y2}) (width 0.25) (layer "{layer}") (net 2))'


def _via(x: float, y: float) -> str:
    return f'(via (at {x} {y}) (size 0.6) (drill 0.3) (layers "F.Cu" "In1.Cu" "B.Cu") (net 2))'


# Front-side legs from C49.2 and into U3.2, each ending in a ground via.
_LEGS = (
    _seg(23.0, 11.95, 23.0, 10.0)
    + _via(23.0, 10.0)
    + _via(19.365, 10.0)
    + _seg(19.365, 10.0, 19.365, 8.05)
)
_PLANE = """(zone (net 2) (net_name "GND") (layer "In1.Cu") (hatch edge 0.5)
    (connect_pads (clearance .2)) (min_thickness .2) (fill yes)
    (polygon (pts (xy 0 0) (xy 40 0) (xy 40 30) (xy 0 30)))
    (filled_polygon (layer "In1.Cu") (pts (xy 0 0) (xy 40 0) (xy 40 30) (xy 0 30))))"""
_PERIMETER = "".join(
    _seg(*start, *end, "In1.Cu")
    for start, end in [
        ((1.0, 1.0), (39.0, 1.0)),
        ((39.0, 1.0), (39.0, 29.0)),
        ((39.0, 29.0), (1.0, 29.0)),
        ((1.0, 29.0), (1.0, 1.0)),
    ]
)
_ROUTES = {
    "two_via": _LEGS + _seg(23.0, 10.0, 19.365, 10.0, "In1.Cu"),
    "direct": _seg(23.0, 11.95, 19.365, 8.05),
    "plane": _LEGS + _PLANE,
    "plane_perimeter": _LEGS + _PLANE + _PERIMETER,
    "detour": _LEGS
    + "".join(
        _seg(*start, *end, "In1.Cu")
        for start, end in [
            ((23.0, 10.0), (23.0, 2.0)),
            ((23.0, 2.0), (10.0, 2.0)),
            ((10.0, 2.0), (10.0, 10.0)),
            ((10.0, 10.0), (19.365, 10.0)),
        ]
    ),
    "open": _LEGS,
}
_TWO_VIA_LENGTH = 1.95 + 3.635 + 1.95
_DIRECT_LENGTH = math.hypot(3.635, 3.9)
_DETOUR_LENGTH = 1.95 + 8 + 13 + 8 + 9.365 + 1.95


def _soic_board(
    tmp_path: Path,
    route: str = "two_via",
    *,
    return_override: str | None = None,
    pin_types: dict | None = None,
    ic_extra: str = "",
    cap_extra: str = "",
    ic_nets: list[int] | None = None,
) -> tuple[Path, Path]:
    pcb_path = tmp_path / "board.kicad_pcb"
    pcb_path.write_text(
        _SOIC_HEADER
        + _soic("U3", 20, 10, ic_extra, ic_nets)
        + _soic_cap("C49", 22.5, 11.95, cap_extra)
        + _ROUTES[route]
        + ")\n"
    )
    sch_path = make_soic_sheet(
        tmp_path / "board.kicad_sch", return_override=return_override, pin_types=pin_types
    )
    return pcb_path, sch_path


def _measure(tmp_path: Path, route: str = "two_via", **board):
    return measure_bypass_returns(*_load(tmp_path, route, **board))


def _load(tmp_path: Path, route: str = "two_via", **board):
    pcb_path, sch_path = _soic_board(tmp_path, route, **board)
    return PCB.load(str(pcb_path)), sch_path


def _check(tmp_path: Path, route: str = "two_via", *, board=None, **options):
    pcb, sch = _load(tmp_path, route, **(board or {}))
    return BypassDistanceRule(sch, **options).check(pcb, None)


class TestReturnPath:
    def test_return_targets_the_designated_ground_pin_and_supply_distance_is_unchanged(
        self, tmp_path
    ):
        pcb, sch = _load(tmp_path)
        assert {r.cap: r.distance_mm for r in measure_bypass_pairs(pcb, sch)} == {
            "C49": pytest.approx(1.365)
        }
        (row,) = measure_bypass_returns(pcb, sch)
        assert (row.ic_reference, row.ic_ground_pad) == ("U3", "2")
        assert (row.cap_ground_pad, row.ground_net, row.return_source) == ("2", "/GND", "derived")
        assert row.status == "routed" and row.path_length_mm == pytest.approx(_TWO_VIA_LENGTH)

    def test_two_via_return_reports_its_layers_and_transitions(self, tmp_path):
        (row,) = _measure(tmp_path)
        assert row.layers == ("F.Cu", "In1.Cu")
        assert row.via_count == 2
        assert row.via_transitions == (("F.Cu", "In1.Cu"), ("In1.Cu", "F.Cu"))
        assert row.to_dict() == {
            "cap": "C49",
            "cap_ground_pad": "2",
            "ic_reference": "U3",
            "ic_ground_pad": "2",
            "ground_net": "/GND",
            "return_source": "derived",
            "status": "routed",
            "path_length_mm": pytest.approx(_TWO_VIA_LENGTH, abs=1e-4),
            "layers": ["F.Cu", "In1.Cu"],
            "via_count": 2,
            "via_transitions": [["F.Cu", "In1.Cu"], ["In1.Cu", "F.Cu"]],
            "detail": "",
        }

    def test_direct_trace_return_has_one_layer_and_no_vias(self, tmp_path):
        (row,) = _measure(tmp_path, "direct")
        assert row.status == "routed" and row.path_length_mm == pytest.approx(_DIRECT_LENGTH)
        assert (row.layers, row.via_count, row.via_transitions) == (("F.Cu",), 0, ())

    @pytest.mark.parametrize("route", ["plane", "plane_perimeter"])
    def test_filled_plane_is_connected_with_its_length_undetermined(self, tmp_path, route):
        (row,) = _measure(tmp_path, route)
        assert row.status == "connected_plane" and row.path_length_mm is None
        assert row.layers == ("F.Cu", "In1.Cu")
        assert row.via_count == 2
        assert row.via_transitions == (("F.Cu", "In1.Cu"), ("In1.Cu", "F.Cu"))
        results = _check(tmp_path, route, max_return_length_mm=10)
        found = _by_rule(results, BYPASS_RETURN_UNMEASURED_RULE_ID)
        assert [(v.severity, v.items) for v in found] == [("info", ("C49", "U3"))]
        assert "filled plane" in found[0].message
        assert not _by_rule(results, BYPASS_RETURN_DISCONNECTED_RULE_ID)
        assert results.warning_count == 0

    def test_detour_is_measured_at_its_full_length(self, tmp_path):
        (row,) = _measure(tmp_path, "detour")
        assert row.status == "routed" and row.path_length_mm == pytest.approx(_DETOUR_LENGTH)
        assert not _check(tmp_path, "detour").violations
        assert not _by_rule(
            _check(tmp_path, "detour", max_return_length_mm=50), BYPASS_RETURN_LENGTH_RULE_ID
        )
        found = _by_rule(
            _check(tmp_path, "detour", max_return_length_mm=10), BYPASS_RETURN_LENGTH_RULE_ID
        )
        assert [(v.severity, v.items, v.required_value) for v in found] == [
            ("warning", ("C49", "U3"), 10)
        ]
        assert found[0].actual_value == pytest.approx(_DETOUR_LENGTH, abs=1e-3)
        assert "In1.Cu" in found[0].message and "2 vias" in found[0].message

    def test_open_return_is_disconnected(self, tmp_path):
        (row,) = _measure(tmp_path, "open")
        assert row.status == "disconnected" and row.path_length_mm is None
        assert "no copper path" in row.detail

    def test_disconnected_return_is_enforced_only_when_asked(self, tmp_path):
        assert not _check(tmp_path, "open").violations
        found = _by_rule(
            _check(tmp_path, "open", max_return_length_mm=10), BYPASS_RETURN_DISCONNECTED_RULE_ID
        )
        assert [(v.severity, v.items) for v in found] == [("warning", ("C49", "U3"))]
        # An explicit KCT_Decouples_Return asks for that pin to be checked.
        found = _by_rule(
            _check(tmp_path, "open", board={"return_override": "U3.2"}),
            BYPASS_RETURN_DISCONNECTED_RULE_ID,
        )
        assert [v.severity for v in found] == ["warning"]
        assert "overridden" in found[0].message

    def test_ambiguous_ground_pins_are_reported_not_guessed(self, tmp_path):
        types = {"3": "power_in", "4": "power_in"}
        (row,) = _measure(tmp_path, pin_types=types)
        assert (row.status, row.return_source, row.ic_reference) == ("ambiguous", "ambiguous", None)
        assert "KCT_Decouples_Return" in row.detail
        assert not _check(tmp_path, board={"pin_types": types}).violations
        found = _by_rule(
            _check(tmp_path, board={"pin_types": types}, max_return_length_mm=10),
            BYPASS_RETURN_UNMEASURED_RULE_ID,
        )
        assert [(v.severity, v.items) for v in found] == [("info", ("C49",))]
        assert "unambiguous" in found[0].message

    def test_unusable_return_override_is_unassociated(self, tmp_path):
        (row,) = _measure(tmp_path, return_override="U3.6")
        assert (row.status, row.return_source) == ("unassociated", "unassociated")
        found = _by_rule(
            _check(tmp_path, board={"return_override": "U3.6"}, max_return_length_mm=10),
            BYPASS_RETURN_UNMEASURED_RULE_ID,
        )
        assert [v.severity for v in found] == ["info"]

    def test_cap_missing_from_pcb_is_unplaced(self, tmp_path):
        pcb, sch = _load(tmp_path)
        pcb_path = sch.with_suffix(".kicad_pcb")
        pcb_path.write_text(pcb_path.read_text().replace('"Reference" "C49"', '"Reference" "C49X"'))
        pcb = PCB.load(str(pcb_path))
        (row,) = measure_bypass_returns(pcb, sch)
        assert row.status == "unplaced" and "C49 pad 2" in row.detail
        found = _by_rule(
            BypassDistanceRule(sch, max_return_length_mm=10).check(pcb, None),
            BYPASS_RETURN_UNMEASURED_RULE_ID,
        )
        assert [v.severity for v in found] == ["info"]

    def test_pads_on_different_pcb_nets_are_disconnected(self, tmp_path):
        nets = [pad[2] for pad in _SOIC_PADS]
        nets[1] = 4  # U3.2 on "GND2" while C49.2 is on "GND"
        (row,) = _measure(tmp_path, ic_nets=nets)
        assert (row.status, row.detail) == ("disconnected", "the two pads are not on one PCB net")

    def test_repeated_lands_and_non_plated_holes_do_not_distort_the_return(self, tmp_path):
        # A second GND land on each part far from any copper, plus a numbered
        # non-plated hole: the shortest connected land pair is still the real one.
        (row,) = _measure(
            tmp_path,
            ic_extra='(pad "2" smd rect (at 12 0) (size 0.6 1.5) (layers "F.Cu") (net 2 "GND"))'
            '(pad "2" np_thru_hole circle (at 0 0) (size 1 1) (drill 1) (layers "*.Cu" "*.Mask"))',
            cap_extra='(pad "2" smd rect (at 12 0) (size 0.5 0.6) (layers "F.Cu") (net 2 "GND"))',
        )
        assert row.status == "routed" and row.path_length_mm == pytest.approx(_TWO_VIA_LENGTH)

    def test_return_pins_override_replaces_the_schematic_target(self, tmp_path):
        pcb, sch = _load(tmp_path)
        (row,) = measure_bypass_returns(pcb, sch, return_pins={"C49": "U3.4"})
        assert (row.ic_ground_pad, row.return_source, row.status) == (
            "4",
            "overridden",
            "disconnected",
        )
        with pytest.raises(ValueError, match="REF.PAD"):
            measure_bypass_returns(pcb, sch, return_pins={"C49": "U3"})

    @pytest.mark.parametrize("bad", [0, -1.0])
    def test_non_positive_max_return_length_is_rejected(self, bad):
        with pytest.raises(ValueError):
            BypassDistanceRule(None, max_return_length_mm=bad)

    def test_checker_exposes_return_records(self, tmp_path):
        pcb, sch = _load(tmp_path)
        checker = DRCChecker(pcb, manufacturer="jlcpcb", layers=4)
        assert checker.bypass_returns == []
        checker.check_bypass_distance(schematic_path=sch)
        assert [(row["cap"], row["status"]) for row in checker.bypass_returns] == [
            ("C49", "routed")
        ]
        for rule_id in (
            BYPASS_RETURN_LENGTH_RULE_ID,
            BYPASS_RETURN_DISCONNECTED_RULE_ID,
            BYPASS_RETURN_UNMEASURED_RULE_ID,
        ):
            assert DRCChecker.category_for_rule(rule_id) == DRCChecker.CATEGORY_ADVISORY

    def test_return_length_warning_is_waivable(self, tmp_path):
        pcb, sch = _load(tmp_path, "detour")
        results = BypassDistanceRule(sch, max_return_length_mm=10).check(pcb, None)
        apply_waivers(
            results,
            waivers_from_dict(
                {
                    "version": 2,
                    "waivers": [
                        {
                            "rule": BYPASS_RETURN_LENGTH_RULE_ID,
                            "items": ["C49", "U3"],
                            "reason": "single return via to the plane is intended",
                            "issue": "test#11307",
                        }
                    ],
                }
            ),
        )
        assert results.warning_count == 0
        assert [v.rule_id for v in results.violations if v.is_waived] == [
            BYPASS_RETURN_LENGTH_RULE_ID
        ]


def _check_json(capsys, *argv):
    """``kct check --format json`` output.  The exit code is 2 whenever the
    ERC/LVS rollup fails on these minimal fixtures, which is incidental."""
    code = check_cmd.main([*argv, "--format", "json"])
    return code, json.loads(capsys.readouterr().out)


class TestReturnCli:
    def test_json_output_carries_return_records_and_findings(self, tmp_path, capsys):
        pcb_path, _ = _soic_board(tmp_path, "detour")
        code, data = _check_json(
            capsys, str(pcb_path), "--only", "bypass_distance", "--bypass-max-return-length", "10"
        )
        assert code in (0, 2)  # the advisory warning alone never fails without --strict
        (record,) = data["bypass_returns"]
        assert (record["cap"], record["status"], record["ic_ground_pad"]) == ("C49", "routed", "2")
        assert record["path_length_mm"] == pytest.approx(_DETOUR_LENGTH, abs=1e-3)
        assert [v["rule_id"] for v in data["violations"]] == [BYPASS_RETURN_LENGTH_RULE_ID]
        assert data["summary"]["warnings"] == 1 and data["summary"]["errors"] == 0

    def test_output_file_matches_json_output(self, tmp_path, capsys):
        pcb_path, _ = _soic_board(tmp_path)
        out = tmp_path / "report.json"
        _check_json(capsys, str(pcb_path), "--only", "bypass_distance", "--output", str(out))
        data = json.loads(out.read_text())
        assert [(r["cap"], r["status"]) for r in data["bypass_returns"]] == [("C49", "routed")]
        assert data["violations"] == []

    def test_returns_are_reported_but_not_enforced_by_default(self, tmp_path, capsys):
        # The legacy placement fixture's cap and IC ground pads overlap, so its
        # return is a zero-length pad contact; the open SOIC return is
        # ``disconnected``.  Neither is a finding without a configured limit or
        # an explicit designation, so the default check stays warning-free.
        code, data = _check_json(capsys, str(_board(tmp_path)), "--only", "bypass_distance")
        assert code in (0, 2)
        assert [(r["cap"], r["status"], r["path_length_mm"]) for r in data["bypass_returns"]] == [
            ("C1", "routed", 0.0),
            ("C2", "routed", 0.0),
        ]
        assert data["violations"] == []
        code, data = _check_json(
            capsys, str(_soic_board(tmp_path, "open")[0]), "--only", "bypass_distance"
        )
        assert [(r["cap"], r["status"]) for r in data["bypass_returns"]] == [
            ("C49", "disconnected")
        ]
        assert data["violations"] == []

    def test_non_positive_flag_is_rejected(self, tmp_path):
        pcb_path, _ = _soic_board(tmp_path)
        with pytest.raises(ValueError, match="max_return_length_mm must be positive"):
            check_cmd.main(
                [str(pcb_path), "--only", "bypass_distance", "--bypass-max-return-length", "0"]
            )

    def test_outer_cli_forwards_the_flag(self, tmp_path, capsys):
        from kicad_tools.cli import main

        pcb_path, _ = _soic_board(tmp_path, "detour")
        code = main(
            [
                "check",
                str(pcb_path),
                "--only",
                "bypass_distance",
                "--bypass-max-return-length",
                "10",
            ]
        )
        assert code in (0, 2) and "bypass_return_length" in capsys.readouterr().out


class TestRegistration:
    def test_both_rule_ids_are_advisory(self):
        for rule_id in (BYPASS_DISTANCE_RULE_ID, BYPASS_UNASSOCIATED_RULE_ID):
            assert DRCChecker.category_for_rule(rule_id) == DRCChecker.CATEGORY_ADVISORY

    def test_category_is_selectable(self):
        assert "bypass_distance" in check_cmd.CHECK_CATEGORIES
        assert "check_bypass_distance" in DRCChecker.CHECK_ALL_METHODS


class TestCLI:
    def _json(self, capsys, board, *extra):
        rc = check_cmd.main([str(board), "--only", "bypass_distance", "--format", "json", *extra])
        data = json.loads(capsys.readouterr().out)
        found = [v for v in data["violations"] if v["rule_id"] == BYPASS_DISTANCE_RULE_ID]
        return rc, data, found

    def test_swapped_caps_reported_and_correct_caps_clean(self, tmp_path, capsys):
        _, _, found = self._json(capsys, _board(tmp_path, c1=61.5, c2=21.5))
        assert sorted(tuple(v["items"]) for v in found) == [("C1", "U1"), ("C2", "U2")]
        clean = tmp_path / "clean"
        clean.mkdir()
        _, _, found = self._json(capsys, _board(clean))
        assert found == []

    def test_cli_max_distance_flag(self, tmp_path, capsys):
        board = _board(tmp_path, c1=24.5)
        assert self._json(capsys, board)[2]
        assert not self._json(capsys, board, "--bypass-max-distance", "5")[2]

    def test_findings_are_warnings_and_waivable(self, tmp_path, capsys):
        board = _board(tmp_path, c1=61.5, c2=21.5)
        # (The exit code is not asserted: the synthetic board's ERC/LVS meta
        # checks fail independently of this rule.)
        _, _, found = self._json(capsys, board)
        assert [v["severity"] for v in found] == ["warning", "warning"]
        assert not any(v.get("waived") for v in found)
        (tmp_path / ".kct_waivers.json").write_text(
            json.dumps(
                {
                    "version": 2,
                    "waivers": [
                        {
                            "rule": BYPASS_DISTANCE_RULE_ID,
                            "items": [cap, ic],
                            "reason": "round-trip",
                            "issue": "test",
                        }
                        for cap, ic in (("C1", "U1"), ("C2", "U2"))
                    ],
                }
            )
        )
        _, _, found = self._json(capsys, board)
        assert len(found) == 2 and all(v["waived"] for v in found)

    def test_missing_schematic_is_unknown_not_checked(self, tmp_path, capsys):
        board = _board(tmp_path, with_schematic=False)
        _, data, found = self._json(capsys, board)
        assert found == []
        row = json.dumps(data.get("coverage", data))
        assert "needs_input:schematic" in row

    def test_drc_only_skips_it(self, tmp_path, capsys):
        board = _board(tmp_path, c1=61.5, c2=21.5)
        _, _, found = self._json(capsys, board, "--drc-only")
        assert found == []


class TestExplainCheckSharesTheAssociation:
    def test_swapped_caps_are_reported(self, tmp_path):
        pcb = PCB.load(str(_board(tmp_path, c1=61.5, c2=21.5)))
        mistakes = BypassCapDistanceCheck().check(pcb)
        assert sorted(tuple(m.components) for m in mistakes) == [("C1", "U1"), ("C2", "U2")]
        assert all(m.severity == "warning" for m in mistakes)

    def test_correct_caps_are_clean(self, tmp_path):
        assert BypassCapDistanceCheck().check(PCB.load(str(_board(tmp_path)))) == []

    def test_middle_band_is_info(self, tmp_path):
        pcb = PCB.load(str(_board(tmp_path, c1=24.5)))  # 4.0mm
        mistakes = BypassCapDistanceCheck().check(pcb)
        assert [(m.severity, tuple(m.components)) for m in mistakes] == [("info", ("C1", "U1"))]

    def test_no_schematic_is_incomplete_not_clean(self, tmp_path):
        pcb = PCB.load(str(_board(tmp_path, with_schematic=False)))
        with pytest.raises(CheckIncomplete):
            BypassCapDistanceCheck().check(pcb)
