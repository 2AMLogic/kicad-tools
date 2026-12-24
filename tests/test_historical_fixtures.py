"""The vendored copies of past revisions are what they record (Issue #11897)."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from tests import _historical_fixture as historical_fixture
from tests._historical_fixture import FIXTURES, HISTORICAL_BLOBS, historical_blob

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_vendored_copies_are_the_recorded_git_blobs():
    for (revision, path), (name, blob_id) in HISTORICAL_BLOBS.items():
        data = (FIXTURES / name).read_bytes()
        assert hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest() == blob_id, (
            f"{revision}:{path}: {name}"
        )


def test_recorded_history_resolves_to_the_vendored_copies():
    """``<rev>:<path>`` names the copied blob wherever that commit is present.

    ``rev-parse`` walks commits and trees, never file contents, so this holds
    in CI's blobless clone with ``origin`` unreachable. A checkout without the
    commit (shallow, or no ``.git``) cannot say; the blob ids above already
    bind the bytes.
    """
    for (revision, path), (_name, blob_id) in HISTORICAL_BLOBS.items():
        if _rev_parse(f"{revision}^{{commit}}").returncode:
            pytest.skip(f"revision {revision} is not among this checkout's commits")
        resolved = _rev_parse(f"{revision}:{path}")
        assert resolved.returncode == 0 and resolved.stdout.strip() == blob_id, (
            f"{revision}:{path}: {resolved.stderr.strip() or resolved.stdout.strip()}"
        )


def _rev_parse(spec: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [
            "git",
            "-c",
            f"safe.directory={REPO_ROOT}",
            "-C",
            str(REPO_ROOT),
            "rev-parse",
            "--verify",
            "--quiet",
            spec,
        ],
        capture_output=True,
        text=True,
        check=False,
    )


def test_an_unrecorded_file_fails_naming_its_revision_and_path():
    with pytest.raises(KeyError, match="deadbeef1:boards/none/a.kicad_pcb has no vendored copy"):
        historical_blob("deadbeef1", "boards/none/a.kicad_pcb")


def test_a_missing_copy_fails_naming_its_revision_and_path(tmp_path: Path, monkeypatch):
    (revision, path), (name, _blob_id) = next(iter(HISTORICAL_BLOBS.items()))
    monkeypatch.setattr(historical_fixture, "FIXTURES", tmp_path)
    with pytest.raises(
        FileNotFoundError,
        match=rf"{re.escape(revision)}:{re.escape(path)}: vendored copy .*{name} is missing",
    ):
        historical_blob(revision, path)


def test_an_altered_copy_fails_naming_its_revision_and_path(tmp_path: Path, monkeypatch):
    (revision, path), (name, blob_id) = next(iter(HISTORICAL_BLOBS.items()))
    (tmp_path / name).write_bytes(b"(kicad_pcb)\n")
    monkeypatch.setattr(historical_fixture, "FIXTURES", tmp_path)
    with pytest.raises(
        ValueError,
        match=rf"{re.escape(revision)}:{re.escape(path)}: vendored copy .* is not git blob {blob_id}",
    ):
        historical_blob(revision, path)


def _git(*args: str, cwd: Path, env: dict | None = None) -> str:
    identity = ["-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
    return subprocess.run(
        ["git", *identity, *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout


@pytest.fixture
def blobless_clone(tmp_path: Path) -> Path:
    """A partial clone whose ``origin`` holds a blob the clone does not have."""
    if shutil.which("git") is None:
        pytest.skip("git not installed")
    origin = tmp_path / "origin"
    _git("init", "-q", "-b", "main", str(origin), cwd=tmp_path)
    (origin / "kept.txt").write_bytes(b"kept\n")
    (origin / "gone.txt").write_bytes(b"gone\n")
    _git("add", ".", cwd=origin)
    _git("commit", "-qm", "two files", cwd=origin)
    (origin / "gone.txt").unlink()
    _git("add", "-A", cwd=origin)
    _git("commit", "-qm", "drop one", cwd=origin)
    _git("config", "uploadpack.allowFilter", "true", cwd=origin)
    clone = tmp_path / "clone"
    # The clone's own checkout fetches HEAD's blobs lazily, outside the guard.
    _git(
        "clone",
        "-q",
        "--no-local",
        "--filter=blob:none",
        str(origin),
        str(clone),
        cwd=tmp_path,
        env={**os.environ, "GIT_NO_LAZY_FETCH": "0"},
    )
    assert not (clone / "gone.txt").exists()
    return clone


def test_the_session_guard_keeps_a_missing_blob_missing(blobless_clone: Path):
    """``tests/conftest.py`` sets GIT_NO_LAZY_FETCH for every git the tests run.

    A test that reads an old file from a partial clone gets a failure at its
    own command instead of a download that depends on the network.
    """
    show = ["git", "show", "HEAD~1:gone.txt"]
    guarded = subprocess.run(show, cwd=blobless_clone, capture_output=True, check=False)
    if guarded.returncode == 0:
        version = subprocess.run(
            ["git", "--version"], capture_output=True, text=True, check=True
        ).stdout.strip()
        pytest.skip(f"{version} ignores GIT_NO_LAZY_FETCH; the guard is inert on it")
    # The blob was fetchable all along; only the guard kept it out.
    ungarded = subprocess.run(
        show,
        cwd=blobless_clone,
        capture_output=True,
        check=False,
        env={**os.environ, "GIT_NO_LAZY_FETCH": "0"},
    )
    assert ungarded.returncode == 0, ungarded.stderr
    assert ungarded.stdout == b"gone\n"
