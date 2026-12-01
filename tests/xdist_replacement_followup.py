"""Keep an xdist session finishing after a worker crash (Issue #11065).

pytest-xdist 3.8.0 starts a test only after the controller has queued the
*next* command: ``run_one_test`` takes the following item from ``torun`` with a
blocking ``get()`` before it runs the current one, so a node holding exactly
one queued test makes no progress until a ``runtests`` or ``shutdown`` command
arrives. ``LoadScopeScheduling`` (``--dist loadscope`` and ``--dist loadgroup``)
only sends one when the node completes a test, and two paths leave a node in
that state for good once a worker has crashed:

* ``remove_node`` re-queues the dead node's whole ``assigned_work``, which
  still holds every unit the node ever completed. Those empty units sit behind
  the real work, ``_assign_work_unit`` sends nothing for each one it pops, and
  ``shutdown`` is only sent once the queue is empty. A node that pops an empty
  unit with one test left therefore never starts it, and the queue only drains
  through completions that no longer happen.
* The replacement node xdist spawns receives one unit from the ``schedule``
  call its own collection triggers, and nothing after that.

``tests_finished`` needs an empty queue and at most one pending test on every
node, so neither state ever ends the session. Run 46398583950 attempt 1 lost
worker ``gw1`` to a segmentation fault at 55%; the replacement held one test,
the three survivors stalled on one test each, ``gw1``'s own three pending
units stayed at the end of the queue, 99% of the suite finished and the other
seven results never arrived before the job ran into its 120-minute cap.

``wrap_scheduler`` drops completed units from the head of the queue before a
unit is assigned, gives a node added after the initial distribution one more
unit (or ``shutdown``) so it starts, and treats a closed channel as the node
being down instead of letting the send error abort the session.
``idle_report`` names a node that holds pending work without reporting. It is
evaluated from ``pytest_runtest_logreport``, at most once per throttle window
(``idle_interval_s``), so it only speaks while some worker still reports: in a
partial stall the ``gwN holds K pending test(s)`` line reaches the job log
inside the job's cap, but in a total stall no report arrives and nothing is
printed. The ``joined after the initial distribution`` line is written when
the node joins, whatever the other workers are doing, and a worker stuck
inside an open test phase is the opt-in ``scripts/ci/native_observer.py``
sampler's to name (``--outstanding-after``).
"""

from __future__ import annotations

import time
from contextlib import suppress
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from collections.abc import Callable

    from xdist.scheduler.loadscope import LoadScopeScheduling
    from xdist.workermanage import WorkerController

PLUGIN_NAME = "xdist_replacement_followup"
DEFAULT_TIMEOUT_S = 60.0
MAX_IDLE_INTERVAL_S = 10.0


def _pending(sched: LoadScopeScheduling, node: WorkerController) -> int:
    return sched._pending_of(sched.assigned_work.get(node, {}))


def drop_completed_units(sched: LoadScopeScheduling) -> bool:
    """Remove completed units from the head of the queue; return whether real work remains."""
    while sched.workqueue:
        scope, unit = next(iter(sched.workqueue.items()))
        if any(not done for done in unit.values()):
            return True
        del sched.workqueue[scope]
    return False


def ensure_follow_up(sched: LoadScopeScheduling, node: WorkerController) -> str:
    """Queue the follow-up command for a node that joined after the first distribution.

    Returns ``"unit"`` when another unit was assigned, ``"shutdown"`` when the
    node was told to finish, or ``"idle"`` when it holds nothing and the queue
    is empty.
    """
    if node.shutting_down:
        return "shutdown"
    if _pending(sched, node) == 0:
        sched._reschedule(node)
    elif sched.workqueue:
        sched._assign_work_unit(node)
    if node.shutting_down:
        return "shutdown"
    if _pending(sched, node) == 0:
        return "idle"
    if not sched.workqueue:
        node.shutdown()
        return "shutdown"
    return "unit"


def idle_report(
    sched: LoadScopeScheduling,
    seen: dict[WorkerController, float],
    now: float,
    threshold_s: float,
) -> list[str]:
    """Describe nodes holding pending work that have not reported for ``threshold_s``."""
    lines = []
    for node in sched.assigned_work:
        pending = _pending(sched, node)
        if not pending:
            continue
        if now - seen.setdefault(node, now) >= threshold_s:
            idle = now - seen[node]
            lines.append(
                f"{node.gateway.id} holds {pending} pending test(s) and has not "
                f"reported for {idle:.0f}s (Issue #11065)"
            )
            seen[node] = now
    return lines


def idle_interval_s(threshold_s: float) -> float:
    """Seconds between ``idle_report`` evaluations; ``0.0`` turns throttling off."""
    return min(MAX_IDLE_INTERVAL_S, max(0.0, threshold_s / 4.0))


def _is_load_scope(sched: Any) -> bool:
    return callable(getattr(sched, "_reschedule", None)) and callable(
        getattr(sched, "_assign_work_unit", None)
    )


class _State:
    config: Any = None
    sched: Any = None
    initial: set[Any] = set()
    seen: dict[Any, float] = {}
    announce: Callable[[str], None] | None = None
    last_idle_check: float | None = None

    @classmethod
    def threshold_s(cls) -> float:
        timeout = cls.config.getoption("timeout", default=None) if cls.config else None
        return 2.0 * (float(timeout) if timeout else DEFAULT_TIMEOUT_S)


def write_line(message: str) -> None:
    terminal = _State.config.pluginmanager.getplugin("terminalreporter") if _State.config else None
    if terminal is not None:
        terminal.write_line(message)
    else:
        print(message, flush=True)


def wrap_scheduler(sched: Any, config: Any) -> bool:
    """Install the guard for a LoadScope-family scheduler; return whether it applies."""
    if not _is_load_scope(sched):
        return False
    _State.config, _State.sched = config, sched
    _State.initial, _State.seen = set(), {}
    _State.announce = write_line
    _State.last_idle_check = None
    original_assign, original_schedule = sched._assign_work_unit, sched.schedule

    def assign_work_unit(node: Any) -> None:
        if not drop_completed_units(sched):
            node.shutdown()
            return
        # A closed channel means the node is down; its errordown event, already
        # queued, re-queues the unit just popped.
        with suppress(OSError):
            original_assign(node)

    def schedule() -> None:
        late = sched.collection is not None
        if not late:
            _State.initial = set(sched.assigned_work)
        original_schedule()
        for node in sched.assigned_work:
            if node not in _State.initial:
                _State.initial.add(node)
                _State.seen[node] = time.monotonic()
                action = ensure_follow_up(sched, node)
                if _State.announce:
                    _State.announce(
                        f"{node.gateway.id} joined after the initial distribution; "
                        f"follow-up: {action} (Issue #11065)"
                    )

    sched._assign_work_unit = assign_work_unit
    sched.schedule = schedule
    return True


@pytest.hookimpl(hookwrapper=True)
def pytest_xdist_make_scheduler(config: Any, log: Any) -> None:
    outcome = yield
    sched = outcome.get_result()
    if sched is not None:
        wrap_scheduler(sched, config)


@pytest.hookimpl(trylast=True)
def pytest_runtest_logreport(report: Any) -> None:
    now = time.monotonic()
    node = getattr(report, "node", None)
    if node is not None:
        _State.seen[node] = now
    if _State.sched is None:
        return
    threshold_s = _State.threshold_s()
    window = idle_interval_s(threshold_s)
    if _State.last_idle_check is not None and now - _State.last_idle_check < window:
        return
    _State.last_idle_check = now
    for line in idle_report(_State.sched, _State.seen, now, threshold_s):
        write_line(line)
