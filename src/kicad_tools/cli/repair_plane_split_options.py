"""``kct repair-plane-split`` arguments and the engine defaults they expose (Issue #11100).

Extracted from :mod:`kicad_tools.cli.repair_plane_split_cmd` (Issue #11823) so
``create_parser()`` -- built on *every* ``kct`` invocation -- can declare the
command's flags without importing the command module, whose top-level import
of :mod:`kicad_tools.drc.repair_plane_split` loads numpy and shapely.  The
same import is why :data:`DEFAULT_MAX_SPAN_MM` and :data:`DEFAULT_MAX_TRANSFERS`
cannot live in a leaf module inside ``kicad_tools.drc`` (its package
``__init__`` runs first), so both are defined here and re-exported by the
engine, which still uses them as its own defaults.

Both historical import paths keep working: ``repair_plane_split_cmd``
re-exports :func:`add_repair_plane_split_args`, and ``drc.repair_plane_split``
re-exports the two defaults.
"""

from __future__ import annotations

import argparse

#: Longest span considered, in mm.
DEFAULT_MAX_SPAN_MM = 15.0

#: Transfers one run keeps at most.
DEFAULT_MAX_TRANSFERS = 8

__all__ = ["DEFAULT_MAX_SPAN_MM", "DEFAULT_MAX_TRANSFERS", "add_repair_plane_split_args"]


def add_repair_plane_split_args(parser: argparse.ArgumentParser) -> None:
    """Attach the ``repair-plane-split`` arguments to ``parser``."""
    parser.add_argument("pcb", help="Path to .kicad_pcb file")
    parser.add_argument(
        "-o",
        "--output",
        dest="output",
        help=(
            "Output file path (default: overwrite input PCB). The output is refilled under the "
            "input's project rules; copy its .kicad_pro/.kicad_dru beside it to keep them."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Plan and report the transfers (geometric gates only) without editing the board",
    )
    parser.add_argument(
        "--format", choices=["text", "json"], default="text", help="Output format (default: text)"
    )
    parser.add_argument(
        "--mfr",
        default="jlcpcb",
        help="Manufacturer whose rules score kct check's findings (default: jlcpcb)",
    )
    parser.add_argument(
        "--layers",
        type=int,
        default=None,
        help="Number of copper layers for the manufacturer rules (default: the board's)",
    )
    parser.add_argument(
        "--max-transfers",
        type=int,
        default=DEFAULT_MAX_TRANSFERS,
        help=f"Transfers to keep at most (default: {DEFAULT_MAX_TRANSFERS})",
    )
    parser.add_argument(
        "--max-span-mm",
        type=float,
        default=DEFAULT_MAX_SPAN_MM,
        help=f"Longest span of track one transfer moves, in mm (default: {DEFAULT_MAX_SPAN_MM})",
    )
    parser.add_argument(
        "--net",
        action="append",
        default=None,
        dest="nets",
        help="Only this signal net may be transferred (repeatable; default: every net)",
    )
    parser.add_argument(
        "--exclude-net",
        action="append",
        default=None,
        dest="exclude_nets",
        help="Never transfer this signal net (repeatable)",
    )
    parser.add_argument(
        "--no-rule-set",
        action="store_true",
        help="Referee transfers with native DRC only, not kct check's rule set",
    )
    parser.add_argument("--quiet", action="store_true", help="Suppress progress output")
