"""Legacy net-status graph without its redundant endpoint scans (Issue #12023).

``NetStatusAnalyzer(strict=False)`` builds its pad graph from endpoint
proximity.  It used to collect the pads of every segment component, then the
pads of every via-merged chain (a superset of the same components), and
finally rescan each segment endpoint and via centre for pads sharing it; its
segment pair loop also tested every pair in both orders.  The first and last
pass added no edge that the chain loop and the per-via loop do not add, so
both are gone and each segment pair is tested once.

These tests hold the remaining passes to what the removed ones guaranteed:

* two pads within ``POSITION_TOLERANCE`` of one lone segment endpoint, or of
  one lone via centre, still bond -- and a pad at exactly the tolerance
  radius still does not;
* on randomized nets, every bond the removed passes produced (recomputed
  here by brute force) is present in the graph, and the segment components
  equal a both-orders reference.

Boards are synthetic S-expression strings, as in ``test_net_status_strict.py``.
"""

from __future__ import annotations

import itertools
import random
from pathlib import Path
from typing import Any

import pytest

from kicad_tools.analysis.net_status import NetStatusAnalyzer
from kicad_tools.schema.pcb import Segment

TOLERANCE = NetStatusAnalyzer.POSITION_TOLERANCE

_HEADER = """(kicad_pcb
  (version 20240108)
  (generator "test")
  (general (thickness 1.6))
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
  (net 0 "")
  (net 1 "SIG")
"""

_LONE_SEGMENT = '(segment (start 0 0) (end 5 0) (width 0.25) (layer "F.Cu") (net 1) (uuid "s1"))'
_LONE_VIA = '(via (at 0 0) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1) (uuid "v1"))'


def _pad(ref: str, x: float, y: float) -> str:
    """A footprint holding one F.Cu pad of net SIG centred at ``(x, y)``."""
    return (
        f'  (footprint "R" (layer "F.Cu") (uuid "fp-{ref}") (at {x} {y})\n'
        f'    (property "Reference" "{ref}" (at 0 0 0) (layer "F.SilkS") (uuid "ref-{ref}"))\n'
        f'    (pad "1" smd rect (at 0 0) (size 0.6 0.6) (layers "F.Cu") (net 1 "SIG")))\n'
    )


def _legacy_analyzer(pcb_text: str, tmp_path: Path) -> NetStatusAnalyzer:
    path = tmp_path / "board.kicad_pcb"
    path.write_text(pcb_text)
    analyzer = NetStatusAnalyzer(path, strict=False)
    assert analyzer.strict is False
    return analyzer


def _legacy_graph(analyzer: NetStatusAnalyzer) -> dict[str, set[str]]:
    pad_infos = analyzer._get_net_pads_with_positions(1)
    return dict(analyzer._build_connectivity_graph_legacy(1, pad_infos))


# --------------------------------------------------------------------------
# Two pads either side of one lone copper point.
# --------------------------------------------------------------------------


def _shared_point_board(copper: str, second_offset: float) -> str:
    """R1.1 and R2.1 either side of a single copper point at the origin.

    R1.1 sits 0.009 mm left of the point and R2.1 ``second_offset`` mm right
    of it, so the pads are never within tolerance of each other: only the
    shared point can bond them.  The point is at the origin so each
    pad-to-point distance is the written offset exactly, leaving no
    floating-point slack at the 0.010 mm boundary.
    """
    return f"{_HEADER}{_pad('R1', -0.009, 0)}{_pad('R2', second_offset, 0)}  {copper}\n)\n"


_COPPER_POINTS = pytest.mark.parametrize(
    "copper", [_LONE_SEGMENT, _LONE_VIA], ids=["segment-endpoint", "via-centre"]
)


@_COPPER_POINTS
def test_pads_either_side_of_a_lone_copper_point_bond(copper: str, tmp_path: Path) -> None:
    analyzer = _legacy_analyzer(_shared_point_board(copper, second_offset=0.009), tmp_path)

    assert _legacy_graph(analyzer) == {"R1.1": {"R2.1"}, "R2.1": {"R1.1"}}

    net = analyzer.analyze().get_net("SIG")
    assert net is not None
    assert (net.island_count, net.unconnected_count) == (1, 0)


@_COPPER_POINTS
def test_pad_at_the_tolerance_radius_stays_separate(copper: str, tmp_path: Path) -> None:
    # 0.010 mm is not *within* the 0.01 mm radius (the test is a strict "<").
    analyzer = _legacy_analyzer(_shared_point_board(copper, second_offset=0.010), tmp_path)

    assert _legacy_graph(analyzer) == {}

    net = analyzer.analyze().get_net("SIG")
    assert net is not None
    assert (net.island_count, net.unconnected_count) == (2, 1)


# --------------------------------------------------------------------------
# Segment pair loop: each unordered pair once, same components.
# --------------------------------------------------------------------------


def _segment(start: tuple[float, float], end: tuple[float, float]) -> Segment:
    return Segment(start=start, end=end, width=0.2, layer="F.Cu", net_number=1, net_name="SIG")


def test_legacy_segment_pairs_are_tested_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mutually distant segments cost four endpoint tests per unordered pair."""
    analyzer = _legacy_analyzer(f"{_HEADER})\n", tmp_path)
    count = 7
    segments = [_segment((10.0 * k, 0.0), (10.0 * k + 1.0, 0.0)) for k in range(count)]

    calls = 0
    points_close = analyzer._points_close

    def counting(p1: tuple[float, float], p2: tuple[float, float]) -> bool:
        nonlocal calls
        calls += 1
        return points_close(p1, p2)

    monkeypatch.setattr(analyzer, "_points_close", counting)

    assert analyzer._build_segment_components(segments) == [{k} for k in range(count)]
    assert calls == 4 * (count * (count - 1) // 2)


# --------------------------------------------------------------------------
# Randomized nets: the removed passes' bonds, recomputed by brute force.
# --------------------------------------------------------------------------


def _close(a: tuple[float, float], b: tuple[float, float]) -> bool:
    dx = a[0] - b[0]
    dy = a[1] - b[1]
    return dx * dx + dy * dy < TOLERANCE * TOLERANCE


def _pads_near(point: tuple[float, float], pad_positions: dict[str, Any]) -> list[str]:
    return sorted(pad for pad, position in pad_positions.items() if _close(position, point))


def _pairs(pads: list[str]) -> set[frozenset[str]]:
    return {frozenset(pair) for pair in itertools.combinations(pads, 2)}


def _reference_components(segments: list[Any]) -> list[set[int]]:
    """Endpoint-proximity chains, testing every ordered pair as before #12023."""
    touching: dict[int, set[int]] = {i: set() for i in range(len(segments))}
    for i, a in enumerate(segments):
        for j, b in enumerate(segments):
            if i != j and any(_close(p, q) for p in (a.start, a.end) for q in (b.start, b.end)):
                touching[i].add(j)
                touching[j].add(i)

    components: list[set[int]] = []
    seen: set[int] = set()
    for i in range(len(segments)):
        if i in seen:
            continue
        component: set[int] = set()
        stack = [i]
        while stack:
            k = stack.pop()
            if k not in component:
                component.add(k)
                stack.extend(touching[k] - component)
        seen |= component
        components.append(component)
    return components


def _random_net(rng: random.Random, *, with_vias: bool) -> str:
    """Pads, tracks and vias scattered around a 4x4 lattice of 1 mm pitch.

    Every item lands a few microns off a lattice point, so pad centres,
    segment endpoints and via centres fall both inside and outside the
    0.01 mm radius of one another.
    """
    lattice = [(float(x), float(y)) for x in range(4) for y in range(4)]

    def near(point: tuple[float, float], steps: tuple[float, ...]) -> tuple[float, float]:
        return (round(point[0] + rng.choice(steps), 4), round(point[1] + rng.choice(steps), 4))

    pad_steps = (-0.012, -0.008, -0.004, 0.0, 0.004, 0.008, 0.012)
    copper_steps = (-0.008, -0.004, 0.0, 0.004, 0.008)

    lines = [_HEADER]
    pad_index = 0
    for point in rng.sample(lattice, rng.randint(3, 6)):
        for _ in range(rng.randint(1, 3)):
            pad_index += 1
            lines.append(_pad(f"P{pad_index}", *near(point, pad_steps)))
    for index in range(rng.randint(3, 10)):
        a, b = rng.sample(lattice, 2)
        (x1, y1), (x2, y2) = near(a, copper_steps), near(b, copper_steps)
        layer = rng.choice(["F.Cu", "B.Cu"])
        lines.append(
            f"  (segment (start {x1} {y1}) (end {x2} {y2}) (width 0.2)"
            f' (layer "{layer}") (net 1) (uuid "s{index}"))\n'
        )
    if with_vias:
        for index in range(rng.randint(1, 4)):
            x, y = near(rng.choice(lattice), copper_steps)
            lines.append(
                f"  (via (at {x} {y}) (size 0.6) (drill 0.3)"
                f' (layers "F.Cu" "B.Cu") (net 1) (uuid "v{index}"))\n'
            )
    lines.append(")\n")
    return "".join(lines)


def test_removed_scans_add_no_bond_on_randomized_nets(tmp_path: Path) -> None:
    chained = component_bonds = via_only_bonds = 0
    for trial in range(40):
        with_vias = trial % 2 == 1
        board = _random_net(random.Random(12023 + trial), with_vias=with_vias)
        analyzer = _legacy_analyzer(board, tmp_path)
        segments = list(analyzer.pcb.segments_in_net(1))
        vias = list(analyzer.pcb.vias_in_net(1))
        pad_infos = analyzer._get_net_pads_with_positions(1)
        pad_positions = {p.connectivity_id: p.position for p in pad_infos}

        graph = analyzer._build_connectivity_graph_legacy(1, pad_infos)
        bonds = {frozenset((pad, other)) for pad, others in graph.items() for other in others}
        assert all(pad in graph[other] for pad, others in graph.items() for other in others)

        # The pair loop: same chains as testing both orders of every pair.
        components = _reference_components(segments)
        assert analyzer._build_segment_components(segments) == components

        # Removed pass 1: the pads of one segment component are bonded.
        per_component: set[frozenset[str]] = set()
        for component in components:
            pads: set[str] = set()
            for index in component:
                pads.update(_pads_near(segments[index].start, pad_positions))
                pads.update(_pads_near(segments[index].end, pad_positions))
            per_component |= _pairs(sorted(pads))

        # Removed pass 2: pads sharing a segment endpoint or a via centre.
        per_point: set[frozenset[str]] = set()
        for point in [p for seg in segments for p in (seg.start, seg.end)]:
            per_point |= _pairs(_pads_near(point, pad_positions))
        for via in vias:
            per_point |= _pairs(_pads_near(via.position, pad_positions))

        assert per_component <= bonds, f"trial {trial}: {per_component - bonds}"
        assert per_point <= bonds, f"trial {trial}: {per_point - bonds}"
        if not with_vias:
            # No via to merge chains and no pour: nothing else bonds pads.
            assert bonds == per_component, f"trial {trial}"

        chained += any(len(component) > 1 for component in components)
        component_bonds += bool(per_component)
        via_only_bonds += bool(per_point - per_component)

    # The generator must really exercise each path, or the loop proves nothing.
    assert chained >= 10, chained
    assert component_bonds >= 10, component_bonds
    assert via_only_bonds >= 3, via_only_bonds
