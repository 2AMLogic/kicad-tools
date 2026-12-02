"""HV creepage/clearance audit engine (Issue #4327, phase 1).

This package computes **surface-path (creepage)** distances between a
high-voltage (HV) net group and every other conductor / board edge, honoring
milled Edge.Cuts slots that lengthen the surface path.  It complements the
straight-line copper *clearance* that ``kct check`` already measures.

Phase 1 took the required minimum from the operator via ``--min``.  Phase 2
(#4332) adds IEC 60664-1 / 62368-1 standard-table lookup so the required
creepage *and* clearance are derived from working voltage + pollution degree +
material group (see :mod:`kicad_tools.creepage.standards`).  ``kct audit``
integration (#4333) remains a follow-up.

See :mod:`kicad_tools.creepage.engine` for the public API.
"""

from __future__ import annotations

from .engine import (
    CreepagePair,
    CreepageReport,
    VoltageInterval,
    compute_creepage_census,
    resolve_hv_nets,
    surface_path_length,
    voltage_map_from_dict,
)
from .package_leads import (
    ASSEMBLY_CLEARANCE_NOTICE,
    GEOMETRY_BASES,
    UNASSESSED_REASONS,
    AssemblyClearanceReport,
    PackageLeadDeclaration,
    PackageLeadDeclarationError,
    PinPairClearance,
    evaluate_assembly_clearance,
    package_leads_from_dict,
    package_leads_sidecar_path,
    read_package_leads_sidecar,
)
from .standards import (
    DEFAULT_INSULATION,
    DEFAULT_OVERVOLTAGE_CATEGORY,
    DISCLAIMER,
    INSULATION_TYPES,
    OVERVOLTAGE_CATEGORIES,
    STANDARDS,
    CreepageStandard,
    StandardLookupError,
    get_standard,
)

__all__ = [
    "ASSEMBLY_CLEARANCE_NOTICE",
    "DEFAULT_INSULATION",
    "DEFAULT_OVERVOLTAGE_CATEGORY",
    "DISCLAIMER",
    "GEOMETRY_BASES",
    "INSULATION_TYPES",
    "OVERVOLTAGE_CATEGORIES",
    "STANDARDS",
    "UNASSESSED_REASONS",
    "AssemblyClearanceReport",
    "CreepagePair",
    "CreepageReport",
    "CreepageStandard",
    "PackageLeadDeclaration",
    "PackageLeadDeclarationError",
    "PinPairClearance",
    "StandardLookupError",
    "VoltageInterval",
    "compute_creepage_census",
    "evaluate_assembly_clearance",
    "get_standard",
    "package_leads_from_dict",
    "package_leads_sidecar_path",
    "read_package_leads_sidecar",
    "resolve_hv_nets",
    "surface_path_length",
    "voltage_map_from_dict",
]
