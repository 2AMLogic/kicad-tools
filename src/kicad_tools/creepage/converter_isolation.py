"""Evaluate declared converter boundaries against the fitted part's working ratings."""

from __future__ import annotations

import json
import math
from itertools import product
from pathlib import Path
from typing import Any

from kicad_tools.creepage._json import unique_fields
from kicad_tools.creepage.engine import VoltageInterval, board_net_key, voltage_map_from_dict
from kicad_tools.schema.bom import footprint_mpn
from kicad_tools.schema.pcb import PCB, Footprint

Record = dict[str, Any]
BASIS_UNITS = {"dc": "VDC", "ac_rms": "VAC", "repetitive_peak": "Vpk"}
INSULATION_CLASSES = ("functional", "basic", "supplementary", "double", "reinforced")


def _finite_float(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        raise ValueError(f"non-finite JSON number: {token}")
    return value


def _read_object(path: Path) -> Record:
    data = json.loads(
        path.read_text(encoding="utf-8"),
        object_pairs_hook=unique_fields,
        parse_float=_finite_float,
        parse_constant=_finite_float,
    )
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected a JSON object")
    return data


def _records(record: Record, key: str) -> list[Record]:
    rows = record.get(key, [])
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        raise ValueError(f"{key} must be a list of objects")
    return rows


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _pins(converter: Record, key: str) -> list[str]:
    pins = converter.get(key)
    if not isinstance(pins, list) or not pins or not all(_text(pin) for pin in pins):
        raise ValueError(f"{key} must be a nonempty list of pad numbers as strings")
    if len(set(pins)) != len(pins):
        raise ValueError(f"duplicate pin in {key}")
    return pins


def _scenarios(board: PCB, spec: Record, directory: Path) -> dict[str, dict[str, VoltageInterval]]:
    paths = spec.get("scenarios")
    if not isinstance(paths, dict) or not paths:
        raise ValueError("scenarios must map scenario names to voltage-map paths")
    net_key = board_net_key(board)
    scenarios = {}
    for scenario, path in paths.items():
        if not _text(scenario) or not _text(path):
            raise ValueError("each scenario needs a name and a voltage-map path")
        voltages, _ = voltage_map_from_dict(_read_object(directory / path))
        mapped = {net_key(net): v for net, v in voltages.items()}
        if len(mapped) != len(voltages):
            raise ValueError(f"{scenario}: multiple voltage-map entries resolve to the same net")
        scenarios[scenario] = mapped
    return scenarios


def _measure(
    name: str,
    voltages: dict[str, VoltageInterval],
    groups: dict[str, list[str]],
    pad_nets: dict[str, set[str]],
) -> Record:
    terminals: dict[str, list[Record]] = {"primary": [], "secondary": []}
    gaps = []
    for side, pins in groups.items():
        for pin in pins:
            names = pad_nets.get(pin, set())
            net = next(iter(names)) if len(names) == 1 else None
            v = voltages.get(net) if net else None
            if not net:
                reason = "pad is missing, unconnected or has conflicting net assignments"
            elif v is None:
                reason = "net is absent from voltage map"
            elif not v.is_degenerate:
                reason = "voltage interval has no simultaneous terminal potential"
            else:
                terminals[side].append({"pin": pin, "net": net, "volts": v.lo})
                continue
            gaps.append({"side": side, "pin": pin, "net": net, "reason": reason})

    best: Record | None = None
    for primary, secondary in product(terminals["primary"], terminals["secondary"]):
        dv = abs(primary["volts"] - secondary["volts"])
        if not math.isfinite(dv):
            raise ValueError(f"{name}: terminal difference exceeds numeric range")
        if best is None or dv > best["abs_dv"]:
            best = {"scenario": name, "primary": primary, "secondary": secondary, "abs_dv": dv}
    return {"name": name, "instantaneous_peak": best, "unresolved_terminals": gaps}


def _working_gap(record: Record) -> str | None:
    """Only explicit, sourced continuous evidence in supported units is comparable."""
    basis = record.get("basis")
    if (
        not isinstance(basis, str)
        or basis not in BASIS_UNITS
        or record.get("unit") != BASIS_UNITS[basis]
    ):
        return "unsupported waveform basis or unit"
    if record.get("insulation_class") not in INSULATION_CLASSES:
        return "missing or unknown insulation class"
    if not _text(record.get("source")):
        return "missing source"
    value = record.get("value")
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value < 0
    ):
        return "voltage must be a finite nonnegative magnitude"
    if basis == "repetitive_peak" and not _text(record.get("conditions")):
        return "repetitive peaks need explicit waveform conditions"
    if "conditions" in record and not _text(record["conditions"]):
        return "conditions must be nonempty text"
    if record.keys() - {"basis", "unit", "value", "insulation_class", "source", "conditions"}:
        return "unrecognized working-evidence fields"
    return None


def _converter(
    board: PCB, converter: Record, scenarios: dict[str, dict[str, VoltageInterval]], parts: Record
) -> Record:
    ref = converter.get("reference")
    if not _text(ref):
        raise ValueError("converter requires a footprint reference")
    groups = {side: _pins(converter, f"{side}_pins") for side in ("primary", "secondary")}
    if set(groups["primary"]) & set(groups["secondary"]):
        raise ValueError(f"{ref}: primary and secondary pin groups overlap")

    reasons = []
    matches = [fp for fp in board.footprints if fp.reference == ref]
    footprint: Footprint | None = matches[0] if len(matches) == 1 else None
    mpn = footprint_mpn(footprint.properties) if footprint else ""
    pad_nets: dict[str, set[str]] = {}
    if footprint is None:
        reasons.append("footprint reference missing or ambiguous")
    else:
        if footprint.dnp or footprint.exclude_from_bom:
            reasons.append("footprint is DNP or excluded from the BOM")
        for pad in footprint.pads:
            net = board.nets.get(pad.net_number)
            pad_nets.setdefault(pad.number, set()).add(pad.net_name or (net.name if net else ""))
    if not mpn:
        reasons.append("missing ordered MPN")
    measurements = [_measure(name, vs, groups, pad_nets) for name, vs in scenarios.items()]
    if any(s["unresolved_terminals"] for s in measurements):
        reasons.append("unresolved scenario terminals")
    peaks = (s["instantaneous_peak"] for s in measurements if s["instantaneous_peak"] is not None)
    peak = max(peaks, key=lambda p: p["abs_dv"], default=None)

    part = parts.get(mpn, {}) if mpn else {}
    if not isinstance(part, dict):
        raise ValueError(f"{ref}: part data for {mpn} must be an object")
    ratings = _records(part, "working_ratings")
    proofs = _records(part, "withstand_tests")
    stress = converter.get("working_stress")
    if stress is not None and not isinstance(stress, dict):
        raise ValueError(f"{ref}: working_stress must be an object")
    stress_gap = _working_gap(stress) if stress is not None else "no declared working stress"
    if stress_gap:
        reasons.append(stress_gap)
    compared = []
    for index, rating in enumerate(ratings):
        gap = _working_gap(rating) or stress_gap
        if gap is None and stress is not None:
            for key in ("basis", "unit", "insulation_class", "conditions"):
                if rating.get(key) != stress.get(key):
                    gap = f"mismatched {key}"
                    break
        if gap is None and stress is not None:
            status = "within_rating" if stress["value"] <= rating["value"] else "exceeds_rating"
        else:
            status = "unqualified"
        compared.append({"rating_index": index, "status": status, "reason": gap})
    statuses = {c["status"] for c in compared}
    if not ratings:
        reasons.append("no continuous working rating for the ordered part")
    elif not stress_gap and statuses == {"unqualified"}:
        reasons.append("no compatible continuous working rating for the declared stress")
    status = "unqualified"
    if "exceeds_rating" in statuses:
        status = "exceeds_rating"
    elif not reasons:
        status = "within_rating"
    return {
        "reference": ref,
        "ordered_mpn": mpn or None,
        "primary_pins": groups["primary"],
        "secondary_pins": groups["secondary"],
        "scenarios": measurements,
        "instantaneous_peak": peak,
        "working_stress": stress,
        "working_ratings": ratings,
        "withstand_tests": proofs,
        "rating_comparisons": compared,
        "status": status,
        "reasons": reasons,
    }


def converter_isolation_report(board: PCB, declaration: Path) -> Record:
    """Bind the declared pin groups and part evidence to this placed board."""
    spec = _read_object(declaration)
    scenarios = _scenarios(board, spec, declaration.parent)
    parts = spec.get("parts", {})
    if not isinstance(parts, dict) or any(not _text(k) for k in parts):
        raise ValueError("parts must be keyed by nonempty ordered MPN")
    rows = [_converter(board, c, scenarios, parts) for c in _records(spec, "converters")]
    if not rows or len({row["reference"] for row in rows}) != len(rows):
        raise ValueError("converters must declare at least one reference and each only once")
    return {"command": "converter-isolation", "converters": rows}
