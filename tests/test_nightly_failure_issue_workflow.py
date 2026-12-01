"""Workflow-YAML tests for the nightly failure-issue jobs (issue #11359).

Two scheduled gates went red with no tracked owner: Board 05's unattended
route failed 26 straight nights (2026-11-03..11-28) and the bundle drift gate
failed every run it had, and neither filed anything -- a scheduled run that
fails only turns a badge nobody reads red. Each kept nightly now carries an
``if: failure()`` job that opens or updates ONE deduped tracking issue, the
open-or-comment recipe ``ecosystem-drift.yml`` already uses.

These tests pin that contract against the committed YAML and execute the real
step script against a fake ``gh``, so a silent regression -- the job dropped,
the write scope widened to the workflow, the dedupe search widened past open
issues, a ``--body @path`` literal -- fails CI instead of a nightly.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"
NOTIFIER = "file-failure-issue"

# (workflow file, the gate job the notifier waits on, the fixed issue title)
NIGHTLIES = [
    (
        "nightly-board-05-unattended.yml",
        "unattended-route",
        "Nightly Board 05 unattended route failed",
    ),
    (
        "nightly-bundle-drift.yml",
        "bundle-drift",
        "Nightly bundle drift gate failed",
    ),
]

# Records every invocation, answers `issue list` with $EXISTING, and echoes
# the body file for `comment`/`create` so the test can read what would post.
FAKE_GH = """#!/usr/bin/env bash
set -euo pipefail
printf '%s\\n' "$*" >> "$CALLS"
case "$1 $2" in
  "issue list") printf '%s' "$EXISTING" ;;
  "issue comment"|"issue create")
    while [ $# -gt 0 ]; do
      if [ "$1" = "--body-file" ]; then cat "$2"; break; fi
      shift
    done ;;
esac
"""


def _workflow(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text())


def _notifier(name: str) -> dict:
    jobs = _workflow(name)["jobs"]
    failing = [job_id for job_id, job in jobs.items() if job.get("if") == "failure()"]
    assert failing == [NOTIFIER], f"{name}: expected exactly one if: failure() job, got {failing}"
    return jobs[NOTIFIER]


def _step(job: dict) -> dict:
    (step,) = [step for step in job["steps"] if "run" in step]
    return step


def _run_script(job: dict) -> str:
    return _step(job)["run"]


def _expand(script: str) -> str:
    # Actions expands ${{ }} before the shell sees the script.
    return re.sub(r"\$\{\{[^}]*\}\}", "expanded", script)


def _run_notifier(job: dict, *, existing: str, tmp_path: Path) -> tuple[list[str], str]:
    fake = tmp_path / "gh"
    fake.write_text(FAKE_GH)
    fake.chmod(0o755)
    calls = tmp_path / "calls.txt"
    env = {
        **os.environ,
        "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
        "CALLS": str(calls),
        "EXISTING": existing,
        "RUNNER_TEMP": str(tmp_path),
        "GH_TOKEN": "test-token",
        # The runner's default env vars, as Actions sets them.
        "GITHUB_SERVER_URL": "https://github.test",
        "GITHUB_REPOSITORY": "2AMLogic/kicad-tools",
        "GITHUB_RUN_ID": "4242",
        "GITHUB_SHA": "deadbeef",
    }
    proc = subprocess.run(
        ["bash", "-c", _expand(_run_script(job))],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return calls.read_text().splitlines(), proc.stdout


@pytest.mark.parametrize(("name", "gate_job", "title"), NIGHTLIES)
def test_issues_write_is_scoped_to_the_notifier_job(name: str, gate_job: str, title: str) -> None:
    workflow = _workflow(name)
    notifier = _notifier(name)
    # Least privilege: the gate jobs never gain an issues scope, and the
    # write grant lives on the one job that files.
    assert workflow["permissions"] == {"contents": "read"}
    assert notifier["permissions"] == {"issues": "write"}
    for job_id, job in workflow["jobs"].items():
        if job_id != NOTIFIER:
            assert "issues" not in (job.get("permissions") or {}), job_id


@pytest.mark.parametrize(("name", "gate_job", "title"), NIGHTLIES)
def test_notifier_waits_on_the_gate_and_only_runs_on_failure(
    name: str, gate_job: str, title: str
) -> None:
    notifier = _notifier(name)
    # Without `needs` the job would be scheduled at workflow start, when
    # nothing has failed yet, and failure() would skip it every time.
    assert notifier["needs"] == [gate_job]
    # It holds only `issues: write`, so it must not check out the repo
    # (that would need `contents: read` back).
    assert not any("checkout" in step.get("uses", "") for step in notifier["steps"])
    # `gh` still needs the repo's *identity*: with no checkout there is no git
    # remote to infer it from, so it must be supplied explicitly.
    assert _step(notifier)["env"]["GH_REPO"] == "${{ github.repository }}"


@pytest.mark.parametrize(("name", "gate_job", "title"), NIGHTLIES)
def test_issue_title_is_a_fixed_literal(name: str, gate_job: str, title: str) -> None:
    run = _run_script(_notifier(name))
    match = re.search(r'^TITLE="([^"]*)"$', run, re.MULTILINE)
    # Interpolating run data into the title would defeat the dedupe search.
    assert match is not None and match.group(1) == title
    assert "${{" not in match.group(1)


@pytest.mark.parametrize(("name", "gate_job", "title"), NIGHTLIES)
def test_an_open_same_titled_issue_is_commented_on_not_duplicated(
    name: str, gate_job: str, title: str, tmp_path: Path
) -> None:
    job = _notifier(name)
    assert _step(job)["env"]["GH_TOKEN"] == "${{ github.token }}"
    calls, body = _run_notifier(job, existing="1234", tmp_path=tmp_path)

    listing, commenting = calls
    assert listing.startswith("issue list ")
    assert commenting.startswith("issue comment 1234 --body-file")
    assert "actions/runs/4242" in body and name in body


@pytest.mark.parametrize(("name", "gate_job", "title"), NIGHTLIES)
def test_no_open_issue_files_a_fresh_one(
    name: str, gate_job: str, title: str, tmp_path: Path
) -> None:
    job = _notifier(name)
    calls, body = _run_notifier(job, existing="", tmp_path=tmp_path)

    listing, creating = calls
    assert listing.startswith("issue list ")
    assert creating.startswith(f"issue create --title {title} --body-file")
    assert "--label loom:triage" in creating
    assert "actions/runs/4242" in body and name in body


@pytest.mark.parametrize(("name", "gate_job", "title"), NIGHTLIES)
def test_search_covers_open_issues_only_so_a_closed_one_does_not_suppress_a_filing(
    name: str, gate_job: str, title: str, tmp_path: Path
) -> None:
    # A same-titled CLOSED issue is invisible to the search: the fake `gh`
    # answers the listing with nothing, exactly as GitHub would, and a new
    # issue is filed rather than a comment landing on the resolved one.
    for existing in ("", "1234"):
        calls, _ = _run_notifier(_notifier(name), existing=existing, tmp_path=tmp_path)
        listing = calls[0]
        assert "--state open" in listing and f"--search {title} in:title" in listing
        assert "--state all" not in listing and "--state closed" not in listing
        # `--body @path` posts the literal string "@path" (comment-body-literal-path).
        for call in calls:
            assert "--body @" not in call
