"""Vendored copies of this repository's past file contents (Issue #11897).

CI checks out a blobless partial clone (#11358): every commit and tree, but
file contents for HEAD only.  A test that read an old file with ``git show
<rev>:<path>`` therefore downloaded its blob *while pytest ran*, and a DNS
failure at that moment failed five tests on ``main`` (run 51653615146); a
control that skipped on any git failure would have hidden the same outage.
The snapshots such tests reconstruct the past from are kept here instead,
byte for byte, and ``tests/conftest.py`` refuses lazy fetches so a new read
of history fails where it happens.

Each entry carries the git blob object id that ``git rev-parse <rev>:<path>``
prints without downloading anything (commits and trees are always local), so
a copy stays bound to its revision; ``tests/test_historical_fixtures.py``
checks that binding.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

FIXTURES = Path(__file__).parent / "fixtures"

#: ``(revision, path)`` of a past file -> (vendored copy, git blob object id).
HISTORICAL_BLOBS: dict[tuple[str, str], tuple[str, str]] = {
    (
        "8148a4d88",
        "boards/07-matchgroup-test/real_design/authored-source/sdram_demo.kicad_pcb",
    ): ("board07_pre8603_authored_source.kicad_pcb", "998f1514d1dbb4b68b82b110fe103c9898a5381f"),
    (
        "8148a4d88",
        "boards/07-matchgroup-test/real_design/reviewed-routing/sdram_demo.kicad_pcb",
    ): ("board07_pre8603_reviewed_routing.kicad_pcb", "8a3d1d0290f7c26ac1407ac68ce54d0b437cb6a9"),
    (
        "b0a248c9e",
        "boards/04-stm32-devboard/output/stm32_devboard_routed.kicad_pcb",
    ): (
        "board04_unrepaired_10664_stm32_devboard_routed.kicad_pcb",
        "6d71b44d6363f47f1f27077f0e9645c8f5474049",
    ),
}


def _blob_id(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def historical_blob(revision: str, path: str) -> bytes:
    """The bytes ``revision:path`` held, read from the vendored copy.

    Fails naming the revision and path when no copy is recorded, its file is
    gone or its bytes are not the recorded blob: a test that needs history
    never skips and never falls back to git.
    """
    try:
        name, blob_id = HISTORICAL_BLOBS[(revision, path)]
    except KeyError:
        raise KeyError(
            f"{revision}:{path} has no vendored copy; add one under {FIXTURES} "
            "(Issue #11897): tests never read this repository's history"
        ) from None
    source = FIXTURES / name
    try:
        data = source.read_bytes()
    except FileNotFoundError as missing:
        raise FileNotFoundError(
            f"{revision}:{path}: vendored copy {source} is missing (Issue #11897)"
        ) from missing
    if _blob_id(data) != blob_id:
        raise ValueError(
            f"{revision}:{path}: vendored copy {source} is not git blob {blob_id} (Issue #11897)"
        )
    return data
