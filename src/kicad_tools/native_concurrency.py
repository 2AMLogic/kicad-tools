"""Bound how many native KiCad subprocesses may run at once (Issue #5501).

Every ``kicad-cli`` invocation costs roughly 2.3-2.7 GiB of resident memory
(858 native launches measured across the CI bulk pool of run 35099894489:
median sampled peak 2.31 GiB, maximum 2.66 GiB), and the launches are spread
over more than fifty test modules rather than concentrated in a few. Four
pytest workers therefore reach a combined anonymous footprint above the Test
container's 12 GiB cgroup whenever three or four of them happen to overlap --
which is exactly the CONSTRAINT_MEMCG kill recorded for PR #5499 (three native
processes at 2.36/2.36/1.66 GiB) and the 12 GiB ``memory.peak`` with 209
``memory.events.max`` events recorded afterwards.

Isolating modules cannot fix a workload that is spread this thinly, so this
module bounds the *number of native processes that may exist at one time*
instead. It is completely inert unless ``KCT_NATIVE_MAX_CONCURRENCY`` names a
positive integer, so local runs, published releases and every other CI job
behave exactly as before.

Mechanism
---------
``install_from_environment()`` replaces :class:`subprocess.Popen` with a
subclass that, for native argv only, takes one permit from a cross-process
counting semaphore before the child is created and returns it once the child
has been reaped. The semaphore is a directory of ``flock``-ed slot files: the
kernel drops an ``flock`` when the holding file descriptor closes *or* when the
holding process dies, so a killed pytest worker can never strand a permit.

Permits are not re-entrant by design: only the innermost native launch takes
one. A permitted child is given ``KCT_NATIVE_SLOT_HELD=1`` so any native
descendant it spawns reuses the permit already charged for that subtree.

Waiting for a permit is ordinary wall-clock time inside the calling test. To
make a programming error impossible to turn into a hang, a permit wait longer
than ``KCT_NATIVE_SLOT_WAIT_SECONDS`` (default 120 s, versus a measured
worst-case native process lifetime of 2.7 s) gives up and launches unbounded
rather than blocking forever; the event is recorded and reported on stderr.

Timeout credit (Issue #5572)
----------------------------
Queue time is not the waiting test's own work, but ``pytest-timeout`` charges
it to that test's budget anyway, so under the bound a test's effective deadline
became "its own work plus a queue wait for a shared resource". That turned the
bound into a job-wide flake source: any native-using test whose baseline plus a
slot wait crossed the 60 s CI cap failed, and marking the current offenders
simply moved the failure to the next-heaviest native-using test (observed on
PR #5573).

So a wait *is* given back: while blocking for a permit, the gate keeps adding
the time waited so far to the deadline that is already armed, restoring "the
deadline measures the test's own work". The credit is applied *during* the
wait, before every poll sleep, not once the wait is over (Issue #6716): a
deadline that only learned about the queue time after a permit arrived could
already have fired inside the wait, which is exactly what killed queued tests
in ``time.sleep`` under CI load. Each poll credits only the time since the
previous credit (plus the sleep it is about to take), so the per-test total
equals the measured wait. Only an armed ``ITIMER_REAL`` with a
live Python ``SIGALRM`` handler is touched -- pytest-timeout's signal method,
which is its default wherever ``SIGALRM`` exists -- and only from the main
thread. Anything else (thread method, no timer armed, non-pytest use) is left
alone, so this is inert outside the case it was written for. ``subprocess``
timeouts are never touched.

Hang detection stays bounded, which is the point of the low CI cap (#2794):
the credit is capped per test at ``KCT_NATIVE_SLOT_CREDIT_SECONDS`` (default
120 s, set it to ``0`` to disable crediting entirely), so the worst-case
detection latency for a genuinely hung test is its own timeout plus that cap --
and only tests that actually queued pay any of it. A credited test that times
out anyway still reports its *configured* timeout ("Timeout (>60.0s)"), which
now understates elapsed wall clock by the credit; ``credited_s`` in the permit
records is the exact amount, per launch and per test.

While a test is queued its remaining budget therefore stays flat until the cap
is spent, after which the alarm fires normally. One small residual window is
accepted (Issue #6716): a test that starts queueing with less budget left than
the time between two credits -- the slot probes of one poll pass, well under
one ``_MAX_POLL_SECONDS`` interval, since each sleep is credited before it is
taken -- can still be killed inside the wait.

Child processes (Issue #11817)
------------------------------
The credit is taken by whoever runs ``_acquire``. When a test starts a ``kct``
child and *that* child launches ``kicad-cli``, the wait happens in a process
with no pytest timer, so nothing was credited and the queue time counted in
full against the launching test (measured in PR #11766: "Child waited 9.08 s,
credited 0 s"; with a 61 s hold the test died at its 60 s cap with its child
still queued). So a pytest worker that, with an armed deadline, launches a
non-native child tells that child where to report its permit waits
(``KCT_NATIVE_SLOT_CREDIT_LOG``, a path list, so a nested ``pytest`` reports to
every launcher up the tree): the gate in the child appends its ordinary permit
records there, ``waiting`` heartbeats included. While the worker is blocked in
``wait()`` or ``communicate()`` on that child, a helper thread re-reads those
records every ``_CHILD_POLL_SECONDS`` (and they are read once more before the
call returns) and credits the queue time of that child's tree (not a
sibling's) through the same ``_credit_wait`` path and per-test cap as an
in-process wait. Only the part of a wait that overlapped such a blocking call is
credited: each record dates its own wait, and queue time the worker spent doing
its own work delayed nothing. The blocking call itself is the standard
``subprocess`` one, unaltered. The same conditions leave it inert as today: no bound, no armed deadline,
crediting disabled, or a launch from another thread. ``subprocess`` timeouts
still measure the child's wall clock and are never extended.

The credit is as late as the report. A child writes its first heartbeat one
second after it starts queueing and the worker sees it on its next poll, so a
test with less than about 1.25 s of budget left when its child starts queueing
can still be killed -- the child-side counterpart of the #6716 window above.
Concurrently queued launches in the tree are summed, as concurrent in-process
waiters are, so such a test is credited the sum rather than the wall-clock
union; the cap bounds the difference.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

try:  # pragma: no cover - exercised by platform, not by branch
    import fcntl
except ImportError:  # pragma: no cover - Windows has no flock
    fcntl = None  # type: ignore[assignment]

__all__ = [
    "ENV_CREDIT_LOG",
    "ENV_CREDIT_SECONDS",
    "ENV_HELD",
    "ENV_LIMIT",
    "ENV_LOG",
    "ENV_OBSERVER_OUTPUT",
    "ENV_SLOT_DIR",
    "ENV_WAIT_SECONDS",
    "configured_limit",
    "install_from_environment",
    "is_native_launch",
    "native_slot",
    "slot_wait_ceiling",
    "total_waited_seconds",
]

#: Positive integer: the maximum number of simultaneous native processes.
ENV_LIMIT = "KCT_NATIVE_MAX_CONCURRENCY"
#: Directory holding the semaphore's slot files (shared by every participant).
ENV_SLOT_DIR = "KCT_NATIVE_SLOT_DIR"
#: Set in a permitted child's environment; suppresses nested re-acquisition.
ENV_HELD = "KCT_NATIVE_SLOT_HELD"
#: Fail-open ceiling on a single permit wait, in seconds.
ENV_WAIT_SECONDS = "KCT_NATIVE_SLOT_WAIT_SECONDS"
#: Per-test ceiling on how much permit-wait time is given back to an armed
#: ``pytest-timeout`` deadline (Issue #5572). ``0`` disables crediting.
ENV_CREDIT_SECONDS = "KCT_NATIVE_SLOT_CREDIT_SECONDS"
#: Optional directory for append-only JSONL permit records.
ENV_LOG = "KCT_NATIVE_SLOT_LOG"
#: Set by the gate in a child launched from a pytest worker whose deadline is
#: armed (Issue #11817): an ``os.pathsep`` list of directories to which that
#: child -- and, by inheritance, its own children -- append their permit
#: records, so the launching worker can credit their queue time to its
#: deadline. Not meant to be set by hand.
ENV_CREDIT_LOG = "KCT_NATIVE_SLOT_CREDIT_LOG"
#: ``scripts/ci/native_observer.py`` exports this to the workload it supervises.
#: Defaulting to it puts permit records beside that group's process samples, so
#: the gate is only ever logging under the same explicit diagnostics opt-in.
ENV_OBSERVER_OUTPUT = "KCT_NATIVE_OBSERVER_OUTPUT"

DEFAULT_WAIT_SECONDS = 120.0
DEFAULT_CREDIT_SECONDS = 120.0
_MIN_POLL_SECONDS = 0.005
_MAX_POLL_SECONDS = 0.05
#: How often a worker blocked in ``wait()``/``communicate()`` re-reads the
#: permit records its children reported (Issue #11817).
_CHILD_POLL_SECONDS = 0.25
#: A child credit smaller than this is applied but not recorded: an idle gate
#: reports waits of tens of microseconds, one record each.
_CREDIT_RECORD_MIN_SECONDS = 0.01
#: Position of ``env`` among the ``Popen`` arguments that follow ``args``.
_POPEN_ENV_INDEX = 9

# Kept in exact agreement with ``scripts/ci/native_observer.category`` by
# ``tests/test_native_concurrency.py`` so the gate and the independent /proc
# observer can never disagree about what counts as a native workload.
_NATIVE_EXECUTABLE = "kicad-cli"
_NATIVE_PYTHON_WORKER = "_fixed_fill_worker.py"
#: A ``kicad-cli`` invocation carrying one of these flags is a pure
#: capability/version probe -- it never loads a board and exits almost
#: immediately, so it does not need (and should not wait for) a permit
#: sized for the ~2.3-2.7 GiB board-loading launches this gate protects
#: against (Issue #5603).
_CAPABILITY_PROBE_FLAGS = frozenset({"--help", "--version"})
#: ``kicad-cli version`` -- the subcommand spelling of ``--version`` -- is the
#: argv the discovery probe in :mod:`kicad_tools.cli.runner` and
#: :func:`kicad_tools.export.gerber.get_kicad_cli_version` launch. It is just as
#: cheap (~0.24 s, ~80 MB peak RSS on the CI image versus 2.3-2.7 GiB for a
#: board load) and never opens a board. Gating it made any ``kct`` process that
#: merely *looks up* kicad-cli queue behind the real DRC launches holding every
#: permit -- a wait that is invisible to a parent's subprocess timeout (Issue
#: #6786). Only the subcommand position counts, so a stray ``version`` argument
#: elsewhere in a board-loading argv stays gated.
_CAPABILITY_PROBE_SUBCOMMANDS = frozenset({"version"})


def _is_capability_probe(arguments: Sequence[str]) -> bool:
    """Report whether ``kicad-cli`` ``arguments`` (argv[1:]) only probe capability."""
    if not _CAPABILITY_PROBE_FLAGS.isdisjoint(arguments):
        return True
    return bool(arguments) and arguments[0] in _CAPABILITY_PROBE_SUBCOMMANDS


_installed = False


def _words(args: Any, executable: Any = None) -> list[str]:
    """Normalise Popen's many argv spellings; never retain the result."""
    if isinstance(args, (str, bytes, os.PathLike)):
        candidates: Sequence[Any] = [args]
    elif isinstance(args, Sequence):
        candidates = list(args)
    else:  # pragma: no cover - Popen rejects everything else anyway
        return []
    words = []
    for candidate in candidates:
        if isinstance(candidate, (str, bytes, os.PathLike)):
            words.append(os.fsdecode(candidate))
        else:  # pragma: no cover - Popen rejects everything else anyway
            return []
    if executable is not None:
        words = [os.fsdecode(executable), *words[1:]]
    return words


def is_native_launch(args: Any, executable: Any = None) -> bool:
    """Report whether ``args`` starts a KiCad native workload.

    Recognises the ``kicad-cli`` binary and the KiCad Python zone-fill worker
    launched by :mod:`kicad_tools.zones.placement_fill`, which is a native
    ``pcbnew.ZONE_FILLER`` workload despite running under ``python``.

    A ``kicad-cli`` invocation carrying ``--help`` or ``--version``, or running
    the ``version`` subcommand (Issue #6786), is a pure capability probe rather
    than a board-loading workload (Issue #5603):
    :func:`kicad_tools.cli.runner._kicad_cli_has_fill_zones` and
    :func:`kicad_tools.cli.runner._kicad_drc_supports_refill` each launch one
    per process to detect installed-``kicad-cli`` feature support, and other
    call sites use ``["kicad-cli", "--version"]`` the same way. None of them
    ever open a board file, so none of them need to queue for the permit this
    gate sizes for real ``pcb drc`` / ``pcb fill-zones`` launches -- doing so
    anyway serialises fast, cheap probes behind slow, memory-heavy ones for no
    correctness benefit. Excluded here rather than at the call site so every
    current and future ``kicad-cli --help``/``--version`` invocation is
    covered, and kept in lockstep with ``scripts/ci/native_observer.category``
    (see the module comment above) so the independent CI observer agrees.
    """
    words = _words(args, executable)
    if not words:
        return False
    name = Path(words[0]).name
    if name == _NATIVE_EXECUTABLE:
        return not _is_capability_probe(words[1:])
    if name.startswith("python"):
        return any(Path(word).name == _NATIVE_PYTHON_WORKER for word in words[1:])
    return False


def configured_limit(environ: Any = None) -> int | None:
    """Return the configured positive bound, or ``None`` when inert."""
    environ = os.environ if environ is None else environ
    raw = environ.get(ENV_LIMIT, "")
    try:
        limit = int(raw)
    except (TypeError, ValueError):
        return None
    return limit if limit > 0 else None


def slot_wait_ceiling(environ: Any = None) -> float:
    """Return the longest a single permit acquisition may block, in seconds.

    This is the gate's fail-open bound: :func:`_acquire` waits at most this
    long for a slot and then launches unbounded rather than hanging. It is
    therefore also the largest amount of *queue* time the gate can inject into
    a caller that launches a native workload -- time which is not the caller's
    own work but is charged to whatever wall-clock budget that caller is
    running under.

    Public so a caller holding a wall-clock budget of its own can size it
    against the gate's contract instead of hardcoding a number that silently
    goes stale when ``KCT_NATIVE_SLOT_WAIT_SECONDS`` changes (Issue #5579).
    """
    environ = os.environ if environ is None else environ
    try:
        value = float(environ.get(ENV_WAIT_SECONDS, ""))
    except (TypeError, ValueError):
        return DEFAULT_WAIT_SECONDS
    return value if value > 0 else DEFAULT_WAIT_SECONDS


def _credit_ceiling(environ: Any) -> float:
    """Per-test credit cap; ``0`` (or a negative value) disables crediting."""
    raw = environ.get(ENV_CREDIT_SECONDS)
    if raw is None or raw == "":
        return DEFAULT_CREDIT_SECONDS
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_CREDIT_SECONDS
    return max(value, 0.0)


def _deadline_owner(environ: Any) -> str | None:
    """Identify the pytest item whose deadline is currently armed, if any.

    ``PYTEST_CURRENT_TEST`` is ``"<nodeid> (<phase>)"``; the phase is dropped so
    setup, call and teardown of one item share a single credit budget -- which
    matches pytest-timeout, whose default (``timeout_func_only`` false) arms one
    timer across all three phases.
    """
    raw = environ.get("PYTEST_CURRENT_TEST")
    if not raw:
        return None
    return str(raw).rsplit(" (", 1)[0]


#: ``(owner, seconds already credited)`` for the item being timed right now.
_credited: tuple[str | None, float] = (None, 0.0)
#: Cumulative seconds spent blocked in :func:`_acquire` inside this process.
_total_waited_seconds: float = 0.0
_waited_lock = threading.Lock()


def _record_process_wait(waited: float) -> None:
    """Accumulate ``waited`` seconds of permit-queue time for this process."""
    global _total_waited_seconds
    if waited <= 0:
        return
    with _waited_lock:
        _total_waited_seconds += waited


def total_waited_seconds() -> float:
    """Return cumulative seconds spent waiting for native permits in this process.

    Callers that measure a native stage's duration to estimate the intrinsic
    cost of a subsequent ``kicad-cli`` run on the same board (Issue #6273's
    ``_zone_fill_seconds``, ``oracle_completion``'s ``drc_costs``) subtract the
    delta of this counter so cross-worker permit contention (Issue #11628) does
    not masquerade as the board's own KiCad runtime.  Returns ``0.0`` when the
    gate is unconfigured.
    """
    return _total_waited_seconds


def _armed_deadline_remaining(require_main: bool = True) -> float | None:
    """Seconds left on an armed pytest-timeout ``SIGALRM`` deadline, or ``None``.

    Deliberately conservative: ``ITIMER_REAL`` counts only when a live Python
    ``SIGALRM`` handler owns it and a one-shot deadline is actually counting
    down, and only from the main thread, whose test the deadline times
    (``require_main=False`` is for the helper thread that polls child reports
    while the main thread is blocked). Every other configuration -- pytest-timeout's thread method, a repeating
    itimer, no timer at all, a non-pytest process -- reads as ``None``.
    """
    if not hasattr(signal, "setitimer"):  # pragma: no cover - Windows
        return None
    if require_main and threading.current_thread() is not threading.main_thread():
        return None
    if not callable(signal.getsignal(signal.SIGALRM)):
        # SIG_DFL would kill the process and SIG_IGN would swallow the alarm:
        # in neither case is there a deadline of ours to extend.
        return None
    try:
        remaining, interval = signal.getitimer(signal.ITIMER_REAL)
    except (OSError, ValueError):  # pragma: no cover - platform/thread guard
        return None
    if remaining <= 0 or interval:
        return None
    return remaining


def _extend_armed_deadline(seconds: float, require_main: bool = True) -> float:
    """Push an armed pytest-timeout ``SIGALRM`` deadline out by ``seconds``.

    Returns ``seconds`` when it did, and ``0.0`` whenever no armed deadline
    was found (see :func:`_armed_deadline_remaining`), so a missing credit is
    always a lost mitigation rather than a corrupted deadline.
    """
    remaining = _armed_deadline_remaining(require_main)
    if seconds <= 0 or remaining is None:
        return 0.0
    try:
        signal.setitimer(signal.ITIMER_REAL, remaining + seconds, 0)
    except (OSError, ValueError):  # pragma: no cover - platform/thread guard
        return 0.0
    return seconds


def _credit_wait(waited: float, environ: Any, require_main: bool = True) -> float:
    """Give ``waited`` seconds of queue time back to the current test's budget.

    Returns the seconds actually credited, which is ``0.0`` whenever no armed
    deadline was found or the item has already spent its cap.
    """
    global _credited
    if waited <= 0:
        return 0.0
    ceiling = _credit_ceiling(environ)
    if ceiling <= 0:
        return 0.0
    owner = _deadline_owner(environ)
    if owner is None:
        # Not inside a pytest item: no per-test budget was charged for the wait.
        return 0.0
    spent = _credited[1] if _credited[0] == owner else 0.0
    allowance = min(waited, ceiling - spent)
    if allowance <= 0:
        return 0.0
    granted = _extend_armed_deadline(allowance, require_main)
    _credited = (owner, spent + granted)
    return granted


def _slot_directory(environ: Any) -> Path:
    configured = environ.get(ENV_SLOT_DIR)
    if configured:
        return Path(configured)
    import tempfile

    return Path(tempfile.gettempdir()) / "kct-native-slots"


def _owner_id(value: str | None) -> str | None:
    """Parameter IDs may embed credentials; retain a stable digest only."""
    if not value:
        return None
    if "[" in value and "]" in value:
        start, end = value.index("["), value.rindex("]")
        digest = hashlib.sha256(value[start : end + 1].encode()).hexdigest()[:16]
        return value[:start] + "[redacted-" + digest + "]" + value[end + 1 :]
    return value


def _record_directories() -> list[str]:
    """Directories permit records are appended to, in write order.

    The explicit ``KCT_NATIVE_SLOT_LOG`` (or observer output) comes first and
    keeps working unchanged; the credit directories a launcher handed down
    (Issue #11817) follow, so a child reports to each of them.
    """
    directories: list[str] = []
    explicit = os.environ.get(ENV_LOG) or os.environ.get(ENV_OBSERVER_OUTPUT)
    if explicit:
        directories.append(explicit)
    for directory in (os.environ.get(ENV_CREDIT_LOG) or "").split(os.pathsep):
        if directory and directory not in directories:
            directories.append(directory)
    return directories


def _record(event: dict[str, Any], time_ns: int | None = None) -> None:
    """Append one permit record; diagnostics must never break a workload.

    ``time_ns`` lets a caller stamp the moment something *happened* rather than
    the moment this (slower: mkdir + open + write) function ran.
    """
    directories = _record_directories()
    if not directories:
        return
    line = (
        json.dumps(
            {
                "time_ns": time.time_ns() if time_ns is None else time_ns,
                "pid": os.getpid(),
                "worker": os.environ.get("PYTEST_XDIST_WORKER"),
                "owner": _owner_id(os.environ.get("PYTEST_CURRENT_TEST")),
                **event,
            }
        )
        + "\n"
    )
    for directory in directories:
        # One writer per file, flushed per record, so an abrupt worker death
        # still leaves every record written before it as durable history.
        with suppress(OSError, ValueError):
            path = Path(directory)
            path.mkdir(parents=True, exist_ok=True)
            with (path / f"slots-{os.getpid()}.jsonl").open("a") as stream:
                stream.write(line)


def _notice(message: str) -> None:
    # A closed or full stderr must not become a second failure.
    with suppress(Exception):
        print(f"native concurrency gate: {message}", file=sys.stderr, flush=True)


_credit_root_dir: Path | None = None


def _credit_root() -> Path:
    """This process's private tree of per-item report directories, removed at exit."""
    global _credit_root_dir
    if _credit_root_dir is None:
        import atexit
        import shutil
        import tempfile

        root = Path(tempfile.mkdtemp(prefix="kct-native-credit-"))
        creator = os.getpid()

        def discard() -> None:
            # A forked copy of this process inherits the registration but must
            # not remove the original's tree.
            if os.getpid() == creator:
                shutil.rmtree(root, ignore_errors=True)

        atexit.register(discard)
        _credit_root_dir = root
    return _credit_root_dir


class _ChildReport:
    """Queue time that held up the worker while it waited on one child's tree.

    Every non-native child launched with an armed deadline gets its own report
    directory, so waiting on it credits only what *its* tree queued, never a
    sibling's (Issue #11817). :meth:`block` and :meth:`unblock` mark the calls in
    which the worker waits on that child, and :meth:`poll` credits the reported
    waits only where they overlap one. The per-test cap stays shared, in
    :func:`_credit_wait`.
    """

    def __init__(self, owner: str, directory: Path) -> None:
        self._owner = owner
        #: Where this child's tree appends its permit records.
        self.directory = directory
        #: record file -> ``[complete lines read, finished waits, in-flight wait]``,
        #: each wait a ``(start, end)`` pair in epoch seconds
        self._files: dict[Path, list[Any]] = {}
        #: Past blocking calls, and when the current one (if any) began. Kept
        #: because a record can arrive after the call its wait overlapped.
        self._windows: list[tuple[float, float]] = []
        self._blocked_since: float | None = None
        self._reported = 0.0
        self._offered = 0.0

    @property
    def reported(self) -> float:
        """Reported queue seconds that overlapped a blocking call, credited or not."""
        return self._reported

    def block(self) -> None:
        """The worker is about to block on this child."""
        self._blocked_since = time.time()

    def unblock(self) -> None:
        """The blocking call ended."""
        if self._blocked_since is not None:
            self._windows.append((self._blocked_since, time.time()))
            self._blocked_since = None

    def destinations(self) -> list[str]:
        """The directories to hand the child, this report's own last.

        Directories this process was itself handed (``KCT_NATIVE_SLOT_CREDIT_LOG``
        in its own environment, i.e. it is a nested ``pytest``) come first, so
        every launcher up the tree is told as well.
        """
        inherited = [
            entry for entry in (os.environ.get(ENV_CREDIT_LOG) or "").split(os.pathsep) if entry
        ]
        return [*inherited, str(self.directory)]

    def active(self) -> bool:
        """Whether a blocking call made now could be credited to this child's item."""
        return (
            self._owner == _deadline_owner(os.environ)
            and threading.current_thread() is threading.main_thread()
        )

    def poll(self) -> float:
        """Credit queue time newly found to overlap a blocking call; return it."""
        if self._owner != _deadline_owner(os.environ):
            return 0.0
        try:
            paths = sorted(self.directory.glob("slots-*.jsonl"))
        except OSError:
            return 0.0
        now = time.time()
        windows = self._windows
        if self._blocked_since is not None:
            windows = [*windows, (self._blocked_since, now)]
        reported = 0.0
        for path in paths:
            entry = self._files.setdefault(path, [0, [], None])
            lines, finished, in_flight = entry
            try:
                data = path.read_bytes()
            except OSError:
                data = b""
            # A torn tail (the child appends while we read) is left for the
            # next poll.
            complete = data[: data.rfind(b"\n") + 1].decode("utf-8", "replace").split("\n")[:-1]
            for raw in complete[lines:]:
                lines += 1
                try:
                    record = json.loads(raw)
                    event = record.get("event")
                    waited = float(record.get("waited_s") or 0.0)
                    ended = float(record.get("time_ns") or 0) / 1e9
                except (AttributeError, TypeError, ValueError):
                    continue
                if event in ("acquire", "unbounded"):
                    finished.append((ended - waited, ended))
                    in_flight = None
                elif event == "waiting":
                    in_flight = (ended - waited, ended)
                elif event == "release":
                    in_flight = None
            entry[0], entry[2] = lines, in_flight
            for start, end in finished if in_flight is None else [*finished, in_flight]:
                for opened, closed in windows:
                    reported += max(0.0, min(end, closed) - max(start, opened))
        self._reported = reported
        fresh = reported - self._offered
        if fresh <= 0:
            return 0.0
        self._offered = reported
        return _credit_wait(fresh, os.environ, require_main=False)


@contextmanager
def _polling(poll: Callable[[], None]) -> Iterator[None]:
    """Call ``poll`` every ``_CHILD_POLL_SECONDS`` from a helper thread meanwhile.

    A thread, so the caller's blocking ``subprocess`` call runs unaltered. It
    blocks every signal (inherited from the mask set around its start), so
    ``SIGALRM`` still interrupts the main thread's call.
    """
    stop = threading.Event()

    def run() -> None:
        while not stop.wait(_CHILD_POLL_SECONDS):
            poll()

    thread = threading.Thread(target=run, name="kct-native-child-credit", daemon=True)
    try:
        previous = signal.pthread_sigmask(signal.SIG_BLOCK, signal.valid_signals())
        try:
            # No thread means a later credit, never a failed wait.
            with suppress(RuntimeError):
                thread.start()
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, previous)
        yield
    finally:
        stop.set()
        if thread.ident is not None:
            thread.join()


_child_report_ids = itertools.count()


def _child_report() -> _ChildReport | None:
    """A report for one child about to be launched; ``None`` when inert.

    Returned only when every condition for crediting a reported wait holds at
    launch time: the bound is set, crediting is enabled, this is a pytest
    item's main thread, and its deadline is armed.
    """
    if configured_limit() is None or fcntl is None:
        return None
    owner = _deadline_owner(os.environ)
    if _credit_ceiling(os.environ) <= 0 or owner is None:
        return None
    if _armed_deadline_remaining() is None:
        return None
    try:
        item = hashlib.sha256(owner.encode()).hexdigest()[:16]
        # The pid keeps a forked copy, which inherits the counter, apart.
        directory = _credit_root() / item / f"{os.getpid()}-{next(_child_report_ids)}"
        directory.mkdir(parents=True, exist_ok=True)
    except OSError:
        # No report directory means no child credit: a lost mitigation, never
        # a failed launch.
        return None
    return _ChildReport(owner, directory)


class _Permit:
    """One held slot; releasing closes the fd, which drops the ``flock``."""

    def __init__(self, fd: int | None, index: int | None, waited_s: float) -> None:
        self._fd = fd
        self.index = index
        self.waited_s = waited_s

    @property
    def bounded(self) -> bool:
        """False when the gate failed open instead of holding a slot."""
        return self._fd is not None

    def release(self) -> None:
        fd, self._fd = self._fd, None
        if fd is None:
            return
        # Issue #9120: stamp the release BEFORE closing the fd. Closing drops
        # the flock, after which the next holder can acquire and log its
        # "acquire" while this process is still in _record() (mkdir + open +
        # write). Stamping afterwards made a handoff look like two holders at
        # once (13 inversions, 3.6 s of phantom "permit concurrency 3" in one
        # bulk run) although flock never granted a third permit.
        released_ns = time.time_ns()
        with suppress(OSError):
            os.close(fd)
        _record({"event": "release", "slot": self.index}, time_ns=released_ns)


def _try_slot(directory: Path, index: int) -> int | None:
    fd = os.open(directory / f"slot-{index}", os.O_CREAT | os.O_RDWR, 0o666)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


def _acquire(limit: int, environ: Any) -> _Permit:
    directory = _slot_directory(environ)
    ceiling = slot_wait_ceiling(environ)
    started = time.monotonic()
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        # Without a shared directory there is no semaphore to take. Launching
        # unbounded is strictly better than failing a test over diagnostics.
        _notice(f"slot directory unavailable ({exc.__class__.__name__}); launching unbounded")
        _record({"event": "unbounded", "reason": "slot_directory_unavailable"})
        return _Permit(None, None, 0.0)
    poll = _MIN_POLL_SECONDS
    # Wait time already offered to the armed deadline (Issue #6716), and the
    # part of it that was actually granted. Crediting happens incrementally
    # *during* the wait, so a queued test's deadline can never expire while it
    # is still sleeping between polls (until its per-test cap is spent).
    accounted = 0.0
    credited = 0.0
    # Issue #9803: an "acquire" record only exists once the permit is granted,
    # so a watcher reading the log mid-wait (the stdout-contract helper, whose
    # 50 s subprocess deadline charges this queue) sees nothing while the
    # launch is still queued. A periodic "waiting" heartbeat -- only written
    # when permit logging is already enabled -- makes the in-flight wait
    # observable without granting anything.
    heartbeat_s = 1.0
    next_heartbeat = heartbeat_s

    def settle(waited: float) -> float:
        """Credit any wait not yet offered; return the total granted."""
        nonlocal accounted, credited
        if waited > accounted:
            credited += _credit_wait(waited - accounted, environ)
            accounted = waited
        return credited

    while True:
        for index in range(limit):
            try:
                fd = _try_slot(directory, index)
            except OSError as exc:
                waited = time.monotonic() - started
                _record_process_wait(waited)
                credited = settle(waited)
                _notice(f"slot file unavailable ({exc.__class__.__name__}); launching unbounded")
                _record(
                    {
                        "event": "unbounded",
                        "reason": "slot_file_unavailable",
                        "waited_s": round(waited, 6),
                        "credited_s": round(credited, 6),
                    }
                )
                return _Permit(None, None, waited)
            if fd is not None:
                waited = time.monotonic() - started
                _record_process_wait(waited)
                credited = settle(waited)
                _record(
                    {
                        "event": "acquire",
                        "slot": index,
                        "waited_s": round(waited, 6),
                        "credited_s": round(credited, 6),
                    }
                )
                return _Permit(fd, index, waited)
        waited = time.monotonic() - started
        if waited >= ceiling:
            # Measured worst-case native lifetime in this pool is 2.7 s, so a
            # wait this long means a defect, not contention. Proceed unbounded
            # rather than converting it into an unbounded hang.
            _record_process_wait(waited)
            credited = settle(waited)
            _notice(
                f"no slot after {waited:.0f}s (limit {limit}); launching unbounded. "
                f"Credited {credited:.1f}s of that wait back to the caller's deadline; "
                "subprocess timeouts are unchanged."
            )
            _record(
                {
                    "event": "unbounded",
                    "reason": "wait_ceiling",
                    "waited_s": round(waited, 6),
                    "credited_s": round(credited, 6),
                }
            )
            return _Permit(None, None, waited)
        if waited >= next_heartbeat:
            # Issue #9803: surface the still-unsatisfied wait to whoever reads
            # the permit log, then hold one record per further heartbeat slice.
            _record({"event": "waiting", "waited_s": round(waited, 6)})
            next_heartbeat += heartbeat_s
        # Pre-pay the sleep we are about to take: ``time.sleep`` never returns
        # early (PEP 475), so by the next poll the test really has waited at
        # least this long and the running total still equals the measured
        # wait. Without the pre-payment a deadline with less than ``poll``
        # left could still fire inside this sleep.
        settle(waited + poll)
        time.sleep(poll)
        poll = min(poll * 2, _MAX_POLL_SECONDS)


@contextmanager
def native_slot(environ: Any = None) -> Iterator[_Permit]:
    """Hold one native permit for the duration of the block."""
    environ = os.environ if environ is None else environ
    limit = configured_limit(environ)
    if limit is None or fcntl is None or environ.get(ENV_HELD):
        yield _Permit(None, None, 0.0)
        return
    permit = _acquire(limit, environ)
    try:
        yield permit
    finally:
        permit.release()


class _GatedPopen(subprocess.Popen):
    """``Popen`` that holds a native permit for the child's whole lifetime."""

    def __init__(self, args: Any, *rest: Any, **kwargs: Any) -> None:
        permit: _Permit | None = None
        report: _ChildReport | None = None
        extra: dict[str, str] = {}
        limit = configured_limit()
        native = is_native_launch(args, kwargs.get("executable"))
        if limit is not None and fcntl is not None and not os.environ.get(ENV_HELD) and native:
            permit = _acquire(limit, os.environ)
            if permit.bounded:
                # Charge the whole subtree once: a native descendant of a
                # permitted child reuses this permit instead of deadlocking
                # behind it.
                extra[ENV_HELD] = "1"
        elif not native:
            # This child may launch ``kicad-cli`` itself, in a process with no
            # pytest deadline to credit its queue time (Issue #11817): have its
            # tree report its waits back to this worker.
            report = _child_report()
            if report is not None:
                extra[ENV_CREDIT_LOG] = os.pathsep.join(report.destinations())
        if extra:
            # ``env`` may arrive positionally; forward the augmented mapping
            # exactly once, in whichever slot the caller used.
            positional = len(rest) > _POPEN_ENV_INDEX
            source = rest[_POPEN_ENV_INDEX] if positional else kwargs.get("env")
            env = {**(os.environ if source is None else source), **extra}
            if positional:
                rest = (*rest[:_POPEN_ENV_INDEX], env, *rest[_POPEN_ENV_INDEX + 1 :])
            else:
                kwargs["env"] = env
        self._kct_permit = permit
        self._kct_report = report
        self._kct_waiting = False
        self._kct_granted = 0.0
        try:
            super().__init__(args, *rest, **kwargs)
        except BaseException:
            self._kct_release()
            raise

    def _kct_release(self) -> None:
        permit, self._kct_permit = getattr(self, "_kct_permit", None), None
        if permit is not None:
            permit.release()

    def _kct_credit(self) -> None:
        """Credit whatever this child's tree has newly reported."""
        if self._kct_report is not None:
            self._kct_granted += self._kct_report.poll()

    @contextmanager
    def _kct_blocked(self) -> Iterator[None]:
        """Around a blocking call: credit its queue time, return a spent permit.

        ``communicate()`` ends in ``wait()``, so a nested call defers to the
        outer one, which keeps the record whole.
        """
        report = getattr(self, "_kct_report", None)
        if report is None or self._kct_waiting or not report.active():
            try:
                yield
            finally:
                if self.returncode is not None:
                    self._kct_release()
            return
        self._kct_waiting = True
        self._kct_granted = 0.0
        report.block()
        try:
            with _polling(self._kct_credit):
                yield
        finally:
            report.unblock()
            # The child may have reported (and exited) since the last poll.
            self._kct_credit()
            self._kct_waiting = False
            if self._kct_granted >= _CREDIT_RECORD_MIN_SECONDS:
                _record(
                    {
                        "event": "child_credit",
                        "child": self.pid,
                        "waited_s": round(report.reported, 6),
                        "credited_s": round(self._kct_granted, 6),
                    }
                )
            if self.returncode is not None:
                self._kct_release()

    def poll(self) -> int | None:
        code = super().poll()
        if code is not None:
            self._kct_release()
        return code

    def wait(self, timeout: float | None = None) -> int:
        with self._kct_blocked():
            return super().wait(timeout)

    def communicate(self, input: Any = None, timeout: float | None = None) -> Any:
        with self._kct_blocked():
            return super().communicate(input, timeout)

    def __exit__(self, *exc: Any) -> Any:
        try:
            return super().__exit__(*exc)
        finally:
            # ``Popen.__exit__`` waits, so the child is gone by now even when
            # the body raised.
            self._kct_release()

    def __del__(self, *args: Any, **kwargs: Any) -> None:
        # Last-resort return for a child that is never waited on. The kernel
        # would release the flock at process exit regardless.
        with suppress(Exception):
            self._kct_release()
        with suppress(Exception):
            super().__del__(*args, **kwargs)


def install_from_environment() -> bool:
    """Install the gate when configured. Idempotent; returns whether active."""
    global _installed
    if _installed:
        return True
    if configured_limit() is None or fcntl is None:
        return False
    if subprocess.Popen is not _GatedPopen:
        subprocess.Popen = _GatedPopen  # type: ignore[misc]
    _installed = True
    return True
