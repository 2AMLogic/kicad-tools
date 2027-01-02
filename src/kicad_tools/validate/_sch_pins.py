"""Pin positions of placed symbols, shared by the file-based schematic rules."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def resolve_pin_positions(
    schematic: Any, lib_symbols: Mapping[str, Any]
) -> list[tuple[str, str, float, float]]:
    """Resolve the pins of every placed unit in a sheet.

    Each placement contributes only its own unit's pins, plus the unit zero
    pins shared by all units.

    Args:
        schematic: A :class:`kicad_tools.schema.Schematic`.
        lib_symbols: Mapping ``lib_id -> LibrarySymbol`` (resolved).
            Provided externally so the caller can prebuild it once for
            a multi-sheet design.

    Returns:
        List of tuples ``(reference, pin_number, x_mm, y_mm)`` in placement
        order. DNP symbols, symbols without a reference and symbols whose
        library definition is missing or unusable are skipped.
    """
    results: list[tuple[str, str, float, float]] = []
    for sym in schematic.symbols:
        if sym.dnp:
            continue
        lib_sym = lib_symbols.get(sym.lib_id)
        if lib_sym is None:
            continue
        ref = sym.reference or ""
        if not ref:
            continue
        try:
            pin_positions = lib_sym.get_all_pin_positions(
                instance_pos=sym.position,
                instance_rot=sym.rotation,
                mirror=sym.mirror,
                unit=sym.unit,
            )
        except Exception:
            # Library symbol shape unknown -- safest to skip than to
            # blow up the whole validation pass.
            continue
        for pin_num, (x, y) in pin_positions.items():
            results.append((ref, pin_num, x, y))
    return results
