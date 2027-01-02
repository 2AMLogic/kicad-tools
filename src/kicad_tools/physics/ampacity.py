"""IPC-2221 ampacity: derive minimum trace width from target current.

This module provides a closed-form inversion of the IPC-2221 empirical
current-carrying-capacity formula, giving the minimum trace width (mm)
needed to carry a target current at a given temperature rise and copper
weight.

Unlike :func:`kicad_tools.physics.TransmissionLine.width_for_impedance`
(a stackup bisection solver), the ampacity width is a direct closed-form
computation and does NOT depend on the board stackup or
:class:`TransmissionLine`.

The IPC-2221 formula relates current to copper cross-sectional area:

    I = k * delta_t_c**0.44 * A**0.725

where

    - I: current in amps
    - delta_t_c: temperature rise above ambient, in degrees Celsius
    - A: copper cross-sectional area in mils**2 (1 mil = 0.001 inch)
    - k = 0.048 for external (outer) copper layers
    - k = 0.024 for internal copper layers (internal traces shed heat
      less effectively, so they need much more copper for the same
      current / temperature rise)

Inverting for the required area given a target current:

    A = (I / (k * delta_t_c**0.44))**(1/0.725)

The area is then converted to a width via the copper thickness (derived
from the copper weight in oz/ft**2).

Example:
    >>> from kicad_tools.physics.ampacity import width_for_current
    >>> # 15 A on a 2 oz external layer at a 10 C rise wants ~6.3 mm.
    >>> round(width_for_current(15, copper_weight_oz=2, delta_t_c=10), 2)
    6.29

Pulsed / duty-cycled current (Issue #4980)
------------------------------------------

The IPC-2221 inversion above answers one question: how wide must copper be
to carry a **steady** current at a bounded temperature rise. A branch that
carries a repetitive pulse (switching ripple, an inrush event, an LED
strobe) needs two *different* questions answered, and this module provides
one function for each:

* :func:`rms_current_for_duty_cycle` -- the thermally equivalent RMS
  current of a rectangular pulse train. Joule heating goes as I**2, so the
  steady current that heats the copper equally is the RMS of the waveform,
  not its peak and not its average. Feeding that RMS into
  :func:`width_for_current` gives the *thermal design* width. This is the
  standard quasi-steady treatment and is valid when the pulse period is
  short compared with the trace's thermal time constant; for a pulse long
  enough to heat the copper on its own, the peak should be treated as
  continuous instead (callers that cannot establish which regime applies
  must say so rather than silently averaging -- see
  :meth:`kicad_tools.router.current_paths.CurrentPathSpec.thermal_design_current`).
* :func:`adiabatic_fusing_current` -- the Onderdonk adiabatic fusing
  current: the peak current that would melt the conductor in a pulse of a
  given duration, assuming none of the heat escapes. This is a
  *destruction* floor, not a design target: a trace sized only to survive
  its fusing limit has no margin at all. Because it assumes zero heat
  loss, it is conservative (real traces shed heat, so the true fusing
  current is higher), and it grows without bound as the pulse shortens, so
  it is only meaningful for a *declared*, finite pulse duration.

Current sharing along a via row (Issue #10958)
----------------------------------------------

:func:`via_barrel_current_capacity` rates one barrel, and the
``path_ampacity`` rule sums it over the barrels of a proved-parallel group.
That sum presumes ideal current sharing. The copper *between* the barrels
-- the rails on both joined layers -- has resistance of its own, so the
barrel nearest the entry or the exit carries more than its equal share: a
row can pass the aggregate rating while its hottest barrel exceeds its own
limit. :func:`via_row_current_sharing` solves the row as a 1-D resistive
ladder (two rails, one rung per barrel, the current injected where the
path's copper enters one rail and extracted where it leaves the other) and
returns each barrel's share. It is a comparative screening estimate, not a
thermal simulation: heat is not coupled between barrels and AC effects are
ignored.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import TYPE_CHECKING

from kicad_tools.physics.constants import COPPER_CONDUCTIVITY

if TYPE_CHECKING:
    from collections.abc import Sequence

    from kicad_tools.manufacturers import DesignRules
    from kicad_tools.schema.pcb import PCB

# IPC-2221 empirical constant k, by layer position.
_K_EXTERNAL = 0.048
_K_INTERNAL = 0.024

# IPC-2221 exponents.
_DELTA_T_EXPONENT = 0.44
IPC2221_AREA_EXPONENT = 0.725
DEFAULT_TRACE_RISE_C = 10.0

# Unit conversions.
_MILS_PER_OZ = 1.378  # 1 oz/ft**2 copper ~= 1.378 mils (~= 0.035 mm) thick
_MM_PER_MIL = 0.0254  # 1 mil = 0.001 inch = 0.0254 mm

_VALID_LAYERS = ("external", "internal")

# --- Onderdonk adiabatic fusing constants (copper) -------------------------
# I = A_cmil * sqrt( log10((T_m - T_a)/(234 + T_a) + 1) / (33 * t) )
#
# ``234`` is the inverse temperature coefficient of resistivity for copper
# (the temperature, in degrees C below zero, at which copper's resistance
# would extrapolate to zero); ``33`` and the log10 form are Onderdonk's
# empirical constants for the adiabatic short-time heating of copper, with
# area expressed in circular mils and time in seconds.
_COPPER_MELTING_C = 1083.0
_COPPER_INVERSE_TEMP_COEFF_C = 234.0
_ONDERDONK_TIME_CONSTANT = 33.0

# 1 circular mil = the area of a circle 1 mil in diameter = pi/4 mils**2,
# so mils**2 -> circular mils multiplies by 4/pi.
_CIRCULAR_MILS_PER_SQUARE_MIL = 4.0 / math.pi


def _required_area_mils2(current_a: float, k: float, delta_t_c: float) -> float:
    return float((current_a / (k * delta_t_c**_DELTA_T_EXPONENT)) ** (1.0 / IPC2221_AREA_EXPONENT))


def trace_section_thermal(
    current_a: float,
    area_mm2: float,
    *,
    external: bool,
    target_rise_c: float = DEFAULT_TRACE_RISE_C,
) -> tuple[float, float]:
    """IPC-2221 current at the target rise (A) and estimated rise at the supplied current (°C).

    Use the physical cross-section including the foil thickness on this layer.
    """
    if not all(math.isfinite(value) for value in (current_a, area_mm2, target_rise_c)):
        raise ValueError("current, physical area and target rise must be finite")
    if current_a < 0 or area_mm2 <= 0 or target_rise_c <= 0:
        raise ValueError("current must be nonnegative and area and target rise must be positive")
    k = _K_EXTERNAL if external else _K_INTERNAL
    area_mils2 = area_mm2 / _MM_PER_MIL**2
    capacity_a = k * target_rise_c**_DELTA_T_EXPONENT * area_mils2**IPC2221_AREA_EXPONENT
    rise_c = target_rise_c * (current_a / capacity_a) ** (1.0 / _DELTA_T_EXPONENT)
    return float(capacity_a), float(rise_c)


def width_for_current(
    current_a: float,
    copper_weight_oz: float,
    delta_t_c: float = DEFAULT_TRACE_RISE_C,
    layer: str = "external",
) -> float:
    """Derive the minimum trace width (mm) for a target current via IPC-2221.

    Solves the IPC-2221 current-capacity formula
    ``I = k * delta_t_c**0.44 * A**0.725`` for the copper cross-sectional
    area ``A`` given a target current ``I``, then converts that area to a
    trace width using the copper thickness implied by ``copper_weight_oz``.

    Args:
        current_a: Target current in amps (must be > 0).
        copper_weight_oz: Copper foil weight in oz/ft**2 (must be > 0).
            External-layer nets typically use ``DesignRules.outer_copper_oz``;
            internal-layer nets use ``DesignRules.inner_copper_oz``.
        delta_t_c: Allowed temperature rise above ambient, in degrees
            Celsius (must be > 0). Defaults to ``10.0``, the conservative
            value used by most commercial IPC-2221 calculators.
        layer: ``"external"`` (k = 0.048) or ``"internal"`` (k = 0.024).
            Internal layers shed heat less effectively and therefore need
            a wider trace for the same current / temperature rise.

    Returns:
        Minimum trace width in millimeters.

    Raises:
        ValueError: If ``current_a``, ``copper_weight_oz``, or
            ``delta_t_c`` is non-positive, or if ``layer`` is not one of
            ``{"external", "internal"}``.
    """
    if current_a <= 0:
        raise ValueError(f"current_a must be positive, got {current_a}")
    if copper_weight_oz <= 0:
        raise ValueError(f"copper_weight_oz must be positive, got {copper_weight_oz}")
    if delta_t_c <= 0:
        raise ValueError(f"delta_t_c must be positive, got {delta_t_c}")
    if layer not in _VALID_LAYERS:
        raise ValueError(f"layer must be one of {_VALID_LAYERS}, got {layer!r}")

    k = _K_EXTERNAL if layer == "external" else _K_INTERNAL

    # Invert IPC-2221 for the required cross-sectional area (mils**2).
    area_mils2 = _required_area_mils2(current_a, k, delta_t_c)

    # Copper thickness for this weight, in mils.
    thickness_mils = copper_weight_oz * _MILS_PER_OZ

    # width = area / thickness, converted mils -> mm.
    width_mils = area_mils2 / thickness_mils
    return float(width_mils * _MM_PER_MIL)


def required_trace_width_mm(
    current_a: float,
    design_rules: DesignRules,
    *,
    external: bool,
) -> float:
    """Minimum trace width (mm) for a current on one layer class of a profile.

    The single profile-to-solver mapping behind the ampacity DRC rules, the
    generated ``.kicad_dru`` rules, the export skip warning and the routing
    advisory, so they agree on the width (Issue #12398): outer copper uses
    ``outer_copper_oz`` and the external constant, inner copper uses
    ``inner_copper_oz`` and the internal one, both at the default rise.

    Whether the layer class exists is the caller's decision: a profile without
    inner copper (``inner_copper_oz == 0``) raises ``ValueError`` for
    ``external=False``, as :func:`width_for_current` does.
    """
    if external:
        return width_for_current(
            current_a, copper_weight_oz=design_rules.outer_copper_oz, layer="external"
        )
    return width_for_current(
        current_a, copper_weight_oz=design_rules.inner_copper_oz, layer="internal"
    )


#: Via barrel plating thickness assumed by :func:`via_barrel_current_capacity`
#: (mm). 20 um is the IPC-6012 Class 2 *average* barrel plating requirement
#: (what most fabs build to by default); Class 3 is 25 um average, and the
#: Class 2 thin-area minimum is 18 um. The lower Class 2 figure is used so a
#: screening rule whose failure mode is a false pass is not optimistic.
#: Barrel plating is unrelated to the 1 oz (35 um) foil weight. See
#: ``docs/research/via-current-capacity.md`` for the model and its sources.
VIA_PLATING_THICKNESS_MM = 0.020


def via_barrel_current_capacity(
    drill_mm: float,
    delta_t_c: float = 10.0,
    plating_mm: float = VIA_PLATING_THICKNESS_MM,
) -> float:
    """Approximate continuous current (A) one plated via barrel can carry.

    Applies the same IPC-2221 external-layer formula as
    :func:`width_for_current` to the copper annulus of the barrel
    (``pi * t * (drill + t)``), assuming ``plating_mm`` of plating. This is a
    simple screening model (issue #8745), not a thermal simulation: the barrel
    is treated as a conductor in free air at ``delta_t_c`` rise. Applying the
    external-layer constant to a barrel annulus is a calculator convention,
    not something IPC-2221 specifies for vias; see
    ``docs/research/via-current-capacity.md``.
    """
    if drill_mm <= 0 or plating_mm <= 0 or delta_t_c <= 0:
        return 0.0
    area_mm2 = math.pi * plating_mm * (drill_mm + plating_mm)
    area_mils2 = area_mm2 / (_MM_PER_MIL**2)
    return float(_K_EXTERNAL * delta_t_c**_DELTA_T_EXPONENT * area_mils2**IPC2221_AREA_EXPONENT)


def via_drill_for_current(current_a: float) -> float:
    """Minimum finished drill (mm) under the default single-barrel capacity screen."""
    if not math.isfinite(current_a) or current_a <= 0:
        raise ValueError(f"current_a must be finite and positive, got {current_a}")
    area_mm2 = _required_area_mils2(current_a, _K_EXTERNAL, 10.0) * _MM_PER_MIL**2
    # Invert the plated annulus used by via_barrel_current_capacity.
    plating = VIA_PLATING_THICKNESS_MM
    return max(0.0, area_mm2 / (math.pi * plating) - plating)


# --- Resistive current sharing along a via row (Issue #10958) -------------

#: Volumetric resistivity of copper at 20 C in ohm·mm, so that
#: ``R = COPPER_RESISTIVITY_OHM_MM * length_mm / area_mm2``. The inverse of
#: :data:`~kicad_tools.physics.constants.COPPER_CONDUCTIVITY` (5.8e7 S/m).
COPPER_RESISTIVITY_OHM_MM = 1000.0 / COPPER_CONDUCTIVITY


def via_barrel_resistance_ohm(
    drill_mm: float,
    barrel_length_mm: float,
    plating_mm: float = VIA_PLATING_THICKNESS_MM,
) -> float:
    """End-to-end resistance (ohm) of one plated barrel.

    The same plating annulus :func:`via_barrel_current_capacity` rates
    (``pi * t * (drill + t)``) over the plated ``barrel_length_mm``.
    ``math.inf`` for a barrel with no conducting copper or no length, so a
    caller building a ladder never divides by zero.
    """
    if drill_mm <= 0 or plating_mm <= 0 or barrel_length_mm <= 0:
        return math.inf
    area_mm2 = math.pi * plating_mm * (drill_mm + plating_mm)
    return COPPER_RESISTIVITY_OHM_MM * barrel_length_mm / area_mm2


def via_barrel_temperature_rise(
    current_a: float,
    drill_mm: float,
    plating_mm: float = VIA_PLATING_THICKNESS_MM,
) -> float:
    """Rise (C) at which :func:`via_barrel_current_capacity` returns ``current_a``.

    The inverse of the barrel screen, so a barrel carrying more than its
    10 C rating can be reported with the rise its current projects.
    ``math.inf`` when the barrel has no conducting copper.
    """
    if current_a <= 0:
        return 0.0
    if drill_mm <= 0 or plating_mm <= 0:
        return math.inf
    area_mm2 = math.pi * plating_mm * (drill_mm + plating_mm)
    area_mils2 = area_mm2 / (_MM_PER_MIL**2)
    rated = _K_EXTERNAL * area_mils2**IPC2221_AREA_EXPONENT
    return float((current_a / rated) ** (1.0 / _DELTA_T_EXPONENT))


@dataclass(frozen=True)
class RailSpan:
    """One constant-section stretch of a rail between two consecutive stations.

    ``width_mm`` of foil ``thickness_mm`` thick carries ``width * thickness``
    of copper; ``extra_area_mm2`` is any conductor bonded in parallel over
    the whole stretch (a buttress wire soldered along the trace). A stretch
    with neither is an open circuit.
    """

    length_mm: float
    width_mm: float
    thickness_mm: float
    extra_area_mm2: float = 0.0

    @property
    def area_mm2(self) -> float:
        copper = max(self.width_mm, 0.0) * max(self.thickness_mm, 0.0)
        return copper + max(self.extra_area_mm2, 0.0)

    @property
    def resistance_ohm(self) -> float:
        area = self.area_mm2
        if area <= 0 or self.length_mm <= 0:
            return math.inf
        return COPPER_RESISTIVITY_OHM_MM * self.length_mm / area


@dataclass(frozen=True)
class BarrelLoad:
    """What the ladder says one barrel of a row carries.

    Attributes:
        station_mm: Position of the barrel along the ladder, in mm from the
            ladder's first station.
        drill_mm: Finished hole.
        current_a: Estimated current in the barrel.
        share: ``current_a`` as a fraction of the row's current.
        capacity_a: The barrel's own :func:`via_barrel_current_capacity`.
        rise_c: Temperature rise the current projects, from
            :func:`via_barrel_temperature_rise`.
    """

    station_mm: float
    drill_mm: float
    current_a: float
    share: float
    capacity_a: float
    rise_c: float


@dataclass(frozen=True)
class ViaRowSharing:
    """Per-barrel result of :func:`via_row_current_sharing`."""

    barrels: tuple[BarrelLoad, ...]
    delta_t_c: float

    @property
    def hottest_index(self) -> int:
        """Index of the barrel projecting the highest temperature rise.

        With equal drills that is the barrel carrying the most current; with
        unequal ones a wider barrel can carry more current yet run cooler
        than a narrow neighbour, so the rise -- current against the barrel's
        own limit -- decides.
        """
        return max(
            range(len(self.barrels)),
            key=lambda i: (self.barrels[i].rise_c, self.barrels[i].current_a),
        )

    @property
    def hottest(self) -> BarrelLoad:
        return self.barrels[self.hottest_index]


def _solve_linear(matrix: list[list[float]], rhs: list[float]) -> list[float]:
    """Gaussian elimination with partial pivoting for a small dense system."""
    n = len(rhs)
    augmented = [row[:] + [rhs[i]] for i, row in enumerate(matrix)]
    for col in range(n):
        pivot = max(range(col, n), key=lambda r: abs(augmented[r][col]))
        if abs(augmented[pivot][col]) < 1e-300:
            raise ValueError("singular ladder: the entry and exit are not connected by copper")
        augmented[col], augmented[pivot] = augmented[pivot], augmented[col]
        inverse = 1.0 / augmented[col][col]
        pivot_row = augmented[col]
        for r in range(col + 1, n):
            factor = augmented[r][col] * inverse
            if factor == 0.0:
                continue
            row = augmented[r]
            for c in range(col, n + 1):
                row[c] -= factor * pivot_row[c]
    solution = [0.0] * n
    for r in range(n - 1, -1, -1):
        row = augmented[r]
        total = row[n] - sum(row[c] * solution[c] for c in range(r + 1, n))
        solution[r] = total / row[r]
    return solution


def resistive_ladder_currents(
    rail_a_ohm: Sequence[float],
    rail_b_ohm: Sequence[float],
    rungs: Sequence[tuple[int, float]],
    *,
    entry: int,
    exit: int,
    current_a: float,
) -> tuple[float, ...]:
    """Current through each rung of a two-rail resistive ladder, in amps.

    The ladder has ``len(rail_a_ohm) + 1`` stations. ``rail_a_ohm[k]`` is
    the resistance between stations ``k`` and ``k + 1`` on rail A and
    ``rail_b_ohm[k]`` the same on rail B; ``rungs`` lists ``(station,
    resistance_ohm)`` per conductor joining the two rails there. ``current_a``
    is injected into rail A at station ``entry`` and extracted from rail B
    at station ``exit``. Every resistance is finite and positive, or
    ``math.inf`` for a missing conductor. Returns the rung currents in the
    order of ``rungs``, positive from rail A to rail B; their sum is
    ``current_a``.

    Raises:
        ValueError: For inconsistent lengths, a station or rung out of
            range, a non-positive current or a non-positive finite
            resistance, or a ladder whose entry and exit are not joined by
            any conductor.
    """
    stations = len(rail_a_ohm) + 1
    if len(rail_b_ohm) + 1 != stations:
        raise ValueError(f"rails differ in length: {len(rail_a_ohm)} vs {len(rail_b_ohm)} spans")
    if not 0 <= entry < stations or not 0 <= exit < stations:
        raise ValueError(f"entry {entry} / exit {exit} outside 0..{stations - 1}")
    if not math.isfinite(current_a) or current_a <= 0:
        raise ValueError(f"current_a must be finite and positive, got {current_a}")

    def conductance(resistance_ohm: float, what: str) -> float:
        if math.isnan(resistance_ohm) or resistance_ohm < 0:
            raise ValueError(f"{what} resistance must be positive or inf, got {resistance_ohm}")
        return 0.0 if math.isinf(resistance_ohm) else 1.0 / resistance_ohm

    size = 2 * stations
    admittance = [[0.0] * size for _ in range(size)]
    injected = [0.0] * size

    def link(node_a: int, node_b: int, g: float) -> None:
        if g <= 0.0:
            return
        admittance[node_a][node_a] += g
        admittance[node_b][node_b] += g
        admittance[node_a][node_b] -= g
        admittance[node_b][node_a] -= g

    for k, (resistance_a, resistance_b) in enumerate(zip(rail_a_ohm, rail_b_ohm, strict=True)):
        link(2 * k, 2 * k + 2, conductance(resistance_a, f"rail A span {k}"))
        link(2 * k + 1, 2 * k + 3, conductance(resistance_b, f"rail B span {k}"))
    for station, resistance_ohm in rungs:
        if not 0 <= station < stations:
            raise ValueError(f"rung station {station} outside 0..{stations - 1}")
        if resistance_ohm == 0.0:
            raise ValueError("rung resistance must be positive or inf, got 0")
        link(2 * station, 2 * station + 1, conductance(resistance_ohm, f"rung at {station}"))
    injected[2 * entry] += current_a
    injected[2 * exit + 1] -= current_a

    # A station where one rail has no copper and no barrel is an isolated
    # node (two rails of different extent): it carries nothing, so it leaves
    # the system -- unless the current itself is injected there.
    live = [n for n in range(size) if any(admittance[n])]
    if len(live) < size:
        if any(injected[n] for n in range(size) if n not in live):
            raise ValueError("the entry or exit station has no copper to carry the current")
        index = {n: i for i, n in enumerate(live)}
        admittance = [[admittance[n][m] for m in live] for n in live]
        injected = [injected[n] for n in live]
    else:
        index = {n: n for n in range(size)}

    # The admittance matrix is singular (potentials are defined up to a
    # constant): pin the exit node at 0 V in place of its KCL row, which the
    # remaining rows already imply because the injected currents sum to zero.
    reference = index[2 * exit + 1]
    admittance[reference] = [0.0] * len(live)
    admittance[reference][reference] = 1.0
    injected[reference] = 0.0
    solved = _solve_linear(admittance, injected)
    potentials = [solved[index[n]] if n in index else 0.0 for n in range(size)]
    return tuple(
        0.0
        if math.isinf(resistance_ohm)
        else (potentials[2 * station] - potentials[2 * station + 1]) / resistance_ohm
        for station, resistance_ohm in rungs
    )


def via_row_current_sharing(
    *,
    barrels: Sequence[tuple[int, float]],
    rail_a: Sequence[RailSpan],
    rail_b: Sequence[RailSpan],
    entry: int,
    exit: int,
    current_a: float,
    barrel_length_mm: float,
    plating_mm: float = VIA_PLATING_THICKNESS_MM,
    delta_t_c: float = 10.0,
) -> ViaRowSharing:
    """Solve a straight via row as a resistive ladder (Issue #10958).

    The row is laid out along one axis. Station ``k`` sits ``sum(span
    lengths up to k)`` mm from station ``0``; ``rail_a`` / ``rail_b`` are
    the constant-section stretches of the two joined layers' copper between
    consecutive stations and ``barrels`` the ``(station, drill_mm)`` of each
    plated barrel joining them. The path's current enters rail A at station
    ``entry`` and leaves rail B at station ``exit``.

    Each barrel's resistance is :func:`via_barrel_resistance_ohm` over
    ``barrel_length_mm`` (the plated span, normally the board thickness) at
    ``plating_mm``; each barrel's own limit is
    :func:`via_barrel_current_capacity` at ``delta_t_c``. The result lists
    every barrel in the order given, with its current, share of
    ``current_a``, limit and projected rise.

    Raises:
        ValueError: As :func:`resistive_ladder_currents`, or for a
            non-positive ``barrel_length_mm`` or ``delta_t_c``.
    """
    if barrel_length_mm <= 0:
        raise ValueError(f"barrel_length_mm must be positive, got {barrel_length_mm}")
    if delta_t_c <= 0:
        raise ValueError(f"delta_t_c must be positive, got {delta_t_c}")
    stations = [0.0]
    for span_a, span_b in zip(rail_a, rail_b, strict=True):
        if not math.isclose(span_a.length_mm, span_b.length_mm, abs_tol=1e-9):
            raise ValueError(
                "rail spans must describe the same stations: "
                f"{span_a.length_mm} vs {span_b.length_mm}"
            )
        if not span_a.length_mm > 0:
            raise ValueError(f"rail span length must be positive, got {span_a.length_mm}")
        stations.append(stations[-1] + span_a.length_mm)
    currents = resistive_ladder_currents(
        [span.resistance_ohm for span in rail_a],
        [span.resistance_ohm for span in rail_b],
        [
            (station, via_barrel_resistance_ohm(drill, barrel_length_mm, plating_mm))
            for station, drill in barrels
        ],
        entry=entry,
        exit=exit,
        current_a=current_a,
    )
    loads = []
    for (station, drill), current in zip(barrels, currents, strict=True):
        capacity = via_barrel_current_capacity(drill, delta_t_c, plating_mm)
        loads.append(
            BarrelLoad(
                station_mm=stations[station],
                drill_mm=drill,
                current_a=current,
                share=current / current_a,
                capacity_a=capacity,
                rise_c=via_barrel_temperature_rise(current, drill, plating_mm),
            )
        )
    return ViaRowSharing(barrels=tuple(loads), delta_t_c=delta_t_c)


def rms_current_for_duty_cycle(
    peak_a: float,
    duty_cycle: float,
    baseline_a: float = 0.0,
) -> float:
    """Thermally equivalent RMS current of a rectangular pulse train.

    The waveform modeled is: ``peak_a`` for ``duty_cycle`` of every period,
    ``baseline_a`` for the remainder. Joule heating is proportional to
    ``I**2``, so the steady current that heats the conductor identically is

        ``I_rms = sqrt(D * peak**2 + (1 - D) * baseline**2)``

    Feed the result into :func:`width_for_current` to get the *thermal*
    width a pulsed branch needs. Note what this deliberately is **not**: it
    is not the peak (which would oversize every switching branch by
    ``1/sqrt(D)``) and not the average (which would undersize it, because
    averaging current instead of power ignores the ``I**2``).

    Validity: the quasi-steady RMS substitution assumes the pulse period is
    short compared with the conductor's thermal time constant, so the
    copper sees the average power rather than each individual pulse. A
    pulse long enough to heat the trace on its own must be treated as
    continuous at its peak instead.

    Args:
        peak_a: Current during the pulse, in amps (must be > 0).
        duty_cycle: Fraction of each period spent at ``peak_a``, in
            ``(0, 1]``.
        baseline_a: Current between pulses, in amps (must be >= 0).
            Defaults to ``0.0`` (the branch is idle between pulses).

    Returns:
        The thermally equivalent RMS current, in amps. Always at least
        ``baseline_a`` and at most ``peak_a``.

    Raises:
        ValueError: If ``peak_a`` is non-positive, ``duty_cycle`` is
            outside ``(0, 1]``, or ``baseline_a`` is negative.
    """
    if peak_a <= 0:
        raise ValueError(f"peak_a must be positive, got {peak_a}")
    if not 0.0 < duty_cycle <= 1.0:
        raise ValueError(f"duty_cycle must be in (0, 1], got {duty_cycle}")
    if baseline_a < 0:
        raise ValueError(f"baseline_a must be non-negative, got {baseline_a}")

    mean_square = duty_cycle * peak_a**2 + (1.0 - duty_cycle) * baseline_a**2
    return float(math.sqrt(mean_square))


def adiabatic_fusing_current(
    width_mm: float,
    copper_weight_oz: float,
    duration_s: float,
    ambient_c: float = 25.0,
) -> float:
    """Onderdonk adiabatic fusing current for a copper trace, in amps.

    Answers "what peak current melts this trace in a pulse this long,
    assuming none of the heat escapes":

        ``I = A_cmil * sqrt(log10((T_m - T_a)/(234 + T_a) + 1) / (33 * t))``

    with ``A_cmil`` the conductor cross-section in circular mils, ``t`` the
    pulse duration in seconds, ``T_m = 1083 C`` (copper's melting point)
    and ``T_a`` the ambient temperature.

    Two properties matter for how a caller should use this:

    * It is a **destruction** limit, not a design limit. Copper that only
      just survives its fusing current has been driven to its melting
      point; any real design wants the *thermal* (RMS / IPC-2221) check to
      govern, with fusing as a hard backstop against an inrush or fault
      pulse.
    * It is **conservative by construction**: assuming zero heat loss
      understates how much current real copper survives, so a pass here is
      trustworthy and a failure is worth investigating rather than
      dismissing.

    Args:
        width_mm: Trace width in mm (must be > 0).
        copper_weight_oz: Copper foil weight in oz/ft**2 (must be > 0);
            sets the conductor thickness.
        duration_s: Pulse duration in seconds (must be > 0). The result
            scales as ``1/sqrt(duration_s)``, so a 4x shorter pulse
            survives 2x the current.
        ambient_c: Starting temperature of the copper in degrees C
            (default ``25.0``). Must be below copper's melting point.

    Returns:
        The fusing current in amps.

    Raises:
        ValueError: If ``width_mm``, ``copper_weight_oz``, or
            ``duration_s`` is non-positive, or if ``ambient_c`` is not
            below copper's melting point.
    """
    if width_mm <= 0:
        raise ValueError(f"width_mm must be positive, got {width_mm}")
    if copper_weight_oz <= 0:
        raise ValueError(f"copper_weight_oz must be positive, got {copper_weight_oz}")
    if duration_s <= 0:
        raise ValueError(f"duration_s must be positive, got {duration_s}")
    if ambient_c >= _COPPER_MELTING_C:
        raise ValueError(
            f"ambient_c must be below copper's melting point "
            f"({_COPPER_MELTING_C} C), got {ambient_c}"
        )
    if ambient_c <= -_COPPER_INVERSE_TEMP_COEFF_C:
        raise ValueError(
            f"ambient_c must be above {-_COPPER_INVERSE_TEMP_COEFF_C} C, got {ambient_c}"
        )

    width_mils = width_mm / _MM_PER_MIL
    thickness_mils = copper_weight_oz * _MILS_PER_OZ
    area_cmil = width_mils * thickness_mils * _CIRCULAR_MILS_PER_SQUARE_MIL

    temp_ratio = (_COPPER_MELTING_C - ambient_c) / (_COPPER_INVERSE_TEMP_COEFF_C + ambient_c)
    numerator = math.log10(temp_ratio + 1.0)
    return float(area_cmil * math.sqrt(numerator / (_ONDERDONK_TIME_CONSTANT * duration_s)))


def required_widths_for(
    pcb: PCB, current_a: float, design_rules: DesignRules | None = None
) -> dict[str, float]:
    """IPC-2221 width (mm) a declared current needs on each copper layer.

    Outer layers (``F.Cu`` / ``B.Cu``) use the external constant, inner layers
    the internal one, at the supplied design-rule weights or those of an explicit
    stackup (``Stackup.outer_inner_copper_oz``; 1 oz where none is declared).
    Issue #8368: a flat "internal, 1 oz" figure overstated the outer-layer
    width of a 2 oz board several times over, so every cut was refused.
    """
    if design_rules is not None:
        outer_oz, inner_oz = design_rules.outer_copper_oz, design_rules.inner_copper_oz
    else:
        from kicad_tools.physics.stackup import Stackup

        try:
            derived = Stackup.from_pcb(pcb).outer_inner_copper_oz()
        except Exception:  # noqa: BLE001 - a malformed stackup falls back to 1 oz
            derived = None
        outer, inner = derived or (None, None)
        outer_oz, inner_oz = outer or 1.0, inner or 1.0
    names = [layer.name for layer in pcb.copper_layers] or ["F.Cu", "B.Cu"]
    out: dict[str, float] = {}
    for name in names:
        external = name in ("F.Cu", "B.Cu")
        out[name] = width_for_current(
            current_a,
            outer_oz if external else inner_oz,
            layer="external" if external else "internal",
        )
    return out
