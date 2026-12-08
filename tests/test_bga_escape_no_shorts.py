"""Issue #11656: a BGA ring escape must never land copper on another net's ball.

On ``kct route`` of the pcb-router ``examples/fpga-adc`` board (U1: a 324-ball
18x18 BGA, 0.4 mm circles at 0.8 mm pitch, unrouted) the escape prephase
emitted 13 copper overlaps at U1 -- the run's whole ``shorting_items`` count
-- before any global routing ran: 5 vias and 8 stubs of one net lying on the
ball beside them (``BUS_DA11`` on ``U1.M1``, ``PCIE_PER0_P_C`` on ``U1.H1``,
``BUS_DB0`` on ``U1.K1``, ...).

``EscapeRouter._bga_pad_escape`` built every inner-ring dogbone at a fixed
``via_spacing`` from the ball centre, radially toward the nearest package
edge, and returned it unvalidated whenever the board carried no routed copper
yet. With kct's resolved rules (via 0.6 mm, clearance 0.15 mm) ``via_spacing``
is 0.75 mm, so the via centre landed 0.05 mm from the outward neighbour's
centre: the 0.75 mm approach track and the via both sat on that ball.

These tests rebuild that geometry synthetically and assert the invariant the
fix installs: no escape copper (stub or via, with or without routed copper on
the board) comes within clearance of a pad on another net, and a ball with no
clean dogbone is left to the main router instead of being shorted onto its
neighbour. The oracle below is independent of kct's own validators (discs and
capsules measured directly), so it cannot pass merely by sharing a bug with
the code under test.
"""

from __future__ import annotations

import math

import pytest

from kicad_tools.router.escape import EscapeRouter
from kicad_tools.router.grid import RoutingGrid
from kicad_tools.router.layers import Layer
from kicad_tools.router.primitives import Pad, Route, Segment, Via
from kicad_tools.router.rules import DesignRules

# JEDEC ball lettering skips I, O, Q and S: 18 rows A..V.
_BGA_ROWS = "ABCDEFGHJKLMNPRTUV"
_PITCH = 0.8
_BALL_MM = 0.4
_ORIGIN = 20.0


def _rules(**overrides) -> DesignRules:
    """kct's resolved rules for the reproduction board (via_spacing = 0.75 mm)."""
    kwargs = {
        "trace_width": 0.2,
        "trace_clearance": 0.15,
        "via_drill": 0.3,
        "via_diameter": 0.6,
        "via_clearance": 0.15,
        "grid_resolution": 0.1,
    }
    kwargs.update(overrides)
    return DesignRules(**kwargs)


def _ball(
    col: int, row: int, net: int, net_name: str, pitch: float = _PITCH, ball_mm: float = _BALL_MM
) -> Pad:
    """One SMD ball; the pin name is <row letter><column number> as on U1."""
    return Pad(
        x=_ORIGIN + col * pitch,
        y=_ORIGIN + row * pitch,
        width=ball_mm,
        height=ball_mm,
        net=net,
        net_name=net_name,
        layer=Layer.F_CU,
        ref="U1",
        pin=f"{_BGA_ROWS[row]}{col + 1}",
        through_hole=False,
        shape="circle",
    )


def _fpga_adc_u1_balls(pitch: float = _PITCH, ball_mm: float = _BALL_MM) -> list[Pad]:
    """The 18x18 ball field with the reported H2-on-H1 pattern and a net-0 one.

    ``H1`` sits on the left edge column; ``H2`` is the ball inward of it.
    ``H2``'s radial direction is WEST, so its dogbone is aimed straight at
    ``H1`` -- the ``PCIE_PER0_P_C`` on ``PCIE_PER0_N_C`` short. ``K2`` mirrors
    it with an *unconnected* outward ball (the ``PCIE_PERST_N`` on ``U1.L15``
    case): a net-0 ball is still copper. Every other ball is net 0.
    """
    balls = [_ball(col, row, 0, "", pitch, ball_mm) for row in range(18) for col in range(18)]
    for pin, net, name in (
        ("H1", 1, "PCIE_PER0_N_C"),
        ("H2", 2, "PCIE_PER0_P_C"),
        ("K2", 3, "PCIE_PERST_N"),
        ("A1", 4, "CORNER"),
    ):
        pad = pad_at(balls, pin)
        pad.net = net
        pad.net_name = name
    return balls


def pad_at(balls: list[Pad], pin: str) -> Pad:
    return next(b for b in balls if b.pin == pin)


# --- independent geometry oracle -------------------------------------------


def _via_spans_f_cu(via: Via) -> bool:
    lo, hi = via.drilled_layers
    order = list(Layer)
    a, b = order.index(lo), order.index(hi)
    return a <= order.index(Layer.F_CU) <= b if a <= b else b <= order.index(Layer.F_CU) <= a


def _gap_to_ball(item: Segment | Via, pad: Pad) -> float | None:
    """Edge-to-edge copper gap between ``item`` and an F.Cu ball (None = no shared layer)."""
    ball_radius = pad.width / 2
    if isinstance(item, Via):
        if not _via_spans_f_cu(item):
            return None
        return math.hypot(item.x - pad.x, item.y - pad.y) - item.diameter / 2 - ball_radius
    if item.layer != pad.layer:
        return None
    dx, dy = item.x2 - item.x1, item.y2 - item.y1
    length2 = dx * dx + dy * dy
    if length2 == 0:
        distance = math.hypot(pad.x - item.x1, pad.y - item.y1)
    else:
        t = max(0.0, min(1.0, ((pad.x - item.x1) * dx + (pad.y - item.y1) * dy) / length2))
        distance = math.hypot(pad.x - (item.x1 + t * dx), pad.y - (item.y1 + t * dy))
    return distance - item.width / 2 - ball_radius


def _foreign_ball_offences(
    items: list[Segment | Via], pads: list[Pad], clearance: float
) -> list[str]:
    """Every escape item closer than ``clearance`` to a ball on another net."""
    offences: list[str] = []
    for item in items:
        for pad in pads:
            if pad.net == item.net:
                continue
            gap = _gap_to_ball(item, pad)
            if gap is not None and gap < clearance - 1e-6:
                kind = "via" if isinstance(item, Via) else f"{item.layer.name} track"
                where = (
                    f"({item.x:.3f}, {item.y:.3f})"
                    if isinstance(item, Via)
                    else f"({item.x1:.3f}, {item.y1:.3f})->({item.x2:.3f}, {item.y2:.3f})"
                )
                offences.append(
                    f"net {item.net} {kind} {where} is {gap:+.3f} mm from "
                    f"U1.{pad.pin} [net {pad.net}] (needs {clearance} mm)"
                )
    return offences


def _escape_items(escapes) -> list[Segment | Via]:
    items: list[Segment | Via] = []
    for escape in escapes:
        items.extend(escape.segments)
        if escape.via is not None:
            items.append(escape.via)
    return items


def _route_items(routes) -> list[Segment | Via]:
    items: list[Segment | Via] = []
    for route in routes:
        items.extend(route.segments)
        items.extend(route.vias)
    return items


def _make_router(pads: list[Pad], rules: DesignRules):
    grid = RoutingGrid(50, 50, rules, origin_x=0, origin_y=0)
    for pad in pads:
        grid.add_pad(pad)
    return EscapeRouter(grid, rules, component_holes=()), grid


# --- tests ------------------------------------------------------------------


class TestBgaRingEscapeNeverShortsNeighbourBalls:
    @pytest.mark.parametrize(
        ("pitch", "ball_mm"),
        [(0.8, 0.4), (0.65, 0.3), (0.5, 0.25)],
        ids=["0.8mm", "0.65mm", "0.5mm"],
    )
    def test_no_escape_copper_touches_another_nets_ball_on_an_unrouted_board(
        self, pitch: float, ball_mm: float
    ):
        """The regression: H2's dogbone must not land on H1 (Issue #11656)."""
        rules = _rules()
        router, _grid = _make_router(pads := _fpga_adc_u1_balls(pitch, ball_mm), rules)
        assert math.isclose(router.via_spacing, 0.75)

        escapes = router.generate_escapes(router.analyze_package(pads))
        offences = _foreign_ball_offences(_escape_items(escapes), pads, rules.trace_clearance)
        assert offences == [], "\n".join(offences)

    def test_offending_inner_ball_is_left_to_the_main_router(self):
        """A ball with no clean dogbone gets no escape instead of a shorting one."""
        rules = _rules()
        router, _grid = _make_router(pads := _fpga_adc_u1_balls(), rules)

        escapes = router.generate_escapes(router.analyze_package(pads))
        escaped_pins = {escape.pad.pin for escape in escapes}

        # Every candidate dogbone of H2 (0.8 mm pitch, 0.6 mm via) sits on a
        # neighbouring ball, so it must be skipped -- never emitted.
        assert "H2" not in escaped_pins
        # K2's outward ball is unconnected: net-0 copper is still copper.
        assert "K2" not in escaped_pins
        # An edge ball still gets its clean outward escape.
        assert "H1" in escaped_pins

        routes = router.apply_escape_routes(escapes)
        assert {route.net for route in routes} == {1, 4}
        offences = _foreign_ball_offences(_route_items(routes), pads, rules.trace_clearance)
        assert offences == [], "\n".join(offences)

    def test_net_0_ball_is_still_copper(self):
        """A dogbone may not land on an *unconnected* ball either."""
        rules = _rules()
        pads = [_ball(col, row, 0, "") for row in range(18) for col in range(18)]
        pad_at(pads, "K2").net = 3
        pad_at(pads, "K2").net_name = "PCIE_PERST_N"
        router, _grid = _make_router(pads, rules)

        escapes = router.generate_escapes(router.analyze_package(pads))

        assert [escape.pad.pin for escape in escapes] == []

    def test_same_gate_applies_with_routed_copper_on_the_board(self):
        """Pre-existing copper does not switch the pad gate off (or on): same result."""
        rules = _rules()
        router, grid = _make_router(pads := _fpga_adc_u1_balls(), rules)
        package = router.analyze_package(pads)
        unrouted = router.generate_escapes(package)
        grid.mark_route(
            Route(
                net=99,
                net_name="retained",
                segments=[
                    Segment(
                        _ORIGIN + 8.5 * _PITCH,
                        _ORIGIN - 4.0,
                        _ORIGIN + 8.5 * _PITCH,
                        _ORIGIN - 1.0,
                        0.2,
                        Layer.B_CU,
                        99,
                    )
                ],
            )
        )

        routed = router.generate_escapes(package)

        assert [(e.pad.pin, e.escape_point) for e in routed] == [
            (e.pad.pin, e.escape_point) for e in unrouted
        ]
        offences = _foreign_ball_offences(_escape_items(routed), pads, rules.trace_clearance)
        assert offences == [], "\n".join(offences)


class TestBgaRingEscapeStillEmitsCleanDogbones:
    def test_legal_radial_dogbone_is_kept(self):
        """Positive control: the gate rejects the collision, not the dogbone.

        At 1.27 mm pitch with a 0.45 mm via the radial dogbone clears the
        outward ball by the full clearance, so the via is kept. ``B2`` sits
        in an odd ring: its landing stub runs on B.Cu under the balls and is
        clean, so it is kept too. ``B3`` sits in an even ring, whose landing
        stub runs on F.Cu straight across ``A3``: the via stays, the stub is
        dropped and the main router continues from the barrel.
        """
        rules = _rules(
            trace_width=0.127,
            trace_clearance=0.127,
            via_drill=0.2,
            via_diameter=0.45,
            via_clearance=0.127,
        )
        balls = [
            _ball(col, row, net + 1, f"N{net + 1}", pitch=1.27)
            for net, (row, col) in enumerate((r, c) for r in range(7) for c in range(7))
        ]
        router, _grid = _make_router(balls, rules)

        escapes = router.generate_escapes(router.analyze_package(balls))

        by_pin = {escape.pad.pin: escape for escape in escapes}
        b2, b3 = pad_at(balls, "B2"), pad_at(balls, "B3")
        assert by_pin["B2"].via_pos == pytest.approx((b2.x, b2.y - router.via_spacing))
        assert by_pin["B2"].escape_point == pytest.approx((b2.x, _ORIGIN - router.escape_clearance))
        assert [seg.layer for seg in by_pin["B2"].segments] == [Layer.F_CU, Layer.B_CU]
        assert by_pin["B3"].via_pos == pytest.approx((b3.x, b3.y - router.via_spacing))
        assert by_pin["B3"].escape_point == by_pin["B3"].via_pos
        assert [seg.layer for seg in by_pin["B3"].segments] == [Layer.F_CU]
        offences = _foreign_ball_offences(_escape_items(escapes), balls, rules.trace_clearance)
        assert offences == [], "\n".join(offences)
