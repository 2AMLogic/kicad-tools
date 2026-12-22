"""Tests for the native-subprocess concurrency gate (Issue #5501).

The gate has to hold across *processes* (four xdist workers plus the ``kct``
children they spawn), so the enforcement tests launch real fake-native
executables from real subprocesses and reconstruct the overlap from timestamps
the fake executable itself writes. A control run with the gate disabled proves
the same workload really does overlap, so a passing bounded run is evidence and
not a scheduling accident.
"""

from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import signal
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
from pathlib import Path

import pytest

from kicad_tools import native_concurrency

REPO_ROOT = Path(__file__).resolve().parent.parent

# CI installs the gate globally before collection, so subprocess.Popen may
# already be _GatedPopen. Patch its base to exercise the wrapper itself.
_STANDARD_POPEN = native_concurrency._GatedPopen.__bases__[0]

FAKE_NATIVE = """\
#!{python}
import fcntl, os, sys, time
log = os.environ["FAKE_NATIVE_LOG"]
hold = float(os.environ.get("FAKE_NATIVE_HOLD", "0.4"))
exit_code = int(os.environ.get("FAKE_NATIVE_EXIT", "0"))


def mark(kind):
    with open(log, "a") as stream:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        stream.write("%s %.6f\\n" % (kind, time.monotonic()))


mark("start")
time.sleep(hold)
mark("end")
sys.exit(exit_code)
"""

LAUNCHER = """\
import subprocess, sys, threading
from kicad_tools.native_concurrency import install_from_environment

install_from_environment()
executable, count = sys.argv[1], int(sys.argv[2])
errors = []


def launch():
    try:
        subprocess.run([executable], check=False)
    except Exception as exc:  # pragma: no cover - surfaced through exit status
        errors.append(repr(exc))


threads = [threading.Thread(target=launch) for _ in range(count)]
for thread in threads:
    thread.start()
for thread in threads:
    thread.join()
if errors:
    print("\\n".join(errors), file=sys.stderr)
    sys.exit(3)
"""


def _load_observer_module():
    """Load the standalone CI observer, which is not an importable package."""
    path = REPO_ROOT / "scripts" / "ci" / "native_observer.py"
    spec = importlib.util.spec_from_file_location("native_observer_for_tests", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _load_analyzer_module():
    path = REPO_ROOT / "scripts" / "ci" / "analyze_native_observations.py"
    spec = importlib.util.spec_from_file_location("analyze_native_observations_for_tests", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def fake_native(tmp_path):
    """An executable literally named ``kicad-cli`` that records its lifetime."""
    directory = tmp_path / "bin"
    directory.mkdir()
    script = directory / "kicad-cli"
    script.write_text(FAKE_NATIVE.format(python=sys.executable))
    script.chmod(0o755)
    return script


def _overlap(log: Path) -> int:
    """Maximum number of fake-native executions alive at the same instant."""
    events = []
    for line in log.read_text().splitlines():
        kind, stamp = line.split()
        events.append((float(stamp), 1 if kind == "start" else -1))
    # An end that shares a timestamp with a start must not read as an overlap.
    events.sort(key=lambda item: (item[0], item[1]))
    live = peak = 0
    for _stamp, delta in events:
        live += delta
        peak = max(peak, live)
    return peak


def _run_workload(fake_native, tmp_path, *, processes, per_process, limit, hold="0.4", **extra):
    launcher = tmp_path / "launcher.py"
    launcher.write_text(LAUNCHER)
    log = tmp_path / f"native-{limit or 'off'}-{time.monotonic_ns()}.log"
    environment = {
        **os.environ,
        "FAKE_NATIVE_LOG": str(log),
        "FAKE_NATIVE_HOLD": hold,
        native_concurrency.ENV_SLOT_DIR: str(tmp_path / "slots"),
        "PYTHONPATH": os.pathsep.join(
            filter(None, [str(REPO_ROOT / "src"), os.environ.get("PYTHONPATH")])
        ),
        **extra,
    }
    environment.pop(native_concurrency.ENV_LIMIT, None)
    environment.pop(native_concurrency.ENV_HELD, None)
    if limit is not None:
        environment[native_concurrency.ENV_LIMIT] = str(limit)
    children = [
        subprocess.Popen(
            [sys.executable, str(launcher), str(fake_native), str(per_process)],
            env=environment,
            stderr=subprocess.PIPE,
        )
        for _ in range(processes)
    ]
    for child in children:
        _stdout, stderr = child.communicate(timeout=120)
        assert child.returncode == 0, stderr.decode()
    return log


@pytest.mark.parametrize("limit", [1, 2])
def test_gate_bounds_native_launches_across_processes(fake_native, tmp_path, limit):
    log = _run_workload(fake_native, tmp_path, processes=3, per_process=2, limit=limit)
    assert len(log.read_text().splitlines()) == 12  # every launch still ran
    assert _overlap(log) <= limit


def test_queued_launch_emits_waiting_heartbeats(fake_native, tmp_path):
    """Issue #9803: an in-flight queue wait must be visible in the permit log.

    ``acquire`` records only exist once a permit is granted, so a watcher
    reading the log while a launch is still queued (the stdout-contract
    helper, whose subprocess deadline charges that queue) would see nothing.
    The gate now appends periodic ``waiting`` heartbeats whose ``waited_s``
    grows up to the eventual ``acquire.waited_s``.
    """
    permit_log = tmp_path / "permits"
    # One process, two concurrent launches, one slot: the second queues for
    # ~the first's hold, which must exceed the heartbeat interval.
    _run_workload(
        fake_native,
        tmp_path,
        processes=1,
        per_process=2,
        limit=1,
        hold="1.5",
        **{native_concurrency.ENV_LOG: str(permit_log)},
    )
    records = [
        json.loads(line)
        for path in permit_log.glob("slots-*.jsonl")
        for line in path.read_text().splitlines()
    ]
    waiting = [r for r in records if r["event"] == "waiting"]
    acquires = [r for r in records if r["event"] == "acquire"]
    queued = [r for r in acquires if r["waited_s"] >= 1.0]
    assert queued, f"expected one launch to queue past the heartbeat interval: {records}"
    assert waiting, "a queued launch must emit waiting heartbeats"
    assert all(r["waited_s"] > 0 for r in waiting)
    # The heartbeat never claims more wait than the acquire that ended it.
    assert all(r["waited_s"] <= queued[0]["waited_s"] + 0.05 for r in waiting)
    # Every heartbeat precedes its acquire.
    last_waiting_ns = max(r["time_ns"] for r in waiting)
    assert last_waiting_ns < queued[0]["time_ns"]


def test_control_workload_really_overlaps_without_the_gate(fake_native, tmp_path):
    """Negative control: the same workload exceeds the bound when ungated."""
    log = _run_workload(fake_native, tmp_path, processes=3, per_process=2, limit=None)
    assert len(log.read_text().splitlines()) == 12
    assert _overlap(log) > 2


def test_gate_is_inert_without_configuration(monkeypatch):
    monkeypatch.delenv(native_concurrency.ENV_LIMIT, raising=False)
    assert native_concurrency.configured_limit() is None
    monkeypatch.setenv(native_concurrency.ENV_LIMIT, "0")
    assert native_concurrency.configured_limit() is None
    monkeypatch.setenv(native_concurrency.ENV_LIMIT, "not-a-number")
    assert native_concurrency.configured_limit() is None
    monkeypatch.setenv(native_concurrency.ENV_LIMIT, "3")
    assert native_concurrency.configured_limit() == 3


def test_install_does_not_patch_subprocess_when_unconfigured(tmp_path):
    """A default (non-CI) interpreter must keep the stdlib ``Popen``."""
    probe = tmp_path / "probe.py"
    probe.write_text(
        textwrap.dedent(
            """
            import subprocess, sys
            import kicad_tools  # installs the gate only when configured
            from kicad_tools.native_concurrency import install_from_environment
            print(subprocess.Popen.__module__ == "subprocess", install_from_environment())
            """
        )
    )
    environment = {**os.environ}
    environment.pop(native_concurrency.ENV_LIMIT, None)
    result = subprocess.run(
        [sys.executable, str(probe)], env=environment, capture_output=True, text=True, timeout=180
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "True False"


@pytest.mark.parametrize(
    ("argv", "native"),
    [
        (["kicad-cli", "pcb", "drc"], True),
        (["/usr/bin/kicad-cli", "pcb", "export", "svg"], True),
        (["python3", "/x/kicad_tools/zones/_fixed_fill_worker.py", "board"], True),
        (["python3.12", "-m", "kicad_tools.cli", "route"], False),
        (["python3", "-c", "print(1)"], False),
        (["uv", "run", "pytest"], False),
        (["kicad-cli-wrapper"], False),
        ([], False),
        ("kicad-cli pcb drc", False),
        # Capability/version probes never load a board (Issue #5603): they
        # must not take a permit sized for real board-loading launches.
        (["kicad-cli", "pcb", "drc", "--help"], False),
        (["kicad-cli", "pcb", "fill-zones", "--help"], False),
        (["/opt/kicad/bin/kicad-cli", "--version"], False),
        # "version" (no dashes) is the discovery probe's spelling of
        # "--version": just as cheap, never loads a board, so it is not gated
        # either (Issue #6786) -- but only in the subcommand position.
        (["/opt/kicad/bin/kicad-cli", "version"], False),
        (["kicad-cli", "version", "--format", "about"], False),
        (["kicad-cli", "pcb", "drc", "version"], True),
        # A launch that also names a board must still be gated even if some
        # other flag happens to be present.
        (
            ["kicad-cli", "pcb", "drc", "--output", "report.json", "board.kicad_pcb"],
            True,
        ),
    ],
)
def test_native_classification(argv, native):
    assert native_concurrency.is_native_launch(argv) is native


def test_classification_matches_the_independent_observer():
    """The gate and the /proc observer must never disagree about 'native'."""
    observer = _load_observer_module()
    cases = [
        ["kicad-cli", "pcb", "drc"],
        ["/opt/kicad/bin/kicad-cli", "version"],
        ["python3", "/x/kicad_tools/zones/_fixed_fill_worker.py"],
        ["python3.12", "-m", "kicad_tools.cli", "route"],
        ["python3", "-c", "pass"],
        ["uv", "run", "pytest"],
        ["git", "status"],
        ["kicad-cli", "pcb", "drc", "--help"],
        ["kicad-cli", "pcb", "fill-zones", "--help"],
        ["/opt/kicad/bin/kicad-cli", "--version"],
        ["kicad-cli", "version", "--format", "about"],
        ["kicad-cli", "pcb", "drc", "version"],
    ]
    for argv in cases:
        expected = observer.category(argv) in ("kicad-cli", "kicad-python-fill")
        assert native_concurrency.is_native_launch(argv) is expected, argv


def test_capability_probe_category_is_distinct_from_native_categories():
    """The observer must bucket probes out of the analyzer's NATIVE_CATEGORIES.

    ``scripts/ci/analyze_native_observations.py``'s memory/simulate-bound
    analysis filters on ``category in NATIVE_CATEGORIES`` (currently
    ``("kicad-cli", "kicad-python-fill")``); a probe that stayed classified
    as plain ``"kicad-cli"`` would keep counting toward that population even
    though it no longer takes a permit.
    """
    observer = _load_observer_module()
    analyzer = _load_analyzer_module()
    assert observer.category(["kicad-cli", "pcb", "drc", "--help"]) == "kicad-cli-probe"
    assert observer.category(["kicad-cli", "--version"]) == "kicad-cli-probe"
    assert observer.category(["kicad-cli", "version"]) == "kicad-cli-probe"
    assert "kicad-cli-probe" not in analyzer.NATIVE_CATEGORIES
    # A real launch is unaffected and stays in both places.
    assert observer.category(["kicad-cli", "pcb", "drc", "board.kicad_pcb"]) == "kicad-cli"
    assert "kicad-cli" in analyzer.NATIVE_CATEGORIES


def test_kicad_cli_lookups_never_wait_for_a_native_permit(monkeypatch, tmp_path):
    """Locating kicad-cli / reading its version must not queue (Issue #6786).

    ``kct mfr apply-rules`` only *looks up* kicad-cli (to warn when the SMD pad
    clearance rule is inert on the installed version), yet with every permit
    held by real DRC launches its ``kicad-cli version`` probe queued behind
    them -- a wait no parent subprocess timeout is credited for, which timed
    out ``test_format_json_stdout_is_a_single_json_document[mfr apply-rules]``
    in CI. Capture the argv both lookup sites really launch, so a future
    spelling change cannot silently put them back behind the gate.
    """
    from kicad_tools.cli import runner
    from kicad_tools.export import gerber

    launched: list[list[str]] = []

    def fake_run(args, *_, **__):
        launched.append(list(args))
        return subprocess.CompletedProcess(args, 0, "10.0.6\n", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    fake_cli = tmp_path / "kicad-cli"
    assert runner._probe_kicad_cli(fake_cli, timeout=1) is True
    runner.PROBED_KICAD_CLI_VERSIONS.pop(str(fake_cli), None)
    monkeypatch.setattr(gerber, "_KICAD_CLI_VERSION_CACHE", {})
    assert gerber.get_kicad_cli_version(fake_cli) == "10.0.6"

    assert len(launched) == 2
    for argv in launched:
        assert not native_concurrency.is_native_launch(argv), argv


def test_executable_keyword_is_classified(tmp_path):
    assert native_concurrency.is_native_launch(["ignored"], executable="/usr/bin/kicad-cli")


def _hold_every_slot(directory: Path, limit: int):
    """Hold the whole semaphore from this process, as a peer worker would."""
    import fcntl

    directory.mkdir(parents=True, exist_ok=True)
    handles = []
    for index in range(limit):
        # Deliberately not a context manager: the flock must outlive this
        # function, exactly as a peer worker's held permit would.
        handle = open(directory / f"slot-{index}", "a+")  # noqa: SIM115
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        handles.append(handle)
    return handles


def test_nested_native_launch_reuses_the_subtree_permit(fake_native, tmp_path, monkeypatch):
    """A permitted child's own native launch must not deadlock behind itself."""
    slots = tmp_path / "slots"
    handles = _hold_every_slot(slots, 1)
    try:
        monkeypatch.setenv(native_concurrency.ENV_LIMIT, "1")
        monkeypatch.setenv(native_concurrency.ENV_SLOT_DIR, str(slots))
        monkeypatch.setenv(native_concurrency.ENV_HELD, "1")
        monkeypatch.setenv("FAKE_NATIVE_LOG", str(tmp_path / "nested.log"))
        monkeypatch.setenv("FAKE_NATIVE_HOLD", "0.05")
        started = time.monotonic()
        with native_concurrency._GatedPopen([str(fake_native)]) as child:
            child.wait(timeout=30)
        assert child.returncode == 0
        assert time.monotonic() - started < 10
    finally:
        for handle in handles:
            handle.close()


def test_non_native_launch_is_never_gated(tmp_path, monkeypatch):
    slots = tmp_path / "slots"
    handles = _hold_every_slot(slots, 1)
    try:
        monkeypatch.setenv(native_concurrency.ENV_LIMIT, "1")
        monkeypatch.setenv(native_concurrency.ENV_SLOT_DIR, str(slots))
        monkeypatch.delenv(native_concurrency.ENV_HELD, raising=False)
        started = time.monotonic()
        with native_concurrency._GatedPopen([sys.executable, "-c", "pass"]) as child:
            child.wait(timeout=30)
        assert child.returncode == 0
        assert time.monotonic() - started < 10
    finally:
        for handle in handles:
            handle.close()


def test_capability_probe_launch_is_never_gated(fake_native, tmp_path, monkeypatch):
    """A ``kicad-cli --help``-shaped launch must not wait behind a full pool.

    Issue #5603: probes never load a board, so serialising them behind the
    permit sized for real launches wastes wall-clock time on work that could
    have run immediately. ``fake_native`` is literally named ``kicad-cli``,
    so this exercises the same classifier branch a real ``--help`` probe
    would hit, not a substitute for it.
    """
    slots = tmp_path / "slots"
    handles = _hold_every_slot(slots, 1)
    try:
        monkeypatch.setenv(native_concurrency.ENV_LIMIT, "1")
        monkeypatch.setenv(native_concurrency.ENV_SLOT_DIR, str(slots))
        monkeypatch.delenv(native_concurrency.ENV_HELD, raising=False)
        monkeypatch.setenv("FAKE_NATIVE_LOG", str(tmp_path / "probe.log"))
        monkeypatch.setenv("FAKE_NATIVE_HOLD", "0.05")
        started = time.monotonic()
        with native_concurrency._GatedPopen([str(fake_native), "--help"]) as child:
            child.wait(timeout=30)
        assert child.returncode == 0
        # Every slot is held for the whole test; a gated launch would block
        # for the full ``KCT_NATIVE_SLOT_WAIT_SECONDS`` fail-open ceiling
        # (120s default) instead of returning almost immediately.
        assert time.monotonic() - started < 10
    finally:
        for handle in handles:
            handle.close()


def test_permit_is_released_after_failure_timeout_and_kill(fake_native, tmp_path, monkeypatch):
    """Every terminal path must return the slot, or the pool drains to zero."""
    slots = tmp_path / "slots"
    monkeypatch.setenv(native_concurrency.ENV_LIMIT, "1")
    monkeypatch.setenv(native_concurrency.ENV_SLOT_DIR, str(slots))
    monkeypatch.setenv(native_concurrency.ENV_WAIT_SECONDS, "5")
    monkeypatch.delenv(native_concurrency.ENV_HELD, raising=False)
    monkeypatch.setenv("FAKE_NATIVE_LOG", str(tmp_path / "terminal.log"))

    monkeypatch.setenv("FAKE_NATIVE_HOLD", "0.05")
    monkeypatch.setenv("FAKE_NATIVE_EXIT", "7")
    with native_concurrency._GatedPopen([str(fake_native)]) as failed:
        assert failed.wait(timeout=30) == 7

    monkeypatch.setenv("FAKE_NATIVE_HOLD", "30")
    monkeypatch.setenv("FAKE_NATIVE_EXIT", "0")
    original = subprocess.Popen
    subprocess.Popen = native_concurrency._GatedPopen
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            subprocess.run([str(fake_native)], timeout=0.5)
    finally:
        subprocess.Popen = original

    killed = native_concurrency._GatedPopen([str(fake_native)])
    killed.kill()
    killed.wait(timeout=30)

    # All three terminal paths returned their slot, so this still acquires
    # quickly instead of burning the 5s fail-open ceiling.
    monkeypatch.setenv("FAKE_NATIVE_HOLD", "0.05")
    started = time.monotonic()
    with native_concurrency._GatedPopen([str(fake_native)]) as last:
        assert last.wait(timeout=30) == 0
    assert time.monotonic() - started < 4


def test_wait_ceiling_launches_unbounded_instead_of_hanging(fake_native, tmp_path, monkeypatch):
    slots = tmp_path / "slots"
    handles = _hold_every_slot(slots, 1)
    log = tmp_path / "records"
    try:
        monkeypatch.setenv(native_concurrency.ENV_LIMIT, "1")
        monkeypatch.setenv(native_concurrency.ENV_SLOT_DIR, str(slots))
        monkeypatch.setenv(native_concurrency.ENV_WAIT_SECONDS, "0.5")
        monkeypatch.setenv(native_concurrency.ENV_LOG, str(log))
        monkeypatch.delenv(native_concurrency.ENV_HELD, raising=False)
        monkeypatch.setenv("FAKE_NATIVE_LOG", str(tmp_path / "ceiling.log"))
        monkeypatch.setenv("FAKE_NATIVE_HOLD", "0.05")
        started = time.monotonic()
        with native_concurrency._GatedPopen([str(fake_native)]) as child:
            assert child.wait(timeout=30) == 0
        waited = time.monotonic() - started
    finally:
        for handle in handles:
            handle.close()
    assert 0.5 <= waited < 20
    records = [
        json.loads(line)
        for path in log.glob("slots-*.jsonl")
        for line in path.read_text().splitlines()
    ]
    assert [r["reason"] for r in records if r["event"] == "unbounded"] == ["wait_ceiling"]


def test_slot_wait_ceiling_is_the_public_queue_bound(monkeypatch):
    """Callers with a wall-clock budget size it against this, not a literal.

    Issue #5579: the gate can inject up to this much queue time into a caller
    that launches a native workload, and that time is charged to whatever
    budget the caller runs under. The accessor is public so such a caller
    (``tests/test_route_partial_placement_cli.py``) tracks the gate's own
    configuration instead of hardcoding 120.
    """
    monkeypatch.delenv(native_concurrency.ENV_WAIT_SECONDS, raising=False)
    assert native_concurrency.slot_wait_ceiling() == native_concurrency.DEFAULT_WAIT_SECONDS

    monkeypatch.setenv(native_concurrency.ENV_WAIT_SECONDS, "45")
    assert native_concurrency.slot_wait_ceiling() == 45.0
    # An explicit environ wins over the process environment.
    assert native_concurrency.slot_wait_ceiling({"KCT_NATIVE_SLOT_WAIT_SECONDS": "7"}) == 7.0

    # Unusable values fall back rather than shrinking the bound to nothing.
    for unusable in ("", "0", "-1", "not-a-number"):
        monkeypatch.setenv(native_concurrency.ENV_WAIT_SECONDS, unusable)
        assert native_concurrency.slot_wait_ceiling() == native_concurrency.DEFAULT_WAIT_SECONDS


def test_permit_records_are_written_and_redacted(fake_native, tmp_path, monkeypatch):
    log = tmp_path / "records"
    monkeypatch.setenv(native_concurrency.ENV_LIMIT, "1")
    monkeypatch.setenv(native_concurrency.ENV_SLOT_DIR, str(tmp_path / "slots"))
    monkeypatch.setenv(native_concurrency.ENV_LOG, str(log))
    monkeypatch.delenv(native_concurrency.ENV_HELD, raising=False)
    monkeypatch.setenv("FAKE_NATIVE_LOG", str(tmp_path / "records.log"))
    monkeypatch.setenv("FAKE_NATIVE_HOLD", "0.05")
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "tests/t.py::test_x[secret-token] (call)")
    with native_concurrency._GatedPopen([str(fake_native)]) as child:
        assert child.wait(timeout=30) == 0
    records = [
        json.loads(line)
        for path in log.glob("slots-*.jsonl")
        for line in path.read_text().splitlines()
    ]
    assert [record["event"] for record in records] == ["acquire", "release"]
    assert all("secret-token" not in json.dumps(record) for record in records)
    assert records[0]["owner"].startswith("tests/t.py::test_x[redacted-")


def test_release_is_stamped_before_the_flock_drops(tmp_path, monkeypatch):
    """Issue #9120: a handoff must never look like two holders at once.

    Closing the fd drops the flock, after which another process can acquire and
    log its ``acquire``. The release record therefore has to carry a timestamp
    taken *before* the close; stamping it afterwards (the old behaviour, which
    left the stamp to ``_record`` and so to after the close) let the successor's
    acquire precede the predecessor's release in the log.
    """
    monkeypatch.setenv(native_concurrency.ENV_LIMIT, "1")
    monkeypatch.setenv(native_concurrency.ENV_SLOT_DIR, str(tmp_path / "slots"))
    monkeypatch.delenv(native_concurrency.ENV_LOG, raising=False)
    monkeypatch.delenv(native_concurrency.ENV_OBSERVER_OUTPUT, raising=False)
    monkeypatch.delenv(native_concurrency.ENV_HELD, raising=False)
    permit = native_concurrency._acquire(1, os.environ)
    assert permit.bounded
    held_fd = permit._fd
    real_close = os.close
    closed_at: list[int] = []

    def spy_close(fd):
        if fd == held_fd:
            closed_at.append(time.time_ns())
        real_close(fd)

    recorded: list[tuple[dict, int | None]] = []
    monkeypatch.setattr(native_concurrency.os, "close", spy_close)
    monkeypatch.setattr(
        native_concurrency,
        "_record",
        lambda event, time_ns=None: recorded.append((event, time_ns)),
    )
    permit.release()
    assert len(closed_at) == 1
    ((event, stamped),) = recorded
    assert event["event"] == "release"
    assert stamped is not None, "release must carry its own pre-close timestamp"
    assert stamped <= closed_at[0]


def test_native_slot_context_manager_is_reentrant_and_inert(tmp_path, monkeypatch):
    monkeypatch.setenv(native_concurrency.ENV_SLOT_DIR, str(tmp_path / "slots"))
    monkeypatch.delenv(native_concurrency.ENV_LIMIT, raising=False)
    with native_concurrency.native_slot() as permit:
        assert permit.bounded is False
    monkeypatch.setenv(native_concurrency.ENV_LIMIT, "1")
    with native_concurrency.native_slot() as permit:
        assert permit.bounded is True
        monkeypatch.setenv(native_concurrency.ENV_HELD, "1")
        with native_concurrency.native_slot() as nested:
            assert nested.bounded is False


@contextlib.contextmanager
def _own_the_alarm(seconds: float | None):
    """Stand in for pytest-timeout's signal method for the duration of a block.

    The ambient deadline (this suite really does run under ``--timeout`` in CI)
    is saved and put back on the way out, minus the time the block consumed, so
    a test that borrows ``ITIMER_REAL`` cannot quietly disarm its own timeout.
    """
    previous_handler = signal.getsignal(signal.SIGALRM)
    previous_remaining, previous_interval = signal.getitimer(signal.ITIMER_REAL)
    started = time.monotonic()
    fired: list[float] = []
    signal.signal(signal.SIGALRM, lambda *_: fired.append(time.monotonic()))
    if seconds is not None:
        signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield fired
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous_handler)
        if previous_remaining:
            left = previous_remaining - (time.monotonic() - started)
            # A non-positive remainder means the borrowed-from deadline really
            # did expire; firing immediately is the honest restoration.
            signal.setitimer(signal.ITIMER_REAL, max(left, 0.000001), previous_interval)


def _release_after(handles, delay: float) -> threading.Timer:
    timer = threading.Timer(delay, lambda: [handle.close() for handle in handles])
    timer.daemon = True
    timer.start()
    return timer


def test_slot_wait_is_credited_back_to_the_waiting_tests_deadline(tmp_path, monkeypatch):
    """Issue #5572: the deadline measures the test's work, not its queue time."""
    slots = tmp_path / "slots"
    log = tmp_path / "records"
    handles = _hold_every_slot(slots, 1)
    monkeypatch.setenv(native_concurrency.ENV_SLOT_DIR, str(slots))
    monkeypatch.setenv(native_concurrency.ENV_WAIT_SECONDS, "30")
    monkeypatch.setenv(native_concurrency.ENV_LOG, str(log))
    monkeypatch.delenv(native_concurrency.ENV_CREDIT_SECONDS, raising=False)
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "tests/t.py::test_credit (call)")
    timer = _release_after(handles, 0.4)
    permit = None
    try:
        with _own_the_alarm(10.0) as fired:
            permit = native_concurrency._acquire(1, os.environ)
            remaining, _ = signal.getitimer(signal.ITIMER_REAL)
            # ``bounded`` reads the live fd, so sample it before releasing.
            bounded = permit.bounded
    finally:
        timer.cancel()
        if permit is not None:
            permit.release()
        for handle in handles:
            with contextlib.suppress(Exception):
                handle.close()
    records = [
        json.loads(line)
        for path in log.glob("slots-*.jsonl")
        for line in path.read_text().splitlines()
    ]
    assert [record["event"] for record in records] == ["acquire", "release"]
    assert records[0]["credited_s"] == pytest.approx(permit.waited_s, abs=0.01)
    assert bounded is True
    assert permit.waited_s >= 0.3
    assert not fired
    # Without the credit the deadline would read 10 - waited; with it the test
    # is left with (very nearly) the whole budget it started with.
    assert remaining > 10.0 - 0.2
    assert remaining <= 10.0 + permit.waited_s


class _TimedOut(Exception):
    """Stands in for pytest-timeout's ``Failed: Timeout`` raised from SIGALRM."""


def _kill_on_alarm(*_):
    raise _TimedOut


def _queue_behind_a_held_slot(tmp_path, monkeypatch, *, owner: str, credit: str | None):
    slots = tmp_path / "slots"
    handles = _hold_every_slot(slots, 1)
    monkeypatch.setenv(native_concurrency.ENV_SLOT_DIR, str(slots))
    monkeypatch.setenv(native_concurrency.ENV_WAIT_SECONDS, "30")
    monkeypatch.setenv(native_concurrency.ENV_LOG, str(tmp_path / "records"))
    if credit is None:
        monkeypatch.delenv(native_concurrency.ENV_CREDIT_SECONDS, raising=False)
    else:
        monkeypatch.setenv(native_concurrency.ENV_CREDIT_SECONDS, credit)
    monkeypatch.setenv("PYTEST_CURRENT_TEST", f"tests/t.py::{owner} (call)")
    return handles


def test_deadline_is_extended_while_still_queued_for_a_permit(tmp_path, monkeypatch):
    """Issue #6716: a deadline shorter than the queue wait must not fire in it.

    The waiter's own budget (0.2 s) runs out long before the held slot is
    released (0.8 s). Crediting only once the permit arrives is too late --
    SIGALRM fires inside the poll loop's ``time.sleep`` -- so the credit has to
    keep pushing the armed deadline out while the test is still waiting.
    """
    handles = _queue_behind_a_held_slot(
        tmp_path, monkeypatch, owner="test_queued_6716", credit=None
    )
    timer = _release_after(handles, 0.8)
    permit = None
    try:
        with _own_the_alarm(0.2):
            signal.signal(signal.SIGALRM, _kill_on_alarm)
            permit = native_concurrency._acquire(1, os.environ)
            remaining, _ = signal.getitimer(signal.ITIMER_REAL)
            bounded = permit.bounded
            signal.setitimer(signal.ITIMER_REAL, 0)
    finally:
        timer.cancel()
        if permit is not None:
            permit.release()
        for handle in handles:
            with contextlib.suppress(Exception):
                handle.close()
    assert bounded is True
    assert permit.waited_s >= 0.7
    # The whole wait was given back, so (nearly) the original budget is left.
    assert 0.0 < remaining <= 0.2 + 0.06
    records = [
        json.loads(line)
        for path in (tmp_path / "records").glob("slots-*.jsonl")
        for line in path.read_text().splitlines()
    ]
    acquire = [record for record in records if record["event"] == "acquire"]
    assert acquire[0]["credited_s"] == pytest.approx(permit.waited_s, abs=0.01)


def test_queued_waiter_is_still_killed_once_its_credit_cap_is_spent(tmp_path, monkeypatch):
    """Hang detection stays bounded: own timeout plus the cap, then SIGALRM."""
    handles = _queue_behind_a_held_slot(
        tmp_path, monkeypatch, owner="test_capped_6716", credit="0.3"
    )
    timer = _release_after(handles, 3.0)
    started = time.monotonic()
    try:
        with _own_the_alarm(0.2):
            signal.signal(signal.SIGALRM, _kill_on_alarm)
            with pytest.raises(_TimedOut):
                native_concurrency._acquire(1, os.environ)
            elapsed = time.monotonic() - started
    finally:
        timer.cancel()
        for handle in handles:
            with contextlib.suppress(Exception):
                handle.close()
    # Killed at ~0.2 s + 0.3 s cap -- well before the slot would free up.
    assert 0.45 <= elapsed < 1.5


def test_credit_is_capped_per_test_and_reset_for_the_next_test(monkeypatch):
    monkeypatch.setenv(native_concurrency.ENV_CREDIT_SECONDS, "0.5")
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "tests/t.py::test_a (call)")
    with _own_the_alarm(30.0):
        assert native_concurrency._credit_wait(0.4, os.environ) == pytest.approx(0.4)
        # Same item, now over the cap: only the remainder is granted.
        assert native_concurrency._credit_wait(0.4, os.environ) == pytest.approx(0.1)
        assert native_concurrency._credit_wait(0.4, os.environ) == 0.0
        # A later phase of the same item shares one budget, as pytest-timeout
        # arms one timer across setup/call/teardown.
        monkeypatch.setenv("PYTEST_CURRENT_TEST", "tests/t.py::test_a (teardown)")
        assert native_concurrency._credit_wait(0.4, os.environ) == 0.0
        # The next item starts fresh.
        monkeypatch.setenv("PYTEST_CURRENT_TEST", "tests/t.py::test_b (call)")
        assert native_concurrency._credit_wait(0.4, os.environ) == pytest.approx(0.4)
        remaining, _ = signal.getitimer(signal.ITIMER_REAL)
    assert remaining > 30.0


@pytest.mark.parametrize(
    ("credit_seconds", "current_test"),
    [
        ("0", "tests/t.py::test_disabled (call)"),  # crediting switched off
        ("120", None),  # not running under pytest at all
    ],
)
def test_credit_is_inert_when_disabled_or_outside_a_test(monkeypatch, credit_seconds, current_test):
    monkeypatch.setenv(native_concurrency.ENV_CREDIT_SECONDS, credit_seconds)
    if current_test is None:
        monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    else:
        monkeypatch.setenv("PYTEST_CURRENT_TEST", current_test)
    with _own_the_alarm(10.0):
        assert native_concurrency._credit_wait(1.0, os.environ) == 0.0
        remaining, _ = signal.getitimer(signal.ITIMER_REAL)
    assert remaining <= 10.0


def test_credit_never_arms_a_deadline_that_was_not_already_running(monkeypatch):
    """No armed timer means nobody charged the wait -- and none is created."""
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "tests/t.py::test_unarmed (call)")
    with _own_the_alarm(None):
        signal.setitimer(signal.ITIMER_REAL, 0)
        assert native_concurrency._credit_wait(1.0, os.environ) == 0.0
        assert signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)


def test_credit_is_skipped_off_the_main_thread(monkeypatch):
    """``setitimer`` is main-thread only; an off-thread launch is left alone."""
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "tests/t.py::test_thread (call)")
    granted: list[float] = []
    with _own_the_alarm(10.0):
        worker = threading.Thread(
            target=lambda: granted.append(native_concurrency._credit_wait(1.0, os.environ))
        )
        worker.start()
        worker.join(timeout=10)
        remaining, _ = signal.getitimer(signal.ITIMER_REAL)
    assert granted == [0.0]
    assert remaining <= 10.0


def test_wait_ceiling_fallback_still_credits_and_records(tmp_path, monkeypatch):
    """The fail-open path is a defect signal, not work the test should pay for."""
    slots = tmp_path / "slots"
    log = tmp_path / "records"
    handles = _hold_every_slot(slots, 1)
    monkeypatch.setenv(native_concurrency.ENV_SLOT_DIR, str(slots))
    monkeypatch.setenv(native_concurrency.ENV_WAIT_SECONDS, "0.5")
    monkeypatch.setenv(native_concurrency.ENV_LOG, str(log))
    monkeypatch.delenv(native_concurrency.ENV_CREDIT_SECONDS, raising=False)
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "tests/t.py::test_ceiling (call)")
    try:
        with _own_the_alarm(10.0):
            permit = native_concurrency._acquire(1, os.environ)
            remaining, _ = signal.getitimer(signal.ITIMER_REAL)
    finally:
        for handle in handles:
            handle.close()
    assert permit.bounded is False
    assert remaining > 10.0 - 0.2
    records = [
        json.loads(line)
        for path in log.glob("slots-*.jsonl")
        for line in path.read_text().splitlines()
    ]
    fallback = [record for record in records if record["event"] == "unbounded"]
    assert [record["reason"] for record in fallback] == ["wait_ceiling"]
    assert fallback[0]["credited_s"] >= 0.5


# --- Issue #11817: a permit wait taken inside a launched child process -------
#
# The tests above credit a wait the worker makes itself. A ``kct`` child makes
# its own ``kicad-cli`` launches in a process with no pytest timer, so its
# queue time used to be charged in full to the launching test (PR #11766:
# "Child waited 9.08 s, credited 0 s"). The worker now credits the permit
# waits its children report back while it is blocked in ``wait()`` /
# ``communicate()``.

#: A stand-in for a ``kct`` child. It installs the gate, signals that the
#: gated launch is next, and makes that launch one level deeper (a grandchild
#: with the gate installed too), as a ``kct`` child's own script would.
CHILD_LAUNCHER = """\
import subprocess, sys
from kicad_tools.native_concurrency import install_from_environment

install_from_environment()
open(sys.argv[2], "w").close()
sys.exit(subprocess.run([sys.executable, sys.argv[3], sys.argv[1]], check=False).returncode)
"""

GRANDCHILD_LAUNCHER = """\
import os, subprocess, sys
from kicad_tools.native_concurrency import install_from_environment

install_from_environment()
print(os.getpid(), flush=True)
sys.exit(subprocess.run([sys.argv[1]], check=False).returncode)
"""


def _arm_child_credit(tmp_path, monkeypatch, request, *, limit="2", credit=None):
    """Bound the gate, run "inside a test", and hold every slot as a peer would."""
    slots = tmp_path / "slots"
    handles = _hold_every_slot(slots, 2)
    monkeypatch.setenv(native_concurrency.ENV_SLOT_DIR, str(slots))
    monkeypatch.setenv(native_concurrency.ENV_WAIT_SECONDS, "30")
    monkeypatch.setenv(native_concurrency.ENV_LOG, str(tmp_path / "records"))
    monkeypatch.delenv(native_concurrency.ENV_OBSERVER_OUTPUT, raising=False)
    monkeypatch.delenv(native_concurrency.ENV_CREDIT_LOG, raising=False)
    if credit is None:
        monkeypatch.delenv(native_concurrency.ENV_CREDIT_SECONDS, raising=False)
    else:
        monkeypatch.setenv(native_concurrency.ENV_CREDIT_SECONDS, credit)
    monkeypatch.setenv("PYTEST_CURRENT_TEST", f"tests/t.py::{request.node.name} (call)")
    if limit is None:
        monkeypatch.delenv(native_concurrency.ENV_LIMIT, raising=False)
    else:
        monkeypatch.setenv(native_concurrency.ENV_LIMIT, limit)
    # A private report tree per test, under the test's own tmp_path.
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(native_concurrency, "_credit_root_dir", None)
    return handles


def _launch_child(fake_native, tmp_path, ready):
    launcher, grandchild = tmp_path / "child.py", tmp_path / "grandchild.py"
    launcher.write_text(CHILD_LAUNCHER)
    grandchild.write_text(GRANDCHILD_LAUNCHER)
    return native_concurrency._GatedPopen(
        [sys.executable, str(launcher), str(fake_native), str(ready), str(grandchild)],
        env={
            **os.environ,
            "FAKE_NATIVE_LOG": str(tmp_path / "native.log"),
            "PYTHONPATH": os.pathsep.join(
                filter(None, [str(REPO_ROOT / "src"), os.environ.get("PYTHONPATH")])
            ),
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )


def _reap(child, handles):
    """Kill the whole launched tree (it may still be queued) and free the slots."""
    if child is not None:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(child.pid, signal.SIGKILL)
        child.wait(timeout=30)
    for handle in handles:
        handle.close()


def _await_file(path: Path, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while not path.exists():
        assert time.monotonic() < deadline, f"{path.name} never appeared"
        time.sleep(0.01)


def _records(directory: Path) -> list[dict]:
    return [
        json.loads(line)
        for path in sorted(Path(directory).glob("slots-*.jsonl"))
        for line in path.read_text().splitlines()
    ]


@pytest.mark.parametrize("limit", ["2", None])
def test_child_permit_wait_is_credited_to_the_waiting_tests_deadline(
    fake_native, tmp_path, monkeypatch, request, limit
):
    """Issue #11817: the deadline measures the test's work, not its child's queue."""
    handles = _arm_child_credit(tmp_path, monkeypatch, request, limit=limit)
    # The budget is shorter than the hold, so without the credit the alarm
    # fires while the child is still queued; it is longer than one heartbeat
    # plus one poll, the window in which the worker has not heard yet.
    budget, hold = 3.0, 4.0
    child = timer = None
    try:
        with _own_the_alarm(30.0):
            signal.signal(signal.SIGALRM, _kill_on_alarm)
            child = _launch_child(fake_native, tmp_path, tmp_path / "ready")
            if limit is not None:
                # The children's start-up is the test's own work: time the
                # budget from the moment the gated launch is about to queue.
                _await_file(tmp_path / "ready", 20)
                signal.setitimer(signal.ITIMER_REAL, budget)
                timer = _release_after(handles, hold)
            started = time.monotonic()
            stdout, stderr = child.communicate(timeout=30)
            elapsed = time.monotonic() - started
            remaining, _ = signal.getitimer(signal.ITIMER_REAL)
            signal.setitimer(signal.ITIMER_REAL, 0)
            if limit is not None:
                timer.cancel()
    finally:
        _reap(child, handles)
    assert child.returncode == 0, stderr
    if limit is None:
        # Inert: no report tree, no records, nothing to poll.
        assert child._kct_report is None
        assert not (tmp_path / "records").exists()
        assert list(tmp_path.glob("kct-native-credit-*")) == []
        return
    records = _records(tmp_path / "records")
    (acquire,) = [record for record in records if record["event"] == "acquire"]
    # The launch was made by the child's own child, in a process with no timer.
    assert acquire["pid"] == int(stdout)
    assert acquire["credited_s"] == 0.0
    assert acquire["waited_s"] >= hold - 1.5
    (credit,) = [record for record in records if record["event"] == "child_credit"]
    assert credit["pid"] == os.getpid()
    assert credit["child"] == child.pid
    assert credit["credited_s"] == pytest.approx(acquire["waited_s"], abs=0.01)
    # The deadline was pushed out by exactly the queue time the tree reported.
    assert remaining == pytest.approx(budget + credit["credited_s"] - elapsed, abs=0.2)
    assert remaining > 1.0
    # What the worker read is the tree's own record stream, reported back
    # beside the explicit log: one process, its heartbeats while queued, then
    # the grant -- only the worker's credit record is log-only.
    report = child._kct_report.directory
    reported = _records(report)
    assert {record["pid"] for record in reported} == {int(stdout)}
    assert [record["event"] for record in reported[-2:]] == ["acquire", "release"]
    heartbeats = reported[:-2]
    assert 1 <= len(heartbeats) <= 4
    assert {record["event"] for record in heartbeats} == {"waiting"}


def test_child_credit_still_ends_at_the_cap_and_the_test_still_times_out(
    fake_native, tmp_path, monkeypatch, request
):
    """Hang detection stays bounded when the queue time was a child's."""
    handles = _arm_child_credit(tmp_path, monkeypatch, request, credit="0.5")
    child = None
    try:
        with _own_the_alarm(30.0):
            signal.signal(signal.SIGALRM, _kill_on_alarm)
            child = _launch_child(fake_native, tmp_path, tmp_path / "ready")
            _await_file(tmp_path / "ready", 20)
            signal.setitimer(signal.ITIMER_REAL, 3.0)
            timer = _release_after(handles, 8.0)
            started = time.monotonic()
            with pytest.raises(_TimedOut):
                child.wait(timeout=30)
            elapsed = time.monotonic() - started
            signal.setitimer(signal.ITIMER_REAL, 0)
            timer.cancel()
    finally:
        _reap(child, handles)
    # Killed at ~3.0 s budget + 0.5 s cap, well before the slot frees up.
    assert 3.3 <= elapsed < 6.5
    records = _records(tmp_path / "records")
    assert not [record for record in records if record["event"] == "acquire"]
    (credit,) = [record for record in records if record["event"] == "child_credit"]
    assert credit["credited_s"] == pytest.approx(0.5, abs=0.01)


def test_reported_child_waits_are_credited_as_they_arrive(tmp_path, monkeypatch, request):
    """The poller reads the gate's ordinary record stream, incrementally."""
    handles = _arm_child_credit(tmp_path, monkeypatch, request)
    try:
        with _own_the_alarm(10.0):
            child = native_concurrency._child_report()
            report = child.directory
            tree_records = report / "slots-4242.jsonl"

            def reported(**event):
                with tree_records.open("a") as stream:
                    stream.write(
                        json.dumps({"time_ns": time.time_ns(), "pid": 4242, **event}) + "\n"
                    )

            poll = child.poll
            # Blocked since long before any of the waits below began.
            child.block()
            child._blocked_since = 0.0
            assert poll() == 0.0
            reported(event="waiting", waited_s=1.0)
            assert poll() == pytest.approx(1.0)
            reported(event="waiting", waited_s=2.5)
            # A torn tail (the child appends while the worker reads) waits.
            with tree_records.open("a") as stream:
                stream.write(f'{{"time_ns": {time.time_ns()}, "event": "waiting", "waited_s": 3.0')
            assert poll() == pytest.approx(1.5)
            with tree_records.open("a") as stream:
                stream.write("}\n")
            assert poll() == pytest.approx(0.5)
            reported(event="acquire", waited_s=3.4, credited_s=0.0)
            assert poll() == pytest.approx(0.4)
            reported(event="release", slot=0)
            assert poll() == 0.0
            # A second process of the tree: an unbounded launch reports its wait.
            (report / "slots-4243.jsonl").write_text(
                json.dumps(
                    {"time_ns": time.time_ns(), "pid": 4243, "event": "unbounded", "waited_s": 0.5}
                )
                + "\n"
            )
            assert poll() == pytest.approx(0.5)
            remaining, _ = signal.getitimer(signal.ITIMER_REAL)
            assert remaining == pytest.approx(10.0 + 3.9, abs=0.1)
            # Nothing of it is offered again, under this item or the next.
            monkeypatch.setenv("PYTEST_CURRENT_TEST", "tests/t.py::test_next_item (call)")
            assert child.active() is False
            assert poll() == 0.0
            assert native_concurrency._child_report().directory != report
    finally:
        for handle in handles:
            handle.close()


@pytest.mark.parametrize(("reported_wait", "recorded"), [(0.005, False), (0.5, True)])
def test_only_a_meaningful_child_credit_is_recorded(
    tmp_path, monkeypatch, request, reported_wait, recorded
):
    """An idle gate reports waits of microseconds; those are not worth a record."""
    real_wait = _STANDARD_POPEN.wait

    def wait_after_reporting(self, timeout=None):
        time.sleep(reported_wait + 0.05)  # the wait falls inside this call
        _report(self, reported_wait)
        return real_wait(self, timeout)

    handles = _arm_child_credit(tmp_path, monkeypatch, request)
    try:
        with _own_the_alarm(10.0):
            with native_concurrency._GatedPopen([sys.executable, "-c", "pass"]) as child:
                with monkeypatch.context() as patch:
                    patch.setattr(_STANDARD_POPEN, "wait", wait_after_reporting)
                    child.wait(timeout=30)
                credits = [
                    r for r in _records(tmp_path / "records") if r["event"] == "child_credit"
                ]
            # Offered once, whoever consumed it.
            assert child._kct_report.poll() == 0.0
    finally:
        for handle in handles:
            handle.close()
    assert bool(credits) is recorded
    if recorded:
        assert credits[0]["credited_s"] == pytest.approx(0.5)
        assert credits[0]["waited_s"] == pytest.approx(0.5)


@pytest.mark.parametrize("missing", ["bound", "credit", "owner", "deadline"])
def test_child_waits_are_reported_only_when_a_credit_is_possible(
    tmp_path, monkeypatch, request, missing
):
    """Inert as today: no bound, crediting off, no item, or no armed deadline."""
    handles = _arm_child_credit(tmp_path, monkeypatch, request)
    try:
        with _own_the_alarm(10.0):
            child = native_concurrency._child_report()
            assert child.destinations() == [str(child.directory)]
            assert child.directory.is_dir()
            # Every child gets its own directory; a launcher higher up the tree
            # (a nested pytest) is told as well, outermost first.
            monkeypatch.setenv(native_concurrency.ENV_CREDIT_LOG, str(tmp_path / "outer"))
            sibling = native_concurrency._child_report()
            assert sibling.directory != child.directory
            assert sibling.destinations() == [str(tmp_path / "outer"), str(sibling.directory)]
            if missing == "bound":
                monkeypatch.delenv(native_concurrency.ENV_LIMIT, raising=False)
            elif missing == "credit":
                monkeypatch.setenv(native_concurrency.ENV_CREDIT_SECONDS, "0")
            elif missing == "owner":
                monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
            else:
                signal.setitimer(signal.ITIMER_REAL, 0)
            assert native_concurrency._child_report() is None
    finally:
        for handle in handles:
            handle.close()


def test_child_waits_are_not_credited_off_the_main_thread(tmp_path, monkeypatch, request):
    """The deadline times the main thread's test; another thread's wait is not it."""
    with _armed_child_credit(tmp_path, monkeypatch, request):
        with native_concurrency._GatedPopen([sys.executable, "-c", "pass"]) as child:
            _report(child, 60.0, ends_in=60.0)
            worker = threading.Thread(target=child.wait)
            worker.start()
            worker.join(timeout=10)
            assert child.returncode == 0
            assert child._kct_granted == 0.0
            remaining, _ = signal.getitimer(signal.ITIMER_REAL)
            assert remaining <= 30.0


def _report(child, waited: float, *, ends_in: float = 0.0) -> None:
    """Append a finished permit wait to ``child``'s report, as its tree would.

    It ends ``ends_in`` seconds from now, so ``ends_in=waited`` is a wait that
    starts now and outlasts whatever the worker does next.
    """
    ended = time.time_ns() + int(ends_in * 1e9)
    (child._kct_report.directory / "slots-4242.jsonl").write_text(
        json.dumps({"time_ns": ended, "pid": 4242, "event": "acquire", "waited_s": waited}) + "\n"
    )


@contextlib.contextmanager
def _armed_child_credit(tmp_path, monkeypatch, request):
    handles = _arm_child_credit(tmp_path, monkeypatch, request)
    try:
        with _own_the_alarm(30.0):
            # A regression that deadlocks a pipe fails instead of hanging.
            signal.signal(signal.SIGALRM, _kill_on_alarm)
            yield
    finally:
        for handle in handles:
            handle.close()


@pytest.mark.parametrize("timeout", [None, 20.0])
def test_child_credit_polling_delivers_all_of_stdin_to_a_late_reader(
    tmp_path, monkeypatch, request, timeout
):
    """Input larger than the pipe buffer reaches a child that reads late."""
    script = "import sys, time; time.sleep(0.7); print(len(sys.stdin.buffer.read()))"
    with _armed_child_credit(tmp_path, monkeypatch, request):
        with native_concurrency._GatedPopen(
            [sys.executable, "-c", script], stdin=subprocess.PIPE, stdout=subprocess.PIPE
        ) as child:
            assert child._kct_report is not None
            try:
                stdout, _ = child.communicate(b"x" * (1 << 20), timeout=timeout)
            finally:
                child.kill()
    assert int(stdout) == 1 << 20


@pytest.mark.parametrize("method", ["wait", "communicate"])
def test_final_child_report_is_credited_before_the_call_returns(
    tmp_path, monkeypatch, request, method
):
    """A child that reports and exits before the first poll is still credited."""
    with _armed_child_credit(tmp_path, monkeypatch, request):
        with native_concurrency._GatedPopen(
            [sys.executable, "-c", "input()"], stdin=subprocess.PIPE
        ) as child:
            real_wait = _STANDARD_POPEN.wait

            def wait_after_reporting(self, timeout=None):
                # Report only once the worker is already inside its call.
                time.sleep(0.15)
                _report(self, 0.1)
                self.stdin.close()
                return real_wait(self, 10)

            with monkeypatch.context() as patch:
                patch.setattr(_STANDARD_POPEN, "wait", wait_after_reporting)
                # Only the final poll can consume this report, even on a slow worker.
                patch.setattr(native_concurrency, "_CHILD_POLL_SECONDS", 60.0)
                if method == "communicate":
                    patch.setattr(
                        _STANDARD_POPEN,
                        "_communicate",
                        lambda self, *_: (wait_after_reporting(self), (None, None))[1],
                    )
                getattr(child, method)()
                credited = child._kct_granted
    assert credited == pytest.approx(0.1, abs=0.01)


def test_waiting_on_a_child_does_not_credit_a_siblings_queue_time(tmp_path, monkeypatch, request):
    with _armed_child_credit(tmp_path, monkeypatch, request):
        argv = [sys.executable, "-c", "import time; time.sleep(0.5)"]
        with native_concurrency._GatedPopen(argv) as sleeper:
            with native_concurrency._GatedPopen(argv) as queued:
                _report(queued, 60.0, ends_in=60.0)
                sleeper.wait(timeout=30)
                assert sleeper._kct_granted == 0.0
                time.sleep(0.6)  # both have exited; restart one to block on
            with native_concurrency._GatedPopen(argv) as queued:
                _report(queued, 60.0, ends_in=60.0)
                started = time.monotonic()
                queued.wait(timeout=30)
                elapsed = time.monotonic() - started
                assert queued._kct_granted == pytest.approx(elapsed, abs=0.1)
                assert queued._kct_granted > 0.2


def test_only_the_part_of_a_queued_wait_that_blocked_the_worker_is_credited(
    tmp_path, monkeypatch, request
):
    """A wait already in progress counts from the call, not from its own start."""
    with _armed_child_credit(tmp_path, monkeypatch, request):
        argv = [sys.executable, "-c", "import time; time.sleep(0.5)"]
        with native_concurrency._GatedPopen(argv) as child:
            _report(child, 65.0, ends_in=60.0)  # began 5 s before the call
            started = time.monotonic()
            child.wait(timeout=30)
            elapsed = time.monotonic() - started
            assert child._kct_granted == pytest.approx(elapsed, abs=0.1)


def test_a_late_record_is_credited_for_an_earlier_blocking_call(tmp_path, monkeypatch, request):
    """Short timed-out waits still count when the record arrives after them."""
    with _armed_child_credit(tmp_path, monkeypatch, request):
        with native_concurrency._GatedPopen(
            [sys.executable, "-c", "input()"], stdin=subprocess.PIPE
        ) as child:
            for _ in range(2):
                with pytest.raises(subprocess.TimeoutExpired):
                    child.wait(timeout=0.2)
                time.sleep(0.3)  # the worker's own work: never credited
            _report(child, 10.0)
            assert child._kct_report.poll() == pytest.approx(0.4, abs=0.1)
            child.communicate(b"\n", timeout=30)


def test_an_already_reaped_childs_queue_time_is_not_credited(
    fake_native, tmp_path, monkeypatch, request
):
    """Queue time that passed while the worker was free delayed nothing."""
    handles = _arm_child_credit(tmp_path, monkeypatch, request)
    child = None
    try:
        with _own_the_alarm(30.0):
            child = _launch_child(fake_native, tmp_path, tmp_path / "ready")
            _await_file(tmp_path / "ready", 20)
            timer = _release_after(handles, 1.5)
            deadline = time.monotonic() + 20
            while child.poll() is None:
                assert time.monotonic() < deadline
                time.sleep(0.05)
            timer.cancel()
            before, _ = signal.getitimer(signal.ITIMER_REAL)
            assert child.wait(timeout=0) == 0
            child.communicate()
            after, _ = signal.getitimer(signal.ITIMER_REAL)
    finally:
        _reap(child, handles)
    (acquire,) = [r for r in _records(tmp_path / "records") if r["event"] == "acquire"]
    assert acquire["waited_s"] > 0.5
    assert after <= before


@pytest.mark.parametrize("text", [False, True])
def test_child_credit_keeps_output_already_buffered_by_readline(
    tmp_path, monkeypatch, request, text
):
    script = "import sys; sys.stdout.write('ready\\nresult\\n')"
    with _armed_child_credit(tmp_path, monkeypatch, request):
        with native_concurrency._GatedPopen(
            [sys.executable, "-c", script], stdout=subprocess.PIPE, text=text
        ) as child:
            assert child._kct_report is not None
            first = child.stdout.readline()
            rest, _ = child.communicate()
    assert (first, rest) == (("ready\n", "result\n") if text else (b"ready\n", b"result\n"))


def test_child_credit_accepts_stdin_the_caller_already_closed(tmp_path, monkeypatch, request):
    with _armed_child_credit(tmp_path, monkeypatch, request):
        with native_concurrency._GatedPopen(
            [sys.executable, "-c", "input()"], stdin=subprocess.PIPE
        ) as child:
            assert child._kct_report is not None
            child.stdin.write(b"\n")
            child.stdin.close()
            assert child.communicate() == (None, None)
    assert child.returncode == 0


def test_child_polling_keeps_zero_timeout_semantics(tmp_path, monkeypatch, request):
    with _armed_child_credit(tmp_path, monkeypatch, request):
        child = native_concurrency._GatedPopen(
            [sys.executable, "-c", "input()"], stdin=subprocess.PIPE
        )
        try:
            with pytest.raises(subprocess.TimeoutExpired):
                child.wait(timeout=0)
        finally:
            child.communicate(b"\n", timeout=30)
        assert child.wait(timeout=0) == 0


def test_child_credit_forwards_a_positional_env_once(tmp_path, monkeypatch, request):
    script = (
        "import os; print(os.environ['MARKER']);"
        f"print(os.environ[{native_concurrency.ENV_CREDIT_LOG!r}])"
    )
    env = {**os.environ, "MARKER": "kept"}
    with _armed_child_credit(tmp_path, monkeypatch, request):
        # bufsize, executable, stdin, stdout, stderr, preexec_fn, close_fds, shell, cwd, env
        positional = (-1, None, None, subprocess.PIPE, None, None, True, False, None, env)
        with native_concurrency._GatedPopen([sys.executable, "-c", script], *positional) as child:
            stdout, _ = child.communicate(timeout=30)
            expected = str(child._kct_report.directory)
    assert stdout.decode().split() == ["kept", expected]
    assert native_concurrency.ENV_CREDIT_LOG not in env


def test_record_directories_keep_an_explicit_log_and_add_credit_directories(tmp_path, monkeypatch):
    """An explicit ``KCT_NATIVE_SLOT_LOG`` / observer configuration keeps working."""
    monkeypatch.delenv(native_concurrency.ENV_LOG, raising=False)
    monkeypatch.delenv(native_concurrency.ENV_OBSERVER_OUTPUT, raising=False)
    monkeypatch.delenv(native_concurrency.ENV_CREDIT_LOG, raising=False)
    outer, explicit, observer = (tmp_path / name for name in ("outer", "explicit", "observer"))
    assert native_concurrency._record_directories() == []
    monkeypatch.setenv(native_concurrency.ENV_CREDIT_LOG, str(outer))
    assert native_concurrency._record_directories() == [str(outer)]
    monkeypatch.setenv(native_concurrency.ENV_LOG, str(explicit))
    assert native_concurrency._record_directories() == [str(explicit), str(outer)]
    monkeypatch.delenv(native_concurrency.ENV_LOG, raising=False)
    monkeypatch.setenv(native_concurrency.ENV_OBSERVER_OUTPUT, str(observer))
    assert native_concurrency._record_directories() == [str(observer), str(outer)]
    native_concurrency._record({"event": "probe"})
    expected = [f"slots-{os.getpid()}.jsonl"]
    assert sorted(path.name for path in observer.iterdir()) == expected
    assert sorted(path.name for path in outer.iterdir()) == expected
    assert not explicit.exists()


def test_child_credit_never_extends_subprocess_timeouts(tmp_path, monkeypatch, request):
    """``subprocess`` timeouts measure the child's wall clock, as decided in #5572."""
    handles = _arm_child_credit(tmp_path, monkeypatch, request)
    child = None
    try:
        with _own_the_alarm(10.0):
            child = native_concurrency._GatedPopen(
                [sys.executable, "-c", "import time; time.sleep(20)"],
                start_new_session=True,
            )
            _report(child, 20.0, ends_in=20.0)
            for blocked in (child.wait, child.communicate):
                started = time.monotonic()
                with pytest.raises(subprocess.TimeoutExpired) as excinfo:
                    blocked(timeout=0.5)
                # communicate() names what was left for its final wait().
                assert excinfo.value.timeout == pytest.approx(0.5, abs=0.01)
                assert time.monotonic() - started < 2.0
            # The pytest deadline was credited all the same: ~1 s spent blocked
            # on a queued child, ~1 s given back.
            remaining, _ = signal.getitimer(signal.ITIMER_REAL)
            assert remaining > 9.6
    finally:
        _reap(child, handles)


def _write_group(root: Path, name: str, *, samples, events):
    directory = root / name
    directory.mkdir(parents=True)
    with (directory / "processes.jsonl").open("w") as stream:
        for sample in samples:
            stream.write(json.dumps({"event": "process_sample", **sample}) + "\n")
    with (directory / "observer.jsonl").open("w") as stream:
        memory = {
            "available": True,
            "memory.current": 1 << 30,
            "memory.peak": 2 << 30,
            "memory.max": 12 << 30,
            "memory.events": events,
        }
        stream.write(json.dumps({"time_ns": 0, "event": "memory_sample", "memory": memory}) + "\n")
        stream.write(
            json.dumps(
                {
                    "time_ns": 1,
                    "event": "finish",
                    "exit_code": 0,
                    "memory": memory,
                    "memory_events_delta": events,
                    "diagnostics_degraded": False,
                }
            )
            + "\n"
        )
    return directory


def _native_sample(pid, time_ns, owner):
    return {
        "time_ns": time_ns,
        "pid": pid,
        "start_ticks": pid,
        "ppid": 1,
        "rss_bytes": 2 << 30,
        "sampled_peak_rss_bytes": 2 << 30,
        "category": "kicad-cli",
        "owner": owner,
        "worker": "gw0",
    }


NO_EVENTS = {"low": 0, "high": 0, "max": 0, "oom": 0, "oom_kill": 0, "oom_group_kill": 0}


def test_analyzer_flags_overlap_oom_and_passes_a_bounded_run(tmp_path, capsys):
    analyzer = _load_analyzer_module()
    root = tmp_path / "native-observer"
    # Two native processes whose sample windows overlap.
    _write_group(
        root,
        "bulk",
        samples=[
            _native_sample(11, 1_000_000_000, "tests/a.py::test_a (call)"),
            _native_sample(11, 3_000_000_000, "tests/a.py::test_a (call)"),
            _native_sample(12, 2_000_000_000, "tests/b.py::test_b (call)"),
            _native_sample(12, 4_000_000_000, "tests/b.py::test_b (call)"),
        ],
        events=NO_EVENTS,
    )
    assert analyzer.main([str(root), "--max-concurrency", "1"]) == 1
    assert "exceeds the configured bound 1" in capsys.readouterr().err
    assert analyzer.main([str(root), "--max-concurrency", "2"]) == 0

    # Serialised windows pass at a bound of 1, and an OOM kill never does.
    serial = tmp_path / "serial"
    _write_group(
        serial,
        "bulk",
        samples=[
            _native_sample(11, 1_000_000_000, "tests/a.py::test_a (call)"),
            _native_sample(11, 2_000_000_000, "tests/a.py::test_a (call)"),
            _native_sample(12, 3_000_000_000, "tests/b.py::test_b (call)"),
            _native_sample(12, 4_000_000_000, "tests/b.py::test_b (call)"),
        ],
        events=NO_EVENTS,
    )
    assert analyzer.main([str(serial), "--max-concurrency", "1"]) == 0
    killed = tmp_path / "killed"
    _write_group(
        killed,
        "bulk",
        samples=[_native_sample(11, 1_000_000_000, "tests/a.py::test_a (call)")],
        events={**NO_EVENTS, "oom_kill": 1},
    )
    assert analyzer.main([str(killed), "--max-concurrency", "1"]) == 1
    assert "oom_kill" in capsys.readouterr().err


def test_analyzer_reports_attribution_and_unbounded_gate_launches(tmp_path):
    analyzer = _load_analyzer_module()
    root = tmp_path / "native-observer"
    directory = _write_group(
        root,
        "bulk",
        samples=[
            _native_sample(11, 1_000_000_000, "tests/a.py::test_a (call)"),
            _native_sample(11, 2_000_000_000, "tests/a.py::test_a (call)"),
        ],
        events=NO_EVENTS,
    )
    (directory / "slots-99.jsonl").write_text(
        json.dumps(
            {
                "time_ns": 1,
                "pid": 99,
                "event": "acquire",
                "slot": 0,
                "waited_s": 0.5,
                "credited_s": 0.5,
                "owner": "tests/a.py::test_a (call)",
            }
        )
        + "\n"
        + json.dumps({"time_ns": 2, "pid": 99, "event": "release", "slot": 0})
        + "\n"
        + json.dumps(
            {
                "time_ns": 3,
                "pid": 99,
                "event": "unbounded",
                "reason": "wait_ceiling",
                "credited_s": 0.25,
                "owner": "tests/b.py::test_b (call)",
            }
        )
        + "\n"
    )
    out = tmp_path / "attribution.json"
    assert analyzer.main([str(root), "--max-concurrency", "1", "--json", str(out)]) == 1
    summary = json.loads(out.read_text())
    group = summary["groups"][0]
    assert group["native_processes"] == 1
    assert group["top_modules_by_native_seconds"][0]["module"] == "tests/a.py"
    assert group["top_tests_by_native_processes"][0]["nodeid"] == "tests/a.py::test_a (call)"
    assert group["memory"]["memory_max"] == [12 << 30]
    assert group["gate"]["unbounded_launches"] == 1
    assert group["gate"]["wait_seconds_max"] == 0.5
    # Issue #5572: queue time handed back, summed overall and per worst test.
    assert group["gate"]["timeout_credit_seconds_total"] == 0.75
    assert group["gate"]["timeout_credit_seconds_max_test"] == 0.5


def _worker_sample(pid, time_ns, owner, worker):
    return {**_native_sample(pid, time_ns, owner), "worker": worker}


def test_analyzer_simulates_what_a_bound_would_have_cost(tmp_path):
    """The bound was chosen from this model, so the model itself is tested.

    Two workers each run one 1 s native process at the same instant. A bound of
    2 costs nothing; a bound of 1 must serialise them, adding exactly one
    process' duration of wait and the same amount of span.
    """
    analyzer = _load_analyzer_module()
    root = tmp_path / "native-observer"
    second = 1_000_000_000
    _write_group(
        root,
        "bulk",
        samples=[
            _worker_sample(11, 10 * second, "tests/a.py::test_a (call)", "gw0"),
            _worker_sample(11, 11 * second, "tests/a.py::test_a (call)", "gw0"),
            _worker_sample(12, 10 * second, "tests/b.py::test_b (call)", "gw1"),
            _worker_sample(12, 11 * second, "tests/b.py::test_b (call)", "gw1"),
        ],
        events=NO_EVENTS,
    )
    out = tmp_path / "attribution.json"
    # --max-concurrency 2 passes (the observations really do show 2), while the
    # simulation independently reports what 1 would have cost that same run.
    assert (
        analyzer.main(
            [str(root), "--max-concurrency", "2", "--simulate-bound", "1", "--json", str(out)]
        )
        == 0
    )
    group = json.loads(out.read_text())["groups"][0]
    (model,) = group["simulated_bounds"]
    assert model["bound"] == 1
    assert model["observed_native_span_seconds"] == pytest.approx(1.0)
    assert model["simulated_native_span_seconds"] == pytest.approx(2.0)
    assert model["added_span_seconds"] == pytest.approx(1.0)
    assert model["total_added_wait_seconds"] == pytest.approx(1.0)
    assert model["longest_single_wait_seconds"] == pytest.approx(1.0)
    assert model["worst_tests_by_added_wait"][0]["added_wait_seconds"] == pytest.approx(1.0)

    # The bound the run already satisfied must cost nothing in the model.
    assert analyzer.main([str(root), "--simulate-bound", "2", "--json", str(out)]) == 0
    (unconstrained,) = json.loads(out.read_text())["groups"][0]["simulated_bounds"]
    assert unconstrained["added_span_seconds"] == pytest.approx(0.0)
    assert unconstrained["total_added_wait_seconds"] == pytest.approx(0.0)


def test_analyzer_rejects_a_non_positive_simulated_bound(tmp_path):
    analyzer = _load_analyzer_module()
    with pytest.raises(SystemExit):
        analyzer.main([str(tmp_path), "--simulate-bound", "0"])


def test_analyzer_requires_observations(tmp_path, capsys):
    analyzer = _load_analyzer_module()
    empty = tmp_path / "empty"
    empty.mkdir()
    assert analyzer.main([str(empty)]) == 2
    assert "no observer output" in capsys.readouterr().err


def _group(name: str, seconds_by_concurrency: dict[str, float]) -> dict:
    return {
        "group": name,
        "memory": {},
        "gate": {},
        "native_concurrency": {
            "max_observed": max(int(level) for level in seconds_by_concurrency),
            "seconds_by_concurrency": seconds_by_concurrency,
        },
    }


def test_analyzer_overshoot_is_strict_by_default_and_toleranced_only_when_stated():
    """Issue #9120: the 0.272 s overshoot measured on run 44026950753."""
    analyzer = _load_analyzer_module()
    bulk = _group("bulk", {"0": 745.312, "1": 1001.276, "2": 294.723, "3": 0.272})
    strict = analyzer.verdict([bulk], 2)
    assert len(strict) == 1 and "exceeds the configured bound 2 for 0.272s" in strict[0]
    assert analyzer.verdict([bulk], 2, tolerance_seconds=1.0) == []
    # The tolerance is a cap on time above the bound, not a pass for any overshoot.
    long_overshoot = _group("bulk", {"1": 10.0, "2": 10.0, "3": 1.5, "4": 0.5})
    assert len(analyzer.verdict([long_overshoot], 2, tolerance_seconds=1.0)) == 1
    # It never excuses an OOM kill or an unbounded launch.
    bad = _group("bulk", {"3": 0.1})
    bad["memory"] = {"oom_kill_events": 1}
    bad["gate"] = {"unbounded_launches": 2, "unbounded_reasons": {"x": 2}}
    assert len(analyzer.verdict([bad], 2, tolerance_seconds=5.0)) == 2
    assert analyzer.excess_seconds(bulk, 2) == pytest.approx(0.272)


def _subms_overshoot_group() -> dict:
    """Two long overlapping processes plus a third that overlaps for 200 ns."""
    intervals = [(0, 10_000_000), (0, 10_000_000), (5_000_000, 5_000_200)]
    return {
        "group": "sub-ms",
        "memory": {},
        "gate": {},
        "native_concurrency": _load_analyzer_module().concurrency_profile(intervals),
    }


def test_analyzer_strict_mode_fails_a_sub_millisecond_overshoot():
    """Issue #9152: an excursion the 3-decimal display histogram rounds to 0.000."""
    analyzer = _load_analyzer_module()
    group = _subms_overshoot_group()
    profile = group["native_concurrency"]
    assert profile["max_observed"] == 3
    # The display figure collapsed it to zero -- the old strict test passed here.
    assert profile["seconds_by_concurrency"]["3"] == 0.0
    assert analyzer.excess_seconds(group, 2) == pytest.approx(200e-9)

    strict = analyzer.verdict([group], 2)
    assert len(strict) == 1 and "exceeds the configured bound 2" in strict[0]
    assert len(analyzer.verdict([group], 2, tolerance_seconds=0.0)) == 1
    # A tolerance larger than the true duration (still < 0.5 ms) is honoured ...
    assert analyzer.verdict([group], 2, tolerance_seconds=1e-6) == []
    # ... and one smaller than it is not.
    assert len(analyzer.verdict([group], 2, tolerance_seconds=1e-7)) == 1


def test_analyzer_tolerance_equal_to_the_true_excess_passes():
    analyzer = _load_analyzer_module()
    group = _subms_overshoot_group()
    excess = analyzer.excess_seconds(group, 2)
    assert analyzer.verdict([group], 2, tolerance_seconds=excess) == []


@pytest.mark.skipif(native_concurrency.fcntl is None, reason="POSIX flock gate")
def test_total_waited_seconds_tracks_permit_queue_wait(tmp_path):
    """Issue #11628: cumulative permit-queue wait is exposed separately from own work."""
    slots = tmp_path / "slots"
    env = {
        native_concurrency.ENV_LIMIT: "1",
        native_concurrency.ENV_SLOT_DIR: str(slots),
    }

    # Uncontended acquisition adds negligible queue wait.
    before_free = native_concurrency.total_waited_seconds()
    with native_concurrency.native_slot(env) as permit:
        assert permit.bounded
        assert permit.waited_s < 0.05
    assert 0.0 <= native_concurrency.total_waited_seconds() - before_free < 0.05

    # Contended acquisition records the queue wait in total_waited_seconds().
    acquired = threading.Event()

    def hold_slot() -> None:
        with native_concurrency.native_slot(env):
            acquired.set()
            time.sleep(0.25)

    holder = threading.Thread(target=hold_slot)
    holder.start()
    try:
        assert acquired.wait(timeout=5.0)
        before_contended = native_concurrency.total_waited_seconds()
        started = time.monotonic()
        with native_concurrency.native_slot(env) as waited_permit:
            elapsed = time.monotonic() - started
        delta = native_concurrency.total_waited_seconds() - before_contended
        assert waited_permit.waited_s >= 0.15
        assert delta == pytest.approx(waited_permit.waited_s, abs=1e-6)
        assert 0.15 <= delta <= elapsed + 0.01
    finally:
        holder.join(timeout=5.0)
