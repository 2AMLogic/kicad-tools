"""The lattice netset links a multi-pad net as a minimum spanning tree (Issue #11706).

The driver used to star every multi-pad net at its first pad. On board 05
``VM`` ran ten links out of ``U2.4``, two of which crossed its west pad
column, and the negotiation never packed them with the three motor phase
escapes (31/33). A tree enters such a column once and hops between its pads;
a recognised Kelvin sense net keeps its shunt-rooted star (Issue #4476).
"""

from __future__ import annotations

from kicad_tools.router.core import _mst_topology_pads
from kicad_tools.router.primitives import Pad


def _pad(x: float, y: float, net: int, ref: str, pin: str) -> Pad:
    return Pad(x=x, y=y, width=0.4, height=0.4, net=net, net_name="N", ref=ref, pin=pin)


def _edges(pads: list[Pad]) -> list[tuple[str, str]]:
    return [(f"{a.ref}.{a.pin}", f"{b.ref}.{b.pin}") for a, b in _mst_topology_pads(pads)]


def test_a_two_pad_net_is_the_single_link_as_before():
    a, b = _pad(0.0, 0.0, 1, "R1", "1"), _pad(5.0, 0.0, 1, "U1", "3")
    assert _edges([a, b]) == [("R1.1", "U1.3")]
    assert _mst_topology_pads([a]) == []


def test_three_pads_in_a_line_chain_through_the_middle_pad():
    pads = [_pad(0.0, 0.0, 1, "A", "1"), _pad(2.0, 0.0, 1, "B", "1"), _pad(7.0, 0.0, 1, "C", "1")]
    assert _edges(pads) == [("A.1", "B.1"), ("B.1", "C.1")]


def test_a_far_hub_enters_a_pad_column_once_and_hops_between_its_pads():
    """A pad 12 mm away from three pads of one column joins the nearest one."""
    u2_6 = _pad(10.0, 0.0, 4, "U2", "6")
    u2_7 = _pad(10.0, 0.65, 4, "U2", "7")
    u2_10 = _pad(10.0, 2.6, 4, "U2", "10")
    r4 = _pad(8.0, 14.0, 4, "R4", "1")
    pads = [r4, u2_6, u2_7, u2_10]
    assert _edges(pads) == [("R4.1", "U2.10"), ("U2.10", "U2.7"), ("U2.7", "U2.6")]
    # The same three links however the pads are ordered.
    assert {frozenset(e) for e in _edges([u2_10, u2_6, r4, u2_7])} == {
        frozenset(e) for e in _edges(pads)
    }


def test_every_pad_is_joined_exactly_once():
    pads = [_pad(float(i % 3), float(i // 3), 7, "J", str(i)) for i in range(9)]
    edges = _mst_topology_pads(pads)
    assert len(edges) == len(pads) - 1
    seen: set[str] = set()
    for a, b in edges:
        assert a.pin in seen or b.pin in seen or not seen
        seen |= {a.pin, b.pin}
    assert seen == {p.pin for p in pads}


def test_the_tree_is_deterministic():
    pads = [_pad(float(i), float((i * 7) % 5), 3, "U", str(i)) for i in range(12)]
    assert _edges(pads) == _edges(list(pads))


def test_a_link_along_one_pad_column_gives_way_to_a_second_entry():
    """Board 05: ``VM U2.4 -> U2.11`` (4.55 mm) ran down U2's west pad ends and
    fenced the exits between them; ``VM C3.1 -> U2.11`` (5.29 mm) enters the
    column from its own side, and the tree takes it."""
    u2_4 = _pad(5.0, 0.0, 26, "U2", "4")
    u2_11 = _pad(5.0, 4.55, 26, "U2", "11")
    c2_1 = _pad(0.0, 1.275, 26, "C2", "1")
    c3_1 = _pad(0.0, 6.275, 26, "C3", "1")
    assert _edges([u2_4, u2_11, c2_1, c3_1]) == [
        ("U2.4", "C2.1"),
        ("C2.1", "C3.1"),
        ("C3.1", "U2.11"),
    ]


def test_a_same_column_link_stays_when_a_second_entry_is_much_longer():
    near = _pad(0.0, 0.0, 1, "U1", "1")
    below = _pad(0.0, 2.0, 1, "U1", "2")
    far = _pad(0.0, 12.0, 1, "R", "1")
    assert _edges([near, below, far]) == [("U1.1", "U1.2"), ("U1.2", "R.1")]
    assert _edges([near, below]) == [("U1.1", "U1.2")]


def test_pads_of_different_parts_are_never_a_pad_column():
    a = _pad(0.0, 0.0, 1, "R1", "1")
    b = _pad(0.0, 4.0, 1, "C1", "1")
    far = _pad(0.0, 5.0, 1, "U1", "1")
    assert _edges([a, b, far]) == [("R1.1", "C1.1"), ("C1.1", "U1.1")]
