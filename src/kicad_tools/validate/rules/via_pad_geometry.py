"""Shared geometry helpers for via-in-pad detection.

Single source of truth for the "is this via drilled inside an SMD pad?"
geometry, reused by:

* the via-in-pad DRC rule (:mod:`kicad_tools.validate.rules.via_in_pad`), and
* the ``fix-vias --relocate-in-pad`` command
  (:mod:`kicad_tools.cli.relocate_in_pad_vias`).

Keeping the pad-bbox / overlap math in one module prevents the two
consumers from drifting (the previous copy lived privately in
``via_in_pad.py``; the DRC rule now imports these functions so both paths
share exactly one implementation).

A drilled via needs the via-in-pad process whenever its hole overlaps SMT
copper, including holes whose centers lie outside the land. Tangency within
DRC tolerance is excluded. Consumers with pad/footprint context use the same
true copper outline as the clearance checker; the two-argument compatibility
helper tests an axis-aligned rectangle.

"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING

from kicad_tools._shapely import require_shapely

from .base import DRC_TOLERANCE

if TYPE_CHECKING:
    from kicad_tools.schema.pcb import Footprint, Pad, Via


def pad_absolute_bbox(
    pad: Pad,
    footprint: Footprint,
    *,
    include_custom_copper: bool = False,
) -> tuple[float, float, float, float]:
    """Return (min_x, min_y, max_x, max_y) in board coordinates, in mm.

    By default the box is centered on the pad anchor, which callers use to
    locate holes. Via checks and repairs opt into the full custom SMD copper
    bounds for candidate selection. An unsupported outline retains the
    nominal box.
    """
    from .clearance import CopperElement, _transform_pad_dimensions, _transform_pad_position

    x, y = _transform_pad_position(pad, footprint)
    if include_custom_copper and getattr(pad, "shape", None) == "custom" and is_smd_pad(pad):
        from kicad_tools.geometry.copper import custom_pad_board_outline

        if custom_pad_board_outline(pad, (x, y)) is not None:
            return CopperElement.from_pad(pad, footprint).bounds()

    width, height = _transform_pad_dimensions(pad, footprint)
    return (x - width / 2, y - height / 2, x + width / 2, y + height / 2)


def is_smd_pad(pad: Pad) -> bool:
    """Return True if ``pad`` is a surface-mount pad (no plated hole)."""
    # KiCad pad types: "smd", "thru_hole", "np_thru_hole", "connect"
    return pad.type == "smd"


def via_inside_pad(
    via: Via,
    pad_bbox: tuple[float, float, float, float],
    pad: Pad | None = None,
    footprint: Footprint | None = None,
) -> bool:
    """Return whether a drilled hole overlaps pad copper beyond DRC tolerance.

    The historical name is retained for callers. Full containment is not
    required: partial overlap also permits solder to wick into the drill.
    With pad context, rounded corners and absolute pad angles are honored.
    """
    cx, cy = via.position
    radius = via.drill / 2.0
    if radius <= DRC_TOLERANCE:
        return False
    min_x, min_y, max_x, max_y = pad_bbox
    distance = math.hypot(max(min_x - cx, 0.0, cx - max_x), max(min_y - cy, 0.0, cy - max_y))
    if distance >= radius - DRC_TOLERANCE:
        return False
    if pad is not None and footprint is not None and hasattr(pad, "shape"):
        require_shapely("via-in-pad copper overlap geometry")
        from shapely.geometry import Point  # type: ignore[import-untyped]

        from .clearance import _pad_polygon

        copper = _pad_polygon(pad, footprint)
        return copper is not None and copper.distance(Point(cx, cy)) < radius - DRC_TOLERANCE
    return True


def pad_mask_margin(
    pad: Pad,
    pad_to_mask_clearance: float = 0.0,
    footprint: Footprint | None = None,
    *,
    board_version: int = 0,
) -> float:
    """Return the signed solder-mask expansion of ``pad``'s aperture beyond its copper.

    The pad's own ``(solder_mask_margin X)`` wins, then its footprint's, then
    the board's ``setup.pad_to_mask_clearance`` -- the lookup every other mask
    consumer uses (:func:`kicad_tools.validate.mask_geometry.pad_mask_margin`,
    issue #12170).  ``board_version`` is the file's ``(version N)``: before
    20240202 a local zero inherits its parent's margin, and the default ``0``
    reads every zero as explicit.  Without a ``footprint`` only the pad and
    the board are consulted.  A local margin that cannot be read as a finite
    number falls back to the board's, and such a board margin to the native
    default of zero.
    """
    from kicad_tools.validate.mask_geometry import pad_mask_margin as effective_mask_margin

    board_margin = float(pad_to_mask_clearance or 0.0)
    if not math.isfinite(board_margin):
        board_margin = 0.0
    if not hasattr(pad, "solder_mask_margin"):
        return board_margin
    margin, _ = effective_mask_margin(
        pad, footprint, board_margin, board_declared=True, board_version=board_version
    )
    if margin is None or not math.isfinite(margin):
        return board_margin
    return float(margin)


def drill_to_mask_aperture_gap(
    via: Via,
    pad: Pad,
    footprint: Footprint,
    *,
    pad_to_mask_clearance: float = 0.0,
    board_version: int = 0,
    margin: float | None = None,
) -> float | None:
    """Return the gap from a via's drill edge to ``pad``'s mask aperture, in mm.

    The aperture is the true pad copper outline (rounded corners and absolute
    angles honoured, via :func:`clearance._pad_polygon`) grown by
    :func:`pad_mask_margin`.  A negative result means the drill reaches into
    the aperture.  ``None`` for a degenerate pad or a via without a drill.

    A caller that already resolved the pad's expansion with
    :func:`pad_mask_margin` passes it as ``margin``; the board margin and
    version are then not consulted again.
    """
    if margin is None:
        margin = pad_mask_margin(pad, pad_to_mask_clearance, footprint, board_version=board_version)
    return _via_to_aperture_gap(via.position, via.drill / 2.0, pad, footprint, margin)


def via_ring_to_mask_aperture_gap(
    via: Via,
    pad: Pad,
    footprint: Footprint,
    *,
    pad_to_mask_clearance: float = 0.0,
    board_version: int = 0,
) -> float | None:
    """Return the gap from a via's copper ring edge to ``pad``'s mask aperture.

    The mask-to-copper view of the same via-vs-own-pad geometry
    :func:`drill_to_mask_aperture_gap` measures for ``via_at_pad_edge``: the
    interim JLCPCB policy (issue #8842) holds a via's *copper* at least the
    ``mask_to_copper`` error clearance from a same-net pad's opening, and the
    drill-gap dam alone does not express that (a via can be dam-legal while
    its ring reaches into the danger band beside the aperture -- the board-06
    escape-via population, issue #9891). Only an opening on an outer copper
    layer reached by the via can expose its ring. The expansion follows the
    pad, footprint and board settings in that order.
    """
    from kicad_tools.validate.mask_geometry import pad_mask_margin as effective_mask_margin
    from kicad_tools.validate.mask_geometry import pad_mask_sides

    if not any(f"{side}.Cu" in via.layers for side in pad_mask_sides(pad)):
        return None
    margin, _ = effective_mask_margin(
        pad, footprint, pad_to_mask_clearance, board_declared=True, board_version=board_version
    )
    if margin is None:
        return None
    return _via_to_aperture_gap(via.position, via.size / 2.0, pad, footprint, margin)


def _via_to_aperture_gap(
    position: tuple[float, float], radius: float, pad: Pad, footprint: Footprint, margin: float
) -> float | None:
    if radius <= DRC_TOLERANCE or not hasattr(pad, "shape"):
        return None
    require_shapely("via-at-pad-edge mask-dam geometry")
    from shapely.geometry import Point

    from .clearance import _pad_polygon

    copper = _pad_polygon(pad, footprint)
    if copper is None:
        return None
    aperture = copper.buffer(margin) if margin != 0 else copper
    if aperture.is_empty:
        return None
    return float(aperture.distance(Point(position))) - radius
