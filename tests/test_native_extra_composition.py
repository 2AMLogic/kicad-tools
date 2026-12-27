"""Regression tests for nanobind dependency composition (Issue #4412).

The C++ router extension is built by the opt-in ``kct build-native`` step,
which requires an importable ``nanobind``. nanobind was declared only in the
standalone ``native`` optional-dependency extra, which was orphaned from every
set a default ``uv sync`` resolves. ``kct build-native`` then ad-hoc-installed
nanobind out of band, so an unrelated later ``uv sync`` pruned it and the next
rebuild failed on the missing import.

These tests pin the fix so it cannot silently regress:

* ``nanobind`` must appear in the default ``[dependency-groups] dev`` group
  (the group a bare ``uv sync`` installs) and in the ``all`` extra.
* ``_install_nanobind``'s failure message must name the ``native`` extra
  install hint rather than a bare ``pip install nanobind``.

Issue #11780 removed ``scikit-build-core`` from that tooling: hatchling
builds the package and ``kct build-native`` calls cmake directly, so nothing
ever ran it. The extra therefore supplies build tooling, never a built
backend, and the tests at the end of this file pin both halves of that.
"""

from __future__ import annotations

import sys
import tomllib
from pathlib import Path
from types import ModuleType
from unittest import mock

import pytest

import kicad_tools.cli.build_native_cmd as bnc
import kicad_tools.drc.cpp_backend as drc_cpp_backend
import kicad_tools.placement.cpp_backend as placement_cpp_backend
import kicad_tools.router.cpp_backend as router_cpp_backend

_PYPROJECT = Path(__file__).resolve().parent.parent / "pyproject.toml"


def _load_pyproject() -> dict:
    with _PYPROJECT.open("rb") as fh:
        return tomllib.load(fh)


def _names(requirements: list[str]) -> set[str]:
    """Extract distribution names from a list of PEP 508 requirement strings."""
    names = set()
    for req in requirements:
        # Split off any version/marker specifiers; names are the leading token.
        token = req.split(";")[0].strip()
        for sep in ("[", ">", "<", "=", "!", "~", " ", "@"):
            token = token.split(sep)[0]
        names.add(token.strip().lower())
    return names


def test_nanobind_in_default_dev_dependency_group() -> None:
    """A default ``uv sync`` installs [dependency-groups].dev — nanobind must
    live there so it stays resolved and is not pruned by a later ``uv sync``."""
    data = _load_pyproject()
    dev_group = data["dependency-groups"]["dev"]
    assert "nanobind" in _names(dev_group), (
        "nanobind must be in [dependency-groups] dev so a default `uv sync` "
        "keeps it resolved (issue #4412)"
    )


def test_nanobind_in_all_extra() -> None:
    """The aggregate ``all`` extra must include nanobind for symmetry."""
    data = _load_pyproject()
    all_extra = data["project"]["optional-dependencies"]["all"]
    assert "nanobind" in _names(all_extra), "nanobind must be in the `all` extra (issue #4412)"


def test_native_extra_still_present() -> None:
    """The standalone ``native`` extra remains the public consumer surface."""
    data = _load_pyproject()
    native = data["project"]["optional-dependencies"]["native"]
    assert "nanobind" in _names(native)


def test_install_nanobind_failure_names_native_extra() -> None:
    """The failure hint must point at the `native` extra, not a bare install."""
    # Force the import to fail so _install_nanobind takes the install path,
    # and make every ad-hoc install command fail so it returns its error.
    with (
        mock.patch.dict(sys.modules, {"nanobind": None}),
        mock.patch.object(bnc.shutil, "which", return_value=None),
        mock.patch.object(
            bnc.subprocess,
            "run",
            side_effect=FileNotFoundError,
        ),
    ):
        ok, err = bnc._install_nanobind(verbose=False)

    assert ok is False
    assert err is not None
    assert "uv sync --extra native" in err
    assert "kicad-tools[native]" in err
    # And it should warn that a bare install is not lockfile-tracked.
    assert "pip install nanobind" in err


def test_pillow_bound_in_all_extra() -> None:
    """The aggregate ``all`` extra must express the ``pillow>=13`` bound (#9281).

    ``screenshot`` and the ``dev`` group carry it (#9274); ``all`` must too so
    ``kicad-tools[all]`` does not rely on transitive pillow pins. The floor is
    Pillow 13, the first release that needs Python 3.11 (Issue #11929), and
    all three declarations must agree so no install set lags behind.
    """
    data = _load_pyproject()
    extras = data["project"]["optional-dependencies"]
    declared = {
        "all": extras["all"],
        "screenshot": extras["screenshot"],
        "dev": data["dependency-groups"]["dev"],
    }
    for name, requirements in declared.items():
        bounds = [req.replace(" ", "") for req in requirements if req.lower().startswith("pillow")]
        assert bounds == ["pillow>=13"], (
            f"`{name}` must list `pillow>=13` and nothing weaker "
            f"(issues #9274, #9281, #11929); found {bounds}"
        )


def test_scikit_build_core_not_declared() -> None:
    """No install set may carry ``scikit-build-core`` (issue #11780).

    The build backend is hatchling and ``kct build-native`` invokes cmake
    itself, so the package was installed by every default ``uv sync`` and by
    ``kicad-tools[native]`` without anything ever running it.
    """
    data = _load_pyproject()
    extras = data["project"]["optional-dependencies"]
    for label, requirements in (
        ("the `native` extra", extras["native"]),
        ("the `all` extra", extras["all"]),
        ("[dependency-groups] dev", data["dependency-groups"]["dev"]),
    ):
        assert "scikit-build-core" not in _names(requirements), (
            f"{label} must not list scikit-build-core: nothing in this "
            "repository runs it (issue #11780)"
        )


@pytest.mark.parametrize(
    "backend",
    [router_cpp_backend, placement_cpp_backend, drc_cpp_backend],
    ids=["router", "placement", "drc"],
)
def test_unavailable_backend_hint_names_only_build_native(
    backend: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The hint must not offer the ``native`` extra as a way to get a backend.

    Installing the extra provides nanobind and cmake, not a compiled
    extension; ``kct build-native`` is the one step that produces it
    (issue #11780).
    """
    monkeypatch.setattr(backend, "_CPP_AVAILABLE", False)

    hint = backend.get_backend_info()["build_hint"]

    assert "kct build-native" in hint
    assert "[native]" not in hint
    assert "pip install" not in hint
