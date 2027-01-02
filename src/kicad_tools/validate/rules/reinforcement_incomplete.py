"""Buttress-wire reinforcement completeness DRC rule (Issue #8746).

Slice 4b of #8741. ``kct pcb reinforce`` (slices 1-3) places two anchor holes
per single-layer wire leg, opens the solder mask along the leg and records the
wire in ``<board>.reinforcement.json``. Nothing verified that the result is
buildable, and the manufacturing gate was passed by waiving ``via_dangling`` /
``path_ampacity`` findings "because the wire carries the current". This rule
checks the claim against the board geometry itself.

The rule is **active only when a current-paths file declared at least one
``reinforcement_eligible`` path**. For every leg of every such path (the copper
is re-derived from the board, never read back from the sidecar's own anchor
list, which would be circular) it verifies, per leg:

* **(a) anchors** -- exactly two anchors, one within the end window of each leg
  end. An anchor is a same-net via (or a through-hole pad that is not the
  copper the leg ends on) whose drill matches
  :func:`~kicad_tools.physics.wire_gauge.anchor_drill_for_awg` for the wire's
  gauge (from the sidecar, else 16 AWG). The end window is the distance from
  the leg end to the edge of the same-net copper it lands on, plus the end
  offset (:data:`~kicad_tools.pcb.reinforce.DEFAULT_END_OFFSET_MM`), plus the
  inward nudge allowance and the anchor's own radius.
* **(b) mask run** -- a continuous solder-mask opening (board-level ``gr_line``
  pieces on the leg's ``F.Mask``/``B.Mask``) covering the leg between the
  anchors, to :data:`MASK_TOLERANCE_MM`. A bent leg is the union of its pieces.
* **(c) anchor rings** -- every anchor via is mask-open on both sides (not
  tented).
* **(d) layer change** -- no layer change on the path through a via whose drill
  is smaller than the anchor drill (a wire stays on one layer; the current would
  leave it through the small via).

Plus **stray anchors**: anchor-sized vias on a reinforced net that are at no
leg end.

**Declared anchors** (Issue #11290). A path may declare
``reinforcement_anchors``: finished holes the project uses as the wire's
anchors in place of the generated slip-fit vias, each naming a component pad
(``ref``/``pad``) or a via (``at``) and the finished interval the supplier
holds it to (:class:`~kicad_tools.router.current_paths
.ReinforcementAnchorSpec`). The rule resolves every declaration against the
board (sub-check ``hole``) and, for one at a leg end, judges that interval
instead of the generated drill: the minimum finished hole must admit the bare
wire, the maximum must not exceed the wire by more than the allowed gap, the
board's nominal drill must lie inside the interval, the copper annulus left
at the maximum and the web to every other drill measured there must meet the
design rules, and no other drilled feature may coincide with it. A declared
anchor at an end supersedes the generated-anchor search there (a via or
drill-matching pad on the same spot is not counted a second time); a
declaration that does not resolve, is ambiguous, sits on another net or at
no leg end is reported, never silently skipped. The ``anchor rings`` check
judges a declared pad's mask sides like an anchor via's. A via can only be
declared under an explicit supplier agreement, which the sidecar parser
enforces. A sidecar without declarations is checked exactly as before.

Severity: a finding is an ``error`` when its net carries an ``ampacity`` /
``path_ampacity`` waiver whose reason matches :data:`REINFORCEMENT_REASON_RE`
(the waiver *claims* a wire carries the current, so the wire must be buildable),
otherwise a ``warning``. The rule's own findings are waivable through
``.kct_waivers.json`` like any other (a waived finding keeps its severity and
does not clear the manufacturing gate by default, ``waivers.py``).
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from kicad_tools.core.geometry import arc_length_of_nearest_point, cumulative_arc_lengths

from ..violations import DRCResults, DRCViolation
from .base import DRCRule

if TYPE_CHECKING:
    from kicad_tools.manufacturers import DesignRules
    from kicad_tools.router.current_paths import CurrentPathSpec, PathResolution
    from kicad_tools.schema.pcb import PCB, Pad, Segment, Via

#: Waiver ``rule`` ids whose waiver can claim "the wire carries the current".
AMPACITY_WAIVER_RULES = ("ampacity", "path_ampacity")

#: A waiver ``reason`` that cites reinforcement (case-insensitive ``search``).
REINFORCEMENT_REASON_RE = re.compile(r"reinforc|buttress|wire", re.IGNORECASE)

#: Mask-opening coverage tolerance (mm): both the sideways offset of a mask
#: ``gr_line`` from the leg centreline and the largest gap bridged between two
#: collinear pieces.
MASK_TOLERANCE_MM = 0.05

#: Drill match tolerance (mm) between a hole and the gauge's anchor drill.
DRILL_TOLERANCE_MM = 0.02

#: Sideways slack (mm), beyond the track half-width, for "this anchor is on the
#: leg" (anchors sit on the centreline; this absorbs file rounding).
ANCHOR_ON_LEG_SLACK_MM = 0.1

#: Extra slack (mm) on the end window for bends and file rounding.
END_WINDOW_SLACK_MM = 0.5

#: Fallback wire gauge when no sidecar record exists.
DEFAULT_AWG = 16

#: Two drilled features closer than this (centre to centre, mm) share a hole:
#: a declared anchor's drill function is ambiguous there (Issue #11290).
COINCIDENT_DRILL_TOL_MM = 0.05

#: Position tolerance (mm) between a declared anchor's sheet ``at`` and the via
#: it names (Issue #11290).
DECLARED_AT_TOL_MM = 0.05

# Sub-check ids, as named in each finding.
CHECK_ANCHORS = "a"
CHECK_MASK_RUN = "b"
CHECK_ANCHOR_RINGS = "c"
CHECK_LAYER_CHANGE = "d"
CHECK_STRAY = "stray"
#: A declared finished-hole anchor (Issue #11290): does not resolve, is
#: ambiguous, is at no leg end, or fails a physical check.
CHECK_DECLARED_HOLE = "hole"

_Point = tuple[float, float]


def _poly_total(poly: list[_Point]) -> float:
    """Total arc length of a polyline."""
    return sum(math.dist(a, b) for a, b in zip(poly, poly[1:], strict=False))


def _arc_along(poly: list[_Point], p: _Point) -> float:
    """Arc length of the polyline point nearest ``p``."""
    best_t, best_d, walked = 0.0, float("inf"), 0.0
    for (x0, y0), (x1, y1) in zip(poly, poly[1:], strict=False):
        dx, dy = x1 - x0, y1 - y0
        seg2 = dx * dx + dy * dy
        u = 0.0
        if seg2 > 1e-18:
            u = max(0.0, min(1.0, ((p[0] - x0) * dx + (p[1] - y0) * dy) / seg2))
        d = math.hypot(p[0] - (x0 + u * dx), p[1] - (y0 + u * dy))
        if d < best_d:
            best_d, best_t = d, walked + u * math.sqrt(seg2)
        walked += math.hypot(dx, dy)
    return best_t


def _poly_between(poly: list[_Point], t0: float, t1: float) -> list[_Point]:
    """The polyline between arc lengths ``t0 <= t1`` (interpolated ends)."""
    total = _poly_total(poly)
    t0, t1 = max(0.0, min(total, t0)), max(0.0, min(total, t1))
    if t1 - t0 <= 1e-9 or len(poly) < 2:
        return [poly[0], poly[-1]]
    out = [_point_at_arc_on(poly, t0)]
    walked = 0.0
    for (x0, y0), (x1, y1) in zip(poly, poly[1:], strict=False):
        walked += math.hypot(x1 - x0, y1 - y0)
        if t0 + 1e-9 < walked < t1 - 1e-9:
            out.append((x1, y1))
    out.append(_point_at_arc_on(poly, t1))
    return out


def _point_at_arc_on(poly: list[_Point], t: float) -> _Point:
    """Interpolate the point at arc length ``t`` along a polyline."""
    walked = 0.0
    for (x0, y0), (x1, y1) in zip(poly, poly[1:], strict=False):
        seg_len = math.hypot(x1 - x0, y1 - y0)
        if walked + seg_len >= t - 1e-9 and seg_len > 1e-12:
            frac = max(0.0, min(1.0, (t - walked) / seg_len))
            return (x0 + frac * (x1 - x0), y0 + frac * (y1 - y0))
        walked += seg_len
    return poly[-1]


def reinforcement_waived_nets(entries: Iterable[Any]) -> frozenset[str]:
    """Nets whose ampacity waiver cites reinforcement.

    ``entries`` are :class:`~kicad_tools.validate.rules.waivers.Waiver` objects
    (``Waivers.entries``). An entry counts when its ``rule`` is ``ampacity`` or
    ``path_ampacity`` **and** its ``reason`` matches
    :data:`REINFORCEMENT_REASON_RE`. Its nets are the entry's ``nets`` plus, for
    a keyed entry, the net field of the key (the same extraction
    ``export/manufacturing.py`` uses to drop waived ampacity floors).
    """
    nets: set[str] = set()
    for entry in entries:
        if entry.rule not in AMPACITY_WAIVER_RULES:
            continue
        if not REINFORCEMENT_REASON_RE.search(entry.reason or ""):
            continue
        nets.update(entry.nets)
        if entry.key:
            parts = entry.key.split("|")
            if len(parts) > 2:
                nets.update(n for n in parts[2].split(",") if n)
    return frozenset(nets)


@dataclass
class _Anchor:
    """A hole of the anchor drill lying on a leg."""

    pos: _Point
    arc: float
    via: Via | None  # None for a through-hole pad
    radius: float
    pad: Pad | None = None
    #: The project declaration this hole answers to (Issue #11290), else None
    #: for a generated anchor matched by drill.
    declared: Any = None
    #: Where the hole's finished diameter is held, for findings and records.
    hole_control: str = ""


@dataclass
class _DeclaredAnchor:
    """A project-declared anchor resolved against the board (Issue #11290).

    ``problem`` is set when the declaration does not identify one plated
    hole of its path's net; such a declaration anchors nothing and is
    reported once per net. ``pos`` is board-relative, like every anchor
    position in this rule.
    """

    spec: Any
    net: str = ""
    problem: str = ""
    pad: Pad | None = None
    via: Via | None = None
    pos: _Point = (0.0, 0.0)
    radius: float = 0.0
    drill: float = 0.0

    @property
    def resolved(self) -> bool:
        return not self.problem and (self.pad is not None or self.via is not None)

    @property
    def label(self) -> str:
        return str(self.spec.label())

    @property
    def kind(self) -> str:
        return "plated component pad" if self.pad is not None else "via"

    def control(self) -> str:
        """Where the finished diameter is held, for findings and records."""
        return str(self.spec.hole_control_source())


@dataclass
class _Leg:
    net: str
    layer: str
    points: list[_Point]
    width: float
    gauge: int
    cum: list[float] = field(default_factory=list)
    # ``--max-end-shift`` recorded in the sidecar for this leg (None = not recorded).
    max_end_shift_mm: float | None = None

    @property
    def total(self) -> float:
        return self.cum[-1]


@dataclass
class _WirePlan:
    """Declared-eligible paths split by how their wire is found (Issue #8886)."""

    resolved: dict[str, list[PathResolution]] = field(default_factory=dict)
    located: dict[str, dict[str, list[Segment]]] = field(default_factory=dict)
    row_barrels: dict[str, set[_Point]] = field(default_factory=dict)
    no_wire: list[PathResolution] = field(default_factory=list)
    skipped: list[PathResolution] = field(default_factory=list)


@dataclass(frozen=True)
class WiredLeg:
    """One wire leg this rule judged fully wired (Issue #9648).

    Emitted by :meth:`ReinforcementIncompleteRule.fully_wired_legs` for a leg
    whose complete per-leg check emitted no finding: two end anchors, a
    continuous mask opening between them and open anchor rings -- the same
    verdict :meth:`ReinforcementIncompleteRule.check` reports, so a consumer
    crediting the wire (``path_ampacity``) can never disagree with this rule
    rejecting it. ``points`` (board-relative, the frame of routed segments)
    is the leg's centreline polyline and ``width`` its widest copper -- the
    basis of the anchor-on-leg tolerance, reused for segment matching.

    ``anchor_arc`` is the ``(first, last)`` cumulative-arc range of the two
    anchor holes on ``points`` -- the stretch the wire is actually soldered
    over. The remainder of the polyline outside it (the hole-to-pad stub at
    each end) is bare copper a consumer must judge at copper width
    (Issue #9654). ``None`` when no anchor range is known; consumers then
    treat the whole polyline as wired.
    """

    net: str
    layer: str
    points: tuple[_Point, ...]
    width: float
    gauge: int
    anchor_arc: tuple[float, float] | None = None
    anchor_centers: tuple[_Point, _Point] | None = None  # physical, board-relative
    anchor_pad_ids: tuple[int, ...] = ()
    # The actual holes accepted by the per-leg check, in polyline order.
    anchors: tuple[_Anchor, ...] = field(default=(), compare=False)
    #: Where each accepted hole's finished diameter is held, in the same
    #: order as ``anchors`` (Issue #11290): a declared anchor's control and
    #: interval, or the generated drill a hole was matched by.
    anchor_hole_controls: tuple[str, ...] = ()


class ReinforcementIncompleteRule(DRCRule):
    """DRC rule verifying that reinforced runs are buildable (Issue #8746).

    Attributes:
        rule_id: ``"reinforcement_incomplete"``
    """

    rule_id = "reinforcement_incomplete"
    name = "Reinforcement Completeness"
    description = (
        "Verify each wire leg of a reinforcement-eligible current path has two end "
        "anchors, a continuous solder-mask opening, open anchor rings and no layer "
        "change through a via smaller than the anchor drill"
    )

    def __init__(
        self,
        specs: Sequence[CurrentPathSpec] | None = None,
        wires: Sequence[dict[str, Any]] | None = None,
        waived_nets: Iterable[str] | None = None,
        end_offset_mm: float | None = None,
        max_end_shift_mm: float | None = None,
    ) -> None:
        """Initialize the rule.

        Args:
            specs: Declared current paths. ``None``/empty makes the rule a
                clean no-op (it is active only with a current-paths file).
            wires: Records from ``<board>.reinforcement.json`` (sheet-absolute
                coordinates). Source of each leg's wire gauge and recorded
                ``max_end_shift_mm`` (which overrides ``max_end_shift_mm``).
            waived_nets: Nets carrying a reinforcement-citing ampacity waiver
                (see :func:`reinforcement_waived_nets`); their findings are
                errors, all others warnings.
            end_offset_mm: End offset; defaults to
                :data:`kicad_tools.pcb.reinforce.DEFAULT_END_OFFSET_MM`.
            max_end_shift_mm: The ``kct pcb reinforce --max-end-shift`` the
                board was reinforced with; ``None`` = the placer's default
                bound (:func:`kicad_tools.pcb.reinforce.end_shift_bound`).
        """
        self.specs = list(specs) if specs else []
        self.wires = [record for record in (wires or ()) if isinstance(record, dict)]
        self.wires.sort(key=lambda record: record.get("strategy") == "parallel")
        self.waived_nets = frozenset(waived_nets or ())
        self.end_offset_mm = end_offset_mm
        self.max_end_shift_mm = max_end_shift_mm

    # ------------------------------------------------------------------ API

    def check(self, pcb: PCB, design_rules: DesignRules) -> DRCResults:
        results = DRCResults()
        self._run(pcb, design_rules, results, collector=None)
        return results

    def fully_wired_legs(self, pcb: PCB, design_rules: DesignRules | None = None) -> list[WiredLeg]:
        """Legs on this board this rule judges fully wired (Issue #9648).

        Runs the same per-leg completeness check as :meth:`check` (its
        findings go to a scratch ``DRCResults`` that is discarded) and
        returns one :class:`WiredLeg` per leg that emitted no finding -- a
        wire with two end anchors, a continuous mask opening between them
        and open anchor rings. A leg reinforced by a parallel copy is not a
        wire (Issue #8916) and never appears; nor is an inner-layer leg (no
        solder mask, nothing to solder). Reuses the existing verdict instead
        of re-deriving one, so this can never disagree with :meth:`check`.
        A declared anchor (Issue #11290) that fails a physical check keeps
        its leg out of the result. ``design_rules`` judges its annulus and
        web; ``None`` applies ``kicad_tools.pcb.reinforce._FALLBACK_DESIGN_RULES``
        -- a deliberate conservative floor, not the board's profile
        (Issue #11341): ``min_annular_ring_mm`` 0.25 mm and
        ``min_hole_to_hole_mm`` 0.5 mm. The floor only withholds -- a leg a
        profile's looser ring credits may be absent here, never one a profile
        rejects. A caller holding the profile's rules passes them, as
        ``validate/checker.py`` and ``reinforcement_courtyard.py`` do; ``kct pcb
        reinforce --fitted-centerline`` has none and stays on the floor.
        """
        collector: list[WiredLeg] = []
        self._run(pcb, design_rules, DRCResults(), collector=collector)
        return collector

    def _run(
        self,
        pcb: PCB,
        design_rules: DesignRules | None,
        results: DRCResults,
        collector: list[WiredLeg] | None,
    ) -> None:
        if not self.specs or not any(s.reinforcement_eligible for s in self.specs):
            return

        from kicad_tools.pcb import reinforce as rf
        from kicad_tools.router.current_paths import reinforcement_path_resolutions

        origin: tuple[float, float] = getattr(pcb, "board_origin", None) or (0.0, 0.0)
        self._ox: float = origin[0]
        self._oy: float = origin[1]
        end_offset = (
            self.end_offset_mm if self.end_offset_mm is not None else rf.DEFAULT_END_OFFSET_MM
        )

        plan = self._plan(pcb, rf, reinforcement_path_resolutions(pcb, self.specs))
        for res in plan.no_wire:
            self._emit_no_wire(results, pcb, res)
        for res in plan.skipped:
            self._emit_skipped(results, pcb, res)
        # A skipped path's declared anchors still name holes or fail to: a
        # declaration that does not resolve is reported, never dropped with
        # the path (Issue #11290). Nets checked below report their own.
        checked = set(plan.resolved) | set(plan.located)
        reported: set[str] = set()
        for res in plan.skipped:
            net = res.spec.net_name
            if net in checked or net in reported or not res.spec.reinforcement_anchors:
                continue
            reported.add(net)
            self._emit_declaration_problems(
                results, net, "", self._on_path(pcb, res), self._declared_anchors(pcb, net)
            )
        for net in sorted(checked):
            self._check_net(
                pcb,
                rf,
                net,
                plan.resolved.get(net, []),
                end_offset,
                results,
                located=plan.located.get(net),
                row_barrels=plan.row_barrels.get(net),
                collector=collector,
                design_rules=design_rules,
            )

    # ------------------------------------------- wire location (Issue #8886)

    def _plan(self, pcb: PCB, rf: Any, partition: Any) -> _WirePlan:
        """Split declared-eligible paths into checkable and non-checkable.

        A path that resolved ``ok`` is checked from its resolved segments, as
        before. A declared-eligible path that did not resolve (ambiguous
        parallel/loop copper, or no continuous path) cannot be located from
        the current split, but the *wire* does not need one: it is where the
        solder-mask strip and the anchor holes are. Such a path is located
        from the board geometry (:meth:`_locate_wire`).
        """
        plan = _WirePlan()
        tracks, placement = rf._reinforcement_tracks(list(pcb.segments), partition)
        for res in placement:
            if res.ok:
                plan.resolved.setdefault(res.spec.net_name, []).append(res)
            elif res.row_barrels:
                plan.row_barrels.setdefault(res.spec.net_name, set()).update(res.row_barrels)
        for res in partition.unresolved:
            if not res.spec.reinforcement_eligible:
                continue
            net = res.spec.net_name
            if net in plan.located:
                continue
            if res.source is None or res.sink is None:
                # An endpoint pad is missing or moved off the net: the
                # declaration itself is stale, so say so rather than check.
                plan.skipped.append(res)
                continue
            taken = {id(s) for r in plan.resolved.get(net, []) for s in r.covered_segments}
            located, any_strip, any_anchor = self._locate_wire(pcb, rf, net, taken, tracks)
            if located:
                plan.located[net] = located
            elif not any_strip and not any_anchor:
                plan.no_wire.append(res)
            else:
                plan.skipped.append(res)
        # A net located once covers every unresolved spec on it.
        plan.skipped = [
            r
            for r in plan.skipped
            if r.source is None or r.sink is None or r.spec.net_name not in plan.located
        ]
        plan.no_wire = [r for r in plan.no_wire if r.spec.net_name not in plan.located]
        return plan

    def _locate_wire(
        self, pcb: PCB, rf: Any, net: str, taken: set[int], tracks: list[Segment]
    ) -> tuple[dict[str, list[Segment]], bool, bool]:
        """Locate the wire copper of ``net`` from its mask strips and anchors.

        Returns ``(segments by layer, any mask strip on the net, any anchor
        hole on the net)``. A same-net segment is wire copper when a mask-layer
        ``gr_line`` of its side lies along it (within :data:`MASK_TOLERANCE_MM`,
        overlapping it). Copper a resolved path already owns is excluded.
        """
        from kicad_tools.core.geometry import rotate_pad_offset
        from kicad_tools.physics.wire_gauge import anchor_drill_for_awg

        netobj = pcb.get_net_by_name(net)
        if netobj is None:
            return {}, False, False
        net_number = netobj.number
        mask_lines: dict[str, list[tuple[_Point, _Point]]] = {}
        for g in pcb.graphic_lines:
            if g.layer in ("F.Mask", "B.Mask"):
                mask_lines.setdefault(g.layer, []).append(
                    (
                        (g.start[0] - self._ox, g.start[1] - self._oy),
                        (g.end[0] - self._ox, g.end[1] - self._oy),
                    )
                )
        located: dict[str, list[Segment]] = {}
        any_strip = False
        for seg in tracks:
            if seg.net_number != net_number or id(seg) in taken or rf._seg_length(seg) <= 1e-9:
                continue
            mask_layer = rf.MASK_LAYER_FOR_COPPER.get(seg.layer)
            if mask_layer is None:
                continue
            if any(
                self._strip_along(seg.start, seg.end, a, b)
                for a, b in mask_lines.get(mask_layer, [])
            ):
                any_strip = True
                located.setdefault(seg.layer, []).append(seg)
        drill = anchor_drill_for_awg(self._net_gauge(net))
        holes = self._anchor_holes(pcb, net_number, rotate_pad_offset)
        any_anchor = any(
            abs(v.drill - drill) <= DRILL_TOLERANCE_MM for v, _ in holes["vias"]
        ) or any(abs(p.drill - drill) <= DRILL_TOLERANCE_MM for p, _, _ in holes["pads"])
        # A declared anchor (Issue #11290) is a wire hole too, whatever its drill.
        any_anchor = any_anchor or any(d.resolved for d in self._declared_anchors(pcb, net))
        return located, any_strip, any_anchor

    @staticmethod
    def _strip_along(s0: _Point, s1: _Point, a: _Point, b: _Point) -> bool:
        """True when strip ``a``-``b`` lies along segment ``s0``-``s1`` and overlaps it."""
        length = math.dist(s0, s1)
        if length <= 1e-9:
            return False
        ux, uy = (s1[0] - s0[0]) / length, (s1[1] - s0[1]) / length
        lo: list[float] = []
        for p in (a, b):
            rx, ry = p[0] - s0[0], p[1] - s0[1]
            if abs(rx * uy - ry * ux) > MASK_TOLERANCE_MM:
                return False
            lo.append(rx * ux + ry * uy)
        t0, t1 = min(lo), max(lo)
        return min(t1, length) - max(t0, 0.0) > MASK_TOLERANCE_MM

    def _emit_no_wire(self, results: DRCResults, pcb: PCB, res: PathResolution) -> None:
        net = res.spec.net_name
        where = self._on_path(pcb, res)
        results.add(
            DRCViolation(
                rule_id=self.rule_id,
                severity=self._severity(net),
                message=(
                    f"Reinforcement incomplete [no_wire] net {net!r}: current path "
                    f"{res.spec.name!r} is declared reinforcement_eligible but no wire is "
                    "present (no anchor holes and no solder-mask opening on the net); "
                    "remove the declaration if this is intentionally doubled copper"
                ),
                location=where,
                layer="",
                items=(net, f"no_wire@{res.spec.name}"),
                nets=(net,),
            )
        )

    def _emit_skipped(self, results: DRCResults, pcb: PCB, res: PathResolution) -> None:
        from kicad_tools.router.current_paths import describe_witness

        net = res.spec.net_name
        # ``reason`` is coordinate-free; the witness is quoted at the sheet
        # position, like every other coordinate in this rule's text (#8928).
        reason = res.reason + describe_witness(res.witness, (self._ox, self._oy))
        results.add(
            DRCViolation(
                rule_id=self.rule_id,
                severity="warning",
                message=(
                    f"Reinforcement not checked [skipped] net {net!r}: current path "
                    f"{res.spec.name!r} (declared reinforcement_eligible) is {res.status}"
                    + (f" ({reason})" if reason else "")
                    + "; its anchors and mask openings were not verified"
                ),
                location=self._on_path(pcb, res),
                layer="",
                items=(net, f"skipped@{res.spec.name}"),
                nets=(net,),
            )
        )

    def _on_path(self, pcb: PCB, res: PathResolution) -> _Point:
        """A point on the path in board-relative coordinates, rounded to 3 dp.

        The resolved source/sink pad when there is one, else the start of the
        net's first routed segment; board-relative ``(0, 0)`` -- which
        absolutizes to the board origin -- only for a net with no copper.

        This is a ``DRCViolation.location`` value, so it must NOT absolutize:
        :meth:`~kicad_tools.validate.checker.DRCChecker._absolutize` adds
        ``board_origin`` back exactly once for every rule-backed ``check_*``.
        Calling :meth:`_abs` here shifted ``[no_wire]`` / ``[skipped]``
        locations by one origin too many (Issue #8912). Use :meth:`_fmt` --
        which does absolutize -- for message text instead.
        """
        end = res.source or res.sink
        if end is not None:
            pt: _Point = end.position
        else:
            net = pcb.get_net_by_name(res.spec.net_name)
            seg = next((sg for sg in pcb.segments if net and sg.net_number == net.number), None)
            if seg is None:
                return (0.0, 0.0)
            pt = seg.start
        return (round(pt[0], 3), round(pt[1], 3))

    # ------------------------------------------------------------- per net

    def _severity(self, net: str) -> str:
        return "error" if net in self.waived_nets else "warning"

    def _abs(self, p: _Point) -> _Point:
        return (p[0] + self._ox, p[1] + self._oy)

    def _fmt(self, p: _Point) -> str:
        x, y = self._abs(p)
        return f"({x:.3f}, {y:.3f})"

    def _emit(
        self,
        results: DRCResults,
        net: str,
        layer: str,
        check: str,
        where: _Point,
        leg_desc: str,
        what: str,
        actual: float | None = None,
        required: float | None = None,
    ) -> None:
        results.add(
            DRCViolation(
                rule_id=self.rule_id,
                severity=self._severity(net),
                message=(
                    f"Reinforcement incomplete [{check}] net {net!r} on {layer}, "
                    f"{leg_desc} at {self._fmt(where)}: {what}"
                ),
                location=where,
                layer=layer,
                actual_value=actual,
                required_value=required,
                items=(net, f"{check}@{self._fmt(where)}"),
                nets=(net,),
            )
        )

    def _recorded_end_shift(self, net: str, layer: str, points: list[_Point]) -> float | None:
        """``max_end_shift_mm`` the sidecar recorded for this exact leg, else None."""
        ends = [self._abs(points[0]), self._abs(points[-1])]
        for w in self.wires:
            try:
                if w["net"] != net or w["layer"] != layer:
                    continue
                raw = w.get("max_end_shift_mm")
                if raw is None:
                    continue
                bound = float(raw)
                ws = (w["leg_start"]["x"], w["leg_start"]["y"])
                we = (w["leg_end"]["x"], w["leg_end"]["y"])
            except (KeyError, TypeError, ValueError, AttributeError):
                continue
            if not math.isfinite(bound) or bound < 0:
                continue
            for a, b in ((ws, we), (we, ws)):
                if math.dist(a, ends[0]) < 0.05 and math.dist(b, ends[1]) < 0.05:
                    return bound
        return None

    @staticmethod
    def _matches_ends(actual: list[_Point], recorded: Any) -> bool:
        """Compare two sheet-coordinate endpoints, allowing reversed runs."""
        try:
            ends = [(float(p["x"]), float(p["y"])) for p in recorded]
        except (KeyError, ValueError, TypeError):
            return False
        return len(ends) == 2 and any(
            all(
                math.dist(p, q) <= ANCHOR_ON_LEG_SLACK_MM
                for p, q in zip(actual, order, strict=True)
            )
            for order in (ends, ends[::-1])
        )

    def _wire_evidence(self, pcb: PCB, leg: _Leg) -> tuple[bool, list[_Point]]:
        """Find assembly records or mask strips on this leg and their physical ends."""
        from kicad_tools.pcb.reinforce import MASK_LAYER_FOR_COPPER

        ends: list[_Point] = []
        recorded = False
        leg_ends = [self._abs(leg.points[0]), self._abs(leg.points[-1])]
        for record in self.wires:
            if not isinstance(record, dict) or (
                record.get("net") != leg.net
                or record.get("layer") != leg.layer
                or record.get("strategy", "wire") != "wire"
                or record.get("status") not in ("partial", "full", "adopted")
            ):
                continue
            matches_leg = self._matches_ends(
                leg_ends, [record.get("leg_start"), record.get("leg_end")]
            )
            record_ends = []
            for anchor in record.get("anchors") or ():
                try:
                    pos = (float(anchor["x"]) - self._ox, float(anchor["y"]) - self._oy)
                except (TypeError, ValueError, KeyError):
                    continue
                if (
                    self._dist_to_polyline(leg.points, pos)
                    <= leg.width / 2 + ANCHOR_ON_LEG_SLACK_MM
                ):
                    record_ends.append(pos)
            if matches_leg or len(record_ends) == 2:
                recorded = True
                ends.extend(record_ends)
        mask = MASK_LAYER_FOR_COPPER.get(leg.layer)
        for line in pcb.graphic_lines:
            if line.layer != mask:
                continue
            a, b = ((p[0] - self._ox, p[1] - self._oy) for p in (line.start, line.end))
            if any(
                self._strip_along(p, q, a, b)
                for p, q in zip(leg.points, leg.points[1:], strict=False)
            ):
                ends.extend((a, b))
        return recorded or bool(ends), ends

    @staticmethod
    def _at_wire_end(p: _Point, ends: list[_Point]) -> bool:
        return any(math.dist(p, end) <= ANCHOR_ON_LEG_SLACK_MM for end in ends)

    def _parallel_reinforced(self, pcb: PCB, leg: _Leg) -> bool:
        """True when a placed parallel-copy record covers ``leg`` (Issue #8916).

        The record is not taken on trust: the leg must lie on the recorded
        polyline, on the record's leg layer or copy layer, AND the copy layer
        must carry same-net copper along the span the record promises the
        copy -- the recorded copy segments' extent, or, when every piece was
        already on the board and none was recorded (a leg doubled by hand,
        issue #8951), the whole polyline -- AND so must the original leg
        (each piece of the recorded polyline on the record's leg layer).
        Coverage along the length, not just the recorded pieces' endpoints,
        also bites when an unrecorded piece of the copy goes missing. A wire
        leg, a refused copy, or a copy or original someone deleted is checked
        as a wire as before.
        """
        from kicad_tools.pcb.reinforcement_sidecar import is_parallel

        tol = leg.width / 2.0 + ANCHOR_ON_LEG_SLACK_MM
        for w in self.wires:
            try:
                if w.get("net") != leg.net or not is_parallel(w):
                    continue
                if w.get("copy_status") != "placed" or leg.layer not in (
                    w["layer"],
                    w["copy_layer"],
                ):
                    continue
                poly = [(p["x"] - self._ox, p["y"] - self._oy) for p in w["polyline"]]
                copy_layer = w["copy_layer"]
                recs = [
                    (
                        (r["start"]["x"] - self._ox, r["start"]["y"] - self._oy),
                        (r["end"]["x"] - self._ox, r["end"]["y"] - self._oy),
                    )
                    for r in w.get("copy_segments") or []
                ]
            except (KeyError, TypeError, AttributeError):
                continue
            if len(poly) < 2:
                continue
            if any(self._dist_to_polyline(poly, p) > tol for p in leg.points):
                continue
            netobj = pcb.get_net_by_name(leg.net)

            def board_on(layer: str, _netobj=netobj) -> list[tuple[_Point, _Point]]:
                return [
                    (s.start, s.end)
                    for s in pcb.segments
                    if s.layer == layer
                    and (
                        s.net_name == leg.net
                        or (_netobj is not None and s.net_number == _netobj.number)
                    )
                ]

            # Where the copy must cover the polyline: the recorded segments'
            # extent when some were written this pass -- a copy whose ends
            # are tied by stitching vias deliberately stops short of the
            # vertices -- else the whole polyline, the only promise there is
            # when every piece predates the tool (an empty ``copy_segments``).
            total = _poly_total(poly)
            arcs = [_arc_along(poly, q) for rec in recs for q in rec]
            t0, t1 = (min(arcs), max(arcs)) if arcs else (0.0, total)
            if t1 - t0 <= 1e-9:
                t0, t1 = 0.0, total
            span = _poly_between(poly, t0, t1)
            copy_present = self._polyline_covered(span, board_on(copy_layer))
            # The original leg it doubles must still be there too: the
            # recorded polyline covered by same-net copper on the record's leg
            # layer along its length. A lone copy whose original was deleted is
            # a plain leg again.
            if copy_present and self._polyline_covered(poly, board_on(w["layer"])):
                return True
        return False

    @staticmethod
    def _polyline_covered(poly: list[_Point], lines: list[tuple[_Point, _Point]]) -> bool:
        """True when every point along ``poly`` (sampled 0.5 mm) lies on one of ``lines``."""
        if not lines:
            return False
        for (x0, y0), (x1, y1) in zip(poly, poly[1:], strict=False):
            n = max(1, math.ceil(math.hypot(x1 - x0, y1 - y0) / 0.5))
            for k in range(n + 1):
                p = (x0 + (x1 - x0) * k / n, y0 + (y1 - y0) * k / n)
                if all(
                    ReinforcementIncompleteRule._dist_to_polyline([a, b], p) > 0.05
                    for a, b in lines
                ):
                    return False
        return True

    def _gauge(self, net: str, layer: str, points: list[_Point]) -> int:
        """Wire gauge from the sidecar: end-point match, else net+layer, else 16."""
        ends = [self._abs(points[0]), self._abs(points[-1])]
        fallback: int | None = None
        for w in self.wires:
            try:
                if w["net"] != net or w["layer"] != layer:
                    continue
                awg = int(w["wire_gauge_awg"])
                ws = (w["leg_start"]["x"], w["leg_start"]["y"])
                we = (w["leg_end"]["x"], w["leg_end"]["y"])
            except (KeyError, TypeError, ValueError):
                continue
            fallback = awg if fallback is None else fallback
            for a, b in ((ws, we), (we, ws)):
                if math.dist(a, ends[0]) < 0.05 and math.dist(b, ends[1]) < 0.05:
                    return awg
        return fallback if fallback is not None else self._net_gauge(net)

    def _recorded_run_ends(self, net: str, layer: str) -> tuple[_Point, _Point] | None:
        """Identify one installed wire for this layer. Its mask and anchors are checked on the board."""
        from kicad_tools.pcb.reinforcement_sidecar import is_parallel

        records = [w for w in self.wires if w.get("net") == net and w.get("layer") == layer]
        if (
            len(records) != 1
            or is_parallel(records[0])
            or records[0].get("kind") not in ("run", "trunk")
        ):
            return None
        wire = records[0]
        try:
            start, end = wire["leg_start"], wire["leg_end"]
            return (
                (float(start["x"]) - self._ox, float(start["y"]) - self._oy),
                (float(end["x"]) - self._ox, float(end["y"]) - self._oy),
            )
        except (KeyError, ValueError, TypeError):
            return None

    def _net_gauge(self, net: str) -> int:
        """Use the recorded gauge for a net when there is no matching leg."""
        for w in self.wires:
            if isinstance(w, dict) and w.get("net") == net and "wire_gauge_awg" in w:
                try:
                    return int(w["wire_gauge_awg"])
                except (TypeError, ValueError):
                    break
        return DEFAULT_AWG

    def _check_net(
        self,
        pcb: PCB,
        rf: Any,
        net: str,
        resolutions: list[PathResolution],
        end_offset: float,
        results: DRCResults,
        located: dict[str, list[Segment]] | None = None,
        row_barrels: set[_Point] | None = None,
        collector: list[WiredLeg] | None = None,
        include_parallel_wires: bool = False,
        design_rules: DesignRules | None = None,
    ) -> None:
        from kicad_tools.core.geometry import rotate_pad_offset
        from kicad_tools.physics.wire_gauge import anchor_drill_for_awg

        from .silkscreen import _via_is_tented

        # A declared anchor's annulus and web are judged against the design
        # rules; without a profile, against the placer's fab-typical fallback
        # (the same floor ``kct pcb reinforce`` falls back to).
        rules = design_rules if design_rules is not None else rf._FALLBACK_DESIGN_RULES

        # --- eligible copper, by layer (deduplicated across specs) ---------
        seen: set[int] = set()
        by_layer: dict[str, list[Segment]] = {}
        for layer, segs in (located or {}).items():
            for seg in segs:
                seen.add(id(seg))
                by_layer.setdefault(layer, []).append(seg)
        for res in resolutions:
            for seg in res.covered_segments:
                if id(seg) in seen or rf._seg_length(seg) <= 1e-9:
                    continue
                seen.add(id(seg))
                by_layer.setdefault(seg.layer, []).append(seg)
        net_number = next((s.net_number for segs in by_layer.values() for s in segs), None)
        if net_number is None:
            return

        # --- declared anchors (Issue #11290) ---------------------------------
        declared = self._declared_anchors(pcb, net)
        claimed_declared: set[int] = set()

        # --- layer-change vias belong to the path, not to the anchors ------
        change_vias = list(row_barrels or ())
        changes: dict[tuple[float, float], Any] = {}
        for res in resolutions:
            for change in res.layer_changes:
                change_vias.extend(v[0] for v in change.vias)
            # (d) judges only series layer changes: a stitching via inside
            # doubled copper is not where the current leaves a layer (#8916).
            for change in res.series_layer_changes:
                changes.setdefault(
                    (round(change.position[0], 3), round(change.position[1], 3)), change
                )

        def is_change_via(p: _Point) -> bool:
            return any(math.dist(p, q) < 0.05 for q in change_vias)

        # --- legs -----------------------------------------------------------
        original_ids: dict[int, int] = {}
        legs: list[_Leg] = []
        for layer in sorted(by_layer):
            spans = by_layer[layer]
            if resolutions:
                spans = rf._declared_leg_spans(spans, resolutions, {})
            unhandled: dict[str, _Point] = {}
            for cand in rf._derive_legs(
                spans, layer, original_ids, recorded_ends=self._recorded_run_ends(net, layer)
            ):
                if cand.status is not None:
                    unhandled.setdefault(cand.reason, cand.run[0].start)
                    continue
                pts = rf._run_points(cand.run)
                width = max((s.width for s in cand.run), default=0.0)
                leg = _Leg(net, layer, pts, width, self._gauge(net, layer, pts))
                leg.cum = cumulative_arc_lengths(pts)
                leg.max_end_shift_mm = self._recorded_end_shift(net, layer, pts)
                legs.append(leg)
            for reason, position in unhandled.items():
                self._emit(results, net, layer, "skipped", position, "wire layout", reason)

        net_gauge = legs[0].gauge if legs else self._net_gauge(net)
        # --- candidate anchor holes on this net -----------------------------
        holes_for = self._anchor_holes(pcb, net_number, rotate_pad_offset)

        # --- declared anchors that name no hole of this net (Issue #11290) --
        self._emit_declaration_problems(
            results,
            net,
            next(iter(sorted(by_layer))),
            legs[0].points[0] if legs else (0.0, 0.0),
            declared,
        )

        claimed: set[int] = set()
        drills_seen: set[float] = set()
        for leg in legs:
            parallel = self._parallel_reinforced(pcb, leg)
            # Ampacity accounts for parallel copper separately. Courtyard
            # clearance and assembly completeness also inspect a coexisting wire.
            if parallel and collector is not None and not include_parallel_wires:
                continue
            evidence, wire_ends = self._wire_evidence(pcb, leg)
            if parallel and not evidence:
                continue

            def exclude_via(p: _Point) -> bool:
                return is_change_via(p) and not self._at_wire_end(p, wire_ends)

            drill = anchor_drill_for_awg(leg.gauge)
            drills_seen.add(round(drill, 4))
            leg_results = results if collector is None else DRCResults()
            outcome = self._check_leg(
                pcb,
                rf,
                leg,
                drill,
                holes_for,
                exclude_via,
                end_offset,
                claimed,
                leg_results,
                _via_is_tented,
                rules=rules,
                declared=declared,
                claimed_declared=claimed_declared,
            )
            if collector is not None and outcome and not leg_results.violations:
                collector.append(
                    WiredLeg(
                        net=leg.net,
                        layer=leg.layer,
                        points=tuple(leg.points),
                        width=leg.width,
                        gauge=leg.gauge,
                        anchor_arc=(outcome[0].arc, outcome[1].arc),
                        anchors=outcome,
                        anchor_centers=(outcome[0].pos, outcome[1].pos),
                        anchor_pad_ids=tuple(id(a.pad) for a in outcome if a.pad is not None),
                        anchor_hole_controls=tuple(a.hole_control for a in outcome),
                    )
                )

        # --- declared anchors that anchor nothing (Issue #11290) ------------
        net_layer = next(iter(sorted(by_layer)))
        for d in declared:
            if d.problem or id(d.pad if d.pad is not None else d.via) in claimed_declared:
                continue
            self._emit(
                results,
                net,
                net_layer,
                CHECK_DECLARED_HOLE,
                d.pos,
                "no leg end",
                f"declared anchor {d.label} ({d.kind} at {self._fmt(d.pos)}) is on the net "
                f"but at no end of its wire legs ({d.control()}); it anchors nothing"
                + self._declared_values(d),
            )
        # --- (d) layer change through a via smaller than the anchor drill ---
        for change in sorted(changes.values(), key=lambda c: c.position):
            drill = anchor_drill_for_awg(net_gauge)
            if change.drill < drill - DRILL_TOLERANCE_MM:
                self._emit(
                    results,
                    net,
                    change.from_layer,
                    CHECK_LAYER_CHANGE,
                    change.position,
                    f"layer change {change.from_layer} -> {change.to_layer}",
                    f"the path changes layer through a {change.drill:.3f} mm drill via, "
                    f"smaller than the {drill:.3f} mm anchor drill of a {net_gauge} AWG wire "
                    "(a wire stays on one layer: split it into two wires or re-route)",
                    actual=change.drill,
                    required=drill,
                )

        # --- stray anchors ---------------------------------------------------
        for drill in sorted(drills_seen):
            for idx, (via, pos) in enumerate(holes_for["vias"]):
                if abs(via.drill - drill) > DRILL_TOLERANCE_MM or id(via) in claimed:
                    continue
                if is_change_via(pos):
                    continue
                claimed.add(id(via))
                self._emit(
                    results,
                    net,
                    "F.Cu",
                    CHECK_STRAY,
                    pos,
                    "no leg end",
                    f"anchor-sized via (drill {via.drill:.3f} mm) is not at any wire leg end",
                    actual=via.drill,
                    required=drill,
                )

    # ------------------------------------------------------- anchor holes

    @staticmethod
    def _anchor_holes(pcb: PCB, net_number: int, rotate_pad_offset: Any) -> dict[str, list]:
        vias = [(v, v.position) for v in pcb.vias if v.net_number == net_number]
        pads = []
        for fp in pcb.footprints:
            for pad in fp.pads:
                if pad.net_number != net_number or pad.type != "thru_hole" or pad.drill <= 0:
                    continue
                off = rotate_pad_offset(pad.position[0], pad.position[1], fp.rotation)
                try:
                    radius = max(float(pad.size[0]), float(pad.size[1])) / 2.0
                except (TypeError, ValueError, IndexError):
                    radius = 0.0
                pads.append((pad, (fp.position[0] + off[0], fp.position[1] + off[1]), radius))
        return {"vias": vias, "pads": pads}

    # ----------------------------------------------------- declared anchors

    def _emit_declaration_problems(
        self,
        results: DRCResults,
        net: str,
        layer: str,
        where: _Point,
        declared: list[_DeclaredAnchor],
    ) -> None:
        """Report every declaration of ``net`` that names no single hole of it."""
        for d in declared:
            if not d.problem:
                continue
            self._emit(
                results,
                net,
                layer,
                CHECK_DECLARED_HOLE,
                where,
                "declaration",
                f"declared anchor {d.label} ({d.control()}) {d.problem}" + self._declared_values(d),
            )

    def _declared_anchors(self, pcb: PCB, net: str) -> list[_DeclaredAnchor]:
        """Resolve every declared anchor of ``net``'s specs against the board.

        A declaration names a component pad by ``ref``/``pad`` or a via by its
        sheet position; it resolves only to exactly one plated hole of the
        path's net, and whatever else is found is recorded as ``problem``
        (Issue #11290). Resolved declarations that name the same hole twice
        are made ambiguous here too, so no consumer has to re-check.
        """
        from kicad_tools.core.geometry import rotate_pad_offset

        netobj = pcb.get_net_by_name(net)
        net_number = netobj.number if netobj is not None else -1
        out: list[_DeclaredAnchor] = []
        for spec in self.specs:
            if spec.net_name != net or not spec.reinforcement_eligible:
                continue
            for decl in spec.reinforcement_anchors:
                d = _DeclaredAnchor(decl, net)
                if decl.is_via:
                    assert decl.at is not None
                    target = (decl.at[0] - self._ox, decl.at[1] - self._oy)
                    hits = [
                        v
                        for v in pcb.vias
                        if v.net_number == net_number
                        and math.dist(v.position, target) <= DECLARED_AT_TOL_MM
                    ]
                    if not hits:
                        d.problem = f"names no via of net {net!r} at {self._fmt(target)}"
                    elif len(hits) > 1:
                        d.problem = (
                            f"is ambiguous: {len(hits)} vias of net {net!r} lie at "
                            f"{self._fmt(target)}"
                        )
                    else:
                        v = hits[0]
                        d.via, d.pos, d.radius, d.drill = v, v.position, v.size / 2.0, v.drill
                else:
                    pad_hits = [
                        (fp, pad)
                        for fp in pcb.footprints
                        for pad in fp.pads
                        if fp.reference == decl.ref and pad.number == decl.pad
                    ]
                    if not pad_hits:
                        d.problem = (
                            f"is not on the board (no pad {decl.pad!r} of footprint {decl.ref!r})"
                        )
                    elif len(pad_hits) > 1:
                        d.problem = f"is ambiguous: {len(pad_hits)} pads are {decl.label()}"
                    else:
                        fp, pad = pad_hits[0]
                        if pad.type != "thru_hole":
                            d.problem = (
                                f"is not a plated through-hole (pad {decl.label()} is {pad.type})"
                            )
                        elif pad.drill <= 0:
                            d.problem = f"has no drill (pad {decl.label()})"
                        elif netobj is None or pad.net_number != net_number:
                            d.problem = f"is on net {pad.net_name!r}, not the path's net {net!r}"
                        else:
                            off = rotate_pad_offset(pad.position[0], pad.position[1], fp.rotation)
                            d.pad = pad
                            d.pos = (fp.position[0] + off[0], fp.position[1] + off[1])
                            try:
                                d.radius = min(float(pad.size[0]), float(pad.size[1])) / 2.0
                            except (TypeError, ValueError, IndexError):
                                d.radius = 0.0
                            d.drill = pad.drill
                out.append(d)
        self._declare_ambiguous(out)
        return out

    @staticmethod
    def _declare_ambiguous(declared: list[_DeclaredAnchor]) -> None:
        """Mark resolved declarations that name one hole more than once."""
        groups: dict[int, list[_DeclaredAnchor]] = {}
        for d in declared:
            if d.resolved:
                groups.setdefault(id(d.pad if d.pad is not None else d.via), []).append(d)
        for group in groups.values():
            if len(group) > 1:
                for d in group:
                    d.problem = "is declared more than once"

    def _declared_values(self, d: Any) -> str:
        """The hole control and the values each comparison used (Issue #11290)."""
        spec = d.spec
        out = (
            f" [{d.control()}; declared finished interval "
            f"{spec.finished_hole_min_mm:.3f}-{spec.finished_hole_max_mm:.3f} mm"
        )
        if d.drill:
            out += f"; nominal drill {d.drill:.3f} mm"
        return out + "]"

    @staticmethod
    def _board_drills(pcb: PCB) -> list[tuple[float, float, float, str, Any]]:
        """Every drilled feature on the board: ``(x, y, drill, kind, feature)``."""
        from kicad_tools.core.geometry import rotate_pad_offset

        out: list[tuple[float, float, float, str, Any]] = [
            (v.position[0], v.position[1], v.drill, "via", v) for v in pcb.vias if v.drill > 0
        ]
        for fp in pcb.footprints:
            for pad in fp.pads:
                if pad.drill <= 0:
                    continue
                off = rotate_pad_offset(pad.position[0], pad.position[1], fp.rotation)
                out.append(
                    (fp.position[0] + off[0], fp.position[1] + off[1], pad.drill, "pad", pad)
                )
        return out

    def _check_declared_hole(
        self,
        pcb: PCB,
        a: _Anchor,
        leg: _Leg,
        rules: Any,
        desc: str,
        results: DRCResults,
    ) -> None:
        """Judge a declared anchor's finished interval against its wire.

        Every comparison is reported with the control that holds the hole
        and the values it used (Issue #11290); a failing one is a ``hole``
        finding, so the leg is not credited as wired.
        """
        from kicad_tools.physics.wire_gauge import (
            DEFAULT_SLIP_FIT_CLEARANCE_MM,
            bare_copper_diameter_mm,
        )

        d = a.declared
        spec = d.spec
        lo, hi = spec.finished_hole_min_mm, spec.finished_hole_max_mm
        bare = bare_copper_diameter_mm(leg.gauge)
        gap_max = (
            spec.max_hole_gap_mm
            if spec.max_hole_gap_mm is not None
            else DEFAULT_SLIP_FIT_CLEARANCE_MM
        )
        gap_source = (
            "declared max_hole_gap_mm"
            if spec.max_hole_gap_mm is not None
            else "the generated anchor's slip-fit gap"
        )
        lead = f"declared anchor {d.label} ({d.kind} at {self._fmt(d.pos)})"
        values = self._declared_values(d)

        def emit(what: str, actual: float | None, required: float | None) -> None:
            self._emit(
                results,
                leg.net,
                leg.layer,
                CHECK_DECLARED_HOLE,
                a.pos,
                desc,
                what,
                actual=actual,
                required=required,
            )

        # The board's own nominal drill must be the hole the interval describes.
        if not (lo - 1e-6 <= d.drill <= hi + 1e-6):
            emit(
                f"{lead}: the board's nominal drill {d.drill:.3f} mm lies outside the declared "
                f"finished interval, so the declaration describes another hole" + values,
                d.drill,
                lo,
            )
        # Gauge fit: the smallest finished hole must admit the bare wire.
        if lo < bare - 1e-9:
            emit(
                f"{lead}: the declared finished interval does not admit the {bare:.3f} mm bare "
                f"wire at its minimum ({lo:.3f} mm, {lo - bare:+.3f} mm)" + values,
                lo,
                bare,
            )
        # Maximum allowed clearance: the largest finished hole must not be loose.
        if hi - bare > gap_max + 1e-9:
            emit(
                f"{lead}: the {hi:.3f} mm maximum finished hole leaves a {hi - bare:.3f} mm gap "
                f"over the {bare:.3f} mm bare wire, beyond the {gap_max:.3f} mm allowed by "
                f"{gap_source}" + values,
                hi - bare,
                gap_max,
            )
        # Exposed annulus: copper left around the largest finished hole.
        ring = a.radius - hi / 2.0
        if ring < rules.wire_anchor_annular_ring_mm - 1e-9:
            emit(
                f"{lead}: the {2 * a.radius:.3f} mm copper land leaves a {ring:.3f} mm annulus "
                f"at the {hi:.3f} mm maximum finished hole, below the "
                f"{rules.wire_anchor_annular_ring_mm:.3f} mm minimum annular ring" + values,
                ring,
                rules.wire_anchor_annular_ring_mm,
            )
        # Every other drilled feature on the board. One sharing this hole's
        # centre makes the drilled function ambiguous; otherwise the web to
        # it is measured at this hole's largest finished size, the neighbour
        # at its nominal drill (only this hole's interval is declared).
        others = [
            (x, y, dd, kind)
            for x, y, dd, kind, feature in self._board_drills(pcb)
            if feature is not d.pad and feature is not d.via
        ]
        coincident = [
            (dd, kind, x, y)
            for x, y, dd, kind in others
            if math.dist((x, y), d.pos) <= COINCIDENT_DRILL_TOL_MM
        ]
        for dd, kind, x, y in coincident:
            emit(
                f"{lead}: coincides with a {kind} ({dd:.3f} mm drill at {self._fmt((x, y))}); "
                f"the drilled function is ambiguous -- a component pad exports as "
                f"ComponentDrill and a via as ViaDrill, and a supplier may resize the "
                f"latter" + values,
                dd,
                None,
            )
        webs = [
            (math.dist((x, y), d.pos) - hi / 2.0 - dd / 2.0, x, y, dd)
            for x, y, dd, kind in others
            if math.dist((x, y), d.pos) > COINCIDENT_DRILL_TOL_MM
        ]
        if webs:
            web, x, y, dd = min(webs)
            if web < rules.min_hole_to_hole_mm - 1e-9:
                emit(
                    f"{lead}: the web to the {dd:.3f} mm drill at {self._fmt((x, y))} is "
                    f"{web:.3f} mm at the {hi:.3f} mm maximum finished hole, below the "
                    f"{rules.min_hole_to_hole_mm:.3f} mm hole-to-hole minimum" + values,
                    web,
                    rules.min_hole_to_hole_mm,
                )

    # ----------------------------------------------------------- per leg

    def _check_leg(
        self,
        pcb: PCB,
        rf: Any,
        leg: _Leg,
        drill: float,
        holes: dict[str, list],
        is_change_via: Any,
        end_offset: float,
        claimed: set[int],
        results: DRCResults,
        via_is_tented: Any,
        rules: Any = None,
        declared: list[_DeclaredAnchor] | None = None,
        claimed_declared: set[int] | None = None,
    ) -> tuple[_Anchor, _Anchor] | None:
        """Return the two holes in leg order when present on a wire leg.

        Callers judging completeness also require that no finding was emitted.
        ``declared`` are the path's declared anchors (Issue #11290); one at
        an end of this leg is that end's anchor, judged by its declared
        finished interval (:meth:`_check_declared_hole`) rather than ``drill``.
        """
        pts, cum, total = leg.points, leg.cum, leg.total
        if len(pts) < 2 or total <= 1e-9:
            return None
        desc = f"leg {self._fmt(pts[0])} -> {self._fmt(pts[-1])}"
        tol = leg.width / 2.0 + ANCHOR_ON_LEG_SLACK_MM
        declared = declared or []
        claimed_declared = claimed_declared if claimed_declared is not None else set()

        # --- end windows from the same-net copper each end lands on --------
        pad_guess = next(
            (v.size for v, _ in holes["vias"] if abs(v.drill - drill) <= DRILL_TOLERANCE_MM), 0.0
        )
        features = rf._same_net_end_features(pcb, self._net_number_of(holes), drill, pad_guess)
        extents: list[float] = []
        for ordered in (pts, list(reversed(pts))):
            copper = rf._end_copper(ordered, leg.layer, features, [], leg.width / 2.0)
            if copper is None:  # a pad/via covers the whole leg: nothing to wire
                return None
            extents.append(rf._end_extent(ordered, copper))

        # The bound the leg was built with (sidecar) wins over the constructor
        # fallback, so `kct check` agrees with a custom `--max-end-shift` (#8803).
        recorded = leg.max_end_shift_mm
        shift_bound = rf.end_shift_bound(
            total, recorded if recorded is not None else self.max_end_shift_mm
        )

        def window(extent: float, anchor: _Anchor) -> float:
            return float(extent + end_offset + shift_bound + anchor.radius + END_WINDOW_SLACK_MM)

        def in_windows(a: _Anchor) -> bool:
            return a.arc <= window(extents[0], a) or total - a.arc <= window(extents[1], a)

        # --- declared anchors on this leg (Issue #11290) ---------------------
        # A declaration is the project's word for where the hole is, so it is
        # matched by identity and position only: never by drill (the declared
        # interval is what is judged) and never excluded for being the copper
        # the leg ends on -- a wire terminating on its component pad is the
        # case this declares. One on the leg but outside both end windows is
        # no end's anchor and is reported by the caller.
        declared_here: list[_Anchor] = []
        for d in declared:
            if not d.resolved or self._dist_to_polyline(pts, d.pos) > tol:
                continue
            a = _Anchor(
                d.pos,
                arc_length_of_nearest_point(pts, cum, d.pos),
                d.via,
                d.radius,
                d.pad,
                declared=d,
                hole_control=f"declared {d.label} {d.control()} "
                f"{d.spec.finished_hole_min_mm:.3f}-{d.spec.finished_hole_max_mm:.3f} mm",
            )
            if in_windows(a):
                declared_here.append(a)

        def superseded(p: _Point, pad: Pad | None = None) -> bool:
            """A generated candidate a declared anchor at the same spot replaces."""
            for a in declared_here:
                if pad is not None and a.pad is pad:
                    return True
                if math.dist(p, a.pos) <= ANCHOR_ON_LEG_SLACK_MM:
                    return True
            return False

        # --- anchors on this leg ---------------------------------------------
        anchors: list[_Anchor] = list(declared_here)
        for via, pos in holes["vias"]:
            if abs(via.drill - drill) > DRILL_TOLERANCE_MM or is_change_via(pos):
                continue
            if via.layers and leg.layer not in via.layers and "*.Cu" not in via.layers:
                continue
            if superseded(pos):
                claimed.add(id(via))
                continue
            if self._dist_to_polyline(pts, pos) <= tol:
                anchors.append(
                    _Anchor(
                        pos,
                        arc_length_of_nearest_point(pts, cum, pos),
                        via,
                        via.size / 2.0,
                        hole_control=f"generated drill {drill:.3f} mm +-{DRILL_TOLERANCE_MM:g} mm",
                    )
                )
        for pad, pos, radius in holes["pads"]:
            if abs(pad.drill - drill) > DRILL_TOLERANCE_MM:
                continue
            # A pad the leg ends on is end copper, not a wire hole.
            if min(math.dist(pos, pts[0]), math.dist(pos, pts[-1])) <= radius + 0.05:
                continue
            if superseded(pos, pad):
                continue
            if self._dist_to_polyline(pts, pos) <= tol:
                anchors.append(
                    _Anchor(
                        pos,
                        arc_length_of_nearest_point(pts, cum, pos),
                        None,
                        radius,
                        pad,
                        hole_control=f"generated drill {drill:.3f} mm +-{DRILL_TOLERANCE_MM:g} mm",
                    )
                )
        anchors.sort(key=lambda a: a.arc)

        # A same-net via that also lands a track on another copper layer, away
        # from both leg ends, is a layer-change via of the net, not an anchor.
        layer_change = [
            a
            for a in anchors
            if a.via is not None
            and a.declared is None
            and self._joins_other_layer(pcb, a.via, leg.layer)
            and a.arc > window(extents[0], a)
            and total - a.arc > window(extents[1], a)
        ]
        for a in layer_change:
            if a.via is not None:
                claimed.add(id(a.via))
        anchors = [a for a in anchors if a not in layer_change]
        # Each end is resolved on its own: a declared anchor in the window is
        # the end's anchor, else a via in the window is, else the outermost
        # matching component drill there is (a separate same-net lead hole
        # further in is not a third anchor). Vias away from the ends stay
        # candidates so a stray still counts.
        end_pads: dict[int, _Anchor] = {}
        held_ends: list[bool] = []
        for in_window, outer_first in (
            ([a for a in anchors if a.arc <= window(extents[0], a)], True),
            ([a for a in anchors if total - a.arc <= window(extents[1], a)], False),
        ):
            held = any(a.declared is not None for a in in_window)
            held_ends.append(held)
            if held or any(a.via is not None for a in in_window):
                continue
            if in_window:
                pick = min(in_window, key=lambda a: a.arc if outer_first else total - a.arc)
                end_pads[id(pick)] = pick

        def in_held_end(a: _Anchor) -> bool:
            return (held_ends[0] and a.arc <= window(extents[0], a)) or (
                held_ends[1] and total - a.arc <= window(extents[1], a)
            )

        # A generated via in an end window a declared anchor holds is not that
        # end's anchor either: the declaration supersedes the search there.
        for a in anchors:
            if a.declared is None and a.via is not None and in_held_end(a):
                claimed.add(id(a.via))
        anchors = [
            a
            for a in anchors
            if a.declared is not None
            or id(a) in end_pads
            or (a.via is not None and not in_held_end(a))
        ]
        for a in anchors:
            if a.declared is not None:
                claimed_declared.add(id(a.pad if a.pad is not None else a.via))
        near_start = [a for a in anchors if a.arc <= window(extents[0], a)]
        near_end = [a for a in anchors if total - a.arc <= window(extents[1], a)]
        # With exactly two anchors the (a) window check below reports each
        # one, so a slid anchor is never ALSO reported as a stray (Issue
        # #8797). With another count a mid-leg extra stays a stray too.
        claimable = (
            anchors
            if len(anchors) == 2
            else near_start + [a for a in near_end if a not in near_start]
        )
        for a in claimable:
            if a.via is not None:
                claimed.add(id(a.via))

        # (a) exactly two anchors, one at each end
        if len(anchors) != 2:
            self._emit(
                results,
                leg.net,
                leg.layer,
                CHECK_ANCHORS,
                pts[0],
                desc,
                f"found {len(anchors)} anchor hole(s) of {drill:.3f} mm drill "
                f"({leg.gauge} AWG), expected exactly 2 (one at each end)"
                + (f" at {', '.join(self._fmt(a.pos) for a in anchors)}" if anchors else "")
                + (
                    "; declared anchors at this leg: "
                    + ", ".join(a.hole_control for a in declared_here)
                    if declared_here
                    else ""
                ),
                actual=float(len(anchors)),
                required=2.0,
            )
        else:
            for label, anchor, ext, dist in (
                ("start", anchors[0], extents[0], anchors[0].arc),
                ("end", anchors[1], extents[1], total - anchors[1].arc),
            ):
                limit = window(ext, anchor)
                if dist > limit:
                    self._emit(
                        results,
                        leg.net,
                        leg.layer,
                        CHECK_ANCHORS,
                        anchor.pos,
                        desc,
                        f"the {label} anchor is {dist:.3f} mm from the leg end, beyond the "
                        f"end window of {limit:.3f} mm (end offset {end_offset:g} mm)",
                        actual=dist,
                        required=limit,
                    )

        # --- declared anchors: the finished interval against the wire -------
        for a in anchors:
            if a.declared is not None:
                self._check_declared_hole(pcb, a, leg, rules, desc, results)

        mask_layer = rf.MASK_LAYER_FOR_COPPER.get(leg.layer)
        if mask_layer is None:  # inner copper has no solder mask: (b)/(c) do not apply
            return None

        # (b) continuous mask opening between the anchors. "Between the anchors"
        # is undefined with exactly one (already an (a) finding); with none the
        # whole leg is expected open.
        if len(anchors) >= 2:
            t0, t1 = anchors[0].arc, anchors[-1].arc
        else:
            t0, t1 = (0.0, total) if not anchors else (0.0, 0.0)
        if t1 - t0 > 1e-6:
            span = rf._sub_polyline(pts, cum, t0, t1)
            lines = [
                (
                    (g.start[0] - self._ox, g.start[1] - self._oy),
                    (g.end[0] - self._ox, g.end[1] - self._oy),
                )
                for g in pcb.graphic_lines
                if g.layer == mask_layer
            ]
            gap = self._first_uncovered(span, lines)
            if gap is not None:
                self._emit(
                    results,
                    leg.net,
                    leg.layer,
                    CHECK_MASK_RUN,
                    gap,
                    desc,
                    f"no continuous {mask_layer} opening along the leg between the anchors "
                    f"(first uncovered point; tolerance {MASK_TOLERANCE_MM:g} mm)",
                )

        # (c) anchor rings open on both sides. A declared component pad's
        # annulus is judged from its mask layers (Issue #11290); a via's from
        # its tenting, as before. A drill-matched pad of a legacy record is
        # not judged here, as before.
        for a in anchors:
            if a.via is not None:
                tented = [
                    s
                    for s, name in (("F", "front"), ("B", "back"))
                    if via_is_tented(a.via, pcb.setup, s) and not self._ring_mask_open(pcb, a, s)
                ]
                what, tail = "anchor via is tented (mask-covered)", "; both sides must be mask-open"
            elif a.pad is not None and a.declared is not None:
                from kicad_tools.validate.mask_geometry import pad_mask_sides

                open_sides = set(pad_mask_sides(a.pad))
                tented = [
                    s
                    for s, name in (("F", "front"), ("B", "back"))
                    if s not in open_sides and not self._ring_mask_open(pcb, a, s)
                ]
                what = f"declared anchor {a.declared.label} pad is mask-covered"
                tail = (
                    "; both sides must be mask-open so the annulus can be soldered"
                    + self._declared_values(a.declared)
                )
            else:
                continue
            if tented:
                self._emit(
                    results,
                    leg.net,
                    leg.layer,
                    CHECK_ANCHOR_RINGS,
                    a.pos,
                    desc,
                    what
                    + " on the "
                    + " and ".join("front" if s == "F" else "back" for s in tented)
                    + " side"
                    + tail,
                )
        return (anchors[0], anchors[1]) if len(anchors) == 2 else None

    # ------------------------------------------------------------ geometry

    def _ring_mask_open(self, pcb: PCB, anchor: _Anchor, side: str) -> bool:
        """True when a mask-layer circle graphic covers the anchor's ring.

        The gerber mask is open there whatever the via's ``tenting`` attribute
        says (Issue #8797).
        """
        layer = "F.Mask" if side == "F" else "B.Mask"
        for g in pcb.graphics:
            if g.graphic_type != "circle" or g.layer != layer or g.center is None:
                continue
            centre = (g.center[0] - self._ox, g.center[1] - self._oy)
            if math.dist(centre, anchor.pos) > MASK_TOLERANCE_MM:
                continue
            radius = math.dist(g.center, g.end) + g.stroke_width / 2.0
            if radius >= anchor.radius - MASK_TOLERANCE_MM:
                return True
        return False

    @staticmethod
    def _joins_other_layer(pcb: PCB, via: Via, layer: str) -> bool:
        """True when a same-net track on another layer ends at ``via``."""
        r = via.size / 2.0
        for seg in pcb.segments:
            if seg.net_number != via.net_number or seg.layer == layer:
                continue
            if min(math.dist(seg.start, via.position), math.dist(seg.end, via.position)) <= r:
                return True
        return False

    @staticmethod
    def _net_number_of(holes: dict[str, list]) -> int:
        for v, _ in holes["vias"]:
            return int(v.net_number)
        for pad, _, _ in holes["pads"]:
            return int(pad.net_number)
        return -1

    @staticmethod
    def _dist_to_polyline(pts: list[_Point], p: _Point) -> float:
        best = math.inf
        for (x0, y0), (x1, y1) in zip(pts, pts[1:], strict=False):
            dx, dy = x1 - x0, y1 - y0
            seg2 = dx * dx + dy * dy
            u = (
                0.0
                if seg2 < 1e-18
                else max(0.0, min(1.0, ((p[0] - x0) * dx + (p[1] - y0) * dy) / seg2))
            )
            best = min(best, math.hypot(p[0] - (x0 + u * dx), p[1] - (y0 + u * dy)))
        return best

    @staticmethod
    def _first_uncovered(span: list[_Point], lines: list[tuple[_Point, _Point]]) -> _Point | None:
        """First point of ``span`` not covered by the union of collinear ``lines``."""
        tol = MASK_TOLERANCE_MM
        for a, b in zip(span, span[1:], strict=False):
            length = math.dist(a, b)
            if length <= 1e-9:
                continue
            ux, uy = (b[0] - a[0]) / length, (b[1] - a[1]) / length

            def along_perp(p: _Point) -> tuple[float, float]:
                rx, ry = p[0] - a[0], p[1] - a[1]
                return rx * ux + ry * uy, abs(rx * uy - ry * ux)

            intervals: list[tuple[float, float]] = []
            for p, q in lines:
                tp, dp = along_perp(p)
                tq, dq = along_perp(q)
                if dp <= tol and dq <= tol:
                    intervals.append((min(tp, tq), max(tp, tq)))
            reach = 0.0
            for lo, hi in sorted(intervals):
                if lo <= reach + tol:
                    reach = max(reach, hi)
            if reach < length - tol:
                return (a[0] + ux * reach, a[1] + uy * reach)
        return None
