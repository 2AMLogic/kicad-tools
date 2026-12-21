"""Controls for the xdist worker-crash guard (Issue #11065).

The subprocess control is a bounded two-worker suite in which one worker is
killed mid-test after it has completed other units. Without the guard xdist
3.8.0 re-queues the dead node's completed units, each survivor then pops one of
those empty units with a single test left and never starts it, and the session
never finishes. With the guard every test is reported and pytest's own failure
status (the crashed test) is preserved.

The unit controls drive ``pytest_runtest_logreport`` directly against a fake
clock. Every report brings ``_State.seen`` up to date, but ``idle_report`` —
whose walk over every scope a node was ever assigned grows with the run
(Issue #11132) — is evaluated once per throttle window, and a node that stops
reporting is still named once it has been silent for the threshold.
"""

import functools
import os
import subprocess
import sys
from collections import OrderedDict
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests import conftest as repo_conftest
from tests import xdist_replacement_followup as guard

ROOT = Path(__file__).resolve().parents[1]

CRASHING_SUITE = """
import os, signal, time, types
from pathlib import Path
import pytest

SENTINEL = Path(__file__).with_name("crashed.once")


def _crash():
    # Give the controller time to process this worker's previous completion, so
    # the kill does not race the controller's own reschedule onto this worker.
    time.sleep(0.2)
    if not SENTINEL.exists():
        SENTINEL.write_text("x")
        os.kill(os.getpid(), signal.SIGKILL)


def _pass():
    time.sleep(0.005)


def _named(body, name):
    return types.FunctionType(body.__code__, body.__globals__, name)


for group in range(6):
    for index in range(3):
        fn = pytest.mark.xdist_group(f"group_{group}")(_named(_pass, f"test_group_{group}_{index}"))
        globals()[fn.__name__] = fn
for index in range(300):
    body = _crash if index == 20 else _pass
    fn = _named(body, f"test_single_{index:03d}")
    globals()[fn.__name__] = fn
"""


def test_session_reports_every_test_after_a_worker_crashes(tmp_path):
    (tmp_path / "test_suite.py").write_text(CRASHING_SUITE)
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:cacheprovider",
            "-p",
            "tests.xdist_replacement_followup",
            "-n",
            "2",
            "--dist",
            "loadgroup",
            "-o",
            "addopts=",
            "--timeout=60",
            "-q",
            "test_suite.py",
        ],
        cwd=tmp_path,
        env={
            **os.environ,
            "PYTHONPATH": os.pathsep.join([str(ROOT), os.environ.get("PYTHONPATH", "")]),
        },
        capture_output=True,
        text=True,
        timeout=120,
    )
    output = result.stdout + result.stderr
    assert result.returncode == 1, output
    assert "node down: Not properly terminated" in output
    assert "joined after the initial distribution; follow-up: " in output
    # 318 tests: the crashed test is reported failed once and passes on re-run.
    assert "1 failed, 318 passed" in output
    assert "holds" not in output and "INTERNALERROR" not in output


class _Node:
    def __init__(self, name="gw9", closed=False):
        self.gateway = SimpleNamespace(id=name)
        self.shutting_down = False
        self.closed = closed
        self.sent = []

    def shutdown(self):
        self.shutting_down = True

    def send_runtest_some(self, indices):
        if self.closed:
            raise OSError("cannot send (already closed?)")
        self.sent.append(list(indices))


class _Scheduler:
    """The LoadScopeScheduling surface the guard relies on."""

    def __init__(self, queue=(), assigned=None):
        self.workqueue = OrderedDict(queue)
        self.assigned_work = {} if assigned is None else assigned
        self.collection = ["a"]

    def _pending_of(self, workload):
        return sum(list(unit.values()).count(False) for unit in workload.values())

    def _assign_work_unit(self, node):
        assert self.workqueue
        scope, unit = self.workqueue.popitem(last=False)
        self.assigned_work.setdefault(node, {})[scope] = unit
        node.send_runtest_some([i for i, (_, done) in enumerate(unit.items()) if not done])

    def _reschedule(self, node):
        if node.shutting_down:
            return
        if not self.workqueue:
            node.shutdown()
            return
        if self._pending_of(self.assigned_work.get(node, {})) > 2:
            return
        self._assign_work_unit(node)

    def schedule(self):
        nodes = list(self.assigned_work)
        for node in nodes if self.collection is not None else []:
            self._reschedule(node)
        if self.collection is None:
            for node in nodes:
                self._assign_work_unit(node)


def _config(timeout=None):
    return SimpleNamespace(
        getoption=lambda name, default=None: timeout if name == "timeout" else default,
        pluginmanager=SimpleNamespace(getplugin=lambda name: None),
    )


def _wrapped(queue=(), assigned=None, timeout=None):
    sched = _Scheduler(queue, assigned)
    assert guard.wrap_scheduler(sched, _config(timeout)) is True
    return sched


def test_guard_leaves_other_schedulers_alone():
    assert guard.wrap_scheduler(SimpleNamespace(), _config()) is False


def test_completed_units_are_dropped_before_a_unit_is_assigned():
    sched = _wrapped(
        queue=[("done", {"t0": True}), ("empty", {"t1": True}), ("live", {"t2": False})]
    )
    node = _Node()
    sched._assign_work_unit(node)
    assert node.sent == [[0]]
    assert list(sched.workqueue) == []
    assert sched.assigned_work[node] == {"live": {"t2": False}}


def test_only_completed_units_left_shuts_the_node_down_instead_of_stalling():
    node = _Node()
    sched = _wrapped(queue=[("done", {"t0": True})], assigned={node: {"mine": {"t9": False}}})
    sched._assign_work_unit(node)
    assert node.shutting_down is True and node.sent == []
    assert sched.workqueue == OrderedDict()


def test_closed_channel_is_the_node_being_down_not_a_session_error():
    node = _Node(closed=True)
    sched = _wrapped(queue=[("live", {"t2": False})], assigned={node: {}})
    sched._assign_work_unit(node)
    assert sched.assigned_work[node] == {"live": {"t2": False}}
    assert sched.workqueue == OrderedDict()


@pytest.mark.parametrize(
    "queue,held,expected",
    [
        ([("live", {"t": False}), ("more", {"u": False})], {"first": {"a": False}}, "unit"),
        ([("live", {"t": False})], {"first": {"a": False}}, "shutdown"),
        ([], {"first": {"a": False}}, "shutdown"),
        ([("done", {"t": True})], {"first": {"a": False}}, "shutdown"),
        ([("live", {"t": False})], {}, "shutdown"),
        ([("live", {"t": False}), ("more", {"u": False})], {}, "unit"),
    ],
)
def test_ensure_follow_up_outcomes(queue, held, expected):
    node = _Node()
    sched = _wrapped(queue, assigned={node: held})
    assert guard.ensure_follow_up(sched, node) == expected


def test_schedule_gives_only_nodes_added_after_the_initial_distribution_a_follow_up():
    first, late = _Node("gw0"), _Node("gw2")
    sched = _wrapped(
        queue=[
            ("a", {"t": False}),
            ("b", {"u": False}),
            ("c", {"v": False}),
            ("d", {"w": False}),
            ("e", {"x": False}),
        ],
        assigned={first: {}},
    )
    announced = []
    guard._State.announce = announced.append
    sched.collection = None
    sched.schedule()
    assert first.sent == [[0]] and announced == []
    sched.assigned_work[late] = {}
    sched.collection = ["a", "b", "c"]
    sched.schedule()
    assert first.sent == [[0], [0]]
    assert late.sent == [[0], [0]] and late.shutting_down is False
    assert announced == [
        "gw2 joined after the initial distribution; follow-up: unit (Issue #11065)"
    ]


def test_idle_report_names_a_node_holding_work_without_reporting():
    quiet, busy = _Node("gw4"), _Node("gw0")
    sched = _Scheduler(assigned={quiet: {"u": {"t": False, "s": False}}, busy: {}})
    seen = {quiet: 0.0, busy: 100.0}
    assert guard.idle_report(sched, seen, now=100.0, threshold_s=120.0) == []
    assert guard.idle_report(sched, seen, now=130.0, threshold_s=120.0) == [
        "gw4 holds 2 pending test(s) and has not reported for 130s (Issue #11065)"
    ]
    assert guard.idle_report(sched, seen, now=131.0, threshold_s=120.0) == []
    assert guard.idle_report(sched, seen, now=251.0, threshold_s=120.0) == [
        "gw4 holds 2 pending test(s) and has not reported for 121s (Issue #11065)"
    ]


class _Clock:
    """A stand-in for ``time.monotonic`` that a test advances by hand."""

    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


def _report(node):
    return SimpleNamespace(node=node)


def _stalled_pair(timeout=None):
    """A wrapped scheduler: ``gw4`` holds a test, ``gw0`` has nothing pending."""
    quiet, busy = _Node("gw4"), _Node("gw0")
    _wrapped(assigned={quiet: {"u": {"t": False}}, busy: {}}, timeout=timeout)
    return quiet, busy


def _count_idle_report_work(monkeypatch):
    """Count ``idle_report`` evaluations and the ``_pending`` walks each one makes."""
    evaluations, walks = [], []
    real_report, real_pending = guard.idle_report, guard._pending

    def counting_report(sched, seen, now, threshold_s):
        evaluations.append(now)
        return real_report(sched, seen, now, threshold_s)

    def counting_pending(sched, node):
        walks.append(node)
        return real_pending(sched, node)

    monkeypatch.setattr(guard, "idle_report", counting_report)
    monkeypatch.setattr(guard, "_pending", counting_pending)
    return evaluations, walks


_STATE_FIELDS = ("config", "sched", "initial", "seen", "announce", "last_idle_check")


def _restores_state(test):
    """Put ``_State`` back inside the call phase, before the test's own report lands.

    This session registers the guard too (``tests/conftest.py``), so its live
    ``pytest_runtest_logreport`` runs on the test's call report after the body
    has returned and before any fixture is torn down; with the fakes still in
    ``_State`` it would print a line against the real clock.
    """

    @functools.wraps(test)
    def wrapped(*args, **kwargs):
        state = vars(guard._State)
        saved = {name: state[name] for name in _STATE_FIELDS if name in state}
        try:
            return test(*args, **kwargs)
        finally:
            for name in _STATE_FIELDS:
                if name in saved:
                    setattr(guard._State, name, saved[name])
                elif name in state:
                    delattr(guard._State, name)

    return wrapped


@pytest.fixture
def clock(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(guard, "time", SimpleNamespace(monotonic=clock))
    return clock


@_restores_state
def test_logreport_keeps_seen_current_and_walks_work_once_per_window(clock, monkeypatch):
    quiet, busy = _stalled_pair()
    evaluations, walks = _count_idle_report_work(monkeypatch)
    for index in range(50):
        clock.now = 1000.0 + 0.1 * index
        guard.pytest_runtest_logreport(_report(busy))
    assert evaluations == [1000.0] and walks == [quiet, busy]
    assert guard._State.seen[busy] == clock.now
    clock.now = 1009.99
    guard.pytest_runtest_logreport(_report(busy))
    assert evaluations == [1000.0] and guard._State.seen[busy] == 1009.99
    clock.now = 1010.0
    guard.pytest_runtest_logreport(_report(busy))
    assert evaluations == [1000.0, 1010.0] and walks == [quiet, busy, quiet, busy]


@_restores_state
def test_logreport_names_a_silent_node_from_the_next_report_past_the_threshold(clock, capsys):
    quiet, busy = _stalled_pair()
    guard.pytest_runtest_logreport(_report(quiet))
    for step in range(1, 241):
        clock.now = 1000.0 + 0.5 * step
        guard.pytest_runtest_logreport(_report(busy))
    assert capsys.readouterr().out.splitlines() == [
        "gw4 holds 1 pending test(s) and has not reported for 120s (Issue #11065)"
    ]


@pytest.mark.parametrize(
    "timeout,window", [(None, 10.0), (0, 10.0), (60, 10.0), (20, 10.0), (8, 4.0), (2, 1.0)]
)
@_restores_state
def test_logreport_window_is_a_quarter_of_the_threshold_capped_at_ten_seconds(
    clock, monkeypatch, timeout, window
):
    _stalled_pair(timeout)
    evaluations, _ = _count_idle_report_work(monkeypatch)
    reporter = _Node("gw1")
    guard.pytest_runtest_logreport(_report(reporter))
    clock.now = 1000.0 + window - 0.01
    guard.pytest_runtest_logreport(_report(reporter))
    assert evaluations == [1000.0]
    clock.now = 1000.0 + window
    guard.pytest_runtest_logreport(_report(reporter))
    assert evaluations == [1000.0, 1000.0 + window]


@_restores_state
def test_logreport_does_not_throttle_when_the_threshold_is_not_positive(clock, monkeypatch, capsys):
    _stalled_pair(timeout=-5)
    assert guard._State.threshold_s() == -10.0
    assert guard.idle_interval_s(-10.0) == 0.0 and guard.idle_interval_s(0.0) == 0.0
    evaluations, _ = _count_idle_report_work(monkeypatch)
    for _ in range(3):
        guard.pytest_runtest_logreport(_report(_Node("gw1")))
    line = "gw4 holds 1 pending test(s) and has not reported for 0s (Issue #11065)"
    assert evaluations == [1000.0, 1000.0, 1000.0] and capsys.readouterr().out.splitlines() == [
        line,
        line,
        line,
    ]


@_restores_state
def test_logreport_evaluates_on_the_first_report_of_a_clock_that_starts_at_zero(clock, monkeypatch):
    clock.now = 0.0
    _stalled_pair()
    evaluations, _ = _count_idle_report_work(monkeypatch)
    guard.pytest_runtest_logreport(_report(_Node("gw1")))
    assert evaluations == [0.0] and guard._State.last_idle_check == 0.0
    clock.now = 0.5
    guard.pytest_runtest_logreport(_report(_Node("gw1")))
    assert evaluations == [0.0]


@_restores_state
def test_logreport_without_a_node_evaluates_and_leaves_seen_alone(clock, monkeypatch):
    quiet, _ = _stalled_pair()
    guard._State.seen[quiet] = 999.0
    evaluations, _ = _count_idle_report_work(monkeypatch)
    guard.pytest_runtest_logreport(SimpleNamespace())
    guard.pytest_runtest_logreport(SimpleNamespace(node=None))
    assert evaluations == [1000.0] and guard._State.seen == {quiet: 999.0}
    clock.now = 1010.0
    guard.pytest_runtest_logreport(SimpleNamespace(node=None))
    assert evaluations == [1000.0, 1010.0] and guard._State.seen == {quiet: 999.0}


@_restores_state
def test_wrap_scheduler_resets_the_throttle_window_and_the_threshold_for_the_next_session(
    clock, monkeypatch
):
    _stalled_pair()
    guard.pytest_runtest_logreport(_report(_Node("gw1")))
    assert guard._State.last_idle_check == 1000.0
    clock.now = 1000.5
    evaluations, _ = _count_idle_report_work(monkeypatch)
    _stalled_pair(timeout=8)
    assert guard._State.last_idle_check is None
    assert guard._State.threshold_s() == 16.0
    guard.pytest_runtest_logreport(_report(_Node("gw1")))
    clock.now = 1004.49
    guard.pytest_runtest_logreport(_report(_Node("gw1")))
    clock.now = 1004.5
    guard.pytest_runtest_logreport(_report(_Node("gw1")))
    assert evaluations == [1000.5, 1004.5]


def test_conftest_registers_the_guard_with_the_controller():
    config = pytest.Config.fromdictargs({}, [])
    repo_conftest.pytest_configure(config)
    assert config.pluginmanager.get_plugin(guard.PLUGIN_NAME) is guard


def test_conftest_leaves_the_guard_out_of_a_session_without_xdist():
    config = pytest.Config.fromdictargs({}, ["-p", "no:xdist"])
    assert config.pluginmanager.has_plugin("xdist") is False
    repo_conftest.pytest_configure(config)
    assert config.pluginmanager.get_plugin(guard.PLUGIN_NAME) is None
    config.pluginmanager.check_pending()


def test_conftest_leaves_the_guard_out_when_the_scheduler_hook_is_only_optional():
    """An optional implementation creates a hook caller without a specification."""

    class OptionalScheduler:
        @pytest.hookimpl(optionalhook=True)
        def pytest_xdist_make_scheduler(self, config, log):
            pass

    config = pytest.Config.fromdictargs({}, ["-p", "no:xdist"])
    config.pluginmanager.register(OptionalScheduler())
    assert hasattr(config.hook, "pytest_xdist_make_scheduler")
    repo_conftest.pytest_configure(config)
    assert config.pluginmanager.get_plugin(guard.PLUGIN_NAME) is None
    config.pluginmanager.check_pending()


def test_guard_is_registered_when_xdist_is_loaded_by_module_name():
    """``-p xdist.plugin`` (autoload off) loads xdist without the ``xdist`` name."""
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:cacheprovider",
            "-p",
            "xdist.plugin",
            "-n",
            "2",
            "--dist",
            "loadgroup",
            "--trace-config",
            "-o",
            "addopts=",
            "-q",
            "tests/test_xdist_replacement_followup.py::test_guard_leaves_other_schedulers_alone",
        ],
        cwd=ROOT,
        env={
            **os.environ,
            "PYTHONPATH": os.pathsep.join([str(ROOT), os.environ.get("PYTHONPATH", "")]),
            "PYTEST_ADDOPTS": "",
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        },
        capture_output=True,
        text=True,
        timeout=120,
    )
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "PLUGIN registered: <module 'tests.xdist_replacement_followup'" in output, output


def test_session_without_xdist_collects_and_runs_a_repo_test_serially():
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:cacheprovider",
            "-p",
            "no:xdist",
            "-o",
            "addopts=",
            "-q",
            "tests/test_xdist_replacement_followup.py::test_guard_leaves_other_schedulers_alone",
        ],
        cwd=ROOT,
        env={
            **os.environ,
            "PYTHONPATH": os.pathsep.join([str(ROOT), os.environ.get("PYTHONPATH", "")]),
            "PYTEST_ADDOPTS": "",
        },
        capture_output=True,
        text=True,
        timeout=120,
    )
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "INTERNALERROR" not in output and "1 passed" in output
