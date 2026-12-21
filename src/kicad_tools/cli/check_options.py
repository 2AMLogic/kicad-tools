"""Argument definitions ``kct check`` shares between its two parsers.

``kct check`` is declared twice: by :mod:`kicad_tools.cli.check_cmd` (the
standalone parser behind ``check_cmd.main``) and by the unified ``kct check``
subparser in :mod:`kicad_tools.cli.parser`.  The definitions both parsers
must agree on live here so neither drifts from the other, and so
``create_parser()`` -- built on *every* ``kct`` invocation, ``--version``
included -- can declare them without importing ``check_cmd``, whose
top-level imports pull in the validate and router engines, numpy and shapely
(Issue #11823).  ``check_cmd`` re-exports both names, so the historical
import paths keep working.  ``--copper`` has its own module
(:mod:`kicad_tools.cli.copper_weight`) because ``kct route`` parses it too.
"""

from __future__ import annotations

import argparse

__all__ = ["add_check_layers_argument", "add_check_scope_arguments"]


def add_check_layers_argument(parser: argparse.ArgumentParser) -> None:
    """Register ``--layers`` / ``-l`` for ``kct check`` (Issue #11802).

    Shared by the ``check_cmd.main`` parser and the unified ``kct check`` subparser.
    The ``None`` default is the sentinel that makes ``check_cmd.main`` detect the
    count from the board (#1263); every explicit count, 2 included, wins.
    """
    parser.add_argument(
        "--layers",
        "-l",
        type=int,
        default=None,
        help="Number of copper layers (auto-detected from board if not specified)",
    )


def add_check_scope_arguments(parser: argparse.ArgumentParser) -> None:
    """Register ``--bbox`` / ``--refs`` / ``--nets`` (Issue #8016)."""
    parser.add_argument(
        "--bbox",
        default=None,
        metavar="X1,Y1,X2,Y2",
        help=(
            "Scope findings to a board-coordinate box in mm.  Checks still run "
            "in full; findings outside the scope (union of --bbox/--refs/--nets) "
            "are omitted.  Board-level findings are kept.  Not sign-off eligible."
        ),
    )
    parser.add_argument(
        "--refs", default=None, help="Scope findings to these references (comma-separated)"
    )
    parser.add_argument(
        "--nets", default=None, help="Scope findings to these nets (comma-separated)"
    )
