"""Coverage is opt-in for a bare ``pytest`` run (issue #11826).

``[tool.pytest.ini_options]`` used to carry ``--cov=kicad_tools
--cov-report=term-missing --cov-report=html`` in ``addopts``, so every local
``pytest`` invocation traced the whole package -- even a single targeted test
(issue #5490 measured one test at 2.79 s without coverage and 138.15 s with
it) -- while every CI job passed ``-o addopts=`` or ``--no-cov`` and nothing
consumed the report.  This module keeps the default untraced and keeps
coverage one command away.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover - Python < 3.11
    import tomli as tomllib  # type: ignore[import-not-found]

REPO_ROOT = Path(__file__).resolve().parent.parent
PYPROJECT = REPO_ROOT / "pyproject.toml"
PACKAGE_JSON = REPO_ROOT / "package.json"


def _pyproject() -> dict[str, Any]:
    with PYPROJECT.open("rb") as handle:
        return tomllib.load(handle)


def test_addopts_do_not_enable_coverage() -> None:
    """A bare ``pytest`` run must not trace the package by default."""
    ini_options = _pyproject()["tool"]["pytest"]["ini_options"]
    tracing = [
        token for token in ini_options.get("addopts", "").split() if token.startswith("--cov")
    ]
    assert not tracing, (
        "pytest addopts turn coverage on for every run; pass --cov explicitly "
        f"instead (issue #11826): {' '.join(tracing)}"
    )


def test_coverage_stays_one_command_away() -> None:
    """``test:cov`` opts in, and the configuration it relies on is still there."""
    scripts = json.loads(PACKAGE_JSON.read_text(encoding="utf-8"))["scripts"]
    assert "--cov=kicad_tools" in scripts["test:cov"].split()

    pyproject = _pyproject()
    assert pyproject["tool"]["coverage"]["run"]["source"] == ["src/kicad_tools"]
    assert any(dep.startswith("pytest-cov") for dep in pyproject["dependency-groups"]["dev"])
