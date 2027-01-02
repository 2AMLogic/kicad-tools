"""Noise reduction in detect-mistakes checks (issue #8663)."""

from __future__ import annotations

import math
import random
from itertools import combinations
from pathlib import Path
from types import SimpleNamespace

import pytest

from kicad_tools.explain.checks import acid_trap
from kicad_tools.explain.checks.acid_trap import AcidTrapCheck
from kicad_tools.explain.checks.bypass import BypassCapDistanceCheck
from kicad_tools.explain.checks.connectivity import PullUpResistorCheck
from kicad_tools.explain.checks.crystal import CrystalTraceLengthCheck
from kicad_tools.explain.checks.power import PowerTraceWidthCheck
from kicad_tools.schema.pcb import PCB, Segment

from .test_decoupling_association import make_sheet

_HEADER = """(kicad_pcb
  (version 20240108)
  (generator "test")
  (general (thickness 1.6))
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
  (net 0 "")
  (net 1 "+3V3")
  (net 2 "GND")
  (net 3 "SIG")
  (net 4 "XIN")
  (net 5 "NRST")
"""


def _load(tmp_path: Path, body: str) -> PCB:
    path = tmp_path / "board.kicad_pcb"
    path.write_text(_HEADER + body + ")\n")
    return PCB.load(str(path))


def _cap(ref: str, x: float) -> str:
    return f"""
  (footprint "Capacitor_SMD:C_0402" (layer "F.Cu") (at {x} 10)
    (property "Reference" "{ref}") (property "Value" "100nF")
    (pad "1" smd rect (at -0.5 0) (size 0.5 0.5) (layers "F.Cu") (net 1 "+3V3"))
    (pad "2" smd rect (at 0.5 0) (size 0.5 0.5) (layers "F.Cu") (net 2 "GND")))
"""


def _ic(ref: str, x: float) -> str:
    return f"""
  (footprint "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm" (layer "F.Cu") (at {x} 10)
    (property "Reference" "{ref}") (property "Value" "IC")
    (pad "1" smd rect (at -2 0) (size 1 1) (layers "F.Cu") (net 1 "+3V3"))
    (pad "2" smd rect (at -1 0) (size 1 1) (layers "F.Cu") (net 2 "GND"))
    (pad "3" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 3 "SIG"))
    (pad "4" smd rect (at 1 0) (size 1 1) (layers "F.Cu") (net 3 "SIG")))
"""


def _bypass_schematic(tmp_path: Path) -> None:
    """C1 is drawn beside U1 (not U2) on the shared +3V3 rail (issue #10141)."""
    make_sheet(
        tmp_path / "board.kicad_sch",
        [
            ("U1", 50.8, 50.8, "+3V3", None),
            ("U2", 101.6, 50.8, "+3V3", None),
            ("C1", 55.88, 50.8, "+3V3", None),
        ],
        [(50.8, 50.8, 55.88, 50.8)],
    )


def test_bypass_one_finding_per_cap_and_pairs_its_designated_ic(tmp_path: Path) -> None:
    # C1 sits beside U1; U2 is far away on the same rail.
    pcb = _load(tmp_path, _ic("U1", 20) + _ic("U2", 80) + _cap("C1", 17.5))
    _bypass_schematic(tmp_path)
    assert BypassCapDistanceCheck().check(pcb) == []


def test_bypass_far_cap_warns_once_even_with_two_ics(tmp_path: Path) -> None:
    pcb = _load(tmp_path, _ic("U1", 20) + _ic("U2", 80) + _cap("C1", 50))
    _bypass_schematic(tmp_path)
    mistakes = BypassCapDistanceCheck().check(pcb)
    assert len(mistakes) == 1
    assert mistakes[0].components == ["C1", "U1"]


def _seg(x1, y1, x2, y2, w=0.25, net=3, layer="F.Cu") -> str:
    return (
        f'(segment (start {x1} {y1}) (end {x2} {y2}) (width {w}) (layer "{layer}") (net {net}))\n'
    )


def _vertex(deg: float) -> str:
    r = math.radians(deg)
    return _seg(0, 0, 5, 0) + _seg(0, 0, 5 * math.cos(r), 5 * math.sin(r))


def test_acid_trap_tolerates_rounded_right_angle(tmp_path: Path) -> None:
    assert AcidTrapCheck().check(_load(tmp_path, _vertex(89.7))) == []


def test_acid_trap_still_flags_acute_and_prints_true_angle(tmp_path: Path) -> None:
    mistakes = AcidTrapCheck().check(_load(tmp_path, _vertex(45)))
    assert len(mistakes) == 1
    assert "45.0°" in mistakes[0].explanation


def test_acid_trap_skips_collinear_overlap(tmp_path: Path) -> None:
    assert AcidTrapCheck().check(_load(tmp_path, _seg(0, 0, 5, 0) + _seg(0, 0, 3, 0))) == []


# --- Junction pair search (issue #12071) ------------------------------------
#
# The check no longer compares every same-net, same-layer pair: a spatial
# search drops the pairs whose endpoints cannot be within the junction
# tolerance.  These tests hold it to the all-pairs walk it replaced.

_TOL = acid_trap._JUNCTION_TOL
_INSIDE = math.nextafter(_TOL, 0.0)  # largest per-axis offset that still joins
_OUTSIDE = math.nextafter(_TOL, 1.0)


def _track(start, end, net=3, layer="F.Cu") -> Segment:
    return Segment(start=start, end=end, width=0.25, layer=layer, net_number=net)


def _stub_board(segments) -> SimpleNamespace:
    """The two members ``AcidTrapCheck.check`` reads, around exact coordinates."""
    return SimpleNamespace(segments=segments, get_net=lambda number: None)


class _RecordingCheck(AcidTrapCheck):
    """Records every endpoint test the check makes, in order."""

    def __init__(self) -> None:
        self.tested: list[tuple[Segment, Segment, tuple[float, float] | None]] = []

    def _find_junction(self, seg1, seg2):
        junction = super()._find_junction(seg1, seg2)
        self.tested.append((seg1, seg2, junction))
        return junction


def _tested(recording: _RecordingCheck, segments) -> list[tuple[int, int, object]]:
    """The recorded endpoint tests as ``(i, j, junction)``; by identity, as duplicates compare equal."""
    index = {id(seg): n for n, seg in enumerate(segments)}
    return [(index[id(a)], index[id(b)], at) for a, b, at in recording.tested]


def _all_pairs_junctions(segments) -> list[tuple[int, int, tuple[float, float]]]:
    """``(i, j, junction)`` for every pair the exhaustive walk joins, in its order."""
    check = AcidTrapCheck()
    groups: dict[tuple[int, str], list[int]] = {}
    for n, seg in enumerate(segments):
        groups.setdefault((seg.net_number, seg.layer), []).append(n)
    return [
        (i, j, junction)
        for members in groups.values()
        for i, j in combinations(members, 2)
        if (junction := check._find_junction(segments[i], segments[j])) is not None
    ]


def _all_pairs(segments, margin):
    return combinations(range(len(segments)), 2)


def _assert_matches_all_pairs_walk(monkeypatch, segments) -> _RecordingCheck:
    board = _stub_board(segments)
    recording = _RecordingCheck()
    mistakes = recording.check(board)
    joined = [test for test in _tested(recording, segments) if test[2] is not None]
    assert joined == _all_pairs_junctions(segments)
    with monkeypatch.context() as exhaustive:
        exhaustive.setattr(acid_trap, "nearby_segment_pairs", _all_pairs)
        assert mistakes == AcidTrapCheck().check(board)
    return recording


def _boundary_tracks() -> list[Segment]:
    hub = (0.0, 0.0)  # offsets from the origin are exact, so 0.01 is the boundary itself
    short_tip = (0.004, 0.003)  # a leg shorter than the tolerance
    tracks = [
        _track((-5.0, 0.0), hub),  # 0: carrier ending at the hub
        _track((0.009, 0.009), (3.0, 4.0)),  # 1: diagonal offset inside the tolerance
        _track((_TOL, 0.0), (4.0, -3.0)),  # 2: exactly the tolerance on x: not the hub
        _track((_INSIDE, -_INSIDE), (5.0, -1.0)),  # 3: just inside on both axes
        _track((0.0, _TOL), (-3.0, 5.0)),  # 4: exactly the tolerance on y
        _track((-_OUTSIDE, 0.0), (-4.0, 1.0)),  # 5: just outside
        _track((0.009, 0.009), (3.0, 4.0)),  # 6: duplicate of 1
        _track((3.0, 4.0), (0.009, 0.009)),  # 7: 1 reversed
        _track(hub, short_tip),  # 8: short leg, both ends within the hub's tolerance
        _track(short_tip, (2.0, 6.0)),  # 9: continues from the short leg
        _track((30.0, 0.0), (35.0, 0.0)),  # 10
        _track((35.0, 0.0), (30.0, 0.0)),  # 11: 10 reversed, so both ends match
        _track((35.0, 0.0), (30.0, 2.0)),  # 12: acute at the shared end of 10 and 11
        # Same coordinates on another net and another layer must stay apart.
        _track((0.009, 0.009), (3.0, 4.0), net=4),  # 13
        _track((0.009, 0.009), (3.0, 4.0), layer="B.Cu"),  # 14
    ]
    # A distant run, so the group is large enough to be searched spatially.
    tracks += [_track((100.0 + k, 50.0), (101.0 + k, 50.0)) for k in range(12)]
    return tracks


def test_acid_trap_pair_search_keeps_every_boundary_junction(monkeypatch) -> None:
    tracks = _boundary_tracks()
    recording = _assert_matches_all_pairs_walk(monkeypatch, tracks)
    tested = _tested(recording, tracks)
    joined = {(i, j) for i, j, at in tested if at is not None}
    # Strict per-axis tolerance: a (0.009, 0.009) diagonal and the last float
    # below 0.01 join the hub; exactly 0.01 and the first float above do not.
    assert {(0, 1), (0, 3), (0, 6), (0, 7), (0, 8), (0, 9)} <= joined
    assert not {(0, 2), (0, 4), (0, 5)} & joined
    assert {(10, 11), (10, 12), (11, 12)} <= joined
    # Spatially searched: far fewer endpoint tests than the 300 same-group pairs.
    assert len(tested) < 100
    # The copies of track 1 on another net and another layer are never compared with it.
    assert not {(0, 13), (0, 14), (1, 13), (1, 14)} & {(i, j) for i, j, _at in tested}


@pytest.mark.parametrize("seed", range(6))
def test_acid_trap_pair_search_matches_all_pairs_on_jittered_lattice(monkeypatch, seed) -> None:
    # Endpoints sit on a coarse lattice, each nudged by an offset at or beside
    # the tolerance, so most shared vertices are boundary cases on some axis.
    rng = random.Random(seed)
    nudges = [0.0, 0.0, 0.004, -0.004, 0.009, -0.009, _INSIDE, -_INSIDE, _TOL, -_TOL, 0.011]

    def point() -> tuple[float, float]:
        return (rng.randrange(5) + rng.choice(nudges), rng.randrange(5) + rng.choice(nudges))

    tracks = [_track(point(), point(), net=rng.choice([3, 3, 3, 4])) for _ in range(90)]
    recording = _assert_matches_all_pairs_walk(monkeypatch, tracks)
    assert any(at is not None for _a, _b, at in recording.tested)


def test_acid_trap_long_sparse_chain_compares_only_touching_tracks() -> None:
    count = 400
    # A zigzag: every vertex is a 36.9 deg fold, and only consecutive tracks touch.
    points = [(float(k), 3.0 * (k % 2)) for k in range(count + 1)]
    tracks = [_track(points[k], points[k + 1]) for k in range(count)]
    recording = _RecordingCheck()
    mistakes = recording.check(_stub_board(tracks))
    assert len(mistakes) == count - 1
    assert {m.measurements["angle_deg"] for m in mistakes} == {36.9}
    # 399 neighbours, not the 79,800 pairs of the exhaustive walk.
    assert len(recording.tested) == count - 1


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_acid_trap_non_finite_endpoint_keeps_the_exhaustive_walk(monkeypatch, bad) -> None:
    def unexpected(segments, margin):
        raise AssertionError("non-finite coordinates must not reach the spatial index")

    monkeypatch.setattr(acid_trap, "nearby_segment_pairs", unexpected)
    tracks = _boundary_tracks()
    tracks.append(_track((bad, 0.0), (0.0, 0.0)))  # its finite end still meets the hub
    recording = _RecordingCheck()
    recording.check(_stub_board(tracks))
    joined = [test for test in _tested(recording, tracks) if test[2] is not None]
    assert joined == _all_pairs_junctions(tracks)
    assert (0, len(tracks) - 1, (0.0, 0.0)) in joined
    in_group = sum(seg.net_number == 3 and seg.layer == "F.Cu" for seg in tracks)
    assert len(recording.tested) == math.comb(in_group, 2)


def test_acid_trap_small_group_is_not_indexed(monkeypatch) -> None:
    searched = []

    def recorded(segments, margin):
        searched.append((len(segments), margin))
        return _all_pairs(segments, margin)

    monkeypatch.setattr(acid_trap, "nearby_segment_pairs", recorded)
    limit = acid_trap._PAIR_SEARCH_MIN_SEGMENTS
    points = [(float(k), 3.0 * (k % 2)) for k in range(limit + 1)]
    chain = [_track(points[k], points[k + 1]) for k in range(limit)]
    assert len(AcidTrapCheck().check(_stub_board(chain[:-1]))) == limit - 2
    assert searched == []
    assert len(AcidTrapCheck().check(_stub_board(chain))) == limit - 1
    assert searched == [(limit, _TOL)]


def _xtal(ref: str, name: str, pads: str) -> str:
    return f"""
  (footprint "{name}" (layer "F.Cu") (at 10 10)
    (property "Reference" "{ref}") (property "Value" "8MHz")
    {pads})
"""


_XTAL_PADS = """
    (pad "1" smd rect (at -1 0) (size 1 1) (layers "F.Cu") (net 4 "XIN"))
    (pad "2" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 2 "GND"))
    (pad "3" smd rect (at 1 0) (size 1 1) (layers "F.Cu") (net 4 "XIN"))
"""
_LONG_XIN = _seg(0, 0, 15, 0, net=4)


def test_crystal_long_trace_warns_once_despite_two_pads_on_net(tmp_path: Path) -> None:
    body = _xtal("Y1", "Crystal:Crystal_SMD_3225-4Pin", _XTAL_PADS) + _LONG_XIN
    mistakes = CrystalTraceLengthCheck().check(_load(tmp_path, body))
    assert len(mistakes) == 1


def test_crystal_ignores_supply_nets(tmp_path: Path) -> None:
    pads = _XTAL_PADS + '(pad "4" smd rect (at 2 0) (size 1 1) (layers "F.Cu") (net 2 "GND"))'
    body = _xtal("Y1", "Crystal:Crystal_SMD_3225-4Pin", pads) + _seg(0, 0, 30, 0, net=2)
    assert CrystalTraceLengthCheck().check(_load(tmp_path, body)) == []


def test_active_oscillator_is_not_a_crystal_node(tmp_path: Path) -> None:
    pads = """
    (pad "1" smd rect (at -1 0) (size 1 1) (layers "F.Cu") (net 1 "+3V3"))
    (pad "2" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 2 "GND"))
    (pad "3" smd rect (at 1 0) (size 1 1) (layers "F.Cu") (net 4 "XIN"))
    """
    body = _xtal("X1", "Oscillator:Oscillator_SMD_4Pin", pads) + _LONG_XIN
    assert CrystalTraceLengthCheck().check(_load(tmp_path, body)) == []


_VIA = '(via (at 0 0) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1))\n'
_ZONE = """(zone (net 1) (net_name "+3V3") (layer "B.Cu")
  (connect_pads (clearance 0.2)) (min_thickness 0.2)
  (polygon (pts (xy -5 -5) (xy 50 -5) (xy 50 50) (xy -5 50))))
"""


def test_power_via_stub_into_plane_is_skipped(tmp_path: Path) -> None:
    body = _ZONE + _VIA + _seg(0, 0, 1.5, 0, w=0.2, net=1)
    assert PowerTraceWidthCheck().check(_load(tmp_path, body)) == []


def test_power_long_narrow_trace_still_warns_with_plane(tmp_path: Path) -> None:
    body = _ZONE + _VIA + _seg(0, 0, 20, 0, w=0.2, net=1)
    assert len(PowerTraceWidthCheck().check(_load(tmp_path, body))) == 1


def test_power_narrow_stub_without_plane_still_warns(tmp_path: Path) -> None:
    body = _VIA + _seg(0, 0, 1.5, 0, w=0.2, net=1)
    assert len(PowerTraceWidthCheck().check(_load(tmp_path, body))) == 1


_RESET = """
  (footprint "Package_SO:SOIC-8" (layer "F.Cu") (at 10 10)
    (property "Reference" "U1") (property "Value" "MCU")
    (pad "1" smd rect (at -1 0) (size 1 1) (layers "F.Cu") (net 5 "NRST")))
  (footprint "Button_Switch_SMD:SW" (layer "F.Cu") (at 20 10)
    (property "Reference" "SW1") (property "Value" "RST")
    (pad "1" smd rect (at -1 0) (size 1 1) (layers "F.Cu") (net 5 "NRST")))
"""


def test_reset_without_pullup_is_info_not_warning(tmp_path: Path) -> None:
    mistakes = PullUpResistorCheck().check(_load(tmp_path, _RESET))
    assert [m.severity for m in mistakes] == ["info"]
