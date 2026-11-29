"""`finished-width --pair-groups` screens the checked-in creepage selection (#10881)."""

import contextlib
import json
from types import SimpleNamespace
from uuid import UUID

import pytest

NETS = ("L1", "L2", "GND", "AUX")
EXPANDED = [("L1", "GND"), ("L1", "AUX"), ("L2", "GND"), ("L2", "AUX")]
GROUPS = {
    "groups": {"line": ["L1", "L2"], "control": ["GND", "AUX"]},
    "comparisons": [["line", "control"]],
}


def _board(tmp_path) -> str:
    """Four parallel F.Cu tracks, 2 mm pitch, so every pair clears 12 V at both widths."""
    tracks = [
        f'(segment (start 10 {10 + 2 * i}) (end 60 {10 + 2 * i}) (width 0.5) (layer "F.Cu") '
        f'(net {i + 1}) (uuid "{UUID(int=i + 1)}"))'
        for i in range(len(NETS))
    ]
    nets = " ".join(f'(net {i + 1} "{name}")' for i, name in enumerate(NETS))
    board = tmp_path / "board.kicad_pcb"
    board.write_text(
        '(kicad_pcb (version 20240108) (generator "pcbnew") (general (thickness 1.6)) '
        '(paper "A4") (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user)) '
        f'(net 0 "") {nets} '
        "(gr_rect (start 0 0) (end 80 80) (stroke (width 0.05) (type default)) "
        '(fill none) (layer "Edge.Cuts"))\n' + "\n".join(tracks) + "\n)"
    )
    return str(board)


def _write(tmp_path, name, data) -> str:
    path = tmp_path / name
    path.write_text(data if isinstance(data, str) else json.dumps(data))
    return str(path)


@pytest.fixture
def native(monkeypatch):
    """Replace the pinned-KiCad toolchain and native DRC; yield the list of DRC cases run."""
    from kicad_tools.cli import kicad_toolchain, runner

    calls = []

    @contextlib.contextmanager
    def toolchain(_roots):
        yield SimpleNamespace(kicad_cli="kicad-cli", version="test")

    def drc(stage, out, **_):
        calls.append(stage.parent.name)
        out.write_text(
            json.dumps({"violations": [], "unconnected_items": [], "ignored_checks": []})
        )
        return SimpleNamespace(success=True)

    monkeypatch.setattr(kicad_toolchain, "evidence_toolchain", toolchain)
    monkeypatch.setattr(runner, "run_drc", drc)
    return calls


def _run(capsys, board, *argv) -> tuple[int, object, str]:
    from kicad_tools.cli import main

    rc = main(["finished-width", board, "--allow-default-rules", *argv])
    output = capsys.readouterr()
    receipt = json.loads(output.out) if output.out.strip() else None
    return rc, receipt, output.err


def _states(tmp_path, on, idle=None):
    argv = ["--state", f"on={_write(tmp_path, 'on.json', on)}"]
    if idle is not None:
        argv += ["--state", f"idle={_write(tmp_path, 'idle.json', idle)}"]
    return argv


ON = {"L1": 12, "L2": 12, "GND": 0, "AUX": 0}
IDLE = dict.fromkeys(NETS, 0)


def test_group_only_selection_matches_the_expanded_pairs(tmp_path, capsys, native):
    board = _board(tmp_path)
    states = _states(tmp_path, ON, IDLE)
    explicit = [token for pair in EXPANDED for token in ("--pair", *pair)]
    rc, expected, _ = _run(capsys, board, *states, *explicit)
    grouped_rc, actual, _ = _run(
        capsys, board, *states, "--pair-groups", _write(tmp_path, "groups.json", GROUPS)
    )
    assert (rc, grouped_rc) == (0, 0)
    assert actual == expected
    assert actual["passed"] and native == ["nominal", "upper"] * 2


def test_groups_combine_with_explicit_pairs_and_repeat(tmp_path, capsys, native):
    board = _board(tmp_path)
    states = _states(tmp_path, ON)
    other = {"groups": {"sense": ["L2"], "ref": ["GND"]}, "comparisons": [["sense", "ref"]]}
    rc, receipt, _ = _run(
        capsys,
        board,
        *states,
        "--pair",
        "L1",
        "L2",
        "--pair-groups",
        _write(tmp_path, "groups.json", GROUPS),
        "--pair-groups",
        _write(tmp_path, "other.json", other),
    )
    assert rc == 0
    requested = receipt["cases"]["nominal"]["states"]["on"]["diagnostic"]["requested_pairs"]
    assert [tuple(pair) for pair in requested] == [("L1", "L2"), *EXPANDED]


def test_reversed_duplicate_pairs_behave_like_explicit_pairs(tmp_path, capsys, native):
    board = _board(tmp_path)
    states = _states(tmp_path, ON)
    forward = {"groups": {"line": ["L1"], "control": ["GND"]}, "comparisons": [["line", "control"]]}
    backward = {
        "groups": {"line": ["L1"], "control": ["GND"]},
        "comparisons": [["control", "line"]],
    }
    rc, expected, _ = _run(capsys, board, *states, "--pair", "L1", "GND", "--pair", "GND", "L1")
    grouped_rc, actual, _ = _run(
        capsys,
        board,
        *states,
        "--pair-groups",
        _write(tmp_path, "forward.json", forward),
        "--pair-groups",
        _write(tmp_path, "backward.json", backward),
    )
    assert (rc, grouped_rc) == (0, 0)
    assert actual == expected
    state = actual["cases"]["nominal"]["states"]["on"]
    assert state["diagnostic"]["requested_pairs"] == [["L1", "GND"]]
    assert len(state["pairs"]) == 1


@pytest.mark.parametrize(
    "content",
    [
        None,
        "{not json",
        json.dumps({"groups": {}}),
        json.dumps({"groups": {"line": ["L1"]}, "comparisons": [["line", "line"]]}),
        json.dumps({"groups": {"line": ["L1"]}, "comparisons": [["line", "control"]]}),
    ],
)
def test_invalid_group_file_exits_two_before_native_drc(tmp_path, capsys, native, content):
    board = _board(tmp_path)
    states = _states(tmp_path, ON)
    groups = (
        _write(tmp_path, "groups.json", content)
        if content is not None
        else str(tmp_path / "missing.json")
    )
    rc, receipt, err = _run(capsys, board, *states, "--pair-groups", groups)
    assert (rc, receipt) == (2, None)
    assert err.startswith("finished-width: ") and groups in err
    assert native == []


def test_unknown_net_exits_two_before_native_drc(tmp_path, capsys, native):
    board = _board(tmp_path)
    states = _states(tmp_path, ON)
    unknown = {
        "groups": {"line": ["L1", "NOPE"], "control": ["GND"]},
        "comparisons": [["line", "control"]],
    }
    rc, receipt, err = _run(
        capsys, board, *states, "--pair-groups", _write(tmp_path, "groups.json", unknown)
    )
    assert (rc, receipt) == (2, None)
    assert "NOPE" in err and "board" in err
    assert native == []


def test_net_absent_from_one_state_names_that_state_before_native_drc(tmp_path, capsys, native):
    board = _board(tmp_path)
    idle = {net: 0 for net in NETS if net != "AUX"}
    states = _states(tmp_path, ON, idle)
    groups = _write(tmp_path, "groups.json", GROUPS)
    rc, receipt, err = _run(capsys, board, *states, "--pair-groups", groups)
    assert (rc, receipt) == (2, None)
    assert err.startswith("finished-width: idle: ") and "AUX" in err
    assert native == []


def test_explicit_pair_validation_also_precedes_native_drc(tmp_path, capsys, native):
    board = _board(tmp_path)
    states = _states(tmp_path, ON)
    rc, receipt, err = _run(capsys, board, *states, "--pair", "L1", "NOPE")
    assert (rc, receipt) == (2, None) and "NOPE" in err
    rc, receipt, err = _run(capsys, board, *states, "--pair", "L1", "L1")
    assert (rc, receipt) == (2, None) and "same net" in err
    bounds = {
        **ON,
        "_pair_bounds": [{"nets": ["L1", "GHOST"], "max_dv": 5, "why": "device rating"}],
    }
    rc, receipt, err = _run(capsys, board, *_states(tmp_path, bounds), "--pair", "L1", "GND")
    assert (rc, receipt) == (2, None) and "GHOST" in err
    assert native == []


def test_physical_only_screen_is_unchanged(tmp_path, capsys, native):
    board = _board(tmp_path)
    rc, receipt, err = _run(capsys, board)
    assert (rc, err) == (0, "")
    assert native == ["nominal", "upper"]
    assert receipt["cases"]["nominal"]["states"] == {}


def test_pairs_without_a_state_keep_the_supply_both_error(tmp_path, capsys, native):
    board = _board(tmp_path)
    groups = _write(tmp_path, "groups.json", GROUPS)
    for argv in (
        ["--pair-groups", groups],
        ["--pair", "L1", "GND"],
        ["--state", f"on={_write(tmp_path, 'on.json', ON)}"],
    ):
        rc, receipt, err = _run(capsys, board, *argv)
        assert (rc, receipt) == (2, None)
        assert "Supply both --state and" in err
    assert native == []
