"""Pour-slot cleanup: spread or pack parallel tracks that slot a pour (Issue #8440).

:class:`~kicad_tools.validate.rules.pour_slot.PourSlotRule` (Issue #8435) flags
different-net parallel tracks whose clearance envelopes leave a strip narrower
than the zone's minimum thickness. The strip cannot fill and the plane gets
a slot.  This pass resolves such pairs by shifting one run perpendicular to
itself:

* **spread** -- widen the gap to the rule's threshold (the strip then fills);
* **pack** -- opt-in (``pack=True``): tighten the gap to the pair's clearance.
  This removes the ground strip.
* otherwise the pair is **left alone**.

Detection is :func:`iter_pour_slot_pairs`, the same code the advisory uses.
Every edit is refereed: ``referee(pcb)`` returns per-category DRC counts
(including ``"unconnected"``) for the edited board, and an edit that raises any
count, or fails to reduce the number of slot pairs, is reverted -- the
left-alone reason names the counts that rose.  With no working referee the pass
refuses and edits nothing.  Under ``--drc-aware --mfr`` the CLI referee adds the
manufacturer's ``mask_to_copper`` screen to those counts, so a spread that
carries a run into a mask opening is reverted like any other regression
(Issue #10883).

A **bus** -- 3+ overlapping parallel same-layer runs chained by slot pairs --
is re-pitched jointly first (:func:`_repitch_bus`): moving one run of a bus
narrows the next gap, so the per-pair edit below cannot spread it.  Every gap
is widened to ``threshold + SPREAD_MARGIN_MM`` (centre pitch ``threshold +
width``) with the bus anchored at one edge, the other edge, or its centre,
whichever fits; the whole bus is one refereed edit.  When no placement fits it
reports ``channel too narrow: needs X mm, has Y mm``.

Only the moved run's endpoints are re-pointed: same-net segments that meet it
at an endpoint follow it (their end is stretched to the new point), as long as
that keeps them on the 0/45/90/135 degree set; a run that ends on a pad or a
locked segment is left alone.  A neighbour that following would re-aim (a
45-degree leg or a straight continuation) stays on its own line instead
(Issue #10734): when it is the only segment at the joint, the joint slides to
where the run's shifted line meets the neighbour's line; otherwise nothing at
the joint moves and the run is jogged back to it, as for a via-ended run.  A
run that ends on a *same-net* via keeps that end on the via and reaches the
shifted line through a short 45-degree jog leg (Issue #8459); only axis-aligned
runs are jogged, and a different-net via at an endpoint still refuses the run.

A run that ends on a **pad** cannot be shifted at all -- the end would leave the
pad -- so the pair used to be left alone with ``endpoint on a pad``.  Such a
run is now *rerouted* instead (Issue #11025): it is cut, and the link router
(:func:`~kicad_tools.router.link_router.route_link`) searches from the pad to a
track of the same net, nearest junction first, under the project's clearance
rules and at the run's own width.  The first approach that clears the slot and
passes the referee is kept; when none does, the original run is put back and
the reason says why the reroute failed.

That search also keeps the pour's clearance (Issue #11071).  The tracks the
run slots a pour with are floored at the pair's own fill threshold -- not the
netclass clearance, which only re-creates the slot -- and an approach that
would run beside any track for longer than that threshold is refused whether
or not one of its segments is parallel to it: an alternating sequence of short
diagonals clears the parallel-track detector and still excludes the pour.
Each track so met joins the floors and the junction is searched again.

Issue #11094: clearing the slot census is no evidence that the pour returned.
A referee that accepts a ``goal`` keyword is told, for a spread, a reroute or
a bus re-pitch, the gaps the edit means to fill (:class:`PourSlotGap`), so it
can refuse an edit whose refilled fill does not come back there.  A packing
removes the strip on purpose and is refereed without a goal.
"""

from __future__ import annotations

import inspect
import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from kicad_tools.core.layers import via_spans_layer
from kicad_tools.router.link_router import LinkRouteRules
from kicad_tools.router.quantize import (
    ANGLE_TOL_DEG,
    _is_quantum_aligned,
    _rounded_4,
    off_angle_degrees,
)
from kicad_tools.validate.rules.pour_slot import (
    PAD_COVER_TOL_MM,
    PourSlotClearances,
    PourSlotPair,
    _same_net_land,
    iter_pour_slot_pairs,
)

#: Margin (mm) added past the threshold so a spread pair is not borderline.
SPREAD_MARGIN_MM = 0.005
#: Minimum gap change (mm) worth an edit.
MIN_SHIFT_MM = 0.001
#: Endpoint-coincidence tolerance (mm).
_TOL = 1e-3
#: Issue #11025: pad-ended reroute candidates per run that may reach the
#: referee.  Each is one kicad-cli run on a real board, so a run no approach
#: can repair stays bounded.
_REROUTE_REFEREE_TRIES = 3
#: Issue #11071: samples per mm along a candidate approach when measuring how
#: far of a foreign track it runs beside.
_ALONGSIDE_STEP_MM = 0.05
_ALONGSIDE_ON_LINE_TOL_MM = 1e-9  # a projected point is off its line by float noise
#: Issue #11071: times a junction is searched again with a further track
#: floored, after an approach cleared the slot tracks and ran beside another.
_REROUTE_FLOOR_TRIES = 2
#: Issue #11071: slack (mm) over a track's half width at which an approach that
#: misses the cut run's far junction still counts as reaching it; KiCad's own
#: dangling test arbitrates the boundary.
_STRAND_MARGIN_MM = 0.01

#: ``referee(pcb)`` -> ``{category: count}`` or ``None`` when it cannot run.
#: Issue #11094: a referee that accepts a ``goal`` keyword is passed one for
#: a spread, a reroute or a bus re-pitch -- the :class:`PourSlotGap` tuple the
#: edit means to fill -- through :func:`_referee_score`; one that does not is
#: called with the board alone, as before.
Referee = Callable[..., "Mapping[str, int] | None"]

#: One run of a slot pair as plain data: ``((x1, y1), (x2, y2), width)``.
_Run = tuple[tuple[float, float], tuple[float, float], float]


@dataclass(frozen=True)
class PourSlotGap:
    """The strip between a slot pair's runs that an edit means to fill (Issue #11094).

    Plain coordinates of the two runs as they are *before* the edit, so a
    referee can measure the refilled pour inside the gap whatever the edit
    does to the board afterwards.
    """

    layer: str
    first: _Run
    second: _Run
    nets: tuple[str, str]
    location: tuple[float, float]

    @classmethod
    def of(cls, pair: PourSlotPair) -> PourSlotGap:
        def run(s: Any) -> _Run:
            return (s.start[0], s.start[1]), (s.end[0], s.end[1]), s.width

        return cls(
            pair.layer,
            run(pair.first),
            run(pair.second),
            (pair.first.net_name, pair.second.net_name),
            pair.location,
        )

    @property
    def where(self) -> str:
        """``<layer> (x, y)`` at the middle of the gap, as a reason names it."""
        return f"{self.layer} ({self.location[0]:.2f}, {self.location[1]:.2f})"

    def window(self) -> Any:
        """The gap between the two runs over their overlap, less the runs' copper."""
        from shapely.geometry import LineString, Polygon  # type: ignore[import-untyped]

        (a0, a1, aw), (b0, b1, bw) = self.first, self.second
        la = math.dist(a0, a1)
        if la <= 0 or math.dist(b0, b1) <= 0:
            return Polygon()
        ux, uy = (a1[0] - a0[0]) / la, (a1[1] - a0[1]) / la

        # b's ends in a's frame: t along a, d to its left.
        def frame(p: tuple[float, float]) -> tuple[float, float]:
            rx, ry = p[0] - a0[0], p[1] - a0[1]
            return rx * ux + ry * uy, -rx * uy + ry * ux

        tb0, db0 = frame(b0)
        tb1, db1 = frame(b1)
        t0, t1 = max(0.0, min(tb0, tb1)), min(la, max(tb0, tb1))
        if t1 <= t0:
            return Polygon()
        side = 1.0 if db0 + db1 >= 0 else -1.0  # the side of a that b lies on
        slope = (db1 - db0) / (tb1 - tb0) if tb1 != tb0 else 0.0

        def at(t: float, d: float) -> tuple[float, float]:
            return a0[0] + ux * t - uy * d, a0[1] + uy * t + ux * d

        def separation(t: float) -> float:
            return db0 + slope * (t - tb0)

        strip = Polygon(
            [
                at(t0, side * aw / 2),
                at(t1, side * aw / 2),
                at(t1, separation(t1) - side * bw / 2),
                at(t0, separation(t0) - side * bw / 2),
            ]
        )
        copper = LineString([a0, a1]).buffer(aw / 2) | LineString([b0, b1]).buffer(bw / 2)
        return (strip if strip.is_valid else strip.buffer(0)).difference(copper)


@dataclass
class PourSlotCleanupResult:
    """Outcome of :func:`cleanup_pour_slots`."""

    spread: int = 0
    packed: int = 0
    left_alone: int = 0
    pairs_before: int = 0
    pairs_after: int = 0
    refused_reason: str | None = None
    #: Reason of the final failed attempt, one entry per left-alone pair.
    left_alone_reasons: list[str] = field(default_factory=list)
    buses_repitched: int = 0
    bus_reports: list[str] = field(default_factory=list)
    #: Issue #11025: pad-ended runs replaced by a routed approach, and one
    #: line per replacement naming the pad and the copper it joined.
    rerouted: int = 0
    reroute_reports: list[str] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(self.spread or self.packed or self.buses_repitched or self.rerouted)

    @property
    def left_alone_by_reason(self) -> dict[str, int]:
        """``{reason: pairs}``; counts sum to :attr:`left_alone`."""
        counts: dict[str, int] = {}
        for why in self.left_alone_reasons:
            counts[why] = counts.get(why, 0) + 1
        return counts

    def to_dict(self) -> dict:
        return {
            "spread": self.spread,
            "packed": self.packed,
            "left_alone": self.left_alone,
            "left_alone_by_reason": self.left_alone_by_reason,
            "pairs_before": self.pairs_before,
            "pairs_after": self.pairs_after,
            "refused_reason": self.refused_reason,
            "buses_repitched": self.buses_repitched,
            "bus_reports": list(self.bus_reports),
            "rerouted": self.rerouted,
            "reroute_reports": list(self.reroute_reports),
        }


def _dist_pt_seg(p: tuple[float, float], a: Any) -> float:
    ax, ay = a.start
    bx, by = a.end
    dx, dy = bx - ax, by - ay
    n = dx * dx + dy * dy
    t = 0.0 if n == 0 else max(0.0, min(1.0, ((p[0] - ax) * dx + (p[1] - ay) * dy) / n))
    return math.hypot(p[0] - (ax + t * dx), p[1] - (ay + t * dy))


def _dist_seg_seg(a: Any, b: Any) -> float:
    def cross(o, p, q):
        return (p[0] - o[0]) * (q[1] - o[1]) - (p[1] - o[1]) * (q[0] - o[0])

    d1, d2 = cross(a.start, a.end, b.start), cross(a.start, a.end, b.end)
    d3, d4 = cross(b.start, b.end, a.start), cross(b.start, b.end, a.end)
    if d1 * d2 < 0 and d3 * d4 < 0:
        return 0.0
    return min(
        _dist_pt_seg(a.start, b),
        _dist_pt_seg(a.end, b),
        _dist_pt_seg(b.start, a),
        _dist_pt_seg(b.end, a),
    )


def _near(p: tuple[float, float], q: tuple[float, float]) -> bool:
    return math.hypot(p[0] - q[0], p[1] - q[1]) <= _TOL


def _pad_positions(pcb: Any) -> list[tuple[tuple[float, float], float]]:
    out: list[tuple[tuple[float, float], float]] = []
    for fp in getattr(pcb, "footprints", []) or []:
        for pad in getattr(fp, "pads", []) or []:
            try:
                pos = pcb.get_pad_position(fp.reference, pad.number)
            except Exception:
                pos = None
            if pos is not None:
                size = getattr(pad, "size", (0.0, 0.0))
                out.append((pos, max(size) / 2 if size else 0.0))
    return out


def _on_angle_grid(a: tuple[float, float], b: tuple[float, float]) -> bool:
    """True when ``a -> b`` is 45-legal as :func:`segment_angle_census` reads it."""
    dx, dy = _rounded_4(b[0]) - _rounded_4(a[0]), _rounded_4(b[1]) - _rounded_4(a[1])
    return _is_quantum_aligned(dx, dy) or off_angle_degrees(dx, dy) <= ANGLE_TOL_DEG


def _jog_to_joint(
    edits: dict[int, list],
    jogs: list[tuple[Any, Any]],
    mover: Any,
    idx: int,
    old_pt: tuple,
    shift: tuple,
    run_len: float,
) -> None:
    """Shorten ``mover`` at end ``idx`` by the shift and add a leg from ``old_pt`` to the new end."""
    dx, dy, shift_len = shift
    far = mover.end if idx == 0 else mover.start
    ux, uy = (far[0] - old_pt[0]) / run_len, (far[1] - old_pt[1]) / run_len
    knee = (old_pt[0] + dx + ux * shift_len, old_pt[1] + dy + uy * shift_len)
    edits[id(mover)][1 + idx] = knee
    jogs.append((old_pt, knee))


def _slid_joint(
    run_dir: tuple[float, float], new_end: tuple, old_pt: tuple, far: tuple
) -> tuple | None:
    """Where the shifted run's line meets the one held neighbour's own line.

    The neighbour keeps its line and the run keeps its shifted line; only
    their joint moves.  ``None`` when the two lines meet too obliquely to
    give a nearby joint, or when the joint would use up the neighbour.
    """
    vx, vy = far[0] - old_pt[0], far[1] - old_pt[1]
    vlen = math.hypot(vx, vy)
    vx, vy = vx / vlen, vy / vlen
    ux, uy = run_dir
    cross = ux * vy - uy * vx
    if abs(cross) < 0.5:
        return None
    t = ((far[0] - new_end[0]) * vy - (far[1] - new_end[1]) * vx) / cross
    joint = (new_end[0] + t * ux, new_end[1] + t * uy)
    if vlen - ((joint[0] - old_pt[0]) * vx + (joint[1] - old_pt[1]) * vy) < _TOL:
        return None
    return joint


def _plan_shift(
    pcb: Any, mover: Any, dx: float, dy: float, pads: list
) -> tuple[list[tuple[Any, tuple, tuple, bool]], str | None]:
    """Plan new endpoints for ``mover`` shifted by ``(dx, dy)``.

    Returns ``([(segment, new_start, new_end, replaces), ...], reason)``.  When
    ``replaces`` is true ``segment`` is removed and re-added at the new
    endpoints; when false the entry is a *new* segment (a jog leg) and
    ``segment`` is only a template for its width/layer/net.  ``reason`` is set
    (and the plan empty) when the run cannot be moved safely.
    """
    if getattr(mover, "locked", False):
        return [], "locked track"
    if not mover.net_name:
        return [], "unnamed net"
    new_ends = {
        0: (mover.start[0] + dx, mover.start[1] + dy),
        1: (mover.end[0] + dx, mover.end[1] + dy),
    }
    edits: dict[int, list] = {id(mover): [mover, new_ends[0], new_ends[1]]}

    jogs: list[tuple[Any, Any]] = []  # (new segment start, new segment end)
    shift_len = math.hypot(dx, dy)
    shift = (dx, dy, shift_len)
    run_len = math.hypot(mover.end[0] - mover.start[0], mover.end[1] - mover.start[1])
    if run_len < _TOL:
        return [], "move would collapse a connected track"
    ends = ((0, mover.start), (1, mover.end))
    run_dir = ((mover.end[0] - mover.start[0]) / run_len, (mover.end[1] - mover.start[1]) / run_len)
    for idx, old_pt in ends:
        via_end = False
        for via in pcb.vias:
            if (
                _near(old_pt, via.position)
                or math.hypot(old_pt[0] - via.position[0], old_pt[1] - via.position[1])
                <= via.size / 2
            ):
                if via.net_number != mover.net_number:
                    return [], "endpoint on a via"
                via_end = True
        for pos, radius in pads:
            if math.hypot(old_pt[0] - pos[0], old_pt[1] - pos[1]) <= max(radius, _TOL):
                return [], "endpoint on a pad"
        if via_end:
            if (
                abs(mover.end[0] - mover.start[0]) > _TOL
                and abs(mover.end[1] - mover.start[1]) > _TOL
            ):
                return [], "via-ended run is not axis-aligned"
            _jog_to_joint(edits, jogs, mover, idx, old_pt, shift, run_len)
            continue  # the via stays put; same-net neighbours stay connected to it
        follow: list[tuple[Any, int]] = []  # (segment, end index) re-pointed to the new end
        held: list[tuple[Any, int]] = []  # would leave the angle grid by following
        for other in pcb.segments:
            if other is mover or other.layer != mover.layer:
                continue
            if other.net_number != mover.net_number:
                continue
            for which, pt in ((0, other.start), (1, other.end)):
                if not _near(old_pt, pt):
                    continue
                if getattr(other, "locked", False):
                    return [], "connected to a locked track"
                far = other.end if which == 0 else other.start
                if _near(far, ends[1 - idx][1]):
                    far = new_ends[1 - idx]  # a coincident copy of the run moves with it
                if _on_angle_grid(new_ends[idx], far) or not _on_angle_grid(old_pt, far):
                    follow.append((other, which))
                else:
                    held.append((other, which))
        if not held:
            for other, which in follow:
                rec = edits.setdefault(id(other), [other, other.start, other.end])
                rec[1 + which] = new_ends[idx]
            continue
        if not follow and len(held) == 1:
            other, which = held[0]
            far = other.end if which == 0 else other.start
            joint = _slid_joint(run_dir, new_ends[idx], old_pt, far)
            if joint is not None:
                edits[id(mover)][1 + idx] = joint
                edits[id(other)] = [other, other.start, other.end]
                edits[id(other)][1 + which] = joint
                continue
        _jog_to_joint(edits, jogs, mover, idx, old_pt, shift, run_len)  # nothing at the joint moves
    if jogs and run_len - len(jogs) * shift_len < _TOL:
        return [], "no room for jog"
    plan = []
    for seg, ns, ne in edits.values():
        folded_back = seg is mover and (
            (ne[0] - ns[0]) * (mover.end[0] - mover.start[0])
            + (ne[1] - ns[1]) * (mover.end[1] - mover.start[1])
            < 0
        )
        if folded_back or math.hypot(ne[0] - ns[0], ne[1] - ns[1]) < _TOL:
            return [], "move would collapse a connected track"
        plan.append((seg, ns, ne, True))
    for a, b in jogs:
        plan.append((mover, a, b, False))
    for seg, ns, ne, replaces in plan:
        if not _on_angle_grid(ns, ne) and (not replaces or _on_angle_grid(seg.start, seg.end)):
            return [], "connected track would leave the angle grid"
    return plan, None


def _apply(pcb: Any, plan: list) -> list[tuple[Any, Any]]:
    """Replace each planned segment; return ``[(old, new), ...]`` for undo."""
    done = []
    for old, ns, ne, replaces in plan:
        if replaces:
            pcb.remove_segments([old])
        new = pcb.add_trace(
            (round(ns[0], 4), round(ns[1], 4)),
            (round(ne[0], 4), round(ne[1], 4)),
            width=old.width,
            layer=old.layer,
            net=old.net_name,
            dedupe=False,
        )
        done.append((old if replaces else None, new))
    return done


def _undo(pcb: Any, done: list) -> None:
    for old, new in done:
        pcb.remove_segments(list(new))
        if old is not None:
            pcb.add_trace(
                old.start, old.end, width=old.width, layer=old.layer, net=old.net_name, dedupe=False
            )


def _clear_of_others(pcb: Any, plan: list, clearance: float) -> bool:
    """Cheap pre-check: moved copper keeps ``clearance`` from other-net copper."""
    moved = {id(s) for s, _a, _b, _r in plan}
    for old, ns, ne, _r in plan:
        probe = type("P", (), {"start": ns, "end": ne})()
        for other in pcb.segments:
            if id(other) in moved or other.layer != old.layer:
                continue
            if other.net_number == old.net_number:
                continue
            if _dist_seg_seg(probe, other) - (old.width + other.width) / 2 < clearance - 1e-6:
                return False
        for via in pcb.vias:
            if via.net_number == old.net_number:
                continue
            if _dist_pt_seg(via.position, probe) - (old.width + via.size) / 2 < clearance - 1e-6:
                return False
    return True


def _no_worse(after: Mapping[str, int], baseline: Mapping[str, int]) -> bool:
    return all(after.get(k, 0) <= baseline.get(k, 0) for k in set(after) | set(baseline))


def _takes_goal(referee: Referee) -> bool:
    """Whether ``referee`` accepts the ``goal`` keyword of :func:`_referee_score`."""
    try:
        params = inspect.signature(referee).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(p.kind is p.VAR_KEYWORD or p.name == "goal" for p in params)


def _referee_score(
    referee: Referee, pcb: Any, gaps: tuple[PourSlotGap, ...] = ()
) -> Mapping[str, int] | None:
    """``referee(pcb)``, telling a referee that takes ``goal`` what the edit means to fill."""
    if gaps and _takes_goal(referee):
        return referee(pcb, goal=gaps)
    return referee(pcb)


def _regressed_reason(score: Mapping[str, int], baseline: Mapping[str, int]) -> str:
    """``referee rejected (<category> +<n>, ...)`` naming each count that rose.

    Issue #10883: the referee's categories now include the manufacturer's
    ``mask_to_copper`` screen, so the left-alone reason says which check
    refused the edit instead of a blanket "clearance or referee".
    """
    rises = [
        f"{k} +{score.get(k, 0) - baseline.get(k, 0)}"
        for k in sorted(set(score) | set(baseline))
        if "@" not in k and score.get(k, 0) > baseline.get(k, 0)
    ]
    # ``<category>@<where>`` keys are per-location counts: an edit that moves a
    # finding keeps the category total, so name the location it newly hit.
    for k in sorted(set(score) | set(baseline)):
        category, _, where = k.partition("@")
        if (
            where
            and score.get(k, 0) > baseline.get(k, 0)
            and not any(r.startswith(f"{category} +") for r in rises)
        ):
            rises.append(f"{category} +{score.get(k, 0) - baseline.get(k, 0)} at {where}")
    return f"referee rejected ({', '.join(rises)})"


def _slots(pcb: Any, netclass_clearances: PourSlotClearances | None) -> list[PourSlotPair]:
    """Collect the pairs that the advisory would flag on this geometry."""
    return list(iter_pour_slot_pairs(pcb, netclass_clearances))


def _pair_key(pair: PourSlotPair) -> tuple:
    def k(s: Any) -> tuple:
        return (
            round(s.start[0], 3),
            round(s.start[1], 3),
            round(s.end[0], 3),
            round(s.end[1], 3),
            s.layer,
        )

    return tuple(sorted((k(pair.first), k(pair.second))))


def _reduces_slots(before: list[PourSlotPair], after: list[PourSlotPair]) -> bool:
    if len(after) >= len(before):
        return False
    # A smaller total can hide a newly ambiguous slot in a re-pitched bus.
    uncertain_before = {_pair_key(p) for p in before if p.unresolved_rules}
    return all(_pair_key(p) in uncertain_before for p in after if p.unresolved_rules)


def _slotted(
    after: list[PourSlotPair],
    before: list[PourSlotPair],
    added: list,
    known: Mapping[tuple, Any],
) -> list[tuple[str, float]]:
    """``(net, gap)`` per track a placed approach would slot a pour with.

    Issue #11071.  A pair of ``after`` that is none of ``before`` and holds an
    added segment names its other run, unless that track is already floored
    (``known``): the search clears that one by design, and its reason says so.
    The approach reached the junction and cleared the alongside check, so the
    parallel-track detector is what refuses it -- Board 03's only departure
    runs 0.71 mm under ``ISP_MOSI`` for less than the threshold's length.
    """
    old = {_pair_key(p) for p in before}
    fresh = {_seg_key(s) for s in added}
    found: list[tuple[str, float]] = []
    for p in after:
        if _pair_key(p) in old:
            continue
        for own, other in ((p.first, p.second), (p.second, p.first)):
            if _seg_key(own) in fresh and _seg_key(other) not in known:
                found.append((other.net_name, p.gap))
    return found


#: Max |sin(angle)| between two runs for them to count as parallel.
_PARALLEL_TOL = 0.02


def _unit(s: Any) -> tuple[float, float]:
    dx, dy = s.end[0] - s.start[0], s.end[1] - s.start[1]
    n = math.hypot(dx, dy) or 1.0
    return dx / n, dy / n


def _parallel(a: Any, b: Any) -> bool:
    ua, ub = _unit(a), _unit(b)
    return abs(ua[0] * ub[1] - ua[1] * ub[0]) <= _PARALLEL_TOL


def _seg_key(s: Any) -> tuple:
    return (
        round(s.start[0], 3),
        round(s.start[1], 3),
        round(s.end[0], 3),
        round(s.end[1], 3),
        s.layer,
    )


def _find_buses(pairs: list[PourSlotPair]) -> list[tuple[list, list[PourSlotPair]]]:
    """Group slot pairs into buses: 3+ parallel runs chained by flagged pairs.

    Returns ``[(runs_sorted_by_offset, pairs), ...]``.
    """
    parent: dict[int, int] = {}
    segs: dict[int, Any] = {}

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for p in pairs:
        if not _parallel(p.first, p.second):
            continue
        for s in (p.first, p.second):
            parent.setdefault(id(s), id(s))
            segs[id(s)] = s
        parent[find(id(p.first))] = find(id(p.second))
    comps: dict[int, list] = {}
    for i, s in segs.items():
        comps.setdefault(find(i), []).append(s)
    buses = []
    for runs in comps.values():
        if len(runs) < 3:
            continue
        ref = runs[0]
        ux, uy = _unit(ref)
        nx, ny = -uy, ux
        ox, oy = (ref.start[0] + ref.end[0]) / 2, (ref.start[1] + ref.end[1]) / 2

        def off(s: Any, nx=nx, ny=ny, ox=ox, oy=oy) -> float:
            return float(
                (s.start[0] + s.end[0]) / 2 * nx
                + (s.start[1] + s.end[1]) / 2 * ny
                - (ox * nx + oy * ny)
            )

        runs.sort(key=off)
        ids = {id(s) for s in runs}
        buses.append((runs, [p for p in pairs if id(p.first) in ids and id(p.second) in ids]))
    return buses


def _bus_room(pcb: Any, runs: list, ids: set, n: tuple[float, float], side: float, clr: float):
    """Free copper-to-copper room (mm) beyond the bus edge on ``side`` (+1/-1)."""
    edge = max(
        runs,
        key=lambda s: (
            side * ((s.start[0] + s.end[0]) / 2 * n[0] + (s.start[1] + s.end[1]) / 2 * n[1])
        ),
    )
    ec = (edge.start[0] + edge.end[0]) / 2 * n[0] + (edge.start[1] + edge.end[1]) / 2 * n[1]
    room = math.inf
    for o in pcb.segments:
        if id(o) in ids or o.layer != edge.layer or o.net_number == edge.net_number:
            continue
        oc = (o.start[0] + o.end[0]) / 2 * n[0] + (o.start[1] + o.end[1]) / 2 * n[1]
        if side * (oc - ec) <= 0:
            continue
        room = min(room, _dist_seg_seg(edge, o) - (edge.width + o.width) / 2 - clr)
    for v in pcb.vias:
        if v.net_number == edge.net_number:
            continue
        vc = v.position[0] * n[0] + v.position[1] * n[1]
        if side * (vc - ec) <= 0:
            continue
        room = min(room, _dist_pt_seg(v.position, edge) - (edge.width + v.size) / 2 - clr)
    return max(room, 0.0)


def _repitch_bus(
    pcb: Any,
    runs: list,
    bus_pairs: list[PourSlotPair],
    pads: list,
    movable_nets: set[str] | None = None,
) -> tuple[list | None, str | None]:
    """Try to re-pitch ``runs`` jointly.

    Returns ``(done, None)`` for an applied edit (the caller referees and
    undoes it) or ``(None, reason)``.
    """
    ux, uy = _unit(runs[0])
    n = (-uy, ux)
    ids = {id(s) for s in runs}
    thr = max(p.threshold for p in bus_pairs)
    clr = max(p.clearance for p in bus_pairs)
    mid = [
        ((s.start[0] + s.end[0]) / 2) * n[0] + ((s.start[1] + s.end[1]) / 2) * n[1] for s in runs
    ]
    gaps = [
        mid[i + 1] - mid[i] - (runs[i].width + runs[i + 1].width) / 2 for i in range(len(runs) - 1)
    ]
    target = thr + SPREAD_MARGIN_MM
    grow = [max(0.0, target - g) for g in gaps]
    needs = sum(grow)
    if needs < MIN_SHIFT_MM:
        return None, "bus already at pitch"
    cum = [0.0]
    for g in grow:
        cum.append(cum[-1] + g)
    room_lo = _bus_room(pcb, runs, ids, n, -1.0, clr)
    room_hi = _bus_room(pcb, runs, ids, n, +1.0, clr)
    has = room_lo + room_hi
    if has < needs - 1e-6:
        if math.isinf(has):
            return None, "bus could not be re-pitched"
        return None, f"channel too narrow: needs {needs:.3f} mm, has {has:.3f} mm"

    last_why = "bus could not be re-pitched"
    for anchor in (0.0, 1.0, 0.5):  # lowest edge fixed, highest edge fixed, centred
        deltas = [c - anchor * cum[-1] for c in cum]
        if anchor == 0.0 and room_hi < needs - 1e-6:
            continue
        if anchor == 1.0 and room_lo < needs - 1e-6:
            continue
        if anchor == 0.5 and (room_lo < needs / 2 - 1e-6 or room_hi < needs / 2 - 1e-6):
            continue
        plan: list = []
        seen: set[int] = set()
        why = None
        for run, d in zip(runs, deltas, strict=True):
            if abs(d) < MIN_SHIFT_MM:
                continue
            if movable_nets is not None and run.net_name not in movable_nets:
                why = "bus re-pitch would move an unselected net"
                break
            sub, why = _plan_shift(pcb, run, n[0] * d, n[1] * d, pads)
            if why:
                break
            if any(id(s) in seen for s, _a, _b, rep in sub if rep):
                why = "bus runs share a connected track"
                break
            seen.update(id(s) for s, _a, _b, rep in sub if rep)
            plan.extend(sub)
        if why:
            last_why = why
            continue
        if not plan or not _clear_of_others(pcb, plan, clr):
            continue
        return _apply(pcb, plan), None
    return None, last_why


def _pad_end(pcb: Any, mover: Any) -> tuple[str, str] | None:
    """``(reference, number)`` of the same-net pad a run endpoint lies inside.

    ``_pad_positions`` refuses a shift on a bounding-circle test; the reroute
    needs the pad the run actually bonds to, so the copper land is tested.
    """
    from shapely.geometry import Point

    from kicad_tools.router.link_router import terminal_for_pad

    for fp in getattr(pcb, "footprints", None) or []:
        for pad in fp.pads:
            if pad.net_number != mover.net_number:
                continue
            try:
                pos = pcb.get_pad_position(fp.reference, pad.number)
            except Exception:
                pos = None
            if pos is None:
                continue
            size = getattr(pad, "size", None) or (0.0, 0.0)
            reach = max(size) / 2 + _TOL
            if all(math.dist(pt, pos) > reach for pt in (mover.start, mover.end)):
                continue
            terminal = terminal_for_pad(pcb, fp.reference, str(pad.number))
            if terminal is None or mover.layer not in terminal.layers:
                continue
            land = terminal.layers[mover.layer].buffer(1e-6)
            if any(land.covers(Point(pt)) for pt in (mover.start, mover.end)):
                return fp.reference, str(pad.number)
    return None


def _track_copper(seg: Any) -> Any:
    """A track's copper, as :func:`_build_model` hands it to the link router."""
    from shapely.geometry import LineString

    return LineString([seg.start, seg.end]).buffer(seg.width / 2)


@dataclass(frozen=True)
class _SlotFloorRules(LinkRouteRules):
    """Link rules that also keep an approach a fill threshold from named tracks.

    Issue #11071.  ``slot_floors`` are ``(copper, layer, edge gap)`` triples:
    a foreign track whose copper on ``layer`` is ``copper`` is cleared by at
    least ``edge gap``, over the project rules.  The pour-slot repair floors
    every track the pad-ended run slots a pour with at that pair's threshold,
    so the search offers approaches that leave a fillable strip beside the
    track instead of ones the slot detector rejects again.
    """

    slot_floors: tuple[tuple[Any, str, float], ...] = ()

    def clearance_parts(
        self,
        link_net_name: str,
        net_number: int,
        layer: str,
        geom: Any,
        item: Any = None,
        moving: str = "Track",
    ) -> list[tuple[Any, float]]:
        parts = super().clearance_parts(link_net_name, net_number, layer, geom, item, moving)
        if moving != "Track" or item is None or item.is_pad:
            return parts
        for copper, copper_layer, floor in self.slot_floors:
            if copper_layer == layer and copper.bounds == geom.bounds and copper.equals(geom):
                return [(part, max(c, floor)) for part, c in parts]
        return parts


def _reroute_rules(
    pcb: Any, mover: Any, pair: PourSlotPair, clearances: PourSlotClearances | None
) -> _SlotFloorRules:
    """Link rules for a replacement approach: the run's width under the project rules.

    With project rules every foreign item keeps its own resolved clearance
    (``LinkRouteRules.clearance_parts``); the floor is the run's netclass
    clearance.  A bare netclass map, or nothing, falls back to the pair's own
    conservative track-to-zone clearance.  The rules carry no slot floor;
    :func:`_reroute_pad_run` sets ``slot_floors`` per search.
    """
    from kicad_tools.router.board_clearance_rules import BoardClearanceRules

    if isinstance(clearances, BoardClearanceRules):
        return _SlotFloorRules(
            trace_width=mover.width,
            clearance=clearances.class_clearance_of(mover.net_name),
            board_rules=clearances,
            net_names={num: net.name for num, net in pcb.nets.items() if net.name},
        )
    floor = pair.clearance
    if clearances:
        floor = max(floor, clearances.get(mover.net_name, 0.0) or 0.0)
    return _SlotFloorRules(trace_width=mover.width, clearance=floor)


def _alongside_runs(
    segments: list[tuple[float, float, float, float, str]],
    width: float,
    layer: str,
    own_land: Any,
    foreign: list[tuple[Any, Any, Any, Any]],
    floor: float,
) -> list[tuple[Any, float]]:
    """Foreign tracks a candidate approach runs beside too closely for the pour to fill.

    Issue #11071.  ``foreign`` holds ``(segment, copper, centreline, land)`` per
    other-net track on ``layer``, ``land`` being that net's pad copper there
    (``None`` when it has none); ``own_land`` is the approach net's.  The
    approach's centreline is sampled every ``_ALONGSIDE_STEP_MM``.  A sample
    counts where its copper leaves ``own_land``, its edge is less than
    ``floor`` from the track's copper, and the nearest point of the track's
    centreline lies outside the track's own land -- the exposed run the slot
    detector judges.  Returns ``(segment, span)`` for every track of which the
    counted samples cover more than ``floor`` of length: a channel whatever
    direction the approach's segments take, which an alternating sequence of
    short diagonals leaves without a parallel segment for the detector to
    flag.  A pass around a track's end covers none of its length.
    """
    import shapely  # type: ignore[import-untyped]
    from shapely.geometry import LineString, Point
    from shapely.ops import nearest_points  # type: ignore[import-untyped]

    half = width / 2
    own = None if own_land is None else own_land.buffer(-PAD_COVER_TOL_MM)
    if own is not None and own.is_empty:
        own = None
    samples: list[tuple[int, tuple[float, float]]] = []  # (ordinal, point) per exposed sample
    ordinal = 0
    for x1, y1, x2, y2, seg_layer in segments:
        if seg_layer != layer:
            continue
        steps = max(1, math.ceil(math.hypot(x2 - x1, y2 - y1) / _ALONGSIDE_STEP_MM))
        for k in range(steps + 1):
            ordinal += 1
            point = (x1 + (x2 - x1) * k / steps, y1 + (y2 - y1) * k / steps)
            if own is not None and own.covers(Point(point).buffer(half)):
                continue
            samples.append((ordinal, point))
    if len(samples) < 2:
        return []
    centre = LineString([point for _o, point in samples])
    runs: list[tuple[Any, float]] = []
    for seg, copper, line, land in foreign:
        if copper.distance(centre) - half > floor + _ALONGSIDE_STEP_MM:
            continue
        exposed = line if land is None else line.difference(land.buffer(-PAD_COVER_TOL_MM))
        if exposed.is_empty:
            continue
        shapely.prepare(exposed)
        shapely.prepare(copper)
        ux, uy = _unit(seg)
        spans: list[list[float]] = []  # [low, high] along the track per run of adjacent samples
        last = -2
        for ordinal, point in samples:
            probe = Point(point)
            # The detector's own bound: a gap of the threshold itself still fills.
            if copper.distance(probe) - half >= floor - 1e-6:
                last = -2
                continue
            near = nearest_points(line, probe)[0]
            # ``near`` is a projection onto ``line``, off it by float noise, so
            # ``covers`` would drop it for any track not exactly collinear in
            # float and measure 0 mm; test within a tolerance (#11071).
            if not exposed.dwithin(near, _ALONGSIDE_ON_LINE_TOL_MM):
                last = -2
                continue
            t = (near.x - seg.start[0]) * ux + (near.y - seg.start[1]) * uy
            if ordinal != last + 1:
                spans.append([t, t])
            else:
                spans[-1][0] = min(spans[-1][0], t)
                spans[-1][1] = max(spans[-1][1], t)
            last = ordinal
        covered, open_low, open_high = 0.0, math.nan, math.nan
        for low, high in sorted(spans):
            if math.isnan(open_high) or low > open_high:
                covered += 0.0 if math.isnan(open_high) else open_high - open_low
                open_low, open_high = low, high
            else:
                open_high = max(open_high, high)
        covered += 0.0 if math.isnan(open_high) else open_high - open_low
        if covered > floor:
            runs.append((seg, covered))
    return runs


def _add_approach(
    pcb: Any, segments: list[tuple[float, float, float, float, str]], mover: Any
) -> list:
    """Place the candidate geometry at the width and net of the run it replaces."""
    added: list = []
    try:
        for x1, y1, x2, y2, layer in segments:
            added.extend(
                pcb.add_trace(
                    (x1, y1),
                    (x2, y2),
                    width=mover.width,
                    layer=layer,
                    net=mover.net_name,
                    dedupe=False,
                )
            )
    except Exception:
        pcb.remove_segments(added)
        raise
    return added


def _reroute_pad_run(
    pcb: Any,
    mover: Any,
    pair: PourSlotPair,
    clearances: PourSlotClearances | None,
    referee: Referee,
    baseline: Mapping[str, int],
    current: list,
) -> tuple[list | None, Mapping[str, int] | None, str | None]:
    """Replace a pad-ended slot run with a routed approach to same-net copper.

    Issue #11025.  The run ends on a fixed pad, so ``_plan_shift`` declines to
    move it.  Here it is cut instead and :func:`route_link` searches from that
    pad to a track of the same net -- the junctions :func:`junction_sites`
    offers on the net's largest remaining island, nearest first -- on the
    run's own layer only, so no via is placed.  The first approach that
    clears the slot and is no worse under the referee is kept; every other
    is undone, and when none passes the original run is put back untouched.

    Issue #11071.  The search clears every track the run slots a pour with by
    that pair's fill threshold, not the netclass clearance alone, so the
    approaches it offers leave a strip the pour can fill.  A junction that
    floor leaves unreachable is searched once more under the project rules
    alone: a pad wedged between the slot track and its neighbours has no
    floor-legal cell to start from, yet an oblique exit still fills the pour
    beside the track.  Either way an approach that would run beside any
    track for longer than the threshold (:func:`_alongside_runs`) is refused
    whatever its segments' directions; that track joins the floors and the
    junction is searched again.  The reason names what was refused: the
    track an approach would run beside, the one the detector finds it
    parallel to, or the far junction it would leave dangling.

    Returns ``([(mover, added)], score, report)`` for an accepted edit,
    ``(None, None, reason)`` when nothing passed, or ``(None, None, None)``
    when the run does not end inside a same-net pad and nothing was tried.
    """
    from copy import deepcopy
    from dataclasses import replace

    from shapely.geometry import LineString, Point

    from kicad_tools.router.link_router import (
        _JUNCTION_DIGITS,
        LinkTerminal,
        _build_model,
        _holds,
        _junction_pad_areas,
        _native_junction,
        collapse_link_route,
        junction_sites,
        net_components,
        route_clears_floors,
        route_link,
        terminal_for_pad,
    )

    fixed = _pad_end(pcb, mover)
    if fixed is None:
        return None, None, None
    ref, number = fixed
    layer, net_number, net_name = mover.layer, mover.net_number, mover.net_name
    rules = _reroute_rules(pcb, mover, pair, clearances)
    gap = PourSlotGap.of(pair)  # the corridor the approach is meant to open
    origin = pcb.board_origin

    # Cutting and re-adding a refused track mints a new KiCad UUID. Search
    # on a copy so a later accepted edit can safely save the original board.
    trial = deepcopy(pcb)
    trial.remove_segments([mover])
    source = terminal_for_pad(trial, ref, number)
    if source is None or layer not in source.layers:
        return None, None, f"pad {ref}.{number} has no modelled land on {layer}"
    if source.exact_pad_lands is not None:
        lands = {ly: g for ly, g in source.exact_pad_lands.items() if ly in source.layers}
        if not lands:
            return None, None, f"pad {ref}.{number} has no exact land on {layer}"
        source = replace(source, layers=lands)
    model = _build_model(trial)
    components = net_components(model, net_number)
    own = next(
        (
            i
            for i, comp in enumerate(components)
            if layer in comp and comp[layer].intersects(source.layers[layer])
        ),
        None,
    )
    rest = [comp for i, comp in enumerate(components) if i != own]
    if own is None or not rest:
        return None, None, f"no {net_name} copper left to join {ref}.{number} to"
    target = rest[0]  # the net's largest island, largest first
    if layer not in target:
        return None, None, f"no {net_name} copper on {layer} to join {ref}.{number} to"
    # A same-net pad on that island anchors the junction search: its tracks
    # are the ones electrically connected to the net body the pad must reach.
    destination, best = None, math.inf
    for fp in trial.footprints:
        for pad in fp.pads:
            if pad.net_number != net_number or (fp.reference, str(pad.number)) == fixed:
                continue
            terminal = terminal_for_pad(trial, fp.reference, str(pad.number))
            if terminal is None or layer not in terminal.layers:
                continue
            land = terminal.layers[layer]
            if not land.intersects(target[layer]):
                continue
            d = land.distance(Point(source.point))
            if d < best:
                destination, best = terminal, d
    if destination is None:
        return None, None, f"no {net_name} pad on {layer} beside {ref}.{number} to route to"
    pad_areas, _ = _junction_pad_areas(trial, model, destination)
    if not pad_areas:
        return None, None, "pad mask openings are not modelled"
    sites = junction_sites(
        trial,
        model,
        net_number,
        destination,
        source.point,
        rules,
        endpoint_layer=layer,
        allowed_layers=[layer],
        pad_areas=pad_areas,
    )

    # Issue #11071: every track the run slots a pour with is cleared by the
    # pair's fill threshold plus the spread margin, in the search and in the
    # check below alike: a strip exactly at the threshold is still dropped by
    # the fill on Board 03.  The land is the detector's own (a track under
    # same-net pad copper adds nothing to the pour's view).
    floor = pair.threshold + SPREAD_MARGIN_MM
    mover_key = _seg_key(mover)
    floors: dict[tuple, tuple[Any, str, float]] = {}
    for p in current:
        if mover_key not in (_seg_key(p.first), _seg_key(p.second)):
            continue
        other = p.second if _seg_key(p.first) == mover_key else p.first
        floors.setdefault(_seg_key(other), (_track_copper(other), layer, floor))
    pad_land = _same_net_land(trial, [layer], {layer: []})
    foreign: list[tuple[Any, Any, Any, Any]] = []
    seen: set[tuple] = set()
    for s in trial.segments:
        if s.layer != layer or s.net_number == net_number or _seg_key(s) in seen:
            continue
        seen.add(_seg_key(s))
        foreign.append(
            (s, _track_copper(s), LineString([s.start, s.end]), pad_land.get((layer, s.net_number)))
        )
    own_land = pad_land.get((layer, net_number))

    # The cut run's far end.  When exactly one same-net track met it there, that
    # track's end is held by the approach alone: KiCad joins a track end only
    # where another track's copper overlaps its cap, and reports it dangling
    # otherwise, so an approach that leaves it bare is not offered.
    far = mover.end if source.layers[layer].covers(Point(mover.start)) else mover.start
    held = [
        s
        for s in trial.segments
        if s.net_number == net_number
        and s.layer == layer
        and (_near(s.start, far) or _near(s.end, far))
    ]
    orphan = held[0] if len(held) == 1 else None
    if orphan is not None:
        # A far end on a same-net pad is held by that pad, not by the approach,
        # and so is one a same-net via meets: KiCad joins a track end and a via
        # when either one's anchor lies in the other's copper, so a via beside
        # the end holds it as well as one centred on it (Board 03, #11071).
        # Distances, not polygon buffers: a buffer's chords undershoot its radius
        # by an angle-dependent amount.  A through via's barrel is copper on every
        # layer between its endpoints, so the span test is not membership in
        # ``v.layers``.
        if (own_land is not None and own_land.covers(Point(far))) or any(
            v.net_number == net_number
            and via_spans_layer(v.layers, layer)
            and math.dist(v.position, far) <= max(v.size, orphan.width) / 2 + 1e-9
            for v in trial.vias
        ):
            orphan = None

    def search(site: tuple, digits: int, floored: bool) -> tuple[Any, list, bool]:
        """One approach to ``site``, the tracks it would run beside, and whether it strands ``orphan``."""
        goal = LinkTerminal(f"junction {layer}", site, {layer: Point(site)})
        attempt = replace(rules, slot_floors=tuple(floors.values())) if floored else rules
        route = route_link(
            trial,
            net_number,
            net_name,
            source,
            goal,
            attempt,
            model=model,
            allowed_layers=[layer],
            grid_anchor=site,
            grid_digits=digits,
        )
        if route is None or not route.segments or route.segments[-1][2:] != (*site, layer):
            return None, [], False
        # Commit the collapsed geometry (collinear runs and grid staircases
        # merged) when an exact re-check keeps it legal, as ``kct route-link``
        # does; otherwise keep the raw route.
        collapsed = collapse_link_route(route)
        if (
            collapsed.segments != route.segments
            and collapsed.segments
            and collapsed.segments[-1][2:] == (*site, layer)
            and route_clears_floors(collapsed, model, attempt)
        ):
            route = collapsed
        x, y, _x2, _y2, first = route.segments[0]
        if not source.layers.get(first, Point()).covers(Point((x, y))):
            return None, [], False  # must bond inside the pad, not beside it
        strands = orphan is not None and all(
            LineString([(x1, y1), (x2, y2)]).buffer(mover.width / 2).distance(Point(far))
            > orphan.width / 2 + _STRAND_MARGIN_MM
            for x1, y1, x2, y2, _ in route.segments
        )
        return (
            route,
            _alongside_runs(route.segments, mover.width, layer, own_land, foreign, floor),
            strands,
        )

    reached: set[tuple] = set()
    refereed = 0
    referee_reason = None
    beside_notes: list[str] = []
    slotted: list[tuple[str, float]] = []
    stranded = False
    for _dist, seg, raw in sites:
        # The junction as the 2-decimal route grid stores it.  A host end is
        # already that point once the board origin's float noise is rounded
        # off; snapping the raw end back in left the goal between grid cells
        # and silently cost the junction (Issue #11071).
        site = (round(raw[0], 2), round(raw[1], 2))
        digits = 2
        if not _holds(site, seg.start, seg.end, origin):
            digits = _JUNCTION_DIGITS
            site = _native_junction(raw, seg, origin)
        if not _holds(site, seg.start, seg.end, origin):
            continue
        floored = search(site, digits, True)
        for _ in range(_REROUTE_FLOOR_TRIES):
            if floored[0] is None or not floored[1]:
                break
            beside_notes.extend(f"{other.net_name} for {span:.2f} mm" for other, span in floored[1])
            met = [other for other, _span in floored[1] if _seg_key(other) not in floors]
            if not met:
                break
            for other in met:
                floors[_seg_key(other)] = (_track_copper(other), layer, floor)
            floored = search(site, digits, True)

        # The project rules alone are the second offer for a junction, searched
        # only when the floored approach is not taken: a pad wedged between the
        # slot track and its neighbours has no floor-legal cell to start from,
        # yet an oblique exit still fills the pour beside the track.  The
        # detector, the floor check and the referee judge it.
        def offers() -> Any:
            yield floored
            yield search(site, digits, False)

        for route, beside, strands in offers():
            if route is None:
                continue
            if beside:
                beside_notes.extend(f"{other.net_name} for {span:.2f} mm" for other, span in beside)
                continue
            if strands:
                stranded = True
                continue
            reached.add(site)
            added = _add_approach(trial, route.segments, mover)
            after = _slots(trial, clearances)
            if not _reduces_slots(current, after):
                trial.remove_segments(added)
                slotted.extend(_slotted(after, current, added, floors))
                continue
            score = _referee_score(referee, trial, (gap,))
            if score is not None and _no_worse(score, baseline):
                length = sum(math.hypot(x2 - x1, y2 - y1) for x1, y1, x2, y2, _ in route.segments)
                added = _add_approach(pcb, route.segments, mover)
                pcb.remove_segments([mover])
                return (
                    [(mover, added)],
                    score,
                    (
                        f"{net_name} approach to {ref}.{number} rerouted: {len(added)} segment(s), "
                        f"{length:.2f} mm, joined {net_name} copper at ({site[0]:.2f}, {site[1]:.2f})"
                    ),
                )
            trial.remove_segments(added)
            refereed += 1
            referee_reason = (
                _regressed_reason(score, baseline)
                if score is not None
                else "referee unavailable for candidate"
            )
            if refereed >= _REROUTE_REFEREE_TRIES:
                break
        if refereed >= _REROUTE_REFEREE_TRIES:
            break
    if referee_reason is not None:
        return None, None, referee_reason
    if reached:
        reason = f"no slot-free approach found (reached {len(reached)} of {len(sites)} offered)"
    elif sites and (beside_notes or stranded):
        reason = f"no approach clears the slot ({len(sites)} junction(s) offered)"
    elif sites:
        reason = f"no routable approach to the offered junctions ({len(sites)} tried)"
    else:
        reason = "no same-net track outside every pad to join"
    if beside_notes:
        reason += "; would run beside " + ", ".join(dict.fromkeys(beside_notes))
    if slotted:
        by_net: dict[str, float] = {}
        for other_net, at in slotted:
            by_net.setdefault(other_net, at)
        reason += "; would slot " + ", ".join(
            f"{other_net} ({at:.2f} mm)" for other_net, at in by_net.items()
        )
    if stranded:
        reason += f"; would leave the {net_name} track at ({far[0]:.2f}, {far[1]:.2f}) dangling"
    return None, None, reason


def cleanup_pour_slots(
    pcb: Any,
    netclass_clearances: PourSlotClearances | None = None,
    *,
    referee: Referee,
    pack: bool = False,
    movable_nets: set[str] | None = None,
) -> PourSlotCleanupResult:
    """Repair pour slots on movable nets, measuring the full board before and after each edit."""
    result = PourSlotCleanupResult()
    pairs = _slots(pcb, netclass_clearances)
    result.pairs_before = result.pairs_after = len(pairs)
    if not pairs:
        return result

    # An unclipped zone can support a checker advisory on an incomplete
    # board, but cannot prove that changing copper would restore a pour.
    from kicad_tools.analysis.layout_quality import board_material_geometry

    if board_material_geometry(pcb) is None:
        result.left_alone = len(pairs)
        result.left_alone_reasons = ["could not establish board material from Edge.Cuts"] * len(
            pairs
        )
        return result

    baseline = referee(pcb) if any(not p.unresolved_rules for p in pairs) else {}
    if baseline is None:
        result.refused_reason = "referee unavailable (kicad-cli could not run); no edits applied"
        return result
    baseline = dict(baseline)
    pads = _pad_positions(pcb)
    dead: set[tuple] = set()
    dead_buses: set[frozenset] = set()

    while True:
        current = _slots(pcb, netclass_clearances)
        pairs = [p for p in current if not p.unresolved_rules and _pair_key(p) not in dead]
        if not pairs:
            for p in current:
                if p.unresolved_rules:
                    result.left_alone += 1
                    result.left_alone_reasons.append(
                        f"unresolved clearance rules ({', '.join(p.unresolved_rules)})"
                    )
            break
        bus_step = False
        for runs, bus_pairs in _find_buses(pairs):
            bkey = frozenset(_seg_key(s) for s in runs)
            if bkey in dead_buses:
                continue
            bus_step = True
            gaps = tuple(PourSlotGap.of(p) for p in bus_pairs)
            done, why = _repitch_bus(pcb, runs, bus_pairs, pads, movable_nets)
            if done is not None:
                after = _slots(pcb, netclass_clearances)
                score = (
                    _referee_score(referee, pcb, gaps) if _reduces_slots(current, after) else None
                )
                if score is not None and _no_worse(score, baseline):
                    baseline = dict(score)
                    result.buses_repitched += 1
                    break
                _undo(pcb, done)
                why = (
                    _regressed_reason(score, baseline)
                    if score is not None
                    else "bus re-pitch did not reduce slots"
                )
            dead_buses.add(bkey)
            result.bus_reports.append(why or "bus not re-pitched")
            result.left_alone_reasons.append(why or "bus not re-pitched")
            break
        if bus_step:
            continue
        pair = pairs[0]
        resolved = False
        last_why = "no accepted edit (clearance or referee rejected it)"
        key = _pair_key(pair)
        a, b = pair.first, pair.second
        la = math.hypot(a.end[0] - a.start[0], a.end[1] - a.start[1])
        lb = math.hypot(b.end[0] - b.start[0], b.end[1] - b.start[1])
        mover_order = (b, a) if lb <= la else (a, b)  # move the shorter run first
        mover_nets = [
            s.net_name for s in mover_order if movable_nets is None or s.net_name in movable_nets
        ]
        if not mover_nets:
            last_why = "neither net selected for editing"
        reroute_reasons = []
        shift_rejection = None
        for mover_net in mover_nets:
            for kind in ("spread", "pack") if pack else ("spread",):
                # An undone attempt re-adds fresh segment objects, so look the
                # pair up again rather than holding stale references.
                cur = next(
                    (
                        p
                        for p in _slots(pcb, netclass_clearances)
                        if not p.unresolved_rules
                        and _pair_key(p) == key
                        and mover_net in (p.first.net_name, p.second.net_name)
                    ),
                    None,
                )
                if cur is None:
                    break
                gap = PourSlotGap.of(cur)
                mover, anchor = cur.first, cur.second
                if mover.net_name != mover_net:
                    mover, anchor = anchor, mover
                ux, uy = anchor.end[0] - anchor.start[0], anchor.end[1] - anchor.start[1]
                n = math.hypot(ux, uy)
                nx, ny = -uy / n, ux / n
                mx = (mover.start[0] + mover.end[0]) / 2 - anchor.start[0]
                my = (mover.start[1] + mover.end[1]) / 2 - anchor.start[1]
                sign = 1.0 if mx * nx + my * ny >= 0 else -1.0
                nx, ny = nx * sign, ny * sign  # points anchor -> mover
                shift = (
                    cur.threshold - cur.gap + SPREAD_MARGIN_MM
                    if kind == "spread"
                    else -(cur.gap - cur.clearance)
                )
                if abs(shift) < MIN_SHIFT_MM:
                    continue
                plan, why = _plan_shift(pcb, mover, nx * shift, ny * shift, pads)
                if why == "endpoint on a pad" and kind == "spread":
                    # Issue #11025: a shift would lift the run off its pad.
                    # Try a replacement approach from that pad instead.
                    done, score, note = _reroute_pad_run(
                        pcb, mover, cur, netclass_clearances, referee, baseline, current
                    )
                    if done is not None and score is not None:
                        baseline = dict(score)
                        result.rerouted += 1
                        result.reroute_reports.append(note or "")
                        resolved = True
                        break
                    if note is not None:
                        reroute_reasons.append(f"{mover_net}: {note}")
                if why:
                    last_why = why
                    continue
                if not _clear_of_others(pcb, plan, cur.clearance):
                    last_why = "no clear room for the shifted run"
                    continue
                done = _apply(pcb, plan)
                after = _slots(pcb, netclass_clearances)
                # A packing removes the strip on purpose, so no gap is meant to fill.
                score = (
                    _referee_score(referee, pcb, () if kind == "pack" else (gap,))
                    if _reduces_slots(current, after)
                    else None
                )
                if score is not None and _no_worse(score, baseline):
                    baseline = dict(score)
                    if kind == "spread":
                        result.spread += 1
                    else:
                        result.packed += 1
                    resolved = True
                    break
                _undo(pcb, done)
                if score is not None:
                    last_why = _regressed_reason(score, baseline)
                    shift_rejection = last_why
            if resolved:
                break
        if not resolved:
            dead.add(_pair_key(pair))
            result.left_alone += 1
            if reroute_reasons:
                last_why = "endpoint on a pad; reroute " + " / ".join(reroute_reasons)
                if shift_rejection:
                    # Issue #11094: the other run's shift was viable but refused
                    # on its counts; say so rather than drop it for the reroute.
                    last_why += f"; shift {shift_rejection}"
            result.left_alone_reasons.append(last_why)

    result.pairs_after = len(current)
    return result
