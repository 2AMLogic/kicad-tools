"""Branch-scoped current-path ampacity DRC rule (Issue #4980).

Companion to :class:`~kicad_tools.validate.rules.ampacity.AmpacityRule`,
which checks a **whole net** against a single ``target_ampacity``. This
rule instead checks each declared
:class:`~kicad_tools.router.current_paths.CurrentPathSpec` -- a physical
copper *branch* identified by stable ``RefDes.pad`` endpoints -- against
its own declared current, independent of what the rest of the net is
carrying. This is what makes a net with a 15 A trunk and a milliamp sense
tap checkable at all: the trunk's endpoints resolve to a wide-copper path
that must clear a 15 A IPC-2221 floor, and the sense tap's endpoints
resolve to a *different* (usually much shorter/narrower) copper path that
must clear only its own tiny declared current -- never the whole net's
uniform floor.

Every declared path produces exactly one of three outcomes, all visible in
the returned :class:`~kicad_tools.validate.violations.DRCResults` (never a
silent pass):

* **resolved + adequate width** -- no finding.
* **resolved + under-width** -- an ``error`` finding, identical in spirit
  to :class:`AmpacityRule`'s per-segment finding but scoped to the
  declared branch's own current.
* **unresolved** (endpoint moved/removed/off-net, or no continuous copper
  between the endpoints) -- an ``error`` finding. This is the "fails
  closed" behavior the issue requires: a broken endpoint mapping is a
  visible DRC error, not a silent skip.
* **ambiguous** (the endpoints connect, but the net's copper contains a
  loop reachable from them) -- an ``error`` finding: a parallel/alternate
  route means a single resolved path cannot be trusted to represent how
  current actually splits.

A branch that declares a **pulsed** current (``pulsed_a``, optionally with
``duty_cycle`` / ``pulse_duration_s``) is checked two further ways, because
a pulse can destroy copper by a mechanism the steady-state width check
cannot see:

* The IPC-2221 width check runs at the branch's *thermal design current*
  (:meth:`~kicad_tools.router.current_paths.CurrentPathSpec
  .thermal_design_current`) -- the waveform's RMS current when a duty cycle
  was declared, the peak treated as continuous when one was not. The
  violation message always names which, so a width requirement can never be
  mistaken for a different waveform assumption than the one applied.
* When ``pulse_duration_s`` is declared, each segment is additionally
  checked against its Onderdonk adiabatic fusing current: a peak at or
  above the copper's fusing limit is an ``error``, however comfortable the
  RMS check was. When ``pulse_duration_s`` is *not* declared, the fusing
  mode simply cannot be evaluated -- so it is reported as an explicit
  ``warning`` per path rather than passing silently.
* A pulsed branch with no declared duty cycle is sized at its peak. That is
  conservative rather than wrong, so it is an ``info`` finding (never
  failing the gate) -- but it is stated, so nobody reads a pessimistic
  width requirement as a duty-cycle-aware one.

In addition, any net that has at least one declared path but also carries
routed copper NOT covered by any resolved path is flagged with a
``warning``-severity "uncovered copper" finding per orphan segment -- the
issue's "unknown current paths must be visible rather than silently
waived" requirement. This is a warning, not an error: uncovered copper on
a net that also has declared paths is usually deliberate (an unmodeled
low-current branch the designer hasn't gotten around to declaring yet),
not necessarily a defect -- but it must never be silent.

A declared conservative branch check (Issue #10799) is the one way an
``ambiguous`` loop becomes a verdict. A low-current tap on a verified doubled
trunk may declare ``"branch_check": "conservative"``; the resolver then finds
the takeoff and lists every rail arm from the source to it and the unique spur
beyond it. Each of those is judged **alone** at the declaration's full
current -- an undersized arm or spur is an ``error`` naming which one it is --
and the trunk's summed cross-section is deliberately never consulted: the
proof divides no current among the arms and adds no widths. An ``info``
finding names the takeoff, so a path that resolved only this way is never
mistaken for a unique route. The force path over the same copper keeps its
own declaration's verdict, pulse rating included.

Similarly, a routed arc or a non-keepout same-net zone/pour is real
current-carrying copper :func:`~kicad_tools.router.current_paths
.resolve_current_path`'s graph never sees at all (Issue #5273). Either can
form a parallel return path around a declared branch, so any declared path
on such a net already resolves as ``"ambiguous"`` (an ``error``, via the
branch above). This rule additionally emits a ``warning`` per unmodeled
copper object found -- naming the specific arc/pour responsible, rather
than leaving the reader to infer it from the ambiguous-status error alone.

Finished trace-width screening (Issue #10803)
---------------------------------------------

The IPC-2221 check above runs on the *artwork* width. A fab etches to a
tolerance (JLCPCB publishes +/-20 % on track width), so a bar that passes
nominally can still arrive below its requirement. Every width judgement --
parallel group, single segment, cap joint and operating-case element -- is
therefore made twice: once at the artwork width and once at the
finished-width lower bound the active :class:`~kicad_tools.manufacturers
.base.TraceWidthTolerance` gives. The two misses are told apart:

* ``nominal < required`` is ``nominal_shortfall`` -- the artwork itself is
  too narrow, whatever the fab does.
* ``nominal >= required`` but ``derated < required`` is
  ``finished_width_shortfall`` -- the design only passes on paper.

Both are ``error`` findings (``DRCViolation.margin_status`` carries the
class; it never enters the waiver key). The tolerance is the path's
``trace_class`` entry in the sidecar's ``trace_width_tolerance`` section
when it names one, else the section's order-level ``default``, else the
manufacturer profile's own figure. A profile with no recorded tolerance
(``None``) screens nominal width only and says so with a ``warning`` per
path rather than borrowing another fab's number; a buttress wire's
cross-section credit is added un-derated, since only the PCB copper is
etched. Every path screened leaves a structured record on
:attr:`PathAmpacityRule.screenings` with the artwork width, the tolerance
and its provenance, the copper weight, the derated width and the required
width together -- passing paths included, so a pass is never silent.

Per-barrel current sharing along a via row (Issue #10958)
---------------------------------------------------------

A multi-via layer change is rated by the summed capacity of its barrels,
which presumes they share the current equally. Once that aggregate rating
is met, a straight row -- collinear barrels, and on each joined layer
exactly one place where the path's current enters or leaves its rail -- is
solved as a resistive ladder
(:func:`~kicad_tools.physics.ampacity.via_row_current_sharing`): every
barrel's resistance, the rail copper between stations at each layer's foil
weight, and a fully wired buttress wire as a parallel conductor over its
anchored stretch. A hottest barrel above its own limit is a finding with
the aggregate finding's severity rule, naming the barrel, its estimated
current and projected rise, and the rail and port geometry assumed. A row
outside that model gets an ``info`` note that sharing was not estimated; a
wire over a rail whose bonded stretch is undocumented gets a ``warning``
that the estimate is not supported. Either way the record lands in the
path's screening under ``via_rows``. An operating case judges the barrels
at the combined current the same way.

Pulse-fusing findings on the screening record (Issue #11204)
------------------------------------------------------------

The Onderdonk check judges every credit span of a pulsed path at the *whole*
declared peak, member of a parallel group or not: that is the copper left if
every other layer of the group is lost, and it is the figure the ``error``
reports. Those errors used to live only in :class:`DRCResults`, so a reader
of the screening record alone saw ``"pass"`` beside a fusing hold. The record
now carries a ``pulse_fusing`` entry per checked path whose ``findings`` name,
per failed span, the case that produced them: ``whole_pulse`` on a track
outside any group, ``conservative_single_remaining_layer`` on a member. A
member's share of the intact group is reported beside it as
``intact_division`` -- the parallel member screen's largest modelled DC
fraction applied to the peak -- and the path's ``status`` becomes
``pulse_fusing_failure``. The intact case never withdraws the error: the DC
split is not evidence of the split during the pulse, and when the member
screen is ``partial`` or ``indeterminate`` (or the net carries a wire) no
split is available at all, so the record names the missing evidence and the
conservative finding stands alone. An operating loop's record measures its
own waveform the same way: a fusing span the path's own pulse already
judged is listed with ``duplicate_of_path`` and adds no second error
(Issue #11329).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from itertools import chain
from typing import TYPE_CHECKING, NamedTuple, cast

from kicad_tools.physics.ampacity import (
    VIA_PLATING_THICKNESS_MM,
    RailSpan,
    ViaRowSharing,
    adiabatic_fusing_current,
    via_row_current_sharing,
    width_for_current,
)
from kicad_tools.physics.constants import copper_thickness_from_oz
from kicad_tools.physics.wire_gauge import bare_copper_diameter_mm

from ..parallel_thermal import ParallelEstimate, estimate_parallel_members
from ..violations import BranchVerdict, DRCResults, DRCViolation
from .base import DRCRule
from .reinforcement_incomplete import ANCHOR_ON_LEG_SLACK_MM, WiredLeg

# NOTE: ``kicad_tools.router.current_paths`` is intentionally NOT imported at
# module scope here. ``kicad_tools.router`` (via ``router/core.py`` and
# others) imports from ``kicad_tools.validate`` at import time, so a
# module-level ``validate -> router`` import would be a circular import --
# the exact same constraint that already keeps
# ``kicad_tools.router.rules.NetClassRouting`` behind a ``TYPE_CHECKING``
# guard in ``validate/ampacity_specs.py`` and ``validate/checker.py``. The
# runtime symbols are imported lazily inside :meth:`PathAmpacityRule.check`
# instead, mirroring ``DRCChecker.check_ampacity``'s
# ``from .ampacity_specs import derive_ampacity_specs`` lazy import.
if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Sequence

    from kicad_tools.manufacturers import BarrelPlatingSpec, DesignRules, TraceWidthTolerance
    from kicad_tools.router.current_paths import (
        BranchProof,
        CurrentPathAudit,
        CurrentPathSpec,
        ExternalConductor,
        LayerChange,
        LoopSection,
        MeasurementSpec,
        OperatingCase,
        OperatingLoop,
        ParallelGroup,
        PathEndpoint,
        PathResolution,
        ThermalDesignCurrent,
        TraceWidthToleranceOverrides,
        UnmodeledCopper,
        ViaRowGeometry,
        ViaRowRail,
        _CapJoint,
    )
    from kicad_tools.schema.pcb import PCB, Segment

    from .path_operating_cases import Cover, ElementResult

# Matches AmpacityRule / manufacturers/dru_generator.py's external/internal
# copper-layer split exactly, so all three producers of an IPC-2221 width
# floor agree for a given net/copper-weight/layer.
_EXTERNAL_LAYERS = ("F.Cu", "B.Cu")

#: ``DRCViolation.margin_status`` of a width finding whose artwork width is
#: itself below the IPC-2221 floor (Issue #10803).
MARGIN_NOMINAL_SHORTFALL = "nominal_shortfall"
#: ``DRCViolation.margin_status`` of a width finding whose artwork width
#: passes but whose finished-width lower bound does not (Issue #10803).
MARGIN_FINISHED_WIDTH_SHORTFALL = "finished_width_shortfall"

#: Where a path's effective finished-width tolerance came from, for the
#: structured screening record.
TOLERANCE_SOURCE_TRACE_CLASS = "trace_class"
TOLERANCE_SOURCE_ORDER_DEFAULT = "order_default"
TOLERANCE_SOURCE_MANUFACTURER = "manufacturer_profile"

#: Screening ``status`` of a path whose Onderdonk check failed a credit span
#: (Issue #11204). A ``pass`` on the width screen never hides it again.
PULSE_FUSING_FAILURE = "pulse_fusing_failure"

#: ``case`` of a pulse-fusing finding on a track outside every parallel group:
#: the declared peak undivided, the only current that section can carry.
CASE_WHOLE_PULSE = "whole_pulse"
#: ``case`` of a pulse-fusing finding on a parallel member judged, as the
#: ``error`` is, at the whole declared peak -- the copper left if every other
#: layer of its group were lost.
CASE_SINGLE_REMAINING_LAYER = "conservative_single_remaining_layer"
#: ``case`` of a pulse-fusing finding on a parallel member judged at its share
#: of the peak under the intact group, from the parallel member screen.
CASE_INTACT_DIVISION = "intact_division"

#: Barrel-transfer screening ``status`` tokens (Issue #11476).
BARREL_CAPACITY_SHORTFALL = "capacity_shortfall"
BARREL_HOTTEST_OVER_LIMIT = "hottest_barrel_over_limit"

#: Rank of every screening ``status`` token, worst last (Issue #11204). A
#: width shortfall outranks the barrel, member and pulse screens, which judge
#: copper the width screen already accepted; between those, barrel overloads
#: rank above the member and pulse screens.
_STATUS_RANK = {
    "pass": 0,
    PULSE_FUSING_FAILURE: 1,
    "parallel_member_over_target": 2,
    BARREL_HOTTEST_OVER_LIMIT: 3,
    BARREL_CAPACITY_SHORTFALL: 4,
    MARGIN_FINISHED_WIDTH_SHORTFALL: 5,
    MARGIN_NOMINAL_SHORTFALL: 6,
}

#: What an ``intact_division`` finding assumes, and what it does not (Issue
#: #11204). The member screen's split is a DC figure; nothing here models
#: how it moves as the members heat through the pulse, so it is reported
#: beside the conservative finding and never replaces it.
_PULSE_SPLIT_MODEL = (
    "Intact division applies each parallel member's largest modelled DC current fraction "
    "(equipotential plated terminals, equal copper resistivity at 20 °C) to the declared "
    "pulse peak. Pulse-duration heating of the shared split is not modelled: how each "
    "member's share moves as it heats through the pulse is not known here, so the "
    "conservative single-remaining-layer case remains the verdict."
)


#: ``wall_basis`` / ``wall_kind`` of a barrel screened at the model default
#: because neither the sidecar nor the manufacturer profile gives hole-wall
#: copper (Issue #11476).
BARREL_MODEL_DEFAULT = "model_default"
#: Where a barrel's wall copper came from, for the structured screening record.
BARREL_SOURCE_SIDECAR = "sidecar"
BARREL_SOURCE_MANUFACTURER = "manufacturer_profile"
#: ``wall_guarantee`` values (Issue #11476): a confirmed minimum, or unknown
#: (a published average or the 20 um model default).
WALL_GUARANTEE_CONFIRMED = "confirmed_minimum"
WALL_GUARANTEE_UNKNOWN = "unknown"


class _ResolvedBarrel(NamedTuple):
    """The hole-wall copper and finished-bore tolerance judging a plated barrel (Issue #11476).

    Resolved once per :meth:`PathAmpacityRule.check`: wall copper is the
    sidecar's ``barrel_plating``, else the manufacturer profile's, else the
    20 um model default; the lower bore tolerance is the sidecar's when it
    states one, else the profile's, else none. Every barrel capacity,
    resistance and temperature rise of the rule then runs at ``plating_mm``
    and at the nominal drill less ``bore_minus_mm``.
    """

    plating_mm: float
    wall_kind: str
    wall_basis: str
    wall_guarantee: str
    wall_source: str
    wall_provenance: dict[str, object] | None
    bore_minus_mm: float
    bore_provenance: dict[str, object] | None

    @classmethod
    def resolve(
        cls, sidecar: BarrelPlatingSpec | None, profile: BarrelPlatingSpec | None
    ) -> _ResolvedBarrel:
        """Resolve the sidecar override over the profile over the model default."""
        wall_spec = sidecar if sidecar is not None else profile
        bore_spec: BarrelPlatingSpec | None = None
        for candidate in (sidecar, profile):
            if candidate is not None and candidate.bore_minus_mm is not None:
                bore_spec = candidate
                break
        if wall_spec is not None:
            plating_mm = wall_spec.plating_mm
            wall_kind = wall_spec.wall_kind
            wall_basis = wall_spec.basis
            wall_guarantee = wall_spec.guarantee
            wall_source = (
                BARREL_SOURCE_SIDECAR if wall_spec is sidecar else BARREL_SOURCE_MANUFACTURER
            )
            wall_provenance: dict[str, object] | None = wall_spec.to_dict()
        else:
            plating_mm = VIA_PLATING_THICKNESS_MM
            wall_kind = wall_basis = wall_source = BARREL_MODEL_DEFAULT
            wall_guarantee = WALL_GUARANTEE_UNKNOWN
            wall_provenance = None
        return cls(
            plating_mm=plating_mm,
            wall_kind=wall_kind,
            wall_basis=wall_basis,
            wall_guarantee=wall_guarantee,
            wall_source=wall_source,
            wall_provenance=wall_provenance,
            bore_minus_mm=(float(bore_spec.bore_minus_mm or 0.0) if bore_spec is not None else 0.0),
            bore_provenance=bore_spec.to_dict() if bore_spec is not None else None,
        )

    @property
    def wall_um(self) -> float:
        """The assumed hole-wall copper in um."""
        return round(self.plating_mm * 1000.0, 9)

    def min_bore_mm(self, nominal_bore_mm: float) -> float:
        """The lower finished bore of a ``nominal_bore_mm`` hole (never negative)."""
        return max(0.0, nominal_bore_mm - self.bore_minus_mm)

    def wall_clause(self) -> str:
        """The assumed wall, its basis and guarantee, for findings."""
        if self.wall_kind == BARREL_MODEL_DEFAULT:
            kind = "model default, no fabricator or order hole-wall data"
        else:
            kind = f"{self.wall_kind} hole-wall copper, {self.wall_basis.replace('_', ' ')}"
        guarantee = (
            "confirmed minimum"
            if self.wall_guarantee == WALL_GUARANTEE_CONFIRMED
            else "minimum guarantee unknown"
        )
        return f"{self.wall_um:g}um wall ({kind}; {guarantee})"

    def bore_clause(self, nominal_bore_mm: float) -> str:
        """The nominal and minimum finished bore, for findings."""
        if self.bore_minus_mm <= 0.0:
            return f"{nominal_bore_mm:.3f}mm bore, no bore tolerance applied"
        return (
            f"{nominal_bore_mm:.3f}mm nominal bore, "
            f"{self.min_bore_mm(nominal_bore_mm):.3f}mm minimum finished bore"
        )

    def record_fields(self) -> dict[str, object]:
        """The wall and bore-tolerance fields every barrel record carries."""
        return {
            "bore_minus_mm": self.bore_minus_mm,
            "bore_provenance": self.bore_provenance,
            "wall_um": self.wall_um,
            "plating_mm": self.plating_mm,
            "wall_kind": self.wall_kind,
            "wall_basis": self.wall_basis,
            "wall_guarantee": self.wall_guarantee,
            "wall_source": self.wall_source,
            "wall_provenance": self.wall_provenance,
        }


class _ToleranceBinding(NamedTuple):
    """A path's effective finished-width tolerance, its floor fallback, and where each came from."""

    tolerance: TraceWidthTolerance | None
    fallback: TraceWidthTolerance | None
    source: str | None
    fallback_source: str | None = None

    def source_of(self, governing: TraceWidthTolerance | None) -> str | None:
        """Where ``governing`` came from, if it is one of this binding's tolerances."""
        if governing is self.tolerance:
            return self.source
        if governing is self.fallback:
            return self.fallback_source
        return None

    def bound(
        self, artwork_width_mm: float
    ) -> tuple[float, TraceWidthTolerance | None, str | None]:
        """This binding's finished-width lower bound of ``artwork_width_mm``, the tolerance that
        gave it and where that tolerance came from (Issue #10839).

        A floor entry superseded by its fallback yields the fallback and its
        own provenance, never the entry's.
        """
        if self.tolerance is None:
            return artwork_width_mm, None, None
        width, governing = self.tolerance.derated_width_bound(
            artwork_width_mm, fallback=self.fallback
        )
        return width, governing, self.source_of(governing)


class _WidthRow(NamedTuple):
    """One screened copper element: what was judged, at which width.

    ``kind`` is ``"group"`` (doubled copper, judged on capacity), ``"track"``
    or ``"joint"``. ``artwork_width_mm`` is the PCB copper as drawn (a
    group's layers summed); ``wire_credit_mm`` is a buttress wire's
    cross-section credit, which is never derated and is already included in
    ``derated_width_mm``, the finished-width lower bound of the whole
    element. ``required_width_mm`` is the IPC-2221 floor for the element's
    copper weight and layer class; ``capacity`` / ``derated_capacity`` are a
    group's summed ``width / required`` shares (``None`` for a track or
    joint). ``tolerance`` is the tolerance whose bound gave the copper's
    derated figure and ``tolerance_source`` where it came from (Issue
    #10839) -- for a group, that of the layer reduced the most;
    ``member_tolerances`` holds each layer's own, in ``members`` order.
    """

    kind: str
    layer: str
    artwork_width_mm: float
    derated_width_mm: float
    required_width_mm: float | None
    copper_weight_oz: float | None
    layer_class: str | None
    wire_credit_mm: float = 0.0
    capacity: float | None = None
    derated_capacity: float | None = None
    location: tuple[float, float] | None = None
    members: tuple[dict[str, object], ...] = ()
    tolerance: TraceWidthTolerance | None = None
    tolerance_source: str | None = None
    member_tolerances: tuple[TraceWidthTolerance | None, ...] = ()
    segment_uuid: str | None = None

    @property
    def effective_width_mm(self) -> float:
        """Artwork copper plus the un-derated wire credit."""
        return self.artwork_width_mm + self.wire_credit_mm

    @property
    def nominal_ok(self) -> bool:
        if self.kind == "group":
            return self.capacity is not None and self.capacity >= 1.0
        required = self.required_width_mm
        return required is not None and self.effective_width_mm >= required

    @property
    def derated_ok(self) -> bool:
        if self.kind == "group":
            return self.derated_capacity is not None and self.derated_capacity >= 1.0
        required = self.required_width_mm
        return required is not None and self.derated_width_mm >= required

    @property
    def status(self) -> str:
        if not self.nominal_ok:
            return MARGIN_NOMINAL_SHORTFALL
        if not self.derated_ok:
            return MARGIN_FINISHED_WIDTH_SHORTFALL
        return "pass"

    def to_dict(self) -> dict[str, object]:
        data: dict[str, object] = {
            "kind": self.kind,
            "layer": self.layer,
            "layer_class": self.layer_class,
            "copper_weight_oz": self.copper_weight_oz,
            "artwork_width_mm": self.artwork_width_mm,
            "wire_credit_mm": self.wire_credit_mm,
            "effective_width_mm": self.effective_width_mm,
            "derated_width_mm": self.derated_width_mm,
            "tolerance": self.tolerance.to_dict() if self.tolerance is not None else None,
            "tolerance_source": self.tolerance_source,
            "required_width_mm": self.required_width_mm,
            "status": self.status,
        }
        if self.segment_uuid:
            data["segment_uuid"] = self.segment_uuid
        if self.capacity is not None:
            data["capacity"] = self.capacity
        if self.derated_capacity is not None:
            data["derated_capacity"] = self.derated_capacity
        if self.location is not None:
            data["location"] = list(self.location)
        if self.members:
            data["members"] = [dict(m) for m in self.members]
        return data


@dataclass(frozen=True)
class SegmentMembership:
    """Which declared current paths and operating cases judge one authored track.

    Issue #11194: the net-level ``ampacity`` rule judges every track of a
    net at the net scalar on its own, so a reader of one report could not
    tell which branch-level verdicts concern the same copper. This record
    is what joins them; the net-level finding is annotated from it after
    both rules have run (:meth:`kicad_tools.validate.checker.DRCChecker
    .reconcile_ampacity`) and never waives anything.

    Attributes:
        segment_uuid: The track's UUID, the join key of the screening
            elements.
        net: The board net the paths were declared on.
        paths: Names of the resolved paths whose copper includes the track,
            in declaration order.
        cases: Names of the operating cases with an element on the track.
        parallel_groups: Names of the paths whose parallel group counts the
            track as a member -- judged on the group's summed section, not
            the track's own width.
        verdicts: One screening verdict per path that judged the track:
            its own track row, or the group row of a group it belongs to.
    """

    segment_uuid: str
    net: str
    paths: tuple[str, ...]
    cases: tuple[str, ...]
    parallel_groups: tuple[str, ...]
    verdicts: tuple[BranchVerdict, ...]


@dataclass
class _MembershipBuilder:
    """The growing :class:`SegmentMembership` of one track, while the check runs."""

    net: str
    paths: list[str] = field(default_factory=list)
    cases: list[str] = field(default_factory=list)
    parallel_groups: list[str] = field(default_factory=list)
    verdicts: list[BranchVerdict] = field(default_factory=list)


def _membership(
    memberships: dict[str, _MembershipBuilder], uuid: object, net_name: str
) -> _MembershipBuilder | None:
    """The growing membership record of track ``uuid``, or ``None`` without one."""
    if not uuid:
        return None
    record = memberships.get(str(uuid))
    if record is None:
        record = _MembershipBuilder(net=net_name)
        memberships[str(uuid)] = record
    return record


def _cover_tracks(cover: Cover) -> Iterator[Segment]:
    """The authored tracks one operating-case cover is about."""
    if cover.kind == "track":
        yield cast("Segment", cover.ref)
    elif cover.kind == "group":
        yield from cast("ParallelGroup", cover.ref).segments
    elif cover.kind == "joint":
        yield cast("_CapJoint", cover.ref).span


def _dist_to_polyline(points: Sequence[tuple[float, float]], p: tuple[float, float]) -> float:
    """Distance from ``p`` to the nearest point of a polyline."""
    best = math.inf
    for (x0, y0), (x1, y1) in zip(points, points[1:], strict=False):
        dx, dy = x1 - x0, y1 - y0
        seg2 = dx * dx + dy * dy
        u = (
            0.0
            if seg2 < 1e-18
            else max(0.0, min(1.0, ((p[0] - x0) * dx + (p[1] - y0) * dy) / seg2))
        )
        best = min(best, math.hypot(p[0] - (x0 + u * dx), p[1] - (y0 + u * dy)))
    return best


def _cumulative_arc(points: Sequence[tuple[float, float]]) -> list[float]:
    """Cumulative arc length at each vertex of a polyline.

    Same math as :func:`kicad_tools.pcb.reinforce._cumulative_arc`, kept
    local (like ``_dist_to_polyline`` above) so this module never imports
    the placer at module scope.
    """
    cum: list[float] = [0.0]
    for i in range(1, len(points)):
        (x0, y0), (x1, y1) = points[i - 1], points[i]
        cum.append(cum[-1] + math.hypot(x1 - x0, y1 - y0))
    return cum


def _arc_on_polyline(
    points: Sequence[tuple[float, float]], cum: Sequence[float], p: tuple[float, float]
) -> float:
    """Arc length of the polyline point nearest ``p`` (clamped to the ends)."""
    best_t, best_d = 0.0, float("inf")
    for i in range(len(points) - 1):
        (x0, y0), (x1, y1) = points[i], points[i + 1]
        dx, dy = x1 - x0, y1 - y0
        seg2 = dx * dx + dy * dy
        u = 0.0
        if seg2 > 1e-18:
            u = max(0.0, min(1.0, ((p[0] - x0) * dx + (p[1] - y0) * dy) / seg2))
        d = math.hypot(p[0] - (x0 + u * dx), p[1] - (y0 + u * dy))
        if d < best_d:
            best_d, best_t = d, cum[i] + u * math.sqrt(seg2)
    return best_t


def _segment_end(segment: Segment, index: int) -> tuple[float, float]:
    """One endpoint of a segment (``0`` = start, ``1`` = end)."""
    end = getattr(segment, "start" if index == 0 else "end", (0.0, 0.0))
    return (float(end[0]), float(end[1]))


def _segment_length(segment: Segment) -> float:
    return math.dist(_segment_end(segment, 0), _segment_end(segment, 1))


class _CreditSpan(NamedTuple):
    """One judgement stretch of a segment along its own length (Issue #9654).

    ``t0``/``t1`` are arc distances from the segment's start; ``leg`` is the
    wired leg whose wire is credited over the stretch (``None`` = bare
    copper) and ``credit_mm`` the extra width it adds there.
    """

    t0: float
    t1: float
    leg: WiredLeg | None
    credit_mm: float


class _WireBond(NamedTuple):
    """One stretch of a via row's rail a fully wired leg is soldered over (Issue #10958).

    ``lo``/``hi`` are stations along the row; ``area_mm2`` is the wire's
    bare copper cross-section and ``gauge`` its AWG.
    """

    layer: str
    lo: float
    hi: float
    area_mm2: float
    gauge: int


class _LoopStep(NamedTuple):
    """One section of an operating loop's chain as the loop check followed it (Issue #11176).

    ``entry`` and ``exit`` are the pads the loop current enters and leaves
    at, in the section's declared direction (a conductor's ``from`` /
    ``to``). ``resolution`` is set for a PCB section, ``conductor`` for an
    external one; a step the chain could not follow is not recorded.
    """

    chain: str
    position: int
    section: LoopSection
    resolution: PathResolution | None
    conductor: ExternalConductor | None
    entry: PathEndpoint
    exit: PathEndpoint

    @property
    def label(self) -> str:
        return self.section.label

    def describe(self) -> str:
        return f"{self.chain} section {self.position + 1} {self.label}"

    def route(self) -> str:
        return f"{self.entry.label()} -> {self.exit.label()}"


#: Relative agreement required between an operating loop's waveform and a
#: section's own path declaration, and between a division's branches and the
#: loop current they must account for (Issue #11176).
_LOOP_WAVEFORM_TOLERANCE = 0.01


class _PulseFailure(NamedTuple):
    """One credit span the Onderdonk check failed, kept for the screening record (Issue #11204).

    ``segment`` stays an object so the record can still look up which parallel
    group, if any, the span belongs to once the member screen has run.
    """

    segment: Segment
    layer: str
    location: tuple[float, float]
    finished_width_mm: float
    copper_weight_oz: float
    fusing_limit_a: float


def _row_port(rail: ViaRowRail, row: ViaRowGeometry) -> dict[str, object]:
    """A row port as a screening-record entry: layer, station and board position."""
    return {
        "layer": rail.layer,
        "station_mm": rail.port_mm,
        "location": list(row.at(rail.port_mm)),
    }


def _runs(
    breaks: Sequence[float], section: Callable[[float], object]
) -> list[tuple[float, float, object]]:
    """Merge consecutive stations between ``breaks`` that share one ``section``."""
    runs: list[tuple[float, float, object]] = []
    for lo, hi in zip(breaks, breaks[1:], strict=False):
        if hi - lo <= 1e-9:
            continue
        value = section((lo + hi) / 2.0)
        if runs and runs[-1][2] == value:
            runs[-1] = (runs[-1][0], hi, value)
        else:
            runs.append((lo, hi, value))
    return runs


def _rail_clause(
    spans: Sequence[tuple[float, float, float, float]], bonds: Sequence[_WireBond]
) -> str:
    """``2.400mm wide from 0mm to 5.4mm, no copper from 5.4mm to 6mm, + 16 AWG wire bonded from 0mm to 5.4mm``."""
    copper = _runs(
        [edge for lo, hi, _, _ in spans for edge in (lo, hi)],
        lambda at: next((w for lo, hi, w, _ in spans if lo - 1e-9 <= at <= hi + 1e-9), None),
    )
    parts = [
        f"{width:.3f}mm wide from {lo:g}mm to {hi:g}mm"
        if width
        else f"no copper from {lo:g}mm to {hi:g}mm"
        for lo, hi, width in copper
    ]
    if not parts:
        return "no copper along the row"
    wires = _runs(
        sorted({edge for bond in bonds for edge in (bond.lo, bond.hi)}),
        lambda at: next((b.gauge for b in bonds if b.lo - 1e-9 <= at <= b.hi + 1e-9), None),
    )
    parts.extend(
        f"+ {gauge} AWG wire bonded from {lo:g}mm to {hi:g}mm"
        for lo, hi, gauge in wires
        if gauge is not None
    )
    return ", ".join(parts)


class PathAmpacityRule(DRCRule):
    """DRC rule verifying declared per-branch current paths.

    Attributes:
        rule_id: ``"path_ampacity"``
        name: ``"Branch Current-Path Ampacity"``
        specs: Declared current-path intents to check.
    """

    rule_id = "path_ampacity"
    name = "Branch Current-Path Ampacity"
    description = (
        "Verify declared branch-specific current paths resolve, are unambiguous, "
        "and meet IPC-2221 width for their own declared current"
    )

    def __init__(
        self,
        specs: Sequence[CurrentPathSpec] | None = None,
        wired_legs: Sequence[WiredLeg] | None = None,
        cases: Sequence[OperatingCase] | None = None,
        *,
        loops: Sequence[OperatingLoop] | None = None,
        trace_width_tolerances: TraceWidthToleranceOverrides | None = None,
        manufacturer_id: str | None = None,
        apply_trace_width_tolerance: bool = True,
        measurements: Sequence[MeasurementSpec] | None = None,
        barrel_plating: BarrelPlatingSpec | None = None,
    ) -> None:
        """Initialize the rule.

        Args:
            specs: Declared current-path intents. ``None`` or empty means
                no path is checked (clean no-op) -- matching the
                sidecar-optional contract established by ``AmpacityRule``.
            wired_legs: Buttress-wire legs judged fully wired by
                :meth:`~kicad_tools.validate.rules.reinforcement_incomplete
                .ReinforcementIncompleteRule.fully_wired_legs` (Issue
                #9648). A stretch of a segment whose centreline lies on
                such a leg **between its two anchors** is credited the
                wire's copper cross-section as extra trace width in both
                the IPC-2221 and Onderdonk fusing checks; the unwired
                hole-to-pad stubs outside the anchors stay at bare copper
                width (Issue #9654). ``None``/empty keeps every judgement
                at bare copper width (the pre-#9648 behaviour).
            cases: Named operating cases (Issue #10361): sets of declared
                paths that are active **together**, with signed currents.
                Each case is judged on the combined current of the copper
                its paths share. ``None``/empty keeps every path judged
                independently, exactly as before.
            loops: Operating load loops (Issue #11176): one waveform and
                the forward and return chains it flows through, including
                named conductors off the board. Every PCB section is judged
                at the loop's waveform, the chains are followed for
                continuity, polarity and declared current, and an external
                conductor without a rating is reported as unqualified.
                ``None``/empty checks no loop.
            trace_width_tolerances: The sidecar's order-level and
                per-trace-class finished-width tolerances (Issue #10803).
                ``None`` leaves the manufacturer profile's figure as the
                only process-level tolerance.
            manufacturer_id: The manufacturer the profile ``design_rules``
                came from, or ``None`` for hand-built rules. A named
                manufacturer whose profile records no tolerance makes the
                rule warn, per path, that only nominal width was checked --
                a bare ``DesignRules(...)`` stays silent.
            apply_trace_width_tolerance: ``False`` keeps every judgement at
                nominal artwork width, with no tolerance warning -- for
                callers that size copper nominally themselves
                (``route-link``'s commit gate).
            measurements: Declared shunt measurements (Issue #11165): what
                a shunt and its sense amplifier are claimed to measure.
                Judged by :func:`~kicad_tools.router.current_paths
                .analyze_measurements` on which declared paths name the
                force pad, and reported as ``path_ampacity`` findings
                labelled by ``measurement_kind`` -- never as width
                findings. ``None``/empty adds nothing.
            barrel_plating: The sidecar's order-level plated-barrel wall
                copper and bore tolerance (Issue #11476). Its wall copper
                overrides the manufacturer profile's; its ``bore_minus_mm``
                overrides the profile's when it states one and otherwise
                inherits it. ``None`` leaves the profile's figure, or the
                20 um model default when the profile has none.
        """
        self.cases: list[OperatingCase] = list(cases) if cases else []
        self.loops: list[OperatingLoop] = list(loops) if loops else []
        self.specs: list[CurrentPathSpec] = list(specs) if specs else []
        self.wired_legs: list[WiredLeg] = list(wired_legs) if wired_legs else []
        self.trace_width_tolerances = trace_width_tolerances
        self.manufacturer_id = manufacturer_id
        self.apply_trace_width_tolerance = apply_trace_width_tolerance
        self.measurements: list[MeasurementSpec] = list(measurements) if measurements else []
        self.barrel_plating = barrel_plating
        # Issue #11476: resolved wall copper / bore tolerance; refreshed from
        # the design rules at the start of every :meth:`check`.
        self._barrel = _ResolvedBarrel.resolve(barrel_plating, None)
        # Issue #10803: one structured screening record per resolved path
        # (and per path of an operating-case element that fails), carrying
        # the artwork width, tolerance + provenance, copper weight, derated
        # width and required width together. Filled by :meth:`check`.
        self.screenings: list[dict[str, object]] = []
        # Issue #11194: which declared paths and operating cases judge each
        # authored track, keyed by segment UUID, so the net-level
        # ``ampacity`` findings on the same copper can be annotated. Filled
        # by :meth:`check`.
        self.segment_memberships: dict[str, SegmentMembership] = {}

    @staticmethod
    def _is_external_layer(layer: str) -> bool:
        return layer in _EXTERNAL_LAYERS

    def _required_width_mm(
        self,
        current_a: float,
        design_rules: DesignRules,
        *,
        external: bool,
    ) -> float:
        if external:
            return width_for_current(
                current_a,
                copper_weight_oz=design_rules.outer_copper_oz,
                layer="external",
            )
        return width_for_current(
            current_a,
            copper_weight_oz=design_rules.inner_copper_oz,
            layer="internal",
        )

    def check(self, pcb: PCB, design_rules: DesignRules) -> DRCResults:
        """Check declared current paths against the routed board.

        Args:
            pcb: The PCB to check.
            design_rules: Design rules from the manufacturer profile.

        Returns:
            DRCResults with an ``error`` per under-width segment on a
            resolved path (at nominal artwork width or at the finished-width
            lower bound, Issue #10803), an ``error`` per unresolved/ambiguous
            path, a ``warning`` per segment of a declared net not covered by
            any resolved path, and a ``warning`` per same-net unmodeled
            arc/pour object found on a declared net. Empty when no path is
            declared. A multi-via layer change that meets the aggregate
            barrel rating adds a finding for a barrel above its own limit,
            or a note that sharing was not estimated (Issue #10958).
            :attr:`screenings` holds one structured record per
            resolved path afterwards, and one per PCB section of every
            declared operating loop. :attr:`segment_memberships` holds one
            record per authored track any resolved path or operating case
            judges (Issue #11194). Declared shunt measurements (Issue
            #11165) add findings labelled by ``measurement_kind``: an
            ``error`` per ambiguity, missing evidence or unevaluable
            declaration, an ``info`` per passing ``total`` or
            exclusivity-justified ``branch`` claim, a ``warning`` for a
            ``total`` no declared path reaches. They change no width
            record.
        """
        results = DRCResults(rules_checked=1)
        self.screenings = []
        self.segment_memberships = {}
        self._barrel = _ResolvedBarrel.resolve(
            self.barrel_plating, getattr(design_rules, "barrel_plating", None)
        )
        if not self.specs and not self.cases and not self.loops and not self.measurements:
            return results

        from kicad_tools.router.current_paths import (
            STATUS_AMBIGUOUS,
            STATUS_UNRESOLVED,
            audit_current_paths,
        )

        # Thread the rules through so the packed tie-row grouping bound
        # follows the placer's own spacing rule (#8992) on this audit path.
        audit = audit_current_paths(pcb, self.specs, design_rules=design_rules)
        origin: tuple[float, float] = getattr(pcb, "board_origin", None) or (0.0, 0.0)
        memberships: dict[str, _MembershipBuilder] = {}

        # Buttress-wire credit (Issue #9648): a fully wired leg's wire
        # contributes its copper cross-section as extra trace width at the
        # layer's foil thickness -- the same summed-section reading doubled
        # copper already gets (#8790). A gauge this build cannot size is no
        # credit at all.
        wire_areas: list[tuple[WiredLeg, float]] = []
        for leg in self.wired_legs:
            try:
                diameter_mm = bare_copper_diameter_mm(leg.gauge)
            except ValueError:
                continue
            wire_areas.append((leg, math.pi * diameter_mm * diameter_mm / 4.0))

        # Issue #10803: each path's finished-width tolerance (and the
        # fallback its ``min_finished_width_mm`` uses), keyed by spec
        # identity so operating-case elements can screen shared copper at
        # the most conservative tolerance of the paths crossing it.
        tolerance_by_spec: dict[int, _ToleranceBinding] = {}

        for resolution in audit.resolutions:
            if resolution.status in (STATUS_UNRESOLVED, STATUS_AMBIGUOUS):
                results.add(self._unresolved_violation(resolution, origin))
                if resolution.series_layer_changes and not resolution.load_side_segments:
                    spec = resolution.spec
                    thermal = spec.thermal_design_current()
                    screening = self._new_screening(spec, thermal, None, None)
                    screening["status"] = resolution.status
                    self._screen_barrels(
                        resolution, thermal, screening, design_rules, wire_areas, results
                    )
                    self.screenings.append(screening)
                if not resolution.load_side_segments:
                    continue

            spec = resolution.spec
            for segment in resolution.off_path_loops:
                results.add(
                    DRCViolation(
                        rule_id=self.rule_id,
                        severity="warning",
                        message=f"Thin loop on {spec.net_name!r} attaches to current path {spec.name!r} through one junction",
                        location=self._segment_midpoint(segment),
                        layer=segment.layer,
                        items=(spec.name, spec.net_name),
                    )
                )
            thermal = spec.thermal_design_current()
            if thermal.assumption:
                results.add(self._assumption_notice(spec, thermal))
            if resolution.ok and spec.pulsed_a is not None and spec.pulse_duration_s is None:
                results.add(self._unchecked_fusing_violation(spec))

            binding = self._resolve_tolerance(spec, design_rules, results)
            tolerance_by_spec[id(spec)] = binding
            screening = self._new_screening(spec, thermal, binding.tolerance, binding.source)
            self.screenings.append(screening)

            barrel_transfers = self._screen_barrels(
                resolution, thermal, screening, design_rules, wire_areas, results
            )

            required_cache: dict[bool, float] = {}
            branch = resolution.branch_proof
            if branch is None:
                grouped_ids = {
                    id(seg) for group in resolution.parallel_groups for seg in group.segments
                }
            else:
                # A proved branch check (Issue #10799) judges every rail arm and
                # the spur on their own at the full declared current. The
                # groups' summed cross-section is exactly what it must not
                # lean on, so no segment is exempt as "judged by its group".
                grouped_ids = set()
                results.add(self._branch_proof_notice(spec, thermal, branch))
            roles = {id(segment): "load-side " for segment in resolution.load_side_segments}
            if branch is not None:
                for index, arm in enumerate(branch.arm_spans, start=1):
                    for arm_span in arm:
                        roles.setdefault(id(arm_span.segment), f"rail arm {index} ")
                for spur_span in branch.spur_spans:
                    roles.setdefault(id(spur_span.segment), "spur ")
            net_has_wired_leg = any(leg.net == spec.net_name for leg, _ in wire_areas)
            pulse_failures: list[_PulseFailure] = []
            # The parallel group each segment belongs to, so a fusing failure
            # can find its member's share once the member screen has run.
            group_index_by_id = {
                id(seg): index
                for index, group in enumerate(resolution.parallel_groups)
                for seg in group.segments
            }
            elements: list[_WidthRow] = []
            group_rows: list[tuple[ParallelGroup, _WidthRow]] = []
            # A proved branch check never consults a group's summed section.
            for group in resolution.parallel_groups if branch is None else ():
                violation, row = self._parallel_group_violation(
                    spec,
                    thermal,
                    group,
                    design_rules,
                    required_cache,
                    bindings=[binding],
                )
                elements.append(row)
                group_rows.append((group, row))
                if violation is not None:
                    results.add(violation)
            # The minimum at a cap-only joint is the common chord of the two
            # rounded ends. Check its local copper and wire credit at that point.
            width_segments = resolution.segments if resolution.ok else resolution.load_side_segments
            tracks = ((segment, None) for segment in width_segments)
            joints = ((joint.span, joint.pinch) for joint in resolution.cap_joints)
            for segment, pinch in chain(tracks, joints):
                layer = getattr(segment, "layer", "F.Cu")
                external = self._is_external_layer(layer)
                actual_width_mm = getattr(segment, "width", 0.0)

                required_width_mm = required_cache.get(external)
                if required_width_mm is None:
                    required_width_mm = self._required_width_mm(
                        thermal.current_a, design_rules, external=external
                    )
                    required_cache[external] = required_width_mm

                credit_spans = self._segment_credit_spans(
                    spec,
                    segment,
                    layer,
                    external=external,
                    design_rules=design_rules,
                    wire_areas=wire_areas,
                    pinch=pinch,
                )
                in_group = id(segment) in grouped_ids
                for span in credit_spans:
                    credit_leg = span.leg
                    credit_mm = span.credit_mm
                    effective_width_mm = actual_width_mm + credit_mm
                    location = self._span_midpoint(segment, span.t0, span.t1)
                    derated_copper_mm, governing, governing_source = self._screen_width(
                        actual_width_mm, [binding]
                    )
                    derated_width_mm = derated_copper_mm + credit_mm
                    row = _WidthRow(
                        kind="joint" if pinch is not None else "track",
                        segment_uuid=getattr(segment, "uuid", None) if pinch is None else None,
                        layer=layer,
                        artwork_width_mm=actual_width_mm,
                        derated_width_mm=derated_width_mm,
                        required_width_mm=required_width_mm,
                        copper_weight_oz=self._copper_weight_oz(design_rules, external=external),
                        layer_class="external" if external else "internal",
                        wire_credit_mm=credit_mm,
                        location=location,
                        tolerance=governing,
                        tolerance_source=governing_source,
                    )

                    # Doubled copper is judged on its summed cross-section
                    # above, not branch by branch (issue #8790).
                    if not in_group:
                        elements.append(row)
                        if not row.nominal_ok or not row.derated_ok:
                            results.add(
                                self._underwidth_violation(
                                    spec=spec,
                                    thermal=thermal,
                                    segment=segment,
                                    layer=layer,
                                    external=external,
                                    actual_width_mm=actual_width_mm,
                                    effective_width_mm=effective_width_mm,
                                    required_width_mm=required_width_mm,
                                    design_rules=design_rules,
                                    credit_leg=credit_leg,
                                    net_has_wired_leg=net_has_wired_leg,
                                    location=location,
                                    role=roles.get(id(segment), ""),
                                    margin_status=row.status,
                                    derated_width_mm=derated_width_mm,
                                    tolerance=governing,
                                )
                            )

                    if not resolution.ok:
                        continue
                    fusing = self._fusing_violation(
                        spec=spec,
                        segment=segment,
                        layer=layer,
                        external=external,
                        nominal_width_mm=effective_width_mm,
                        finished_width_mm=derated_width_mm,
                        design_rules=design_rules,
                        credit_leg=credit_leg,
                        location=location,
                    )
                    if fusing is not None:
                        results.add(fusing)
                        pulse_failures.append(
                            _PulseFailure(
                                segment,
                                layer,
                                location,
                                derated_width_mm,
                                self._copper_weight_oz(design_rules, external=external),
                                cast(float, fusing.required_value),
                            )
                        )
            self._finish_screening(screening, elements)
            if not resolution.ok:
                # Each element has its own width verdict. The rail split,
                # the complete path and any combined operating case are unproved.
                screening["evidence_scope"] = "declared_path_contribution"
                screening["status"] = resolution.status
                continue
            for transfer in barrel_transfers:
                status = str(transfer["status"])
                if status in (BARREL_CAPACITY_SHORTFALL, BARREL_HOTTEST_OVER_LIMIT):
                    self._fold_status(screening, status)
            estimates: list[ParallelEstimate] = []
            if resolution.parallel_groups:
                over_target, estimates = self._check_parallel_members(
                    pcb, resolution, binding, thermal, screening, results
                )
                if over_target:
                    self._fold_status(screening, "parallel_member_over_target")
            failed = self._record_pulse_fusing(
                screening, spec, pulse_failures, group_index_by_id, estimates
            )
            if failed:
                self._fold_status(screening, PULSE_FUSING_FAILURE)
            self._record_membership(
                memberships, resolution, thermal, elements, group_rows, pulse_failures
            )

        if self.cases:
            self._check_cases(
                pcb, design_rules, audit, wire_areas, results, tolerance_by_spec, memberships
            )
        if self.loops:
            self._check_loops(pcb, design_rules, audit, wire_areas, results, tolerance_by_spec)

        if self.measurements:
            self._check_measurements(pcb, results)

        for net_name, segments in audit.uncovered.items():
            for segment in segments:
                results.add(self._uncovered_violation(net_name, segment))

        for net_name, unmodeled_items in audit.unmodeled.items():
            for item in unmodeled_items:
                results.add(self._unmodeled_copper_violation(net_name, item))

        self.segment_memberships = {
            uuid: SegmentMembership(
                segment_uuid=uuid,
                net=record.net,
                paths=tuple(record.paths),
                cases=tuple(record.cases),
                parallel_groups=tuple(record.parallel_groups),
                verdicts=tuple(record.verdicts),
            )
            for uuid, record in memberships.items()
        }
        return results

    @classmethod
    def _record_membership(
        cls,
        memberships: dict[str, _MembershipBuilder],
        resolution: PathResolution,
        thermal: ThermalDesignCurrent,
        elements: Sequence[_WidthRow],
        group_rows: Sequence[tuple[ParallelGroup, _WidthRow]],
        pulse_failures: Sequence[_PulseFailure],
    ) -> None:
        """Note every authored track one resolved path judges, and how (Issue #11194).

        A track the path covers without its own screening row (a piece
        buried in a wider arm, an overlaid trace accounted for by the
        measured copper) is listed as covered with no verdict; a parallel
        group's summed-section row stands for each of its members.
        """
        spec = resolution.spec
        for segment in (*resolution.covered_segments, *resolution.buried_segments):
            record = _membership(memberships, getattr(segment, "uuid", None), spec.net_name)
            if record is not None and spec.name not in record.paths:
                record.paths.append(spec.name)
        failures_by_uuid: dict[str, list[_PulseFailure]] = {}
        for failure in pulse_failures:
            uuid = getattr(failure.segment, "uuid", None)
            if uuid:
                failures_by_uuid.setdefault(uuid, []).append(failure)
        for group, row in group_rows:
            verdict = cls._verdict(spec, thermal, row)
            for segment in group.segments:
                record = _membership(memberships, getattr(segment, "uuid", None), spec.net_name)
                if record is None:
                    continue
                if spec.name not in record.parallel_groups:
                    record.parallel_groups.append(spec.name)
                failures = failures_by_uuid.get(getattr(segment, "uuid", None) or "", [])
                if failures:
                    record.verdicts.extend(
                        cls._with_pulse(verdict, spec, failure, CASE_SINGLE_REMAINING_LAYER)
                        for failure in failures
                    )
                else:
                    record.verdicts.append(verdict)
        for row in elements:
            record = _membership(memberships, row.segment_uuid, spec.net_name)
            if record is None:
                continue
            verdict = cls._verdict(spec, thermal, row)
            # A wire can back only part of a track. Match the screened span.
            for failure in failures_by_uuid.get(row.segment_uuid or "", []):
                if failure.location == row.location:
                    verdict = cls._with_pulse(verdict, spec, failure, CASE_WHOLE_PULSE)
                    break
            record.verdicts.append(verdict)

    @staticmethod
    def _with_pulse(
        verdict: BranchVerdict, spec: CurrentPathSpec, failure: _PulseFailure, case: str
    ) -> BranchVerdict:
        return verdict._replace(
            status=max((verdict.status, PULSE_FUSING_FAILURE), key=_STATUS_RANK.__getitem__),
            width_status=verdict.status,
            pulse_case=case,
            pulse_layer=failure.layer,
            pulse_finished_width_mm=failure.finished_width_mm,
            pulse_a=spec.pulsed_a,
            duration_s=spec.pulse_duration_s,
            fusing_limit_a=failure.fusing_limit_a,
            pulse_location=failure.location,
        )

    @staticmethod
    def _verdict(
        spec: CurrentPathSpec, thermal: ThermalDesignCurrent, row: _WidthRow
    ) -> BranchVerdict:
        """One screening row as the branch-level verdict on a track (Issue #11194)."""
        return BranchVerdict(
            path=spec.name,
            source=spec.source.label(),
            sink=spec.sink.label(),
            current_a=thermal.current_a,
            basis=thermal.description,
            kind=row.kind,
            layer=row.layer,
            artwork_width_mm=row.artwork_width_mm,
            derated_width_mm=row.derated_width_mm,
            required_width_mm=row.required_width_mm,
            status=row.status,
        )

    # ------------------------------------------------------------------
    # Finished-width screening (Issue #10803)
    # ------------------------------------------------------------------

    def _check_parallel_members(
        self,
        pcb: PCB,
        resolution: PathResolution,
        binding: _ToleranceBinding,
        thermal: ThermalDesignCurrent,
        screening: dict[str, object],
        results: DRCResults,
    ) -> tuple[bool, list[ParallelEstimate]]:
        """Screen each parallel group; the estimates stay to hand for the pulse record (Issue #11204)."""
        from kicad_tools.manufacturers import canonical_manufacturer_id
        from kicad_tools.manufacturers.base import load_trace_width_tolerance

        spec = resolution.spec
        upper = binding.tolerance
        # DesignRules projects the catalog declaration onto its lower bound.
        # Recover the upper bound only when this is the same declaration.
        if (
            upper
            and upper.upper_bound is None
            and binding.source == TOLERANCE_SOURCE_MANUFACTURER
            and self.manufacturer_id
        ):
            catalog_id = canonical_manufacturer_id(self.manufacturer_id).replace("-", "_")
            catalog = load_trace_width_tolerance(catalog_id)
            if catalog is not None and catalog.lower_only() == upper:
                upper = catalog
        reports = []
        estimates = []
        over_target = False
        for group in resolution.parallel_groups:
            estimate = estimate_parallel_members(
                pcb,
                resolution,
                group,
                thermal.current_a,
                binding.tolerance,
                binding.fallback,
                upper,
                wired=any(leg.net == spec.net_name for leg in self.wired_legs),
                nominal_only=not self.apply_trace_width_tolerance,
            )
            reports.append(estimate.to_dict())
            estimates.append(estimate)
            if estimate.status == "over_target":
                over_target = True
                member = max(estimate.members, key=lambda m: m.hottest_case()[1].estimated_rise_c)
                scenario, point = member.hottest_case()
                section = member.sections[point.limiting_section_index]
                location = tuple(
                    (a + b) / 2 for a, b in zip(section.start, section.end, strict=True)
                )
                results.add(
                    DRCViolation(
                        rule_id=self.rule_id,
                        severity="error",
                        layer=member.layer,
                        items=(spec.name, spec.net_name, "parallel member thermal estimate"),
                        location=(location[0], location[1]),
                        actual_value=point.estimated_rise_c,
                        required_value=estimate.target_rise_c,
                        value_unit="°C",
                        nets=(spec.net_name,),
                        message=(
                            f"Current path {spec.name!r} on {member.layer} has an estimated "
                            f"IPC-2221 rise of {point.estimated_rise_c:.2f} °C against "
                            f"{estimate.target_rise_c:g} °C at {point.current_a:.3f} A "
                            f"({scenario.replace('_', ' ')}, {point.limiting_width_mm:.3f} mm "
                            "limiting section, equipotential terminals)."
                        ),
                    )
                )
            if estimate.limitation:
                # Mark a segment of the group whose current sharing is uncertain.
                first = group.branches[0][0]
                results.add(
                    DRCViolation(
                        rule_id=self.rule_id,
                        severity="info",
                        layer=first.layer,
                        location=self._segment_midpoint(first),
                        nets=(spec.net_name,),
                        items=(spec.name, spec.net_name, "parallel member thermal estimate"),
                        message=f"Current path {spec.name!r} parallel member screening. {estimate.limitation}",
                    )
                )
        screening["parallel_thermal"] = reports
        return over_target, estimates

    def _resolve_tolerance(
        self, spec: CurrentPathSpec, design_rules: DesignRules, results: DRCResults
    ) -> _ToleranceBinding:
        """The tolerance judging ``spec``, its floor fallback, and where each came from.

        Resolution order: the spec's ``trace_class`` entry in the sidecar
        (an undeclared class is an ``error``, and the chain continues so the
        path is still screened at the next-best data), else the sidecar's
        order-level ``default``, else the manufacturer profile's figure. A
        named manufacturer with no recorded tolerance warns, once per
        resolved path, that only nominal width was checked; a bare
        ``DesignRules`` stays silent. ``apply_trace_width_tolerance=False``
        short-circuits to nominal-only with no warning. The fallback a
        ``min_finished_width_mm`` entry defers to is the order default, else
        the profile, and ``fallback_source`` names which (Issue #10839).
        """
        none = _ToleranceBinding(None, None, None)
        if not self.apply_trace_width_tolerance:
            return none
        overrides = self.trace_width_tolerances
        process = design_rules.trace_width_tolerance
        process_source = TOLERANCE_SOURCE_MANUFACTURER if process is not None else None
        if spec.trace_class is not None:
            entry = overrides.trace_classes.get(spec.trace_class) if overrides is not None else None
            if entry is not None:
                default = overrides.default if overrides is not None else None
                fallback, fallback_source = (
                    (default, TOLERANCE_SOURCE_ORDER_DEFAULT)
                    if default is not None
                    else (process, process_source)
                )
                return _ToleranceBinding(
                    entry, fallback, TOLERANCE_SOURCE_TRACE_CLASS, fallback_source
                )
            results.add(self._unknown_trace_class_violation(spec))
        if overrides is not None and overrides.default is not None:
            return _ToleranceBinding(
                overrides.default, process, TOLERANCE_SOURCE_ORDER_DEFAULT, process_source
            )
        if process is None and self.manufacturer_id is not None:
            results.add(self._tolerance_unavailable_violation(spec))
        return _ToleranceBinding(process, None, process_source)

    @staticmethod
    def _screen_width(
        artwork_width_mm: float,
        bindings: Sequence[_ToleranceBinding],
    ) -> tuple[float, TraceWidthTolerance | None, str | None]:
        """The finished-width lower bound of ``artwork_width_mm``, the tolerance giving it and
        where that tolerance came from.

        With several bindings (an operating-case element shared by paths of
        different trace classes) the smallest bound governs, so shared copper
        is never screened more leniently than its strictest path. The
        tolerance returned is the one whose bound actually produced the
        figure -- a floor entry's fallback when the fallback governed, never
        the superseded entry (Issue #10839); ``None`` when no tolerance did.
        """
        best_width = artwork_width_mm
        best_tolerance: TraceWidthTolerance | None = None
        best_source: str | None = None
        judged = False
        for binding in bindings:
            if binding.tolerance is None:
                continue
            candidate, governing, source = binding.bound(artwork_width_mm)
            if not judged or candidate < best_width - 1e-12:
                best_width, best_tolerance, best_source = candidate, governing, source
                judged = True
        return best_width, best_tolerance, best_source

    @staticmethod
    def _new_screening(
        spec: CurrentPathSpec,
        thermal: ThermalDesignCurrent,
        tolerance: TraceWidthTolerance | None,
        tolerance_source: str | None,
    ) -> dict[str, object]:
        """A per-path screening record; ``elements`` is filled by the check."""
        return {
            "path": spec.name,
            "net": spec.net_name,
            "trace_class": spec.trace_class,
            "thermal_current_a": thermal.current_a,
            "tolerance": tolerance.to_dict() if tolerance is not None else None,
            "tolerance_source": tolerance_source,
            "status": "pass",
            "elements": [],
            # Issue #10958: one record per multi-barrel layer change judged
            # barrel by barrel (or noted as not estimated).
            "via_rows": [],
            # Issue #11476: one record per series layer change (a plated
            # pad or via barrel transfer), passing or failing, with the
            # nominal and minimum finished bore, assumed wall, basis and
            # guarantee behind its capacity.
            "barrel_transfers": [],
        }

    @staticmethod
    def _finish_screening(screening: dict[str, object], elements: list[_WidthRow]) -> str:
        """Store ``elements`` and fold their worst status into the record.

        The record is initialised from the path's binding before anything is
        measured; a ``min_finished_width_mm`` entry may then have been
        superseded by its fallback on every element, so the record's
        ``tolerance`` / ``tolerance_source`` become those of the element that
        decides its status (Issue #10839) -- the bound behind the width a
        reader of the record's ``status`` will look at. Elements of one path
        can be governed by different bounds, so each carries its own.
        """
        worst = max(elements, key=lambda row: _STATUS_RANK[row.status], default=None)
        status = worst.status if worst is not None else "pass"
        if worst is not None:
            screening["tolerance"] = (
                worst.tolerance.to_dict() if worst.tolerance is not None else None
            )
            screening["tolerance_source"] = worst.tolerance_source
        screening["elements"] = [row.to_dict() for row in elements]
        screening["status"] = status
        return status

    @staticmethod
    def _fold_status(screening: dict[str, object], token: str) -> None:
        """Keep the worse of a record's ``status`` and ``token`` (Issue #11204).

        The member screen and the pulse record fold into a record whose width
        status is already written; neither may soften it, and between them
        :data:`_STATUS_RANK` decides.
        """
        if _STATUS_RANK[token] > _STATUS_RANK[str(screening["status"])]:
            screening["status"] = token

    @staticmethod
    def _record_pulse_fusing(
        screening: dict[str, object],
        spec: CurrentPathSpec,
        failures: Sequence[_PulseFailure],
        group_index_by_id: dict[int, int],
        estimates: Sequence[ParallelEstimate],
    ) -> bool:
        """Write the path's ``pulse_fusing`` record; ``True`` when a span failed (Issue #11204).

        One finding per failed span names the case that produced it: the
        whole pulse on a track outside every parallel group, the conservative
        single-remaining-layer case on a member. A member whose group's
        estimate carries no limitation also gets an ``intact_division``
        finding at its largest modelled share of the peak. That finding is
        reported, never a verdict: the error stands and the path folds to
        :data:`PULSE_FUSING_FAILURE` either way, because the DC split is not
        evidence of the split during the pulse. Where the estimate names
        missing evidence (``partial``, ``indeterminate``, a wired net) no
        split is available: the member gets no intact finding and the record
        carries that limitation instead.
        """
        if spec.pulsed_a is None or spec.pulse_duration_s is None:
            return False
        peak, duration = spec.pulsed_a, spec.pulse_duration_s
        findings: list[dict[str, object]] = []
        limitations: list[str] = []
        for failure in failures:
            group_index = group_index_by_id.get(id(failure.segment))
            finding: dict[str, object] = {
                "case": CASE_WHOLE_PULSE if group_index is None else CASE_SINGLE_REMAINING_LAYER,
                "layer": failure.layer,
                "location": list(failure.location),
                "parallel_member": group_index is not None,
                "evaluated_a": peak,
                "current_fraction": 1.0,
                "fusing_limit_a": failure.fusing_limit_a,
                "finished_width_mm": failure.finished_width_mm,
                "copper_weight_oz": failure.copper_weight_oz,
                "pulse_duration_s": duration,
                "status": "fuse",
            }
            segment_uuid = getattr(failure.segment, "uuid", None)
            if segment_uuid:
                finding["segment_uuid"] = segment_uuid
            findings.append(finding)
            if group_index is None:
                continue
            estimate = estimates[group_index]
            member = next((m for m in estimate.members if m.layer == failure.layer), None)
            if member is None or estimate.limitation:
                limitations.append(
                    estimate.limitation
                    or f"The parallel member screen does not cover {failure.layer}."
                )
                continue
            share_case, share = member.largest_share_case()
            current_a = peak * share.current_fraction
            findings.append(
                {
                    **finding,
                    "case": CASE_INTACT_DIVISION,
                    "evaluated_a": current_a,
                    "current_fraction": share.current_fraction,
                    "share_case": share_case,
                    "status": "pass" if current_a < failure.fusing_limit_a else "fuse",
                }
            )
        screening["pulse_fusing"] = {
            "peak_a": peak,
            "duration_s": duration,
            "status": PULSE_FUSING_FAILURE if failures else "pass",
            "findings": findings,
            "intact_division_limitation": " ".join(dict.fromkeys(limitations)) or None,
            "model": _PULSE_SPLIT_MODEL,
        }
        return bool(failures)

    @staticmethod
    def _row_tolerances(
        element, tolerance_by_spec: dict[int, _ToleranceBinding]
    ) -> list[_ToleranceBinding]:
        """The bindings of every distinct path crossing an operating-case element."""
        bindings: list[_ToleranceBinding] = []
        seen: set[int] = set()
        for cover in element.covers:
            key = id(cover.spec)
            if key in seen:
                continue
            seen.add(key)
            bindings.append(tolerance_by_spec.get(key, _ToleranceBinding(None, None, None)))
        return bindings

    def _screen_group(
        self,
        group: ParallelGroup,
        current_a: float,
        design_rules: DesignRules,
        required_cache: dict[bool, float],
        bindings: Sequence[_ToleranceBinding],
        location: tuple[float, float],
    ) -> _WidthRow:
        """Screen a parallel group layer by layer, at nominal and finished width.

        Each layer in :meth:`ParallelGroup.layer_widths` is derated on its
        own against its own copper weight's requirement, and the group's
        capacity is the sum of the per-layer shares -- so a pinch on one
        layer still limits that layer (issues #8790, #9542) after derating.
        The row's scalar copper weight / requirement are ``None`` when the
        layers disagree; ``members`` then carries each layer's own, with the
        bound behind its derated figure. The row's ``tolerance`` is the one
        that reduces its layer the most.
        """
        members: list[dict[str, object]] = []
        member_tolerances: list[TraceWidthTolerance | None] = []
        artwork_total = derated_total = 0.0
        capacity = derated_capacity = 0.0
        requireds: set[float] = set()
        weights: set[float] = set()
        classes: set[str] = set()
        governing: TraceWidthTolerance | None = None
        governing_source: str | None = None
        governing_ratio = math.inf
        for layer, width in group.layer_widths().items():
            external = self._is_external_layer(layer)
            required = required_cache.get(external)
            if required is None:
                required = self._required_width_mm(current_a, design_rules, external=external)
                required_cache[external] = required
            derated, tolerance, source = self._screen_width(width, bindings)
            weight_oz = self._copper_weight_oz(design_rules, external=external)
            layer_class = "external" if external else "internal"
            members.append(
                {
                    "layer": layer,
                    "layer_class": layer_class,
                    "copper_weight_oz": weight_oz,
                    "artwork_width_mm": width,
                    "derated_width_mm": derated,
                    "tolerance": tolerance.to_dict() if tolerance is not None else None,
                    "tolerance_source": source,
                    "required_width_mm": required,
                }
            )
            member_tolerances.append(tolerance)
            artwork_total += width
            derated_total += derated
            capacity += width / required if required > 0 else math.inf
            derated_capacity += derated / required if required > 0 else math.inf
            requireds.add(required)
            weights.add(weight_oz)
            classes.add(layer_class)
            if tolerance is not None:
                ratio = derated / width if width > 0 else 0.0
                if governing is None or ratio < governing_ratio - 1e-12:
                    governing, governing_source, governing_ratio = tolerance, source, ratio
        row = _WidthRow(
            kind="group",
            layer="+".join(str(member["layer"]) for member in members),
            artwork_width_mm=artwork_total,
            derated_width_mm=derated_total,
            required_width_mm=next(iter(requireds)) if len(requireds) == 1 else None,
            copper_weight_oz=next(iter(weights)) if len(weights) == 1 else None,
            layer_class=next(iter(classes)) if len(classes) == 1 else None,
            capacity=capacity,
            derated_capacity=derated_capacity,
            location=location,
            members=tuple(members),
            tolerance=governing,
            tolerance_source=governing_source,
            member_tolerances=tuple(member_tolerances),
        )
        return row

    @staticmethod
    def _weight_clause(row: _WidthRow) -> str:
        """The element's copper weight and layer class, or ``mixed`` for a mixed group."""
        if row.required_width_mm is not None:
            weight = PathAmpacityRule._copper_weight_clause(row.copper_weight_oz, row.layer_class)
            return weight or "mixed copper weights"
        return "mixed copper weights"

    @staticmethod
    def _copper_weight_clause(copper_weight_oz: float | None, layer_class: str | None) -> str:
        if copper_weight_oz is None or layer_class is None:
            return ""
        return f"{copper_weight_oz:g}oz {layer_class}"

    @staticmethod
    def _requires_clause(row: _WidthRow) -> str:
        """The IPC-2221 floor: one figure, or per layer for a mixed-weight group."""
        if row.required_width_mm is not None:
            return f"requires {row.required_width_mm:.3f}mm (IPC-2221)"
        parts = "; ".join(
            f"{member['layer']} {member['required_width_mm']:.3f}mm "
            f"({member['copper_weight_oz']:g}oz {member['layer_class']})"
            for member in row.members
        )
        return f"requires per layer (IPC-2221): {parts}"

    @staticmethod
    def _group_widths_clause(row: _WidthRow) -> str:
        """A group's per-layer and summed widths, at artwork and at the finished bound."""
        artwork = " + ".join(
            f"{member['layer']} {member['artwork_width_mm']:.3f}mm" for member in row.members
        )
        derated = " + ".join(
            f"{member['layer']} {member['derated_width_mm']:.3f}mm" for member in row.members
        )
        return (
            f"artwork {artwork} = {row.artwork_width_mm:.3f}mm, "
            f"derated to {derated} = {row.derated_width_mm:.3f}mm"
        )

    @staticmethod
    def _group_tolerance_clause(row: _WidthRow) -> str:
        """The tolerance(s) behind a group's derated figures, for findings.

        One clause when every layer's figure came from the same tolerance. A
        layer's figure can come from another bound than its neighbour's -- a
        class floor governs one layer and its fallback the next -- and then
        each tolerance is named with the layer it derated (Issue #10839).
        """
        if row.tolerance is None:
            return "the active tolerance"
        if len({id(tolerance) for tolerance in row.member_tolerances}) <= 1:
            return row.tolerance.describe()
        return ", ".join(
            f"{tolerance.describe()} on {member['layer']}"
            for member, tolerance in zip(row.members, row.member_tolerances, strict=True)
            if tolerance is not None
        )

    def _unknown_trace_class_violation(self, spec: CurrentPathSpec) -> DRCViolation:
        """A path names a trace class the sidecar declares no tolerance for."""
        return DRCViolation(
            rule_id=self.rule_id,
            severity="error",
            message=(
                f"Current path {spec.name!r} on net {spec.net_name!r} names trace class "
                f"{spec.trace_class!r}, but the current-paths sidecar declares no "
                f"'trace_width_tolerance.trace_classes' entry for it; its finished-width "
                f"tolerance is unknown and it was screened at the next available data"
            ),
            location=None,
            layer="",
            actual_value=None,
            required_value=None,
            items=(spec.name, spec.net_name),
        )

    def _screen_barrels(
        self,
        resolution: PathResolution,
        thermal: ThermalDesignCurrent,
        screening: dict[str, object],
        design_rules: DesignRules,
        wire_areas: Sequence[tuple[WiredLeg, float]],
        results: DRCResults,
    ) -> list[dict[str, object]]:
        """Screen each series transfer once at this declaration's design current."""
        spec = resolution.spec
        # A stitching via inside doubled copper carries no series current
        # (issue #8916); every other layer change is judged as before.
        # A multi-barrel change that meets the aggregate rating is then
        # judged barrel by barrel (Issue #10958): the sum presumes equal
        # sharing, which resistive rails do not deliver.
        barrel_transfers = cast(list[dict[str, object]], screening["barrel_transfers"])
        for change in resolution.series_layer_changes:
            capacity_a = self._change_capacity_a(change)
            transfer_status = "pass"
            row_record: dict[str, object] | None = None
            if capacity_a < thermal.current_a:
                transfer_status = BARREL_CAPACITY_SHORTFALL
                results.add(self._layer_change_violation(spec, thermal, change, capacity_a))
            elif change.count > 1:
                finding, record = self._judge_row_sharing(
                    spec, thermal, change, capacity_a, design_rules, wire_areas
                )
                if finding is not None:
                    results.add(finding)
                cast(list[dict[str, object]], screening["via_rows"]).append(record)
                row_record = record
                transfer_status = str(record.get("status", "pass"))
            transfer = self._barrel_transfer_record(
                change, capacity_a, thermal.current_a, transfer_status, row_record
            )
            if not resolution.ok:
                transfer["evidence_scope"] = "declared_path_contribution"
            barrel_transfers.append(transfer)
        if (
            self.manufacturer_id is not None
            and resolution.series_layer_changes
            and self._barrel.wall_guarantee == WALL_GUARANTEE_UNKNOWN
        ):
            results.add(self._wall_guarantee_unknown_violation(spec, resolution))

        return barrel_transfers

    def _change_capacity_a(self, change: LayerChange) -> float:
        """Aggregate barrel capacity of ``change`` at the resolved wall and minimum bore."""
        return change.current_capacity_a(
            plating_mm=self._barrel.plating_mm, bore_minus_mm=self._barrel.bore_minus_mm
        )

    def _barrel_transfer_record(
        self,
        change: LayerChange,
        capacity_a: float,
        current_a: float,
        status: str,
        row_record: dict[str, object] | None,
    ) -> dict[str, object]:
        """The structured record of one series layer change (Issue #11476)."""
        barrel = self._barrel
        vias = (*change.vias, *change.tie_vias)
        record: dict[str, object] = {
            "carrier": "plated_pad" if change.plated_pad else "vias",
            "plated_pad": change.plated_pad,
            "via_count": change.count,
            "from_layer": change.from_layer,
            "to_layer": change.to_layer,
            "nominal_bore_mm": change.drill,
            "min_finished_bore_mm": barrel.min_bore_mm(change.drill),
            **barrel.record_fields(),
            "capacity_a": capacity_a,
            "current_a": current_a,
            "headroom_a": capacity_a - current_a,
            "status": status,
            "location": list(change.position),
            "barrels": [
                {
                    "nominal_bore_mm": via[1],
                    "min_finished_bore_mm": barrel.min_bore_mm(via[1]),
                }
                for via in vias
            ],
        }
        if row_record is not None and "reason" in row_record:
            record["reason"] = row_record["reason"]
        return record

    def _wall_guarantee_unknown_violation(
        self, spec: CurrentPathSpec, resolution: PathResolution
    ) -> DRCViolation:
        """A named fab whose barrel wall copper is an average or model default (Issue #11476)."""
        barrel = self._barrel
        change = resolution.series_layer_changes[0]
        provenance = ""
        if barrel.wall_provenance is not None:
            provenance = (
                f" ({barrel.wall_provenance['source']}, retrieved "
                f"{barrel.wall_provenance['retrieved']})"
            )
        return DRCViolation(
            rule_id=self.rule_id,
            severity="warning",
            message=(
                f"Current path {spec.name!r} on net {spec.net_name!r}: the minimum hole-wall "
                f"copper of its plated-barrel layer change(s) is not guaranteed for "
                f"manufacturer {self.manufacturer_id!r}; screened at an assumed "
                f"{barrel.wall_clause()}{provenance} and "
                f"{barrel.bore_clause(change.drill)}, so a pass here does not establish the "
                f"local wall. Confirm a minimum hole-wall thickness with the fabricator and "
                f"record it as 'barrel_plating.min_wall_um' in the current-paths sidecar"
            ),
            location=change.position,
            layer=change.from_layer,
            actual_value=None,
            required_value=None,
            items=(spec.name, spec.net_name),
        )

    def _tolerance_unavailable_violation(self, spec: CurrentPathSpec) -> DRCViolation:
        """A named fab whose profile records no finished-width tolerance."""
        return DRCViolation(
            rule_id=self.rule_id,
            severity="warning",
            message=(
                f"Current path {spec.name!r} on net {spec.net_name!r}: finished-width "
                f"tolerance data is unsupported/unavailable for manufacturer "
                f"{self.manufacturer_id!r} (no profile 'trace_width_tolerance' and no sidecar "
                f"'trace_width_tolerance'); nominal artwork width checked only, so a pass "
                f"here does not establish the finished width"
            ),
            location=None,
            layer="",
            actual_value=None,
            required_value=None,
            items=(spec.name, spec.net_name),
        )

    # ------------------------------------------------------------------
    # Operating cases (Issue #10361)
    # ------------------------------------------------------------------

    def _case_issue(self, case: OperatingCase, message: str, *items: str) -> DRCViolation:
        """A declaration problem in a case: always visible, never a clean pass."""
        return DRCViolation(
            rule_id=self.rule_id,
            severity="error",
            message=f"Operating case {case.name!r} cannot be evaluated: {message}",
            location=None,
            layer="",
            actual_value=None,
            required_value=None,
            items=(case.name, *items),
        )

    def _coverage(
        self, pcb: PCB, audit: CurrentPathAudit
    ) -> tuple[
        dict[str, list[PathResolution]],
        dict[str, list[Cover]],
        dict[tuple, list[tuple[float, float, float]]],
    ]:
        """Resolved paths by name, each one's covers, and what judged each element.

        Shared by :meth:`_check_cases` and :meth:`_check_loops`: the
        per-path current an element was already judged at is what keeps a
        case or a loop from re-reporting copper that already failed, or
        passed, at an equal or higher current.
        """
        from .path_operating_cases import build_covers

        by_name: dict[str, list[PathResolution]] = {}
        for resolution in audit.resolutions:
            by_name.setdefault(resolution.spec.name, []).append(resolution)

        authored_ids = frozenset(id(seg) for seg in pcb.segments)
        covers_by_path: dict[str, list[Cover]] = {}
        independent: dict[tuple, list[tuple[float, float, float]]] = {}
        for resolution in audit.resolutions:
            covers = build_covers(resolution, authored_ids)
            covers_by_path.setdefault(resolution.spec.name, covers)
            current = resolution.spec.thermal_design_current().current_a
            for cover in covers:
                independent.setdefault(cover.key, []).append((cover.lo, cover.hi, current))
        return by_name, covers_by_path, independent

    def _check_cases(
        self,
        pcb: PCB,
        design_rules: DesignRules,
        audit: CurrentPathAudit,
        wire_areas: Sequence[tuple[WiredLeg, float]],
        results: DRCResults,
        tolerance_by_spec: dict[int, _ToleranceBinding],
        memberships: dict[str, _MembershipBuilder] | None = None,
    ) -> None:
        """Judge each operating case on the combined current of shared copper.

        A case is evaluated only when every reference in it is sound (known,
        unambiguous, listed once, non-zero and resolved): a partial total is
        never offered as a verdict. Copper whose combined current does not
        exceed what the independent per-path checks already judged it at is
        not re-reported. Shared copper is screened at the finished-width
        lower bound too (Issue #10803), at the strictest tolerance of the
        paths crossing it. Every track a case has an element on is noted in
        ``memberships`` (Issue #11194), passing ones included: its current
        there is the case's, which no single declaration states.
        """
        from .path_operating_cases import Member, evaluate_case

        by_name, covers_by_path, independent = self._coverage(pcb, audit)

        for case in self.cases:
            members: list[Member] = []
            sound = True
            seen: set[str] = set()
            if not case.contributions:
                results.add(self._case_issue(case, "it lists no active path"))
                continue
            for contribution in case.contributions:
                name = contribution.path
                if name in seen:
                    results.add(
                        self._case_issue(case, f"path {name!r} is listed more than once", name)
                    )
                    sound = False
                    continue
                seen.add(name)
                matches = by_name.get(name, [])
                if not matches:
                    results.add(self._case_issue(case, f"unknown path {name!r}", name))
                    sound = False
                elif len(matches) > 1:
                    results.add(
                        self._case_issue(
                            case,
                            f"path name {name!r} is ambiguous ({len(matches)} declarations share it)",
                            name,
                        )
                    )
                    sound = False
                elif not math.isfinite(contribution.current_a) or contribution.current_a == 0:
                    results.add(
                        self._case_issue(
                            case,
                            f"path {name!r} has a zero or non-finite current; omit a path that is inactive",
                            name,
                        )
                    )
                    sound = False
                elif not matches[0].ok:
                    results.add(
                        self._case_issue(
                            case,
                            f"path {name!r} is {matches[0].status}, so the combined current "
                            "on the copper it shares is not established",
                            name,
                        )
                    )
                    sound = False
                else:
                    members.append(Member(matches[0].spec, contribution.current_a))
            if not sound:
                continue

            currents = {m.spec.name: m.current_a for m in members}
            reported_pulses: set[tuple] = set()
            for element in evaluate_case(members, covers_by_path, independent, case.pulse_overlap):
                if memberships is not None:
                    for cover in element.covers:
                        for segment in _cover_tracks(cover):
                            record = _membership(
                                memberships,
                                getattr(segment, "uuid", None),
                                cover.spec.net_name,
                            )
                            if record is not None and case.name not in record.cases:
                                record.cases.append(case.name)
                self._judge_case_element(
                    case,
                    element,
                    currents,
                    design_rules,
                    wire_areas,
                    results,
                    reported_pulses,
                    tolerance_by_spec,
                )

    @staticmethod
    def _contributors(element, currents: dict[str, float]) -> str:
        return ", ".join(f"{name} {currents[name]:+.4g}A" for name in element.paths)

    def _element_location(self, element) -> tuple[tuple[float, float] | None, str]:
        ref = element.cover.ref
        kind = element.cover.kind
        if kind == "track":
            return self._span_midpoint(ref, element.x0, element.x1), ref.layer
        if kind == "joint":
            return ref.pinch, ref.span.layer
        if kind == "transfer":
            return ref.position, ref.from_layer
        first = ref.branches[0][0]
        return self._segment_midpoint(first), first.layer

    def _judge_case_element(
        self,
        case: OperatingCase,
        element,
        currents: dict[str, float],
        design_rules: DesignRules,
        wire_areas: Sequence[tuple[WiredLeg, float]],
        results: DRCResults,
        reported_pulses: set[tuple],
        tolerance_by_spec: dict[int, _ToleranceBinding] | None = None,
    ) -> None:
        spec = element.covers[0].spec
        if element.hi.undetermined:
            token = (element.paths, element.hi.undetermined, element.hi.missing)
            if token not in reported_pulses:
                reported_pulses.add(token)
                location, layer = self._element_location(element)
                quantities = " and ".join(element.hi.undetermined)
                results.add(
                    DRCViolation(
                        rule_id=self.rule_id,
                        severity="warning",
                        message=(
                            f"Operating case {case.name!r}: combined {quantities} current on "
                            f"copper shared by {', '.join(element.paths)} is NOT determined by "
                            f"the supplied data; missing {element.hi.missing}. Only the steady "
                            f"sum of {element.hi.current_a:.4g}A was checked there"
                        ),
                        location=location,
                        layer=layer,
                        actual_value=None,
                        required_value=None,
                        items=(case.name, *element.paths, spec.net_name),
                    )
                )

        self._check_case_fusing(
            case,
            element,
            currents,
            design_rules,
            wire_areas,
            results,
            reported_pulses,
            tolerance_by_spec or {},
        )

        eps = 1e-9
        hi_a, lo_a = element.hi.current_a, element.lo.current_a
        if hi_a <= element.independent_a + eps:
            return
        bindings = self._row_tolerances(element, tolerance_by_spec or {})
        fail_hi = self._case_failures(element, hi_a, design_rules, wire_areas, bindings)
        if not fail_hi:
            return
        fail_keys: set[tuple] = set()
        if not element.exact_current:
            fail_lo = (
                self._case_failures(element, lo_a, design_rules, wire_areas, bindings)
                if lo_a > element.independent_a + eps
                else []
            )
            fail_keys = {f["key"] for f in fail_lo}
        for failure in fail_hi:
            sure = element.exact_current or failure["key"] in fail_keys
            violation = self._case_violation(
                case, element, failure, currents, sure=sure, lo_a=lo_a, hi_a=hi_a
            )
            results.add(violation)
            if "row" in failure:
                self._record_case_screening(case, element, failure["row"], hi_a, sure=sure)
            elif "transfer" in failure:
                self._record_case_transfer_screening(
                    case,
                    element,
                    failure["transfer"],
                    hi_a,
                    tolerance_by_spec or {},
                    sure=sure,
                    row_record=failure.get("row_record"),
                    severity=violation.severity,
                )

    def _check_case_fusing(
        self,
        case: OperatingCase,
        element: ElementResult,
        currents: dict[str, float],
        design_rules: DesignRules,
        wire_areas: Sequence[tuple[WiredLeg, float]],
        results: DRCResults,
        reported: set[tuple],
        tolerances: dict[int, _ToleranceBinding],
    ) -> None:
        """Check the combined pulse even when its RMS adds no width requirement."""
        from .path_operating_cases import shared_pulse_exposure

        exposure, missing = shared_pulse_exposure(element, currents, case.pulse_overlap)
        if missing:
            token = ("fusing", element.paths, missing)
            if token not in reported:
                reported.add(token)
                location, layer = self._element_location(element)
                results.add(
                    DRCViolation(
                        rule_id=self.rule_id,
                        severity="warning",
                        message=f"Operating case {case.name!r}: shared pulse fusing was not checked "
                        f"for {', '.join(element.paths)}; need {missing}",
                        location=location,
                        layer=layer,
                        items=(case.name, *element.paths),
                    )
                )
            return
        if exposure is None:
            return

        peak, duration = exposure
        bindings = self._row_tolerances(element, tolerances)
        for segment, t0, t1, effective, weight, limit, already_judged in self._fusing_exposures(
            element, peak, duration, design_rules, wire_areas, bindings, tolerances
        ):
            if already_judged:
                continue
            results.add(
                DRCViolation(
                    rule_id=self.rule_id,
                    severity="error",
                    message=f"Operating case {case.name!r} ({', '.join(element.paths)}): "
                    f"the combined {peak:.4g}A pulse for {duration:.4g}s reaches the "
                    f"{limit:.4g}A adiabatic fusing limit on {segment.layer} "
                    f"({effective:.3f}mm effective finished width, {weight:g}oz copper)",
                    location=self._span_midpoint(segment, t0, t1),
                    layer=segment.layer,
                    actual_value=peak,
                    required_value=limit,
                    items=(case.name, *element.paths, element.cover.spec.net_name),
                )
            )

    def _fusing_exposures(
        self,
        element,
        peak: float,
        duration: float,
        design_rules: DesignRules,
        wire_areas: Sequence[tuple[WiredLeg, float]],
        bindings: Sequence[_ToleranceBinding],
        tolerances: dict[int, _ToleranceBinding],
    ) -> Iterator[tuple[Segment, float, float, float, float, float, bool]]:
        """Where a pulse of ``peak`` A for ``duration`` s fuses ``element``'s copper.

        Yields ``(segment, t0, t1, effective_mm, copper_oz, limit_a, already_judged)``
        for each credit span whose Onderdonk limit the pulse reaches, at
        minimum finished copper width with reinforcement only along the
        bonded length. ``already_judged`` marks a span the independent
        per-path checks already judged at an equal or more stressful pulse,
        with as strict a width bound: the path's own finding covers it, so
        the caller records the span's failure but does not report it again.
        """
        for segment, span, t0, t1 in self._case_credit_spans(element, design_rules, wire_areas):
            external = self._is_external_layer(segment.layer)
            weight = self._copper_weight_oz(design_rules, external=external)
            finished, _, _ = self._screen_width(segment.width, bindings)
            effective = finished + span.credit_mm
            limit = (
                adiabatic_fusing_current(effective, copper_weight_oz=weight, duration_s=duration)
                if effective > 0
                else 0.0
            )
            if peak <= 0 or peak < limit:
                continue
            already_judged = any(
                c.spec.pulsed_a is not None
                and c.spec.pulse_duration_s is not None
                and c.spec.pulsed_a**2 * c.spec.pulse_duration_s >= peak**2 * duration
                and self._screen_width(segment.width, [tolerances[id(c.spec)]])[0] <= finished
                for c in element.covers
                if id(c.spec) in tolerances
            )
            yield segment, t0, t1, effective, weight, limit, already_judged

    def _case_credit_spans(
        self,
        element: ElementResult,
        design_rules: DesignRules,
        wire_areas: Sequence[tuple[WiredLeg, float]],
    ) -> Iterator[tuple[Segment, _CreditSpan, float, float]]:
        """Intersect the shared interval with the actually reinforced copper."""
        kind = element.cover.kind
        if kind == "joint":
            joint = cast("_CapJoint", element.cover.ref)
            segment, pinch = joint.span, joint.pinch
        else:
            segment, pinch = cast("Segment", element.cover.ref), None
        for span in self._segment_credit_spans(
            element.cover.spec,
            segment,
            segment.layer,
            external=self._is_external_layer(segment.layer),
            design_rules=design_rules,
            wire_areas=wire_areas,
            pinch=pinch,
        ):
            t0, t1 = span.t0, span.t1
            if kind == "track":
                t0, t1 = max(t0, element.x0), min(t1, element.x1)
                if t1 - t0 <= 1e-6:
                    continue
            yield segment, span, t0, t1

    @staticmethod
    def _record_case_current(
        record: dict[str, object],
        case: OperatingCase,
        element: ElementResult,
        current_a: float,
        *,
        sure: bool,
    ) -> None:
        record["case"] = case.name
        record["case_current_a"] = current_a
        record["case_current_basis"] = element.hi.basis
        if element.phase_bounded or not element.exact_current:
            record["case_current_range_a"] = [element.lo.current_a, element.hi.current_a]
            record["case_traversal_known"] = element.direction_known
            record["case_overload_certain"] = sure
        if element.phase_bounded:
            record["case_sizing_bound"] = "phase_independent_rms_upper_bound"
            record["case_basis_note"] = (
                f"phase-independent RMS bound {element.lo.current_a:.4g}A to "
                f"{element.hi.current_a:.4g}A (screened at upper bound {current_a:.4g}A)"
            )

    def _record_case_screening(
        self,
        case: OperatingCase,
        element,
        row: _WidthRow,
        current_a: float,
        *,
        sure: bool = True,
    ) -> None:
        """Screening record for shared copper an operating case found wanting.

        One record per path crossing the element (a case finding's items
        already name the case and every path), carrying the element's row
        and the combined current it was judged at. The record cites the
        bound behind the row's figure -- the strictest among the paths
        crossing the element -- and where that bound came from, which can be
        another path's data (Issue #10839). When the combined current is a
        phase-independent RMS bound or spans an interval, the interval,
        sizing-bound basis, traversal certainty and overload certainty are
        recorded beside ``case_current_a`` (Issue #11493).
        """
        seen: set[int] = set()
        for cover in element.covers:
            spec = cover.spec
            if id(spec) in seen:
                continue
            seen.add(id(spec))
            record = self._new_screening(
                spec, spec.thermal_design_current(), row.tolerance, row.tolerance_source
            )
            self._record_case_current(record, case, element, current_a, sure=sure)
            record["status"] = row.status
            record["elements"] = [row.to_dict()]
            self.screenings.append(record)

    def _record_case_transfer_screening(
        self,
        case: OperatingCase,
        element,
        transfer: dict[str, object],
        current_a: float,
        tolerance_by_spec: dict[int, _ToleranceBinding],
        *,
        sure: bool,
        row_record: dict[str, object] | None = None,
        severity: str | None = None,
    ) -> None:
        """Screening record for a plated-barrel transfer an operating case overloaded."""
        seen: set[int] = set()
        for cover in element.covers:
            spec = cover.spec
            if id(spec) in seen:
                continue
            seen.add(id(spec))
            binding = tolerance_by_spec.get(id(spec), _ToleranceBinding(None, None, None))
            record = self._new_screening(
                spec, spec.thermal_design_current(), binding.tolerance, binding.source
            )
            self._record_case_current(record, case, element, current_a, sure=sure)
            record["status"] = str(transfer["status"])
            record["barrel_transfers"] = [dict(transfer)]
            if row_record is not None:
                row_copy = dict(row_record)
                if severity is not None:
                    row_copy["severity"] = severity
                record["via_rows"] = [row_copy]
            self.screenings.append(record)

    def _case_failures(
        self,
        element,
        current_a: float,
        design_rules: DesignRules,
        wire_areas: Sequence[tuple[WiredLeg, float]],
        bindings: Sequence[_ToleranceBinding] = (),
    ) -> list[dict]:
        """Where ``element`` cannot carry ``current_a``, as plain records.

        Width records (``group``, ``track``, ``joint``) carry the screened
        :class:`_WidthRow`, whose ``tolerance`` is the one that gave its
        derated figure (Issue #10803): a span fails at its finished-width
        lower bound as well as at nominal, and the record's ``margin_status``
        says which.
        """
        ref = element.cover.ref
        kind = element.cover.kind
        spec = element.covers[0].spec
        failures: list[dict] = []
        if kind == "transfer":
            capacity = self._change_capacity_a(ref)
            if capacity < current_a:
                transfer = self._barrel_transfer_record(
                    ref, capacity, current_a, BARREL_CAPACITY_SHORTFALL, None
                )
                failures.append(
                    {
                        "key": ("transfer",),
                        "kind": kind,
                        "capacity_a": capacity,
                        "location": ref.position,
                        "transfer": transfer,
                    }
                )
            else:
                # The combined current meets the aggregate rating: judge
                # the barrels one by one at that current too (Issue #10958).
                # A row the ladder cannot place is skipped here -- the
                # independent pass already noted it for the same row.
                row_result = self._case_row_sharing(ref, spec, current_a, design_rules, wire_areas)
                if row_result is not None:
                    sharing, spans, weights, bonds = row_result
                    if sharing.hottest.current_a > sharing.hottest.capacity_a:
                        assert ref.row is not None
                        severity = (
                            "error"
                            if any(c.spec.reinforcement_eligible for c in element.covers)
                            else "warning"
                        )
                        row_record = self._row_sharing_record(
                            ref,
                            capacity,
                            current_a,
                            ref.row,
                            sharing,
                            spans,
                            weights,
                            bonds,
                            severity=severity,
                        )
                        transfer = self._barrel_transfer_record(
                            ref, capacity, current_a, BARREL_HOTTEST_OVER_LIMIT, row_record
                        )
                        failures.append(
                            {
                                "key": ("transfer_share",),
                                "kind": kind,
                                "capacity_a": capacity,
                                "sharing": sharing,
                                "location": ref.row.at(ref.row.barrels[sharing.hottest_index][0]),
                                "transfer": transfer,
                                "row_record": row_record,
                            }
                        )
            return failures
        if kind == "group":
            row = self._screen_group(
                ref,
                current_a,
                design_rules,
                {},
                bindings,
                self._segment_midpoint(ref.branches[0][0]),
            )
            if not row.nominal_ok or not row.derated_ok:
                failures.append(
                    {
                        "key": ("group",),
                        "kind": kind,
                        "share": row.capacity if not row.nominal_ok else row.derated_capacity,
                        "location": row.location,
                        "row": row,
                        "margin_status": row.status,
                    }
                )
            return failures

        segment = ref if kind == "track" else ref.span
        layer = getattr(segment, "layer", "F.Cu")
        external = self._is_external_layer(layer)
        required = self._required_width_mm(current_a, design_rules, external=external)
        for segment, span, t0, t1 in self._case_credit_spans(element, design_rules, wire_areas):
            width = getattr(segment, "width", 0.0)
            effective = width + span.credit_mm
            derated_copper, tolerance, source = self._screen_width(width, bindings)
            row = _WidthRow(
                kind=kind,
                segment_uuid=getattr(segment, "uuid", None) if kind == "track" else None,
                layer=layer,
                artwork_width_mm=width,
                derated_width_mm=derated_copper + span.credit_mm,
                required_width_mm=required,
                copper_weight_oz=self._copper_weight_oz(design_rules, external=external),
                layer_class="external" if external else "internal",
                wire_credit_mm=span.credit_mm,
                location=self._span_midpoint(segment, t0, t1),
                tolerance=tolerance,
                tolerance_source=source,
            )
            if not row.nominal_ok or not row.derated_ok:
                failures.append(
                    {
                        "key": ("width", round(t0, 4), round(t1, 4)),
                        "kind": kind,
                        "width": width,
                        "effective": effective,
                        "required": required,
                        "leg": span.leg,
                        "layer": layer,
                        "external": external,
                        "oz": self._copper_weight_oz(design_rules, external=external),
                        "location": row.location,
                        "row": row,
                        "margin_status": row.status,
                    }
                )
        return failures

    def _case_violation(
        self,
        case: OperatingCase,
        element,
        failure: dict,
        currents: dict[str, float],
        *,
        sure: bool,
        lo_a: float,
        hi_a: float,
    ) -> DRCViolation:
        if element.phase_bounded:
            if sure:
                detail = f"screened at upper bound {hi_a:.4g}A"
                if not element.direction_known:
                    detail += "; traversal direction not established"
            elif element.direction_known:
                detail = f"upper bound {hi_a:.4g}A; relative pulse phase unknown"
            else:
                detail = (
                    f"upper bound {hi_a:.4g}A; relative pulse phase unknown "
                    "and traversal direction not established"
                )
            current_clause = f"phase-independent RMS bound {lo_a:.4g}A to {hi_a:.4g}A ({detail})"
        elif element.direction_known:
            current_clause = f"combined {hi_a:.4g}A"
        elif sure:
            current_clause = f"combined at least {lo_a:.4g}A"
        else:
            current_clause = (
                f"combined {lo_a:.4g}A to {hi_a:.4g}A (traversal direction not established)"
            )
        head = f"Operating case {case.name!r} ({self._contributors(element, currents)})"
        items = (case.name, *element.paths, element.covers[0].spec.net_name)
        return self._combined_current_violation(
            head, current_clause, hi_a, element, failure, items, sure=sure
        )

    def _combined_current_violation(
        self,
        head: str,
        current_clause: str,
        current_a: float,
        element,
        failure: dict,
        items: tuple,
        *,
        sure: bool,
    ) -> DRCViolation:
        """One piece of copper that cannot carry the current a case or loop puts through it.

        ``head`` names who puts it there (an operating case with its
        contributors, or a loop section), ``current_clause`` the current as
        that caller states it in prose and ``current_a`` the same figure as
        a number; the rest is the element's own evidence.
        """
        kind = failure["kind"]
        hi_a = current_a
        phase_conditional = not sure and element.phase_bounded
        if kind == "transfer":
            ref = element.cover.ref
            wire_clause = self._layer_change_wire_clause(
                ref, {c.spec.net_name for c in element.covers}
            )
            layer = ref.from_layer
            severity = (
                "error" if any(c.spec.reinforcement_eligible for c in element.covers) else "warning"
            )
            if "sharing" in failure:
                sharing: ViaRowSharing = failure["sharing"]
                hottest = sharing.hottest
                assert ref.row is not None
                hottest_nominal = ref.row.barrels[sharing.hottest_index][1]
                bore_clause = (
                    f", {hottest.drill_mm:.3f}mm minimum finished bore"
                    if self._barrel.bore_minus_mm > 0.0
                    else ""
                )
                exceed_phrase = (
                    "can exceed capacity above its" if phase_conditional else "above its"
                )
                message = (
                    f"{head}: layer change {ref.from_layer} -> {ref.to_layer} through "
                    f"{self._carrier_clause(ref)} meets the aggregate barrel rating "
                    f"({failure['capacity_a']:.2f}A) for {current_clause}, which assumes the "
                    f"barrels share the current equally: the hottest barrel "
                    f"({hottest_nominal:.3f}mm drill{bore_clause}) is estimated to carry "
                    f"{hottest.current_a:.2f}A ({hottest.share:.0%} of the current), {exceed_phrase} "
                    f"own {hottest.capacity_a:.2f}A limit (projected rise {hottest.rise_c:.1f}C "
                    f"against the {sharing.delta_t_c:g}C screen; resistive ladder, see the "
                    "path's own findings for the rail and port geometry assumed; "
                    f"{self._barrel.wall_clause()})"
                    f"{wire_clause}"
                )
                actual: float | None = hottest.current_a
                required_value: float | None = hottest.capacity_a
            else:
                deficit_phrase = (
                    f"and can exceed capacity under {current_clause}"
                    if phase_conditional
                    else f"below {current_clause}"
                )
                message = (
                    f"{head}: layer change {ref.from_layer} -> {ref.to_layer} through "
                    f"{self._carrier_clause(ref)} has capacity {failure['capacity_a']:.2f}A "
                    f"({self._barrel.bore_clause(ref.drill)}; {self._barrel.wall_clause()}), "
                    f"{deficit_phrase}{wire_clause}"
                )
                actual = failure["capacity_a"]
                required_value = hi_a
        elif kind == "group":
            ref = element.cover.ref
            row: _WidthRow = failure["row"]
            shape_clause = f"{ref.shape} width {ref.width_mm:.3f}mm"
            if failure["margin_status"] == MARGIN_FINISHED_WIDTH_SHORTFALL:
                outcome_phrase = (
                    "can exceed capacity at the finished-width lower bound"
                    if phase_conditional
                    else "fails at the finished-width lower bound"
                )
                message = (
                    f"{head}: {ref.describe()} passes nominal artwork width but {outcome_phrase} "
                    f"for {current_clause}: "
                    f"{self._group_widths_clause(row)} ({self._weight_clause(row)}), "
                    f"{self._requires_clause(row)}; provides {failure['share']:.0%} of the "
                    f"requirement after {self._group_tolerance_clause(row)}"
                )
            else:
                narrow_phrase = "can exceed capacity" if phase_conditional else "too narrow"
                message = (
                    f"{head}: {ref.describe()} {narrow_phrase} for {current_clause}: {shape_clause} "
                    f"provides {failure['share']:.0%} of the IPC-2221 requirement"
                )
                if row.tolerance is not None:
                    message += (
                        f"; finished width {row.derated_width_mm:.3f}mm after "
                        f"{self._group_tolerance_clause(row)}"
                    )
            layer = ref.branches[0][0].layer
            actual, required_value = failure["share"], 1.0
            severity = "error"
        else:
            layer = failure["layer"]
            row = failure["row"]
            tolerance = row.tolerance
            layer_class = "external" if failure["external"] else "internal"
            width_clause = f"width {failure['width']:.3f}mm"
            if failure["leg"] is not None:
                width_clause = (
                    f"width {failure['width']:.3f}mm + {failure['leg'].gauge} AWG wire "
                    f"= {failure['effective']:.3f}mm effective"
                )
            if failure["margin_status"] == MARGIN_FINISHED_WIDTH_SHORTFALL:
                derated_clause = f"derated to {row.derated_width_mm:.3f}mm"
                if failure["leg"] is not None:
                    derated_clause += " effective"
                outcome_phrase = (
                    "can exceed capacity at the finished-width lower bound"
                    if phase_conditional
                    else "fails at the finished-width lower bound"
                )
                message = (
                    f"{head}: trace on {layer} passes nominal artwork width but {outcome_phrase} "
                    f"for {current_clause}: {width_clause}, "
                    f"requires {failure['required']:.3f}mm (IPC-2221, {failure['oz']:g}oz "
                    f"{layer_class}); {derated_clause} by "
                    f"{tolerance.describe() if tolerance else 'derating'}"
                )
            else:
                narrow_phrase = "can exceed capacity" if phase_conditional else "too narrow"
                message = (
                    f"{head}: trace on {layer} {narrow_phrase} for {current_clause}: {width_clause}, "
                    f"requires {failure['required']:.3f}mm (IPC-2221, {failure['oz']}oz {layer_class})"
                )
                if tolerance is not None:
                    message += (
                        f"; finished width {row.derated_width_mm:.3f}mm after "
                        f"{tolerance.describe()}"
                    )
            actual = (
                row.derated_width_mm
                if failure["margin_status"] == MARGIN_FINISHED_WIDTH_SHORTFALL
                else failure["effective"]
            )
            required_value = failure["required"]
            severity = "error"
        if not sure and severity == "error":
            severity = "warning"
        return DRCViolation(
            rule_id=self.rule_id,
            severity=severity,
            message=message,
            location=failure["location"],
            layer=layer,
            actual_value=actual,
            required_value=required_value,
            items=items,
            margin_status=failure.get("margin_status") if kind != "transfer" else None,
        )

    # ------------------------------------------------------------------
    # Operating loops: forward and return through off-board conductors (Issue #11176)
    # ------------------------------------------------------------------

    def _loop_issue(
        self, loop: OperatingLoop, message: str, *items: str, severity: str = "error"
    ) -> DRCViolation:
        """A declaration problem in an operating loop: always visible, never a clean pass."""
        return DRCViolation(
            rule_id=self.rule_id,
            severity=severity,
            message=f"Operating loop {loop.name!r}: {message}",
            location=None,
            layer="",
            actual_value=None,
            required_value=None,
            items=(loop.name, *items),
        )

    def _walk_chain(
        self,
        loop: OperatingLoop,
        chain: str,
        sections: Sequence[LoopSection],
        by_name: dict[str, list[PathResolution]],
        conductors: dict[str, ExternalConductor],
        results: DRCResults,
    ) -> tuple[list[_LoopStep], bool]:
        """Follow one chain in travel order, checking that it stays connected.

        Each step must begin where the previous one ended. A step written
        the wrong way round is a polarity error -- the fix is to flip its
        ``direction``, or a conductor's ``from``/``to`` -- while a step that
        does not reach the next pad at all is an endpoint error, and two
        PCB sections with nothing declared between them a missing span.
        After the first break the remaining steps are still recorded (their
        copper is judged) but no further continuity is claimed.

        Returns:
            ``(steps, sound)``: the steps that could be followed, and
            whether the chain was free of declaration errors.
        """
        from kicad_tools.router.current_paths import (
            LOOP_DIRECTION_FORWARD,
            LOOP_DIRECTION_REVERSE,
        )

        def other(direction: str | None) -> str:
            return (
                LOOP_DIRECTION_REVERSE
                if direction == LOOP_DIRECTION_FORWARD
                else LOOP_DIRECTION_FORWARD
            )

        sound = True
        steps: list[_LoopStep] = []

        def issue(message: str, *items: str) -> None:
            nonlocal sound
            sound = False
            results.add(self._loop_issue(loop, message, *items))

        reach: PathEndpoint | None = None
        previous: _LoopStep | None = None
        connected = True
        for index, section in enumerate(sections):
            step: _LoopStep
            if section.conductor is not None:
                conductor = conductors.get(section.conductor)
                if conductor is None:
                    issue(
                        f"{chain} section {index + 1} names external conductor "
                        f"{section.conductor!r}, which the loop does not declare",
                        section.conductor,
                    )
                    connected = False
                    previous = None
                    continue
                step = _LoopStep(
                    chain, index, section, None, conductor, conductor.source, conductor.sink
                )
                if connected and reach is not None and reach != conductor.source:
                    assert previous is not None
                    if reach == conductor.sink:
                        issue(
                            f"external conductor {conductor.name!r} is declared from "
                            f"{conductor.source.label()} to {conductor.sink.label()}, but the "
                            f"loop reaches {conductor.sink.label()} first (at the end of "
                            f"{previous.describe()}); reverse its 'from'/'to'",
                            conductor.name,
                        )
                    elif previous.resolution is not None and previous.entry == conductor.source:
                        issue(
                            f"{previous.describe()} {previous.label!r} is declared "
                            f"{previous.section.direction!r} and ends at "
                            f"{previous.exit.label()}, but external conductor "
                            f"{conductor.name!r} starts at {conductor.source.label()}, the "
                            f"section's other end; declare {other(previous.section.direction)!r}",
                            previous.label,
                            conductor.name,
                        )
                    else:
                        issue(
                            f"external conductor {conductor.name!r} runs from "
                            f"{conductor.source.label()} to {conductor.sink.label()}, but the "
                            f"loop reaches {reach.label()} at the end of {previous.describe()}",
                            conductor.name,
                        )
                    connected = False
                elif connected:
                    reach = conductor.sink
            else:
                name = section.path or ""
                matches = by_name.get(name, [])
                if not matches:
                    issue(f"{chain} section {index + 1} names unknown path {name!r}", name)
                    connected = False
                    previous = None
                    continue
                if len(matches) > 1:
                    issue(
                        f"{chain} section {index + 1}: path name {name!r} is ambiguous "
                        f"({len(matches)} declarations share it)",
                        name,
                    )
                    connected = False
                    previous = None
                    continue
                resolution = matches[0]
                if not resolution.ok:
                    issue(
                        f"{chain} section {index + 1}: path {name!r} is {resolution.status}, "
                        f"so the loop cannot be followed through it",
                        name,
                    )
                    connected = False
                    previous = None
                    continue
                spec = resolution.spec
                forward = section.direction == LOOP_DIRECTION_FORWARD
                entry, exit = (spec.source, spec.sink) if forward else (spec.sink, spec.source)
                step = _LoopStep(chain, index, section, resolution, None, entry, exit)
                if connected and reach is not None and entry != reach:
                    assert previous is not None
                    if exit == reach:
                        issue(
                            f"{step.describe()} {name!r} is declared "
                            f"{section.direction!r} but the loop reaches its "
                            f"{'sink' if forward else 'source'} {reach.label()} at the end "
                            f"of {previous.describe()}; declare {other(section.direction)!r} "
                            f"so the current enters there",
                            name,
                        )
                    elif previous.resolution is not None:
                        issue(
                            f"nothing connects {reach.label()} (the end of "
                            f"{previous.describe()}) to {entry.label()} (the start of "
                            f"{step.describe()}): declare the external conductor between "
                            f"them, or the copper is missing",
                            previous.label,
                            name,
                        )
                    else:
                        issue(
                            f"external conductor {previous.label!r} ends at "
                            f"{reach.label()}, but {step.describe()} is entered at "
                            f"{entry.label()}",
                            previous.label,
                            name,
                        )
                    connected = False
                elif connected:
                    reach = exit
            steps.append(step)
            previous = step
        return steps, sound

    def _check_loops(
        self,
        pcb: PCB,
        design_rules: DesignRules,
        audit: CurrentPathAudit,
        wire_areas: Sequence[tuple[WiredLeg, float]],
        results: DRCResults,
        tolerance_by_spec: dict[int, _ToleranceBinding],
    ) -> None:
        """Judge every operating loop (Issue #11176).

        Each chain is followed for continuity and polarity; every PCB
        section that resolved is then judged at the loop's waveform -- the
        same figures a path declaring that waveform by hand is judged at --
        whether or not the rest of the chain is sound. Copper the per-path
        checks already judged at an equal or higher current is not
        re-reported. A section whose own path declaration describes a
        different waveform, an external conductor without a rating, and a
        division whose branches do not account for the loop's current are
        each their own finding.
        """
        by_name, covers_by_path, independent = self._coverage(pcb, audit)
        for loop in self.loops:
            sound = True
            if not loop.forward:
                results.add(self._loop_issue(loop, "it declares no forward section"))
                sound = False
            if not loop.return_sections:
                results.add(self._loop_issue(loop, "it declares no return section"))
                sound = False
            if not sound:
                continue
            used = [section.label for section in loop.sections()]
            for label in sorted({x for x in used if used.count(x) > 1}):
                results.add(
                    self._loop_issue(
                        loop,
                        f"{label!r} is listed in more than one section, so its current "
                        f"would be counted twice",
                        label,
                    )
                )
                sound = False
            conductors = {conductor.name: conductor for conductor in loop.conductors}
            forward_steps, forward_ok = self._walk_chain(
                loop, "forward", loop.forward, by_name, conductors, results
            )
            return_steps, return_ok = self._walk_chain(
                loop, "return", loop.return_sections, by_name, conductors, results
            )
            sound = sound and forward_ok and return_ok
            for conductor in loop.conductors:
                if conductor.name not in used:
                    results.add(
                        self._loop_issue(
                            loop,
                            f"external conductor {conductor.name!r} is declared but no forward "
                            f"or return section crosses it",
                            conductor.name,
                            severity="warning",
                        )
                    )
            if forward_steps and return_steps and forward_steps[-1].exit == return_steps[0].entry:
                results.add(
                    self._loop_issue(
                        loop,
                        f"the forward and return sections meet at "
                        f"{forward_steps[-1].exit.label()}; the load must sit between them",
                        forward_steps[-1].label,
                        return_steps[0].label,
                    )
                )
                sound = False

            thermal = loop.thermal_design_current()
            for step in (*forward_steps, *return_steps):
                if step.resolution is not None:
                    self._judge_loop_section(
                        loop,
                        thermal,
                        step,
                        design_rules,
                        wire_areas,
                        results,
                        tolerance_by_spec,
                        covers_by_path,
                        independent,
                    )
                    sound = self._check_loop_declaration(loop, step, thermal, results) and sound
                elif step.conductor is not None:
                    sound = self._check_conductor(loop, step, thermal, results) and sound
            if loop.pulsed_a is not None and loop.pulse_duration_s is None:
                results.add(
                    self._loop_issue(
                        loop,
                        "it declares a pulse without 'pulse_duration_s', so fusing was not "
                        "checked on any of its sections",
                        severity="warning",
                    )
                )
            if loop.division is not None:
                sound = (
                    self._check_loop_division(loop, return_steps, return_ok, by_name, results)
                    and sound
                )
            if sound:
                results.add(self._loop_notice(loop, thermal, forward_steps, return_steps, by_name))

    def _judge_loop_section(
        self,
        loop: OperatingLoop,
        thermal: ThermalDesignCurrent,
        step: _LoopStep,
        design_rules: DesignRules,
        wire_areas: Sequence[tuple[WiredLeg, float]],
        results: DRCResults,
        tolerance_by_spec: dict[int, _ToleranceBinding],
        covers_by_path: dict[str, list],
        independent: dict[tuple, list[tuple[float, float, float]]],
    ) -> None:
        """Judge one PCB section's copper at the loop's waveform.

        The path's covers are evaluated with the loop's waveform in place of
        the path's own, so every element gets exactly the thermal current
        and pulse a path declaring that waveform by hand would be judged at.
        Copper the per-path checks already judged at an equal or higher
        current is not re-reported; the loop's pulse is still checked for
        fusing unless the path already declared one at least as stressful.
        Both judgements are recorded either way, each reported once: a
        fusing span the path's own pulse already covers is a finding
        flagged ``duplicate_of_path``, with no second error (Issue #11329).
        """
        from .path_operating_cases import Member, evaluate_case

        assert step.resolution is not None

        spec = step.resolution.spec
        waveform = replace(
            spec,
            continuous_a=loop.continuous_a,
            pulsed_a=loop.pulsed_a,
            duty_cycle=loop.duty_cycle,
            pulse_duration_s=loop.pulse_duration_s,
        )
        elements = evaluate_case(
            [Member(waveform, loop.continuous_a)], covers_by_path, independent, None
        )
        head = f"Operating loop {loop.name!r} {step.describe()} ({step.route()})"
        items = (loop.name, spec.name, spec.net_name)
        rows: list[_WidthRow] = []
        barrel_transfers: list[dict[str, object]] = []
        via_rows: list[dict[str, object]] = []
        fusing_findings: list[dict[str, object]] = []
        for element in elements:
            current_a = element.hi.current_a
            bindings = self._row_tolerances(element, tolerance_by_spec)
            # Measured always, so the record shows the loop's own judgement
            # of the section; reported only where the per-path checks judged
            # the copper at a lower current, so one shortfall is one finding.
            for failure in self._case_failures(
                element, current_a, design_rules, wire_areas, bindings
            ):
                if "row" in failure:
                    rows.append(failure["row"])
                if "transfer" in failure:
                    barrel_transfers.append(failure["transfer"])
                if "row_record" in failure:
                    via_rows.append(failure["row_record"])
                if current_a > element.independent_a + 1e-9:
                    results.add(
                        self._combined_current_violation(
                            head, thermal.description, current_a, element, failure, items, sure=True
                        )
                    )
            if loop.pulsed_a is not None and loop.pulse_duration_s is not None:
                for (
                    segment,
                    t0,
                    t1,
                    effective,
                    weight,
                    limit,
                    already_judged,
                ) in self._fusing_exposures(
                    element,
                    loop.pulsed_a,
                    loop.pulse_duration_s,
                    design_rules,
                    wire_areas,
                    bindings,
                    tolerance_by_spec,
                ):
                    finding: dict[str, object] = {
                        "case": CASE_WHOLE_PULSE,
                        "layer": segment.layer,
                        "location": list(self._span_midpoint(segment, t0, t1) or ()),
                        "parallel_member": False,
                        "evaluated_a": loop.pulsed_a,
                        "current_fraction": 1.0,
                        "fusing_limit_a": limit,
                        "finished_width_mm": effective,
                        "copper_weight_oz": weight,
                        "pulse_duration_s": loop.pulse_duration_s,
                        "status": "fuse",
                    }
                    # Recorded always, so the record shows the loop's own
                    # judgement of the section; reported only where the
                    # path's own pulse does not already cover the span.
                    if already_judged:
                        finding["duplicate_of_path"] = True
                    fusing_findings.append(finding)
                    if already_judged:
                        continue
                    results.add(
                        DRCViolation(
                            rule_id=self.rule_id,
                            severity="error",
                            message=(
                                f"{head}: the loop's {loop.pulsed_a:.4g}A pulse for "
                                f"{loop.pulse_duration_s:.4g}s reaches the {limit:.4g}A "
                                f"adiabatic fusing limit on {segment.layer} "
                                f"({effective:.3f}mm effective finished width, {weight:g}oz copper)"
                            ),
                            location=self._span_midpoint(segment, t0, t1),
                            layer=segment.layer,
                            actual_value=loop.pulsed_a,
                            required_value=limit,
                            items=items,
                        )
                    )
        self._record_loop_screening(
            loop,
            step,
            thermal,
            rows,
            tolerance_by_spec,
            fusing_findings,
            barrel_transfers=barrel_transfers,
            via_rows=via_rows,
        )

    def _record_loop_screening(
        self,
        loop: OperatingLoop,
        step: _LoopStep,
        thermal: ThermalDesignCurrent,
        rows: list[_WidthRow],
        tolerance_by_spec: dict[int, _ToleranceBinding],
        fusing_findings: Sequence[dict[str, object]] = (),
        *,
        barrel_transfers: Sequence[dict[str, object]] = (),
        via_rows: Sequence[dict[str, object]] = (),
    ) -> None:
        """Screening record for one PCB section an operating loop judged, passing or not.

        Carries the loop's waveform, the current the section was judged at,
        and the pads the current enters and leaves at, so a JSON consumer
        reads the per-section measurement (Issue #11176) off the record.
        """
        assert step.resolution is not None
        spec = step.resolution.spec
        binding = tolerance_by_spec.get(id(spec), _ToleranceBinding(None, None, None))
        record: dict[str, object] = {
            "loop": loop.name,
            "path": spec.name,
            "net": spec.net_name,
            "chain": step.chain,
            "entry": step.entry.label(),
            "exit": step.exit.label(),
            # Same key the per-path record carries, so every consumer of a
            # screening record (the --verbose printer included) can read it.
            "thermal_current_a": thermal.current_a,
            "loop_current_a": thermal.current_a,
            "loop_basis": thermal.basis,
            "pulsed_a": loop.pulsed_a,
            "duty_cycle": loop.duty_cycle,
            "pulse_duration_s": loop.pulse_duration_s,
            "trace_class": spec.trace_class,
            "tolerance": binding.tolerance.to_dict() if binding.tolerance is not None else None,
            "tolerance_source": binding.source,
            "status": "pass",
            "elements": [],
            "via_rows": list(via_rows),
            "barrel_transfers": list(barrel_transfers),
        }
        if rows:
            self._finish_screening(record, rows)
        for transfer in barrel_transfers:
            transfer_status = str(transfer["status"])
            if transfer_status in (BARREL_CAPACITY_SHORTFALL, BARREL_HOTTEST_OVER_LIMIT):
                self._fold_status(record, transfer_status)
        if loop.pulsed_a is not None and loop.pulse_duration_s is not None:
            record["pulse_fusing"] = {
                "peak_a": loop.pulsed_a,
                "duration_s": loop.pulse_duration_s,
                "status": PULSE_FUSING_FAILURE if fusing_findings else "pass",
                "findings": list(fusing_findings),
            }
            if fusing_findings:
                self._fold_status(record, PULSE_FUSING_FAILURE)
        self.screenings.append(record)

    def _check_loop_declaration(
        self,
        loop: OperatingLoop,
        step: _LoopStep,
        thermal: ThermalDesignCurrent,
        results: DRCResults,
    ) -> bool:
        """Compare a section's own path declaration with the loop's waveform.

        The same physical current cannot be described two ways. A path
        declared below the loop's thermal current is *understated* -- the
        per-path check judged its copper at too little, so the loop's figure
        governs here -- and two duty cycles for one pulse are a *conflict*
        whichever is the larger. A path declaring more than the loop is
        left alone: another loop may share the section.

        Returns:
            ``False`` when the declarations disagree.
        """
        assert step.resolution is not None
        spec = step.resolution.spec
        declared = spec.thermal_design_current()
        sound = True
        if declared.current_a < thermal.current_a * (1 - _LOOP_WAVEFORM_TOLERANCE):
            sound = False
            results.add(
                DRCViolation(
                    rule_id=self.rule_id,
                    severity="error",
                    message=(
                        f"Operating loop {loop.name!r} {step.describe()} ({step.route()}) "
                        f"carries {thermal.description}, but path {spec.name!r} is declared "
                        f"for {declared.description}; the loop's current was checked here -- "
                        f"raise the path declaration"
                    ),
                    location=None,
                    layer="",
                    actual_value=declared.current_a,
                    required_value=thermal.current_a,
                    items=(loop.name, spec.name, spec.net_name),
                )
            )
        if (
            loop.duty_cycle is not None
            and spec.duty_cycle is not None
            and abs(spec.duty_cycle - loop.duty_cycle)
            > _LOOP_WAVEFORM_TOLERANCE * max(loop.duty_cycle, spec.duty_cycle)
        ):
            sound = False
            results.add(
                DRCViolation(
                    rule_id=self.rule_id,
                    severity="error",
                    message=(
                        f"Operating loop {loop.name!r} {step.describe()} ({step.route()}) is "
                        f"pulsed at duty_cycle {loop.duty_cycle:g}, but path {spec.name!r} "
                        f"declares {spec.duty_cycle:g}; one current cannot have two duty cycles"
                    ),
                    location=None,
                    layer="",
                    actual_value=spec.duty_cycle,
                    required_value=loop.duty_cycle,
                    items=(loop.name, spec.name, spec.net_name),
                )
            )
        return sound

    def _check_conductor(
        self,
        loop: OperatingLoop,
        step: _LoopStep,
        thermal: ThermalDesignCurrent,
        results: DRCResults,
    ) -> bool:
        """Qualify one external conductor against the loop current.

        Returns:
            ``False`` when the conductor is rated below the loop current.
        """
        conductor = step.conductor
        assert conductor is not None
        route = f"{conductor.source.label()} -> {conductor.sink.label()}"
        if conductor.rating_a is None:
            results.add(
                self._loop_issue(
                    loop,
                    f"{step.describe()} {conductor.name!r} ({route}) is unqualified: no "
                    f"'rating_a' is declared, so it was not checked for {thermal.description}",
                    conductor.name,
                    severity="warning",
                )
            )
            return True
        if conductor.rating_a < thermal.current_a:
            results.add(
                DRCViolation(
                    rule_id=self.rule_id,
                    severity="error",
                    message=(
                        f"Operating loop {loop.name!r} {step.describe()} {conductor.name!r} "
                        f"({route}) is rated {conductor.rating_a:.4g}A, below the "
                        f"{thermal.description} the loop puts through it"
                    ),
                    location=None,
                    layer="",
                    actual_value=thermal.current_a,
                    required_value=conductor.rating_a,
                    items=(loop.name, conductor.name),
                )
            )
            return False
        return True

    def _check_loop_division(
        self,
        loop: OperatingLoop,
        return_steps: Sequence[_LoopStep],
        return_ok: bool,
        by_name: dict[str, list[PathResolution]],
        results: DRCResults,
    ) -> bool:
        """Check that the return reaches the declared division and its branches account for it.

        Where the return chain ends is compared with the division only when
        the chain itself was followed without a break: a broken chain has
        already said why, and its end is then a consequence of that break.
        The branches are checked regardless -- they do not depend on the
        chain's continuity.

        Returns:
            ``False`` when the division could not be confirmed.
        """
        division = loop.division
        assert division is not None
        at = division.at
        last = return_steps[-1] if return_steps else None
        reached = True
        if return_ok and last is not None and last.exit != at:
            reached = False
            results.add(
                self._loop_issue(
                    loop,
                    f"the return divides at {at.label()}, but the return chain ends at "
                    f"{last.exit.label()} (the end of {last.describe()})",
                    last.label,
                )
            )
        total_base = 0.0
        total_peak = 0.0
        accounted = True
        for name in division.branches:
            matches = by_name.get(name, [])
            if not matches:
                results.add(
                    self._loop_issue(loop, f"division names unknown branch path {name!r}", name)
                )
                accounted = False
                continue
            if len(matches) > 1:
                results.add(
                    self._loop_issue(
                        loop,
                        f"division branch path name {name!r} is ambiguous "
                        f"({len(matches)} declarations share it)",
                        name,
                    )
                )
                accounted = False
                continue
            resolution = matches[0]
            if not resolution.ok:
                results.add(
                    self._loop_issue(
                        loop,
                        f"division branch path {name!r} is {resolution.status}, so it cannot "
                        f"be followed from the division",
                        name,
                    )
                )
                accounted = False
                continue
            spec = resolution.spec
            if at not in (spec.source, spec.sink):
                results.add(
                    self._loop_issue(
                        loop,
                        f"division branch {name!r} ({spec.source.label()} -> {spec.sink.label()}) "
                        f"does not attach to the division at {at.label()}",
                        name,
                    )
                )
                accounted = False
                continue
            total_base += spec.continuous_a
            total_peak += spec.pulsed_a if spec.pulsed_a is not None else spec.continuous_a
        if not accounted:
            return False
        loop_peak = loop.pulsed_a if loop.pulsed_a is not None else loop.continuous_a
        names = ", ".join(division.branches)
        summed = True
        for label, total, target in (
            ("continuous", total_base, loop.continuous_a),
            ("at the pulse peak", total_peak, loop_peak),
        ):
            if abs(total - target) > _LOOP_WAVEFORM_TOLERANCE * target:
                summed = False
                results.add(
                    DRCViolation(
                        rule_id=self.rule_id,
                        severity="error",
                        message=(
                            f"Operating loop {loop.name!r}: the branches after the division at "
                            f"{at.label()} ({names}) declare {total:.4g}A {label} in total, but "
                            f"the loop carries {target:.4g}A"
                        ),
                        location=None,
                        layer="",
                        actual_value=total,
                        required_value=target,
                        items=(loop.name, *division.branches),
                    )
                )
        return reached and summed

    def _loop_notice(
        self,
        loop: OperatingLoop,
        thermal: ThermalDesignCurrent,
        forward_steps: Sequence[_LoopStep],
        return_steps: Sequence[_LoopStep],
        by_name: dict[str, list[PathResolution]],
    ) -> DRCViolation:
        """Say how a sound loop was followed: current, timing, direction and division."""
        from kicad_tools.router.current_paths import LOOP_DIRECTION_FORWARD

        def leg(step: _LoopStep) -> str:
            kind = ", external" if step.conductor is not None else ""
            return f"{step.label} ({step.route()}{kind})"

        parts = [f"forward {'; '.join(leg(s) for s in forward_steps)}"]
        parts.append(f"return {', '.join(leg(s) for s in return_steps)}")
        division = loop.division
        if division is not None:
            described = []
            for name in division.branches:
                matches = by_name.get(name, [])
                if matches:
                    spec = matches[0].spec
                    way = LOOP_DIRECTION_FORWARD if spec.source == division.at else "reverse"
                    described.append(
                        f"{name} ({spec.source.label()} -> {spec.sink.label()}, {way})"
                    )
                else:
                    described.append(name)
            parts.append(
                f"the return divides at {division.at.label()} into " + " and ".join(described)
            )
        return DRCViolation(
            rule_id=self.rule_id,
            severity="info",
            message=(
                f"Operating loop {loop.name!r} carries {thermal.description}: "
                + "; ".join(parts)
                + "; every PCB section is judged at that current"
            ),
            location=None,
            layer="",
            actual_value=thermal.current_a,
            required_value=None,
            items=(loop.name, *(step.label for step in (*forward_steps, *return_steps))),
        )

    def _parallel_group_violation(
        self,
        spec: CurrentPathSpec,
        thermal: ThermalDesignCurrent,
        group: ParallelGroup,
        design_rules: DesignRules,
        required_cache: dict[bool, float],
        *,
        bindings: Sequence[_ToleranceBinding] = (),
    ) -> tuple[DRCViolation | None, _WidthRow]:
        """Judge doubled copper on its effective cross-section (issues #8790, #9542).

        Each copper layer contributes its :meth:`ParallelGroup.layer_widths`
        share over that layer class's requirement: distinct-layer branches
        each contribute their narrowest width (so a pinch point limits its
        branch), while branches sharing a layer count once at their merged
        union extent -- two overlapping 1.0 mm F.Cu tracks offset 0.6 mm are
        1.6 mm of copper, not 2.0 mm. The group passes when the
        contributions sum to at least 1. Current is not split by resistance.
        Every layer is derated on its own and the shares summed again
        (Issue #10803), so a group passing nominally can fail at the
        finished-width lower bound. Returns the finding (``None`` on a pass)
        and the screened row for the path's screening record.
        """
        first = group.branches[0][0]
        row = self._screen_group(
            group,
            thermal.current_a,
            design_rules,
            required_cache,
            bindings,
            self._segment_midpoint(first),
        )
        if row.nominal_ok and row.derated_ok:
            return None, row
        head = (
            f"Current path {spec.name!r} ({spec.source.label()} -> "
            f"{spec.sink.label()}) {group.describe()}"
        )
        if not row.nominal_ok:
            message = (
                f"{head} too narrow for {thermal.description}: {group.shape} width "
                f"{group.width_mm:.3f}mm provides {row.capacity:.0%} of the IPC-2221 requirement"
            )
            if row.tolerance is not None:
                message += (
                    f"; finished width {row.derated_width_mm:.3f}mm after "
                    f"{self._group_tolerance_clause(row)}"
                )
            actual: float = row.capacity or 0.0
            margin_status = MARGIN_NOMINAL_SHORTFALL
        else:
            message = (
                f"{head} passes nominal artwork width but fails at the finished-width "
                f"lower bound for {thermal.description}: {self._group_widths_clause(row)} "
                f"({self._weight_clause(row)}), {self._requires_clause(row)}; derated by "
                f"{self._group_tolerance_clause(row)}, providing "
                f"{row.derated_capacity:.0%} of the requirement"
            )
            actual = row.derated_capacity or 0.0
            margin_status = MARGIN_FINISHED_WIDTH_SHORTFALL
        loc_x, loc_y = row.location or self._segment_midpoint(first)
        return (
            DRCViolation(
                rule_id=self.rule_id,
                severity="error",
                message=message,
                location=(loc_x, loc_y),
                layer=first.layer,
                actual_value=actual,
                required_value=1.0,
                items=(spec.name, spec.net_name),
                margin_status=margin_status,
            ),
            row,
        )

    def _layer_change_wire_clause(self, change: LayerChange, net_names: Iterable[str]) -> str:
        """Describe verified reinforcement-wire endpoints terminating in ``change`` (#10955).

        Both ``LayerChange`` via tuples and ``_Anchor.via`` come from the same
        ``PCB.vias`` objects, so exact ``(position, drill, size)`` membership
        identifies the same physical via without admitting a merely nearby hole.
        """
        if not self.wired_legs:
            return ""
        nets = set(net_names)
        layers = (change.from_layer, change.to_layer)
        member_vias = {*change.vias, *change.tie_vias}
        anchor_gauges = {
            leg.gauge
            for leg in self.wired_legs
            if leg.net in nets and leg.layer in layers
            for anchor in leg.anchors
            if (via := anchor.via) is not None
            and (via.position, via.drill, via.size) in member_vias
        }
        if not anchor_gauges:
            return ""
        gauges = ", ".join(f"{gauge} AWG" for gauge in sorted(anchor_gauges))
        return (
            f". This transfer includes a reinforcement-wire endpoint ({gauges}). "
            "The reported capacity covers the plated barrels only. "
            "Qualify through-wire and solder-joint current capacity separately."
        )

    @staticmethod
    def _carrier_clause(change: LayerChange) -> str:
        """Name what carries a layer change: the plated pad, else the via count (#11289)."""
        return f"plated pad {change.plated_pad}" if change.plated_pad else f"{change.count} via(s)"

    def _layer_change_violation(
        self,
        spec: CurrentPathSpec,
        thermal: ThermalDesignCurrent,
        change: LayerChange,
        capacity_a: float,
    ) -> DRCViolation:
        """A layer change whose via(s) cannot carry the path's current (#8745).

        Error when the path is ``reinforcement_eligible`` (a force path),
        warning otherwise. Waivable via ``.kct_waivers.json`` like any other
        ``path_ampacity`` finding. The count is broken down into centreline
        and tie vias when the change grew through the #9561 pass, and nearby
        same-net vias it rejected are named with a reason so the reader can
        see why their stitching did not clear the finding.
        """
        via_clause = self._carrier_clause(change)
        if change.tie_vias:
            via_clause += (
                f" ({change.centreline_count} on the centreline, "
                f"{len(change.tie_vias)} tie vias in the bar)"
            )
        excluded_clause = ""
        if change.excluded_tie_vias:
            detail = ", ".join(f"{n} {reason}" for reason, n in change.excluded_tie_vias)
            total = sum(n for _, n in change.excluded_tie_vias)
            excluded_clause = f"; {total} same-net via(s) not counted: {detail}"
        wire_clause = self._layer_change_wire_clause(change, (spec.net_name,))
        return DRCViolation(
            rule_id=self.rule_id,
            severity="error" if spec.reinforcement_eligible else "warning",
            message=(
                f"Current path {spec.name!r} ({spec.source.label()} -> "
                f"{spec.sink.label()}) changes layer {change.from_layer} -> "
                f"{change.to_layer} through {via_clause} "
                f"(drill {change.drill:.3f}mm, pad {change.pad_diameter:.3f}mm) with "
                f"combined capacity {capacity_a:.2f}A, below {thermal.description} "
                f"(barrel model: {self._barrel.wall_um:g}um plating, "
                f"IPC-2221 external, 10C rise; {self._barrel.bore_clause(change.drill)}; "
                f"{self._barrel.wall_clause()}){excluded_clause}{wire_clause}"
            ),
            location=change.position,
            layer=change.from_layer,
            actual_value=capacity_a,
            required_value=thermal.current_a,
            items=(spec.name, spec.net_name),
        )

    # ------------------------------------------------------------------
    # Per-barrel current sharing along a via row (Issue #10958)
    # ------------------------------------------------------------------

    def _judge_row_sharing(
        self,
        spec: CurrentPathSpec,
        thermal: ThermalDesignCurrent,
        change: LayerChange,
        capacity_a: float,
        design_rules: DesignRules,
        wire_areas: Sequence[tuple[WiredLeg, float]],
    ) -> tuple[DRCViolation | None, dict[str, object]]:
        """Judge a multi-barrel change barrel by barrel after the aggregate passed.

        The aggregate rating presumes the barrels share equally. A straight
        row with one entry and one exit station is solved as a resistive
        ladder (:func:`~kicad_tools.physics.ampacity.via_row_current_sharing`)
        and a hottest barrel above its own limit is a finding with the
        aggregate finding's severity rule: ``error`` when the path is
        ``reinforcement_eligible``, ``warning`` otherwise, waivable like
        every other ``path_ampacity`` finding. Any other outcome is stated
        rather than implied: a row outside the ladder model gets an ``info``
        note that sharing was not estimated, and a wire over a rail whose
        bonded stretch is not documented gets a ``warning`` that the
        estimate is not supported -- never a guess in either direction.
        Returns the finding (``None`` when every barrel is within its
        limit) and the structured record for the path's screening.
        """
        row = change.row
        record: dict[str, object] = {
            "from_layer": change.from_layer,
            "to_layer": change.to_layer,
            "via_count": change.count,
            "aggregate_capacity_a": capacity_a,
            "current_a": thermal.current_a,
            "location": list(change.position),
            "nominal_bore_mm": change.drill,
            "min_finished_bore_mm": self._barrel.min_bore_mm(change.drill),
            **self._barrel.record_fields(),
        }
        head = (
            f"Current path {spec.name!r} ({spec.source.label()} -> {spec.sink.label()}) "
            f"layer change {change.from_layer} -> {change.to_layer} through "
            f"{self._carrier_clause(change)} meets the aggregate barrel rating ({capacity_a:.2f}A for "
            f"{thermal.description}), which assumes the barrels share the current equally"
        )

        def note(status: str, severity: str, detail: str) -> tuple[DRCViolation, dict]:
            record["status"] = status
            record["reason"] = detail
            finding = DRCViolation(
                rule_id=self.rule_id,
                severity=severity,
                message=f"{head}; {detail}. The aggregate rating is not a per-barrel check",
                location=change.position,
                layer=change.from_layer,
                items=(spec.name, spec.net_name),
            )
            return finding, record

        if row is None:
            return note(
                "not_estimated",
                "info",
                f"per-barrel current sharing not estimated: {change.row_unavailable_reason}",
            )
        bonds, limitation = self._row_wire_bonds(row, spec, wire_areas)
        if limitation is not None:
            return note(
                "not_supported",
                "warning",
                f"the per-barrel estimate is not supported by the inputs: {limitation}",
            )
        try:
            sharing, spans, weights = self._row_ladder(row, bonds, design_rules, thermal.current_a)
        except ValueError as exc:
            return note(
                "not_supported",
                "warning",
                f"the per-barrel estimate is not supported by the inputs: {exc}",
            )
        hottest = sharing.hottest
        entry, exit = row.rails
        # ``sharing`` orders its barrels as ``row`` does; the row supplies
        # their stations in the row's own frame (from the first barrel).
        hottest_station = row.barrels[sharing.hottest_index][0]
        record = self._row_sharing_record(
            change,
            capacity_a,
            thermal.current_a,
            row,
            sharing,
            spans,
            weights,
            bonds,
            severity="error" if spec.reinforcement_eligible else "warning",
        )
        if hottest.current_a <= hottest.capacity_a:
            return None, record

        hx, hy = row.at(hottest_station)
        hottest_nominal = row.barrels[sharing.hottest_index][1]
        bore_clause = (
            f", {hottest.drill_mm:.3f}mm minimum finished bore"
            if self._barrel.bore_minus_mm > 0.0
            else ""
        )
        equal_share = thermal.current_a / len(sharing.barrels)
        if weights[0] == weights[1]:
            copper = f"{weights[0]:g}oz copper"
        else:
            copper = (
                " / ".join(
                    f"{rail.layer} {weight:g}oz"
                    for rail, weight in zip(row.rails, weights, strict=True)
                )
                + " copper"
            )

        def rail_clause(rail: ViaRowRail) -> str:
            return _rail_clause(
                spans[rail.layer], [bond for bond in bonds if bond.layer == rail.layer]
            )

        wire_clause = self._layer_change_wire_clause(change, (spec.net_name,))
        return (
            DRCViolation(
                rule_id=self.rule_id,
                severity="error" if spec.reinforcement_eligible else "warning",
                # Positions stay off the prose (Issue #8928): ``location``
                # and the screening record carry them, each in its own frame,
                # and the message names things by station along the row.
                message=(
                    f"{head}: the hottest barrel ({hottest_nominal:.3f}mm drill{bore_clause}, "
                    f"{hottest_station:g}mm along the row) is estimated "
                    f"to carry {hottest.current_a:.2f}A ({hottest.share:.0%} of the current, "
                    f"{hottest.current_a / equal_share:.2f}x an equal share), above its own "
                    f"{hottest.capacity_a:.2f}A limit (projected rise {hottest.rise_c:.1f}C "
                    f"against the {sharing.delta_t_c:g}C screen; {self._barrel.wall_clause()}). "
                    f"Resistive ladder assumed: "
                    f"entry {entry.layer} at station {entry.port_mm:g}mm, exit {exit.layer} at "
                    f"station {exit.port_mm:g}mm, 0mm being the first "
                    f"of {len(sharing.barrels)} barrels spanning "
                    f"{row.barrels[-1][0]:g}mm; {entry.layer} rail {rail_clause(entry)}; "
                    f"{exit.layer} rail {rail_clause(exit)}; {copper}, "
                    f"{row.barrel_length_mm:g}mm barrels, {self._barrel.wall_um:g}um "
                    f"plating (barrel model: IPC-2221 external){wire_clause}"
                ),
                location=(hx, hy),
                layer=change.from_layer,
                actual_value=hottest.current_a,
                required_value=hottest.capacity_a,
                items=(spec.name, spec.net_name),
            ),
            record,
        )

    def _row_wire_bonds(
        self,
        row: ViaRowGeometry,
        spec: CurrentPathSpec,
        wire_areas: Sequence[tuple[WiredLeg, float]],
    ) -> tuple[list[_WireBond], str | None]:
        """Where fully wired legs are bonded along the row's rails (Issue #10958).

        A leg on the path's net whose polyline runs along the row axis on a
        joined layer is soldered to that rail between its two anchors -- the
        documented continuous bond of
        :class:`~kicad_tools.validate.rules.reinforcement_incomplete
        .WiredLeg` -- so over that stretch the wire is a parallel conductor
        and the rail is bare copper everywhere else. Returns one
        :class:`_WireBond` per bonded stretch. A leg over the row that
        cannot be placed returns the limitation instead: its bonded stretch
        is not documented, so its joints with the rail are unknown, or its
        gauge has no size. Neither is guessed at.
        """
        areas = {id(leg): area for leg, area in wire_areas}
        bonds: list[_WireBond] = []
        for leg in self.wired_legs:
            if leg.net != spec.net_name or len(leg.points) < 2:
                continue
            if not any(rail.layer == leg.layer for rail in row.rails):
                continue
            cumulative = _cumulative_arc(leg.points)
            along = [
                (
                    cumulative[index],
                    cumulative[index + 1],
                    *sorted((row.station(p), row.station(q))),
                )
                for index, (p, q) in enumerate(zip(leg.points, leg.points[1:], strict=False))
                if row.on_axis(p, q)
            ]
            if not along:
                continue
            if leg.anchor_arc is None:
                return [], (
                    f"the bonded stretch of the {leg.gauge} AWG wire on {leg.layer} is not "
                    "documented, so its joints with the rail are unknown"
                )
            area = areas.get(id(leg))
            if area is None:
                return (
                    [],
                    f"the cross-section of the {leg.gauge} AWG wire on {leg.layer} is unknown",
                )
            first, last = sorted(leg.anchor_arc)
            for start, end, lo, hi in along:
                bonded_lo, bonded_hi = max(start, first), min(end, last)
                if bonded_hi - bonded_lo <= 1e-9:
                    continue
                span = end - start
                bonds.append(
                    _WireBond(
                        leg.layer,
                        round(lo + (hi - lo) * (bonded_lo - start) / span, 6),
                        round(lo + (hi - lo) * (bonded_hi - start) / span, 6),
                        area,
                        leg.gauge,
                    )
                )
        return bonds, None

    def _row_ladder(
        self,
        row: ViaRowGeometry,
        bonds: Sequence[_WireBond],
        design_rules: DesignRules,
        current_a: float,
    ) -> tuple[
        ViaRowSharing, dict[str, list[tuple[float, float, float, float]]], tuple[float, float]
    ]:
        """Solve the row carrying ``current_a`` as a resistive ladder.

        Stations are the barrels, both ports, every rail section break and
        every wire-bond boundary; between two stations each rail has one
        constant section -- its copper's narrowest covering width at the
        layer's foil thickness, plus any bonded wire's cross-section. Where
        a layer has no copper between two stations the rail is open there.
        Returns the sharing, the per-layer spans and the two layers' copper
        weights. Raises ``ValueError`` when a layer's foil thickness is unknown.
        """
        breaks = sorted(
            {station for station, _ in row.barrels}
            | {rail.port_mm for rail in row.rails}
            | {edge for rail in row.rails for lo, hi, _ in rail.spans for edge in (lo, hi)}
            | {edge for bond in bonds for edge in (bond.lo, bond.hi)}
        )
        # A wire-bond boundary interpolated onto the axis can land a hair
        # next to a barrel or port station: one station serves both.
        stations: list[float] = []
        for break_mm in breaks:
            if not stations or break_mm - stations[-1] > 1e-6:
                stations.append(break_mm)
        weights: list[float] = []
        spans: dict[str, list[tuple[float, float, float, float]]] = {}
        rails: list[list[RailSpan]] = []
        for rail in row.rails:
            external = self._is_external_layer(rail.layer)
            weight = self._copper_weight_oz(design_rules, external=external)
            thickness = copper_thickness_from_oz(weight)
            if thickness <= 0:
                raise ValueError(f"the copper thickness of {rail.layer} is unknown")
            weights.append(weight)
            layer_spans: list[tuple[float, float, float, float]] = []
            layer_rails: list[RailSpan] = []
            for lo, hi in zip(stations, stations[1:], strict=False):
                mid = (lo + hi) / 2.0
                widths = [w for s_lo, s_hi, w in rail.spans if s_lo - 1e-9 <= mid <= s_hi + 1e-9]
                extra = sum(
                    bond.area_mm2
                    for bond in bonds
                    if bond.layer == rail.layer and bond.lo - 1e-9 <= mid <= bond.hi + 1e-9
                )
                layer_spans.append((lo, hi, min(widths) if widths else 0.0, extra))
                layer_rails.append(
                    RailSpan(hi - lo, min(widths) if widths else 0.0, thickness, extra)
                )
            spans[rail.layer] = layer_spans
            rails.append(layer_rails)

        def index_of(station: float) -> int:
            return min(range(len(stations)), key=lambda i: abs(stations[i] - station))

        sharing = via_row_current_sharing(
            barrels=[
                (index_of(station), self._barrel.min_bore_mm(drill))
                for station, drill in row.barrels
            ],
            rail_a=rails[0],
            rail_b=rails[1],
            entry=index_of(row.rails[0].port_mm),
            exit=index_of(row.rails[1].port_mm),
            current_a=current_a,
            barrel_length_mm=row.barrel_length_mm,
            plating_mm=self._barrel.plating_mm,
        )
        return sharing, spans, (weights[0], weights[1])

    def _row_sharing_record(
        self,
        change: LayerChange,
        capacity_a: float,
        current_a: float,
        row: ViaRowGeometry,
        sharing: ViaRowSharing,
        spans: dict[str, list[tuple[float, float, float, float]]],
        weights: tuple[float, float],
        bonds: Sequence[_WireBond],
        *,
        severity: str | None = None,
    ) -> dict[str, object]:
        """Structured ``via_rows`` record for a solved multi-barrel transfer."""
        hottest = sharing.hottest
        entry, exit = row.rails
        hottest_station = row.barrels[sharing.hottest_index][0]
        over_limit = hottest.current_a > hottest.capacity_a
        record: dict[str, object] = {
            "from_layer": change.from_layer,
            "to_layer": change.to_layer,
            "via_count": change.count,
            "aggregate_capacity_a": capacity_a,
            "current_a": current_a,
            "location": list(change.position),
            "nominal_bore_mm": change.drill,
            "min_finished_bore_mm": self._barrel.min_bore_mm(change.drill),
            **self._barrel.record_fields(),
            "status": BARREL_HOTTEST_OVER_LIMIT if over_limit else "pass",
            "barrel_length_mm": row.barrel_length_mm,
            "hottest_barrel_a": hottest.current_a,
            "hottest_barrel_limit_a": hottest.capacity_a,
            "hottest_barrel_rise_c": hottest.rise_c,
            "hottest_barrel_station_mm": hottest_station,
            "hottest_barrel_location": list(row.at(hottest_station)),
            "barrels": [
                {
                    "station_mm": station,
                    "location": list(row.at(station)),
                    "drill_mm": nominal_drill,
                    "nominal_bore_mm": nominal_drill,
                    "min_finished_bore_mm": barrel.drill_mm,
                    "current_a": barrel.current_a,
                    "share": barrel.share,
                    "capacity_a": barrel.capacity_a,
                    "rise_c": barrel.rise_c,
                }
                for (station, nominal_drill), barrel in zip(
                    row.barrels, sharing.barrels, strict=True
                )
            ],
            "entry": _row_port(entry, row),
            "exit": _row_port(exit, row),
            "rails": [
                {
                    "layer": rail.layer,
                    "copper_weight_oz": weight,
                    "spans": [
                        {
                            "from_mm": lo,
                            "to_mm": hi,
                            "width_mm": width,
                            "extra_area_mm2": extra,
                        }
                        for lo, hi, width, extra in spans[rail.layer]
                    ],
                }
                for rail, weight in zip(row.rails, weights, strict=True)
            ],
            "wire_bonds": [
                {
                    "layer": bond.layer,
                    "from_mm": bond.lo,
                    "to_mm": bond.hi,
                    "gauge_awg": bond.gauge,
                }
                for bond in bonds
            ],
        }
        if over_limit and severity is not None:
            record["severity"] = severity
        return record

    def _case_row_sharing(
        self,
        change: LayerChange,
        spec: CurrentPathSpec,
        current_a: float,
        design_rules: DesignRules,
        wire_areas: Sequence[tuple[WiredLeg, float]],
    ) -> (
        tuple[
            ViaRowSharing,
            dict[str, list[tuple[float, float, float, float]]],
            tuple[float, float],
            list[_WireBond],
        ]
        | None
    ):
        """Per-barrel sharing of a transfer an operating case judges at ``current_a``.

        ``None`` when the change has no row geometry, when the case element
        covers only part of the barrel's span (its ``from_layer`` and
        ``to_layer`` are then the interval's, not the row's), or when a wire
        over the rail cannot be placed: nothing is guessed, and the
        independent pass has already noted the row for the same paths.
        """
        row = change.row
        if row is None or (change.from_layer, change.to_layer) != tuple(
            rail.layer for rail in row.rails
        ):
            return None
        bonds, limitation = self._row_wire_bonds(row, spec, wire_areas)
        if limitation is not None:
            return None
        try:
            sharing, spans, weights = self._row_ladder(row, bonds, design_rules, current_a)
        except ValueError:
            return None
        return sharing, spans, weights, bonds

    # ------------------------------------------------------------------
    # Shunt measurements (Issue #11165)
    # ------------------------------------------------------------------

    def _check_measurements(self, pcb: PCB, results: DRCResults) -> None:
        """Judge each declared shunt measurement on the declared paths.

        Every verdict of :func:`~kicad_tools.router.current_paths
        .analyze_measurements` becomes a ``path_ampacity`` finding carrying
        its ``measurement_kind``. The shunt pad's board-relative position is
        the finding's location (``None`` when the pad did not resolve), so
        a viewer can highlight the pad the claim is about. No actual or
        required value is set: a measurement finding is about topology and
        evidence, and is never an ampacity finding.
        """
        from kicad_tools.router.current_paths import analyze_measurements

        for found in analyze_measurements(pcb, self.measurements, self.specs):
            results.add(
                DRCViolation(
                    rule_id=self.rule_id,
                    severity=found.severity,
                    message=found.message,
                    location=found.location,
                    layer="",
                    items=found.items,
                    measurement_kind=found.kind,
                )
            )

    def _unresolved_violation(
        self, resolution: PathResolution, origin: tuple[float, float] = (0.0, 0.0)
    ) -> DRCViolation:
        """Report a path that could not be checked.

        ``location`` is ``None``, so the message is this finding's only
        coordinate surface: the witness is quoted at its sheet position
        (``origin`` is ``PCB.board_origin``), never board-relative (#8928).
        """
        from kicad_tools.router.current_paths import describe_witness

        spec = resolution.spec
        status = resolution.status
        reason = resolution.reason + describe_witness(resolution.witness, origin)
        if status == "ambiguous":
            reason += ". Per-member current sharing is indeterminate."
        return DRCViolation(
            rule_id=self.rule_id,
            severity="error",
            message=(
                f"Current path {spec.name!r} on net {spec.net_name!r} "
                f"({spec.source.label()} -> {spec.sink.label()}) is {status}: {reason}"
            ),
            location=None,
            layer="",
            actual_value=None,
            required_value=None,
            items=(spec.name, spec.net_name),
        )

    @staticmethod
    def _segment_midpoint(segment: Segment) -> tuple[float, float]:
        start = tuple(getattr(segment, "start", (0.0, 0.0)))
        end = tuple(getattr(segment, "end", (0.0, 0.0)))
        return (
            round((start[0] + end[0]) / 2.0, 3),
            round((start[1] + end[1]) / 2.0, 3),
        )

    @staticmethod
    def _span_midpoint(segment: Segment, t0: float, t1: float) -> tuple[float, float]:
        """Midpoint of the ``t0``..``t1`` arc stretch of ``segment``.

        Identical to :meth:`_segment_midpoint` for a full-length stretch,
        so findings that are not split keep their exact pre-#9654
        locations.
        """
        seg_len = _segment_length(segment)
        if t0 <= 1e-9 and t1 >= seg_len - 1e-9:
            return PathAmpacityRule._segment_midpoint(segment)
        start = _segment_end(segment, 0)
        end = _segment_end(segment, 1)
        f = (t0 + t1) / 2.0 / seg_len if seg_len > 1e-9 else 0.0
        return (
            round(start[0] + (end[0] - start[0]) * f, 3),
            round(start[1] + (end[1] - start[1]) * f, 3),
        )

    def _segment_credit_spans(
        self,
        spec: CurrentPathSpec,
        segment: Segment,
        layer: str,
        *,
        external: bool,
        design_rules: DesignRules,
        wire_areas: Sequence[tuple[WiredLeg, float]],
        pinch: tuple[float, float] | None = None,
    ) -> list[_CreditSpan]:
        """The judgement stretches of ``segment`` against the wired legs.

        A segment is covered by a leg when its whole centreline -- start,
        midpoint and end alike -- lies within the leg's corridor
        (:data:`~kicad_tools.validate.rules.reinforcement_incomplete
        .ANCHOR_ON_LEG_SLACK_MM` beyond the leg's half-width) on the same
        layer and net **and** it follows that leg's polyline -- both of its
        endpoints project onto distinct arc positions of it. A segment
        that merely crosses the corridor (a perpendicular or angled branch
        stub whose midpoint is inside the trunk's corridor while its far
        endpoint leaves it) does not follow the trunk and is never
        credited by the trunk's wire: of the legs that match, the one the
        segment runs along -- the smallest off-corridor deviation,
        whatever the order of ``wired_legs`` -- judges it, and bare copper
        does when no leg does. But the wire is only soldered between the
        leg's two anchors, so only the sub-span of the segment projected
        inside the leg's :attr:`WiredLeg.anchor_arc` range is credited;
        the hole-to-pad stubs outside it are judged at bare copper width
        (Issue #9654). Each credited stretch gets the wire's copper
        cross-section expressed as extra trace width at the layer's foil
        thickness, so adding it to the copper width sums the two
        sections -- exactly how ``width_for_current`` derives width from
        required area. A single bare span when no wired leg covers the
        segment. For a cap joint, the real span supplies the conductor
        direction, and only the minimum-width cross-section at ``pinch``
        is judged.
        """
        seg_len = _segment_length(segment)
        start, end = _segment_end(segment, 0), _segment_end(segment, 1)
        if seg_len <= 1e-9:
            pinch = start
        t0, t1 = 0.0, seg_len
        if pinch is not None:
            t0 = t1 = math.dist(start, pinch)
        bare = _CreditSpan(t0, t1, None, 0.0)
        midpoint = self._segment_midpoint(segment)
        # Every leg whose corridor holds the segment's whole centreline
        # and whose polyline it follows; the winner is picked below,
        # never by the order of ``wired_legs``.
        candidates: list[tuple[float, WiredLeg, float]] = []
        for leg, area_mm2 in wire_areas:
            if leg.net != spec.net_name or leg.layer != layer:
                continue
            deviation_mm = max(_dist_to_polyline(leg.points, p) for p in (start, midpoint, end))
            # The segment must lie on the leg's polyline itself (the wire
            # runs along trace centrelines), not merely inside the widest
            # copper's half-width: a narrow branch segment diverging inside
            # a wide trunk's corridor belongs to the branch, and an unwired
            # branch must never inherit the trunk's credit.
            seg_width = float(getattr(segment, "width", 0.0) or leg.width)
            if deviation_mm > min(leg.width, seg_width) / 2.0 + ANCHOR_ON_LEG_SLACK_MM:
                continue
            if leg.anchor_arc is not None or pinch is not None:
                cum = _cumulative_arc(leg.points)
                if pinch is not None and leg.anchor_arc is not None:
                    a0, a1 = sorted(leg.anchor_arc)
                    at = _arc_on_polyline(leg.points, cum, pinch)
                    if not a0 - 1e-6 <= at <= a1 + 1e-6:
                        continue
                if seg_len > 1e-9:
                    projection = abs(
                        _arc_on_polyline(leg.points, cum, end)
                        - _arc_on_polyline(leg.points, cum, start)
                    )
                    # A side-on branch does not run along the wire. At a
                    # short cap junction even an oblique crossing can fit
                    # inside the corridor: its projection is shorter than
                    # the length of the junction it would need to bridge.
                    if projection <= 1e-6 or (
                        pinch is not None and not math.isclose(projection, seg_len, abs_tol=1e-6)
                    ):
                        continue
            candidates.append((deviation_mm, leg, area_mm2))
        if not candidates:
            return [bare]
        # The leg the segment actually runs along has the smallest
        # off-corridor deviation (about 0 when it follows the polyline);
        # ties break on the leg's own geometry, so the pick -- and the
        # verdict -- never depends on the order of ``wired_legs``.
        _, leg, area_mm2 = min(
            candidates,
            key=lambda c: (
                c[0],
                c[1].points,
                c[1].anchor_arc or (),
                c[1].width,
                c[1].gauge,
            ),
        )
        thickness_mm = copper_thickness_from_oz(
            self._copper_weight_oz(design_rules, external=external)
        )
        if thickness_mm <= 0:
            return [bare]
        credit_mm = area_mm2 / thickness_mm
        full = _CreditSpan(t0, t1, leg, credit_mm)
        if leg.anchor_arc is None or pinch is not None:
            return [full]
        a0, a1 = sorted(leg.anchor_arc)
        cum = _cumulative_arc(leg.points)
        t_start = _arc_on_polyline(leg.points, cum, start)
        t_end = _arc_on_polyline(leg.points, cum, end)
        lo, hi = (t_start, t_end) if t_start < t_end else (t_end, t_start)
        c0, c1 = max(lo, a0), min(hi, a1)
        if c1 - c0 <= 1e-6:  # no overlap with the wired span: bare copper
            return [bare]
        if lo >= a0 - 1e-6 and hi <= a1 + 1e-6:  # fully between the anchors
            return [full]

        def frac(u: float) -> float:
            return min(1.0, max(0.0, (u - t_start) / (t_end - t_start)))

        spans: list[_CreditSpan] = []
        for u_from, u_to in ((lo, c0), (c1, hi)):
            f0, f1 = sorted((frac(u_from), frac(u_to)))
            if f1 - f0 > 1e-6:
                spans.append(_CreditSpan(f0 * seg_len, f1 * seg_len, None, 0.0))
        spans.append(_CreditSpan(frac(c0) * seg_len, frac(c1) * seg_len, leg, credit_mm))
        spans.sort()
        return spans

    @staticmethod
    def _copper_weight_oz(design_rules: DesignRules, *, external: bool) -> float:
        return design_rules.outer_copper_oz if external else design_rules.inner_copper_oz

    def _underwidth_violation(
        self,
        *,
        spec: CurrentPathSpec,
        thermal: ThermalDesignCurrent,
        segment: Segment,
        layer: str,
        external: bool,
        actual_width_mm: float,
        effective_width_mm: float,
        required_width_mm: float,
        design_rules: DesignRules,
        credit_leg: WiredLeg | None = None,
        net_has_wired_leg: bool = False,
        location: tuple[float, float] | None = None,
        role: str = "",
        margin_status: str = MARGIN_NOMINAL_SHORTFALL,
        derated_width_mm: float | None = None,
        tolerance: TraceWidthTolerance | None = None,
    ) -> DRCViolation:
        """A segment below its IPC-2221 floor, nominally or at the finished bound.

        ``role`` names the copper's part in a proved branch check (Issue
        #10799) -- ``"rail arm 2 "`` or ``"spur "`` -- so an undersized arm is
        reported as that arm; empty for every other path.

        ``margin_status`` says which (Issue #10803): the artwork itself is
        too narrow, or it passes nominally and only the finished-width lower
        bound ``derated_width_mm`` -- given by ``tolerance`` -- misses. A
        nominal shortfall still names the derated width when a tolerance is
        active, so both figures are always read together.
        """
        layer_class = "external" if external else "internal"
        copper_weight_oz = self._copper_weight_oz(design_rules, external=external)
        if location is None:
            location = self._segment_midpoint(segment)
        loc_x, loc_y = location
        head = (
            f"Current path {spec.name!r} ({spec.source.label()} -> "
            f"{spec.sink.label()}) {role}trace on {layer}"
        )

        if credit_leg is not None:
            width_clause = (
                f"width {actual_width_mm:.3f}mm + {credit_leg.gauge} AWG wire "
                f"= {effective_width_mm:.3f}mm effective"
            )
            actual_value: float | None = effective_width_mm
        else:
            width_clause = f"width {actual_width_mm:.3f}mm"
            actual_value = actual_width_mm
            if net_has_wired_leg:
                # This stretch is judged at bare copper on a net whose wire
                # legs exist elsewhere: say which stretch failed (#9648).
                width_clause += "; this stretch is not covered by a wire leg"

        if margin_status == MARGIN_FINISHED_WIDTH_SHORTFALL:
            derated_clause = f"derated to {derated_width_mm:.3f}mm"
            if credit_leg is not None:
                derated_clause += " effective (wire credit added un-derated)"
            message = (
                f"{head} passes nominal artwork width but fails at the finished-width "
                f"lower bound for {thermal.description}: {width_clause}, requires "
                f"{required_width_mm:.3f}mm (IPC-2221, {copper_weight_oz:g}oz {layer_class}); "
                f"{derated_clause} by "
                f"{tolerance.describe() if tolerance is not None else 'the active tolerance'}"
            )
            actual_value = derated_width_mm
        else:
            message = (
                f"{head} too narrow for {thermal.description}: {width_clause}, requires "
                f"{required_width_mm:.3f}mm (IPC-2221, {copper_weight_oz}oz {layer_class})"
            )
            if tolerance is not None and derated_width_mm is not None:
                message += f"; finished width {derated_width_mm:.3f}mm after {tolerance.describe()}"
        return DRCViolation(
            rule_id=self.rule_id,
            severity="error",
            message=message,
            location=(loc_x, loc_y),
            layer=layer,
            actual_value=actual_value,
            required_value=required_width_mm,
            items=(spec.name, spec.net_name),
            margin_status=margin_status,
        )

    def _branch_proof_notice(
        self, spec: CurrentPathSpec, thermal: ThermalDesignCurrent, branch: BranchProof
    ) -> DRCViolation:
        """Say how a conservatively checked tap was judged (Issue #10799).

        ``info`` severity: the author opted into the branch check, so nothing
        is assumed on their behalf. But a path that resolves only through it
        reads like a unique route in a summary, so the finding states the
        takeoff's location and that every arm and the spur were judged alone
        at the full declared current -- never a divided current or a summed
        width. ``layer`` stays empty, like every path-level finding: keyed on
        the takeoff's layer, a waiver meant for this notice would also name
        an undersized spur on that same layer.
        """
        return DRCViolation(
            rule_id=self.rule_id,
            severity="info",
            message=(
                f"Current path {spec.name!r} ({spec.source.label()} -> "
                f"{spec.sink.label()}) is checked branch by branch from the takeoff on "
                f"{branch.takeoff_layer}: {len(branch.arm_spans)} rail arm(s) to it and the "
                f"unique spur beyond it are each judged alone at {thermal.description}; "
                f"no current is divided among the arms and no widths are summed"
            ),
            location=(round(branch.takeoff[0], 3), round(branch.takeoff[1], 3)),
            layer="",
            actual_value=None,
            required_value=None,
            items=(spec.name, spec.net_name),
        )

    def _fusing_violation(
        self,
        *,
        spec: CurrentPathSpec,
        segment: Segment,
        layer: str,
        external: bool,
        nominal_width_mm: float,
        finished_width_mm: float,
        design_rules: DesignRules,
        credit_leg: WiredLeg | None = None,
        location: tuple[float, float] | None = None,
    ) -> DRCViolation | None:
        """Onderdonk adiabatic fusing check for one segment of a pulsed path.

        Returns ``None`` when the path declares no pulse duration (the
        check cannot be performed -- reported once per path by
        :meth:`_unchecked_fusing_violation` instead), or when the segment
        survives the declared pulse. The finished width includes any buttress
        wire at its full equivalent section (Issue #9648).
        """
        if spec.pulsed_a is None or spec.pulse_duration_s is None:
            return None
        if nominal_width_mm <= 0:
            return None

        copper_weight_oz = self._copper_weight_oz(design_rules, external=external)
        fusing_a = 0.0
        if finished_width_mm > 0:
            fusing_a = adiabatic_fusing_current(
                finished_width_mm,
                copper_weight_oz=copper_weight_oz,
                duration_s=spec.pulse_duration_s,
            )
        if spec.pulsed_a < fusing_a:
            return None

        if credit_leg is not None:
            section_clause = (
                f"{finished_width_mm:.3f}mm effective of {copper_weight_oz}oz copper "
                f"+ {credit_leg.gauge} AWG wire"
            )
        else:
            section_clause = f"{finished_width_mm:.3f}mm of {copper_weight_oz}oz copper"

        if finished_width_mm < nominal_width_mm:
            section_clause += (
                f" at minimum finished width ({nominal_width_mm:.3f}mm nominal effective)"
            )

        if location is None:
            location = self._segment_midpoint(segment)
        loc_x, loc_y = location
        return DRCViolation(
            rule_id=self.rule_id,
            severity="error",
            message=(
                f"Current path {spec.name!r} ({spec.source.label()} -> "
                f"{spec.sink.label()}) trace on {layer} would fuse: declared "
                f"{spec.pulsed_a:.4g}A pulse for {spec.pulse_duration_s:.4g}s meets or "
                f"exceeds the {fusing_a:.4g}A adiabatic fusing current of "
                f"{section_clause} (Onderdonk)"
            ),
            location=(loc_x, loc_y),
            layer=layer,
            actual_value=spec.pulsed_a,
            required_value=fusing_a,
            items=(spec.name, spec.net_name),
        )

    def _unchecked_fusing_violation(self, spec: CurrentPathSpec) -> DRCViolation:
        """A pulsed path with no declared duration leaves fusing unchecked.

        A warning, not an error: the declaration is legal and the thermal
        check still ran. But an unmodeled destruction mode must be visible
        -- the same reason uncovered copper is reported rather than waived.
        """
        return DRCViolation(
            rule_id=self.rule_id,
            severity="warning",
            message=(
                f"Current path {spec.name!r} on net {spec.net_name!r} declares a "
                f"{spec.pulsed_a:.4g}A pulse but no 'pulse_duration_s' -- adiabatic "
                f"fusing survivability was NOT checked for this branch"
            ),
            location=None,
            layer="",
            actual_value=None,
            required_value=None,
            items=(spec.name, spec.net_name),
        )

    def _assumption_notice(
        self, spec: CurrentPathSpec, thermal: ThermalDesignCurrent
    ) -> DRCViolation:
        """Disclose a waveform assumption the declaration did not supply.

        ``info`` severity: the substitution is conservative, so it never
        fails the gate -- but a reader must be able to see *why* a branch
        is being sized at its peak rather than assume a duty cycle was
        taken into account.
        """
        return DRCViolation(
            rule_id=self.rule_id,
            severity="info",
            message=(
                f"Current path {spec.name!r} on net {spec.net_name!r} sized at "
                f"{thermal.description}: {thermal.assumption}"
            ),
            location=None,
            layer="",
            actual_value=None,
            required_value=None,
            items=(spec.name, spec.net_name),
        )

    def _uncovered_violation(self, net_name: str, segment: Segment) -> DRCViolation:
        loc_x, loc_y = self._segment_midpoint(segment)
        layer = getattr(segment, "layer", "F.Cu")

        return DRCViolation(
            rule_id=self.rule_id,
            severity="warning",
            message=(
                f"Net {net_name!r} has declared current path(s) but this segment on "
                f"{layer} is not covered by any resolved path -- unmodeled/unverified "
                f"current-carrying copper"
            ),
            location=(loc_x, loc_y),
            layer=layer,
            actual_value=None,
            required_value=None,
            items=(net_name,),
        )

    def _unmodeled_copper_violation(self, net_name: str, item: UnmodeledCopper) -> DRCViolation:
        """One same-net arc/pour object :func:`resolve_current_path` never models.

        A warning, not an error: the ``ambiguous`` status this copper
        already forces onto every declared path on the net is the error
        (via :meth:`_unresolved_violation`). This finding's job is only to
        name the specific object responsible, since the status alone does
        not say *why* a branch that used to resolve cleanly no longer does.
        """
        return DRCViolation(
            rule_id=self.rule_id,
            severity="warning",
            message=(
                f"Net {net_name!r} has declared current path(s) but carries a same-net "
                f"{item.kind} on {item.layer} that is not modeled by the declared-path "
                "graph -- it may form a parallel return path around a declared branch"
            ),
            location=item.location,
            layer=item.layer,
            actual_value=None,
            required_value=None,
            items=(net_name,),
        )
