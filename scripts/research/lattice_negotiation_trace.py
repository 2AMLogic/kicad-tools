#!/usr/bin/env python3
"""Per-pass trace of one lattice negotiation (Issue #11706).

``kct route --route-engine lattice`` negotiates every connection of a board
in up to 12 passes and reports only the best pass's tally and decline
census.  When a net is declined in every pass that census says *which* nets
lost, not what sealed them in: the route log cannot show that a shorter net
was routed first and walled a pad column, nor which resources the loser's
empty-board corridor shares with the winners.

This script runs the route **in-process** (``route_cmd._in_process_main``,
the entry the ``route_deadline`` worker calls) and appends single-ended search attempts, timings and optional copper to
a TSV. The router supplies each pass boundary and the selected outcome for
each searched connection. ``summarize`` tallies those outcomes per pass,
even when fallback tried the same connection more than once.  The router
restarts its pass counter whenever it re-negotiates the netset (a class-pad
growth round, a gateway retry), so the passes of one run are grouped into
negotiation rounds and each header shows the router's recorded iteration.

The trace also records empty-board corridor probes and searches outside
negotiation passes. Each ``trace`` invocation starts a new run in the file.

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
from contextlib import suppress
from dataclasses import dataclass, field

PROBE_CALLER = "_route_netset_once"
_OK = "ok"


@dataclass
class Search:
    """One search attempt or the selected outcome for a connection."""

    at: float
    net: str
    ends: str
    reason: str
    seconds: float
    segments: int
    vias: int
    kind: str
    geom: str = ""

    @property
    def label(self) -> str:
        return f"{self.net} {self.ends}"

    @property
    def ok(self) -> bool:
        return self.reason == _OK


@dataclass
class Pass:
    """Selected single-ended outcomes in one router pass.

    ``iteration`` is the router's own pass counter.  It restarts at 1 in each
    negotiation round, so it identifies a pass only together with its round.
    It is ``None`` for a pass whose ``PASS`` row was cut off before it.
    """

    at: float
    iteration: int | None
    searches: list[Search] = field(default_factory=list)
    complete: bool = False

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

    pathfinder = pfmod.LatticePathfinder
    original_route = pathfinder._route_impl
    original_search = pathfinder._search_single
    original_pass = pathfinder._trace_negotiation_pass
    attempts: dict[object, tuple[str, str, float]] = {}
    in_pass = False

    def write_row(event, *fields):
        row = (f"{time.monotonic():.3f}", event, *fields)
        out.write("\t".join(_tsv(value) for value in row) + "\n")
        out.flush()

    def record_search(kind, start, end, result, reason, elapsed):
        net = getattr(start, "net_name", "") or str(getattr(start, "net", ""))
        ends = f"{_pad_label(start)}->{_pad_label(end)}"
        geom = _format_geom(result) if result is not None and net in geom_nets else ""
        write_row(
            "SRCH",
            kind,
            net,
            ends,
            reason,
            f"{elapsed:.2f}",
            len(getattr(getattr(result, "route", None), "segments", ()) or ()),
            len(getattr(result, "via_points", ()) or ()),
            geom,
        )
        return net, ends

    def wrapped_route(self, start, end, net_class, **kwargs):
        caller = _caller_name()
        began = time.monotonic()
        result, reason = original_route(self, start, end, net_class, **kwargs)
        if caller != "_search_single":
            kind = "probe" if caller == PROBE_CALLER else "auxiliary"
            record_search(kind, start, end, result, reason, time.monotonic() - began)
        return result, reason

    def wrapped_search(self, item, **kwargs):
        began = time.monotonic()
        result, reason = original_search(self, item, **kwargs)
        elapsed = time.monotonic() - began
        key, start, end, _ = item
        kind = "pass" if in_pass else "auxiliary"
        net, ends = record_search(kind, start, end, result, reason, elapsed)
        if in_pass:
            first_net, first_ends, total = attempts.get(key, (net, ends, 0.0))
            attempts[key] = first_net, first_ends, total + elapsed
        return result, reason

    def observe_pass(self, iteration, outcome=None):
        nonlocal in_pass
        if outcome is None:
            attempts.clear()
            in_pass = True
            write_row("PASS", iteration)
            return
        in_pass = False
        routes, reasons = outcome
        for key, (net, ends, elapsed) in attempts.items():
            if key in routes:
                reason = _OK
            elif key in reasons:
                reason = reasons[key]
            else:
                # Some trial searches belong to discarded alternatives.
                continue
            write_row("RESULT", "pass", net, ends, reason, f"{elapsed:.2f}", 0, 0)
        write_row("PASS-END", iteration)

    write_row("RUN")
    pathfinder._route_impl = wrapped_route  # type: ignore[method-assign]
    pathfinder._search_single = wrapped_search  # type: ignore[method-assign]
    pathfinder._trace_negotiation_pass = observe_pass  # type: ignore[method-assign]
    try:
        code = _in_process_main(argv)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else int(exc.code is not None)
        with suppress(Exception):
            write_row("EXIT", code)
        raise
    except BaseException as exc:
        with suppress(Exception):
            write_row("ERROR", type(exc).__name__)
        raise
    else:
        write_row("EXIT", code)
        return int(code)
    finally:
        pathfinder._route_impl = original_route  # type: ignore[method-assign]
        pathfinder._search_single = original_search  # type: ignore[method-assign]
        pathfinder._trace_negotiation_pass = original_pass  # type: ignore[method-assign]


def _parse_search(cols: list[str]) -> Search:
    return Search(
        at=float(cols[0]),
        net=cols[3],
        ends=cols[4],
        reason=cols[5],
        seconds=float(cols[6]),
        segments=int(cols[7]),
        vias=int(cols[8]),
        kind=cols[2],
        geom=cols[9] if len(cols) > 9 else "",
    )


def _parse_iteration(cols: list[str]) -> int | None:
    """The pass's recorded iteration, or ``None`` for a row cut off before it."""
    if len(cols) < 3 or not cols[2]:
        return None
    return int(cols[2])


def parse_trace(text: str) -> list[list[Pass]]:
    """Read explicitly delimited runs and passes in trace order."""
    runs: list[list[Pass]] = []
    current: Pass | None = None
    for line in text.splitlines():
        cols = line.split("\t")
        if len(cols) < 2:
            continue
        event = cols[1]
        if event == "RUN":
            runs.append([])
            current = None
        elif event == "PASS" and runs:
            current = Pass(at=float(cols[0]), iteration=_parse_iteration(cols))
            runs[-1].append(current)
        elif event == "RESULT" and current is not None and len(cols) >= 9:
            current.searches.append(_parse_search(cols))
        elif event == "PASS-END" and current is not None:
            current.complete = True
            current = None
        elif event in {"EXIT", "ERROR"}:
            current = None
        elif event == "SRCH" and not runs:
            raise ValueError("trace lacks explicit pass boundaries; record it again")
    return runs


def parse_probes(text: str) -> OrderedDict[str, list[Search]]:
    """The empty-board probes by connection label, in trace order."""
    probes: OrderedDict[str, list[Search]] = OrderedDict()
    for line in text.splitlines():
        cols = line.split("\t")
        if len(cols) >= 9 and cols[1:3] == ["SRCH", "probe"]:
            search = _parse_search(cols)
            probes.setdefault(search.label, []).append(search)
    return probes


def split_rounds(passes: list[Pass]) -> list[list[Pass]]:
    """Group a run's passes into negotiation rounds, in trace order.

    Each ``route_netset`` negotiation restarts the router's iteration counter
    at 1 (class-pad growth and gateway retries re-negotiate the whole netset),
    so a recorded iteration that does not increase starts a new round.  A pass
    whose iteration was not recorded stays in the round it follows.
    """
    rounds: list[list[Pass]] = []
    for p in passes:
        previous = rounds[-1][-1].iteration if rounds else None
        resets = p.iteration is not None and previous is not None and p.iteration <= previous
        if not rounds or resets:
            rounds.append([])
        rounds[-1].append(p)
    return rounds


def format_summary(passes: list[Pass], watch: frozenset[str] = frozenset()) -> str:
    """One header per round and pass, then the pass's declines (`*` marks a watched net).

    A pass keeps its run-wide sequence number; its header also shows the
    router's recorded iteration, which restarts at 1 in every round.  A pass
    whose row was cut off before its iteration shows none and is reported
    incomplete.
    """
    if not passes:
        return "no pass searches in trace\n"
    rounds = split_rounds(passes)
    plural = "s" if len(rounds) > 1 else ""
    lines = [f"negotiation passes: {len(passes)} total across {len(rounds)} round{plural}"]
    t0 = passes[0].at
    n = 0
    for number, round_ in enumerate(rounds, 1):
        count = len(round_)
        lines.append(f"round {number}: {count} pass{'es' if count > 1 else ''}")
        for p in round_:
            n += 1
            header = f"pass {n:2d} @+{p.at - t0:5.0f}s: "
            if p.iteration is not None:
                header += f"iteration {p.iteration}: "
            if not p.complete:
                lines.append(header + "outcomes incomplete")
                continue
            lines.append(
                header + f"ok={len(p.ok):3d} fail={len(p.failed):2d} time={p.seconds:4.0f}s "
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
    try:
        runs = parse_trace(text)
    except ValueError as exc:
        parser.error(str(exc))
    for number, passes in enumerate(runs or [[]], 1):
        if len(runs) > 1:
            print(f"run {number}")
        sys.stdout.write(format_summary(passes, _nets(opts.watch)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
