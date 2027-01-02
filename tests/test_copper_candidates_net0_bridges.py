"""Net-0 bridge detection on the shared layer search (Issue #12102).

The bridge detector no longer scans a layer on its own: it reads the
candidates the spacing search already produced.  These tests hold it to the
exhaustive detector it replaced -- same findings, same witnesses, same order
-- and pin the work it does by counting exact-predicate calls, so machine
speed cannot affect the result.
"""

from __future__ import annotations

import math
import random
from itertools import combinations

import pytest
from shapely.affinity import rotate
from shapely.geometry import box

from kicad_tools.schema.pcb import Arc
from kicad_tools.validate.rules import clearance
from kicad_tools.validate.rules.clearance import ClearanceRule, CopperElement
from kicad_tools.validate.spatial import candidate_pairs

LAYER = "F.Cu"


class _Rule(ClearanceRule):
    """A rule over a fixed element list that counts its exact touch tests."""

    def __init__(self, elements: list[CopperElement]) -> None:
        super().__init__()
        self.elements = elements
        self.calls: list[tuple[CopperElement, CopperElement]] = []

    @property
    def touches(self) -> int:
        return len(self.calls)

    def _collect_elements(self, pcb, layer_name):
        return self.elements

    def _elements_touch(self, a, b):
        self.calls.append((a, b))
        return super()._elements_touch(a, b)


def _shared(elements: list[CopperElement], floor: float = 0.2) -> tuple[list, _Rule]:
    """Bridge errors from the shared layer search, and the rule that ran it."""
    rule = _Rule(elements)
    return rule._scan_layer(None, LAYER, floor, net0_bridges=True)[1], rule


def _exhaustive(elements: list[CopperElement], floor: float = 0.2) -> tuple[list, _Rule]:
    """The detector the shared search replaced, kept here as the reference.

    Every pair of net-0 elements is tested to form islands, then every
    member of an island is tested against every assigned element whose net
    the island has not reached yet.
    """
    rule = _Rule(elements)
    net0 = [e for e in elements if e.net_number == 0]
    assigned = [e for e in elements if e.net_number != 0]
    if not net0 or not assigned:
        return [], rule

    parent = list(range(len(net0)))

    def find(i: int) -> int:
        while parent[i] != i:
            i = parent[i]
        return i

    for i, j in combinations(range(len(net0)), 2):
        if rule._elements_touch(net0[i], net0[j]):
            parent[find(i)] = find(j)
    islands: dict[int, list[int]] = {}
    for i in range(len(net0)):
        islands.setdefault(find(i), []).append(i)

    found = []
    for members in islands.values():
        touched: dict[int, CopperElement] = {}
        contact = None
        for index in members:
            for other in assigned:
                if other.net_number in touched:
                    continue
                if rule._elements_touch(net0[index], other):
                    touched[other.net_number] = other
                    if contact is None:
                        contact = net0[index]
        if len(touched) >= 2:
            found.append(
                rule._create_net0_bridge_violation(contact, list(touched.values()), floor, LAYER)
            )
    return found, rule


def _segment(ref: str, net: int, start, end, width: float = 0.25) -> CopperElement:
    return CopperElement("segment", LAYER, net, (*start, *end, width), ref, _name(net))


def _via(ref: str, net: int, at, diameter: float = 0.6) -> CopperElement:
    return CopperElement("via", LAYER, net, (*at, diameter, diameter), ref, _name(net))


def _arc(ref: str, net: int, centre, radius: float, start_deg: float, sweep_deg: float, width=0.25):
    """An arc element built the production way, from a schema arc."""

    def at(degrees: float) -> tuple[float, float]:
        angle = math.radians(degrees)
        return (centre[0] + radius * math.cos(angle), centre[1] + radius * math.sin(angle))

    element = CopperElement.from_arc(
        Arc(
            start=at(start_deg),
            mid=at(start_deg + sweep_deg / 2),
            end=at(start_deg + sweep_deg),
            width=width,
            layer=LAYER,
            net_number=net,
            net_name=_name(net),
        )
    )
    element.reference = ref
    return element


def _name(net: int) -> str:
    return f"N{net}" if net else ""


# Small offsets around the 0.1 um touch tolerance, so that random layouts
# land on, just inside and just outside the contact boundary.
_JITTER = (0.0, 0.0, 0.0, 5e-5, 1e-4, 1.5e-4, 3e-4)


def _layout(seed: int, count: int = 22) -> list[CopperElement]:
    """A dense seeded layer: mixed copper kinds on a coarse lattice.

    Lattice coordinates make shared endpoints, track ends on via centres and
    exact tangencies common; three in seven elements are unassigned.
    """
    rng = random.Random(seed)

    def coordinate() -> float:
        return rng.randrange(7) * 0.5 + rng.choice(_JITTER)

    elements: list[CopperElement] = []
    for index in range(count):
        net = rng.choice((0, 0, 0, 1, 2, 3, 4))
        kind = rng.choice(("segment", "segment", "arc", "pad", "pad", "via"))
        ref = f"{kind}{index}"
        x, y = coordinate(), coordinate()
        if kind == "segment":
            element = _segment(
                ref, net, (x, y), (coordinate(), coordinate()), rng.choice((0.15, 0.3))
            )
        elif kind == "arc":
            element = _arc(
                ref,
                net,
                (x, y),
                rng.choice((0.5, 1.0)),
                rng.randrange(8) * 45.0,
                rng.choice((90.0, 180.0, 270.0)) * rng.choice((1, -1)),
            )
        elif kind == "via":
            element = _via(ref, net, (x, y), rng.choice((0.5, 0.6)))
        else:
            width, height = rng.choice(((0.5, 0.5), (0.3, 0.8), (1.0, 0.4)))
            outline = rng.choice((None, 0.0, 35.0))
            polygon = None
            if outline is not None:
                polygon = rotate(
                    box(x - width / 2, y - height / 2, x + width / 2, y + height / 2), outline
                )
            element = CopperElement(
                "pad", LAYER, net, (x, y, width, height), ref, _name(net), polygon=polygon
            )
        elements.append(element)
    return elements


def test_seeded_layouts_match_exhaustive_detector():
    bridges = 0
    for seed in range(240):
        elements = _layout(seed)
        for floor in (0.0, 0.2):
            expected, reference = _exhaustive(elements, floor)
            actual, rule = _shared(elements, floor)
            assert actual == expected, f"seed {seed}, floor {floor}"
            assert rule.touches <= reference.touches, f"seed {seed}, floor {floor}"
            # Sharing the search leaves the spacing findings alone.
            assert rule._scan_layer(None, LAYER, floor, net0_bridges=True)[0] == (
                rule._check_layer(None, LAYER, floor)
            ), f"seed {seed}, floor {floor}"
            bridges += len(expected)
    # The corpus must actually exercise bridges, several per layout at times.
    assert bridges > 200


def test_touch_tests_pass_the_unassigned_element_first():
    # The exact test keeps the argument order of the exhaustive detector:
    # the net-0 element first against assigned copper, and layer order
    # between two net-0 elements.
    mixed = joins = 0
    for seed in range(40):
        elements = _layout(seed)
        position = {id(element): index for index, element in enumerate(elements)}
        for a, b in _shared(elements)[1].calls:
            assert a.net_number == 0, f"seed {seed}"
            if b.net_number == 0:
                assert position[id(a)] < position[id(b)], f"seed {seed}"
                joins += 1
            else:
                mixed += 1
    assert mixed > 100 and joins > 100


@pytest.mark.parametrize("count", [100, 400])
def test_separated_copper_needs_no_touch_tests(count):
    # Alternating unassigned and assigned tracks, none near another.  The
    # exhaustive detector tested every net-0 pair and every net-0/assigned
    # pair: 59,900 touch tests for 400 tracks.
    elements = [
        _segment(f"seg{i}", 0 if i % 2 == 0 else i, (i * 10, 0), (i * 10 + 1, 0), 0.2)
        for i in range(count)
    ]
    bridges, rule = _shared(elements)
    assert bridges == []
    assert rule.touches == 0


def test_touch_tests_follow_candidates_not_layer_size():
    # One bridging track among separated copper: the two contacts are the
    # only candidates, whatever else is on the layer.
    elements = [
        _segment(f"far{i}", 0 if i % 2 == 0 else 7, (i * 10, 50), (i * 10 + 1, 50), 0.2)
        for i in range(200)
    ]
    elements += [
        _via("a", 1, (0, 0)),
        _segment("stray", 0, (0.2, 0), (2.8, 0)),
        _via("b", 2, (3, 0)),
    ]
    bridges, rule = _shared(elements)
    assert [v.items for v in bridges] == [("stray", "a", "b")]
    assert bridges == _exhaustive(elements)[0]
    assert rule.touches == 2


def _boundary(
    via_x: float, *, end_x: float = 2.0, width: float = 0.25, diameter: float = 0.6
) -> list[CopperElement]:
    # The stray track overlaps via ``a``; its round end reaches
    # ``end_x + width / 2`` and via ``b`` sits at ``via_x`` beyond it.
    return [
        _via("a", 1, (0, 0)),
        _segment("stray", 0, (0.2, 0), (end_x, 0), width),
        _via("b", 2, (via_x, 0), diameter),
    ]


@pytest.mark.parametrize("floor", [0.0, 0.2])
@pytest.mark.parametrize(
    "gap", [-0.05, 0.0, 9e-5, 1e-4 - 1e-9, 1e-4, 1e-4 + 1e-9, 1.1e-4, 1.9e-4, 2.1e-4, 0.1]
)
def test_touch_boundary_matches_exhaustive_detector(floor, gap):
    elements = _boundary(2.125 + gap + 0.3)
    stray, far = elements[1], elements[2]
    touching = clearance._calculate_clearance(stray, far)[0] <= clearance._COLOCATION_EPSILON_MM
    assert touching == (gap <= 1e-4) or abs(gap - 1e-4) < 1e-12
    bridges, _ = _shared(elements, floor)
    assert bridges == _exhaustive(elements, floor)[0]
    assert [v.items for v in bridges] == ([("stray", "a", "b")] if touching else [])


def test_zero_floor_search_reaches_the_inclusive_touch_tolerance():
    # A contact at the very edge of the touch tolerance (a 99.99999999993 nm
    # gap) whose boxes are, in floating point, a hair more than the
    # tolerance apart.  A search reaching only the tolerance, which is what
    # a zero clearance floor used to give, drops the pair.
    elements = _boundary(7.3251, end_x=7.0, width=0.2, diameter=0.45)
    stray, far = elements[1], elements[2]
    assert clearance._calculate_clearance(stray, far)[0] <= clearance._COLOCATION_EPSILON_MM
    bounds = [element.bounds() for element in elements]
    assert (1, 2) not in set(candidate_pairs(bounds, clearance._COLOCATION_EPSILON_MM))
    bridges, _ = _shared(elements, 0.0)
    assert [v.items for v in bridges] == [("stray", "a", "b")]
    assert bridges == _exhaustive(elements, 0.0)[0]


def test_multi_piece_island_reports_once_from_first_contacting_member():
    # Three joined unassigned tracks.  The first touches nothing assigned,
    # the second reaches net 2 and the third net 1.
    elements = [
        _segment("lead", 0, (0, 0), (2, 0)),
        _segment("middle", 0, (2, 0), (4, 0)),
        _segment("tail", 0, (4, 0), (6, 0)),
        _via("two", 2, (3, 0.4)),
        _via("one", 1, (5, 0.4)),
    ]
    bridges, rule = _shared(elements)
    assert bridges == _exhaustive(elements)[0]
    (bridge,) = bridges
    assert bridge.items == ("middle", "one", "two")
    assert bridge.nets == ("N1", "N2")
    assert bridge.location == (3.0, 0.0)
    assert (bridge.actual_value, bridge.required_value) == (0.0, 0.2)
    # lead-middle and middle-tail joins, then the two contacts.  The
    # lead-tail pair is never a candidate.
    assert rule.touches == 4


def test_islands_report_in_order_of_their_first_member():
    # Island A's first member touches no assigned copper and its contacting
    # member comes after island B's.  A is still reported first.
    elements = [
        _segment("a-idle", 0, (0, 0), (2, 0)),
        _segment("b", 0, (0, 5), (2, 5)),
        _via("b1", 1, (0.5, 5.3)),
        _via("b2", 2, (1.5, 5.3)),
        _segment("a-busy", 0, (2, 0), (4, 0)),
        _via("a3", 3, (3, 0.3)),
        _via("a4", 4, (4, 0.3)),
    ]
    bridges, _ = _shared(elements)
    assert bridges == _exhaustive(elements)[0]
    assert [v.items for v in bridges] == [("a-busy", "a3", "a4"), ("b", "b1", "b2")]


def test_repeated_contacts_keep_the_first_witness_of_each_net():
    # Net 1 is touched three times: twice by the first member (an element
    # before it and one after it in layer order) and once by the second.
    # Net 2 is touched by both members.  The witnesses are the earliest
    # element of the earliest member.
    elements = [
        _via("one-early", 1, (1, 0.3)),
        _segment("first", 0, (0, 0), (4, 0)),
        _via("one-late", 1, (2, 0.3)),
        _via("two-late", 2, (7, 0.3)),
        _segment("second", 0, (4, 0), (8, 0)),
        _via("one-last", 1, (6, 0.3)),
        _via("two-early", 2, (3, 0.3)),
    ]
    bridges, rule = _shared(elements)
    reference_bridges, reference = _exhaustive(elements)
    assert bridges == reference_bridges
    assert [v.items for v in bridges] == [("first", "one-early", "two-early")]
    # One join, then one test per net: a net the island already touches is
    # not tested again, on that member or the next.
    assert rule.touches == 3 < reference.touches


def test_bridge_names_the_two_lowest_of_several_nets():
    # One track crossing vias of nets 9, 5, 3 and 1, met in that order.
    elements = [
        _segment("stray", 0, (0, 0), (8, 0)),
        _via("nine", 9, (1, 0.3)),
        _via("five", 5, (3, 0.3)),
        _via("three", 3, (5, 0.3)),
        _via("one", 1, (7, 0.3)),
    ]
    bridges, _ = _shared(elements)
    assert bridges == _exhaustive(elements)[0]
    (bridge,) = bridges
    assert bridge.items == ("stray", "one", "three")
    assert bridge.nets == ("N1", "N3")


def test_higher_nets_are_not_tested_once_two_lower_ones_touch():
    # Nets 1 and 2 touch first; the later candidates on nets 3 and 4 cannot
    # change which two nets the island reports.
    elements = [
        _segment("stray", 0, (0, 0), (8, 0)),
        _via("one", 1, (1, 0.3)),
        _via("two", 2, (3, 0.3)),
        _via("three", 3, (5, 0.3)),
        _via("four", 4, (7, 0.3)),
    ]
    bridges, rule = _shared(elements)
    assert bridges == _exhaustive(elements)[0]
    assert [v.items for v in bridges] == [("stray", "one", "two")]
    assert rule.touches == 2


@pytest.mark.parametrize("track", ["segment", "arc"])
def test_track_end_on_a_via_centre_is_not_a_contact(track):
    # The router's in-pad escape ends a track exactly on a via centre; that
    # is a modelling artifact, not a join (Issue #2706, arcs in #9673).
    if track == "segment":
        stray = _segment("stray", 0, (0, 0), (2, 0))
    else:
        stray = _arc("stray", 0, (1, 0), 1.0, 180.0, -180.0)
    on_ends = [_via("a", 1, (0, 0)), stray, _via("b", 2, (2, 0))]
    assert _shared(on_ends)[0] == _exhaustive(on_ends)[0] == []

    off_end = [_via("a", 1, (0, 0)), stray, _via("b", 2, (2.3, 0))]
    bridges, _ = _shared(off_end)
    assert bridges == _exhaustive(off_end)[0] == []

    both_off = [_via("a", 1, (-0.3, 0)), stray, _via("b", 2, (2.3, 0))]
    bridges, _ = _shared(both_off)
    assert bridges == _exhaustive(both_off)[0]
    assert [v.items for v in bridges] == [("stray", "a", "b")]


@pytest.mark.parametrize("arc_net", [0, 5])
def test_copper_outside_its_box_falls_back_to_exhaustive_contacts(arc_net):
    # An arc too large to tessellate at the 1 um bound keeps only its three
    # authored points as chords, but is still measured as the true circle.
    # Here that circle leaves the chord box by kilometres, so no search over
    # boxes can pair it with the copper it touches.
    radius = 1e7
    arc = _arc("arc", arc_net, (0, 0), radius, 0.0, 270.0)
    assert len(arc.polyline) == 3 and arc.authored_arc
    if arc_net == 0:
        # The unassigned arc itself joins two nets, at 90 and 180 degrees.
        elements = [arc, _via("a", 1, (0, radius)), _via("b", 2, (-radius, 0))]
        expected = [("arc", "a", "b")]
    else:
        # An unassigned track joins the assigned arc to a second net.
        elements = [
            arc,
            _segment("stray", 0, (-radius, 0), (-radius, 2)),
            _via("b", 2, (-radius, 2.3)),
        ]
        expected = [("stray", "b", "arc")]
    bounds = [element.bounds() for element in elements]
    assert not clearance._bounds_enclose_copper(arc, bounds[0])
    assert all(
        clearance._bounds_enclose_copper(e, b)
        for e, b in list(zip(elements, bounds, strict=True))[1:]
    )
    assert not any(0 in pair for pair in candidate_pairs(bounds, 0.2))

    bridges, _ = _shared(elements)
    assert bridges == _exhaustive(elements)[0]
    assert [v.items for v in bridges] == expected


def test_ordinary_arcs_stay_on_the_candidate_search():
    # The fallback is for copper outside its box only: a tessellated arc of
    # any sweep or direction is enclosed, so it costs nothing extra.
    rng = random.Random(12102)
    for _ in range(500):
        arc = _arc(
            "arc",
            0,
            (rng.uniform(-200, 200), rng.uniform(-200, 200)),
            rng.choice((0.05, 0.5, 5.0, 50.0, 5000.0)),
            rng.uniform(0, 360),
            rng.uniform(1, 359) * rng.choice((1, -1)),
            rng.choice((0.1, 0.25, 2.0)),
        )
        assert clearance._bounds_enclose_copper(arc, arc.bounds())


def test_malformed_boxes_are_not_trusted():
    via = _via("via", 0, (0, 0))
    assert clearance._bounds_enclose_copper(via, via.bounds())
    for bad in (
        (math.nan, 0, 1, 1),
        (0, 0, math.inf, 1),
        (-math.inf, 0, 1, 1),
        (1, 0, 0, 1),
        (0, 1, 1, 0),
    ):
        assert not clearance._bounds_enclose_copper(via, bad)


def test_no_shapely_fallback_matches_exhaustive_detector(monkeypatch):
    from kicad_tools.validate import spatial

    monkeypatch.setattr(spatial, "has_shapely", lambda: False)
    for seed in range(20):
        elements = _layout(seed)
        assert _shared(elements)[0] == _exhaustive(elements)[0], f"seed {seed}"
