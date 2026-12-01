"""Tests for the re-arm edge ordering check (Issue #11278).

``kct transient-rearm-check`` decides, per re-arm epoch and channel, whether a
channel's *own* command signal produced a fresh low-to-high transition after
the arm edge. Level sampling passes the capture in ``two_channel.csv`` -- the
permit rises and both driver inputs reach 3.296 V -- yet channel B's command
was high before the arm and never rose again. These tests pin the five cases
the issue names, the indeterminate rules, every refusal, and the CLI surface.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from kicad_tools.analysis.rearm_edges import (
    FAIL,
    INDETERMINATE,
    NOT_ENABLED,
    PASS,
    RuleError,
    check_rearm_edges,
    evaluate,
    load_capture,
    load_rule,
)
from kicad_tools.cli import main as kct_main
from kicad_tools.cli.commands.transient_rearm_check import run_transient_rearm_check_command

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "rearm_edges"
GRID = [row * 1e-6 for row in range(12)]  # the committed fixtures' 1 us grid

FRESH = "fresh_command"
STALE = "stale_command"
BEFORE = "output_before_command"
LATE = "output_late"
WITHIN = "within_tolerance"
INTERVAL = "sample_interval_exceeds_tolerance"


# ---------------------------------------------------------------------------
# Builders
# ---------------------------------------------------------------------------


def _channel(name: str, command: str, output: str, **overrides) -> dict:
    channel = {
        "name": name,
        "command": {"signal": command, "threshold": 1.6, "polarity": "active_high"},
        "output": {"signal": output, "threshold": 2.0, "polarity": "active_high"},
        "max_propagation_s": 2e-6,
    }
    channel.update(overrides)
    return channel


def _rule(**overrides) -> dict:
    rule = {
        "fault": {"signal": "TRIP", "threshold": 1.5, "polarity": "active_high"},
        "arm": {"signal": "PERMIT", "threshold": 1.5, "polarity": "active_high"},
        "channels": [_channel("A", "CMD_A", "DRV_A")],
        "timing_tolerance_s": 1.5e-6,
    }
    rule.update(overrides)
    return rule


def _two_channel_rule(**overrides) -> dict:
    rule = _rule()
    rule["channels"].append(_channel("B", "CMD_B", "DRV_B"))
    rule.update(overrides)
    return rule


def _levels(count: int, *changes: tuple[int, float]) -> list[float]:
    """A column that takes each ``(start_row, value)`` in turn until the next start."""
    values = [0.0] * count
    for index, (start, value) in enumerate(changes):
        end = changes[index + 1][0] if index + 1 < len(changes) else count
        for row in range(start, end):
            values[row] = value
    return values


def _two_channel(**overrides) -> dict[str, list[float]]:
    """The committed ``two_channel.csv`` as columns, with any column overridden."""
    columns = {
        "TRIP": _levels(12, (2, 3.3), (4, 0.0)),
        "PERMIT": _levels(12, (7, 3.3)),
        "CMD_A": _levels(12, (9, 3.3)),
        "DRV_A": _levels(12, (10, 3.296)),
        "CMD_B": _levels(12, (1, 3.3)),
        "DRV_B": _levels(12, (8, 3.296)),
    }
    columns.update(overrides)
    return columns


def _capture_text(times, columns: dict[str, list[float]], header: list[str] | None = None) -> str:
    header = header if header is not None else ["time_s", *columns]
    lines = [",".join(header)]
    for row, time_s in enumerate(times):
        cells = [f"{time_s:.17g}", *(f"{column[row]:.17g}" for column in columns.values())]
        lines.append(",".join(cells))
    return "\n".join(lines) + "\n"


def _run(
    tmp_path: Path, columns: dict[str, list[float]], rule: dict | None = None, times=None
) -> dict:
    capture = tmp_path / "capture.csv"
    capture.write_text(_capture_text(times if times is not None else GRID, columns))
    rule_file = tmp_path / "rule.json"
    rule_file.write_text(json.dumps(rule if rule is not None else _two_channel_rule()))
    return check_rearm_edges(capture, rule_file)


def _only(report: dict) -> dict:
    """The single channel result of a one-epoch, one-channel report."""
    assert len(report["epochs"]) == 1, report["epochs"]
    channels = report["epochs"][0]["channels"]
    assert len(channels) == 1, channels
    return channels[0]


def _by_name(report: dict, epoch: int, name: str) -> dict:
    return next(c for c in report["epochs"][epoch - 1]["channels"] if c["channel"] == name)


def _args(capture, rule, fmt="json") -> SimpleNamespace:
    return SimpleNamespace(capture=str(capture), rule=str(rule), format=fmt)


# ---------------------------------------------------------------------------
# The issue's five cases (a) .. (e)
# ---------------------------------------------------------------------------


class TestFiveCases:
    def test_a_stale_high_command_held_across_the_arm_fails(self):
        report = check_rearm_edges(FIXTURES / "two_channel.csv", FIXTURES / "two_channel.json")
        epoch = report["epochs"][0]
        assert (epoch["fault_row"], epoch["arm_row"]) == (2, 7)
        assert epoch["fault_time_s"] == pytest.approx(2e-6)
        assert epoch["arm_time_s"] == pytest.approx(7e-6)
        assert epoch["end_row"] is None and epoch["end_time_s"] is None  # runs to the end

        stale = _by_name(report, 1, "B")
        assert (stale["verdict"], stale["reason"]) == (FAIL, STALE)
        assert (stale["fault_time_s"], stale["arm_time_s"]) == (
            epoch["fault_time_s"],
            epoch["arm_time_s"],
        )
        assert stale["command_row"] == 1 and stale["command_time_s"] == pytest.approx(1e-6)
        assert stale["output_row"] == 8 and stale["output_time_s"] == pytest.approx(8e-6)
        assert stale["command_in_epoch"] is False
        assert stale["command_held_from_capture_start"] is False
        assert "already active at the arm edge" in stale["detail"]
        # The witness is the actual capture rows bracketing each crossing.
        assert stale["crossing_rows"] == {
            "fault": [1, 2],
            "arm": [6, 7],
            "command": [0, 1],
            "output": [7, 8],
        }
        assert [row["row"] for row in stale["witness"]] == [0, 1, 2, 6, 7, 8]
        assert stale["witness"][1] == {
            "row": 1,
            "time_s": pytest.approx(1e-6),
            "fault": 0.0,
            "arm": 0.0,
            "command": 3.3,
            "output": 0.0,
        }
        assert stale["witness"][-1]["output"] == 3.296
        assert (report["verdict"], report["exit_code"]) == (FAIL, 1)
        assert report["summary"] == {
            "epochs": 1,
            "channels": 2,
            "pass": 1,
            "fail": 1,
            "indeterminate": 0,
            "not_enabled": 0,
        }

    def test_b_command_just_before_arm_is_indeterminate_then_fails(self, tmp_path):
        # Channel B's command rises one sample before the arm and stays high: a
        # 1 us sample interval cannot place it outside the 1.5 us tolerance.
        within = _by_name(
            _run(tmp_path, _two_channel(CMD_B=_levels(12, (6, 3.3))), _two_channel_rule()), 1, "B"
        )
        assert (within["verdict"], within["reason"]) == (INDETERMINATE, WITHIN)
        assert within["indeterminate_edge"] is None
        assert within["command_row"] == 6 and within["command_time_s"] == pytest.approx(6e-6)
        # Two samples before the arm is outside the tolerance: stale.
        outside = _by_name(
            _run(tmp_path, _two_channel(CMD_B=_levels(12, (5, 3.3))), _two_channel_rule()), 1, "B"
        )
        assert (outside["verdict"], outside["reason"]) == (FAIL, STALE)
        assert outside["command_row"] == 5

    def test_c_valid_command_after_arm_with_propagation_passes(self):
        report = check_rearm_edges(FIXTURES / "two_channel.csv", FIXTURES / "two_channel.json")
        fresh = _by_name(report, 1, "A")
        assert (fresh["verdict"], fresh["reason"]) == (PASS, FRESH)
        assert fresh["command_row"] == 9 and fresh["command_time_s"] == pytest.approx(9e-6)
        assert fresh["output_row"] == 10 and fresh["output_time_s"] == pytest.approx(10e-6)
        assert fresh["command_in_epoch"] is True
        assert fresh["crossing_rows"] == {
            "fault": [1, 2],
            "arm": [6, 7],
            "command": [8, 9],
            "output": [9, 10],
        }
        assert fresh["sample_interval_s"] == {
            "arm": pytest.approx(1e-6),
            "command": pytest.approx(1e-6),
        }

    def test_d_other_channel_edge_does_not_clear_the_stale_command(self):
        report = check_rearm_edges(FIXTURES / "two_channel.csv", FIXTURES / "two_channel.json")
        assert _by_name(report, 1, "A")["verdict"] == PASS
        assert _by_name(report, 1, "B")["reason"] == STALE
        assert report["exit_code"] == 1

    def test_e_second_fault_invalidates_earlier_commands(self):
        report = check_rearm_edges(FIXTURES / "second_fault.csv", FIXTURES / "two_channel.json")
        assert [e["epoch"] for e in report["epochs"]] == [1, 2]
        first, second = report["epochs"]
        assert (first["fault_row"], first["arm_row"]) == (1, 3)
        assert (first["end_row"], first["end_time_s"]) == (7, pytest.approx(7e-6))
        assert _by_name(report, 1, "A")["verdict"] == PASS
        assert _by_name(report, 1, "B")["verdict"] == NOT_ENABLED

        # Epoch 2 needs a new edge: the row-5 command is still high, and that
        # edge belongs to the closed epoch.
        assert (second["fault_row"], second["arm_row"]) == (7, 10)
        assert second["end_row"] is None
        stale = _by_name(report, 2, "A")
        assert (stale["verdict"], stale["reason"]) == (FAIL, STALE)
        assert stale["command_row"] == 5 and stale["command_time_s"] == pytest.approx(5e-6)
        assert stale["fault_time_s"] == pytest.approx(7e-6)
        assert stale["arm_time_s"] == pytest.approx(10e-6)
        assert stale["command_in_epoch"] is False
        assert _by_name(report, 2, "B")["verdict"] == NOT_ENABLED
        assert (report["verdict"], report["exit_code"]) == (FAIL, 1)

    def test_e_second_epoch_passes_once_the_command_rises_again(self, tmp_path):
        report = _run(
            tmp_path,
            {
                "TRIP": _levels(14, (1, 3.3), (2, 0.0), (7, 3.3), (8, 0.0)),
                "PERMIT": _levels(14, (3, 3.3), (7, 0.0), (10, 3.3)),
                "CMD_A": _levels(14, (5, 3.3), (8, 0.0), (12, 3.3)),
                "DRV_A": _levels(14, (6, 3.296), (7, 0.0), (13, 3.296)),
            },
            _rule(),
            times=[row * 1e-6 for row in range(14)],
        )
        assert _by_name(report, 1, "A")["verdict"] == PASS
        fresh = _by_name(report, 2, "A")
        assert (fresh["verdict"], fresh["reason"]) == (PASS, FRESH)
        assert fresh["command_row"] == 12 and fresh["output_row"] == 13
        assert (report["verdict"], report["exit_code"]) == (PASS, 0)


# ---------------------------------------------------------------------------
# The issue's concrete scenario: 50 ns before the arm, coarse vs fine sampling
# ---------------------------------------------------------------------------


def _issue_capture(step_s: float) -> tuple[list[float], dict[str, list[float]]]:
    """The issue's narrative on a uniform ``step_s`` grid.

    A 10 us fault; the shutdown output returns high; the inhibit keeps the
    permit low through +300 us; the permit then rises at 310.04 us, with
    channel B's command 50 ns before that edge and channel A's 1 us after it.
    """
    arm_t, end_t = 310.04e-6, 312.0e-6
    count = int(round(end_t / step_s)) + 1

    def at(time_s: float) -> int:
        return int(round(time_s / step_s))

    def high_from(on: int, off: int | None = None) -> list[float]:
        end = off if off is not None else count
        return [3.3 if on <= row < end else 0.0 for row in range(count)]

    columns = {
        "TRIP": high_from(at(1e-6), at(11e-6)),
        "SHUTDOWN_OK": [0.0 if at(1e-6) <= row < at(12e-6) else 3.3 for row in range(count)],
        "PERMIT": high_from(at(arm_t)),
        "CMD_B": high_from(at(arm_t - 50e-9)),
        "DRV_B": high_from(at(arm_t + 100e-9)),
        "CMD_A": high_from(at(arm_t + 1e-6)),
        "DRV_A": high_from(at(arm_t + 1e-6 + 20e-9)),
    }
    assert columns["PERMIT"][at(300e-6)] == 0.0  # the re-arm attempt at +300 us was blocked
    return [row * step_s for row in range(count)], columns


def _issue_rule() -> dict:
    rule = _two_channel_rule(timing_tolerance_s=20e-9)
    for channel in rule["channels"]:
        channel["max_propagation_s"] = 200e-9
    return rule


class TestIssueScenario:
    def test_fine_sampling_resolves_the_stale_command(self, tmp_path):
        times, columns = _issue_capture(10e-9)
        report = _run(tmp_path, columns, _issue_rule(), times=times)
        epoch = report["epochs"][0]
        assert epoch["fault_time_s"] == pytest.approx(1e-6, abs=10e-9)
        assert epoch["arm_time_s"] == pytest.approx(310.04e-6, abs=10e-9)
        assert epoch["arm_time_s"] - epoch["fault_time_s"] > 300e-6  # re-arm blocked at +300 us

        fresh = _by_name(report, 1, "A")
        assert (fresh["verdict"], fresh["reason"]) == (PASS, FRESH)
        assert fresh["command_time_s"] == pytest.approx(311.04e-6, abs=10e-9)
        assert fresh["output_time_s"] - fresh["command_time_s"] == pytest.approx(20e-9, abs=10e-9)

        stale = _by_name(report, 1, "B")
        assert (stale["verdict"], stale["reason"]) == (FAIL, STALE)
        assert stale["arm_time_s"] - stale["command_time_s"] == pytest.approx(50e-9, abs=10e-9)
        assert stale["output_time_s"] == pytest.approx(310.14e-6, abs=10e-9)
        assert (report["verdict"], report["exit_code"]) == (FAIL, 1)

    def test_coarse_sampling_cannot_order_the_edges(self, tmp_path):
        times, columns = _issue_capture(100e-9)
        report = _run(tmp_path, columns, _issue_rule(), times=times)
        # Command and arm land on the same 100 ns sample.
        stale = _by_name(report, 1, "B")
        assert (stale["verdict"], stale["reason"]) == (INDETERMINATE, WITHIN)
        assert stale["command_time_s"] == stale["arm_time_s"] == pytest.approx(310.0e-6)
        # Channel A is a full microsecond late, but the arm edge itself is sampled
        # coarser than the declared 20 ns tolerance.
        fresh = _by_name(report, 1, "A")
        assert (fresh["verdict"], fresh["reason"]) == (INDETERMINATE, INTERVAL)
        assert fresh["indeterminate_edge"] == "arm"
        assert fresh["sample_interval_s"]["arm"] == pytest.approx(100e-9)
        assert (report["verdict"], report["exit_code"]) == (INDETERMINATE, 2)


# ---------------------------------------------------------------------------
# Indeterminate rules
# ---------------------------------------------------------------------------


class TestIndeterminate:
    @pytest.mark.parametrize(
        ("command_row", "verdict", "reason"),
        [
            (6, FAIL, STALE),  # 4 s before: outside the 3 s tolerance
            (7, INDETERMINATE, WITHIN),  # exactly on the boundary
            (9, INDETERMINATE, WITHIN),
            (10, INDETERMINATE, WITHIN),  # the arm's own sample
            (13, INDETERMINATE, WITHIN),  # exactly on the boundary, after
            (14, PASS, FRESH),  # 4 s after: outside the tolerance
        ],
        ids=["4-before", "3-before", "1-before", "same-sample", "3-after", "4-after"],
    )
    def test_crossing_on_and_around_the_tolerance_boundary(
        self, tmp_path, command_row, verdict, reason
    ):
        # Integer times keep the boundary exact: tol = 3 s, interval = 1 s.
        times = list(range(21))
        columns = {
            "TRIP": _levels(21, (1, 3.3), (2, 0.0)),
            "PERMIT": _levels(21, (10, 3.3)),
            "CMD_A": _levels(21, (command_row, 3.3)),
            "DRV_A": _levels(21, (18, 3.296)),
        }
        rule = _rule(
            timing_tolerance_s=3.0,
            channels=[_channel("A", "CMD_A", "DRV_A", max_propagation_s=100.0)],
        )
        result = _only(_run(tmp_path, columns, rule, times=times))
        assert (result["verdict"], result["reason"]) == (verdict, reason)
        assert result["arm_time_s"] == 10.0 and result["command_time_s"] == float(command_row)

    def test_sample_interval_wider_than_tolerance_is_indeterminate(self, tmp_path):
        report = _run(tmp_path, _two_channel(), _two_channel_rule(timing_tolerance_s=0.5e-6))
        for name in ("A", "B"):
            result = _by_name(report, 1, name)
            assert (result["verdict"], result["reason"]) == (INDETERMINATE, INTERVAL)
            assert result["indeterminate_edge"] == "arm"
            assert "around the arm edge exceeds" in result["detail"]
        assert (report["verdict"], report["exit_code"]) == (INDETERMINATE, 2)

    def test_coarse_region_around_the_command_edge_only(self, tmp_path):
        # The arm sits on a fine 1 s grid; the command's crossing straddles a 10 s gap.
        times = [0, 1, 2, 3, 4, 5, 6, 11, 21, 22]
        columns = {
            "TRIP": _levels(10, (1, 3.3), (2, 0.0)),
            "PERMIT": _levels(10, (5, 3.3)),
            "CMD_A": _levels(10, (8, 3.3)),
            "DRV_A": _levels(10, (9, 3.296)),
        }
        result = _only(_run(tmp_path, columns, _rule(timing_tolerance_s=2.0), times=times))
        assert (result["verdict"], result["reason"]) == (INDETERMINATE, INTERVAL)
        assert result["indeterminate_edge"] == "command"
        assert result["sample_interval_s"] == {"arm": 1.0, "command": 3.0}
        assert "around the command edge exceeds" in result["detail"]

    def test_zero_tolerance_cannot_be_resolved_by_any_sampled_capture(self, tmp_path):
        report = _run(tmp_path, _two_channel(), _two_channel_rule(timing_tolerance_s=0))
        assert {c["verdict"] for c in report["epochs"][0]["channels"]} == {INDETERMINATE}

    def test_indeterminate_is_never_a_pass(self, tmp_path):
        report = _run(tmp_path, _two_channel(CMD_B=_levels(12, (6, 3.3))))
        assert _by_name(report, 1, "A")["verdict"] == PASS
        assert _by_name(report, 1, "B")["verdict"] == INDETERMINATE
        assert (report["verdict"], report["exit_code"]) == (INDETERMINATE, 2)

    def test_fail_outranks_indeterminate(self, tmp_path):
        # Channel B's stale command sits on the fine grid (decisive); channel A's
        # fresh edge straddles a coarse gap (indeterminate).
        times = [0, 1, 2, 3, 4, 5, 6, 7, 8, 18, 28, 29]
        columns = {
            "TRIP": _levels(12, (1, 3.3), (2, 0.0)),
            "PERMIT": _levels(12, (5, 3.3)),
            "CMD_B": _levels(12, (3, 3.3)),
            "DRV_B": _levels(12, (6, 3.296)),
            "CMD_A": _levels(12, (10, 3.3)),
            "DRV_A": _levels(12, (11, 3.296)),
        }
        # A 1 s grid: the tolerance is 1.5 s, so only A's 10 s gap is unresolvable.
        report = _run(tmp_path, columns, _two_channel_rule(timing_tolerance_s=1.5), times=times)
        assert (_by_name(report, 1, "B")["verdict"], _by_name(report, 1, "B")["reason"]) == (
            FAIL,
            STALE,
        )
        assert _by_name(report, 1, "A")["verdict"] == INDETERMINATE
        assert (report["verdict"], report["exit_code"]) == (FAIL, 1)
        assert (report["summary"]["fail"], report["summary"]["indeterminate"]) == (1, 1)


# ---------------------------------------------------------------------------
# Channels, polarity and epoch edge cases
# ---------------------------------------------------------------------------


class TestChannelsAndEpochs:
    def test_command_high_at_capture_start_is_stale_with_no_crossing(self, tmp_path):
        report = _run(tmp_path, _two_channel(CMD_B=_levels(12, (0, 3.3))))
        stale = _by_name(report, 1, "B")
        assert (stale["verdict"], stale["reason"]) == (FAIL, STALE)
        assert stale["command_time_s"] is None and stale["command_row"] is None
        assert stale["command_held_from_capture_start"] is True
        assert stale["crossing_rows"]["command"] is None
        assert [row["row"] for row in stale["witness"]] == [1, 2, 6, 7, 8]
        assert "active from capture start" in stale["detail"]

    def test_output_that_never_rises_is_not_enabled(self, tmp_path):
        report = _run(tmp_path, _two_channel(DRV_B=_levels(12)))
        idle = _by_name(report, 1, "B")
        assert (idle["verdict"], idle["reason"]) == (NOT_ENABLED, "output_never_active")
        assert idle["output_time_s"] is None and idle["output_row"] is None
        assert idle["crossing_rows"]["output"] is None
        assert report["summary"]["not_enabled"] == 1

    def test_output_held_active_through_the_epoch_is_reported_honestly(self, tmp_path):
        report = _run(tmp_path, _two_channel(DRV_A=_levels(12, (0, 3.296))))
        held = _by_name(report, 1, "A")
        assert (held["verdict"], held["reason"]) == (NOT_ENABLED, "output_active_at_arm")
        assert "already active at the arm" in held["detail"]
        assert "never went active" not in held["detail"]

    def test_not_enabled_channels_do_not_block_a_pass(self, tmp_path):
        report = _run(tmp_path, _two_channel(DRV_B=_levels(12), CMD_B=_levels(12)))
        assert (report["verdict"], report["exit_code"]) == (PASS, 0)

    def test_output_late_beyond_max_propagation(self, tmp_path):
        columns = {name: [*values, values[-1]] for name, values in _two_channel().items()}
        columns["DRV_A"] = _levels(13, (12, 3.296))
        report = _run(tmp_path, columns, times=[row * 1e-6 for row in range(13)])
        late = _by_name(report, 1, "A")
        assert (late["verdict"], late["reason"]) == (FAIL, LATE)
        assert (late["command_row"], late["output_row"]) == (9, 12)
        assert "beyond max_propagation_s" in late["detail"]

    def test_output_rises_without_any_command_edge(self, tmp_path):
        report = _run(tmp_path, _two_channel(CMD_A=_levels(12)))
        result = _by_name(report, 1, "A")
        assert (result["verdict"], result["reason"]) == (FAIL, BEFORE)
        assert result["command_time_s"] is None and result["command_in_epoch"] is False
        assert "no 'CMD_A' transition" in result["detail"]

    def test_output_rises_before_the_fresh_command_edge(self, tmp_path):
        # CMD_A is high before the trip, drops, and rises again at row 9; DRV_A
        # went active at row 8 while the command was low.
        report = _run(
            tmp_path,
            _two_channel(
                CMD_A=_levels(12, (0, 3.3), (3, 0.0), (9, 3.3)), DRV_A=_levels(12, (8, 3.296))
            ),
        )
        result = _by_name(report, 1, "A")
        assert (result["verdict"], result["reason"]) == (FAIL, BEFORE)
        assert (result["command_row"], result["output_row"]) == (9, 8)
        assert "before the fresh command edge" in result["detail"]

    def test_stale_command_that_rises_again_after_the_arm_is_fresh(self, tmp_path):
        # High across the arm, but it drops at row 8 and rises again at row 9.
        again = _levels(12, (1, 3.3), (8, 0.0), (9, 3.3))
        report = _run(tmp_path, _two_channel(CMD_B=again))
        result = _by_name(report, 1, "B")
        assert (result["verdict"], result["reason"]) == (
            FAIL,
            BEFORE,
        )  # DRV_B (row 8) preceded the edge
        assert result["command_row"] == 9
        report = _run(tmp_path, _two_channel(CMD_B=again, DRV_B=_levels(12, (10, 3.296))))
        result = _by_name(report, 1, "B")
        assert (result["verdict"], result["reason"]) == (PASS, FRESH)
        assert (result["command_row"], result["output_row"]) == (9, 10)

    def test_active_low_polarity(self):
        report = check_rearm_edges(FIXTURES / "active_low.csv", FIXTURES / "active_low.json")
        result = _only(report)
        assert (result["verdict"], result["reason"]) == (PASS, FRESH)
        assert report["epochs"][0]["arm_row"] == 3 and result["command_row"] == 5
        assert (report["verdict"], report["exit_code"]) == (PASS, 0)

    def test_active_low_command_active_from_capture_start_is_stale(self, tmp_path):
        times = [row * 1e-6 for row in range(8)]
        columns = {
            "TRIP": _levels(8, (1, 3.3), (2, 0.0)),
            "ARM_N": _levels(8, (0, 3.3), (3, 0.0)),
            "CMD_N": _levels(8),
            "DRV": _levels(8, (6, 3.296)),
        }
        rule = json.loads((FIXTURES / "active_low.json").read_text())
        result = _only(_run(tmp_path, columns, rule, times=times))
        assert (result["verdict"], result["reason"]) == (FAIL, STALE)
        assert result["command_held_from_capture_start"] is True

    def test_capture_with_no_fault_arms_on_the_first_permit(self, tmp_path):
        report = _run(tmp_path, _two_channel(TRIP=_levels(12)))
        assert len(report["epochs"]) == 1
        epoch = report["epochs"][0]
        assert epoch["fault_time_s"] is None and epoch["fault_row"] is None
        assert epoch["arm_row"] == 7
        assert _by_name(report, 1, "A")["verdict"] == PASS
        assert _by_name(report, 1, "B")["reason"] == STALE
        assert all(c["fault_time_s"] is None for c in epoch["channels"])

    def test_capture_with_no_arm_has_no_epoch(self, tmp_path):
        report = _run(tmp_path, _two_channel(PERMIT=_levels(12)))
        assert report["epochs"] == []
        assert report["summary"] == {
            "epochs": 0,
            "channels": 0,
            "pass": 0,
            "fail": 0,
            "indeterminate": 0,
            "not_enabled": 0,
        }
        assert (report["verdict"], report["exit_code"]) == (PASS, 0)

    def test_two_faults_before_one_arm_form_one_epoch(self, tmp_path):
        report = _run(
            tmp_path, _two_channel(TRIP=_levels(12, (1, 3.3), (2, 0.0), (4, 3.3), (5, 0.0)))
        )
        assert len(report["epochs"]) == 1
        assert report["epochs"][0]["fault_row"] == 4
        assert _by_name(report, 1, "B")["fault_time_s"] == pytest.approx(4e-6)

    def test_second_arm_without_a_fault_does_not_open_an_epoch(self, tmp_path):
        report = _run(tmp_path, _two_channel(PERMIT=_levels(12, (7, 3.3), (9, 0.0), (10, 3.3))))
        assert len(report["epochs"]) == 1
        assert report["epochs"][0]["arm_row"] == 7
        assert _by_name(report, 1, "A")["verdict"] == PASS

    def test_extra_unreferenced_columns_are_ignored(self, tmp_path):
        report = _run(
            tmp_path,
            _two_channel(SHUTDOWN_OK=_levels(12, (0, 3.3), (2, 0.0), (4, 3.3)), NOTE=_levels(12)),
        )
        assert {"SHUTDOWN_OK", "NOTE"} <= set(report["capture"]["signals"])
        assert _by_name(report, 1, "A")["verdict"] == PASS

    def test_report_records_both_digests_and_the_rule(self, tmp_path):
        report = _run(tmp_path, _two_channel(), _two_channel_rule())
        capture_file, rule_file = tmp_path / "capture.csv", tmp_path / "rule.json"
        assert report["capture"]["sha256"] == hashlib.sha256(capture_file.read_bytes()).hexdigest()
        assert report["rule"]["sha256"] == hashlib.sha256(rule_file.read_bytes()).hexdigest()
        assert report["capture"]["path"] == str(capture_file) and report["capture"]["rows"] == 12
        assert report["rule"]["path"] == str(rule_file)
        assert report["rule"]["timing_tolerance_s"] == 1.5e-6
        assert report["rule"]["fault"] == {
            "signal": "TRIP",
            "threshold": 1.5,
            "polarity": "active_high",
        }
        assert [c["name"] for c in report["rule"]["channels"]] == ["A", "B"]
        assert report["command"] == "transient-rearm-check" and report["success"] is True
        assert "later sample" in report["conventions"]["crossing_time"]


# ---------------------------------------------------------------------------
# Refusals
# ---------------------------------------------------------------------------


class TestRefusals:
    def test_unknown_signal_names(self, tmp_path):
        capture = tmp_path / "capture.csv"
        capture.write_text(_capture_text(GRID, _two_channel()))
        rule = tmp_path / "rule.json"
        rule.write_text(
            json.dumps(_rule(fault={"signal": "NOPE", "threshold": 1.5, "polarity": "active_high"}))
        )
        with pytest.raises(RuleError, match=r"rule fault signal 'NOPE' is not a capture column"):
            check_rearm_edges(capture, rule)
        rule.write_text(json.dumps(_two_channel_rule(channels=[_channel("A", "CMD_A", "MISSING")])))
        with pytest.raises(
            RuleError, match=r"channel 'A' output signal 'MISSING' is not a capture column"
        ):
            check_rearm_edges(capture, rule)
        rule.write_text(
            json.dumps(
                _two_channel_rule(
                    arm={"signal": "GONE", "threshold": 1.5, "polarity": "active_high"}
                )
            )
        )
        with pytest.raises(RuleError, match=r"rule arm signal 'GONE' is not a capture column"):
            check_rearm_edges(capture, rule)

    def test_duplicate_signal_names_in_the_header(self, tmp_path):
        header = ["time_s", "TRIP", "PERMIT", "CMD_A", "DRV_A", "CMD_A", "DRV_B"]
        capture = tmp_path / "capture.csv"
        capture.write_text(_capture_text(GRID, _two_channel(), header=header))
        rule = tmp_path / "rule.json"
        rule.write_text(json.dumps(_two_channel_rule()))
        with pytest.raises(RuleError, match="duplicate signal name 'CMD_A'"):
            check_rearm_edges(capture, rule)

    @pytest.mark.parametrize(
        ("value", "cell"), [(float("nan"), "nan"), (float("inf"), "inf"), (float("-inf"), "-inf")]
    )
    def test_non_finite_values(self, tmp_path, value, cell):
        capture = tmp_path / "capture.csv"
        capture.write_text(_capture_text(GRID, _two_channel(CMD_B=_levels(12, (1, value)))))
        rule = tmp_path / "rule.json"
        rule.write_text(json.dumps(_two_channel_rule()))
        with pytest.raises(RuleError, match=f"row 1, 'CMD_B': non-finite value '{cell}'"):
            check_rearm_edges(capture, rule)

    def test_non_numeric_values(self, tmp_path):
        capture = tmp_path / "capture.csv"
        # .17g renders 3.3 as 3.2999999999999998; row 1's CMD_B is its first occurrence.
        capture.write_text(
            _capture_text(GRID, _two_channel()).replace("3.2999999999999998", "3.3V", 1)
        )
        rule = tmp_path / "rule.json"
        rule.write_text(json.dumps(_two_channel_rule()))
        with pytest.raises(RuleError, match=r"row 1, 'CMD_B': non-numeric value '3.3V'"):
            check_rearm_edges(capture, rule)

    def test_non_monotonic_time(self, tmp_path):
        capture = tmp_path / "capture.csv"
        capture.write_text(_capture_text(GRID[:-1] + [GRID[0]], _two_channel()))
        rule = tmp_path / "rule.json"
        rule.write_text(json.dumps(_two_channel_rule()))
        with pytest.raises(RuleError, match="time_s decreases at row 11"):
            check_rearm_edges(capture, rule)

    def test_duplicate_time(self, tmp_path):
        capture = tmp_path / "capture.csv"
        capture.write_text(_capture_text(GRID[:-1] + [GRID[-2]], _two_channel()))
        rule = tmp_path / "rule.json"
        rule.write_text(json.dumps(_two_channel_rule()))
        with pytest.raises(RuleError, match="duplicate time_s value at row 11"):
            check_rearm_edges(capture, rule)

    def test_fewer_than_two_rows(self, tmp_path):
        capture = tmp_path / "capture.csv"
        capture.write_text(
            _capture_text(GRID[:1], {name: values[:1] for name, values in _two_channel().items()})
        )
        rule = tmp_path / "rule.json"
        rule.write_text(json.dumps(_two_channel_rule()))
        with pytest.raises(RuleError, match="needs at least two rows"):
            check_rearm_edges(capture, rule)

    @pytest.mark.parametrize("missing", ["fault", "arm", "channels", "timing_tolerance_s"])
    def test_missing_top_level_rule_field(self, tmp_path, missing):
        rule = _two_channel_rule()
        del rule[missing]
        rule_file = tmp_path / "rule.json"
        rule_file.write_text(json.dumps(rule))
        with pytest.raises(RuleError, match=f"rule: {missing}"):
            load_rule(rule_file)

    @pytest.mark.parametrize(
        ("field", "message"),
        [
            ("name", "channel 0: name must be a non-empty string"),
            ("command", "channel 0: command: object required"),
            ("output", "channel 0: output: object required"),
            ("max_propagation_s", "channel 0: max_propagation_s: finite number required"),
        ],
    )
    def test_missing_channel_field(self, tmp_path, field, message):
        rule = _two_channel_rule()
        del rule["channels"][0][field]
        rule_file = tmp_path / "rule.json"
        rule_file.write_text(json.dumps(rule))
        with pytest.raises(RuleError, match=message):
            load_rule(rule_file)

    @pytest.mark.parametrize(
        ("field", "message"),
        [
            ("signal", "rule: fault: signal must be a non-empty string"),
            ("threshold", "rule: fault: threshold: finite number required"),
            ("polarity", "rule: fault: polarity must be one of"),
        ],
    )
    def test_missing_edge_field(self, tmp_path, field, message):
        rule = _two_channel_rule()
        del rule["fault"][field]
        rule_file = tmp_path / "rule.json"
        rule_file.write_text(json.dumps(rule))
        with pytest.raises(RuleError, match=message):
            load_rule(rule_file)

    def test_negative_tolerance_and_propagation(self, tmp_path):
        cases = [
            (
                _two_channel_rule(timing_tolerance_s=-1e-9),
                "timing_tolerance_s: must not be negative",
            ),
            (
                _rule(channels=[_channel("A", "CMD_A", "DRV_A", max_propagation_s=-1.0)]),
                "max_propagation_s: must not be negative",
            ),
        ]
        for rule, message in cases:
            rule_file = tmp_path / "rule.json"
            rule_file.write_text(json.dumps(rule))
            with pytest.raises(RuleError, match=message):
                load_rule(rule_file)

    def test_duplicate_channel_names(self, tmp_path):
        rule = _two_channel_rule(
            channels=[_channel("A", "CMD_A", "DRV_A"), _channel("A", "CMD_B", "DRV_B")]
        )
        rule_file = tmp_path / "rule.json"
        rule_file.write_text(json.dumps(rule))
        with pytest.raises(RuleError, match="duplicate channel name 'A'"):
            load_rule(rule_file)

    @pytest.mark.parametrize(
        ("mutate", "message"),
        [
            (lambda r: r.update(fault=1, arm=1, channels=[]), "channels must be a non-empty array"),
            (lambda r: r.clear(), "rule: fault: object required"),
            (lambda r: r["fault"].update(polarity="both"), "polarity must be one of"),
            (
                lambda r: r["fault"].update(threshold=float("nan")),
                "threshold: finite number required",
            ),
            (lambda r: r["fault"].update(threshold=True), "threshold: finite number required"),
            (lambda r: r["fault"].update(threshold="1.5"), "threshold: finite number required"),
            (lambda r: r["fault"].update(extra=1), "unknown field 'extra'"),
            (lambda r: r["channels"][0].update(notes="x"), "channel 0: unknown field 'notes'"),
            (
                lambda r: r.update(timing_tolerance_s=None),
                "timing_tolerance_s: finite number required",
            ),
            (lambda r: r.update(channels={"A": {}}), "channels must be a non-empty array"),
        ],
    )
    def test_rule_shape_refusals(self, tmp_path, mutate, message):
        rule = _two_channel_rule()
        mutate(rule)
        rule_file = tmp_path / "rule.json"
        rule_file.write_text(json.dumps(rule))
        with pytest.raises(RuleError, match=message):
            load_rule(rule_file)

    def test_duplicate_json_key_is_ambiguous(self, tmp_path):
        rule_file = tmp_path / "rule.json"
        rule_file.write_text('{"fault": {"signal": "a"}, "fault": {"signal": "b"}}')
        with pytest.raises(RuleError, match="ambiguous: duplicate object key 'fault'"):
            load_rule(rule_file)

    def test_invalid_json(self, tmp_path):
        rule_file = tmp_path / "rule.json"
        rule_file.write_text("not json")
        with pytest.raises(RuleError, match="not valid JSON"):
            load_rule(rule_file)

    def test_missing_files(self, tmp_path):
        with pytest.raises(RuleError, match="cannot read rule"):
            check_rearm_edges(FIXTURES / "two_channel.csv", tmp_path / "gone.json")
        with pytest.raises(RuleError, match="cannot read capture"):
            check_rearm_edges(tmp_path / "gone.csv", FIXTURES / "two_channel.json")

    @pytest.mark.parametrize(
        ("text", "message"),
        [
            ("", "needs at least two rows \\(got 0\\)"),
            ("\n\n", "needs at least two rows \\(got 0\\)"),
            ("\ufeff", "needs at least two rows \\(got 0\\)"),
            ("t,TRIP\n0,0\n1,0\n", "no time_s column"),
            ("time_s,TRIP,\n0,0,0\n1,0,0\n", "column 2 has an empty header"),
            ("time_s,TRIP\n0,0,0\n1,0\n", "row 0 has 3 values, header has 2"),
            ("time_s,TRIP\n0,\n1,0\n", "row 0, 'TRIP': non-numeric value ''"),
        ],
    )
    def test_capture_shape_refusals(self, tmp_path, text, message):
        capture = tmp_path / "capture.csv"
        capture.write_text(text)
        rule = tmp_path / "rule.json"
        rule.write_text(json.dumps(_two_channel_rule()))
        with pytest.raises(RuleError, match=message):
            check_rearm_edges(capture, rule)


# ---------------------------------------------------------------------------
# Loading primitives and the CLI
# ---------------------------------------------------------------------------


class TestLoading:
    def test_load_rule_and_capture_return_digests(self):
        rule, rule_sha = load_rule(FIXTURES / "two_channel.json")
        capture, capture_sha = load_capture(FIXTURES / "two_channel.csv")
        assert rule_sha == hashlib.sha256((FIXTURES / "two_channel.json").read_bytes()).hexdigest()
        assert (
            capture_sha == hashlib.sha256((FIXTURES / "two_channel.csv").read_bytes()).hexdigest()
        )
        assert [c.name for c in rule.channels] == ["A", "B"]
        assert len(capture.time_s) == 12
        assert set(capture.signals) == {
            "time_s",
            "TRIP",
            "PERMIT",
            "CMD_A",
            "DRV_A",
            "CMD_B",
            "DRV_B",
            "SHUTDOWN_OK",
        }
        epochs = evaluate(capture, rule)
        assert epochs[0]["channels"][1]["reason"] == STALE

    def test_utf8_bom_and_crlf_are_tolerated(self, tmp_path):
        capture = tmp_path / "capture.csv"
        capture.write_bytes(
            b"\xef\xbb\xbf" + _capture_text(GRID, _two_channel()).replace("\n", "\r\n").encode()
        )
        rule = tmp_path / "rule.json"
        rule.write_text(json.dumps(_two_channel_rule()))
        report = check_rearm_edges(capture, rule)
        assert _by_name(report, 1, "B")["reason"] == STALE


class TestCli:
    def test_json_document_through_the_real_parser(self, capsys):
        rc = kct_main(
            [
                "transient-rearm-check",
                str(FIXTURES / "two_channel.csv"),
                str(FIXTURES / "two_channel.json"),
                "--format",
                "json",
            ]
        )
        out = capsys.readouterr().out
        assert rc == 1
        doc = json.loads(out)  # exactly one document owns stdout
        assert doc["command"] == "transient-rearm-check" and doc["success"] is True
        assert (doc["verdict"], doc["exit_code"]) == ("fail", 1)
        assert doc["epochs"][0]["channels"][1]["reason"] == STALE

    def test_text_report(self, capsys):
        rc = run_transient_rearm_check_command(
            _args(FIXTURES / "two_channel.csv", FIXTURES / "two_channel.json", "text")
        )
        out = capsys.readouterr().out
        assert rc == 1
        assert "transient-rearm-check:" in out
        assert f"    {'B':<16} {'fail':<13} {STALE}" in out
        assert f"    {'A':<16} {'pass':<13} {FRESH}" in out
        assert "verdict: fail (1 pass, 1 fail, 0 indeterminate, 0 not_enabled)" in out
        assert "sha256" in out and "no interpolation" in out

    def test_exit_codes(self, capsys, tmp_path):
        rc = run_transient_rearm_check_command(
            _args(FIXTURES / "active_low.csv", FIXTURES / "active_low.json", "text")
        )
        assert rc == 0
        capsys.readouterr()
        rc = run_transient_rearm_check_command(
            _args(FIXTURES / "two_channel.csv", FIXTURES / "two_channel.json", "text")
        )
        assert rc == 1
        capsys.readouterr()
        rule = json.loads((FIXTURES / "two_channel.json").read_text())
        rule["timing_tolerance_s"] = 0.5e-6
        rule_file = tmp_path / "indeterminate.json"
        rule_file.write_text(json.dumps(rule))
        rc = run_transient_rearm_check_command(
            _args(FIXTURES / "two_channel.csv", rule_file, "text")
        )
        assert rc == 2

    def test_refusal_is_a_json_error_document(self, capsys, tmp_path):
        gone = tmp_path / "gone.json"
        rc = run_transient_rearm_check_command(_args(FIXTURES / "two_channel.csv", gone, "json"))
        assert rc == 1
        doc = json.loads(capsys.readouterr().out)
        assert doc == {
            "command": "transient-rearm-check",
            "error": f"cannot read rule {gone}: No such file or directory",
            "success": False,
        }

    def test_refusal_in_text_mode_goes_to_stderr(self, capsys, tmp_path):
        rc = run_transient_rearm_check_command(
            _args(tmp_path / "gone.csv", FIXTURES / "two_channel.json", "text")
        )
        captured = capsys.readouterr()
        assert rc == 1
        assert captured.out == ""
        assert captured.err.startswith("Error: cannot read capture")

    def test_help_names_the_exit_codes(self, capsys):
        with pytest.raises(SystemExit) as exc:
            kct_main(["transient-rearm-check", "--help"])
        assert exc.value.code == 0
        assert "Exit 0 when every enabled channel in every epoch passes" in " ".join(
            capsys.readouterr().out.split()
        )
