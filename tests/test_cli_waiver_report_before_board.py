"""Shared pre-edit snapshot for the invalidated-waiver report (issue #12349)."""

from pathlib import Path

import pytest

from kicad_tools.cli.utils import waiver_report_before_board
from kicad_tools.schema.pcb import PCB
from kicad_tools.validate.rules import waivers

BOARD = Path("board.kicad_pcb")


@pytest.fixture
def loads(monkeypatch):
    """Record every ``PCB.load`` and return a sentinel instead of parsing."""
    calls: list[Path] = []

    def load(path):
        calls.append(path)
        return "snapshot"

    monkeypatch.setattr(PCB, "load", load)
    return calls


def test_no_sidecar_skips_the_board_load(monkeypatch, loads):
    monkeypatch.setattr(waivers, "discover_waivers_sidecar", lambda _p: None)
    assert waiver_report_before_board(BOARD) is None
    assert loads == []


def test_sidecar_loads_the_board_once(monkeypatch, loads):
    monkeypatch.setattr(waivers, "discover_waivers_sidecar", lambda _p: Path("w.json"))
    assert waiver_report_before_board(BOARD) == "snapshot"
    assert loads == [BOARD]


@pytest.mark.parametrize("failing", ["discover", "load"])
def test_failures_are_silent(monkeypatch, loads, capsys, failing):
    def boom(_p):
        raise ValueError("unreadable")

    if failing == "discover":
        monkeypatch.setattr(waivers, "discover_waivers_sidecar", boom)
    else:
        monkeypatch.setattr(waivers, "discover_waivers_sidecar", lambda _p: Path("w.json"))
        monkeypatch.setattr(PCB, "load", boom)
    assert waiver_report_before_board(BOARD) is None
    assert capsys.readouterr() == ("", "")
