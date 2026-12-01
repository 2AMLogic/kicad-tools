"""Bind a reviewed factory ordering choice to the PCB's actual layer model."""

from __future__ import annotations

import hashlib
import math
from dataclasses import replace
from pathlib import Path

from kicad_tools.physics import Stackup
from kicad_tools.schema.pcb import PCB

#: The copper layers every ``Stackup.jlcpcb_named`` construction is built on.
_NAMED_COPPER_LAYERS = ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"]


def _merge_dielectric_plies(layers: list) -> list:
    """Coalesce consecutive dielectric plies between two copper layers.

    KiCad's native ``addsublayer`` stores one prepreg spacing as several plies.
    Plies merge only when they share one permittivity (1e-6 tolerance), so a
    differing dielectric constant still reports a mismatch; thicknesses sum.
    """
    merged: list = []
    for layer in layers:
        prev = merged[-1] if merged else None
        if layer.is_dielectric and prev is not None and prev.is_dielectric:
            if not math.isclose(prev.epsilon_r, layer.epsilon_r, rel_tol=0, abs_tol=1e-6):
                raise ValueError("Stackup mismatch: dielectric constant")
            merged[-1] = replace(prev, thickness_mm=prev.thickness_mm + layer.thickness_mm)
        else:
            merged.append(layer)
    return merged


def _nominal_thickness(pcb: PCB) -> float | None:
    general = pcb._sexp.find_child("general")
    thickness = general.find_child("thickness") if general is not None else None
    return thickness.get_float(0) if thickness is not None else None


def construction_mismatch(
    actual: Stackup,
    expected: Stackup,
    nominal_thickness_mm: float | None,
    copper_layer_names: list[str],
) -> str | None:
    """Why ``actual`` is not the ``expected`` construction, or ``None`` when it is.

    The one comparison behind both the ordering record (Issue #10924) and
    construction recognition (Issue #10925): the construction's nominal board
    thickness, the four named copper layers, then every layer's type and
    thickness (1e-6 absolute) and each dielectric's permittivity.  Raises
    ``ValueError`` when two plies to merge differ in permittivity.
    """
    nominal = expected.board_thickness_mm
    if nominal_thickness_mm is None or not math.isclose(
        nominal_thickness_mm, nominal, rel_tol=0, abs_tol=1e-6
    ):
        return "nominal board thickness"
    if copper_layer_names != _NAMED_COPPER_LAYERS:
        return "declared PCB copper layers"
    if not actual.has_explicit_data:
        return "source PCB has no explicit construction"
    copper_indices = [i for i, layer in enumerate(actual.layers) if layer.is_copper]
    if not copper_indices:
        return "missing copper layers"
    layers = _merge_dielectric_plies(actual.layers[copper_indices[0] : copper_indices[-1] + 1])
    if len(layers) != len(expected.layers):
        return "layer count"
    for index, (source, target) in enumerate(zip(layers, expected.layers, strict=True)):
        if source.layer_type != target.layer_type or not math.isclose(
            source.thickness_mm, target.thickness_mm, rel_tol=0, abs_tol=1e-6
        ):
            return f"layer {index}: type/thickness"
        if source.is_copper and source.name != target.name:
            return f"layer {index}: copper identity"
        if source.is_dielectric and not math.isclose(
            source.epsilon_r, target.epsilon_r, rel_tol=0, abs_tol=1e-6
        ):
            return f"layer {index}: dielectric constant"
    return None


def recognize_named_construction(pcb: PCB) -> str | None:
    """The factory construction this PCB's stack exactly is, or ``None``.

    Recognition, not declaration (Issue #10925): the PCB's explicit stackup is
    compared with every construction ``Stackup.jlcpcb_named`` publishes, by the
    same comparison :func:`stackup_ordering_record` applies to a declared
    ``--stackup-id``, so a board recognised here is one an export under that id
    accepts.  ``None`` for a board with no explicit stackup, any other nominal
    thickness, or dimensions no published construction has: such a board's DFM
    lookup stays on the weight path and an uncovered one stays ``incomplete``.
    Never raises; a stackup that cannot be parsed is not recognised.
    """
    try:
        names = [layer.name for layer in pcb.copper_layers]
        if names != _NAMED_COPPER_LAYERS:
            return None
        actual = Stackup.from_pcb(pcb)
        nominal = _nominal_thickness(pcb)
        for identifier in Stackup.jlcpcb_named_identifiers():
            expected = Stackup.jlcpcb_named(identifier)
            if construction_mismatch(actual, expected, nominal, names) is None:
                return identifier
    except Exception:  # noqa: BLE001 - recognition must never crash check or export
        return None
    return None


def stackup_ordering_record(pcb_path: str | Path, factory_id: str) -> dict:
    """Reject a mismatching or implicit stack; never substitute factory geometry.

    Copper thickness and dielectric thickness/permittivity must match the
    selected published construction (1e-6 absolute numerical tolerance).
    Soldermask/finish and loss tangent are outside this construction comparison.
    """
    path = Path(pcb_path)
    before = path.read_bytes()
    pcb = PCB.load(path)
    actual = Stackup.from_pcb(pcb)
    expected = Stackup.jlcpcb_named(factory_id)
    reason = construction_mismatch(
        actual, expected, _nominal_thickness(pcb), [layer.name for layer in pcb.copper_layers]
    )
    if reason is not None:
        raise ValueError(f"Stackup mismatch: {reason}")
    if path.read_bytes() != before:
        raise ValueError("PCB changed while reading stackup")
    return {
        "schema_version": 1,
        "pcb": path.name,
        "pcb_sha256": hashlib.sha256(before).hexdigest(),
        "construction": expected.construction,
        "actual_stackup": actual.summary(),
        "validation_scope": "Layer construction match only; not factory acceptance or manufacturing qualification",
    }
