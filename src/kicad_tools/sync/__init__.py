"""Schematic-to-PCB synchronization and reconciliation.

This module analyzes mismatches between the schematic and PCB with the
consistency checker and applies fixes through the ``kicad_tools.schema.pcb.PCB`` API.

Key classes:
    SyncAnalysis - Result of analyzing schematic/PCB mismatches
    SyncMatch - A proposed mapping between schematic and PCB components
    Reconciler - Orchestrates analysis and application of fixes
"""

from .discover import resolve_schematic_for_pcb
from .drift import (
    analyze_drift,
    format_drift_banner,
    has_drift,
    render_drift_report,
)
from .reconciler import (
    Reconciler,
    SyncAnalysis,
    SyncMatch,
)

__all__ = [
    "Reconciler",
    "SyncAnalysis",
    "SyncMatch",
    "analyze_drift",
    "format_drift_banner",
    "has_drift",
    "render_drift_report",
    "resolve_schematic_for_pcb",
]
