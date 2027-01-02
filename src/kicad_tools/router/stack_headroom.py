"""Keep a hot pure-Python search off a CPython frame-stack chunk boundary.

CPython 3.11 and 3.12 keep Python frames in per-thread chunks of 16 KiB (3.13.17
and 3.14.9 were measured and do not show the problem below).  When a
call does not fit in the current chunk, the interpreter maps a new one, and it
unmaps that chunk again as soon as the call returns.  A loop whose frame sits
just below the end of a chunk therefore pays one ``mmap``/``munmap`` pair and
several page faults for *every* leaf call it makes.

Whether that happens depends only on how deep the caller happened to be.  The
same failing A* search took ~3 s or 28-61 s according to whether it was entered
from the API, the CLI or an xdist worker (Issue #12375: 3.5 million page faults
against ~5 thousand).

:func:`with_stack_headroom` enters the function through one frame too large for
any partly used chunk, so the interpreter opens a fresh, larger chunk once and
the function runs at the start of its free part.
"""

from __future__ import annotations

import functools
from collections.abc import Callable
from types import FunctionType
from typing import ParamSpec, TypeVar

P = ParamSpec("P")
R = TypeVar("R")

# Stack slots (8 bytes each) reserved by the entry frame.  CPython sizes a new
# chunk as the smallest power-of-two multiple of 16 KiB that holds the frame
# plus 1000 slots: 128 KiB (16384 slots) here.  That leaves ~8000 slots (about
# 63 KiB) for the wrapped function and its callees.  The reserved part is never
# touched, so it costs address space, not memory.  Keep this above half the
# chunk: a nested entry then cannot fit in the remainder and opens its own.
_ENTRY_FRAME_SLOTS = 8300


def with_stack_headroom(func: Callable[P, R]) -> Callable[P, R]:
    """Run ``func`` with a fresh frame-stack chunk below its callees."""

    def enter(*args: P.args, **kwargs: P.kwargs) -> R:
        return func(*args, **kwargs)

    roomy = FunctionType(
        enter.__code__.replace(co_stacksize=_ENTRY_FRAME_SLOTS),
        enter.__globals__,
        enter.__name__,
        enter.__defaults__,
        enter.__closure__,
    )
    return functools.wraps(func)(roomy)
