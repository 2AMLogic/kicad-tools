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
* **An offset drill** (Issue #11903).  ``(drill ... (offset X Y))`` moves the
  copper off the hole, never the hole off the pad, so the ring is the
  shortest distance from the drill to the true copper boundary, less the
  drill's radius, signed negative once the drill reaches past the copper: a
  1.2 x 2.0 mm ``rect`` pad with a 1.0 mm drill and ``(offset 0.1 0)`` reads
  0 mm where the bounding formula says 0.1 mm.  A round drill is its centre;
  an oval drill is the segment between its two ends.  The copper is measured
  exactly -- straight sides, the quarter rounds of a ``roundrect``, a
  straight cut in place of a chamfered corner's round, the disk of a
  ``circle``, the stadium of an ``oval`` -- so a rounded corner nearer the
  drill than any side is what is graded.  Everything is laid out in the pad's
  own frame, where the copper sits on the offset and the drill on the
  anchor, so neither pad nor footprint rotation enters and ``(0.1 0)`` and
  ``(-0.1 0)`` read alike.  A drill whose centre has left the copper reads
  minus the gap back to it, so the value keeps falling with the offset and
  never turns clean again.  A centred drill keeps the closed forms above,
  which are exact there: at offset zero the two agree to 1e-9 mm on every
  measurable shape as long as the drill's centre is on the copper.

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
manufacturer, on the same via measurement: ``dimension_annular_ring`` and
``kct audit`` read :func:`via_barrel_ring_mm` too (Issue #12138), and fall
back to the via's top-level size only where this rule reports a padstack it
cannot read.  This rule is the fab-view sibling of those two -- it adds the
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
``custom`` or ``trapezoid`` pad, a pad carrying a ``padstack`` (per-layer
copper the nominal size does not describe), a pad with neither a round nor an
oval drill, and a pad whose drill offset is not a finite number.  A via whose
padstack cannot be read is reported the same way.  Info severity, because
missing coverage is not a defect of the board and must not block one whose
measured rings are clean.

Fab-view gated
--------------

Like ``tht_smd_spacing`` the rule runs only when the effective ``--mfr`` is
exactly ``jlcpcb``.  Every manufacturer uses ``pth_annular_ring`` for the same
drill, chamfer and offset measurements (Issues #11902, #11903).  For pads
outside that geometry, ``pth_annular_ring`` retains a bounding estimate for round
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

The offset measurement was compared the same way on 51 probes (Issue #11903),
with an explicit ``annular_width`` floor in a ``.kicad_dru`` so that every
probe's own figure is reported:

* Where the nearest copper is a straight side and the drill is within it, the
  two agree to the fourth decimal: ``rect`` pads (axis and diagonal offsets,
  pad and footprint rotations), a ``roundrect`` beside a rounded corner, a
  cut corner's line, and oval drills along a side of ``rect``, ``oval`` and
  ``roundrect`` pads.
* Where the nearest copper is round -- a ``circle`` pad, a rounded corner, an
  ``oval`` end -- KiCad reads 0.0047 to 0.0051 mm inside the true figure,
  about the chord error of a polygon inscribed in the copper: 0.3952 against
  0.4000 for a 2 x 2 mm ``circle`` pad with a 1.0 mm drill and 0.1 mm offset,
  0.0537 against 0.0586 at a rounded corner, 0.0717 against 0.0764 beside an
  ``oval`` end.  This rule grades the true figure.
* Where the drill reaches past the copper this rule reports the signed ring;
  KiCad never reports a negative number.  On a ``rect`` pad's straight side
  it reports the magnitude (0.1000 for -0.1000), so a 1.2 x 2.0 mm pad whose
  drill pokes 0.1 mm past it passes a 0.1000 mm floor there and fails here.
  Where the drill's centre is on or outside the copper it reports 0.0000
  (for -0.5000 and -0.9000).  Elsewhere its figure is its own: 0.2000 where
  the two near sides read -0.2000 and -0.4000, 0.0342 for -0.0500 beside a
  rounded corner, 0.1325 for -0.2172 toward a cut corner, and 0.0233 for a
  slot poking 0.1 mm past an ``oval`` end.  A drill exactly tangent to a
  round (0.0000 here) reads 0.0048 to 0.0051.
"""

from __future__ import annotations

import math
from typing import Any, NamedTuple

from kicad_tools.core.geometry import segment_to_segment_distance
from kicad_tools.geometry.copper import pad_chamfer_cut, pad_chamfered_corners

from ..copper_refs import board_origin, via_ref
from ..violations import DRCResults, DRCViolation
from .base import DRC_TOLERANCE
from .clearance import (
    _pad_has_no_copper,
    _segment_arc_distance,
    _transform_pad_position,
)

RULE_ID = "annular_ring"
INCOMPLETE_RULE_ID = "annular_ring_incomplete"

#: Pad shapes whose narrowest ring around a centred drill is the bounding
#: formula in the module docstring, and whose offset drill the exact copper
#: measures (Issue #11903).  Any other shape is reported unmeasured.
MEASURABLE_SHAPES = frozenset({"circle", "rect", "oval", "obround", "roundrect"})

#: The one measured shape a ``(chamfer ...)`` list cuts (Issue #11782).  The
#: others ignore the token, as ``pad_copper_outline`` does.
_CHAMFERED_SHAPE = "roundrect"

#: Cap on the identities listed in one ``annular_ring_incomplete`` message.
_MAX_LISTED_IDENTITIES = 10

_PLATED_PAD = "thru_hole"

_NO_MEASURABLE_DRILL = "plated pad(s) with no round or oval drill"
_PADSTACK_PAD = "plated pad(s) carrying a padstack"
_UNREADABLE_OFFSET = "plated pad(s) with an unreadable drill offset"
_UNREADABLE_VIA_PADSTACK = "via(s) with an unreadable padstack"

#: Finding-message tail naming where the narrowest copper is (Issue #11782).
_AT_CHAMFER = ", at a chamfered corner"

#: The four corners of a pad: its sign along each of the pad's own axes and
#: the angle at which its round starts, as :func:`pad_chamfered_outline` lays
#: them out (``top`` is negative y).
_CORNERS = (
    ("top_left", -1.0, -1.0, 180.0),
    ("top_right", 1.0, -1.0, 270.0),
    ("bottom_right", 1.0, 1.0, 0.0),
    ("bottom_left", -1.0, 1.0, 90.0),
)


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


def _via_span(via: Any, copper_layers: list[str]) -> list[str]:
    """Every copper layer the via's barrel passes through, top to bottom.

    A through via names only ``F.Cu`` / ``B.Cu`` in ``layers``, so the inner
    layers it spans are recovered from the board's layer order.
    """
    named = list(getattr(via, "layers", None) or ())
    if not named or not copper_layers or any(layer not in copper_layers for layer in named):
        return named
    # Outermost named layers, so a ``layers`` list that is not a pair is read
    # instead of raised on (Issue #12138).
    indices = [copper_layers.index(layer) for layer in named]
    return copper_layers[min(indices) : max(indices) + 1]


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


def via_barrel_ring_mm(via: Any, pcb: Any) -> float | None:
    """:func:`via_ring_mm` over the copper layers ``via``'s barrel crosses on ``pcb``.

    The one via measurement ``annular_ring``, ``dimension_annular_ring`` and
    ``kct audit`` share (Issue #12138).  The barrel's own span is what is
    measured: the two layers a through via names would miss thinner copper on
    the inner layers between them, and every padstack entry would count layers
    a blind via never reaches.  A via without a padstack has one diameter on
    every layer, so the board's layers are read only for a via that has one.
    """
    if not getattr(via, "padstack_sizes", None):
        return via_ring_mm(via)
    copper_layers = [layer.name for layer in getattr(pcb, "copper_layers", None) or ()]
    return via_ring_mm(via, _via_span(via, copper_layers))


def via_ring_or_nominal_mm(via: Any, pcb: Any) -> float:
    """The ring ``dimension_annular_ring`` and ``kct audit`` judge.

    :func:`via_barrel_ring_mm`, or the ring of the via's top-level size when
    its padstack cannot be read: these two callers judged that nominal size
    before they measured the padstack, and an unreadable one gives them
    nothing better.  ``annular_ring`` reports such a via as unmeasured instead.
    """
    ring = via_barrel_ring_mm(via, pcb)
    # ``is None``, never falsiness: a measured zero is a ring, and it must fail.
    return float((via.size - via.drill) / 2) if ring is None else ring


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


class _Straight(NamedTuple):
    """A straight piece of a copper boundary."""

    start: tuple[float, float]
    end: tuple[float, float]
    at_chamfer: bool = False


class _Round(NamedTuple):
    """A circular arc of a copper boundary, in the form the clearance rule's
    exact distance helpers take (centre, radius, start angle, positive sweep)."""

    cx: float
    cy: float
    radius: float
    start: float
    sweep: float


class _Copper(NamedTuple):
    """A measurable pad's copper in its own frame (Issue #11903).

    The origin is the copper's centre and the axes run along the pad's.  A
    drill offset moves the copper and leaves the hole on the pad anchor, so
    there the drill sits at minus the offset, and neither pad nor footprint
    rotation enters any measurement.
    """

    shape: str
    hx: float
    hy: float
    #: A ``roundrect``'s corner rounding, or a ``circle`` / ``oval`` end radius.
    radius: float
    chamfered: frozenset[str]
    cut: float


def _copper_of(pad: Any, width: float, height: float) -> _Copper:
    rounding = 0.0
    if pad.shape == _CHAMFERED_SHAPE:
        ratio = getattr(pad, "roundrect_rratio", 0.25)
        ratio = 0.25 if ratio is None else max(0.0, min(float(ratio), 0.5))
        rounding = ratio * min(width, height)
    elif pad.shape != "rect":
        rounding = min(width, height) / 2
    node = getattr(pad, "_sexp_node", None)
    cut = pad_chamfer_cut(node) if pad.shape == _CHAMFERED_SHAPE else 0.0
    # The cut is the stored one, uncapped, as the centred drill is graded; a
    # selected corner with no cut keeps its round, as the copper outline draws it.
    chamfered = pad_chamfered_corners(node) if cut > 0.0 else frozenset()
    return _Copper(pad.shape, width / 2, height / 2, rounding, chamfered, cut)


def _edges(copper: _Copper) -> list[_Straight | _Round]:
    """The copper's boundary: straight sides, and rounds or cuts at the corners.

    A side stops where the adjacent corner's round or cut leaves it, so no
    piece reaches past the copper into a corner that was rounded away.
    """
    hx, hy, radius = copper.hx, copper.hy, copper.radius
    if copper.shape == "circle":
        return [_Round(0.0, 0.0, radius, 0.0, math.tau)]
    if copper.shape in ("oval", "obround"):
        if hx == hy:
            return [_Round(0.0, 0.0, radius, 0.0, math.tau)]
        if hx > hy:
            a = hx - radius
            return [
                _Round(a, 0.0, radius, -math.pi / 2, math.pi),
                _Round(-a, 0.0, radius, math.pi / 2, math.pi),
                _Straight((-a, -radius), (a, -radius)),
                _Straight((-a, radius), (a, radius)),
            ]
        a = hy - radius
        return [
            _Round(0.0, a, radius, 0.0, math.pi),
            _Round(0.0, -a, radius, math.pi, math.pi),
            _Straight((-radius, -a), (-radius, a)),
            _Straight((radius, -a), (radius, a)),
        ]
    # How far each corner takes from the two sides that meet there.
    trim: dict[tuple[float, float], float] = {}
    edges: list[_Straight | _Round] = []
    for name, sx, sy, start in _CORNERS:
        if copper.shape == _CHAMFERED_SHAPE and name in copper.chamfered:
            trim[(sx, sy)] = copper.cut
            edges.append(
                _Straight(
                    (sx * hx, sy * (hy - copper.cut)),
                    (sx * (hx - copper.cut), sy * hy),
                    at_chamfer=True,
                )
            )
        elif copper.shape == _CHAMFERED_SHAPE and radius > 0.0:
            trim[(sx, sy)] = radius
            edges.append(
                _Round(
                    sx * (hx - radius), sy * (hy - radius), radius, math.radians(start), math.pi / 2
                )
            )
        else:
            trim[(sx, sy)] = 0.0
    for sx in (-1.0, 1.0):
        edges.append(
            _Straight((sx * hx, -(hy - trim[(sx, -1.0)])), (sx * hx, hy - trim[(sx, 1.0)]))
        )
    for sy in (-1.0, 1.0):
        edges.append(
            _Straight((-(hx - trim[(-1.0, sy)]), sy * hy), (hx - trim[(1.0, sy)], sy * hy))
        )
    return edges


def _contains(copper: _Copper, u: float, v: float) -> bool:
    """Whether the copper's frame point ``(u, v)`` lies on the copper."""
    hx, hy, radius = copper.hx, copper.hy, copper.radius
    if copper.shape == "circle":
        return u * u + v * v <= radius * radius
    if copper.shape in ("oval", "obround"):
        if hx >= hy:
            return math.hypot(max(abs(u) - (hx - radius), 0.0), v) <= radius
        return math.hypot(u, max(abs(v) - (hy - radius), 0.0)) <= radius
    if abs(u) > hx or abs(v) > hy:
        return False
    if copper.shape == "rect":
        return True
    for name, sx, sy, _start in _CORNERS:
        if name in copper.chamfered:
            if sx * u + sy * v > hx + hy - copper.cut:
                return False
        elif radius > 0.0:
            du = sx * u - (hx - radius)
            dv = sy * v - (hy - radius)
            if du > 0.0 and dv > 0.0 and du * du + dv * dv > radius * radius:
                return False
    return True


def _gap(
    centre: tuple[float, float], other: tuple[float, float], edge: _Straight | _Round
) -> float:
    """The unsigned distance from the segment ``centre``-``other`` to one boundary piece."""
    if isinstance(edge, _Round):
        return _segment_arc_distance(*centre, *other, tuple(edge))[0]
    return segment_to_segment_distance(*centre, *other, *edge.start, *edge.end)


def _offset_ring(
    pad: Any,
    width: float,
    height: float,
    drill_x: float,
    drill_y: float,
    ox: float,
    oy: float,
) -> tuple[float, bool]:
    """``(ring, at_chamfer)`` of a pad whose copper is offset ``(ox, oy)`` from its drill.

    The ring is the shortest distance from the drill to the copper's boundary
    less the drill's radius: a round drill is its centre, an oval one the
    segment between its two ends, both left on the pad anchor.  It goes
    negative as soon as the drill reaches past the copper.  A drill whose
    centre has left the copper entirely reads minus the gap back to it, so the
    value keeps falling as the offset grows and never turns clean again.
    """
    copper = _copper_of(pad, width, height)
    reach = abs(drill_x - drill_y) / 2
    if drill_x >= drill_y:
        centre_segment = ((-ox - reach, -oy), (-ox + reach, -oy))
    else:
        centre_segment = ((-ox, -oy - reach), (-ox, -oy + reach))
    gap, at_chamfer = min(
        (
            (_gap(*centre_segment, edge), isinstance(edge, _Straight) and edge.at_chamfer)
            for edge in _edges(copper)
        ),
        key=lambda nearest: nearest[0],
    )
    # The copper is convex: the drill's centre is on it exactly when both its ends are.
    if gap > 0.0 and not all(_contains(copper, *point) for point in centre_segment):
        gap = -gap
    return gap - min(drill_x, drill_y) / 2, at_chamfer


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
    width, height = pad.size
    ox, oy = pad.drill_offset
    if not (math.isfinite(ox) and math.isfinite(oy)):
        return PadRing(None, _UNREADABLE_OFFSET, False)
    if ox != 0.0 or oy != 0.0:
        ring, at_chamfer = _offset_ring(
            pad, float(width), float(height), drill_x, drill_y, float(ox), float(oy)
        )
        # A malformed size, the way the centred path reports one.
        return (
            PadRing(math.nan, None, False) if math.isnan(ring) else PadRing(ring, None, at_chamfer)
        )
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
    # reason -> identities the rule could not measure.
    unmeasured: dict[str, list[str]] = {}

    for via in pcb.vias:
        if getattr(via, "via_type", None) == "micro" or getattr(via, "is_micro", False):
            continue
        identity = via_ref(via, origin)
        ring = via_barrel_ring_mm(via, pcb)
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
                    f"{', '.join(sorted(MEASURABLE_SHAPES))} pads with a round or oval "
                    f"drill, and vias by their own copper); their "
                    f"rings are unjudged, not cleared: {listed}"
                ),
            )
        )
    return results
