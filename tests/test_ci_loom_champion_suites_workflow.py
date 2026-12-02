"""Structural tests for the CI job that runs the pinned Champion suites (issue #11386).

``.loom/resync-ignore`` pins two repo-owned regression suites that guard a
local divergence upstream Loom does not ship:

* ``.loom/scripts/tests/test-champion-epic-children-title-prefix.sh`` (#5791),
  which pins ``.claude/commands/loom/champion-common.md``;
* ``.loom/scripts/tests/test-champion-epic-phase-progress-title-prefix.sh``
  (#5837), which pins ``.claude/commands/loom/champion-epic.md``.

Nothing ran them. ``ci.yml``'s ``code`` and ``shared`` path filters both
exclude ``.loom/**`` and ``.claude/**``, and neither suite has an upstream
counterpart in ``ci-wired.txt``, so a regression in a pinned prompt or in
either suite reached ``main`` green (both were green at head ``d80b7acd`` only
because a Judge ran them by hand).

What is pinned here:

* A ``some``-quantifier ``dorny/paths-filter`` step in the ``changes`` job
  (any listed path triggers) lists exactly the two suites, the two prompts
  they pin and this workflow, and its output folds in the step's own
  ``outcome == 'failure'`` (#9245 fail-open: a transient paths-filter 5xx means
  "assume changed", never "nothing changed").
* A ``loom-champion-suites`` job consumes that output through the same
  ``!cancelled()`` / ``!= 'pull_request'`` gate shape as ``site``, so a merge
  group and every main verification run exercise it too, and it runs exactly
  the two suites.
* The ``code`` filter is unchanged: it still excludes ``.claude/**`` and
  ``.loom/**``, so the other Loom suites stay out of the full suite.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
CI_WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "ci.yml"
WORKFLOW: dict[str, Any] = yaml.safe_load(CI_WORKFLOW_PATH.read_text())

CHANGES_JOB = WORKFLOW["jobs"]["changes"]
FILTER_STEP_ID = "loom_champion"
OUTPUT_NAME = "loom_champion"
JOB_ID = "loom-champion-suites"
WARN_STEP_NAME = "Warn on failed path filter"

CHILDREN_SUITE = ".loom/scripts/tests/test-champion-epic-children-title-prefix.sh"
PHASE_PROGRESS_SUITE = ".loom/scripts/tests/test-champion-epic-phase-progress-title-prefix.sh"
CHILDREN_PROMPT = ".claude/commands/loom/champion-common.md"
PHASE_PROGRESS_PROMPT = ".claude/commands/loom/champion-epic.md"

EXPECTED_FILTER_PATHS = {
    CHILDREN_SUITE,
    PHASE_PROGRESS_SUITE,
    CHILDREN_PROMPT,
    PHASE_PROGRESS_PROMPT,
    ".github/workflows/ci.yml",
}


def _filter_steps() -> list[dict[str, Any]]:
    return [
        step
        for step in CHANGES_JOB.get("steps") or []
        if str(step.get("uses") or "").startswith("dorny/paths-filter")
    ]


def _filter_step(step_id: str) -> dict[str, Any]:
    matches = [step for step in _filter_steps() if step.get("id") == step_id]
    assert matches, f"jobs.changes has no dorny/paths-filter step with id {step_id!r}"
    return matches[0]


def _step_filters(step: dict[str, Any]) -> dict[str, Any]:
    filters = yaml.safe_load(step["with"]["filters"])
    assert isinstance(filters, dict)
    return filters


def _job_needs(job: dict[str, Any]) -> list[str]:
    needs = job.get("needs") or []
    return [needs] if isinstance(needs, str) else list(needs)


def test_filter_step_lists_exactly_the_suites_their_prompts_and_the_workflow() -> None:
    step = _filter_step(FILTER_STEP_ID)
    assert step.get("continue-on-error") is True, "#9245: a failed filter must read as changed"
    quantifier = step["with"].get("predicate-quantifier", "some")
    assert quantifier == "some", "any listed path must trigger the job, not all of them"
    patterns = _step_filters(step)[OUTPUT_NAME]
    assert set(patterns) == EXPECTED_FILTER_PATHS


def test_filter_paths_exist_in_the_repo() -> None:
    patterns = _step_filters(_filter_step(FILTER_STEP_ID))[OUTPUT_NAME]
    missing = [p for p in patterns if not (REPO_ROOT / p).is_file()]
    assert not missing, f"the filter lists paths that do not exist (renamed?): {missing}"


def test_output_folds_in_the_step_failure_so_a_transient_5xx_means_changed() -> None:
    expr = str(CHANGES_JOB["outputs"][OUTPUT_NAME])
    assert f"steps.{FILTER_STEP_ID}.outcome == 'failure'" in expr
    assert f"steps.{FILTER_STEP_ID}.outputs.{OUTPUT_NAME} == 'true'" in expr
    warn = next(s for s in CHANGES_JOB["steps"] if s.get("name") == WARN_STEP_NAME)
    assert f"steps.{FILTER_STEP_ID}.outcome == 'failure'" in str(warn["if"])


def test_job_gate_runs_on_main_verification_runs_and_when_the_filter_matches() -> None:
    job = WORKFLOW["jobs"][JOB_ID]
    assert "changes" in _job_needs(job), "the job must consume the changes output"
    gate = str(job["if"])
    assert "!cancelled()" in gate
    assert "github.event_name != 'pull_request'" in gate
    assert f"needs.changes.outputs.{OUTPUT_NAME} == 'true'" in gate
    assert "needs.changes.result == 'failure'" in gate


def test_job_runs_exactly_the_two_suites() -> None:
    job = WORKFLOW["jobs"][JOB_ID]
    runs = [step["run"] for step in job["steps"] if "run" in step]
    assert runs == [f"bash {CHILDREN_SUITE}", f"bash {PHASE_PROGRESS_SUITE}"]
    assert job["runs-on"] == "ubuntu-latest"
    assert job["timeout-minutes"] <= 10


def test_code_filter_still_excludes_loom_and_claude_paths() -> None:
    code = _step_filters(_filter_step("filter"))["code"]
    assert "!.claude/**" in code
    assert "!.loom/**" in code
