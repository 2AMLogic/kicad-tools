"""Structural tests for the step-level bound on the native zone step (Issue #11333).

On PR #11323 (run 46640752706, ``Test (bulk 1/2)``, job id 142619014513)
the ``Run native zone acceptance`` step consumed 47.7 min against a 3.87 min
baseline and the job then ended ``failure`` with **no step reporting a
failure**: the step has ``completed_at: null``, the job log blob was never
uploaded (HTTP 404 ``BlobNotFound``), no shard-1 junit exists, and shard 1's
``Run tests`` never started. Because no step failed, ``Retain native zone
diagnostics`` (``if: failure() && matrix.shard == 1``) never ran either, so
the evidence that would explain the hang was lost.

These tests pin the load-bearing structure of the bound:

* The zone step carries a step-level ``timeout-minutes`` well above the
  observed baseline (so a slow-but-healthy run is not killed) and well below
  the job's own ``timeout-minutes`` (so the step bound fires before the job
  is lost). A step-level timeout kills the step's process and fails the job,
  which is what lets the next point hold.
* ``Retain native zone diagnostics`` still follows the zone step, is gated on
  ``failure()`` for shard 1, and uploads the directory the zone step tees its
  ``pytest.log`` into -- so the next occurrence leaves a log.
* The bound is scoped to the zone step: the job-level limit is unchanged.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
CI_WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "ci.yml"

JOB_ID = "test"
ZONE_STEP_NAME = "Run native zone acceptance"
RETAIN_STEP_NAME = "Retain native zone diagnostics"

# Measured on main, run 46578004390 (bulk 1/2): the zone step's healthy wall
# time. The bound must stay well above this so normal variance is not killed.
ZONE_STEP_BASELINE_MINUTES = 3.87
# Measured on PR #11323, run 46640752706 (bulk 1/2): how long the step ran
# before the job was lost with no failed step, log or artifact.
ZONE_STEP_WEDGE_MINUTES = 47.7


@pytest.fixture(scope="module")
def workflow() -> dict:
    assert CI_WORKFLOW_PATH.is_file(), f".github/workflows/ci.yml not found at {CI_WORKFLOW_PATH}"
    with CI_WORKFLOW_PATH.open() as f:
        return yaml.safe_load(f)


@pytest.fixture(scope="module")
def workflow_text() -> str:
    return CI_WORKFLOW_PATH.read_text()


def _steps(workflow: dict, job_id: str) -> list[dict]:
    job = workflow["jobs"][job_id]
    return [s for s in job["steps"] if isinstance(s, dict)]


def _step_by_name(steps: list[dict], name: str) -> dict | None:
    return next((s for s in steps if s.get("name") == name), None)


class TestZoneStepIsBounded:
    def test_test_job_and_zone_step_are_present(self, workflow: dict) -> None:
        assert JOB_ID in workflow["jobs"], f"expected job {JOB_ID!r} in ci.yml"
        steps = _steps(workflow, JOB_ID)
        assert _step_by_name(steps, ZONE_STEP_NAME) is not None, (
            f"expected a step named {ZONE_STEP_NAME!r} in job {JOB_ID!r}"
        )

    def test_zone_step_carries_a_step_level_timeout(self, workflow: dict) -> None:
        steps = _steps(workflow, JOB_ID)
        zone = _step_by_name(steps, ZONE_STEP_NAME)
        assert zone is not None
        assert "timeout-minutes" in zone, (
            f"{ZONE_STEP_NAME!r} must carry a step-level `timeout-minutes`: "
            f"without one it wedged for {ZONE_STEP_WEDGE_MINUTES} min and the job "
            "was lost with no failed step, no log and no artifact (Issue #11333)."
        )
        assert isinstance(zone["timeout-minutes"], int), (
            f"{ZONE_STEP_NAME!r}: `timeout-minutes` must be an integer, got "
            f"{zone['timeout-minutes']!r}"
        )

    def test_zone_step_timeout_is_well_above_baseline(self, workflow: dict) -> None:
        steps = _steps(workflow, JOB_ID)
        zone = _step_by_name(steps, ZONE_STEP_NAME)
        assert zone is not None
        bound = zone["timeout-minutes"]
        assert bound >= 3 * ZONE_STEP_BASELINE_MINUTES, (
            f"{ZONE_STEP_NAME!r}: `timeout-minutes: {bound}` is too close to the "
            f"{ZONE_STEP_BASELINE_MINUTES} min baseline; a healthy-but-slow run "
            "would be killed."
        )

    def test_zone_step_timeout_is_well_below_the_job_limit(self, workflow: dict) -> None:
        job = workflow["jobs"][JOB_ID]
        job_limit = job["timeout-minutes"]
        steps = _steps(workflow, JOB_ID)
        zone = _step_by_name(steps, ZONE_STEP_NAME)
        assert zone is not None
        bound = zone["timeout-minutes"]
        assert bound < job_limit, (
            f"{ZONE_STEP_NAME!r}: step bound {bound} min must be below the job's "
            f"{job_limit} min so the step fails (and retention runs) before the "
            "job is cancelled outright."
        )
        assert bound <= job_limit // 4, (
            f"{ZONE_STEP_NAME!r}: step bound {bound} min is not well below the "
            f"job's {job_limit} min limit (Issue #11333 asked for about 15 min)."
        )

    def test_zone_step_comment_names_the_issue_and_observation(self, workflow_text: str) -> None:
        """The comment is the breadcrumb for whoever tunes this bound next: it
        must name the issue and the observed 47.7 min wedge, and sit inside the
        zone step's own block (not a neighbouring step's)."""
        start = workflow_text.index(f"- name: {ZONE_STEP_NAME}\n")
        end = workflow_text.index("- name: ", start + 1)
        block = workflow_text[start:end]
        assert "Issue #11333" in block, (
            f"{ZONE_STEP_NAME!r} must carry a comment naming Issue #11333"
        )
        assert f"{ZONE_STEP_WEDGE_MINUTES} min" in block, (
            f"{ZONE_STEP_NAME!r}: the comment must record the "
            f"{ZONE_STEP_WEDGE_MINUTES} min observation"
        )


class TestDiagnosticsRetentionStillRuns:
    def test_retention_step_exists_and_follows_the_zone_step(self, workflow: dict) -> None:
        steps = _steps(workflow, JOB_ID)
        names = [s.get("name") for s in steps]
        assert ZONE_STEP_NAME in names, f"missing step {ZONE_STEP_NAME!r}"
        assert RETAIN_STEP_NAME in names, f"missing step {RETAIN_STEP_NAME!r}"
        assert names.index(RETAIN_STEP_NAME) > names.index(ZONE_STEP_NAME), (
            f"{RETAIN_STEP_NAME!r} must come after {ZONE_STEP_NAME!r} so it can "
            "observe the zone step's failure."
        )

    def test_retention_step_is_gated_on_failure_for_shard_1(self, workflow: dict) -> None:
        """A step killed by its ``timeout-minutes`` fails the job, so
        ``if: failure()`` is the right gate: the retention step runs on the
        timeout and never runs on a green job."""
        steps = _steps(workflow, JOB_ID)
        retain = _step_by_name(steps, RETAIN_STEP_NAME)
        assert retain is not None
        assert retain.get("if") == "${{ failure() && matrix.shard == 1 }}", (
            f"{RETAIN_STEP_NAME!r} must stay gated on `failure() && matrix.shard == 1`"
        )

    def test_retention_step_uploads_the_zone_step_log_directory(self, workflow: dict) -> None:
        """The zone step tees pytest output into ``$RUNNER_TEMP/zone-native/``,
        so a partial log survives a mid-step kill only if the retention step
        uploads that same directory."""
        steps = _steps(workflow, JOB_ID)
        zone = _step_by_name(steps, ZONE_STEP_NAME)
        retain = _step_by_name(steps, RETAIN_STEP_NAME)
        assert zone is not None and retain is not None
        assert "$RUNNER_TEMP/zone-native/pytest.log" in zone["run"]
        assert str(retain.get("uses", "")).startswith("actions/upload-artifact")
        assert retain["with"]["path"] == "${{ runner.temp }}/zone-native/"
