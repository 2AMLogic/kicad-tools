"""Register labeled catalog terminal centers to delivered JLCPCB placements and X2 copper."""

from __future__ import annotations

import json
import math
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, StringConstraints, TypeAdapter

from ..validate.gerber_geometry import parse_gerber_geometry
from .cpl_compare import _ccw, _parse_bom, _parse_cpl, _PreviousRow
from .reviewed_copper import _FILE_FUNCTION_RE

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Point = tuple[float, float]
PadFlashes = dict[str, set[tuple[str | None, Point]]]
Flashes = dict[str, PadFlashes]


class Terminal(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pad: Name
    xy_mm: tuple[FiniteFloat, FiniteFloat]


class Frame(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: Name
    terminals: Annotated[dict[Name, Terminal], Field(min_length=1)]
    requires_mapping: bool = False
    board_pads: dict[Name, dict[Name, Name]] = Field(default_factory=dict)


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate catalog frame key: {key!r}")
        result[key] = value
    return result


def _flashes(path: Path, side: str) -> Flashes:
    data = path.read_text(encoding="utf-8-sig")
    functions = _FILE_FUNCTION_RE.findall(data)
    position = "top" if side == "front" else "bot"
    if functions and (
        len(functions) != 1
        or not re.fullmatch(rf"copper,l[0-9]+,{position}(?:,.*)?", functions[0], re.IGNORECASE)
    ):
        raise ValueError(f"{path}: expected X2 FileFunction for {side} copper")
    if "%TF.FilePolarity,Negative*%" in data:
        raise ValueError(f"{path}: negative file polarity is unsupported")
    flashes: Flashes = defaultdict(dict)
    for feature in parse_gerber_geometry(data, with_features=True).features:
        if feature.flash_point is not None and feature.pad:
            ref, number, function = feature.pad
            x, y_down = feature.flash_point
            flashes[ref].setdefault(number, set()).add((function, (x, -y_down)))
    return flashes


def _predict(local: Point, center: Point, degrees: float, side: str) -> Point:
    x, y = local
    dx, dy = _ccw(x, -y if side == "bottom" else y, degrees)
    return center[0] + dx, center[1] + dy


def _check_placement(
    placement: _PreviousRow,
    part: str | None,
    frame: Frame | None,
    flashes: Flashes | None,
    tolerance: float,
) -> dict[str, Any]:
    center = placement.position
    assert center is not None  # delivered CPL reader requires finite XY
    report: dict[str, Any] = {
        "reference": placement.reference,
        "part": part,
        "side": placement.side,
        "position_mm": center,
        "angle_deg": placement.angle,
        "source": frame.source if frame else None,
        "terminals": [],
        "max_residual_mm": None,
        "candidate": None,
    }
    if not part or frame is None or flashes is None:
        report["status"] = (
            "missing_part" if not part else "missing_frame" if frame is None else "missing_artwork"
        )
        return report

    mapping = frame.board_pads.get(placement.reference, {})
    # These parts have documented catalog/board or manufacturer numbering conflicts (#11521).
    manual = frame.requires_mapping or part in {"C2990386", "C47787"}
    if unknown := mapping.keys() - frame.terminals.keys():
        raise ValueError(
            f"{placement.reference}: unknown physical terminals in board_pads: {sorted(unknown)}"
        )
    pairs: list[tuple[Point, Point]] = []
    artwork = flashes.get(placement.reference, {})
    assigned = Counter(
        mapping.get(name, terminal.pad) for name, terminal in frame.terminals.items()
    )
    problems: set[str] = set()
    for name, terminal in frame.terminals.items():
        number = mapping.get(name, terminal.pad)
        hits = artwork.get(number, set())
        predicted = _predict(terminal.xy_mm, center, placement.angle, placement.side)
        pin: dict[str, Any] = {
            "name": name,
            "catalog_pad": terminal.pad,
            "board_pad": number,
            "catalog_xy_mm": terminal.xy_mm,
            "predicted_mm": predicted,
            "flash_mm": None,
            "residual_mm": None,
            "mapping": "explicit" if name in mapping else "pad_and_function",
        }
        report["terminals"].append(pin)
        if not hits:
            alternatives = sorted(
                pad
                for pad, objects in artwork.items()
                if any((function or "").casefold() == name.casefold() for function, _ in objects)
            )
            pin["status"] = "ambiguous_mapping" if alternatives else "missing_artwork_identity"
            if alternatives:
                pin["artwork_pads_with_function"] = alternatives
        elif len(hits) != 1 or assigned[number] > 1:
            pin["status"] = "ambiguous_mapping"
        else:
            function, flash = next(iter(hits))
            pin["artwork_function"] = function
            if name not in mapping and (
                manual or name.isdecimal() or (function or "").casefold() != name.casefold()
            ):
                pin["status"] = "ambiguous_mapping"
            else:
                pin.update(
                    status="matched", flash_mm=flash, residual_mm=math.dist(predicted, flash)
                )
                pairs.append((terminal.xy_mm, flash))
        if pin["status"] != "matched":
            problems.add(pin["status"])

    if problems:
        report["status"] = (
            "ambiguous_mapping" if "ambiguous_mapping" in problems else "missing_artwork_identity"
        )
        return report

    scores = {
        turn: max(
            math.dist(_predict(xy, center, placement.angle + turn, placement.side), flash)
            for xy, flash in pairs
        )
        for turn in (0, 90, 180, -90)
    }
    report["max_residual_mm"] = scores[0]
    fits = [turn for turn, residual in scores.items() if residual <= tolerance]
    if len({xy for xy, _ in pairs}) < 2 or len({flash for _, flash in pairs}) < 2:
        report["status"] = "insufficient_distinct_pads"
    elif len(fits) > 1:
        report["status"] = "ambiguous_fit"
    elif not fits:
        report["status"] = "no_fit"
    elif fits == [0]:
        report["status"] = "exported_fit"
    else:
        turn = fits[0]
        report.update(
            status="candidate",
            candidate={
                "correction_deg": turn,
                "angle_deg": (placement.angle + turn) % 360,
                "max_residual_mm": scores[turn],
            },
        )
    return report


def check_catalog_fit(
    cpl: Path,
    bom: Path,
    frames: Path,
    *,
    front: Path | None = None,
    back: Path | None = None,
    tolerance_mm: float = 0.2,
) -> dict[str, Any]:
    """Return review evidence for every delivered row, with a fixed origin on both sides."""
    if not math.isfinite(tolerance_mm) or tolerance_mm < 0:
        raise ValueError("tolerance-mm must be finite and nonnegative")
    if front is None and back is None:
        raise ValueError("supply --front or --back copper")
    catalog = TypeAdapter(dict[Annotated[str, Field(pattern=r"^C[0-9]+$")], Frame]).validate_python(
        json.loads(frames.read_text(encoding="utf-8"), object_pairs_hook=_unique_keys)
    )
    parts = _parse_bom(bom, delivered=True)
    copper = {
        "top": _flashes(front, "front") if front else None,
        "bottom": _flashes(back, "back") if back else None,
    }
    placements = []
    for placement in _parse_cpl(cpl, delivered=True).values():
        if placement.side not in copper:
            raise ValueError(f"{cpl}: missing or unknown side for {placement.reference}")
        part = parts.get(placement.reference)
        placements.append(
            _check_placement(
                placement,
                part,
                catalog.get(part) if part else None,
                copper[placement.side],
                tolerance_mm,
            )
        )
    return {
        "cpl": str(cpl),
        "bom": str(bom),
        "frames": str(frames),
        "front": str(front) if front else None,
        "back": str(back) if back else None,
        "tolerance_mm": tolerance_mm,
        "placements": placements,
        "review": "Confirm packaging zero and feeder orientation in the supplier placement preview.",
    }
