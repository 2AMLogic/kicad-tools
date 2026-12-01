"""Coverage preflight for a grouped creepage review of a board revision (Issue #10909).

``kct creepage --pair-groups`` measures exactly the comparisons its group file
lists.  Across a board revision nothing says which comparisons the selection
*should* have contained: a net whose copper changed but which the file lists
only as somebody else's peer is measured against nobody, and the screen keeps
reporting a stable result while that net's own spacing against the other peers
and the board outline was never requested.

This module answers that question without measuring anything:

* **Changed nets** -- every net named on either side of a non-``unchanged``
  copper entry of the ``pcb`` diff of the two revisions
  (:mod:`kicad_tools.pcb.diff`; there is no second differ).  Silk, mask and
  outline edits are not triggers.
* **Required pairs** -- each changed net against every member of the declared
  peer groups, excluding the net itself.  ``<board edge>`` is an ordinary peer
  member naming the outline.
* **Missing pairs** -- required pairs the selection leaves without a
  measurement, each labelled with exactly one reason:

  ``absent_conductor``
      An endpoint other than the outline is not on the NEW board, or carries
      no copper there.  Outranks the other two: the pair cannot be measured
      whatever the selection or the states say.
  ``not_requested``
      No ``--pair-groups`` comparison and no ``--pair`` asks for the pair.
  ``missing_voltage``
      The pair is requested, but in at least one selected state an endpoint is
      absent from that state's voltage map -- the case the engine reports as
      ``no_potential`` and leaves unmeasured.

The result is a read-only report; the exit-code policy (``--fail-on-missing``)
belongs to the CLI.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from kicad_tools.creepage._json import unique_fields
from kicad_tools.creepage.engine import BOARD_EDGE_LABEL, board_net_key, voltage_map_from_dict
from kicad_tools.pcb.diff import DiffEntry, DiffItem, diff_items, extract_items

if TYPE_CHECKING:  # pragma: no cover - typing only
    from kicad_tools.schema.pcb import PCB

__all__ = [
    "ABSENT_CONDUCTOR",
    "CHANGED_COPPER_KINDS",
    "CONDUCTOR_KINDS",
    "MISSING_VOLTAGE",
    "NOT_REQUESTED",
    "REASONS",
    "CoverageResult",
    "MissingPair",
    "changed_copper_nets",
    "compute_coverage",
    "conductor_nets",
    "load_peer_groups",
    "merge_peer_groups",
]

#: Why a required pair has no measurement in the selection.
NOT_REQUESTED = "not_requested"
MISSING_VOLTAGE = "missing_voltage"
ABSENT_CONDUCTOR = "absent_conductor"

#: Every reason, in the order the report legend lists them.
REASONS: tuple[str, ...] = (NOT_REQUESTED, MISSING_VOLTAGE, ABSENT_CONDUCTOR)

#: Item kinds whose change means the net's copper changed (the trigger set).
#: A zone outline counts: refilling it moves copper.
CHANGED_COPPER_KINDS = frozenset({"segment", "arc", "via", "pad", "zone", "zone_fill"})

#: Item kinds that put copper on a board -- what the census can measure.  An
#: unfilled zone outline is a change trigger but not a conductor.
CONDUCTOR_KINDS = frozenset({"segment", "arc", "via", "pad", "zone_fill"})


def load_peer_groups(path: Path) -> dict[str, list[str]]:
    """Read a required-peer declaration: ``{group: [net, ...]}``.

    A ``--pair-groups`` file is accepted as well: its ``groups`` object is the
    declaration and its ``comparisons`` are ignored.  ``<board edge>`` is an
    ordinary member naming the board outline.  Nothing is checked against a
    board here, so the declaration may name nets that are absent -- the
    coverage report says so.
    """
    data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_fields)
    if not isinstance(data, dict):
        raise ValueError("expected a JSON object mapping peer group names to lists of net names")
    groups = data["groups"] if isinstance(data.get("groups"), dict) else data
    if not groups:
        raise ValueError("expected at least one peer group")
    out: dict[str, list[str]] = {}
    for name, members in groups.items():
        if not name.strip() or not isinstance(members, list) or not members:
            raise ValueError(f"group {name!r} must have a name and a nonempty list of net names")
        if any(not isinstance(net, str) or not net.strip() for net in members):
            raise ValueError(f"group {name!r} contains an invalid net name")
        out[name] = list(members)
    return out


def merge_peer_groups(declarations: Iterable[Mapping[str, Sequence[str]]]) -> dict[str, list[str]]:
    """Combine several peer declarations; a group named twice is an error."""
    merged: dict[str, list[str]] = {}
    for declaration in declarations:
        for name, members in declaration.items():
            if name in merged:
                raise ValueError(f"peer group {name!r} is declared more than once")
            merged[name] = list(members)
    return merged


def changed_copper_nets(entries: Iterable[DiffEntry]) -> list[str]:
    """Sorted nets with a non-``unchanged`` copper entry among ``entries``.

    Both sides of an entry count: a pad reassigned from one net to another
    changed the copper of both.
    """
    nets: set[str] = set()
    for entry in entries:
        if entry.status == "unchanged" or entry.kind not in CHANGED_COPPER_KINDS:
            continue
        for side in (entry.before, entry.after):
            if side is not None and side.net:
                nets.add(side.net)
    return sorted(nets)


def conductor_nets(items: Iterable[DiffItem]) -> set[str]:
    """Nets that carry copper among extracted ``items``."""
    return {item.net for item in items if item.kind in CONDUCTOR_KINDS and item.net and item.layers}


def _absent_detail(pair: tuple[str, str], board_names: set[str], copper: set[str]) -> list[str]:
    """Why an endpoint of ``pair`` cannot be measured on the NEW board."""
    detail = []
    for net in pair:
        if net == BOARD_EDGE_LABEL:
            continue
        if net not in board_names:
            detail.append(f"{net} not found on the NEW board")
        elif net not in copper:
            detail.append(f"{net} carries no copper on the NEW board")
    return detail


@dataclass(frozen=True)
class MissingPair:
    """A required pair with no measurement in the selection.

    ``nets`` is ``(changed net, peer)``; ``states`` lists the selected states
    the reason applies to (every state for ``absent_conductor`` and
    ``not_requested``, the states lacking a potential for ``missing_voltage``).
    """

    nets: tuple[str, str]
    reason: str
    states: tuple[str, ...]
    detail: str


@dataclass
class CoverageResult:
    """What a selection covers for a board revision."""

    changed_nets: list[str] = field(default_factory=list)
    peer_groups: dict[str, list[str]] = field(default_factory=dict)
    states: list[str] = field(default_factory=list)
    required_pairs: list[tuple[str, str]] = field(default_factory=list)
    requested_pair_count: int = 0
    missing_pairs: list[MissingPair] = field(default_factory=list)

    @property
    def complete(self) -> bool:
        return not self.missing_pairs

    def to_dict(self) -> dict[str, Any]:
        """JSON-ready document body (lists are plain copies)."""
        return {
            "states": list(self.states),
            "peer_groups": {name: list(members) for name, members in self.peer_groups.items()},
            "changed_nets": list(self.changed_nets),
            "required_pairs": [list(pair) for pair in self.required_pairs],
            "required_pair_count": len(self.required_pairs),
            "requested_pair_count": self.requested_pair_count,
            "missing_pairs": [
                {
                    "nets": list(missing.nets),
                    "reason": missing.reason,
                    "states": list(missing.states),
                    "detail": missing.detail,
                }
                for missing in self.missing_pairs
            ],
            "missing_pair_count": len(self.missing_pairs),
            "complete": self.complete,
        }


def compute_coverage(
    old: PCB,
    new: PCB,
    *,
    peers: Mapping[str, Sequence[str]],
    requested: Sequence[tuple[str, str]] = (),
    states: Mapping[str, Any] | None = None,
) -> CoverageResult:
    """Compare what a selection requests with what a revision requires.

    ``peers`` maps group name to member nets (``<board edge>`` allowed);
    ``requested`` is the expanded selection (``load_group_pairs`` plus any
    explicit pair); ``states`` maps a state name to its raw voltage-map object.
    Nets are matched by the NEW board's resolver (:func:`board_net_key`), so a
    declaration may spell a hierarchical net with or without its leading ``/``.
    """
    old_items = extract_items(old)
    new_items = extract_items(new)
    changed = changed_copper_nets(diff_items(old_items, new_items).entries)
    copper = conductor_nets(new_items)
    board_names = {net.name for net in new.nets.values() if net.number and net.name}
    key = board_net_key(new)

    peer_names: dict[str, None] = {}
    for members in peers.values():
        for name in members:
            peer_names.setdefault(key(name), None)

    required: dict[frozenset[str], tuple[str, str]] = {}
    for net in changed:
        for peer in peer_names:
            if peer != net:
                required.setdefault(frozenset((net, peer)), (net, peer))

    requested_keys = {frozenset((key(a), key(b))) for a, b in requested}

    mapped: dict[str, set[str]] = {}
    for state, raw in (states or {}).items():
        try:
            voltages, _edge_voltage = voltage_map_from_dict(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"state {state!r}: {exc}") from exc
        mapped[state] = {key(name) for name in voltages}
    state_names = tuple(mapped)

    missing: list[MissingPair] = []
    for net, peer in required.values():
        pair = (net, peer)
        absent = _absent_detail(pair, board_names, copper)
        if absent:
            missing.append(MissingPair(pair, ABSENT_CONDUCTOR, state_names, "; ".join(absent)))
            continue
        if frozenset(pair) not in requested_keys:
            missing.append(
                MissingPair(pair, NOT_REQUESTED, state_names, "no comparison requests this pair")
            )
            continue
        blocked: list[tuple[str, list[str]]] = []
        for state in state_names:
            unmapped = sorted(n for n in pair if n != BOARD_EDGE_LABEL and n not in mapped[state])
            if unmapped:
                blocked.append((state, unmapped))
        if blocked:
            detail = "; ".join(
                f"{state}: {', '.join(unmapped)} absent from the voltage map"
                for state, unmapped in blocked
            )
            missing.append(
                MissingPair(pair, MISSING_VOLTAGE, tuple(state for state, _ in blocked), detail)
            )

    return CoverageResult(
        changed_nets=changed,
        peer_groups={name: list(members) for name, members in peers.items()},
        states=list(state_names),
        required_pairs=list(required.values()),
        requested_pair_count=len(requested_keys),
        missing_pairs=missing,
    )
