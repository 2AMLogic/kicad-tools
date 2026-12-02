"""The derived CI image is built from the one KiCad pin and published only from main (Issue #11383).

Stage 1 of #11377 adds ``docker/ci/Dockerfile`` (the digest-pinned
``kicad/kicad`` image with ci.yml's per-job apt packages, uv and actionlint
baked in) and ``.github/workflows/ci-image.yml``, which builds it and pushes
``ghcr.io/2amlogic/kicad-tools-ci``. Nothing consumes the image yet (stage 2
adopts it through ``kicad_pin``), so what can go wrong before then is a build
from the wrong base, a recipe that drifts from the steps it replaces, or a
publish path holding more permission than it needs. These tests pin:

* The Dockerfile's ``KICAD_IMAGE`` default equals ``ci.yml``'s
  ``env.KICAD_IMAGE`` (the single upstream pin), its ``FROM`` uses that arg
  rather than a literal, and its apt list and actionlint pins equal the ci.yml
  steps it mirrors. uv is pinned by version, never the astral.sh installer.
* The workflow's triggers: ``push`` to ``main`` and ``pull_request``, both
  path-filtered to the recipe, the workflow and the pin, plus
  ``workflow_dispatch`` -- never ``pull_request_target``.
* ``packages: write`` lives on ``publish`` alone, and *evaluating* every job's
  ``if:`` (not matching its text) shows that job is skipped on a pull request
  and on a dispatch from any branch but ``main``. ``build``, the job that does
  run on a PR, is read-only and never pushes.
* The ``meta`` step's own script, executed here against the real files,
  resolves the pin and the content tag the way the Dockerfile and docs say.

Out of scope: the installer's 504 / bad-checksum behaviour
(``tests/test_ci_actionlint_install.py``) and the upstream pin's other
consumers (``tests/test_kicad_toolchain_6962.py``).
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.test_ci_merge_group_invariants import _evaluate, _truthy, _unwrap

REPO_ROOT = Path(__file__).resolve().parent.parent
CI_YAML_PATH = REPO_ROOT / ".github" / "workflows" / "ci.yml"
IMAGE_WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "ci-image.yml"
DOCKERFILE_PATH = REPO_ROOT / "docker" / "ci" / "Dockerfile"

IMAGE = "ghcr.io/2amlogic/kicad-tools-ci"
DOCKERFILE = "docker/ci/Dockerfile"
WORKFLOW_FILE = ".github/workflows/ci-image.yml"
CI_FILE = ".github/workflows/ci.yml"
# A change to any of these must (re)build the image; nothing else should.
PATH_FILTER = {DOCKERFILE, WORKFLOW_FILE, CI_FILE}

META_JOB = "meta"
BUILD_JOB = "build"
PUBLISH_JOB = "publish"
META_STEP = "Read the KiCad pin and hash the recipe"
VERIFY_STEP = "Verify the published image by digest"
BUILD_ARGS = (
    "KICAD_IMAGE=${{ needs.meta.outputs.base }}",
    "BASE_DIGEST=${{ needs.meta.outputs.base_digest }}",
    "RECIPE_SHA256=${{ needs.meta.outputs.recipe }}",
)

APT_PACKAGES = {"ca-certificates", "curl", "git", "cmake", "build-essential", "nodejs", "jq"}
BASE_DIGEST_LABEL = "org.opencontainers.image.base.digest"
RECIPE_LABEL = "io.github.2amlogic.kicad-tools.recipe-sha256"
TOOL_PROBES = ("kicad-cli --version", "uv --version", "actionlint -version")

# Every event the triggers admit, with the `github` fields the job gates read.
EVENTS: dict[str, dict[str, str]] = {
    "pull request": {"event_name": "pull_request", "ref": "refs/pull/7/merge"},
    "push to main": {"event_name": "push", "ref": "refs/heads/main"},
    "dispatch on main": {"event_name": "workflow_dispatch", "ref": "refs/heads/main"},
    "dispatch on a branch": {"event_name": "workflow_dispatch", "ref": "refs/heads/feature/x"},
}


def _load(path: Path) -> dict[str, Any]:
    return yaml.safe_load(path.read_text())


@pytest.fixture(scope="module")
def ci() -> dict[str, Any]:
    return _load(CI_YAML_PATH)


@pytest.fixture(scope="module")
def workflow() -> dict[str, Any]:
    return _load(IMAGE_WORKFLOW_PATH)


@pytest.fixture(scope="module")
def dockerfile() -> str:
    return DOCKERFILE_PATH.read_text()


def _step(job: dict[str, Any], name: str) -> dict[str, Any]:
    return next(step for step in job["steps"] if step.get("name") == name)


def _build_step(job: dict[str, Any]) -> dict[str, Any]:
    return next(step for step in job["steps"] if "build-push-action" in step.get("uses", ""))


def _triggers(workflow: dict[str, Any]) -> dict[str, Any]:
    # PyYAML (YAML 1.1) parses the bare `on:` key as boolean True.
    return workflow[True] if True in workflow else workflow["on"]


def _collapse(text: str) -> str:
    """Join backslash-continued lines so a multi-line RUN can be read as one."""
    return re.sub(r"\\\n", " ", text)


def _arg(dockerfile: str, name: str) -> str:
    match = re.search(rf"^ARG {name}=(\S+)$", dockerfile, re.M)
    assert match, f"the Dockerfile no longer declares ARG {name}=<default>"
    return match.group(1)


def _labels(dockerfile: str) -> dict[str, str]:
    match = re.search(r"^LABEL (.+)$", _collapse(dockerfile), re.M)
    assert match, "the Dockerfile no longer sets LABELs"
    return dict(re.findall(r'([a-z0-9.-]+)="([^"]*)"', match.group(1)))


def _apt_packages(script: str) -> set[str]:
    match = re.search(
        r"apt-get install -y --no-install-recommends\s+"
        r"([a-z0-9][a-z0-9.+-]*(?:\s+[a-z0-9][a-z0-9.+-]*)*)"
        r"(?=\s*(?:&&|$))",
        _collapse(script),
        re.M,
    )
    assert match, "no `apt-get install -y --no-install-recommends ...` line in the script"
    return set(match.group(1).split())


def _running_jobs(workflow: dict[str, Any], github: dict[str, str]) -> set[str]:
    """The jobs GitHub would start for this event: each ``if:`` evaluated with
    the workflow expression evaluator, and a job whose ``needs`` did not start
    is skipped with it (no ``always()`` in this workflow)."""
    running: set[str] = set()
    for name, job in workflow["jobs"].items():
        gated = "if" in job and not _truthy(_evaluate(_unwrap(job["if"]), {"github": github}))
        needs = job.get("needs", [])
        needs = [needs] if isinstance(needs, str) else needs
        if not gated and all(dep in running for dep in needs):
            running.add(name)
    return running


def _packages_write_holders(workflow: dict[str, Any]) -> set[str]:
    return {
        name
        for name, job in workflow["jobs"].items()
        if job.get("permissions", {}).get("packages") == "write"
    }


# ---------------------------------------------------------------------------
# Dockerfile: the base
# ---------------------------------------------------------------------------


class TestDockerfileBase:
    def test_base_arg_equals_the_ci_pin(self, dockerfile: str, ci: dict[str, Any]) -> None:
        pin = ci["env"]["KICAD_IMAGE"]
        assert re.fullmatch(r"kicad/kicad@sha256:[0-9a-f]{64}", pin)
        assert _arg(dockerfile, "KICAD_IMAGE") == pin

    def test_from_uses_the_arg_rather_than_a_literal(self, dockerfile: str) -> None:
        assert re.findall(r"^FROM\s+(\S+)", dockerfile, re.M) == ["${KICAD_IMAGE}"]

    def test_base_digest_label_arg_is_the_pin_digest(
        self, dockerfile: str, ci: dict[str, Any]
    ) -> None:
        name, digest = ci["env"]["KICAD_IMAGE"].split("@", 1)
        assert name == "kicad/kicad"
        assert _arg(dockerfile, "BASE_DIGEST") == digest

    def test_labels_record_the_base_digest_and_the_recipe_hash(self, dockerfile: str) -> None:
        labels = _labels(dockerfile)
        assert labels[BASE_DIGEST_LABEL] == "${BASE_DIGEST}"
        assert labels[RECIPE_LABEL] == "${RECIPE_SHA256}"
        # No default: the publisher must supply it, and the first RUN refuses
        # a build that did not.
        assert re.search(r"^ARG RECIPE_SHA256$", dockerfile, re.M)

    def test_build_refuses_a_missing_recipe_hash_or_a_mismatched_digest(
        self, dockerfile: str
    ) -> None:
        text = _collapse(dockerfile)
        first_run = re.search(r"^RUN (.+)$", text, re.M)
        assert first_run, "the Dockerfile no longer has a RUN"
        guard = first_run.group(1)
        assert "grep -Eq '^[0-9a-f]{64}$'" in guard
        assert 'test "${KICAD_IMAGE#*@}" = "${BASE_DIGEST}"' in guard
        # It is the first RUN, so it fails before any install layer is built.
        assert "exit 1" in guard
        assert "apt-get" not in guard
        assert text.index("exit 1") < text.index("apt-get update")

    def test_ends_as_the_base_user(self, dockerfile: str) -> None:
        # kicad/kicad ends as USER kicad; a consumer that does not pass
        # --user must see the same default it sees today.
        assert re.findall(r"^USER\s+(\S+)", dockerfile, re.M) == ["root", "kicad"]


# ---------------------------------------------------------------------------
# Dockerfile: what it installs
# ---------------------------------------------------------------------------


class TestDockerfileTools:
    def test_apt_list_equals_the_ci_test_job(self, dockerfile: str, ci: dict[str, Any]) -> None:
        step = _step(ci["jobs"]["test"], "Ensure container has prerequisites")
        assert _apt_packages(dockerfile) == _apt_packages(step["run"]) == APT_PACKAGES

    def test_uv_is_pinned_by_version(self, dockerfile: str) -> None:
        copy = re.search(
            r"^COPY --from=ghcr\.io/astral-sh/uv:(\S+) /uv /uvx /usr/local/bin/$", dockerfile, re.M
        )
        assert copy, "uv must come from astral's versioned image"
        # An exact version, as a literal: not `latest`, not an ARG (the legacy
        # builder does not expand one in `COPY --from`).
        assert re.fullmatch(r"\d+\.\d+\.\d+", copy.group(1)), copy.group(1)
        assert "astral.sh/uv/install.sh" not in dockerfile

    def test_actionlint_pin_equals_the_ci_step(self, dockerfile: str, ci: dict[str, Any]) -> None:
        step = _step(ci["jobs"]["test"], "Install pinned actionlint")
        assert _arg(dockerfile, "ACTIONLINT_VERSION") == step["env"]["ACTIONLINT_VERSION"]
        assert _arg(dockerfile, "ACTIONLINT_SHA256") == step["env"]["ACTIONLINT_SHA256"]

    def test_actionlint_install_keeps_retry_and_the_checksum_gate(self, dockerfile: str) -> None:
        text = _collapse(dockerfile)
        assert "RUN set -eu;" in text
        curl = text.index("curl -fsSL --retry 3 -o")
        check = text.index('"${ACTIONLINT_SHA256}  $dir/$tarball" | sha256sum -c -')
        install = text.index("install -m 0755")
        assert curl < check < install

    def test_build_fails_unless_every_tool_runs(self, dockerfile: str) -> None:
        assert re.search(
            r"RUN kicad-cli --version\s+&&\s+uv --version\s+&&\s+actionlint -version",
            _collapse(dockerfile),
        )


# ---------------------------------------------------------------------------
# Workflow: triggers and default permissions
# ---------------------------------------------------------------------------


class TestWorkflowTriggers:
    def test_triggers_are_exactly_push_pull_request_and_dispatch(self, workflow: dict) -> None:
        # pull_request_target is deliberately absent: it would hand a fork PR
        # write permission and secrets.
        assert set(_triggers(workflow)) == {"push", "pull_request", "workflow_dispatch"}

    def test_push_is_main_only(self, workflow: dict) -> None:
        push = _triggers(workflow)["push"]
        assert push["branches"] == ["main"]
        assert set(push["paths"]) == PATH_FILTER

    def test_pull_request_validates_the_same_paths(self, workflow: dict) -> None:
        pull_request = _triggers(workflow)["pull_request"]
        assert pull_request["branches"] == ["main"]
        assert set(pull_request["paths"]) == PATH_FILTER

    def test_default_permissions_are_read_only(self, workflow: dict) -> None:
        assert workflow["permissions"] == {"contents": "read"}


# ---------------------------------------------------------------------------
# Workflow: who publishes, and with what permission
# ---------------------------------------------------------------------------


class TestPublishPermissions:
    def test_only_publish_holds_packages_write(self, workflow: dict) -> None:
        assert _packages_write_holders(workflow) == {PUBLISH_JOB}

    def test_publish_gate_names_both_its_conditions(self, workflow: dict) -> None:
        gate = _unwrap(workflow["jobs"][PUBLISH_JOB]["if"])
        assert "github.event_name != 'pull_request'" in gate
        assert "github.ref == 'refs/heads/main'" in gate

    @pytest.mark.parametrize(
        "event, expected",
        [
            ("pull request", {META_JOB, BUILD_JOB}),
            ("push to main", {META_JOB, PUBLISH_JOB}),
            ("dispatch on main", {META_JOB, PUBLISH_JOB}),
            ("dispatch on a branch", {META_JOB}),
        ],
    )
    def test_which_jobs_start_on_each_event(
        self, workflow: dict, event: str, expected: set[str]
    ) -> None:
        assert _running_jobs(workflow, EVENTS[event]) == expected

    def test_no_job_holding_packages_write_starts_on_a_pull_request(self, workflow: dict) -> None:
        running = _running_jobs(workflow, EVENTS["pull request"])
        assert running & _packages_write_holders(workflow) == set()


# ---------------------------------------------------------------------------
# Workflow: build-only versus publish
# ---------------------------------------------------------------------------


class TestBuildVersusPublish:
    def test_build_job_is_read_only_and_never_pushes(self, workflow: dict) -> None:
        job = workflow["jobs"][BUILD_JOB]
        assert job["permissions"] == {"contents": "read"}
        assert _build_step(job)["with"]["push"] is False
        assert not any("login-action" in step.get("uses", "") for step in job["steps"])

    def test_publish_job_pushes_after_login(self, workflow: dict) -> None:
        job = workflow["jobs"][PUBLISH_JOB]
        assert _build_step(job)["with"]["push"] is True
        steps = job["steps"]
        login = next(i for i, step in enumerate(steps) if "login-action" in step.get("uses", ""))
        assert login < steps.index(_build_step(job))

    @pytest.mark.parametrize("job_name", [BUILD_JOB, PUBLISH_JOB])
    def test_both_builds_pass_the_pin_and_the_recipe_hash(
        self, workflow: dict, job_name: str
    ) -> None:
        build = _build_step(workflow["jobs"][job_name])["with"]
        assert build["context"] == "docker/ci"
        assert set(build["build-args"].splitlines()) == set(BUILD_ARGS)
        assert build["tags"] == "${{ env.IMAGE }}:${{ needs.meta.outputs.tag }}"

    def test_tag_is_content_addressed_and_the_pin_is_never_duplicated(self, workflow: dict) -> None:
        assert workflow["env"]["IMAGE"] == IMAGE
        # The workflow carries no digest of its own: ci.yml's pin is the one.
        assert not re.search(r"[0-9a-f]{64}", IMAGE_WORKFLOW_PATH.read_text())
        meta = _step(workflow["jobs"][META_JOB], META_STEP)["run"]
        assert CI_FILE in meta and DOCKERFILE in meta
        # <first 12 hex of the base digest>-<first 12 hex of sha256(Dockerfile)>.
        assert "tag=${hex:0:12}-${recipe:0:12}" in meta
        assert 'hex="${digest#sha256:}"' in meta
        assert "sha256sum docker/ci/Dockerfile" in meta

    def test_verify_step_records_tool_versions_and_checks_the_labels(self, workflow: dict) -> None:
        run = _step(workflow["jobs"][PUBLISH_JOB], VERIFY_STEP)["run"]
        for probe in TOOL_PROBES:
            assert f'docker run --rm "$pinned" {probe}' in run
        assert BASE_DIGEST_LABEL in run and RECIPE_LABEL in run
        assert "GITHUB_STEP_SUMMARY" in run


# ---------------------------------------------------------------------------
# The meta step's script, executed
# ---------------------------------------------------------------------------

_META_TOOLS = ("bash", "grep", "sed", "sha256sum", "cut")


def _meta_outputs(run: str, output_file: Path) -> dict[str, str]:
    """Run the ``meta`` step's own ``run`` block against the real files."""
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", run],
        cwd=REPO_ROOT,
        env={**os.environ, "GITHUB_OUTPUT": str(output_file)},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return dict(line.split("=", 1) for line in output_file.read_text().splitlines())


@pytest.mark.skipif(
    any(shutil.which(tool) is None for tool in _META_TOOLS),
    reason="the meta step needs bash, grep, sed, sha256sum and cut",
)
def test_meta_step_resolves_the_pin_and_the_content_tag(
    workflow: dict, dockerfile: str, ci: dict[str, Any], tmp_path: Path
) -> None:
    run = _step(workflow["jobs"][META_JOB], META_STEP)["run"]
    outputs = _meta_outputs(run, tmp_path / "outputs.txt")
    base = ci["env"]["KICAD_IMAGE"]
    digest = base.split("@", 1)[1]
    recipe = hashlib.sha256(dockerfile.encode()).hexdigest()
    assert outputs == {
        "base": base,
        "base_digest": digest,
        "recipe": recipe,
        "tag": f"{digest.removeprefix('sha256:')[:12]}-{recipe[:12]}",
    }
