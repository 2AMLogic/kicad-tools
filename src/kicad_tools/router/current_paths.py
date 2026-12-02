"""Branch-specific current-path intent declarations (Issue #4980).

A net's copper is not always electrically homogeneous. A single net can
carry a high-current force/trunk path (e.g. a 15 A mains conductor or a
3 A output rail) *and* one or more low-current sense/measurement/feedback
taps that share the same electrical net but must never be treated as
carrying the trunk's current, and must never be silently bridged or
reinforced together with it (a Kelvin four-terminal shunt is the sharpest
example: the force pads and the sense pads sit on the *same* net, but a
copper bridge or a shared reinforcement path between them defeats the
measurement).

Today's whole-net model -- :attr:`kicad_tools.router.rules.NetClassRouting
.target_ampacity` / ``trace_width`` / ``neck_trace_width`` -- applies
uniformly to *every* segment of a net. This module adds an orthogonal,
declarative model scoped to a physical copper branch rather than a whole
net: a :class:`CurrentPathSpec` names two stable ``RefDes.pad`` endpoints,
a continuous (and optionally pulsed) current, and whether the branch is
eligible for buttress-wire reinforcement.

A pulsed branch is not just "a bigger number". A declared ``pulsed_a``
(optionally with a ``duty_cycle`` and a ``pulse_duration_s``) drives two
*different* checks, because a repetitive pulse can fail copper two ways:

* **Thermally**, over many periods -- governed by the waveform's RMS
  current, not its peak (I**2 heating), via
  :meth:`CurrentPathSpec.thermal_design_current` ->
  :func:`~kicad_tools.physics.ampacity.width_for_current`. A 30 A strobe
  at 10% duty heats copper like ~9.5 A, so sizing it at 30 A wastes a
  board and sizing it at its 1 A average burns one.
* **Adiabatically**, within a single pulse -- governed by the peak and the
  pulse duration, via
  :func:`~kicad_tools.physics.ampacity.adiabatic_fusing_current`. An
  inrush event far shorter than any thermal time constant can still melt
  a trace the RMS check calls comfortable.

Both assumptions are *declared*, never inferred, and both are reported
when they cannot be applied: a pulse with no duty cycle is sized at its
peak (conservative) **and says so**, and a pulse with no duration leaves
the fusing mode explicitly unchecked rather than silently passing.

Three things this module deliberately does NOT do, by design:

* **Infer branch currents from net topology.** A path is only ever what a
  human declared -- there is no heuristic that looks at connectivity and
  guesses "this must be the high-current branch". The issue is explicit
  that inferring unique branch currents from net connectivity alone is
  unsafe when loops, parallel routes, or multiple operating modes make the
  split ambiguous.
* **Silently fall back to whole-net ampacity when a declared path fails to
  resolve.** :func:`resolve_current_path` reports an explicit
  ``"unresolved"`` (endpoint moved/removed/off-net) or ``"ambiguous"``
  (the net's copper contains a loop reachable from the declared endpoints,
  so a single linear path cannot represent how current actually splits)
  status. Consumers (the ampacity DRC rule, the reinforcement pass) must
  treat both as "do not trust a single-path result here" -- never as
  "skip the check".
* **Silently waive copper that no declared path covers.** :func:`audit_
  current_paths` reports every net segment not covered by any resolved
  path as *uncovered*, so an audit can show unmodeled branches rather than
  hiding them.

Endpoint attachment is by pad **extent**, not by an exact pad-center hit
(:func:`_pad_covers`): a router may terminate a trace
anywhere inside a pad's copper, and a wide power pad is routinely entered
by several stubs at once, all shorted by the pad itself. Binding on an
exact center match instead reported such boards ``unresolved`` -- a *false*
fail-closed, which is not conservative at all: it teaches users to delete
declarations, and a deleted declaration is exactly the silent pass this
module exists to prevent. Copper outside the pad extent still never
attaches, so the fail-closed direction is preserved where it is real.

The declared-path graph is layer-aware. Only real same-net via spans or
plated multilayer pad copper establish layer changes. Via/track centerline
contacts and same-layer endpoint/interior contacts split graph edges, and
shared collinear intervals take their widest physical stroke. An exposed
tail contributes only the spans the declared path traverses. Pad-internal convex copper is normalized before
whole-component cycle detection. A bounded endpoint-pad fanout can be contracted
only after proving parallel straight stubs, actual same-net outer-layer via
barrels, and one straight receiving trunk. Stub length and via span must not
exceed the endpoint pad diagonal. Every original member remains in the resolved
segment evidence and is checked at the declaration's full current; no I/N or
summed-width assumption is made. The proof permits one or more receiving exits proved to terminate at real
pads through acyclic copper. A Kelvin sense tap -- acyclic copper strictly
narrower than the widest endpoint arm that ends only at pads of other
footprints -- is set aside from the fanout judgement and reported in
``PathResolution.sense_taps``, never as force copper. Thin same-layer cycles
attached through one junction are located in ``PathResolution.off_path_loops``. Other cycles and
unproved endpoint via fanouts remain explicitly ambiguous.

Unsupported custom/trapezoid pads, repeated physical pad numbers, and copper
on absent stackup layers make the declaration unresolved. Supported pad
extents are circles, rectangles, capsules (oval), and rounded rectangles.
Width-only copper overlaps and pad-interior contacts without a track/via
node are outside this bounded centerline model; a resolved result is not a
native connectivity or ampacity claim. These contacts require a separate
physical geometry model. Routed arcs and non-keepout same-net zones/pours
are not folded into the graph either, but they are not silently ignored:
:func:`unmodeled_copper` inventories them, and :func:`resolve_current_path`
reports ``"ambiguous"`` -- naming the copper -- for any declared branch
whose net carries one, because either can form a parallel return path this
bounded model cannot see and rule out.

Mid-path via groups also use the shared physical copper-contact graph to
check whether their two bars remain connected after removing the barrels.
This detects bypasses through width-only contacts anywhere on their feeders.
At a declared terminal, a feed whose stroke reaches a parallel rail outside
the land also has an indeterminate split, even when pad contraction puts
both tracks at the same junction.
Partial reinforcement also checks each piece of a candidate track between
physical junctions for a return around that piece.

A low-current voltage probe tapping a verified doubled power rail is the one
loop a declaration may opt into (Issue #10799). With
``"branch_check": "conservative"`` the resolver finds the takeoff -- the
trunk junction where the unique spur begins -- and
proves the tap arm by arm instead of refusing it as ``"ambiguous"``: exactly
one spur must leave the takeoff to the sink, the trunk must reduce to proved
parallel groups once that spur is set aside, and every rail arm from the
source to the takeoff is then listed in :attr:`PathResolution.branch_proof`.
The consumer judges each arm and the spur **alone** at the declaration's full
current -- it never divides the current among the arms or sums their widths
-- and the force path's own declaration keeps its own verdict, pulse rating
included. An ambiguous takeoff, a spur that is not unique, or a trunk that
does not reduce stays ``"ambiguous"`` and says which one it was.

Consumers:

* :class:`kicad_tools.validate.rules.path_ampacity.PathAmpacityRule` --
  per-path IPC-2221 width check + unresolved/ambiguous/uncovered
  reporting (the "independent final-copper audit"), wired into
  :meth:`kicad_tools.validate.checker.DRCChecker.check_path_ampacity` and
  reachable from ``kct check --current-paths`` (Issue #5124).
* :func:`kicad_tools.pcb.reinforce.reinforce_net` -- an optional
  ``current_paths`` argument gates which chained runs are eligible for
  buttress-wire anchoring, so a declared sense/measurement branch is never
  silently reinforced (or bridged to the force path) even when
  ``all_runs=True`` would otherwise anchor it.
* :func:`kicad_tools.cli.route_cmd.run_post_route_drc` -- ``kct route
  --current-paths`` loads the same sidecar, runs the per-branch check in the
  post-route DRC, and **re-emits** the declarations as a
  ``current_paths.json`` sidecar next to the routed board
  (:func:`kicad_tools.cli.route_cmd._write_current_paths_sidecar`).  That
  re-emission is what makes route-time intent and the later independent
  final-copper audit read *identical* declarations: a subsequent bare
  ``kct check`` auto-discovers the routed board's sidecar rather than
  silently running with ``path_ampacity`` inactive, so any disagreement
  between the two is a real copper difference and never a difference in
  what was declared.

Deliberately NOT a consumer (yet): ``router/pathfinder.py``'s route-time
trace-width selection. Issue #5124 Acceptance Criterion 1 offers an
explicit escape valve -- "OR a documented decision that width selection
stays declarative-only ... rather than route-time-enforced, with
rationale" -- and this module takes that path, for two reasons:

1. **Precedent already exists.** :attr:`~kicad_tools.router.rules
   .NetClassRouting.target_ampacity` is the closest existing analogue (a
   declared current a net class must support) and it does NOT feed the
   pathfinder's A* trace-width choice either -- it only hard-avoids
   inner-plane layers and drives ``.kicad_dru`` generation. Route-time
   width stays governed by the coarser ``NetClassRouting.trace_width``
   scalar; ``target_ampacity`` is checked post-route
   (:meth:`~kicad_tools.validate.checker.DRCChecker.check_ampacity`).
   ``CurrentPathSpec`` follows the same declarative/checked-post-route
   split its whole-net sibling already established.
2. **The router's net decomposition would make edge-matching an
   unreliable, misleading mechanism.** ``Router.route()`` and its
   siblings route one pad-to-pad edge at a time
   (``start: Pad, end: Pad``); a multi-terminal net (any T-network with
   a trunk plus one or more sense taps) is decomposed into a spanning
   tree of such edges by the router's own topology choice, which is not
   guaranteed to reproduce a declared spec's exact ``source``/``sink``
   pad pair as a single routed edge. Route-time width selection keyed on
   an exact edge match would silently no-op on precisely the multi-tap
   topologies this issue exists to model (Kelvin shunts, sense taps),
   while *looking* like route-time enforcement -- worse than being
   honestly declarative.

The post-route :class:`PathAmpacityRule` audit remains authoritative: it
re-derives each declared path's actual copper from the finished board via
:func:`resolve_current_path` (graph BFS over real routed segments), so it
catches a narrow trunk regardless of which edges the router chose. A
future increment could add route-time width *hints* for the common case
where a spec's endpoints DO match a single routed edge, without changing
this module's contract -- tracked under Issue #5124.

Sidecar format (mirrors the ``net_class_map.json`` convention already
established for :class:`~kicad_tools.router.rules.NetClassRouting`)::

    {
      "paths": [
        {
          "name": "AC_NEUTRAL_TRUNK",
          "net": "/AC_NEUTRAL",
          "source": {"ref": "J1", "pad": "2"},
          "sink": {"ref": "J2", "pad": "2"},
          "continuous_a": 15.0,
          "pulsed_a": null,
          "reinforcement_eligible": true,
          "notes": "15A mains neutral force path"
        },
        {
          "name": "AC_NEUTRAL_ZC_SENSE",
          "net": "/AC_NEUTRAL",
          "source": {"ref": "J1", "pad": "2"},
          "sink": {"ref": "U3", "pad": "3"},
          "continuous_a": 0.01,
          "reinforcement_eligible": false,
          "notes": "INA181 sense input -- must not be reinforced"
        },
        {
          "name": "VOUT_INRUSH",
          "net": "/VOUT_PRE",
          "source": {"ref": "L1", "pad": "2"},
          "sink": {"ref": "RSH1", "pad": "1"},
          "continuous_a": 3.0,
          "pulsed_a": 18.0,
          "duty_cycle": 0.08,
          "pulse_duration_s": 0.002,
          "reinforcement_eligible": true,
          "notes": "3A steady output, 18A capacitor inrush at hot-plug"
        }
      ]
    }

``pulsed_a`` / ``duty_cycle`` / ``pulse_duration_s`` are all optional and
default to ``null``; omitting them leaves the branch a purely continuous
declaration whose checks are byte-identical to before they existed.
Declaring ``duty_cycle`` or ``pulse_duration_s`` *without* ``pulsed_a``,
or a ``pulsed_a`` below ``continuous_a``, is rejected at load time -- a
half-declared waveform reads like modeled intent while leaving the
consumer to guess. ``branch_check`` is optional as well: ``"conservative"``
is its one accepted value, and anything else is rejected the same way.

A path may also carry ``reinforcement_anchors`` (Issue #11290): finished
holes the project declares as its wire's anchors in place of the one
slip-fit drill ``kct pcb reinforce`` generates. Each entry names a
component pad (``ref``/``pad``) or a via (``at``, a sheet ``[x, y]``) and
the ``finished_hole_mm: [min, max]`` interval the supplier holds it to::

    {
      "name": "BATT_TRUNK",
      "net": "/BATT",
      "source": {"ref": "J1", "pad": "1"},
      "sink": {"ref": "J2", "pad": "1"},
      "continuous_a": 20.0,
      "reinforcement_eligible": true,
      "reinforcement_anchors": [
        {"ref": "J1", "pad": "1", "finished_hole_mm": [1.52, 1.73],
         "max_hole_gap_mm": 0.45},
        {"ref": "J2", "pad": "1", "finished_hole_mm": [1.52, 1.73],
         "max_hole_gap_mm": 0.45}
      ]
    }

``max_hole_gap_mm`` is the largest finished-hole-minus-wire gap allowed at
the interval's maximum; absent, the generated anchor's slip-fit gap stands,
so an oversized hole does not pass unless the project allows it.
``hole_control`` names what holds the diameter: ``"component_pad"`` (the
default, a fabricator's pad-hole tolerance) or ``"supplier_agreement"``
with the ``agreement`` that names it -- the only control a via may be
declared with, since a fabricator may otherwise resize a via.

A bare JSON list of path objects (no ``"paths"`` wrapper) is also
accepted.

Operating loops (Issue #11176)
------------------------------

A load's return often leaves the board: two PCB spans on different nets,
joined by a harness wire. No net matching recovers that topology, so the
object form takes an optional top-level ``"loops"`` list. An
:class:`OperatingLoop` states one waveform and the chain of sections it
flows through -- declared paths crossed in a ``direction``, and named
:class:`ExternalConductor` records with two endpoints each -- plus where the
return divides::

    {
      "paths": [...],
      "loops": [
        {
          "name": "OUTLET",
          "continuous_a": 15.1, "pulsed_a": 45.0,
          "duty_cycle": 0.2, "pulse_duration_s": 0.0005,
          "forward": [{"path": "OUTLET_LINE", "direction": "forward"}],
          "return": [
            {"path": "RET_OUT", "direction": "forward"},
            {"conductor": "NEUTRAL_HARNESS"},
            {"path": "RET_MAIN", "direction": "forward"}
          ],
          "division": {"at": {"ref": "J1", "pad": "2"},
                       "branches": ["GEN_NEUTRAL", "STORE_NEUTRAL"]},
          "conductors": [
            {"name": "NEUTRAL_HARNESS",
             "from": {"ref": "J2", "pad": "4"}, "to": {"ref": "J1", "pad": "4"},
             "rating_a": 60.0}
          ]
        }
      ]
    }

Every record is strict: a key it does not define is a declaration error at
load, never ignored -- a silently dropped record is exactly how an
understated return passed. A conductor without ``rating_a`` is legal and is
reported as *unqualified* by the check.

The object form also carries optional ``cases`` (Issue #10361),
``trace_width_tolerance`` (Issue #10803), ``barrel_plating``
(Issue #11476) and ``measurements``
(Issue #11165) sections; a sidecar without them parses, audits and
re-emits exactly as before they existed. A ``measurements`` entry says
what a shunt and its sense amplifier are declared to measure -- the
*total* current through a force pad, or one named *branch* alone -- and
:func:`analyze_measurements` reports what that claim rests on: another
declared branch reaching the same pad with no exclusive operating state
declared for it is a topological ambiguity, an ``exclusive_with`` entry
without a justification or aimed at a path that does not reach the pad is
missing evidence, and a ``total`` simply lists its expected contributors.
Nothing is inferred: polarity and operating state are the project's to
declare, and no measurement finding is ever a trace ampacity finding.
"""

from __future__ import annotations

import json
import math
from collections import deque
from dataclasses import dataclass, field, replace
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, cast

from kicad_tools.core.geometry import point_to_segment_distance, segments_intersect
from kicad_tools.core.layers import COPPER_LAYER_ORDER, via_spans_layer
from kicad_tools.geometry.copper import (
    collinear_interval_overlap,
    collinear_overlap_length,
    extends_collinear,
    padstack_is_modeled,
    padstack_layer_pads,
)
from kicad_tools.manufacturers.base import BarrelPlatingSpec, TraceWidthTolerance
from kicad_tools.physics.ampacity import VIA_PLATING_THICKNESS_MM, via_barrel_current_capacity
from kicad_tools.router.pad_geometry import routing_pad_chamfer

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Sequence

    from shapely.geometry.base import BaseGeometry  # type: ignore[import-untyped]

    from kicad_tools.analysis.trace_length import PhysicalPathSegments
    from kicad_tools.manufacturers import DesignRules
    from kicad_tools.schema.pcb import PCB, Footprint, Net, Pad, Segment, Via, Zone
    from kicad_tools.sexp.parser import SExp
    from kicad_tools.validate.copper_contact import CopperContactGraph, CopperItem

__all__ = [
    "BRANCH_CHECK_CONSERVATIVE",
    "CURRENT_PATHS_SIDECAR_BASENAME",
    "LOOP_DIRECTION_FORWARD",
    "LOOP_DIRECTION_REVERSE",
    "EXCLUSIVE_STATE_DECLARED",
    "HOLE_CONTROLS",
    "HOLE_CONTROL_COMPONENT_PAD",
    "HOLE_CONTROL_SUPPLIER_AGREEMENT",
    "MEASUREMENT_BRANCH",
    "MEASUREMENT_TOTAL",
    "MEASUREMENT_UNEVALUABLE",
    "MISSING_OPERATING_STATE_EVIDENCE",
    "SHARED_SHUNT_AMBIGUITY",
    "THERMAL_BASIS_CONTINUOUS",
    "THERMAL_BASIS_PEAK_AS_CONTINUOUS",
    "THERMAL_BASIS_RMS",
    "TOTAL_CURRENT",
    "BranchProof",
    "CurrentPathAudit",
    "CurrentPathSidecar",
    "CurrentPathSpec",
    "ExternalConductor",
    "LayerChange",
    "LoopDivision",
    "LoopSection",
    "MinimumWidth",
    "ExclusiveWith",
    "MeasurementFinding",
    "MeasurementSpec",
    "OperatingCase",
    "OperatingLoop",
    "PathEndpoint",
    "PathResolution",
    "ReinforcementAnchorSpec",
    "ReinforcementPathResolutions",
    "ResolvedEndpoint",
    "ThermalDesignCurrent",
    "TraceWidthToleranceOverrides",
    "UnmodeledCopper",
    "ViaRowGeometry",
    "ViaRowRail",
    "analyze_measurements",
    "audit_current_paths",
    "current_paths_sidecar_candidates",
    "describe_witness",
    "discover_current_paths_sidecar",
    "dump_current_path_specs",
    "load_current_path_specs",
    "parse_current_path_specs",
    "reinforcement_eligible_segment_ids",
    "reinforcement_path_resolutions",
    "resolve_current_path",
    "thermal_design_current_for",
    "unmodeled_copper",
    "witness_text",
]

# Coordinate rounding for graph-node identity. Matches the tolerance
# ``pcb/reinforce.py::_chain_polylines`` already uses to re-match router
# segments back to schema segments.
_COORD_DECIMALS = 6

# Rounding for :attr:`MinimumWidth.position`, matching the 4 decimals
# ``_layer_changes`` already rounds :attr:`LayerChange.position` to.
# Coarser than node identity on purpose: a reported position is a figure a
# human reads off a board, not a graph key.
_POSITION_DECIMALS = 4

# Slack on pad-extent containment (:func:`_pad_covers`), in mm. Absorbs
# floating-point error in the pad-center/rotation transform only -- it is far
# below any manufacturable feature, so it never turns "near the pad" into "on
# the pad".
_PAD_EPS = 1e-6
# A via centre and the track end that lands on it can be quantised apart by
# the PCB file's coordinate grid (board 05 PHASE_A: In2.Cu end at x=20.9375
# vs via at x=20.938, 0.35 um off).  KiCad connects a track that ends inside
# the via's copper, so a sub-micron centre offset is a real contact.  Kept at
# 1 um, far below any annular ring, so it never bridges genuinely separate
# copper (Issue #7210).
_VIA_CENTRE_EPS = 1e-3

# Same-layer branches of a parallel group must overlap by more than this
# (mm) to merge into one conductor (issue #9542). At exactly half the summed
# widths of centreline offset the two tracks touch along one line with no
# shared area -- current sharing across a tangency is no better established
# than across a gap, so that boundary stays ambiguous like a gap. Floating
# point alone must not flip the verdict either way.
_SAME_LAYER_OVERLAP_EPS = 1e-6


# Which waveform assumption produced a path's thermal design current
# (:meth:`CurrentPathSpec.thermal_design_current`). Reported verbatim in
# audit output and DRC messages so the assumption is never invisible.
THERMAL_BASIS_CONTINUOUS = "continuous"
THERMAL_BASIS_RMS = "rms"
THERMAL_BASIS_PEAK_AS_CONTINUOUS = "peak-as-continuous"


def _optional_number(data: dict[str, object], key: str, where: str) -> float | None:
    """Read an optional numeric field, rejecting a non-numeric value.

    ``None``/absent means "not declared"; anything present but non-numeric
    is a declaration error rather than something to coerce or ignore.
    ``where`` names the record kind and name (``operating loop 'X'``) so the
    message points at the right declaration.
    """
    value = data.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{where} has non-numeric {key!r}")
    return float(value)


def thermal_design_current_for(
    continuous_a: float, pulsed_a: float | None, duty_cycle: float | None
) -> ThermalDesignCurrent:
    """The current the IPC-2221 continuous width check runs at for a waveform.

    Shared by :meth:`CurrentPathSpec.thermal_design_current` and
    :meth:`OperatingLoop.thermal_design_current`, so a loop's sections and a
    path declaring the same waveform are sized identically (Issue #11176):

    * **No pulse declared** -> ``continuous_a`` itself.
    * **Pulse + duty cycle** -> the waveform's RMS current, with
      ``continuous_a`` as the between-pulse baseline. Correct for I**2
      heating, and never below ``continuous_a`` because ``pulsed_a >=
      continuous_a`` is enforced where the waveform is declared.
    * **Pulse, no duty cycle** -> the peak, treated as continuous, with the
      assumption stated (:attr:`ThermalDesignCurrent.assumption`).
    """
    if pulsed_a is None:
        return ThermalDesignCurrent(
            current_a=continuous_a,
            basis=THERMAL_BASIS_CONTINUOUS,
            description=f"{continuous_a:.4g}A continuous",
            assumption="",
        )

    from kicad_tools.physics.ampacity import rms_current_for_duty_cycle

    if duty_cycle is not None:
        rms_a = rms_current_for_duty_cycle(pulsed_a, duty_cycle, baseline_a=continuous_a)
        return ThermalDesignCurrent(
            current_a=max(rms_a, continuous_a),
            basis=THERMAL_BASIS_RMS,
            description=(
                f"{rms_a:.4g}A RMS ({pulsed_a:.4g}A peak at "
                f"{duty_cycle * 100:.4g}% duty over {continuous_a:.4g}A continuous)"
            ),
            assumption="",
        )

    return ThermalDesignCurrent(
        current_a=max(pulsed_a, continuous_a),
        basis=THERMAL_BASIS_PEAK_AS_CONTINUOUS,
        description=f"{pulsed_a:.4g}A peak treated as continuous",
        assumption=(
            "no 'duty_cycle' declared, so the pulsed current cannot be reduced to "
            "an RMS equivalent; the peak is sized as if it were continuous "
            "(conservative)"
        ),
    )


def _validate_waveform(
    where: str,
    continuous_a: float,
    pulsed_a: float | None,
    duty_cycle: float | None,
    pulse_duration_s: float | None,
) -> None:
    """Reject an incoherent waveform at construction (fail closed).

    A half-declared waveform is worse than no waveform at all: it looks like
    modeled intent while leaving the consumer to guess. Every combination
    below is a *declaration* error the author can fix, not a board
    condition, so it is raised rather than reported as a DRC finding.
    Shared by :class:`CurrentPathSpec` and :class:`OperatingLoop`.
    """
    if continuous_a <= 0:
        raise ValueError(f"{where}: 'continuous_a' must be positive, got {continuous_a}")
    if pulsed_a is not None:
        if pulsed_a <= 0:
            raise ValueError(f"{where}: 'pulsed_a' must be positive, got {pulsed_a}")
        if pulsed_a < continuous_a:
            raise ValueError(
                f"{where}: 'pulsed_a' ({pulsed_a}) is below 'continuous_a' "
                f"({continuous_a}); a peak below the steady current is a declaration "
                f"mistake, not a relaxation"
            )
    if duty_cycle is not None:
        if pulsed_a is None:
            raise ValueError(
                f"{where}: 'duty_cycle' declared without 'pulsed_a' -- a duty cycle "
                f"describes a pulse that was never declared"
            )
        if not 0.0 < duty_cycle <= 1.0:
            raise ValueError(f"{where}: 'duty_cycle' must be in (0, 1], got {duty_cycle}")
    if pulse_duration_s is not None:
        if pulsed_a is None:
            raise ValueError(
                f"{where}: 'pulse_duration_s' declared without 'pulsed_a' -- a pulse "
                f"duration describes a pulse that was never declared"
            )
        if pulse_duration_s <= 0:
            raise ValueError(
                f"{where}: 'pulse_duration_s' must be positive, got {pulse_duration_s}"
            )


#: Allowed ``branch_check`` values of a :class:`CurrentPathSpec` (Issue #10799).
#: ``"conservative"`` proves a low-current tap on a verified doubled trunk
#: branch by branch: every rail arm and the unique spur carry the whole
#: declared current on their own.
BRANCH_CHECK_CONSERVATIVE = "conservative"
BRANCH_CHECKS = (BRANCH_CHECK_CONSERVATIVE,)


@dataclass(frozen=True)
class ThermalDesignCurrent:
    """The current a declared path's IPC-2221 width check is run at.

    Attributes:
        current_a: The current to size copper for, in amps.
        basis: One of :data:`THERMAL_BASIS_CONTINUOUS`,
            :data:`THERMAL_BASIS_RMS`, or
            :data:`THERMAL_BASIS_PEAK_AS_CONTINUOUS` -- which waveform
            treatment produced ``current_a``.
        description: Human-readable rendering of ``current_a`` *and* how it
            was derived, for DRC messages and audit output.
        assumption: Non-empty only when the derivation rested on an
            assumption the declaration did not supply (today: a pulsed
            branch with no declared duty cycle). Consumers must surface
            this rather than let a conservative default pass unremarked.
    """

    current_a: float
    basis: str
    description: str
    assumption: str = ""


@dataclass(frozen=True)
class PathEndpoint:
    """One ``RefDes.pad`` terminal of a declared current path."""

    ref: str
    pad: str

    def label(self) -> str:
        return f"{self.ref}.{self.pad}"

    def to_dict(self) -> dict[str, str]:
        return {"ref": self.ref, "pad": self.pad}

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> PathEndpoint:
        ref = data.get("ref")
        pad = data.get("pad")
        if not isinstance(ref, str) or not ref:
            raise ValueError(f"current-path endpoint missing 'ref': {data!r}")
        if not isinstance(pad, str) or not pad:
            raise ValueError(f"current-path endpoint missing 'pad': {data!r}")
        return cls(ref=ref, pad=pad)


#: ``hole_control`` of a declared anchor whose finished diameter is the
#: supplier's component-pad hole tolerance: a fabricator that distinguishes
#: pad holes from vias (JLCPCB does) controls the insertion-hole diameter of a
#: component pad and may resize a via, so this control is only meaningful for
#: a pad (Issue #11290).
HOLE_CONTROL_COMPONENT_PAD = "component_pad"
#: ``hole_control`` of a declared anchor whose finished diameter is held by an
#: explicit agreement with the supplier, named by ``agreement``. The only
#: control a via can be declared with (Issue #11290).
HOLE_CONTROL_SUPPLIER_AGREEMENT = "supplier_agreement"
HOLE_CONTROLS = (HOLE_CONTROL_COMPONENT_PAD, HOLE_CONTROL_SUPPLIER_AGREEMENT)


@dataclass(frozen=True)
class ReinforcementAnchorSpec:
    """A project-declared finished hole that anchors a wire leg (Issue #11290).

    ``kct pcb reinforce`` generates anchor vias of one slip-fit drill and
    ``reinforcement_incomplete`` accepts a hole only within
    ``DRILL_TOLERANCE_MM`` of it. A wire that terminates on native plated
    component pads -- whose finished diameter the fabricator controls by a
    pad-hole tolerance instead -- is declared here: the rule resolves the
    declaration to the real pad or via on the board and judges the declared
    finished interval against the wire, instead of the generated drill.

    Attributes:
        finished_hole_min_mm: Smallest finished hole the supplier's
            tolerance admits. Must admit the bare wire.
        finished_hole_max_mm: Largest finished hole the tolerance admits.
            The copper annulus and the web to every other drill are judged
            at this size.
        ref: Footprint reference of the anchor component pad, with ``pad``.
        pad: Pad number of the anchor component pad, with ``ref``.
        at: Sheet position ``(x, y)`` of an anchor via, as the sidecar's
            ``anchors`` record it. Exactly one of ``ref``/``pad`` or ``at``
            is declared. A via is only controlled through
            :data:`HOLE_CONTROL_SUPPLIER_AGREEMENT`.
        max_hole_gap_mm: Largest allowed finished hole minus bare wire
            diameter at :attr:`finished_hole_max_mm`. ``None`` keeps the
            generated anchor's slip-fit gap
            (:data:`kicad_tools.physics.wire_gauge.DEFAULT_SLIP_FIT_CLEARANCE_MM`),
            so an oversized hole does not pass unless the project allows it.
        hole_control: What holds the finished diameter: a supplier's
            component-pad tolerance (the default) or an explicit agreement.
        agreement: Names the supplier agreement behind
            :data:`HOLE_CONTROL_SUPPLIER_AGREEMENT`; required with it.
    """

    finished_hole_min_mm: float
    finished_hole_max_mm: float
    ref: str = ""
    pad: str = ""
    at: tuple[float, float] | None = None
    max_hole_gap_mm: float | None = None
    hole_control: str = HOLE_CONTROL_COMPONENT_PAD
    agreement: str = ""

    def __post_init__(self) -> None:
        """Reject a declaration the checker would have to guess at.

        Every combination below is a declaration error its author can fix,
        raised rather than reported as a board condition (the same
        fail-closed rule :class:`CurrentPathSpec` applies to its waveform).
        """
        label = self.label()
        if not math.isfinite(self.finished_hole_min_mm) or self.finished_hole_min_mm <= 0:
            raise ValueError(
                f"reinforcement anchor {label!r}: 'finished_hole_min_mm' must be positive, "
                f"got {self.finished_hole_min_mm}"
            )
        if not math.isfinite(self.finished_hole_max_mm) or (
            self.finished_hole_max_mm < self.finished_hole_min_mm
        ):
            raise ValueError(
                f"reinforcement anchor {label!r}: 'finished_hole_max_mm' "
                f"({self.finished_hole_max_mm}) is below 'finished_hole_min_mm' "
                f"({self.finished_hole_min_mm}); the finished interval is inverted"
            )
        named = bool(self.ref or self.pad)
        if named == (self.at is not None):
            raise ValueError(
                f"reinforcement anchor {label!r}: declare exactly one of 'ref'/'pad' "
                f"(a component pad) or 'at' (a via)"
            )
        if named and not (
            isinstance(self.ref, str) and self.ref and isinstance(self.pad, str) and self.pad
        ):
            raise ValueError(
                f"reinforcement anchor {label!r}: a component pad needs both 'ref' and 'pad'"
            )
        if self.at is not None and len(self.at) != 2:
            raise ValueError(
                f"reinforcement anchor {label!r}: 'at' must be an [x, y] pair, got {self.at!r}"
            )
        if self.hole_control not in HOLE_CONTROLS:
            raise ValueError(
                f"reinforcement anchor {label!r}: 'hole_control' must be one of "
                f"{', '.join(HOLE_CONTROLS)}, got {self.hole_control!r}"
            )
        if self.at is not None and self.hole_control != HOLE_CONTROL_SUPPLIER_AGREEMENT:
            raise ValueError(
                f"reinforcement anchor {label!r}: a via's finished diameter is not held by "
                f"the supplier's component-pad tolerance (a via may be resized); declare "
                f"'hole_control': {HOLE_CONTROL_SUPPLIER_AGREEMENT!r} with the agreement, "
                f"or use a native component hole"
            )
        if self.hole_control == HOLE_CONTROL_SUPPLIER_AGREEMENT and not self.agreement.strip():
            raise ValueError(
                f"reinforcement anchor {label!r}: 'hole_control': "
                f"{HOLE_CONTROL_SUPPLIER_AGREEMENT!r} needs 'agreement' naming the "
                f"supplier agreement that holds the finished diameter"
            )
        if self.max_hole_gap_mm is not None and (
            not math.isfinite(self.max_hole_gap_mm) or self.max_hole_gap_mm < 0
        ):
            raise ValueError(
                f"reinforcement anchor {label!r}: 'max_hole_gap_mm' must not be negative, "
                f"got {self.max_hole_gap_mm}"
            )

    @property
    def is_via(self) -> bool:
        """True when the anchor is a via at :attr:`at`, not a component pad."""
        return self.at is not None

    def label(self) -> str:
        if self.at is not None:
            return f"via at ({self.at[0]:g}, {self.at[1]:g})"
        return f"{self.ref}.{self.pad}"

    def hole_control_source(self) -> str:
        """Where the finished diameter is held, for findings and records."""
        if self.hole_control == HOLE_CONTROL_SUPPLIER_AGREEMENT:
            return f"hole control supplier_agreement {self.agreement!r}"
        return "hole control component_pad"

    def to_dict(self) -> dict[str, object]:
        out: dict[str, object] = {
            "finished_hole_mm": [self.finished_hole_min_mm, self.finished_hole_max_mm]
        }
        if self.at is not None:
            out["at"] = [self.at[0], self.at[1]]
        else:
            out["ref"] = self.ref
            out["pad"] = self.pad
        if self.max_hole_gap_mm is not None:
            out["max_hole_gap_mm"] = self.max_hole_gap_mm
        if self.hole_control != HOLE_CONTROL_COMPONENT_PAD:
            out["hole_control"] = self.hole_control
        if self.agreement:
            out["agreement"] = self.agreement
        return out

    @classmethod
    def from_dict(cls, data: object, spec_name: str) -> ReinforcementAnchorSpec:
        where = f"current-path spec {spec_name!r} reinforcement_anchors"
        if not isinstance(data, dict):
            raise ValueError(f"{where}: expected an object, got {data!r}")
        interval = data.get("finished_hole_mm")
        if (
            not isinstance(interval, (list, tuple))
            or len(interval) != 2
            or any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in interval)
        ):
            raise ValueError(
                f"{where}: 'finished_hole_mm' must be a [min, max] pair of numbers, "
                f"got {interval!r}"
            )
        ref = data.get("ref")
        pad = data.get("pad")
        for key, value in (("ref", ref), ("pad", pad)):
            if value is not None and not isinstance(value, str):
                raise ValueError(f"{where}: {key!r} must be a string, got {value!r}")
        at = data.get("at")
        if at is not None and (
            not isinstance(at, (list, tuple))
            or len(at) != 2
            or any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in at)
        ):
            raise ValueError(f"{where}: 'at' must be an [x, y] pair of numbers, got {at!r}")
        hole_control = data.get("hole_control", HOLE_CONTROL_COMPONENT_PAD)
        if not isinstance(hole_control, str):
            raise ValueError(f"{where}: 'hole_control' must be a string, got {hole_control!r}")
        agreement = data.get("agreement", "")
        if not isinstance(agreement, str):
            raise ValueError(f"{where}: 'agreement' must be a string, got {agreement!r}")
        return cls(
            finished_hole_min_mm=float(interval[0]),
            finished_hole_max_mm=float(interval[1]),
            ref=ref or "",
            pad=pad or "",
            at=(float(at[0]), float(at[1])) if at is not None else None,
            max_hole_gap_mm=_optional_number(data, "max_hole_gap_mm", spec_name),
            hole_control=hole_control,
            agreement=agreement,
        )


def _parse_reinforcement_anchors(
    raw: object, spec_name: str
) -> tuple[ReinforcementAnchorSpec, ...]:
    anchors: list[ReinforcementAnchorSpec] = []
    if raw is None:
        return ()
    if not isinstance(raw, (list, tuple)):
        raise ValueError(
            f"current-path spec {spec_name!r}: 'reinforcement_anchors' must be an array, "
            f"got {raw!r}"
        )
    seen: set[str] = set()
    for i, item in enumerate(raw):
        try:
            anchor = ReinforcementAnchorSpec.from_dict(item, spec_name)
        except ValueError as exc:
            raise ValueError(
                f"current-path spec {spec_name!r}: reinforcement_anchors[{i}]: {exc}"
            ) from exc
        if anchor.label() in seen:
            raise ValueError(
                f"current-path spec {spec_name!r}: reinforcement anchor {anchor.label()!r} "
                f"is declared twice"
            )
        seen.add(anchor.label())
        anchors.append(anchor)
    return tuple(anchors)


@dataclass(frozen=True)
class CurrentPathSpec:
    """A user-declared current-path intent between two stable pad endpoints.

    Distinct from :attr:`kicad_tools.router.rules.NetClassRouting
    .target_ampacity`: a single net can carry several ``CurrentPathSpec``
    entries describing physically distinct copper branches (a high-current
    trunk plus one or more low-current sense/measurement taps) that share
    the electrical net but must never be treated as carrying the same
    current or receiving the same reinforcement treatment.

    Attributes:
        name: Stable, human-readable identifier for this path (used in
            audit output and violation messages).
        net_name: The KiCad net this path's endpoints must resolve onto.
            Endpoint resolution fails closed (``"unresolved"``) if either
            pad no longer sits on this net.
        source: The current-source endpoint.
        sink: The current-sink (load) endpoint.
        continuous_a: Steady-state current this branch is declared to
            carry, in amps.
        pulsed_a: Optional peak/pulsed current, in amps, for branches with
            a distinct transient rating (e.g. inrush, switching ripple, a
            strobed LED). Must be >= :attr:`continuous_a` -- a declared
            "peak" below the steady current is a declaration mistake, not
            a relaxation, and is rejected at construction.
            :meth:`thermal_design_current` turns this (plus
            :attr:`duty_cycle`) into the current the IPC-2221 width check
            actually uses.
        duty_cycle: Optional fraction of each period spent at
            :attr:`pulsed_a`, in ``(0, 1]``. Only meaningful alongside
            ``pulsed_a`` (declaring it without one is rejected). When
            present, the thermal check uses the waveform's RMS current
            (``sqrt(D*peak**2 + (1-D)*continuous**2)``) rather than the
            peak -- the physically correct equivalent for I**2 heating.
            When absent, the peak is conservatively treated as continuous
            and that assumption is reported, never silently applied.
        pulse_duration_s: Optional duration of a single pulse, in seconds.
            Only meaningful alongside ``pulsed_a``. When present, the
            branch's copper is additionally checked against the Onderdonk
            adiabatic fusing current for a pulse that long -- the
            destruction backstop the RMS thermal check cannot see. When
            absent, that check cannot be performed and its absence is
            reported as an unmodeled failure mode rather than passing
            silently.
        reinforcement_eligible: Whether :func:`kicad_tools.pcb.reinforce
            .reinforce_net` may anchor buttress-wire anchors along copper
            covered by this path. ``False`` for sense/measurement/Kelvin
            branches -- a force path and a Kelvin sense tap sharing a net
            must never be bridged by a shared reinforcement anchor.
        notes: Free-text rationale, surfaced in audit output only.
        branch_check: ``None`` (the default) requires one unique route
            between the endpoints, exactly as before. :data:`BRANCH_CHECK
            _CONSERVATIVE` opts a low-current tap on a verified doubled
            trunk into the conservative branch proof (Issue #10799): every
            rail arm from the source to the takeoff and the unique spur
            beyond it must each carry the *whole* declared current on its
            own. No current is divided among the arms and no widths are
            summed; see :func:`_prove_branches`. Any other value is
            rejected at construction.
        trace_class: Optional name of a trace class this path belongs to
            (Issue #10803), keyed into the sidecar's top-level
            ``trace_width_tolerance.trace_classes`` so the finished-width
            screen can apply a fabricator-confirmed minimum for that class.
            Never validated at construction -- a class the sidecar does not
            declare is a visible finding of the check, not a silent skip.
        reinforcement_anchors: Finished holes the project declares as the
            wire's anchors (Issue #11290), instead of the one slip-fit
            drill ``kct pcb reinforce`` generates. Each names a component
            pad or a via and the finished interval the supplier holds it
            to; ``reinforcement_incomplete`` resolves it against the board
            and judges that interval, not the generated drill. Empty (the
            default) leaves the generated-anchor inspection unchanged.
    """

    name: str
    net_name: str
    source: PathEndpoint
    sink: PathEndpoint
    continuous_a: float
    pulsed_a: float | None = None
    duty_cycle: float | None = None
    pulse_duration_s: float | None = None
    reinforcement_eligible: bool = False
    notes: str = ""
    trace_class: str | None = None
    branch_check: str | None = None
    reinforcement_anchors: tuple[ReinforcementAnchorSpec, ...] = ()

    def __post_init__(self) -> None:
        """Reject incoherent declarations at construction (fail closed).

        A half-declared waveform is worse than no waveform at all: it looks
        like modeled intent while leaving the consumer to guess. Every
        combination below is a *declaration* error the author can fix, not
        a board condition, so it is raised rather than reported as a DRC
        finding.
        """
        if self.trace_class is not None and (
            not isinstance(self.trace_class, str) or not self.trace_class.strip()
        ):
            raise ValueError(
                f"current-path spec {self.name!r}: 'trace_class' must be a non-empty "
                f"string, got {self.trace_class!r}"
            )
        if self.branch_check is not None and self.branch_check not in BRANCH_CHECKS:
            raise ValueError(
                f"current-path spec {self.name!r}: 'branch_check' must be one of "
                f"{', '.join(BRANCH_CHECKS)}, got {self.branch_check!r}"
            )
        _validate_waveform(
            f"current-path spec {self.name!r}",
            self.continuous_a,
            self.pulsed_a,
            self.duty_cycle,
            self.pulse_duration_s,
        )
        if self.reinforcement_anchors and not self.reinforcement_eligible:
            raise ValueError(
                f"current-path spec {self.name!r}: 'reinforcement_anchors' declared on a "
                f"path that is not reinforcement_eligible; no wire is expected there"
            )
        labels = [anchor.label() for anchor in self.reinforcement_anchors]
        if len(set(labels)) != len(labels):
            raise ValueError(
                f"current-path spec {self.name!r}: a reinforcement anchor is declared twice"
            )

    def thermal_design_current(self) -> ThermalDesignCurrent:
        """The current the IPC-2221 continuous width check must be run at.

        Three cases, and which one applied is always reported (never a
        silent substitution): no pulse -> ``continuous_a``; pulse + duty
        cycle -> the waveform's RMS; pulse without duty cycle -> the peak
        treated as continuous, with the assumption stated. See
        :func:`thermal_design_current_for`.

        Returns:
            A :class:`ThermalDesignCurrent`.
        """
        return thermal_design_current_for(self.continuous_a, self.pulsed_a, self.duty_cycle)

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "net": self.net_name,
            "source": self.source.to_dict(),
            "sink": self.sink.to_dict(),
            "continuous_a": self.continuous_a,
            "pulsed_a": self.pulsed_a,
            "duty_cycle": self.duty_cycle,
            "pulse_duration_s": self.pulse_duration_s,
            "reinforcement_eligible": self.reinforcement_eligible,
            "notes": self.notes,
            "branch_check": self.branch_check,
            "trace_class": self.trace_class,
            # Absent when empty, so a sidecar without declared anchors
            # re-emits exactly as before they existed.
            **(
                {"reinforcement_anchors": [a.to_dict() for a in self.reinforcement_anchors]}
                if self.reinforcement_anchors
                else {}
            ),
        }

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> CurrentPathSpec:
        name = data.get("name")
        net_name = data.get("net") or data.get("net_name")
        if not isinstance(name, str) or not name:
            raise ValueError(f"current-path spec missing 'name': {data!r}")
        if not isinstance(net_name, str) or not net_name:
            raise ValueError(f"current-path spec {name!r} missing 'net'")
        source_data = data.get("source")
        sink_data = data.get("sink")
        if not isinstance(source_data, dict) or not isinstance(sink_data, dict):
            raise ValueError(f"current-path spec {name!r} missing 'source'/'sink'")
        continuous_a = data.get("continuous_a")
        if not isinstance(continuous_a, (int, float)):
            raise ValueError(f"current-path spec {name!r} missing numeric 'continuous_a'")
        spec_where = f"current-path spec {name!r}"
        pulsed_a = _optional_number(data, "pulsed_a", spec_where)
        duty_cycle = _optional_number(data, "duty_cycle", spec_where)
        pulse_duration_s = _optional_number(data, "pulse_duration_s", spec_where)
        branch_check = data.get("branch_check")
        if branch_check is not None and not isinstance(branch_check, str):
            raise ValueError(
                f"current-path spec {name!r} has non-string 'branch_check': {branch_check!r}"
            )
        trace_class = data.get("trace_class")
        if trace_class is not None and (
            not isinstance(trace_class, str) or not trace_class.strip()
        ):
            raise ValueError(
                f"current-path spec {name!r}: 'trace_class' must be a non-empty string, "
                f"got {trace_class!r}"
            )
        return cls(
            name=name,
            net_name=net_name,
            source=PathEndpoint.from_dict(source_data),
            sink=PathEndpoint.from_dict(sink_data),
            continuous_a=float(continuous_a),
            pulsed_a=pulsed_a,
            duty_cycle=duty_cycle,
            pulse_duration_s=pulse_duration_s,
            reinforcement_eligible=bool(data.get("reinforcement_eligible", False)),
            notes=str(data.get("notes", "")),
            branch_check=branch_check,
            trace_class=trace_class,
            reinforcement_anchors=_parse_reinforcement_anchors(
                data.get("reinforcement_anchors"), name
            ),
        )


#: Allowed ``pulse_overlap`` values of an :class:`OperatingCase` (Issues #10361, #11493).
PULSE_OVERLAP_COINCIDENT = "coincident"
PULSE_OVERLAP_DISJOINT = "disjoint"
PULSE_OVERLAP_BOUNDED = "bounded"
PULSE_OVERLAPS = (
    PULSE_OVERLAP_COINCIDENT,
    PULSE_OVERLAP_DISJOINT,
    PULSE_OVERLAP_BOUNDED,
)


@dataclass(frozen=True)
class CaseContribution:
    """One path's signed contribution to an :class:`OperatingCase`.

    Attributes:
        path: Name of the declared :class:`CurrentPathSpec` it refers to.
            Never validated at parse time -- an unknown, repeated or
            ambiguous reference is a visible finding of the check, not a
            silent skip.
        current_a: Signed steady current in amps, relative to the path's
            declared source-to-sink direction: positive flows from source to
            sink, negative the other way. A pulsed path's ``pulsed_a`` peak
            takes the same sign.
    """

    path: str
    current_a: float

    def to_dict(self) -> dict[str, object]:
        return {"path": self.path, "current_a": self.current_a}


@dataclass(frozen=True)
class OperatingCase:
    """A named operating state: which declared paths carry current at once.

    A case lists the paths that are active **together** and their signed
    contributions; a path omitted from a case contributes zero to it. Loads
    that are mutually exclusive belong in separate cases, which are evaluated
    independently. Nothing is ever summed implicitly across declarations:
    overlapping endpoint declarations may describe one physical load.

    Attributes:
        name: Case identifier used in findings.
        contributions: The active paths and their signed currents.
        pulse_overlap: How the pulsed members' pulses relate in time --
            :data:`PULSE_OVERLAP_COINCIDENT` (they overlap),
            :data:`PULSE_OVERLAP_DISJOINT` (never at the same time), or
            :data:`PULSE_OVERLAP_BOUNDED` (unknown relative phase; bounds the
            long-term RMS across feasible overlap fractions for two pulsed
            members with declared duties) -- or
            ``None`` when the author did not say, which leaves the combined
            RMS/peak of shared copper undetermined (and reported as such).
        notes: Free-text rationale.
    """

    name: str
    contributions: tuple[CaseContribution, ...]
    pulse_overlap: str | None = None
    notes: str = ""

    def to_dict(self) -> dict[str, object]:
        data: dict[str, object] = {
            "name": self.name,
            "contributions": [c.to_dict() for c in self.contributions],
        }
        if self.pulse_overlap is not None:
            data["pulse_overlap"] = self.pulse_overlap
        if self.notes:
            data["notes"] = self.notes
        return data

    @classmethod
    def from_dict(cls, data: object) -> OperatingCase:
        if not isinstance(data, dict):
            raise ValueError(f"current-paths case must be an object, got {data!r}")
        name = data.get("name")
        if not isinstance(name, str) or not name:
            raise ValueError(f"current-paths case missing 'name': {data!r}")
        raw = data.get("contributions")
        if not isinstance(raw, list):
            raise ValueError(f"current-paths case {name!r} needs a 'contributions' list")
        contributions = []
        for entry in raw:
            if not isinstance(entry, dict):
                raise ValueError(f"current-paths case {name!r} has a malformed contribution")
            path = entry.get("path")
            if not isinstance(path, str) or not path:
                raise ValueError(f"current-paths case {name!r} contribution missing 'path'")
            current = entry.get("current_a")
            if isinstance(current, bool) or not isinstance(current, (int, float)):
                raise ValueError(
                    f"current-paths case {name!r} contribution {path!r} needs a numeric 'current_a'"
                )
            contributions.append(CaseContribution(path=path, current_a=float(current)))
        overlap = data.get("pulse_overlap")
        if overlap is not None and overlap not in PULSE_OVERLAPS:
            raise ValueError(
                f"current-paths case {name!r}: 'pulse_overlap' must be one of "
                f"{', '.join(PULSE_OVERLAPS)}, got {overlap!r}"
            )
        return cls(
            name=name,
            contributions=tuple(contributions),
            pulse_overlap=overlap,
            notes=str(data.get("notes", "")),
        )


# --------------------------------------------------------------------------
# Operating loops: forward and return through off-board conductors (Issue #11176)
# --------------------------------------------------------------------------

#: Allowed ``direction`` of an :class:`OperatingLoop` PCB section: the loop
#: current crosses the declared path from its ``source`` to its ``sink``
#: (``"forward"``) or from ``sink`` back to ``source`` (``"reverse"``).
LOOP_DIRECTION_FORWARD = "forward"
LOOP_DIRECTION_REVERSE = "reverse"
LOOP_DIRECTIONS = (LOOP_DIRECTION_FORWARD, LOOP_DIRECTION_REVERSE)


def _strict_keys(where: str, data: dict[str, object], allowed: set[str]) -> None:
    """Reject keys a declaration record does not define.

    A record the reader does not understand must never be dropped silently
    (Issue #11176): the reporter's loop and bridge records were ignored
    exactly this way, and the check passed on an understated return.
    """
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise ValueError(f"{where} has unsupported key(s): {', '.join(unknown)}")


@dataclass(frozen=True)
class ExternalConductor:
    """A named conductor off the board joining two pads (Issue #11176).

    A harness wire, bus bar or cable that carries a loop's current between
    two board pads the PCB itself never connects -- the two nets of a
    neutral that leaves through one connector and returns through another.
    No net matching can recover that topology; only this declaration can.

    Attributes:
        name: Stable identifier the loop's sections refer to.
        source: The pad the loop current enters the conductor at (``from``).
        sink: The pad it leaves at (``to``). The order is the declared
            sense of travel, so a conductor written backwards against the
            loop is reported, not absorbed.
        rating_a: Continuous current rating in amps, or ``None`` when the
            conductor's qualification is unknown -- reported as
            *unqualified* by the check, never passed silently.
        notes: Free-text rationale.
    """

    name: str
    source: PathEndpoint
    sink: PathEndpoint
    rating_a: float | None = None
    notes: str = ""

    def __post_init__(self) -> None:
        if self.rating_a is not None and self.rating_a <= 0:
            raise ValueError(
                f"external conductor {self.name!r}: 'rating_a' must be positive, "
                f"got {self.rating_a}"
            )

    def to_dict(self) -> dict[str, object]:
        data: dict[str, object] = {
            "name": self.name,
            "from": self.source.to_dict(),
            "to": self.sink.to_dict(),
        }
        if self.rating_a is not None:
            data["rating_a"] = self.rating_a
        if self.notes:
            data["notes"] = self.notes
        return data

    @classmethod
    def from_dict(cls, data: object) -> ExternalConductor:
        if not isinstance(data, dict):
            raise ValueError(f"external conductor must be an object, got {data!r}")
        name = data.get("name")
        if not isinstance(name, str) or not name:
            raise ValueError(f"external conductor missing 'name': {data!r}")
        where = f"external conductor {name!r}"
        _strict_keys(where, data, {"name", "from", "to", "rating_a", "notes"})
        ends = []
        for key in ("from", "to"):
            end = data.get(key)
            if not isinstance(end, dict):
                raise ValueError(f"{where} missing {key!r} endpoint")
            ends.append(PathEndpoint.from_dict(end))
        if ends[0] == ends[1]:
            raise ValueError(f"{where}: 'from' and 'to' are the same pad {ends[0].label()}")
        return cls(
            name=name,
            source=ends[0],
            sink=ends[1],
            rating_a=_optional_number(data, "rating_a", where),
            notes=str(data.get("notes", "")),
        )


@dataclass(frozen=True)
class LoopSection:
    """One step of an :class:`OperatingLoop` chain (Issue #11176).

    Either a declared :class:`CurrentPathSpec` crossed in a ``direction``,
    or a named :class:`ExternalConductor` -- exactly one of the two.

    Attributes:
        path: Name of the declared current path this section rides on.
        direction: :data:`LOOP_DIRECTION_FORWARD` or
            :data:`LOOP_DIRECTION_REVERSE`, required with ``path``.
        conductor: Name of the loop's :class:`ExternalConductor`.
    """

    path: str | None = None
    direction: str | None = None
    conductor: str | None = None

    @property
    def is_conductor(self) -> bool:
        return self.conductor is not None

    @property
    def label(self) -> str:
        return self.conductor if self.conductor is not None else (self.path or "")

    def to_dict(self) -> dict[str, object]:
        if self.conductor is not None:
            return {"conductor": self.conductor}
        return {"path": self.path, "direction": self.direction}

    @classmethod
    def from_dict(cls, data: object, loop_name: str) -> LoopSection:
        if not isinstance(data, dict):
            raise ValueError(
                f"operating loop {loop_name!r} section must be an object, got {data!r}"
            )
        _strict_keys(
            f"operating loop {loop_name!r} section", data, {"path", "direction", "conductor"}
        )
        path = data.get("path")
        conductor = data.get("conductor")
        direction = data.get("direction")
        if (path is None) == (conductor is None):
            raise ValueError(
                f"operating loop {loop_name!r} section needs exactly one of 'path' or "
                f"'conductor', got {data!r}"
            )
        if conductor is not None:
            if not isinstance(conductor, str) or not conductor:
                raise ValueError(
                    f"operating loop {loop_name!r} section has a non-string 'conductor'"
                )
            if direction is not None:
                raise ValueError(
                    f"operating loop {loop_name!r} conductor section {conductor!r} takes no "
                    f"'direction'; a conductor's sense is its 'from' -> 'to'"
                )
            return cls(conductor=conductor)
        if not isinstance(path, str) or not path:
            raise ValueError(f"operating loop {loop_name!r} section has a non-string 'path'")
        if direction not in LOOP_DIRECTIONS:
            raise ValueError(
                f"operating loop {loop_name!r} section {path!r}: 'direction' must be one of "
                f"{', '.join(LOOP_DIRECTIONS)}, got {direction!r}"
            )
        return cls(path=path, direction=direction)


@dataclass(frozen=True)
class LoopDivision:
    """Where an :class:`OperatingLoop`'s return leaves the common path.

    Attributes:
        at: The pad the return reaches before it splits.
        branches: Names of the declared paths the return divides into; the
            loop current is the sum of what they declare.
    """

    at: PathEndpoint
    branches: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return {"at": self.at.to_dict(), "branches": list(self.branches)}

    @classmethod
    def from_dict(cls, data: object, loop_name: str) -> LoopDivision:
        where = f"operating loop {loop_name!r} 'division'"
        if not isinstance(data, dict):
            raise ValueError(f"{where} must be an object, got {data!r}")
        _strict_keys(where, data, {"at", "branches"})
        at = data.get("at")
        if not isinstance(at, dict):
            raise ValueError(f"{where} missing 'at'")
        raw = data.get("branches")
        if not isinstance(raw, list) or not raw:
            raise ValueError(f"{where} needs a non-empty 'branches' list")
        branches: list[str] = []
        for entry in raw:
            if not isinstance(entry, str) or not entry:
                raise ValueError(f"{where} has a malformed branch name: {entry!r}")
            branches.append(entry)
        if len(set(branches)) != len(branches):
            raise ValueError(f"{where} lists a branch more than once")
        return cls(at=PathEndpoint.from_dict(at), branches=tuple(branches))


@dataclass(frozen=True)
class OperatingLoop:
    """A named operating load loop: forward out, return back (Issue #11176).

    A load's neutral carries exactly what its line carries, but the return
    often leaves the board: two PCB spans on different nets, joined by a
    harness wire no net matching can see. Declaring the same waveform on
    every span by hand is the workaround; this is the declaration. The loop
    states one waveform and the chain of sections it flows through, and the
    check judges every PCB section at that waveform, verifies the chain is
    continuous through each external conductor, and reports where the
    return divides.

    Attributes:
        name: Loop identifier used in findings.
        continuous_a, pulsed_a, duty_cycle, pulse_duration_s: The waveform
            every section of the loop carries, with the same rules as
            :class:`CurrentPathSpec`.
        forward: Sections from the source to the load, in travel order.
        return_sections: Sections from the load back, in travel order.
        division: Optional point where the return splits into branches.
        conductors: The external conductors the sections may name.
        notes: Free-text rationale.
    """

    name: str
    continuous_a: float
    pulsed_a: float | None = None
    duty_cycle: float | None = None
    pulse_duration_s: float | None = None
    forward: tuple[LoopSection, ...] = ()
    return_sections: tuple[LoopSection, ...] = ()
    division: LoopDivision | None = None
    conductors: tuple[ExternalConductor, ...] = ()
    notes: str = ""

    def __post_init__(self) -> None:
        _validate_waveform(
            f"operating loop {self.name!r}",
            self.continuous_a,
            self.pulsed_a,
            self.duty_cycle,
            self.pulse_duration_s,
        )
        names = [conductor.name for conductor in self.conductors]
        for name in sorted({n for n in names if names.count(n) > 1}):
            raise ValueError(f"operating loop {self.name!r} declares conductor {name!r} twice")

    def thermal_design_current(self) -> ThermalDesignCurrent:
        """The current every section of the loop is judged at."""
        return thermal_design_current_for(self.continuous_a, self.pulsed_a, self.duty_cycle)

    def sections(self) -> tuple[LoopSection, ...]:
        return (*self.forward, *self.return_sections)

    def to_dict(self) -> dict[str, object]:
        data: dict[str, object] = {
            "name": self.name,
            "continuous_a": self.continuous_a,
            "pulsed_a": self.pulsed_a,
            "duty_cycle": self.duty_cycle,
            "pulse_duration_s": self.pulse_duration_s,
            "forward": [section.to_dict() for section in self.forward],
            "return": [section.to_dict() for section in self.return_sections],
            "conductors": [conductor.to_dict() for conductor in self.conductors],
        }
        if self.division is not None:
            data["division"] = self.division.to_dict()
        if self.notes:
            data["notes"] = self.notes
        return data

    @classmethod
    def from_dict(cls, data: object) -> OperatingLoop:
        if not isinstance(data, dict):
            raise ValueError(f"operating loop must be an object, got {data!r}")
        name = data.get("name")
        if not isinstance(name, str) or not name:
            raise ValueError(f"operating loop missing 'name': {data!r}")
        where = f"operating loop {name!r}"
        _strict_keys(
            where,
            data,
            {
                "name",
                "continuous_a",
                "pulsed_a",
                "duty_cycle",
                "pulse_duration_s",
                "forward",
                "return",
                "division",
                "conductors",
                "notes",
            },
        )
        continuous_a = data.get("continuous_a")
        if isinstance(continuous_a, bool) or not isinstance(continuous_a, (int, float)):
            raise ValueError(f"{where} missing numeric 'continuous_a'")
        chains: dict[str, tuple[LoopSection, ...]] = {}
        for key in ("forward", "return"):
            raw = data.get(key, [])
            if not isinstance(raw, list):
                raise ValueError(f"{where}: {key!r} must be a list of sections")
            chains[key] = tuple(LoopSection.from_dict(entry, name) for entry in raw)
        raw_conductors = data.get("conductors", [])
        if not isinstance(raw_conductors, list):
            raise ValueError(f"{where}: 'conductors' must be a list")
        division = data.get("division")
        return cls(
            name=name,
            continuous_a=float(continuous_a),
            pulsed_a=_optional_number(data, "pulsed_a", where),
            duty_cycle=_optional_number(data, "duty_cycle", where),
            pulse_duration_s=_optional_number(data, "pulse_duration_s", where),
            forward=chains["forward"],
            return_sections=chains["return"],
            division=None if division is None else LoopDivision.from_dict(division, name),
            conductors=tuple(ExternalConductor.from_dict(entry) for entry in raw_conductors),
            notes=str(data.get("notes", "")),
        )


@dataclass(frozen=True)
class TraceWidthToleranceOverrides:
    """Order-level and per-trace-class finished-width tolerances (Issue #10803).

    The sidecar's optional top-level ``trace_width_tolerance`` section. A
    path's effective tolerance is its ``trace_class`` entry when it names
    one, else ``default``, else the manufacturer profile's own figure.

    Attributes:
        default: The order's process-level tolerance, overriding the
            manufacturer profile's for every path that names no trace class.
        trace_classes: Tolerances keyed by the ``trace_class`` a
            :class:`CurrentPathSpec` names. Every entry must be
            ``order_confirmed`` -- a trace-class figure is a minimum the fab
            confirmed for that class on this order, never a page lookup.
    """

    default: TraceWidthTolerance | None = None
    trace_classes: dict[str, TraceWidthTolerance] = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        """The sidecar form; the caller omits the section when this is empty."""
        data: dict[str, object] = {}
        if self.default is not None:
            data["default"] = self.default.to_dict()
        if self.trace_classes:
            data["trace_classes"] = {
                name: tolerance.to_dict() for name, tolerance in self.trace_classes.items()
            }
        return data

    def __bool__(self) -> bool:
        return self.default is not None or bool(self.trace_classes)


def _parse_trace_width_tolerance_overrides(raw: object) -> TraceWidthToleranceOverrides:
    """Parse the sidecar's ``trace_width_tolerance`` section strictly.

    Every malformed or unattributed entry is a ``ValueError`` at parse time
    (exit 1 for an explicit ``--current-paths``): an out-of-range bound,
    several bounds at once, a missing ``source``/``retrieved``/``basis``, an
    unsupported ``basis``, an unknown key, or a trace-class entry that is not
    ``order_confirmed``. A tolerance nobody can trace to a source must never
    relax the gate.
    """
    where = "current-paths sidecar 'trace_width_tolerance'"
    if not isinstance(raw, dict):
        raise ValueError(f"{where} must be an object, got {type(raw).__name__}")
    unknown = sorted(set(raw) - {"default", "trace_classes"})
    if unknown:
        raise ValueError(f"{where} has unsupported key(s): {', '.join(unknown)}")
    default: TraceWidthTolerance | None = None
    if raw.get("default") is not None:
        default = TraceWidthTolerance.from_dict(raw["default"], where=f"{where}.default")
    trace_classes: dict[str, TraceWidthTolerance] = {}
    raw_classes = raw.get("trace_classes") or {}
    if not isinstance(raw_classes, dict):
        raise ValueError(f"{where}.trace_classes must be an object")
    for name, entry in raw_classes.items():
        entry_where = f"{where}.trace_classes[{name!r}]"
        tolerance = TraceWidthTolerance.from_dict(entry, where=entry_where)
        if tolerance.basis != "order_confirmed":
            raise ValueError(
                f"{entry_where}: a trace-class tolerance is a tighter fabricator-confirmed "
                f"minimum and needs basis 'order_confirmed', got {tolerance.basis!r}"
            )
        trace_classes[str(name)] = tolerance
    return TraceWidthToleranceOverrides(default=default, trace_classes=trace_classes)


# ---------------------------------------------------------------------------
# Shunt measurements (Issue #11165)
# ---------------------------------------------------------------------------
#
# A declared path says which copper a branch is. It cannot say what a sense
# measurement *means*. When two independently switched branches terminate on
# one shunt force pad, a control design that reads that shunt as "bank 3
# current" is wrong whenever bank 4 conducts, and no wiring report can infer
# the operating state that would make the reading true (a DC model of the
# reported case showed ~0.82 A of apparent discharge through the shunt while
# an independent probe in the unplugged branch measured under 1 uA). So the
# project declares the meaning, and the check reports what the declaration
# rests on. Nothing here infers polarity or an operating state, sizes copper,
# or judges the sense tap's geometry: a measurement finding is about
# topology and evidence, never about trace ampacity.

#: Allowed ``quantity`` values of a :class:`MeasurementSpec`.
MEASUREMENT_TOTAL = "total"
MEASUREMENT_BRANCH = "branch"
MEASUREMENT_QUANTITIES = (MEASUREMENT_TOTAL, MEASUREMENT_BRANCH)

#: What a measurement finding is about (the ``measurement_kind`` of its
#: ``path_ampacity`` finding). A label only -- never part of the finding's
#: key, so waiver identity is unaffected.
#:
#: :data:`SHARED_SHUNT_AMBIGUITY`: a ``branch`` claim on a force pad another
#: declared path also reaches, with no declared exclusive state for it. The
#: problem is topology: the author may not know the other branch exists.
#: :data:`MISSING_OPERATING_STATE_EVIDENCE`: an ``exclusive_with`` entry that
#: names an unknown or non-reaching path, or carries no justification. The
#: author accounted for the other branch; what is missing is the evidence.
#: :data:`MEASUREMENT_UNEVALUABLE`: the declaration cannot be judged at all
#: (unknown ``branch``, a shunt or sense pad that does not resolve).
#: :data:`TOTAL_CURRENT` and :data:`EXCLUSIVE_STATE_DECLARED`: the passing
#: records -- which paths a ``total`` expects, and which declared exclusive
#: state a ``branch`` claim was accepted on.
SHARED_SHUNT_AMBIGUITY = "shared_shunt_ambiguity"
MISSING_OPERATING_STATE_EVIDENCE = "missing_operating_state_evidence"
MEASUREMENT_UNEVALUABLE = "measurement_unevaluable"
TOTAL_CURRENT = "total_current"
EXCLUSIVE_STATE_DECLARED = "exclusive_state_declared"


@dataclass(frozen=True)
class ExclusiveWith:
    """One declared mutually exclusive operating state of a branch measurement.

    Attributes:
        path: Name of the declared :class:`CurrentPathSpec` that never
            conducts while the measured branch does. Never validated at
            parse time -- an unknown, shared or non-reaching reference is a
            visible finding of the check, not a silent skip.
        justification: Why the two paths cannot conduct together. Free text;
            a blank justification is reported as missing evidence and never
            accepted as a waiver.
    """

    path: str
    justification: str

    def to_dict(self) -> dict[str, object]:
        return {"path": self.path, "justification": self.justification}

    @classmethod
    def from_dict(cls, data: object, where: str) -> ExclusiveWith:
        if not isinstance(data, dict):
            raise ValueError(f"{where}: 'exclusive_with' entry must be an object, got {data!r}")
        path = data.get("path")
        if not isinstance(path, str) or not path:
            raise ValueError(f"{where}: 'exclusive_with' entry missing 'path'")
        justification = data.get("justification", "")
        if not isinstance(justification, str):
            raise ValueError(
                f"{where}: 'exclusive_with' entry for {path!r} has non-string "
                f"'justification': {justification!r}"
            )
        return cls(path=path, justification=justification)


@dataclass(frozen=True)
class MeasurementSpec:
    """What a shunt and its sense amplifier are declared to measure (Issue #11165).

    Attributes:
        name: Stable identifier used in findings.
        shunt: The shunt's force pad every measured branch terminates on.
        sense_ref: Reference of the sense amplifier whose inputs read the shunt.
        sense_pads: That amplifier's two input pads. Declared for the record
            and resolved for existence only: gain, range and Kelvin-tap
            geometry are other checks's business.
        quantity: :data:`MEASUREMENT_TOTAL` (the sum of every branch through
            the shunt) or :data:`MEASUREMENT_BRANCH` (one named branch alone).
        branch: The declared path a ``branch`` measurement reads; ``None``
            for a ``total`` one.
        exclusive_with: Declared operating states that keep every *other*
            branch off the pad while the measured one conducts. Meaningful
            only for a ``branch`` measurement.
    """

    name: str
    shunt: PathEndpoint
    sense_ref: str
    sense_pads: tuple[str, str]
    quantity: str
    branch: str | None = None
    exclusive_with: tuple[ExclusiveWith, ...] = ()

    def __post_init__(self) -> None:
        """Reject incoherent declarations at construction (fail closed).

        A half-declared measurement reads like modeled intent while leaving
        the checker to guess, so these are declaration errors the author can
        fix, raised rather than reported as findings -- the same contract as
        :meth:`CurrentPathSpec.__post_init__`.
        """
        if len(set(self.sense_pads)) != 2 or len(self.sense_pads) != 2:
            raise ValueError(
                f"current-paths measurement {self.name!r}: sense requires two distinct pads"
            )
        if self.quantity not in MEASUREMENT_QUANTITIES:
            raise ValueError(
                f"current-paths measurement {self.name!r}: 'quantity' must be one of "
                f"{', '.join(MEASUREMENT_QUANTITIES)}, got {self.quantity!r}"
            )
        if self.quantity == MEASUREMENT_BRANCH and (
            not isinstance(self.branch, str) or not self.branch
        ):
            raise ValueError(
                f"current-paths measurement {self.name!r}: a 'branch' measurement needs a "
                f"'branch' path name"
            )
        if self.quantity == MEASUREMENT_TOTAL and self.branch is not None:
            raise ValueError(
                f"current-paths measurement {self.name!r}: a 'total' measurement takes no 'branch'"
            )
        if self.quantity == MEASUREMENT_TOTAL and self.exclusive_with:
            raise ValueError(
                f"current-paths measurement {self.name!r}: a 'total' measurement takes no "
                f"'exclusive_with'"
            )
        for entry in self.exclusive_with:
            if entry.path == self.branch:
                raise ValueError(
                    f"current-paths measurement {self.name!r}: 'exclusive_with' entry names "
                    f"{entry.path!r}, the branch this measurement reads; a path cannot be "
                    f"declared mutually exclusive with itself"
                )
        names = [entry.path for entry in self.exclusive_with]
        for path in sorted({p for p in names if names.count(p) > 1}):
            raise ValueError(
                f"current-paths measurement {self.name!r}: 'exclusive_with' names {path!r} "
                f"more than once"
            )

    def to_dict(self) -> dict[str, object]:
        data: dict[str, object] = {
            "name": self.name,
            "shunt": self.shunt.to_dict(),
            "sense": {"ref": self.sense_ref, "pads": list(self.sense_pads)},
            "quantity": self.quantity,
        }
        if self.branch is not None:
            data["branch"] = self.branch
        if self.exclusive_with:
            data["exclusive_with"] = [entry.to_dict() for entry in self.exclusive_with]
        return data

    @classmethod
    def from_dict(cls, data: object) -> MeasurementSpec:
        """Parse one ``measurements`` entry.

        Extracts and type-checks each field; the cross-field coherence rules
        live in :meth:`__post_init__`. A path *reference* that does not
        resolve is left to the check, exactly like a case's contributions.
        """
        if not isinstance(data, dict):
            raise ValueError(f"current-paths measurement must be an object, got {data!r}")
        name = data.get("name")
        if not isinstance(name, str) or not name:
            raise ValueError(f"current-paths measurement missing 'name': {data!r}")
        where = f"current-paths measurement {name!r}"
        shunt_data = data.get("shunt")
        if not isinstance(shunt_data, dict):
            raise ValueError(f"{where} needs a 'shunt' object with 'ref' and 'pad'")
        sense_data = data.get("sense")
        if not isinstance(sense_data, dict):
            raise ValueError(f"{where} needs a 'sense' object with 'ref' and 'pads'")
        sense_ref = sense_data.get("ref")
        if not isinstance(sense_ref, str) or not sense_ref:
            raise ValueError(f"{where}: 'sense' missing 'ref'")
        raw_pads = sense_data.get("pads")
        if (
            not isinstance(raw_pads, list)
            or len(raw_pads) != 2
            or not all(isinstance(pad, str) and pad for pad in raw_pads)
        ):
            raise ValueError(f"{where}: 'sense.pads' must be exactly two 'pads' (a list of two)")
        branch = data.get("branch")
        if branch is not None and (not isinstance(branch, str) or not branch):
            raise ValueError(f"{where}: 'branch' must be a non-empty path name, got {branch!r}")
        raw_exclusive = data.get("exclusive_with")
        if raw_exclusive is None:
            raw_exclusive = []
        if not isinstance(raw_exclusive, list):
            raise ValueError(f"{where}: 'exclusive_with' must be a list")
        return cls(
            name=name,
            shunt=PathEndpoint.from_dict(shunt_data),
            sense_ref=sense_ref,
            sense_pads=(raw_pads[0], raw_pads[1]),
            quantity=cast(str, data.get("quantity")),
            branch=branch,
            exclusive_with=tuple(ExclusiveWith.from_dict(entry, where) for entry in raw_exclusive),
        )


@dataclass(frozen=True)
class CurrentPathSidecar:
    """A parsed current-paths sidecar: declared paths plus optional sections."""

    specs: list[CurrentPathSpec] = field(default_factory=list)
    cases: list[OperatingCase] = field(default_factory=list)
    # Issue #10803: order-level / per-trace-class finished-width tolerances.
    trace_width_tolerances: TraceWidthToleranceOverrides = field(
        default_factory=TraceWidthToleranceOverrides
    )
    # Issue #11176: operating load loops whose return leaves the board.
    loops: list[OperatingLoop] = field(default_factory=list)
    # Issue #11165: what each shunt and sense amplifier is declared to measure.
    measurements: list[MeasurementSpec] = field(default_factory=list)
    # Issue #11476: order-level plated-barrel wall copper / bore tolerance.
    barrel_plating: BarrelPlatingSpec | None = None


def parse_current_path_specs(data: object) -> list[CurrentPathSpec]:
    """Parse already-loaded JSON (a list or a ``{"paths": [...]}`` dict).

    Accepts a bare list of path objects, or the sidecar's ``{"paths": [...]}``
    wrapper form. Operating cases and loops of the object form are ignored
    here; use :func:`parse_current_path_sidecar` to read them.
    """
    if isinstance(data, dict):
        raw = data.get("paths", [])
    elif isinstance(data, list):
        raw = data
    else:
        raise ValueError(
            f"current-paths sidecar must be a list or a {{'paths': [...]}} "
            f"object, got {type(data).__name__}"
        )
    if not isinstance(raw, list):
        raise ValueError("current-paths sidecar 'paths' key must be a list")
    specs = []
    names: set[str] = set()
    for entry in raw:
        spec = CurrentPathSpec.from_dict(entry)
        if spec.name in names:
            raise ValueError(f"current-paths sidecar declares path {spec.name!r} more than once")
        names.add(spec.name)
        specs.append(spec)
    return specs


class MeasurementDeclarationError(ValueError):
    """A malformed shunt declaration blocks even an auto-discovered sidecar."""


class BarrelPlatingDeclarationError(ValueError):
    """A malformed barrel-plating declaration blocks even an auto-discovered sidecar."""


def _parse_barrel_plating(raw: object) -> BarrelPlatingSpec:
    try:
        return BarrelPlatingSpec.from_dict(raw, where="current-paths sidecar 'barrel_plating'")
    except ValueError as exc:
        raise BarrelPlatingDeclarationError(str(exc)) from exc


def _parse_measurements(raw: object) -> list[MeasurementSpec]:
    if not isinstance(raw, list):
        raise MeasurementDeclarationError("current-paths sidecar 'measurements' key must be a list")
    try:
        measurements = [MeasurementSpec.from_dict(entry) for entry in raw]
    except ValueError as exc:
        raise MeasurementDeclarationError(str(exc)) from exc
    names = [measurement.name for measurement in measurements]
    for name in sorted({n for n in names if names.count(n) > 1}):
        raise MeasurementDeclarationError(
            f"current-paths sidecar declares measurement {name!r} more than once"
        )
    return measurements


def parse_current_path_sidecar(data: object) -> CurrentPathSidecar:
    """Parse already-loaded JSON into paths and optional sections.

    Accepts a bare list of path objects (legacy; no cases) or the object
    form ``{"paths": [...], "cases": [...], "loops": [...],
    "measurements": [...]}`` where every other key is optional. Duplicate
    case and loop names are a declaration error. The optional
    ``trace_width_tolerance`` section (Issue #10803) holds an order-level
    ``default`` and per-``trace_classes`` overrides; a malformed or
    unattributed entry is a declaration error. The optional ``loops`` section
    (Issue #11176) holds operating load loops; a loop record carrying a key it
    does not define is rejected rather than ignored. The optional
    ``measurements`` list (Issue #11165) says what each shunt and sense
    amplifier is declared to measure; a structurally malformed measurement,
    or a repeated measurement name, is a declaration error.
    """
    measurements = (
        _parse_measurements(data["measurements"])
        if isinstance(data, dict) and "measurements" in data
        else []
    )
    specs = parse_current_path_specs(data)
    cases: list[OperatingCase] = []
    loops: list[OperatingLoop] = []
    tolerances = TraceWidthToleranceOverrides()
    barrel_plating: BarrelPlatingSpec | None = None
    if isinstance(data, dict):
        if data.get("barrel_plating") is not None:
            barrel_plating = _parse_barrel_plating(data["barrel_plating"])
        if data.get("cases") is not None:
            raw = data["cases"]
            if not isinstance(raw, list):
                raise ValueError("current-paths sidecar 'cases' key must be a list")
            cases = [OperatingCase.from_dict(entry) for entry in raw]
            names = [case.name for case in cases]
            for name in sorted({n for n in names if names.count(n) > 1}):
                raise ValueError(f"current-paths sidecar declares case {name!r} more than once")
        if data.get("loops") is not None:
            raw_loops = data["loops"]
            if not isinstance(raw_loops, list):
                raise ValueError("current-paths sidecar 'loops' key must be a list")
            loops = [OperatingLoop.from_dict(entry) for entry in raw_loops]
            loop_names = [loop.name for loop in loops]
            for name in sorted({n for n in loop_names if loop_names.count(n) > 1}):
                raise ValueError(
                    f"current-paths sidecar declares operating loop {name!r} more than once"
                )
        if data.get("trace_width_tolerance") is not None:
            tolerances = _parse_trace_width_tolerance_overrides(data["trace_width_tolerance"])
    return CurrentPathSidecar(
        specs=specs,
        cases=cases,
        trace_width_tolerances=tolerances,
        loops=loops,
        measurements=measurements,
        barrel_plating=barrel_plating,
    )


def load_current_path_specs(path: str | Path) -> list[CurrentPathSpec]:
    """Load declared current-path specs from a JSON sidecar file."""
    text = Path(path).read_text()
    return parse_current_path_specs(json.loads(text))


def load_current_path_sidecar(path: str | Path) -> CurrentPathSidecar:
    """Load declared paths, operating cases and loops from a JSON sidecar file."""
    return parse_current_path_sidecar(json.loads(Path(path).read_text()))


def dump_current_path_specs(
    specs: Sequence[CurrentPathSpec],
    cases: Sequence[OperatingCase] = (),
    trace_width_tolerances: TraceWidthToleranceOverrides | None = None,
    measurements: Sequence[MeasurementSpec] = (),
    loops: Sequence[OperatingLoop] = (),
    barrel_plating: BarrelPlatingSpec | None = None,
) -> dict[str, object]:
    """Serialize specs (and any optional sections) back to the sidecar form.

    An empty section is omitted, so a sidecar without it re-emits exactly as
    before the section existed.
    """
    payload: dict[str, object] = {"paths": [spec.to_dict() for spec in specs]}
    if cases:
        payload["cases"] = [case.to_dict() for case in cases]
    if loops:
        payload["loops"] = [loop.to_dict() for loop in loops]
    if trace_width_tolerances:
        section = trace_width_tolerances.to_dict()
        if section:
            payload["trace_width_tolerance"] = section
    if barrel_plating is not None:
        payload["barrel_plating"] = barrel_plating.to_dict()
    if measurements:
        payload["measurements"] = [measurement.to_dict() for measurement in measurements]
    return payload


# The bare, board-agnostic sidecar name. Mirrors
# ``kicad_tools.sidecars.NET_CLASS_MAP_SIDECAR_BASENAME`` -- declared,
# committed board metadata (not a waiver list, which is why this follows
# the un-prefixed ``net_class_map.json`` naming convention rather than the
# leading-dot ``.kct_waivers.json`` / ``.courtyard_waivers.json`` style used
# for opt-in suppression sidecars).
CURRENT_PATHS_SIDECAR_BASENAME = "current_paths.json"


def _current_paths_sidecar_names(pcb_stem: str) -> list[str]:
    """Sidecar filenames to probe in one directory, in probe order.

    Mirrors ``kicad_tools.sidecars.net_class_map_sidecar_names``: the
    stem-keyed name (``<pcb_stem>.current_paths.json``) wins over the bare
    ``current_paths.json`` within a directory, since it is evidence about
    *this* board rather than a generic file.
    """
    if not pcb_stem:
        return [CURRENT_PATHS_SIDECAR_BASENAME]
    return [f"{pcb_stem}.{CURRENT_PATHS_SIDECAR_BASENAME}", CURRENT_PATHS_SIDECAR_BASENAME]


def current_paths_sidecar_candidates(pcb_path: str | Path) -> list[Path]:
    """Enumerate candidate ``current_paths.json`` sidecar paths for a board.

    Mirrors :func:`kicad_tools.sidecars.net_class_map_sidecar_candidates`
    exactly: the board directory, a sibling ``output/``, and
    ``../output/``, crossed with the stem-keyed-then-bare name order from
    :func:`_current_paths_sidecar_names`, de-duplicated and nearer
    directories winning over farther ones.

    Args:
        pcb_path: Path to the ``*.kicad_pcb`` being checked/routed.

    Returns:
        Candidate paths in probe order (existence not checked).
    """
    pcb_path = Path(pcb_path)
    pcb_dir = pcb_path.parent
    directories = [pcb_dir, pcb_dir / "output", pcb_dir.parent / "output"]
    names = _current_paths_sidecar_names(pcb_path.stem)
    candidates: list[Path] = []
    seen: set[Path] = set()
    for directory in directories:
        for name in names:
            candidate = directory / name
            if candidate in seen:
                continue
            seen.add(candidate)
            candidates.append(candidate)
    return candidates


def discover_current_paths_sidecar(pcb_path: str | Path) -> Path | None:
    """Return the first existing ``current_paths.json`` sidecar for a board.

    Args:
        pcb_path: Path to the ``*.kicad_pcb`` being checked/routed.

    Returns:
        The first candidate (from :func:`current_paths_sidecar_candidates`)
        that exists as a file, or ``None`` when none is found.
    """
    for candidate in current_paths_sidecar_candidates(pcb_path):
        if candidate.is_file():
            return candidate
    return None


@dataclass(frozen=True)
class ResolvedEndpoint:
    """A :class:`PathEndpoint` resolved against a loaded board."""

    ref: str
    pad: str
    position: tuple[float, float]
    net_number: int
    net_name: str


@dataclass(frozen=True)
class UnmodeledCopper:
    """One piece of same-net copper :func:`resolve_current_path` cannot model.

    :func:`_build_graph` builds its centerline graph from routed
    :class:`~kicad_tools.schema.pcb.Segment` tracks and via barrels only.
    A routed **arc** or a non-keepout same-net **zone/pour** is real
    current-carrying copper the graph never sees, and either can form a
    parallel return path around a declared linear branch -- see
    :func:`unmodeled_copper`.

    Attributes:
        kind: ``"arc"`` or ``"zone"``.
        layer: The copper layer this object occupies. Best-effort for a
            multi-layer zone (the first entry of its ``layers`` list).
        location: A representative ``(x, y)`` point in mm -- an arc's start
            point, or a zone's first boundary-polygon vertex -- for
            locating the object in audit/DRC output. Not a bounding shape.
    """

    kind: str
    layer: str
    location: tuple[float, float]


def _sexp_matches_net(node: SExp, net: Net | None, net_name: str) -> bool:
    """True if raw ``node``'s direct ``(net ...)`` child names ``net_name``.

    Mirrors :func:`_matches_net` for raw :class:`~kicad_tools.sexp.parser
    .SExp` nodes (e.g. routed arcs) that are never parsed into a dataclass
    carrying ``net_name``/``net_number`` attributes.
    """
    net_child = node.find_child("net")
    if net_child is None:
        return False
    return net_child.get_string(0) == net_name or (
        net is not None and net_child.get_int(0) == net.number
    )


def _matches_net(obj: Pad | Via | Zone | Segment, net: Net | None, net_name: str) -> bool:
    """True if a parsed ``Pad``/``Via``/``Zone``/``Segment`` object sits on ``net_name``."""
    return obj.net_name == net_name or (net is not None and obj.net_number == net.number)


def unmodeled_copper(pcb: PCB, net_name: str) -> list[UnmodeledCopper]:
    """Inventory same-net copper :func:`resolve_current_path`'s graph cannot see.

    Two kinds of real, current-carrying same-net copper are invisible to
    the bounded centerline model :func:`_build_graph` builds:

    * a routed track **arc** -- ``(arc ...)`` is never exposed as a
      :class:`~kicad_tools.schema.pcb.Segment`; and
    * a filled copper **pour** -- a non-keepout
      :class:`~kicad_tools.schema.pcb.Zone` on the declared net. A keepout
      rule area carries no copper and is excluded.

    Either can form a parallel return path around a declared linear
    branch, so a "resolved" single-path verdict is not evidence that the
    declared branch is the only route between its endpoints when this
    returns non-empty.

    Args:
        pcb: A loaded :class:`~kicad_tools.schema.pcb.PCB`.
        net_name: The net to inventory.

    Returns:
        One :class:`UnmodeledCopper` per matching arc/zone (arcs first,
        then zones, each in board order). Empty when the net carries none.
    """
    net = pcb.get_net_by_name(net_name)
    found: list[UnmodeledCopper] = []

    for arc in pcb._sexp.find_all("arc"):
        if not _sexp_matches_net(arc, net, net_name):
            continue
        layer_node = arc.find_child("layer")
        layer = (layer_node.get_string(0) if layer_node is not None else None) or ""
        start_node = arc.find_child("start")
        if start_node is not None:
            location = (start_node.get_float(0) or 0.0, start_node.get_float(1) or 0.0)
        else:
            location = (0.0, 0.0)
        found.append(UnmodeledCopper(kind="arc", layer=layer, location=location))

    for zone in pcb.zones:
        if zone.keepout is not None or not _matches_net(zone, net, net_name):
            continue
        layer = zone.layers[0] if zone.layers else zone.layer
        location = zone.polygon[0] if zone.polygon else (0.0, 0.0)
        found.append(UnmodeledCopper(kind="zone", layer=layer, location=location))

    return found


# Resolution status values. Each is reported explicitly -- there is no
# implicit "resolved" default and no consumer is allowed to treat an
# absent/None status as "assume resolved" (fail-closed, per the issue's
# "endpoint mapping breaks -> fails closed" acceptance criterion).
STATUS_RESOLVED = "resolved"
STATUS_UNRESOLVED = "unresolved"
STATUS_AMBIGUOUS = "ambiguous"


@dataclass(frozen=True)
class ParallelGroup:
    """Deliberately doubled copper between two junctions (issue #8790).

    Attributes:
        branches: One tuple of segments per branch. Each branch lies on a
            single copper layer and follows the same route. Branches either
            sit on pairwise distinct layers, or share a layer only when
            their copper overlaps into one contiguous bar (issue #9542), so
            they share current as one wider conductor whose capacity is
            judged on the effective width :attr:`width_mm` reports.
    """

    branches: tuple[tuple[Segment, ...], ...]

    @property
    def segments(self) -> tuple[Segment, ...]:
        return tuple(seg for branch in self.branches for seg in branch)

    @property
    def same_layer(self) -> bool:
        """True when two branches share a copper layer (issue #9542)."""
        layers = [branch[0].layer for branch in self.branches]
        return len(layers) != len(set(layers))

    def _branches_by_layer(self) -> dict[str, list[tuple[Segment, ...]]]:
        """The per-layer grouping both :meth:`layer_widths` and :attr:`shape` read."""
        by_layer: dict[str, list[tuple[Segment, ...]]] = {}
        for branch in self.branches:
            by_layer.setdefault(branch[0].layer, []).append(branch)
        return by_layer

    def layer_widths(self) -> dict[str, float]:
        """Effective conductor width this group provides, per copper layer.

        Branches on distinct layers each contribute their own narrowest
        width, so a 2 x 1.0 mm two-layer bar reports 1.0 mm per layer.
        Branches on one layer overlap into a single bar whose width is the
        union extent of the merged copper -- centreline offset plus both
        half-widths, bounded below by the widest branch (issue #10016): two 1.0 mm tracks
        offset 0.6 mm are 1.6 mm of copper, not 2.0 mm.
        """
        widths: dict[str, float] = {}
        for layer, layer_branches in self._branches_by_layer().items():
            widths[layer] = (
                _merged_same_layer_width(layer_branches)
                if len(layer_branches) > 1
                else _branch_min_width(layer_branches[0])
            )
        return widths

    @property
    def shape(self) -> str:
        """How :attr:`width_mm` is composed (issue #9560).

        ``"summed"`` -- branches sit on pairwise distinct layers, so the
        figure is the sum of per-layer widths. ``"merged"`` -- every branch
        shares one copper layer, so the figure is a single bar's union
        extent. ``"merged+summed"`` -- both at once: some layer carries an
        overlapping pair while another carries a branch of its own, so the
        figure is merged within a layer and summed across layers, and
        neither word alone describes it. Derived from the same per-layer
        grouping :meth:`layer_widths` uses, so the label both surfaces
        print can never disagree with the figure it decorates.
        """
        by_layer = self._branches_by_layer()
        if all(len(branches) == 1 for branches in by_layer.values()):
            return "summed"
        return "merged" if len(by_layer) == 1 else "merged+summed"

    @property
    def width_mm(self) -> float:
        """The one width figure every surface reports for this group.

        The sum of :meth:`layer_widths` -- merged within a layer, summed
        across layers -- so ``min_width`` and ``path_ampacity`` can never
        print two different figures for one group.
        """
        return sum(self.layer_widths().values())

    def describe(self) -> str:
        parts = [
            f"{branch[0].layer} {min(seg.width for seg in branch):.3f}mm"
            for branch in self.branches
        ]
        return "parallel group " + " + ".join(parts)


def _branch_min_width(branch: Sequence[Segment]) -> float:
    """The branch's pinch width -- the width its capacity is judged on."""
    return min(seg.width for seg in branch)


def _max_branch_distance(a: Sequence[Segment], b: Sequence[Segment]) -> float:
    """Largest nearest-centreline distance between two branches.

    For each endpoint of either branch's segments, the distance to the
    closest segment of the other branch; the maximum over both directions.
    For two branches that step sideways then run parallel, this is their
    centreline offset (the step's pad-end endpoints sit at distance zero).
    """

    def one_way(src: Sequence[Segment], dst: Sequence[Segment]) -> float:
        return max(
            min(point_to_segment_distance(*point, *ref.start, *ref.end) for ref in dst)
            for seg in src
            for point in (seg.start, seg.end)
        )

    return max(one_way(a, b), one_way(b, a))


def _track_contains(carrier: Segment, track: Segment) -> bool:
    """Both end disks inside the same convex copper stroke prove full containment."""
    margin = (carrier.width - track.width) / 2
    return (
        carrier.layer == track.layer
        and margin > 0
        and all(
            point_to_segment_distance(*point, *carrier.start, *carrier.end) <= margin
            for point in (track.start, track.end)
        )
    )


def _without_buried_arms(groups: list[ParallelGroup]) -> tuple[list[ParallelGroup], set[int]]:
    """In a proved parallel group, discard arms wholly inside another arm's copper."""

    measured = []
    buried: set[int] = set()
    retained: set[int] = set()
    for group in groups:
        if not group.same_layer:
            measured.append(group)
            retained.update(id(s) for s in group.segments)
            continue
        arms = []
        for branch in group.branches:
            if any(
                other is not branch
                and all(any(_track_contains(c, s) for c in other) for s in branch)
                for other in group.branches
            ):
                buried.update(id(s) for s in branch)
            else:
                arms.append(branch)
                retained.update(id(s) for s in branch)
        if len(arms) > 1:
            measured.append(ParallelGroup(tuple(arms)))
    return measured, buried - retained


def _merged_same_layer_width(branches: Sequence[Sequence[Segment]]) -> float:
    """Union extent of overlapping same-layer branches (issue #9542).

    The extreme ordered pair of branches sets the extent: their centreline
    offset plus both pinch half-widths. Exact for parallel straight runs of
    any widths; only reached from :meth:`ParallelGroup.layer_widths` with
    two or more branches on one layer.
    """
    width = max(_branch_min_width(branch) for branch in branches)
    for i, a in enumerate(branches):
        for b in branches[i + 1 :]:
            width = max(
                width,
                _max_branch_distance(a, b)
                + _branch_min_width(a) / 2.0
                + _branch_min_width(b) / 2.0,
            )
    return width


def _segment_midpoint(segment: Segment) -> tuple[float, float]:
    """Midpoint of ``segment`` in **board** coordinates (mm).

    Board coordinates, like every other position this module reports
    (:attr:`LayerChange.position`, the ambiguity witness): a consumer that
    prints sheet coordinates adds the board origin itself (#8798).
    """
    (x1, y1), (x2, y2) = segment.start, segment.end
    return (
        round((x1 + x2) / 2.0, _POSITION_DECIMALS),
        round((y1 + y2) / 2.0, _POSITION_DECIMALS),
    )


@dataclass(frozen=True)
class MinimumWidth:
    """The narrowest copper on a resolved path (issue #8917).

    Attributes:
        width_mm: The narrowest width along the whole path. A deliberately
            doubled stretch (:class:`ParallelGroup`) contributes
            :attr:`ParallelGroup.width_mm` -- the same expression
            ``path_ampacity`` prints for that group -- not one branch's
            width, so a 2 x 1.0 mm run counts as 2.0 mm rather than 1.0 mm,
            and two overlapping 1.0 mm F.Cu tracks offset 0.6 mm count as
            1.6 mm of merged copper (#9542).
        layer: Copper layer of the element that set ``width_mm``. For a
            parallel group, the layer of its narrowest branch's pinch
            segment.
        position: Midpoint of that segment, in **board** coordinates (mm).
        parallel_group: True when ``width_mm`` is a group's effective width,
            so a reader never mistakes it for one trace's width.
        shape: The group's width composition (:attr:`ParallelGroup.shape` --
            ``"merged"`` / ``"summed"`` / ``"merged+summed"``) when
            ``parallel_group`` is True, so both label surfaces print the
            same derivation the figure was computed with; ``None`` for a
            single segment, whose width is its own (#9557, #9560).
    """

    width_mm: float
    layer: str
    position: tuple[float, float]
    parallel_group: bool = False
    shape: str | None = None


#: Tolerance (mm) for the barrels of one layer change to count as a straight
#: row, and for their rail copper and ports to count as on the row axis, in
#: the per-barrel current-sharing estimate of Issue #10958. Ten times the
#: 0.01 mm write grid the placer rounds via centres to, so a hand-placed row
#: still qualifies, and far below any annular ring, so a barrel genuinely off
#: the line never joins the ladder.
_ROW_AXIS_TOLERANCE_MM = 0.1


@dataclass(frozen=True)
class ViaRowRail:
    """The rail copper of one joined layer along a straight via row.

    Attributes:
        layer: The copper layer this rail is on.
        port_mm: Station (mm from the first barrel, along the row) where the
            path's current enters or leaves this rail: a feeder joining it,
            or a pad of the net the rail runs into.
        spans: ``(from_mm, to_mm, width_mm)`` per stretch of path copper on
            the row axis, contiguous stretches of one width listed apart so
            a consumer can split the rail where its section changes.
    """

    layer: str
    port_mm: float
    spans: tuple[tuple[float, float, float], ...]


@dataclass(frozen=True)
class ViaRowGeometry:
    """What a resistive current-sharing estimate of a straight row needs.

    Issue #10958: ``current_capacity_a`` presumes the barrels of a change
    share equally; with resistive copper between them they do not. When the
    barrels are collinear and each joined layer has exactly one place where
    the path's current enters or leaves its rail, the row is a 1-D ladder
    and this records its stations. :class:`LayerChange.row` carries it;
    ``None`` there means the row is outside that model.

    Attributes:
        origin: Board position of station ``0.0``, the first barrel.
        direction: Unit vector along the row, from the first to the last
            barrel.
        barrels: ``(station_mm, drill_mm)`` per barrel, in station order.
        rails: One :class:`ViaRowRail` per joined layer, in
            ``(from_layer, to_layer)`` order.
        barrel_length_mm: Plated length of one barrel, from the stackup.
    """

    origin: tuple[float, float]
    direction: tuple[float, float]
    barrels: tuple[tuple[float, float], ...]
    rails: tuple[ViaRowRail, ViaRowRail]
    barrel_length_mm: float

    def station(self, point: tuple[float, float]) -> float:
        """Position of ``point`` along the row axis (mm from the first barrel)."""
        return _row_station(self.origin, self.direction, point)

    def offset(self, point: tuple[float, float]) -> float:
        """Distance of ``point`` from the row axis (mm)."""
        return _row_offset(self.origin, self.direction, point)

    def on_axis(self, *points: tuple[float, float]) -> bool:
        """True when every ``point`` lies on the row axis."""
        return all(self.offset(point) <= _ROW_AXIS_TOLERANCE_MM for point in points)

    def at(self, station_mm: float) -> tuple[float, float]:
        """Board position of a station."""
        return (
            self.origin[0] + self.direction[0] * station_mm,
            self.origin[1] + self.direction[1] * station_mm,
        )


def _barrel_length_mm(pcb: PCB, layers: tuple[str, str]) -> float:
    """Plated length (mm) of a barrel joining ``layers``, from the stackup."""
    from kicad_tools.physics.stackup import Stackup

    try:
        stackup = Stackup.from_pcb(pcb)
        names = [stack.name for stack in stackup.layers]
        if any(layer not in names for layer in layers):
            return 0.0
        first, last = sorted(names.index(layer) for layer in layers)
        thickness = sum(stack.thickness_mm for stack in stackup.layers[first : last + 1])
    except (ValueError, AttributeError, TypeError):
        return 0.0
    return max(thickness, 0.0)


def _row_station(
    origin: tuple[float, float], direction: tuple[float, float], point: tuple[float, float]
) -> float:
    """Position of ``point`` along the row axis through ``origin`` (mm)."""
    return round(
        (point[0] - origin[0]) * direction[0] + (point[1] - origin[1]) * direction[1],
        _COORD_DECIMALS,
    )


def _row_offset(
    origin: tuple[float, float], direction: tuple[float, float], point: tuple[float, float]
) -> float:
    """Distance of ``point`` from the row axis through ``origin`` (mm)."""
    return abs((point[0] - origin[0]) * direction[1] - (point[1] - origin[1]) * direction[0])


def _pad_centre(fp: Footprint, pad: Pad) -> tuple[float, float]:
    """A pad's anchor in board coordinates (the frame of routed segments)."""
    from kicad_tools.core.geometry import rotate_pad_offset

    offset = rotate_pad_offset(pad.position[0], pad.position[1], fp.rotation)
    return (fp.position[0] + offset[0], fp.position[1] + offset[1])


def _pad_copper_centre(fp: Footprint, land: Pad) -> tuple[float, float]:
    """A pad land's copper centre: its anchor plus the land's offset, turned by its angle."""
    from kicad_tools.core.geometry import rotate_pad_offset

    x, y = _pad_centre(fp, land)
    ox, oy = rotate_pad_offset(land.drill_offset[0], land.drill_offset[1], land.rotation)
    return (x + ox, y + oy)


def _via_row_geometry(
    pcb: PCB,
    net: Net | None,
    net_name: str,
    segments: Sequence[Segment],
    vias: Sequence[Via],
    layers: tuple[str, str],
) -> tuple[ViaRowGeometry | None, str]:
    """Straight-row geometry for the per-barrel sharing estimate (Issue #10958).

    ``vias`` are the proved-parallel barrels of one change and ``segments``
    the resolved path's copper. Returns the :class:`ViaRowGeometry`, or
    ``None`` and the reason the row is outside the ladder model: fewer than
    two barrels (nothing to share), barrels not in a straight line, a rail
    that runs under a pad or through another via, or a joined layer where
    the current can enter or leave its rail at more than one place or
    nowhere -- so the transfer through the barrels is not a feed at one
    station and a drain at another.

    A layer's rail is its path copper on the row axis touching a barrel,
    plus every collinear piece that copper runs into. Its port is where the
    rest of the path meets that rail: a pad of the net a rail piece ends
    in, or the on-axis endpoint of a feeder -- a feeder landing on a
    barrel's land rather than its centre counts at that barrel's station.
    """
    if len(vias) < 2:
        return None, ""
    tol = _ROW_AXIS_TOLERANCE_MM
    (ax, ay), (bx, by) = max(
        ((a.position, b.position) for a in vias for b in vias),
        key=lambda pair: math.dist(pair[0], pair[1]),
    )
    length = math.dist((ax, ay), (bx, by))
    if length <= _PAD_EPS:
        return None, "the barrels share one position"
    ux, uy = (bx - ax) / length, (by - ay) / length
    head = (ax, ay)
    direction = (ux, uy)

    def along(point: tuple[float, float]) -> float:
        return _row_station(head, direction, point)

    def across(point: tuple[float, float]) -> float:
        return _row_offset(head, direction, point)

    if any(across(via.position) > tol for via in vias):
        return None, "the barrels are not in a straight line"
    base = min(along(via.position) for via in vias)
    origin: tuple[float, float] = (ax + ux * base, ay + uy * base)

    def station(point: tuple[float, float]) -> float:
        return _row_station(origin, direction, point)

    def offset(point: tuple[float, float]) -> float:
        return _row_offset(origin, direction, point)

    def point_at(station_mm: float) -> tuple[float, float]:
        return (origin[0] + ux * station_mm, origin[1] + uy * station_mm)

    barrels = tuple(sorted((station(via.position), via.drill) for via in vias))
    row_lo, row_hi = barrels[0][0], barrels[-1][0]

    def copper_on(item: Pad | Via, layer: str) -> bool:
        return "*.Cu" in item.layers or layer in item.layers

    pads = [
        (fp, pad)
        for fp in pcb.footprints
        for pad in fp.pads
        if _matches_net(pad, net, net_name) and any(copper_on(pad, l) for l in layers)
    ]
    others = [
        via
        for via in pcb.vias
        if _matches_net(via, net, net_name) and all(via is not v for v in vias)
    ]

    rails: list[ViaRowRail] = []
    for layer in layers:
        pieces: list[tuple[float, float, float]] = []
        for seg in segments:
            if seg.layer != layer or seg.width <= 0:
                continue
            if offset(seg.start) > tol or offset(seg.end) > tol:
                continue
            lo, hi = sorted((station(seg.start), station(seg.end)))
            if hi - lo > _PAD_EPS:
                pieces.append((lo, hi, seg.width))
        connected = [p for p in pieces if p[1] > row_lo - tol and p[0] < row_hi + tol]
        rest = [p for p in pieces if p not in connected]
        grown = True
        while grown:
            grown = False
            for piece in list(rest):
                if any(
                    piece[0] <= other[1] + tol and other[0] <= piece[1] + tol for other in connected
                ):
                    connected.append(piece)
                    rest.remove(piece)
                    grown = True

        layer_pads = [
            (fp, land)
            for fp, pad in pads
            if copper_on(pad, layer) and (land := _pad_land_on(pad, layer)) is not None
        ]
        for fp, land in layer_pads:
            if any(_physical_pad_covers(fp, land, point_at(s)) for s, _ in barrels):
                return None, f"the row runs under a pad on {layer}"
            # The land's inscribed disc: where it covers a rail piece's
            # interior, without reaching either of its ends, the rail runs
            # through the pad and the current leaves it over that stretch.
            copper_centre = _pad_copper_centre(fp, land)
            offset_pad = offset(copper_centre)
            radius = min(float(land.size[0]), float(land.size[1])) / 2.0
            if offset_pad > radius:
                continue
            centre = station(copper_centre)
            half = math.sqrt(radius * radius - offset_pad * offset_pad)
            for lo, hi, _ in connected:
                covered = (max(centre - half, lo), min(centre + half, hi))
                if covered[0] < covered[1] and covered[0] > lo + tol and covered[1] < hi - tol:
                    return None, f"the {layer} rail passes through a pad"
        for via in others:
            if offset(via.position) <= tol and any(
                lo - tol <= station(via.position) <= hi + tol for lo, hi, _ in connected
            ):
                return None, f"the {layer} rail runs through another via"

        ports: set[float] = set()
        for lo, hi, _ in connected:
            for end in (lo, hi):
                if any(_physical_pad_covers(fp, land, point_at(end)) for fp, land in layer_pads):
                    ports.add(end)
        for seg in segments:
            if seg.layer != layer:
                continue
            on_axis = [offset(end) <= tol for end in (seg.start, seg.end)]
            if all(on_axis):
                continue
            if any(on_axis):
                at = station(seg.start if on_axis[0] else seg.end)
                if any(lo - tol <= at <= hi + tol for lo, hi, _ in connected) or any(
                    abs(at - barrel) <= tol for barrel, _ in barrels
                ):
                    ports.add(at)
            else:
                # A feeder landing on a barrel's land rather than its centre.
                for point in (seg.start, seg.end):
                    for via in vias:
                        if math.dist(point, via.position) < via.size / 2.0:
                            ports.add(station(via.position))
        distinct: list[float] = []
        for at in sorted(ports):
            if not distinct or at - distinct[-1] > tol:
                distinct.append(at)
        if len(distinct) != 1:
            return None, (
                f"the current can enter or leave the {layer} rail at {len(distinct)} places, "
                "not exactly one"
            )
        port = distinct[0]
        window_lo, window_hi = min(port, row_lo), max(port, row_hi)
        spans = tuple(
            (max(lo, window_lo), min(hi, window_hi), width)
            for lo, hi, width in sorted(connected)
            if min(hi, window_hi) - max(lo, window_lo) > _PAD_EPS
        )
        rails.append(ViaRowRail(layer, port, spans))

    barrel_length = _barrel_length_mm(pcb, layers)
    if barrel_length <= 0:
        return None, "the stackup gives no barrel length"
    return ViaRowGeometry(origin, direction, barrels, (rails[0], rails[1]), barrel_length), ""


@dataclass(frozen=True)
class LayerChange:
    """One layer change on a resolved path, with the vias that carry it.

    Attributes:
        position: Centroid of all parallel vias, centreline and tie (mm).
        from_layer: Layer of the first path segment touching the vias.
        to_layer: The other layer the path continues on.
        vias: ``(position, drill, pad_diameter)`` per parallel via admitted
            by centreline contact -- grouped array members and packed tie
            rows. Off-centreline tie vias (#9561) are in :attr:`tie_vias`.
        tie_vias: Off-centreline same-net vias proved parallel to a
            :attr:`vias` member (pad overlap with continuous path copper on
            both joined layers, chained within the tie bound, #9561). Empty
            unless the change grew through the tie pass.
        excluded_tie_vias: ``(reason, count)`` per reason for nearby
            same-net vias the tie pass rejected (off the copper, not
            spanning both layers, beyond the tie bound), so a finding can
            say why stitching did not clear it. Empty when nothing nearby
            was rejected.
        row: The straight-row geometry a per-barrel current-sharing estimate
            needs (Issue #10958), when the barrels are collinear and each
            joined layer has one place where the path's current enters or
            leaves its rail. ``None`` for a single barrel and for a row
            outside that model -- see :attr:`row_unavailable_reason`.
        plated_pad: Physical component pad responsible for a series plated-hole transfer.
        row_unavailable_reason: Why :attr:`row` is ``None`` for a change of
            two or more barrels; empty otherwise.
    """

    position: tuple[float, float]
    from_layer: str
    to_layer: str
    vias: tuple[tuple[tuple[float, float], float, float], ...]
    tie_vias: tuple[tuple[tuple[float, float], float, float], ...] = ()
    excluded_tie_vias: tuple[tuple[str, int], ...] = ()
    row: ViaRowGeometry | None = None
    row_unavailable_reason: str = ""
    plated_pad: str | None = None

    @property
    def count(self) -> int:
        return len(self.vias) + len(self.tie_vias)

    @property
    def centreline_count(self) -> int:
        """Parallel vias admitted by centreline contact (not tie vias)."""
        return len(self.vias)

    @property
    def drill(self) -> float:
        return min(v[1] for v in (*self.vias, *self.tie_vias))

    @property
    def pad_diameter(self) -> float:
        return min(v[2] for v in (*self.vias, *self.tie_vias))

    def current_capacity_a(
        self,
        *,
        plating_mm: float = VIA_PLATING_THICKNESS_MM,
        bore_minus_mm: float = 0.0,
    ) -> float:
        """Summed barrel capacity (A) of the parallel vias (issue #8745).

        ``plating_mm`` is the assumed hole-wall copper (the 20 um model
        default) and ``bore_minus_mm`` the lower finished-bore tolerance
        subtracted from every drill (Issue #11476); the defaults keep the
        nominal-bore, default-wall figure.
        """
        return sum(
            via_barrel_current_capacity(max(0.0, v[1] - bore_minus_mm), plating_mm=plating_mm)
            for v in (*self.vias, *self.tie_vias)
        )


#: Clearance allowance (mm) in the packed tie-row gap bound of
#: :func:`_layer_changes` (#8950), used only when no ``design_rules`` reach
#: that function: two neighbouring row vias may sit at most an average pad
#: diameter plus this apart. When rules are supplied (#8992) the bound is
#: derived from the placer's own same-net spacing rule instead, so a
#: widened ``min_clearance_mm`` can no longer place a row that then fails
#: to group. Both bounds sit well under the distributed stitching pitch of
#: ``STITCH_PITCH_MM = 5.0`` mm.
_TIE_ROW_GAP_CLEARANCE_MM = 0.5

#: Slack (mm) on top of the derived packed-row gap bound (#8992): the
#: placer rounds both via centres to the 0.01 mm write grid, so a written
#: pair's gap can drift up to 0.01 mm past the nominal spacing. Five times
#: that absorbs the drift while staying negligible against the 5.0 mm
#: distributed-stitch pitch the bound must never reach.
_TIE_ROW_GAP_TOLERANCE_MM = 0.05

#: Centre-distance cap (mm) for admitting an off-centreline same-net via
#: (a "tie via") into an existing layer change's parallel group (#9561):
#: the via must sit at most this far from a via already counted in that
#: change -- a centreline via or an already-admitted tie via, so a spread
#: row chains -- which keeps a via far down the bar or in series elsewhere
#: on the net out. The cap sits above the widest hand-placed tie gap
#: reported (within 3.2 mm, #9561) and below the 5.0 mm distributed-stitch
#: pitch, and is always paired with the both-layer shared-copper proof in
#: :func:`_layer_changes`, so distance alone never admits a via.
_TIE_VIA_LINK_MAX_MM = 3.5


def _via_covered_by_end(via: Via, seg: Segment, end: tuple[float, float]) -> bool:
    """The endpoint is on the via land and its round cap surrounds the whole bore."""
    if not 0 < via.drill < via.size:
        return False
    distance = math.dist(end, via.position)
    return distance <= via.size / 2 and distance + via.drill / 2 < seg.width / 2


def _layer_changes(
    pcb: PCB,
    net_name: str,
    segments: Sequence[Segment],
    arrays: Sequence[_ViaArray] = (),
    design_rules: DesignRules | None = None,
) -> tuple[LayerChange, ...]:
    """Layer changes on a resolved path, ordered along ``segments``.

    A same-net via is a layer-change via when path segments on two different
    layers both touch it. Only vias that are *proved parallel* share a
    change: the members of one ``_ViaArray`` (already established by
    ``resolve_current_path``) are one change whose capacity is summed, and so
    is a packed tie row -- a maximal run of layer-change vias that sits on
    continuous path copper of both joined layers, close enough together to
    act as one structure, with a via where a parallel branch begins or ends
    among them (#8950). Both layers' copper runs over the whole row, so the
    transfer is distributed across the barrels, not series through one.
    Every other layer-change via is its own change, in path order -- vias in
    series each carry the full path current, however close together they sit.

    When ``design_rules`` is given, the packed-row gap bound is the same
    same-net via spacing rule ``reinforce`` places rows by (#8992), plus
    :data:`_TIE_ROW_GAP_TOLERANCE_MM` and capped at half the distributed
    stitch pitch, so vias at ``STITCH_PITCH_MM`` never group. Without it,
    the historical :data:`_TIE_ROW_GAP_CLEARANCE_MM` bound applies.

    A same-net via the 0.01 mm centreline test never sees can still be
    *proved parallel* to a change (#9561): a hand-placed tie via inside a
    wide bar whose pad overlaps one continuous path segment on each joined
    layer -- a segment both its pad and a counted via's pad touch -- is
    tied into both layers' copper between them, so the transfer is
    distributed across the barrels, not series through one. Such a via
    joins the first change (in path order) it chains to within
    :data:`_TIE_VIA_LINK_MAX_MM` of, directly or through an already-tied
    via. Vias near a change that fail the proof (off the copper on a
    layer, not spanning the pair, or on copper the change does not share)
    are recorded on :attr:`LayerChange.excluded_tie_vias` instead of
    counted, so a finding can say why they did not help.
    """
    net = pcb.get_net_by_name(net_name)
    array_of: dict[tuple[float, float], int] = {
        node[:2]: i for i, array in enumerate(arrays) for node in array.nodes
    }
    row_contacts = {pos: ids for array in arrays for pos, ids in array.track_contacts.items()}
    found: list[tuple[int, Via, str, str]] = []
    for via in pcb.vias:
        if not _matches_net(via, net, net_name):
            continue
        touching = [
            (i, seg.layer)
            for i, seg in enumerate(segments)
            if (
                id(seg) in row_contacts.get(_node_key(via.position), ())
                or point_to_segment_distance(*via.position, *seg.start, *seg.end) <= 0.01
                or any(_via_covered_by_end(via, seg, end) for end in (seg.start, seg.end))
            )
            and via_spans_layer(via.layers, seg.layer)
        ]
        layers = list(dict.fromkeys(layer for _, layer in touching))
        if len(layers) >= 2:
            found.append((min(i for i, _ in touching), via, layers[0], layers[1]))

    def _pad_on_copper(via: Via, seg: Segment) -> bool:
        """True when ``via``'s pad overlaps ``seg``'s width envelope."""
        return (
            point_to_segment_distance(*via.position, *seg.start, *seg.end)
            <= seg.width / 2.0 + via.size / 2.0
        )

    def _tie_link(anchor: Via, cand: Via, layers: tuple[str, str]) -> bool:
        """True when ``cand`` is proved parallel to ``anchor`` (#9561).

        Centres within the tie bound, and on each joined layer one path
        segment whose copper envelope overlaps both pads -- that shared
        stroke is continuous copper joining the two vias on that layer, so
        both layers' copper runs between them and the barrels split the
        transfer instead of carrying it in series.
        """
        if math.dist(anchor.position, cand.position) > _TIE_VIA_LINK_MAX_MM:
            return False
        return all(
            any(
                seg.layer == layer and _pad_on_copper(cand, seg) and _pad_on_copper(anchor, seg)
                for seg in segments
            )
            for layer in layers
        )

    def _row_terminus(item: tuple[int, Via, str, str]) -> bool:
        """True when a parallel branch begins or ends at this via (#8950).

        Geometric proxy: on exactly one joined layer every touching path
        segment stops at the via (the branch's copper ends there) while the
        other layer's copper passes through it.
        """
        via, layers = item[1], (item[2], item[3])
        directions: dict[str, list[tuple[float, float]]] = {}
        passing: set[str] = set()
        for seg in segments:
            if seg.layer not in layers or not via_spans_layer(via.layers, seg.layer):
                continue
            if point_to_segment_distance(*via.position, *seg.start, *seg.end) > 0.01:
                continue
            exits = directions.setdefault(seg.layer, [])
            near, far = sorted((seg.start, seg.end), key=lambda end: math.dist(end, via.position))
            if math.dist(near, via.position) > 0.01:
                passing.add(seg.layer)
                continue
            # Two pieces meeting at the barrel can continue through a bend.
            # Duplicate tracks leaving in the same direction still end here.
            dx, dy = far[0] - near[0], far[1] - near[1]
            length = math.hypot(dx, dy)
            if length <= _PAD_EPS:
                continue
            dx, dy = dx / length, dy / length
            if any(math.dist((dx, dy), previous) > _PAD_EPS for previous in exits):
                passing.add(seg.layer)
            exits.append((dx, dy))
        return len(directions) == 2 and len(passing) == 1

    def _row_gap_bound(a: tuple[int, Via, str, str], b: tuple[int, Via, str, str]) -> float:
        """Max centre distance for vias ``a``/``b`` to share one packed row.

        Rules-free callers keep the historical average-pad-plus-allowance
        bound (#8950). With ``design_rules`` (#8992) the bound is the same
        same-net via spacing rule the placer uses (copper clearance floored
        by hole-to-hole, plus the write guard), so a row placed at that
        spacing always groups however wide the clearance is; the cap keeps
        distributed stitches at ``STITCH_PITCH_MM`` out even for rule sets
        wide enough to push the spacing toward the pitch.
        """
        if design_rules is None:
            return (a[1].size + b[1].size) / 2.0 + _TIE_ROW_GAP_CLEARANCE_MM
        from kicad_tools.cli.stitch_cmd import _same_net_via_spacing
        from kicad_tools.pcb.reinforce import STITCH_PITCH_MM

        spacing = max(
            _same_net_via_spacing(
                a[1].size,
                design_rules.min_clearance_mm,
                a[1].drill,
                design_rules.min_hole_to_hole_mm,
            ),
            _same_net_via_spacing(
                b[1].size,
                design_rules.min_clearance_mm,
                b[1].drill,
                design_rules.min_hole_to_hole_mm,
            ),
        )
        return min(spacing + _TIE_ROW_GAP_TOLERANCE_MM, STITCH_PITCH_MM / 2.0)

    def _row_link(a: tuple[int, Via, str, str], b: tuple[int, Via, str, str]) -> bool:
        """True when vias ``a``/``b`` could sit in one packed tie row.

        Same layer pair, centres within the packed-row gap bound (see
        :func:`_row_gap_bound` -- always well under the distributed stitch
        pitch), and one path segment on each joined layer touching both vias,
        so both layers' copper runs continuously between them.
        """
        if {a[2], a[3]} != {b[2], b[3]}:
            return False
        if math.dist(a[1].position, b[1].position) > _row_gap_bound(a, b):
            return False
        return all(
            any(
                seg.layer == layer
                and point_to_segment_distance(*a[1].position, *seg.start, *seg.end) <= 0.01
                and point_to_segment_distance(*b[1].position, *seg.start, *seg.end) <= 0.01
                for seg in segments
            )
            for layer in (a[2], a[3])
        )

    singles = {
        n: item for n, item in enumerate(found) if _node_key(item[1].position) not in array_of
    }
    row_of: dict[int, int] = {}
    # Grow only from a proved branch terminus. Path order can put the entry
    # next to the far end of the row even when its nearest neighbour links.
    for root, item in singles.items():
        if root in row_of or not _row_terminus(item):
            continue
        row_of[root] = root
        frontier = [item]
        while frontier:
            anchor = frontier.pop()
            for n, candidate in singles.items():
                if n not in row_of and _row_link(anchor, candidate):
                    row_of[n] = root
                    frontier.append(candidate)
    groups: dict[object, list[tuple[int, Via, str, str]]] = {}
    for n, item in enumerate(found):
        idx = array_of.get(_node_key(item[1].position))
        row_id = row_of.get(n)
        groups.setdefault(
            ("array", idx)
            if idx is not None
            else ("row", row_id)
            if row_id is not None
            else ("via", n),
            [],
        ).append(item)

    # Off-centreline tie vias (#9561): same-net vias the centreline test
    # never admitted, chained into the changes they are proved parallel to.
    ordered_groups = sorted(groups.values(), key=lambda c: min(m[0] for m in c))
    for c in ordered_groups:
        c.sort(key=lambda m: m[0])
    found_ids = {id(item[1]) for item in found}
    pending = [
        via for via in pcb.vias if id(via) not in found_ids and _matches_net(via, net, net_name)
    ]
    admitted: list[list[Via]] = [[] for _ in ordered_groups]
    for gi, c in enumerate(ordered_groups):
        pair = (c[0][2], c[0][3])
        anchors = [m[1] for m in c]
        anchors.extend(admitted[gi])
        grown = True
        while grown:
            grown = False
            for via in list(pending):
                if not all(via_spans_layer(via.layers, layer) for layer in pair):
                    continue
                if any(_tie_link(anchor, via, pair) for anchor in anchors):
                    anchors.append(via)
                    admitted[gi].append(via)
                    pending.remove(via)
                    grown = True

    def _shares_change_copper(via: Via, anchors: list[Via], layer: str) -> bool:
        """True when a path segment on ``layer`` carries copper shared by
        ``via`` and an anchor via -- the change's own copper reaches it."""
        return any(
            seg.layer == layer
            and _pad_on_copper(via, seg)
            and any(_pad_on_copper(a, seg) for a in anchors)
            for seg in segments
        )

    excluded: list[dict[str, int]] = [{} for _ in ordered_groups]
    for gi, c in enumerate(ordered_groups):
        pair = (c[0][2], c[0][3])
        anchors = [m[1] for m in c] + admitted[gi]
        for via in pending:
            near = any(
                math.dist(via.position, anchor.position) <= _TIE_VIA_LINK_MAX_MM
                for anchor in anchors
            )
            if not all(via_spans_layer(via.layers, layer) for layer in pair):
                if near:
                    reason = "not spanning both layers"
                    excluded[gi][reason] = excluded[gi].get(reason, 0) + 1
                continue
            if not all(_shares_change_copper(via, anchors, layer) for layer in pair):
                if near:
                    reason = "off the bar copper"
                    excluded[gi][reason] = excluded[gi].get(reason, 0) + 1
            else:
                reason = f"beyond the {_TIE_VIA_LINK_MAX_MM:g}mm tie bound"
                excluded[gi][reason] = excluded[gi].get(reason, 0) + 1

    changes = []
    for gi, c in enumerate(ordered_groups):
        positions = [m[1].position for m in c] + [v.position for v in admitted[gi]]
        pair = (c[0][2], c[0][3])
        row, row_reason = _via_row_geometry(
            pcb, net, net_name, segments, [m[1] for m in c] + admitted[gi], pair
        )
        changes.append(
            LayerChange(
                position=(
                    round(sum(p[0] for p in positions) / len(positions), 4),
                    round(sum(p[1] for p in positions) / len(positions), 4),
                ),
                from_layer=pair[0],
                to_layer=pair[1],
                vias=tuple((m[1].position, m[1].drill, m[1].size) for m in c),
                tie_vias=tuple((v.position, v.drill, v.size) for v in admitted[gi]),
                excluded_tie_vias=tuple(excluded[gi].items()) if excluded[gi] else (),
                row=row,
                row_unavailable_reason=row_reason,
            )
        )
    return tuple(changes)


@dataclass(frozen=True)
class TraversedSpan:
    """One interval of an authored track the declared current traverses.

    ``lo``/``hi`` are arc distances (mm) from ``segment.start`` along its
    centreline. ``sign`` is ``+1`` when the path runs from the track's start
    towards its end and ``-1`` for the reverse -- independent of which way
    the board happens to store the track (Issue #10361).
    """

    segment: Segment
    lo: float
    hi: float
    sign: int


def _pad_side_copper(
    edge: _GraphEdge,
    fallback_layer: str,
    group_by_seg: dict[int, ParallelGroup],
) -> tuple[dict[str, float], bool]:
    """Participating per-layer effective widths and uniformity on one side of a pad hub."""
    seg = edge.segment
    group = group_by_seg.get(id(seg)) if seg is not None else None
    if group is None:
        width = round(seg.width, 2) if seg is not None else 0.0
        return {fallback_layer: width}, True
    widths = {layer: round(w, 2) for layer, w in group.layer_widths().items()}
    uniform = all(len({round(s.width, 2) for s in branch}) <= 1 for branch in group.branches)
    return widths, uniform


def _route_traversal(
    steps: Sequence[tuple[_Node, _Node, _GraphEdge]],
    graph: _CopperGraph | None = None,
    parallel_groups: Sequence[ParallelGroup] = (),
) -> tuple[
    tuple[TraversedSpan, ...], list[tuple[tuple[float, float], str, str]], list[LayerChange], str
]:
    """Directed track intervals and via-barrel hops of the BFS route.

    A step whose orientation cannot be recovered is left out; its copper then
    reaches the case evaluator as copper of unknown direction rather than as
    a guess.
    """
    spans: list[TraversedSpan] = []
    barrels: list[tuple[tuple[float, float], str, str]] = []
    pad_changes: list[LayerChange] = []
    group_by_seg: dict[int, ParallelGroup] = {
        id(seg): group for group in parallel_groups for seg in group.segments
    }
    previous: tuple[_Node, str, _GraphEdge] | None = None
    for node_from, node_to, edge in steps:
        if edge.ends is None or edge.roots is None:
            previous = None
            continue
        (a, b), (ra, rb) = edge.ends, edge.roots
        if (node_from, node_to) == (ra, rb):
            entered, left = a, b
        elif (node_from, node_to) == (rb, ra):
            entered, left = b, a
        else:
            previous = None
            continue
        # Pad contraction joins faces without emitting a barrel edge. Decide the
        # transfer from all participating copper on both sides of the hub rather
        # than whichever parallel branch BFS happened to walk first.
        pads = graph.plated_pads.get(node_from) if graph else None
        if previous and previous[0] == node_from and pads:
            in_widths, in_uniform = _pad_side_copper(previous[2], previous[1], group_by_seg)
            out_widths, out_uniform = _pad_side_copper(edge, entered[2], group_by_seg)
            in_layers, out_layers = set(in_widths), set(out_widths)
            if in_layers == out_layers:
                if len(in_layers) > 1 and not (
                    in_uniform and out_uniform and in_widths == out_widths
                ):
                    if len(pads) != 1:
                        return (
                            (),
                            [],
                            [],
                            "layer transfer crosses overlapping plated component pads",
                        )
                    label = pads[0][0]
                    return (
                        (),
                        [],
                        [],
                        f"layer transfer at {label} joins parallel branches; "
                        "current split through the plated pad barrel cannot be established",
                    )
            elif len(in_layers) > 1 or len(out_layers) > 1:
                if len(pads) != 1:
                    return (), [], [], "layer transfer crosses overlapping plated component pads"
                label = pads[0][0]
                return (
                    (),
                    [],
                    [],
                    f"layer transfer at {label} joins parallel branches; "
                    "current split through the plated pad barrel cannot be established",
                )
            else:
                if len(pads) != 1:
                    return (), [], [], "layer transfer crosses overlapping plated component pads"
                label, position, pad = pads[0]
                if pad.drill <= 0 or (pad.drill_size and pad.drill_size[0] != pad.drill_size[1]):
                    return (
                        (),
                        [],
                        [],
                        f"layer transfer at {label} requires a supported round plated hole",
                    )
                from_layer = next(iter(in_layers))
                to_layer = next(iter(out_layers))
                pad_changes.append(
                    LayerChange(
                        position,
                        from_layer,
                        to_layer,
                        ((position, pad.drill, min(pad.size)),),
                        plated_pad=label,
                    )
                )
                barrels.append((position, from_layer, to_layer))
        previous = (node_to, left[2], edge)
        seg = edge.segment
        if seg is None:
            barrels.append((entered[:2], entered[2], left[2]))
            continue
        t_in = math.dist(seg.start, _track_station(seg, entered[:2]))
        t_out = math.dist(seg.start, _track_station(seg, left[:2]))
        if abs(t_out - t_in) <= _PAD_EPS:
            continue
        spans.append(
            TraversedSpan(seg, min(t_in, t_out), max(t_in, t_out), 1 if t_out > t_in else -1)
        )
    return tuple(spans), barrels, pad_changes, ""


def _layer_change_directions(
    changes: Sequence[LayerChange], barrels: Sequence[tuple[tuple[float, float], str, str]]
) -> tuple[int, ...]:
    """``+1`` when the route crosses a change ``from_layer -> to_layer``, ``-1``
    for the reverse, ``0`` when the route's barrel hops do not establish it."""
    directions: list[int] = []
    for change in changes:
        positions = [v[0] for v in (*change.vias, *change.tie_vias)]
        hops = [
            (frm, to)
            for pos, frm, to in barrels
            if any(math.dist(pos, p) <= 0.01 for p in positions)
        ]
        if not hops:
            directions.append(0)
            continue
        net = (hops[0][0], hops[-1][1])
        if net == (change.from_layer, change.to_layer):
            directions.append(1)
        elif net == (change.to_layer, change.from_layer):
            directions.append(-1)
        else:
            directions.append(0)
    return tuple(directions)


@dataclass(frozen=True)
class _CapJoint:
    first: Segment
    second: Segment
    span: Segment
    pinch: tuple[float, float]


@dataclass(frozen=True)
class BranchProof:
    """A conservative branch proof for a tap on a verified doubled trunk (#10799).

    The declared source sits on a trunk of parallel rails and the sink hangs
    off it by one spur. Every source -> sink route is one rail arm followed
    by the same spur, so the split among the arms never has to be known: it
    is enough that each arm and the spur carry the *whole* declared current
    on their own (:func:`_prove_branches`).

    Attributes:
        takeoff: Board ``(x, y)`` of the junction where the spur leaves the
            trunk -- the one nearest the sink that every route crosses.
        takeoff_layer: Copper layer of the takeoff.
        arm_spans: One tuple of :class:`TraversedSpan` per rail arm: each
            simple route from the declared source to the takeoff, in route
            order, shortest first. Each span names the authored track and
            only the interval the route traverses of it. Via barrel hops are
            not listed.
        spur_spans: The one route from the takeoff to the declared sink, in
            route order, as traversed intervals.
    """

    takeoff: tuple[float, float]
    takeoff_layer: str
    arm_spans: tuple[tuple[TraversedSpan, ...], ...]
    spur_spans: tuple[TraversedSpan, ...]

    @property
    def arms(self) -> tuple[tuple[Segment, ...], ...]:
        """Each rail arm as copper clipped to the traversed intervals."""
        return tuple(tuple(_clipped(span) for span in arm) for arm in self.arm_spans)

    @property
    def spur(self) -> tuple[Segment, ...]:
        """The spur as copper clipped to the traversed intervals."""
        return tuple(_clipped(span) for span in self.spur_spans)

    def spans(self) -> tuple[TraversedSpan, ...]:
        """Every traversed interval of every arm and the spur, once each."""
        seen: dict[tuple[int, float, float], TraversedSpan] = {}
        for span in (*(s for arm in self.arm_spans for s in arm), *self.spur_spans):
            key = (id(span.segment), round(span.lo, 6), round(span.hi, 6))
            known = seen.get(key)
            if known is None:
                seen[key] = span
            elif known.sign != span.sign:
                # Two arms cross the same copper in opposite directions: no
                # direction is established for it.
                seen[key] = replace(known, sign=0)
        return tuple(seen.values())


def _clipped(span: TraversedSpan) -> Segment:
    """The traversed part of ``span.segment``, oriented along the route."""
    seg = span.segment
    length = _seg_length(seg)
    if length <= 0:
        return seg

    def at(t: float) -> tuple[float, float]:
        f = t / length
        return (
            seg.start[0] + (seg.end[0] - seg.start[0]) * f,
            seg.start[1] + (seg.end[1] - seg.start[1]) * f,
        )

    a, b = (span.lo, span.hi) if span.sign >= 0 else (span.hi, span.lo)
    return replace(seg, start=at(a), end=at(b))


@dataclass(frozen=True)
class PathResolution:
    """Outcome of resolving one :class:`CurrentPathSpec` against a board.

    Attributes:
        spec: The spec that was resolved.
        status: One of ``"resolved"``, ``"unresolved"`` (endpoint pad
            missing / moved off the declared net / no continuous copper
            between the endpoints), or ``"ambiguous"`` (the endpoints ARE
            connected, but the net's routed copper contains a loop
            reachable from them -- current could split across parallel
            branches, so a single linear path cannot be trusted).
        reason: Human-readable explanation. Empty only when resolved.
            Prose only -- it never quotes a coordinate (Issue #8928), so it
            is the same in every frame. A surface that wants to name the
            loop appends :func:`describe_witness` of :attr:`witness` with
            the origin it reports in.
        source: The resolved source endpoint, when resolvable.
        sink: The resolved sink endpoint, when resolvable.
        segments: The ordered copper segments covering this path. Only
            populated when ``status == "resolved"``.
        length_mm: Cumulative length of ``segments``.
        sense_taps: Copper recognised as a Kelvin sense tap off an endpoint
            pad (see :func:`_sense_tap_segments`). Deliberately NOT part of
            ``segments``: it carries no declared current, so the ampacity
            check and reinforcement never treat it as force copper.
    """

    spec: CurrentPathSpec
    status: str
    reason: str = ""
    source: ResolvedEndpoint | None = None
    sink: ResolvedEndpoint | None = None
    segments: tuple[Segment, ...] = ()
    length_mm: float = 0.0
    sense_taps: tuple[Segment, ...] = ()
    #: Ordered layer changes. A plated-junction ambiguity retains only independently
    #: proved series vias for the declared terminal-to-terminal contribution.
    layer_changes: tuple[LayerChange, ...] = ()
    #: For a loop/parallel ambiguity (issue #8368): the closing edge that
    #: proves the cycle, as ``{"kind": "segment"|"via", "layer", "start",
    #: "end"}`` / ``{"kind": "via", "position"}``, board-relative, plus
    #: ``"blocking_branches"`` when a doubled group failed to qualify, and
    #: ``"unmodeled_via_row_tracks"`` (layer, start, end, and uuid when the
    #: board has one) for a track that kept a via row a loop (Issue #11281).
    #: An unproved endpoint fanout reports its pad centre (kind "pad").
    #: An unmodeled terminal bond reports the single track end that missed a
    #: round PTH's whole barrel (kind "barrel_overlap": endpoint, role,
    #: position, track_uuid, layer, start, end, drill_mm, track_width_mm,
    #: center_offset_mm and the signed barrel_overlap_margin_mm, Issue #11457).
    #: A terminal rail tap reports a point in the shared copper outside
    #: the terminal land (kind "rail_contact", endpoint, layer and position).
    #: Rendered by :func:`describe_witness`. Empty otherwise.
    witness: dict[str, object] = field(default_factory=dict)
    #: Doubled-copper groups the resolution relied on to clear a cycle
    #: (issue #8790). Their segments are part of ``segments``.
    parallel_groups: tuple[ParallelGroup, ...] = ()
    #: For a loop ambiguity only (Issue #9725): the declared path's segments
    #: that every source-to-sink route crosses, so they carry the full
    #: declared current however the loop splits it. ``segments`` stays
    #: empty -- the path is not resolved -- and the ampacity check never
    #: reads this. Placement can also use the intervals in ``loop_free_spans``
    #: of an eligible declaration. Empty when a same-net pour or arc exists (it
    #: could bypass any of them) and for every other status.
    loop_free_segments: tuple[Segment, ...] = ()

    # A bonded pair of rounded ends can have less copper at its joint than
    # either authored track. Keep these measured sections distinct from PCB
    # segment identities used for attribution, coverage and reinforcement.
    cap_joints: tuple[_CapJoint, ...] = ()
    # Authored traces wholly inside the measured path copper carry no
    # independent width, but are accounted for by its declared path.
    overlaid_segments: tuple[Segment, ...] = ()
    # Traversed intervals of authored tracks that are eligible only in part
    # (a via-row interval or the exposed tail of a partially covered track).
    loop_free_spans: dict[int, tuple[Segment, ...]] = field(default_factory=dict)
    # Proved plated rows remain layer changes even when another part of the
    # path is ambiguous. Their drill can match the requested wire anchor.
    row_barrels: frozenset[tuple[float, float]] = frozenset()
    # One closing track per independent thin cycle attached at a single junction.
    off_path_loops: tuple[Segment, ...] = ()
    # Offset parallel arms entirely buried in a wider arm. Accounted for by
    # the audit, but they add neither a wire lane nor any measured section.
    buried_segments: tuple[Segment, ...] = ()
    # Directed intervals of the authored tracks the declared current rides
    # along the routed spine, and the direction (+1 from_layer -> to_layer,
    # -1 reverse, 0 not established) of each entry of ``layer_changes``.
    # Operating cases sum signed currents on these (Issue #10361).
    traversal: tuple[TraversedSpan, ...] = ()
    layer_change_directions: tuple[int, ...] = ()
    #: How a ``"conservative"`` :attr:`CurrentPathSpec.branch_check` was
    #: proved (Issue #10799); ``None`` for every other resolved path. The
    #: arms are the routes into the takeoff and the spur the one route out
    #: of it, and each is judged alone at the full declared current -- the
    #: :attr:`parallel_groups` here are the trunk's, never summed for this
    #: path's own check.
    branch_proof: BranchProof | None = None
    #: Whole tracks proved in series from the load to a shared terminal feed.
    #: Used for the declared contribution even when the full path is ambiguous.
    load_side_segments: tuple[Segment, ...] = ()

    @property
    def covered_segments(self) -> tuple[Segment, ...]:
        # A clipped measurement is not a whole board track. The placer
        # reconstructs it from its original identity and interval endpoints.
        spans = {id(s) for pieces in self.loop_free_spans.values() for s in pieces}
        return tuple(s for s in self.segments if id(s) not in spans) + self.overlaid_segments

    @property
    def ok(self) -> bool:
        return self.status == STATUS_RESOLVED

    @property
    def min_width(self) -> MinimumWidth | None:
        """Narrowest copper on this path, or ``None`` when not resolved (#8917).

        ``None`` -- never ``0`` -- for an ``unresolved``/``ambiguous`` path and
        for a resolved path with no segments: ``segments`` is populated only
        when the status is ``resolved``, so there is nothing to measure.

        Deliberately doubled copper is measured as one conductor, mirroring
        how ``path_ampacity`` judges it: a :class:`ParallelGroup` contributes
        a single candidate at :attr:`ParallelGroup.width_mm`, its effective
        width -- per layer, overlapping same-layer branches merge at their
        union extent while distinct layers each contribute their own narrowest
        width (#9542) -- the same expression that rule's own message prints.
        So a stretch doubled on two layers at 1.0 mm enters as 2.0 mm, not
        twice as 1.0 mm, and two overlapping 1.0 mm F.Cu tracks offset 0.6 mm
        enter as 1.6 mm of merged copper, not 2.0 mm. A proved
        :attr:`branch_proof` is the exception (Issue #10799): its arms are
        judged one at a time, so every segment enters at its own width.

        ``sense_taps`` are excluded by construction: a Kelvin sense tap is
        never part of ``segments``, so thin sense copper off an endpoint pad
        cannot become the reported minimum.

        Ties resolve to the first candidate in path order (and, within a
        group, to its first narrowest branch's first narrowest segment, as
        :meth:`ParallelGroup.describe` reports each branch).
        """
        if self.status != STATUS_RESOLVED:
            return None

        summed = self.branch_proof is None
        group_index: dict[int, int] = (
            {id(seg): i for i, group in enumerate(self.parallel_groups) for seg in group.segments}
            if summed
            else {}
        )

        def _group_candidate(group: ParallelGroup) -> MinimumWidth:
            # The one width figure every surface reports for this group
            # (``path_ampacity``'s message included), so the audit and the
            # check never report two different figures for one group.
            width = group.width_mm
            branch = min(group.branches, key=lambda b: min(seg.width for seg in b))
            pinch = min(branch, key=lambda seg: seg.width)
            return MinimumWidth(
                width_mm=width,
                layer=pinch.layer,
                position=_segment_midpoint(pinch),
                parallel_group=True,
                shape=group.shape,
            )

        candidates: list[MinimumWidth] = []
        seen: set[int] = set()
        for seg in self.segments:
            index = group_index.get(id(seg))
            if index is None:
                candidates.append(
                    MinimumWidth(
                        width_mm=seg.width,
                        layer=seg.layer,
                        position=_segment_midpoint(seg),
                    )
                )
            elif index not in seen:
                seen.add(index)
                candidates.append(_group_candidate(self.parallel_groups[index]))
        # Defensive: a group whose segments are all absent from ``segments``
        # would otherwise go unmeasured.
        candidates += [
            _group_candidate(group)
            for i, group in enumerate(self.parallel_groups)
            if summed and i not in seen and group.branches
        ]

        candidates.extend(
            MinimumWidth(width_mm=joint.span.width, layer=joint.span.layer, position=joint.pinch)
            for joint in self.cap_joints
        )
        if not candidates:
            return None
        return min(candidates, key=lambda c: c.width_mm)

    @property
    def series_layer_changes(self) -> tuple[LayerChange, ...]:
        """``layer_changes`` without the stitching vias inside doubled copper (#8916).

        A via that pins two branches of a :class:`ParallelGroup` together
        part-way along the run carries no series current: the path does not
        leave one layer for the other there, it continues on both. Such a via
        is recognised by geometry, never by size: every path segment touching
        it belongs to a parallel group and, on each layer it joins, the copper
        passes THROUGH it (the via sits inside a segment, or two segments end
        on it) with the same width on both sides -- a width swap across the
        via means the branches' shares change there, so redistribution
        current crosses the barrel and the via stays judged (#8950). A via
        where a branch starts or ends -- the tie at an SMD end of a doubled
        run, say -- is a real layer change: the copy's share of the current
        crosses it, and it stays in this list.

        ``layer_changes`` itself is unchanged, so an audit still lists every
        via that joins two layers.

        An off-centreline tie via admitted by the #9561 pass never keeps a
        benign change alive: it chained to a centreline via through copper
        continuous on both layers, so it sits inside the same doubled run
        as that via, and the change is dropped on its centreline vias'
        verdict alone.
        """
        # Each conservative arm must carry the full load on its own, including
        # a layer change at a via that also stitches the doubled trunk.
        if self.branch_proof is not None:
            return self.layer_changes
        grouped = {id(seg) for group in self.parallel_groups for seg in group.segments}
        if not grouped:
            return self.layer_changes
        tol = 0.01

        def stitching(position: tuple[float, float], layers: tuple[str, str]) -> bool:
            half_edges: dict[str, int] = {}
            widths: dict[str, set[float]] = {}
            for seg in self.segments:
                if point_to_segment_distance(*position, *seg.start, *seg.end) > tol:
                    continue
                if id(seg) not in grouped:
                    return False
                at_end = min(math.dist(position, seg.start), math.dist(position, seg.end)) <= tol
                half_edges[seg.layer] = half_edges.get(seg.layer, 0) + (1 if at_end else 2)
                widths.setdefault(seg.layer, set()).add(round(seg.width, 2))
            if not all(half_edges.get(layer, 0) >= 2 for layer in layers):
                return False
            # A via whose layer's width split swaps across it (wide in /
            # narrow out) redistributes real current between the branches,
            # so it is not a benign stitch even though every touching
            # segment is grouped and copper passes through on both layers
            # (#8950). Benign requires the copper's width to be the same on
            # both sides of the via on every joined layer, which for the
            # canonical shapes (one through segment, or two ending segments
            # of equal width) reduces to: one width per joined layer.
            return all(len(widths.get(layer, ())) <= 1 for layer in layers)

        return tuple(
            change
            for change in self.layer_changes
            if change.plated_pad is not None
            or not all(
                stitching(pos, (change.from_layer, change.to_layer)) for pos, _, _ in change.vias
            )
        )


def _node_key(point: tuple[float, float]) -> tuple[float, float]:
    return (round(point[0], _COORD_DECIMALS), round(point[1], _COORD_DECIMALS))


def _seg_length(seg: Segment) -> float:
    (x1, y1), (x2, y2) = seg.start, seg.end
    return math.hypot(x2 - x1, y2 - y1)


def _net_segments(pcb: PCB, net_name: str) -> list[Segment]:
    """Segments carrying ``net_name``, matching by name OR resolved number.

    Mirrors the net-resolution idiom in ``pcb/reinforce.py::reinforce_net``
    -- some boards carry name-only segments that never got a net-table
    entry synced.
    """
    net_obj = pcb.get_net_by_name(net_name)
    return [
        s
        for s in pcb.segments
        if s.net_name == net_name or (net_obj is not None and s.net_number == net_obj.number)
    ]


# Copper node identity includes the layer. Pad normalization below may replace
# a node with another copper node, but never merges layers by XY alone.
_Node = tuple[float, float, str]


@dataclass(eq=False)
class _GraphEdge:
    """One graph edge; several split edges may retain the same routed segment."""

    segment: Segment | None = None  # None is real via barrel copper
    overlaid: tuple[Segment, ...] = ()
    # Authored centreline contacts, before pad hubs and via rows contract nodes.
    span: tuple[tuple[float, float], tuple[float, float]] | None = None
    # Pre-contraction copper nodes at the two ends, and the contracted nodes
    # they landed on. Together they say which end a traversal entered by,
    # which the graph's adjacency alone does not (Issue #10361).
    ends: tuple[_Node, _Node] | None = None
    roots: tuple[_Node, _Node] | None = None

    # This edge belongs to a physical via with contacts on two or more layers.
    barrel_has_transfer: bool = False

    def tracks(self) -> tuple[Segment, ...]:
        return (self.segment, *self.overlaid) if self.segment is not None else ()


@dataclass
class _CopperGraph:
    adjacency: dict[_Node, list[tuple[_Node, _GraphEdge]]] = field(default_factory=dict)
    # Original track identities wholly inside each wider same-net carrier.
    contained_tracks: dict[int, set[int]] = field(default_factory=dict)
    # Physical objects keyed by identity, with all their modeled junctions after pad contraction.
    item_nodes: dict[int, set[_Node]] = field(default_factory=dict)
    # All split edges of every authored track involved in a shared interval.
    overlap_edges: dict[int, set[_GraphEdge]] = field(default_factory=dict)
    pads: dict[tuple[str, str, int], _Node] = field(default_factory=dict)
    internal: dict[_Node, list[Segment]] = field(default_factory=dict)
    # For each external edge landing on a pad hub, the physical points where
    # its copper meets pad copper, per hub (#9647). Needed to tell a wholly
    # pad-internal segment the route continues along from one a branch
    # merely shares the pad with.
    attachments: dict[_GraphEdge, list[tuple[_Node, tuple[float, float]]]] = field(
        default_factory=dict
    )
    # Pad centres per hub, in the same terms as ``attachments`` points: the
    # current's pad-side terminal. A wholly pad-internal segment that only
    # touches route copper AT the centre is a branch hanging off the
    # terminal, not copper the declared current rides (#9647).
    pad_centres: dict[_Node, set[tuple[float, float]]] = field(default_factory=dict)
    # Plated holes at a contracted pad hub, retaining actual physical occurrences.
    plated_pads: dict[_Node, list[tuple[str, tuple[float, float], Pad]]] = field(
        default_factory=dict
    )


def _copper_node(point: tuple[float, float], layer: str) -> _Node:
    return (*_node_key(point), layer)


def _track_station(seg: Segment, point: tuple[float, float]) -> tuple[float, float]:
    """Nearest point along the finite track centreline."""
    x, y = seg.start
    dx, dy = seg.end[0] - x, seg.end[1] - y
    length_sq = dx * dx + dy * dy
    if not length_sq:
        return seg.start
    t = min(1.0, max(0.0, ((point[0] - x) * dx + (point[1] - y) * dy) / length_sq))
    return x + t * dx, y + t * dy


def _continuous_bar(first: Segment, second: Segment) -> bool:
    """Whether two same-layer track centrelines share an endpoint or interval on one line."""
    return (
        first.layer == second.layer
        and collinear_overlap_length(first.start, first.end, second.start, second.end, _PAD_EPS)
        is not None
    )


def _bonded_bar_overlap(first: Segment, second: Segment) -> float | None:
    """Shared straight interval, negative for a gap bridged by positive-area end caps."""
    if first.layer != second.layer:
        return None
    overlap = collinear_interval_overlap(first.start, first.end, second.start, second.end, _PAD_EPS)
    # A tangent has no cross-section available to carry the path current.
    if overlap is None or (
        overlap < -_PAD_EPS and -overlap >= (first.width + second.width) / 2 - 1e-9
    ):
        return None
    return overlap


def _cap_joint(first: Segment, second: Segment, gap: float) -> _CapJoint:
    """Represent a bonded end-cap joint at its minimum copper width across the run."""
    start, end = min(
        ((a, b) for a in (first.start, first.end) for b in (second.start, second.end)),
        key=lambda pair: math.dist(*pair),
    )
    r1, r2 = first.width / 2, second.width / 2
    # The common chord of the two round caps is the narrowest section. A
    # wider cap that covers the other end completely leaves its full width.
    x = (gap * gap + r1 * r1 - r2 * r2) / (2 * gap)
    width = (
        2 * math.sqrt(max(0.0, r1 * r1 - x * x)) if 0 < x < gap else min(first.width, second.width)
    )
    fraction = min(1.0, max(0.0, x / gap))
    pinch = (start[0] + fraction * (end[0] - start[0]), start[1] + fraction * (end[1] - start[1]))
    return _CapJoint(first, second, replace(first, start=start, end=end, width=width), pinch)


def _straight_bar_tracks(
    pcb: PCB, copper: CopperContactGraph
) -> tuple[dict[int, int], list[_CapJoint]]:
    """Group bonded straight tracks, retaining joints carried only by their round caps."""
    from kicad_tools.validate.copper_contact import TRACK

    from .connectivity import _UnionFind

    runs = _UnionFind()
    tracks = {
        i: item.key[1]
        for i, item in enumerate(copper.items)
        if item.kind == TRACK and item.key[0] == "segment"
    }
    gaps = []
    for a, b in copper.bonds:
        if a not in tracks or b not in tracks:
            continue
        i, j = tracks[a], tracks[b]
        first, second = pcb.segments[i], pcb.segments[j]
        overlap = _bonded_bar_overlap(first, second)
        if overlap is None:
            continue
        if overlap >= -_PAD_EPS:
            runs.union(i, j)
        elif i not in copper.covered_collinear_tracks and j not in copper.covered_collinear_tracks:
            # A stroke inside its carrier's copper can end closer to the
            # opposite cap without defining a separate, narrower joint.
            gaps.append((-overlap, i, j))

    joints = []
    for gap, i, j in sorted(gaps):
        # Another stroke can already cover this interval. Add a joint only
        # between separate centreline runs, starting with adjacent ends.
        if runs.find(i) != runs.find(j):
            first, second = pcb.segments[i], pcb.segments[j]
            joints.append(_cap_joint(first, second, gap))
            runs.union(i, j)
    return {i: runs.find(i) for i in tracks.values()}, joints


def _via_row_ports(
    pcb: PCB, net_number: int, physical_contacts: Callable[[], CopperContactGraph]
) -> tuple[set[tuple[_Node, _Node]], list[_CapJoint]]:
    """Return row ports and bonded end caps in their physical components."""
    from kicad_tools.validate.copper_contact import PAD, TRACK, VIA

    # Most nets have no packed via pair. Bound the search by X before
    # asking for the full physical bond inventory.
    vias = sorted((v.position[0], i) for i, v in enumerate(pcb.vias) if v.net_number == net_number)
    max_pitch = _VIA_GROUP_PITCH_PADS * max((pcb.vias[i].size for _, i in vias), default=0.0)
    pairs = []
    for start, (x, i) in enumerate(vias):
        first = pcb.vias[i]
        for idx in range(start + 1, len(vias)):
            other_x, j = vias[idx]
            if other_x - x > max_pitch + _PAD_EPS:
                break
            second = pcb.vias[j]
            if math.dist(first.position, second.position) <= max_pitch + _PAD_EPS:
                pairs.append((i, j))
    if not pairs:
        return set(), []

    copper = physical_contacts()
    runs, joints = _straight_bar_tracks(pcb, copper)
    # A trace joining two series vias can end at both barrel centres. A
    # layer-changing row needs an exit on each layer: a track running on past
    # the pair, a turn off its straight bar, or a load pad on that bar.
    bounds: dict[int, tuple[int, float, float]] = {}
    attached: set[int] = set()
    for index, run in runs.items():
        seg = pcb.segments[index]
        axis = 0 if abs(seg.start[0] - seg.end[0]) >= abs(seg.start[1] - seg.end[1]) else 1
        low, high = sorted((seg.start[axis], seg.end[axis]))
        if run in bounds:
            _, old_low, old_high = bounds[run]
            low, high = min(low, old_low), max(high, old_high)
        bounds[run] = (axis, low, high)
    # One nearest station per continuous bar and barrel. Round caps on the
    # two pieces of a subdivided bar can both touch the same annulus.
    via_bars: dict[int, dict[int, _Node]] = {}
    touching_vias: set[int] = set()
    for a, b in copper.bonds:
        via, track = copper.items[a], copper.items[b]
        for bar, other in ((via, track), (track, via)):
            if bar.kind == TRACK and bar.key[0] == "segment":
                run = runs[bar.key[1]]
                if other.kind == PAD or (
                    other.kind == TRACK and other.key[0] == "segment" and runs[other.key[1]] != run
                ):
                    attached.add(run)
        if track.kind == VIA:
            via, track = track, via
        if via.kind == track.kind == VIA:
            # Directly overlapping annuli can also conduct on an inner
            # layer. The two-bar projection cannot prove that transfer.
            touching_vias.update((via.key, track.key))
        if via.kind == VIA and track.kind == TRACK and track.key[0] == "segment":
            index = track.key[1]
            segment = pcb.segments[index]
            position = pcb.vias[via.key].position
            station = _copper_node(_track_station(segment, position), segment.layer)
            bars = via_bars.setdefault(via.key, {})
            previous = bars.get(runs[index])
            if previous is None or math.dist(position, station[:2]) < math.dist(
                position, previous[:2]
            ):
                bars[runs[index]] = station

    ports: set[tuple[_Node, _Node]] = set()
    via_components = {
        item.key: copper.component[n] for n, item in enumerate(copper.items) if item.kind == VIA
    }
    row_components = set()
    for i, j in pairs:
        if i in touching_vias or j in touching_vias:
            continue
        first_bars, second_bars = via_bars.get(i, {}), via_bars.get(j, {})
        pair_ports: list[tuple[_Node, _Node]] = []
        exits = set()
        for run in first_bars.keys() & second_bars.keys():
            first_station, second_station = first_bars[run], second_bars[run]
            # A transverse lane meeting both annuli at the same station
            # supplies no bar between the barrels.
            if math.dist(first_station[:2], second_station[:2]) > _VIA_CENTRE_EPS:
                axis, low, high = bounds[run]
                near, far = sorted((first_station[:2][axis], second_station[:2][axis]))
                if run in attached or low < near - _PAD_EPS or high > far + _PAD_EPS:
                    exits.add(first_station[2])
                pair_ports.append(
                    (first_station, _copper_node(pcb.vias[i].position, first_station[2]))
                )
                pair_ports.append(
                    (second_station, _copper_node(pcb.vias[j].position, second_station[2]))
                )
        if len({station[2] for station, _ in pair_ports}) >= 2:
            if len(exits) >= 2:
                row_components.add(via_components[i])
            ports.update(
                (station, barrel)
                for station, barrel in pair_ports
                if math.dist(station[:2], barrel[:2]) > _VIA_CENTRE_EPS
            )
    row_tracks = frozenset(
        id(pcb.segments[item.key[1]])
        for n, item in enumerate(copper.items)
        if copper.component[n] in row_components and item.kind == TRACK and item.key[0] == "segment"
    )
    return ports, [joint for joint in joints if id(joint.first) in row_tracks]


@dataclass(frozen=True)
class _SingleCap:
    """One terminal pad's single-cap barrel test (Issue #11457).

    ``outcome`` is ``"open"`` when no routed copper is bonded to the pad,
    ``"unsupported"`` when its pad or drill geometry is outside the test,
    ``"multiple"`` when more than one copper contact is bonded to it,
    ``"not_segment"`` when its one contact is not a straight track segment,
    and ``"missed"`` / ``"bound"`` / ``"enclosed"`` when 0 / 1 / 2 ends of
    that segment surround the whole barrel.
    """

    outcome: str
    item: CopperItem | None = None
    track: CopperItem | None = None
    ends: tuple[tuple[float, float], ...] = ()


def _round_plated_drill(pad: Pad) -> bool:
    """A centered round plated drill inside a circular land.

    The one pad geometry the single-cap barrel test supports: the drill is
    round (no slot), concentric with the land, and smaller than the land.
    """
    return (
        pad.type == "thru_hole"
        and pad.shape == "circle"
        and 0 < pad.drill < min(pad.size)
        and pad.drill_offset == (0.0, 0.0)
        and pad.drill_size in (None, (pad.drill, pad.drill))
    )


def _single_cap_barrel(
    pad: Pad, pad_key: tuple[int, int], contacts: CopperContactGraph
) -> _SingleCap:
    """Classify one terminal pad for the single-cap barrel test.

    The one classification both the binding (:func:`_single_barrel_contact`)
    and the diagnostic (:func:`_unattached_terminal_diagnostic`) read, so the
    two cannot disagree about which case is which.
    """
    from kicad_tools.validate.copper_contact import PAD, TRACK, VIA

    index = next(
        (
            i
            for i, item in enumerate(contacts.items)
            if item.kind == PAD and item.key == pad_key and item.center is not None
        ),
        None,
    )
    if index is None:
        return _SingleCap("open")
    neighbours = [b if a == index else a for a, b in contacts.bonds if index in (a, b)]
    if not any(contacts.items[n].kind in (TRACK, VIA) for n in neighbours):
        return _SingleCap("open")
    if not _round_plated_drill(pad):
        return _SingleCap("unsupported", item=contacts.items[index])
    if len(neighbours) != 1:
        return _SingleCap("multiple", item=contacts.items[index])
    item, track = contacts.items[index], contacts.items[neighbours[0]]
    if track.kind != TRACK or not track.straight or track.key[0] != "segment":
        return _SingleCap("not_segment", item=item, track=track)
    center = item.center
    assert center is not None
    ends = tuple(
        point
        for point in track.endpoints
        if math.dist(point, center) + pad.drill / 2 < track.half_width
    )
    outcome = {0: "missed", 1: "bound"}.get(len(ends), "enclosed")
    return _SingleCap(outcome, item=item, track=track, ends=ends)


def _single_barrel_contact(
    pad: Pad, pad_key: tuple[int, int], physical_contacts: Callable[[], CopperContactGraph]
) -> _Node | None:
    """Bind a round PTH to the single track end that surrounds its entire barrel."""
    found = _single_cap_barrel(pad, pad_key, physical_contacts())
    if found.outcome != "bound":
        return None
    assert found.track is not None
    return _copper_node(found.ends[0], next(iter(found.track.layers)))


def _build_graph(
    segments: list[Segment],
    pcb: PCB,
    net_name: str,
    row_ports: set[tuple[_Node, _Node]] | None = None,
    cap_joints: Sequence[_CapJoint] = (),
    *,
    physical_contacts: Callable[[], CopperContactGraph],
) -> _CopperGraph:
    """Build centerline contacts, physical via-row ports and convex pad hubs.

    Supported contacts are same-layer track endpoints (including a T landing
    in a segment interior), via centers on a track, round track endpoints
    covering the drilled via barrel, nodes inside supported pad copper on the
    node's own layer (a padstack's land there, Issue #11465), and a single
    bonded end cap covering a round terminal barrel. A packed pair of
    vias physically bonded to two common bars may also attach at the nearest
    track stations on those bars. Collinear
    end caps on a bonded run join at their measured copper neck. Other
    width-only overlaps, zone/arc connectivity and arbitrary pad primitives
    are outside this graph. The via-centre snap is limited to 1 µm (#7210).
    This is not a general PCB connectivity solver.
    """
    layers = {layer.name for layer in pcb.copper_layers}
    net = pcb.get_net_by_name(net_name)
    vias = [
        via
        for via in pcb.vias
        if (via.net_name == net_name or (net is not None and via.net_number == net.number))
        and len(via.layers) == 2
        and len(set(via.layers)) == 2
        and all(layer in layers for layer in via.layers)
    ]
    graph = _CopperGraph()
    contacts: dict[str, set[tuple[float, float]]] = {layer: set() for layer in layers}
    for seg in segments:
        contacts.setdefault(seg.layer, set()).update((_node_key(seg.start), _node_key(seg.end)))
    # Proper same-layer centerline crossings are also contacts. Ignoring
    # them can hide a real parallel route even when neither trace ends there.
    for i, first in enumerate(segments):
        for second in segments[i + 1 :]:
            if first.layer != second.layer:
                continue
            if first.width != second.width:
                carrier, track = (first, second) if first.width > second.width else (second, first)
                if _track_contains(carrier, track):
                    graph.contained_tracks.setdefault(id(carrier), set()).add(id(track))
            if not segments_intersect(*first.start, *first.end, *second.start, *second.end):
                continue
            dx, dy = first.end[0] - first.start[0], first.end[1] - first.start[1]
            ex, ey = second.end[0] - second.start[0], second.end[1] - second.start[1]
            ox, oy = second.start[0] - first.start[0], second.start[1] - first.start[1]
            t = (ox * ey - oy * ex) / (dx * ey - dy * ex)
            point = _node_key((first.start[0] + t * dx, first.start[1] + t * dy))
            contacts[first.layer].add(point)
    via_contacts: dict[str, set[tuple[float, float]]] = {layer: set() for layer in layers}
    for via in vias:
        for layer in layers:
            if via_spans_layer(via.layers, layer):
                contacts[layer].add(_node_key(via.position))
                via_contacts[layer].add(_node_key(via.position))

    # A wide round end cap can surround the entire drill without its
    # centreline touching the via. Bind only the landing on this layer.
    # The end must lie inside the via land and leave copper around the bore.
    # A straight run split at vertices is one bar: bind it to a via once, at
    # a covered run end in preference to any internal subdivision vertex.
    # Collinear same-width neighbours sharing an end form one run.
    run_of = list(range(len(segments)))

    def run_root(i: int) -> int:
        while run_of[i] != i:
            run_of[i] = run_of[run_of[i]]
            i = run_of[i]
        return i

    at_node: dict[_Node, list[int]] = {}
    for i, seg in enumerate(segments):
        for end in (seg.start, seg.end):
            at_node.setdefault(_copper_node(end, seg.layer), []).append(i)
    continuations: set[tuple[int, _Node]] = set()
    for junction, segment_indices in at_node.items():
        for i in segment_indices:
            for j in segment_indices:
                if i < j and segments[i].width == segments[j].width:
                    overlap = collinear_overlap_length(
                        segments[i].start,
                        segments[i].end,
                        segments[j].start,
                        segments[j].end,
                        _PAD_EPS,
                    )
                    if overlap is not None and overlap <= _PAD_EPS:
                        run_of[run_root(i)] = run_root(j)
                        continuations.update(((i, junction), (j, junction)))
    offset_ports: set[tuple[_Node, _Node]] = set()
    for via in vias:
        best: dict[int, tuple[bool, float, _Node]] = {}
        # A run whose centreline already reaches the via centre is bound there.
        on_centre = {
            run_root(i)
            for i, seg in enumerate(segments)
            if via_spans_layer(via.layers, seg.layer)
            and point_to_segment_distance(*via.position, *seg.start, *seg.end) <= _VIA_CENTRE_EPS
        }
        # A run whose covered end already joins an on-centre run reaches the
        # bore by that routed entry. A second edge at any vertex of the same
        # run (e.g. a subdivision point) would bypass the short routed bend.
        carried = {
            run_root(i)
            for i, seg in enumerate(segments)
            if via_spans_layer(via.layers, seg.layer)
            for end in (seg.start, seg.end)
            if _via_covered_by_end(via, seg, end)
            and any(run_root(j) in on_centre for j in at_node[_copper_node(end, seg.layer)])
        }
        for i, seg in enumerate(segments):
            if (
                not via_spans_layer(via.layers, seg.layer)
                or run_root(i) in on_centre
                or run_root(i) in carried
            ):
                continue
            for end in (seg.start, seg.end):
                if _via_covered_by_end(via, seg, end):
                    node = _copper_node(end, seg.layer)
                    candidate = ((i, node) in continuations, math.dist(end, via.position), node)
                    root_i = run_root(i)
                    if root_i not in best or candidate < best[root_i]:
                        best[root_i] = candidate
        for _, _, node in best.values():
            offset_ports.add((node, _copper_node(via.position, node[2])))

    for station, _ in row_ports or ():
        contacts[station[2]].add(station[:2])

    edges: list[tuple[_Node, _Node, _GraphEdge]] = []
    track_spans: dict[tuple[_Node, _Node], _GraphEdge] = {}
    for seg in segments:
        points = [
            point
            for point in contacts[seg.layer]
            if point_to_segment_distance(*point, *seg.start, *seg.end)
            <= (_VIA_CENTRE_EPS if point in via_contacts[seg.layer] else _PAD_EPS)
        ]
        points.sort(key=lambda point: math.dist(point, seg.start))
        for point_a, point_b in zip(points, points[1:], strict=False):
            a, b = _copper_node(point_a, seg.layer), _copper_node(point_b, seg.layer)
            span_key = (a, b) if a <= b else (b, a)
            edge = track_spans.get(span_key)
            if edge is not None and edge.segment is not None and _continuous_bar(edge.segment, seg):
                # One physical interval has one graph edge before pad or via
                # contraction. Retain every original for physical contact proof.
                if (seg.width, _seg_length(seg)) > (edge.segment.width, _seg_length(edge.segment)):
                    edge.overlaid += (edge.segment,)
                    edge.segment = seg
                else:
                    edge.overlaid += (seg,)
            else:
                edge = _GraphEdge(seg, span=(a[:2], b[:2]))
                track_spans[span_key] = edge
                edges.append((a, b, edge))
    track_nodes = {node for a, b, _ in edges for node in (a, b)}
    barrels: list[tuple[list[_Node], list[_GraphEdge]]] = []
    for via in vias:
        nodes = [
            _copper_node(via.position, layer)
            for layer in COPPER_LAYER_ORDER
            if layer in layers and via_spans_layer(via.layers, layer)
        ]
        barrel_edges = []
        for a, b in zip(nodes, nodes[1:], strict=False):
            edge = _GraphEdge()
            barrel_edges.append(edge)
            edges.append((a, b, edge))
        barrels.append((nodes, barrel_edges))

    # Contract physical lands. Adding a hub plus the original internal
    # track edges instead manufactures false cycles.
    # External branches remain separate edges, so real parallel returns survive.
    parents = {node: node for a, b, _ in edges for node in (a, b)}

    def root(node: _Node) -> _Node:
        while parents[node] != node:
            parents[node] = parents[parents[node]]
            node = parents[node]
        return node

    from kicad_tools.core.geometry import rotate_pad_offset
    from kicad_tools.schema.physical_identity import footprint_keys

    graph.overlap_edges = {
        id(track): set() for _, _, edge in edges if edge.overlaid for track in edge.tracks()
    }
    pad_contacts: dict[tuple[str, str, int], list[_Node]] = {}
    holes: dict[tuple[str, str, int], tuple[str, tuple[float, float], Pad]] = {}
    pad_nodes: set[_Node] = set()
    internal_edges: set[_GraphEdge] = set()
    for joint in cap_joints:
        span = joint.span
        a, b = _copper_node(span.start, span.layer), _copper_node(span.end, span.layer)
        parents[root(a)] = root(b)
    if row_ports or offset_ports:
        for station, barrel in sorted(offset_ports.union(row_ports or ())):
            if station in parents and barrel in parents:
                parents[root(station)] = root(barrel)
        # A short section between a real barrel and its bar station may also
        # belong to an exiting track. It is internal to this same-layer bond.
        internal_edges.update(edge for a, b, edge in edges if a != b and root(a) == root(b))
    wholly_internal_ids: set[int] = set()
    for fp_index, (component_id, fp) in enumerate(
        zip(footprint_keys(pcb.footprints), pcb.footprints, strict=True)
    ):
        occurrences: dict[str, int] = {}
        for pad_index, pad in enumerate(fp.pads):
            occurrence = occurrences.get(pad.number, 0)
            occurrences[pad.number] = occurrence + 1
            if pad.net_name != net_name or pad.type == "np_thru_hole":
                continue
            lands = padstack_layer_pads(pad, layers)
            nodes = [
                node
                for node in parents
                if (node[2] in pad.layers or "*.Cu" in pad.layers)
                and (land := pad if lands is None else lands.get(node[2])) is not None
                and _physical_pad_covers(fp, land, node[:2])
            ]
            if not nodes:
                terminal = _single_barrel_contact(pad, (fp_index, pad_index), physical_contacts)
                if terminal is not None and terminal in parents:
                    nodes.append(terminal)
            # Only a plated through-hole pad establishes interlayer copper.
            groups = (
                [nodes]
                if pad.type == "thru_hole"
                else [[node for node in nodes if node[2] == layer] for layer in layers]
            )
            for group in groups:
                if group:
                    members = set(group)
                    internal_edges.update(
                        edge for a, b, edge in edges if a in members and b in members
                    )
                    wholly_internal_ids.update(
                        id(seg)
                        for seg in segments
                        if _copper_node(seg.start, seg.layer) in members
                        and _copper_node(seg.end, seg.layer) in members
                    )
                    hub = root(group[0])
                    for node in group[1:]:
                        parents[root(node)] = hub
                    offset = rotate_pad_offset(pad.position[0], pad.position[1], fp.rotation)
                    graph.pad_centres.setdefault(hub, set()).add(
                        (fp.position[0] + offset[0], fp.position[1] + offset[1])
                    )
            graph.item_nodes[id(pad)] = set(nodes)
            pad_key = (component_id, pad.number, occurrence)
            pad_contacts[pad_key] = nodes
            if pad.type == "thru_hole":
                holes[pad_key] = (f"{component_id}.{pad.number}", _pad_centre(fp, pad), pad)
            pad_nodes.update(nodes)

    # Count contacts at the original via coordinates. A shared pad hub can
    # connect several barrels, each with different layers carrying traces.
    used_nodes = track_nodes | pad_nodes
    for nodes, barrel_edges in barrels:
        if sum(node in used_nodes for node in nodes) >= 2:
            for edge in barrel_edges:
                edge.barrel_has_transfer = True

    # A later overlapping pad can contract an earlier group's hub; re-key the
    # centres to the final roots the rest of the graph is keyed by.
    for hub in list(graph.pad_centres):
        centres = graph.pad_centres.pop(hub)
        graph.pad_centres.setdefault(root(hub), set()).update(centres)

    for pad_id, pad_junctions in graph.item_nodes.items():
        graph.item_nodes[pad_id] = {root(node) for node in pad_junctions}
    for via in vias:
        graph.item_nodes[id(via)] = {
            root(_copper_node(via.position, layer))
            for layer in layers
            if via_spans_layer(via.layers, layer)
        }
    for key, nodes in pad_contacts.items():
        hubs = {root(node) for node in nodes}
        if len(hubs) == 1:
            hub = hubs.pop()
            graph.pads[key] = hub
            if key in holes:
                graph.plated_pads.setdefault(hub, []).append(holes[key])
    for a, b, edge in edges:
        ra, rb = root(a), root(b)
        edge.ends, edge.roots = (a, b), (ra, rb)
        for track in edge.tracks():
            graph.item_nodes.setdefault(id(track), set()).update((ra, rb))
            if id(track) in graph.overlap_edges:
                graph.overlap_edges[id(track)].add(edge)
        graph.adjacency.setdefault(ra, [])
        graph.adjacency.setdefault(rb, [])
        if edge in internal_edges and a != b:
            # A split piece inside a pad cannot cover its original segment's
            # external tail. That original needs a traversed external edge;
            # otherwise a dangling sense spur becomes trunk/reinforcement.
            if edge.segment is not None and id(edge.segment) in wholly_internal_ids:
                graph.internal.setdefault(ra, []).append(edge.segment)
            continue
        for node, hub in ((a, ra), (b, rb)):
            if node in pad_nodes:
                graph.attachments.setdefault(edge, []).append((hub, node[:2]))
        graph.adjacency[ra].append((rb, edge))
        graph.adjacency[rb].append((ra, edge))
    return graph


def _pad_segments_touch(a: Segment, b: Segment) -> bool:
    """Whether two wholly pad-internal segments form series copper.

    Endpoint-on-segment covers shared vertices and T-joints;
    :func:`segments_intersect` covers copper crossing at an interior point.
    """
    return (
        point_to_segment_distance(*a.start, *b.start, *b.end) <= _PAD_EPS
        or point_to_segment_distance(*a.end, *b.start, *b.end) <= _PAD_EPS
        or point_to_segment_distance(*b.start, *a.start, *a.end) <= _PAD_EPS
        or point_to_segment_distance(*b.end, *a.start, *a.end) <= _PAD_EPS
        or segments_intersect(*a.start, *a.end, *b.start, *b.end)
    )


def _pad_continuation_chains(
    internal: Sequence[Segment],
    centres: Iterable[tuple[float, float]],
    entries: Iterable[tuple[float, float]],
    branch_exits: Iterable[tuple[float, float]] = (),
) -> list[Segment]:
    """The wholly pad-internal copper a resolved route rides to its terminal.

    The current enters the pad at an off-centre attachment of route copper
    and flows to the pad centre -- its terminal -- along chained pad-internal
    segments, across segment and width changes (#9647 review: a split trunk
    must keep its narrowest buried piece). For each entry point the shortest
    chain of touching internal segments that reaches the centre is kept; a
    dead-end spur is never on one, so copper hanging off the route -- a
    Kelvin/sense tap whose first segment lies wholly inside the pad, even one
    sharing the trunk's own attachment point -- stays out. When no
    centre-reaching chain exists from an entry (buried copper that stops
    short of the terminal), the segments under it are kept as the best
    on-route evidence rather than silently dropped -- unless ``branch_exits``
    proves them a branch's buried head (#9677): the pad's external edges
    leaving at points the declared route itself does not land on. Copper
    chaining from an entry to such an exit feeds that branch, while copper
    spanning two of the route's own entries is through-copper the route
    rides across the pad and stays.
    """
    internal = list(internal)
    centres = list(centres)
    entries = list(entries)
    branch_exits = list(branch_exits)
    if not internal or not centres:
        return []

    def _touches_point(seg: Segment, point: tuple[float, float]) -> bool:
        return point_to_segment_distance(*point, *seg.start, *seg.end) <= _PAD_EPS

    goal = {i for i, seg in enumerate(internal) if any(_touches_point(seg, c) for c in centres)}

    def _proven_branch(seed: int) -> bool:
        # Connectivity the geometric chain above cannot see: a buried
        # component feeding an external edge that leaves the pad where the
        # declared route does not land is that branch's head, not the
        # route's continuation (#9677).
        if not branch_exits:
            return False
        component = {seed}
        pending = [seed]
        while pending:
            i = pending.pop()
            for j in range(len(internal)):
                if j not in component and _pad_segments_touch(internal[i], internal[j]):
                    component.add(j)
                    pending.append(j)
        entries_hit = {
            entry for entry in entries if any(_touches_point(internal[i], entry) for i in component)
        }
        if len(entries_hit) >= 2:
            return False
        return any(_touches_point(internal[i], point) for i in component for point in branch_exits)

    kept: dict[int, Segment] = {}
    for entry in entries:
        if any(math.dist(entry, centre) <= _PAD_EPS for centre in centres):
            continue
        seeds = {i for i, seg in enumerate(internal) if _touches_point(seg, entry)}
        if not seeds:
            continue
        # Dijkstra over the segment-touching graph; the pad hub carries a
        # handful of internal segments, so a plain scan is plenty.
        dist: dict[int, float] = dict.fromkeys(range(len(internal)), math.inf)
        for i in seeds:
            dist[i] = 0.0
        prev: dict[int, int] = {}
        chain: list[int] | None = None
        unvisited = set(dist)
        while unvisited:
            i = min(unvisited, key=lambda k: dist[k])
            if dist[i] == math.inf:
                break
            unvisited.remove(i)
            if i in goal:
                chain = []
                while i in prev:
                    chain.append(i)
                    i = prev[i]
                chain.append(i)
                break
            for j in unvisited:
                if dist[i] + _seg_length(internal[j]) < dist[j] and _pad_segments_touch(
                    internal[i], internal[j]
                ):
                    dist[j] = dist[i] + _seg_length(internal[j])
                    prev[j] = i
        for i in chain if chain is not None else [i for i in seeds if not _proven_branch(i)]:
            kept.setdefault(i, internal[i])
    return [internal[i] for i in sorted(kept)]


def _hub_continuation_segments(
    graph: _CopperGraph, hub: _Node, edges: Iterable[_GraphEdge]
) -> list[Segment]:
    """Pad-internal continuation copper the given route edges ride at ``hub``.

    Entry points are the edges' pad attachments that sit beyond the pad
    centre: copper hanging off the terminal itself carries a branch, not the
    route (#9647). The declared edges' own landing points are likewise not
    exits -- a parallel member of the same declared path can share the
    route's off-centre landing inside a thru-hole pad -- so only an external
    edge leaving the pad where the declared copper does not land marks the
    buried copper under it as that branch's (#9677).
    """
    internal = graph.internal.get(hub)
    if not internal:
        return []
    centres = graph.pad_centres.get(hub, ())
    route_edges = set(edges)
    landings = {
        point
        for edge in route_edges
        for attach_hub, point in graph.attachments.get(edge, [])
        if attach_hub == hub
    }
    entries = [
        point
        for point in landings
        if not any(math.dist(point, centre) <= _PAD_EPS for centre in centres)
    ]
    branch_exits = {
        point
        for edge, attachments in graph.attachments.items()
        if edge not in route_edges
        for attach_hub, point in attachments
        if attach_hub == hub and point not in landings
    }
    return _pad_continuation_chains(internal, centres, entries, branch_exits)


def _pad_entry_branch(
    internal: Sequence[Segment],
    centre: tuple[float, float],
    landing: tuple[float, float],
    layer: str,
) -> tuple[Segment, ...]:
    """One layer's chained pad copper from the terminal centre to a landing.

    A straight entry subdivided at collinear vertices is still one branch:
    the original pieces chain from the centre to the landing (#10300), so
    :meth:`ParallelGroup.layer_widths` judges the layer on its narrowest
    piece. Copper hanging off the chain -- a sense tap sharing a split
    vertex -- is a dead end the shortest chain never rides.
    """
    candidates = [seg for seg in internal if seg.layer == layer]
    if not candidates:
        return ()

    def _touches_point(seg: Segment, point: tuple[float, float]) -> bool:
        return point_to_segment_distance(*point, *seg.start, *seg.end) <= _PAD_EPS

    seeds = {i for i, seg in enumerate(candidates) if _touches_point(seg, centre)}
    if not seeds or not any(_touches_point(seg, landing) for seg in candidates):
        return ()
    # Dijkstra over the segment-touching graph, as in
    # :func:`_pad_continuation_chains`; the pad hub carries a handful of
    # internal segments, so a plain scan is plenty.
    dist: dict[int, float] = dict.fromkeys(range(len(candidates)), math.inf)
    for i in seeds:
        dist[i] = 0.0
    prev: dict[int, int] = {}
    chain: list[int] | None = None
    unvisited = set(dist)
    while unvisited:
        i = min(unvisited, key=lambda k: dist[k])
        if dist[i] == math.inf:
            break
        unvisited.remove(i)
        if _touches_point(candidates[i], landing):
            chain = []
            while i in prev:
                chain.append(i)
                i = prev[i]
            chain.append(i)
            break
        for j in unvisited:
            if dist[i] + _seg_length(candidates[j]) < dist[j] and _pad_segments_touch(
                candidates[i], candidates[j]
            ):
                dist[j] = dist[i] + _seg_length(candidates[j])
                prev[j] = i
    if chain is None:
        return ()
    return tuple(candidates[i] for i in reversed(chain))


def _parallel_pad_entries(
    graph: _CopperGraph,
    hub: _Node,
    groups: Sequence[ParallelGroup],
) -> list[ParallelGroup]:
    """Group the in-pad entries of a proved link with one arm per copper layer.

    Each participating layer must have a continuous entry from the pad centre
    to the shared landing. Retain each original segment so the narrowest
    piece of each layer determines that layer's contribution.
    """
    centres = graph.pad_centres.get(hub, set())
    if len(centres) != 1:
        return []
    centre = next(iter(centres))
    internal = graph.internal.get(hub, [])
    if not internal:
        return []
    pairs = []
    seen = set()
    for group in groups:
        layers = [arm[0].layer for arm in group.branches]
        if len(layers) < 2 or len(set(layers)) != len(layers):
            continue
        arm_ends = [
            {_node_key(point) for seg in arm for point in (seg.start, seg.end)}
            for arm in group.branches
        ]
        for landing in sorted(set.intersection(*arm_ends)):
            if landing in seen or math.dist(landing, centre) <= _PAD_EPS:
                continue
            branches = tuple(
                _pad_entry_branch(internal, centre, landing, layer) for layer in layers
            )
            if all(branches):
                seen.add(landing)
                pairs.append(ParallelGroup(branches))
    return pairs


def _bfs_path(
    graph: _CopperGraph, start: _Node, goal: _Node
) -> tuple[list[Segment], list[_GraphEdge], list[tuple[_Node, _Node, _GraphEdge]]] | None:
    """Find a route, reporting each original routed segment exactly once.

    The third element is the route as ordered ``(from, to, edge)`` steps from
    ``start`` to ``goal`` (Issue #10361), from which the direction the
    current traverses each piece of copper is recovered.
    """
    visited = {start}
    queue = deque([start])
    parent: dict[_Node, tuple[_Node, _GraphEdge]] = {}
    while queue:
        cur = queue.popleft()
        if cur == goal:
            break
        for nxt, edge in graph.adjacency.get(cur, []):
            if nxt not in visited:
                visited.add(nxt)
                parent[nxt] = (cur, edge)
                queue.append(nxt)
    if goal not in visited:
        return None
    route_edges: list[_GraphEdge] = []
    node = goal
    while node != start:
        prev, edge = parent[node]
        route_edges.append(edge)
        node = prev
    on_route = set(route_edges)

    def internal_evidence(hub: _Node) -> list[Segment]:
        # Wholly pad-internal copper is evidence only where the route rides
        # it toward the pad centre -- the current's pad-side terminal: the
        # chained continuation from the route's pad attachment to the centre
        # stays, across segment and width changes, while copper hanging off
        # the route inside the pad (a Kelvin/sense tap whose first segment
        # starts wholly inside a large endpoint pad, #9647) is a branch and
        # is excluded -- even when it shares the trunk's attachment point.
        return _hub_continuation_segments(graph, hub, on_route)

    evidence = internal_evidence(goal)
    node = goal
    while node != start:
        prev, edge = parent[node]
        if edge.segment is not None:
            evidence.append(edge.segment)
        evidence.extend(internal_evidence(prev))
        node = prev
    # A via may split an original segment into several traversed graph edges.
    # Audit/ampacity/reinforcement still operate on whole original segments.
    steps: list[tuple[_Node, _Node, _GraphEdge]] = []
    node = goal
    while node != start:
        prev, edge = parent[node]
        steps.append((prev, node, edge))
        node = prev
    steps.reverse()
    return list({id(seg): seg for seg in reversed(evidence)}.values()), route_edges, steps


@dataclass
class _ViaArray:
    nodes: set[_Node]
    edges: set[_GraphEdge]
    members: list[Segment]
    # Original tracks attached to each barrel of a proved mid-path row.
    track_contacts: dict[tuple[float, float], set[int]] = field(default_factory=dict)


_BUFFER_SCALE = 1 / math.cos(math.pi / 64)


def _outer_buffer(geometry: BaseGeometry, radius: float) -> BaseGeometry:
    # Circumscribe the 16 chords per quadrant when looking for unmodeled copper.
    return geometry.buffer(radius * _BUFFER_SCALE, quad_segs=16)


def _unmodeled_array_track(
    pcb: PCB,
    net_name: str,
    members: list[Segment],
    pieces: list[tuple[str, BaseGeometry, float]],
    exits: list[tuple[_Node, _Node, _GraphEdge]],
) -> Segment | None:
    """Return a nonmember track touching the local copper outside a modeled exit."""
    from shapely.geometry import LineString, Point, Polygon  # type: ignore[import-untyped]

    member_ids = {id(s) for s in members}
    for segment in _net_segments(pcb, net_name):
        if id(segment) in member_ids:
            continue
        copper = _outer_buffer(LineString((segment.start, segment.end)), segment.width / 2)
        for layer, region, radius in pieces:
            if layer != segment.layer:
                continue
            overlap = copper.intersection(region)
            if overlap.is_empty:
                continue
            for node, _, edge in exits:
                if edge.segment is segment and node[2] == layer:
                    # Both pieces are convex straight strokes/discs. Their
                    # intersection is connected to this proved port, including
                    # oblique joins whose overlap exceeds the sum of radii.
                    if region.covers(Point(node[:2])):
                        overlap = Polygon()
                    else:
                        overlap = overlap.difference(
                            Point(node[:2]).buffer(
                                (radius + segment.width / 2) * _BUFFER_SCALE**2 + _PAD_EPS
                            )
                        )
            if not overlap.is_empty:
                return segment
    return None


def _array_contacts_modeled(
    pcb: PCB,
    net_name: str,
    fp: Footprint,
    pad: Pad,
    members: list[Segment],
    far_nodes: list[_Node],
    exits: list[tuple[_Node, _Node, _GraphEdge]],
) -> bool:
    """Reject unmodeled copper touching the local array, using copper extents.

    Only the receiving segment's interval between barrels defines local scope;
    evidence still retains that segment whole. A modeled outgoing track may
    overlap a convex local copper piece containing its modeled graph port.
    Unsupported same-net pad stacks and routed arcs conservatively disable this
    recognition subset because their copper is not inventoried by this graph.
    """
    from shapely.geometry import LineString, Point, Polygon

    from kicad_tools.validate.rules.clearance import _pad_on_layer, _pad_polygon

    net = pcb.get_net_by_name(net_name)

    def same_net(obj: Pad | Via | Zone) -> bool:
        return _matches_net(obj, net, net_name)

    # Routed arcs are not exposed as Segment objects. Never silently omit them.
    for arc in pcb._sexp.find_all("arc"):
        if _sexp_matches_net(arc, net, net_name):
            return False
    for footprint in pcb.footprints:
        for candidate in footprint.pads:
            if same_net(candidate) and candidate._sexp_node is not None:
                if candidate._sexp_node.find_child("padstack") is not None:
                    return False

    for raw_via in pcb._sexp.find_all("via"):
        if _sexp_matches_net(raw_via, net, net_name) and raw_via.find_child("padstack") is not None:
            return False

    def pad_envelope(candidate, footprint):
        polygon = _pad_polygon(candidate, footprint)
        if polygon is None or candidate.shape == "rect":
            return polygon
        error = max(candidate.size) * (1 - 1 / _BUFFER_SCALE)
        return _outer_buffer(polygon, error)

    trunk = members[-1]
    ordered = sorted(far_nodes, key=lambda n: math.dist(n[:2], trunk.start))
    # Each piece retains its width for a bounded, modeled port join allowance.
    pieces = []
    for member in members:
        ends = (ordered[0][:2], ordered[-1][:2]) if member is trunk else (member.start, member.end)
        pieces.append(
            (member.layer, _outer_buffer(LineString(ends), member.width / 2), member.width / 2)
        )
    source = pad_envelope(pad, fp)
    if source is None:
        return False
    pieces.append((members[0].layer, source, 0.0))
    positions = {node[:2] for node in far_nodes}
    member_vias = [v for v in pcb.vias if _node_key(v.position) in positions]
    for via in member_vias:
        for copper_layer in pcb.copper_layers:
            if via_spans_layer(via.layers, copper_layer.name):
                pieces.append(
                    (
                        copper_layer.name,
                        _outer_buffer(Point(via.position), via.size / 2),
                        via.size / 2,
                    )
                )
    if _unmodeled_array_track(pcb, net_name, members, pieces, exits) is not None:
        return False
    for footprint in pcb.footprints:
        for candidate in footprint.pads:
            if candidate is pad or not same_net(candidate) or candidate.type == "np_thru_hole":
                continue
            copper = pad_envelope(candidate, footprint)
            if copper is None:
                return False
            if any(
                _pad_on_layer(candidate, layer) and copper.intersects(region)
                for layer, region, _ in pieces
            ):
                return False
    for via in pcb.vias:
        if via in member_vias or not same_net(via):
            continue
        copper = _outer_buffer(Point(via.position), via.size / 2)
        if any(
            via_spans_layer(via.layers, layer) and copper.intersects(region)
            for layer, region, _ in pieces
        ):
            return False
    for zone in pcb.zones:
        if not same_net(zone) or zone.keepout is not None:
            continue
        # Boundary is a conservative envelope, independent of stale fill data.
        if len(zone.polygon) < 3:
            return False
        envelope = Polygon(zone.polygon).envelope
        layers = zone.layers or [zone.layer]
        if any(
            (layer in layers or "*.Cu" in layers) and envelope.intersects(region)
            for layer, region, _ in pieces
        ):
            return False
    return True


def _paired_pad_tracks(graph: _CopperGraph, terminals: set[_Node]) -> set[_GraphEdge]:
    """One redundant edge of each direct, coincident two-layer span between pad hubs.

    Equal hubs on different copper layers require a plated transfer in the graph.
    A split track, a via junction or an additional load along a rail needs its
    own proof. Only the local endpoint tree walk uses this connectivity view.
    """
    redundant = set()
    for node in terminals:
        spans: dict[_Node, list[_GraphEdge]] = {}
        for other, edge in graph.adjacency.get(node, ()):
            if node < other and other in terminals:
                spans.setdefault(other, []).append(edge)
        for edges in spans.values():
            if len(edges) != 2:
                continue
            first, second = edges
            a, b = first.segment, second.segment
            if a is None or b is None or a.layer == b.layer or first.overlaid or second.overlaid:
                continue
            ends = {_node_key(a.start), _node_key(a.end)}
            if ends == {_node_key(b.start), _node_key(b.end)} and all(
                edge.span is not None and set(edge.span) == ends for edge in edges
            ):
                redundant.add(second)
    return redundant


def _proved_load_exits(
    graph: _CopperGraph,
    array_nodes: set[_Node],
    exits: list[tuple[_Node, _Node, _GraphEdge]],
    *,
    allow_remote_pad_tracks: bool = False,
) -> bool:
    """Every outgoing tree must end at pads, with no loops or return to the array."""
    if not exits:
        return False
    pad_nodes = set(graph.pads.values())
    terminals = pad_nodes - array_nodes
    redundant = _paired_pad_tracks(graph, terminals) if allow_remote_pad_tracks else set()
    visited: set[_Node] = set()
    for _, first, incoming in exits:
        pending = [(first, incoming)]
        while pending:
            node, previous = pending.pop()
            if node in array_nodes or node in visited:
                return False
            visited.add(node)
            onward = [
                (n, e) for n, e in graph.adjacency[node] if e is not previous and e not in redundant
            ]
            if not onward and node not in terminals and not previous.barrel_has_transfer:
                return False
            pending.extend(onward)
    return True


def _pad_locality_bound(fp: Footprint, pad: Pad) -> float:
    """Pad-diagonal bound on a fanout's stub length and via span.

    A ``custom`` pad's ``size`` is only its anchor rectangle; the authored
    copper (a SOT-89 tab, for one) extends past it, so bounding by the
    anchor reads a local fanout as distant arms (Issue #10824). The authored
    outline's diameter stands in for the diagonal; shapes without primitives
    keep the nominal box.
    """
    if pad.shape == "custom":
        from kicad_tools.geometry.copper import custom_pad_board_outline, pad_board_center

        outline = custom_pad_board_outline(pad, pad_board_center(pad, fp.position, fp.rotation))
        if outline is not None and outline.geom_type == "Polygon" and not outline.is_empty:
            points = list(outline.exterior.coords)
            return max(math.dist(a, b) for a in points for b in points)
    return math.hypot(*pad.size)


def _endpoint_via_array(
    graph: _CopperGraph, pcb: PCB, endpoint: PathEndpoint, net_name: str
) -> _ViaArray | None:
    """Prove straight parallel pad stubs, real barrels and one receiving trunk.

    Stub length and via span are bounded by the endpoint pad diagonal. This is
    an explicit supported-subset limit, never a current-sharing assumption.
    """
    hub = graph.pads.get((endpoint.ref, endpoint.pad, 0))
    fp = pcb.get_footprint(endpoint.ref)
    if hub is None or fp is None:
        return None
    pad = next((p for p in fp.pads if p.number == endpoint.pad), None)
    if pad is None or pad.type != "smd" or hub[2] not in {"F.Cu", "B.Cu"}:
        return None
    if any(
        node == hub and key != (endpoint.ref, endpoint.pad, 0) for key, node in graph.pads.items()
    ):
        return None
    far_layer = "B.Cu" if hub[2] == "F.Cu" else "F.Cu"
    arms = graph.adjacency.get(hub, [])
    if len(arms) < 2:
        return None
    bound = _pad_locality_bound(fp, pad)
    nodes = {hub}
    edges: set[_GraphEdge] = set()
    members: list[Segment] = list(graph.internal.get(hub, []))
    far_nodes = []
    direction = None
    for top, edge in arms:
        seg = edge.segment
        if seg is None or seg.layer != hub[2] or top in nodes or len(graph.adjacency[top]) != 2:
            return None
        anchors = [
            p
            for p in (seg.start, seg.end)
            if _pad_covers(pcb, endpoint.ref, endpoint.pad, p, seg.layer)
        ]
        if len(anchors) != 1:
            return None
        anchor = anchors[0]
        tip = seg.end if anchor == seg.start else seg.start
        if _node_key(tip) != top[:2] or _seg_length(seg) > bound + _PAD_EPS:
            return None
        delta = (tip[0] - anchor[0], tip[1] - anchor[1])
        if direction is None:
            direction = delta
        elif (
            abs(direction[0] * delta[1] - direction[1] * delta[0]) > _PAD_EPS
            or direction[0] * delta[0] + direction[1] * delta[1] <= 0
        ):
            return None
        matching = [v for v in pcb.vias if _node_key(v.position) == top[:2]]
        if len(matching) != 1:
            return None
        via = matching[0]
        net = pcb.get_net_by_name(net_name)
        if set(via.layers) != {"F.Cu", "B.Cu"} or not (
            via.net_name == net_name or (net is not None and via.net_number == net.number)
        ):
            return None
        members.append(seg)
        edges.add(edge)
        previous, current = edge, top
        while True:
            if current in nodes:
                return None
            nodes.add(current)
            onward = [(n, e) for n, e in graph.adjacency[current] if e is not previous]
            if current[2] == far_layer:
                far_nodes.append(current)
                break
            if len(onward) != 1 or onward[0][1].segment is not None:
                return None
            nxt, barrel = onward[0]
            if nxt[:2] != top[:2]:
                return None
            edges.add(barrel)
            previous, current = barrel, nxt
    if max(math.dist(a[:2], b[:2]) for a in far_nodes for b in far_nodes) > bound + _PAD_EPS:
        return None
    candidates = [
        e.segment
        for _, e in graph.adjacency[far_nodes[0]]
        if e.segment is not None
        and e.segment.layer == far_layer
        and all(
            point_to_segment_distance(*n[:2], *e.segment.start, *e.segment.end) <= _PAD_EPS
            for n in far_nodes
        )
    ]
    candidates = list({id(seg): seg for seg in candidates}.values())
    if len(candidates) != 1:
        return None
    trunk = candidates[0]
    ordered = sorted(far_nodes, key=lambda n: math.dist(n[:2], trunk.start))
    first, last = ordered[0], ordered[-1]
    for node in graph.adjacency:
        if (
            node[2] == far_layer
            and point_to_segment_distance(*node[:2], *first[:2], *last[:2]) <= _PAD_EPS
        ):
            nodes.add(node)
    if any(node in nodes and node != hub for node in graph.pads.values()):
        return None
    trunk_edges = set()
    for node in nodes:
        for other, edge in graph.adjacency[node]:
            if other in nodes and edge not in edges:
                if edge.segment is not trunk:
                    return None
                trunk_edges.add(edge)
    reached, pending = {first}, [first]
    while pending:
        for other, edge in graph.adjacency[pending.pop()]:
            if edge in trunk_edges and other not in reached:
                reached.add(other)
                pending.append(other)
    if not set(far_nodes) <= reached:
        return None
    edges.update(trunk_edges)
    exits = [(n, other, e) for n in nodes for other, e in graph.adjacency[n] if other not in nodes]
    if not _proved_load_exits(graph, nodes, exits, allow_remote_pad_tracks=True):
        return None
    members.append(trunk)
    if not _array_contacts_modeled(pcb, net_name, fp, pad, members, far_nodes, exits):
        return None
    return _ViaArray(nodes, edges, list({id(seg): seg for seg in members}.values()))


#: Consecutive barrel pitch bound of a mid-path via group, in multiples of
#: the largest pad diameter in that row (Issue #9725): 4.4 mm for
#: a row containing a 2.2 mm pad. Farther apart, two barrels are not one layer-change
#: structure and the copper between them stays judged as a loop.
_VIA_GROUP_PITCH_PADS = 2.0


_BarPath = list[tuple[_Node, _GraphEdge, _Node]]


def _barrel_links(
    graph: _CopperGraph,
    spans: dict[tuple[float, float], list[str]],
    taken: set[_Node],
) -> dict[str, dict[frozenset[tuple[float, float]], _BarPath]]:
    """Follow the original track edges across ordinary straight, two-ended joints."""
    links: dict[str, dict[frozenset[tuple[float, float]], _BarPath]] = {}
    terminals = taken.union(graph.pads.values())

    for pos, layers in spans.items():
        for layer in layers:
            start = _copper_node(pos, layer)
            for first, edge in graph.adjacency[start]:
                if edge.segment is None or first[2] != layer:
                    continue
                path = [(start, edge, first)]
                visited = {start}
                while True:
                    previous, incoming, current = path[-1]
                    if current in visited or current in terminals:
                        break
                    if current[:2] in spans:
                        # Visit each undirected path once. Retain every physical
                        # segment for the contact and bypass checks below.
                        if pos < current[:2] and layer in spans[current[:2]]:
                            same_layer = links.setdefault(layer, {})
                            pair = frozenset((pos, current[:2]))
                            same_layer.setdefault(pair, []).extend(path)
                        break
                    adjacent = graph.adjacency[current]
                    if len(adjacent) != 2:
                        break
                    nxt, outgoing = adjacent[1] if adjacent[0][0] == previous else adjacent[0]
                    src, dest = incoming.segment, outgoing.segment
                    if src is None or dest is None or nxt[2] != layer:
                        break
                    if _bonded_bar_overlap(src, dest) is None:
                        break
                    station = _track_station(src, current[:2])
                    if not extends_collinear(
                        _track_station(src, previous[:2]),
                        station,
                        station,
                        _track_station(dest, nxt[:2]),
                        _PAD_EPS,
                    ):
                        break
                    visited.add(current)
                    path.append((current, outgoing, nxt))
    return links


def _mid_path_via_groups(
    graph: _CopperGraph,
    pcb: PCB,
    net_name: str,
    taken: set[_Node],
    physical_contacts: Callable[[], CopperContactGraph],
) -> tuple[list[_ViaArray], dict[_GraphEdge, Segment | None]]:
    """Prove mid-path layer changes carried by several barrels (Issue #9725).

    A group is two or more same-net two-layer-spec vias, not in a pad and not
    already in ``taken``, chained in a row in which every consecutive pair is
    joined by a straight bar with no intervening branch on both of the
    same two layers ``La``/``Lb``. Consecutive barrel pitch is at most
    :data:`_VIA_GROUP_PITCH_PADS` times the largest pad diameter in the row. Every barrel therefore has its pad on both bars. Anything
    weaker stays a loop, so the net stays ``ambiguous``:

    * a barrel touching only one bar breaks the chain on the other layer;
    * any other modeled edge joining two members (a third bar, an inner-layer
      track, a doubled bar) is copper the group does not account for;
    * a same-net via, pad or track whose copper meets a bar or barrel
      without a modeled contact prevents contraction;
    * after removing the group's barrels, the two bars must lie in
      separate physical copper components, including their feeders;
    * the row must be a layer change: copper leaves it on ``La`` AND on
      ``Lb``, and not on both layers at two or more barrels each (that is a
      run doubled through the row -- stitching, judged as parallel copper);
    * a barrel contacting copper on a third layer permits a transfer the two
      bars do not prove, so the whole row stays uncontracted;
    * a via that qualifies for two layer pairs is left to neither.

    Contracting a group treats its barrels as sharing the transfer, so the
    layer change it yields has the summed barrel capacity. Every bar segment
    is still evidence checked at the full declared current. Return the edges
    of groups with unmodeled physical contacts as well, each mapped to the
    track that blocked its group when a track did (Issue #11281): a
    centerline-only parallel-track reduction cannot establish their current
    split either.
    """
    net = pcb.get_net_by_name(net_name)
    layer_names = {layer.name for layer in pcb.copper_layers}
    by_pos: dict[tuple[float, float], list[Via]] = {}
    for via in pcb.vias:
        if (
            _matches_net(via, net, net_name)
            and len(via.layers) == 2
            and len(set(via.layers)) == 2
            and all(layer in layer_names for layer in via.layers)
        ):
            by_pos.setdefault(_node_key(via.position), []).append(via)

    spans: dict[tuple[float, float], list[str]] = {}
    vias: dict[tuple[float, float], Via] = {}
    for pos, found in by_pos.items():
        if len(found) != 1:
            continue
        span = [
            layer
            for layer in COPPER_LAYER_ORDER
            if layer in layer_names and via_spans_layer(found[0].layers, layer)
        ]
        own = [_copper_node(pos, layer) for layer in span]
        # A via inside a pad was contracted into the pad hub: not a candidate.
        if any(node not in graph.adjacency or node in taken for node in own):
            continue
        spans[pos], vias[pos] = span, found[0]

    links = _barrel_links(graph, spans, taken)
    candidates: list[tuple[str, str, set[tuple[float, float]], list]] = []
    ordered = [layer for layer in COPPER_LAYER_ORDER if layer in links]
    for i, la in enumerate(ordered):
        for lb in ordered[i + 1 :]:
            pairs = [pair for pair, path in links[la].items() if path and links[lb].get(pair)]
            for group in _packed_barrel_rows(pairs, vias):
                group_pairs = [pair for pair in pairs if pair <= group]
                candidates.append((la, lb, group, group_pairs))

    claimed: dict[tuple[float, float], int] = {}
    for _, _, group, _ in candidates:
        for pos in group:
            claimed[pos] = claimed.get(pos, 0) + 1

    result: list[_ViaArray] = []
    unmodeled_edges: dict[_GraphEdge, Segment | None] = {}
    for la, lb, group, group_pairs in candidates:
        if any(claimed[pos] > 1 for pos in group):
            continue
        # A row: a simple chain of links, one per consecutive barrel pair.
        degree: dict[tuple[float, float], int] = {}
        for pair in group_pairs:
            for p in pair:
                degree[p] = degree.get(p, 0) + 1
        if len(group_pairs) != len(group) - 1 or max(degree.values()) > 2:
            continue
        nodes = {_copper_node(pos, layer) for pos in group for layer in spans[pos]}
        edges: set[_GraphEdge] = set()
        for pos in group:
            for layer in spans[pos]:
                for other, edge in graph.adjacency[_copper_node(pos, layer)]:
                    if edge.segment is None and other[:2] == pos and other in nodes:
                        edges.add(edge)
        bar_spans = []
        members = {}
        for layer in (la, lb):
            for pair in group_pairs:
                for start, edge, end in links[layer][pair]:
                    nodes.update((start, end))
                    edges.add(edge)
                    if edge.segment is not None:
                        members[id(edge.segment)] = edge.segment
                    for track in edge.tracks():
                        bar_spans.append((frozenset((start[:2], end[:2])), track))
        internal = [
            edge
            for node in nodes
            for other, edge in graph.adjacency[node]
            if other in nodes and edge not in edges
        ]
        if internal:
            continue
        exits = [
            (node, other, edge)
            for node in nodes
            for other, edge in graph.adjacency[node]
            if other not in nodes
        ]
        ports: dict[str, set[tuple[float, float]]] = {la: set(), lb: set()}
        for node, _, _ in exits:
            ports.setdefault(node[2], set()).add(node[:2])
        if len(ports) != 2 or not ports[la] or not ports[lb]:
            continue
        if len(ports[la]) >= 2 and len(ports[lb]) >= 2:
            continue
        rings = [(pos, layer, vias[pos].size / 2.0) for pos in group for layer in spans[pos]]
        modeled, unmodeled_track = _via_group_contacts_modeled(
            pcb, net_name, group, bar_spans, rings, exits
        )
        if not modeled or not _via_group_separates_bars(pcb, physical_contacts(), group, bar_spans):
            # A modeled bypass still has its real path and loop-free feeders.
            # A width-only contact is absent from that graph, so its remaining
            # edges cannot prove the row equivalent to ordinary parallel tracks.
            pos = next(iter(group))
            first, second = _copper_node(pos, la), _copper_node(pos, lb)
            _, ends = _contracted_component(graph, first, ())
            for edge in edges:
                if edge.segment is None:
                    ends.pop(edge, None)
            if _edge_route(ends, first, second) is None:
                unmodeled_edges.update(dict.fromkeys(edges, unmodeled_track))
            continue
        track_contacts = {
            pos: {
                id(track)
                for layer in (la, lb)
                for _, edge in graph.adjacency[_copper_node(pos, layer)]
                for track in edge.tracks()
            }
            for pos in group
        }
        result.append(_ViaArray(nodes, edges, list(members.values()), track_contacts))
    return result, unmodeled_edges


def _via_group_separates_bars(
    pcb: PCB,
    contacts: CopperContactGraph,
    group: set[tuple[float, float]],
    bar_spans: list[tuple[frozenset[tuple[float, float]], Segment]],
) -> bool:
    """Removing the group must disconnect its two bars in the physical copper."""
    from kicad_tools.validate.copper_contact import TRACK, VIA

    from .connectivity import _UnionFind

    barrels = set()
    tracks = {}
    for index, item in enumerate(contacts.items):
        if item.kind == VIA and item.center is not None and _node_key(item.center) in group:
            barrels.add(index)
        elif item.kind == TRACK and item.key[0] == "segment":
            tracks[id(pcb.segments[item.key[1]])] = index
    if len(barrels) != len(group):
        return False

    components = _UnionFind()
    for a, b in contacts.bonds:
        if a not in barrels and b not in barrels:
            components.union(a, b)
    bar_components: dict[str, set[int]] = {}
    for _, segment in bar_spans:
        track_index = tracks.get(id(segment))
        if track_index is None:
            return False
        bar_components.setdefault(segment.layer, set()).add(components.find(track_index))
    first, second = bar_components.values()
    return len(first) == len(second) == 1 and first.isdisjoint(second)


def _packed_barrel_rows(
    pairs: list[frozenset[tuple[float, float]]],
    vias: dict[tuple[float, float], Via],
) -> Iterator[set[tuple[float, float]]]:
    """Grow each connected row from its largest remaining pad, at that pad's bound."""
    adjacent: dict[tuple[float, float], list[tuple[float, float]]] = {}
    for pair in pairs:
        a, b = tuple(pair)
        adjacent.setdefault(a, []).append(b)
        adjacent.setdefault(b, []).append(a)
    remaining = set(adjacent)
    for first in sorted(adjacent, key=lambda pos: vias[pos].size, reverse=True):
        if first not in remaining:
            continue
        bound = _VIA_GROUP_PITCH_PADS * vias[first].size + _PAD_EPS
        remaining.remove(first)
        group, pending = {first}, [first]
        while pending:
            pos = pending.pop()
            for other in adjacent[pos]:
                if other in remaining and math.dist(pos, other) <= bound:
                    remaining.remove(other)
                    group.add(other)
                    pending.append(other)
        if len(group) > 1:
            yield group


def _via_group_contacts_modeled(
    pcb: PCB,
    net_name: str,
    group: set[tuple[float, float]],
    bar_spans: list[tuple[frozenset[tuple[float, float]], Segment]],
    rings: list[tuple[tuple[float, float], str, float]],
    exits: list[tuple[_Node, _Node, _GraphEdge]],
) -> tuple[bool, Segment | None]:
    """Reject unmodeled contacts with bar copper or barrel rings (#9725).

    The bar span between two linked barrels follows the actual joining
    track between their nearest centreline stations at its own width. A same-net
    feeder can meet local copper at a modeled exit. An offset track that
    only reaches the edge can bypass the group without a centreline join.
    """
    from shapely.geometry import LineString, Point

    from kicad_tools.validate.rules.clearance import _pad_on_layer, _pad_polygon

    net = pcb.get_net_by_name(net_name)
    pieces = [
        (
            segment.layer,
            _outer_buffer(
                LineString([_track_station(segment, pos) for pos in pair]), segment.width / 2
            ),
            segment.width / 2,
        )
        for pair, segment in bar_spans
    ]
    pieces.extend(
        (layer, _outer_buffer(Point(pos), radius), radius) for pos, layer, radius in rings
    )
    # An off-centre barrel can short a short section of an exiting track to
    # the bar station. Both points are real ports of that same convex track.
    track_exits = list(exits)
    for node, other, edge in exits:
        track = edge.segment
        if track is None:
            continue
        for pair, bar in bar_spans:
            if node[2] != bar.layer or node[:2] not in pair:
                continue
            station = _track_station(bar, node[:2])
            if (
                station != node[:2]
                and point_to_segment_distance(*station, *track.start, *track.end) <= _PAD_EPS
            ):
                track_exits.append((_copper_node(station, bar.layer), other, edge))
    # A cut just outside a barrel can leave the next piece's round cap
    # touching the row. A continuous straight stroke of unchanged width has
    # the same footprint however many end-to-end records describe it.
    ends: dict[tuple[float, float], list[Segment]] = {}
    for seg in _net_segments(pcb, net_name):
        for point in (seg.start, seg.end):
            ends.setdefault(_node_key(point), []).append(seg)
    bar_tracks = {id(s): s for _, s in bar_spans}
    pending = list(bar_tracks.values())
    while pending:
        seg = pending.pop()
        for point in (seg.start, seg.end):
            for neighbour in ends[_node_key(point)]:
                if (
                    id(neighbour) not in bar_tracks
                    and seg.width == neighbour.width
                    and _continuous_bar(seg, neighbour)
                ):
                    bar_tracks[id(neighbour)] = neighbour
                    pending.append(neighbour)
    unmodeled = _unmodeled_array_track(
        pcb, net_name, list(bar_tracks.values()), pieces, track_exits
    )
    if unmodeled is not None:
        return False, unmodeled
    for via in pcb.vias:
        if not _matches_net(via, net, net_name) or _node_key(via.position) in group:
            continue
        copper = _outer_buffer(Point(via.position), via.size / 2.0)
        if any(
            via_spans_layer(via.layers, layer) and copper.intersects(region)
            for layer, region, _ in pieces
        ):
            return False, None
    for footprint in pcb.footprints:
        for pad in footprint.pads:
            if not _matches_net(pad, net, net_name) or pad.type == "np_thru_hole":
                continue
            polygon = _pad_polygon(pad, footprint)
            if polygon is None:
                return False, None
            if any(
                _pad_on_layer(pad, layer) and polygon.intersects(region)
                for layer, region, _ in pieces
            ):
                return False, None
    return True, None


def _path_changes_layer_through(path_segments: Sequence[Segment], group: _ViaArray) -> bool:
    """True when path copper meets ``group``'s barrels on two layers (#9725)."""
    track_ids = set().union(*group.track_contacts.values())
    touched = {seg.layer for seg in path_segments if id(seg) in track_ids}
    return len(touched) >= 2


def _contracted_component(
    graph: _CopperGraph, start: _Node, arrays: Sequence[_ViaArray]
) -> tuple[dict[_Node, _Node], dict[_GraphEdge, tuple[_Node, _Node]]]:
    """``start``'s component with proved arrays contracted to one node each.

    Returns ``(roots, ends)``: the contraction map and, per surviving edge,
    its two contracted end nodes -- the same contraction
    :func:`_component_has_cycle` judges.
    """
    roots = {node: next(iter(array.nodes)) for array in arrays for node in array.nodes}
    contracted = {edge for array in arrays for edge in array.edges}
    ends: dict[_GraphEdge, tuple[_Node, _Node]] = {}
    seen, stack = {start}, [start]
    while stack:
        cur = stack.pop()
        for nxt, edge in graph.adjacency.get(cur, []):
            if edge not in contracted and edge not in ends:
                ends[edge] = (roots.get(cur, cur), roots.get(nxt, nxt))
            if nxt not in seen:
                seen.add(nxt)
                stack.append(nxt)
    return roots, ends


def _edge_route(
    ends: dict[_GraphEdge, tuple[_Node, _Node]],
    source: _Node,
    target: _Node,
    skip: _GraphEdge | None = None,
) -> list[tuple[_Node, _GraphEdge, _Node]] | None:
    """Fewest-edge route ``source`` -> ``target`` over ``ends``, avoiding ``skip``."""
    adjacency: dict[_Node, list[tuple[_Node, _GraphEdge]]] = {}
    for edge, (u, v) in ends.items():
        if edge is skip:
            continue
        adjacency.setdefault(u, []).append((v, edge))
        adjacency.setdefault(v, []).append((u, edge))
    parent: dict[_Node, tuple[_Node, _GraphEdge]] = {}
    visited, queue = {source}, deque([source])
    while queue:
        cur = queue.popleft()
        if cur == target:
            break
        for nxt, edge in adjacency.get(cur, []):
            if nxt not in visited:
                visited.add(nxt)
                parent[nxt] = (cur, edge)
                queue.append(nxt)
    if target not in visited:
        return None
    route: list[tuple[_Node, _GraphEdge, _Node]] = []
    node = target
    while node != source:
        prev, edge = parent[node]
        route.append((prev, edge, node))
        node = prev
    route.reverse()
    return route


def _loop_free_path_segments(
    graph: _CopperGraph, start: _Node, goal: _Node, arrays: Sequence[_ViaArray]
) -> tuple[tuple[Segment, ...], dict[int, list[tuple[float, float]]]]:
    """Path segments every ``start`` -> ``goal`` route crosses (Issue #9725).

    Under the same contraction as the cycle test, an edge whose removal
    disconnects the endpoints is a bridge between them: all the declared
    current crosses it however a loop elsewhere splits, exactly as on a
    resolved path. A segment qualifies only when EVERY modeled piece of it is
    such an edge, so a segment the loop rides for part of its length, an
    off-path spur and copper inside the loop are all excluded. Returned in
    route order from ``start``, alongside the modeled series intervals along
    each original track, measured from its start.
    """
    roots, ends = _contracted_component(graph, start, arrays)
    source, target = roots.get(start, start), roots.get(goal, goal)
    route = _edge_route(ends, source, target)
    if route is None:
        return (), {}
    separating = {edge for _, edge, _ in route if _edge_route(ends, source, target, edge) is None}
    pieces: dict[int, list[_GraphEdge]] = {}
    for edge in ends:
        if edge.segment is not None:
            pieces.setdefault(id(edge.segment), []).append(edge)
    found: dict[int, Segment] = {}
    series: dict[int, list[tuple[float, float]]] = {}
    for _, edge, _ in route:
        seg = edge.segment
        if seg is None or edge not in separating:
            continue
        if edge.span:
            first, last = sorted(math.dist(seg.start, _track_station(seg, p)) for p in edge.span)
            series.setdefault(id(seg), []).append((first, last))
        if all(piece in separating for piece in pieces[id(seg)]):
            found.setdefault(id(seg), seg)
    for track_id, intervals in series.items():
        merged: list[tuple[float, float]] = []
        for first, last in sorted(intervals):
            if merged and first <= merged[-1][1] + _PAD_EPS:
                merged[-1] = (merged[-1][0], max(last, merged[-1][1]))
            else:
                merged.append((first, last))
        series[track_id] = merged
    return tuple(found.values()), series


def _terminal_rail_contact(
    pcb: PCB,
    graph: _CopperGraph,
    endpoint: PathEndpoint,
    hub: _Node,
    feed: Segment,
    rail_ids: set[int],
    contacts: CopperContactGraph,
) -> dict[str, object]:
    """Locate copper shared by the terminal feed and a parallel arm outside the land.

    The contracted hub accounts for copper shared inside the terminal land.
    A second contact outside it can divert current into the rail earlier.
    """
    from kicad_tools.geometry.copper import CONTACT_AREA_EPSILON, padstack_copper_outlines
    from kicad_tools.validate.copper_contact import PAD, TRACK

    feed_index = None
    rails = set()
    land = None
    for index, item in enumerate(contacts.items):
        if feed.layer not in item.layers:
            continue
        if item.kind == PAD:
            fi, pi = item.key
            fp = pcb.footprints[fi]
            pad = fp.pads[pi]
            if (fp.reference, pad.number) == (endpoint.ref, endpoint.pad):
                stack = padstack_copper_outlines(fp, pad, {feed.layer})
                land = item.geom if stack is None else stack.get(feed.layer)
        elif item.kind == TRACK and item.key[0] == "segment":
            track = pcb.segments[item.key[1]]
            if track is feed:
                feed_index = index
            elif id(track) in rail_ids and hub in graph.item_nodes.get(id(track), ()):
                rails.add(index)
    if feed_index is None or not rails:
        return {}
    feed_item = contacts.items[feed_index]
    for a, b in contacts.bonds:
        if a != feed_index and b != feed_index:
            continue
        other = b if a == feed_index else a
        if other not in rails:
            continue
        rail = contacts.items[other]
        overlap = feed_item.geom.intersection(rail.geom)
        outside = overlap.difference(land) if land is not None else overlap
        if outside.area > CONTACT_AREA_EPSILON:
            point = outside.representative_point()
            return {
                "kind": "rail_contact",
                "layer": feed.layer,
                "position": [point.x, point.y],
                "endpoint": endpoint.label(),
            }
    return {}


def _unmodeled_bonds(
    pcb: PCB,
    graph: _CopperGraph,
    contacts: CopperContactGraph,
    groups: list[ParallelGroup],
    *,
    off_path_tracks: set[int] | None = None,
) -> set[tuple[int, int]]:
    """Physical bonds absent from the centerline model and its proved conductors."""
    from kicad_tools.validate.copper_contact import PAD, TRACK, VIA

    ids: dict[int, int] = {}
    for index, item in enumerate(contacts.items):
        if item.kind == TRACK and item.key[0] == "segment":
            ids[index] = id(pcb.segments[item.key[1]])
        elif off_path_tracks is None and item.kind == VIA:
            ids[index] = id(pcb.vias[item.key])
        elif off_path_tracks is None and item.kind == PAD:
            fp, pad = item.key
            ids[index] = id(pcb.footprints[fp].pads[pad])
    conductors = [{id(segment) for segment in group.segments} for group in groups]
    # Contacts within one continuous stroke add no alternative route. A contact
    # on an exposed tail or between tracks on distinct carriers still needs proof.
    conductors.extend({carrier, *tracks} for carrier, tracks in graph.contained_tracks.items())
    return {
        (a, b)
        for a, b in contacts.bonds
        if a in ids
        and b in ids
        and (off_path_tracks is None or ids[a] in off_path_tracks or ids[b] in off_path_tracks)
        and graph.item_nodes.get(ids[a], set()).isdisjoint(graph.item_nodes.get(ids[b], ()))
        and not any(ids[a] in conductor and ids[b] in conductor for conductor in conductors)
    }


def _candidate_via_array_leg_count(
    graph: _CopperGraph,
    pcb: PCB,
    hub: _Node,
    pad: Pad,
    net_name: str,
    arms: list[tuple[_Node, _GraphEdge]] | None = None,
    *,
    fp: Footprint,
) -> int:
    """Count intact local via arms; fewer than two does not prove safe branching.

    Ordinary single-via branches also require terminal proof for every exit.
    Missing, wrong-net or distant vias must not erase damaged-array evidence.
    """
    bound = _pad_locality_bound(fp, pad)
    net = pcb.get_net_by_name(net_name)
    count = 0
    for top, edge in graph.adjacency.get(hub, []) if arms is None else arms:
        seg = edge.segment
        if seg is None or seg.layer != hub[2]:
            continue
        if _seg_length(seg) > bound + _PAD_EPS:
            continue
        matching = [v for v in pcb.vias if _node_key(v.position) == top[:2]]
        if len(matching) != 1:
            continue
        via = matching[0]
        if len(via.layers) < 2 or not (
            via.net_name == net_name or (net is not None and via.net_number == net.number)
        ):
            continue
        count += 1
    return count


def _sense_tap_segments(
    graph: _CopperGraph,
    hub: _Node,
    arm: tuple[_Node, _GraphEdge],
    max_width: float,
    declared: set[tuple[str, str]],
) -> list[Segment] | None:
    """Return the copper of a Kelvin sense tap hanging off ``hub`` via ``arm``.

    A tap is acyclic copper, strictly narrower than the widest arm at the
    hub, that ends only at pad terminals of other footprints (never a
    declared endpoint pad, never back at the hub). Anything else -- a rejoin,
    a dangling end, an equally wide leg -- is not proved to be a tap. An
    unused end of a via barrel that transfers current elsewhere is not dangling.
    """
    terminals = {node for key, node in graph.pads.items() if key[:2] not in declared}
    declared_nodes = {node for key, node in graph.pads.items() if key[:2] in declared}
    first, incoming = arm
    segments: dict[int, Segment] = {}
    visited: set[_Node] = set()
    pending = [(first, incoming)]
    while pending:
        node, previous = pending.pop()
        if node == hub or node in visited or node in declared_nodes:
            return None
        visited.add(node)
        if previous.segment is not None:
            if previous.segment.width >= max_width - _PAD_EPS:
                return None
            segments[id(previous.segment)] = previous.segment
        onward = [(n, e) for n, e in graph.adjacency[node] if e is not previous]
        if not onward and node not in terminals and not previous.barrel_has_transfer:
            return None
        pending.extend(onward)
    return list(segments.values())


def _route_overlaps(
    graph: _CopperGraph,
    route: list[_GraphEdge],
    group_tracks: set[int],
) -> tuple[set[int], dict[int, tuple[Segment, ...]]]:
    """Whole-track coverage and measured partial spans for overlapping strokes.

    Coverage needs every interval, including any exposed tail. Width and length
    belong only to the carrier of each traversed interval. Proved parallel arms
    and via rows also carry current outside the single BFS walk.
    """
    taken = set(route)
    whole: set[int] = set()
    clipped: set[int] = set()
    for track, edges in graph.overlap_edges.items():
        covered = all(edge in taken or id(edge.segment) in group_tracks for edge in edges)
        if covered:
            whole.add(track)
        if track not in group_tracks and (
            not covered or any(id(e.segment) != track for e in edges)
        ):
            clipped.add(track)
    pieces: dict[int, list[Segment]] = {}
    for edge in reversed(route):
        seg = edge.segment
        if seg is not None and id(seg) in clipped and edge.span is not None:
            pieces.setdefault(id(seg), []).append(
                replace(seg, start=edge.span[0], end=edge.span[1])
            )
    return whole, {track: tuple(spans) for track, spans in pieces.items()}


def _cycle_blocks(graph: _CopperGraph, start: _Node) -> Iterator[list[tuple[_GraphEdge, bool]]]:
    """Biconnected edge blocks, marking the edges that close a DFS cycle.

    Use edge identity for parallel edges and an explicit stack for long nets.
    A self-loop (e.g. an unproved pad contraction) stays in the graph.
    """
    order = {start: 0}
    low = {start: 0}
    pending: list[tuple[_GraphEdge, bool]] = []
    stack: list[tuple[_Node, _GraphEdge | None, int, Iterator[tuple[_Node, _GraphEdge]]]] = [
        (start, None, 0, iter(graph.adjacency[start]))
    ]
    while stack:
        node, incoming, first, arms = stack[-1]
        for neighbour, edge in arms:
            if edge is incoming:
                continue
            if neighbour not in order:
                order[neighbour] = low[neighbour] = len(order)
                stack.append((neighbour, edge, len(pending), iter(graph.adjacency[neighbour])))
                pending.append((edge, False))
                break
            if order[neighbour] < order[node]:
                low[node] = min(low[node], order[neighbour])
                pending.append((edge, True))
        else:
            stack.pop()
            if stack:
                parent = stack[-1][0]
                low[parent] = min(low[parent], low[node])
                if low[node] >= order[parent]:
                    block = pending[first:]
                    del pending[first:]
                    if len(block) > 1:
                        yield block


def _without_off_path_loops(
    graph: _CopperGraph, start: _Node, route: list[_GraphEdge], required: dict[str, float]
) -> tuple[_CopperGraph, tuple[Segment, ...]]:
    """A cyclic block off the source-to-sink route attaches through one junction.

    Every simple route crosses the same sequence of blocks, including the
    whole block of a genuine alternate arm. Break only the closing edges of
    thin off-route blocks, so all other copper remains reachable for checking.
    """
    on_route = set(route)
    omitted: set[_GraphEdge] = set()
    loops: list[Segment] = []
    for block in _cycle_blocks(graph, start):
        if any(
            edge in on_route
            or edge.segment is None
            or edge.segment.width >= required[edge.segment.layer]
            for edge, _ in block
        ):
            continue
        if len({edge.segment.layer for edge, _ in block if edge.segment}) != 1:
            continue
        for edge, closing in block:
            if closing and edge.segment is not None:
                omitted.add(edge)
                loops.append(edge.segment)
    if not omitted:
        return graph, ()
    arms = {
        node: [(n, e) for n, e in neighbours if e not in omitted]
        for node, neighbours in graph.adjacency.items()
    }
    return replace(graph, adjacency=arms), tuple(loops)


def _component_has_cycle(
    graph: _CopperGraph, start: _Node, arrays: Sequence[_ViaArray] = ()
) -> bool:
    """Contract only physically proved arrays; keep every other cycle visible."""
    roots = {node: next(iter(array.nodes)) for array in arrays for node in array.nodes}
    visited_nodes, visited_roots = {start}, {roots.get(start, start)}
    seen_edges: set[_GraphEdge] = set()
    contracted = {edge for array in arrays for edge in array.edges}
    stack = [start]
    while stack:
        cur = stack.pop()
        for nxt, edge in graph.adjacency.get(cur, []):
            if edge not in contracted:
                seen_edges.add(edge)
            if nxt not in visited_nodes:
                visited_nodes.add(nxt)
                visited_roots.add(roots.get(nxt, nxt))
                stack.append(nxt)
    return len(seen_edges) > len(visited_roots) - 1


def _component_cycle_witness(
    graph: _CopperGraph,
    start: _Node,
    arrays: Sequence[_ViaArray] = (),
    goal: _Node | None = None,
) -> dict[str, object]:
    """Name one edge that closes a loop in ``start``'s component (issue #8368).

    Same contraction rules as :func:`_component_has_cycle`; the first edge
    whose ends are already connected (union-find over contracted roots) is the
    witness.  Empty dict when there is no cycle.  ``"loop_branches"`` names
    both branches of that loop (Issue #9725, see :func:`_loop_branches`);
    ``goal`` lets a declared endpoint count as one of the loop's junctions.
    """
    roots = {node: next(iter(array.nodes)) for array in arrays for node in array.nodes}
    contracted = {edge for array in arrays for edge in array.edges}
    parent: dict[_Node, _Node] = {}

    def find(n: _Node) -> _Node:
        parent.setdefault(n, n)
        while parent[n] != n:
            parent[n] = parent[parent[n]]
            n = parent[n]
        return n

    seen_nodes, seen_edges = {start}, set()
    stack = [start]
    while stack:
        cur = stack.pop()
        for nxt, edge in graph.adjacency.get(cur, []):
            if edge not in contracted and edge not in seen_edges:
                seen_edges.add(edge)
                ra, rb = find(roots.get(cur, cur)), find(roots.get(nxt, nxt))
                if ra == rb:
                    witness: dict[str, object]
                    if edge.segment is not None:
                        seg = edge.segment
                        witness = {
                            "kind": "segment",
                            "layer": seg.layer,
                            "start": list(seg.start),
                            "end": list(seg.end),
                            "width": seg.width,
                        }
                    else:
                        witness = {"kind": "via", "layer": cur[2], "position": [cur[0], cur[1]]}
                    branches = _loop_branches(graph, start, arrays, edge, cur, nxt, goal)
                    if branches:
                        witness["loop_branches"] = branches
                    return witness
                parent[ra] = rb
            if nxt not in seen_nodes:
                seen_nodes.add(nxt)
                stack.append(nxt)
    return {}


def _loop_branches(
    graph: _CopperGraph,
    start: _Node,
    arrays: Sequence[_ViaArray],
    closing: _GraphEdge,
    cur: _Node,
    nxt: _Node,
    goal: _Node | None = None,
) -> list[dict[str, object]]:
    """Both branches of the loop ``closing`` closes (Issue #9725).

    The loop is ``closing`` plus the fewest-edge route back between its ends.
    A junction is a loop node with a third edge or a declared endpoint (the
    current enters or leaves there). Where the loop has exactly two, the
    branches are the loop's two arcs between them (the two parallel paths the
    current could split over); otherwise they are ``closing`` itself and the
    return route. Each branch is ``{"start", "end", "layers", "segments",
    "vias"}``: its end junctions (board-relative), the copper layers it
    runs on, and how many routed segments and via barrels it holds.
    A track-bearing branch also names the physical layer at each displayed end.
    The segment_uuids list identifies its source tracks when the board supplies IDs.
    Each barrel record keeps its physical XY and contacted layer pair before
    junction contraction, which can map distinct barrels to one displayed point.
    """
    roots, ends = _contracted_component(graph, start, arrays)
    if closing not in ends:
        return []
    u, v = ends[closing]
    back = _edge_route(ends, v, u, skip=closing)
    if back is None:
        return []
    # The cycle as an ordered ring of (node, edge to next node).
    ring = [(u, closing), *[(a, edge) for a, edge, _ in back]]
    if len(ring) < 2:
        # ``closing`` returns to the node it left (both ends inside one pad
        # or contracted array): the other branch is that copper itself, which
        # the witness already locates.
        return []
    degree: dict[_Node, int] = {}
    for a, b in ends.values():
        degree[a] = degree.get(a, 0) + 1
        degree[b] = degree.get(b, 0) + 1
    endpoints = {roots.get(n, n) for n in (start, goal) if n is not None}
    junctions = [
        i for i, (node, _) in enumerate(ring) if degree.get(node, 0) >= 3 or node in endpoints
    ]
    if len(junctions) != 2:
        junctions = [0, 1]
    first, second = junctions
    arcs = [ring[first:second], ring[second:] + ring[:first]]

    def point(node: _Node, actual: _Node) -> list[float]:
        # A contracted array's root is an arbitrary member: quote the real
        # node the loop edge touched where there is one.
        shown = actual if roots.get(actual, actual) == node else node
        return [shown[0], shown[1]]

    def junction_point(node: _Node) -> list[float]:
        if node == u:
            return point(node, cur)
        if node == v:
            return point(node, nxt)
        return [node[0], node[1]]

    def endpoint_layer(edge: _GraphEdge, junction: _Node) -> str | None:
        if edge.segment is not None:
            return edge.segment.layer
        if edge.ends is not None and edge.roots is not None:
            # A barrel can meet a pad or a via array on a different layer
            # from its representative node. Follow both contractions.
            for copper, hub in zip(edge.ends, edge.roots, strict=True):
                if roots.get(hub, hub) == junction:
                    return copper[2]
        return None

    start_junction, end_junction = ring[first][0], ring[second][0]
    out: list[dict[str, object]] = []
    for index, arc in enumerate(arcs):
        segments = {id(e.segment): e.segment for _, e in arc if e.segment is not None}
        layers = list(dict.fromkeys(s.layer for s in segments.values()))
        barrels = []
        for _, edge in arc:
            if edge.segment is None and edge.ends is not None:
                first_end, last_end = edge.ends
                if first_end[2] != last_end[2]:
                    barrels.append(
                        {
                            "position": [first_end[0], first_end[1]],
                            "layers": [first_end[2], last_end[2]],
                        }
                    )
        branch: dict[str, object] = {
            "start": junction_point(start_junction),
            "end": junction_point(end_junction),
            "layers": layers,
            "barrels": barrels,
            "segments": len(segments),
            "segment_uuids": [s.uuid for s in segments.values() if s.uuid],
            "vias": sum(1 for _, e in arc if e.segment is None),
        }
        if segments:
            start_edge, end_edge = arc[0][1], arc[-1][1]
            if index:
                start_edge, end_edge = end_edge, start_edge  # second arc runs back to the start
            for key, edge, node in (
                ("start_layer", start_edge, start_junction),
                ("end_layer", end_edge, end_junction),
            ):
                layer = endpoint_layer(edge, node)
                if layer is not None:
                    branch[key] = layer
        out.append(branch)
    return out


@dataclass(eq=False)
class _SPEdge:
    """Edge of the series-parallel reduction used by :func:`_reduce_parallel_groups`."""

    u: _Node
    v: _Node
    segments: list[Segment]
    groups: tuple[ParallelGroup, ...] = ()


def _group_qualifies(branches: list[list[Segment]]) -> bool:
    """A simple parallel group: one layer per branch, same route, overlapped
    same-layer copper.

    Branches on different layers must follow the same route (each endpoint
    within half the group's narrowest width of the other branch). Branches
    on one layer must instead **overlap** -- their copper forms one
    contiguous bar -- which holds while the centreline offset stays under
    half the pair's summed widths (issue #9542); a tangency or a real gap
    does not share current any better than two separate conductors, so it
    stays unsupported.
    """
    if any(not b or len({s.layer for s in b}) != 1 for b in branches):
        return False
    tol = min(s.width for b in branches for s in b) / 2.0
    # Branches span the same two junctions, so each must lie on every other.
    for branch in branches:
        for other in branches:
            if other is branch:
                continue
            if branch[0].layer == other[0].layer:
                overlap = (
                    _branch_min_width(branch) + _branch_min_width(other)
                ) / 2.0 - _max_branch_distance(branch, other)
                if overlap <= _SAME_LAYER_OVERLAP_EPS:
                    return False
                continue
            for seg in branch:
                for point in (seg.start, seg.end):
                    if all(
                        point_to_segment_distance(*point, *ref.start, *ref.end) > tol
                        for ref in other
                    ):
                        return False
    return True


def _reduce_parallel_groups(
    graph: _CopperGraph,
    start: _Node,
    goal: _Node | None,
    arrays: Sequence[_ViaArray] = (),
    blockers: list[list[Segment]] | None = None,
    *,
    route_groups: list[ParallelGroup] | None = None,
) -> list[ParallelGroup] | None:
    """Clear a cycle by contracting simple parallel groups (issue #8790).

    Via barrels are zero-resistance and contracted; edges joining the same two
    junctions are merged when they form a qualifying group (see
    :func:`_group_qualifies`); dead-end leaves that are not a declared
    endpoint are pruned first (a test-point stub is a tree branch, not a
    loop, issue #9492); non-load degree-2 junctions are series-merged.
    Returns the groups used when the component reduces to a tree, ``None``
    otherwise (a loop through another load, a mesh, same-layer detours), so the
    caller keeps today's ambiguity and witness.  When ``blockers`` is given, the
    branches of the first same-junction-pair group failing
    :func:`_group_qualifies` are appended to it (issue #8804).  ``goal=None``
    declares ``start`` the only endpoint, so every dead-end leaf is pruned --
    the view the conservative branch proof takes of a trunk with its spur set
    aside (Issue #10799). When supplied, `route_groups` receives only groups
    on the remaining terminal path after the entire component has been proved.
    """
    roots = {node: next(iter(a.nodes)) for a in arrays for node in a.nodes}
    contracted = {edge for a in arrays for edge in a.edges}
    parent: dict[_Node, _Node] = {}

    def find(n: _Node) -> _Node:
        parent.setdefault(n, n)
        while parent[n] != n:
            parent[n] = parent[parent[n]]
            n = parent[n]
        return n

    raw: dict[int, tuple[_Node, _Node, _GraphEdge]] = {}
    seen, stack = {start}, [start]
    while stack:
        cur = stack.pop()
        for nxt, edge in graph.adjacency.get(cur, []):
            if edge not in contracted:
                raw.setdefault(id(edge), (roots.get(cur, cur), roots.get(nxt, nxt), edge))
            if nxt not in seen:
                seen.add(nxt)
                stack.append(nxt)
    for u, v, edge in raw.values():
        if edge.segment is None:
            parent[find(u)] = find(v)
    edges: list[_SPEdge] = []
    for u, v, edge in raw.values():
        if edge.segment is None:
            continue
        ru, rv = find(u), find(v)
        if ru == rv:
            return None
        edges.append(_SPEdge(ru, rv, [edge.segment]))
    keep = {find(roots.get(n, n)) for n in (start, goal, *graph.pads.values()) if n is not None}
    # A dead-end stub (e.g. a test point hanging off a power bar, issue #9492)
    # is a tree branch: it carries no path current, but its junction keeps the
    # bar from series-merging, so a two-layer bar never forms a group and the
    # path stays ambiguous. Prune leaves that are not a declared endpoint
    # before grouping. Pruning here -- not in _build_graph -- keeps the stub
    # in the graph, so the audit still reports it as uncovered copper.
    endpoints = {find(roots.get(start, start))}
    if goal is not None:
        endpoints.add(find(roots.get(goal, goal)))
    groups: list[ParallelGroup] = []
    changed = True
    while changed:
        changed = False
        degree: dict[_Node, int] = {}
        for e in edges:
            degree[e.u] = degree.get(e.u, 0) + 1
            degree[e.v] = degree.get(e.v, 0) + 1
        stubs = [
            e
            for e in edges
            if (degree[e.u] == 1 and e.u not in endpoints)
            or (degree[e.v] == 1 and e.v not in endpoints)
        ]
        if stubs:
            edges = [e for e in edges if e not in stubs]
            changed = True
        # Series-merge non-load degree-2 junctions to a fixpoint BEFORE the
        # grouping pass below. A half-merged junction pair -- some branches
        # already merged, one still in pieces -- would otherwise qualify and
        # group with only some of its parallel branches, then group AGAIN
        # around the merged edge on a later pass, nesting one group inside
        # another and double-listing the first group's segments across the
        # two (three overlapping same-layer bars, issue #9542). Series
        # merging never changes a node's degree besides removing the merged
        # node itself, so running it straight to exhaustion before grouping
        # or stub pruning is order-safe.
        while True:
            incident: dict[_Node, list[_SPEdge]] = {}
            for e in edges:
                incident.setdefault(e.u, []).append(e)
                incident.setdefault(e.v, []).append(e)
            merged_one = False
            for node, inc in incident.items():
                if node in keep or len(inc) != 2 or inc[0] is inc[1]:
                    continue
                a, b = inc
                ends = [x for e in (a, b) for x in (e.u, e.v) if x != node]
                if len(ends) != 2 or ends[0] == ends[1]:
                    continue
                merged = _SPEdge(ends[0], ends[1], a.segments + b.segments, a.groups + b.groups)
                edges = [e for e in edges if e is not a and e is not b] + [merged]
                merged_one = True
                break
            if not merged_one:
                break
            changed = True
        by_pair: dict[frozenset[_Node], list[_SPEdge]] = {}
        for e in edges:
            by_pair.setdefault(frozenset((e.u, e.v)), []).append(e)
        for members in by_pair.values():
            if len(members) < 2:
                continue
            branches = [m.segments for m in members]
            if not _group_qualifies(branches):
                if blockers is not None and not blockers:
                    blockers.extend(list(b) for b in branches)
                continue
            group = ParallelGroup(tuple(tuple(b) for b in branches))
            groups.append(group)
            merged = _SPEdge(
                members[0].u,
                members[0].v,
                [s for b in branches for s in b],
                tuple(child for member in members for child in member.groups) + (group,),
            )
            edges = [e for e in edges if e not in members] + [merged]
            changed = True
    nodes = {n for e in edges for n in (e.u, e.v)}
    if edges and len(edges) > len(nodes) - 1:
        return None
    if route_groups is not None:
        # Leaf pruning leaves only the source-to-sink path in the proved tree.
        # Keep edge provenance: a single authored track may span several junctions.
        retained = {id(group) for edge in edges for group in edge.groups}
        route_groups.extend(group for group in groups if id(group) in retained)
    return groups


# Rail arms a conservative branch proof enumerates before refusing (Issue
# #10799). A trunk that reduces to a tree of two-branch groups has
# 2**(k+1) arms over k groups; beyond this the report would be noise.
_MAX_BRANCH_ARMS = 64


def _contracted_adjacency(
    graph: _CopperGraph, roots: dict[_Node, _Node], contracted: set[_GraphEdge]
) -> dict[_Node, list[tuple[_Node, _GraphEdge]]]:
    """``graph`` with proved via arrays contracted, as :func:`_reduce_parallel_groups` reads it."""
    adjacency: dict[_Node, list[tuple[_Node, _GraphEdge]]] = {}
    for node, edges in graph.adjacency.items():
        for nxt, edge in edges:
            if edge not in contracted:
                adjacency.setdefault(roots.get(node, node), []).append((roots.get(nxt, nxt), edge))
    return adjacency


def _spur_takeoff(
    adjacency: dict[_Node, list[tuple[_Node, _GraphEdge]]], start: _Node, goal: _Node
) -> tuple[_Node, list[tuple[_Node, _Node, _GraphEdge]]] | None:
    """Follow bridges back from the sink to the first vertex on a cycle.

    A bend, trace split or via along the unique spur can introduce another
    bridge. Edge identity distinguishes the DFS parent edge from a parallel
    edge that closes a cycle.

    Returns the takeoff and the spur as route steps ``(from, to, edge)`` in
    takeoff -> sink order. Every step is a bridge separating the sink from
    ``start``, so a simple route from the takeoff to the sink must cross
    them in order and the spur is unique without searching for it.
    """
    disc: dict[_Node, int] = {start: 0}
    low: dict[_Node, int] = {start: 0}
    previous: dict[_Node, tuple[_Node, _GraphEdge]] = {}
    stack: list[tuple[_Node, _GraphEdge | None, Iterator[tuple[_Node, _GraphEdge]]]] = [
        (start, None, iter(adjacency.get(start, ())))
    ]
    while stack:
        node, by, edges = stack[-1]
        descended = False
        for nxt, edge in edges:
            if edge is by:
                continue
            if nxt in disc:
                low[node] = min(low[node], disc[nxt])
                continue
            disc[nxt] = low[nxt] = len(disc)
            previous[nxt] = (node, edge)
            stack.append((nxt, edge, iter(adjacency.get(nxt, ()))))
            descended = True
            break
        if descended:
            continue
        stack.pop()
        if stack:
            above = stack[-1][0]
            low[above] = min(low[above], low[node])
    if goal not in disc:
        return None
    node = goal
    steps: list[tuple[_Node, _Node, _GraphEdge]] = []
    while node != start:
        above, edge = previous[node]
        if low[node] <= disc[above]:
            break
        steps.append((above, node, edge))
        node = above
    steps.reverse()
    return node, steps


def _route_blocks(
    adjacency: dict[_Node, list[tuple[_Node, _GraphEdge]]], start: _Node, goal: _Node
) -> set[_Node]:
    """Nodes of the biconnected blocks on the ``start`` -> ``goal`` block path.

    Only these nodes lie on a simple ``start`` -> ``goal`` route, so the arm
    search never wanders into a dead-end branch hanging off the trunk.
    """
    disc: dict[_Node, int] = {start: 0}
    low: dict[_Node, int] = {start: 0}
    parent: dict[_Node, _Node | None] = {start: None}
    blocks: list[set[_Node]] = []
    edge_stack: list[tuple[_Node, _Node]] = []
    stack: list[tuple[_Node, _GraphEdge | None, Iterator[tuple[_Node, _GraphEdge]]]] = [
        (start, None, iter(adjacency.get(start, ())))
    ]
    while stack:
        node, by, edges = stack[-1]
        descended = False
        for nxt, edge in edges:
            if edge is by:
                continue
            if nxt in disc:
                if disc[nxt] < disc[node]:
                    edge_stack.append((node, nxt))
                    low[node] = min(low[node], disc[nxt])
                continue
            disc[nxt] = low[nxt] = len(disc)
            parent[nxt] = node
            edge_stack.append((node, nxt))
            stack.append((nxt, edge, iter(adjacency.get(nxt, ()))))
            descended = True
            break
        if descended:
            continue
        stack.pop()
        if stack:
            above = stack[-1][0]
            low[above] = min(low[above], low[node])
            if low[node] >= disc[above]:
                block: set[_Node] = set()
                while edge_stack:
                    u, v = edge_stack.pop()
                    block.update((u, v))
                    if (u, v) == (above, node):
                        break
                blocks.append(block)
    if goal not in disc:
        return set()
    if start == goal:
        return {start}
    # The block-cut structure is a tree: walk it from ``goal`` to ``start``.
    owners: dict[_Node, list[int]] = {}
    for index, block in enumerate(blocks):
        for node in block:
            owners.setdefault(node, []).append(index)
    came: dict[int, int | None] = {}
    seen_nodes = {goal}
    queue: list[tuple[_Node, int | None]] = [(goal, None)]
    found: int | None = None
    for node, via in queue:
        if node == start:
            found = via
            break
        for index in owners.get(node, ()):
            if index in came:
                continue
            came[index] = via
            for other in blocks[index]:
                if other not in seen_nodes:
                    seen_nodes.add(other)
                    queue.append((other, index))
    if found is None:
        return set()
    route_nodes: set[_Node] = set()
    walk: int | None = found
    while walk is not None:
        route_nodes.update(blocks[walk])
        walk = came[walk]
    return route_nodes


# Adjacency lookups the arm search may spend before refusing (Issue #10799).
_MAX_BRANCH_SEARCH = 20_000


def _simple_routes(
    adjacency: dict[_Node, list[tuple[_Node, _GraphEdge]]],
    start: _Node,
    goal: _Node,
    limit: int,
    allowed: set[_Node] | None = None,
) -> list[list[tuple[_Node, _Node, _GraphEdge]]] | None:
    """Every simple ``start`` -> ``goal`` route, as steps in route order.

    ``None`` once more than ``limit`` routes are found or the search budget
    is spent, so a mesh can neither be enumerated nor mistaken for a handful
    of arms. ``allowed`` confines the search to those nodes.
    """
    routes: list[list[tuple[_Node, _Node, _GraphEdge]]] = []
    visited = {start}
    nodes = [start]
    route: list[tuple[_Node, _Node, _GraphEdge]] = []
    stack = [iter(adjacency.get(start, ()))]
    work = 0
    while stack:
        for nxt, edge in stack[-1]:
            work += 1
            if work > _MAX_BRANCH_SEARCH:
                return None
            if nxt in visited or (allowed is not None and nxt not in allowed):
                continue
            if nxt == goal:
                routes.append([*route, (nodes[-1], nxt, edge)])
                if len(routes) > limit:
                    return None
                continue
            visited.add(nxt)
            route.append((nodes[-1], nxt, edge))
            nodes.append(nxt)
            stack.append(iter(adjacency.get(nxt, ())))
            break
        else:
            stack.pop()
            if stack:
                visited.discard(nodes.pop())
                route.pop()
    return routes


def _step_spans(steps: Sequence[tuple[_Node, _Node, _GraphEdge]]) -> tuple[TraversedSpan, ...]:
    """Traversed track intervals of route ``steps``, split edges included.

    An edge without end bookkeeping keeps its whole track: over-reporting a
    track is the safe direction for a width check.
    """
    out: list[TraversedSpan] = []
    for step in steps:
        spans, _, _, _ = _route_traversal([step])
        if spans:
            out.extend(spans)
        elif step[2].segment is not None and step[2].ends is None:
            out.append(TraversedSpan(step[2].segment, 0.0, _seg_length(step[2].segment), 1))
    return tuple(out)


@dataclass(frozen=True)
class _ProvedBranch:
    proof: BranchProof
    #: The trunk's groups, exactly as the force path's own reduction finds them.
    groups: tuple[ParallelGroup, ...]
    #: Every simple ``source -> takeoff -> sink`` step sequence (each arm + spur).
    routes: tuple[tuple[tuple[_Node, _Node, _GraphEdge], ...], ...] = ()


def _prove_branches(
    graph: _CopperGraph,
    start: _Node,
    goal: _Node,
    arrays: Sequence[_ViaArray],
    blockers: list[list[Segment]],
) -> tuple[_ProvedBranch, None] | tuple[None, str]:
    """Prove a declared tap conservatively, arm by arm (Issue #10799).

    The declared source sits on a doubled trunk and the sink hangs off it by
    one spur. Every source -> sink route is one rail arm followed by that
    same spur, so how the current splits among the arms never has to be
    known: it is enough that each arm and the spur carry the whole declared
    current on their own. The proof is made only when

    * the takeoff -- the junction where the spur leaves the doubled trunk
      -- exists, and exactly one simple route leaves it to the sink;
    * the trunk still reduces to a tree of proved parallel groups once the
      spur is pruned as the dead end it is, which is the verification the
      force path's own resolution demands of the same copper; and
    * the arms from the source to the takeoff are few enough to enumerate.

    Nothing here judges a width; the caller checks every listed segment, and
    every layer change among them, at the declaration's full current.

    Returns:
        ``(proof, None)`` with the trunk's groups, or ``(None, why)`` when the
        proof cannot be made -- an ambiguous takeoff, a spur that is not
        unique, or an unverified trunk. ``blockers`` receives the branches of
        a trunk that failed to form a parallel group, for the witness.
    """
    roots = {node: next(iter(array.nodes)) for array in arrays for node in array.nodes}
    contracted = {edge for array in arrays for edge in array.edges}
    adjacency = _contracted_adjacency(graph, roots, contracted)
    source, sink = roots.get(start, start), roots.get(goal, goal)
    found_takeoff = _spur_takeoff(adjacency, source, sink)
    if found_takeoff is None:
        return None, "no route reaches the sink from the source"
    takeoff, spur_steps = found_takeoff
    if takeoff == sink:
        return None, "the sink lies on a cycle, so the spur is not unique"
    if takeoff == source:
        return None, "no rail arms precede the spur"
    found = _reduce_parallel_groups(graph, start, None, arrays, blockers)
    if not found:
        return None, (
            "the rail arms do not form a verified parallel group once the spur is set aside"
        )
    arms = _simple_routes(
        adjacency,
        source,
        takeoff,
        _MAX_BRANCH_ARMS,
        allowed=_route_blocks(adjacency, source, takeoff),
    )
    if arms is None:
        return None, f"more than {_MAX_BRANCH_ARMS} rail arms reach the takeoff"

    ordered_pairs = sorted(
        ((_step_spans(route), tuple(route) + tuple(spur_steps)) for route in arms),
        key=lambda item: (sum(span.hi - span.lo for span in item[0]), len(item[0])),
    )
    proof = BranchProof(
        takeoff=takeoff[:2],
        takeoff_layer=takeoff[2],
        arm_spans=tuple(spans for spans, _ in ordered_pairs),
        spur_spans=_step_spans(spur_steps),
    )
    return (
        _ProvedBranch(
            proof=proof,
            groups=tuple(found),
            routes=tuple(steps for _, steps in ordered_pairs),
        ),
        None,
    )


def _witness_point(point: object, origin: tuple[float, float]) -> str:
    x, y = cast("list[float]", point)[:2]
    return f"({x + origin[0]:.3f}, {y + origin[1]:.3f})"


def shift_witness(witness: dict[str, object], origin: tuple[float, float]) -> dict[str, object]:
    """A copy of ``witness`` quoted in the frame offset by ``origin``.

    :attr:`PathResolution.witness` is board-relative, like every router
    coordinate. This moves its ``position``, ``start`` and ``end`` -- and those
    of every nested branch or barrel record -- by ``origin`` (pass
    ``PCB.board_origin`` for the sheet frame the KiCad GUI shows). Absent keys
    stay absent, never injecting ``0``; the input is not mutated. The one
    shifter behind the structured ``witness`` every JSON report emits, so it
    lands in the same frame :func:`witness_text` renders (Issue #8928, #11457).
    """
    out = dict(witness)

    def sheet(point: object) -> list[float]:
        x, y = cast("list[float]", point)[:2]
        return [x + origin[0], y + origin[1]]

    for key in ("start", "end", "position"):
        if key in out:
            out[key] = sheet(out[key])
    for key in ("blocking_branches", "loop_branches", "unmodeled_via_row_tracks"):
        branches = cast("list[dict[str, object]]", out.get(key) or [])
        if not branches:
            continue
        shifted: list[dict[str, object]] = []
        for branch in branches:
            record = {**branch, "start": sheet(branch["start"]), "end": sheet(branch["end"])}
            barrels = cast("list[dict[str, object]]", branch.get("barrels") or [])
            if barrels:
                record["barrels"] = [
                    {**barrel, "position": sheet(barrel["position"])} for barrel in barrels
                ]
            shifted.append(record)
        out[key] = shifted
    return out


def _barrel_overlap_text(witness: dict[str, object], origin: tuple[float, float]) -> str:
    """A round PTH whose single track end covers only part of its barrel."""
    track = cast("str | None", witness.get("track_uuid"))
    if track:
        track = f"[track {track}]"
    else:
        track = (
            f"{_witness_point(witness['start'], origin)}->{_witness_point(witness['end'], origin)}"
        )
    return (
        f"barrel overlap at {witness['endpoint']}: "
        f"{cast('float', witness['track_width_mm']):.3f} mm track {track} on {witness['layer']} "
        f"ends {cast('float', witness['center_offset_mm']):.6f} mm from the "
        f"{cast('float', witness['drill_mm']):.3f} mm drill centre; full-barrel overlap margin "
        f"{cast('float', witness['barrel_overlap_margin_mm']):+.6f} mm"
    )


def witness_text(witness: dict[str, object], origin: tuple[float, float] = (0.0, 0.0)) -> str:
    """The witness object alone, e.g. ``segment (x, y)->(x, y) on B.Cu`` (Issue #8928).

    :attr:`PathResolution.witness` is board-relative, like every router
    coordinate. ``origin`` is the frame the caller reports in: pass
    ``PCB.board_origin`` to quote sheet positions (what the KiCad GUI shows),
    or leave the default to quote board-relative ones. Coordinates are
    formatted to 3 dp. Empty string for an empty witness.
    """
    if not witness:
        return ""
    if witness.get("kind") == "pad":
        return f"pad centre at {_witness_point(witness['position'], origin)}"
    if witness.get("kind") == "segment":
        start = _witness_point(witness["start"], origin)
        end = _witness_point(witness["end"], origin)
        return f"segment {start}->{end} on {witness['layer']}"
    if witness.get("kind") == "rail_contact":
        return (
            f"rail contact at {_witness_point(witness['position'], origin)} on {witness['layer']}"
        )
    if witness.get("kind") == "barrel_overlap":
        return _barrel_overlap_text(witness, origin)
    return f"via barrel at {_witness_point(witness['position'], origin)}"


def describe_witness(witness: dict[str, object], origin: tuple[float, float] = (0.0, 0.0)) -> str:
    """Render ``witness`` as the `` [witness: ...] [blocking branches: ...]`` suffix.

    The one renderer for :attr:`PathResolution.witness` (Issue #8928).
    :attr:`PathResolution.reason` carries no coordinates, so each surface that
    reports an ambiguous path appends this with its own ``origin`` -- the
    resolution itself stays frame-free. See :func:`witness_text` for the frame
    and format. Empty string for an empty witness.
    """
    if not witness:
        return ""
    out = f" [witness: {witness_text(witness, origin)}]"
    branches = cast("list[dict[str, object]]", witness.get("blocking_branches") or [])
    if branches:
        parts = [
            f"{_witness_point(b['start'], origin)}->{_witness_point(b['end'], origin)}"
            f" on {b['layer']}"
            for b in branches
        ]
        out += f" [blocking branches: {'; '.join(parts)}]"
    loop = cast("list[dict[str, object]]", witness.get("loop_branches") or [])
    if loop:
        parts = []
        for b in loop:
            layers = "/".join(cast("list[str]", b.get("layers") or []))
            location = f"on {layers}" if layers else "across a copper contact"
            if not layers and b.get("vias"):
                location = "on via barrels"
            detail = f"{b['segments']} segment(s)"
            if b.get("vias"):
                detail += f", {b['vias']} via barrel(s)"
            start = _witness_point(b["start"], origin)
            end = _witness_point(b["end"], origin)
            if b.get("start_layer"):
                start += f" [{b['start_layer']}]"
            if b.get("end_layer"):
                end += f" [{b['end_layer']}]"
            parts.append(f"{start}->{end} {location} ({detail})")
            track_ids = cast("list[str]", b.get("segment_uuids") or [])
            if b["segments"] == 1 and track_ids:
                parts[-1] += f" [track {track_ids[0]}]"
            if not b["segments"]:
                for barrel in cast("list[dict[str, object]]", b.get("barrels") or []):
                    span = "/".join(cast("list[str]", barrel["layers"]))
                    parts[-1] += f" [barrel {_witness_point(barrel['position'], origin)} {span}]"
        out += f" [loop branches: {'; '.join(parts)}]"
    tracks = cast("list[dict[str, object]]", witness.get("unmodeled_via_row_tracks") or [])
    if tracks:
        # The copper that kept a via row a loop lies outside the loop drawn
        # above, so it is located by its own geometry (Issue #11281).
        parts = []
        for track in tracks:
            parts.append(witness_text(track, origin))
            if track.get("uuid"):
                parts[-1] += f" [track {track['uuid']}]"
        out += f" [unmodeled via-row track contact: {'; '.join(parts)}]"
    return out


def _chain_branch_segments(branch: list[Segment]) -> list[Segment]:
    """Order a branch's segments into one path-ordered chain.

    Series merging concatenates a branch's edges in reduction order, so a
    stepped branch reaches the blocking-branches witness as e.g.
    ``[rejoin, step, run]``; a witness that wants the branch's true
    endpoints needs them chained first (the ambiguity message of issue
    #9542, whose stepped bars otherwise render a degenerate start==end
    span). Segments that do not form one chain keep their given order.
    """
    remaining = list(branch)
    if not remaining:
        return remaining
    chain = [remaining.pop(0)]
    while remaining:
        tail = _node_key(chain[-1].end)
        head = _node_key(chain[0].start)
        for i, seg in enumerate(remaining):
            if _node_key(seg.start) == tail:
                chain.append(seg)
                break
            if _node_key(seg.end) == head:
                chain.insert(0, seg)
                break
        else:
            break
        remaining.pop(i)
    return chain


def _unmodeled_track_witness(segment: Segment) -> dict[str, object]:
    """One blocking track as a board-relative record (Issue #11281).

    Shaped like a top-level segment witness so :func:`witness_text` renders
    it. A saved segment need not carry a UUID, so the layer and endpoints
    always identify it; ``uuid`` is present only when the board has one.
    """
    record: dict[str, object] = {
        "kind": "segment",
        "layer": segment.layer,
        "start": [segment.start[0], segment.start[1]],
        "end": [segment.end[0], segment.end[1]],
    }
    if segment.uuid:
        record["uuid"] = segment.uuid
    return record


def _blocking_branches_witness(blockers: list[list[Segment]]) -> list[dict[str, object]]:
    witness: list[dict[str, object]] = []
    for branch in blockers:
        chain = _chain_branch_segments(list(branch))
        if not chain:
            continue
        witness.append(
            {
                "layer": chain[0].layer,
                "start": [chain[0].start[0], chain[0].start[1]],
                "end": [chain[-1].end[0], chain[-1].end[1]],
            }
        )
    return witness


def _pad_covers(
    pcb: PCB,
    ref: str,
    pad_number: str,
    point: tuple[float, float],
    layer: str | None = None,
) -> bool:
    """Test a uniquely authored endpoint; ambiguous selectors cannot pick a pad."""
    footprints = [fp for fp in pcb.footprints if fp.reference == ref]
    if len(footprints) != 1:
        return False
    fp = footprints[0]
    pads = [pad for pad in fp.pads if pad.number == pad_number]
    return len(pads) == 1 and _physical_pad_covers(fp, pads[0], point, layer)


def _custom_land_supports_contacts(
    fp: Footprint, pad: Pad, key: tuple[int, int], contacts: CopperContactGraph
) -> bool:
    """Prove that the pad graph can represent every physical bond to a custom land."""
    from shapely.geometry import Point

    from kicad_tools.geometry.copper import custom_pad_board_outline, pad_board_center
    from kicad_tools.validate.copper_contact import PAD, TRACK, VIA

    if pad.type != "smd" or pad.drill or pad.drill_offset != (0.0, 0.0):
        return False
    outline = custom_pad_board_outline(pad, pad_board_center(pad, fp.position, fp.rotation))
    if outline is None or outline.geom_type != "Polygon" or not outline.is_valid:
        return False
    for index, item in enumerate(contacts.items):
        if item.kind != PAD or item.key != key:
            continue
        if len(item.layers) != 1:
            return False
        # The connectivity graph checks a via centre against nonstandard
        # pads. Its outer ring can touch this land from outside the outline.
        if any(
            other.kind == VIA
            and other.center is not None
            and not item.layers.isdisjoint(other.layers)
            and outline.distance(Point(other.center)) <= other.radius + _PAD_EPS
            for other in contacts.items
        ):
            return False
        for a, b in contacts.bonds:
            if index not in (a, b):
                continue
            other = contacts.items[b if a == index else a]
            if other.kind != TRACK or not other.straight:
                return False
            # The path graph contracts endpoints inside a pad. A lateral
            # contact, or a track crossing a void between two such endpoints,
            # cannot be represented by that contraction.
            inside = sum(outline.covers(Point(point)) for point in other.endpoints)
            if not inside or (inside == 2 and not outline.covers(other.line)):
                return False
            if outline.intersection(other.line).geom_type not in {"Point", "LineString"}:
                return False
        return True
    return False


def _pad_copper_layers(pad: Pad, board_layers: Iterable[str]) -> frozenset[str]:
    """The copper layers a pad is on: every board layer for ``*.Cu``, else its named ones."""
    layers: set[str] = set()
    for name in pad.layers:
        if name == "*.Cu":
            layers.update(board_layers)
        elif name == "F&B.Cu":
            layers.update(("F.Cu", "B.Cu"))
        elif name.endswith(".Cu"):
            layers.add(name)
    return frozenset(layers)


def _pad_land_on(pad: Pad, layer: str) -> Pad | None:
    """The pad's land on ``layer``: its own, or the one its padstack defines there.

    ``None`` when a padstack neither names nor models that layer, which then
    cannot be covered (Issue #11465).
    """
    lands = padstack_layer_pads(pad, (layer,))
    if lands is None:
        return pad
    return lands.get(layer)


def _physical_pad_covers(
    fp: Footprint, pad: Pad, point: tuple[float, float], layer: str | None = None
) -> bool:
    """True if ``point`` lies on the named pad's copper.

    Exact extent test in the pad's own rotated frame rather than a fixed
    tolerance: pads are not points, and a router may legitimately terminate a
    trace anywhere inside one. On board09 the ``+5V_OUT`` force path enters
    the 2.29 x 2.03 mm shunt pad ``RSH1.4`` through THREE stubs at 0.015 mm,
    0.785 mm and 0.815 mm from its center -- all plainly on the pad, none at
    its center.

    ``pad.rotation`` is absolute (it already includes the footprint's
    rotation -- see :class:`~kicad_tools.schema.pcb.Pad`), so the point is
    un-rotated by that angle alone.

    With ``layer``, the copper is the pad's land on that layer
    (:func:`_pad_land_on`): a padstack gives its back and inner layers lands
    of their own, so a track ending on an enlarged back land is on the pad
    while one in that land's shadow off the smaller front land is not
    (Issue #11465).
    """
    from kicad_tools.core.geometry import rotate_pad_offset

    if layer is not None:
        land = _pad_land_on(pad, layer)
        if land is None:
            return False
        pad = land
    offset = rotate_pad_offset(pad.position[0], pad.position[1], fp.rotation)
    center = (fp.position[0] + offset[0], fp.position[1] + offset[1])
    if pad.shape == "custom":
        from shapely.geometry import Point

        from kicad_tools.geometry.copper import custom_pad_board_outline

        outline = custom_pad_board_outline(pad, center)
        return outline is not None and bool(outline.covers(Point(point)))
    try:
        half_w = float(pad.size[0]) / 2.0
        half_h = float(pad.size[1]) / 2.0
    except (TypeError, ValueError, IndexError):
        return False
    if half_w <= 0.0 or half_h <= 0.0:
        return False

    dx = point[0] - center[0]
    dy = point[1] - center[1]
    # Inverse of the forward KiCad pad rotation (board -> pad-local frame).
    local_x, local_y = rotate_pad_offset(dx, dy, -float(getattr(pad, "rotation", 0.0) or 0.0))
    # The drill is at the anchor. The copper is displaced in pad-local axes.
    local_x -= pad.drill_offset[0]
    local_y -= pad.drill_offset[1]
    if not (math.isfinite(local_x) and math.isfinite(local_y)):
        return False
    if (
        pad._sexp_node is not None
        and pad._sexp_node.find_child("chamfer") is not None
        and pad.shape != "roundrect"
    ):
        return False

    if pad.shape == "circle":
        radius = min(half_w, half_h)
        return math.hypot(local_x, local_y) <= radius + _PAD_EPS
    if pad.shape == "oval":
        # KiCad ovals are capsules, not ellipses.
        radius = min(half_w, half_h)
        dx = max(abs(local_x) - (half_w - radius), 0.0)
        dy = max(abs(local_y) - (half_h - radius), 0.0)
        return math.hypot(dx, dy) <= radius + _PAD_EPS
    if pad.shape == "rect":
        return abs(local_x) <= half_w + _PAD_EPS and abs(local_y) <= half_h + _PAD_EPS
    if pad.shape == "roundrect":
        edge_x, edge_y = half_w - abs(local_x), half_h - abs(local_y)
        if min(edge_x, edge_y) < -_PAD_EPS:
            return False
        if pad._sexp_node is not None and (
            rratios := pad._sexp_node.find_children("roundrect_rratio")
        ):
            if (
                len(rratios) != 1
                or len(rratios[0].children) != 1
                or not rratios[0].children[0].is_atom
                or rratios[0].get_float(0) is None
            ):
                return False
        ratio = pad.roundrect_rratio
        if not 0 <= ratio <= 0.5:
            return False
        chamfer = routing_pad_chamfer(pad)
        if chamfer is None:
            return False
        selected, cut_ratio = chamfer
        corner = ("top" if local_y < 0 else "bottom") + ("_left" if local_x < 0 else "_right")
        if corner in selected:
            # A straight cut joins two points this distance along the edges.
            cut = 2 * min(half_w, half_h) * cut_ratio
            return edge_x + edge_y >= cut - _PAD_EPS
        radius = 2 * min(half_w, half_h) * ratio
        dx = max(abs(local_x) - (half_w - radius), 0.0)
        dy = max(abs(local_y) - (half_h - radius), 0.0)
        return math.hypot(dx, dy) <= radius + _PAD_EPS
    # Custom/trapezoid copper cannot be inferred from its bounding rectangle.
    return False


def _resolve_endpoint(
    pcb: PCB, endpoint: PathEndpoint, expected_net: str | None
) -> tuple[ResolvedEndpoint | None, str | None]:
    """Resolve a declared pad against the board.

    ``expected_net`` is the net the declaration says the pad must sit on. A
    measurement's shunt and sense pads (Issue #11165) declare no net, so
    ``None`` accepts whichever net the pad carries and reports it back.
    """
    footprints = [fp for fp in pcb.footprints if fp.reference == endpoint.ref]
    if len(footprints) > 1:
        return None, f"component {endpoint.ref!r} is ambiguous: multiple physical footprints"
    fp = footprints[0] if footprints else None
    if fp is None:
        return None, f"component {endpoint.ref!r} not found on board"
    matches = [p for p in fp.pads if p.number == endpoint.pad]
    if len(matches) > 1:
        return (
            None,
            f"pad {endpoint.label()} has multiple physical occurrences; contact is unsupported",
        )
    pad = matches[0] if matches else None
    if pad is None:
        return None, f"pad {endpoint.label()} not found on component {endpoint.ref!r}"
    if expected_net is not None and pad.net_name != expected_net:
        return None, (
            f"pad {endpoint.label()} resolves to net {pad.net_name!r}, expected {expected_net!r}"
        )
    pos = pcb.get_pad_position(endpoint.ref, endpoint.pad)
    if pos is None:
        return None, f"could not compute board position for pad {endpoint.label()}"
    return (
        ResolvedEndpoint(
            ref=endpoint.ref,
            pad=endpoint.pad,
            position=pos,
            net_number=pad.net_number,
            net_name=pad.net_name,
        ),
        None,
    )


def _unattached_terminal_diagnostic(
    pcb: PCB, endpoint: ResolvedEndpoint, role: str, contacts: CopperContactGraph
) -> tuple[str, dict[str, object]]:
    """Why a physical terminal has no modeled attachment, and what broke the proof.

    Returns ``(reason, witness)``. ``reason`` is prose only (Issue #8928); the
    witness is board-relative and rendered by :func:`describe_witness`. Only
    a centered round plated terminal bonded to one straight track segment
    that stops short of its whole barrel carries a witness (Issue #11457):
    a partial contact is a physical bond the current-path graph cannot model
    -- not an open circuit and not a measured thermal capacity. Every other
    case keeps ``{}`` and names its own cause, so the reasons a reader sees
    are exactly the cases :func:`_single_cap_barrel` tells apart.
    """
    from kicad_tools.validate.copper_contact import VIA

    label = f"{role} pad {endpoint.ref}.{endpoint.pad}"
    found = next(
        (
            (fp_index, pad_index)
            for fp_index, fp in enumerate(pcb.footprints)
            if fp.reference == endpoint.ref
            for pad_index, pad in enumerate(fp.pads)
            if pad.number == endpoint.pad
        ),
        None,
    )
    if found is None:
        return f"{label} has no routed copper touching it", {}
    pad = pcb.footprints[found[0]].pads[found[1]]
    cap = _single_cap_barrel(pad, found, contacts)
    unmodeled = f"{label} touches routed copper but has no modeled terminal attachment"
    if cap.outcome == "open":
        return f"{label} has no routed copper touching it", {}
    if cap.outcome == "unsupported":
        return (
            f"{unmodeled}: its pad or drill geometry is not supported by the "
            "single-cap full-barrel test",
            {},
        )
    if cap.outcome == "multiple":
        return (
            f"{unmodeled}: multiple bonded copper contacts prevent the single-cap full-barrel test",
            {},
        )
    if cap.outcome == "not_segment":
        assert cap.track is not None
        contact = "a via barrel" if cap.track.kind == VIA else "an arc"
        return (
            f"{unmodeled}: its single bonded contact is {contact}, not a straight track segment",
            {},
        )
    if cap.outcome == "enclosed":
        return (
            f"{unmodeled}: its single bonded track segment encloses the barrel at both "
            "ends, so neither end alone can be bound",
            {},
        )
    if cap.outcome != "missed":
        # A bound end the graph could not place (e.g. a zero-length segment):
        # nothing geometric to report.
        return unmodeled, {}
    assert cap.track is not None and cap.item is not None and cap.item.center is not None
    segment = pcb.segments[cap.track.key[1]]
    center: tuple[float, float] = cap.item.center
    nearest = min(cap.track.endpoints, key=lambda point: math.dist(point, center))
    offset = math.dist(nearest, center)
    margin = round(cap.track.half_width - offset - pad.drill / 2, 6) + 0.0
    witness: dict[str, object] = {
        "kind": "barrel_overlap",
        "endpoint": f"{endpoint.ref}.{endpoint.pad}",
        "role": role,
        "position": [center[0], center[1]],
        "track_uuid": segment.uuid or None,
        "layer": segment.layer,
        "start": [segment.start[0], segment.start[1]],
        "end": [segment.end[0], segment.end[1]],
        "drill_mm": pad.drill,
        "track_width_mm": segment.width,
        "center_offset_mm": round(offset, 6),
        "barrel_overlap_margin_mm": margin,
    }
    return (
        f"{unmodeled}: its single bonded track segment misses the single-cap "
        "full-barrel overlap (partial barrel contact, not an open circuit)",
        witness,
    )


def resolve_current_path(
    pcb: PCB, spec: CurrentPathSpec, *, design_rules: DesignRules | None = None
) -> PathResolution:
    """Resolve one declared current-path spec against a loaded board.

    Fails closed at every step: a missing/replaced/off-net pad, a pad with
    no routed copper reaching it, or a net whose copper contains a loop
    reachable from the endpoints all produce an explicit non-``"resolved"``
    status rather than a silent fallback.

    Args:
        pcb: A loaded :class:`~kicad_tools.schema.pcb.PCB`.
        spec: The declared current-path intent to resolve.
        design_rules: Optional design rules of the board's manufacturer
            profile. When given, the packed tie-row grouping behind
            :attr:`PathResolution.layer_changes` bounds row gaps by the same
            same-net via spacing rule ``reinforce`` places rows by (#8992),
            so a widened ``min_clearance_mm`` cannot place a row that then
            fails to group. Without it the historical constant bound
            applies. The parameter is additive and optional: the
            rules-free call sites keep today's behaviour.

    Returns:
        A :class:`PathResolution` describing the outcome.
    """
    source, source_err = _resolve_endpoint(pcb, spec.source, spec.net_name)
    if source is None:
        return PathResolution(
            spec=spec,
            status=STATUS_UNRESOLVED,
            reason=source_err or "source endpoint unresolved",
        )
    sink, sink_err = _resolve_endpoint(pcb, spec.sink, spec.net_name)
    if sink is None:
        return PathResolution(
            spec=spec,
            status=STATUS_UNRESOLVED,
            reason=sink_err or "sink endpoint unresolved",
            source=source,
        )
    if source.net_number != sink.net_number:
        return PathResolution(
            spec=spec,
            status=STATUS_UNRESOLVED,
            reason=(
                f"source {spec.source.label()} and sink {spec.sink.label()} resolve to "
                f"different nets ({source.net_name!r} vs {sink.net_name!r})"
            ),
            source=source,
            sink=sink,
        )

    net_segments = _net_segments(pcb, spec.net_name)
    if not net_segments:
        return PathResolution(
            spec=spec,
            status=STATUS_UNRESOLVED,
            reason=f"net {spec.net_name!r} has no routed copper",
            source=source,
            sink=sink,
        )

    net_number = source.net_number

    @cache
    def physical_contacts() -> CopperContactGraph:
        from kicad_tools.validate.connectivity import ConnectivityValidator
        from kicad_tools.validate.copper_contact import build_copper_contact_graph

        return build_copper_contact_graph(ConnectivityValidator(pcb), net_number, with_bonds=True)

    # Unknown shapes, an unmodelled padstack or repeated physical pad numbers
    # might hide alternate routes. Refuse the net rather than silently
    # ignoring their copper.
    layers = {layer.name for layer in pcb.copper_layers}
    unsupported = None
    for fp_index, fp in enumerate(pcb.footprints):
        seen_numbers: set[str] = set()
        for pad_index, pad in enumerate(fp.pads):
            if pad.net_name != spec.net_name or pad.type == "np_thru_hole":
                continue
            modeled = padstack_is_modeled(pad, _pad_copper_layers(pad, layers))
            supported = (
                pad.shape
                in {
                    "rect",
                    "roundrect",
                    "circle",
                    "oval",
                }
                and modeled
            )
            if pad.shape == "custom":
                supported = modeled and _custom_land_supports_contacts(
                    fp, pad, (fp_index, pad_index), physical_contacts()
                )
            if pad.number in seen_numbers or not supported:
                unsupported = f"unsupported physical pad contact at {fp.reference}.{pad.number}"
            seen_numbers.add(pad.number)
    if any(seg.layer not in layers for seg in net_segments):
        unsupported = "routed copper uses a layer absent from the board stackup"
    if unsupported:
        return PathResolution(
            spec=spec, status=STATUS_UNRESOLVED, reason=unsupported, source=source, sink=sink
        )

    if spec.source == spec.sink:
        # Degenerate self-path: a declaration whose source and sink are the
        # same pad covers no copper, so it resolves trivially without needing
        # anything attached to the graph at all (preserved from before the
        # pad-extent attachment below existed).
        return PathResolution(
            spec=spec, status=STATUS_RESOLVED, source=source, sink=sink, segments=(), length_mm=0.0
        )

    row_ports, cap_joints = _via_row_ports(pcb, net_number, physical_contacts)
    adjacency = _build_graph(
        net_segments, pcb, spec.net_name, row_ports, cap_joints, physical_contacts=physical_contacts
    )
    # Attach each endpoint by its pad's own extent, not by an exact center
    # hit: a trace terminating anywhere inside the pad is electrically on it,
    # and several traces landing on one pad are shorted by it. Without this,
    # an ordinary sub-millimetre router offset reports a perfectly good force
    # path as "unresolved" -- a FALSE fail-closed, which teaches users to
    # delete declarations and is every bit as unsafe as the silent pass this
    # rule exists to prevent.
    start = adjacency.pads.get((source.ref, source.pad, 0))
    goal = adjacency.pads.get((sink.ref, sink.pad, 0))

    if start is None or goal is None:
        role, unattached = ("source", source) if start is None else ("sink", sink)
        reason, witness = _unattached_terminal_diagnostic(
            pcb, unattached, role, physical_contacts()
        )
        return PathResolution(
            spec=spec,
            status=STATUS_UNRESOLVED,
            reason=reason,
            source=source,
            sink=sink,
            witness=witness,
        )

    route = _bfs_path(adjacency, start, goal)
    if route is None:
        return PathResolution(
            spec=spec,
            status=STATUS_UNRESOLVED,
            reason="no continuous copper path found between declared endpoints",
            source=source,
            sink=sink,
        )

    path_segments, route_edges, route_steps = route
    arrays: list[_ViaArray] = []
    sense_taps: list[Segment] = []
    for endpoint, terminal in ((spec.source, source), (spec.sink, sink)):
        array = _endpoint_via_array(adjacency, pcb, endpoint, spec.net_name)
        if array is not None and not any(array.nodes & previous.nodes for previous in arrays):
            arrays.append(array)
        elif array is None:
            hub = adjacency.pads.get((endpoint.ref, endpoint.pad, 0))
            endpoint_fp = pcb.get_footprint(endpoint.ref)
            endpoint_pad = (
                next((p for p in endpoint_fp.pads if p.number == endpoint.pad), None)
                if endpoint_fp
                else None
            )
            arms = adjacency.adjacency.get(hub, []) if hub is not None else []
            # Kelvin sense taps are not force fanout legs: set them aside
            # (and record them as evidence) before judging the remaining arms.
            widest = max((e.segment.width for _, e in arms if e.segment is not None), default=0.0)
            declared = {(spec.source.ref, spec.source.pad), (spec.sink.ref, spec.sink.pad)}
            taps = [
                (arm, tap)
                for arm in arms
                if hub is not None and arm[1].segment is not None
                for tap in [_sense_tap_segments(adjacency, hub, arm, widest, declared)]
                if tap
            ]
            # Exactly one tap per pad: several thin via legs are
            # indistinguishable from a damaged fanout and stay ambiguous.
            if len(taps) == 1:
                sense_taps.extend(taps[0][1])
                arms = [arm for arm in arms if arm is not taps[0][0]]
            # A single-via ordinary branch is supported only when all arms
            # lead through acyclic copper to actual pad terminals. Counting
            # surviving vias alone would accept a damaged array after missing
            # barrels or receiving copper turn other arms into dangling ends.
            if (
                hub is not None
                and endpoint_fp is not None
                and endpoint_pad is not None
                and endpoint_pad.type == "smd"
                and len(arms) >= 2
                and any(
                    edge.segment is not None
                    and any(_node_key(v.position) == node[:2] for v in pcb.vias)
                    for node, edge in arms
                )
                and (
                    _candidate_via_array_leg_count(
                        adjacency, pcb, hub, endpoint_pad, spec.net_name, arms, fp=endpoint_fp
                    )
                    >= 2
                    or not _proved_load_exits(
                        adjacency,
                        {hub},
                        [(hub, node, edge) for node, edge in arms],
                        allow_remote_pad_tracks=True,
                    )
                )
            ):
                return PathResolution(
                    spec=spec,
                    status=STATUS_AMBIGUOUS,
                    source=source,
                    sink=sink,
                    reason=(
                        f"endpoint via fanout at {endpoint.label()} is outside the proved "
                        "local pad-to-trunk motif"
                    ),
                    witness={"kind": "pad", "position": list(terminal.position)},
                )
    source_pin, sink_pin = (source.ref, source.pad), (sink.ref, sink.pad)

    def physical_spans(unmodeled_bonds: set[tuple[int, int]] | None = None) -> PhysicalPathSegments:
        from kicad_tools.analysis.trace_length import physical_path_segments

        return physical_path_segments(
            pcb, physical_contacts(), source_pin, sink_pin, unmodeled_bonds
        )

    def proved_series_segments(
        evidence: PhysicalPathSegments,
    ) -> tuple[tuple[Segment, ...], dict[int, tuple[Segment, ...]]]:
        candidates, series = _loop_free_path_segments(adjacency, start, goal, contracted)
        segment_ids = {id(pcb.segments[i]) for i in evidence.unavoidable}
        whole = tuple(seg for seg in candidates if id(seg) in segment_ids)
        partial = {}
        for index, intervals in evidence.partial.items():
            seg = pcb.segments[index]
            if id(seg) not in series:
                continue
            # A proved via row can occupy the end of an otherwise series
            # track. An unrelated track or via touching midway still
            # withholds that track, even if a shorter tail is a bridge.
            boundaries = {_node_key(seg.start), _node_key(seg.end)}
            boundaries.update(
                _node_key(_track_station(seg, pos))
                for group in via_groups
                for pos, tracks in group.track_contacts.items()
                if id(seg) in tracks
            )
            spans = tuple(
                replace(seg, start=a, end=b)
                for a, b in intervals
                if _node_key(a) in boundaries
                and _node_key(b) in boundaries
                and any(
                    low - _PAD_EPS <= math.dist(seg.start, a)
                    and math.dist(seg.start, b) <= high + _PAD_EPS
                    for low, high in series[id(seg)]
                )
            )
            if spans:
                partial[id(seg)] = spans
        return whole, partial

    # Mid-path layer changes carried by several barrels (Issue #9725) are
    # contracted like endpoint arrays; only groups the declared path changes
    # layer through become evidence (an off-path group still is no loop).
    via_groups, unmodeled_edges = _mid_path_via_groups(
        adjacency,
        pcb,
        spec.net_name,
        {node for array in arrays for node in array.nodes},
        physical_contacts,
    )
    contracted = [*arrays, *via_groups]
    # Every proposed port is a measured copper bond. An unproved group can
    # expose a real return through another barrel. Its component must retain
    # that cycle rather than reduce it as an ordinary parallel trace pair.
    unproved_barrels = {barrel for _, barrel in row_ports} - {
        node for group in contracted for node in group.nodes
    }
    component_edges = (
        _contracted_component(adjacency, start, ())[1]
        if unmodeled_edges or unproved_barrels
        else {}
    )
    unmodeled_group_edges = unmodeled_edges.keys() & component_edges.keys()
    unproved_row = bool(unproved_barrels) and not unproved_barrels.isdisjoint(
        node for ends in component_edges.values() for node in ends
    )
    parallel_groups: list[ParallelGroup] = []
    route_groups: list[ParallelGroup] = []
    blockers: list[list[Segment]] = []
    has_cycle = _component_has_cycle(adjacency, start, contracted)
    cycle_graph = adjacency
    off_path_loops: tuple[Segment, ...] = ()
    if has_cycle and not (unmodeled_group_edges or unproved_row):
        from kicad_tools.physics.ampacity import required_widths_for

        required = required_widths_for(pcb, spec.thermal_design_current().current_a, design_rules)
        cycle_graph, off_path_loops = _without_off_path_loops(
            adjacency, start, route_edges, required
        )
        if off_path_loops:
            has_cycle = _component_has_cycle(cycle_graph, start, contracted)
        if has_cycle:
            parallel_groups = (
                _reduce_parallel_groups(
                    cycle_graph, start, goal, contracted, blockers, route_groups=route_groups
                )
                or []
            )
    # A declared conservative branch check (Issue #10799) is the one way a
    # loop may still resolve: each rail arm into the takeoff and the unique
    # spur beyond it are then judged alone at the full declared current, so
    # the split the loop leaves unknown never matters. The proof needs the
    # same unmodeled-copper clearance the grouped resolution above needed.
    proved: _ProvedBranch | None = None
    branch_failure: str | None = None
    ordinary_group_ids = {id(seg) for group in parallel_groups for seg in group.segments}
    if (
        has_cycle
        and spec.branch_check == BRANCH_CHECK_CONSERVATIVE
        and not (unmodeled_group_edges or unproved_row)
    ):
        # The opt-in is honoured even when the ordinary parallel reduction
        # already resolved the path: the per-arm check is what was asked for.
        branch_blockers: list[list[Segment]] = []
        proved, branch_failure = _prove_branches(
            cycle_graph, start, goal, contracted, branch_blockers
        )
        if proved is not None:
            parallel_groups = list(proved.groups)
        else:
            # The requested proof failed. The summed-width reduction of the
            # same loop is not what was asked for and would credit a split
            # nobody established, so the path stays ambiguous and carries
            # the proof's own reason (Issue #10799 review).
            if not parallel_groups and not blockers:
                blockers.extend(branch_blockers)
            parallel_groups = []
    if has_cycle and not parallel_groups:
        witness = _component_cycle_witness(cycle_graph, start, contracted, goal)
        if witness and unmodeled_group_edges:
            blocking_tracks = {
                id(blocking): blocking
                for blocking in (unmodeled_edges[edge] for edge in unmodeled_group_edges)
                if blocking is not None
            }
            if blocking_tracks:
                witness["unmodeled_via_row_tracks"] = [
                    _unmodeled_track_witness(blocking)
                    for blocking in sorted(
                        blocking_tracks.values(),
                        key=lambda t: (t.layer, t.start, t.end, t.uuid or ""),
                    )
                ]
        if witness and blockers:
            witness["blocking_branches"] = _blocking_branches_witness(blockers)
        reason = (
            "declared endpoints sit on a net whose routed copper contains a "
            "loop/parallel return path reachable from them -- current split "
            "between branches cannot be determined from a single resolved path"
        )
        if branch_failure:
            reason += f"; the conservative branch check cannot be made: {branch_failure}"
        # Same-layer blocking branches name their own case (issue #9542):
        # parallel same-layer copper is supported only when the tracks
        # overlap into one conductor, so say what to draw instead.
        blocker_layers = [branch[0].layer for branch in blockers if branch]
        if len(blocker_layers) > len(set(blocker_layers)):
            reason += (
                "; parallel same-layer copper resolves only when the tracks "
                "overlap into one conductor -- use overlapping tracks, a "
                "zone, or a two-layer parallel group"
            )
        # The loop leaves the current split unknown only inside it: copper
        # every source-to-sink route crosses still carries the full declared
        # current (Issue #9725). An unmodeled via-group bypass, pour or arc
        # makes that centerline proof incomplete.
        loop_free: tuple[Segment, ...] = ()
        loop_free_spans: dict[int, tuple[Segment, ...]] = {}
        if not unmodeled_group_edges and not unmodeled_copper(pcb, spec.net_name):
            loop_free, loop_free_spans = proved_series_segments(physical_spans())
        return PathResolution(
            spec=spec,
            status=STATUS_AMBIGUOUS,
            reason=reason,
            source=source,
            sink=sink,
            witness=witness,
            loop_free_segments=loop_free,
            loop_free_spans=loop_free_spans,
            row_barrels=frozenset(pos for group in via_groups for pos in group.track_contacts),
        )

    # A parallel arm the BFS chain did not ride still owns its pad-internal
    # copper: each resolved arm's buried continuation to the pad terminal
    # stays evidence. Taking attachments from a single BFS predecessor chain
    # left a second arm's buried neck in or out by file order (#9647 review).
    if unproved_row:
        return PathResolution(
            spec=spec,
            status=STATUS_AMBIGUOUS,
            source=source,
            sink=sink,
            reason="physical via-to-bar contacts do not form a proved parallel layer change",
        )

    # Retain off-route arms for the terminal check before pruning path evidence.
    rail_ids = {id(seg) for group in parallel_groups for seg in group.segments}
    if parallel_groups and proved is None:
        parallel_groups = route_groups
    if parallel_groups:
        group_ids = {id(seg) for group in parallel_groups for seg in group.segments}
        arm_edges = {
            edge
            for hub_edges in adjacency.adjacency.values()
            for _, edge in hub_edges
            if edge.segment is not None and id(edge.segment) in group_ids
        }
        arm_hubs = {hub for edge in arm_edges for hub, _ in adjacency.attachments.get(edge, [])}
        entry_groups = []
        for hub in arm_hubs:
            entries = _hub_continuation_segments(adjacency, hub, arm_edges)
            path_segments.extend(entries)
            entry_groups.extend(_parallel_pad_entries(adjacency, hub, parallel_groups))
        parallel_groups.extend(entry_groups)

    on_path_groups = [
        group for group in via_groups if _path_changes_layer_through(path_segments, group)
    ]
    # Every member remains physical evidence checked at the full current.
    path_segments = list(
        {
            id(seg): seg
            for seg in [
                *path_segments,
                *(seg for array in arrays for seg in array.members),
                *(seg for group in on_path_groups for seg in group.members),
                *(seg for group in parallel_groups for seg in group.segments),
            ]
        }.values()
    )

    # An otherwise-clean resolution can still be undermined by copper this
    # bounded centerline model never puts in the graph at all: a routed arc
    # or a non-keepout same-net pour can form a parallel return path around
    # the declared branch. This deliberately runs last -- every other
    # unresolved/ambiguous reason above (broken endpoints, no routed copper,
    # unsupported shapes, unproved via fanout, a modeled cycle) still takes
    # precedence, and the degenerate self-path short-circuit above never
    # reaches here at all.
    unmodeled = unmodeled_copper(pcb, spec.net_name)
    if unmodeled:
        kinds = "/".join(sorted({item.kind for item in unmodeled}))
        return PathResolution(
            spec=spec,
            status=STATUS_AMBIGUOUS,
            reason=(
                f"net {spec.net_name!r} carries {len(unmodeled)} unmodeled same-net "
                f"{kinds} object(s) (a routed arc or a copper pour) this bounded "
                "centerline model cannot verify does not form a parallel return path "
                "around the declared branch"
            ),
            source=source,
            sink=sink,
        )

    # Include proved rails pruned from the terminal path: their shared pad
    # hub masks off-land feed contacts from the ordinary missing-bond check below.
    if rail_ids and route_steps:
        for endpoint, hub, edge in (
            (spec.source, start, route_steps[0][2]),
            (spec.sink, goal, route_steps[-1][2]),
        ):
            feed = edge.segment
            if feed is None or id(feed) in rail_ids:
                continue
            witness = _terminal_rail_contact(
                pcb, adjacency, endpoint, hub, feed, rail_ids, physical_contacts()
            )
            if witness:
                from kicad_tools.analysis.trace_length import load_side_series_tracks

                load_pin, terminal_pin = (
                    (sink_pin, source_pin) if endpoint == spec.source else (source_pin, sink_pin)
                )
                return PathResolution(
                    spec=spec,
                    status=STATUS_AMBIGUOUS,
                    source=source,
                    sink=sink,
                    reason=(
                        f"the modeled {endpoint.label()} land does not cover the feed's "
                        "contact with a parallel rail. The current split is indeterminate"
                    ),
                    witness=witness,
                    load_side_segments=load_side_series_tracks(
                        pcb,
                        physical_contacts(),
                        spec.net_name,
                        load_pin,
                        terminal_pin,
                        rail_ids | {id(feed)},
                    ),
                )

    # A branch can join the routed path at one modeled station and touch it
    # again through track width. Check physical bonds for off-path tracks
    # even when the centerline graph has no cycle.
    measured_groups, buried_ids = _without_buried_arms(parallel_groups)
    pad_internal = {id(s) for segments in adjacency.internal.values() for s in segments}
    missing_bonds = set()
    if on_path_groups or off_path_loops or adjacency.overlap_edges or buried_ids:
        missing_bonds = _unmodeled_bonds(pcb, adjacency, physical_contacts(), parallel_groups)
    elif len(path_segments) < len(net_segments):
        on_path_tracks = {id(segment) for segment in path_segments}
        off_path = {id(segment) for segment in net_segments} - on_path_tracks - pad_internal
        if off_path:
            missing_bonds = _unmodeled_bonds(
                pcb, adjacency, physical_contacts(), parallel_groups, off_path_tracks=off_path
            )
    if missing_bonds:
        evidence = physical_spans(missing_bonds)
        if evidence.witness:
            loop_free, loop_free_spans = proved_series_segments(evidence)
            return PathResolution(
                spec=spec,
                status=STATUS_AMBIGUOUS,
                reason="physical copper outside the modeled path forms a parallel return around a declared track span",
                source=source,
                sink=sink,
                witness=evidence.witness,
                loop_free_segments=loop_free,
                loop_free_spans=loop_free_spans,
                row_barrels=frozenset(pos for group in via_groups for pos in group.track_contacts),
            )

    group_tracks = {id(s) for group in parallel_groups for s in group.segments} - buried_ids
    path_segments = [s for s in path_segments if id(s) not in buried_ids]
    if proved is not None:
        # A proved branch check judges the copper its proof traverses -- each
        # rail arm and the spur -- and nothing else of the trunk (#10799).
        traversed = {id(span.segment): span.segment for span in proved.proof.spans()}
        trunk_ids = ordinary_group_ids | rail_ids
        path_segments = [s for s in path_segments if id(s) not in trunk_ids]
        have = {id(s) for s in path_segments}
        path_segments.extend(
            seg for key, seg in traversed.items() if key not in buried_ids and key not in have
        )
    on_path = {id(segment) for segment in path_segments}
    for array in (*arrays, *on_path_groups):
        group_tracks.update(id(s) for s in array.members)
        for contacts in array.track_contacts.values():
            group_tracks.update(contacts)
    fully_covered, partial_spans = _route_overlaps(adjacency, route_edges, group_tracks)
    whole_carriers = on_path - partial_spans.keys()
    # At a pad, the continuation proof assigns internal copper to its own
    # branch. A sense tap leaving the pad still needs its own declaration.
    for carrier, tracks in adjacency.contained_tracks.items():
        if carrier in whole_carriers:
            buried_ids.update(tracks - on_path - fully_covered - pad_internal)
    # An authored cut may divide the containing lane between two or more
    # tracks. The stroke is buried when the on-path members of a covering
    # run alone account for all its copper -- an off-route neighbour whose
    # round cap merely touches the stroke must not keep a wholly covered
    # stroke reported (#10085).
    accounted = on_path | fully_covered | pad_internal | buried_ids
    if len(accounted) < len(net_segments):
        for index, alternatives in physical_contacts().split_track_carriers.items():
            track = id(pcb.segments[index])
            if track not in accounted and any(
                physical_contacts().carriers_cover(
                    index, {i for i in run if id(pcb.segments[i]) in whole_carriers}
                )
                for run in alternatives
            ):
                buried_ids.add(track)
    buried = tuple(s for s in net_segments if id(s) in buried_ids)
    if on_path_groups:
        # A narrow stroke can also be covered by the round cap of a proved
        # row's carrier, beyond its last centreline station.
        fully_covered.update(
            id(pcb.segments[index])
            for index, carriers in physical_contacts().covered_collinear_tracks.items()
            if any(id(pcb.segments[i]) in whole_carriers for i in carriers)
        )
    overlaid = tuple(
        s
        for s in net_segments
        if id(s) in fully_covered and (id(s) not in on_path or id(s) in partial_spans)
    )
    path_joints = tuple(
        joint for joint in cap_joints if id(joint.first) in on_path and id(joint.second) in on_path
    )
    path_segments = [piece for s in path_segments for piece in partial_spans.get(id(s), (s,))]
    if proved is None:
        traversal, barrel_hops, pad_changes, pad_reason = _route_traversal(
            route_steps, adjacency, parallel_groups
        )
    else:
        traversal, barrel_hops, _, _ = _route_traversal(route_steps)
        pad_changes = []
        pad_reasons: list[str] = []
        seen_pad_changes: dict[tuple[str | None, str, str], LayerChange] = {}
        for arm_route in proved.routes:
            _, _, arm_pads, arm_reason = _route_traversal(arm_route, adjacency)
            if arm_reason:
                pad_reasons.append(arm_reason)
                continue
            for change in arm_pads:
                key = (change.plated_pad, change.from_layer, change.to_layer)
                if key not in seen_pad_changes:
                    seen_pad_changes[key] = change
        pad_reason = min(pad_reasons) if pad_reasons else ""
        if not pad_reason and seen_pad_changes:
            pad_changes = sorted(
                seen_pad_changes.values(),
                key=lambda c: (c.plated_pad or "", c.from_layer, c.to_layer),
            )
            for change in pad_changes:
                barrel_hops.append((change.position, change.from_layer, change.to_layer))
    if pad_reason:
        from kicad_tools.analysis.trace_length import physical_series_vias

        series = []
        for index, from_layer, to_layer in physical_series_vias(
            pcb, physical_contacts(), spec.net_name, source_pin, sink_pin
        ):
            via = pcb.vias[index]
            series.append(
                LayerChange(
                    via.position, from_layer, to_layer, ((via.position, via.drill, via.size),)
                )
            )
        return PathResolution(
            spec=spec,
            status=STATUS_AMBIGUOUS,
            source=source,
            sink=sink,
            reason=pad_reason,
            layer_changes=tuple(series),
            layer_change_directions=(1,) * len(series),
        )
    layer_changes = _layer_changes(
        pcb, spec.net_name, path_segments, [*arrays, *on_path_groups], design_rules
    )
    if pad_changes:
        stations = {_node_key(pos): i for i, (pos, _, _) in enumerate(barrel_hops)}
        layer_changes = tuple(
            sorted(
                (*layer_changes, *pad_changes),
                key=lambda change: min(
                    (stations.get(_node_key(v[0]), len(stations)) for v in change.vias),
                    default=len(stations),
                ),
            )
        )
    return PathResolution(
        spec=spec,
        status=STATUS_RESOLVED,
        source=source,
        sink=sink,
        segments=tuple(path_segments),
        length_mm=sum(_seg_length(s) for s in path_segments)
        + sum(_seg_length(joint.span) for joint in path_joints),
        cap_joints=path_joints,
        overlaid_segments=overlaid,
        off_path_loops=off_path_loops,
        buried_segments=buried,
        loop_free_spans=partial_spans,
        layer_changes=layer_changes,
        sense_taps=tuple({id(seg): seg for seg in sense_taps}.values()),
        parallel_groups=tuple(measured_groups) if proved is None else (),
        traversal=traversal,
        layer_change_directions=_layer_change_directions(layer_changes, barrel_hops),
        branch_proof=proved.proof if proved is not None else None,
    )


@dataclass
class CurrentPathAudit:
    """Independent post-write audit of a set of declared current paths.

    Attributes:
        resolutions: One :class:`PathResolution` per input spec, in input
            order.
        uncovered: ``{net_name: [Segment, ...]}`` -- for every net that has
            at least one declared path, any routed segment on that net not
            covered by any *resolved* path. Empty for a net whose declared
            paths fully account for its routed copper. A net with zero
            declared paths is not reported here at all (it is entirely out
            of this audit's declared scope, not "clean").
        unmodeled: ``{net_name: [UnmodeledCopper, ...]}`` -- for every net
            that has at least one declared path, the same-net routed arcs
            and non-keepout zones/pours :func:`resolve_current_path` cannot
            fold into its graph (see :func:`unmodeled_copper`). Any entry
            here means every declared path on that net was checked for
            ``"ambiguous"``, since such copper can form a parallel return
            around a declared branch. Reported unconditionally -- even for
            a net whose declared paths all resolved cleanly before this
            copper is accounted for -- rather than only implied by status.
    """

    resolutions: list[PathResolution] = field(default_factory=list)
    uncovered: dict[str, list[Segment]] = field(default_factory=dict)
    unmodeled: dict[str, list[UnmodeledCopper]] = field(default_factory=dict)

    @property
    def all_resolved(self) -> bool:
        return all(r.ok for r in self.resolutions)

    @property
    def unresolved(self) -> list[PathResolution]:
        return [r for r in self.resolutions if r.status == STATUS_UNRESOLVED]

    @property
    def ambiguous(self) -> list[PathResolution]:
        return [r for r in self.resolutions if r.status == STATUS_AMBIGUOUS]

    @property
    def fully_covered(self) -> bool:
        """True iff every net with a declared path has zero uncovered copper."""
        return not any(self.uncovered.values())


def audit_current_paths(
    pcb: PCB, specs: Sequence[CurrentPathSpec], *, design_rules: DesignRules | None = None
) -> CurrentPathAudit:
    """Resolve every declared path and report unmodeled/uncovered copper.

    This is the "independent final-copper audit" the issue requires:
    given only the routed board and the declared intent, it re-derives
    which physical copper belongs to which declared branch (or to none),
    without relying on any state carried from route time. Comparing this
    against a route-time resolution of the same specs (also just a call to
    :func:`resolve_current_path`/this function) is how a caller verifies
    route-time intent and final-copper audit agree.

    Args:
        pcb: A loaded :class:`~kicad_tools.schema.pcb.PCB`.
        specs: Declared current-path intents to audit.
        design_rules: Optional design rules threaded through to
            :func:`resolve_current_path` (#8992), where they set the packed
            tie-row grouping bound.

    Returns:
        A :class:`CurrentPathAudit`.
    """
    resolutions = [resolve_current_path(pcb, spec, design_rules=design_rules) for spec in specs]

    covered_ids: dict[str, set[int]] = {}
    for resolution in resolutions:
        if not resolution.ok:
            continue
        bucket = covered_ids.setdefault(resolution.spec.net_name, set())
        bucket.update(id(seg) for seg in resolution.covered_segments)
        bucket.update(id(seg) for seg in resolution.buried_segments)

    uncovered: dict[str, list[Segment]] = {}
    unmodeled: dict[str, list[UnmodeledCopper]] = {}
    nets_with_specs = {spec.net_name for spec in specs}
    for net_name in nets_with_specs:
        net_segments = _net_segments(pcb, net_name)
        covered = covered_ids.get(net_name, set())
        missing = [seg for seg in net_segments if id(seg) not in covered]
        if missing:
            uncovered[net_name] = missing

        found = unmodeled_copper(pcb, net_name)
        if found:
            unmodeled[net_name] = found

    return CurrentPathAudit(resolutions=resolutions, uncovered=uncovered, unmodeled=unmodeled)


@dataclass(frozen=True)
class MeasurementFinding:
    """One verdict of :func:`analyze_measurements` on a declared measurement.

    Attributes:
        measurement: The :class:`MeasurementSpec`'s name.
        kind: One of :data:`SHARED_SHUNT_AMBIGUITY`,
            :data:`MISSING_OPERATING_STATE_EVIDENCE`,
            :data:`MEASUREMENT_UNEVALUABLE`, :data:`TOTAL_CURRENT` or
            :data:`EXCLUSIVE_STATE_DECLARED`.
        severity: ``error`` for the three problem kinds, ``info`` for a
            passing record, ``warning`` for a ``total`` nothing reaches.
        message: Human-readable explanation.
        contributors: Names of the declared paths reaching the force pad, in
            declaration order; what a ``total`` lists as expected.
        items: Stable references for the finding's key: the measurement, the
            shunt pad and each path the finding names.
        shunt_label: The declared shunt pad's ``RefDes.pad``.
        location: The resolved shunt pad's board-relative position, or
            ``None`` when the pad did not resolve.
    """

    measurement: str
    kind: str
    severity: str
    message: str
    contributors: tuple[str, ...]
    items: tuple[str, ...]
    shunt_label: str
    location: tuple[float, float] | None


def _reaches(spec: CurrentPathSpec, endpoint: PathEndpoint) -> bool:
    return spec.source == endpoint or spec.sink == endpoint


def _describe(spec: CurrentPathSpec) -> str:
    return f"{spec.name} ({spec.source.label()} -> {spec.sink.label()})"


def _analyze_measurement(
    pcb: PCB,
    measurement: MeasurementSpec,
    specs: Sequence[CurrentPathSpec],
) -> list[MeasurementFinding]:
    label = measurement.shunt.label()

    def finding(
        kind: str,
        severity: str,
        message: str,
        contributors: Sequence[CurrentPathSpec],
        *named: str,
        location: tuple[float, float] | None,
    ) -> MeasurementFinding:
        return MeasurementFinding(
            measurement=measurement.name,
            kind=kind,
            severity=severity,
            message=message,
            contributors=tuple(spec.name for spec in contributors),
            items=(measurement.name, label, *named),
            shunt_label=label,
            location=location,
        )

    def unevaluable(
        reason: str, location: tuple[float, float] | None = None
    ) -> list[MeasurementFinding]:
        return [
            finding(
                MEASUREMENT_UNEVALUABLE,
                "error",
                f"Shunt measurement {measurement.name!r} cannot be evaluated: {reason}.",
                (),
                location=location,
            )
        ]

    shunt, reason = _resolve_endpoint(pcb, measurement.shunt, None)
    if shunt is None:
        return unevaluable(f"shunt pad {label}: {reason}")
    for pad in measurement.sense_pads:
        sense, sense_reason = _resolve_endpoint(pcb, PathEndpoint(measurement.sense_ref, pad), None)
        if sense is None:
            return unevaluable(
                f"sense pad {measurement.sense_ref}.{pad}: {sense_reason}", shunt.position
            )
    location = shunt.position
    contributors = [
        spec
        for spec in specs
        if spec.net_name == shunt.net_name and _reaches(spec, measurement.shunt)
    ]

    if measurement.quantity == MEASUREMENT_TOTAL:
        sense_label = (
            f"{measurement.sense_ref}.{measurement.sense_pads[0]}/{measurement.sense_pads[1]}"
        )
        if not contributors:
            return [
                finding(
                    TOTAL_CURRENT,
                    "warning",
                    f"Shunt pad {label} is declared by measurement {measurement.name!r} to "
                    f"measure total current through it (sense {sense_label}), but no declared path "
                    f"reaches the force pad.",
                    (),
                    location=location,
                )
            ]
        count = len(contributors)
        return [
            finding(
                TOTAL_CURRENT,
                "info",
                f"Shunt pad {label} is declared by measurement {measurement.name!r} to measure "
                f"total current through it (sense {sense_label}); {count} declared "
                f"path{'s' if count != 1 else ''} reach the force pad and all are expected as "
                f"contributors: {', '.join(_describe(spec) for spec in contributors)}.",
                contributors,
                *(spec.name for spec in contributors),
                location=location,
            )
        ]

    branch = measurement.branch
    if branch is None:
        return unevaluable("a 'branch' measurement names no branch", location)
    matches = [spec for spec in specs if spec.name == branch]
    if not matches:
        return unevaluable(f"unknown path {branch!r}", location)
    if len(matches) > 1:
        return unevaluable(
            f"path name {branch!r} is ambiguous ({len(matches)} declarations share it)", location
        )
    (measured,) = matches
    if not any(spec is measured for spec in contributors):
        return unevaluable(
            f"path {branch!r} does not reach shunt pad {label} "
            f"({measured.source.label()} -> {measured.sink.label()})",
            location,
        )
    others = [spec for spec in contributors if spec is not measured]

    findings: list[MeasurementFinding] = []
    claimed: list[tuple[CurrentPathSpec, str]] = []
    claimed_ids: set[int] = set()
    for entry in measurement.exclusive_with:
        named = [spec for spec in specs if spec.name == entry.path]
        if not named:
            findings.append(
                finding(
                    MISSING_OPERATING_STATE_EVIDENCE,
                    "error",
                    f"Measurement {measurement.name!r} declares an exclusive operating state "
                    f"with path {entry.path!r}, which is not a declared path.",
                    (),
                    entry.path,
                    location=location,
                )
            )
            continue
        if len(named) > 1:
            findings.append(
                finding(
                    MISSING_OPERATING_STATE_EVIDENCE,
                    "error",
                    f"Measurement {measurement.name!r} declares an exclusive operating state "
                    f"with path {entry.path!r}, which {len(named)} declarations share; which "
                    f"one is meant is not established.",
                    (),
                    entry.path,
                    location=location,
                )
            )
            continue
        (named_spec,) = named
        if not any(spec is named_spec for spec in others):
            findings.append(
                finding(
                    MISSING_OPERATING_STATE_EVIDENCE,
                    "error",
                    f"Measurement {measurement.name!r} declares path {entry.path!r} mutually "
                    f"exclusive with branch {branch!r}, but that path does not reach shunt pad "
                    f"{label} ({named_spec.source.label()} -> {named_spec.sink.label()}).",
                    (),
                    entry.path,
                    location=location,
                )
            )
            continue
        claimed.append((named_spec, entry.justification))
        claimed_ids.add(id(named_spec))
        if not entry.justification.strip():
            findings.append(
                finding(
                    MISSING_OPERATING_STATE_EVIDENCE,
                    "error",
                    f"Measurement {measurement.name!r} declares path {entry.path!r} mutually "
                    f"exclusive with branch {branch!r} at shunt pad {label} without a "
                    f"justification: the branch reading rests on an unevidenced operating state.",
                    (),
                    entry.path,
                    location=location,
                )
            )

    unaccounted = [spec for spec in others if id(spec) not in claimed_ids]
    if unaccounted:
        count = len(unaccounted)
        findings.append(
            finding(
                SHARED_SHUNT_AMBIGUITY,
                "error",
                f"Shunt pad {label} is declared by measurement {measurement.name!r} to measure "
                f"branch {branch!r} alone, but {count} other declared "
                f"path{'s' if count != 1 else ''} reach{'es' if count == 1 else ''} the same "
                f"force pad with no mutually exclusive operating state declared for "
                f"{'it' if count == 1 else 'them'}: "
                f"{', '.join(_describe(spec) for spec in unaccounted)}. The shunt reads every "
                f"branch through it, not the named branch alone.",
                contributors,
                *(spec.name for spec in unaccounted),
                location=location,
            )
        )
    elif claimed and not findings:
        count = len(claimed)
        justifications = ", ".join(f"{spec.name} ({reason!r})" for spec, reason in claimed)
        findings.append(
            finding(
                EXCLUSIVE_STATE_DECLARED,
                "info",
                f"Shunt pad {label} is declared by measurement {measurement.name!r} to measure "
                f"branch {branch!r} alone; {count} other declared "
                f"path{'s' if count != 1 else ''} reach{'es' if count == 1 else ''} it and "
                f"{'is' if count == 1 else 'are'} declared mutually exclusive with a "
                f"justification: {justifications}.",
                contributors,
                *(spec.name for spec, _ in claimed),
                location=location,
            )
        )
    return findings


def analyze_measurements(
    pcb: PCB, measurements: Sequence[MeasurementSpec], specs: Sequence[CurrentPathSpec]
) -> list[MeasurementFinding]:
    """Judge every declared shunt measurement against the declared paths.

    A measurement is judged on which declared paths *name* the shunt's force
    pad as an endpoint on its net. Copper resolution belongs to each
    branch's own ``path_ampacity`` verdict, and a sibling
    the author declared onto the pad must be accounted for whatever its
    copper did. The shunt pad and both sense pads are resolved for
    existence; a pad that does not resolve makes the measurement
    :data:`MEASUREMENT_UNEVALUABLE` rather than skipped.

    Args:
        pcb: A loaded :class:`~kicad_tools.schema.pcb.PCB`.
        measurements: Declared measurements, judged in order.
        specs: Every declared path, whether or not it resolved.

    Returns:
        One or more :class:`MeasurementFinding` per measurement. Empty when
        nothing is declared, or for a ``branch`` measurement no other
        declared path reaches (there is nothing to report).
    """
    findings: list[MeasurementFinding] = []
    for measurement in measurements:
        findings.extend(_analyze_measurement(pcb, measurement, specs))
    return findings


def reinforcement_eligible_segment_ids(pcb: PCB, specs: Sequence[CurrentPathSpec]) -> set[int]:
    """Segment ids that MAY receive a buttress-wire anchor.

    Deliberately an **allow-list**, not a block-list: a segment is eligible
    only when it is covered by a *resolved*, reinforcement-**eligible**
    path. Everything else -- copper covered by a resolved but
    reinforcement-**ineligible** path (a Kelvin sense tap, a feedback
    branch), copper covered by an *unresolved* or *ambiguous* path
    (regardless of its declared eligibility), and copper not covered by
    any declared path at all -- is excluded. The one addition (Issue #9725):
    an eligible path that is ``ambiguous`` only because of a loop lends its
    :attr:`PathResolution.loop_free_segments` -- copper every route between
    its endpoints crosses, so it carries the full declared current whatever
    the loop does -- and nothing else of its copper.

    The allow-list direction is what makes this fail closed for the "pad
    moved/replaced" case: if a *trunk*'s own endpoint mapping breaks, its
    copper silently drops OUT of the eligible set (reinforcement stops
    rather than continuing against a declaration nobody can any longer
    verify); if a *sense* spec's mapping breaks, its copper was never
    eligible in the first place, so there is no path by which a broken
    ineligible declaration could accidentally re-enable reinforcement of
    copper it exists to protect.

    Args:
        pcb: A loaded :class:`~kicad_tools.schema.pcb.PCB`.
        specs: Declared current-path intents (already filtered to a single
            net by the caller, typically).

    Returns:
        The set of ``id(segment)`` values eligible over their whole length.
        A track with only a proved inter-row interval has no entry here.
        Placement uses :attr:`PathResolution.loop_free_spans` for that case.
    """
    eligible: set[int] = set()
    partition = reinforcement_path_resolutions(pcb, specs)
    for resolution in partition.eligible:
        eligible.update(id(seg) for seg in resolution.covered_segments)
    # A loop-ambiguous eligible path still lends its loop-free segments
    # between the endpoints (Issue #9725); never the looped copper.
    for resolution in partition.partial:
        eligible.update(id(seg) for seg in resolution.loop_free_segments)
    return eligible


@dataclass(frozen=True)
class ReinforcementPathResolutions:
    """Per-spec resolutions partitioned for buttress-wire reinforcement.

    Sibling of :func:`reinforcement_eligible_segment_ids` that keeps the
    per-path grouping the flat id set loses (Issue #8742): the end-anchor
    mode of ``kct pcb reinforce`` derives one wire leg per layer of each
    eligible path, and must *report* every declaration it could not use.

    Attributes:
        eligible: Resolved, ``reinforcement_eligible`` paths, in spec order.
            Their ``segments`` are the only copper that may be anchored.
        ineligible: Resolved paths declared ``reinforcement_eligible=False``
            (sense / Kelvin / feedback branches). Never anchored.
        unresolved: Paths whose status is not ``"resolved"`` (``unresolved``
            or ``ambiguous``), whatever their declared eligibility.
    """

    eligible: tuple[PathResolution, ...] = ()
    ineligible: tuple[PathResolution, ...] = ()
    unresolved: tuple[PathResolution, ...] = ()
    #: Declared-eligible paths in ``unresolved`` that are ``ambiguous`` only
    #: through a loop and still have loop-free segments between their
    #: endpoints (Issue #9725). They stay in ``unresolved`` -- the looped part
    #: is unhandled and reported -- but their
    #: :attr:`PathResolution.loop_free_segments` may be anchored.
    partial: tuple[PathResolution, ...] = ()


def reinforcement_path_resolutions(
    pcb: PCB, specs: Sequence[CurrentPathSpec]
) -> ReinforcementPathResolutions:
    """Resolve each spec once and partition it for reinforcement (#8742).

    Same allow-list semantics as :func:`reinforcement_eligible_segment_ids`
    (which is defined in terms of this function), with the grouping kept.
    """
    eligible: list[PathResolution] = []
    ineligible: list[PathResolution] = []
    unresolved: list[PathResolution] = []
    partial: list[PathResolution] = []
    for spec in specs:
        resolution = resolve_current_path(pcb, spec)
        if not resolution.ok:
            unresolved.append(resolution)
            if spec.reinforcement_eligible and (
                resolution.loop_free_segments or resolution.loop_free_spans
            ):
                partial.append(resolution)
        elif spec.reinforcement_eligible:
            eligible.append(resolution)
        else:
            ineligible.append(resolution)
    return ReinforcementPathResolutions(
        eligible=tuple(eligible),
        ineligible=tuple(ineligible),
        unresolved=tuple(unresolved),
        partial=tuple(partial),
    )
