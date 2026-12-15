"""``scripts/research/lattice_negotiation_trace.py`` trace parsing and summary (Issue #11706)."""

from __future__ import annotations

import importlib.util
import sys
from io import StringIO
from pathlib import Path

import pytest

from kicad_tools.cli import route_cmd
from kicad_tools.router.lattice.pathfinder import LatticePathfinder, _RouteResult
from tests.test_lattice_fallback_partner_6703 import _walled_pair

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


TRACE = """\
1.0	RUN
1.0	PASS	1
1.1	RESULT	pass	A	U1.1->R1.1	ok	0.03	0	0
1.1	RESULT	pass	B	U2.5->J2.1	no-path-layer-constrained	0.10	0	0
1.1	PASS-END	1
1.2	SRCH	probe	B	U2.5->J2.1	ok	0.20	4	0	L0:(1.00,2.00),(3.00,4.00) | V:
1.5	PASS	2
1.6	RESULT	pass	B	U2.5->J2.1	ok	0.40	0	0
1.6	RESULT	pass	A	U1.1->R1.1	ok	0.03	0	0
1.6	PASS-END	2
9.0	EXIT	0
"""

RESET_TRACE = """\
1.0	RUN
1.0	PASS	1
1.1	RESULT	pass	A	U1.1->R1.1	ok	0.03	0	0
1.1	RESULT	pass	B	U2.5->J2.1	no-path-layer-constrained	0.10	0	0
1.1	PASS-END	1
1.2	SRCH	probe	B	U2.5->J2.1	ok	0.20	4	0	L0:(1.00,2.00),(3.00,4.00) | V:
2.0	PASS	2
2.1	RESULT	pass	B	U2.5->J2.1	no-path-layer-constrained	0.40	0	0
2.1	RESULT	pass	A	U1.1->R1.1	ok	0.03	0	0
2.1	PASS-END	2
4.0	PASS	1
4.1	RESULT	pass	B	U2.5->J2.1	ok	0.25	0	0
4.1	RESULT	pass	A	U1.1->R1.1	ok	0.03	0	0
4.1	PASS-END	1
9.0	EXIT	0
"""


def test_parse_trace_uses_explicit_passes_when_search_order_changes():
    (passes,) = lnt.parse_trace(TRACE)
    assert len(passes) == 2
    assert [s.label for s in passes[0].searches] == ["A U1.1->R1.1", "B U2.5->J2.1"]
    assert [s.net for s in passes[1].searches] == ["B", "A"]
    assert [s.reason for s in passes[1].searches] == ["ok", "ok"]


def test_parse_trace_keeps_probes_out_of_the_passes():
    (passes,) = lnt.parse_trace(TRACE)
    assert all(s.kind == "pass" for p in passes for s in p.searches)
    assert passes[0].seconds == 0.03 + 0.10


def test_parse_probes_lists_each_empty_board_probe_in_order():
    probes = lnt.parse_probes(TRACE)
    assert list(probes) == ["B U2.5->J2.1"]
    (probe,) = probes["B U2.5->J2.1"]
    assert probe.ok
    assert probe.kind == "probe"
    assert probe.geom.startswith("L0:(1.00,2.00)")


def test_pass_tallies_separate_routed_from_declined_searches():
    ((first, second),) = lnt.parse_trace(TRACE)
    assert [s.net for s in first.ok] == ["A"]
    assert [s.reason for s in first.failed] == ["no-path-layer-constrained"]
    assert first.failed_seconds == 0.10
    assert second.failed == []


def test_parse_trace_keeps_the_router_iteration_of_each_pass():
    (passes,) = lnt.parse_trace(RESET_TRACE)
    assert [p.iteration for p in passes] == [1, 2, 1]
    assert all(p.complete for p in passes)
    assert all(s.kind == "pass" for p in passes for s in p.searches)


def test_split_rounds_starts_a_round_where_the_iteration_resets():
    (single,) = lnt.parse_trace(TRACE)
    assert [[p.iteration for p in r] for r in lnt.split_rounds(single)] == [[1, 2]]
    (reset,) = lnt.parse_trace(RESET_TRACE)
    rounds = lnt.split_rounds(reset)
    assert [[p.iteration for p in r] for r in rounds] == [[1, 2], [1]]
    assert [[s.label for s in p.searches] for r in rounds for p in r] == [
        ["A U1.1->R1.1", "B U2.5->J2.1"],
        ["B U2.5->J2.1", "A U1.1->R1.1"],
        ["B U2.5->J2.1", "A U1.1->R1.1"],
    ]


def test_format_summary_shows_each_recorded_iteration_and_labels_the_total_across_rounds():
    (passes,) = lnt.parse_trace(RESET_TRACE)
    lines = lnt.format_summary(passes).splitlines()
    assert lines[0] == "negotiation passes: 3 total across 2 rounds"
    assert "round 1: 2 passes" in lines and "round 2: 1 pass" in lines
    headers = [line for line in lines if line.startswith("pass ")]
    assert [line.split(": ")[1] for line in headers] == [
        "iteration 1",
        "iteration 2",
        "iteration 1",
    ]
    assert headers[0].endswith("ok=  1 fail= 1 time=   0s (failing   0s)")
    assert headers[1].endswith("ok=  1 fail= 1 time=   0s (failing   0s)")
    assert headers[2].startswith("pass  3 @+") and headers[2].endswith(
        "ok=  2 fail= 0 time=   0s (failing   0s)"
    )
    order = [
        lines.index(line)
        for line in ("round 1: 2 passes", *headers[:2], "round 2: 1 pass", headers[2])
    ]
    assert order == sorted(order)


def test_format_summary_keeps_watched_marks_and_timings_across_the_round_reset():
    (passes,) = lnt.parse_trace(RESET_TRACE)
    lines = lnt.format_summary(passes, frozenset({"B"})).splitlines()
    assert len(lines) == 8
    assert lines[2].startswith("pass  1 @+    0s: iteration 1:")
    assert lines[3].lstrip().startswith("*") and lines[3].rstrip().endswith("0.1s")
    assert lines[4].startswith("pass  2 @+    1s: iteration 2:")
    assert lines[5].lstrip().startswith("*") and lines[5].rstrip().endswith("0.4s")
    assert lines[6] == "round 2: 1 pass"
    assert lines[7].startswith("pass  3 @+    3s: iteration 1: ok=  2 fail= 0")


def test_incomplete_pass_in_a_later_round_reports_under_its_round():
    (passes,) = lnt.parse_trace(
        "1.0\tRUN\n1.0\tPASS\t1\n1.1\tPASS-END\t1\n2.0\tPASS\t1\n2.1\tERROR\tRuntimeError\n"
    )
    lines = lnt.format_summary(passes).splitlines()
    assert lines == [
        "negotiation passes: 2 total across 2 rounds",
        "round 1: 1 pass",
        "pass  1 @+    0s: iteration 1: ok=  0 fail= 0 time=   0s (failing   0s)",
        "round 2: 1 pass",
        "pass  2 @+    1s: iteration 1: outcomes incomplete",
    ]


TRUNCATED_TRACE = "1.0\tRUN\n1.0\tPASS\t1\n1.1\tPASS-END\t1\n2.0\tPASS"


def test_parse_trace_reports_a_final_pass_row_cut_before_its_iteration():
    (first, last) = lnt.parse_trace(TRUNCATED_TRACE)[0]
    assert first.complete and first.iteration == 1
    assert not last.complete and last.iteration is None and last.searches == []
    ((kept, cut),) = lnt.split_rounds([first, last])
    assert kept is first and cut is last
    assert lnt.format_summary([last]).splitlines() == [
        "negotiation passes: 1 total across 1 round",
        "round 1: 1 pass",
        "pass  1 @+    0s: outcomes incomplete",
    ]


def test_truncated_final_pass_keeps_the_rounds_and_iterations_of_completed_passes():
    text = RESET_TRACE[: RESET_TRACE.index("9.0\tEXIT")] + "5.0\tPASS"
    (passes,) = lnt.parse_trace(text)
    assert [[p.iteration for p in r] for r in lnt.split_rounds(passes)] == [[1, 2], [1, None]]
    lines = lnt.format_summary(passes).splitlines()
    assert lines[0] == "negotiation passes: 4 total across 2 rounds"
    assert [line for line in lines if line.startswith("round ")] == [
        "round 1: 2 passes",
        "round 2: 2 passes",
    ]
    headers = [line for line in lines if line.startswith("pass ")]
    assert [line.split(": iteration ")[1].split(":")[0] for line in headers[:3]] == ["1", "2", "1"]
    assert headers[0].endswith("ok=  1 fail= 1 time=   0s (failing   0s)")
    assert headers[1].endswith("ok=  1 fail= 1 time=   0s (failing   0s)")
    assert headers[2].endswith("ok=  2 fail= 0 time=   0s (failing   0s)")
    assert lines[3].lstrip().startswith("B U2.5->J2.1") and lines[3].rstrip().endswith("0.1s")
    assert lines[5].lstrip().startswith("B U2.5->J2.1") and lines[5].rstrip().endswith("0.4s")
    assert lines[-1] == "pass  4 @+    4s: outcomes incomplete"


@pytest.mark.parametrize("cut", ["2.0\tPASS", "2.0\tPASS\t"])
def test_summarize_reports_a_truncated_final_pass_instead_of_crashing(tmp_path, capsys, cut):
    tsv = tmp_path / "trace.tsv"
    tsv.write_text("1.0\tRUN\n1.0\tPASS\t1\n1.1\tPASS-END\t1\n" + cut)
    assert lnt.main(["summarize", str(tsv)]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "negotiation passes: 2 total across 1 round",
        "round 1: 2 passes",
        "pass  1 @+    0s: iteration 1: ok=  0 fail= 0 time=   0s (failing   0s)",
        "pass  2 @+    1s: outcomes incomplete",
    ]


def test_format_summary_marks_watched_nets_and_times_failing_searches():
    (passes,) = lnt.parse_trace(TRACE)
    lines = lnt.format_summary(passes, frozenset({"B"})).splitlines()
    assert lines[0] == "negotiation passes: 2 total across 1 round"
    assert lines[1] == "round 1: 2 passes"
    assert lines[2] == "pass  1 @+    0s: iteration 1: ok=  1 fail= 1 time=   0s (failing   0s)"
    assert "B U2.5->J2.1" in lines[3] and lines[3].lstrip().startswith("*")
    assert lines[4].startswith("pass  2 @+") and lines[4].endswith(
        "ok=  2 fail= 0 time=   0s (failing   0s)"
    )


def test_format_summary_on_an_empty_trace_says_so():
    assert lnt.format_summary([]) == "no pass searches in trace\n"


def test_repeated_fallback_searches_stay_in_one_pass(monkeypatch):
    pf, pc = _walled_pair()
    monkeypatch.setattr(pf, "_route_pair_impl", lambda *a, **kw: (None, "pair-no-path"))

    def route(_argv):
        _, stats = pf.route_netset([], coupled=[pc], uncoupled_fallback=True, max_iterations=1)
        assert stats.iterations == 1 and stats.routed == 2
        return 0

    monkeypatch.setattr(route_cmd, "_in_process_main", route)
    out = StringIO()
    assert lnt.record_trace(out, [], frozenset({"D+"})) == 0
    trace = out.getvalue()
    assert trace.count("\tSRCH\tpass\tD+\tJ1.1->U1.1\t") > 1
    assert "| V:" in trace
    ((one_pass,),) = lnt.parse_trace(trace)
    assert [s.net for s in one_pass.ok] == ["D+", "D-"]
    assert one_pass.failed == []


def test_appended_runs_keep_separate_passes_and_self_drc_declines(monkeypatch, tmp_path, capsys):
    pf, pc = _walled_pair()
    crossing = _RouteResult(
        route=None,
        runs=[(0, [(0.0, 0.0), (2.0, 0.0)], [0.2])],
        via_points=[(1.0, 0.0)],
        resources=(),
    )
    monkeypatch.setattr(pf, "_route_impl", lambda *a, **kw: (crossing, "ok"))

    def route(argv):
        key = argv[0]
        pads = (pc.pad_p_a, pc.pad_p_b) if key == "D+" else (pc.pad_n_a, pc.pad_n_b)
        _, stats = pf.route_netset([(key, *pads, pc.net_class)], max_iterations=1)
        assert stats.iterations == 1 and stats.routed == 0
        return 10

    monkeypatch.setattr(route_cmd, "_in_process_main", route)
    trace = tmp_path / "trace.tsv"
    for net in ("D+", "D-"):
        assert lnt.main(["trace", "--out", str(trace), "--", net]) == 10

    assert lnt.main(["summarize", str(trace)]) == 0
    summary = capsys.readouterr().out
    assert "run 1" in summary and "run 2" in summary
    assert summary.count("negotiation passes: 1") == 2
    assert summary.count("ok=  0 fail= 1") == 2
    assert summary.count("self-drc-segment-via-coincident") == 2


def test_two_negotiations_in_one_run_summarize_as_two_rounds(monkeypatch, tmp_path, capsys):
    pf, pc = _walled_pair()
    monkeypatch.setattr(pf, "_route_pair_impl", lambda *a, **kw: (None, "pair-no-path"))

    def route(_argv):
        for _ in range(2):
            _, stats = pf.route_netset([], coupled=[pc], uncoupled_fallback=True, max_iterations=1)
            assert stats.iterations == 1 and stats.routed == 2
        return 0

    monkeypatch.setattr(route_cmd, "_in_process_main", route)
    trace = tmp_path / "trace.tsv"
    assert lnt.main(["trace", "--out", str(trace)]) == 0
    text = trace.read_text()
    assert [line.split("\t")[1:] for line in text.splitlines() if "\tPASS\t" in line] == [
        ["PASS", "1"],
        ["PASS", "1"],
    ]

    assert lnt.main(["summarize", str(trace)]) == 0
    summary = capsys.readouterr().out
    assert "run 1" not in summary
    assert summary.splitlines()[0] == "negotiation passes: 2 total across 2 rounds"
    assert summary.count("round ") == 2
    assert summary.count("iteration 1: ok=  2 fail= 0") == 2


@pytest.mark.parametrize(("argv", "code"), [(["--help"], 0), (["--invalid-route-option"], 2)])
def test_argparse_exit_is_preserved(argv, code):
    original = LatticePathfinder._route_impl
    out = StringIO()
    with pytest.raises(SystemExit) as raised:
        lnt.record_trace(out, argv, frozenset())
    assert raised.value.code == code
    assert out.getvalue().endswith(f"\tEXIT\t{code}\n")
    assert LatticePathfinder._route_impl is original


def test_original_exception_survives_exit_logging_failure(monkeypatch):
    original_search = LatticePathfinder._search_single
    original_pass = LatticePathfinder._trace_negotiation_pass
    error = RuntimeError("route failed")

    def route(_argv):
        raise error

    class FailingOutput(StringIO):
        def write(self, row):
            if "\tERROR\t" in row:
                raise OSError("trace write failed")
            return super().write(row)

    monkeypatch.setattr(route_cmd, "_in_process_main", route)
    with pytest.raises(RuntimeError) as raised:
        lnt.record_trace(FailingOutput(), [], frozenset())
    assert raised.value is error
    assert LatticePathfinder._search_single is original_search
    assert LatticePathfinder._trace_negotiation_pass is original_pass


def test_interrupted_pass_has_no_final_tally():
    ((one_pass,),) = lnt.parse_trace("1.0\tRUN\n1.1\tPASS\t1\n1.2\tERROR\tRuntimeError\n")
    assert "outcomes incomplete" in lnt.format_summary([one_pass])


def test_legacy_trace_requires_explicit_pass_boundaries():
    with pytest.raises(ValueError, match="lacks explicit pass boundaries"):
        lnt.parse_trace("1.0\tSRCH\tpass\tA\tX.1->Y.1\tok\t0.03\t1\t0\n")
