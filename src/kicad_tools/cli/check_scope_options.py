"""``--bbox`` / ``--refs`` / ``--nets``: the ``kct check`` finding-scope arguments.

Extracted from :mod:`kicad_tools.cli.check_cmd` (Issue #11823) so
``create_parser()`` can declare the three flags without importing
``check_cmd``, whose top-level imports pull in the validate and router
engines, numpy and shapely -- on every ``kct`` invocation, ``--version``
included.  :mod:`kicad_tools.cli.check_cmd` re-exports
:func:`add_check_scope_arguments`, so the historical import path keeps
working.  Scoping itself (``CheckScope``) still resolves at run time.
"""

from __future__ import annotations

import argparse

__all__ = ["add_check_scope_arguments"]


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
