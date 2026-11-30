"""``kct creepage-coverage``: coverage preflight for a grouped creepage review (Issue #10909).

``kct creepage-coverage OLD NEW --peers P [--pair-groups G] [--pair A B]
[--state NAME=MAP]`` lists the nets whose copper changed between two revisions
and the changed-net/peer pairs the selection never requests.  The regression
shape is a changed net the group file lists only as a peer: the selection
resolves every pair it asks for, yet that net's own comparisons against the
other peers and the board outline were never made.

Covers the three never-conflated reasons (``not_requested``,
``missing_voltage`` per selected state, ``absent_conductor``), the JSON
document, the exit codes with and without ``--fail-on-missing``, the unchanged
scoped operation (default exit 0), and the input error paths.
"""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from kicad_tools.cli.commands.creepage_coverage import (
    EXIT_MISSING,
    run_creepage_coverage_command,
)
from kicad_tools.cli.parser import create_parser
from kicad_tools.creepage.coverage import (
    ABSENT_CONDUCTOR,
    MISSING_VOLTAGE,
    NOT_REQUESTED,
    compute_coverage,
    load_peer_groups,
    merge_peer_groups,
)
from kicad_tools.schema.pcb import PCB

from .fixtures import board_coverage_revisions_source

EDGE = "<board edge>"

#: The declared peer groups: every changed net must be compared with each.
PEERS = {
    "storage": ["/CHG", "/STORAGE_POS", "/SRC_NEG"],
    "line": ["/FUSED_LINE"],
    "reference": ["/REF_COND"],
    "edge": [EDGE],
}

#: A selection in the ``kct creepage --pair-groups`` format: the two revised
#: nets against every peer group.  ``/SRC_NEG`` appears only as a storage peer.
GROUPS = {
    "groups": {"revised": ["/CHG", "/STORAGE_POS"], **PEERS},
    "comparisons": [
        ["revised", "storage"],
        ["revised", "line"],
        ["revised", "reference"],
        ["revised", "edge"],
    ],
}

#: Every required pair, oriented (changed net, peer): 2 changed nets x 6 peers,
#: minus the pair the two changed nets share.
ALL_REQUIRED = {
    ("/CHG", "/STORAGE_POS"),
    ("/CHG", "/SRC_NEG"),
    ("/CHG", "/FUSED_LINE"),
    ("/CHG", "/REF_COND"),
    ("/CHG", EDGE),
    ("/SRC_NEG", "/STORAGE_POS"),
    ("/SRC_NEG", "/FUSED_LINE"),
    ("/SRC_NEG", "/REF_COND"),
    ("/SRC_NEG", EDGE),
}

#: The /SRC_NEG regression: its own comparisons the file never asked for.
SRC_NEG_GAPS = {("/SRC_NEG", "/FUSED_LINE"), ("/SRC_NEG", "/REF_COND"), ("/SRC_NEG", EDGE)}

FULL_STATE = {"/CHG": 400, "/STORAGE_POS": 400, "/SRC_NEG": 0, "/FUSED_LINE": 230, "/REF_COND": 0}
#: ``discharged`` omits /STORAGE_POS: the census would leave those pairs unmeasured.
DISCHARGED_STATE = {"/CHG": 0, "/SRC_NEG": 0, "/FUSED_LINE": 0, "/REF_COND": 0, "_edge_voltage": 0}


def _write(tmp_path, name, data):
    path = tmp_path / name
    path.write_text(data if isinstance(data, str) else json.dumps(data))
    return path


def _boards(tmp_path, **kwargs):
    old, new = board_coverage_revisions_source(**kwargs)
    return _write(tmp_path, "old.kicad_pcb", old), _write(tmp_path, "new.kicad_pcb", new)


def _peers_arg(tmp_path, peers=PEERS, name="peers.json"):
    return ["--peers", str(_write(tmp_path, name, peers))]


def _groups_arg(tmp_path, data=GROUPS, name="groups.json"):
    return ["--pair-groups", str(_write(tmp_path, name, data))]


def _state(tmp_path, name, data):
    return ["--state", f"{name}={_write(tmp_path, f'{name}.json', data)}"]


def _argv(tmp_path, *extra, boards=None, peers=PEERS):
    old, new = boards if boards is not None else _boards(tmp_path)
    return [str(old), str(new), *_peers_arg(tmp_path, peers), *extra]


def _run(argv):
    args = create_parser().parse_args(["creepage-coverage", *argv])
    return run_creepage_coverage_command(args)


def _json_run(capsys, argv):
    rc = _run([*argv, "--format", "json"])
    captured = capsys.readouterr()
    assert captured.err == "", captured.err
    return rc, json.loads(captured.out)  # exactly one JSON document on stdout


def _reasons(doc):
    return {tuple(m["nets"]): m["reason"] for m in doc["missing_pairs"]}


# ---------------------------------------------------------------------------
# The regression: a changed net the file lists only as a peer
# ---------------------------------------------------------------------------


def test_changed_net_listed_only_as_a_peer_is_missing(tmp_path, capsys):
    old, new = _boards(tmp_path)
    rc, doc = _json_run(capsys, _argv(tmp_path, *_groups_arg(tmp_path)))

    assert rc == 0  # default exit: an intentional partial screen keeps working
    assert doc["command"] == "creepage-coverage" and doc["success"] is True
    assert doc["old"] == str(old) and doc["new"] == str(new)
    assert doc["changed_nets"] == ["/CHG", "/SRC_NEG"]
    assert doc["states"] == []
    assert doc["peer_groups"] == PEERS

    assert {tuple(pair) for pair in doc["required_pairs"]} == ALL_REQUIRED
    assert doc["required_pair_count"] == 9 and doc["requested_pair_count"] == 9
    assert doc["missing_pair_count"] == len(doc["missing_pairs"]) == 3
    assert doc["complete"] is False

    # Every gap belongs to /SRC_NEG and names the actual peer.
    assert set(_reasons(doc)) == SRC_NEG_GAPS
    for entry in doc["missing_pairs"]:
        assert entry["nets"][0] == "/SRC_NEG"  # (changed net, peer)
        assert entry["reason"] == NOT_REQUESTED and entry["states"] == []


def test_fail_on_missing_exits_nonzero_only_when_pairs_are_missing(tmp_path, capsys):
    incomplete = [*_argv(tmp_path, *_groups_arg(tmp_path)), "--fail-on-missing"]
    assert _run(incomplete) == EXIT_MISSING == 2
    out = capsys.readouterr().out
    assert "INCOMPLETE: 3 of 9 required pair(s)" in out and "exit 2 (--fail-on-missing)" in out

    complete = [
        *_argv(tmp_path, *_groups_arg(tmp_path)),
        "--pair",
        "/FUSED_LINE",
        "/SRC_NEG",
        "--pair",
        "/SRC_NEG",
        "/REF_COND",
        "--pair",
        "/SRC_NEG",
        EDGE,
        "--fail-on-missing",
    ]
    assert _run(complete) == 0
    assert "COMPLETE" in capsys.readouterr().out


def test_text_report_prints_the_actual_pairs(tmp_path, capsys):
    assert _run(_argv(tmp_path, *_groups_arg(tmp_path))) == 0
    out = capsys.readouterr().out
    assert "Changed-copper nets (2): /CHG, /SRC_NEG" in out
    assert "Missing pairs: 3" in out
    for line in ("/SRC_NEG vs /FUSED_LINE", "/SRC_NEG vs /REF_COND", "/SRC_NEG vs <board edge>"):
        assert line in out, out
    assert out.count(NOT_REQUESTED) == 3
    assert "/CHG vs" not in out  # the covered net prints no missing row
    assert "exit 0; pass --fail-on-missing to fail on this" in out
    assert all(line == line.rstrip() for line in out.splitlines())


# ---------------------------------------------------------------------------
# A selection that already covers every changed net
# ---------------------------------------------------------------------------


def test_complete_selection_reports_nothing_missing(tmp_path, capsys):
    everything = {
        "groups": {"power": ["/CHG", "/STORAGE_POS", "/SRC_NEG", "/FUSED_LINE", "/REF_COND"]},
        "comparisons": [["power", "power"]],
    }
    argv = _argv(
        tmp_path,
        *_groups_arg(tmp_path, everything),
        "--pair",
        "/CHG",
        EDGE,
        "--pair",
        "/SRC_NEG",
        EDGE,
        "--fail-on-missing",
    )
    rc, doc = _json_run(capsys, argv)
    assert rc == 0
    assert doc["complete"] is True and doc["missing_pairs"] == []
    assert doc["missing_pair_count"] == 0 and doc["required_pair_count"] == 9
    assert _run(argv) == 0  # text mode, still --fail-on-missing
    out = capsys.readouterr().out
    assert "COMPLETE" in out and "Missing pairs: 0" in out and "INCOMPLETE" not in out


def test_reversed_and_repeated_requests_count_once(tmp_path, capsys):
    argv = _argv(
        tmp_path,
        *_groups_arg(tmp_path),
        "--pair",
        "/FUSED_LINE",
        "/SRC_NEG",
        "--pair",
        "/SRC_NEG",
        "/FUSED_LINE",
        "--pair",
        "/SRC_NEG",
        "/REF_COND",
        "--pair",
        "/CHG",
        "/FUSED_LINE",  # already requested by the group file
    )
    rc, doc = _json_run(capsys, argv)
    assert rc == 0
    assert set(_reasons(doc)) == {("/SRC_NEG", EDGE)}
    # 9 from the group file plus 2 distinct from --pair.
    assert doc["requested_pair_count"] == 11


def test_peer_spelling_may_omit_the_leading_slash(tmp_path, capsys):
    bare = {"storage": ["CHG", "STORAGE_POS", "SRC_NEG"], "line": ["FUSED_LINE"], "edge": [EDGE]}
    rc, doc = _json_run(capsys, _argv(tmp_path, peers=bare))
    assert rc == 0
    assert set(_reasons(doc)) == ALL_REQUIRED - {p for p in ALL_REQUIRED if "/REF_COND" in p}
    assert doc["requested_pair_count"] == 0
    # Printed with the board's own spelling.
    names = {net for pair in doc["required_pairs"] for net in pair}
    assert names == {"/CHG", "/STORAGE_POS", "/SRC_NEG", "/FUSED_LINE", EDGE}


# ---------------------------------------------------------------------------
# Selected states: a requested pair can still lack a potential
# ---------------------------------------------------------------------------


def test_missing_voltage_is_labelled_per_state(tmp_path, capsys):
    argv = [
        *_argv(tmp_path, *_groups_arg(tmp_path)),
        *_state(tmp_path, "charged", FULL_STATE),
        *_state(tmp_path, "discharged", DISCHARGED_STATE),
    ]
    rc, doc = _json_run(capsys, argv)
    assert rc == 0
    assert doc["states"] == ["charged", "discharged"]
    reasons = _reasons(doc)
    assert reasons[("/SRC_NEG", "/FUSED_LINE")] == NOT_REQUESTED
    # Requested by the file, yet unmeasurable in one state: not "not requested".
    assert reasons[("/CHG", "/STORAGE_POS")] == MISSING_VOLTAGE
    assert reasons[("/SRC_NEG", "/STORAGE_POS")] == MISSING_VOLTAGE
    assert doc["missing_pair_count"] == 5
    by_pair = {tuple(m["nets"]): m for m in doc["missing_pairs"]}
    voltage = by_pair[("/CHG", "/STORAGE_POS")]
    assert voltage["states"] == ["discharged"]
    assert voltage["detail"] == "discharged: /STORAGE_POS absent from the voltage map"
    # An unrequested pair is missing in every selected state, under its own label.
    gap = by_pair[("/SRC_NEG", EDGE)]
    assert gap["reason"] == NOT_REQUESTED and gap["states"] == ["charged", "discharged"]

    assert _run([*argv, "--fail-on-missing"]) == EXIT_MISSING
    out = capsys.readouterr().out
    assert "States (2): charged, discharged" in out
    row = next(line for line in out.splitlines() if "/CHG vs /STORAGE_POS" in line)
    assert MISSING_VOLTAGE in row and row.endswith("discharged")
    assert "discharged: /STORAGE_POS absent from the voltage map" in out


def test_states_that_map_every_endpoint_change_nothing(tmp_path, capsys):
    argv = [
        *_argv(tmp_path, *_groups_arg(tmp_path)),
        *_state(tmp_path, "charged", FULL_STATE),
        *_state(tmp_path, "discharged", FULL_STATE),
    ]
    rc, doc = _json_run(capsys, argv)
    assert rc == 0
    assert set(_reasons(doc)) == SRC_NEG_GAPS
    assert all(m["reason"] == NOT_REQUESTED for m in doc["missing_pairs"])
    # The outline never needs a potential: _edge_voltage (or its default) covers it.


# ---------------------------------------------------------------------------
# absent_conductor: not on the NEW board, or no copper there
# ---------------------------------------------------------------------------


def test_absent_conductor_distinguishes_unknown_from_copperless(tmp_path, capsys):
    peers = {"storage": [*PEERS["storage"], "NOCU"], "line": ["/FUSED_LINE", "/GONE"]}
    argv = _argv(tmp_path, *_groups_arg(tmp_path), peers=peers)
    rc, doc = _json_run(capsys, argv)
    assert rc == 0
    reasons = _reasons(doc)
    # Also unrequested -- but the board-level fact outranks the selection gap.
    assert reasons[("/CHG", "NOCU")] == ABSENT_CONDUCTOR
    assert reasons[("/SRC_NEG", "NOCU")] == ABSENT_CONDUCTOR
    assert reasons[("/CHG", "/GONE")] == ABSENT_CONDUCTOR
    assert reasons[("/SRC_NEG", "/GONE")] == ABSENT_CONDUCTOR
    assert reasons[("/SRC_NEG", "/FUSED_LINE")] == NOT_REQUESTED
    assert doc["missing_pair_count"] == 5
    by_pair = {tuple(m["nets"]): m for m in doc["missing_pairs"]}
    assert by_pair[("/CHG", "NOCU")]["detail"] == "NOCU carries no copper on the NEW board"
    assert by_pair[("/SRC_NEG", "/GONE")]["detail"] == "/GONE not found on the NEW board"
    assert by_pair[("/CHG", "NOCU")]["states"] == []

    assert _run([*argv, "--fail-on-missing"]) == EXIT_MISSING
    out = capsys.readouterr().out
    assert "NOCU carries no copper on the NEW board" in out
    assert "/GONE not found on the NEW board" in out


def test_changed_net_that_lost_all_copper_is_absent_on_new(tmp_path, capsys):
    boards = _boards(tmp_path, new_drops="/SRC_NEG")
    rc, doc = _json_run(capsys, _argv(tmp_path, *_groups_arg(tmp_path), boards=boards))
    assert rc == 0
    # Its copper changed (it vanished), so it is listed -- and nothing on NEW can be measured.
    assert doc["changed_nets"] == ["/CHG", "/SRC_NEG"]
    assert set(_reasons(doc)) == {p for p in ALL_REQUIRED if "/SRC_NEG" in p}
    assert {m["reason"] for m in doc["missing_pairs"]} == {ABSENT_CONDUCTOR}
    assert {m["detail"] for m in doc["missing_pairs"]} == {
        "/SRC_NEG carries no copper on the NEW board"
    }


def test_unfilled_zone_outline_is_a_trigger_but_not_a_conductor(tmp_path, capsys):
    old, new = _boards(tmp_path)
    zone = (
        '  (zone (net 6) (net_name "NOCU") (layer "F.Cu") '
        "(polygon (pts (xy 130 112) (xy 134 112) (xy 134 114) (xy 130 114))))\n"
    )
    new.write_text(new.read_text().rstrip()[:-1] + zone + ")\n")
    rc, doc = _json_run(capsys, _argv(tmp_path, *_groups_arg(tmp_path), boards=(old, new)))
    assert rc == 0
    assert doc["changed_nets"] == ["/CHG", "/SRC_NEG", "NOCU"]
    nocu_pairs = {
        ("NOCU", net)
        for net in ("/CHG", "/STORAGE_POS", "/SRC_NEG", "/FUSED_LINE", "/REF_COND", EDGE)
    }
    reasons = _reasons(doc)
    assert all(reasons[pair] == ABSENT_CONDUCTOR for pair in nocu_pairs)
    assert set(reasons) == SRC_NEG_GAPS | nocu_pairs
    assert {m["detail"] for m in doc["missing_pairs"] if m["reason"] == ABSENT_CONDUCTOR} == {
        "NOCU carries no copper on the NEW board"
    }


# ---------------------------------------------------------------------------
# Changed-copper derivation
# ---------------------------------------------------------------------------


def test_no_changed_copper_is_a_complete_report(tmp_path, capsys):
    old, _ = _boards(tmp_path)
    argv = _argv(tmp_path, "--fail-on-missing", boards=(old, old))
    rc, doc = _json_run(capsys, argv)
    assert rc == 0
    assert doc["changed_nets"] == [] and doc["required_pairs"] == [] and doc["complete"] is True
    assert _run(argv) == 0
    out = capsys.readouterr().out
    assert "Changed-copper nets (0): none" in out
    assert "COMPLETE: no net changed copper between OLD and NEW" in out


def test_non_copper_edits_are_not_triggers(tmp_path, capsys):
    old, _ = _boards(tmp_path)
    edge = '(gr_line (start 100 100) (end 140 100) (layer "Edge.Cuts") (width 0.1))'
    assert edge in old.read_text()
    new = _write(
        tmp_path, "new.kicad_pcb", old.read_text().replace(edge, edge.replace("0.1", "0.2"))
    )
    rc, doc = _json_run(capsys, _argv(tmp_path, "--fail-on-missing", boards=(old, new)))
    assert rc == 0 and doc["changed_nets"] == [] and doc["complete"] is True


def test_reassigned_pad_changes_both_nets(tmp_path, capsys):
    old, _ = _boards(tmp_path)
    pad_net = '\n      (net 5 "/REF_COND"))'
    assert pad_net in old.read_text()
    reassigned = _write(
        tmp_path,
        "reassigned.kicad_pcb",
        old.read_text().replace(pad_net, pad_net.replace('5 "/REF_COND"', '1 "/CHG"')),
    )
    rc, doc = _json_run(capsys, _argv(tmp_path, boards=(old, reassigned)))
    # /REF_COND lost a pad to /CHG: both nets' copper changed, no track did.
    assert rc == 0
    assert doc["changed_nets"] == ["/CHG", "/REF_COND"]


# ---------------------------------------------------------------------------
# Declarations
# ---------------------------------------------------------------------------


def test_group_file_is_accepted_as_the_peer_declaration(tmp_path, capsys):
    old, new = _boards(tmp_path)
    groups = _write(tmp_path, "groups.json", GROUPS)
    rc, doc = _json_run(
        capsys, [str(old), str(new), "--peers", str(groups), "--pair-groups", str(groups)]
    )
    assert rc == 0
    assert doc["peer_groups"] == GROUPS["groups"]
    # Every group is a peer now; the file's own comparisons still cover /CHG
    # against all of them, and still never ask for /SRC_NEG's own pairs.
    assert set(_reasons(doc)) == SRC_NEG_GAPS


def test_several_peer_files_merge_and_a_repeated_group_is_an_error(tmp_path):
    a = load_peer_groups(_write(tmp_path, "a.json", {"storage": ["/CHG"]}))
    b = load_peer_groups(_write(tmp_path, "b.json", {"edge": [EDGE]}))
    assert merge_peer_groups([a, b]) == {"storage": ["/CHG"], "edge": [EDGE]}
    with pytest.raises(ValueError, match="declared more than once"):
        merge_peer_groups([a, {"storage": ["/STORAGE_POS"]}])


def test_peer_declaration_shapes(tmp_path):
    assert load_peer_groups(_write(tmp_path, "bare.json", PEERS)) == PEERS
    # The --pair-groups wrapper: groups taken, comparisons ignored.
    wrapped = {"groups": PEERS, "comparisons": [["storage", "edge"]]}
    assert load_peer_groups(_write(tmp_path, "wrapped.json", wrapped)) == PEERS
    with pytest.raises(ValueError, match="duplicate key"):
        load_peer_groups(_write(tmp_path, "dup.json", '{"storage": ["/CHG"], "storage": ["/GND"]}'))


@pytest.mark.parametrize(
    "data",
    [
        [],
        {},
        {"storage": []},
        {"storage": "CHG"},
        {"": ["/CHG"]},
        {"storage": ["/CHG", ""]},
        {"storage": ["/CHG", 3]},
        {"groups": []},
    ],
)
def test_invalid_peer_declarations_are_rejected(tmp_path, data):
    with pytest.raises(ValueError):
        load_peer_groups(_write(tmp_path, "peers.json", data))


# ---------------------------------------------------------------------------
# Input errors
# ---------------------------------------------------------------------------


def test_input_errors_are_json_documents_with_exit_one(tmp_path, capsys):
    old, new = _boards(tmp_path)
    base = [str(old), str(new)]
    peers = _peers_arg(tmp_path)

    def fails(argv, fragment):
        rc = _run([*argv, "--format", "json"])
        assert rc == 1, argv
        captured = capsys.readouterr()
        assert captured.err == ""
        doc = json.loads(captured.out)
        assert set(doc) == {"command", "error", "success"}
        assert doc["command"] == "creepage-coverage" and doc["success"] is False
        assert fragment in doc["error"], doc

    fails([*base, "--peers", str(tmp_path / "nope.json")], "reading --peers")
    fails([*base, "--peers", str(_write(tmp_path, "bad.json", "[]"))], "reading --peers")
    fails(
        [
            *base,
            *_peers_arg(tmp_path, {"storage": ["/CHG"]}, "p1.json"),
            *_peers_arg(tmp_path, {"storage": ["/STORAGE_POS"]}, "p2.json"),
        ],
        "declared more than once",
    )
    fails([*base, *peers, "--pair-groups", str(tmp_path / "g.json")], "reading --pair-groups")
    fails([*base, *peers, "--state", "nomap.json"], "NAME=FILE")
    fails([*base, *peers, "--state", "a=missing.json"], "voltage-map file not found")
    fails(
        [*base, *peers, "--state", f"a={_write(tmp_path, 'broken.json', '{not json')}"], "state 'a'"
    )
    fails(
        [*base, *peers, *_state(tmp_path, "a", FULL_STATE), *_state(tmp_path, "a", FULL_STATE)],
        "NAME=FILE",
    )
    fails([*base, *peers, *_state(tmp_path, "a", [1, 2])], "state 'a'")
    fails(
        [*base, *peers, *_state(tmp_path, "a", {"/CHG": "high"})], "invalid voltage map: state 'a'"
    )
    fails([str(tmp_path / "missing.kicad_pcb"), *base[1:], *peers], "path not found")
    fails([str(tmp_path), *base[1:], *peers], "is a directory")
    fails(
        [
            str(_write(tmp_path, "junk.kicad_pcb", "(kicad_pcb (version 20240108")),
            *base[1:],
            *peers,
        ],
        "cannot load",
    )


def test_input_errors_are_prose_on_stderr_in_text_mode(tmp_path, capsys):
    old, new = _boards(tmp_path)
    assert _run([str(old), str(new), "--peers", str(tmp_path / "nope.json")]) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and "Error: reading --peers" in captured.err


def test_peers_is_required():
    with pytest.raises(SystemExit) as exc:
        create_parser().parse_args(["creepage-coverage", "old.kicad_pcb", "new.kicad_pcb"])
    assert exc.value.code == 2


# ---------------------------------------------------------------------------
# The computation behind the command
# ---------------------------------------------------------------------------


def test_compute_coverage_matches_nets_by_the_new_board(tmp_path):
    old, new = _boards(tmp_path)
    result = compute_coverage(
        PCB.load(old),
        PCB.load(new),
        peers={"storage": ["CHG", "STORAGE_POS", "SRC_NEG"]},
        requested=[("/SRC_NEG", "CHG")],  # slash-stripped spelling, reversed order
        states={"s": {"/CHG": 1}},
    )
    assert result.changed_nets == ["/CHG", "/SRC_NEG"]
    assert result.complete is False
    assert [m.nets for m in result.missing_pairs if m.reason == MISSING_VOLTAGE] == [
        ("/CHG", "/SRC_NEG")
    ]
    assert result.to_dict()["missing_pairs"][0]["states"] == ["s"]


# ---------------------------------------------------------------------------
# REV:path sides
# ---------------------------------------------------------------------------


def test_rev_path_sides(tmp_path, monkeypatch, capsys):
    if shutil.which("git") is None:
        pytest.skip("git not installed")
    repo = tmp_path / "repo"
    repo.mkdir()
    board = repo / "board.kicad_pcb"
    old, new = board_coverage_revisions_source()
    board.write_text(old)
    env = ["-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), *env, "commit", "-qm", "r1"], check=True)
    board.write_text(new)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), *env, "commit", "-qm", "r2"], check=True)
    (repo / "peers.json").write_text(json.dumps(PEERS))
    monkeypatch.chdir(repo)

    rc, doc = _json_run(
        capsys, ["HEAD~1:board.kicad_pcb", "HEAD:board.kicad_pcb", "--peers", "peers.json"]
    )
    assert rc == 0
    assert doc["old"] == "HEAD~1:board.kicad_pcb" and doc["new"] == "HEAD:board.kicad_pcb"
    assert doc["changed_nets"] == ["/CHG", "/SRC_NEG"]
    assert set(_reasons(doc)) == ALL_REQUIRED

    rc, doc = _json_run(
        capsys, ["nosuchrev:board.kicad_pcb", "board.kicad_pcb", "--peers", "peers.json"]
    )
    assert rc == 1 and "unknown git revision 'nosuchrev'" in doc["error"]
