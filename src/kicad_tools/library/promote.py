"""Promote repeated, intentionally edited footprint instances into a project-local library.

Issue #10903.  When a finisher edits every instance of a footprint on a board --
a silkscreen hatch clipped to a round hole, a new stroke width -- KiCad reports
one ``lib_footprint_mismatch`` per instance, because each board copy no longer
equals its library copy.  The manual repair (export one instance as a
project-local footprint, then rebind every schematic and PCB reference) is one
reviewable, fail-closed command here:

* :func:`build_report` groups a board's footprints by *normalized geometry*:
  every instance is pulled back into library orientation (back-side instances
  de-flipped, every instance un-rotated), placement / identity / net / field
  data is dropped, and the remainder is hashed.
* :func:`apply_promotion` writes one ``.kicad_mod`` for the chosen group,
  registers its ``.pretty`` library in the project ``fp-lib-table`` and rebinds
  the PCB and schematic references together -- but only after a before/after
  manufacturing-layer comparison shows the library footprint, placed at each
  instance's pose, reproduces that instance exactly.

The pose algebra is the one :mod:`kicad_tools.schema.pcb` pins black-box
against pcbnew: ``board = anchor + R(rotation) . M(is_back) . local`` with
``M`` mirroring ``y`` for a back-side footprint, and pad / text angles stored
board-absolute (pads ``theta + l`` front and ``theta - l`` back; texts
``theta + l`` front and ``180 + theta - l`` back).
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import re
import shutil
import tempfile
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from kicad_tools.core.kicad_lock import check_kicad_lock
from kicad_tools.core.layers import is_declared_copper_layer
from kicad_tools.core.package_publication import PublicationRegion, publish_regions, sha256_file
from kicad_tools.core.schematic_uuids import stable_uuid
from kicad_tools.core.version import KICAD_BOARD_FORMAT_VERSION
from kicad_tools.footprints.fp_lib_table import parse_fp_lib_table
from kicad_tools.footprints.library_path import detect_kicad_library_path, parse_library_id
from kicad_tools.library.lib_table import register_footprint_library
from kicad_tools.schema.pcb import (
    PCB,
    Footprint,
    flip_footprint_children_to_back,
    footprint_node_frame,
    keep_footprint_texts_upright,
    transform_footprint_text_nodes,
    transform_footprint_zone_nodes,
)
from kicad_tools.sexp import SExp, parse_string, read_text_exact, write_text_exact

GROUP_ID_LENGTH = 12

#: Hidden footprint field recording the library id a promoted footprint came from.
SOURCE_PROPERTY = "kicad_tools:Source"

# Placement and component-instance data at the footprint level: dropped from the
# normalized form and never written to the library footprint.
_PLACEMENT_TOKENS = frozenset(
    {
        "at",
        "layer",
        "uuid",
        "tstamp",
        "path",
        "sheetname",
        "sheetfile",
        "locked",
        "property",
        "version",
        "generator",
        "generator_version",
    }
)
# Text KiCad treats as a component field rather than footprint geometry.
_INSTANCE_TEXT_TYPES = frozenset({"reference", "value"})
# Carried into the written footprint but not hashed: descriptive text and
# structure that carries identity only.
_METADATA_TOKENS = frozenset({"descr", "tags", "group", "embedded_fonts"})
# Tokens of the written footprint header that are rebuilt rather than copied.
_HEADER_TOKENS = frozenset({"descr", "tags", "uuid"})
# Identity tokens: ignored when hashing, re-minted for the written footprint.
_IDENTITY_TOKENS = frozenset({"uuid", "tstamp"})
# ``(attr ...)`` tokens KiCad syncs from the schematic symbol (instance data).
_INSTANCE_ATTR_TOKENS = frozenset({"dnp", "exclude_from_bom", "exclude_from_pos_files", "locked"})
# Pad data KiCad assigns per placement (net, schematic pin), not per footprint.
_PAD_INSTANCE_TOKENS = frozenset({"net", "net_name", "pinfunction", "pintype", "locked"})
# Zone data that belongs to the placement or is derived when KiCad fills.
_ZONE_INSTANCE_TOKENS = frozenset({"net", "net_name", "filled_polygon", "priority"})
_GRAPHIC_TAGS = frozenset(
    {"fp_line", "fp_arc", "fp_circle", "fp_rect", "fp_poly", "fp_text", "fp_text_box"}
)
_TEXT_TAGS = frozenset({"fp_text", "fp_text_box"})
# Atom lists whose order carries no meaning.
_SORTED_ATOM_LISTS = frozenset({"layers"})
# pcbnew keeps every coordinate in integer nanometres, so a footprint it has
# rotated, flipped or merely re-saved carries +-1 nm noise on its pads and
# graphics relative to the library file (and to a sibling instance at another
# pose). Position tokens are folded to this quantum (mm) before hashing, and a
# value within the noise tolerance of the grid is snapped to it in the
# normalized form, so the same land pattern is one group whichever pose each
# instance sits at -- while an authored sub-micron coordinate is kept exactly.
_POINT_TAGS = frozenset({"at", "start", "end", "mid", "center", "xy", "offset"})
_COORD_QUANTUM = 1e-3
_NOISE_TOLERANCE = 2e-6
# Thermal settings pcbnew writes at pad level but moves into the padstack layer
# definition whose shape travelled with them when the pad is flipped.
_PADSTACK_HOIST_TAGS = ("thermal_bridge_angle", "thermal_bridge_width", "thermal_gap")
# Tokens pcbnew adds with their default value when it loads an older file.
_DEFAULT_NO_TOKENS = frozenset({"remove_unused_layers", "keep_end_layers", "knockout"})
_ARC_TAGS = frozenset({"fp_arc", "gr_arc"})
# Report bucket for 3D models, which sit on no manufacturing layer.
MODEL_BUCKET = "(3D models)"

_NICKNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.+-]*$")
_FOOTPRINT_NAME_RE = re.compile(r"^[A-Za-z0-9(][^\s/:\"<>\\|?*]*$")
_BAD_NAME_CHARS = re.compile(r'[\s/:"<>\\|?*]')

__all__ = [
    "ApplyResult",
    "Difference",
    "Group",
    "Instance",
    "LayerComparison",
    "NormalizedFootprint",
    "PromoteReport",
    "SOURCE_PROPERTY",
    "apply_promotion",
    "build_library_footprint",
    "build_report",
    "compare_placed",
    "describe_difference",
    "find_project_root",
    "format_difference",
    "normalize_footprint",
    "placement_noise",
    "place_footprint",
    "report_to_dict",
    "result_to_dict",
]


# ---------------------------------------------------------------------------
# Numbers and angles
# ---------------------------------------------------------------------------


def _number(node: SExp) -> float | None:
    """The numeric value of a number atom, else ``None``."""
    if node.is_atom and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        return float(node.value)
    return None


def _is_number(node: SExp) -> bool:
    return _number(node) is not None


def _num(value: float) -> str:
    """A number the way KiCad writes it: up to 6 decimals, no trailing zeros."""
    text = f"{round(float(value), 6):.6f}".rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def _num_atom(value: float) -> SExp:
    text = _num(value)
    return SExp(value=float(text), _original_str=text)


def _fold(angle: float) -> float:
    """Fold an angle into ``[0, 360)`` with KiCad's 6-decimal precision."""
    value = round(float(angle) % 360.0, 6)
    return 0.0 if value >= 360.0 or value == 0.0 else value


def _set_at_angle(at: SExp, angle: float, *, always: bool) -> None:
    """Write the angle of an ``(at x y [angle] ...)`` node in KiCad's own form.

    Pads omit a zero angle and texts always carry one; a legacy ``unlocked``
    atom behind the angle slot is kept behind it.
    """
    angle = _fold(angle)
    index = 2
    while index < len(at.children) and not _is_number(at.children[index]):
        index += 1
    if index < len(at.children):
        if angle == 0.0 and not always and index == 2 and len(at.children) == 3:
            del at.children[2]
        else:
            at.children[index] = _num_atom(angle)
    elif angle != 0.0 or always:
        at.children.insert(2, _num_atom(angle))


# ---------------------------------------------------------------------------
# Canonical form
# ---------------------------------------------------------------------------


def _quantize(value: float) -> float:
    return round(float(value) / _COORD_QUANTUM) * _COORD_QUANTUM


def _canonical(node: SExp, *, skip: frozenset[str] = frozenset()) -> str:
    """Deterministic text for *node*: numbers folded, child lists sorted.

    Identity tokens are ignored everywhere; *skip* applies to the node's own
    children only.  Two footprints with the same canonical text are the same
    land pattern regardless of how each writer ordered or spelled its tokens.
    Position coordinates are folded to 1 um, the noise floor of pcbnew's own
    placement arithmetic.
    """
    if node.is_atom:
        value = _number(node)
        return _num(value) if value is not None else json.dumps(str(node.value))
    point = node.name in _POINT_TAGS

    def atom_text(child: SExp) -> str:
        value = _number(child)
        if value is None:
            return _canonical(child)
        return _num(_quantize(value)) if point else _num(value)

    atoms = [atom_text(c) for c in node.children if c.is_atom]
    if node.name in _SORTED_ATOM_LISTS:
        atoms.sort()
    lists = sorted(
        _canonical(c)
        for c in node.children
        if not c.is_atom and c.name not in _IDENTITY_TOKENS and c.name not in skip
    )
    return "(" + " ".join([node.name or "", *atoms, *lists]) + ")"


def _natural_key(text: str) -> list[object]:
    return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", text)]


# ---------------------------------------------------------------------------
# Normalization to library orientation
# ---------------------------------------------------------------------------


@dataclass
class NormalizedFootprint:
    """A footprint in library orientation with every instance-level field removed.

    ``noise`` counts the position coordinates that carried pcbnew's nanometre
    noise before it was snapped off the grid (see :func:`placement_noise`).
    """

    node: SExp
    key: str
    digest: str
    noise: int = 0


def _text_box_angle(box: SExp) -> float:
    """The footprint-local angle of an ``(fp_text_box ...)`` in ``[0, 360)``."""
    angle = box.find_child("angle")
    return _fold(angle.get_float(0) or 0.0) if angle is not None else 0.0


def _set_text_box_angle(box: SExp, angle: float) -> None:
    """Write or omit the footprint-local ``(angle ...)`` of an ``fp_text_box``."""
    folded = _fold(angle)
    existing = box.find_child("angle")
    if folded == 0.0:
        if existing is not None:
            box.remove(existing)
        return
    if existing is not None:
        existing.children = [_num_atom(folded)]
        return
    node = SExp.list("angle", _num_atom(folded))
    layer = box.find_child("layer")
    if layer is not None:
        box.children.insert(box.children.index(layer), node)
    else:
        box.append(node)


def _flip_text_box(box: SExp) -> None:
    """De-flip (or flip) one ``(fp_text_box ...)``'s local angle across the x axis.

    :func:`flip_footprint_children_to_back` already negated the box's local ``y``
    coordinates; unlike ``fp_text``, a text box's ``(angle ...)`` is stored
    footprint-local rather than board-absolute, and a side flip maps ``a`` to
    ``(180 - a) mod 360`` (its own inverse).
    """
    _set_text_box_angle(box, 180.0 - _text_box_angle(box))


def _localize_angles(node: SExp, rotation: float, is_back: bool) -> None:
    """Turn board-absolute pad and text angles back into library-local ones."""
    for pad in node.find_children("pad"):
        at = pad.find_child("at")
        if at is not None:
            stored = at.get_float(2) or 0.0
            _set_at_angle(at, stored + rotation if is_back else stored - rotation, always=False)
    for text in node.find_children("fp_text"):
        at = text.find_child("at")
        if at is not None:
            stored = at.get_float(2) or 0.0
            _set_at_angle(at, stored if is_back else stored - rotation, always=True)


def _has_mirror(text: SExp) -> bool:
    effects = text.find_child("effects")
    justify = effects.find_child("justify") if effects is not None else None
    return justify is not None and any(c.is_atom and c.value == "mirror" for c in justify.children)


def _set_mirror(text: SExp, mirrored: bool) -> None:
    effects = text.find_child("effects")
    if effects is None:
        effects = SExp.list("effects")
        text.append(effects)
    justify = effects.find_child("justify")
    if justify is None:
        justify = SExp.list("justify")
        effects.append(justify)
    justify.children = [c for c in justify.children if not (c.is_atom and c.value == "mirror")]
    if mirrored:
        justify.add(SExp.atom("mirror"))
    if not justify.children:
        effects.remove(justify)


def _toggles_text_mirror(layer: str) -> bool:
    """Whether pcbnew's footprint flip toggles ``(justify mirror)`` on *layer*."""
    return layer.startswith(("F.", "B.")) or re.fullmatch(r"In\d+\.Cu", layer) is not None


def _flip_side(node: SExp, rotation: float, copper_layers: int) -> None:
    """Flip a footprint's children between the two board sides.

    :func:`flip_footprint_children_to_back` does the geometry (the pinned
    pcbnew behaviour, and its own inverse); this restores pcbnew's rules for
    text and text boxes on top of it: ``mirror`` toggles on ``F.*``, ``B.*``
    and ``In*.Cu`` layers while leaving side-neutral layers (``Cmts.User`` ...)
    unchanged, and each ``fp_text_box`` flips its footprint-local ``angle``.
    """
    texts = [
        *node.find_children("property"),
        *node.find_children("fp_text"),
        *node.find_children("fp_text_box"),
    ]
    before = {id(t): _has_mirror(t) for t in texts}
    flip_footprint_children_to_back(node, rotation, copper_layers)
    for text in texts:
        toggles = _toggles_text_mirror(_item_layer(text))
        _set_mirror(text, (not before[id(text)]) if toggles else before[id(text)])
    for box in node.find_children("fp_text_box"):
        _flip_text_box(box)


def _remove_children(node: SExp, tags: frozenset[str]) -> None:
    for child in list(node.children):
        if child.name in tags:
            node.remove(child)


def _denoise(value: float) -> float:
    """A coordinate within placement noise of the quantum grid, moved onto it.

    Library coordinates finer than the grid (``-0.633605``) are authored
    values and stay; only a value that pcbnew's nanometre arithmetic left a
    nanometre or two off a grid point is pulled back onto it.
    """
    snapped = _quantize(value)
    return snapped if abs(value - snapped) <= _NOISE_TOLERANCE else value


def _snap_coordinates(node: SExp) -> None:
    """Pull placement noise off every position token's coordinates."""
    for child in node.iter_all():
        if child.name in _POINT_TAGS:
            child.children = [
                _num_atom(_denoise(value)) if (value := _number(c)) is not None else c
                for c in child.children
            ]


def _point_key(point: SExp) -> tuple[float, float]:
    return (point.get_float(0) or 0.0, point.get_float(1) or 0.0)


def _quantized_point_key(point: SExp) -> tuple[float, float]:
    x, y = _point_key(point)
    return (_quantize(x), _quantize(y))


def _text_box_corners(
    x0: float, y0: float, x1: float, y1: float, angle: float
) -> list[tuple[float, float]]:
    """The four corners of a ``(start x0 y0) (end x1 y1)`` text box in perimeter order."""
    if angle % 90.0 == 0.0:
        return [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
    rad = math.radians(angle)
    ux, uy = math.cos(rad), -math.sin(rad)
    vx, vy = math.sin(rad), math.cos(rad)
    dx, dy = x1 - x0, y1 - y0
    du = dx * ux + dy * uy
    dv = dx * vx + dy * vy
    return [
        (x0, y0),
        (x0 + du * ux, y0 + du * uy),
        (x1, y1),
        (x0 + dv * vx, y0 + dv * vy),
    ]


def _canonicalize_geometry(node: SExp) -> None:
    """Give arcs, polygons and text boxes their one canonical spelling.

    An arc through ``start``, ``mid``, ``end`` is the same arc with its
    endpoints swapped (pcbnew reverses them when it upgrades an older file),
    a polygon is the same outline whichever vertex it starts from, and a text
    box is the same rectangle whether written as two corners or as four.
    """
    for item in list(node.iter_all()):
        if item.name in _ARC_TAGS:
            start, end = item.find_child("start"), item.find_child("end")
            if (
                start is not None
                and end is not None
                and _quantized_point_key(end) < _quantized_point_key(start)
            ):
                start.children, end.children = end.children, start.children
        elif item.name == "pts" and all(c.name == "xy" for c in item.children):
            # (A zone outline may interleave (arc ...) entries between their
            # points; such a list keeps its order.)
            points = item.find_children("xy")
            if len(points) > 1:
                lowest = min(range(len(points)), key=lambda i: _quantized_point_key(points[i]))
                item.children = points[lowest:] + points[:lowest]
        elif item.name == "fp_text_box":
            angle = _text_box_angle(item)
            _set_text_box_angle(item, angle)
            start, end = item.find_child("start"), item.find_child("end")
            if start is not None and end is not None:
                x0, y0 = _point_key(start)
                x1, y1 = _point_key(end)
                item.remove(start)
                item.remove(end)
                pts = SExp.list("pts")
                for x, y in _text_box_corners(x0, y0, x1, y1, angle):
                    pts.add(SExp.list("xy", _num_atom(x), _num_atom(y)))
                item.insert(1, pts)
            pts_node = item.find_child("pts")
            if pts_node is not None and all(c.name == "xy" for c in pts_node.children):
                points = pts_node.find_children("xy")
                if len(points) >= 3:
                    coords = [_point_key(p) for p in points]
                    area2 = sum(
                        coords[i][0] * coords[(i + 1) % len(coords)][1]
                        - coords[(i + 1) % len(coords)][0] * coords[i][1]
                        for i in range(len(coords))
                    )
                    if area2 < 0.0:
                        points.reverse()
                    lowest = min(range(len(points)), key=lambda i: _quantized_point_key(points[i]))
                    pts_node.children = points[lowest:] + points[:lowest]


def _is_inherited_default(node: SExp) -> bool:
    if node.name == "zone_connect":
        return node.get_string(0) == "-1"
    if node.name == "offset":
        return all(
            (child.get_float(0) or 0.0) == 0.0 for child in node.children if child.is_atom
        ) and bool(node.children)
    return False


def _prune(node: SExp, matches) -> None:
    for child in list(node.children):
        if child.is_atom:
            continue
        if matches(child):
            node.remove(child)
        else:
            _prune(child, matches)


def _canonicalize_pad(pad: SExp) -> None:
    """Undo the serialization a pcbnew flip leaves on a pad.

    A flipped pad gains ``(zone_connect -1)`` (inherit) and a zero drill
    offset, and a pad-level thermal setting moves into the padstack layer
    definition whose shape travelled with it. None of that is geometry, so
    it must not split a group.
    """
    _prune(pad, _is_inherited_default)
    for padstack in pad.find_children("padstack"):
        for layer in padstack.find_children("layer"):
            for tag in _PADSTACK_HOIST_TAGS:
                setting = layer.find_child(tag)
                if setting is not None and pad.find_child(tag) is None:
                    pad.add(setting)
                    layer.remove(setting)


def _is_default_no(node: SExp) -> bool:
    return node.name in _DEFAULT_NO_TOKENS and node.get_string(0) == "no"


def _strip_instance_data(node: SExp, copper_layers: int = 2) -> None:
    """Remove placement, identity, net and field data from a raw footprint node.

    Also undoes the token-level upgrades pcbnew applies when it loads an
    older file (a default written out as ``no``, ``fill none`` spelled
    ``no``), so an instance compares with its library file on geometry alone.
    """
    for child in list(node.children):
        tag = child.name
        if tag in _PLACEMENT_TOKENS or (
            tag == "fp_text" and child.get_string(0) in _INSTANCE_TEXT_TYPES
        ):
            node.remove(child)
        elif tag == "attr":
            child.children = [
                c
                for c in child.children
                if not (c.is_atom and str(c.value) in _INSTANCE_ATTR_TOKENS)
            ]
            if not child.children:
                node.remove(child)
        elif tag == "duplicate_pad_numbers_are_jumpers" and child.get_string(0) == "no":
            node.remove(child)
        elif tag == "pad":
            _remove_children(child, _PAD_INSTANCE_TOKENS)
            _canonicalize_pad(child)
        elif tag == "zone":
            _remove_children(child, _ZONE_INSTANCE_TOKENS)
            # pcbnew writes the legacy fill flag as ``(fill yes ...)`` or as
            # ``(fill ...)`` for the same zone depending on its last edit.
            for fill in child.find_children("fill"):
                if fill.children and fill.children[0].is_atom and fill.children[0].value == "yes":
                    fill.children.pop(0)
            # A library zone names every copper layer of the 32-layer board it
            # was authored for; pcbnew drops the inner layers a board lacks.
            for layers in child.find_children("layers"):
                layers.children = [
                    atom
                    for atom in layers.children
                    if not (
                        atom.is_atom and _is_missing_inner_layer(str(atom.value), copper_layers)
                    )
                ]
            layer = child.find_child("layer")
            if layer is not None and _is_missing_inner_layer(
                layer.get_string(0) or "", copper_layers
            ):
                child.remove(layer)
    _prune(node, _is_default_no)
    for fill in list(node.iter_all()):
        if (
            fill.name == "fill"
            and fill.children
            and fill.children[0].is_atom
            and fill.children[0].value == "none"
        ):
            fill.children[0] = SExp.quoted_atom("no")


def _is_missing_inner_layer(name: str, copper_layers: int) -> bool:
    inner = re.fullmatch(r"In(\d+)\.Cu", name)
    return inner is not None and not 1 <= int(inner.group(1)) <= copper_layers - 2


def normalize_footprint(node: SExp, *, copper_layers: int = 2) -> NormalizedFootprint:
    """The library-orientation form of a placed (or library) footprint node.

    Back-side instances are de-flipped (layers swapped back, local ``y``
    un-mirrored, pad shapes and padstacks exchanged) and every instance is
    un-rotated; then placement, identity, net and field data is removed.  The
    result is what the footprint editor would show at rotation 0 on the front,
    and is what two instances share when they are the same land pattern.
    """
    work = copy.deepcopy(node)
    # The library id is what a promotion changes; it is no part of the geometry.
    if work.children and work.children[0].is_atom:
        work.children[0] = SExp.quoted_atom("")
    frame = footprint_node_frame(work)
    _x, _y, rotation, is_back = frame
    # Embedded zones are stored in board coordinates: bring their outline back
    # to the footprint frame. The side mirror is the flip's job below.
    transform_footprint_zone_nodes(work, frame, (0.0, 0.0, 0.0, is_back), copper_layers)
    if is_back:
        # The flip is its own inverse on layers, local geometry, pad shapes
        # and padstacks.
        _flip_side(work, rotation, copper_layers)
    _localize_angles(work, rotation, is_back)
    # Keep-upright texts are stored turned or not depending on how the instance
    # was last rotated; the upright form is the same for every history.
    keep_footprint_texts_upright(work)
    _strip_instance_data(work, copper_layers)
    _canonicalize_geometry(work)
    noise = placement_noise(work)
    _snap_coordinates(work)
    key = _canonical(work, skip=_METADATA_TOKENS)
    return NormalizedFootprint(
        node=work, key=key, digest=hashlib.sha256(key.encode("utf-8")).hexdigest(), noise=noise
    )


def place_footprint(
    lib_node: SExp, frame: tuple[float, float, float, bool], *, copper_layers: int = 2
) -> SExp:
    """Re-express a library-orientation footprint at *frame*.

    The forward of :func:`normalize_footprint`, following the sequence
    ``PCB.add_footprint_from_file`` uses: ``(at ...)`` / ``(layer ...)``, the
    pinned flip for a back placement, zones carried into the placement frame,
    then the footprint rotation folded into every pad and text angle.
    """
    node = copy.deepcopy(lib_node)
    x, y, rotation, is_back = frame
    layer = node.find_child("layer")
    if layer is None:
        layer = SExp.list("layer")
        node.children.insert(1, layer)
    layer.set_value(0, "B.Cu" if is_back else "F.Cu")
    at = node.find_child("at")
    if at is not None:
        node.remove(at)
    at = SExp.list("at", _num_atom(x), _num_atom(y))
    if rotation != 0.0:
        at.add(_num_atom(rotation))
    node.children.insert(node.children.index(layer) + 1, at)
    if is_back:
        _flip_side(node, rotation, copper_layers)
    transform_footprint_zone_nodes(
        node, (0.0, 0.0, 0.0, is_back), (x, y, rotation, is_back), copper_layers
    )
    if rotation != 0.0:
        for pad in node.find_children("pad"):
            pad_at = pad.find_child("at")
            if pad_at is not None:
                _set_at_angle(pad_at, (pad_at.get_float(2) or 0.0) + rotation, always=False)
    if not is_back:
        transform_footprint_text_nodes(node, (0.0, 0.0, 0.0, False), (x, y, rotation, False))
    return node


# ---------------------------------------------------------------------------
# Differences
# ---------------------------------------------------------------------------


@dataclass
class Difference:
    """One item that differs between two normalized footprints.

    ``before`` / ``after`` are canonical texts; ``None`` means the item exists
    on that side only.
    """

    kind: str
    subject: str
    before: str | None
    after: str | None


@dataclass
class LayerComparison:
    """The items on one manufacturing layer before and after a promotion."""

    layer: str
    before_count: int
    after_count: int
    only_before: list[str] = field(default_factory=list)
    only_after: list[str] = field(default_factory=list)

    @property
    def identical(self) -> bool:
        return not self.only_before and not self.only_after


def _item_layer(item: SExp) -> str:
    layer = item.find_child("layer")
    return (layer.get_string(0) if layer is not None else None) or "?"


def _zone_layers(zone: SExp) -> list[str]:
    names: list[str] = []
    for tag in ("layer", "layers"):
        for node in zone.find_children(tag):
            names.extend(str(c.value) for c in node.children if c.is_atom)
    return names or ["?"]


def _item_descriptor(item: SExp, *, text: bool) -> str:
    """Canonical text of one manufactured item at its footprint's pose."""
    work = copy.deepcopy(item)
    at = work.find_child("at")
    if at is not None:
        _set_at_angle(at, at.get_float(2) or 0.0, always=text)
    if text:
        keep_footprint_texts_upright(SExp.list("footprint", work))
    return _canonical(work)


def _layer_shapes(node: SExp, copper_layers: int) -> dict[str, Counter[str]]:
    """Per layer, the multiset of items a placed footprint manufactures.

    Component fields (reference / value text) are instance data and are left
    out: a promotion keeps them on the board untouched.
    """
    work = copy.deepcopy(node)
    _strip_instance_data(work, copper_layers)
    _canonicalize_geometry(work)
    shapes: dict[str, Counter[str]] = defaultdict(Counter)
    for pad in work.find_children("pad"):
        desc = _item_descriptor(pad, text=False)
        layers = pad.find_child("layers")
        for name in (
            [str(c.value) for c in layers.children if c.is_atom] if layers is not None else ["?"]
        ):
            shapes[name][desc] += 1
    for item in work.children:
        tag = item.name
        if tag in _GRAPHIC_TAGS:
            shapes[_item_layer(item)][_item_descriptor(item, text=tag in _TEXT_TAGS)] += 1
        elif tag == "zone":
            for name in _zone_layers(item):
                shapes[name][_canonical(item)] += 1
        elif tag == "model":
            shapes[MODEL_BUCKET][_canonical(item)] += 1
    return shapes


_LAYER_RANK = [
    "F.Cu",
    "B.Cu",
    "F.Mask",
    "B.Mask",
    "F.Paste",
    "B.Paste",
    "F.SilkS",
    "B.SilkS",
    "F.Fab",
    "B.Fab",
    "F.CrtYd",
    "B.CrtYd",
]


def _layer_rank(name: str) -> tuple[int, int, str]:
    inner = re.fullmatch(r"In(\d+)\.Cu", name)
    if inner:
        return (0, int(inner.group(1)), name)
    if name in _LAYER_RANK:
        return (1, _LAYER_RANK.index(name), name)
    return (2, 0, name)


def compare_placed(before: SExp, after: SExp, *, copper_layers: int = 2) -> list[LayerComparison]:
    """Compare two footprints placed at the same pose, layer by layer."""
    shapes_before = _layer_shapes(before, copper_layers)
    shapes_after = _layer_shapes(after, copper_layers)
    comparisons = []
    for layer in sorted(set(shapes_before) | set(shapes_after), key=_layer_rank):
        count_before = shapes_before.get(layer, Counter())
        count_after = shapes_after.get(layer, Counter())
        comparisons.append(
            LayerComparison(
                layer=layer,
                before_count=sum(count_before.values()),
                after_count=sum(count_after.values()),
                only_before=list((count_before - count_after).elements()),
                only_after=list((count_after - count_before).elements()),
            )
        )
    return comparisons


def _pads_by_number(node: SExp) -> dict[str, list[SExp]]:
    pads: dict[str, list[SExp]] = defaultdict(list)
    for pad in node.find_children("pad"):
        pads[pad.get_string(0) or ""].append(pad)
    return pads


def _children_by_tag(node: SExp) -> dict[str, list[str]]:
    by_tag: dict[str, list[str]] = defaultdict(list)
    for child in node.children:
        if not child.is_atom and child.name not in _IDENTITY_TOKENS:
            by_tag[child.name or ""].append(_canonical(child))
    return by_tag


def _differing_children(
    before: SExp, after: SExp, *, limit: int
) -> list[tuple[str, str | None, str | None]]:
    left, right = _children_by_tag(before), _children_by_tag(after)
    found = []
    for tag in sorted(set(left) | set(right)):
        if left.get(tag) != right.get(tag):
            found.append(
                (tag, "; ".join(left.get(tag, [])) or None, "; ".join(right.get(tag, [])) or None)
            )
    if not found:
        return [("", _canonical(before), _canonical(after))]
    return found[:limit]


def _multiset(kind: str, subject: str, before: list[str], after: list[str]) -> list[Difference]:
    count_before, count_after = Counter(before), Counter(after)
    out = [
        Difference(kind, subject, item, None)
        for item in sorted((count_before - count_after).elements())
    ]
    out += [
        Difference(kind, subject, None, item)
        for item in sorted((count_after - count_before).elements())
    ]
    return out


def _shape_key(item: SExp, *, text: bool) -> str:
    """What identifies a graphic item before its styling: its points or its text."""
    if text:
        head = item.get_string(0) or ""
        body = item.get_string(1) or ""
        return f"{head} {body}"
    return "|".join(
        _canonical(child)
        for tag in ("start", "mid", "end", "center", "pts")
        for child in item.find_children(tag)
    )


def _paired_or_multiset(
    tag: str, layer: str, left: list[SExp], right: list[SExp]
) -> list[Difference]:
    """Graphics at the same place on both sides, paired; the rest as a multiset.

    Paired items are reported with the child tokens that differ (a stroke
    width, a font), which is what a finisher's edit usually comes down to.
    """
    text = tag in _TEXT_TAGS
    by_shape: dict[str, tuple[list[SExp], list[SExp]]] = defaultdict(lambda: ([], []))
    for item in left:
        by_shape[_shape_key(item, text=text)][0].append(item)
    for item in right:
        by_shape[_shape_key(item, text=text)][1].append(item)
    out: list[Difference] = []
    rest_left: list[SExp] = []
    rest_right: list[SExp] = []
    for key in sorted(by_shape):
        a, b = by_shape[key]
        if len(a) == 1 and len(b) == 1:
            if _canonical(a[0]) == _canonical(b[0]):
                continue
            for child_tag, text_before, text_after in _differing_children(a[0], b[0], limit=3):
                detail = f" {child_tag}" if child_tag else ""
                out.append(Difference(tag, f"{layer}{detail}", text_before, text_after))
        else:
            rest_left.extend(a)
            rest_right.extend(b)
    out.extend(
        _multiset(
            tag,
            layer,
            [_item_descriptor(item, text=text) for item in rest_left],
            [_item_descriptor(item, text=text) for item in rest_right],
        )
    )
    return out


def describe_difference(before: SExp, after: SExp) -> list[Difference]:
    """What differs between two normalized footprints, item by item.

    Pads are paired by number and reported with the child tokens that differ;
    graphics, zones and models are reported as whole items only on one side.
    """
    out: list[Difference] = []
    pads_before, pads_after = _pads_by_number(before), _pads_by_number(after)
    for number in sorted(set(pads_before) | set(pads_after), key=_natural_key):
        left, right = pads_before.get(number, []), pads_after.get(number, [])
        if len(left) == 1 and len(right) == 1 and _canonical(left[0]) != _canonical(right[0]):
            for tag, text_before, text_after in _differing_children(left[0], right[0], limit=3):
                detail = f" {tag}" if tag else ""
                out.append(Difference("pad", f'"{number}"{detail}', text_before, text_after))
        else:
            out.extend(
                _multiset(
                    "pad",
                    f'"{number}"',
                    [_canonical(p) for p in left],
                    [_canonical(p) for p in right],
                )
            )
    for tag in sorted(_GRAPHIC_TAGS):
        by_layer: dict[str, tuple[list[SExp], list[SExp]]] = defaultdict(lambda: ([], []))
        for items, slot in ((before.find_children(tag), 0), (after.find_children(tag), 1)):
            for item in items:
                by_layer[_item_layer(item)][slot].append(item)
        for layer in sorted(by_layer, key=_layer_rank):
            out.extend(_paired_or_multiset(tag, layer, *by_layer[layer]))
    for tag in ("zone", "model"):
        out.extend(
            _multiset(
                tag,
                "",
                [_canonical(c) for c in before.find_children(tag)],
                [_canonical(c) for c in after.find_children(tag)],
            )
        )
    level_before, level_after = _children_by_tag(before), _children_by_tag(after)
    item_tags = _GRAPHIC_TAGS | {"pad", "zone", "model"}
    for tag in sorted(set(level_before) | set(level_after)):
        if tag in item_tags or level_before.get(tag) == level_after.get(tag):
            continue
        out.append(
            Difference(
                "attribute",
                tag,
                "; ".join(level_before.get(tag, [])) or None,
                "; ".join(level_after.get(tag, [])) or None,
            )
        )
    return out


def format_difference(diff: Difference, label_before: str, label_after: str) -> str:
    def short(text: str | None) -> str:
        if text is None:
            return "-"
        return text if len(text) <= 100 else text[:97] + "..."

    if diff.before is None:
        return f"{diff.kind} {diff.subject}: only in {label_after}: {short(diff.after)}".replace(
            "  ", " "
        )
    if diff.after is None:
        return f"{diff.kind} {diff.subject}: only in {label_before}: {short(diff.before)}".replace(
            "  ", " "
        )
    return f"{diff.kind} {diff.subject}: {short(diff.before)} vs {short(diff.after)}".replace(
        "  ", " "
    )


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------


@dataclass
class Instance:
    """One footprint on the board."""

    reference: str
    lib_id: str
    node: SExp
    frame: tuple[float, float, float, bool]
    footprint: Footprint

    @property
    def side(self) -> str:
        return "B" if self.frame[3] else "F"

    @property
    def rotation(self) -> float:
        return self.frame[2]

    @property
    def board_only(self) -> bool:
        attr = self.node.find_child("attr")
        return attr is not None and any(
            c.is_atom and c.value == "board_only" for c in attr.children
        )


@dataclass
class Group:
    """Instances of one library id that share one normalized geometry."""

    lib_id: str
    id: str
    normalized: NormalizedFootprint
    members: list[Instance]
    source: str = ""
    library_status: str = "not_found"
    library_path: Path | None = None
    library_differences: list[Difference] = field(default_factory=list)
    divergent_from: str | None = None
    divergence: list[Difference] = field(default_factory=list)
    project_local: bool = False

    @property
    def count(self) -> int:
        return len(self.members)

    @property
    def references(self) -> list[str]:
        return [member.reference for member in self.members]

    @property
    def promotable(self) -> bool:
        return self.count >= 2 and self.library_status != "match"

    @property
    def reason(self) -> str:
        if self.count < 2:
            return "single instance: not offered for promotion"
        if self.library_status == "match":
            return "matches its library footprint: nothing to promote"
        return ""


@dataclass
class PromoteReport:
    """Groups of identical footprints on one board."""

    pcb_path: Path
    project_root: Path
    fp_lib_table: Path
    copper_layers: int
    pcb: PCB
    groups: list[Group]
    pcb_sha256: str | None = None

    @property
    def schematic(self) -> Path:
        return self.project_root / f"{self.pcb_path.stem}.kicad_sch"

    @property
    def promotable(self) -> list[Group]:
        return [group for group in self.groups if group.promotable]

    def find_group(self, group_id: str) -> Group | None:
        """The group whose id is *group_id*, or the one it uniquely prefixes."""
        exact = [group for group in self.groups if group.id == group_id]
        if exact:
            return exact[0]
        prefixed = [group for group in self.groups if group.id.startswith(group_id.lower())]
        return prefixed[0] if len(prefixed) == 1 else None


def find_project_root(pcb_path: str | Path) -> Path:
    """The directory KiCad resolves ``${KIPRJMOD}`` against for this board.

    The nearest ancestor holding a ``.kicad_pro``; else the nearest ancestor
    already holding an ``fp-lib-table``; else the board's own directory (a
    standalone board, whose directory KiCad treats as its project).
    """
    board_dir = Path(pcb_path).resolve().parent
    current = board_dir
    with_table: Path | None = None
    while True:
        if any(current.glob("*.kicad_pro")):
            return current
        if with_table is None and (current / "fp-lib-table").is_file():
            with_table = current
        if current.parent == current:
            return with_table or board_dir
        current = current.parent


def placement_noise(node: SExp) -> int:
    """How many position coordinates still carry pcbnew's nanometre noise.

    pcbnew rewrites *every* coordinate of a footprint it rotates or flips a
    nanometre off its authored value (``1.25`` becomes ``1.250001``); a
    footprint left at its authored pose keeps ``1.25`` and has only its
    genuinely sub-micron coordinates left with six decimals. KiCad compares a
    board footprint with its library copy at nanometre precision, so the
    member with the lowest count is the one to promote from.
    """
    count = 0
    for point in node.iter_all():
        if point.name not in _POINT_TAGS:
            continue
        count += sum(
            1
            for c in point.children
            if (value := _number(c)) is not None and round(value, 5) != value
        )
    return count


def _group_id(lib_id: str, normalized: NormalizedFootprint) -> str:
    seed = f"{lib_id}\n{normalized.key}".encode()
    return hashlib.sha256(seed).hexdigest()[:GROUP_ID_LENGTH]


def _resolve_library(
    lib_id: str, table_path: Path, copper_layers: int
) -> tuple[str, Path | None, NormalizedFootprint | None]:
    """``(status, path, normalized)`` of the library footprint behind *lib_id*.

    The project ``fp-lib-table`` wins over the installed KiCad libraries, as
    it does in KiCad. ``status`` is ``found``, ``not_found`` or ``error``.
    """
    lib, name = parse_library_id(lib_id)
    if not lib or not name:
        return "not_found", None, None
    path: Path | None = None
    for entry in parse_fp_lib_table(table_path):
        if entry.name == lib and entry.resolved_path is not None:
            candidate = entry.resolved_path / f"{name}.kicad_mod"
            if candidate.is_file():
                path = candidate
            break
    if path is None:
        installed = detect_kicad_library_path()
        if installed.found:
            path = installed.get_footprint_file(lib, name, fallback_search=False)
    if path is None:
        return "not_found", None, None
    try:
        normalized = normalize_footprint(
            parse_string(path.read_text(encoding="utf-8")), copper_layers=copper_layers
        )
    except Exception:
        return "error", path, None
    return "found", path, normalized


def build_report(pcb_path: str | Path, *, pcb: PCB | None = None) -> PromoteReport:
    """Group every footprint on the board by normalized geometry.

    Read-only. Within one library id the largest group is the reference; every
    other group is reported as divergent from it, with what differs, instead of
    being silently merged. Each group is also compared against its library
    footprint when one can be resolved.
    """
    pcb_path = Path(pcb_path)
    pcb_sha256 = sha256_file(pcb_path) if pcb is None else None
    if pcb is None:
        pcb = PCB.load(pcb_path)
    copper_layers = sum(
        is_declared_copper_layer(layer.name, layer.type) for layer in pcb.layers.values()
    )
    project_root = find_project_root(pcb_path)
    table_path = project_root / "fp-lib-table"
    project_libs = {entry.name for entry in parse_fp_lib_table(table_path)}

    by_lib: dict[str, dict[str, list[tuple[Instance, NormalizedFootprint]]]] = defaultdict(
        lambda: defaultdict(list)
    )
    for fp in pcb.footprints:
        node = getattr(fp, "_sexp_node", None)
        if node is None or node.name not in ("footprint", "module"):
            continue
        lib_id = node.get_string(0) or ""
        instance = Instance(
            reference=fp.reference or "",
            lib_id=lib_id,
            node=node,
            frame=footprint_node_frame(node),
            footprint=fp,
        )
        normalized = normalize_footprint(node, copper_layers=copper_layers)
        by_lib[lib_id][normalized.digest].append((instance, normalized))

    groups: list[Group] = []
    for lib_id in sorted(by_lib):
        lib, _name = parse_library_id(lib_id)
        status, library_path, library = _resolve_library(lib_id, table_path, copper_layers)
        digest_groups = by_lib[lib_id]
        ordered = sorted(digest_groups.items(), key=lambda item: (-len(item[1]), item[0]))
        reference_normalized = ordered[0][1][0][1]
        for digest, items in ordered:
            # Promote from the member with the least placement noise: KiCad
            # compares at nanometre precision, and a rotated or flipped
            # instance carries +-1 nm on every coordinate.
            source = min(items, key=lambda item: item[1].noise)
            normalized = source[1]
            group = Group(
                lib_id=lib_id,
                id=_group_id(lib_id, normalized),
                normalized=normalized,
                members=[instance for instance, _ in items],
                source=source[0].reference,
                library_path=library_path,
                project_local=lib is not None and lib in project_libs,
            )
            if library is not None:
                if library.digest == digest:
                    group.library_status = "match"
                else:
                    group.library_status = "mismatch"
                    group.library_differences = describe_difference(normalized.node, library.node)
            else:
                group.library_status = "not_found" if status == "not_found" else "error"
            if digest != ordered[0][0]:
                group.divergent_from = _group_id(lib_id, reference_normalized)
                group.divergence = describe_difference(reference_normalized.node, normalized.node)
            groups.append(group)
    return PromoteReport(
        pcb_path=pcb_path,
        project_root=project_root,
        fp_lib_table=table_path,
        copper_layers=copper_layers,
        pcb=pcb,
        groups=groups,
        pcb_sha256=pcb_sha256,
    )


# ---------------------------------------------------------------------------
# Apply
# ---------------------------------------------------------------------------


@dataclass
class ApplyResult:
    """Outcome of :func:`apply_promotion`; on failure nothing was written."""

    ok: bool
    error: str | None = None
    group: Group | None = None
    new_lib_id: str = ""
    library_footprint: Path | None = None
    library_footprint_created: bool = False
    source: str = ""
    fp_lib_table: Path | None = None
    fp_lib_table_registered: bool = False
    pcb_written: bool = False
    schematic: Path | None = None
    schematic_changed: int = 0
    comparisons: list[tuple[str, list[LayerComparison]]] = field(default_factory=list)
    differences: list[tuple[str, list[LayerComparison]]] = field(default_factory=list)
    log: list[str] = field(default_factory=list)


def _field(name: str, value: str, y: float, layer: str, *, visible: bool, uid: str) -> SExp:
    node = SExp.list(
        "property",
        SExp.quoted_atom(name),
        SExp.quoted_atom(value),
        SExp.list("at", _num_atom(0.0), _num_atom(y), _num_atom(0.0)),
        SExp.list("layer", SExp.quoted_atom(layer)),
    )
    if not visible:
        node.add(SExp.list("hide", SExp.atom("yes")))
    node.add(SExp.list("uuid", uid))
    node.add(
        SExp.list(
            "effects",
            SExp.list(
                "font",
                SExp.list("size", _num_atom(1.0), _num_atom(1.0)),
                SExp.list("thickness", _num_atom(0.15)),
            ),
        )
    )
    return node


def build_library_footprint(
    normalized: NormalizedFootprint, lib_id: str, source_lib_id: str
) -> SExp:
    """The ``.kicad_mod`` node for a promoted group.

    The normalized geometry is kept as-is (lands, graphics, models, zones,
    upstream ``descr`` / ``tags``); identity tokens are re-minted so the
    library never shares a UUID with the board instance it came from, and
    ``(group ...)`` members follow. Component fields are replaced by library
    defaults plus a hidden field naming the library id it was promoted from.
    """
    _lib, name = parse_library_id(lib_id)
    source = normalized.node
    node = SExp.list("footprint", SExp.quoted_atom(name))
    node.add(SExp.list("version", KICAD_BOARD_FORMAT_VERSION))
    node.add(SExp.list("generator", SExp.quoted_atom("kicad_tools")))
    node.add(SExp.list("layer", SExp.quoted_atom("F.Cu")))
    node.add(SExp.list("uuid", ""))
    for tag in ("descr", "tags"):
        child = source.find_child(tag)
        if child is not None:
            node.add(copy.deepcopy(child))
    uid = stable_uuid("footprint-promote", lib_id, normalized.digest, "field")
    node.add(_field("Reference", "REF**", -1.0, "F.SilkS", visible=True, uid=uid))
    node.add(
        _field(
            "Value",
            name,
            1.0,
            "F.Fab",
            visible=True,
            uid=stable_uuid("footprint-promote", lib_id, normalized.digest, "field", "value"),
        )
    )
    node.add(
        _field(
            SOURCE_PROPERTY,
            source_lib_id,
            0.0,
            "F.Fab",
            visible=False,
            uid=stable_uuid("footprint-promote", lib_id, normalized.digest, "field", "source"),
        )
    )
    for child in source.children:
        if child.is_atom or child.name in _HEADER_TOKENS:
            continue
        node.add(copy.deepcopy(child))
    remap: dict[str, str] = {}
    for index, child in enumerate(node.iter_all()):
        if child.name in _IDENTITY_TOKENS and child.get_first_atom() is not None:
            minted = stable_uuid("footprint-promote", lib_id, normalized.digest, "uuid", index)
            remap[str(child.get_first_atom())] = minted
            child.set_value(0, minted)
            if child.name == "tstamp":
                child.name = "uuid"
    for members in node.find_children("group"):
        for atoms in members.find_children("members"):
            atoms.children = [
                SExp.quoted_atom(remap.get(str(atom.value), str(atom.value)))
                if atom.is_atom
                else atom
                for atom in atoms.children
            ]
    return node


def _schematic_edits(
    schematic_path: Path, references: list[str], new_lib_id: str
) -> tuple[dict[Path, tuple[str, str]], list[str]]:
    """Prepare and parse-check each affected sheet, retaining its exact source text."""
    from kicad_tools.cli.modify_schematic import (
        find_symbol_text_range,
        parse_check,
        set_footprint_text,
    )
    from kicad_tools.cli.sch_wire_common import _collect_schematic_files

    remaining = set(references)
    if len(remaining) != len(references):
        raise ValueError("multiple footprints claim the same schematic reference")
    edits = {}
    messages = []
    for sheet in _collect_schematic_files(schematic_path):
        if not remaining:
            break
        original = edited = read_text_exact(sheet)
        expected = []
        for ref in sorted(remaining, key=_natural_key):
            if find_symbol_text_range(edited, ref) is None:
                continue
            edited, success, message = set_footprint_text(edited, ref, new_lib_id)
            if not success:
                raise ValueError(f"{sheet}: {message}")
            expected.append((ref, "Footprint", new_lib_id))
            messages.append(f"  {message} (in {sheet.name})")
            remaining.remove(ref)
        if expected:
            problem = parse_check(edited, expected)
            if problem is not None:
                raise ValueError(f"{sheet}: {problem}")
            edits[sheet] = original, edited
    if remaining:
        missing = ", ".join(sorted(remaining, key=_natural_key))
        raise ValueError(
            f"{len(remaining)} reference(s) have no symbol in the schematic hierarchy: {missing}"
        )
    return edits, messages


@dataclass
class _PromotionFiles:
    """Map staged files to their live names, including sheets outside the project."""

    directory: Path
    paths: dict[str, Path] = field(default_factory=dict)
    before: dict[str, str] = field(default_factory=dict)

    def stage(self, path: Path, *, writable: bool = True) -> Path:
        dest = path.resolve()
        if dest in self.paths.values():
            raise ValueError(f"two promotion files share the same destination: {path}")
        key = f"{len(self.paths)}/{path.name}"
        self.paths[key] = dest
        staged = self.directory / key
        staged.parent.mkdir()
        if dest.exists():
            # Replacing a directory entry alone would bypass a read-only file.
            if writable:
                with dest.open("r+b"):
                    pass
            shutil.copy2(dest, staged)
            self.before[key] = sha256_file(staged)
        return staged

    def publish(self, lock_target: Path, last: Path) -> None:
        def inventory(root: Path, _held: set[Path] | None) -> dict[str, str]:
            paths = self.paths if root != self.directory else {k: root / k for k in self.paths}
            return {key: sha256_file(path) for key, path in paths.items() if path.is_file()}

        region = PublicationRegion(self.directory, lock_target, self.before, self.paths.__getitem__)
        publish_regions([region], inventory, publish_last=last.resolve())


def apply_promotion(
    report: PromoteReport,
    group_id: str,
    name: str,
    *,
    schematic: str | Path | None = None,
    overwrite: bool = False,
    backup: bool = True,
    write: bool = True,
) -> ApplyResult:
    """Promote *group_id* of *report* to a project-local footprint *name*.

    Fail-closed: every check -- group, name, target library, the library
    footprint's own round trip, the per-instance manufacturing-layer
    comparison and the schematic symbol lookup -- runs before anything is
    written. The library, table, PCB, edited sheets and requested backups are
    staged and published together. With ``write=False`` the same content checks
    run and the result describes what would be written.
    """
    result = ApplyResult(ok=False, new_lib_id=name)

    def fail(error: str) -> ApplyResult:
        result.ok = False
        result.error = error
        result.library_footprint_created = False
        result.fp_lib_table_registered = False
        return result

    group = report.find_group(group_id)
    if group is None:
        return fail(f"group '{group_id}' is not in this board's report; run the report first")
    result.group = group
    if group.count < 2:
        return fail(
            f"group {group.id} has a single instance ({', '.join(group.references)}); "
            "a group of one is not promotable"
        )
    if group.library_status == "match":
        return fail(
            f"group {group.id} already matches its library footprint; there is nothing to promote"
        )
    if group.library_status == "error":
        return fail(
            f"group {group.id} names a library footprint that cannot be read: {group.library_path}"
        )

    lib, fp_name = parse_library_id(name)
    if not lib or not fp_name:
        return fail(f"--name must be a 'Lib:Name' library id, got '{name}'")
    if not _NICKNAME_RE.match(lib):
        return fail(
            f"'{lib}' is not a usable library nickname (letters, digits, '_', '.', '+', '-')"
        )
    if not _FOOTPRINT_NAME_RE.match(fp_name):
        return fail(
            f"'{fp_name}' is not a usable footprint name (no whitespace or {_BAD_NAME_CHARS.pattern})"
        )
    new_lib_id = f"{lib}:{fp_name}"
    result.new_lib_id = new_lib_id
    # Promoting under the id the instances already carry only refreshes the
    # library file (a second round of edits); nothing needs rebinding.
    rebind = new_lib_id != group.lib_id

    entries = [entry for entry in parse_fp_lib_table(report.fp_lib_table) if entry.name == lib]
    register = not entries
    if entries:
        entry = entries[0]
        if entry.resolved_path is None or not entry.resolved_path.is_dir():
            return fail(
                f"project library '{lib}' is registered at '{entry.uri}', which does not resolve to a directory"
            )
        lib_dir = entry.resolved_path
    else:
        installed = detect_kicad_library_path()
        if installed.found and installed.get_library_path(lib) is not None:
            return fail(
                f"'{lib}' is an installed KiCad library; choose another nickname for the project library"
            )
        lib_dir = report.project_root / f"{lib}.pretty"
    target = lib_dir / f"{fp_name}.kicad_mod"
    result.library_footprint = target
    result.library_footprint_created = not target.exists()
    result.source = group.source
    result.fp_lib_table = report.fp_lib_table if register else None
    result.fp_lib_table_registered = register
    if target.exists() and not overwrite:
        return fail(f"'{target}' already exists; choose another name or pass --overwrite")

    lib_node = build_library_footprint(group.normalized, new_lib_id, group.lib_id)
    lib_text = lib_node.to_string() + "\n"
    written = normalize_footprint(parse_string(lib_text), copper_layers=report.copper_layers)
    if written.digest != group.normalized.digest:
        return fail(
            "internal error: the library footprint does not round-trip to the group's geometry"
        )

    comparisons: list[tuple[str, list[LayerComparison]]] = []
    differing: list[tuple[str, list[LayerComparison]]] = []
    for member in group.members:
        after = place_footprint(lib_node, member.frame, copper_layers=report.copper_layers)
        layers = compare_placed(member.node, after, copper_layers=report.copper_layers)
        comparisons.append((member.reference, layers))
        if not all(layer.identical for layer in layers):
            differing.append((member.reference, layers))
    result.comparisons = comparisons
    result.differences = differing
    if differing:
        names = ", ".join(reference for reference, _ in differing)
        return fail(
            f"the library footprint would change manufacturing layers for {len(differing)} instance(s) "
            f"({names}); nothing was written"
        )

    references = (
        [member.reference for member in group.members if not member.board_only] if rebind else []
    )
    schematic_path = Path(schematic) if schematic is not None else report.schematic
    if references and not schematic_path.is_file():
        return fail(
            f"schematic '{schematic_path}' not found: the {len(references)} symbol(s) need their Footprint "
            "property rebound together with the board; pass --schematic"
        )
    result.schematic = schematic_path if references else None
    try:
        sheets, messages = (
            _schematic_edits(schematic_path, references, new_lib_id) if references else ({}, [])
        )
        if not write:
            result.ok = True
            return result

        from kicad_tools.cli.modify_schematic import schematic_backup_path

        with tempfile.TemporaryDirectory(prefix="kct-footprint-promote-") as directory:
            files = _PromotionFiles(Path(directory))
            footprint = files.stage(target)
            if footprint.exists() and not overwrite:
                return fail(f"'{target}' already exists; choose another name or pass --overwrite")
            footprint.write_text(lib_text, encoding="utf-8")
            table = files.stage(report.fp_lib_table, writable=register)
            if register:
                if not register_footprint_library(
                    table,
                    lib,
                    f"${{KIPRJMOD}}/{lib}.pretty",
                    "Footprints promoted from the board by kct footprint promote",
                ):
                    return fail(
                        f"library '{lib}' was registered during promotion; refresh the report"
                    )
            elif not any(
                entry.name == lib and entry.resolved_path == lib_dir
                for entry in parse_fp_lib_table(report.fp_lib_table)
            ):
                return fail(f"library '{lib}' moved during promotion; refresh the report")
            for sheet, (original, edited) in sheets.items():
                staged_sheet = files.stage(sheet)
                if read_text_exact(staged_sheet) != original:
                    return fail(f"schematic changed during promotion: {sheet}")
                if backup:
                    backup_path = schematic_backup_path(sheet)
                    shutil.copy2(staged_sheet, files.stage(backup_path))
                    messages.append(f"  Backup: {backup_path.name}")
                write_text_exact(staged_sheet, edited)

            # Keep the caller's PCB object usable even if a late publish or verification fails.
            originals = (
                [
                    (member, member.node.children[0], member.footprint.name)
                    for member in group.members
                ]
                if rebind
                else []
            )
            board = files.stage(report.pcb_path, writable=rebind)
            if report.pcb_sha256 is not None and sha256_file(board) != report.pcb_sha256:
                return fail(f"board changed since the promotion report: {report.pcb_path}")
            try:
                if rebind:
                    check_kicad_lock(report.pcb_path)
                    for member, _, _ in originals:
                        member.node.children[0] = SExp.quoted_atom(new_lib_id)
                        member.footprint.name = new_lib_id
                    # Saving the shallow copy keeps the caller's current board path intact.
                    copy.copy(report.pcb).save(board)
                    if report.pcb_path.exists():
                        shutil.copymode(report.pcb_path, board)
                    new_digest = sha256_file(board)
                last = report.pcb_path if rebind else target
                files.publish(report.fp_lib_table if register else last.resolve(), last)
            except BaseException:
                for member, atom, old_name in originals:
                    member.node.children[0] = atom
                    member.footprint.name = old_name
                raise
            if rebind:
                report.pcb_sha256 = new_digest
    except (OSError, RuntimeError, ValueError) as error:
        return fail(str(error))

    result.log.append(f"wrote {target}")
    if register:
        result.log.append(f"registered '{lib}' in {report.fp_lib_table}")
    if rebind:
        result.pcb_written = True
        result.schematic_changed = len(references)
        result.log.append(f"rebound {group.count} footprint(s) in {report.pcb_path}")
        if references:
            result.log.extend(messages)
            result.log.append(f"Changed {len(references)} footprint(s)")
    else:
        result.log.append(
            f"instances already bound to '{new_lib_id}': board and schematic left as they are"
        )
    result.ok = True
    return result


def report_to_dict(report: PromoteReport) -> dict:
    """The report as the ``--format json`` document."""

    def differences(items: list[Difference]) -> list[dict]:
        return [
            {"kind": d.kind, "subject": d.subject, "before": d.before, "after": d.after}
            for d in items
        ]

    return {
        "command": "footprint promote",
        "board": str(report.pcb_path),
        "project_root": str(report.project_root),
        "fp_lib_table": str(report.fp_lib_table) if report.fp_lib_table.is_file() else None,
        "schematic": str(report.schematic) if report.schematic.is_file() else None,
        "groups": [
            {
                "id": group.id,
                "lib_id": group.lib_id,
                "count": group.count,
                "source": group.source,
                "promotable": group.promotable,
                "reason": group.reason,
                "project_local": group.project_local,
                "members": [
                    {
                        "reference": member.reference,
                        "side": member.side,
                        "rotation": member.rotation,
                        "position": [member.frame[0], member.frame[1]],
                    }
                    for member in group.members
                ],
                "library": {
                    "status": group.library_status,
                    "path": str(group.library_path) if group.library_path else None,
                    "differences": differences(group.library_differences),
                },
                "divergent_from": group.divergent_from,
                "divergence": differences(group.divergence),
            }
            for group in report.groups
        ],
        "summary": {
            "footprints": sum(group.count for group in report.groups),
            "library_ids": len({group.lib_id for group in report.groups}),
            "groups": len(report.groups),
            "promotable": len(report.promotable),
            "divergent": sum(1 for group in report.groups if group.divergent_from),
            "singletons": sum(1 for group in report.groups if group.count < 2),
            "library_mismatches": sum(
                1 for group in report.groups if group.library_status == "mismatch"
            ),
        },
    }


def result_to_dict(result: ApplyResult) -> dict:
    """An :class:`ApplyResult` as the ``--format json`` document."""

    def layers(items: list[tuple[str, list[LayerComparison]]]) -> list[dict]:
        return [
            {
                "reference": reference,
                "identical": all(layer.identical for layer in comparisons),
                "layers": [
                    {
                        "layer": layer.layer,
                        "before": layer.before_count,
                        "after": layer.after_count,
                        "only_before": layer.only_before,
                        "only_after": layer.only_after,
                    }
                    for layer in comparisons
                ],
            }
            for reference, comparisons in items
        ]

    return {
        "command": "footprint promote --apply",
        "ok": result.ok,
        "error": result.error,
        "group": result.group.id if result.group else None,
        "lib_id": result.group.lib_id if result.group else None,
        "name": result.new_lib_id,
        "instances": result.group.references if result.group else [],
        "source_instance": result.source,
        "library_footprint": str(result.library_footprint) if result.library_footprint else None,
        "library_footprint_created": result.library_footprint_created,
        "fp_lib_table": str(result.fp_lib_table) if result.fp_lib_table else None,
        "fp_lib_table_registered": result.fp_lib_table_registered,
        "pcb_written": result.pcb_written,
        "schematic": str(result.schematic) if result.schematic else None,
        "schematic_changed": result.schematic_changed,
        "layer_comparison": layers(result.comparisons),
        "log": result.log,
    }
