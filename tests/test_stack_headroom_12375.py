"""Hot router loops do not thrash CPython's frame-stack chunks (Issue #12375).

Entered at an unlucky stack position, the pure-Python A* mapped and unmapped a
stack chunk on every leaf call: 3.5 million page faults, and up to 61 s for a
3 s search.  These tests sweep the entry position and count minor page faults, so
they do not depend on machine speed or load.
"""

from __future__ import annotations

import inspect
import sys
from collections.abc import Callable
from types import FunctionType

import pytest

from kicad_tools.router.failure_analysis import RootCauseAnalyzer
from kicad_tools.router.grid import RoutingGrid
from kicad_tools.router.layers import Layer
from kicad_tools.router.pathfinder import Router
from kicad_tools.router.primitives import Pad
from kicad_tools.router.rules import DesignRules
from kicad_tools.router.stack_headroom import with_stack_headroom

resource = pytest.importorskip("resource")

pytestmark = pytest.mark.skipif(
    sys.platform != "linux" or sys.implementation.name != "cpython",
    reason="counts Linux minor faults caused by CPython's stack chunks",
)

CALLS = 3000


def _leaf(a: int) -> int:
    return a


def _hot_loop() -> None:
    for i in range(CALLS):
        _leaf(i)


def _enter(func: Callable[[], object]) -> object:
    return func()


def _faults(offset: int, func: Callable[[], object]) -> int:
    """Minor faults of ``func()`` entered ``offset`` slots further up the stack."""

    def measure() -> int:
        before = resource.getrusage(resource.RUSAGE_SELF).ru_minflt
        func()
        return resource.getrusage(resource.RUSAGE_SELF).ru_minflt - before

    padded = FunctionType(_enter.__code__.replace(co_stacksize=offset), globals())
    return padded(measure)


def _worst(func: Callable[[], object], step: int = 4) -> int:
    """Worst case over every entry position in one 16 KiB (2048-slot) chunk.

    A frame takes more than ``step`` slots, so the sweep cannot step over the
    window in which the caller still fits in the chunk and its callee does not.
    """
    return max(_faults(offset, func) for offset in range(4, 2100, step))


def test_hot_loop_is_immune_to_entry_position() -> None:
    assert _worst(with_stack_headroom(_hot_loop)) < CALLS // 10


@pytest.mark.skipif(
    sys.version_info >= (3, 13), reason="current 3.13 and 3.14 releases do not thrash"
)
def test_unprotected_hot_loop_thrashes_somewhere() -> None:
    """Control: the sweep above does reach the position that thrashes."""
    assert _worst(_hot_loop) >= CALLS


def test_nested_entry_gets_its_own_headroom() -> None:
    inner = with_stack_headroom(_hot_loop)
    assert _worst(with_stack_headroom(lambda: inner())) < CALLS // 10


def test_wrapper_is_transparent() -> None:
    def func(a: int, *, b: int = 2) -> tuple[int, int]:
        """Doc."""
        return a, b

    wrapped = with_stack_headroom(func)
    assert wrapped(1, b=3) == (1, 3)
    assert wrapped(1) == (1, 2)
    assert (wrapped.__name__, wrapped.__doc__) == ("func", "Doc.")
    assert inspect.signature(wrapped) == inspect.signature(func)

    def boom() -> None:
        raise ValueError("boom")

    with pytest.raises(ValueError, match="boom"):
        with_stack_headroom(boom)()


def _sealed_router() -> tuple[Router, Pad, Pad]:
    """A 5 mm board whose two pads are separated by a full-height wall."""
    rules = DesignRules(grid_resolution=0.25, trace_width=0.2, trace_clearance=0.1)
    grid = RoutingGrid(5.0, 5.0, rules)
    start, end = (
        Pad(x=x, y=2.5, width=0.5, height=0.5, net=1, net_name="N", layer=Layer.F_CU, ref=ref)
        for x, ref in ((1.0, "R1"), (4.0, "R2"))
    )
    grid.add_pad(start)
    grid.add_pad(end)
    for layer in range(grid.num_layers):
        for gy in range(grid.rows):
            cell = grid.cell_at(layer, gy, grid.cols // 2)
            cell.blocked = True
            cell.net = 99
    return Router(grid, rules), start, end


@pytest.mark.parametrize("method", ["route", "route_bidirectional"])
def test_python_search_is_immune_to_entry_position(method: str) -> None:
    router, start, end = _sealed_router()
    search = getattr(router, method)
    assert search(start, end) is None  # warm the caches; the net is sealed off

    # One search makes thousands of leaf calls; thrashing costs a fault each.
    # Its callees nest several frames deep, so a coarser sweep suffices.
    assert _worst(lambda: search(start, end), step=24) < 1000


def test_failure_analysis_scan_is_protected() -> None:
    assert hasattr(RootCauseAnalyzer._compute_clearance_margin, "__wrapped__")
