"""Near-threshold copper for the C++ commit gate (group 13, Issue #11949).

The seeded corpus draws each gap from ``required +/- 0.05 mm``, so whether a
small arithmetic error in one particular distance check shows up on the three
merge-gate seeds is luck: a 0.005 mm lenient error in the segment-segment
clearance passed the gate.  This board removes the luck.  Every geometry is
placed twice, :data:`OFFSET_MM` below and above the project clearance, so an
error larger than the offset in either direction flips a verdict.

Like :mod:`tests.conformance.generator`, this module is truth-side: it builds
copper analytically and imports none of the code under measurement.
"""

from __future__ import annotations

from tests.conformance.generator import (
    DEFAULT_RULES,
    CopperCase,
    PadSpec,
    PairIntent,
    PairKind,
    SegmentSpec,
    ViaSpec,
    pad_shape,
)

__all__ = ["GEOMETRIES", "OFFSET_MM", "SIDES", "build_boundary_case", "pair_key"]

OFFSET_MM = 0.005
"""Distance of each placed gap from the requirement.

Half the 0.01 mm error Issue #11949 requires the gate to catch, five times the
generator's 1 um boundary band, and ten times KiCad's 0.5 um DRC epsilon.
"""

SIDES: dict[str, float] = {"below": -OFFSET_MM, "above": OFFSET_MM}
"""Side of the requirement -> signed offset.  ``below`` violates it."""

GEOMETRIES: tuple[str, ...] = (
    "seg-seg",
    "seg-via",
    "via-via",
    "pad-seg-rect",
    "pad-seg-circle",
    "pad-via-rect",
    "pad-via-circle",
)

_HALF_LEN_MM = 3.0
_VIA_DIAMETER_MM = 0.8
_VIA_DRILL_MM = 0.3
_PITCH_MM = 10.0
_MARGIN_MM = 5.0
_COLS = 2  # one column per side of the requirement
_RECT_ROTATION_DEG = 30.0  # off-axis, so the pad-frame transform is exercised


def pair_key(geometry: str, side: str) -> tuple[str, str]:
    """The two net names of one placed pair."""
    stem = f"{geometry}-{side}".upper().replace("-", "_")
    return (f"{stem}_A", f"{stem}_B")


def build_boundary_case() -> CopperCase:
    """One board holding every geometry at both sides of the requirement."""
    rules = DEFAULT_RULES
    required = rules.project_clearance
    width = rules.min_trace_width
    segments: list[SegmentSpec] = []
    vias: list[ViaSpec] = []
    pads: list[PadSpec] = []
    pairs: list[PairIntent] = []

    def segment(net: str, start: tuple[float, float], end: tuple[float, float]) -> None:
        segments.append(
            SegmentSpec(
                net=net,
                start=(round(start[0], 6), round(start[1], 6)),
                end=(round(end[0], 6), round(end[1], 6)),
                width=width,
                layer="F.Cu",
            )
        )

    def via(net: str, x: float, y: float) -> None:
        vias.append(
            ViaSpec(
                net=net,
                x=round(x, 6),
                y=round(y, 6),
                diameter=_VIA_DIAMETER_MM,
                drill=_VIA_DRILL_MM,
            )
        )

    for row, geometry in enumerate(GEOMETRIES):
        for column, (side, offset) in enumerate(SIDES.items()):
            cx = _MARGIN_MM + _PITCH_MM * (column + 0.5)
            cy = _MARGIN_MM + _PITCH_MM * (row + 0.5)
            gap = round(required + offset, 6)
            net_a, net_b = pair_key(geometry, side)

            if geometry == "seg-seg":
                kind = PairKind.SEG_SEG
                for net, y in ((net_a, cy), (net_b, cy + width + gap)):
                    segment(net, (cx - _HALF_LEN_MM, y), (cx + _HALF_LEN_MM, y))
            elif geometry == "seg-via":
                kind = PairKind.SEG_VIA
                segment(net_a, (cx - _HALF_LEN_MM, cy), (cx + _HALF_LEN_MM, cy))
                via(net_b, cx, cy + width / 2.0 + gap + _VIA_DIAMETER_MM / 2.0)
            elif geometry == "via-via":
                kind = PairKind.VIA_VIA
                via(net_a, cx, cy)
                via(net_b, cx + _VIA_DIAMETER_MM + gap, cy)
            else:
                _, candidate, shape_name = geometry.split("-")
                shape = pad_shape("Pad_Rect" if shape_name == "rect" else "Pad_Circle")
                pad = PadSpec(
                    net=net_a,
                    reference=f"P{len(pads) + 1}",
                    footprint=shape.name,
                    x=round(cx, 6),
                    y=round(cy, 6),
                    rotation=_RECT_ROTATION_DEG if shape_name == "rect" else 0.0,
                )
                pads.append(pad)
                # The partner sits along the pad's local +X axis, where both
                # shapes reach exactly w/2, so the copper gap is exact.
                ux, uy = pad.local_x_axis()
                if candidate == "via":
                    kind = PairKind.PAD_VIA
                    d = shape.half_extent_x + gap + _VIA_DIAMETER_MM / 2.0
                    via(net_b, pad.x + ux * d, pad.y + uy * d)
                else:
                    kind = PairKind.PAD_SEG
                    d = shape.half_extent_x + gap + width / 2.0
                    mx, my = pad.x + ux * d, pad.y + uy * d
                    px, py = -uy * _HALF_LEN_MM, ux * _HALF_LEN_MM
                    segment(net_b, (mx - px, my - py), (mx + px, my + py))

            pairs.append(
                PairIntent(
                    kind=kind,
                    net_a=net_a,
                    net_b=net_b,
                    target_gap_mm=gap,
                    required_mm=required,
                    expect_violation=gap < required,
                )
            )

    return CopperCase(
        seed=11949,
        name="commit-gate-boundary",
        width=2 * _MARGIN_MM + _PITCH_MM * _COLS,
        height=2 * _MARGIN_MM + _PITCH_MM * len(GEOMETRIES),
        layers=2,
        rules=rules,
        segments=tuple(segments),
        vias=tuple(vias),
        pads=tuple(pads),
        pairs=tuple(pairs),
        notes="near-threshold pairs for the C++ commit gate (Issue #11949)",
    )
