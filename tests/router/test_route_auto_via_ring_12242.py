"""``kct route-auto`` keeps a copper ring on every via it writes (Issue #12242).

Follow-on to #12172 / #12222.  The project's ``min_through_hole_diameter``
raises route-auto's drill, but the diameter minimum was taken on its own, so a
board with the 0.6 mm via / 0.3 mm drill defaults and a 0.6 mm hole minimum
wrote a 0.6/0.6 mm via: no copper around the hole, two KiCad ``annular_width``
errors, and exit 0.  The two sizes are one via: ``min_via_annular_width`` is
the copper it must keep per side, so the derived diameter rises to
``drill + 2 * ring``.  An explicit ``--via-diameter`` still wins and warns,
and a strategy that sizes its vias from elsewhere has its output refused.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from kicad_tools.router.clearance_resolver import (
    STOCK_VIA_ANNULAR_WIDTH,
    ProjectSizeMinimums,
    read_project_size_minimums,
)
from kicad_tools.router.route_auto import board_size_rules, route_net_auto
from kicad_tools.schema.pcb import PCB

#: SIG_B as a full-height F.Cu wall between the routed net's two pads, so the
#: route can only cross on B.Cu and needs two vias.
_WALL = """\t(footprint "t:W" (layer "F.Cu") (at 112.5 110)
 \t\t(property "Reference" "J1" (at 0 -2 0) (layer "F.Fab"))
 \t\t(pad "1" smd rect (at 0 0) (size 1 18.6) (layers "F.Cu") (net 2 "SIG_B")))
"""


def _board(tmp_path: Path, *, rules: dict | None = None, net: str = "SIG_A") -> Path:
    """The issue's board: two pads of ``net`` either side of the wall."""
    pcb = tmp_path / "b.kicad_pcb"
    pcb.write_text(
        f"""(kicad_pcb (version 20241229) (generator "pcbnew") (generator_version "9.0")
 \t(general (thickness 1.6)) (paper "A4")
 \t(layers (0 "F.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))
 \t(setup (pad_to_mask_clearance 0))
 \t(net 0 "") (net 1 "{net}") (net 2 "SIG_B")
 \t(footprint "t:A" (layer "F.Cu") (at 105 110)
 \t\t(property "Reference" "R1" (at 0 -2 0) (layer "F.Fab"))
 \t\t(pad "1" smd rect (at 0 0) (size 1.2 1.2) (layers "F.Cu") (net 1 "{net}")))
 \t(footprint "t:B" (layer "F.Cu") (at 120 110)
 \t\t(property "Reference" "R2" (at 0 -2 0) (layer "F.Fab"))
 \t\t(pad "1" smd rect (at 0 0) (size 1.2 1.2) (layers "F.Cu") (net 1 "{net}")))
 {_WALL}\t(gr_rect (start 100 100) (end 130 120) (stroke (width 0.05) (type default)) (fill no) (layer "Edge.Cuts"))
)
"""
    )
    if rules is not None:
        project = {"board": {"design_settings": {"rules": rules}}, "meta": {"version": 3}}
        pcb.with_suffix(".kicad_pro").write_text(json.dumps(project))
    return pcb


def _route(pcb: Path, net: str = "SIG_A", **kwargs) -> tuple[dict, set[tuple[float, float]]]:
    """Route ``net``; return the result and the ``(size, drill)`` of the vias written."""
    out = pcb.with_name("out.kicad_pcb")
    result = route_net_auto(str(pcb), net, output_path=str(out), **kwargs)
    if not result["success"] or not out.exists():
        return result, set()
    written = PCB.load(str(out))
    assert written.segments, "the fixture must write copper for the sizes to mean anything"
    return result, {(via.size, via.drill) for via in written.vias}


# --- the written vias ---------------------------------------------------------


@pytest.mark.requires_router_cpp
@pytest.mark.parametrize(
    ("hole", "expected"),
    [(0.5, (0.7, 0.5)), (0.6, (0.8, 0.6)), (0.7, (0.9, 0.7))],
)
def test_raised_hole_minimum_keeps_the_project_ring(tmp_path, hole, expected):
    """The reproduction: the ring minimum is declared, the hole minimum rises."""
    result, vias = _route(
        _board(tmp_path, rules={"min_through_hole_diameter": hole, "min_via_annular_width": 0.1})
    )

    assert result["success"], result
    assert vias  # was {(0.6, hole)}: two KiCad annular_width errors per case
    for size, drill in vias:
        assert drill >= hole
        assert size >= drill + 0.2
    assert vias == {expected}


@pytest.mark.requires_router_cpp
@pytest.mark.parametrize(("hole", "expected"), [(0.6, (0.8, 0.6)), (0.7, (0.9, 0.7))])
def test_hole_minimum_alone_keeps_a_ring(tmp_path, hole, expected):
    """The reviewer's case: only the hole minimum is set, no ring rule at all.

    Was 0.6/0.6 (no copper) and 0.6/0.7 (a hole wider than its pad).
    """
    result, vias = _route(_board(tmp_path, rules={"min_through_hole_diameter": hole}))

    assert result["success"], result
    assert vias == {expected}
    assert all(size > drill for size, drill in vias)


@pytest.mark.requires_router_cpp
@pytest.mark.parametrize("net", ["SIG_A", "MOTOR_A"])
def test_inferred_net_classes_do_not_undercut_the_ring(tmp_path, net):
    """The router infers a class per net name, and the search reads its via first.

    ``Digital`` carries a 0.6 mm via and ``HighCurrentSignal`` 0.8 mm; the
    0.7 mm hole minimum needs 0.9 mm for the ring whatever the class says.
    """
    result, vias = _route(
        _board(tmp_path, net=net, rules={"min_through_hole_diameter": 0.7}), net=net
    )

    assert result["success"], result
    assert vias == {(0.9, 0.7)}  # not the class's (0.6, 0.7) / (0.8, 0.7)


@pytest.mark.requires_router_cpp
def test_an_already_compliant_board_keeps_its_sizes(tmp_path):
    """A larger diameter floor is preserved; a ring the via already has changes nothing."""
    compliant = {
        "min_via_diameter": 0.9,
        "min_through_hole_diameter": 0.6,
        "min_via_annular_width": 0.1,
    }
    result, vias = _route(_board(tmp_path, rules=compliant))

    assert result["success"], result
    assert vias == {(0.9, 0.6)}  # not the 0.8 mm the ring alone would allow

    stock = {"min_via_annular_width": STOCK_VIA_ANNULAR_WIDTH}
    result, vias = _route(_board(tmp_path, rules=stock))

    assert result["success"], result
    assert vias == {(0.6, 0.3)}  # 0.15 mm per side already
    assert not any("annular" in w for w in result["warnings"])


@pytest.mark.requires_router_cpp
def test_a_thicker_ring_rule_raises_the_diameter(tmp_path):
    """The ring couples the sizes in both directions: defaults with a 0.2 mm ring."""
    result, vias = _route(_board(tmp_path, rules={"min_via_annular_width": 0.2}))

    assert result["success"], result
    assert vias == {(0.7, 0.3)}


# --- explicit flags -----------------------------------------------------------


@pytest.mark.requires_router_cpp
def test_explicit_drill_raises_the_derived_diameter_and_says_so(tmp_path):
    """``--via-drill`` without a diameter: the derived diameter follows the ring."""
    result, vias = _route(_board(tmp_path), via_drill=0.5)

    assert result["success"], result
    assert vias == {(0.7, 0.5)}  # was {(0.6, 0.5)}: 0.05 mm per side
    raised = [w for w in result["warnings"] if "via diameter raised" in w]
    assert len(raised) == 1
    assert "from 0.6mm to 0.7mm" in raised[0] and "0.5mm drill" in raised[0]


@pytest.mark.requires_router_cpp
def test_explicit_diameter_below_the_ring_wins_and_warns(tmp_path):
    """As against the project's other minimums (#12172): written, not silent."""
    rules = {"min_through_hole_diameter": 0.6, "min_via_annular_width": 0.1}
    result, vias = _route(_board(tmp_path, rules=rules), via_diameter=0.7)

    assert result["success"], result
    assert vias == {(0.7, 0.6)}
    thin = [w for w in result["warnings"] if "min_via_annular_width" in w]
    assert len(thin) == 1
    assert "--via-diameter 0.7mm" in thin[0] and "0.05mm" in thin[0] and "0.1mm" in thin[0]


# --- the refusal --------------------------------------------------------------


class _FakeVia:
    def __init__(self, diameter: float, drill: float) -> None:
        self.x, self.y = 108.0, 110.0
        self.diameter, self.drill = diameter, drill
        self.layers = None


class _FakeResult:
    def __init__(self, vias: list[_FakeVia]) -> None:
        self.success = True
        self.partial = False
        self.strategy_used = "HIERARCHICAL_DIFF_PAIR"
        self.segments: list = []
        self.vias = vias

    def to_dict(self) -> dict:
        return {
            "success": True,
            "strategy_used": self.strategy_used,
            "metrics": {},
            "repair_actions": [],
            "warnings": [],
            "performance": {},
        }


def _orchestrator_emitting(vias: list[_FakeVia], monkeypatch):
    """An orchestrator that succeeds with exactly ``vias``, whatever the rules say.

    Stands in for a strategy that sized its vias from elsewhere (the
    hierarchical fallback's default class map, #12222 review).
    """
    import kicad_tools.router.orchestrator as orch_mod

    class _Fake:
        max_strategy_retries = 3

        def __init__(self, pcb, rules, **kwargs):
            self._select_strategy = None

        def route_net(self, net, pads):
            return _FakeResult(vias)

    monkeypatch.setattr(orch_mod, "RoutingOrchestrator", _Fake)


def test_a_via_without_its_ring_is_refused_and_nothing_is_written(tmp_path, monkeypatch):
    pcb = _board(tmp_path, rules={"min_through_hole_diameter": 0.6, "min_via_annular_width": 0.1})
    _orchestrator_emitting([_FakeVia(0.6, 0.6), _FakeVia(0.8, 0.6)], monkeypatch)
    out = pcb.with_name("out.kicad_pcb")

    result = route_net_auto(str(pcb), "SIG_A", output_path=str(out))

    assert result["success"] is False
    assert not out.exists()
    message = result["error_message"]
    assert "1 via(s) at 0.6mm around a 0.6mm drill" in message
    assert "0mm of copper per side" in message and "requires 0.1mm" in message
    assert "refusing to write" in message


def test_the_refusal_scales_with_the_ring_rule(tmp_path, monkeypatch):
    """A via that satisfies the stock ring still fails a thicker project rule."""
    pcb = _board(tmp_path, rules={"min_via_annular_width": 0.2})
    _orchestrator_emitting([_FakeVia(0.7, 0.4)], monkeypatch)  # 0.15 mm per side

    result = route_net_auto(str(pcb), "SIG_A")

    assert result["success"] is False
    assert "0.15mm of copper per side" in result["error_message"]
    assert "requires 0.2mm" in result["error_message"]


def test_an_explicit_diameter_is_the_designers_call(tmp_path, monkeypatch):
    """The refusal is for derived sizes; ``--via-diameter`` was warned about instead."""
    pcb = _board(tmp_path, rules={"min_through_hole_diameter": 0.6})
    _orchestrator_emitting([_FakeVia(0.6, 0.6)], monkeypatch)
    out = pcb.with_name("out.kicad_pcb")

    result = route_net_auto(str(pcb), "SIG_A", output_path=str(out), via_diameter=0.6)

    assert result["success"], result
    assert {(v.size, v.drill) for v in PCB.load(str(out)).vias} == {(0.6, 0.6)}
    assert any("min_via_annular_width" in w for w in result["warnings"])


def test_a_failed_route_is_not_reported_as_a_ring_refusal(tmp_path, monkeypatch):
    """Nothing would have been written anyway; the router's own error stands."""
    import kicad_tools.router.orchestrator as orch_mod

    class _Failed(_FakeResult):
        def __init__(self) -> None:
            super().__init__([_FakeVia(0.6, 0.6)])
            self.success = False

        def to_dict(self) -> dict:
            return {**super().to_dict(), "success": False}

    class _Fake:
        max_strategy_retries = 3

        def __init__(self, pcb, rules, **kwargs):
            self._select_strategy = None

        def route_net(self, net, pads):
            return _Failed()

    monkeypatch.setattr(orch_mod, "RoutingOrchestrator", _Fake)
    pcb = _board(tmp_path, rules={"min_through_hole_diameter": 0.6})

    result = route_net_auto(str(pcb), "SIG_A")

    assert result["success"] is False
    assert "refusing to write" not in (result.get("error_message") or "")


# --- the calculation ----------------------------------------------------------


def test_board_size_rules_couple_the_drill_and_the_diameter(tmp_path):
    """The diameter floor follows the drill through the ring, before any flag."""
    rules, minimums = board_size_rules(_board(tmp_path, rules={"min_through_hole_diameter": 0.6}))

    assert (rules.min_via_drill, rules.min_via_diameter) == (0.6, 0.8)
    assert minimums == ProjectSizeMinimums(via_drill=0.6)


def test_board_size_rules_keep_the_larger_diameter_and_lower_nothing(tmp_path):
    rules, _ = board_size_rules(
        _board(tmp_path, rules={"min_via_diameter": 0.9, "min_through_hole_diameter": 0.4})
    )

    assert (rules.min_via_drill, rules.min_via_diameter) == (0.4, 0.9)

    rules, _ = board_size_rules(_board(tmp_path, rules={"min_through_hole_diameter": 0.1}))

    assert (rules.min_via_drill, rules.min_via_diameter) == (0.3, 0.6)  # built-ins stay


def test_project_ring_minimum_is_read_from_the_kicad_pro(tmp_path):
    pcb = _board(tmp_path, rules={"min_via_annular_width": 0.15})

    assert read_project_size_minimums(pcb) == ProjectSizeMinimums(via_annular_width=0.15)


@pytest.mark.parametrize("value", [None, 0, "0.0"])
def test_a_project_without_a_ring_rule_gets_the_stock_ring(tmp_path, value):
    """0 is KiCad's "no minimum"; the stock ring still applies, so no ringless via."""
    rules = {} if value is None else {"min_via_annular_width": value}
    minimums = read_project_size_minimums(_board(tmp_path, rules=rules))

    assert minimums.via_annular_width is None
    assert minimums.via_ring_floor() == STOCK_VIA_ANNULAR_WIDTH == 0.1
    assert minimums.via_diameter_floor(0.6) == 0.8


def test_ring_floor_is_stated_on_the_nanometre_grid():
    """``0.7 + 2 * 0.1`` is not ``0.9`` in binary floating point; a preview prints it."""
    assert ProjectSizeMinimums(via_annular_width=0.1).via_diameter_floor(0.7) == 0.9
    assert ProjectSizeMinimums(via_annular_width=0.075).via_diameter_floor(0.45) == 0.6
