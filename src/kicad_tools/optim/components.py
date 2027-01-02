"""
Component model classes for placement optimization.

Provides dataclasses representing PCB components, pins, springs (net connections),
and keepout zones used in the force-directed placement algorithm.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING

from kicad_tools.core.geometry import rotate_pad_offset
from kicad_tools.optim.geometry import Polygon, Vector2D

if TYPE_CHECKING:
    from kicad_tools.optim.edge_placement import EdgeConstraint
    from kicad_tools.optim.thermal import ThermalProperties
    from kicad_tools.schema.pcb import Footprint


class ClusterType(Enum):
    """Type of functional cluster."""

    POWER = "power"  # IC + bypass/decoupling capacitors
    INTERFACE = "interface"  # Connector + ESD protection + series resistors
    TIMING = "timing"  # Oscillator/crystal + load capacitors
    DRIVER = "driver"  # Driver IC + gate resistors + flyback diodes


__all__ = ["Pin", "Component", "Spring", "Keepout", "FunctionalCluster", "ClusterType"]


@dataclass
class Pin:
    """A component pin with position and net assignment."""

    number: str
    x: float  # Absolute position
    y: float
    net: int = 0
    net_name: str = ""
    # Schematic pad annotations, empty on unannotated boards.
    pintype: str = ""
    pinfunction: str = ""


@dataclass
class Component:
    """
    A placeable component with outline and pins.

    The component has a position (x, y) and rotation.
    Pin positions are stored in absolute coordinates and must be
    updated when the component moves.

    ``rotation`` is the KiCad footprint angle, the value ``write_to_pcb``
    saves.  Pins and the outline are placed with
    :func:`kicad_tools.core.geometry.rotate_pad_offset`, so they sit where
    KiCad puts the pads of a footprint at that angle.
    """

    ref: str  # Reference designator (e.g., "U1")
    x: float = 0.0
    y: float = 0.0
    rotation: float = 0.0  # Current rotation (0, 90, 180, 270 when snapping)
    width: float = 1.0
    height: float = 1.0
    pins: list[Pin] = field(default_factory=list)
    fixed: bool = False  # If True, component doesn't move
    mass: float = 1.0  # For physics simulation

    # Edge constraint (if component should stay at board edge)
    edge_constraint: EdgeConstraint | None = None

    # Thermal properties (assigned during optimization setup)
    thermal_properties: ThermalProperties | None = None

    # Physics state
    vx: float = 0.0  # Linear velocity
    vy: float = 0.0
    angular_velocity: float = 0.0  # Angular velocity (deg/step)

    # Store original relative pin positions for rotation
    _pin_offsets: list[tuple[float, float]] = field(default_factory=list, repr=False)

    def __post_init__(self):
        """Initialize pin offsets from current positions."""
        if not self._pin_offsets and self.pins:
            self._compute_pin_offsets()

    @classmethod
    def from_footprint(
        cls, footprint: Footprint, *, width: float, height: float, fixed: bool = False
    ) -> Component:
        """Build a component from a PCB footprint, one pin per pad in file order.

        A pad's position in the file is relative to the footprint and not yet
        rotated, so it is the pin's offset at rotation 0 as it stands.
        """
        x, y = footprint.position
        component = cls(
            ref=footprint.reference,
            x=x,
            y=y,
            rotation=footprint.rotation,
            width=width,
            height=height,
            fixed=fixed,
            pins=[
                Pin(
                    number=pad.number,
                    x=x,
                    y=y,
                    net=pad.net_number,
                    net_name=pad.net_name,
                    pintype=pad.pintype,
                    pinfunction=pad.pinfunction,
                )
                for pad in footprint.pads
            ],
            _pin_offsets=[(pad.position[0], pad.position[1]) for pad in footprint.pads],
        )
        # Place the pins the same way every later move does.
        component.update_pin_positions()
        return component

    def _compute_pin_offsets(self):
        """Compute pin offsets relative to component center at rotation=0."""
        # Pin positions are absolute; the inverse of the pad transform is the
        # same helper at the negated angle.
        self._pin_offsets = [
            rotate_pad_offset(pin.x - self.x, pin.y - self.y, -self.rotation) for pin in self.pins
        ]

    def update_pin_positions(self):
        """Update pin absolute positions based on current component position and rotation."""
        if not self._pin_offsets:
            self._compute_pin_offsets()

        for i, pin in enumerate(self.pins):
            dx, dy = rotate_pad_offset(*self._pin_offsets[i], self.rotation)
            pin.x = self.x + dx
            pin.y = self.y + dy

    def outline(self) -> Polygon:
        """Get current component outline polygon."""
        return Polygon.from_footprint_bounds(self.x, self.y, self.width, self.height, self.rotation)

    def position(self) -> Vector2D:
        """Get position as Vector2D."""
        return Vector2D(self.x, self.y)

    def velocity(self) -> Vector2D:
        """Get velocity as Vector2D."""
        return Vector2D(self.vx, self.vy)

    def apply_force(self, force: Vector2D, dt: float):
        """Apply force to update velocity (F = ma, a = F/m)."""
        if self.fixed:
            return
        ax = force.x / self.mass
        ay = force.y / self.mass
        self.vx += ax * dt
        self.vy += ay * dt

    def apply_torque(self, torque: float, dt: float):
        """Apply torque to update angular velocity."""
        if self.fixed:
            return
        # Moment of inertia for rectangle: I = m(w^2 + h^2)/12
        inertia = self.mass * (self.width**2 + self.height**2) / 12
        angular_accel = torque / inertia
        self.angular_velocity += angular_accel * dt

    def compute_rotation_potential_torque(self, stiffness: float) -> float:
        """
        Compute torque from rotation potential with minima at 90 deg orientations.

        Uses E(theta) = -k * cos(4*theta), so tau = -dE/d(theta) = -4k * sin(4*theta)
        This creates energy wells at 0 deg, 90 deg, 180 deg, 270 deg.
        """
        if self.fixed:
            return 0.0
        # Convert to radians and multiply by 4 for 90 deg periodicity
        theta_rad = math.radians(self.rotation * 4)
        # Torque proportional to -sin(4*theta), scaled by stiffness
        # Negative sign makes it a restoring torque toward nearest well
        return -stiffness * math.sin(theta_rad)

    def rotation_potential_energy(self, stiffness: float) -> float:
        """Compute rotation potential energy (minima at 90 deg slots)."""
        theta_rad = math.radians(self.rotation * 4)
        # E = -k * cos(4*theta), shifted so minimum is 0
        return stiffness * (1 - math.cos(theta_rad))

    def update_position(self, dt: float, max_angular_velocity: float = 15.0):
        """Update position and rotation from velocities."""
        if self.fixed:
            return
        self.x += self.vx * dt
        self.y += self.vy * dt

        # Clamp and apply angular velocity
        if abs(self.angular_velocity) > max_angular_velocity:
            self.angular_velocity = math.copysign(max_angular_velocity, self.angular_velocity)
        self.rotation += self.angular_velocity * dt
        self.rotation = self.rotation % 360

    def apply_damping(self, linear: float, angular: float):
        """Apply velocity damping."""
        self.vx *= linear
        self.vy *= linear
        self.angular_velocity *= angular


@dataclass
class Spring:
    """
    A spring connecting two pins.

    Used to model net connections - pins on the same net should
    be pulled together to minimize wire length.
    """

    # Component references and pin numbers
    comp1_ref: str
    pin1_num: str
    comp2_ref: str
    pin2_num: str

    # Spring parameters
    stiffness: float = 1.0  # Spring constant k
    rest_length: float = 0.0  # Natural length (usually 0 for nets)
    net: int = 0
    net_name: str = ""


class PinNetResolver:
    """Resolve pin connectivity consistently for cluster detection and springs.

    Positive net IDs are authoritative. A name-only pin joins a numbered
    net only when the name identifies exactly one ID. Otherwise the name
    is its own key, distinct from every numbered net. The empty key means
    the pin has neither an ID nor a name and must be skipped.
    """

    def __init__(self, components: Iterable[Component]):
        self._names: dict[int, str] = {}
        ids: dict[str, set[int]] = defaultdict(set)
        for component in components:
            for pin in component.pins:
                if pin.net > 0 and pin.net_name:
                    self._names[pin.net] = pin.net_name
                    ids[pin.net_name].add(pin.net)
        self._unique = {name: next(iter(nums)) for name, nums in ids.items() if len(nums) == 1}

    def key(self, pin: Pin) -> int | str:
        if pin.net > 0:
            return pin.net
        return self._unique.get(pin.net_name, pin.net_name)

    def name(self, key: int | str) -> str:
        return self._names.get(key, "") if isinstance(key, int) else key


@dataclass
class Keepout:
    """
    A keepout zone where components cannot be placed.

    Modeled as a charged polygon that repels all components.
    Use for mounting holes, board edge clearances, or exclusion zones.
    """

    outline: Polygon
    charge_multiplier: float = 10.0  # Higher = stronger repulsion
    name: str = ""


@dataclass
class FunctionalCluster:
    """
    A group of functionally-related components that should be placed near each other.

    Used to enforce proximity constraints during placement optimization.
    For example, bypass capacitors should be placed immediately adjacent to
    the IC power pins they decouple.

    Attributes:
        cluster_type: Type of functional grouping (power, interface, timing, driver)
        anchor: Reference designator of the main component (e.g., "U1")
        members: List of other component reference designators in the cluster
        max_distance_mm: Maximum allowed distance from anchor center (in mm)
        anchor_pin: Optional specific pin on anchor that members should be near
        member_pins: Optional member reference -> the anchor pin that member
            serves. Power clusters use it to spring each bypass capacitor to
            its own supply pin; members left out are paired by distance.
    """

    cluster_type: ClusterType
    anchor: str  # Reference designator of main component (e.g., "U1")
    members: list[str] = field(default_factory=list)  # Other components in cluster
    max_distance_mm: float = 5.0  # Maximum distance from anchor
    anchor_pin: str | None = None  # Specific pin on anchor (e.g., "VCC")
    member_pins: dict[str, str] = field(default_factory=dict)  # Member -> anchor pin

    @property
    def all_components(self) -> list[str]:
        """Get all component references in the cluster (anchor + members)."""
        return [self.anchor] + list(self.members)
