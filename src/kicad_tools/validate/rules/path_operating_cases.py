"""Operating-case current accumulation for ``path_ampacity`` (Issue #10361).

Declared current paths are checked independently by
:class:`~kicad_tools.validate.rules.path_ampacity.PathAmpacityRule`. When
several of them run **at the same time** they share copper, and that copper
carries the *signed sum* of their currents. An
:class:`~kicad_tools.router.current_paths.OperatingCase` names the paths that
are active together and their signed contributions; this module turns the
resolver's traversal evidence into the combined current on each piece of
shared copper.

Nothing here decides a verdict. It produces :class:`ElementResult` records --
the combined current (or the range it can fall in), which paths contribute,
and what is *not* determined -- and the rule turns them into findings.

Three rules keep the sums honest:

* **Direction comes from the traversal**, not from how the board stores a
  track: a span's sign is relative to the track's own start->end, so two
  paths crossing the same track in opposite directions cancel there however
  the endpoints are written.
* **Unknown direction is a range, not a guess.** Copper a path covers but
  whose traversal direction the resolver did not record (parallel groups,
  pad-internal stubs, cap joints, via arrays) contributes with either sign;
  the result is the interval of totals that remain possible.
* **Pulses combine only on declared timing.** Two pulsed members of one case
  have no determinable combined RMS or peak unless the case states how their
  pulses overlap.
"""

from __future__ import annotations

import itertools
import math
from collections import defaultdict
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from kicad_tools.core.types import CopperLayer

_LAYER_AT_DEPTH: dict[float, str] = {layer.stack_order: layer.kicad_name for layer in CopperLayer}

# NOTE: ``kicad_tools.router.current_paths`` is imported lazily (inside
# :func:`combine_waves`), never at module scope: ``kicad_tools.router`` imports
# from ``kicad_tools.validate`` at import time, so a module-level import here
# would be circular -- the same constraint documented in ``path_ampacity``.
if TYPE_CHECKING:
    from collections.abc import Sequence

    from kicad_tools.router.current_paths import (
        CurrentPathSpec,
        PathResolution,
        TraversedSpan,
    )

#: Elementary intervals shorter than this (mm) are numerical noise.
_MIN_INTERVAL_MM = 1e-6
#: Unknown-direction members enumerated exhaustively (2**n sign choices).
_MAX_ENUMERATED_UNKNOWN = 10
_EPS = 1e-9


@dataclass(frozen=True)
class Wave:
    """One member's current on a piece of copper, signed along the copper.

    ``base`` is the steady (between-pulse) current; ``peak`` the pulse
    current, or ``None`` for a member that does not pulse.
    """

    path: str
    base: float
    peak: float | None = None
    duty: float | None = None

    def flipped(self) -> Wave:
        return Wave(
            self.path,
            -self.base,
            None if self.peak is None else -self.peak,
            self.duty,
        )


@dataclass(frozen=True)
class CombinedCurrent:
    """The thermal current of a set of simultaneous members on one copper.

    Attributes:
        current_a: Current the width / capacity check runs at. When RMS is
            undetermined this is the steady (DC) sum only -- never a guess at
            the pulses. When ``basis == "rms-bound"`` this is the upper
            endpoint of the phase-independent RMS interval.
        basis: ``"continuous"``, ``"rms"``, ``"rms-bound"`` or
            ``"peak-as-continuous"``.
        undetermined: Quantities the supplied data do not determine
            (``"RMS"``, ``"peak"``); empty when everything is determined.
        missing: What the author would have to state to determine them.
        lower_current_a: Lower endpoint of a phase-independent RMS interval
            when ``basis == "rms-bound"``, else ``None``.
    """

    current_a: float
    basis: str
    undetermined: tuple[str, ...] = ()
    missing: str = ""
    lower_current_a: float | None = None

    @property
    def low_a(self) -> float:
        """Lower current endpoint (``lower_current_a`` if bounded, else ``current_a``)."""
        return self.current_a if self.lower_current_a is None else self.lower_current_a


def combine_waves(waves: Sequence[Wave], overlap: str | None) -> CombinedCurrent:
    """Combine signed member waveforms on one piece of copper.

    Members that do not pulse are constant, so only the relative timing of
    *pulsed* members matters; a pulse riding a constant offset is fully
    determined.
    """
    from kicad_tools.router.current_paths import (
        PULSE_OVERLAP_BOUNDED,
        PULSE_OVERLAP_COINCIDENT,
        PULSE_OVERLAP_DISJOINT,
    )

    base_sum = sum(w.base for w in waves)
    pulsed = [w for w in waves if w.peak is not None]
    if not pulsed:
        return CombinedCurrent(abs(base_sum), "continuous")

    def level(index: int | None) -> float:
        # Total with only pulsed member ``index`` at its peak (or none).
        if index is None:
            return base_sum
        w = pulsed[index]
        assert w.peak is not None
        return base_sum - w.base + w.peak

    if len(pulsed) == 1:
        w = pulsed[0]
        if w.duty is None:
            return CombinedCurrent(max(abs(base_sum), abs(level(0))), "peak-as-continuous")
        rms = math.sqrt(w.duty * level(0) ** 2 + (1 - w.duty) * base_sum**2)
        return CombinedCurrent(rms, "rms")

    names = ", ".join(sorted({w.path for w in pulsed}))
    if overlap is None:
        return CombinedCurrent(
            abs(base_sum),
            "continuous",
            ("RMS", "peak"),
            f"the relative phase/overlap of the pulses of {names} ('pulse_overlap': "
            f"{PULSE_OVERLAP_COINCIDENT!r}, {PULSE_OVERLAP_DISJOINT!r} or "
            f"{PULSE_OVERLAP_BOUNDED!r})",
        )

    duties = [w.duty for w in pulsed]
    if overlap == PULSE_OVERLAP_COINCIDENT:
        # All pulses overlap, so the peaks add -- peak is determined. RMS
        # additionally needs one common pulse fraction.
        if all(d is not None for d in duties) and len({round(d, 9) for d in duties if d}) == 1:
            duty = duties[0]
            assert duty is not None
            peak_total = base_sum + sum(w.peak - w.base for w in pulsed if w.peak is not None)
            rms = math.sqrt(duty * peak_total**2 + (1 - duty) * base_sum**2)
            return CombinedCurrent(rms, "rms")
        return CombinedCurrent(
            abs(base_sum),
            "continuous",
            ("RMS",),
            f"a common 'duty_cycle' on every coincident pulsed path ({names})",
        )

    if overlap == PULSE_OVERLAP_DISJOINT:
        # Disjoint: at most one pulse is up at a time.
        if all(d is not None for d in duties) and sum(d for d in duties if d) <= 1 + _EPS:
            total = sum(d for d in duties if d)
            mean_square = max(0.0, 1 - total) * base_sum**2 + sum(
                (w.duty or 0.0) * level(i) ** 2 for i, w in enumerate(pulsed)
            )
            return CombinedCurrent(math.sqrt(mean_square), "rms")
        return CombinedCurrent(
            abs(base_sum),
            "continuous",
            ("RMS",),
            f"'duty_cycle' on every disjoint pulsed path ({names}), summing to at most 1",
        )

    if overlap == PULSE_OVERLAP_BOUNDED:
        if len(pulsed) != 2:
            return CombinedCurrent(
                abs(base_sum),
                "continuous",
                ("RMS",),
                f"an explicit overlap ('pulse_overlap': {PULSE_OVERLAP_COINCIDENT!r} or "
                f"{PULSE_OVERLAP_DISJOINT!r}); {PULSE_OVERLAP_BOUNDED!r} only bounds "
                f"two pulsed paths, got {len(pulsed)} ({names})",
            )
        w1, w2 = pulsed
        if w1.duty is None or w2.duty is None:
            missing_duty = ", ".join(sorted({w.path for w in pulsed if w.duty is None}))
            return CombinedCurrent(
                abs(base_sum),
                "continuous",
                ("RMS",),
                f"'duty_cycle' for {missing_duty} (bounded two-pulse RMS requires "
                f"both pulsed paths to declare 'duty_cycle': {names})",
            )
        assert w1.peak is not None and w2.peak is not None
        d1, d2 = w1.duty, w2.duty
        a = w1.peak - w1.base
        b = w2.peak - w2.base
        f_lo = max(0.0, d1 + d2 - 1.0)
        f_hi = min(d1, d2)
        rms_values = []
        for f in (f_lo, f_hi):
            mean_square = (
                max(0.0, 1.0 - d1 - d2 + f) * base_sum**2
                + max(0.0, d1 - f) * (base_sum + a) ** 2
                + max(0.0, d2 - f) * (base_sum + b) ** 2
                + max(0.0, f) * (base_sum + a + b) ** 2
            )
            rms_values.append(math.sqrt(max(0.0, mean_square)))
        rms_lo, rms_hi = sorted(rms_values)
        return CombinedCurrent(rms_hi, "rms-bound", lower_current_a=rms_lo)

    return CombinedCurrent(
        abs(base_sum),
        "continuous",
        ("RMS", "peak"),
        f"a supported 'pulse_overlap' ({PULSE_OVERLAP_COINCIDENT!r}, "
        f"{PULSE_OVERLAP_DISJOINT!r} or {PULSE_OVERLAP_BOUNDED!r}), got {overlap!r}",
    )


@dataclass(frozen=True)
class Cover:
    """One resolved path's coverage of one piece of copper.

    Attributes:
        kind: ``"track"``, ``"joint"``, ``"group"`` or ``"transfer"``.
        key: Identity of the physical element, shared by every path that
            covers it.
        lo, hi: Distance along a track (mm), stack-order indices for a via
            transfer, or ``0..0`` for other elements.
        sign: Traversal direction relative to the element's own orientation:
            ``+1`` / ``-1``, or ``0`` when the resolver did not establish it.
        ref: The segment / joint / group / layer change, for reporting.
        spec: The declared path covering it.
    """

    kind: str
    key: tuple
    lo: float
    hi: float
    sign: int
    ref: object
    spec: CurrentPathSpec
    #: The path may or may not carry its current here (one rail arm among
    #: several, or a proved tap through a doubled group): no direction is
    #: established, so opposing members must not be credited with cancelling.
    optional: bool = False


def build_covers(resolution: PathResolution, authored_ids: frozenset[int]) -> list[Cover]:
    """Everything a resolved path covers, with traversal direction where known.

    Directed spans come from the resolver's route traversal. Copper the path
    covers without a recorded direction (the arms of a doubled group, pad
    stubs, via-array members, cap joints) is listed with ``sign == 0``.
    Pieces that are clones of an authored track (partial intervals of an
    overlap) are covered by the traversal itself and are not repeated.
    """
    if not resolution.ok:
        return []
    spec = resolution.spec
    covers: list[Cover] = []
    group_ids = {id(seg) for group in resolution.parallel_groups for seg in group.segments}

    directed_ids: set[int] = set()
    proof = resolution.branch_proof
    if proof is not None:
        # A proved conservative tap (Issue #10799) divides no current among
        # its arms: each arm and the spur carry the whole case current, so
        # every traversed interval is covered at that arm's own route
        # direction. The one BFS route's directed spans are not the arms'
        # split, so none is used.
        #
        # Only the spur is certain to carry the current. A rail arm is one
        # of several alternatives, so the current on it is anywhere between
        # none and the whole load, in either direction relative to another
        # member: such a cover is ``optional`` and opposing members are
        # never credited with cancelling there.
        def _span_key(sp: TraversedSpan) -> tuple[int, float, float]:
            return (id(sp.segment), round(sp.lo, 6), round(sp.hi, 6))

        spur_keys = {_span_key(sp) for sp in proof.spur_spans}
        for span in proof.spans():
            directed_ids.add(id(span.segment))
            covers.append(
                Cover(
                    "track",
                    ("track", id(span.segment)),
                    span.lo,
                    span.hi,
                    span.sign,
                    span.segment,
                    spec,
                    optional=_span_key(span) not in spur_keys,
                )
            )
    for span in () if proof is not None else resolution.traversal:
        if id(span.segment) in group_ids:
            continue
        directed_ids.add(id(span.segment))
        covers.append(
            Cover(
                "track",
                ("track", id(span.segment)),
                span.lo,
                span.hi,
                span.sign,
                span.segment,
                spec,
            )
        )

    for group in resolution.parallel_groups:
        group_key: tuple = ("group", frozenset(id(seg) for seg in group.segments))
        covers.append(Cover("group", group_key, 0.0, 0.0, 0, group, spec))

    for seg in resolution.segments:
        if id(seg) in directed_ids or id(seg) in group_ids or id(seg) not in authored_ids:
            continue
        length = math.dist(seg.start, seg.end)
        covers.append(Cover("track", ("track", id(seg)), 0.0, length, 0, seg, spec))

    for joint in resolution.cap_joints:
        covers.append(
            Cover("joint", ("joint", id(joint.first), id(joint.second)), 0.0, 0.0, 0, joint, spec)
        )

    series = {id(change) for change in resolution.series_layer_changes}
    for change, direction in zip(
        resolution.layer_changes,
        resolution.layer_change_directions or (0,) * len(resolution.layer_changes),
        strict=False,
    ):
        if id(change) not in series:
            continue
        start = CopperLayer.from_kicad_name(change.from_layer).stack_order
        end = CopperLayer.from_kicad_name(change.to_layer).stack_order
        barrel_positions = frozenset(v[0] for v in (*change.vias, *change.tie_vias))
        key = ("transfer", spec.net_name, barrel_positions)
        lo, hi = sorted((start, end))
        sign = direction if start < end else -direction
        covers.append(Cover("transfer", key, lo, hi, sign, change, spec))
    return covers


@dataclass(frozen=True)
class Member:
    """An active case member: the path, its signed current and waveform."""

    spec: CurrentPathSpec
    current_a: float

    def wave(self, sign: int) -> Wave:
        """The member's waveform seen along copper it crosses with ``sign``."""
        spec = self.spec
        peak = None
        if spec.pulsed_a is not None:
            peak = math.copysign(spec.pulsed_a, self.current_a)
        return Wave(
            spec.name, sign * self.current_a, None if peak is None else sign * peak, spec.duty_cycle
        )


@dataclass(frozen=True)
class ElementResult:
    """The combined current on one piece of copper in one case.

    Attributes:
        cover: A representative cover (kind, reference, interval).
        lo, hi: The combined current's lower and upper bound. Identical when
            every contributing direction is known and no phase-bounded RMS
            interval was computed.
        covers: The active members' covers of this piece.
        independent_a: The highest thermal current the independent
            per-path checks already judged this copper at.
        traversal_known: Whether the contributing traversal signs were
            established (or fixed conservatively for optional covers),
            separating traversal uncertainty from phase-bounded RMS timing
            uncertainty.
    """

    cover: Cover
    x0: float
    x1: float
    lo: CombinedCurrent
    hi: CombinedCurrent
    covers: tuple[Cover, ...]
    independent_a: float
    traversal_known: bool | None = None

    @property
    def direction_known(self) -> bool:
        if self.traversal_known is not None:
            return self.traversal_known
        return abs(self.lo.current_a - self.hi.current_a) <= _EPS

    @property
    def phase_bounded(self) -> bool:
        return self.hi.basis == "rms-bound" or self.lo.basis == "rms-bound"

    @property
    def exact_current(self) -> bool:
        return abs(self.lo.current_a - self.hi.current_a) <= _EPS

    @property
    def paths(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(c.spec.name for c in self.covers))


def shared_pulse_exposure(
    element: ElementResult, currents: dict[str, float], overlap: str | None
) -> tuple[tuple[float, float] | None, str]:
    """The rectangular event with the largest I²t on this shared conductor."""
    from kicad_tools.router.current_paths import (
        PULSE_OVERLAP_BOUNDED,
        PULSE_OVERLAP_COINCIDENT,
        PULSE_OVERLAP_DISJOINT,
    )

    if len(element.paths) < 2:
        return None, ""
    pulsed = [c for c in element.covers if c.spec.pulsed_a is not None]
    if not pulsed:
        return None, ""
    missing = [c.spec.name for c in pulsed if c.spec.pulse_duration_s is None]
    if missing:
        return None, f"pulse_duration_s for {', '.join(missing)}"
    if len(pulsed) > 1 and overlap is None:
        return None, "pulse_overlap for the pulsed contributors"
    if element.cover.kind in ("group", "transfer"):
        return None, "pulse current in each parallel conductor or barrel"
    if any(c.sign == 0 or c.optional for c in element.covers):
        return None, "the traversal direction and current through the shared conductor"

    base = sum(c.sign * currents[c.spec.name] for c in element.covers)
    events: list[tuple[float, float]] = []
    for cover in pulsed:
        spec = cover.spec
        assert spec.pulsed_a is not None and spec.pulse_duration_s is not None
        idle = currents[spec.name]
        delta = cover.sign * (math.copysign(spec.pulsed_a, idle) - idle)
        events.append((delta, spec.pulse_duration_s))
    if len(events) > 1:
        if overlap == PULSE_OVERLAP_COINCIDENT:
            duration = events[0][1]
            if any(t != duration for _, t in events):
                return None, "relative pulse edges for unequal coincident durations"
            return (abs(base + sum(delta for delta, _ in events)), duration), ""
        if overlap == PULSE_OVERLAP_DISJOINT:
            exposures = [(abs(base + delta), duration) for delta, duration in events]
            return max(exposures, key=lambda event: event[0] ** 2 * event[1]), ""
        if overlap == PULSE_OVERLAP_BOUNDED:
            return (
                None,
                "relative pulse edges for bounded overlap "
                "(duty bounds do not establish contiguous event duration)",
            )
        return None, f"a supported pulse_overlap (got {overlap!r})"
    # A lone pulse riding the other steady loads.
    exposures = [(abs(base + delta), duration) for delta, duration in events]
    return max(exposures, key=lambda event: event[0] ** 2 * event[1]), ""


def _evaluate_extremes(
    members: Sequence[tuple[Member, int]], overlap: str | None
) -> tuple[CombinedCurrent, CombinedCurrent, bool]:
    """Lowest and highest combined current over unknown-direction signs, plus traversal certainty."""
    known = [m.wave(s) for m, s in members if s != 0]
    unknown = [m for m, s in members if s == 0]
    if not unknown:
        result = combine_waves(known, overlap)
        return replace(result, current_a=result.low_a), result, True
    if len(unknown) > _MAX_ENUMERATED_UNKNOWN:
        # Align every member's magnitude in each waveform state. The triangle
        # inequality bounds the absolute current there, hence also its RMS.
        aligned = [m.wave(1 if m.current_a > 0 else -1) for m, _ in members]
        hi = combine_waves(aligned, overlap)
        lo = replace(hi, current_a=0.0)
        if hi.basis == "rms-bound":
            hi = replace(hi, lower_current_a=0.0)
        return lo, hi, False
    choices = itertools.product((1, -1), repeat=len(unknown))
    results = [
        combine_waves([*known, *(m.wave(s) for m, s in zip(unknown, signs, strict=True))], overlap)
        for signs in choices
    ]
    lo_r = min(results, key=lambda r: r.low_a)
    hi_r = max(results, key=lambda r: r.current_a)
    lo = replace(lo_r, current_a=lo_r.low_a)
    hi = replace(hi_r, lower_current_a=lo.current_a) if hi_r.basis == "rms-bound" else hi_r
    traversal_known = (
        max(r.current_a for r in results) - min(r.current_a for r in results) <= _EPS
        and max(r.low_a for r in results) - min(r.low_a for r in results) <= _EPS
    )
    return lo, hi, traversal_known


def _extremes(
    members: Sequence[tuple[Member, int]], overlap: str | None
) -> tuple[CombinedCurrent, CombinedCurrent]:
    """Lowest and highest combined current over the unknown-direction signs."""
    lo, hi, _ = _evaluate_extremes(members, overlap)
    return lo, hi


def evaluate_case(
    members: Sequence[Member],
    covers_by_path: dict[str, list[Cover]],
    independent: dict[tuple, list[tuple[float, float, float]]],
    overlap: str | None,
) -> list[ElementResult]:
    """Combined current on every piece of copper the active members cover.

    Args:
        members: The case's active members.
        covers_by_path: Every resolved declared path's covers, by path name.
        independent: For each element key, ``(lo, hi, current_a)`` intervals
            the independent per-path checks judged it at.
        overlap: The case's ``pulse_overlap``.
    """
    from kicad_tools.router.current_paths import LayerChange

    by_key: dict[tuple, list[tuple[Member, Cover]]] = defaultdict(list)
    for member in members:
        for cover in covers_by_path.get(member.spec.name, ()):
            by_key[cover.key].append((member, cover))

    # A proved probe covers each rail arm as plain track, while a force path
    # over the same doubled rails covers them as one parallel group. Both
    # currents cross that copper at once, so the probe's whole load is also
    # a member of every group whose rails it covers -- in a direction the
    # arm-by-arm proof does not establish (Issue #10799).
    present = {(m.spec.name, key) for key, entries in by_key.items() for m, _ in entries}
    for key in [k for k, e in by_key.items() if e[0][1].kind == "group"]:
        group_ids = key[1]
        group_cover = by_key[key][0][1]
        for member in members:
            if (member.spec.name, key) in present:
                continue
            touching = [
                c
                for c in covers_by_path.get(member.spec.name, ())
                if c.kind == "track" and id(c.ref) in group_ids
            ]
            if touching:
                by_key[key].append(
                    (member, replace(group_cover, spec=member.spec, sign=0, optional=True))
                )

    results: list[ElementResult] = []
    for key, entries in by_key.items():
        first = entries[0][1]
        has_span = first.kind in ("track", "transfer")
        if has_span:
            cuts = sorted({x for _, c in entries for x in (c.lo, c.hi)})
            intervals = [
                (a, b) for a, b in zip(cuts, cuts[1:], strict=False) if b - a > _MIN_INTERVAL_MM
            ]
        else:
            intervals = [(0.0, 0.0)]
        for x0, x1 in intervals:
            here = [
                (m, c)
                for m, c in entries
                if not has_span or (c.lo <= x0 + _MIN_INTERVAL_MM and c.hi >= x1 - _MIN_INTERVAL_MM)
            ]
            if not here:
                continue
            if any(c.optional for _, c in here):
                # An optional cover leaves the members' relative direction
                # unproved, so every member is taken at its own magnitude in
                # the adding direction: no cancellation is credited.
                combined = combine_waves(
                    [m.wave(1 if m.current_a >= 0 else -1) for m, _ in here], overlap
                )
                lo = replace(combined, current_a=combined.low_a)
                hi = combined
                traversal_known = True
            else:
                lo, hi, traversal_known = _evaluate_extremes(
                    [(m, c.sign) for m, c in here], overlap
                )
            judged = [
                a
                for ilo, ihi, a in independent.get(key, ())
                if not has_span or (ilo <= x0 + _MIN_INTERVAL_MM and ihi >= x1 - _MIN_INTERVAL_MM)
            ]
            cover = here[0][1]
            if cover.kind == "transfer":
                assert isinstance(cover.ref, LayerChange)
                interval = replace(
                    cover.ref, from_layer=_LAYER_AT_DEPTH[x0], to_layer=_LAYER_AT_DEPTH[x1]
                )
                cover = replace(cover, ref=interval)
            results.append(
                ElementResult(
                    cover=cover,
                    x0=x0,
                    x1=x1,
                    lo=lo,
                    hi=hi,
                    covers=tuple(c for _, c in here),
                    independent_a=max(judged, default=0.0),
                    traversal_known=traversal_known,
                )
            )
    return results
