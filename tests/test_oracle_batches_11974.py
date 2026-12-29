"""The oracle loop keeps closed pour links when ``--timeout`` cuts it (#11974).

On the dense lattice fixture one closer attempt welds 420 pads and takes about
15 minutes, is judged by one DRC at the end, and was always cut with nothing
kept.  A loop that cannot fit the attempt now closes the links in batches, each
judged by the same gates and checkpointed.
"""

from __future__ import annotations

import sys
import time
from collections.abc import Sequence
from pathlib import Path

import pytest

from kicad_tools.drc.geometric import GeometricDRCResult
from kicad_tools.drc.violation import DRCViolation, Location, Severity, ViolationType
from kicad_tools.router import oracle_completion as oc

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX thread signals")

#: How long a stubbed batch runs if nothing interrupts it.
_OVERRUN_S = 40.0
#: Far above what the fake batches need, far below ``_OVERRUN_S``.
_LIMIT_S = 4.0
_LINKS = 40


def _link(ref: str, net: str = "GND", x: float = 10.0) -> DRCViolation:
    return DRCViolation(
        type=ViolationType.UNCONNECTED_ITEMS,
        type_str="unconnected_items",
        severity=Severity.ERROR,
        message="Missing connection between items",
        locations=[Location(x, 5.0), Location(x, 6.0)],
        items=[f"Pad 1 [{net}] of {ref} on F.Cu", f"Zone [{net}] on In1.Cu"],
    )


class BatchBoard:
    """The board file lists the closed refs; also the closer under test."""

    def __init__(self, tmp_path: Path, links: int = _LINKS):
        self.path = tmp_path / "b.kicad_pcb"
        self.path.write_text("")
        self.refs = [f"C{i + 1}" for i in range(links)]
        self.batches: list[list[str]] = []
        self.full_attempts = 0
        #: Refs no attempt can close.
        self.stuck: set[str] = set()
        #: Batch number (from 1) that writes copper and then hangs.
        self.hang_at: int | None = None

    def closed(self) -> list[str]:
        return self.path.read_text().split()

    def oracle(self, _path: Path) -> GeometricDRCResult:
        done = set(self.closed())
        return GeometricDRCResult(
            ran=True,
            unconnected_items=[
                _link(ref, x=10.0 + i) for i, ref in enumerate(self.refs) if ref not in done
            ],
        )

    def _close(self, links: Sequence[oc.OracleLink]) -> oc.ClosureAttempt:
        refs = [lk.a.ref for lk in links if lk.a.ref not in self.stuck]
        self.path.write_text(" ".join([*self.closed(), *refs]))
        return oc.ClosureAttempt(applied=len(refs))

    def __call__(self, _path, links, _banned) -> oc.ClosureAttempt:
        self.full_attempts += 1
        return self._close(links)

    def batch_links(self, _path, links):
        return list(links)

    def close_batch(self, _path, batch, _banned) -> oc.ClosureAttempt:
        self.batches.append([lk.a.ref for lk in batch])
        if len(self.batches) == self.hang_at:
            self.path.write_text("unjudged copper")
            time.sleep(_OVERRUN_S)
        return self._close(batch)

    def run(self, **kwargs) -> oc.OracleCompletionResult:
        kwargs.setdefault("closer", self)
        kwargs.setdefault("hard_limit_s", _LIMIT_S)
        return oc.run_oracle_completion(self.path, oracle=self.oracle, nets={"GND"}, **kwargs)


def test_cut_keeps_the_judged_batches_and_no_unjudged_copper(tmp_path):
    board = BatchBoard(tmp_path)
    board.hang_at = 3
    started = time.monotonic()
    res = board.run()

    assert time.monotonic() - started < _OVERRUN_S / 2
    first, second = board.batches[0], board.batches[1]
    assert len(first) == oc.ORACLE_BATCH_FIRST
    assert board.closed() == first + second
    assert res.stop_reason == oc.STOP_DEADLINE
    assert res.initial_links == _LINKS
    assert res.final_links == _LINKS - len(first) - len(second)
    assert [r.kept for r in res.rounds] == [True, True]
    assert board.full_attempts == 0


def test_batches_do_not_spend_the_round_budget(tmp_path):
    board = BatchBoard(tmp_path)
    res = board.run(max_rounds=1)

    assert res.stop_reason == oc.STOP_CONVERGED
    assert len(board.batches) > 1
    assert board.closed() == [ref for batch in board.batches for ref in batch]


def test_batch_that_closes_nothing_is_skipped_once(tmp_path):
    board = BatchBoard(tmp_path)
    # The whole first batch is unclosable: that must not end the loop.
    board.stuck = {f"C{i + 1}" for i in range(oc.ORACLE_BATCH_FIRST)}
    res = board.run()

    batched = [ref for batch in board.batches for ref in batch]
    assert sorted(batched) == sorted(board.refs), "every link is batched exactly once"
    assert set(board.closed()) == set(board.refs) - board.stuck
    assert res.final_links == len(board.stuck)
    # One ordinary round takes what is left, then the loop ends.
    assert board.full_attempts == 1
    assert res.stop_reason == oc.STOP_NO_CLOSER


@pytest.mark.parametrize("hard_limit_s", [None, _LINKS * oc.ORACLE_BATCH_SECONDS_PER_LINK * 10])
def test_no_batches_when_one_attempt_fits(tmp_path, hard_limit_s):
    board = BatchBoard(tmp_path)
    res = board.run(hard_limit_s=hard_limit_s)

    assert res.stop_reason == oc.STOP_CONVERGED
    assert board.batches == []
    assert board.full_attempts == 1


def test_batch_that_raises_drc_is_restored_and_skipped(tmp_path):
    board = BatchBoard(tmp_path)
    bad = board.refs[0]

    def oracle(path):
        geo = BatchBoard.oracle(board, path)
        geo.error_count = 1 if bad in board.closed() else 0
        return geo

    board.oracle = oracle
    res = board.run(max_rounds=1)

    assert bad not in board.closed()
    assert not res.rounds[0].kept
    assert any(r.kept for r in res.rounds[1:])


# ---------------------------------------------------------------------------
# KiCad's capped unconnected report
# ---------------------------------------------------------------------------


def _capped_run(tmp_path: Path, monkeypatch, *, rows: int, zoned: set[str]):
    """Close one GND link while the report gains a row on the net ``SIG``."""
    pcb = tmp_path / "b.kicad_pcb"
    pcb.write_text("open")
    monkeypatch.setattr(oc, "_zone_nets", lambda _path: zoned)

    def oracle(path):
        done = path.read_text() == "closed"
        gnd = [] if done else [_link("C1")]
        signal = [_link("R1", "SIG")] * (rows - len(gnd))
        return GeometricDRCResult(ran=True, unconnected_items=gnd + signal)

    def closer(path, _links, _banned):
        path.write_text("closed")
        return oc.ClosureAttempt(applied=1)

    return oc.run_oracle_completion(pcb, oracle=oracle, closer=closer, nets={"GND"}), pcb


def test_row_revealed_by_the_report_cap_is_not_a_cut(tmp_path, monkeypatch):
    res, pcb = _capped_run(
        tmp_path, monkeypatch, rows=oc.KICAD_UNCONNECTED_REPORT_LIMIT, zoned={"GND"}
    )
    assert res.stop_reason == oc.STOP_CONVERGED
    assert pcb.read_text() == "closed"


@pytest.mark.parametrize(
    ("rows", "zoned"),
    [
        (oc.KICAD_UNCONNECTED_REPORT_LIMIT, {"GND", "SIG"}),  # a pour can be cut
        (oc.KICAD_UNCONNECTED_REPORT_LIMIT - 1, {"GND"}),  # complete report
    ],
)
def test_other_rises_are_still_gated(tmp_path, monkeypatch, rows, zoned):
    res, pcb = _capped_run(tmp_path, monkeypatch, rows=rows, zoned=zoned)
    assert res.stop_reason == oc.STOP_NO_PROGRESS
    assert pcb.read_text() == "open"


# ---------------------------------------------------------------------------
# PourLinkCloser's batch order
# ---------------------------------------------------------------------------


def _footprint(ref: str, x: float, size: float) -> str:
    return (
        f'  (footprint "T:{ref}" (layer "F.Cu") (at {x} 10)\n'
        f'    (property "Reference" "{ref}" (at 0 0) (layer "F.SilkS"))\n'
        f'    (pad "1" smd rect (at 0 0) (size {size} 1.5) (layers "F.Cu") (net 1 "GND")))\n'
    )


def test_batch_links_puts_pads_the_stub_fits_first(tmp_path):
    pcb = tmp_path / "pads.kicad_pcb"
    pcb.write_text(
        '(kicad_pcb (version 20241229) (generator "test")\n'
        '  (net 0 "") (net 1 "GND")\n'
        + _footprint("C1", 10, 0.6)
        + _footprint("U1", 20, 0.25)
        + _footprint("C2", 30, 0.6)
        + _footprint("U2", 40, 0.25)
        + '  (zone (net 1) (net_name "GND") (layers "B.Cu" "In1.Cu"))\n)\n'
    )
    closer = oc.PourLinkCloser(
        via_size=0.6, via_drill=0.3, clearance=0.15, trace_width=0.5, canonical_clusters=False
    )
    links = oc.links_from_violations([_link(ref) for ref in ("U1", "C2", "U2", "C1")])

    assert [lk.a.ref for lk in closer.batch_links(pcb, links)] == ["C1", "C2", "U1", "U2"]
    # A multi-layer pour counts as a zone net.
    assert oc._zone_nets(pcb) == {"GND"}
