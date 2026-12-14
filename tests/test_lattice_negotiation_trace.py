"""``scripts/research/lattice_negotiation_trace.py`` trace parsing and summary (Issue #11706)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "research" / "lattice_negotiation_trace.py"


def _load():
    spec = importlib.util.spec_from_file_location("lattice_negotiation_trace_under_test", SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


lnt = _load()


def _line(t: float, kind: str, net: str, ends: str, reason: str, secs: str, geom: str = "") -> str:
    return f"{t:.3f}\tSRCH\t{kind}\t{net}\t{ends}\t{reason}\t{secs}\t4\t0\t{geom}\n"


TRACE = "".join(
    [
        _line(1.0, "pass", "A", "U1.1->R1.1", "ok", "0.03"),
        _line(1.1, "pass", "B", "U2.5->J2.1", "no-path-layer-constrained", "0.10"),
        _line(1.2, "probe", "B", "U2.5->J2.1", "ok", "0.20"),
        _line(1.5, "pass", "A", "U1.1->R1.1", "ok", "0.03"),
        _line(1.6, "pass", "B", "U2.5->J2.1", "ok", "0.40", "L0:(1.00,2.00),(3.00,4.00) | V:"),
        "9.0\tEXIT\t0\n",
    ]
)


def test_parse_trace_splits_passes_on_the_recurring_first_connection():
    passes = lnt.parse_trace(TRACE)
    assert len(passes) == 2
    assert [s.label for s in passes[0].searches] == ["A U1.1->R1.1", "B U2.5->J2.1"]
    assert [s.reason for s in passes[1].searches] == ["ok", "ok"]


def test_parse_trace_keeps_probes_out_of_the_passes():
    passes = lnt.parse_trace(TRACE)
    assert all(s.kind == "pass" for p in passes for s in p.searches)
    assert sum(s.seconds for s in passes[0].searches) == 0.03 + 0.10


def test_parse_probes_lists_each_empty_board_probe_in_order():
    probes = lnt.parse_probes(TRACE)
    assert list(probes) == ["B U2.5->J2.1"]
    assert probes["B U2.5->J2.1"][0].ok
    assert probes["B U2.5->J2.1"][0].kind == "probe"


def test_pass_tallies_separate_routed_from_declined_searches():
    first, second = lnt.parse_trace(TRACE)
    assert [s.net for s in first.ok] == ["A"]
    assert [s.reason for s in first.failed] == ["no-path-layer-constrained"]
    assert first.failed_seconds == 0.10
    assert second.failed == []
    assert second.searches[-1].geom.startswith("L0:(1.00,2.00)")


def test_format_summary_marks_watched_nets_and_times_failing_searches():
    text = lnt.format_summary(lnt.parse_trace(TRACE), frozenset({"B"}))
    lines = text.splitlines()
    assert lines[0] == "negotiation passes: 2"
    assert lines[1] == "pass  1 @+    0s: ok=  1 fail= 1 time=   0s (failing   0s)"
    assert "B U2.5->J2.1" in lines[2] and lines[2].lstrip().startswith("*")
    assert lines[3].startswith("pass  2 @+") and lines[3].endswith(
        "ok=  2 fail= 0 time=   0s (failing   0s)"
    )


def test_format_summary_on_an_empty_trace_says_so():
    assert lnt.format_summary([]) == "no pass searches in trace\n"
