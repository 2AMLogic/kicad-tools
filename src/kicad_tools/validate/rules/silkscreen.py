"""Silkscreen validation rules.

This module implements DRC checks for silkscreen elements:
- Minimum line width
- Minimum text height and stroke thickness
- Silkscreen-over-pad detection (legacy centroid heuristic)
- Silkscreen-over-copper detection on pads and untented vias
- Silkscreen-over-silkscreen detection (geometric, silk vs silk)
- Silkscreen-to-edge clearance (geometric, vs Edge.Cuts outline)
- Silkscreen geometry coverage (which silk primitives were NOT modeled)

**Modeled silk geometry.**  :func:`_stroke_geometry` builds the printed ink
for lines, rectangles, circles, arcs, polygons and cubic Bézier curves. Filled
rectangles, circles and polygons can print even with zero stroke width. Primitives outside
:data:`MODELED_SILK_GRAPHIC_TYPES` contribute no geometry at all; rather than
letting that silence read as a clean board, :func:`check_silk_coverage`
reports each one as an ``info`` finding.

**Cross-gate counting model.**  The three geometric checks are designed to be
count-comparable with ``kicad-cli pcb drc``, which is used as kct's referee at
manufacturing sign-off.  Each emits **one violation per colliding pair**:
``silk_over_copper`` per (silk item, pad or via), ``silk_overlap`` per
unordered (silk item, silk item), ``silk_edge_clearance`` per (silk item,
outline) -- the outline being a single object, so that one is per silk item.
A count mismatch against kicad-cli is therefore a bug to investigate, not a
convention difference to explain away.  See #4612 for the measured parity table.
"""

from __future__ import annotations

import fnmatch
import math
import re
import sys
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from itertools import pairwise
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, NamedTuple

from kicad_tools._shapely import require_shapely

from ..violations import DRCResults, DRCViolation
from .base import DRC_TOLERANCE

if TYPE_CHECKING:
    from kicad_tools.schema.pcb import (
        PCB,
        BoardGraphic,
        Footprint,
        FootprintGraphic,
        Pad,
        Setup,
        Via,
        Zone,
    )

    from ...manufacturers import DesignRules
    from .body_envelope import BodyEnvelopes

# A shapely geometry.  shapely is dynamically imported (core dependency, see
# ``_shapely``) and has no first-class stubs in this project, so geometries are
# typed as ``Any`` -- matching the convention in ``clearance.py``.
_Geometry = Any
_Transform = Callable[[tuple[float, float]], tuple[float, float]]

# Silkscreen layer names
SILKSCREEN_LAYERS = ("F.SilkS", "B.SilkS", "F.Silkscreen", "B.Silkscreen")

# Front/back silkscreen layer groupings, used to pair silk geometry with the
# pad copper apertures on the matching side.
FRONT_SILK_LAYERS = ("F.SilkS", "F.Silkscreen")
BACK_SILK_LAYERS = ("B.SilkS", "B.Silkscreen")

# Minimum silk-to-board-edge clearance (mm).  There is no dedicated profile
# field for silk-to-edge; this named constant keeps the intent explicit and
# distinct from the (stricter) copper-to-edge rule.  0.2 mm matches common
# fab silk-to-edge specs and kicad-cli's default ``silk_edge_clearance``.
#
# Issue #5240: the value itself lives in ``kicad_tools.silkscreen._silk_defaults``
# (a dependency-free leaf module) so ``kicad_tools.cli.parser`` can read it for
# a ``--help`` default without importing this module's (and this package's)
# full transitive chain.  Re-exported here unchanged for existing callers.
from kicad_tools.silkscreen._silk_defaults import (  # noqa: E402
    SILK_EDGE_CLEARANCE_MM,
    SILK_HOLE_CLEARANCE_MM,
)

# Per-character advance widths for KiCad's stroke font, in quanta of
# ``size / 21`` (KiCad quantizes glyph advances to 1/21 of the font size --
# every measured advance landed on an exact integer multiple).  The text
# bounding box used to approximate a whole string as
# ``0.7 * size * len(text) + thickness`` (Issue #9515): a single average that
# under-covered KiCad's plotted ink badly for wide glyphs and long digit runs
# (measured under-coverage: "ABCD" +0.77 mm, "1234567890" +2.14 mm,
# "MMMMMMMMMM" +3.95 mm at 1.0 mm / 0.15 mm), which loosened
# ``silk_over_copper`` / ``silk_overlap`` / ``silk_hole_overlap`` -- a pad or
# silk item inside KiCad's ink but outside the box is silently missed, and
# since #9433 honours justification the whole error lands at the far end of a
# justified label.
#
# The table below was measured by plotting probe ``gr_text`` strings on
# F.SilkS with kicad-cli 10.0.6 (the pinned CI image) and scanning the gerber
# stroke vertices plus the round aperture diameter: for every probed glyph the
# plotted ink width of a repeated-glyph string is exactly
# ``(n - 1) * advance + ink``, and all advances are integer quanta.
# Advance measures pen travel. The first and last glyphs' side bearings
# locate the horizontal stroke endpoints inside that travel. The tables
# describe ordinary single-line stroke text; other fonts/styles are unmeasured.
#
# Issue #9754 completed the printable-ASCII set: the remaining twenty
# punctuation glyphs (``# @ & $ * = < > [ ] { } " , ; | ^ ` ~ \``) measured
# the same way all advance at most 27 quanta (``@`` widest), so
# :data:`_TEXT_ADVANCE_DEFAULT_QUANTA` is a measured bound over *every*
# printable-ASCII glyph, not just the widest measured one.  Only non-ASCII
# code points (and the unmeasured fonts/styles above) fall back to it.
_TEXT_CHAR_ADVANCE_QUANTA: dict[str, int] = {
    # uppercase (advance quanta; 'M'/'W' widest at 24)
    "A": 18,
    "B": 21,
    "C": 21,
    "D": 21,
    "E": 19,
    "F": 18,
    "G": 21,
    "H": 22,
    "I": 10,
    "J": 16,
    "K": 21,
    "L": 17,
    "M": 24,
    "N": 22,
    "O": 22,
    "P": 21,
    "Q": 22,
    "R": 21,
    "S": 20,
    "T": 16,
    "U": 22,
    "V": 18,
    "W": 24,
    "X": 20,
    "Y": 18,
    "Z": 20,
    # digits are uniform in KiCad's stroke font
    "0": 20,
    "1": 20,
    "2": 20,
    "3": 20,
    "4": 20,
    "5": 20,
    "6": 20,
    "7": 20,
    "8": 20,
    "9": 20,
    # lowercase ('m' widest at 28; i/j narrow like 'I')
    "a": 19,
    "b": 19,
    "c": 18,
    "d": 19,
    "e": 18,
    "f": 12,
    "g": 19,
    "h": 19,
    "i": 10,
    "j": 10,
    "k": 17,
    "l": 11,
    "m": 28,
    "n": 19,
    "o": 19,
    "p": 19,
    "q": 19,
    "r": 13,
    "s": 17,
    "t": 12,
    "u": 19,
    "v": 16,
    "w": 22,
    "x": 17,
    "y": 16,
    "z": 17,
    # symbols and space (measured)
    "!": 10,
    "%": 24,
    "'": 10,
    "(": 14,
    ")": 14,
    "+": 26,
    "-": 26,
    ".": 10,
    "/": 22,
    ":": 10,
    "?": 18,
    "_": 16,
    " ": 16,
    # remaining printable-ASCII punctuation (measured, Issue #9754;
    # '@' widest at 27)
    "#": 21,
    "@": 27,
    "&": 26,
    "$": 20,
    "*": 16,
    "=": 26,
    "<": 26,
    ">": 26,
    "[": 14,
    "]": 14,
    "{": 14,
    "}": 14,
    '"': 16,
    ",": 10,
    ";": 10,
    "|": 20,
    "^": 12,
    "~": 15,
    "`": 8,
    "\\": 14,
}
#: Advance for glyphs not in the measured set.  Since #9754 measured the
#: remaining printable-ASCII punctuation, this is a measured bound over
#: every printable-ASCII glyph (the widest advance is lowercase ``m`` at 28);
#: only non-ASCII code points and unmeasured fonts/styles fall back to it.
_TEXT_ADVANCE_DEFAULT_QUANTA = 28

# Side bearings (left, right) in size/21 units, from centred single-glyph
# Gerber extrema after subtracting the round aperture. Unmeasured glyphs
# keep their entire advance. Allow 0.005 mm at each edge for rounding.
# The #9754 punctuation glyphs join the matching groups; ``\`` is the one
# measured glyph whose ink overhangs its advance cell (bearings -2/-2), and
# the single-stroke ``I`` and ``|`` are the only glyphs whose bearings
# consume their whole advance (5+5 = 10 and 10+10 = 20).
_TEXT_BEARINGS = {
    glyph: bearings
    for bearings, glyphs in (
        ((4, 5), "adgq"),
        ((5, 4), "bkpBDEKPR&"),
        ((4, 4), "ceiosCGOS015689!%'.:?@$\",;"),
        ((2, 2), "ftATVY/#^"),
        ((5, 5), "hmnuHIMNU+-=<>"),
        ((1, 4), "j"),
        ((5, 3), "lF("),
        ((5, 2), "rL"),
        ((3, 3), "vwxyzWXZ7*"),
        ((3, 5), "J)"),
        ((4, 3), "Q4{"),
        ((3, 4), "23}"),
        ((6, 3), "["),
        ((3, 6), "]"),
        ((2, 3), "~`"),
        ((10, 10), "|"),
        ((-2, -2), "\\"),
    )
    for glyph in glyphs
}
_TEXT_WIDTH_GUARD_MM = 0.01

# Stroke width the text bounding box assumes when the board authors none
# (``font_thickness is None``, Issue #11618).  A geometric stand-in, not a
# plotted value: it keeps the box the Issue #9433 fits were measured with, and
# the guard bands absorb the difference to KiCad's size-derived default.
_ASSUMED_STROKE_MM = 0.15

# Floating-point tolerance for clearance comparisons (0.1 micron), matching
# ``edge.py``'s ``_CLEARANCE_EPSILON_MM``.
_CLEARANCE_EPSILON_MM = 1e-4

# Minimum silk/aperture overlap area (mm^2) before ``silk_over_copper`` fires.
# The text bounding box is an axis-aligned over-approximation of the true
# stroked glyph outline, so a glyph whose real ink clears a pad can still
# produce a hairline (corner-only) AABB intersection.  Requiring a small but
# non-trivial overlap area suppresses those approximation artifacts while still
# catching genuine silk-over-copper (which overlaps by far more than this).
# Calibrated against boards 00-07 vs kicad-cli: genuine silk-over-copper
# findings overlap by >= 0.089 mm^2, whereas the stm32 U2 corner artifact
# overlaps by exactly 0.01 mm^2; a 0.05 mm^2 gate separates them with wide
# margin and drops no real finding.
_MIN_OVERLAP_AREA_MM2 = 0.05

# Minimum silk/silk overlap area (mm^2) before ``silk_overlap`` fires.
# A SIBLING of ``_MIN_OVERLAP_AREA_MM2`` rather than a reuse of it, because the
# calibration genuinely differs: silk-over-copper always pairs a silk element
# with a comparatively large pad aperture, whereas silk-over-silk routinely
# pairs two thin strokes.  Two minimum-width (0.15 mm) silk lines crossing at
# right angles overlap by only 0.0225 mm^2 -- well under the 0.05 mm^2 copper
# gate -- so reusing that constant would silently drop the single most obvious
# silk_overlap case.  0.005 mm^2 keeps right-angle stroke crossings (4.5x
# margin) while still rejecting numerically-degenerate hairline touches between
# two axis-aligned text bounding boxes.
_MIN_SILK_OVERLAP_AREA_MM2 = 0.005

# Silk graphic primitives whose printed ink :func:`_stroke_geometry` models.
# ``poly`` joined the set in #5811 (filled and outline, both fill states).
# Anything outside this set contributes NO geometry to the clearance checks,
# which is a coverage gap, not a clean result -- :func:`check_silk_coverage`
# reports each occurrence so it cannot pass unnoticed.
MODELED_SILK_GRAPHIC_TYPES = ("line", "rect", "poly", "circle", "arc", "curve")

#: Rule id for the coverage advisory emitted per unmodeled silk primitive.
SILK_GEOMETRY_UNMODELED_RULE_ID = "silk_geometry_unmodeled"


def is_silkscreen_layer(layer: str) -> bool:
    """Check if a layer is a silkscreen layer."""
    return layer in SILKSCREEN_LAYERS


def is_library_footprint(footprint: Footprint) -> bool:
    """Check if a footprint comes from a standard KiCad library.

    A footprint is considered a library footprint if its ``name`` field
    contains a colon separator (e.g., ``Capacitor_SMD:C_0402_1005Metric``).
    Footprints placed from custom libraries or edited in-place typically
    lose this prefix.

    Args:
        footprint: The footprint to check.

    Returns:
        True if the footprint appears to originate from a KiCad library.
    """
    return ":" in footprint.name


def _graphic_descriptor(prefix: str, graphic: Any) -> str:
    """Item descriptor that pins a finding to *one* silk primitive (Issue #5946).

    ``fp_line`` alone names the primitive *type*, so every under-width line of
    one footprint shared a finding key (and, since they report the footprint
    origin as their location, an evidence hash too): waiving one waived them
    all, and a newly drawn under-width line on that footprint was silently
    covered by the old waiver.  Appending the primitive's own geometry -- in
    its native frame (footprint-local for ``fp_*``), so the key survives the
    footprint being moved or rotated -- makes the key name the line itself.

    The descriptor avoids ``,`` and ``|`` (the finding-key separators).
    """

    def fmt(point: tuple[float, float] | None) -> str | None:
        if point is None:
            return None
        x = round(float(point[0]), 3) + 0.0
        y = round(float(point[1]), 3) + 0.0
        return f"{x:g}/{y:g}"

    gtype = graphic.graphic_type
    if gtype in ("poly", "curve") and graphic.boundary_points:
        pts = list(graphic.boundary_points)
    elif gtype == "circle":
        pts = [getattr(graphic, "center", None), graphic.end]
    elif gtype == "arc":
        pts = [graphic.start, getattr(graphic, "mid", None), graphic.end]
    else:
        pts = [graphic.start, graphic.end]
    geometry = "~".join(f for f in (fmt(p) for p in pts) if f is not None)
    return f"{prefix}_{gtype}@{geometry}" if geometry else f"{prefix}_{gtype}"


def check_silkscreen_line_width(
    pcb: PCB,
    design_rules: DesignRules,
    *,
    suppress_library: bool = False,
) -> DRCResults:
    """Check silkscreen line width against minimum.

    Checks both:
    - Board-level graphics (gr_line, gr_rect, etc.) on silkscreen layers
    - Footprint graphics (fp_line, fp_rect, etc.) on silkscreen layers

    Args:
        pcb: The PCB to check
        design_rules: Design rules with min_silkscreen_width_mm
        suppress_library: If True, suppress warnings for footprints that
            originate from standard KiCad libraries (name contains ``:``)

    Returns:
        DRCResults containing any violations
    """
    results = DRCResults(rules_checked=1)
    min_width = design_rules.min_silkscreen_width_mm
    # Operator ruling 2026-11-20 (#9795, Issue #9798): below-minimum silk
    # line width is an error under the jlcpcb profiles.
    severity = (
        "error" if bool(getattr(design_rules, "silk_minimums_are_error", False)) else "warning"
    )

    # Check board-level graphics (never suppressed -- no footprint context)
    to_board = _board_frame_shift(pcb)
    for graphic in pcb.graphics:
        if not is_silkscreen_layer(graphic.layer):
            continue
        if graphic.stroke_width < min_width and graphic.stroke_width > 0:
            results.add(
                DRCViolation(
                    rule_id="silkscreen_line_width",
                    severity=severity,
                    message=(
                        f"Silkscreen line width {graphic.stroke_width:.2f}mm "
                        f"< minimum {min_width:.2f}mm"
                    ),
                    location=to_board(_graphic_anchor(graphic)),
                    layer=graphic.layer,
                    actual_value=graphic.stroke_width,
                    required_value=min_width,
                    items=(_graphic_descriptor("gr", graphic),),
                )
            )

    # Check footprint graphics
    for footprint in pcb.footprints:
        if suppress_library and is_library_footprint(footprint):
            # Count suppressed violations for this footprint instead of reporting
            for graphic in footprint.graphics:
                if not is_silkscreen_layer(graphic.layer):
                    continue
                if graphic.stroke_width < min_width and graphic.stroke_width > 0:
                    results.suppressed_count += 1
            continue

        for graphic in footprint.graphics:
            if not is_silkscreen_layer(graphic.layer):
                continue
            if graphic.stroke_width < min_width and graphic.stroke_width > 0:
                results.add(
                    DRCViolation(
                        rule_id="silkscreen_line_width",
                        severity=severity,
                        message=(
                            f"Silkscreen line width {graphic.stroke_width:.2f}mm "
                            f"< minimum {min_width:.2f}mm on {footprint.reference}"
                        ),
                        location=footprint.position,
                        layer=graphic.layer,
                        actual_value=graphic.stroke_width,
                        required_value=min_width,
                        items=(footprint.reference, _graphic_descriptor("fp", graphic)),
                    )
                )

    return results


def check_silkscreen_text_height(
    pcb: PCB,
    design_rules: DesignRules,
    *,
    suppress_library: bool = False,
) -> DRCResults:
    """Check silkscreen text height against minimum.

    Checks both:
    - Board-level text (gr_text) on silkscreen layers
    - Footprint text (fp_text) on silkscreen layers

    Reference designators are held to
    ``design_rules.min_silkscreen_reference_height_mm`` -- the fab floor unless
    the project declared a smaller designator height (Issue #9448).  Every
    other text keeps the fab floor.

    Args:
        pcb: The PCB to check
        design_rules: Design rules with min_silkscreen_height_mm
        suppress_library: If True, suppress warnings for footprints that
            originate from standard KiCad libraries (name contains ``:``)

    Returns:
        DRCResults containing any violations
    """
    results = DRCResults(rules_checked=1)
    min_height = design_rules.min_silkscreen_height_mm
    min_reference_height = design_rules.min_silkscreen_reference_height_mm
    # Operator ruling 2026-11-20 (#9795, Issue #9798): below-minimum silk
    # text height is an error under the jlcpcb profiles.
    severity = (
        "error" if bool(getattr(design_rules, "silk_minimums_are_error", False)) else "warning"
    )

    # Check board-level text (never suppressed -- no footprint context)
    for text in pcb.texts:
        if not is_silkscreen_layer(text.layer):
            continue
        if text.hidden:
            continue
        if text.font_height < min_height:
            results.add(
                DRCViolation(
                    rule_id="silkscreen_text_height",
                    severity=severity,
                    message=(
                        f"Silkscreen text height {text.font_height:.2f}mm "
                        f"< minimum {min_height:.2f}mm"
                    ),
                    location=text.position,
                    layer=text.layer,
                    actual_value=text.font_height,
                    required_value=min_height,
                    items=(text.text[:20] if text.text else "gr_text",),
                )
            )

    # Check footprint text
    for footprint in pcb.footprints:
        if suppress_library and is_library_footprint(footprint):
            # Count suppressed violations for this footprint
            for fp_text in footprint.texts:
                if not is_silkscreen_layer(fp_text.layer):
                    continue
                if fp_text.hidden:
                    continue
                floor = min_reference_height if fp_text.text_type == "reference" else min_height
                if fp_text.font_height < floor:
                    results.suppressed_count += 1
            continue

        for fp_text in footprint.texts:
            if not is_silkscreen_layer(fp_text.layer):
                continue
            if fp_text.hidden:
                continue
            floor = min_reference_height if fp_text.text_type == "reference" else min_height
            if fp_text.font_height < floor:
                # Build descriptive item name
                if fp_text.text_type == "reference":
                    item_name = f"{footprint.reference} (reference)"
                elif fp_text.text_type == "value":
                    item_name = f"{footprint.reference} (value)"
                else:
                    item_name = f"{footprint.reference} ({fp_text.text_type})"

                results.add(
                    DRCViolation(
                        rule_id="silkscreen_text_height",
                        severity=severity,
                        message=(
                            f"Silkscreen text height {fp_text.font_height:.2f}mm "
                            f"< minimum {floor:.2f}mm on {footprint.reference}"
                        ),
                        location=footprint.position,
                        layer=fp_text.layer,
                        actual_value=fp_text.font_height,
                        required_value=floor,
                        items=(item_name,),
                    )
                )

    return results


def check_silkscreen_text_thickness(
    pcb: PCB,
    design_rules: DesignRules,
    *,
    suppress_library: bool = False,
) -> DRCResults:
    """Check silkscreen text stroke thickness against the fab minimum (#7228).

    The text-thickness sibling of :func:`check_silkscreen_text_height`: a
    visible silk text (board-level ``gr_text`` or footprint text) whose
    ``font_thickness`` is below ``design_rules.min_silkscreen_width_mm``
    prints too thin to be reliable.  Hidden text is skipped, and so is text
    whose file authors no ``(thickness ...)``: KiCad plots that at a default
    the board does not record, so there is no stroke to measure (Issue
    #11618).

    Args:
        pcb: The PCB to check
        design_rules: Design rules with min_silkscreen_width_mm
        suppress_library: If True, suppress warnings for footprints that
            originate from standard KiCad libraries (name contains ``:``)

    Returns:
        DRCResults containing any ``silkscreen_text_thickness`` warnings
    """
    results = DRCResults(rules_checked=1)
    min_thickness = design_rules.min_silkscreen_width_mm
    # Operator ruling 2026-11-20 (#9795, Issue #9798): below-minimum silk
    # text stroke is an error under the jlcpcb profiles.
    severity = (
        "error" if bool(getattr(design_rules, "silk_minimums_are_error", False)) else "warning"
    )

    def too_thin(thickness: float) -> bool:
        return thickness < min_thickness - _CLEARANCE_EPSILON_MM

    for text in pcb.texts:
        if not is_silkscreen_layer(text.layer) or text.hidden:
            continue
        thickness = text.font_thickness
        if thickness is not None and too_thin(thickness):
            results.add(
                DRCViolation(
                    rule_id="silkscreen_text_thickness",
                    severity=severity,
                    message=(
                        f"Silkscreen text thickness {thickness:.2f}mm "
                        f"< minimum {min_thickness:.2f}mm"
                    ),
                    location=text.position,
                    layer=text.layer,
                    actual_value=thickness,
                    required_value=min_thickness,
                    items=(text.text[:20] if text.text else "gr_text",),
                )
            )

    for footprint in pcb.footprints:
        library = suppress_library and is_library_footprint(footprint)
        for fp_text in footprint.texts:
            if not is_silkscreen_layer(fp_text.layer) or fp_text.hidden:
                continue
            thickness = fp_text.font_thickness
            if thickness is None or not too_thin(thickness):
                continue
            if library:
                results.suppressed_count += 1
                continue
            results.add(
                DRCViolation(
                    rule_id="silkscreen_text_thickness",
                    severity=severity,
                    message=(
                        f"Silkscreen text thickness {thickness:.2f}mm "
                        f"< minimum {min_thickness:.2f}mm on {footprint.reference}"
                    ),
                    location=footprint.position,
                    layer=fp_text.layer,
                    actual_value=thickness,
                    required_value=min_thickness,
                    items=(f"{footprint.reference} ({fp_text.text_type})",),
                )
            )

    return results


def check_silkscreen_over_pads(
    pcb: PCB,
    design_rules: DesignRules,
) -> DRCResults:
    """Check for silkscreen elements overlapping exposed pads.

    This is a simplified check that warns when silkscreen elements
    exist on the same layer as SMD pads in the footprint. A full
    geometric overlap check would require more complex calculations.

    For now, this checks footprint text that might overlap pads by
    checking if the text position is within the pad area.

    Args:
        pcb: The PCB to check
        design_rules: Design rules (not currently used for this check)

    Returns:
        DRCResults containing any warnings
    """
    results = DRCResults(rules_checked=1)
    # Operator ruling 2026-11-20 (#9795, Issue #9798): silk on exposed pads
    # is an error under the jlcpcb profiles.
    severity = (
        "error" if bool(getattr(design_rules, "silk_exposed_copper_is_error", False)) else "warning"
    )

    for footprint in pcb.footprints:
        # Get exposed pads (SMD pads are always exposed)
        exposed_pads = [pad for pad in footprint.pads if pad.type == "smd"]

        if not exposed_pads:
            continue

        # Determine silkscreen layer for this footprint side
        if footprint.layer == "F.Cu":
            silk_layer = ("F.SilkS", "F.Silkscreen")
        else:
            silk_layer = ("B.SilkS", "B.Silkscreen")

        # Check footprint text elements
        for fp_text in footprint.texts:
            if fp_text.layer not in silk_layer:
                continue
            if fp_text.hidden:
                continue

            # Simple overlap check: see if text center is close to any pad
            # This is a simplified heuristic - full overlap detection would
            # require computing bounding boxes and intersections
            for pad in exposed_pads:
                # Calculate distance from text to pad center
                dx = fp_text.position[0] - pad.position[0]
                dy = fp_text.position[1] - pad.position[1]

                # Text is considered "over" pad if within half the pad size
                pad_half_width = pad.size[0] / 2
                pad_half_height = pad.size[1] / 2

                if abs(dx) < pad_half_width and abs(dy) < pad_half_height:
                    results.add(
                        DRCViolation(
                            rule_id="silkscreen_over_pad",
                            severity=severity,
                            message=(
                                f"Silkscreen text may overlap exposed pad on {footprint.reference}"
                            ),
                            location=footprint.position,
                            layer=fp_text.layer,
                            items=(footprint.reference, f"pad {pad.number}"),
                        )
                    )
                    break  # Only report once per text element

    return results


# ---------------------------------------------------------------------------
# Geometric silk checks (silk_over_copper, silk_edge_clearance)
# ---------------------------------------------------------------------------
#
# Footprint silk text/graphic coordinates are footprint-LOCAL.  To get board
# coordinates we apply the same transform as ``EdgeClearanceRule._check_pads``
# (``edge.py:193-207``): rotate by ``radians(-footprint.rotation)`` (KiCad
# negates the orientation angle vs CCW math, verified in #3739) then translate
# by ``footprint.position``.  Board-level text/graphics are already
# board-relative -- no transform needed.


def _silk_side(layer: str) -> str | None:
    """Return ``"F"`` / ``"B"`` for a silk layer, else ``None``."""
    if layer in FRONT_SILK_LAYERS:
        return "F"
    if layer in BACK_SILK_LAYERS:
        return "B"
    return None


def _shared_endpoint(
    ends_a: tuple[tuple[float, float], tuple[float, float]],
    ends_b: tuple[tuple[float, float], tuple[float, float]],
    epsilon: float = _CLEARANCE_EPSILON_MM,
) -> tuple[float, float] | None:
    """Return the single point shared by two 2-endpoint segments, if any.

    Endpoints are matched by **distance within ``epsilon``**, not exact
    equality -- real-world footprint outlines routinely have nominally-shared
    corner coordinates that differ by a few ULPs (independent rounding at
    export time), which exact tuple equality misses (#4987).  ``epsilon``
    mirrors ``_CLEARANCE_EPSILON_MM`` (0.1 micron), several orders of
    magnitude below any manufacturing tolerance.

    Returns ``None`` when zero or **more than one** endpoint pair matches --
    two segments that coincide at both endpoints (a duplicate line) are not a
    single-point join and must still be treated as a real overlap.
    """
    matched: list[tuple[float, float]] = []
    used_b: set[int] = set()
    for pa in ends_a:
        for j, pb in enumerate(ends_b):
            if j in used_b:
                continue
            if math.dist(pa, pb) <= epsilon:
                matched.append(pa)
                used_b.add(j)
                break
    if len(matched) == 1:
        return matched[0]
    return None


def _t_joint_point(
    ends_a: tuple[tuple[float, float], tuple[float, float]],
    ends_b: tuple[tuple[float, float], tuple[float, float]],
    epsilon: float = _CLEARANCE_EPSILON_MM,
) -> tuple[float, float] | None:
    """Return the point where exactly one segment's endpoint lands on the other.

    A T-joint (one line ending mid-span on another) is one drawing, like a
    corner, but has no *shared* endpoint (#8090).  Returns ``None`` unless
    exactly one endpoint of either segment lies within ``epsilon`` of the other
    segment and the segments are not collinear -- so a line lying along
    another (both endpoints on it, or collinear overlap) and an X-crossing
    (no endpoint on the other line) still count as real overlaps.
    """

    def on_segment(p: tuple[float, float], seg: tuple[tuple[float, float], ...]) -> bool:
        (x1, y1), (x2, y2) = seg
        dx, dy = x2 - x1, y2 - y1
        length_sq = dx * dx + dy * dy
        if length_sq == 0.0:
            return math.dist(p, seg[0]) <= epsilon
        t = max(0.0, min(1.0, ((p[0] - x1) * dx + (p[1] - y1) * dy) / length_sq))
        return math.dist(p, (x1 + t * dx, y1 + t * dy)) <= epsilon

    da = (ends_a[1][0] - ends_a[0][0], ends_a[1][1] - ends_a[0][1])
    db = (ends_b[1][0] - ends_b[0][0], ends_b[1][1] - ends_b[0][1])
    if abs(da[0] * db[1] - da[1] * db[0]) <= 1e-9 * math.hypot(*da) * math.hypot(*db):
        return None
    candidates = [p for p in ends_a if on_segment(p, ends_b)]
    candidates += [p for p in ends_b if on_segment(p, ends_a)]
    return candidates[0] if len(candidates) == 1 else None


def _line_rect_contact(
    ends: tuple[tuple[float, float], tuple[float, float]],
    ring: list[tuple[float, float]],
    epsilon: float = _CLEARANCE_EPSILON_MM,
) -> tuple[float, float] | None:
    """Return the line endpoint resting on a rect outline, if exactly one does.

    A lead line ending on its own footprint's body rectangle is one drawing
    (#8159).  ``None`` when zero or both endpoints touch the ring, so a line
    crossing the outline or running along an edge still counts as an overlap.
    """
    from shapely.geometry import LineString, Point  # type: ignore[import-untyped]

    outline = LineString(ring)
    touching = [p for p in ends if outline.distance(Point(p)) <= epsilon]
    return touching[0] if len(touching) == 1 else None


def _fp_transform(footprint: Footprint) -> _Transform:
    """Return a ``(x, y) -> (X, Y)`` local->board transform for a footprint."""
    fp_x, fp_y = footprint.position
    fp_rotation = math.radians(-footprint.rotation)
    cos_rot = math.cos(fp_rotation)
    sin_rot = math.sin(fp_rotation)

    def transform(point: tuple[float, float]) -> tuple[float, float]:
        lx, ly = point
        return (
            fp_x + (lx * cos_rot - ly * sin_rot),
            fp_y + (lx * sin_rot + ly * cos_rot),
        )

    return transform


def _footprint_text_drawn_angle(angle: float, keep_upright: bool) -> float:
    """Angle KiCad actually draws a footprint text at (Issue #9433).

    Footprint text without ``(unlocked yes)`` is kept upright: for a stored
    absolute angle in (90, 270] KiCad draws it turned by 180 degrees while
    keeping the ``justify`` tokens as written, so the ink lands on the other
    side of the anchor.  Unlocked text, and every angle outside that range,
    is drawn as stored.  Board ``gr_text`` is not affected -- do not use this
    for it.
    """
    if keep_upright and 90.0 < (angle % 360.0) <= 270.0:
        return angle - 180.0
    return angle


def _text_bbox_geometry(
    text: str,
    font_size: tuple[float, float],
    font_thickness: float | None,
    center: tuple[float, float],
    angle: float = 0.0,
    justify: Sequence[str] = (),
) -> _Geometry | None:
    """Build a shapely box approximating a stroked-text bounding box.

    ``center`` is the board-coordinate text anchor. Side bearings place the
    ink within the justified run. Mirroring reflects the horizontal interval
    about the anchor before rotation. ``angle`` is the absolute
    board-frame text angle in KiCad degrees (positive turns toward negative
    board y); the default ``0`` yields the axis-aligned box.  Returns ``None``
    for empty text.  A ``None`` ``font_thickness`` (the board authors no
    stroke) is drawn at ``_ASSUMED_STROKE_MM``.
    """
    from shapely.affinity import rotate  # type: ignore[import-untyped]
    from shapely.geometry import box

    if not text:
        return None
    stroke = _ASSUMED_STROKE_MM if font_thickness is None else font_thickness
    quantum = font_size[0] / 21.0
    advance = quantum * sum(
        _TEXT_CHAR_ADVANCE_QUANTA.get(c, _TEXT_ADVANCE_DEFAULT_QUANTA) for c in text
    )
    left = quantum * _TEXT_BEARINGS.get(text[0], (0, 0))[0]
    right = quantum * _TEXT_BEARINGS.get(text[-1], (0, 0))[1]
    aperture = min(stroke, min(font_size) / 4)
    width = advance - left - right + aperture + _TEXT_WIDTH_GUARD_MM
    height = font_size[1] + stroke
    cx, cy = center
    offset = (left - right) / 2
    # Plotted left/right strings shift from their centred positions by half
    # the advance plus 0.6579 aperture diameters (0.098684 mm at 0.15 mm).
    shift = advance / 2 + 0.6579 * aperture
    if "left" in justify:
        offset += shift
    elif "right" in justify:
        offset -= shift
    cx += -offset if "mirror" in justify else offset
    # Board y grows downward: ``top`` anchors the top edge, box extends +y.
    if "top" in justify:
        cy += height / 2.0
    elif "bottom" in justify:
        cy -= height / 2.0
    geom = box(
        cx - width / 2.0,
        cy - height / 2.0,
        cx + width / 2.0,
        cy + height / 2.0,
    )
    return rotate(geom, -angle, origin=center) if angle else geom


def _poly_geometry(
    graphic: FootprintGraphic | BoardGraphic,
    xf: _Transform,
    filled: bool,
    width: float,
) -> _Geometry | None:
    """Printed polygon interior and outline, or the outline alone, in the PCB frame."""
    from shapely.geometry import LineString, Polygon

    points = [xf(p) for p in graphic.boundary_points]
    if len(points) < 3:
        return None

    if filled:
        polygon = Polygon(points)
        if not polygon.is_valid:
            # Self-intersecting outlines (bow-ties, repeated vertices) are
            # normalised the same way pin1_marker._graphic_geometry does.
            polygon = polygon.buffer(0)
        if width > 0:
            polygon = polygon.buffer(width / 2.0)
        return None if polygon.is_empty else polygon

    if width <= 0:
        # Neither filled nor stroked: nothing is printed.
        return None
    return LineString([*points, points[0]]).buffer(width / 2.0)


def _silk_graphic_style(graphic: FootprintGraphic | BoardGraphic) -> tuple[bool, float]:
    """Resolve fill and printed stroke width for silkscreen intersection and clipping."""
    width = max(graphic.stroke_width or graphic.legacy_width or 0.0, 0.0)
    # KiCad 10.0.6 front-silk Gerbers: with no fill token, polygons are
    # solid at any width. Rectangles and circles are solid only at zero.
    # A zero-width open path or explicit outline uses a 0.100 mm pen.
    kind = graphic.graphic_type
    implicit_fill = not graphic.fill and (kind == "poly" or width == 0)
    filled = kind in ("rect", "circle", "poly") and (graphic.is_filled or implicit_fill)
    return filled, width if filled or width > 0 else 0.1


def _rect_geometry(
    graphic: FootprintGraphic | BoardGraphic, xf: _Transform, filled: bool, width: float
) -> _Geometry | None:
    """Area covered by a filled rectangle or its stroked outline."""
    from shapely.geometry import LineString, Polygon

    sx, sy = graphic.start
    ex, ey = graphic.end
    points = graphic.points or [(sx, sy), (ex, sy), (ex, ey), (sx, ey)]
    ring = [xf(point) for point in (*points, points[0])]
    if filled:
        rect = Polygon(ring)
        return rect.buffer(width / 2.0) if width > 0 else rect
    return LineString(ring).buffer(width / 2.0) if width > 0 else None


def _circle_geometry(
    graphic: FootprintGraphic | BoardGraphic,
    xf: _Transform,
    filled: bool,
    width: float,
) -> _Geometry | None:
    """Printed ink of a silk circle: a disc when filled, else a ring.

    The radius is the centre-to-``end`` distance (``BoardGraphic`` has no
    ``radius`` field).  The footprint transform is rigid, so transforming the
    centre preserves the radius.
    """
    from shapely.geometry import Point

    if graphic.center is None:
        return None
    cx, cy = graphic.center
    radius = math.hypot(graphic.end[0] - cx, graphic.end[1] - cy)
    centre = Point(xf((cx, cy)))
    outer_radius = radius + width / 2.0
    if outer_radius <= 0 or (radius <= 0 and not filled):
        return None
    outer = centre.buffer(outer_radius, quad_segs=64)
    inner_radius = radius - width / 2.0
    if filled or inner_radius <= 0:
        return outer
    return outer.difference(centre.buffer(inner_radius, quad_segs=64))


def _arc_geometry(
    graphic: FootprintGraphic | BoardGraphic,
    xf: Callable[[tuple[float, float]], tuple[float, float]],
    width: float,
) -> _Geometry | None:
    """Printed ink of a silk arc: its tessellated centreline buffered by width/2."""
    from shapely.geometry import LineString

    from kicad_tools.schema.pcb import Arc

    if width <= 0 or graphic.mid is None:
        return None
    start, mid, end = xf(graphic.start), xf(graphic.mid), xf(graphic.end)
    if start == end:
        return None
    try:
        # Reuse the copper-arc 3-point circle maths (duck-typed: it only
        # reads start/mid/end).
        (acx, acy), radius, a0, sweep = Arc.circular_geometry(
            SimpleNamespace(start=start, mid=mid, end=end)  # type: ignore[arg-type]
        )
        step = 4 * math.asin(math.sqrt(min(0.01 / (2 * radius), 0.5)))
        count = min(max(2, math.ceil(abs(sweep) / step)), 10000)
        points = [start]
        points += [
            (
                acx + radius * math.cos(a0 + sweep * i / count),
                acy + radius * math.sin(a0 + sweep * i / count),
            )
            for i in range(1, count)
        ]
        points.append(end)
    except (ValueError, ZeroDivisionError):
        # Collinear / degenerate points: print the chord.
        points = [start, end]
    return LineString(points).buffer(width / 2.0)


def _board_frame_shift(pcb: PCB) -> Callable[[tuple[float, float]], tuple[float, float]]:
    """Return a function mapping board-level (``gr_*``) file coordinates to the board frame.

    ``PCB.load`` shifts footprints (and so pads) into the board-relative
    frame and records the shift in ``pcb._board_origin``; board-level
    graphics keep the file's sheet-absolute coordinates (Issues #8561,
    #9642).  Rules that compare board-level silk against pads, or report its
    location, must apply this shift.  Identity on zero-origin boards.
    """
    ox, oy = getattr(pcb, "_board_origin", (0.0, 0.0))

    def to_board(p: tuple[float, float]) -> tuple[float, float]:
        return (p[0] - ox, p[1] - oy)

    return to_board


def _graphic_anchor(graphic: FootprintGraphic | BoardGraphic) -> tuple[float, float]:
    """One representative file-frame point per silk shape, for reported locations.

    A parsed ``gr_circle`` / ``fp_circle`` carries its centre in ``center``
    and leaves ``start`` at the parse default ``(0, 0)``, so reporting
    ``graphic.start`` sends users to the file origin instead of the shape
    (Issue #9642). A polygon may begin with an arc before its first ``xy``.
    """
    if graphic.graphic_type == "circle" and graphic.center is not None:
        return graphic.center
    if graphic.graphic_type == "poly" and graphic.arc_boundary:
        return graphic.arc_boundary[0]
    return graphic.start


def _stroke_geometry(
    graphic: FootprintGraphic | BoardGraphic,
    transform: _Transform | None,
) -> _Geometry | None:
    """Build the printed ink of a modeled silk graphic in the target frame."""
    from shapely.geometry import LineString

    if graphic.graphic_type not in MODELED_SILK_GRAPHIC_TYPES:
        return None
    filled, width = _silk_graphic_style(graphic)

    def xf(p: tuple[float, float]) -> tuple[float, float]:
        return transform(p) if transform is not None else p

    if graphic.graphic_type == "circle":
        return _circle_geometry(graphic, xf, filled, width)

    if graphic.graphic_type == "arc":
        return _arc_geometry(graphic, xf, width)

    if graphic.graphic_type == "rect":
        return _rect_geometry(graphic, xf, filled, width)

    if graphic.graphic_type == "poly":
        return _poly_geometry(graphic, xf, filled, width)

    if graphic.graphic_type == "curve":
        from kicad_tools.core.outline_tessellation import tessellate_cubic

        if len(graphic.points) != 4:
            return None
        centerline = [xf(point) for point in tessellate_cubic(graphic.points)]
        return LineString(centerline).buffer(width / 2.0)

    coords = [xf(graphic.start), xf(graphic.end)]
    if coords[0] == coords[1]:
        return None
    return LineString(coords).buffer(width / 2.0)


def _pad_aperture_geometry(
    pad: Pad,
    footprint: Footprint,
    margin: float,
) -> _Geometry:
    """Build a shapely polygon for a pad's solder-mask aperture.

    Expand the pad copper by its effective mask margin. Circular pads and
    supported custom pads use their copper outline. Other shapes use an
    oriented rectangle.

    The rectangle is **oriented by the pad's absolute angle** (``pad.rotation``
    already includes ``footprint.rotation`` per KiCad's file convention, see
    :func:`~kicad_tools.validate.rules.clearance._pad_polygon` and #3902).
    Issue #5811: while every silk element was a refdes box or a thin stroke,
    ignoring that angle was harmless; once real polygon markers are modeled it
    is not.  A TQFP pad of size ``1.475 x 0.55`` on a footprint rotated -90
    degrees occupies a ``0.55 x 1.475`` board-frame footprint, and the
    unrotated box spilled ~0.5 mm sideways into the neighbouring pin-1
    triangle -- manufacturing a ``silk_over_copper`` pair on board 03 that
    neither the true copper outline (``silk_pad_clearance`` measures 0
    findings on the same board) nor native DRC sees.
    """
    from shapely.affinity import rotate
    from shapely.geometry import box

    from kicad_tools.geometry.copper import (
        custom_pad_board_outline,
        pad_board_center,
        pad_copper_outline,
    )

    pad_pos = pad_board_center(pad, footprint.position, footprint.rotation)
    if pad.shape == "circle":
        outline = pad_copper_outline(pad, footprint.position, footprint.rotation)
    else:
        outline = custom_pad_board_outline(pad, pad_pos)
    if outline is not None:
        return outline.buffer(margin) if margin else outline

    # The coverage check also reports custom pads whose primitive geometry was refused.
    w = pad.size[0] + 2.0 * margin
    h = pad.size[1] + 2.0 * margin
    cx, cy = pad_pos
    aperture = box(cx - w / 2.0, cy - h / 2.0, cx + w / 2.0, cy + h / 2.0)
    # KiCad's board-frame forward transform negates the stored angle, whereas
    # shapely rotates by the usual positive-angle matrix.
    rotation = getattr(pad, "rotation", 0.0) or 0.0
    if rotation % 360.0:
        aperture = rotate(aperture, -rotation, origin=(cx, cy))
    return aperture


def _board_mask_margin_or(board_margin: float | None, declared: bool, fallback: float) -> float:
    """The margin every opening is expanded by when nothing local applies.

    The board's ``pad_to_mask_clearance`` when it declares a finite one, else
    *fallback* -- the manufacturer profile's
    ``min_solder_mask_clearance_mm``.  KiCad plots a bare opening when the
    board declares nothing (measured for pads and untented vias alike on the
    pinned KiCad 10.0.6 image, #10384), which is tighter than a profile will
    hold.  Both aperture iterators resolve through this one function, so the
    pad and via sides cannot size their openings by two different rules again.
    """
    if board_margin is None or not declared:
        return fallback
    return board_margin


def _via_aperture_geometry(via: Via, diameter: float) -> _Geometry:
    """Build a shapely polygon for an untented via's solder-mask opening.

    The positive diameter includes the effective mask margin. The opening is
    a disk centred on the via, with the same resolution as a circular pad's
    copper outline (:func:`~kicad_tools.geometry.copper.pad_copper_outline`).
    """
    from shapely.geometry import Point

    cx, cy = via.position
    return Point(cx, cy).buffer(diameter / 2.0, quad_segs=32)


def _via_is_tented(via: Via, setup: Setup | None, side: str) -> bool:
    """Resolve whether ``via`` is tented (mask-covered) on ``side`` (``F``/``B``).

    Resolution order per side, matching KiCad's model (each step measured
    behaviorally against ``kicad-cli pcb drc --severity-all``, KiCad 10.0.5,
    2026-08-05, on synthetic probe boards -- see #4624):

    1. **Per-via override**: a ``(tenting (front yes|no|none) (back ...))``
       node on the via.  ``yes`` = tented, ``no`` = not tented, ``none`` (or
       the side absent from the node) = fall through to the board default.
       Measured: a ``(front no)`` via on a board-tented default IS reported
       by kicad-cli, and a ``(front yes)`` via on a board-untented default is
       NOT -- the override beats the setup default in both directions, and
       sides resolve independently.
    2. **Board default**: the setup-level ``(tenting (front yes|no) (back
       yes|no))`` node.
    3. **Absent-token default: tented.**  Measured: a board whose setup block
       has no ``(tenting ...)`` node at all produces ZERO
       ``silk_over_copper`` findings for silk crossing a via (KiCad 10.0.5),
       and a fresh pcbnew board writes ``(front yes) (back yes)`` -- so an
       unspecified board tents its vias.
    """
    override = via.tenting_front if side == "F" else via.tenting_back
    if override == "yes":
        return True
    if override == "no":
        return False
    # "none" or absent: inherit the board default.
    if setup is not None:
        default = setup.tenting_front if side == "F" else setup.tenting_back
        if default is not None:
            return default
    # Measured absent-token default (KiCad 10.0.5): tented.
    return True


def _iter_via_apertures(
    pcb: PCB, min_mask_clearance: float, *, exposed_copper_only: bool = False
) -> Iterator[tuple[str, _Geometry, str]]:
    """Yield ``(side, geom, label)`` for every *untented* via mask opening.

    Sibling of :func:`_iter_pad_apertures` (#4624): a via whose resolved
    tenting on a side is "not tented" exposes copper there exactly like a pad
    aperture, and kicad-cli reports silk crossing it as ``silk_over_copper``
    (measured -- see the deliberate-gap note that used to live on
    :func:`_iter_pad_apertures`, now closed by this function).  Tented sides
    yield nothing, so fully-tented fleets (every committed board sets
    ``(tenting (front yes) (back yes))``) produce zero via apertures and the
    #4612 pad-parity result is preserved.

    Tenting is resolved per side via :func:`_via_is_tented` (per-via override
    -> board setup default -> measured absent-token default).

    The opening is the via's copper expanded by the same margin the pad side
    uses (:func:`_board_mask_margin_or`).  Measured on the pinned KiCad 10.0.6
    image (#10384): an untented via flashes ``via.size + 2 *
    pad_to_mask_clearance`` on both mask layers, and a bare ``via.size`` when
    the board declares no clearance.  A via has no local margin to resolve --
    the parser rejects a ``solder_mask_margin`` node inside ``(via ...)`` -- so
    *min_mask_clearance* is only the fallback for a board that declares
    nothing.  kicad-cli's own ``silk_over_copper`` reaches only to bare copper
    for pads and vias alike (same measurement), so a positive board clearance
    makes this opening wider than the native finding. A zero or negative
    effective diameter leaves no mask opening on either side. With
    *exposed_copper_only*, limit the opening to the via copper diameter.

    A side is also skipped when the via never reaches it: a blind/micro via
    exposes copper only on the outer layer(s) its ``layers`` name and a
    buried via on neither outer side (Issue #9116, reusing the single
    :func:`_via_silk_sides` definition #9104 gave the drill path).  An
    untented ``F.Cu``--``In1.Cu`` blind via therefore yields no ``B``
    aperture for back silk to collide with.
    """
    from ..mask_geometry import board_mask_margin

    setup = pcb.setup
    board_margin, declared = board_mask_margin(pcb)
    margin = _board_mask_margin_or(board_margin, declared, min_mask_clearance)
    ox, oy = getattr(pcb, "board_origin", None) or (0.0, 0.0)
    if exposed_copper_only:
        margin = min(margin, 0.0)
    for via in pcb.vias:
        diameter = via.size + 2.0 * margin
        if via.size <= 0 or diameter <= 0:
            continue
        reached = _via_silk_sides(getattr(via, "via_type", None), getattr(via, "layers", ()))
        geom: _Geometry | None = None
        for side in ("F", "B"):
            if side not in reached or _via_is_tented(via, setup, side):
                continue
            if geom is None:
                geom = _via_aperture_geometry(via, diameter)
            x, y = via.position
            net = f" [{via.net_name}]" if via.net_name else ""
            label = f"via{net} at ({x + ox:.3f}, {y + oy:.3f})"
            yield side, geom, label


class _SilkElement(NamedTuple):
    """One modeled silk element, with the source its geometry was built from.

    The tuple views the rules consume (:func:`_iter_silk_elements`,
    :func:`_iter_silk_geometries`, :func:`_iter_silk_typed`) are projections
    of this record.  ``footprint``, ``graphic`` and ``transform`` keep what
    those tuples drop, so a rule that needs a stroke's authored endpoints
    reads them off the element it already holds instead of walking the
    footprints again and building the same stroke a second time
    (Issue #12040).
    """

    side: str  # "F" | "B"
    kind: str  # "text" | "graphic"
    geom: _Geometry  # printed ink in the board-relative frame
    label: str
    layer: str
    uuid: str  # the element's own KiCad UUID, "" when unset
    location: tuple[float, float]
    footprint: Footprint | None = None  # None for board-level silk
    graphic: FootprintGraphic | BoardGraphic | None = None  # None for text
    transform: _Transform | None = None  # footprint-local -> board; None for board-level silk
    #: Painted polarity runs a footprint stroke belongs to; only filled in
    #: when the traversal is asked for them (:func:`_iter_silk_sources`).
    marks: set[object] | None = None

    @property
    def owner(self) -> str:
        """The owning footprint's reference, ``""`` for board-level silk."""
        return self.footprint.reference if self.footprint is not None else ""

    @property
    def item(self) -> str:
        """Finding-key name (Issue #6015); see :func:`_iter_silk_elements`."""
        if self.graphic is None:
            return self.label
        if self.footprint is None:
            return _graphic_descriptor("gr", self.graphic)
        return f"{self.footprint.reference} ({_graphic_descriptor('fp', self.graphic)})"


def _iter_silk_sources(pcb: PCB, *, radial_marks: bool = False) -> Iterator[_SilkElement]:
    """Yield every modeled silk element with its source -- the one silk traversal.

    Covers footprint texts/graphics (transformed from local) and board-level
    gr_text/gr_graphics (shifted by the board origin into the same
    board-relative frame).  Hidden text is skipped; zero-length text and
    unmodeled graphics are skipped.  Order is footprints in board order
    (each one's texts, then its graphics), then board texts, then board
    graphics.

    ``radial_marks`` also records on each footprint stroke the painted
    polarity runs it belongs to (:func:`_radial_polarity_strokes`), on the
    same element as the geometry they describe.  Only
    :func:`check_silk_overlap` asks for them.

    Nothing is cached on ``pcb``: each call walks the board as it is now, so
    every rule can still run on its own against an edited tree.
    """
    # Footprint silk
    for footprint in pcb.footprints:
        transform = _fp_transform(footprint)

        for fp_text in footprint.texts:
            side = _silk_side(fp_text.layer)
            if side is None or fp_text.hidden:
                continue
            center = transform(fp_text.position)
            geom = _text_bbox_geometry(
                fp_text.text,
                fp_text.font_size,
                fp_text.font_thickness,
                center,
                _footprint_text_drawn_angle(fp_text.rotation, fp_text.keep_upright),
                fp_text.justify,
            )
            if geom is None:
                continue
            yield _SilkElement(
                side=side,
                kind="text",
                geom=geom,
                label=f"{footprint.reference} ({fp_text.text_type})",
                layer=fp_text.layer,
                uuid=fp_text.uuid,
                location=center,
                footprint=footprint,
                transform=transform,
            )

        marks = (
            _radial_polarity_strokes(footprint, _pad_margin_for(pcb, footprint))
            if radial_marks
            else {}
        )
        for index, graphic in enumerate(footprint.graphics):
            side = _silk_side(graphic.layer)
            if side is None:
                continue
            geom = _stroke_geometry(graphic, transform)
            if geom is None:
                continue
            yield _SilkElement(
                side=side,
                kind="graphic",
                geom=geom,
                label=f"{footprint.reference} (fp_{graphic.graphic_type})",
                layer=graphic.layer,
                uuid=graphic.uuid,
                location=footprint.position,
                footprint=footprint,
                graphic=graphic,
                transform=transform,
                marks=marks.get(index),
            )

    # Board-level silk.  Footprints (and so pads/outline) were shifted to the
    # board-relative frame at load, but gr_text / gr_* keep the file's
    # sheet-absolute coordinates -- shift them here (Issue #8561).
    ox, oy = getattr(pcb, "_board_origin", (0.0, 0.0))

    def to_board(p: tuple[float, float]) -> tuple[float, float]:
        return (p[0] - ox, p[1] - oy)

    board_xf = to_board if (ox or oy) else None
    for text in pcb.texts:
        side = _silk_side(text.layer)
        if side is None or text.hidden:
            continue
        center = to_board(text.position)
        geom = _text_bbox_geometry(
            text.text,
            text.font_size,
            text.font_thickness,
            center,
            text.rotation,
            text.justify,
        )
        if geom is None:
            continue
        yield _SilkElement(
            side=side,
            kind="text",
            geom=geom,
            label=text.text[:20] if text.text else "gr_text",
            layer=text.layer,
            uuid=text.uuid,
            location=center,
        )

    for board_graphic in pcb.graphics:
        side = _silk_side(board_graphic.layer)
        if side is None:
            continue
        geom = _stroke_geometry(board_graphic, board_xf)
        if geom is None:
            continue
        yield _SilkElement(
            side=side,
            kind="graphic",
            geom=geom,
            label=f"gr_{board_graphic.graphic_type}",
            layer=board_graphic.layer,
            uuid=board_graphic.uuid,
            location=to_board(_graphic_anchor(board_graphic)),
            graphic=board_graphic,
        )


def _iter_silk_geometries(
    pcb: PCB,
) -> Iterator[tuple[str, _Geometry, str, tuple[float, float], str, str]]:
    """Yield ``(side, geom, label, location, layer, uuid)`` for every silk element.

    :func:`_iter_silk_elements` without the per-primitive ``item`` name -- see
    there for the full contract.
    """
    for element in _iter_silk_sources(pcb):
        yield (
            element.side,
            element.geom,
            element.label,
            element.location,
            element.layer,
            element.uuid,
        )


def _iter_silk_elements(
    pcb: PCB,
) -> Iterator[tuple[str, _Geometry, str, tuple[float, float], str, str, str]]:
    """Yield ``(side, geom, label, location, layer, uuid, item)`` for every silk element.

    A projection of :func:`_iter_silk_sources`, which defines what is covered
    and in what order.  ``side`` is ``"F"`` or ``"B"``.  ``geom`` is a shapely
    geometry in board coordinates.  ``uuid`` is the element's own KiCad UUID
    (``""`` when unset, e.g. synthetic fixtures) -- consumers that need to
    disambiguate same-label siblings (multiple ``fp_line`` strokes on one
    footprint all share the same generic label) can append it; most consumers
    ignore it.

    ``item`` is the finding-key name for the element (Issue #6015).  For texts
    it equals ``label``; for graphics it embeds the primitive's own geometry
    via :func:`_graphic_descriptor` (footprint-local for ``fp_*``), e.g.
    ``J1 (fp_line@-2.11/-2.11~-1.635/-2.11)``, so two strokes of one footprint
    get distinct keys that survive the footprint being moved or rotated.
    """
    for element in _iter_silk_sources(pcb):
        yield (
            element.side,
            element.geom,
            element.label,
            element.location,
            element.layer,
            element.uuid,
            element.item,
        )


def _iter_silk_typed(
    pcb: PCB,
) -> Iterator[tuple[str, str, Any, str, str, str, str, tuple[float, float]]]:
    """Yield ``(side, kind, geom, label, owner, layer, uuid, location)``.

    The keepout and under-body checks need what :func:`_iter_silk_elements`
    yields plus two things it drops: whether the element is ``text`` or
    ``graphic`` (a keepout can forbid only one of the two) and the owning
    footprint's reference (``""`` for board-level silk) so a footprint's own
    silk can be exempt from its neighbours' bodies.  Both are carried by the
    traversal itself, never recovered from the label or UUID.  Same elements,
    order and geometries as :func:`_iter_silk_elements`.
    """
    for element in _iter_silk_sources(pcb):
        yield (
            element.side,
            element.kind,
            element.geom,
            element.label,
            element.owner,
            element.layer,
            element.uuid,
            element.location,
        )


def iter_unmodeled_silk_graphics(
    pcb: PCB,
) -> Iterator[tuple[str, str, tuple[float, float], str, str]]:
    """Yield ``(label, graphic_type, location, layer, uuid)`` per unmodeled silk shape.

    A silk primitive outside :data:`MODELED_SILK_GRAPHIC_TYPES` (anything
    a future KiCad version adds)
    contributes no geometry to ``silk_over_copper`` / ``silk_overlap`` /
    ``silk_edge_clearance`` / ``silk_pad_clearance``.  That is a **gap in
    coverage, not a clean result**: before #5811 the same silence also hid
    every polygon marker, and a real native-DRC ``silk_over_copper``
    violation on a filled pin-1 triangle went unreported by kct.

    This iterator is the inventory of what the model still cannot see, and
    :func:`check_silk_coverage` turns it into visible ``info`` findings so
    the gap is reported rather than inferred from silence.
    """
    for footprint in pcb.footprints:
        for graphic in footprint.graphics:
            if _silk_side(graphic.layer) is None:
                continue
            if graphic.graphic_type in MODELED_SILK_GRAPHIC_TYPES:
                continue
            yield (
                f"{footprint.reference} (fp_{graphic.graphic_type})",
                graphic.graphic_type,
                footprint.position,
                graphic.layer,
                graphic.uuid,
            )

    to_board = _board_frame_shift(pcb)
    for board_graphic in pcb.graphics:
        if _silk_side(board_graphic.layer) is None:
            continue
        if board_graphic.graphic_type in MODELED_SILK_GRAPHIC_TYPES:
            continue
        yield (
            f"gr_{board_graphic.graphic_type}",
            board_graphic.graphic_type,
            to_board(_graphic_anchor(board_graphic)),
            board_graphic.layer,
            board_graphic.uuid,
        )


def check_silk_coverage(
    pcb: PCB,
    design_rules: DesignRules,
) -> DRCResults:
    """Report silk primitives the clearance geometry model does not cover.

    Emits one ``silk_geometry_unmodeled`` **info** finding per silk
    ``fp_circle`` / ``fp_arc`` / ``gr_circle`` / ``gr_arc`` (and any other
    unmodeled type) so ``kct check`` states the coverage gap instead of
    letting an omitted shape read as a clean board (#5811).  ``info``
    severity keeps the manufacturing gate unaffected: this is a statement
    about kct's model, not a defect in the board, and native DRC remains
    the referee for those shapes.

    Findings carry the element's own UUID so a specific unmodeled shape can
    be located in the board file, matching the ``silk_overlap`` convention
    from #4987.

    Args:
        pcb: The PCB to inventory.
        design_rules: Design rules (unused; coverage is a property of the
            geometry model, not of the profile).

    Returns:
        DRCResults containing any ``silk_geometry_unmodeled`` infos.
    """
    del design_rules  # coverage is a property of the model, not the profile
    results = DRCResults(rules_checked=1)

    for label, graphic_type, location, layer, uuid in iter_unmodeled_silk_graphics(pcb):
        item = f"{label} {{{uuid}}}" if uuid else label
        results.add(
            DRCViolation(
                rule_id=SILK_GEOMETRY_UNMODELED_RULE_ID,
                severity="info",
                message=(
                    f"Silkscreen {label} is a {graphic_type!r} primitive that kct's silk "
                    "clearance geometry does not model; it was NOT checked for "
                    "silk-over-copper / silk-to-pad / silk-to-edge clearance "
                    "(native DRC remains authoritative for it)"
                ),
                location=location,
                layer=layer,
                items=(item,),
            )
        )

    return results


def _exposed_pad_sides(pad: Pad) -> tuple[str, ...]:
    """Outer sides where this pad has both copper and a mask opening."""
    from ..mask_geometry import pad_mask_sides
    from .clearance import _pad_on_layer

    return tuple(side for side in pad_mask_sides(pad) if _pad_on_layer(pad, f"{side}.Cu"))


def _iter_pad_apertures(
    pcb: PCB, min_mask_clearance: float, *, exposed_copper_only: bool = False
) -> Iterator[tuple[str, _Geometry, str]]:
    """Yield ``(side, geom, label)`` for every exposed pad mask aperture.

    SMD pads expose copper on their own side; thru_hole pads expose copper on
    BOTH sides (so they are yielded for both ``"F"`` and ``"B"``).  ``side`` is
    the silk side the aperture must be checked against.

    This function covers **pads only**; *untented via* mask openings -- the
    one residue #4612 measured and deferred -- are yielded by the sibling
    :func:`_iter_via_apertures` (#4624), which resolves per-via tenting
    (per-via override -> board setup default -> measured absent-token
    default).  ``check_silk_over_copper`` chains both iterators into a single
    aperture index. With *exposed_copper_only*, yield the copper within
    the opening on each side where both copper and mask are present.
    """
    from kicad_tools.geometry.copper import pad_copper_outline, pad_outline_is_exact

    from ..mask_geometry import board_mask_margin, pad_mask_margin
    from .clearance import _pad_has_no_copper, _pad_has_no_mask

    board_margin, declared = board_mask_margin(pcb)
    board_margin = _board_mask_margin_or(board_margin, declared, min_mask_clearance)
    version = pcb._file_version()
    for footprint in pcb.footprints:
        for pad in footprint.pads:
            if _pad_has_no_copper(pad) and _pad_has_no_mask(pad):
                # Issue #9528: no copper and no mask opening: no aperture.
                continue
            sides: tuple[str, ...]
            if pad.type not in {"smd", "thru_hole"}:
                continue
            if exposed_copper_only:
                sides = _exposed_pad_sides(pad)
                if not sides:
                    continue
            elif pad.type == "smd":
                pad_side = "F" if footprint.layer == "F.Cu" else "B"
                sides = (pad_side,)
            else:
                sides = ("F", "B")
            margin, _ = pad_mask_margin(
                pad, footprint, board_margin, declared, board_version=version
            )
            if margin is None or not math.isfinite(margin):
                margin = board_margin
            if exposed_copper_only:
                # Positive expansion uncovers substrate. Negative expansion
                # covers the pad perimeter and can close the opening entirely.
                if pad_outline_is_exact(pad):
                    copper = pad_copper_outline(pad, footprint.position, footprint.rotation)
                    assert copper is not None  # Shapely is required by the rule.
                else:
                    copper = _pad_aperture_geometry(pad, footprint, 0.0)
                geom = copper.buffer(margin) if margin < 0 else copper
                if geom.is_empty:
                    continue
            else:
                geom = _pad_aperture_geometry(pad, footprint, margin)
            label = f"{footprint.reference} pad {pad.number}"
            for side in sides:
                yield side, geom, label


def check_silk_over_copper(
    pcb: PCB,
    design_rules: DesignRules,
) -> DRCResults:
    """Geometric check: silk text/graphics over exposed copper.

    The JLCPCB profiles check each modeled silk stroke against pad and
    untented-via copper exposed on the matching side. An expanded mask
    opening adds no copper. A reduced opening exposes only its interior.
    A copper hit grades as an error on a pad and as info on a via (#9795).
    Other profiles warn on overlap with the mask aperture.

    Emit one finding per (silk item, feature) pair, sorted by label for
    deterministic reporting. Text uses an approximate bounding box, so
    its intersection must clear the per-pair area threshold. JLCPCB
    graphic strokes use their modeled ink and need only positive area.

    This supersedes the crude centroid heuristic in
    :func:`check_silkscreen_over_pads` (which is retained for backward
    compatibility with the ``silkscreen_over_pad`` rule_id), and unlike that
    heuristic it accounts for real text bounding boxes, graphic strokes,
    board-level silk, thru-hole apertures, and silk-over-other-footprint pads.

    The aperture set covers **pads and untented vias**: pads via
    :func:`_iter_pad_apertures`, untented-via mask openings via
    :func:`_iter_via_apertures` (#4624 closed the deliberate pads-only gap
    left by #4612).  Tented vias contribute no aperture, so fully-tented
    boards -- the entire committed fleet -- behave exactly as before; a
    blind/buried via contributes an aperture only on the outer side(s) it
    actually reaches (Issue #9116).

    Args:
        pcb: The PCB to check.
        design_rules: Design rules providing the mask-clearance fallback.

    Returns:
        DRCResults containing the profile-graded findings.
    """
    require_shapely("silk-over-copper geometry")
    from shapely import STRtree  # type: ignore[import-untyped]

    results = DRCResults(rules_checked=1)

    # A custom pad whose aperture degrades to the anchor box (the outline
    # builder refused its primitives) must be a named finding, never a silent
    # under-measurement (Issue #9498): silk over that pad's primitive copper
    # would read as clean.
    from kicad_tools.geometry.copper import custom_pad_outline_detail

    from .clearance import _pad_has_no_copper, _pad_has_no_mask

    error_grade = bool(getattr(design_rules, "silk_exposed_copper_is_error", False))
    for footprint in pcb.footprints:
        for pad in footprint.pads:
            if (pad.shape or "").lower() != "custom":
                continue
            if pad.type not in {"smd", "thru_hole"}:
                continue
            if _pad_has_no_copper(pad) and _pad_has_no_mask(pad):
                # Issue #9528: neither copper nor a mask opening to smear silk onto.
                continue
            if error_grade and not _exposed_pad_sides(pad):
                continue
            geometry, refusal = custom_pad_outline_detail(
                pad, _fp_transform(footprint)(pad.position)
            )
            if geometry is not None:
                continue
            detail = refusal or "source pad node unavailable"
            results.add(
                DRCViolation(
                    "silk_over_copper_incomplete",
                    "info",
                    f"Silk-over-copper coverage incomplete: custom pad "
                    f"{footprint.reference} pad {pad.number} aperture was measured "
                    f"by its anchor only ({detail}); silk over its primitive copper "
                    f"is unjudged, not cleared",
                )
            )

    min_mask = design_rules.min_solder_mask_clearance_mm
    # Group apertures by side and index with an STRtree for fast lookup.
    # Pads and untented vias contribute to the same index (#4624).
    apertures: dict[str, list[tuple[_Geometry, str, bool]]] = {"F": [], "B": []}
    for side, geom, label in _iter_pad_apertures(pcb, min_mask, exposed_copper_only=error_grade):
        apertures[side].append((geom, label, False))
    for side, geom, label in _iter_via_apertures(pcb, min_mask, exposed_copper_only=error_grade):
        apertures[side].append((geom, label, True))

    trees: dict[str, Any] = {}
    for side, entries in apertures.items():
        if entries:
            trees[side] = STRtree([g for g, _label, _via in entries])

    found: list[DRCViolation] = []
    for side, geom, silk_label, location, layer, _uuid, item in _iter_silk_elements(pcb):
        # _iter_silk_elements gives graphics a coordinate-bearing item
        # descriptor. Text retains its label and uses an approximate box.
        use_area_threshold = not error_grade or item == silk_label
        side_entries = apertures.get(side)
        if not side_entries:
            continue
        tree = trees[side]
        # STRtree.query returns candidate indices whose envelopes overlap.
        for idx in tree.query(geom):
            ap_geom, aperture_label, aperture_is_via = side_entries[int(idx)]
            if not geom.intersects(ap_geom):
                continue
            # Require a non-trivial overlap area to reject hairline corner
            # touches that the AABB text approximation can manufacture.  Applied
            # per (silk, aperture) pair -- see the counting model above.
            area = geom.intersection(ap_geom).area
            if area <= 0 or (use_area_threshold and area < _MIN_OVERLAP_AREA_MM2):
                continue
            if error_grade:
                severity = "info" if aperture_is_via else "error"
            else:
                severity = "warning"
            # One violation per (silk item, mask aperture) PAIR, matching
            # kicad-cli.  Do NOT re-introduce a break here: it collapses a
            # multi-pad collision to a single arbitrary representative (#4612).
            found.append(
                DRCViolation(
                    rule_id="silk_over_copper",
                    severity=severity,
                    message=(
                        f"Silkscreen {silk_label} overlaps exposed copper of {aperture_label}"
                    ),
                    location=location,
                    layer=layer,
                    items=(silk_label, aperture_label),
                )
            )

    # STRtree.query order is unspecified; sort for deterministic reporting.
    for violation in sorted(found, key=lambda v: (v.items[0], v.items[1])):
        results.add(violation)

    return results


def _via_silk_sides(via_type: str | None, layers: Iterable[str]) -> frozenset[str]:
    """Silk sides (``"F"`` / ``"B"``) a via's drill can sit under (#9076).

    A keyword-less via is a through via whatever its layer pair says
    (#6493), so it pierces the board: both sides.  A ``blind`` / ``micro``
    via reaches only the outer copper layer(s) its ``layers`` name --
    ``F.Cu`` on the front, ``B.Cu`` on the back; a pair naming both outers
    (or an unrecognised type token) is taken conservatively as both.  A
    ``buried`` via spans inner layers only, so no silk side: an empty set
    tells the caller to skip the hole entirely.
    """
    if via_type not in ("blind", "micro", "buried"):
        return frozenset(("F", "B"))
    names = set(layers)
    sides: set[str] = set()
    if "F.Cu" in names:
        sides.add("F")
    if "B.Cu" in names:
        sides.add("B")
    return frozenset(sides)


def iter_drill_holes(
    vias: Iterable[Any],
    footprints: Iterable[Footprint],
    origin: tuple[float, float] = (0.0, 0.0),
) -> Iterator[tuple[_Geometry, str, frozenset[str]]]:
    """Yield ``(geom, label, sides)`` for every drilled hole: via, PTH, NPTH.

    The single definition of "a hole silk may not cover" (Issue #9054).
    :func:`check_silk_hole_overlap` measures against it, ``kct
    place-silk-refs`` avoids it and ``kct fix-silkscreen --clip-to-holes``
    clips against it, so the three cannot disagree.  Every via with a drill
    counts **whatever its tenting, fill or capping**: the drill pierces the
    board, and the fab's DFM flags silk over it (#8844).  Pad holes use the
    real round/oval, offset and rotated drill (``_hole_geometry``).

    ``sides`` is the frozenset of silk sides the drill can be printed
    under: both for through vias and pad holes, only the reached outer
    side for blind/micro vias; buried vias pierce neither outer side and
    are **not yielded at all** (Issue #9076).

    ``vias`` / ``footprints`` are taken separately (not a ``PCB``) so a
    caller working on a raw S-expression tree can pass objects parsed in the
    file's own frame; ``origin`` only shifts the coordinates printed in the
    label back to the file's frame.
    """
    from shapely.geometry import Point

    from .factory_clearance import _hole_geometry

    ox, oy = origin
    for via in vias:
        if via.drill > 0:
            sides = _via_silk_sides(getattr(via, "via_type", None), getattr(via, "layers", ()))
            if not sides:
                continue
            x, y = via.position
            yield (
                Point(x, y).buffer(via.drill / 2.0, quad_segs=32),
                f"via at ({x + ox:.3f}, {y + oy:.3f})",
                sides,
            )
    for footprint in footprints:
        for pad in footprint.pads:
            if pad.type not in ("thru_hole", "np_thru_hole") or not pad.drill:
                continue
            geom = _hole_geometry(pad, footprint)
            if geom is not None and not geom.is_empty:
                yield (
                    geom,
                    f"{footprint.reference} pad {pad.number} hole",
                    frozenset(("F", "B")),
                )


def silk_hits_hole(silk: _Geometry, hole: _Geometry, clearance_mm: float) -> bool:
    """Whether printed silk *silk* violates *clearance_mm* to drill *hole*.

    At the rule's default clearance of 0 this is plain overlap (touching
    counts); a positive clearance flags silk closer than it.
    """
    if clearance_mm <= 0:
        return bool(silk.intersects(hole))
    return bool(silk.distance(hole) < clearance_mm - DRC_TOLERANCE)


def check_silk_hole_overlap(
    pcb: PCB,
    design_rules: DesignRules | None = None,
    *,
    include_vias: bool = True,
) -> DRCResults:
    """Measure printed silk against the drills that reach that board side.

    A profile with a ``silk_to_hole_danger_mm`` band grades plated and
    non-plated component holes as errors and via drills as informational,
    irrespective of tenting. Other profiles retain advisory findings.
    The clearance defaults to the shared overlap-only threshold. Optional
    repair callers can select just component drills with ``include_vias``.
    Text uses the same bounding box as the other silk checks.
    """
    require_shapely("silk-hole overlap geometry")
    from shapely import STRtree

    results = DRCResults(rules_checked=1)
    origin = getattr(pcb, "board_origin", None) or (0.0, 0.0)
    danger = design_rules.silk_to_hole_danger_mm if design_rules is not None else None
    clearance = (
        SILK_HOLE_CLEARANCE_MM if danger is None else max(SILK_HOLE_CLEARANCE_MM, float(danger))
    )
    # Keep each source's grade next to its geometry. The display label is
    # also a finding identity and a footprint reference can contain any text.
    holes = [
        (geom, label, sides, grade)
        for vias, footprints, grade in (
            (pcb.vias if include_vias else (), (), "info" if danger is not None else "warning"),
            ((), pcb.footprints, "error" if danger is not None else "warning"),
        )
        for geom, label, sides in iter_drill_holes(vias, footprints, origin)
    ]
    if not holes:
        return results

    tree = STRtree([hole[0] for hole in holes])
    found: list[DRCViolation] = []
    for side, geom, silk_label, location, layer, _uuid in _iter_silk_geometries(pcb):
        query = geom.buffer(clearance) if clearance > 0 else geom
        for idx in tree.query(query):
            hole_geom, hole_label, hole_sides, severity = holes[int(idx)]
            if side not in hole_sides:
                continue
            if not silk_hits_hole(geom, hole_geom, clearance):
                continue
            found.append(
                DRCViolation(
                    rule_id="silk_hole_overlap",
                    severity=severity,
                    message=f"Silkscreen {silk_label} overlaps drilled hole of {hole_label}",
                    location=location,
                    layer=layer,
                    actual_value=round(float(geom.distance(hole_geom)), 4),
                    required_value=clearance,
                    items=(silk_label, hole_label),
                )
            )
    for violation in sorted(found, key=lambda v: (v.items[0], v.items[1])):
        results.add(violation)
    return results


def _mask_circle_geometry(
    graphic: FootprintGraphic | BoardGraphic, xf: _Transform
) -> _Geometry | None:
    """Mask opening drawn as a circle: filled disc, or a ring of stroke width."""
    from shapely.geometry import Point

    center = getattr(graphic, "center", None)
    if center is None:
        return None
    c = xf(center)
    e = xf(graphic.end)
    radius = math.hypot(e[0] - c[0], e[1] - c[1])
    width = graphic.stroke_width
    if radius <= 0:
        return None
    disc = Point(c).buffer(radius + (width / 2.0 if width > 0 else 0.0))
    if graphic.is_filled:
        return disc
    if width <= 0:
        return None
    return disc.difference(Point(c).buffer(max(radius - width / 2.0, 0.0)))


def _mask_arc_geometry(
    graphic: FootprintGraphic | BoardGraphic, xf: _Transform
) -> _Geometry | None:
    """Mask opening drawn as an arc: the 3-point arc stroked at its width."""
    from shapely.geometry import LineString

    mid = getattr(graphic, "mid", None)
    width = graphic.stroke_width
    if mid is None or width <= 0:
        return None
    (x1, y1), (x2, y2), (x3, y3) = xf(graphic.start), xf(mid), xf(graphic.end)
    d = 2.0 * (x1 * (y2 - y3) + x2 * (y3 - y1) + x3 * (y1 - y2))
    if abs(d) < 1e-12:  # collinear -> straight stroke
        return LineString([(x1, y1), (x3, y3)]).buffer(width / 2.0)
    s1, s2, s3 = x1 * x1 + y1 * y1, x2 * x2 + y2 * y2, x3 * x3 + y3 * y3
    ux = (s1 * (y2 - y3) + s2 * (y3 - y1) + s3 * (y1 - y2)) / d
    uy = (s1 * (x3 - x2) + s2 * (x1 - x3) + s3 * (x2 - x1)) / d
    r = math.hypot(x1 - ux, y1 - uy)
    a1 = math.atan2(y1 - uy, x1 - ux)
    a2 = math.atan2(y2 - uy, x2 - ux)
    a3 = math.atan2(y3 - uy, x3 - ux)
    # Pick the sweep direction that passes through the midpoint.
    ccw = (a2 - a1) % (2 * math.pi) < (a3 - a1) % (2 * math.pi)
    sweep = (a3 - a1) % (2 * math.pi) if ccw else -((a1 - a3) % (2 * math.pi))
    n = max(8, int(abs(sweep) / (math.pi / 32)))
    pts = [
        (ux + r * math.cos(a1 + sweep * i / n), uy + r * math.sin(a1 + sweep * i / n))
        for i in range(n + 1)
    ]
    return LineString(pts).buffer(width / 2.0)


def _mask_graphic_geometry(
    graphic: FootprintGraphic | BoardGraphic, transform: _Transform | None
) -> _Geometry | None:
    """Shapely geometry of the mask removed by one graphic on a ``*.Mask`` layer."""
    from shapely.geometry import LineString

    def xf(p: tuple[float, float]) -> tuple[float, float]:
        return transform(p) if transform is not None else p

    gtype = graphic.graphic_type
    width = graphic.stroke_width
    if gtype == "circle":
        return _mask_circle_geometry(graphic, xf)
    if gtype == "arc":
        return _mask_arc_geometry(graphic, xf)
    if gtype == "poly":
        return _poly_geometry(graphic, xf, graphic.is_filled, width)
    if gtype == "line":
        if width <= 0:
            return None
        coords = [xf(graphic.start), xf(graphic.end)]
        if coords[0] == coords[1]:
            return None
        return LineString(coords).buffer(width / 2.0)
    if gtype == "rect":
        return _rect_geometry(graphic, xf, graphic.is_filled, width)
    return None


def _iter_graphic_mask_apertures(pcb: PCB) -> Iterator[tuple[str, _Geometry, str]]:
    """Yield ``(side, geom, label)`` for mask openings drawn as graphics (#8861).

    Covers ``gr_*`` and ``fp_*`` shapes on ``F.Mask`` / ``B.Mask``; each one
    removes solder mask whether or not copper lies beneath it.  Coordinates are
    in the same board-relative frame as :func:`_iter_silk_elements`; the
    quoted label coordinates are sheet-absolute (#8879).
    """
    sides = {"F.Mask": "F", "B.Mask": "B"}
    ox, oy = getattr(pcb, "_board_origin", (0.0, 0.0))

    def to_board(p: tuple[float, float]) -> tuple[float, float]:
        return (p[0] - ox, p[1] - oy)

    board_xf = to_board if (ox or oy) else None
    for footprint in pcb.footprints:
        transform = _fp_transform(footprint)
        for graphic in footprint.graphics:
            side = sides.get(graphic.layer)
            if side is None:
                continue
            geom = _mask_graphic_geometry(graphic, transform)
            if geom is None or geom.is_empty:
                continue
            c = geom.centroid
            yield (
                side,
                geom,
                (
                    f"mask opening (fp_{graphic.graphic_type} on {graphic.layer} of "
                    f"{footprint.reference}) at ({c.x + ox:.3f}, {c.y + oy:.3f})"
                ),
            )
    for board_graphic in pcb.graphics:
        side = sides.get(board_graphic.layer)
        if side is None:
            continue
        geom = _mask_graphic_geometry(board_graphic, board_xf)
        if geom is None or geom.is_empty:
            continue
        c = geom.centroid
        yield (
            side,
            geom,
            (
                f"mask opening (gr_{board_graphic.graphic_type} on {board_graphic.layer}) "
                f"at ({c.x + ox:.3f}, {c.y + oy:.3f})"
            ),
        )


def check_silk_over_mask_opening(
    pcb: PCB,
    design_rules: DesignRules,
) -> DRCResults:
    """Silk inside a solder-mask opening drawn as board/footprint graphics (#8861).

    ``check_silk_over_copper`` only knows pad and untented-via openings.  A
    deliberate bare strip drawn as ``gr_line`` / ``gr_circle`` / ``gr_poly`` ...
    on ``F.Mask`` / ``B.Mask`` is invisible to it, yet silk printed there lands
    on bare copper or laminate.  Each (silk item, opening) pair yields one
    ``silk_over_mask_opening`` **error** naming the opening kind and the
    overlap area.  Pad/via hits stay ``silk_over_copper`` warnings.
    """
    require_shapely("silk-over-mask-opening geometry")
    from shapely import STRtree

    results = DRCResults(rules_checked=1)
    openings: dict[str, list[tuple[_Geometry, str]]] = {"F": [], "B": []}
    for side, geom, label in _iter_graphic_mask_apertures(pcb):
        openings[side].append((geom, label))
    trees = {s: STRtree([g for g, _ in e]) for s, e in openings.items() if e}
    if not trees:
        return results

    found: list[DRCViolation] = []
    for side, geom, silk_label, location, layer, _uuid in _iter_silk_geometries(pcb):
        entries = openings.get(side)
        if not entries:
            continue
        for idx in trees[side].query(geom):
            ap_geom, ap_label = entries[int(idx)]
            if not geom.intersects(ap_geom):
                continue
            area = geom.intersection(ap_geom).area
            if area < _MIN_OVERLAP_AREA_MM2:
                continue
            found.append(
                DRCViolation(
                    rule_id="silk_over_mask_opening",
                    severity="error",
                    message=(
                        f"Silkscreen {silk_label} lies in {ap_label} (overlap {area:.2f} mm2)"
                    ),
                    location=location,
                    layer=layer,
                    items=(silk_label, ap_label),
                )
            )
    for violation in sorted(found, key=lambda v: (v.items[0], v.items[1])):
        results.add(violation)
    return results


def _hatch_runs(offsets: Sequence[int], width: float) -> Iterator[list[int]]:
    """Find runs on a regular pitch in projected nanometres."""
    # Rounding each authored endpoint to 1 nm perturbs projected spacings.
    tolerance = 3
    pitches = Counter(b - a for a, b in pairwise(offsets) if tolerance < b - a < width)
    remaining = set(offsets)
    for pitch, _ in pitches.most_common():
        gaps = (pitch, 2 * pitch) if 2 * pitch < width else (pitch,)
        for first in offsets:
            if first not in remaining:
                continue
            run = [first]
            consecutive = 1
            longest = 1
            while True:
                for gap in gaps:
                    target = run[-1] + gap
                    following = min(
                        (
                            n
                            for n in range(target - tolerance, target + tolerance + 1)
                            if 0 < n - run[-1] < width and n in remaining
                        ),
                        key=lambda n: abs(n - target),
                        default=None,
                    )
                    if following is not None:
                        run.append(following)
                        consecutive = consecutive + 1 if gap == pitch else 1
                        longest = max(longest, consecutive)
                        break
                else:  # Neither the next chord nor one across a cutout overlaps.
                    break
            if longest >= 4:
                yield run
                remaining.difference_update(run)


def _painted_chords(
    offsets: dict[int, list[tuple[float, float, int]]],
    radius: float,
    width: float,
    pads: Sequence[tuple[float, float, float]],
    round_pads: Sequence[tuple[float, float, float, float]],
) -> dict[int, list[int]]:
    """Keep rim-to-rim chords and pieces ending at a common pad cutout."""
    members: dict[int, list[int]] = {}
    # For each round pad, collect (tip radius, chord offset, graphic index).
    round_tips: dict[int, list[tuple[float, int, int]]] = defaultdict(list)
    ordered = sorted(offsets)
    for i, offset in enumerate(ordered):
        intervals = offsets[offset]
        neighbours = [
            span
            for j in (i - 1, i + 1)
            if 0 <= j < len(ordered) and abs(ordered[j] - offset) < width * 1e6
            for span in offsets[ordered[j]]
        ]
        lateral = offset / 1e6
        # Reaching the inner edge of the outline suffices on both sides.
        reach = math.sqrt(max(0, (radius - width / 2) ** 2 - lateral**2))
        for start, end, index in intervals:
            # Overdraw is ambiguous, even when one line is a full chord.
            overdrawn = any(
                (a, b) != (start, end) and max(a, start) < min(b, end) for a, b, _ in intervals
            )
            if start > -reach or end < reach:
                if start > -reach and end < reach:
                    continue
                cut_start = start > -reach
                tip = start if cut_start else end
                if not any(abs(tip - (a if cut_start else b)) <= 3e-6 for a, b, _ in neighbours):
                    if overdrawn:
                        continue
                    for pad_index, (along, across, pad_radius, pad_reach) in enumerate(round_pads):
                        toward_cut = tip - along if cut_start else along - tip
                        distance = math.hypot(toward_cut, lateral - across)
                        # Repair clearances above the cap fall outside this window.
                        if (
                            toward_cut > 0
                            and pad_radius <= distance <= pad_radius + pad_reach + width / 2
                        ):
                            round_tips[pad_index].append((distance, offset, index))
                    continue
                if not any(
                    abs(across - lateral) <= extent
                    and 0 < (tip - along if cut_start else along - tip) <= extent
                    for along, across, extent in pads
                ):
                    continue
            # A qualifying offset still establishes hatch pitch when its ink is ambiguous.
            chord = members.setdefault(offset, [])
            if not overdrawn:
                chord.append(index)

    for tips in round_tips.values():
        tips.sort()
        radii = [r for r, _, _ in tips]
        for r, offset, index in tips:
            # The clipper approximates round outlines with 16 edges per
            # quadrant. Allow the chord sagitta plus coordinate rounding.
            tolerance = r * (1 - math.cos(math.pi / 64)) + 3e-6
            lo = bisect_left(radii, r - tolerance)
            hi = bisect_right(radii, r + tolerance)
            distinct_offsets: set[int] = set()
            for i in range(lo, hi):
                distinct_offsets.add(tips[i][1])
                if len(distinct_offsets) >= 4:
                    members.setdefault(offset, []).append(index)
                    break
    return members


def _positive_lead_mark(
    footprint: Footprint,
    graphics: Sequence[FootprintGraphic],
    outline: FootprintGraphic,
    center: tuple[float, float],
    radius: float,
    *,
    require_minus: bool = False,
) -> Iterator[tuple[int, int]]:
    """Find the two strokes of a plus beside pad 1 of a marked radial body."""
    pads = sorted(footprint.pads, key=lambda pad: pad.number)
    if (
        len(pads) != 2
        or [pad.number for pad in pads] != ["1", "2"]
        or any(pad.type != "thru_hole" for pad in pads)
        or pads[0].shape not in ("rect", "roundrect")
        or pads[1].shape != "circle"
    ):
        return
    positive, negative = (p.position for p in pads)
    midpoint = tuple((a + b) / 2 for a, b in zip(positive, negative, strict=True))
    if math.dist(midpoint, center) > 1e-5:
        return

    # Some hand-fitted cans reserve more room than the painted body. A sign
    # may sit just outside the single concentric courtyard on the same face.
    rims = [radius]
    courtyard_layer = f"{_silk_side(outline.layer)}.CrtYd"
    courtyard = [g for g in graphics if g.layer == courtyard_layer]
    if len(courtyard) == 1:
        rim = courtyard[0]
        if (
            rim.graphic_type == "circle"
            and rim.center is not None
            and math.dist(rim.center, center) <= 1e-5
            and rim.radius is not None
            and rim.radius > radius
        ):
            rims.append(rim.radius)

    # The library draws the sign in footprint-local axes. Match only a
    # single horizontal and vertical with the same center and length.
    candidates = defaultdict(list)
    for index, line in enumerate(graphics):
        if line.graphic_type != "line" or line.layer != outline.layer or line.stroke_width <= 0:
            continue
        x1, y1 = line.start
        x2, y2 = line.end
        horizontal = y1 == y2
        if not horizontal and x1 != x2:
            continue
        length = math.dist(line.start, line.end)
        middle = ((x1 + x2) / 2, (y1 + y2) / 2)
        center_distance = math.dist(center, middle)
        nearest_end = min(math.dist(center, p) for p in (line.start, line.end))
        # The courtyard is a second rim for the painted body's own stroke.
        # An explicit plus/minus pair is checked against the drawn body.
        eligible_rims = (
            rims if not require_minus and line.stroke_width == outline.stroke_width else (radius,)
        )
        if length <= 2 * line.stroke_width or not any(
            rim < center_distance <= rim + length and nearest_end > rim for rim in eligible_rims
        ):
            continue
        key = tuple(round(n, 6) for n in (*middle, length, line.stroke_width))
        candidates[key].append((index, horizontal))
    for (x, y, length, width), pair in candidates.items():
        if len(pair) != 2 or pair[0][1] == pair[1][1]:
            continue
        if math.dist(positive, (x, y)) >= math.dist(negative, (x, y)):
            continue
        if require_minus or width != outline.stroke_width:
            # A bare outline or a different stroke width needs an explicit minus.
            # Reflect the plus midpoint across the perpendicular pad bisector.
            dx, dy = negative[0] - positive[0], negative[1] - positive[1]
            scale = 2 * ((x - center[0]) * dx + (y - center[1]) * dy) / (dx * dx + dy * dy)
            opposite = (round(x - scale * dx, 6), round(y - scale * dy, 6), length, width)
            minus = candidates.get(opposite, ())
            if len(minus) != 1 or not minus[0][1]:
                continue
        yield pair[0][0], pair[1][0]


# Largest silk-to-pad repair clearance (mm) a clipped round cutout may reflect.
_MAX_REPAIR_CLEARANCE_MM = 0.25


def _pad_margin_for(pcb: PCB, footprint: Footprint) -> Callable[[Any], float]:
    """Return a function giving a pad's effective mask expansion (never negative)."""
    from ..mask_geometry import board_mask_margin, pad_mask_margin

    board_margin, declared = board_mask_margin(pcb)
    board_margin = _board_mask_margin_or(board_margin, declared, 0.0)
    version = pcb._file_version()

    def margin_of(pad: Any) -> float:
        margin, _ = pad_mask_margin(pad, footprint, board_margin, declared, board_version=version)
        if margin is None or not math.isfinite(margin):
            margin = board_margin
        return max(0.0, margin)

    return margin_of


def _radial_polarity_strokes(
    footprint: Footprint, mask_margin: Callable[[Any], float] | None = None
) -> dict[int, set[object]]:
    """Map authored graphic indices to the painted runs they belong to."""
    from kicad_tools.core.arcs import arc_sweep
    from kicad_tools.validate.mask_geometry import pad_mask_sides

    marks: dict[int, set[object]] = defaultdict(set)
    for outline_index, outline in enumerate(footprint.graphics):
        if _silk_side(outline.layer) is None or outline.is_filled or outline.stroke_width <= 0:
            continue
        arc = None
        if outline.graphic_type == "circle" and outline.center is not None:
            center = outline.center
            radius = math.dist(center, outline.end)
        elif outline.graphic_type == "arc" and outline.mid is not None:
            arc = arc_sweep(outline.start, outline.mid, outline.end)
            if arc is None:
                continue
            center, radius = arc.center, arc.radius
        else:
            continue

        # Use the longest chord as the projection axis for its direction.
        # Endpoint rounding moves a parallel segment transversely by a few nm.
        directions: dict[tuple[float, float], dict[int, list[tuple[float, float, int]]]] = {}
        lines = sorted(
            (
                (index, line)
                for index, line in enumerate(footprint.graphics)
                if line.graphic_type == "line"
            ),
            key=lambda item: math.dist(item[1].start, item[1].end),
            reverse=True,
        )
        for index, line in lines:
            if (
                line.layer != outline.layer
                or line.stroke_width != outline.stroke_width
                or line.start == line.end
            ):
                continue
            ends = (line.start, line.end)
            if max(math.dist(center, p) for p in ends) > radius + line.stroke_width / 2:
                continue
            if not any(
                abs(math.dist(center, (x, y)) - radius) <= line.stroke_width / 2
                and (arc is None or arc.reaches(math.atan2(y - center[1], x - center[0])))
                for x, y in ends
            ):
                continue
            dx, dy = line.end[0] - line.start[0], line.end[1] - line.start[1]
            for ux, uy in directions:
                if abs(dx * uy - dy * ux) <= 3e-6:
                    break
            else:
                length = math.hypot(dx, dy)
                ux, uy = dx / length, dy / length
                directions[ux, uy] = defaultdict(list)
            offsets = directions[ux, uy]
            x, y = line.start[0] - center[0], line.start[1] - center[1]
            offset = round((ux * (y + dy / 2) - uy * (x + dx / 2)) * 1e6)
            offset = next((n for n in range(offset - 2, offset + 3) if n in offsets), offset)
            start, end = sorted((x * ux + y * uy, (x + dx) * ux + (y + dy) * uy))
            offsets[offset].append((start, end, index))

        for (ux, uy), offsets in directions.items():
            # A pad can clip a chord at either end, including right through
            # the opposite rim. Look for a repeated cut edge facing the pad.
            pads = []
            round_pads = []
            for pad in footprint.pads:
                x, y = pad.position[0] - center[0], pad.position[1] - center[1]
                pads.append(
                    (
                        x * ux + y * uy,
                        y * ux - x * uy,
                        math.hypot(*pad.size) / 2 + 2 * outline.stroke_width,
                    )
                )
                if pad.shape == "circle" and _silk_side(outline.layer) in pad_mask_sides(pad):
                    along, across, _ = pads[-1]
                    # Cutout reach: mask aperture plus the repair clearance and
                    # half the stroke that the clipper keeps clear of it.
                    reach = (mask_margin(pad) if mask_margin else 0.0) + _MAX_REPAIR_CLEARANCE_MM
                    round_pads.append((along, across, pad.size[0] / 2, reach))
            members = _painted_chords(offsets, radius, outline.stroke_width, pads, round_pads)
            for run in _hatch_runs(sorted(members), outline.stroke_width * 1e6):
                mark = object()
                marks[outline_index].add(mark)
                for offset in run:
                    for index in members[offset]:
                        marks[index].add(mark)
        painted = outline_index in marks
        if painted or outline.graphic_type == "circle":
            for first, second in _positive_lead_mark(
                footprint, footprint.graphics, outline, center, radius, require_minus=not painted
            ):
                # Its own mark: the plus can still collide with the body and other ink.
                mark = object()
                marks[first].add(mark)
                marks[second].add(mark)
    return marks


def _radial_plus_strokes(
    footprint: Footprint, mask_margin: Callable[[Any], float] | None = None
) -> set[int]:
    """Graphic indices of the ``+`` beside pad 1 that the radial detector marks.

    :func:`_radial_polarity_strokes` marks the polarity *sector* too -- the
    outline and its hatch chords -- and that is body art a maximum body is
    allowed to hide; only the sign itself is ink an assembler must see, so
    this keeps the strokes :func:`_positive_lead_mark` pairs and drops the
    rest.  The outline selection mirrors the detector's so the two agree on
    ``painted``, and hence on whether an unhatched can needs an explicit
    minus (#11234).
    """
    from kicad_tools.core.arcs import arc_sweep

    marks = _radial_polarity_strokes(footprint, mask_margin)
    plus: set[int] = set()
    for outline_index, outline in enumerate(footprint.graphics):
        if _silk_side(outline.layer) is None or outline.is_filled or outline.stroke_width <= 0:
            continue
        if outline.graphic_type == "circle" and outline.center is not None:
            center, radius = outline.center, math.dist(outline.center, outline.end)
        elif outline.graphic_type == "arc" and outline.mid is not None:
            arc = arc_sweep(outline.start, outline.mid, outline.end)
            if arc is None:
                continue
            center, radius = arc.center, arc.radius
        else:
            continue
        painted = outline_index in marks
        if not (painted or outline.graphic_type == "circle"):
            continue
        for first, second in _positive_lead_mark(
            footprint,
            footprint.graphics,
            outline,
            center,
            radius,
            require_minus=not painted,
        ):
            plus.update((first, second))
    return plus


def check_silk_overlap(
    pcb: PCB,
    design_rules: DesignRules,
) -> DRCResults:
    """Geometric check: silkscreen printed on top of other silkscreen.

    Silk-over-silk renders both elements illegible (the refdes you need at
    assembly and rework time is the usual casualty).  kicad-cli reports this as
    ``silk_overlap``; before #4612 kct had no producer for it at all, so an
    entire kicad-cli rule class was invisible to a kct-only workflow even though
    :data:`~kicad_tools.drc.violation.ViolationType.SILK_OVERLAP` and its fix
    suggestions were already wired up downstream.

    **Counting model: one violation per unordered (silk item, silk item) pair,
    matching ``kicad-cli pcb drc``.**  A silk element never pairs with itself,
    and each colliding pair is emitted exactly once (never as both ``(A, B)``
    and ``(B, A)``).  Front and back silk are indexed separately, so F-side silk
    can never pair with B-side silk.

    **Same-footprint pairs DO count.**  A reference designator overlapping its
    own footprint's courtyard/outline art is a real, reportable finding, not a
    self-collision to filter out.  kicad-cli is the tiebreaker here and it was
    measured directly (2026-08-04, KiCad 10.0.5) on the synthetic probe fixture
    that mirrors ``tests/test_validate_silkscreen.py``'s
    ``test_same_footprint_refdes_over_own_graphic_flags``::

        silk_overlap | warning | Reference field of A1 <-> Segment of A1 on F.Silkscreen
        silk_overlap | warning | Reference field of B1 <-> Reference field of C1

    Both the same-footprint pair and the cross-footprint pair fire, so this
    function excludes neither.

    **Detection is bare intersection, not clearance.**  KiCad's silk-to-silk
    test enforces a configurable *clearance* (silk must be some distance apart);
    this check requires the modeled geometries to actually overlap and needs
    no new profile field. It can miss clearance-only findings. Text bounding
    boxes can also overlap when the actual glyph strokes do not, so this
    approximation can report false positives relative to native KiCad.

    Args:
        pcb: The PCB to check.
        design_rules: Design rules (unused; detection is bare geometric
            intersection, gated by :data:`_MIN_SILK_OVERLAP_AREA_MM2`).

    Returns:
        DRCResults containing any ``silk_overlap`` warnings.
    """
    del design_rules  # bare intersection; no profile field participates
    require_shapely("silk-overlap geometry")
    from shapely import STRtree
    from shapely.geometry import Point

    results = DRCResults(rules_checked=1)

    # A library outline is often several joined line primitives. Their round
    # stroke caps overlap at the common vertex, which is intentional artwork,
    # not the line crossings or text collisions this rule detects.
    #
    # The line-endpoint exemption stays line-ONLY on purpose, and
    # #5811's new poly support does not widen it: the exemption is defined by
    # :func:`_shared_endpoint` over a primitive's TWO endpoints, which a
    # polygon (a closed ring, already one primitive) does not have.  A polygon
    # overlapping an adjacent stroke is a genuine overlap of two separately
    # drawn shapes, exactly as a rect overlapping a line already is.
    #
    # A lead line ending on its own footprint's rect body outline is the same
    # one drawing (#8159): rects are recorded separately (their ring has no
    # 2-endpoint form) and only ever paired with a line of the same footprint.
    #
    # Each table is keyed by (label, geometry bytes) and holds the stroke's
    # board-frame points with its width.
    line_endpoints: dict[
        tuple[str, bytes], tuple[tuple[tuple[float, float], tuple[float, float]], float]
    ] = {}
    rect_rings: dict[tuple[str, bytes], tuple[list[tuple[float, float]], float]] = {}
    # Arcs (#8863) are open strokes too: an arc joined end-to-end to a line or
    # another arc of the same footprint is one drawn outline, so overlap
    # confined to the shared joint is not a finding.
    arc_endpoints: dict[
        tuple[str, bytes], tuple[tuple[tuple[float, float], tuple[float, float]], float]
    ] = {}

    # One silk traversal, shared with silk_over_copper / silk_edge_clearance;
    # partition by side so F silk never pairs with B silk.  The joint tables
    # above are filled in the same pass, from the graphic and transform each
    # footprint stroke was built from, so no stroke is built twice (#12040).
    by_side: dict[str, list[_SilkElement]] = {"F": [], "B": []}
    for element in _iter_silk_sources(pcb, radial_marks=True):
        by_side[element.side].append(element)
        graphic, transform = element.graphic, element.transform
        if (
            element.footprint is None
            or graphic is None
            or transform is None
            or graphic.graphic_type not in ("line", "rect", "arc")
        ):
            continue
        key = (element.label, element.geom.wkb)
        if graphic.graphic_type == "rect":
            sx, sy = graphic.start
            ex, ey = graphic.end
            ring = [(sx, sy), (ex, sy), (ex, ey), (sx, ey), (sx, sy)]
            rect_rings[key] = ([transform(p) for p in ring], graphic.stroke_width)
            continue
        endpoints = arc_endpoints if graphic.graphic_type == "arc" else line_endpoints
        endpoints[key] = (
            (transform(graphic.start), transform(graphic.end)),
            graphic.stroke_width,
        )

    found: list[DRCViolation] = []
    for entries in by_side.values():
        if len(entries) < 2:
            continue
        tree = STRtree([element.geom for element in entries])
        for i, first in enumerate(entries):
            geom, label_a, uuid_a = first.geom, first.label, first.uuid
            for raw_idx in tree.query(geom):
                j = int(raw_idx)
                # Skip self-pairing, and emit each unordered pair once by
                # keeping only j > i.  Compared by INDEX, not geometry: two
                # identical refdes boxes on different parts are distinct
                # elements and must still pair with each other.
                if j <= i:
                    continue
                second = entries[j]
                other_geom, label_b, uuid_b = second.geom, second.label, second.uuid
                if not geom.intersects(other_geom):
                    continue
                # Two strokes of one painted polarity run are one drawing.
                if first.marks and second.marks and first.marks & second.marks:
                    if not geom.equals(other_geom):
                        continue
                overlap = geom.intersection(other_geom)
                if overlap.area < _MIN_SILK_OVERLAP_AREA_MM2:
                    continue
                a = line_endpoints.get((label_a, geom.wkb))
                b = line_endpoints.get((label_b, other_geom.wkb))
                if label_a.split(" (")[0] == label_b.split(" (")[0]:
                    line_rect = None
                    if a is not None and (label_b, other_geom.wkb) in rect_rings:
                        line_rect = (a, rect_rings[(label_b, other_geom.wkb)])
                    elif b is not None and (label_a, geom.wkb) in rect_rings:
                        line_rect = (b, rect_rings[(label_a, geom.wkb)])
                    if line_rect is not None:
                        contact = _line_rect_contact(line_rect[0][0], line_rect[1][0])
                        if contact is not None:
                            joint = Point(contact).buffer(max(line_rect[0][1], line_rect[1][1]))
                            if overlap.difference(joint).area < 1e-9:
                                continue
                arc_a = arc_endpoints.get((label_a, geom.wkb))
                arc_b = arc_endpoints.get((label_b, other_geom.wkb))
                info_a = arc_a or a
                info_b = arc_b or b
                if (
                    label_a.split(" (")[0] == label_b.split(" (")[0]
                    and (arc_a is not None or arc_b is not None)
                    and info_a is not None
                    and info_b is not None
                ):
                    ends_a, width_a = info_a
                    ends_b, width_b = info_b
                    joint_point = _shared_endpoint(ends_a, ends_b)
                    if joint_point is not None:
                        joint = Point(joint_point).buffer(max(width_a, width_b))
                        if overlap.difference(joint).area < 1e-9:
                            continue
                if label_a == label_b and a is not None and b is not None:
                    # Duplicate lines share both endpoints and must still
                    # flag; _shared_endpoint returns None in that case.
                    joint_point = _shared_endpoint(a[0], b[0])
                    if joint_point is not None:
                        end_a = a[0][1] if a[0][0] == joint_point else a[0][0]
                        origin_b, end_b = (
                            b[0]
                            if math.dist(b[0][0], joint_point) <= _CLEARANCE_EPSILON_MM
                            else (b[0][1], b[0][0])
                        )
                        da = (end_a[0] - joint_point[0], end_a[1] - joint_point[1])
                        # Use each stroke's own endpoint as its vector origin.
                        # Snapping B to A's tolerant joint would tilt parallel
                        # strokes and misclassify short overdraw as a corner.
                        db = (end_b[0] - origin_b[0], end_b[1] - origin_b[1])
                        # Same-direction collinear lines overlap, even if the
                        # shorter line fits entirely inside the joint buffer.
                        # Opposite directions form a valid straight continuation.
                        collinear_overlap = da[0] * db[0] + da[1] * db[1] > 0 and abs(
                            da[0] * db[1] - da[1] * db[0]
                        ) <= 1e-9 * math.hypot(*da) * math.hypot(*db)
                        joint = Point(joint_point).buffer(max(a[1], b[1]))
                        if not collinear_overlap and overlap.difference(joint).area < 1e-9:
                            continue
                    else:
                        t_point = _t_joint_point(a[0], b[0])
                        if t_point is not None:
                            joint = Point(t_point).buffer(max(a[1], b[1]))
                            if overlap.difference(joint).area < 1e-9:
                                continue
                # Same-label siblings (e.g. several fp_line strokes on one
                # footprint) are otherwise indistinguishable in `items` --
                # append the element's own UUID so a per-corner waiver can
                # target exactly one of them (#4987).
                item_a = f"{label_a} {{{uuid_a}}}" if uuid_a else label_a
                item_b = f"{label_b} {{{uuid_b}}}" if uuid_b else label_b
                found.append(
                    DRCViolation(
                        rule_id="silk_overlap",
                        severity="warning",
                        message=(f"Silkscreen {label_a} overlaps silkscreen {label_b}"),
                        location=first.location,
                        layer=first.layer,
                        items=(item_a, item_b),
                    )
                )

    # STRtree.query order is unspecified; sort for deterministic reporting.
    for violation in sorted(found, key=lambda v: (v.items[0], v.items[1])):
        results.add(violation)

    return results


def _iter_board_frame_texts(
    pcb: PCB,
) -> Iterator[tuple[_Geometry, str, tuple[float, float], str, str, str]]:
    """Yield ``(geom, label, location, layer, uuid, item)`` per visible silk text.

    Geometry is in the board-relative frame the outline uses.  Footprint
    positions are already shifted by the board origin at parse time, but
    board-level ``gr_text`` positions are the file's sheet-absolute values, so
    those are shifted here -- without that a ``gr_text`` on a board with a
    non-zero origin reads as hundreds of mm off the board.
    """
    ox, oy = getattr(pcb, "_board_origin", (0.0, 0.0))
    for footprint in pcb.footprints:
        transform = _fp_transform(footprint)
        for fp_text in footprint.texts:
            if _silk_side(fp_text.layer) is None or fp_text.hidden:
                continue
            center = transform(fp_text.position)
            geom = _text_bbox_geometry(
                fp_text.text,
                fp_text.font_size,
                fp_text.font_thickness,
                center,
                _footprint_text_drawn_angle(fp_text.rotation, fp_text.keep_upright),
                fp_text.justify,
            )
            if geom is None:
                continue
            label = f"{footprint.reference} ({fp_text.text_type})"
            yield geom, label, center, fp_text.layer, fp_text.uuid, label
    for text in pcb.texts:
        if _silk_side(text.layer) is None or text.hidden:
            continue
        center = (text.position[0] - ox, text.position[1] - oy)
        geom = _text_bbox_geometry(
            text.text,
            text.font_size,
            text.font_thickness,
            center,
            text.rotation,
            text.justify,
        )
        if geom is None:
            continue
        label = text.text[:20] if text.text else "gr_text"
        yield geom, label, center, text.layer, text.uuid, label


def _outline_material(pcb: PCB) -> _Geometry | None:
    """Board material polygon (outline minus cutouts), or ``None`` if unprovable.

    Reuses the place-refs resolver so ``kct check`` and ``kct place-silk-refs``
    agree on what counts as board.  Any outline the resolver cannot prove
    (unsupported curves, open contours, synthetic PCBs without a parse tree) yields
    ``None`` and the off-board test is skipped rather than guessed.
    """
    from shapely.geometry import Polygon

    from kicad_tools.silkscreen.place_refs import _board_material

    try:
        _segments, material, error = _board_material(pcb, Polygon)  # type: ignore[arg-type]
    except (AttributeError, TypeError, ValueError):
        return None
    return None if error else material


def check_silk_edge_clearance(
    pcb: PCB,
    design_rules: DesignRules,
) -> DRCResults:
    """Geometric check: silk text/graphics too close to the board edge.

    For each silk element, computes the minimum distance from its geometry to
    the ``Edge.Cuts`` outline.  Emits a ``silk_edge_clearance`` **warning** if
    the silk crosses the outline or sits within :data:`SILK_EDGE_CLEARANCE_MM`
    of it, or (#7228) lies wholly outside the board material (reported as
    ``outside``, with no distance).  No-op when the board has no outline (mirrors
    ``EdgeClearanceRule.check``).

    **Counting model: one violation per (silk item, outline) pair, matching
    ``kicad-cli pcb drc``.**  The outline is treated as a single object, so this
    is one violation per offending silk item -- unlike ``silk_over_copper``,
    where each colliding aperture counts separately.

    Args:
        pcb: The PCB to check.
        design_rules: Design rules (unused; threshold is the module constant).

    Returns:
        DRCResults containing any ``silk_edge_clearance`` warnings.
    """
    del design_rules  # threshold is the named module constant
    require_shapely("silk-edge-clearance geometry")
    from shapely.geometry import MultiLineString

    results = DRCResults(rules_checked=1)

    outline_segments = pcb.get_board_outline_segments()
    if not outline_segments:
        return results

    outline = MultiLineString([[seg_start, seg_end] for seg_start, seg_end in outline_segments])

    # Text wholly off the board (#7228) prints on no substrate, and the
    # distance to the nearest edge says nothing about that.  Only text: a
    # connector's body-outline strokes overhanging the edge by design (board 03
    # J1, #6494) are drawn to be clipped, not read.
    off_board: set[tuple[str, str]] = set()
    material = _outline_material(pcb)
    if material is not None:
        for geom, silk_label, location, layer, uuid, silk_item in _iter_board_frame_texts(pcb):
            if geom.intersects(material):
                continue
            off_board.add((silk_item, uuid))
            results.add(
                DRCViolation(
                    rule_id="silk_edge_clearance",
                    severity="warning",
                    message=f"Silkscreen {silk_label} lies outside the board outline",
                    location=location,
                    layer=layer,
                    actual_value=None,
                    required_value=SILK_EDGE_CLEARANCE_MM,
                    items=(silk_item, "Edge.Cuts"),
                )
            )

    for _side, geom, silk_label, location, layer, uuid, silk_item in _iter_silk_elements(pcb):
        if (silk_item, uuid) in off_board:
            continue
        distance = max(0.0, geom.distance(outline) - getattr(outline_segments, "max_error_mm", 0.0))
        if distance < SILK_EDGE_CLEARANCE_MM - _CLEARANCE_EPSILON_MM:
            results.add(
                DRCViolation(
                    rule_id="silk_edge_clearance",
                    severity="warning",
                    message=(
                        f"Silkscreen {silk_label} to board edge {distance:.3f}mm "
                        f"< minimum {SILK_EDGE_CLEARANCE_MM:.2f}mm"
                    ),
                    location=location,
                    layer=layer,
                    actual_value=distance,
                    required_value=SILK_EDGE_CLEARANCE_MM,
                    # Per-primitive name (#6015): the generic ``J1 (fp_line)``
                    # label gave every offending stroke of a footprint one key.
                    items=(silk_item, "Edge.Cuts"),
                )
            )

    return results


def _has_replacement_silk_text(
    pcb: PCB,
    footprint: Any,
    layer: str,
    Polygon: Any,
) -> bool:
    """True if a visible board silk text on ``layer``'s side is centred in the courtyard (#9435).

    ``gr_text`` positions are sheet-absolute while footprints are already
    shifted by the board origin, so the text centre is shifted here, as in
    :func:`_iter_board_frame_texts`.  Returns ``False`` when the footprint has
    no resolvable courtyard on that side -- nothing to prove, so keep flagging.
    """
    from shapely.geometry import Point

    from kicad_tools.geometry.courtyard import _courtyard_polygon, _side_has_geometry

    side = _silk_side(layer)
    if side is None or not _side_has_geometry(footprint, side):
        return False
    courtyard = _courtyard_polygon(footprint, side, Polygon)
    if courtyard is None:
        return False
    courtyard = courtyard.buffer(_CLEARANCE_EPSILON_MM)
    ox, oy = getattr(pcb, "_board_origin", (0.0, 0.0))
    for text in pcb.texts:
        if text.hidden or not text.text or _silk_side(text.layer) != side:
            continue
        center = (text.position[0] - ox, text.position[1] - oy)
        geom = _text_bbox_geometry(
            text.text,
            text.font_size,
            text.font_thickness,
            center,
            text.rotation,
            text.justify,
        )
        if geom is not None and courtyard.contains(Point(geom.centroid.x, geom.centroid.y)):
            return True
    return False


def check_silk_ref_obscured(
    pcb: PCB,
    design_rules: DesignRules,
) -> DRCResults:
    """Advisory: a reference designator that cannot be read on the board (#7228).

    Flags, per footprint, a reference that is either hidden (``hide yes``) or
    whose visible text box lies entirely inside its own component's courtyard
    (the body / F.Fab outline the assembler cannot see through).  The
    containment test is the one ``kct place-silk-refs`` plans against
    (:func:`~kicad_tools.silkscreen.place_refs._courtyard_polygon`), so the
    fix it offers clears this finding.

    A hidden reference is **not** reported when the board replaces it with a
    visible board-level silkscreen text (``gr_text``, e.g. a function label such
    as "PWR") on the same side whose box centre lies inside the footprint's
    courtyard (#9435).  The designator is then hidden on purpose and something
    readable sits where it was.  The test is deliberately geometric and cheap:
    any unrelated visible silk text centred inside the courtyard also exempts
    the footprint.  A hidden reference with no such text, and a visible
    reference inside its own courtyard, are still flagged.
    """
    require_shapely("silk-ref-obscured geometry")
    from shapely.geometry import Polygon

    from kicad_tools.geometry.courtyard import (
        _courtyard_polygon,
        _side_has_geometry,
        is_fiducial_footprint,
    )
    from kicad_tools.silkscreen.place_refs import (
        _find_reference_node,
        _oriented_text_geometry,
        _read_text_angle,
    )

    results = DRCResults(rules_checked=1)
    # Operator ruling 2026-11-20 (#9795, Issue #9798): a reference hidden
    # under a component body is an error under the jlcpcb profiles.
    severity = (
        "error" if bool(getattr(design_rules, "silk_under_body_is_error", False)) else "warning"
    )

    for footprint in pcb.footprints:
        ref_text = next((t for t in footprint.texts if t.text_type == "reference"), None)
        if ref_text is None or not footprint.reference:
            continue
        item = f"{footprint.reference} (reference)"
        if ref_text.hidden:
            if is_fiducial_footprint(footprint):
                continue  # hiding fiducial references is the convention (#8540)
            if (
                footprint.exclude_from_bom
                and footprint.exclude_from_pos_files
                and footprint.pads
                and all(
                    pad.type == "np_thru_hole"
                    and not pad.number
                    and not pad.net_number
                    and not pad.net_name
                    for pad in footprint.pads
                )
            ):
                continue  # Bare tooling holes have no part to identify (#10350).
            if _has_replacement_silk_text(pcb, footprint, ref_text.layer, Polygon):
                continue  # hidden on purpose, replaced by a function label (#9435)
            results.add(
                DRCViolation(
                    rule_id="silk_ref_obscured",
                    severity=severity,
                    message=f"Reference designator {footprint.reference} is hidden",
                    location=footprint.position,
                    layer=ref_text.layer,
                    items=(item, "hidden"),
                )
            )
            continue
        side = _silk_side(ref_text.layer)
        if side is None or not _side_has_geometry(footprint, side):
            continue
        courtyard = _courtyard_polygon(footprint, side, Polygon)
        if courtyard is None:
            continue
        center = _fp_transform(footprint)(ref_text.position)
        ref_node = _find_reference_node(footprint)
        angle = _footprint_text_drawn_angle(
            _read_text_angle(ref_node) if ref_node is not None else 0.0,
            ref_text.keep_upright,
        )
        geom = _oriented_text_geometry(
            ref_text.text,
            ref_text.font_size,
            ref_text.font_thickness,
            center,
            angle,
            ref_text.justify,
        )
        if geom is None:
            continue
        if courtyard.buffer(_CLEARANCE_EPSILON_MM).contains(geom):
            results.add(
                DRCViolation(
                    rule_id="silk_ref_obscured",
                    severity=severity,
                    message=(
                        f"Reference designator {footprint.reference} lies entirely "
                        f"inside its own component body"
                    ),
                    location=center,
                    layer=ref_text.layer,
                    items=(item, "courtyard"),
                )
            )

    return results


# ---------------------------------------------------------------------------
# Silk keepouts (Issue #9798): rule areas whose sibling ``.kicad_dru`` forbids
# silk there, plus the error check and the under-body check the operator
# ruling of 2026-11-20 (#9795) asks for.
# ---------------------------------------------------------------------------

# Silk layer names, mapped to the side they print on.  Mirrors
# :data:`FRONT_SILK_LAYERS` / :data:`BACK_SILK_LAYERS` but keyed for lookup.
_SILK_LAYER_SIDES: dict[str, str] = {
    "F.SilkS": "F",
    "F.Silkscreen": "F",
    "B.SilkS": "B",
    "B.Silkscreen": "B",
}

# ``A.intersectsArea('...')`` references inside a ``.kicad_dru`` condition.
# The capture keeps KiCad's one escape (``\'``) and the string is unescaped
# by :func:`_dru_unquote_ref`.
_DRU_INTERSECTS_AREA_RE = re.compile(r"\.intersectsArea\(\s*'((?:\\.|[^'\\])*)'\s*\)")
_DRU_AREA_UUID_RE = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")

# The area form is one or more positive terms joined by OR.
_DRU_TERM = r"A\.intersectsArea\(\s*'(?:\\.|[^'\\])*'\s*\)"
_DRU_SUPPORTED_CONDITION_RE = re.compile(
    rf"\s*(?:{_DRU_TERM}(?:\s*\|\|\s*{_DRU_TERM})*"
    rf"|\(\s*{_DRU_TERM}(?:\s*\|\|\s*{_DRU_TERM})*\s*\))\s*"
)
_DRU_TYPED_CONDITION_RE = re.compile(
    rf"(?:(?P<before>{_DRU_TERM})\s*&&\s*)?"
    r"A\.Type\s*==\s*'(?P<kind>(?:\\.|[^'\\])*)'"
    rf"(?:\s*&&\s*(?P<after>{_DRU_TERM}))?"
)


@dataclass(frozen=True)
class SilkKeepoutArea:
    """One rule area where silk is forbidden by the board's ``.kicad_dru``.

    KiCad's five built-in rule-area flags cover tracks, vias, pads, pours and
    footprints -- none of them is silk.  A keepout forbids printed objects
    only through an area-specific custom rule such as::

        (rule "printed legend keepout"
          (layer "F.SilkS")
          (condition "A.intersectsArea('no_ink')")
          (constraint disallow text graphic))

    :func:`resolve_silk_keepouts` resolves those rules against the board's
    own rule areas.  ``polygon`` is board-relative (the frame every
    :func:`_iter_silk_elements` geometry lives in), so the checker and the
    clipper in ``repair_silkscreen`` share one definition of the area.
    """

    polygon: Any
    #: ``(side, kind)`` pairs this area forbids. Native types are graphic,
    #: text, text box and table. Pairing is kept per rule: a rule that forbids text on
    #: the front and another that forbids graphics on the back must not
    #: forbid all four combinations.
    forbidden: frozenset[tuple[str, str]]
    label: str
    # A later ignored rule wins for an entire item that intersects its area.
    exceptions: dict[tuple[str, str], tuple[Any, ...]] = field(default_factory=dict, hash=False)

    def forbids(self, side: str, kind: str) -> bool:
        """Whether silk of ``kind`` on ``side`` is forbidden in this area."""
        return (side, kind) in self.forbidden

    def forbids_item(self, side: str, kind: str, ink: Any) -> bool:
        """Whether this area forbids the printed geometry of this item."""
        return (
            self.forbids(side, kind)
            and self.polygon.intersects(ink)
            and not any(area.intersects(ink) for area in self.exceptions.get((side, kind), ()))
        )

    @property
    def sides(self) -> frozenset[str]:
        """Every side the area forbids some kind of silk on."""
        return frozenset(side for side, _kind in self.forbidden)

    @property
    def disallow_text(self) -> bool:
        return any(kind in ("text", "text box", "table") for _side, kind in self.forbidden)

    @property
    def disallow_graphic(self) -> bool:
        return any(kind == "graphic" for _side, kind in self.forbidden)


def _dru_unquote_ref(ref: str) -> str:
    r"""Undo KiCad's single DRC-expression escape (``\'`` -> ``'``).

    Measured behaviour from :mod:`kicad_tools.manufacturers.keepout_dru`:
    the expression lexer decodes only ``\'``; every other backslash is
    literal.  A trailing backslash was written as the ``?`` wildcard.
    """
    return ref.replace("\\'", "'")


def _kicad_name_matches(name: str, pattern: str) -> bool:
    """KiCad name patterns support * and ? and leave brackets literal."""
    return fnmatch.fnmatchcase(name, pattern.replace("[", "[[]"))


def _matching_silk_sides(layer_specs: Sequence[str]) -> frozenset[str]:
    """Printable sides selected by the layer names or patterns on a rule or area."""
    return frozenset(
        side
        for silk_name, side in _SILK_LAYER_SIDES.items()
        if any(_kicad_name_matches(silk_name, spec) for spec in layer_specs)
    )


def _silk_keepout_scope(
    condition: str | None, kinds: frozenset[str]
) -> tuple[frozenset[str], list[str]] | None:
    """Return item kinds and area references, or None for an unresolved condition."""
    if condition is None:
        return kinds, []
    condition = condition.strip()
    if not _DRU_SUPPORTED_CONDITION_RE.fullmatch(condition):
        # A single equality alone or ANDed with one positive area term.
        typed = _DRU_TYPED_CONDITION_RE.fullmatch(condition)
        if typed is None or (typed["before"] and typed["after"]):
            return None
        # KiCad matches Type strings case-insensitively and accepts * and ?.
        pattern = _dru_unquote_ref(typed["kind"]).casefold()
        kinds = frozenset(kind for kind in kinds if _kicad_name_matches(kind, pattern))
        condition = typed["before"] or typed["after"] or ""
    return kinds, [_dru_unquote_ref(ref) for ref in _DRU_INTERSECTS_AREA_RE.findall(condition)]


def _silk_keepout_dru_rules(
    dru_path: Path,
    unsupported: list[tuple[str, str]],
) -> list[tuple[frozenset[str] | None, frozenset[str], list[str], bool]]:
    """Parse silk-forbidding rules from a ``.kicad_dru`` file.

    Yields ``(silk_sides, kinds, area_references, ignored)`` per rule with a
    ``disallow`` constraint naming ``text`` and/or ``graphic``. Other constraint
    types can precede or follow it. Ignored rules retain their priority.
    ``silk_sides`` is ``None`` when the rule carries no ``(layer ...)``
    clause of its own -- the caller then resolves sides from the referenced
    area -- and an empty frozenset when the clause names no silk layer (a
    rule scoped to copper cannot forbid printable ink, wherever the area
    sits). An unconditional exemption applies to every referenced area on
    its matching sides. Active rules must name an area. An exemption with
    an unresolved condition could apply anywhere on its sides and item
    kinds. It protects those items from lower-priority rules and is named
    in ``unsupported``. A malformed file warns on stderr and yields nothing.
    """
    try:
        from kicad_tools.sexp.parser import parse_string

        # A ``.kicad_dru`` file is a *sequence* of top-level expressions
        # (``(version 1)``, then one ``(rule ...)`` each); this repo's
        # parser expects a single root, so wrap the document in one.
        doc = parse_string(f"(dru\n{dru_path.read_text(encoding='utf-8')}\n)")
    except Exception as exc:  # defensive: a bad sidecar must not fail a check
        print(
            f"Warning: could not parse {dru_path} ({type(exc).__name__}: {exc}); "
            "silk keepout rules were not read.",
            file=sys.stderr,
        )
        return []
    rules: list[tuple[frozenset[str] | None, frozenset[str], list[str], bool]] = []
    for node in doc.children:
        if node.is_atom or node.name != "rule":
            continue
        constraints = node.find_children("constraint")
        by_type = {c.get_string(0): c for c in constraints}
        if len(by_type) != len(constraints):
            # KiCad rejects the rule file when one rule repeats a constraint
            # type. Clipping from the remaining rules would destroy legal ink.
            rule_name = node.get_string(0) or "(unnamed)"
            detail = "Repeated constraint type. The sidecar cannot establish any silk keepouts."
            unsupported.append((rule_name, detail))
            print(f"Warning: {dru_path}: rule {rule_name!r}: {detail}", file=sys.stderr)
            return []
        constraint = by_type.get("disallow")
        if constraint is None:
            continue
        kinds = frozenset(str(c.value) for c in constraint.children[1:] if c.is_atom) & {
            "text",
            "graphic",
        }
        if not kinds:
            continue
        # disallow text covers all three native item types. A.Type compares
        # their distinct names (including wildcards) before rule priority.
        if "text" in kinds:
            kinds |= {"text box", "table"}
        layer_node = node.find("layer") or node.find("layers")
        sides: frozenset[str] | None = None
        if layer_node is not None:
            layer_names = [str(c.value) for c in layer_node.children if isinstance(c.value, str)]
            sides = _matching_silk_sides(layer_names)
            if not sides:
                continue
        severity = node.find_child("severity")
        ignored = severity is not None and severity.get_string(0) == "ignore"
        condition = node.find("condition")
        condition_text = (condition.get_string(0) or "") if condition is not None else None
        scope = _silk_keepout_scope(condition_text, kinds)
        if scope is None:
            if not ignored and not _DRU_INTERSECTS_AREA_RE.search(condition_text or ""):
                continue  # This active rule does not specify a silk keepout area.
            rule_name = node.get_string(0) or "(unnamed)"
            layers = ", ".join(f"{side}.SilkS" for side in sorted(sides or {"F", "B"}))
            detail = (
                f"Cannot evaluate {condition_text!r} for {', '.join(sorted(kinds))} on {layers}."
            )
            if ignored:
                detail += (
                    " Potentially exempt items retain their ink under lower-priority keepouts."
                )
            unsupported.append((rule_name, detail))
            print(f"Warning: {dru_path}: rule {rule_name!r}: {detail}", file=sys.stderr)
            if not ignored:
                continue
            refs: list[str] = []  # It may exempt any area on these sides for these kinds.
        else:
            kinds, refs = scope
        if not kinds or (not refs and not ignored):
            continue
        rules.append((sides, kinds, refs, ignored))
    return rules


def resolve_silk_keepouts(
    pcb: PCB,
    dru_path: str | Path | None = None,
    unsupported: list[str] | None = None,
    *,
    unsupported_details: list[tuple[str, str]] | None = None,
) -> list[SilkKeepoutArea]:
    """Resolve every rule area where the board forbids silk (Issue #9798).

    Reads the ``.kicad_dru`` sibling of the board file (``dru_path``
    overrides), finds the rules whose ``disallow`` names ``text`` and/or
    ``graphic``, and resolves their ``intersectsArea`` references (UUID or
    name, wildcards as KiCad resolves them) against ``PCB.rule_areas`` and
    ``PCB.footprint_rule_areas`` -- both carry board-relative polygons.
    Several rules may address one area; each contributes its own
    ``(side, kind)`` pairs, so a front-text rule and a back-graphic rule on
    one area never forbid front graphics or back text. A later ignored
    rule exempts matching items even if its area only partly overlaps
    the active keepout. Unresolved exemptions withhold lower-priority
    findings on their sides and item kinds. Their names are returned in
    ``unsupported`` when a list is passed. ``unsupported_details`` also
    records the affected condition, side and item kinds for a repair report.

    The area's layer spec supplies the possible silk sides. An explicit
    rule layer restricts them to the sides shared by the rule and the area.
    A copper-only area therefore leaves printable ink legal. Unresolvable
    references are skipped silently: the native DRC reports them on the
    pinned image, not kct.

    Returns ``[]`` when the board was not loaded from a file and no
    ``dru_path`` was given.
    """
    require_shapely("silk keepout geometry")
    from shapely.geometry import Polygon as _Polygon

    if dru_path is None:
        board_path = getattr(pcb, "_path", None)
        if board_path is None:
            return []
        dru_path = Path(board_path).with_suffix(".kicad_dru")
    dru_path = Path(dru_path)
    if not dru_path.exists():
        return []

    zones = pcb.rule_areas + pcb.footprint_rule_areas
    # KiCad gives later rules priority for the same item kind. Record the
    # higher-priority exceptions in effect when each active rule is reached.
    ignored_zones: dict[tuple[str, str], set[int]] = {}
    pairs_by_zone: dict[int, dict[tuple[str, str], frozenset[int]]] = {}
    issues: list[tuple[str, str]] = []
    rules = _silk_keepout_dru_rules(dru_path, issues)
    if unsupported is not None:
        unsupported.extend(name for name, _ in issues)
    if unsupported_details is not None:
        unsupported_details.extend(issues)
    for rule_sides, kinds, refs, ignored in reversed(rules):
        for index, zone in enumerate(zones):
            if refs and not any(_zone_matches_reference(zone, ref) for ref in refs):
                continue
            resolved = _matching_silk_sides(zone.layers or [zone.layer])
            if rule_sides is not None:
                resolved &= rule_sides
            for side in resolved:
                for kind in kinds:
                    pair = (side, kind)
                    if ignored:
                        ignored_zones.setdefault(pair, set()).add(index)
                    else:
                        exceptions = ignored_zones.get(pair, set())
                        if index not in exceptions:
                            pairs_by_zone.setdefault(index, {}).setdefault(
                                pair, frozenset(exceptions)
                            )
    if not pairs_by_zone:
        return []
    indices = set(pairs_by_zone).union(*ignored_zones.values())
    polygons = {}
    for index in indices:
        zone = zones[index]
        contours = zone.rule_area_contours or [zone.polygon]
        if any(len(ring) < 3 for ring in contours):
            continue
        polygon = _Polygon(contours[0], holes=contours[1:])
        if not polygon.is_valid:
            polygon = polygon.buffer(0)
        if not polygon.is_empty and polygon.area > 0:
            polygons[index] = polygon
    areas: list[SilkKeepoutArea] = []
    for index in sorted(pairs_by_zone):
        zone = zones[index]
        if index not in polygons:
            continue
        uuid = (zone.uuid or "").strip()
        name = zone.name or ""
        label = f"{name} [{uuid}]" if name and uuid else (name or uuid)
        parent = (getattr(zone, "parent_reference", "") or "").strip()
        if parent:
            label = f"{label} in {parent}"
        areas.append(
            SilkKeepoutArea(
                polygon=polygons[index],
                forbidden=frozenset(pairs_by_zone[index]),
                label=label,
                exceptions={
                    pair: tuple(polygons[i] for i in indices if i in polygons)
                    for pair, indices in pairs_by_zone[index].items()
                    if indices
                },
            )
        )
    return areas


def _zone_matches_reference(zone: Zone, ref: str) -> bool:
    """Whether an ``intersectsArea`` reference addresses ``zone``.

    A complete UUID selects by ID even if another area carries that name.
    All other references match the authored area name with * and ? wildcards.
    """
    if _DRU_AREA_UUID_RE.fullmatch(ref):
        return ref.lower() == (zone.uuid or "").lower()
    return bool(ref) and _kicad_name_matches(zone.name or "", ref)


def check_silk_in_keepout(
    pcb: PCB,
    design_rules: DesignRules | None = None,
    *,
    dru_path: str | Path | None = None,
) -> DRCResults:
    """Silk inside a keepout that forbids silk (Issue #9798) -- an error.

    The areas are :func:`resolve_silk_keepouts`'s: rule areas the board's
    sibling ``.kicad_dru`` forbids ``text`` and/or ``graphic`` in, on the
    silk side(s) the rule or the area names.  Every silk element of a
    forbidden kind whose printed geometry intersects such an area is one
    ``silk_in_keepout`` **error** per (silk item, area) pair -- the board
    author wrote the disallow, so printing there is a defect, whatever the
    fab profile says. ``actual_value`` measures the modeled overlap in mm².
    Where kicad-cli evaluates the same printed geometry it reports
    ``items_not_allowed`` on the same items. Native table DRC checks the
    borders while its plot also includes cell text, and a disabled text-box
    border can remain in DRC even when the artwork has no border. Kct keeps its own rule id and
    severity so the native finding and the manufacturer verdict stay
    separable.

    ``design_rules`` is unused (no manufacturer threshold) and may be
    omitted by callers that have no profile.  ``dru_path`` overrides the
    ``.kicad_dru`` sibling location (the repair pass re-checks an edited
    tree that has no file path of its own).
    """
    del design_rules
    results = DRCResults(rules_checked=1)
    for _kind, violation in _silk_keepout_findings(pcb, dru_path):
        results.add(violation)
    return results


def _silk_keepout_findings(
    pcb: PCB, dru_path: str | Path | None, *, areas: list[SilkKeepoutArea] | None = None
) -> list[tuple[str, DRCViolation]]:
    """Pair each finding with its original item kind for check and repair."""
    require_shapely("silk keepout geometry")
    from shapely import STRtree

    if areas is None:
        areas = resolve_silk_keepouts(pcb, dru_path=dru_path)
    if not areas:
        return []

    tree = STRtree([area.polygon for area in areas])
    found: list[tuple[str, DRCViolation]] = []

    def add(side, kind, geom, label, layer, location):
        for idx in tree.query(geom):
            area = areas[int(idx)]
            if area.forbids_item(side, kind, geom):
                found.append(
                    (
                        "graphic" if kind == "graphic" else "text",
                        DRCViolation(
                            rule_id="silk_in_keepout",
                            severity="error",
                            message=f"Silkscreen {label} lies in silk keepout {area.label}",
                            location=location,
                            layer=layer,
                            items=(label, area.label),
                            actual_value=geom.intersection(area.polygon).area,
                        ),
                    )
                )

    for side, kind, geom, label, _owner, layer, silk_uuid, location in _iter_silk_typed(pcb):
        add(side, kind, geom, f"{label} {{{silk_uuid}}}" if silk_uuid else label, layer, location)

    from kicad_tools.validate.native_silk_text import text_keepout_shapes

    board_path = Path(dru_path).with_suffix(".kicad_pcb") if dru_path else pcb._path
    if board_path:
        eligible = {pair for area in areas for pair in area.forbidden if pair[1] != "graphic"}
        for side, kind, label, layer, geom, location, error in text_keepout_shapes(
            pcb, eligible, board_path
        ):
            if error:
                candidates = ", ".join(area.label for area in areas if area.forbids(side, kind))
                found.append(
                    (
                        "unmeasured",
                        DRCViolation(
                            rule_id="silk_keepout_geometry_unverified",
                            severity="error",
                            layer=layer,
                            location=None,
                            message=f"Could not check {label} against {candidates}. {error}",
                            items=(label, candidates),
                        ),
                    )
                )
            else:
                add(side, kind, geom, label, layer, location)
    return sorted(found, key=lambda hit: hit[1].items)


def check_silk_under_body(
    pcb: PCB,
    design_rules: DesignRules,
) -> DRCResults:
    """Silk hidden under another component's body (Issue #9798).

    The operator ruling of 2026-11-20 (#9795) reads "silk under footprints"
    as silk that ends up under a component body once assembled, and asks
    that a rule covering only references extend to all silk on the layer.
    :func:`check_silk_ref_obscured` keeps the reference-vs-own-footprint
    half; this check covers every other silk element -- graphics and text,
    footprint-owned or board-level -- that lies entirely inside **another**
    footprint's courtyard on the same side, the same body proxy
    :func:`check_silk_ref_obscured` uses.  A silk item merely crossing a
    courtyard is not reported: only the wholly-hidden case is.

    Severity is ``error`` under a profile with ``silk_under_body_is_error``
    (the jlcpcb profiles, per the ruling) and ``warning`` elsewhere.
    """
    severity = (
        "error" if bool(getattr(design_rules, "silk_under_body_is_error", False)) else "warning"
    )
    require_shapely("silk-under-body geometry")
    from shapely.geometry import Polygon

    from kicad_tools.geometry.courtyard import _courtyard_polygon, _side_has_geometry

    results = DRCResults(rules_checked=1)

    bodies: list[tuple[str, Any, str]] = []
    for footprint in pcb.footprints:
        for side in ("F", "B"):
            if not _side_has_geometry(footprint, side):
                continue
            courtyard = _courtyard_polygon(footprint, side, Polygon)
            if courtyard is None or courtyard.is_empty:
                continue
            bodies.append((side, courtyard, footprint.reference))
    if not bodies:
        return results

    from shapely import STRtree

    tree = STRtree([courtyard for _side, courtyard, _ref in bodies])
    found: list[DRCViolation] = []
    for side, _kind, geom, label, owner, layer, silk_uuid, location in _iter_silk_typed(pcb):
        for idx in tree.query(geom):
            body_side, courtyard, body_ref = bodies[int(idx)]
            if body_side != side or body_ref == owner:
                continue
            if not courtyard.buffer(_CLEARANCE_EPSILON_MM).contains(geom):
                continue
            silk_item = f"{label} {{{silk_uuid}}}" if silk_uuid else label
            found.append(
                DRCViolation(
                    rule_id="silk_under_body",
                    severity=severity,
                    message=(
                        f"Silkscreen {label} lies entirely under component body of {body_ref}"
                    ),
                    location=location,
                    layer=layer,
                    items=(silk_item, f"{body_ref} (courtyard)"),
                )
            )
    for violation in sorted(found, key=lambda v: (v.items[0], v.items[1])):
        results.add(violation)
    return results


# Rule ids for the declared-body silk visibility check (Issue #11237).
# ``silk_body_visibility`` is the error a waiver in ``.kct_waivers.json`` would
# name (``items=(ink, "<ref> (body)")``).
SILK_BODY_VISIBILITY_RULE_ID = "silk_body_visibility"
SILK_BODY_VISIBILITY_UNVERIFIABLE_RULE_ID = "silk_body_visibility_unverifiable"
SILK_BODY_VISIBILITY_SUMMARY_RULE_ID = "silk_body_visibility_summary"

#: Required-ink kinds, in the words the findings use.
_INK_KINDS = {
    "reference": "reference text",
    "polarity": "polarity mark",
    "legend": "declared legend",
}


@dataclass(frozen=True)
class _RequiredInk:
    """Silk that an assembler must be able to read beside a fitted body."""

    kind: str  # "reference" | "polarity" | "legend"
    side: str  # "F" | "B"
    label: str
    item: str  # finding key: the label, uuid-suffixed when set
    geom: _Geometry
    location: tuple[float, float]
    layer: str


def _iter_required_silk(pcb: PCB, legends: frozenset[str]) -> Iterator[_RequiredInk]:
    """Yield the required ink of :func:`check_silk_body_visibility`.

    Three kinds, and nothing else: reference text on a silk layer; the ``+``
    beside pad 1 of a radial body that the radial detector marks; and silk
    text whose content is one of *legends*.  Body outlines, polarity
    hatching, value / user text and unlisted labels are skipped on purpose --
    a maximum body is allowed to hide those.  Geometry is the projected ink
    (stroke-width-inflated, text bounding box) in the board-relative frame of
    :func:`_iter_silk_elements`, built from the same primitives.
    """
    to_board = _board_frame_shift(pcb)
    for footprint in pcb.footprints:
        transform = _fp_transform(footprint)
        for fp_text in footprint.texts:
            side = _silk_side(fp_text.layer)
            if side is None or fp_text.hidden:
                continue
            if fp_text.text_type == "reference":
                kind, label = "reference", f"{footprint.reference} (reference)"
            elif fp_text.text in legends:
                kind, label = "legend", fp_text.text[:20]
            else:
                continue
            center = transform(fp_text.position)
            geom = _text_bbox_geometry(
                fp_text.text,
                fp_text.font_size,
                fp_text.font_thickness,
                center,
                _footprint_text_drawn_angle(fp_text.rotation, fp_text.keep_upright),
                fp_text.justify,
            )
            if geom is None:
                continue
            item = f"{label} {{{fp_text.uuid}}}" if fp_text.uuid else label
            yield _RequiredInk(kind, side, label, item, geom, center, fp_text.layer)
        polarity = _radial_plus_strokes(footprint, _pad_margin_for(pcb, footprint))
        for index in sorted(polarity):
            graphic = footprint.graphics[index]
            side = _silk_side(graphic.layer)
            if side is None:
                continue
            geom = _stroke_geometry(graphic, transform)
            if geom is None:
                continue
            middle = (
                (graphic.start[0] + graphic.end[0]) / 2,
                (graphic.start[1] + graphic.end[1]) / 2,
            )
            yield _RequiredInk(
                "polarity",
                side,
                f"{footprint.reference} (fp_{graphic.graphic_type})",
                f"{footprint.reference} ({_graphic_descriptor('fp', graphic)})",
                geom,
                transform(middle),
                graphic.layer,
            )
    for text in pcb.texts:
        side = _silk_side(text.layer)
        if side is None or text.hidden or text.text not in legends:
            continue
        center = to_board(text.position)
        geom = _text_bbox_geometry(
            text.text,
            text.font_size,
            text.font_thickness,
            center,
            text.rotation,
            text.justify,
        )
        if geom is None:
            continue
        label = text.text[:20]
        item = f"{label} {{{text.uuid}}}" if text.uuid else label
        yield _RequiredInk("legend", side, label, item, geom, center, text.layer)


def check_silk_body_visibility(
    pcb: PCB,
    design_rules: DesignRules | None,
    *,
    envelopes: BodyEnvelopes | None = None,
) -> DRCResults:
    """Silk hidden under a declared *maximum* body (Issue #11237).

    ``silk_under_body`` and ``silk_ref_obscured`` judge silk against the
    courtyard the footprint author drew, so a part whose legal maximum is
    larger than its courtyard -- a 17.00 mm sleeve under a 16.50 mm one, with
    the ``+`` reaching to 8.35 mm from the lead midpoint -- hides ink without
    a finding, and a plus only partly covered is never "entirely" under a
    body at all.  This rule measures the ink an assembler must read against
    the body the manufacturer may actually ship, which the optional
    ``.body_envelopes.json`` sidecar declares per ref (Issue #11232); it
    reuses that loader and its board-frame resolver and declares nothing a
    second way.

    Required ink, per side: reference text (any footprint's), the ``+`` the
    radial detector marks beside pad 1, and silk text listed in an entry's
    ``legends``.  For each declared body every required ink on its side is
    measured as the distance from the body centre to the projected ink, and
    the limiting (nearest) ink is reported once per body as the depth by
    which the body covers it, after the declared ``play_mm`` of hole play --
    the body may shift that far toward the ink, which lowers the margin by
    exactly ``play_mm``.  Severity is ``error`` under
    ``silk_under_body_is_error`` (the profile flag ``silk_under_body`` reads)
    and ``warning`` elsewhere.

    Rule IDs generated:
        - silk_body_visibility: the limiting ink is covered;
          ``actual_value`` is the covered depth in mm (positive).
        - silk_body_visibility_unverifiable: warning -- declared but not
          judged (non-circular shape, ref absent from the board, or no
          required ink on the body's side).  Never a pass.
        - silk_body_visibility_summary: info -- ``N declared / M evaluated /
          K required inks checked``, emitted whenever anything is declared.

    With no envelope declared the rule is a no-op: an empty result that does
    not count as having run, so ``kct check`` output is unchanged.

    Args:
        pcb: The PCB to check.
        design_rules: Design rules from the manufacturer profile (read for
            ``silk_under_body_is_error`` only; ``None`` grades as warning).
        envelopes: Loaded ``.body_envelopes.json`` declarations.

    Returns:
        DRCResults containing hidden-ink findings, unverifiable warnings and
        one summary info finding.  Empty, with ``rules_checked == 0``, when
        no envelope is declared.
    """
    if not envelopes or not envelopes.entries:
        return DRCResults()
    require_shapely("silk-body-visibility geometry")
    from shapely.geometry import Point
    from shapely.ops import nearest_points  # type: ignore[import-untyped]

    from .body_envelope import SUPPORTED_SHAPES, BodyEnvelope, _body_centre_on_board, _is_back_side

    severity = (
        "error" if bool(getattr(design_rules, "silk_under_body_is_error", False)) else "warning"
    )
    legends = frozenset(text for envelope in envelopes.entries for text in envelope.legends)
    by_side: dict[str, list[_RequiredInk]] = {"F": [], "B": []}
    for ink in _iter_required_silk(pcb, legends):
        by_side[ink.side].append(ink)

    results = DRCResults()
    footprints = {fp.reference: fp for fp in pcb.footprints}
    n_visible = n_hidden = n_unverifiable = 0
    checked: set[int] = set()

    def unverifiable(envelope: BodyEnvelope, message: str, *, fp: Footprint | None = None) -> None:
        results.add(
            DRCViolation(
                rule_id=SILK_BODY_VISIBILITY_UNVERIFIABLE_RULE_ID,
                severity="warning",
                message=f"{message}; silk visibility not evaluated; drawing: {envelope.drawing}",
                location=fp.position if fp is not None else None,
                layer=fp.layer if fp is not None else None,
                items=(envelope.ref,),
            )
        )

    for envelope in envelopes.entries:
        footprint = footprints.get(envelope.ref)
        if footprint is None:
            unverifiable(
                envelope,
                f"{envelope.ref}: body envelope declared but no footprint with that reference "
                f"is on the board",
            )
            n_unverifiable += 1
            continue
        if not envelope.supported:
            unverifiable(
                envelope,
                f"{envelope.ref} ({footprint.name}): body envelope shape {envelope.shape!r} is "
                f"not supported (only {', '.join(sorted(SUPPORTED_SHAPES))})",
                fp=footprint,
            )
            n_unverifiable += 1
            continue
        side = "B" if _is_back_side(footprint) else "F"
        ink_on_side = by_side[side]
        if not ink_on_side:
            unverifiable(
                envelope,
                f"{envelope.ref} ({footprint.name}): maximum body declared but there is no "
                f"required silk (reference text, polarity mark or declared legend) on its "
                f"{side}.Silkscreen side",
                fp=footprint,
            )
            n_unverifiable += 1
            continue

        body = Point(_body_centre_on_board(envelope, footprint))
        radius = envelope.diameter_mm / 2.0

        def measure(ink: _RequiredInk) -> tuple[float, _RequiredInk, float]:
            """``(margin, ink, distance)``; margin < 0 means the body covers the ink."""
            distance = body.distance(ink.geom)
            # Hole play: the body may shift ``play_mm`` toward the ink, which
            # brings it exactly that much closer (never nearer than onto it).
            margin = max(distance - envelope.play_mm, 0.0) - radius
            return (margin, ink, distance)

        measured = [measure(ink) for ink in ink_on_side]
        checked.update(id(ink) for _margin, ink, _distance in measured)
        margin, ink, distance = min(measured, key=lambda item: item[0])

        if margin < -DRC_TOLERANCE:
            witness = nearest_points(body, ink.geom)[1]
            covered = -margin
            play = f" plus {envelope.play_mm:.2f} mm of hole play" if envelope.play_mm else ""
            results.add(
                DRCViolation(
                    rule_id=SILK_BODY_VISIBILITY_RULE_ID,
                    severity=severity,
                    message=(
                        f"{ink.label} ({_INK_KINDS[ink.kind]}) is hidden under the declared "
                        f"maximum body of {envelope.ref} ({footprint.name}): the ink reaches "
                        f"{distance:.3f} mm from the body centre, inside the {radius:.2f} mm "
                        f"body radius{play} -- covered by {covered:.3f} mm; drawing: "
                        f"{envelope.drawing}"
                    ),
                    location=ink.location,
                    layer=ink.layer,
                    actual_value=round(covered, 4),
                    value_unit="mm",
                    closest_locations=((witness.x, witness.y),),
                    items=(ink.item, f"{envelope.ref} (body)"),
                )
            )
            n_hidden += 1
        else:
            n_visible += 1

    evaluated = n_visible + n_hidden
    if evaluated:
        results.rules_checked = 1
        results.rules_checked_by_rule[SILK_BODY_VISIBILITY_RULE_ID] = 1
    results.add(
        DRCViolation(
            rule_id=SILK_BODY_VISIBILITY_SUMMARY_RULE_ID,
            severity="info",
            message=(
                f"Silk body visibility: {len(envelopes)} declared / {evaluated} evaluated "
                f"({n_visible} visible, {n_hidden} hidden, {n_unverifiable} unverifiable); "
                f"{len(checked)} required inks checked"
            ),
        )
    )
    return results


def check_all_silkscreen(
    pcb: PCB,
    design_rules: DesignRules,
    *,
    suppress_library: bool = False,
    envelopes: BodyEnvelopes | None = None,
) -> DRCResults:
    """Run all silkscreen checks.

    Args:
        pcb: The PCB to check
        design_rules: Design rules from manufacturer profile
        suppress_library: If True, suppress warnings for footprints that
            originate from standard KiCad libraries (name contains ``:``)
        envelopes: Loaded ``.body_envelopes.json`` declarations.  When given,
            ``check_silk_body_visibility`` (Issue #11237) judges the required
            silk against each declared maximum body; with ``None`` it is a
            no-op and the result is unchanged.

    Returns:
        DRCResults containing all silkscreen violations
    """
    results = DRCResults()

    results.merge(check_silk_in_keepout(pcb, design_rules))
    results.merge(check_silk_under_body(pcb, design_rules))
    results.merge(check_silk_body_visibility(pcb, design_rules, envelopes=envelopes))
    results.merge(check_silkscreen_line_width(pcb, design_rules, suppress_library=suppress_library))
    results.merge(
        check_silkscreen_text_height(pcb, design_rules, suppress_library=suppress_library)
    )
    results.merge(
        check_silkscreen_text_thickness(pcb, design_rules, suppress_library=suppress_library)
    )
    results.merge(check_silkscreen_over_pads(pcb, design_rules))
    results.merge(check_silk_over_copper(pcb, design_rules))
    results.merge(check_silk_hole_overlap(pcb, design_rules))
    results.merge(check_silk_over_mask_opening(pcb, design_rules))
    from .factory_clearance import check_silk_pad_clearance

    results.merge(check_silk_pad_clearance(pcb, design_rules))
    results.merge(check_silk_overlap(pcb, design_rules))
    results.merge(check_silk_edge_clearance(pcb, design_rules))
    results.merge(check_silk_ref_obscured(pcb, design_rules))
    # Last: state what the geometry model could NOT check, so an omitted
    # primitive is reported rather than read as a clean board (#5811).
    results.merge(check_silk_coverage(pcb, design_rules))

    return results
