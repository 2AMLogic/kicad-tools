"""``BoardRulesCollisionChecker`` fails closed on incomplete input (Issue #11054).

The #10980 wrapper documents itself as conservative when a rule condition is
undecided.  Two incomplete-input paths were not: a routed neighbour whose net
id had no resolvable name was handed to ``BoardClearanceRules`` as ``""`` --
*unassigned copper*, a decided value -- so every ``NetName`` condition
evaluated ``False`` and the conditional rule was skipped; and a wrapper built
with no grid (``TraceOptimizer(..., board_rules=...)`` over a checker that
exposes no ``grid``) enforced nothing at all.  Both are reachable through the
public ``board_rules=`` kwarg, where ``router`` is ``None`` by construction,
so every wrapper here is built the way that kwarg builds it: by
``board_rules_collision_checker(inner, None, rules)``, whose ``id_to_name``
comes only from the grid's own routes and pads.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

from kicad_tools.core.types import CopperLayer as Layer
from kicad_tools.router.board_clearance_rules import BoardClearanceRules, DruRule
from kicad_tools.router.optimizer.trace import (
    BoardRulesCollisionChecker,
    TraceOptimizer,
    board_rules_collision_checker,
)
from kicad_tools.router.primitives import Pad, Route, Segment, Via

#: ``A.NetName == '/SCAP_POS' && B.NetName == '/V_BANK_POS_SENSE'`` -> 2.05 mm,
#: ten times the 0.20 mm ``Default`` class the same pair gets otherwise.
_RULES = BoardClearanceRules(
    class_clearance={"Default": 0.2},
    dru_rules=[
        DruRule(
            "bank feedback",
            'A.NetName == "/SCAP_POS" && B.NetName == "/V_BANK_POS_SENSE"',
            None,
            (("clearance", 2.05),),
        )
    ],
)
_CANDIDATE_NET = "/SCAP_POS"
_NEIGHBOUR_NET = "/V_BANK_POS_SENSE"
_FOREIGN_X = 139.5

#: A ``/SCAP_POS`` track 1.0 mm (centre to centre) from the foreign copper at
#: ``x = 139.5``: 0.575 .. 0.775 mm edge to edge depending on the neighbour's
#: shape, inside the conditional rule and outside the ``Default`` class.
_NEAR = (140.5, 77.0, 140.5, 79.5, Layer.B_CU, 0.25, 1)
#: The same track 3.0 mm away: outside the conditional rule too.
_FAR = (142.5, 77.0, 142.5, 79.5, Layer.B_CU, 0.25, 1)


def _segment(net: int, net_name: str) -> Segment:
    return Segment(_FOREIGN_X, 78.1, _FOREIGN_X, 78.4, 0.20, Layer.B_CU, net, net_name=net_name)


def _via(net: int, net_name: str) -> Via:
    return Via(_FOREIGN_X, 78.25, 0.3, 0.6, (Layer.F_CU, Layer.B_CU), net, net_name=net_name)


def _pad(net: int, net_name: str) -> Pad:
    return Pad(_FOREIGN_X, 78.25, 0.3, 0.3, net, net_name, layer=Layer.B_CU)


def _candidate_net_route() -> Route:
    """Named copper on the candidate's net, far from everything: seeds its name."""
    return Route(
        net=1,
        net_name=_CANDIDATE_NET,
        segments=[
            Segment(100.0, 100.0, 101.0, 100.0, 0.25, Layer.B_CU, 1, net_name=_CANDIDATE_NET)
        ],
    )


def _grid(*, routes: list[Route] | None = None, pads: tuple[Pad, ...] = ()) -> SimpleNamespace:
    """The slice of ``RoutingGrid`` the wrapper reads: copper, pads, layers, rules."""
    return SimpleNamespace(
        routes=[_candidate_net_route(), *(routes or [])],
        pads=pads,
        rules=SimpleNamespace(trace_clearance=0.2),
        layer_to_index={Layer.F_CU.value: 0, Layer.B_CU.value: 1}.__getitem__,
    )


class _Inner:
    """A ``CollisionChecker`` over ``grid`` that approves every path itself."""

    def __init__(self, grid: SimpleNamespace | None = None) -> None:
        self.grid = grid

    def path_is_clear(self, *args: object, **kwargs: object) -> bool:
        return True


def _wrap(inner: _Inner) -> BoardRulesCollisionChecker:
    """Build the wrapper through the ``router=None`` entry point."""
    wrapped = board_rules_collision_checker(inner, None, _RULES)
    assert isinstance(wrapped, BoardRulesCollisionChecker)
    return wrapped


# ---------------------------------------------------------------------------
# Path 1: an unresolvable neighbour net name must be unknown, not unassigned
# ---------------------------------------------------------------------------


def test_unresolved_segment_net_name_keeps_conditional_rule():
    """A segment on net 2 with no name anywhere is NOT unassigned copper."""
    checker = _wrap(_Inner(_grid(routes=[Route(net=2, net_name="", segments=[_segment(2, "")])])))

    assert checker.id_to_name.get(2) is None, "fixture: net 2 must be unresolvable"
    assert checker.path_is_clear(*_NEAR) is False, (
        "conditional rule was skipped: the unnamed net 2 read as unassigned copper"
    )


def test_segment_net_name_resolved_from_its_route_keeps_conditional_rule():
    """Control: the same geometry with the name resolvable is refused identically."""
    checker = _wrap(
        _Inner(_grid(routes=[Route(net=2, net_name=_NEIGHBOUR_NET, segments=[_segment(2, "")])]))
    )

    assert checker.id_to_name.get(2) == _NEIGHBOUR_NET
    assert checker.path_is_clear(*_NEAR) is False


def test_unresolved_via_net_name_keeps_conditional_rule():
    checker = _wrap(_Inner(_grid(routes=[Route(net=2, net_name="", vias=[_via(2, "")])])))

    assert checker.path_is_clear(*_NEAR) is False, (
        "conditional rule was skipped: the unnamed net 2 via read as unassigned copper"
    )


def test_unresolved_pad_net_name_keeps_conditional_rule():
    checker = _wrap(_Inner(_grid(pads=(_pad(2, ""),))))

    assert checker.path_is_clear(*_NEAR) is False, (
        "conditional rule was skipped: the unnamed net 2 pad read as unassigned copper"
    )


def test_unresolved_neighbour_is_conservative_not_blanket():
    """Unknown narrows to the rule's clearance; it does not refuse every path."""
    checker = _wrap(_Inner(_grid(routes=[Route(net=2, net_name="", segments=[_segment(2, "")])])))

    assert checker.path_is_clear(*_FAR) is True


def test_unassigned_net_zero_neighbour_stays_decided():
    """Net 0 IS unassigned copper: its ``""`` is a decided value, kept as is."""
    checker = _wrap(_Inner(_grid(routes=[Route(net=0, net_name="", segments=[_segment(0, "")])])))

    assert checker.path_is_clear(*_NEAR) is True


# ---------------------------------------------------------------------------
# Path 2: a wrapper with no grid must enforce nothing less than "no change"
# ---------------------------------------------------------------------------


def test_factory_without_router_or_grid_fails_closed():
    wrapped = _wrap(_Inner(None))

    assert wrapped.grid is None
    assert wrapped.path_is_clear(*_NEAR) is False, (
        "no grid to evaluate the rules against, yet the path was approved"
    )


def test_factory_without_router_or_grid_warns(caplog: pytest.LogCaptureFixture):
    with caplog.at_level(logging.WARNING, logger="kicad_tools.router.optimizer.trace"):
        _wrap(_Inner(None))

    assert "grid" in caplog.text


def test_public_board_rules_kwarg_over_gridless_checker_refuses_every_move():
    """``TraceOptimizer(..., board_rules=...)`` is the ``router=None`` entry point."""
    optimizer = TraceOptimizer(collision_checker=_Inner(None), board_rules=_RULES)

    assert isinstance(optimizer.collision_checker, BoardRulesCollisionChecker)
    assert optimizer.collision_checker.grid is None

    segments = [
        Segment(0, 0, 1, 0, 0.25, Layer.F_CU, 1),
        Segment(1, 0, 2, 0, 0.25, Layer.F_CU, 1),
    ]
    assert len(optimizer.merge_collinear(segments)) == 2, (
        "a merge was approved although the conditional rules could not be evaluated"
    )


def test_gridless_checker_without_rules_is_left_alone():
    """Control: no conditional rule -> no wrapper -> the inner checker decides."""
    inner = _Inner(None)
    plain = BoardClearanceRules(class_clearance={"Default": 0.2})

    assert board_rules_collision_checker(inner, None, plain) is inner
    optimizer = TraceOptimizer(collision_checker=inner, board_rules=plain)
    segments = [
        Segment(0, 0, 1, 0, 0.25, Layer.F_CU, 1),
        Segment(1, 0, 2, 0, 0.25, Layer.F_CU, 1),
    ]
    assert len(optimizer.merge_collinear(segments)) == 1
