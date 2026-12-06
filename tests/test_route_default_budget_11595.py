"""``kct route`` runs under a default wall-clock budget (issue #11595).

The budget used to be opt-in and agents never opted in, so single passes ran
for minutes and outlived the caller's shell timeout.  These tests pin the
three faces of the default:

* a process-level ``kct route`` (``argv`` from ``sys.argv``) is supervised at
  ``DEFAULT_ROUTE_TIMEOUT_S`` when ``--timeout`` is absent, ``--timeout 0``
  stays unlimited, and an in-process caller that passes ``argv`` keeps the
  old opt-in contract (it embeds the command and manages its own process);
* the supervised worker takes the default from the supervisor's control
  record, since the caller's argv carries no flag;
* when the budget fires the output names the nets still open and the
  ``--resume`` command that continues from the copper already written.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from kicad_tools.agent_skills.guide import render_guide
from kicad_tools.agent_surfaces import HARNESSES
from kicad_tools.cli import main as kct_main
from kicad_tools.cli import route_cmd, route_deadline
from kicad_tools.cli.parser import passthrough_parser

REPO_ROOT = Path(__file__).resolve().parents[1]

DEFAULT = route_deadline.DEFAULT_ROUTE_TIMEOUT_S

#: ``SIG_A`` is routed, ``SIG_B`` is not.
PARTIAL_PCB = """(kicad_pcb
  (version 20240108)
  (generator "test")
  (layers
    (0 "F.Cu" signal)
    (44 "Edge.Cuts" user)
  )
  (net 0 "")
  (net 1 "SIG_A")
  (net 2 "SIG_B")
  (footprint "Demo:Pair"
    (layer "F.Cu")
    (at 10 10)
    (property "Reference" "J1")
    (pad "1" smd rect (at 0 0) (size 0.6 0.6) (layers "F.Cu" "F.Mask") (net 1 "SIG_A"))
    (pad "2" smd rect (at 0 2) (size 0.6 0.6) (layers "F.Cu" "F.Mask") (net 2 "SIG_B"))
  )
  (footprint "Demo:Pair"
    (layer "F.Cu")
    (at 20 10)
    (property "Reference" "J2")
    (pad "1" smd rect (at 0 0) (size 0.6 0.6) (layers "F.Cu" "F.Mask") (net 1 "SIG_A"))
    (pad "2" smd rect (at 0 2) (size 0.6 0.6) (layers "F.Cu" "F.Mask") (net 2 "SIG_B"))
  )
  (segment (start 10 10) (end 20 10) (width 0.25) (layer "F.Cu") (net 1))
)
"""

COPPERLESS_PCB = "\n".join(
    line for line in PARTIAL_PCB.splitlines() if not line.lstrip().startswith("(segment")
)

#: ``COPPERLESS_PCB`` with the board outline the router requires, so both nets
#: route in-process in a couple of seconds (Issue #11623).
ROUTABLE_PCB = COPPERLESS_PCB.replace(
    '  (net 0 "")',
    '  (gr_rect (start 0 0) (end 100 100) (layer "Edge.Cuts") (width 0.05))\n  (net 0 "")',
)


def _squash(text: str) -> str:
    return " ".join(text.split())


# ---------------------------------------------------------------------------
# Which invocations get the default
# ---------------------------------------------------------------------------


@pytest.fixture
def typed_route(monkeypatch, tmp_path):
    """Put ``kct route <argv>`` in ``sys.argv``, as a shell would type it."""

    def type_it(*argv: str) -> list[str]:
        full = ["kct", "route", *argv]
        monkeypatch.setattr(sys, "argv", full)
        return full[2:]

    return type_it


@pytest.fixture
def supervised(monkeypatch):
    """Record what ``run_attempt`` would supervise; the worker never runs."""
    calls: list[tuple[list[str], float, dict]] = []

    def fake(command, budget, control):
        calls.append((command, budget, json.loads(Path(control).read_text())))
        return 7

    monkeypatch.setattr(route_deadline, "_supervise", fake)
    return calls


@pytest.mark.parametrize(
    ("extra", "expected"),
    [([], DEFAULT), (["--timeout", "25"], 25.0)],
    ids=["absent", "explicit"],
)
def test_process_entry_is_supervised(typed_route, supervised, tmp_path, extra, expected):
    """A typed ``kct route`` is supervised at 90 s by default, verbatim otherwise."""
    out = str(tmp_path / "out.kicad_pcb")
    typed = typed_route("board.kicad_pcb", "-o", out, *extra)
    assert kct_main() == 7
    [(command, budget, control)] = supervised
    assert budget == expected
    # The worker gets the caller's argv untouched: no flag is injected.
    assert command == [sys.executable, "-m", "kicad_tools.cli.route_deadline", *typed]
    assert control["output"] == out
    if expected == DEFAULT:
        assert control["default_budget_s"] == DEFAULT
    else:
        assert "default_budget_s" not in control


@pytest.mark.parametrize("value", ["0", "-1"])
def test_zero_timeout_stays_unlimited(typed_route, monkeypatch, tmp_path, value):
    typed_route("board.kicad_pcb", "-o", str(tmp_path / "out.kicad_pcb"), "--timeout", value)
    monkeypatch.setattr(route_cmd, "_main_impl", lambda argv: 17)
    monkeypatch.setattr(
        route_deadline,
        "_supervise",
        lambda *a, **k: pytest.fail("--timeout 0 must not start a supervisor"),
    )
    assert kct_main() == 17


def test_zero_timeout_leaves_every_engine_unbounded(monkeypatch, tmp_path):
    """``--timeout 0`` is one unbounded run, from the parser to the engines.

    Issue #11623: the engines take ``None`` as "no wall clock" and a literal
    ``0.0`` as an already-expired deadline, and the per-stage cap handed them
    ``args.timeout`` verbatim.  An explicit opt-out therefore has to reach
    them as ``None``, exactly like the ``--timeout`` an in-process caller
    never passed.
    """
    (tmp_path / "b.kicad_pcb").write_text("(kicad_pcb)")
    seen: list = []
    stamp_deadline = route_cmd._set_wall_clock_deadline

    def capture(args):
        stamp_deadline(args)
        seen.append(args)
        raise SystemExit(0)

    monkeypatch.setattr(route_cmd, "_set_wall_clock_deadline", capture)
    argv = [str(tmp_path / "b.kicad_pcb"), "-o", str(tmp_path / "o.kicad_pcb"), "--timeout", "0"]
    with pytest.raises(SystemExit):
        route_cmd._in_process_main(argv)
    [args] = seen
    assert args.timeout == 0.0, "the sentinel itself must stay distinguishable from 'absent'"
    assert args._wall_clock_deadline is None
    assert route_cmd._search_stage_cap(args) is None
    assert route_cmd._budgeted_timeout(args) is None
    assert route_cmd._per_attempt_budgeted_timeout(args, attempt_index=0, max_attempts=2) is None


def test_zero_timeout_does_not_cut_the_initial_pass(tmp_path, monkeypatch, capsys):
    """A two-phase route under ``--timeout 0`` is not stopped by a wall clock.

    Before Issue #11623 the literal ``0.0`` expired the detailed router's
    budget check at its first net: the run printed ``Stopped due to timeout``
    and every net fell to the starved-net grace pass.  The same route with no
    ``--timeout`` at all routes both nets in its initial pass.
    """
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg-cache"))
    monkeypatch.delenv(route_deadline.CONTROL_ENV, raising=False)
    pcb = tmp_path / "pair.kicad_pcb"
    pcb.write_text(ROUTABLE_PCB)
    out = tmp_path / "out.kicad_pcb"

    def route(extra: list[str]) -> str:
        rc = route_cmd._in_process_main(
            [str(pcb), "-o", str(out), "--skip-drc", "--no-auto-layers", "--no-cache", *extra]
        )
        assert rc == 0
        assert out.read_text().count("(segment") == 2, "both nets must be routed"
        return capsys.readouterr().out

    uncapped = route([])
    assert "Stopped due to timeout" not in uncapped
    assert "starved net(s)" not in uncapped
    unlimited = route(["--timeout", "0"])
    assert "Stopped due to timeout" not in unlimited
    assert "starved net(s)" not in unlimited


def test_help_never_starts_a_supervisor(typed_route, monkeypatch):
    typed_route("--help")
    monkeypatch.setattr(
        route_deadline,
        "_supervise",
        lambda *a, **k: pytest.fail("--help must not start a supervisor"),
    )
    with pytest.raises(SystemExit) as exc:
        kct_main()
    assert exc.value.code == 0


def test_embedded_call_keeps_timeout_opt_in(monkeypatch, tmp_path):
    """An in-process caller that passes ``argv`` is not a shell invocation."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(route_cmd, "_main_impl", lambda argv: 17)
    monkeypatch.setattr(
        route_deadline,
        "_supervise",
        lambda *a, **k: pytest.fail("an embedded call must not be supervised by default"),
    )
    assert kct_main(["route", "board.kicad_pcb"]) == 17
    assert route_cmd.main(["board.kicad_pcb"]) == 17
    assert route_cmd.main_with_result(["board.kicad_pcb"]).exit_code == 17


def test_in_place_output_refusal_names_the_opt_out(typed_route, tmp_path, capsys):
    """The default budget refuses an ``-o`` that aliases the input, and says why."""
    board = str(tmp_path / "board.kicad_pcb")
    typed_route(board, "-o", board)
    assert kct_main() == 1
    err = capsys.readouterr().err
    assert "Timed routing requires a separate output path" in err
    assert "pass --timeout 0 to route in place" in err


# ---------------------------------------------------------------------------
# The worker resolves the default; help and banners state it
# ---------------------------------------------------------------------------


def _capture_deadline_args(monkeypatch) -> list[tuple]:
    """What ``_main_impl`` hands ``_set_wall_clock_deadline``, then stop there."""
    seen: list[tuple] = []

    def capture(args):
        seen.append((args.timeout, getattr(args, "_timeout_is_default", False)))
        raise SystemExit(0)

    monkeypatch.setattr(route_cmd, "_set_wall_clock_deadline", capture)
    return seen


def test_supervised_worker_takes_the_default_from_the_control_record(monkeypatch, tmp_path):
    """No ``--timeout`` plus a recorded default is the default budget."""
    monkeypatch.delenv(route_deadline.CONTROL_ENV, raising=False)
    (tmp_path / "b.kicad_pcb").write_text("(kicad_pcb)")
    argv = [str(tmp_path / "b.kicad_pcb"), "-o", str(tmp_path / "o.kicad_pcb")]
    seen = _capture_deadline_args(monkeypatch)
    with pytest.raises(SystemExit):
        route_cmd._in_process_main(argv)
    assert seen == [(None, False)], "an unsupervised run keeps --timeout opt-in"
    control = tmp_path / "control.json"
    monkeypatch.setenv(route_deadline.CONTROL_ENV, str(control))
    with pytest.raises(SystemExit):
        route_cmd._in_process_main(argv)
    assert seen[-1] == (None, False), "a record without the key is not the default"
    control.write_text(json.dumps({"stage": "startup", "default_budget_s": 33.5}))
    with pytest.raises(SystemExit):
        route_cmd._in_process_main(argv)
    assert seen[-1] == (33.5, True)


def test_explicit_timeout_is_never_relabelled_the_default(monkeypatch, tmp_path):
    (tmp_path / "b.kicad_pcb").write_text("(kicad_pcb)")
    control = tmp_path / "control.json"
    control.write_text(json.dumps({"stage": "startup", "default_budget_s": DEFAULT}))
    monkeypatch.setenv(route_deadline.CONTROL_ENV, str(control))
    seen = _capture_deadline_args(monkeypatch)
    with pytest.raises(SystemExit):
        route_cmd._in_process_main(
            [str(tmp_path / "b.kicad_pcb"), "-o", str(tmp_path / "o.kicad_pcb"), "--timeout", "25"]
        )
    assert seen == [(25.0, False)]


def test_help_states_the_default():
    text = _squash(passthrough_parser("route").format_help())
    assert f"Default: {DEFAULT:g}; pass --timeout 0 for no limit" in text


def test_banner_states_the_effective_budget(capsys):
    route_cmd._print_timeout_banner(SimpleNamespace(timeout=DEFAULT, _timeout_is_default=True))
    assert (
        f"Timeout:         {DEFAULT:g}s (the default; --timeout N changes it, "
        "--timeout 0 removes it)\n"
    ) in capsys.readouterr().out
    route_cmd._print_timeout_banner(SimpleNamespace(timeout=45.0))
    assert "Timeout:         45.0s\n" in capsys.readouterr().out
    route_cmd._print_timeout_banner(SimpleNamespace(timeout=None))
    route_cmd._print_timeout_banner(SimpleNamespace(timeout=0.0))
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("harness", [None, *HARNESSES])
def test_agent_guide_states_the_default(harness):
    guide = render_guide(harness)
    assert f"`kct route <pcb>` stops after {DEFAULT:g} s" in guide
    assert "a `--resume` command" in guide
    assert "`--timeout 0` = no limit" in guide


# ---------------------------------------------------------------------------
# What a fired budget prints
# ---------------------------------------------------------------------------


def test_open_nets_matches_net_status(tmp_path):
    routed = tmp_path / "partial.kicad_pcb"
    routed.write_text(PARTIAL_PCB)
    assert route_deadline.open_nets(routed) == (["SIG_B"], 1)
    bare = tmp_path / "bare.kicad_pcb"
    bare.write_text(COPPERLESS_PCB)
    assert route_deadline.open_nets(bare) == (["SIG_A", "SIG_B"], 0)
    assert route_deadline.open_nets(tmp_path / "missing.kicad_pcb") is None


def _sleeping_worker(state: dict) -> str:
    """A worker that publishes *state*, ignores SIGTERM and has to be killed."""
    return f"""
import json, os, signal, time
from pathlib import Path
signal.signal(signal.SIGTERM, signal.SIG_IGN)
Path(os.environ["KCT_ROUTE_DEADLINE_CONTROL"]).write_text(json.dumps({state!r}))
time.sleep(30)
"""


def _run_sleeping_worker(tmp_path: Path, state: dict) -> None:
    assert (
        route_deadline._supervise(
            [sys.executable, "-c", _sleeping_worker(state)],
            1.5,
            tmp_path / "control.json",
            save_seconds=0.3,
        )
        == route_deadline.TIMEOUT_EXIT
    )


@pytest.mark.skipif(os.name != "posix", reason="POSIX process group regression")
@pytest.mark.parametrize("is_default", [False, True], ids=["explicit", "default"])
def test_hard_timeout_lists_open_nets_and_the_resume_command(tmp_path, capsys, is_default):
    source = tmp_path / "in.kicad_pcb"
    source.write_text(COPPERLESS_PCB)
    output = tmp_path / "out.kicad_pcb"
    snapshot = tmp_path / "out_partial.kicad_pcb"
    snapshot.write_text(PARTIAL_PCB)
    state = {
        "stage": "routing",
        "input": str(source),
        "output": str(output),
        "writes_output": True,
        "snapshot_saved": True,
        "snapshot": str(snapshot),
    }
    if is_default:
        state["default_budget_s"] = 1.5
    _run_sleeping_worker(tmp_path, state)
    err = capsys.readouterr().err
    assert "PARTIAL: routing deadline exceeded during routing; report:" in err
    assert f"  Budget: 1.5s{' (the default)' if is_default else ''}." in err
    assert f"  Copper written so far (unverified): {snapshot}" in err
    assert "  Nets still open (1): SIG_B" in err
    assert f"  Continue from that copper: kct route {source} --resume {snapshot} -o {output}" in err
    assert "  Or change the budget: --timeout 300 for more time, --timeout 0 for no limit" in err
    report = json.loads(output.with_suffix(".timeout.json").read_text())
    assert report["reason"] == "timeout"
    assert report["snapshot"] == str(snapshot)


@pytest.mark.skipif(os.name != "posix", reason="POSIX process group regression")
def test_hard_timeout_without_copper_does_not_offer_resume(tmp_path, capsys):
    source = tmp_path / "in.kicad_pcb"
    source.write_text(COPPERLESS_PCB)
    output = tmp_path / "out.kicad_pcb"
    # A best-so-far checkpoint with no routed net sits at the canonical name.
    output.write_text(COPPERLESS_PCB)
    _run_sleeping_worker(
        tmp_path,
        {
            "stage": "routing",
            "input": str(source),
            "output": str(output),
            "writes_output": True,
            "snapshot_saved": False,
        },
    )
    err = capsys.readouterr().err
    assert "  No net completed before the budget ran out." in err
    assert "  Nets still open (2): SIG_A, SIG_B" in err
    assert "Continue from that copper" not in err
    assert not output.exists(), "the canonical name must not masquerade as a result"
    report = json.loads(output.with_suffix(".timeout.json").read_text())
    assert Path(report["unverified_output"]).read_text() == COPPERLESS_PCB


def _spent_run(tmp_path: Path, **overrides) -> SimpleNamespace:
    """``args`` of a 45 s run whose routing deadline passed with B and C open."""
    args = SimpleNamespace(
        timeout=45.0,
        output=str(tmp_path / "out.kicad_pcb"),
        pcb="in.kicad_pcb",
        quiet=False,
        dry_run=False,
        _routing_deadline=time.monotonic() - 1,
        _last_layer_result=SimpleNamespace(
            saved_connectivity={
                1: {"net_name": "A", "total_pads": 2, "connected": True},
                2: {"net_name": "B", "total_pads": 2, "connected": False},
                3: {"net_name": "C", "total_pads": 3, "connected": False},
            }
        ),
    )
    for name, value in overrides.items():
        setattr(args, name, value)
    return args


def test_spent_budget_tail_names_open_nets_and_the_resume_command(tmp_path, capsys):
    route_cmd._print_budget_next_step(_spent_run(tmp_path, _timeout_is_default=True))
    out_path = tmp_path / "out.kicad_pcb"
    assert (
        f"""--- Routing budget spent: no routing time left in this run ---
  Budget: 45s (the default).
  Copper written so far: {out_path}
  Nets still open (2): B, C
  Continue from that copper: kct route in.kicad_pcb --resume {out_path} -o {out_path}
  Or change the budget: --timeout 300 for more time, --timeout 0 for no limit
"""
        in capsys.readouterr().out
    )


def test_spent_budget_tail_falls_back_to_the_router(tmp_path, capsys, monkeypatch):
    router = SimpleNamespace(
        pads={"U1.1": 1}, nets={1: ["U1.1"], 2: ["U1.2"]}, net_names={1: "A", 2: "B"}
    )
    monkeypatch.setitem(route_cmd._interrupt_state, "router", router)
    monkeypatch.setattr(
        route_cmd,
        "_collect_partial_connectivity",
        lambda r, ids: {2: {"connected": False, "total_pads": 2}},
    )
    route_cmd._print_budget_next_step(_spent_run(tmp_path, _last_layer_result=None))
    assert "  Nets still open (1): B" in capsys.readouterr().out


def test_spent_budget_tail_reads_a_resumed_run_like_the_first(tmp_path, capsys):
    """``--resume`` swapped ``args.pcb``; the hint still names the original board."""
    args = _spent_run(
        tmp_path,
        pcb="out.kicad_pcb",
        _resumed_from="out.kicad_pcb",
        _original_pcb="in.kicad_pcb",
    )
    route_cmd._print_budget_next_step(args)
    out_path = tmp_path / "out.kicad_pcb"
    assert f"  Continue from that copper: kct route in.kicad_pcb --resume {out_path}" in (
        capsys.readouterr().out
    )


@pytest.mark.parametrize(
    "override",
    [
        lambda: {"_routing_deadline": time.monotonic() + 5},
        lambda: {"_routing_deadline": None},
        lambda: {"dry_run": True},
        lambda: {"quiet": True},
        lambda: {"output": None},
    ],
    ids=["time-left", "unbudgeted", "dry-run", "quiet", "no-output"],
)
def test_spent_budget_tail_is_silent_elsewhere(tmp_path, capsys, override):
    # Evaluated inside the test: a deadline computed at collection time would
    # have passed by the time a slow sibling test let this one run.
    route_cmd._print_budget_next_step(_spent_run(tmp_path, **override()))
    assert capsys.readouterr().out == ""


def test_complete_run_never_prints_the_next_step(tmp_path, capsys):
    args = _spent_run(tmp_path)
    args._last_layer_result.saved_connectivity[2]["connected"] = True
    args._last_layer_result.saved_connectivity[3]["connected"] = True
    route_cmd._print_budget_next_step(args)
    assert capsys.readouterr().out == ""


# ---------------------------------------------------------------------------
# End to end on a board the router cannot finish inside the budget
# ---------------------------------------------------------------------------


def _copper_written(out: Path) -> Path | None:
    """The first board a budgeted run left with a completed net, if any."""
    from kicad_tools.analysis.net_status import NetStatusAnalyzer

    candidates = [out, out.with_stem(out.stem + "_partial")]
    candidates += sorted(out.parent.glob(f"{out.stem}_timeout_unverified_*.kicad_pcb"))
    for candidate in candidates:
        if candidate.exists() and NetStatusAnalyzer(candidate).analyze().complete_count:
            return candidate
    return None


@pytest.mark.slow
@pytest.mark.requires_router_cpp
def test_default_budget_returns_partial_and_resume_continues(tmp_path, monkeypatch, capfd):
    """The default stops a board the router cannot finish; ``--resume`` picks it up."""
    fixture = (
        REPO_ROOT / "boards" / "03-usb-joystick" / "regression-fixture" / "usb_joystick.kicad_pcb"
    )
    # Routed from a copy: beside the fixture, ``kct route`` auto-loads the
    # board's own ``project.kct`` and routes another profile that needs no
    # budget to finish.
    board = tmp_path / "usb_joystick.kicad_pcb"
    shutil.copyfile(fixture, board)
    first = tmp_path / "first.kicad_pcb"
    second = tmp_path / "second.kicad_pcb"
    # The default is cut to keep the test short; the supervisor hands the
    # worker that budget through the control record.
    budget = 45.0
    monkeypatch.setattr(route_deadline, "DEFAULT_ROUTE_TIMEOUT_S", budget)
    monkeypatch.setattr(sys, "argv", ["kct", "route", str(board), "-o", str(first), "--no-cache"])
    started = time.monotonic()
    rc = kct_main()
    elapsed = time.monotonic() - started
    # Budget, then the supervisor's save grace, then startup and the summary.
    assert elapsed < budget + route_deadline.SAVE_SECONDS + 30
    assert rc in (2, route_deadline.TIMEOUT_EXIT)
    first_run = capfd.readouterr()
    assert f"Timeout:         {budget:g}s (the default" in first_run.out
    assert "Continue from that copper" in first_run.out + first_run.err
    copper = _copper_written(first)
    assert copper is not None, first_run.err[-2000:]

    # A re-run seeded with that copper keeps it and routes only the rest.
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "kct",
            "route",
            str(board),
            "--resume",
            str(copper),
            "-o",
            str(second),
            "--timeout",
            "30",
            "--no-cache",
        ],
    )
    assert kct_main() in (0, 2, route_deadline.TIMEOUT_EXIT)
    resumed = capfd.readouterr().out
    assert f"--resume: seeding from {copper}" in resumed
    assert "already fully connected -- left untouched, not re-routed" in resumed
    assert _copper_written(second) is not None


def test_spent_budget_tail_is_silent_for_nested_staged_passes(tmp_path, capsys, monkeypatch):
    """A staged inner pass's ``-o`` is deleted afterwards; only the outermost speaks."""
    with route_cmd._nested_main_impl():
        route_cmd._print_budget_next_step(_spent_run(tmp_path))
    assert capsys.readouterr().out == ""
    route_cmd._print_budget_next_step(_spent_run(tmp_path))
    assert "Routing budget spent" in capsys.readouterr().out


def test_spent_budget_tail_is_silent_when_the_run_completed(tmp_path, capsys):
    route_cmd._print_budget_next_step(_spent_run(tmp_path), 0)
    assert capsys.readouterr().out == ""


def test_spent_budget_tail_trusts_the_published_board_over_stale_connectivity(
    tmp_path, capsys, monkeypatch
):
    """A promoted chained pass closed B; the pre-chain connectivity still says open."""
    monkeypatch.setattr(route_deadline, "open_nets", lambda board: (["C"], 5))
    route_cmd._print_budget_next_step(_spent_run(tmp_path), 2)
    out = capsys.readouterr().out
    assert "  Nets still open (1): C" in out
    assert "B, C" not in out


def _published(monkeypatch, *boards: Path) -> None:
    from kicad_tools.cli import route_receipt

    receipt = route_receipt._Invocation(
        source=Path("in.kicad_pcb"),
        outputs={},
        authored={},
        published={b.absolute() for b in boards},
    )
    monkeypatch.setattr(route_receipt, "_current", SimpleNamespace(get=lambda: receipt))


def test_spent_budget_tail_covers_the_derived_output_without_dash_o(tmp_path, capsys, monkeypatch):
    """``kct route <pcb>`` with no ``-o`` saves ``<stem>_routed``; the hint names it."""
    src = tmp_path / "in.kicad_pcb"
    derived = tmp_path / "in_routed.kicad_pcb"
    _published(monkeypatch, derived)
    route_cmd._print_budget_next_step(_spent_run(tmp_path, output=None, pcb=str(src)))
    out = capsys.readouterr().out
    assert f"  Copper written so far: {derived}" in out
    assert f"kct route {src} --resume {derived} -o {derived}" in out


def test_spent_budget_tail_ignores_an_unpublished_derived_output(tmp_path, capsys, monkeypatch):
    _published(monkeypatch)
    route_cmd._print_budget_next_step(
        _spent_run(tmp_path, output=None, pcb=str(tmp_path / "in.kicad_pcb"))
    )
    assert capsys.readouterr().out == ""
