"""Structural tests for ``slow-tests.yml``'s schedule-first contract (Issue #11352).

The slow suite had no green run between 2026-10-27 and 2026-12-01, and
nothing surfaced it: every push to main started another ~95 runner-minute
failure nobody acted on, and because push and schedule runs shared one
``concurrency`` group (both resolve ``github.ref`` to ``refs/heads/main``)
each new push replaced the still-pending cron run, so no scheduled run ever
ran. The workflow is not a PR check, so none of this was visible at merge
time.

What is pinned here, by *evaluating* the workflow's own expressions rather
than matching their text (same approach as ``test_ci_merge_group_invariants``):

* The three cron strings are unchanged and ``push`` is not a trigger. The
  Sunday ``0 9 * * 0`` string is load-bearing: ``KCT_LATTICE_BOARD_GUARD``
  is keyed off that exact string.
* The pause is a pause: the raw workflow still records the restore
  condition and the verbatim ``push`` block to re-add.
* Scheduled runs get a concurrency group no ``push`` / ``workflow_dispatch``
  run can share, and ``cancel-in-progress`` stays false.
* The failure signal fires for EVERY non-success need on a scheduled run --
  ``failure``, ``cancelled`` (a ``timeout-minutes`` kill is recorded that
  way) and ``skipped`` (behind a failed ``kicad_pin``) alike -- and never on
  another event. ``failure()`` alone would let the last two through silently.
* The signal holds its grants (``actions: read`` for the run's job list,
  ``issues: write`` for the filing) job-locally only, dedups on an exact
  title and never posts a literal ``@path`` body.
* The signal names the repository for ``gh``. The job has no checkout, so
  its step runs in an empty workspace where ``gh issue create`` /
  ``gh issue comment`` cannot resolve a repository from a git remote; both
  branches are run from an empty directory against a stub ``gh``.

Out of scope: the pytest invocation itself (``-m slow`` selection, timeouts,
xdist) and the two board-07 ratchets' logic.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.test_ci_merge_group_invariants import _evaluate, _interpolate, _unwrap

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW_PATH = REPO_ROOT / ".github/workflows/slow-tests.yml"
RAW: str = WORKFLOW_PATH.read_text()

#: The schedule, verbatim and in order. The third entry is the Sunday
#: lattice-guard run: the lattice test step keys
#: ``KCT_LATTICE_BOARD_GUARD`` off that exact cron string (Issue #6463).
CRONS = ["0 3 * * *", "0 15 * * *", "0 9 * * 0"]
LATTICE_GUARD_CRON = "0 9 * * 0"

SIGNAL_JOB = "signal-scheduled-failure"
PIN_JOB = "kicad_pin"

#: The ``push`` block as it stood before Issue #11352 paused it. The workflow
#: must keep it, verbatim and commented out, so restoring is a copy-paste and
#: not a reconstruction.
PAUSED_PUSH_BLOCK = """push:
  branches: [main]
  paths:
    - "src/**"
    - "tests/**"
    - "pyproject.toml"
    - "uv.lock"
    - ".github/workflows/slow-tests.yml"
    # Board 07 copper-safety DRC ratchet inputs (#6738).
    - "boards/07-matchgroup-test/**"
    - "scripts/ci/check_copper_safety_drc.py"
    - ".github/copper-safety-drc-floor.yml"
    # Board 07 --differential-pairs baseline ratchet inputs (#7795).
    - "scripts/ci/check_board07_diffpair_baseline.py"
    - ".github/board07-diffpair-baseline.yml"
"""

NON_SUCCESS_RESULTS = ["failure", "cancelled", "skipped"]


@pytest.fixture(scope="module")
def workflow() -> dict[str, Any]:
    return yaml.safe_load(RAW)


def _on(workflow: dict[str, Any]) -> dict[str, Any]:
    # PyYAML reads the bare `on` key as the boolean True.
    return workflow.get(True, workflow.get("on"))


def _paused_push_comment() -> str:
    """The comment block between the last cron and ``workflow_dispatch:``."""
    match = re.search(
        r'- cron: "0 9 \* \* 0"\n(?P<body>.*?)^  workflow_dispatch:', RAW, re.S | re.M
    )
    assert match is not None, "could not find the trigger block after the Sunday cron"
    return match.group("body")


def _comment_text_lines(block: str) -> list[str]:
    """Strip the YAML comment prefix from each line of a commented block."""
    lines = []
    for line in block.splitlines():
        assert line.startswith("  #"), f"not a comment line inside the trigger block: {line!r}"
        lines.append(line[4:] if line.startswith("  # ") else "")
    return lines


def _commands(script: str) -> str:
    """The executable lines of a ``run:`` script, comments dropped.

    Several assertions are negatives ("never uses ``--search``"), and the
    script's own comments explain why those forms were rejected -- they
    must not trip the check.
    """
    return "\n".join(line for line in script.splitlines() if not line.lstrip().startswith("#"))


# --- triggers ---------------------------------------------------------------


def test_schedule_is_unchanged_and_push_is_not_a_trigger(workflow: dict[str, Any]) -> None:
    on = _on(workflow)
    assert [entry["cron"] for entry in on["schedule"]] == CRONS
    assert set(on) == {"schedule", "workflow_dispatch"}, (
        f"triggers changed: {sorted(on)} -- push must stay paused while the workflow is red, "
        "and no new trigger may share the schedule's concurrency group (Issue #11352)"
    )


def test_lattice_guard_still_keys_off_the_sunday_cron(workflow: dict[str, Any]) -> None:
    step = next(
        s
        for s in workflow["jobs"]["board-07-diffpair-ratchet"]["steps"]
        if s.get("name") == "Run slow lattice tests"
    )
    assert step["env"]["KCT_LATTICE_BOARD_GUARD"] == (
        "${{ github.event.schedule == '0 9 * * 0' && '1' || '' }}"
    )
    # The gate must really see the cron it keys off: a renamed cron would
    # silently disable the board-05 guard.
    assert LATTICE_GUARD_CRON in CRONS


def test_slow_partitions_cover_the_same_files_and_keep_per_job_limits(workflow, tmp_path):
    jobs = workflow["jobs"]
    script = REPO_ROOT / "scripts/ci/jobs/slow-tests.sh"
    uv = tmp_path / "uv"
    uv.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
    uv.chmod(0o755)
    lanes = {}
    for lane, job_name in {
        "remaining": "slow-tests",
        "routes": "board-07-copper-safety-drc",
        "lattice": "board-07-diffpair-ratchet",
    }.items():
        job = jobs[job_name]
        assert job["timeout-minutes"] == 90
        steps = job["steps"]
        (run_tests,) = [
            step for step in steps if step.get("run") == f"{script.relative_to(REPO_ROOT)} {lane}"
        ]
        if lane != "remaining":
            artifact = next(step for step in steps if step.get("name") == "Upload DRC report")
            assert steps.index(run_tests) > steps.index(artifact)
            assert run_tests["if"] == "${{ !cancelled() && steps.native.outcome == 'success' }}"
            assert any(step.get("id") == "native" for step in steps[: steps.index(artifact)])
        args = subprocess.check_output(
            [shutil.which("bash") or "bash", str(script), lane],
            env={**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"},
            text=True,
        ).splitlines()
        assert args[args.index("-m") + 1] == "slow"
        assert "-v" in args and "-rfEs" in args and "--timeout=1200" in args
        assert "--durations=25" in args and "--benchmark-disable" in args
        assert args[args.index("-o") + 1] == "addopts="
        assert args[args.index("-n") + 1] == ("auto" if lane == "remaining" else "0")
        if lane == "remaining":
            assert args[args.index("--dist") + 1] == "loadscope"
        lanes[lane] = args

    routes = {p for p in lanes["routes"] if p.endswith(".py")}
    lattice = {p for p in lanes["lattice"] if p.endswith(".py")}
    assert routes == {
        "tests/router/test_board03_routing_baseline.py",
        "tests/test_route_auto_mfr_tier_integration.py",
        "tests/test_routing_plan_5510.py",
    }
    assert lattice == {"tests/test_lattice_boards_manufacturable_6449.py"}
    ignored = {p.removeprefix("--ignore=") for p in lanes["remaining"] if p.startswith("--ignore=")}
    assert ignored == routes | lattice
    assert all((REPO_ROOT / path).is_file() for path in ignored)
    # The remaining lane must discover new slow modules through pytest's
    # normal testpaths; a positive path selection could silently drop them.
    assert not any(arg.startswith("tests/") for arg in lanes["remaining"])
    assert "-k" not in lanes["remaining"]


def test_push_pause_records_the_restore_condition() -> None:
    block = _paused_push_comment()
    assert "Restore condition:" in block
    # Both halves of the condition, so a later edit cannot drop one.
    assert "SCHEDULED run is green" in block
    assert "push runs' results would be acted on" in block


def test_push_pause_keeps_the_verbatim_block_to_restore() -> None:
    lines = _comment_text_lines(_paused_push_comment())
    start = next(i for i, line in enumerate(lines) if line.strip() == "push:")
    # The block is commented one level deeper than the trigger entries.
    restored = "\n".join(line[2:] for line in lines[start:])
    assert restored.rstrip("\n") + "\n" == PAUSED_PUSH_BLOCK


# --- concurrency ------------------------------------------------------------


def _group(event_name: str, ref: str = "refs/heads/main") -> str:
    return _interpolate(
        yaml.safe_load(RAW)["concurrency"]["group"],
        {"github": {"event_name": event_name, "ref": ref}},
    )


def test_scheduled_runs_own_a_concurrency_group_no_push_run_can_share() -> None:
    schedule = _group("schedule")
    assert schedule == "slow-tests-schedule"
    # A push and a manual dispatch on main resolve to the same ref a cron run
    # does; they must still land in a different group, or a pending cron run
    # is replaced by the next one queued (the #11352 starvation).
    for event in ("push", "workflow_dispatch"):
        assert _group(event) == "slow-tests-refs/heads/main"
        assert _group(event) != schedule


def test_two_scheduled_runs_still_serialise_in_one_group() -> None:
    assert _group("schedule") == _group("schedule")


def test_cancel_in_progress_stays_false() -> None:
    cancel = yaml.safe_load(RAW)["concurrency"]["cancel-in-progress"]
    assert cancel is False


# --- the failure signal -----------------------------------------------------


def _signal_gates(
    workflow: dict[str, Any], event_name: str, needs: dict[str, dict[str, str]]
) -> bool:
    gate = _unwrap(workflow["jobs"][SIGNAL_JOB]["if"])
    context = {"github": {"event_name": event_name}, "needs": needs}
    return bool(_evaluate(gate, context))


def _all_success(workflow: dict[str, Any]) -> dict[str, dict[str, str]]:
    needs = workflow["jobs"][SIGNAL_JOB]["needs"]
    return {job: {"result": "success"} for job in needs}


def _set(needs: dict[str, dict[str, str]], job: str, result: str) -> None:
    needs[job]["result"] = result


def test_signal_waits_on_every_job_that_can_fail(workflow: dict[str, Any]) -> None:
    jobs = workflow["jobs"]
    signal = jobs[SIGNAL_JOB]
    # Every job except the signal itself and the pin bridge (its failure is
    # observed through the three jobs that need it -- they come out `skipped`).
    assert set(signal["needs"]) == set(jobs) - {SIGNAL_JOB, PIN_JOB}
    # A `needs.<id>` in the gate that is not a declared need is a run-time
    # error, not a silent pass.
    referenced = set(re.findall(r"needs\.([A-Za-z0-9_-]+)\.result", signal["if"]))
    assert referenced == set(signal["needs"])


def test_signal_is_silent_on_a_green_scheduled_run(workflow: dict[str, Any]) -> None:
    assert _signal_gates(workflow, "schedule", _all_success(workflow)) is False


@pytest.mark.parametrize("result", NON_SUCCESS_RESULTS)
def test_signal_fires_for_every_non_success_need_on_a_scheduled_run(
    workflow: dict[str, Any], result: str
) -> None:
    needs = _all_success(workflow)
    assert len(needs) >= 2, "guard is vacuous with fewer than two needs"
    for job in needs:
        _set(needs, job, result)
        assert _signal_gates(workflow, "schedule", needs) is True, (
            f"a scheduled run with {job}={result} would go unnoticed"
        )
        _set(needs, job, "success")


def test_failure_alone_would_have_missed_the_timeout_and_pin_cases(
    workflow: dict[str, Any],
) -> None:
    """Documents why the gate is not the curator's `failure()` shorthand.

    ``cancelled`` is how a ``timeout-minutes`` kill is recorded and
    ``skipped`` is what a failed ``kicad_pin`` leaves behind; a `failure()`
    gate is false for both, so it would reproduce the silent-red this job
    exists to end.
    """
    assert _signal_gates(workflow, "schedule", _all_success(workflow)) is False
    needs = _all_success(workflow)
    for job in needs:
        _set(needs, job, "cancelled")
    assert _signal_gates(workflow, "schedule", needs) is True
    assert "failure()" not in workflow["jobs"][SIGNAL_JOB]["if"]


@pytest.mark.parametrize("event", ["push", "workflow_dispatch"])
@pytest.mark.parametrize("result", NON_SUCCESS_RESULTS)
def test_signal_never_fires_on_other_events(
    workflow: dict[str, Any], event: str, result: str
) -> None:
    needs = _all_success(workflow)
    _set(needs, next(iter(needs)), result)
    assert _signal_gates(workflow, event, needs) is False


def test_signal_holds_least_privilege_grants_job_locally_only(workflow: dict[str, Any]) -> None:
    assert workflow["permissions"] == {"contents": "read"}
    # `actions: read` is what lets the step list the run's jobs; without it the
    # lookup 403s and `set -e` kills the signal before anything is filed.
    assert workflow["jobs"][SIGNAL_JOB]["permissions"] == {
        "actions": "read",
        "contents": "read",
        "issues": "write",
    }
    for name, job in workflow["jobs"].items():
        if name != SIGNAL_JOB:
            grants = job.get("permissions") or {}
            assert "issues" not in grants, f"{name}: issues permission outside the signal job"
            assert "actions" not in grants, f"{name}: actions permission outside the signal job"


def test_signal_step_dedups_on_an_exact_title_and_posts_a_file_body(
    workflow: dict[str, Any],
) -> None:
    step = _commands(workflow["jobs"][SIGNAL_JOB]["steps"][0]["run"])
    assert step.count('TITLE="Slow Tests scheduled run is failing"') == 1
    # `--search "... in:title"` is a fuzzy word match that could comment on an
    # unrelated issue; the lookup must be the exact REST title comparison.
    assert "gh issue list" not in step
    assert "--search" not in step
    assert "$2 == t" in step
    assert 'gh issue comment "$EXISTING" --body-file "$BODY_FILE"' in step
    assert 'gh issue create --title "$TITLE" --body-file "$BODY_FILE"' in step
    assert '--label "loom:triage"' in step
    # `--body @path` posts the literal string "@path"
    # (.loom/docs/comment-body-literal-path.md).
    assert "--body @" not in step


def test_signal_lists_only_non_success_jobs_excluding_itself(
    workflow: dict[str, Any],
) -> None:
    step = _commands(workflow["jobs"][SIGNAL_JOB]["steps"][0]["run"])
    # `null` is this job while it runs; `success` is a green job. Everything
    # else -- `failure`, `cancelled` (timeout), `skipped` -- is listed.
    assert 'select(.conclusion != null and .conclusion != "success")' in step
    assert 'if [ -z "$failed" ]' in step


@pytest.mark.skipif(shutil.which("jq") is None, reason="requires jq to exercise the Actions filter")
def test_signal_identifies_failed_steps_on_a_shared_runner(workflow):
    step = workflow["jobs"][SIGNAL_JOB]["steps"][0]["run"]
    query = re.search(r"--jq '(\[\.jobs\[\].*?)'\)", step, re.DOTALL)
    assert query is not None
    jobs = [
        {
            "name": "copper and routing",
            "conclusion": "failure",
            "steps": [
                {"name": "ratchet", "conclusion": "failure"},
                {"name": "upload", "conclusion": "success"},
                {"name": "routing", "conclusion": "failure"},
            ],
        },
        {"name": "lattice", "conclusion": "cancelled"},
        {"name": "slow", "conclusion": "success"},
        {"name": "signal", "conclusion": None},
    ]
    result = subprocess.check_output(
        ["jq", "-r", query.group(1)], input=json.dumps({"jobs": jobs}), text=True
    ).splitlines()
    assert result == [
        "- **copper and routing**: `failure` — ratchet, routing",
        "- **lattice**: `cancelled`",
    ]


# --- the signal step in an empty runner workspace ---------------------------

REPOSITORY = "2AMLogic/kicad-tools"
TRACKER_TITLE = "Slow Tests scheduled run is failing"
FAILED_JOBS = "- **Slow / Benchmark Tests**: `failure`"

#: A stand-in for ``gh`` on PATH. ``gh api`` answers the step's two reads
#: (both name the repository in the URL, so they never needed a checkout) with
#: the post-``--jq`` text. ``gh issue ...`` models the one rule under test, as
#: observed with GitHub CLI 2.103.3 (PR #11370 review): with no ``GH_REPO`` and
#: no ``-R``/``--repo`` the repository comes from the current directory's git
#: remote, and outside a git repository the command exits 1.
GH_STUB = r"""#!/usr/bin/env bash
set -euo pipefail
case "${1:-}" in
  api)
    for arg in "$@"; do
      case "$arg" in
        repos/"$STUB_EXPECT_REPO"/actions/runs/*/jobs*) printf '%s\n' "$STUB_FAILED_JOBS"; exit 0 ;;
        repos/"$STUB_EXPECT_REPO"/issues\?*) printf '%s' "$STUB_OPEN_ISSUES"; exit 0 ;;
      esac
    done
    echo "gh stub: unexpected api call: $*" >&2
    exit 64
    ;;
  issue)
    repo="${GH_REPO:-}"
    body=""
    prev=""
    for arg in "$@"; do
      case "$prev" in
        -R|--repo) repo="$arg" ;;
        --body-file) body="$arg" ;;
      esac
      case "$arg" in
        --repo=*) repo="${arg#--repo=}" ;;
      esac
      prev="$arg"
    done
    if [ -z "$repo" ]; then
      if ! git rev-parse --git-dir >/dev/null 2>&1; then
        echo "failed to run git: fatal: not a git repository (or any of the parent directories): .git" >&2
        exit 1
      fi
      repo="<from the git remote>"
    fi
    printf '%s\t%s\n' "$repo" "$*" >> "$STUB_LOG"
    cp "$body" "$STUB_LOG.body"
    ;;
  *)
    echo "gh stub: unexpected command: $*" >&2
    exit 64
    ;;
esac
"""


def _signal_step(workflow: dict[str, Any]) -> dict[str, Any]:
    steps = workflow["jobs"][SIGNAL_JOB]["steps"]
    assert len(steps) == 1, "the signal job grew a step; revisit the empty-workspace tests"
    step: dict[str, Any] = steps[0]
    return step


def _run_signal_step(
    workflow: dict[str, Any],
    tmp_path: Path,
    open_issues: str,
    *,
    drop_env: tuple[str, ...] = (),
) -> tuple[subprocess.CompletedProcess[str], list[list[str]], str]:
    """Run the signal step's script as the runner does, from an empty directory.

    Returns the completed process, the ``gh issue`` calls the stub accepted
    (``[repository, argv]`` each) and the body file the last one posted.
    """
    bash = shutil.which("bash")
    assert bash is not None, "bash is required to run the workflow step"
    step = _signal_step(workflow)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "gh"
    stub.write_text(GH_STUB)
    stub.chmod(0o755)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    log = tmp_path / "gh-issue-calls.tsv"

    context = {
        "github": {
            "token": "placeholder-token",
            "repository": REPOSITORY,
            "server_url": "https://github.com",
            "run_id": "46668488737",
            "sha": "0" * 40,
            "event": {"schedule": "0 3 * * *"},
        }
    }
    # Only what the runner provides plus the step's own `env:` -- never the
    # host environment, which may carry a GH_REPO of its own.
    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "HOME": str(tmp_path),
        # Repository discovery must not climb out of the empty workspace.
        "GIT_CEILING_DIRECTORIES": str(tmp_path),
        "GITHUB_ACTIONS": "true",
        "GITHUB_REPOSITORY": REPOSITORY,
        "GITHUB_RUN_ID": "46668488737",
        "RUNNER_TEMP": str(runner_temp),
        "STUB_EXPECT_REPO": REPOSITORY,
        "STUB_FAILED_JOBS": FAILED_JOBS,
        "STUB_OPEN_ISSUES": open_issues,
        "STUB_LOG": str(log),
    }
    env.update({name: _interpolate(str(value), context) for name, value in step["env"].items()})
    for name in drop_env:
        env.pop(name, None)

    script = tmp_path / "step.sh"
    script.write_text(step["run"])
    # The runner's default `bash` shell for a `run:` step.
    result = subprocess.run(
        [bash, "--noprofile", "--norc", "-eo", "pipefail", str(script)],
        cwd=workspace,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert list(workspace.iterdir()) == [], "the step must not need or create workspace files"
    calls = [line.split("\t", 1) for line in log.read_text().splitlines()] if log.exists() else []
    body_file = Path(f"{log}.body")
    return result, calls, body_file.read_text() if body_file.exists() else ""


#: Open issues as the step's exact-title lookup receives them (post-``--jq``).
NO_TRACKER = "11367\tSlow tests: 12 failing sections\n"
OPEN_TRACKER = NO_TRACKER + f"11999\t{TRACKER_TITLE}\n"


def test_signal_step_names_the_repository_for_gh(workflow: dict[str, Any]) -> None:
    # No checkout in this job: without GH_REPO the two `gh issue` writes have
    # no repository to act on and exit 1 after the reads already succeeded.
    assert _signal_step(workflow)["env"]["GH_REPO"] == "${{ github.repository }}"


def test_signal_creates_the_tracker_from_an_empty_workspace(
    workflow: dict[str, Any], tmp_path: Path
) -> None:
    result, calls, body = _run_signal_step(workflow, tmp_path, NO_TRACKER)
    assert result.returncode == 0, result.stderr
    assert len(calls) == 1
    repo, argv = calls[0]
    assert repo == REPOSITORY
    assert argv.startswith(f"issue create --title {TRACKER_TITLE} --body-file ")
    assert argv.endswith("--label loom:triage")
    assert FAILED_JOBS in body
    assert "<!-- slow-tests-signal run=46668488737 -->" in body


def test_signal_comments_on_the_open_tracker_from_an_empty_workspace(
    workflow: dict[str, Any], tmp_path: Path
) -> None:
    result, calls, body = _run_signal_step(workflow, tmp_path, OPEN_TRACKER)
    assert result.returncode == 0, result.stderr
    assert len(calls) == 1
    repo, argv = calls[0]
    assert repo == REPOSITORY
    assert argv.startswith("issue comment 11999 --body-file ")
    assert FAILED_JOBS in body
    assert "Updated tracking issue #11999" in result.stdout


@pytest.mark.parametrize("open_issues", [NO_TRACKER, OPEN_TRACKER], ids=["create", "comment"])
def test_without_a_named_repository_both_branches_fail_in_an_empty_workspace(
    workflow: dict[str, Any], tmp_path: Path, open_issues: str
) -> None:
    """Control: the two tests above are not vacuous.

    With ``GH_REPO`` removed (the step as first reviewed) the reads still
    succeed and the write exits 1, in both branches, filing nothing.
    """
    result, calls, _ = _run_signal_step(workflow, tmp_path, open_issues, drop_env=("GH_REPO",))
    assert result.returncode == 1
    assert "not a git repository" in result.stderr
    assert calls == []
