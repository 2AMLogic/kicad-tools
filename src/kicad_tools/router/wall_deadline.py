"""Process-wide wall-clock deadline for a bounded routing excursion (#5923).

The corridor-yield recovery (#4463) re-runs the caller's whole main routing
strategy once.  A stage ``timeout`` alone cannot bound that re-run's wall
time: ``route_all_negotiated`` checks its stage budget only BETWEEN nets, so
a search already in flight overruns it, and the post-loop clearance pass and
post-negotiation sweep run on allowances of their own after it.  Measured on
board 06 (#5923 A/B): a 223.5 s stage cap produced a 361.1 s re-run.

This module carries ONE absolute deadline that every stage of the excursion
sees:

* :func:`deadline` -- context manager that installs ``now + seconds`` for the
  duration of a block (nested blocks keep the tighter deadline) and always
  restores the previous value on exit, including on an exception.
* :func:`clamp_search_timeout` -- the per-search choke point.  Both A*
  entry points (``CppPathfinder.route`` and the pure-Python
  ``Router.route``) pass their ``per_net_timeout`` through it, so no single
  search can run past the deadline by more than the backend's own deadline
  check granularity (the C++ search samples its clock every 1024 node
  expansions).  Once the deadline is spent every search gets
  :data:`MIN_SEARCH_TIMEOUT_S` and gives up almost immediately.
* :func:`remaining` / :func:`clamp_epoch_deadline` -- for the stages that
  keep their own ``time.time()`` ceilings (clearance correction, rescue
  sweep) so they stop or skip at the deadline instead of starting a fresh
  allowance.

* :func:`abandon` -- a stage whose remaining work cannot be cut short
  safely and cannot be afforded in the time left (``route_all_negotiated``'s
  DRC safety-net demotes, ~12 s of geometry checks on board 06) skips that
  work and marks the excursion ABANDONED instead.  The copper it leaves
  behind has not been through the safety nets, so **the caller that
  installed the deadline must discard the excursion's result when**
  :attr:`Excursion.abandoned` **is set** -- installing a deadline is a
  promise to do so.  The corridor-yield re-run is transactional (it reverts
  to the first pass), which is what makes this safe there.

What it does NOT bound: pure-Python work already running when the deadline
passes (grid marking, rollback and best-snapshot restore, the clearance
pass's up-front validation, a safety-net pass that outran its cost
estimate, ``_finalize_routing``).  That is the residual overrun; callers must
state the figure they measured rather than claim an exact bound.

No deadline is installed outside an explicit :func:`deadline` block, so every
normal routing call is unaffected (all helpers are identity functions then).

The per-thread *search wall* (Issue #11860) is the second, narrower bound:
:func:`search_wall` installs ``now + seconds`` for the enclosed block and
:func:`clamp_search_timeout` clamps to it exactly as to an excursion
deadline.  The negotiated initial pass binds one around each net so a net
that drops to the pure-Python A* fallback cannot run past the stage budget:
the per-net cap alone does not bound it, because one ``route()`` call may
run several searches (the slit-band retry, the escape-hint multiplier), each
of which would otherwise start on a fresh copy of the cap.  Unlike an
excursion deadline the search wall is not process-wide -- the region-parallel
initial pass routes nets on worker threads, each with its own wall -- and it
is read ONLY by the search choke points.  It never reaches :func:`expired`,
:func:`remaining` or :func:`abandon`, so binding one promises nothing about
the result and leaves every pure-Python stage that polls the excursion
deadline alone.
"""

from __future__ import annotations

import contextlib
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass

# Floor handed to a search once the deadline is spent.  It must stay > 0:
# both backends treat ``0`` / ``None`` as "no deadline" (unbounded).
MIN_SEARCH_TIMEOUT_S: float = 0.01

_deadline_monotonic: float | None = None

# Issue #11860: this thread's search wall, as an absolute ``time.monotonic()``
# deadline (``None`` / attribute absent when none is bound).
_search_wall = threading.local()


@dataclass
class Excursion:
    """State of one :func:`deadline` block, yielded to its installer."""

    seconds: float | None
    abandoned: bool = False
    abandon_reason: str | None = None


_excursion: Excursion | None = None


def active() -> bool:
    """True while a :func:`deadline` block is installed."""
    return _deadline_monotonic is not None


def remaining() -> float | None:
    """Seconds left before the installed deadline (may be negative).

    ``None`` when no deadline is installed.
    """
    if _deadline_monotonic is None:
        return None
    return _deadline_monotonic - time.monotonic()


def expired() -> bool:
    """True when a deadline is installed and has passed."""
    left = remaining()
    return left is not None and left <= 0.0


def search_wall_remaining() -> float | None:
    """Seconds left before this thread's search wall (may be negative).

    ``None`` when no search wall is bound on this thread.
    """
    wall: float | None = getattr(_search_wall, "deadline", None)
    if wall is None:
        return None
    return wall - time.monotonic()


def search_wall_deadline() -> float | None:
    """The absolute ``time.monotonic()`` deadline of this thread's search wall."""
    wall: float | None = getattr(_search_wall, "deadline", None)
    return wall


def _clamp_to(per_net_timeout: float | None, left: float | None) -> float | None:
    """``min(per_net_timeout, left)`` against one bound.

    An unbudgeted search (``None`` / ``<= 0``) gets ``left`` instead, and
    ``left`` is floored at :data:`MIN_SEARCH_TIMEOUT_S`.  ``left is None``
    (no such bound installed) returns ``per_net_timeout`` untouched.
    """
    if left is None:
        return per_net_timeout
    left = max(MIN_SEARCH_TIMEOUT_S, left)
    if per_net_timeout is None or per_net_timeout <= 0:
        return left
    return min(float(per_net_timeout), left)


def clamp_search_timeout(per_net_timeout: float | None) -> float | None:
    """Clamp one A* search's wall budget to the tightest bound installed.

    Returns ``per_net_timeout`` unchanged when neither an excursion deadline
    nor a search wall is installed.  Otherwise returns
    ``min(per_net_timeout, time left)`` -- an unbudgeted search
    (``None`` / ``<= 0``) gets the time left -- floored at
    :data:`MIN_SEARCH_TIMEOUT_S` so a spent bound yields a near-instant
    search failure rather than an unbounded one.
    """
    lefts = [left for left in (remaining(), search_wall_remaining()) if left is not None]
    return _clamp_to(per_net_timeout, min(lefts) if lefts else None)


def clamp_search_wall(per_net_timeout: float | None) -> float | None:
    """Clamp one A* search's wall budget to this thread's search wall alone.

    Issue #11860: the choke point for a search that runs INSIDE a
    :func:`search_wall` block after the entry clamp has already passed --
    the C++ backend's slit-band and escape-fence retries each launch a
    fresh search on a fresh copy of the entry budget.  Same shape as
    :func:`clamp_search_timeout`; an excursion deadline is not consulted
    here (the entry clamp already applied it).
    """
    return _clamp_to(per_net_timeout, search_wall_remaining())


def clamp_search_wall_deadline(deadline: float | None) -> float | None:
    """Clamp an absolute ``time.monotonic()`` search deadline to the search wall.

    Issue #11860: the pure-Python search derives its deadline from the
    entry budget times the escape-hint multiplier, which would start past
    the wall.  ``None`` in, no wall bound -> ``None`` out (unbounded).
    """
    wall = search_wall_deadline()
    if wall is None:
        return deadline
    return wall if deadline is None else min(deadline, wall)


def clamp_epoch_deadline(epoch_deadline: float | None) -> float | None:
    """Clamp an absolute ``time.time()`` deadline to the installed one.

    ``None`` in, no deadline installed -> ``None`` out (unbounded, as before).
    """
    left = remaining()
    if left is None:
        return epoch_deadline
    ours = time.time() + left
    return ours if epoch_deadline is None else min(epoch_deadline, ours)


@contextlib.contextmanager
def suspended() -> Iterator[None]:
    """Hide every installed bound for the duration of a block.

    For work whose result must not depend on wall time (issue #7832: the
    stuck classifier's routability probe is bounded by an iteration count
    only, so its verdict is machine-independent).  Inside the block every
    helper behaves as if no deadline were installed -- the search wall of
    this thread included; the previous values are restored on exit,
    including on an exception.
    """
    global _deadline_monotonic, _excursion
    saved = (_deadline_monotonic, _excursion)
    saved_wall = getattr(_search_wall, "deadline", None)
    _deadline_monotonic, _excursion = None, None
    _search_wall.deadline = None
    try:
        yield
    finally:
        _deadline_monotonic, _excursion = saved
        _search_wall.deadline = saved_wall


@contextlib.contextmanager
def search_wall(seconds: float | None) -> Iterator[None]:
    """Install ``now + seconds`` as this thread's search wall for a block.

    Issue #11860.  ``None`` installs nothing.  A nested block never loosens
    an outer wall.  The previous value is restored on exit, exception or
    not.  Only the search choke points read it (:func:`clamp_search_timeout`
    and the ``clamp_search_wall*`` helpers); see the module docstring.
    """
    previous = getattr(_search_wall, "deadline", None)
    if seconds is not None:
        mine = time.monotonic() + max(0.0, float(seconds))
        _search_wall.deadline = mine if previous is None else min(previous, mine)
    try:
        yield
    finally:
        _search_wall.deadline = previous


def abandon(reason: str) -> bool:
    """Mark the innermost installed excursion abandoned (see module doc).

    Returns ``True`` when an excursion was marked -- the caller may then skip
    work whose result the installer is obliged to discard.  Returns
    ``False`` (and the caller must do the work) when no deadline is
    installed.
    """
    if _excursion is None or _deadline_monotonic is None:
        return False
    if not _excursion.abandoned:
        _excursion.abandoned = True
        _excursion.abandon_reason = reason
    return True


@contextlib.contextmanager
def deadline(seconds: float | None) -> Iterator[Excursion]:
    """Install ``now + seconds`` as the deadline for the enclosed block.

    ``None`` installs nothing.  A nested block never loosens an outer
    deadline.  The previous value is restored on exit, exception or not.
    Yields the block's :class:`Excursion`; its ``abandoned`` flag must be
    honoured by the installer.
    """
    global _deadline_monotonic, _excursion
    previous = _deadline_monotonic
    previous_excursion = _excursion
    state = Excursion(seconds=seconds)
    if seconds is not None:
        mine = time.monotonic() + max(0.0, float(seconds))
        _deadline_monotonic = mine if previous is None else min(previous, mine)
        _excursion = state
    try:
        yield state
    finally:
        _deadline_monotonic = previous
        _excursion = previous_excursion
