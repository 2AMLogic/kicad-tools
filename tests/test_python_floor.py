"""The package's Python floor stays in one place (Issue #11929).

Python 3.10 reached end of life in October 2026, and the fixed releases of
Pillow 13, filelock and soupsieve need 3.11, so ``requires-python`` moved to
``>=3.11.5`` (soupsieve 4 needs the patch release). ``kct doctor`` compares
the interpreter against the same floor, and the lockfile, the classifiers and
the lint and type targets must not fall back below it.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

from kicad_tools.doctor import PYTHON_FLOOR

REPO_ROOT = Path(__file__).resolve().parents[1]


def _pyproject() -> dict:
    with (REPO_ROOT / "pyproject.toml").open("rb") as fh:
        return tomllib.load(fh)


def _floor() -> tuple[int, ...]:
    spec = _pyproject()["project"]["requires-python"]
    match = re.fullmatch(r">=(\d+(?:\.\d+)+)", spec)
    assert match is not None, f"requires-python must be a plain >= floor, found {spec!r}"
    return tuple(int(part) for part in match.group(1).split("."))


def test_requires_python_is_the_3_11_5_floor() -> None:
    assert _floor() == (3, 11, 5)


def test_lockfile_declares_the_same_floor() -> None:
    header = (REPO_ROOT / "uv.lock").read_text().split("[[package]]", 1)[0]
    match = re.search(r'^requires-python = "([^"]+)"$', header, re.MULTILINE)
    assert match is not None, "uv.lock must open with a requires-python header"
    assert match.group(1) == _pyproject()["project"]["requires-python"]


def test_no_classifier_below_the_floor() -> None:
    prefix = "Programming Language :: Python :: "
    # ``:: 3`` (any Python 3) carries no minor, so only ``X.Y`` tags are graded.
    declared = [
        c[len(prefix) :] for c in _pyproject()["project"]["classifiers"] if c.startswith(prefix)
    ]
    versions = [
        tuple(int(p) for p in v.split(".")) for v in declared if v[0].isdigit() and "." in v
    ]
    floor = _floor()
    assert (floor[0], floor[1]) in versions, "the floor's own minor must be a declared classifier"
    below = [v for v in versions if v[:2] < floor[:2]]
    assert below == [], f"classifiers declare Python versions below the floor: {below}"


def test_doctor_floor_mirrors_requires_python() -> None:
    assert _floor() == PYTHON_FLOOR


def test_lint_and_type_targets_match_the_floor_minor() -> None:
    tool = _pyproject()["tool"]
    floor = _floor()
    assert tool["ruff"]["target-version"] == f"py{floor[0]}{floor[1]}"
    assert tool["mypy"]["python_version"] == f"{floor[0]}.{floor[1]}"
