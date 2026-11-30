"""Controls for the xdist worker-crash guard (Issue #11065).

The subprocess control is a bounded two-worker suite in which one worker is
killed mid-test after it has completed other units. Without the guard xdist
3.8.0 re-queues the dead node's completed units, each survivor then pops one of
those empty units with a single test left and never starts it, and the session
never finishes. With the guard every test is reported and pytest's own failure
status (the crashed test) is preserved.
"""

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


def _config():
    return SimpleNamespace(
        getoption=lambda name, default=None: default,
        pluginmanager=SimpleNamespace(getplugin=lambda name: None),
    )


def _wrapped(queue=(), assigned=None):
    sched = _Scheduler(queue, assigned)
    assert guard.wrap_scheduler(sched, _config()) is True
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


def test_conftest_registers_the_guard_with_the_controller():
    config = pytest.Config.fromdictargs({}, [])
    repo_conftest.pytest_configure(config)
    assert config.pluginmanager.get_plugin(guard.PLUGIN_NAME) is guard
