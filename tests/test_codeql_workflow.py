"""Workflow-shape tests pinning ``codeql.yml`` (Issue #11357).

CodeQL ran through GitHub's *default setup*, which scans every push to
``main`` (303 runs in 2.67 days, about 12 runner-minutes each) and can be
neither path-filtered nor scheduled. ``.github/workflows/codeql.yml`` replaces
it with an advanced-setup workflow that keeps the pull-request scans and scans
``main`` once a day instead. Nothing in-repo pins that, so a later edit could
quietly restore the cost (a ``push`` trigger), drift a check name, or add a
build. What is pinned here:

* No ``push`` trigger; ``pull_request`` on ``main``, one daily ``schedule``
  and ``workflow_dispatch``.
* The job name template plus the language matrix reproduce exactly the four
  check names default setup published (``Analyze (python)`` ...). A
  required-check or ruleset name, if one exists, must not drift.
* Every language analyses with ``build-mode: none``, as default setup did.
  The action's default for a compiled language is ``autobuild``.
* The SARIF upload needs ``security-events: write`` and the job is skipped on
  fork pull requests, whose ``GITHUB_TOKEN`` is read-only and would fail the
  upload on every fork PR.
* A ``main`` run is never cancelled in progress (ci-principles rule 2).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

WORKFLOW_PATH = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "codeql.yml"

# The `Analyze (*)` check runs default setup published on `main` and on PRs.
DEFAULT_SETUP_LANGUAGES = frozenset({"python", "javascript-typescript", "c-cpp", "actions"})


def _workflow() -> dict[str, Any]:
    return yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))


def _trigger_block() -> dict[str, Any]:
    # PyYAML (YAML 1.1) parses the bare `on:` key as boolean True.
    workflow = _workflow()
    return workflow[True] if True in workflow else workflow["on"]


def _analyze_job() -> dict[str, Any]:
    return _workflow()["jobs"]["analyze"]


def _matrix_include() -> list[dict[str, Any]]:
    return _analyze_job()["strategy"]["matrix"]["include"]


class TestTriggers:
    def test_no_push_trigger(self) -> None:
        # The main-push scans are the runner-minutes this issue removes.
        assert "push" not in _trigger_block()

    def test_pull_request_scans_target_main(self) -> None:
        assert _trigger_block()["pull_request"] == {"branches": ["main"]}

    def test_main_is_scanned_on_one_daily_schedule(self) -> None:
        schedule = _trigger_block()["schedule"]
        assert len(schedule) == 1
        minute, hour, day_of_month, month, weekday = schedule[0]["cron"].split()
        # Daily: the day-of-month and weekday fields carry no qualifier.
        assert (day_of_month, month, weekday) == ("*", "*", "*")
        assert minute.isdigit() and hour.isdigit()

    def test_daily_scan_is_off_the_top_of_the_hour(self) -> None:
        minute = int(_trigger_block()["schedule"][0]["cron"].split()[0])
        assert minute != 0

    def test_workflow_dispatch(self) -> None:
        assert "workflow_dispatch" in _trigger_block()


class TestCheckNames:
    def test_job_name_template_matches_default_setup(self) -> None:
        assert _analyze_job()["name"] == "Analyze (${{ matrix.language }})"

    def test_matrix_languages_match_default_setup(self) -> None:
        assert {entry["language"] for entry in _matrix_include()} == DEFAULT_SETUP_LANGUAGES

    def test_one_language_does_not_cancel_the_others(self) -> None:
        assert _analyze_job()["strategy"]["fail-fast"] is False


class TestNothingIsBuilt:
    def test_every_language_uses_build_mode_none(self) -> None:
        assert {entry["build-mode"] for entry in _matrix_include()} == {"none"}

    def test_no_autobuild_step(self) -> None:
        uses = [step.get("uses", "") for step in _analyze_job()["steps"]]
        assert not any("codeql-action/autobuild" in action for action in uses)


class TestUpload:
    def test_analyze_job_may_write_security_events(self) -> None:
        assert _analyze_job()["permissions"]["security-events"] == "write"

    def test_workflow_default_is_read_only(self) -> None:
        assert _workflow()["permissions"] == {"contents": "read"}

    def test_analyze_step_uses_one_stable_category_per_language(self) -> None:
        analyze_steps = [
            step
            for step in _analyze_job()["steps"]
            if step.get("uses", "").startswith("github/codeql-action/analyze@")
        ]
        assert len(analyze_steps) == 1
        # Code scanning matches analyses by category; a per-language value that
        # never changes keeps alert identity stable across the switch.
        assert analyze_steps[0]["with"]["category"] == "/language:${{ matrix.language }}"

    def test_fork_pull_requests_are_skipped_and_scheduled_runs_are_not(self) -> None:
        # Scheduled and dispatched runs have no `pull_request` object; the
        # first disjunct admits them, and `== false` (not `!= true`) keeps a
        # missing `fork` property from reading as a fork if it is dropped.
        assert _analyze_job()["if"] == (
            "github.event_name != 'pull_request' "
            "|| github.event.pull_request.head.repo.fork == false"
        )


class TestConcurrency:
    def test_main_run_is_never_cancelled_in_progress(self) -> None:
        concurrency = _workflow()["concurrency"]
        assert concurrency["cancel-in-progress"] == "${{ github.ref != 'refs/heads/main' }}"

    def test_group_is_prefixed_with_the_workflow_name(self) -> None:
        # Concurrency groups are repo-wide; a bare `github.ref` group would be
        # shared with every other workflow keyed the same way.
        assert _workflow()["concurrency"]["group"] == "codeql-${{ github.ref }}"
