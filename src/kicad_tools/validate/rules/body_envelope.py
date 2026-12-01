"""Component body-envelope vs. authored-courtyard DRC rule (Issue #11232).

The authored ``F.CrtYd`` of a part is whatever the footprint author drew, and
KiCad's own ``courtyards_overlap`` rule only compares courtyards with each
other.  On the softstart bench two Nichicon LGU2E471MELB snap-in capacitors
carried a circular courtyard 30.50 mm in diameter and passed native DRC,
although the manufacturer allows a 31.5 mm sleeve and the body centre sits
5 mm from the pin-1 footprint origin.  Nothing in the tool could say "this
ref's real body is a 31.5 mm circle centred there, with N mm of allowance
outside it", so the shortfall was invisible until a human re-drew the
courtyard -- and a generic nominal STEP model gives the wrong answer for an
off-origin body.

This module adds an optional, per-board **body-envelope sidecar** and one
pure-Python rule that judges each declared envelope against the footprint's
own resolved courtyard.  It mirrors the ``.courtyard_waivers.json``
precedent (:mod:`kicad_tools.validate.rules.courtyard_waivers`): versioned
JSON, an explicit path wins and a malformed explicit file is a hard error,
and a malformed auto-discovered file degrades with a warning.

Sidecar (``.body_envelopes.json``, ``version == 1``)::

    {
      "version": 1,
      "envelopes": [
        {
          "ref": "C1",
          "shape": "circle",
          "center_mm": [0.0, 5.0],
          "diameter_mm": 31.5,
          "allowance_mm": 0.25,
          "drawing": "Nichicon e-LGU p.1"
        }
      ]
    }

``center_mm`` is in the footprint's *authored* (library) frame -- the frame
the front-side ``F.CrtYd`` / ``F.Fab`` graphics are drawn in -- so one
declaration serves a part however it is placed.

An entry may also carry two optional keys, ``"legends"`` (a list of silk text
that must stay visible beside the body) and ``"play_mm"`` (how far the fitted
body may shift in its plated holes).  Both are read by the
``silk_body_visibility`` rule (Issue #11237), which reuses this loader and
:func:`_body_centre_on_board` rather than declaring a body a second way; the
courtyard rule ignores them, and a file without them loads exactly as before.

Geometry.  KiCad stores a footprint on ``B.Cu`` with its local geometry
mirrored across the x axis
(:func:`kicad_tools.schema.pcb.flip_footprint_children_to_back`, verified
black-box against pcbnew 10.0.6 in #8581)::

    board = anchor + R(rotation) . M(is_back) . local

:func:`kicad_tools.geometry.courtyard._fp_transform` applies ``anchor + R``
to the *stored* local coordinates (which already carry ``M`` for a back-side
part), so the rule applies ``M`` to the declared body centre itself before
handing it to the same transform.  The body and the courtyard therefore stay
in one frame on either side, and the shortfall is rigid under rotation and
under top / bottom placement.

The required courtyard is the body circle grown by ``allowance_mm``; the
authored courtyard passes when it contains that circle.  The reported
shortfall is the *limiting* one: the largest disk centred on the body that
fits inside the courtyard falls short of the required radius by exactly that
amount, whichever side of the courtyard is nearest.  A lone ``fp_circle``
courtyard is judged analytically; every other resolvable courtyard is judged
on the polygon :func:`_courtyard_polygon` resolves.

Three outcomes per ref, never conflated: ``body_envelope_shortfall`` (error,
carries the mm), ``body_envelope_unverifiable`` (warning: a declared but
unsupported shape, a ref absent from the board, or a footprint with no
resolvable courtyard) and a pass.  Refs with no declaration are not findings;
the rule's ``body_envelope_summary`` info finding states ``N declared / M
evaluated`` so "nothing declared" can never read as "all pass".
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeGuard

from kicad_tools._shapely import require_shapely
from kicad_tools.core.types import Layer
from kicad_tools.geometry.courtyard import _courtyard_polygon, _fp_transform

from ..violations import DRCResults, DRCViolation
from .base import DRC_TOLERANCE, DRCRule

if TYPE_CHECKING:
    from kicad_tools.manufacturers import DesignRules
    from kicad_tools.schema.pcb import PCB, Footprint, FootprintGraphic

# Rule ids.  ``body_envelope_shortfall`` is the error a waiver in
# ``.kct_waivers.json`` would name (``items=(ref,)``).
BODY_ENVELOPE_SHORTFALL_RULE_ID = "body_envelope_shortfall"
BODY_ENVELOPE_UNVERIFIABLE_RULE_ID = "body_envelope_unverifiable"
BODY_ENVELOPE_SUMMARY_RULE_ID = "body_envelope_summary"

# The only schema version understood by the loader.
SUPPORTED_VERSION = 1

# The sidecar filename probed next to the board (and under ``output/``).
SIDECAR_FILENAME = ".body_envelopes.json"

# Shapes this rule can judge.  A sidecar entry with any other shape loads
# fine and is reported ``unverifiable`` by the rule -- rectangles and
# polygons are a separate follow-up.
SUPPORTED_SHAPES: frozenset[str] = frozenset({"circle"})


@dataclass(frozen=True)
class BodyEnvelope:
    """One declared maximum mechanical body envelope.

    Attributes:
        ref: Reference designator of the footprint the body is fitted to.
        shape: Envelope shape; only ``"circle"`` is judged (see
            :attr:`supported`).
        center: Body centre in the footprint's authored (library) frame, mm.
        diameter_mm: Maximum body diameter (the manufacturer's maximum, not
            the nominal).
        allowance_mm: Courtyard clearance required outside the body.
        drawing: Free-text drawing reference carried into the report.
        legends: Silk text that must stay visible beside this body (service,
            test-point and pin labels).  Optional; read by the
            ``silk_body_visibility`` rule (Issue #11237) and ignored by the
            courtyard rule.
        play_mm: How far the fitted body may shift inside its plated holes.
            Optional; ``silk_body_visibility`` judges the ink against the body
            moved this far toward it.
    """

    ref: str
    shape: str
    center: tuple[float, float]
    diameter_mm: float
    allowance_mm: float
    drawing: str
    legends: tuple[str, ...] = ()
    play_mm: float = 0.0

    @property
    def supported(self) -> bool:
        """True when :class:`BodyEnvelopeRule` can judge this shape."""
        return self.shape in SUPPORTED_SHAPES

    @property
    def required_radius_mm(self) -> float:
        """Radius the authored courtyard must contain (body + allowance)."""
        return self.diameter_mm / 2.0 + self.allowance_mm


@dataclass
class BodyEnvelopes:
    """A loaded, validated collection of body-envelope declarations."""

    entries: list[BodyEnvelope] = field(default_factory=list)

    def __len__(self) -> int:
        return len(self.entries)

    def by_ref(self) -> dict[str, BodyEnvelope]:
        """Map ``ref -> entry`` (the loader rejects duplicate refs)."""
        return {entry.ref: entry for entry in self.entries}


# ---------------------------------------------------------------------------
# Sidecar loading (mirrors courtyard_waivers.py)
# ---------------------------------------------------------------------------


def body_envelopes_from_dict(data: Any) -> BodyEnvelopes:
    """Build :class:`BodyEnvelopes` from parsed JSON data.

    Raises:
        ValueError: if the top-level structure, ``version`` or any entry is
            malformed, or two entries name the same ref.  The message names
            the offending entry's index so a human can fix the file quickly.
    """
    if not isinstance(data, dict):
        raise ValueError(f"body-envelopes file must be a JSON object, got {type(data).__name__}")

    if "version" not in data:
        raise ValueError("body-envelopes file is missing the required 'version' key")
    version = data["version"]
    if version != SUPPORTED_VERSION:
        raise ValueError(
            f"unsupported body-envelopes version {version!r} "
            f"(this build understands version {SUPPORTED_VERSION})"
        )

    raw_envelopes = data.get("envelopes", [])
    if not isinstance(raw_envelopes, list):
        raise ValueError("body-envelopes 'envelopes' must be a list")

    entries: list[BodyEnvelope] = []
    seen: set[str] = set()
    for idx, raw in enumerate(raw_envelopes):
        entry = _parse_entry(idx, raw)
        if entry.ref in seen:
            raise ValueError(f"body envelope #{idx} duplicates ref {entry.ref!r}")
        seen.add(entry.ref)
        entries.append(entry)

    return BodyEnvelopes(entries=entries)


def _positive_number(value: Any) -> TypeGuard[float]:
    """True for a finite, non-bool number (also narrows ``value`` for mypy)."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _parse_entry(idx: int, raw: Any) -> BodyEnvelope:
    """Validate and build one envelope entry, raising on any defect."""
    where = f"body envelope #{idx}"
    if not isinstance(raw, dict):
        raise ValueError(f"{where} must be an object, got {type(raw).__name__}")

    ref = raw.get("ref")
    if not isinstance(ref, str) or not ref.strip():
        raise ValueError(f"{where} is missing a non-empty string 'ref'")

    shape = raw.get("shape")
    if not isinstance(shape, str) or not shape.strip():
        raise ValueError(f"{where} is missing a non-empty string 'shape'")

    center = raw.get("center_mm")
    if (
        not isinstance(center, (list, tuple))
        or len(center) != 2
        or not all(_positive_number(c) for c in center)
    ):
        raise ValueError(f"{where} 'center_mm' must be a list of exactly 2 finite numbers")

    diameter = raw.get("diameter_mm")
    if not _positive_number(diameter) or diameter <= 0:
        raise ValueError(f"{where} 'diameter_mm' must be a positive number")

    allowance = raw.get("allowance_mm")
    if not _positive_number(allowance) or allowance < 0:
        raise ValueError(f"{where} 'allowance_mm' must be a non-negative number")

    drawing = raw.get("drawing")
    if not isinstance(drawing, str) or not drawing.strip():
        raise ValueError(f"{where} is missing a non-empty 'drawing'")

    legends = raw.get("legends", [])
    if not isinstance(legends, (list, tuple)) or not all(
        isinstance(item, str) and item.strip() for item in legends
    ):
        raise ValueError(f"{where} 'legends' must be a list of non-empty strings")

    play = raw.get("play_mm", 0.0)
    if not _positive_number(play) or play < 0:
        raise ValueError(f"{where} 'play_mm' must be a non-negative number")

    return BodyEnvelope(
        ref=ref.strip(),
        shape=shape.strip(),
        center=(float(center[0]), float(center[1])),
        diameter_mm=float(diameter),
        allowance_mm=float(allowance),
        drawing=drawing.strip(),
        legends=tuple(item.strip() for item in legends),
        play_mm=float(play),
    )


def load_body_envelopes(path: Path) -> BodyEnvelopes:
    """Load and validate a ``.body_envelopes.json`` file.

    Raises:
        ValueError: if the file is not valid JSON or fails schema validation.
    """
    try:
        data = json.loads(path.read_text())
    except json.JSONDecodeError as e:
        raise ValueError(f"parsing body-envelopes JSON: {e}") from e
    return body_envelopes_from_dict(data)


def discover_body_envelopes_sidecar(pcb_path: Path) -> Path | None:
    """Probe conventional locations for a ``.body_envelopes.json`` sidecar.

    Mirrors :func:`courtyard_waivers.discover_courtyard_waivers_sidecar`:
    the PCB directory, then a sibling ``output/`` subdir, then
    ``../output/``.  Returns the first existing candidate, else ``None``.
    """
    pcb_dir = pcb_path.parent
    candidates = [
        pcb_dir / SIDECAR_FILENAME,
        pcb_dir / "output" / SIDECAR_FILENAME,
        pcb_dir.parent / "output" / SIDECAR_FILENAME,
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


# ---------------------------------------------------------------------------
# Geometry
# ---------------------------------------------------------------------------


def _is_back_side(footprint: Footprint) -> bool:
    return footprint.layer.startswith("B.")


def _body_centre_on_board(envelope: BodyEnvelope, footprint: Footprint) -> tuple[float, float]:
    """Resolve the authored-frame body centre into board coordinates.

    Applies the back-side mirror KiCad bakes into a flipped footprint's
    stored geometry (local ``y`` negated, #8581) before the shared
    position + negated-rotation transform, so the declared centre lands in
    the same frame as the stored ``F.CrtYd`` / ``B.CrtYd`` graphics.
    """
    cx, cy = envelope.center
    if _is_back_side(footprint):
        cy = -cy
    board = _fp_transform(footprint)((cx, cy))
    return (float(board[0]), float(board[1]))


def _courtyard_layer(side: str) -> str:
    return Layer.F_CRTYD.value if side == "F" else Layer.B_CRTYD.value


def _lone_circle_courtyard(
    footprint: Footprint, side: str
) -> tuple[tuple[float, float], float] | None:
    """``(centre_board, radius)`` when the side's courtyard is one ``fp_circle``.

    ``geometry.courtyard._courtyard_polygon`` resolves such a courtyard
    through shapely's polygonal buffer, whose inradius sits ~0.2% under the
    true radius -- enough to report an exactly-fitting circle as short.  The
    analytic value is used instead, with the same graphic precedence (rect /
    poly / line first) so the two never disagree on *which* graphic is the
    courtyard.  ``None`` for anything else, or a zero/missing radius.
    """
    target = _courtyard_layer(side)
    circles: list[FootprintGraphic] = []
    for graphic in footprint.graphics:
        if graphic.layer != target:
            continue
        kind = graphic.graphic_type
        if kind == "rect" or kind == "line":
            return None
        if kind == "poly" and len(graphic.boundary_points) >= 3:
            return None
        if kind == "circle":
            circles.append(graphic)
    if not circles:
        return None
    circle = circles[0]
    if circle.center is None or not circle.radius or circle.radius <= 0:
        return None
    return _fp_transform(footprint)(circle.center), circle.radius


def _circle_witness(centre: tuple[float, float], radius: float, body: tuple[float, float]):
    """The point of the courtyard circle nearest the body -- its limiting side."""
    dx, dy = body[0] - centre[0], body[1] - centre[1]
    offset = math.hypot(dx, dy)
    if offset == 0.0:
        return (centre[0] + radius, centre[1])
    return (centre[0] + radius * dx / offset, centre[1] + radius * dy / offset)


class BodyEnvelopeRule(DRCRule):
    """Check each declared body envelope against its footprint's courtyard.

    Rule IDs generated:
        - body_envelope_shortfall: error -- the authored courtyard does not
          contain the declared body circle grown by the allowance;
          ``actual_value`` is the limiting shortfall in mm.
        - body_envelope_unverifiable: warning -- the envelope is declared but
          was not judged (unsupported shape, ref absent from the board, or no
          resolvable courtyard).
        - body_envelope_summary: info -- ``N declared / M evaluated`` with the
          per-outcome counts, emitted whenever anything is declared.
    """

    rule_id = BODY_ENVELOPE_SHORTFALL_RULE_ID
    name = "Body Envelope"
    description = (
        "Check that each declared maximum component body (plus its allowance) "
        "fits inside the footprint's authored courtyard"
    )

    def __init__(self, envelopes: BodyEnvelopes | None = None) -> None:
        """Configure the rule.

        Args:
            envelopes: Loaded ``.body_envelopes.json`` declarations.  With
                ``None`` or an empty collection the rule evaluates nothing
                (zero findings, ``rules_checked`` stays 0).
        """
        self.envelopes = envelopes

    def check(
        self,
        pcb: PCB,
        design_rules: DesignRules,
    ) -> DRCResults:
        """Judge every declared envelope against its footprint's courtyard.

        Args:
            pcb: The PCB to check
            design_rules: Design rules from the manufacturer profile
                (unused; the allowance is per entry)

        Returns:
            DRCResults containing shortfall errors, unverifiable warnings and
            one summary info finding.  Empty, with ``rules_checked == 0``,
            when no envelope is declared.
        """
        del design_rules  # the allowance is declared per entry, not a mfr rule
        results = DRCResults()
        if not self.envelopes or not self.envelopes.entries:
            # Nothing declared: the feature is optional, so no findings -- and
            # the rule does not count as having run, so this is not "all pass".
            return results

        require_shapely("body-envelope courtyard check")
        from shapely.geometry import Point, Polygon  # type: ignore[import-untyped]
        from shapely.ops import nearest_points  # type: ignore[import-untyped]

        footprints = {fp.reference: fp for fp in pcb.footprints}
        n_pass = n_shortfall = n_unverifiable = 0

        for envelope in self.envelopes.entries:
            footprint = footprints.get(envelope.ref)
            if footprint is None:
                self._unverifiable(
                    results,
                    envelope,
                    location=None,
                    layer=None,
                    message=(
                        f"{envelope.ref}: body envelope declared but no footprint with that "
                        f"reference is on the board; courtyard fit not evaluated"
                    ),
                )
                n_unverifiable += 1
                continue

            if not envelope.supported:
                self._unverifiable(
                    results,
                    envelope,
                    location=footprint.position,
                    layer=footprint.layer,
                    message=(
                        f"{envelope.ref} ({footprint.name}): body envelope shape "
                        f"{envelope.shape!r} is not supported (only "
                        f"{', '.join(sorted(SUPPORTED_SHAPES))}); courtyard fit not "
                        f"evaluated"
                    ),
                )
                n_unverifiable += 1
                continue

            judged = self._judge(envelope, footprint, Point, Polygon, nearest_points)
            if judged is None:
                self._unverifiable(
                    results,
                    envelope,
                    location=footprint.position,
                    layer=footprint.layer,
                    message=(
                        f"{envelope.ref} ({footprint.name}): body envelope declared but the "
                        f"footprint has no resolvable F.CrtYd/B.CrtYd courtyard; "
                        f"courtyard fit not evaluated"
                    ),
                )
                n_unverifiable += 1
                continue

            shortfall, witness, courtyard_layer = judged
            if shortfall > DRC_TOLERANCE:
                results.add(
                    self._shortfall(envelope, footprint, shortfall, witness, courtyard_layer)
                )
                n_shortfall += 1
            else:
                n_pass += 1

        evaluated = n_pass + n_shortfall
        if evaluated:
            results.rules_checked = 1
            results.rules_checked_by_rule[BODY_ENVELOPE_SHORTFALL_RULE_ID] = 1

        results.add(
            DRCViolation(
                rule_id=BODY_ENVELOPE_SUMMARY_RULE_ID,
                severity="info",
                message=(
                    f"Body envelopes: {len(self.envelopes)} declared / {evaluated} evaluated "
                    f"({n_pass} pass, {n_shortfall} shortfall, {n_unverifiable} unverifiable)"
                ),
            )
        )
        return results

    @staticmethod
    def _judge(
        envelope: BodyEnvelope,
        footprint: Footprint,
        Point: Any,
        Polygon: Any,
        nearest_points: Any,
    ) -> tuple[float, tuple[float, float], str] | None:
        """Return ``(shortfall_mm, limiting_point, courtyard_layer)`` or ``None``.

        ``shortfall_mm`` is ``required_radius - available_radius`` where the
        available radius is that of the largest disk centred on the body that
        fits inside the authored courtyard (negative when the body centre
        itself lies outside).  ``None`` when no courtyard resolves.
        """
        body = _body_centre_on_board(envelope, footprint)
        # The footprint's own side first, so a back-side part with only a
        # B.CrtYd resolves correctly (mirrors ConnectorEdgeAccessRule).
        sides = ("B", "F") if _is_back_side(footprint) else ("F", "B")
        for side in sides:
            circle = _lone_circle_courtyard(footprint, side)
            if circle is not None:
                centre, radius = circle
                offset = math.hypot(body[0] - centre[0], body[1] - centre[1])
                return (
                    envelope.required_radius_mm - (radius - offset),
                    _circle_witness(centre, radius, body),
                    _courtyard_layer(side),
                )
            polygon = _courtyard_polygon(footprint, side, Polygon)
            if polygon is None:
                continue
            point = Point(body)
            if polygon.covers(point):
                available = polygon.boundary.distance(point)
            else:
                available = -polygon.distance(point)
            witness = nearest_points(point, polygon.boundary)[1]
            return (
                envelope.required_radius_mm - available,
                (witness.x, witness.y),
                _courtyard_layer(side),
            )
        return None

    @staticmethod
    def _shortfall(
        envelope: BodyEnvelope,
        footprint: Footprint,
        shortfall: float,
        witness: tuple[float, float],
        courtyard_layer: str,
    ) -> DRCViolation:
        cx, cy = envelope.center
        return DRCViolation(
            rule_id=BODY_ENVELOPE_SHORTFALL_RULE_ID,
            severity="error",
            message=(
                f"{envelope.ref} ({footprint.name}): authored courtyard is "
                f"{shortfall:.3f} mm short of the declared body envelope "
                f"(circle diameter {envelope.diameter_mm:.2f} mm + "
                f"{envelope.allowance_mm:.2f} mm allowance, centre "
                f"({cx:.2f}, {cy:.2f}) mm from the footprint origin) -- grow the "
                f"courtyard by {shortfall:.3f} mm on its limiting side; drawing: "
                f"{envelope.drawing}"
            ),
            location=footprint.position,
            layer=courtyard_layer,
            actual_value=round(shortfall, 4),
            value_unit="mm",
            closest_locations=(witness,),
            items=(envelope.ref,),
        )

    @staticmethod
    def _unverifiable(
        results: DRCResults,
        envelope: BodyEnvelope,
        *,
        location: tuple[float, float] | None,
        layer: str | None,
        message: str,
    ) -> None:
        results.add(
            DRCViolation(
                rule_id=BODY_ENVELOPE_UNVERIFIABLE_RULE_ID,
                severity="warning",
                message=f"{message}; drawing: {envelope.drawing}",
                location=location,
                layer=layer,
                items=(envelope.ref,),
            )
        )
