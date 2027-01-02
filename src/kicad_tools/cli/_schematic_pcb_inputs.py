"""Schematic and PCB inputs shared by three ``kct validate`` modes (Issue #12073).

``--consistency``, ``--lvs`` and ``--placement`` each compare one schematic
with one PCB, named by a project file, by ``--schematic`` and ``--pcb``, or by
a project file with either path overridden.  Each mode keeps its own parser,
entry point, validator and verdict; only the declaration of those three inputs
and their resolution to a path pair live here, so project discovery and
override handling change in one place.

``--sync`` is deliberately not a caller: it classifies several positional
files by extension (``validate_sync_cmd``).

The command modules import this absolutely (``kicad_tools.cli._schematic_pcb_inputs``)
because they are also runnable as scripts, where a relative import has no
parent package.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from kicad_tools.project import Project


def add_schematic_pcb_arguments(parser: argparse.ArgumentParser) -> None:
    """Register ``project``, ``-s/--schematic`` and ``-p/--pcb`` on *parser*."""
    parser.add_argument(
        "project",
        nargs="?",
        help="Path to .kicad_pro file (auto-finds schematic and PCB)",
    )
    parser.add_argument(
        "--schematic",
        "-s",
        help="Path to .kicad_sch file (required if no project file)",
    )
    parser.add_argument(
        "--pcb",
        "-p",
        help="Path to .kicad_pcb file (required if no project file)",
    )


def resolve_schematic_and_pcb(args: argparse.Namespace) -> tuple[Path, Path] | None:
    """Return the schematic and PCB *args* name, or ``None`` after reporting why not.

    On ``None`` the diagnostics are already on stderr and the caller's
    ``main`` returns 1.  The order is part of the contract:

    1. A named project is loaded first.  A project that cannot be loaded --
       including one whose PCB is ambiguous -- is an error even when
       ``--pcb`` would have replaced the file it could not pick.
    2. ``--schematic`` and ``--pcb`` replace what the project found.
    3. A path still unknown is reported, schematic before PCB; then each
       path must exist, schematic checked first.
    """
    schematic_path: Path | None = None
    pcb_path: Path | None = None

    if args.project:
        project_path = Path(args.project)
        if not project_path.exists():
            print(f"Error: Project file not found: {project_path}", file=sys.stderr)
            return None

        # Load project to find schematic and PCB
        try:
            project = Project.load(project_path)
            if project._schematic_path:
                schematic_path = project._schematic_path
            if project._pcb_path:
                pcb_path = project._pcb_path
        except Exception as e:
            print(f"Error loading project: {e}", file=sys.stderr)
            return None

    # Allow overrides
    if args.schematic:
        schematic_path = Path(args.schematic)
    if args.pcb:
        pcb_path = Path(args.pcb)

    # Validate we have both files
    if not schematic_path or not pcb_path:
        if not args.project:
            print(
                "Error: Must provide either project file or both --schematic and --pcb",
                file=sys.stderr,
            )
        else:
            if not schematic_path:
                print("Error: Could not find schematic file in project", file=sys.stderr)
            if not pcb_path:
                print("Error: Could not find PCB file in project", file=sys.stderr)
        return None

    if not schematic_path.exists():
        print(f"Error: Schematic not found: {schematic_path}", file=sys.stderr)
        return None
    if not pcb_path.exists():
        print(f"Error: PCB not found: {pcb_path}", file=sys.stderr)
        return None

    return schematic_path, pcb_path
