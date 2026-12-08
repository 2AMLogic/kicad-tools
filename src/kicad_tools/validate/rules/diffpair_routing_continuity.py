"""Differential-pair routing-continuity DRC rule.

Validates that an *engaged* differential pair's routed traces stay
coupled for a configurable fraction of their length.  An engaged pair
(per Epic #2556 Phase 2E, #2638) is one whose net class has
``coupled_routing == True`` and which passed the engagement-layer
single-ended refusal check; un-engaged pairs are intentionally not
checked.

The rule is part of Epic #2556 Phase 2G (Issue #2640):

- Phase 1A-1D (#2557/#2558/#2559/#2560/#2587, merged): added per-class
  ``intra_pair_clearance`` and within-pair clearance DRC.
- Phase 2E (#2638, in flight): adds ``coupled_routing`` opt-in flag and
  the ``should_engage_coupled(pair, net_class_routing, net_to_class)``
  helper that produces the engagement decision.
- Phase 2F (#2639, in flight): diff-pair-aware escape routing.
- Phase 2G (this rule): validates the *result* of engaged coupled
  routing -- a pair engaged by the router but whose traces diverged
  (e.g. one side took a long detour around an obstacle) is a defect.

What "coupled" means here:

For each P-side segment, the rule computes the length of the segment's
centerline whose nearest point on any N-side segment is

  1. within ``coupling_window_mm`` (edge-to-edge plus the manufacturer
     min clearance, capped at a few mm), AND
  2. parallel to the N-side segment within +/-15 degrees.

The pair's "coupled fraction" is

    sum_of_coupled_lengths / total_P_routed_length

and the violation fires when ``coupled_fraction <
threshold_for(pair)``.  ``threshold_for`` consults the per-pair
threshold map (constructor argument); pairs not in the map use the
module-level :data:`DEFAULT_COUPLED_CONTINUITY_THRESHOLD` (0.7).

The 70% default is calibrated against board 03 (USB joystick), whose
USB_D+/D- pair couples for ~60-80% of its length under the current
Phase 1 path (curator note on #2640).  A higher default (e.g. 0.9)
would fire on a currently-acceptable layout; a lower default (e.g.
0.5) would miss the failure mode this rule is meant to catch (a
nominally-coupled pair that diverges for 95% of its length).

Graceful degradation:

When ``engaged_pairs`` is ``None`` or empty (e.g., running ``kct
check`` standalone with no router context), the rule is a conservative
no-op.  The intended call site (the autorouter consumer, gated by
#2638's :func:`should_engage_coupled`) provides the set explicitly.

Scope (out of scope -- explicitly):

- Length skew between P and N (Phase 3J, separate rule).
- Impedance verification (Phase 3, separate rule).
- Pad-to-pad coupling at the launch from a package (Phase 2F's domain).
- N-side segments on different layers from P (engaged routing keeps a
  pair on the same layer by design; cross-layer coupled fragments
  count as un-coupled by this rule).
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING

from ..violations import DRCResults, DRCViolation
from .base import DRCRule
from .clearance import CopperElement

if TYPE_CHECKING:
    from kicad_tools.manufacturers import DesignRules
    from kicad_tools.schema.pcb import PCB


# Module-level default threshold.  Calibrated against board 03 (curator
# note on #2640).  Use :meth:`NetClassRouting.effective_coupled_continuity_threshold`
# to consume this with per-class override semantics.
DEFAULT_COUPLED_CONTINUITY_THRESHOLD = 0.7

# Default coupling window (mm).  When the autorouter consumer constructs
# the rule, it should pass a per-pair window derived from the pair's
# ``intra_pair_clearance`` plus a small margin -- when no window is
# supplied the rule uses this conservative default of 0.5 mm, which
# covers the typical 0.075-0.25 mm intra-pair geometry plus margin.
DEFAULT_COUPLING_WINDOW_MM = 0.5

# Parallel tolerance (degrees) inside which two segments are considered
# parallel for coupling purposes.  +/-15 degrees mirrors the curator's
# spec on #2640 and the empirical orientation tolerance of board 03's
# USB pair.
DEFAULT_PARALLEL_TOLERANCE_DEG = 15.0


def _segment_length(seg: CopperElement) -> float:
    """Return the Euclidean length of a segment in mm."""
    x1, y1, x2, y2, _w = seg.geometry
    return math.hypot(x2 - x1, y2 - y1)


def _segment_angle_deg(seg: CopperElement) -> float:
    """Return the segment's orientation angle in degrees, in ``[0, 180)``.

    Since coupling is direction-agnostic (a P segment running east and
    an N segment running west are still "parallel" for coupling
    purposes), we normalize to the unsigned half-circle.
    """
    x1, y1, x2, y2, _w = seg.geometry
    raw = math.degrees(math.atan2(y2 - y1, x2 - x1))
    # Map to [0, 180) so anti-parallel == parallel.
    if raw < 0:
        raw += 180.0
    if raw >= 180.0:
        raw -= 180.0
    return raw


def _angle_difference_deg(a: float, b: float) -> float:
    """Return the smaller of the two angular differences in ``[0, 90]``.

    Both inputs are in ``[0, 180)``.  Output is the closer of
    ``|a - b|`` and ``180 - |a - b|``, capped at 90.
    """
    raw = abs(a - b)
    if raw > 90.0:
        raw = 180.0 - raw
    return raw


def _segment_coupled_interval(
    p_seg: CopperElement,
    n_seg: CopperElement,
    coupling_window_mm: float,
    parallel_tolerance_deg: float = DEFAULT_PARALLEL_TOLERANCE_DEG,
) -> tuple[float, float] | None:
    """Return the 1-D coupled interval ``(t0, t1)`` (mm from ``p_seg`` start), or ``None``.

    Computes the exact sub-interval along ``p_seg``'s centerline whose
    edge-to-edge clearance to ``n_seg`` is within ``coupling_window_mm`` (plus
    a 1 nm coordinate-quantum tolerance, Issue #3714) while ``p_seg`` and
    ``n_seg`` lie on the same layer and are parallel within
    ``parallel_tolerance_deg`` (Issue #11636).

    Because the coupled locus on ``p_seg``'s line is the intersection of that
    line with ``n_seg``'s convex clearance capsule, subdividing or reversing a
    collinear ``p_seg`` leaves the unioned coupled length invariant.
    """
    if p_seg.layer != n_seg.layer:
        return None
    p_angle = _segment_angle_deg(p_seg)
    n_angle = _segment_angle_deg(n_seg)
    if _angle_difference_deg(p_angle, n_angle) > parallel_tolerance_deg:
        return None

    px1, py1, px2, py2, pw = p_seg.geometry
    nx1, ny1, nx2, ny2, nw = n_seg.geometry
    lp = math.hypot(px2 - px1, py2 - py1)
    ln = math.hypot(nx2 - nx1, ny2 - ny1)
    if lp <= 0.0 or ln <= 0.0:
        return None

    # Maximum centerline-to-centerline distance that satisfies the edge-to-edge
    # coupling window, with a 1 nm tolerance for boundary-exact pairs (#3714).
    radius = coupling_window_mm + 0.5 * (pw + nw) + 1e-6
    if radius < 0.0:
        return None

    ux, uy = (px2 - px1) / lp, (py2 - py1) / lp
    vx, vy = (nx2 - nx1) / ln, (ny2 - ny1) / ln

    intervals: list[tuple[float, float]] = []
    # Endpoint disks of n_seg's clearance capsule.
    for cx, cy in ((nx1, ny1), (nx2, ny2)):
        dx, dy = px1 - cx, py1 - cy
        b_coef = dx * ux + dy * uy
        c_coef = dx * dx + dy * dy - radius * radius
        disc = b_coef * b_coef - c_coef
        if disc > 0.0:
            sq = math.sqrt(disc)
            lo = max(0.0, -b_coef - sq)
            hi = min(lp, -b_coef + sq)
            if hi > lo:
                intervals.append((lo, hi))

    # Lateral strip along n_seg: |perp_dist| <= radius AND 0 <= proj_on_n <= ln.
    nxp, nyp = -vy, vx
    d0 = (px1 - nx1) * nxp + (py1 - ny1) * nyp
    k = ux * nxp + uy * nyp
    s0 = (px1 - nx1) * vx + (py1 - ny1) * vy
    uv = ux * vx + uy * vy
    if abs(uv) > 1e-12:
        s_c1, s_c2 = -s0 / uv, (ln - s0) / uv
        t_lo = max(0.0, min(s_c1, s_c2))
        t_hi = min(lp, max(s_c1, s_c2))
    elif 0.0 <= s0 <= ln:
        t_lo, t_hi = 0.0, lp
    else:
        t_lo, t_hi = 1.0, 0.0

    if t_hi > t_lo:
        if abs(k) <= 1e-12:
            if abs(d0) <= radius:
                intervals.append((t_lo, t_hi))
        else:
            c1, c2 = (-radius - d0) / k, (radius - d0) / k
            t_lo = max(t_lo, min(c1, c2))
            t_hi = min(t_hi, max(c1, c2))
            if t_hi > t_lo:
                intervals.append((t_lo, t_hi))

    if not intervals:
        return None
    # Capsule convexity guarantees the union of the pieces is one interval.
    lo = min(a for a, _ in intervals)
    hi = max(b for _, b in intervals)
    return (lo, hi) if hi > lo else None


def _segment_coupled_overlap(
    p_seg: CopperElement,
    n_seg: CopperElement,
    coupling_window_mm: float,
    parallel_tolerance_deg: float = DEFAULT_PARALLEL_TOLERANCE_DEG,
) -> float:
    """Return the length (mm) of ``p_seg`` that is coupled to ``n_seg``.

    "Coupled" means the edge-to-edge clearance from a point on ``p_seg``
    to ``n_seg`` is within ``coupling_window_mm`` (plus 1 nm float tolerance,
    Issue #3714) AND the two segments are parallel within
    ``parallel_tolerance_deg``.

    Returns 0.0 when:
      - the segments are not parallel within tolerance, OR
      - no portion of ``p_seg`` lies within ``coupling_window_mm`` of
        ``n_seg``, OR
      - either segment is on a different layer.

    Issue #11636: returns the exact 1-D coupled interval length on ``p_seg``
    (:func:`_segment_coupled_interval`) rather than crediting the full length
    of ``p_seg`` whenever any single point cleared the window, so subdividing
    collinear segments cannot alter coupled length and uncoupled traces that
    briefly pass near each other are not credited for their non-overlapping
    tails.
    """
    span = _segment_coupled_interval(p_seg, n_seg, coupling_window_mm, parallel_tolerance_deg)
    return 0.0 if span is None else span[1] - span[0]


class DiffPairRoutingContinuityRule(DRCRule):
    """Validate routing continuity (coupled fraction) for engaged diff pairs.

    The rule consumes a caller-supplied ``engaged_pairs`` set --
    typically produced by #2638's :func:`should_engage_coupled` -- and
    a per-pair threshold map.  Pairs not in ``engaged_pairs`` are
    deliberately not checked (the rule applies only to pairs the
    designer opted into coupled routing for).

    Attributes:
        rule_id: ``"diffpair_routing_continuity"`` -- MUST exactly match
            the alias-table key in :mod:`kicad_tools.drc.violation`.
        engaged_pairs: ``{(min_net_id, max_net_id)}`` set of pairs whose
            net class has ``coupled_routing == True`` AND that passed
            engagement-layer refusal.  Pairs not in this set are not
            checked.  ``None`` is equivalent to an empty set (rule is a
            no-op).
        threshold_map: ``{(min_net_id, max_net_id) -> threshold}`` map of
            per-pair coupled-fraction thresholds.  Pairs missing from
            the map use the module-level default
            (:data:`DEFAULT_COUPLED_CONTINUITY_THRESHOLD`).
        coupling_window_mm: Maximum edge-to-edge clearance (mm) for the
            pair-coupling test.  Defaults to
            :data:`DEFAULT_COUPLING_WINDOW_MM`.
        parallel_tolerance_deg: Maximum angular deviation (deg) for the
            pair-coupling test.  Defaults to
            :data:`DEFAULT_PARALLEL_TOLERANCE_DEG`.
    """

    rule_id = "diffpair_routing_continuity"
    name = "Differential-Pair Routing Continuity"
    description = (
        "Validates that engaged differential pairs stay coupled (parallel "
        "and within the coupling window) for the per-class continuity "
        "threshold fraction of their length."
    )

    def __init__(
        self,
        engaged_pairs: set[tuple[int, int]] | None = None,
        threshold_map: dict[tuple[int, int], float] | None = None,
        coupling_window_mm: float = DEFAULT_COUPLING_WINDOW_MM,
        parallel_tolerance_deg: float = DEFAULT_PARALLEL_TOLERANCE_DEG,
        default_threshold: float = DEFAULT_COUPLED_CONTINUITY_THRESHOLD,
        emit_info: bool = False,
    ) -> None:
        """Initialize the rule.

        Args:
            engaged_pairs: ``{(min_net_id, max_net_id)}`` set of pairs to
                validate (each tuple's order is normalized to ``(min,
                max)``).  ``None`` or empty -> the rule is a no-op
                (graceful degradation when no router context is
                available, e.g., ``kct check`` standalone).
            threshold_map: Optional per-pair threshold overrides.  Keys
                are normalized to ``(min, max)`` net-id tuples to match
                ``engaged_pairs``.  Missing pairs use
                ``default_threshold``.
            coupling_window_mm: Edge-to-edge clearance ceiling (mm) for
                the coupling test.  Pairs spaced wider than this on a
                given segment pair do not count as coupled.
            parallel_tolerance_deg: Angular tolerance (deg) inside which
                P-side and N-side segments count as parallel.
            default_threshold: Fallback when no per-pair threshold is
                set.  Defaults to
                :data:`DEFAULT_COUPLED_CONTINUITY_THRESHOLD` (0.7).
            emit_info: When True, emit an advisory ``info``-severity
                :class:`DRCViolation` for each engaged pair that *passes*
                its continuity threshold, carrying the measured coupled
                fraction.  Lets ``kct check --verbose`` surface per-pair
                measurements even on a clean board (Issue #3917 AC5).
                Defaults to False.
        """
        # Normalize key ordering so callers don't have to.
        self._engaged: set[tuple[int, int]] = set()
        if engaged_pairs:
            for a, b in engaged_pairs:
                self._engaged.add((a, b) if a <= b else (b, a))

        self._threshold_map: dict[tuple[int, int], float] = {}
        if threshold_map:
            for (a, b), thr in threshold_map.items():
                key = (a, b) if a <= b else (b, a)
                self._threshold_map[key] = thr

        self._coupling_window_mm = coupling_window_mm
        self._parallel_tolerance_deg = parallel_tolerance_deg
        self._default_threshold = default_threshold
        self._emit_info = emit_info

    def check(
        self,
        pcb: PCB,
        design_rules: DesignRules,  # noqa: ARG002 (unused; signature mirrors peer rules)
    ) -> DRCResults:
        """Check routing continuity for all engaged pairs.

        Args:
            pcb: The PCB to check.
            design_rules: Active manufacturer design rules.  Unused by
                this rule today -- the coupling window and threshold are
                per-pair-explicit, not derived from
                ``min_clearance_mm`` -- but kept in the signature for
                consistency with other ``DRCRule`` subclasses.

        Returns:
            DRCResults with one violation per engaged pair whose
            coupled fraction is below its threshold.  Empty result when
            ``engaged_pairs`` is empty (graceful no-op).
        """
        results = DRCResults()
        # One "rule check" per engaged pair (matches the per-pair scope
        # of the rule).  Empty engaged set means 0 checks; the rule has
        # nothing to validate.
        results.rules_checked = len(self._engaged)
        # Phase 4N (#2660): per-rule counter for CI "rule exercised"
        # assertion.  Only populated when the engaged set is non-empty
        # so a board with no engaged pairs has no entry (which the
        # CI gate reads as "rule did not run").
        if self._engaged:
            results.rules_checked_by_rule["diffpair_routing_continuity"] = len(self._engaged)

        if not self._engaged:
            return results

        # Bucket P-side and N-side segments by net.  We don't know which
        # half of a pair is "P" vs "N" without naming conventions, so we
        # treat each pair symmetrically: compute the coupled fraction of
        # each half's routed length, take the AVERAGE.  This avoids a
        # bias toward one half being much longer than the other.
        segments_by_net: dict[int, list[CopperElement]] = {}
        for layer in pcb.copper_layers:
            for seg in pcb.segments_on_layer(layer.name):
                if seg.net_number == 0:
                    continue
                elem = CopperElement.from_segment(seg)
                segments_by_net.setdefault(seg.net_number, []).append(elem)

        # Resolve net names for violation messages.
        net_names = {n.number: n.name for n in pcb.nets.values()}

        for net_a, net_b in self._engaged:
            a_segs = segments_by_net.get(net_a, [])
            b_segs = segments_by_net.get(net_b, [])
            # If either half has no routed segments, the rule has
            # nothing to measure -- skip to avoid division-by-zero, no
            # violation.
            a_total = sum(_segment_length(s) for s in a_segs)
            b_total = sum(_segment_length(s) for s in b_segs)
            if a_total <= 0.0 or b_total <= 0.0:
                continue

            # Compute coupled fraction of each half.
            a_coupled = self._coupled_length(a_segs, b_segs)
            b_coupled = self._coupled_length(b_segs, a_segs)
            frac_a = min(a_coupled / a_total, 1.0)
            frac_b = min(b_coupled / b_total, 1.0)
            coupled_fraction = (frac_a + frac_b) / 2.0

            threshold = self._threshold_map.get((net_a, net_b), self._default_threshold)
            if coupled_fraction + 1e-9 < threshold:
                results.add(
                    self._make_violation(
                        net_a=net_a,
                        net_b=net_b,
                        name_a=net_names.get(net_a, ""),
                        name_b=net_names.get(net_b, ""),
                        coupled_fraction=coupled_fraction,
                        threshold=threshold,
                    )
                )
            elif self._emit_info:
                # Passing pair -- surface the measured coupled fraction as
                # an advisory ``info`` finding so ``kct check --verbose``
                # reports the per-pair measurement even on a clean board
                # (Issue #3917 AC5).
                results.add(
                    self._make_info(
                        name_a=net_names.get(net_a, ""),
                        name_b=net_names.get(net_b, ""),
                        coupled_fraction=coupled_fraction,
                        threshold=threshold,
                    )
                )

        return results

    def _make_info(
        self,
        name_a: str,
        name_b: str,
        coupled_fraction: float,
        threshold: float,
    ) -> DRCViolation:
        """Build an ``info`` DRCViolation for a passing engaged pair."""
        first, second = sorted([name_a, name_b])
        return DRCViolation(
            rule_id=self.rule_id,
            severity="info",
            message=(
                f"Engaged differential pair {first}/{second} coupled "
                f"{coupled_fraction * 100:.1f}% of its length "
                f"(>= {threshold * 100:.1f}% required)"
            ),
            location=None,
            layer=None,
            actual_value=round(coupled_fraction, 4),
            required_value=round(threshold, 4),
            items=(),
            nets=(first, second),
        )

    def _coupled_length(
        self,
        own_segs: list[CopperElement],
        partner_segs: list[CopperElement],
    ) -> float:
        """Sum of 1-D coupled interval unions on ``own_segs`` across ``partner_segs``.

        For each segment in ``own_segs``, we collect the 1-D coupled intervals
        against all ``partner_segs`` and sum the measure of their union so
        multiple partner segments covering disjoint stretches of one ``own``
        segment all contribute while overlapping partner segments are never
        double-counted (Issue #11636).
        """
        total = 0.0
        for own in own_segs:
            spans = [
                span
                for partner in partner_segs
                if (
                    span := _segment_coupled_interval(
                        own,
                        partner,
                        self._coupling_window_mm,
                        self._parallel_tolerance_deg,
                    )
                )
                is not None
            ]
            if not spans:
                continue
            spans.sort()
            cur_s, cur_e = spans[0]
            for s, e in spans[1:]:
                if s <= cur_e:
                    if e > cur_e:
                        cur_e = e
                else:
                    total += cur_e - cur_s
                    cur_s, cur_e = s, e
            total += cur_e - cur_s
        return total

    def _make_violation(
        self,
        net_a: int,
        net_b: int,
        name_a: str,
        name_b: str,
        coupled_fraction: float,
        threshold: float,
    ) -> DRCViolation:
        """Build a DRCViolation for an under-coupled engaged pair."""
        # Stable lexicographic naming so reports don't flap.
        first, second = sorted([name_a or f"net-{net_a}", name_b or f"net-{net_b}"])
        return DRCViolation(
            rule_id=self.rule_id,
            # Info since #6443: the share of a pair that stays coupled is a
            # proxy.  What a fab or a protocol limits is the uncoupled length
            # (``diffpair_uncoupled_length``), and KiCad has no native check
            # for a coupled fraction, so the two engines could not agree on
            # an error here.
            severity="info",
            message=(
                f"Engaged differential pair {first}/{second} routing "
                f"continuity {coupled_fraction:.1%} below threshold "
                f"{threshold:.1%} (info only; see diffpair_uncoupled_length)"
            ),
            location=None,
            layer=None,
            actual_value=round(coupled_fraction, 4),
            required_value=round(threshold, 4),
            items=(first, second),
            nets=(name_a, name_b),
        )
