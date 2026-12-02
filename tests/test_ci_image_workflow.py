"""The derived CI image is built from the KiCad pin and adopted through the bridge.

Stage 1 of #11377 adds ``docker/ci/Dockerfile`` (the digest-pinned
``kicad/kicad`` image with ci.yml's per-job apt packages, uv and actionlint
baked in) and ``.github/workflows/ci-image.yml``, which builds it and pushes
``ghcr.io/2amlogic/kicad-tools-ci``. Stage 2 (Issue #11384) adopts it: ci.yml
grows a second workflow env, ``KICAD_CI_IMAGE``, the ``kicad_pin`` bridge
publishes that into the ``needs`` context the 13 container jobs run on, and
the per-job installs disappear. So what can go wrong is a build from the
wrong base, a recipe that drifts from the steps it replaced, a publish path
holding more permission than it needs, a bridge that republishes the wrong
image, or a derived image that is not built from the pin. These tests pin:

* The Dockerfile's ``KICAD_IMAGE`` default equals ``ci.yml``'s
  ``env.KICAD_IMAGE`` (the single upstream pin), its ``FROM`` uses that arg
  rather than a literal, and it is the one place the apt list and the
  actionlint pins live: no container job installs them any more. uv is pinned
  by version, never the astral.sh installer.
* ``KICAD_CI_IMAGE`` is a digest reference that appears once; ``KICAD_IMAGE``
  is still the single ``kicad/kicad`` literal; the bridge's ``pin`` step
  writes ``image=${KICAD_CI_IMAGE}``; every container job consumes the bridge
  output and declares no ``credentials`` (the package is public, so a fork PR
  pulls it with no secret).
* The bridge's base-digest check is ordered after the hourly ``skip`` check
  and *evaluating* its ``if:`` shows it runs for every skip value but
  ``'true'``. Its script, executed here against a loopback registry, passes a
  matching base digest and fails closed on a mismatch, a missing label, an
  HTTP error and a body that does not hash to its digest -- while the recipe
  label is only ever logged.
* The workflow's triggers: ``push`` to ``main`` and ``pull_request``, both
  path-filtered to the recipe, the workflow and the pin, plus
  ``workflow_dispatch`` -- never ``pull_request_target``.
* Only ``publish`` holds ``packages: write``. Its predicate admits a push to
  ``main`` or a manual dispatch on a branch. Pull requests get a read-only
  build. The publisher verifies new and existing images and reports the
  selected ref, commit and digest for the bump PR.
* The ``meta`` step's own script, executed here against the real files,
  resolves the pin and the content tag the way the Dockerfile and docs say.

Out of scope: the installer's 504 / bad-checksum behaviour
(``tests/test_ci_actionlint_install.py``) and the upstream pin's other
consumers (``tests/test_kicad_toolchain_6962.py``).
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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

# Stage 2 (Issue #11384): how ci.yml adopts the image.
UPSTREAM_PIN = r"kicad/kicad@sha256:[0-9a-f]{64}"
DERIVED_PIN = re.escape(IMAGE) + r"@sha256:[0-9a-f]{64}"
PIN_JOB = "kicad_pin"
PIN_STEP = "Publish KICAD_CI_IMAGE into the needs context"
SKIP_STEP = "Skip the hourly run if newest main is already verified"
BASE_CHECK_STEP = "Verify the derived image is built from the KiCad pin"
PROBE_STEP = "Verify KiCad version"
LIBRARY_INIT = "python3 scripts/ci/init_kicad_libraries.py"
CONTAINER_JOBS = {
    "test",
    "test-extended",
    "kicad-cli-smoke",
    "diffpair-routing-regression",
    "matchgroup-routing-regression",
    "board-00-end-to-end",
    "board-01-end-to-end",
    "board-02-end-to-end",
    "board-03-end-to-end",
    "board-04-end-to-end",
    "board-05-routing-regression",
    "board-06-end-to-end",
    "board-07-end-to-end",
}
# Steps and commands the derived image made redundant in every container job.
PER_JOB_INSTALLS = (
    "Ensure container has prerequisites",
    "Install uv",
    "Install pinned actionlint",
)
INSTALL_COMMANDS = ("apt-get install", "astral.sh/uv/install.sh")
REGISTRY_ORIGIN = "https://ghcr.io"
REGISTRY_PATH = "/v2/2amlogic/kicad-tools-ci"
ACCEPT_MANIFESTS = (
    "application/vnd.oci.image.manifest.v1+json, "
    "application/vnd.docker.distribution.manifest.v2+json"
)

# Include refs excluded by the triggers to check the write job's own gate.
EVENTS: dict[str, dict[str, str]] = {
    "pull request": {
        "event_name": "pull_request",
        "ref": "refs/pull/7/merge",
        "ref_type": "branch",
    },
    "push to main": {"event_name": "push", "ref": "refs/heads/main", "ref_type": "branch"},
    "push to a branch": {"event_name": "push", "ref": "refs/heads/feature/x", "ref_type": "branch"},
    "dispatch on main": {
        "event_name": "workflow_dispatch",
        "ref": "refs/heads/main",
        "ref_type": "branch",
    },
    "dispatch on a branch": {
        "event_name": "workflow_dispatch",
        "ref": "refs/heads/feature/x",
        "ref_type": "branch",
    },
    "dispatch on a tag": {
        "event_name": "workflow_dispatch",
        "ref": "refs/tags/v1",
        "ref_type": "tag",
    },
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
    def _container_jobs(self, ci: dict[str, Any]) -> dict[str, dict[str, Any]]:
        return {name: ci["jobs"][name] for name in CONTAINER_JOBS}

    def test_apt_list_lives_in_the_dockerfile_alone(
        self, dockerfile: str, ci: dict[str, Any]
    ) -> None:
        # Issue #11384: the Dockerfile is the one place the package list is
        # installed from, and its list is exactly what the Test job used to
        # apt-get install per run (a superset of every other job's list).
        assert _apt_packages(dockerfile) == APT_PACKAGES
        for name, job in self._container_jobs(ci).items():
            for step in job["steps"]:
                text = " ".join(str(step.get(key, "")) for key in ("name", "run", "uses", "with"))
                for command in INSTALL_COMMANDS:
                    assert command not in text, f"{name} still runs `{command}` per job"

    def test_uv_is_pinned_by_version(self, dockerfile: str) -> None:
        copy = re.search(
            r"^COPY --from=ghcr\.io/astral-sh/uv:(\S+) /uv /uvx /usr/local/bin/$", dockerfile, re.M
        )
        assert copy, "uv must come from astral's versioned image"
        # An exact version, as a literal: not `latest`, not an ARG (the legacy
        # builder does not expand one in `COPY --from`).
        assert re.fullmatch(r"\d+\.\d+\.\d+", copy.group(1)), copy.group(1)
        assert "astral.sh/uv/install.sh" not in dockerfile

    def test_actionlint_pin_lives_in_the_dockerfile_alone(
        self, dockerfile: str, ci: dict[str, Any]
    ) -> None:
        # Issue #11384: the Dockerfile is the single source of truth for the
        # actionlint the Test job's tests lint with; ci.yml carries no copy
        # of the version or the checksum and installs nothing per job.
        assert re.fullmatch(r"\d+\.\d+\.\d+", _arg(dockerfile, "ACTIONLINT_VERSION"))
        assert re.fullmatch(r"[0-9a-f]{64}", _arg(dockerfile, "ACTIONLINT_SHA256"))
        ci_text = CI_YAML_PATH.read_text()
        assert "ACTIONLINT_VERSION" not in ci_text and "ACTIONLINT_SHA256" not in ci_text
        for name, job in self._container_jobs(ci).items():
            assert "Install pinned actionlint" not in {step.get("name") for step in job["steps"]}, (
                name
            )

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

    @pytest.mark.parametrize(
        "event, expected",
        [
            ("pull request", {META_JOB, BUILD_JOB}),
            ("push to main", {META_JOB, PUBLISH_JOB}),
            ("push to a branch", {META_JOB}),
            ("dispatch on main", {META_JOB, PUBLISH_JOB}),
            ("dispatch on a branch", {META_JOB, PUBLISH_JOB}),
            ("dispatch on a tag", {META_JOB}),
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

    @pytest.mark.parametrize("exists, should_build", [("true", False), ("false", True)])
    def test_new_and_existing_tags_reach_digest_verification(
        self, workflow: dict, exists: str, should_build: bool
    ) -> None:
        publish = workflow["jobs"][PUBLISH_JOB]
        build = _build_step(publish)
        verify = _step(publish, VERIFY_STEP)
        context = {"steps": {"existing": {"outputs": {"exists": exists}}}}
        assert _truthy(_evaluate(_unwrap(build["if"]), context)) is should_build
        assert publish["steps"].index(build) < publish["steps"].index(verify)
        assert "if" not in verify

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

    @pytest.mark.skipif(
        not (shutil.which("bash") and shutil.which("jq")), reason="needs bash and jq"
    )
    def test_verified_digest_is_copyable_from_the_branch_summary(
        self, workflow: dict, tmp_path: Path
    ) -> None:
        summary = tmp_path / "summary"
        github = EVENTS["dispatch on a branch"]
        digest = "sha256:" + "d" * 64
        base = "sha256:" + "b" * 64
        recipe = "a" * 64
        commit = "c" * 40
        docker = """docker() {
            case "$1" in
              buildx) echo "$TEST_DIGEST" ;;
              inspect) echo "$TEST_LABELS" ;;
              pull|run) return 0 ;;
              *) return 1 ;;
            esac
        }
        """
        subprocess.run(
            ["bash", "-c", docker + _step(workflow["jobs"][PUBLISH_JOB], VERIFY_STEP)["run"]],
            env={
                **os.environ,
                "BASE": f"kicad/kicad@{base}",
                "RECIPE": recipe,
                "IMAGE": IMAGE,
                "TAG": "test",
                "GITHUB_REF": github["ref"],
                "GITHUB_SHA": commit,
                "GITHUB_STEP_SUMMARY": str(summary),
                "TEST_DIGEST": digest,
                "TEST_LABELS": json.dumps({BASE_DIGEST_LABEL: base, RECIPE_LABEL: recipe}),
            },
            check=True,
            timeout=10,
        )
        text = summary.read_text()
        assert github["ref"] in text and commit in text
        assert f"KICAD_CI_IMAGE: {IMAGE}@{digest}" in text.splitlines()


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


# ---------------------------------------------------------------------------
# ci.yml: the bridge adopts the derived image (stage 2, Issue #11384)
# ---------------------------------------------------------------------------


def _container_jobs(ci: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {name: job for name, job in ci["jobs"].items() if "container" in job}


def _step_text(step: dict[str, Any]) -> str:
    return " ".join(str(step.get(key, "")) for key in ("name", "run", "uses", "with"))


class TestBridgeAdoptsTheDerivedImage:
    def test_the_two_pins_sit_side_by_side_and_each_appears_once(self, ci: dict[str, Any]) -> None:
        env = ci["env"]
        # The upstream pin is untouched: everything that needs kicad/kicad
        # itself still reads this one literal (kicad_toolchain
        # .pinned_kicad_image(), the routed-DRC `docker run`, the image build,
        # the nightly workflows).
        assert re.fullmatch(UPSTREAM_PIN, env["KICAD_IMAGE"])
        # The derived image is referenced by digest, never by its content tag:
        # a tag can be pushed again under the same name; a digest cannot.
        assert re.fullmatch(DERIVED_PIN, env["KICAD_CI_IMAGE"])
        text = CI_YAML_PATH.read_text()
        for digest in (env["KICAD_IMAGE"].split("@")[1], env["KICAD_CI_IMAGE"].split("@")[1]):
            assert text.count(digest) == 1, digest

    def test_bridge_publishes_the_derived_image_and_only_it(self, ci: dict[str, Any]) -> None:
        bridge = ci["jobs"][PIN_JOB]
        assert bridge["outputs"]["image"] == "${{ steps.pin.outputs.image }}"
        pin = _step(bridge, PIN_STEP)
        assert pin["id"] == "pin"
        assert pin["run"].strip() == 'echo "image=${KICAD_CI_IMAGE}" >> "$GITHUB_OUTPUT"'
        # Never the upstream pin: that is what the container jobs used to get.
        assert "KICAD_IMAGE" not in pin["run"].replace("KICAD_CI_IMAGE", "")

    def test_every_container_job_consumes_the_bridge_with_no_credentials(
        self, ci: dict[str, Any]
    ) -> None:
        jobs = _container_jobs(ci)
        assert set(jobs) == CONTAINER_JOBS
        for name, job in jobs.items():
            assert PIN_JOB in job.get("needs", []), name
            assert job["container"]["image"] == "${{ needs.kicad_pin.outputs.image }}", name
            # The package is public and a fork PR has no secret to give: a
            # `credentials:` here fails every fork PR at Initialize containers.
            assert "credentials" not in job["container"], name
        # Exactly the container jobs consume the bridge output; the upstream
        # pin's other consumers keep reading env.KICAD_IMAGE.
        assert CI_YAML_PATH.read_text().count("needs.kicad_pin.outputs.image") == len(
            CONTAINER_JOBS
        )

    @pytest.mark.parametrize("name", sorted(CONTAINER_JOBS))
    def test_container_jobs_install_nothing_per_job_and_keep_the_probe(
        self, ci: dict[str, Any], name: str
    ) -> None:
        steps = ci["jobs"][name]["steps"]
        assert not {step.get("name") for step in steps} & set(PER_JOB_INSTALLS)
        for step in steps:
            for command in INSTALL_COMMANDS:
                assert command not in _step_text(step), (name, step.get("name"), command)
        # What stays: the probe that makes a missing kicad-cli fail early and
        # attributably, and the pinned-library init ahead of every native run.
        probe = _step(ci["jobs"][name], PROBE_STEP)
        assert "kicad-cli --version" in probe["run"]
        if name == "kicad-cli-smoke":
            # The smoke job also pins the major version it round-trips with.
            assert r"grep -qE '(^|[[:space:]])10\.'" in probe["run"]
        assert (
            _step(ci["jobs"][name], "Initialize stock KiCad libraries")["run"].strip()
            == LIBRARY_INIT
        )
        names = [step.get("name") for step in steps]
        assert names.index(PROBE_STEP) < names.index("Initialize stock KiCad libraries")

    def test_base_digest_check_runs_whenever_the_run_is_not_skipped(
        self, ci: dict[str, Any]
    ) -> None:
        steps = ci["jobs"][PIN_JOB]["steps"]
        names = [step.get("name") for step in steps]
        assert names.index(PIN_STEP) < names.index(SKIP_STEP) < names.index(BASE_CHECK_STEP)
        check = _step(ci["jobs"][PIN_JOB], BASE_CHECK_STEP)
        gate = _unwrap(check["if"])
        # `green` is skipped off the hourly schedule, so its output is the
        # empty string there: the check must run then and whenever skip is
        # 'false', and must not run when the hour is skipped.
        runs = {
            skip: _truthy(_evaluate(gate, {"steps": {"green": {"outputs": {"skip": skip}}}}))
            for skip in ("true", "false", "")
        }
        assert runs == {"true": False, "false": True, "": True}
        # No checkout: the check reads the registry and the API only, so the
        # bridge stays off the critical path for as short as possible.
        assert not any("checkout" in step.get("uses", "") for step in steps)


# ---------------------------------------------------------------------------
# The bridge's base-digest check, executed against a loopback registry
# ---------------------------------------------------------------------------

_CHECK_TOOLS = ("bash", "curl", "jq", "sha256sum", "base64", "mktemp")
_BASE = "sha256:" + "a" * 64
_UPSTREAM = "kicad/kicad@" + _BASE
_TREE_SHA = "f" * 40
_FAKE_GH = '#!/bin/sh\nprintf "%s\\n" "$@" > "$FAKE_GH_ARGS"\nexec cat "$FAKE_GH_CONTENT"\n'
_FAKE_GH_UNAVAILABLE = "#!/bin/sh\nexit 1\n"


def _digest(payload: bytes) -> str:
    return "sha256:" + hashlib.sha256(payload).hexdigest()


def _oci_documents(labels: dict[str, str]) -> tuple[bytes, bytes]:
    """An OCI image config carrying ``labels`` and the manifest naming it: the
    two documents a registry serves for a single-platform image."""
    config = json.dumps(
        {"architecture": "amd64", "os": "linux", "config": {"Labels": labels}}
    ).encode()
    manifest = json.dumps(
        {
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "config": {
                "mediaType": "application/vnd.oci.image.config.v1+json",
                "digest": _digest(config),
                "size": len(config),
            },
            "layers": [],
        }
    ).encode()
    return manifest, config


class _Registry:
    """What the loopback registry answers, and what it was asked for."""

    def __init__(
        self, manifest: bytes, config: bytes, *, statuses: dict[str, list[int]] | None = None
    ) -> None:
        self.manifest = manifest
        self.config = config
        self.statuses = statuses or {}
        # (path, Authorization header, Accept header) per request, in order.
        self.requests: list[tuple[str, str | None, str | None]] = []

    def _document(self, path: str) -> tuple[str, bytes]:
        if path.startswith("/token"):
            return "token", b'{"token":"anonymous-pull-token"}'
        if "/manifests/" in path:
            return "manifest", self.manifest
        return "blob", self.config

    def answer(self, path: str) -> tuple[int, bytes]:
        document, payload = self._document(path)
        # The current request is already recorded: it is attempt number
        # (count - 1), and the scripted statuses are consumed one per attempt.
        seen = sum(1 for asked, _, _ in self.requests if self._document(asked)[0] == document)
        scripted = self.statuses.get(document)
        status = scripted[min(seen - 1, len(scripted) - 1)] if scripted else 200
        return status, payload if status == 200 else b"<html><body>error</body></html>\n"


class _RegistryHandler(BaseHTTPRequestHandler):
    registry: _Registry

    def do_GET(self) -> None:
        registry = self.registry
        registry.requests.append(
            (self.path, self.headers.get("Authorization"), self.headers.get("Accept"))
        )
        status, payload = registry.answer(self.path)
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, *args: object) -> None:
        pass


def _run_check(
    tmp_path: Path,
    registry: _Registry,
    *,
    image_digest: str | None = None,
    tree_recipe: bytes | None = None,
) -> tuple[subprocess.CompletedProcess[str], Path]:
    """Run the bridge's own ``run`` block against a scripted registry.

    ``tree_recipe`` is what a stand-in ``gh api .../contents/docker/ci/Dockerfile``
    answers; ``None`` makes it fail, as when the API is unreachable.
    """
    step = _step(_load(CI_YAML_PATH)["jobs"][PIN_JOB], BASE_CHECK_STEP)
    script = step["run"]
    assert script.count(REGISTRY_ORIGIN) == 1, "the check must name its registry origin once"
    for directory in ("bin", "scratch", "home"):
        (tmp_path / directory).mkdir()
    gh = tmp_path / "bin" / "gh"
    if tree_recipe is None:
        gh.write_text(_FAKE_GH_UNAVAILABLE)
    else:
        content = tmp_path / "content.b64"
        content.write_bytes(base64.b64encode(tree_recipe) + b"\n")
        gh.write_text(_FAKE_GH)
    gh.chmod(0o755)
    gh_args = tmp_path / "gh-args.txt"
    handler = type("Handler", (_RegistryHandler,), {"registry": registry})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    try:
        result = subprocess.run(
            [
                "bash",
                "--noprofile",
                "--norc",
                "-eo",
                "pipefail",
                "-c",
                script.replace(REGISTRY_ORIGIN, f"http://127.0.0.1:{server.server_port}"),
            ],
            cwd=tmp_path,
            env={
                "PATH": f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}",
                "HOME": str(tmp_path / "home"),
                "TMPDIR": str(tmp_path / "scratch"),
                "KICAD_IMAGE": _UPSTREAM,
                "KICAD_CI_IMAGE": f"{IMAGE}@{image_digest or _digest(registry.manifest)}",
                "GITHUB_REPOSITORY": "2AMLogic/kicad-tools",
                "GITHUB_SHA": _TREE_SHA,
                "FAKE_GH_ARGS": str(gh_args),
                "FAKE_GH_CONTENT": str(tmp_path / "content.b64"),
            },
            capture_output=True,
            text=True,
            timeout=60,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    return result, gh_args


@pytest.mark.skipif(
    any(shutil.which(tool) is None for tool in _CHECK_TOOLS),
    reason="the base-digest check needs bash, curl, jq, sha256sum, base64 and mktemp",
)
class TestBaseDigestCheck:
    _RECIPE = _digest(b"FROM scratch\n")[7:]

    def _documents(self, **overrides: str) -> tuple[bytes, bytes]:
        """The two registry documents for an image built from the pin, with
        ``overrides`` replacing (or ``None`` removing) a label."""
        labels = {BASE_DIGEST_LABEL: _BASE, RECIPE_LABEL: self._RECIPE}
        for key, value in overrides.items():
            if value is None:
                labels.pop(key, None)
            else:
                labels[key] = value
        return _oci_documents(labels)

    def _paths(self, registry: _Registry) -> list[str]:
        return [path.split("?")[0] for path, _, _ in registry.requests]

    def test_matching_base_digest_passes_with_anonymous_metadata_requests(
        self, tmp_path: Path
    ) -> None:
        tree_recipe = b"FROM scratch\n"
        manifest, config = self._documents()
        registry = _Registry(manifest, config)
        result, gh_args = _run_check(tmp_path, registry, tree_recipe=tree_recipe)
        assert result.returncode == 0, result.stdout + result.stderr
        assert f"{BASE_DIGEST_LABEL}={_BASE} (== KICAD_IMAGE)" in result.stdout
        assert f"{RECIPE_LABEL}={self._RECIPE}" in result.stdout
        assert f"recipe sha256 label == sha256(docker/ci/Dockerfile@{_TREE_SHA})" in result.stdout
        # Token, then the manifest by the pinned digest, then its config blob.
        assert self._paths(registry) == [
            "/token",
            f"{REGISTRY_PATH}/manifests/{_digest(manifest)}",
            f"{REGISTRY_PATH}/blobs/{_digest(config)}",
        ]
        scope = registry.requests[0][0].split("?", 1)[1]
        assert scope == "scope=repository:2amlogic/kicad-tools-ci:pull"
        # Anonymous: the token request carries no credential, and the two
        # document requests carry exactly the token the registry handed out.
        assert [auth for _, auth, _ in registry.requests] == [
            None,
            "Bearer anonymous-pull-token",
            "Bearer anonymous-pull-token",
        ]
        assert registry.requests[1][2] == ACCEPT_MANIFESTS
        # The tree's recipe is read through the API, never a checkout.
        assert gh_args.read_text().splitlines() == [
            "api",
            f"repos/2AMLogic/kicad-tools/contents/docker/ci/Dockerfile?ref={_TREE_SHA}",
            "--jq",
            ".content",
        ]
        # The scratch directory the check worked in is cleaned up.
        assert list((tmp_path / "scratch").iterdir()) == []

    def test_a_transient_registry_error_is_retried(self, tmp_path: Path) -> None:
        manifest, config = self._documents()
        registry = _Registry(manifest, config, statuses={"manifest": [503, 200]})
        result, _ = _run_check(tmp_path, registry)
        assert result.returncode == 0, result.stdout + result.stderr
        assert self._paths(registry).count(f"{REGISTRY_PATH}/manifests/{_digest(manifest)}") == 2

    @pytest.mark.parametrize(
        "override, error",
        [
            (
                {BASE_DIGEST_LABEL: "sha256:" + "b" * 64},
                f"is built from sha256:{'b' * 64}, but KICAD_IMAGE pins {_BASE}",
            ),
            ({BASE_DIGEST_LABEL: ""}, "carries no org.opencontainers.image.base.digest label"),
            ({BASE_DIGEST_LABEL: None}, "carries no org.opencontainers.image.base.digest label"),
        ],
        ids=["mismatched-base-digest", "empty-base-label", "base-label-missing"],
    )
    def test_an_image_not_built_from_the_pin_fails_closed(
        self, tmp_path: Path, override: dict[str, str | None], error: str
    ) -> None:
        manifest, config = self._documents(**override)
        registry = _Registry(manifest, config)
        result, _ = _run_check(tmp_path, registry)
        assert result.returncode != 0, result.stdout
        assert f"::error::{IMAGE}@{_digest(manifest)} {error}" in result.stdout
        # It stopped there: the recipe, which is only logged, was never read.
        assert RECIPE_LABEL not in result.stdout
        assert len(registry.requests) == 3

    @pytest.mark.parametrize(
        "document, phrase",
        [("manifest", "manifest"), ("blob", "config blob")],
    )
    def test_an_http_error_fails_closed(self, tmp_path: Path, document: str, phrase: str) -> None:
        manifest, config = self._documents()
        registry = _Registry(manifest, config, statuses={document: [404]})
        result, _ = _run_check(tmp_path, registry)
        assert result.returncode != 0, result.stdout
        assert f"::error::could not fetch the {phrase} " in result.stdout
        assert RECIPE_LABEL not in result.stdout

    @pytest.mark.parametrize(
        "document, phrase",
        [("manifest", "manifest"), ("blob", "config blob")],
    )
    def test_a_document_that_does_not_hash_to_its_digest_fails_closed(
        self, tmp_path: Path, document: str, phrase: str
    ) -> None:
        manifest, config = self._documents()
        registry = _Registry(manifest, config.replace(b"amd64", b"arm64"))
        result, _ = _run_check(
            tmp_path,
            registry,
            image_digest="sha256:" + "e" * 64 if document == "manifest" else None,
        )
        assert result.returncode != 0, result.stdout
        assert f"::error::the {phrase} of {IMAGE}@sha256:" in result.stdout
        assert "does not hash to" in result.stdout
        assert RECIPE_LABEL not in result.stdout

    def test_a_manifest_that_is_not_json_fails_closed(self, tmp_path: Path) -> None:
        registry = _Registry(b"not json", b"{}")
        result, _ = _run_check(tmp_path, registry, image_digest=_digest(b"not json"))
        assert result.returncode != 0, result.stdout
        assert (
            f"::error::the manifest of {IMAGE}@{_digest(b'not json')} is not JSON" in result.stdout
        )

    @pytest.mark.parametrize(
        "tree_recipe, expected",
        [
            (b"FROM scratch\n", f"recipe sha256 label == sha256(docker/ci/Dockerfile@{_TREE_SHA})"),
            (b"FROM other\n", "::notice::the image was built from recipe"),
            (
                None,
                f"docker/ci/Dockerfile@{_TREE_SHA}: could not read its recipe hash (not enforced)",
            ),
        ],
        ids=["recipe-matches", "recipe-differs", "tree-unreadable"],
    )
    def test_the_recipe_label_is_logged_never_enforced(
        self, tmp_path: Path, tree_recipe: bytes | None, expected: str
    ) -> None:
        # A recipe-only PR edits the Dockerfile while ci.yml still points at
        # the previous image: the base digest matches, the recipe does not,
        # and the PR's run must still pass until its merge publishes the new
        # image ("Publish, then adopt").
        manifest, _ = self._documents()
        result, _ = _run_check(tmp_path, _Registry(manifest, _), tree_recipe=tree_recipe)
        assert result.returncode == 0, result.stdout + result.stderr
        assert expected in result.stdout

    def test_a_missing_recipe_label_is_logged_not_enforced(self, tmp_path: Path) -> None:
        manifest, config = _oci_documents({BASE_DIGEST_LABEL: _BASE})
        result, _ = _run_check(tmp_path, _Registry(manifest, config))
        assert result.returncode == 0, result.stdout + result.stderr
        assert f"{RECIPE_LABEL}=<unset>" in result.stdout
