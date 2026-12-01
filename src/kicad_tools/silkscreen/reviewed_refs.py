"""Record reviewed reference text and restore the placements that still clear the board."""

from __future__ import annotations

import json
import math
import subprocess
from collections.abc import Collection, Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from kicad_tools.schema.pcb import Footprint
from kicad_tools.silkscreen.place_refs import (
    SilkRefPlacer,
    _find_reference_node,
    _read_text_angle,
    _set_text_at,
)
from kicad_tools.validate.rules.silkscreen import _silk_side


@dataclass(frozen=True)
class ReferencePosition:
    """KiCad stores reference offsets in the footprint frame and angles in the board frame."""

    ref: str
    footprint: str
    layer: str
    position_mm: tuple[float, float]
    angle_deg: float


def _footprints(placer: SilkRefPlacer) -> dict[str, Footprint]:
    result = {}
    for fp in placer.pcb.footprints:
        if fp.reference in result:
            raise ValueError(f"Duplicate footprint reference {fp.reference!r}")
        result[fp.reference] = fp
    return result


def _position(fp: Footprint, *, silk_only: bool = True) -> ReferencePosition | None:
    text = next((t for t in fp.texts if t.text_type == "reference"), None)
    if text is None or text.hidden or (silk_only and _silk_side(text.layer) is None):
        return None
    if not fp.reference or not fp.name:
        raise ValueError("A visible reference needs a designator and footprint library ID")
    node = _find_reference_node(fp)
    if node is None or node.find("at") is None or node.find("layer") is None:
        raise ValueError(f"{fp.reference} has incomplete reference text coordinates or layer")
    return ReferencePosition(
        fp.reference, fp.name, text.layer, text.position, _read_text_angle(node)
    )


def record_positions(placer: SilkRefPlacer, only: Collection[str] | None = None) -> dict:
    entries = []
    for ref, fp in sorted(_footprints(placer).items()):
        if only is None or ref in only:
            position = _position(fp)
            if position is not None:
                entries.append(asdict(position))
    return {"version": 1, "positions": entries}


def _number(value: Any) -> float:
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError("Position coordinates and angles must be finite numbers")
    # Validate the coordinates that _set_text_at will put on the saved board.
    return round(float(value), 6)


def read_positions(path: Path) -> dict[str, ReferencePosition]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1:
        raise ValueError("Expected reviewed reference positions version 1")
    if not isinstance(data.get("positions"), list):
        raise ValueError("Expected a list of reviewed reference positions")
    result = {}
    for entry in data["positions"]:
        if not isinstance(entry, dict) or not all(
            isinstance(entry.get(key), str) and entry[key] for key in ("ref", "footprint", "layer")
        ):
            raise ValueError("Each position needs a reference, footprint library ID and silk layer")
        ref, layer = entry["ref"], entry["layer"]
        if ref in result:
            raise ValueError(f"Duplicate reference {ref!r} in positions record")
        xy = entry.get("position_mm")
        if _silk_side(layer) is None or not isinstance(xy, list) or len(xy) != 2:
            raise ValueError(f"{ref} needs a silk layer and a two-coordinate position_mm")
        result[ref] = ReferencePosition(
            ref,
            entry["footprint"],
            layer,
            (_number(xy[0]), _number(xy[1])),
            _number(entry.get("angle_deg")),
        )
    return result


@dataclass
class RestoreEntry:
    ref: str
    status: str
    reason: str = ""
    possible_renames: list[str] = field(default_factory=list)


@dataclass
class RestoreReport:
    entries: list[RestoreEntry]
    changed: int

    @property
    def has_errors(self) -> bool:
        return any(r.status in {"blocked", "missing", "footprint_changed"} for r in self.entries)

    @property
    def unresolved_on_board(self) -> set[str]:
        return {r.ref for r in self.entries if r.status not in {"restored", "missing"}}


def _apply_position(fp: Footprint, pose: ReferencePosition) -> None:
    text = next(t for t in fp.texts if t.text_type == "reference")
    node = _find_reference_node(fp)
    assert node is not None  # _position verified these nodes before planning
    layer = node.find("layer")
    assert layer is not None
    if text.position != pose.position_mm or _read_text_angle(node) != pose.angle_deg:
        _set_text_at(node, *pose.position_mm, pose.angle_deg)
        text.position, text.rotation = pose.position_mm, pose.angle_deg
    if text.layer != pose.layer:
        layer.set_atom(0, pose.layer)
        text.layer = pose.layer


def measured_reference_ink(
    placer: SilkRefPlacer, poses: Mapping[str, ReferencePosition]
) -> dict[str, Any]:
    """Read KiCad's printed fields at the proposed poses without changing the board."""
    from uuid import NAMESPACE_URL, uuid5

    from shapely.affinity import translate  # type: ignore[import-untyped]

    from kicad_tools.sexp.parser import SExp, parse_string, serialize_sexp
    from kicad_tools.validate.native_silk_text import _native_shapes

    scratch = type(placer.pcb)(parse_string(serialize_sexp(placer.doc)), placer.path)
    ids = {}
    for footprint in scratch.footprints:
        node = _find_reference_node(footprint)
        if node is None:
            continue
        if pose := poses.get(footprint.reference):
            _apply_position(footprint, pose)
        if _position(footprint) is not None:
            # A recipe may omit field UUIDs or copy one library field UUID
            # into many instances. Give every field a unique scratch identity.
            uid = str(uuid5(NAMESPACE_URL, f"kicad-tools/reviewed-field/{footprint.reference}"))
            identity = node.find_child("uuid")
            if identity is None:
                node.append(SExp.list("uuid", uid))
            else:
                identity.set_atom(0, uid)
            ids[uid] = footprint.reference
    if not ids:
        return {}
    project = placer.path.with_suffix(".kicad_pro")
    try:
        shapes = _native_shapes(
            serialize_sexp(scratch._sexp),
            placer.path.name,
            project.read_bytes() if project.exists() else None,
            tuple((uid, ()) for uid in ids),
        )
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return {}
    ox, oy = scratch.board_origin
    # The worker polygonizes to 100 nm on the inside. Carry that error
    # outwards on each stroke, including strokes used as obstacles.
    return {
        ids[uid]: translate(shape.buffer(0.0002), -ox, -oy)
        for uid, (shape, _xy) in shapes.items()
        if not shape.is_empty and shape.is_valid and shape.area > 0
    }


def restore_positions(
    placer: SilkRefPlacer,
    record: dict[str, ReferencePosition],
    *,
    only: Collection[str] | None,
    clearance_mm: float,
    edge_clearance_mm: float,
    mask_clearance_mm: float,
) -> RestoreReport:
    """Apply clear reviewed poses to the in-memory board, with one outcome per reference."""
    footprints = _footprints(placer)
    current = {
        ref: pose
        for ref, fp in footprints.items()
        if (pose := _position(fp, silk_only=ref not in record)) is not None
    }
    refs = set(current) | set(record)
    if only is not None:
        refs.intersection_update(only)
    entries = {}
    candidates = {}
    new_refs = sorted(refs - record.keys())
    for ref in new_refs:
        entries[ref] = RestoreEntry(ref, "new")
    for ref in sorted(refs & record.keys()):
        target = record[ref]
        fp = footprints.get(ref)
        if fp is None:
            hints = [
                r
                for r in new_refs
                if current[r].footprint == target.footprint
                and current[r].position_mm == target.position_mm
            ]
            entries[ref] = RestoreEntry(ref, "missing", possible_renames=hints)
        elif fp.name != target.footprint:
            entries[ref] = RestoreEntry(ref, "footprint_changed", f"{target.footprint} → {fp.name}")
        elif ref not in current:
            entries[ref] = RestoreEntry(ref, "blocked", "reference has no visible text to restore")
        else:
            candidates[ref] = target

    # Check the proposed final layout, including swaps. Returning a rejected
    # label to its original location can obstruct another candidate.
    while candidates:
        checked = placer.plan(
            reviewed_positions=candidates,
            clearance_mm=clearance_mm,
            edge_clearance_mm=edge_clearance_mm,
            mask_clearance_mm=mask_clearance_mm,
        )
        outcomes = {p.footprint_ref: p for p in checked.placements}
        rejected = {}
        for ref in candidates:
            placement = outcomes.get(ref)
            if placement is None:
                rejected[ref] = "reference text has no measurable geometry"
            elif placement.status != "unchanged":
                rejected[ref] = placement.reason
        if not rejected:
            break
        # A target blocked by a pad or fixed artwork will never be used.
        # Remove it before deciding collisions between two proposed labels.
        moving_labels = {f"silkscreen {ref}" for ref in candidates}
        fixed_conflicts = {
            r: reason for r, reason in rejected.items() if reason not in moving_labels
        }
        for ref, reason in (fixed_conflicts or rejected).items():
            entries[ref] = RestoreEntry(ref, "blocked", reason)
            del candidates[ref]

    changed = 0
    for ref, pose in candidates.items():
        if current[ref] != pose:
            _apply_position(footprints[ref], pose)
            changed += 1
        entries[ref] = RestoreEntry(ref, "restored")
    return RestoreReport([entries[r] for r in sorted(entries)], changed)
