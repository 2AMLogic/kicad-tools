"""Pad islands of a net's legacy connectivity graph."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence


def find_pad_islands(
    graph: Mapping[str, Collection[str]],
    pads: Sequence[str],
) -> list[list[str]]:
    """Group ``pads`` by reachability in ``graph``.

    Links may run through nodes that are not pads (track ends, vias); those
    nodes join pads but are left out of the result.  A pad without an entry in
    ``graph`` is its own island.

    Args:
        graph: Adjacency by node ID
        pads: Pad IDs to group

    Returns:
        Islands ordered by their first pad in ``pads``, each sorted by pad ID
    """
    pad_set = set(pads)
    visited: set[str] = set()
    islands: list[list[str]] = []

    for pad in pads:
        if pad in visited:
            continue
        visited.add(pad)
        stack = [pad]
        island: list[str] = []
        while stack:
            current = stack.pop()
            if current in pad_set:
                island.append(current)
            for neighbor in graph.get(current, ()):
                # Mark on push so each node enters the stack only once.
                if neighbor not in visited:
                    visited.add(neighbor)
                    stack.append(neighbor)
        islands.append(sorted(island))

    return islands
