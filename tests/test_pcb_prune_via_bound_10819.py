"""``kct pcb prune`` on a redundant back-layer route and dead via branches (Issue #10819).

A four-layer controller carries a 0.20 mm signal net with four front-side SMD
pins.  Its saved route has a front tree to all four pins, a duplicate return on
the back through two vias, a third via on a short dead branch that ends in an
off-centre fragment, and ``kct pcb prune`` proposes removing one segment and
no vias.  The guard that rejects the back path is
``_NetModel.strands_via_layer`` (Issue #8298): cut alone, each via is left
joined on one layer, a ``via_dangling``.  The generic pass never removes a via,
so it cuts the loop's other side or leaves it, unreported.

These tests pin the three outcomes:

* the default pass reports each via-bound branch under ``uncut_loops`` with
  the vias a selected-net run takes, and still removes no via;
* a net named in ``--nets`` that the sidecar does not declare takes the cut
  together with those vias, keeping the front corridor and every terminal;
* a locked via, a via in a pour, a single-terminal net and a declared net keep
  today's behaviour -- the cut is refused or the declared planner runs.
"""

from __future__ import annotations

import json
from itertools import count
from pathlib import Path

import pytest

from kicad_tools.pcb_prune import prune_board
from kicad_tools.schema.pcb import PCB

HEADER = """(kicad_pcb
  (version 20240108)
  (generator "test")
  (generator_version "8.0")
  (general (thickness 1.6))
  (paper "A4")
  (layers
    (0 "F.Cu" signal)
    (1 "In1.Cu" signal)
    (2 "In2.Cu" signal)
    (31 "B.Cu" signal)
    (44 "Edge.Cuts" user)
  )
  (net 0 "")
  (net 1 "/BOOST_B_NEG")
"""

NET = "/BOOST_B_NEG"
W = 0.2
#: The three vias: V1 and V2 close the back path, V3 ends the dead branch.
V1, V2, V3 = (105.0, 100.0), (105.0, 105.0), (105.3, 107.3)
CORRIDOR = ((105.0, 100.0), (105.0, 105.0))

_uid = count(1)


def _pad(ref: str, number: str, x: float, y: float) -> str:
    return (
        f'  (footprint "X:P" (layer "F.Cu") (uuid "f-{ref}") (at {x} {y})\n'
        f'    (property "Reference" "{ref}" (at 0 0 0) (layer "F.SilkS"))\n'
        f'    (pad "{number}" smd rect (at 0 0) (size 1 1) (layers "F.Cu") '
        f'(net 1 "{NET}"))\n'
        "  )\n"
    )


def _seg(a, b, layer="F.Cu", w=W, *, locked=False) -> str:
    lock = "(locked yes) " if locked else ""
    return (
        f"  (segment (start {a[0]} {a[1]}) (end {b[0]} {b[1]}) (width {w}) "
        f'{lock}(layer "{layer}") (net 1) (uuid "s-{next(_uid)}"))\n'
    )


def _via(at, *, locked=False) -> str:
    lock = "(locked yes) " if locked else ""
    return (
        f"  (via (at {at[0]} {at[1]}) (size 0.6) (drill 0.3) "
        f'(layers "F.Cu" "B.Cu") (net 1) {lock}(uuid "v-{next(_uid)}"))\n'
    )


def _zone(at) -> str:
    x, y = at
    return (
        '  (zone (net 1) (net_name "/BOOST_B_NEG") (layer "B.Cu") (name "stitch")\n'
        f"    (polygon (pts (xy {x - 2} {y - 2}) (xy {x + 2} {y - 2}) "
        f"(xy {x + 2} {y + 2}) (xy {x - 2} {y + 2})))\n"
        "  )\n"
    )


#: Four front-side SMD pins: R47 and Q12 on the top run, U11 and C3 below.
PADS = [
    ("R47", "1", 100, 100),
    ("Q12", "1", 110, 100),
    ("U11", "4", 100, 110),
    ("C3", "1", 110, 110),
]
#: The front tree: R47 -> fork1 (V1) -> Q12, fork1 -> fork2 (V2) -> U11 and C3.
FRONT = [
    ((100, 100), (105, 100)),
    ((105, 100), (110, 100)),
    CORRIDOR,  # the front corridor the back path duplicates
    ((105, 105), (100, 105)),
    ((100, 105), (100, 110)),
    ((105, 105), (110, 105)),
    ((110, 105), (110, 110)),
]
#: The duplicate return on the back, through V1 and V2.
BACK = ((105, 100), (105, 105), "B.Cu")
#: A one-via dead branch off fork2 whose last piece ends off-centre inside V3.
DEAD = [((105, 105), (105, 107)), ((105, 107), (105.2, 107.2))]


def _write(
    tmp_path: Path, name: str, pads, segs, vias, *, locked=(), locked_vias=(), zones=()
) -> Path:
    body = HEADER + "".join(_pad(*p) for p in pads)
    for s in segs:
        a, b = s[0], s[1]
        layer = s[2] if len(s) > 2 else "F.Cu"
        w = s[3] if len(s) > 3 else W
        body += _seg(a, b, layer, w, locked=(a, b, layer) in locked)
    for v in vias:
        body += _via(v, locked=v in locked_vias)
    for z in zones:
        body += _zone(z)
    p = tmp_path / name
    p.write_text(body + ")\n")
    return p


def _board(
    tmp_path: Path,
    *,
    lock_corridor=False,
    lock_v1=False,
    zone_at=None,
    extra=(),
    name="b.kicad_pcb",
) -> Path:
    segs = [*FRONT, BACK, *DEAD, *extra]
    locked = {(CORRIDOR[0], CORRIDOR[1], "F.Cu")} if lock_corridor else set()
    return _write(
        tmp_path,
        name,
        PADS,
        segs,
        [V1, V2, V3],
        locked=locked,
        locked_vias={V1} if lock_v1 else set(),
        zones=[zone_at] if zone_at else [],
    )


def _segs(pcb: PCB) -> set:
    return {(tuple(s.start), tuple(s.end), s.layer) for s in pcb.segments}


def _via_at(pcb: PCB, at) -> bool:
    return any(tuple(v.position) == at for v in pcb.vias)


def _joined(pcb: PCB, a, b) -> bool:
    """Are ``a`` and ``b`` joined through coincident endpoints, any layer?"""
    adj: dict[tuple, set] = {}
    for s in pcb.segments:
        adj.setdefault(tuple(s.start), set()).add(tuple(s.end))
        adj.setdefault(tuple(s.end), set()).add(tuple(s.start))
    seen, stack = {a}, [a]
    while stack:
        for q in adj.get(stack.pop(), ()):
            if q not in seen:
                seen.add(q)
                stack.append(q)
    return b in seen


PAD_POINTS = [(100, 100), (110, 100), (100, 110), (110, 110)]


# --- the default pass: report, never a via ---------------------------------------


def test_default_pass_cuts_the_loop_front_side_and_keeps_every_via(tmp_path):
    p = _board(tmp_path)
    pcb, res = prune_board(p, verify_drc=False)
    assert res.stats["segments_removed"] >= 1 and res.stats.get("vias_removed", 0) == 0
    assert len(pcb.vias) == 3
    # The generic pass cannot take the back path (strands_via_layer), so it
    # cuts the loop's front side instead: the corridor goes, the return stays.
    assert (CORRIDOR[0], CORRIDOR[1], "F.Cu") not in _segs(pcb)
    assert (CORRIDOR[0], CORRIDOR[1], "B.Cu") in _segs(pcb)
    for pad in PAD_POINTS:
        assert _joined(pcb, pad, (110, 110))


def test_default_pass_reports_the_dead_branch_with_its_via_and_a_nets_hint(tmp_path):
    p = _board(tmp_path)
    _pcb, res = prune_board(p, verify_drc=False)
    dead = [u for u in res.uncut_loops if u.get("vias") == [list(V3)]]
    assert len(dead) == 1
    assert dead[0]["net"] == NET
    assert dead[0]["reason"] == (
        "removing it would leave a via with nothing attached; the cut is safe with its "
        f"1 via(s) removed too, re-run with --nets {NET}"
    )
    assert dead[0]["terminals"] == ["C3.1", "Q12.1", "R47.1", "U11.4"]
    assert dead[0]["segments"] == [
        "(105.0, 105.0)->(105.0, 107.0) F.Cu",
        "(105.0, 107.0)->(105.2, 107.2) F.Cu",
    ]
    assert dead[0]["segment_ends"][1] == {
        "a": [105.0, 107.0],
        "b": [105.2, 107.2],
        "layer": "F.Cu",
    }
    assert dead[0]["min_width"] == pytest.approx(W)


def test_default_pass_reports_a_back_path_it_cannot_cut_either_side(tmp_path):
    # With the front corridor locked the generic pass can cut neither side of
    # the loop, so the back path is reported with both of its vias.
    p = _board(tmp_path, lock_corridor=True)
    pcb, res = prune_board(p, verify_drc=False)
    assert res.stats["segments_removed"] == 0 and len(pcb.vias) == 3
    back = [u for u in res.uncut_loops if u.get("vias") == [list(V1), list(V2)]]
    assert len(back) == 1
    assert back[0]["segments"] == ["(105.0, 100.0)->(105.0, 105.0) B.Cu"]
    assert back[0]["min_width"] == pytest.approx(W)
    assert back[0]["reason"].endswith(f"re-run with --nets {NET}")


def test_default_pass_reports_a_back_path_no_cut_can_take(tmp_path):
    # A locked via cannot go with the cut, and the locked corridor cannot be
    # cut instead: still reported, now without the --nets hint.
    p = _board(tmp_path, lock_corridor=True, lock_v1=True)
    pcb, res = prune_board(p, verify_drc=False)
    assert res.stats["segments_removed"] == 0 and len(pcb.vias) == 3
    back = [u for u in res.uncut_loops if "(105.0, 100.0)->(105.0, 105.0) B.Cu" in u["segments"]]
    assert len(back) == 1
    assert back[0]["reason"] == "removing it would strand a via on one layer"
    assert back[0]["vias"] == []


# --- a net named in --nets: the cut goes with its vias ---------------------------


def test_selected_net_loses_the_back_path_its_vias_and_the_dead_branch(tmp_path):
    p = _board(tmp_path)
    pcb, res = prune_board(p, verify_drc=False, nets=[NET])
    (plan,) = res.accepted
    assert plan.net_name == NET and res.rejected == [] and res.uncut_loops == []
    assert res.stats["vias_removed"] == 3 and pcb.vias == []
    assert res.stats["segments_removed"] == 3  # the back path and the dead branch
    # The front corridor is the copper that stays, and every pin is still on it.
    assert _segs(pcb) == {(a, b, "F.Cu") for a, b in FRONT}
    assert {tuple(s.start) for s in pcb.segments} | {tuple(s.end) for s in pcb.segments} >= set(
        PAD_POINTS
    )
    reasons = set(plan.reasons.values())
    assert reasons == {"redundant via path (selected net: cut together with its vias)"}
    assert sorted(plan.via_centres) == sorted(plan.remove_vias)
    assert sorted(plan.via_centres.values()) == sorted([V1, V2, V3])


def test_selected_net_cut_passes_native_drc_and_leaves_no_dangling_via(tmp_path):
    from kicad_tools.cli.runner import find_kicad_cli

    if find_kicad_cli() is None:
        pytest.skip("kicad-cli not available")
    p = _board(tmp_path)
    pcb, res = prune_board(p, verify_drc=True, allow_default_rules=True, nets=[NET])
    assert res.drc_verified and res.rejected == []
    assert [pl.net_name for pl in res.accepted] == [NET]
    assert pcb.vias == [] and res.stats["vias_removed"] == 3
    assert _segs(pcb) == {(a, b, "F.Cu") for a, b in FRONT}


def test_selected_net_keeps_a_locked_front_corridor_and_cuts_the_back_path(tmp_path):
    p = _board(tmp_path, lock_corridor=True)
    pcb, res = prune_board(p, verify_drc=False, nets=[NET])
    assert res.uncut_loops == [] and res.rejected == []
    assert res.stats["vias_removed"] == 3 and pcb.vias == []
    assert (CORRIDOR[0], CORRIDOR[1], "F.Cu") in _segs(pcb)
    assert not any(s.layer == "B.Cu" for s in pcb.segments)
    assert all(s.locked for s in pcb.segments if (tuple(s.start), tuple(s.end)) == CORRIDOR)


def test_a_locked_via_keeps_the_back_path(tmp_path):
    p = _board(tmp_path, lock_v1=True)
    pcb, res = prune_board(p, verify_drc=False, nets=[NET])
    # V1 cannot go with the cut, so the back path stays whole; V3's branch still goes.
    assert _via_at(pcb, V1) and _via_at(pcb, V2) and not _via_at(pcb, V3)
    assert res.stats["vias_removed"] == 1
    assert (CORRIDOR[0], CORRIDOR[1], "B.Cu") in _segs(pcb)


def test_a_via_in_a_pour_is_never_taken(tmp_path):
    # A via inside a same-net zone still joins F.Cu tracks to the pour, so it
    # stays; the back path and the via it strands on one layer go, and the
    # front corridor is kept.
    p = _board(tmp_path, zone_at=V1)
    pcb, res = prune_board(p, verify_drc=False, nets=[NET])
    assert _via_at(pcb, V1) and not _via_at(pcb, V2) and not _via_at(pcb, V3)
    assert res.stats["vias_removed"] == 2
    assert (CORRIDOR[0], CORRIDOR[1], "F.Cu") in _segs(pcb)
    assert (CORRIDOR[0], CORRIDOR[1], "B.Cu") not in _segs(pcb)


def test_a_locked_via_keeps_its_dead_branch(tmp_path):
    # The dead branch's via is locked: the cut cannot take it, so the branch
    # stays whole -- a lock is how a via is marked as placed on purpose.
    p = _board(tmp_path)
    text = p.read_text().replace(
        '(via (at 105.3 107.3) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1) ',
        '(via (at 105.3 107.3) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1) (locked yes) ',
    )
    assert text != p.read_text()
    p.write_text(text)
    pcb, res = prune_board(p, verify_drc=False, nets=[NET])
    # The back path's cut is independent and still goes; the dead branch stays
    # (its off-centre end is centred on the locked via, as on any other).
    assert [_via_at(pcb, v) for v in (V1, V2, V3)] == [False, False, True]
    assert res.stats["vias_removed"] == 2
    assert ((105.0, 105.0), (105.0, 107.0), "F.Cu") in _segs(pcb)
    assert ((105.0, 107.0), V3, "F.Cu") in _segs(pcb)


def test_a_track_touching_a_stranded_via_by_body_alone_refuses_the_cut(tmp_path):
    # A track whose centreline passes 0.05 mm off V1's centre is joined to the
    # via in KiCad but only by body in the model, which never relies on that:
    # V1 is not taken, so the back path stays whole.
    p = _board(tmp_path, extra=[((104, 100.05), (106, 100.05))])
    pcb, res = prune_board(p, verify_drc=False, nets=[NET])
    assert _via_at(pcb, V1) and _via_at(pcb, V2) and not _via_at(pcb, V3)
    assert (CORRIDOR[0], CORRIDOR[1], "B.Cu") in _segs(pcb)


def test_a_track_merely_ending_inside_a_taken_via_refuses_the_cut(tmp_path):
    # V1 is kept anchored only by a stub that ends off its centre: without the
    # via that stub would dangle, so the back path stays.
    extra = [((106, 100), (105.25, 100.14))]
    p = _board(tmp_path, extra=extra)
    pcb, res = prune_board(p, verify_drc=False, nets=[NET])
    assert _via_at(pcb, V1) and _via_at(pcb, V2) and not _via_at(pcb, V3)
    assert (CORRIDOR[0], CORRIDOR[1], "B.Cu") in _segs(pcb)


def test_a_fragment_resting_on_a_taken_via_by_overlap_goes_with_the_cut(tmp_path):
    # A fragment leaves the top run and rests on V1 by capsule overlap alone.
    # Once V1 goes it would be a free end, so it is cut too rather than left
    # dangling.
    frag = ((106, 100), (105.35, 100.15))
    p = _board(tmp_path, extra=[frag])
    pcb, res = prune_board(p, verify_drc=False, nets=[NET])
    assert pcb.vias == [] and res.rejected == []
    ends = {tuple(s.start) for s in pcb.segments} | {tuple(s.end) for s in pcb.segments}
    assert (105.35, 100.15) not in ends
    assert _segs(pcb) == {(a, b, "F.Cu") for a, b in FRONT}


def test_a_locked_fragment_on_a_taken_via_refuses_the_cut(tmp_path):
    frag = ((106, 100), (105.35, 100.15), "F.Cu", W)
    p = _board(tmp_path, extra=[frag])
    text = p.read_text().replace(
        "(segment (start 106 100) (end 105.35 100.15) (width 0.2) ",
        "(segment (start 106 100) (end 105.35 100.15) (width 0.2) (locked yes) ",
    )
    assert text != p.read_text()
    p.write_text(text)
    pcb, res = prune_board(p, verify_drc=False, nets=[NET])
    # The locked fragment cannot go with V1, so the back path is kept whole.
    assert _via_at(pcb, V1) and _via_at(pcb, V2) and not _via_at(pcb, V3)


JOG = [
    ((100, 100), (100, 103), "F.Cu", 0.6),
    ((100, 103), (110, 103), "F.Cu", 0.6),
    ((110, 103), (110, 100), "F.Cu", 0.6),
    ((100, 100), (102, 100), "F.Cu", 0.2),
    ((102, 100), (108, 100), "B.Cu", 0.2),
    ((108, 100), (110, 100), "F.Cu", 0.2),
]
JOG_PADS = [("A", "1", 100, 100), ("B", "1", 110, 100)]
JOG_VIAS = [(102, 100), (108, 100)]


def _jog(tmp_path: Path, name: str = "jog.kicad_pcb") -> Path:
    return _write(tmp_path, name, JOG_PADS, JOG, JOG_VIAS)


def test_a_jog_closed_through_vias_goes_and_the_trunk_stays(tmp_path):
    # Issue #8313's fixture without a declaration: named in --nets, the narrow
    # jog and its two vias go and the wide detour trunk stays.
    pcb, res = prune_board(_jog(tmp_path), verify_drc=False, nets=[NET])
    assert pcb.vias == [] and res.stats["vias_removed"] == 2
    assert _segs(pcb) == {(a, b, "F.Cu") for a, b, *_ in JOG[:3]}
    assert _joined(pcb, (100, 100), (110, 100))


def test_wide_keeps_a_selected_nets_via_closed_path_out_of_the_cut(tmp_path):
    # --wide 0.1 puts every jog segment at/above the cut threshold: the jog and
    # its vias are not taken, and the loop is reported as on a declared net.
    pcb, res = prune_board(_jog(tmp_path), verify_drc=False, nets=[NET], wide=0.1)
    assert res.stats.get("vias_removed", 0) == 0 and len(pcb.vias) == 2
    assert not any("selected net" in r for pl in res.accepted for r in pl.reasons.values())
    assert res.uncut_loops and res.uncut_loops[0]["reason"] == "all segments >= --wide"


def test_selected_net_without_a_second_terminal_is_untouched(tmp_path):
    p = _write(tmp_path, "one.kicad_pcb", [("A", "1", 100, 100)], JOG, JOG_VIAS)
    pcb, res = prune_board(p, verify_drc=False, nets=[NET])
    assert res.stats.get("vias_removed", 0) == 0 and len(pcb.vias) == 2
    assert len(pcb.segments) == 6


# --- a declared net keeps the declared-current planner ---------------------------


def test_a_declared_net_keeps_the_declared_planner_even_when_named(tmp_path):
    p = _board(tmp_path)
    declared, res_d = prune_board(p, verify_drc=False, declared_nets={NET}, wide=0.5)
    named, res_n = prune_board(p, verify_drc=False, declared_nets={NET}, wide=0.5, nets=[NET])
    assert _segs(declared) == _segs(named)
    assert res_d.stats == res_n.stats
    assert not any("selected net" in r for pl in res_n.accepted for r in pl.reasons.values())
    assert res_n.uncut_loops == []
    assert not _via_at(named, V3)


# --- the CLI report -----------------------------------------------------------------


def _cli(p: Path, *extra: str) -> int:
    from kicad_tools.cli.commands.pcb import _run_prune_command
    from kicad_tools.cli.parser import create_parser

    args = create_parser().parse_args(["pcb", "prune", str(p), "--format", "json", *extra])
    return _run_prune_command(args, p)


def test_cli_dry_run_lists_the_layer_transfers_a_selected_net_cut_takes(tmp_path, capsys):
    p = _board(tmp_path)
    assert _cli(p, "--nets", NET, "--dry-run", "--no-drc") == 0
    out = json.loads(capsys.readouterr().out)
    assert out["scope"]["nets"] == [NET]
    (net,) = out["nets"]
    assert net["net"] == NET and net["vias_removed"] == 3 and net["segments_removed"] == 3
    assert net["removed_vias"] == [{"at": list(v)} for v in (V1, V2, V3)]
    assert out["removed"] == {"segments": 3, "vias": 3}
    assert out["uncut_loops"] == [] and out["saved"] is False


def test_cli_default_run_reports_the_uncut_branch_in_json_and_text(tmp_path, capsys):
    p = _board(tmp_path, lock_corridor=True)
    assert _cli(p, "--dry-run", "--no-drc") == 0
    out = json.loads(capsys.readouterr().out)
    assert out["removed"] == {"segments": 0, "vias": 0}
    back = [u for u in out["uncut_loops"] if u["vias"] == [list(V1), list(V2)]]
    assert len(back) == 1 and back[0]["reason"].endswith(f"re-run with --nets {NET}")
    assert back[0]["segment_ends"][0] == {
        "a": [105.0, 100.0],
        "b": [105.0, 105.0],
        "layer": "B.Cu",
    }
    assert back[0]["terminals"] == ["C3.1", "Q12.1", "R47.1", "U11.4"]

    from kicad_tools.cli.parser import create_parser

    args = create_parser().parse_args(["pcb", "prune", str(p), "--dry-run", "--no-drc"])
    from kicad_tools.cli.commands.pcb import _run_prune_command

    assert _run_prune_command(args, p) == 0
    text = capsys.readouterr().out
    assert "loop left in place (removing it would strand a via on one layer" in text
    assert f"re-run with --nets {NET}" in text
    assert "(105.0, 100.0)->(105.0, 105.0) B.Cu" in text
    assert "via [105.0, 100.0]" in text and "via [105.0, 105.0]" in text


def test_cli_writes_a_pass_that_only_adds_stubs(tmp_path):
    # Issue #8259's geometry: the only edit is a stub centring an
    # overlap-held end.  It is copper added, so the board is written.
    body = (
        HEADER.replace(f'(net 1 "{NET}")', '(net 1 "SIG")')
        + _pad("A", "1", 100, 100).replace(f'"{NET}"', '"SIG"')
        + _seg((100, 100), (104.82, 100))
        + _via((105, 100.08))
        + ")\n"
    )
    p = tmp_path / "held.kicad_pcb"
    p.write_text(body)
    assert _cli(p, "--no-drc", "--unverified") == 0
    assert len(PCB.load(p).segments) == 3
