"""Annular ring rule: via and plated through-hole pad rings against the fab floors.

Issue #11608, epic #8838.  ``annular_ring`` was the last JLCDFM category in the
fab DFM parity table with no ``kct check`` rule: on the epic's 4-layer 2 oz
board the fab graded 100 annular rings as warnings (0 danger) and kct reported
none of them.  The floors were already in the versioned DFM threshold table
(``dfm_thresholds`` in ``manufacturers/data/jlcpcb.yaml``) and merged into
``DesignRules`` by ``Manufacturer.apply_dfm_floors``; this rule grades each ring
against them.

What is measured
----------------

* **Via ring** = ``(via diameter - drill) / 2``.  A via with a ``padstack`` is
  measured by its smallest per-layer copper diameter
  (:meth:`~kicad_tools.schema.pcb.Via.copper_diameter`), because the top-level
  size is only the front layer's.
* **PTH pad ring** = ``(min(pad size x, y) - drill) / 2`` for a round drill, and
  ``min((size_x - drill_x) / 2, (size_y - drill_y) / 2)`` for an oval (slot)
  drill.  For a centred drill this is the exact narrowest ring of a ``circle``,
  ``rect``, ``oval`` / ``obround`` and an uncut ``roundrect`` pad: a rounded
  rectangle's corner arcs always lie farther from the centre than its straight
  edges, and the drill shares the pad's rotation, so pad rotation does not
  change the result.
* **A chamfered** ``roundrect`` **corner** is graded too (Issue #11782).  A
  corner named in ``(chamfer ...)`` loses a straight cut of
  ``chamfer_ratio * min(w, h)`` along each edge. When the cut is nearer the centred
  drill than either straight edge, it determines the ring.
  The drill is symmetric about both pad axes, so one measurement covers every
  selected corner and neither pad nor footprint rotation enters.  For a round
  drill the cut leaves ``(w/2 + h/2 - cut) / sqrt(2) - drill/2``; for an oval
  drill the cut first reaches the end of the slot's axis, leaving
  ``(w/2 + h/2 - cut - (long - short)/2) / sqrt(2) - short/2``.  Measured
  against the pinned ``kicad-cli`` image: the 1.6 mm square pad with a 1.0 mm
  drill and ``(chamfer_ratio 0.5) (chamfer top_left)`` grades 0.0657 mm where
  the bounding formula alone says 0.3000 mm.

Bands
-----

Both upper edges are inclusive -- a ring exactly at an edge is clean -- and
carry :data:`~kicad_tools.validate.rules.base.DRC_TOLERANCE`, the same 0.1 um
float guard ``dimension_annular_ring`` and ``pth_annular_ring`` use, so the
three rules never disagree on an error-edge verdict (a 0.6 / 0.4 via is a
nominal 0.100 mm ring even though float arithmetic makes it
0.09999999999999998):

* ring below the danger floor -> ``error``.  Vias are held to the resolved
  ``annular_ring_via`` ``danger_mm`` (``DesignRules.min_annular_ring_mm``),
  plated pads to ``annular_ring_pth`` (``DesignRules.min_pth_annular_ring_mm``).
* via only, ring below ``annular_ring_via`` ``warning_mm`` -> ``warning``.
  The band comes from ``DesignRules.annular_ring_via_warning_mm`` and exists
  only where the stackup entry records one (0.15 mm on ``4layer_2oz``, basis
  ``observed_jlcdfm``); a stackup without it has no via warning band.  Plated
  pads have no recorded warning edge and get no warning.

A pad ring that is not a number (a malformed size) is reported, never
silently clean.

What is excluded
----------------

* **Laser microvias** (``via_type == "micro"`` / ``is_micro``): they carry
  their own floor, so comparing a legal 0.075 mm microvia ring against a
  mechanical via's floor manufactured a false failure before
  (``audit/auditor.py::_get_min_annular_ring``).
* **Non-plated holes** (``np_thru_hole``) and SMD pads: no plating, no ring.
* **Copper-less pads** (paste-only custom pads, issue #9528).

Relationship to the older rule ids
----------------------------------

The error floor here is the floor ``dimensions`` (``dimension_annular_ring``)
and ``solder_mask`` (``pth_annular_ring``) already enforce for every
manufacturer.  This rule is the fab-view sibling of those two -- it adds the
via warning band, the parity attribution and the unmeasured accounting below --
so under ``--mfr jlcpcb`` a below-floor ring is listed once per rule id, the
same way a different-net gap is listed by both ``clearance`` and
``physical_copper_gap``.  It does not replace the older ids, so their waivers
keep matching.

Unmeasured, never silently cleared
----------------------------------

A plated pad the formula above does not describe is reported at *info* as
``annular_ring_incomplete`` instead of being dropped or guessed, the way
``tht_smd_spacing`` reports a shape it cannot measure (issue #8914): a
``custom`` or ``trapezoid`` pad, a drill offset from the pad centre, a pad
carrying a ``padstack`` (per-layer copper the nominal size does not describe),
and a pad with neither a round nor an oval drill.  A via whose padstack cannot
be read is reported the same way.  Info severity, because missing coverage is
not a defect of the board and must not block one whose measured rings are
clean.

Fab-view gated
--------------

Like ``tht_smd_spacing`` the rule runs only when the effective ``--mfr`` is
exactly ``jlcpcb``.  Every manufacturer uses ``pth_annular_ring`` for the same
centred drill and chamfer measurements (Issue #11902).  For pads outside
that geometry, ``pth_annular_ring`` retains a bounding estimate for round
drills and skips slots. Only the fab-view rule reports unmeasured items.

Limits of the evidence
----------------------

The recorded fab count (0 danger, 100 warnings) does not split vias from
component pads, and no PTH warning edge was ever observed, so the parity row
stays ``partial``.

The chamfer measurement was compared with ``kicad-cli pcb drc`` on the pinned
image (KiCad 10.0.6, the same explicit floor in a ``.kicad_pro``): the two agree
to the fourth decimal on every probe where the cut is the nearest copper (round
and oval drills, square and non-square pads, pad and footprint rotations), with
three recorded differences.

* A cut under about 0.009 mm nearer than a straight edge is reported by KiCad
  as that edge.  This rule reports the cut, which is the nearer copper, so the
  numbers differ by under 0.01 mm there and a floor inside that band can grade
  differently.
* A cut reaching into the drill is reported by KiCad as the distance the drill
  pokes past it.  This rule keeps the signed ring, as it does for a drill wider
  than the pad.
* A ``(chamfer ...)`` list on a ``rect`` or ``oval`` pad makes KiCad read the
  pad as a ``roundrect``.  This rule ignores the list for those shapes, as
  :func:`~kicad_tools.geometry.copper.pad_copper_outline` does.
"""

from __future__ import annotations

import math
from typing import Any, NamedTuple

from kicad_tools.geometry.copper import pad_chamfer_cut

from ..copper_refs import board_origin, via_ref
from ..violations import DRCResults, DRCViolation
from .base import DRC_TOLERANCE
from .clearance import _pad_has_no_copper, _transform_pad_position

RULE_ID = "annular_ring"
INCOMPLETE_RULE_ID = "annular_ring_incomplete"

#: Pad shapes whose narrowest ring around a centred drill is the bounding
#: formula in the module docstring.  Any other shape is reported unmeasured.
MEASURABLE_SHAPES = frozenset({"circle", "rect", "oval", "obround", "roundrect"})

#: The one measured shape a ``(chamfer ...)`` list cuts (Issue #11782).  The
#: others ignore the token, as ``pad_copper_outline`` does.
_CHAMFERED_SHAPE = "roundrect"

#: Cap on the identities listed in one ``annular_ring_incomplete`` message.
_MAX_LISTED_IDENTITIES = 10

_PLATED_PAD = "thru_hole"

_NO_MEASURABLE_DRILL = "plated pad(s) with no round or oval drill"
_PADSTACK_PAD = "plated pad(s) carrying a padstack"
_OFFSET_DRILL = "plated pad(s) with an offset drill"
_UNREADABLE_VIA_PADSTACK = "via(s) with an unreadable padstack"

#: Finding-message tail naming where the narrowest copper is (Issue #11782).
_AT_CHAMFER = ", at a chamfered corner"


def _pad_label(fp: Any, pad: Any, index: int) -> str:
    """``<reference>.<pad number>``; issue #10172's component-pad naming."""
    ref = fp.reference or fp.name or "?"
    return f"{ref}.{pad.number or f'#{index}'}"


def _net_label(pcb: Any, number: int, name: str) -> str:
    """The item's net name, ``""`` when it has none (net 0 or an unnamed net)."""
    if name:
        return name
    getter = getattr(pcb, "get_net", None)
    if getter is not None:
        net = getter(number)
        if net is not None:
            return str(getattr(net, "name", "") or "")
    return ""


def _net_text(net: str) -> str:
    return f"net '{net}'" if net else "no net"


def _has_padstack(pad: Any) -> bool:
    node = getattr(pad, "_sexp_node", None)
    return node is not None and node.find_child("padstack") is not None


def _has_offset_drill(pad: Any) -> bool:
    """True when the drill is offset from the pad centre, or the offset is unreadable."""
    # ``NaN != 0`` is True, so an offset the loader could not read counts as one.
    return any(offset != 0 for offset in pad.drill_offset)


def _via_span(via: Any, copper_layers: list[str]) -> list[str]:
    """Every copper layer the via's barrel passes through, top to bottom.

    A through via names only ``F.Cu`` / ``B.Cu`` in ``layers``, so the inner
    layers it spans are recovered from the board's layer order.
    """
    named = list(getattr(via, "layers", None) or ())
    if not copper_layers or any(layer not in copper_layers for layer in named):
        return named
    first, last = sorted(copper_layers.index(layer) for layer in named)
    return copper_layers[first : last + 1]


def via_ring_mm(via: Any, span: list[str] | None = None) -> float | None:
    """A via's narrowest copper ring, or ``None`` when its padstack is unreadable.

    ``span`` is the barrel's copper layers (:func:`_via_span`); it matters only
    for a via with a ``padstack``, whose per-layer diameters are keyed by layer.
    """
    diameter = via.size
    if getattr(via, "padstack_sizes", None):
        per_layer = [
            d for d in (via.copper_diameter(layer) for layer in span or via.layers) if d is not None
        ]
        if not per_layer:
            return None
        diameter = min(per_layer)
    return float((diameter - via.drill) / 2)


class PadRing(NamedTuple):
    """A plated pad's ring: ``(ring, None, at_chamfer)`` when measured, else
    ``(None, reason, False)``.

    ``at_chamfer`` is True when a chamfered corner, not a straight edge, is the
    nearest copper (Issue #11782).
    """

    ring: float | None
    reason: str | None
    at_chamfer: bool


def _chamfer_ring(
    pad: Any, width: float, height: float, drill_x: float, drill_y: float
) -> float | None:
    """The copper a chamfered corner leaves a centred drill, or ``None`` when none is cut.

    The cut's line runs between the two points ``cut`` in from the corner along
    each edge, so a round centred drill meets it ``(w/2 + h/2 - cut) / sqrt(2)``
    from the pad centre.  An oval drill is the segment of ``(long - short) / 2``
    along its axis plus the short radius: the line reaches the end of that
    segment toward the cut first.  The drill is symmetric about both pad axes,
    so every selected corner is the same distance away.

    Where the cut is too shallow for its perpendicular foot to fall inside it
    (a short cut on a long pad) the nearest copper is the straight edge beside
    the cut.  This value is then larger than that edge's bounding ring, so the
    caller's minimum keeps the bounding ring.
    """
    cut = pad_chamfer_cut(getattr(pad, "_sexp_node", None))
    if cut <= 0:
        return None
    reach = abs(drill_x - drill_y) / 2
    radius = min(drill_x, drill_y) / 2
    return (width / 2 + height / 2 - cut - reach) / math.sqrt(2.0) - radius


def pad_ring(pad: Any) -> PadRing:
    """The ring of a measurable plated pad, or the reason the rule cannot measure it."""
    if pad.shape not in MEASURABLE_SHAPES:
        return PadRing(None, f"plated pad(s) of shape {pad.shape!r}", False)
    drill_size = getattr(pad, "drill_size", None)
    if drill_size is not None:
        if len(drill_size) != 2:
            return PadRing(None, _NO_MEASURABLE_DRILL, False)
        drill_x, drill_y = (float(value) for value in drill_size)
    elif pad.drill > 0:
        drill_x = drill_y = pad.drill
    else:
        return PadRing(None, _NO_MEASURABLE_DRILL, False)
    if _has_padstack(pad):
        return PadRing(None, _PADSTACK_PAD, False)
    if _has_offset_drill(pad):
        return PadRing(None, _OFFSET_DRILL, False)
    width, height = pad.size
    edges = ((width - drill_x) / 2, (height - drill_y) / 2)
    chamfer = (
        _chamfer_ring(pad, width, height, drill_x, drill_y)
        if pad.shape == _CHAMFERED_SHAPE
        else None
    )
    if any(math.isnan(ring) for ring in (*edges, chamfer) if ring is not None):
        return PadRing(math.nan, None, False)
    if chamfer is not None and chamfer < min(edges):
        return PadRing(float(chamfer), None, True)
    return PadRing(float(min(edges)), None, False)


def _grade(ring: float, danger_mm: float, warning_mm: float | None) -> tuple[str, float] | None:
    """``(severity, threshold)`` for a ring, or ``None`` when it is clean."""
    # ``not (ring + guard >= edge)`` rather than ``ring + guard < edge``, so a
    # NaN ring is reported instead of comparing False against both edges and
    # reading as clean.
    if not ring + DRC_TOLERANCE >= danger_mm:
        return "error", danger_mm
    if warning_mm is not None and not ring + DRC_TOLERANCE >= warning_mm:
        return "warning", warning_mm
    return None


def pad_ring_details(pad: Any, at_chamfer: bool) -> str:
    """Pad and drill dimensions and any limiting chamfer for both ring rules."""
    drill_size = getattr(pad, "drill_size", None)
    if drill_size is not None:
        drill = f"{drill_size[0]:.3f} x {drill_size[1]:.3f}mm"
    else:
        drill = f"{pad.drill:.3f}mm"
    return f"(pad {min(pad.size):.3f}mm, drill {drill}{_AT_CHAMFER if at_chamfer else ''})"


def check_annular_ring(
    pcb,
    via_danger_mm: float | None,
    pth_danger_mm: float | None,
    *,
    via_warning_mm: float | None = None,
) -> DRCResults:
    """Grade every via and plated through-hole pad ring against the fab floors.

    Args:
        pcb: The board to check.
        via_danger_mm: Via ring danger floor (``DesignRules.min_annular_ring_mm``).
        pth_danger_mm: Plated pad ring danger floor
            (``DesignRules.min_pth_annular_ring_mm``).
        via_warning_mm: Via ring warning band edge
            (``DesignRules.annular_ring_via_warning_mm``), or ``None`` for no
            warning band.

    Returns:
        ``annular_ring`` errors and warnings, plus one ``annular_ring_incomplete``
        info finding per kind of item the rule could not measure.

    Raises:
        ValueError: A floor is not a finite positive number, or the warning
            edge is set and not a finite positive number.
    """
    if via_danger_mm is None or not math.isfinite(via_danger_mm) or via_danger_mm <= 0:
        raise ValueError("Annular ring via floor must be a finite positive number")
    if pth_danger_mm is None or not math.isfinite(pth_danger_mm) or pth_danger_mm <= 0:
        raise ValueError("Annular ring PTH floor must be a finite positive number")
    if via_warning_mm is not None and (not math.isfinite(via_warning_mm) or via_warning_mm <= 0):
        raise ValueError("Annular ring via warning edge must be a finite positive number")

    results = DRCResults(rules_checked=2)
    origin = board_origin(pcb)
    copper_layers = [layer.name for layer in getattr(pcb, "copper_layers", None) or ()]
    # reason -> identities the rule could not measure.
    unmeasured: dict[str, list[str]] = {}

    for via in pcb.vias:
        if getattr(via, "via_type", None) == "micro" or getattr(via, "is_micro", False):
            continue
        identity = via_ref(via, origin)
        ring = via_ring_mm(via, _via_span(via, copper_layers))
        if ring is None:
            unmeasured.setdefault(_UNREADABLE_VIA_PADSTACK, []).append(identity)
            continue
        graded = _grade(ring, via_danger_mm, via_warning_mm)
        if graded is None:
            continue
        severity, threshold = graded
        net = _net_label(pcb, via.net_number, getattr(via, "net_name", ""))
        band = "danger floor" if severity == "error" else "warning band edge"
        results.add(
            DRCViolation(
                rule_id=RULE_ID,
                severity=severity,
                message=(
                    f"{identity} ({_net_text(net)}): annular ring {ring:.4f}mm "
                    f"is below the {threshold:.4f}mm {band}"
                ),
                location=via.position,
                actual_value=ring,
                required_value=threshold,
                items=(identity,),
                nets=(net,) if net else (),
            )
        )

    for fp in pcb.footprints:
        for index, pad in enumerate(fp.pads):
            if pad.type != _PLATED_PAD or _pad_has_no_copper(pad):
                continue
            label = _pad_label(fp, pad, index)
            ring, reason, at_chamfer = pad_ring(pad)
            if ring is None:
                assert reason is not None
                unmeasured.setdefault(reason, []).append(label)
                continue
            graded = _grade(ring, pth_danger_mm, None)
            if graded is None:
                continue
            severity, threshold = graded
            net = _net_label(pcb, pad.net_number, getattr(pad, "net_name", ""))
            results.add(
                DRCViolation(
                    rule_id=RULE_ID,
                    severity=severity,
                    message=(
                        f"PTH pad {label} ({_net_text(net)}): annular ring {ring:.4f}mm "
                        f"is below the {threshold:.4f}mm danger floor "
                        f"{pad_ring_details(pad, at_chamfer)}"
                    ),
                    location=_transform_pad_position(pad, fp),
                    actual_value=ring,
                    required_value=threshold,
                    items=(label,),
                    nets=(net,) if net else (),
                )
            )

    for reason in sorted(unmeasured):
        identities = sorted(unmeasured[reason])
        listed = ", ".join(identities[:_MAX_LISTED_IDENTITIES])
        if len(identities) > _MAX_LISTED_IDENTITIES:
            listed += f", +{len(identities) - _MAX_LISTED_IDENTITIES} more"
        results.add(
            DRCViolation(
                rule_id=INCOMPLETE_RULE_ID,
                severity="info",
                message=(
                    f"Annular ring coverage incomplete: {len(identities)} {reason} "
                    f"were not measured (this rule measures "
                    f"{', '.join(sorted(MEASURABLE_SHAPES))} pads with a centred "
                    f"round or oval drill, and vias by their own copper); their "
                    f"rings are unjudged, not cleared: {listed}"
                ),
            )
        )
    return results
