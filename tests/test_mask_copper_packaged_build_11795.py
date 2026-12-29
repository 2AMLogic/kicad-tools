"""Issue #11795: a packaged KiCad build is admitted by its exact build string.

One install reports two different strings. On the Ubuntu 24.04 package of
KiCad 10.0.8, ``kicad-cli --version`` prints ``10.0.8`` while
``pcbnew.GetBuildVersion()`` returns ``10.0.8-10.0.8~ubuntu24.04.1``. The
native mask gate reads the second, so an admitted *release* was refused, and
the refusal then advised installing a release the host already had.

Hermetic: every native process is faked, so these run without KiCad. They pin
the three rules the gate has to keep apart:

* admission matches the whole ``pcbnew`` build string, never its release
  number alone -- another packaging of an admitted release stays refused;
* the ``kicad-cli`` half of the pair must report the release that admitted
  build leads with;
* a refusal says which of the two it is: an unadmitted release, or an admitted
  release in a build nobody has compared.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.test_mask_copper_toolchain_9009 import _PAD_BODY, _fake_native
from tests.test_mask_export_geometry import _board

#: The build this issue qualified: the KiCad PPA package for Ubuntu 24.04.
PACKAGED_BUILD = "10.0.8-10.0.8~ubuntu24.04.1"
#: What ``kicad-cli --version`` prints on that same install.
PACKAGED_CLI = "10.0.8"

PAIR_ERROR = "Native object/export versions differ"
PROFILE_ERROR = "qualified KiCad plot profile"


def _inspect(monkeypatch, tmp_path, *, cli, pcbnew):
    from kicad_tools.validate.mask_copper_geometry import inspect_attributed_mask_geometry

    monkeypatch.setattr("kicad_tools.cli.kicad_toolchain.docker_fallback_enabled", lambda: False)
    monkeypatch.setattr("kicad_tools.cli.runner.find_kicad_cli", lambda: Path("/host/kicad-cli"))
    _fake_native(monkeypatch, version=cli, worker_version=pcbnew)
    board = _board(tmp_path / "board.kicad_pcb", _PAD_BODY)
    return inspect_attributed_mask_geometry(
        board, native_python_command=["/host/python3"], scratch_dir=tmp_path
    )


# ---------------------------------------------------------------------------
# Admission: the whole pcbnew build string, matched exactly
# ---------------------------------------------------------------------------


def test_packaged_build_is_listed_by_its_exact_build_string():
    from kicad_tools.validate.mask_copper_geometry import QUALIFIED_NATIVE_VERSIONS

    assert PACKAGED_BUILD in QUALIFIED_NATIVE_VERSIONS


def test_packaged_pair_passes_both_the_admission_and_the_pairing_check(monkeypatch, tmp_path):
    """The real install: pcbnew reports the build string, kicad-cli the bare release."""
    result = _inspect(monkeypatch, tmp_path, cli=PACKAGED_CLI, pcbnew=PACKAGED_BUILD)
    assert not [e for e in result.errors if PROFILE_ERROR in e]
    assert PAIR_ERROR not in result.errors
    # The receipt keeps the build string pcbnew reported, not the release.
    assert result.provenance["native_version"] == PACKAGED_BUILD
    assert result.exported.native_version == PACKAGED_CLI


@pytest.mark.parametrize(
    "build",
    [
        "10.0.8-10.0.8~ubuntu22.04.1",  # same release, another Ubuntu series
        "10.0.8-10.0.8~ubuntu24.04.2",  # same release, a later packaging revision
        "10.0.8-1",  # same release, another distribution's revision scheme
        "10.0.8~ubuntu24.04.1",  # the package version, not the build string
        "10.0.6-10.0.6~ubuntu24.04.1",  # an admitted release never compared as packaged
        "10.0.5-10.0.5~ubuntu24.04.1",
        "10.0.9-10.0.9~ubuntu24.04.1",  # only the bare 10.0.9 was compared (#11948)
        f"{PACKAGED_BUILD}x",  # a prefix match is not a match
    ],
)
def test_other_builds_of_an_admitted_release_stay_refused(monkeypatch, tmp_path, build):
    """The release number alone admits nothing (the issue's rejected alternative)."""
    from kicad_tools.validate.mask_copper_geometry import (
        QUALIFIED_NATIVE_VERSIONS,
        native_release,
    )

    release = native_release(build)
    assert release in QUALIFIED_NATIVE_VERSIONS  # the release is admitted ...
    assert build not in QUALIFIED_NATIVE_VERSIONS  # ... this build of it is not
    result = _inspect(monkeypatch, tmp_path, cli=release, pcbnew=build)
    refusal = [e for e in result.errors if PROFILE_ERROR in e]
    assert len(refusal) == 1
    assert f"got {build}" in refusal[0]
    assert result.objects == {}
    assert result.provenance == {}


# ---------------------------------------------------------------------------
# Pairing: kicad-cli must report the release the admitted build leads with
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("cli", "pcbnew"),
    [
        ("10.0.6", PACKAGED_BUILD),  # admitted build, another release's kicad-cli
        ("10.0.5", PACKAGED_BUILD),
        ("10.0.80", PACKAGED_BUILD),  # a longer number that merely starts the same
        ("10.0.8-rc1", PACKAGED_BUILD),  # a decorated kicad-cli that is not this build
        (PACKAGED_BUILD, "10.0.8"),  # bare pcbnew still needs the identical token
        ("10.0.8-rc1", "10.0.8"),
        ("10.0.5", "10.0.6"),  # qualified individually, mismatched as a pair
        ("", PACKAGED_BUILD),  # kicad-cli reported nothing
    ],
)
def test_mismatched_pairs_are_still_reported(monkeypatch, tmp_path, cli, pcbnew):
    result = _inspect(monkeypatch, tmp_path, cli=cli, pcbnew=pcbnew)
    assert PAIR_ERROR in result.errors


@pytest.mark.parametrize(
    ("cli", "build", "paired"),
    [
        ("10.0.8", PACKAGED_BUILD, True),
        ("10.0.8\n", PACKAGED_BUILD, True),
        (PACKAGED_BUILD, PACKAGED_BUILD, True),  # identical strings are the strongest pairing
        ("10.0.8", "10.0.8", True),
        ("10.0.6", "10.0.6", True),
        ("10.0.6", PACKAGED_BUILD, False),
        ("10.0.80", PACKAGED_BUILD, False),
        ("10.0.8-rc1", PACKAGED_BUILD, False),
        (PACKAGED_BUILD, "10.0.8", False),
        ("10.0.8-rc1", "10.0.8", False),
        ("", PACKAGED_BUILD, False),
        ("", "", False),
        ("10.0.8", "", False),
        ("nightly", "nightly", False),  # no release number to pair on
    ],
)
def test_native_cli_matches_build(cli, build, paired):
    from kicad_tools.validate.mask_copper_geometry import native_cli_matches_build

    assert native_cli_matches_build(cli, build) is paired


@pytest.mark.parametrize(
    ("build", "release"),
    [
        ("10.0.8", "10.0.8"),
        (PACKAGED_BUILD, "10.0.8"),
        ("10.0.6-10.0.6~ubuntu24.04.1", "10.0.6"),
        ("10.0.8~ubuntu24.04.1", "10.0.8"),
        ("10.0.8+dfsg-1", "10.0.8"),
        ("10.0.0-rc1", "10.0.0"),
        ("10.0.80", "10.0.80"),
        ("10.0.8.1", None),  # a fourth component is a different numbering, not 10.0.8
        ("10.0.8rc1", None),
        ("10.0", None),
        ("v10.0.8", None),
        ("", None),
    ],
)
def test_native_release(build, release):
    from kicad_tools.validate.mask_copper_geometry import native_release

    assert native_release(build) == release


def test_every_listed_build_leads_with_a_release_number():
    """An entry without one could never be paired with its kicad-cli."""
    from kicad_tools.validate.mask_copper_geometry import (
        QUALIFIED_NATIVE_VERSIONS,
        native_release,
    )

    for build in QUALIFIED_NATIVE_VERSIONS:
        assert native_release(build) is not None, build
        assert build.split() == [build], build


# ---------------------------------------------------------------------------
# The refusal distinguishes an unadmitted release from an uncompared build
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "build",
    ["10.0.8-10.0.8~ubuntu22.04.1", "10.0.6-10.0.6~ubuntu24.04.1", "10.0.8-1 release build"],
)
def test_refusal_for_an_uncompared_build_does_not_advise_the_release_it_already_has(build):
    from kicad_tools.validate.mask_copper_geometry import (
        QUALIFIED_NATIVE_VERSIONS,
        native_release,
        unqualified_native_version_reason,
    )

    release = native_release(build.split()[0])
    reason = unqualified_native_version_reason(build)
    assert reason.startswith("Native object attribution requires a qualified KiCad plot profile")
    assert f"got {build}" in reason
    assert "mask_to_copper unevaluated" in reason
    assert "blocking sign-off" in reason
    assert "KCT_KICAD_DOCKER=1" in reason
    # It says the release is admitted, that this build is not, and which builds are.
    assert f"KiCad {release} is admitted" in reason
    assert "this build has not been compared" in reason
    admitted_builds = [v for v in QUALIFIED_NATIVE_VERSIONS if native_release(v) == release]
    assert f"({', '.join(admitted_builds)})" in reason
    assert "install a qualified KiCad release" not in reason
    assert "install one of those builds" in reason


@pytest.mark.parametrize("version", ["10.0.7", "10.0.7-10.0.7~ubuntu24.04.1", "9.0.1", "nightly"])
def test_refusal_for_an_unadmitted_release_still_advises_a_qualified_release(version):
    from kicad_tools.validate.mask_copper_geometry import unqualified_native_version_reason

    reason = unqualified_native_version_reason(version)
    assert f"got {version}" in reason
    assert "KCT_KICAD_DOCKER=1" in reason
    assert "install a qualified KiCad release" in reason
    assert "is admitted" not in reason


def test_refusal_without_any_version_still_reads():
    from kicad_tools.validate.mask_copper_geometry import unqualified_native_version_reason

    reason = unqualified_native_version_reason("")
    assert "got no version" in reason
    assert "install a qualified KiCad release" in reason
