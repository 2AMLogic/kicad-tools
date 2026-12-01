"""Compare the occupied copper and stencil artwork of a numbered SMD land."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace

from shapely import box, set_precision, union_all  # type: ignore[import-untyped]
from shapely.affinity import rotate, scale  # type: ignore[import-untyped]
from shapely.geometry.base import BaseGeometry  # type: ignore[import-untyped]

from ..geometry.copper import (
    custom_pad_outline_detail,
    pad_board_center,
    pad_copper_outline,
    pad_outline_is_exact,
)
from ..schema.pcb import Footprint, Pad
from ..sexp import SExp
from ..spec.schema import SmdLandOutline, SmdStencilWindow


def declared_copper(outline: SmdLandOutline) -> BaseGeometry:
    return union_all([box(*rectangle.bounds) for rectangle in outline.rectangles])


def declared_window(window: SmdStencilWindow) -> BaseGeometry:
    pad = Pad(
        number="",
        type="smd",
        shape=window.shape,
        position=(window.x_mm, window.y_mm),
        size=(window.width_mm, window.height_mm),
        layers=[],
        roundrect_rratio=(window.corner_radius_mm or 0) / min(window.width_mm, window.height_mm),
    )
    return pad_copper_outline(pad, (0.0, 0.0), 0.0)


def _custom_artwork_pad(pad: Pad) -> Pad:
    """Use the shared custom outline reader for stencil-only pads and rectangular primitives."""
    node = pad._sexp_node
    if node is None:
        return pad
    primitives = node.find_child("primitives")
    rectangles = primitives.find_children("gr_rect") if primitives is not None else []
    paste_only = not any(layer.endswith(".Cu") for layer in pad.layers)
    if not rectangles and not paste_only:
        return pad
    node = deepcopy(node)
    if paste_only:
        # The shared reader takes a copper-bearing pad. Measure the identical
        # primitive artwork on a private copy of this explicit paste aperture.
        layers = node.find_child("layers")
        if layers is not None:
            layers.children = [SExp(value="F.Cu")]
    primitives = node.find_child("primitives")
    if primitives is not None:
        for i, child in enumerate(primitives.children):
            if child.name != "gr_rect":
                continue
            start, end = child.find_child("start"), child.find_child("end")
            if start is None or end is None:
                raise ValueError(f"pad {pad.number} has a rectangle without both endpoints")
            x0, y0, x1, y1 = (
                start.get_float(0),
                start.get_float(1),
                end.get_float(0),
                end.get_float(1),
            )
            if x0 is None or x1 is None or y0 is None or y1 is None or x0 == x1 or y0 == y1:
                raise ValueError(f"pad {pad.number} has a degenerate rectangle")
            corners = ((x0, y0), (x1, y0), (x1, y1), (x0, y1))
            points = SExp.list("pts", *(SExp.list("xy", x, y) for x, y in corners))
            primitives.children[i] = SExp.list(
                "gr_poly",
                points,
                *(part for part in child.children if part.name not in ("start", "end")),
            )
    return replace(pad, _sexp_node=node)


def local_artwork(pad: Pad, fp: Footprint) -> BaseGeometry:
    """Bring the exact occupied board shape into the front-side footprint frame."""
    origin = (0.0, 0.0)
    if min(pad.size) <= 0:
        raise ValueError(f"pad {pad.number} has non-positive dimensions")
    node = pad._sexp_node
    if node is not None and node.find_child("padstack") is not None:
        raise ValueError(f"pad {pad.number} uses layer-specific padstack artwork")
    if pad.shape == "custom":
        pad = _custom_artwork_pad(pad)
        geometry, detail = custom_pad_outline_detail(
            pad, pad_board_center(pad, origin, fp.rotation)
        )
        if geometry is None:
            raise ValueError(
                f"pad {pad.number} custom artwork is unassessed: {detail or 'no measurable primitives'}"
            )
    elif pad_outline_is_exact(pad):
        geometry = pad_copper_outline(pad, origin, fp.rotation)
    else:
        raise ValueError(f"pad {pad.number} uses unsupported shape {pad.shape!r}")
    local = rotate(geometry, fp.rotation, origin=origin)
    if fp.layer == "B.Cu":
        local = scale(local, xfact=1, yfact=-1, origin=origin)
    # Drop floating-point seams between adjoining rectangles at arbitrary rotations.
    return set_precision(local, 1e-9)


def copper_artwork(pads: list[Pad], fp: Footprint) -> BaseGeometry:
    return union_all([local_artwork(pad, fp) for pad in pads])


def paste_artwork(pad: Pad, fp: Footprint, margin: float, ratio: float) -> BaseGeometry:
    # An explicit paste-only flash has its final stencil dimensions. KiCad
    # applies paste clearances only to an opening generated from copper.
    if not any(layer.endswith(".Cu") for layer in pad.layers) or (margin == 0 and ratio == 0):
        return local_artwork(pad, fp)
    chamfered = pad._sexp_node is not None and pad._sexp_node.find_child("chamfer") is not None
    if not pad_outline_is_exact(pad) or chamfered:
        raise ValueError(
            f"nonzero paste clearance on {pad.shape} pad {pad.number} is unassessed for a window set"
        )
    width, height = (d + 2 * (margin + ratio * d) for d in pad.size)
    if min(width, height) <= 0:
        return union_all([])
    if pad.shape in ("circle", "oval", "obround"):
        return local_artwork(replace(pad, size=(width, height)), fp)
    # The native rectangular-pad aperture macro rounds an expanded rectangle
    # by its local X margin. Swapping the two size operands can change the radius.
    radius = max(0.0, margin + ratio * pad.size[0])
    if pad.shape == "roundrect":
        if ratio == 0 or pad.size[0] == pad.size[1]:
            radius = max(0.0, min(pad.size) * pad.roundrect_rratio + margin + ratio * pad.size[0])
        else:
            # With unequal growth on the two axes the aperture macro keeps the corner ratio.
            radius = min(width, height) * pad.roundrect_rratio
    if radius > min(width, height) / 2:
        raise ValueError(
            f"paste clearance exceeds the half-width of the window on pad {pad.number}"
        )
    plotted = replace(
        pad,
        size=(width, height),
        shape="roundrect" if radius else "rect",
        roundrect_rratio=radius / min(width, height),
    )
    return local_artwork(plotted, fp)


def _polygons(artwork: BaseGeometry) -> list:
    if artwork.is_empty:
        return []
    return [artwork] if artwork.geom_type == "Polygon" else list(artwork.geoms)


def _matches(expected: BaseGeometry, measured: BaseGeometry, tolerance: float) -> bool:
    if expected.is_empty or measured.is_empty:
        return bool(expected.is_empty and measured.is_empty)
    if len(_polygons(expected)) != len(_polygons(measured)):
        return False
    if sum(len(p.interiors) for p in _polygons(expected)) != sum(
        len(p.interiors) for p in _polygons(measured)
    ):
        return False
    # The existing nominal tolerance applies to both dimensions and position.
    for axis in (0, 1):
        lo, hi = expected.bounds[axis], expected.bounds[axis + 2]
        actual_lo, actual_hi = measured.bounds[axis], measured.bounds[axis + 2]
        if round(abs((hi - lo) - (actual_hi - actual_lo)), 9) > tolerance:
            return False
    return bool(
        expected.buffer(tolerance, join_style="mitre").covers(measured)
        and measured.buffer(tolerance, join_style="mitre").covers(expected)
    )


def _windows_match(expected: list[BaseGeometry], pieces: list, tolerance: float) -> bool:
    """Match distinct plotted regions one to one, including near-coincident small windows."""
    if len(expected) != len(pieces):
        return False
    candidates = [
        [i for i, piece in enumerate(pieces) if _matches(window, piece, tolerance)]
        for window in expected
    ]
    owners: dict[int, int] = {}

    def assign(window: int, visited: set[int]) -> bool:
        for piece in candidates[window]:
            if piece in visited:
                continue
            visited.add(piece)
            if piece not in owners or assign(owners[piece], visited):
                owners[piece] = window
                return True
        return False

    return all(assign(index, set()) for index in range(len(expected)))


def artwork_comparison(
    number: str,
    expected_parts: list[BaseGeometry],
    measured: BaseGeometry,
    *,
    stencil: bool,
    tolerance: float,
) -> tuple[dict, list[str]]:
    """Compare whole occupied regions, including the copper or paste missing inside them."""
    expected = union_all(expected_parts)
    expected_pieces = _polygons(expected)
    pieces = _polygons(measured)
    prefix = f"stencil pad {number}" if stencil else f"pad {number}"
    mismatches = []
    record = {
        "pad": number,
        "area_mm2": round(measured.area, 9),
        "expected_area_mm2": round(expected.area, 9),
        "missing_area_mm2": round(expected.difference(measured).area, 9),
        "extra_area_mm2": round(measured.difference(expected).area, 9),
        "holes": sum(len(piece.interiors) for piece in pieces),
        "bounds_mm": [] if measured.is_empty else [round(v, 6) for v in measured.bounds],
    }
    if stencil:
        record["window_count"] = len(pieces)
        record["expected_window_count"] = len(expected_pieces)
        record["windows"] = [
            {"bounds_mm": [round(v, 6) for v in piece.bounds], "area_mm2": round(piece.area, 9)}
            for piece in sorted(pieces, key=lambda item: item.bounds)
        ]
        if len(pieces) != len(expected_pieces):
            mismatches.append(f"{prefix} window count")
    if not _matches(expected, measured, tolerance) or (
        stencil and not _windows_match(expected_pieces, pieces, tolerance)
    ):
        mismatches.append(f"{prefix} {'window geometry and gaps' if stencil else 'copper outline'}")
    record["status"] = "fail" if mismatches else "pass"
    record["mismatched_fields"] = mismatches
    return record, mismatches
