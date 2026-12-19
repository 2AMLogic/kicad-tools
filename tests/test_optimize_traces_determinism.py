"""Issue #8285: ``kct optimize-traces`` accept/discard decisions must be reproducible.

Runs the optimizer plus the #8253 connectivity check in subprocesses under
different ``PYTHONHASHSEED`` values and asserts the discarded-net lists and the
written boards (UUIDs excluded) are identical.  A second test pins the #8297
UUID seeding: a ``--net`` re-run on optimized output must not reissue UUIDs the
first run already wrote.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from kicad_tools.native_concurrency import ENV_HELD, native_slot

BOARD = (
    Path(__file__).parent.parent
    / "boards"
    / "06-diffpair-test"
    / "output"
    / "diffpair_test_routed.kicad_pcb"
)
_UUID = re.compile(r'\(uuid "?([0-9a-fA-F-]+)"?\)')


def _run(tmp_path: Path, seed: str) -> tuple[list[str], str]:
    out = tmp_path / f"out{seed}.kicad_pcb"
    env = {**os.environ, "PYTHONHASHSEED": seed}
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "kicad_tools.cli",
            "optimize-traces",
            str(BOARD),
            "-o",
            str(out),
            "--format",
            "json",
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=600,
    )
    assert proc.returncode == 0, proc.stderr
    stats = json.loads(proc.stdout)["stats"]
    return stats["connectivity_discarded_nets"], _UUID.sub("", out.read_text())


@pytest.mark.skipif(not BOARD.exists(), reason="board 06 routed fixture missing")
def test_connectivity_decisions_identical_across_hash_seeds(tmp_path):
    discarded0, text0 = _run(tmp_path, "0")
    discarded1, text1 = _run(tmp_path, "1")
    assert discarded0 == discarded1
    assert text0 == text1


def _optimize(src: Path, out: Path, *extra: str) -> None:
    # Issue #11745: every pass ends in a kicad-cli refill, which takes a permit
    # from KCT_NATIVE_MAX_CONCURRENCY inside this child -- where no
    # pytest-timeout deadline is armed, so a queue wait there is charged in
    # full to the calling test's budget.  Take the permit here, in the worker,
    # where the gate credits the wait (Issue #5572), and mark the child so its
    # refill reuses it (the test_signoff_skill_e2e pattern, Issue #9128).
    # Inert when the limit is unset.
    with native_slot() as permit:
        env = {**os.environ, ENV_HELD: "1"} if permit.bounded else None
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "kicad_tools.cli",
                "optimize-traces",
                str(src),
                "-o",
                str(out),
                *extra,
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=600,
        )
    assert proc.returncode == 0, proc.stderr


# Issue #11745: the #8297 regression needs a board the optimizer still rewrites.
# The board 06 routed fixture stopped being one (every net reports ``changed:
# False`` on it), so a full pass followed by ``--net OUT4`` minted no UUID at all
# and the uniqueness check below passed whether or not the seeding was broken.
# Here ``OUT3`` is three collinear segments and ``OUT4`` a staircase, pad to pad.
# A whole-board pass leaves the ``--net OUT4`` re-run nothing to rewrite (the
# optimizer is at a fixed point after one pass), so the first pass filters to
# ``OUT3`` and the re-run to ``OUT4``, and each must mint track UUIDs of its own.
_TWO_NET_BOARD = """\
(kicad_pcb
\t(version 20240108)
\t(generator "test")
\t(general (thickness 1.6))
\t(paper "A4")
\t(layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
\t(net 0 "")
\t(net 2 "OUT3")
\t(net 3 "OUT4")
\t(gr_rect (start 0 0) (end 60 60) (stroke (width 0.1) (type default)) (fill none) (layer "Edge.Cuts") (uuid "11745e00-0000-4000-8000-000000000000"))
\t(footprint "Test:Pad" (layer "F.Cu") (uuid "11745e00-0000-4000-8000-000000000100") (at 10 10)
\t\t(pad "1" thru_hole circle (at 0 0) (size 1.6 1.6) (drill 0.8) (layers "*.Cu" "*.Mask") (net 2 "OUT3") (pintype "passive") (uuid "11745e00-0000-4000-8000-000000000101"))
\t)
\t(footprint "Test:Pad" (layer "F.Cu") (uuid "11745e00-0000-4000-8000-000000000200") (at 40 10)
\t\t(pad "1" thru_hole circle (at 0 0) (size 1.6 1.6) (drill 0.8) (layers "*.Cu" "*.Mask") (net 2 "OUT3") (pintype "passive") (uuid "11745e00-0000-4000-8000-000000000201"))
\t)
\t(footprint "Test:Pad" (layer "F.Cu") (uuid "11745e00-0000-4000-8000-000000000300") (at 10 30)
\t\t(pad "1" thru_hole circle (at 0 0) (size 1.6 1.6) (drill 0.8) (layers "*.Cu" "*.Mask") (net 3 "OUT4") (pintype "passive") (uuid "11745e00-0000-4000-8000-000000000301"))
\t)
\t(footprint "Test:Pad" (layer "F.Cu") (uuid "11745e00-0000-4000-8000-000000000400") (at 22 35)
\t\t(pad "1" thru_hole circle (at 0 0) (size 1.6 1.6) (drill 0.8) (layers "*.Cu" "*.Mask") (net 3 "OUT4") (pintype "passive") (uuid "11745e00-0000-4000-8000-000000000401"))
\t)
\t(segment (start 10 10) (end 20 10) (width 0.25) (layer "F.Cu") (net 2) (uuid "11745e00-0000-4000-8000-000000000501"))
\t(segment (start 20 10) (end 30 10) (width 0.25) (layer "F.Cu") (net 2) (uuid "11745e00-0000-4000-8000-000000000502"))
\t(segment (start 30 10) (end 40 10) (width 0.25) (layer "F.Cu") (net 2) (uuid "11745e00-0000-4000-8000-000000000503"))
\t(segment (start 10 30) (end 12 30) (width 0.25) (layer "F.Cu") (net 3) (uuid "11745e00-0000-4000-8000-000000000601"))
\t(segment (start 12 30) (end 13 31) (width 0.25) (layer "F.Cu") (net 3) (uuid "11745e00-0000-4000-8000-000000000602"))
\t(segment (start 13 31) (end 15 31) (width 0.25) (layer "F.Cu") (net 3) (uuid "11745e00-0000-4000-8000-000000000603"))
\t(segment (start 15 31) (end 16 32) (width 0.25) (layer "F.Cu") (net 3) (uuid "11745e00-0000-4000-8000-000000000604"))
\t(segment (start 16 32) (end 18 32) (width 0.25) (layer "F.Cu") (net 3) (uuid "11745e00-0000-4000-8000-000000000605"))
\t(segment (start 18 32) (end 18 35) (width 0.25) (layer "F.Cu") (net 3) (uuid "11745e00-0000-4000-8000-000000000606"))
\t(segment (start 18 35) (end 22 35) (width 0.25) (layer "F.Cu") (net 3) (uuid "11745e00-0000-4000-8000-000000000607"))
)
"""


#: The uuid of every ``(segment ...)`` block.  Scoped to tracks on purpose:
#: the post-write kicad-cli refill (#8286) gives footprint properties and
#: graphics UUIDs of their own, which say nothing about what the optimizer wrote.
_SEGMENT_UUID = re.compile(r'\(segment\b.*?\(uuid "?([0-9a-fA-F-]+)"?\)', re.S)


def _segment_uuids(path: Path) -> set[str]:
    return set(_SEGMENT_UUID.findall(path.read_text()))


def test_filtered_rerun_has_unique_uuids(tmp_path):
    """Issue #8297: a --net re-run on optimized output must not duplicate UUIDs."""
    board = tmp_path / "in.kicad_pcb"
    board.write_text(_TWO_NET_BOARD)
    first = tmp_path / "a.kicad_pcb"
    second = tmp_path / "b.kicad_pcb"
    _optimize(board, first, "--net", "OUT3")
    _optimize(first, second, "--net", "OUT4")
    # The uniqueness check can only catch a restarted UUID stream if the
    # re-run issues UUIDs of its own, so both passes must mint track UUIDs.
    assert _segment_uuids(first) - _segment_uuids(board), "the first pass rewrote no track"
    assert _segment_uuids(second) - _segment_uuids(first), "the --net re-run rewrote no track"
    uuids = _UUID.findall(second.read_text())
    assert uuids
    assert len(uuids) == len(set(uuids))
