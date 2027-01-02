"""
Functional clustering detection for component placement.

Analyzes netlist to identify functionally-related component groups
that should be placed near each other during optimization.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import TYPE_CHECKING

from kicad_tools.optim.components import (
    ClusterType,
    Component,
    FunctionalCluster,
    PinNetResolver,
)
from kicad_tools.router.net_class import is_ground_rail_name, is_power_rail_name, is_power_rail_pin

if TYPE_CHECKING:
    from kicad_tools.placement.decoupling import SupplyPin

__all__ = ["detect_functional_clusters", "ClusterDetector"]


# Oscillator/crystal pin patterns
CRYSTAL_PIN_PATTERNS = [
    r"^X(TAL)?(IN|OUT|I|O)?[12]?$",
    r"^OSC(IN|OUT)?[12]?$",
    r"^CLK(IN|OUT)?$",
    r"^Y[12]$",
]

# ESD protection device patterns (reference prefix)
ESD_DEVICE_PREFIXES = {"D", "TVS", "ESD"}

# Connector reference prefixes
CONNECTOR_PREFIXES = {"J", "CN", "P", "USB", "CONN"}

# IC reference prefixes
IC_PREFIXES = {"U", "IC"}


def detect_functional_clusters(
    components: list[Component],
    include_power: bool = True,
    include_timing: bool = True,
    include_interface: bool = True,
    include_driver: bool = True,
    designated_pins: Mapping[str, SupplyPin] | None = None,
) -> list[FunctionalCluster]:
    """
    Analyze components and detect functional clusters.

    Args:
        components: List of Component objects with pin/net information
        include_power: Detect power/bypass clusters
        include_timing: Detect crystal/oscillator clusters
        include_interface: Detect connector/ESD clusters
        include_driver: Detect driver clusters
        designated_pins: Capacitor reference -> the IC supply pin its
            schematic designates, for the power clusters (see
            :meth:`ClusterDetector.detect_power_clusters`)

    Returns:
        List of detected FunctionalCluster objects
    """
    detector = ClusterDetector(components)
    clusters = []

    if include_power:
        clusters.extend(detector.detect_power_clusters(designated_pins))

    if include_timing:
        clusters.extend(detector.detect_timing_clusters(designated_pins))

    if include_interface:
        clusters.extend(detector.detect_interface_clusters())

    if include_driver:
        clusters.extend(detector.detect_driver_clusters())

    return clusters


class ClusterDetector:
    """
    Detects functional component clusters from netlist analysis.

    Uses heuristics based on component types, pin names, net connections,
    and component values to identify groups that should be placed together.
    """

    def __init__(self, components: list[Component]):
        """
        Initialize detector with component list.

        Args:
            components: List of Component objects with pin and net info
        """
        self.components = components
        self._component_map: dict[str, Component] = {c.ref: c for c in components}
        self._nets = PinNetResolver(components)
        self._net_to_pins: dict[int | str, list[tuple[str, str]]] = {}
        self._build_net_index()

    def _build_net_index(self):
        """Build index of nets to (component_ref, pin_number) tuples."""
        for comp in self.components:
            for pin in comp.pins:
                if net := self._nets.key(pin):
                    self._net_to_pins.setdefault(net, []).append((comp.ref, pin.number))

    def _get_ref_prefix(self, ref: str) -> str:
        """Extract alphabetic prefix from reference designator."""
        return "".join(c for c in ref if c.isalpha()).upper()

    def _is_capacitor(self, ref: str) -> bool:
        """Check if component is a capacitor."""
        return self._get_ref_prefix(ref) == "C"

    def _is_ic(self, ref: str) -> bool:
        """Check if component is an IC."""
        prefix = self._get_ref_prefix(ref)
        return prefix in IC_PREFIXES

    def _is_connector(self, ref: str) -> bool:
        """Check if component is a connector."""
        prefix = self._get_ref_prefix(ref)
        return prefix in CONNECTOR_PREFIXES

    def _is_diode(self, ref: str) -> bool:
        """Check if component is a diode (including ESD protection)."""
        prefix = self._get_ref_prefix(ref)
        return prefix in ESD_DEVICE_PREFIXES or prefix == "D"

    def _is_resistor(self, ref: str) -> bool:
        """Check if component is a resistor."""
        return self._get_ref_prefix(ref) == "R"

    def _is_crystal(self, ref: str) -> bool:
        """Check if component is a crystal/oscillator."""
        prefix = self._get_ref_prefix(ref)
        return prefix in {"Y", "X", "XTAL"}

    def _is_crystal_pin(self, pin_name: str) -> bool:
        """Check if pin name matches crystal/oscillator patterns."""
        name_upper = pin_name.upper()
        return any(re.match(pattern, name_upper, re.IGNORECASE) for pattern in CRYSTAL_PIN_PATTERNS)

    def _components_on_net(self, net: int | str) -> list[str]:
        """Get all component refs connected to a net."""
        pins = self._net_to_pins.get(net, [])
        return sorted({ref for ref, _ in pins})

    def detect_power_clusters(
        self, designated_pins: Mapping[str, SupplyPin] | None = None
    ) -> list[FunctionalCluster]:
        """
        Detect power clusters (IC + the bypass capacitors that serve it).

        Uses the pairing ``kct optimize-placement`` uses (issue #12128).
        :func:`~kicad_tools.placement.decoupling.identify_decoupling_groups`
        finds the supply-to-ground capacitors and the IC supply pins on each
        rail, and :func:`~kicad_tools.placement.decoupling.assign_caps_to_pins`
        gives every supply pin one capacitor before any pin gets a second.
        Each capacitor joins the cluster of the IC whose pin it was given, so
        ICs that share a rail each get capacitors, and the result does not
        depend on the order of the components.

        Args:
            designated_pins: Capacitor reference -> the IC supply pin its
                schematic designates. Those capacitors take that pin; the
                rest are paired by distance.

        Returns:
            One cluster per IC that was given a capacitor, sorted by anchor.
            ``member_pins`` records the supply pin each capacitor was given.
        """
        from kicad_tools.placement.cost import Net
        from kicad_tools.placement.decoupling import (
            assign_caps_to_pins,
            identify_decoupling_groups,
        )

        pin_types: dict[tuple[str, str], tuple[str, str]] = {}
        positions: dict[tuple[str, str], tuple[float, float]] = {}
        for comp in self.components:
            for pin in comp.pins:
                key = (comp.ref, pin.number)
                if pin.pintype:
                    pin_types[key] = (pin.pintype, pin.pinfunction)
                positions.setdefault(key, (pin.x, pin.y))
        groups = identify_decoupling_groups(
            [Net(self._nets.name(net), pins) for net, pins in self._net_to_pins.items()],
            pin_types=pin_types,
            designated_pins=designated_pins,
        )

        # IC reference -> {capacitor reference: the IC pin it was given}
        served: dict[str, dict[str, str]] = {}
        for group in groups:
            for cap, supply_pin, _ in assign_caps_to_pins(group, positions):
                served.setdefault(supply_pin.reference, {})[cap.reference] = supply_pin.pad

        return [
            FunctionalCluster(
                cluster_type=ClusterType.POWER,
                anchor=ic,
                members=sorted(caps),
                max_distance_mm=3.0,  # Bypass caps should be very close
                member_pins=dict(sorted(caps.items())),
            )
            for ic, caps in sorted(served.items())
        ]

    def _supply_and_return_nets(
        self, designated_pins: Mapping[str, SupplyPin] | None
    ) -> set[int | str]:
        """Nets that carry power or ground, by name, pin type or schematic choice."""
        designated = {(pin.reference, pin.pad) for pin in (designated_pins or {}).values()}
        nets = set()
        for net in self._net_to_pins:
            name = self._nets.name(net)
            if is_ground_rail_name(name) or is_power_rail_name(name):
                nets.add(net)
        for comp in self.components:
            for pin in comp.pins:
                if (comp.ref, pin.number) in designated or is_power_rail_pin(
                    pin.pintype, pin.pinfunction
                ):
                    if net := self._nets.key(pin):
                        nets.add(net)
        return nets

    def detect_timing_clusters(
        self, designated_pins: Mapping[str, SupplyPin] | None = None
    ) -> list[FunctionalCluster]:
        """
        Detect timing clusters (crystal + load capacitors).

        Heuristic: Find crystals connected to IC oscillator pins with load caps to ground.
        Supply and ground nets are not timing connections: a powered oscillator
        shares its rail with other ICs and with its own bypass capacitor.

        Args:
            designated_pins: Capacitor reference -> the supply pin its
                schematic designates. The nets of those pins are supplies.
        """
        clusters: list[FunctionalCluster] = []
        power_nets = self._supply_and_return_nets(designated_pins)

        # Find all crystals
        crystals = [c for c in self.components if self._is_crystal(c.ref)]

        for crystal in crystals:
            load_caps: list[str] = []
            anchor_ic: str | None = None

            # Find what's connected to crystal pins
            for pin in crystal.pins:
                net = self._nets.key(pin)
                if not net or net in power_nets:
                    continue
                connected_refs = self._components_on_net(net)

                for ref in connected_refs:
                    if ref == crystal.ref:
                        continue

                    # Look for load capacitors (one pin to crystal, other to ground)
                    if self._is_capacitor(ref):
                        cap_comp = self._component_map.get(ref)
                        if cap_comp:
                            for cap_pin in cap_comp.pins:
                                other = self._nets.key(cap_pin)
                                if other != net and is_ground_rail_name(self._nets.name(other)):
                                    if ref not in load_caps:
                                        load_caps.append(ref)
                                    break

                    # Look for connected IC (the anchor)
                    if self._is_ic(ref) and anchor_ic is None:
                        anchor_ic = ref

            if anchor_ic:
                # Cluster includes crystal and load caps, anchored on IC
                members = [crystal.ref] + load_caps
                cluster = FunctionalCluster(
                    cluster_type=ClusterType.TIMING,
                    anchor=anchor_ic,
                    members=members,
                    max_distance_mm=5.0,
                )
                clusters.append(cluster)

        return clusters

    def detect_interface_clusters(self) -> list[FunctionalCluster]:
        """
        Detect interface clusters (connector + ESD protection + series resistors).

        Heuristic: Find ESD diodes and series resistors connected between
        connector pins and an IC.
        """
        clusters: list[FunctionalCluster] = []

        # Find all connectors
        connectors = [c for c in self.components if self._is_connector(c.ref)]

        for conn in connectors:
            esd_devices: list[str] = []
            series_resistors: list[str] = []

            # Check each connector pin
            for pin in conn.pins:
                connected_refs = self._components_on_net(self._nets.key(pin))

                for ref in connected_refs:
                    if ref == conn.ref:
                        continue

                    # ESD devices connected to connector pins
                    if self._is_diode(ref) and ref not in esd_devices:
                        esd_devices.append(ref)

                    # Series resistors on signal lines
                    if self._is_resistor(ref) and ref not in series_resistors:
                        # Check if resistor is in series (has exactly 2 pins with different nets)
                        res_comp = self._component_map.get(ref)
                        if res_comp and len(res_comp.pins) == 2:
                            nets = {key for p in res_comp.pins if (key := self._nets.key(p))}
                            if len(nets) == 2:  # Different nets on each pin = series
                                series_resistors.append(ref)

            members = esd_devices + series_resistors
            if members:
                cluster = FunctionalCluster(
                    cluster_type=ClusterType.INTERFACE,
                    anchor=conn.ref,
                    members=members,
                    max_distance_mm=8.0,  # Interface components can be slightly spread
                )
                clusters.append(cluster)

        return clusters

    def detect_driver_clusters(self) -> list[FunctionalCluster]:
        """
        Detect driver clusters (driver IC + gate resistors + flyback diodes).

        Heuristic: Find resistors and diodes connected to driver IC outputs.
        This is a simplified detection that looks for drivers with external components.
        """
        clusters: list[FunctionalCluster] = []

        # Find ICs that might be drivers (have output pins connected to R or D)
        for ic in (c for c in self.components if self._is_ic(c.ref)):
            gate_resistors: list[str] = []
            flyback_diodes: list[str] = []

            for pin in ic.pins:
                connected_refs = self._components_on_net(self._nets.key(pin))

                for ref in connected_refs:
                    if ref == ic.ref:
                        continue

                    # Gate resistors
                    if self._is_resistor(ref) and ref not in gate_resistors:
                        gate_resistors.append(ref)

                    # Flyback diodes
                    if self._is_diode(ref) and ref not in flyback_diodes:
                        flyback_diodes.append(ref)

            # Only create cluster if we have both resistors and diodes
            # This is a heuristic to identify driver configurations
            if gate_resistors and flyback_diodes:
                members = gate_resistors + flyback_diodes
                cluster = FunctionalCluster(
                    cluster_type=ClusterType.DRIVER,
                    anchor=ic.ref,
                    members=members,
                    max_distance_mm=6.0,
                )
                clusters.append(cluster)

        return clusters
