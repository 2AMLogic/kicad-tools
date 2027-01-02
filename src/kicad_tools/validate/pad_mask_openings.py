"""Standard pad mask openings of a board, each with the land it is judged against.

The source-side model the prospective ``mask_to_copper`` callers share (issue
#12253): ``fix-drc``'s mask-copper repair and the pour weld of
:mod:`kicad_tools.router.oracle_completion`.
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any, NamedTuple

from .mask_copper import LandPad, resolve_mask_land
from .mask_geometry import (
    ADVANCED_PAD_FEATURES,
    MaskOpening,
    board_mask_margin,
    pad_mask_margin,
    pad_mask_shapes,
    pad_mask_sides,
)

if TYPE_CHECKING:
    from kicad_tools.schema.pcb import PCB, Pad


class PadMaskOpening(NamedTuple):
    """One open mask aperture of ``pad``; ``layer`` is the copper layer under it."""

    terminal: str
    pad: Pad
    layer: str
    opening: MaskOpening


def _bare(value: str) -> str:
    return value.strip().strip('"')


def standard_pad_openings(
    pcb: PCB, terminals: frozenset[str] | None = None
) -> list[PadMaskOpening]:
    """Every standard pad opening of ``pcb``, in absolute file coordinates.

    ``terminals`` (``"REF.PAD"``) limits the result to those pads.  Every pad
    of their footprints is still read, to resolve a terminal's other pads.

    ``MaskOpening.copper`` is the land ``mask_to_copper`` judges the opening
    against: the pad's own, or the whole terminal when the footprint describes
    it as a copper-only land with this pad -- or an unnumbered aperture --
    inside it (issues #10323, #10758), read through the checker's own resolver
    (issue #10784).  A footprint with a pad this model cannot read keeps every
    pad's own copper.

    A pad whose negative margin closes its opening entirely has no opening:
    KiCad plots none, so there is nothing to keep copper clear of.
    """
    from shapely.affinity import translate  # type: ignore[import-untyped]

    board_margin, declared = board_mask_margin(pcb)
    if board_margin is None:
        return []
    version = pcb._file_version()
    lands: dict[tuple[str, str], list[LandPad]] = {}
    entries: dict[tuple[str, str], LandPad] = {}
    unreadable: set[str] = set()
    modelled: list[tuple[str, Pad, str, str, float, str, Any, Any]] = []
    for fp in pcb.footprints:
        names = [f"{fp.reference}.{pad.number}" for pad in fp.pads]
        if terminals is not None and terminals.isdisjoint(names):
            continue
        footprint = _bare(fp.uuid) if fp.uuid else fp.reference
        for index, (terminal, pad) in enumerate(zip(names, fp.pads, strict=True)):
            # Per-pad index, not the pad number: two-pad terminals share one
            # number, and a UUID-less pad must not collide with its sibling.
            identity = _bare(pad.uuid) if pad.uuid else f"{fp.reference}:pad:{index}"
            node = pad._sexp_node
            margin, source = pad_mask_margin(pad, fp, board_margin, declared, board_version=version)
            if (
                (
                    node is not None
                    and any(node.find_child(name) is not None for name in ADVANCED_PAD_FEATURES)
                )
                or margin is None
                or not math.isfinite(margin)
            ):
                unreadable.add(footprint)
                continue
            try:
                copper, aperture = pad_mask_shapes(pad, fp, margin)
            except ValueError:
                unreadable.add(footprint)
                continue
            copper = translate(copper, *pcb.board_origin)
            aperture = translate(aperture, *pcb.board_origin)
            sides = pad_mask_sides(pad)
            authored = tuple(pad.layers)
            for side in ("F", "B"):
                entry = LandPad(
                    identity,
                    f"pad:{pad.shape}",
                    footprint,
                    pad.number or None,
                    pad.net_name or "",
                    copper if f"{side}.Cu" in authored or "*.Cu" in authored else None,
                    aperture if side in sides else None,
                    authored,
                    any(name.endswith(".Cu") for name in authored),
                )
                lands.setdefault((footprint, side), []).append(entry)
                entries[identity, side] = entry
            if not aperture.is_empty and (terminals is None or terminal in terminals):
                modelled.append(
                    (terminal, pad, identity, footprint, margin, source, copper, aperture)
                )
    # Lands resolve only once every pad of every footprint has been read.
    openings: list[PadMaskOpening] = []
    for terminal, pad, identity, footprint, margin, source, copper, aperture in modelled:
        for side in pad_mask_sides(pad):
            land = copper
            if footprint not in unreadable:
                resolved, _ = resolve_mask_land(
                    entries[identity, side], aperture, lands[footprint, side]
                )
                if resolved is not None:
                    land = resolved
            opening = MaskOpening(
                identity, f"{side}.Mask", "pad", margin, source, margin < 0, aperture, land
            )
            openings.append(PadMaskOpening(terminal, pad, f"{side}.Cu", opening))
    return openings
