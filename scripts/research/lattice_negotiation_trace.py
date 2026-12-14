#!/usr/bin/env python3
"""Per-pass trace of one lattice negotiation (Issue #11706).

``kct route --route-engine lattice`` negotiates every connection of a board
in up to 12 passes and reports only the best pass's tally and decline
census.  When a net is declined in every pass that census says *which* nets
lost, not what sealed them in: the route log cannot show that a shorter net
was routed first and walled a pad column, nor which resources the loser's
empty-board corridor shares with the winners.

This script runs the route **in-process** (``route_cmd._in_process_main``,
the entry the ``route_deadline`` worker calls) with
``LatticePathfinder._route_impl`` wrapped, and appends one TSV line per
search: the pass, the net, the two pads, the decline reason or ``ok``, the
seconds the search took, and -- for nets named with ``--geom`` -- the copper
it found.  ``summarize`` renders the per-pass table.

The empty-board "desired corridor" probe that follows a failed connection
is recorded too, with ``probe`` as its kind, so a net can be read as
"routable alone" (its probe succeeds) against "routable in this pass" (its
search declines).  The pass count is the caller's: a pass starts when the
first connection of the previous pass is searched again.

Research-only: not wired into CI.  It routes a *copy* of the input -- keep
the output outside ``boards/``.  The run lock and wall-clock supervisor are
bypassed, so do not point it at an output another route holds.

Usage (from a worktree with the C++ backend built)::

    uv run python scripts/research/lattice_negotiation_trace.py trace \\
        --out /tmp/b05/trace.tsv --geom PHASE_A,PHASE_B,VM -- \\
        /tmp/b05/bldc_controller.kicad_pcb -o /tmp/b05/out.kicad_pcb \\
        --route-engine lattice --layers 4 --no-auto-layers --seed 42 --no-cache

    uv run python scripts/research/lattice_negotiation_trace.py summarize \\
        /tmp/b05/trace.tsv --watch PHASE_A,PHASE_B,PHASE_C

Everything after ``--`` is ``kct route`` argv without the ``route`` word.
"""

from __future__ import annotations

import argparse
import sys
import time
from collections import OrderedDict
from dataclasses import dataclass, field

PROBE_CALLER = "_route_netset_once"
_OK = "ok"


@dataclass
class Search:
    """One ``_route_impl`` call: a pass search or an empty-board probe."""

    at: float
    net: str
    ends: str
    reason: str
    seconds: float
    segments: int
    vias: int
    kind: str  # ``pass`` or ``probe``
    geom: str = ""

    @property
    def label(self) -> str:
        return f"{self.net} {self.ends}"

    @property
    def ok(self) -> bool:
        return self.reason == _OK


@dataclass
class Pass:
    """The pass searches between two restarts of the connection order."""

    searches: list[Search] = field(default_factory=list)

    @property
    def ok(self) -> list[Search]:
        return [s for s in self.searches if s.ok]

    @property
    def failed(self) -> list[Search]:
        return [s for s in self.searches if not s.ok]

    @property
    def seconds(self) -> float:
        return sum(s.seconds for s in self.searches)

    @property
    def failed_seconds(self) -> float:
        return sum(s.seconds for s in self.failed)


def _pad_label(pad: object) -> str:
    return f"{getattr(pad, 'ref', '?')}.{getattr(pad, 'pin', '?')}"


def _caller_name() -> str:
    frame = sys._getframe(2)
    return frame.f_code.co_name


def _format_geom(result: object) -> str:
    def pts(points) -> str:
        return ",".join(f"({q[0]:.2f},{q[1]:.2f})" for q in points)

    parts = [f"L{run[0]}:{pts(run[1])}" for run in getattr(result, "runs", ())]
    parts.append(f"V:{pts(getattr(result, 'via_points', ()) or ())}")
    return " | ".join(parts)


def _tsv(value: object) -> str:
    return str(value).replace("\t", " ").replace("\n", " ")


def record_trace(out, argv: list[str], geom_nets: frozenset[str]) -> int:
    """Run ``argv`` in-process with every lattice search appended to ``out``.

    ``argv`` is ``kct route`` argv without the ``route`` word (the worker's
    argv).  Returns the route's exit code.
    """
    from kicad_tools.cli.route_cmd import _in_process_main
    from kicad_tools.router.lattice import pathfinder as pfmod

    original = pfmod.LatticePathfinder._route_impl

    def wrapped(self, start, end, net_class, **kwargs):
        caller = _caller_name()
        t0 = time.monotonic()
        result, reason = original(self, start, end, net_class, **kwargs)
        dt = time.monotonic() - t0
        net = getattr(start, "net_name", "") or str(getattr(start, "net", ""))
        geom = _format_geom(result) if result is not None and net in geom_nets else ""
        out.write(
            "\t".join(
                _tsv(v)
                for v in (
                    f"{time.monotonic():.3f}",
                    "SRCH",
                    "probe" if caller == PROBE_CALLER else "pass",
                    net,
                    f"{_pad_label(start)}->{_pad_label(end)}",
                    reason,
                    f"{dt:.2f}",
                    len(getattr(getattr(result, "route", None), "segments", ()) or ()),
                    len(getattr(result, "via_points", ()) or ()),
                    geom,
                )
            )
            + "\n"
        )
        out.flush()
        return result, reason

    pfmod.LatticePathfinder._route_impl = wrapped  # type: ignore[method-assign]
    try:
        code = _in_process_main(argv)
    finally:
        pfmod.LatticePathfinder._route_impl = original  # type: ignore[method-assign]
        out.write(f"{time.monotonic():.3f}\tEXIT\t{code}\n")
        out.flush()
    return int(code)


def parse_trace(text: str) -> list[Pass]:
    """Group the ``SRCH ... pass`` lines of a trace into passes.

    A pass starts when the first connection searched in the previous pass is
    searched again; probes (``kind == "probe"``) never start or extend a pass.
    """
    passes: list[Pass] = []
    first: str | None = None
    for line in text.splitlines():
        cols = line.split("\t")
        if len(cols) < 9 or cols[1] != "SRCH" or cols[2] != "pass":
            continue
        search = Search(
            at=float(cols[0]),
            net=cols[3],
            ends=cols[4],
            reason=cols[5],
            seconds=float(cols[6]),
            segments=int(cols[7]),
            vias=int(cols[8]),
            kind="pass",
            geom=cols[9] if len(cols) > 9 else "",
        )
        if first is None:
            first = search.label
        if search.label == first or not passes:
            passes.append(Pass())
        passes[-1].searches.append(search)
    return passes


def parse_probes(text: str) -> OrderedDict[str, list[Search]]:
    """The empty-board probes by connection label, in trace order."""
    probes: OrderedDict[str, list[Search]] = OrderedDict()
    for line in text.splitlines():
        cols = line.split("\t")
        if len(cols) < 9 or cols[1] != "SRCH" or cols[2] != "probe":
            continue
        search = Search(
            at=float(cols[0]),
            net=cols[3],
            ends=cols[4],
            reason=cols[5],
            seconds=float(cols[6]),
            segments=int(cols[7]),
            vias=int(cols[8]),
            kind="probe",
            geom=cols[9] if len(cols) > 9 else "",
        )
        probes.setdefault(search.label, []).append(search)
    return probes


def format_summary(passes: list[Pass], watch: frozenset[str] = frozenset()) -> str:
    """One header line per pass, then its declines (``*`` marks a watched net)."""
    if not passes:
        return "no pass searches in trace\n"
    lines = [f"negotiation passes: {len(passes)}"]
    t0 = passes[0].searches[0].at
    for n, p in enumerate(passes, 1):
        lines.append(
            f"pass {n:2d} @+{p.searches[0].at - t0:5.0f}s: ok={len(p.ok):3d} "
            f"fail={len(p.failed):2d} time={p.seconds:4.0f}s "
            f"(failing {p.failed_seconds:3.0f}s)"
        )
        for s in p.failed:
            mark = "*" if s.net in watch else " "
            lines.append(f"      {mark} {s.label:40s} {s.reason:32s} {s.seconds:5.1f}s")
    return "\n".join(lines) + "\n"


def _nets(value: str | None) -> frozenset[str]:
    return frozenset(n.strip() for n in (value or "").split(",") if n.strip())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    trace = sub.add_parser("trace", help="run one route in-process and record every search")
    trace.add_argument("--out", required=True, help="TSV path to append to")
    trace.add_argument("--geom", default="", help="comma-separated nets whose copper is recorded")
    route = sub.add_parser("summarize", help="render the per-pass table of a trace")
    route.add_argument("tsv")
    route.add_argument("--watch", default="", help="comma-separated nets to mark")
    opts, rest = parser.parse_known_args(argv)
    if opts.command == "trace":
        if rest[:1] == ["--"]:
            rest = rest[1:]
        with open(opts.out, "a") as out:
            return record_trace(out, rest, _nets(opts.geom))
    with open(opts.tsv) as fh:
        text = fh.read()
    sys.stdout.write(format_summary(parse_trace(text), _nets(opts.watch)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
