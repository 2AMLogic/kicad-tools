"""Capture-vocabulary constants shared by ``kct transient-pair-stress`` and its engine.

``kct transient-pair-stress`` offers :data:`CAPTURE_CLASSES` as the
``--class`` choices and :data:`DEFAULT_TIME_COLUMN` / :data:`DEFAULT_CASE_COLUMNS`
as its column defaults, so ``create_parser()`` -- built on *every* ``kct``
invocation -- needs all three.  They used to be imported from
:mod:`kicad_tools.creepage.transient_stress`, which runs the creepage
package ``__init__`` first and with it numpy and shapely (Issue #11823).
They cannot live in a leaf module inside that package for the same reason,
so they are defined here, import-light, and re-exported by the engine, which
still validates ``capture_class`` against them and uses them as its own
defaults.  The capture class is recorded only: no insulation rule is applied.
"""

from __future__ import annotations

#: Caller-supplied classification of the capture; recorded only.
CAPTURE_CLASSES: tuple[str, ...] = ("fault", "switching_transient", "working_voltage")

DEFAULT_TIME_COLUMN = "time_s"

#: Column names (case-insensitive) taken as the run/case id when no explicit
#: case column is given; scanned across every capture's header in capture order.
DEFAULT_CASE_COLUMNS: tuple[str, ...] = ("run", "case", "case_id", "run_id")

__all__ = ["CAPTURE_CLASSES", "DEFAULT_CASE_COLUMNS", "DEFAULT_TIME_COLUMN"]
