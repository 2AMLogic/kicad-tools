"""Owner-pair memo in the physical-gap slit scan (Issue #11993).

The slit scan's shoulder screen asks, for every candidate, whether the two
owning copper sources overlap and how far the connector lies from their
join. The overlap is a property of the source pair, not of the candidate,
so around a pour with many antipads the same GEOS predicate ran thousands
of times. These tests pin the memo to a single scan, keyed by source
indices, and pin the per-connector distance it must keep.
"""

from __future__ import annotations

import pytest
import shapely
from shapely.geometry import Point, Polygon, base, box

from kicad_tools.schema.pcb import PCB
from kicad_tools.sexp import parse_string
from kicad_tools.validate.checker import DRCChecker
from kicad_tools.validate.rules import physical_gap
from kicad_tools.validate.rules.physical_gap import (
    CopperSource,
    FabGapPolicy,
    GapBand,
    _collect,
    _layer_slit_candidates,
    check_physical_copper_gap,
    check_physical_copper_gap_fab_view,
    iter_source_gaps,
)

MINIMUM = 0.15


def _uncached_owner_join(local, vertex_counts, joins, left, right):
    """The predicate before the memo: evaluated per candidate, queried order."""
    if not local[left].geometry.intersects(local[right].geometry):
        return None
    return local[left].geometry.intersection(local[right].geometry)


def _no_shoulder_screen(local, vertex_counts, joins, left, right):
    return None


class _PairCalls:
    """GEOS calls whose two operands are both scan sources: the owner pair."""

    def __init__(self, monkeypatch, sources):
        source_ids = {id(source.geometry) for source in sources}
        self.intersects = 0
        self.intersection = 0
        self.complex_left = []
        self.queries = []
        real_intersects = base.BaseGeometry.intersects
        real_intersection = base.BaseGeometry.intersection
        real_join = physical_gap._owner_join

        def intersects(geometry, other):
            if id(geometry) in source_ids and id(other) in source_ids:
                self.intersects += 1
                self.complex_left.append(
                    shapely.get_num_coordinates(geometry) >= shapely.get_num_coordinates(other)
                )
            return real_intersects(geometry, other)

        def intersection(geometry, other):
            if id(geometry) in source_ids and id(other) in source_ids:
                self.intersection += 1
            return real_intersection(geometry, other)

        def owner_join(local, vertex_counts, joins, left, right):
            self.queries.append((left, right) if left < right else (right, left))
            return real_join(local, vertex_counts, joins, left, right)

        monkeypatch.setattr(base.BaseGeometry, "intersects", intersects)
        monkeypatch.setattr(base.BaseGeometry, "intersection", intersection)
        monkeypatch.setattr(physical_gap, "_owner_join", owner_join)

    @property
    def evaluations(self):
        return self.intersects + self.intersection

    @property
    def pairs(self):
        return set(self.queries)


def _antipad_pour(vias=3, quad_segs=4):
    """``vias`` each in their own antipad of one pour: the #11993 shape."""
    shell = box(-1, -1, vias + 1, 1)
    antipads = [Point(i, 0).buffer(0.35, quad_segs=quad_segs) for i in range(vias)]
    pour = Polygon(shell.exterior, [antipad.exterior for antipad in antipads])
    sources = [
        CopperSource(Point(i, 0).buffer(0.225, quad_segs=quad_segs), "F.Cu", "SIG", str(i), "via")
        for i in range(vias)
    ]
    sources.append(CopperSource(pour, "F.Cu", "GND", "pour", "zone"))
    return sources


def _track(edge, width=0.2, side=1):
    """A track polygon with one straight boundary along ``edge``.

    ``side`` is the sign of the offset of the other boundary.
    """
    return Polygon(edge + [(x, y + side * width) for x, y in edge][::-1])


#: Lower boundary of a track stepping down into a pour's top edge (``y = 0``).
#: The last two steps narrow to 0.02 and 0.01 mm: the 0.01 step lies within
#: the threshold of the join and is a shoulder; every wider step is a slit.
_CONVERGING_EDGE = [(-1, 0.14), (1, 0.09), (2.5, 0.05), (2.8, 0.02), (3.0, 0.0), (3.1, -0.02)]
_POUR = box(-1, -2, 5, 0)


def _converging_sources():
    """Two tracks stepping into opposite edges of one pour.

    Both tracks share an identity and a net, so the memo must tell their
    joins apart by index. Each track's join with the pour exempts one
    shoulder and leaves every wider step a measured slit.
    """
    into_top = _track(_CONVERGING_EDGE)
    into_bottom = _track([(x, -2.0 - y) for x, y in _CONVERGING_EDGE], side=-1)
    return [
        CopperSource(into_top, "F.Cu", "GND", "track", "track"),
        CopperSource(into_bottom, "F.Cu", "GND", "track", "track"),
        CopperSource(_POUR, "F.Cu", "GND", "pour", "zone"),
    ]


def _separated_sources():
    """Two parallel tracks 0.1 mm apart: nothing joins, the slit is measured."""
    return [
        CopperSource(_track([(0, 0), (4, 0)]), "F.Cu", "GND", "a", "track"),
        CopperSource(_track([(0, 0.3), (4, 0.3)]), "F.Cu", "VCC", "b", "track"),
    ]


def _signature(candidates):
    return [
        (distance, [list(side) for side in owners], (a.x, a.y), (b.x, b.y))
        for distance, owners, a, b in candidates
    ]


def _scan(make_sources, predicate=None):
    """The ordered ``(distance, owners, a, b)`` output under ``predicate``."""
    with pytest.MonkeyPatch.context() as patch:
        if predicate is not None:
            patch.setattr(physical_gap, "_owner_join", predicate)
        return _signature(_layer_slit_candidates(make_sources(), MINIMUM))


def _measure(make_sources, predicate=None):
    """``(output, calls)`` for one scan under ``predicate``."""
    sources = make_sources()
    with pytest.MonkeyPatch.context() as patch:
        if predicate is not None:
            patch.setattr(physical_gap, "_owner_join", predicate)
        calls = _PairCalls(patch, sources)
        output = _signature(_layer_slit_candidates(sources, MINIMUM))
    return output, calls


@pytest.mark.parametrize(
    "make_sources",
    [_antipad_pour, _converging_sources, _separated_sources],
    ids=["antipad-pour", "joined-shoulders-shared-identity", "separated"],
)
def test_scan_output_matches_uncached_predicate(make_sources):
    expected = _scan(make_sources, _uncached_owner_join)
    assert expected
    assert _scan(make_sources) == expected
    assert _scan(make_sources, _uncached_owner_join) == expected


def test_antipad_owner_pair_is_evaluated_once_not_per_witness():
    memoed, calls = _measure(_antipad_pour)
    uncached, before = _measure(_antipad_pour, _uncached_owner_join)
    assert memoed == uncached
    assert calls.pairs == {(0, 3), (1, 3), (2, 3)}
    assert len(calls.queries) == len(memoed)
    assert calls.evaluations == len(calls.pairs)
    assert calls.intersection == 0
    assert len(calls.queries) > 100 * calls.evaluations
    assert before.evaluations == len(before.queries)
    assert all(calls.complex_left)


def test_joined_pair_is_intersected_once_and_still_judged_per_connector():
    memoed, calls = _measure(_converging_sources)
    uncached, before = _measure(_converging_sources, _uncached_owner_join)
    assert memoed == uncached
    assert calls.pairs == {(0, 2), (1, 2)}
    assert calls.intersects == calls.intersection == len(calls.pairs)
    assert len(calls.queries) > calls.intersects
    assert before.intersects == before.intersection == len(before.queries)
    assert all(calls.complex_left)
    # The connector distance stays per candidate: without the shoulder screen
    # each track's step nearest its join would be reported as a slit too.
    unscreened = _scan(_converging_sources, _no_shoulder_screen)
    assert len(unscreened) == len(memoed) + 2
    exempt = [c for c in unscreened if c not in memoed]
    assert sorted(round(c[0], 6) for c in exempt) == [0.01, 0.01]


def test_separated_pair_is_screened_without_an_intersection():
    memoed, calls = _measure(_separated_sources)
    assert memoed
    assert calls.pairs == {(0, 1)}
    assert calls.intersects == 1
    assert calls.intersection == 0


def test_nothing_survives_a_scan():
    before = set(vars(physical_gap))
    _scan(_antipad_pour)
    assert set(vars(physical_gap)) == before
    # Same index pairs (0, 2) and (1, 2), now joined rather than apart: a
    # later scan must not be served an earlier scan's answer.
    assert _scan(lambda: _antipad_pour(2), _uncached_owner_join)
    assert _scan(_converging_sources) == _scan(_converging_sources, _uncached_owner_join)


# --- whole-board entry points share the scan -------------------------------


def _board(*items):
    return PCB(
        parse_string(
            """(kicad_pcb (version 20240108) (generator pcbnew)
      (general (thickness 1.6))
      (layers (0 "F.Cu" signal) (31 "B.Cu" signal))
      (net 0 "") (net 1 "GND") (net 2 "VCC") (net 3 "THIRD")
    """
            + "\n".join(items)
            + ")"
        )
    )


def _segment(a, b, identity, net=1, width=0.2):
    return (
        f"(segment (start {a[0]} {a[1]}) (end {b[0]} {b[1]}) "
        f'(width {width}) (layer "F.Cu") (net {net}) (uuid "{identity}"))'
    )


def _pour():
    return """(zone (net 1) (net_name "GND") (layer "F.Cu") (uuid "pour")
      (polygon (pts (xy -1 -2) (xy 5 -2) (xy 5 0) (xy -1 0)))
      (filled_polygon (layer "F.Cu") (pts (xy -1 -2) (xy 5 -2) (xy 5 0) (xy -1 0))))"""


def _via(at, identity, net=2, size=0.45):
    return (
        f"(via (at {at[0]} {at[1]}) (size {size}) (drill 0.2) "
        f'(layers "F.Cu" "B.Cu") (net {net}) (uuid "{identity}"))'
    )


#: A track stepping into the pour's top edge, a parallel track 0.1 mm above
#: it, and a via of another net inside the pour.
def _slit_board():
    return _board(
        _pour(),
        _segment((-1, 0.24), (3.1, 0.08), "into-pour", net=2),
        _segment((-1, 0.54), (3.1, 0.38), "beside", net=2),
        _via((1, -1), "v1"),
    )


#: The Issue #9862 L-staircase with a same-net branch parallel to its
#: diagonal-first shortcut at 0.0828 mm, under a 0.1016 mm slit floor.
def _staircase_board():
    return _board(
        _segment((0, 0), (4, 0), "s1"),
        _segment((4, 0), (4, 4), "s2"),
        _segment((4, 4), (8, 4), "s3"),
        _segment((0.2, -0.2), (3.5, 3.1), "branch"),
    )


def _gaps(violations):
    return [
        (
            v.rule_id,
            v.severity,
            v.actual_value,
            v.items,
            v.closest_locations,
            v.message,
        )
        for v in violations
        if v.rule_id == "physical_copper_gap"
    ]


def _staircases(results):
    return [v.message for v in results.violations if v.rule_id == "redundant_copper_staircase"]


_POLICY = FabGapPolicy(trace=GapBand(0.10, 0.15), pad=GapBand(0.15, 0.13))


def _entry_points():
    def staircase(pcb):
        checker = DRCChecker(
            pcb,
            manufacturer="jlcpcb",
            layers=2,
            physical_copper_gap_mm=0.1016,
            fab_view=False,
            warn_on_inactive_skew_rules=False,
        )
        return _staircases(checker.check_redundant_copper())

    def gaps(pcb):
        return [
            (g.distance, g.ids, g.nets, g.kinds, g.a.wkt, g.b.wkt)
            for g in iter_source_gaps(_collect(pcb)[0], 0.15)
        ]

    return [
        gaps,
        lambda pcb: _gaps(check_physical_copper_gap(pcb, 0.15).violations),
        lambda pcb: _gaps(check_physical_copper_gap_fab_view(pcb, _POLICY).violations),
        staircase,
    ]


@pytest.mark.parametrize("index", range(3), ids=["iter_source_gaps", "explicit-gap", "fab-policy"])
def test_whole_board_paths_match_uncached_predicate(index):
    run = _entry_points()[index]
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(physical_gap, "_owner_join", _uncached_owner_join)
        expected = run(_slit_board())
    assert expected
    assert run(_slit_board()) == expected


def test_staircase_oracle_matches_uncached_predicate_and_still_rejects():
    staircase = _entry_points()[3]
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(physical_gap, "_owner_join", _uncached_owner_join)
        expected = staircase(_staircase_board())
    assert len(expected) == 1
    assert " -> (4.00, 0.00) -> " in expected[0]
    assert staircase(_staircase_board()) == expected
