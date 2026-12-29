"""Interrupt a finishing stage that outlives ``kct route --timeout`` (#11962).

The finishing stages decide whether to *start* from a cost estimate, and an
estimate can be badly wrong: a KiCad oracle completion attempt on 420 pour
links ran for over two minutes against an estimate of a few seconds, and the
supervisor killed the run.  :func:`hard_time_limit` bounds such a stage while
it runs.  The caller owns the clean-up: whatever the block was writing may be
half done when :class:`HardTimeLimit` arrives.

A timer thread signals the main thread with ``SIGUSR1``, which interrupts a
blocking ``subprocess`` wait (the child is then killed by ``subprocess.run``)
as well as pure Python.  ``SIGALRM`` is left alone: pytest-timeout and the
native-permit queue credit (``native_concurrency``) both own it.  A single
long native call is only interrupted once it returns.
"""

from __future__ import annotations

import contextlib
import signal
import threading
from collections.abc import Iterator
from typing import Any


class HardTimeLimit(BaseException):
    """The enclosing :func:`hard_time_limit` expired.

    A ``BaseException`` so the finishing stages' advisory ``except Exception``
    handlers cannot swallow it.
    """


_armed: list[bool] = [False]


def _on_signal(_signum: int, _frame: Any) -> None:
    if _armed[0]:
        _armed[0] = False
        raise HardTimeLimit


@contextlib.contextmanager
def hard_time_limit(seconds: float | None) -> Iterator[None]:
    """Raise :class:`HardTimeLimit` in the block after ``seconds``.

    ``None`` is unbounded, and ``seconds <= 0`` raises before the block runs.
    The block runs unbounded where it cannot be interrupted safely: no POSIX
    thread signals (Windows), off the main thread, ``SIGUSR1`` already handled
    by someone else, or inside another limit (the outer bound stands).
    """
    if seconds is None:
        yield
        return
    if seconds <= 0:
        raise HardTimeLimit
    if (
        _armed[0]
        or not hasattr(signal, "pthread_kill")
        or threading.current_thread() is not threading.main_thread()
        or signal.getsignal(signal.SIGUSR1) not in (signal.SIG_DFL, _on_signal)
    ):
        yield
        return
    # The handler stays installed: it is inert when nothing is armed, and
    # restoring SIG_DFL could let a late signal kill the process.
    signal.signal(signal.SIGUSR1, _on_signal)
    main_ident = threading.get_ident()
    timer = threading.Timer(seconds, signal.pthread_kill, (main_ident, signal.SIGUSR1))
    timer.daemon = True
    _armed[0] = True
    try:
        timer.start()
        yield
    finally:
        _armed[0] = False
        timer.cancel()
