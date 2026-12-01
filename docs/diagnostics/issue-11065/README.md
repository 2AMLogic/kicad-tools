# Issue #11065 — the 99% bulk `Test` stall after an xdist worker crash

Retained evidence for the cancelled `Test` job of run `46398583950` attempt 1
(PR #11027, head `d1be985c`) and for the local controls that reproduced and
removed the stall. The fix lives in `tests/xdist_replacement_followup.py`.

| | |
|---|---|
| Source revision | `a3ee918ad` (`main`, 2026-11-30) |
| Toolchain | pytest 9.1.1, pytest-xdist 3.8.0 (the newest release on PyPI at the time), Python 3.12, `--dist loadgroup -n 4 --timeout=60` |
| Host | shared Loom dispatch worker, 8 vCPU, Linux; controls run two to four `pytest -n` workers for a few seconds each |
| CI evidence | job `141778915098` (attempt 1, cancelled) and `141845763982` (attempt 2, success), job logs only |

## TL;DR

The stall is not a slow test and not a hung teardown. It is a deadlock in
pytest-xdist 3.8.0's `LoadScopeScheduling` that follows **any** worker crash
under `--dist loadgroup`:

1. `remove_node` re-queues the dead node's whole `assigned_work`, which still
   lists every unit that node ever completed, so thousands of *empty* units
   land behind the real work at the end of the queue.
2. The worker only starts a test after the controller has queued the *next*
   command (`run_one_test` blocks on `torun.get()` for the following item
   first). `_assign_work_unit` sends nothing for an empty unit, so a node that
   pops one with a single test left never starts that test, and `shutdown` is
   only sent once the queue is empty, which only completions can make happen.
3. The replacement worker xdist spawns is handed one unit and no follow-up, so
   it never starts either.

`tests_finished` needs an empty queue and at most one pending test on every
node, so none of this ever ends the session. In attempt 1: the replacement
held one test, each of the three survivors stalled on one, and the dead
worker's three pending units stayed at the end of the queue — **seven results
that never arrived**, which is exactly what the job log shows.

## Attempt 1 against its same-commit rerun

| | attempt 1 (`141778915098`) | attempt 2 (`141845763982`) |
|---|---|---|
| `Run tests` step | 10:31:08 → cancelled 12:17:35 (119 of 120 min) | 12:36:31 → 13:45:16 (68m45s, success) |
| Bulk session start | 10:33:02, `4 workers [65199 items]` | 12:38:12, `4 workers [65199 items]` |
| Worker exits | `gw1` lost: `Fatal Python error: Segmentation fault` at 11:11:16, `[gw1] node down` at 11:11:21 (5.3 s later), `replacing crashed worker gw1` | none: no `node down`, no replacement, no fault |
| Synthetic failure | `[gw1] [ 55%] FAILED tests/test_mcp_session.py::TestSessionManagerThreadSafety::test_concurrent_access_with_queries` | none |
| Last complete `[ 99%]` line | 11:40:53.98 (67m51s into the session) | 13:44:55.53 (66m43s into the session) |
| `[100%]` line | never | 13:45:09.90, 14.4 s after the last `[ 99%]` line |
| Results emitted | 65193 of the 65200 expected (65199 tests plus the synthetic `F`; the crashed test's re-run is one of the 65199) | 65199 of 65199 |
| Final summary, `--durations`, junit | none written (the process was killed before `sessionfinish`) | `65107 passed, 92 skipped, 1 xfailed in 4117.48s (1:08:37)` |
| Evidence that survived | job log only: `KCT_NATIVE_DIAGNOSTICS: false`, so no observer output; no bulk junit | job log and bulk junit |
| Elapsed between last `[ 99%]` line and end | 36m41s with no further complete progress line | 14.4 s |

What the attempt 1 log can and cannot say:

- **Established from the log.** One worker was lost and replaced. Progress
  continued at the pre-crash rate to 99%. The partial line flushed at
  cancellation holds 26 result characters; every progress character is
  written with `flush=False` and only the line-end percentage flushes, so
  those 26 carry no timing information. 65193 results were emitted and seven
  were outstanding when the job was cancelled.
- **Not established from the log.** Which worker held which of the seven
  tests, and when the 26 results arrived. The job log names no test after
  99%. The assignment below comes from the mechanism and the controls, not
  from attempt 1's own record.
- **The 5.3 s between the fault and `node down`** is the controller noticing
  the closed pipe, not a stall: the other three workers completed about two
  hundred tests in that window. A segmentation fault while the kernel writes a
  core is a plausible cause; it was not measured.

## Mechanism, from xdist 3.8.0's source

- `xdist/remote.py` `run_one_test`: `self.nextitem_index = self.torun.get()`
  runs **before** `pytest_runtest_protocol`. The `get()` blocks. A worker with
  exactly one queued item therefore waits for another `runtests` or
  `shutdown` command before it runs that item.
- `xdist/scheduler/loadscope.py` `_reschedule` sends a node one unit per call
  and is called again only when that node completes a test; it sends
  `shutdown` only when `workqueue` is empty. `_assign_work_unit` sends
  `runtests` with the unit's incomplete tests, which is an empty list for a
  unit whose tests were all completed by the dead node.
- `remove_node` does `self.workqueue.update(workload)` with the dead node's
  entire `assigned_work`, completed units included. By 55% a worker has
  accumulated thousands of them.
- `schedule()` for a node that joins after the initial distribution calls
  `_reschedule` once per node and returns; the "start with at least two work
  units" and "start node shutdown when the queue is empty" steps run only on
  the first call.
- `tests_finished` is `not workqueue and every node has <= 1 pending test`;
  `DSession.loop_once` checks it only after an event, and with every node
  blocked in `torun.get()` no event ever comes.

Attempt 1's seven outstanding results, by this mechanism: one on the
replacement, one on each of the three survivors (each popped an empty unit
with one test left), and the dead worker's own three pending units at the
very end of the queue (its running test, whose re-run never happened, and two
queued ones).

## Controls (bounded, local)

All run on the worktree venv with `-p no:cacheprovider -o addopts=` under a
hard `timeout -s KILL`; `rc=137` means the cap was hit, i.e. the session
hung. The crashing test kills its worker once with `SIGKILL` and passes on
re-run, like a one-off fault.

| control | without the guard | with the guard |
|---|---|---|
| CI shape: 4 workers, units of 7/3/2 tests first (`--loadscope-reorder`), 3000 single-test units, crash at 55% | 3 runs, 3 hangs at the 60 s cap; 3006 of 3013 expected results, the last of them `[ 99%]` | 6 runs, 6 completions: `1 failed, 3012 passed`, `rc=1` |
| 2 workers, one crash, every remaining unit of 3 tests | hang at the 30 s cap | `1 failed, 62 passed`, `rc=1` |
| 2 workers, one crash, every remaining unit of 1 test | completes on its own: `1 failed, 22 passed` | `1 failed, 22 passed`, `rc=1` |
| 4 tests, 2 workers (the first reproduction) | hang | `1 failed, 4 passed`, `rc=1` |
| `tests/test_xdist_replacement_followup.py::test_session_reports_every_test_after_a_worker_crashes` | 2 runs, 2 hangs at the 30 s cap | `1 failed, 318 passed`, `rc=1`, 3 runs |

The missing results in the CI-shaped control were the same seven shapes as in
attempt 1: the crashed test's re-run, two units queued on the dead worker, one
unit on the replacement, and the last three units of the queue.

A second stock-xdist race showed up in one control run: the controller
processed a `runtest_protocol_complete` from a worker that had already died,
rescheduled onto it, and `Channel.send` raised `OSError: cannot send
(already closed?)`, which ends the session with `INTERNALERROR` (exit 3). It
is a fast failure rather than a stall, and the guard treats a closed channel
as the node being down.

## Correction

`tests/conftest.py::pytest_configure` registers `tests/xdist_replacement_followup.py`
with the controller. For a `LoadScopeScheduling`-family scheduler it:

- drops completed units from the head of the queue before any unit is
  assigned, and sends `shutdown` when nothing real remains;
- gives a node added after the initial distribution one more unit (or
  `shutdown`), announced as `gwN joined after the initial distribution; follow-up: ...`;
- lets `OSError` from a send to a closed channel pass, leaving the unit to
  the `errordown` re-queue;
- prints `gwN holds K pending test(s) and has not reported for Ns` once a node
  with pending work has been silent for twice the per-test timeout. Each check
  walks every scope ever assigned to a worker. The controller checks on the
  first report, then on the first report after an interval of one quarter of
  the silence threshold, capped at 10 s (Issue #11132). With `--timeout=8`
  the interval is 4 s. A check requires a worker to report.

Test selection, `--timeout=60` and pytest's failure status are untouched: in
every control the crashed test is still reported as the one failure and every
other test is reported exactly once.

## Observability for the next stall

The opt-in native observer now tails the `pytest-PID.jsonl` event files and,
for a phase open longer than `--outstanding-after` (default 120 s), prints
`native observer: outstanding pytest pid=... worker=... phase=... age_s=...
live=... nodeid=...` to stderr, so it reaches the job log before a job is
killed at its cap; `live=False` distinguishes a lost worker from a long phase.
See `scripts/ci/native_observer.md`.

The controller-side lines and the observer report different stalls, and none
of the three covers all of them:

- `gwN joined after the initial distribution; follow-up: ...` is written when
  the node joins, whatever the other workers do.
- `gwN holds K pending test(s) ...` is evaluated from the controller's report
  hook, so it only appears while at least one worker still reports, i.e. in a
  partial stall. It names a replacement that collected but never started a
  test, and a worker blocked before starting the test it holds. Once every
  worker is silent (attempt 1's shape once the stall began) no report arrives
  and the line is not printed.
- The observer's `outstanding` line names a worker stuck **inside** an open
  test phase. A replacement that never started a test writes no phase, and a
  worker blocked before starting its test has none open, so this report shows
  neither.

## Separately tracked

The trigger was a product defect, not a CI one: concurrent `query_move` calls
read one shared `rtree.Index` and the index faults in `Index_Destroy` when the
session is rolled back. Reproduced locally in 2 of 5 in-process loops with the
identical stack; tracked in #11072.

## Still open

- Whether the deadlock also reaches `--dist loadscope` runs the same way was
  not exercised; the code path is the same class, and the guard covers both.
- The controls kill a worker with `SIGKILL`; the hosted fault was `SIGSEGV`
  with a 5.3 s detection delay. The re-queue the mechanism depends on happens
  after detection either way.
- An upstream fix in pytest-xdist would make the guard redundant; none exists
  in 3.8.0, the newest release.
