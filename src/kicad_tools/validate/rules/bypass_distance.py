"""Bypass-capacitor distance rule driven by the schematic's cap-to-pin association.

A decoupling capacitor only helps the supply pin it was drawn next to.  The
old ``detect-mistakes`` pairing took *the nearest power pad of any IC on the
rail*, so on a shared rail it paired a cap with a neighbouring IC and
reported a swapped placement as fine -- or a correct one as too far (20
findings on one reporter's board).  This rule measures the PCB distance from
each cap's supply pad to the pad of **the supply pin its schematic
designates**, taken from
:func:`kicad_tools.placement.decoupling.schematic_cap_associations`.  No
pairing happens here: the association is the only source of truth, and
:class:`~kicad_tools.explain.checks.bypass.BypassCapDistanceCheck` consumes
the same :func:`measure_bypass_pairs` helper.

Rule IDs generated:

* ``bypass_distance`` -- a cap's supply pad is farther than the configured
  maximum from its associated pin's pad.  Warning severity.
* ``bypass_distance_unassociated`` -- the schematic gives no defensible
  target for a cap (``unassociated``), or the cap/pin is not on the board so
  the distance cannot be measured.  Info severity: it says the distance was
  *not* checked, which is not a distance failure and not a pass.

The routed **ground return** is measured separately (issue #11307): the
schematic names the IC ground pin (``KCT_Decouples_Return`` or an unambiguous
derivation), never the nearest ground-net land, and
:func:`resolve_return_paths` traces the shortest physical copper path from the
cap's ground pad to it through the shared contact model.  A filled zone on the
path reads as connected with an undetermined length.  Rule IDs:

* ``bypass_return_length`` -- a ``routed`` return longer than
  ``max_return_length_mm``.  Warning severity; only when a maximum is set.
* ``bypass_return_disconnected`` -- no copper joins the cap's ground pad to
  the designated IC ground pin.  Warning severity; only when a maximum is set
  or the pin was named explicitly.
* ``bypass_return_unmeasured`` -- no local length was enforced (filled plane,
  ambiguous, unassociated, unplaced or untraceable target).  Info severity;
  only when a maximum is set, so it never fails ``--strict``.

All ids are advisory (see ``DRCChecker.RULE_CATEGORY``); ``--strict`` blocks
on the warnings.  Without a schematic the rule does not run and ``kct check``
records ``bypass_distance`` as ``unknown (needs_input:schematic)`` rather than
reporting a clean pass.  Individual findings are waivable via
``.kct_waivers.json`` with ``items=[<cap ref>, <ic ref>]``.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from kicad_tools._shapely import has_shapely
from kicad_tools.analysis.trace_length import _build_pad_to_pad_graph, _shortest_path_from
from kicad_tools.schema.physical_identity import physical_pad_position
from kicad_tools.validate.copper_contact import (
    FILL,
    PAD,
    TRACK,
    VIA,
    build_copper_contact_graph,
)

from ..violations import DRCResults, DRCViolation
from .base import DRCRule

if TYPE_CHECKING:
    from kicad_tools.analysis.trace_length import _PadToPadGraph
    from kicad_tools.manufacturers import DesignRules
    from kicad_tools.placement.decoupling import SchematicCapAssociation
    from kicad_tools.schema.pcb import PCB, Footprint
    from kicad_tools.validate.copper_contact import CopperContactGraph

BYPASS_DISTANCE_RULE_ID = "bypass_distance"
BYPASS_UNASSOCIATED_RULE_ID = "bypass_distance_unassociated"
BYPASS_RETURN_LENGTH_RULE_ID = "bypass_return_length"
BYPASS_RETURN_DISCONNECTED_RULE_ID = "bypass_return_disconnected"
BYPASS_RETURN_UNMEASURED_RULE_ID = "bypass_return_unmeasured"

#: Default maximum cap-pad-to-pin-pad distance (mm).  Matches the 3 mm
#: ``detect-mistakes`` has always recommended for bypass placement.
DEFAULT_MAX_DISTANCE_MM = 3.0

PairStatus = Literal["measured", "unassociated", "unplaced"]

ReturnStatus = Literal[
    "routed",
    "connected_plane",
    "disconnected",
    "ambiguous",
    "unassociated",
    "unplaced",
    "unmeasured",
]


@dataclass(frozen=True)
class BypassPairing:
    """One schematic cap association resolved against the board.

    Attributes:
        association: The schematic association this row was built from.
        status: ``measured`` (both pads found), ``unassociated`` (the schematic
            names no target pin) or ``unplaced`` (the cap, the pin's part, or
            the pad is absent from the PCB).
        distance_mm: Cap supply pad to pin pad distance; ``None`` unless
            ``status == "measured"``.
        cap_position: Board-frame position of the cap's supply pad, if found.
        opposite_side: ``True`` when the cap and the pin's part sit on
            different board sides (the XY distance is still what is measured).
        detail: Human-readable reason for a non-measured row.
    """

    association: SchematicCapAssociation
    status: PairStatus
    distance_mm: float | None = None
    cap_position: tuple[float, float] | None = None
    opposite_side: bool = False
    detail: str = ""

    @property
    def cap(self) -> str:
        return self.association.cap.reference

    @property
    def pin_reference(self) -> str | None:
        pin = self.association.pin
        return pin.reference if pin else None

    @property
    def pin_pad(self) -> str | None:
        pin = self.association.pin
        return pin.pad if pin else None


def _copper_land_centers(footprint: Footprint, number: str) -> list[tuple[float, float]]:
    return [
        physical_pad_position(footprint, pad)
        for pad in footprint.pads
        if pad.number == number
        and pad.type != "np_thru_hole"
        and any(layer.endswith(".Cu") for layer in pad.layers)
    ]


def resolve_pairings(
    pcb: PCB, associations: Sequence[SchematicCapAssociation]
) -> list[BypassPairing]:
    """Measure each association on ``pcb``.  This is the only pairing consumer.

    Distances are between pad centres, in the board frame, from the cap's
    supply pad (``association.cap.supply_pad``) to the associated pin's pad.
    For a repeated pad number, use the nearest pair of physical copper lands.
    """
    rows: list[BypassPairing] = []
    for assoc in associations:
        cap_ref = assoc.cap.reference
        if assoc.pin is None:
            rows.append(BypassPairing(assoc, "unassociated", detail=assoc.reason))
            continue
        cap_fp = pcb.get_footprint(cap_ref)
        pin_fp = pcb.get_footprint(assoc.pin.reference)
        if cap_fp is None or pin_fp is None:
            missing = cap_ref if cap_fp is None else assoc.pin.reference
            rows.append(BypassPairing(assoc, "unplaced", detail=f"{missing} is not on the PCB"))
            continue
        cap_lands = _copper_land_centers(cap_fp, assoc.cap.supply_pad)
        pin_lands = _copper_land_centers(pin_fp, assoc.pin.pad)
        if not cap_lands or not pin_lands:
            missing_pad = (
                f"{cap_ref} pad {assoc.cap.supply_pad}"
                if not cap_lands
                else f"{assoc.pin.reference} pad {assoc.pin.pad}"
            )
            rows.append(BypassPairing(assoc, "unplaced", detail=f"{missing_pad} is not on the PCB"))
            continue
        distance, cap_pos = min(
            (math.dist(cap, pin), cap) for cap in cap_lands for pin in pin_lands
        )
        rows.append(
            BypassPairing(
                assoc,
                "measured",
                distance_mm=distance,
                cap_position=cap_pos,
                opposite_side=cap_fp.layer != pin_fp.layer,
            )
        )
    return rows


def measure_bypass_pairs(pcb: PCB, schematic_path: str | Path) -> list[BypassPairing]:
    """Associate caps from ``schematic_path`` and measure them on ``pcb``."""
    from kicad_tools.placement.decoupling import schematic_cap_associations

    return resolve_pairings(pcb, schematic_cap_associations(schematic_path))


@dataclass(frozen=True)
class BypassReturnPath:
    """One cap's ground return resolved against the board's copper.

    Attributes:
        association: The schematic association this row was built from.
        status: ``routed`` (a track/via path of known length), ``connected_plane``
            (the shortest path crosses a filled zone, so its length is
            undetermined), ``disconnected`` (no copper joins the two pads, or
            they sit on different PCB nets), ``ambiguous`` / ``unassociated``
            (the schematic names no usable ground pin), ``unplaced`` (a pad is
            absent from the PCB) or ``unmeasured`` (no geometry backend).
        cap_ground_pad: The cap's ground pad number.
        ic_reference: The designated IC, when the schematic names one.
        ic_ground_pad: The designated IC ground pad, when the schematic names one.
        ground_net: The schematic identity of the ground net (``"/GND"``).
        return_source: ``derived``, ``overridden``, ``ambiguous`` or ``unassociated``.
        path_length_mm: Supported copper path length; ``None`` unless ``routed``.
        layers: Distinct copper layers in traversal order.
        via_count: Vias on the path.
        via_transitions: Ordered ``(from_layer, to_layer)`` pairs.
        detail: Reason for a row that is not ``routed``.
    """

    association: SchematicCapAssociation
    status: ReturnStatus
    cap_ground_pad: str
    ic_reference: str | None
    ic_ground_pad: str | None
    ground_net: str
    return_source: str
    path_length_mm: float | None = None
    layers: tuple[str, ...] = ()
    via_count: int = 0
    via_transitions: tuple[tuple[str, str], ...] = ()
    detail: str = ""

    @property
    def cap(self) -> str:
        return self.association.cap.reference

    def to_dict(self) -> dict[str, Any]:
        length = self.path_length_mm
        return {
            "cap": self.cap,
            "cap_ground_pad": self.cap_ground_pad,
            "ic_reference": self.ic_reference,
            "ic_ground_pad": self.ic_ground_pad,
            "ground_net": self.ground_net,
            "return_source": self.return_source,
            "status": self.status,
            "path_length_mm": round(length, 4) if length is not None else None,
            "layers": list(self.layers),
            "via_count": self.via_count,
            "via_transitions": [list(transition) for transition in self.via_transitions],
            "detail": self.detail,
        }


def _copper_lands(pcb: PCB, ref: str, number: str) -> list[tuple[int, int]]:
    """``(footprint, pad)`` indices of the physical copper lands carrying ``number``."""
    return [
        (fi, pi)
        for fi, fp in enumerate(pcb.footprints)
        if fp.reference == ref
        for pi, pad in enumerate(fp.pads)
        if pad.number == number
        and pad.type != "np_thru_hole"
        and any(layer.endswith(".Cu") for layer in pad.layers)
    ]


def _walk_return(
    contacts: CopperContactGraph, items: Sequence[int]
) -> tuple[tuple[str, ...], tuple[tuple[str, str], ...]]:
    """Layers in traversal order and ``(from, to)`` transitions of a via walk.

    ``items`` is the path's copper item sequence with consecutive nodes of one
    item collapsed.  Only single-layer copper (tracks, fills and SMD pads)
    names a layer; a via records a transition when the single-layer copper on
    either side of it differs.
    """
    single = [
        next(iter(contacts.items[index].layers))
        if contacts.items[index].kind in (TRACK, FILL)
        or (contacts.items[index].kind == PAD and len(contacts.items[index].layers) == 1)
        else None
        for index in items
    ]
    layers = tuple(dict.fromkeys(layer for layer in single if layer is not None))
    transitions = []
    for position, index in enumerate(items):
        if contacts.items[index].kind != VIA:
            continue
        before = next((layer for layer in reversed(single[:position]) if layer), None)
        after = next((layer for layer in single[position + 1 :] if layer), None)
        if before and after and before != after:
            transitions.append((before, after))
    return layers, tuple(transitions)


def _shortest_return(
    graph: _PadToPadGraph,
    search: tuple[dict[int, float], dict[int, int]],
    cap_item: int,
    ic_item: int,
) -> tuple[float, list[int]] | None:
    """``(length, copper item sequence)`` from the cap land to one IC land, if connected."""
    start, target = graph.pad_nodes.get(cap_item), graph.pad_nodes.get(ic_item)
    dist, prev = search
    if start is None or target is None or target not in dist:
        return None
    nodes = [target]
    while nodes[-1] != start:
        nodes.append(prev[nodes[-1]])
    items = [graph.node_items[node] for node in reversed(nodes)]
    return dist[target], [item for n, item in enumerate(items) if n == 0 or item != items[n - 1]]


def resolve_return_paths(
    pcb: PCB,
    associations: Sequence[SchematicCapAssociation],
    *,
    return_pins: Mapping[str, str] | None = None,
) -> list[BypassReturnPath]:
    """Trace each association's ground return on ``pcb``.

    The target is the IC ground pin the schematic names, never the nearest
    ground-net land: an IC may tie several pins to ground, and the nearest of
    them can be the wrong one.  ``return_pins`` overrides the target per cap
    as ``{cap ref: "REF.PAD"}``.  The path is the shortest physical copper
    route through the shared contact model, built once per PCB net and shared
    by every cap on it; a filled zone on the path reads as ``connected_plane``
    with no length rather than a track-length estimate.
    """
    overrides = return_pins or {}
    graphs: dict[int, tuple[CopperContactGraph, _PadToPadGraph, dict[Any, int]]] = {}
    rows: list[BypassReturnPath] = []
    for assoc in associations:
        cap_ref, ground_pad = assoc.cap.reference, assoc.cap.ground_pad
        override = overrides.get(cap_ref)
        if override is not None:
            ic_ref, dot, ic_pad = override.rpartition(".")
            if not (ic_ref and dot and ic_pad):
                raise ValueError(f"return_pins[{cap_ref}]={override!r} must name a pin as REF.PAD")
            source = "overridden"
        elif assoc.return_pin is not None:
            ic_ref, ic_pad = assoc.return_pin.reference, assoc.return_pin.pad
            source = assoc.return_source
        else:
            rows.append(
                BypassReturnPath(
                    assoc,
                    "ambiguous" if assoc.return_source == "ambiguous" else "unassociated",
                    ground_pad,
                    None,
                    None,
                    assoc.ground_net,
                    assoc.return_source,
                    detail=assoc.return_reason,
                )
            )
            continue
        cap_lands = _copper_lands(pcb, cap_ref, ground_pad)
        ic_lands = _copper_lands(pcb, ic_ref, ic_pad)
        pads = (cap_ref, ground_pad), (ic_ref, ic_pad)
        if not cap_lands or not ic_lands:
            missing = pads[0] if not cap_lands else pads[1]
            rows.append(
                BypassReturnPath(
                    assoc,
                    "unplaced",
                    ground_pad,
                    ic_ref,
                    ic_pad,
                    assoc.ground_net,
                    source,
                    detail=f"{missing[0]} pad {missing[1]} is not on the PCB",
                )
            )
            continue
        nets = {pcb.footprints[fi].pads[pi].net_number for fi, pi in (*cap_lands, *ic_lands)}
        if 0 in nets or len(nets) != 1:
            rows.append(
                BypassReturnPath(
                    assoc,
                    "disconnected",
                    ground_pad,
                    ic_ref,
                    ic_pad,
                    assoc.ground_net,
                    source,
                    detail="the two pads are not on one PCB net",
                )
            )
            continue
        net_number = next(iter(nets))
        if not has_shapely():
            rows.append(
                BypassReturnPath(
                    assoc,
                    "unmeasured",
                    ground_pad,
                    ic_ref,
                    ic_pad,
                    assoc.ground_net,
                    source,
                    detail="tracing copper needs the shapely geometry backend",
                )
            )
            continue
        if net_number not in graphs:
            from kicad_tools.validate.connectivity import ConnectivityValidator

            contacts = build_copper_contact_graph(
                ConnectivityValidator(pcb), net_number, with_bonds=True
            )
            graphs[net_number] = (
                contacts,
                _build_pad_to_pad_graph(contacts, bonded_junctions_only=True),
                {item.key: index for index, item in enumerate(contacts.items) if item.kind == PAD},
            )
        contacts, graph, pad_items = graphs[net_number]
        best: tuple[float, list[int]] | None = None
        searches: dict[int, tuple[dict[int, float], dict[int, int]]] = {}
        for cap_key in cap_lands:
            cap_item = pad_items.get(cap_key)
            if cap_item is None:
                continue
            search = searches.setdefault(
                cap_item, _shortest_path_from(graph.adjacency, graph.pad_nodes[cap_item])
            )
            for ic_key in ic_lands:
                found = (
                    _shortest_return(graph, search, cap_item, pad_items[ic_key])
                    if ic_key in pad_items
                    else None
                )
                if found is not None and (best is None or found[0] < best[0]):
                    best = found
        if best is None:
            rows.append(
                BypassReturnPath(
                    assoc,
                    "disconnected",
                    ground_pad,
                    ic_ref,
                    ic_pad,
                    assoc.ground_net,
                    source,
                    detail=f"no copper path joins {cap_ref} pad {ground_pad} to {ic_ref} pad {ic_pad}",
                )
            )
            continue
        length, items = best
        layers, transitions = _walk_return(contacts, items)
        kinds = [contacts.items[index].kind for index in items]
        rows.append(
            BypassReturnPath(
                assoc,
                "connected_plane" if FILL in kinds else "routed",
                ground_pad,
                ic_ref,
                ic_pad,
                assoc.ground_net,
                source,
                path_length_mm=None if FILL in kinds else length,
                layers=layers,
                via_count=kinds.count(VIA),
                via_transitions=transitions,
            )
        )
    return rows


def measure_bypass_returns(
    pcb: PCB,
    schematic_path: str | Path,
    *,
    return_pins: Mapping[str, str] | None = None,
) -> list[BypassReturnPath]:
    """Associate caps from ``schematic_path`` and trace their ground returns on ``pcb``."""
    from kicad_tools.placement.decoupling import schematic_cap_associations

    return resolve_return_paths(
        pcb, schematic_cap_associations(schematic_path), return_pins=return_pins
    )


class BypassDistanceRule(DRCRule):
    """Flag bypass caps far from their designated pin, or with a poor ground return."""

    rule_id = BYPASS_DISTANCE_RULE_ID
    name = "Bypass Capacitor Distance"
    description = (
        "Measures each decoupling capacitor's distance to the supply pin its "
        "schematic designates (not the nearest pin on the rail), and the routed "
        "copper return from its ground pad to that IC's designated ground pin"
    )

    def __init__(
        self,
        schematic_path: str | Path | None,
        *,
        max_distance_mm: float = DEFAULT_MAX_DISTANCE_MM,
        severity: str = "warning",
        max_return_length_mm: float | None = None,
        return_pins: Mapping[str, str] | None = None,
    ) -> None:
        """Configure the rule.

        Args:
            schematic_path: The board's schematic.  ``None`` means the rule
                cannot run: :meth:`check` returns no findings and the caller
                (``kct check`` coverage) must report it as not run.
            max_distance_mm: Largest allowed cap-pad-to-pin-pad distance.
            severity: Severity of over-distance findings (``error``,
                ``warning`` or ``info``).  Unassociated findings are always
                ``info``.
            max_return_length_mm: Largest allowed routed ground-return length;
                ``None`` enforces no length limit and reports only an
                explicitly designated (``overridden``) disconnected return.
            return_pins: Per-cap ground-pin override ``{cap ref: "REF.PAD"}``
                replacing the schematic's return target.
        """
        if severity not in ("error", "warning", "info"):
            raise ValueError(f"invalid severity {severity!r}")
        if max_distance_mm <= 0:
            raise ValueError(f"max_distance_mm must be positive, got {max_distance_mm!r}")
        if max_return_length_mm is not None and max_return_length_mm <= 0:
            raise ValueError(f"max_return_length_mm must be positive, got {max_return_length_mm!r}")
        self.schematic_path = Path(schematic_path) if schematic_path is not None else None
        self.max_distance_mm = max_distance_mm
        self.severity = severity
        self.max_return_length_mm = max_return_length_mm
        self.return_pins = dict(return_pins) if return_pins else None
        #: ``BypassReturnPath.to_dict()`` of the last :meth:`check`, for reports.
        self.return_reports: list[dict[str, Any]] = []

    def check(self, pcb: PCB, design_rules: DesignRules) -> DRCResults:
        """Return one finding per over-distance or unmeasurable cap."""
        del design_rules
        results = DRCResults()
        if self.schematic_path is None:
            return results
        results.rules_checked = 1
        try:
            from kicad_tools.placement.decoupling import schematic_cap_associations

            associations = schematic_cap_associations(self.schematic_path)
            rows = resolve_pairings(pcb, associations)
            returns = resolve_return_paths(pcb, associations, return_pins=self.return_pins)
        except Exception as exc:  # noqa: BLE001 - an unreadable schematic must be visible
            # A schematic that cannot be associated is "not checked", never a
            # pass and never a crash of the whole ``kct check`` run.
            results.add(
                DRCViolation(
                    rule_id=BYPASS_UNASSOCIATED_RULE_ID,
                    severity="info",
                    message=(
                        f"bypass-cap distances were NOT checked: the schematic "
                        f"cap association for {self.schematic_path.name} failed "
                        f"({type(exc).__name__}: {exc})"
                    ),
                )
            )
            return results
        self.return_reports = [path.to_dict() for path in returns]
        for row in rows:
            if row.status != "measured":
                results.add(self._unmeasured_violation(pcb, row))
            elif row.distance_mm is not None and row.distance_mm > self.max_distance_mm:
                results.add(self._distance_violation(pcb, row))
        for path in returns:
            violation = self._return_violation(pcb, path)
            if violation is not None:
                results.add(violation)
        return results

    def _pad_net(self, pcb: PCB, ref: str, pad_number: str) -> tuple[str, ...]:
        fp = pcb.get_footprint(ref)
        if fp is not None:
            for pad in fp.pads:
                if pad.number == pad_number and pad.net_name:
                    return (pad.net_name,)
        return ()

    def _net(self, pcb: PCB, row: BypassPairing) -> tuple[str, ...]:
        return self._pad_net(pcb, row.cap, row.association.cap.supply_pad)

    def _distance_violation(self, pcb: PCB, row: BypassPairing) -> DRCViolation:
        assert row.distance_mm is not None and row.pin_reference is not None
        side = " (on the opposite board side)" if row.opposite_side else ""
        pos = row.cap_position
        return DRCViolation(
            rule_id=BYPASS_DISTANCE_RULE_ID,
            severity=self.severity,
            message=(
                f"{row.cap} is {row.distance_mm:.2f}mm from {row.pin_reference} pin "
                f"{row.pin_pad}{side}, the supply pin its schematic designates "
                f"({row.association.source}: {row.association.reason}); maximum "
                f"{self.max_distance_mm:g}mm -- move {row.cap} next to that pin, fix the "
                f"drawing if the association is wrong, or waive via .kct_waivers.json"
            ),
            location=(round(pos[0], 3), round(pos[1], 3)) if pos else None,
            actual_value=round(row.distance_mm, 4),
            required_value=self.max_distance_mm,
            items=(row.cap, row.pin_reference),
            nets=self._net(pcb, row),
        )

    def _unmeasured_violation(self, pcb: PCB, row: BypassPairing) -> DRCViolation:
        if row.status == "unassociated":
            what = "has no supply pin its schematic designates"
        else:
            what = "could not be measured"
        pos = pcb.get_pad_position(row.cap, row.association.cap.supply_pad)
        return DRCViolation(
            rule_id=BYPASS_UNASSOCIATED_RULE_ID,
            severity="info",
            message=(
                f"{row.cap} {what} ({row.detail}); its distance was NOT checked -- "
                f"draw it beside its supply pin, or name one with the KCT_Decouples "
                f"symbol field"
            ),
            location=(round(pos[0], 3), round(pos[1], 3)) if pos else None,
            items=(row.cap,),
            nets=self._net(pcb, row),
        )

    _UNMEASURED_WHY = {
        "connected_plane": "the shortest copper path crosses a filled plane, so its length is undetermined",
        "ambiguous": "the schematic designates no unambiguous ground pin",
        "unassociated": "the schematic names no usable ground pin",
        "unplaced": "a pad of the return is not on the PCB",
        "unmeasured": "copper cannot be traced without the shapely geometry backend",
    }

    def _return_violation(self, pcb: PCB, path: BypassReturnPath) -> DRCViolation | None:
        """Finding for one ground return, or ``None`` when nothing is enforced."""
        limit = self.max_return_length_mm
        if path.status == "routed" and (
            limit is None or path.path_length_mm is None or path.path_length_mm <= limit
        ):
            return None
        if path.status == "disconnected" and limit is None and path.return_source != "overridden":
            return None
        if path.status not in ("routed", "disconnected") and limit is None:
            return None
        pos = pcb.get_pad_position(path.cap, path.cap_ground_pad)
        location = (round(pos[0], 3), round(pos[1], 3)) if pos else None
        items = tuple(ref for ref in (path.cap, path.ic_reference) if ref)
        nets = self._pad_net(pcb, path.cap, path.cap_ground_pad)
        cap_pad = f"{path.cap} pad {path.cap_ground_pad}"
        target = (
            f"{path.ic_reference} pin {path.ic_ground_pad}"
            if path.ic_reference and path.ic_ground_pad
            else "its IC ground pin"
        )
        if path.status == "routed":
            assert path.path_length_mm is not None and limit is not None
            return DRCViolation(
                rule_id=BYPASS_RETURN_LENGTH_RULE_ID,
                severity="warning",
                message=(
                    f"{cap_pad} returns to {target} through {path.path_length_mm:.2f}mm of "
                    f"copper ({self._route(path)}), the ground pin its schematic designates "
                    f"({path.return_source}); maximum {limit:g}mm -- shorten the local ground "
                    f"return, or waive via .kct_waivers.json"
                ),
                location=location,
                actual_value=round(path.path_length_mm, 4),
                required_value=limit,
                items=items,
                nets=nets,
            )
        if path.status == "disconnected":
            return DRCViolation(
                rule_id=BYPASS_RETURN_DISCONNECTED_RULE_ID,
                severity="warning",
                message=(
                    f"{cap_pad} has no copper path to {target}, the ground pin its schematic "
                    f"designates ({path.return_source}; {path.detail}) -- route the local "
                    f"ground return, or waive via .kct_waivers.json"
                ),
                location=location,
                items=items,
                nets=nets,
            )
        assert limit is not None
        return DRCViolation(
            rule_id=BYPASS_RETURN_UNMEASURED_RULE_ID,
            severity="info",
            message=(
                f"{cap_pad}'s return to {target}{f' ({self._route(path)})' if path.layers else ''} "
                f"was NOT checked against {limit:g}mm: {self._UNMEASURED_WHY[path.status]}"
                + (f" ({path.detail})" if path.detail else "")
            ),
            location=location,
            items=items,
            nets=nets,
        )

    @staticmethod
    def _route(path: BypassReturnPath) -> str:
        vias = f"{path.via_count} via{'s' if path.via_count != 1 else ''}"
        return (
            f"layers {' -> '.join(path.layers) or 'none'}, {vias if path.via_count else 'no vias'}"
        )
