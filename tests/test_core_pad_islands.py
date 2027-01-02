"""Shared pad-island traversal for the legacy connectivity graphs (#12403)."""

from kicad_tools.core.pad_islands import find_pad_islands


def test_islands_follow_input_order_and_sort_their_pads():
    graph = {"C": {"A"}, "A": {"C"}, "D": {"B"}, "B": {"D"}}
    assert find_pad_islands(graph, ["D", "C", "B", "A"]) == [["B", "D"], ["A", "C"]]


def test_non_pad_nodes_join_pads_but_are_not_reported():
    graph = {"A": {"via"}, "via": {"A", "track"}, "track": {"via", "B"}, "B": {"track"}}
    assert find_pad_islands(graph, ["B", "A"]) == [["A", "B"]]


def test_pads_missing_from_the_graph_are_singletons():
    assert find_pad_islands({}, ["B", "A"]) == [["B"], ["A"]]
    assert find_pad_islands({"A": {"B"}}, []) == []


def test_repeated_pad_is_reported_once():
    assert find_pad_islands({}, ["A", "A"]) == [["A"]]


def test_dense_graph_reads_each_node_once():
    reads: list[str] = []

    class CountingGraph(dict[str, set[str]]):
        def get(self, key, default=None):
            reads.append(key)
            return super().get(key, default)

    pads = [f"U1.{i}" for i in range(60)]
    graph = CountingGraph({pad: set(pads) - {pad} for pad in pads})
    assert find_pad_islands(graph, pads) == [sorted(pads)]
    assert sorted(reads) == sorted(pads)
