"""Expand a checked-in set of named net groups for a limited creepage diagnostic."""

from __future__ import annotations

import json
from pathlib import Path

from ._json import unique_fields


def load_group_pairs(path: Path) -> list[tuple[str, str]]:
    """Resolve group names to board net names. The engine validates the nets and potentials."""
    data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_fields)
    if not isinstance(data, dict) or not isinstance(data.get("groups"), dict):
        raise ValueError("expected an object with a 'groups' mapping and a 'comparisons' list")
    groups = data["groups"]
    for name, members in groups.items():
        if not name.strip() or not isinstance(members, list) or not members:
            raise ValueError(f"group {name!r} must have a name and a nonempty list of net names")
        if any(not isinstance(net, str) or not net.strip() for net in members):
            raise ValueError(f"group {name!r} contains an invalid net name")
    comparisons = data.get("comparisons")
    if not isinstance(comparisons, list) or not comparisons:
        raise ValueError("'comparisons' must be a nonempty list of group pairs")

    pairs: list[tuple[str, str]] = []
    for comparison in comparisons:
        if not isinstance(comparison, list) or len(comparison) != 2:
            raise ValueError(f"expected two group names in comparison {comparison!r}")
        for group in comparison:
            if not isinstance(group, str) or group not in groups:
                raise ValueError(f"unknown group {group!r} in comparison {comparison!r}")
        left, right = comparison
        distinct = [(a, b) for a in groups[left] for b in groups[right] if a != b]
        if not distinct:
            raise ValueError(f"comparison {comparison!r} contains no distinct net pair")
        pairs.extend(distinct)
    return pairs
